"""One-shot, fail-closed delivery of an archived validation scan."""
import json
import math
import os
import sys
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from .report import ReportError, WeComClient


NY = ZoneInfo("America/New_York")
TRIAL_DATE = "2026-12-08"


def rejection_reason(snapshot, now=None):
    report = snapshot.get("report", {})
    if snapshot.get("report_status") == "insufficient_data" or report.get("failures"):
        return "insufficient_data"
    if snapshot.get("status") != "success" or snapshot.get("report_status") not in {"no_candidates", "candidates_found"}:
        return "invalid_scan"
    if snapshot.get("schedule", {}).get("window") != "in_window":
        return "outside_scan_window"
    symbols = {"SPY", "QQQ"} | {c["signal"]["symbol"] for c in report["candidates"]}
    for symbol in sorted(symbols):
        q = snapshot.get("quotes", {}).get(symbol, {})
        age = q.get("age_seconds")
        if (q.get("source") != "yahoo" or q.get("status") != "ok" or q.get("fallback_reason")
                or not isinstance(age, (float, int)) or not math.isfinite(age) or not 0 <= age <= 900):
            return f"quote_not_usable:{symbol}"
        if now is not None:
            try:
                stamp = datetime.fromisoformat(q["quote_time"])
                if not 0 <= (now - stamp).total_seconds() <= 900:
                    return f"quote_stale_at_delivery:{symbol}"
            except (TypeError, ValueError, KeyError):
                return f"quote_timestamp_invalid:{symbol}"
    return None


def main():
    path = Path(sys.argv[1])
    receipt = path.with_name("delivery.json")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(NY)
    snapshot = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    reason = rejection_reason(snapshot, now)
    if (now.date().isoformat() != TRIAL_DATE or not time(8, 30) <= now.time() <= time(8, 45)
            or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch" or os.getenv("GITHUB_RUN_ATTEMPT") != "1"):
        reason = "outside_authorized_trial"
    status = "skipped"
    if not reason:
        webhook = os.getenv("WECOM_WEBHOOK_URL")
        if not webhook:
            reason = "missing_webhook"
        else:
            report = snapshot["report"]
            lines = ["# 美股盘前试用报告", f"美东 {TRIAL_DATE}｜Yahoo 盘前报价",
                     "放量突破的成交量口径仍在验证；本报告仅作观察。"]
            for symbol in ("SPY", "QQQ"):
                q = snapshot["quotes"][symbol]
                lines.append(f"- {symbol} 报价时间：{q['quote_time'][11:19]} 美东")
            if not report["candidates"]:
                lines.append("**今日正常无候选。**")
            for item in report["candidates"]:
                signal = item["signal"]
                lines.append(f"- **{signal['symbol']}**｜{' / '.join(signal['triggers'])}｜{item['status']}｜盘前 {item['quote']['price']:.2f}")
            try:
                WeComClient(webhook).send("\n".join(lines))
                status = "sent"
            except ReportError:
                status, reason = "delivery_unconfirmed", "webhook_failed_no_retry"
    receipt.write_text(json.dumps({"status": status, "reason": reason, "checked_at": now.isoformat()}), encoding="utf-8")
    return int(status == "delivery_unconfirmed")


if __name__ == "__main__":
    raise SystemExit(main())
