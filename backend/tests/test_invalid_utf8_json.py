"""Invalid UTF-8 request bodies keep their status but get a precise error."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app import api, main as main_module
from backend.app.json_body import INVALID_UTF8_JSON_DETAIL

INVALID_UTF8_BODY = b'{"probe":"\xff"}'
GENERIC_INVALID_DETAIL = "请求参数无效，请检查后重试。"


def _client() -> TestClient:
    return TestClient(main_module.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", "/api/agent/sessions/utf8-probe"),
        ("PATCH", "/api/agent/sessions/utf8-probe"),
        ("POST", "/api/chat/models"),
        ("POST", "/api/chat"),
        ("PUT", "/api/settings"),
        ("POST", "/api/env/probe"),
        ("POST", "/api/storage/cleanup"),
        ("POST", "/api/maintenance/open-logs"),
        ("PUT", "/api/chat/key"),
    ],
)
def test_invalid_utf8_body_uses_exact_detail_and_code(method, path):
    response = _client().request(
        method,
        path,
        content=INVALID_UTF8_BODY,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400, (path, response.text)
    payload = response.json()
    assert payload["code"] == "invalid_input"
    assert payload["detail"] == INVALID_UTF8_JSON_DETAIL
    assert "\xff" not in response.text
    assert "probe" not in response.text


def test_valid_utf8_json_syntax_and_shape_errors_keep_existing_messages():
    client = _client()
    for method, path in (
        ("PUT", "/api/agent/sessions/utf8-probe"),
        ("PUT", "/api/settings"),
        ("POST", "/api/chat/models"),
    ):
        response = client.request(
            method,
            path,
            content=b'{"probe":}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400, path
        assert response.json()["detail"] == GENERIC_INVALID_DETAIL

    malformed_chat = client.post(
        "/api/chat",
        content=b'{"question":}',
        headers={"content-type": "application/json"},
    )
    assert malformed_chat.status_code == 422
    assert "json_invalid" in malformed_chat.text or "JSON decode error" in malformed_chat.text
    assert INVALID_UTF8_JSON_DETAIL not in malformed_chat.text


def test_b1_shape_error_keeps_existing_detail_without_echoing_input():
    marker = "private-shape-marker"
    response = _client().put(
        "/api/agent/sessions/utf8-shape",
        content=('{"title":"' + marker + '","messages":1}').encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "messages 必须是数组。"
    assert INVALID_UTF8_JSON_DETAIL not in response.text
    assert marker not in response.text


def test_main_app_also_translates_framework_decode_failure():
    client = TestClient(main_module.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    response = client.post(
        "/api/chat",
        content=INVALID_UTF8_BODY,
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": INVALID_UTF8_JSON_DETAIL, "code": "invalid_input"}


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/api/chat", "application/json"),
        ("/api/chat", None),
        ("/api/xml/validate", "application/vnd.studio+json; charset=utf-8"),
    ],
)
def test_main_framework_body_rejects_utf16_and_utf32_bom(encoding, path, content_type):
    headers = {"content-type": content_type} if content_type else {}
    response = _client().post(path, content="{}".encode(encoding), headers=headers)
    assert response.status_code == 400
    assert response.json() == {
        "detail": "请求内容不是有效的 UTF-8 编码 JSON，无法解析。",
        "code": "invalid_input",
    }


@pytest.mark.parametrize("body", [b'{\x00}\x00', b'{"text":}'])
def test_framework_valid_utf8_with_invalid_json_keeps_syntax_error(body):
    response = _client().post("/api/xml/validate", content=body, headers={"content-type": "application/json"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "json_invalid"
    assert INVALID_UTF8_JSON_DETAIL not in response.text


def test_framework_utf8_shape_error_and_valid_request():
    client = _client()
    invalid_shape = client.post("/api/xml/validate", json=[])
    assert invalid_shape.status_code == 422
    assert INVALID_UTF8_JSON_DETAIL not in invalid_shape.text
    valid = client.post("/api/xml/validate", json={"text": "<根>测试</根>"})
    assert valid.status_code == 200
    assert valid.json()["ok"] is True


def test_framework_utf8_chat_keeps_existing_empty_question_detail():
    response = _client().post("/api/chat", json={})
    assert response.status_code == 400
    assert response.json() == {"detail": "请输入 1 至 12000 个字符的问题。"}


def test_framework_utf8_optional_empty_body(monkeypatch):
    monkeypatch.setattr(api.profiles, "load_profile", lambda pid: {"id": pid})
    monkeypatch.setattr(api.profiles, "snapshot", lambda pid, label: f"{pid}/{label}")
    response = _client().post("/api/profiles/probe/snapshot")
    assert response.status_code == 200
    assert response.json()["data"] == {"path": "probe/manual"}
