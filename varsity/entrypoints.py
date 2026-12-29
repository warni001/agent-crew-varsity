"""Entrypoints: receiver webhook service, task execution, sandbox worker.

Configuration contract (wired by infra/main.bicep, stored by
infra/deploy.sh, created per docs/github-app-setup.md):

- ``VARSITY_GITHUB_APP_ID`` / ``VARSITY_GITHUB_INSTALLATION_ID`` /
  ``VARSITY_GITHUB_APP_PRIVATE_KEY``: GitHub App identity on receiver
  and task; installation tokens are minted in code, never static.
- Receiver also gets ``VARSITY_WEBHOOK_SECRET``; task executions get
  admission identity (``VARSITY_ADMISSION_ID`` and friends) injected
  by the receiver's ARM start override.
- ``VARSITY_TASK_TRANSPORT``: ``job`` (default, ARM job start) or
  ``queue`` (enqueue to the scale-to-zero task app; requires
  ``VARSITY_ADMISSION_QUEUE_URL``, the full queue URL). The flag is
  global, never per-admission, and reversible: flipping back to
  ``job`` drains the queue via claim-lost deletions. Invalid values
  refuse startup. The task app itself runs as
  ``python -m varsity.task_app`` (healthz/wake + queue consumer).
- Required ``VARSITY_TASK_CAP_USD`` (issue #207): per-admission
  cap, no code default; missing/invalid = startup refusal.
  Optional operator knobs ``VARSITY_BUDGET_USD`` /
  ``VARSITY_CUTOFF_AT`` (issue #13): unset = not enforced, set =
  enforced, invalid = startup refusal. Bicep sets the $190 stop
  explicitly; cutoff is deploy config, unset = not enforced.
- Operator kill path (issue #7): ``POST /cancel`` with JSON
  ``{"admission_id": "..."}`` and ``POST /global-stop`` with
  ``{}``, HMAC-signed exactly like ``/reconcile``
  (``X-Hub-Signature-256`` over the body, webhook secret). 200
  means terminal (disarmed verified / already merged / closed);
  202 means kill intent is durable but not yet terminal and
  reconcile is still driving it. See README for the curl shape.
- The sandbox gets none of this (spike #3): no identity, no secrets,
  allowlisted env only, and its entrypoint refuses secret-looking
  env outright.

Unconfigured fails loud naming missing variables, never values.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

from varsity.admission import (
    AdmissionContext,
    ArmJobClient,
    OperatorCancelResult,
    OperatorGlobalStopResult,
    PipelineRunner,
    ReceiverService,
    Reconciler,
    journal_stall,
    run_admission,
    verify_signature,
)
from varsity.control import (
    AdmissionRecord,
    AdmissionStatus,
    AzureTableControlStore,
    ControlJournal,
)
from varsity.fence import AzureTableFenceStore, KillFence
from varsity.gate import GateConfig, SpendGate
from varsity.github import GitHubAppConfig, GitHubClient, GitHubConfigError
from varsity.isolation import (
    BASE_IMAGE_ENV_NAMES,
    SERVER_ONLY_ENV_NAMES,
    SANDBOX_ENV_ALLOWLIST,
    SANDBOX_SECRET_MARKERS,
    SandboxSpec,
    is_digest_pinned_image,
)
from varsity.ledger import AzureTableSpendLedger
from varsity.logsetup import configure_logging
from varsity.models import RepoConfig
from varsity.prices import PriceTable
from varsity.settlement import SettlementService
from varsity.store import AzureTableSpendStore, AzureTableUnresolvedRequestStore
from varsity.task_queue import (
    AzureAdmissionQueue,
    QueueTaskStarter,
    TaskQueueConsumer,
    serve_task_app_http,
)

_LOG = logging.getLogger(__name__)

if TYPE_CHECKING:
    from varsity.pipeline import PipelineConfig

_GITHUB_APP_ENV = (
    "VARSITY_GITHUB_APP_ID",
    "VARSITY_GITHUB_INSTALLATION_ID",
    "VARSITY_GITHUB_APP_PRIVATE_KEY",
)

RECEIVER_REQUIRED_ENV = (
    *_GITHUB_APP_ENV,
    "VARSITY_TASK_CAP_USD",
    "VARSITY_WEBHOOK_SECRET",
    "VARSITY_SPEND_TABLE_URL",
    "VARSITY_TASK_JOB_NAME",
    "VARSITY_SANDBOX_JOB_NAME",
    "VARSITY_AZURE_SUBSCRIPTION_ID",
    "VARSITY_AZURE_RESOURCE_GROUP",
    "AZURE_CLIENT_ID",
)

TASK_REQUIRED_ENV = (
    *_GITHUB_APP_ENV,
    "VARSITY_TASK_CAP_USD",
    "VARSITY_SPEND_TABLE_URL",
    "VARSITY_SANDBOX_JOB_NAME",
    "VARSITY_TASK_JOB_NAME",
    "VARSITY_AZURE_SUBSCRIPTION_ID",
    "VARSITY_AZURE_RESOURCE_GROUP",
    "VARSITY_MAILBOX_BLOB_URL",
    "VARSITY_MAILBOX_CONTAINER",
    # Digest-pinned sandbox image for the pipeline's sandbox
    # factory; infra must supply it to the task job env.
    "VARSITY_SANDBOX_IMAGE",
    "FOUNDRY_ENDPOINT",
    "AZURE_CLIENT_ID",
    "VARSITY_ADMISSION_ID",
    "VARSITY_REPO",
    "VARSITY_ISSUE_NUMBER",
    "VARSITY_START_ATTEMPT",
)

# shortcut: webhook bodies capped at 1 MiB before HMAC; GitHub
# issue payloads are far smaller. Upgrade the cap if a legitimate
# delivery ever approaches it.
_MAX_WEBHOOK_BYTES = 1024 * 1024
_WEBHOOK_READ_TIMEOUT_SECONDS = 10.0

_DEFAULT_REPO = "warni001/agent-crew-varsity"
_DEFAULT_SANDBOX_APP = "ca-varsity-sandbox-app"
_APP_RECONCILIATION_EVENT = "container-app-reconcile"
_DEFAULT_REPO_CONFIGS = {
    _DEFAULT_REPO: RepoConfig(sandbox_app=_DEFAULT_SANDBOX_APP),
}


async def _dispatch_app_reconciliation(github: GitHubClient) -> None:
    """Wake this repository's state-derived Container Apps reconciler."""
    await github.repository_dispatch(
        _DEFAULT_REPO, event_type=_APP_RECONCILIATION_EVENT
    )


def _repo_configs(env: Mapping[str, str]) -> dict[str, RepoConfig]:
    """Build the explicit repo allowlist, preserving legacy repo selection.

    ``VARSITY_REPO_CONFIGS`` is authoritative when set. Otherwise the
    existing Varsity-only config and its legacy environment overrides
    remain the default. A non-default ``VARSITY_GITHUB_REPO`` selection
    narrows the allowlist to that configured repository.
    """
    from varsity.pipeline import PipelineConfig
    from varsity.sandbox_http import sandbox_app_name_from_url

    raw_configs = env.get("VARSITY_REPO_CONFIGS")
    configs: dict[str, RepoConfig]
    if raw_configs is None:
        configs = dict(_DEFAULT_REPO_CONFIGS)
        default = configs[_DEFAULT_REPO]
        sandbox_url = env.get("VARSITY_SANDBOX_APP_URL", "").strip()
        sandbox_app = (
            sandbox_app_name_from_url(sandbox_url)
            if sandbox_url
            else default.sandbox_app
        )
        configs[_DEFAULT_REPO] = RepoConfig(
            test_command=PipelineConfig.from_env(env).test_command,
            sandbox_app=sandbox_app,
        )
    else:
        try:
            def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                result: dict[str, Any] = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate JSON object key")
                    result[key] = value
                return result

            parsed_configs = json.loads(
                raw_configs, object_pairs_hook=unique_object
            )
            if not isinstance(parsed_configs, dict) or not parsed_configs:
                raise ValueError("expected a non-empty JSON object")
            configs = {}
            for repo, config in parsed_configs.items():
                if not isinstance(repo, str) or not re.fullmatch(
                    r"[^/\s]+/[^/\s]+", repo
                ):
                    raise ValueError("repository names must be owner/repo")
                configs[repo] = RepoConfig.model_validate(config)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(
                "VARSITY_REPO_CONFIGS must be a non-empty JSON object mapping "
                "repository names to valid RepoConfig settings"
            ) from exc

    selected_repo = env.get("VARSITY_GITHUB_REPO", "").strip()
    if selected_repo:
        if selected_repo not in configs:
            raise ConfigurationError(
                f"VARSITY_GITHUB_REPO {selected_repo!r} is not a configured repository"
            )
        if selected_repo != _DEFAULT_REPO:
            return {selected_repo: configs[selected_repo]}
    return configs


def _pipeline_config_for_repo(
    base: PipelineConfig, repo_config: RepoConfig
) -> PipelineConfig:
    """Apply the admitted repo's settings without cross-repo fallback."""
    from dataclasses import replace

    return replace(
        base,
        test_command=repo_config.test_command,
        sandbox_app=repo_config.sandbox_app,
    )


# Task app: same authority as a task execution, but admission
# identity arrives via the queue + journal, not env injection.
TASK_APP_REQUIRED_ENV = (
    *(
        name
        for name in TASK_REQUIRED_ENV
        if name
        not in {
            "VARSITY_ADMISSION_ID",
            "VARSITY_REPO",
            "VARSITY_ISSUE_NUMBER",
            "VARSITY_START_ATTEMPT",
        }
    ),
    "VARSITY_ADMISSION_QUEUE_URL",
)


def _task_start_mode(env: Mapping[str, str]) -> str:
    mode = env.get("VARSITY_TASK_TRANSPORT") or "job"
    if mode not in {"job", "queue"}:
        raise ConfigurationError(
            "VARSITY_TASK_TRANSPORT must be 'job' or 'queue', "
            f"got {mode!r}"
        )
    if mode == "queue" and not env.get("VARSITY_ADMISSION_QUEUE_URL", "").strip():
        raise ConfigurationError(
            "VARSITY_TASK_TRANSPORT=queue requires "
            "VARSITY_ADMISSION_QUEUE_URL"
        )
    return mode


class ConfigurationError(Exception):
    """Required configuration is absent or malformed."""


def require_env(
    names: Sequence[str], environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return the named env values or fail loud naming what is missing."""
    env = os.environ if environ is None else environ
    missing = [name for name in names if not env.get(name, "").strip()]
    if missing:
        raise ConfigurationError(
            "missing required environment: " + ", ".join(missing)
        )
    return {name: env[name] for name in names}


def _validate_github_app_env(values: Mapping[str, str]) -> None:
    """github.py is the single identity validator; consume it."""
    try:
        GitHubAppConfig.from_env(values)
    except GitHubConfigError as exc:
        raise ConfigurationError(str(exc)) from exc


def _validate_gate_env(env: Mapping[str, str]) -> GateConfig:
    """gate.py owns cap/stop-line/cutoff parsing; consume it.

    Missing/invalid VARSITY_TASK_CAP_USD (issue #207, required,
    no code default) and invalid VARSITY_BUDGET_USD /
    VARSITY_CUTOFF_AT (issue #13) refuse startup on receiver and
    task alike -- never silently disables a configured stop.
    Unset budget/cutoff is legal: that knob is simply not
    enforced (bicep sets the stop explicitly by default).
    """
    try:
        return GateConfig.from_env(env)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc


def _table_client(table_url: str) -> Any:
    from varsity.store import table_client_from_url

    return table_client_from_url(table_url)


def _blob_service_client(blob_url: str) -> Any:
    # Agent-crew crew/sandbox.py:187 proven construction: no SDK
    # retries (the mailbox transport owns retry), 5s connect/read
    # bounds so a hung blob call cannot stall a ping past its
    # deadline. Varsity omitted these; SDK defaults retry for
    # minutes inside one download_blob call.
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobServiceClient

    return BlobServiceClient(
        blob_url,
        DefaultAzureCredential(),
        retry_total=0,
        connection_timeout=5,
        read_timeout=5,
    )


async def _finish_cleanup(cleanup: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(cleanup)
    cancelled = False
    while True:
        try:
            await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


@dataclass
class _Services:
    journal: ControlJournal
    fence: KillFence
    github: GitHubClient
    arm: ArmJobClient
    settlement: SettlementService
    gate: SpendGate
    receiver: ReceiverService
    reconciler: Reconciler
    table_client: Any
    table_credential: Any | None = None
    queue: AzureAdmissionQueue | None = None

    async def close(self) -> None:
        # A queue consumer can cancel an admission while it is
        # finishing. Shield service cleanup so cancellation cannot
        # close its event loop before the owned SDK resources do.
        await _finish_cleanup(self._close_resources())

    async def _close_resources(self) -> None:
        # Services are built per request/pass; the installation
        # token this process minted is revoked here, never left to
        # live out its hour.
        try:
            await self.github.revoke_token()
        except Exception:
            _LOG.exception("could not revoke installation token on close")

        # The four Table stores borrow one shared TableClient. Its
        # close() closes the transport, not its separately-owned
        # async credential.
        closers: list[tuple[str, Callable[[], Coroutine[Any, Any, None]]]] = [
            ("Table client", self.table_client.close),
        ]
        if self.table_credential is not None:
            closers.append(("Table credential", self.table_credential.close))
        if self.queue is not None:
            closers.append(("admission queue", self.queue.close))

        errors: list[Exception] = []
        for name, close in closers:
            try:
                await close()
            except Exception as exc:
                errors.append(exc)
                _LOG.exception("could not close %s on service teardown", name)
        if errors:
            raise errors[0]




def _build_services(env: Mapping[str, str]) -> _Services:
    table_client = _table_client(env["VARSITY_SPEND_TABLE_URL"])
    # Azure TableClient.close() only closes its pipeline transport;
    # keep the async identity credential under Services ownership too.
    table_credential = getattr(table_client, "credential", None)
    journal = ControlJournal(AzureTableControlStore(table_client))
    github = GitHubClient.from_env(env)
    fence = KillFence(AzureTableFenceStore(table_client), github)
    arm = ArmJobClient(
        subscription_id=env["VARSITY_AZURE_SUBSCRIPTION_ID"],
        resource_group=env["VARSITY_AZURE_RESOURCE_GROUP"],
        task_job_name=env["VARSITY_TASK_JOB_NAME"],
        sandbox_job_name=env["VARSITY_SANDBOX_JOB_NAME"],
    )
    settlement = SettlementService(journal, github)
    gate_config = _validate_gate_env(env)
    queue_mode = _task_start_mode(env) == "queue"
    queue = (
        AzureAdmissionQueue(env["VARSITY_ADMISSION_QUEUE_URL"])
        if queue_mode
        else None
    )
    gate = SpendGate(
        AzureTableSpendStore(table_client),
        PriceTable.load_default(),
        ledger=AzureTableSpendLedger(table_client),
        unresolved=AzureTableUnresolvedRequestStore(table_client),
        task_cap_usd=gate_config.task_cap_usd,
        total_stop_usd=gate_config.total_stop_usd,
        deadline=gate_config.deadline,
    )
    receiver = ReceiverService(
        journal,
        fence,
        github,
        QueueTaskStarter(queue) if queue is not None else arm,
        # Receiver consults the same durable spend gate before
        # starting a job (issue #8): same unresolved-request flag
        # (issue #4) and same configured stop/cutoff (issue #13)
        # as the task gate, never defaults or an in-memory flag.
        # Prices are unused on this path; check_admission reads
        # only the flag and the total counter.
        gate=gate,
        repo_configs=_repo_configs(env),
        webhook_secret=env.get("VARSITY_WEBHOOK_SECRET", ""),
        # Operator kill path stops task executions through the same
        # ARM client that starts them (receiver holds the narrow
        # job-operator custom role on the task job, issue #12). In
        # queue mode there is no execution to stop: the fence
        # blocks the arm and the queue runner monitors it and
        # cancels the pipeline coroutine (issue #77); the cancel
        # result reports termination unverified (202) instead of
        # ARM-stopping a queue message id or claiming terminal.
        stopper=None if queue_mode else arm,
        task_job_name=env["VARSITY_TASK_JOB_NAME"],
        defer_running_to_claim=queue_mode,
    )
    reconciler = Reconciler(fence, settlement, receiver)
    return _Services(
        journal=journal,
        fence=fence,
        github=github,
        arm=arm,
        settlement=settlement,
        gate=gate,
        receiver=receiver,
        reconciler=reconciler,
        table_client=table_client,
        table_credential=table_credential,
        queue=queue,
    )


# -- receiver --------------------------------------------------------------


def _read_webhook_body(headers: Any, rfile: Any) -> bytes | None:
    """Bounded body read before HMAC; None means refuse the request.

    Content-Length is untrusted: negative, non-numeric, or over the
    cap is refused without reading, so one POST cannot OOM or hang
    the receiver.
    """
    raw_length = headers.get("Content-Length")
    if raw_length is None:
        return None
    try:
        length = int(raw_length)
    except ValueError:
        return None
    if length < 0 or length > _MAX_WEBHOOK_BYTES:
        return None
    body: bytes = rfile.read(length) if length > 0 else b""
    return body if len(body) == length else None


async def _cancel_from_env(
    env: Mapping[str, str], admission_id: str
) -> OperatorCancelResult:
    services = _build_services(env)
    try:
        return await services.receiver.cancel_admission(admission_id)
    finally:
        await services.close()


async def _global_stop_from_env(
    env: Mapping[str, str],
) -> OperatorGlobalStopResult:
    services = _build_services(env)
    try:
        return await services.receiver.global_stop()
    finally:
        await services.close()


def _operator_dispatch(
    path: str,
    body: bytes,
    *,
    secret: str,
    signature: str,
    cancel: Callable[[str], Coroutine[Any, Any, OperatorCancelResult]],
    global_stop: Callable[[], Coroutine[Any, Any, OperatorGlobalStopResult]],
) -> tuple[HTTPStatus, dict[str, Any]]:
    """Authenticated operator kill routes (issue #7), testable offline.

    shortcut: operator routes reuse the webhook HMAC secret, the
    same credential that already authenticates /reconcile and can
    forge admission webhooks, so no new secret needs provisioning
    before the owner can kill anything; upgrade to a dedicated
    operator secret if the webhook secret is ever shared wider.
    """
    if not verify_signature(secret, body, signature):
        return HTTPStatus.FORBIDDEN, {"error": "bad signature"}
    if path == "/cancel":
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        admission_id = (
            payload.get("admission_id") if isinstance(payload, dict) else None
        )
        if not isinstance(admission_id, str) or not admission_id.strip():
            return HTTPStatus.BAD_REQUEST, {
                "error": 'expected JSON {"admission_id": "..."}'
            }
        result = asyncio.run(cancel(admission_id))
        status = HTTPStatus.OK if result.terminal else HTTPStatus.ACCEPTED
        return status, {
            "admission_id": result.admission_id,
            "fence_state": result.fence_state,
            "terminal": result.terminal,
            "execution_stopped": result.execution_stopped,
            "termination_verified": result.termination_verified,
            "stop_error": result.stop_error,
        }
    if path == "/global-stop":
        stop_result = asyncio.run(global_stop())
        status = HTTPStatus.OK if stop_result.terminal else HTTPStatus.ACCEPTED
        return status, {
            "terminal": stop_result.terminal,
            "outcomes": [
                {
                    "admission_id": outcome.admission_id,
                    "fence_state": outcome.state.value,
                    "terminal": outcome.terminal,
                }
                for outcome in stop_result.outcomes
            ],
            "executions_stopped": stop_result.executions_stopped,
            "stop_errors": list(stop_result.stop_errors),
        }
    return HTTPStatus.NOT_FOUND, {"error": "not found"}


def _receiver_handler(
    env: Mapping[str, str],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return None  # never log deliveries, signatures, or secrets

        def _send(self, status: HTTPStatus, payload: Mapping[str, Any]) -> None:
            body = json.dumps(payload).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:  # noqa: N802
            try:
                if self.path in ("/", "/health"):
                    self._send(HTTPStatus.OK, {"status": "ok"})
                else:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
            except Exception:
                _LOG.exception("receiver GET dispatch failed")
                self._send(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"}
                )

        def do_POST(self) -> None:  # noqa: N802
            try:
                self.connection.settimeout(_WEBHOOK_READ_TIMEOUT_SECONDS)
                body = _read_webhook_body(self.headers, self.rfile)
                if body is None:
                    self._send(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"error": "body missing or too large"},
                    )
                    return
                if self.path == "/reconcile":
                    signature = self.headers.get("X-Hub-Signature-256") or ""
                    if not verify_signature(
                        env["VARSITY_WEBHOOK_SECRET"], body, signature
                    ):
                        self._send(HTTPStatus.FORBIDDEN, {"error": "bad signature"})
                        return
                    summary = asyncio.run(_reconcile_from_env(env))
                    self._send(HTTPStatus.OK, {"reconcile": summary})
                    return
                if self.path in ("/cancel", "/global-stop"):
                    status, payload = _operator_dispatch(
                        self.path,
                        body,
                        secret=env["VARSITY_WEBHOOK_SECRET"],
                        signature=self.headers.get("X-Hub-Signature-256") or "",
                        cancel=lambda admission_id: _cancel_from_env(
                            env, admission_id
                        ),
                        global_stop=lambda: _global_stop_from_env(env),
                    )
                    self._send(status, payload)
                    return
                if self.path not in ("/", "/webhook"):
                    self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return

                async def handle() -> Any:
                    services = _build_services(env)
                    try:
                        return await services.receiver.handle_delivery(
                            body,
                            signature=self.headers.get("X-Hub-Signature-256") or "",
                            event=self.headers.get("X-GitHub-Event") or "",
                            delivery_id=self.headers.get("X-GitHub-Delivery") or "",
                        )
                    finally:
                        await services.close()

                result = asyncio.run(handle())
                self._send(
                    result.status,
                    {
                        "disposition": result.disposition,
                        "admission_id": result.admission_id,
                    },
                )
            except Exception:
                _LOG.exception("receiver POST dispatch failed")
                self._send(
                    HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"}
                )

    return Handler


async def _reconcile_from_env(env: Mapping[str, str]) -> dict[str, int]:
    services = _build_services(env)
    try:
        summary = await services.reconciler.reconcile_once()
    finally:
        await services.close()
    return {
        "fence_outcomes": summary.fence_outcomes,
        "settlements_pending": summary.settlements_pending,
        "admissions_driven": summary.admissions_driven,
        "pulled": summary.pulled,
    }


def _startup_reconcile(env: Mapping[str, str]) -> None:
    """One reconcile/pull pass at startup: lost deliveries still admit.

    Periodic reconcile belongs to the scheduled Container Apps job
    (ca-varsity-reconcile), not an in-process polling loop.
    """
    try:
        asyncio.run(_reconcile_from_env(env))
    except Exception:
        _LOG.exception("receiver startup reconcile failed")


def receiver_main(
    environ: Mapping[str, str] | None = None,
    *,
    _serve: Callable[[Mapping[str, str]], int] | None = None,
) -> int:
    configure_logging()
    env = dict(os.environ if environ is None else environ)
    try:
        values = require_env(RECEIVER_REQUIRED_ENV, env)
        _validate_github_app_env(values)
        _validate_gate_env(env)
        _task_start_mode(env)
    except ConfigurationError as exc:
        print(f"varsity receiver: {exc}", file=sys.stderr)
        return 2
    if _serve is not None:
        return _serve(env)
    port = int(env.get("VARSITY_RECEIVER_PORT") or "8080")
    server = ThreadingHTTPServer(("0.0.0.0", port), _receiver_handler(env))
    server.daemon_threads = True
    threading.Thread(
        target=_startup_reconcile, args=(env,), daemon=True, name="varsity-startup"
    ).start()
    _LOG.info("varsity receiver listening on port %d", port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# -- task ------------------------------------------------------------------


def _sandbox_env_source(env: Mapping[str, str]) -> dict[str, str]:
    """The explicitly intended nonsecret inputs for the sandbox.

    The task env carries pipeline authority (the GitHub App private
    key above all); handing it whole to the sandbox factory made
    ``builder_env`` refuse every launch on the ``KEY`` marker
    (issue #5). Construct the map from the allowlist instead --
    ``builder_env`` keeps its fail-loud refusal for any caller that
    still tries to pass a credential through. Admission id and
    mailbox URLs are set by ``build_sandbox_spec`` itself.
    """
    return {name: env[name] for name in SANDBOX_ENV_ALLOWLIST if name in env}


def _factories(
    env: Mapping[str, str],
    services: _Services,
    sandbox_executions: list[str],
    config: Any,
) -> tuple[Any, Any]:
    """Workspace + sandbox factories, shared by pipeline and canary."""
    from varsity.pipeline import (
        make_local_workspace_factory,
        make_remote_sandbox_factory,
    )

    async def starter(spec: SandboxSpec) -> str:
        execution_id = await services.arm.start_sandbox(spec)
        sandbox_executions.append(execution_id)
        return execution_id

    async def stopper(execution_id: str) -> None:
        # Session close stops its execution (issue #12); drop it
        # from the cleanup list so task-end cleanup does not
        # re-stop a finished execution.
        await services.arm.stop_execution(
            env["VARSITY_SANDBOX_JOB_NAME"], execution_id
        )
        if execution_id in sandbox_executions:
            sandbox_executions.remove(execution_id)

    return (
        make_local_workspace_factory(
            Path(env.get("VARSITY_WORKSPACE_PARENT") or tempfile.gettempdir()),
            token_provider=services.github.installation_token,
            config=config,
        ),
        make_remote_sandbox_factory(
            blob_service=_blob_service_client(env["VARSITY_MAILBOX_BLOB_URL"]),
            container=env["VARSITY_MAILBOX_CONTAINER"],
            image=env["VARSITY_SANDBOX_IMAGE"],
            env_source=_sandbox_env_source(env),
            starter=starter,
            stopper=stopper,
            status_checker=lambda execution_id: services.arm.execution_status(
                env["VARSITY_SANDBOX_JOB_NAME"], execution_id
            ),
            transport=env.get("VARSITY_TRANSPORT") or "mailbox",
            sandbox_app_url=env.get("VARSITY_SANDBOX_APP_URL") or "",
            sandbox_app=config.sandbox_app,
            session_signing_key=env.get("VARSITY_SESSION_SIGNING_KEY") or "",
        ),
    )


def _build_pipeline_runner(
    env: Mapping[str, str],
    services: _Services,
    sandbox_executions: list[str],
) -> PipelineRunner:
    """Construct the pipeline exactly as run_task expects.

    Imports are function-level so the sandbox shell never loads
    pipeline/agent code before its secret-env check.
    """
    from dataclasses import replace

    from varsity.agents import AgentConfig, build_role_agents
    from varsity.canary import scripted_role_models
    from varsity.canary_issue import is_canonical_generation
    from varsity.models import Admission
    from varsity.pipeline import Pipeline, PipelineConfig, run_task

    # Same gate instance services built (durable unresolved flag,
    # ledger, stop/cutoff): admission cost subtotals read the
    # ledger the pipeline writes (issue #94). The pipeline keeps
    # this gate for admission/deadline checks even on the scripted
    # canary; only the role agents drop it (gate=None there
    # requires FunctionModels, so no provider call can spend).
    gate = services.gate
    base_config = PipelineConfig.from_env(env)
    repo_configs = _repo_configs(env)

    async def runner(record: AdmissionRecord) -> Any:
        repo_config = record.repo_config or repo_configs.get(record.repo)
        if repo_config is None:
            raise ConfigurationError(
                f"no repository config for admitted repo {record.repo!r}"
            )
        # Selection is per admission, from the journaled
        # generation alone: exact canonical title+body digest ->
        # scripted queue canary; anything else -> real models.
        # Shared by the queue consumer and the job path, so the
        # canary proves whichever transport admitted it -- but
        # only over the http sandbox transport it exists to
        # prove. Canonical on mailbox raises loud (journaled as
        # a stall by run_admission) instead of quietly running
        # the rollback path or, worse, real models.
        if is_canonical_generation(record.generation):
            if env.get("VARSITY_TRANSPORT") != "http":
                raise ConfigurationError(
                    "queue canary requires VARSITY_TRANSPORT=http, "
                    f"got {env.get('VARSITY_TRANSPORT') or 'mailbox'!r}; "
                    "refusing to run the canonical issue on the "
                    "mailbox transport"
                )
            agents = build_role_agents(
                None,
                AgentConfig.from_env(env),
                models=scripted_role_models(full=False),
            )
            config = replace(
                _pipeline_config_for_repo(base_config, repo_config),
                auto_merge_arming=False,
                queue_canary=True,
            )
        else:
            agents = build_role_agents(gate, AgentConfig.from_env(env))
            config = _pipeline_config_for_repo(base_config, repo_config)
        workspace_factory, sandbox_factory = _factories(
            env, services, sandbox_executions, config
        )
        pipeline = Pipeline(
            github=services.github,
            gate=gate,
            fence=services.fence,
            agents=agents,
            workspace_factory=workspace_factory,
            sandbox_factory=sandbox_factory,
            config=config,
        )
        admission = Admission(
            admission_id=record.admission_id,
            repo=record.repo,
            issue_number=record.issue_number,
            repo_config=repo_config,
        )
        return await run_task(admission, pipeline)

    return runner


async def _task_from_env(env: Mapping[str, str]) -> int:
    if env.get("VARSITY_TASK_MODE") == "smoke":
        from varsity.smoke import run_smoke

        table_client = _table_client(env["VARSITY_SPEND_TABLE_URL"])
        table_credential = getattr(table_client, "credential", None)

        async def close_smoke_resources() -> None:
            try:
                await table_client.close()
            finally:
                if table_credential is not None:
                    await table_credential.close()

        try:
            return await run_smoke(env, table_client=table_client)
        finally:
            await _finish_cleanup(close_smoke_resources())
    services = _build_services(env)
    try:
        if env.get("VARSITY_TASK_MODE") == "canary":
            from varsity.canary import run_canary
            from varsity.pipeline import PipelineConfig

            executions: list[str] = []
            repo = env.get("VARSITY_GITHUB_REPO") or _DEFAULT_REPO
            repo_config = _repo_configs(env).get(repo)
            if repo_config is None:
                raise ConfigurationError(f"no repository config for {repo!r}")
            config = _pipeline_config_for_repo(
                PipelineConfig.from_env(env), repo_config
            )
            workspace_factory, sandbox_factory = _factories(
                env, services, executions, config
            )
            return await run_canary(
                repo=repo,
                github=services.github,
                workspace_factory=workspace_factory,
                sandbox_factory=sandbox_factory,
                discovery=env.get("VARSITY_TRANSPORT") == "http",
            )
        if env.get("VARSITY_TASK_MODE") == "reconcile":
            summary = await services.reconciler.reconcile_once()
            _LOG.info("task reconcile: %s", summary)
            return 0
        admission = await services.journal.get_admission(env["VARSITY_ADMISSION_ID"])
        if admission is None:
            print(
                f"varsity task: unknown admission {env['VARSITY_ADMISSION_ID']}",
                file=sys.stderr,
            )
            return 2
        sandbox_executions: list[str] = []
        context = AdmissionContext(
            admission=admission,
            journal=services.journal,
            github=services.github,
            settlement=services.settlement,
            arm=services.arm,
            fence=services.fence,
            sandbox_executions=sandbox_executions,
            cost_report=services.gate.cost_report,
        )
        result = await run_admission(
            context,
            _build_pipeline_runner(env, services, sandbox_executions),
            start_attempt=env["VARSITY_START_ATTEMPT"],
            execution_id=env.get("CONTAINER_APP_JOB_EXECUTION_NAME"),
            sandbox_job_name=env["VARSITY_SANDBOX_JOB_NAME"],
            dispatch_reconciliation=lambda: _dispatch_app_reconciliation(
                services.github
            ),
        )
        _LOG.info("task %s: %s", result.admission_id, result.disposition)
        return result.code
    finally:
        await services.close()


def task_main(
    environ: Mapping[str, str] | None = None,
    *,
    _run: Callable[[Mapping[str, str]], int] | None = None,
) -> int:
    configure_logging()
    env = dict(os.environ if environ is None else environ)
    # Reconcile mode is started by hand/liveness without an admission;
    # it still needs every other piece of configuration.
    required: tuple[str, ...] = TASK_REQUIRED_ENV
    if env.get("VARSITY_TASK_MODE") in {"reconcile", "smoke", "canary"}:
        required = tuple(
            name
            for name in TASK_REQUIRED_ENV
            if name
            not in {
                "VARSITY_ADMISSION_ID",
                "VARSITY_REPO",
                "VARSITY_ISSUE_NUMBER",
                "VARSITY_START_ATTEMPT",
            }
        )
    try:
        values = require_env(required, env)
        _validate_github_app_env(values)
        _validate_gate_env(env)
        _task_start_mode(env)
        if env.get("VARSITY_TASK_MODE") not in {"reconcile", "smoke", "canary"}:
            if not env["VARSITY_ISSUE_NUMBER"].isdigit():
                raise ConfigurationError("VARSITY_ISSUE_NUMBER must be numeric")
        # Validate the sandbox launch contract before any planner
        # spend: a tag-form image can never start a sandbox
        # (issue #5). Reconcile/smoke launch nothing; canary does.
        if env.get("VARSITY_TASK_MODE") not in {"reconcile", "smoke"}:
            if not is_digest_pinned_image(env["VARSITY_SANDBOX_IMAGE"]):
                raise ConfigurationError(
                    "VARSITY_SANDBOX_IMAGE must be digest-pinned "
                    "(<image>@sha256:<64 hex>), got "
                    f"{env['VARSITY_SANDBOX_IMAGE']!r}"
                )
    except ConfigurationError as exc:
        print(f"varsity task: {exc}", file=sys.stderr)
        return 2
    if _run is not None:
        return _run(env)
    try:
        return asyncio.run(_task_from_env(env))
    except ConfigurationError as exc:
        print(f"varsity task: {exc}", file=sys.stderr)
        return 2


# -- task app (scale-to-zero) ----------------------------------------------


async def _run_queued_admission(
    env: Mapping[str, str],
    admission_id: str,
    generation: str,
    start_attempt: str,
    message_id: str,
    on_claim: Callable[[str], None],
) -> str:
    """Run one dequeued admission through the existing seam.

    Fresh services per admission (design section 6: no module-level
    or process-level state carries across admissions on a warm
    replica). The journal is the truth: unknown, generation-
    mismatched, refused, or settled messages run nothing; the CAS
    claim inside run_admission decides duplicate deliveries.
    """
    services = _build_services(env)
    try:
        admission = await services.journal.get_admission(admission_id)
        if admission is None:
            return "unknown_admission"
        if admission.generation != generation:
            return "generation_mismatch"
        if admission.status in (AdmissionStatus.REFUSED, AdmissionStatus.SETTLED):
            return admission.status.value
        if admission.start_attempt != start_attempt:
            # Stale/redelivered message for a superseded attempt:
            # run nothing; reconcile drives the current attempt.
            return "duplicate_execution"
        sandbox_executions: list[str] = []
        context = AdmissionContext(
            admission=admission,
            journal=services.journal,
            github=services.github,
            settlement=services.settlement,
            arm=services.arm,
            fence=services.fence,
            sandbox_executions=sandbox_executions,
            cost_report=services.gate.cost_report,
        )
        result = await run_admission(
            context,
            _build_pipeline_runner(env, services, sandbox_executions),
            start_attempt=start_attempt,
            execution_id=f"queue:{message_id}",
            sandbox_job_name=env["VARSITY_SANDBOX_JOB_NAME"],
            on_claim=on_claim,
            dispatch_reconciliation=lambda: _dispatch_app_reconciliation(
                services.github
            ),
        )
        return result.disposition
    finally:
        await services.close()


async def _journal_stall_from_env(
    env: Mapping[str, str], admission_id: str, claim_id: str
) -> None:
    """SIGTERM best effort: stall-journal this runner's exact claim.

    Called by the consumer only after the runner is cancelled and
    awaited; ``journal_stall`` re-checks RUNNING + exact claim ID
    atomically with the outcome write (issue #80).
    """
    services = _build_services(env)
    try:
        admission = await services.journal.get_admission(admission_id)
        if admission is None:
            return
        context = AdmissionContext(
            admission=admission,
            journal=services.journal,
            github=services.github,
            settlement=services.settlement,
            arm=None,
            cost_report=services.gate.cost_report,
        )
        await journal_stall(
            context,
            "task app SIGTERM (scale-in/rollover) mid-run",
            claim_id=claim_id,
        )
    finally:
        await services.close()


async def _task_app_from_env(env: Mapping[str, str]) -> int:
    queue = AzureAdmissionQueue(env["VARSITY_ADMISSION_QUEUE_URL"])
    consumer = TaskQueueConsumer(
        queue,
        lambda admission_id, generation, start_attempt, message_id, on_claim: (
            _run_queued_admission(
                env,
                admission_id,
                generation,
                start_attempt,
                message_id,
                on_claim,
            )
        ),
        # Design section 6 wipe roots: the workspace area and $HOME.
        # The pipeline clones under VARSITY_WORKSPACE_PARENT, which
        # task_app_main defaults into /workspace so the wipe covers
        # every checkout this replica ever made.
        wipe_roots=[
            Path("/workspace"),
            Path(env.get("HOME") or "/home/varsity"),
        ],
        journal_stall=lambda admission_id, claim_id: (
            _journal_stall_from_env(env, admission_id, claim_id)
        ),
    )
    port = int(env.get("VARSITY_TASK_APP_PORT") or "8080")
    server = serve_task_app_http(port)
    threading.Thread(
        target=server.serve_forever, daemon=True, name="varsity-task-app-http"
    ).start()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, consumer.request_stop)
    _LOG.info("varsity task app listening on port %d, consuming queue", port)
    try:
        await consumer.run_forever()
    finally:
        server.shutdown()
        server.server_close()
        await queue.close()
    return 0


def task_app_main(
    environ: Mapping[str, str] | None = None,
    *,
    _run: Callable[[Mapping[str, str]], int] | None = None,
) -> int:
    configure_logging()
    env = dict(os.environ if environ is None else environ)
    try:
        values = require_env(TASK_APP_REQUIRED_ENV, env)
        _validate_github_app_env(values)
        _validate_gate_env(env)
        mode_env = {**env, "VARSITY_TASK_TRANSPORT": env.get("VARSITY_TASK_TRANSPORT") or "queue"}
        if _task_start_mode(mode_env) != "queue":
            raise ConfigurationError(
                "varsity task app requires VARSITY_TASK_TRANSPORT=queue "
                "(or unset); job mode is varsity.task"
            )
        if not is_digest_pinned_image(env["VARSITY_SANDBOX_IMAGE"]):
            raise ConfigurationError(
                "VARSITY_SANDBOX_IMAGE must be digest-pinned "
                "(<image>@sha256:<64 hex>), got "
                f"{env['VARSITY_SANDBOX_IMAGE']!r}"
            )
        port = env.get("VARSITY_TASK_APP_PORT") or "8080"
        if not port.isdigit():
            raise ConfigurationError("VARSITY_TASK_APP_PORT must be numeric")
    except ConfigurationError as exc:
        print(f"varsity task app: {exc}", file=sys.stderr)
        return 2
    # Admission identity is queue/journal-carried; make sure a stale
    # job-style env cannot leak into services or the sandbox spec.
    for name in (
        "VARSITY_ADMISSION_ID",
        "VARSITY_REPO",
        "VARSITY_ISSUE_NUMBER",
        "VARSITY_START_ATTEMPT",
    ):
        env.pop(name, None)
    env.setdefault("VARSITY_WORKSPACE_PARENT", "/workspace")
    if _run is not None:
        return _run(env)
    try:
        return asyncio.run(_task_app_from_env(env))
    except ConfigurationError as exc:
        print(f"varsity task app: {exc}", file=sys.stderr)
        return 2


# -- sandbox ---------------------------------------------------------------


def sandbox_main(environ: Mapping[str, str] | None = None) -> int:
    """Sandbox entrypoint: refuse authority, then serve the mailbox.

    The worker itself lives in varsity.sandbox_worker; this shell is
    the boundary check in front of it (spike #3).
    """
    configure_logging()
    env = os.environ if environ is None else environ
    leaked = [
        name
        for name in env
        if name not in BASE_IMAGE_ENV_NAMES
        and name not in SERVER_ONLY_ENV_NAMES
        and any(marker in name for marker in SANDBOX_SECRET_MARKERS)
    ]
    if leaked:
        print(
            "varsity sandbox: refusing to run with secret-looking "
            "environment present: " + ", ".join(sorted(leaked)),
            file=sys.stderr,
        )
        return 2
    if env.get("VARSITY_SANDBOX_MODE") == "app":
        if not env.get("VARSITY_SESSION_PUBLIC_KEY", "").strip():
            print("varsity sandbox: missing VARSITY_SESSION_PUBLIC_KEY", file=sys.stderr)
            return 2
        from varsity.sandbox_http import main as http_main
        http_main(env)
        return 0
    missing = [
        name
        for name in (
            "VARSITY_MAILBOX_REQUEST_URL",
            "VARSITY_MAILBOX_RESPONSE_URL",
            "VARSITY_CHECKOUT_URL",
        )
        if not env.get(name, "").strip()
    ]
    if missing:
        print(
            "varsity sandbox: missing required environment: " + ", ".join(missing),
            file=sys.stderr,
        )
        return 2
    from varsity.sandbox_worker import main as worker_main

    worker_main()
    return 0
