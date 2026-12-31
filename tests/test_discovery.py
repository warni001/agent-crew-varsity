"""Registry discovery tests (#232/#236): faked Foundry/catalog, offline.

Discovery writes the storage registry, never a file.

Synthetic model identities/prices throughout: discovery must
return whatever the platform/catalog say, so the fakes use
names and rates that appear nowhere in the real registry.
"""

import json
from decimal import Decimal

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
from varsity.registry import InMemoryRegistryStore


def item(meter: str, price: str) -> CatalogItem:
    return CatalogItem.model_validate(
        {"meterName": meter, "retailPrice": price, "unitOfMeasure": "1M"}
    )


def registry() -> InMemoryRegistryStore:
    """Minimal storage registry: one known role model, one known second model."""
    entry = {
        "format": "KnownFmt",
        "model": "known-a",
        "version": "v-known",
        "endpoint": "chat",
        "tiered": False,
        "capacity_unit": "rpm",
        "sku": "GlobalStandard",
        "supported_efforts": [
            "none", "minimal", "low", "medium", "high", "xhigh", "max",
        ],
        "tiers": [
            {
                "min_input_tokens": 0,
                "input_per_million": "1",
                "output_per_million": "2",
            }
        ],
    }
    store = InMemoryRegistryStore()
    store.create(
        PriceTable.model_validate(
            {
                "deployments": {
                    "known-a": entry,
                    "known-judge": dict(entry),
                },
                "catalog_names": {},
                "aliases": {},
            }
        )
    )
    return store


def stored(store: InMemoryRegistryStore) -> PriceTable:
    snapshot = store.read()
    assert snapshot is not None
    return snapshot.table


def env(role: str, capacity: str = "20") -> dict[str, str]:
    return {
        "VARSITY_ROLE_MODEL": role,
        "VARSITY_ROLE_CAPACITY": capacity,
        "VARSITY_AUDITOR_MODEL": "known-judge",
        "VARSITY_AUDITOR_CAPACITY": "10",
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


def test_unknown_model_discovered_written_and_proceeds() -> None:
    store = registry()
    # Global quota 0, DataZone covers the claim: SKU, price zone,
    # endpoint, and capacity unit all follow from discovery.
    resolved, _table = resolve_deployments(
        store,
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
    table = stored(store)
    entry = table.deployments["acme-9"]
    assert entry.endpoint == "chat"
    assert entry.capacity_unit == "rpm"
    assert entry.tiered is False
    # DataZone rates, not the cheaper Global meters.
    assert entry.tiers[0].input_per_million == Decimal("0.75")
    assert entry.tiers[0].cached_input_per_million == Decimal("0.075")
    assert entry.tiers[0].output_per_million == Decimal("2.25")
    # Exact normalized match: no catalog_names entry needed.
    assert "acme-9" not in table.catalog_names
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


def test_discovery_responses_capability_and_prefixless_catalog_name() -> None:
    store = registry()
    resolved, _table = resolve_deployments(
        store,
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
    table = stored(store)
    entry = table.deployments["gpt-acme-7"]
    assert entry.endpoint == "responses"
    assert entry.capacity_unit == "tpm-thousands"
    assert entry.tiers[0].input_per_million == Decimal("3")
    assert table.catalog_names["gpt-acme-7"] == "acme-7"


def test_discovery_tiered_meters() -> None:
    store = registry()
    resolve_deployments(
        store,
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
    table = stored(store)
    entry = table.deployments["acme-9"]
    assert entry.tiered is True
    assert [t.input_per_million for t in entry.tiers] == [
        Decimal("1"),
        Decimal("2"),
    ]


def test_unknown_to_foundry_fails_and_writes_nothing() -> None:
    store = registry()
    before = stored(store)
    with pytest.raises(CatalogError, match="not known to Foundry"):
        resolve_deployments(
            store,
            env("no-such-model"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={},
            items=[],
        )
    assert stored(store) == before


def test_missing_catalog_row_fails_and_writes_nothing() -> None:
    store = registry()
    before = stored(store)
    with pytest.raises(CatalogError, match="no catalog rate row"):
        resolve_deployments(
            store,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
            items=[item("Other 1 Inp Gl 1M Tokens", "1")],
        )
    assert stored(store) == before


def test_unknown_sku_and_capability_fail_loud() -> None:
    store = registry()
    before = stored(store)
    with pytest.raises(CatalogError, match="no known Standard-family SKU"):
        resolve_deployments(
            store,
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
            store,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9", capabilities={"embeddings": "true"}),
            usage_limits={},
            items=[],
        )
    assert stored(store) == before


def test_known_path_unchanged_and_calls_nothing(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    store = registry()
    before = stored(store)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("known path must not call Azure/catalog")

    monkeypatch.setattr(catalog, "_foundry_models", boom)
    monkeypatch.setattr(catalog, "_usage_limits", boom)
    monkeypatch.setattr(catalog, "fetch_catalog", boom)
    resolved, _table = resolve_deployments(store, env("known-a"), location="testloc")
    assert [d["name"] for d in resolved] == ["known-a", "known-judge"]
    assert all(d["sku"] == "GlobalStandard" for d in resolved)
    assert stored(store) == before


def test_capacity_is_owner_number_no_default() -> None:
    store = registry()
    bad = env("known-a")
    del bad["VARSITY_ROLE_CAPACITY"]
    with pytest.raises(CatalogError, match="VARSITY_ROLE_CAPACITY not set"):
        resolve_deployments(store, bad, location="testloc")
    with pytest.raises(CatalogError, match="must be positive"):
        resolve_deployments(store, env("known-a", capacity="0"), location="testloc")


def test_cli_resolve_deployments_known_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = registry()
    for key, value in env("known-a").items():
        monkeypatch.setenv(key, value)
    code = main(
        ["resolve-deployments", "--location", "testloc"],
        items=[],
        store=store,
    )
    assert code == 0
    resolved = json.loads(capsys.readouterr().out)
    assert [d["name"] for d in resolved] == ["known-a", "known-judge"]


def test_discovery_derives_catalog_display_from_meters() -> None:
    # Flash-shaped mismatch: catalog meters omit the family
    # token and join the version token ("V2.5 Flash1017" for
    # deployment acme-v2.5-flash-1017). Deployment name stays
    # the model name; only catalog_names records the display.
    store = registry()
    resolved, _table = resolve_deployments(
        store,
        env("acme-v2.5-flash-1017"),
        location="testloc",
        foundry=foundry("Acme-V2.5-Flash-1017"),
        usage_limits={"AIServices.GlobalStandard.Acme-V2.5-Flash-1017": 50},
        items=[
            item("V2.5 Flash1017 Inp Gl 1M Tokens", "0.3"),
            item("V2.5 Flash1017 cd Inp Gl 1M Tokens", "0.007"),
            item("V2.5 Flash1017 Opt Gl 1M Tokens", "1.2"),
            # Decoys: other provider/zone and no-version rows
            # must not collapse into the derived row.
            item("FW DS V2.5 Flash Inp - US DZ 1M Tokens", "0.45"),
            item("FW DS V2.5 Flash Opt - US DZ 1M Tokens", "1.8"),
            item("V2.5 Flash Input Glbl 1M Tokens", "0.3"),
            item("V2.5 Flash Output Glbl 1M Tokens", "1.2"),
            item("V2.5 Flash1017 cached Glbl 1M Tokens", "0.006"),
        ],
    )
    assert resolved[0]["name"] == "acme-v2.5-flash-1017"
    table = stored(store)
    entry = table.deployments["acme-v2.5-flash-1017"]
    assert entry.model == "Acme-V2.5-Flash-1017"
    assert entry.tiers[0].input_per_million == Decimal("0.3")
    assert entry.tiers[0].cached_input_per_million == Decimal("0.007")
    assert entry.tiers[0].output_per_million == Decimal("1.2")
    assert table.catalog_names["acme-v2.5-flash-1017"] == "V2.5 Flash1017"
    # Refresh matches through the stored derived display name.
    refreshed = refresh_table(
        table,
        [
            item("known-a Inp Gl 1M Tokens", "1"),
            item("known-a Outp Gl 1M Tokens", "2"),
            item("known-judge Inp Gl 1M Tokens", "1"),
            item("known-judge Outp Gl 1M Tokens", "2"),
            item("V2.5 Flash1017 Inp Gl 1M Tokens", "0.31"),
            item("V2.5 Flash1017 Opt Gl 1M Tokens", "1.24"),
        ],
    )
    row = refreshed.deployments["acme-v2.5-flash-1017"]
    assert row.tiers[0].input_per_million == Decimal("0.31")


def test_discovery_version_date_appended_candidate() -> None:
    store = registry()
    resolve_deployments(
        store,
        env("acme-4o"),
        location="testloc",
        foundry=foundry("acme-4o", version="2024-11-20"),
        usage_limits={"AIServices.GlobalStandard.acme-4o": 50},
        items=[
            item("acme 4o 1120 Inp Glbl 1M Tokens", "2.5"),
            item("acme 4o 1120 Opt Glbl 1M Tokens", "10"),
        ],
    )
    table = stored(store)
    assert table.deployments["acme-4o"].version == "2024-11-20"
    assert table.catalog_names["acme-4o"] == "acme 4o 1120"


def test_discovery_disagreeing_rows_fail_loud() -> None:
    store = registry()
    before = stored(store)
    with pytest.raises(CatalogError, match="disagree across"):
        resolve_deployments(
            store,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
            items=[
                item("Acme 9 Inp Gl 1M Tokens", "1"),
                item("Acme 9 Opt Gl 1M Tokens", "2"),
                item("9 Inp Gl 1M Tokens", "3"),
                item("9 Opt Gl 1M Tokens", "4"),
            ],
        )
    assert stored(store) == before


def test_discovery_candidate_claimed_by_other_model_fails() -> None:
    store = registry()
    before = stored(store)
    rows = foundry("Acme-9") + foundry("9", fmt="Other")
    with pytest.raises(CatalogError, match="also claimed by other"):
        resolve_deployments(
            store,
            env("acme-9"),
            location="testloc",
            foundry=rows,
            usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
            items=[
                item("9 Inp Gl 1M Tokens", "1"),
                item("9 Opt Gl 1M Tokens", "2"),
            ],
        )
    assert stored(store) == before


def test_discovery_meter_collision_fails_loud() -> None:
    # Gl and Glbl are one zone: two prices on one key is a
    # schema collision, never lowest-wins.
    store = registry()
    before = stored(store)
    with pytest.raises(CatalogError, match="meter collision"):
        resolve_deployments(
            store,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
            items=[
                item("Acme 9 Inp Gl 1M Tokens", "1"),
                item("Acme 9 Inp Glbl 1M Tokens", "2"),
                item("Acme 9 Opt Gl 1M Tokens", "2"),
            ],
        )
    assert stored(store) == before


def test_discovery_long_l_meters_fail_loud() -> None:
    store = registry()
    before = stored(store)
    with pytest.raises(CatalogError, match="threshold is unknown"):
        resolve_deployments(
            store,
            env("acme-9"),
            location="testloc",
            foundry=foundry("Acme-9"),
            usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
            items=[
                item("9 Inp Glbl 1M Tokens", "1"),
                item("9 Opt Glbl 1M Tokens", "2"),
                item("9 Inp Glbl L 1M Tokens", "2"),
                item("9 Opt Glbl L 1M Tokens", "4"),
            ],
        )
    assert stored(store) == before


def test_discovery_plain_plus_longco_is_tiered() -> None:
    store = registry()
    resolve_deployments(
        store,
        env("acme-9"),
        location="testloc",
        foundry=foundry("Acme-9"),
        usage_limits={"AIServices.GlobalStandard.Acme-9": 50},
        items=[
            item("Acme 9 Inp Gl 1M Tokens", "1"),
            item("Acme 9 Opt Gl 1M Tokens", "2"),
            item("Acme 9 LongCo Inp Gl 1M Tokens", "2"),
            item("Acme 9 LongCo Opt Gl 1M Tokens", "3"),
            item("Acme 9 Inp PP Gl 1M Tokens", "9"),
            item("Acme 9 Opt Fl Gl 1M Tokens", "9"),
        ],
    )
    entry = stored(store).deployments["acme-9"]
    assert entry.tiered is True
    assert [t.input_per_million for t in entry.tiers] == [
        Decimal("1"), Decimal("2"),
    ]


def test_missing_row_names_near_candidates() -> None:
    store = registry()
    before = stored(store)
    with pytest.raises(
        CatalogError, match=r"near catalog candidates: 'Acme 3 70B'"
    ):
        resolve_deployments(
            store,
            env("acme-3-70b-instruct"),
            location="testloc",
            foundry=foundry("Acme-3-70B-Instruct"),
            usage_limits={
                "AIServices.GlobalStandard.Acme-3-70B-Instruct": 50
            },
            items=[
                item("Acme 3 70B Inp Gl 1M Tokens", "1"),
                item("Acme 3 70B Opt Gl 1M Tokens", "2"),
            ],
        )
    assert stored(store) == before
