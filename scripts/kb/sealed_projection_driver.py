"""Fixed child driver for requirement-projection-v1; not an arbitrary test runner."""
import json
import sys


def probe(args):
    allowed, outside, output, port, native_socket = args
    # The extension is an explicitly content-bound native dependency, just like
    # libpython. Do not recopy signed executable pages into each private tree.
    sys.path.insert(0, native_socket.rsplit("/", 1)[0])
    import _socket
    if _socket.__file__ != native_socket:
        raise RuntimeError("unexpected native probe extension")
    with open(allowed, encoding="utf-8") as stream:
        assert stream.read() == "declared-input"
    denied = []
    for label, path, mode in (("outside-read", outside, "r"),
                              ("input-write", allowed, "w"),
                              ("outside-write", output, "w")):
        try:
            with open(path, mode):
                pass
        except PermissionError:
            denied.append(label)
        else:
            raise RuntimeError(label + " was not denied")
    connection = None
    try:
        connection = _socket.socket()
        connection.settimeout(1)
        connection.connect(("127.0.0.1", int(port)))
    except PermissionError:
        denied.append("network")
    else:
        raise RuntimeError("network was not denied")
    finally:
        if connection is not None:
            connection.close()
    print(json.dumps({"allowed_read": True, "denied": denied}, sort_keys=True))


def run(path):
    from requirement_projection import assess_clause
    with open(path, encoding="utf-8") as stream:
        fixture = json.load(stream)
    if (fixture["schema"] != "sulde-requirement-projection-fixture-v1"
            or sorted(c["id"] for c in fixture["cases"]) != ["counterexample", "normal", "version-change"]):
        raise ValueError("expected the three registered projection cases")
    cases = []
    for case in fixture["cases"]:
        actual = assess_clause(case["version"], case["observations"])
        cases.append({"id": case["id"], "actual": actual, "expected": case["expected"],
                      "passed": actual == case["expected"]})
    print(json.dumps({"schema": "sulde-sealed-projection-result-v1", "cases": cases},
                     sort_keys=True, separators=(",", ":")))
    return 0 if all(c["passed"] for c in cases) else 1


if __name__ == "__main__":
    if sys.argv[1] == "--probe":
        probe(sys.argv[2:])
    else:
        raise SystemExit(run(sys.argv[1]))
