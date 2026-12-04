"""Functional model-module classification shared by catalog, overview and B6.

The 12 module ids are the ones displayed by the 2.2 model-atlas page.  CSV
source tables are classified by the frozen 920-key table imported from the
frontend (``backend/app/catalog/gcamdataZh.json``); XML/configuration components
are classified by a filename keyword table in this module.  Only files that
are actually present and found in the table are counted; nothing is guessed
from a directory name and ``gcam-usa``/``tests`` never belong to a module.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

MODULE_IDS: tuple[str, ...] = (
    "socio",
    "resources",
    "electricity",
    "industry",
    "buildings",
    "transport",
    "hydrogen_fuels",
    "aglu",
    "water",
    "emissions",
    "climate",
    "policy",
)

MODULE_LABELS: dict[str, str] = {
    "socio": "社会经济",
    "resources": "一次能源资源",
    "electricity": "电力",
    "industry": "工业",
    "buildings": "建筑",
    "transport": "交通",
    "hydrogen_fuels": "氢能与燃料转换",
    "aglu": "农业与土地利用",
    "water": "水资源",
    "emissions": "排放",
    "climate": "气候",
    "policy": "政策与市场",
}

# Source-data subtrees that are present on disk but deliberately outside the
# 12 Chinese-model modules.
EXCLUDED_SOURCE_PREFIXES: tuple[str, ...] = ("gcam-usa", "tests")

CLASSIFICATION_FILE = Path(__file__).resolve().parents[1] / "catalog" / "gcamdataZh.json"

# Ordered filename keyword rules for XML inputs and scenario components.  The
# first matching module wins; keep more specific modules before broader ones.
XML_MODULE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("policy", (
        "policy", "carbon_tax", "carbon_cap", "target_finder", "forcing_target",
        "linked_ghg", "ghg_link", "ghg_net0", "net_zero", "net0", "uct", "ffict",
        "subsid", "renewable_standard",
    )),
    ("climate", ("hector", "magicc", "climate")),
    ("socio", ("socioeconomic", "population", "gdp")),
    ("water", ("water", "desalination", "efw_", "irrigation", "basin", "seawater")),
    ("emissions", (
        "emission", "nonco2", "ghg", "ccoef", "carbon_content", "negative_emission",
        "externality", "dac",
    )),
    ("hydrogen_fuels", (
        "hydrogen", "h2_", "liquids", "refining", "en_transformation",
        "en_distribution", "heat", "gas_trade", "gas_processing",
    )),
    ("resources", (
        "resources", "resource", "en_supply", "en_prices", "regional_biomass",
        "biomass", "wind", "solar", "geo", "hydro", "cstorage", "ccs", "renewable",
    )),
    ("aglu", (
        "aglu", "land", "crop", "livestock", "animal", "residue", "bio_trade",
        "ag_trade", "ag_storage", "ag_water", "ag_for", "prune", "protected_land",
        "bio_",
    )),
    ("industry", (
        "industry", "industrial", "iron_steel", "steel", "chemical", "cement",
        "aluminum", "paper", "food_processing", "fertilizer", "fert",
        "other_industry", "off_road", "ind_urb",
    )),
    ("buildings", ("building", "bld", "hddcdd", "residential", "commercial")),
    ("transport", ("transport", "trn_", "ucd")),
    ("electricity", ("elec", "electricity", "nuclear", "coal_vintage", "power", "generation")),
)


def normalize_source_rel(path: str) -> str:
    """Normalise an extdata-relative path to the shape used by the table."""
    text = str(path or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def source_is_excluded(path: str) -> bool:
    rel = normalize_source_rel(path)
    return bool(rel) and rel.split("/", 1)[0].casefold() in EXCLUDED_SOURCE_PREFIXES


@lru_cache(maxsize=1)
def csv_classification() -> dict[str, str]:
    """Return ``{casefolded extdata-relative path: module-or-empty}``.

    The table is shipped with the backend, so it is parsed once per process.
    A missing/corrupt table degrades to no classification instead of breaking
    the catalog endpoint.
    """
    try:
        raw = json.loads(CLASSIFICATION_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        rel = normalize_source_rel(str(key))
        if not rel:
            continue
        module = ""
        if isinstance(value, dict):
            module = str(value.get("m") or "").strip()
        out[rel.casefold()] = module
    return out


def csv_classification_key_count() -> int:
    return len(csv_classification())


def source_classification(path: str) -> tuple[str, str | None]:
    """Classify one actual extdata path.

    Returns ``(status, module)`` where status is ``mapped`` (a real module),
    ``empty`` (key exists with an empty ``m``), ``excluded`` (gcam-usa/tests)
    or ``unmapped`` (not in the table at all).
    """
    rel = normalize_source_rel(path)
    if not rel:
        return "unmapped", None
    if source_is_excluded(rel):
        return "excluded", None
    module = csv_classification().get(rel.casefold())
    if module is None:
        return "unmapped", None
    if not module:
        return "empty", None
    return ("mapped", module) if module in MODULE_IDS else ("unmapped", None)


def classify_source_file(path: str) -> str | None:
    """Return a 12-module id for an extdata-relative CSV path, else ``None``."""
    status, module = source_classification(path)
    return module if status == "mapped" else None


def classify_component(path: str, name: str = "") -> str | None:
    """Return the 12-module id for an XML input or scenario component path.

    Policy-directory paths are always policy.  Otherwise the filename is
    matched against :data:`XML_MODULE_RULES`; the component's config name is a
    secondary hint when the filename is inconclusive.
    """
    text = str(path or "").replace("\\", "/")
    if "/policy/" in text.casefold():
        return "policy"
    candidates: list[str] = []
    if text:
        candidates.append(text.rsplit("/", 1)[-1])
    if name:
        candidates.append(str(name))
    for candidate in candidates:
        lowered = candidate.casefold()
        if not lowered:
            continue
        for module, keywords in XML_MODULE_RULES:
            if any(keyword in lowered for keyword in keywords):
                return module
    return None


def module_label(module_id: str | None) -> str:
    if not module_id:
        return "其他"
    return MODULE_LABELS.get(module_id, module_id)
