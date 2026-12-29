#!/usr/bin/env python3
"""Run Ledger: what a Trident review actually executed, in a form an agent cannot assert.

Trident's rules used to be checked against artifacts the agent wrote itself, so
a review could skip the pipeline and still hand a complete-looking envelope to
Trident Converge. The ledger closes that gap with three records under
``$RUN_DIR/ledger``:

- ``exec.jsonl``: every proof command run through ``run_ledger.py exec``, with
  its exit code and the hash of its stored output (``ledger/out/<exec_id>.log``).
  An ``executed`` Behavior Proof must cite these ``exec_ids``.
- ``replay.jsonl``: every recipe ``replay_proofs.py --run-dir`` replayed, keyed
  by the recipe's content hash. A verified run-level result must match one.
- ``gates.jsonl``: a hash chain of passed stage gates, each with the SHA-256 of
  the artifacts it judged.

``review_state.py finalize --run-dir`` checks the chain and signs the final
envelope with a per-machine key (HMAC-SHA256). Consumers (Trident Converge,
trident-eval) accept only envelopes whose signature verifies.

    python3 run_ledger.py exec --run-dir "$RUN_DIR" --label affected-flow-e2e --cwd "$WT" -- go test ./...
    python3 run_ledger.py show --run-dir "$RUN_DIR"
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterator

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import ctypes
    import msvcrt
else:
    import fcntl
# Windows would decode with its code page; a tool may still print in it, hence replace.
TEXT: dict[str, Any] = {"encoding": "utf-8", "errors": "replace"} if WINDOWS else {"text": True}

ATTESTATION_SCHEMA = "trident-attestation-v1"
GATE_ORDER = ("context", "plan", "prove", "replay")
DEFAULT_TIMEOUT = 900
PRINT_TAIL_CHARS = 12000


# --- shared helpers ---------------------------------------------------------

def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def recipe_hash(recipe: dict[str, Any] | None) -> str:
    """Content identity of a Proof Recipe, shared by replay records and the replay gate."""
    return sha256_bytes(canonical(recipe or {}))[:24]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ledger_dir(run_dir: Path) -> Path:
    path = Path(run_dir) / "ledger"
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive lock on a file, waiting as long as another process has it."""
    with open(lock_path, "w") as handle:
        if not WINDOWS:
            fcntl.flock(handle, fcntl.LOCK_EX)
        while WINDOWS:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except PermissionError:  # held elsewhere; LK_LOCK would give up after 10 s
                time.sleep(0.05)
        try:
            yield
        finally:
            if WINDOWS:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def locked(path: Path) -> ContextManager[None]:
    """Serialize appends from parallel Provers writing to the same ledger."""
    return file_lock(path.with_suffix(path.suffix + ".lock"))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            entries.append(json.loads(line))
    return entries


def append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")


def print_utf8() -> None:
    if WINDOWS:  # its code page lacks characters that commands and reviews print, such as a check mark
        sys.stdout.reconfigure(encoding="utf-8")


# --- exec -------------------------------------------------------------------

@lru_cache(maxsize=None)
def git_bash() -> str:
    """The bash of Git for Windows; a bare "bash" there is WSL's, in System32."""
    try:
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, encoding="utf-8", check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(f"Trident needs the bash of Git for Windows, and `git --exec-path` failed: {exc}") from exc
    for parent in Path(exec_path).parents:
        if (parent / "bin" / "bash.exe").is_file():
            return str(parent / "bin" / "bash.exe")
    raise RuntimeError(f"Trident needs the bash of Git for Windows; no bin/bash.exe above {exec_path}")


def shell() -> str:
    return git_bash() if WINDOWS else "bash"


def tree_killer(process: subprocess.Popen) -> Callable[[], Any]:
    """The call that ends a just-started process and its descendants."""
    if not WINDOWS:
        return lambda: os.killpg(process.pid, signal.SIGKILL)
    kernel32 = ctypes.WinDLL("kernel32")  # a job object: Git bash breaks the parent links `taskkill /T` follows
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel32.CreateJobObjectW(None, None))
    assigned = kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(int(process._handle)))
    return (lambda: kernel32.TerminateJobObject(job, 1)) if assigned else process.kill


def run_bash(command: str, timeout: int, **options: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` for one shell command; on Windows its own timeout would wait for the descendants."""
    argv = [shell(), "-c", command]
    if not WINDOWS:
        return subprocess.run(argv, **TEXT, capture_output=True, timeout=timeout, check=False, **options)
    with subprocess.Popen(argv, **TEXT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as process:
        kill_tree = tree_killer(process)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            kill_tree()
            exc.stdout, exc.stderr = process.communicate()
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def run_exec(run_dir: Path, command: str, cwd: Path, label: str, timeout: int = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Run one shell command, store its combined output, and append a ledger entry."""
    ledger = ledger_dir(run_dir)
    out_dir = ledger / "out"
    out_dir.mkdir(exist_ok=True)
    exec_path = ledger / "exec.jsonl"
    with locked(exec_path):
        sequence = sum(1 for entry in read_jsonl(exec_path) if entry.get("state") == "started") + 1
        exec_id = f"x{sequence:04d}-{secrets.token_hex(3)}"
        # Reserve the id before running so parallel Provers never collide.
        append_jsonl(exec_path, {"exec_id": exec_id, "state": "started", "label": label, "command": command, "cwd": str(cwd), "started_at": now()})
    log_path = out_dir / f"{exec_id}.log"
    started = time.monotonic()
    timed_out = False
    with open(log_path, "wb") as log:
        process = subprocess.Popen(
            [shell(), "-c", command], cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
            env={**os.environ, "TRIDENT_EXEC_ID": exec_id}, start_new_session=True,
        )
        kill_tree = tree_killer(process)
        try:
            exit_code: int | None = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree()
            process.wait()
            exit_code = None
    output = log_path.read_bytes()
    entry = {
        "exec_id": exec_id,
        "state": "finished",
        "label": label,
        "command": command,
        "cwd": str(cwd),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - started, 2),
        "finished_at": now(),
        "output_path": str(log_path.relative_to(run_dir)),
        "output_sha256": sha256_bytes(output),
        "output_bytes": len(output),
    }
    with locked(exec_path):
        append_jsonl(exec_path, entry)
    return entry


def exec_entries(run_dir: Path) -> dict[str, dict[str, Any]]:
    """Finished exec entries by id, after checking each stored output still matches its hash."""
    entries: dict[str, dict[str, Any]] = {}
    for entry in read_jsonl(Path(run_dir) / "ledger" / "exec.jsonl"):
        if entry.get("state") != "finished":
            continue
        output = Path(run_dir) / entry["output_path"]
        entry = dict(entry)
        entry["output_intact"] = output.is_file() and file_sha256(output) == entry.get("output_sha256")
        entries[entry["exec_id"]] = entry
    return entries


def proof_exec_problems(proof: dict[str, Any], entries: dict[str, dict[str, Any]], *, field: str = "exec_ids") -> list[str]:
    """An executed Behavior Proof must cite real, intact runs that agree with its outcome.

    Convention: the cited command asserts the intended behavior, so `held`
    means the last cited run exited 0 and `failed` means it exited non-zero.
    """
    proof_id = proof.get("proof_id", "unknown")
    ids = proof.get(field) or []
    if not ids:
        return [f"proof {proof_id}: executed but cites no {field} from run_ledger.py exec"]
    problems = []
    for exec_id in ids:
        entry = entries.get(exec_id)
        if entry is None:
            problems.append(f"proof {proof_id}: {field} {exec_id} is not in the run ledger")
        elif not entry.get("output_intact"):
            problems.append(f"proof {proof_id}: output of {exec_id} is missing or was modified")
        elif entry.get("timed_out"):
            problems.append(f"proof {proof_id}: {exec_id} timed out; a timeout is not evidence")
    if problems:
        return problems
    last = entries[ids[-1]]
    outcome = proof.get("outcome")
    if outcome == "held" and last.get("exit_code") != 0:
        problems.append(f"proof {proof_id}: outcome held but {ids[-1]} exited {last.get('exit_code')}")
    if outcome == "failed" and last.get("exit_code") == 0:
        problems.append(f"proof {proof_id}: outcome failed but {ids[-1]} exited 0")
    return problems


# --- replay records -----------------------------------------------------------

def record_replay(run_dir: Path, proofs: list[dict[str, Any]], report: dict[str, Any]) -> None:
    """Append one replay record per recipe that replay_proofs.py ran."""
    path = ledger_dir(run_dir) / "replay.jsonl"
    by_id = {proof.get("id"): proof for proof in proofs}
    with locked(path):
        for result in report.get("results") or []:
            proof = by_id.get(result.get("id")) or {}
            append_jsonl(path, {
                "at": now(),
                "id": result.get("id"),
                "recipe_hash": recipe_hash(proof.get("recipe")),
                "state": result.get("state"),
                "differential": result.get("differential"),
                "head_outcome": (result.get("head") or {}).get("outcome"),
                "base_outcome": (result.get("base") or {}).get("outcome"),
                "fix_outcome": (result.get("fix") or {}).get("outcome"),
                "prepared": bool(result.get("prepared")),
            })


def unprepared_replay_problem(recipe: dict[str, Any] | None, record: dict[str, Any] | None) -> str | None:
    """A recipe without `setup` proves something only in a prepared worktree.

    Such a recipe ran cold only if Replay prepared its fresh worktree with
    `replay_proofs.py --prepare`; otherwise it may have passed only where a
    Prover hand-installed dependencies.
    """
    if (recipe or {}).get("setup") or record is None or record.get("prepared") is True:
        return None
    return "recipe has no setup and its replay did not run with --prepare (rerun replay_proofs.py --prepare)"


BLOCKING_CLASSES = {"P0", "P1", "P2"}
MIN_NO_FIX_REASON = 20


def fix_check_problem(item: dict[str, Any], record: dict[str, Any] | None) -> str | None:
    """A blocking correctness claim proven by a failing test needs a Candidate Fix check.

    The test must pass once the smallest fix for the claimed defect is applied
    (`candidate_fix.patch`, `expect.fix: pass`); otherwise it may be pinning
    incidental behavior and would also fail the real fix. When no local fix is
    possible (a design decision, a missing contract), `candidate_fix.none`
    states why in at least a sentence.
    """
    if item.get("axis") != "correctness" or item.get("classification") not in BLOCKING_CLASSES:
        return None
    recipe = (item.get("proof") or {}).get("recipe") or {}
    if (recipe.get("expect") or {}).get("head") != "fail":
        return None
    fix = recipe.get("candidate_fix") or {}
    if fix.get("patch"):
        if record is not None and record.get("fix_outcome") != "pass":
            return f"its Candidate Fix replay outcome is {record.get('fix_outcome')!r}, not pass"
        return None
    if len(str(fix.get("none") or "").strip()) >= MIN_NO_FIX_REASON:
        return None
    return "blocking claim has no candidate_fix.patch (or a candidate_fix.none reason): prove the test passes once the defect is fixed"


def replay_records(run_dir: Path) -> dict[str, dict[str, Any]]:
    """Latest replay record per recipe hash."""
    records: dict[str, dict[str, Any]] = {}
    for entry in read_jsonl(Path(run_dir) / "ledger" / "replay.jsonl"):
        records[entry["recipe_hash"]] = entry
    return records


# --- gate chain ---------------------------------------------------------------

def record_gate(run_dir: Path, stage: str, inputs: dict[str, Path | None]) -> dict[str, Any]:
    """Append a hash-chained record of a passed gate and the artifacts it judged."""
    path = ledger_dir(run_dir) / "gates.jsonl"
    with locked(path):
        previous = read_jsonl(path)
        entry = {
            "stage": stage,
            "at": now(),
            "inputs": {name: file_sha256(Path(value)) for name, value in sorted(inputs.items()) if value},
            "prev": previous[-1]["hash"] if previous else None,
        }
        entry["hash"] = sha256_bytes(canonical(entry))
        append_jsonl(path, entry)
    return entry


def verify_gate_chain(run_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    entries = read_jsonl(Path(run_dir) / "ledger" / "gates.jsonl")
    problems: list[str] = []
    previous = None
    for index, entry in enumerate(entries):
        body = {key: value for key, value in entry.items() if key != "hash"}
        if entry.get("prev") != previous or sha256_bytes(canonical(body)) != entry.get("hash"):
            problems.append(f"gate ledger entry {index} ({entry.get('stage')}) breaks the hash chain")
            break
        previous = entry["hash"]
    if not entries:
        problems.append("no stage gate ever passed in this run (ledger/gates.jsonl is empty)")
        return entries, problems
    last_replay = max((i for i, entry in enumerate(entries) if entry.get("stage") == "replay"), default=None)
    if last_replay is None:
        problems.append("the replay gate never passed")
        return entries, problems
    seen = [entry.get("stage") for entry in entries[: last_replay + 1]]
    position = -1
    for stage in GATE_ORDER:
        try:
            position = seen.index(stage, position + 1)
        except ValueError:
            problems.append(f"gate {stage} did not pass before the final replay gate (order: {' -> '.join(GATE_ORDER)})")
    return entries, problems


# --- signing ------------------------------------------------------------------

def key_path() -> Path:
    base = os.environ.get("TRIDENT_CACHE_DIR") or str(Path.home() / ".cache" / "trident")
    return Path(base).expanduser() / "attestation.key"


def load_key(create: bool = False) -> bytes | None:
    path = key_path()
    if path.is_file():
        return bytes.fromhex(path.read_text(encoding="utf-8").strip())
    if not create:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(key.hex())
    return key


def _unsigned(envelope: dict[str, Any]) -> dict[str, Any]:
    body = deepcopy(envelope)
    (body.get("attestation") or {}).pop("signature", None)
    return body


def sign_envelope(envelope: dict[str, Any], attestation: dict[str, Any]) -> dict[str, Any]:
    key = load_key(create=True)
    assert key is not None
    state = deepcopy(envelope)
    state["attestation"] = {**attestation, "schema": ATTESTATION_SCHEMA, "key_id": sha256_bytes(key)[:12]}
    state["attestation"]["signature"] = hmac.new(key, canonical(_unsigned(state)), hashlib.sha256).hexdigest()
    return state


def verify_envelope(envelope: dict[str, Any]) -> tuple[bool, str]:
    """True only for an envelope signed by `review_state.py finalize --run-dir` on this machine."""
    attestation = envelope.get("attestation")
    if not isinstance(attestation, dict) or attestation.get("schema") != ATTESTATION_SCHEMA:
        return False, "no Trident attestation: the envelope was not produced by `review_state.py finalize --run-dir`"
    if attestation.get("valid") is not True:
        return False, "attestation is present but marked invalid: " + "; ".join(attestation.get("problems") or ["unknown"])
    key = load_key()
    if key is None:
        return False, f"no attestation key at {key_path()}"
    if attestation.get("key_id") != sha256_bytes(key)[:12]:
        return False, "envelope was signed with a different attestation key"
    expected = hmac.new(key, canonical(_unsigned(envelope)), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, str(attestation.get("signature") or "")):
        return False, "attestation signature does not match: the envelope was edited after finalize"
    return True, "signed"


# --- CLI ----------------------------------------------------------------------

def main() -> int:
    print_utf8()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    exec_parser = sub.add_parser("exec", help="run a proof command and record it")
    exec_parser.add_argument("--run-dir", type=Path, required=True)
    exec_parser.add_argument("--label", required=True, help="the proof_id this run serves (prefix replay: for Replay reruns)")
    exec_parser.add_argument("--cwd", type=Path, default=Path.cwd())
    exec_parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    exec_parser.add_argument("argv", nargs=argparse.REMAINDER, help="-- followed by the command")
    show_parser = sub.add_parser("show", help="print the ledger summary")
    show_parser.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "exec":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        if not argv:
            parser.error("exec needs a command after --")
        command = argv[0] if len(argv) == 1 else " ".join(argv)
        entry = run_exec(args.run_dir, command, args.cwd, args.label, args.timeout)
        output = (args.run_dir / entry["output_path"]).read_text(encoding="utf-8", errors="replace")
        sys.stdout.write(output[-PRINT_TAIL_CHARS:])
        if output and not output.endswith("\n"):
            sys.stdout.write("\n")
        status = "timeout" if entry["timed_out"] else entry["exit_code"]
        print(f"TRIDENT_EXEC exec_id={entry['exec_id']} exit={status} duration_s={entry['duration_s']}")
        return 124 if entry["timed_out"] else int(entry["exit_code"] or 0)

    entries = exec_entries(args.run_dir)
    gates, problems = verify_gate_chain(args.run_dir)
    print(json.dumps({
        "exec": [{key: entry.get(key) for key in ("exec_id", "label", "exit_code", "timed_out", "output_intact")} for entry in entries.values()],
        "replay": list(replay_records(args.run_dir).values()),
        "gates": [entry.get("stage") for entry in gates],
        "gate_problems": problems,
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
