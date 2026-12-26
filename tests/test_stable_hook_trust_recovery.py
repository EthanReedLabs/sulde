"""Real stable installer failure dispatch, with a private native RPC fixture.

The descriptor shim supplies already-validated internal authority, not a human
receipt. Trust writes, journal ownership, installer rollback and readback remain
real; no production home or native configuration is touched.
"""
import json
import os
from pathlib import Path
import unittest
from unittest import mock

from tests.test_codex_plugin_install import CodexPluginInstallFixture, ROOT


SHIM = '''import json,os,sys
from pathlib import Path
sys.path.insert(0, SOURCE)
sys.path.insert(0, SOURCE + "/scripts/release")
import install_codex_plugin as m
import codex_hook_trust as trust
from tests.test_codex_hook_trust import ConfigBoundary,inventory
plugin=Path(json.loads(Path(os.environ["FAKE_CODEX_STATE"]).read_text())["installed"])
payload=inventory(m.ROOT,plugin)
rows=trust.definitions(payload,cwd=m.ROOT,plugin_root=plugin)
plan={"schema":trust.SCHEMA,"config_file":str(m.default_codex_home().resolve()/"config.toml"),
 "artifact_tree_sha256":"c"*64,"definitions":rows,
 "previous":{r["key"]:"sha256:"+"0"*64 for r in rows}}
boundary=ConfigBoundary(plan,payload)
original_descriptor=m._transaction_descriptor
def descriptor(**kwargs):
 result=original_descriptor(**kwargs)
 plan["artifact_tree_sha256"]=kwargs["staged_tree_sha256"]
 result["expected_postconditions"]["hook_trust"]=plan
 return result
m._transaction_descriptor=descriptor
for name in ("apply","restore","verify_previous"):
 def wrap(original):
  return lambda *a,**k: original(*a,**k,client_factory=lambda _:boundary)
 setattr(trust,name,wrap(getattr(trust,name)))
original_verify=trust.verify
trust.verify=lambda *a,**k: original_verify(*a,**{**k,"client":boundary})
kind=os.environ["TRUST_RECOVERY_CASE"]
if kind=="lost-response": boundary.fault="lost-response"
if kind=="smoke-failure":
 def smoke(*a,**k):
  assert boundary.values==trust.desired(plan)
  raise m.InstallError("fixture smoke failed after trust write")
 m._smoke_installed=smoke
try:
 result=m.main()
finally:
 Path(OUTPUT).write_text(json.dumps({"previous":plan["previous"],"desired":trust.desired(plan),
  "values":boundary.values,"writes":boundary.writes,"unrelated":boundary.unrelated}))
sys.exit(result)
'''


@unittest.skipIf(os.name == "nt", "POSIX stable installation")
class StableHookTrustRecoveryTests(CodexPluginInstallFixture, unittest.TestCase):
    hook_protocol = "stable-v1"

    def transition(self, kind):
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.old = json.loads(first.stdout)
        deployment = self.kb_home / "deployment-generation.json"
        self.previous_deployment = deployment.read_bytes()
        self.assertEqual(json.loads(self.previous_deployment)["stable_hook_entry"]["lineage_origin"],
                         "fresh-cache-root")
        output = self.root / "trust-outcome.json"
        shim = self.root / "trust-transition.py"
        shim.write_text(f"SOURCE={str(ROOT)!r}\nOUTPUT={str(output)!r}\n" + SHIM)
        with mock.patch("tests.test_codex_plugin_install.INSTALLER", shim):
            result = self.run_installer(extra_environment={"TRUST_RECOVERY_CASE": kind})
        return result, json.loads(output.read_text())

    def test_stable_trust_success_commits_new_values(self):
        result, trust = self.transition("normal")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(trust["values"], trust["desired"])
        self.assertEqual(trust["writes"], 1)
        self.assertFalse((self.kb_home / ".install-recovery/active.json").exists())

    def test_non_atomic_smoke_failure_restores_trust_and_generation(self):
        result, trust = self.transition("smoke-failure")
        self.assertEqual(result.returncode, 1)
        self.assertIn("fixture smoke failed after trust write", result.stderr)
        # The caller-visible cause and actual restored state are the contract;
        # rollback prose is not evidence that compensation really completed.
        self.assertEqual(trust["values"], trust["previous"])
        self.assertEqual(trust["writes"], 2)
        self.assertEqual(trust["unrelated"], "preserve")
        self.assertEqual((self.kb_home / "deployment-generation.json").read_bytes(), self.previous_deployment)
        state = json.loads(self.state.read_text())
        self.assertEqual(Path(state["installed"]).resolve(), Path(self.old["installed_path"]).resolve())
        self.assertFalse((self.kb_home / ".install-recovery/active.json").exists())

    def test_unknown_write_retains_recovery_without_false_rollback(self):
        result, trust = self.transition("lost-response")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("recovery retained", result.stderr)
        self.assertEqual(trust["values"], trust["desired"])
        self.assertEqual(trust["writes"], 1)
        import install_transaction_journal as journal
        transaction = journal.load_active_transaction(self.kb_home / ".install-recovery")
        self.assertIsNotNone(transaction)
        self.assertEqual(transaction.stage, "hook_trust_write_started")
        self.assertFalse(any(r["stage"] == "rolled_back" for r in transaction.read_records()))


if __name__ == "__main__":
    unittest.main()
