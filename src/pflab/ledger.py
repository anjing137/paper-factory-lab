"""Append-only run ledger for local pipeline stages, LLM reviews, retries, and token accounting."""

import json
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows fallback
    fcntl = None


def default_ledger_path(base_dir=None):
    root = Path(base_dir) if base_dir else Path.cwd()
    return root / "runs" / "ledger.jsonl"


def record(entry, *, path=None):
    target = Path(path) if path else default_ledger_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(ts=round(time.time(), 3), **entry)
    line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    with target.open("a", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f, fcntl.LOCK_EX)
        f.write(line)
        f.flush()
    return payload


def load(path=None):
    target = Path(path) if path else default_ledger_path()
    if not target.exists():
        return []
    rows = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def summarize(path=None):
    rows = load(path)
    summary = {
        "events": len(rows),
        "llm_reviews": 0,
        "llm_cache_hits": 0,
        "llm_retries": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "pipeline_stages": {},
    }
    for row in rows:
        kind = row.get("kind")
        if kind == "llm_review":
            summary["llm_reviews"] += 1
            if row.get("cached"):
                summary["llm_cache_hits"] += 1
            attempts = row.get("attempts") or []
            if len(attempts) > 1:
                summary["llm_retries"] += len(attempts) - 1
            usage = row.get("usage") or {}
            summary["prompt_tokens"] += int(usage.get("prompt_tokens", 0))
            summary["completion_tokens"] += int(usage.get("completion_tokens", 0))
            summary["total_tokens"] += int(usage.get("total_tokens", 0))
        elif kind == "pipeline_stage":
            name = row.get("stage", "unknown")
            bucket = summary["pipeline_stages"].setdefault(
                name, {"runs": 0, "hits": 0, "seconds": 0.0}
            )
            bucket["runs"] += 1
            if row.get("cached"):
                bucket["hits"] += 1
            bucket["seconds"] = round(
                bucket["seconds"] + float(row.get("elapsed", 0.0)), 4
            )
    return summary
