"""The spend gate: budgets, admission checks, fail-loud blocking.

$3.00 per admission (shared across roles), $190 total stop line,
count-only per-role counters, hard deadline. Stop lines, not hard
maxima: the crossing call completes (owner decision, FEATURE-MAP.md
section 3). A store write that ultimately fails, or missing usage,
blocks later admissions until reconciled -- never silent undercount.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from pydantic_ai import RunContext
from pydantic_ai.capabilities import WrapModelRequestHandler
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import (
    BatchSpendStore,
    Budget,
    SpendEntry,
    SpendLimits,
    Spent,
)

from varsity.ledger import CostReport, InMemorySpendLedger, SpendEvent, SpendLedger
from varsity.models import AdmissionDeps
from varsity.prices import PriceTable

TASK_CAP_USD = Decimal("3")
TOTAL_STOP_USD = Decimal("190")
DEADLINE = datetime(2026, 12, 26, 20, 8, 36, tzinfo=UTC)


class AdmissionsBlockedError(Exception):
    """Admissions are blocked: deadline, stop line, or accounting failure."""


class _BlockingStore:
    """Wraps a store; an ultimately-failed write blocks admissions.

    Transient failures are the inner store's problem (SDK retry). If add_many still raises, the total may be wrong, so the
    gate refuses new work until a human reconciles.
    """

    def __init__(self, inner: BatchSpendStore, gate: "SpendGate") -> None:
        self._inner = inner
        self._gate = gate

    async def get_many(self, keys: Sequence[str]) -> Mapping[str, Spent]:
        return await self._inner.get_many(keys)

    async def add_many(self, entries: Sequence[SpendEntry]) -> Mapping[str, Spent]:
        try:
            return await self._inner.add_many(entries)
        except Exception as exc:
            self._gate.block(f"spend write failed: {exc!r}")
            raise


@dataclass
class _LedgerSpendLimits(SpendLimits[AdmissionDeps]):
    """SpendLimits + ledger recording after accrual.

    Hooks wrap_model_request rather than the SpendRecordedEvent
    stream: an event listener forces streamed model requests, and
    streaming under budgets must not happen silently (FEATURE-MAP
    section 2.2). Records the committed response and any billed
    failed attempts it carries.
    """

    record: Callable[
        [AdmissionDeps, str | None, RequestUsage, bool], Awaitable[None]
    ] | None = field(default=None, repr=False, compare=False)

    async def wrap_model_request(
        self,
        ctx: RunContext[AdmissionDeps],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        response = await super().wrap_model_request(
            ctx, request_context=request_context, handler=handler
        )
        if self.record is not None:
            for attempt in response.failed_attempts or ():
                if attempt.usage is not None:
                    await self.record(ctx.deps, attempt.model_name, attempt.usage, True)
            if response.usage is not None:
                await self.record(ctx.deps, response.model_name, response.usage, False)
        return response


class SpendGate:
    """Budgets + admission control + per-role/per-model cost ledger."""

    def __init__(
        self,
        store: BatchSpendStore,
        prices: PriceTable,
        *,
        ledger: SpendLedger | None = None,
        task_cap_usd: Decimal = TASK_CAP_USD,
        total_stop_usd: Decimal = TOTAL_STOP_USD,
        deadline: datetime = DEADLINE,
    ) -> None:
        self._store = _BlockingStore(store, self)
        self._prices = prices
        self.ledger: SpendLedger = ledger if ledger is not None else InMemorySpendLedger()
        self._task_cap = task_cap_usd
        self._total_stop = total_stop_usd
        self._deadline = deadline
        self._blocked_reason: str | None = None

    def block(self, reason: str) -> None:
        self._blocked_reason = reason

    @property
    def blocked_reason(self) -> str | None:
        return self._blocked_reason

    def capability(self) -> SpendLimits[AdmissionDeps]:
        def price(response: object) -> Decimal:
            try:
                return self._prices.price_response(response)  # type: ignore[arg-type]
            except Exception as exc:
                # Missing usage / unknown deployment: fail loud, block.
                self.block(f"unpriceable response: {exc}")
                raise

        return _LedgerSpendLimits(
            budgets=[
                Budget(
                    usd=self._task_cap,
                    window="total",
                    scope=lambda ctx: ctx.deps.admission_id,
                    name="task",
                ),
                Budget(usd=self._total_stop, window="total", name="total"),
                # Count-only: no ceiling. usd=0 would mean exhausted.
                Budget(
                    window="total",
                    scope=lambda ctx: ctx.deps.role.value,
                    name="role",
                ),
            ],
            store=self._store,
            price=price,
            on_unpriced="raise",
            record=self._record,
        )

    async def _record(
        self,
        deps: AdmissionDeps,
        model_name: str | None,
        usage: RequestUsage,
        failed_attempt: bool,
    ) -> None:
        """Ledger one accrued response with role/model attribution.

        A ledger write that fails blocks admissions, same rule as a
        failed counter write: never proceed on known-wrong accounting.
        """
        spend = SpendEvent(
            admission_id=deps.admission_id,
            role=deps.role,
            model=self._prices.resolve(model_name),
            input_tokens=usage.input_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            usd=self._prices.price_usage(model_name, usage),
            failed_attempt=failed_attempt,
        )
        try:
            await self.ledger.append(spend)
        except Exception as exc:
            self.block(f"spend ledger write failed: {exc!r}")
            raise

    async def cost_report(self, admission_id: str | None = None) -> CostReport:
        """Queryable totals: overall, or one admission's rollup."""
        return await self.ledger.report(admission_id)

    def check_deadline(self, *, now: datetime | None = None) -> None:
        """Refuse past the absolute hard deadline (credit expiry)."""
        moment = now or datetime.now(UTC)
        if moment >= self._deadline:
            raise AdmissionsBlockedError(
                f"past deadline {self._deadline.isoformat()}"
            )

    async def check_admission(self, *, now: datetime | None = None) -> None:
        """Refuse before admitting work: blocked, deadline, $190 total."""
        if self._blocked_reason is not None:
            raise AdmissionsBlockedError(f"admissions blocked: {self._blocked_reason}")
        self.check_deadline(now=now)
        totals = await self._store.get_many([self._total_key()])
        spent = totals.get(self._total_key(), Spent())
        if spent.usd >= self._total_stop:
            raise AdmissionsBlockedError(
                f"total spend ${spent.usd} at/over stop line ${self._total_stop}"
            )

    @staticmethod
    def _total_key() -> str:
        # Harness store key for Budget(name='total', window='total', no scope).
        # Verified against pinned harness 0.81.0 in Phase 0 tests.
        return "total|total|*|total"
