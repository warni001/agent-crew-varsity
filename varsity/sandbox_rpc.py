"""Typed RPC boundary between pipeline and sandbox worker.

Transport is a blob mailbox (see varsity/sandbox.py for why): the
pipeline overwrites a request blob, the worker overwrites a response
blob, ids correlate. Every payload crossing that boundary is one of
these models -- external payloads parsed into models at the boundary
(FEATURE-MAP.md section 2.6), never ad-hoc dicts either side trusts.

Paths are virtual absolute POSIX paths under ``VIRTUAL_ROOT``; the
worker maps them onto its real checkout directory and refuses
anything that escapes it. Bytes travel base64; messages are capped
so a single blob overwrite stays a sane unit of work.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

VIRTUAL_ROOT = "/workspace"
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024

ErrorKind = Literal[
    "not_found",
    "is_dir",
    "not_dir",
    "permission",
    "read_only",
    "value",
    "timeout",
    "output_limit",
    "unavailable",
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


class MoveRequest(_Model):
    id: str
    op: Literal["move"] = "move"
    src: str
    dst: str


class CopyRequest(_Model):
    id: str
    op: Literal["copy"] = "copy"
    src: str
    dst: str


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
    | MoveRequest
    | CopyRequest
    | RunRequest
    | ExportTreeRequest
)


class PingResult(_Model):
    op: Literal["ping"] = "ping"
    working_dir: str = VIRTUAL_ROOT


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


class MoveResult(_Model):
    op: Literal["move"] = "move"


class CopyResult(_Model):
    op: Literal["copy"] = "copy"


class RunResult(_Model):
    op: Literal["run"] = "run"
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int


class ExportTreeResult(_Model):
    op: Literal["export_tree"] = "export_tree"
    archive_b64: str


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
    | MoveResult
    | CopyResult
    | RunResult
    | ExportTreeResult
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


# Discriminated by the literal `op` on each member.
_REQUEST_ADAPTER: TypeAdapter[RpcRequest] = TypeAdapter(RpcRequest)


def encode_request(request: RpcRequest) -> bytes:
    data = request.model_dump_json().encode()
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("sandbox RPC request exceeds size limit")
    return data


def decode_request(data: bytes) -> RpcRequest:
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("sandbox RPC request exceeds size limit")
    return _REQUEST_ADAPTER.validate_json(data)


def encode_response(response: RpcResponse) -> bytes:
    data = response.model_dump_json().encode()
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("sandbox RPC response exceeds size limit")
    return data


def decode_response(data: bytes) -> RpcResponse:
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("sandbox RPC response exceeds size limit")
    return RpcResponse.model_validate_json(data)
