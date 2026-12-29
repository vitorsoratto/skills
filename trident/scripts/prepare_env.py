#!/usr/bin/env python3
"""Prepare a disposable Trident worktree's dependencies, deterministically and cached.

A Proof Recipe must run cold in a fresh worktree another agent created. Most
repositories need their dependencies installed first, and hand-installing them
in one Prover's worktree is how recipes ended up working only there. This
script is the one way Provers and Replay prepare a worktree:

1. ``detect`` finds dependency manifests in the worktree root and in the
   recipe's ``cwd`` (monorepos) and picks the repository-native, lockfile-exact
   install command, with lifecycle scripts disabled.
2. Node projects get the Node version the repository asks for (``.nvmrc``,
   ``.node-version``, ``engines.node``) from ``~/.nvm/versions/node`` when present.
3. The produced dependency directories (``node_modules``, ``.venv``) are cached
   under ``${TRIDENT_CACHE_DIR:-~/.cache/trident}/env/<key>/``, keyed by manager,
   lockfile hash, toolchain version and OS/arch. A hit clones the cached tree
   into the worktree (APFS clonefile on macOS) and installs nothing. Go and Dart
   already share a global module cache, so only their download step runs.

Cache entries are written under an exclusive lock into a temporary directory
and renamed into place, so a reader never sees a partial entry. Entries are
never modified after the rename.

    python3 prepare_env.py --worktree "$WT" [--cwd web] [--run-dir "$RUN_DIR"] --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, ContextManager

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_ledger import TEXT, WINDOWS, file_lock, run_bash, run_exec  # noqa: E402

SCHEMA_VERSION = "trident-env-v1"
DEFAULT_TIMEOUT = 1200
PYTHON = shlex.quote(Path(sys.executable).as_posix()) if WINDOWS else "python3"  # Windows has no python3

JS_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
JS_MANAGER = {"package-lock.json": "npm", "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn"}
JS_COMMAND = {
    "npm": "npm ci --prefer-offline --no-audit --no-fund --ignore-scripts",
    "pnpm": "pnpm install --frozen-lockfile --prefer-offline --ignore-scripts",
    "yarn": "yarn install --frozen-lockfile --ignore-scripts",
    "yarn-berry": "yarn install --immutable --mode=skip-build",
}

# A runner executes one shell command in a directory and returns
# {"exit_code": int | None, "output": str, "exec_id": str | None}.
Runner = Callable[[str, Path, str], dict[str, Any]]


# --- helpers ------------------------------------------------------------------

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def cache_root() -> Path:
    base = os.environ.get("TRIDENT_CACHE_DIR") or str(Path.home() / ".cache" / "trident")
    return Path(base).expanduser() / "env"


def platform_tag() -> str:
    return f"{platform.system().lower()}-{platform.machine().lower()}"


def shell_prefix(path_prepend: list[str], env: dict[str, str]) -> str:
    parts = []
    if WINDOWS:  # the ":" of C:\... would split the entry in bash; it reads /C/...
        path_prepend = [re.sub(r"^(\w):", r"/\1", Path(entry).as_posix()) for entry in path_prepend]
    if path_prepend:
        parts.append("export PATH=" + shlex.quote(":".join(path_prepend)) + ':"$PATH"')
    for key, value in sorted(env.items()):
        parts.append(f"export {key}={shlex.quote(value)}")
    return "; ".join(parts) + ("; " if parts else "")


def default_runner(command: str, cwd: Path, label: str) -> dict[str, Any]:
    try:
        result = run_bash(command, DEFAULT_TIMEOUT, cwd=cwd)
    except subprocess.TimeoutExpired as exc:
        return {"exit_code": None, "output": f"timeout after {DEFAULT_TIMEOUT}s: {exc}", "exec_id": None}
    return {"exit_code": result.returncode, "output": result.stdout + result.stderr, "exec_id": None}


def ledger_runner(run_dir: Path) -> Runner:
    """Run install commands through the Run Ledger so the review records them."""
    def run(command: str, cwd: Path, label: str) -> dict[str, Any]:
        entry = run_exec(run_dir, command, cwd, label, timeout=DEFAULT_TIMEOUT)
        output = (Path(run_dir) / entry["output_path"]).read_text(encoding="utf-8", errors="replace")
        return {"exit_code": entry["exit_code"], "output": output, "exec_id": entry["exec_id"]}

    return run


# --- Node version ---------------------------------------------------------------

def _version_tuple(name: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", name)[:3])


def node_spec(*dirs: Path) -> tuple[str | None, str | None]:
    """The Node version the repository asks for and where it said so."""
    for directory in dirs:
        for name in (".nvmrc", ".node-version"):
            path = directory / name
            if path.is_file():
                value = path.read_text(encoding="utf-8").strip().splitlines()
                if value and value[0].strip():
                    return value[0].strip(), str(path.relative_to(dirs[-1]))
    for directory in dirs:
        engines = (read_json(directory / "package.json").get("engines") or {})
        if isinstance(engines, dict) and engines.get("node"):
            return str(engines["node"]), "package.json engines.node"
    return None, None


def match_node(spec: str | None, nvm_dir: Path) -> Path | None:
    """The first of ``node_candidates``; None when nothing fits."""
    candidates = node_candidates(spec, nvm_dir)
    return candidates[0] if candidates else None


def node_candidates(spec: str | None, nvm_dir: Path) -> list[Path]:
    """Installed nvm Node ``bin`` dirs matching the spec, preferred first; [] when nothing fits.

    Exact or prefix versions (``18``, ``v18.17``, ``18.17.0``) match by prefix;
    ``^``/``~`` keep the major; ``>=`` takes the highest installed at or above
    it. Aliases such as ``lts/*`` are not resolved.
    """
    if not spec:
        return []
    versions_dir = nvm_dir / "versions" / "node"
    if not versions_dir.is_dir():
        return []
    installed = sorted((p for p in versions_dir.iterdir() if (p / "bin" / "node").exists()), key=lambda p: _version_tuple(p.name), reverse=True)
    spec = spec.strip().split("||")[0].strip()
    wanted = _version_tuple(spec)
    if not wanted:
        return []
    if spec.startswith(">="):
        candidates = [p for p in installed if _version_tuple(p.name) >= wanted]
    elif spec[0] in "^~":
        candidates = [p for p in installed if _version_tuple(p.name)[:1] == wanted[:1] and _version_tuple(p.name) >= wanted]
    elif re.fullmatch(r"v?\d+(\.\d+){0,2}(\.x)?", spec):
        candidates = [p for p in installed if _version_tuple(p.name)[: len(wanted)] == wanted]
    else:
        return []
    return [p / "bin" for p in candidates]


def resolve_js_manager(manager: str, declared: str, candidates: list[Path]) -> tuple[Path | None, str, str | None]:
    """Pick the Node bin dir and command prefix that can actually run pnpm/yarn.

    A Node matching the version spec may ship neither the manager nor corepack
    (Node 25+ dropped corepack), and launchd/headless shells have no nvm shims.
    Prefer corepack when ``packageManager`` pins a version (it runs exactly that
    version), else the manager binary itself; fall back to PATH. Returns
    (bin dir or None for PATH, command prefix, problem note or None).
    """
    if manager == "npm":
        return (candidates[0] if candidates else None), "", None
    corepack = "COREPACK_ENABLE_DOWNLOAD_PROMPT=0 corepack "
    pinned = bool(declared) and declared.split("@")[0] == manager and "@" in declared
    for bin_dir in candidates:
        if pinned and (bin_dir / "corepack").exists():
            return bin_dir, corepack, None
        if (bin_dir / manager).exists():
            return bin_dir, "", None
    if pinned and shutil.which("corepack"):
        return (candidates[0] if candidates else None), corepack, None
    if shutil.which(manager):
        return (candidates[0] if candidates else None), "", None
    for bin_dir in candidates:
        if (bin_dir / "corepack").exists():
            return bin_dir, corepack, None
    return (candidates[0] if candidates else None), "", f"{manager} not found in any matching Node install or PATH"


def tool_version(command: str, path_prepend: list[str], timeout: int = 30) -> str | None:
    env = dict(os.environ)
    if path_prepend:
        env["PATH"] = os.pathsep.join(path_prepend + [env.get("PATH", "")])
    try:
        result = run_bash(command, timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None


# --- detection ------------------------------------------------------------------

def _js_plan(directory: Path, root: Path) -> dict[str, Any] | None:
    present = [name for name in JS_LOCKFILES if (directory / name).is_file()]
    if not present:
        return None
    notes: list[str] = []
    chosen = present[0]
    if len(present) > 1:
        declared = str(read_json(directory / "package.json").get("packageManager") or "").split("@")[0]
        by_manager = {JS_MANAGER[name]: name for name in present}
        chosen = by_manager.get(declared) or ("package-lock.json" if "package-lock.json" in present else present[0])
        notes.append(f"ambiguous lockfiles {present}; chose {chosen} (" + (f"packageManager {declared}" if declared in by_manager else "default") + ")")
    manager = JS_MANAGER[chosen]
    command = JS_COMMAND[manager]
    if manager == "yarn" and ((directory / ".yarnrc.yml").is_file() or (root / ".yarnrc.yml").is_file()):
        command = JS_COMMAND["yarn-berry"]
        notes.append("yarn berry (.yarnrc.yml): --immutable")
    return {"manager": manager, "lockfile": chosen, "command": command, "dep_dirs": ["node_modules"], "family": "node", "notes": notes}


def _python_plan(directory: Path) -> dict[str, Any] | None:
    if (directory / "uv.lock").is_file():
        return {"manager": "uv", "lockfile": "uv.lock", "command": "uv sync --frozen", "env": {"UV_PROJECT_ENVIRONMENT": ".venv"}}
    if (directory / "poetry.lock").is_file():
        return {"manager": "poetry", "lockfile": "poetry.lock", "command": "poetry install --no-root --no-interaction",
                "env": {"POETRY_VIRTUALENVS_IN_PROJECT": "true"}}
    requirements = sorted(p.name for p in directory.glob("requirements*.txt") if p.is_file())
    if requirements:
        installs = " ".join(f"-r {shlex.quote(name)}" for name in requirements)
        return {"manager": "pip", "lockfile": requirements[0], "lockfiles": requirements,
                "command": f"{PYTHON} -m venv .venv && .venv/{'Scripts' if WINDOWS else 'bin'}/python -m pip install --disable-pip-version-check -q {installs}"}
    return None


def _plan_for(directory: Path, root: Path) -> dict[str, Any] | None:
    plan = _js_plan(directory, root)
    if plan:
        return plan
    if (directory / "go.mod").is_file():
        return {"manager": "go", "lockfile": "go.sum" if (directory / "go.sum").is_file() else "go.mod", "command": "go mod download",
                "dep_dirs": [], "family": "go", "notes": ["GOMODCACHE is shared; no per-worktree cache"]}
    if (directory / "pubspec.yaml").is_file():
        pubspec = (directory / "pubspec.yaml").read_text(encoding="utf-8", errors="replace")
        flutter = re.search(r"^\s+sdk:\s*flutter\s*$", pubspec, flags=re.MULTILINE) is not None
        lock = "pubspec.lock" if (directory / "pubspec.lock").is_file() else "pubspec.yaml"
        return {"manager": "flutter" if flutter else "dart", "lockfile": lock, "command": "flutter pub get" if flutter else "dart pub get",
                "dep_dirs": [], "family": "dart", "notes": ["PUB_CACHE is shared; no per-worktree cache"]}
    plan = _python_plan(directory)
    if plan:
        plan.update({"dep_dirs": [".venv"], "family": "python",
                     "notes": ["venv not cached: its Windows launchers hold absolute paths"] if WINDOWS else []})
        return plan
    return None


def detect(worktree: Path, cwd: str = ".") -> list[dict[str, Any]]:
    """Install plans for the recipe's cwd and the worktree root, cwd first, deduplicated."""
    root = Path(worktree).resolve()
    sub = (root / (cwd or ".")).resolve()
    try:
        sub.relative_to(root)
    except ValueError:
        sub = root
    plans: list[dict[str, Any]] = []
    for directory in dict.fromkeys([sub, root]):
        if not directory.is_dir():
            continue
        plan = _plan_for(directory, root)
        if plan:
            plan["dir"] = str(directory.relative_to(root)) or "."
            plans.append(plan)
    return plans


# --- cache ----------------------------------------------------------------------

def cache_key(plan: dict[str, Any], directory: Path, toolchain: str | None) -> str:
    lockfiles = plan.get("lockfiles") or [plan["lockfile"]]
    body = {
        "schema": SCHEMA_VERSION,
        "manager": plan["manager"],
        "lockfiles": {name: sha256_file(directory / name) for name in lockfiles},
        "toolchain": toolchain or "unknown",
        "platform": platform_tag(),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:32]


def clone_strategies() -> list[list[str]]:
    if sys.platform == "darwin":
        return [["clonefile"], ["cp", "-c", "-R"], ["cp", "-R"]]
    return [["cp", "-a", "--reflink=auto"], ["cp", "-R"]]


def apfs_clonefile(source: Path, dest: Path) -> bool:
    """clonefile(2) clones a whole directory tree in one call on APFS.

    `cp -c -R` clones file by file, about 10x slower on a large node_modules.
    Fails (False) across volumes or on non-APFS filesystems.
    """
    import ctypes  # noqa: PLC0415

    try:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        return libc.clonefile(str(source).encode(), str(dest).encode(), 0) == 0
    except (OSError, AttributeError):
        return False


def clone_tree(source: Path, dest: Path, strategies: list[list[str]] | None = None) -> str:
    """Copy a directory tree, preferring copy-on-write clones; return the method used.

    Hardlinks are deliberately not used: a worktree editing a hardlinked file
    would silently change the cache entry.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    for strategy in strategies or clone_strategies():
        if strategy == ["clonefile"]:
            if apfs_clonefile(source, dest):
                return "clonefile"
            shutil.rmtree(dest, ignore_errors=True)
            continue
        result = subprocess.run([*strategy, str(source), str(dest)], **TEXT, capture_output=True, check=False)
        if result.returncode == 0:
            return " ".join(strategy)
        shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(source, dest, symlinks=True)
    return "shutil.copytree"


def find_dep_dirs(directory: Path, names: list[str], family: str) -> list[str]:
    """Dependency directories the install produced, relative to `directory`.

    Node workspaces put `node_modules` in member packages too; collect every
    `node_modules` not nested inside another one. Other managers use the root
    directory only.
    """
    found: list[str] = []
    if family != "node":
        return [name for name in names if (directory / name).is_dir()]
    for current, subdirs, _ in os.walk(directory):
        rel = Path(current).relative_to(directory)
        if "node_modules" in subdirs:
            found.append(str(rel / "node_modules") if str(rel) != "." else "node_modules")
        subdirs[:] = [d for d in subdirs if d not in {"node_modules", ".git"}]
    return sorted(found)


def entry_lock(key_dir: Path) -> ContextManager[None]:
    key_dir.parent.mkdir(parents=True, exist_ok=True)
    return file_lock(Path(str(key_dir) + ".lock"))


def entry_ready(key_dir: Path) -> dict[str, Any] | None:
    meta = key_dir / "meta.json"
    return read_json(meta) or None if meta.is_file() else None


def store_entry(key_dir: Path, directory: Path, dep_dirs: list[str], meta: dict[str, Any],
                strategies: list[list[str]] | None = None) -> str:
    """Write a cache entry atomically: copy into a temp dir, then rename into place."""
    tmp = key_dir.parent / f".tmp-{key_dir.name}-{secrets.token_hex(4)}"
    try:
        method = ""
        for rel in dep_dirs:
            method = clone_tree(directory / rel, tmp / "tree" / rel, strategies)
        (tmp / "meta.json").write_text(json.dumps({**meta, "dep_dirs": dep_dirs, "source_dir": str(directory)}, sort_keys=True, indent=2))
        os.rename(tmp, key_dir)
        return method
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def relocate_venv(venv: Path, old: str, new: str) -> None:
    """Venv console scripts carry the absolute venv path in their shebang; repoint them."""
    if not old or old == new or not (venv / "bin").is_dir():
        return
    old_b, new_b = old.encode(), new.encode()
    for path in (venv / "bin").iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if old_b in data[:65536] and b"\0" not in data[:1024]:
            path.write_bytes(data.replace(old_b, new_b))


# --- prepare --------------------------------------------------------------------

def prepare_one(plan: dict[str, Any], root: Path, runner: Runner, nvm_dir: Path, cache: Path,
                strategies: list[list[str]] | None) -> dict[str, Any]:
    directory = root / plan["dir"]
    started = time.monotonic()
    path_prepend: list[str] = []
    report: dict[str, Any] = {
        "manager": plan["manager"], "dir": plan["dir"], "lockfile": str(Path(plan["dir"]) / plan["lockfile"]),
        "cache": "none", "node": None, "commands": [], "exec_ids": [], "notes": list(plan.get("notes") or []),
    }
    toolchain = None
    if plan["family"] == "node":
        spec, source = node_spec(directory, root)
        candidates = node_candidates(spec, nvm_dir)
        if not candidates and plan["manager"] != "npm":
            candidates = node_candidates(">=0", nvm_dir)
        declared = str(read_json(directory / "package.json").get("packageManager") or "")
        node_bin, manager_prefix, problem = resolve_js_manager(plan["manager"], declared, candidates)
        if problem:
            report["notes"].append(problem)
        if manager_prefix:
            report["notes"].append(f"running {plan['manager']} through corepack ({declared})")
        plan = {**plan, "command": manager_prefix + plan["command"]}
        if node_bin:
            path_prepend.append(str(node_bin))
        elif spec:
            report["notes"].append(f"{source} asks for node {spec}; no matching ~/.nvm install, using PATH node")
        toolchain = tool_version("node --version", path_prepend)
        report["node"] = {"version": toolchain, "requested": spec, "source": source, "bin": str(node_bin) if node_bin else None}
    elif plan["family"] == "python":
        toolchain = tool_version(f"{PYTHON} --version", path_prepend)
    prefix = shell_prefix(path_prepend, plan.get("env") or {})
    command = prefix + plan["command"]
    cacheable = bool(plan.get("dep_dirs")) and not (WINDOWS and plan["family"] == "python")

    def finish(**extra: Any) -> dict[str, Any]:
        report.update(extra)
        report["seconds"] = round(time.monotonic() - started, 2)
        return report

    if any((directory / name).exists() for name in plan.get("dep_dirs") or []):
        return finish(cache="present", notes=report["notes"] + ["dependency directory already present; left as is"])
    key_dir = None
    if cacheable:
        key = cache_key(plan, directory, toolchain)
        key_dir = cache / key
        report["cache_key"] = key
        meta = entry_ready(key_dir)
        if meta:
            methods = {clone_tree(key_dir / "tree" / rel, directory / rel, strategies) for rel in meta.get("dep_dirs") or []}
            report["clone"] = ", ".join(sorted(methods))
            if plan["family"] == "python":
                relocate_venv(directory / ".venv", str(Path(meta.get("source_dir", "")) / ".venv"), str(directory / ".venv"))
            return finish(cache="hit")
    report["commands"].append(command)
    result = runner(command, directory, "prepare-env")
    if result.get("exec_id"):
        report["exec_ids"].append(result["exec_id"])
    if result.get("exit_code") != 0:
        return finish(cache="miss" if cacheable else "none", error=f"install failed (exit {result.get('exit_code')})",
                      output_tail=(result.get("output") or "")[-2000:])
    if not cacheable or key_dir is None:
        return finish()
    dep_dirs = find_dep_dirs(directory, plan["dep_dirs"], plan["family"])
    if not dep_dirs:
        return finish(cache="none", notes=report["notes"] + ["install produced no dependency directory to cache"])
    with entry_lock(key_dir):
        if not entry_ready(key_dir):
            report["clone"] = store_entry(key_dir, directory, dep_dirs, {"manager": plan["manager"], "toolchain": toolchain, "platform": platform_tag()}, strategies)
    return finish(cache="miss")


def prepare(worktree: Path, cwd: str = ".", *, run_dir: Path | None = None, runner: Runner | None = None,
            nvm_dir: Path | None = None, cache_dir: Path | None = None, strategies: list[list[str]] | None = None) -> dict[str, Any]:
    """Prepare every environment `detect` finds; the first one is the summary."""
    root = Path(worktree).resolve()
    started = time.monotonic()
    runner = runner or (ledger_runner(run_dir) if run_dir else default_runner)
    nvm_dir = nvm_dir or Path(os.environ.get("NVM_DIR") or Path.home() / ".nvm")
    cache = cache_dir or cache_root()
    environments = [prepare_one(plan, root, runner, nvm_dir, cache, strategies) for plan in detect(root, cwd)]
    primary = environments[0] if environments else {}
    errors = [env["error"] for env in environments if env.get("error")]
    return {
        "schema_version": SCHEMA_VERSION,
        "worktree": str(root),
        "cwd": cwd,
        "ok": not errors,
        "errors": errors,
        "manager": primary.get("manager"),
        "lockfile": primary.get("lockfile"),
        "cache": primary.get("cache", "none"),
        "node": primary.get("node"),
        "commands": [command for env in environments for command in env["commands"]],
        "seconds": round(time.monotonic() - started, 2),
        "environments": environments,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--worktree", type=Path, required=True)
    parser.add_argument("--cwd", default=".", help="the recipe's cwd, relative to the worktree (monorepo subproject)")
    parser.add_argument("--run-dir", type=Path, help="record install commands in this review's Run Ledger (label prepare-env)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON (default)")
    args = parser.parse_args()
    report = prepare(args.worktree, args.cwd, run_dir=args.run_dir)
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
