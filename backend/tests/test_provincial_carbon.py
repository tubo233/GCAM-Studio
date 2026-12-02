"""Tests for the standalone provincial carbon-policy coverage diagnostic."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from lxml import etree
import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.services import provincial_carbon as pc


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _socio_region(name: str) -> str:
    return (
        f'<region name="{name}">'
        '<demographics><populationMiniCAM year="2025"><totalPop>1</totalPop>'
        "</populationMiniCAM></demographics>"
        '<nationalAccountContainer><nationalAccount year="2025"><GDP>1</GDP>'
        "</nationalAccount></nationalAccountContainer>"
        "</region>"
    )


def write_socio(
    path: Path,
    provinces: list[str],
    *,
    china: bool = True,
    extra_regions: list[str] | None = None,
) -> Path:
    regions = [_socio_region(p) for p in provinces]
    regions.extend(_socio_region(p) for p in (extra_regions or []))
    if china:
        regions.append(_socio_region("China"))
    path.write_text("<scenario><world>" + "".join(regions) + "</world></scenario>", encoding="utf-8")
    return path


def write_policy(path: Path, regions: str) -> Path:
    path.write_text("<scenario><world>" + regions + "</world></scenario>", encoding="utf-8")
    return path


def _direct_region(region: str = "AH", start_year: int = 2025, price: str = "1") -> str:
    return (
        f'<region name="{region}">'
        '<ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        f'<linked-ghg-policy name="CO2_LongTerm_Link">'
        f'<policy-name>CO2</policy-name><market>{region}</market>'
        '<linked-policy>CO2_LTG</linked-policy>'
        f'<start-year>{start_year}</start-year>'
        f'<price-adjust fillout="1" year="{start_year}">{price}</price-adjust>'
        "</linked-ghg-policy></region>"
    )


def _china_target_link(region: str = "China") -> str:
    return (
        f'<region name="{region}">'
        '<ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<linked-ghg-policy name="CO2_LongTerm_Link">'
        f'<policy-name>CO2</policy-name><market>{region}</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>"
    )


@pytest.fixture
def china_socio(tmp_path: Path) -> Path:
    return write_socio(tmp_path / "socioeconomics_CHINA_SSP2.xml", ["AH", "BJ"])


# ---------------------------------------------------------------------------
# Applicability and province scope
# ---------------------------------------------------------------------------


def test_global_socio_is_not_treated_as_a_province_scope(tmp_path: Path):
    socio = write_socio(
        tmp_path / "socioeconomics_SSP2.xml",
        ["USA"],
        china=True,
        extra_regions=["India", "Japan"],
    )
    policy = write_policy(tmp_path / "target.xml", _china_target_link())
    result = pc.assess([socio, policy], target_year=2025)

    assert result["applicable"] is False
    assert result["reason"] == "no_china_province_scope"
    assert result["province_codes"] == []
    assert result["expected_provinces"] == []
    assert result["direct"] == result["indirect"] == result["missing"] == result["uncertain"] == []
    assert not any("USA" in p or "India" in p for p in result["province_codes"])


def test_usa_states_are_not_china_provinces(tmp_path: Path):
    socio = write_socio(tmp_path / "socioeconomics_USA.xml", ["CA", "TX"], china=False)
    result = pc.assess([socio], target_year=2025)
    assert result["applicable"] is False
    assert result["province_codes"] == []


def test_province_list_comes_from_active_china_socio_input(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _china_target_link())
    result = pc.assess([china_socio, policy], target_year=2025)

    assert result["applicable"] is True
    assert result["province_codes"] == ["AH", "BJ"]
    assert result["province_source"]["label"].endswith("socioeconomics_CHINA_SSP2.xml")
    assert result["direct"] == []
    assert result["indirect"] == []
    assert result["missing"] == ["AH", "BJ"]
    assert result["uncertain"] == []
    assert result["counts"]["expected"] == 2


def test_renamed_effective_socio_path_uses_source_label(tmp_path: Path):
    renamed = write_socio(tmp_path / "renamed-cache-file.xml", ["AH", "BJ"])
    policy = write_policy(tmp_path / "target.xml", _china_target_link())
    result = pc.assess(
        [{"path": renamed, "source": "input/gcamdata/xml/socioeconomics_CHINA_SSP3.xml"}, policy],
        target_year=2025,
    )
    # The file content has China + two-letter provinces, so it is also
    # discoverable without the label; the important point is that no install
    # path is needed and the source label is preserved.
    assert result["province_codes"] == ["AH", "BJ"]
    assert result["province_source"]["label"].endswith("socioeconomics_CHINA_SSP3.xml")


def test_no_find_path_means_not_applicable(china_socio: Path):
    result = pc.assess([china_socio], target_year=2025)
    assert result["applicable"] is False
    assert result["reason"] == "not_a_co2_ltg_find_path"
    assert result["province_codes"] == ["AH", "BJ"]


def test_target_file_can_be_supplied_separately(china_socio: Path, tmp_path: Path):
    target = tmp_path / "forcing_target.xml"
    target.write_text(
        "<policy-target-runner><tax-name>CO2_LTG</tax-name><target-value>4.5</target-value>"
        "</policy-target-runner>",
        encoding="utf-8",
    )
    result = pc.assess([china_socio], target_year=2025, target_file=target)
    assert result["applicable"] is True
    assert result["target_tax_names"] == ["CO2_LTG"]
    assert result["missing"] == ["AH", "BJ"]


def test_explicit_find_path_false_is_respected(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _china_target_link())
    result = pc.assess([china_socio, policy], target_year=2025, find_path=False)
    assert result["applicable"] is False
    assert result["reason"] == "not_a_co2_ltg_find_path"


# ---------------------------------------------------------------------------
# Direct links, years, aliases, zero prices
# ---------------------------------------------------------------------------


def test_direct_provincial_link_is_recognised(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _direct_region("AH"))
    result = pc.assess([china_socio, policy], target_year=2025)

    assert result["direct"] == ["AH"]
    assert result["indirect"] == []
    assert result["missing"] == ["BJ"]
    assert result["uncertain"] == []
    assert result["direct_links"]["AH"][0]["linked_policy"] == "CO2_LTG"


def test_start_year_is_honoured(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _direct_region("AH", start_year=2030))
    before = pc.assess([china_socio, policy], target_year=2025)
    after = pc.assess([china_socio, policy], target_year=2030)

    assert before["direct"] == []
    assert "AH" in before["missing"]
    assert "starts_2030" in before["missing_reasons"]["AH"]
    assert after["direct"] == ["AH"]
    assert after["year"] == 2030


def test_policy_name_is_used_when_present(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH">'
        '<ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<linked-ghg-policy name="a-link-label"><policy-name>CO2</policy-name>'
        '<market>AH</market><linked-policy>CO2_LTG</linked-policy>'
        '<start-year>2025</start-year></linked-ghg-policy></region>',
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == ["AH"]


def test_name_is_the_default_policy_name(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH">'
        '<ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<linked-ghg-policy name="CO2"><market>AH</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == ["AH"]


def test_link_label_without_policy_name_is_not_mistaken_for_co2(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH">'
        '<ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<linked-ghg-policy name="CO2_LongTerm_Link"><market>AH</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert "AH" in result["missing"]


def test_zero_price_factor_is_not_valid_coverage(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _direct_region("AH", price="0"))
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert result["indirect"] == []
    assert "AH" in result["missing"]
    assert "zero_price_adjust" in result["missing_reasons"]["AH"]


# ---------------------------------------------------------------------------
# Indirect chains, invalid references and ambiguous compounds
# ---------------------------------------------------------------------------


def test_shared_china_market_is_indirect_coverage(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH"><ghgpolicy name="CO2"><market>China</market></ghgpolicy></region>'
        + _china_target_link(),
    )
    result = pc.assess([china_socio, policy], target_year=2025)

    assert result["direct"] == []
    assert result["indirect"] == ["AH"]
    assert result["missing"] == ["BJ"]
    path = result["indirect_paths"]["AH"][0]
    assert path[0]["linked_policy"] == "CO2_LTG"


def test_invalid_linked_policy_is_uncertain(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH"><linked-ghg-policy name="CO2"><market>AH</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert result["indirect"] == []
    assert result["uncertain"] == ["AH"]
    assert "missing_parent" in result["uncertain_details"]["AH"]
    assert result["missing"] == ["BJ"]


def test_ambiguous_parent_is_uncertain_not_covered(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="USA"><ghgpolicy name="CO2_MID"><market>USA</market></ghgpolicy></region>'
        '<region name="EU"><ghgpolicy name="CO2_MID"><market>EU</market></ghgpolicy></region>'
        + _china_target_link()
        + '<region name="AH"><linked-ghg-policy name="CO2_LongTerm_Link">'
        '<policy-name>CO2</policy-name><market>AH</market>'
        '<linked-policy>CO2_MID</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert result["indirect"] == []
    assert "AH" in result["uncertain"]
    assert "ambiguous_parent" in result["uncertain_details"]["AH"]


def test_foreign_region_with_a_provincial_market_is_not_direct_coverage(
    china_socio: Path, tmp_path: Path
):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="China"><ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<linked-ghg-policy name="CO2_LongTerm_Link">'
        '<policy-name>CO2</policy-name><market>AH</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert result["indirect"] == []
    assert "AH" in result["uncertain"]
    assert "market_only_link" in result["uncertain_details"]["AH"]


def test_unsupported_custom_source_policy_is_uncertain(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH"><ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<linked-ghg-policy name="custom">'
        '<policy-name>CO2_Province</policy-name><market>AH</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert "AH" in result["uncertain"]
    assert "unsupported_source_policy" in result["uncertain_details"]["AH"]


def test_chain_through_intermediate_policy_is_indirect(china_socio: Path, tmp_path: Path):
    policy = write_policy(
        tmp_path / "target.xml",
        '<region name="AH">'
        '<ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>'
        '<ghgpolicy name="CO2_MID"><market>AH</market></ghgpolicy>'
        '<linked-ghg-policy name="MID_Link">'
        '<policy-name>CO2</policy-name><market>AH</market>'
        '<linked-policy>CO2_MID</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy>"
        '<linked-ghg-policy name="LTG_Link">'
        '<policy-name>CO2_MID</policy-name><market>AH</market>'
        '<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>'
        "</linked-ghg-policy></region>",
    )
    result = pc.assess([china_socio, policy], target_year=2025)
    assert result["direct"] == []
    assert result["indirect"] == ["AH"]
    assert result["indirect_paths"]["AH"][0][-1]["linked_policy"] == "CO2_LTG"


# ---------------------------------------------------------------------------
# Overrides, deletions, cache
# ---------------------------------------------------------------------------


def test_later_link_definition_overrides_and_delete_removes_it(china_socio: Path, tmp_path: Path):
    base = write_policy(tmp_path / "base.xml", _direct_region("AH"))
    delete = write_policy(
        tmp_path / "delete.xml",
        '<region name="AH"><linked-ghg-policy name="CO2_LongTerm_Link" delete="1"/>'
        "</region>",
    )
    replacement = write_policy(tmp_path / "replacement.xml", _direct_region("AH", price="2"))

    assert pc.assess([china_socio, base], target_year=2025)["direct"] == ["AH"]
    removed = pc.assess([china_socio, base, delete], target_year=2025)
    assert removed["direct"] == []
    assert removed["missing"] == ["AH", "BJ"]
    assert pc.assess([china_socio, base, delete, replacement], target_year=2025)["direct"] == ["AH"]


def test_region_delete_is_honoured(china_socio: Path, tmp_path: Path):
    base = write_policy(tmp_path / "base.xml", _direct_region("AH"))
    delete = write_policy(
        tmp_path / "delete.xml",
        '<region name="AH" delete="1"/>',
    )
    result = pc.assess([china_socio, base, delete], target_year=2025)
    assert result["direct"] == []
    assert "AH" in result["missing"]
    assert "province_region_deleted" in result["missing_reasons"]["AH"]


def test_policy_delete_makes_parent_unresolved(china_socio: Path, tmp_path: Path):
    base = write_policy(tmp_path / "base.xml", _direct_region("AH"))
    delete = write_policy(
        tmp_path / "delete.xml",
        '<region name="AH"><ghgpolicy name="CO2_LTG" delete="1"/></region>',
    )
    result = pc.assess([china_socio, base, delete], target_year=2025)
    assert result["direct"] == []
    assert result["uncertain"] == ["AH"]
    assert "missing_parent" in result["uncertain_details"]["AH"]


def test_cache_rechecks_a_modified_file(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _direct_region("AH"))
    first = pc.assess([china_socio, policy], target_year=2025)
    assert first["direct"] == ["AH"]

    policy.write_text(
        "<scenario><world><region name='AH'>"
        "<ghgpolicy name='CO2_LTG'><market>global</market></ghgpolicy>"
        "</region></world></scenario>",
        encoding="utf-8",
    )
    second = pc.assess([china_socio, policy], target_year=2025)
    assert second["direct"] == []
    assert "AH" in second["missing"]


# ---------------------------------------------------------------------------
# Robustness, serialisation, large-file prefilter
# ---------------------------------------------------------------------------


def test_report_is_json_serialisable(china_socio: Path, tmp_path: Path):
    policy = write_policy(tmp_path / "target.xml", _direct_region("AH"))
    report = pc.assess([china_socio, policy], target_year=2025)
    encoded = json.dumps(report, ensure_ascii=False)
    assert '"province_codes": ["AH", "BJ"]' in encoded
    assert report["static_analysis"] is True
    assert report["economic_validation"] is False


def test_large_irrelevant_file_is_prefiltered(
    china_socio: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    huge = tmp_path / "huge-sector-input.xml"
    huge.write_text(
        "<scenario><world>"
        + ("<sector name='not-a-policy'>CO2_LTG is only mentioned in data</sector>" * 200_000)
        + "</world></scenario>",
        encoding="utf-8",
    )
    policy = write_policy(tmp_path / "target.xml", _direct_region("AH"))

    def fail_parse(path, *args, **kwargs):
        if Path(path) == huge:
            raise AssertionError("irrelevant large file must not be XML-parsed")
        return original_parse(path, *args, **kwargs)

    original_parse = pc._parse_policy_file
    monkeypatch.setattr(pc, "_parse_policy_file", fail_parse)
    result = pc.assess([china_socio, huge, policy], target_year=2025)
    assert result["direct"] == ["AH"]


def test_empty_component_list_is_safe():
    result = pc.assess([], target_year=2025)
    assert result["applicable"] is False
    assert result["province_codes"] == []
    assert result["missing"] == []


# ---------------------------------------------------------------------------
# Pure XML generation
# ---------------------------------------------------------------------------


def _regions(root: etree._Element) -> dict[str, etree._Element]:
    return {r.get("name"): r for r in root.findall("./world/region")}


def _canonical_region(region: etree._Element) -> list[tuple]:
    """Compare XML semantics including child order, attributes and text."""
    return [
        (
            child.tag,
            child.get("name"),
            tuple(sorted(child.attrib.items())),
            (child.text or "").strip(),
            [
                (
                    grandchild.tag,
                    tuple(sorted(grandchild.attrib.items())),
                    (grandchild.text or "").strip(),
                )
                for grandchild in child
            ],
        )
        for child in region
    ]


def test_generator_matches_verified_c2_clean_region_fixture():
    fixture = (
        Path(__file__).parent / "fixtures" / "provincial_clean_region.txt"
    )
    expected = _regions(etree.parse(str(fixture)).getroot())["AH"]
    data = pc.generate_link_xml(["AH"], target_year=2025)
    generated = _regions(etree.fromstring(data))["AH"]

    # The clean product fragment has exactly the two parent markets and two
    # policy-name=CO2 links; the real C2 fixedTax=100 must not be copied in.
    assert _canonical_region(generated) == _canonical_region(expected)
    assert not generated.findall(".//fixedTax")
    assert [child.get("name") for child in generated if child.tag == "ghgpolicy"] == [
        "CO2_NearTerm",
        "CO2_LTG",
    ]
    assert [child.get("name") for child in generated if child.tag == "linked-ghg-policy"] == [
        "CO2_NearTerm_Link",
        "CO2_LongTerm_Link",
    ]


def test_generator_declarations_precede_links_and_round_trip(china_socio: Path, tmp_path: Path):
    base = write_policy(tmp_path / "target.xml", _china_target_link())
    report = pc.assess([china_socio, base], target_year=2025)
    assert report["missing"] == ["AH", "BJ"]

    data = pc.generate_link_xml(report=report, province_codes=report["missing"], target_year=2025)
    root = etree.fromstring(data)
    by_region = _regions(root)
    assert set(by_region) == {"AH", "BJ"}

    ah_children = list(by_region["AH"])
    tags = [child.tag for child in ah_children]
    first_link = tags.index("linked-ghg-policy")
    assert all(tag == "ghgpolicy" for tag in tags[:first_link])
    policies = {
        child.get("name"): (child.findtext("market") or "")
        for child in ah_children
        if child.tag == "ghgpolicy"
    }
    assert policies == {"CO2_NearTerm": "China", "CO2_LTG": "global"}
    assert "CO2" not in policies

    links = [child for child in ah_children if child.tag == "linked-ghg-policy"]
    assert [link.get("name") for link in links] == ["CO2_NearTerm_Link", "CO2_LongTerm_Link"]
    assert [link.findtext("policy-name") for link in links] == ["CO2", "CO2"]
    assert [link.findtext("market") for link in links] == ["AH", "AH"]
    assert [link.findtext("start-year") for link in links] == ["1975", "2025"]
    assert links[0].findtext("linked-policy") == "CO2_NearTerm"
    assert links[1].findtext("linked-policy") == "CO2_LTG"

    generated = tmp_path / "generated.xml"
    generated.write_bytes(data)
    after = pc.assess([china_socio, base, generated], target_year=2025)
    assert after["direct"] == ["AH", "BJ"]
    assert after["missing"] == []


def test_generator_reuses_existing_parent_policies_and_same_named_links():
    data, notes = pc.generate_link_xml(
        ["AH"],
        existing_policies={
            "AH": {
                "CO2_NearTerm": {"market": "China"},
                "CO2_LTG": {"market": "global"},
            }
        },
        existing_links={
            "AH": {
                "CO2_LongTerm_Link": {
                    "policy": "CO2",
                    "market": "AH",
                    "linked_policy": "CO2_LTG",
                }
            }
        },
        return_notes=True,
    )
    root = etree.fromstring(data)
    ah = _regions(root)["AH"]
    declarations = {
        child.get("name"): child.findtext("market")
        for child in ah
        if child.tag == "ghgpolicy"
    }
    assert declarations == {}
    links = {
        child.get("name"): child
        for child in ah
        if child.tag == "linked-ghg-policy"
    }
    assert "CO2_LongTerm_Link" not in links
    assert links["CO2_NearTerm_Link"].findtext("market") == "AH"
    assert any("沿用" in note for note in notes)
    assert any("未覆盖" in note for note in notes)


@pytest.mark.parametrize("market", ["AH", "China"])
def test_generator_skips_user_local_co2_declaration(market: str):
    data, notes = pc.generate_link_xml(
        ["AH", "BJ"],
        existing_policies={"AH": {"CO2": {"market": market}}},
        return_notes=True,
    )
    root = etree.fromstring(data)
    assert list(_regions(root)) == ["BJ"]
    assert any("AH" in note and "已有用户自建" in note and "跳过" in note for note in notes)


def test_generator_skips_user_co2_link_pointing_at_another_market():
    data, notes = pc.generate_link_xml(
        ["AH", "BJ"],
        existing_links={
            "AH": {
                "custom_co2": {
                    "policy": "CO2",
                    "market": "AH_CUSTOM",
                    "linked_policy": "CO2_NearTerm",
                }
            }
        },
        return_notes=True,
    )
    root = etree.fromstring(data)
    assert list(_regions(root)) == ["BJ"]
    assert any("AH" in note and "其他市场" in note and "跳过" in note for note in notes)


def test_generator_custom_province_scope_is_not_hardcoded(tmp_path: Path):
    data = pc.generate_link_xml(["AH", "BJ"], target_year=2025)
    root = etree.fromstring(data)
    assert list(_regions(root)) == ["AH", "BJ"]
    assert root.find("./world/region[@name='China']") is None


def test_generator_with_no_provinces_is_empty_but_valid():
    data = pc.generate_link_xml([], target_year=2025)
    root = etree.fromstring(data)
    assert root.tag == "scenario"
    assert root.findall("./world/region") == []
