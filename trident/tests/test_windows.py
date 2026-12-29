#!/usr/bin/env python3
"""Trident's locks, shell commands, timeouts and paths behave the same on Windows."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import prepare_env  # noqa: E402
import run_ledger  # noqa: E402
from replay_proofs import run_shell  # noqa: E402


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


class ImpactPathTests(TempDirTest):
    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=self.tmp, capture_output=True, check=True)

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
