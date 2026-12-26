"""Bounded Task Scheduler adapter; no default installation/activation route.

The parent participant, exclusive generation lease and runtime verification
remain mandatory. Native prestate comparison is NOT an atomic service CAS.
Only formatting-equivalent XML is projected to sealed checkpoint bytes; all
leaf values, unknown nodes, attributes and security descriptors still matter.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import xml.etree.ElementTree as ET

import windows_scheduler as scheduler
import windows_scheduler_transaction as participant
from windows_scheduler_admission import require_deployment_admission

NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
NS = "{" + NAMESPACE + "}"
Error = scheduler.SchedulerError
JOBS = dict(zip(scheduler.DESIRED_LABELS, ("harvest", "distill", "embed")))
_BINDING_FIELDS = {"kb_home", "runtime_root", "runner", "runner_sha256", "pythonw",
                   "provider_executable", "generation"}


def _xml(value):
    if (type(value) is not str or len(value) > 1024 * 1024
            or "<!DOCTYPE" in value.upper() or "<!ENTITY" in value.upper()):
        raise Error("unsupported Windows task XML")
    try:
        root = ET.fromstring(value, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True)))
    except (ET.ParseError, ValueError) as error:
        raise Error("invalid Windows task XML") from error
    if root.tag != NS + "Task":
        raise Error("invalid Windows task XML namespace")
    return root


def xml_identity(value):
    root = _xml(value)
    def node(element):
        # Only XML element-only indentation is ignored. In particular leading
        # spaces in Arguments/Command/WorkingDirectory are not stripped.
        tag = element.tag if isinstance(element.tag, str) else (
            "#comment" if element.tag is ET.Comment else "#processing-instruction")
        text = element.text or ""
        if len(element) and not text.strip():
            text = ""
        tail = element.tail or ""
        if not tail.strip():
            tail = ""
        return [tag, sorted(element.attrib.items()), text, tail, [node(child) for child in element]]
    return hashlib.sha256(json.dumps(node(root), ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def execution_identity(xml, *, user_sid):
    root = _xml(xml)
    principals = root.findall(NS + "Principals")
    actions = root.findall(NS + "Actions")
    if (len(principals) != 1 or len(principals[0]) != 1
            or principals[0][0].tag != NS + "Principal"
            or len(actions) != 1 or len(actions[0]) != 1 or actions[0][0].tag != NS + "Exec"):
        raise Error("unsupported Windows task principal or action inventory")
    principal = principals[0][0]
    fields = {child.tag: child.text for child in principal}
    required = {NS + key for key in ("UserId", "LogonType")}
    if (len(fields) != len(principal)
            or set(fields) not in (required, required | {NS + "RunLevel"})
            or fields[NS + "UserId"] != user_sid or fields[NS + "LogonType"] != "InteractiveToken"
            or fields.get(NS + "RunLevel", "LeastPrivilege") != "LeastPrivilege"):
        raise Error("only current-user limited interactive Windows tasks are restorable")
    action = actions[0][0]
    if len({child.tag for child in action}) != len(action) or {child.tag for child in action} != {
            NS + key for key in ("Command", "Arguments", "WorkingDirectory")}:
        raise Error("unsupported Windows task Exec fields")
    if actions[0].get("Context") not in (None, principal.get("id")):
        raise Error("Windows task action principal differs")
    return {"user_sid": user_sid, "logon_type": 3,
            **{key: action.findtext(NS + key) or "" for key in ("Command", "Arguments", "WorkingDirectory")}}


def _path(value):
    if type(value) is not str or any(ord(c) < 32 or c in '\"<>|?*' for c in value):
        raise Error("Windows task path contains unsupported characters")
    path = PureWindowsPath(value)
    if (not re.fullmatch(r"[A-Za-z]:", path.drive) or not path.is_absolute()
            or str(path) != value or any(part in {".", ".."} or part.endswith((".", " "))
                                       or ":" in part for part in path.parts[1:])):
        raise Error("Windows task path is not canonical and local")
    return value


def desired_snapshot(before, *, binding, user_sid, start_at):
    """Build XML without registering it. New tasks stay disabled.

    Preserve existing schedules/settings/security descriptors. The caller must
    additionally bind these paths and hashes to its verified runtime before
    sealing the parent descriptor. This builder does not grant that authority.
    """
    scheduler.reconciliation_plan(before)
    if type(binding) is not dict or set(binding) != _BINDING_FIELDS:
        raise Error("Windows scheduler binding fields differ")
    for key in ("kb_home", "runtime_root", "runner", "pythonw", "provider_executable"):
        _path(binding[key])
    if (PureWindowsPath(binding["runner"]) != PureWindowsPath(binding["kb_home"]) / "bin/sulde-windows-task.py"
            or PureWindowsPath(binding["pythonw"]).name.casefold() != "pythonw.exe"
            or not re.fullmatch(r"[0-9a-f]{64}", binding["runner_sha256"])
            or not re.fullmatch(r"[^:\s]+:[0-9a-f]{64}", binding["generation"])
            or not re.fullmatch(r"S-1-5-21-\d+-\d+-\d+-\d+", user_sid)):
        raise Error("Windows scheduler executable/generation/user binding is invalid")
    try:
        start = datetime.fromisoformat(start_at)
        if start.tzinfo is None:
            raise ValueError("timezone missing")
    except (ValueError, TypeError) as error:
        raise Error("Windows scheduler trigger requires explicit zoned datetime") from error
    previous = {row["name"]: row for row in before["tasks"]}
    rows = []
    ET.register_namespace("", NAMESPACE)
    def add(parent, tag, text=None, **attributes):
        child = ET.SubElement(parent, NS + tag, attributes)
        child.text = text
        return child
    for name, job in JOBS.items():
        old = previous.get(name)
        enabled = old["enabled"] if old else False
        if old:
            execution_identity(old["xml"], user_sid=user_sid)
            if "security_descriptor" not in old:
                raise Error("Windows task security descriptor must be captured before update")
            root = _xml(old["xml"])
            security = old["security_descriptor"]
        else:
            root = ET.Element(NS + "Task", {"version": "1.2"})
            info = add(root, "RegistrationInfo")
            add(info, "URI", "\\" + name)
            add(info, "Author", user_sid)
            triggers = add(root, "Triggers")
            trigger = add(triggers, "CalendarTrigger" if job == "distill" else "TimeTrigger")
            if job != "distill":
                repetition = add(trigger, "Repetition")
                add(repetition, "Interval", "PT30M" if job == "harvest" else "PT5M")
                add(repetition, "StopAtDurationEnd", "false")
            add(trigger, "StartBoundary", start.isoformat())
            add(trigger, "Enabled", "true")
            if job == "distill":
                add(add(trigger, "ScheduleByDay"), "DaysInterval", "1")
            principal = add(add(root, "Principals"), "Principal", id="Author")
            add(principal, "UserId", user_sid)
            add(principal, "LogonType", "InteractiveToken")
            add(principal, "RunLevel", "LeastPrivilege")
            settings = add(root, "Settings")
            for tag, text in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                              ("StopIfGoingOnBatteries", "false"), ("StartWhenAvailable", "true"),
                              ("Enabled", "false"), ("Hidden", "true"), ("ExecutionTimeLimit",
                               {"harvest": "PT20M", "distill": "PT2H", "embed": "PT3M"}[job])):
                add(settings, tag, text)
            add(root, "Actions", Context="Author")
            # Native storage records the auto-inherited metadata bit even with
            # inheritance protected. Seal its exact representation up front;
            # existing task ACLs above are preserved verbatim.
            security = f"O:{user_sid}G:{user_sid}D:PAI(A;;FA;;;SY)(A;;FA;;;{user_sid})"
        actions = root.find(NS + "Actions")
        for child in list(actions):
            actions.remove(child)
        action = add(actions, "Exec")
        add(action, "Command", binding["pythonw"])
        add(action, "Arguments", (
            f'"{binding["runner"]}" --kb-home "{binding["kb_home"]}" '
            f'--runtime-root "{binding["runtime_root"]}" --generation "{binding["generation"]}" '
            f'--runner-sha256 "{binding["runner_sha256"]}" --provider "codex" '
            f'--provider-executable "{binding["provider_executable"]}" {job}'))
        add(action, "WorkingDirectory", binding["kb_home"])
        xml = ET.tostring(root, encoding="unicode")
        if old and xml_identity(xml) == xml_identity(old["xml"]):
            xml = old["xml"]
        execution_identity(xml, user_sid=user_sid)
        rows.append({"name": name, "path": "\\", "state": "Ready" if enabled else "Disabled",
                     "enabled": enabled, "xml": xml, "security_descriptor": security})
    return scheduler.snapshot(rows)


def normalize_snapshot(snapshot, *, transport, user_sid):
    """Compile detached definitions before sealing; preserve requested fields.

    Native default settings may be added, never substituted for an explicitly
    requested value. Actions, principals and triggers may not be multiplied.
    The resulting complete XML, not a relaxed comparator, enters the plan.
    """
    snapshot = scheduler.validate_snapshot(snapshot)
    def retains(source, compiled):
        if (source.tag != compiled.tag or any(compiled.get(k) != v for k, v in source.attrib.items())
                or (not len(source) and (source.text or "") != (compiled.text or ""))):
            return False
        source_children = list(source)
        compiled_children = list(compiled)
        default = {NS + "Principal": (NS + "RunLevel", "LeastPrivilege"),
                   NS + "TimeTrigger": (NS + "Enabled", "true"),
                   NS + "CalendarTrigger": (NS + "Enabled", "true"),
                   NS + "Repetition": (NS + "StopAtDurationEnd", "false")}.get(source.tag)
        if default and not any(child.tag == default[0] for child in source_children):
            defaults = [child for child in compiled_children if child.tag == default[0]]
            if (len(defaults) == 1 and defaults[0].text == default[1]
                    and not defaults[0].attrib and not len(defaults[0])):
                # Detached Windows definitions materialize these exact defaults.
                # Do not rewrite the old snapshot or ignore any other XML node.
                compiled_children = [child for child in compiled_children if child.tag != default[0]]
        if source.tag != NS + "Settings" and len(source_children) != len(compiled_children):
            return False
        for index, child in enumerate(source_children):
            ordinal = sum(earlier.tag == child.tag for earlier in source_children[:index])
            candidates = [item for item in compiled_children if item.tag == child.tag]
            if ordinal >= len(candidates) or not retains(child, candidates[ordinal]):
                return False
        return True
    rows = []
    for row in snapshot["tasks"]:
        execution_identity(row["xml"], user_sid=user_sid)
        reply = transport("normalize", {"xml": row["xml"]})
        if type(reply) is not dict or set(reply) != {"xml"} or type(reply["xml"]) is not str:
            raise Error("Windows scheduler detached definition reply is invalid")
        execution_identity(reply["xml"], user_sid=user_sid)
        if not retains(_xml(row["xml"]), _xml(reply["xml"])):
            raise Error("Windows scheduler normalization changed requested XML")
        rows.append({**row, "xml": reply["xml"]})
    return scheduler.snapshot(rows)


def _security_identity(value):
    """Complete native SD identity with one bounded leaf-allow alias.

    Only standard Allow ACEs with no inheritable flags may commute. Their full
    bytes (SID, access mask and inherited marker), count, owner/group, P and all
    other control bits remain exact. AI can differ only for that non-inheriting
    leaf case. Denies, object/callback ACEs, inheritable ACEs, null DACLs and
    unsupported descriptors retain strict identity, including order and AI.
    This never writes an ACL or changes a sealed raw descriptor/hash.
    """
    if not isinstance(value, str) or not value or len(value) > 65536:
        raise Error("Windows task security descriptor is invalid")
    if os.name != "nt":
        return ("strict", value)
    # The native SDDL converter may accept a valid prefix and ignore trailing
    # text. Normalize only this complete, simple leaf-allow grammar; every
    # other form keeps literal identity, including unsupported valid SDDL.
    trustee = r"(?:S-1-[0-9]+(?:-[0-9]+)+|[A-Z]{2})"
    mask = r"(?:0x[0-9a-fA-F]{1,8}|FA|FR|FW|FX|GA|GR|GW|GX)"
    ace = rf"\(A;(?:ID)?;{mask};;;{trustee}\)"
    if re.fullmatch(rf"O:{trustee}G:{trustee}D:P?(?:AI)?(?:{ace})+", value) is None:
        return ("strict", value)
    import ctypes as C
    from ctypes import wintypes as W
    import struct
    convert = C.WinDLL("advapi32", use_last_error=True).ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [W.LPCWSTR, W.DWORD, C.POINTER(C.c_void_p), C.POINTER(W.DWORD)]
    convert.restype = W.BOOL
    free = C.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes, free.restype = [C.c_void_p], C.c_void_p
    pointer, size = C.c_void_p(), W.DWORD()
    if not convert(value, 1, C.byref(pointer), C.byref(size)):
        raise Error("Windows task security descriptor cannot be parsed")
    try:
        if not 20 <= size.value <= 1024 * 1024:
            raise Error("Windows task security descriptor size is unsupported")
        raw = C.string_at(pointer, size.value)
    finally:
        free(pointer)
    revision, resource, control, owner, group, sacl, dacl = struct.unpack_from("<BBHIIII", raw)
    def region(offset, length):
        if offset < 20 or length < 0 or offset + length > len(raw):
            raise Error("Windows task security descriptor offsets are invalid")
        return raw[offset:offset + length]
    def sid(offset):
        if not offset:
            return None
        header = region(offset, 8)
        return region(offset, 8 + 4 * header[1]).hex()
    def acl(offset):
        if not offset:
            return None
        header = region(offset, 8)
        return region(offset, int.from_bytes(header[2:4], "little"))
    discretionary = acl(dacl)
    if discretionary is None:
        return ("strict", value)
    acl_revision, reserved, acl_size, count, reserved2 = struct.unpack_from("<BBHHH", discretionary)
    aces, position = [], 8
    for _ in range(count):
        if position + 4 > len(discretionary):
            raise Error("Windows task ACE header is invalid")
        kind, flags, length = struct.unpack_from("<BBH", discretionary, position)
        if length < 4 or position + length > len(discretionary):
            raise Error("Windows task ACE length is invalid")
        aces.append((kind, flags, discretionary[position:position + length].hex()))
        position += length
    leaf_allow = all(kind == 0 and flags & ~0x10 == 0 for kind, flags, _ in aces) and not control & 0x0100
    if leaf_allow:
        control &= ~0x0400  # AI has no inheritable ACE to propagate here; P is NEVER masked.
        permission = (acl_revision, reserved, acl_size, count, reserved2,
                      tuple(sorted(value for _, _, value in aces)), discretionary[position:].hex())
    else:
        permission = ("ordered", discretionary.hex())
    audit = acl(sacl)
    return (revision, resource, control, sid(owner), sid(group), None if audit is None else audit.hex(), permission)


def _security_equal(left, right):
    return left == right or _security_identity(left) == _security_identity(right)


def _definition_identity(row, *, transport, user_sid):
    """Compile the full definition, retaining source fields and separate SDDL.

    Registered exports omit SDK defaults that detached definitions materialize.
    The API may also echo the separately sealed SDDL into RegistrationInfo.
    That echo is removable only if its complete permission identity equals the
    row's actual SDDL under the bounded native leaf-allow alias above.
    No raw snapshot, XML identity, field value or descriptor digest is changed.
    """
    root = _xml(row["xml"])
    registration = root.findall(NS + "RegistrationInfo")
    if len(registration) != 1 or "security_descriptor" not in row:
        raise Error("Windows task definition/SDDL binding is unavailable")
    descriptors = registration[0].findall(NS + "SecurityDescriptor")
    if len(descriptors) > 1:
        raise Error("Windows task XML security descriptor is duplicated")
    for descriptor in descriptors:
        if (not _security_equal(descriptor.text, row["security_descriptor"]) or descriptor.attrib or len(descriptor)
                or (descriptor.tail or "").strip()):
            raise Error("Windows task XML security descriptor changed")
        registration[0].remove(descriptor)
    if user_sid is None:
        from windows_secure_store import current_sid
        user_sid = current_sid()
    normalized = normalize_snapshot(scheduler.snapshot([{**row, "xml": ET.tostring(root, encoding="unicode")}]),
                                    transport=transport, user_sid=user_sid)
    return xml_identity(normalized["tasks"][0]["xml"])


def project_snapshot(observed, states, *, transport, user_sid=None, canonical_cache=None):
    """Project only complete equivalent native definitions to sealed XML bytes.

    Non-XML fields remain exact except the bounded complete-SD alias above.
    Owner, permissions, inheritance/protection and enabled/state remain exact. Observed
    definitions are compiled afresh; only immutable checkpoint results may be
    reused. Unsupported/changed definitions stay raw and fail normal prestate
    comparison. This grants neither a task write nor an unknown-effect retry.
    """
    observed = scheduler.validate_snapshot(observed)
    cache = {} if canonical_cache is None else canonical_cache
    sealed_rows = [row for state in states for row in state["tasks"]]
    rows = []
    for row in observed["tasks"]:
        projected = dict(row)
        # Multiple checkpoints can represent the same complete definition.
        # An exact observation already has an identity: never rewrite it to
        # another checkpoint merely because its compiled XML is equivalent.
        if row in sealed_rows:
            rows.append(projected)
            continue
        observed_identity = None
        for sealed in sorted(sealed_rows, key=lambda candidate: candidate["xml"] != row["xml"]):
            if ({key: value for key, value in row.items() if key not in {"xml", "security_descriptor"}}
                    != {key: value for key, value in sealed.items() if key not in {"xml", "security_descriptor"}}):
                continue
            try:
                if not _security_equal(row.get("security_descriptor"), sealed.get("security_descriptor")):
                    continue
            except Error:
                continue
            equivalent = xml_identity(row["xml"]) == xml_identity(sealed["xml"])
            if not equivalent:
                try:
                    if observed_identity is None:
                        observed_identity = _definition_identity(row, transport=transport, user_sid=user_sid)
                    key = (sealed["xml"], sealed.get("security_descriptor"))
                    if key not in cache:
                        cache[key] = _definition_identity(sealed, transport=transport, user_sid=user_sid)
                    equivalent = observed_identity == cache[key]
                except Error:
                    equivalent = False
            if equivalent:
                projected["xml"] = sealed["xml"]
                if "security_descriptor" in sealed:
                    projected["security_descriptor"] = sealed["security_descriptor"]
                break
        rows.append(projected)
    return scheduler.snapshot(rows)


def prepare(before, *, binding, user_sid, start_at, transport):
    """Read-only native plan preparation, for the parent's sealed descriptor.

    Refuse unrestorable legacy identities before any installer effect. Runtime
    byte/executable binding is a separate caller prerequisite; this result
    does not authorize installation or enable any newly introduced task.
    """
    before = scheduler.validate_snapshot(before)
    for row in before["tasks"]:
        execution_identity(row["xml"], user_sid=user_sid)
        if "security_descriptor" not in row:
            raise Error("Windows scheduler rollback security descriptor is missing")
    desired = desired_snapshot(before, binding=binding, user_sid=user_sid, start_at=start_at)
    after = normalize_snapshot(desired, transport=transport, user_sid=user_sid)
    # Do not create a synthetic operation for serialization-only changes.
    old = {row["name"]: row for row in before["tasks"]}
    rows = []
    for row in after["tasks"]:
        previous = old.get(row["name"])
        if (previous is not None
                and {key: value for key, value in previous.items() if key != "xml"}
                == {key: value for key, value in row.items() if key != "xml"}):
            equivalent = xml_identity(previous["xml"]) == xml_identity(row["xml"])
            if not equivalent:
                equivalent = (_definition_identity(previous, transport=transport, user_sid=user_sid)
                              == _definition_identity(row, transport=transport, user_sid=user_sid))
            if equivalent:
                row = {**row, "xml": previous["xml"]}
        rows.append(row)
    return participant.prepare(before, scheduler.snapshot(rows), generation=binding["generation"])


class PowerShellTransport:
    """Fixed script + stdin JSON, no interpolated commands or task start API."""
    def __init__(self, *, runner=None):
        self.runner = runner or self._run

    @staticmethod
    def _run(command, **kwargs):
        # PowerShell startup/parser errors can precede UTF-8 initialization.
        # Decode the protocol strictly, but retain pre-start diagnostics rather
        # than raising inside subprocess's reader thread and losing stderr.
        payload = kwargs.pop("input", "")
        result = subprocess.run(command, input=payload.encode("utf-8"), capture_output=True,
                                creationflags=0x08000000 if os.name == "nt" else 0, **kwargs)
        try:
            stderr = result.stderr.decode("utf-8")
        except UnicodeDecodeError:
            stderr = result.stderr.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace")
        return subprocess.CompletedProcess(result.args, result.returncode, result.stdout.decode("utf-8"), stderr)

    def __call__(self, mode, request=None):
        if mode not in {"inventory", "normalize", "replace"}:
            raise Error("unsupported Windows scheduler transport mode")
        system = Path(os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or 'C' ':/Windows')
        command = [str(system / "System32/WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile",
                   "-NonInteractive", "-File", str(Path(__file__).with_name("windows-scheduler-native.ps1")),
                   "-Mode", mode]
        result = self.runner(command, input=json.dumps(request, ensure_ascii=True), timeout=30, check=False)
        if result.returncode != 0 or len(result.stdout) > 8 * 1024 * 1024:
            raise Error("Windows scheduler transport failed; effect outcome unknown: " + result.stderr[-1000:])
        try:
            return json.loads(result.stdout.lstrip("\ufeff"))
        except (ValueError, UnicodeError) as error:
            raise Error("Windows scheduler transport reply invalid; effect outcome unknown") from error


class Backend:
    """Parent-bound adapter for participant.apply/restore, never a free write API."""
    def __init__(self, transaction, *, kb_home, transport, user_sid, component=None):
        self.transaction = transaction
        self.kb_home = Path(kb_home)
        if transaction.recovery_root != self.kb_home / ".install-recovery":
            raise Error("Windows scheduler parent KB binding differs")
        self.component = component
        self.plan = participant.plan_for(transaction.descriptor["expected_postconditions"], component)
        self.transport = transport
        self.user_sid = user_sid
        self._canonical_xml = {}
        for snapshot in (self.plan["before"], self.plan["after"]):
            for row in snapshot["tasks"]:
                execution_identity(row["xml"], user_sid=user_sid)
                if "security_descriptor" not in row:
                    raise Error("Windows scheduler rollback security descriptor is missing")

    def _project(self, raw):
        return project_snapshot(scheduler.snapshot(raw), (self.plan["before"], self.plan["after"]),
                                transport=self.transport, user_sid=self.user_sid,
                                canonical_cache=self._canonical_xml)

    def observe(self):
        return self._project(self.transport("inventory"))

    def replace(self, *, expected, operation):
        try:
            require_deployment_admission(self.kb_home)
            forward = operation.get("direction") == "forward"
            phase = participant.forward_phase(self.component) if forward else "rollback_started"
            _, plan = participant._bind(self.transaction, phase, self.component)
            operations = participant._operations(plan)
            candidates = operations if forward else [participant._reverse(op) for op in operations]
            if operation not in candidates:
                raise Error("Windows scheduler operation is not in the sealed parent plan")
            before_row = next((row for row in expected["tasks"] if row["name"] == operation["name"]), None)
            if before_row != operation["before"]:
                raise Error("Windows scheduler operation prestate differs")
            raw = self.transport("inventory")
            scheduler.verify_prestate(expected, self._project(raw))
            scheduler.reconciliation_plan(scheduler.snapshot(raw))
            require_deployment_admission(self.kb_home)
        except Exception as error:
            raise participant.NoMutation("Windows scheduler rejected before native API: " + str(error)) from error
        request = {"schema": "sulde-windows-scheduler-native-request-v1", "expected_rows": raw,
                   "operation": operation, "user_sid": self.user_sid}
        try:
            reply = self.transport("replace", request)
        except Exception as error:
            raise Error("Windows scheduler native effect outcome unknown; retain evidence") from error
        if (type(reply) is not dict or set(reply) != {"status", "operation_sha256"}
                or any(type(value) is not str for value in reply.values())
                or reply["operation_sha256"] != operation["operation_sha256"]):
            raise Error("Windows scheduler native acknowledgement invalid; outcome unknown")
        if reply["status"] == "rejected_before_api":
            raise participant.NoMutation("Windows scheduler prestate changed before native API")
        if reply["status"] != "api_returned":
            raise Error("Windows scheduler native effect outcome unknown; retain evidence")
        return {"schema": participant.ACK_SCHEMA, "operation_sha256": operation["operation_sha256"]}
