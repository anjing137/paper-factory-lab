"""Self-contained study engine: declarative rendering, DAG caching, PDF/DOCX build, table & citation audits."""

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import ledger


def file_sha(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(f.name, path)


def clean_text(x):
    return re.sub(r"\s+", "", str(x).replace("−", "-").replace("–", "-").replace("--", "-"))


def format_cell(raw, fmt):
    if fmt == "int_comma":
        return f"{int(float(raw)):,}"
    if fmt.startswith("fixed:"):
        digits = int(fmt.split(":", 1)[1])
        return f"{float(raw):.{digits}f}"
    if fmt.startswith("percent:"):
        digits = int(fmt.split(":", 1)[1])
        return f"{100.0 * float(raw):.{digits}f}%"
    if fmt.startswith("pval:"):
        digits = int(fmt.split(":", 1)[1])
        val = float(raw)
        thresh = 10 ** (-digits)
        return f"<{thresh:.{digits}f}" if val < thresh else f"{val:.{digits}f}"
    return str(raw)


def format_tex_cell(raw, fmt):
    text = format_cell(raw, fmt)
    if fmt.startswith("pval:") and text.startswith("<"):
        return f"${text}$"
    if fmt.startswith("percent:"):
        return text.replace("%", r"\%")
    return text


def load_csv_rows(path):
    with Path(path).open(encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        key_col = "" if "" in fields else (fields[0] if fields else "")
        return {r[key_col]: r for r in reader}


def resolve_path(study_dir, p):
    path = Path(p)
    return path if path.is_absolute() else (Path(study_dir) / path)


def _expand_cmd(cmd, study_dir):
    return [
        sys.executable if token == "{python}" else str(token).replace("{study_dir}", str(study_dir))
        for token in cmd
    ]


class StageCache:
    """Content-addressed cache for compute / chart / delivery pipeline stages."""

    def __init__(self, cache_dir, *, ledger_path=None):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = ledger_path or ledger.default_ledger_path()

    def run(self, stage, inputs, outputs, fn, *, extra_key=None, force=False, study_id=None):
        t0 = time.perf_counter()
        in_paths = [Path(p) for p in inputs]
        out_paths = [Path(p) for p in outputs]
        in_hashes = {str(p): file_sha(p) for p in in_paths}
        stamp_file = self.cache_dir / f"{stage}.json"

        hit = False
        if not force and stamp_file.exists() and all(p.exists() for p in out_paths):
            try:
                saved = json.loads(stamp_file.read_text(encoding="utf-8"))
                out_hashes = {str(p): file_sha(p) for p in out_paths}
                if (
                    saved.get("inputs") == in_hashes
                    and saved.get("extra_key") == extra_key
                    and saved.get("outputs") == out_hashes
                ):
                    hit = True
            except (json.JSONDecodeError, OSError):
                hit = False

        if not hit:
            fn()
            missing = [str(p) for p in out_paths if not p.exists()]
            if missing:
                raise FileNotFoundError(f"stage {stage} missing outputs: {missing}")
            out_hashes = {str(p): file_sha(p) for p in out_paths}
            _save_json(
                stamp_file,
                {
                    "stage": stage,
                    "inputs": in_hashes,
                    "extra_key": extra_key,
                    "outputs": out_hashes,
                    "updated_at": round(time.time(), 3),
                },
            )

        elapsed = round(time.perf_counter() - t0, 4)
        event = {
            "kind": "pipeline_stage",
            "stage": stage,
            "cached": hit,
            "elapsed": elapsed,
        }
        if study_id:
            event["study_id"] = study_id
        ledger.record(event, path=self.ledger_path)
        return elapsed, hit


def render_table_tex(table_spec, out_dir):
    rows_map = load_csv_rows(Path(out_dir) / table_spec["source"])
    body = ""
    for row_decl in table_spec["rows"]:
        est = rows_map[row_decl["key"]]
        cells = [
            format_tex_cell(est[c["field"]], c["format"])
            for c in table_spec["columns"]
        ]
        body += f"{row_decl['label']} & " + " & ".join(cells) + " " + r"\\" + "\n"
    headers = " & ".join(table_spec["headers"])
    align = "l" + "r" * len(table_spec["columns"])
    prefix = ""
    if table_spec.get("font_size"):
        prefix += table_spec["font_size"] + "\n"
    if table_spec.get("tabcolsep"):
        prefix += f"\\setlength{{\\tabcolsep}}{{{table_spec['tabcolsep']}}}\n"
    return (
        "\\begin{center}\n"
        + prefix
        + f"\\begin{{tabular}}{{{align}}}\n"
        f"\\toprule {headers} \\\\\n"
        "\\midrule\n"
        + body
        + "\\bottomrule\n"
        "\\end{tabular}\n"
        "\\end{center}"
    )


def render_tex(spec_path, study_dir):
    study_dir = Path(study_dir)
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    delivery_cfg = spec.get("delivery", {})
    template_path = resolve_path(study_dir, delivery_cfg.get("template", "paper.tex"))
    out_dir = resolve_path(study_dir, spec.get("out_dir", "out"))
    content = template_path.read_text(encoding="utf-8")
    for table_spec in spec.get("tables", []):
        placeholder = table_spec.get("placeholder")
        if placeholder:
            content = content.replace(placeholder, render_table_tex(table_spec, out_dir))
    return content


def expected_cell_count(spec):
    return sum(len(t["rows"]) * len(t["columns"]) for t in spec.get("tables", []))


def compile_pdf(build_dir, stem_name, engine="xelatex"):
    """Self-contained LaTeX -> BibTeX -> LaTeX x2 compiler."""
    build_dir = Path(build_dir)
    tex_file = f"{stem_name}.tex"
    aux_file = build_dir / f"{stem_name}.aux"
    if not shutil.which(engine):
        raise RuntimeError(f"TeX engine not found on PATH: {engine}")

    def _run_tex():
        res = subprocess.run(
            [engine, "-interaction=nonstopmode", "-halt-on-error", tex_file],
            cwd=build_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            tail = (res.stdout + "\n" + res.stderr)[-1200:]
            raise RuntimeError(f"{engine} failed for {tex_file}:\n{tail}")

    _run_tex()
    if aux_file.exists() and "\\bibdata" in aux_file.read_text(encoding="utf-8", errors="ignore"):
        if not shutil.which("bibtex"):
            raise RuntimeError("bibtex not found on PATH")
        bib_res = subprocess.run(
            ["bibtex", stem_name],
            cwd=build_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if bib_res.returncode != 0:
            tail = (bib_res.stdout + "\n" + bib_res.stderr)[-800:]
            raise RuntimeError(f"bibtex failed for {stem_name}:\n{tail}")
    _run_tex()
    _run_tex()


def _normalize_tex_for_pandoc(tex_text):
    """Strip TeX-only layout macros that confuse Pandoc DOCX table/paragraph conversion."""
    text = re.sub(r"\\setlength\{\\tabcolsep\}\{[^}]+\}\s*", "", tex_text)
    text = re.sub(r"\\XeTeXlinebreak[^\n]*\n?", "", text)
    text = re.sub(r"\\markboth\{[^}]*\}\{[^}]*\}\s*", "", text)
    text = re.sub(r"\\bibpunct[^\n]*\n?", "", text)
    return text


def compile_docx(build_dir, stem_name):
    """Self-contained Pandoc LaTeX -> DOCX converter with optional citeproc bibliography."""
    build_dir = Path(build_dir)
    if not shutil.which("pandoc"):
        raise RuntimeError("pandoc not found on PATH")
    src_tex = build_dir / f"{stem_name}.tex"
    out_docx = build_dir / f"{stem_name}.docx"
    clean_tex = build_dir / f".{stem_name}_pandoc.tex"
    clean_tex.write_text(
        _normalize_tex_for_pandoc(src_tex.read_text(encoding="utf-8")),
        encoding="utf-8",
    )
    cmd = [
        "pandoc",
        clean_tex.name,
        "--from=latex",
        "--to=docx",
        "--resource-path=.",
        "-o",
        out_docx.name,
    ]
    if (build_dir / "references.bib").exists():
        cmd.extend(["--bibliography=references.bib", "--citeproc"])
    try:
        res = subprocess.run(
            cmd,
            cwd=build_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"pandoc failed:\n{res.stderr[-800:]}")
    finally:
        clean_tex.unlink(missing_ok=True)


def audit_tables(spec_path, artifact_dir, out_dir):
    """Verify every declared table cell in both PDF and DOCX against estimation CSVs."""
    import docx
    import fitz

    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    artifact_dir = Path(artifact_dir)
    out_dir = Path(out_dir)
    base_name = spec["artifact_stem"]
    doc = docx.Document(artifact_dir / f"{base_name}.docx")
    pdf_path = artifact_dir / f"{base_name}.pdf"

    csv_cache = {}
    count = 0
    with fitz.open(pdf_path) as pdf:
        if len(pdf) < 1:
            raise ValueError("compiled PDF has zero pages")
        full_pages = [clean_text(page.get_text()) for page in pdf]
        for idx, table_spec in enumerate(spec.get("tables", [])):
            src_name = table_spec["source"]
            if src_name not in csv_cache:
                csv_cache[src_name] = load_csv_rows(out_dir / src_name)
            rows_map = csv_cache[src_name]
            table = doc.tables[idx]
            declared_rows = table_spec["rows"]
            if len(table.rows) != len(declared_rows) + 1:
                raise ValueError(
                    f"row count mismatch in table {table_spec['id']}: "
                    f"{len(table.rows)} != {len(declared_rows) + 1}"
                )
            page_idx = table_spec.get("pdf_page")
            page_haystack = (
                full_pages[page_idx]
                if page_idx is not None
                else "".join(full_pages)
            )
            columns = table_spec["columns"]
            for row_i, row_decl in enumerate(declared_rows):
                key = row_decl["key"]
                if key not in rows_map:
                    raise ValueError(f"missing estimation row {key} in {src_name}")
                est = rows_map[key]
                values = [format_cell(est[c["field"]], c["format"]) for c in columns]
                expected = [row_decl["label"], *values]
                actual = [
                    "".join(c._tc.xpath('.//*[local-name()="t"]/text()'))
                    for c in table.rows[row_i + 1].cells
                ]
                if len(actual) != len(expected) or not all(
                    clean_text(a) == clean_text(b) for a, b in zip(actual, expected)
                ):
                    raise ValueError(("Word", table_spec["id"], key, actual, expected))
                if clean_text("".join(expected)) not in page_haystack:
                    raise ValueError(("PDF", table_spec["id"], key, expected))
                count += len(values)
    expected_total = expected_cell_count(spec)
    if count != expected_total:
        raise ValueError(f"verified cells {count} != declared {expected_total}")
    return count


def parse_bib_keys(bib_text):
    return set(re.findall(r"@\w+\s*\{\s*([^,\s]+)\s*,", bib_text))


def parse_tex_citations(tex_text):
    clean_lines = [re.sub(r"(?<!\\)%.*$", "", line) for line in tex_text.splitlines()]
    body = "\n".join(clean_lines)
    keys = set()
    pattern = re.compile(
        r"\\cite(?:p|t|alt|alp|author|year|num)?\*?(?:\[[^\]]*\])*\{([^}]+)\}"
    )
    for match in pattern.finditer(body):
        for token in match.group(1).split(","):
            k = token.strip()
            if k:
                keys.add(k)
    return keys


def audit_citations(tex_src, bib_path, manifest_path=None, pdf_path=None, docx_path=None):
    """Bidirectional citation audit: zero undefined cites, zero uncited bib entries, verified manifest."""
    cited = parse_tex_citations(tex_src)
    defined = parse_bib_keys(Path(bib_path).read_text(encoding="utf-8"))
    missing = sorted(cited - defined)
    unused = sorted(defined - cited)
    if missing:
        raise ValueError(f"undefined citation keys in TeX: {missing}")
    if unused:
        raise ValueError(f"unused entries in BibTeX: {unused}")

    if manifest_path:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        entries = manifest.get("entries", manifest)
        unverified = []
        for k in sorted(cited):
            meta = entries.get(k)
            if (
                not isinstance(meta, dict)
                or meta.get("status") != "verified"
                or not str(meta.get("evidence", "")).strip()
            ):
                unverified.append(k)
        if unverified:
            raise ValueError(f"unverified citations in manifest: {unverified}")

    if pdf_path:
        import fitz

        with fitz.open(pdf_path) as pdf:
            pdf_text = "\n".join(page.get_text() for page in pdf)
        if "(?)" in pdf_text or "[?]" in pdf_text or "（?）" in pdf_text or "??" in pdf_text:
            raise ValueError("unresolved citation marker detected in PDF")

    if docx_path:
        import docx

        d = docx.Document(docx_path)
        doc_text = "\n".join(p.text for p in d.paragraphs)
        if "(?)" in doc_text or "[?]" in doc_text or "（?）" in doc_text or "??" in doc_text:
            raise ValueError("unresolved citation marker detected in DOCX")

    return len(cited)


def verify_reviews(spec, study_dir):
    """Validate pinned review receipts declared in study_spec.json."""
    from .routing import signature, validate

    study_dir = Path(study_dir)
    reviews_cfg = spec.get("reviews")
    if not reviews_cfg:
        return {"checked": 0, "status": "none_declared"}

    checked = 0
    pair_cfg = reviews_cfg.get("independent_pair")
    if pair_cfg:
        summary_path = resolve_path(study_dir, pair_cfg["summary_file"])
        summary_sha = file_sha(summary_path)
        pair_path = resolve_path(study_dir, pair_cfg["pair_file"])
        pair_data = json.loads(pair_path.read_text(encoding="utf-8"))
        if pair_data.get("sha256") != summary_sha or not pair_data.get("passed"):
            raise ValueError("independent pair abstract changed or rejected")

        receipts_dir = resolve_path(study_dir, pair_cfg["receipts_dir"])
        receipts = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in receipts_dir.glob("?" * 64 + ".json")
        ]
        for req in pair_cfg.get("required", []):
            name = req["backend"]
            model = req.get("model")
            r = pair_data["records"][name]["review"]
            validate("final", r)
            if not r["revision"].strip().startswith("PASS") or r["issues"]:
                raise ValueError(f"independent review reopened: {name}")
            if not any(
                x.get("backend") == name
                and x.get("stage") == "final"
                and x.get("status") == "ok"
                and (model is None or x.get("model") == model)
                and x.get("result") == r
                and x.get("digest") == signature(r)
                for x in receipts
            ):
                raise ValueError(f"missing matching receipt for {name}")
            checked += 1

    return {"checked": checked, "status": "ok"}


def deliver_study(spec_path, study_dir, *, cache=True, ledger_path=None):
    """Self-contained TeX -> PDF/DOCX compilation with content-addressed caching and strict audits."""
    t0 = time.perf_counter()
    study_dir = Path(study_dir).resolve()
    spec_path = Path(spec_path).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    delivery_cfg = spec.get("delivery", {})
    out_dir = resolve_path(study_dir, spec.get("out_dir", "out"))
    build_dir = out_dir / delivery_cfg.get("build_subdir", "build")
    (build_dir / "style").mkdir(parents=True, exist_ok=True)

    stem_name = spec["artifact_stem"]
    stem = build_dir / stem_name
    files = [stem.with_suffix(".pdf"), stem.with_suffix(".docx")]
    stamp = build_dir / "receipt.json"
    src = render_tex(spec_path, study_dir)
    engine = delivery_cfg.get("tex_engine", "xelatex")

    deps = [spec_path, Path(__file__)]
    for rel in delivery_cfg.get("deps", []):
        deps.append(resolve_path(study_dir, rel))
    for asset in delivery_cfg.get("assets", []):
        deps.append(resolve_path(study_dir, asset["src"]))

    cit_cfg = spec.get("citations") or {}
    bib_path = resolve_path(study_dir, cit_cfg["bib_file"]) if cit_cfg.get("bib_file") else None
    bst_path = resolve_path(study_dir, cit_cfg["bst_file"]) if cit_cfg.get("bst_file") else None
    manifest_path = (
        resolve_path(study_dir, cit_cfg["manifest_file"])
        if cit_cfg.get("manifest_file")
        else None
    )
    for extra in (bib_path, bst_path, manifest_path):
        if extra:
            deps.append(extra)

    key = [hashlib.sha256(src.encode("utf-8")).hexdigest(), engine] + [file_sha(p) for p in deps]
    hit = (
        cache
        and stamp.exists()
        and all(p.exists() for p in files)
        and json.loads(stamp.read_text(encoding="utf-8")) == key + [file_sha(p) for p in files]
    )

    if not hit:
        stem.with_suffix(".tex").write_text(src, encoding="utf-8")
        if bib_path:
            shutil.copy2(bib_path, build_dir / "references.bib")
        if bst_path:
            bst_dest = build_dir / cit_cfg.get("bst_dest", bst_path.name)
            bst_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bst_path, bst_dest)
        for asset in delivery_cfg.get("assets", []):
            src_asset = resolve_path(study_dir, asset["src"])
            dst_asset = build_dir / asset["dest"]
            dst_asset.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_asset, dst_asset)
        compile_pdf(build_dir, stem_name, engine=engine)
        compile_docx(build_dir, stem_name)

    verified_cells = audit_tables(spec_path, build_dir, out_dir)
    verified_citations = (
        audit_citations(
            src,
            bib_path,
            manifest_path=manifest_path,
            pdf_path=files[0],
            docx_path=files[1],
        )
        if bib_path
        else 0
    )
    if not hit:
        _save_json(stamp, key + [file_sha(p) for p in files])

    elapsed = round(time.perf_counter() - t0, 4)
    ledger.record(
        {
            "kind": "pipeline_stage",
            "study_id": spec.get("study_id", study_dir.name),
            "stage": "delivery",
            "cached": bool(hit),
            "elapsed": elapsed,
            "verified_cells": verified_cells,
            "verified_citations": verified_citations,
        },
        path=ledger_path or ledger.default_ledger_path(study_dir),
    )
    return {
        "elapsed": elapsed,
        "cached": bool(hit),
        "verified_cells": verified_cells,
        "verified_citations": verified_citations,
        "pdf": str(files[0]),
        "docx": str(files[1]),
    }


def run_study(study_dir, *, force=False, check_reviews=True, ledger_path=None):
    """Run a declarative study end-to-end: pins -> compute -> chart -> delivery -> review gates."""
    t0 = time.perf_counter()
    study_dir = Path(study_dir).resolve()
    spec_path = study_dir / "study_spec.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    study_id = spec.get("study_id", study_dir.name)
    out_dir = resolve_path(study_dir, spec.get("out_dir", "out"))
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = ledger_path or ledger.default_ledger_path(study_dir)

    pins = {}
    pin_rel = spec.get("pin_file")
    if pin_rel:
        pins = json.loads(resolve_path(study_dir, pin_rel).read_text(encoding="utf-8"))
        for rel, expected_h in pins.items():
            if not rel.startswith("out/"):
                if file_sha(resolve_path(study_dir, rel)) != expected_h:
                    raise ValueError(f"pin mismatch before compute: {rel}")

    cache = StageCache(out_dir / ".stage_cache", ledger_path=log_path)
    stages = {}

    comp_cfg = spec.get("compute")
    if comp_cfg:
        def _run_compute():
            for rel in comp_cfg.get("clean_before", []):
                resolve_path(study_dir, rel).unlink(missing_ok=True)
            for cmd in comp_cfg["commands"]:
                subprocess.run(
                    _expand_cmd(cmd, study_dir),
                    cwd=study_dir,
                    check=True,
                    timeout=comp_cfg.get("timeout", 300),
                )

        c_elapsed, c_hit = cache.run(
            "compute",
            inputs=[resolve_path(study_dir, p) for p in comp_cfg["inputs"]],
            outputs=[resolve_path(study_dir, p) for p in comp_cfg["outputs"]],
            fn=_run_compute,
            force=force,
            study_id=study_id,
        )
        stages["compute"] = {"elapsed": c_elapsed, "cached": c_hit}

    for rel, expected_h in pins.items():
        if file_sha(resolve_path(study_dir, rel)) != expected_h:
            raise ValueError(f"pin mismatch after compute: {rel}")

    chart_cfg = spec.get("chart")
    if chart_cfg:
        def _run_chart():
            for cmd in chart_cfg["commands"]:
                subprocess.run(
                    _expand_cmd(cmd, study_dir),
                    cwd=study_dir,
                    check=True,
                    timeout=chart_cfg.get("timeout", 120),
                )

        ch_elapsed, ch_hit = cache.run(
            "chart",
            inputs=[resolve_path(study_dir, p) for p in chart_cfg["inputs"]],
            outputs=[resolve_path(study_dir, p) for p in chart_cfg["outputs"]],
            fn=_run_chart,
            force=force,
            study_id=study_id,
        )
        stages["chart"] = {"elapsed": ch_elapsed, "cached": ch_hit}

    delivery_res = deliver_study(
        spec_path, study_dir, cache=not force, ledger_path=log_path
    )
    stages["delivery"] = {
        "elapsed": delivery_res["elapsed"],
        "cached": delivery_res["cached"],
    }

    review_res = verify_reviews(spec, study_dir) if check_reviews else {"checked": 0, "status": "skipped"}

    return {
        "study_id": study_id,
        "stages": stages,
        "verified_cells": delivery_res["verified_cells"],
        "verified_citations": delivery_res["verified_citations"],
        "reviews": review_res,
        "elapsed": round(time.perf_counter() - t0, 4),
    }
