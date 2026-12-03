"""Read-only validation on completed sessions excluded from threshold selection."""
import argparse
import json
from collections import Counter
from datetime import datetime, time, timedelta
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd

from .amplitude import MassiveAmplitude
from .config import SYMBOLS, Settings
from .main import NY
from .massive import MassiveClient, MassiveError
from .premarket import evaluate_premarket
from .replay import ReplayData
from .signals import SignalEngine


def drawdown(bars, opens, closes):
    minute = timedelta(minutes=1)
    index = {int(row["t"]): row for row in bars}
    first = index.get(int(opens.timestamp() * 1000))
    if first is None or first["o"] <= 0:
        return None
    peak = first["o"]
    worst = 0.0
    while opens < closes:
        row = index.get(int(opens.timestamp() * 1000))
        if row is None or row["c"] <= 0:
            return None
        peak = max(peak, row["c"])
        worst = max(worst, 1 - row["c"] / peak)
        opens += minute
    return worst * 100


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    cal = xcals.get_calendar("XNYS")
    now = pd.Timestamp.now(tz="UTC")
    cutoff = pd.Timestamp("2026-12-03")
    end = pd.Timestamp(now.tz_convert(NY).date())
    sessions = [s for s in cal.sessions_in_range(cutoff, end) if cal.session_close(s) <= now] if end >= cutoff else []
    rows, missing = [], []
    counts = Counter()
    if sessions:
        settings = Settings.from_env(require_webhook=False)
        if not settings.massive_api_key:
            parser.error("Missing MASSIVE_API_KEY")
        api = MassiveClient(settings.massive_api_key, min_request_interval=12.5, retries=2)
        data = ReplayData(api, sessions[0].date(), sessions[-1].date(), cal)
        observation = MassiveAmplitude(api, cal)
        engine = SignalEngine(settings)
        for session in sessions:
            day = session.date()
            at = datetime.combine(day, time(8, 30), NY)
            opens = cal.session_open(session).to_pydatetime()
            closes = cal.session_close(session).to_pydatetime()
            qqq = None
            for symbol in ("QQQ",) + tuple(s for s in SYMBOLS if s != "QQQ"):
                try:
                    bars = data.daily_history(symbol, at)
                except (RuntimeError, ValueError) as exc:
                    missing.append(dict(date=str(day), symbol=symbol, reason="daily_unavailable", http_status=getattr(exc,"http_status",None)))
                    continue
                if symbol == "QQQ":
                    qqq = engine.trend_qualifies(bars)
                signal = engine.evaluate(symbol, bars, qqq)
                if not signal:
                    continue
                quote = data.premarket_quote(symbol, at)
                candidate = evaluate_premarket(signal, quote, settings=settings)
                item = dict(date=str(day), symbol=symbol, premarket_status=candidate.status)
                rows.append(item)
                if candidate.status != "允许关注":
                    if candidate.status == "数据异常":
                        missing.append({**item, "reason":"premarket_quote_unavailable"})
                    continue
                flag = observation.assess(symbol, at)
                item["observation"] = flag
                try:
                    outcome = drawdown(api.get(f"/v2/aggs/ticker/{symbol}/range/1/minute/{day}/{day}",
                                               {"adjusted":"true","limit":50000}, paginate=True), opens, closes)
                except (MassiveError, KeyError, TypeError, ValueError):
                    outcome = None
                item["drawdown_pct"] = outcome
                if flag["flagged"] is None or outcome is None:
                    missing.append({**item, "reason":"observation_or_outcome_unavailable"})
                else:
                    key = ("true_positive" if outcome >= 3 else "false_positive") if flag["flagged"] else (
                        "false_negative" if outcome >= 3 else "true_negative")
                    counts[key] += 1
    output = dict(status="completed" if sessions else "no_completed_holdout_sessions",
                  sessions=[str(s.date()) for s in sessions], counts=dict(counts), missing=missing, candidates=rows)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output, ensure_ascii=True))


if __name__ == "__main__":
    main()
