"""Focused tests for the template library, legacy chat-template migration and
read-only agent asset endpoints added for B7."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config
from backend.app.services import agent_assets

SERVER_LAN = "192.168.1.20"
LOCAL_IPS = {"127.0.0.1", "::1", SERVER_LAN}


@pytest.fixture(autouse=True)
def _lan_host(monkeypatch):
    monkeypatch.setattr("backend.app.hostnet.local_ip_addresses", lambda: set(LOCAL_IPS))
    yield


def lan_client(peer: str = "10.20.30.40") -> TestClient:
    return TestClient(api.app, base_url=f"http://{SERVER_LAN}:8765", client=(peer, 50000))


def public_client() -> TestClient:
    return TestClient(api.app, base_url=f"http://{SERVER_LAN}:8765", client=("203.0.113.10", 50000))


@pytest.fixture
def local():
    with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        yield client


def _write_legacy_template(text: str) -> Path:
    path = config.chat_template_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _upload_correction(client: TestClient, csv_text: str, filename: str = "corr.csv") -> dict:
    response = client.post(
        "/api/agent/corrections",
        files={"file": (filename, csv_text.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


# --------------------------------------------------------------------------- corrections detail
def test_correction_detail_returns_rows_and_coverage(local):
    created = _upload_correction(
        local,
        "metric,region,year,value,unit\n"
        "CO2 emissions,四川,2020,60,MtC\n"
        "CO2 emissions,重庆,2030,30,MtC\n"
        "GDP,四川,2020,5,trillion CNY\n",
        filename="sichuan.csv",
    )

    response = local.get(f"/api/agent/corrections/{created['id']}")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["id"] == created["id"]
    assert data["name"] == "sichuan"
    assert data["coverage"] == {"metrics": 2, "regions": 2, "years": [2020, 2030]}
    assert data["rows"] == [
        {"metric": "CO2 emissions", "region": "四川", "year": 2020, "value": 60.0, "unit": "MtC", "source": "sichuan.csv"},
        {"metric": "CO2 emissions", "region": "重庆", "year": 2030, "value": 30.0, "unit": "MtC", "source": "sichuan.csv"},
        {"metric": "GDP", "region": "四川", "year": 2020, "value": 5.0, "unit": "trillion CNY", "source": "sichuan.csv"},
    ]


def test_correction_detail_missing_id_is_a_business_404(local):
    response = local.get("/api/agent/corrections/missing-correction")
    assert response.status_code == 404
    assert response.json() == {"detail": "校正集不存在。", "code": "correction_not_found"}


def test_static_corrections_log_route_keeps_priority(local):
    _upload_correction(local, "metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")
    response = local.get("/api/agent/corrections/log")
    assert response.status_code == 200, response.text
    assert "exists" in response.json()["data"]
    assert "rows" not in response.json()["data"]

    # The static route belongs to the local-only audit endpoint, not the new
    # LAN-readable detail route.
    lan = lan_client()
    assert lan.get("/api/agent/corrections/log").status_code == 403


# --------------------------------------------------------------------------- template detail
def test_template_detail_truncates_text_and_hides_paths(local):
    text = "# 参考标题\n" + ("测" * 5000)
    uploaded = local.post(
        "/api/agent/templates",
        files={"file": ("example.txt", text.encode("utf-8"), "text/plain")},
    )
    assert uploaded.status_code == 200, uploaded.text
    tpl_id = uploaded.json()["data"]["id"]

    response = local.get(f"/api/agent/templates/{tpl_id}")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["id"] == tpl_id
    assert data["name"] == "example"
    assert data["sections"] == ["# 参考标题"]
    assert data["columns"] == []
    assert data["text"] == text[:4000]
    assert data["chars"] == len(text)
    assert str(config.PATHS.data) not in response.text
    assert "originals" not in response.text


def test_template_detail_missing_id_is_a_business_404(local):
    response = local.get("/api/agent/templates/missing-template")
    assert response.status_code == 404
    assert response.json() == {"detail": "模板不存在。", "code": "template_not_found"}


def test_template_detail_builds_text_for_spreadsheet_templates(local, tmp_path):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Summary"
    sheet.append(["year", "value"])
    sheet.append([2020, 12.5])
    path = tmp_path / "report.xlsx"
    workbook.save(path)

    uploaded = local.post(
        "/api/agent/templates",
        files={"file": ("report.xlsx", path.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert uploaded.status_code == 200, uploaded.text
    tpl_id = uploaded.json()["data"]["id"]

    response = local.get(f"/api/agent/templates/{tpl_id}")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["sections"] == ["Summary"]
    assert data["columns"] == ["year", "value"]
    assert "Summary" in data["text"]
    assert "year\tvalue" in data["text"]
    assert data["chars"] == len(data["text"])
    assert str(config.PATHS.data) not in response.text


def test_template_summary_uses_official_wording(local):
    local.post(
        "/api/agent/templates",
        files={"file": ("example.txt", "# 标题\n内容".encode("utf-8"), "text/plain")},
    )
    summary = agent_assets.templates_summary()
    assert "模板" in summary
    assert "模版" not in summary


def test_new_read_endpoints_follow_the_b8_guard(local):
    _upload_correction(local, "metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")
    uploaded = local.post(
        "/api/agent/templates",
        files={"file": ("example.txt", b"# heading\ncontent", "text/plain")},
    )
    tpl_id = uploaded.json()["data"]["id"]
    corr_id = agent_assets.list_corrections()[0]["id"]

    lan = lan_client()
    assert lan.get(f"/api/agent/corrections/{corr_id}").status_code == 200
    assert lan.get(f"/api/agent/templates/{tpl_id}").status_code == 200

    public = public_client()
    assert public.get(f"/api/agent/corrections/{corr_id}").status_code == 403
    assert public.get(f"/api/agent/templates/{tpl_id}").status_code == 403
    assert public.get("/api/agent/templates").status_code == 403

    cross_site = local.get(
        f"/api/agent/corrections/{corr_id}",
        headers={"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"},
    )
    assert cross_site.status_code == 403

    untrusted_host = TestClient(
        api.app, base_url="http://127.0.0.1.example:8765", client=("127.0.0.1", 50000)
    )
    assert untrusted_host.get(f"/api/agent/templates/{tpl_id}").status_code == 403


# --------------------------------------------------------------------------- deprecated endpoints
def test_chat_template_endpoints_stay_compatible_but_are_marked_deprecated(local):
    openapi = local.get("/openapi.json").json()["paths"]["/api/chat/template"]
    for method in ("get", "post", "delete"):
        assert openapi[method]["deprecated"] is True, method

    uploaded = local.post(
        "/api/chat/template",
        files={"file": ("legacy.txt", b"# old answer example\nvalue 1", "text/plain")},
    )
    assert uploaded.status_code == 200, uploaded.text
    current = local.get("/api/chat/template")
    assert current.status_code == 200
    assert current.json()["data"]["exists"] is True
    assert "old answer example" in current.json()["data"]["content"]

    deleted = local.delete("/api/chat/template")
    assert deleted.status_code == 200
    assert local.get("/api/chat/template").json()["data"]["exists"] is False


# --------------------------------------------------------------------------- migration
def test_legacy_template_import_is_idempotent_and_survives_deletion():
    text = "# 旧回答范例\n2025 年示例回答。\n"
    path = _write_legacy_template(text)
    before = path.read_bytes()

    first = agent_assets.import_legacy_chat_template()
    assert first == agent_assets.LEGACY_TEMPLATE_ID
    items = agent_assets.list_templates()
    assert len(items) == 1
    assert items[0]["id"] == agent_assets.LEGACY_TEMPLATE_ID
    assert items[0]["name"] == "回答范例（旧）"
    assert items[0]["legacy_source"] == agent_assets.LEGACY_TEMPLATE_SOURCE
    assert agent_assets._legacy_migration_marker().is_file()
    assert path.read_bytes() == before

    assert agent_assets.import_legacy_chat_template() is None
    assert len(agent_assets.list_templates()) == 1

    agent_assets.delete_template(agent_assets.LEGACY_TEMPLATE_ID)
    assert agent_assets.list_templates() == []
    assert agent_assets.import_legacy_chat_template() is None
    assert agent_assets.list_templates() == []
    assert agent_assets._legacy_migration_marker().is_file()


def test_legacy_template_import_runs_once_across_real_app_startups():
    _write_legacy_template("# 旧回答范例\n内容。")
    for _ in range(2):
        with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
            assert client.get("/api/health").status_code == 200
    assert len(agent_assets.list_templates()) == 1


def test_legacy_template_import_failure_never_blocks_startup_and_logs_no_content(caplog):
    secret = "SECRET-LEGACY-CONTENT-MUST-NOT-BE-LOGGED"
    _write_legacy_template(secret)

    def boom(*args, **kwargs):
        raise RuntimeError(secret)

    original = agent_assets.add_template
    agent_assets.add_template = boom
    try:
        with caplog.at_level(logging.WARNING, logger="backend.app.services.agent_assets"):
            with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
                assert client.get("/api/health").status_code == 200
    finally:
        agent_assets.add_template = original

    assert agent_assets.list_templates() == []
    assert not agent_assets._legacy_migration_marker().exists()
    assert secret not in caplog.text
    assert str(config.PATHS.data) not in caplog.text

    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    assert len(agent_assets.list_templates()) == 1


def test_marker_write_failure_does_not_import_or_duplicate(monkeypatch, caplog):
    _write_legacy_template("# 旧回答范例\n内容。")
    real_write = agent_assets._write_json
    marker = agent_assets._legacy_migration_marker()

    def fail_marker(path, payload):
        if Path(path) == marker:
            raise OSError("marker unavailable")
        return real_write(path, payload)

    monkeypatch.setattr(agent_assets, "_write_json", fail_marker)
    with caplog.at_level(logging.WARNING, logger="backend.app.services.agent_assets"):
        assert agent_assets.import_legacy_chat_template() is None
    assert agent_assets.list_templates() == []
    assert not marker.exists()

    monkeypatch.setattr(agent_assets, "_write_json", real_write)
    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    assert len(agent_assets.list_templates()) == 1
    assert marker.is_file()


def test_lost_marker_heals_from_the_index_without_duplicate_import():
    _write_legacy_template("# 旧回答范例\n内容。")
    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    marker = agent_assets._legacy_migration_marker()
    marker.unlink()

    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    assert len(agent_assets.list_templates()) == 1
    assert marker.is_file()


def test_chat_template_get_does_not_migrate_or_write_files():
    _write_legacy_template("# 旧回答范例\n内容。")
    client = TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    try:
        response = client.get("/api/chat/template")
    finally:
        client.close()
    assert response.status_code == 200
    assert "# 旧回答范例" in response.json()["data"]["content"]
    assert agent_assets.list_templates() == []
    assert not agent_assets._legacy_migration_marker().exists()
    assert not agent_assets.templates_dir().exists()


def test_legacy_migration_skips_a_corrupt_index_and_recovers_after_repair():
    existing = agent_assets.add_template(
        "现有模板", "existing.txt", "# 现有模板\n内容".encode("utf-8")
    )
    templates = agent_assets.templates_dir()
    index_path = templates / "index.json"
    parsed_path = templates / "parsed" / f"{existing['id']}.json"
    original_path = templates / "originals" / f"{existing['id']}_existing.txt"
    legacy = _write_legacy_template("# 旧回答范例\n内容。\n")

    valid_index = index_path.read_bytes()
    existing_parsed = parsed_path.read_bytes()
    existing_original = original_path.read_bytes()
    legacy_bytes = legacy.read_bytes()

    corrupt = b'{"index": ['
    index_path.write_bytes(corrupt)

    assert agent_assets.import_legacy_chat_template() is None
    assert index_path.read_bytes() == corrupt
    assert parsed_path.read_bytes() == existing_parsed
    assert original_path.read_bytes() == existing_original
    assert legacy.read_bytes() == legacy_bytes
    assert not agent_assets._legacy_migration_marker().exists()

    # Repairing the library lets the migration run exactly once and keeps the
    # template that was already stored.
    index_path.write_bytes(valid_index)
    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    ids = [item["id"] for item in agent_assets.list_templates()]
    assert len(ids) == 2
    assert existing["id"] in ids
    assert ids.count(agent_assets.LEGACY_TEMPLATE_ID) == 1
    assert legacy.read_bytes() == legacy_bytes

    assert agent_assets.import_legacy_chat_template() is None
    assert len(agent_assets.list_templates()) == 2


def test_legacy_migration_skips_structurally_invalid_indexes():
    _write_legacy_template("# 旧回答范例\n内容。")
    templates = agent_assets.templates_dir()
    templates.mkdir(parents=True, exist_ok=True)
    index_path = templates / "index.json"

    for invalid in (b'{"templates": []}', b'[{"name": "missing id"}]', b"[] trailing"):
        index_path.write_bytes(invalid)
        assert agent_assets.import_legacy_chat_template() is None
        assert index_path.read_bytes() == invalid
        assert not agent_assets._legacy_migration_marker().exists()


def test_startup_migration_leaves_a_corrupt_index_untouched():
    _write_legacy_template("# 旧回答范例\n内容。")
    templates = agent_assets.templates_dir()
    templates.mkdir(parents=True, exist_ok=True)
    index_path = templates / "index.json"
    corrupt = b"not valid json"
    index_path.write_bytes(corrupt)

    with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/health").status_code == 200

    assert index_path.read_bytes() == corrupt
    assert not agent_assets._legacy_migration_marker().exists()
    assert agent_assets.list_templates() == []


def test_interrupted_reservation_is_retried_without_duplicates():
    _write_legacy_template("# 旧回答范例\n内容。")
    marker = agent_assets._legacy_migration_marker()
    agent_assets._write_json(
        marker,
        agent_assets._legacy_marker_payload(agent_assets.LEGACY_TEMPLATE_ID, "reserved"),
    )

    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    assert len(agent_assets.list_templates()) == 1
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["state"] == "completed"

    assert agent_assets.import_legacy_chat_template() is None
    assert len(agent_assets.list_templates()) == 1


def test_reserved_marker_after_commit_is_healed_from_the_index():
    _write_legacy_template("# 旧回答范例\n内容。")
    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    marker = agent_assets._legacy_migration_marker()
    agent_assets._write_json(
        marker,
        agent_assets._legacy_marker_payload(agent_assets.LEGACY_TEMPLATE_ID, "reserved"),
    )

    assert agent_assets.import_legacy_chat_template() == agent_assets.LEGACY_TEMPLATE_ID
    assert len(agent_assets.list_templates()) == 1
    assert json.loads(marker.read_text(encoding="utf-8"))["state"] == "completed"
