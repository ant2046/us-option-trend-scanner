from market_scanner.trial_delivery import rejection_reason


def test_normal_empty_report_can_send_only_with_fresh_benchmarks():
    quote = {"source": "yahoo", "status": "ok", "age_seconds": 900}
    snapshot = {"status": "success", "report_status": "no_candidates",
                "schedule": {"window": "in_window"}, "report": {"candidates": [], "failures": []},
                "quotes": {"SPY": quote, "QQQ": quote}}
    assert rejection_reason(snapshot) is None
    snapshot["quotes"]["QQQ"] = {**quote, "age_seconds": 901}
    assert rejection_reason(snapshot) == "quote_not_usable:QQQ"
    snapshot["report_status"] = "insufficient_data"
    assert rejection_reason(snapshot) == "insufficient_data"


def test_candidate_without_quote_prevents_send():
    quote = {"source": "yahoo", "status": "ok", "age_seconds": 10}
    snapshot = {"status": "success", "report_status": "candidates_found",
                "schedule": {"window": "in_window"}, "report": {"candidates": [{"signal": {"symbol": "AAPL"}}]},
                "quotes": {"SPY": quote, "QQQ": quote}}
    assert rejection_reason(snapshot) == "quote_not_usable:AAPL"
