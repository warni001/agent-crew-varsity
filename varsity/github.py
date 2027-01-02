"""GitHub App identity + typed GitHub client (Phase 2, wave 1).

Attribution model unchanged from the old crew:
the crew acts as a GitHub App installation, not as a person and not
with a PAT. The App private key (PEM) mints a short-lived RS256 JWT;
the JWT mints an installation token (repo-scoped by the installation,
one-hour life); the token authorizes REST and GraphQL calls. The PEM
and tokens are never logged and never passed in argv -- they arrive
via secret env and live only in memory.

Error policy: typed and loud. Auth failure (401) and permission
failure (403) are never retried -- retrying cannot fix them and would
mask a broken identity. Bounded retry (3 attempts, backoff) applies
only to transient failures (5xx, network) and only on calls whose
idempotency is stated at the call site; non-idempotent writes
(comment, PR create, review, merge) are not retried, because a lost
response plus a retry duplicates the side effect. Callers reconcile
ambiguous writes by reading state back -- the same verify-by-reading
rule the kill fence uses for terminal state. Rate limiting raises
``GitHubRateLimitError`` with ``retry_after``; scheduling the wait is
the caller's decision, not a hidden sleep in the client.
shortcut: rate-limit wait left to caller, upgrade when a caller
actually schedules retries around secondary limits.

This module implements the canonical ``GitHubEffects`` protocol, including
``get_pull_request`` / ``arm_auto_merge`` / ``disarm_auto_merge``:
auto-merge arm/disarm are GraphQL mutations pinned to the approved
head SHA via ``expectedHeadOid``, and PR state is read back over REST
(``auto_merge`` non-null means armed). Fake-tested offline; no live
GitHub call has verified these shapes yet (spike #2's organic proof
covers provider fidelity for models, not this client -- first live
contact must watch for shape drift, which fails loud here rather
than silently misreading state).
"""

import asyncio
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from varsity.fence import PullRequestState

__all__ = [
    "CheckRun",
    "Comment",
    "GitHubAppConfig",
    "GitHubClient",
    "GitHubEffects",
    "GitHubError",
    "Issue",
    "MergeResult",
    "PullRequest",
    "Review",
]

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "agent-crew-varsity"

# GitHub rejects App JWTs with exp more than 10 minutes after iat.
_JWT_LIFETIME = timedelta(minutes=9)
# Tolerate clock skew between this process and GitHub.
_JWT_BACKDATE = timedelta(seconds=60)
# Installation tokens live one hour; refresh inside this window so a
# call never starts with a token that expires mid-flight.
_TOKEN_REFRESH_WINDOW = timedelta(minutes=5)
_MAX_ATTEMPTS = 3
_BACKOFF_SECONDS = (0.5, 1.0)


class GitHubError(RuntimeError):
    """Base for all client errors. Carries status/context, never secrets."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubConfigError(GitHubError):
    """Missing/invalid App identity configuration; fail before any call."""


class GitHubAuthError(GitHubError):
    """401: JWT or installation token rejected. Never retried."""


class GitHubPermissionError(GitHubError):
    """403: authenticated but not permitted (App permissions/installation)."""


class GitHubRateLimitError(GitHubError):
    """403/429 rate limit. ``retry_after`` seconds if GitHub stated one."""

    def __init__(
        self, message: str, *, status: int, retry_after: float | None
    ) -> None:
        super().__init__(message, status=status)
        self.retry_after = retry_after


class GitHubNotFoundError(GitHubError):
    """404: repo/issue/PR/branch absent -- or invisible to the installation."""


class GitHubValidationError(GitHubError):
    """422: GitHub rejected the payload (e.g. PR already exists for head)."""


class GitHubTransientError(GitHubError):
    """5xx/network after bounded retries, or ambiguous non-idempotent write.

    For non-idempotent writes this means the side effect may or may
    not have landed; reconcile by reading state, do not blind-retry.
    """


class GitHubGraphQLError(GitHubError):
    """GraphQL returned an errors array (HTTP 200, operation refused)."""


class TransportError(RuntimeError):
    """Network-level failure from the transport; mapped by the client."""


@dataclass(frozen=True, kw_only=True)
class GitHubAppConfig:
    """App identity. PEM via secret env; never logged, never in argv.

    This is the single GitHub-identity validator: every construction
    path validates, so entrypoints and deploy tooling align to these
    rules instead of re-checking their own copies. Contract:
    ``app_id`` and ``installation_id`` are positive integers (zero,
    negative, and non-numeric rejected); the PEM carries BEGIN /
    PRIVATE KEY markers. Loadability (encrypted, non-RSA) is proven
    at first JWT mint and raises ``GitHubConfigError`` there.
    """

    app_id: str
    installation_id: int
    private_key_pem: str = field(repr=False)

    def __post_init__(self) -> None:
        if not _is_positive_int(self.app_id):
            raise GitHubConfigError(
                "VARSITY_GITHUB_APP_ID must be a positive integer"
            )
        if (
            isinstance(self.installation_id, bool)
            or not isinstance(self.installation_id, int)
            or self.installation_id <= 0
        ):
            raise GitHubConfigError(
                "VARSITY_GITHUB_INSTALLATION_ID must be a positive integer"
            )
        pem = self.private_key_pem
        if "-----BEGIN" not in pem or "PRIVATE KEY-----" not in pem:
            raise GitHubConfigError(
                "VARSITY_GITHUB_APP_PRIVATE_KEY does not look like a PEM private key"
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "GitHubAppConfig":
        source = os.environ if env is None else env
        app_id = source.get("VARSITY_GITHUB_APP_ID", "").strip()
        installation_raw = source.get("VARSITY_GITHUB_INSTALLATION_ID", "").strip()
        pem = source.get("VARSITY_GITHUB_APP_PRIVATE_KEY", "")
        missing = [
            name
            for name, value in (
                ("VARSITY_GITHUB_APP_ID", app_id),
                ("VARSITY_GITHUB_INSTALLATION_ID", installation_raw),
                ("VARSITY_GITHUB_APP_PRIVATE_KEY", pem.strip()),
            )
            if not value
        ]
        if missing:
            raise GitHubConfigError(
                "missing GitHub App identity env: " + ", ".join(missing)
            )
        if not _is_positive_int(installation_raw):
            raise GitHubConfigError(
                "VARSITY_GITHUB_INSTALLATION_ID must be a positive integer"
            )
        # Secret stores often carry the PEM with escaped newlines.
        if "\\n" in pem and "\n" not in pem.strip():
            pem = pem.replace("\\n", "\n")
        return cls(
            app_id=app_id,
            installation_id=int(installation_raw),
            private_key_pem=pem,
        )


def _is_positive_int(raw: str) -> bool:
    # ASCII digits only: str.isdigit also accepts non-ASCII digits
    # (e.g. Arabic-Indic), and int() accepts "+7", "7_0", " 7".
    return raw.isascii() and raw.isdigit() and int(raw) > 0


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class HttpTransport(Protocol):
    """The slice of HTTP the client uses; faked in tests."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None,
    ) -> HttpResponse:
        """Perform one request. Raise TransportError on network failure."""
        ...


class UrllibTransport:
    """Stdlib transport; blocking I/O in a thread.

    shortcut: no connection pooling, upgrade if call volume ever
    makes per-request TLS setup measurable -- crew volume is a
    handful of calls per task, so pooling buys nothing today.
    """

    _TIMEOUT_SECONDS = 30.0

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None,
    ) -> HttpResponse:
        return await asyncio.to_thread(
            self._request_sync, method, url, headers, json_body
        )

    def _request_sync(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        json_body: Mapping[str, Any] | None,
    ) -> HttpResponse:
        data = None
        all_headers = dict(headers)
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            all_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            url, data=data, headers=all_headers, method=method
        )
        try:
            with urllib.request.urlopen(
                request, timeout=self._TIMEOUT_SECONDS
            ) as resp:
                return HttpResponse(
                    status=resp.status,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                    body=resp.read(),
                )
        except urllib.error.HTTPError as exc:
            # An HTTP status is a response, not a transport failure;
            # the client maps it to a typed error.
            return HttpResponse(
                status=exc.code,
                headers={k.lower(): v for k, v in exc.headers.items()},
                body=exc.read(),
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(f"{method} {url}: {exc}") from exc


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class _MintedToken(BaseModel):
    model_config = ConfigDict(extra="ignore")

    token: str
    expires_at: datetime


class GitHubAppAuth:
    """JWT -> installation token mint/cache/refresh/revoke.

    One instance per process. ``token()`` returns a cached token,
    minting or refreshing as needed; ``revoke()`` is explicit because
    token lifetime is the caller's lifecycle decision (revoke at
    batch end, as the old crew did). After ``revoke()``, the next
    ``token()`` mints fresh.
    """

    def __init__(
        self,
        config: GitHubAppConfig,
        transport: HttpTransport,
        *,
        now: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._now = now or (lambda: datetime.now(UTC))
        self._sleep = sleep or asyncio.sleep
        self._cached: _MintedToken | None = None
        self._lock = asyncio.Lock()

    def _jwt(self) -> str:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        issued = self._now() - _JWT_BACKDATE
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {
            "iss": self._config.app_id,
            "iat": int(issued.timestamp()),
            "exp": int((issued + _JWT_LIFETIME).timestamp()),
        }
        signing_input = (
            _b64url(json.dumps(header, separators=(",", ":")).encode())
            + "."
            + _b64url(json.dumps(claims, separators=(",", ":")).encode())
        ).encode("ascii")
        try:
            key = serialization.load_pem_private_key(
                self._config.private_key_pem.encode(), password=None
            )
        except (ValueError, TypeError) as exc:
            # ValueError: malformed PEM. TypeError: encrypted PEM with
            # no password supplied. Both are config errors, typed.
            raise GitHubConfigError(
                "VARSITY_GITHUB_APP_PRIVATE_KEY is not a loadable PEM key"
            ) from exc
        if not isinstance(key, rsa.RSAPrivateKey):
            raise GitHubConfigError(
                "VARSITY_GITHUB_APP_PRIVATE_KEY is not an RSA key; "
                "GitHub App JWTs are RS256"
            )
        signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return signing_input.decode("ascii") + "." + _b64url(signature)

    async def token(self) -> str:
        async with self._lock:
            if (
                self._cached is not None
                and self._cached.expires_at - self._now() > _TOKEN_REFRESH_WINDOW
            ):
                return self._cached.token
            self._cached = await self._mint()
            return self._cached.token

    async def _mint(self) -> _MintedToken:
        # Minting is retryable on transient failure: a duplicate mint
        # only leaves an extra token that expires within the hour.
        # Auth failure is not retried -- a bad PEM/App ID stays bad.
        url = (
            f"{API_BASE}/app/installations/"
            f"{self._config.installation_id}/access_tokens"
        )
        response = await _send_with_retry(
            self._transport,
            self._sleep,
            "POST",
            url,
            headers=_headers(self._jwt()),
            json_body={},
            idempotent=True,
            context="mint installation token",
            ok=lambda status: status == 201,
        )
        return _MintedToken.model_validate(response.json())

    async def revoke(self) -> None:
        """Revoke the cached installation token, if any. Explicit API.

        No cached token means nothing this process minted is live, so
        this is a no-op rather than minting one just to revoke it.
        A 401 on revoke means the token is already invalid (revoked
        or expired) -- the desired end state, so it is success.
        The cache clears only after GitHub confirms (204/401): a
        failed revoke keeps the handle so the caller can retry, and
        holding the lock across the DELETE means no concurrent
        ``token()`` mints a fresh token this revoke never touches.
        """
        async with self._lock:
            if self._cached is None:
                return
            try:
                response = await self._transport.request(
                    "DELETE",
                    f"{API_BASE}/installation/token",
                    headers=_headers(self._cached.token),
                    json_body=None,
                )
            except TransportError as exc:
                raise GitHubTransientError(
                    f"revoke installation token: {exc}"
                ) from exc
            if response.status in (204, 401):
                self._cached = None
                return
            raise _map_error(response, "revoke installation token")


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {token}",
    }


def _error_message(response: HttpResponse) -> str:
    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError):
        return response.body[:200].decode("utf-8", errors="replace")
    if isinstance(payload, dict) and isinstance(payload.get("message"), str):
        return str(payload["message"])[:300]
    return f"HTTP {response.status}"


def _retry_after(response: HttpResponse) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            pass
    reset = response.headers.get("x-ratelimit-reset")
    if reset is not None:
        try:
            return max(0.0, float(reset) - time.time())
        except ValueError:
            return None
    return None


def _map_error(response: HttpResponse, context: str) -> GitHubError:
    status = response.status
    message = f"{context}: {_error_message(response)}"
    if status == 401:
        return GitHubAuthError(message, status=status)
    if status in (403, 429):
        if (
            status == 429
            or response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers
        ):
            return GitHubRateLimitError(
                message, status=status, retry_after=_retry_after(response)
            )
        return GitHubPermissionError(message, status=status)
    if status == 404:
        return GitHubNotFoundError(message, status=status)
    if status == 422:
        return GitHubValidationError(message, status=status)
    if status >= 500:
        return GitHubTransientError(message, status=status)
    return GitHubError(message, status=status)


async def _send_with_retry(
    transport: HttpTransport,
    sleep: Callable[[float], Awaitable[None]],
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    json_body: Mapping[str, Any] | None,
    idempotent: bool,
    context: str,
    ok: Callable[[int], bool],
) -> HttpResponse:
    """One call; bounded transient retry iff the call is idempotent.

    The single retry skeleton for mint and client calls. Non-
    transient errors raise immediately; transient failure on a
    non-idempotent call raises after the first attempt, because the
    side effect may already have landed.
    """
    last: Exception | None = None
    attempts = _MAX_ATTEMPTS if idempotent else 1
    for attempt in range(attempts):
        if attempt:
            await sleep(_BACKOFF_SECONDS[attempt - 1])
        try:
            response = await transport.request(
                method, url, headers=headers, json_body=json_body
            )
        except TransportError as exc:
            last = exc
            continue
        if ok(response.status):
            return response
        error = _map_error(response, context)
        if idempotent and isinstance(error, GitHubTransientError):
            last = error
            continue
        raise error
    raise GitHubTransientError(
        f"{context}: transient failure after {attempts} attempt(s): {last}"
    )


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Issue(_Model):
    number: int
    pull_request: dict[str, Any] | None = None
    title: str
    body: str = ""
    state: str
    labels: list[str] = Field(default_factory=list)

    @field_validator("body", mode="before")
    @classmethod
    def _body_none_is_empty(cls, value: Any) -> Any:
        return "" if value is None else value

    @field_validator("labels", mode="before")
    @classmethod
    def _flatten_labels(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [
                item["name"] if isinstance(item, dict) else item for item in value
            ]
        return value


class _User(_Model):
    login: str
    type: str | None = None


class Comment(_Model):
    body: str
    user: _User | None = None
    created_at: datetime | None = None


class _Ref(_Model):
    ref: str
    sha: str


class _AutoMerge(_Model):
    merge_method: str | None = None


class PullRequest(_Model):
    number: int
    state: str
    draft: bool = False
    user: _User | None = None
    base: _Ref | None = None
    # Single-PR reads carry mergeability; list reads may not.
    # None means GitHub has not computed it yet, never "mergeable".
    mergeable: bool | None = None
    mergeable_state: str | None = None
    # ``merged`` is present on single-PR reads, absent on list reads;
    # ``merged_at`` covers both. Use the ``is_merged`` property.
    merged: bool = False
    merged_at: datetime | None = None
    node_id: str
    html_url: str
    head: _Ref
    auto_merge: _AutoMerge | None = None

    @property
    def is_merged(self) -> bool:
        return self.merged or self.merged_at is not None

    @property
    def is_closed(self) -> bool:
        return self.state == "closed"

    @property
    def auto_merge_armed(self) -> bool:
        return self.auto_merge is not None

    @property
    def head_ref(self) -> str:
        return self.head.ref

    @property
    def head_sha(self) -> str:
        return self.head.sha

    @property
    def base_ref(self) -> str | None:
        return self.base.ref if self.base is not None else None

    @property
    def author_login(self) -> str | None:
        return self.user.login if self.user is not None else None


class Review(_Model):
    id: int
    state: str
    commit_id: str | None = None
    user: _User | None = None
    submitted_at: datetime | None = None

    @property
    def author_login(self) -> str | None:
        return self.user.login if self.user is not None else None


class CheckRun(_Model):
    name: str
    status: str  # queued | in_progress | completed
    conclusion: str | None = None  # success | failure | ... once completed


class _CheckRuns(_Model):
    total_count: int
    check_runs: list[CheckRun]


class MergeResult(_Model):
    sha: str
    merged: bool


class _BranchCommit(_Model):
    sha: str


class Branch(_Model):
    name: str
    commit: _BranchCommit

    @property
    def sha(self) -> str:
        return self.commit.sha


class ReviewEvent(StrEnum):
    APPROVE = "APPROVE"
    REQUEST_CHANGES = "REQUEST_CHANGES"


_ARM_MUTATION = """
mutation ArmAutoMerge($id: ID!, $oid: GitObjectID!) {
  enablePullRequestAutoMerge(input: {
    pullRequestId: $id, expectedHeadOid: $oid, mergeMethod: MERGE
  }) { pullRequest { number } }
}
"""

_READY_MUTATION = """
mutation MarkReady($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) {
    pullRequest { number isDraft }
  }
}
"""

_DRAFT_MUTATION = """
mutation ConvertToDraft($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) {
    pullRequest { number isDraft }
  }
}
"""

_DISARM_MUTATION = """
mutation DisarmAutoMerge($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    pullRequest { number }
  }
}
"""


def _split_repo(repo: str) -> tuple[str, str]:
    """Validate ``owner/name`` strictly before it enters a URL path.

    Callers interpolate the result into request paths carrying the
    installation token, so shape alone is not enough: the charset
    is GitHub's (owner alphanumerics/hyphens; name also dots and
    underscores), which excludes ``?``, ``#``, ``/``, ``%``, and
    whitespace endpoint escapes.
    """
    owner, sep, name = repo.partition("/")
    if (
        not sep
        or not re.fullmatch(r"[A-Za-z0-9-]+", owner)
        or not re.fullmatch(r"[A-Za-z0-9._-]+", name)
        or name in (".", "..")
    ):
        raise ValueError(f"repo must be 'owner/name', got {repo!r}")
    return owner, name


class GitHubEffects(Protocol):
    """Canonical typed effects surface implemented by ``GitHubClient``."""

    async def revoke_token(self) -> None: ...

    async def installation_token(self) -> str: ...

    async def get_issue(self, repo: str, number: int) -> Issue: ...

    async def list_issues(
        self, repo: str, *, label: str, state: str = "open"
    ) -> list[Issue]: ...

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]: ...

    async def create_issue_comment(
        self, repo: str, number: int, body: str
    ) -> Comment: ...

    async def add_labels(
        self, repo: str, number: int, labels: list[str]
    ) -> list[str]: ...

    async def remove_label(self, repo: str, number: int, label: str) -> None: ...

    async def close_issue(self, repo: str, number: int) -> Issue: ...

    async def repository_dispatch(self, repo: str, *, event_type: str) -> None: ...

    async def create_pull_request(
        self,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool = True,
    ) -> PullRequest: ...

    async def read_pull_request(self, repo: str, number: int) -> PullRequest: ...

    async def list_pull_requests_by_head(
        self, repo: str, head_branch: str
    ) -> list[PullRequest]: ...

    async def mark_pull_request_ready(
        self, repo: str, number: int
    ) -> PullRequest: ...

    async def convert_pull_request_to_draft(
        self, repo: str, number: int
    ) -> PullRequest: ...

    async def list_reviews(self, repo: str, number: int) -> list[Review]: ...

    async def collaborator_permission(self, repo: str, login: str) -> str: ...

    async def submit_review(
        self,
        repo: str,
        number: int,
        *,
        event: ReviewEvent,
        body: str,
        commit_id: str | None = None,
    ) -> Review: ...

    async def merge_pull_request(
        self, repo: str, number: int, *, head_sha: str
    ) -> MergeResult: ...

    async def list_check_runs(self, repo: str, sha: str) -> list[CheckRun]: ...

    async def get_branch(self, repo: str, branch: str) -> Branch: ...

    async def branch_exists(self, repo: str, branch: str) -> bool: ...

    async def close_pull_request(self, repo: str, number: int) -> PullRequest: ...

    async def delete_branch(self, repo: str, branch: str) -> None: ...

    async def get_pull_request(
        self, repo: str, pr_number: int
    ) -> PullRequestState: ...

    async def arm_auto_merge(
        self, repo: str, pr_number: int, head_sha: str
    ) -> None: ...

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None: ...


class GitHubClient:
    """Concrete implementation of the canonical ``GitHubEffects`` surface.

    shortcut: pagination not followed for list_pull_requests_by_head
    and list_check_runs (per_page=100; truncation raises instead of
    returning a subset); issue discovery, comments, and reviews
    paginate to exhaustion. Upgrade the rest to page following if a
    crew list ever exceeds 100 entries.
    """

    def __init__(
        self,
        auth: GitHubAppAuth,
        transport: HttpTransport,
        *,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._auth = auth
        self._transport = transport
        self._sleep = sleep or asyncio.sleep

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None
    ) -> "GitHubClient":
        transport = UrllibTransport()
        auth = GitHubAppAuth(GitHubAppConfig.from_env(env), transport)
        return cls(auth, transport)

    async def revoke_token(self) -> None:
        """Revoke the installation token. Call at batch end."""
        await self._auth.revoke()

    async def installation_token(self) -> str:
        """Current installation token for pipeline git operations.

        Pipeline-only: never pass this to the builder sandbox
        (spike #3 boundary). Revoke via revoke_token() at batch end.
        """
        return await self._auth.token()

    # -- transport core -------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        idempotent: bool,
        context: str,
        allow_statuses: frozenset[int] = frozenset(),
    ) -> HttpResponse:
        """One authorized call; bounded transient retry iff idempotent."""
        token = await self._auth.token()
        return await _send_with_retry(
            self._transport,
            self._sleep,
            method,
            API_BASE + path,
            headers=_headers(token),
            json_body=json_body,
            idempotent=idempotent,
            context=context,
            ok=lambda status: 200 <= status < 300 or status in allow_statuses,
        )

    async def _graphql(
        self, query: str, variables: Mapping[str, Any], *, context: str
    ) -> dict[str, Any]:
        # Not retried: arm is not idempotent (a lost response after a
        # successful arm retries into "already armed", converting
        # success to failure). The fence verifies by reading state;
        # its reconciler is the retry for disarm.
        response = await self._request(
            "POST",
            "/graphql",
            json_body={"query": query, "variables": dict(variables)},
            idempotent=False,
            context=context,
        )
        payload = response.json()
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            messages = "; ".join(
                str(e.get("message", e)) if isinstance(e, dict) else str(e)
                for e in errors
            )
            raise GitHubGraphQLError(f"{context}: {messages[:500]}")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise GitHubGraphQLError(f"{context}: malformed GraphQL response")
        return data

    # -- issues ----------------------------------------------------------

    async def get_issue(self, repo: str, number: int) -> Issue:
        _split_repo(repo)
        response = await self._request(
            "GET",
            f"/repos/{repo}/issues/{number}",
            idempotent=True,
            context=f"get issue {repo}#{number}",
        )
        return Issue.model_validate(response.json())

    async def list_issues(
        self, repo: str, *, label: str, state: str = "open"
    ) -> list[Issue]:
        """Issues carrying ``label`` (receiver startup-pull / liveness).

        Paginated to exhaustion (issue #229): admission discovery
        reading one page silently never admits issue 101.
        """
        _split_repo(repo)
        issues: list[Issue] = []
        page = 1
        while True:
            query = urllib.parse.urlencode(
                {"labels": label, "state": state, "per_page": 100, "page": page}
            )
            response = await self._request(
                "GET",
                f"/repos/{repo}/issues?{query}",
                idempotent=True,
                context=f"list issues {repo} label={label}",
            )
            batch = [Issue.model_validate(item) for item in response.json()]
            # Page fullness is the raw batch: a full page of PRs
            # (filtered below) still has a next page.
            issues.extend(issue for issue in batch if issue.pull_request is None)
            if len(batch) < 100:
                return issues
            page += 1

    async def list_issue_comments(self, repo: str, number: int) -> list[Comment]:
        """Issue comments, oldest first (settlement marker check).

        Paginated to exhaustion: a settlement marker past page one
        missed here is a duplicated done-note, so this list does
        not take the per_page=100 shortcut the other lists take.
        """
        _split_repo(repo)
        comments: list[Comment] = []
        page = 1
        while True:
            response = await self._request(
                "GET",
                f"/repos/{repo}/issues/{number}/comments"
                f"?per_page=100&page={page}",
                idempotent=True,
                context=f"list comments {repo}#{number}",
            )
            batch = [Comment.model_validate(item) for item in response.json()]
            comments.extend(batch)
            if len(batch) < 100:
                return comments
            page += 1

    async def create_issue_comment(
        self, repo: str, number: int, body: str
    ) -> Comment:
        """Post a comment. Not retried: a retry could duplicate it.

        On GitHubTransientError the comment may already exist;
        settlement reconciles by reading comments, never by reposting
        blind.
        """
        _split_repo(repo)
        response = await self._request(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            json_body={"body": body},
            idempotent=False,
            context=f"comment on {repo}#{number}",
        )
        return Comment.model_validate(response.json())

    async def add_labels(
        self, repo: str, number: int, labels: list[str]
    ) -> list[str]:
        """Add labels; returns the issue's full label set. Idempotent."""
        _split_repo(repo)
        response = await self._request(
            "POST",
            f"/repos/{repo}/issues/{number}/labels",
            json_body={"labels": labels},
            idempotent=True,
            context=f"label {repo}#{number}",
        )
        payload = response.json()
        if not isinstance(payload, list):
            raise GitHubError(f"label {repo}#{number}: expected a list response")
        return [str(item["name"]) for item in payload]

    async def remove_label(self, repo: str, number: int, label: str) -> None:
        """Remove a label; already-absent is the desired state, success."""
        _split_repo(repo)
        quoted = urllib.parse.quote(label, safe="")
        await self._request(
            "DELETE",
            f"/repos/{repo}/issues/{number}/labels/{quoted}",
            idempotent=True,
            context=f"unlabel {repo}#{number}",
            allow_statuses=frozenset({404}),
        )

    async def close_issue(self, repo: str, number: int) -> Issue:
        """Close an issue. Idempotent: closing a closed issue is a no-op."""
        _split_repo(repo)
        response = await self._request(
            "PATCH",
            f"/repos/{repo}/issues/{number}",
            json_body={"state": "closed"},
            idempotent=True,
            context=f"close issue {repo}#{number}",
        )
        return Issue.model_validate(response.json())

    async def repository_dispatch(self, repo: str, *, event_type: str) -> None:
        """Send a repository-dispatch wake-up without authoritative claims.

        The consumer derives image identity and liveness from trusted
        state; duplicate wake-ups are safe, so this non-idempotent HTTP
        write is not blindly retried after an ambiguous response.
        """
        _split_repo(repo)
        if (
            not isinstance(event_type, str)
            or not event_type.strip()
            or len(event_type) > 100
        ):
            raise ValueError("event_type must contain 1 to 100 characters")
        await self._request(
            "POST",
            f"/repos/{repo}/dispatches",
            json_body={"event_type": event_type},
            idempotent=False,
            context=f"repository dispatch {repo}",
        )

    # -- pull requests ----------------------------------------------------

    async def create_pull_request(
        self,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool = True,
    ) -> PullRequest:
        """Open a PR, draft by default (issue #10). Not retried.

        The pipeline opens the draft only after its test gate
        passes and marks it ready only after the reviewer verdict;
        a ready PR must never precede either. 422 usually means a
        PR already exists for ``head``; list by head branch to
        find it instead of retrying the create.
        """
        _split_repo(repo)
        response = await self._request(
            "POST",
            f"/repos/{repo}/pulls",
            json_body={
                "title": title,
                "head": head,
                "base": base,
                "body": body,
                "draft": draft,
            },
            idempotent=False,
            context=f"create PR {repo} {head}->{base}",
        )
        return PullRequest.model_validate(response.json())

    async def read_pull_request(self, repo: str, number: int) -> PullRequest:
        """Full typed PR read (the fence's narrow read is get_pull_request)."""
        _split_repo(repo)
        response = await self._request(
            "GET",
            f"/repos/{repo}/pulls/{number}",
            idempotent=True,
            context=f"get PR {repo}#{number}",
        )
        return PullRequest.model_validate(response.json())

    async def list_pull_requests_by_head(
        self, repo: str, head_branch: str
    ) -> list[PullRequest]:
        """Open PRs whose head is exactly ``head_branch`` (verify-only)."""
        owner, _ = _split_repo(repo)
        query = urllib.parse.urlencode(
            {"state": "open", "head": f"{owner}:{head_branch}", "per_page": 100}
        )
        response = await self._request(
            "GET",
            f"/repos/{repo}/pulls?{query}",
            idempotent=True,
            context=f"list PRs {repo} head={head_branch}",
        )
        payload = response.json()
        if not isinstance(payload, list):
            raise GitHubError(
                f"list PRs {repo} head={head_branch}: expected a list response"
            )
        if len(payload) >= 100:
            # Full page: an exact-head match could sit on page 2.
            # Raise rather than report "no PR" from a subset.
            raise GitHubError(
                f"list PRs {repo} head={head_branch}: full page of 100, "
                "result may be truncated"
            )
        prs = [PullRequest.model_validate(item) for item in payload]
        # The API filter is trusted but verified: exact head match only.
        return [pr for pr in prs if pr.head_ref == head_branch]

    async def mark_pull_request_ready(
        self, repo: str, number: int
    ) -> PullRequest:
        """Mark a draft ready for review (GraphQL; no REST field).

        Not retried and not proof: the caller re-reads the PR and
        verifies draft/head/base before shipping (issue #10).
        """
        pr = await self.read_pull_request(repo, number)
        await self._graphql(
            _READY_MUTATION,
            {"id": pr.node_id},
            context=f"mark PR ready {repo}#{number}",
        )
        return await self.read_pull_request(repo, number)

    async def convert_pull_request_to_draft(
        self, repo: str, number: int
    ) -> PullRequest:
        """Convert a ready PR back to draft before a repair cycle.

        A ready PR at a superseded head stays mergeable while the
        builder repairs; draft closes that window. Caller re-reads
        and verifies, same as mark-ready.
        """
        pr = await self.read_pull_request(repo, number)
        await self._graphql(
            _DRAFT_MUTATION,
            {"id": pr.node_id},
            context=f"convert PR to draft {repo}#{number}",
        )
        return await self.read_pull_request(repo, number)

    async def list_reviews(self, repo: str, number: int) -> list[Review]:
        """All reviews on a PR, oldest first.

        Paginated to exhaustion, like issue comments: the decisive
        collaborator approval (or changes-requested) past page one
        missed here would ship or stall on a subset (issue #10).
        """
        _split_repo(repo)
        reviews: list[Review] = []
        page = 1
        while True:
            response = await self._request(
                "GET",
                f"/repos/{repo}/pulls/{number}/reviews"
                f"?per_page=100&page={page}",
                idempotent=True,
                context=f"list reviews {repo}#{number}",
            )
            batch = [Review.model_validate(item) for item in response.json()]
            reviews.extend(batch)
            if len(batch) < 100:
                return reviews
            page += 1

    async def collaborator_permission(self, repo: str, login: str) -> str:
        """Repo permission for ``login``: admin/write/read/none.

        The ship step verifies an approval's author is a write
        collaborator at ship time, not merely that some account
        approved (issue #10). A non-collaborator reads as "none",
        whether GitHub answers permission=none or 404.
        """
        _split_repo(repo)
        quoted = urllib.parse.quote(login, safe="")
        try:
            response = await self._request(
                "GET",
                f"/repos/{repo}/collaborators/{quoted}/permission",
                idempotent=True,
                context=f"collaborator permission {repo} {login}",
            )
        except GitHubNotFoundError:
            return "none"
        payload = response.json()
        permission = payload.get("permission") if isinstance(payload, dict) else None
        if not isinstance(permission, str) or not permission:
            raise GitHubError(
                f"collaborator permission {repo} {login}: malformed response"
            )
        return permission

    async def submit_review(
        self,
        repo: str,
        number: int,
        *,
        event: ReviewEvent,
        body: str,
        commit_id: str | None = None,
    ) -> Review:
        """Submit a review pinned to ``commit_id`` when given. Not retried:
        a retry could duplicate the review (and its approval)."""
        _split_repo(repo)
        payload: dict[str, Any] = {"event": event.value, "body": body}
        if commit_id is not None:
            payload["commit_id"] = commit_id
        response = await self._request(
            "POST",
            f"/repos/{repo}/pulls/{number}/reviews",
            json_body=payload,
            idempotent=False,
            context=f"review {repo}#{number}",
        )
        return Review.model_validate(response.json())

    async def merge_pull_request(
        self,
        repo: str,
        number: int,
        *,
        head_sha: str,
    ) -> MergeResult:
        """Direct-merge pinned to ``head_sha``. Not retried.

        405 means not mergeable or already merged; the ship step
        verifies by reading PR state, never by trusting this call.
        """
        _split_repo(repo)
        response = await self._request(
            "PUT",
            f"/repos/{repo}/pulls/{number}/merge",
            json_body={"sha": head_sha, "merge_method": "merge"},
            idempotent=False,
            context=f"merge PR {repo}#{number}",
        )
        return MergeResult.model_validate(response.json())

    async def list_check_runs(self, repo: str, sha: str) -> list[CheckRun]:
        """Check runs (GitHub Actions) for a commit; CI-wait input.

        Raises if GitHub reports more runs than the page holds: a
        subset must never read as all-green on the ship path.
        shortcut: check-runs only, no combined-status endpoint,
        upgrade if a required check ever reports via the status API.
        """
        _split_repo(repo)
        quoted_sha = urllib.parse.quote(sha, safe="")
        response = await self._request(
            "GET",
            f"/repos/{repo}/commits/{quoted_sha}/check-runs?per_page=100",
            idempotent=True,
            context=f"check runs {repo}@{sha[:12]}",
        )
        page = _CheckRuns.model_validate(response.json())
        if page.total_count > len(page.check_runs):
            raise GitHubError(
                f"check runs {repo}@{sha[:12]}: {page.total_count} runs "
                f"reported, page holds {len(page.check_runs)}; "
                "refusing to judge CI from a subset"
            )
        return page.check_runs

    # -- branches ----------------------------------------------------------

    async def get_branch(self, repo: str, branch: str) -> Branch:
        _split_repo(repo)
        quoted = urllib.parse.quote(branch, safe="")
        response = await self._request(
            "GET",
            f"/repos/{repo}/branches/{quoted}",
            idempotent=True,
            context=f"get branch {repo}@{branch}",
        )
        return Branch.model_validate(response.json())

    async def branch_exists(self, repo: str, branch: str) -> bool:
        try:
            await self.get_branch(repo, branch)
        except GitHubNotFoundError:
            return False
        return True

    async def close_pull_request(self, repo: str, number: int) -> PullRequest:
        """Close a PR without merging (canary cleanup). Idempotent."""
        _split_repo(repo)
        response = await self._request(
            "PATCH",
            f"/repos/{repo}/pulls/{number}",
            json_body={"state": "closed"},
            idempotent=True,
            context=f"close PR {repo}#{number}",
        )
        return PullRequest.model_validate(response.json())

    async def delete_branch(self, repo: str, branch: str) -> None:
        """Delete a branch ref (canary cleanup); missing is success."""
        _split_repo(repo)
        quoted = urllib.parse.quote(branch, safe="")
        try:
            await self._request(
                "DELETE",
                f"/repos/{repo}/git/refs/heads/{quoted}",
                idempotent=True,
                context=f"delete branch {repo}@{branch}",
            )
        except GitHubNotFoundError:
            return

    # -- GitHubEffects implementation: auto-merge ---------------------------

    async def get_pull_request(
        self, repo: str, pr_number: int
    ) -> PullRequestState:
        pr = await self.read_pull_request(repo, pr_number)
        return PullRequestState(
            merged=pr.is_merged,
            closed=pr.is_closed,
            auto_merge_armed=pr.auto_merge_armed,
            head_sha=pr.head_sha,
        )

    async def arm_auto_merge(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
    ) -> None:
        """Arm auto-merge pinned to the approved head (expectedHeadOid).

        Raises GitHubGraphQLError if GitHub refuses (already armed,
        head moved, requirements already met); the fence/ship step
        decides from a state read, this call's success is not proof.
        """
        pr = await self.read_pull_request(repo, pr_number)
        await self._graphql(
            _ARM_MUTATION,
            {"id": pr.node_id, "oid": head_sha},
            context=f"arm auto-merge {repo}#{pr_number}",
        )

    async def disarm_auto_merge(self, repo: str, pr_number: int) -> None:
        pr = await self.read_pull_request(repo, pr_number)
        await self._graphql(
            _DISARM_MUTATION,
            {"id": pr.node_id},
            context=f"disarm auto-merge {repo}#{pr_number}",
        )
