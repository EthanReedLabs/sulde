#!/usr/bin/env python3
"""Native permission proof: a parent launches independently sandboxed peers.

Run separately from run-isolated-tests.py: macOS refuses nested sandbox_init.
Reuse the official disposable environment and production-write audit guard;
each service/client is natively denied writes to the production KB. Only the
project peer (or the negative service control) is denied the fixture KB too.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    if sys.platform != "darwin":
        print("This proof requires macOS sandbox-exec; other hosts are not verified.", file=sys.stderr)
        return 2
    isolation = runpy.run_path(str(ROOT / "scripts/kb/run-isolated-tests.py"))
    production = Path(isolation["neutral_kb_home"]()).resolve()
    with tempfile.TemporaryDirectory(prefix="sulde-ingest-permissions-") as directory:
        env = isolation["isolated_environment"](Path(directory), production_kb=production)
        isolation["preflight_os_test_isolation"](production, env)
        env["SULDE_KB_PERMISSION_PROOF"] = "1"
        with mock.patch.dict(os.environ, env, clear=True):
            # The coordinating test process only builds fixtures; guard its
            # Python writes as well as those of the OS-isolated peers.
            runpy.run_path(str(Path(directory) / "process-guard/sitecustomize.py"))
            sys.path.insert(0, str(ROOT))
            from tests.test_kb_mcp_ingest import KbMcpIngestTests
            suite = unittest.TestSuite(KbMcpIngestTests(name) for name in (
                "test_restricted_project_submits_to_service_with_directory_permission",
                "test_service_without_directory_permission_reports_failure_but_can_still_read",
            ))
            result = unittest.TextTestRunner(verbosity=2).run(suite)
        violations = isolation["process_guard_violations"](env)
        print(json.dumps({"schema": "sulde-kb-ingest-permission-proof-v1",
                          "tests": result.testsRun, "skipped": len(result.skipped),
                          "successful": result.wasSuccessful() and not result.skipped,
                          "production_write_attempts": len(violations)}))
        return 0 if result.wasSuccessful() and not result.skipped and not violations else 1


if __name__ == "__main__":
    raise SystemExit(main())
