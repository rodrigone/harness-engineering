@AGENTS.md

# Claude Code

- Use the imported guide together with the Python contract it cites; do not
  infer a second style from the corpus prose.
- Verify a counting change against a real transcript before trusting a test.
  Fold-by-message-id regressions look correct in aggregate.
- Treat `rate-card.json` as owned data. Change prices by adding a dated period,
  and re-run the proof loop after every card edit.
