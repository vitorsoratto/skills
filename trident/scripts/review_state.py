#!/usr/bin/env python3
"""Pure helpers for the Trident proof gate, freshness, completion, verdict, and rendering."""

from __future__ import annotations

import re
from copy import deepcopy
from difflib import SequenceMatcher
from typing import Any


DISPOSITIONS = {"executed", "satisfied_by_ci", "not_applicable", "not_checked", "blocked"}
BLOCKING_CORRECTNESS = {"P0", "P1", "P2"}
PROOF_LEVELS = ("asserted", "anchored", "traced", "executed", "reproduced")
RUN_PROOF_LEVELS = {"executed", "reproduced"}
REPORTABLE_LEVELS = {"traced", "executed", "reproduced"}
# The only reasons a proof may stop at `traced`. Anything else means "run it".
EXECUTION_BLOCKERS = (
    "untrusted_fork_code",
    "missing_runtime:",
    "missing_dependency:",
    "external_service:",
    "requires_credentials:",
    "requires_hardware:",
    "no_disposable_data:",
)
# Proofs every source change owes; they can be blocked with a reason, never not_applicable.
MANDATORY_PROOFS = {"affected-flow-e2e", "existing-tests-at-head"}


def valid_execution_blocker(reason: Any) -> bool:
    return isinstance(reason, str) and any(
        reason == prefix or (prefix.endswith(":") and reason.startswith(prefix) and len(reason) > len(prefix))
        for prefix in EXECUTION_BLOCKERS
    )


def normalize_behavior_proofs(envelope: dict[str, Any]) -> dict[str, Any]:
    """Refuse dispositions that claim work without evidence.

    `executed` needs evidence (a command and what it showed). `blocked` and
    `not_applicable` need a reason. Mandatory proofs are never not_applicable.
    Anything that fails these rules becomes `not_checked`, which blocks completion.
    """
    state = deepcopy(envelope)
    for proof in state.get("behavior_proofs") or []:
        disposition = proof.get("disposition")
        if disposition == "executed" and not proof.get("evidence"):
            proof["disposition"] = "not_checked"
            proof["reason"] = "marked executed without evidence"
            proof.pop("outcome", None)
        elif disposition in {"blocked", "not_applicable"} and not proof.get("reason"):
            proof["disposition"] = "not_checked"
            proof["reason"] = f"marked {disposition} without a reason"
            proof.pop("outcome", None)
        elif disposition == "not_applicable" and proof.get("proof_id") in MANDATORY_PROOFS:
            proof["disposition"] = "not_checked"
            proof["reason"] = f"{proof.get('proof_id')} is mandatory for source changes; use blocked with a reason"
            proof.pop("outcome", None)
        if proof.get("outcome") and proof.get("disposition") not in {"executed", "satisfied_by_ci"}:
            proof["outcome"] = None
    return state


def _verified_results(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in envelope.get("results", []) if item.get("status") == "verified"]


def proof_gate(result: dict[str, Any]) -> str | None:
    """Return why a verified result may not keep its blocking classification, or None.

    Blocking correctness needs a proof that ran the real code and an independent
    replay that confirmed it. A traced proof is accepted only when execution was
    impossible and the replay re-traced it. Maintainability blockers need a
    documented repository rule.
    """
    axis = result.get("axis")
    if axis == "correctness" and result.get("classification") in BLOCKING_CORRECTNESS:
        proof = result.get("proof") or {}
        level = proof.get("level")
        replay = (proof.get("replay") or {}).get("state")
        if level in RUN_PROOF_LEVELS:
            return None if replay == "confirmed" else "run proof was not confirmed by an independent replay"
        if level == "traced":
            if not valid_execution_blocker(proof.get("execution_blocked")):
                return "traced proof without an allowed execution blocker (" + ", ".join(EXECUTION_BLOCKERS) + ")"
            if replay != "confirmed":
                return "traced proof was not re-traced and confirmed by replay"
            return None
        return f"proof level {level or 'missing'} is below executed"
    if axis == "maintainability" and result.get("classification") == "blocker" and not result.get("rule_anchor"):
        return "maintainability blocker cites no documented repository rule"
    return None


def apply_proof_gate(envelope: dict[str, Any]) -> dict[str, Any]:
    """Drop what was never run, downgrade what was run but not confirmed.

    - A correctness result whose replay mismatched or rejected it is `rejected`
      at any classification: the experiment contradicted the claim.
    - A non-blocking correctness result (P3) below `traced` is `rejected`: it
      is unexecuted noise, not a risk worth a human's time.
    - A blocking result (P0-P2) that was not run, not traced with an allowed
      blocker, or not confirmed by replay becomes `insufficient_evidence` and
      is rendered as an Unproven risk: it never blocks and never lets the
      review approve.
    - A maintainability result needs a `rule_anchor` or source evidence of a
      concrete cost; a blocker without a rule becomes `major`.
    """
    state = deepcopy(envelope)
    for item in state.get("results", []):
        if item.get("status") != "verified":
            continue
        axis = item.get("axis")
        proof = item.get("proof") or {}
        replay_state = (proof.get("replay") or {}).get("state")
        if axis == "correctness":
            if replay_state in {"mismatch", "rejected", "overfit"}:
                item.update({"status": "rejected", "id": None, "proof_gate": f"replay {replay_state}; dropped"})
                continue
            if proof.get("level") not in REPORTABLE_LEVELS and item.get("classification") not in BLOCKING_CORRECTNESS:
                item.update({"status": "rejected", "id": None, "proof_gate": f"proof level {proof.get('level') or 'missing'} was never run or traced; dropped"})
                continue
        if axis == "maintainability" and not item.get("rule_anchor") and not item.get("evidence"):
            item.update({"status": "rejected", "id": None, "proof_gate": "maintainability result cites neither a repository rule nor source evidence of a concrete cost; dropped"})
            continue
        reason = proof_gate(item)
        if not reason:
            continue
        item["proof_gate"] = reason
        if axis == "maintainability":
            item["classification"] = "major"
        else:
            item["status"] = "insufficient_evidence"
            item["id"] = None
    return state


def failed_proofs_without_result(envelope: dict[str, Any]) -> list[str]:
    """Failed Behavior Proofs the Prover never turned into a correctness result."""
    linked = set()
    for item in envelope.get("results", []):
        if item.get("behavior_proof_id"):
            linked.add(item["behavior_proof_id"])
        for ref in item.get("cross_references") or []:
            if isinstance(ref, str) and ref.startswith("proof:"):
                linked.add(ref.removeprefix("proof:"))
    return [
        str(proof.get("proof_id")) for proof in envelope.get("behavior_proofs") or []
        if proof.get("outcome") == "failed" and proof.get("proof_id") not in linked
    ]


def proof_state(envelope: dict[str, Any]) -> list[str]:
    """Completion blockers from Behavior Proofs: nothing planned may stay not_checked."""
    blockers: list[str] = []
    for proof in envelope.get("behavior_proofs") or []:
        disposition = proof.get("disposition")
        if disposition not in DISPOSITIONS:
            blockers.append(f"behavior proof {proof.get('proof_id', 'unknown')} has no valid disposition")
        elif disposition == "not_checked":
            blockers.append(f"behavior proof {proof.get('proof_id', 'unknown')} is not_checked: {proof.get('reason') or 'no reason'}")
    for proof_id in failed_proofs_without_result(envelope):
        blockers.append(f"behavior proof {proof_id} failed but no correctness result carries behavior_proof_id={proof_id}")
    return blockers


def unproven_risks(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    """Severe claims and approval-critical proofs that could not be settled by execution."""
    risks: list[dict[str, Any]] = []
    for item in envelope.get("results", []):
        if item.get("status") == "insufficient_evidence" and item.get("axis") == "correctness" and item.get("classification") in BLOCKING_CORRECTNESS:
            risks.append({
                "kind": "unproven_claim", "title": item.get("title"), "severity": item.get("classification"),
                "reason": item.get("proof_gate") or (item.get("verification") or {}).get("reason") or "not proven by execution",
                "path": (item.get("location") or {}).get("path"),
            })
    for proof in envelope.get("behavior_proofs") or []:
        if proof.get("approval_critical") and proof.get("disposition") in {"blocked", "not_checked"}:
            risks.append({"kind": "unproven_behavior", "title": proof.get("proof_id"), "severity": None, "reason": proof.get("reason") or proof.get("disposition"), "path": None})
        elif proof.get("replay_state") == "mismatch":
            risks.append({"kind": "replay_mismatch", "title": proof.get("proof_id"), "severity": None, "reason": "Replay's rerun disagreed with the Prover's outcome", "path": None})
    return risks


DUPLICATE_TEXT_RATIO = 0.85


def _norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _line_range(item: dict[str, Any]) -> tuple[int, int] | None:
    location = item.get("location") or {}
    start = location.get("start_line")
    if not isinstance(start, int):
        return None
    end = location.get("end_line")
    return start, end if isinstance(end, int) and end >= start else start


def _same_root_cause(a: dict[str, Any], b: dict[str, Any]) -> str | None:
    sig_a = _norm_text((((a.get("proof") or {}).get("recipe") or {}).get("expect") or {}).get("failure_signature"))
    sig_b = _norm_text((((b.get("proof") or {}).get("recipe") or {}).get("expect") or {}).get("failure_signature"))
    if sig_a and sig_a == sig_b:
        return "same failure_signature"
    for field in ("claim", "title"):
        text_a, text_b = _norm_text(a.get(field)), _norm_text(b.get(field))
        if text_a and text_b and SequenceMatcher(None, text_a, text_b).ratio() >= DUPLICATE_TEXT_RATIO:
            return f"near-identical {field}"
    return None


def possible_duplicates(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    """Verified results that likely share one root cause, for the orchestrator to merge.

    Two results are candidates when they sit in the same file, their line ranges
    overlap, and their failure signatures match or their claims (or titles) are
    near-identical. Grouped transitively. Advisory only: nothing is dropped.
    """
    items = [item for item in _verified_results(envelope) if (item.get("location") or {}).get("path") and _line_range(item)]
    parent = list(range(len(items)))
    reasons: dict[int, set[str]] = {}

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(items):
        for j in range(i + 1, len(items)):
            b = items[j]
            if a["location"]["path"] != b["location"]["path"]:
                continue
            (a0, a1), (b0, b1) = _line_range(a), _line_range(b)  # type: ignore[misc]
            if a0 > b1 or b0 > a1:
                continue
            reason = _same_root_cause(a, b)
            if reason:
                root_i, root_j = find(i), find(j)
                parent[root_j] = root_i
                reasons.setdefault(root_i, set()).add(reason)
                reasons[root_i].update(reasons.pop(root_j, set()) if root_j != root_i else set())
    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)
    duplicates = []
    for root, members in groups.items():
        if len(members) < 2:
            continue
        duplicates.append({
            "ids": [items[i].get("id") for i in members],
            "titles": [items[i].get("title") for i in members],
            "path": items[members[0]]["location"]["path"],
            "reason": ", ".join(sorted(reasons.get(root, set()))) or "overlapping range",
        })
    return duplicates


def finalize_ids(envelope: dict[str, Any]) -> dict[str, Any]:
    """Assign deterministic IDs to final results that lack one."""
    state = deepcopy(envelope)
    counters = {"correctness": 0, "maintainability": 0, "spec_alignment": 0, "removal": 0}
    prefixes = {"correctness": "COR", "maintainability": "MNT", "spec_alignment": "SPEC", "removal": "REM"}
    results = sorted(
        _verified_results(state),
        key=lambda item: (
            item.get("axis", ""), item.get("kind", ""), item.get("location", {}).get("path", ""),
            item.get("location", {}).get("start_line", 0), item.get("title", ""),
        ),
    )
    for item in results:
        axis = item.get("axis")
        if axis not in counters or item.get("id"):
            continue
        counters[axis] += 1
        item["id"] = f"{prefixes[axis]}-{counters[axis]}"
    return state


def check_state(envelope: dict[str, Any]) -> tuple[bool, list[str]]:
    checks = envelope.get("check_dispositions") or []
    blockers: list[str] = []
    for check in checks:
        disposition = check.get("disposition")
        if disposition not in DISPOSITIONS:
            blockers.append(f"check {check.get('check_id', 'unknown')} has no valid disposition")
        elif (check.get("required") or check.get("critical")) and disposition in {"blocked", "not_checked"}:
            blockers.append(f"required check {check.get('check_id', 'unknown')} is {disposition}")
    return not blockers, blockers


def compute_completion(envelope: dict[str, Any], *, cleanup_verified: bool | None = None) -> dict[str, Any]:
    """Derive Review Completion without deriving a verdict from stale state."""
    state = normalize_behavior_proofs(envelope)
    snapshot = state.get("review_snapshot") or state.get("snapshot") or {}
    refresh_count = int(snapshot.get("refresh_count", 0) or 0)
    if refresh_count > 2 or snapshot.get("current") == "review_superseded":
        status = "review_superseded"
    else:
        current = snapshot.get("current") is True
        manifest = state.get("coverage_manifest") or {}
        manifest_complete = manifest.get("status") == "complete" or bool(manifest.get("entries")) and all(
            entry.get("treatment") for entry in manifest.get("entries", [])
        )
        checks_ok, check_blockers = check_state(state)
        proof_blockers = proof_state(state)
        checks_ok = checks_ok and not proof_blockers
        check_blockers = check_blockers + proof_blockers
        gates = state.get("gates_resolved", (state.get("review_plan") or {}).get("gates_resolved", True))
        result_states = {item.get("status") for item in state.get("results", [])}
        results_verified = not result_states or result_states.issubset({"verified", "rejected", "insufficient_evidence"})
        cleanup = cleanup_verified if cleanup_verified is not None else bool(state.get("cleanup_verified", False))
        if not snapshot.get("head_sha") or not snapshot.get("base_sha"):
            status = "blocked"
        elif not current:
            status = "partial"
        elif not manifest_complete or not gates or not checks_ok or not results_verified or not cleanup:
            status = "blocked" if check_blockers or state.get("verification", {}).get("state") == "blocked" else "partial"
        else:
            status = "complete"
    current = snapshot.get("current") is True and status != "review_superseded"
    checks_ok, check_blockers = check_state(state)
    proof_blockers = proof_state(state)
    checks_ok = checks_ok and not proof_blockers
    check_blockers = check_blockers + proof_blockers
    manifest = state.get("coverage_manifest") or {}
    manifest_complete = manifest.get("status") == "complete" or bool(manifest.get("entries")) and all(
        entry.get("treatment") for entry in manifest.get("entries", [])
    )
    cleanup = cleanup_verified if cleanup_verified is not None else bool(state.get("cleanup_verified", False))
    # Run Ledger problems found by `finalize --run-dir`: the pipeline did not
    # verifiably run, so nothing about this review can be complete.
    attestation_blockers = [f"attestation: {problem}" for problem in state.get("attestation_blockers") or []]
    if attestation_blockers and status != "review_superseded":
        status = "blocked"
    check_blockers = check_blockers + attestation_blockers
    completion = {
        "status": status,
        "current_snapshot": current,
        "manifest_complete": manifest_complete,
        "gates_resolved": bool(state.get("gates_resolved", (state.get("review_plan") or {}).get("gates_resolved", True))),
        "checks_resolved": checks_ok,
        "results_verified": not any(item.get("status") == "provisional" for item in state.get("results", [])),
        "cleanup_verified": cleanup,
        "blockers": check_blockers,
    }
    state["review_completion"] = completion
    return state


def _is_blocking(item: dict[str, Any]) -> bool:
    if item.get("axis") == "correctness":
        return item.get("classification") in BLOCKING_CORRECTNESS
    if item.get("axis") == "maintainability":
        return item.get("classification") == "blocker"
    return item.get("axis") == "spec_alignment" and item.get("requirement_importance") == "mandatory" and item.get("classification") in {"missing", "wrong"}


def derive_verdict(envelope: dict[str, Any]) -> dict[str, Any]:
    state = compute_completion(apply_proof_gate(envelope))
    completion = state["review_completion"]
    if completion["status"] != "complete":
        state["review_verdict"] = "no_verdict"
        return state
    results = _verified_results(state)
    failed_behavior = [proof for proof in state.get("behavior_proofs") or [] if proof.get("outcome") == "failed"]
    if any(_is_blocking(item) for item in results):
        state["review_verdict"] = "request_changes"
    elif results or unproven_risks(state) or failed_behavior:
        state["review_verdict"] = "comment"
    else:
        state["review_verdict"] = "approve"
    return state


def refresh_snapshot(envelope: dict[str, Any], new_head: str, changed_paths: list[str]) -> dict[str, Any]:
    """Refresh one snapshot and mark affected results/checks for rerun."""
    state = deepcopy(envelope)
    snapshot = state.setdefault("review_snapshot", {})
    old_head = snapshot.get("head_sha")
    if old_head == new_head:
        snapshot["current"] = True
        return state
    count = int(snapshot.get("refresh_count", 0) or 0) + 1
    snapshot.update({"head_sha": new_head, "current": count <= 2, "refresh_count": count, "refreshed_from": old_head})
    affected = set(changed_paths)
    for result in state.get("results", []):
        path = (result.get("location") or {}).get("path")
        if path in affected:
            result["status"] = "provisional"
            result["id"] = None
    for check in state.get("check_dispositions", []):
        if check.get("affected_paths") and affected.intersection(check["affected_paths"]):
            check["disposition"] = "not_checked"
    for proof in state.get("behavior_proofs", []):
        if not proof.get("affected_paths") or affected.intersection(proof["affected_paths"]):
            proof["disposition"] = "not_checked"
            proof.pop("outcome", None)
    if count > 2:
        state["review_completion"] = {"status": "review_superseded", "blockers": ["pull-request head moved more than twice"]}
        state["review_verdict"] = "no_verdict"
    return state


def _proof_line(proof: dict[str, Any] | None) -> str:
    if not proof:
        return "no proof recorded"
    recipe = proof.get("recipe") or {}
    replay = proof.get("replay") or {}
    parts = [str(proof.get("level", "unknown")), f"replay {replay.get('state', 'not run')}"]
    if replay.get("differential"):
        parts.append(str(replay["differential"]).replace("_", " "))
    if recipe.get("command"):
        parts.append(f"`{recipe['command']}`")
    return " · ".join(parts)


def render_developer_review(envelope: dict[str, Any]) -> str:
    state = derive_verdict(finalize_ids(apply_proof_gate(envelope)))
    completion = state.get("review_completion", {})
    snapshot = state.get("review_snapshot") or {}
    lines = [
        f"## Trident Review — `{state.get('review_verdict', 'no_verdict')}`",
        f"Review Completion: `{completion.get('status', 'blocked')}` · head `{snapshot.get('head_sha') or 'unknown'}`",
        "",
        "### Blocking results",
    ]
    blocking = [item for item in _verified_results(state) if _is_blocking(item)]
    if blocking:
        for item in blocking:
            lines.append(f"- **{item.get('id')}** — {item.get('title')} ({item.get('classification')}) — {(item.get('location') or {}).get('path', 'summary')}")
            lines.append(f"  - Impact: {item.get('impact', 'not recorded')}")
            lines.append(f"  - Proof: {_proof_line(item.get('proof'))}")
    else:
        lines.append("- None")
    duplicates = possible_duplicates(state)
    if duplicates:
        lines.extend(["", "### Possible duplicates (merge before posting; nothing was dropped)"])
        for group in duplicates:
            lines.append(f"- {', '.join(str(i) for i in group['ids'])} — {group['path']}: {group['reason']}")
    risks = unproven_risks(state)
    if risks:
        lines.extend(["", "### Unproven risks (need a human or a runnable environment)"])
        for risk in risks:
            severity = f" ({risk['severity']})" if risk.get("severity") else ""
            location = f" — {risk['path']}" if risk.get("path") else ""
            lines.append(f"- {risk.get('title')}{severity}{location}: {risk.get('reason')}")
    proofs = state.get("behavior_proofs") or []
    if proofs:
        lines.extend(["", "### Behavior proven"])
        for proof in proofs:
            outcome = proof.get("outcome") or proof.get("disposition")
            evidence = f" — {proof['evidence']}" if proof.get("evidence") else ""
            lines.append(f"- `{proof.get('proof_id')}`: `{outcome}`{evidence}")
    lines.extend(["", "### Checks"])
    for check in state.get("check_dispositions", []):
        lines.append(f"- `{check.get('check_id')}`: `{check.get('disposition')}`")
    extras = [item for item in _verified_results(state) if not _is_blocking(item)]
    gaps = state.get("coverage_gaps") or []
    if extras or gaps:
        lines.extend(["", "<details>", "<summary>Non-blocking results and coverage gaps</summary>", ""])
        for item in extras:
            lines.append(f"- **{item.get('id')}** — {item.get('title')} ({item.get('classification')})")
        for gap in gaps:
            lines.append(f"- Coverage Gap — {gap.get('area')}: {gap.get('reason')}")
        lines.extend(["", "</details>"])
    return "\n".join(lines)


def render_remediation_markdown(envelope: dict[str, Any]) -> str | None:
    state = finalize_ids(apply_proof_gate(envelope))
    results = _verified_results(state)
    if not results:
        return None
    lines = ["# Trident Remediation Report", ""]
    for item in results:
        location = item.get("location") or {}
        proof = item.get("proof") or {}
        recipe = proof.get("recipe") or {}
        lines.extend([
            f"## {item.get('id')} — {item.get('title')}",
            f"- Axis/classification: `{item.get('axis')}` / `{item.get('classification')}`",
            f"- Anchor: `{location.get('path', 'summary')}:{location.get('start_line', '?')}`",
            f"- Current behavior/trigger: {item.get('trigger', 'not recorded')}",
            f"- Expected behavior: {item.get('claim', 'not recorded')}",
            f"- Impact: {item.get('impact', 'not recorded')}",
            f"- Constraints: {item.get('constraints', 'preserve existing repository contracts')}",
            f"- Bounded correction: {item.get('correction_direction', 'not recorded')}",
            f"- Proof: {_proof_line(proof)}",
        ])
        if recipe:
            lines.append("- Proof Recipe (rerun before and after the fix; head must flip from fail to pass):")
            for file in recipe.get("files") or []:
                lines.append(f"  - add `{file.get('dest')}` from proof file `{file.get('source')}`")
            for step in recipe.get("setup") or []:
                lines.append(f"  - setup: `{step}`")
            lines.append(f"  - run: `{recipe.get('command')}` in `{recipe.get('cwd', '.')}`")
            expect = recipe.get("expect") or {}
            lines.append(f"  - expected at review time: head `{expect.get('head', '?')}`, base `{expect.get('base', 'skip')}`, failure signature `{expect.get('failure_signature', '')}`")
        lines.append("- Checks:")
        for check in item.get("verification_guidance", []):
            lines.append(f"  - {check}")
        for dependency in item.get("dependencies", []):
            lines.append(f"- Dependency/order: {dependency}")
        lines.append("- Evidence Packet:")
        for evidence in item.get("evidence", []):
            lines.append(f"  - `{evidence.get('path')}:{evidence.get('line')}` — {evidence.get('fact')}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def finalize(envelope: dict[str, Any]) -> dict[str, Any]:
    """Apply the proof gate, assign IDs, derive the verdict, and render both views."""
    state = derive_verdict(finalize_ids(apply_proof_gate(envelope)))
    state["unproven_risks"] = unproven_risks(state)
    state["possible_duplicates"] = possible_duplicates(state)
    state["render"] = {
        "developer_review": render_developer_review(envelope),
        "remediation_markdown": render_remediation_markdown(envelope),
    }
    return state


def attestation_check(envelope_path: "Path", envelope: dict[str, Any], run_dir: "Path") -> tuple[list[str], dict[str, Any]]:
    """Check the Run Ledger proves this envelope went through every gate.

    The envelope being finalized must be byte-identical to the one the last
    replay gate passed; every executed proof must cite intact ledger runs; every
    verified run-level result must match a confirmed replay record.
    """
    from run_ledger import exec_entries, file_sha256, fix_check_problem, proof_exec_problems, recipe_hash, replay_records, unprepared_replay_problem, verify_gate_chain

    gates, problems = verify_gate_chain(run_dir)
    input_sha = file_sha256(envelope_path)
    replay_gates = [entry for entry in gates if entry.get("stage") == "replay"]
    if replay_gates and replay_gates[-1].get("inputs", {}).get("envelope") != input_sha:
        problems.append("the envelope being finalized is not the one the last replay gate passed (it was edited or swapped after the gate)")
    ledger = exec_entries(run_dir)
    for proof in envelope.get("behavior_proofs") or []:
        if proof.get("disposition") == "executed":
            problems.extend(proof_exec_problems(proof, ledger))
    replays = replay_records(run_dir)
    for item in envelope.get("results") or []:
        proof = item.get("proof") or {}
        if item.get("status") == "verified" and item.get("axis") == "correctness" and proof.get("level") in RUN_PROOF_LEVELS:
            record = replays.get(recipe_hash(proof.get("recipe")))
            if not record or record.get("state") != "confirmed":
                problems.append(f"result {item.get('title') or item.get('id')}: verified without a confirmed replay record")
            elif (reason := unprepared_replay_problem(proof.get("recipe"), record)):
                problems.append(f"result {item.get('title') or item.get('id')}: {reason}")
            elif (reason := fix_check_problem(item, record)):
                problems.append(f"result {item.get('title') or item.get('id')}: {reason}")
    summary = {
        "run_dir": str(run_dir),
        "input_sha256": input_sha,
        "gate_chain_head": gates[-1]["hash"] if gates else None,
        "stages": [entry.get("stage") for entry in gates],
        "exec_runs": len(ledger),
        "replay_records": len(replays),
    }
    return problems, summary


def export_result(final: dict[str, Any], run_dir: "Path", destination: str) -> None:
    """Hand the signed result and its proof files to a caller such as trident-eval."""
    import json
    import shutil
    from pathlib import Path

    target = Path(destination).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(final, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    proofs = Path(run_dir) / "proofs"
    if proofs.is_dir():
        shutil.copytree(proofs, target.parent / "proofs", dirs_exist_ok=True)


def main() -> int:
    import argparse
    import json
    import os
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from run_ledger import print_utf8, sign_envelope, verify_envelope
    print_utf8()

    parser = argparse.ArgumentParser(description="Finalize a Trident envelope (proof gate, IDs, completion, verdict, rendering, signature), or verify a signed one.")
    parser.add_argument("command", choices=("finalize", "verify"))
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, help="the review's $RUN_DIR (required for finalize): its Run Ledger is checked before signing")
    parser.add_argument("--cleanup-verified", action="store_true", help="record that worktrees and temporary state were removed")
    args = parser.parse_args()
    envelope = json.loads(args.input.read_text(encoding="utf-8"))
    if args.command == "verify":
        ok, reason = verify_envelope(envelope)
        print(("VERIFIED " if ok else "UNVERIFIED ") + reason)
        return 0 if ok else 1
    if not args.run_dir:
        parser.error("finalize needs --run-dir: a review without its Run Ledger cannot be finalized")
    if args.cleanup_verified:
        envelope["cleanup_verified"] = True
    problems, summary = attestation_check(args.input, envelope, args.run_dir)
    if problems:
        envelope["attestation_blockers"] = problems
    final = finalize(envelope)
    if problems:
        final["attestation"] = {"schema": "trident-attestation-v1", "valid": False, "problems": problems, **summary}
    else:
        final = sign_envelope(final, {"valid": True, **summary})
    destination = os.environ.get("TRIDENT_RESULT_PATH")
    if destination:
        export_result(final, args.run_dir, destination)
    json.dump(final, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
