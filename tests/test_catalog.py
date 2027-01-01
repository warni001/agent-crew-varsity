"""Price-refresh tests: fake catalog only, zero live Azure calls.

Refresh updates the storage registry (#236), never a file.
"""

from decimal import Decimal
from io import BytesIO
from typing import Any

import pytest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.catalog import (
    CatalogError,
    CatalogItem,
    _parse_meter,
    dedup_meters,
    fetch_nim_model_ids,
    main,
    refresh_registry,
    refresh_table,
)
from varsity.gate import SpendGate
from varsity.prices import PriceTable
from varsity.registry import InMemoryRegistryStore
from price_fixture import price_table


@pytest.mark.parametrize(
    "base_url",
    [
        "http://localhost:8000/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "https://nim.example/v1",
    ],
)
def test_fetch_nim_model_ids_accepts_https_and_loopback_http(
    base_url: str,
) -> None:
    requested_urls: list[str] = []

    def opener(request: Any, timeout: int) -> BytesIO:
        requested_urls.append(request.full_url)
        assert timeout == 30
        return BytesIO(b'{"data": []}')

    assert fetch_nim_model_ids(base_url, "test-nim-key", opener=opener) == set()
    assert requested_urls == [f"{base_url}/models"]


def test_fetch_nim_model_ids_rejects_http_remote_without_request() -> None:
    requested_urls: list[str] = []

    def opener(request: Any, timeout: int) -> BytesIO:
        requested_urls.append(request.full_url)
        return BytesIO(b'{"data": []}')

    with pytest.raises(
        CatalogError,
        match="VARSITY_NIM_BASE_URL must use https for non-loopback",
    ):
        fetch_nim_model_ids(
            "http://nim.example/v1", "test-nim-key", opener=opener
        )
    assert requested_urls == []


def store_with(table: PriceTable | None = None) -> InMemoryRegistryStore:
    store = InMemoryRegistryStore()
    store.create(table if table is not None else price_table())
    return store


def stored(store: InMemoryRegistryStore) -> PriceTable:
    snapshot = store.read()
    assert snapshot is not None
    return snapshot.table


def item(meter: str, price: str, unit: str = "1M") -> CatalogItem:
    return CatalogItem.model_validate(
        {"meterName": meter, "retailPrice": price, "unitOfMeasure": unit}
    )


def tiered_items() -> list[CatalogItem]:
    rows = [
        ("6.3-astra ShortCo Inp Std Gl 1M Tokens", "8"),
        ("6.3-astra ShortCo Ch Inp Std Gl 1M Tokens", "0.4"),
        ("6.3-astra ShortCo Cd Wr Std Gl 1M Tokens", "10"),
        ("6.3-astra ShortCo Outp Std Gl 1M Tokens", "40"),
        ("6.3-astra LongCo Inp Std Gl 1M Tokens", "16"),
        ("6.3-astra LongCo Ch Inp Std Gl 1M Tokens", "0.8"),
        ("6.3-astra LongCo Cd Wr Std Gl 1M Tokens", "20"),
        ("6.3-astra LongCo Outp Std Gl 1M Tokens", "60"),
        # Flex tier and training meters must not leak into the row.
        ("6.3-astra ShortCo Inp Flex Gl 1M Tokens", "4"),
        ("6.3-astra ShortCo Inp Training Std Gl 1M Tokens", "1"),
        ("6-luna ShortCo Inp Std Gl 1M Tokens", "0.1"),
        ("6-luna ShortCo Outp Std Gl 1M Tokens", "0.5"),
        ("6-luna ShortCo Ch Inp Std Gl 1M Tokens", "0.01"),
        ("6-luna ShortCo Cd Wr Std Gl 1M Tokens", "0.125"),
        ("6-luna LongCo Inp Std Gl 1M Tokens", "0.2"),
        ("6-luna LongCo Outp Std Gl 1M Tokens", "0.75"),
        ("6-luna LongCo Ch Inp Std Gl 1M Tokens", "0.02"),
        ("6-luna LongCo Cd Wr Std Gl 1M Tokens", "0.25"),
        ("DeepSeek V4.1 Flash 1017 Inp Gl 1M Tokens", "0.3"),
        ("DeepSeek V4.1 Flash 1017 Ch Inp Gl 1M Tokens", "0.006"),
        ("DeepSeek V4.1 Flash 1017 Outp Gl 1M Tokens", "1.2"),
    ]
    return [item(meter, price) for meter, price in rows]


def sol_items() -> list[CatalogItem]:
    rows = [
        ("gpt-6.2-sol ShortCo Inp Std Gl 1M Tokens", "2"),
        ("gpt-6.2-sol ShortCo Ch Inp Std Gl 1M Tokens", "0.1"),
        ("gpt-6.2-sol ShortCo Cd Wr Std Gl 1M Tokens", "2.5"),
        ("gpt-6.2-sol ShortCo Outp Std Gl 1M Tokens", "10"),
        ("gpt-6.2-sol LongCo Inp Std Gl 1M Tokens", "4"),
        ("gpt-6.2-sol LongCo Ch Inp Std Gl 1M Tokens", "0.2"),
        ("gpt-6.2-sol LongCo Cd Wr Std Gl 1M Tokens", "5"),
        ("gpt-6.2-sol LongCo Outp Std Gl 1M Tokens", "15"),
    ]
    return [item(meter, price) for meter, price in rows]


def test_refresh_updates_rates_including_cached() -> None:
    stale = price_table()
    stale.deployments["gpt-6.2-sol"].tiers[0].input_per_million = Decimal("99")
    refreshed = refresh_table(stale, sol_items() + tiered_items())
    sol = refreshed.deployments["gpt-6.2-sol"].tiers[0]
    assert sol.input_per_million == Decimal("2")
    assert sol.cached_input_per_million == Decimal("0.1")
    assert sol.cache_write_per_million == Decimal("2.5")
    sol_tiers = refreshed.deployments["gpt-6.2-sol"].tiers
    assert [t.min_input_tokens for t in sol_tiers] == [0, 272_001]
    assert sol_tiers[1].input_per_million == Decimal("4")
    assert sol_tiers[1].output_per_million == Decimal("15")
    assert sol_tiers[1].cached_input_per_million == Decimal("0.2")
    assert sol_tiers[1].cache_write_per_million == Decimal("5")
    astra = refreshed.deployments["gpt-6.3-astra"].tiers
    assert [t.min_input_tokens for t in astra] == [0, 272_001]
    assert astra[0].cached_input_per_million == Decimal("0.4")
    assert astra[1].input_per_million == Decimal("16")
    assert astra[1].output_per_million == Decimal("60")
    assert astra[1].cache_write_per_million == Decimal("20")
    # Input table untouched; aliases/catalog names preserved.
    assert stale.deployments["gpt-6.2-sol"].tiers[0].input_per_million == Decimal("99")
    assert refreshed.catalog_names["gpt-6.3-astra"] == "6.3-astra"
    assert refreshed.aliases["gpt-6-3-astra"] == "gpt-6.3-astra"
    assert refreshed.aliases["gpt-6-2-sol"] == "gpt-6.2-sol"
    assert refreshed.catalog_names["gpt-6-luna"] == "6-luna"
    assert refreshed.resolve("gpt-6-luna-2026-09-22") == "gpt-6-luna"
    # The refreshed row uses the verified rates for every meter and tier.
    luna = stale.deployments["gpt-6-luna"]
    assert [tier.min_input_tokens for tier in luna.tiers] == [0, 272_001]
    assert refreshed.deployments["gpt-6-luna"] == luna


def test_hyphenated_deployment_names_still_resolve_via_alias() -> None:
    # Pre-rename ledger rows carry hyphenated deployment names; they must
    # keep pricing against the dotted primary rows.
    table = price_table()
    usage = RequestUsage(input_tokens=1_000_000, output_tokens=100_000)
    assert table.resolve("gpt-6-2-sol") == "gpt-6.2-sol"
    assert table.resolve("gpt-6-3-astra") == "gpt-6.3-astra"
    assert table.price_usage("gpt-6-2-sol", usage) == table.price_usage(
        "gpt-6.2-sol", usage
    )
    assert table.price_usage("gpt-6-3-astra", usage) == table.price_usage(
        "gpt-6.3-astra", usage
    )


@pytest.mark.parametrize(
    ("input_tokens", "expected_usd"), [(272_000, "0.0437"), (272_001, "0.0749002")]
)
def test_spend_gate_prices_luna_at_context_boundary(input_tokens: int, expected_usd: str) -> None:
    gate = SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    price = gate.capability().price
    assert price is not None
    response = ModelResponse(
        parts=[],
        model_name="gpt-6-luna",
        usage=RequestUsage(
            input_tokens=input_tokens,
            output_tokens=50_000,
            cache_read_tokens=100_000,
            cache_write_tokens=20_000,
        ),
    )
    assert price(response) == Decimal(expected_usd)
    assert gate.blocked_reason is None


@pytest.mark.parametrize(
    ("input_tokens", "expected_usd"), [(272_000, "0.864"), (272_001, "1.478004")]
)
def test_spend_gate_prices_sol_at_context_boundary(input_tokens: int, expected_usd: str) -> None:
    # Independently calculated, cache tokens carved out of input:
    # ShCo 272,000: 152k uncached @2 + 100k cached @0.1 + 20k write
    # @2.5 + 50k out @10 = 0.304+0.01+0.05+0.5 = $0.864.
    # LoCo 272,001: 152,001 uncached @4 + 100k cached @0.2 + 20k
    # write @5 + 50k out @15 = 0.608004+0.02+0.1+0.75 = $1.478004.
    gate = SpendGate(InMemorySpendStore(), price_table(), task_cap_usd=Decimal("3"))
    price = gate.capability().price
    assert price is not None
    response = ModelResponse(
        parts=[],
        model_name="gpt-6.2-sol",
        usage=RequestUsage(
            input_tokens=input_tokens,
            output_tokens=50_000,
            cache_read_tokens=100_000,
            cache_write_tokens=20_000,
        ),
    )
    assert price(response) == Decimal(expected_usd)
    assert gate.blocked_reason is None


def test_refresh_missing_deployment_fails_loud() -> None:
    store = store_with()
    before = stored(store)
    # Catalog has Astra and Luna but no Sol: fail loud, write nothing.
    with pytest.raises(CatalogError, match="gpt-6.2-sol"):
        refresh_registry(store, tiered_items())
    assert stored(store) == before


def test_refresh_without_cache_meters_leaves_rate_none() -> None:
    items = [i for i in sol_items() if "Ch Inp" not in i.meter_name and "Cd Wr" not in i.meter_name]
    refreshed = refresh_table(
        price_table(), items + tiered_items()
    )
    sol = refreshed.deployments["gpt-6.2-sol"].tiers[0]
    assert sol.cached_input_per_million is None
    assert sol.cache_write_per_million is None


def test_dedup_lowest_region_and_unit_scaling() -> None:
    meters = dedup_meters(
        [
            item("m Inp Gl 1M Tokens", "2.10"),
            item("m Inp Gl 1M Tokens", "2.00"),
            item("m Outp Gl 1K Tokens", "0.01", unit="1K"),  # $10 per 1M
            item("not a token meter", "5", unit="1 Hour"),
        ]
    )
    assert meters["m Inp Gl 1M Tokens"] == Decimal("2.00")
    assert meters["m Outp Gl 1K Tokens"] == Decimal("10")
    assert "not a token meter" not in meters


def test_cli_dry_run_and_write() -> None:
    table = price_table()
    table.deployments["gpt-6.2-sol"].tiers[0].output_per_million = Decimal("99")
    store = store_with(table)
    items = sol_items() + tiered_items()

    assert main(["--dry-run"], items=items, store=store) == 0
    assert stored(store).deployments["gpt-6.2-sol"].tiers[0].output_per_million == Decimal("99")

    assert main([], items=items, store=store) == 0
    written = stored(store)
    assert written.deployments["gpt-6.2-sol"].tiers[0].output_per_million == Decimal("10")


def test_cli_missing_model_returns_failure() -> None:
    store = store_with()
    before = stored(store)
    code = main(
        ["--model", "no-such-model"],
        items=sol_items() + tiered_items(),
        store=store,
    )
    assert code == 1
    assert stored(store) == before


def test_cli_adds_new_model_with_display_name() -> None:
    store = store_with()
    items = sol_items() + tiered_items() + [
        item("Large 3 Inp Gl 1M Tokens", "3"),
        item("Large 3 Outp Gl 1M Tokens", "9"),
    ]
    code = main(
        ["--model", "mistral-large-3=Large 3"],
        items=items,
        store=store,
    )
    assert code == 0
    written = stored(store)
    assert written.deployments["mistral-large-3"].tiers[0].input_per_million == Decimal("3")
    assert written.catalog_names["mistral-large-3"] == "Large 3"


@pytest.mark.parametrize(
    ("meter", "key"),
    [
        # Provider prefix stays in the model; zone before kind
        # moves into the zone field, never dropped.
        ("FW Acme 5.3 DZ Inp Tokens",
         ("fwacme53", "input", "", "", "dz", "FW Acme 5.3")),
        ("Acme 9 Inp - US DZ 1M Tokens",
         ("acme9", "input", "", "", "usdz", "Acme 9")),
        ("Acme 9 Input Data Zone Tokens",
         ("acme9", "input", "", "", "dz", "Acme 9")),
        ("acme-4-Input Tokens",
         ("acme4", "input", "", "", "", "acme-4")),
        ("Acme 9 Inp PP Gl 1M Tokens",
         ("acme9", "input", "", "pp", "gl", "Acme 9")),
        ("Acme 9 Opt Fl Gl 1M Tokens",
         ("acme9", "output", "", "flex", "gl", "Acme 9")),
        ("Acme 9 Inp DZ L Tokens",
         ("acme9", "input", "long-l", "", "dz", "Acme 9")),
        ("Acme 9 ShortCo Cd Wr Std Gl 1M Tokens",
         ("acme9", "cache_write", "short", "std", "gl", "Acme 9")),
        # Bare "cached" and cache-write retention variants are
        # distinct provider/retention rows: unparsed, so they
        # cannot collapse into the priced key.
        ("Acme 9 Cached Glbl Tokens", None),
        ("Acme 9 ShCo CdWr12h Gl 1M Tokens", None),
        ("Acme 9 Inp FT Gl 1M Tokens", None),
        ("Acme 9 Batch Inp Gl 1M Tokens", None),
    ],
)
def test_meter_key_is_collision_free(
    meter: str, key: tuple[str, str, str, str, str, str] | None
) -> None:
    assert _parse_meter(meter) == key
