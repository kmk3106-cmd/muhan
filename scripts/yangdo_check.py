# -*- coding: utf-8 -*-
"""한국투자증권 보유 전 종목 '전량 손절 시 실현손익' 조회 — 읽기 전용.

양도세 상계(손실 확정) 규모를 가늠하기 위한 도구. **주문은 일절 내지 않는다.**
호출하는 것은 조회 API 두 개뿐이다.

  - inquire_balance()          종목별 잔고 · 외화평가손익
  - inquire_present_balance()  환율 · 예수금

사용 (서버에서):
    cd /root/trading_suite
    /root/trading_suite_venv/bin/python scripts/yangdo_check.py

주의
  1. 여기서 나오는 값은 **미실현 평가손익**이다. 실제 양도세는
     '올해 이미 실현된 손익 + 지금 팔아서 실현될 손익' 합계로 계산된다.
     올해 실현분은 KIS 앱/HTS 의 '해외주식 양도소득 조회'가 정본이다.
  2. 양도세는 **원화 환산** 기준이다. 매수 시점 환율과 매도 결제일 환율이
     달라 달러로 손실이어도 원화로는 이익일 수 있다(환차익). 아래 원화
     환산은 '현재 환율 × 달러손익'일 뿐 실제 과세표준이 아니다.
  3. 매도 수수료·제비용은 반영되지 않는다.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _f(v) -> float:
    try:
        return float(v) if v is not None and str(v).strip() else 0.0
    except (TypeError, ValueError):
        return 0.0


def _pick(row, *keys, default=""):
    for k in keys:
        if k in row and str(row.get(k)).strip():
            return row.get(k)
    return default


def ticker_to_strategy() -> dict[str, list[str]]:
    """각 전략 DB 에서 보유/운용 중인 티커를 읽어 소속을 표시 (실패해도 무시)."""
    out: dict[str, list[str]] = {}

    def add(t, name):
        t = str(t or "").strip().upper()
        if t:
            out.setdefault(t, [])
            if name not in out[t]:
                out[t].append(name)

    import sqlite3
    probes = [
        ("무한매수법", "strategies/infinite/infinite_buy.db",
         ["select distinct ticker from portfolios", "select distinct symbol from portfolios"]),
        ("떨사오팔", "strategies/ddsop/ddsop.db",
         ["select distinct ticker from tickers", "select distinct symbol from tickers"]),
        ("종사종팔", "strategies/jongsa/jongsa.db",
         ["select distinct ticker from tickers", "select distinct symbol from tickers"]),
    ]
    root = Path(__file__).resolve().parent.parent
    for name, rel, queries in probes:
        p = root / rel
        if not p.exists():
            continue
        try:
            c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            for q in queries:
                try:
                    for (t,) in c.execute(q):
                        add(t, name)
                    break
                except sqlite3.Error:
                    continue
            c.close()
        except Exception:
            continue
    return out


def main() -> int:
    from strategies.ddsop.worker import get_shared_client

    client, ctac = get_shared_client()
    owner = ticker_to_strategy()

    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for excg in ("NASD", "NYSE", "AMEX"):
        try:
            df1, _df2 = client.inquire_balance(ovrs_excg_cd=excg, ctac_tlno=ctac)
        except Exception as e:
            print(f"  ! {excg} 조회 실패: {type(e).__name__}: {e}")
            continue
        if df1 is None or df1.empty:
            continue
        for _, r in df1.iterrows():
            d = dict(r)
            tkr = str(_pick(d, "ovrs_pdno", "pdno")).strip().upper()
            qty = _f(_pick(d, "ovrs_cblc_qty", "cblc_qty13", default=0))
            if not tkr or qty <= 0:
                continue
            if (excg, tkr) in seen:
                continue
            seen.add((excg, tkr))
            rows.append({
                "excg": excg,
                "ticker": tkr,
                "qty": qty,
                "sellable": _f(_pick(d, "ord_psbl_qty", default=0)),
                "avg": _f(_pick(d, "pchs_avg_pric", default=0)),
                "now": _f(_pick(d, "now_pric2", "ovrs_now_pric1", default=0)),
                "buy_usd": _f(_pick(d, "frcr_pchs_amt1", default=0)),
                "evlu_usd": _f(_pick(d, "ovrs_stck_evlu_amt", default=0)),
                "pnl_usd": _f(_pick(d, "frcr_evlu_pfls_amt", default=0)),
                "pnl_rt": _f(_pick(d, "evlu_pfls_rt", default=0)),
            })

    if not rows:
        print("보유 종목이 없거나 잔고 조회에 실패했습니다. app.log 를 확인하세요.")
        return 1

    # 환율
    exrt = 0.0
    try:
        pb = client.inquire_present_balance(ctac_tlno=ctac)
        exrt = _f(pb.get("exrt"))
    except Exception as e:
        print(f"  ! 환율 조회 실패: {type(e).__name__}: {e}")

    rows.sort(key=lambda r: r["pnl_usd"])        # 손실 큰 순

    print()
    print("=" * 104)
    print("한국투자증권 보유 종목 — 지금 전량 매도 시 실현될 손익 (미실현 평가손익)")
    print("=" * 104)
    hdr = f"{'종목':<8}{'거래소':<7}{'수량':>8}{'매도가능':>9}{'평단':>11}{'현재가':>11}{'평가손익($)':>14}{'손익률':>9}  전략"
    print(hdr)
    print("-" * 104)
    for r in rows:
        own = ",".join(owner.get(r["ticker"], [])) or "-"
        warn = "" if r["sellable"] >= r["qty"] else "  ← 매도가능<보유"
        print(f"{r['ticker']:<8}{r['excg']:<7}{r['qty']:>8.0f}{r['sellable']:>9.0f}"
              f"{r['avg']:>11.2f}{r['now']:>11.2f}{r['pnl_usd']:>14,.2f}{r['pnl_rt']:>8.2f}%  {own}{warn}")

    loss = sum(r["pnl_usd"] for r in rows if r["pnl_usd"] < 0)
    gain = sum(r["pnl_usd"] for r in rows if r["pnl_usd"] > 0)
    net = loss + gain
    buy = sum(r["buy_usd"] for r in rows)
    evl = sum(r["evlu_usd"] for r in rows)

    print("-" * 104)
    print(f"{'손실 종목 합계':<22}{loss:>18,.2f} USD")
    print(f"{'이익 종목 합계':<22}{gain:>18,.2f} USD")
    print(f"{'전량 매도 시 순손익':<20}{net:>18,.2f} USD")
    print(f"{'매입금액 / 평가금액':<20}{buy:>18,.2f} / {evl:,.2f} USD")

    if exrt > 0:
        print()
        print(f"현재 환율 {exrt:,.2f} 원/USD 적용 (참고용, 실제 과세표준 아님)")
        print(f"{'손실 종목만 전량 매도':<20}{loss * exrt:>18,.0f} 원")
        print(f"{'전 종목 전량 매도':<20}{net * exrt:>18,.0f} 원")
        need = 15_000_000
        if loss < 0:
            print()
            print(f"목표 손실 {need:,}원 대비: 손실 종목 전량 매도로 "
                  f"{abs(loss) * exrt:,.0f}원 ({abs(loss) * exrt / need * 100:.0f}%) 확정 가능")

    print()
    print("※ 이 수치는 미실현 평가손익입니다. 올해 이미 실현된 손익은 포함돼 있지 않습니다.")
    print("※ 실제 양도소득은 KIS 앱 > 해외주식 > 양도소득 조회 의 원화 금액이 정본입니다.")
    print("※ 매도 수수료·환전 비용 미반영. 원화 환산은 현재 환율 기준의 어림값입니다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
