"""The spend gate: budgets, admission checks, fail-loud blocking.

Per-admission cap (shared across roles, required deploy config:
``VARSITY_TASK_CAP_USD``, no code default), total stop line,
count-only per-role counters, cutoff. Stop lines, not hard
maxima: the crossing call completes (owner decision). A store write
that ultimately fails blocks later
admissions until reconciled -- never silent undercount. Missing
usage on a deployment with a price row does not: the spend already
happened and the rates are known, so the gate charges a conservative
estimate (request-sized input bound, estimate output bound), labels the
ledger row estimated, and keeps the work (owner decision, Dec 20,
2026). Unknown deployment still fails loud and blocks.

The unresolved-request flag is a record, not a block (owner D4,
Dec 27, 2026: lose the blocking flag, keep the record and labelled
estimates). Before a billable model request is issued, the gate
best-effort creates the flag in the spend table; a standing flag or
a failed mark is logged and the request proceeds. After issuance,
the flag clears when counter accrual and ledger recording both
succeed. Process death or an ambiguous model-request failure leave
it standing as the uncertainty record (cost_unknown stays visible
in the outcome); nothing parks on it. No dollars are reserved. An
explicit rate-limit rejection clears it with an audit row: the
provider refused it before processing, so no usage accrued.

The per-admission cap is required deploy config (issue #207):
``VARSITY_TASK_CAP_USD`` must be set to a positive dollar amount;
missing or invalid refuses startup, never a code default. The
total stop and cutoff are operator-configurable (issue #13):
``VARSITY_BUDGET_USD`` / ``VARSITY_CUTOFF_AT``, each optional.
Unset means that knob is not enforced; set means admission refuses
past it, naming the configured value; invalid refuses startup,
never silently disables. infra/main.bicep sets the $190 stop explicitly so a deploy cannot
silently drop it. The cutoff has no code default (owner, Dec 27,
2026): a date tied to a credit grant is config, set via
VARSITY_CUTOFF_AT at deploy; unset means not enforced.
Missing-usage estimate conservatism is config too (issue #245):
``VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS`` /
``VARSITY_ESTIMATE_INPUT_MULTIPLIER`` /
``VARSITY_ESTIMATE_INPUT_SLACK_TOKENS``, defaults preserving
today's estimate sizes exactly; bounds size labeled estimates
only, never sent as max_tokens.
"""

import logging
import os
import uuid
from contextvars import ContextVar
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from pydantic_ai import RunContext
from pydantic_ai.capabilities import WrapModelRequestHandler
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, ModelRateLimitError
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_ai_harness.compaction import estimate_context_tokens
from pydantic_ai_harness.spend_limits import (
    BatchSpendStore,
    Budget,
    BudgetStatus,
    SpendEntry,
    SpendLimitExceeded,
    SpendLimits,
    Spent,
)

from varsity.failures import redact
from varsity.ledger import CostReport, InMemorySpendLedger, SpendEvent, SpendLedger
from varsity.models import AdmissionDeps, Role
from varsity.prices import MissingUsageError, PriceTable
from varsity.store import (
    InMemoryUnresolvedRequestStore,
    UnresolvedRequest,
    UnresolvedRequestStore,
    unresolved_clear_audit_row,
)

_LOG = logging.getLogger(__name__)
_RATE_LIMIT_AUDIT_NOTE = (
    "Explicit model rate-limit rejection; rejected before processing, "
    "no usage billed."
)

# Per-admission cap: required deploy config, no code default
# (issue #207). The owner's number lives in .env
# (VARSITY_TASK_CAP_USD), wired through bicep sharedEnv.
# Owner number (AGENTS.md): default stop, preserved unless the
# operator configures VARSITY_BUDGET_USD. No deadline default:
# cutoff is deploy config (VARSITY_CUTOFF_AT), unset = unenforced.
TOTAL_STOP_USD = Decimal("190")


@dataclass(frozen=True)
class _PricingBounds:
    """Per-request bounds for a missing-usage estimate.

    The SpendLimits price callable sees only the response, so
    wrap_model_request -- which has the request messages and the
    role -- publishes the bounds here for the accrual it encloses.
    A ContextVar, not instance state: concurrent requests run
    in their own tasks and must not read another request's bounds.
    """

    input_bound: int
    output_bound: int


_PRICING_BOUNDS: ContextVar[_PricingBounds | None] = ContextVar(
    "varsity_pricing_bounds", default=None
)


# Missing-usage estimate sizing only -- NOT a cap, never sent as
# max_tokens (owner removed all role output caps Dec 21, 2026:
# reasoning tokens count against max_tokens, so a cap can burn the
# whole input spend and generate nothing; the dollar gate governs).
# Conservatism is config, not per-role literals (issue #245): one
# configured output base scaled by each role's relative output
# size, plus the input-bound formula constants. The ratios are
# the roles' relative shape; at the default base they reproduce
# the former per-role bounds exactly (planner/reviewer 16,384,
# auditor 24,576, builder 32,768), and judge/diagnosis -- absent
# from the old dict, silently falling back to its max -- are now
# explicit at that same 32,768. Judge/diagnosis are legacy ledger
# roles only (no judge runs since issue #280); their ratios size
# estimates for historical attribution, never a live request. Every Role is listed, so a new
# role fails loud (KeyError, and the completeness test) instead
# of silently inheriting a bound.
_ROLE_OUTPUT_RATIO: dict[Role, Fraction] = {
    Role.PLANNER: Fraction(1),
    Role.BUILDER: Fraction(2),
    Role.REVIEWER: Fraction(1),
    Role.AUDITOR: Fraction(3, 2),
    Role.JUDGE: Fraction(2),
    Role.DIAGNOSIS: Fraction(2),
}


@dataclass(frozen=True, kw_only=True)
class EstimatePolicy:
    """Missing-usage estimate conservatism (issue #245).

    Defaults preserve today's estimate sizes exactly; changing a
    value is deploy config (VARSITY_ESTIMATE_*), wired .env ->
    deploy.sh -> bicep -> task env like the other gate settings.
    Bounds size a labeled estimate only: never sent as
    max_tokens, never a cap, work stays kept.
    """

    output_base_tokens: int = 16_384
    input_multiplier: int = 2
    input_slack_tokens: int = 1_024

    def __post_init__(self) -> None:
        if self.output_base_tokens <= 0:
            raise ValueError(
                "estimate output_base_tokens must be positive, "
                f"got {self.output_base_tokens}"
            )
        if self.input_multiplier < 1:
            raise ValueError(
                "estimate input_multiplier must be at least 1, "
                f"got {self.input_multiplier}"
            )
        if self.input_slack_tokens < 0:
            raise ValueError(
                "estimate input_slack_tokens must be non-negative, "
                f"got {self.input_slack_tokens}"
            )

    def output_bound(self, role: Role) -> int:
        bound = self.output_base_tokens * _ROLE_OUTPUT_RATIO[role]
        # Exact at any base divisible by 2 (the default is);
        # otherwise round up -- an estimate bound never shrinks
        # below the configured conservatism.
        return -(-bound.numerator // bound.denominator)

    def input_bound(self, estimate: int) -> int:
        return max(
            estimate * self.input_multiplier,
            estimate + self.input_slack_tokens,
        )


@dataclass(frozen=True, kw_only=True)
class GateConfig:
    """Operator stop line + cutoff from the environment (issue #13).

    Semantics, stated plainly: ``total_stop_usd`` is an absolute
    cap on the durable total counter -- admission refuses when
    recorded total spend is at/over it. It is NOT a
    remaining-spend allowance and there is no baseline offset: to
    allow $X more than has already been recorded, set it to
    recorded-total + $X. ``deadline`` is the cutoff instant;
    admission refuses at/after it.

    Either field None (env var unset) means that knob is not
    enforced. The total counter still records while unenforced
    (count-only budget), so configuring a stop later does not
    start from an undercount.
    """

    task_cap_usd: Decimal
    total_stop_usd: Decimal | None = None
    deadline: datetime | None = None
    estimate: EstimatePolicy = field(default_factory=EstimatePolicy)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "GateConfig":
        values = os.environ if env is None else env
        defaults = EstimatePolicy()
        return cls(
            task_cap_usd=_parse_task_cap_usd(values.get("VARSITY_TASK_CAP_USD")),
            total_stop_usd=_parse_budget_usd(values.get("VARSITY_BUDGET_USD")),
            deadline=_parse_cutoff_at(values.get("VARSITY_CUTOFF_AT")),
            estimate=EstimatePolicy(
                output_base_tokens=_parse_estimate_int(
                    values.get("VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS"),
                    "VARSITY_ESTIMATE_OUTPUT_BASE_TOKENS",
                    defaults.output_base_tokens,
                    minimum=1,
                ),
                input_multiplier=_parse_estimate_int(
                    values.get("VARSITY_ESTIMATE_INPUT_MULTIPLIER"),
                    "VARSITY_ESTIMATE_INPUT_MULTIPLIER",
                    defaults.input_multiplier,
                    minimum=1,
                ),
                input_slack_tokens=_parse_estimate_int(
                    values.get("VARSITY_ESTIMATE_INPUT_SLACK_TOKENS"),
                    "VARSITY_ESTIMATE_INPUT_SLACK_TOKENS",
                    defaults.input_slack_tokens,
                    minimum=0,
                ),
            ),
        )


def _parse_estimate_int(
    raw: str | None, var: str, default: int, *, minimum: int
) -> int:
    # Unset = today's default; set-but-blank/invalid refuses
    # startup naming the variable, never silently reverts.
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(
            f"{var} must be an integer >= {minimum}, got {raw!r}"
        ) from None
    if value < minimum:
        raise ValueError(f"{var} must be an integer >= {minimum}, got {raw!r}")
    return value


def _parse_task_cap_usd(raw: str | None) -> Decimal:
    if raw is None or not raw.strip():
        raise ValueError(
            "VARSITY_TASK_CAP_USD is required (per-admission cap, "
            "no code default); set a positive dollar amount, e.g. 3"
        )
    try:
        amount = Decimal(raw.strip())
    except InvalidOperation:
        raise ValueError(
            f"VARSITY_TASK_CAP_USD must be a positive dollar amount, got {raw!r}"
        ) from None
    # Decimal() accepts NaN/Infinity; neither is a cap. Zero or
    # negative would refuse every admission -- a config error,
    # not a cap.
    if not amount.is_finite() or amount <= 0:
        raise ValueError(
            f"VARSITY_TASK_CAP_USD must be a positive dollar amount, got {raw!r}"
        )
    return amount


def _parse_budget_usd(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        raise ValueError(
            "VARSITY_BUDGET_USD is set but blank; unset it to disable "
            "the stop line, or set a non-negative dollar amount"
        )
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError(
            f"VARSITY_BUDGET_USD must be a non-negative dollar amount, got {raw!r}"
        ) from None
    # Decimal() accepts NaN/Infinity; neither is a stop line.
    if not amount.is_finite() or amount < 0:
        raise ValueError(
            f"VARSITY_BUDGET_USD must be a non-negative dollar amount, got {raw!r}"
        )
    return amount


def _parse_cutoff_at(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        raise ValueError(
            "VARSITY_CUTOFF_AT is set but blank; unset it to disable "
            "the cutoff, or set an ISO 8601 instant with timezone, "
            "e.g. 2026-12-26T20:08:36Z"
        )
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            "VARSITY_CUTOFF_AT must be an ISO 8601 instant with "
            f"timezone, e.g. 2026-12-26T20:08:36Z, got {raw!r}"
        ) from None
    if moment.tzinfo is None:
        raise ValueError(
            "VARSITY_CUTOFF_AT must include a timezone offset, "
            f"e.g. 2026-12-26T20:08:36Z, got {raw!r}"
        )
    return moment


class AdmissionsBlockedError(Exception):
    """Admissions are blocked: deadline, stop line, or accounting failure."""


class _BlockingStore:
    """Wraps a store; an ultimately-failed write blocks admissions.

    Transient failures are the inner store's problem (SDK retry). If add_many still raises, the total may be wrong, so the
    gate refuses new work until a human reconciles. The in-memory
    block is the fast path; the unresolved-request flag, left
    standing because the accrual never reconciled, is the durable
    one that survives this process.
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


def _is_rate_limit_rejection(exc: Exception) -> bool:
    """Only explicit provider rate-limit signals prove no usage accrued."""
    if isinstance(exc, ModelRateLimitError):
        return True
    if isinstance(exc, ModelHTTPError) and exc.status_code == 429:
        return True
    return (
        isinstance(exc, ModelAPIError)
        and exc.provider_error_code == "rate_limit_exceeded"
    )


@dataclass
class _LedgerSpendLimits(SpendLimits[AdmissionDeps]):
    """SpendLimits + ledger recording after accrual.

    Hooks wrap_model_request rather than the SpendRecordedEvent
    stream: an event listener forces streamed model requests, and
    streaming under budgets must not happen silently. Records the committed
    response and any billed
    failed attempts it carries.
    """

    record: Callable[
        [AdmissionDeps, str | None, RequestUsage | None, bool, _PricingBounds],
        Awaitable[None],
    ] | None = field(default=None, repr=False, compare=False)
    # Durable unresolved-request flag (issue #4): begin marks before
    # the handler issues the request; finish clears after accrual +
    # ledger reconcile. Ambiguous failures leave the flag. An explicit
    # rate-limit rejection clears it only with the operator audit row.
    begin: Callable[[AdmissionDeps], Awaitable[str]] | None = field(
        default=None, repr=False, compare=False
    )
    finish: Callable[[str], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )
    finish_rate_limit: Callable[[str], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )
    # Missing-usage estimate conservatism (issue #245), from
    # GateConfig; defaults preserve today's estimate sizes.
    estimate: EstimatePolicy = field(
        default_factory=EstimatePolicy, repr=False, compare=False
    )

    async def wrap_model_request(
        self,
        ctx: RunContext[AdmissionDeps],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        request_id = await self.begin(ctx.deps) if self.begin is not None else None
        bounds = _pricing_bounds(ctx, request_context, self.estimate)
        token = _PRICING_BOUNDS.set(bounds)
        try:
            response = await super().wrap_model_request(
                ctx, request_context=request_context, handler=handler
            )
        except SpendLimitExceeded:
            _PRICING_BOUNDS.reset(token)
            # The harness raises this only from its before_model_request
            # budget check, which wrap_model_request encloses: the
            # request was refused before issuance, nothing was billed
            # or accrued, so the flag clears instead of blocking the
            # crew on every routine cap hit. Other failures continue to
            # the branch below; only explicit rate-limit rejections there
            # also clear, with an audit row.
            if self.finish is not None and request_id is not None:
                await self.finish(request_id)
            raise
        except Exception as exc:
            _PRICING_BOUNDS.reset(token)
            if (
                request_id is not None
                and self.finish_rate_limit is not None
                and _is_rate_limit_rejection(exc)
            ):
                await self.finish_rate_limit(request_id)
            _LOG.warning(
                "model request failed role=%s admission=%s error=%s: %s",
                ctx.deps.role.value,
                ctx.deps.admission_id,
                type(exc).__name__,
                redact(str(exc)),
            )
            raise
        try:
            if self.record is not None:
                for attempt in response.failed_attempts or ():
                    if attempt.usage is not None:
                        await self.record(
                            ctx.deps, attempt.model_name, attempt.usage, True, bounds
                        )
                # Always record the committed response, usage or not:
                # a missing-usage response accrued an estimate, and
                # the ledger row (estimated=True) is its attribution.
                await self.record(
                    ctx.deps, response.model_name, response.usage, False, bounds
                )
        finally:
            _PRICING_BOUNDS.reset(token)
        # warn_at logging without the deprecated on_spend callback
        # (and without SpendRecordedEvent, whose listener would
        # force streamed requests): read statuses back after
        # accrual. A status failure must not kill a paid, accrued,
        # recorded request or skip flag clearing below.
        try:
            _log_spend_warnings(await self.status(ctx))
        except Exception as exc:
            _LOG.warning(
                "spend budget status check failed role=%s admission=%s "
                "error=%s: %s",
                ctx.deps.role.value,
                ctx.deps.admission_id,
                type(exc).__name__,
                redact(str(exc)),
            )
        if self.finish is not None and request_id is not None:
            await self.finish(request_id)
        return response


def _pricing_bounds(
    ctx: RunContext[AdmissionDeps],
    request_context: ModelRequestContext,
    policy: EstimatePolicy,
) -> _PricingBounds:
    """Estimate bounds from the actual request, not a flat worst case.

    Input: the configured multiple of the Harness context
    estimate (messages + tool definitions), floored at estimate
    plus the configured slack, so the bound covers estimator
    error without a 200k-token flat charge that would blow the
    task cap by itself on an Astra call. Output: the role's
    derived missing-usage estimate bound (sizing only; no
    max_tokens cap is sent, owner Dec 21).
    """
    try:
        estimate = estimate_context_tokens(
            request_context.messages,
            model_request_parameters=request_context.model_request_parameters,
        )
    except Exception:
        # Estimator failure must not kill a billable request; fall
        # back to a coarse size bound from the serialized messages.
        estimate = sum(len(str(message)) for message in request_context.messages) // 2
    return _PricingBounds(
        input_bound=policy.input_bound(estimate),
        output_bound=policy.output_bound(ctx.deps.role),
    )


def _log_spend_warnings(statuses: Sequence[BudgetStatus]) -> None:
    """warn_at logging: without it warn_at is decoration."""
    for status in statuses:
        if status.warning:
            _LOG.warning(
                "spend budget warning name=%s spent_usd=%s limit_usd=%s "
                "remaining_usd=%s",
                status.budget.name,
                status.spent.usd,
                status.usd_limit,
                status.remaining_usd,
            )


class SpendGate:
    """Budgets + admission control + per-role/per-model cost ledger."""

    def __init__(
        self,
        store: BatchSpendStore,
        prices: PriceTable,
        *,
        ledger: SpendLedger | None = None,
        unresolved: UnresolvedRequestStore | None = None,
        task_cap_usd: Decimal,
        total_stop_usd: Decimal | None = TOTAL_STOP_USD,
        deadline: datetime | None = None,
        estimate: EstimatePolicy | None = None,
    ) -> None:
        # None disables that knob (issue #13); a configured value
        # is validated here too, so no caller can install a stop
        # line that silently never trips.
        if not task_cap_usd.is_finite() or task_cap_usd <= 0:
            raise ValueError(
                f"task_cap_usd must be positive and finite, got {task_cap_usd}"
            )
        if total_stop_usd is not None and (
            not total_stop_usd.is_finite() or total_stop_usd < 0
        ):
            raise ValueError(
                f"total_stop_usd must be non-negative and finite, got {total_stop_usd}"
            )
        if deadline is not None and deadline.tzinfo is None:
            raise ValueError("deadline must be timezone-aware")
        self._store = _BlockingStore(store, self)
        self._prices = prices
        self.ledger: SpendLedger = ledger if ledger is not None else InMemorySpendLedger()
        # Same convention as the ledger: in-memory unless the caller
        # wires the Table store. Production wiring (entrypoints)
        # passes AzureTableUnresolvedRequestStore on the spend
        # table; an in-memory flag here would re-open issue #4.
        self._unresolved: UnresolvedRequestStore = (
            unresolved if unresolved is not None else InMemoryUnresolvedRequestStore()
        )
        self._task_cap = task_cap_usd
        self._total_stop = total_stop_usd
        self._deadline = deadline
        self._estimate = estimate if estimate is not None else EstimatePolicy()
        self._blocked_reason: str | None = None
        # Admissions already warned about a standing unresolved
        # flag: warn once per admission, repeats log at info.
        # shortcut: in-memory per gate process; a restarted task
        # warns again once, which is the wanted visibility.
        self._standing_flag_warned: set[str] = set()

    def block(self, reason: str) -> None:
        self._blocked_reason = reason

    @property
    def blocked_reason(self) -> str | None:
        return self._blocked_reason

    def capability(self) -> SpendLimits[AdmissionDeps]:
        def price(response: object) -> Decimal:
            return self._price_bounded(response)  # type: ignore[arg-type]

        return _LedgerSpendLimits(
            budgets=[
                Budget(
                    usd=self._task_cap,
                    window="total",
                    scope=lambda ctx: ctx.deps.admission_id,
                    name="task",
                    warn_at=0.7,
                ),
                # Unconfigured stop: count-only (usd omitted, as
                # for roles below) so the total counter keeps
                # recording while unenforced. usd=0 would mean
                # exhausted, not disabled.
                Budget(
                    usd=self._total_stop, window="total", name="total", warn_at=0.9
                )
                if self._total_stop is not None
                else Budget(window="total", name="total"),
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
            begin=self._begin_request,
            finish=self._finish_request,
            finish_rate_limit=self._finish_rate_limit_request,
            estimate=self._estimate,
        )

    def _price_bounded(self, response: ModelResponse) -> Decimal:
        """Exact price, or a labeled estimate when usage is missing.

        Missing usage on a priced deployment charges the bound
        wrap_model_request published and keeps the run; the ledger
        recomputes the same bound in _record, so accrual and ledger
        are the same number. Unknown deployment (no rates to bound
        with) and any other pricing failure fail loud and block,
        exactly as before.
        """
        try:
            return self._prices.price_response(response)
        except MissingUsageError as exc:
            bounds = _PRICING_BOUNDS.get()
            if bounds is None or not self._prices.has_price_row(response.model_name):
                self.block(f"unpriceable response: {exc}")
                raise
            usd = self._prices.estimate_usage(
                response.model_name,
                response.usage,
                input_bound=bounds.input_bound,
                output_bound=bounds.output_bound,
            )
            _LOG.warning(
                "missing usage: charging estimate model=%s estimated_usd=%s "
                "input_bound=%d output_bound=%d (%s)",
                response.model_name,
                usd,
                bounds.input_bound,
                bounds.output_bound,
                exc,
            )
            return usd
        except Exception as exc:
            self.block(f"unpriceable response: {exc}")
            raise

    async def preflight_charge(self) -> None:
        """Refuse paid work when blocked/past cutoff/at stop line.

        Unresolved flag deliberately not checked: it stands during
        the builder request concurrent work (judge) runs alongside.
        """
        if self._blocked_reason is not None:
            raise AdmissionsBlockedError(
                f"admissions blocked: {self._blocked_reason}"
            )
        self.check_deadline()
        if self._total_stop is not None:
            totals = await self._store.get_many([self._total_key()])
            spent = totals.get(self._total_key(), Spent())
            if spent.usd >= self._total_stop:
                raise AdmissionsBlockedError(
                    f"total spend ${spent.usd} at/over stop line "
                    f"${self._total_stop}"
                )

    async def charge_actual(
        self,
        deps: AdmissionDeps,
        model_name: str,
        usage: RequestUsage | RunUsage,
        *,
        role: Role | None = None,
    ) -> Decimal:
        """Charge actual provider usage outside the request path.

        Same counters/ledger as charge_estimate, exact price at
        real rates, estimated=False. For the trajectory judge,
        whose concurrent call cannot use the unresolved-flag path.
        """
        if "|" in deps.admission_id:
            raise ValueError(
                f"admission_id {deps.admission_id!r} contains the store-key separator"
            )
        usd = self._prices.price_usage(
            model_name,
            usage
            if isinstance(usage, RequestUsage)
            else RequestUsage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
            ),
        )
        tokens = usage.input_tokens + usage.output_tokens
        entries = [
            SpendEntry(key=f"task|total|{deps.admission_id}|total", usd=usd, tokens=tokens, requests=1),
            SpendEntry(key=self._total_key(), usd=usd, tokens=tokens, requests=1),
            SpendEntry(key=f"role|total|{(role or deps.role).value}|total", usd=usd, tokens=tokens, requests=1),
        ]
        await self._store.add_many(entries)
        spend = SpendEvent(
            admission_id=deps.admission_id,
            role=role or deps.role,
            model=self._prices.resolve(model_name),
            provider=self._prices.provider_for(model_name),
            input_tokens=usage.input_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.output_reasoning_tokens,
            usd=usd,
            estimated=False,
        )
        try:
            await self.ledger.append(spend)
        except Exception as exc:
            self.block(f"spend ledger write failed: {exc!r}")
            raise
        _LOG.info(
            "actual charge role=%s admission=%s model=%s cost_usd=%s input=%d output=%d",
            (role or deps.role).value, deps.admission_id, spend.model, usd,
            usage.input_tokens, usage.output_tokens,
        )
        return usd

    async def charge_estimate(
        self,
        deps: AdmissionDeps,
        model_name: str,
        *,
        input_bound: int,
        output_bound: int,
    ) -> Decimal:
        """Charge a bounded estimate outside a model request.

        For billable work that cannot route through the gate's
        request path -- the trajectory judge evaluates concurrently
        with the builder, and the single unresolved-request flag
        would collide with the builder's in-flight request. Accrues
        the same task/total/role counters SpendLimits writes (same
        store keys) and appends an estimated ledger row, so the
        task-cap/total-stop totals include it: never silent undercount. Charged
        before the work runs; an evaluation that then fails or is
        cancelled overcounts by the bound, the safe direction.
        Unknown deployment raises before anything is charged.
        Preflight refuses (AdmissionsBlockedError, nothing charged)
        when blocked, past the deadline, or at/over the total stop
        line, so no paid work starts past the hard cutoff. The
        unresolved flag is not checked: it stands during the
        builder request this work runs concurrently with.
        """
        if self._blocked_reason is not None:
            raise AdmissionsBlockedError(
                f"admissions blocked: {self._blocked_reason}"
            )
        self.check_deadline()
        if self._total_stop is not None:
            totals = await self._store.get_many([self._total_key()])
            spent = totals.get(self._total_key(), Spent())
            if spent.usd >= self._total_stop:
                raise AdmissionsBlockedError(
                    f"total spend ${spent.usd} at/over stop line "
                    f"${self._total_stop}"
                )
        if "|" in deps.admission_id:
            raise ValueError(
                f"admission_id {deps.admission_id!r} contains the store-key separator"
            )
        usd = self._prices.estimate_usage(
            model_name, None, input_bound=input_bound, output_bound=output_bound
        )
        token = uuid.uuid4().hex
        entries = [
            SpendEntry(
                key=f"task|total|{deps.admission_id}|total",
                usd=usd,
                tokens=input_bound + output_bound,
                requests=1,
                token=token,
            ),
            SpendEntry(
                key=self._total_key(),
                usd=usd,
                tokens=input_bound + output_bound,
                requests=1,
                token=token,
            ),
            SpendEntry(
                key=f"role|total|{deps.role.value}|total",
                usd=usd,
                tokens=input_bound + output_bound,
                requests=1,
                token=token,
            ),
        ]
        await self._store.add_many(entries)
        spend = SpendEvent(
            admission_id=deps.admission_id,
            role=deps.role,
            model=self._prices.resolve(model_name),
            provider=self._prices.provider_for(model_name),
            input_tokens=input_bound,
            output_tokens=output_bound,
            usd=usd,
            estimated=True,
        )
        try:
            await self.ledger.append(spend)
        except Exception as exc:
            self.block(f"spend ledger write failed: {exc!r}")
            raise
        _LOG.info(
            "estimated charge role=%s admission=%s model=%s cost_usd=%s "
            "input_bound=%d output_bound=%d",
            deps.role.value,
            deps.admission_id,
            spend.model,
            usd,
            input_bound,
            output_bound,
        )
        return usd

    @staticmethod
    def _unresolved_detail(request: UnresolvedRequest) -> str:
        return (
            f"unresolved model request {request.request_id} "
            f"(admission {request.admission_id}, role {request.role}, "
            f"since {request.created_at.isoformat()}); accounting is "
            "not reconciled -- reconcile it and clear the "
            "spend-unresolved/current flag"
        )

    async def _begin_request(self, deps: AdmissionDeps) -> str:
        """Best-effort mark this request unresolved; never refuse it.

        D4: the flag is the uncertainty record, not a parking brake.
        A standing flag (concurrent or unreconciled request) or a
        failed mark is logged and the request proceeds; the record
        that exists stays visible via unresolved_for/cost_unknown.
        The standing-flag warning fires once per admission (an
        orphaned flag otherwise warns on every request of a run);
        repeats log the same line at info.
        """
        if self._blocked_reason is not None:
            raise AdmissionsBlockedError(
                f"admissions blocked: {self._blocked_reason}"
            )
        self.check_deadline()
        request = UnresolvedRequest(
            request_id=uuid.uuid4().hex,
            admission_id=deps.admission_id,
            role=deps.role.value,
            created_at=datetime.now(UTC),
        )
        try:
            marked = await self._unresolved.mark(request)
        except Exception as exc:
            _LOG.warning(
                "unresolved-request flag mark failed role=%s admission=%s: %s",
                deps.role.value,
                deps.admission_id,
                redact(str(exc)),
            )
            return request.request_id
        if marked:
            _LOG.info(
                "model request start role=%s admission=%s request=%s",
                deps.role.value,
                deps.admission_id,
                request.request_id,
            )
        else:
            # No await between check and add: atomic on the loop,
            # so concurrent requests of one admission warn once.
            first = deps.admission_id not in self._standing_flag_warned
            self._standing_flag_warned.add(deps.admission_id)
            log = _LOG.warning if first else _LOG.info
            log(
                "unresolved-request flag already standing; proceeding "
                "role=%s admission=%s request=%s",
                deps.role.value,
                deps.admission_id,
                request.request_id,
            )
        return request.request_id

    async def _finish_request(self, request_id: str) -> None:
        """Clear the flag after accrual + ledger reconciled.

        A clear that fails or finds another request's flag is
        logged only (D4): the response's accounting is reconciled
        and the standing record stays visible, never blocking.
        """
        try:
            cleared = await self._unresolved.clear(request_id)
        except Exception as exc:
            _LOG.warning(
                "could not clear unresolved-request flag %s: %s",
                request_id,
                redact(str(exc)),
            )
            return
        if not cleared:
            _LOG.warning(
                "unresolved-request flag %s was replaced before clear",
                request_id,
            )

    async def _finish_rate_limit_request(self, request_id: str) -> None:
        """Atomically clear an explicit no-usage rejection with its audit row."""
        try:
            current = await self._unresolved.current()
            if current is None:
                return
            if current.request_id != request_id:
                _LOG.warning(
                    "unresolved-request flag %s was replaced before rate-limit clear",
                    request_id,
                )
                return
            audit = unresolved_clear_audit_row(current, _RATE_LIMIT_AUDIT_NOTE)
            cleared = await self._unresolved.clear_with_audit(request_id, audit)
        except Exception as exc:
            _LOG.warning(
                "could not clear and audit rate-limited unresolved "
                "request %s: %s",
                request_id,
                redact(str(exc)),
            )
            return
        if not cleared:
            _LOG.warning(
                "unresolved-request flag %s changed before audited rate-limit clear",
                request_id,
            )

    async def _record(
        self,
        deps: AdmissionDeps,
        model_name: str | None,
        usage: RequestUsage | None,
        failed_attempt: bool,
        bounds: _PricingBounds,
    ) -> None:
        """Ledger one accrued response with role/model attribution.

        Recomputes the accrual's number from the same inputs: exact
        price when usage prices, the same estimate bound when it
        does not (estimated=True). A ledger write that fails blocks
        admissions, same rule as a failed counter write: never
        proceed on known-wrong accounting.
        """
        estimated = False
        try:
            usd = self._prices.price_usage(model_name, usage)
        except MissingUsageError:
            if not self._prices.has_price_row(model_name):
                raise
            usd = self._prices.estimate_usage(
                model_name,
                usage,
                input_bound=bounds.input_bound,
                output_bound=bounds.output_bound,
            )
            estimated = True
        spend = SpendEvent(
            admission_id=deps.admission_id,
            role=deps.role,
            model=self._prices.resolve(model_name),
            provider=self._prices.provider_for(model_name or ""),
            input_tokens=usage.input_tokens if usage is not None else bounds.input_bound,
            cache_read_tokens=usage.cache_read_tokens if usage is not None else 0,
            cache_write_tokens=usage.cache_write_tokens if usage is not None else 0,
            output_tokens=usage.output_tokens if usage is not None else bounds.output_bound,
            reasoning_tokens=usage.output_reasoning_tokens if usage is not None else 0,
            usd=usd,
            failed_attempt=failed_attempt,
            estimated=estimated,
        )
        try:
            await self.ledger.append(spend)
        except Exception as exc:
            self.block(f"spend ledger write failed: {exc!r}")
            raise
        _LOG.info(
            "model request finish role=%s admission=%s model=%s "
            "provider=%s cost_usd=%s input_tokens=%d output_tokens=%d "
            "cache_read_tokens=%d reasoning_tokens=%d "
            "failed_attempt=%s estimated=%s",
            deps.role.value,
            deps.admission_id,
            spend.model,
            spend.provider,
            spend.usd,
            spend.input_tokens,
            spend.output_tokens,
            spend.cache_read_tokens,
            spend.reasoning_tokens,
            failed_attempt,
            estimated,
        )

    async def cost_report(self, admission_id: str | None = None) -> CostReport:
        """Queryable totals: overall, or one admission's rollup."""
        return await self.ledger.report(admission_id)

    async def unresolved_for(
        self, admission_id: str
    ) -> UnresolvedRequest | None:
        """The standing unresolved flag iff it belongs to this admission.

        A flag for another admission says nothing about this one's
        recorded cost; a flag for this one means a request may have
        billed without a ledger entry, so recorded totals are a
        subtotal, never exact (issue #82). A read failure
        propagates: unknown, never read as clear.
        """
        current = await self._unresolved.current()
        if current is not None and current.admission_id == admission_id:
            return current
        return None

    def check_deadline(self, *, now: datetime | None = None) -> None:
        """Refuse past the configured cutoff, if one is configured.

        Unconfigured (None) means not enforced (issue #13).
        """
        moment = now or datetime.now(UTC)
        if self._deadline is not None and moment >= self._deadline:
            raise AdmissionsBlockedError(
                f"past deadline {self._deadline.isoformat()}"
            )

    async def check_admission(self, *, now: datetime | None = None) -> None:
        """Refuse before admitting work: blocked latch, cutoff, total.

        A standing unresolved-request flag is logged and admission
        proceeds (D4): the record stays visible, nothing parks on
        it. A knob configured None is not enforced (issue #13); a
        configured knob refuses past it, naming its value.
        """
        if self._blocked_reason is not None:
            raise AdmissionsBlockedError(f"admissions blocked: {self._blocked_reason}")
        self.check_deadline(now=now)
        try:
            unresolved = await self._unresolved.current()
        except Exception as exc:
            _LOG.warning(
                "unresolved-request flag unreadable at admission: %s",
                redact(str(exc)),
            )
            unresolved = None
        if unresolved is not None:
            _LOG.warning(
                "admitting with unresolved-request record standing: %s",
                self._unresolved_detail(unresolved),
            )
        if self._total_stop is not None:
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
