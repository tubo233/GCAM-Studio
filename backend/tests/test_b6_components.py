from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml import etree

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config, db
from backend.app.services import component_detail, jobs, profiles


@pytest.fixture
def workspace(tmp_path):
    settings = config.AppSettings(gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data"))
    old = dict(vars(config.PATHS))
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True, exist_ok=True)
    (root / "input" / "solution").mkdir(parents=True, exist_ok=True)
    (root / "input" / "policy").mkdir(parents=True, exist_ok=True)
    (root / "input" / "extra").mkdir(parents=True, exist_ok=True)
    config.PATHS.baseline_xml.mkdir(parents=True, exist_ok=True)
    for name in ("sample.xml", "hector.xml", "elec_segments_CHINA.xml"):
        (config.PATHS.baseline_xml / name).write_text("<scenario/>", encoding="utf-8")
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text("<scenario/>", encoding="utf-8")
    (root / "input" / "policy" / "policy_a.xml").write_text("<scenario/>", encoding="utf-8")
    (root / "input" / "extra" / "extra.xml").write_text("<scenario/>", encoding="utf-8")
    (root / "exe" / "configuration_china.xml").write_text(
        """<Configuration><Files>
        <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value></Files>
        <ScenarioComponents>
          <Value name="climate">../input/gcamdata/xml/hector.xml</Value>
          <Value name="data">../input/gcamdata/xml/sample.xml</Value>
          <Value name="solver">../input/solution/cal_broyden_config.xml</Value>
        </ScenarioComponents><Strings/><Ints/><Bools/></Configuration>""",
        encoding="utf-8",
    )
    db.init_db()
    pid = profiles.create_profile("demo")["id"]
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    comps = tree.find("./ScenarioComponents")
    for name, value in (
        ("elec_china", "../input/gcamdata/xml/elec_segments_CHINA.xml"),
        ("elec_china", "../input/gcamdata/xml/elec_segments_CHINA.xml"),
        ("added", "../input/gcamdata/xml/added.xml"),
        ("policy_a", "../input/policy/policy_a.xml"),
        ("extra", "../input/extra/extra.xml"),
        ("missing", "../input/gcamdata/xml/not_there.xml"),
    ):
        etree.SubElement(comps, "Value", name=name).text = value
    comps.append(etree.Comment('Value name="disabled_extra" write-output="1">../input/extra/disabled.xml</Value'))
    comps.append(etree.Comment("说明：这条注释只解释加载顺序，不是组件。"))
    for node in comps.findall("Value"):
        if node.get("name") == "added":
            node.set("write-output", "1")
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    overlay = profiles.overlay_path(pid, "xml", "sample.xml")
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text("<scenario modified='1'/>", encoding="utf-8")
    try:
        yield pid, root
    finally:
        vars(config.PATHS).clear()
        vars(config.PATHS).update(old)


def _client(host: str = "127.0.0.1") -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1", client=(host, 50000))


def _detail(client: TestClient, pid: str) -> list[dict]:
    response = client.get(f"/api/profiles/{pid}/config/components/detail")
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def test_detail_lists_order_comments_duplicates_and_real_state(workspace):
    pid, _root = workspace
    items = _detail(_client(), pid)
    names = [item["name"] for item in items]
    assert names == [
        "climate", "data", "solver", "elec_china", "elec_china",
        "added", "policy_a", "extra", "missing", "disabled_extra",
    ]
    assert [item["index"] for item in items] == list(range(len(items)))
    assert all(item["duplicate_of"] == [] for item in items if item["name"] != "elec_china")
    elec = [item for item in items if item["name"] == "elec_china"]
    assert elec[0]["duplicate_of"] == [elec[1]["index"]]
    assert elec[1]["duplicate_of"] == [elec[0]["index"]]

    by_name = {item["name"]: item for item in items}
    assert by_name["climate"]["kind"] == "climate"
    assert by_name["data"]["kind"] == "gcamdata"
    assert by_name["solver"]["kind"] == "solver"
    assert by_name["policy_a"]["kind"] == "policy"
    assert by_name["extra"]["kind"] == "extra"
    assert by_name["elec_china"]["module_id"] == "electricity"
    assert by_name["elec_china"]["group"] == "电力"
    assert by_name["policy_a"]["module_id"] == "policy"
    assert by_name["policy_a"]["group"] == "政策与市场"

    assert by_name["climate"]["status"] == "baseline"
    assert by_name["data"]["status"] == "overlay"
    assert by_name["added"]["status"] == "added"
    assert by_name["disabled_extra"]["status"] == "disabled"
    assert by_name["disabled_extra"]["commented"] is True
    assert by_name["missing"]["exists"] is False
    assert by_name["missing"]["size"] is None
    assert by_name["data"]["exists"] is True
    assert by_name["data"]["size"] == (profiles.overlay_root(pid) / "xml" / "sample.xml").stat().st_size
    # The explanatory comment is not a component.
    assert "说明：这条注释只解释加载顺序，不是组件。" not in names


def test_detail_is_readable_from_lan(workspace):
    pid, _root = workspace
    items = _detail(_client("203.0.113.10"), pid)
    assert len(items) == 10


def test_legacy_put_keeps_comments_and_duplicate_values(workspace):
    pid, _root = workspace
    client = _client()
    cfg = profiles.profile_dir(pid) / "config.xml"
    body = client.get(f"/api/profiles/{pid}/config").json()["data"]
    components = [
        {"name": "data", "value": "../input/gcamdata/xml/sample.xml"},
        {"name": "elec_china", "value": "../input/gcamdata/xml/elec_segments_CHINA.xml"},
        {"name": "elec_china", "value": "../input/gcamdata/xml/elec_segments_CHINA.xml"},
        {"name": "added", "value": "../input/gcamdata/xml/added.xml"},
        {"name": "policy_a", "value": "../input/policy/policy_a.xml"},
    ]
    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": body["revision"], "components": components},
    )
    assert response.status_code == 200, response.text
    tree = etree.parse(str(cfg))
    comps = tree.find("./ScenarioComponents")
    assert [n.get("name") for n in comps.findall("Value")] == [
        "data", "elec_china", "elec_china", "added", "policy_a",
    ]
    comments = [c.text or "" for c in comps.xpath("comment()")]
    assert any("disabled_extra" in text for text in comments)
    assert any("说明：" in text for text in comments)

    items = _detail(client, pid)
    assert ("disabled_extra", True) in [(item["name"], item["commented"]) for item in items]
    assert "说明：这条注释只解释加载顺序，不是组件。" not in [item["name"] for item in items]


def test_put_can_disable_and_reenable_with_comments(workspace):
    pid, _root = workspace
    client = _client()
    url = f"/api/profiles/{pid}/config"
    path = profiles.profile_dir(pid) / "config.xml"
    body = client.get(url).json()["data"]
    response = client.put(
        url,
        json={
            "revision": body["revision"],
            "components": [
                {"name": "data", "value": "../input/gcamdata/xml/sample.xml", "commented": True},
                {"name": "policy_a", "value": "../input/policy/policy_a.xml", "commented": False},
                {"name": "added", "value": "../input/gcamdata/xml/added.xml", "commented": True},
            ],
        },
    )
    assert response.status_code == 200, response.text
    tree = etree.parse(str(path))
    comps = tree.find("./ScenarioComponents")
    assert [n.get("name") for n in comps.findall("Value")] == ["policy_a"]
    comments = [c.text or "" for c in comps.xpath("comment()")]
    assert any('name="data"' in text for text in comments)
    assert any('name="added"' in text for text in comments)

    items = _detail(client, pid)
    assert [(i["name"], i["commented"]) for i in items] == [
        ("data", True), ("policy_a", False), ("added", True),
    ]

    rows = _explicit_rows(items)
    for row in rows:
        row["commented"] = True
    response = client.put(url, json={"revision": _revision(client, pid), "components": rows})
    assert response.status_code == 200, response.text
    assert etree.parse(str(path)).findall("./ScenarioComponents/Value") == []
    assert [(i["name"], i["commented"]) for i in _detail(client, pid)] == [
        ("data", True), ("policy_a", True), ("added", True),
    ]

    rows[-1]["commented"] = False
    response = client.put(url, json={"revision": _revision(client, pid), "components": rows})
    assert response.status_code == 200, response.text
    assert [(i["name"], i["commented"]) for i in _detail(client, pid)] == [
        ("data", True), ("policy_a", True), ("added", False),
    ]
    [added] = etree.parse(str(path)).findall("./ScenarioComponents/Value")
    assert added.get("name") == "added"
    assert added.get("write-output") == "1"


def test_put_rejects_stale_revision_and_remote_writer(workspace):
    pid, _root = workspace
    client = _client()
    url = f"/api/profiles/{pid}/config"
    path = profiles.profile_dir(pid) / "config.xml"
    before = path.read_bytes()
    response = client.put(url, json={"revision": "stale", "components": []})
    assert response.status_code == 409
    assert path.read_bytes() == before

    revision = _revision(client, pid)
    for host in ("203.0.113.10", "192.168.254.253"):
        response = _client(host).put(url, json={"revision": revision, "components": []})
        assert response.status_code == 403, (host, response.text)
        assert path.read_bytes() == before


def test_put_reports_busy_profile(workspace):
    pid, _root = workspace
    client = _client()
    job = jobs.Job(id="b6-busy", kind="run", title="busy", profile_id=pid, status="running")
    jobs.MANAGER.jobs[job.id] = job
    try:
        response = client.put(f"/api/profiles/{pid}/config", json={"components": []})
        assert response.status_code == 409
        assert "运行" in response.json()["detail"]
    finally:
        jobs.MANAGER.jobs.pop(job.id, None)


def _explicit_rows(items: list[dict]) -> list[dict]:
    return [
        {"name": item["name"], "value": item["file"], "commented": item["commented"]}
        for item in items
    ]


def _revision(client: TestClient, pid: str) -> str:
    return client.get(f"/api/profiles/{pid}/config").json()["data"]["revision"]


def test_explicit_full_edit_reenables_last_disabled_component(workspace):
    pid, _root = workspace
    client = _client()
    config_path = profiles.profile_dir(pid) / "config.xml"
    before = _detail(client, pid)
    assert len(before) == 10

    rows = [dict(row, commented=False) for row in _explicit_rows(before)]
    assert rows[-1]["name"] == "disabled_extra"
    assert rows[-1]["commented"] is False
    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert response.status_code == 200, response.text

    after = _detail(client, pid)
    assert len(after) == 10
    assert [item["name"] for item in after] == [item["name"] for item in before]
    assert all(item["commented"] is False for item in after), [
        (item["index"], item["name"], item["commented"]) for item in after
    ]
    assert [item["name"] for item in after].count("disabled_extra") == 1

    tree = etree.parse(str(config_path))
    comps = tree.find("./ScenarioComponents")
    assert [node.get("name") for node in comps.findall("Value")].count("disabled_extra") == 1
    disabled_node = next(node for node in comps.findall("Value") if node.get("name") == "disabled_extra")
    assert disabled_node.get("write-output") == "1"
    assert not any(component_detail.comment_has_component(c.text) for c in comps.xpath("comment()"))


def test_explicit_full_edit_can_delete_the_last_disabled_component(workspace):
    pid, _root = workspace
    client = _client()
    config_path = profiles.profile_dir(pid) / "config.xml"
    rows = [row for row in _explicit_rows(_detail(client, pid)) if not row["commented"]]
    assert all(row["name"] != "disabled_extra" for row in rows)

    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert response.status_code == 200, response.text

    after = _detail(client, pid)
    assert len(after) == 9
    assert all(item["commented"] is False for item in after)
    tree = etree.parse(str(config_path))
    comps = tree.find("./ScenarioComponents")
    assert not any(component_detail.comment_has_component(c.text) for c in comps.xpath("comment()"))


def test_explicit_full_edit_supports_move_replace_and_duplicate_order(workspace):
    pid, _root = workspace
    client = _client()
    rows = _explicit_rows(_detail(client, pid))
    added = next(row for row in rows if row["name"] == "added")
    rows = [added] + [row for row in rows if row["name"] != "added"]
    added["value"] = "../input/gcamdata/xml/replaced.xml"
    policy = next(row for row in rows if row["name"] == "policy_a")
    policy["commented"] = True

    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert response.status_code == 200, response.text

    after = _detail(client, pid)
    assert [item["name"] for item in after] == [row["name"] for row in rows]
    assert after[0]["file"] == "../input/gcamdata/xml/replaced.xml"
    assert after[0]["commented"] is False
    policy_item = next(item for item in after if item["name"] == "policy_a")
    assert policy_item["commented"] is True
    elec = [item for item in after if item["name"] == "elec_china"]
    assert elec[0]["duplicate_of"] == [elec[1]["index"]]
    assert elec[1]["duplicate_of"] == [elec[0]["index"]]

    tree = etree.parse(str(profiles.profile_dir(pid) / "config.xml"))
    comps = tree.find("./ScenarioComponents")
    added_node = next(node for node in comps.findall("Value") if node.get("name") == "added")
    assert added_node.get("write-output") == "1"
    assert added_node.text == "../input/gcamdata/xml/replaced.xml"
    assert any('name="policy_a"' in (c.text or "") for c in comps.xpath("comment()"))


def test_explicit_full_edit_keeps_requested_order_for_same_file(workspace):
    pid, _root = workspace
    client = _client()
    rows = _explicit_rows(_detail(client, pid))
    same_file = [index for index, row in enumerate(rows) if row["name"] == "elec_china"]
    first, second = same_file
    rows[first], rows[second] = rows[second], rows[first]
    rows[first]["name"] = "elec_second"
    rows[second]["name"] = "elec_first"

    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert response.status_code == 200, response.text

    tree = etree.parse(str(profiles.profile_dir(pid) / "config.xml"))
    comps = tree.find("./ScenarioComponents")
    order = [node.get("name") for node in comps.findall("Value") if node.text == rows[first]["value"]]
    assert order == ["elec_second", "elec_first"]
    after = _detail(client, pid)
    elec = [item for item in after if item["name"] in ("elec_first", "elec_second")]
    assert [item["name"] for item in elec] == ["elec_second", "elec_first"]


def test_explicit_full_edit_keeps_explanation_position_and_is_idempotent(workspace):
    pid, _root = workspace
    client = _client()
    config_path = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(config_path))
    comps = tree.find("./ScenarioComponents")
    explanation = next(c for c in comps.xpath("comment()") if "说明：" in (c.text or ""))
    comps.remove(explanation)
    comps.findall("Value")[4].addprevious(explanation)
    tree.write(str(config_path), encoding="UTF-8", xml_declaration=True, pretty_print=True)

    rows = _explicit_rows(_detail(client, pid))
    added = next(row for row in rows if row["name"] == "added")
    rows = [added] + [row for row in rows if row["name"] != "added"]
    added["value"] = "../input/gcamdata/xml/replaced.xml"

    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert response.status_code == 200, response.text
    first_save = config_path.read_bytes()

    tree = etree.parse(str(config_path))
    comps = tree.find("./ScenarioComponents")
    children = list(comps)
    explanation_node = next(c for c in comps.xpath("comment()") if "说明：" in (c.text or ""))
    before_explanation = sum(
        1 for child in children[:children.index(explanation_node)]
        if isinstance(child.tag, str) and child.tag.rsplit("}", 1)[-1] == "Value"
    )
    assert before_explanation == 4

    second = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert second.status_code == 200, second.text
    assert config_path.read_bytes() == first_save


def test_explicit_full_edit_rejects_invalid_rows_without_changing_file(workspace):
    pid, _root = workspace
    client = _client()
    config_path = profiles.profile_dir(pid) / "config.xml"
    before = config_path.read_bytes()
    revision = _revision(client, pid)
    invalid_bodies = [
        [{"name": "only-name"}],
        [{"name": "x", "value": ""}],
        ["not-an-object"],
        [{"name": "x", "value": "y", "commented": "maybe"}],
    ]
    for components in invalid_bodies:
        response = client.put(
            f"/api/profiles/{pid}/config",
            json={"revision": revision, "components": components},
        )
        assert response.status_code == 400, response.text
        assert "组件" in response.json()["detail"]
        assert config_path.read_bytes() == before

    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": revision, "components": {"name": "x", "value": "y"}},
    )
    assert response.status_code == 400
    assert config_path.read_bytes() == before


_EFW_GROUP = [
    ("efw_coefs", "EFW_input_coefs.xml"),
    ("efw_irr", "EFW_irrigation.xml"),
    ("efw_mfg", "EFW_manufacturing.xml"),
    ("efw_muni", "EFW_municipal.xml"),
    ("wwtrt", "EFW_WWtrt_coefs_SSP3.xml"),
]
_DAC_GROUP = [("dac", "dac_ssp3.xml"), ("DAC", "dac_china_ssp3.xml")]
_EXAMPLE_COMMENT = (
    '<Value name="example">../input/gcamdata/xml/example.xml</Value> '
    '是用来说明配置语法的例子。'
)
_EMPTY_VALUE = '<Value name="example_empty"/>'


@pytest.fixture(params=["historical", "standard"])
def grouped_workspace(workspace, request):
    pid, _root = workspace
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    comps = tree.find("./ScenarioComponents")
    comps.clear()
    expected = []
    attrs = {}

    def add_active(name, filename):
        path = f"../input/gcamdata/xml/{filename}"
        etree.SubElement(comps, "Value", name=name).text = path
        expected.append({"name": name, "value": path, "commented": False})

    def add_group(items, historical):
        lines = []
        for name, filename in items:
            path = f"../input/gcamdata/xml/{filename}"
            attrs[name] = {
                "name": name,
                "write-output": str(len(attrs)),
                "source": f"{name} > China & SSP3",
            }
            node = etree.Element("Value", attrib=attrs[name])
            node.text = path
            lines.append(etree.tostring(node, encoding="unicode"))
            expected.append({"name": name, "value": path, "commented": True})
        if not historical:
            lines.insert(1, _EMPTY_VALUE)
        text = "\n          ".join(lines)
        comps.append(etree.Comment(text[1:-1] if historical else f"\n          {text}\n        "))

    add_active("water_td", "water_td.xml")
    add_group(_EFW_GROUP, historical=True)
    comps.append(etree.Comment(_EXAMPLE_COMMENT))
    add_active("ag_water", "ag_water_input_IRR_MGMT_China_C.xml")
    add_group(_DAC_GROUP, historical=request.param == "historical")
    add_active("tail", "tail.xml")
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    return pid, cfg, expected, attrs, request.param


def _assert_grouped_detail(client, pid, expected):
    items = _detail(client, pid)
    assert _explicit_rows(items) == expected
    assert [item["index"] for item in items] == list(range(len(expected)))
    assert [item["status"] == "disabled" for item in items] == [row["commented"] for row in expected]


def test_grouped_comments_get_and_legacy_put_keep_all_values(grouped_workspace):
    pid, cfg, expected, _attrs, _syntax = grouped_workspace
    client = _client()
    _assert_grouped_detail(client, pid, expected)
    before = etree.parse(str(cfg)).xpath("./ScenarioComponents/comment()/text()")
    active = [{"name": row["name"], "value": row["value"]} for row in expected if not row["commented"]]
    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": active},
    )
    assert response.status_code == 200, response.text
    assert etree.parse(str(cfg)).xpath("./ScenarioComponents/comment()/text()") == before
    _assert_grouped_detail(client, pid, expected)


def _assert_saved_grouped_xml(cfg, expected, attrs, syntax):
    comps = etree.parse(str(cfg)).find("./ScenarioComponents")
    saved = []
    explanations = []
    for child in comps:
        if isinstance(child, etree._Comment):
            text = child.text.strip()
            if text in (_EXAMPLE_COMMENT, _EMPTY_VALUE):
                explanations.append((text, len(saved)))
                continue
            if text.startswith("Value "):
                text = f"<{text}>"
            node = etree.fromstring(text.encode())
            commented = True
        else:
            node = child
            commented = False
        name = node.get("name")
        assert dict(node.attrib) == attrs.get(name, {"name": name})
        saved.append({"name": name, "value": node.text, "commented": commented})
    assert saved == expected
    assert explanations == [(_EXAMPLE_COMMENT, 6)] + ([(_EMPTY_VALUE, 8)] if syntax == "standard" else [])


@pytest.mark.parametrize("target", [name for name, _ in _EFW_GROUP + _DAC_GROUP])
def test_explicit_put_can_enable_move_and_disable_any_grouped_value(grouped_workspace, target):
    pid, cfg, rows, attrs, syntax = grouped_workspace
    client = _client()
    _assert_grouped_detail(client, pid, rows)
    changed = next(row for row in rows if row["name"] == target)

    def save_and_check():
        response = client.put(
            f"/api/profiles/{pid}/config",
            json={"revision": _revision(client, pid), "components": rows},
        )
        assert response.status_code == 200, response.text
        _assert_grouped_detail(client, pid, rows)
        _assert_saved_grouped_xml(cfg, rows, attrs, syntax)

    changed["commented"] = False
    save_and_check()
    rows.remove(changed)
    rows.insert(0, changed)
    save_and_check()
    changed["commented"] = True
    save_and_check()
    first_save = cfg.read_bytes()
    rows[:] = _explicit_rows(_detail(client, pid))
    save_and_check()
    assert cfg.read_bytes() == first_save


def test_grouped_values_with_the_same_path_keep_their_own_attributes(grouped_workspace):
    pid, cfg, rows, attrs, syntax = grouped_workspace
    cfg.write_bytes(cfg.read_bytes().replace(b"dac_china_ssp3.xml", b"dac_ssp3.xml"))
    moved = next(row for row in rows if row["name"] == "DAC")
    moved["value"] = next(row["value"] for row in rows if row["name"] == "dac")
    client = _client()
    _assert_grouped_detail(client, pid, rows)

    rows.remove(moved)
    rows.insert(0, moved)
    moved["commented"] = False
    response = client.put(
        f"/api/profiles/{pid}/config",
        json={"revision": _revision(client, pid), "components": rows},
    )
    assert response.status_code == 200, response.text
    _assert_grouped_detail(client, pid, rows)
    _assert_saved_grouped_xml(cfg, rows, attrs, syntax)

def test_status_uses_the_profiles_own_template_as_baseline(workspace):
    pid, root = workspace
    client = _client()
    exe = root / "exe"
    (exe / "configuration_other.xml").write_text(
        """<Configuration><Files/><ScenarioComponents>
        <Value name="other_only">../input/gcamdata/xml/other_only.xml</Value>
        </ScenarioComponents><Strings/><Ints/><Bools/></Configuration>""",
        encoding="utf-8",
    )
    config_path = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(config_path))
    etree.SubElement(
        tree.find("./ScenarioComponents"), "Value", name="other_only",
    ).text = "../input/gcamdata/xml/other_only.xml"
    tree.write(str(config_path), encoding="UTF-8", xml_declaration=True, pretty_print=True)

    by_name = {item["name"]: item for item in _detail(client, pid)}
    assert by_name["climate"]["status"] == "baseline"
    assert by_name["other_only"]["status"] == "added"

    other_pid = profiles.create_profile("other-profile", "configuration_other.xml")["id"]
    other_items = _detail(client, other_pid)
    assert [(item["name"], item["status"]) for item in other_items] == [("other_only", "baseline")]

    # A Profile without a recorded reference template is conservative.
    meta = profiles.load_profile(pid)
    meta.pop("base_config", None)
    profiles.save_profile(meta)
    by_name = {item["name"]: item for item in _detail(client, pid)}
    assert by_name["climate"]["status"] == "added"
