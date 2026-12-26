"""Paired ordinary-Hook and small explicit-diagnosis startup; no models."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import uuid


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--evidence-dir", type=Path)
    args = parser.parse_args()
    def inputs():
        return {label: {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest()
                       for directory in ("scripts/kb", "hooks", "spec")
                       for p in sorted((source / directory).rglob("*"))
                       if p.is_file() and p.suffix in {".py", ".md"}}
                for label, source in (("baseline", args.baseline), ("candidate", args.candidate))}
    before = inputs()
    with tempfile.TemporaryDirectory(prefix="diagnostic-perf-") as name:
        root = Path(name).resolve()
        project = root / "project"
        project.mkdir()
        (project / "client.py").write_text("def request(timeout=5):\n    return timeout\n", encoding="utf-8")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
               "SULDE_HOME": str(root / "home"), "SULDE_KB_HOME": str(root / "kb")}
        payload = json.dumps({"session_id": "latency", "cwd": str(project), "tool_name": "exec_command",
                              "tool_input": {"cmd": "git status --short"}})
        pairs, diagnostic, query_pairs = [], [], []
        for i in range(24):
            row = {}
            ordered = [("baseline", args.baseline), ("candidate", args.candidate)]
            for label, source in ordered if i % 2 else reversed(ordered):
                start = time.perf_counter()
                result = subprocess.run([sys.executable, "-B", str(source / "scripts/kb/guardian_advisory.py"), "PreToolUse"],
                    input=payload, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                row[label] = (time.perf_counter() - start) * 1000
                assert result.returncode == 0 and result.stdout == "", (result.stdout, result.stderr)
            pairs.append(row)
            query_row = {}
            for label, source in ordered if i % 2 else reversed(ordered):
                start = time.perf_counter()
                result = subprocess.run([sys.executable, "-B", str(source / "scripts/kb/engineering_entry.py"),
                    "query", "diagnosis", "--root", str(project), "--input-json", '{"paths":["client.py"]}'],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                query_row[label] = (time.perf_counter() - start) * 1000
                assert result.returncode == 0 and json.loads(result.stdout)["payload"]["status"] == "located", result.stdout
            query_pairs.append(query_row)
            diagnostic.append(query_row["candidate"])
        deltas = [p["candidate"] - p["baseline"] for p in pairs]
        query_deltas = [p["candidate"] - p["baseline"] for p in query_pairs]
        report = {"scope": "ordinary-hook-subprocess-and-small-explicit-diagnosis-not-Agent-or-token-benefit",
                  "pairs_ms": pairs, "diagnosis_ms": diagnostic, "query_pairs_ms": query_pairs,
                  "delta_median_ms": statistics.median(deltas), "delta_p95_ms": sorted(deltas)[22],
                  "query_delta_median_ms": statistics.median(query_deltas), "query_delta_p95_ms": sorted(query_deltas)[22],
                  "diagnosis_p95_ms": sorted(diagnostic)[22]}
        report["source_identities"] = before
        report["sources_stable"] = before == inputs()
        report["benchmark_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        report["passed"] = (report["sources_stable"] and report["delta_median_ms"] <= 10
                            and report["delta_p95_ms"] <= 20 and report["diagnosis_p95_ms"] <= 500
                            and report["query_delta_median_ms"] <= 10 and report["query_delta_p95_ms"] <= 20)
        if args.evidence_dir is not None:
            args.evidence_dir.mkdir(parents=True, exist_ok=True)
            target = args.evidence_dir / ("performance-" + uuid.uuid4().hex + ".json")
            with target.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2)
            print("evidence:", target)
        report.pop("source_identities")
        print(json.dumps(report, ensure_ascii=False))
        assert report["passed"], report


if __name__ == "__main__":
    main()
