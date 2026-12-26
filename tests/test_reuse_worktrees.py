"""Registered worktree discovery; real Git and temporary roots, no live Agent."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_reuse_relevance import Fixture, ROOT, advice, cache
from tests.test_reuse_patch_input import BODY
from tests.test_reuse_source_scope import ESM_BODY
import task_context
import requirement_evidence


class Project(Fixture):
    def setUp(self):
        super().setUp()
        self.git(self.project, "init", "-q")
        self.git(self.project, "commit", "--allow-empty", "-qm", "fixture")

    def git(self, root, *args):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                               "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                               "-C", str(root), *args], env=self.env, capture_output=True, text=True, encoding='utf-8', errors='replace',
                              check=True, timeout=10).stdout

    def worktree(self, name="task", *, repo=None):
        prefix = ".worktrees/" + name
        self.git(repo or self.project, "worktree", "add", "-qb", name, str(self.project / prefix))
        self.write(prefix + "/shared.py", BODY)
        self.write(prefix + "/page.py", "from shared import normalize\nnormalize(['x'])\n")
        return prefix

    def target(self, path, *, absolute=False):
        value = str(self.project / path) if absolute else path
        self.payload["tool_input"] = {"command": "*** Begin Patch\n*** Update File: " + value +
                                      "\n+normalize(['x'])\n*** End Patch"}
        return path

    def state(self):
        return cache.load(cache.key(self.payload, self.project))[0]


class NormalControls(Project):
    def test_root_edit_has_no_git_discovery(self):
        self.write("shared.py", BODY)
        self.write("page.py", "from shared import normalize\nnormalize(['x'])\n")
        self.target("page.py")
        with mock.patch.object(task_context, "git_read", side_effect=AssertionError("ordinary Git probe")):
            self.assertIn('"shared.py":', self.observe("PreToolUse"))

    def test_session_already_in_worktree_stays_normal(self):
        prefix = self.worktree()
        self.target(prefix + "/page.py", absolute=True)
        self.payload["cwd"] = str(self.project / prefix)
        with mock.patch.object(task_context, "git_read", side_effect=AssertionError("ordinary Git probe")):
            self.assertIn('"shared.py":', self.observe("PreToolUse"))


class Reproductions(Project):
    def test_root_session_discovers_explicit_registered_worktree(self):
        prefix = self.worktree()
        self.write("shared.py", BODY)
        for absolute in (False, True):
            with self.subTest(absolute=absolute):
                self.payload["session_id"] = str(absolute)
                path = self.target(prefix + "/page.py", absolute=absolute)
                self.assertEqual(advice.targets(self.payload, self.project), [path])
                text = self.observe("PreToolUse")
                self.assertIn('"' + prefix + '/shared.py":', text)
                self.assertNotIn('"shared.py":', text)
                self.assertFalse(task_context.allowed(path))  # Global exclusions unchanged.

    def test_two_explicit_worktrees_keep_separate_references(self):
        a, b = self.worktree("a"), self.worktree("b")
        for p in (a, b):
            self.write(p + "/page.py", BODY.replace("normalize", "page"))
        scan = advice.inspect(self.project, [a + "/page.py", b + "/page.py"])
        pairs = advice.overlaps(scan, [a + "/page.py", b + "/page.py"])
        self.assertEqual(len(pairs), 2)
        for pair in pairs:
            self.assertEqual(Path(pair["target"]["path"]).parent, Path(pair["existing"]["path"]).parent)
        self.assertEqual(scan["projects"][a + "/page.py"], a)

    def test_monorepo_nearest_marker_and_new_file(self):
        prefix = self.worktree() + "/apps/web"
        self.write(prefix + "/package.json", '{"name":"web"}')
        self.write(prefix + "/scripts/shared.mjs", ESM_BODY)
        target = self.target(prefix + "/scripts/new.mjs")
        text = self.observe("PreToolUse")
        self.assertIn('"' + prefix + '/scripts/shared.mjs":', text)
        self.assertFalse((self.project / target).exists())


class Injections(Project):
    def test_missing_or_foreign_registration_never_reads_source(self):
        foreign = self.home / "foreign"
        foreign.mkdir()
        self.git(foreign, "init", "-q")
        self.git(foreign, "commit", "--allow-empty", "-qm", "foreign")
        self.worktree("foreign", repo=foreign)
        self.write(".worktrees/unregistered/package.json", '{"name":"fake"}')
        self.write(".worktrees/unregistered/shared.py", BODY)
        for name in ("foreign", "unregistered"):
            target = self.target(".worktrees/" + name + "/page.py")
            scan = advice.inspect(self.project, [target])
            self.assertEqual(scan["rows"], {})

    def test_unreadable_registry_or_timeout_keeps_partial(self):
        target = self.target(self.worktree() + "/page.py")
        for error in (PermissionError("injected"), ValueError("git observation timeout")):
            with self.subTest(error=type(error).__name__), mock.patch.object(task_context, "git_read", side_effect=error):
                scan = advice.inspect(self.project, [target])
                self.assertEqual(scan["rows"], {})
                self.assertIn(target, scan["unavailable"])

    def test_replaced_git_link_cannot_borrow_parent_repository(self):
        prefix = self.worktree()
        (self.project / prefix / ".git").rename(self.project / prefix / ".git.saved")
        target = self.target(prefix + "/page.py")
        self.assertEqual(advice.inspect(self.project, [target])["rows"], {})

    def test_git_file_cannot_borrow_another_registered_tree_identity(self):
        prefix, other = self.worktree(), self.worktree("other")
        (self.project / prefix / ".git").write_bytes((self.project / other / ".git").read_bytes())
        target = self.target(prefix + "/page.py")
        scan = advice.inspect(self.project, [target])
        self.assertEqual(scan["rows"], {})
        self.assertIn(target, scan["unavailable"])

    def test_same_repository_git_swap_cannot_retire_previous_finding(self):
        prefix, other = self.worktree(), self.worktree("other")
        target = self.target(prefix + "/page.py")
        self.observe("PreToolUse")
        self.write(target, BODY.replace("normalize", "page"))
        self.assertIn("重复候选", self.observe("PostToolUse"))
        self.payload["call_id"] = "next"
        self.observe("PreToolUse")
        self.write(target, "from shared import normalize\ndef page(values):\n    return normalize(values)\n")
        original = task_context.inventory
        def swap(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.project / prefix / ".git").write_bytes((self.project / other / ".git").read_bytes())
            return result
        with mock.patch.object(task_context, "inventory", side_effect=swap):
            text = self.observe("PostToolUse")
        self.assertNotIn("未再检出", text)
        self.assertIn("未确认", text)
        self.assertEqual(len(self.state()["findings"]), 1)

    def test_valid_but_changed_registration_drops_only_current_observation(self):
        prefix = self.worktree()
        target = self.target(prefix + "/page.py")
        self.assertIn(target, advice.inspect(self.project, [target])["rows"])
        metadata = Path(self.git(self.project / prefix, "rev-parse", "--absolute-git-dir").strip())
        original = task_context.inventory
        def replace(*args, **kwargs):
            result = original(*args, **kwargs)
            moved = metadata.with_name("new-registration")
            metadata.rename(moved)
            (self.project / prefix / ".git").write_text("gitdir: " + str(moved) + "\n", encoding="utf-8")
            return result
        with mock.patch.object(task_context, "inventory", side_effect=replace):
            scan = advice.inspect(self.project, [target])
        self.assertEqual(scan["rows"], {})
        self.assertIn(target, scan["unavailable"])
        # A later stable observation recovers without a grant or cached override.
        self.assertIn(target, advice.inspect(self.project, [target])["rows"])

    def test_symlinked_worktree_and_secret_paths_stay_excluded(self):
        prefix = self.worktree()
        actual = self.project / prefix
        moved = self.home / "moved"
        actual.rename(moved)
        actual.symlink_to(moved, target_is_directory=True)
        target = self.target(prefix + "/page.py")
        self.assertEqual(advice.inspect(self.project, [target])["rows"], {})
        for directory in ("secrets", "node_modules", "build", ".ai-workspace", ".git"):
            self.target(prefix + "/" + directory + "/hidden.py")
            self.assertEqual(advice.targets(self.payload, self.project), [])

    def test_git_environment_redirect_is_not_scope_evidence(self):
        target = self.target(self.worktree() + "/page.py")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.project / ".git")}):
            self.assertEqual(advice.inspect(self.project, [target])["rows"], {})

    def test_symlinked_git_file_is_not_registration_evidence(self):
        prefix = self.worktree()
        link = self.project / prefix / ".git"
        saved = link.with_name(".git.saved")
        link.rename(saved)
        link.symlink_to(saved)
        target = self.target(prefix + "/page.py")
        self.assertEqual(advice.inspect(self.project, [target])["rows"], {})

    def test_one_tree_never_reads_sibling_or_linked_source(self):
        prefix, other = self.worktree(), self.worktree("other")
        self.write(prefix + "/src/package.json", '{"name":"child"}')
        self.write(prefix + "/src/shared.py", BODY)
        self.write(prefix + "/secrets/hidden.py", BODY)
        (self.project / prefix / "linked.py").symlink_to(self.project / other / "shared.py")
        target = self.target(prefix + "/page.py")
        scan = advice.inspect(self.project, [target])
        self.assertEqual(set(scan["rows"]), {target, prefix + "/shared.py"})

    def test_cross_worktree_import_does_not_activate_its_target(self):
        prefix, other = self.worktree(), self.worktree("other")
        self.write(other + "/foreign.mjs", ESM_BODY)
        target = self.target(prefix + "/page.mjs")
        self.write(target, "import {normalize} from '../other/foreign.mjs';\nnormalize(['x']);\n")
        scan = advice.inspect(self.project, [target])
        self.assertNotIn(other + "/foreign.mjs", scan["rows"])

    def test_unselected_worktree_is_not_discovered(self):
        prefix = self.worktree()
        self.write("page.py", "normalize(['x'])\n")
        scan = advice.inspect(self.project, ["page.py"])
        self.assertNotIn(prefix + "/shared.py", scan["rows"])
        self.assertNotIn(prefix, self.observe("UserPromptSubmit", prompt="实现 normalize 的调用"))

    def test_nearer_invalid_marker_never_borrows_worktree_root(self):
        prefix = self.worktree()
        self.write(prefix + "/apps/web/package.json", "{invalid")
        target = self.target(prefix + "/apps/web/src/page.py")
        self.write(target, "normalize(['x'])\n")
        self.assertEqual(advice.inspect(self.project, [target])["rows"], {})

    def test_registration_removed_during_scan_drops_claim(self):
        prefix = self.worktree()
        target = self.target(prefix + "/page.py")
        original = task_context.inventory
        def remove(*args, **kwargs):
            result = original(*args, **kwargs)
            link = self.project / prefix / ".git"
            if link.exists():
                link.rename(link.with_name(".git.saved"))
            return result
        with mock.patch.object(task_context, "inventory", side_effect=remove):
            scan = advice.inspect(self.project, [target])
        self.assertEqual(scan["rows"], {})
        self.assertIn(target, scan["unavailable"])

    def test_post_rechecks_membership_and_keeps_previous_pair_unconfirmed(self):
        prefix = self.worktree()
        target = self.target(prefix + "/page.py")
        self.observe("PreToolUse")
        self.write(target, BODY.replace("normalize", "page"))
        self.assertIn("重复候选", self.observe("PostToolUse"))
        self.payload["call_id"] = "next"
        self.observe("PreToolUse")
        link = self.project / prefix / ".git"
        link.rename(link.with_name(".git.saved"))
        text = self.observe("PostToolUse")
        self.assertNotIn("未再检出", text)
        self.assertIn("未确认", text)
        self.assertEqual(len(self.state()["findings"]), 1)

    def test_session_and_target_mismatch_do_not_consume_pre(self):
        prefix, other = self.worktree(), self.worktree("other")
        self.target(prefix + "/page.py")
        self.assertIn(prefix + "/shared.py", self.observe("PreToolUse"))
        self.assertEqual(self.observe("PostToolUse", session_id="different"), "")
        changed = {"command": "*** Begin Patch\n*** Update File: " + other + "/page.py\n*** End Patch"}
        self.assertEqual(self.observe("PostToolUse", tool_input=changed), "")


class EntryCases(Project):
    def test_real_hook_scripts_pre_write_post_and_consumer(self):
        prefix = self.worktree()
        for host in ("codex", "claude"):
            self.payload.update(client=host, session_id=host, call_id=host)
            self.target(prefix + "/page.py", absolute=host == "claude")
            if host == "claude":
                self.payload.update(tool_name="Write", tool_input={
                    "file_path": str(self.project / prefix / "page.py"), "content": "normalize(['x'])"})
            for event, stem in (("PreToolUse", "pre-tool-use"), ("PostToolUse", "post-tool-use")):
                script = ROOT / ("integrations/codex/plugins/sulde/scripts/" + stem + ".py")
                command = [sys.executable, "-B", str(script)] if host == "codex" else [
                    sys.executable, "-B", str(ROOT / "hooks/run_hook.py"), stem.replace("-", "_") + ".py"]
                result = subprocess.run(command, input=json.dumps({**self.payload, "hook_event_name": event}),
                                        text=True, encoding='utf-8', errors='replace', capture_output=True, env=self.env, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                value = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(set(value), {"hookEventName", "additionalContext"})
                self.assertEqual(value["hookEventName"], event)
                if event == "PreToolUse":
                    self.assertIn(prefix + "/shared.py", value["additionalContext"])
                    self.write(prefix + "/page.py", BODY.replace("normalize", "page"))
                else:
                    self.assertIn("重复候选", value["additionalContext"])
            probe = subprocess.run([sys.executable, "-B", "-c", "from page import page; assert page([' X ']) == ['x']"],
                                   cwd=self.project / prefix, capture_output=True, env=self.env)
            self.assertEqual(probe.returncode, 0, probe.stderr)


if __name__ == "__main__":
    unittest.main()
