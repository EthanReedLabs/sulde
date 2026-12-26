from __future__ import annotations

import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "scripts/release/release_capture.py"
LEGACY_SHA = "db4661a94c2a4ed4fffdc946d39aedba4399decd042d0594e84fca2f05e1cb9c"
LEGACY_RUNNER = r'''"""One approved, version-bound update; official installers own registration."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time

CONTROL = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--plan-sha256', required=True)
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    plan_path = CONTROL / 'INSTALL-PLAN.json'
    assert sha(plan_path) == args.plan_sha256
    plan = read(plan_path)
    source = Path(plan['source_root'])
    candidate = runpy.run_path(str(source / 'scripts/release/candidate_codex_plugin.py'))
    installer = candidate['installer']
    slot = Path(plan['candidate_home']) / plan['candidate_id']
    state = candidate['_load_state'](slot)
    receipt = candidate['_load_sealed'](slot / 'verification-receipt.json', schema=candidate['RECEIPT_SCHEMA'], field='receipt_sha256')
    assert state['status'] == 'verified' and not state.get('promotion_consumed')
    assert receipt['receipt_sha256'] == plan['receipt_sha256'] == state['receipt_sha256']
    git = lambda *a: subprocess.run(['git', *a], cwd=source, capture_output=True, text=True, encoding='utf-8', errors='replace', check=True).stdout.strip()
    assert git('rev-parse', 'HEAD') == plan['source_commit'] == receipt['source']['commit']
    assert not git('status', '--porcelain')
    assert not git('diff', 'HEAD', 'dev', '--', 'hooks', 'scripts', 'tools', 'tests', 'spec', 'skills', '.claude-plugin', 'integrations')
    artifact = Path(state['artifact']['path']) / 'plugins/sulde'
    assert installer.tree_digest(artifact) == plan['codex_tree_sha256']
    claude = Path(plan['claude_artifact'])
    assert installer.tree_digest(claude) == plan['claude_tree_sha256']
    user_root = Path.home()
    kb = Path(plan['kb_home'])
    assert installer.load_active_transaction(kb / installer.INSTALL_RECOVERY_NAME) is None
    assert not (kb / '.generation-switch-fence.json').exists()
    registry = user_root / '.claude/plugins/installed_plugins.json'
    rows = read(registry)['plugins']['sulde-cc@sulde']
    assert len(rows) == 1
    old_cache = Path(rows[0]['installPath'])
    new_cache = old_cache.parent / plan['claude_version']
    destination = Path(plan['claude_destination'])
    assert not new_cache.exists() and not destination.exists()
    market = read(user_root / '.claude/plugins/known_marketplaces.json')['sulde']
    old_artifact = Path(market['source']['path'])
    old_tree = installer.tree_digest(old_artifact)
    assert installer.tree_digest(old_cache) == old_tree
    enabled = read(user_root / '.claude/settings.json')['enabledPlugins']['sulde-cc@sulde']
    fixed = user_root / '.codex/plugins/cache/sulde-local/sulde-hooks/1.0.0'
    import codex_hook_package as hook
    hook.validate(fixed, hook.read_binding(artifact))
    pre = {'status': 'ready', 'source': receipt['source'], 'plan_sha256': args.plan_sha256,
           'old_claude': {'version': rows[0]['version'], 'cache': str(old_cache), 'artifact': str(old_artifact), 'tree_sha256': old_tree, 'enabled': enabled},
           'old_codex': {'marketplace': receipt['live_prestate']['marketplace'], 'generation': read(kb / 'deployment-generation.json')['generation']},
           'fixed_hook': {'inode': fixed.stat().st_ino, 'tree_sha256': hook.digest(fixed)}}
    if args.check_only:
        print(json.dumps(pre, ensure_ascii=False))
        return

    backup = CONTROL / 'private-backups'
    backup.mkdir(mode=0o700)
    saved = []
    for relative in ('.codex/config.toml', '.codex/AGENTS.md', '.claude/settings.json', '.claude/plugins/known_marketplaces.json', '.claude/plugins/installed_plugins.json', '.claude/CLAUDE.md'):
        current = user_root / relative
        target = backup / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(current.read_bytes())
        assert sha(target) == sha(current)
        saved.append({'source': relative, 'sha256': sha(target), 'mode': '0600'})
    pre.update(backup_root=str(backup), configuration_backups=saved)
    save(CONTROL / 'install-preflight.json', pre)

    def run(label, command, environment=None):
        folder = CONTROL / ('install-' + label)
        folder.mkdir(mode=0o700)
        save(folder / 'started.json', {'command': command, 'cwd': str(source), 'plan_sha256': args.plan_sha256})
        started = time.monotonic()
        result = subprocess.run(command, cwd=source, env=environment, capture_output=True, timeout=180)
        for name, content in [('stdout.txt', result.stdout), ('stderr.txt', result.stderr)]:
            fd = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content)
        save(folder / 'result.json', {'returncode': result.returncode, 'seconds': time.monotonic() - started,
             'stdout_sha256': sha(folder / 'stdout.txt'), 'stderr_sha256': sha(folder / 'stderr.txt')})
        if result.returncode:
            raise RuntimeError(f'{label} failed, exit {result.returncode}; inspect captured results before retry')
        return result

    promote = run('codex-promote', [sys.executable, '-B', str(source / 'scripts/release/candidate_codex_plugin.py'), '--candidate-home', plan['candidate_home'], '--codex', plan['codex_command'], '--json', 'promote', plan['candidate_id'], '--kb-home', str(kb)])
    promotion = json.loads(promote.stdout)
    assert promotion['deployment_generation']['generation'] == plan['generation']
    assert installer.tree_digest(Path(promotion['installed_path'])) == plan['codex_tree_sha256']
    shutil.copytree(claude, destination)
    assert installer.tree_digest(destination) == plan['claude_tree_sha256']
    run('claude-marketplace', [plan['claude_command'], 'plugin', 'marketplace', 'add', str(destination), '--scope', 'user', '--json'])
    run('claude-update', [plan['claude_command'], 'plugin', 'update', 'sulde-cc@sulde', '--scope', 'user', '--json'])
    assert installer.tree_digest(new_cache) == plan['claude_tree_sha256']
    environment = {**os.environ, 'SULDE_PLUGIN_ROOT': str(new_cache), 'PYTHONDONTWRITEBYTECODE': '1'}
    rules = str(new_cache / 'scripts/kb/configure-global.py')
    run('claude-rules', [sys.executable, '-B', rules, '--install', '--target', 'claude', '--backup-limit', '0'], environment)
    run('claude-rules-check', [sys.executable, '-B', rules, '--check', '--target', 'claude'], environment)
    assert read(user_root / '.claude/settings.json')['enabledPlugins']['sulde-cc@sulde'] == enabled
    assert fixed.stat().st_ino == pre['fixed_hook']['inode'] and hook.digest(fixed) == pre['fixed_hook']['tree_sha256']
    result = {'status': 'two_hosts_installed_readback_pending', 'plan_sha256': args.plan_sha256, 'codex_version': plan['codex_version'], 'claude_version': plan['claude_version'], 'generation': plan['generation'], 'old_versions_retained': True, 'backup_root': str(backup)}
    save(CONTROL / 'INSTALL-RESULT.json', result)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
'''.encode('utf-8')

# This provider only replaces the original runner's external installation boundary.
# Its files, candidate state and registrations live entirely under the fixture.
TREE_FUNCTION = '''
def tree_digest(path):
    path = Path(path)
    digest = hashlib.sha256()
    for child in sorted(path.rglob("*")):
        if child.is_file():
            digest.update(str(child.relative_to(path)).encode())
            digest.update(child.read_bytes())
    return digest.hexdigest()
'''
FIXTURE_CANDIDATE = '''
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).parent))
''' + TREE_FUNCTION + '''
installer = SimpleNamespace(tree_digest=tree_digest, INSTALL_RECOVERY_NAME="fixture-recovery",
                            load_active_transaction=lambda path: None)
RECEIPT_SCHEMA = "fixture-receipt"
def _load_state(slot):
    return json.loads((slot / "state.json").read_bytes())
def _load_sealed(path, **kwargs):
    return json.loads(path.read_bytes())
if __name__ == "__main__":
    fixture = json.loads(Path(os.environ["RELEASE_CAPTURE_FIXTURE"]).read_bytes())
    state_path = Path(fixture["state"])
    state = json.loads(state_path.read_bytes())
    assert state["status"] == "verified" and not state["promotion_consumed"]
    state.update(status="promoted", promotion_consumed=True)
    state_path.write_text(json.dumps(state))
    with Path(fixture["events"]).open("a") as stream:
        stream.write("promote\\n")
    print(json.dumps({"installed_path":fixture["codex_tree"],
                     "deployment_generation":{"generation":fixture["generation"]}}))
'''


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
    return path


def dump(path, value):
    return write(path, json.dumps(value).encode())


class ReleaseCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sulde-release-capture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        spec = importlib.util.spec_from_file_location("release_capture_under_test", TOOL)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def command(self, *arguments, env=None, cwd=None):
        return subprocess.run([sys.executable, "-B", str(TOOL), *map(str, arguments)],
            cwd=cwd or ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})},
            capture_output=True, timeout=15)

    def record(self, label, details, outputs=(), execution=None):
        destination = os.environ.get("SULDE_RELEASE_CAPTURE_TEST_EVIDENCE")
        if not destination:
            return
        folder = Path(tempfile.mkdtemp(prefix=label + "-", dir=destination))
        metadata = {"details": details, "legacy_runner_sha256": sha(LEGACY_RUNNER),
                    "source_sha256": sha(TOOL.read_bytes()), "tests_sha256": sha(Path(__file__).read_bytes()),
                    "python": sys.executable, "platform": platform.platform()}
        dump(folder / "observations.json", metadata)
        for name, raw in outputs:
            write(folder / name, raw)
        if execution:
            for path in (execution / "capture").glob("*"):
                if path.is_file():
                    write(folder / "capture" / path.name, path.read_bytes())
            for name in ("install-preflight.json", "INSTALL-RESULT.json"):
                path = execution / name
                if path.exists():
                    write(folder / name, path.read_bytes())

    def simple(self, source=None, name="inputs"):
        inputs = self.root / name
        runner = write(inputs / "runner.py", textwrap.dedent(source or '''
            import json, os
            from pathlib import Path
            control = Path(__file__).resolve().parent
            plan = json.loads((control / "PLAN.json").read_bytes())
            with Path(plan["events"]).open("a") as stream:
                stream.write(str(control) + "\\n")
            (control / "effect.txt").write_text(plan["value"])
            print(json.dumps({"control":str(control), "value":plan["value"],
                              "no_bytecode":os.environ.get("PYTHONDONTWRITEBYTECODE")}))
        '''))
        plan = dump(inputs / "PLAN.json", {"value": "fixture-value", "events": str(self.root / "events.txt")})
        return runner, plan

    def prepare(self, runner=None, plan=None, execution_id="attempt-1"):
        if runner is None:
            runner, plan = self.simple()
        control = self.root / "control"
        control.mkdir(exist_ok=True)
        return self.module.prepare(root=control, execution_id=execution_id,
            runner=runner, runner_sha256=sha(runner.read_bytes()),
            plan=plan, plan_sha256=sha(plan.read_bytes()))

    def legacy_fixture(self):
        self.assertEqual(sha(LEGACY_RUNNER), LEGACY_SHA)
        root = self.root / "legacy"
        source, fixture_home, control = root / "source", root / "home", root / "control"
        source.mkdir(parents=True)
        control.mkdir()
        candidate = write(source / "scripts/release/candidate_codex_plugin.py", FIXTURE_CANDIDATE)
        write(source / "scripts/release/codex_hook_package.py", '''
import hashlib
from pathlib import Path
''' + TREE_FUNCTION + '''
digest = tree_digest
def validate(path, binding):
    assert path.is_dir()
def read_binding(path):
    return {}
''')
        environment = {**os.environ, "HOME": str(fixture_home), "PYTHONDONTWRITEBYTECODE": "1",
                       "GIT_CONFIG_NOSYSTEM": "1"}
        def git(*args):
            return subprocess.run(["git", *args], cwd=source, env=environment,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", check=True).stdout.strip()
        git("init", "-q", "--initial-branch=dev")
        git("add", ".")
        git("-c", "user.name=fixture", "-c", "user.email=fixture@example.com",
            "-c", "commit.gpgsign=false", "commit", "-qm", "isolated provider fixture")
        commit = git("rev-parse", "HEAD")
        old_artifact = root / "old-artifact"
        old_cache = fixture_home / ".claude/plugins/cache/sulde/old"
        new_cache = old_cache.parent / "new"
        write(old_artifact / "old.txt", "old-artifact")
        shutil.copytree(old_artifact, old_cache)
        claude_artifact = root / "claude-artifact"
        write(claude_artifact / "scripts/kb/configure-global.py", "print('fixture-rules')\n")
        codex_tree = root / "codex-artifact/plugins/sulde"
        write(codex_tree / "content.txt", "codex-fixture")
        fixed = fixture_home / ".codex/plugins/cache/sulde-local/sulde-hooks/1.0.0"
        write(fixed / "fixed.txt", "fixed-hook")
        dump(fixture_home / ".claude/plugins/installed_plugins.json", {
            "plugins": {"sulde-cc@sulde": [{"installPath": str(old_cache), "version": "old"}]}})
        dump(fixture_home / ".claude/plugins/known_marketplaces.json", {
            "sulde": {"source": {"path": str(old_artifact)}}})
        dump(fixture_home / ".claude/settings.json", {"enabledPlugins": {"sulde-cc@sulde": True}})
        for name in (".codex/config.toml", ".codex/AGENTS.md", ".claude/CLAUDE.md"):
            write(fixture_home / name, "isolated-fixture-only\n")
        kb = root / "kb"
        dump(kb / "deployment-generation.json", {"generation": "old-fixture"})
        slot = root / "candidates/fixture"
        receipt = {"receipt_sha256": "b" * 64, "source": {"commit": commit},
                   "live_prestate": {"marketplace": {"fixture": True}}}
        state = {"status": "verified", "promotion_consumed": False,
                 "receipt_sha256": receipt["receipt_sha256"], "artifact": {"path": str(codex_tree.parents[1])}}
        dump(slot / "state.json", state)
        dump(slot / "verification-receipt.json", receipt)
        fixture_config = dump(root / "fixture.json", {"state": str(slot / "state.json"),
            "events": str(root / "events.txt"), "codex_tree": str(codex_tree), "generation": "fixture-generation",
            "claude_artifact": str(claude_artifact), "new_cache": str(new_cache)})
        environment["RELEASE_CAPTURE_FIXTURE"] = str(fixture_config)
        claude = write(root / "fixture-claude", "#!" + sys.executable + "\n" + '''
import json, os, shutil, sys
from pathlib import Path
fixture = json.loads(Path(os.environ["RELEASE_CAPTURE_FIXTURE"]).read_bytes())
if sys.argv[1:3] == ["plugin", "update"]:
    shutil.copytree(fixture["claude_artifact"], fixture["new_cache"])
print(json.dumps({"status":"fixture-only"}))
''')
        claude.chmod(0o700)
        namespace = {}
        exec("import hashlib\nfrom pathlib import Path\n" + TREE_FUNCTION, namespace)
        plan = dump(control / "INSTALL-PLAN.json", {"source_root": str(source), "source_commit": commit,
            "candidate_home": str(slot.parent), "candidate_id": "fixture", "receipt_sha256": receipt["receipt_sha256"],
            "codex_tree_sha256": namespace["tree_digest"](codex_tree), "claude_artifact": str(claude_artifact),
            "claude_tree_sha256": namespace["tree_digest"](claude_artifact), "kb_home": str(kb),
            "claude_version": "new", "claude_destination": str(root / "claude-destination"),
            "codex_command": "fixture-no-codex-executable", "claude_command": str(claude),
            "generation": "fixture-generation", "codex_version": "fixture-codex"})
        runner = write(control / "install_hosts.py", LEGACY_RUNNER)
        return {"root": root, "source": source, "home": fixture_home, "control": control,
                "runner": runner, "plan": plan, "env": environment, "events": root / "events.txt"}

    def run_legacy(self, fixture, cwd=None):
        return subprocess.run([sys.executable, "-B", str(fixture["runner"]),
            "--plan-sha256", sha(fixture["plan"].read_bytes())], cwd=cwd or fixture["source"],
            env=fixture["env"], capture_output=True, timeout=15)

    def require_case_insensitive(self, directory):
        upper = write(directory / "CASE-PROBE.json", "fixture")
        lower = directory / "case-probe.json"
        if not lower.exists() or not upper.samefile(lower):
            self.skipTest("C01/C02 need a real case-insensitive filesystem")
        return {"samefile": upper.samefile(lower), "device": upper.stat().st_dev,
                "inode": upper.stat().st_ino, "platform": platform.platform()}

    def test_c01_normal_legacy_runner_and_real_case_insensitive_directory(self):
        fixture = self.legacy_fixture()
        filesystem = self.require_case_insensitive(fixture["control"])
        result = self.run_legacy(fixture)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(fixture["events"].read_text().splitlines(), ["promote"])
        self.assertEqual(json.loads((fixture["control"] / "INSTALL-RESULT.json").read_bytes())["status"],
                         "two_hosts_installed_readback_pending")
        self.record("C01-normal-control", filesystem,
                    [("legacy.stdout", result.stdout), ("legacy.stderr", result.stderr)])

    def test_c01_new_tool_normal_control_uses_the_same_legacy_runner_fixture(self):
        fixture = self.legacy_fixture()
        prepared = self.prepare(fixture["runner"], fixture["plan"])
        execution = Path(prepared["execution"])
        result = self.command("run", "--execution", execution, "--cwd", fixture["source"], "--",
            *prepared["runner_argv"], "--plan-sha256", sha(fixture["plan"].read_bytes()), env=fixture["env"])
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(fixture["events"].read_text().splitlines(), ["promote"])
        preflight = json.loads((execution / "install-preflight.json").read_bytes())
        self.assertEqual(preflight["backup_root"], str(execution / "private-backups"))
        self.assertEqual(json.loads((execution / "INSTALL-RESULT.json").read_bytes())["status"],
                         "two_hosts_installed_readback_pending")
        self.assertFalse((fixture["control"] / "install-preflight.json").exists())
        self.record("C01-normal-candidate", {"returncode":result.returncode, "promote_calls":1},
                    [("entry.stdout", result.stdout), ("entry.stderr", result.stderr)], execution)

    def test_c02_old_collision_and_candidate_run_exact_frozen_runner(self):
        fixture = self.legacy_fixture()
        self.require_case_insensitive(fixture["control"])
        readonly = write(fixture["control"] / "INSTALL-PREFLIGHT.json", b'{"readonly":true}\n')
        self.assertTrue(readonly.samefile(fixture["control"] / "install-preflight.json"))
        original = {path: path.read_bytes() for path in (fixture["runner"], fixture["plan"], readonly)}
        baseline = self.run_legacy(fixture)
        self.assertNotEqual(baseline.returncode, 0)
        self.assertIn(b"FileExistsError", baseline.stderr)
        self.assertFalse(fixture["events"].exists())
        self.assertFalse((fixture["control"] / "install-codex-promote").exists())
        backups = {path.relative_to(fixture["control"]): path.read_bytes()
                   for path in (fixture["control"] / "private-backups").rglob("*") if path.is_file()}
        self.assertEqual(len(backups), 6)
        prepared_result = self.command("prepare", "--root", fixture["control"], "--execution-id", "activation-1",
            "--runner", fixture["runner"], "--runner-sha256", LEGACY_SHA,
            "--plan", fixture["plan"], "--plan-sha256", sha(fixture["plan"].read_bytes()))
        self.assertEqual(prepared_result.returncode, 0, prepared_result.stderr.decode())
        prepared = json.loads(prepared_result.stdout)
        execution = Path(prepared["execution"])
        self.assertEqual((execution / "install_hosts.py").read_bytes(), LEGACY_RUNNER)
        candidate = self.command("run", "--execution", execution, "--cwd", fixture["source"], "--",
            *prepared["runner_argv"], "--plan-sha256", sha(fixture["plan"].read_bytes()), env=fixture["env"])
        self.assertEqual(candidate.returncode, 0, candidate.stderr.decode())
        self.assertEqual(fixture["events"].read_text().splitlines(), ["promote"])
        preflight = json.loads((execution / "install-preflight.json").read_bytes())
        self.assertEqual(preflight["backup_root"], str(execution / "private-backups"))
        self.assertEqual(len(preflight["configuration_backups"]), 6)
        self.assertTrue((execution / "install-codex-promote/started.json").is_file())
        self.assertTrue((execution / "INSTALL-RESULT.json").is_file())
        self.assertEqual(json.loads((execution / "capture/started.json").read_bytes())["argv"][2],
                         str(execution / "install_hosts.py"))
        for path, content in original.items():
            self.assertEqual(path.read_bytes(), content)
        for relative, content in backups.items():
            self.assertEqual((fixture["control"] / relative).read_bytes(), content)
        self.assertEqual(self.module.inspect(execution)["status"], "exited")
        self.record("C02-baseline-candidate", {"baseline_exit": baseline.returncode,
            "candidate_exit": candidate.returncode, "promote_calls": 1, "original_inputs_unchanged": True,
            "original_backups_unchanged": True}, [("baseline.stdout", baseline.stdout),
            ("baseline.stderr", baseline.stderr), ("candidate.stdout", candidate.stdout),
            ("candidate.stderr", candidate.stderr)], execution)

    def test_c03_moving_only_outer_logs_still_hits_original_control(self):
        fixture = self.legacy_fixture()
        self.require_case_insensitive(fixture["control"])
        readonly = write(fixture["control"] / "INSTALL-PREFLIGHT.json", "readonly")
        outer = fixture["root"] / "outer-only"
        outer.mkdir()
        broken = self.run_legacy(fixture, cwd=outer)
        write(outer / "stdout.txt", broken.stdout)
        write(outer / "stderr.txt", broken.stderr)
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn(b"FileExistsError", broken.stderr)
        self.assertFalse(fixture["events"].exists())
        self.assertEqual(readonly.read_text(), "readonly")
        prepared = self.prepare(fixture["runner"], fixture["plan"])
        wrong = self.command("run", "--execution", prepared["execution"], "--", sys.executable, "-B",
                             fixture["runner"], "--plan-sha256", sha(fixture["plan"].read_bytes()), env=fixture["env"])
        self.assertEqual(wrong.returncode, 1)
        self.assertIn(b"command_must_execute_staged_runner", wrong.stderr)
        self.assertFalse((Path(prepared["execution"]) / "capture/started.json").exists())
        self.record("C03-outer-only-negative", {"broken_exit":broken.returncode, "promote_calls":0},
                    [("baseline.stderr", broken.stderr), ("candidate-rejection.stderr", wrong.stderr)])

    def test_new_tool_normal_entry_consumes_own_plan_and_forwards_no_bytecode(self):
        runner, plan = self.simple()
        original = runner.read_bytes(), plan.read_bytes()
        prepared = self.prepare(runner, plan)
        execution = Path(prepared["execution"])
        outcome = self.command("run", "--execution", execution, "--", *prepared["runner_argv"])
        self.assertEqual(outcome.returncode, 0, outcome.stderr.decode())
        observed = json.loads((execution / "capture/stdout.txt").read_bytes())
        self.assertEqual(observed, {"control": str(execution), "value": "fixture-value", "no_bytecode": "1"})
        self.assertEqual((execution / "effect.txt").read_text(), "fixture-value")
        self.assertEqual((runner.read_bytes(), plan.read_bytes()), original)
        self.assertFalse(list(self.root.rglob("*.pyc")))
        if os.name == "nt":
            from contextlib import closing
            from windows_secure_store import Directory
            with closing(Directory(execution)) as directory:
                directory.private_security_stamp()
            with closing(Directory(execution / "capture")) as directory:
                directory.private_security_stamp()
                for path in (execution / "capture").iterdir():
                    descriptor = directory.open(path.name, os.O_RDONLY)
                    try:
                        directory.validate_leaf(descriptor, path.name)
                    finally:
                        os.close(descriptor)
        else:
            for path in (execution / "capture").iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(execution.stat().st_mode), 0o700)

    def test_c04_reentry_never_overwrites_or_replays_and_new_identity_is_independent(self):
        runner, plan = self.simple()
        first = self.prepare(runner, plan)
        execution = Path(first["execution"])
        self.module.execute(execution=execution, argv=first["runner_argv"])
        frozen = {path: path.read_bytes() for path in execution.rglob("*") if path.is_file()}
        with self.assertRaises(self.module.CaptureError):
            self.prepare(runner, plan)
        with self.assertRaisesRegex(self.module.CaptureError, "execution_already_recorded"):
            self.module.execute(execution=execution, argv=first["runner_argv"])
        second = self.prepare(runner, plan, execution_id="attempt-2")
        self.module.execute(execution=second["execution"], argv=second["runner_argv"])
        self.assertEqual((self.root / "events.txt").read_text().splitlines(), [str(execution), second["execution"]])
        for path, content in frozen.items():
            self.assertEqual(path.read_bytes(), content)

    def test_concurrent_same_execution_has_only_one_child(self):
        prepared = self.prepare()
        arguments = [sys.executable, "-B", str(TOOL), "run", "--execution", prepared["execution"],
                     "--", *prepared["runner_argv"]]
        environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        children = [subprocess.Popen(arguments, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    for _ in range(2)]
        outputs = [child.communicate(timeout=10) for child in children]
        self.assertEqual(sorted(child.returncode for child in children), [0, 1], outputs)
        self.assertEqual((self.root / "events.txt").read_text().splitlines(), [prepared["execution"]])

    def test_input_digest_symlink_and_staged_tampering_fail_before_child(self):
        runner, plan = self.simple()
        with self.assertRaisesRegex(self.module.CaptureError, "input_digest_differs"):
            self.module.prepare(root=self.root, execution_id="wrong", runner=runner, runner_sha256="0" * 64,
                                plan=plan, plan_sha256=sha(plan.read_bytes()))
        self.assertFalse((self.root / "wrong").exists())
        link = self.root / "alias.py"
        link.symlink_to(runner)
        with self.assertRaisesRegex(self.module.CaptureError, "file_is_not_canonical"):
            self.prepare(link, plan)
        prepared = self.prepare(runner, plan)
        execution = Path(prepared["execution"])
        (execution / "runner.py").write_text("raise SystemExit(0)\n")
        with self.assertRaisesRegex(self.module.CaptureError, "prepared_input_changed"):
            self.module.execute(execution=execution, argv=prepared["runner_argv"])
        self.assertFalse((self.root / "events.txt").exists())

    def test_nonzero_preserves_raw_output_and_exact_exit(self):
        runner, plan = self.simple('''
            import sys
            print("out-before-exit", flush=True)
            print("err-before-exit", file=sys.stderr, flush=True)
            raise SystemExit(7)
        ''')
        prepared = self.prepare(runner, plan)
        result = self.command("run", "--execution", prepared["execution"], "--", *prepared["runner_argv"])
        self.assertEqual(result.returncode, 7)
        execution = Path(prepared["execution"])
        captured = self.module.inspect(execution)
        self.assertEqual((captured["status"], captured["returncode"]), ("exited", 7))
        self.assertEqual((execution / "capture/stdout.txt").read_bytes(), b"out-before-exit" + os.linesep.encode())
        self.assertEqual((execution / "capture/stderr.txt").read_bytes(), b"err-before-exit" + os.linesep.encode())
        self.record("C05-nonzero", captured, execution=execution)

    def sleeping(self):
        runner, plan = self.simple('''
            import os, sys, time
            from pathlib import Path
            control = Path(__file__).resolve().parent
            print("out-before-wait", flush=True)
            print("err-before-wait", file=sys.stderr, flush=True)
            (control / "child-pid.txt").write_text(str(os.getpid()))
            time.sleep(30)
        ''')
        return self.prepare(runner, plan)

    def wait_for_child(self, process, execution):
        marker = execution / "child-pid.txt"
        deadline = time.monotonic() + 5
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(marker.exists(), "fixture child never reached the wait boundary")
        return int(marker.read_text())

    def test_timeout_retains_output_and_waits_for_termination(self):
        prepared = self.sleeping()
        execution = Path(prepared["execution"])
        result = self.command("run", "--execution", execution, "--timeout", "0.4", "--", *prepared["runner_argv"])
        self.assertEqual(result.returncode, 124, result.stderr.decode())
        observed = self.module.inspect(execution)
        self.assertEqual((observed["status"], observed["returncode"]),
                         ("timed_out", 1 if os.name == "nt" else -signal.SIGKILL))
        self.assertEqual((execution / "capture/stdout.txt").read_bytes(), b"out-before-wait" + os.linesep.encode())
        self.assertEqual((execution / "capture/stderr.txt").read_bytes(), b"err-before-wait" + os.linesep.encode())
        child_pid = int((execution / "child-pid.txt").read_text())
        if os.name == "nt":
            from tests.windows_fixtures import assert_process_gone
            assert_process_gone(self, child_pid)
        else:
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
        self.record("C05-timeout", observed, execution=execution)

    @unittest.skipIf(os.name == "nt", "POSIX signal/process group case; native Windows remains unverified")
    def test_cancellation_retains_output_and_child_exit_observation(self):
        prepared = self.sleeping()
        execution = Path(prepared["execution"])
        process = subprocess.Popen([sys.executable, "-B", str(TOOL), "run", "--execution", str(execution),
            "--", *prepared["runner_argv"]], env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            child_pid = self.wait_for_child(process, execution)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
            marker = execution / "child-pid.txt"
            if marker.exists():
                try:
                    os.killpg(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.assertEqual(process.returncode, 130, stderr.decode())
        observed = self.module.inspect(execution)
        self.assertEqual((observed["status"], observed["returncode"]), ("cancelled", -signal.SIGKILL))
        self.assertEqual((execution / "capture/stdout.txt").read_bytes(), b"out-before-wait\n")
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        self.record("C05-cancelled", observed, [("entry.stdout", stdout), ("entry.stderr", stderr)], execution)

    @unittest.skipIf(os.name == "nt", "SIGKILL crash case; native Windows remains unverified")
    def test_capture_crash_leaves_started_only_unknown_and_never_replays(self):
        prepared = self.sleeping()
        execution = Path(prepared["execution"])
        process = subprocess.Popen([sys.executable, "-B", str(TOOL), "run", "--execution", str(execution),
            "--", *prepared["runner_argv"]], env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            child_pid = self.wait_for_child(process, execution)
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
            marker = execution / "child-pid.txt"
            if marker.exists():
                try:
                    os.killpg(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.assertFalse((execution / "capture/result.json").exists())
        self.assertTrue((execution / "capture/started.json").exists())
        self.assertEqual(self.module.inspect(execution)["status"], "outcome_unknown")
        frozen_records = {path:path.read_bytes() for path in (execution / "capture").iterdir()}
        inspected = self.command("inspect", "--execution", execution)
        self.assertEqual(inspected.returncode, 1, inspected.stderr.decode())
        self.assertEqual(json.loads(inspected.stdout)["status"], "outcome_unknown")
        self.assertEqual(frozen_records, {path:path.read_bytes() for path in (execution / "capture").iterdir()})
        repeat = self.command("run", "--execution", execution, "--", *prepared["runner_argv"])
        self.assertEqual(repeat.returncode, 1)
        self.assertIn(b"outcome_unknown", repeat.stderr)
        self.assertEqual((execution / "capture/stdout.txt").read_bytes(), b"out-before-wait\n")
        self.record("C05-started-only", {"wrapper_returncode": process.returncode,
            "status": self.module.inspect(execution)["status"], "fixture_child_cleaned_separately": child_pid},
            [("entry.stdout", stdout), ("entry.stderr", stderr), ("replay.stderr", repeat.stderr)], execution)

    def test_result_write_os_failure_preserves_observed_exit_and_unknown_persisted_state(self):
        prepared = self.prepare()
        execution = Path(prepared["execution"])
        original_open = os.open
        def full_at_result(path, *args, **kwargs):
            if Path(path) == execution / "capture/result.json":
                raise OSError(errno.ENOSPC, "fixture result write failure")
            return original_open(path, *args, **kwargs)
        with mock.patch.object(self.module.os, "open", side_effect=full_at_result):
            with self.assertRaises(self.module.CaptureError) as caught:
                self.module.execute(execution=execution, argv=prepared["runner_argv"])
        observation = caught.exception.report
        self.assertEqual((observation["phase"], observation["errno"]), ("persist_result", errno.ENOSPC))
        self.assertEqual(observation["child_result"]["returncode"], 0)
        self.assertEqual((self.root / "events.txt").read_text().splitlines(), [str(execution)])
        self.assertEqual(self.module.inspect(execution)["status"], "outcome_unknown")
        self.assertTrue((execution / "capture/stdout.txt").read_bytes())
        self.record("C05-result-write-failure", observation, execution=execution)

    def test_cleanup_failure_keeps_known_child_exit_without_claiming_completion(self):
        prepared = self.prepare()
        execution = Path(prepared["execution"])
        with mock.patch.object(self.module, "dispose_owned", side_effect=OSError(errno.EIO, "injected cleanup failure")):
            with self.assertRaises(self.module.CaptureError) as caught:
                self.module.execute(execution=execution, argv=prepared["runner_argv"])
        self.assertEqual(caught.exception.report["phase"], "dispose_tree")
        self.assertEqual(caught.exception.report["child_result"]["exit_code"], 0)
        self.assertFalse((execution / "capture/result.json").exists())
        self.assertEqual(self.module.inspect(execution)["status"], "outcome_unknown")
        self.assertTrue((execution / "capture/stdout.txt").read_bytes())
        self.record("C05-cleanup-failure", caught.exception.report, execution=execution)

    def test_spawn_failure_is_recorded_without_claiming_a_child_exit(self):
        prepared = self.prepare()
        with mock.patch.object(self.module.subprocess, "Popen", side_effect=OSError(errno.EACCES, "fixture spawn denial")):
            result = self.module.execute(execution=prepared["execution"], argv=prepared["runner_argv"])
        self.assertEqual((result["status"], result["returncode"], result["exit_code"], result["errno"]),
                         ("spawn_failed", None, 126, errno.EACCES))
        self.assertFalse((self.root / "events.txt").exists())
        self.assertEqual(self.module.inspect(prepared["execution"])["status"], "spawn_failed")

    def test_inspect_rejects_changed_output_or_malformed_result_without_writing(self):
        prepared = self.prepare()
        execution = Path(prepared["execution"])
        self.module.execute(execution=execution, argv=prepared["runner_argv"])
        records = execution / "capture"
        output = records / "stdout.txt"
        write(output, output.read_bytes() + b"late-output")
        before = {path: path.read_bytes() for path in records.iterdir()}
        self.assertEqual(self.module.inspect(execution)["status"], "outcome_unknown")
        self.assertEqual(before, {path: path.read_bytes() for path in records.iterdir()})
        write(records / "result.json", "[]")
        self.assertEqual(self.module.inspect(execution)["status"], "outcome_unknown")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "real FIFO case requires POSIX")
    def test_fifo_inputs_are_rejected_by_real_cli_without_waiting_for_a_writer(self):
        runner, plan = self.simple()
        control = self.root / "fifo-control"
        control.mkdir()
        for kind in ("runner", "plan"):
            with self.subTest(input=kind):
                fifo = self.root / ("fifo.py" if kind == "runner" else "FIFO.json")
                os.mkfifo(fifo, 0o600)
                self.assertTrue(stat.S_ISFIFO(fifo.stat().st_mode))
                arguments = [sys.executable, "-B", str(TOOL), "prepare", "--root", str(control),
                    "--execution-id", "fifo-" + kind, "--runner", str(fifo if kind == "runner" else runner),
                    "--runner-sha256", "0" * 64 if kind == "runner" else sha(runner.read_bytes()),
                    "--plan", str(fifo if kind == "plan" else plan),
                    "--plan-sha256", "0" * 64 if kind == "plan" else sha(plan.read_bytes())]
                start = time.monotonic()
                try:
                    result = subprocess.run(arguments, capture_output=True, timeout=2,
                        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
                except subprocess.TimeoutExpired as error:
                    self.record("review-fifo-input-" + kind, {"argv":arguments,
                        "status":"deadline_exceeded", "deadline_seconds":2},
                        [("entry.stdout", error.stdout or b""), ("entry.stderr", error.stderr or b"")])
                    self.fail("real CLI blocked on a FIFO input past the two-second deadline")
                self.record("review-fifo-input-" + kind, {"argv":arguments, "seconds":time.monotonic()-start,
                    "returncode":result.returncode}, [("entry.stdout", result.stdout), ("entry.stderr", result.stderr)])
                self.assertEqual(result.returncode, 1, result.stderr.decode())
                self.assertEqual(json.loads(result.stderr)["reason"], "input_is_not_a_regular_file")
                self.assertLess(time.monotonic() - start, 2)
                self.assertFalse((control / ("fifo-" + kind)).exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "real FIFO case requires POSIX")
    def test_fifo_result_is_unknown_through_real_cli_within_deadline(self):
        prepared = self.prepare()
        execution = Path(prepared["execution"])
        self.module.execute(execution=execution, argv=prepared["runner_argv"])
        path = execution / "capture/result.json"
        original = path.read_bytes()
        path.unlink()
        os.mkfifo(path, 0o600)
        arguments = [sys.executable, "-B", str(TOOL), "inspect", "--execution", str(execution)]
        try:
            result = subprocess.run(arguments, capture_output=True, timeout=2,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        except subprocess.TimeoutExpired as error:
            self.record("review-fifo-result", {"argv":arguments, "status":"deadline_exceeded", "deadline_seconds":2},
                [("original-result.json", original), ("entry.stdout", error.stdout or b""),
                 ("entry.stderr", error.stderr or b"")])
            self.fail("real inspect CLI blocked on a FIFO result past the two-second deadline")
        self.record("review-fifo-result", {"argv":arguments, "returncode":result.returncode},
            [("original-result.json", original), ("entry.stdout", result.stdout), ("entry.stderr", result.stderr)])
        self.assertEqual(result.returncode, 1, result.stderr.decode())
        observed = json.loads(result.stdout)
        self.assertEqual(observed["status"], "outcome_unknown")
        self.assertEqual(observed["reason"], "capture_result_unreadable")
        self.assertNotIn("returncode", observed)
        self.assertNotIn("exit_code", observed)

    def test_inspect_requires_complete_consistent_terminal_fields_and_cli_does_not_default_to_success(self):
        prepared = self.prepare()
        execution = Path(prepared["execution"])
        valid = self.module.execute(execution=execution, argv=prepared["runner_argv"])
        self.assertEqual(self.module.inspect(execution), valid)
        missing = object()
        cases = [("missing-all-terminal-fields", {key:missing for key in ("status", "returncode", "exit_code")})]
        cases.extend(("missing-" + key, {key:missing}) for key in (
            "status", "returncode", "exit_code", "finished_at", "seconds", "prepared_sha256", "started_sha256",
            "stdout_sha256", "stderr_sha256"))
        cases.extend([
            ("unknown-status", {"status":"finished"}), ("unhashable-status", {"status":[]}),
            ("bool-returncode", {"returncode":False}), ("float-returncode", {"returncode":0.0}),
            ("text-returncode", {"returncode":"0"}), ("none-returncode", {"returncode":None}),
            ("bool-exit-code", {"exit_code":False}), ("float-exit-code", {"exit_code":0.0}),
            ("text-exit-code", {"exit_code":"0"}), ("none-exit-code", {"exit_code":None}),
            ("mismatched-normal-exit", {"returncode":7, "exit_code":0}),
            ("mismatched-signal-exit", {"returncode":-15, "exit_code":0}),
            ("out-of-range-exit", {"returncode":256, "exit_code":256}),
            ("timeout-wrong-exit", {"status":"timed_out", "returncode":-9, "exit_code":0}),
            ("timeout-no-child-code", {"status":"timed_out", "returncode":None, "exit_code":124}),
            ("cancel-wrong-exit", {"status":"cancelled", "returncode":-9, "exit_code":124}),
            ("spawn-claimed-child-exit", {"status":"spawn_failed", "returncode":0, "exit_code":126, "errno":13}),
            ("spawn-no-errno", {"status":"spawn_failed", "returncode":None, "exit_code":126}),
            ("spawn-bool-errno", {"status":"spawn_failed", "returncode":None, "exit_code":126, "errno":True}),
            ("spawn-zero-errno", {"status":"spawn_failed", "returncode":None, "exit_code":126, "errno":0}),
            ("spawn-wrong-exit", {"status":"spawn_failed", "returncode":None, "exit_code":0, "errno":13}),
            ("bool-seconds", {"seconds":False}), ("negative-seconds", {"seconds":-1}),
            ("nonfinite-seconds", {"seconds":float("nan")}), ("infinite-seconds", {"seconds":float("inf")}),
            ("invalid-finished-at", {"finished_at":"not-a-time"}),
            ("naive-finished-at", {"finished_at":"2026-10-29T00:00:00"}),
            ("nontext-finished-at", {"finished_at":0}),
        ])
        path = execution / "capture/result.json"
        for label, changes in cases:
            with self.subTest(case=label):
                corrupted = dict(valid)
                for key, value in changes.items():
                    if value is missing:
                        corrupted.pop(key, None)
                    else:
                        corrupted[key] = value
                dump(path, corrupted)
                before = {row:row.read_bytes() for row in (execution / "capture").iterdir()}
                result = self.command("inspect", "--execution", execution)
                self.record("review-terminal-" + label, {"returncode":result.returncode},
                    [("corrupted-result.json", path.read_bytes()), ("entry.stdout", result.stdout),
                     ("entry.stderr", result.stderr)])
                self.assertEqual(before, {row:row.read_bytes() for row in (execution / "capture").iterdir()})
                self.assertEqual(result.returncode, 1, result.stderr.decode())
                observed = json.loads(result.stdout)
                self.assertEqual(observed.get("status"), "outcome_unknown")
                self.assertNotIn("returncode", observed)
                self.assertNotIn("exit_code", observed)
        dump(path, valid)
        self.assertEqual(self.module.inspect(execution), valid)


if __name__ == "__main__":
    unittest.main()
