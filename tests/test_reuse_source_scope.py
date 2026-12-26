"""Same observable assertions on baseline/candidate; only temporary projects."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_reuse_relevance import Fixture, ROOT, advice, cache
import requirement_evidence
import task_context

BODY = '''function normalize(values) {
  const result = [];
  for (const value of values) {
    if (value !== null) result.push(String(value).trim().toLowerCase());
  }
  if (!result.length) return [];
  return result;
}
'''
ESM_BODY = "export " + BODY  # A module-private function is not an importable API.
PREFIX = ".ai-workspace/prototype/work/v1"


class Project(Fixture):
    def setup_source(self, prefix="", suffix="js"):
        base = prefix + "/" if prefix else ""
        self.shared = base + "src/shared." + suffix
        self.target = base + "src/page." + suffix
        self.write(base + "package.json", '{"name":"sample","private":true}')
        self.write(self.shared, ESM_BODY if suffix == "mjs" else BODY)
        self.write(self.target, "function page(values) { return normalize(values); }\n")
        self.payload["tool_input"] = "*** Update File: " + self.target + "\n+normalize(values);"

    def state(self):
        return cache.load(cache.key(self.payload, self.project))[0]


class NormalControls(Project):
    def test_ordinary_js_reference_and_post_readback(self):
        self.setup_source()
        self.assertIn('"' + self.shared + '":', self.observe("PreToolUse"))
        self.write(self.target, BODY.replace("normalize", "page"))
        self.assertIn("重复候选", self.observe("PostToolUse"))

    def test_hidden_data_is_not_discovered_from_ordinary_task(self):
        self.setup_source(PREFIX)
        self.write("app.js", "function app(x) { return normalize(x); }")
        scan = advice.inspect(self.project, ["app.js"])
        self.assertNotIn(self.shared, scan["rows"])
        self.assertFalse(task_context.allowed(self.shared))


class Reproductions(Project):
    def test_mjs_and_cjs_use_the_javascript_family(self):
        for suffix in ("mjs", "cjs"):
            with self.subTest(suffix=suffix):
                self.setup_source(suffix=suffix)
                self.payload["call_id"] = suffix
                self.assertIn('"' + self.shared + '":', self.observe("PreToolUse"))
                row = advice._facts(self.shared, BODY.encode())
                self.assertTrue(row["analysis"].startswith("syntax:javascript:"))
                self.write(self.target, BODY.replace("normalize", "page"))
                self.assertIn("重复候选", self.observe("PostToolUse"))

    def test_explicit_edit_discovers_only_the_nested_project(self):
        self.setup_source(PREFIX)
        self.write(".ai-workspace/another/src/shared.js", BODY)
        self.write(".ai-workspace/another/package.json", '{"name":"other"}')
        self.write("elsewhere.js", BODY)
        before = self.observe("PreToolUse")
        self.assertIn('"' + self.shared + '":', before)
        self.assertNotIn("another", before)
        self.assertNotIn("elsewhere.js", before)
        self.write(self.target, BODY.replace("normalize", "page"))
        after = self.observe("PostToolUse")
        self.assertIn("重复候选", after)
        self.assertNotIn("another", after)
        self.assertFalse((self.project / ".git").exists())

    def test_mixed_js_module_extensions_and_prompt_target(self):
        self.setup_source(PREFIX, "mjs")
        self.write(self.shared, ESM_BODY)
        self.target = PREFIX + "/src/page.tsx"
        self.write(self.target, "export function page(values) { return normalize(values); }")
        self.payload["tool_input"] = "*** Update File: " + self.target + "\n+normalize(values);"
        text = self.observe("UserPromptSubmit", prompt="修复 " + self.target)
        self.assertIn('"' + self.shared + '":', text)
        text = self.observe("UserPromptSubmit", prompt="修复 " + self.shared)
        self.assertEqual(text, "")
        self.assertIn(self.shared, advice._prompt_targets("修复 " + self.shared, self.project))
        other_mjs = PREFIX + "/src/page.mjs"
        self.write(other_mjs, "export function otherPage(values) { return normalize(values); }\n")
        mjs_text = self.observe("UserPromptSubmit", prompt="修复 " + other_mjs)
        self.assertIn("任务输入时自动定位", mjs_text)
        self.assertIn('"' + self.shared + '":', mjs_text)
        self.assertIn(other_mjs, advice._prompt_targets("修复 " + other_mjs, self.project))


class ScopeInjections(Project):
    def test_implicit_child_project_never_borrows_parent_ownership(self):
        for marker in ('{"name":"child"}', "{bad"):
            for direct in (False, True):
                with self.subTest(marker=marker, direct=direct):
                    self.setup_source(PREFIX, "mjs")
                    child = PREFIX + "/src/child"
                    foreign = child + "/src/foreign.mjs"
                    self.write(child + "/package.json", marker)
                    self.write(foreign, "export function childOnly(values) { return values; }")
                    statement = "import {childOnly} from './child/src/foreign.mjs';\n" if direct else ""
                    self.write(self.target, statement + "export function page(values) { return childOnly(values); }")
                    self.payload["session_id"] = "implicit-" + str(direct) + marker
                    self.assertNotIn('"' + foreign + '":', self.observe("PreToolUse"))
                    scan = advice.inspect(self.project, [self.target])
                    self.assertNotIn(foreign, scan["rows"])

    def test_import_hints_require_syntax_and_exact_relative_literals(self):
        from reuse_languages import analyze
        source = b'''// import {fake} from './comment.js';
const prose = "import {fake} from './prose.js'";
import {first} from './first.mjs';
export {second} from '../second.js';
const third = require('./third.cjs');
const alias = require('@project/shared');
const dynamic = require(moduleName);
const joined = require('./prefix' + suffix);
const later = import('./lazy.js');
const escaped = require('./escaped\\x2ejs');
'''
        self.assertEqual(analyze("app.cjs", source)["imports"],
                         ["./first.mjs", "../second.js", "./third.cjs"])
        many = "\n".join(f"import {{item{i}}} from './m{i}.mjs';" for i in range(12))
        self.assertEqual(len(analyze("app.mjs", many.encode())["imports"]), 8)

    def test_import_priority_does_not_expand_scope_or_follow_links(self):
        self.setup_source(PREFIX, "mjs")
        imports = ["./shared.mjs", "./secrets/hidden.mjs", "./node_modules/pkg/code.mjs",
                   "../other/src/foreign.mjs", "../../../../outside.mjs", "./linked.mjs"]
        # The other source project is independently explicit, never a reference
        # source for the first project's import hint.
        other = PREFIX + "/other/src/foreign.mjs"
        self.write(PREFIX + "/other/package.json", '{"name":"other"}')
        self.write(other, BODY)
        self.write(PREFIX + "/src/secrets/hidden.mjs", BODY)
        self.write(PREFIX + "/src/node_modules/pkg/code.mjs", BODY)
        self.write("outside.mjs", BODY)
        external = self.home / "linked.mjs"
        external.write_text(BODY)
        (self.project / PREFIX / "src/linked.mjs").symlink_to(external)
        self.write(self.target, "\n".join("import '" + value + "';" for value in imports))
        # Exhausted unrelated discovery isolates one-hop priority; actual parser
        # and no-symlink reader are used, not stub source facts.
        with mock.patch.object(task_context, "inventory", return_value=([], False)):
            scan = advice.inspect(self.project, [self.target, other])
        self.assertEqual(set(scan["rows"]), {self.target, self.shared, other})
        self.assertIn(PREFIX + "/src/linked.mjs", scan["unavailable"])
        self.assertFalse(scan["inventory_complete"])

    def test_import_priority_is_one_hop_and_failed_read_stays_unknown(self):
        self.setup_source(PREFIX, "mjs")
        last = PREFIX + "/src/last.mjs"
        self.write(self.target, "import {normalize} from './shared.mjs';\nnormalize([]);")
        self.write(self.shared, "import './last.mjs';\n" + BODY)
        self.write(last, "export const hidden = 1;")
        with mock.patch.object(task_context, "inventory", return_value=([], False)):
            scan = advice.inspect(self.project, [self.target])
        self.assertEqual(set(scan["rows"]), {self.target, self.shared})
        read = requirement_evidence.read_bytes
        def fail(root, path, *args, **kwargs):
            if path == self.shared:
                raise PermissionError("injected local-module read failure")
            return read(root, path, *args, **kwargs)
        with mock.patch.object(task_context, "inventory", return_value=([], False)), \
                mock.patch.object(requirement_evidence, "read_bytes", side_effect=fail):
            scan = advice.inspect(self.project, [self.target])
        self.assertIn(self.shared, scan["unavailable"])
        self.assertNotIn(self.shared, scan["rows"])
        self.assertEqual(advice.candidates(scan, [self.target]), [])

    def test_explicit_relative_import_precedes_unrelated_inventory(self):
        self.setup_source(PREFIX, "mjs")
        (self.project / self.shared).unlink()
        self.shared = PREFIX + "/src/zz-reader.mjs"
        self.write(self.shared, ESM_BODY)
        self.write(self.target, "import {normalize} from './zz-reader.mjs';\n"
                   "export function page(values) { return normalize(values); }\n")
        for number in range(70):
            self.write(PREFIX + f"/src/a{number:03d}.mjs", f"export function unrelated{number}() {{ return {number}; }}\n")
        self.assertIn('"' + self.shared + '":', self.observe("PreToolUse"))

    def test_outer_scope_does_not_reopen_failed_inner_scope(self):
        self.setup_source(PREFIX)
        outer = self.target
        nested = PREFIX + "/src/inner"
        self.setup_source(nested)
        (self.project / nested / "package.json").write_text("{invalid")
        scan = advice.inspect(self.project, [outer, self.target])
        self.assertIn(outer, scan["rows"])
        self.assertNotIn(self.target, scan["rows"])
        self.assertNotIn(self.shared, scan["rows"])

    def test_nested_explicit_projects_keep_nearest_ownership(self):
        self.setup_source(PREFIX)
        outer = self.target
        self.setup_source(PREFIX + "/src/inner")
        self.write(outer, BODY.replace("normalize", "page"))
        self.write(self.target, BODY.replace("normalize", "page"))
        scan = advice.inspect(self.project, [outer, self.target])
        pairs = advice.overlaps(scan, [outer, self.target])
        self.assertEqual(len(pairs), 2)
        for pair in pairs:
            self.assertEqual(Path(pair["target"]["path"]).parent, Path(pair["existing"]["path"]).parent)

    def test_js_and_mjs_overlap_keeps_same_parser_capability(self):
        self.setup_source(suffix="mjs")
        self.write("src/compat.js", BODY)
        self.observe("PreToolUse")
        self.write(self.target, BODY.replace("normalize", "page"))
        self.assertIn('"src/compat.js":', self.observe("PostToolUse"))

    def test_new_file_uses_submitted_hints_in_its_project(self):
        self.setup_source(PREFIX, "mjs")
        (self.project / self.target).unlink()
        self.payload["tool_input"] = "*** Add File: " + self.target + "\n+normalize(values);"
        self.assertIn('"' + self.shared + '":', self.observe("PreToolUse"))
        self.assertFalse((self.project / self.target).exists())

    def test_invalid_nearest_project_does_not_fall_back_to_parent(self):
        self.setup_source(PREFIX)
        nested = PREFIX + "/src/inner"
        self.setup_source(nested)
        (self.project / nested / "package.json").write_text("{invalid")
        self.assertNotIn('"' + self.shared + '":', self.observe("PreToolUse"))

    def test_non_javascript_project_uses_existing_manifest(self):
        prefix = PREFIX + "/lib"
        self.write(PREFIX + "/pyproject.toml", '[project]\nname = "example"\n')
        shared = prefix + "/shared.py"
        target = prefix + "/page.py"
        self.write(shared, "def normalize(x):\n    return str(x).strip()\n")
        self.write(target, "from shared import normalize\nvalue = normalize('x')\n")
        self.payload["tool_input"] = "*** Update File: " + target + "\n+normalize('x')"
        self.assertIn('"' + shared + '":', self.observe("PreToolUse"))

    def test_identical_bodies_do_not_cross_explicit_nested_projects(self):
        self.setup_source(PREFIX)
        first = self.target
        self.setup_source(".ai-workspace/other")
        second = self.target
        self.write(first, BODY.replace("normalize", "page"))
        self.write(second, BODY.replace("normalize", "page"))
        scan = advice.inspect(self.project, [first, second])
        pairs = advice.overlaps(scan, [first, second])
        self.assertEqual(len(pairs), 2)
        for pair in pairs:
            self.assertEqual(Path(pair["target"]["path"]).parent, Path(pair["existing"]["path"]).parent)

    def test_module_inventory_covers_default_context_too(self):
        from engineering_contract import EvaluationBudget
        import time
        self.setup_source(suffix="mjs")
        self.write("src/compat.cjs", BODY)
        paths, complete = task_context.inventory(self.project, EvaluationBudget(time.monotonic() + 1))
        self.assertTrue(complete)
        self.assertTrue({self.shared, "src/compat.cjs"} <= set(paths))

    def test_missing_empty_or_invalid_manifest_has_no_source_claim(self):
        self.setup_source(PREFIX)
        marker = self.project / PREFIX / "package.json"
        for value in (None, "", "{bad", "[]"):
            with self.subTest(value=value):
                if value is None:
                    marker.unlink()
                else:
                    marker.write_text(value)
                self.payload["call_id"] = "bad-" + str(value)
                self.assertNotIn('"' + self.shared + '":', self.observe("PreToolUse"))

    def test_marker_read_failure_does_not_read_hidden_source(self):
        self.setup_source(PREFIX)
        read = requirement_evidence.read_bytes
        reads = []
        def fail(root, path, *args, **kwargs):
            reads.append(path)
            if path.endswith("package.json"):
                raise PermissionError("injected marker read failure")
            return read(root, path, *args, **kwargs)
        with mock.patch.object(requirement_evidence, "read_bytes", side_effect=fail):
            self.assertNotIn('"' + self.shared + '":', self.observe("PreToolUse"))
        self.assertNotIn(self.shared, reads)

    def test_marker_removed_after_pre_keeps_old_pair_unconfirmed(self):
        self.setup_source(PREFIX)
        self.observe("PreToolUse")
        self.write(self.target, BODY.replace("normalize", "page"))
        self.assertIn("重复候选", self.observe("PostToolUse"))
        self.payload["call_id"] = "next"
        self.observe("PreToolUse")
        (self.project / PREFIX / "package.json").unlink()
        text = self.observe("PostToolUse")
        self.assertNotIn("未再检出", text)
        self.assertEqual(len(self.state()["findings"]), 1)

    def test_cache_secret_and_metadata_paths_stay_excluded(self):
        for child in ("node_modules", "build", "dist", ".git", "secrets", ".venv"):
            with self.subTest(child=child):
                self.setup_source(PREFIX + "/" + child)
                self.assertEqual(self.observe("PreToolUse"), "")
        self.payload["tool_input"] = "*** Add File: .ai-workspace/reports/note.py\n+pass"
        self.assertEqual(self.observe("PreToolUse"), "")

    def test_symlinked_marker_or_source_is_not_read(self):
        self.setup_source(PREFIX)
        marker = self.project / PREFIX / "package.json"
        other = self.home / "external.json"
        other.write_text('{"name":"external"}')
        marker.unlink()
        marker.symlink_to(other)
        self.assertNotIn('"' + self.shared + '":', self.observe("PreToolUse"))
        marker.unlink()
        marker.write_text('{"name":"sample"}')
        shared = self.project / self.shared
        shared.unlink()
        external = self.home / "external.js"
        external.write_text(BODY)
        shared.symlink_to(external)
        self.payload["call_id"] = "source-link"
        self.assertNotIn('"' + self.shared + '":', self.observe("PreToolUse"))

    def test_undeclared_source_container_is_not_activated_by_symbol_prompt(self):
        self.setup_source(PREFIX)
        self.assertNotIn(PREFIX, self.observe("UserPromptSubmit", prompt="实现 normalize 的调用"))

    def test_opaque_wrapper_is_not_executed_or_guessed(self):
        self.setup_source()
        with mock.patch.object(advice, "inspect", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(self.observe("PreToolUse", tool_name="exec", tool_input={
                "code": "await tools.apply_patch(dynamicPatch())"}), "")


class EntryCases(Project):
    def test_nested_module_real_pre_write_post_entries(self):
        self.setup_source(PREFIX, "mjs")
        for codex in (False, True):
            self.payload["session_id"] = "entry-" + str(codex)
            for event, stem in (("PreToolUse", "pre_tool_use"), ("PostToolUse", "post_tool_use")):
                script = ROOT / ("integrations/codex/plugins/sulde/scripts/" + stem.replace("_", "-") + ".py"
                                 if codex else "hooks/" + stem + ".py")
                result = subprocess.run([sys.executable, "-B", str(script)], input=json.dumps(self.payload),
                                        text=True, encoding='utf-8', errors='replace', capture_output=True, env=self.env, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                value = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(set(value), {"hookEventName", "additionalContext"})
                self.assertEqual(value["hookEventName"], event)
                self.assertIn('"' + self.shared + '":', value["additionalContext"])
                if event == "PreToolUse":
                    self.write(self.target, BODY.replace("normalize", "page"))
                else:
                    self.assertIn("重复候选", value["additionalContext"])


if __name__ == "__main__":
    unittest.main()
