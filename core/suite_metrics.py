# -*- coding: utf-8 -*-
"""통합 대시보드 15개 지표 집계 (읽기 전용).

원칙
- 신규 KIS 호출 0: 이미 워커가 동기화해 둔 DB 값만 읽는다(단일계좌 레이트리밋·레인 보호).
- 트레이딩 코어 무수정: 각 전략의 검증된 settings_store / 모델만 read.
- 단일 공용 계좌(69567573): 계좌지표는 가장 최신 스냅샷 1개만 사용(중복 합산 금지).
  전략지표(수익률·누적손익·보유)는 각 전략 CycleHistory/상태로 귀속.
- 5 금일손익 · 11 MDD 는 equity_snapshot 시계열에서 파생(누적 전까지 None).
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

from .strategy_adapters import ADAPTERS, DISPLAY_NAMES

logger = logging.getLogger("trading_suite.metrics")

# 편도 매매수수료율 — 실현손익에서 차감한다. 환경변수로 교체 가능.
# KIS 해외주식 온라인 기본 0.25% 기준. 실제 적용요율이 다르면 SUITE_FEE_RATE 로 넣는다.
try:
    FEE_RATE = float(os.getenv("SUITE_FEE_RATE", "0.0025"))
except Exception:
    FEE_RATE = 0.0025

# 전략별 모듈 경로 (settings_store/config/models 재사용)
_PKG = {k: f"strategies.{k}" for k in ADAPTERS}


def _imp(strategy: str, mod: str):
    import importlib
    return importlib.import_module(f"{_PKG[strategy]}.{mod}")


def _account(strategy: str) -> dict:
    """검증된 settings_store.get_account_summary 재사용 (전체 공용계좌 스냅샷)."""
    try:
        cfg = _imp(strategy, "config")
        ss = _imp(strategy, "settings_store")
        a = ss.get_account_summary(cfg.DATABASE_URL) or {}
    except Exception:
        a = {}
    if not a:
        return {}
    return {
        "tot_evlu": float(a.get("tot_asst_amt", a.get("tot_evlu", 0)) or 0),
        "stock_evlu": float(a.get("stock_evlu", 0) or 0),
        "cash": float(a.get("cash", 0) or 0),
        "buy_amt": float(a.get("buy_amt", 0) or 0),
        "pnl": float(a.get("pnl", 0) or 0),
        "pnl_rt": float(a.get("pnl_rt", 0) or 0),
        "exrt": float(a.get("exrt", 0) or 0),
        "updated_at": a.get("updated_at"),
    }


def _engine(strategy: str):
    """조회 전용 엔진. 워커가 동기화로 DB를 점유해도 락 대기(15초)로 버틴다.

    [2026-08 수정] 기본 timeout(5초)에서 'database is locked' 예외가 나면 상위
    except 가 이를 삼켜 원금·손익이 0/None 으로 표시되는 문제가 있었다.
    """
    from sqlalchemy import create_engine, event
    cfg = _imp(strategy, "config")
    eng = create_engine(cfg.DATABASE_URL, connect_args={"timeout": 15})

    @event.listens_for(eng, "connect")
    def _pragma(dbapi_con, _rec):          # 읽기 지연 최소화 (쓰기는 워커가 담당)
        try:
            cur = dbapi_con.cursor()
            cur.execute("PRAGMA busy_timeout=15000")
            cur.execute("PRAGMA journal_mode=WAL")   # 읽기-쓰기 동시성 확보
            cur.close()
        except Exception:
            pass

    return eng


def _invested(strategy: str) -> float:
    """전략 투입금액 = 활성 종목 per-ticker 시드 합 (KIS 무호출)."""
    try:
        from .strategy_adapters import active_rows
        return round(sum(seed for _, seed in active_rows(strategy)), 2)
    except Exception:
        return 0.0


def _trade_rows(strategy: str) -> list[dict]:
    """원시 체결 전량 (ticker, cyc, trade_date, side, price, qty, amount).

    전략별 trades 스키마 차이를 흡수한다:
      - ddsop/jongsa : trades.ticker, trades.cycle_number 보유
      - infinite     : portfolio_id 만 있어 portfolios 조인으로 ticker 획득, 싸이클 컬럼 없음
    """
    from sqlalchemy import text
    with _engine(strategy).connect() as con:
        cols = {str(r[1]) for r in con.execute(text("PRAGMA table_info(trades)"))}
        has_tk, has_cy = "ticker" in cols, "cycle_number" in cols
        tk = "t.ticker" if has_tk else "p.ticker"
        cy = "t.cycle_number" if has_cy else "NULL"
        join = "" if has_tk else " JOIN portfolios p ON p.id = t.portfolio_id"
        sql = (f"SELECT {tk} AS ticker, {cy} AS cyc, t.trade_date AS trade_date, "
               f"t.side AS side, t.price AS price, t.qty AS qty, t.amount AS amount "
               f"FROM trades t{join} ORDER BY t.trade_date, t.id")
        return [dict(r._mapping) for r in con.execute(text(sql))]


def _realized_mavg(strategy: str, fee_rate: float = FEE_RATE) -> dict:
    """원시 체결 → 이동평균법 실현손익 (수수료 차감).

    [2026-12-19] CycleHistory.profit 을 쓰지 않는 이유
      ddsop/jongsa worker 의 싸이클 종료 처리는 매도건마다 '그 트렌치의 직전 매수'를
      원가로 잡는다(matching_buy, trade_date 내림차순 1건). 한 싸이클에서 트렌치가
      여러 번 회전하면 항상 최근의 싼 매수가 매칭돼, 물려 있는 원가를 빼먹고
      스윙 차익만 쌓인다 → 하락장에서도 승률 96%·플러스 손익으로 표시됐다.
      (실측 2026-12-19: 떨사오팔 CycleHistory +$1,781 vs 실제 -$3,830)
      이동평균법으로 다시 계산하면 잔여 평단이 KIS 매입단가와 소수점 4자리까지
      일치한다 — 계좌와 정합이 맞는 쪽이 이것이다.

    수수료: 청산된 왕복에만 부과한다. (매도금액 + 매도분 매수원가) × 편도요율.
      보유분의 매수수수료는 미실현(KIS 평가손익이 이미 예상수수료 차감 순액)에 맡긴다.
    """
    rows = _trade_rows(strategy)
    pos: dict[str, list[float]] = {}          # ticker -> [qty, cost]
    per_cycle: dict[tuple, float] = {}        # (ticker, cyc) -> 실현손익(수수료 차감)
    gross = fees = 0.0
    sells = 0
    for r in rows:
        tkr = str(r.get("ticker") or "").upper()
        if not tkr:
            continue
        q = float(r.get("qty") or 0)
        amt = float(r.get("amount") or 0)
        if q <= 0:
            continue
        st = pos.setdefault(tkr, [0.0, 0.0])
        if str(r.get("side") or "").lower() == "buy":
            st[0] += q
            st[1] += amt
            continue
        # 매도: 직전까지의 이동평균 원가로 실현손익 확정
        avg = (st[1] / st[0]) if st[0] > 0 else 0.0
        basis = avg * min(q, st[0]) if st[0] > 0 else 0.0
        fee = (amt + basis) * fee_rate
        pnl = amt - basis - fee
        gross += amt - basis
        fees += fee
        sells += 1
        st[1] = max(0.0, st[1] - basis)
        st[0] = max(0.0, st[0] - q)
        key = (tkr, r.get("cyc"))
        per_cycle[key] = per_cycle.get(key, 0.0) + pnl
    open_pos = {t: {"qty": round(v[0], 4), "cost": round(v[1], 2),
                    "avg": round(v[1] / v[0], 4) if v[0] > 0 else 0.0}
                for t, v in pos.items() if v[0] > 0}
    # 싸이클 컬럼이 없는 전략(infinite)은 싸이클 단위 승률을 낼 수 없다
    cyc_known = [v for (t, c), v in per_cycle.items() if c is not None]
    return {"realized": round(gross - fees, 2), "gross": round(gross, 2),
            "fees": round(fees, 2), "sells": sells, "open": open_pos,
            "cycle_pnl": cyc_known, "fee_rate": fee_rate}


def realized_series(strategy: str, fee_rate: float = FEE_RATE) -> list[tuple[str, float]]:
    """일자별 누적 실현손익 곡선 [(YYYYMMDD, 누적손익), ...] — MDD 산출용.

    _realized_mavg 와 같은 이동평균 계산을 날짜별로 누적만 남긴 것.
    매수만 있었던 날도 직전 누적값으로 기록해 곡선이 끊기지 않게 한다.
    _equity.jsonl 과 달리 체결 원장에서 매번 다시 만들므로, 과거에 적재된
    옛 계산법 값에 오염되지 않는다.
    """
    pos: dict[str, list[float]] = {}
    cum = 0.0
    out: dict[str, float] = {}
    try:
        rows = _trade_rows(strategy)
    except Exception as e:
        logger.warning(f"[metrics] realized_series({strategy}) 실패: {type(e).__name__}: {e}")
        return []
    for r in rows:
        tkr = str(r.get("ticker") or "").upper()
        day = str(r.get("trade_date") or "")
        q = float(r.get("qty") or 0)
        amt = float(r.get("amount") or 0)
        if not tkr or not day or q <= 0:
            continue
        st = pos.setdefault(tkr, [0.0, 0.0])
        if str(r.get("side") or "").lower() == "buy":
            st[0] += q
            st[1] += amt
        else:
            avg = (st[1] / st[0]) if st[0] > 0 else 0.0
            basis = avg * min(q, st[0]) if st[0] > 0 else 0.0
            cum += amt - basis - (amt + basis) * fee_rate
            st[1] = max(0.0, st[1] - basis)
            st[0] = max(0.0, st[0] - q)
        out[day] = round(cum, 2)
    return sorted(out.items())


def _unrealized_map() -> dict:
    """전략별 미실현 평가손익 = KIS 잔고 캐시의 종목 평가손익 합 (KIS 무호출).

    KIS frcr_evlu_pfls_amt 는 예상 수수료·제세금이 차감된 순액이라 그대로 더한다.
    """
    out: dict[str, dict] = {}
    try:
        from .holdings_cache import load
        from .ticker_registry import find_owner
        for it in (load().get("items") or []):
            owner = find_owner(str(it.get("ticker") or ""))
            if not owner:
                continue
            d = out.setdefault(owner, {"pnl": 0.0, "eval": 0.0, "cost": 0.0})
            d["pnl"] += float(it.get("pnl") or 0)
            d["eval"] += float(it.get("eval_amt") or 0)
            d["cost"] += float(it.get("buy_amt") or 0)
    except Exception as e:
        logger.warning(f"[metrics] _unrealized_map 실패: {type(e).__name__}: {e}")
    return {k: {x: round(y, 2) for x, y in v.items()} for k, v in out.items()}


def _cycles(strategy: str, unreal: dict | None = None) -> dict:
    """전략 손익: 실현(이동평균·수수료차감) + 미실현 = 총손익, 원금 대비 수익률."""
    inv = _invested(strategy)
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        models = _imp(strategy, "models")
        CH = models.CycleHistory
        with Session(_engine(strategy)) as s:
            ch = s.execute(select(CH.profit, CH.total_buy_amount)).all()
        mv = _realized_mavg(strategy)
        realized = mv["realized"]
        u = unreal or {}
        unreal_pnl = float(u.get("pnl") or 0.0)
        total = round(realized + unreal_pnl, 2)
        base = inv if inv > 0 else sum(float(b or 0) for _, b in ch)
        pct = (lambda v: round(v / base * 100, 2) if base > 0 else 0.0)
        # 승률: 재계산된 싸이클별 실현손익 기준. 싸이클 컬럼이 없으면 CycleHistory 폴백.
        cp = mv["cycle_pnl"]
        if cp:
            win_rate = round(sum(1 for v in cp if v > 0) / len(cp) * 100, 1)
            cycles = len(cp)
        else:
            cycles = len(ch)
            wins = sum(1 for p, _ in ch if float(p or 0) > 0)
            win_rate = round(wins / cycles * 100, 1) if cycles else None
        return {"realized": realized, "realized_pct": pct(realized),
                "unrealized": round(unreal_pnl, 2), "unrealized_pct": pct(unreal_pnl),
                "total_pnl": total, "realized_pct_legacy": None,
                "realized_gross": mv["gross"], "fees": mv["fees"],
                "fee_rate": mv["fee_rate"], "sells": mv["sells"],
                "realized_pct_total": pct(total),
                "ch_profit": round(sum(float(p or 0) for p, _ in ch), 2),
                "cycles": cycles, "win_rate": win_rate, "invested": inv, "ok": True}
    except Exception as e:
        # 조용히 0/None 으로 표시되면 원인 파악이 어렵다 — 로그로 남기고 ok=False 표시
        logger.warning(f"[metrics] _cycles({strategy}) 실패: {type(e).__name__}: {e}")
        return {"realized": None, "realized_pct": None, "unrealized": None,
                "unrealized_pct": None, "total_pnl": None, "realized_pct_total": None,
                "realized_gross": None, "fees": None, "fee_rate": FEE_RATE, "sells": 0,
                "ch_profit": None, "cycles": 0,
                "win_rate": None, "invested": inv, "ok": False}


def _holdings(strategy: str) -> dict:
    """전략별 보유종목 수 + 종목별 (수량·평단·매입원가). 현재가 미사용(KIS 무호출)."""
    items: list[dict] = []
    try:
        from sqlalchemy import select, func
        from sqlalchemy.orm import Session
        models = _imp(strategy, "models")
        with Session(_engine(strategy)) as s:
            if strategy == "infinite" or hasattr(models, "PortfolioState"):
                P, PS = models.Portfolio, models.PortfolioState
                pfs = s.scalars(select(P).where(P.is_active == True)).all()
                for p in pfs:
                    st = s.scalars(
                        select(PS).where(PS.portfolio_id == p.id)
                        .order_by(PS.synced_at.desc()).limit(1)
                    ).first()
                    qty = int(getattr(st, "qty", 0) or 0) if st else 0
                    if qty > 0:
                        avg = float(getattr(st, "avg_price", 0) or 0)
                        items.append({"ticker": p.ticker, "qty": qty,
                                      "avg_price": round(avg, 4),
                                      "cost": round(avg * qty, 2)})
            else:  # ddsop: Tranche BOUGHT 집계
                Tk, Tr = models.Ticker, models.Tranche
                TS = models.TrancheStatus
                bought = TS.BOUGHT.value if hasattr(TS, "BOUGHT") else "BOUGHT"
                tickers = s.scalars(select(Tk).where(Tk.is_active == True)).all()
                for tk in tickers:
                    trs = s.scalars(
                        select(Tr).where(Tr.ticker_id == tk.id,
                                         Tr.status == bought)
                    ).all()
                    qty = sum(int(t.qty or 0) for t in trs)
                    if qty > 0:
                        cost = sum(float(t.avg_price or 0) * int(t.qty or 0) for t in trs)
                        items.append({"ticker": tk.ticker, "qty": qty,
                                      "avg_price": round(cost / qty, 4) if qty else 0,
                                      "cost": round(cost, 2)})
    except Exception:
        pass
    return {"count": len(items), "items": items}


def _recent_trades(strategy: str, n: int = 12) -> list[dict]:
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        models = _imp(strategy, "models")
        T = models.Trade
        with Session(_engine(strategy)) as s:
            rows = s.scalars(select(T).order_by(T.id.desc()).limit(n)).all()
            # 무한매수법은 Trade에 ticker 컬럼이 없고 portfolio_id만 있음 → Portfolio에서 매핑
            pf_ticker_map: dict = {}
            if rows and not getattr(rows[0], "ticker", None) and hasattr(rows[0], "portfolio_id"):
                P = getattr(models, "Portfolio", None)
                if P is not None:
                    pids = {getattr(r, "portfolio_id", None) for r in rows
                            if getattr(r, "portfolio_id", None) is not None}
                    if pids:
                        for pid, tkr in s.execute(
                            select(P.id, P.ticker).where(P.id.in_(pids))
                        ).all():
                            pf_ticker_map[pid] = tkr
        out = []
        for t in rows:
            ticker = getattr(t, "ticker", "") or pf_ticker_map.get(
                getattr(t, "portfolio_id", None), ""
            )
            out.append({
                "strategy": strategy,
                "display_name": DISPLAY_NAMES.get(strategy, strategy),
                "trade_date": getattr(t, "trade_date", ""),
                "ticker": ticker,
                "side": getattr(t, "side", ""),
                "order_type": getattr(t, "order_type", ""),
                "price": float(getattr(t, "price", 0) or 0),
                "qty": int(getattr(t, "qty", 0) or 0),
                "amount": float(getattr(t, "amount", 0) or 0),
            })
        return out
    except Exception:
        return []


def _safe_mdd(fn_name: str) -> float | None:
    """equity_snapshot 의 MDD 함수를 이름으로 호출 (실패해도 화면은 살아야 한다)."""
    try:
        from . import equity_snapshot as ES
        return getattr(ES, fn_name)()
    except Exception as e:
        logger.warning(f"[metrics] {fn_name} 실패: {type(e).__name__}: {e}")
        return None


def _vr_mdd() -> dict:
    """VR 기수별 MDD(%) — weekly_history 의 (평가금 + Pool) 자산곡선 기준.

    VR 은 KIS 전략처럼 '청산 싸이클'이 없어 실현손익 곡선을 만들 수 없다. 대신
    주기마다 적재되는 weekly_history(eval_amt, pool_start)가 곧 자산 곡선이다.
    주기가 2주라 포인트가 성기고(기수당 10여 개), pool_start 는 모델 Pool 이라
    실제 예수금과 차이가 있다 — 추세 파악용이지 정밀값이 아니다.
    """
    out: dict = {}
    try:
        from strategies.vr import models as VM
        from .equity_snapshot import _mdd
        for g in VM.all_gisu():
            gid = g["id"]
            try:
                rows = VM.weekly_rows(gid) if hasattr(VM, "weekly_rows") else VM.weekly_history(gid)
            except Exception:
                rows = []
            mult = max(1, int(g.get("mult") or 1))
            ser = []
            for r in sorted(rows, key=lambda x: int(x.get("week_no") or 0)):
                ev, pool = r.get("eval_amt"), r.get("pool_start")
                if ev is None or pool is None:
                    continue                      # 진행중 주기 = 아직 확정 전
                ser.append((float(ev) + float(pool)) * mult)
            out[f"vr:{gid}"] = _mdd(ser) if len(ser) >= 2 else None
    except Exception as e:
        logger.warning(f"[metrics] _vr_mdd 실패: {type(e).__name__}: {e}")
    return out


def _cash_breakdown(kis: dict, nh: dict, toss: dict) -> list:
    """현금 분포 — **계좌 단위**로만 쪼갠다.

    [왜 전략별이 아닌가] KIS(한국투자) 는 무한매수법·떨사오팔·종사종팔이
    계좌 하나(공용)를 같이 쓴다. 예수금은 전략에 꼬리표가 붙어 들어오지 않으므로
    '전략별 현금'은 원장에 존재하지 않는 값이다. 원금 비율로 안분하면 숫자는
    나오지만 근거가 없어 넣지 않는다. NH 는 기수마다 계좌가 따로라 분리된다.
    """
    out = []

    def row(key, label, cash, assets, note=""):
        a = float(assets or 0)
        c = float(cash or 0)
        out.append({"key": key, "label": label, "cash": round(c, 2),
                    "assets": round(a, 2), "stock": round(a - c, 2),
                    "ratio": round(c / a * 100, 2) if a > 0 else None, "note": note})

    row("kis", "한국투자 (공용)", kis.get("cash"), kis.get("total_assets"),
        "무한매수법·떨사오팔·종사종팔 공용 — 전략별 분리 불가")
    for a in (nh.get("accounts") or []):
        gid = str(a.get("gisu") or "")
        snap = a.get("cash_usd")
        row(f"vr:{gid}", str(a.get("name") or gid),
            snap if snap is not None else 0,
            float(a.get("eval_amt") or 0) + float(snap or 0), "NH · 기수별 계좌")
    row("toss", "토스증권", toss.get("cash_total"),
        float(toss.get("eval_total") or 0) + float(toss.get("cash_total") or 0),
        "QLD 수동모으기")
    return out


def _nh_vr() -> dict:
    """NH(VR) 계좌 스냅샷 + 기수 상태 — vr.db 캐시만 읽음 (NH API 무호출).

    반환: {accounts:[...], eval_total, pool_total, v_total, strategies:[...], account:{...}}
    - accounts: 계좌 보유(평단·현재가·평가손익)
    - strategies: VR 기수를 KIS 전략 카드와 같은 형태로 (전체/NH 탭 표시용)
    - account: NH 계좌 관점 지표 (총자산=평가+Pool, 수익률, 현금비중 등)
    """
    try:
        from strategies.vr import models as VM
        gisu = {g["id"]: g for g in VM.all_gisu()}
        accs = []
        total = 0.0
        # [2026-11-04] 평가금·수익률은 NH 원천값(fc_eal_amt / pft_rt / krw_pft_rt)을 우선 쓴다.
        # qty×종가로 재계산하면 NH 앱과 시점이 어긋나 "수익률이 이상하다"로 보인다.
        # 달러 수익률과 원화 수익률은 매입환율 차이로 크게 벌어지므로 둘 다 내려준다.
        for s in VM.snapshots():
            qty = int(s.get("qty") or 0)
            buy = float(s.get("buy_usd") or 0)
            ev_nh = float(s.get("nh_eval") or 0)
            ev = ev_nh if ev_nh > 0 else float(s.get("eval_usd") or 0)
            # 평가손익도 NH 원천값(순액). (평가−매입)으로 직접 구하면 NH 가 뺀
            # 예상 수수료·제세금만큼 커져서 NH 수익률과 분자가 안 맞는다.
            pnl_nh = s.get("nh_pnl")
            pnl = round(float(pnl_nh), 2) if pnl_nh is not None else round(ev - buy, 2)
            rt_nh = s.get("nh_pft_rt")
            rt = (round(float(rt_nh), 2) if rt_nh is not None
                  else (round(pnl / buy * 100, 2) if buy > 0 else 0))
            rt_krw = s.get("nh_krw_pft_rt")
            accs.append({
                "gisu": s.get("gisu_id"), "name": s.get("name"),
                "ticker": s.get("ticker", "TQQQ"), "qty": qty,
                "avg_price": round(buy / qty, 4) if qty else 0,
                "now_price": float(s.get("close") or 0),
                "buy_amt": round(buy, 2), "eval_amt": round(ev, 2),
                "pnl": pnl, "pnl_rt": rt,
                "pnl_rt_krw": (round(float(rt_krw), 2) if rt_krw is not None else None),
                "nh_assets": round(float(s.get("nh_assets") or 0), 2),
                "buy_fx": round(float(s.get("nh_xcg_rt") or 0), 2),
                "now_fx": round(float(s.get("nh_bse_xcg_rt") or 0), 2),
                "nh_sourced": bool(rt_nh is not None),
                # 기수별 실제 예수금 — 현금 분포(계좌 단위 분해)에서 쓴다
                "cash_usd": round(float(s.get("cash_usd") or 0), 2),
                "updated_at": s.get("updated_at"),
            })
            total += ev
        # 실제 현금성 자산: 계좌 예수금(달러) + 수동입력 기타자산(RP·원화 등)
        # [2026-10-03 수정] 총자산에 '모델 Pool × 배수'를 쓰면 실제 예수금과 어긋난다
        # (5기 기준 모델 $58,819 vs 실제 $48,419 — 약 1만 달러 과대). 총자산은 실값으로 잡는다.
        cash_real = 0.0
        fx_last = 0.0
        for s in VM.snapshots():
            g = gisu.get(s.get("gisu_id")) or {}
            fx = float(s.get("fx") or 0)
            fx_last = fx or fx_last
            ext_krw = float(g.get("ext_assets_krw") or 0)
            cash_real += (float(s.get("cash_usd") or 0) + float(g.get("ext_assets") or 0)
                          + (ext_krw / fx if fx > 0 and ext_krw else 0.0))
        cash_real = round(cash_real, 2)
        # 기수를 '전략 카드' 형태로 (모델 Pool ×배수 = 계좌 환산 현금 — 모델 기준 표시용)
        vrmdd = _vr_mdd()
        strategies = []
        pool_total = 0.0
        v_total = 0.0
        buy_total = 0.0
        for gid, g in gisu.items():
            mult = max(1, int(g.get("mult") or 1))
            pool_acct = round(float(g.get("pool_now") or 0) * mult, 2)
            v_acct = round(float(g.get("v") or 0) * mult, 2)
            pool_total += pool_acct
            v_total += v_acct
            snap = next((a for a in accs if a["gisu"] == gid), None)
            ev = snap["eval_amt"] if snap else 0.0
            buy = snap["buy_amt"] if snap else 0.0
            buy_total += buy
            pnl = snap["pnl"] if snap else 0.0   # NH 순 평가손익
            strategies.append({
                "strategy": f"vr:{gid}",
                "display_name": f"{g.get('name', gid)} (NH)",
                "kill_switch": False,
                "invested": buy,                      # 매입원가
                "realized_pnl": None,                 # VR은 싸이클 실현 개념 없음 (평가 중심)
                # 수익률은 NH 가 주는 값 그대로 (달러/원화). NH 앱 숫자와 일치시키기 위함이고,
                # 둘은 매입환율(phs_xcg_rt) 대비 현재환율 차이만큼 벌어진다.
                "return_pct": (snap["pnl_rt"] if snap else 0.0),
                "return_pct_krw": (snap.get("pnl_rt_krw") if snap else None),
                "nh_sourced": bool(snap and snap.get("nh_sourced")),
                "buy_fx": (snap.get("buy_fx") if snap else None),
                "now_fx": (snap.get("now_fx") if snap else None),
                "unrealized_pnl": pnl,
                "eval_amt": ev, "pool": pool_acct, "v": v_acct,
                "week_no": g.get("week_no"), "cyc_end": g.get("cyc_end"),
                "band_lo": round(float(g.get("band_lo") or 0) * mult, 2),
                "band_hi": round(float(g.get("band_hi") or 0) * mult, 2),
                "mult": mult, "win_rate": None, "cycles": 0,
                "holdings_count": 1 if (snap and snap["qty"]) else 0,
                "holdings": ([{"ticker": snap["ticker"], "qty": snap["qty"],
                               "avg_price": snap["avg_price"], "cost": snap["buy_amt"]}]
                             if snap and snap["qty"] else []),
                "errors": [], "mdd_pct": vrmdd.get(f"vr:{gid}"),
            })
        tot_assets = round(total + cash_real, 2)      # 평가금 + 실제 현금성 자산
        # 손익은 기수별 NH 순액의 합 → 수익률(=Σ손익÷Σ매입)이 기수별 NH 수익률과 정합
        pnl_all = round(sum(float(a.get("pnl") or 0) for a in accs), 2)
        # NH 가 직접 주는 총자산(fc_aet_amt = 평가 + 예수금) 합계 — 우리 합산값 검증용
        nh_assets_sum = round(sum(float(a.get("nh_assets") or 0) for a in accs), 2)
        # 원화 기준 수익률 — 기수별 krw_pft_rt 를 원화매입금(= 외화매입금 × 매입환율)으로 가중.
        # 달러 수익률과 벌어지는 폭이 곧 환차손익이다.
        _kw_num = _kw_den = 0.0
        for a in accs:
            rk, bfx, b = a.get("pnl_rt_krw"), float(a.get("buy_fx") or 0), float(a.get("buy_amt") or 0)
            if rk is None or bfx <= 0 or b <= 0:
                continue
            w = b * bfx
            _kw_num += float(rk) * w
            _kw_den += w
        ret_krw = round(_kw_num / _kw_den, 2) if _kw_den > 0 else None
        return {
            "accounts": accs,
            "eval_total": round(total, 2),
            "pool_total": round(pool_total, 2),      # 모델 Pool×배수 (VR 화면 비교용)
            "cash_real": cash_real,                  # 실제 예수금 + 기타자산
            "fx": round(fx_last, 2),                 # NH 기준환율 (원화 환산용)
            "v_total": round(v_total, 2),
            "strategies": strategies,
            "account": {
                "total_assets": tot_assets,
                "net_invested": round(buy_total, 2),
                "total_pnl": pnl_all,
                "total_return_pct": round(pnl_all / buy_total * 100, 2) if buy_total > 0 else None,
                "total_return_pct_krw": ret_krw,   # 원화 기준 (환차 반영)
                "nh_assets_sum": nh_assets_sum,    # NH 원천 총자산 합 (기타자산 제외)
                "realized_pnl": None,
                "unrealized_pnl": pnl_all,
                "cash": cash_real,
                "cash_ratio": round(cash_real / tot_assets * 100, 2) if tot_assets > 0 else None,
                "mdd_pct": _safe_mdd("nh_mdd"),
                "snapshot_at": (accs[0].get("updated_at") if accs else None),
            },
        }
    except Exception:
        return {"accounts": [], "eval_total": 0.0, "pool_total": 0.0, "v_total": 0.0,
                "strategies": [], "account": {}}


def _toss_block() -> dict:
    """토스증권 계좌 — core/_toss.json 캐시만 읽음 (API 무호출, 조회 전용).

    토스 계좌의 매매는 토스 앱 자동모으기가 하고 여기서는 자산만 합산한다.
    반환: {items, eval_total, cash_total, account:{...}, strategies:[...], ts, error}
    """
    empty = {"items": [], "eval_total": 0.0, "cash_total": 0.0, "account": {},
             "strategies": [], "ts": "", "error": "", "configured": False}
    try:
        from .toss_client import load_cache, configured
        d = load_cache()
        if not d:
            return {**empty, "configured": configured()}
        items = d.get("items") or []
        ev = round(float(d.get("eval_usd") or 0), 2)
        buy = round(float(d.get("buy_usd") or 0), 2)
        pnl = round(ev - buy, 2)
        # 예수금: 달러 + 원화(환율 환산분). 환율 조회 실패 시 원화분은 제외한다.
        cash = round(float(d.get("cash_usd") or 0) + float(d.get("cash_krw_usd") or 0), 2)
        tot = round(ev + cash, 2)
        strategies = [{
            "strategy": f"toss:{it.get('ticker')}",
            "display_name": f"{it.get('ticker')} 자동모으기 (토스)",
            "kill_switch": False,
            "invested": it.get("buy_amt", 0.0),
            "realized_pnl": None,                  # 토스 앱이 매매 — 싸이클 실현 개념 없음
            "return_pct": it.get("pnl_rt", 0.0),
            "unrealized_pnl": it.get("pnl", 0.0),
            "eval_amt": it.get("eval_amt", 0.0),
            "win_rate": None, "cycles": 0, "mdd_pct": _safe_mdd("toss_mdd"), "errors": [],
            "holdings_count": 1 if it.get("qty") else 0,
            "holdings": [{"ticker": it.get("ticker"), "qty": it.get("qty"),
                          "avg_price": it.get("avg_price"), "cost": it.get("buy_amt")}],
        } for it in items]
        return {
            "items": items, "eval_total": ev, "cash_total": cash,
            "buy_total": buy, "cash_usd": round(float(d.get("cash_usd") or 0), 2),
            "cash_krw": round(float(d.get("cash_krw") or 0), 2), "fx": float(d.get("fx") or 0),
            "account_no": d.get("account_no"), "ts": d.get("ts", ""),
            "error": d.get("error", ""), "configured": True,
            "strategies": strategies,
            "account": {
                "total_assets": tot,
                "net_invested": buy,
                "total_pnl": pnl,
                "total_return_pct": round(pnl / buy * 100, 2) if buy > 0 else None,
                "realized_pnl": None,
                "unrealized_pnl": pnl,
                "cash": cash,
                "cash_ratio": round(cash / tot * 100, 2) if tot > 0 else None,
                "mdd_pct": _safe_mdd("toss_mdd"),
                "snapshot_at": d.get("ts", ""),
            },
        }
    except Exception:
        return empty


def _holdings_detail() -> dict:
    """계좌 보유종목 상세(매입단가·현재가·평가손익·수익률) — 워커가 캐시한 KIS 잔고 기반.

    공용계좌라 전 종목이 한 캐시에 들어옴. 티커→소속 전략 매핑 부착. KIS 무호출(캐시만)."""
    try:
        from .holdings_cache import load
        from .ticker_registry import find_owner
        d = load()
        items = []
        for it in d.get("items", []):
            owner = find_owner(it.get("ticker", ""))
            x = dict(it)
            x["strategy"] = owner
            x["display_name"] = DISPLAY_NAMES.get(owner, owner) if owner else "미분류"
            items.append(x)
        # 평가금 큰 순 정렬
        items.sort(key=lambda r: r.get("eval_amt", 0), reverse=True)
        return {"ts": d.get("ts", ""), "items": items}
    except Exception:
        return {"ts": "", "items": []}


def _errors(strategy: str, n: int = 8) -> dict:
    """주문/API 오류상태: 최근 ERROR/WARNING 로그 + kill_switch."""
    logs: list[dict] = []
    kill = False
    try:
        cfg = _imp(strategy, "config")
        from pathlib import Path
        kill = Path(str(cfg.KILL_SWITCH_FILE)).exists()
    except Exception:
        pass
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import Session
        models = _imp(strategy, "models")
        L = models.AppLog
        with Session(_engine(strategy)) as s:
            rows = s.scalars(
                select(L).where(L.level.in_(["ERROR", "WARNING"]))
                .order_by(L.id.desc()).limit(n)
            ).all()
        for l in rows:
            ca = getattr(l, "created_at", None)
            logs.append({
                "strategy": strategy,
                "level": l.level,
                "message": (l.message or "")[:240],
                "created_at": ca.isoformat() if hasattr(ca, "isoformat") else str(ca or ""),
            })
    except Exception:
        pass
    return {"kill_switch": kill, "logs": logs}


def build_metrics() -> dict:
    """15개 지표 집계 결과."""
    strategies = list(ADAPTERS)
    accts = {k: _account(k) for k in strategies}
    # 공용계좌: 가장 최신 updated_at 스냅샷 1개를 전체계좌값으로 (중복 합산 금지)
    canon, canon_ts = {}, ""
    for k in strategies:
        a = accts.get(k) or {}
        ts = str(a.get("updated_at") or "")
        if a and (canon == {} or ts > canon_ts):
            canon, canon_ts = a, ts

    tot = canon.get("tot_evlu", 0)
    cash = canon.get("cash", 0)
    pnl = canon.get("pnl", 0)

    per = []
    realized_all = 0.0
    unreal_map = _unrealized_map()                     # 전략별 미실현 (KIS 잔고 캐시)
    for k in strategies:
        cy = _cycles(k, unreal_map.get(k))
        hd = _holdings(k)
        er = _errors(k)
        if cy.get("realized") is not None:
            realized_all += cy["realized"]
        per.append({
            "strategy": k,
            "display_name": DISPLAY_NAMES.get(k, k),
            "kill_switch": er["kill_switch"],
            "invested": cy.get("invested", 0.0),       # 투입금액(시드합)
            "realized_pnl": cy["realized"],            # 실현손익(이동평균·수수료차감)
            "realized_pct": cy.get("realized_pct"),    # 실현만 원금 대비
            "unrealized_pnl": cy.get("unrealized"),    # 미실현 평가손익(KIS 순액)
            "total_pnl": cy.get("total_pnl"),          # 총손익 = 실현 + 미실현
            "return_pct": cy.get("realized_pct_total"),# 전략수익률(총손익 ÷ 원금)
            "fees": cy.get("fees"),                    # 차감한 누적 매매수수료
            "fee_rate": cy.get("fee_rate"),            # 적용 편도 수수료율
            "realized_gross": cy.get("realized_gross"),# 수수료 차감 전 실현손익
            "ch_profit": cy.get("ch_profit"),          # (참고) 옛 CycleHistory 합계
            "win_rate": cy.get("win_rate"),            # 승률
            "cycles": cy["cycles"],
            "holdings_count": hd["count"],             # 보유종목수
            "holdings": hd["items"],                   # 보유종목별(평단·원가)
            "cycles_ok": cy.get("ok", True),           # False = DB 락 등으로 조회 실패
            "errors": er["logs"],                      # 오류
        })

    # MDD : equity 시계열에서 (금일손익은 사용자 요청으로 제거)
    try:
        from .equity_snapshot import mdd_by_strategy, account_mdd
        mdd = mdd_by_strategy()
        acc_mdd = account_mdd()
    except Exception:
        mdd, acc_mdd = {}, None
    for p in per:
        p["mdd_pct"] = mdd.get(p["strategy"])           # 전략 MDD
    active_strats = sum(1 for p in per if not p["kill_switch"])

    trades = []
    for k in strategies:
        trades += _recent_trades(k, 12)
    trades.sort(key=lambda x: (x.get("trade_date", ""),), reverse=True)
    trades = trades[:20]

    holdings = _holdings_detail()
    nh = _nh_vr()
    nha = nh.get("account") or {}
    toss = _toss_block()
    tsa = toss.get("account") or {}
    # 통합(전체 탭): KIS + NH + 토스 합산 — 평가·현금은 합, 수익률은 각 순투입 합 기준
    _inv_all = round(canon.get("buy_amt", 0) + float(nha.get("net_invested") or 0)
                     + float(tsa.get("net_invested") or 0), 2)
    _pnl_all = round(pnl + float(nha.get("total_pnl") or 0) + float(tsa.get("total_pnl") or 0), 2)
    _tot_all = round(tot + float(nha.get("total_assets") or 0)
                     + float(tsa.get("total_assets") or 0), 2)
    _cash_all = round(cash + float(nha.get("cash") or 0) + float(tsa.get("cash") or 0), 2)
    _stock_all = round(canon.get("stock_evlu", 0) + nh.get("eval_total", 0)
                       + toss.get("eval_total", 0), 2)
    combined = {
        "total_assets": _tot_all,
        "net_invested": _inv_all,
        "total_pnl": _pnl_all,
        "total_return_pct": round(_pnl_all / _inv_all * 100, 2) if _inv_all > 0 else None,
        "realized_pnl": round(realized_all, 2),      # 실현은 KIS 싸이클만(VR은 개념 없음)
        "unrealized_pnl": _pnl_all,
        "cash": _cash_all,
        "cash_ratio": (round(_cash_all / (_cash_all + _stock_all) * 100, 2)
                       if (_cash_all + _stock_all) > 0 else None),
        # 통합 MDD는 합산자산(KIS+NH+토스) 곡선 기준. 셋이 다 적재되기 시작한
        # 2026-09-30 이후 구간만 유효하므로, 값이 없으면 KIS 시계열로 폴백한다.
        "mdd_pct": _safe_mdd("combined_mdd") or acc_mdd,
        "snapshot_at": canon.get("updated_at"),
    }

    # 원화 환산용 기준환율. KIS 체결기준잔고의 기준환율을 1순위로 쓰고, 없으면 NH·토스 순.
    # 계좌마다 조금씩 다르지만(토스는 자체 환율) 화면에는 하나로 통일해 표시하고 값도 같이 보여준다.
    fx_rate = round(float(canon.get("exrt") or 0) or float(nh.get("fx") or 0)
                    or float(toss.get("fx") or 0), 2)
    return {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "fx": fx_rate,                                 # 원/달러 기준환율
        "account": {                                   # 공용계좌(중복합산X)
            "total_assets": tot,                       # 1 총평가자산 (KIS)
            "nh_eval": nh["eval_total"],               # NH(VR) 평가합 (캐시)
            # KIS+NH+토스 통합 (아래 combined.total_assets 와 같은 값).
            # 예전엔 'KIS + NH 평가금'만 더해 예수금·토스가 빠져 있었다 — 화면은 쓰지 않지만
            # API 에 서로 다른 '합산' 값이 두 개 있는 셈이라 혼동을 없애려 맞췄다.
            "combined_assets": round(tot + nh["eval_total"] + nh.get("cash_real", 0)
                                     + float((toss.get("account") or {}).get("total_assets") or 0), 2),
            "net_invested": canon.get("buy_amt", 0),   # 2 순투입(매입원금)
            "total_pnl": pnl,                          # 3 총손익(평가)
            "total_return_pct": canon.get("pnl_rt", 0),# 4 총수익률
            "realized_pnl": round(realized_all, 2),    # 6 실현손익(전 전략 Σ)
            "unrealized_pnl": pnl,                     # 7 미실현(평가손익)
            "cash": cash,
            # 현금비중: 예수금/(예수금+주식평가) 일관기준 (KIS 계좌총액은 출금가능 기준이라
            # cash/tot 는 분자·분모 정의 불일치로 과대 → 현금/(현금+주식) 으로 정정)
            "cash_ratio": (round(cash / (cash + canon.get("stock_evlu", 0)) * 100, 2)
                           if (cash + canon.get("stock_evlu", 0)) > 0 else None),  # 8 현금비중
            "mdd_pct": acc_mdd,                         # 11 계좌 MDD
            "snapshot_at": canon.get("updated_at"),
        },
        "automation": {                                 # 자동매매 상태
            "active": active_strats,
            "total": len(per),
            "running": active_strats > 0,
        },
        "strategies": per,                              # 9~13,15
        "recent_trades": trades,                        # 14 매매로그
        "holdings": holdings,                            # 16 계좌 보유종목 상세(매입단가·현재가·수익률)
        "nh": nh,                                        # 17 NH(VR): accounts·strategies·account
        "toss": toss,                                    # 19 토스(조회 전용): items·account·strategies
        "combined": combined,                            # 18 통합(KIS+NH+토스) 계좌 지표 — 전체 탭
        "cash_breakdown": _cash_breakdown(               # 20 현금 분포 (계좌 단위)
            {"cash": cash, "total_assets": tot}, nh, toss),
    }
