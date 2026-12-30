"""Registry discovery tests (#232): faked Foundry/catalog, offline.

Synthetic model identities/prices throughout: discovery must
return whatever the platform/catalog say, so the fakes use
names and rates that appear nowhere in the real registry.
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from varsity import catalog
from varsity.catalog import (
    CatalogError,
    CatalogItem,
    _FoundryEntry,
    main,
    refresh_table,
    resolve_deployments,
)
from varsity.prices import PriceTable


def item(meter: str, price: str) -> CatalogItem:
    return CatalogItem.model_validate(
        {"meterName": meter, "retailPrice": price, "unitOfMeasure": "1M"}
    )


def registry(tmp_path: Path) -> Path:
    """Minimal registry: one known role model, one known judge."""
    path = tmp_path / "model_prices.json"
    entry = {
        "format": "KnownFmt",
        "model": "known-a",
        "version": "v-known",
        "endpoint": "chat",
        "tiered": False,
        "capacity_unit": "rpm",
        "sku": "GlobalStandard",
        "tiers": [
            {
                "min_input_tokens": 0,
                "input_per_million": "1",
                "output_per_million": "2",
            }
        ],
    }
    table = {
        "deployments": {"known-a": entry, "known-judge": dict(entry)},
        "catalog_names": {},
        "aliases": {},
    }
    path.write_text(json.dumps(table, indent=2) + "\n")
    return path


def env(role: str, capacity: str = "20") -> dict[str, str]:
    return {
        "VARSITY_ROLE_MODEL": role,
        "VARSITY_ROLE_CAPACITY": capacity,
        "VARSITY_JUDGE_MODEL": "known-judge",
        "VARSITY_JUDGE_CAPACITY": "10",
    }


def foundry(
    name: str,
    *,
    fmt: str = "Acme",
    version: str = "v-acme",
    capabilities: dict[str, str] | None = None,
    skus: list[tuple[str, str]] | None = None,
) -> list[_FoundryEntry]:
    return [
        _FoundryEntry.model_validate(
            {
                "kind": "AIServices",
                "model": {
                    "format": fmt,
                    "name": name,
                    "version": version,
                    "isDefaultVersion": True,
                    "capabilities": capabilities
                    or {"chatCompletion": "true"},
                    "skus": [
                        {"name": sku, "usageName": usage}
                        for sku, usage in (
                            skus
                            or [
                                (
                                    "GlobalStandard",
                                    f"AIServices.GlobalStandard.{name}",
                                ),
                                (
                                    "DataZoneStandard",
                                    f"AIServices.DataZoneStandard.{name}",
                                ),
                            ]
                        )
                    ],
                },
            }
        )
    ]


def test_unknown_model_discovered_written_and_proceeds(tmp_path: Path) -> None:
    path = registry(tmp_path)
    # Global quota 0, DataZone covers the claim: SKU, price zone,
    # endpoint, and capacity unit all follow from discovery.
    resolved = resolve_deployments(
        path,
        env("acme-9"),
        location="testloc",
        foundry=foundry("Acme-9"),
        usage_limits={
            "AIServices.GlobalStandard.Acme-9": 0,
            "AIServices.DataZoneStandard.Acme-9": 50,
        },
        items=[
            item("Acme 9 Inp Gl 1M Tokens", "0.5"),
            item("Acme 9 Opt Gl 1M Tokens", "1.5"),
            item("Acme 9 Inp Dz 1M Tokens", "0.75"),
            item("Acme 9 cd Inp Dz 1M Tokens", "0.075"),
            item("Acme 9 Opt Dz 1M Tokens", "2.25"),
        ],
    )
    by_name = {d["name"]: d for d in resolved}
    assert by_name["acme-9"] == {
        "name": "acme-9",
        "format": "Acme",
        "model": "Acme-9",
        "version": "v-acme",
        "sku": "DataZoneStandard",
        "capacity": 20,
    }
    table = PriceTable.model_validate(json.loads(path.read_text()))
    entry = table.deployments["acme-9"]
    assert entry.endpoint == "chat"
    assert entry.capacity_unit == "rpm"
    assert entry.tiered is False
    # DataZone rates, not the cheaper Global meters.
    assert entry.tiers[0].input_per_million == Decimal("0.75")
    assert entry.tiers[0].cached_input_per_million == Decimal("0.075")
    assert entry.tiers[0].output_per_million == Decimal("2.25")
    assert table.aliases["Acme-9"] == "acme-9"
    assert table.aliases["Acme-9-v-acme"] == "acme-9"

    # The discovered entry is a normal entry: price refresh
    # updates it from its own zone's meters.
    refreshed = refresh_table(
        table,
        [
            item("known-a Inp Gl 1M Tokens", "1"),
            item("known-a Outp Gl 1M Tokens", "2"),
            item("known-judge Inp Gl 1M Tokens", "1"),
            item("known-judge Outp Gl 1M Tokens", "2"),
            item("Acme 9 Inp Gl 1M Tokens", "0.1"),
            item("Acme 9 Opt Gl 1M Tokens", "0.1"),
            item("Acme 9 Inp Dz 1M Tokens", "0.8"),
            item("Acme 9 Opt Dz 1M Tokens", "2.4"),
        ],
    )
    assert refreshed.deployments["acme-9"].tiers[0].input_per_million == Decimal(
        "0.8"
    )
    assert refreshed.deployments["acme-9"].sku == "DataZoneStandard"


def test_discovery_responses_capability_and_prefixless_catalog_name(
    tmp_path: Path,
) -> None:
    path = registry(tmp_path)
    resolved = resolve_deployments(
        path,
        env("gpt-acme-7", capacity="100"),
        location="testloc",
        foundry=foundry(
            "gpt-acme-7",
            capabilities={"responses": "true", "chatCompletion": "true"},
            skus=[("GlobalStandard", "OpenAI.GlobalStandard.gpt-acme-7")],
        ),
        usage_limits={"OpenAI.GlobalStandard.gpt-acme-7": 500},
        items=[
            # Catalog meters drop the vendor prefix.
            item("acme-7 Inp Gl 1M Tokens", "3"),
            item("acme-7 Outp Gl 1M Tokens", "9"),
        ],
    )
    assert resolved[0]["sku"] == "GlobalStandard"
    table = PriceTable.model_validate(json.loads(path.read_text()))
    entry = table.deployments["gpt-acme-7"]
    assert entry.endpoint == "responses"
    assert entry.capacity_unit == "tpm-thousands"
    assert entry.tiers[0].input_per_million == Decimal("3")
    assert table.catalog_names["gpt-acme-7"] == "acme-7"


def test_discovery_tiered_meters(tmp_path: Path) -> None:
    path = registry(tmp_path)
    resolve_deployments(
        path,
        env("acme-9"),
        location="testloc",
        foundry=foundry("Acme-9"),
        usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
        items=[
            item("Acme 9 ShortCo Inp Std Gl 1M Tokens", "1"),
            item("Acme 9 ShortCo Outp Std Gl 1M Tokens", "2"),
            item("Acme 9 LongCo Inp Std Gl 1M Tokens", "2"),
            item("Acme 9 LongCo Outp Std Gl 1M Tokens", "3"),
            item("Acme 9 ShortCo Inp Flex Gl 1M Tokens", "0.1"),
        ],
    )
    table = PriceTable.model_validate(json.loads(path.read_text()))
    entry = table.deployments["acme-9"]
    assert entry.tiered is True
    assert [t.input_per_million for t in entry.tiers] == [
        Decimal("1"),
        Decimal("2"),
    ]


def test_unknown_to_foundry_fails_and_writes_nothing(tmp_path: Path) -> None:
    path = registry(tmp_path)
    before = path.read_text()
    with pytest.raises(CatalogError, match="not known to Foundry"):
        resolve_deployments(
            path,
            env("no-such-model"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={},
            items=[],
        )
    assert path.read_text() == before


def test_missing_catalog_row_fails_and_writes_nothing(tmp_path: Path) -> None:
    path = registry(tmp_path)
    before = path.read_text()
    with pytest.raises(CatalogError, match="no catalog rate row"):
        resolve_deployments(
            path,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
            items=[item("Other 1 Inp Gl 1M Tokens", "1")],
        )
    assert path.read_text() == before


def test_unknown_sku_and_capability_fail_loud(tmp_path: Path) -> None:
    path = registry(tmp_path)
    before = path.read_text()
    with pytest.raises(CatalogError, match="no known Standard-family SKU"):
        resolve_deployments(
            path,
            env("acme-9"),
            location="testloc",
            foundry=foundry(
                "Acme-9",
                skus=[("ProvisionedManaged", "AIServices.ProvisionedManaged")],
            ),
            usage_limits={},
            items=[],
        )
    with pytest.raises(CatalogError, match="neither responses nor"):
        resolve_deployments(
            path,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9", capabilities={"embeddings": "true"}),
            usage_limits={},
            items=[],
        )
    assert path.read_text() == before


def test_known_path_unchanged_and_calls_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = registry(tmp_path)
    before = path.read_text()

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("known path must not call Azure/catalog")

    monkeypatch.setattr(catalog, "_foundry_models", boom)
    monkeypatch.setattr(catalog, "_usage_limits", boom)
    monkeypatch.setattr(catalog, "fetch_catalog", boom)
    resolved = resolve_deployments(path, env("known-a"), location="testloc")
    assert [d["name"] for d in resolved] == ["known-a", "known-judge"]
    assert all(d["sku"] == "GlobalStandard" for d in resolved)
    assert path.read_text() == before


def test_capacity_is_owner_number_no_default(tmp_path: Path) -> None:
    path = registry(tmp_path)
    bad = env("known-a")
    del bad["VARSITY_ROLE_CAPACITY"]
    with pytest.raises(CatalogError, match="VARSITY_ROLE_CAPACITY not set"):
        resolve_deployments(path, bad, location="testloc")
    with pytest.raises(CatalogError, match="must be positive"):
        resolve_deployments(path, env("known-a", capacity="0"), location="testloc")


def test_cli_resolve_deployments_known_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = registry(tmp_path)
    for key, value in env("known-a").items():
        monkeypatch.setenv(key, value)
    code = main(
        ["resolve-deployments", "--registry", str(path), "--location", "testloc"],
        items=[],
    )
    assert code == 0
    resolved = json.loads(capsys.readouterr().out)
    assert [d["name"] for d in resolved] == ["known-a", "known-judge"]
