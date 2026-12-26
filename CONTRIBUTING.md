# Contributing to Sulde

Thank you for your interest in contributing to Sulde.

## Scope of Accepted Pull Requests

- Bug fixes with deterministic regression tests (`python -B -m pytest`).
- Stack-specific documentation, schema refinements, and community extension templates.
- Host adapter improvements for Claude Code, Codex, and Antigravity (`agy`) preserving the `advisory-v1` non-blocking boundary.

Release version bumps, `LICENSE` changes, and core security contract amendments are managed centrally by EthanReedLabs maintainers.

## Hygiene & Verification Requirements

- Run `PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/sulde.py doctor --strict` before submitting.
- Ensure pure UTF-8 LF line endings, zero `.pyc` artifacts, and zero real PII, credentials, or operational data.
- Automated CI (`public-leak-guard.yml` and `kb-quality.yml`) validates every pull request.

## License (Inbound = Outbound MIT)

By submitting a contribution, you certify that you have the right to submit the work and agree that your contribution is licensed under the project's [MIT License](LICENSE).
