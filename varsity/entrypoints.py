"""Entrypoints: receiver webhook service, task execution, sandbox worker.

Configuration contract (wired by infra/main.bicep, stored by
infra/deploy.sh, created per docs/github-app-setup.md):

- ``VARSITY_GITHUB_APP_ID`` / ``VARSITY_GITHUB_INSTALLATION_ID`` /
  ``VARSITY_GITHUB_APP_PRIVATE_KEY``: GitHub App identity on receiver
  and task; installation tokens are minted in code, never static.
- Receiver also gets ``VARSITY_WEBHOOK_SECRET``; task executions get
  admission identity (``VARSITY_ADMISSION_ID`` and friends) injected
  by the receiver's ARM start override.
- The sandbox gets none of this (spike #3): no identity, no secrets,
  allowlisted env only, and its entrypoint refuses secret-looking
  env outright.

Unconfigured fails loud naming missing variables, never values.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

from varsity.admission import (
    AdmissionContext,
    ArmJobClient,
    BlobMailboxCleaner,
    PipelineRunTask,
    ReceiverService,
    Reconciler,
    run_admission,
    verify_signature,
)
from varsity.control import AzureTableControlStore, ControlJournal
from varsity.fence import AzureTableFenceStore, KillFence
from varsity.github import GitHubClient
from varsity.settlement import SettlementService

_LOG = logging.getLogger(__name__)

_GITHUB_APP_ENV = (
    "VARSITY_GITHUB_APP_ID",
    "VARSITY_GITHUB_INSTALLATION_ID",
    "VARSITY_GITHUB_APP_PRIVATE_KEY",
)

RECEIVER_REQUIRED_ENV = (
    *_GITHUB_APP_ENV,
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
    "VARSITY_SPEND_TABLE_URL",
    "VARSITY_SANDBOX_JOB_NAME",
    "VARSITY_TASK_JOB_NAME",
    "VARSITY_AZURE_SUBSCRIPTION_ID",
    "VARSITY_AZURE_RESOURCE_GROUP",
    "VARSITY_MAILBOX_BLOB_URL",
    "VARSITY_MAILBOX_CONTAINER",
    "FOUNDRY_ENDPOINT",
    "AZURE_CLIENT_ID",
    "VARSITY_ADMISSION_ID",
    "VARSITY_REPO",
    "VARSITY_ISSUE_NUMBER",
    "VARSITY_START_ATTEMPT",
)

_SANDBOX_SECRET_MARKERS = (
    "TOKEN",
    "SECRET",
    "KEY",
    "PASSWORD",
    "CREDENTIAL",
    "CONNECTION_STRING",
)

_DEFAULT_REPO = "warni001/agent-crew-varsity"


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
    for name in ("VARSITY_GITHUB_APP_ID", "VARSITY_GITHUB_INSTALLATION_ID"):
        value = values[name].strip()
        if not value.isdigit() or int(value) <= 0:
            raise ConfigurationError(f"{name} must be a positive numeric ID")
    if "PRIVATE KEY-----" not in values["VARSITY_GITHUB_APP_PRIVATE_KEY"]:
        raise ConfigurationError(
            "VARSITY_GITHUB_APP_PRIVATE_KEY does not look like a PEM private key"
        )


def _table_client(table_url: str) -> Any:
    from azure.data.tables.aio import TableClient
    from azure.identity.aio import DefaultAzureCredential

    credential: Any = DefaultAzureCredential()
    return TableClient.from_table_url(table_url, credential=credential)


@dataclass
class _Services:
    journal: ControlJournal
    fence: KillFence
    github: GitHubClient
    arm: ArmJobClient
    settlement: SettlementService
    receiver: ReceiverService
    reconciler: Reconciler
    table_client: Any

    async def close(self) -> None:
        close = getattr(self.table_client, "close", None)
        if close is not None:
            await close()




def _build_services(
    env: Mapping[str, str], *, mailbox_cleaner: BlobMailboxCleaner | None
) -> _Services:
    table_client = _table_client(env["VARSITY_SPEND_TABLE_URL"])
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
    receiver = ReceiverService(
        journal,
        fence,
        github,
        arm,
        repo=env.get("VARSITY_GITHUB_REPO") or _DEFAULT_REPO,
        webhook_secret=env.get("VARSITY_WEBHOOK_SECRET", ""),
    )
    reconciler = Reconciler(
        journal,
        fence,
        settlement,
        receiver,
        mailbox_cleaner=mailbox_cleaner,
        arm=arm,
        sandbox_job_name=env["VARSITY_SANDBOX_JOB_NAME"],
    )
    return _Services(
        journal=journal,
        fence=fence,
        github=github,
        arm=arm,
        settlement=settlement,
        receiver=receiver,
        reconciler=reconciler,
        table_client=table_client,
    )


# -- receiver --------------------------------------------------------------


def _receiver_handler(
    env: Mapping[str, str],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return None  # never log deliveries, signatures, or secrets

        def _send(self, status: HTTPStatus, payload: Mapping[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path in ("/", "/health"):
                self._send(HTTPStatus.OK, {"status": "ok"})
            else:
                self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send(HTTPStatus.LENGTH_REQUIRED, {"error": "length required"})
                return
            body = self.rfile.read(length) if length > 0 else b""
            if self.path == "/reconcile":
                signature = self.headers.get("X-Hub-Signature-256") or ""
                if not verify_signature(env["VARSITY_WEBHOOK_SECRET"], body, signature):
                    self._send(HTTPStatus.FORBIDDEN, {"error": "bad signature"})
                    return
                summary = asyncio.run(_reconcile_from_env(env))
                self._send(HTTPStatus.OK, {"reconcile": summary})
                return
            if self.path not in ("/", "/webhook"):
                self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return

            async def handle() -> Any:
                services = _build_services(env, mailbox_cleaner=None)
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
                {"disposition": result.disposition, "admission_id": result.admission_id},
            )

    return Handler


async def _reconcile_from_env(env: Mapping[str, str]) -> dict[str, int]:
    services = _build_services(env, mailbox_cleaner=None)
    try:
        summary = await services.reconciler.reconcile_once()
    finally:
        await services.close()
    return {
        "fence_outcomes": summary.fence_outcomes,
        "settlements_pending": summary.settlements_pending,
        "admissions_driven": summary.admissions_driven,
        "pulled": summary.pulled,
        "mailbox_prefixes_cleaned": summary.mailbox_prefixes_cleaned,
        "orphan_mailbox_candidates": summary.orphan_mailbox_candidates,
    }


def _reconcile_loop(env: Mapping[str, str], stop: threading.Event) -> None:
    """Receiver timer: startup pull, then a liveness pass each minute."""
    while not stop.is_set():
        try:
            asyncio.run(_reconcile_from_env(env))
        except Exception:
            _LOG.exception("receiver reconcile pass failed")
        stop.wait(60)


def receiver_main(
    environ: Mapping[str, str] | None = None,
    *,
    _serve: Callable[[Mapping[str, str]], int] | None = None,
) -> int:
    env = dict(os.environ if environ is None else environ)
    try:
        values = require_env(RECEIVER_REQUIRED_ENV, env)
        _validate_github_app_env(values)
    except ConfigurationError as exc:
        print(f"varsity receiver: {exc}", file=sys.stderr)
        return 2
    if _serve is not None:
        return _serve(env)
    port = int(env.get("VARSITY_RECEIVER_PORT") or "8080")
    server = ThreadingHTTPServer(("0.0.0.0", port), _receiver_handler(env))
    server.daemon_threads = True
    stop = threading.Event()
    timer = threading.Thread(
        target=_reconcile_loop, args=(env, stop), daemon=True, name="varsity-reconcile"
    )
    timer.start()
    _LOG.info("varsity receiver listening on port %d", port)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


# -- task ------------------------------------------------------------------


def _load_pipeline_run_task() -> PipelineRunTask:
    """Slice B seam: varsity.pipeline.run_task(context) -> outcome."""
    try:
        module = importlib.import_module("varsity.pipeline")
    except ModuleNotFoundError as exc:
        raise ConfigurationError(
            "varsity.pipeline is not implemented yet; refusing to run as a stub"
        ) from exc
    run_task = getattr(module, "run_task", None)
    if not callable(run_task):
        raise ConfigurationError("varsity.pipeline.run_task is missing")
    return cast(PipelineRunTask, run_task)


async def _task_from_env(env: Mapping[str, str]) -> int:
    cleaner = BlobMailboxCleaner(
        env["VARSITY_MAILBOX_BLOB_URL"], env["VARSITY_MAILBOX_CONTAINER"]
    )
    services = _build_services(env, mailbox_cleaner=cleaner)
    try:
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
        context = AdmissionContext(
            admission=admission,
            journal=services.journal,
            fence=services.fence,
            github=services.github,
            settlement=services.settlement,
            arm=services.arm,
            env=env,
        )
        result = await run_admission(
            context,
            _load_pipeline_run_task(),
            start_attempt=env["VARSITY_START_ATTEMPT"],
            execution_id=env.get("CONTAINER_APP_JOB_EXECUTION_NAME"),
            mailbox_cleaner=cleaner,
            sandbox_job_name=env["VARSITY_SANDBOX_JOB_NAME"],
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
    env = dict(os.environ if environ is None else environ)
    # Reconcile mode is started by hand/liveness without an admission;
    # it still needs every other piece of configuration.
    required: tuple[str, ...] = TASK_REQUIRED_ENV
    if env.get("VARSITY_TASK_MODE") == "reconcile":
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
        if env.get("VARSITY_TASK_MODE") != "reconcile" and not env[
            "VARSITY_ISSUE_NUMBER"
        ].isdigit():
            raise ConfigurationError("VARSITY_ISSUE_NUMBER must be numeric")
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


# -- sandbox ---------------------------------------------------------------


def sandbox_main(environ: Mapping[str, str] | None = None) -> int:
    """Sandbox entrypoint: refuse authority, then serve the mailbox.

    The worker itself lives in varsity.sandbox_worker; this shell is
    the boundary check in front of it (spike #3).
    """
    env = os.environ if environ is None else environ
    leaked = [
        name
        for name in env
        if any(marker in name for marker in _SANDBOX_SECRET_MARKERS)
    ]
    if leaked:
        print(
            "varsity sandbox: refusing to run with secret-looking "
            "environment present: " + ", ".join(sorted(leaked)),
            file=sys.stderr,
        )
        return 2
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
