"""One fixed projection target with a private CPython input tree and native I/O boundary.

This is not a Python purity checker. Only the reviewed bundled projection/driver
is eligible. Unsupported interpreter layouts and native boundaries stay unavailable.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from platform_runtime import PlatformUnavailable, require_backend


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)

MODE = "sealed-python-macos-v1"
TARGET = "requirement-projection-v1"
ROOT = Path(__file__).resolve().parents[2]
# A source change requires an explicit deterministic-target review, not merely
# another passing run. This registration is code-reviewed with the two files.
REGISTERED = {
    "requirement_projection.py": "b645c5b942dfbe7e7401dbfff72a888defede3b8b92f18cc0fdd840dd21f4663",
    "sealed_projection_driver.py": "3d12110e779e952755bd9eef9b7b8f6cba4e6d119bafe537d274926628069ac6",
}
STDLIB = ("_collections_abc.py", "abc.py", "codecs.py", "collections/__init__.py", "copyreg.py",
          "encodings/__init__.py", "encodings/aliases.py", "encodings/utf_8.py", "encodings/ascii.py",
          "enum.py", "functools.py", "io.py", "json/__init__.py", "json/decoder.py", "json/encoder.py",
          "json/scanner.py", "keyword.py", "operator.py", "re.py", "reprlib.py", "sre_compile.py",
          "sre_constants.py", "sre_parse.py", "types.py")
SYSTEM = ("/usr/lib/", "/System/Library/Frameworks/", "/System/Library/PrivateFrameworks/")


class Unavailable(ValueError):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def file_bytes(path, limit=16 * 1024 * 1024):
    try:
        backend = require_backend("regular_file")
    except PlatformUnavailable as error:
        raise Unavailable(str(error)) from error
    if backend == "windows":
        _ec = _load_sibling("engineering_contract", "engineering_contract.py")
        DEFAULT_LIMITS, EvaluationBudget = _ec.DEFAULT_LIMITS, _ec.EvaluationBudget
        read_bytes = _load_sibling("windows_source_io", "windows_source_io.py").read_bytes
        target = Path(path).absolute()
        budget = EvaluationBudget(time.monotonic() + 2, limits={**DEFAULT_LIMITS, "read_bytes": limit})
        return read_bytes(target.parent, target.name, budget,
                          max_bytes=limit, limit_error=Unavailable)[0]
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit or before.st_nlink != 1:
            raise Unavailable("unsafe or oversized sealed input")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        after = os.fstat(fd)
        stamp = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if len(data) != before.st_size or stamp(before) != stamp(after):
            raise Unavailable("sealed input changed during read")
        return data
    finally:
        os.close(fd)


def toolchain():
    if sys.platform != "darwin" or sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 10):
        raise Unavailable("this initial adapter requires the selected macOS CPython 3.10")
    executable = Path(sys.executable).resolve()
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    sockets = sorted((stdlib / "lib-dynload").glob("_socket.*.so"))
    if len(sockets) != 1:
        raise Unavailable("native socket probe dependency is ambiguous")
    binaries, aliases, pending = {}, {}, [executable, sockets[0]]
    while pending:
        requested = pending.pop()
        path = requested.resolve()
        if requested != path:
            aliases[requested] = path
        if path in binaries:
            continue
        if len(binaries) >= 12:
            raise Unavailable("native dependency closure exceeds bound")
        binaries[path] = file_bytes(path)
        result = subprocess.run(["/usr/bin/otool", "-L", str(path)], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=5, check=True,
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        for line in result.stdout.splitlines()[1:]:
            name = line.strip().split(" (compatibility version", 1)[0]
            if name.startswith(SYSTEM):
                continue
            if not name.startswith("/"):
                raise Unavailable("unresolved native loader dependency")
            pending.append(Path(name))
    for alias, target in aliases.items():
        binaries[alias] = binaries[target]
    sources = {"lib/python3.10/" + name: file_bytes(stdlib / name) for name in STDLIB}
    for name in ("requirement_projection.py", "sealed_projection_driver.py"):
        sources[name] = file_bytes(ROOT / "scripts/kb" / name)
        if sha(sources[name]) != REGISTERED[name]:
            raise Unavailable("fixed target registration changed: " + name)
    os_build = subprocess.run(["/usr/bin/sw_vers", "-buildVersion"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=5, check=True,
                              env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).stdout.strip()
    identity = {"mode": MODE, "target": TARGET, "python": sys.version,
                "os_build": os_build, "machine": os.uname().machine,
                "files": {name: sha(data) for name, data in sources.items()},
                "binaries": {sha(str(path).encode()): sha(data) for path, data in binaries.items()},
                "adapter": sha(file_bytes(Path(__file__))),
                "platform_rules_sha256": sha(file_bytes(ROOT / "scripts/kb/platform_runtime.py")),
                "validator_sha256": sha(file_bytes(ROOT / "scripts/kb/verification_plan.py")),
                "sandbox": sha(file_bytes(Path("/usr/bin/sandbox-exec"))),
                "environment": {"PYTHONHASHSEED": "0", "PYTHONUTF8": "1", "LC_ALL": "C",
                                "PYTHONHOME": "<snapshot>", "HOME": "<snapshot>"},
                "argv": ["<selected-python>", "-S", "-B", "<snapshot>/sealed_projection_driver.py", "<fixture>"]}
    return executable, binaries, sources, identity


def snapshot(directory, sources, fixture):
    directory.mkdir(mode=0o700)
    files = {**sources, "fixture.json": fixture, "readable-canary.txt": b"declared-input"}
    for name, data in files.items():
        if os.name == "nt":
            from contextlib import closing
            relative_path = _load_sibling("engineering_contract", "engineering_contract.py").relative_path
            ensure_private_directory = _load_sibling("windows_secure_store", "windows_secure_store.py").ensure_private_directory
            name = relative_path(name)
        path = directory / name
        if os.name == "nt":
            with closing(ensure_private_directory(path.parent)) as parent:
                parent.publish(path.name, data)
        else:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with path.open("xb") as stream:
                stream.write(data)
        # The canary remains owner-writable, so a denial proves the native policy.
        # Windows uses private ACLs plus read-only attributes for this snapshot,
        # NOT a claim that the macOS execution policy/toolchain is available.
        path.chmod(0o600 if name == "readable-canary.txt" else 0o400)
    return {name: sha(data) for name, data in files.items()}


def profile(directory, files, executable, binaries):
    quote = lambda value: json.dumps(str(value), ensure_ascii=True)
    readable = sorted({str(directory / name) for name in files} | {str(p) for p in binaries})
    parents = {str(p) for name in readable for p in Path(name).parents}
    # Runtime bases here are on macOS's sealed system volume; build identity is bound.
    system = ["/usr/lib", "/System/Library/Frameworks", "/System/Library/PrivateFrameworks",
              "/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld"]
    parents.update(str(p) for base in system for p in Path(base).parents)
    snapshot_dirs = sorted(p for p in parents if Path(p) == directory or directory in Path(p).parents)
    native_probe_dirs = sorted({str(p.parent) for p in binaries if p.name.startswith("_socket.")})
    return "\n".join([
        "(version 3)", "(deny default)", "(allow sysctl-read)",
        "(allow syscall*)",
        f"(allow process-exec (literal {quote(executable)}))",
        f"(allow file-test-existence (subpath {quote(directory)}))",
        "(allow file-read-metadata file-test-existence " + " ".join(f"(literal {quote(p)})" for p in sorted(parents)) + ")",
        "(allow file-read-data " + " ".join(f"(literal {quote(p)})" for p in snapshot_dirs + native_probe_dirs) + ")",
        "(allow file-read* file-test-existence file-map-executable " + " ".join(f"(literal {quote(p)})" for p in readable) + ")",
        "(allow file-read* file-test-existence file-map-executable " + " ".join(f"(subpath {quote(p)})" for p in system) + ")",
        '(allow file-read* (literal "/"))',
        '(allow system-fcntl (fcntl-command F_ADDFILESIGS_RETURN F_CHECK_LV F_GETPATH F_GETFD F_SETFD F_GETFL F_SETFL F_DUPFD_CLOEXEC))',
        '(allow system-mac-syscall (require-all (mac-policy-name "Sandbox") (mac-syscall-number 2)))',
        '(allow file-read* (literal "/dev/null"))',
        f'(allow file-write* (subpath {quote(directory.parent / "output")}))',
        f'(allow file-read-metadata (subpath {quote(directory.parent / "output")}))',
    ])


def command(directory, policy, executable, *args):
    return ["/usr/bin/sandbox-exec", "-p", policy, str(executable), "-S", "-B",
            str(directory / "sealed_projection_driver.py"), *map(str, args)]


def execute(directory, policy, executable, *args):
    output = directory.parent / "output"
    output.mkdir(mode=0o700, exist_ok=True)
    name = uuid.uuid4().hex
    stdout, stderr = output / (name + ".out"), output / (name + ".err")
    timed_out = False
    with stdout.open("xb") as out, stderr.open("xb") as err:
        with subprocess.Popen(command(directory, policy, executable, *args), cwd=directory,
                                   env={"PYTHONHOME": str(directory), "HOME": str(directory),
                                        "PYTHONHASHSEED": "0", "PYTHONUTF8": "1", "LC_ALL": "C"},
                                   stdout=out, stderr=err) as process:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                timed_out = True
                process.kill()
                process.wait()
    completed = subprocess.CompletedProcess(process.args, process.returncode,
                                            file_bytes(stdout, 65536), file_bytes(stderr, 65536))
    completed.timed_out = timed_out
    return completed


def preflight(directory, policy, executable, outside):
    readable = directory / "readable-canary.txt"
    forbidden_write = outside.with_name(outside.name + ".write")
    native_socket = sorted(Path(sysconfig.get_path("stdlib")).resolve().joinpath("lib-dynload").glob("_socket.*.so"))
    if len(native_socket) != 1:
        raise Unavailable("native socket probe dependency changed")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=1):
            accepted, _ = server.accept()
            accepted.close()
        result = execute(directory, policy, executable, "--probe", readable, outside,
                         forbidden_write, server.getsockname()[1], native_socket[0].resolve())
    expected = {"allowed_read": True, "denied": ["outside-read", "input-write", "outside-write", "network"]}
    if (result.returncode or json.loads(result.stdout) != expected or forbidden_write.exists()
            or readable.read_bytes() != b"declared-input"):
        raise Unavailable("native boundary did not pass: " + json.dumps({
            "returncode": result.returncode, "stdout": result.stdout.decode("utf-8", "replace")[:1000],
            "stderr": result.stderr.decode("utf-8", "replace")[-4000:]}))
    return expected


def unchanged(directory, files):
    names = {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file() or p.is_symlink()}
    return names == set(files) and all(sha(file_bytes(directory / name)) == checksum for name, checksum in files.items())


def _read(root, path, limit=65536):
    EvaluationBudget = _load_sibling("engineering_contract", "engineering_contract.py").EvaluationBudget
    read_bytes = _load_sibling("requirement_evidence", "requirement_evidence.py").read_bytes
    return read_bytes(root, path, EvaluationBudget(time.monotonic() + 2), max_bytes=limit)


def _time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp lacks timezone")
    return parsed


def _history_names(evidence_dir):
    names = []
    with os.scandir(evidence_dir) as entries:
        for entry in entries:
            if len(names) >= 500:
                raise ValueError("history_scan_limit")
            names.append(entry.name)
    return sorted(names)


class _HistoryReads:
    """Optimistic read-set validation, not a filesystem transaction."""
    def __init__(self, root, directory):
        self.root, self.directory = root, directory
        self.names = None
        self.files = {}

    def read(self, root, path):
        data = _read(root, path)
        self.files[path] = sha(data)
        return data

    def unchanged(self):
        try:
            return (self.names == _history_names(self.directory)
                    and all(sha(_read(self.root, path)) == checksum for path, checksum in self.files.items()))
        except (OSError, ValueError):
            return False


def _pending_identity(pending, name, current):
    relative_path = _load_sibling("engineering_contract", "engineering_contract.py").relative_path
    binding_identity = _load_sibling("requirement_evidence", "requirement_evidence.py").identity
    EVIDENCE_SCHEMA = _load_sibling("verification_plan", "verification_plan.py").EVIDENCE_SCHEMA
    if (type(pending) is not dict or pending.get("schema") != EVIDENCE_SCHEMA
            or pending.get("run_id") != name or pending.get("status") != "pending"
            or pending.get("complete") is not False):
        return False
    key, inputs = pending["sealed_key"], pending["input_identity_before"]
    is_sha = lambda value: type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    # Validate attribution before skipping another key; otherwise damaged pending
    # history could conceal a newer incomplete execution behind an older green.
    return (is_sha(key) and type(inputs) is dict
            and set(inputs) == {"binding", "fixture", "fixture_path", "runtime"}
            and sha(canonical(inputs)) == key and is_sha(inputs["fixture"])
            and binding_identity(pending["binding"]) == inputs["binding"]
            and relative_path(inputs["fixture_path"]) == inputs["fixture_path"]
            and type(inputs["runtime"]) is dict and inputs["runtime"].get("mode") == MODE
            and inputs["runtime"].get("target") == TARGET
            and pending["input_closure"] == MODE and pending["adapter"] == "projection-assert-v1"
            and pending["inputs"] == [{"path": inputs["fixture_path"], "sha256": inputs["fixture"]}]
            and _time(pending["started_at"]) <= current)


def _latest(root, evidence_dir, key, identity, current, *, history=None):
    """Incomplete or unattributable history loses reuse, never execution permission."""
    matches = []
    read = history.read if history is not None else _read
    try:
        names = _history_names(evidence_dir)
        if history is not None:
            history.names = names
        for name in names:
            if name in {"checks", ".reuse-locks"}:
                continue
            if len(name) != 32 or any(c not in "0123456789abcdef" for c in name):
                return None, "unknown_history"
            base = (evidence_dir / name).relative_to(root).as_posix()
            pending = json.loads(read(root, base + "/pending.json"))
            if not _pending_identity(pending, name, current):
                return None, "unattributable_history"
            if pending["sealed_key"] != key:
                continue
            try:
                row = json.loads(read(root, base + "/evidence.json"))
            except FileNotFoundError:
                return None, "pending_execution"
            if (type(row) is not dict or any(row[field] != value for field, value in pending.items()
                                           if field not in {"status", "complete"})):
                return None, "history_identity_mismatch"
            started, ended = _time(row["started_at"]), _time(row["ended_at"])
            if not started <= ended <= current:
                return None, "history_time_invalid"
            matches.append((started, row))
        if not matches:
            return None, "no_matching_execution"
        latest = max(t for t, _ in matches)
        selected = [r for t, r in matches if t == latest]
        for row in selected:
            if (row["status"] != "passed" or row["complete"] is not True or row["exit_code"] != 0
                    or row["input_stable"] is not True or row["collection_complete"] is not True
                    or row["input_identity_before"] != identity or row["input_identity_after"] != identity
                    or row["case_count"] != 3 or row["case_coverage"] != "observed-cases"
                    or row["restricted_reuse"]["status"] != "available"
                    or row["restricted_reuse"]["mode"] != MODE or row["restricted_reuse"]["target"] != TARGET
                    or not current < _time(row["expires_at"]) <= _time(row["ended_at"]) + timedelta(days=30)):
                return None, "latest_not_reusable"
            base = (evidence_dir / row["run_id"]).relative_to(root).as_posix()
            if row["log"]["path"] != base + "/output.log":
                return None, "log_path_invalid"
            log = read(root, row["log"]["path"])
            if sha(log) != row["log"]["sha256"]:
                return None, "log_changed"
            result = json.loads(log)
            if _cases(result) != row["cases"] or any(c["outcome"] != "passed" for c in row["cases"]):
                return None, "observations_changed"
            if row["restricted_reuse"]["preflight"] != _PROOF:
                return None, "native_proof_missing"
        return selected[-1], "matching_complete_execution"
    except (OSError, ValueError, KeyError, TypeError):
        return None, "unreadable_history"


_PROOF = {"allowed_read": True, "denied": ["outside-read", "input-write", "outside-write", "network"]}


def _cases(result):
    digest = _load_sibling("engineering_contract", "engineering_contract.py").digest
    if (result["schema"] != "sulde-sealed-projection-result-v1"
            or sorted(c["id"] for c in result["cases"]) != ["counterexample", "normal", "version-change"]):
        raise ValueError("invalid fixed target result")
    observations = []
    for case in result["cases"]:
        if type(case["passed"]) is not bool or case["passed"] != (case["actual"] == case["expected"]):
            raise ValueError("invalid projection assertion")
        observations.append({"id": TARGET + "." + case["id"], "outcome": "passed" if case["passed"] else "failed",
                             "assertions": [{"method": "assertEqual", "actual_sha256": digest(case["actual"]),
                                             "expected_sha256": digest(case["expected"]), "passed": case["passed"]}]})
    return observations


def _runtime_inputs():
    return [{"path": "scripts/kb/" + name, "sha256": sha(file_bytes(ROOT / "scripts/kb" / name))}
            for name in ("sealed_projection.py", "sealed_projection_driver.py", "requirement_projection.py", "platform_runtime.py")]


def run(selected, *, root, evidence_dir, reuse=True):
    """Explicit fixed-target execution or a reference to an intact prior execution."""
    _ec = _load_sibling("engineering_contract", "engineering_contract.py")
    digest, relative_path = _ec.digest, _ec.relative_path
    _re = _load_sibling("requirement_evidence", "requirement_evidence.py")
    _directory, binding_identity, workspace_key = _re._directory, _re.identity, _re.workspace_key
    _vp = _load_sibling("verification_plan", "verification_plan.py")
    _publish, PLAN_SCHEMA, EVIDENCE_SCHEMA = _vp._publish, _vp.PLAN_SCHEMA, _vp.EVIDENCE_SCHEMA

    root, evidence_dir = root.absolute(), evidence_dir.absolute()
    fixture_name = relative_path(selected["fixture"])
    expected_argv = [sys.executable, "-S", "-B", str(ROOT / "scripts/kb/sealed_projection_driver.py"), fixture_name]
    if (selected.get("schema") != PLAN_SCHEMA or selected.get("reuse_mode") != MODE
            or selected.get("reuse_target") != TARGET or selected.get("adapter") != "projection-assert-v1"
            or selected.get("argv") != expected_argv or selected.get("cwd", ".") != "."
            or selected.get("targets") != [TARGET] or selected.get("inputs") != [fixture_name]
            or binding_identity(selected["binding"])["workspace_key"] != workspace_key(root)):
        raise ValueError("plan does not name the registered fixed target")
    base = evidence_dir.relative_to(root).as_posix()
    fd = _directory(root, base, create=True)
    os.close(fd)
    fd = _directory(root, base + "/checks", create=True)
    os.close(fd)
    started = time.monotonic()
    check_id = uuid.uuid4().hex
    now = lambda: datetime.now(timezone.utc)
    check = {"schema": "sulde-test-reuse-check-v1", "check_id": check_id, "mode": MODE, "target": TARGET,
             "started_at": now().isoformat(), "execution_count_increment": 0}
    try:
        fixture = _read(root, fixture_name)
        executable, binaries, sources, runtime = toolchain()
        inputs = {"binding": binding_identity(selected["binding"]), "fixture": sha(fixture),
                  "fixture_path": fixture_name, "runtime": runtime}
        key = sha(canonical(inputs))
        with tempfile.TemporaryDirectory(prefix="sulde-sealed-") as temporary:
            parent = Path(temporary).resolve()
            directory = parent / "input"
            files = snapshot(directory, sources, fixture)
            policy = profile(directory, files, executable, binaries)
            outside = parent / "outside.txt"
            outside.write_bytes(b"undeclared-probe")
            proof = preflight(directory, policy, executable, outside)
            import fcntl
            lock_dir = _directory(root, base + "/.reuse-locks", create=True)
            try:
                flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                try:
                    # Distinguish winning creation from opening a peer's lock.
                    # Concurrent non-exclusive O_CREAT can return ENOENT on
                    # the supported host even while the peer creates the file.
                    lock_fd = os.open(key + ".lock", flags | os.O_CREAT | os.O_EXCL,
                                      0o600, dir_fd=lock_dir)
                except FileExistsError:
                    lock_fd = os.open(key + ".lock", flags, dir_fd=lock_dir)
            finally:
                os.close(lock_dir)
            with os.fdopen(lock_fd, "r+b") as lock:
                metadata = os.fstat(lock.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise Unavailable("unsafe scoped reuse lock")
                deadline = time.monotonic() + 6
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise Unavailable("same-target execution still active")
                        time.sleep(0.01)
                history = _HistoryReads(root, evidence_dir)
                prior, reason = _latest(root, evidence_dir, key, inputs, now(), history=history) if reuse else (None, "reuse_disabled")
                # Recheck original inputs as well as the private snapshot after native proof/history reads.
                if (toolchain()[3] != runtime or _read(root, fixture_name) != fixture
                        or not unchanged(directory, files)):
                    raise Unavailable("inputs changed before reuse or execution")
                if prior is not None and not history.unchanged():
                    prior, reason = None, "history_changed_before_reuse"
                if prior is not None:
                    check.update(status="reused", reason=reason, original_run_id=prior["run_id"],
                                 original_evidence=base + "/" + prior["run_id"] + "/evidence.json",
                                 duration_seconds=time.monotonic() - started, sealed_key=key)
                    _publish(evidence_dir / "checks" / (check_id + ".json"), check)
                    return 0, {**prior, "reused": True, "original_run_reused": prior["run_id"],
                               "execution_count_increment": 0, "reuse_check": check}
                run_id = uuid.uuid4().hex
                run_dir = evidence_dir / run_id
                run_dir.mkdir(mode=0o700)
                row = {"schema": EVIDENCE_SCHEMA, "run_id": run_id, "binding": selected["binding"],
                       "sealed_key": key, "input_identity_before": inputs, "status": "pending", "complete": False,
                       "started_at": now().isoformat(), "plan_sha256": digest(selected),
                       "command_sha256": digest(expected_argv), "cwd": ".", "inputs": [{"path": fixture_name, "sha256": sha(fixture)}],
                       "input_closure": MODE, "runtime_inputs": _runtime_inputs(),
                       "validator_sha256": sha(file_bytes(ROOT / "scripts/kb/verification_plan.py")),
                       "adapter": "projection-assert-v1", "risk": selected.get("risk", "unknown"), "tests": [TARGET],
                       "restricted_reuse": {"status": "available", "mode": MODE, "target": TARGET, "preflight": proof}}
                _publish(run_dir / "pending.json", row)
                check.update(pending_run_id=run_id, execution_count_increment=None)
                completed = execute(directory, policy, executable, directory / "fixture.json")
                log = completed.stdout
                with (run_dir / "output.log").open("xb") as stream:
                    stream.write(log)
                    stream.flush()
                    os.fsync(stream.fileno())
                with (run_dir / "stderr.log").open("xb") as stream:
                    stream.write(completed.stderr)
                cases, diagnostic = [], None
                try:
                    cases = _cases(json.loads(log))
                except (ValueError, KeyError, TypeError):
                    diagnostic = "invalid_projection_output"
                if getattr(completed, "timed_out", False):
                    diagnostic = "timeout"
                stable = (toolchain()[3] == runtime and _read(root, fixture_name) == fixture and unchanged(directory, files))
                ended = now()
                success = completed.returncode == 0 and stable and diagnostic is None and all(c["outcome"] == "passed" for c in cases)
                row.update(status="passed" if success else "failed", complete=diagnostic is None,
                           cases=cases, case_count=len(cases), collection_complete=bool(cases) and diagnostic is None, case_coverage="observed-cases" if cases else "unknown",
                           assertion_semantics="not_inferred", input_stable=stable, input_identity_after=inputs if stable else None,
                           exit_code=completed.returncode, diagnostic=diagnostic, ended_at=ended.isoformat(),
                           expires_at=(ended + timedelta(days=30)).isoformat(), duration_seconds=time.monotonic() - started,
                           execution_environment={"status": "observed", "identity": sha(canonical(runtime))},
                           log={"path": (run_dir / "output.log").relative_to(root).as_posix(), "sha256": sha(log)},
                           reused=False, execution_count_increment=1, reuse_miss_reason=reason)
                _publish(run_dir / "evidence.json", row)
                return (0 if success else completed.returncode or 1), row
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        check.update(status="unavailable", reason=type(error).__name__ + ": " + str(error)[:4000],
                     duration_seconds=time.monotonic() - started)
        _publish(evidence_dir / "checks" / (check_id + ".json"), check)
        return 2, {"status": "unavailable", "reuse_allowed": False, "fallback": "execute-v3",
                   "reuse_check": check, "execution_count_increment": check["execution_count_increment"]}
