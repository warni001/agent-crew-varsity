"""The spend gate: budgets, admission checks, fail-loud blocking.

$3.00 per admission (shared across roles), $190 total stop line,
count-only per-role counters, hard deadline. Stop lines, not hard
maxima: the crossing call completes (owner decision, FEATURE-MAP.md
section 3). A store write that ultimately fails, or missing usage,
blocks later admissions until reconciled -- never silent undercount.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal

from pydantic_ai_harness.spend_limits import (
    BatchSpendStore,
    Budget,
    SpendEntry,
    SpendLimits,
    Spent,
)

from varsity.models import AdmissionDeps
from varsity.prices import PriceTable

TASK_CAP_USD = Decimal("3")
TOTAL_STOP_USD = Decimal("190")
DEADLINE = datetime(2026, 12, 26, 20, 8, 36, tzinfo=UTC)


class AdmissionsBlockedError(Exception):
    """Admissions are blocked: deadline, stop line, or accounting failure."""


class _BlockingStore:
    """Wraps a store; an ultimately-failed write blocks admissions.

    Transient failures are the inner store's problem (tenacity / SDK
    retry). If add_many still raises, the total may be wrong, so the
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


class SpendGate:
    def __init__(
        self,
        store: BatchSpendStore,
        prices: PriceTable,
        *,
        task_cap_usd: Decimal = TASK_CAP_USD,
        total_stop_usd: Decimal = TOTAL_STOP_USD,
        deadline: datetime = DEADLINE,
    ) -> None:
        self._store = _BlockingStore(store, self)
        self._prices = prices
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

        return SpendLimits(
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
        )

    async def check_admission(self, *, now: datetime | None = None) -> None:
        """Refuse before admitting work: blocked, deadline, $190 total."""
        if self._blocked_reason is not None:
            raise AdmissionsBlockedError(f"admissions blocked: {self._blocked_reason}")
        moment = now or datetime.now(UTC)
        if moment >= self._deadline:
            raise AdmissionsBlockedError(f"past deadline {self._deadline.isoformat()}")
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
