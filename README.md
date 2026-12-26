<p align="center">
  <img src="docs/assets/sulde-readme-banner.svg" alt="Sulde — plan, build, verify" width="100%" />
</p>

<h1 align="center">Sulde — Agent Harness</h1>

<p align="center">
  Give your coding agents a shared workflow for tasks, project context, and verifiable delivery.<br/>
  Define the work. Carry forward what you learn. Check what was delivered.
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#source-layout">Source layout</a> ·
  <a href="#local-checks-and-packaging">Local checks &amp; packaging</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="docs/DEVELOPMENT.md">Claude Code + Codex + Antigravity (agy) adapters</a> &nbsp;·&nbsp;
  <a href="docs/MCP.md">MCP / CLI interfaces</a> &nbsp;·&nbsp;
  <a href="LICENSE">MIT License</a>
</p>

## Why Sulde?

Sulde connects an Agent's task intent, tool execution, verification and local
knowledge workflow. This open-source Agent Harness includes `sulde/` core
packages (`advisory`, `hygiene`, `platform`, `cli`, `storage`), Guardian and
LIFE advisory supervision, FTS5-accelerated hybrid knowledge and memory
engines, task tooling, and native adapters for **Claude Code**, **Codex**, and
**Antigravity (`agy`)**. It also retains the standalone Community CLI and
project extension scaffolds.

- **Keep the task clear.** Record the owner, dependencies, allowed changes, and acceptance criteria before execution.
- **Bring useful experience forward.** Retrieve relevant project knowledge and recorded session context with verifiable sources.
- **Review the work with evidence.** Connect changes to checks and reports within a non-authorizing `advisory-v1` boundary.

## Code is shared; operational data is not

The distribution begins with an empty knowledge corpus (`knowledge/MANIFEST.json`
has `document_count: 0`) and zero project memory. Formal knowledge documents,
indexes/vectors, project/session memory, production ledgers, installation
receipts, private task reports and private Git history are not bundled. Runtime
state belongs in each user's local Sulde home. Tests construct synthetic data.
See [`docs/PUBLIC-DATA-BOUNDARY.md`](docs/PUBLIC-DATA-BOUNDARY.md).

## Source layout

- `sulde/`: core Python package (`advisory/`, `hygiene/`, `platform/`, `cli/`, `storage/`).
- `hooks/`, `skills/`, `commands/`: host entrypoints and task workflows.
- `scripts/kb/`, `scripts/release/`: Guardian, LIFE, installation and verification components.
- `tools/kb-index/`, `tools/kb-mcp/`: FTS5/hybrid knowledge & memory engines and MCP service.
- `integrations/codex/`, `integrations/agy/`: Codex and Antigravity (`agy`) adapters and package inputs.
- `spec/`: engineering contracts (`task-authoring`, `task-contract`, `problem-triage`, `verification-taxonomy`, `agent-injection-defense`).
- `templates/`, `template/`: schemas and empty multi-stack project scaffolds.
- `bin/sulde`, `scripts/sulde.py`, `extensions/`: standalone project toolkit and doctor CLI.

## Quick start

You need Git and Python 3.10–3.14. Hook dependencies are declared in
`hooks/requirements.txt`.

```sh
git clone https://github.com/EthanReedLabs/sulde.git
cd sulde
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r hooks/requirements.txt
python -B scripts/sulde.py doctor --strict
```

## Local checks and packaging

Use Python 3.10–3.14 (`python -B` / `PYTHONDONTWRITEBYTECODE=1`). Hook
dependencies are in `hooks/requirements.txt`. KB bootstrap declares
`fastembed`, `jieba`, `cryptography` and `pyyaml` in `scripts/kb/bootstrap.sh`;
FastEmbed supplies its numerical/model dependencies. Keep a task-specific data
root when testing; do not run a candidate against an existing production home.
Bootstrap without `--dry-run` can install dependencies, download models and
initialize data.

Build self-contained plugin packages from a clean source checkout:

```sh
python3 -B scripts/release/stage_plugin.py --target claude --output ../sulde-claude-candidate
python3 -B scripts/release/stage_plugin.py --target codex --platform posix --output ../sulde-codex-candidate
python3 -B scripts/release/stage_plugin.py --target codex --platform windows --output ../sulde-codex-windows-candidate
python3 -B scripts/release/stage_plugin.py --target agy --platform posix --output ../sulde-agy-candidate
python3 -B scripts/release/stage_plugin.py --target agy --platform windows --output ../sulde-agy-windows-candidate
```

Each output must be new. Packaging and manifest validation do not establish
live host readiness. Installation, native approval, Hook enforcement and
scheduler checks require a separate isolated acceptance run. Windows package
generation alone is not Windows execution evidence.

## Test evidence boundary

Public source synchronization is not a production release acceptance. Tests
that compare against private Git commits or private release reports require
those inputs and are not portable public regression gates. Their unavailability
must not be reported as a pass, and private history must not be imported to run
them.

The `templates/SELF.md` template starts without operator goals or verified local
capability state. Governance reports bundle no historical human decisions.
Neither a template nor successful packaging transfers approval authority.

## Documentation

| Start using Sulde | Go deeper |
| --- | --- |
| [Host setup &amp; packaging](docs/DEVELOPMENT.md) | [Host runtime contract](docs/dual-runtime-contract.md) |
| [Knowledge Kit](docs/KNOWLEDGE-KIT.md) | [Task contract](spec/task-contract.md) |
| [MCP setup &amp; tools](docs/MCP.md) | [Event observation](docs/event-observability.md) |
| [Task authoring](spec/task-authoring.md) | [Extension guide](docs/EXTENDING.md) |

## License

Open source under the [MIT License](LICENSE). Commercial use is permitted; retain
the copyright and permission notices. See [`docs/LICENSING.md`](docs/LICENSING.md)
and [`NOTICE`](NOTICE).
