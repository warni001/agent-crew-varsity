"""Runtime dependency smoke: deployed construction paths must import.

Dec 15 2026 the receiver 500'd on its first webhook: async Azure
clients need the aiohttp transport, which azure-core does not
bundle and pyproject did not declare. Fakes never constructed a
real async client, so CI stayed green. This test constructs the
real clients entrypoints build (no network: construction only).
"""

import importlib
import pkgutil

import pytest

import varsity
from varsity.entrypoints import _table_client


def test_all_varsity_modules_import() -> None:
    for module in pkgutil.iter_modules(varsity.__path__):
        importlib.import_module(f"varsity.{module.name}")


async def test_async_azure_clients_construct(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Managed-identity env as Container Apps sets it; dummy values,
    # construction must not reach the network.
    monkeypatch.setenv("IDENTITY_ENDPOINT", "http://localhost:42/msi/token")
    monkeypatch.setenv("IDENTITY_HEADER", "dummy")

    table_client = _table_client("https://dummy.table.core.windows.net/T")
    await table_client.close()

    from azure.identity.aio import DefaultAzureCredential
    from azure.storage.blob.aio import BlobServiceClient

    blob_client = BlobServiceClient(
        "https://dummy.blob.core.windows.net", DefaultAzureCredential()
    )
    await blob_client.close()

    from varsity.task_queue import AzureAdmissionQueue

    queue = AzureAdmissionQueue(
        "https://dummy.queue.core.windows.net/varsity-admissions"
    )
    await queue.close()
