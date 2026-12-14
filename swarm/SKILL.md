---
name: swarm
description: "Fan out N parallel workers, drain them, and return one report. Use for /swarm, 'swarm this', or parallel coverage, races, gauntlets, and exploration."
disable-model-invocation: true
---

# Swarm

Adapted from pstack (cursor/plugins) for T3 Code driving the Claude, Codex and OpenCode CLIs directly. No Cursor tools, rules files or cloud agents exist here.

## Start

Keep a todo list with one entry per phase before launching anything (TodoWrite in Claude Code; a plan or list in your reply elsewhere).

1. Frame
2. Fan out
3. Aggregate
4. Report

## Phase A: Frame

1. State the done predicate and the artifact or report the swarm must return.
2. Choose the shape. Partition into slices, race N workers on identical briefs, or mix both. For a race or mixed shape, declare `first pass`, `rank all`, or `best-of` before spawning.
3. Pick the worker model.
   - The user named a model or provider: use it. If it is unavailable, say so; never switch silently.
   - Otherwise, workers run on the parent model (omit `model`). Web or forum research workers: Claude `opus` with `effort: medium`.
   - DeepSeek workers: T3 `delegate_task` with model `opencode-go/deepseek-v4.1-flash` (provider instance `opencode`), never `opencode/deepseek-*`.
   - For a model race, name each arm's model up front.
4. Give each worker its own writable output when it writes: its own worktree, or its own directory under the session scratchpad. Never two workers on one checkout. When workers verify or measure commits, each brief names the exact SHAs. A measurement brief also names the method (sample count, what one sample is, order). The worker records both in its result.

## Phase B: Fan out

Spawn all N workers in one message.

| Worker | How to spawn |
| --- | --- |
| Same provider as you, no special settings | Native subagent. Claude Code: `Agent` with `subagent_type: "general-purpose"`, `isolation: "worktree"` when it edits files; read-only workers use `Explore` and the brief says "do not edit files". Codex: `spawn_agent`, then wait. |
| Another provider or model, user-asked settings, more workers than native slots, or a separate checkout | T3 `delegate_task`. Call `orchestrator_capabilities` once per thread before the first one. Use `isolation: "worktree"` for workers that edit. |

Do not poll workers (no `task_status` loops, `sleep`, Monitor or ScheduleWakeup). Wait for their completion notifications or follow each delegate's `next`.

When a worker must start from a non-default branch, name the branch or commit in its brief and tell it to check it out first.

Every brief stands alone: goal, scope, the exact slice or race arm, how to verify, and what to report. Reports use `PASS`, `ISSUES`, or `BLOCKED` with evidence. A worker that can prove a defect reports `ISSUES` and lists every issue it can prove, not only the first. Workers commit without any `Co-Authored-By` line and never push, deploy or delete data unless the brief says so.

If a worker drops out, proceed with N-1 and note it.

## Phase C: Aggregate

Read the terminal results. Drop a result that does not record the SHAs and method its brief names, and respawn that worker once. After a second miss, record a gap. A gap does not count as a pass. For coverage, every required slice needs a result. For a race, apply the selection rule declared up front. Do not paste raw worker dumps. Cancel (`task_cancel`) any delegate you no longer need.

## Phase D: Report

Return one consolidated report in the user's language (pt-BR for Vitor): answer first, a result table, issue one-liners, gaps or dropouts, and the race rule when used.
