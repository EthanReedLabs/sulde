"""Read installed identities through Codex's dedicated, model-free protocol."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from codex_hook_trust import NativeClient


def project(payload):
    if (not isinstance(payload, dict) or payload.get("marketplaceLoadErrors", []) != []
            or not isinstance(payload.get("marketplaces"), list)):
        raise ValueError("native installed inventory is incomplete")
    rows = []
    for market in payload["marketplaces"]:
        if (not isinstance(market, dict) or not isinstance(market.get("name"), str)
                or not market["name"] or not isinstance(market.get("plugins"), list)):
            raise ValueError("invalid native marketplace row")
        for plugin in market["plugins"]:
            if (not isinstance(plugin, dict) or plugin.get("installed") is not True
                    or type(plugin.get("enabled")) is not bool
                    or any(not isinstance(plugin.get(k), str) or not plugin[k] for k in ("id", "name"))
                    or not isinstance(plugin.get("source"), dict)):
                raise ValueError("invalid native installed plugin row")
            source = plugin["source"]
            if source.get("type") not in {"local", "remote", "git", "npm"}:
                raise ValueError("unknown native installed source")
            rows.append({"pluginId": plugin["id"], "name": plugin["name"],
                "marketplaceName": market["name"], "version": plugin.get("localVersion"),
                "installed": True, "enabled": plugin["enabled"],
                "source": {"source": source["type"], "path": source.get("path")}})
    return {"installed": rows, "available": []}


def query(codex):
    # All marketplaces, including repo scope; no cached response or CLI fallback.
    # Two bounded RPCs plus client cleanup fit inside the caller's 30s timeout.
    with NativeClient(codex, timeout=10) as client:
        return project(client.call("plugin/installed", {"cwds": [str(Path.cwd().resolve())]}))


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError("expected one Codex executable")
        print(json.dumps(query(sys.argv[1]), ensure_ascii=False))
    except (OSError, ValueError) as error:
        print(f"native installed inventory unavailable: {error}", file=sys.stderr)
        if getattr(error, "native_process", None) is not None:
            print(json.dumps({"native_process": error.native_process}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
