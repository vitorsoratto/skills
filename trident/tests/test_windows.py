#!/usr/bin/env python3
"""Trident's locks, shell commands, timeouts and paths behave the same on Windows."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import collect_triage  # noqa: E402
import prepare_env  # noqa: E402
import run_ledger  # noqa: E402
import system_map  # noqa: E402
from replay_proofs import run_shell, run_side  # noqa: E402


ON_WINDOWS = sys.platform == "win32"
PYTHON = Path(sys.executable).as_posix()

# Takes one lock, then records when it entered and left the critical section.
HOLDER = """
import importlib, sys, time
from pathlib import Path
scripts, module, lock, target, record, hold = sys.argv[1:]
sys.path.insert(0, scripts)
with getattr(importlib.import_module(module), lock)(Path(target)):
    entered = time.time()
    Path(record).write_text(str(entered))
    time.sleep(float(hold))
    Path(record).write_text(f"{entered} {time.time()}")
"""

# Appends to a file ten times a second, so a survivor is visible as a growing file.
HEARTBEAT = """
import sys, time
for _ in range(600):
    with open(sys.argv[1], "a") as handle:
        handle.write(".")
    time.sleep(0.1)
"""


class TempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def git(self, *args: str, cwd: Path | None = None) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd or self.tmp, capture_output=True, check=True)


class LockTests(TempDirTest):
    def holder(self, module: str, lock: str, name: str, hold: float) -> tuple[subprocess.Popen, Path]:
        record = self.tmp / f"{name}.txt"
        process = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(SCRIPTS), module, lock, str(self.tmp / "target"), str(record), str(hold)],
            stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.addCleanup(process.stderr.close)
        return process, record

    def assert_serialized(self, module: str, lock: str, hold: float) -> None:
        first, first_record = self.holder(module, lock, "first", hold)
        while not first_record.exists() and first.poll() is None:
            time.sleep(0.02)
        started = time.time()
        second, second_record = self.holder(module, lock, "second", 0.1)
        for process in (first, second):
            _, stderr = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, stderr)
        _, left = map(float, first_record.read_text().split())
        entered, _ = map(float, second_record.read_text().split())
        self.assertLess(started, left, "the second process started too late to contend")
        self.assertGreaterEqual(entered, left)

    def test_ledger_lock_serializes_two_processes(self) -> None:
        self.assert_serialized("run_ledger", "locked", 3)

    def test_cache_entry_lock_serializes_two_processes(self) -> None:
        self.assert_serialized("prepare_env", "entry_lock", 3)

    def test_lock_waits_longer_than_ten_seconds(self) -> None:
        self.assert_serialized("run_ledger", "locked", 14)


class ShellTests(TempDirTest):
    def assert_git_bash(self, output: str, cwd: Path) -> None:
        system, directory = output.strip().splitlines()
        self.assertRegex(system, r"^(MINGW|MSYS)")
        self.assertTrue(Path(directory).samefile(cwd), directory)

    @unittest.skipUnless(ON_WINDOWS, "Git bash is the Windows shell")
    def test_every_command_runs_in_git_bash_in_its_cwd(self) -> None:
        command = "uname -s; pwd -W"
        entry = run_ledger.run_exec(self.tmp, command, self.tmp, "shell")
        with self.subTest("run_exec"):
            self.assert_git_bash((self.tmp / entry["output_path"]).read_text(encoding="utf-8"), self.tmp)
        with self.subTest("run_shell"):
            self.assert_git_bash(run_shell(command, self.tmp, 60, "head")["output"], self.tmp)
        with self.subTest("default_runner"):
            self.assert_git_bash(prepare_env.default_runner(command, self.tmp, "shell")["output"], self.tmp)
        with self.subTest("tool_version"):  # takes no cwd: it runs in the caller's
            self.assert_git_bash(prepare_env.tool_version(command, []) or "none\nnone", Path.cwd())

    @unittest.skipUnless(ON_WINDOWS, "Git bash is the Windows shell")
    def test_missing_git_bash_is_named_in_the_error(self) -> None:
        run_ledger.git_bash.cache_clear()
        self.addCleanup(run_ledger.git_bash.cache_clear)
        for case, answer in {
            "no git": {"side_effect": FileNotFoundError("git")},
            "git without bash": {"return_value": subprocess.CompletedProcess([], 0, stdout=f"{self.tmp}\n")},
        }.items():
            with self.subTest(case), patch.object(run_ledger.subprocess, "run", **answer):
                with self.assertRaisesRegex(RuntimeError, "Git for Windows"):
                    prepare_env.tool_version("true", [])

    def test_other_platforms_keep_the_bash_on_path(self) -> None:
        with patch.object(run_ledger, "WINDOWS", False):
            self.assertEqual(run_ledger.shell(), "bash")


class TimeoutTests(TempDirTest):
    def test_timed_out_command_leaves_no_child(self) -> None:
        beat = self.tmp / "beat.txt"
        (self.tmp / "heartbeat.py").write_text(HEARTBEAT, encoding="utf-8")
        # A background child of a nested bash: its parent link is gone on Windows.
        command = f"bash -c '\"{PYTHON}\" heartbeat.py beat.txt; true' & wait"
        entry = run_ledger.run_exec(self.tmp, command, self.tmp, "timeout", timeout=15)
        self.assertTrue(entry["timed_out"])
        self.assertIsNone(entry["exit_code"])
        self.assertTrue(run_ledger.exec_entries(self.tmp)[entry["exec_id"]]["output_intact"])
        self.assertTrue(beat.exists(), "the child never started")
        time.sleep(0.5)
        size = beat.stat().st_size
        time.sleep(1.5)
        self.assertEqual(beat.stat().st_size, size, "the child is still running")

    @unittest.skipUnless(ON_WINDOWS, "elsewhere subprocess.run cuts the command itself")
    def test_captured_commands_stop_at_the_limit_with_their_children(self) -> None:
        def install(command: str) -> str:
            with patch.object(prepare_env, "DEFAULT_TIMEOUT", 4):
                return prepare_env.default_runner(command, self.tmp, "limit")["output"]

        runs = {
            "run_shell": lambda command: run_shell(command, self.tmp, 4, "head"),
            "default_runner": install,
            "tool_version": lambda command: prepare_env.tool_version(command, [], timeout=4),
        }
        loop = self.tmp / "loop.sh"
        loop.write_text('for i in $(seq 100); do echo . >> "$1"; sleep 0.2; done\n', encoding="utf-8", newline="\n")
        results = {}
        for name, run in runs.items():
            with self.subTest(name):
                beat = self.tmp / f"{name}.txt"
                started = time.monotonic()
                results[name] = run(f"echo printed before; bash '{loop.as_posix()}' '{beat.as_posix()}' & wait")
                self.assertLess(time.monotonic() - started, 12)
                self.assertTrue(beat.exists(), "the child never started")
                time.sleep(0.5)
                size = beat.stat().st_size
                time.sleep(1.5)
                self.assertEqual(beat.stat().st_size, size, "the child is still running")
        self.assertEqual(results["run_shell"]["outcome"], "timeout")
        self.assertEqual(results["run_shell"]["output"], "printed before\n")
        self.assertIn("timeout after 4s", results["default_runner"])
        self.assertIsNone(results["tool_version"])


@unittest.skipUnless(ON_WINDOWS, "a venv has Scripts and .exe launchers only on Windows")
class PythonProjectTests(TempDirTest):
    def add_package(self, repo: Path) -> None:
        """A wheel built by hand, so that pip needs no network and no build backend."""
        info = "greeter-1.0.dist-info"
        files = {
            "greeter.py": "def main():\n    print('hello from', __file__)\n",
            f"{info}/METADATA": "Metadata-Version: 2.1\nName: greeter\nVersion: 1.0\n",
            f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            f"{info}/entry_points.txt": "[console_scripts]\ngreet = greeter:main\n",
        }
        files[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in [*files, f"{info}/RECORD"])
        with zipfile.ZipFile(repo / "greeter-1.0-py3-none-any.whl", "w") as wheel:
            for name, content in files.items():
                wheel.writestr(name, content)
        (repo / "requirements.txt").write_text("./greeter-1.0-py3-none-any.whl\n", encoding="utf-8")

    def test_console_script_survives_the_removal_of_the_first_worktree(self) -> None:
        repo, first, second = self.tmp / "repo", self.tmp / "first", self.tmp / "second"
        repo.mkdir()
        self.add_package(repo)
        self.git("init", "-q", cwd=repo)
        self.git("add", ".", cwd=repo)
        self.git("commit", "-qm", "package", cwd=repo)
        for worktree in (first, second):
            self.git("worktree", "add", "--detach", str(worktree), cwd=repo)
            report = prepare_env.prepare(worktree, cache_dir=self.tmp / "cache")
            self.assertTrue(report["ok"], report)
        shutil.rmtree(first)
        greet = subprocess.run([str(second / ".venv" / "Scripts" / "greet.exe")], text=True, capture_output=True, check=False)
        self.assertEqual(greet.returncode, 0, greet.stderr)
        self.assertIn(str(second.resolve()), greet.stdout)
        self.assertIn("venv not cached", " ".join(report["environments"][0]["notes"]))

        marker = second / ".venv" / "marker.txt"
        marker.write_text("kept", encoding="utf-8")
        again = prepare_env.prepare(second, cache_dir=self.tmp / "cache")
        self.assertTrue(again["ok"])
        self.assertEqual((again["cache"], again["commands"]), ("present", []))
        self.assertTrue(marker.exists())

    def test_python_version_is_found(self) -> None:
        version = prepare_env.tool_version(f"{prepare_env.PYTHON} --version", [])
        self.assertEqual(version, f"Python {sys.version.split()[0]}")


class PathEntryTests(TempDirTest):
    def test_tools_are_found_in_a_folder_with_a_space(self) -> None:
        for name in ("one tool", "two tools"):
            (self.tmp / name).mkdir()
        tool = self.tmp / "two tools" / "faketool"
        tool.write_text("#!/bin/sh\necho v42\n", encoding="utf-8", newline="\n")
        tool.chmod(0o755)
        entries = [str(self.tmp / "one tool"), str(self.tmp / "two tools")]
        with self.subTest("tool_version"):
            self.assertEqual(prepare_env.tool_version("faketool", entries), "v42")
        with self.subTest("shell_prefix"):
            # Bash must find the tool, and a native program it starts must get usable entries.
            (self.tmp / "show.py").write_text("import os; print(os.environ['PATH'])", encoding="utf-8")
            command = prepare_env.shell_prefix(entries, {}) + f"faketool && '{PYTHON}' show.py"
            result = prepare_env.default_runner(command, self.tmp, "path")
            self.assertEqual(result["exit_code"], 0, result["output"])
            version, path = result["output"].splitlines()
            self.assertEqual(version, "v42")
            self.assertEqual(path.split(os.pathsep)[:2], entries)


@unittest.skipUnless(ON_WINDOWS, "other platforms keep their locale's decoding")
class DecodingTests(TempDirTest):
    """The byte 0x81 is a letter in a Windows console code page and is not valid UTF-8."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "repositório"
        self.repo.mkdir()
        (self.repo / "ação.ts").write_bytes(b"export const mask = 1; // \x81\n")
        (self.repo / "usa-ação.ts").write_text("mask\n", encoding="utf-8")
        self.git("init", "-q", cwd=self.repo)
        self.git("add", ".", cwd=self.repo)
        self.git("commit", "-qm", "ação", cwd=self.repo)
        self.git("checkout", "-q", "--detach", cwd=self.repo)

    def test_command_output_is_utf8_and_a_stray_byte_does_not_raise(self) -> None:
        command = r"printf 'sess\303\243o \201'"
        with self.subTest("run_shell"):
            self.assertEqual(run_shell(command, self.tmp, 60, "head")["output"], "sessão \ufffd")
        with self.subTest("default_runner"):
            self.assertEqual(prepare_env.default_runner(command, self.tmp, "text")["output"], "sessão \ufffd")
        with self.subTest("tool_version"):
            self.assertEqual(prepare_env.tool_version(command, []), "sessão \ufffd")

    def test_collector_reads_git_and_rg(self) -> None:
        with self.subTest("rg"):
            self.assertIn("usa-ação.ts", collect_triage.run(self.repo, "rg", "--files")["stdout"])
        (self.repo / "ação.ts").write_bytes(b"export const mask = 2; // \x81\n")
        with self.subTest("git diff of a file that is not UTF-8"):
            diff = collect_triage.run(self.repo, "git", "diff")["stdout"] or ""
            self.assertIn("b/ação.ts", diff)
            self.assertIn("mask = 2; // \ufffd", diff)

    def test_system_map_finds_the_repository(self) -> None:
        self.assertTrue(system_map.repo_root(self.repo).is_dir())

    def test_replay_names_the_residue(self) -> None:
        (self.repo / "sobra-é.txt").write_text("x", encoding="utf-8")
        proof = {"recipe": {"command": "true", "expect": {"head": "pass"}}}
        self.assertEqual(run_side(proof, "head", self.repo, self.tmp)["worktree_residue"], ["?? sobra-é.txt"])

    def test_scripts_print_what_the_console_code_page_lacks(self) -> None:
        def script(name: str, *args: object) -> str:
            env = {key: value for key, value in os.environ.items() if key not in {"PYTHONUTF8", "PYTHONIOENCODING"}}
            command = [sys.executable, str(SCRIPTS / name), *map(str, args)]
            result = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", errors="replace", check=False)
            self.assertEqual(result.stderr, "")
            return result.stdout

        data = self.tmp / "review.json"
        data.write_text(json.dumps({
            "results": [{"title": "✓ ação"}],
            "attestation": {"schema": run_ledger.ATTESTATION_SCHEMA, "problems": ["✓ ação"]},
        }), encoding="utf-8")
        with self.subTest("run_ledger exec"):
            output = script("run_ledger.py", "exec", "--run-dir", self.tmp, "--label", "t", "--cwd", self.tmp, "--", r"printf '\342\234\223 ok'")
            self.assertRegex(output, r"^✓ ok\nTRIDENT_EXEC exec_id=\S+ exit=0 ")
        with self.subTest("stage_gate"):
            output = script("stage_gate.py", "prove", "--run-dir", self.tmp, "--plan", data, "--envelope", data)
            self.assertIn("GATE FAIL prove: result ✓ ação:", output)
        with self.subTest("review_state verify"):
            output = script("review_state.py", "verify", "--input", data)
            self.assertIn("UNVERIFIED attestation is present but marked invalid: ✓ ação", output)


class ImpactPathTests(TempDirTest):
    def test_usages_use_forward_slashes_and_skip_the_changed_file(self) -> None:
        source = self.tmp / "src"
        source.mkdir()
        (source / "masks.ts").write_text("export const phoneMask = 1;\n", encoding="utf-8")
        (source / "a.ts").write_text('import { phoneMask } from "./masks";\n', encoding="utf-8")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-qm", "masks")
        (source / "masks.ts").write_text("export const phoneMask = 2;\n", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "collect_triage.py"), "--repo", str(self.tmp), "--mode", "unstaged"],
            cwd=self.tmp, text=True, capture_output=True, check=True,
        )
        symbols = {item["symbol"]: item for item in json.loads(result.stdout)["impact_candidates"]["symbols"]}
        self.assertEqual(symbols["phoneMask"]["usage_files"], ["src/a.ts"])


if __name__ == "__main__":
    unittest.main()
