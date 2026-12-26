"""Syntax adapters and the same production entry; no model or project execution."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import reuse_advice as advice
import reuse_languages as languages
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.reuse_language_samples import SAMPLES, FUNCTIONS, NEGATIVES, substantial
from tests.test_reuse_relevance import Fixture

PARSERS_PRESENT = all(importlib.util.find_spec("tree_sitter_" + name) for name, _, _ in languages.LANGUAGES.values())
if os.environ.get("SULDE_REQUIRE_REUSE_PARSERS") == "1" and not PARSERS_PRESENT:
    raise RuntimeError("this acceptance run requires the optional syntax parsers")


class ExistingControls(unittest.TestCase):
    def test_direct_script_help_without_pythonpath(self):
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        with tempfile.TemporaryDirectory() as temporary:
            for name in ("languages", "ownership", "patch_input", "python", "source_scope", "worktrees"):
                with self.subTest(script=name):
                    result = subprocess.run(
                        [sys.executable, "-B", str(ROOT / ("tests/test_reuse_" + name + ".py")), "--help"],
                        cwd=temporary, env=environment, capture_output=True,
                        text=True, encoding="utf-8", errors="replace", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("usage:", result.stdout)

    def test_existing_declarations(self):
        for path, text, expected in (
            ("shared.py", "def clean(value):\n    return value\n", "clean"),
            ("Base.java", "class Base {}\n", "Base"),
            ("shared.kt", "fun clean(value: String) = value\n", "clean"),
            ("shared.swift", "func clean(_ value: String) -> String { return value }\n", "clean"),
            ("shared.js", "function clean(value) { return value; }\n", "clean"),
        ):
            with self.subTest(path=path):
                self.assertIn(expected, dict(advice._facts(path, text.encode())["definitions"]))


@unittest.skipUnless(PARSERS_PRESENT, "optional reuse syntax parsers not installed")
class LanguageCases(unittest.TestCase):
    def test_member_definitions_for_each_language(self):
        for suffix, (name, text) in SAMPLES.items():
            with self.subTest(language=suffix):
                self.assertIn(name, dict(advice._facts("app." + suffix, text.encode())["definitions"]))

    def test_common_function_forms(self):
        for suffix, text in FUNCTIONS.items():
            with self.subTest(language=suffix):
                expected = "Normalize" if suffix in {"jsx", "tsx"} else "normalize"
                self.assertIn(expected, dict(advice._facts("util." + suffix, text.encode())["definitions"]))

    def test_syntax_references_include_relationship_types(self):
        for suffix, (_, text) in SAMPLES.items():
            with self.subTest(language=suffix):
                refs = advice._facts("app." + suffix, text.encode())["references"]
                self.assertIn("Helper", refs)
                self.assertIn("Base", refs)
                self.assertIn("Run" if suffix == "go" else "run", refs)

    def test_relationship_kinds_are_evidence_not_inheritance_assumption(self):
        for suffix, (_, text) in SAMPLES.items():
            with self.subTest(language=suffix):
                row = advice._facts("app." + suffix, text.encode())
                self.assertTrue(row["analysis"].startswith("syntax:"))
                relations = {(r["kind"], r["target"]) for r in row["relations"]}
                self.assertIn(("embeds" if suffix == "go" else "implements" if suffix == "rs" else "heritage", "Base"), relations)
                self.assertIn(("member_type", "Helper"), relations)

    def test_value_bindings_comments_and_strings_are_not_references(self):
        for suffix, text in NEGATIVES.items():
            with self.subTest(language=suffix):
                row = advice._facts("app." + suffix, text.encode())
                self.assertTrue(row["analysis"].startswith("syntax:"))
                self.assertFalse({"Helper", "Ghost", "Base", "normalize"} & row["references"])
                self.assertNotIn("Ghost", dict(row["definitions"]))
                self.assertEqual(row["chunks"], {})

    def test_member_declaration_type_excludes_initializer_type_arguments(self):
        sources = {
            "kt": "class Repo {\n    val helper: Helper = Factory<Other>().create()\n}\n",
            "swift": "class Repo {\n    var helper: Helper = Factory<Other>().create()\n}\n",
            "dart": "class Repo {\n    Helper helper = Factory<Other>().create();\n}\n",
        }
        for suffix, source in sources.items():
            with self.subTest(language=suffix):
                row = advice._facts("app." + suffix, source.encode())
                self.assertEqual({r["target"] for r in row["relations"] if r["kind"] == "member_type"}, {"Helper"})
                self.assertIn("Other", row["references"])  # still a real syntax type reference

    def test_dynamic_member_constructor_key_is_not_a_type_or_call(self):
        for suffix in ("js", "ts"):
            with self.subTest(language=suffix):
                bad = advice._facts("app." + suffix, b"const Ghost = 'helper'; class App { helper = new registry[Ghost](); }")
                self.assertNotIn("Ghost", bad["references"])
                self.assertNotIn("Ghost", {r["target"] for r in bad["relations"]})
                good = advice._facts("app." + suffix, b"class App { helper = new Helper(); }")
                self.assertIn("Helper", good["references"])
                self.assertIn(("member_type", "Helper"), {(r["kind"], r["target"]) for r in good["relations"]})

    def test_complete_function_overlap_preserves_operations_and_literals(self):
        for suffix in SAMPLES:
            with self.subTest(language=suffix):
                text = substantial(suffix)
                original = advice._facts("shared." + suffix, text.encode())
                renamed = advice._facts("app." + suffix, text.replace("normalize", "render").encode())
                changed = advice._facts("app." + suffix, text.replace("marker7", "different").encode())
                self.assertTrue(original["chunks"])
                self.assertEqual(original["chunks"], renamed["chunks"])
                self.assertFalse(original["chunks"].keys() & changed["chunks"].keys())

    def test_dynamic_index_is_not_a_callee_and_template_expression_is(self):
        row = advice._facts("app.ts", b'const x = registry[Helper](value); const y = `text ${clean(value)}`;')
        self.assertNotIn("Helper", row["references"])
        self.assertIn("clean", row["references"])

    def test_malformed_source_is_unavailable_not_empty_success(self):
        for suffix in languages.LANGUAGES:
            with self.subTest(language=suffix), self.assertRaises(SyntaxError):
                advice._facts("app" + suffix, b'class { function ( }')

    def test_deadline_and_timeout_have_no_success_facts(self):
        with self.assertRaises(TimeoutError):
            languages.analyze("app.java", SAMPLES["java"][1].encode(), deadline=time.monotonic() - 1)
        Parser, grammar = languages._grammar(".java")
        parser = mock.Mock()
        parser.parse.return_value = None
        with mock.patch.object(languages, "_grammar", return_value=(mock.Mock(return_value=parser), grammar)):
            with self.assertRaises(SyntaxError):
                advice._facts("app.java", SAMPLES["java"][1].encode())
        # A timed-out parser is not reused for this independent normal input.
        self.assertIn("normalize", dict(advice._facts("app.java", SAMPLES["java"][1].encode())["definitions"]))


class CapabilityInjections(unittest.TestCase):
    def test_automatic_names_do_not_cross_unrelated_languages_but_explicit_search_can(self):
        rows = {path: advice._facts(path, text) for path, text in {
            "app.py": b'from helper import AuthCoordinator\nAuthCoordinator()\n',
            "helper.py": b'class AuthCoordinator: pass\n',
            "other.java": b'class AuthCoordinator {}\n',
        }.items()}
        scan = {"rows": rows}
        self.assertEqual([r["path"] for r in advice.candidates(scan, ["app.py"])], ["helper.py"])
        self.assertEqual({r["path"] for r in advice.candidates(scan, ["app.py"], hints="AuthCoordinator")},
                         {"helper.py", "other.java"})

    def test_missing_parser_is_explicit_lexical_fallback(self):
        with mock.patch.object(languages, "_grammar", side_effect=ImportError("missing")):
            row = advice._facts("shared.java", b'class Base {}')
        self.assertEqual(row["analysis"], "lexical:parser_unavailable")
        self.assertIn("Base", dict(row["definitions"]))
        self.assertIn("降级", advice._coverage({"rows": {"shared.java": row}}))

    def test_version_drift_is_not_silently_treated_as_pinned_syntax(self):
        languages._grammar.cache_clear()
        self.addCleanup(languages._grammar.cache_clear)
        with mock.patch.object(languages.metadata, "version", return_value="999"):
            row = advice._facts("shared.java", b'class Base {}')
        self.assertEqual(row["analysis"], "lexical:version_mismatch")

    def test_capability_change_cannot_retire_previous_findings(self):
        pair = {"target": {"path": "page.java", "analysis": "syntax:java:0.23.5:v1"},
                "existing": {"path": "base.java", "analysis": "syntax:java:0.23.5:v1"}}
        rows = {p["path"]: {"analysis": p["analysis"]} for p in pair.values()}
        self.assertTrue(advice._read_pair(pair, {"rows": rows}))
        rows["page.java"]["analysis"] = "lexical:parser_unavailable"
        self.assertFalse(advice._read_pair(pair, {"rows": rows}))
        pair["target"].pop("analysis")
        self.assertFalse(advice._read_pair(pair, {"rows": rows}))

    def test_unscanned_language_is_not_claimed_supported(self):
        self.assertNotIn(".cs", advice.CODE)
        self.assertEqual(languages.analyze("app.cs", b'class Base {}')["analysis"], "lexical:unsupported_language")

    def test_read_only_tool_does_not_load_or_scan_parser(self):
        with mock.patch.object(languages, "_grammar", side_effect=AssertionError("loaded")):
            self.assertEqual(advice.optional_context("PreToolUse", {"cwd": "/private/tmp", "tool_name": "exec_command",
                             "tool_input": {"cmd": "git status"}, "session_id": "test", "client": "codex"}), "")


@unittest.skipUnless(PARSERS_PRESENT, "optional reuse syntax parsers not installed")
class EntryCases(Fixture):
    def entry(self, event, payload, codex=False, *, no_site=False):
        stem = {"PreToolUse": "pre_tool_use", "PostToolUse": "post_tool_use", "UserPromptSubmit": "user_prompt_submit"}[event]
        script = ROOT / ("integrations/codex/plugins/sulde/scripts/" + stem.replace("_", "-") + ".py" if codex
                         else "hooks/" + stem + ".py")
        env = dict(self.env)
        python = sys.executable
        if no_site:
            env.pop("PYTHONPATH", None)
            # -S is not inherited by the adapter's child Python. An empty venv
            # proves missing dependencies across both real process boundaries.
            empty = self.home / "no-parsers"
            if not empty.exists():
                subprocess.run([sys.executable, "-B", "-m", "venv", "--without-pip", str(empty)],
                               check=True, capture_output=True, env=env, timeout=15)
            python = str(empty / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
        run = subprocess.run([python, "-B", str(script)],
                             input=json.dumps(payload), text=True, encoding='utf-8', errors='replace', capture_output=True, env=env, timeout=8)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("permissionDecision", run.stdout)
        return json.loads(run.stdout)["hookSpecificOutput"]["additionalContext"] if run.stdout.strip() else ""

    def test_nine_languages_shared_and_codex_actual_pre_post(self):
        for suffix in SAMPLES:
            for codex in (False, True):
                with self.subTest(language=suffix, codex=codex):
                    source = substantial(suffix)
                    shared = f"{suffix}/lib/shared.{suffix}"
                    target = f"{suffix}/app.{suffix}"
                    self.write(shared, source)
                    focus = ("def render(value):\n    return normalize(value)\n" if suffix == "py" else
                             FUNCTIONS[suffix].replace("normalize", "render").replace("clean", "normalize"))
                    self.write(target, focus)
                    payload = {**self.payload, "session_id": f"{suffix}-{codex}",
                               "tool_input": f"*** Update File: {target}\n+// later edit"}
                    before = self.entry("PreToolUse", payload, codex)
                    self.assertIn('"' + shared + '":', before)
                    self.assertIn("语法位置", before)
                    self.write(target, source.replace("normalize", "render"))
                    after = self.entry("PostToolUse", payload, codex)
                    self.assertIn("重复候选", after)
                    self.assertIn('"' + target + '":', after)

    def test_real_missing_dependency_preserves_syntax_findings(self):
        source = substantial("java")
        self.write("lib/shared.java", source)
        self.write("app.java", source)
        payload = {**self.payload, "tool_input": "*** Update File: app.java\n+// edit"}
        self.entry("PreToolUse", payload)
        self.assertIn("重复候选", self.entry("PostToolUse", payload))
        self.write("app.java", "class App {}\n")
        payload["call_id"] = "degraded"
        before = self.entry("PreToolUse", payload, no_site=True)
        self.assertIn("parser_unavailable", before)
        after = self.entry("PostToolUse", payload, no_site=True)
        self.assertIn("此前候选保持未确认", after)
        self.assertNotIn("未再检出", after)
        import reuse_cache
        state, _ = reuse_cache.load(reuse_cache.key(payload, self.project))
        self.assertTrue(state["findings"])
        # The normal, restored capability can now compare and retire the pair.
        payload["call_id"] = "restored"
        self.entry("PreToolUse", payload)
        self.assertIn("未再检出", self.entry("PostToolUse", payload))

    def test_invalid_side_and_unrelated_file_do_not_fake_completion(self):
        source = substantial("ts")
        self.write("lib/shared.ts", source)
        self.write("app.ts", source)
        payload = {**self.payload, "tool_input": "*** Update File: app.ts\n+// edit"}
        self.entry("PreToolUse", payload)
        self.assertIn("重复候选", self.entry("PostToolUse", payload))
        self.write("app.ts", "export const = { broken(")
        payload["call_id"] = "invalid"
        self.entry("PreToolUse", payload)
        after = self.entry("PostToolUse", payload)
        self.assertIn("此前候选保持未确认", after)
        self.assertNotIn("未再检出", after)

    def test_prompt_surfaces_missing_parser_without_prior_cache(self):
        self.write("lib/shared.java", "class Base {}\n")
        payload = {**self.payload, "prompt": "修复 `Base`"}
        text = self.entry("UserPromptSubmit", payload, codex=True, no_site=True)
        self.assertIn("parser_unavailable", text)
        self.assertIn('"lib/shared.java":', text)

    def test_mixed_patch_retains_symbol_target_language(self):
        self.write("app.py", "def app():\n    return 0\n")
        self.write("App.java", "class App {}\n")
        self.write("ghost.py", "class Ghost: pass\n")
        self.write("Ghost.java", "class Ghost {}\n")
        patch = "*** Begin Patch\n*** Update File: app.py\n@@\n-    return 0\n+    return 1\n*** Update File: App.java\n@@\n-class App {}\n+class App { Ghost value; }\n*** End Patch"
        payload = {**self.payload, "tool_input": patch}
        observed = self.entry("PreToolUse", payload, codex=True)
        self.assertIn('"Ghost.java":', observed)
        self.assertNotIn('"ghost.py":', observed)
        # Matching Python additions still give their own legitimate hint.
        payload.update(call_id="matched", tool_input=patch.replace("+    return 1", "+    return Ghost()"))
        self.assertIn('"ghost.py":', self.entry("PreToolUse", payload, codex=True))

    def test_dynamic_member_key_never_enters_actual_hint(self):
        self.write("ghost.js", "class Ghost {}\n")
        self.write("Helper.js", "class Helper {}\n")
        self.write("app.js", "const Ghost = 'helper'; class App { helper = new registry[Ghost](); }")
        payload = {**self.payload, "tool_input": "*** Update File: app.js\n+// edit"}
        self.assertNotIn('"ghost.js":', self.entry("PreToolUse", payload, codex=True))
        self.write("app.js", "class App { helper = new Helper(); }")
        payload["call_id"] = "static"
        self.assertIn('"Helper.js":', self.entry("PreToolUse", payload, codex=True))


if __name__ == "__main__":
    unittest.main()
