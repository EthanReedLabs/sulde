"""Same baseline/candidate assertions on real syntax and temporary source files."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_reuse_relevance import Fixture, ROOT, advice
import reuse_languages
import requirement_evidence


class Project(Fixture):
    def setUp(self):
        super().setUp()
        # This acceptance needs actual parsers; absence must not become a skip.
        reuse_languages._grammar(".tsx")
        self.target = "src/page.tsx"
        self.payload["tool_input"] = {"command":
            "*** Begin Patch\n*** Update File: src/page.tsx\n@@\n+// edit\n*** End Patch"}

    def refs(self, text, **kwargs):
        self.write(self.target, text)
        return advice.candidates(advice.inspect(self.project, [self.target]), [self.target], **kwargs)

    def paths(self, text, **kwargs):
        return [ref["path"] for ref in self.refs(text, **kwargs)]


class NormalControls(Project):
    def test_named_import_and_capitalized_component(self):
        self.write("src/store.mjs", "export function save(value) { return value; }")
        self.write("src/Widget.tsx", "export function Widget() { return <div/>; }")
        self.assertEqual(set(self.paths("import {save} from './store.mjs'; "
                         "import {Widget} from './Widget.tsx'; save(1); const view = <Widget/>;")),
                         {"src/store.mjs", "src/Widget.tsx"})

    def test_plain_script_reference_and_explicit_nested_search(self):
        self.write("src/legacy.js", "function main() { return 1; }")
        self.assertEqual(self.paths("main();"), ["src/legacy.js"])
        self.write("src/local.tsx", "export function Screen() { function privateRead() {} return <div/>; }")
        self.assertEqual(self.paths("const view = <div/>;", hints="privateRead"), ["src/local.tsx"])


class OwnershipCases(Project):
    def test_intrinsic_tag_is_not_an_exported_function_reference(self):
        self.write("src/other.mjs", "export function main() {}")
        self.assertEqual(self.paths("export function Page() { return <main/>; }"), [])
        self.assertEqual(self.paths("import {main} from './other.mjs'; main();"), ["src/other.mjs"])

    def test_local_call_does_not_borrow_other_module_export(self):
        self.write("src/other.mjs", "export function read() {}")
        for source in ("function Page() { function read() {} read(); }",
                       "function Page(read: () => void) { read(); }",
                       "const Page = (read: () => void) => read();",
                       "function Page({read}) { read(); }",
                       "try { work(); } catch (read) { read(); }"):
            with self.subTest(source=source):
                self.assertEqual(self.paths(source), [])

    def test_nested_methods_and_module_private_definitions_are_not_automatic(self):
        self.write("src/other.tsx", "function read() {} export function Screen() { "
                   "const go = () => 1; function back() {} return <main/>; }")
        self.write("src/receiver.js", "export class Store { save() {} }")
        self.assertEqual(self.paths("read(); go(); back(); save();"), [])

    def test_named_export_alias_maps_to_source_definition(self):
        self.write("src/z-store.mjs", "function internal(value) { return value; }\nexport {internal as save};")
        refs = self.refs("import {save as persist} from './z-store.mjs'; persist(1);")
        self.assertEqual([r["path"] for r in refs], ["src/z-store.mjs"])
        self.assertEqual(refs[0]["line"], 1)
        self.assertIn("静态导入", refs[0]["reason"])
        self.assertEqual(self.paths("const value=1;", hints="save"), ["src/z-store.mjs"])

    def test_exact_import_owns_name_and_outranks_alphabetic_decoys(self):
        for index in range(6):
            self.write(f"src/a{index}.mjs", "export function save() {}")
        self.write("src/z-store.mjs", "export function save() {}")
        self.assertEqual(self.paths("import {save} from './z-store.mjs'; save();"), ["src/z-store.mjs"])

    def test_submitted_names_do_not_reintroduce_existing_bound_references(self):
        self.write("src/a-decoy.mjs", "export function save() {} export function read() {}")
        self.write("src/store.mjs", "export function save() {}")
        self.assertEqual(self.paths("import {save} from './store.mjs'; "
                         "function Page() { const read=()=>1; save(read()); }",
                         submitted={self.target: "save(read());"}), ["src/store.mjs"])

    def test_submitted_tags_and_aliases_keep_their_roles(self):
        self.write("src/a-decoy.mjs", "export function main() {} export function save() {}")
        self.write("src/store.mjs", "export function save() {}")
        self.write("src/Widget.tsx", "export function Widget() { return <div/>; }")
        source = "export function Page() { return <main/>; }"
        for fragment in ("return <main/>;", "return <main"):
            with self.subTest(fragment=fragment):
                self.assertEqual(self.paths(source, submitted={self.target: fragment}), [])
        self.assertEqual(self.paths(source, submitted={self.target:
                         "import {save as persist} from './store.mjs'; persist();"}), ["src/store.mjs"])
        self.assertEqual(self.paths(source, submitted={self.target: "const view = <Widget/>;"}), ["src/Widget.tsx"])

    def test_new_file_can_use_submitted_exact_import_without_disk_facts(self):
        self.write("src/a-decoy.mjs", "export function save() {}")
        self.write("src/store.mjs", "function internal() {} export {internal as save};")
        refs = advice.candidates(advice.inspect(self.project, [self.target]), [self.target],
            submitted={self.target: "import {save as persist} from './store.mjs'; persist();"})
        self.assertEqual([r["path"] for r in refs], ["src/store.mjs"])
        self.assertIn("待提交", refs[0]["reason"])
        self.assertFalse((self.project / self.target).exists())

    def test_namespace_and_default_imports(self):
        self.write("src/a-decoy.mjs", "export function read() {}")
        self.write("src/store.mjs", "export function read() {}")
        self.assertEqual(self.paths("import * as api from './store.mjs'; api.read();"), ["src/store.mjs"])
        self.write("src/Widget.tsx", "export default () => <div/>;")
        self.assertEqual(self.paths("import Screen from './Widget.tsx'; const v = <Screen/>;"), ["src/Widget.tsx"])
        self.write("src/Widget.tsx", "export function Widget() { return <div/>; }")
        self.assertEqual(self.paths("import * as ui from './Widget.tsx'; const v = <ui.Widget/>;"), ["src/Widget.tsx"])

    def test_shadowed_import_is_local_but_other_use_remains_bound(self):
        self.write("src/store.mjs", "export function read() {}")
        statement = "import {read} from './store.mjs'; "
        self.assertEqual(self.paths(statement + "function Page(read) { read(); }"), [])
        self.assertEqual(self.paths(statement + "function Page(read) { read(); } read();"), ["src/store.mjs"])

    def test_loop_bindings_do_not_borrow_import_and_var_is_function_scoped(self):
        self.write("src/store.mjs", "export function read() {}")
        statement = "import {read} from './store.mjs'; "
        for loop in ("for (const read of items) { read(); }", "for (let read in items) { read(); }",
                     "for (const {read} of items) { read(); }",
                     "function page() { for (var read of items) {} read(); }"):
            with self.subTest(loop=loop):
                self.assertEqual(self.paths(statement + loop), [])
                self.assertEqual(self.paths(statement + loop + "read();"), ["src/store.mjs"])

    def test_named_class_expression_has_its_own_name_binding(self):
        self.write("src/store.mjs", "export class Read {}")
        statement = "import {Read} from './store.mjs'; "
        local = "const Widget = class Read { method() { return new Read(); } };"
        self.assertEqual(self.paths(statement + local), [])
        self.assertEqual(self.paths(statement + local + "new Read();"), ["src/store.mjs"])

    def test_unresolved_import_does_not_substitute_another_definition(self):
        self.write("src/other.mjs", "export function read() {}")
        for source in ("./missing.mjs", "pkg", "@alias/store", "./other"):
            with self.subTest(source=source):
                self.assertEqual(self.paths(f"import {{read}} from '{source}'; read();"), [])

    def test_missing_export_and_reexport_do_not_claim_direct_definition(self):
        self.write("src/private.mjs", "function read() {}")
        self.write("src/barrel.mjs", "export {read} from './private.mjs';")
        for module in ("private", "barrel"):
            with self.subTest(module=module):
                self.assertEqual(self.paths(f"import {{read}} from './{module}.mjs'; read();"), [])

    def test_read_failure_keeps_import_unknown_and_does_not_replace_it(self):
        self.write("src/store.mjs", "export function read() {}")
        self.write("src/other.mjs", "export function read() {}")
        original = requirement_evidence.read_bytes
        def unreadable(root, path, *args, **kwargs):
            if path == "src/store.mjs":
                raise PermissionError("injected read failure")
            return original(root, path, *args, **kwargs)
        with mock.patch.object(requirement_evidence, "read_bytes", side_effect=unreadable):
            self.assertEqual(self.paths("import {read} from './store.mjs'; read();"), [])
        self.assertEqual(self.paths("import {read} from './store.mjs'; read();"), ["src/store.mjs"])

    def test_fallback_is_not_relabelled_as_syntax_binding(self):
        self.write("src/store.mjs", "export function read() {}")
        with mock.patch.object(reuse_languages, "_grammar", side_effect=ImportError("injected")):
            refs = self.refs("import {read} from './store.mjs'; read();")
        self.assertTrue(refs)
        self.assertTrue(all(r["analysis"].startswith("lexical:") for r in refs))
        self.assertTrue(all("静态导入" not in r["reason"] for r in refs))


class EntryCases(Project):
    def test_actual_pre_hook_entries_keep_only_related_definitions(self):
        self.write("src/store.mjs", "export function save(value) { return value; }")
        self.write("src/a-decoy.tsx", "export function save() {} export function main() {} "
                   "export function Other() { const save = () => 1; "
                   "const main = () => 2; return <div/>; }")
        self.write(self.target, "import {save as persist} from './store.mjs'; "
                   "export function Page() { persist(1); return <main/>; }")
        self.payload["tool_input"] = {"command": "*** Begin Patch\n*** Update File: src/page.tsx\n@@\n"
            "+import {save as persist} from './store.mjs';\n+persist(1);\n+return <main/>;\n*** End Patch"}
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                script = ROOT / ("integrations/codex/plugins/sulde/scripts/pre-tool-use.py" if host == "codex"
                                 else "hooks/pre_tool_use.py")
                result = subprocess.run([sys.executable, "-B", str(script)],
                    input=json.dumps({**self.payload, "client": host}), env=self.env,
                    text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(set(output), {"hookEventName", "additionalContext"})
                context = output["additionalContext"]
                self.assertIn('"src/store.mjs":', context)
                self.assertNotIn('"src/a-decoy.tsx":', context)
                self.assertIn("静态导入", context)
                self.assertNotIn("permissionDecision", result.stdout)


if __name__ == "__main__":
    unittest.main()
