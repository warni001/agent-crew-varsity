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

Meter naming is irregular ("DeepSeek V3.2" vs "DeepSeek-V4-Pro",
"Ch Inp" vs "Cache Inp", "FW " vendor prefixes, zone markers in
inconsistent positions), so matching is by normalized exact name
only: lowercase, strip every non-alphanumeric character, compare.
Use catalog_names when names differ (e.g. "6.3-astra" or "6-luna").
No match means no rate row; guessing could silently misprice calls.

Cached/cache-write rates are taken when the catalog exposes those
meters. When it does not, the tier's cached rate is None -- explicit,
not stale -- and the price gate then fails closed on cache tokens
instead of the old fallback to the input rate.

Operator-run, not hot path:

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
written to the registry file, selection proceeds in the same run.
Nothing guessed: a model Foundry does not know, no known
endpoint capability/SKU, or no catalog rate row fails loud
naming what is
missing, and nothing is written. Endpoint comes from the
model's Foundry capabilities (responses, else chatCompletion);
capacity unit from the chosen SKU's usageName namespace
(Azure OpenAI deployments count capacity in thousands of TPM,
partner/AIServices deployments in requests per minute -- the
binding ceiling, verified live Dec 29, 2026). No model
identity, format, version, or price is hardcoded anywhere in
this path; the registry entry is whatever discovery returns.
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
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from varsity.prices import DeploymentPrices, PriceTable, PriceTier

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

_ZONE = r"(?:dz|gl|dzone|glbl|regnl)"
_CACHED_MARKER = r"(?:ch|cache|cd|cchd|cached)"
_TOKEN_UNIT = r"([0-9]+)([kmbt]?)"
_TOKEN_UNIT_RE = re.compile(_TOKEN_UNIT, re.IGNORECASE)
# <model> [context] <kind> [service tier] [zone] [denomination] Tokens.
_KIND_RE = re.compile(
    r"(?P<model>.*?)\s+"
    r"(?:(?P<context>shortco|shco|longco|loco)\s+)?"
    rf"(?P<kind>cd\s+wr|(?:{_CACHED_MARKER}\s*)?inpt?|outpt?|opt)\s*"
    r"(?:(?P<service>std|flex)\s+)?"
    rf"(?P<zone>{_ZONE})?\s*(?:{_TOKEN_UNIT})?\s*tokens",
    re.IGNORECASE,
)
_EXCLUDE = re.compile(r"\b(ft|training|batch)\b", re.IGNORECASE)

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
_LEADING_VENDOR = re.compile(r"^fw\s+", re.IGNORECASE)
_TRAILING_ZONE = re.compile(rf"\s+{_ZONE}$", re.IGNORECASE)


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


def _parse_meter(meter_name: str) -> tuple[str, str, str, str, str] | None:
    if _EXCLUDE.search(meter_name):
        return None
    match = _KIND_RE.fullmatch(meter_name.lower())
    if not match:
        return None
    model = _LEADING_VENDOR.sub("", match["model"].strip())
    model = normalize_name(_TRAILING_ZONE.sub("", model))
    if not model:
        return None
    kind = match["kind"]
    if kind in ("inp", "inpt"):
        kind = "input"
    elif kind in ("outp", "outpt", "opt"):
        kind = "output"
    elif kind.startswith("cd") and kind.endswith("wr"):
        kind = "cache_write"
    else:
        kind = "cached_input"
    context = {"shortco": "short", "shco": "short", "longco": "long", "loco": "long"}
    zone = {"glbl": "gl", "dzone": "dz"}.get(match["zone"] or "", match["zone"] or "")
    return model, kind, context.get(match["context"], ""), match["service"] or "", zone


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


def rates_for_deployments(
    meters: Mapping[str, Decimal],
    deployments: Mapping[str, str],
    tiered: frozenset[str] = frozenset(),
    zones: Mapping[str, str] | None = None,
) -> dict[str, DeploymentPrices]:
    """Rate rows for the requested deployments from deduped meters.

    ``deployments`` maps deployment -> catalog display name to match.
    ``zones`` maps deployment -> meter zone (see SKU_ZONE); zoned
    meters from another zone never price the deployment (exact-zone
    meters win over unzoned ones), while ``zones=None`` keeps the
    legacy lowest-across-zones behaviour for direct callers.
    Only deployments with complete input+output rows are returned;
    the caller decides whether a missing one is fatal (refresh: yes).
    Flex/batch/training meters never count; short/long context
    tiers come from Std meters only.
    """
    # model -> context -> zone -> kind -> lowest price
    by_model: dict[str, dict[str, dict[str, dict[str, Decimal]]]] = {}
    tiered_models = {
        normalize_name(deployments[d]) for d in deployments if d in tiered
    }
    for meter_name, price_per_1m in meters.items():
        parsed = _parse_meter(meter_name)
        if parsed is None:
            continue
        model, kind, context, service, zone = parsed
        if service not in ("", "std"):
            continue  # flex etc. is a different service tier/price
        if context and (model not in tiered_models or service != "std"):
            continue
        entry = by_model.setdefault(model, {}).setdefault(context, {})
        kinds = entry.setdefault(zone, {})
        if price_per_1m < kinds.get(kind, Decimal("Infinity")):
            kinds[kind] = price_per_1m

    def kinds_for(
        contexts: Mapping[str, Mapping[str, Mapping[str, Decimal]]],
        context: str,
        zone: str | None,
    ) -> dict[str, Decimal]:
        zoned = contexts.get(context, {})
        if zone is None:
            merged: dict[str, Decimal] = {}
            for kinds in zoned.values():
                for kind, price in kinds.items():
                    if price < merged.get(kind, Decimal("Infinity")):
                        merged[kind] = price
            return merged
        # Unzoned meters are the fallback; exact-zone meters
        # override them even when pricier (zone is the price).
        return {**zoned.get("", {}), **zoned.get(zone, {})}

    rates: dict[str, DeploymentPrices] = {}
    for deployment, display in deployments.items():
        contexts = by_model.get(normalize_name(display), {})
        want_zone = zones.get(deployment) if zones is not None else None
        if deployment in tiered:
            short = _tier(kinds_for(contexts, "short", want_zone), 0)
            long = _tier(
                kinds_for(contexts, "long", want_zone), TIER_THRESHOLD_TOKENS + 1
            )
            if short is not None and long is not None:
                rates[deployment] = DeploymentPrices(tiers=[short, long])
        else:
            tier = _tier(kinds_for(contexts, "", want_zone), 0)
            if tier is not None:
                rates[deployment] = DeploymentPrices(tiers=[tier])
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
    wanted = dict(deployments) if deployments is not None else {
        d: table.catalog_names.get(d, d) for d in table.deployments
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
    rates = rates_for_deployments(dedup_meters(items), wanted, tiered, zones)
    # Preserve registry identity/endpoint; refresh only prices.
    for d, row in rates.items():
        old = table.deployments.get(d)
        if old is not None:
            rates[d] = old.model_copy(update={"tiers": row.tiers})
    missing = sorted(set(wanted) - set(rates))
    if missing:
        raise CatalogError(
            "no catalog rate row for: " + ", ".join(missing)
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


def refresh_file(
    table_path: Path,
    items: Iterable[CatalogItem],
    deployments: Mapping[str, str] | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, DeploymentPrices]:
    """Refresh the table file; return {deployment: row} that changed."""
    table = PriceTable.model_validate(json.loads(table_path.read_text(encoding="utf-8")))
    refreshed = refresh_table(table, items, deployments)
    changed = {
        d: row
        for d, row in refreshed.deployments.items()
        if table.deployments.get(d) != row
    }
    if not dry_run:
        table_path.write_text(
            refreshed.model_dump_json(indent=2, exclude_none=True) + "\n",
            encoding="utf-8",
        )
    return changed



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


def _catalog_candidates(selected: str, model_name: str) -> list[str]:
    """Display names to try against catalog meters, in order.

    The selected name and the Foundry model name, each also with
    a leading vendor prefix dropped: catalog meters for some
    models omit it (the registry's catalog_names entries exist
    for exactly this). Every candidate must still exact-match
    normalized meter names and yield a complete rate row, and
    disagreeing complete rows fail loud -- candidates widen
    matching, they never guess a price.
    """
    candidates: list[str] = []
    seen: set[str] = set()
    for base in (selected, model_name):
        for candidate in (base, re.sub(r"^gpt[- ]", "", base, flags=re.I)):
            key = normalize_name(candidate)
            if candidate and key not in seen:
                seen.add(key)
                candidates.append(candidate)
    return candidates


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

    Returns (entry, catalog display name if it differs from the
    selected name, aliases). Raises CatalogError naming what is
    missing; the caller writes nothing on failure.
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

    offered = {sku.name: sku for sku in model.skus}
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
    found: dict[tuple[bool, str], tuple[str, DeploymentPrices]] = {}
    for display in _catalog_candidates(selected, model.name):
        # Tiered (short/long context) is the more specific row
        # when both shapes exist for the same display name.
        for tiered in (True, False):
            rates = rates_for_deployments(
                meters,
                {selected: display},
                frozenset({selected}) if tiered else frozenset(),
                {selected: zone},
            )
            price_row = rates.get(selected)
            if price_row is not None:
                key = (tiered, price_row.model_dump_json())
                found.setdefault(key, (display, price_row))
                break
    if not found:
        raise CatalogError(
            f"no catalog rate row for {selected!r} in zone "
            f"{zone!r} (SKU {sku_name}); tried display names: "
            + ", ".join(_catalog_candidates(selected, model.name))
            + " (nothing written)"
        )
    if len(found) > 1:
        raise CatalogError(
            f"catalog rate rows for {selected!r} disagree across "
            "display names ("
            + ", ".join(sorted(d for d, _ in found.values()))
            + "); refusing to guess a price"
        )
    (tiered, _), (display, price_row) = next(iter(found.items()))

    entry = DeploymentPrices(
        format=model.format,
        model=model.name,
        version=model.version,
        endpoint=endpoint,
        tiered=tiered,
        capacity_unit=capacity_unit,
        sku=sku_name,
        tiers=price_row.tiers,
    )
    aliases: dict[str, str] = {}
    for alias in (model.name, f"{model.name}-{model.version}"):
        if alias != selected:
            aliases[alias] = selected
    return entry, (display if display != selected else None), aliases


def resolve_deployments(
    registry_path: Path,
    env: Mapping[str, str],
    *,
    location: str,
    foundry: list[_FoundryEntry] | None = None,
    usage_limits: Mapping[str, float] | None = None,
    items: list[CatalogItem] | None = None,
) -> list[dict[str, Any]]:
    """Selected model deployments for deploy.sh, discovering unknowns.

    Selections/capacities come from env (per-role overrides fall
    back to the role model/capacity; the judge is independent).
    Known registry entries resolve with no Azure/catalog call at
    all. Unknown selections are discovered (Foundry + quota +
    catalog) and written to the registry file before returning,
    so selection proceeds in the same deploy run; any discovery
    failure raises CatalogError and writes nothing. Diagnostics
    go to stderr; the return value is the bicep deployments array.
    """
    role_model = env.get("VARSITY_ROLE_MODEL", "")
    judge_model = env.get("VARSITY_JUDGE_MODEL", "")
    if not role_model or not judge_model:
        raise CatalogError(
            "VARSITY_ROLE_MODEL and VARSITY_JUDGE_MODEL must be set "
            "(deploy.sh supplies the defaults)"
        )
    selections: dict[str, str] = {}
    for role in ("PLANNER", "BUILDER", "REVIEWER", "AUDITOR"):
        selections[role.lower()] = env.get(f"VARSITY_{role}_MODEL") or role_model
    selections["judge"] = judge_model

    capacities: dict[str, int] = {}
    for role, name in selections.items():
        if role == "judge":
            var, raw = "VARSITY_JUDGE_CAPACITY", env.get("VARSITY_JUDGE_CAPACITY")
        else:
            raw = env.get(f"VARSITY_{role.upper()}_CAPACITY") or env.get(
                "VARSITY_ROLE_CAPACITY"
            )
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

    table = PriceTable.model_validate(
        json.loads(registry_path.read_text(encoding="utf-8"))
    )
    unknown = [name for name in capacities if name not in table.deployments]
    if unknown:
        # Fetch each source once, only because discovery needs it.
        foundry_rows = foundry if foundry is not None else _foundry_models(location)
        limits = (
            usage_limits if usage_limits is not None else _usage_limits(location)
        )
        meters = dedup_meters(items if items is not None else fetch_catalog())
        deployments = dict(table.deployments)
        catalog_names = dict(table.catalog_names)
        aliases = dict(table.aliases)
        for name in unknown:
            entry, display, new_aliases = discover_entry(
                name,
                capacities[name],
                location=location,
                foundry=foundry_rows,
                usage_limits=limits,
                meters=meters,
            )
            deployments[name] = entry
            if display is not None:
                catalog_names[name] = display
            aliases.update(new_aliases)
            print(
                f"discovered {name!r}: format={entry.format} "
                f"model={entry.model} version={entry.version} "
                f"sku={entry.sku} endpoint={entry.endpoint} "
                f"capacity_unit={entry.capacity_unit} "
                f"tiered={entry.tiered}",
                file=sys.stderr,
            )
        # Write only after every unknown discovered cleanly.
        refreshed = PriceTable(
            deployments=deployments,
            catalog_names=catalog_names,
            aliases=aliases,
        )
        registry_path.write_text(
            refreshed.model_dump_json(indent=2, exclude_none=True) + "\n",
            encoding="utf-8",
        )
        table = refreshed
        print(
            f"registry updated: {registry_path} -- commit it so the "
            "runtime image carries the discovered entry (the "
            "deployment proceeds in this run; pricing/endpoint "
            "lookup in the running apps reads the registry from "
            "the image)",
            file=sys.stderr,
        )

    resolved: list[dict[str, Any]] = []
    for role, name in selections.items():
        entry = table.deployments[name]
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
    return resolved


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


def main(argv: list[str] | None = None, *, items: list[CatalogItem] | None = None) -> int:
    """CLI entry point. ``items`` injects a fake catalog in tests.

    ``resolve-deployments`` is deploy.sh selection resolution
    (discovery included); anything else is the price refresh.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "resolve-deployments":
        resolve_parser = argparse.ArgumentParser(
            description="Resolve selected model deployments, discovering unknown models into the registry."
        )
        resolve_parser.add_argument("--registry", required=True)
        resolve_parser.add_argument("--location", required=True)
        resolve_args = resolve_parser.parse_args(argv[1:])
        try:
            resolved = resolve_deployments(
                Path(resolve_args.registry),
                os.environ,
                location=resolve_args.location,
                items=items,
            )
        except CatalogError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(resolved))
        return 0
    parser = argparse.ArgumentParser(description="Refresh model_prices.json from the Azure Retail Prices catalog.")
    parser.add_argument(
        "--table",
        default=str(Path(__file__).with_name("model_prices.json")),
        help="path to model_prices.json (default: bundled varsity table)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print changes, write nothing")
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="DEPLOYMENT[=DISPLAY_NAME]",
        help="add/refresh one deployment (repeatable)",
    )
    args = parser.parse_args(argv)
    table_path = Path(args.table)
    table = PriceTable.model_validate(json.loads(table_path.read_text(encoding="utf-8")))
    deployments = {d: table.catalog_names.get(d, d) for d in table.deployments}
    try:
        for spec in args.model:
            deployment, display = _parse_model_spec(spec)
            deployments[deployment] = display or table.catalog_names.get(deployment, deployment)
        catalog = items if items is not None else fetch_catalog()
        changed = refresh_file(table_path, catalog, deployments, dry_run=args.dry_run)
    except CatalogError as exc:
        print(f"price refresh failed: {exc}", file=sys.stderr)
        return 1
    for deployment, row in sorted(changed.items()):
        print(f"{deployment}: {row.model_dump_json()}")
        for tier in row.tiers:
            if tier.cached_input_per_million is None or tier.cache_write_per_million is None:
                print(
                    f"  warning: {deployment} tier>={tier.min_input_tokens} has no "
                    "catalog cache rate; gate will fail closed on cache tokens"
                )
    verb = "would change (dry run)" if args.dry_run else f"changed in {table_path}"
    print(f"{len(changed)} deployment(s) {verb}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
