"""Synthetic natural-shape controls, identical on frozen and candidate source."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from unittest import mock
import unittest

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_reuse_relevance import Fixture, ROOT, advice
import requirement_evidence


def setUpModule():
    sources = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
               for name in ("scripts/kb/reuse_advice.py", "scripts/kb/reuse_python.py")
               if (ROOT / name).exists()}
    print(json.dumps({"source_sha256": sources,
                      "test_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}))


class Project(Fixture):
    target = "app/tests/test_account.py"

    def paths(self, source, *, submitted=None, hints=""):
        self.write(self.target, source)
        scan = advice.inspect(self.project, [self.target])
        return [r["path"] for r in advice.candidates(
            scan, [self.target], submitted={self.target: submitted} if submitted else None, hints=hints)]

    def sources(self):
        self.write("app/config.py", "class Settings: pass\ndef get_settings(): return Settings()\n")
        self.write("app/admin_cli.py", "def main(): return 1\n")
        self.write("app/worker.py", "def main(): return 2\n")
        self.write("app/transport.py", "class Replay:\n    def create(self): return 3\n")


class NormalControls(Project):
    def test_direct_import_without_decoys(self):
        self.write("app/config.py", "class Settings: pass\ndef get_settings(): return Settings()\n")
        self.assertEqual(self.paths("from app.config import Settings, get_settings\nx = get_settings()\n"),
                         ["app/config.py"])

    def test_unbound_top_level_and_explicit_method_search(self):
        self.write("app/helper.py", "def normalize(value): return value\n")
        self.assertEqual(self.paths("normalize(value)\n"), ["app/helper.py"])
        self.write("app/transport.py", "class Replay:\n    def create(self): return 3\n")
        self.assertEqual(self.paths("x = 1\n", hints="`create`"), ["app/transport.py"])

    def test_function_fingerprints_remain_compatible(self):
        source = "def clean(values):\n    result = []\n    for value in values:\n        if value:\n            result.append(str(value).strip())\n    if not result:\n        raise ValueError('empty')\n    return result\n"
        a = advice._facts("a.py", source.encode())
        b = advice._facts("b.py", source.replace("def clean", "def normalize").encode())
        self.assertTrue(a["chunks"])
        self.assertEqual(set(a["chunks"]), set(b["chunks"]))

    def test_same_directory_script_import_and_indented_fragment(self):
        self.write("app/tests/helper.py", "def normalize(value): return value\n")
        self.assertEqual(self.paths("from helper import normalize\nnormalize(value)\n"),
                         ["app/tests/helper.py"])
        self.assertEqual(self.paths("value = 1\n", submitted="    return normalize(value)"),
                         ["app/tests/helper.py"])


class OwnershipCases(Project):
    def test_natural_shape_keeps_dependency_not_module_or_receiver_names(self):
        self.sources()
        self.assertEqual(self.paths("from app import main\nfrom app.config import Settings, get_settings\n"
            "main.app.dependencies[get_settings] = Settings()\nrepos.users.create(name='sample')\n"),
            ["app/config.py"])

    def test_exact_import_outranks_same_name_decoys_and_keeps_main_create(self):
        self.write("app/config.py", "def main(): return 1\ndef create(): return 2\n")
        for i in range(5):
            self.write(f"app/a{i}.py", "def main(): return 9\ndef create(): return 9\n")
        self.assertEqual(self.paths("from app.config import main as run, create\nrun(); create()\n"),
                         ["app/config.py"])

    def test_nested_definitions_are_not_free_symbols(self):
        self.write("app/helper.py", "def outer():\n    def create(): pass\n    return create\n")
        self.write("app/transport.py", "class Replay:\n    def create(self): pass\n")
        self.assertEqual(self.paths("create()\n"), [])

    def test_local_and_shadowed_names_do_not_borrow_other_files(self):
        self.write("app/helper.py", "def create(): return 1\n")
        for source in ("def create(): pass\ncreate()\n", "def run(create):\n    create()\n",
                       "def run():\n    create()\n    create = callback\n",
                       "[create() for create in callbacks]\n", "f = lambda create: create()\n",
                       "try:\n    pass\nexcept Error as create:\n    create()\n"):
            with self.subTest(source=source):
                self.assertEqual(self.paths(source), [])

    def test_qualified_import_alias_and_relative_import(self):
        self.write("app/config.py", "def create(): return 1\n")
        self.write("app/decoy.py", "def create(): return 2\n")
        for source in ("import app.config as cfg\ncfg.create()\n",
                       "import app.config\napp.config.create()\n",
                       "from ..config import create as build\nbuild()\n",
                       "from .. import config\nconfig.create()\n"):
            with self.subTest(source=source):
                self.assertEqual(self.paths(source), ["app/config.py"])

    def test_module_shadowing_and_unknown_receivers_stay_unknown(self):
        self.write("app/config.py", "def create(): return 1\n")
        for source in ("import app.config as cfg\ndef run(cfg):\n    cfg.create()\n",
                       "import app.config as cfg\ncfg = other\ncfg.create()\n",
                       "repo.create()\n", "factory().create()\n", "self.create()\n"):
            with self.subTest(source=source):
                self.assertEqual(self.paths(source), [])

    def test_imported_class_member_is_qualified_not_any_create(self):
        self.write("app/store.py", "class Store:\n    @staticmethod\n    def create(): return 1\n")
        self.write("app/other.py", "class Other:\n    def create(self): return 2\n")
        self.assertEqual(self.paths("from app.store import Store\nStore.create()\n"), ["app/store.py"])

    def test_missing_import_reexport_and_ambiguous_layout_do_not_substitute(self):
        self.write("app/decoy.py", "def create(): return 1\n")
        self.write("app/barrel.py", "from app.decoy import create\n")
        for module in ("app.missing", "third_party", "app.barrel"):
            with self.subTest(module=module):
                self.assertEqual(self.paths(f"from {module} import create\ncreate()\n"), [])
        self.write("app/config.py", "def create(): return 1\n")
        self.write("app/config/__init__.py", "def create(): return 2\n")
        self.assertEqual(self.paths("from app.config import create\ncreate()\n"), [])

    def test_submitted_code_keeps_roles_and_current_bindings(self):
        self.sources()
        source = "from app import main\ndef local(): pass\n"
        self.assertEqual(self.paths(source, submitted="main.app.run(); repos.users.create()"), [])
        self.assertEqual(self.paths(source, submitted="from app.config import get_settings as read\nread()"),
                         ["app/config.py"])
        self.assertEqual(self.paths(source, submitted="    repos.users.create("), [])

    def test_unreadable_source_does_not_fall_back_to_decoy(self):
        self.write("app/config.py", "def create(): return 1\n")
        self.write("app/decoy.py", "def create(): return 2\n")
        original = requirement_evidence.read_bytes
        def unreadable(root, path, *args, **kwargs):
            if path == "app/config.py":
                raise PermissionError("injected source read failure")
            return original(root, path, *args, **kwargs)
        with mock.patch.object(requirement_evidence, "read_bytes", side_effect=unreadable):
            self.assertEqual(self.paths("from app.config import create\ncreate()\n"), [])
        self.assertEqual(self.paths("from app.config import create\ncreate()\n"), ["app/config.py"])

    def test_rebound_definition_and_wildcard_are_not_known_owners(self):
        self.write("app/config.py", "def create(): return 1\ncreate = other\n")
        self.write("app/decoy.py", "def create(): return 2\n")
        self.assertEqual(self.paths("from app.config import create\ncreate()\n"), [])
        self.assertEqual(self.paths("from unknown import *\ncreate()\n"), [])

    def test_module_alias_from_package_and_src_layout(self):
        self.write("src/catalog/settings.py", "class Settings: pass\n")
        self.assertEqual(self.paths("from catalog.settings import Settings\nSettings()\n"),
                         ["src/catalog/settings.py"])

    def test_budget_failure_is_unavailable_not_an_empty_verified_scan(self):
        with self.assertRaises(ValueError):
            advice._facts("a.py", b"from app.config import Settings\n", deadline=time.monotonic() - 1)

    def test_cross_project_module_cannot_supply_import(self):
        self.write(".ai-workspace/one/pyproject.toml", "[project]\nname='one'\n")
        self.write(".ai-workspace/two/pyproject.toml", "[project]\nname='two'\n")
        first = ".ai-workspace/one/app/page.py"
        second = ".ai-workspace/two/app/config.py"
        self.write(first, "from app.config import Settings\n")
        self.write(second, "class Settings: pass\n")
        scan = advice.inspect(self.project, [first, second])
        self.assertEqual(advice.candidates(scan, [first]), [])

    def test_comprehension_assignment_and_wildcard_export_stay_unknown(self):
        self.write("app/decoy.py", "def create(): return 1\n")
        self.assertEqual(self.paths("[(create := item) for item in items]\ncreate()\n"), [])
        self.write("app/config.py", "def create(): return 2\nfrom unknown import *\n")
        self.assertEqual(self.paths("from app.config import create\ncreate()\n"), [])

    def test_empty_package_initializer_is_not_a_competing_symbol(self):
        self.write("app/__init__.py", "# package\n")
        self.write("app/config.py", "def create(): return 2\n")
        self.assertEqual(self.paths("from app import config\nconfig.create()\n"), ["app/config.py"])
        # A statically rebound package attribute cannot be treated as its submodule.
        self.write("app/__init__.py", "config = unknown\n")
        self.assertEqual(self.paths("from app import config\nconfig.create()\n"), [])

    def test_empty_package_does_not_remove_same_module_path_ambiguity(self):
        self.write("app/config.py", "def create(): return 1\n")
        self.write("app/config/__init__.py", "# empty competing package\n")
        self.assertEqual(self.paths("from app.config import create\ncreate()\n"), [])

    def test_known_wildcard_and_attribute_overwrite_revoke_module_call(self):
        self.write("app/config.py", "def create(): return 1\n")
        for mutation in ("from unknown import *", "cfg.create = other", "del cfg.create"):
            with self.subTest(mutation=mutation):
                self.assertEqual(self.paths("import app.config as cfg\n" + mutation + "\ncfg.create()\n"), [])


class ReviewNormalControls(Project):
    def setUp(self):
        super().setUp()
        self.write("app/config.py", "def create(): return 1\n")

    def test_repeated_package_import_is_same_binding(self):
        self.assertEqual(self.paths("import app.config\nimport app.other\napp.config.create()\n"),
                         ["app/config.py"])

    def test_class_comprehension_body_uses_module_not_class_scope(self):
        self.assertEqual(self.paths("import app.config as cfg\nclass Page:\n    cfg = other\n"
                                   "    values = [cfg.create() for value in items]\n"), ["app/config.py"])

    def test_nested_class_body_does_not_inherit_class_locals(self):
        self.assertEqual(self.paths("import app.config as cfg\nclass Page:\n    cfg = other\n"
                                   "    class Child:\n        value = cfg.create()\n"), ["app/config.py"])

    def test_comprehension_first_iterable_keeps_class_scope(self):
        self.assertEqual(self.paths("import app.config as cfg\nclass Page:\n    cfg = other\n"
                                   "    values = [value for value in cfg.create()]\n"), [])


class EntryCases(Project):
    def test_actual_host_pre_post_entries(self):
        self.sources()
        source = "from app import main\nfrom app.config import Settings, get_settings\nrepos.users.create()\n"
        self.write(self.target, source)
        for host in ("codex", "claude"):
            payload = {**self.payload, "session_id": host, "client": host,
                       "tool_input": {"command": "*** Begin Patch\n*** Update File: " + self.target +
                                      "\n@@\n+repos.users.create()\n*** End Patch"}}
            for event in ("pre", "post"):
                script = ROOT / (f"integrations/codex/plugins/sulde/scripts/{event}-tool-use.py"
                                 if host == "codex" else f"hooks/{event}_tool_use.py")
                result = subprocess.run([sys.executable, "-B", str(script)], input=json.dumps(payload),
                                        env=self.env, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("permissionDecision", result.stdout)
                if event == "pre":
                    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
                    self.assertIn('"app/config.py":', context)
                    for decoy in ("admin_cli", "worker", "transport"):
                        self.assertNotIn('"app/' + decoy + '.py":', context)
                self.assertEqual((self.project / self.target).read_text(), source)


if __name__ == "__main__":
    unittest.main()
