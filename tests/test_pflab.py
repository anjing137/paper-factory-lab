"""Comprehensive unit and integration tests for Paper Factory Lab."""

import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from pflab import agents, gates, ledger, refs, routing, study
import eval_suite

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeHTTPResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class CoreTests(unittest.TestCase):
    def test_http_retry_502_and_usage_aggregation(self):
        calls = []

        class _FakeOpener:
            def open(self, req, timeout=None):
                calls.append(json.loads(req.data.decode("utf-8")))
                if len(calls) == 1:
                    raise urllib.error.HTTPError(
                        req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"")
                    )
                return _FakeHTTPResponse(
                    {
                        "model": "test-model",
                        "usage": {
                            "prompt_tokens": 100,
                            "completion_tokens": 50,
                            "total_tokens": 150,
                        },
                        "choices": [
                            {
                                "message": {
                                    "content": '```json\n{"issues":[],"revision":"PASS verified"}\n```'
                                }
                            }
                        ],
                    }
                )

        with patch("urllib.request.build_opener", return_value=_FakeOpener()):
            res = agents.http_request(
                "kimi",
                "http://127.0.0.1:8000/v1",
                "dummy-key",
                "test-model",
                "prompt",
                effort="low",
                max_retries=2,
                backoff=0.01,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["reasoning_effort"], "low")
        self.assertEqual(res["usage"]["total_tokens"], 150)
        self.assertEqual([a["status"] for a in res["attempts"]], [502, 200])

    def test_http_circuit_break_on_429(self):
        calls = []

        class _FakeOpener:
            def open(self, req, timeout=None):
                calls.append(1)
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"")
                )

        with patch("urllib.request.build_opener", return_value=_FakeOpener()):
            with self.assertRaises(RuntimeError) as ctx:
                agents.http_request(
                    "kimi",
                    "http://127.0.0.1:8000/v1",
                    "dummy-key",
                    "test-model",
                    "prompt",
                    max_retries=2,
                    backoff=0.01,
                )
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(len(calls), 1)

    def test_config_driven_backend_loading(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "pflab.toml"
            cfg.write_text(
                '[backends.demo]\nfamily = "demo"\nbase_url = "http://127.0.0.1:9999/v1"\n'
                'model = "demo-1"\nallow_empty_key = true\n',
                encoding="utf-8",
            )
            spec = agents.get_backend_spec("demo", config_path=cfg)
            self.assertEqual(spec["model"], "demo-1")
            self.assertEqual(spec["family"], "demo")

    def test_parallel_gate_concurrency(self):
        def slow_send(stage, body, backend, **kwargs):
            time.sleep(0.15)
            return ({"revision": "PASS ok", "issues": []}, False)

        t0 = time.perf_counter()
        verdict, reviews = gates.pair_parallel(
            "summary",
            "deepseek",
            "kimi",
            send=slow_send,
            families={"deepseek": "deepseek", "kimi": "kimi"},
        )
        elapsed = time.perf_counter() - t0
        self.assertEqual(verdict, "SUMMARY_PASS")
        self.assertEqual(set(reviews.keys()), {"deepseek", "kimi"})
        self.assertLess(elapsed, 0.27)

    def test_dispatch_cache_pause_and_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log_file = root / "ledger.jsonl"
            calls = []

            def fake_runner(name, invoke, **kwargs):
                def _call():
                    calls.append(1)
                    return {
                        "revision": "PASS ok",
                        "issues": [],
                        "usage": {"prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60},
                        "attempts": [{"status": 200, "elapsed": 0.05}],
                        "transport": "http",
                    }

                return invoke(name, "m1", _call)

            r1, h1 = routing.dispatch(
                "final", "clean summary", "kimi", folder=root / "r", runner=fake_runner, ledger_path=log_file
            )
            r2, h2 = routing.dispatch(
                "final", "clean summary", "kimi", folder=root / "r", runner=fake_runner, ledger_path=log_file
            )
            self.assertFalse(h1)
            self.assertTrue(h2)
            self.assertEqual(len(calls), 1)
            self.assertEqual(r1, r2)

            summary = ledger.summarize(log_file)
            self.assertEqual(summary["llm_reviews"], 2)
            self.assertEqual(summary["llm_cache_hits"], 1)
            self.assertEqual(summary["total_tokens"], 60)

    def test_citation_audit_bidirectional_and_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bib = root / "references.bib"
            bib.write_text(
                "@article{a2020, author={A}, title={T}, journal={J}, year={2020}}\n",
                encoding="utf-8",
            )
            manifest = root / "citation_manifest.json"
            manifest.write_text(
                json.dumps({"entries": {"a2020": {"status": "verified", "evidence": "DOI 10.1000/x"}}}),
                encoding="utf-8",
            )
            self.assertEqual(study.audit_citations(r"See \citep{a2020}.", bib, manifest_path=manifest), 1)
            with self.assertRaises(ValueError):
                study.audit_citations(r"See \citep{a2020,missing}.", bib, manifest_path=manifest)
            with self.assertRaises(ValueError):
                study.audit_citations("No citations.", bib, manifest_path=manifest)
            manifest.write_text(
                json.dumps({"entries": {"a2020": {"status": "pending", "evidence": ""}}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                study.audit_citations(r"See \citep{a2020}.", bib, manifest_path=manifest)

    def test_verify_refs_dual_source_gates(self):
        def fake_fetch(url):
            if "10.1000%2Fok" in url:
                if "crossref.org" in url:
                    return 200, {"message": {"title": ["Absorptive Capacity Study"], "issued": {"date-parts": [[1990]]}}}
                return 200, {"title": "Absorptive Capacity Study", "publication_year": 1990, "is_retracted": False}
            if "10.1000%2Fchimera" in url:
                if "crossref.org" in url:
                    return 200, {"message": {"title": ["Unrelated Physics Paper"], "issued": {"date-parts": [[2020]]}}}
                return 200, {"title": "Unrelated Physics Paper", "publication_year": 2020, "is_retracted": False}
            if "10.1000%2Fretracted" in url:
                if "crossref.org" in url:
                    return 200, {"message": {"title": ["Retracted Study"], "issued": {"date-parts": [[2021]]}}}
                return 200, {"title": "Retracted Study", "publication_year": 2021, "is_retracted": True}
            return 404, None

        self.assertEqual(
            refs.verify_entry({"key": "k1", "title": "Absorptive Capacity Study", "year": 1990, "doi": "10.1000/ok"}, fetcher=fake_fetch)["status"],
            "verified",
        )
        self.assertEqual(
            refs.verify_entry({"key": "k2", "title": "Agricultural Policy Study", "year": 2020, "doi": "10.1000/chimera"}, fetcher=fake_fetch)["status"],
            "chimera_conflict",
        )
        self.assertEqual(
            refs.verify_entry({"key": "k3", "title": "Retracted Study", "year": 2021, "doi": "10.1000/retracted"}, fetcher=fake_fetch)["status"],
            "retracted",
        )
        self.assertEqual(
            refs.verify_entry({"key": "k4", "title": "Ghost Paper", "year": 2022, "doi": "10.1000/missing"}, fetcher=fake_fetch)["status"],
            "confirmed_missing",
        )
        self.assertEqual(
            refs.verify_entry({"key": "k5", "title": "No DOI Paper", "year": 2016, "doi": ""}, fetcher=fake_fetch)["status"],
            "manual_required",
        )

    def test_offline_golden_eval_suite(self):
        res = eval_suite.run_offline()
        self.assertEqual(res["passed"], res["total"])
        self.assertGreaterEqual(res["total"], 12)

    @unittest.skipUnless(
        shutil.which("xelatex") and shutil.which("bibtex") and shutil.which("pandoc"),
        "TeX/BibTeX/Pandoc toolchain required for full delivery integration test",
    )
    def test_end_to_end_demo_study_and_init_cascade(self):
        with tempfile.TemporaryDirectory() as td:
            demo_copy = Path(td) / "demo_study"
            shutil.copytree(REPO_ROOT / "examples" / "demo_study", demo_copy)
            log_file = Path(td) / "ledger.jsonl"

            r1 = study.run_study(demo_copy, ledger_path=log_file)
            self.assertFalse(r1["stages"]["compute"]["cached"])
            self.assertFalse(r1["stages"]["delivery"]["cached"])
            self.assertEqual(r1["verified_cells"], 8)
            self.assertEqual(r1["verified_citations"], 2)

            r2 = study.run_study(demo_copy, ledger_path=log_file)
            self.assertTrue(r2["stages"]["compute"]["cached"])
            self.assertTrue(r2["stages"]["delivery"]["cached"])
            self.assertEqual(r2["verified_cells"], 8)
            self.assertEqual(r2["verified_citations"], 2)

            # Mutate estimator -> automatic cascade invalidation
            est = demo_copy / "analyse.py"
            est.write_text(est.read_text(encoding="utf-8").replace("2026", "2027"), encoding="utf-8")
            r3 = study.run_study(demo_copy, ledger_path=log_file)
            self.assertFalse(r3["stages"]["compute"]["cached"])
            self.assertFalse(r3["stages"]["delivery"]["cached"])
            self.assertEqual(r3["verified_cells"], 8)


if __name__ == "__main__":
    unittest.main()
