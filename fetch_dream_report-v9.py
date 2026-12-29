# -*- coding: utf-8 -*-
"""
台股夢幻報表 — GitHub Actions 自動抓取腳本 (v9 分批回填 + 財報去重 + 增量快取 + 熔斷版)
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
INDUSTRY_MAP_FILE = DATA_DIR / "industry_map.json"
MANIFEST_FILE = DATA_DIR / "manifest.json"
STOCKS_FILE = Path("stocks.txt")
STOCK_INFO_CACHE = DATA_DIR / "stock_info_cache.json"
DEFAULT_STOCKS = [
    "3017", "3324", "2383", "6274", "2368", "3037", "3715", "2059", "8210", "3533",
    "2308", "2301", "1519", "1503", "1513", "1514", "2357", "3008", "2327", "2492",
    "3026", "6173", "2478", "2472", "2375", "6449", "2634", "8033", "5222", "1301",
    "1303", "1326", "6505", "2002", "1101", "1216", "2912", "2207", "2603", "2609",
    "2618", "1476", "1477", "9921", "2049", "1590", "1536", "4576", "6753",
]

AI_CORE_SECTORS = {
    "AI晶片製造", "ASIC", "AI伺服器", "電源", "液冷",
    "PCB", "CCL", "玻纖布", "HVLP銅箔", "先進封裝設備",
    "光通訊", "CPO", "被動元件",
}

FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()
DEFAULT_SLEEP = 1.2 if FINMIND_TOKEN else 1.5
FINMIND_SLEEP_SEC = float(os.environ.get("FINMIND_SLEEP_SEC", str(DEFAULT_SLEEP)))
SKIP_TODAY = os.environ.get("SKIP_TODAY", "0").strip() == "1"
INFO_CACHE_DAYS = int(os.environ.get("INFO_CACHE_DAYS", "7"))

BATCH_PHASE = os.environ.get("BATCH_PHASE", "all").strip().lower()
BATCH_OFFSET = max(0, int(os.environ.get("BATCH_OFFSET", "0")))
BATCH_LIMIT = int(os.environ.get("BATCH_LIMIT", "0"))  # 0 表示不切片（跑全部）
ONLY_PENDING = os.environ.get("ONLY_PENDING", "0").strip() == "1"
FORCE_IDS = {
    x.strip() for x in os.environ.get("FORCE_IDS", "").split(",") if x.strip()
}

TODAY = datetime.now()
TODAY_STR = TODAY.strftime("%Y-%m-%d")
FS_START_DATE = (TODAY - timedelta(days=1100)).strftime("%Y-%m-%d")
START_DATE = (TODAY - timedelta(days=540)).strftime("%Y-%m-%d")
PRICE_START = (TODAY - timedelta(days=200)).strftime("%Y-%m-%d")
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


def load_existing_manifest_map():
    if not MANIFEST_FILE.exists():
        return {}
    try:
        data = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))
        return {
            str(item.get("stock_id")).strip(): item
            for item in data.get("stocks", [])
            if item.get("stock_id")
        }
    except Exception:
        return {}


def load_industry_map():
    if not INDUSTRY_MAP_FILE.exists():
        return []
    try:
        rows = json.loads(INDUSTRY_MAP_FILE.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def is_doc_ready(doc):
    if not isinstance(doc, dict):
        return False
    src = str(doc.get("source_mode") or "")
    if src == "placeholder_pending_backfill":
        return False
    fs = doc.get("financial_statements") or {}
    q_p = (fs.get("income_quarterly") or {}).get("periods") or []
    a_p = (fs.get("income_annual") or {}).get("periods") or []
    pv = doc.get("price_volume_history") or []
    rv = doc.get("revenue_12m") or []
    return bool(q_p or a_p or pv or rv)


def load_watchlist(manifest_map):
    single_id = os.environ.get("STOCK_ID", "").strip()
    if single_id:
        return [single_id]

    imap = load_industry_map()
    candidates = []

    if imap:
        for row in imap:
            sid = str(row.get("id") or "").strip()
            if not sid:
                continue
            m_row = manifest_map.get(sid, {})
            candidates.append({
                "stock_id": sid,
                "group": str(row.get("group") or m_row.get("group") or "").strip(),
                "sector": str(row.get("sector") or m_row.get("sector") or "").strip(),
                "status": str(m_row.get("status") or ("ready" if m_row.get("updated_at") else "pending")).lower(),
            })
    elif STOCKS_FILE.exists():
        for line in STOCKS_FILE.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                m_row = manifest_map.get(s, {})
                candidates.append({
                    "stock_id": s,
                    "group": str(m_row.get("group") or "").strip(),
                    "sector": str(m_row.get("sector") or "").strip(),
                    "status": str(m_row.get("status") or "pending").lower(),
                })
    else:
        for s in DEFAULT_STOCKS:
            candidates.append({"stock_id": s, "group": "", "sector": "", "status": "pending"})

    def match_phase(r):
        sid = r["stock_id"]
        if sid in FORCE_IDS:
            return True
        if BATCH_PHASE == "ai_core":
            return r["sector"] in AI_CORE_SECTORS
        if BATCH_PHASE == "electronics":
            return r["group"] in {"AI相關", "其他電子類"} and r["sector"] not in AI_CORE_SECTORS
        if BATCH_PHASE == "non_ai":
            return r["group"] == "非AI族群"
        return True

    filtered = [r for r in candidates if match_phase(r)]

    if ONLY_PENDING:
        pending_list = []
        for r in filtered:
            sid = r["stock_id"]
            if sid in FORCE_IDS:
                pending_list.append(sid)
                continue
            if r["status"] == "ready":
                continue
            doc = load_existing_report(sid)
            if doc and is_doc_ready(doc):
                continue
            pending_list.append(sid)
        ids = pending_list
    else:
        ids = [r["stock_id"] for r in filtered]

    if BATCH_LIMIT > 0:
        ids = ids[BATCH_OFFSET: BATCH_OFFSET + BATCH_LIMIT]
    elif BATCH_OFFSET > 0:
        ids = ids[BATCH_OFFSET:]

    return ids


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
    if not rows:
        return {"periods": [], "rows": []}
    all_dates = sorted({r.get("date", "") for r in rows if r.get("date")})
    periods = all_dates[-max_periods:]
    period_set = set(periods)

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
        if divide_by_1000 and t.lower().endswith("_per"):
            continue
        norm_name = "".join(n.split())
        key = norm_name or t
        if key not in seen:
            seen.add(key)
            item_order.append((t or key, key, n))
        v = safe_float(r.get("value"), None)
        if v is not None and divide_by_1000:
            if not (skip_eps_div and (t.upper() == "EPS" or "每股盈餘" in n)):
                v = round(v / 1000.0, 0)
            else:
                v = round(v, 2)
        value_map.setdefault(key, {})[d] = v

    out_rows = []
    for orig_type, key, n in item_order:
        vals = [value_map.get(key, {}).get(p) for p in periods]
        if any(x is not None for x in vals):
            out_rows.append({"type": orig_type, "name": n, "values": vals})
    return {"periods": periods, "rows": out_rows}


def build_annual_income_matrix(is_rows, max_years=4):
    if not is_rows:
        return {"periods": [], "rows": []}
    by_year_dates = {}
    item_order = []
    seen = set()
    raw_map = {}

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


def compute_quarterly_trends(is_by_date, is_dates, bs_by_date, bs_dates):
    prof_trend, roe_roa_trend, inv_trend = [], [], []
    for d in is_dates[-8:]:
        ism = is_by_date.get(d, {})
        bsm = bs_by_date.get(d, {})
        rev_q = find_metric(ism, ["Revenue", "營業收入合計", "營業收入"])
        cogs = find_metric(ism, ["CostOfGoodsSold", "營業成本合計", "營業成本"])
        gross = find_metric(ism, ["GrossProfit", "營業毛利（毛損）淨額", "營業毛利淨額", "營業毛利"])
        if gross is None and rev_q is not None and cogs is not None:
            gross = rev_q - cogs
        op_inc = find_metric(ism, ["OperatingIncome", "營業利益（損失）", "營業利益"])
        net_inc_parent = find_metric(ism, ["EquityAttributableToOwnersOfParent", "歸屬於母公司", "IncomeAfterTaxes", "本期淨利（淨損）", "本期淨利"])
        net_inc_total = find_metric(ism, ["IncomeAfterTaxes", "本期淨利（淨損）", "本期淨利"]) or net_inc_parent

        gm = om = nm = None
        if rev_q and rev_q != 0:
            if gross is not None:
                gm = round((gross / rev_q) * 100.0, 2)
            if op_inc is not None:
                om = round((op_inc / rev_q) * 100.0, 2)
            if net_inc_parent is not None:
                nm = round((net_inc_parent / rev_q) * 100.0, 2)
        prof_trend.append({"date": d, "gross_margin": gm, "operating_margin": om, "net_margin": nm})

        total_assets = find_metric(bsm, ["TotalAssets", "資產總計", "資產總額", "資產合計"])
        total_equity = find_metric(bsm, ["EquityAttributableToOwnersOfParent", "TotalEquity", "Equity", "歸屬於母公司業主之權益合計", "權益總計", "權益總額"])
        roe = roa = None
        if total_equity and total_equity != 0 and net_inc_parent is not None:
            roe = round((net_inc_parent / total_equity) * 100.0, 2)
        if total_assets and total_assets != 0 and net_inc_total is not None:
            roa = round((net_inc_total / total_assets) * 100.0, 2)
        roe_roa_trend.append({"date": d, "roe_pct": roe, "roa_pct": roa})

        inv_val = find_metric(bsm, ["Inventories", "存貨"])
        inv_k = round(inv_val / 1000.0, 0) if inv_val is not None else None
        inv_days = round((inv_val / cogs) * 90.0, 1) if (inv_val is not None and cogs and cogs > 0) else None
        inv_trend.append({"date": d, "inventory_k": inv_k, "inventory_days": inv_days})

    return prof_trend, roe_roa_trend, inv_trend


def build_stock_report(stock_id, fm_info_map, twse_basic_map, twse_bwibbu_map):
    old = load_existing_report(stock_id) or {}
    old_meta = old.get("cache_meta", {})
    old_metrics = old.get("auto_metrics", {})
    old_fs = old.get("financial_statements", {})
    is_first_run = not is_doc_ready(old)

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

    price_volume_history = old.get("price_volume_history", [])
    last_price_date = old_meta.get("last_price_date", "")
    price_start = next_day_str(last_price_date) if (last_price_date and price_volume_history) else PRICE_START
    if price_start <= TODAY_STR:
        price_rows = fetch_finmind("TaiwanStockPrice", stock_id, price_start)
        if price_rows:
            new_pv = [
                {
                    "date": r.get("date"),
                    "close": safe_float(r.get("close"), None),
                    "volume_lots": round((safe_float(r.get("Trading_Volume"), 0.0) or 0.0) / 1000.0, 0),
                }
                for r in price_rows
                if r.get("date")
            ]
            price_volume_history = upsert_list(price_volume_history, new_pv, "date", 120)
            if price_volume_history:
                last_price_date = price_volume_history[-1]["date"]
    close_price = price_volume_history[-1]["close"] if price_volume_history else old_metrics.get("close_price")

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
        pe_pb_band = upsert_list(pe_pb_band, [{"date": tw_date, "pe": tw_pe, "pb": tw_pb, "yield": tw_yield}], "date", 60)

    last_per = pe_pb_band[-1] if pe_pb_band else {}
    pe = last_per.get("pe", old_metrics.get("pe"))
    pb = last_per.get("pb", old_metrics.get("pb"))
    div_yield = last_per.get("yield", old_metrics.get("dividend_yield"))
    last_per_date = last_per.get("date", old_meta.get("last_per_date", ""))

    foreign_pct = old_metrics.get("foreign_pct")
    last_sh_date = old_meta.get("last_sh_date", "")
    sh_start = next_day_str(last_sh_date) if last_sh_date else SHORT_START
    if sh_start <= TODAY_STR:
        sh_rows = fetch_finmind("TaiwanStockShareholding", stock_id, sh_start)
        if sh_rows:
            foreign_pct = safe_float(sh_rows[-1].get("ForeignInvestmentSharesRatio"), foreign_pct)
            last_sh_date = sh_rows[-1].get("date", last_sh_date)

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
                new_rev.append({"period": f"{y}/{m:02d}", "revenue_k": round(cur / 1000.0, 0), "mom_pct": mom, "yoy_pct": yoy})
            revenue_12m = upsert_list(revenue_12m, new_rev, "period", 12)
            if revenue_12m:
                last_rev_period = revenue_12m[-1]["period"]
                latest_yoy = revenue_12m[-1]["yoy_pct"]

    assets_trend = old.get("assets_trend", [])
    bs_latest = old.get("bs_latest", [])
    cf_summary = old.get("cf_summary", [])
    profitability_trend = old.get("profitability_trend", [])
    roe_roa_trend = old.get("roe_roa_trend", [])
    inventory_trend = old.get("inventory_trend", [])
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
        or not profitability_trend
        or not roe_roa_trend
        or not inventory_trend
    )

    if last_fs_quarter < exp_q or not cf_summary or need_fs_matrix:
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

        if is_dates:
            profitability_trend, roe_roa_trend, inventory_trend = compute_quarterly_trends(
                is_by_date, is_dates, bs_by_date, bs_dates
            )
            last_p = profitability_trend[-1] if profitability_trend else {}
            if last_p.get("operating_margin") is not None:
                operating_margin = last_p["operating_margin"]
            if last_p.get("net_margin") is not None:
                net_margin = last_p["net_margin"]
            last_i = inventory_trend[-1] if inventory_trend else {}
            if last_i.get("inventory_days") is not None:
                inventory_days = last_i["inventory_days"]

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
        "source_mode": "finmind_incremental_v9",
        "cache_meta": {
            "last_price_date": last_price_date,
            "last_per_date": last_per_date,
            "last_sh_date": last_sh_date,
            "last_inst_date": last_inst_date,
            "last_margin_date": last_margin_date,
            "last_rev_period": last_rev_period,
            "last_fs_quarter": last_fs_quarter,
        },
        "auto_metrics": {
            "company_name": company_name,
            "close_price": close_price,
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
        "price_volume_history": price_volume_history,
        "profitability_trend": profitability_trend,
        "roe_roa_trend": roe_roa_trend,
        "inventory_trend": inventory_trend,
        "inst_summary_20d": inst_summary,
        "inst_daily_history": inst_daily,
        "revenue_12m": revenue_12m,
        "assets_trend": assets_trend,
        "bs_latest": bs_latest,
        "pe_pb_band": pe_pb_band,
        "cf_summary": cf_summary,
        "financial_statements": financial_statements,
    }


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    manifest_map = load_existing_manifest_map()
    industry_meta_map = {
        str(r.get("id")).strip(): r
        for r in load_industry_map()
        if r.get("id")
    }
    watchlist = load_watchlist(manifest_map)
    print(
        f"本次 FinMind v9 分批更新：共 {len(watchlist)} 檔 | phase={BATCH_PHASE} "
        f"offset={BATCH_OFFSET} limit={BATCH_LIMIT} only_pending={ONLY_PENDING} | "
        f"Token: {bool(FINMIND_TOKEN)} | 間隔: {FINMIND_SLEEP_SEC}s | SKIP_TODAY: {SKIP_TODAY}"
    )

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
        if sid not in FORCE_IDS and SKIP_TODAY and (DATA_DIR / f"{sid}.json").exists():
            old = load_existing_report(sid) or {}
            if is_doc_ready(old) and str(old.get("updated_at", "")).startswith(TODAY_STR):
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

        fs = report.get("financial_statements") or {}
        q_p = (fs.get("income_quarterly") or {}).get("periods") or []
        imap_row = industry_meta_map.get(sid, {})
        prev_row = manifest_map.get(sid, {})
        manifest_map[sid] = {
            "stock_id": sid,
            "company_name": report["auto_metrics"]["company_name"],
            "group": imap_row.get("group") or prev_row.get("group") or "",
            "sector": imap_row.get("sector") or prev_row.get("sector") or "",
            "status": "ready" if is_doc_ready(report) else "pending",
            "ready": is_doc_ready(report),
            "has_fs": bool(q_p or (fs.get("income_annual") or {}).get("periods")),
            "quarters": len(q_p),
            "updated_at": report["updated_at"],
            "auto_score": report["auto_metrics"]["auto_score"],
            "source_mode": report["source_mode"],
        }
        updated_count += 1
        print(f"  -> 已寫入 {out_path}")

    # 保留既有 manifest 順序並補齊 industry_map 的其餘標的
    ordered_ids = []
    seen_ids = set()
    for r in load_industry_map():
        sid = str(r.get("id") or "").strip()
        if sid and sid not in seen_ids:
            seen_ids.add(sid)
            ordered_ids.append(sid)
    for sid in watchlist:
        if sid not in seen_ids:
            seen_ids.add(sid)
            ordered_ids.append(sid)
    for sid in manifest_map:
        if sid not in seen_ids:
            seen_ids.add(sid)
            ordered_ids.append(sid)

    ordered_stocks = [manifest_map[s] for s in ordered_ids if s in manifest_map]
    ready_count = sum(1 for r in ordered_stocks if r.get("status") == "ready" or r.get("ready") is True)
    pending_count = len(ordered_stocks) - ready_count

    manifest = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_mode": "finmind_incremental_v9",
        "total": len(ordered_stocks),
        "ready_count": ready_count,
        "pending_count": pending_count,
        "last_run_updated_count": updated_count,
        "last_run_aborted_reason": aborted_reason,
        "stocks": ordered_stocks,
    }
    MANIFEST_FILE.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"manifest.json 更新完成（本輪更新 {updated_count} 檔 | ready={ready_count}, pending={pending_count}）。")


if __name__ == "__main__":
    main()
