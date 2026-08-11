#!/usr/bin/env python3
"""
tossctl 수집 데이터 기반 실현금액 계산 + total_pnl_krw 정합성 검증

가정:
- tossctl profit 은 전체 기간 누적 실현손익(매도손익+배당+이자+대여+만기)을 제공한다.
- 실현금액(사용자 정의) = 매도대금 + 이자 + 배당금 - 매수대금
  = (매도손익 + 매도분 매수원가) + 이자 + 배당 - 매도분 매수원가
  = 매도손익 + 이자 + 배당
- 보유 중인 주식의 매수는 포지션 평가(미실현)에 이미 반영돼 있으므로
  실현 계산에서 빼면 평가손실 이중계수가 된다. 따라서 tossctl profit 기준
  매도분 매수원가만 분모로 보고, 실현금액 = 매도손익 + 이자 + 배당으로 계산한다.

산출물:
- realization_result.json: 계산 결과 + 입력 소스 파일 + 검증
"""

import json, csv, io, sys, os
from pathlib import Path
from datetime import datetime, timezone

HERE = Path(__file__).resolve().parent
DATA = HERE  # 저장된 JSON들이 있는 디렉터리

# Diaz 건드리지 말 것: tossctl 출력 파일은 사용자가 직접 관리
주문원장 = DATA / "tossctl_export_orders.json"
거래원장_KR_체결 = DATA / "tossctl_transactions_kr_trade.json"
거래원장_US_체결 = DATA / "tossctl_transactions_us_trade.json"
현금흐름_KR = DATA / "tossctl_transactions_kr_cash.json"
현금흐름_US = DATA / "tossctl_transactions_us_cash.json"
profit_요약 = DATA / "tossctl_profit_summary.json"
profit_매도 = DATA / "tossctl_profit_sales.json"
profit_배당 = DATA / "tossctl_profit_dividend.json"
profit_이자 = DATA / "tossctl_profit_interest.json"

결과파일 = HERE / "realization_result.json"


def load(path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"_load_error": str(e)}


def load_csv(path):
    if not path.exists():
        return []
    try:
        return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
    except Exception as e:
        return [{"_load_error": str(e)}]


def krw(x):
    if x is None:
        return 0.0
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, dict):
        return float(x.get("krw", 0))
    return 0.0


def main():
    report = {
        "계산시각_kst": datetime.now(timezone.utc).astimezone().isoformat(),
        "입력소스": {},
        "실현금액_계산": {},
        "total_pnl_krw_정합성": {},
        "주의": [],
    }

    # ---- 입력 소스 상태 기록 ----
    for name, path in [
        ("tossctl_profit_summary", profit_요약),
        ("tossctl_profit_sales", profit_매도),
        ("tossctl_profit_dividend", profit_배당),
        ("tossctl_profit_interest", profit_이자),
        ("tossctl_export_orders", 주문원장),
        ("tossctl_transactions_kr_trade", 거래원장_KR_체결),
        ("tossctl_transactions_us_trade", 거래원장_US_체결),
        ("tossctl_transactions_kr_cash", 현금흐름_KR),
        ("tossctl_transactions_us_cash", 현금흐름_US),
    ]:
        report["입력소스"][name] = {
            "존재": path.exists(),
            "크기_bytes": path.stat().st_size if path.exists() else 0,
        }

    # ---- tossctl profit 기반 실현금액 ----
    prof = load(profit_요약)
    sales = load(profit_매도)
    div = load(profit_배당)
    intr = load(profit_이자)

    if isinstance(prof, dict) and "_load_error" not in prof:
        sales_gain = krw(sales.get("earning_amount") if isinstance(sales, dict) else None)
        sales_purchase = krw(sales.get("purchase_amount") if isinstance(sales, dict) else None)
        sales_proceeds = sales_gain + sales_purchase
        dividend = krw(div.get("earning_amount") if isinstance(div, dict) else None)
        interest = krw(intr.get("earning_amount") if isinstance(intr, dict) else None) or krw(intr)

        lending = krw((prof.get("lending") or {}).get("amount"))
        maturity = krw((prof.get("maturity") or {}).get("amount"))
        total_earning = krw(prof.get("earning_amount"))

        실현금액_공식대로 = sales_proceeds + interest + dividend - sales_purchase  # = sales_gain + interest + dividend
        실현금액_순플러스 = sales_gain + interest + dividend + lending + maturity
        tossctl_총실현수익 = total_earning

        report["실현금액_계산"] = {
            "기준_소스": "tossctl profit (전체 기간 누적)",
            "매도대금_총액": sales_proceeds,
            "매도분_매수원가": sales_purchase,
            "매도손익_순": sales_gain,
            "배당금": dividend,
            "이자": interest,
            "대여수익": lending,
            "만기수익": maturity,
            "실현금액_사용자정의(매도+이자+배당-매수)": 실현금액_공식대로,
            "총실현수익_tossctl_earning_amount": tossctl_총실현수익,
            "총실현순수익(매도손익+배당+이자+대여+만기)": 실현금액_순플러스,
            "참고_이익률_sales": krw(sales.get("earning_rate")) if isinstance(sales, dict) else None,
        }
    else:
        report["주의"].append(f"tossctl profit 로드 실패: {prof}")
        report["실현금액_계산"] = {"오류": "tossctl profit 소스 없음/파싱 실패"}

    # ---- 주문 원장(csv) 기반 교차 검증: 체결완료 매도/매수 ----
    orders = load_csv(주문원장)
    if orders and "_load_error" not in orders[0] if orders else True:
        filled = [r for r in orders if r.get("status") == "체결완료"]
        buy_amt = sum(float(r["filled_quantity"]) * float(r["average_execution_price"]) for r in filled if r.get("side") == "buy")
        sell_amt = sum(float(r["filled_quantity"]) * float(r["average_execution_price"]) for r in filled if r.get("side") == "sell")
        report["실현금액_계산"]["교차검증_주문원장_체결완료"] = {
            "전체주문건수": len(orders),
            "체결완료건수": len(filled),
            "체결완료_매수대금_합계": buy_amt,
            "체결완료_매도대금_합계": sell_amt,
            "체결완료_기간범위": (
                min(r["order_date"] for r in filled) + " ~ " + max(r["order_date"] for r in filled)
                if filled else "없음"
            ),
            "주의": "export orders는 현재 월만 반환하므로 전체 기간 실현과 직접 비교하면 안 된다.",
        }

    # ---- 거래 원장 기반 교차 검증(국내/해외 체결) ----
    def 거래체결합계(path, 매도코드="6", 매수코드="5", 금액필드="amount"):
        d = load(path)
        if not isinstance(d, list):
            return None
        sells = sum(float(t.get(금액필드, 0)) for t in d if t.get("code") == 매도코드)
        buys = sum(float(t.get(금액필드, 0)) for t in d if t.get("code") == 매수코드)
        dates = [t.get("datetime", t.get("order_date", ""))[:10] for t in d if t.get("code") in (매도코드, 매수코드)]
        return {
            "총건수": len(d),
            "매도금액_합계": sells,
            "매수금액_합계": buys,
            "기간범위": (min(dates), max(dates)) if dates else (None, None),
        }

    kr = 거래체결합계(거래원장_KR_체결)
    us = 거래체결합계(거래원장_US_체결)
    report["실현금액_계산"]["교차검증_거래원장"] = {
        "국내_체결(KRW)": kr,
        "해외_체결(USD)": us,
        "주의": "transactions는 200일 제한. 전체 기간 실현을 보려면 from/to를 200일 단위로 분할 조회해야 한다.",
    }

    # ---- total_pnl_krw 정합성 검증 ----
    # dashboard-data.json은 NAS에 있으므로 여기서 직접 읽지 않고,
    # 검증에 필요한 값을 인자로 받는다. 기본값은 이전 검증값.
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dashboard-data", default=None, help="dashboard-data.json 경로")
    parser.add_argument("--eval-pnl", type=float, default=-11401244.24, help="포지션 평가순손익(full_positions 합계)")
    parser.add_argument("--account-profit-loss", type=float, default=-11401421.31, help="metrics.account_profit_loss_krw")
    parser.add_argument("--initial-capital", type=float, default=4842484.0, help="initial_operating_capital_krw")
    parser.add_argument("--total-pnl", type=float, default=None, help="현재 dashboard-data.json의 total_pnl_krw (없으면 평가순손익과 동일 간주)")
    args = parser.parse_args()

    eval_pnl = args.eval_pnl
    account_pnl = args.account_profit_loss
    init_cap = args.initial_capital
    total_pnl_now = args.total_pnl if args.total_pnl is not None else account_pnl

    if "실현금액_사용자정의(매도+이자+배당-매수)" in report["실현금액_계산"]:
        실현 = report["실현금액_계산"]["실현금액_사용자정의(매도+이자+배당-매수)"]
        실현순수익 = report["실현금액_계산"]["총실현순수익(매도손익+배당+이자+대여+만기)"]
    else:
        실현 = None
        실현순수익 = None

    if 실현 is not None:
        총손익_기대값 = 실현순수익 + eval_pnl
        총손익_사용자정의실현 = 실현 + eval_pnl

        report["total_pnl_krw_정합성"] = {
            "평가순손익_full_positions_합계": eval_pnl,
            "metrics_account_profit_loss_krw": account_pnl,
            "현재_total_pnl_krw": total_pnl_now,
            "현재_total_pnl_rate": round(total_pnl_now / init_cap * 100, 2) if init_cap else None,
            "tossctl_총실현순수익": 실현순수익,
            "tossctl_실현금액_사용자정의": 실현,
            "총손익_기대값(실현순수익+평가순손익)": 총손익_기대값,
            "총손익_사용자정의실현기준(실현+평가)": 총손익_사용자정의실현,
            "초기운용자금": init_cap,
            "기대_total_pnl_rate_pct": round(총손익_기대값 / init_cap * 100, 2) if init_cap else None,
            "차이_현재값과_기대값": 총손익_기대값 - total_pnl_now,
            "판단": (
                "현재 total_pnl_krw는 평가순손익만 반영. tossctl 실현수익이 반영되지 않음."
                if abs(총손익_기대값 - total_pnl_now) > 1
                else "현재 total_pnl_krw는 실현+평가 합계와 일치."
            ),
        }

    결과파일.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
