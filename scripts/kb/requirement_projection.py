"""Deterministic assessment of already-observed, versioned requirement facts.

No I/O, clock, random source, environment, plugins or model calls belong here.
The D03 reader owns evidence authenticity; this module owns only the projection.
"""


def assess_observations(outcomes, *, unresolved):
    return ("conflicting" if "passed" in outcomes and outcomes & {"failed", "error"}
            else "contradicted" if outcomes & {"failed", "error"}
            else "supported" if "passed" in outcomes and not unresolved else "unverified")


def assess_clause(version, observations):
    observations = [dict(o, validity="stale") if o["requirement_version"] != version else o
                    for o in observations]
    current = [o for o in observations if o["validity"] == "current"]
    known = {o["evidence_sha256"] for o in observations if o["scope_matched"]
             and o["requirement_version"] == version and o["validity"] in {"current", "stale"}}
    superseded = {sha for o in current if o["outcome"] in {"passed", "failed", "error"} and o["supersedes_reason"]
                  for sha in o["supersedes"] if sha in known and sha != o["evidence_sha256"]}
    active = [o for o in current if o["evidence_sha256"] not in superseded]
    outcomes = {o["outcome"] for o in active}
    unresolved = any((o["validity"] != "current" or o["outcome"] in {"skipped", "unknown"})
                     and o["evidence_sha256"] not in superseded for o in observations)
    return {"assessment": assess_observations(outcomes, unresolved=unresolved),
            "superseded": sorted(superseded)}
