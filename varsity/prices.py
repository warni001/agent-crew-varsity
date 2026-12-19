"""Price table port: deployment rates from model_prices.json.

Fails closed: unknown deployment or missing usage raises, never $0
(FEATURE-MAP.md section 3; closes old-crew decision #453 in the safe
direction). Cache tokens with no cached rate in the table also raise
rather than silently falling back to input pricing.
"""

import json
import logging
from decimal import Decimal
from importlib import resources
from typing import Self

from pydantic import BaseModel, Field, model_validator
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage

_PER_MILLION = Decimal(1_000_000)
_LOG = logging.getLogger(__name__)


class UnknownDeploymentError(Exception):
    """Response model has no row in the price table."""


class MissingUsageError(Exception):
    """Response carries no usable usage; pricing it $0 would undercount."""


class PriceTier(BaseModel):
    min_input_tokens: int = Field(ge=0)
    input_per_million: Decimal = Field(gt=0)
    output_per_million: Decimal = Field(gt=0)
    cached_input_per_million: Decimal | None = Field(default=None, gt=0)
    cache_write_per_million: Decimal | None = Field(default=None, gt=0)


class DeploymentPrices(BaseModel):
    tiers: list[PriceTier] = Field(min_length=1)

    @model_validator(mode="after")
    def _tiers_sorted(self) -> Self:
        mins = [t.min_input_tokens for t in self.tiers]
        if mins != sorted(mins) or mins[0] != 0:
            raise ValueError("tiers must start at 0 and ascend by min_input_tokens")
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

    @classmethod
    def load_default(cls) -> Self:
        text = resources.files("varsity").joinpath("model_prices.json").read_text()
        return cls.model_validate(json.loads(text))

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
