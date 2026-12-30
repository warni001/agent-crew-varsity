"""Deploy smoke: one token unit through the real wiring, clean signal.

Copied from agent-crew's working model (crew/__main__.py ``_smoke``,
crew/clients.py ``build_smoke_client``): a separate manual Job whose
only job is the deploy check, so no real task can satisfy or fail
it. One small model call through the SAME role-model wiring the
pipeline uses (varsity.agents._azure_models: classic endpoint,
/openai/v1/, retries off), a Table write/read probe, and a $0 spend
accrual write + read-back -- the read-back exercises the live
EntityProperty shapes the fakes missed (Dec 15, 2026: build stage
died on int(EntityProperty) reading back its own accrual).

200 or 429 is healthy: a 429 is a live endpoint enforcing quota,
not a broken revision. Anything else fails loud, non-zero, and the
rollback watch rolls back.

Execution-specific (issue #229): smoke asserts its own Container
Apps Job execution identity (CONTAINER_APP_JOB_EXECUTION_NAME, the
same env the task path reads) -- the probe row carries it and the
read-back must match it, and a run with no execution identity
fails instead of passing generically. The caller already polls
the exact execution it started (reconcile_apps/rollback_watch);
this binds the verdict inside the execution to that identity. Outside admission and task budgets: the
accrual probe is $0 under its own counter key; the model call is
deploy overhead, fraction of a cent, not crew work. No issue or PR
writes, ever.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from typing import Any

from varsity.store import AzureTableSpendStore, SpendEntry

_LOG = logging.getLogger("varsity.smoke")

SMOKE_COUNTER_KEY = "smoke|probe|deploy|total"


async def _model_call(env: Mapping[str, str]) -> str:
    """One small call on the planner deployment via role wiring."""
    from pydantic_ai import Agent
    from pydantic_ai.settings import ModelSettings

    from varsity.agents import AgentConfig, _azure_models
    from varsity.models import Role

    # Endpoint lookup reads the storage registry (#236); the
    # sync store is only needed to build the model wiring.
    from varsity.registry import AzureTableRegistryStore, CachedPriceTable

    store = AzureTableRegistryStore.from_table_url(
        env["VARSITY_SPEND_TABLE_URL"]
    )
    try:
        config = AgentConfig.from_env(
            env, CachedPriceTable.from_store(store)
        )
        model = _azure_models(config)[Role.PLANNER]
    finally:
        store.close()
    agent: Agent[None, str] = Agent(
        model,
        output_type=str,
        model_settings=ModelSettings(max_retries=0),
    )
    result = await agent.run("Reply with the single word OK.")
    return result.output


async def run_smoke(
    env: Mapping[str, str],
    *,
    table_client: Any,
    model_call: Callable[[Mapping[str, str]], Awaitable[str]] | None = None,
) -> int:
    """Smoke verdict as an exit code: 0 healthy, 1 loud failure."""
    call = model_call if model_call is not None else _model_call
    execution = env.get("CONTAINER_APP_JOB_EXECUTION_NAME") or ""
    try:
        if not execution:
            raise RuntimeError(
                "smoke has no CONTAINER_APP_JOB_EXECUTION_NAME; "
                "refusing a generic pass"
            )
        # Table write/read probe on the spend table itself: the same
        # client, identity, and table the gate depends on.
        probe_row = f"smoke-{uuid.uuid4().hex}"
        await table_client.create_entity(
            {
                "PartitionKey": "smoke",
                "RowKey": probe_row,
                "probe": "ok",
                "execution": execution,
            }
        )
        try:
            entity = await table_client.get_entity("smoke", probe_row)
            if str(entity["probe"]) != "ok":
                raise RuntimeError(f"table probe read back {entity['probe']!r}")
            if str(entity.get("execution") or "") != execution:
                raise RuntimeError(
                    f"smoke probe identity mismatch: execution "
                    f"{execution!r} read back "
                    f"{entity.get('execution')!r}"
                )
        finally:
            await table_client.delete_entity("smoke", probe_row)

        # Spend accrual write + read-back at $0: proves the counter
        # entity shape round-trips through live Table storage.
        store = AzureTableSpendStore(table_client)
        await store.add_many(
            [
                SpendEntry(
                    key=SMOKE_COUNTER_KEY,
                    usd=Decimal(0),
                    requests=1,
                    token=uuid.uuid4().hex,
                )
            ]
        )
        totals = await store.get_many([SMOKE_COUNTER_KEY])
        if totals[SMOKE_COUNTER_KEY].requests < 1:
            raise RuntimeError("smoke accrual read back no requests")

        try:
            text = await call(env)
        except Exception as exc:  # verdict is the status, not the type
            if getattr(exc, "status_code", None) == 429 or (
                "RateLimit" in type(exc).__name__
            ):
                _LOG.info("smoke: healthy (throttled) execution=%s", execution)
                print(f"varsity smoke: healthy (throttled) execution={execution}")
                return 0
            raise
        if not text.strip():
            raise RuntimeError("model call returned no completion")
    except Exception as exc:
        _LOG.error("smoke: FAILED: %r", exc)
        print(f"varsity smoke: FAILED: {exc!r}")
        return 1
    _LOG.info("smoke: healthy (ok) execution=%s", execution)
    print(f"varsity smoke: healthy (ok) execution={execution}")
    return 0
