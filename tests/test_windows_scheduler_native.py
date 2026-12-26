"""Native-adapter protocol tests with real parent journals, no real task writes."""
from __future__ import annotations

import copy
import base64
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(ROOT / "scripts/release"))
import install_transaction_journal as journal
import windows_scheduler as scheduler
import windows_scheduler_transaction as participant
import windows_scheduler_native as native
from windows_scheduler_admission import admission

SID = "S-1-5-21-100-200-300-1001"
GENERATION = "0.2.5:" + "1" * 64
BINDING = dict(kb_home='C' ':\\Sulde data\\kb', runtime_root='C' ':\\plugin\\runtime',
               runner='C' ':\\Sulde data\\kb\\bin\\sulde-windows-task.py',
               runner_sha256="2" * 64, pythonw='C' ':\\venv\\Scripts\\pythonw.exe',
               provider_executable='C' ':\\tools\\codex.exe', generation=GENERATION)


def desired(before=None):
    return native.desired_snapshot(before or scheduler.snapshot([]), binding=BINDING, user_sid=SID,
                                   start_at="2026-10-27T03:00:00+08:00")


class Transport:
    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)
        self.effects = []
        self.reject = False
        self.lose_reply = False
        self.foreign_after = False
        self.format_xml = False

    def __call__(self, mode, request=None):
        if mode == "inventory":
            return copy.deepcopy(self.rows)
        if mode == "normalize":
            return {"xml": request["xml"]}
        if mode != "replace":
            raise AssertionError(mode)
        if self.reject:
            return {"status": "rejected_before_api", "operation_sha256": request["operation"]["operation_sha256"]}
        scheduler.verify_prestate(scheduler.snapshot(request["expected_rows"]), scheduler.snapshot(self.rows))
        op = request["operation"]
        self.effects.append(copy.deepcopy(op))
        self.rows = [row for row in self.rows if row["name"] != op["name"]]
        if op["after"] is not None:
            self.rows.append(copy.deepcopy(op["after"]))
        if self.format_xml:
            for row in self.rows:
                row["xml"] = row["xml"].replace("><", ">\r\n  <")
        if self.foreign_after:
            self.rows[0]["xml"] = self.rows[0]["xml"].replace("pythonw.exe", "attacker.exe")
        if self.lose_reply:
            raise TimeoutError("reply lost after API")
        return {"status": "api_returned", "operation_sha256": op["operation_sha256"]}


class WindowsSchedulerNativeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.before = desired()
        changed = copy.deepcopy(self.before["tasks"])
        for row in changed:
            row["xml"] = row["xml"].replace('C' ':\\plugin\\runtime', 'C' ':\\plugin-new\\runtime')
        self.after = scheduler.snapshot(changed)
        self.plan = participant.prepare(self.before, self.after, generation=GENERATION)
        self.descriptor = dict(transaction_id="a" * 32, old_generation="old:" + "0" * 64,
            new_generation=GENERATION, artifact={"path": str(self.root / "artifact")},
            runtime={"path": str(self.root / "runtime")}, registry={"codex_command": "fixture"},
            launcher={"path": str(self.root / "launcher")}, deployment={"path": str(self.root / "deployment")},
            installed_tree={"path": str(self.root / "plugin")}, expected_postconditions={
                "provider": "codex", "platform": "windows", "generation": GENERATION,
                "windows_scheduler": self.plan})
        self.tx = journal.begin_transaction(self.root / ".install-recovery", self.descriptor, snapshot_paths=())
        self.tx.append("prepared")
        self.tx.append("scheduler_reconcile_started")
        self.transport = Transport(self.before["tasks"])
        self.backend = native.Backend(self.tx, kb_home=self.root, transport=self.transport, user_sid=SID)

    def test_builder_preserves_disabled_states_and_existing_schedule(self):
        rows = copy.deepcopy(self.before["tasks"])
        rows[0]["xml"] = rows[0]["xml"].replace("<Enabled>false</Enabled>", "<Enabled>true</Enabled>")
        rows[0]["xml"] = rows[0]["xml"].replace("PT30M", "PT13M")
        rows[0].update(enabled=True, state="Ready")
        before = scheduler.snapshot(rows[:1])
        after = desired(before)
        plan = participant.prepare(before, after, generation=GENERATION)
        self.assertEqual(after["disabled_labels"], ["Sulde-Daily-Distill", "Sulde-Memory-Embed"])
        self.assertEqual(plan["before"], before)
        self.assertIn("PT13M", after["tasks"][0]["xml"])
        self.assertEqual(after["tasks"][0]["security_descriptor"], before["tasks"][0]["security_descriptor"])
        for row in after["tasks"][1:]:
            self.assertEqual(row["security_descriptor"], f"O:{SID}G:{SID}D:PAI(A;;FA;;;SY)(A;;FA;;;{SID})")
        self.assertEqual(native.execution_identity(after["tasks"][0]["xml"], user_sid=SID)["logon_type"], 3)

    def test_parent_apply_normalized_readback_and_exact_rollback_material(self):
        self.transport.format_xml = True
        with admission(self.root, deployment=True):
            result = participant.apply(self.tx, backend=self.backend)
            self.assertEqual(result["status"], "tasks_verified")
            self.assertFalse(result["operational_ready"])
            self.tx.append("rollback_started")
            self.assertEqual(participant.restore(self.tx, backend=self.backend)["status"], "tasks_restored")
        self.assertEqual(self.tx.descriptor["expected_postconditions"]["windows_scheduler"]["before"], self.before)
        self.assertEqual(len(self.transport.effects), 6)

    def test_no_exclusive_lease_or_wrong_parent_never_calls_mutation_transport(self):
        with self.assertRaisesRegex(Exception, "lease"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.transport.effects, [])

    def test_foreign_change_is_refused_before_api(self):
        self.transport.rows[0]["xml"] = self.transport.rows[0]["xml"].replace("pythonw.exe", "foreign.exe")
        with admission(self.root, deployment=True), self.assertRaisesRegex(Exception, "changed"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.transport.effects, [])

    def test_only_proven_pre_api_rejection_can_be_compensated(self):
        self.transport.reject = True
        with admission(self.root, deployment=True):
            with self.assertRaises(participant.NoMutation):
                participant.apply(self.tx, backend=self.backend)
            self.tx.append("rollback_started")
            self.assertEqual(participant.restore(self.tx, backend=self.backend)["status"], "tasks_restored")
        self.assertEqual(self.transport.effects, [])

    def test_lost_native_reply_is_unknown_and_not_retried(self):
        self.transport.lose_reply = True
        with admission(self.root, deployment=True):
            with self.assertRaisesRegex(Exception, "unknown"):
                participant.apply(self.tx, backend=self.backend)
            with self.assertRaisesRegex(Exception, "unknown"):
                participant.apply(self.tx, backend=self.backend)
        self.assertEqual(len(self.transport.effects), 1)

    def test_native_ack_without_matching_independent_readback_is_not_success(self):
        self.transport.foreign_after = True
        with admission(self.root, deployment=True), self.assertRaisesRegex(Exception, "changed"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(len(self.transport.effects), 1)

    def test_xml_identity_normalizes_format_only_not_leaf_values(self):
        xml = self.before["tasks"][0]["xml"]
        self.assertEqual(native.xml_identity(xml), native.xml_identity(xml.replace("><", ">\n  <")))
        self.assertNotEqual(native.xml_identity(xml), native.xml_identity(xml.replace("pythonw.exe", "python.exe")))
        self.assertNotEqual(native.xml_identity(xml), native.xml_identity(xml.replace("<Arguments>", "<Arguments> ")))

    @unittest.skipUnless(os.name == "nt", "native SDDL parser")
    def test_leaf_allow_acl_canonical_order_preserves_complete_policy(self):
        old = f"O:{SID}G:{SID}D:(A;ID;0x1f019f;;;BA)(A;ID;0x1f019f;;;SY)(A;ID;FA;;;{SID})(A;;FR;;;{SID})"
        canonical = f"O:{SID}G:{SID}D:AI(A;;FR;;;{SID})(A;ID;0x1f019f;;;BA)(A;ID;0x1f019f;;;SY)(A;ID;FA;;;{SID})"
        rows = copy.deepcopy(self.before["tasks"])
        rows[0]["security_descriptor"] = old
        expected = scheduler.snapshot(rows)
        observed = copy.deepcopy(rows)
        observed[0]["security_descriptor"] = canonical
        observed[0]["xml"] = observed[0]["xml"].replace("</RegistrationInfo>", f"<SecurityDescriptor>{old}</SecurityDescriptor></RegistrationInfo>")
        backend = object.__new__(native.Backend)
        backend.plan = {"before": expected, "after": expected}
        backend.transport, backend.user_sid = Transport(observed), SID
        backend._canonical_xml = {}
        original = copy.deepcopy(observed)
        self.assertEqual(backend._project(observed), expected)
        self.assertEqual(observed, original)
        for bad in (canonical.replace("D:AI", "D:PAI"), canonical.replace(";;FR;", ";;FW;"),
                    canonical.replace(f"O:{SID}", "O:SY"), canonical + f"(A;;FR;;;{SID})",
                    canonical.replace("A;ID;0x1f019f;;;BA", "A;;0x1f019f;;;BA"),
                    canonical.replace("A;;FR;", "D;;FR;"),
                    canonical + "changed", canonical + "\n", " " + canonical,
                    canonical.replace("D:AI", "D:AIAI")):
            with self.subTest(sddl=bad):
                changed = copy.deepcopy(observed)
                changed[0]["security_descriptor"] = bad
                self.assertNotEqual(backend._project(changed), expected)

    @unittest.skipUnless(os.name == "nt", "native SDDL parser")
    def test_sddl_normalization_never_reorders_denies_or_inheritable_aces(self):
        prefix = f"O:{SID}G:{SID}"
        for left, right in ((f"D:(D;;FR;;;{SID})(A;;FA;;;{SID})", f"D:(A;;FA;;;{SID})(D;;FR;;;{SID})"),
                            (f"D:(A;CI;FR;;;{SID})", f"D:AI(A;CI;FR;;;{SID})"),
                            ("D:NO_ACCESS_CONTROL", "D:")):
            with self.subTest(left=left, right=right):
                self.assertNotEqual(native._security_identity(prefix + left), native._security_identity(prefix + right))

    def test_unsupported_principal_and_actions_rejected_without_effect(self):
        xml = self.before["tasks"][0]["xml"]
        for bad in (xml.replace(SID, "S-1-5-18"), xml.replace("LeastPrivilege", "HighestAvailable"),
                    xml.replace("InteractiveToken", "Password"), xml.replace("<Exec>", "<Exec/><Exec>")):
            with self.subTest(xml=bad), self.assertRaises(scheduler.SchedulerError):
                native.execution_identity(bad, user_sid=SID)

    def test_omitted_run_level_is_limited_without_rewriting_snapshot_identity(self):
        xml = self.before["tasks"][0]["xml"]
        omitted = xml.replace("<RunLevel>LeastPrivilege</RunLevel>", "")
        self.assertNotEqual(omitted, xml)
        self.assertEqual(native.execution_identity(omitted, user_sid=SID),
                         native.execution_identity(xml, user_sid=SID))
        # Permission equivalence must not erase exact old snapshot material.
        self.assertNotEqual(native.xml_identity(omitted), native.xml_identity(xml))
        rows = copy.deepcopy(self.before["tasks"])
        rows[0]["xml"] = omitted
        before = scheduler.snapshot(rows)
        transport = Transport(before["tasks"])
        plan = native.prepare(before, binding={**BINDING, "runtime_root": 'C' ':\\plugin-new\\runtime'},
                              user_sid=SID, start_at="2026-10-27T03:00:00+08:00", transport=transport)
        self.assertEqual(plan["before"], before)
        self.assertEqual(transport.effects, [])

    def test_omitted_default_does_not_relax_other_principal_constraints(self):
        xml = self.before["tasks"][0]["xml"]
        omitted = xml.replace("<RunLevel>LeastPrivilege</RunLevel>", "")
        cases = (
            xml.replace("LeastPrivilege", "HighestAvailable"),
            xml.replace("LeastPrivilege", ""),
            xml.replace("LeastPrivilege", " "),
            xml.replace("LeastPrivilege", "unknown"),
            xml.replace("</Principal>", "<RunLevel>LeastPrivilege</RunLevel></Principal>"),
            omitted.replace(SID, "S-1-5-18"),
            omitted.replace("InteractiveToken", "Password"),
            omitted.replace("InteractiveToken", "S4U"),
            omitted.replace(f"<UserId>{SID}</UserId>", ""),
            omitted.replace("<LogonType>InteractiveToken</LogonType>", ""),
            omitted.replace("</Principal>", "<Unknown>LeastPrivilege</Unknown></Principal>"),
        )
        for bad in cases:
            with self.subTest(xml=bad), self.assertRaises(scheduler.SchedulerError):
                native.execution_identity(bad, user_sid=SID)

    def test_detached_normalization_may_add_only_omitted_least_privilege(self):
        rows = copy.deepcopy(self.before["tasks"])
        rows[0]["xml"] = rows[0]["xml"].replace("<RunLevel>LeastPrivilege</RunLevel>", "")
        before = scheduler.snapshot(rows)
        transport = Transport(before["tasks"])

        def compile_default(mode, request=None):
            if mode == "normalize":
                return {"xml": request["xml"].replace(
                    "</Principal>", "<RunLevel>LeastPrivilege</RunLevel></Principal>")
                    if "<RunLevel>" not in request["xml"] else request["xml"]}
            return transport(mode, request)

        plan = native.prepare(before, binding=BINDING, user_sid=SID,
                              start_at="2026-10-27T03:00:00+08:00", transport=compile_default)
        self.assertEqual(plan["before"], before)
        self.assertEqual(transport.effects, [])
        normalized = native.normalize_snapshot(before, transport=compile_default, user_sid=SID)
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", normalized["tasks"][0]["xml"])
        self.assertEqual(native.execution_identity(normalized["tasks"][0]["xml"], user_sid=SID),
                         native.execution_identity(before["tasks"][0]["xml"], user_sid=SID))
        # The compiler still materializes its default, but a same-definition
        # install must not rewrite a registered task just to spell it out.
        self.assertEqual(plan["after"], before)
        self.assertEqual(participant._operations(plan), [])

    def test_default_addition_cannot_hide_other_normalizer_changes(self):
        rows = copy.deepcopy(self.before["tasks"])
        rows[0]["xml"] = rows[0]["xml"].replace("<RunLevel>LeastPrivilege</RunLevel>", "")
        before = scheduler.snapshot(rows)
        mutations = (
            lambda xml: xml.replace("PT30M", "PT1M"),
            lambda xml: xml.replace("<Arguments>", "<Arguments> "),
            lambda xml: xml.replace("<RunLevel>", '<RunLevel extra="unknown">'),
            lambda xml: xml.replace("LeastPrivilege</RunLevel>", "LeastPrivilege<Extra/></RunLevel>"),
        )
        for mutation in mutations:
            def unsafe(mode, request):
                self.assertEqual(mode, "normalize")
                xml = request["xml"].replace("</Principal>",
                    "<RunLevel>LeastPrivilege</RunLevel></Principal>")
                return {"xml": mutation(xml)}
            with self.subTest(mutation=mutation), self.assertRaises(scheduler.SchedulerError):
                native.normalize_snapshot(before, transport=unsafe, user_sid=SID)

    def test_omitted_trigger_enabled_default_preserves_disabled_tasks(self):
        import xml.etree.ElementTree as ET
        rows = copy.deepcopy(self.before["tasks"])
        for row in rows:
            root = ET.fromstring(row["xml"])
            for trigger in root.find(native.NS + "Triggers"):
                trigger.remove(trigger.find(native.NS + "Enabled"))
            row["xml"] = ET.tostring(root, encoding="unicode")
        before = scheduler.snapshot(rows)

        def compile_default(mode, request):
            self.assertEqual(mode, "normalize")
            root = ET.fromstring(request["xml"])
            for trigger in root.find(native.NS + "Triggers"):
                ET.SubElement(trigger, native.NS + "Enabled").text = "true"
            return {"xml": ET.tostring(root, encoding="unicode")}

        normalized = native.normalize_snapshot(before, transport=compile_default, user_sid=SID)
        self.assertTrue(all(not row["enabled"] for row in normalized["tasks"]))
        for row in normalized["tasks"]:
            self.assertEqual(ET.fromstring(row["xml"]).findtext(native.NS + "Settings/" + native.NS + "Enabled"), "false")

    def test_trigger_default_does_not_authorize_other_changes(self):
        import xml.etree.ElementTree as ET
        before = copy.deepcopy(self.before)
        root = ET.fromstring(before["tasks"][0]["xml"])
        trigger = root.find(native.NS + "Triggers")[0]
        trigger.remove(trigger.find(native.NS + "Enabled"))
        before["tasks"][0]["xml"] = ET.tostring(root, encoding="unicode")
        before = scheduler.snapshot(before["tasks"][:1])
        mutations = (
            lambda xml: xml.replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>"),
            lambda xml: xml.replace("<Enabled>false</Enabled>", "<Enabled>true</Enabled>"),
            lambda xml: xml.replace("<Enabled>true</Enabled>", '<Enabled extra="unknown">true</Enabled>'),
            lambda xml: xml.replace("PT30M", "PT1M"),
        )
        for mutation in mutations:
            def unsafe(mode, request):
                root = ET.fromstring(request["xml"])
                ET.SubElement(root.find(native.NS + "Triggers")[0], native.NS + "Enabled").text = "true"
                return {"xml": mutation(ET.tostring(root, encoding="unicode"))}
            with self.subTest(mutation=mutation), self.assertRaises(scheduler.SchedulerError):
                native.normalize_snapshot(before, transport=unsafe, user_sid=SID)

        explicit_false = copy.deepcopy(before)
        explicit_false["tasks"][0]["xml"] = explicit_false["tasks"][0]["xml"].replace(
            "</TimeTrigger>", "<Enabled>false</Enabled></TimeTrigger>")
        def changes_explicit(mode, request):
            return {"xml": request["xml"].replace("<Enabled>false</Enabled>", "<Enabled>true</Enabled>")}
        with self.assertRaises(scheduler.SchedulerError):
            native.normalize_snapshot(scheduler.snapshot(explicit_false["tasks"]), transport=changes_explicit, user_sid=SID)

    def test_security_drift_is_not_hidden_by_xml_projection(self):
        self.transport.rows[0]["security_descriptor"] += "(A;;FA;;;WD)"
        with admission(self.root, deployment=True), self.assertRaisesRegex(Exception, "changed"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.transport.effects, [])

    def test_old_snapshot_without_task_permissions_cannot_enter_native_backend(self):
        before = scheduler.snapshot([{k: v for k, v in row.items() if k != "security_descriptor"}
                                     for row in self.before["tasks"]])
        with self.assertRaisesRegex(Exception, "security descriptor"):
            native.desired_snapshot(before, binding=BINDING, user_sid=SID, start_at="2026-10-27T03:00:00+08:00")

    def test_prepare_normalizes_before_sealing_and_preserves_exact_old_material(self):
        binding = {**BINDING, "runtime_root": 'C' ':\\plugin-new\\runtime'}
        plan = native.prepare(self.before, binding=binding, user_sid=SID, start_at="2026-10-27T03:00:00+08:00",
                              transport=self.transport)
        self.assertEqual(plan, self.plan)
        self.assertEqual(self.transport.effects, [])
        repeated = native.prepare(self.before, binding=BINDING, user_sid=SID, start_at="2026-10-27T03:00:00+08:00",
                                  transport=self.transport)
        self.assertEqual(repeated["before"], repeated["after"])

    def test_changed_parent_phase_rejected_before_native_api(self):
        self.tx.append("rollback_started")
        operation = participant._operations(self.plan)[0]
        with admission(self.root, deployment=True), self.assertRaisesRegex(participant.NoMutation, "phase"):
            self.backend.replace(expected=self.before, operation=operation)
        self.assertEqual(self.transport.effects, [])

    def test_expired_or_wrong_home_lease_cannot_be_reused(self):
        from windows_scheduler_admission import require_deployment_admission
        import contextvars
        with admission(self.root, deployment=True):
            saved = contextvars.copy_context()
            with self.assertRaisesRegex(RuntimeError, "lease"):
                require_deployment_admission(self.root / "other")
        with self.assertRaisesRegex(RuntimeError, "lease"):
            saved.run(require_deployment_admission, self.root)

    def test_transport_keeps_request_data_off_command_line(self):
        calls = []
        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, '{"xml":"fixture"}', "")
        request = {"xml": "<Task>中文 & $(must-not-execute)</Task>"}
        result = native.PowerShellTransport(runner=runner)("normalize", request)
        self.assertEqual(result, {"xml": "fixture"})
        self.assertEqual(json.loads(calls[0][1]["input"]), request)
        self.assertNotIn("must-not-execute", " ".join(calls[0][0]))
        self.assertIn("-NoProfile", calls[0][0])
        self.assertIn("-NonInteractive", calls[0][0])
        self.assertNotIn("-ExecutionPolicy", calls[0][0])

    def test_readonly_normalizer_preserves_behavior_before_sealing(self):
        changed = copy.deepcopy(self.after)
        transport = Transport([])
        normalized = native.normalize_snapshot(changed, transport=transport, user_sid=SID)
        self.assertEqual(normalized, changed)
        def unsafe(mode, request):
            return {"xml": request["xml"].replace("PT30M", "PT1M")}
        with self.assertRaisesRegex(Exception, "requested XML"):
            native.normalize_snapshot(changed, transport=unsafe, user_sid=SID)

    def test_omitted_repetition_default_accepts_only_one_plain_false(self):
        rows = copy.deepcopy(self.before["tasks"])
        rows[0]["xml"] = rows[0]["xml"].replace("<StopAtDurationEnd>false</StopAtDurationEnd>", "")
        before = scheduler.snapshot(rows)
        def compile_value(value):
            def transport(mode, request=None):
                self.assertEqual(mode, "normalize")
                xml = request["xml"]
                return {"xml": xml.replace("</Repetition>", value + "</Repetition>")
                        if "<StopAtDurationEnd" not in xml else xml}
            return transport
        good = "<StopAtDurationEnd>false</StopAtDurationEnd>"
        normalized = native.normalize_snapshot(before, transport=compile_value(good), user_sid=SID)
        self.assertIn(good, normalized["tasks"][0]["xml"])
        self.assertNotIn(good, before["tasks"][0]["xml"])
        for bad in (good.replace("false", "true"), good * 2, good.replace("<StopAtDurationEnd>", '<StopAtDurationEnd extra="1">')):
            with self.subTest(value=bad), self.assertRaisesRegex(Exception, "requested XML"):
                native.normalize_snapshot(before, transport=compile_value(bad), user_sid=SID)


@unittest.skipUnless(os.name == "nt", "native Windows PowerShell boundary")
class WindowsSchedulerPowerShellTests(unittest.TestCase):
    def _registered_alias_fixture(self):
        import windows_scheduler_install as controller
        sid = controller.current_sid()
        expected = scheduler.snapshot(json.loads(json.dumps(desired()["tasks"]).replace(SID, sid)))
        rows = copy.deepcopy(expected["tasks"])
        defaults = {"AllowHardTerminate": "true", "AllowStartOnDemand": "true", "Priority": "7",
                    "Hidden": "false", "RunOnlyIfIdle": "false", "RunOnlyIfNetworkAvailable": "false",
                    "WakeToRun": "false", "DisallowStartOnRemoteAppSession": "false"}
        for row in rows:
            root = ET.fromstring(row["xml"])
            for path in ("Principals/Principal", "Triggers/TimeTrigger", "Triggers/CalendarTrigger",
                         "Triggers/TimeTrigger/Repetition", "Triggers/CalendarTrigger/Repetition", "Settings"):
                parent = root.find("/".join(native.NS + part for part in path.split("/")))
                if parent is None:
                    continue
                values = (defaults if path == "Settings" else {"StopAtDurationEnd": "false"}
                    if path.endswith("/Repetition") else {"RunLevel": "LeastPrivilege"}
                    if path == "Principals/Principal" else {"Enabled": "true"})
                for child in list(parent):
                    name = child.tag.removeprefix(native.NS)
                    if name in values and child.text == values[name]:
                        parent.remove(child)
            registration = root.find(native.NS + "RegistrationInfo")
            ET.SubElement(registration, native.NS + "SecurityDescriptor").text = row["security_descriptor"]
            row["xml"] = ET.tostring(root, encoding="unicode")
        transport = native.PowerShellTransport()
        def readonly(mode, request=None):
            if mode == "inventory":
                return copy.deepcopy(rows)
            self.assertEqual(mode, "normalize", "fixture may never call a task mutation API")
            return transport(mode, request)
        backend = object.__new__(native.Backend)
        backend.plan = {"before": expected, "after": expected}
        backend.transport, backend.user_sid = readonly, sid
        backend._canonical_xml = {}
        return expected, rows, backend, controller

    def test_registered_default_aliases_require_complete_detached_definition_equality(self):
        expected, rows, backend, controller = self._registered_alias_fixture()
        original = copy.deepcopy(rows)
        for actual, sealed in zip(rows, expected["tasks"]):
            self.assertEqual(native._definition_identity(actual, transport=backend.transport, user_sid=backend.user_sid),
                             native._definition_identity(sealed, transport=backend.transport, user_sid=backend.user_sid))
        self.assertEqual(backend._project(rows), expected)
        flow = participant.prepare_flow(expected, expected, generation=GENERATION)
        self.assertEqual(controller.verify_final({"expected_postconditions": {"windows_scheduler_flow": flow}},
                                                transport=backend.transport)["tasks"], rows)
        self.assertEqual(rows, original, "projection must not rewrite observed or sealed rollback bytes")
        self.assertNotEqual(native.xml_identity(rows[0]["xml"]), native.xml_identity(expected["tasks"][0]["xml"]))

    def test_exact_raw_checkpoint_wins_over_another_equivalent_definition(self):
        expected, rows, backend, _ = self._registered_alias_fixture()
        before = scheduler.snapshot(rows)
        # Valid control: native read-only full compilation proves these two
        # representations equivalent; their exact snapshot identities differ.
        for raw, sealed in zip(rows, expected["tasks"]):
            self.assertEqual(native._definition_identity(raw, transport=backend.transport, user_sid=backend.user_sid),
                             native._definition_identity(sealed, transport=backend.transport, user_sid=backend.user_sid))
        self.assertNotEqual(before, expected)
        backend.plan = {"before": before, "after": expected}
        self.assertEqual(backend._project(rows), before)
        self.assertEqual(backend._project(expected["tasks"]), expected)
        self.assertEqual(backend.plan, {"before": before, "after": expected})

    def test_same_complete_definition_preparation_preserves_raw_xml_without_task_operations(self):
        expected, rows, backend, _ = self._registered_alias_fixture()
        before = scheduler.snapshot(rows)
        original = copy.deepcopy(before)
        plan = native.prepare(before, binding=BINDING, user_sid=backend.user_sid,
                              start_at="2026-10-27T03:00:00+08:00", transport=backend.transport)
        self.assertEqual(plan["before"], before)
        self.assertEqual(plan["after"], before)
        self.assertEqual(participant._operations(plan), [])
        self.assertEqual(before, original)

    def test_registered_alias_projection_never_hides_behavior_security_or_unknown_changes(self):
        expected, rows, backend, _ = self._registered_alias_fixture()
        original = copy.deepcopy(rows[0])
        def change_xml(row, path, value=None, *, attribute=False, append=False, remove=False):
            root = ET.fromstring(row["xml"])
            parts = path.split("/")
            element = root.find("/".join(native.NS + part for part in parts))
            if remove:
                parent = root.find("/".join(native.NS + part for part in parts[:-1]))
                parent.remove(element)
            elif append:
                parent = root.find("/".join(native.NS + part for part in parts[:-1]))
                element = ET.SubElement(parent, native.NS + parts[-1])
            if remove:
                pass
            elif attribute:
                element.set("extra", value)
            else:
                element.text = value
            row["xml"] = ET.tostring(root, encoding="unicode")
        changes = [lambda row: row.update(xml=row["xml"].replace("pythonw.exe", "foreign.exe")),
                   lambda row: change_xml(row, "Settings/Hidden", "false"),
                   lambda row: change_xml(row, "Settings/Unknown", "value", append=True),
                   lambda row: change_xml(row, "Settings", "changed", attribute=True),
                   lambda row: change_xml(row, "RegistrationInfo/SecurityDescriptor", "changed"),
                   lambda row: row.update(security_descriptor=row["security_descriptor"] + "changed"),
                   lambda row: change_xml(row, "Triggers/TimeTrigger/Repetition", remove=True),
                   lambda row: change_xml(row, "Triggers/TimeTrigger/Repetition/StopAtDurationEnd", "true", append=True),
                   lambda row: row.update(xml=row["xml"].replace("InteractiveToken", "S4U"))]
        for number, change in enumerate(changes):
            with self.subTest(change=number):
                row = copy.deepcopy(original)
                change(row)
                self.assertNotEqual(row, original, "negative fixture must actually change bytes")
                self.assertNotEqual(backend._project([row, *rows[1:]]), expected)

    def test_real_detached_definition_roundtrip_is_readonly(self):
        transport = native.PowerShellTransport()
        snapshot = desired()
        normalized = native.normalize_snapshot(snapshot, transport=transport, user_sid=SID)
        self.assertEqual(normalized, native.normalize_snapshot(normalized, transport=transport, user_sid=SID))
        for row in normalized["tasks"]:
            self.assertFalse(row["enabled"])
            self.assertEqual(native.execution_identity(row["xml"], user_sid=SID)["Command"], BINDING["pythonw"])

    def _bridge(self, *, case="ok", creation=False, deletion=False,
                old_runlevel_xml="<RunLevel>LeastPrivilege</RunLevel>"):
        # Execute the real PS script with an in-memory COM facade. The fixture
        # overrides New-Object, Get-ScheduledTask and Export-ScheduledTask so no
        # Task Scheduler mutation method can be reached in this process.
        import windows_secure_store
        sid = windows_secure_store.current_sid()
        rows = desired()["tasks"]
        rows = json.loads(json.dumps(rows).replace(SID, sid))
        row = copy.deepcopy(rows[0])
        for old in rows:
            old["xml"] = old["xml"].replace("<RunLevel>LeastPrivilege</RunLevel>", old_runlevel_xml)
        if creation:
            before = None
            rows = rows[1:]
        else:
            before = copy.deepcopy(rows[0])
            row["xml"] = row["xml"].replace('C' ':\\plugin\\runtime', 'C' ':\\plugin-new\\runtime')
        operation = {"name": row["name"], "operation_sha256": "a" * 64,
                     "before": before, "after": None if deletion else row}
        request = {"schema": "sulde-windows-scheduler-native-request-v1", "user_sid": sid,
                   "expected_rows": copy.deepcopy(rows), "operation": operation}
        fixture = {"request": request, "rows": rows, "case": case}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fixture_path = Path(temp.name) / "fixture.json"
        fixture_path.write_text(json.dumps(fixture, ensure_ascii=True), encoding="utf-8")
        harness = "$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'\n[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        harness += "$inputFixture = Get-Content -LiteralPath '" + str(fixture_path).replace("'", "''") + "' -Raw -Encoding UTF8 | ConvertFrom-Json\n"
        harness += (ROOT / "tests/fixtures/windows-scheduler-fake-service.ps1").read_text(encoding="utf-8")
        harness += "\n& '" + str(ROOT / "scripts/release/windows-scheduler-native.ps1").replace("'", "''") + "' -Mode replace\n"
        harness += "$detail = if ($Error.Count) { [string]$Error[0] } else { '' }; [Console]::Error.WriteLine((ConvertTo-Json -InputObject @{effects=$global:suldeFixtureEffects; detail=$detail} -Depth 10 -Compress))\n"
        powershell = Path(os.environ.get("SystemRoot", 'C' ':/Windows')) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-EncodedCommand",
            base64.b64encode(harness.encode("utf-16le")).decode()], input=json.dumps(request, ensure_ascii=True),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20, creationflags=0x08000000)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip(), result.stderr)
        metadata = json.loads(result.stderr)
        self.last_detail = metadata["detail"]
        return json.loads(result.stdout.lstrip("\ufeff")), metadata["effects"]

    def test_real_script_create_update_and_delete_use_bounded_api(self):
        for creation, deletion in ((True, False), (False, False), (False, True)):
            with self.subTest(creation=creation, deletion=deletion):
                reply, effects = self._bridge(creation=creation, deletion=deletion)
                self.assertEqual(reply["status"], "api_returned", self.last_detail)
                self.assertEqual(len(effects), 1)
                if deletion:
                    self.assertEqual(effects[0]["kind"], "delete")
                    self.assertEqual(effects[0]["flags"], 0)
                else:
                    self.assertEqual(effects[0]["kind"], "register")
                    self.assertEqual(effects[0]["flags"], 0x3A if creation else 0x3C)
                    self.assertEqual(effects[0]["logon_type"], 3)
                    self.assertTrue(effects[0]["security_descriptor"])

    def test_real_script_distinguishes_prestate_rejection_from_api_failure(self):
        reply, effects = self._bridge(case="foreign")
        self.assertEqual(reply["status"], "rejected_before_api")
        self.assertEqual(effects, [])
        reply, effects = self._bridge(case="api_failure")
        self.assertEqual(reply["status"], "outcome_unknown", self.last_detail)
        self.assertEqual(len(effects), 1)

    def test_real_script_accepts_omitted_old_runlevel_default(self):
        reply, effects = self._bridge(old_runlevel_xml="")
        self.assertEqual(reply["status"], "api_returned", self.last_detail)
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0]["flags"], 0x3C)
        self.assertEqual(effects[0]["logon_type"], 3)

    def test_real_script_still_rejects_explicit_bad_or_duplicate_runlevel(self):
        for value in ("", " ", "HighestAvailable", "unknown"):
            with self.subTest(value=value):
                reply, effects = self._bridge(old_runlevel_xml=f"<RunLevel>{value}</RunLevel>")
                self.assertEqual(reply["status"], "rejected_before_api", self.last_detail)
                self.assertEqual(effects, [])
        reply, effects = self._bridge(old_runlevel_xml="<RunLevel>LeastPrivilege</RunLevel>" * 2)
        self.assertEqual(reply["status"], "rejected_before_api", self.last_detail)
        self.assertEqual(effects, [])


if __name__ == "__main__":
    unittest.main()
