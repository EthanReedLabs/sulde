"""Unit tests for sulde.hygiene.fallbacks (P-02 silent fallback & exception swallowing)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from sulde.hygiene import HygieneConfig
from sulde.hygiene.fallbacks import inspect_fallbacks_text, scan_fallbacks
from sulde.hygiene.structure import build_baseline, evaluate_ratchet


class FallbacksScannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_detects_bare_except_pass_and_empty_literal_returns(self) -> None:
        code = (
            "def f1():\n"
            "    try:\n        return do_work()\n"
            "    except:\n        pass\n\n"
            "def f2():\n"
            "    try:\n        return fetch()\n"
            "    except Exception:\n        return {}\n\n"
            "def f3():\n"
            "    try:\n        return items()\n"
            "    except BaseException:\n        return '', '', []\n"
        )
        findings = inspect_fallbacks_text("pkg/mod.py", code, HygieneConfig())
        by_sym = {f.symbol: f.metric for f in findings}
        self.assertEqual(by_sym, {"f1": 1, "f2": 1, "f3": 1})
        self.assertTrue(all(f.kind == "silent_fallback" for f in findings))

    def test_whole_word_failure_signal_allows_real_signals_but_not_substrings(self) -> None:
        safe_code = (
            "import logging, sys\n"
            "def logged(x):\n"
            "    try:\n        return x()\n"
            '    except Exception as e' ":\n        logging.warning('fail: %s', e)\n        return None\n\n"
            "def printed_stderr(x):\n"
            "    try:\n        return x()\n"
            '    except Exception as e' ':\n        print(e, file=sys.stderr)\n        return None\n\n'
            "def state_err(x, state):\n"
            "    try:\n        return x()\n"
            '    except Exception as e' ":\n        state['last_err'] = str(e)\n        return None\n\n"
            "def explicit_return(x):\n"
            "    try:\n        return x()\n"
            '    except Exception as e' ":\n        return {'ok': False, 'reason': str(e)}\n\n"
            "def health_event(x, emit):\n"
            "    try:\n        return x()\n"
            '    except Exception as e' ":\n        emit({'status': 'capture_failed', 'error': type(e).__name__})\n        return 0\n"
        )
        self.assertEqual(inspect_fallbacks_text("pkg/safe.py", safe_code, HygieneConfig()), [])

        # Substring trap: 'berry' and 'override' contain 'err' but must NOT be treated as failure signals!
        tricky_code = (
            "def pick_berry(x):\n"
            "    try:\n        return x()\n"
            "    except Exception:\n        berry = 1\n        return None\n\n"
            "def check_override(x):\n"
            "    try:\n        return x()\n"
            "    except Exception:\n        override = True\n        return {}\n"
        )
        findings = inspect_fallbacks_text("pkg/tricky.py", tricky_code, HygieneConfig())
        self.assertEqual({f.symbol for f in findings}, {"pick_berry", "check_override"})

    def test_precise_exception_reraise_cleanup_and_reasoned_comment_pass(self) -> None:
        code = (
            "def precise():\n"
            "    try:\n        return int('x')\n"
            "    except (ValueError, KeyError):\n        return 0\n\n"
            "def reraised():\n"
            "    try:\n        return work()\n"
            "    except Exception:\n        cleanup()\n        raise\n\n"
            "def single_cleanup(conn):\n"
            "    try:\n        conn.close()\n"
            "    except Exception:\n        pass\n\n"
            "def allowed_with_reason():\n"
            "    try:\n        return telemetry()\n"
            "    except Exception:  # sulde:allow-fallback(reason=best-effort telemetry)\n"
            "        return None\n\n"
            "def empty_reason_not_exempt():\n"
            "    try:\n        return telemetry()\n"
            "    except Exception:  # sulde:allow-fallback(reason=)\n"
            "        return None\n"
        )
        findings = inspect_fallbacks_text("pkg/ok.py", code, HygieneConfig())
        self.assertEqual([f.symbol for f in findings], ["empty_reason_not_exempt"])

    def test_brace_language_catch_detection_and_exemption(self) -> None:
        ts = (
            "export function silentEmpty() {\n"
            "  try { work(); } catch (e) {}\n"
            "}\n"
            "export function silentNull() {\n"
            "  try { return fetch(); } catch (e) {\n"
            "    return null;\n"
            "  }\n"
            "}\n"
            "export function logged() {\n"
            "  try { return fetch(); } catch (e) { console.error(e); return null; }\n"
            "}\n"
            "export function rethrown() {\n"
            "  try { return fetch(); } catch (e) { throw e; }\n"
            "}\n"
            "export function exempted() {\n"
            "  try { return fetch(); } catch (e) { // sulde:allow-fallback(reason=optional cache)\n"
            "    return null;\n"
            "  }\n"
            "}\n"
        )
        findings = inspect_fallbacks_text("web/client.ts", ts, HygieneConfig())
        self.assertEqual({f.symbol for f in findings}, {"silentEmpty", "silentNull"})

    def test_line_shift_preserves_ratchet_key_stability(self) -> None:
        v1 = "def worker():\n    try:\n        go()\n    except Exception:\n        pass\n"
        v2 = "\n" * 25 + v1
        self._write("pkg/w.py", v1)
        f1 = scan_fallbacks(self.root)
        baseline = build_baseline(f1)

        self._write("pkg/w.py", v2)
        f2 = scan_fallbacks(self.root)
        self.assertEqual(f1[0].key(), f2[0].key())
        self.assertNotEqual(f1[0].line, f2[0].line)
        res = evaluate_ratchet(f2, baseline)
        self.assertTrue(res.passed)
        self.assertEqual(len(res.grandfathered), 1)

    def test_allowlist_skips_matching_paths(self) -> None:
        self._write("hooks/open.py", "def run():\n    try:\n        go()\n    except Exception:\n        return\n")
        self.assertEqual(scan_fallbacks(self.root, HygieneConfig(fallback_allowlist=("hooks/*.py",))), [])

    def test_brace_catch_err_param_and_nonempty_string_return_and_async_cleanup(self) -> None:
        ts = (
            "export function swallowErrParam() {\n"
            "  try { work(); } catch (err) {}\n"
            "}\n"
            "export function swallowErrorParam() {\n"
            "  try { handleError(); } catch (error) { return null; }\n"
            "}\n"
            "export function returnRealString() {\n"
            '  try { work(); } catch (err) { return "hello world"; }\n'
            "}\n"
            "export function returnEmptyString() {\n"
            '  try { work(); } catch (err) { return ""; }\n'
            "}\n"
        )
        findings = inspect_fallbacks_text("web/catch.ts", ts, HygieneConfig())
        self.assertEqual({f.symbol for f in findings}, {"swallowErrParam", "swallowErrorParam", "returnEmptyString"})

        py = (
            "async def close_conn(c):\n"
            "    try:\n"
            "        await c.close()\n"
            "    except Exception:\n"
            "        pass\n"
        )
        self.assertEqual(inspect_fallbacks_text("pkg/async_cleanup.py", py, HygieneConfig()), [])

    def test_single_line_catch_empty_object_and_nul_byte_ast_resilience(self) -> None:
        ts = (
            "export function emptyObjCatch() {\n"
            "  try { work(); } catch (e) { return {}; }\n"
            "}\n"
            "export function backtickBeforeCatch() {\n"
            "  try { return `https://example.com/${x}`; } catch (e) { return {}; }\n"
            "}\n"
        )
        findings = inspect_fallbacks_text("web/single.ts", ts, HygieneConfig())
        self.assertEqual({f.symbol for f in findings}, {"emptyObjCatch", "backtickBeforeCatch"})

        from sulde.hygiene._imports import extract_py_refs_over_approx
        from sulde.hygiene.scaling import inspect_scaling_text
        from sulde.hygiene.structure import inspect_edit_hygiene
        from sulde.hygiene.test_integrity import inspect_test_file
        from sulde.hygiene.upgrade import inspect_symlink_path_eq

        nul_py = "def f():\n    x = 1\x00\n"
        self.assertEqual(inspect_fallbacks_text("a.py", nul_py, HygieneConfig()), [])
        self.assertEqual(inspect_edit_hygiene("a.py", nul_py, HygieneConfig()), [])
        self.assertEqual(inspect_scaling_text("a.py", nul_py, HygieneConfig()), [])
        self.assertEqual(inspect_test_file("tests/test_nul.py", nul_py, HygieneConfig()), [])
        self.assertEqual(inspect_symlink_path_eq("a.py", nul_py), [])
        self.assertEqual(extract_py_refs_over_approx("a.py", "import x\n\x00")[0], set())


if __name__ == "__main__":
    unittest.main()
