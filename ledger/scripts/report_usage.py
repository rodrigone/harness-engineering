#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///

"""Report token spend per request, period, model, and function."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from usage_ledger import (
    Bucket,
    CurrencyCode,
    Dimension,
    LedgerError,
    Money,
    Period,
    RateCard,
    Report,
    aggregate,
    load_rate_card,
    price_record,
    require_zone,
)
from usage_sources import (
    Ingest,
    IngestDiagnostics,
    merge,
    read_imports,
    read_transcripts,
)

DEFAULT_RATE_CARD = Path(__file__).resolve().parent.parent / "rate-card.json"
DEFAULT_TRANSCRIPTS = Path.home() / ".claude" / "projects"
DEFAULT_DIMENSIONS = "surface,model"
CENTS = Decimal("0.0001")
ONE_DAY = timedelta(days=1)


def parse_dimensions(value: str) -> tuple[Dimension, ...]:
    names = [name.strip() for name in value.split(",") if name.strip()]
    if not names:
        raise argparse.ArgumentTypeError("--by needs at least one dimension")
    dimensions: list[Dimension] = []
    for name in names:
        try:
            dimension = Dimension(name)
        except ValueError:
            allowed = ", ".join(item.value for item in Dimension)
            raise argparse.ArgumentTypeError(
                f"unknown dimension {name!r}; choose from {allowed}"
            ) from None
        if dimension in dimensions:
            raise argparse.ArgumentTypeError(f"dimension {name!r} is repeated")
        dimensions.append(dimension)
    return tuple(dimensions)


def parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an ISO date: {value!r}") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="report_usage.py", description=__doc__, allow_abbrev=False
    )
    parser.add_argument(
        "--transcripts",
        action="append",
        type=Path,
        metavar="PATH",
        help=f"transcript file or directory (default: {DEFAULT_TRANSCRIPTS})",
    )
    parser.add_argument(
        "--no-transcripts",
        action="store_true",
        help="report only imported events",
    )
    parser.add_argument(
        "--import",
        dest="imports",
        action="append",
        type=Path,
        default=[],
        metavar="PATH",
        help="usage events exported as .json, .jsonl, or .csv (repeatable)",
    )
    parser.add_argument("--rate-card", type=Path, default=DEFAULT_RATE_CARD)
    parser.add_argument(
        "--period", type=Period, choices=list(Period), default=Period.DAY
    )
    parser.add_argument(
        "--by",
        type=parse_dimensions,
        default=parse_dimensions(DEFAULT_DIMENSIONS),
        help=f"comma-separated dimensions (default: {DEFAULT_DIMENSIONS})",
    )
    parser.add_argument("--since", type=parse_day, metavar="YYYY-MM-DD")
    parser.add_argument("--until", type=parse_day, metavar="YYYY-MM-DD")
    parser.add_argument(
        "--currency",
        action="append",
        metavar="CODE",
        help="render this currency (repeatable; default: every rate-card currency)",
    )
    parser.add_argument("--timezone", metavar="IANA_ZONE")
    parser.add_argument(
        "--top", type=int, metavar="N", help="keep the N costliest rows per period"
    )
    return parser


def collect(arguments: argparse.Namespace, card: RateCard) -> Ingest:
    ingests: list[Ingest] = []
    if not arguments.no_transcripts:
        roots = arguments.transcripts or [DEFAULT_TRANSCRIPTS]
        present = [root for root in roots if root.expanduser().exists()]
        if present:
            ingests.append(read_transcripts(present, card.surface_rules))
        elif arguments.transcripts:
            raise LedgerError(f"{roots[0]}: transcript path does not exist")
    if arguments.imports:
        ingests.append(read_imports(arguments.imports, card.surface_rules))
    return merge(ingests)


def period_bounds(period_key: str, period: Period) -> tuple[str, str]:
    """The first and last calendar day a bucket key covers."""

    match period:
        case Period.DAY:
            return period_key, period_key
        case Period.WEEK:
            year, week = period_key.split("-W")
            first = date.fromisocalendar(int(year), int(week), 1)
            last = date.fromisocalendar(int(year), int(week), 7)
            return first.isoformat(), last.isoformat()
        case Period.MONTH:
            year, month = (int(part) for part in period_key.split("-"))
            first = date(year, month, 1)
            last = date(year + month // 12, month % 12 + 1, 1) - ONE_DAY
            return first.isoformat(), last.isoformat()
    raise LedgerError(f"unsupported reporting period: {period}")


def in_window(
    bucket: Bucket, since: date | None, until: date | None, period: Period
) -> bool:
    first, last = period_bounds(bucket.period_key, period)
    if since is not None and last < since.isoformat():
        return False
    return until is None or first <= until.isoformat()


def money_text(amount: Money, card: RateCard, currency: CurrencyCode) -> str:
    rate = card.rate_for(currency)
    converted = amount if rate is None else rate.convert(amount)
    return f"{converted.amount.quantize(CENTS, rounding=ROUND_HALF_UP):,}"


def render_table(
    rows: Sequence[Sequence[str]], headers: Sequence[str], label_columns: int
) -> str:
    """Left-align the label columns and right-align every measured column."""

    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def justify(cell: str, index: int) -> str:
        return (
            cell.ljust(widths[index])
            if index < label_columns
            else cell.rjust(widths[index])
        )

    lines = [
        "  ".join(justify(header, index) for index, header in enumerate(headers)),
        "  ".join("-" * width for width in widths),
    ]
    lines.extend(
        "  ".join(justify(cell, index) for index, cell in enumerate(row))
        for row in rows
    )
    return "\n".join(lines)


def measure_columns(
    bucket: Bucket,
    card: RateCard,
    currencies: Sequence[CurrencyCode],
    show_unpriced: bool,
) -> list[str]:
    tokens = bucket.tokens
    columns = [f"{bucket.requests:,}"]
    if show_unpriced:
        columns.append(f"{bucket.unpriced_requests:,}")
    columns += [
        f"{tokens.input_tokens:,}",
        f"{tokens.cache_write_tokens:,}",
        f"{tokens.cache_read_tokens:,}",
        f"{tokens.output_tokens:,}",
        f"{tokens.thinking_tokens:,}",
    ]
    columns.extend(money_text(bucket.cost.total, card, code) for code in currencies)
    return columns


def rank_buckets(report: Report, top: int | None) -> list[Bucket]:
    if top is None:
        return list(report.buckets)
    by_period: dict[str, list[Bucket]] = {}
    for bucket in report.buckets:
        by_period.setdefault(bucket.period_key, []).append(bucket)
    kept: list[Bucket] = []
    for period_key in sorted(by_period):
        ranked = sorted(
            by_period[period_key],
            key=lambda item: item.cost.total.amount,
            reverse=True,
        )
        kept.extend(ranked[:top])
    kept.sort(key=lambda item: (item.period_key, item.group))
    return kept


def render_report(
    report: Report, card: RateCard, currencies: Sequence[CurrencyCode], top: int | None
) -> str:
    show_unpriced = report.total.unpriced_requests > 0
    headers = [
        "period",
        *(dimension.value for dimension in report.dimensions),
        "reqs",
        *(["unpriced"] if show_unpriced else []),
        "input",
        "cache_w",
        "cache_r",
        "output",
        "thinking",
        *currencies,
    ]
    rows = [
        [
            bucket.period_key,
            *bucket.group,
            *measure_columns(bucket, card, currencies, show_unpriced),
        ]
        for bucket in rank_buckets(report, top)
    ]
    rows.append(
        [
            "TOTAL",
            *("" for _ in report.dimensions),
            *measure_columns(report.total, card, currencies, show_unpriced),
        ]
    )
    return render_table(rows, headers, 1 + len(report.dimensions))


def render_breakdown(
    report: Report, card: RateCard, currencies: Sequence[CurrencyCode]
) -> str:
    cost = report.total.cost
    total = cost.total.amount
    rows = [
        [
            label,
            "n/a" if total == 0 else f"{amount.amount / total * 100:.1f}%",
            *(money_text(amount, card, code) for code in currencies),
        ]
        for label, amount in (
            ("input", cost.input_cost),
            ("cache write", cost.cache_write_cost),
            ("cache read", cost.cache_read_cost),
            ("output", cost.output_cost),
        )
    ]
    return render_table(rows, ["cost component", "share", *currencies], 1)


def render_diagnostics(report: Report, diagnostics: IngestDiagnostics) -> str:
    lines = [
        f"files read: {diagnostics.files_read:,}",
        f"lines read: {diagnostics.lines_read:,}",
        f"duplicate content lines collapsed: {diagnostics.collapsed_content_lines:,}",
    ]
    if diagnostics.unparsable_lines:
        lines.append(f"unparsable lines skipped: {diagnostics.unparsable_lines:,}")
    if diagnostics.cache_writes_without_ttl:
        lines.append(
            "cache writes counted at the 5m rate for lack of TTL detail: "
            f"{diagnostics.cache_writes_without_ttl:,}"
        )
    for conflict in diagnostics.conflicting_repeats:
        lines.append(f"conflict: {conflict}")
    for reason, count in report.unpriced_reasons.items():
        lines.append(f"unpriced ({count:,} requests): {reason}")
    for entrypoint, count in report.unclassified_entrypoints.items():
        lines.append(
            f"unclassified entrypoint {entrypoint!r} ({count:,} requests): "
            "add it to surfaces in the rate card"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    try:
        card = load_rate_card(arguments.rate_card)
        if arguments.timezone is not None:
            card = RateCard(
                reporting_zone=require_zone(arguments.timezone, "--timezone"),
                base_currency=card.base_currency,
                cache=card.cache,
                tier_multipliers=card.tier_multipliers,
                surface_rules=card.surface_rules,
                models=card.models,
                exchange_rates=card.exchange_rates,
            )
        currencies = (
            tuple(CurrencyCode(code.upper()) for code in arguments.currency)
            if arguments.currency
            else card.currencies()
        )
        for currency in currencies:
            card.rate_for(currency)

        ingest = collect(arguments, card)
        report = aggregate(
            (price_record(record, card) for record in ingest.records),
            period=arguments.period,
            dimensions=arguments.by,
            card=card,
        )
        report = Report(
            period=report.period,
            dimensions=report.dimensions,
            buckets=tuple(
                bucket
                for bucket in report.buckets
                if in_window(bucket, arguments.since, arguments.until, report.period)
            ),
            total=report.total,
            unpriced_reasons=report.unpriced_reasons,
            unclassified_entrypoints=report.unclassified_entrypoints,
        )
    except LedgerError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(f"rate card: {arguments.rate_card}")
    print(f"reporting zone: {card.reporting_zone.key}   period: {report.period.value}")
    for currency in currencies:
        rate = card.rate_for(currency)
        if rate is not None:
            print(
                f"{rate.base}->{rate.quote} {rate.rate} "
                f"(as of {rate.as_of.isoformat()}, {rate.source})"
            )
    print()
    print(render_report(report, card, currencies, arguments.top))
    print()
    print(render_breakdown(report, card, currencies))
    print()
    print(render_diagnostics(report, ingest.diagnostics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
