from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, time
from enum import StrEnum
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .amplitude import MassiveAmplitude

from .calendar import MarketSessionService
from .config import ConfigError, Settings, SYMBOLS
from .data import FallbackMarketData, YahooMarketData
from .enrichment import CandidateInput, EnrichmentRunner
from .event_news import FallbackEventNewsProvider, MacroCalendar, MassiveEventNewsProvider, YahooEventNewsProvider
from .image_report import render_png, render_png_pages
from .massive import MassiveClient
from .massive_data import MassiveMarketData
from .models import DimensionStatus, QuoteStatus
from .options import YahooOptionsProvider
from .premarket import evaluate_premarket, rank_candidates
from .providers import YahooFundamentalsProvider, YahooMarketContextProvider
from .report import ScanReport, WeComClient, render_markdown
from .scoring import AssessmentScorer
from .signals import SignalEngine


NY = ZoneInfo("America/New_York")


def schedule_metadata(scan_start, runner_start, trigger):
    actual = scan_start.astimezone(NY)
    expected = datetime.combine(actual.date(), time(8, 30), NY)
    offset = (actual - expected).total_seconds()
    window = "early" if offset < 0 else "late" if offset > 900 else "in_window"
    return dict(trigger=trigger, scheduled_target=expected.isoformat(),
                target_basis="scan_date_america_new_york", runner_start=runner_start,
                actual_scan_start=actual.isoformat(), offset_seconds=offset,
                window=window, eligible_for_scheduled_validation=trigger == "schedule" and window == "in_window")


class RunStatus(StrEnum):
    SUCCESS = "success"
    SKIPPED_MARKET_CLOSED = "skipped_market_closed"
    DATA_FAILED = "data_failed"
    DELIVERY_FAILED = "delivery_failed"


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    candidate_count: int = 0
    failure_count: int = 0
    enrichment_failure_count: int = 0


@dataclass(frozen=True)
class Dependencies:
    calendar: object
    data: object
    signals: object
    sender_factory: Callable[[], object]
    output: Callable[[str], None] = print
    settings: Settings = field(default_factory=Settings)
    enrichment: object | None = None
    scorer: object | None = None
    amplitude: object | None = None
    quote_data: object | None = None


def _provider_summary(deps: Dependencies) -> str:
    market = deps.data.source_summary() if hasattr(deps.data, "source_summary") else "market=yahoo"
    news = "news=yahoo"
    if deps.enrichment is not None:
        provider = getattr(deps.enrichment, "providers", {}).get("event_news")
        if provider is not None and hasattr(provider, "source_summary"):
            news = provider.source_summary()
    return f"providers {market} {news} fundamentals=yahoo options=yahoo"


def run_scan(deps: Dependencies, *, now: datetime, send: bool, archive: Path | None = None,
             quote_clock: Callable[[], datetime] | None = None, archive_metadata: dict | None = None) -> RunResult:
    def save(**payload):
        if archive is not None:
            archive.parent.mkdir(parents=True, exist_ok=True)
            archive.write_text(json.dumps({"scan_time": now.isoformat(), **(archive_metadata or {}), **payload}, ensure_ascii=False,
                                          indent=2, default=str), encoding="utf-8")

    session = deps.calendar.session_for(now.astimezone(NY).date())
    if session is None:
        save(status=RunStatus.SKIPPED_MARKET_CLOSED)
        return RunResult(RunStatus.SKIPPED_MARKET_CLOSED)

    signals = {}
    bars_by_symbol = {}
    failures: list[str] = []
    qqq_trend_ok = False
    benchmark_trends: dict[str, bool | None] = {"SPY": None, "QQQ": None}
    order = ("QQQ",) + tuple(symbol for symbol in SYMBOLS if symbol != "QQQ")
    for symbol in order:
        try:
            bars = deps.data.daily_history(symbol, session.opens_at)
            bars_by_symbol[symbol] = bars
            if symbol in benchmark_trends:
                benchmark_trends[symbol] = deps.signals.trend_qualifies(bars)
            if symbol == "QQQ":
                qqq_trend_ok = bool(benchmark_trends[symbol])
            signals[symbol] = deps.signals.evaluate(symbol, bars, qqq_trend_ok)
        except Exception:
            failures.append(symbol)
            signals[symbol] = None

    candidates = []
    quotes = {}
    quote_failures: list[str] = []
    quote_data = deps.quote_data if deps.quote_data is not None else deps.data
    for symbol in SYMBOLS:
        signal = signals.get(symbol)
        if signal is None and not (archive is not None and symbol in ("SPY", "QQQ")):
            continue
        requested_at = quote_clock() if quote_clock is not None else now
        quote = quote_data.premarket_quote(symbol, requested_at)
        if archive is not None:
            age = (requested_at - quote.observed_at).total_seconds() if quote.observed_at else None
            quotes[symbol] = dict(source=quote.source or (
                "yahoo" if quote.observed_at and isinstance(quote_data, YahooMarketData) else None),
                requested_at=requested_at.isoformat(), quote_time=quote.observed_at,
                age_seconds=age, status=quote.status, fallback_reason=quote.fallback_reason,
                massive_error_type=quote.massive_error_type, massive_http_status=quote.massive_http_status)
        if quote.status.value != "ok":
            quote_failures.append(symbol)
        if signal is None:
            continue
        candidates.append(evaluate_premarket(signal, quote, settings=deps.settings))
    candidates = rank_candidates(candidates)

    assessments = ()
    enrichment_failure_count = 0
    if candidates and deps.enrichment is not None and deps.scorer is not None:
        benchmarks = {symbol: bars_by_symbol[symbol] for symbol in ("SPY", "QQQ") if symbol in bars_by_symbol}
        contexts = tuple(
            CandidateInput(
                item.signal.symbol,
                item,
                bars_by_symbol[item.signal.symbol],
                benchmarks,
                item.quote.price if item.quote.status == QuoteStatus.OK else None,
                now,
            )
            for item in candidates
            if item.signal.symbol in bars_by_symbol
        )
        bundles = deps.enrichment.enrich(contexts)
        enrichment_failure_count = sum(
            any(
                result is not None and result.status == DimensionStatus.ERROR
                for result in (bundle.market, bundle.fundamental, bundle.event_news, bundle.options)
            )
            for bundle in bundles.values()
        )
        scored = []
        for item in contexts:
            try:
                scored.append(deps.scorer.score(item.candidate, bundles[item.symbol]))
            except Exception:
                enrichment_failure_count += 1
        assessments = tuple(scored)

    def benchmark_summary(symbol: str) -> str:
        trend = benchmark_trends[symbol]
        if trend is None:
            return f"{symbol} 数据异常"
        return f"{symbol} 趋势合格" if trend else f"{symbol} 趋势不合格"

    report = ScanReport(
        session=session,
        spy_summary=benchmark_summary("SPY"),
        qqq_summary=benchmark_summary("QQQ"),
        candidates=tuple(candidates),
        failures=tuple(dict.fromkeys((*failures, *quote_failures))),
        assessments=assessments,
    )
    if send:
        try:
            sender = deps.sender_factory()
            pages = render_png_pages(report) if assessments else (render_png(report),)
            for image_bytes in pages:
                sender.send_image(image_bytes)
        except Exception:
            return RunResult(RunStatus.DELIVERY_FAILED, len(candidates), len(failures), enrichment_failure_count)
    else:
        chunks = render_markdown(report)
        for chunk in chunks:
            deps.output(chunk)

    summary = _provider_summary(deps)
    deps.output(summary)

    status = RunStatus.DATA_FAILED if len(failures) == len(SYMBOLS) else RunStatus.SUCCESS
    observations = {}
    if archive is not None and deps.amplitude is not None:
        for item in candidates:
            symbol = item.signal.symbol
            observations[symbol] = deps.amplitude.assess(symbol, now)
            if observations[symbol]["flagged"]:
                deps.output(f"{symbol} 观察标签：盘前振幅偏高")
    save(status=status, providers=summary, report=asdict(report), quotes=quotes,
         amplitude_observations=observations, report_status=report.coverage_status,
         premarket_quote_mode=deps.settings.premarket_quote_source)
    return RunResult(status, len(candidates), len(failures), enrichment_failure_count)


def _dependencies(settings: Settings) -> Dependencies:
    yahoo_data = YahooMarketData(stale_minutes=settings.quote_stale_minutes)
    macro_calendar = MacroCalendar()
    yahoo_event_news = YahooEventNewsProvider(macro_calendar=macro_calendar, settings=settings)
    data = yahoo_data
    event_news = yahoo_event_news
    amplitude = None
    if settings.massive_api_key:
        massive_client = MassiveClient(
            settings.massive_api_key,
            base_url=settings.massive_base_url,
            timeout_seconds=settings.provider_timeout_seconds,
            retries=settings.provider_retries,
            min_request_interval=12.5,
        )
        if settings.premarket_quote_source != "yahoo":
            amplitude = MassiveAmplitude(massive_client)
        data = FallbackMarketData(
            MassiveMarketData(
                massive_client,
                stale_minutes=settings.quote_stale_minutes,
            ),
            yahoo_data,
        )
        event_news = FallbackEventNewsProvider(
            MassiveEventNewsProvider(
                massive_client,
                macro_calendar=macro_calendar,
                settings=settings,
            ),
            yahoo_event_news,
        )
    enrichment = EnrichmentRunner(
        YahooMarketContextProvider(),
        YahooFundamentalsProvider(),
        event_news,
        YahooOptionsProvider(settings=settings),
        settings,
    )
    return Dependencies(
        calendar=MarketSessionService(),
        data=data,
        signals=SignalEngine(settings),
        sender_factory=lambda: WeComClient(settings.wecom_webhook_url or ""),
        settings=settings,
        enrichment=enrichment,
        scorer=AssessmentScorer(settings),
        amplitude=amplitude,
        quote_data=yahoo_data if settings.premarket_quote_source == "yahoo" else None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan US equities before market open")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", help="send report to enterprise WeChat")
    mode.add_argument("--dry-run", action="store_true", help="print report only (default)")
    parser.add_argument("--archive-json", type=Path, help="write a dry-run snapshot")
    args = parser.parse_args(argv)
    if args.send and args.archive_json:
        parser.error("--archive-json is only available for dry runs")
    try:
        settings = Settings.from_env(require_webhook=args.send)
    except ConfigError as exc:
        parser.error(str(exc))
    deps = _dependencies(settings)
    now = datetime.now(NY)
    timing = schedule_metadata(now, os.getenv("SCAN_RUNNER_START"), os.getenv("GITHUB_EVENT_NAME", "local"))
    result = run_scan(deps, now=now, send=args.send, archive=args.archive_json,
                      quote_clock=lambda: datetime.now(NY), archive_metadata={"schedule": timing})
    if result.status in {RunStatus.SUCCESS, RunStatus.SKIPPED_MARKET_CLOSED}:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
