---
name: why
description: "Use for 'why does X work this way', 'why we picked Y', design rationale, regressions, postmortems, or data-backed thresholds. Returns a cited read on decisions and tradeoffs. Use how for runtime behavior."
disable-model-invocation: true
---

# Why

Adapted from pstack (cursor/plugins). Reply in the user's language (pt-BR for Vitor). Use `git log -S`/`-G`, `git blame`, and `gh pr view --comments` (or the T3 pull-request tools) for the record; Dot Tasks/ClickUp tickets and ai-memory decisions count as sources too.

Answer from the record, not the code: read the commits and PR discussions that introduced the target and each later change, and other sources if the trail is thin. Cite what the authors wrote, mark your own inferences as inferences, and say what the record does not answer.
