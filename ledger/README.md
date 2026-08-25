# Token ledger

Accounts for model spend one request at a time, then rolls it up by day, week,
or month and separates it by model, surface, and function.

Run these commands from the repository root:

- `uv run --script ledger/scripts/report_usage.py` reports yesterday-to-today
  spend from the local Claude Code and Cowork transcripts, split by surface and
  model.
- `uv run --script ledger/scripts/test_usage_ledger.py` runs the domain, rate
  card, decoder, and command tests.

## What counts as one request

Claude Code writes one `assistant` line per content block and repeats the same
`message.usage` payload on every one of them. A turn that thinks, answers, and
calls two tools lands in the transcript four times carrying one bill. The ledger
folds by `message.id`, so a request is counted once no matter how many blocks it
produced. The command reports how many repeated lines it collapsed; that number
is the size of the overcount a naive sum would have reported.

`thinking_tokens` is a reported subset of `output_tokens`. It appears in the
tables so output spend can be attributed, and it is never billed a second time.

## Reporting

```sh
uv run --script ledger/scripts/report_usage.py --period month --by surface,model
uv run --script ledger/scripts/report_usage.py --period week --by role,project
uv run --script ledger/scripts/report_usage.py --period day --since 2026-08-01 --top 5
```

`--period` picks `day`, `week`, or `month`. Buckets are cut in the rate card's
reporting time zone, so a late-evening request stays on the day it felt like
locally rather than jumping to the next UTC date. `--timezone` overrides it for
one run.

`--by` takes any comma-separated combination of `model`, `surface`,
`entrypoint`, `role`, `project`, `effort`, `speed`, `tier`, and `source`.
`surface` separates chat, code, and cowork; `role` separates the primary thread
from subagent work; `entrypoint` shows the raw launcher value behind a surface.

`--currency` selects which of the rate card's currencies to render, defaulting
to all of them. Every converted column prints its rate and the date that rate
was recorded, so a number is never shown without its basis.

`--since` and `--until` keep any bucket overlapping the range. `--top N` keeps
the N costliest rows in each period.

## Sources

Transcripts are read from `~/.claude/projects` by default; `--transcripts PATH`
points at another directory or a single file and may be repeated.

The chat surface writes no local transcript. Supply it, or any other spend the
transcripts cannot see, through `--import PATH` with a `.json` array, a `.jsonl`
stream, or a `.csv` file. Every row needs `message_id`, `occurred_at` (with a
UTC offset), and `model`; the rest default to zero, `standard`, and `primary`:

| Field                                                     | Meaning                             |
| --------------------------------------------------------- | ----------------------------------- |
| `message_id`                                              | Identity; repeats are folded        |
| `occurred_at`                                             | ISO 8601 instant with an offset     |
| `model`                                                   | A model id or alias the card knows  |
| `surface`                                                 | One of the card's declared surfaces |
| `input_tokens`, `output_tokens`                           | Billable counts                     |
| `cache_write_5m_tokens`, `cache_write_1h_tokens`          | Cache writes by TTL                 |
| `cache_read_tokens`, `thinking_tokens`                    | Cache reads and reported thinking   |
| `speed`, `service_tier`, `thread_role`                    | Pricing and function dimensions     |
| `entrypoint`, `project`, `branch`, `effort`, `session_id` | Optional grouping labels            |

A `message_id` arriving from both a transcript and an import is kept once and
reported as a collision rather than counted twice.

## The rate card

[`rate-card.json`](rate-card.json) is the repository's owned copy of prices,
conversions, and vocabulary. Nothing is inferred at runtime.

- `models` lists per-million-token prices in dated periods, so a historical
  request is priced with the rate that held on its day. Aliases let a dated
  model id resolve to the same rates.
- `cache_policy` expresses cache prices as multiples of each model's input
  price.
- `service_tier_multipliers` scales a whole request; a tier the card does not
  list leaves the request unpriced rather than free.
- `exchange_rates` are owner-maintained. Update `rate`, `as_of`, and `source`
  when you re-quote; the report prints all three.
- `surfaces` maps launcher entry points onto surfaces. `exact` wins over the
  longest matching `prefix`.

`CLAUDE_CODE_ENTRYPOINT` is an open vocabulary set by whatever launches the CLI,
so the card cannot enumerate it. An entry point no rule claims is reported as
`?value` and listed at the end of the run with the count behind it. Extend
`surfaces` when one appears; never let it be silently absorbed into a surface it
does not belong to.

A model the card cannot price is counted, kept in an `unpriced` column, and
explained in the diagnostics. Spend the ledger cannot price is never reported as
zero spend.
