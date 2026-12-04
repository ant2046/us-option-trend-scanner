from datetime import date, datetime
import json
from zoneinfo import ZoneInfo

import pandas as pd

from market_scanner.config import Settings
from market_scanner.data import FallbackMarketData, YahooMarketData
from market_scanner.event_news import FallbackEventNewsProvider, YahooEventNewsProvider
from market_scanner.main import Dependencies, RunStatus, _dependencies, run_scan
from market_scanner.massive_data import MassiveMarketData
from market_scanner.options import YahooOptionsProvider
from market_scanner.providers import YahooFundamentalsProvider
from market_scanner.models import DimensionStatus, EnrichmentBundle, MarketSession, PremarketQuote, ProviderResult, QuoteStatus, TrendSignal
from market_scanner.scoring import AssessmentScorer


NY = ZoneInfo("America/New_York")


def test_yahoo_quote_mode_keeps_massive_daily_provider(monkeypatch):
    from market_scanner.config import Settings
    from market_scanner.data import FallbackMarketData, YahooMarketData
    from market_scanner.main import _dependencies

    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    monkeypatch.setenv("PREMARKET_QUOTE_SOURCE", "yahoo")
    deps = _dependencies(Settings.from_env(require_webhook=False))
    assert isinstance(deps.data, FallbackMarketData)
    assert isinstance(deps.quote_data, YahooMarketData)
    assert deps.quote_data is deps.data._fallback


def test_schedule_metadata_distinguishes_early_late_and_manual():
    from market_scanner.main import schedule_metadata

    def timing(hour, minute, trigger="schedule"):
        return schedule_metadata(datetime(2026, 12, 2, hour, minute, tzinfo=NY), "runner", trigger)

    assert timing(8, 29)["window"] == "early"
    assert timing(8, 45)["eligible_for_scheduled_validation"]
    assert timing(8, 46)["window"] == "late"
    assert not timing(8, 30, "workflow_dispatch")["eligible_for_scheduled_validation"]
NOW = datetime(2026, 11, 19, 8, 30, tzinfo=NY)


class FakeCalendar:
    def __init__(self, opened=True):
        self.opened = opened

    def session_for(self, value):
        return MarketSession(value, value_to_open(value)) if self.opened else None


def value_to_open(value):
    return datetime(value.year, value.month, value.day, 9, 30, tzinfo=NY)


class FakeData:
    def __init__(self, failing=()):
        self.failing = set(failing)
        self.daily_calls = []

    def daily_history(self, symbol, completed_before):
        self.daily_calls.append(symbol)
        if symbol in self.failing:
            raise RuntimeError("failed")
        return pd.DataFrame({"symbol": [symbol]})

    def premarket_quote(self, symbol, now):
        return PremarketQuote(symbol, QuoteStatus.OK, 101, now)


class FakeSignals:
    def trend_qualifies(self, bars):
        return True

    def evaluate(self, symbol, bars, qqq_trend_ok):
        return TrendSignal(symbol, date(2026, 11, 18), 100, 95, 90, 4, ("平台突破",), 92)


class Sender:
    def __init__(self, fail=False):
        self.messages = []
        self.images = []
        self.fail = fail

    def send(self, message):
        if self.fail:
            raise RuntimeError("send failed")
        self.messages.append(message)

    def send_image(self, image_bytes):
        if self.fail:
            raise RuntimeError("send failed")
        self.images.append(image_bytes)


def deps(data=None, opened=True, sender=None, output=None):
    sender = sender or Sender()
    return Dependencies(FakeCalendar(opened), data or FakeData(), FakeSignals(), lambda: sender, output or (lambda _: None))


def test_closed_market_skips_data_and_send():
    data = FakeData()
    sender = Sender()
    result = run_scan(deps(data, opened=False, sender=sender), now=NOW, send=True)
    assert result.status == RunStatus.SKIPPED_MARKET_CLOSED
    assert data.daily_calls == []
    assert sender.messages == []


def test_validation_archives_benchmark_quotes_even_without_candidates(tmp_path):
    class NoSignals(FakeSignals):
        def evaluate(self, symbol, bars, qqq_trend_ok):
            return None

    class ObservedData(FakeData):
        def premarket_quote(self, symbol, now):
            from datetime import timedelta
            return PremarketQuote(symbol, QuoteStatus.OK, 101, now - timedelta(seconds=90),
                                  source="yahoo", fallback_reason="massive_error;yahoo_ok",
                                  massive_error_type="rate_limited", massive_http_status=429)

    path = tmp_path / "scan.json"
    dependencies = Dependencies(FakeCalendar(), ObservedData(), NoSignals(),
                                lambda: (_ for _ in ()).throw(AssertionError("sender constructed")),
                                lambda _: None)
    run_scan(dependencies, now=NOW, send=False, archive=path)
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    assert snapshot["report"]["candidates"] == []
    assert set(snapshot["quotes"]) == {"SPY", "QQQ"}
    assert snapshot["quotes"]["SPY"]["age_seconds"] == 90
    assert snapshot["quotes"]["SPY"]["source"] == "yahoo"
    assert snapshot["quotes"]["SPY"]["fallback_reason"] == "massive_error;yahoo_ok"
    assert snapshot["quotes"]["SPY"]["massive_http_status"] == 429
    assert snapshot["quotes"]["SPY"]["massive_error_type"] == "rate_limited"


def test_validation_archives_closed_session_without_requests(tmp_path):
    path = tmp_path / "scan.json"
    data = FakeData()
    run_scan(deps(data, opened=False), now=NOW, send=False, archive=path)
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "skipped_market_closed"
    assert data.daily_calls == []


def test_normal_flow_fetches_qqq_first_and_sends_one_png():
    data = FakeData()
    sender = Sender()
    result = run_scan(deps(data, sender=sender), now=NOW, send=True)
    assert result.status == RunStatus.SUCCESS
    assert data.daily_calls[0] == "QQQ"
    assert sender.messages == []
    assert len(sender.images) == 1
    assert sender.images[0].startswith(b"\x89PNG\r\n\x1a\n")


def test_one_symbol_failure_is_listed_but_scan_succeeds():
    sender = Sender()
    result = run_scan(deps(FakeData(failing=("TSLA",)), sender=sender), now=NOW, send=True)
    assert result.status == RunStatus.SUCCESS
    assert len(sender.images) == 1


def test_all_daily_failures_return_data_failed():
    data = FakeData(failing=("SPY", "QQQ", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA"))
    result = run_scan(deps(data), now=NOW, send=False)
    assert result.status == RunStatus.DATA_FAILED


def test_dry_run_prints_without_constructing_sender():
    output = []
    dependencies = Dependencies(FakeCalendar(), FakeData(), FakeSignals(), lambda: (_ for _ in ()).throw(AssertionError("sender constructed")), output.append)
    result = run_scan(dependencies, now=NOW, send=False)
    assert result.status == RunStatus.SUCCESS
    assert output and "美股盘前趋势扫描" in output[0]


def test_send_failure_returns_delivery_failed():
    result = run_scan(deps(sender=Sender(fail=True)), now=NOW, send=True)
    assert result.status == RunStatus.DELIVERY_FAILED


def test_image_render_failure_returns_delivery_failed(monkeypatch):
    def fail_render(report):
        raise RuntimeError("render failed")

    monkeypatch.setattr("market_scanner.main.render_png", fail_render)

    assert run_scan(deps(), now=NOW, send=True).status == RunStatus.DELIVERY_FAILED


def test_qqq_trend_bonus_does_not_require_qqq_trigger():
    class TrendOnlyQQQ(FakeSignals):
        def evaluate(self, symbol, bars, qqq_trend_ok):
            if symbol == "QQQ":
                return None
            assert qqq_trend_ok is True
            return super().evaluate(symbol, bars, qqq_trend_ok)

    dependencies = Dependencies(FakeCalendar(), FakeData(), TrendOnlyQQQ(), lambda: Sender(), lambda _: None)
    assert run_scan(dependencies, now=NOW, send=False).status == RunStatus.SUCCESS


def test_report_separates_benchmark_trend_from_trigger_and_lists_quote_anomalies(monkeypatch):
    captured = []

    class TrendOnlyQQQ(FakeSignals):
        def evaluate(self, symbol, bars, qqq_trend_ok):
            if symbol == "QQQ":
                return None
            return super().evaluate(symbol, bars, qqq_trend_ok)

    class StaleData(FakeData):
        def premarket_quote(self, symbol, now):
            if symbol == "TSLA":
                return PremarketQuote(symbol, QuoteStatus.STALE, 99, now)
            return super().premarket_quote(symbol, now)

    def capture(report):
        captured.append(report)
        return b"png"

    monkeypatch.setattr("market_scanner.main.render_png", capture)
    dependencies = Dependencies(FakeCalendar(), StaleData(), TrendOnlyQQQ(), lambda: Sender(), lambda _: None)

    assert run_scan(dependencies, now=NOW, send=True).status == RunStatus.SUCCESS
    assert captured[0].qqq_summary == "QQQ 趋势合格"
    assert "TSLA" in captured[0].failures


def test_all_daily_failures_report_market_data_unavailable(monkeypatch):
    captured = []
    monkeypatch.setattr("market_scanner.main.render_png", lambda report: captured.append(report) or b"png")
    data = FakeData(failing=("SPY", "QQQ", "AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "META", "TSLA"))

    assert run_scan(deps(data), now=NOW, send=True).status == RunStatus.DATA_FAILED
    assert captured[0].spy_summary == "SPY 数据异常"
    assert captured[0].qqq_summary == "QQQ 数据异常"


class FakeEnricher:
    def __init__(self, *, failed=False):
        self.contexts = ()
        self.failed = failed

    def enrich(self, contexts):
        self.contexts = contexts
        status = DimensionStatus.ERROR if self.failed else DimensionStatus.UNAVAILABLE
        return {
            item.symbol: EnrichmentBundle(
                market=ProviderResult("market", status),
                fundamental=ProviderResult("fundamental", status),
                event_news=ProviderResult("event_news", status),
                options=ProviderResult("options", status),
            )
            for item in contexts
        }


def test_enrichment_only_receives_candidates_and_preserves_original_order(monkeypatch):
    captured = []
    enricher = FakeEnricher()
    monkeypatch.setattr("market_scanner.main.render_png_pages", lambda report: captured.append(report) or (b"page-1", b"page-2"))
    sender = Sender()
    dependencies = deps(sender=sender)
    dependencies = Dependencies(
        dependencies.calendar, dependencies.data, dependencies.signals, dependencies.sender_factory,
        dependencies.output, dependencies.settings, enricher, AssessmentScorer(),
    )

    result = run_scan(dependencies, now=NOW, send=True)

    expected = ("AAPL", "AMZN", "GOOGL", "META", "MSFT", "NVDA", "QQQ", "SPY", "TSLA")
    assert tuple(item.symbol for item in enricher.contexts) == expected
    assert tuple(item.candidate.signal.symbol for item in captured[0].assessments) == expected
    assert sender.images == [b"page-1", b"page-2"]
    assert result.enrichment_failure_count == 0


def test_all_enrichment_failures_still_deliver_and_are_counted(monkeypatch):
    enricher = FakeEnricher(failed=True)
    monkeypatch.setattr("market_scanner.main.render_png_pages", lambda report: (b"technical-report",))
    sender = Sender()
    base = deps(sender=sender)
    dependencies = Dependencies(
        base.calendar, base.data, base.signals, base.sender_factory, base.output, base.settings,
        enricher, AssessmentScorer(),
    )

    result = run_scan(dependencies, now=NOW, send=True)

    assert result.status == RunStatus.SUCCESS
    assert result.enrichment_failure_count == 9
    assert sender.images == [b"technical-report"]


def test_scoring_failure_for_one_candidate_does_not_block_delivery(monkeypatch):
    class BrokenScorer:
        def score(self, candidate, bundle):
            raise TypeError("malformed provider value")

    monkeypatch.setattr("market_scanner.main.render_png", lambda report: b"technical-fallback")
    sender = Sender()
    base = deps(sender=sender)
    dependencies = Dependencies(base.calendar, base.data, base.signals, base.sender_factory, base.output, base.settings, FakeEnricher(), BrokenScorer())

    result = run_scan(dependencies, now=NOW, send=True)

    assert result.status == RunStatus.SUCCESS
    assert result.enrichment_failure_count == 9
    assert sender.images == [b"technical-fallback"]


def test_dependency_assembly_uses_massive_primary_and_yahoo_fallback_when_configured():
    dependencies = _dependencies(Settings(massive_api_key="configured-secret"))

    assert isinstance(dependencies.data, FallbackMarketData)
    assert isinstance(dependencies.data._primary, MassiveMarketData)
    assert isinstance(dependencies.data._fallback, YahooMarketData)
    assert isinstance(dependencies.enrichment.providers["event_news"], FallbackEventNewsProvider)
    assert isinstance(dependencies.enrichment.providers["fundamental"], YahooFundamentalsProvider)
    assert isinstance(dependencies.enrichment.providers["options"], YahooOptionsProvider)
    assert "configured-secret" not in repr(dependencies.settings)


def test_dependency_assembly_remains_yahoo_only_without_massive_key():
    dependencies = _dependencies(Settings())

    assert isinstance(dependencies.data, YahooMarketData)
    assert isinstance(dependencies.enrichment.providers["event_news"], YahooEventNewsProvider)
    assert isinstance(dependencies.enrichment.providers["fundamental"], YahooFundamentalsProvider)
    assert isinstance(dependencies.enrichment.providers["options"], YahooOptionsProvider)


def test_run_outputs_provider_summary_for_operational_visibility():
    output = []
    assembled = _dependencies(Settings(massive_api_key="configured-secret"))
    assembled.data._primary = FakeData()
    assembled.data._fallback = FakeData()
    dependencies = Dependencies(
        FakeCalendar(), assembled.data, FakeSignals(), lambda: Sender(), output.append,
        assembled.settings, None, None,
    )

    result = run_scan(dependencies, now=NOW, send=False)

    assert result.status == RunStatus.SUCCESS
    assert any(line.startswith("providers market=massive") for line in output)
    assert any("fundamentals=yahoo options=yahoo" in line for line in output)
