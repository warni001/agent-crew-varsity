"""Price refresh from the Azure Retail Prices catalog (port).

Ported from agent-crew ``crew/prices.py`` +
``scripts/refresh-model-prices.py`` (PORT unchanged; feeds the same
JSON). Typed and Decimal here, and
one deliberate hardening over the old script: a deployment in the
table (or explicitly requested) with no catalog rate row fails
loudly and nothing is written -- never silently keep a stale row.
The old script left Azure-OpenAI-service deployments (gpt-6-2-sol)
untouched because this catalog filter is service 'Foundry Models';
until that service's meter naming is verified live, a real refresh
will fail loud on Sol rather than guess. That is the safe direction.

Meter naming is irregular ("DeepSeek V3.2" vs "V3.2",
"Ch Inp" vs "Cache Inp", "FW " provider prefixes, zone markers in
inconsistent positions), so every meter parses to a collision-free
key -- (normalized model, context, service tier, zone, kind) --
and matching is normalized exact name only: lowercase, strip
every non-alphanumeric character, compare. The normalized model
retains every alphanumeric token, version/date tokens included;
provider prefixes ("FW") stay in the model, and zone/context/
service tokens move into their own key fields instead of being
dropped, so distinct meters cannot collapse into one key. Two
meters that do land on one key with different prices, or two
complete rows that disagree, fail loud naming the meters --
never lowest-wins, never a guessed price. Use catalog_names
when names differ (e.g. "6.3-astra" or "V4.1 Flash1017").
No match means no rate row; guessing could silently misprice calls.

Cached/cache-write rates are taken when the catalog exposes those
meters. When it does not, the tier's cached rate is None -- explicit,
not stale -- and the price gate then fails closed on cache tokens
instead of the old fallback to the input rate.

Operator-run, not hot path (updates the storage registry, #236;
--table-url or VARSITY_SPEND_TABLE_URL names the spend table):

    varsity-refresh-prices [--dry-run] [--model DEPLOYMENT[=DISPLAY] ...]

Registry discovery (issue #232) lives here too, reusing the same
meter parsing: deploy.sh selection resolution
(``python3 -m varsity.catalog resolve-deployments``) discovers a
selected model missing from the registry instead of failing --
identity (format/model/version/SKUs) from Foundry
(``az cognitiveservices model list``), SKU chosen by quota
(``az cognitiveservices usage list``: first known Standard-family
SKU whose limit covers the capacity claim, else the highest
limit), rates from this catalog in that SKU's price zone, entry
written to the storage registry (varsity/registry.py), selection
proceeds in the same run. On first bootstrap, when no spend table
exists yet, deploy.sh defers that write until after the bicep
deployment creates the table; the working tree is never modified
either way.
Nothing guessed: a model Foundry does not know, no known
endpoint capability/SKU, or no catalog rate row fails loud
naming the exact unmatched name, the display names tried, and
the near catalog candidates, and nothing is written. The
deployment name is the model name (case aside) and is never
renamed to a catalog display name; the derived display name
goes in catalog_names only. Catalog display names are derived
from live meter data by principled transforms of the model
identity -- full name, leading family token dropped (catalog
meters omit it: "gpt-5.4-mini" -> "5.4 mini",
"DeepSeek-V4.1-Flash-1017" -> "V4.1 Flash1017"), format tokens
dropped, version date appended in catalog formats -- each
still exact-matching a meter key above, each checked against
every other Foundry model claiming the same candidate, and
disagreeing complete rows failing loud. Endpoint comes from the
model's Foundry capabilities (responses, else chatCompletion);
capacity unit from the chosen SKU's usageName namespace
(Azure OpenAI deployments count capacity in thousands of TPM,
partner/AIServices deployments in requests per minute -- the
binding ceiling, verified live Dec 29, 2026). No model
identity, format, version, or price is hardcoded anywhere in
this path; the registry entry is whatever discovery returns.

Supported reasoning efforts are recorded per entry too (issue
#221: desired effort is config, capability is discovered, and
runtime clamps desired to supported). Foundry's model list
publishes no reasoning-effort capability (verified live
Dec 30, 2026: every capability key across the westus3 list),
so discovery derives the set from the installed pydantic-ai
OpenAI model profile -- the profile live-verified against the
OpenAI API; the Azure provider profile leaves 'minimal' on
and 'max' unset for models the API answers otherwise, so it
is not the source. A model the profile does not know (newer
than the pinned pydantic-ai, or a partner chat model) gets
the conservative derivation in _supported_efforts, logged at
discovery; an entry with no recorded capability at all
(predating this field) is backfilled by resolve_deployments
and fails loud at runtime until then.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple, cast
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from varsity.prices import (
    NIM_DEFAULT_BASE_URL,
    PROVIDERS,
    REASONING_EFFORTS,
    DeploymentPrices,
    PriceTable,
    PriceTier,
)
from varsity.registry import (
    RegistryStore,
    empty_table,
    ensure_registry,
    update_registry,
)

# The $filter value must be percent-encoded (spaces, quotes).
RETAIL_PRICES_URL = (
    "https://prices.azure.com/api/retail/prices?$filter="
    + quote("serviceName eq 'Foundry Models'", safe="")
)

#: Whole-catalog fetch bound; the catalog is ~50 pages, ~1 minute healthy.
FETCH_DEADLINE_SECONDS = 120.0
FETCH_TIMEOUT_SECONDS = 30

#: Short/long context tiers from Std Global meters, threshold 272K
#: input tokens (long tier applies above it, to the whole call).
# Tiered (short/long context) is a registry flag per deployment,
# not a hardcoded model list.
TIER_THRESHOLD_TOKENS = 272_000

# Zone spellings canonicalize to one zone field; "us dz" stays
# distinct from "dz" (different meter set, different prices --
# collapsing them would be a key collision, not a spelling variant).
_ZONE = (
    r"(?:usa?[\s-]+dz|data[\s-]?zone|dzone|dzn|dz|"
    r"glbl|global|glb|gl|regnl|rgnl|regional|rg)"
)
_ZONE_CANON = {
    "dz": "dz", "dzone": "dz", "dzn": "dz", "datazone": "dz",
    "gl": "gl", "glbl": "gl", "glb": "gl", "global": "gl",
    "regnl": "regnl", "rgnl": "regnl", "regional": "regnl",
    "rg": "regnl", "usdz": "usdz", "usadz": "usdz",
}
_CACHED_MARKER = r"(?:ch|cache|cd|cchd|cached)"
_TOKEN_UNIT = r"([0-9]+)([kmbt]?)"
_TOKEN_UNIT_RE = re.compile(_TOKEN_UNIT, re.IGNORECASE)
_SEP = r"[\s-]+"
# <model> [context] [service] [zone] <kind> [service] [zone] [L]
# [denomination] Tokens. Segments join by space or hyphen
# ("Phi-4-Input", "gpt-4o-0806-Outp-glbl", "Inp - US DZ").
# Kind spellings: Inp/Inpt/Input/In, Outp/Outpt/Opt/Output/Out,
# cached markers + input word (either order), Cd Wr/CdWr.
# Bare "cached" is deliberately not a kind: those meters are a
# different provider's row for the same model at a different
# cached price ("V4.1 Flash1017 cached Glbl" 0.006 vs the
# "cd Inp Gl" row 0.007, verified live Dec 30, 2026), so parsing
# it would collide two providers into one key. Models whose only
# cached meter is bare-"cached" get cached=None and the gate
# fails closed on cache tokens -- explicit, never guessed.
# Cache-write retention variants ("CdWr12h", "Cd Wr 12hr") do not
# parse either: retention is a distinguishing field this schema
# does not price, so they must not collapse into cache_write.
_KIND = (
    rf"(?:cd{_SEP}?wr(?![0-9])"
    rf"|(?:{_CACHED_MARKER}{_SEP}?(?:input|inpt|inp|in)"
    rf"|(?:input|inpt|inp){_SEP}?cchd)"
    r"|input|inpt|inp|in|output|outpt|outp|opt|out)"
)
_SERVICE = r"(?:std|flex|fl|pp)"
_KIND_RE = re.compile(
    r"(?P<model>.*?)"
    rf"(?:{_SEP}(?P<context>shortco|shco|longco|loco))?"
    rf"(?:{_SEP}(?P<service1>{_SERVICE}))?"
    rf"(?:{_SEP}(?P<zone1>{_ZONE}))?"
    rf"{_SEP}(?P<kind>{_KIND})"
    rf"(?:{_SEP}(?P<service2>{_SERVICE}))?"
    rf"(?:{_SEP}(?P<zone2>{_ZONE}))?"
    rf"(?:{_SEP}(?P<lcontext>l))?"
    rf"(?:{_SEP}(?:{_TOKEN_UNIT}))?"
    rf"{_SEP}tokens",
    re.IGNORECASE,
)
# Training/fine-tune/batch/developer meters are different
# products, never inference rates.
_EXCLUDE = re.compile(
    r"\b(ft|training|batch|sft|train|sample|prefill|hosting|"
    r"grader|rft|finetuned)\b",
    re.IGNORECASE,
)

#: Deployment SKU -> catalog meter zone. Rates are zone-priced
#: (data-zone meters price above global ones for the same
#: model, verified live Dec 30, 2026), so a DataZone deployment
#: priced from Gl meters would underprice every call.
#: Preference order for
#: discovery when quota covers the claim on several SKUs:
#: global first (the existing convention), then data-zone,
#: then regional. Any other SKU (ProvisionedManaged, Batch,
#: ...) is unknown here and fails loud.
SKU_ZONE = {
    "GlobalStandard": "gl",
    "DataZoneStandard": "dz",
    "Standard": "regnl",
}
SKU_PREFERENCE = tuple(SKU_ZONE)


class CatalogError(Exception):
    """Catalog fetch/refresh failed; no price row was written."""


class CatalogItem(BaseModel):
    """One Retail Prices item; extra fields ignored at the boundary."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    meter_name: str = Field(alias="meterName")
    retail_price: Decimal = Field(alias="retailPrice")
    unit_of_measure: str = Field(alias="unitOfMeasure")


def normalize_name(name: str) -> str:
    """Lowercase, strip non-alphanumerics: the meter-match comparison."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _parse_meter(
    meter_name: str,
) -> tuple[str, str, str, str, str, str] | None:
    """Meter -> (model_norm, kind, context, service, zone, display).

    The first five fields are the collision-free meter key:
    model_norm keeps every alphanumeric token (provider prefix
    and version/date tokens included), and context/service/zone
    are their own fields, so meters differing in any of them
    never collapse. ``display`` is the meter's own model segment,
    for catalog_names derivation and error messages. A trailing
    bare "L" is context "long-l": a long-context tier whose
    threshold this schema does not know, kept distinct from
    LongCo (known threshold) so it fails loud instead of being
    priced at plain rates or a guessed threshold.
    """
    if _EXCLUDE.search(meter_name):
        return None
    match = _KIND_RE.fullmatch(meter_name.strip())
    if not match:
        return None
    display = match["model"].strip(" -")
    model = normalize_name(display)
    if not model:
        return None
    kind_raw = normalize_name(match["kind"])
    if kind_raw in ("inp", "inpt", "input", "in"):
        kind = "input"
    elif kind_raw in ("outp", "outpt", "opt", "output", "out"):
        kind = "output"
    elif kind_raw == "cdwr":
        kind = "cache_write"
    else:
        kind = "cached_input"
    context = {
        "shortco": "short", "shco": "short",
        "longco": "long", "loco": "long",
    }.get((match["context"] or "").lower(), "")
    if match["lcontext"]:
        if context:
            return None  # two context markers: unknown shape
        context = "long-l"
    service = (match["service1"] or match["service2"] or "").lower()
    if match["service1"] and match["service2"]:
        return None  # two service markers: unknown shape
    if service == "fl":
        service = "flex"
    zone_raw = match["zone1"] or match["zone2"] or ""
    if match["zone1"] and match["zone2"]:
        return None  # two zone markers: unknown shape
    zone = _ZONE_CANON[normalize_name(zone_raw)] if zone_raw else ""
    return model, kind, context, service, zone, display


class _MeterRow(NamedTuple):
    """One parsed meter: key fields + price + source meter name."""

    kind: str
    context: str
    service: str
    zone: str
    price: Decimal
    meter_name: str
    display: str


def _meter_index(
    meters: Mapping[str, Decimal],
) -> dict[str, list[_MeterRow]]:
    """Parsed meters grouped by normalized model, parsed once."""
    index: dict[str, list[_MeterRow]] = {}
    for meter_name, price in meters.items():
        parsed = _parse_meter(meter_name)
        if parsed is None:
            continue
        model, kind, context, service, zone, display = parsed
        index.setdefault(model, []).append(
            _MeterRow(kind, context, service, zone, price,
                      meter_name, display)
        )
    return index


def dedup_meters(items: Iterable[CatalogItem]) -> dict[str, Decimal]:
    """Lowest USD-per-1M price per meterName across regions.

    Regional variance is a rounding artifact; the lowest regional
    value is the true price (old crew, verified against Foundry page).
    """
    lowest: dict[str, Decimal] = {}
    scale = {"": 0, "k": 3, "m": 6, "b": 9, "t": 12}
    for item in items:
        match = _TOKEN_UNIT_RE.fullmatch(item.unit_of_measure.strip())
        if not match or not item.retail_price.is_finite() or item.retail_price < 0:
            continue
        count = Decimal(match[1])
        if not count:
            continue
        rate = item.retail_price.scaleb(6 - scale[match[2].lower()]) / count
        if rate < lowest.get(item.meter_name, Decimal("Infinity")):
            lowest[item.meter_name] = rate
    return lowest


def _tier(kinds: Mapping[str, Decimal], min_input_tokens: int) -> PriceTier | None:
    """One tier from kind prices; None when input or output is missing.

    Missing cache meters stay None (gate fails closed on cache
    tokens); no silent input-rate fallback.
    """
    if "input" not in kinds or "output" not in kinds:
        return None
    return PriceTier(
        min_input_tokens=min_input_tokens,
        input_per_million=kinds["input"],
        output_per_million=kinds["output"],
        cached_input_per_million=kinds.get("cached_input"),
        cache_write_per_million=kinds.get("cache_write"),
    )


def _rate_row(
    index: Mapping[str, list[_MeterRow]],
    norm: str,
    zone: str | None,
    *,
    tiered: bool | None,
) -> tuple[DeploymentPrices, bool, str] | None:
    """Complete rate row for one normalized model, or None.

    ``tiered=None`` auto-detects: short+long context tiers when
    both complete (plain meters are the short tier when no
    ShortCo meters exist), else the plain row. ``tiered=True``
    requires the tiered shape, ``False`` the plain shape
    (refresh, where the registry flag is authoritative).

    Collision-free by construction: rows group by the full
    meter key (context, service, zone, kind) under ``norm``;
    exact-zone meters override unzoned ones per kind (zone is
    the price), flex/pp/batch meters never count, and any key
    or service group yielding two different prices for one kind
    raises CatalogError naming the meters -- never lowest-wins.
    Long-context meters with no complete tiered row, and "L"
    long-context meters whose threshold is unknown, also raise:
    pricing those calls at plain rates would silently underprice.
    Returns (row, tiered, meter display name).
    """
    rows = [
        r for r in index.get(norm, [])
        if r.service in ("", "std")
        and (zone is None or r.zone in ("", zone))
    ]
    if not rows:
        return None
    long_l = [r for r in rows if r.context == "long-l"]
    if long_l:
        raise CatalogError(
            f"catalog meters for {norm!r} include long-context "
            "'L' meters whose tier threshold is unknown ("
            + ", ".join(sorted(r.meter_name for r in long_l))
            + "); refusing to price long-context calls at plain "
            "rates or a guessed threshold (nothing written)"
        )

    def kinds(
        service: str, contexts: frozenset[str]
    ) -> tuple[dict[str, Decimal], set[str]]:
        found: dict[str, Decimal] = {}
        displays: set[str] = set()
        for kind in ("input", "output", "cached_input", "cache_write"):
            pool = [
                r for r in rows
                if r.service == service and r.context in contexts
                and r.kind == kind
            ]
            if zone is not None:
                exact = [r for r in pool if r.zone == zone]
                pool = exact or [r for r in pool if r.zone == ""]
            prices = {r.price for r in pool}
            if len(prices) > 1:
                raise CatalogError(
                    f"catalog meter collision for {norm!r} kind "
                    f"{kind} context {sorted(contexts)} service "
                    f"{service or 'unmarked'!r} zone "
                    f"{zone or 'any'!r}: "
                    + ", ".join(
                        f"{r.meter_name!r}={r.price}"
                        for r in sorted(pool, key=lambda r: r.meter_name)
                    )
                    + "; distinct meters collapse to one key with "
                    "different prices, refusing to guess "
                    "(nothing written)"
                )
            if pool:
                found[kind] = pool[0].price
                displays.update(r.display for r in pool)
        return found, displays

    complete: dict[str, tuple[DeploymentPrices, bool, str]] = {}
    long_rows = [r for r in rows if r.context == "long"]
    for service in ("std", ""):
        short_kinds, short_disp = kinds(
            service, frozenset({"short", ""})
        )
        long_kinds, long_disp = kinds(service, frozenset({"long"}))
        plain_kinds, plain_disp = kinds(service, frozenset({""}))
        shapes: list[tuple[bool, DeploymentPrices, set[str]]] = []
        short = _tier(short_kinds, 0)
        long = _tier(long_kinds, TIER_THRESHOLD_TOKENS + 1)
        if short is not None and long is not None:
            shapes.append(
                (True, DeploymentPrices(tiers=[short, long]),
                 short_disp | long_disp)
            )
        plain = _tier(plain_kinds, 0)
        if plain is not None:
            shapes.append(
                (False, DeploymentPrices(tiers=[plain]), plain_disp)
            )
        for is_tiered, row, displays in shapes:
            if tiered is not None and is_tiered != tiered:
                continue
            if tiered is None and not is_tiered and long_rows:
                continue  # tiered shape above is the safe row
            complete[row.model_dump_json()] = (
                row, is_tiered, sorted(displays)[0]
            )
    if tiered is False and long_rows and complete:
        raise CatalogError(
            f"catalog meters for {norm!r} include long-context "
            "meters ("
            + ", ".join(sorted(r.meter_name for r in long_rows))
            + ") but the registry entry is not tiered; refusing "
            "to price long-context calls at plain rates "
            "(nothing written; rediscover or correct the entry)"
        )
    if not complete:
        if tiered is not True and long_rows:
            raise CatalogError(
                f"catalog meters for {norm!r} include long-context "
                "meters ("
                + ", ".join(sorted(r.meter_name for r in long_rows))
                + ") with no complete short+long tiered row; "
                "refusing to price long-context calls at plain "
                "rates (nothing written)"
            )
        return None
    if len(complete) > 1:
        raise CatalogError(
            f"catalog rate rows for {norm!r} in zone {zone!r} "
            "disagree across service/context groups ("
            + ", ".join(sorted(d for _, _, d in complete.values()))
            + "); refusing to guess a price (nothing written)"
        )
    return next(iter(complete.values()))


def rates_for_deployments(
    meters: Mapping[str, Decimal],
    deployments: Mapping[str, str],
    tiered: frozenset[str] = frozenset(),
    zones: Mapping[str, str] | None = None,
) -> dict[str, DeploymentPrices]:
    """Rate rows for the requested deployments from deduped meters.

    ``deployments`` maps deployment -> catalog display name to match.
    ``zones`` maps deployment -> meter zone (see SKU_ZONE); zoned
    meters from another zone never price the deployment
    (exact-zone meters win over unzoned ones). ``zones=None``
    matches any zone but still collision-checks: differing
    prices across zones raise instead of lowest-wins.
    Only deployments with complete input+output rows are returned;
    the caller decides whether a missing one is fatal (refresh: yes).
    Meter collisions and unsafe long-context shapes raise
    CatalogError naming the meters (see _rate_row).
    """
    index = _meter_index(meters)
    rates: dict[str, DeploymentPrices] = {}
    for deployment, display in deployments.items():
        want_zone = zones.get(deployment) if zones is not None else None
        found = _rate_row(
            index, normalize_name(display), want_zone,
            tiered=deployment in tiered,
        )
        if found is not None:
            rates[deployment] = found[0]
    return rates


def fetch_catalog(
    url: str = RETAIL_PRICES_URL,
    *,
    deadline_seconds: float = FETCH_DEADLINE_SECONDS,
    timeout_seconds: int = FETCH_TIMEOUT_SECONDS,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> list[CatalogItem]:
    """All Retail Prices items for the service, following NextPageLink.

    Raises CatalogError on timeout or any fetch/parse failure --
    refresh must fail loud, never write from a partial catalog.
    """
    items: list[CatalogItem] = []
    next_url: str | None = url
    deadline = time.monotonic() + deadline_seconds
    while next_url:
        if time.monotonic() > deadline:
            raise CatalogError(f"catalog fetch exceeded {deadline_seconds:g}s")
        try:
            with opener(next_url, timeout=timeout_seconds) as response:
                page = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            raise CatalogError(f"catalog fetch failed: {exc}") from exc
        items.extend(CatalogItem.model_validate(raw) for raw in page.get("Items", []))
        next_url = page.get("NextPageLink")
    return items


def refresh_table(
    table: PriceTable,
    items: Iterable[CatalogItem],
    deployments: Mapping[str, str] | None = None,
) -> PriceTable:
    """New table with catalog rates for ``deployments`` (default: all in table).

    Raises CatalogError naming every requested deployment the catalog
    has no complete row for; the input table is left untouched, so a
    failed refresh never leaves stale rows looking fresh.
    """
    # NIM entries price at $0 free tier, never from the Azure
    # catalog (issue #261): a default refresh skips them, an
    # explicit request for one fails loud instead of repricing
    # it from Azure meters.
    if deployments is not None:
        nim = sorted(
            d for d in deployments
            if (entry := table.deployments.get(d)) is not None
            and entry.provider == "nvidia-nim"
        )
        if nim:
            raise CatalogError(
                "nvidia-nim deployments do not refresh from the "
                "Azure catalog: " + ", ".join(nim) + " (nothing written)"
            )
    wanted = dict(deployments) if deployments is not None else {
        d: table.catalog_names.get(d, d)
        for d, entry in table.deployments.items()
        if entry.provider == "foundry"
    }
    tiered = frozenset(d for d, e in table.deployments.items() if e.tiered)
    zones: dict[str, str] = {}
    for d in wanted:
        entry = table.deployments.get(d)
        sku = entry.sku if entry is not None else "GlobalStandard"
        if sku not in SKU_ZONE:
            raise CatalogError(
                f"{d}: unknown sku {sku!r} in registry; no catalog "
                "price zone is known for it (nothing written)"
            )
        zones[d] = SKU_ZONE[sku]
    meters = dedup_meters(items)
    rates = rates_for_deployments(meters, wanted, tiered, zones)
    # Preserve registry identity/endpoint; refresh only prices.
    for d, row in rates.items():
        old = table.deployments.get(d)
        if old is not None:
            rates[d] = old.model_copy(update={"tiers": row.tiers})
    missing = sorted(set(wanted) - set(rates))
    if missing:
        index = _meter_index(meters)
        detail = "; ".join(
            f"{d!r} (tried display {wanted[d]!r} in zone "
            f"{zones[d]!r}; near catalog candidates: "
            + (
                ", ".join(
                    _near_candidates(
                        index, [normalize_name(wanted[d])], meters
                    )
                )
                or "none in catalog"
            )
            + ")"
            for d in missing
        )
        raise CatalogError(
            "no catalog rate row for: " + detail
            + " (nothing written; check catalog_names / service filter)"
        )
    catalog_names = dict(table.catalog_names)
    for deployment, display in wanted.items():
        if display != deployment:
            catalog_names[deployment] = display
    return PriceTable(
        deployments={**table.deployments, **rates},
        catalog_names=catalog_names,
        aliases=dict(table.aliases),
    )


def refresh_registry(
    store: RegistryStore,
    items: Iterable[CatalogItem],
    deployments: Mapping[str, str] | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, DeploymentPrices]:
    """Refresh storage registry rates; return {deployment: row} changed.

    Zone-aware via refresh_table (each entry's SKU picks its meter
    zone). A catalog failure raises before any write, so storage
    keeps the previous rates rather than a partial refresh.
    """
    catalog = list(items)
    before = ensure_registry(store).table
    # Validate against the catalog before writing anything; the
    # CAS mutation re-runs the same pure refresh on the fresh
    # table if a concurrent writer lands first.
    refresh_table(before, catalog, deployments)
    if dry_run:
        refreshed = refresh_table(before, catalog, deployments)
    else:
        refreshed = update_registry(
            store,
            lambda table: refresh_table(table, catalog, deployments),
        )
    return {
        d: row
        for d, row in refreshed.deployments.items()
        if before.deployments.get(d) != row
    }


def merge_registry(store: RegistryStore, incoming: PriceTable) -> PriceTable:
    """Merge a resolved registry into storage (bootstrap deferral).

    Union of entries; an entry already in storage that differs
    from the incoming one fails loud instead of overwriting the
    authoritative registry with a bootstrap-derived copy.
    """

    def mutate(table: PriceTable) -> PriceTable:
        conflicts = sorted(
            name
            for name, entry in incoming.deployments.items()
            if name in table.deployments and table.deployments[name] != entry
        )
        if conflicts:
            raise CatalogError(
                "storage registry already has different entries for: "
                + ", ".join(conflicts)
                + " (nothing written; re-run deploy so resolution "
                "reads storage)"
            )
        return PriceTable(
            deployments={**incoming.deployments, **table.deployments},
            catalog_names={**incoming.catalog_names, **table.catalog_names},
            aliases={**incoming.aliases, **table.aliases},
        )

    return update_registry(store, mutate)


# --- Registry discovery + deploy selection resolution (#232) ---


class _FoundrySku(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str
    usage_name: str = Field(default="", alias="usageName")


class _FoundryModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    format: str
    name: str
    version: str
    is_default_version: bool = Field(default=False, alias="isDefaultVersion")
    capabilities: dict[str, str] = Field(default_factory=dict)
    skus: list[_FoundrySku] = Field(default_factory=list)


class _FoundryEntry(BaseModel):
    """One `az cognitiveservices model list` row (kind duplicates)."""

    model_config = ConfigDict(extra="ignore")

    kind: str = ""
    model: _FoundryModel


class _UsageEntry(BaseModel):
    """One `az cognitiveservices usage list` row."""

    model_config = ConfigDict(extra="ignore")

    name: dict[str, str]
    limit: float = 0


def _az_json(args: list[str]) -> Any:
    """Run a read-only az query; any failure is a CatalogError."""
    try:
        proc = subprocess.run(
            ["az", *args], capture_output=True, text=True, timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CatalogError(f"az {' '.join(args[:3])} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise CatalogError(
            f"az {' '.join(args[:3])} failed: "
            + (detail[-1] if detail else f"exit {proc.returncode}")
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CatalogError(f"az {' '.join(args[:3])} returned non-JSON") from exc


def _foundry_models(location: str) -> list[_FoundryEntry]:
    raw = _az_json(
        ["cognitiveservices", "model", "list", "--location", location,
         "-o", "json"]
    )
    return [_FoundryEntry.model_validate(row) for row in raw]


def _usage_limits(location: str) -> dict[str, float]:
    raw = _az_json(
        ["cognitiveservices", "usage", "list", "--location", location,
         "-o", "json"]
    )
    return {
        entry.name.get("value", ""): entry.limit
        for entry in (_UsageEntry.model_validate(row) for row in raw)
    }


def _name_tokens(name: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", name.lower())


def _catalog_candidates(model: _FoundryModel) -> list[str]:
    """Catalog display names to try for a Foundry model, in order.

    Principled transforms of the model identity only -- no
    hardcoded model names, no trailing-token dropping (that
    could land on a different model: "Phi-4-multimodal-instruct"
    must not price as "Phi-4"):

    - full model name;
    - leading family token dropped (catalog meters omit it:
      "gpt-5.4-mini" -> "5.4-mini", "DeepSeek-V4.1-Flash-1017"
      -> "V4.1-Flash-1017", "Kimi-K2.7-Code" -> "K2.7-Code");
    - format tokens dropped when they prefix the name
      ("Mistral-Large-3" format "Mistral AI" -> "Large-3");
    - each of those with the version date appended in catalog
      formats (2024-11-20 -> "1120", "11202024", "20241120";
      "gpt-4o" -> "gpt-4o-1120", "gpt-chat-latest" ->
      "chat-latest-10072026").

    Every candidate must still exact-match a normalized meter
    key and yield a complete rate row; disagreeing rows and
    candidates another Foundry model also claims fail loud.
    Candidates widen matching, they never guess a price.
    """
    tokens = _name_tokens(model.name)
    bases: list[list[str]] = [tokens]
    if len(tokens) > 1:
        bases.append(tokens[1:])
    format_tokens = _name_tokens(model.format)
    for drop in (format_tokens, format_tokens[:1]):
        if drop and tokens[: len(drop)] == drop and len(tokens) > len(drop):
            bases.append(tokens[len(drop):])
    suffixes: list[list[str]] = [[]]
    date = re.fullmatch(
        r"(\d{4})-?(\d{2})-?(\d{2})", model.version
    )
    if date:
        year, month, day = date.groups()
        suffixes += [[month + day], [month + day + year],
                     [year + month + day]]
    candidates: list[str] = []
    seen: set[str] = set()
    for suffix in suffixes:
        for base in bases:
            candidate = "-".join(base + suffix)
            key = normalize_name(candidate)
            if candidate and key not in seen:
                seen.add(key)
                candidates.append(candidate)
    return candidates


def _candidate_claimants(
    foundry: list[_FoundryEntry], candidate_norm: str, selected: str
) -> list[str]:
    """Other Foundry models whose transforms claim this candidate.

    Namespace collision check: a candidate norm that another
    distinct model name could also derive is ambiguous by
    construction, however complete its rate row looks.
    """
    claimants: set[str] = set()
    seen: set[tuple[str, str, str]] = set()
    for row in foundry:
        model = row.model
        identity = (model.format, model.name, model.version)
        if identity in seen or model.name.casefold() == selected.casefold():
            continue
        seen.add(identity)
        if candidate_norm in {
            normalize_name(c) for c in _catalog_candidates(model)
        }:
            claimants.add(
                f"{model.format}/{model.name}@{model.version}"
            )
    return sorted(claimants)


def _near_candidates(
    index: Mapping[str, list[_MeterRow]],
    candidate_norms: list[str],
    meters: Mapping[str, Decimal] | None = None,
) -> list[str]:
    """Near catalog model names for a fail-loud error, capped.

    Prefix-related meter models (one norm a prefix of the other)
    or sharing a >=4-char prefix, deterministic order, with the
    zones/kinds present so the operator can see why each is not
    a complete row in the deployment's zone.
    """
    scored: list[tuple[int, str]] = []
    for norm in index:
        best = 0
        for candidate in candidate_norms:
            common = 0
            for a, b in zip(norm, candidate):
                if a != b:
                    break
                common += 1
            if norm.startswith(candidate) or candidate.startswith(norm):
                common = max(common, min(len(norm), len(candidate)))
            best = max(best, common)
        if best >= 4:
            scored.append((-best, norm))
    near: list[str] = []
    for _, norm in sorted(scored)[:12]:
        rows = index[norm]
        display = sorted({r.display for r in rows})[0]
        zones = ",".join(sorted({r.zone or "unzoned" for r in rows}))
        kinds = ",".join(sorted({r.kind for r in rows}))
        near.append(f"{display!r} (zones {zones}; kinds {kinds})")
    if meters is not None and len(near) < 12:
        # Unparsed meters (FT-only, bare-cached, modality) still
        # tell the operator what the catalog actually has.
        raw: list[tuple[int, str]] = []
        for meter_name in meters:
            if _parse_meter(meter_name) is not None:
                continue
            norm = normalize_name(meter_name)
            best = 0
            for candidate in candidate_norms:
                common = 0
                for a, b in zip(norm, candidate):
                    if a != b:
                        break
                    common += 1
                if norm.startswith(candidate) or candidate.startswith(
                    norm
                ):
                    common = max(
                        common, min(len(norm), len(candidate))
                    )
                best = max(best, common)
            if best >= 6:
                raw.append((-best, meter_name))
        for _, meter_name in sorted(raw)[: 12 - len(near)]:
            near.append(f"{meter_name!r} (unparsed meter)")
    return near


def _supported_efforts(model: _FoundryModel, endpoint: str) -> list[str]:
    """Reasoning efforts the deployment accepts, derived, not guessed
    per model name.

    Foundry publishes no effort capability (module docstring),
    so the source is the installed pydantic-ai OpenAI profile
    for the model name: a pinned effort set wins; otherwise a
    reasoning model's set is its none/minimal/max flags around
    the low..xhigh core every unpinned reasoning family in the
    profile accepts (xhigh is the profile's generic ceiling --
    unified 'max' falls back to it without the max flag).

    A model the profile does not know -- newer than the pinned
    pydantic-ai, or a partner model -- derives conservatively
    and logs it: chat-endpoint deployments take the full range
    (the Foundry chat gateway passes reasoning_effort through;
    partner chat models ran at 'max' with no effort rejection,
    Dec 29, 2026), responses deployments low..xhigh (every
    Responses reasoning family accepts low/medium/high; 'none'
    and 'minimal' are the values always-on families reject, so
    a desired effort below 'low' fails loud at runtime instead
    of sending a rejected request, and 'max' clamps to xhigh).
    A pinned empty set means the model has no effort knob at
    all: discovery fails loud, because role wiring always
    sends an effort.
    shortcut: profile-derived capability, not Foundry-published;
    upgrade to the Foundry capability field if one appears, or
    re-derive on pydantic-ai bumps (backfill only fills missing
    entries, it does not refresh recorded ones).
    """
    from pydantic_ai.providers.openai import OpenAIProvider

    profile = OpenAIProvider.model_profile(model.name.lower()) or {}
    pinned = cast(
        "frozenset[str] | None",
        profile.get("openai_reasoning_efforts"),
    )
    if pinned is not None:
        if not pinned:
            raise CatalogError(
                f"{model.name!r} accepts no reasoning_effort value "
                "(pinned empty effort set in the pydantic-ai "
                "profile); role wiring always sends one, refusing "
                "to record a capability that cannot be used"
            )
        return [e for e in REASONING_EFFORTS if e in pinned]
    if profile.get("openai_supports_reasoning"):
        efforts = ["low", "medium", "high", "xhigh"]
        if profile.get("openai_supports_reasoning_effort_none"):
            efforts.insert(0, "none")
        if profile.get("openai_supports_minimal_reasoning_effort"):
            efforts.insert(1 if efforts[0] == "none" else 0, "minimal")
        if profile.get("openai_responses_supports_max_reasoning_effort"):
            efforts.append("max")
        return efforts
    derived = (
        list(REASONING_EFFORTS)
        if endpoint == "chat"
        else ["low", "medium", "high", "xhigh"]
    )
    print(
        f"warning: {model.name!r} (format {model.format!r}) is not "
        "in the pydantic-ai reasoning profile and Foundry "
        "publishes no effort capability; recording derived "
        f"supported efforts {derived} for the {endpoint} endpoint",
        file=sys.stderr,
    )
    return derived


def discover_entry(
    selected: str,
    capacity: int,
    *,
    location: str,
    foundry: list[_FoundryEntry],
    usage_limits: Mapping[str, float],
    meters: Mapping[str, Decimal],
) -> tuple[DeploymentPrices, str | None, dict[str, str]]:
    """Registry entry for a selected model Foundry/catalog know.

    Deployment name = model name invariant: ``selected`` must
    match a Foundry model name (case aside), the registry key
    stays ``selected`` unchanged, and the catalog display name
    is stored separately in catalog_names -- matching layer
    only, nothing renamed. Returns (entry, catalog display
    name if it does not normalize to the selected name,
    aliases). Raises CatalogError naming the exact unmatched
    name and near candidates; the caller writes nothing.
    """
    matches: dict[tuple[str, str, str], _FoundryModel] = {}
    for row in foundry:
        model = row.model
        if model.name.casefold() == selected.casefold():
            # Same model repeats per account kind; identity dedupes.
            matches[(model.format, model.name, model.version)] = model
    if not matches:
        raise CatalogError(
            f"{selected!r} is not known to Foundry in {location} "
            "(no model with that name); refusing to invent a "
            "registry entry"
        )
    models = list(matches.values())
    if len(models) > 1:
        defaults = [m for m in models if m.is_default_version]
        if len(defaults) == 1:
            models = defaults
        else:
            versions = ", ".join(sorted(m.version for m in models))
            raise CatalogError(
                f"{selected!r} matches multiple Foundry models "
                f"({versions}) with no single default version; "
                "refusing to guess"
            )
    model = models[0]

    capabilities = model.capabilities
    if capabilities.get("responses") == "true":
        endpoint = "responses"
    elif capabilities.get("chatCompletion") == "true":
        endpoint = "chat"
    else:
        raise CatalogError(
            f"{selected!r} (format {model.format!r}) advertises "
            "neither responses nor chatCompletion capability in "
            "Foundry; no endpoint wiring is known for it"
        )

    # Duplicate SKU rows differ only by a "-finetune" usageName
    # (verified live Dec 30, 2026); the inference usageName is
    # the quota/capacity identity, finetune quota is not.
    offered: dict[str, _FoundrySku] = {}
    for sku in model.skus:
        prior = offered.get(sku.name)
        if prior is None:
            offered[sku.name] = sku
        elif prior.usage_name.lower().endswith("-finetune") and not (
            sku.usage_name.lower().endswith("-finetune")
        ):
            offered[sku.name] = sku
        elif (
            sku.usage_name != prior.usage_name
            and not sku.usage_name.lower().endswith("-finetune")
            and not prior.usage_name.lower().endswith("-finetune")
        ):
            raise CatalogError(
                f"{selected!r} SKU {sku.name} has multiple "
                f"usageNames ({prior.usage_name!r}, "
                f"{sku.usage_name!r}); refusing to guess quota "
                "identity"
            )
    known = [name for name in SKU_PREFERENCE if name in offered]
    if not known:
        raise CatalogError(
            f"{selected!r} offers no known Standard-family SKU "
            f"(offered: {', '.join(sorted(offered)) or 'none'}); "
            "unknown SKU semantics fail loud"
        )
    limits = {
        name: usage_limits.get(offered[name].usage_name, 0.0) for name in known
    }
    satisfying = [name for name in known if limits[name] >= capacity]
    if satisfying:
        sku_name = satisfying[0]
    else:
        # No SKU covers the claim (quota may be 0 everywhere, the
        # known-model path deploys warn-only in that state too):
        # take the highest limit, preference order breaking ties,
        # and say so -- the deployment itself will fail loud on
        # quota if the claim truly cannot be met.
        sku_name = max(
            known, key=lambda n: (limits[n], -SKU_PREFERENCE.index(n))
        )
        print(
            f"warning: no SKU quota covers capacity {capacity} for "
            f"{selected!r} (limits: "
            + ", ".join(f"{n}={limits[n]:g}" for n in known)
            + f"); selecting {sku_name}",
            file=sys.stderr,
        )
    usage_name = offered[sku_name].usage_name
    namespace = usage_name.split(".", 1)[0]
    if not namespace:
        raise CatalogError(
            f"{selected!r} SKU {sku_name} has no usageName; "
            "capacity unit cannot be derived"
        )
    capacity_unit = (
        "tpm-thousands" if namespace == "OpenAI" else "rpm"
    )

    zone = SKU_ZONE[sku_name]
    index = _meter_index(meters)
    candidates = _catalog_candidates(model)
    found: dict[tuple[bool, str], tuple[str, str, DeploymentPrices]] = {}
    for candidate in candidates:
        result = _rate_row(
            index, normalize_name(candidate), zone, tiered=None
        )
        if result is None:
            continue
        price_row, tiered, display = result
        claimants = _candidate_claimants(
            foundry, normalize_name(candidate), selected
        )
        if claimants:
            raise CatalogError(
                f"catalog candidate {candidate!r} for "
                f"{selected!r} is also claimed by other Foundry "
                "models (" + ", ".join(claimants) + "); "
                "ambiguous by construction, refusing to guess "
                "a price (nothing written)"
            )
        key = (tiered, price_row.model_dump_json())
        found.setdefault(key, (candidate, display, price_row))
    if not found:
        near = _near_candidates(
            index, [normalize_name(c) for c in candidates], meters
        )
        raise CatalogError(
            f"no catalog rate row for {selected!r} "
            f"(format {model.format!r}, model {model.name!r}, "
            f"version {model.version!r}) in zone {zone!r} "
            f"(SKU {sku_name}); tried display names: "
            + ", ".join(candidates)
            + "; near catalog candidates: "
            + (", ".join(near) if near else "none in catalog")
            + " (nothing written)"
        )
    if len(found) > 1:
        raise CatalogError(
            f"catalog rate rows for {selected!r} disagree across "
            "display names ("
            + ", ".join(
                sorted(f"{c} -> {d!r}" for c, d, _ in found.values())
            )
            + "); refusing to guess a price (nothing written)"
        )
    (tiered, _), (_candidate, display, price_row) = next(
        iter(found.items())
    )

    entry = DeploymentPrices(
        format=model.format,
        model=model.name,
        version=model.version,
        endpoint=endpoint,
        tiered=tiered,
        capacity_unit=capacity_unit,
        sku=sku_name,
        supported_efforts=_supported_efforts(model, endpoint),
        tiers=price_row.tiers,
    )
    aliases: dict[str, str] = {}
    for alias in (model.name, f"{model.name}-{model.version}"):
        if alias != selected:
            aliases[alias] = selected
    # Store the derived display name only when refresh matching
    # needs it (it does not normalize to the deployment name).
    derived = (
        display
        if normalize_name(display) != normalize_name(selected)
        else None
    )
    return entry, derived, aliases


def fetch_nim_model_ids(
    base_url: str,
    api_key: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> set[str]:
    """Model IDs NIM serves this key: GET {base}/models, data[].id only.

    Presence in that list is the whole discovery gate (issue
    #261): capability flags are asymmetric across models and
    are never read. The key rides the Authorization header,
    never argv, logs, or error text.
    """
    request = urllib.request.Request(
        base_url.rstrip("/") + "/models",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    try:
        with opener(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        # Status/reason only: an error body could echo request
        # material, and the key must never reach a log.
        detail = getattr(exc, "code", None) or type(exc).__name__
        raise CatalogError(
            f"NIM model discovery failed ({detail}); refusing to "
            "guess the catalog (nothing written)"
        ) from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise CatalogError(
            "NIM /models returned no data list; refusing to guess "
            "the catalog (nothing written)"
        )
    return {
        row["id"]
        for row in data
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }


def _nim_entry(name: str) -> DeploymentPrices:
    """Registry entry for a NIM model discovery confirmed present.

    $0/$0/$0 is the free-tier price, recorded explicitly
    (cached/cache-write included, so cache tokens price $0
    instead of failing as unpriceable). NIM publishes no
    capability API, so supported_efforts records the vendor's
    published reasoning_effort contract for the model: Qwen's
    DashScope reference for qwen4-35b-a3b (read Dec 31, 2026)
    takes the full ladder -- none/minimal/low/medium/high/
    xhigh/max, mapping onto low/high/xhigh tiers plus off --
    sent as the top-level reasoning_effort field. Whether the
    hosted endpoint honors it is what live runs now measure
    (owner's call, Dec 31, 2026; the #261 omission it replaces
    never tested it). A future non-Qwen NIM model needs its
    own documented set here before it is selected.
    """
    return DeploymentPrices(
        format="NVIDIA NIM",
        model=name,
        version="",
        provider="nvidia-nim",
        endpoint="chat",
        tiered=False,
        capacity_unit="rpm",
        sku="free-tier",
        supported_efforts=list(REASONING_EFFORTS),
        tiers=[
            PriceTier(
                min_input_tokens=0,
                input_per_million=Decimal(0),
                output_per_million=Decimal(0),
                cached_input_per_million=Decimal(0),
                cache_write_per_million=Decimal(0),
            )
        ],
    )


def resolve_deployments(
    store: RegistryStore | None,
    env: Mapping[str, str],
    *,
    location: str,
    foundry: list[_FoundryEntry] | None = None,
    usage_limits: Mapping[str, float] | None = None,
    items: list[CatalogItem] | None = None,
    nim_model_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], PriceTable]:
    """Selected model deployments for deploy.sh, discovering unknowns.

    Selections/providers/capacities come from env (per-role
    overrides fall back to the role model/provider/capacity).
    The registry is read from
    storage; known Foundry entries with a recorded effort
    capability resolve with no Foundry/catalog call. Unknown
    Foundry selections (and known entries predating effort
    discovery, backfilled capability-only) are discovered
    (Foundry + quota + catalog) and written to the storage
    registry before returning, so selection proceeds in the
    same deploy run; any discovery failure raises CatalogError
    and writes nothing.

    NIM selections (issue #261) need no capacity claim and no
    Foundry deployment: every deploy queries NIM /models
    (catalog rotates; a selected ID that disappeared fails
    loud, known entry or not) and unknown NIM models get a $0
    chat registry entry. The key comes from
    VARSITY_NVIDIA_NIM_API_KEY in env (deploy.sh reads the Key
    Vault secret nvidia-nim-api-key into it for this step
    only); ``nim_model_ids`` injects the discovered set in
    tests. A selection whose provider disagrees with the
    stored registry entry fails loud: no silent provider switch.

    ``store=None`` is first bootstrap, when no spend table exists
    yet: resolution runs against an empty registry, discovery
    happens in memory, and the caller writes the returned table
    to storage after the deployment creates the table
    (merge_registry). The working tree is never modified.
    Diagnostics go to stderr; returns (bicep deployments array
    -- Foundry selections only, final registry table).
    """
    role_model = env.get("VARSITY_ROLE_MODEL", "")
    if not role_model:
        raise CatalogError(
            "VARSITY_ROLE_MODEL must be set "
            "(deploy.sh supplies the default)"
        )

    def provider(var: str, fallback_var: str | None = None) -> str:
        source = var
        raw = env.get(var)
        if raw is None and fallback_var is not None:
            source = fallback_var
            raw = env.get(fallback_var)
        selected = (raw or "foundry").strip().lower()
        if selected not in PROVIDERS:
            raise CatalogError(
                f"{source} must be one of {list(PROVIDERS)}, got {selected!r}"
            )
        return selected

    selections: dict[str, tuple[str, str]] = {}
    for role in ("PLANNER", "BUILDER", "REVIEWER", "AUDITOR"):
        selections[role.lower()] = (
            env.get(f"VARSITY_{role}_MODEL") or role_model,
            provider(f"VARSITY_{role}_PROVIDER", "VARSITY_ROLE_PROVIDER"),
        )
    # One registry key per model name: the same name selected
    # under two providers cannot both be the priced identity.
    by_name: dict[str, str] = {}
    for name, selected_provider in selections.values():
        prior = by_name.setdefault(name, selected_provider)
        if prior != selected_provider:
            raise CatalogError(
                f"model {name!r} is selected under both {prior!r} "
                f"and {selected_provider!r}; one registry entry "
                "cannot price both (nothing written)"
            )

    capacities: dict[str, int] = {}
    for role, (name, selected_provider) in selections.items():
        if selected_provider != "foundry":
            continue  # NIM: no Azure capacity claim to make
        # Issue #282: one capacity claim per model -- the
        # per-role VARSITY_<ROLE>_CAPACITY overrides duplicated
        # VARSITY_ROLE_CAPACITY (deployments are per model, and
        # roles sharing a model already took the max).
        raw = env.get("VARSITY_ROLE_CAPACITY")
        var = "VARSITY_ROLE_CAPACITY"
        if not raw:
            raise CatalogError(
                f"{var} not set; capacity is an owner number, no default"
            )
        try:
            capacity = int(raw)
        except ValueError:
            raise CatalogError(f"{var}={raw!r} is not an integer") from None
        if capacity <= 0:
            raise CatalogError(f"{var}={capacity} must be positive")
        capacities[name] = max(capacities.get(name, 0), capacity)

    table = ensure_registry(store).table if store is not None else empty_table()
    for name, selected_provider in by_name.items():
        stored = table.deployments.get(name)
        if stored is not None and stored.provider != selected_provider:
            raise CatalogError(
                f"model {name!r} is registered to provider "
                f"{stored.provider!r} but config selects "
                f"{selected_provider!r}; refusing a silent provider "
                "switch (nothing written)"
            )

    discovered: dict[str, DeploymentPrices] = {}
    discovered_names: dict[str, str] = {}
    discovered_aliases: dict[str, str] = {}

    nim_names = [n for n, prov in by_name.items() if prov == "nvidia-nim"]
    if nim_names:
        if nim_model_ids is None:
            api_key = env.get("VARSITY_NVIDIA_NIM_API_KEY", "").strip()
            if not api_key:
                raise CatalogError(
                    "VARSITY_NVIDIA_NIM_API_KEY not set; NIM discovery "
                    "needs the Key Vault secret nvidia-nim-api-key "
                    "(deploy.sh reads it for this step; nothing written)"
                )
            nim_model_ids = fetch_nim_model_ids(
                env.get("VARSITY_NIM_BASE_URL") or NIM_DEFAULT_BASE_URL,
                api_key,
            )
        absent = [n for n in nim_names if n not in nim_model_ids]
        if absent:
            raise CatalogError(
                "selected NIM model(s) not in the NIM /models list: "
                + ", ".join(sorted(absent))
                + "; the catalog rotates and discovery failing loud "
                "is the intended behavior (nothing written)"
            )
        for name in nim_names:
            stored = table.deployments.get(name)
            if stored is None or not stored.supported_efforts:
                # Absent, or the pre-sending []/None record:
                # (re)derive so the effort capability backfills
                # on the next deploy, like Foundry's below.
                entry = _nim_entry(name)
                discovered[name] = entry
                print(
                    f"discovered {name!r}: provider=nvidia-nim "
                    "endpoint=chat rates=$0 "
                    f"supported_efforts={entry.supported_efforts}",
                    file=sys.stderr,
                )

    # Unknown Foundry selections, plus known entries predating
    # effort discovery (supported_efforts None): both go through
    # discovery, the latter only to backfill the capability --
    # identity, SKU, and rates already in storage stay
    # authoritative, and runtime fails loud until backfilled.
    unknown = [
        name
        for name in capacities
        if name not in table.deployments
        or table.deployments[name].supported_efforts is None
    ]
    if unknown:
        # Fetch each source once, only because discovery needs it.
        foundry_rows = foundry if foundry is not None else _foundry_models(location)
        limits = (
            usage_limits if usage_limits is not None else _usage_limits(location)
        )
        meters = dedup_meters(items if items is not None else fetch_catalog())
        for name in unknown:
            entry, display, new_aliases = discover_entry(
                name,
                capacities[name],
                location=location,
                foundry=foundry_rows,
                usage_limits=limits,
                meters=meters,
            )
            discovered[name] = entry
            if display is not None:
                discovered_names[name] = display
            discovered_aliases.update(new_aliases)
            print(
                f"discovered {name!r}: format={entry.format} "
                f"model={entry.model} version={entry.version} "
                f"sku={entry.sku} endpoint={entry.endpoint} "
                f"capacity_unit={entry.capacity_unit} "
                f"tiered={entry.tiered} "
                f"supported_efforts={entry.supported_efforts}",
                file=sys.stderr,
            )

    if discovered:
        def merge(current: PriceTable) -> PriceTable:
            # Add only what storage still lacks: an entry a
            # concurrent writer landed (or refreshed) wins over
            # this run's discovery-time copy. A stored entry
            # missing only its effort capability (None, or the
            # legacy NIM omission record []) keeps its
            # identity/SKU/rates and takes the discovered
            # supported_efforts -- backfill, not rediscovery. A
            # stored entry under a different provider is a
            # conflict, never an overwrite.
            deployments = {**discovered, **current.deployments}
            for name, entry in discovered.items():
                stored = current.deployments.get(name)
                if stored is not None and stored.provider != entry.provider:
                    raise CatalogError(
                        f"model {name!r} is registered to provider "
                        f"{stored.provider!r}, discovered as "
                        f"{entry.provider!r} (nothing written)"
                    )
                if stored is not None and not stored.supported_efforts:
                    deployments[name] = stored.model_copy(
                        update={
                            "supported_efforts": entry.supported_efforts
                        }
                    )
            return PriceTable(
                deployments=deployments,
                catalog_names={**discovered_names, **current.catalog_names},
                aliases={**discovered_aliases, **current.aliases},
            )

        # Write only after every unknown discovered cleanly.
        if store is not None:
            table = update_registry(store, merge)
            print(
                "registry updated in storage; runtime reads the "
                "discovered entry from there",
                file=sys.stderr,
            )
        else:
            table = merge(table)
            print(
                "no spend table yet (first bootstrap); registry "
                "write deferred until after the deployment "
                "creates it",
                file=sys.stderr,
            )

    resolved: list[dict[str, Any]] = []
    for role, (name, selected_provider) in selections.items():
        entry = table.deployments[name]
        if selected_provider == "nvidia-nim":
            print(
                f"{role}: {name} provider nvidia-nim "
                "(no Foundry deployment)",
                file=sys.stderr,
            )
        else:
            print(
                f"{role}: {name} capacity {capacities[name]} "
                f"{entry.capacity_unit} sku {entry.sku}",
                file=sys.stderr,
            )
    for name, capacity in capacities.items():
        entry = table.deployments[name]
        resolved.append(
            {
                "name": name,
                "format": entry.format,
                "model": entry.model,
                "version": entry.version,
                "sku": entry.sku,
                "capacity": capacity,
            }
        )
    return resolved, table


def _parse_model_spec(spec: str) -> tuple[str, str | None]:
    """'deployment' -> (deployment, None); 'dep=Display Name' -> both."""
    deployment, sep, display = spec.partition("=")
    if not deployment.strip():
        raise CatalogError(f"--model names a deployment, got {spec!r}")
    if not sep:
        return deployment.strip(), None
    display = display.strip()
    if len(display) >= 2 and display[0] == display[-1] and display[0] in ("'", '"'):
        display = display[1:-1]
    return deployment.strip(), display


def main(
    argv: list[str] | None = None,
    *,
    items: list[CatalogItem] | None = None,
    store: RegistryStore | None = None,
) -> int:
    """CLI entry point. ``items``/``store`` inject fakes in tests.

    ``resolve-deployments`` is deploy.sh selection resolution
    (discovery included, writing the storage registry);
    ``write-registry`` merges a resolved registry file into
    storage (first-bootstrap deferral); anything else is the
    price refresh, updating storage. No path writes the repo
    repo file.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv and argv[0] in (
        "resolve-deployments",
        "write-registry",
    ) else None
    if command is not None:
        argv = argv[1:]

    parser = argparse.ArgumentParser(
        description=(
            "Model registry in storage (#236): resolve selected "
            "deployments, write a resolved registry, or refresh "
            "prices from the Azure Retail Prices catalog."
        )
    )
    parser.add_argument(
        "--table-url",
        default=os.environ.get("VARSITY_SPEND_TABLE_URL", ""),
        help="spend table URL (default: VARSITY_SPEND_TABLE_URL); "
        "omit on first bootstrap to defer the registry write",
    )
    if command == "resolve-deployments":
        parser.add_argument("--location", required=True)
        parser.add_argument(
            "--registry-out",
            default="",
            help="also write the resolved registry JSON here "
            "(deploy.sh temp file for the bootstrap deferral)",
        )
    elif command == "write-registry":
        parser.add_argument("--registry-file", required=True)
    else:
        parser.add_argument(
            "--dry-run", action="store_true",
            help="print changes, write nothing",
        )
        parser.add_argument(
            "--model",
            action="append",
            default=[],
            metavar="DEPLOYMENT[=DISPLAY_NAME]",
            help="add/refresh one deployment (repeatable)",
        )
    args = parser.parse_args(argv)

    azure_store = None
    if store is None and args.table_url:
        from varsity.registry import AzureTableRegistryStore

        azure_store = AzureTableRegistryStore.from_table_url(args.table_url)
        store = azure_store
    try:
        if command == "resolve-deployments":
            resolved, table = resolve_deployments(
                store,
                os.environ,
                location=args.location,
                items=items,
            )
            if args.registry_out:
                Path(args.registry_out).write_text(
                    table.model_dump_json(indent=2, exclude_none=True) + "\n",
                    encoding="utf-8",
                )
            print(json.dumps(resolved))
            return 0
        if store is None:
            print(
                "error: --table-url or VARSITY_SPEND_TABLE_URL "
                "required (the registry lives in storage)",
                file=sys.stderr,
            )
            return 1
        if command == "write-registry":
            incoming = PriceTable.model_validate(
                json.loads(
                    Path(args.registry_file).read_text(encoding="utf-8")
                )
            )
            merged = merge_registry(store, incoming)
            print(
                f"registry in storage: {len(merged.deployments)} "
                "deployment(s)",
                file=sys.stderr,
            )
            return 0
        table = ensure_registry(store).table
        deployments = {
            d: table.catalog_names.get(d, d)
            for d, entry in table.deployments.items()
            if entry.provider == "foundry"
        }
        for spec in args.model:
            deployment, display = _parse_model_spec(spec)
            deployments[deployment] = (
                display or table.catalog_names.get(deployment, deployment)
            )
        catalog = items if items is not None else fetch_catalog()
        changed = refresh_registry(
            store, catalog, deployments, dry_run=args.dry_run
        )
    except CatalogError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if azure_store is not None:
            azure_store.close()
    for deployment, row in sorted(changed.items()):
        print(f"{deployment}: {row.model_dump_json()}")
        for tier in row.tiers:
            if tier.cached_input_per_million is None or tier.cache_write_per_million is None:
                print(
                    f"  warning: {deployment} tier>={tier.min_input_tokens} has no "
                    "catalog cache rate; gate will fail closed on cache tokens"
                )
    verb = "would change (dry run)" if args.dry_run else "changed in storage registry"
    print(f"{len(changed)} deployment(s) {verb}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
