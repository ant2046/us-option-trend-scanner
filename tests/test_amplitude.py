from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from market_scanner.amplitude import amplitude_observation, premarket_amplitudes


def test_amplitude_only_uses_completed_minutes():
    ny = ZoneInfo("America/New_York")
    start = datetime(2026, 12, 2, 8, 20, tzinfo=ny)
    bars = [
        {"t": int((start + timedelta(minutes=i)).timestamp()*1000), "o": 100, "h": 102, "l": 99}
        for i in range(10)
    ]
    bars.append({"t": int((start + timedelta(minutes=10)).timestamp()*1000), "o": 100, "h": 999, "l": 1})
    bars.append({"t": int(start.replace(hour=4, minute=0).timestamp()*1000), "o": 100, "h": 101, "l": 100})
    assert premarket_amplitudes(bars)[start.date()] == 3


def test_observation_needs_history_and_does_not_label_ties_below_threshold():
    assert amplitude_observation(3, [1]*14)["status"] == "insufficient_history"
    assert amplitude_observation(3, list(range(1, 21)))["flagged"] is False
    assert amplitude_observation(20, list(range(1, 21)))["flagged"] is True
