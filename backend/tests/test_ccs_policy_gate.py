"""Unit tests for the B11 scenario-level carbon-policy gate."""
from __future__ import annotations

import codecs
import os
import time

from backend.app.services import ccs_policy_gate


def _write(path, xml: str, *, encoding: str = "utf-8", bom: bytes = b""):
    path.write_bytes(bom + xml.encode(encoding))
    return path


def _cap(body_extra: str = "") -> str:
    return (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint>"
        f"{body_extra}</ghgpolicy></region></world></scenario>"
    )


def _only(path) -> dict:
    ccs_policy_gate.clear_cache()
    return ccs_policy_gate.assess([("carbon", path)], find_path=False)


def test_no_enabled_component_is_absent():
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([], find_path=False)["status"] == "absent"


def test_find_path_enabled_counts_without_scanning(tmp_path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("find-path must not scan components")

    monkeypatch.setattr(ccs_policy_gate, "_classify", boom)
    result = ccs_policy_gate.assess([("data", tmp_path / "missing.xml")], find_path=True)
    assert result == {"status": "enabled", "reason": "find_path", "carbon_policies": []}


def test_emission_cap_enables_gate(tmp_path):
    result = _only(_write(tmp_path / "cap.xml", _cap()))
    assert result["status"] == "enabled"
    assert result["carbon_policies"] == [{"file": "cap.xml", "type": "emission_cap"}]


def test_carbon_tax_enables_gate(tmp_path):
    xml = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2_tax'><fixedTax year='2025' unit='USD'>10</fixedTax>"
        "</ghgpolicy></region></world></scenario>"
    )
    assert _only(_write(tmp_path / "tax.xml", xml))["status"] == "enabled"


def test_linked_ghg_and_provincial_policies_enable_gate(tmp_path):
    linked = (
        "<scenario><world><region name='SC'>"
        "<linked-ghg-policy name='CO2_Link'>"
        "<linked-policy>CO2_LTG</linked-policy></linked-ghg-policy>"
        "</region></world></scenario>"
    )
    assert _only(_write(tmp_path / "linked.xml", linked))["status"] == "enabled"
    provincial = linked.replace("CO2_Link", "provincial_link")
    result = _only(_write(tmp_path / "provincial.xml", provincial))
    # B5 labels a linked policy whose name says provincial as ``provincial``;
    # both names mean a real province-level GHG connection.
    assert result["status"] == "enabled"


def test_renewable_standard_and_other_do_not_enable_gate(tmp_path):
    renewable = (
        "<scenario><world><region name='SC'>"
        "<renewable-standard name='RPS'>"
        "<constraint year='2025'>0.2</constraint></renewable-standard>"
        "</region></world></scenario>"
    )
    assert _only(_write(tmp_path / "renewable.xml", renewable))["status"] == "absent"
    # Baseline ``negative_emissions_budget`` uses this portfolio form; B5
    # treats every portfolio standard as a renewable standard, not a carbon
    # price, so it must not trigger the CCS hint.
    portfolio = (
        "<scenario><world><region name='SC'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint>"
        "</policy-portfolio-standard></region></world></scenario>"
    )
    assert _only(_write(tmp_path / "portfolio.xml", portfolio))["status"] == "absent"
    other = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2'><market>SC</market></ghgpolicy>"
        "</region></world></scenario>"
    )
    assert _only(_write(tmp_path / "other.xml", other))["status"] == "absent"


def test_file_name_tax_is_not_proof(tmp_path):
    xml = (
        "<scenario><world><region name='SC'>"
        "<note>this carbon tax file has no policy elements</note>"
        "</region></world></scenario>"
    )
    assert _only(_write(tmp_path / "carbon_tax_notes.xml", xml))["status"] == "absent"


def test_comment_mentioning_policy_is_not_proof(tmp_path):
    xml = (
        "<scenario><!-- <ghgpolicy name='CO2'><fixedTax>10</fixedTax></ghgpolicy> -->"
        "<world><region name='SC'/></world></scenario>"
    )
    assert _only(_write(tmp_path / "commented.xml", xml))["status"] == "absent"


def test_deleted_policy_is_not_enabled(tmp_path):
    xml = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2' delete='1'><fixedTax year='2025'>10</fixedTax>"
        "</ghgpolicy></region></world></scenario>"
    )
    assert _only(_write(tmp_path / "deleted.xml", xml))["status"] == "absent"


def test_unparseable_policy_is_uncertain_not_other(tmp_path):
    broken = "<scenario><world><region name='SC'><ghgpolicy name='CO2'><constraint>"
    assert _only(_write(tmp_path / "broken.xml", broken))["status"] == "uncertain"


def test_missing_component_is_uncertain(tmp_path):
    assert _only(tmp_path / "missing.xml")["status"] == "uncertain"


def test_utf16_policy_is_detected(tmp_path):
    text = _cap()
    path = _write(tmp_path / "wide.xml", text, encoding="utf-16-le",
                  bom=codecs.BOM_UTF16_LE)
    assert _only(path)["status"] == "enabled"


def test_large_non_policy_component_is_prefiltered_but_not_parsed(tmp_path, monkeypatch):
    # A neutral 9 MiB component must still be screened, but a byte miss is
    # proof of absence, so the full XML parser must never run.
    path = tmp_path / "sector.xml"
    path.write_text("<scenario>" + " " * (9 * 1024 * 1024) + "</scenario>", encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise AssertionError("large sector data must not be parsed")

    monkeypatch.setattr(ccs_policy_gate, "_classify_stream", boom)
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([("data", path)], find_path=False)["status"] == "absent"


def test_large_neutral_component_with_tail_policy_is_detected(tmp_path):
    # The round-one implementation skipped this by name and size, which turned
    # a real enabled carbon policy at the tail into ``absent``.
    xml = (
        "<scenario><world>" + " " * (9 * 1024 * 1024)
        + "<region name='SC'><ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy></region>"
        "</world></scenario>"
    )
    result = ccs_policy_gate.assess(
        [("input", _write(tmp_path / "filter.xml", xml))], find_path=False,
    )
    assert result["status"] == "enabled"
    assert result["carbon_policies"] == [
        {"file": "filter.xml", "type": "emission_cap"}
    ]


def test_renewable_declaration_never_masks_carbon_in_same_file(tmp_path):
    carbon = (
        "<ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy>"
    )
    renewable = (
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint></policy-portfolio-standard>"
    )
    for index, body in enumerate((renewable + carbon, carbon + renewable)):
        xml = f"<scenario><world><region name='SC'>{body}</region></world></scenario>"
        result = _only(_write(tmp_path / f"mixed{index}.xml", xml))
        assert result["status"] == "enabled"
        assert result["carbon_policies"] == [
            {"file": f"mixed{index}.xml", "type": "emission_cap"}
        ]


def test_many_caps_plus_one_renewable_entry_is_enabled(tmp_path):
    # Mirrors the bobo overlay: sixteen real ghgpolicy/constraint entries with
    # one portfolio standard appended must not collapse to ``renewable``.
    caps = "".join(
        f"<ghgpolicy name='CO2_{index}'><market>SC</market>"
        f"<constraint year='2025'>{index}</constraint></ghgpolicy>"
        for index in range(16)
    )
    renewable = (
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint></policy-portfolio-standard>"
    )
    xml = f"<scenario><world><region name='SC'>{caps}{renewable}</region></world></scenario>"
    result = _only(_write(tmp_path / "mixed_many.xml", xml))
    assert result["status"] == "enabled"
    assert result["carbon_policies"] == [
        {"file": "mixed_many.xml", "type": "emission_cap"}
    ]


def test_independent_declarations_cannot_borrow_tax_or_cap(tmp_path):
    # A live declaration with no tax/cap must not inherit evidence from a
    # separate, deleted declaration.
    xml = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2'><market>SC</market></ghgpolicy>"
        "<ghgpolicy name='OLD' delete='1'>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy>"
        "</region></world></scenario>"
    )
    assert _only(_write(tmp_path / "borrow.xml", xml))["status"] == "absent"


def test_deleted_ancestor_invalidates_declaration(tmp_path):
    xml = (
        "<scenario><world><region name='SC' delete='1'>"
        "<ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy>"
        "</region></world></scenario>"
    )
    assert _only(_write(tmp_path / "deleted_region.xml", xml))["status"] == "absent"


def test_deleted_constraint_is_not_evidence(tmp_path):
    xml = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025' delete='1'>96.8</constraint>"
        "</ghgpolicy></region></world></scenario>"
    )
    assert _only(_write(tmp_path / "deleted_constraint.xml", xml))["status"] == "absent"


def test_unreadable_large_component_is_uncertain(tmp_path, monkeypatch):
    # When the byte screen itself cannot run, the gate must stay conservative
    # instead of turning an unjudgeable custom input into ``absent``.
    path = _write(tmp_path / "filter.xml", "<scenario><world/></scenario>")
    monkeypatch.setattr(
        ccs_policy_gate, "_contains_policy_element", lambda _path: None,
    )
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess(
        [("input", path)], find_path=False,
    )["status"] == "uncertain"


def test_large_file_scan_result_is_cached(tmp_path, monkeypatch):
    path = tmp_path / "sector.xml"
    path.write_text("<scenario>" + " " * (9 * 1024 * 1024) + "</scenario>",
                    encoding="utf-8")
    calls = []

    def screened(target):
        calls.append(str(target))
        return False

    monkeypatch.setattr(ccs_policy_gate, "_contains_policy_element", screened)
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([("input", path)], find_path=False)["status"] == "absent"
    assert ccs_policy_gate.assess([("input", path)], find_path=False)["status"] == "absent"
    assert len(calls) == 1  # path + size + mtime unchanged -> no rescan


def test_small_file_without_policy_tag_is_not_parsed(tmp_path, monkeypatch):
    path = _write(tmp_path / "sample.xml", "<scenario><world/></scenario>")
    calls = []

    def tracked(target):
        calls.append(target)
        return "absent"

    monkeypatch.setattr(ccs_policy_gate, "_classify_stream", tracked)
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([("data", path)], find_path=False)["status"] == "absent"
    assert calls == []
    assert ccs_policy_gate._CACHE  # the cheap negative result is cached


def test_large_file_cache_invalidates_when_a_policy_appears(tmp_path):
    path = tmp_path / "filter.xml"
    padding = " " * (9 * 1024 * 1024)
    _write(path, "<scenario><world>" + padding + "</world></scenario>")
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess(
        [("input", path)], find_path=False,
    )["status"] == "absent"

    _write(
        path,
        "<scenario><world>" + padding
        + "<region name='SC'><ghgpolicy name='CO2'><constraint>1</constraint>"
        "</ghgpolicy></region></world></scenario>",
    )
    stamp = time.time_ns() + 10_000_000
    os.utime(path, ns=(stamp, stamp))
    assert ccs_policy_gate.assess(
        [("input", path)], find_path=False,
    )["status"] == "enabled"


def test_cache_reuses_result_and_invalidates_on_change(tmp_path, monkeypatch):
    path = _write(tmp_path / "policy.xml", "<scenario><world/></scenario>")
    calls = []
    real = ccs_policy_gate._classify_stream

    def tracked(target):
        calls.append(str(target))
        return real(target)

    monkeypatch.setattr(ccs_policy_gate, "_classify_stream", tracked)
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([("p", path)], find_path=False)["status"] == "absent"
    assert ccs_policy_gate.assess([("p", path)], find_path=False)["status"] == "absent"
    assert calls == []  # no policy token, so no parse and no stale reopen

    _write(path, _cap())
    stamp = time.time_ns() + 10_000_000
    os.utime(path, ns=(stamp, stamp))
    assert ccs_policy_gate.assess([("p", path)], find_path=False)["status"] == "enabled"
    assert calls == [str(path)]
