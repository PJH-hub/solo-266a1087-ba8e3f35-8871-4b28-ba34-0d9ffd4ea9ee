from __future__ import annotations

import pytest

from app import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "logs")
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        yield test_client


def test_health_and_page(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json()["ok"] is True

    page = client.get("/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "轮转本地文件" in html
    assert "指定代号追加一行" in html
    assert "关闭旧写端" in html
    assert "凭游标续读" in html
    assert "每次最多读 <strong>100 行</strong>" in html


def test_json_api_full_rotation_flow(client):
    append = client.post(
        "/api/append",
        json={"file": "api.log", "codename": "alpha", "message": "one"},
    )
    assert append.status_code == 201
    assert append.get_json()["generation_id"] == "g1"

    rotate = client.post("/api/rotate", json={"file": "api.log"})
    assert rotate.status_code == 200
    assert rotate.get_json()["new_generation_id"] == "g2"

    new_append = client.post(
        "/api/append",
        json={"file": "api.log", "codename": "beta", "message": "new"},
    )
    assert new_append.get_json()["generation_id"] == "g2"

    old_append = client.post(
        "/api/append",
        json={"file": "api.log", "codename": "alpha", "target": "old", "message": "old"},
    )
    assert old_append.status_code == 201
    assert old_append.get_json()["generation_id"] == "g1"

    read = client.get("/api/read?file=api.log&limit=100")
    data = read.get_json()
    assert data["ok"] is True
    assert data["generation_id"] == "g1"
    assert len(data["lines"]) == 2
    assert data["waiting_for_close"] is True

    blocked = client.post("/api/rotate", json={"file": "api.log"})
    assert blocked.status_code == 409
    assert blocked.get_json()["code"] == "OLD_WRITER_OPEN"

    close = client.post("/api/close-old-writer", json={"file": "api.log"})
    assert close.status_code == 200
    assert close.get_json()["changed"] is True

    closed_append = client.post(
        "/api/append",
        json={"file": "api.log", "codename": "alpha", "target": "old"},
    )
    assert closed_append.status_code == 409
    assert closed_append.get_json()["code"] == "GENERATION_WRITER_CLOSED"

    crossed = client.get(f"/api/read?file=api.log&cursor={data['next_cursor']}")
    crossed_data = crossed.get_json()
    assert crossed_data["crossed"] is True
    assert crossed_data["generation_id"] == "g2"
    assert any("new" in line for line in crossed_data["lines"])


def test_form_endpoints_redirect(client):
    response = client.post("/append", data={"codename": "form-code"})
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location.startswith("/?")
    assert "file=app.log" in location
    assert "notice=append" in location

    state = client.get("/api/state?file=app.log").get_json()
    assert state["generations"][-1]["last_codename"] == "form-code"


def test_limit_over_100_is_clamped_by_api(client):
    for index in range(120):
        response = client.post("/api/append", json={"line": f"n{index}"})
        assert response.status_code == 201

    read = client.get("/api/read?limit=999")
    data = read.get_json()
    assert data["limit"] == 100
    assert len(data["lines"]) == 100
    assert data["limit_clamped"] is True
