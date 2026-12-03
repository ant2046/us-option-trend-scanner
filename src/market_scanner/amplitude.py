"""Same-symbol premarket amplitude observation, independent of selection."""
from collections import defaultdict
from datetime import datetime, time
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from .massive import MassiveError

NY = ZoneInfo("America/New_York")


def premarket_amplitudes(bars):
    groups = defaultdict(list)
    for bar in bars:
        stamp = datetime.fromtimestamp(bar["t"] / 1000, NY)
        if time(4) <= stamp.time() < time(8, 30):
            groups[stamp.date()].append((stamp, bar))
    result = {}
    for day, items in groups.items():
        items.sort(key=lambda pair: pair[0])
        if items[0][0].time() > time(4, 15) or items[-1][0].time() < time(8, 15):
            continue
        opening = items[0][1]["o"]
        if opening > 0:
            result[day] = 100 * (max(b["h"] for _, b in items) - min(b["l"] for _, b in items)) / opening
    return result


def amplitude_observation(current, history):
    if current is None:
        return dict(status="missing_current", flagged=None, baseline_count=len(history))
    if len(history) < 15:
        return dict(status="insufficient_history", flagged=None, amplitude_pct=current, baseline_count=len(history))
    # Midrank avoids classifying a flat distribution as high amplitude.
    percentile = sum(1 if x < current else 0.5 if x == current else 0 for x in history) / len(history)
    flagged = percentile >= 0.80
    return dict(status="ok", flagged=flagged, baseline_count=len(history),
                amplitude_pct=current, percentile=percentile, threshold=0.80,
                label="盘前振幅偏高" if flagged else None)


class MassiveAmplitude:
    def __init__(self, client, calendar=None):
        self.client = client
        self.calendar = calendar or xcals.get_calendar("XNYS")

    def assess(self, symbol, now):
        local = now.astimezone(NY)
        if local.time() < time(8, 30):
            return dict(status="before_cutoff", flagged=None)
        day = local.date()
        sessions = self.calendar.sessions_in_range(pd.Timestamp(day) - pd.Timedelta(days=60), pd.Timestamp(day))[-21:-1]
        try:
            rows = self.client.get(f"/v2/aggs/ticker/{symbol}/range/1/minute/{sessions[0].date()}/{day}",
                                   {"adjusted": "true", "sort": "asc", "limit": 50000}, paginate=True)
            amplitudes = premarket_amplitudes(rows)
        except MassiveError as exc:
            return dict(status="error", flagged=None, error_type=exc.kind, http_status=exc.http_status)
        except (ValueError, TypeError, KeyError, OverflowError):
            return dict(status="invalid_bars", flagged=None)
        history = [amplitudes[s.date()] for s in sessions if s.date() in amplitudes]
        return amplitude_observation(amplitudes.get(day), history)
