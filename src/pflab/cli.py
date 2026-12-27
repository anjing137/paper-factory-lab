"""Unified CLI for Paper Factory Lab: doctor, init, run, audit, review, ledger."""

import argparse
import json
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import gates, ledger, refs, routing, study


def _detect_cjk_font():
    sys_name = platform.system()
    if sys_name == "Darwin":
        candidates = ["Songti SC", "PingFang SC", "STSong"]
    elif sys_name == "Windows":
        candidates = ["SimSun", "Microsoft YaHei", "FangSong"]
    else:
        candidates = ["Noto Serif CJK SC", "FandolSong", "AR PL UMing CN"]

    fc_list = shutil.which("fc-list")
    if fc_list:
        try:
            out = subprocess.check_output([fc_list, ":family"], text=True, stderr=subprocess.DEVNULL)
            installed = {line.strip() for line in out.splitlines() if line.strip()}
            for name in candidates:
                if any(name in fam for fam in installed):
                    return name
        except Exception:
            pass
    return candidates[0]


def cmd_doctor(args):
    tools = {
        "python": sys.executable,
        "xelatex": shutil.which("xelatex"),
        "bibtex": shutil.which("bibtex"),
        "pandoc": shutil.which("pandoc"),
    }
    deps = {}
    for mod in ("fitz", "docx"):
        try:
            __import__(mod)
            deps[mod] = True
        except ImportError:
            deps[mod] = False

    cjk_font = _detect_cjk_font()
    missing = [k for k, v in tools.items() if not v] + [k for k, v in deps.items() if not v]
    report = {
        "platform": platform.platform(),
        "tools": tools,
        "python_packages": deps,
        "detected_cjk_font": cjk_font,
        "ready": len(missing) == 0,
        "missing": missing,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["ready"] else 1)


def cmd_run(args):
    res = study.run_study(
        args.study_dir,
        force=args.force,
        check_reviews=not args.skip_reviews,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_audit(args):
    study_dir = Path(args.study_dir).resolve()
    spec_path = study_dir / "study_spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    out_dir = study.resolve_path(study_dir, spec.get("out_dir", "out"))
    build_dir = out_dir / spec.get("delivery", {}).get("build_subdir", "build")
    cells = study.audit_tables(spec_path, build_dir, out_dir)
    cit_cfg = spec.get("citations") or {}
    cites = 0
    if cit_cfg.get("bib_file"):
        bib_path = study.resolve_path(study_dir, cit_cfg["bib_file"])
        manifest_path = (
            study.resolve_path(study_dir, cit_cfg["manifest_file"])
            if cit_cfg.get("manifest_file")
            else None
        )
        stem = build_dir / spec["artifact_stem"]
        cites = study.audit_citations(
            study.render_tex(spec_path, study_dir),
            bib_path,
            manifest_path=manifest_path,
            pdf_path=stem.with_suffix(".pdf"),
            docx_path=stem.with_suffix(".docx"),
        )
    print(
        json.dumps(
            {
                "study_id": spec.get("study_id"),
                "verified_cells": cells,
                "verified_citations": cites,
            },
            ensure_ascii=False,
        )
    )


def cmd_review(args):
    study_dir = Path(args.study_dir).resolve()
    spec = json.loads((study_dir / "study_spec.json").read_text(encoding="utf-8"))
    summary_rel = (
        args.summary
        or spec.get("reviews", {}).get("independent_pair", {}).get("summary_file")
        or "final.md"
    )
    summary_path = study.resolve_path(study_dir, summary_rel)
    summary_sha = study.file_sha(summary_path)
    body = summary_path.read_text(encoding="utf-8")
    folder = study_dir / "out" / "reviews"
    verdict, reviews = gates.pair(
        body,
        args.left,
        args.right,
        retry=args.retry,
        parallel=not args.serial,
        folder=folder,
        effort=args.effort,
        config_path=args.config,
    )
    payload = {
        "sha256": summary_sha,
        "verdict": verdict,
        "passed": verdict == "SUMMARY_PASS",
        "ts": round(time.time(), 3),
        "records": {
            k: {"review": v["result"], "cache": v["cached"]}
            for k, v in reviews.items()
        },
    }
    dest = folder / "pair-latest.json"
    routing.save(dest, payload)
    print(json.dumps({"verdict": verdict, "saved": str(dest)}, ensure_ascii=False, indent=2))
    raise SystemExit(0 if payload["passed"] else 2)


def cmd_init(args):
    target = Path(args.target_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    study_id = args.study_id or target.name
    stem = f"{study_id}_paper"
    lang = args.lang

    if lang == "zh":
        cjk_font = _detect_cjk_font()
        headers = ["设定", "观测数", "系数", "标准误", "$p$ 值"]
        rows_decl = [
            {"key": "ols", "label": "基准回归"},
            {"key": "fe", "label": "固定效应"},
        ]
        tex_body = (
            "\\documentclass[11pt,a4paper]{article}\n"
            "\\usepackage{xeCJK}\n"
            f"\\setCJKmainfont{{{cjk_font}}}\n"
            "\\usepackage{booktabs}\n"
            "\\usepackage[margin=25mm]{geometry}\n"
            "\\title{最小示例研究}\n"
            "\\author{Paper Factory Lab}\n"
            "\\date{\\today}\n"
            "\\begin{document}\n"
            "\\maketitle\n"
            "\\section{主要结果}\n"
            "表 1 报告了基准回归与固定效应估计结果。\n"
            "\\begin{table}[htbp]\n"
            "\\centering\n"
            "\\caption{基准与固定效应结果}\n"
            "MAINROWS\n"
            "\\end{table}\n"
            "\\end{document}\n"
        )
        summary_text = (
            "Independent review of synthetic claims (issues=[] if none, revision starts with PASS or REVISE). "
            "Sample N=500; baseline OLS b=0.1234 (SE=0.0456, p=0.007); fixed-effects b=0.0182 (SE=0.0315, p=0.563). "
            "Conclusion reports conditional association only, no causal claim.\n"
        )
    else:
        headers = ["Specification", "N", "Coef.", "Std. Err.", "$p$-value"]
        rows_decl = [
            {"key": "ols", "label": "Baseline OLS"},
            {"key": "fe", "label": "Fixed Effects"},
        ]
        tex_body = (
            "\\documentclass[11pt,a4paper]{article}\n"
            "\\usepackage{booktabs}\n"
            "\\usepackage[margin=25mm]{geometry}\n"
            "\\title{Minimal Empirical Study}\n"
            "\\author{Paper Factory Lab}\n"
            "\\date{\\today}\n"
            "\\begin{document}\n"
            "\\maketitle\n"
            "\\section{Main Results}\n"
            "Table 1 reports baseline OLS and fixed-effects estimates.\n"
            "\\begin{table}[htbp]\n"
            "\\centering\n"
            "\\caption{Baseline and Fixed-Effects Estimates}\n"
            "MAINROWS\n"
            "\\end{table}\n"
            "\\end{document}\n"
        )
        summary_text = (
            "Independent review of synthetic claims (issues=[] if none, revision starts with PASS or REVISE). "
            "Sample N=500; baseline OLS b=0.1234 (SE=0.0456, p=0.007); fixed-effects b=0.0182 (SE=0.0315, p=0.563). "
            "Conclusion reports conditional association only, no causal claim.\n"
        )

    spec = {
        "study_id": study_id,
        "artifact_stem": stem,
        "out_dir": "out",
        "compute": {
            "commands": [["{python}", "-B", "analyse.py"]],
            "inputs": ["analyse.py"],
            "outputs": ["out/results.csv"],
        },
        "delivery": {
            "template": "paper.tex",
            "build_subdir": "build",
            "tex_engine": "xelatex",
            "deps": ["paper.tex", "out/results.csv"],
            "assets": [],
        },
        "tables": [
            {
                "id": "main_table",
                "placeholder": "MAINROWS",
                "source": "results.csv",
                "headers": headers,
                "columns": [
                    {"field": "N", "format": "int_comma"},
                    {"field": "b", "format": "fixed:4"},
                    {"field": "se", "format": "fixed:4"},
                    {"field": "p", "format": "pval:3"},
                ],
                "rows": rows_decl,
            }
        ],
    }
    (target / "study_spec.json").write_text(
        json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (target / "analyse.py").write_text(
        """\"\"\"Minimal deterministic estimator scaffold.\"\"\"

import csv
from pathlib import Path

out = Path(__file__).resolve().parent / "out"
out.mkdir(exist_ok=True)

rows = [
    {"": "ols", "N": 500, "b": 0.1234, "se": 0.0456, "p": 0.007},
    {"": "fe", "N": 500, "b": 0.0182, "se": 0.0315, "p": 0.563},
]
with (out / "results.csv").open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=["", "N", "b", "se", "p"])
    w.writeheader()
    w.writerows(rows)
""",
        encoding="utf-8",
    )
    (target / "paper.tex").write_text(tex_body, encoding="utf-8")
    (target / "final.md").write_text(summary_text, encoding="utf-8")
    print(json.dumps({"initialized": str(target), "study_id": study_id, "lang": lang}, ensure_ascii=False))


def cmd_ledger(args):
    path = Path(args.path) if args.path else None
    print(json.dumps(ledger.summarize(path), ensure_ascii=False, indent=2))


def cmd_verify_refs(args):
    report = refs.verify_study_refs(args.study_dir, write_manifest=args.write)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(1 if report["critical_issues"] else 0)


def main():
    parser = argparse.ArgumentParser(prog="pflab")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check TeX, BibTeX, Pandoc, Python packages, and fonts")
    p_doc.set_defaults(func=cmd_doctor)

    p_run = sub.add_parser("run", help="Run a declarative study end-to-end")
    p_run.add_argument("study_dir")
    p_run.add_argument("--force", action="store_true")
    p_run.add_argument("--skip-reviews", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_audit = sub.add_parser("audit", help="Audit PDF and DOCX tables & citations")
    p_audit.add_argument("study_dir")
    p_audit.set_defaults(func=cmd_audit)

    p_rev = sub.add_parser("review", help="Run independent dual review on a study summary")
    p_rev.add_argument("study_dir")
    p_rev.add_argument("--left", required=True)
    p_rev.add_argument("--right", required=True)
    p_rev.add_argument("--summary", default=None)
    p_rev.add_argument("--effort", default=None)
    p_rev.add_argument("--config", default=None)
    p_rev.add_argument("--retry", action="store_true")
    p_rev.add_argument("--serial", action="store_true")
    p_rev.set_defaults(func=cmd_review)

    p_init = sub.add_parser("init", help="Scaffold a new minimal declarative study")
    p_init.add_argument("target_dir")
    p_init.add_argument("--study-id", default=None)
    p_init.add_argument("--lang", choices=["en", "zh"], default="en")
    p_init.set_defaults(func=cmd_init)

    p_led = sub.add_parser("ledger", help="Print run ledger summary")
    p_led.add_argument("--path", default=None)
    p_led.set_defaults(func=cmd_ledger)

    p_vr = sub.add_parser("verify-refs", help="Dual-source verify BibTeX DOIs via Crossref + OpenAlex")
    p_vr.add_argument("study_dir")
    p_vr.add_argument("--write", action="store_true", help="Write verified entries to citation_manifest.json")
    p_vr.set_defaults(func=cmd_verify_refs)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
