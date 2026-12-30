"""Price table: deployment rates from the storage registry (#236).

No registry data lives in code: the live registry is the storage
row varsity/registry.py reads, discovery and price refresh
write, and runtime pricing uses. An empty registry prices
nothing -- unknown deployment fails loud until deploy-time
discovery populates storage.

Exact pricing fails closed: unknown deployment or missing usage
raises, never $0. The gate's escape for
missing usage on a deployment WITH a price row is estimate_usage:
the spend already happened and the rates are known, so charge a
conservative bound and keep the work (owner decision, Dec 20, 2026)
instead of killing the run. Unknown deployment still fails loud.
"""

import logging
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, Field, model_validator
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

_PER_MILLION = Decimal(1_000_000)
_LOG = logging.getLogger(__name__)

#: Reasoning efforts least to most reasoning; the clamp order.
#: Desired effort is deploy config; supported efforts are a
#: per-deployment capability discovery records in the registry
#: (issue #221: 'max' is not accepted by every model).
REASONING_EFFORTS = (
    "none", "minimal", "low", "medium", "high", "xhigh", "max",
)


class UnknownDeploymentError(Exception):
    """Response model has no row in the price table."""


class UnsupportedEffortError(Exception):
    """Desired reasoning effort cannot be sent to the deployment.

    Unknown capability (registry entry predates effort discovery)
    or no supported effort at or below the desired one: fail
    loud instead of sending a request the model rejects -- or
    silently reasoning harder than configured.
    """


class MissingUsageError(Exception):
    """Response carries no usable usage; pricing it $0 would undercount."""


#: Providers a registry entry can name (issue #261). Foundry is
#: the default every pre-provider row reads back as; nvidia-nim
#: is the hosted NIM free tier (chat completions, $0 rates).
PROVIDERS = ("foundry", "nvidia-nim")

#: NVIDIA NIM hosted endpoint default (issue #261): config
#: (VARSITY_NIM_BASE_URL) overrides it; one home for the literal.
NIM_DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"


class PriceTier(BaseModel):
    # Rates are non-negative here; DeploymentPrices enforces the
    # provider rule (Foundry > 0, NIM free tier exactly 0) so a
    # $0 Foundry row can never price calls free by accident.
    min_input_tokens: int = Field(ge=0)
    input_per_million: Decimal = Field(ge=0)
    output_per_million: Decimal = Field(ge=0)
    cached_input_per_million: Decimal | None = Field(default=None, ge=0)
    cache_write_per_million: Decimal | None = Field(default=None, ge=0)


class DeploymentPrices(BaseModel):
    """One registry entry: identity + endpoint + price tiers.

    The registry lives in storage (#236), never in code;
    selection lives in .env (VARSITY_ROLE_MODEL), never here.
    format/model/version/sku feed deployment creation at deploy; endpoint picks Responses vs Chat Completions wiring
    in code. sku also picks the catalog price zone at refresh /
    discovery (GlobalStandard=Gl, DataZoneStandard=Dz,
    Standard=Regnl). supported_efforts is the reasoning-effort
    capability discovery derives per model (catalog.py); None
    means the entry predates effort discovery and runtime
    refuses to guess (deploy.sh resolution backfills it).
    """

    format: str = "OpenAI"
    model: str = ""
    version: str = ""
    # Provider identity (issue #261): rows written before this
    # field read back as Foundry, which is what they are.
    provider: str = "foundry"
    endpoint: str = "responses"
    tiered: bool = False
    capacity_unit: str = "tpm-thousands"
    sku: str = "GlobalStandard"
    supported_efforts: list[str] | None = None
    tiers: list[PriceTier] = Field(min_length=1)

    @model_validator(mode="after")
    def _tiers_sorted(self) -> Self:
        mins = [t.min_input_tokens for t in self.tiers]
        if mins != sorted(mins) or mins[0] != 0:
            raise ValueError("tiers must start at 0 and ascend by min_input_tokens")
        if self.provider not in PROVIDERS:
            raise ValueError(
                f"provider must be one of {list(PROVIDERS)}, "
                f"got {self.provider!r}"
            )
        rates = [
            rate
            for tier in self.tiers
            for rate in (
                tier.input_per_million,
                tier.output_per_million,
                tier.cached_input_per_million,
                tier.cache_write_per_million,
            )
            if rate is not None
        ]
        if self.provider == "nvidia-nim":
            # Free tier only in this slice: $0 is the provider's
            # price, not an invented one. A paid NIM mode needs
            # discovered/configured pricing first and fails loud
            # here until then. Effort is omitted uniformly, so a
            # recorded effort set would be a lie; [] records that.
            if self.endpoint != "chat":
                raise ValueError("nvidia-nim entries use the chat endpoint")
            if any(rate != 0 for rate in rates):
                raise ValueError(
                    "nvidia-nim registry rates must be $0 (free tier); "
                    "paid NIM pricing is not configured"
                )
            if self.supported_efforts:
                raise ValueError(
                    "nvidia-nim entries record no supported efforts; "
                    "reasoning_effort is omitted for NIM"
                )
        elif any(rate == 0 for rate in rates):
            raise ValueError(
                "foundry registry rates must be positive; a $0 row "
                "would price calls free"
            )
        if self.supported_efforts is not None:
            unknown = [
                e for e in self.supported_efforts
                if e not in REASONING_EFFORTS
            ]
            if unknown or (
                not self.supported_efforts and self.provider != "nvidia-nim"
            ):
                raise ValueError(
                    "supported_efforts must be a non-empty subset of "
                    f"{list(REASONING_EFFORTS)}, got {self.supported_efforts}"
                )
            # Canonical clamp order, duplicates dropped.
            self.supported_efforts = [
                e for e in REASONING_EFFORTS if e in self.supported_efforts
            ]
        return self

    def tier_for(self, input_tokens: int) -> PriceTier:
        chosen = self.tiers[0]
        for tier in self.tiers:
            if input_tokens >= tier.min_input_tokens:
                chosen = tier
        return chosen


class PriceTable(BaseModel):
    deployments: dict[str, DeploymentPrices]
    #: Deployment -> Azure Retail Prices catalog display name, when it
    #: does not normalize to the deployment name (refresh matching).
    catalog_names: dict[str, str] = Field(default_factory=dict)
    #: Response model name -> deployment row (dated snapshots etc.).
    aliases: dict[str, str] = Field(default_factory=dict)

    def _entry(self, deployment: str) -> DeploymentPrices:
        entry = self.deployments.get(self.resolve(deployment))
        if entry is None:
            raise UnknownDeploymentError(
                f"deployment {deployment!r} not in model registry; "
                "deploy.sh discovers selected models into the "
                "storage registry"
            )
        return entry

    def endpoint_for(self, deployment: str) -> str:
        """Endpoint style from the registry; unknown fails loud."""
        return self._entry(deployment).endpoint

    def provider_for(self, deployment: str) -> str:
        """Provider from the registry; unknown fails loud."""
        return self._entry(deployment).provider

    def clamp_effort(self, deployment: str, desired: str) -> str:
        """Desired effort clamped to the deployment's capability.

        Highest supported effort at or below ``desired``; a clamp
        is logged, never silent. Unknown deployment, an entry
        with no recorded capability, or no supported effort at
        or below desired raises instead of sending a request
        the model would reject (issue #221).
        """
        entry = self._entry(deployment)
        if entry.provider == "nvidia-nim":
            raise UnsupportedEffortError(
                f"deployment {deployment!r} is nvidia-nim; "
                "reasoning_effort is omitted for NIM, never clamped"
            )
        if desired not in REASONING_EFFORTS:
            raise UnsupportedEffortError(
                f"desired reasoning effort {desired!r} is not one of "
                f"{list(REASONING_EFFORTS)}"
            )
        if entry.supported_efforts is None:
            raise UnsupportedEffortError(
                f"deployment {deployment!r} has no supported "
                "reasoning efforts recorded in the registry; "
                "re-run deploy.sh so discovery backfills the "
                "capability instead of guessing"
            )
        ceiling = REASONING_EFFORTS.index(desired)
        supported = [
            e for e in entry.supported_efforts
            if REASONING_EFFORTS.index(e) <= ceiling
        ]
        if not supported:
            raise UnsupportedEffortError(
                f"deployment {deployment!r} supports reasoning "
                f"efforts {entry.supported_efforts}, none at or "
                f"below desired {desired!r}; raise the configured "
                "effort for this deployment"
            )
        clamped = supported[-1]
        if clamped != desired:
            _LOG.warning(
                "reasoning effort clamped deployment=%s desired=%s "
                "supported=%s sending=%s",
                deployment, desired, entry.supported_efforts, clamped,
            )
        return clamped

    def has_price_row(self, model_name: str | None) -> bool:
        return self.resolve(model_name) in self.deployments

    def resolve(self, model_name: str | None) -> str:
        """Deployment row key for a response model name, via aliases."""
        name = model_name or ""
        return self.aliases.get(name, name)

    def price_response(self, response: ModelResponse) -> Decimal:
        """PriceFunc for SpendLimits: Decimal cost, or raise (fail closed)."""
        try:
            return self.price_usage(response.model_name, response.usage)
        except MissingUsageError:
            usage = response.usage
            _LOG.warning(
                "unpriceable response model=%s provider_response_id=%s "
                "finish_reason=%s usage=%s",
                response.model_name,
                response.provider_response_id,
                response.finish_reason,
                None
                if usage is None
                else (
                    f"input={usage.input_tokens} output={usage.output_tokens} "
                    f"cache_read={usage.cache_read_tokens} "
                    f"cache_write={usage.cache_write_tokens} "
                    f"unmeasured_requests={usage.unmeasured_requests}"
                ),
            )
            raise

    def price_usage(self, model_name: str | None, usage: RequestUsage | None) -> Decimal:
        """Price one usage record; missing usage/unknown model raises."""
        if usage is None:
            raise MissingUsageError(
                f"usage is None on response from {model_name!r}; "
                "refusing to price at $0"
            )
        if usage.unmeasured_requests:
            raise MissingUsageError(
                f"provider returned no usage (unmeasured_requests="
                f"{usage.unmeasured_requests}) for {model_name!r}; "
                "refusing to price at $0"
            )
        if usage.input_tokens == 0 and usage.output_tokens == 0:
            raise MissingUsageError(
                f"zero input/output tokens on response from {model_name!r}; "
                "refusing to price at $0"
            )
        prices = self.deployments.get(self.resolve(model_name))
        if prices is None:
            raise UnknownDeploymentError(
                f"no price row for deployment {model_name!r}"
            )
        tier = prices.tier_for(usage.input_tokens)
        cache_read = usage.cache_read_tokens
        cache_write = usage.cache_write_tokens
        if cache_read and tier.cached_input_per_million is None:
            raise MissingUsageError(
                f"{cache_read} cache-read tokens but no cached rate for "
                f"{model_name!r}; refusing input-rate fallback"
            )
        if cache_write and tier.cache_write_per_million is None:
            raise MissingUsageError(
                f"{cache_write} cache-write tokens but no cache-write rate for "
                f"{model_name!r}; refusing input-rate fallback"
            )
        uncached = max(usage.input_tokens - cache_read - cache_write, 0)
        total = (
            Decimal(uncached) * tier.input_per_million
            + Decimal(cache_read) * (tier.cached_input_per_million or Decimal(0))
            + Decimal(cache_write) * (tier.cache_write_per_million or Decimal(0))
            + Decimal(usage.output_tokens) * tier.output_per_million
        )
        return total / _PER_MILLION


    def estimate_usage(
        self,
        model_name: str | None,
        usage: RequestUsage | None,
        *,
        input_bound: int,
        output_bound: int,
    ) -> Decimal:
        """Conservative bound for a response exact pricing refused.

        Missing/zero usage: input bound at the higher of the
        uncached and cache-write input rates (unobserved input may
        all be cache-write) plus output bound at the output rate,
        tier selected by the bound. Usage present but unpriceable
        only for cache tokens
        without a cached rate: those tokens price at the uncached
        input rate. Unmeasured usage with partial tokens: the
        larger of the known-token price and the bound, since the
        unmeasured portion is unknown. Unknown deployment raises:
        no rates, no bound, fail loud as before.
        """
        prices = self.deployments.get(self.resolve(model_name))
        if prices is None:
            raise UnknownDeploymentError(
                f"no price row for deployment {model_name!r}"
            )
        tier = prices.tier_for(input_bound)
        input_rate = max(
            tier.input_per_million, tier.cache_write_per_million or Decimal(0)
        )
        bound = (
            Decimal(input_bound) * input_rate
            + Decimal(output_bound) * tier.output_per_million
        ) / _PER_MILLION
        if usage is None or (usage.input_tokens == 0 and usage.output_tokens == 0):
            return bound
        tier = prices.tier_for(usage.input_tokens)
        cache_read = usage.cache_read_tokens
        cache_write = usage.cache_write_tokens
        uncached = max(usage.input_tokens - cache_read - cache_write, 0)
        known = (
            Decimal(uncached) * tier.input_per_million
            + Decimal(cache_read)
            * (tier.cached_input_per_million or tier.input_per_million)
            + Decimal(cache_write)
            * (tier.cache_write_per_million or tier.input_per_million)
            + Decimal(usage.output_tokens) * tier.output_per_million
        ) / _PER_MILLION
        return max(known, bound) if usage.unmeasured_requests else known
