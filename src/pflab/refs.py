"""Lightweight dual-source citation verifier (Crossref + OpenAlex, zero extra deps).

Inspired by light-citation's four-gate principle:
  1. Existence: Crossref (registration agency) + OpenAlex (independent index)
  2. Identity: detect chimera citations (real DOI paired with mismatched title/year)
  3. Integrity: flag retracted works (OpenAlex is_retracted / Crossref updated-by)
  4. Non-destructive manifest updates: preserve manual verifications for no-DOI works
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _norm_words(text):
    text = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", str(text or "").lower())
    return {w for w in text.split() if len(w) > 1 or ("\u4e00" <= w <= "\u9fff")}


def _title_overlap(a, b):
    wa, wb = _norm_words(a), _norm_words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / min(len(wa), len(wb))


def parse_bib_entries(bib_path):
    text = Path(bib_path).read_text(encoding="utf-8")
    entries = {}
    for block in re.split(r"\n(?=@)", text.strip()):
        m = re.match(r"@(\w+)\s*\{\s*([^,\s]+)\s*,", block)
        if not m:
            continue
        typ, key = m.group(1).lower(), m.group(2).strip()

        def _field(name):
            fm = re.search(rf"\b{name}\s*=\s*\{{([^{{}}]*(?:\{{[^{{}}]*\}}[^{{}}]*)*)\}}", block, re.I)
            if fm:
                return re.sub(r"\s+", " ", fm.group(1)).strip()
            fm2 = re.search(rf'\b{name}\s*=\s*"([^"]*)"', block, re.I)
            return re.sub(r"\s+", " ", fm2.group(1)).strip() if fm2 else ""

        doi = _field("doi").removeprefix("https://doi.org/").removeprefix("http://doi.org/").strip()
        year_m = re.search(r"(19|20)\d{2}", _field("year"))
        entries[key] = {
            "key": key,
            "type": typ,
            "title": _field("title").replace("{", "").replace("}", ""),
            "author": _field("author"),
            "year": int(year_m.group(0)) if year_m else None,
            "doi": doi,
        }
    return entries


def _fetch_json(url, timeout=12):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "paper-factory-lab/0.2 (mailto:research@example.org)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return 200, json.load(res)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, None


def query_crossref(doi, *, fetcher=_fetch_json):
    url = "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="")
    code, data = fetcher(url)
    if code != 200 or not isinstance(data, dict):
        return {"status": code, "ok": False}
    msg = data.get("message") or {}
    titles = msg.get("title") or []
    title = titles[0] if titles else ""
    years = set()
    for date_key in ("published-print", "published-online", "issued", "created"):
        parts = (msg.get(date_key) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            years.add(parts[0][0])
    year = max(years) if years else None
    updates = msg.get("updated-by") or []
    retracted = any("retract" in str(u.get("type", "")).lower() for u in updates if isinstance(u, dict))
    return {"status": 200, "ok": True, "title": title, "year": year, "years": sorted(years), "retracted": retracted}


def query_openalex(doi, *, fetcher=_fetch_json):
    url = "https://api.openalex.org/works/https://doi.org/" + urllib.parse.quote(doi, safe="")
    code, data = fetcher(url)
    if code != 200 or not isinstance(data, dict):
        return {"status": code, "ok": False}
    return {
        "status": 200,
        "ok": True,
        "title": data.get("title") or "",
        "year": data.get("publication_year"),
        "retracted": bool(data.get("is_retracted", False)),
    }


def verify_entry(entry, *, existing_manifest_entry=None, fetcher=_fetch_json):
    doi = entry.get("doi", "").strip()
    if not doi and existing_manifest_entry:
        m = re.search(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", str(existing_manifest_entry.get("evidence", "")))
        if m:
            doi = m.group(0).rstrip(".,);")

    if not doi:
        if existing_manifest_entry and existing_manifest_entry.get("status") == "verified":
            return {
                "key": entry["key"],
                "status": "verified",
                "source": "preserved_manual",
                "evidence": existing_manifest_entry.get("evidence", ""),
            }
        return {
            "key": entry["key"],
            "status": "manual_required",
            "source": "none",
            "evidence": "No DOI in BibTeX; verify manually via publisher or CNKI page.",
        }

    cr = query_crossref(doi, fetcher=fetcher)
    oa = query_openalex(doi, fetcher=fetcher)

    if cr["status"] == 404 and oa["status"] == 404:
        return {
            "key": entry["key"],
            "doi": doi,
            "status": "confirmed_missing",
            "evidence": f"DOI {doi} returned 404 on both Crossref and OpenAlex.",
        }

    if not cr["ok"] and not oa["ok"]:
        return {
            "key": entry["key"],
            "doi": doi,
            "status": "unavailable",
            "evidence": f"Network/API unavailable (Crossref={cr['status']}, OpenAlex={oa['status']}).",
        }

    if cr.get("retracted") or oa.get("retracted"):
        return {
            "key": entry["key"],
            "doi": doi,
            "status": "retracted",
            "evidence": f"DOI {doi} flagged as retracted (Crossref={cr.get('retracted')}, OpenAlex={oa.get('retracted')}).",
        }

    # Check chimera conflict against registration/index title and year
    ref_title = cr.get("title") if cr["ok"] else oa.get("title", "")
    ref_years = set(cr.get("years") or [])
    if cr.get("year"):
        ref_years.add(cr["year"])
    if oa.get("year"):
        ref_years.add(oa["year"])
    ref_year = entry.get("year") if (entry.get("year") in ref_years) else (cr.get("year") if cr["ok"] else oa.get("year"))
    overlap = _title_overlap(entry.get("title", ""), ref_title)
    year_gap = min((abs(entry["year"] - y) for y in ref_years), default=0) if (entry.get("year") and ref_years) else 0
    if entry.get("title") and ref_title and overlap < 0.45:
        return {
            "key": entry["key"],
            "doi": doi,
            "status": "chimera_conflict",
            "evidence": f"Title mismatch (overlap={overlap:.2f}): BibTeX='{entry['title']}' vs Crossref/OpenAlex='{ref_title}'.",
        }
    if year_gap >= 2 and overlap < 0.85:
        return {
            "key": entry["key"],
            "doi": doi,
            "status": "chimera_conflict",
            "evidence": f"Year mismatch: BibTeX={entry['year']} vs Crossref/OpenAlex={sorted(ref_years)} for DOI {doi}.",
        }

    if cr["ok"] and oa["ok"]:
        return {
            "key": entry["key"],
            "doi": doi,
            "status": "verified",
            "source": "crossref+openalex",
            "evidence": f"DOI {doi} confirmed by Crossref & OpenAlex ({ref_year}, title_overlap={overlap:.2f}).",
        }

    which = "Crossref" if cr["ok"] else "OpenAlex"
    return {
        "key": entry["key"],
        "doi": doi,
        "status": "partial",
        "source": which.lower(),
        "evidence": f"DOI {doi} confirmed by {which} only; second source returned {oa['status'] if cr['ok'] else cr['status']}.",
    }


def verify_study_refs(study_dir, *, write_manifest=False, fetcher=_fetch_json):
    study_dir = Path(study_dir).resolve()
    spec = json.loads((study_dir / "study_spec.json").read_text(encoding="utf-8"))
    cit_cfg = spec.get("citations") or {}
    if not cit_cfg.get("bib_file"):
        raise ValueError("study_spec.json does not declare citations.bib_file")

    bib_path = study_dir / cit_cfg["bib_file"]
    manifest_rel = cit_cfg.get("manifest_file") or "citation_manifest.json"
    manifest_path = study_dir / manifest_rel
    existing = {}
    if manifest_path.exists():
        raw_m = json.loads(manifest_path.read_text(encoding="utf-8"))
        existing = raw_m.get("entries", raw_m)

    bib_entries = parse_bib_entries(bib_path)
    results = {}
    counts = {}
    for key, entry in bib_entries.items():
        res = verify_entry(entry, existing_manifest_entry=existing.get(key), fetcher=fetcher)
        results[key] = res
        counts[res["status"]] = counts.get(res["status"], 0) + 1

    if write_manifest:
        updated_entries = dict(existing)
        for key, res in results.items():
            if res["status"] == "verified":
                updated_entries[key] = {"status": "verified", "evidence": res["evidence"]}
            elif key not in updated_entries:
                updated_entries[key] = {"status": res["status"], "evidence": res["evidence"]}
        manifest_path.write_text(
            json.dumps(
                {"verified_date": time.strftime("%Y-%m-%d"), "entries": updated_entries},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    critical = [
        k for k, v in results.items() if v["status"] in ("confirmed_missing", "chimera_conflict", "retracted")
    ]
    return {
        "study_id": spec.get("study_id", study_dir.name),
        "total": len(results),
        "counts": counts,
        "critical_issues": critical,
        "manifest_updated": bool(write_manifest),
        "results": results,
    }
