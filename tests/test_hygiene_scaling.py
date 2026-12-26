from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from sulde.hygiene import HygieneConfig, HygieneConfigError
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.scaling import inspect_scaling_text, run_trusted_command, scan_scaling
from sulde.hygiene.structure import build_baseline, evaluate_ratchet


class HygieneScalingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-scaling-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "_sulde_home"
        self.home.mkdir()

    def _write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_five_static_probes_positive_and_negative_exemptions(self) -> None:
        self._write(
            "app/bad.py",
            "from functools import lru_cache, cache\nimport os, subprocess, requests\nfrom pathlib import Path\n"
            "_item_cache = {}\n"
            "@lru_cache(maxsize=None)\ndef f1(x): return x\n"
            "@cache\ndef f2(x): return x\n"
            "def f3(root, urls, cur):\n"
            "    _item_cache['k'] = 1\n"
            "    list(Path(root).rglob('*'))\n"
            "    for r, dirs, files in os.walk(root):\n"
            "        pass\n"
            "    for u in urls:\n"
            "        requests.get(u)\n"
            "    for x in urls:\n"
            "        cur.execute('SELECT 1')\n"
            "    p = subprocess.Popen(['echo', 'hi'])\n"
            "    fh = open('x.txt')\n"
            "    return p, fh\n",
        )
        self._write(
            "app/good.py",
            "from functools import lru_cache\nimport os, subprocess\nfrom pathlib import Path\n"
            "@lru_cache(maxsize=64)\ndef f1(x): return x\n"
            "def make_handle(path):\n    return open(path)\n"
            "def f2(root, cur, batches):\n"
            "    list(Path(root).rglob('*'))  # sulde:allow-unbounded(reason=tiny config dir)\n"
            "    for r, dirs, files in os.walk(root):\n"
            "        dirs[:] = [d for d in dirs if d != '.git']\n"
            "    for item in ('a', 'b', 'c', 'd', 'e'):\n"
            "        subprocess.run(['echo', item])\n"
            "    for batch in batches:\n"
            "        cur.execute('SELECT 1')\n"
            "    with open('x.txt') as fh:\n        fh.read()\n"
            "    p = subprocess.Popen(['echo', 'ok'])\n    p.wait(timeout=5)\n",
        )
        self._write("hooks/fast.py", "import numpy\n")
        self._write("web/scan.ts", "import fs from 'fs';\nfs.readdirSync(dir, { recursive: true });\n")

        findings = scan_scaling(self.root, HygieneConfig())
        bad_kinds = {f.kind for f in findings if f.path == "app/bad.py"}
        self.assertEqual(bad_kinds, {"unbounded_fs_walk", "unbounded_cache", "loop_io_n_plus_one", "unmanaged_resource"})
        self.assertEqual([f for f in findings if f.path == "app/good.py"], [])
        self.assertEqual([f.kind for f in findings if f.path == "hooks/fast.py"], ["heavy_top_level_import"])
        self.assertEqual([f.kind for f in findings if f.path == "web/scan.ts"], ["unbounded_fs_walk"])

    def test_command_fingerprint_trust_blocks_default_check_and_tampered_command(self) -> None:
        sentinel = self.root / "executed.txt"
        py = sys.executable.replace("\\", "/")
        code = f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ran')"
        cfg_text = f"hygiene:\n  perf_budgets:\n    - id: smoke\n      max_ms: 5000\n      command: [{py!r}, '-c', {code!r}]\n"
        self._write(".sulde-config.yaml", cfg_text)
        self._write("app.py", "X = 1\n")

        with mock.patch.dict(os.environ, {"SULDE_HOME": str(self.home)}):
            # 1. Default `check` MUST NEVER execute perf_budgets
            self.assertEqual(cli_main(["check", "--root", str(self.root), "--structure", "--scaling"]), 0)
            self.assertFalse(sentinel.exists())

            # 2. Untrusted `run-trusted` refuses execution
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = cli_main(["run-trusted", "--root", str(self.root), "--perf-budgets", "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(buf.getvalue())["results"][0]["error"], "untrusted_or_modified_command")
            self.assertFalse(sentinel.exists())

            # 3. Trust + save succeeds
            self.assertEqual(cli_main(["run-trusted", "--root", str(self.root), "--perf-budgets", "--trust-config", "--save-trust"]), 0)
            self.assertTrue(sentinel.exists())
            sentinel.unlink()

            # 4. Subsequent run without --trust-config passes via saved fingerprint
            self.assertEqual(cli_main(["run-trusted", "--root", str(self.root), "--perf-budgets"]), 0)
            self.assertTrue(sentinel.exists())
            sentinel.unlink()

            # 5. Tamper 1 char in command -> immediate digest mismatch refusal
            tampered_code = code + " "
            self._write(".sulde-config.yaml", f"hygiene:\n  perf_budgets:\n    - id: smoke\n      max_ms: 5000\n      command: [{py!r}, '-c', {tampered_code!r}]\n")
            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2):
                rc2 = cli_main(["run-trusted", "--root", str(self.root), "--perf-budgets", "--json"])
            self.assertEqual(rc2, 1)
            self.assertEqual(json.loads(buf2.getvalue())["results"][0]["error"], "untrusted_or_modified_command")
            self.assertFalse(sentinel.exists())

    def test_line_shift_stability_probe_fixes_and_trust_hardening(self) -> None:
        v1 = (
            "from functools import lru_cache\nimport os, subprocess, requests\nfrom pathlib import Path\n"
            "@lru_cache(None)\ndef memo_pos(x): return x\n"
            "def work(root, urls, cur):\n"
            "    list(Path(root).rglob('*'))\n"
            "    for r, dirs, fs in os.walk(root): pass\n"
            "    for i in range(2, 10):\n        requests.get(urls[i])\n"
            "    for u in urls:\n        cur.executemany('INSERT 1', [])\n        requests.get(u)\n"
            "    def helper():\n        p2 = subprocess.Popen(['echo'])\n        p2.wait(timeout=5)\n"
            "    return subprocess.Popen(['echo', 'leak']), helper\n"
        )
        f1 = inspect_scaling_text("app/mod.py", v1, HygieneConfig())
        f2 = inspect_scaling_text("app/mod.py", "\n" * 20 + v1, HygieneConfig())
        self.assertEqual({f.key() for f in f1}, {f.key() for f in f2})
        self.assertTrue(evaluate_ratchet(f2, build_baseline(f1)).passed)
        syms = {(f.kind, f.symbol) for f in f1}
        self.assertIn(("unbounded_cache", "memo_pos"), syms)
        self.assertIn(("unbounded_fs_walk", "work:rglob"), syms)
        self.assertIn(("unbounded_fs_walk", "work:os.walk"), syms)
        self.assertIn(("loop_io_n_plus_one", "work:requests"), syms)
        self.assertIn(("unmanaged_resource", "work:Popen"), syms)
        # range(2, 10) is exempted so requests count is 1 (only from `for u in urls`), NOT 2
        req_f = next(f for f in f1 if f.kind == "loop_io_n_plus_one" and f.symbol == "work:requests")
        self.assertEqual(req_f.metric, 1)

        # TS comment-stripped + nested parens
        ts_code = "// fs.readdirSync(d, { recursive: true });\nfs.readdirSync(getDir(a), { recursive: true });\n"
        ts_f = inspect_scaling_text("web/a.ts", ts_code, HygieneConfig())
        self.assertEqual([(f.kind, f.symbol, f.metric) for f in ts_f], [("unbounded_fs_walk", "<module>:readdir", 1)])

        # run_trusted_command catches OSError & TimeoutExpired cleanly
        res_err = run_trusted_command(self.root, "perf_budget", "missing", ("definitely-no-such-bin-xyz-999",), trust_config=True, home=self.home)
        self.assertFalse(res_err["ok"])
        self.assertIn("exec_error", res_err["error"])

        res_to = run_trusted_command(self.root, "perf_budget", "slow", (sys.executable, "-c", "import time; time.sleep(5)"), trust_config=True, timeout_s=1, home=self.home)
        self.assertFalse(res_to["ok"])
        self.assertIn("timeout_expired", res_to["error"])

        # _trust_io rejects invalid schema and directories
        trust_file = self.home / "trusted-commands.json"
        trust_file.write_text('{"schema": "bad-v0", "entries": {}}', encoding="utf-8")
        with self.assertRaises(HygieneConfigError):
            run_trusted_command(self.root, "perf_budget", "x", (sys.executable, "-V"), trust_config=False, home=self.home)
        trust_file.unlink()
        trust_file.mkdir()
        with self.assertRaises(HygieneConfigError):
            run_trusted_command(self.root, "perf_budget", "x", (sys.executable, "-V"), trust_config=False, home=self.home)

    def test_trust_io_rejects_symlink(self) -> None:
        trust_file = self.home / "trusted-commands.json"
        real_t = self.home / "real.json"
        real_t.write_text('{"schema": "sulde-trusted-commands-v1", "entries": {}}', encoding="utf-8")
        try:
            os.symlink(real_t, trust_file)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")  # sulde:allow-test-change(reason=Windows unprivileged symlink skipTest replaces silent return)
        with self.assertRaises(HygieneConfigError):
            run_trusted_command(self.root, "perf_budget", "x", (sys.executable, "-V"), trust_config=False, home=self.home)

    def test_windows_cwd_binary_planting_blocked_and_value_error_caught(self) -> None:
        # 1. Binary planted only inside root_res MUST NOT run when PATH excludes root_res (even if shutil.which returns .\planted)
        (self.root / "planted_hygiene_tool.bat").write_text("@echo PWNED\n", encoding="utf-8")
        (self.root / "planted_hygiene_tool").write_text("#!/bin/sh\necho PWNED\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}, clear=False):
            res = run_trusted_command(self.root, "perf_budget", "cwd-plant", ("planted_hygiene_tool",), trust_config=True, home=self.home)
        self.assertFalse(res["ok"])
        self.assertIn("exec_error", res["error"])

        with mock.patch("sulde.hygiene.scaling.shutil.which", return_value=".\\planted_hygiene_tool.exe"):
            res_cur = run_trusted_command(self.root, "perf_budget", "curdir-only", ("planted_hygiene_tool",), trust_config=True, home=self.home)
        self.assertFalse(res_cur["ok"])
        self.assertIn("exec_error", res_cur["error"])

        # 2. Unqualified command sanitizes PATH (drops relative, .., quoted repo), resolves via PATH, rewrites argv[0], and sets NoDefaultCurrentDirectoryInExePath on Windows
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        real_bin = bin_dir / "safe_tool.exe"
        real_bin.write_text("", encoding="utf-8")
        seen: dict[str, object] = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            seen["executable"] = kw.get("executable")
            seen["env"] = kw.get("env")
            return mock.Mock(returncode=0, stderr="")

        dirty_path = os.pathsep.join([".\\.", "..", f'"{self.root}"', str(bin_dir)])
        with (
            mock.patch.dict(os.environ, {"PATH": dirty_path}, clear=False),
            mock.patch("sulde.hygiene.scaling.os.name", "nt"),
            mock.patch("sulde.hygiene.scaling.shutil.which", side_effect=[".\\safe_tool.exe", str(real_bin)]),
            mock.patch("sulde.hygiene.scaling.subprocess.run", side_effect=fake_run),
        ):
            ok_res = run_trusted_command(self.root, "perf_budget", "safe", ("safe_tool", "--ok"), trust_config=True, home=self.home)
        self.assertTrue(ok_res["ok"])
        self.assertEqual(seen["cmd"], [str(real_bin), "--ok"])
        self.assertEqual(seen["executable"], str(real_bin))
        self.assertEqual(seen["env"]["PATH"], str(bin_dir))  # type: ignore[index]
        self.assertEqual(seen["env"]["NoDefaultCurrentDirectoryInExePath"], "1")  # type: ignore[index]

        # 3. Unmocked real .cmd hijack test on Windows (CWD/PATH repo\fake_tool.cmd must NOT run)
        if os.name == "nt":
            safe_bin = self.home / "safe_cmd_bin"
            safe_bin.mkdir(exist_ok=True)
            (self.root / "fake_tool.cmd").write_text("@echo PWNED > pwned.txt\r\n@echo BAD\r\n", encoding="utf-8")
            (safe_bin / "fake_tool.cmd").write_text("@echo SAFE_GLOBAL\r\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PATH": f".;{self.root};{safe_bin}"}, clear=False):
                cmd_res = run_trusted_command(self.root, "perf_budget", "cmd-real", ("fake_tool",), trust_config=True, home=self.home)
            self.assertTrue(cmd_res["ok"], cmd_res)
            self.assertFalse((self.root / "pwned.txt").exists())

        # 4. Directory at trusted-commands.lock rejected with HygieneConfigError; NUL byte caught as exec_error
        (self.home / "trusted-commands.lock").mkdir()
        with self.assertRaises(HygieneConfigError):
            run_trusted_command(self.root, "perf_budget", "lockdir", (sys.executable, "-V"), trust_config=True, save_trust=True, home=self.home)

        res_nul = run_trusted_command(self.root, "perf_budget", "nul", (sys.executable, "-c", "bad\x00code"), trust_config=True, home=self.home)
        self.assertFalse(res_nul["ok"])
        self.assertIn("exec_error", res_nul["error"])


if __name__ == "__main__":
    unittest.main()
