"""Price-refresh tests: fake catalog only, zero live Azure calls."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from varsity.catalog import (
    CatalogError,
    CatalogItem,
    dedup_meters,
    main,
    refresh_file,
    refresh_table,
)
from varsity.prices import PriceTable


def item(meter: str, price: str, unit: str = "1M") -> CatalogItem:
    return CatalogItem.model_validate(
        {"meterName": meter, "retailPrice": price, "unitOfMeasure": unit}
    )


def astra_items() -> list[CatalogItem]:
    rows = [
        ("6.2-astra ShortCo Inp Std Gl 1M Tokens", "8"),
        ("6.2-astra ShortCo Ch Inp Std Gl 1M Tokens", "0.4"),
        ("6.2-astra ShortCo Cd Wr Std Gl 1M Tokens", "10"),
        ("6.2-astra ShortCo Outp Std Gl 1M Tokens", "40"),
        ("6.2-astra LongCo Inp Std Gl 1M Tokens", "16"),
        ("6.2-astra LongCo Ch Inp Std Gl 1M Tokens", "0.8"),
        ("6.2-astra LongCo Cd Wr Std Gl 1M Tokens", "20"),
        ("6.2-astra LongCo Outp Std Gl 1M Tokens", "60"),
        # Flex tier and training meters must not leak into the row.
        ("6.2-astra ShortCo Inp Flex Gl 1M Tokens", "4"),
        ("6.2-astra ShortCo Inp Training Std Gl 1M Tokens", "1"),
    ]
    return [item(meter, price) for meter, price in rows]


def sol_items() -> list[CatalogItem]:
    rows = [
        ("gpt-6-2-sol Inp Gl 1M Tokens", "2"),
        ("gpt-6-2-sol Cache Inp Gl 1M Tokens", "0.1"),
        ("gpt-6-2-sol Cd Wr Gl 1M Tokens", "2.5"),
        ("gpt-6-2-sol Outp Gl 1M Tokens", "10"),
    ]
    return [item(meter, price) for meter, price in rows]


def test_refresh_updates_rates_including_cached() -> None:
    stale = PriceTable.load_default()
    stale.deployments["gpt-6-2-sol"].tiers[0].input_per_million = Decimal("99")
    refreshed = refresh_table(stale, sol_items() + astra_items())
    sol = refreshed.deployments["gpt-6-2-sol"].tiers[0]
    assert sol.input_per_million == Decimal("2")
    assert sol.cached_input_per_million == Decimal("0.1")
    assert sol.cache_write_per_million == Decimal("2.5")
    astra = refreshed.deployments["gpt-6-2-astra"].tiers
    assert [t.min_input_tokens for t in astra] == [0, 272_001]
    assert astra[0].cached_input_per_million == Decimal("0.4")
    assert astra[1].input_per_million == Decimal("16")
    assert astra[1].output_per_million == Decimal("60")
    assert astra[1].cache_write_per_million == Decimal("20")
    # Input table untouched; aliases/catalog names preserved.
    assert stale.deployments["gpt-6-2-sol"].tiers[0].input_per_million == Decimal("99")
    assert refreshed.catalog_names["gpt-6-2-astra"] == "6.2-astra"
    assert refreshed.aliases["gpt-6.2-astra"] == "gpt-6-2-astra"


def test_refresh_missing_deployment_fails_loud(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table_path.write_text(PriceTable.load_default().model_dump_json(indent=2))
    before = table_path.read_text()
    # Catalog has Astra but no Sol: fail loud, write nothing.
    with pytest.raises(CatalogError, match="gpt-6-2-sol"):
        refresh_file(table_path, astra_items())
    assert table_path.read_text() == before


def test_refresh_without_cache_meters_leaves_rate_none() -> None:
    items = [i for i in sol_items() if "Cache" not in i.meter_name and "Cd Wr" not in i.meter_name]
    refreshed = refresh_table(
        PriceTable.load_default(), items + astra_items()
    )
    sol = refreshed.deployments["gpt-6-2-sol"].tiers[0]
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
    table.deployments["gpt-6-2-sol"].tiers[0].output_per_million = Decimal("99")
    table_path.write_text(table.model_dump_json(indent=2))
    items = sol_items() + astra_items()

    assert main(["--table", str(table_path), "--dry-run"], items=items) == 0
    assert json.loads(table_path.read_text())["deployments"]["gpt-6-2-sol"]["tiers"][0][
        "output_per_million"
    ] == "99"

    assert main(["--table", str(table_path)], items=items) == 0
    written = PriceTable.model_validate(json.loads(table_path.read_text()))
    assert written.deployments["gpt-6-2-sol"].tiers[0].output_per_million == Decimal("10")


def test_cli_missing_model_returns_failure(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table_path.write_text(PriceTable.load_default().model_dump_json(indent=2))
    before = table_path.read_text()
    code = main(
        ["--table", str(table_path), "--model", "no-such-model"],
        items=sol_items() + astra_items(),
    )
    assert code == 1
    assert table_path.read_text() == before


def test_cli_adds_new_model_with_display_name(tmp_path: Path) -> None:
    table_path = tmp_path / "model_prices.json"
    table_path.write_text(PriceTable.load_default().model_dump_json(indent=2))
    items = sol_items() + astra_items() + [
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
