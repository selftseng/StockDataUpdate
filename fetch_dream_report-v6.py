# -*- coding: utf-8 -*-
"""
台股夢幻報表 — GitHub Actions 自動抓取腳本 (v6 完整四大財報表 + 增量快取 + 防 403 熔斷版)

相較於 v5 的新增重點：
1. 預設觀察清單更新為使用者指定的 48 檔個股。
2. 修正 group_by_date()：同時索引 FinMind 的英文代碼 (type) 與中文名稱 (origin_name)，
   解決「資產總計與存貨趨勢」因科目名稱差異出現 0 或空白的問題。
3. 新增完整財務報表矩陣輸出 (financial_statements)，供 Web GUI 直接渲染表格：
   - income_quarterly：季度損益表（近 8 季，單位：千元）
   - income_annual：年度損益表（依同年度各季加總，自動標註未滿 4 季者為 YTD，單位：千元）
   - balance_sheet：資產負債表（近 6 季，單位：千元）
   - cash_flow：現金流量表（近 6 季，單位：千元）
4. 完整保留 v5 增量快取 (cache_meta) 與 v4 的 402/403/429 熔斷保護機制。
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
STOCKS_FILE = Path("stocks-v2.txt")
STOCK_INFO_CACHE = DATA_DIR / "stock_info_cache.json"
DEFAULT_STOCKS = ["3017", "3324", "2383", "6274", "2368", "3037", "3715", "2059", "8210", "3533", "2308", "2301", "1519", "1503", "1513", "1514", "2357", "3008", "2327", "2492", "3026", "6173", "2478", "2472", "2375", "6449", "2634", "8033", "5222", "1301", "1303", "1326", "6505", "2002", "1101", "1216", "2912", "2207", "2603", "2609", "2618", "1476", "1477", "9921", "2049", "1590", "1536", "4576"]

FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()
DEFAULT_SLEEP = 1.2 if FINMIND_TOKEN else 1.5
FINMIND_SLEEP_SEC = float(os.environ.get("FINMIND_SLEEP_SEC", str(DEFAULT_SLEEP)))
SKIP_TODAY = os.environ.get("SKIP_TODAY", "0").strip() == "1"
INFO_CACHE_DAYS = int(os.environ.get("INFO_CACHE_DAYS", "7"))

TODAY = datetime.now()
TODAY_STR = TODAY.strftime("%Y-%m-%d")
# 拉長至約 3 年 (1100 天) 以便彙整多年度損益表
FS_START_DATE = (TODAY - timedelta(days=1100)).strftime("%Y-%m-%d")
START_DATE = (TODAY - timedelta(days=540)).strftime("%Y-%m-%d")
SHORT_START = (TODAY - timedelta(days=90)).strftime("%Y-%m-%d")
INST_START = (TODAY - timedelta(days=45)).strftime("%Y-%m-%d")


class RateLimitExceeded(RuntimeError):
    """遇到 FinMind 402/403/429 限流或封鎖時拋出，用於立即熔斷。"""


def safe_float(val, default=None):
    if val is None or val == "" or val == "-" or val == "N/A":
        return default
    try:
        return float(str(val).replace(",", "").strip())
    except ValueError:
        return default


def roc_to_iso_date(roc_str):
    if not roc_str:
        return ""
    s = str(roc_str).strip().replace("/", "").replace("-", "")
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911}-{s[3:5]}-{s[5:7]}"
    return str(roc_str).strip()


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


def expected_latest_fs_quarter(dt=None):
    dt = dt or TODAY
    y, m, d = dt.year, dt.month, dt.day
    if (m, d) >= (11, 15):
        return f"{y}-09-30"
    if (m, d) >= (8, 15):
        return f"{y}-06-30"
    if (m, d) >= (5, 16):
        return f"{y}-03-31"
    if (m, d) >= (4, 1):
        return f"{y - 1}-12-31"
    return f"{y - 1}-09-30"


def expected_latest_rev_period(dt=None):
    dt = dt or TODAY
    first_of_this_month = dt.replace(day=1)
    last_month = first_of_this_month - timedelta(days=1)
    if dt.day >= 11:
        return last_month.strftime("%Y/%m")
    two_months_ago = last_month.replace(day=1) - timedelta(days=1)
    return two_months_ago.strftime("%Y/%m")


def next_day_str(date_str):
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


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


def load_stock_info_map():
    if STOCK_INFO_CACHE.exists():
        try:
            cache = json.loads(STOCK_INFO_CACHE.read_text(encoding="utf-8"))
            cached_at = datetime.strptime(cache.get("updated_at", "2000-01-01"), "%Y-%m-%d")
            if (TODAY - cached_at).days < INFO_CACHE_DAYS and cache.get("data"):
                print(f"[CACHE] 使用本地 stock_info_cache.json（更新於 {cache['updated_at']}）")
                return cache["data"]
        except Exception:
            pass

    print("[FETCH] 下載 FinMind TaiwanStockInfo 並建立快取...")
    fm_info_list = fetch_finmind("TaiwanStockInfo", start_date="")
    fm_info_map = {str(r.get("stock_id", "")).strip(): r for r in fm_info_list if r.get("stock_id")}
    if fm_info_map:
        STOCK_INFO_CACHE.write_text(
            json.dumps({"updated_at": TODAY_STR, "data": fm_info_map}, ensure_ascii=False),
            encoding="utf-8",
        )
    return fm_info_map


def load_existing_report(stock_id):
    p = DATA_DIR / f"{stock_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def upsert_list(existing, new_items, key_name, max_len):
    merged = {}
    for item in (existing or []):
        k = item.get(key_name)
        if k:
            merged[k] = item
    for item in (new_items or []):
        k = item.get(key_name)
        if k:
            merged[k] = item
    ordered = [merged[k] for k in sorted(merged.keys())]
    return ordered[-max_len:]


def group_by_date(rows, date_key="date"):
    """同時以 FinMind 英文代碼 (type) 與中文名稱 (origin_name) 索引，避免科目對映失誤。"""
    if not rows:
        return {}, []
    dates = sorted({r.get(date_key, "") for r in rows if r.get(date_key)})
    by_date = {}
    for r in rows:
        d = r.get(date_key, "")
        val = safe_float(r.get("value"), 0.0)
        t_name = r.get("type") or ""
        o_name = r.get("origin_name") or ""
        bucket = by_date.setdefault(d, {})
        if t_name:
            bucket[t_name] = val
        if o_name:
            bucket[o_name] = val
    return by_date, dates


def find_metric(mapping, keywords):
    for kw in keywords:
        if kw in mapping:
            return mapping[kw]
    for kw in keywords:
        for k, v in mapping.items():
            if kw in k:
                return v
    return None


def build_statement_matrix(rows, max_periods=6, divide_by_1000=True, skip_eps_div=True):
    """將 FinMind 財報長表轉為前端易渲染的矩陣：{"periods": [...], "rows": [{"type": ..., "name": ..., "values": [...]}]}"""
    if not rows:
        return {"periods": [], "rows": []}
    all_dates = sorted({r.get("date", "") for r in rows if r.get("date")})
    periods = all_dates[-max_periods:]
    period_set = set(periods)

    # 維持 FinMind 原始科目出現順序
    item_order = []
    seen = set()
    value_map = {}
    for r in rows:
        d = r.get("date", "")
        if d not in period_set:
            continue
        t = str(r.get("type") or "").strip()
        n = str(r.get("origin_name") or t).strip()
        if not t and not n:
            continue
        key = t or n
        if key not in seen:
            seen.add(key)
            item_order.append((key, n))
        v = safe_float(r.get("value"), None)
        if v is not None and divide_by_1000:
            if not (skip_eps_div and (key.upper() == "EPS" or "每股盈餘" in n)):
                v = round(v / 1000.0, 0)
            else:
                v = round(v, 2)
        value_map.setdefault(key, {})[d] = v

    out_rows = []
    for key, n in item_order:
        vals = [value_map.get(key, {}).get(p) for p in periods]
        if any(x is not None for x in vals):
            out_rows.append({"type": key, "name": n, "values": vals})
    return {"periods": periods, "rows": out_rows}


def build_annual_income_matrix(is_rows, max_years=4):
    """將季度損益表依年度彙總為年度損益表；未滿 4 季之年度會標註 (Q1-Qx)。"""
    if not is_rows:
        return {"periods": [], "rows": []}
    by_year_dates = {}
    item_order = []
    seen = set()
    raw_map = {}  # key -> year -> sum

    for r in is_rows:
        d = str(r.get("date", ""))
        if len(d) < 4 or not d[:4].isdigit():
            continue
        yr = d[:4]
        by_year_dates.setdefault(yr, set()).add(d)
        t = str(r.get("type") or "").strip()
        n = str(r.get("origin_name") or t).strip()
        if not t and not n:
            continue
        key = t or n
        if key not in seen:
            seen.add(key)
            item_order.append((key, n))
        v = safe_float(r.get("value"), None)
        if v is not None:
            raw_map.setdefault(key, {})[(yr, d)] = v

    years = sorted(by_year_dates.keys())[-max_years:]
    period_labels = []
    for yr in years:
        q_cnt = len(by_year_dates[yr])
        period_labels.append(f"{yr}年" if q_cnt >= 4 else f"{yr} YTD ({q_cnt}季)")

    out_rows = []
    for key, n in item_order:
        is_eps = (key.upper() == "EPS" or "每股盈餘" in n)
        vals = []
        for yr in years:
            q_vals = [raw_map.get(key, {}).get((yr, d)) for d in sorted(by_year_dates[yr])]
            q_vals = [x for x in q_vals if x is not None]
            if not q_vals:
                vals.append(None)
            else:
                total = sum(q_vals)
                vals.append(round(total, 2) if is_eps else round(total / 1000.0, 0))
        if any(x is not None for x in vals):
            out_rows.append({"type": key, "name": n, "values": vals})
    return {"periods": period_labels, "rows": out_rows}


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


def build_stock_report(stock_id, fm_info_map, twse_basic_map, twse_bwibbu_map):
    old = load_existing_report(stock_id) or {}
    old_meta = old.get("cache_meta", {})
    old_metrics = old.get("auto_metrics", {})
    old_fs = old.get("financial_statements", {})
    is_first_run = not bool(old)

    mode_label = "首次全量抓取" if is_first_run else "增量快取更新"
    print(f"=== [{mode_label}] {stock_id} ===")

    fm_info = fm_info_map.get(stock_id, {})
    tw_basic = twse_basic_map.get(stock_id, {})
    tw_snap = twse_bwibbu_map.get(stock_id, {})

    company_name = (
        fm_info.get("stock_name")
        or tw_basic.get("公司簡稱")
        or tw_basic.get("公司名稱")
        or old_metrics.get("company_name")
        or stock_id
    )
    cap_raw = safe_float(tw_basic.get("實收資本額"), None)
    paid_in_capital_m = round(cap_raw / 1_000_000, 1) if cap_raw else old_metrics.get("paid_in_capital_m")
    business_desc = (
        tw_basic.get("主要經營業務")
        or fm_info.get("industry_category")
        or old_metrics.get("business_desc")
        or ""
    )

    # ---------- 1. PE / PB / 殖利率 ----------
    pe_pb_band = old.get("pe_pb_band", [])
    if len(pe_pb_band) < 10:
        per_rows = fetch_finmind("TaiwanStockPER", stock_id, START_DATE)
        new_per = [
            {
                "date": r.get("date"),
                "pe": safe_float(r.get("PER"), None),
                "pb": safe_float(r.get("PBR"), None),
                "yield": safe_float(r.get("dividend_yield"), None),
            }
            for r in per_rows
            if r.get("date")
        ]
        pe_pb_band = upsert_list(pe_pb_band, new_per, "date", 60)

    tw_date = roc_to_iso_date(tw_snap.get("Date")) or TODAY_STR
    tw_pe = safe_float(tw_snap.get("PEratio"), None)
    tw_pb = safe_float(tw_snap.get("PBratio"), None)
    tw_yield = safe_float(tw_snap.get("DividendYield"), None)
    if tw_pe is not None or tw_pb is not None:
        pe_pb_band = upsert_list(
            pe_pb_band,
            [{"date": tw_date, "pe": tw_pe, "pb": tw_pb, "yield": tw_yield}],
            "date",
            60,
        )

    last_per = pe_pb_band[-1] if pe_pb_band else {}
    pe = last_per.get("pe", old_metrics.get("pe"))
    pb = last_per.get("pb", old_metrics.get("pb"))
    div_yield = last_per.get("yield", old_metrics.get("dividend_yield"))
    last_per_date = last_per.get("date", old_meta.get("last_per_date", ""))

    # ---------- 2. 外資持股比率 ----------
    foreign_pct = old_metrics.get("foreign_pct")
    last_sh_date = old_meta.get("last_sh_date", "")
    sh_start = next_day_str(last_sh_date) if last_sh_date else SHORT_START
    if sh_start <= TODAY_STR:
        sh_rows = fetch_finmind("TaiwanStockShareholding", stock_id, sh_start)
        if sh_rows:
            foreign_pct = safe_float(sh_rows[-1].get("ForeignInvestmentSharesRatio"), foreign_pct)
            last_sh_date = sh_rows[-1].get("date", last_sh_date)

    # ---------- 3. 三大法人近 20 日買賣超 ----------
    inst_daily = old.get("inst_daily_history", [])
    last_inst_date = old_meta.get("last_inst_date", "")
    inst_start = next_day_str(last_inst_date) if last_inst_date else INST_START
    if inst_start <= TODAY_STR:
        inst_rows = fetch_finmind("TaiwanStockInstitutionalInvestorsBuySell", stock_id, inst_start)
        if inst_rows:
            by_d = {}
            for r in inst_rows:
                d = r.get("date", "")
                if not d:
                    continue
                rec = by_d.setdefault(d, {"date": d, "foreign_net_lots": 0.0, "trust_net_lots": 0.0, "dealer_net_lots": 0.0})
                net_lots = ((safe_float(r.get("buy"), 0) or 0) - (safe_float(r.get("sell"), 0) or 0)) / 1000.0
                nm = r.get("name", "")
                if "Foreign" in nm or "外資" in nm:
                    rec["foreign_net_lots"] += net_lots
                elif "Trust" in nm or "投信" in nm:
                    rec["trust_net_lots"] += net_lots
                elif "Dealer" in nm or "自營" in nm:
                    rec["dealer_net_lots"] += net_lots
            new_inst = [
                {
                    "date": v["date"],
                    "foreign_net_lots": round(v["foreign_net_lots"], 0),
                    "trust_net_lots": round(v["trust_net_lots"], 0),
                    "dealer_net_lots": round(v["dealer_net_lots"], 0),
                }
                for v in by_d.values()
            ]
            inst_daily = upsert_list(inst_daily, new_inst, "date", 20)
            last_inst_date = inst_daily[-1]["date"]

    inst_summary = {
        "foreign_net_lots": round(sum(x.get("foreign_net_lots", 0) for x in inst_daily), 0),
        "trust_net_lots": round(sum(x.get("trust_net_lots", 0) for x in inst_daily), 0),
        "dealer_net_lots": round(sum(x.get("dealer_net_lots", 0) for x in inst_daily), 0),
    }

    # ---------- 4. 融資使用率 ----------
    margin_ratio = old_metrics.get("margin_ratio")
    margin_bal = old_metrics.get("margin_balance_lots")
    last_margin_date = old_meta.get("last_margin_date", "")
    margin_start = next_day_str(last_margin_date) if last_margin_date else INST_START
    if margin_start <= TODAY_STR:
        margin_rows = fetch_finmind("TaiwanStockMarginPurchaseShortSale", stock_id, margin_start)
        if margin_rows:
            lm = margin_rows[-1]
            margin_bal = safe_float(lm.get("MarginPurchaseTodayBalance"), margin_bal)
            margin_lim = safe_float(lm.get("MarginPurchaseLimit"), None)
            if margin_bal is not None and margin_lim and margin_lim > 0:
                margin_ratio = round((margin_bal / margin_lim) * 100.0, 2)
            last_margin_date = lm.get("date", last_margin_date)

    # ---------- 5. 月營收 ----------
    revenue_12m = old.get("revenue_12m", [])
    latest_yoy = old_metrics.get("latest_rev_yoy")
    last_rev_period = old_meta.get("last_rev_period", "")
    exp_rev = expected_latest_rev_period()
    if last_rev_period < exp_rev or len(revenue_12m) < 12:
        rev_rows = fetch_finmind("TaiwanStockMonthRevenue", stock_id, START_DATE)
        if rev_rows:
            rev_sorted = sorted(rev_rows, key=lambda x: (x.get("revenue_year", 0), x.get("revenue_month", 0)))
            lookup = {(r["revenue_year"], r["revenue_month"]): safe_float(r.get("revenue"), 0) for r in rev_sorted}
            new_rev = []
            for r in rev_sorted[-12:]:
                y, m = r["revenue_year"], r["revenue_month"]
                cur = safe_float(r.get("revenue"), 0)
                py, pm = (y - 1, 12) if m == 1 else (y, m - 1)
                prev_val = lookup.get((py, pm))
                yoy_val = lookup.get((y - 1, m))
                mom = round(((cur - prev_val) / prev_val) * 100.0, 2) if prev_val else None
                yoy = round(((cur - yoy_val) / yoy_val) * 100.0, 2) if yoy_val else None
                new_rev.append({
                    "period": f"{y}/{m:02d}",
                    "revenue_k": round(cur / 1000.0, 0),
                    "mom_pct": mom,
                    "yoy_pct": yoy,
                })
            revenue_12m = upsert_list(revenue_12m, new_rev, "period", 12)
            if revenue_12m:
                last_rev_period = revenue_12m[-1]["period"]
                latest_yoy = revenue_12m[-1]["yoy_pct"]

    # ---------- 6. 季報三表 + 完整矩陣 ----------
    assets_trend = old.get("assets_trend", [])
    bs_latest = old.get("bs_latest", [])
    cf_summary = old.get("cf_summary", [])
    financial_statements = old_fs or {
        "income_quarterly": {"periods": [], "rows": []},
        "income_annual": {"periods": [], "rows": []},
        "balance_sheet": {"periods": [], "rows": []},
        "cash_flow": {"periods": [], "rows": []},
    }
    operating_margin = old_metrics.get("operating_margin")
    net_margin = old_metrics.get("net_margin")
    inventory_days = old_metrics.get("inventory_days")
    last_fs_quarter = old_meta.get("last_fs_quarter", "")
    exp_q = expected_latest_fs_quarter()

    need_fs_matrix = (
        not financial_statements.get("income_quarterly", {}).get("rows")
        or not financial_statements.get("income_annual", {}).get("rows")
        or not financial_statements.get("balance_sheet", {}).get("rows")
        or not financial_statements.get("cash_flow", {}).get("rows")
    )

    if last_fs_quarter < exp_q or not assets_trend or not cf_summary or need_fs_matrix:
        bs_rows = fetch_finmind("TaiwanStockBalanceSheet", stock_id, FS_START_DATE)
        is_rows = fetch_finmind("TaiwanStockFinancialStatements", stock_id, FS_START_DATE)
        cf_rows = fetch_finmind("TaiwanStockCashFlowsStatement", stock_id, FS_START_DATE)

        bs_by_date, bs_dates = group_by_date(bs_rows)
        is_by_date, is_dates = group_by_date(is_rows)
        cf_by_date, cf_dates = group_by_date(cf_rows)

        if is_rows:
            financial_statements["income_quarterly"] = build_statement_matrix(is_rows, max_periods=8)
            financial_statements["income_annual"] = build_annual_income_matrix(is_rows, max_years=4)
        if bs_rows:
            financial_statements["balance_sheet"] = build_statement_matrix(bs_rows, max_periods=6)
        if cf_rows:
            financial_statements["cash_flow"] = build_statement_matrix(cf_rows, max_periods=6)

        if bs_dates:
            new_at = []
            for d in bs_dates[-6:]:
                bm = bs_by_date.get(d, {})
                new_at.append({
                    "date": d,
                    "total_assets_k": round((find_metric(bm, ["TotalAssets", "資產總計", "資產總額", "資產合計"]) or 0) / 1000.0, 0),
                    "total_liab_k": round((find_metric(bm, ["Liabilities", "負債總計", "負債總額", "負債合計"]) or 0) / 1000.0, 0),
                    "inventory_k": round((find_metric(bm, ["Inventories", "存貨"]) or 0) / 1000.0, 0),
                    "cash_k": round((find_metric(bm, ["CashAndCashEquivalents", "現金及約當現金"]) or 0) / 1000.0, 0),
                })
            assets_trend = upsert_list(assets_trend, new_at, "date", 6)
            ld = bs_dates[-1]
            bs_latest = [
                {"name": str(r.get("origin_name") or r.get("type")), "date": ld, "value_k": round((safe_float(r.get("value"), 0) or 0) / 1000.0, 0)}
                for r in bs_rows
                if r.get("date") == ld
            ][:40]
            last_fs_quarter = max(last_fs_quarter, ld)

        if is_dates:
            ism = is_by_date[is_dates[-1]]
            rev_q = find_metric(ism, ["Revenue", "營業收入合計", "營業收入"])
            op_inc = find_metric(ism, ["OperatingIncome", "營業利益", "營業利益（損失）"])
            net_inc = find_metric(ism, ["IncomeAfterTaxes", "歸屬於母公司", "本期淨利"])
            cogs = find_metric(ism, ["CostOfGoodsSold", "營業成本合計", "營業成本"])
            if rev_q and rev_q != 0:
                if op_inc is not None:
                    operating_margin = round((op_inc / rev_q) * 100.0, 2)
                if net_inc is not None:
                    net_margin = round((net_inc / rev_q) * 100.0, 2)
            if cogs and cogs > 0 and bs_dates:
                latest_inv = find_metric(bs_by_date[bs_dates[-1]], ["Inventories", "存貨"])
                if latest_inv is not None:
                    inventory_days = round((latest_inv / cogs) * 90.0, 1)

        if cf_dates:
            new_cf = []
            for d in cf_dates[-6:]:
                cfm = cf_by_date.get(d, {})
                ocf = find_metric(cfm, ["CashFlowsFromOperatingActivities", "營業活動之淨現金流入", "營業活動之淨現金"]) or 0
                icf = find_metric(cfm, ["CashProvidedByInvestingActivities", "投資活動之淨現金流入", "投資活動之淨現金"]) or 0
                new_cf.append({
                    "date": d,
                    "ocf_k": round(ocf / 1000.0, 0),
                    "icf_k": round(icf / 1000.0, 0),
                    "fcf_k": round((ocf + icf) / 1000.0, 0),
                })
            cf_summary = upsert_list(cf_summary, new_cf, "date", 6)
    else:
        print(f"  [SKIP] 季報三表已是最新 ({last_fs_quarter} >= {exp_q})")

    auto_score = calc_auto_score(operating_margin, net_margin, latest_yoy, pe, pb)

    return {
        "stock_id": stock_id,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_mode": "finmind_incremental_v6",
        "cache_meta": {
            "last_per_date": last_per_date,
            "last_sh_date": last_sh_date,
            "last_inst_date": last_inst_date,
            "last_margin_date": last_margin_date,
            "last_rev_period": last_rev_period,
            "last_fs_quarter": last_fs_quarter,
        },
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
        "inst_daily_history": inst_daily,
        "revenue_12m": revenue_12m,
        "assets_trend": assets_trend,
        "bs_latest": bs_latest,
        "pe_pb_band": pe_pb_band,
        "cf_summary": cf_summary,
        "financial_statements": financial_statements,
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
        f"本次 FinMind v6 增量更新清單：共 {len(watchlist)} 檔 | "
        f"Token: {bool(FINMIND_TOKEN)} | 間隔: {FINMIND_SLEEP_SEC}s | SKIP_TODAY: {SKIP_TODAY}"
    )

    manifest_map = load_existing_manifest_map()
    updated_count = 0
    aborted_reason = None

    try:
        fm_info_map = load_stock_info_map()
    except RateLimitExceeded as e:
        print(f"[STOP] 抓取 TaiwanStockInfo 觸發熔斷：{e}")
        return

    twse_basic_raw = fetch_json(TWSE_BASIC_URL) or []
    twse_basic_map = {str(r.get("公司代號", "")).strip(): r for r in twse_basic_raw if isinstance(r, dict)}

    twse_bwibbu_raw = fetch_json(TWSE_BWIBBU_URL) or []
    twse_bwibbu_map = {str(r.get("Code", "")).strip(): r for r in twse_bwibbu_raw if isinstance(r, dict)}

    for sid in watchlist:
        if SKIP_TODAY and (DATA_DIR / f"{sid}.json").exists():
            old = load_existing_report(sid) or {}
            if str(old.get("updated_at", "")).startswith(TODAY_STR):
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

    ordered_stocks = [manifest_map[s] for s in watchlist if s in manifest_map]
    for s, item in manifest_map.items():
        if s not in watchlist:
            ordered_stocks.append(item)

    manifest = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_mode": "finmind_incremental_v6",
        "last_run_updated_count": updated_count,
        "last_run_aborted_reason": aborted_reason,
        "stocks": ordered_stocks,
    }
    (DATA_DIR / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"manifest.json 更新完成（本輪更新 {updated_count} 檔）。")


if __name__ == "__main__":
    main()
