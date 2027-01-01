"""Typed RPC boundary between pipeline and sandbox worker.

Transport is HTTP RPC to the sandbox app (varsity/sandbox_http.py),
ids correlate. Every payload crossing that boundary is one of
these models -- external payloads parsed into models at the
boundary, never ad-hoc dicts either side trusts.

Paths are virtual absolute POSIX paths under ``VIRTUAL_ROOT``; the
worker maps them onto its real checkout directory and refuses
anything that escapes it. Bytes travel base64; messages are capped
so a single RPC stays a sane unit of work.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

VIRTUAL_ROOT = "/workspace"
# Resource safety only, not spend enforcement: bounded memory per
# message/stream/listing so a spewing process cannot OOM the sandbox.
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024
MAX_LIST_ENTRIES = 10_000

ErrorKind = Literal[
    "not_found",
    "is_dir",
    "not_dir",
    "file_exists",
    "permission",
    "read_only",
    "value",
    "timeout",
    "output_limit",
    "internal",
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PingRequest(_Model):
    id: str
    op: Literal["ping"] = "ping"


class ReadBytesRequest(_Model):
    id: str
    op: Literal["read_bytes"] = "read_bytes"
    path: str


class WriteBytesRequest(_Model):
    id: str
    op: Literal["write_bytes"] = "write_bytes"
    path: str
    data_b64: str


class StatRequest(_Model):
    id: str
    op: Literal["stat"] = "stat"
    path: str


class ListDirRequest(_Model):
    id: str
    op: Literal["list_dir"] = "list_dir"
    path: str


class MakeDirRequest(_Model):
    id: str
    op: Literal["make_dir"] = "make_dir"
    path: str


class RemoveRequest(_Model):
    id: str
    op: Literal["remove"] = "remove"
    path: str


class ExistsRequest(_Model):
    id: str
    op: Literal["exists"] = "exists"
    path: str


class RealpathRequest(_Model):
    id: str
    op: Literal["realpath"] = "realpath"
    path: str


class RunRequest(_Model):
    id: str
    op: Literal["run"] = "run"
    command: str | list[str]
    shell: bool = False
    cwd: str = VIRTUAL_ROOT
    env: dict[str, str] = Field(default_factory=dict)
    timeout: float | None = None


class ExportTreeRequest(_Model):
    """Tar.gz of the tree (no .git) back to the pipeline, which owns git."""

    id: str
    op: Literal["export_tree"] = "export_tree"


class TreeRequest(_Model):
    """Every entry under a path in one call (issue #311): discovery
    without per-directory list_dir round trips."""

    id: str
    op: Literal["tree"] = "tree"
    path: str


class ReadManyRequest(_Model):
    """Contents of many files in one call (issue #311); a path that
    fails is a per-file error entry, never a failed call."""

    id: str
    op: Literal["read_many"] = "read_many"
    paths: list[str]


RpcRequest = (
    PingRequest
    | ReadBytesRequest
    | WriteBytesRequest
    | StatRequest
    | ListDirRequest
    | MakeDirRequest
    | RemoveRequest
    | ExistsRequest
    | RealpathRequest
    | RunRequest
    | ExportTreeRequest
    | TreeRequest
    | ReadManyRequest
)


class PingResult(_Model):
    op: Literal["ping"] = "ping"


class ReadBytesResult(_Model):
    op: Literal["read_bytes"] = "read_bytes"
    data_b64: str


class WriteBytesResult(_Model):
    op: Literal["write_bytes"] = "write_bytes"


class FileEntryModel(_Model):
    name: str
    path: str
    is_dir: bool
    size: int | None


class StatResult(_Model):
    op: Literal["stat"] = "stat"
    entry: FileEntryModel


class ListDirResult(_Model):
    op: Literal["list_dir"] = "list_dir"
    entries: list[FileEntryModel]


class MakeDirResult(_Model):
    op: Literal["make_dir"] = "make_dir"


class RemoveResult(_Model):
    op: Literal["remove"] = "remove"


class ExistsResult(_Model):
    op: Literal["exists"] = "exists"
    exists: bool


class RealpathResult(_Model):
    op: Literal["realpath"] = "realpath"
    path: str


class RunResult(_Model):
    op: Literal["run"] = "run"
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


class ExportTreeResult(_Model):
    op: Literal["export_tree"] = "export_tree"
    archive_b64: str


class TreeResult(_Model):
    op: Literal["tree"] = "tree"
    entries: list[FileEntryModel]


class ReadManyEntry(_Model):
    path: str
    data_b64: str | None = None
    error: str | None = None


class ReadManyResult(_Model):
    op: Literal["read_many"] = "read_many"
    files: list[ReadManyEntry]


RpcResult = (
    PingResult
    | ReadBytesResult
    | WriteBytesResult
    | StatResult
    | ListDirResult
    | MakeDirResult
    | RemoveResult
    | ExistsResult
    | RealpathResult
    | RunResult
    | ExportTreeResult
    | TreeResult
    | ReadManyResult
)


class RpcError(_Model):
    kind: ErrorKind
    message: str
    # Partial output for timeout / output_limit, mirroring the
    # workspace protocol's exception shapes.
    stdout: str = ""
    stderr: str = ""


class RpcResponse(_Model):
    id: str
    result: RpcResult | None = None
    error: RpcError | None = None

    @model_validator(mode="after")
    def _exactly_one_outcome(self) -> "RpcResponse":
        if (self.result is None) == (self.error is None):
            raise ValueError("sandbox RPC response must carry exactly one of result/error")
        return self


# Discriminated by the literal `op` on each member.
_REQUEST_ADAPTER: TypeAdapter[RpcRequest] = TypeAdapter(RpcRequest)


def _check_message_size(data: bytes, kind: str) -> bytes:
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError(f"sandbox RPC {kind} exceeds size limit")
    return data


def encode_request(request: RpcRequest) -> bytes:
    return _check_message_size(request.model_dump_json().encode(), "request")


def decode_request(data: bytes) -> RpcRequest:
    return _REQUEST_ADAPTER.validate_json(_check_message_size(data, "request"))


def encode_response(response: RpcResponse) -> bytes:
    return _check_message_size(response.model_dump_json().encode(), "response")


def decode_response(data: bytes) -> RpcResponse:
    return RpcResponse.model_validate_json(_check_message_size(data, "response"))
