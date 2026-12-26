"""Deterministic offline golden evaluation suite for Paper Factory Lab."""

import json
import tempfile
import time
from pathlib import Path

from pflab import agents, gates, routing, study


def run_offline():
    results = []

    def check_case(case_id, fn):
        t0 = time.perf_counter()
        try:
            fn()
            results.append({"id": case_id, "ok": True, "elapsed": round(time.perf_counter() - t0, 4)})
        except Exception as exc:
            results.append({"id": case_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    # 1. Numeric formatting & strict comparison
    def case_format():
        assert study.format_cell("1200", "int_comma") == "1,200"
        assert study.format_cell("0.0002", "pval:3") == "<0.001"
        assert study.format_cell("0.488282", "pval:3") == "0.488"
        assert study.format_cell("0.297969", "percent:2") == "29.80%"
        assert study.clean_text("−0.04238") == study.clean_text("-0.04238")
        assert study.clean_text("0.012502") != study.clean_text("0.012378")

    check_case("A1_format_precision", case_format)

    # 2. Sanitization & secret leakage guards
    for idx, bad in enumerate(
        [
            "Local path /Users/alice/secret.csv",
            "Mount path /Volumes/private/data.sqlite",
            "Linux path /home/bob/private.dta",
            "Authorization: Bearer sk-1234567890",
            "api_key=abcdef123456",
            "-----BEGIN PRIVATE KEY-----",
            "x" * 6001,
        ],
        start=1,
    ):
        def _make(payload=bad):
            def _run():
                try:
                    routing.dispatch("final", payload, "deepseek", runner=lambda *a, **k: None)
                except ValueError:
                    return
                raise AssertionError("unsafe payload was not rejected")
            return _run

        check_case(f"B{idx}_sanitize_block", _make())

    # 3. REVISE -> PASS loop & inconsistent PASS rejection
    def case_verdict_loop():
        try:
            routing.validate("final", {"revision": "PASS looks fine", "issues": ["typo"]})
            raise AssertionError("PASS with non-empty issues must fail")
        except ValueError:
            pass

        state = {"round": 0}

        def fake_send(stage, body, backend, **kwargs):
            if state["round"] == 0 and backend == "kimi":
                return ({"revision": "REVISE fix causal claim", "issues": ["causal leap"]}, False)
            return ({"revision": "PASS consistent", "issues": []}, False)

        fams = {"deepseek": "deepseek", "kimi": "kimi"}
        v1, _ = gates.pair_parallel("v1", "deepseek", "kimi", send=fake_send, families=fams)
        assert v1 == "REOPEN"
        state["round"] = 1
        v2, _ = gates.pair_parallel("v2", "deepseek", "kimi", send=fake_send, families=fams)
        assert v2 == "SUMMARY_PASS"

    check_case("C1_revise_to_pass_loop", case_verdict_loop)

    # 4. Same-family independence rejection
    def case_same_family():
        try:
            gates.pair_parallel(
                "draft",
                "a",
                "b",
                send=lambda *a, **k: None,
                families={"a": "deepseek", "b": "deepseek"},
            )
            raise AssertionError("same-family reviewers must be rejected")
        except ValueError:
            pass

    check_case("D1_same_family_rejected", case_same_family)

    # 5. Semantic cache key isolation across reasoning_effort
    def case_cache_key():
        k1 = routing.cache_key("final", "kimi", "m", "p", effort="low")
        k2 = routing.cache_key("final", "kimi", "m", "p", effort="low")
        k3 = routing.cache_key("final", "kimi", "m", "p", effort="high")
        assert k1 == k2 and k1 != k3

    check_case("E1_semantic_cache_key", case_cache_key)

    # 6. DAG StageCache cascade invalidation
    def case_dag_cache():
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inp = root / "in.txt"
            outp = root / "out.txt"
            inp.write_text("v1", encoding="utf-8")
            sc = study.StageCache(root / ".cache", ledger_path=root / "ledger.jsonl")
            runs = []

            def build():
                val = inp.read_text(encoding="utf-8")
                runs.append(val)
                outp.write_text("built:" + val, encoding="utf-8")

            _, h1 = sc.run("compute", [inp], [outp], build)
            _, h2 = sc.run("compute", [inp], [outp], build)
            inp.write_text("v2", encoding="utf-8")
            _, h3 = sc.run("compute", [inp], [outp], build)
            assert (h1, h2, h3) == (False, True, False) and runs == ["v1", "v2"]

    check_case("F1_dag_cache_invalidation", case_dag_cache)

    # 7. Loopback-only guard
    def case_loopback_guard():
        try:
            agents.http_request(
                "local",
                "https://example.com/v1",
                "dummy",
                "m",
                "hi",
                loopback_only=True,
            )
            raise AssertionError("loopback_only must refuse remote URL")
        except ValueError:
            pass

    check_case("G1_loopback_only_guard", case_loopback_guard)

    passed = sum(1 for r in results if r["ok"])
    return {"passed": passed, "total": len(results), "cases": results}


if __name__ == "__main__":
    summary = run_offline()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    raise SystemExit(0 if summary["passed"] == summary["total"] else 1)
