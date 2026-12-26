# -*- coding: utf-8 -*-
"""core.auth — 대시보드 Basic 인증 미들웨어 검증.

핵심 확인 사항
  1. SUITE_PASS 미설정 시 fail-open (기존 동작 그대로)
  2. 설정 시 전 경로 401, 올바른 자격만 통과
  3. **마운트된 sub-app 도 부모 미들웨어로 함께 보호**  ← 설계의 근거
  4. /healthz 는 인증 예외
  5. 어떤 망가진 헤더에도 500 이 아닌 401
"""
import base64
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import check_header, install, load_auth


def _b(user: str, pw: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pw}".encode("utf-8")).decode()
    return {"Authorization": f"Basic {tok}"}


def _make_app(tmp_path, user="admin", pw="s3cret", write_file=True):
    """부모 app + 마운트된 sub-app 구성 (운영과 동일한 모양)."""
    sub = FastAPI()

    @sub.get("/dashboard")
    def _sub_dash():
        return {"sub": True}

    @sub.post("/api/kill_switch")
    def _sub_kill():
        return {"killed": True}

    app = FastAPI()
    app.mount("/infinite", sub)

    @app.get("/")
    def _root():
        return {"root": True}

    @app.get("/healthz")
    def _hz():
        return {"ok": True}

    f = tmp_path / "suite_auth.env"
    if write_file:
        f.write_text(f"SUITE_USER={user}\nSUITE_PASS={pw}\n", encoding="utf-8")
    enabled = install(app, env_file=str(f))
    return app, enabled


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("SUITE_USER", raising=False)
    monkeypatch.delenv("SUITE_PASS", raising=False)


# ---------------------------------------------------------------- fail-open
def test_no_password_is_fail_open(tmp_path):
    """비밀번호가 없으면 미들웨어를 아예 달지 않는다 = 기존 동작."""
    app, enabled = _make_app(tmp_path, write_file=False)
    assert enabled is False
    c = TestClient(app)
    assert c.get("/").status_code == 200
    assert c.get("/infinite/dashboard").status_code == 200


def test_empty_password_in_file_is_fail_open(tmp_path):
    f = tmp_path / "suite_auth.env"
    f.write_text("SUITE_USER=admin\nSUITE_PASS=\n", encoding="utf-8")
    app = FastAPI()

    @app.get("/")
    def _r():
        return {"ok": 1}

    assert install(app, env_file=str(f)) is False
    assert TestClient(app).get("/").status_code == 200


# ------------------------------------------------------------- 인증 동작
def test_blocks_without_credentials(tmp_path):
    app, enabled = _make_app(tmp_path)
    assert enabled is True
    r = TestClient(app).get("/")
    assert r.status_code == 401
    assert "Basic" in r.headers.get("www-authenticate", "")


def test_allows_with_correct_credentials(tmp_path):
    app, _ = _make_app(tmp_path)
    r = TestClient(app).get("/", headers=_b("admin", "s3cret"))
    assert r.status_code == 200
    assert r.json() == {"root": True}


@pytest.mark.parametrize("user,pw", [
    ("admin", "wrong"), ("wrong", "s3cret"), ("", ""), ("admin", ""),
])
def test_rejects_wrong_credentials(tmp_path, user, pw):
    app, _ = _make_app(tmp_path)
    assert TestClient(app).get("/", headers=_b(user, pw)).status_code == 401


# -------------------------------------- 마운트된 sub-app 도 보호되는가 (핵심)
def test_mounted_subapp_is_protected(tmp_path):
    app, _ = _make_app(tmp_path)
    c = TestClient(app)
    assert c.get("/infinite/dashboard").status_code == 401
    assert c.post("/infinite/api/kill_switch").status_code == 401


def test_mounted_subapp_passes_with_credentials(tmp_path):
    app, _ = _make_app(tmp_path)
    c = TestClient(app)
    h = _b("admin", "s3cret")
    assert c.get("/infinite/dashboard", headers=h).json() == {"sub": True}
    assert c.post("/infinite/api/kill_switch", headers=h).json() == {"killed": True}


def test_unknown_path_also_401_not_404(tmp_path):
    """경로 존재 여부를 인증 전에 노출하지 않는다."""
    app, _ = _make_app(tmp_path)
    assert TestClient(app).get("/nope/nope").status_code == 401


# ------------------------------------------------------------- 예외 경로
def test_healthz_is_exempt(tmp_path):
    app, _ = _make_app(tmp_path)
    r = TestClient(app).get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


# ------------------------------------------- 망가진 헤더에 500 이 나지 않는가
@pytest.mark.parametrize("hdr", [
    "", "Basic", "Basic ", "Bearer abc", "Basic !!!not-base64!!!",
    "Basic " + base64.b64encode(b"no-colon-here").decode(),
    "Basic " + base64.b64encode(b"\xff\xfe\xfd").decode(),   # UTF-8 아님
    "Basic " + base64.b64encode("관리자:비번".encode()).decode(),
    "Basic YWRtaW46", "basic " + base64.b64encode(b"admin:s3cret").decode(),
])
def test_malformed_headers_never_500(tmp_path, hdr):
    app, _ = _make_app(tmp_path)
    r = TestClient(app).get("/", headers={"Authorization": hdr})
    assert r.status_code in (200, 401), r.status_code
    # 소문자 scheme 은 허용해야 하므로 그것만 200
    if hdr.startswith("basic "):
        assert r.status_code == 200


def test_check_header_pure_function():
    ok = "Basic " + base64.b64encode(b"u:p").decode()
    assert check_header(ok, "u", "p") is True
    assert check_header(ok, "u", "x") is False
    assert check_header("", "u", "p") is False
    # 비밀번호가 비면 무조건 통과 (fail-open)
    assert check_header("", "u", "") is True


def test_non_ascii_password(tmp_path):
    """한글 비밀번호도 TypeError 없이 비교된다."""
    app, enabled = _make_app(tmp_path, user="관리자", pw="비밀번호123")
    assert enabled is True
    c = TestClient(app)
    assert c.get("/").status_code == 401
    assert c.get("/", headers=_b("관리자", "비밀번호123")).status_code == 200


# ----------------------------------------------------------- 설정 로딩
def test_env_var_wins_over_file(tmp_path, monkeypatch):
    f = tmp_path / "suite_auth.env"
    f.write_text("SUITE_USER=fileuser\nSUITE_PASS=filepass\n", encoding="utf-8")
    monkeypatch.setenv("SUITE_USER", "envuser")
    monkeypatch.setenv("SUITE_PASS", "envpass")
    assert load_auth(str(f)) == ("envuser", "envpass")


def test_file_used_when_env_absent(tmp_path):
    f = tmp_path / "suite_auth.env"
    f.write_text("# 주석\nSUITE_USER=\"quoted\"\nSUITE_PASS='pw'\n\n", encoding="utf-8")
    assert load_auth(str(f)) == ("quoted", "pw")


def test_missing_file_is_silent(tmp_path):
    assert load_auth(str(tmp_path / "nope.env")) == ("admin", "")


def test_default_user_is_admin(tmp_path):
    f = tmp_path / "suite_auth.env"
    f.write_text("SUITE_PASS=onlypass\n", encoding="utf-8")
    assert load_auth(str(f)) == ("admin", "onlypass")


def test_install_never_raises_on_bad_file(tmp_path):
    """읽을 수 없는 경로를 줘도 예외 없이 fail-open."""
    app = FastAPI()
    assert install(app, env_file=str(tmp_path)) is False  # 디렉터리를 넘김
