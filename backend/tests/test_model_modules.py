"""B3 module classifier: 920-key table, exclusions and XML/component table."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from backend.app.services import model_modules

ROOT = Path(__file__).resolve().parents[2]

EXPECTED_DISTRIBUTION = {
    "resources": 83,
    "electricity": 80,
    "aglu": 84,
    "industry": 152,
    "buildings": 76,
    "hydrogen_fuels": 48,
    "socio": 45,
    "water": 87,
    "transport": 43,
    "emissions": 151,
    "climate": 0,
    "policy": 0,
    "": 71,
}


def test_classification_table_has_the_frozen_920_key_distribution() -> None:
    table = model_modules.csv_classification()
    assert len(table) == 920
    assert model_modules.csv_classification_key_count() == 920
    assert Counter(table.values()) == Counter(EXPECTED_DISTRIBUTION)


@pytest.mark.parametrize(
    ("path", "module"),
    [
        ("aglu/FAO/GCAMFAOSTAT_AnimalStock.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_BiTrade.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_FBSH_CB.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_FodderProdArea.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_MacroNutrientRate.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_NonFodderProdArea.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_ProdPrice.csv.gz", "aglu"),
        ("aglu/FAO/GCAMFAOSTAT_SUA.csv.gz", "aglu"),
        ("emissions/EPA/EPA_2019_MACC_raw.csv.gz", "emissions"),
        ("emissions/EPA/EPA_2019_raw.csv.gz", "emissions"),
        ("socioeconomics/SSP/SSP_database_2024.csv.gz", "socio"),
    ],
)
def test_compressed_fao_epa_ssp_sources_classify(path: str, module: str) -> None:
    assert model_modules.classify_source_file(path) == module


# ``No`` in the AnimalStock unit column is the source's count marker, not
# "none"; the displayed unit keeps it instead of inventing a hive unit.
ANIMAL_STOCK_UNIT = "头、千头或数量（No）"
OTHER_COMPRESSED_UNITS = {
    "aglu/FAO/GCAMFAOSTAT_BiTrade.csv.gz": "千吨",
    "aglu/FAO/GCAMFAOSTAT_FBSH_CB.csv.gz": "千吨",
    "aglu/FAO/GCAMFAOSTAT_FodderProdArea.csv.gz": "千吨或千公顷",
    "aglu/FAO/GCAMFAOSTAT_MacroNutrientRate.csv.gz": "cal/g 或脂肪/蛋白质百分比",
    "aglu/FAO/GCAMFAOSTAT_NonFodderProdArea.csv.gz": "千吨或千公顷",
    "aglu/FAO/GCAMFAOSTAT_ProdPrice.csv.gz": "吨或美元",
    "aglu/FAO/GCAMFAOSTAT_SUA.csv.gz": "千吨",
    "emissions/EPA/EPA_2019_MACC_raw.csv.gz": "随变量（价格与数量）",
    "emissions/EPA/EPA_2019_raw.csv.gz": "MtCO₂e",
    "socioeconomics/SSP/SSP_database_2024.csv.gz": "随变量（见 Unit 列）",
}


def _classified_json() -> dict[str, dict]:
    return json.loads(model_modules.CLASSIFICATION_FILE.read_text(encoding="utf-8"))


def test_animal_stock_unit_distinguishes_head_thousand_head_and_count() -> None:
    entry = _classified_json()["aglu/FAO/GCAMFAOSTAT_AnimalStock.csv.gz"]

    assert entry["u"] == ANIMAL_STOCK_UNIT
    assert entry["u"] != "头、千头或无"
    assert "无" not in entry["u"]
    assert entry["m"] == "aglu"


def test_the_other_ten_compressed_source_units_are_unchanged() -> None:
    table = _classified_json()

    assert set(OTHER_COMPRESSED_UNITS) == {
        key for key in table if key.endswith(".csv.gz")
    } - {"aglu/FAO/GCAMFAOSTAT_AnimalStock.csv.gz"}
    for path, unit in OTHER_COMPRESSED_UNITS.items():
        assert table[path]["u"] == unit, path


def test_classification_table_matches_the_frontend_copy_when_present() -> None:
    frontend = ROOT / "frontend" / "src" / "catalog" / "gcamdataZh.json"
    if not frontend.is_file():
        pytest.skip("frontend/src/catalog/gcamdataZh.json is not present in this worktree")

    raw = json.loads(frontend.read_text(encoding="utf-8"))
    expected = {model_modules.normalize_source_rel(key).casefold(): (value.get("m") or "")
                for key, value in raw.items()}
    actual = model_modules.csv_classification()
    assert set(actual) == set(expected)
    for key, module in expected.items():
        assert actual[key] == module, key


@pytest.mark.parametrize(
    ("path", "module"),
    [
        ("gcam-china/A10.renewable_resource_delete.csv", "resources"),
        ("gcam-china/A23.elecS_subsector_shrwt.csv", "electricity"),
        ("gcam-china/A32.IncomeElasticity_ind_China.csv", "industry"),
        ("gcam-china/A28.sector.csv", "aglu"),
    ],
)
def test_source_files_classify_by_the_single_m_field(path: str, module: str) -> None:
    assert model_modules.classify_source_file(path) == module


def test_empty_excluded_and_unknown_sources_are_not_counted() -> None:
    assert model_modules.classify_source_file("gcam-china/A999.StubTechInterpOverwrite.csv") is None
    assert model_modules.source_classification("gcam-china/A999.StubTechInterpOverwrite.csv")[0] == "empty"
    assert model_modules.classify_source_file("gcam-usa/foo.csv") is None
    assert model_modules.source_classification("gcam-usa/foo.csv")[0] == "excluded"
    assert model_modules.classify_source_file("tests/foo.csv") is None
    assert model_modules.source_classification("tests/foo.csv")[0] == "excluded"
    assert model_modules.classify_source_file("common/not_in_table.csv") is None
    assert model_modules.source_classification("common/not_in_table.csv")[0] == "unmapped"


@pytest.mark.parametrize(
    ("path", "module"),
    [
        ("../input/gcamdata/xml/hector.xml", "climate"),
        ("../input/gcamdata/xml/magicc.xml", "climate"),
        ("../input/gcamdata/xml/socioeconomics_CORE.xml", "socio"),
        ("../input/gcamdata/xml/resources.xml", "resources"),
        ("../input/gcamdata/xml/elec_segments_CHINA.xml", "electricity"),
        ("../input/gcamdata/xml/nuclear_low.xml", "electricity"),
        ("../input/gcamdata/xml/iron_steel_CHINA.xml", "industry"),
        ("../input/gcamdata/xml/building_CHINA.xml", "buildings"),
        ("../input/gcamdata/xml/transportation_CHINA.xml", "transport"),
        ("../input/gcamdata/xml/hydrogen_CHINA.xml", "hydrogen_fuels"),
        ("../input/gcamdata/xml/land_input_1.xml", "aglu"),
        ("../input/gcamdata/xml/water_demand_industry.xml", "water"),
        ("../input/gcamdata/xml/all_energy_emissions.xml", "emissions"),
        ("../input/policy/carbon_tax_10_5.xml", "policy"),
        ("../input/gcamdata/xml/policy_nuclear_chn.xml", "policy"),
        ("../input/solution/cal_broyden_config.xml", None),
        ("../input/gcamdata/xml/modeltime.xml", None),
    ],
)
def test_xml_and_component_classification(path: str, module: str | None) -> None:
    assert model_modules.classify_component(path) == module
