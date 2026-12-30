"""Price-refresh tests: fake catalog only, zero live Azure calls."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness.spend_limits import InMemorySpendStore

from varsity.catalog import (
    CatalogError,
    CatalogItem,
    dedup_meters,
    main,
    refresh_file,
    refresh_table,
)
from varsity.gate import SpendGate
from varsity.prices import PriceTable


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
        ("gpt-5.4-mini Inp Gl 1M Tokens", "0.825"),
        ("gpt-5.4-mini Ch Inp Gl 1M Tokens", "0.0825"),
        ("gpt-5.4-mini Outp Gl 1M Tokens", "4.95"),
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
    stale = PriceTable.load_default()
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
    table = PriceTable.load_default()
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
    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default(), task_cap_usd=Decimal("3"))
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
    gate = SpendGate(InMemorySpendStore(), PriceTable.load_default(), task_cap_usd=Decimal("3"))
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


def test_refresh_missing_deployment_fails_loud(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table_path.write_text(PriceTable.load_default().model_dump_json(indent=2))
    before = table_path.read_text()
    # Catalog has Astra and Luna but no Sol: fail loud, write nothing.
    with pytest.raises(CatalogError, match="gpt-6.2-sol"):
        refresh_file(table_path, tiered_items())
    assert table_path.read_text() == before


def test_refresh_without_cache_meters_leaves_rate_none() -> None:
    items = [i for i in sol_items() if "Ch Inp" not in i.meter_name and "Cd Wr" not in i.meter_name]
    refreshed = refresh_table(
        PriceTable.load_default(), items + tiered_items()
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


def test_cli_dry_run_and_write(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table = PriceTable.load_default()
    table.deployments["gpt-6.2-sol"].tiers[0].output_per_million = Decimal("99")
    table_path.write_text(table.model_dump_json(indent=2))
    items = sol_items() + tiered_items()

    assert main(["--table", str(table_path), "--dry-run"], items=items) == 0
    assert json.loads(table_path.read_text())["deployments"]["gpt-6.2-sol"]["tiers"][0][
        "output_per_million"
    ] == "99"

    assert main(["--table", str(table_path)], items=items) == 0
    written = PriceTable.model_validate(json.loads(table_path.read_text()))
    assert written.deployments["gpt-6.2-sol"].tiers[0].output_per_million == Decimal("10")


def test_cli_missing_model_returns_failure(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table_path.write_text(PriceTable.load_default().model_dump_json(indent=2))
    before = table_path.read_text()
    code = main(
        ["--table", str(table_path), "--model", "no-such-model"],
        items=sol_items() + tiered_items(),
    )
    assert code == 1
    assert table_path.read_text() == before


def test_cli_adds_new_model_with_display_name(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table_path.write_text(PriceTable.load_default().model_dump_json(indent=2))
    items = sol_items() + tiered_items() + [
        item("Large 3 Inp Gl 1M Tokens", "3"),
        item("Large 3 Outp Gl 1M Tokens", "9"),
    ]
    code = main(
        ["--table", str(table_path), "--model", "mistral-large-3=Large 3"],
        items=items,
    )
    assert code == 0
    written = PriceTable.model_validate(json.loads(table_path.read_text()))
    assert written.deployments["mistral-large-3"].tiers[0].input_per_million == Decimal("3")
    assert written.catalog_names["mistral-large-3"] == "Large 3"
