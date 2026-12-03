"""Route-contract regressions against the real ``backend.app.main.app``.

The SPA fallback must only answer page navigations. Unknown API paths are
JSON 404s for every method, known paths keep Starlette's 405/Allow handling,
and business 404s from matched routes keep their own payloads.
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import main as main_module

API_NOT_FOUND = {"detail": "接口不存在", "code": "not_found"}
API_NOT_FOUND_TEXT = '{"detail":"接口不存在","code":"not_found"}'
LOCAL_CLIENT = ("127.0.0.1", 50000)


def make_client() -> TestClient:
    return TestClient(main_module.app, base_url="http://127.0.0.1", client=LOCAL_CLIENT)


@pytest.fixture()
def client():
    with make_client() as active:
        yield active


def assert_api_not_found(response) -> None:
    assert response.status_code == 404, (
        response.request.method,
        response.request.url,
        response.status_code,
        response.text[:200],
    )
    assert response.headers.get("content-type", "").startswith("application/json")
    assert response.text == API_NOT_FOUND_TEXT
    assert response.json() == API_NOT_FOUND


UNKNOWN_API_PATHS = [
    "/api/unknown-fixture",
    "/api/nonexistent/fixture/more",
    "/api/agent/sessions/extra/more",
    "/api/agent/sessions/a/b/c",
    "/api",
    "/api/",
    "/api/unknown-fixture/",
]


@pytest.mark.parametrize("path", UNKNOWN_API_PATHS)
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_unmatched_api_requests_return_the_exact_json_404(client, method: str, path: str) -> None:
    assert_api_not_found(client.request(method, path))


@pytest.mark.parametrize("path", ["/api/unknown-fixture", "/api/nonexistent/fixture/more", "/api"])
def test_unmatched_api_head_stays_json_404(client, path: str) -> None:
    response = client.head(path)
    assert response.status_code == 404
    assert response.headers.get("content-type", "").startswith("application/json")


@pytest.mark.parametrize(
    ("method", "path", "required_allow"),
    [
        ("GET", "/api/chat/models", {"POST"}),
        ("POST", "/api/health", {"GET"}),
        ("GET", "/api/files/cells", {"PATCH"}),
        ("POST", "/api/catalog", {"GET"}),
        ("DELETE", "/api/jobs/some-job", {"GET"}),
    ],
)
def test_wrong_method_on_a_known_path_keeps_framework_405_and_allow(
    client, method: str, path: str, required_allow: set[str]
) -> None:
    response = client.request(method, path)
    assert response.status_code == 405, (method, path, response.text[:200])
    assert response.headers.get("content-type", "").startswith("application/json")
    allowed = {item.strip() for item in response.headers.get("allow", "").split(",") if item.strip()}
    assert required_allow <= allowed, (path, response.headers.get("allow"))
    assert method.upper() not in allowed
    assert response.json() == {"detail": "Method Not Allowed"}


def test_unknown_api_404_and_matched_business_404_are_distinct(client) -> None:
    assert_api_not_found(client.get("/api/nonexistent/fixture/more"))

    session = client.get("/api/agent/sessions/missing-session")
    assert session.status_code == 404
    assert session.headers.get("content-type", "").startswith("application/json")
    assert session.json() == {"detail": "会话不存在。", "code": "not_found"}

    run = client.get("/api/runs/missing-run-id")
    assert run.status_code == 404
    assert run.headers.get("content-type", "").startswith("application/json")
    assert run.json() == {"detail": "Run not found: missing-run-id"}


@pytest.mark.parametrize("bad_id", ["short", "bad.id", "bad$id", "bad id", "CON", ".index", "index"])
def test_invalid_single_segment_session_ids_keep_business_400(client, bad_id: str) -> None:
    response = client.get(f"/api/agent/sessions/{quote(bad_id, safe='')}")
    assert response.status_code == 400, (bad_id, response.status_code, response.text[:200])
    assert response.headers.get("content-type", "").startswith("application/json")
    payload = response.json()
    assert payload["code"] == "invalid_input"
    assert "会话 ID 无效" in payload["detail"]


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
def test_invalid_single_segment_session_id_keeps_business_400_for_every_method(
    client, method: str
) -> None:
    kwargs = {}
    if method == "PUT":
        kwargs["json"] = {"title": "x", "messages": []}
    elif method == "PATCH":
        kwargs["json"] = {"title": "x"}
    response = client.request(method, "/api/agent/sessions/short", **kwargs)
    assert response.status_code == 400, (method, response.status_code, response.text[:200])
    assert response.json()["code"] == "invalid_input"
    assert "会话 ID 无效" in response.json()["detail"]


@pytest.mark.parametrize("method", ["GET", "PATCH", "DELETE"])
def test_missing_single_segment_session_keeps_business_404(client, method: str) -> None:
    kwargs = {"json": {"title": "x"}} if method == "PATCH" else {}
    response = client.request(method, "/api/agent/sessions/missing-session", **kwargs)
    assert response.status_code == 404, (method, response.status_code, response.text[:200])
    assert response.json() == {"detail": "会话不存在。", "code": "not_found"}


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE"])
def test_multi_segment_session_urls_are_routing_404_not_business_errors(client, method: str) -> None:
    assert_api_not_found(client.request(method, "/api/agent/sessions/extra/more"))


@pytest.mark.parametrize("path", ["/api/health", "/api/settings", "/api/profiles", "/api/agent/sessions"])
def test_implemented_get_endpoints_still_succeed_on_the_correct_method(client, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200, (path, response.text[:200])
    assert response.headers.get("content-type", "").startswith("application/json")
    assert response.json()["ok"] is True


def test_agent_session_crud_still_succeeds_through_the_real_app(client) -> None:
    created = client.put(
        "/api/agent/sessions/routing-contract",
        json={"title": "路由契约", "messages": [{"role": "user", "content": "你好"}]},
    )
    assert created.status_code == 200, created.text[:200]
    assert created.json()["data"]["title"] == "路由契约"

    patched = client.patch("/api/agent/sessions/routing-contract", json={"title": "已更新"})
    assert patched.status_code == 200
    assert patched.json()["data"]["title"] == "已更新"

    detail = client.get("/api/agent/sessions/routing-contract")
    assert detail.status_code == 200
    assert detail.json()["data"]["messages"] == [{"role": "user", "content": "你好"}]

    deleted = client.delete("/api/agent/sessions/routing-contract")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True


def test_agent_session_access_control_is_preserved() -> None:
    remote = TestClient(
        main_module.app,
        base_url="http://127.0.0.1",
        client=("203.0.113.10", 50000),
    )
    with remote:
        assert remote.get("/api/health").status_code == 200
        blocked = remote.get("/api/agent/sessions")
        assert blocked.status_code == 403
        assert blocked.headers.get("content-type", "").startswith("application/json")

    with make_client() as local:
        assert local.get("/api/agent/sessions").status_code == 200


def test_cors_preflight_for_api_is_preserved(client) -> None:
    response = client.options(
        "/api/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert response.headers.get("access-control-allow-methods")


def test_api_trailing_slash_redirect_is_preserved(client) -> None:
    direct = client.get("/api/health/", follow_redirects=False)
    assert direct.status_code in (307, 308)
    assert direct.headers["location"].endswith("/api/health")

    followed = client.get("/api/health/")
    assert followed.status_code == 200
    assert followed.json()["ok"] is True


def test_spa_fallback_serves_pages_only_for_non_api_paths(tmp_path, monkeypatch) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text(
        "<!doctype html><html><body>fixture-index</body></html>",
        encoding="utf-8",
    )
    monkeypatch.setattr(main_module, "_dist", web)

    with make_client() as client:
        for path in ("/", "/settings", "/a/deep/page", "/index.html"):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text[:200])
            assert response.headers.get("content-type", "").startswith("text/html")
            assert "fixture-index" in response.text

        for path in ("/api/unknown-fixture", "/api/agent/sessions/extra/more"):
            response = client.get(path)
            assert_api_not_found(response)
            assert "fixture-index" not in response.text


def test_spa_fallback_without_a_build_still_answers_page_navigation(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main_module, "_dist", tmp_path / "missing-web")

    with make_client() as client:
        for path in ("/", "/settings"):
            response = client.get(path)
            assert response.status_code == 200, (path, response.text[:200])
            assert response.headers.get("content-type", "").startswith("text/html")
            assert "前端尚未构建" in response.text

        response = client.get("/api/unknown-fixture")
        assert_api_not_found(response)
