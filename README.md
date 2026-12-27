# Paper Factory Lab (`pflab`)

[![CI](https://img.shields.io/badge/tests-offline%20%2B%20integration-brightgreen)](#testing)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | [中文文档](README_zh.md)

**Paper Factory Lab (`pflab`)** is a lightweight, deterministic empirical paper pipeline built around one core principle: **LLMs should review claims and prose, never guess numbers or silently ship unverified tables and citations.**

Inspired by [nwilmers/paper_factory](https://github.com/nwilmers/paper_factory), this project is a clean-slate architectural redesign focused on:
1. **Cell-level PDF & DOCX verification** — every declared table cell is injected from estimation CSVs via a single declarative `study_spec.json` and audited cell-by-cell in both compiled PDF and Word outputs (`28/28` injected numeric errors caught vs `0/28` with loose number matching).
2. **Bidirectional citation & DOI manifest gate** — automatic `xelatex → bibtex → xelatex × 2` and Pandoc `--citeproc` builds, enforcing zero undefined citations, zero unused BibTeX entries, verified DOI/source manifests, and zero `[?]`/`??` markers in final outputs.
3. **3-layer content-addressed DAG caching** — `compute → chart → delivery` stages hash their inputs and outputs so text edits skip re-running estimators and charts, while upstream data changes automatically cascade-invalidate downstream artifacts (`13×–17×` faster warm rebuilds).
4. **Stateless HTTP multi-model review gates** — direct OpenAI-compatible HTTP calls (cloud or local Ollama/vLLM) with per-stage `reasoning_effort`, transient HTTP 502/503/504 retry, strict 401/403/429 circuit breaking, cross-family parallel dual review (`pair_parallel`), semantic cache keys, and unified token/timing ledger (`ledger.jsonl`). Raw data never leaves your machine.

---

## Architecture

```text
study_spec.json (Single Source of Truth)
       │
       ├──► Stage 1: compute   (Python / Stata / R → results CSVs)      [SHA-256 cached]
       ├──► Stage 2: chart     (results CSVs → figures)                  [SHA-256 cached]
       └──► Stage 3: delivery  (LaTeX table injection → PDF + DOCX)      [SHA-256 cached]
                                        │
                      ┌─────────────────┴─────────────────┐
                      ▼                                   ▼
         audit_tables (PDF & DOCX)            audit_citations (TeX ↔ BibTeX ↔ Manifest)
                      │                                   │
                      └─────────────────┬─────────────────┘
                                        ▼
              gates.pair_parallel (2 distinct LLM families, sanitized summary only)
                                        │
                                        ▼
                            runs/ledger.jsonl (tokens, retries, timings)
```

---

## Quickstart (3 Minutes)

### 1. Install
```bash
git clone https://github.com/anjing137/paper-factory-lab.git
cd paper-factory-lab
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
```

### 2. Check local toolchain (`xelatex`, `bibtex`, `pandoc`, fonts)
```bash
pflab doctor
```

### 3. Run the built-in synthetic demo (PDF + DOCX + table & citation gates)
```bash
pflab run examples/demo_study
# Re-run to see 3-layer DAG cache hit (~0.15s)
pflab run examples/demo_study
```

### 4. Start your own study (English or Chinese template)
```bash
pflab init my_study --lang en   # or --lang zh
pflab run my_study
pflab audit my_study
pflab verify-refs examples/demo_study --write   # Dual-source Crossref + OpenAlex DOI & retraction audit
```

### 5. Optional: Enable cross-family LLM dual review
```bash
cp pflab.example.toml pflab.toml
export DEEPSEEK_API_KEY="your-key"
export KIMI_API_KEY="your-key"
pflab review my_study --left deepseek --right kimi
pflab ledger
```

---

## Measured Benchmarks (Local Experiments)

| Metric | Baseline | `paper-factory-lab` | Improvement |
| :--- | :--- | :--- | :--- |
| Synthetic wrong-number detection (28 faults) | 0 / 28 caught | **28 / 28 caught** | Zero silent table swaps |
| Warm full-pipeline replay (real panel + Stata + 81 cells) | 7.55 s (cold) | **0.43 s** (warm) | **17.6× faster** |
| Warm synthetic demo replay (PDF + DOCX + BibTeX) | 2.12 s (cold) | **0.16 s** (warm) | **13.4× faster** |
| Single summary review via direct HTTP (`low` effort) vs CLI wrapper | 31,246 tokens / 24.3 s | **957 tokens / 4.6 s** | **−96.9% tokens / −81.1% time** |

---

## Testing

```bash
PYTHONPATH=src:tests python3 -B -m unittest discover -s tests -v
PYTHONPATH=src python3 -B tests/eval_suite.py
```

---

## Acknowledgments & Scope

This project was inspired by [nwilmers/paper_factory](https://github.com/nwilmers/paper_factory) and redesigned independently from first principles for deterministic verification, privacy-preserving local data handling, and low-token multi-model review. Automated gates verify numeric consistency, citation integrity, and summary coherence; scientific validity and final publication responsibility remain with the human authors.

## License

MIT — see [LICENSE](LICENSE).
