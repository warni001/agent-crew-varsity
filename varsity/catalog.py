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
"""

import argparse
import json
import re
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
    rf"(?P<kind>cd\s+wr|(?:{_CACHED_MARKER}\s*)?inp|outp|opt)\s*"
    r"(?:(?P<service>std|flex)\s+)?"
    rf"(?P<zone>{_ZONE})?\s*(?:{_TOKEN_UNIT})?\s*tokens",
    re.IGNORECASE,
)
_EXCLUDE = re.compile(r"\b(ft|training|batch)\b", re.IGNORECASE)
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
    if kind == "inp":
        kind = "input"
    elif kind in ("outp", "opt"):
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
) -> dict[str, DeploymentPrices]:
    """Rate rows for the requested deployments from deduped meters.

    ``deployments`` maps deployment -> catalog display name to match.
    Only deployments with complete input+output rows are returned;
    the caller decides whether a missing one is fatal (refresh: yes).
    """
    by_model: dict[str, dict[str, dict[str, Decimal]]] = {}
    tiered_models = {
        normalize_name(deployments[d]) for d in deployments if d in tiered
    }
    for meter_name, price_per_1m in meters.items():
        parsed = _parse_meter(meter_name)
        if parsed is None:
            continue
        model, kind, context, service, zone = parsed
        if context or service:
            if model not in tiered_models or not context or (service, zone) != ("std", "gl"):
                continue
        entry = by_model.setdefault(model, {}).setdefault(context, {})
        if price_per_1m < entry.get(kind, Decimal("Infinity")):
            entry[kind] = price_per_1m
    rates: dict[str, DeploymentPrices] = {}
    for deployment, display in deployments.items():
        contexts = by_model.get(normalize_name(display), {})
        if deployment in tiered:
            short = _tier(contexts.get("short", {}), 0)
            long = _tier(contexts.get("long", {}), TIER_THRESHOLD_TOKENS + 1)
            if short is not None and long is not None:
                rates[deployment] = DeploymentPrices(tiers=[short, long])
        else:
            tier = _tier(contexts.get("", {}), 0)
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
    rates = rates_for_deployments(dedup_meters(items), wanted, tiered)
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
        table_path.write_text(refreshed.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return changed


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
    """CLI entry point. ``items`` injects a fake catalog in tests."""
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
