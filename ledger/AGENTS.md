# Token Ledger Tooling

These scripts decode usage logs, price them against a repository-owned rate
card, and report spend by period, model, and function. Keep them small, typed,
and independently runnable with `uv`. The Python contract in
[`sources/scripts/AGENTS.md`](../sources/scripts/AGENTS.md) governs here too;
what follows is what this directory adds.

## Count each request exactly once

- Identity is `message.id`. Transcript lines repeat one request's usage per
  content block, and two sources can describe the same request. Folding is the
  correctness boundary, not an optimization.
- A repeat that changes the usage or the model is a conflict. Report it in the
  diagnostics; do not average, overwrite silently, or drop it.
- Keep the collapsed-line count in the output. It is the evidence that the total
  is not the naive sum.

## Never price by inference

- Prices, cache multipliers, tier multipliers, exchange rates, and the surface
  vocabulary live in `rate-card.json`. Business logic reads the card; it does
  not carry a fallback rate.
- A model, day, speed, or tier the card cannot price yields `UnpricedUsage` with
  a reason. Zero cost means the card priced it at zero, never that pricing
  failed.
- Model prices change. Add a dated rate period rather than editing a live one,
  so historical requests keep the rate that held on their day.
- Entry points are an open vocabulary. An unmatched value stays verbatim in
  `UnclassifiedSurface` and is surfaced to the operator.

## Keep money and time explicit

- Amounts carry their currency in `Money` to the rendering boundary. Convert
  only through an `ExchangeRate`, and print the rate and its `as_of` date
  alongside any converted figure.
- Use `Decimal` for money. Quantize when rendering, never while accumulating.
- Timestamps decode to aware UTC. Bucketing converts to the reporting zone, so a
  daily total means a local day.
- `thinking_tokens` is a subset of `output_tokens`. Report it; never add it to a
  bill.

## Tests and proof

Cover successful construction, missing and unknown fields, tagged-variant
boundaries, per-block repeats folding to one request, dated rate selection,
zone-sensitive bucketing, and failures that previously escaped the model.

Run the focused proof loop from the repository root:

```sh
uvx ty check ledger/scripts
uvx ruff check ledger/scripts
uvx ruff format --check ledger/scripts
uv run --script ledger/scripts/test_usage_ledger.py
uv run --script ledger/scripts/report_usage.py --period week
```

Use `uvx ruff format ledger/scripts` to apply formatting.
