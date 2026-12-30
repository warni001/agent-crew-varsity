"""Synthetic price table for offline tests.

The live registry is in storage (#236) and no registry data
lives in code; tests that price responses or build model wiring
need a table, so they use this fixture. Rates/identities are
test data only -- nothing at runtime reads this file.
"""

from varsity.prices import PriceTable

_TABLE = {
    "deployments": {
        "gpt-6.2-sol": {
            "format": "OpenAI",
            "model": "gpt-6.2-sol",
            "version": "2026-11-17",
            "endpoint": "responses",
            "tiered": True,
            "capacity_unit": "tpm-thousands",
            "supported_efforts": ["low", "medium", "high", "xhigh", "max"],
            "tiers": [
                {
                    "min_input_tokens": 0,
                    "input_per_million": "2",
                    "output_per_million": "10",
                    "cached_input_per_million": "0.1",
                    "cache_write_per_million": "2.5",
                },
                {
                    "min_input_tokens": 272001,
                    "input_per_million": "4",
                    "output_per_million": "15",
                    "cached_input_per_million": "0.2",
                    "cache_write_per_million": "5",
                },
            ],
        },
        "gpt-6.3-astra": {
            "format": "OpenAI",
            "model": "gpt-6.3-astra",
            "version": "2026-12-11",
            "endpoint": "responses",
            "tiered": True,
            "capacity_unit": "tpm-thousands",
            "supported_efforts": ["low", "medium", "high", "xhigh"],
            "tiers": [
                {
                    "min_input_tokens": 0,
                    "input_per_million": "8",
                    "output_per_million": "40",
                    "cached_input_per_million": "0.4",
                    "cache_write_per_million": "10",
                },
                {
                    "min_input_tokens": 272001,
                    "input_per_million": "16",
                    "output_per_million": "60",
                    "cached_input_per_million": "0.8",
                    "cache_write_per_million": "20",
                },
            ],
        },
        "gpt-6-luna": {
            "format": "OpenAI",
            "model": "gpt-6-luna",
            "version": "2026-09-22",
            "endpoint": "responses",
            "tiered": True,
            "capacity_unit": "tpm-thousands",
            "supported_efforts": ["none", "low", "medium", "high", "xhigh", "max"],
            "tiers": [
                {
                    "min_input_tokens": 0,
                    "input_per_million": "0.1",
                    "output_per_million": "0.5",
                    "cached_input_per_million": "0.01",
                    "cache_write_per_million": "0.125",
                },
                {
                    "min_input_tokens": 272001,
                    "input_per_million": "0.2",
                    "output_per_million": "0.75",
                    "cached_input_per_million": "0.02",
                    "cache_write_per_million": "0.25",
                },
            ],
        },
        "deepseek-v4.1-flash-1017": {
            "format": "DeepSeek",
            "model": "DeepSeek-V4.1-Flash-1017",
            "version": "2026-10-17",
            "endpoint": "chat",
            "tiered": False,
            "capacity_unit": "rpm",
            "supported_efforts": ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
            "tiers": [
                {
                    "min_input_tokens": 0,
                    "input_per_million": "0.3",
                    "output_per_million": "1.2",
                    "cached_input_per_million": "0.006",
                }
            ],
        },
    },
    "catalog_names": {
        "gpt-6.3-astra": "6.3-astra",
        "gpt-6-luna": "6-luna",
    },
    "aliases": {
        "gpt-6-2-sol": "gpt-6.2-sol",
        "gpt-6.2-sol-2026-11-17": "gpt-6.2-sol",
        "gpt-6-3-astra": "gpt-6.3-astra",
        "gpt-6.3-astra-2026-12-11": "gpt-6.3-astra",
        "gpt-6-luna-2026-09-22": "gpt-6-luna",
        "DeepSeek-V4.1-Flash-1017-2026-10-17": "deepseek-v4.1-flash-1017",
        "DeepSeek-V4.1-Flash-1017": "deepseek-v4.1-flash-1017",
    },
}


def price_table() -> PriceTable:
    """Fresh fixture table (tests mutate tiers)."""
    return PriceTable.model_validate(_TABLE)
