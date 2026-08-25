"""Boundary decoders that turn logs and exports into counted usage records."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from usage_ledger import (
    ClassifiedSurface,
    EntryPoint,
    LedgerError,
    MessageId,
    ModelId,
    RecordSource,
    SessionId,
    Surface,
    SurfaceName,
    SurfaceRules,
    ThreadRole,
    TokenUsage,
    UsageRecord,
    require_count,
    require_instant,
    require_object,
    require_text,
)

DEFAULT_SPEED = "standard"
DEFAULT_SERVICE_TIER = "standard"

IMPORT_FIELDS = (
    "message_id",
    "occurred_at",
    "model",
    "surface",
    "entrypoint",
    "input_tokens",
    "output_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
    "cache_read_tokens",
    "thinking_tokens",
    "speed",
    "service_tier",
    "thread_role",
    "project",
    "branch",
    "effort",
    "session_id",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class IngestDiagnostics:
    """What the decoders had to skip, collapse, or assume."""

    files_read: int = 0
    lines_read: int = 0
    unparsable_lines: int = 0
    collapsed_content_lines: int = 0
    conflicting_repeats: tuple[str, ...] = ()
    cache_writes_without_ttl: int = 0

    def __add__(self, other: IngestDiagnostics) -> IngestDiagnostics:
        return IngestDiagnostics(
            files_read=self.files_read + other.files_read,
            lines_read=self.lines_read + other.lines_read,
            unparsable_lines=self.unparsable_lines + other.unparsable_lines,
            collapsed_content_lines=self.collapsed_content_lines
            + other.collapsed_content_lines,
            conflicting_repeats=self.conflicting_repeats + other.conflicting_repeats,
            cache_writes_without_ttl=self.cache_writes_without_ttl
            + other.cache_writes_without_ttl,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Ingest:
    """Deduplicated usage records with the diagnostics that produced them."""

    records: tuple[UsageRecord, ...]
    diagnostics: IngestDiagnostics


def optional_text(value: object, name: str) -> str | None:
    if value is None or value == "":
        return None
    return require_text(value, name)


def optional_count(value: object, name: str) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError as error:
            raise LedgerError(f"{name} must be an integer: {value!r}") from error
    return require_count(value, name)


def parse_thread_role(value: object, name: str) -> ThreadRole:
    if value is None or value == "":
        return ThreadRole.PRIMARY
    text = require_text(value, name)
    try:
        return ThreadRole(text)
    except ValueError as error:
        roles = ", ".join(role.value for role in ThreadRole)
        raise LedgerError(f"{name} must be one of {roles}: {text!r}") from error


def decode_transcript_usage(
    usage: Mapping[str, object], name: str
) -> tuple[TokenUsage, bool]:
    """Read one ``message.usage`` payload, reporting missing TTL detail."""

    declared_write = optional_count(
        usage.get("cache_creation_input_tokens"), f"{name} cache_creation_input_tokens"
    )
    raw_split = usage.get("cache_creation")
    ttl_missing = False
    if isinstance(raw_split, dict):
        write_5m = optional_count(
            raw_split.get("ephemeral_5m_input_tokens"), f"{name} 5m cache write"
        )
        write_1h = optional_count(
            raw_split.get("ephemeral_1h_input_tokens"), f"{name} 1h cache write"
        )
        if write_5m + write_1h != declared_write:
            raise LedgerError(
                f"{name}: cache_creation split {write_5m + write_1h} disagrees with "
                f"cache_creation_input_tokens {declared_write}"
            )
    else:
        # The API defaults to the five-minute TTL when a request does not ask
        # for the one-hour cache, so unsplit writes are counted there and the
        # assumption is surfaced in the diagnostics rather than hidden.
        write_5m, write_1h = declared_write, 0
        ttl_missing = declared_write > 0

    details = usage.get("output_tokens_details")
    thinking = 0
    if isinstance(details, dict):
        thinking = optional_count(details.get("thinking_tokens"), f"{name} thinking")

    return (
        TokenUsage(
            input_tokens=optional_count(usage.get("input_tokens"), f"{name} input"),
            output_tokens=optional_count(usage.get("output_tokens"), f"{name} output"),
            cache_write_5m_tokens=write_5m,
            cache_write_1h_tokens=write_1h,
            cache_read_tokens=optional_count(
                usage.get("cache_read_input_tokens"), f"{name} cache read"
            ),
            thinking_tokens=thinking,
        ),
        ttl_missing,
    )


def decode_transcript_line(
    entry: Mapping[str, object], rules: SurfaceRules, name: str
) -> tuple[UsageRecord, bool] | None:
    """Build a record from one assistant line, or skip a non-billing line."""

    if entry.get("type") != "assistant":
        return None
    message = entry.get("message")
    if not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None

    message_id = message.get("id")
    if not isinstance(message_id, str) or not message_id:
        raise LedgerError(f"{name}: assistant message is missing its id")

    entrypoint = EntryPoint(
        optional_text(entry.get("entrypoint"), f"{name} entrypoint") or "unknown"
    )
    tokens, ttl_missing = decode_transcript_usage(usage, name)
    cwd = optional_text(entry.get("cwd"), f"{name} cwd")
    record = UsageRecord(
        message_id=MessageId(message_id),
        occurred_at=require_instant(entry.get("timestamp"), f"{name} timestamp"),
        model=ModelId(require_text(message.get("model"), f"{name} model")),
        tokens=tokens,
        speed=optional_text(usage.get("speed"), f"{name} speed") or DEFAULT_SPEED,
        service_tier=optional_text(usage.get("service_tier"), f"{name} service tier")
        or DEFAULT_SERVICE_TIER,
        entrypoint=entrypoint,
        surface=rules.classify(entrypoint),
        thread_role=ThreadRole.SUBAGENT
        if entry.get("isSidechain") is True
        else ThreadRole.PRIMARY,
        source=RecordSource.TRANSCRIPT,
        effort=optional_text(entry.get("effort"), f"{name} effort"),
        project=None if cwd is None else Path(cwd).name,
        branch=optional_text(entry.get("gitBranch"), f"{name} branch"),
        session_id=None
        if (session := optional_text(entry.get("sessionId"), f"{name} session")) is None
        else SessionId(session),
    )
    return record, ttl_missing


def iter_transcript_files(roots: Sequence[Path]) -> Iterator[Path]:
    """Yield every transcript file under the given files or directories."""

    seen: set[Path] = set()
    for root in roots:
        resolved = root.expanduser()
        if resolved.is_dir():
            candidates: Iterable[Path] = sorted(resolved.rglob("*.jsonl"))
        elif resolved.exists():
            candidates = [resolved]
        else:
            raise LedgerError(f"{root}: transcript path does not exist")
        for candidate in candidates:
            real = candidate.resolve()
            if real not in seen:
                seen.add(real)
                yield candidate


def read_transcripts(roots: Sequence[Path], rules: SurfaceRules) -> Ingest:
    """Decode transcripts, counting each model request exactly once.

    Claude Code writes one ``assistant`` line per content block and repeats the
    same ``message.usage`` on each of them. Folding by ``message.id`` is what
    keeps a multi-block turn from being billed several times over.
    """

    records: dict[MessageId, UsageRecord] = {}
    conflicts: list[str] = []
    files = 0
    lines = 0
    unparsable = 0
    collapsed = 0
    ttl_missing = 0

    for path in iter_transcript_files(roots):
        files += 1
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                lines += 1
                name = f"{path}:{number}"
                try:
                    entry = require_object(json.loads(line), name)
                except (json.JSONDecodeError, LedgerError):
                    # A live session can leave a half-written final line.
                    unparsable += 1
                    continue
                decoded = decode_transcript_line(entry, rules, name)
                if decoded is None:
                    continue
                record, missing = decoded
                previous = records.get(record.message_id)
                if previous is None:
                    records[record.message_id] = record
                    if missing:
                        ttl_missing += 1
                    continue
                collapsed += 1
                if previous.tokens != record.tokens or previous.model != record.model:
                    conflicts.append(
                        f"{name}: {record.message_id} repeats with new usage"
                    )

    return Ingest(
        records=tuple(records.values()),
        diagnostics=IngestDiagnostics(
            files_read=files,
            lines_read=lines,
            unparsable_lines=unparsable,
            collapsed_content_lines=collapsed,
            conflicting_repeats=tuple(conflicts),
            cache_writes_without_ttl=ttl_missing,
        ),
    )


def decode_import_row(
    row: Mapping[str, object], rules: SurfaceRules, name: str
) -> UsageRecord:
    """Build a record from one hand-supplied or exported usage event."""

    unknown = sorted(set(row) - set(IMPORT_FIELDS))
    if unknown:
        raise LedgerError(f"{name} has unknown fields: {', '.join(unknown)}")

    declared_surface = optional_text(row.get("surface"), f"{name} surface")
    entrypoint = EntryPoint(
        optional_text(row.get("entrypoint"), f"{name} entrypoint")
        or declared_surface
        or "unknown"
    )
    if declared_surface is None:
        surface: Surface = rules.classify(entrypoint)
    elif declared_surface in rules.surfaces:
        surface = ClassifiedSurface(name=SurfaceName(declared_surface))
    else:
        declared = ", ".join(sorted(rules.surfaces))
        raise LedgerError(
            f"{name} surface must be one of {declared}: {declared_surface!r}"
        )

    return UsageRecord(
        message_id=MessageId(require_text(row.get("message_id"), f"{name} message_id")),
        occurred_at=require_instant(row.get("occurred_at"), f"{name} occurred_at"),
        model=ModelId(require_text(row.get("model"), f"{name} model")),
        tokens=TokenUsage(
            input_tokens=optional_count(row.get("input_tokens"), f"{name} input"),
            output_tokens=optional_count(row.get("output_tokens"), f"{name} output"),
            cache_write_5m_tokens=optional_count(
                row.get("cache_write_5m_tokens"), f"{name} 5m cache write"
            ),
            cache_write_1h_tokens=optional_count(
                row.get("cache_write_1h_tokens"), f"{name} 1h cache write"
            ),
            cache_read_tokens=optional_count(
                row.get("cache_read_tokens"), f"{name} cache read"
            ),
            thinking_tokens=optional_count(
                row.get("thinking_tokens"), f"{name} thinking"
            ),
        ),
        speed=optional_text(row.get("speed"), f"{name} speed") or DEFAULT_SPEED,
        service_tier=optional_text(row.get("service_tier"), f"{name} service_tier")
        or DEFAULT_SERVICE_TIER,
        entrypoint=entrypoint,
        surface=surface,
        thread_role=parse_thread_role(row.get("thread_role"), f"{name} thread_role"),
        source=RecordSource.IMPORT,
        effort=optional_text(row.get("effort"), f"{name} effort"),
        project=optional_text(row.get("project"), f"{name} project"),
        branch=optional_text(row.get("branch"), f"{name} branch"),
        session_id=None
        if (session := optional_text(row.get("session_id"), f"{name} session_id"))
        is None
        else SessionId(session),
    )


def iter_import_rows(path: Path) -> Iterator[tuple[Mapping[str, object], str]]:
    """Yield raw event rows from a ``.json``, ``.jsonl``, or ``.csv`` export."""

    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8", newline="") as handle:
            for number, row in enumerate(csv.DictReader(handle), start=2):
                yield (
                    {
                        key: value
                        for key, value in row.items()
                        if key is not None and value not in (None, "")
                    },
                    f"{path}:{number}",
                )
        return
    if suffix == ".jsonl":
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if line.strip():
                    name = f"{path}:{number}"
                    yield require_object(json.loads(line), name), name
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise LedgerError(f"{path}: a .json import must hold an array of events")
    for index, entry in enumerate(data):
        name = f"{path}[{index}]"
        yield require_object(entry, name), name


def read_imports(paths: Sequence[Path], rules: SurfaceRules) -> Ingest:
    """Decode owner-supplied usage events, such as chat spend."""

    records: dict[MessageId, UsageRecord] = {}
    conflicts: list[str] = []
    files = 0
    rows = 0

    for path in paths:
        resolved = path.expanduser()
        if not resolved.exists():
            raise LedgerError(f"{path}: import file does not exist")
        files += 1
        try:
            for row, name in iter_import_rows(resolved):
                rows += 1
                record = decode_import_row(row, rules, name)
                previous = records.get(record.message_id)
                if previous is not None and previous.tokens != record.tokens:
                    conflicts.append(
                        f"{name}: {record.message_id} repeats with new usage"
                    )
                records[record.message_id] = record
        except json.JSONDecodeError as error:
            raise LedgerError(f"{path}: import is not valid JSON: {error}") from error

    return Ingest(
        records=tuple(records.values()),
        diagnostics=IngestDiagnostics(
            files_read=files, lines_read=rows, conflicting_repeats=tuple(conflicts)
        ),
    )


def merge(ingests: Sequence[Ingest]) -> Ingest:
    """Combine ingests, keeping one record per message id."""

    records: dict[MessageId, UsageRecord] = {}
    diagnostics = IngestDiagnostics()
    collisions: list[str] = []
    for ingest in ingests:
        diagnostics = diagnostics + ingest.diagnostics
        for record in ingest.records:
            previous = records.get(record.message_id)
            if previous is not None and previous.source != record.source:
                collisions.append(
                    f"{record.message_id} arrived from both "
                    f"{previous.source.value} and {record.source.value}"
                )
                continue
            records[record.message_id] = record
    return Ingest(
        records=tuple(sorted(records.values(), key=lambda item: item.occurred_at)),
        diagnostics=diagnostics
        + IngestDiagnostics(conflicting_repeats=tuple(collisions)),
    )
