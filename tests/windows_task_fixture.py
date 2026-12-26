"""Disposable current-generation runner documents; never invokes a provider."""
from __future__ import annotations

import hashlib
import json
import runpy
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts/kb"
JOBS = {"Sulde-Codex-Harvest": "harvest", "Sulde-Daily-Distill": "distill",
        "Sulde-Memory-Embed": "embed"}


def authority(runtime, generation, executable):
    contract = runpy.run_path(str(SCRIPTS / "codex_cli_contract.py"))
    value = {
        "schema": "sulde-installed-native-runtime-authority-v1",
        "spec_version": contract["NATIVE_AUTHORITY_SPEC_VERSION"], "provider": "codex",
        "production_codex_executable": str(executable),
        "production_codex_resolved_executable": str(executable),
        "codex_version": contract["AUDITED_CODEX_VERSION"],
        "codex_executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        "codex_help_contract_sha256": "a" * 64,
        "codex_help_observation_sha256": "b" * 64,
        "permission_profile_spec_version": 4,
        "permission_profile_spec_sha256": "c" * 64,
        "runtime_generation": generation,
        "runtime_tree_sha256": generation.rsplit(":", 1)[1],
    }
    for field, name in (("agent_runtime", "agent-runtime.py"),
                        ("codex_cli_contract", "codex_cli_contract.py")):
        path = runtime / "scripts/kb" / name
        value[field + "_path"] = str(path)
        value[field + "_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    value["authority_sha256"] = hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()).hexdigest()
    return value


def copy_helpers(scripts):
    sulde_dst = scripts.parents[1] / "sulde"
    if not sulde_dst.exists():
        shutil.copytree(ROOT / "sulde", sulde_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("codex_cli_contract.py", "sulde_paths.py",
                 "windows_scheduler_admission.py", "windows_secure_store.py"):
        source = SCRIPTS / name
        shutil.copy2(source, scripts / name)
    (scripts / "agent-runtime.py").write_text("# sealed, non-executing fixture\n", encoding="utf-8")


class RunnerFixture:
    def __init__(self, root, *, neutral=False):
        self.root = root.resolve()
        self.runtime = self.root / "plugin/runtime"
        scripts = self.runtime / "scripts/kb"
        scripts.mkdir(parents=True)
        shutil.copytree(ROOT / "sulde", self.runtime / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        copy_helpers(scripts)
        shutil.copy2(SCRIPTS / "windows-task.py", scripts / "windows-task.py")
        self.counter = self.root / "children.txt"
        child = ("import json, os\n"
                 f"with open({str(self.counter)!r}, 'a') as f: f.write('run\\n')\n"
                 "print(json.dumps({'bytecode': os.environ.get('PYTHONDONTWRITEBYTECODE'),"
                 "'provider': os.environ.get('SULDE_HOST_PROVIDER'),"
                 "'secret': 'LLM_API_KEY' in os.environ}))\n")
        for name in ("codex-harvest.py", "auto-distill.py"):
            (scripts / name).write_text(child, encoding="utf-8")
        (scripts / "mem-secret-scan.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        memory = self.runtime / "tools/kb-index/memory.py"
        memory.parent.mkdir(parents=True)
        memory.write_text(child, encoding="utf-8")
        self.kb = self.root / (".sulde/data/kb" if neutral else "kb")
        self.launcher_home = self.root / ".sulde" if neutral else self.kb
        (self.kb / "bin").mkdir(parents=True)
        (self.launcher_home / "bin").mkdir(parents=True, exist_ok=True)
        self.runner = self.kb / "bin/sulde-windows-task.py"
        shutil.copy2(SCRIPTS / "windows-task.py", self.runner)
        self.module = runpy.run_path(str(self.runner))
        digest = self.module["runtime_tree_digest"](self.runtime)
        self.generation = "1.2.3+fixture:" + digest
        self.runner_sha = self.module["sha256_file"](self.runner)
        self.executable = self.root / "provider.exe"
        self.executable.write_bytes(b"not executable: must never be invoked")
        self.delivery = dict(schema="sulde-delivery-generation-v1", schema_version=1,
                             provider="codex", platform="windows", plugin_version="1.2.3+fixture",
                             runtime_tree_sha256=digest, generation=self.generation)
        native = authority(self.runtime, self.generation, self.executable)
        self.deployment = dict(self.delivery, schema="sulde-installed-deployment-generation-v1",
            artifact_platform="windows", status="generation_verified", operational_ready=True,
            plugin_tree_sha256="b" * 64, artifact=str(self.root / "artifact"),
            installed_plugin=str(self.runtime.parent), runtime_root=str(self.runtime),
            managed_labels=list(JOBS), scheduler_runner=str(self.runner),
            scheduler_runner_sha256=self.runner_sha, native_runtime_authority=native,
            native_runtime_authority_sha256=native["authority_sha256"])
        self.owner = dict(schema_version=2, status="active", installation_status="generation_verified",
            operational_ready=True, provider="codex", executable=str(self.executable),
            source_root=str(self.runtime), runtime_root=str(self.runtime), runtime_tree_sha256=digest,
            generation=self.generation, scheduler_runner_sha256=self.runner_sha,
            managed_labels=list(JOBS), retired_labels=["Sulde-Claude-Harvest", "Sulde-Claude-Distill",
                                                      "Sulde-Status-Refresh"], disabled_labels=[],
            task_readback=[dict(task_name=name, action_execute=sys.executable,
                action_arguments=self.action(job), runtime_root=str(self.runtime),
                generation=self.generation, runner_sha256=self.runner_sha, LastTaskResult=0,
                enabled=True) for name, job in JOBS.items()],
            scheduler="windows-task-scheduler", installed_at="2026-10-26T00:00:00Z")
        self.launcher = dict(schema="sulde-launcher-install-v1", schema_version=1, spec_version=14,
            provider="codex", platform="windows", generated_at="2026-10-26T00:00:00Z",
            source_root=str(self.runtime), runtime_sha256="c" * 64, runtime_tree_sha256=digest,
            generation=self.generation, interpreter=sys.executable,
            interpreter_sha256=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
            interpreter_prefix=sys.prefix, codex_hook_surface_sha256="d" * 64,
            codex_hook_file_sha256={"hooks/hooks.json": "e" * 64},
            command_effects_sha256="f" * 64, launchers={}, scheduler_runner=str(self.runner),
            scheduler_runner_sha256=self.runner_sha)
        self.write()

    def action(self, job):
        return (f'"{self.runner}" --kb-home "{self.kb}" '
                f'--runtime-root "{self.runtime}" --generation "{self.generation}" '
                f'--runner-sha256 "{self.runner_sha}" --provider "codex" '
                f'--provider-executable "{self.executable}" {job}')

    def write(self):
        for path, value in (
            (self.runtime.parent / ".codex-plugin/generation.json", self.delivery),
            (self.kb / "deployment-generation.json", self.deployment),
            (self.kb / "runtime-owner.json", self.owner),
            (self.launcher_home / "bin/.sulde-launchers.json", self.launcher),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value), encoding="utf-8")

    def command(self, job="harvest"):
        return [sys.executable, "-B", str(self.runner), "--kb-home", str(self.kb),
                "--runtime-root", str(self.runtime), "--generation", self.generation,
                "--runner-sha256", self.runner_sha, "--provider", "codex",
                "--provider-executable", str(self.executable), job]
