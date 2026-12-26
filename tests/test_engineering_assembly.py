"""Local task identity and frozen facts; all writes are owned temporary fixtures."""
import copy
import hashlib
import json
import os
from pathlib import Path
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_entry as entry
from engineering_contract import EvaluationBudget, digest, task_binding
import requirement_evidence as evidence
import verification_plan as verification
import prediction_checkpoint as prediction
from tests import test_engineering_phase2 as phase2


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class LocalTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "SPEC.md").write_text("Value must equal two.\n", encoding="utf-8")
        self.seed = {"schema": "sulde-local-task-v1", "caller_instance": "caller-one", "adapter": "test-cli",
                     "task_version": "1", "definition_sha256": digest("task definition")}
        self.definition = {"requirements": [{"id": "R1", "version": "1", "required": True,
            "scope": "value", "description": "Value equals two", "source": {"path": "SPEC.md",
            "sha256": hashlib.sha256((self.root / "SPEC.md").read_bytes()).hexdigest()}}], "associations": []}
        self.params = {"local_task": self.seed, "request_id": "initial-request", "expected_revision": 0,
                       "definition": self.definition}

    def files(self):
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def invoke(self, action, op, params=None, root=None):
        return entry.evaluate(action, op, params, root=root or self.root, budget=budget())

    def create_local(self, params=None):
        result = self.invoke("record", "requirements", params or self.params)
        self.assertEqual(result["binding"]["kind"], "task", result)
        self.assertEqual(result["payload"].get("schema"), evidence.RECEIPT_SCHEMA)
        return result

    def test_explicit_identity_and_receipt_control(self):
        binding = task_binding(project_key="old", workspace_key=evidence.workspace_key(self.root),
            task_id="old-task", task_version="1", definition_sha256=digest("old"),
            caller_instance="old-caller", adapter="old-adapter")
        definition = {**self.definition, "binding": binding}
        params = {"binding": binding, "request_id": "explicit", "expected_revision": 0, "definition": definition}
        first = self.invoke("record", "requirements", params)
        before = self.files()
        self.assertEqual(first, self.invoke("record", "requirements", params))
        found = self.invoke("query", "receipt", {"binding": {**binding, "caller_instance": "next-caller"}, "request_id": "explicit"})
        self.assertEqual(found["payload"]["receipt"], first["payload"])
        self.assertEqual(before, self.files())

    def test_missing_identity_queries_and_records_do_not_create_state(self):
        before = sorted(self.root.rglob("*"))
        self.assertEqual(self.invoke("query", "requirements")["binding"], {"kind": "ephemeral"})
        self.assertEqual(self.invoke("record", "requirements", {"request_id": "no-identity"})["payload"]["status"], "unknown")
        self.assertEqual(before, sorted(self.root.rglob("*")))

    def test_first_local_record_replay_and_lost_response_receipt(self):
        original = copy.deepcopy(self.params)
        first = self.create_local()
        self.assertEqual(first["task_identity"]["identity_source"], "local")
        self.assertEqual(first["task_identity"]["native_session"], None)
        before = self.files()
        found = self.invoke("query", "receipt", {"local_task": self.seed, "request_id": "initial-request"})
        self.assertEqual(found["binding"], first["binding"])
        self.assertEqual(found["payload"]["receipt"], first["payload"])
        self.assertEqual(self.create_local(), first)
        self.assertEqual(before, self.files())
        self.assertEqual(self.params, original, "caller input is never mutated")

    def test_local_request_conflict_preserves_original(self):
        self.create_local()
        before = self.files()
        changed = copy.deepcopy(self.params)
        changed["definition"]["requirements"][0]["description"] = "Different claim"
        with self.assertRaisesRegex(ValueError, "request identity conflict"):
            self.create_local(changed)
        self.assertEqual(before, self.files())

    def test_callers_adapters_definitions_and_requests_do_not_share_task(self):
        bindings = [self.create_local()["binding"]]
        for field, value in (("caller_instance", "caller-two"), ("adapter", "other-cli"),
                             ("definition_sha256", digest("other task"))):
            params = copy.deepcopy(self.params)
            params["local_task"][field] = value
            bindings.append(self.create_local(params)["binding"])
        bindings.append(self.create_local({**self.params, "request_id": "other-request"})["binding"])
        self.assertEqual(len({b["task_id"] for b in bindings}), len(bindings))
        for binding in bindings:
            self.assertEqual(len(evidence.receipts(self.root, binding, budget())), 1)

    def test_worktrees_share_project_not_workspace_or_task(self):
        def git(*args):
            return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5).stdout.strip()
        git("init", "-q")
        git("add", "SPEC.md")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-qm", "base")
        other = self.root / "other"
        git("worktree", "add", "--detach", str(other), "HEAD")
        first = self.create_local()
        second = self.invoke("record", "requirements", self.params, other)
        self.assertEqual(second["binding"]["kind"], "task")
        self.assertEqual(first["binding"]["project_key"], second["binding"]["project_key"])
        self.assertNotEqual(first["binding"]["workspace_key"], second["binding"]["workspace_key"])
        self.assertNotEqual(first["binding"]["task_id"], second["binding"]["task_id"])

    def test_embedded_wrong_binding_is_not_overwritten(self):
        first = self.create_local()
        params = copy.deepcopy(self.params)
        params["definition"]["binding"] = {**first["binding"], "task_id": "another-task"}
        before = self.files()
        with self.assertRaisesRegex(ValueError, "another task|identity mismatch"):
            self.create_local(params)
        self.assertEqual(before, self.files())

    def test_ambiguous_and_non_receipt_initialization_reject_without_writes(self):
        before = self.files()
        for params, operation in (({**self.params, "binding": {"kind": "task"}}, "requirements"),
                                  (self.params, "context-refresh"),
                                  ({**self.params, "local_task": {**self.seed, "native_session": "invented"}}, "requirements")):
            with self.subTest(operation=operation):
                with self.assertRaises(ValueError):
                    self.invoke("record", operation, params)
                self.assertEqual(before, self.files())

    def test_receipt_after_published_record_response_fails_uses_read_only_recovery(self):
        original = evidence.os.fsync
        fired = []
        def lose_response(fd):
            original(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                fired.append(True)
                raise OSError("injected post-publication failure")
        with mock.patch.object(evidence.os, "fsync", side_effect=lose_response):
            result = entry.safe_evaluate("record", "requirements", self.params, root=self.root, budget=budget())
        self.assertEqual(fired, [True], "publication boundary must actually be reached")
        self.assertEqual(result["persisted"], "unknown")
        before = self.files()
        found = self.invoke("query", "receipt", {"local_task": self.seed, "request_id": "initial-request"})
        self.assertEqual(found["payload"]["status"], "recorded")
        self.assertEqual(len(evidence.receipts(self.root, found["binding"], budget())), 1)
        self.assertEqual(before, self.files())


class AssemblyTests(unittest.TestCase):
    # Reuse the real producer fixture, not its tests or invented evidence rows.
    setUp = phase2.Project.setUp
    put = phase2.Project.put
    sha = phase2.Project.sha
    produce = phase2.Project.produce

    def assemble(self, **extra):
        params = {"binding": self.binding, "definition": self.definition,
                  "paths": ["value.py"], "consumers": {"value.py": ["test_value"]}, **extra}
        return entry.evaluate("query", "verification-plan", params, root=self.root, budget=budget())["payload"]

    def test_legacy_pure_plan_control(self):
        result = verification.plan(["value.py"], {"value.py": ["test_value"]})
        self.assertEqual(result["targets"], ["test_value"])
        self.assertEqual(result["reuse"], "unsupported")
        self.assertFalse(result["execution_started"])

    def test_real_requirement_evidence_is_assembled_not_reused_as_test_cache(self):
        self.assertEqual(self.produce()[0], 0)
        before = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        result = self.assemble()
        self.assertIn("assembly", result, "new entry must consume actual D02/D03 facts")
        facts = result["assembly"]
        self.assertEqual(facts["requirements"]["requirements"][0]["assessment"], "supported")
        self.assertEqual(facts["context"]["status"], "located")
        self.assertEqual(facts["checkpoint"]["status"], "not_requested")
        self.assertEqual(result["targets"], ["test_value"])
        self.assertEqual(result["reuse"], "unsupported")
        self.assertFalse(result["execution_started"])
        self.assertIn("R1", [r["requirement_id"] for r in result["not_selected"]])
        self.assertEqual(result["risk"], "medium", "partial relationships cannot prove low risk")
        self.assertEqual(before, {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_shared_sources_are_read_once_and_snapshot_does_not_leak_between_calls(self):
        self.produce()
        reads = []
        original = evidence._read_bytes
        def counted(root, path, *args, **kwargs):
            reads.append((root, path))
            return original(root, path, *args, **kwargs)
        with mock.patch.object(evidence, "_read_bytes", side_effect=counted):
            result = self.assemble()
        self.assertEqual(reads.count((self.root, "value.py")), 1)
        self.assertEqual(len(reads), len(set(reads)), reads)
        self.assertGreater(result["assembly"]["snapshot"]["cache_hits"], 0)
        self.put("value.py", "VALUE = 3\n")
        self.assertNotEqual(self.assemble()["assembly"]["requirements"]["requirements"][0]["assessment"], "supported")

    def test_source_digest_reuses_only_identical_snapshot_bytes(self):
        raw = (self.root / "value.py").read_bytes()
        with evidence.FrozenReadSet(budget()) as shared:
            observed = evidence.read_bytes(self.root, "value.py", shared.budget)
            expected = self.sha("value.py")
            with mock.patch.object(evidence.hashlib, "sha256", wraps=hashlib.sha256) as sha:
                cached = evidence.source_sha256(self.root, "value.py", observed)
                cached_calls = sha.call_count
                evidence.source_sha256(self.root, "value.py", raw + b"changed")
                changed_calls = sha.call_count
            # The official runner hashes assertion values too; measure before
            # assertions rather than counting the collector's own work.
            self.assertEqual(cached, expected)
            self.assertEqual(cached_calls, 0)
            self.assertEqual(changed_calls, 1)

    def second_requirement(self):
        self.put("OTHER.md", "Other equals four")
        self.put("other.py", "OTHER = 4\n")
        self.put("test_other.py", "import unittest\nfrom other import OTHER\nclass Other(unittest.TestCase):\n def test_other(self): self.assertEqual(OTHER, 4)\n")
        selected = verification.plan(["other.py"], {"other.py": ["test_other"]})
        selected.update(binding=self.binding, inputs=["other.py", "test_other.py", "OTHER.md"],
                        argv=[sys.executable, "-m", "unittest", "test_other"], adapter="unittest")
        rc, row = verification.run_v3(selected, root=self.root, evidence_dir=self.root / "evidence")
        self.assertEqual(rc, 0)
        self.definition["requirements"].append({"id": "R2", "version": "1", "required": True, "scope": "other",
            "description": "Other is four", "source": {"path": "OTHER.md", "sha256": self.sha("OTHER.md")}})
        path = "evidence/" + row["run_id"] + "/evidence.json"
        self.definition["associations"].append({"requirement_id": "R2", "requirement_version": "1", "path": path,
            "sha256": self.sha(path), "case_id": "test_other.Other.test_other",
            "assertion": {"method": "assertEqual", "expected_sha256": digest(4)}})

    def test_late_same_size_mtime_write_retracts_only_affected_requirement(self):
        self.produce()
        self.second_requirement()
        original, fired = evidence._read_bytes, []
        def late_write(root, path, *args, **kwargs):
            result = original(root, path, *args, **kwargs)
            if root == self.root and path.endswith("/evidence.json") and not fired:
                stamp = (root / "value.py").stat()
                self.put("value.py", "VALUE = 3\n")
                os.utime(root / "value.py", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                fired.append(path)
            return result
        with mock.patch.object(evidence, "_read_bytes", side_effect=late_write):
            result = self.assemble()
        self.assertEqual(len(fired), 1)
        facts = result["assembly"]
        self.assertEqual(facts["context"]["status"], "stale")
        self.assertEqual([c["assessment"] for c in facts["requirements"]["requirements"]], ["unverified", "supported"])
        self.assertEqual(result["scope"], "full")
        self.assertEqual([r["requirement_id"] for r in result["requirement_gaps"]], ["R1"])

    def test_membership_growth_after_context_invalidates_impact_not_requirements(self):
        self.produce()
        original, fired = evidence._read_bytes, []
        def new_member(root, path, *args, **kwargs):
            result = original(root, path, *args, **kwargs)
            if root == self.root and path.endswith("/evidence.json") and not fired:
                self.put("late_consumer.py", "from value import VALUE\n")
                fired.append(path)
            return result
        with mock.patch.object(evidence, "_read_bytes", side_effect=new_member):
            result = self.assemble()
        self.assertTrue(fired)
        self.assertEqual(result["scope"], "full")
        self.assertEqual(result["assembly"]["snapshot"]["changed_domains"], ["context"])
        self.assertEqual(result["assembly"]["requirements"]["requirements"][0]["assessment"], "supported")

    def test_unknown_corrupt_and_missing_evidence_never_claim_closure(self):
        missing = self.assemble(consumers={})
        self.assertEqual(missing["scope"], "full")
        self.assertEqual(missing["requirement_gaps"][0]["needs_mapping"], True)
        self.assertEqual(missing["coverage"], "partial")
        receipt = evidence.record(self.root, self.binding, "requirements", "first", 0, self.definition, budget())
        store = self.root / evidence._store(self.root, self.binding)
        row = next(store.glob("*.json"))
        self.put(row.relative_to(self.root).as_posix(), '{"broken":true}')
        before = row.read_bytes()
        corrupt = self.assemble(definition=None)
        self.assertEqual(corrupt["assembly"]["requirements"]["status"], "unavailable")
        self.assertEqual(row.read_bytes(), before)
        self.assertFalse(corrupt["execution_started"])
        self.assertEqual(receipt["schema"], evidence.RECEIPT_SCHEMA)

    def test_unknown_plan_without_mapping_remains_read_only(self):
        before = sorted(self.root.rglob("*"))
        result = entry.evaluate("query", "verification-plan", {"paths": ["value.py"]}, root=self.root, budget=budget())
        self.assertEqual(result["binding"], {"kind": "ephemeral"})
        self.assertEqual(result["payload"]["assembly"]["requirements"]["status"], "unknown")
        self.assertEqual(before, sorted(self.root.rglob("*")))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=5).stdout.strip()

    def start_prediction(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-qm", "base")
        baseline = self.git("rev-parse", "HEAD")
        prediction.record(self.root, self.binding, "prediction", {"request_id": "open", "expected_revision": 0,
            "data": {"action": "open", "definition": {"baseline": baseline, "timing": "before_change",
                "expectations": [{"path": "value.py", "role": "required_change", "due_node": "after_logical_change_complete"}]}}}, budget())
        return baseline

    def test_real_checkpoint_expands_scope_without_recording_or_rebinding(self):
        self.start_prediction()
        self.put("value.py", "VALUE = 3\n")
        self.put("new_consumer.py", "from value import VALUE\n")
        before = prediction.rows(self.root, self.binding, budget())
        result = self.assemble(checkpoint={"prediction_version": 1, "trigger": "after_logical_change_complete"})
        self.assertEqual(result["assembly"]["checkpoint"]["suggestion"], "larger_than_predicted")
        self.assertIn("new_consumer.py", result["paths"])
        self.assertEqual(result["scope"], "full")
        self.assertEqual(before, prediction.rows(self.root, self.binding, budget()))
        wrong = self.assemble(checkpoint={"prediction_version": 2, "trigger": "after_logical_change_complete"})
        self.assertEqual(wrong["assembly"]["checkpoint"]["status"], "stale")
        self.assertEqual(before, prediction.rows(self.root, self.binding, budget()))

    def test_budget_cancelled_during_io_does_not_publish_partial_success(self):
        local_budget = budget()
        original, fired = evidence._read_bytes, []
        def cancel(root, path, *args, **kwargs):
            result = original(root, path, *args, **kwargs)
            if root == self.root:
                local_budget.cancel()
                fired.append(path)
            return result
        with mock.patch.object(evidence, "_read_bytes", side_effect=cancel):
            result = entry.safe_evaluate("query", "verification-plan", {"paths": ["value.py"]},
                                         root=self.root, budget=local_budget)
        self.assertTrue(fired)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["persisted"])
        self.assertIsNone(evidence.active_read_set(local_budget))


class ImpactValidityTests(unittest.TestCase):
    def check_membership_drift(self, paths):
        import task_context
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory).resolve()
            root = private / "project"
            root.mkdir()
            (root / "README.md").write_text("Documentation only.\n", encoding="utf-8")
            prepared = private / "late_consumer.py"
            prepared.write_text("VALUE = 2\n", encoding="utf-8")

            def invoke():
                return entry.evaluate("query", "verification-plan", {"paths": paths},
                                      root=root, budget=budget())["payload"]

            normal = invoke()
            self.assertEqual(normal["risk"], "small")
            self.assertEqual(normal["scope"], "affected")
            self.assertEqual(normal["assembly"]["snapshot"]["status"], "revalidated")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["README.md"])
            original, injections = task_context.query, []

            def add_member(observed_root, params, query_budget):
                result = original(observed_root, params, query_budget)
                # Mutate the filesystem only; return the actual unmodified D02 result.
                os.rename(prepared, root / "late_consumer.py")
                injections.append("after_context_before_publication")
                return result

            with mock.patch.object(task_context, "query", side_effect=add_member):
                changed = invoke()
            self.assertEqual(injections, ["after_context_before_publication"])
            self.assertEqual(changed["assembly"]["snapshot"]["changed_domains"], ["context"])
            self.assertEqual(changed["assembly"]["context"]["status"], "stale")
            self.assertEqual(changed["risk"], "refactor")
            self.assertEqual(changed["scope"], "full")
            self.assertIn("impact_observation_incomplete", [r["reason"] for r in changed["reasons"]])
            self.assertFalse(changed["execution_started"])
            self.assertFalse(changed["business_authority"])
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["README.md", "late_consumer.py"])

    def test_document_only_paths_do_not_hide_observed_membership_drift(self):
        self.check_membership_drift(["README.md"])

    def test_empty_declared_paths_do_not_hide_observed_membership_drift(self):
        self.check_membership_drift([])


class AssemblyEntryTests(unittest.TestCase):
    setUp = LocalTaskTests.setUp

    def env(self):
        return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
                "SULDE_HOME": str(self.root.parent / (self.root.name + "-absent-home")),
                "SULDE_KB_HOME": str(self.root / ".sulde/absent-kb"),
                "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}

    def cli(self, action, operation, params):
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            action, operation, "--root", str(self.root), "--input-json", json.dumps(params)],
            env=self.env(), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def test_cli_and_persistent_mcp_share_local_identity_and_assembled_plan(self):
        first = self.cli("record", "requirements", self.params)
        query = {"binding": first["binding"], "paths": ["SPEC.md"]}
        cli_plan = self.cli("query", "verification-plan", query)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05",
                "capabilities": {}, "clientInfo": {"name": "generic-test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
        for index, (tool, operation, params) in enumerate((
                ("engineering_record", "requirements", self.params),
                ("engineering_query", "receipt", {"local_task": self.seed, "request_id": "initial-request"}),
                ("engineering_query", "verification-plan", query)), 2):
            requests.append({"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                "name": tool, "arguments": {"operation": operation, "root": str(self.root), "parameters": params}}})
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(row) + "\n" for row in requests), env=self.env(), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        rows = [json.loads(row) for row in done.stdout.splitlines()]
        self.assertEqual(len(rows), 4)
        views = [json.loads(row["result"]["content"][0]["text"]) for row in rows[1:]]
        self.assertEqual(views[0], first)
        self.assertEqual(views[1]["binding"], first["binding"])
        self.assertEqual(views[1]["payload"]["receipt"], first["payload"])
        self.assertEqual(views[2], cli_plan)
        self.assertEqual(len(evidence.receipts(self.root, first["binding"], budget())), 1)
        self.assertFalse((self.root / ".sulde").exists())

    def test_actual_managed_pull_uses_same_entry_and_leaves_business_result_alone(self):
        from tests.test_r3_real_entry_chain import _Chain, RUNTIME
        chain = _Chain(self.root, mode="wellbehaved")
        bound = task_binding(project_key="managed", workspace_key=evidence.workspace_key(chain.worktree),
            task_id="embed", task_version="1", definition_sha256=digest("managed"), caller_instance="caller", adapter="cli")
        mapping = chain.worktree / "mapping.json"
        mapping.write_text(json.dumps({"binding": bound}), encoding="utf-8")
        pulled = self.root / "pulled.json"
        script = chain.executable.read_text(encoding="utf-8")
        pull = ("import subprocess, json\n"
            + "pulled = subprocess.run(" + repr([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
                "query", "verification-plan", "--root", str(chain.worktree), "--input-json",
                json.dumps({"binding": bound, "paths": ["value.py"], "consumers": {"value.py": ["consumer"]}})])
            + ", capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5)\n"
            + "assert pulled.returncode == 0, pulled.stdout + pulled.stderr\n"
            + "Path(" + repr(str(pulled)) + ").write_text(pulled.stdout, encoding='utf-8')\n")
        script = script.replace("args = sys.argv[1:]", pull + "args = sys.argv[1:]")
        chain.executable.write_text(script, encoding="utf-8")
        done = subprocess.run([sys.executable, "-B", str(RUNTIME), "run", str(chain.worktree), "embed", str(chain.brief),
            "--timeout", "15", "--task-id", "embed", "--engineering-mapping", "mapping.json"],
            env=chain.environment(), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        payload = json.loads(pulled.read_text(encoding="utf-8"))
        self.assertEqual(payload["binding"], bound)
        self.assertEqual(payload["payload"]["assembly"]["context"]["status"], "located")
        self.assertIn("query verification-plan", chain.prompt_capture.read_text(encoding="utf-8"))
        self.assertEqual(chain.probe().stdout.strip(), "ok 2")
        self.assertFalse((chain.worktree / ".ai-workspace/engineering").exists())

    def test_twenty_local_samples_pure_selection_and_cold_entry_not_model_savings(self):
        fixture = phase2.Project("test_actual_producer_reader_closeout")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.assertEqual(fixture.produce()[0], 0)
        self.root = fixture.root
        params = {"binding": fixture.binding, "definition": fixture.definition,
                  "paths": ["value.py"], "consumers": {"value.py": ["test_value"]}}
        facts = self.cli("query", "verification-plan", params)["payload"]["assembly"]
        pure, cold = [], []
        for _ in range(20):
            start = time.perf_counter()
            selected = verification.plan_from_facts(params, facts)
            pure.append((time.perf_counter() - start) * 1000)
            self.assertFalse(selected["execution_started"])
            start = time.perf_counter()
            result = self.cli("query", "verification-plan", params)
            cold.append((time.perf_counter() - start) * 1000)
            self.assertEqual(result["payload"]["assembly"]["context"]["status"], "located")
            self.assertEqual(result["payload"]["assembly"]["snapshot"]["status"], "revalidated")
            self.assertEqual(result["payload"]["assembly"]["requirements"]["requirements"][0]["assessment"], "supported")
        print(json.dumps({"assembly_local_ms": {name: {"samples": values, "median": statistics.median(values),
            "p95": sorted(values)[18]} for name, values in (("pure_selection", pure), ("cold_entry", cold))}}))
        self.assertLess(sorted(pure)[18], 10)
        self.assertLess(sorted(cold)[18], 500)


if __name__ == "__main__":
    unittest.main()
