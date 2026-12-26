#!/usr/bin/env python3
"""Build or validate the deterministic knowledge corpus manifest."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
try:
    from sulde.loader import load_runtime_module as _load_runtime_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_runtime_module as _load_runtime_module

git_tracked_documents = _load_runtime_module("tools/kb-index/common.py", name="common").git_tracked_documents
_manifest = _load_runtime_module("tools/kb-index/corpus_manifest.py", name="corpus_manifest")
MANIFEST_RELATIVE = _manifest.MANIFEST_RELATIVE
build_manifest = _manifest.build_manifest
load_manifest = _manifest.load_manifest
render_manifest = _manifest.render_manifest
write_manifest = _manifest.write_manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    root = args.repo_root.resolve()
    if args.verify:
        manifest = load_manifest(root, verify_files=True)
        print(f"knowledge/MANIFEST.json verified: {manifest.document_count} documents")
        return 0
    manifest = build_manifest(root, git_tracked_documents(root))
    rendered = render_manifest(manifest)
    output = root / MANIFEST_RELATIVE
    if args.check:
        if not output.is_file() or output.read_text(encoding="utf-8") != rendered:
            print(
                "knowledge/MANIFEST.json is stale; rerun python scripts/kb/build-corpus-manifest.py"
            )
            return 1
        print(f"knowledge/MANIFEST.json is current: {manifest.document_count} documents")
        return 0
    write_manifest(root, manifest)
    print(f"generated knowledge/MANIFEST.json: {manifest.document_count} documents")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
