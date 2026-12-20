# -*- coding: utf-8 -*-
"""Equity 시계열 스냅샷 (5 금일손익 · 11 MDD 용).

- 부모 스케줄러가 주기 호출. **KIS 미호출**: suite_metrics 가 이미 DB에서
  읽어둔 계좌·실현손익 값을 append-only JSONL 로 적재할 뿐이다.
- 누적 전(포인트<2)에는 None → 대시보드에서 "수집중" 표기.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    _KST = ZoneInfo("Asia/Seoul")
except Exception:
    _KST = None

import logging

logger = logging.getLogger(__name__)

_FILE = Path(__file__).resolve().parent / "_equity.jsonl"

#: 마지막 스냅샷 실패 사유 (진단용 — diagnose() 가 노출)
_LAST_ERR: dict = {"msg": "", "at": ""}


def _now_kst() -> datetime:
    return datetime.now(_KST) if _KST else datetime.now()


def snapshot() -> dict | None:
    """현재 계좌·전략 실현손익 1포인트 적재 (DB만 읽음)."""
    try:
        from .suite_metrics import _account, _cycles
        from .strategy_adapters import ADAPTERS
        strategies = list(ADAPTERS)
        accts = {k: _account(k) for k in strategies}
        canon, canon_ts = {}, ""
        for k in strategies:
            a = accts.get(k) or {}
            ts = str(a.get("updated_at") or "")
            if a and (canon == {} or ts > canon_ts):
                canon, canon_ts = a, ts
        realized = {}
        for k in strategies:
            cy = _cycles(k)
            realized[k] = cy.get("realized")
        # NH(VR)·토스 자산도 함께 적재 — 대시보드 '전체' 탭 총자산과 같은 범위로 그리기 위해.
        # 둘 다 캐시(vr.db 스냅샷 / core/_toss.json)만 읽는다 (증권사 API 무호출).
        nh_assets = toss_assets = 0.0
        try:
            from .suite_metrics import _nh_vr
            nh_assets = float((_nh_vr().get("account") or {}).get("total_assets") or 0)
        except Exception:
            pass
        try:
            from .suite_metrics import _toss_block
            toss_assets = float((_toss_block().get("account") or {}).get("total_assets") or 0)
        except Exception:
            pass
        kis_total = float(canon.get("tot_evlu", 0) or 0)
        pt = {
            "ts": _now_kst().isoformat(timespec="seconds"),
            "total_assets": canon.get("tot_evlu", 0),      # KIS 계좌 (기존 의미 유지)
            "nh_assets": round(nh_assets, 2),
            "toss_assets": round(toss_assets, 2),
            "combined_assets": round(kis_total + nh_assets + toss_assets, 2),
            "net_invested": canon.get("buy_amt", 0),
            "cash": canon.get("cash", 0),
            "pnl": canon.get("pnl", 0),
            "realized": realized,
        }
        with _FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(pt, ensure_ascii=False) + "\n")
        _LAST_ERR["msg"] = ""
        return pt
    except Exception as e:
        # 예전에는 조용히 None 이었다 → 스냅샷이 몇 주째 안 쌓여도 아무도 몰랐다.
        _LAST_ERR["msg"] = f"{type(e).__name__}: {e}"
        _LAST_ERR["at"] = _now_kst().isoformat(timespec="seconds")
        logger.warning(f"[equity_snapshot] 스냅샷 적재 실패: {e}")
        return None


def _load() -> list[dict]:
    if not _FILE.exists():
        return []
    out = []
    try:
        for line in _FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except Exception:
        return []
    return out


def _despike(pts: list[dict], key: str = "total_assets", thr: float = 0.25,
             nb: float = 0.10) -> list[dict]:
    """순간 글리치 스냅샷 제거 (MDD·차트 오염 방지).

    KIS 응답 순단 등으로 총자산이 한 포인트만 급락/급등했다 즉시 복귀하는 경우
    (예: 2026-06-15 16:29 $8,567 — 앞뒤 30분은 $16,898) MDD가 -49% 등으로 왜곡된다.
    앞뒤 이웃이 서로 ±nb 이내로 안정적인데 현재 포인트만 이웃 평균에서 thr 이상
    벗어나면 '일시 글리치'로 보고 제외한다. 원본 JSONL은 보존(읽기 시에만 필터).

    [2026-12-19] MDD 경로는 더 촘촘하게(thr 8% / nb 3%) 본다. 토스 계좌의
    2026-11-23 22:15 의 9,989달러 (앞뒤 11,455·11,458달러) 가 기본값 25% 문턱을 빠져나가
    MDD 를 -23.5% → -30.8% 로 부풀렸다. 이웃이 0.03% 차이로 붙어 있는데 한 점만
    12.8% 빠졌다 즉시 복귀하는 건 시세가 아니라 조회 오류다.
    """
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        try:
            prev = float(pts[i - 1].get(key) or 0)
            cur = float(pts[i].get(key) or 0)
            nxt = float(pts[i + 1].get(key) or 0)
        except Exception:
            out.append(pts[i])
            continue
        if prev > 0 and nxt > 0:
            base = (prev + nxt) / 2
            neighbors_stable = abs(prev - nxt) / max(prev, nxt) < nb
            if base > 0 and neighbors_stable and abs(cur - base) / base > thr:
                continue  # 일시 스파이크 — 제외
        out.append(pts[i])
    out.append(pts[-1])
    return out


def _cycle_realized_by_date() -> dict:
    """전략별 {YYYYMMDD: 그날 실현손익 합}. CycleHistory.end_date·profit 기반(DB만)."""
    from .strategy_adapters import ADAPTERS
    import importlib
    out = {}
    for k in ADAPTERS:
        agg = {}
        try:
            from sqlalchemy import create_engine, select
            from sqlalchemy.orm import Session
            cfg = importlib.import_module(f"strategies.{k}.config")
            models = importlib.import_module(f"strategies.{k}.models")
            CH = models.CycleHistory
            with Session(create_engine(cfg.DATABASE_URL)) as s:
                rows = s.execute(select(CH.end_date, CH.profit)).all()
            for ed, pf in rows:
                d = str(ed or "").strip()
                if len(d) == 8 and d.isdigit():
                    agg[d] = agg.get(d, 0.0) + float(pf or 0)
        except Exception:
            agg = {}
        out[k] = agg
    return out


def _cf_at(cum, iso_date):
    """iso_date(YYYY-MM-DD) 시점 누적 입금/출금 (그 날짜 이하 최신)."""
    ymd = iso_date.replace("-", "")[:8]
    dep = wdr = 0.0
    for d, cb, cs in cum:
        if d <= ymd:
            dep, wdr = cb, cs
        else:
            break
    return dep, wdr


def _estimated_daily(first_real_date):
    """싸이클 실현이력으로 일별 추정 자산곡선(현재총자산 앵커, 실현기준 · 실제 MTM 아님).

    estimated_total(d) = 현재총자산 − 총실현 + (그날까지 누적실현)
    first_real_date(YYYY-MM-DD) 이전 날짜만 추정 포인트로 채움.
    """
    try:
        from .suite_metrics import _account
        from .strategy_adapters import ADAPTERS, active_rows
    except Exception:
        return [], {}
    canon, cts = {}, ""
    for k in ADAPTERS:
        a = _account(k) or {}
        ts = str(a.get("updated_at") or "")
        if a and (canon == {} or ts > cts):
            canon, cts = a, ts
    cur_total = float(canon.get("tot_evlu", 0) or 0)
    by = _cycle_realized_by_date()
    all_days = sorted({d for k in by for d in by[k]})
    if not cur_total or not all_days:
        return [], {}
    total_realized = sum(sum(by[k].values()) for k in by)
    seeds = {}
    for k in ADAPTERS:
        try:
            seeds[k] = sum(s for _, s in active_rows(k))
        except Exception:
            seeds[k] = 0
    base = cur_total - total_realized
    pts, cum = [], {k: 0.0 for k in by}
    sret_est = {k: [] for k in by}
    for d in all_days:
        iso = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
        if first_real_date and iso >= first_real_date:
            break
        for k in by:
            cum[k] += by[k].get(d, 0.0)
        pts.append({
            "ts": iso + "T00:00:00+09:00",
            "total_assets": round(base + sum(cum.values()), 2),
            "net_invested": round(base, 2),
            "cum_pnl": round(sum(cum.values()), 2),
            "est": True,
        })
        for k in by:
            sd = seeds.get(k) or 0
            sret_est[k].append(round(cum[k] / sd * 100, 2) if sd > 0 else 0.0)
    return pts, sret_est


_BACKFILL_FILE = Path(__file__).resolve().parent / "_equity_backfill.jsonl"


def backfill_rows() -> list[dict]:
    """증권사 기록에서 역산한 과거 일별 합산 (scripts/equity_backfill.py 산출물)."""
    out = []
    try:
        if _BACKFILL_FILE.exists():
            for line in _BACKFILL_FILE.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    except Exception as e:
        pass
    return out


def series(max_points: int = 400) -> dict:
    """차트용 시계열: 실측 스냅샷만 표시 (실측 시작일부터, 사용자 요청 2026-06).

    싸이클 기반 추정 소급(점선)은 제거 — 진짜 측정값(스냅샷)만 그린다.
    (_estimated_daily 는 보존하되 미사용.)
    """
    pts = _despike(_load())
    if len(pts) > max_points:
        step = len(pts) // max_points + 1
        thinned = pts[::step] + [pts[-1]]
        # 합산(KIS+NH+토스) 기록 점은 솎아내지 않는다 — 전체 탭 그래프가 이 점들만 쓴다
        seen = {str(p.get("ts")) for p in thinned}
        for p in pts:
            if p.get("combined_assets") and str(p.get("ts")) not in seen:
                thinned.append(p)
                seen.add(str(p.get("ts")))
        thinned.sort(key=lambda p: str(p.get("ts") or ""))
        pts = thinned
    try:
        from .strategy_adapters import active_rows, ADAPTERS
        seeds = {k: 0 for k in ADAPTERS}
        for k in ADAPTERS:
            try:
                seeds[k] = sum(s for _, s in active_rows(k))
            except Exception:
                seeds[k] = 0
    except Exception:
        seeds = {}
    # 추정 소급 제거: 실측 스냅샷만
    est_pts, est_sret = [], {}
    real_pts = [{
        "ts": p.get("ts"),
        "total_assets": float(p.get("total_assets") or 0),      # KIS
        # 합산(KIS+NH+토스)은 2026-09-30 이후 적재분에만 있다 — 없는 과거 점은 None
        "combined_assets": (float(p["combined_assets"]) if p.get("combined_assets") else None),
        "nh_assets": (float(p["nh_assets"]) if p.get("nh_assets") else None),
        "toss_assets": (float(p["toss_assets"]) if p.get("toss_assets") else None),
        "net_invested": float(p.get("net_invested") or 0),
        "cum_pnl": float(p.get("pnl") or 0),
        # 합산에 들어간 계좌 (K=KIS, N=NH, T=토스) — 화면에서 '합산 시작 지점'을 표시하는 데 쓴다
        "has": "K" + ("N" if p.get("nh_assets") else "") + ("T" if p.get("toss_assets") else ""),
        "est": False,
    } for p in pts]
    keys = set(est_sret.keys())
    for p in pts:
        keys |= set((p.get("realized") or {}).keys())
    sret = {}
    for k in keys:
        b = seeds.get(k) or 0
        arr = list(est_sret.get(k, []))
        for p in pts:
            rv = float((p.get("realized") or {}).get(k) or 0)
            arr.append(round(rv / b * 100, 2) if b > 0 else 0.0)
        sret[k] = arr
    points = est_pts + real_pts
    # ── 과거 합산 복원분 병합: 실측이 없는 날짜만 채운다.
    #
    # [2026-12-20 수정] 예전에는 오늘 이전의 실측 combined 를 전부 None 으로 지우고
    # 복원값으로 갈아끼웠다. 그런데 복원분은 NH 가 없어(has='K' 또는 'KT') $21k~$54k 인데
    # 실측은 KNT 라 $270k~$201k 다. 그래서 전체 탭 그래프가 바닥에 깔렸다가 오늘
    # +270% 수직으로 치솟았다. 2026-09-30 부터 82일치 KNT 실측이 멀쩡히 있는데
    # 그걸 버리고 NH 빠진 복원값을 그리고 있었던 것.
    # 이제 실측이 있는 날짜는 실측을 쓰고, 복원분은 빈 날짜에만 넣는다.
    try:
        today = _now_kst().strftime("%Y%m%d")
        real_days = {str(p.get("ts") or "")[:10].replace("-", "")
                     for p in points if p.get("combined_assets")}
        bf = [r for r in backfill_rows()
              if str(r.get("date") or "") < today and r.get("combined")
              and str(r.get("date")) not in real_days]
        if bf:
            merged = [{
                "ts": f"{r['date'][:4]}-{r['date'][4:6]}-{r['date'][6:]}T23:59:59",
                "total_assets": float(r.get("kis") or 0),
                "combined_assets": float(r["combined"]),
                "combined_est": True,                     # 복원 구간 표시
                "has": r.get("has", ""),
                "nh_assets": (float(r["nh"]) if r.get("nh") else None),
                "toss_assets": (float(r["toss"]) if r.get("toss") else None),
                "net_invested": 0.0, "cum_pnl": 0.0, "est": False,
            } for r in bf]
            points = sorted(points + merged, key=lambda p: str(p.get("ts") or ""))
    except Exception as e:
        pass
    # 실제 현금 입출금 원장(사용자 기록)의 일자별 누적값 부착
    try:
        from .cashflow_ledger import cumulative_by_date
        cum = cumulative_by_date()
    except Exception:
        cum = []
    if cum:
        for pt in points:
            dep, wdr = _cf_at(cum, str(pt.get("ts", ""))[:10])
            pt["deposit"] = dep
            pt["withdraw"] = wdr
    return {"points": points, "strategy_return": sret,
            "collecting": len(points) < 2, "has_estimate": bool(est_pts),
            "has_cashflow": bool(cum)}


def _mdd(series: list[float]) -> float | None:
    """최대낙폭(%) — peak 대비 최대 하락. 데이터 부족/peak<=0 시 None.

    **자산 곡선(항상 양수)에만 쓸 것.** 손익 곡선처럼 0을 넘나드는 계열을 넣으면
    낙폭이 -100% 를 넘는 무의미한 값이 나온다 (2026-12-19 교정 전 종사종팔 -147.36%).
    방어적으로 -100% 아래로는 내려가지 않게 자른다.
    """
    if len(series) < 2:
        return None
    peak = series[0]
    worst = 0.0
    seen = False
    for v in series:
        if v > peak:
            peak = v
        if peak > 0:
            seen = True
            dd = (v - peak) / peak * 100.0
            if dd < worst:
                worst = dd
    if not seen:
        return None
    return round(max(worst, -100.0), 2)


def mdd_by_strategy() -> dict:
    """전략별 MDD(%) — (투입원금 + 누적실현손익) 자산곡선 기준.

    [2026-12-19 교정] 이전에는 '누적 실현손익' 곡선을 그대로 _mdd 에 넣었다.
    손익 곡선은 음수가 될 수 있고 0을 넘나들어, peak 가 작을 때 낙폭이
    -100% 를 훌쩍 넘었다 (종사종팔 -147.36%). 낙폭은 자산 곡선에서만 뜻이
    있으므로 투입원금을 더해 자산 곡선으로 만든 뒤 계산한다.

    곡선은 _equity.jsonl 이 아니라 체결 원장에서 매번 다시 만든다. 스냅샷에는
    옛 계산법(CycleHistory)으로 적재된 값이 섞여 있어 교정 시점에 가짜 절벽이
    생기기 때문이다. 미실현은 과거 시점 값을 복원할 수 없어 빠진다(실현 기준).
    """
    from .strategy_adapters import ADAPTERS
    from .suite_metrics import realized_series, _invested
    res: dict = {}
    for k in ADAPTERS:
        try:
            ser = realized_series(k)
            if len(ser) < 2:
                res[k] = None
                continue
            base = _invested(k)
            if base <= 0:                       # 원금을 모르면 낙폭률을 낼 수 없다
                res[k] = None
                continue
            res[k] = _mdd([base + v for _, v in ser])
        except Exception as e:
            logger.warning(f"[equity_snapshot] mdd({k}) 실패: {type(e).__name__}: {e}")
            res[k] = None
    return res


def account_mdd() -> float | None:
    """공용계좌(KIS) 총평가자산 곡선 기준 MDD(%). 글리치 스냅샷 제거 후 계산."""
    return _asset_mdd("total_assets")


def _asset_mdd(key: str) -> float | None:
    """스냅샷의 자산 계열 하나로 MDD(%) 산출. 0 이하 포인트는 '아직 미집계'로 보고 뺀다.

    [주의] 입출금은 보정하지 않는다 — 입금 직후 고점이 잡히거나 출금이 낙폭으로
    보일 수 있다. _cashflow.json 의 입출금 기록이 계좌 단위로 구분돼 있지 않아
    계좌별 보정이 불가능하다. 화면에 '입출금 미보정'으로 표기한다.
    """
    pts = _despike(_load(), key=key, thr=0.08, nb=0.03)
    ser = [float(p.get(key) or 0) for p in pts if float(p.get(key) or 0) > 0]
    return _mdd(ser)


def nh_mdd() -> float | None:
    """NH(VR) 계좌 총자산 곡선 MDD(%)."""
    return _asset_mdd("nh_assets")


def toss_mdd() -> float | None:
    """토스 계좌 총자산 곡선 MDD(%)."""
    return _asset_mdd("toss_assets")


def combined_mdd() -> float | None:
    """KIS+NH+토스 합산자산 곡선 MDD(%). 셋이 함께 적재된 구간만 값이 있다."""
    return _asset_mdd("combined_assets")


def diagnose(recent_days: int = 14) -> dict:
    """자산추이 차트가 직선/빈 화면으로 보일 때 원인을 바로 가르는 진단.

    차트는 '하루 1포인트(그날 마지막 스냅샷)'로 그린다. 그래서 직선은 셋 중 하나다.
      (a) 날짜가 2~3일치뿐  → 점을 이을 게 없어 직선으로 보인다
      (b) 날짜별 값이 전부 같다 → 계좌요약(tot_asst_amt)이 갱신되지 않고 있다
      (c) 값이 0  → tot_evlu 를 못 읽고 있다
    읽기 전용이며 매매·주문에 전혀 관여하지 않는다.
    """
    raw = _load()
    pts = _despike(raw)
    by_day: dict = {}
    for p in pts:
        d = str(p.get("ts") or "")[:10]
        if not d:
            continue
        try:
            v = float(p.get("total_assets") or 0)
        except (TypeError, ValueError):
            v = 0.0
        e = by_day.setdefault(d, {"n": 0, "min": v, "max": v, "last": v})
        e["n"] += 1
        e["min"] = min(e["min"], v)
        e["max"] = max(e["max"], v)
        e["last"] = v
    days = sorted(by_day)
    lasts = [by_day[d]["last"] for d in days]
    distinct = len({round(v, 2) for v in lasts})
    zeros = sum(1 for v in lasts if v == 0)

    if not days:
        verdict = "스냅샷이 한 건도 없음 — 적재 자체가 안 되고 있다"
    elif len(days) < 2:
        verdict = f"날짜가 {len(days)}일치뿐 — 이을 점이 없다 (차트는 하루 1포인트)"
    elif zeros == len(days):
        verdict = "총자산이 전부 0 — 계좌요약(tot_asst_amt)을 못 읽고 있다"
    elif distinct == 1:
        verdict = (f"{len(days)}일 전부 같은 값(${lasts[-1]:,.2f}) — "
                   "계좌요약이 갱신되지 않아 같은 숫자가 반복 적재되고 있다")
    elif len(days) < 4:
        verdict = f"날짜 {len(days)}일치 — 점이 적어 직선처럼 보일 수 있다"
    else:
        rng = max(lasts) - min(lasts)
        base = max(lasts) or 1
        verdict = (f"{len(days)}일 / 서로 다른 값 {distinct}개 / 최대-최소 ${rng:,.2f} "
                   f"({rng / base * 100:.2f}%) — 데이터는 변하고 있다")

    return {
        "verdict": verdict,
        "file": str(_FILE),
        "exists": _FILE.exists(),
        "bytes": _FILE.stat().st_size if _FILE.exists() else 0,
        "raw_points": len(raw),
        "after_despike": len(pts),
        "days": len(days),
        "first_ts": (raw[0].get("ts") if raw else None),
        "last_ts": (raw[-1].get("ts") if raw else None),
        "daily_distinct_values": distinct,
        "zero_days": zeros,
        "last_snapshot_error": _LAST_ERR.get("msg") or None,
        "last_snapshot_error_at": _LAST_ERR.get("at") or None,
        "recent": [{"date": d, **by_day[d]} for d in days[-recent_days:]],
    }
