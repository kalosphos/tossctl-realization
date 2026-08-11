#!/usr/bin/env python3
"""
tossctl transactions 전체 기간 수집 + 실현금액/총자산 기준금액 계산

목표:
- tossctl transactions list --all 을 200일 제한 이하로 구간 분할하여
  2025-01-01 이후 전수 거래를 수집
- tossctl profit summary (전체 누적) 로 매도/매수/배당/이자 확보
- tossctl export orders (현재 월 체결) 확보
- 사용자 공식으로 실현금액 = 매도금액 + 이자 + 배당금 - 매수금액
- 총자산 기준금액 = 총 매수금액 - 총 매도금액 + 총 실현금액
- 결과를 realization_result.json 에 저장 (누적 갱신)

오류 처리:
- 각 구간/호출 실패 시 .err 기록, 이전 데이터 보존, 멈추지 않음
- tossctl 세션 만료/네트워크 오류 시 부분 결과만 저장
"""

import json
import csv
import io
import subprocess
import sys
import os
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path
from collections import defaultdict

HERE = Path(__file__).resolve().parent
DATA = HERE

# ---- 토스 데이터 소스 파일명 ----
PROFIT_SUMMARY = DATA / "tossctl_profit_summary.json"
PROFIT_SALES = DATA / "tossctl_profit_sales.json"
PROFIT_DIVIDEND = DATA / "tossctl_profit_dividend.json"
PROFIT_INTEREST = DATA / "tossctl_profit_interest.json"
EXPORT_ORDERS = DATA / "tossctl_export_orders.json"

# transactions 풀체인은 market×type별로 하나씩 누적 보관
TX_KR_TRADE = DATA / "tossctl_transactions_kr_trade_full.json"
TX_US_TRADE = DATA / "tossctl_transactions_us_trade_full.json"
TX_KR_CASH = DATA / "tossctl_transactions_kr_cash_full.json"
TX_US_CASH = DATA / "tossctl_transactions_us_cash_full.json"

RESULT = DATA / "realization_result.json"
LOG = DATA / "collect_and_compute.log"

# ---- 수집 구간 (200일 이하) ----
# 2025-01-01 ~ 2026-08-12 ≈ 590일 → 4구간
SLICES = [
    ("2025-01-01", "2025-07-18"),
    ("2025-07-19", "2025-12-31"),
    ("2026-01-01", "2026-07-19"),
    ("2026-07-20", "2026-08-12"),
]

# ---- 보조 함수 ----

def log(msg: str):
    ts = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")

def run_tossctl(*args: str, timeout: int = 180) -> tuple:
    """tossctl subprocess 실행 → (returncode, stdout, stderr)."""
    cmd = ["tossctl"] + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except FileNotFoundError:
        return -2, "", "tossctl not found"

def tossctl_json(*args: str, timeout: int = 180):
    """tossctl 호출 → JSON 파싱 결과 또는 None."""
    rc, stdout, stderr = run_tossctl(*args, timeout=timeout)
    if rc != 0:
        log(f"tossctl 실패(rc={rc}): {' '.join(args)}\nstderr: {stderr.strip()[:300]}")
        return None
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        log(f"tossctl JSON 파싱 실패: {' '.join(args)}\nstdout[:300]: {stdout[:300]}")
        return None

def load_json(path: Path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"JSON 로드 실패 {path.name}: {e}")
        return None

def save_json(data, path: Path):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"저장: {path.name} ({len(json.dumps(data))} bytes)")

def load_csv_path(path: Path):
    if not path.exists():
        return []
    try:
        return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
    except Exception as e:
        log(f"CSV 로드 실패 {path.name}: {e}")
        return []

def save_csv(rows, path: Path):
    with path.open("w", encoding="utf-8", newline="") as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=rows[0].keys())
            w.writeheader()
            w.writerows(rows)
        else:
            f.write("")
    log(f"저장(csv): {path.name} ({len(rows)} rows)")

def append_jsonl(items, path: Path):
    """기존 JSONL에 추가 (중복 방지 없음, tossctl 쪽 compositeKey 중복은 추후 dedup)."""
    existing = []
    if path.exists():
        try:
            txt = path.read_text(encoding="utf-8").strip()
            if txt:
                existing = [json.loads(line) for line in txt.splitlines() if line.strip()]
        except Exception as e:
            log(f"JSONL 읽기 실패 {path.name}: {e}")
    combined = existing + list(items)
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in combined) + "\n", encoding="utf-8")
    log(f"append JSONL: {path.name} -> {len(combined)} entries")

# ---- 백링크: 기존 full 파일을 구간별 slice에서 병합할 때 dedup용 ----
def dedup_by_composite_key(rows):
    seen = set()
    out = []
    for r in rows:
        ck = r.get("compositeKey") or {}
        key = (
            ck.get("date"),
            ck.get("no"),
            r.get("code"),
            r.get("market"),
            r.get("type"),
            r.get("display_name"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out

# ---- Step 0: tossctl 인증 확인 ----
def check_auth():
    rc, stdout, stderr = run_tossctl("auth", "status", timeout=60)
    if rc != 0:
        log(f"auth status 실패(rc={rc}): {stderr.strip()[:200]}")
        return False
    text = stdout.strip()
    # tossctl auth status 는 텍스트 출력 (JSON 아님)
    if "Session:" in text and ("active" in text.lower() or "valid" in text.lower()):
        log(f"auth 상태: 활성 (텍스트 출력)\n{stdout[:300]}")
        return True
    try:
        s = json.loads(stdout)
        state = s.get("state") or s.get("status") or ""
        log(f"auth 상태: {state} (세션: {s.get('session_file','?')})")
        return True
    except Exception:
        log(f"auth status 파싱 실패: {stdout[:200]}")
        return False

# ---- Step 1: profit 계열 저장 (전체 누적 - from/to 없이) ----
def collect_profit():
    log("=== profit 계열 수집 (전체 누적) ===")
    # profit summary (전체 카테고리 한 번에)
    s = tossctl_json("profit", "summary", "--output", "json", "--lang", "ko")
    if s:
        save_json(s, PROFIT_SUMMARY)
    else:
        log("profit summary 실패 - 기존 파일 유지")

    # 개별 카테고리 (backup 깊이)
    for 타입 in ["sales", "dividend"]:
        d = tossctl_json("profit", "summary", "--type", 타입, "--output", "json", "--lang", "ko")
        if d:
            path = PROFIT_SALES if 타입 == "sales" else PROFIT_DIVIDEND
            save_json(d, path)

    # interest 는 profit summary 에 interest 필드가 있을 수 있음. 별도 서브명령 없으면 스킵.
    log("profit 계열 수집 완료")

# ---- Step 1b: export orders (현재 월 체결) ----
def collect_export_orders():
    log("=== export orders 수집 (체결완료 주문) ===")
    rc, stdout, stderr = run_tossctl("export", "orders", "--output", "json", "--lang", "ko", timeout=120)
    if rc != 0:
        log(f"export orders 실패(rc={rc}): {stderr.strip()[:200]}")
        return
    # tossctl export orders --output json 은 JSON 배열 또는 CSV 문자열일 수 있음.
    # 이전 수집본 기준 CSV 형태가 아니라 JSON 배열로 저장된 적이 있으므로 양쪽 처리.
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        # CSV fallback
        rows = list(csv.DictReader(io.StringIO(stdout)))
        save_csv(rows, EXPORT_ORDERS)
        log(f"export orders CSV 저장({len(rows)} rows)")
        return
    save_json(data, EXPORT_ORDERS)

# ---- Step 2: transactions 전체 기간 구간 분할 수집 ----
def collect_transactions_full():
    log("=== transactions 전체 기간 수집 (구간 분할) ===")
    pairs = [
        (TX_KR_TRADE, "kr", "trade"),
        (TX_US_TRADE, "us", "trade"),
        (TX_KR_CASH, "kr", "cash"),
        (TX_US_CASH, "us", "cash"),
    ]
    for target_path, market, ftype in pairs:
        log(f"[{market}/{ftype}] 대상: {target_path.name}")
        all_rows = []
        for (frm, to) in SLICES:
            log(f"  구간 {frm} ~ {to} 조회...")
            rc, stdout, stderr = run_tossctl(
                "transactions", "list",
                "--market", market,
                "--filter", ftype,
                "--from", frm,
                "--to", to,
                "--all",
                "--output", "json",
                "--lang", "ko",
                timeout=240,
            )
            if rc != 0:
                log(f"    실패(rc={rc}): {stderr.strip()[:200]}")
                continue
            try:
                payload = json.loads(stdout)
            except json.JSONDecodeError:
                log(f"    JSON 파싱 실패 (stdout[:200]): {stdout[:200]}")
                continue
            # tossctl transactions list --output json 는 배열 반환이 일반적
            rows = payload if isinstance(payload, list) else payload.get("items") or payload.get("data") or []
            if not isinstance(rows, list):
                log(f"    예상치 못한 구조: {type(payload).__name__}")
                continue
            all_rows.extend(rows)
            log(f"    취득: {len(rows)}건 (누적 {len(all_rows)}건)")
        # dedup
        if all_rows:
            all_rows = dedup_by_composite_key(all_rows)
        # 저장 (JSON 배열 형태)
        save_json(all_rows, target_path)

# ---- Step 3: 금액 집계 ----
# tossctl transactions 항목 예시 구조:
# {
#   "type": "2",            # 거래유형 코드
#   "category": "trade",   # trade|cash
#   "code": "6",           # 6=매도, 5=매수, 2=출금, 3=입금 등
#   "display_name": "...",
#   "market": "kr"|"us",
#   "currency": "KRW"|"USD",
#   "stock_name": "...",
#   "amount": 12345,       # 거래 금액 (원화 기준 또는 현지 통화)
#   "adjusted_amount": 12345,
#   "balance_amount": ...,
#   "datetime": "2026-08-11 21:25:56.566",
#   "raw": { ... }
# }
# 거래 유형 코드 해석: display_type / type / code 조합으로 판단.
# 매_deposit/withdraw 및 배당/이자는 cash 범주에서 발생.

def parse_amount(item):
    try:
        return float(item.get("amount") or 0)
    except Exception:
        return 0.0

def is_sell(item):
    # code=6 또는 display_type=6 또는 display_name에 '매도'가 있는 경우
    code = str(item.get("code") or item.get("display_type") or "")
    dn = (item.get("display_name") or "").lower()
    if code == "6":
        return True
    if "매도" in dn:
        return True
    return False

def is_buy(item):
    code = str(item.get("code") or item.get("display_type") or "")
    dn = (item.get("display_name") or "").lower()
    if code == "5":
        return True
    if "매수" in dn:
        return True
    return False

def is_cash_in(item):
    # 입금·배당입금·이자입금 등 잔액 증가
    dn = (item.get("display_name") or "").lower()
    if "입금" in dn or "배당" in dn or "이자" in dn:
        return True
    return False

def is_cash_out(item):
    dn = (item.get("display_name") or "").lower()
    if "출금" in dn or "환전" in dn:
        return True
    return False

def is_dividend(item):
    dn = (item.get("display_name") or "").lower()
    return "배당" in dn

def is_interest(item):
    dn = (item.get("display_name") or "").lower()
    return "이자" in dn

def aggregate_from_rows(rows, label):
    """거래 목록에서 매수/매도/배당/이자 합계 산출."""
    sell_sum = 0.0
    buy_sum = 0.0
    dividend_sum = 0.0
    interest_sum = 0.0
    cash_in = 0.0
    cash_out = 0.0
    counts = defaultdict(int)

    for it in rows:
        a = parse_amount(it)
        if is_sell(it):
            sell_sum += a
            counts["sell"] += 1
        elif is_buy(it):
            buy_sum += a
            counts["buy"] += 1
        if is_dividend(it):
            dividend_sum += a
            counts["dividend"] += 1
        if is_interest(it):
            interest_sum += a
            counts["interest"] += 1
        if is_cash_in(it):
            cash_in += a
            counts["cash_in"] += 1
        if is_cash_out(it):
            cash_out += a
            counts["cash_out"] += 1

    result = {
        "소스": label,
        "건수_전체": len(rows),
        "매도금액_합계": sell_sum,
        "매수금액_합계": buy_sum,
        "배당금_합계": dividend_sum,
        "이자_합계": interest_sum,
        "현금입금_합계": cash_in,
        "현금출금_합계": cash_out,
        "건수_매도": counts["sell"],
        "건수_매수": counts["buy"],
        "건수_배당": counts["dividend"],
        "건수_이자": counts["interest"],
    }
    return result

# ---- Step 4: tossctl profit summary 기준 '공식' 값과 교차 ----
def aggregate_from_profit_summary():
    s = load_json(PROFIT_SUMMARY)
    if not s:
        return None
    sales = s.get("sales") or {}
    dividend = s.get("dividend") or {}
    interest = s.get("interest") or 0

    sales_amount = float((sales.get("amount") or {}).get("krw") or 0)
    sales_purchase = float((sales.get("purchase_amount") or {}).get("krw") or 0)
    earning_rate = float((sales.get("earning_rate") or {}).get("krw") or 0)
    dividend_amount = float((dividend.get("amount") or {}).get("krw") or 0)
    interest_amount = float(interest) if isinstance(interest, (int, float)) else float((interest.get("amount") or {}).get("krw") or 0)

    # tossctl profit 이 제공하는 값의 해석:
    # sales.amount.krw = 매도차익(순실현손익)? 또는 매도대금 총액?
    # tossctl 도움말: "earned amount, rate, and purchase basis"
    # earning_rate = earning_amount / purchase_amount * 100
    # earning_rate = 13.8%, purchase_amount = 212,733,103 → earning_amount = 29,361,571
    # 즉 sales.amount.krw = earning_amount = 매도차익(순) 이고,
    # 매도대금 총액 = purchase_amount + earning_amount = 212,733,103 + 29,361,571 = 242,094,674

    sell_proceeds = sales_purchase + sales_amount  # 매도대금 총액
    realized_from_profit = sell_proceeds + interest_amount + dividend_amount - sales_purchase
    # = sales_amount + interest_amount + dividend_amount (매수원가 상쇄)

    return {
        "source": "tossctl_profit_summary",
        "매도대금_총액": sell_proceeds,
        "매도차익_순": sales_amount,
        "매도분_매수원가": sales_purchase,
        "배당금": dividend_amount,
        "이자": interest_amount,
        "실현금액_공식": realized_from_profit,
        "earning_rate_pct": earning_rate,
        "total_asset_amount_krw": float((s.get("total_asset_amount") or {}).get("krw") or 0),
        "fetched_at": s.get("fetched_at"),
    }

# ---- Step 5: export orders 기준 체결 금액 ----
def aggregate_from_export_orders():
    rows = load_csv_path(EXPORT_ORDERS)
    if not rows:
        # JSON 배열 형태일 수도 있음
        j = load_json(EXPORT_ORDERS)
        if isinstance(j, list):
            rows = j
        elif isinstance(j, dict):
            rows = j.get("orders") or j.get("data") or []
    buy_sum = 0.0
    sell_sum = 0.0
    for r in rows:
        status = str(r.get("status") or "")
        side = str(r.get("side") or "").lower()
        try:
            qty = float(r.get("filled_quantity") or r.get("quantity") or 0)
            price = float(r.get("average_execution_price") or r.get("price") or 0)
            amt = qty * price
        except Exception:
            continue
        if status == "체결완료" or status.lower() == "filled":
            if side == "buy":
                buy_sum += amt
            elif side == "sell":
                sell_sum += amt
    return {
        "source": "tossctl_export_orders",
        "체결완료_매수금액_합계": buy_sum,
        "체결완료_매도금액_합계": sell_sum,
        "전체주문_건수": len(rows),
    }

# ---- Step 6: 총자산 기준금액 계산 ----
def compute_baseline(agg_transactions, agg_profit, agg_orders):
    # 사용자 공식
    # 실현금액 = 매도금액 + 이자 + 배당금 - 매수금액
    # 토스 원장의 "매도금액/매수금액"은 거래 금액 기준.
    # profit summary 는 매도대금 총액과 매도분 매수원가를 제공.
    # 두 소스를 어떻게 결합할지가 핵심.

    tx = agg_transactions  # transactions 집계 (KR+US trade+cash)
    pf = agg_profit        # profit summary 집계

    if not pf:
        return {"오류": "profit summary 없음"}

    # ---- 안 A: tossctl profit 기준 (전체 누적, 가장 완전) ----
    # 실현금액 = 매도대금총액 + 이자 + 배당금 - 매도분매수원가
    sell_all = pf["매도대금_총액"]
    buy_sold = pf["매도분_매수원가"]
    interest_all = pf["이자"]
    dividend_all = pf["배당금"]
    realized_A = sell_all + interest_all + dividend_all - buy_sold
    # 총 매수금액 = 매도분 매수원가 + 현재 보유중인 종목의 매수원가
    # 현재 보유 매수원가는 transactions 에는 없고 positions 에 있음 → 별도 처리 필요.
    # 이 계산 단계에서는 tossctl profit 이 제공하는 범위만 사용.
    baseline_A = buy_sold - sell_all + realized_A  # = interest + dividend (??)
    # 실제: baseline = 총매수 - 총매도 + 실현 = buy_all - sell_all + (sell_all + int + div - buy_sold)
    # = buy_all - buy_sold + interest + dividend
    # buy_all 을 모르므로 이 단계는 보류.

    # ---- 안 B: transactions 원장 기준 (전체 기간, 200일×N 구간) ----
    # 매도금액(tx) + 이자(tx) + 배당금(tx) - 매수금액(tx)
    sell_tx = tx.get("매도금액_합계", 0)
    buy_tx = tx.get("매수금액_합계", 0)
    int_tx = tx.get("이자_합계", 0)
    div_tx = tx.get("배당금_합계", 0)
    realized_B = sell_tx + int_tx + div_tx - buy_tx

    # 총자산 기준금액 = 총 매수금액 - 총 매도금액 + 총 실현금액
    # = buy_tx - sell_tx + realized_B
    # = buy_tx - sell_tx + (sell_tx + int_tx + div_tx - buy_tx)
    # = int_tx + div_tx
    # → 이렇게 하면 보유종목 매수원가가 빠지므로 의미 있는 '현 투자금액'이 안 나옴.
    # 따라서 '총 매수금액'에 현재 보유분 매수원가를 추가해야 함.

    # ---- 현 보유 매수원가: dashboard-data.json 의 full_positions 매입총액 ----
    held_purchase = 0.0
    try:
        from pathlib import Path
        dd_path = Path("/Volumes/web/toss/dashboard-data.json")
        if dd_path.exists():
            dd = json.loads(dd_path.read_text(encoding="utf-8"))
            positions = dd.get("full_positions") or dd.get("positions") or []
            for p in positions:
                # 매입금액 필드명 후보: purchase_amount, 매입금액, average_cost, cost_basis 등
                for k in ("purchase_amount", "매입금액", "cost", "cost_basis", "average_cost", "avg_price"):
                    v = p.get(k)
                    if isinstance(v, (int, float)) and v > 0:
                        held_purchase += v
                        break
    except Exception as e:
        log(f"현 보유 매수원가 파악 실패: {e}")

    # 최종 계산 (안 B + 보유분)
    total_buy_B = buy_tx + held_purchase
    total_sell_B = sell_tx
    realized_B2 = sell_tx + int_tx + div_tx - buy_tx  # tossctl 거래 원장 기준 실현
    baseline_B = total_buy_B - total_sell_B + realized_B2
    # = (buy_tx + held) - sell_tx + (sell_tx + int_tx + div_tx - buy_tx)
    # = held_purchase + int_tx + div_tx

    # ---- 안 C: tossctl profit (전체 누적) + 현 보유 매수원가 ----
    total_buy_C = buy_sold + held_purchase
    total_sell_C = sell_all
    realized_C = sell_all + interest_all + dividend_all - buy_sold
    baseline_C = total_buy_C - total_sell_C + realized_C
    # = (buy_sold + held) - sell_all + (sell_all + int + div - buy_sold)
    # = held_purchase + interest_all + dividend_all

    return {
        "계산_설명": "총자산 기준금액(현 투자금액) = 총 매수금액 - 총 매도금액 + 총 실현금액",
        "공식_실현금액": "매도금액 + 이자 + 배당금 - 매수금액",
        "옵션_A_이익요약_기준": {
            "총_매수금액": total_buy_C,
            "총_매도금액": total_sell_C,
            "총_실현금액": realized_C,
            "총자산_기준금액": baseline_C,
            "내역": "tossctl profit(overall) + dashboard 보유 매입금액",
        },
        "옵션_B_거래원장_기준": {
            "총_매수금액": total_buy_B,
            "총_매도금액": total_sell_B,
            "총_실현금액": realized_B2,
            "총자산_기준금액": baseline_B,
            "내역": "transactions(전체 구간) + dashboard 보유 매입금액",
        },
        "현_보유_매입금액": held_purchase,
        "주의": "두 옵션 모두 '현재 보유 중인 종목의 평가금액'이 아니라 '매수원가 기준' 현 투자금액이다.",
    }

# ---- 메인 ----

def main():
    log("========== tossctl 수집 + 계산 시작 ==========")
    if not check_auth():
        log("인증 확인 실패 - 진행 중단")
        sys.exit(1)

    # 1. profit 계열
    collect_profit()

    # 1b. export orders
    collect_export_orders()

    # 2. transactions 전체 기간
    collect_transactions_full()

    # 3. 집계
    log("=== 집계 ===")
    agg_profit = aggregate_from_profit_summary()

    # transactions 4종 집계 병합
    tx_parts = []
    for path, market, ftype in [
        (TX_KR_TRADE, "kr", "trade"),
        (TX_US_TRADE, "us", "trade"),
        (TX_KR_CASH, "kr", "cash"),
        (TX_US_CASH, "us", "cash"),
    ]:
        rows = load_json(path) or []
        if rows:
            tx_parts.append((f"{market}/{ftype}", rows))
    if tx_parts:
        combined = []
        for label, rows in tx_parts:
            combined.extend(rows)
            log(f"집계 대상 {label}: {len(rows)}건")
        agg_tx = aggregate_from_rows(combined, "transactions(kr+us, trade+cash)")
    else:
        agg_tx = {"소스": "none", "매도금액_합계": 0, "매수금액_합계": 0, "배당금_합계": 0, "이자_합계": 0}

    agg_orders = aggregate_from_export_orders()

    log(f"profit 요약: {json.dumps(agg_profit, ensure_ascii=False) if agg_profit else '없음'}")
    log(f"transactions 집계: {json.dumps(agg_tx, ensure_ascii=False)}")
    log(f"export orders 집계: {json.dumps(agg_orders, ensure_ascii=False)}")

    # 4. 총자산 기준금액 계산
    log("=== 총자산 기준금액 계산 ===")
    baseline = compute_baseline(agg_tx, agg_profit, agg_orders)

    # 5. 결과 저장
    result = {
        "계산시각_kst": datetime.now(timezone(timedelta(hours=9))).isoformat(),
        "입력소스_버전": {
            "tossctl_profit_summary": {"존재": PROFIT_SUMMARY.exists(), "size": PROFIT_SUMMARY.stat().st_size if PROFIT_SUMMARY.exists() else 0},
            "tossctl_export_orders": {"존재": EXPORT_ORDERS.exists(), "size": EXPORT_ORDERS.stat().st_size if EXPORT_ORDERS.exists() else 0},
            "transactions_kr_trade_full": {"존재": TX_KR_TRADE.exists(), "size": TX_KR_TRADE.stat().st_size if TX_KR_TRADE.exists() else 0},
            "transactions_us_trade_full": {"존재": TX_US_TRADE.exists(), "size": TX_US_TRADE.stat().st_size if TX_US_TRADE.exists() else 0},
            "transactions_kr_cash_full": {"존재": TX_KR_CASH.exists(), "size": TX_KR_CASH.stat().st_size if TX_KR_CASH.exists() else 0},
            "transactions_us_cash_full": {"존재": TX_US_CASH.exists(), "size": TX_US_CASH.stat().st_size if TX_US_CASH.exists() else 0},
        },
        "aggregate_profit_summary": agg_profit,
        "aggregate_transactions": agg_tx,
        "aggregate_export_orders": agg_orders,
        "총자산_기준금액_계산": baseline,
    }
    save_json(result, RESULT)

    # 6. 대시보드 반영 예정 플래그만 기록 (실제 반영은 다음 단계에서 판단)
    log("========== 수집 + 계산 완료 ==========")
    log(f"결과: {RESULT.name}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
