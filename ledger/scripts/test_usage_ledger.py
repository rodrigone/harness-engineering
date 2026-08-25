#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from report_usage import in_window, main, period_bounds
from usage_ledger import (
    ClassifiedSurface,
    CurrencyCode,
    Dimension,
    EntryPoint,
    LedgerError,
    MessageId,
    ModelId,
    Money,
    Period,
    PricedUsage,
    RecordSource,
    ThreadRole,
    TokenUsage,
    UnclassifiedSurface,
    UnpricedUsage,
    UsageRecord,
    aggregate,
    bucket_key,
    load_rate_card,
    parse_rate_card,
    price_record,
)
from usage_sources import merge, read_imports, read_transcripts

ROOT = Path(__file__).resolve().parents[2]
SHIPPED_RATE_CARD = ROOT / "ledger" / "rate-card.json"
SAO_PAULO = ZoneInfo("America/Sao_Paulo")
USD = CurrencyCode("USD")

CARD_DATA: dict[str, object] = {
    "schema_version": 1,
    "reporting": {"timezone": "America/Sao_Paulo", "base_currency": "USD"},
    "cache_policy": {
        "write_5m_multiplier": "1.25",
        "write_1h_multiplier": "2.0",
        "read_multiplier": "0.1",
    },
    "service_tier_multipliers": {"standard": "1", "batch": "0.5"},
    "surfaces": {
        "declared": ["chat", "code", "cowork"],
        "exact": {"cli": "code", "remote_cowork": "cowork"},
        "prefix": {"remote_": "code", "cowork": "cowork"},
    },
    "exchange_rates": [
        {"quote": "BRL", "rate": "5.00", "as_of": "2026-08-25", "source": "test"}
    ],
    "models": [
        {
            "id": "test-model",
            "aliases": ["test-model-dated"],
            "rates": [
                {
                    "effective_from": None,
                    "effective_until": None,
                    "speeds": {
                        "standard": {
                            "input_usd_per_mtok": "10",
                            "output_usd_per_mtok": "100",
                        },
                        "fast": {
                            "input_usd_per_mtok": "20",
                            "output_usd_per_mtok": "200",
                        },
                    },
                }
            ],
        },
        {
            "id": "dated-model",
            "rates": [
                {
                    "effective_from": None,
                    "effective_until": "2026-08-31",
                    "speeds": {
                        "standard": {
                            "input_usd_per_mtok": "2",
                            "output_usd_per_mtok": "10",
                        }
                    },
                },
                {
                    "effective_from": "2026-09-01",
                    "effective_until": None,
                    "speeds": {
                        "standard": {
                            "input_usd_per_mtok": "3",
                            "output_usd_per_mtok": "15",
                        }
                    },
                },
            ],
        },
    ],
}


def card_with(**overrides: object):
    data = json.loads(json.dumps(CARD_DATA))
    data.update(overrides)
    return parse_rate_card(data)


def build_card():
    return parse_rate_card(json.loads(json.dumps(CARD_DATA)))


def record(
    *,
    message_id: str = "msg-1",
    model: str = "test-model",
    occurred_at: str = "2026-08-20T15:00:00+00:00",
    tokens: TokenUsage | None = None,
    speed: str = "standard",
    tier: str = "standard",
    entrypoint: str = "cli",
    role: ThreadRole = ThreadRole.PRIMARY,
) -> UsageRecord:
    return UsageRecord(
        message_id=MessageId(message_id),
        occurred_at=datetime.fromisoformat(occurred_at),
        model=ModelId(model),
        tokens=tokens or TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000),
        speed=speed,
        service_tier=tier,
        entrypoint=EntryPoint(entrypoint),
        surface=build_card().surface_rules.classify(EntryPoint(entrypoint)),
        thread_role=role,
        source=RecordSource.TRANSCRIPT,
    )


TRANSCRIPT_USAGE: dict[str, object] = {
    "input_tokens": 7,
    "output_tokens": 100,
    "cache_creation_input_tokens": 300,
    "cache_read_input_tokens": 500,
    "cache_creation": {
        "ephemeral_5m_input_tokens": 100,
        "ephemeral_1h_input_tokens": 200,
    },
    "output_tokens_details": {"thinking_tokens": 40},
    "service_tier": "standard",
    "speed": "standard",
}


def transcript_line(
    message_id: str,
    block: str,
    *,
    usage: dict[str, object] | None = None,
    entrypoint: str = "cli",
    sidechain: bool = False,
    timestamp: str = "2026-08-20T15:00:00.000Z",
) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": timestamp,
            "entrypoint": entrypoint,
            "isSidechain": sidechain,
            "cwd": "/home/user/harness-engineering",
            "gitBranch": "trunk",
            "sessionId": "session-a",
            "effort": "high",
            "message": {
                "id": message_id,
                "model": "test-model",
                "content": [{"type": block}],
                "usage": usage if usage is not None else dict(TRANSCRIPT_USAGE),
            },
        }
    )


class TokenUsageTest(unittest.TestCase):
    def test_rejects_negative_counts(self) -> None:
        with self.assertRaises(LedgerError):
            TokenUsage(input_tokens=-1)

    def test_rejects_thinking_beyond_output(self) -> None:
        with self.assertRaises(LedgerError):
            TokenUsage(output_tokens=10, thinking_tokens=11)

    def test_adds_component_wise(self) -> None:
        total = TokenUsage(input_tokens=1, cache_write_1h_tokens=2) + TokenUsage(
            input_tokens=3, cache_read_tokens=4
        )
        self.assertEqual(total.input_tokens, 4)
        self.assertEqual(total.cache_write_tokens, 2)
        self.assertEqual(total.total_tokens, 10)


class MoneyTest(unittest.TestCase):
    def test_refuses_to_add_across_currencies(self) -> None:
        with self.assertRaises(LedgerError):
            Money.zero(USD) + Money.zero(CurrencyCode("BRL"))

    def test_rejects_lowercase_currency(self) -> None:
        with self.assertRaises(LedgerError):
            Money(amount=Decimal(1), currency=CurrencyCode("usd"))


class RateCardParsingTest(unittest.TestCase):
    def test_parses_shipped_rate_card(self) -> None:
        card = load_rate_card(SHIPPED_RATE_CARD)
        self.assertIn(ModelId("claude-opus-5"), card.models)
        self.assertIn(ModelId("claude-haiku-4-5-20251001"), card.models)
        self.assertEqual(card.reporting_zone.key, "America/Sao_Paulo")

    def test_rejects_unknown_top_level_field(self) -> None:
        with self.assertRaises(LedgerError):
            card_with(surprise=1)

    def test_rejects_wrong_schema_version(self) -> None:
        with self.assertRaises(LedgerError):
            card_with(schema_version=99)

    def test_rejects_overlapping_rate_periods(self) -> None:
        data = json.loads(json.dumps(CARD_DATA))
        periods = data["models"][1]["rates"]
        periods[1]["effective_from"] = "2026-08-15"
        with self.assertRaises(LedgerError):
            parse_rate_card(data)

    def test_rejects_duplicate_model_identity(self) -> None:
        data = json.loads(json.dumps(CARD_DATA))
        data["models"].append(dict(data["models"][0]))
        with self.assertRaises(LedgerError):
            parse_rate_card(data)

    def test_rejects_period_without_standard_speed(self) -> None:
        data = json.loads(json.dumps(CARD_DATA))
        del data["models"][0]["rates"][0]["speeds"]["standard"]
        with self.assertRaises(LedgerError):
            parse_rate_card(data)

    def test_rejects_rule_naming_undeclared_surface(self) -> None:
        data = json.loads(json.dumps(CARD_DATA))
        data["surfaces"]["exact"]["cli"] = "terminal"
        with self.assertRaises(LedgerError):
            parse_rate_card(data)


class SurfaceRulesTest(unittest.TestCase):
    def test_exact_rule_beats_prefix_rule(self) -> None:
        rules = build_card().surface_rules
        surface = rules.classify(EntryPoint("remote_cowork"))
        self.assertEqual(surface, ClassifiedSurface(name="cowork"))

    def test_prefix_rule_catches_unlisted_family_member(self) -> None:
        rules = build_card().surface_rules
        self.assertEqual(
            rules.classify(EntryPoint("remote_mobile")), ClassifiedSurface(name="code")
        )

    def test_unknown_entrypoint_is_preserved_not_guessed(self) -> None:
        surface = build_card().surface_rules.classify(EntryPoint("carrier-pigeon"))
        self.assertEqual(surface, UnclassifiedSurface(entrypoint="carrier-pigeon"))


class PricingTest(unittest.TestCase):
    def test_prices_a_plain_request_exactly(self) -> None:
        priced = price_record(record(), build_card())
        assert isinstance(priced, PricedUsage)
        self.assertEqual(priced.breakdown.input_cost.amount, Decimal("10"))
        self.assertEqual(priced.breakdown.output_cost.amount, Decimal("100"))
        self.assertEqual(priced.breakdown.total.amount, Decimal("110"))

    def test_applies_each_cache_multiplier_to_the_input_price(self) -> None:
        tokens = TokenUsage(
            cache_write_5m_tokens=1_000_000,
            cache_write_1h_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        )
        priced = price_record(record(tokens=tokens), build_card())
        assert isinstance(priced, PricedUsage)
        # (1.25 + 2.0) * $10 write, 0.1 * $10 read.
        self.assertEqual(priced.breakdown.cache_write_cost.amount, Decimal("32.5"))
        self.assertEqual(priced.breakdown.cache_read_cost.amount, Decimal("1"))

    def test_batch_tier_halves_the_bill(self) -> None:
        priced = price_record(record(tier="batch"), build_card())
        assert isinstance(priced, PricedUsage)
        self.assertEqual(priced.breakdown.total.amount, Decimal("55"))

    def test_fast_speed_uses_its_own_rate(self) -> None:
        priced = price_record(record(speed="fast"), build_card())
        assert isinstance(priced, PricedUsage)
        self.assertEqual(priced.breakdown.total.amount, Decimal("220"))

    def test_thinking_tokens_are_not_billed_twice(self) -> None:
        plain = price_record(
            record(tokens=TokenUsage(output_tokens=1_000_000)), build_card()
        )
        thinking = price_record(
            record(tokens=TokenUsage(output_tokens=1_000_000, thinking_tokens=900_000)),
            build_card(),
        )
        assert isinstance(plain, PricedUsage)
        assert isinstance(thinking, PricedUsage)
        self.assertEqual(plain.breakdown.total, thinking.breakdown.total)

    def test_alias_resolves_to_the_same_rate(self) -> None:
        priced = price_record(record(model="test-model-dated"), build_card())
        assert isinstance(priced, PricedUsage)
        self.assertEqual(priced.breakdown.total.amount, Decimal("110"))

    def test_picks_the_rate_period_covering_the_request(self) -> None:
        card = build_card()
        tokens = TokenUsage(input_tokens=1_000_000)
        before = price_record(
            record(
                model="dated-model",
                tokens=tokens,
                occurred_at="2026-08-31T12:00:00+00:00",
            ),
            card,
        )
        after = price_record(
            record(
                model="dated-model",
                tokens=tokens,
                occurred_at="2026-09-01T12:00:00+00:00",
            ),
            card,
        )
        assert isinstance(before, PricedUsage)
        assert isinstance(after, PricedUsage)
        self.assertEqual(before.breakdown.total.amount, Decimal("2"))
        self.assertEqual(after.breakdown.total.amount, Decimal("3"))

    def test_unknown_model_is_reported_not_silently_free(self) -> None:
        unpriced = price_record(record(model="mystery"), build_card())
        assert isinstance(unpriced, UnpricedUsage)
        self.assertIn("mystery", unpriced.reason)

    def test_unknown_speed_and_tier_are_reported(self) -> None:
        card = build_card()
        for outcome in (
            price_record(record(speed="warp"), card),
            price_record(record(tier="priority"), card),
        ):
            self.assertIsInstance(outcome, UnpricedUsage)

    def test_exchange_conversion_reports_its_basis(self) -> None:
        card = build_card()
        rate = card.rate_for(CurrencyCode("BRL"))
        assert rate is not None
        self.assertEqual(
            rate.convert(Money(amount=Decimal("2"), currency=USD)).amount, Decimal("10")
        )
        with self.assertRaises(LedgerError):
            card.rate_for(CurrencyCode("EUR"))


class TranscriptReadingTest(unittest.TestCase):
    def read(self, lines: list[str]):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.jsonl"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return read_transcripts([Path(directory)], build_card().surface_rules)

    def test_counts_one_request_per_message_not_per_content_block(self) -> None:
        ingest = self.read(
            [
                transcript_line("msg-a", "thinking"),
                transcript_line("msg-a", "text"),
                transcript_line("msg-a", "tool_use"),
                transcript_line("msg-b", "thinking"),
            ]
        )
        self.assertEqual(len(ingest.records), 2)
        self.assertEqual(ingest.diagnostics.collapsed_content_lines, 2)
        self.assertEqual(sum(item.tokens.output_tokens for item in ingest.records), 200)

    def test_reads_the_cache_ttl_split(self) -> None:
        ingest = self.read([transcript_line("msg-a", "text")])
        tokens = ingest.records[0].tokens
        self.assertEqual(tokens.cache_write_5m_tokens, 100)
        self.assertEqual(tokens.cache_write_1h_tokens, 200)
        self.assertEqual(tokens.cache_read_tokens, 500)
        self.assertEqual(tokens.thinking_tokens, 40)

    def test_rejects_a_cache_split_that_contradicts_the_total(self) -> None:
        usage: dict[str, object] = dict(TRANSCRIPT_USAGE)
        usage["cache_creation"] = {
            "ephemeral_5m_input_tokens": 1,
            "ephemeral_1h_input_tokens": 1,
        }
        with self.assertRaises(LedgerError):
            self.read([transcript_line("msg-a", "text", usage=usage)])

    def test_flags_cache_writes_that_arrive_without_ttl_detail(self) -> None:
        usage: dict[str, object] = {
            "input_tokens": 1,
            "output_tokens": 1,
            "cache_creation_input_tokens": 900,
            "cache_read_input_tokens": 0,
        }
        ingest = self.read([transcript_line("msg-a", "text", usage=usage)])
        self.assertEqual(ingest.diagnostics.cache_writes_without_ttl, 1)
        self.assertEqual(ingest.records[0].tokens.cache_write_5m_tokens, 900)

    def test_separates_subagent_work_from_the_primary_thread(self) -> None:
        ingest = self.read(
            [
                transcript_line("msg-a", "text"),
                transcript_line("msg-b", "text", sidechain=True),
            ]
        )
        roles = {item.message_id: item.thread_role for item in ingest.records}
        self.assertEqual(roles[MessageId("msg-a")], ThreadRole.PRIMARY)
        self.assertEqual(roles[MessageId("msg-b")], ThreadRole.SUBAGENT)

    def test_survives_a_half_written_final_line(self) -> None:
        ingest = self.read([transcript_line("msg-a", "text"), '{"type": "assis'])
        self.assertEqual(len(ingest.records), 1)
        self.assertEqual(ingest.diagnostics.unparsable_lines, 1)

    def test_reports_a_repeat_that_changes_the_usage(self) -> None:
        usage: dict[str, object] = dict(TRANSCRIPT_USAGE)
        usage["output_tokens"] = 999
        ingest = self.read(
            [
                transcript_line("msg-a", "text"),
                transcript_line("msg-a", "tool_use", usage=usage),
            ]
        )
        self.assertEqual(len(ingest.records), 1)
        self.assertEqual(len(ingest.diagnostics.conflicting_repeats), 1)

    def test_derives_project_and_branch(self) -> None:
        ingest = self.read([transcript_line("msg-a", "text")])
        self.assertEqual(ingest.records[0].project, "harness-engineering")
        self.assertEqual(ingest.records[0].branch, "trunk")

    def test_missing_transcript_path_is_an_error(self) -> None:
        with self.assertRaises(LedgerError):
            read_transcripts([Path("/nonexistent/path")], build_card().surface_rules)


class ImportReadingTest(unittest.TestCase):
    rows = [
        {
            "message_id": "chat-1",
            "occurred_at": "2026-08-20T15:00:00Z",
            "model": "test-model",
            "surface": "chat",
            "input_tokens": 1_000_000,
            "output_tokens": 0,
        }
    ]

    def read(self, name: str, body: str):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / name
            path.write_text(body, encoding="utf-8")
            return read_imports([path], build_card().surface_rules)

    def test_reads_a_json_array(self) -> None:
        ingest = self.read("chat.json", json.dumps(self.rows))
        self.assertEqual(len(ingest.records), 1)
        self.assertEqual(ingest.records[0].surface, ClassifiedSurface(name="chat"))
        self.assertEqual(ingest.records[0].source, RecordSource.IMPORT)

    def test_reads_json_lines(self) -> None:
        ingest = self.read("chat.jsonl", json.dumps(self.rows[0]) + "\n")
        self.assertEqual(len(ingest.records), 1)

    def test_reads_csv_with_blank_optional_columns(self) -> None:
        body = (
            "message_id,occurred_at,model,surface,input_tokens,output_tokens,project\n"
            "chat-1,2026-08-20T15:00:00Z,test-model,chat,1000000,0,\n"
        )
        ingest = self.read("chat.csv", body)
        self.assertEqual(ingest.records[0].tokens.input_tokens, 1_000_000)
        self.assertIsNone(ingest.records[0].project)

    def test_rejects_an_unknown_column(self) -> None:
        row = dict(self.rows[0]) | {"cost_usd": "1.00"}
        with self.assertRaises(LedgerError):
            self.read("chat.json", json.dumps([row]))

    def test_rejects_a_surface_the_rate_card_does_not_declare(self) -> None:
        row = dict(self.rows[0]) | {"surface": "telepathy"}
        with self.assertRaises(LedgerError):
            self.read("chat.json", json.dumps([row]))

    def test_rejects_a_naive_timestamp(self) -> None:
        row = dict(self.rows[0]) | {"occurred_at": "2026-08-20T15:00:00"}
        with self.assertRaises(LedgerError):
            self.read("chat.json", json.dumps([row]))


class MergeTest(unittest.TestCase):
    def test_one_message_id_from_two_sources_is_not_counted_twice(self) -> None:
        transcript = record(message_id="shared")
        imported = UsageRecord(
            message_id=MessageId("shared"),
            occurred_at=datetime(2026, 8, 20, 15, tzinfo=UTC),
            model=ModelId("test-model"),
            tokens=TokenUsage(input_tokens=5),
            speed="standard",
            service_tier="standard",
            entrypoint=EntryPoint("chat"),
            surface=ClassifiedSurface(name="chat"),
            thread_role=ThreadRole.PRIMARY,
            source=RecordSource.IMPORT,
        )
        from usage_sources import Ingest, IngestDiagnostics

        merged = merge(
            [
                Ingest(records=(transcript,), diagnostics=IngestDiagnostics()),
                Ingest(records=(imported,), diagnostics=IngestDiagnostics()),
            ]
        )
        self.assertEqual(len(merged.records), 1)
        self.assertEqual(len(merged.diagnostics.conflicting_repeats), 1)


class BucketingTest(unittest.TestCase):
    def test_day_bucket_follows_the_reporting_zone_not_utc(self) -> None:
        # 02:00 UTC is still the previous evening in Sao Paulo.
        moment = datetime(2026, 8, 19, 2, 0, tzinfo=UTC)
        self.assertEqual(bucket_key(moment, Period.DAY, SAO_PAULO), "2026-08-18")
        self.assertEqual(bucket_key(moment, Period.DAY, UTC), "2026-08-19")

    def test_month_bucket_follows_the_reporting_zone(self) -> None:
        moment = datetime(2026, 9, 1, 2, 0, tzinfo=UTC)
        self.assertEqual(bucket_key(moment, Period.MONTH, SAO_PAULO), "2026-08")

    def test_week_bucket_uses_iso_weeks(self) -> None:
        moment = datetime(2026, 8, 20, 15, 0, tzinfo=UTC)
        self.assertEqual(bucket_key(moment, Period.WEEK, SAO_PAULO), "2026-W34")

    def test_period_bounds_cover_the_whole_bucket(self) -> None:
        self.assertEqual(
            period_bounds("2026-08", Period.MONTH), ("2026-08-01", "2026-08-31")
        )
        self.assertEqual(
            period_bounds("2026-12", Period.MONTH), ("2026-12-01", "2026-12-31")
        )
        self.assertEqual(
            period_bounds("2026-W34", Period.WEEK), ("2026-08-17", "2026-08-23")
        )

    def test_window_keeps_a_bucket_that_overlaps_the_range(self) -> None:
        from usage_ledger import Bucket, CostBreakdown

        bucket = Bucket(
            period_key="2026-W34",
            group=(),
            requests=1,
            unpriced_requests=0,
            tokens=TokenUsage.zero(),
            cost=CostBreakdown.zero(USD),
        )
        self.assertTrue(in_window(bucket, date(2026, 8, 23), None, Period.WEEK))
        self.assertFalse(in_window(bucket, date(2026, 8, 24), None, Period.WEEK))


class AggregateTest(unittest.TestCase):
    def test_groups_by_dimension_and_keeps_unpriced_visible(self) -> None:
        card = build_card()
        records = [
            record(message_id="a", entrypoint="cli"),
            record(message_id="b", entrypoint="remote_mobile"),
            record(message_id="c", entrypoint="carrier-pigeon", model="mystery"),
        ]
        report = aggregate(
            (price_record(item, card) for item in records),
            period=Period.DAY,
            dimensions=[Dimension.SURFACE],
            card=card,
        )
        self.assertEqual(report.total.requests, 3)
        self.assertEqual(report.total.unpriced_requests, 1)
        self.assertEqual(report.total.cost.total.amount, Decimal("220"))
        self.assertEqual(report.unclassified_entrypoints, {"carrier-pigeon": 1})
        self.assertEqual(sum(report.unpriced_reasons.values()), 1)
        groups = {bucket.group[0] for bucket in report.buckets}
        self.assertEqual(groups, {"code", "?carrier-pigeon"})

    def test_bucket_rejects_more_unpriced_than_counted(self) -> None:
        from usage_ledger import Bucket, CostBreakdown

        with self.assertRaises(LedgerError):
            Bucket(
                period_key="2026-08-20",
                group=(),
                requests=1,
                unpriced_requests=2,
                tokens=TokenUsage.zero(),
                cost=CostBreakdown.zero(USD),
            )


class CommandTest(unittest.TestCase):
    def test_reports_imported_events_without_touching_transcripts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chat.json"
            path.write_text(
                json.dumps(
                    [
                        {
                            "message_id": "chat-1",
                            "occurred_at": "2026-08-20T15:00:00Z",
                            "model": "claude-opus-5",
                            "surface": "chat",
                            "input_tokens": 1000,
                            "output_tokens": 500,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            with contextlib.redirect_stdout(io.StringIO()) as captured:
                code = main(
                    [
                        "--no-transcripts",
                        "--import",
                        str(path),
                        "--period",
                        "month",
                        "--by",
                        "surface",
                    ]
                )
        self.assertIn("chat", captured.getvalue())
        self.assertEqual(code, 0)

    def test_rejects_an_unknown_dimension(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["--no-transcripts", "--by", "phase_of_moon"])


if __name__ == "__main__":
    unittest.main()
