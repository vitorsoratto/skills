#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import prepare_env  # noqa: E402
from prepare_env import clone_tree, detect, match_node, prepare, store_entry, entry_ready  # noqa: E402
from replay_proofs import replay  # noqa: E402
from review_state import finalize, possible_duplicates  # noqa: E402
from run_ledger import record_replay, recipe_hash, replay_records, unprepared_replay_problem  # noqa: E402
from stage_gate import gate_replay  # noqa: E402


def write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class FakeInstaller:
    """Stands in for npm/pip: records calls and creates the dependency directory."""

    def __init__(self, dep_dir: str = "node_modules", exit_code: int = 0) -> None:
        self.calls: list[tuple[str, Path]] = []
        self.dep_dir = dep_dir
        self.exit_code = exit_code

    def __call__(self, command: str, cwd: Path, label: str) -> dict:
        self.calls.append((command, cwd))
        if self.exit_code == 0:
            write(cwd / self.dep_dir / "left-pad" / "index.js", "module.exports = 1\n")
            if self.dep_dir == ".venv":
                write(cwd / ".venv" / "bin" / "pytest", f"#!{cwd / '.venv' / 'bin' / 'python'}\nimport pytest\n")
        return {"exit_code": self.exit_code, "output": "installed" if self.exit_code == 0 else "boom", "exec_id": None}


class DetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def manager(self, *files: str, cwd: str = ".") -> list[str]:
        for name in files:
            write(self.root / name, "flutter:\n  sdk: flutter\n" if name.endswith("flutter/pubspec.yaml") else "{}")
        return [plan["manager"] for plan in detect(self.root, cwd)]

    def test_each_manager_is_detected(self) -> None:
        cases = {
            "package-lock.json": "npm", "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "go.mod": "go",
            "uv.lock": "uv", "poetry.lock": "poetry", "requirements-dev.txt": "pip",
        }
        for name, manager in cases.items():
            with self.subTest(name=name):
                shutil.rmtree(self.root)
                self.root.mkdir()
                self.assertEqual(self.manager(name), [manager])

    def test_npm_command_is_lockfile_exact_without_scripts(self) -> None:
        write(self.root / "package-lock.json", "{}")
        plan = detect(self.root)[0]
        self.assertEqual(plan["command"], "npm ci --prefer-offline --no-audit --no-fund --ignore-scripts")

    def test_dart_versus_flutter(self) -> None:
        write(self.root / "pubspec.yaml", "name: x\ndependencies:\n  path: any\n")
        self.assertEqual(detect(self.root)[0]["command"], "dart pub get")
        write(self.root / "pubspec.yaml", "name: x\ndependencies:\n  flutter:\n    sdk: flutter\n")
        self.assertEqual(detect(self.root)[0]["command"], "flutter pub get")

    def test_monorepo_cwd_and_root_both_detected_cwd_first(self) -> None:
        write(self.root / "package-lock.json", "{}")
        write(self.root / "services" / "api" / "go.mod", "module x\n")
        plans = detect(self.root, "services/api")
        self.assertEqual([(p["manager"], p["dir"]) for p in plans], [("go", "services/api"), ("npm", ".")])

    def test_two_js_lockfiles_follow_package_manager_field_and_report_ambiguity(self) -> None:
        write(self.root / "package-lock.json", "{}")
        write(self.root / "pnpm-lock.yaml", "")
        write(self.root / "package.json", json.dumps({"packageManager": "pnpm@9.1.0"}))
        plan = detect(self.root)[0]
        self.assertEqual(plan["manager"], "pnpm")
        self.assertIn("ambiguous", plan["notes"][0])
        write(self.root / "package.json", "{}")
        self.assertEqual(detect(self.root)[0]["manager"], "npm")

    def test_node_version_matching(self) -> None:
        nvm = self.root / "nvm"
        for version in ("v18.17.0", "v18.20.1", "v20.11.0"):
            write(nvm / "versions" / "node" / version / "bin" / "node", "")
        self.assertTrue(str(match_node("18", nvm)).endswith("v18.20.1/bin"))
        self.assertTrue(str(match_node("v18.17.0", nvm)).endswith("v18.17.0/bin"))
        self.assertTrue(str(match_node(">=18", nvm)).endswith("v20.11.0/bin"))
        self.assertTrue(str(match_node("^18.18", nvm)).endswith("v18.20.1/bin"))
        self.assertIsNone(match_node("16", nvm))
        self.assertIsNone(match_node("lts/*", nvm))


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cache = root / "cache"
        self.nvm = root / "nvm"
        self.a = root / "a"
        self.b = root / "b"
        for wt in (self.a, self.b):
            write(wt / "package-lock.json", '{"lockfileVersion": 3}')
            write(wt / "packages" / "web" / "package.json", "{}")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_prepare(self, wt: Path, installer: FakeInstaller, **kwargs) -> dict:
        return prepare(wt, runner=installer, cache_dir=self.cache, nvm_dir=self.nvm, **kwargs)

    def test_miss_installs_and_caches_then_hit_clones_without_installing(self) -> None:
        installer = FakeInstaller()
        first = self.run_prepare(self.a, installer)
        self.assertEqual(first["cache"], "miss")
        self.assertEqual(len(installer.calls), 1)
        self.assertTrue(first["ok"])
        second = self.run_prepare(self.b, installer)
        self.assertEqual(second["cache"], "hit")
        self.assertEqual(len(installer.calls), 1, "a hit must not install")
        self.assertTrue((self.b / "node_modules" / "left-pad" / "index.js").is_file())
        self.assertEqual(second["commands"], [])
        # The cache entry is independent of the worktree it came from.
        (self.b / "node_modules" / "left-pad" / "index.js").write_text("changed")
        entry = self.cache / second["environments"][0]["cache_key"]
        self.assertEqual((entry / "tree" / "node_modules" / "left-pad" / "index.js").read_text(), "module.exports = 1\n")

    def test_different_lockfile_is_a_different_entry(self) -> None:
        installer = FakeInstaller()
        self.run_prepare(self.a, installer)
        write(self.b / "package-lock.json", '{"lockfileVersion": 3, "x": 1}')
        self.assertEqual(self.run_prepare(self.b, installer)["cache"], "miss")
        self.assertEqual(len(installer.calls), 2)

    def test_failed_install_is_reported_and_not_cached(self) -> None:
        report = self.run_prepare(self.a, FakeInstaller(exit_code=1))
        self.assertFalse(report["ok"])
        self.assertIn("install failed", report["errors"][0])
        self.assertFalse(any(self.cache.glob("*/meta.json")) if self.cache.exists() else False)

    def test_existing_dependency_dir_is_left_alone(self) -> None:
        write(self.a / "node_modules" / "mine.js", "keep")
        installer = FakeInstaller()
        self.assertEqual(self.run_prepare(self.a, installer)["cache"], "present")
        self.assertEqual(installer.calls, [])

    def test_workspace_member_node_modules_are_cached_too(self) -> None:
        def installer(command: str, cwd: Path, label: str) -> dict:
            write(cwd / "node_modules" / "a.js")
            write(cwd / "packages" / "web" / "node_modules" / "b.js")
            return {"exit_code": 0, "output": "", "exec_id": None}

        prepare(self.a, runner=installer, cache_dir=self.cache, nvm_dir=self.nvm)
        prepare(self.b, runner=installer, cache_dir=self.cache, nvm_dir=self.nvm)
        self.assertTrue((self.b / "packages" / "web" / "node_modules" / "b.js").is_file())

    @unittest.skipIf(sys.platform == "win32", "venvs are not cached on Windows")
    def test_venv_hit_repoints_console_script_shebangs(self) -> None:
        for wt in (self.a, self.b):
            (wt / "package-lock.json").unlink()
            write(wt / "requirements.txt", "pytest\n")
        installer = FakeInstaller(dep_dir=".venv")
        self.run_prepare(self.a, installer)
        self.assertEqual(self.run_prepare(self.b, installer)["cache"], "hit")
        script = (self.b / ".venv" / "bin" / "pytest").read_text()
        self.assertIn(str(self.b.resolve()), script)
        self.assertNotIn(str(self.a.resolve()), script)

    def test_node_from_nvm_is_prepended_to_path(self) -> None:
        node = write(self.nvm / "versions" / "node" / "v99.1.0" / "bin" / "node", "#!/bin/sh\necho v99.1.0\n")
        node.chmod(0o755)
        write(self.a / ".nvmrc", "99\n")
        installer = FakeInstaller()
        report = self.run_prepare(self.a, installer)
        self.assertEqual(report["node"]["version"], "v99.1.0")
        self.assertIn(prepare_env.shell_prefix([str(node.parent)], {}), installer.calls[0][0])

    def test_run_dir_records_install_in_the_ledger(self) -> None:
        run_dir = Path(self.tmp.name) / "run"
        fake_npm = write(Path(self.tmp.name) / "bin" / "npm", "#!/bin/sh\nmkdir -p node_modules/x && echo ok\n")
        fake_npm.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{fake_npm.parent}:{old_path}"
        try:
            report = prepare(self.a, run_dir=run_dir, cache_dir=self.cache, nvm_dir=self.nvm)
        finally:
            os.environ["PATH"] = old_path
        self.assertTrue(report["ok"], report)
        entries = [json.loads(line) for line in (run_dir / "ledger" / "exec.jsonl").read_text().splitlines()]
        self.assertTrue(any(e.get("label") == "prepare-env" and e.get("exit_code") == 0 for e in entries))


class CloneAndAtomicityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        write(self.root / "src" / "node_modules" / "x" / "index.js", "1")
        (self.root / "src" / "node_modules" / ".bin").mkdir()
        os.symlink("../x/index.js", self.root / "src" / "node_modules" / ".bin" / "x")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_clone_falls_back_when_the_first_strategy_fails(self) -> None:
        method = clone_tree(self.root / "src" / "node_modules", self.root / "dst" / "node_modules", [["false"], ["cp", "-R"]])
        self.assertEqual(method, "cp -R")
        self.assertTrue((self.root / "dst" / "node_modules" / ".bin" / "x").is_symlink())

    @unittest.skipUnless(sys.platform == "darwin", "APFS clonefile is macOS only")
    def test_default_strategy_on_macos_clones_the_whole_tree(self) -> None:
        method = clone_tree(self.root / "src" / "node_modules", self.root / "dst" / "node_modules")
        self.assertIn(method, {"clonefile", "cp -c -R"})
        self.assertTrue((self.root / "dst" / "node_modules" / ".bin" / "x").is_symlink())
        self.assertEqual((self.root / "dst" / "node_modules" / "x" / "index.js").read_text(), "1")

    def test_clone_falls_back_to_python_copy_when_every_command_fails(self) -> None:
        method = clone_tree(self.root / "src" / "node_modules", self.root / "dst" / "node_modules", [["false"]])
        self.assertEqual(method, "shutil.copytree")
        self.assertEqual((self.root / "dst" / "node_modules" / "x" / "index.js").read_text(), "1")

    def test_failed_store_leaves_no_entry_and_no_temp_dir(self) -> None:
        key_dir = self.root / "cache" / "k1"
        key_dir.parent.mkdir()
        with self.assertRaises(OSError):
            store_entry(key_dir, self.root / "src", ["node_modules", "missing_dir"], {}, [["false"]])
        self.assertIsNone(entry_ready(key_dir) if key_dir.exists() else None)
        self.assertFalse(key_dir.exists())
        self.assertEqual([p.name for p in key_dir.parent.iterdir()], [])

    def test_concurrent_misses_produce_one_complete_entry(self) -> None:
        cache = self.root / "cache"
        worktrees = []
        for index in range(4):
            wt = self.root / f"wt{index}"
            write(wt / "package-lock.json", "{}")
            worktrees.append(wt)
        reports: list[dict] = []
        threads = [threading.Thread(target=lambda wt=wt: reports.append(prepare(wt, runner=FakeInstaller(), cache_dir=cache, nvm_dir=self.root / "nvm")))
                   for wt in worktrees]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(all(r["ok"] for r in reports))
        entries = [p for p in cache.iterdir() if p.is_dir()]
        self.assertEqual(len(entries), 1)
        self.assertTrue((entries[0] / "meta.json").is_file())
        self.assertTrue((entries[0] / "tree" / "node_modules" / "left-pad" / "index.js").is_file())


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=True, env=env).stdout.strip()


class ReplayPrepareTests(unittest.TestCase):
    """A recipe that needs installed deps runs cold only with --prepare."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        write(self.repo / "requirements.txt", "fakedep\n")
        write(self.repo / ".gitignore", ".venv/\n")
        write(self.repo / "app.py", "def total(xs):\n    return sum(xs) + 1\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "head")
        self.head = root / "head"
        git(self.repo, "worktree", "add", "-q", "--detach", str(self.head), "HEAD")
        self.proofs = root / "proofs"
        write(self.proofs / "p" / "check.py", "import sys\nsys.path.insert(0, '.venv/lib')\nimport fakedep\nfrom app import total\nassert total([1]) == 1, f'total is {total([1])}'\n")
        self.proof = {"id": "COR-1", "recipe": {
            "files": [{"source": "p/check.py", "dest": "trident_check.py"}],
            "command": "PYTHONPATH=. python3 trident_check.py", "timeout_seconds": 30,
            "expect": {"head": "fail", "failure_signature": "total is 2"}}}
        self.cache = root / "cache"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def preparer(self, worktree: Path, cwd: str) -> dict:
        def install(command: str, cwd_: Path, label: str) -> dict:
            write(cwd_ / ".venv" / "lib" / "fakedep.py", "")
            return {"exit_code": 0, "output": "", "exec_id": None}
        return prepare(worktree, cwd, runner=install, cache_dir=self.cache, nvm_dir=Path(self.tmp.name) / "nvm")

    def test_without_prepare_the_recipe_fails_for_the_wrong_reason(self) -> None:
        report = replay([self.proof], self.head, None, self.proofs)
        self.assertEqual(report["results"][0]["state"], "mismatch")
        self.assertIn("No module named 'fakedep'", report["results"][0]["head"]["excerpt"])
        self.assertFalse(report["results"][0]["prepared"])

    def test_with_prepare_the_recipe_confirms_and_is_marked_prepared(self) -> None:
        report = replay([self.proof], self.head, None, self.proofs, prepare=self.preparer)
        result = report["results"][0]
        self.assertEqual(result["state"], "confirmed", result)
        self.assertTrue(result["prepared"])
        self.assertEqual(report["environments"][0]["manager"], "pip")
        run_dir = Path(self.tmp.name) / "run"
        record_replay(run_dir, [self.proof], report)
        self.assertTrue(replay_records(run_dir)[recipe_hash(self.proof["recipe"])]["prepared"])

    def test_failed_prepare_blocks_the_side(self) -> None:
        failing = lambda worktree, cwd: {"ok": False, "errors": ["install failed (exit 1)"]}  # noqa: E731
        result = replay([self.proof], self.head, None, self.proofs, prepare=failing)["results"][0]
        self.assertEqual(result["state"], "blocked")
        self.assertIn("prepare_env failed", result["head"]["reason"])


def verified(title: str, recipe: dict, path: str = "a.ts", start: int = 10, end: int = 20, claim: str = "") -> dict:
    return {"title": title, "axis": "correctness", "classification": "P1", "status": "verified", "claim": claim or title,
            "location": {"path": path, "start_line": start, "end_line": end},
            "proof": {"level": "executed", "recipe": recipe, "replay": {"state": "confirmed"}}}


class PreparedGateTests(unittest.TestCase):
    RECIPE = {"command": "npx vitest run x.test.ts", "expect": {"head": "fail", "failure_signature": "boom"},
              "candidate_fix": {"none": "the fix is a product decision about retry semantics"}}

    def envelope(self, recipe: dict) -> dict:
        return {"verification": {"independent": True}, "results": [verified("double charge", recipe)]}

    def records(self, recipe: dict, prepared: bool | None) -> dict:
        record = {"state": "confirmed", "recipe_hash": recipe_hash(recipe)}
        if prepared is not None:
            record["prepared"] = prepared
        return {record["recipe_hash"]: record}

    def test_setup_less_recipe_replayed_without_prepare_fails_the_gate(self) -> None:
        problems = gate_replay(self.envelope(self.RECIPE), None, self.records(self.RECIPE, None))
        self.assertTrue(any("--prepare" in p for p in problems), problems)
        problems = gate_replay(self.envelope(self.RECIPE), None, self.records(self.RECIPE, False))
        self.assertTrue(any("--prepare" in p for p in problems), problems)

    def test_prepared_replay_passes(self) -> None:
        self.assertEqual(gate_replay(self.envelope(self.RECIPE), None, self.records(self.RECIPE, True)), [])

    def test_recipe_with_own_setup_needs_no_prepare(self) -> None:
        recipe = {**self.RECIPE, "setup": ["npm ci"]}
        self.assertEqual(gate_replay(self.envelope(recipe), None, self.records(recipe, None)), [])
        self.assertIsNone(unprepared_replay_problem(recipe, {"prepared": False}))


class PossibleDuplicateTests(unittest.TestCase):
    def test_same_signature_overlapping_range_is_flagged_not_dropped(self) -> None:
        recipe = {"command": "x", "expect": {"head": "fail", "failure_signature": "charged 2 times"}}
        envelope = {"results": [
            verified("retry charges twice", recipe, start=10, end=20),
            verified("webhook redelivery double-charges", recipe, start=15, end=30),
            verified("unrelated null deref", {"command": "y", "expect": {"failure_signature": "TypeError"}}, start=12, end=14),
            verified("retry charges twice", recipe, path="b.ts"),
        ]}
        groups = possible_duplicates(envelope)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["titles"], ["retry charges twice", "webhook redelivery double-charges"])
        self.assertEqual(groups[0]["reason"], "same failure_signature")
        final = finalize(envelope)
        self.assertEqual(len([r for r in final["results"] if r["status"] == "verified"]), 4)
        self.assertEqual(len(final["possible_duplicates"]), 1)
        self.assertIn("Possible duplicates", final["render"]["developer_review"])

    def test_near_identical_claims_flagged_disjoint_ranges_not(self) -> None:
        a = verified("A", {}, start=1, end=5, claim="The retry loop charges the card twice when the gateway times out.")
        b = verified("B", {}, start=4, end=9, claim="The retry loop charges the card twice when the gateway times out!")
        c = verified("C", {}, start=50, end=60, claim="The retry loop charges the card twice when the gateway times out.")
        groups = possible_duplicates({"results": [a, b, c]})
        self.assertEqual([g["titles"] for g in groups], [["A", "B"]])
        self.assertEqual(groups[0]["reason"], "near-identical claim")


if __name__ == "__main__":
    unittest.main()


class ResolveJsManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.new = base / "v26" / "bin"
        self.old = base / "v22" / "bin"
        for d in (self.new, self.old):
            d.mkdir(parents=True)
        (self.old / "corepack").touch()
        (self.old / "pnpm").touch()

    def tearDown(self):
        self.tmp.cleanup()

    def test_skips_a_node_without_corepack_or_the_manager(self):
        from prepare_env import resolve_js_manager
        bin_dir, prefix, problem = resolve_js_manager("pnpm", "pnpm@10.32.1", [self.new, self.old])
        self.assertEqual(bin_dir, self.old)
        self.assertIn("corepack", prefix)
        self.assertIsNone(problem)

    def test_unpinned_manager_uses_the_binary(self):
        from prepare_env import resolve_js_manager
        bin_dir, prefix, _ = resolve_js_manager("pnpm", "", [self.new, self.old])
        self.assertEqual((bin_dir, prefix), (self.old, ""))

    def test_npm_keeps_the_first_match(self):
        from prepare_env import resolve_js_manager
        self.assertEqual(resolve_js_manager("npm", "", [self.new, self.old])[0], self.new)
