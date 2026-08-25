"""Typed token-usage domain model, rate-card boundary, and pricing."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import NewType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA_VERSION = 1
TOKENS_PER_MILLION = Decimal(1_000_000)

ModelId = NewType("ModelId", str)
EntryPoint = NewType("EntryPoint", str)
MessageId = NewType("MessageId", str)
SessionId = NewType("SessionId", str)
SurfaceName = NewType("SurfaceName", str)
CurrencyCode = NewType("CurrencyCode", str)


class LedgerError(ValueError):
    """Input failed the token-ledger domain contract."""


def require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise LedgerError(f"{name} must be nonempty without surrounding whitespace")
    return value


def require_currency(value: object, name: str) -> CurrencyCode:
    text = require_text(value, name)
    if len(text) != 3 or not text.isalpha() or text != text.upper():
        raise LedgerError(f"{name} must be a three-letter uppercase code: {text!r}")
    return CurrencyCode(text)


def require_decimal(value: object, name: str) -> Decimal:
    """Accept a decimal string, an integer, or an already-built Decimal."""

    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise LedgerError(f"{name} must be a decimal string, integer, or Decimal")
    try:
        parsed = Decimal(value)
    except InvalidOperation as error:
        raise LedgerError(f"{name} must be a decimal number: {value!r}") from error
    if not parsed.is_finite():
        raise LedgerError(f"{name} must be finite: {value!r}")
    return parsed


def require_rate(value: object, name: str) -> Decimal:
    parsed = require_decimal(value, name)
    if parsed < 0:
        raise LedgerError(f"{name} must not be negative: {value!r}")
    return parsed


def require_count(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LedgerError(f"{name} must be an integer")
    if value < 0:
        raise LedgerError(f"{name} must not be negative: {value}")
    return value


def require_date(value: object, name: str) -> date:
    text = require_text(value, name)
    try:
        return date.fromisoformat(text)
    except ValueError as error:
        raise LedgerError(f"{name} must be an ISO 8601 date: {text!r}") from error


def require_instant(value: object, name: str) -> datetime:
    text = require_text(value, name)
    normalized = text.removesuffix("Z") + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise LedgerError(f"{name} must be an ISO 8601 timestamp: {text!r}") from error
    if parsed.tzinfo is None:
        raise LedgerError(f"{name} must carry a UTC offset: {text!r}")
    return parsed.astimezone(UTC)


def require_zone(value: object, name: str) -> ZoneInfo:
    text = require_text(value, name)
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise LedgerError(f"{name} must be an IANA time zone: {text!r}") from error


def require_object(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise LedgerError(f"{name} must be a JSON object")
    return value


def require_array(value: object, name: str) -> Sequence[object]:
    if not isinstance(value, list):
        raise LedgerError(f"{name} must be a JSON array")
    return value


def reject_unknown(
    data: Mapping[str, object], known: frozenset[str], name: str
) -> None:
    unknown = sorted(set(data) - known)
    if unknown:
        raise LedgerError(f"{name} has unknown fields: {', '.join(unknown)}")


class ThreadRole(StrEnum):
    """Which thread of one session spent the tokens."""

    PRIMARY = "primary"
    SUBAGENT = "subagent"


class RecordSource(StrEnum):
    """Where the ledger learned about a request."""

    TRANSCRIPT = "transcript"
    IMPORT = "import"


class Period(StrEnum):
    """Reporting bucket width."""

    DAY = "day"
    WEEK = "week"
    MONTH = "month"


class Dimension(StrEnum):
    """A way to separate spend inside one period."""

    MODEL = "model"
    SURFACE = "surface"
    ENTRYPOINT = "entrypoint"
    ROLE = "role"
    PROJECT = "project"
    EFFORT = "effort"
    SPEED = "speed"
    TIER = "tier"
    SOURCE = "source"


@dataclass(frozen=True, slots=True, kw_only=True)
class Money:
    """An amount carrying its currency to the rendering boundary."""

    amount: Decimal
    currency: CurrencyCode

    def __post_init__(self) -> None:
        require_currency(self.currency, "currency")
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise LedgerError("money amount must be a finite Decimal")

    @classmethod
    def zero(cls, currency: CurrencyCode) -> Money:
        return cls(amount=Decimal(0), currency=currency)

    def __add__(self, other: Money) -> Money:
        if self.currency != other.currency:
            raise LedgerError(
                f"cannot add {self.currency} to {other.currency} without a rate"
            )
        return Money(amount=self.amount + other.amount, currency=self.currency)


@dataclass(frozen=True, slots=True, kw_only=True)
class TokenUsage:
    """Billable token counts for one request.

    ``thinking_tokens`` is a reported subset of ``output_tokens``. It is never
    billed a second time; the ledger keeps it to show where output spend goes.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0
    thinking_tokens: int = 0

    def __post_init__(self) -> None:
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_write_5m_tokens",
            "cache_write_1h_tokens",
            "cache_read_tokens",
            "thinking_tokens",
        ):
            require_count(getattr(self, name), name)
        if self.thinking_tokens > self.output_tokens:
            raise LedgerError("thinking tokens must be a subset of output tokens")

    @classmethod
    def zero(cls) -> TokenUsage:
        return cls()

    @property
    def cache_write_tokens(self) -> int:
        return self.cache_write_5m_tokens + self.cache_write_1h_tokens

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_write_tokens
            + self.cache_read_tokens
        )

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_write_5m_tokens=self.cache_write_5m_tokens
            + other.cache_write_5m_tokens,
            cache_write_1h_tokens=self.cache_write_1h_tokens
            + other.cache_write_1h_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            thinking_tokens=self.thinking_tokens + other.thinking_tokens,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ClassifiedSurface:
    """The rate card recognized the entry point."""

    name: SurfaceName


@dataclass(frozen=True, slots=True, kw_only=True)
class UnclassifiedSurface:
    """No rule claimed the entry point; the raw value is preserved."""

    entrypoint: EntryPoint


Surface = ClassifiedSurface | UnclassifiedSurface


def surface_label(surface: Surface) -> str:
    match surface:
        case ClassifiedSurface(name=name):
            return name
        case UnclassifiedSurface(entrypoint=entrypoint):
            return f"?{entrypoint}"


@dataclass(frozen=True, slots=True, kw_only=True)
class UsageRecord:
    """One priced-or-unpriced model request, counted exactly once."""

    message_id: MessageId
    occurred_at: datetime
    model: ModelId
    tokens: TokenUsage
    speed: str
    service_tier: str
    entrypoint: EntryPoint
    surface: Surface
    thread_role: ThreadRole
    source: RecordSource
    effort: str | None = None
    project: str | None = None
    branch: str | None = None
    session_id: SessionId | None = None

    def __post_init__(self) -> None:
        require_text(self.message_id, "message id")
        require_text(self.model, "model")
        require_text(self.speed, "speed")
        require_text(self.service_tier, "service tier")
        require_text(self.entrypoint, "entrypoint")
        if self.occurred_at.tzinfo is None:
            raise LedgerError("usage record timestamp must be timezone aware")
        for name in ("effort", "project", "branch", "session_id"):
            value = getattr(self, name)
            if value is not None:
                require_text(value, name)

    def dimension(self, dimension: Dimension) -> str:
        match dimension:
            case Dimension.MODEL:
                return self.model
            case Dimension.SURFACE:
                return surface_label(self.surface)
            case Dimension.ENTRYPOINT:
                return self.entrypoint
            case Dimension.ROLE:
                return self.thread_role.value
            case Dimension.PROJECT:
                return self.project or "(none)"
            case Dimension.EFFORT:
                return self.effort or "(none)"
            case Dimension.SPEED:
                return self.speed
            case Dimension.TIER:
                return self.service_tier
            case Dimension.SOURCE:
                return self.source.value


@dataclass(frozen=True, slots=True, kw_only=True)
class SpeedRate:
    """Base per-million-token prices for one delivery speed."""

    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal

    def __post_init__(self) -> None:
        require_rate(self.input_usd_per_mtok, "input price")
        require_rate(self.output_usd_per_mtok, "output price")


@dataclass(frozen=True, slots=True, kw_only=True)
class RatePeriod:
    """Prices that held over a closed-open span of calendar days."""

    effective_from: date | None
    effective_until: date | None
    speeds: Mapping[str, SpeedRate]

    def __post_init__(self) -> None:
        if "standard" not in self.speeds:
            raise LedgerError("a rate period must price the standard speed")
        if (
            self.effective_from is not None
            and self.effective_until is not None
            and self.effective_until < self.effective_from
        ):
            raise LedgerError("rate period ends before it begins")

    def covers(self, day: date) -> bool:
        if self.effective_from is not None and day < self.effective_from:
            return False
        return self.effective_until is None or day <= self.effective_until


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelRates:
    """Every price period published for one model."""

    model: ModelId
    aliases: tuple[ModelId, ...]
    periods: tuple[RatePeriod, ...]
    note: str | None = None

    def __post_init__(self) -> None:
        require_text(self.model, "model id")
        if self.note is not None:
            require_text(self.note, "model note")
        if not self.periods:
            raise LedgerError(f"model {self.model} declares no rate period")
        for earlier, later in zip(self.periods, self.periods[1:], strict=False):
            if earlier.effective_until is None or later.effective_from is None:
                raise LedgerError(
                    f"model {self.model} has an unbounded rate period before another"
                )
            if later.effective_from <= earlier.effective_until:
                raise LedgerError(f"model {self.model} has overlapping rate periods")

    def period_for(self, day: date) -> RatePeriod | None:
        for period in self.periods:
            if period.covers(day):
                return period
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class CachePolicy:
    """Cache prices expressed as multiples of the model's input price."""

    write_5m_multiplier: Decimal
    write_1h_multiplier: Decimal
    read_multiplier: Decimal

    def __post_init__(self) -> None:
        require_rate(self.write_5m_multiplier, "5m cache write multiplier")
        require_rate(self.write_1h_multiplier, "1h cache write multiplier")
        require_rate(self.read_multiplier, "cache read multiplier")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExchangeRate:
    """An owner-maintained conversion, reported with its basis."""

    base: CurrencyCode
    quote: CurrencyCode
    rate: Decimal
    as_of: date
    source: str

    def __post_init__(self) -> None:
        require_currency(self.base, "exchange base")
        require_currency(self.quote, "exchange quote")
        require_text(self.source, "exchange source")
        if self.base == self.quote:
            raise LedgerError("an exchange rate must relate two different currencies")
        if require_rate(self.rate, "exchange rate") == 0:
            raise LedgerError("an exchange rate must be positive")

    def convert(self, money: Money) -> Money:
        if money.currency != self.base:
            raise LedgerError(
                f"cannot convert {money.currency} with a {self.base} rate"
            )
        return Money(amount=money.amount * self.rate, currency=self.quote)


@dataclass(frozen=True, slots=True, kw_only=True)
class SurfaceRules:
    """Maps an open entry-point vocabulary onto declared surfaces."""

    surfaces: frozenset[SurfaceName]
    exact: Mapping[EntryPoint, SurfaceName]
    prefixes: tuple[tuple[str, SurfaceName], ...]

    def __post_init__(self) -> None:
        if not self.surfaces:
            raise LedgerError("the rate card must declare at least one surface")
        declared = {name for name in self.exact.values()}
        declared.update(name for _, name in self.prefixes)
        undeclared = sorted(declared - self.surfaces)
        if undeclared:
            raise LedgerError(
                f"rules name undeclared surfaces: {', '.join(undeclared)}"
            )

    def classify(self, entrypoint: EntryPoint) -> Surface:
        exact = self.exact.get(entrypoint)
        if exact is not None:
            return ClassifiedSurface(name=exact)
        for prefix, name in self.prefixes:
            if entrypoint.startswith(prefix):
                return ClassifiedSurface(name=name)
        return UnclassifiedSurface(entrypoint=entrypoint)


@dataclass(frozen=True, slots=True, kw_only=True)
class RateCard:
    """Repository-owned prices, conversions, and surface vocabulary."""

    reporting_zone: ZoneInfo
    base_currency: CurrencyCode
    cache: CachePolicy
    tier_multipliers: Mapping[str, Decimal]
    surface_rules: SurfaceRules
    models: Mapping[ModelId, ModelRates]
    exchange_rates: Mapping[CurrencyCode, ExchangeRate]

    def __post_init__(self) -> None:
        if "standard" not in self.tier_multipliers:
            raise LedgerError("the rate card must price the standard service tier")
        if not self.models:
            raise LedgerError("the rate card must price at least one model")
        for quote, rate in self.exchange_rates.items():
            if rate.base != self.base_currency or rate.quote != quote:
                raise LedgerError(f"exchange rate for {quote} is misfiled")

    def currencies(self) -> tuple[CurrencyCode, ...]:
        return (self.base_currency, *sorted(self.exchange_rates))

    def rate_for(self, currency: CurrencyCode) -> ExchangeRate | None:
        if currency == self.base_currency:
            return None
        rate = self.exchange_rates.get(currency)
        if rate is None:
            raise LedgerError(f"the rate card carries no {currency} conversion")
        return rate


@dataclass(frozen=True, slots=True, kw_only=True)
class CostBreakdown:
    """Where one request's money went."""

    input_cost: Money
    cache_write_cost: Money
    cache_read_cost: Money
    output_cost: Money

    @property
    def total(self) -> Money:
        return (
            self.input_cost + self.cache_write_cost + self.cache_read_cost
        ) + self.output_cost

    def __add__(self, other: CostBreakdown) -> CostBreakdown:
        return CostBreakdown(
            input_cost=self.input_cost + other.input_cost,
            cache_write_cost=self.cache_write_cost + other.cache_write_cost,
            cache_read_cost=self.cache_read_cost + other.cache_read_cost,
            output_cost=self.output_cost + other.output_cost,
        )

    @classmethod
    def zero(cls, currency: CurrencyCode) -> CostBreakdown:
        empty = Money.zero(currency)
        return cls(
            input_cost=empty,
            cache_write_cost=empty,
            cache_read_cost=empty,
            output_cost=empty,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class PricedUsage:
    """A request the rate card could price."""

    record: UsageRecord
    breakdown: CostBreakdown


@dataclass(frozen=True, slots=True, kw_only=True)
class UnpricedUsage:
    """A request the rate card could not price, kept with its reason."""

    record: UsageRecord
    reason: str


Pricing = PricedUsage | UnpricedUsage


def price_record(record: UsageRecord, card: RateCard) -> Pricing:
    """Price one request, or report exactly why the rate card could not."""

    rates = card.models.get(record.model)
    if rates is None:
        return UnpricedUsage(record=record, reason=f"no rate for model {record.model}")
    day = record.occurred_at.astimezone(UTC).date()
    period = rates.period_for(day)
    if period is None:
        return UnpricedUsage(
            record=record, reason=f"no rate for {record.model} on {day.isoformat()}"
        )
    speed_rate = period.speeds.get(record.speed)
    if speed_rate is None:
        return UnpricedUsage(
            record=record, reason=f"no {record.speed} rate for {record.model}"
        )
    tier_multiplier = card.tier_multipliers.get(record.service_tier)
    if tier_multiplier is None:
        return UnpricedUsage(
            record=record, reason=f"no multiplier for tier {record.service_tier}"
        )

    tokens = record.tokens
    currency = card.base_currency
    input_rate = speed_rate.input_usd_per_mtok

    def money(tokens_priced: Decimal, rate: Decimal) -> Money:
        amount = tokens_priced * rate * tier_multiplier / TOKENS_PER_MILLION
        return Money(amount=amount, currency=currency)

    cache_write_tokens = (
        Decimal(tokens.cache_write_5m_tokens) * card.cache.write_5m_multiplier
        + Decimal(tokens.cache_write_1h_tokens) * card.cache.write_1h_multiplier
    )
    breakdown = CostBreakdown(
        input_cost=money(Decimal(tokens.input_tokens), input_rate),
        cache_write_cost=money(cache_write_tokens, input_rate),
        cache_read_cost=money(
            Decimal(tokens.cache_read_tokens) * card.cache.read_multiplier, input_rate
        ),
        output_cost=money(
            Decimal(tokens.output_tokens), speed_rate.output_usd_per_mtok
        ),
    )
    return PricedUsage(record=record, breakdown=breakdown)


def parse_speed_rate(data: object, name: str) -> SpeedRate:
    body = require_object(data, name)
    reject_unknown(body, frozenset({"input_usd_per_mtok", "output_usd_per_mtok"}), name)
    return SpeedRate(
        input_usd_per_mtok=require_rate(
            body.get("input_usd_per_mtok"), f"{name} input"
        ),
        output_usd_per_mtok=require_rate(
            body.get("output_usd_per_mtok"), f"{name} output"
        ),
    )


def parse_rate_period(data: object, name: str) -> RatePeriod:
    body = require_object(data, name)
    reject_unknown(
        body, frozenset({"effective_from", "effective_until", "speeds"}), name
    )
    raw_from = body.get("effective_from")
    raw_until = body.get("effective_until")
    speeds = require_object(body.get("speeds"), f"{name} speeds")
    return RatePeriod(
        effective_from=None
        if raw_from is None
        else require_date(raw_from, f"{name} start"),
        effective_until=None
        if raw_until is None
        else require_date(raw_until, f"{name} end"),
        speeds=MappingProxyType(
            {
                require_text(speed, f"{name} speed name"): parse_speed_rate(
                    rate, f"{name} {speed}"
                )
                for speed, rate in speeds.items()
            }
        ),
    )


def parse_model_rates(data: object, index: int) -> ModelRates:
    name = f"model[{index}]"
    body = require_object(data, name)
    reject_unknown(body, frozenset({"id", "aliases", "rates", "note"}), name)
    model = ModelId(require_text(body.get("id"), f"{name} id"))
    aliases = tuple(
        ModelId(require_text(alias, f"{name} alias"))
        for alias in require_array(body.get("aliases", []), f"{name} aliases")
    )
    periods = tuple(
        parse_rate_period(period, f"{model} rate[{position}]")
        for position, period in enumerate(
            require_array(body.get("rates"), f"{name} rates")
        )
    )
    note = body.get("note")
    return ModelRates(
        model=model,
        aliases=aliases,
        periods=periods,
        note=None if note is None else require_text(note, f"{name} note"),
    )


def parse_exchange_rate(data: object, base: CurrencyCode, index: int) -> ExchangeRate:
    name = f"exchange_rate[{index}]"
    body = require_object(data, name)
    reject_unknown(body, frozenset({"quote", "rate", "as_of", "source"}), name)
    return ExchangeRate(
        base=base,
        quote=require_currency(body.get("quote"), f"{name} quote"),
        rate=require_decimal(body.get("rate"), f"{name} rate"),
        as_of=require_date(body.get("as_of"), f"{name} as_of"),
        source=require_text(body.get("source"), f"{name} source"),
    )


def parse_surface_rules(data: object) -> SurfaceRules:
    body = require_object(data, "surfaces")
    reject_unknown(body, frozenset({"declared", "exact", "prefix"}), "surfaces")
    declared = frozenset(
        SurfaceName(require_text(name, "declared surface"))
        for name in require_array(body.get("declared"), "declared surfaces")
    )
    exact = {
        EntryPoint(require_text(entrypoint, "entrypoint")): SurfaceName(
            require_text(surface, "surface")
        )
        for entrypoint, surface in require_object(
            body.get("exact", {}), "surface exact rules"
        ).items()
    }
    prefixes = tuple(
        sorted(
            (
                (
                    require_text(prefix, "entrypoint prefix"),
                    SurfaceName(require_text(surface, "surface")),
                )
                for prefix, surface in require_object(
                    body.get("prefix", {}), "surface prefix rules"
                ).items()
            ),
            key=lambda rule: len(rule[0]),
            reverse=True,
        )
    )
    return SurfaceRules(
        surfaces=declared, exact=MappingProxyType(exact), prefixes=prefixes
    )


def parse_rate_card(data: object) -> RateCard:
    """Build the rate card from already-decoded JSON."""

    body = require_object(data, "rate card")
    reject_unknown(
        body,
        frozenset(
            {
                "schema_version",
                "reporting",
                "cache_policy",
                "service_tier_multipliers",
                "surfaces",
                "models",
                "exchange_rates",
            }
        ),
        "rate card",
    )
    version = body.get("schema_version")
    if version != SCHEMA_VERSION:
        raise LedgerError(
            f"rate card schema_version must be {SCHEMA_VERSION}, found {version!r}"
        )

    reporting = require_object(body.get("reporting"), "reporting")
    reject_unknown(reporting, frozenset({"timezone", "base_currency"}), "reporting")
    base_currency = require_currency(reporting.get("base_currency"), "base currency")

    cache = require_object(body.get("cache_policy"), "cache policy")
    reject_unknown(
        cache,
        frozenset({"write_5m_multiplier", "write_1h_multiplier", "read_multiplier"}),
        "cache policy",
    )

    models: dict[ModelId, ModelRates] = {}
    for index, entry in enumerate(require_array(body.get("models"), "models")):
        rates = parse_model_rates(entry, index)
        for key in (rates.model, *rates.aliases):
            if key in models:
                raise LedgerError(f"model {key} is priced twice")
            models[key] = rates

    exchange: dict[CurrencyCode, ExchangeRate] = {}
    for index, entry in enumerate(
        require_array(body.get("exchange_rates", []), "exchange rates")
    ):
        rate = parse_exchange_rate(entry, base_currency, index)
        if rate.quote in exchange:
            raise LedgerError(f"currency {rate.quote} is converted twice")
        exchange[rate.quote] = rate

    return RateCard(
        reporting_zone=require_zone(reporting.get("timezone"), "reporting timezone"),
        base_currency=base_currency,
        cache=CachePolicy(
            write_5m_multiplier=require_rate(
                cache.get("write_5m_multiplier"), "5m cache write multiplier"
            ),
            write_1h_multiplier=require_rate(
                cache.get("write_1h_multiplier"), "1h cache write multiplier"
            ),
            read_multiplier=require_rate(
                cache.get("read_multiplier"), "cache read multiplier"
            ),
        ),
        tier_multipliers=MappingProxyType(
            {
                require_text(tier, "service tier"): require_rate(
                    multiplier, f"{tier} multiplier"
                )
                for tier, multiplier in require_object(
                    body.get("service_tier_multipliers"), "service tier multipliers"
                ).items()
            }
        ),
        surface_rules=parse_surface_rules(body.get("surfaces")),
        models=MappingProxyType(models),
        exchange_rates=MappingProxyType(exchange),
    )


def load_rate_card(path: Path) -> RateCard:
    """Read and validate the repository-owned rate card."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise LedgerError(f"{path}: rate card is unreadable") from error
    except json.JSONDecodeError as error:
        raise LedgerError(f"{path}: rate card is not valid JSON: {error}") from error
    try:
        return parse_rate_card(data)
    except LedgerError as error:
        raise LedgerError(f"{path}: {error}") from error


def bucket_key(moment: datetime, period: Period, zone: ZoneInfo) -> str:
    """Name the reporting bucket a request falls into, in local time."""

    local = moment.astimezone(zone)
    match period:
        case Period.DAY:
            return local.date().isoformat()
        case Period.WEEK:
            calendar = local.isocalendar()
            return f"{calendar.year:04d}-W{calendar.week:02d}"
        case Period.MONTH:
            return f"{local.year:04d}-{local.month:02d}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Bucket:
    """Spend for one period and one combination of dimension values."""

    period_key: str
    group: tuple[str, ...]
    requests: int
    unpriced_requests: int
    tokens: TokenUsage
    cost: CostBreakdown

    def __post_init__(self) -> None:
        require_count(self.requests, "bucket requests")
        require_count(self.unpriced_requests, "bucket unpriced requests")
        if self.unpriced_requests > self.requests:
            raise LedgerError("unpriced requests cannot exceed counted requests")


@dataclass(frozen=True, slots=True, kw_only=True)
class Report:
    """Aggregated spend plus everything the aggregation could not price."""

    period: Period
    dimensions: tuple[Dimension, ...]
    buckets: tuple[Bucket, ...]
    total: Bucket
    unpriced_reasons: Mapping[str, int]
    unclassified_entrypoints: Mapping[str, int]


def aggregate(
    pricings: Iterable[Pricing],
    *,
    period: Period,
    dimensions: Sequence[Dimension],
    card: RateCard,
) -> Report:
    """Fold priced requests into period buckets, in the base currency."""

    currency = card.base_currency
    order: list[tuple[str, tuple[str, ...]]] = []
    counts: dict[tuple[str, tuple[str, ...]], int] = {}
    unpriced: dict[tuple[str, tuple[str, ...]], int] = {}
    tokens: dict[tuple[str, tuple[str, ...]], TokenUsage] = {}
    costs: dict[tuple[str, tuple[str, ...]], CostBreakdown] = {}
    reasons: dict[str, int] = {}
    unclassified: dict[str, int] = {}

    total_requests = 0
    total_unpriced = 0
    total_tokens = TokenUsage.zero()
    total_cost = CostBreakdown.zero(currency)

    for pricing in pricings:
        record = pricing.record
        key = (
            bucket_key(record.occurred_at, period, card.reporting_zone),
            tuple(record.dimension(dimension) for dimension in dimensions),
        )
        if key not in counts:
            order.append(key)
            counts[key] = 0
            unpriced[key] = 0
            tokens[key] = TokenUsage.zero()
            costs[key] = CostBreakdown.zero(currency)
        counts[key] += 1
        tokens[key] = tokens[key] + record.tokens
        total_requests += 1
        total_tokens = total_tokens + record.tokens

        if isinstance(record.surface, UnclassifiedSurface):
            entrypoint = record.surface.entrypoint
            unclassified[entrypoint] = unclassified.get(entrypoint, 0) + 1

        match pricing:
            case PricedUsage(breakdown=breakdown):
                costs[key] = costs[key] + breakdown
                total_cost = total_cost + breakdown
            case UnpricedUsage(reason=reason):
                unpriced[key] += 1
                total_unpriced += 1
                reasons[reason] = reasons.get(reason, 0) + 1

    buckets = tuple(
        Bucket(
            period_key=key[0],
            group=key[1],
            requests=counts[key],
            unpriced_requests=unpriced[key],
            tokens=tokens[key],
            cost=costs[key],
        )
        for key in sorted(order, key=lambda item: (item[0], item[1]))
    )
    return Report(
        period=period,
        dimensions=tuple(dimensions),
        buckets=buckets,
        total=Bucket(
            period_key="total",
            group=(),
            requests=total_requests,
            unpriced_requests=total_unpriced,
            tokens=total_tokens,
            cost=total_cost,
        ),
        unpriced_reasons=MappingProxyType(dict(sorted(reasons.items()))),
        unclassified_entrypoints=MappingProxyType(dict(sorted(unclassified.items()))),
    )
