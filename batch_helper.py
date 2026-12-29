import json
from datetime import datetime, timezone
from pathlib import Path

AI_CORE_SECTORS = {
    "AI晶片製造", "ASIC", "AI伺服器", "電源", "液冷",
    "PCB", "CCL", "玻纖布", "HVLP銅箔", "先進封裝設備",
    "光通訊", "CPO", "被動元件",
}

def select_batch_stocks(
    data_dir="data",
    phase="all",
    offset=0,
    limit=80,
    only_pending=True,
    force_ids=None,
):
    base = Path(data_dir)
    manifest_path = base / "manifest.json"
    map_path = base / "industry_map.json"

    stocks = []
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        stocks = list(manifest.get("stocks") or [])
    elif map_path.exists():
        imap = json.loads(map_path.read_text(encoding="utf-8"))
        stocks = [
            {
                "stock_id": str(x.get("id", "")).strip(),
                "company_name": str(x.get("name", "")).strip(),
                "group": str(x.get("group", "")).strip(),
                "sector": str(x.get("sector", "")).strip(),
                "status": "pending",
            }
            for x in imap
            if str(x.get("id", "")).strip()
        ]

    force_set = {str(x).strip() for x in (force_ids or []) if str(x).strip()}

    def match_phase(row):
        sid = str(row.get("stock_id", "")).strip()
        if sid in force_set:
            return True
        grp = str(row.get("group", "")).strip()
        sec = str(row.get("sector", "")).strip()
        if phase == "ai_core":
            return sec in AI_CORE_SECTORS
        if phase == "electronics":
            return grp in {"AI相關", "其他電子類"} and sec not in AI_CORE_SECTORS
        if phase == "non_ai":
            return grp == "非AI族群"
        return True

    filtered = [r for r in stocks if match_phase(r)]
    if only_pending:
        filtered = [
            r for r in filtered
            if str(r.get("stock_id", "")).strip() in force_set
            or str(r.get("status", "pending")).lower() != "ready"
        ]

    sliced = filtered[max(0, offset) : max(0, offset) + max(1, limit)]
    return [str(r.get("stock_id", "")).strip() for r in sliced if str(r.get("stock_id", "")).strip()]

def update_manifest_status(data_dir, stock_id, ok, source_mode="auto"):
    base = Path(data_dir)
    manifest_path = base / "manifest.json"
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    stocks = manifest.get("stocks") or []
    sid = str(stock_id).strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    for r in stocks:
        if str(r.get("stock_id", "")).strip() == sid:
            if ok:
                r["status"] = "ready"
                r["ready"] = True
                r["updated_at"] = now_iso
                r["source_mode"] = source_mode
            else:
                r.setdefault("status", "pending")
                r["ready"] = r.get("status") == "ready"
            doc_path = base / f"{sid}.json"
            if doc_path.exists():
                try:
                    doc = json.loads(doc_path.read_text(encoding="utf-8"))
                    fs = doc.get("financial_statements") or {}
                    q_p = (fs.get("income_quarterly") or {}).get("periods") or []
                    a_p = (fs.get("income_annual") or {}).get("periods") or []
                    r["quarters"] = len(q_p)
                    r["has_fs"] = bool(q_p or a_p)
                except Exception:
                    pass
            break

    manifest["ready_count"] = sum(1 for r in stocks if r.get("status") == "ready")
    manifest["pending_count"] = len(stocks) - manifest["ready_count"]
    manifest["generated_at"] = now_iso
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
