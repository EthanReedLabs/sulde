"""Paired local Hook latency, no provider/model calls or production state."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-root", type=Path, required=True)
    parser.add_argument("--worktrees", action="store_true")
    parser.add_argument("--python", action="store_true")
    parser.add_argument("--post-pair", action="store_true", help="also time the matching Pre/Post pair lifecycle")
    parser.add_argument("--languages", nargs="*", choices=("java", "kt", "swift", "dart", "js", "ts", "go", "rs"), default=[])
    args = parser.parse_args()
    candidate = Path(__file__).resolve().parents[1]
    output = {}
    with tempfile.TemporaryDirectory(prefix="reuse-latency-") as temporary:
        root = Path(temporary).resolve()
        project = root / "project"
        project.mkdir()
        (project / "BasePage.py").write_text("class BasePage:\n    def close(self):\n        pass\n")
        env = {**os.environ, "HOME": str(root), "SULDE_HOME": str(root / "product"),
               "SULDE_KB_HOME": str(root / "kb"), "PYTHONDONTWRITEBYTECODE": "1"}
        cases = [("routine", "exec_command", {"cmd": "git status --short"}, project),
                 ("source_write", "apply_patch", "*** Add File: Page.py\n+x", project)]
        if args.post_pair:
            from test_proactive_reuse import OPERATION
            pair_project = root / "pair"
            pair_project.mkdir()
            for name in ("app.py", "shared.py"):
                (pair_project / name).write_text(OPERATION)
            cases.append(("post_pair", "apply_patch", "*** Update File: app.py\n+x", pair_project))
        if args.python:
            folder = root / "python"
            (folder / "app").mkdir(parents=True)
            (folder / "app/config.py").write_text("class Settings: pass\ndef get_settings(): return Settings()\n")
            (folder / "app/page.py").write_text("from app.config import Settings, get_settings\n"
                                              "from app import main\nrepos.users.create()\n")
            for index in range(60):
                (folder / f"app/decoy{index}.py").write_text(
                    "def main(): return 1\nclass Store:\n    def create(self): return 2\n")
            cases.append(("python_62_sources", "apply_patch", {
                "command": "*** Begin Patch\n*** Update File: app/page.py\n@@\n+repos.users.create()\n*** End Patch"
            }, folder))
        if args.worktrees:
            def git(*command):
                subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                                "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                                "-C", str(project), *command], env=env, capture_output=True, check=True, timeout=10)
            git("init", "-q")
            git("commit", "--allow-empty", "-qm", "fixture")
            tree = project / ".worktrees/task"
            git("worktree", "add", "--detach", "-q", str(tree))
            (tree / "BasePage.py").write_text("class BasePage:\n    def close(self):\n        pass\n")
            cases.append(("worktree_write", "apply_patch", {
                "command": "*** Begin Patch\n*** Add File: .worktrees/task/Page.py\n+from BasePage import BasePage\n*** End Patch"
            }, project))
        if args.languages:
            from reuse_language_samples import SAMPLES, substantial
            for suffix in args.languages:
                folder = root / suffix
                folder.mkdir()
                (folder / ("App." + suffix)).write_text(SAMPLES[suffix][1])
                (folder / ("Shared." + suffix)).write_text(substantial(suffix))
                cases.append((suffix, "apply_patch", f"*** Update File: App.{suffix}\n+// edit", folder))
        for name, tool, parameters, source_project in cases:
            samples = {"baseline": [], "candidate": []}
            first = {}
            for index in range(12):
                order = [("baseline", args.baseline_root), ("candidate", candidate)]
                if index % 2:
                    order.reverse()
                for label, source in order:
                    payload = {"client": "codex", "session_id": "benchmark", "call_id": str(index),
                               "cwd": str(source_project), "tool_name": tool, "tool_input": parameters}
                    started = time.monotonic()
                    for phase in (("pre_tool_use", "post_tool_use") if name == "post_pair" else ("pre_tool_use",)):
                        completed = subprocess.run([sys.executable, "-B", str(source / "hooks" / (phase + ".py"))],
                                                   input=json.dumps(payload), text=True, encoding='utf-8', errors='replace', capture_output=True,
                                                   env={**env, "SULDE_ACTIVE_RUNTIME_ROOT": str(source),
                                                        "SULDE_SOURCE_ROOT": str(source),
                                                        "SULDE_HOME": str(root / label / "product"),
                                                        "SULDE_KB_HOME": str(root / label / "kb")}, timeout=3)
                        if completed.returncode or completed.stderr:
                            raise RuntimeError(completed.stderr)
                        if phase == "post_tool_use":
                            if index == 0 and "重复候选" not in completed.stdout:
                                raise AssertionError("normal pair did not reach actual Post entry")
                            if index > 0 and completed.stdout.strip():
                                raise AssertionError("unchanged Post pair was not quiet")
                    elapsed = (time.monotonic() - started) * 1000
                    if index >= 2:
                        samples[label].append(elapsed)
                    elif index == 0:
                        first[label] = elapsed
            output[name] = {"samples_ms": samples,
                            "first_process_ms": first,
                            "median_ms": {k: statistics.median(v) for k, v in samples.items()},
                            "paired_delta_median_ms": statistics.median(
                                c - b for b, c in zip(samples["baseline"], samples["candidate"]))}
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
