# -*- coding: utf-8 -*-
"""대시보드 접근 제어 (HTTP Basic) — 부모 app 에 미들웨어 1개로 전체 적용.

**매매 경로와 완전 분리**
    주문 발주·취소는 APScheduler 가 워커 함수를 같은 프로세스 안에서 직접
    호출한다(`run_worker_once`, `_pre_auth`, `auto_submit_all`, `sync_all` …).
    HTTP 를 타지 않으므로 이 미들웨어를 거치지 않는다. 증권사로 나가는
    아웃바운드 호출도 무관하다. 여기서 막히는 것은 브라우저·curl 등
    **외부에서 들어오는 HTTP 요청뿐**이다.

설정 (환경변수가 파일보다 우선)
    1. 환경변수  ``SUITE_USER`` / ``SUITE_PASS``
    2. 파일      ``/root/trading_suite_state/suite_auth.env``
       (``SUITE_USER=...`` / ``SUITE_PASS=...`` 줄. ``#`` 주석 허용)
       → 배포 시 보존되는 디렉터리라 apply_deploy 후에도 유지된다.

**fail-open 설계**
    비밀번호가 비어 있으면 인증을 걸지 않고 기존과 똑같이 동작한다. 설정
    누락·파일 유실로 대시보드가 잠겨 매매 상태를 못 보는 쪽이 더 위험하다고
    보고 의도적으로 택한 동작이다. 미들웨어 내부 예외도 전부 삼켜서
    (요청 통과) 접근제어가 앱을 죽이는 일이 없게 한다.
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import secrets
from pathlib import Path

logger = logging.getLogger("trading_suite.auth")

#: 배포 간 보존되는 상태 디렉터리의 자격 파일.
AUTH_ENV_FILE = "/root/trading_suite_state/suite_auth.env"

#: 인증 없이 통과시키는 경로 (기동 확인용 라이브니스 프로브).
EXEMPT_PATHS = frozenset({"/healthz"})

_REALM = "trading_suite"


def _read_env_file(path: str) -> dict[str, str]:
    """``KEY=VALUE`` 파일을 읽어 dict 로. 없거나 깨져도 예외를 내지 않는다."""
    out: dict[str, str] = {}
    try:
        p = Path(path)
        if not p.exists():
            return out
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception as e:  # 권한·인코딩·IO 무엇이든 조용히 포기
        logger.warning(f"[auth] 자격 파일 읽기 실패(인증 미적용): {type(e).__name__}: {e}")
    return out


def load_auth(env_file: str = AUTH_ENV_FILE) -> tuple[str, str]:
    """``(user, password)`` 반환. 환경변수 우선, 없으면 파일. 실패 시 ``("", "")``."""
    user = (os.getenv("SUITE_USER") or "").strip()
    pw = (os.getenv("SUITE_PASS") or "").strip()
    if not pw:
        fromfile = _read_env_file(env_file)
        user = user or fromfile.get("SUITE_USER", "").strip()
        pw = fromfile.get("SUITE_PASS", "").strip()
    return (user or "admin"), pw


def check_header(header: str, user: str, pw: str) -> bool:
    """``Authorization`` 헤더가 자격과 일치하는지. 어떤 입력에도 예외 없음."""
    if not pw:
        return True
    if not header or not header[:6].lower() == "basic ":
        return False
    try:
        raw = base64.b64decode(header[6:].strip(), validate=True)
    except (binascii.Error, ValueError):
        return False
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if ":" not in decoded:
        return False
    got_u, _, got_p = decoded.partition(":")
    # 한글 비밀번호도 쓸 수 있도록 bytes 로 비교 (compare_digest 는 비-ASCII str 에서 TypeError).
    ok_u = secrets.compare_digest(got_u.encode("utf-8"), user.encode("utf-8"))
    ok_p = secrets.compare_digest(got_p.encode("utf-8"), pw.encode("utf-8"))
    return ok_u and ok_p


def install(app, env_file: str = AUTH_ENV_FILE) -> bool:
    """``app`` 에 Basic 인증 미들웨어를 단다. 적용했으면 True.

    마운트된 sub-app(/infinite · /ddsop · /jongsa · /vr · /backtest) 의 요청도
    부모의 미들웨어 스택을 먼저 통과하므로 한 번에 전부 보호된다.
    """
    user, pw = load_auth(env_file)
    if not pw:
        logger.warning(
            "[auth] SUITE_PASS 미설정 — 대시보드가 인증 없이 공개됩니다. "
            f"({env_file} 또는 환경변수로 설정하세요)"
        )
        return False

    from starlette.responses import Response

    @app.middleware("http")
    async def _basic_auth(request, call_next):
        try:
            if request.url.path in EXEMPT_PATHS:
                return await call_next(request)
            if not check_header(request.headers.get("authorization", ""), user, pw):
                return Response(
                    content="401 Unauthorized",
                    status_code=401,
                    headers={"WWW-Authenticate": f'Basic realm="{_REALM}", charset="UTF-8"'},
                )
        except Exception as e:
            # 접근제어가 앱을 죽이지 않게 — 통과시키고 로그만 남긴다.
            logger.error(f"[auth] 미들웨어 오류(요청 통과): {type(e).__name__}: {e}")
        return await call_next(request)

    logger.info(f"[auth] 대시보드 Basic 인증 적용 (user={user}, 예외={sorted(EXEMPT_PATHS)})")
    return True
