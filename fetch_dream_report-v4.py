# -*- coding: utf-8 -*-
"""
台股夢幻報表 — GitHub Actions 自動抓取腳本 (v4 防 403 熔斷保護版)
更新重點 (相較於 v3):
1. 拉長 FinMind 請求間隔至 1.2 秒 (有 Token) / 1.5 秒 (無 Token)，降低短時間突發流量觸發 403/WAF 的風險。
2. 加入 402 / 403 / 429 熔斷機制 (RateLimitExceeded)：一旦觸發限流或阻擋，立即停止後續所有請求，
   且絕不覆蓋既有的 data/{stock_id}.json。
3. 合併更新 manifest.json：未在本輪成功更新的個股會保留原本的紀錄，不會遺失。
4. 支援環境變數：FINMIND_TOKEN、STOCK_ID、FINMIND_SLEEP_SEC、SKIP_TODAY (設為 1 可跳過今日已更新個股)。
"""

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
import requests

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
TWSE_BASIC_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TWSE_BWIBBU_URL = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"

DATA_DIR = Path("data")
STOCKS_FILE = Path("stocks.txt")
DEFAULT_STOCKS = ["1605", "2330", "2327", "2308"]

FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()
DEFAULT_SLEEP = 1.2 if FINMIND_TOKEN else 1.5
FINMIND_SLEEP_SEC = float(os.environ.get("FINMIND_SLEEP_SEC", str(DEFAULT_SLEEP)))
SKIP_TODAY = os.environ.get("SKIP_TODAY", "0").strip() == "1"

START_DATE = (datetime.now() - timedelta(days=540)).strftime("%Y-%m-%d")
SHORT_START = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
INST_START = (datetime.now() - timedelta(days=45)).strftime("%Y-%m-%d")


class RateLimitExceeded(RuntimeError):
    """遇到 FinMind 402/403/429 限流或封鎖時拋出，用於立即熔斷。"""


def safe_float(val, default=None):
    if val is None or val == "" or val == "-" or val == "N/A":
        return default
    try:
        return float(str(val).replace(",", "").strip())
    except ValueError:
        return default


def load_watchlist():
    single_id = os.environ.get("STOCK_ID", "").strip()
    stocks = []
    if STOCKS_FILE.exists():
        for line in STOCKS_FILE.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                stocks.append(s)
    else:
        stocks = DEFAULT_STOCKS.copy()
    if single_id and single_id not in stocks:
        stocks.insert(0, single_id)
    return stocks


def fetch_json(url, params=None, sleep_sec=0.0):
    if sleep_sec > 0:
        time.sleep(sleep_sec)
    try:
        resp = requests.get(url, params=params, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code in (402, 403, 429):
            raise RateLimitExceeded(f"HTTP {resp.status_code} ({url})")
        resp.raise_for_status()
        return resp.json()
    except RateLimitExceeded:
        raise
    except Exception as e:
        print(f"[WARN] 請求失敗 ({url}): {e}")
        return None


def fetch_finmind(dataset, stock_id="", start_date=START_DATE):
    params = {"dataset": dataset}
    if stock_id:
        params["data_id"] = stock_id
    if start_date:
        params["start_date"] = start_date
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN

    if FINMIND_SLEEP_SEC > 0:
        time.sleep(FINMIND_SLEEP_SEC)

    try:
        resp = requests.get(FINMIND_URL, params=params, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
        if resp.status_code in (402, 403, 429):
            raise RateLimitExceeded(
                f"FinMind 回傳 HTTP {resp.status_code} ({dataset} / {stock_id or 'ALL'})，觸發熔斷保護。"
            )
        resp.raise_for_status()
        payload = resp.json()
    except RateLimitExceeded:
        raise
    except Exception as e:
        print(f"[WARN] FinMind 請求例外 ({dataset} / {stock_id or 'ALL'}): {e}")
        return []

    status = payload.get("status")
    msg = str(payload.get("msg", ""))
    if status in (402, 403, 429) or "upper limit" in msg.lower():
        raise RateLimitExceeded(f"FinMind 額度/權限受限 (status={status}, msg={msg})，觸發熔斷保護。")
    if status != 200:
        print(f"[WARN] FinMind {dataset} ({stock_id}) 錯誤: {msg}")
        return []
    return payload.get("data", [])


def group_by_date(rows, date_key="date"):
    if not rows:
        return {}, []
    dates = sorted({r.get(date_key, "") for r in rows if r.get(date_key)})
    by_date = {}
    for r in rows:
        d = r.get(date_key, "")
        name = r.get("origin_name") or r.get("type") or ""
        by_date.setdefault(d, {})[name] = safe_float(r.get("value"), 0.0)
    return by_date, dates


def find_metric(mapping, keywords):
    for kw in keywords:
        for k, v in mapping.items():
            if kw in k:
                return v
    return None


def calc_auto_score(op_margin, net_margin, yoy_rev, pe, pb):
    score = 5.0
    if op_margin is not None:
        if op_margin >= 15:
            score += 1.5
        elif op_margin >= 5:
            score += 0.7
        elif op_margin < 0:
            score -= 1.5
    if net_margin is not None:
        if net_margin >= 10:
            score += 1.0
        elif net_margin >= 3:
            score += 0.4
        elif net_margin < 0:
            score -= 1.0
    if yoy_rev is not None:
        if yoy_rev >= 20:
            score += 1.2
        elif yoy_rev >= 5:
            score += 0.5
        elif yoy_rev <= -15:
            score -= 1.0
    if pe is not None and pe > 0:
        if pe <= 12:
            score += 0.8
        elif pe >= 30:
            score -= 0.5
    if pb is not None and pb > 0:
        if pb <= 1.2:
            score += 0.5
    return round(max(1.0, min(10.0, score)), 1)


def is_already_updated_today(stock_id):
    p = DATA_DIR / f"{stock_id}.json"
    if not p.exists():
        return False
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        old = json.loads(p.read_text(encoding="utf-8"))
        return str(old.get("updated_at", "")).startswith(today)
    except Exception:
        return False


def build_stock_report(stock_id, fm_info_map, twse_basic_map, twse_bwibbu_map):
    print(f"=== [FinMind] 處理 {stock_id} ===")
    fm_info = fm_info_map.get(stock_id, {})
    tw_basic = twse_basic_map.get(stock_id, {})
    tw_snap = twse_bwibbu_map.get(stock_id, {})

    # 1. 基本資料 (FinMind TaiwanStockInfo 為主，TWSE OpenAPI 補實收資本額與經營項目)
    company_name = fm_info.get("stock_name") or tw_basic.get("公司簡稱") or tw_basic.get("公司名稱") or stock_id
    cap_raw = safe_float(tw_basic.get("實收資本額"), None)
    paid_in_capital_m = round(cap_raw / 1_000_000, 1) if cap_raw else None
    business_desc = tw_basic.get("主要經營業務") or fm_info.get("industry_category") or ""

    # 2. 抓取 FinMind 各大資料集 (遇到 402/403/429 會直接向上拋出 RateLimitExceeded，不寫入空殼)
    per_rows = fetch_finmind("TaiwanStockPER", stock_id, START_DATE)
    rev_rows = fetch_finmind("TaiwanStockMonthRevenue", stock_id, START_DATE)
    bs_rows = fetch_finmind("TaiwanStockBalanceSheet", stock_id, START_DATE)
    is_rows = fetch_finmind("TaiwanStockFinancialStatements", stock_id, START_DATE)
    cf_rows = fetch_finmind("TaiwanStockCashFlowsStatement", stock_id, START_DATE)
    sh_rows = fetch_finmind("TaiwanStockShareholding", stock_id, SHORT_START)
    inst_rows = fetch_finmind("TaiwanStockInstitutionalInvestorsBuySell", stock_id, INST_START)
    margin_rows = fetch_finmind("TaiwanStockMarginPurchaseShortSale", stock_id, INST_START)

    # 3. 評價 (PE / PB / 殖利率)
    pe = pb = div_yield = None
    pe_pb_band = []
    if per_rows:
        for r in per_rows[-60:]:
            pe_pb_band.append({
                "date": r.get("date"),
                "pe": safe_float(r.get("PER"), None),
                "pb": safe_float(r.get("PBR"), None),
                "yield": safe_float(r.get("dividend_yield"), None),
            })
        last_per = per_rows[-1]
        pe = safe_float(last_per.get("PER"), None)
        pb = safe_float(last_per.get("PBR"), None)
        div_yield = safe_float(last_per.get("dividend_yield"), None)
    if pe is None:
        pe = safe_float(tw_snap.get("PEratio"), None)
    if pb is None:
        pb = safe_float(tw_snap.get("PBratio"), None)
    if div_yield is None:
        div_yield = safe_float(tw_snap.get("DividendYield"), None)

    # 4. 外資持股比率 (%)
    foreign_pct = None
    if sh_rows:
        foreign_pct = safe_float(sh_rows[-1].get("ForeignInvestmentSharesRatio"), None)

    # 5. 近 20 個交易日三大法人買賣超彙總 (張)
    inst_summary = {"foreign_net_lots": 0, "trust_net_lots": 0, "dealer_net_lots": 0}
    if inst_rows:
        all_dates = sorted({r.get("date", "") for r in inst_rows if r.get("date")})
        recent_20 = set(all_dates[-20:])
        for r in inst_rows:
            if r.get("date") not in recent_20:
                continue
            net_lots = ((safe_float(r.get("buy"), 0) or 0) - (safe_float(r.get("sell"), 0) or 0)) / 1000.0
            nm = r.get("name", "")
            if "Foreign" in nm or "外資" in nm:
                inst_summary["foreign_net_lots"] += net_lots
            elif "Trust" in nm or "投信" in nm:
                inst_summary["trust_net_lots"] += net_lots
            elif "Dealer" in nm or "自營" in nm:
                inst_summary["dealer_net_lots"] += net_lots
    inst_summary = {k: round(v, 0) for k, v in inst_summary.items()}

    # 6. 融資使用率 (%)
    margin_ratio = margin_bal = None
    if margin_rows:
        lm = margin_rows[-1]
        margin_bal = safe_float(lm.get("MarginPurchaseTodayBalance"), None)
        margin_lim = safe_float(lm.get("MarginPurchaseLimit"), None)
        if margin_bal is not None and margin_lim and margin_lim > 0:
            margin_ratio = round((margin_bal / margin_lim) * 100.0, 2)

    # 7. 月營收 (近 12 個月 + MoM / YoY)
    revenue_12m = []
    latest_yoy = None
    if rev_rows:
        rev_sorted = sorted(rev_rows, key=lambda x: (x.get("revenue_year", 0), x.get("revenue_month", 0)))
        lookup = {(r["revenue_year"], r["revenue_month"]): safe_float(r.get("revenue"), 0) for r in rev_sorted}
        for r in rev_sorted[-12:]:
            y, m = r["revenue_year"], r["revenue_month"]
            cur = safe_float(r.get("revenue"), 0)
            py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
            prev_val = lookup.get((py, pm))
            yoy_val = lookup.get((y - 1, m))
            mom = round(((cur - prev_val) / prev_val) * 100.0, 2) if prev_val else None
            yoy = round(((cur - yoy_val) / yoy_val) * 100.0, 2) if yoy_val else None
            revenue_12m.append({
                "period": f"{y}/{m:02d}",
                "revenue_k": round(cur / 1000.0, 0),
                "mom_pct": mom,
                "yoy_pct": yoy,
            })
        latest_yoy = revenue_12m[-1]["yoy_pct"]

    # 8. 資產負債表 / 損益表 / 現金流量表
    bs_by_date, bs_dates = group_by_date(bs_rows)
    is_by_date, is_dates = group_by_date(is_rows)
    cf_by_date, cf_dates = group_by_date(cf_rows)

    assets_trend = []
    bs_latest = []
    for d in bs_dates[-5:]:
        bm = bs_by_date.get(d, {})
        assets_trend.append({
            "date": d,
            "total_assets_k": round((find_metric(bm, ["資產總計", "TotalAssets"]) or 0) / 1000.0, 0),
            "total_liab_k": round((find_metric(bm, ["負債總計", "Liabilities"]) or 0) / 1000.0, 0),
            "inventory_k": round((find_metric(bm, ["存貨", "Inventories"]) or 0) / 1000.0, 0),
            "cash_k": round((find_metric(bm, ["現金及約當現金", "CashAndCashEquivalents"]) or 0) / 1000.0, 0),
        })
    if bs_dates:
        ld = bs_dates[-1]
        for k, v in list(bs_by_date[ld].items())[:30]:
            bs_latest.append({"name": k, "date": ld, "value_k": round(v / 1000.0, 0)})

    operating_margin = net_margin = inventory_days = None
    if is_dates:
        ism = is_by_date[is_dates[-1]]
        rev_q = find_metric(ism, ["營業收入合計", "Revenue"])
        op_inc = find_metric(ism, ["營業利益", "OperatingIncome"])
        net_inc = find_metric(ism, ["歸屬於母公司", "IncomeAfterTaxes"])
        cogs = find_metric(ism, ["營業成本合計", "CostOfGoodsSold"])
        if rev_q and rev_q != 0:
            if op_inc is not None:
                operating_margin = round((op_inc / rev_q) * 100.0, 2)
            if net_inc is not None:
                net_margin = round((net_inc / rev_q) * 100.0, 2)
        if cogs and cogs > 0 and bs_dates:
            latest_inv = find_metric(bs_by_date[bs_dates[-1]], ["存貨", "Inventories"])
            if latest_inv is not None:
                inventory_days = round((latest_inv / cogs) * 90.0, 1)

    cf_summary = []
    for d in cf_dates[-6:]:
        cfm = cf_by_date.get(d, {})
        ocf = find_metric(cfm, ["營業活動之淨現金", "CashFlowsFromOperatingActivities"]) or 0
        icf = find_metric(cfm, ["投資活動之淨現金", "CashProvidedByInvestingActivities"]) or 0
        cf_summary.append({
            "date": d,
            "ocf_k": round(ocf / 1000.0, 0),
            "icf_k": round(icf / 1000.0, 0),
            "fcf_k": round((ocf + icf) / 1000.0, 0),
        })

    auto_score = calc_auto_score(operating_margin, net_margin, latest_yoy, pe, pb)

    return {
        "stock_id": stock_id,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_mode": "finmind_primary_github_actions",
        "auto_metrics": {
            "company_name": company_name,
            "paid_in_capital_m": paid_in_capital_m,
            "business_desc": business_desc,
            "auto_score": auto_score,
            "pe": pe,
            "pb": pb,
            "dividend_yield": div_yield,
            "foreign_pct": foreign_pct,
            "margin_ratio": margin_ratio,
            "margin_balance_lots": margin_bal,
            "inventory_days": inventory_days,
            "operating_margin": operating_margin,
            "net_margin": net_margin,
            "latest_rev_yoy": latest_yoy,
        },
        "inst_summary_20d": inst_summary,
        "revenue_12m": revenue_12m,
        "assets_trend": assets_trend,
        "bs_latest": bs_latest,
        "pe_pb_band": pe_pb_band,
        "cf_summary": cf_summary,
    }


def load_existing_manifest_map():
    manifest_path = DATA_DIR / "manifest.json"
    if not manifest_path.exists():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return {str(item.get("stock_id")): item for item in data.get("stocks", []) if item.get("stock_id")}
    except Exception:
        return {}


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    watchlist = load_watchlist()
    print(
        f"本次 FinMind 自動更新清單：共 {len(watchlist)} 檔 | "
        f"Token 已設定: {bool(FINMIND_TOKEN)} | 請求間隔: {FINMIND_SLEEP_SEC}s | SKIP_TODAY: {SKIP_TODAY}"
    )

    # 先讀取既有 manifest，確保熔斷時不會洗掉先前成功更新的個股
    manifest_map = load_existing_manifest_map()
    updated_count = 0
    aborted_reason = None

    try:
        fm_info_list = fetch_finmind("TaiwanStockInfo", start_date="")
    except RateLimitExceeded as e:
        print(f"[STOP] 抓取 TaiwanStockInfo 時觸發熔斷：{e}")
        print("[STOP] 本輪不更新任何檔案，請於 1 小時後或額度重置後再重試。")
        return

    fm_info_map = {str(r.get("stock_id", "")).strip(): r for r in fm_info_list if r.get("stock_id")}

    twse_basic_raw = fetch_json(TWSE_BASIC_URL) or []
    twse_basic_map = {str(r.get("公司代號", "")).strip(): r for r in twse_basic_raw if isinstance(r, dict)}

    twse_bwibbu_raw = fetch_json(TWSE_BWIBBU_URL) or []
    twse_bwibbu_map = {str(r.get("Code", "")).strip(): r for r in twse_bwibbu_raw if isinstance(r, dict)}

    for sid in watchlist:
        if SKIP_TODAY and is_already_updated_today(sid):
            print(f"[SKIP] {sid} 今日已更新過，略過。")
            continue
        try:
            report = build_stock_report(sid, fm_info_map, twse_basic_map, twse_bwibbu_map)
        except RateLimitExceeded as e:
            aborted_reason = str(e)
            print(f"[STOP] {aborted_reason}")
            print(f"[STOP] 已保護 {sid} 的舊檔不被覆蓋，提前結束本輪更新。")
            break

        out_path = DATA_DIR / f"{sid}.json"
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest_map[sid] = {
            "stock_id": sid,
            "company_name": report["auto_metrics"]["company_name"],
            "updated_at": report["updated_at"],
            "auto_score": report["auto_metrics"]["auto_score"],
        }
        updated_count += 1
        print(f"  -> 已寫入 {out_path}")

    # 依 watchlist 順序輸出 manifest.json (保留既有紀錄)
    ordered_stocks = [manifest_map[s] for s in watchlist if s in manifest_map]
    for s, item in manifest_map.items():
        if s not in watchlist:
            ordered_stocks.append(item)

    manifest = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_mode": "finmind_primary_github_actions",
        "last_run_updated_count": updated_count,
        "last_run_aborted_reason": aborted_reason,
        "stocks": ordered_stocks,
    }
    (DATA_DIR / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"manifest.json 更新完成（本輪更新 {updated_count} 檔）。")


if __name__ == "__main__":
    main()
