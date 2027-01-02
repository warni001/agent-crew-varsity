"""GitHub App identity + client: fake-transport proof tests (offline).

No live GitHub calls. The fake transport records every request and
answers from scripted handlers; the fence conformance test drives the
real KillFence over the real client against simulated GitHub
auto-merge semantics (armed + requirements met => merged).
"""

import base64
import json
from collections.abc import Callable, Mapping
from inspect import signature
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from varsity.fence import FenceState, InMemoryFenceStore, KillFence
from varsity.github import (
    GitHubAppAuth,
    GitHubAppConfig,
    GitHubAuthError,
    GitHubClient,
    GitHubConfigError,
    GitHubEffects,
    GitHubError,
    GitHubGraphQLError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubTransientError,
    GitHubValidationError,
    HttpResponse,
    ReviewEvent,
    TransportError,
)

REPO = "warni001/agent-crew-varsity"
NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
TOKEN = "ghs_faketokenvalue"


def _pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


PEM = _pem()


def _config() -> GitHubAppConfig:
    return GitHubAppConfig(app_id="12345", installation_id=7, private_key_pem=PEM)


def _json(
    status: int,
    payload: Any,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers=dict(headers or {}),
        body=json.dumps(payload).encode(),
    )


def _mint_ok(expires: datetime | None = None) -> HttpResponse:
    return _json(
        201,
        {
            "token": TOKEN,
            "expires_at": (expires or NOW + timedelta(hours=1)).isoformat(),
        },
    )


@dataclass
class Call:
    method: str
    url: str
    headers: Mapping[str, str]
    json_body: Mapping[str, Any] | None


Handler = Callable[[Call], HttpResponse]


@dataclass
class FakeTransport:
    handler: Handler
    calls: list[Call] = field(default_factory=list)

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None,
    ) -> HttpResponse:
        call = Call(method, url, headers, json_body)
        self.calls.append(call)
        return self.handler(call)


def _client(
    handler: Handler, *, now: Callable[[], datetime] | None = None
) -> tuple[GitHubClient, FakeTransport]:
    transport = FakeTransport(handler)

    async def no_sleep(_: float) -> None:
        return None

    auth = GitHubAppAuth(
        _config(), transport, now=now or (lambda: NOW), sleep=no_sleep
    )
    return GitHubClient(auth, transport, sleep=no_sleep), transport


def test_github_effects_contract_matches_client() -> None:
    interface_methods = {
        name: method
        for name, method in vars(GitHubEffects).items()
        if not name.startswith("_") and callable(method)
    }
    client_methods = {
        name: method
        for name, method in vars(GitHubClient).items()
        if not name.startswith("_") and callable(method)
    }
    assert interface_methods.keys() == client_methods.keys()
    for name, interface_method in interface_methods.items():
        assert signature(interface_method) == signature(client_methods[name])


def _with_mint(handler: Handler) -> Handler:
    def routed(call: Call) -> HttpResponse:
        if call.url.endswith("/app/installations/7/access_tokens"):
            return _mint_ok()
        return handler(call)

    return routed


# -- config ---------------------------------------------------------------


def test_config_from_env_names_missing_vars() -> None:
    with pytest.raises(GitHubConfigError, match="VARSITY_GITHUB_APP_ID"):
        GitHubAppConfig.from_env({})


def test_config_from_env_escaped_pem_and_bad_installation() -> None:
    env = {
        "VARSITY_GITHUB_APP_ID": "12345",
        "VARSITY_GITHUB_INSTALLATION_ID": "7",
        "VARSITY_GITHUB_APP_PRIVATE_KEY": PEM.replace("\n", "\\n"),
    }
    config = GitHubAppConfig.from_env(env)
    assert config.installation_id == 7
    assert "\n" in config.private_key_pem
    assert PEM not in repr(config)  # PEM never reprs/logs
    env["VARSITY_GITHUB_INSTALLATION_ID"] = "seven"
    with pytest.raises(GitHubConfigError, match="positive integer"):
        GitHubAppConfig.from_env(env)


def test_config_rejects_non_positive_ids_and_bad_pem() -> None:
    base = {
        "VARSITY_GITHUB_APP_ID": "12345",
        "VARSITY_GITHUB_INSTALLATION_ID": "7",
        "VARSITY_GITHUB_APP_PRIVATE_KEY": PEM,
    }
    for name, bad in (
        ("VARSITY_GITHUB_APP_ID", "0"),
        ("VARSITY_GITHUB_APP_ID", "-1"),
        ("VARSITY_GITHUB_APP_ID", "12a45"),
        ("VARSITY_GITHUB_INSTALLATION_ID", "0"),
        ("VARSITY_GITHUB_INSTALLATION_ID", "-3"),
        ("VARSITY_GITHUB_INSTALLATION_ID", "7_0"),
        ("VARSITY_GITHUB_INSTALLATION_ID", "+7"),
    ):
        with pytest.raises(GitHubConfigError, match="positive integer"):
            GitHubAppConfig.from_env({**base, name: bad})
    with pytest.raises(GitHubConfigError, match="PEM"):
        GitHubAppConfig.from_env(
            {**base, "VARSITY_GITHUB_APP_PRIVATE_KEY": "not a pem"}
        )
    # Direct construction validates too: one validator, every path.
    with pytest.raises(GitHubConfigError, match="positive integer"):
        GitHubAppConfig(app_id="0", installation_id=7, private_key_pem=PEM)
    with pytest.raises(GitHubConfigError, match="positive integer"):
        GitHubAppConfig(app_id="12345", installation_id=0, private_key_pem=PEM)
    # Non-ASCII digits and bool are not positive integers here.
    with pytest.raises(GitHubConfigError, match="positive integer"):
        GitHubAppConfig(app_id="\u0667", installation_id=7, private_key_pem=PEM)
    with pytest.raises(GitHubConfigError, match="positive integer"):
        GitHubAppConfig(
            app_id="12345", installation_id=True, private_key_pem=PEM
        )


async def test_encrypted_pem_is_typed_config_error() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encrypted = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"hunter2"),
    ).decode()
    config = GitHubAppConfig(
        app_id="12345", installation_id=7, private_key_pem=encrypted
    )
    auth = GitHubAppAuth(
        config, FakeTransport(lambda call: _mint_ok()), now=lambda: NOW
    )
    with pytest.raises(GitHubConfigError, match="not a loadable PEM"):
        await auth.token()


# -- JWT + token lifecycle --------------------------------------------------


async def test_jwt_claims_and_signature() -> None:
    seen: list[Call] = []

    def handler(call: Call) -> HttpResponse:
        seen.append(call)
        return _mint_ok()

    transport = FakeTransport(handler)
    auth = GitHubAppAuth(_config(), transport, now=lambda: NOW)
    assert await auth.token() == TOKEN

    jwt = seen[0].headers["Authorization"].removeprefix("Bearer ")
    header_b64, claims_b64, signature_b64 = jwt.split(".")

    def decode(segment: str) -> Any:
        return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))

    assert decode(header_b64) == {"alg": "RS256", "typ": "JWT"}
    claims = decode(claims_b64)
    assert claims["iss"] == "12345"
    assert claims["iat"] == int((NOW - timedelta(seconds=60)).timestamp())
    # GitHub limit: exp at most 10 minutes after iat.
    assert 0 < claims["exp"] - claims["iat"] <= 600

    public_key = serialization.load_pem_private_key(
        PEM.encode(), password=None
    ).public_key()
    assert isinstance(public_key, rsa.RSAPublicKey)
    public_key.verify(
        base64.urlsafe_b64decode(signature_b64 + "=" * (-len(signature_b64) % 4)),
        f"{header_b64}.{claims_b64}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


async def test_token_cache_refresh_and_revoke() -> None:
    clock = {"now": NOW}
    mints = 0
    deletes = 0

    def handler(call: Call) -> HttpResponse:
        nonlocal mints, deletes
        if call.method == "DELETE":
            deletes += 1
            return HttpResponse(status=204, headers={}, body=b"")
        mints += 1
        return _mint_ok(expires=clock["now"] + timedelta(hours=1))

    transport = FakeTransport(handler)

    async def no_sleep(_: float) -> None:
        return None

    auth = GitHubAppAuth(
        _config(), transport, now=lambda: clock["now"], sleep=no_sleep
    )
    await auth.revoke()  # nothing minted: no-op, no call
    assert transport.calls == []

    assert await auth.token() == TOKEN
    assert await auth.token() == TOKEN
    assert mints == 1  # cached

    clock["now"] = NOW + timedelta(minutes=56)  # inside refresh window
    assert await auth.token() == TOKEN
    assert mints == 2

    await auth.revoke()
    assert deletes == 1
    assert await auth.token() == TOKEN  # fresh mint after revoke
    assert mints == 3


async def test_mint_auth_failure_never_retried() -> None:
    def handler(call: Call) -> HttpResponse:
        return _json(401, {"message": "Bad credentials"})

    client, transport = _client(handler)
    with pytest.raises(GitHubAuthError):
        await client.get_issue(REPO, 1)
    assert len(transport.calls) == 1  # mint attempted once, no retry


async def test_mint_transient_retries_then_succeeds() -> None:
    attempts = 0

    def handler(call: Call) -> HttpResponse:
        nonlocal attempts
        if call.url.endswith("/access_tokens"):
            attempts += 1
            if attempts < 3:
                return _json(502, {"message": "Bad gateway"})
            return _mint_ok()
        return _json(404, {"message": "Not Found"})

    client, _ = _client(handler)
    with pytest.raises(GitHubNotFoundError):
        await client.get_issue(REPO, 1)
    assert attempts == 3


# -- error mapping + retry policy --------------------------------------------


@pytest.mark.parametrize(
    ("status", "payload", "headers", "error"),
    [
        (401, {"message": "Bad credentials"}, {}, GitHubAuthError),
        (403, {"message": "Resource not accessible"}, {}, GitHubPermissionError),
        (404, {"message": "Not Found"}, {}, GitHubNotFoundError),
        (422, {"message": "Validation Failed"}, {}, GitHubValidationError),
    ],
)
async def test_error_mapping(
    status: int,
    payload: dict[str, Any],
    headers: dict[str, str],
    error: type[Exception],
) -> None:
    client, _ = _client(_with_mint(lambda call: _json(status, payload, headers)))
    with pytest.raises(error) as excinfo:
        await client.get_issue(REPO, 1)
    assert TOKEN not in str(excinfo.value)


async def test_rate_limit_carries_retry_after() -> None:
    def handler(call: Call) -> HttpResponse:
        return _json(
            429,
            {"message": "secondary rate limit"},
            {"retry-after": "120"},
        )

    client, transport = _client(_with_mint(handler))
    with pytest.raises(GitHubRateLimitError) as excinfo:
        await client.get_issue(REPO, 1)
    assert excinfo.value.retry_after == 120.0
    # Rate limits are not blind-retried inside the client.
    assert len([c for c in transport.calls if c.method == "GET"]) == 1


async def test_idempotent_get_retries_transient() -> None:
    gets = 0

    def handler(call: Call) -> HttpResponse:
        nonlocal gets
        gets += 1
        if gets == 1:
            raise TransportError("connection reset")
        return _json(
            200,
            {
                "number": 1,
                "title": "t",
                "body": None,
                "state": "open",
                "labels": [{"name": "crew-task"}],
                "html_url": "https://example.invalid/1",
                "updated_at": NOW.isoformat(),
            },
        )

    client, _ = _client(_with_mint(handler))
    issue = await client.get_issue(REPO, 1)
    assert issue.labels == ["crew-task"]
    assert issue.body == ""  # null body normalized
    assert gets == 2


async def test_comment_write_never_retried() -> None:
    posts = 0

    def handler(call: Call) -> HttpResponse:
        nonlocal posts
        posts += 1
        return _json(500, {"message": "boom"})

    client, _ = _client(_with_mint(handler))
    with pytest.raises(GitHubTransientError):
        await client.create_issue_comment(REPO, 1, "done")
    assert posts == 1  # ambiguous write: reconcile by reading, not reposting


# -- payload parsing + surface ------------------------------------------------


def _pr_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": 42,
        "title": "task",
        "state": "open",
        "draft": False,
        "merged": False,
        "merged_at": None,
        "node_id": "PR_node42",
        "html_url": "https://example.invalid/pr/42",
        "user": {"login": "agent-crew-varsity[bot]", "type": "Bot"},
        "head": {"ref": "crew/task-1", "sha": "abc123"},
        "base": {"ref": "main", "sha": "def456"},
        "mergeable": True,
        "mergeable_state": "clean",
        "auto_merge": None,
    }
    payload.update(overrides)
    return payload


async def test_pr_parsing_and_list_by_head_exact_filter() -> None:
    def handler(call: Call) -> HttpResponse:
        assert "head=warni001%3Acrew%2Ftask-1" in call.url
        return _json(
            200,
            [
                _pr_payload(),
                _pr_payload(
                    number=43, head={"ref": "crew/task-10", "sha": "zzz"}
                ),
            ],
        )

    client, _ = _client(_with_mint(handler))
    prs = await client.list_pull_requests_by_head(REPO, "crew/task-1")
    assert [pr.number for pr in prs] == [42]
    assert prs[0].head_sha == "abc123"
    assert not prs[0].auto_merge_armed
    assert not prs[0].is_merged


async def test_branch_exists_and_label_removal_404() -> None:
    def handler(call: Call) -> HttpResponse:
        return _json(404, {"message": "Not Found"})

    client, _ = _client(_with_mint(handler))
    assert await client.branch_exists(REPO, "crew/task-1") is False
    await client.remove_label(REPO, 1, "crew-task")  # absent = success


async def test_review_and_checks_and_merge_payloads() -> None:
    def handler(call: Call) -> HttpResponse:
        if call.url.endswith("/reviews"):
            assert call.json_body is not None
            assert call.json_body["event"] == "APPROVE"
            assert call.json_body["commit_id"] == "abc123"
            return _json(
                200,
                {
                    "id": 9,
                    "state": "APPROVED",
                    "commit_id": "abc123",
                    "html_url": "https://example.invalid/r/9",
                },
            )
        if "/check-runs" in call.url:
            return _json(
                200,
                {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "name": "test",
                            "status": "completed",
                            "conclusion": "success",
                            "html_url": "https://example.invalid/c/1",
                        }
                    ],
                },
            )
        if call.url.endswith("/merge"):
            assert call.json_body == {"sha": "abc123", "merge_method": "merge"}
            return _json(200, {"sha": "m1", "merged": True, "message": "ok"})
        raise AssertionError(call.url)

    client, _ = _client(_with_mint(handler))
    review = await client.submit_review(
        REPO, 42, event=ReviewEvent.APPROVE, body="lgtm", commit_id="abc123"
    )
    assert review.state == "APPROVED"
    runs = await client.list_check_runs(REPO, "abc123")
    assert runs[0].conclusion == "success"
    result = await client.merge_pull_request(REPO, 42, head_sha="abc123")
    assert result.merged


async def test_repository_dispatch_uses_installation_token_and_event_only() -> None:
    event_type = "container-app-reconcile"

    def handler(call: Call) -> HttpResponse:
        assert call.method == "POST"
        assert call.url == f"https://api.github.com/repos/{REPO}/dispatches"
        assert call.json_body == {"event_type": event_type}
        assert call.headers["Authorization"] == f"Bearer {TOKEN}"
        return HttpResponse(status=204, headers={}, body=b"")

    client, transport = _client(_with_mint(handler))
    await client.repository_dispatch(REPO, event_type=event_type)

    dispatches = [call for call in transport.calls if call.url.endswith("/dispatches")]
    assert len(dispatches) == 1
    # The POST uses the existing App token path: one mint, then dispatch.
    assert len(transport.calls) == 2


async def test_repository_dispatch_rejects_invalid_event_type_before_auth() -> None:
    client, transport = _client(_with_mint(lambda call: _json(204, {})))
    for event_type in ("", "   ", "x" * 101):
        with pytest.raises(ValueError, match="event_type"):
            await client.repository_dispatch(REPO, event_type=event_type)
    assert transport.calls == []


async def test_repo_shape_validated_before_any_call() -> None:
    client, transport = _client(_with_mint(lambda call: _json(200, {})))
    with pytest.raises(ValueError, match="owner/name"):
        await client.get_issue("not-a-repo", 1)
    assert transport.calls == []


async def test_graphql_errors_are_typed() -> None:
    def handler(call: Call) -> HttpResponse:
        if call.url.endswith("/graphql"):
            return _json(
                200,
                {"errors": [{"message": "Pull request is already merged"}]},
            )
        return _json(200, _pr_payload())

    client, _ = _client(_with_mint(handler))
    with pytest.raises(GitHubGraphQLError, match="already merged"):
        await client.arm_auto_merge(REPO, 42, "abc123")


# -- fence protocol conformance ------------------------------------------------


async def test_kill_fence_over_real_client_hard_stop() -> None:
    """Arm through the fence, discard it (hard death), cancel externally."""
    state = {"armed": False, "merged": False, "requirements_met": False}
    graphql_vars: list[Mapping[str, Any]] = []

    def handler(call: Call) -> HttpResponse:
        if call.url.endswith("/graphql"):
            assert call.json_body is not None
            query = str(call.json_body["query"])
            variables = call.json_body["variables"]
            assert isinstance(variables, dict)
            graphql_vars.append(variables)
            if "enablePullRequestAutoMerge" in query:
                state["armed"] = True
                if state["requirements_met"]:
                    state["merged"] = True
            else:
                state["armed"] = False
            return _json(200, {"data": {"ok": True}})
        return _json(
            200,
            _pr_payload(
                state="closed" if state["merged"] else "open",
                merged=state["merged"],
                merged_at=NOW.isoformat() if state["merged"] else None,
                auto_merge={"merge_method": "MERGE"} if state["armed"] else None,
            ),
        )

    client, _ = _client(_with_mint(handler))
    store = InMemoryFenceStore()
    fence = KillFence(store, client)
    await fence.admit("adm-1")
    record = await fence.arm_auto_merge(
        "adm-1", repo=REPO, pr_number=42, head_sha="abc123"
    )
    assert record.state is FenceState.ARMED
    assert state["armed"]
    # Arm was pinned to the approved head and the PR node id.
    assert graphql_vars[0]["oid"] == "abc123"
    assert graphql_vars[0]["id"] == "PR_node42"

    del fence  # hard death: no finally, no cooperation
    external = KillFence(store, client)
    outcome = await external.request_cancel("adm-1")
    assert outcome.state is FenceState.DISARMED_VERIFIED
    assert not state["armed"]

    state["requirements_met"] = True  # later CI-green must not merge
    assert not state["merged"]


# -- audit fix pass: revoke, truncation, payloads, transport -----------------


async def test_revoke_failure_keeps_handle_for_retry() -> None:
    deletes = 0
    mints = 0

    def handler(call: Call) -> HttpResponse:
        nonlocal deletes, mints
        if call.method == "DELETE":
            deletes += 1
            if deletes == 1:
                return _json(500, {"message": "boom"})
            if deletes == 2:
                raise TransportError("connection reset")
            return HttpResponse(status=204, headers={}, body=b"")
        mints += 1
        return _mint_ok()

    transport = FakeTransport(handler)

    async def no_sleep(_: float) -> None:
        return None

    auth = GitHubAppAuth(_config(), transport, now=lambda: NOW, sleep=no_sleep)
    assert await auth.token() == TOKEN

    # 5xx: typed transient, cache intact -- the handle survives.
    with pytest.raises(GitHubTransientError):
        await auth.revoke()
    assert await auth.token() == TOKEN
    assert mints == 1  # still the same cached token, not a fresh mint

    # Network failure: wrapped as transient, cache still intact.
    with pytest.raises(GitHubTransientError):
        await auth.revoke()
    assert await auth.token() == TOKEN
    assert mints == 1

    await auth.revoke()  # third attempt confirms; cache clears
    assert deletes == 3
    assert await auth.token() == TOKEN
    assert mints == 2  # fresh mint only after confirmed revoke


async def test_check_runs_truncation_raises() -> None:
    def handler(call: Call) -> HttpResponse:
        return _json(
            200,
            {
                "total_count": 101,
                "check_runs": [
                    {"name": "test", "status": "completed", "conclusion": "success"}
                ],
            },
        )

    client, _ = _client(_with_mint(handler))
    with pytest.raises(GitHubError, match="refusing to judge CI from a subset"):
        await client.list_check_runs(REPO, "abc123")


async def test_list_prs_full_page_raises() -> None:
    def handler(call: Call) -> HttpResponse:
        return _json(200, [_pr_payload(number=n) for n in range(100)])

    client, _ = _client(_with_mint(handler))
    with pytest.raises(GitHubError, match="may be truncated"):
        await client.list_pull_requests_by_head(REPO, "crew/task-1")


async def test_label_close_and_create_pr_payloads() -> None:
    seen: list[Call] = []

    def handler(call: Call) -> HttpResponse:
        seen.append(call)
        if call.url.endswith("/labels"):
            return _json(200, [{"name": "crew-task"}, {"name": "stalled"}])
        if call.method == "PATCH":
            return _json(
                200,
                {
                    "number": 1,
                    "title": "t",
                    "body": "b",
                    "state": "closed",
                    "labels": [],
                },
            )
        if call.url.endswith("/pulls"):
            return _json(201, _pr_payload())
        raise AssertionError(call.url)

    client, _ = _client(_with_mint(handler))
    labels = await client.add_labels(REPO, 1, ["stalled"])
    assert labels == ["crew-task", "stalled"]
    assert seen[-1].json_body == {"labels": ["stalled"]}

    issue = await client.close_issue(REPO, 1)
    assert issue.state == "closed"
    assert seen[-1].json_body == {"state": "closed"}

    pr = await client.create_pull_request(
        REPO, title="task", head="crew/task-1", base="main", body="body"
    )
    assert pr.number == 42
    # Draft by default (issue #10): ready only after tests+verdict.
    assert seen[-1].json_body == {
        "title": "task",
        "head": "crew/task-1",
        "base": "main",
        "body": "body",
        "draft": True,
    }
    assert pr.base_ref == "main"
    assert pr.author_login == "agent-crew-varsity[bot]"


async def test_graphql_transient_never_retried() -> None:
    graphql_posts = 0

    def handler(call: Call) -> HttpResponse:
        nonlocal graphql_posts
        if call.url.endswith("/graphql"):
            graphql_posts += 1
            return _json(500, {"message": "boom"})
        return _json(200, _pr_payload())

    client, _ = _client(_with_mint(handler))
    with pytest.raises(GitHubTransientError):
        await client.arm_auto_merge(REPO, 42, "abc123")
    # Arm is not idempotent: one attempt, fence verifies by reading.
    assert graphql_posts == 1


async def test_repo_charset_and_sha_quoting() -> None:
    client, transport = _client(_with_mint(lambda call: _json(200, {})))
    for bad in ("a/b?x=1", "a b/c", "a/..", "a/b/c", "a/b#frag", "a_b/c"):
        with pytest.raises(ValueError, match="owner/name"):
            await client.get_issue(bad, 1)
    assert transport.calls == []

    def handler(call: Call) -> HttpResponse:
        assert "/commits/a%2Fb%3Fx/check-runs" in call.url
        return _json(200, {"total_count": 0, "check_runs": []})

    client, _ = _client(_with_mint(handler))
    assert await client.list_check_runs(REPO, "a/b?x") == []


# -- UrllibTransport (fake opener) --------------------------------------------


class _FakeHTTPResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


async def test_urllib_transport_success_and_json_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.request

    from varsity.github import UrllibTransport

    seen: dict[str, Any] = {}

    def fake_urlopen(request: Any, timeout: float) -> _FakeHTTPResponse:
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["data"] = request.data
        seen["headers"] = dict(request.header_items())
        seen["timeout"] = timeout
        return _FakeHTTPResponse(201, {"X-RateLimit-Remaining": "59"}, b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    transport = UrllibTransport()
    response = await transport.request(
        "POST",
        "https://api.github.com/x",
        headers={"Authorization": "Bearer t"},
        json_body={"a": 1},
    )
    assert response.status == 201
    assert response.headers == {"x-ratelimit-remaining": "59"}  # lowercased
    assert response.body == b"{}"
    assert seen["method"] == "POST"
    assert json.loads(seen["data"]) == {"a": 1}
    assert seen["headers"]["Content-type"] == "application/json"
    assert seen["timeout"] == 30.0


async def test_urllib_transport_http_error_is_response_not_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error
    import urllib.request
    from email.message import Message

    from varsity.github import UrllibTransport

    def fake_urlopen(request: Any, timeout: float) -> Any:
        headers = Message()
        headers["Retry-After"] = "60"
        raise urllib.error.HTTPError(
            request.full_url, 429, "rate limited", headers, io.BytesIO(b"slow down")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    response = await UrllibTransport().request(
        "GET", "https://api.github.com/x", headers={}, json_body=None
    )
    assert response.status == 429
    assert response.headers["retry-after"] == "60"
    assert response.body == b"slow down"


async def test_urllib_transport_network_failure_raises_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error
    import urllib.request

    from varsity.github import UrllibTransport

    def fake_urlopen(request: Any, timeout: float) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(TransportError, match="connection refused"):
        await UrllibTransport().request(
            "GET", "https://api.github.com/x", headers={}, json_body=None
        )
async def test_list_issues_and_comments_for_settlement() -> None:
    def handler(call: Call) -> HttpResponse:
        if "/comments" in call.url:
            return _json(
                200,
                [
                    {
                        "id": 1,
                        "body": "done <!-- marker -->",
                        "html_url": "https://example.invalid/c1",
                        "created_at": NOW.isoformat(),
                    }
                ],
            )
        return _json(
            200,
            [
                {
                    "number": 7,
                    "title": "Task",
                    "body": "Body",
                    "state": "open",
                    "labels": [{"name": "crew-task"}],
                    "html_url": "https://example.invalid/issues/7",
                    "updated_at": NOW.isoformat(),
                }
            ],
        )

    client, transport = _client(_with_mint(handler))
    issues = await client.list_issues(REPO, label="crew-task")
    comments = await client.list_issue_comments(REPO, 7)
    assert [issue.number for issue in issues] == [7]
    assert issues[0].labels == ["crew-task"]
    assert "marker" in comments[0].body
    assert "labels=crew-task" in transport.calls[1].url


async def test_list_issues_paginates_past_page_one() -> None:
    """Issue #229: admission discovery finds issues past page one."""

    def issue(index: int) -> dict[str, Any]:
        return {
            "number": index,
            "title": f"Task {index}",
            "body": "Body",
            "state": "open",
            "labels": [{"name": "crew-task"}],
            "html_url": f"https://example.invalid/issues/{index}",
            "updated_at": NOW.isoformat(),
        }

    def handler(call: Call) -> HttpResponse:
        if "page=2" in call.url:
            return _json(200, [issue(101)])
        return _json(200, [issue(i) for i in range(1, 101)])

    client, transport = _client(_with_mint(handler))
    issues = await client.list_issues(REPO, label="crew-task")
    assert [item.number for item in issues] == list(range(1, 102))
    pages = [call.url for call in transport.calls if "/issues?" in call.url]
    assert len(pages) == 2
    assert "page=1" in pages[0]
    assert "page=2" in pages[1]


async def test_list_issue_comments_paginates_past_page_one() -> None:
    """Issue #11: settlement marker on page two must be found."""

    def comment(index: int, body: str) -> dict[str, Any]:
        return {
            "id": index,
            "body": body,
            "html_url": f"https://example.invalid/c{index}",
            "created_at": NOW.isoformat(),
        }

    def handler(call: Call) -> HttpResponse:
        if "page=2" in call.url:
            return _json(200, [comment(101, "done <!-- marker -->")])
        return _json(200, [comment(i, f"noise {i}") for i in range(1, 101)])

    client, transport = _client(_with_mint(handler))
    comments = await client.list_issue_comments(REPO, 7)
    assert len(comments) == 101
    assert "marker" in comments[-1].body
    pages = [call.url for call in transport.calls if "/comments" in call.url]
    assert len(pages) == 2
    assert "page=1" in pages[0]
    assert "page=2" in pages[1]


async def test_mark_ready_convert_draft_and_reviews_and_permission() -> None:
    # Issue #10 ship surface: GraphQL stage changes verified by
    # re-read, paginated reviews with authors, collaborator
    # permission (404 reads as none).
    state = {"draft": True}
    graphql: list[str] = []

    def handler(call: Call) -> HttpResponse:
        if call.url.endswith("/graphql"):
            assert call.json_body is not None
            query = str(call.json_body["query"])
            graphql.append(query)
            if "markPullRequestReadyForReview" in query:
                state["draft"] = False
            elif "convertPullRequestToDraft" in query:
                state["draft"] = True
            else:  # pragma: no cover - unexpected mutation
                raise AssertionError(query)
            return _json(200, {"data": {"ok": True}})
        if "/reviews" in call.url:
            page = 2 if "page=2" in call.url else 1
            if page == 1:
                return _json(
                    200,
                    [
                        {
                            "id": i,
                            "state": "COMMENTED",
                            "commit_id": "abc123",
                            "user": {"login": "muse-code-agent", "type": "User"},
                        }
                        for i in range(100)
                    ],
                )
            return _json(
                200,
                [
                    {
                        "id": 100,
                        "state": "APPROVED",
                        "commit_id": "abc123",
                        "user": {"login": "muse-code-agent", "type": "User"},
                    }
                ],
            )
        if "/collaborators/muse-code-agent/permission" in call.url:
            return _json(200, {"permission": "write"})
        if "/collaborators/" in call.url:
            return _json(404, {"message": "Not Found"})
        return _json(200, _pr_payload(draft=state["draft"]))

    client, _ = _client(_with_mint(handler))
    pr = await client.mark_pull_request_ready(REPO, 42)
    assert not pr.draft
    pr = await client.convert_pull_request_to_draft(REPO, 42)
    assert pr.draft
    assert len(graphql) == 2

    reviews = await client.list_reviews(REPO, 42)
    assert len(reviews) == 101
    assert reviews[-1].state == "APPROVED"
    assert reviews[-1].author_login == "muse-code-agent"
    assert reviews[-1].commit_id == "abc123"

    assert await client.collaborator_permission(REPO, "muse-code-agent") == "write"
    assert await client.collaborator_permission(REPO, "outsider") == "none"
