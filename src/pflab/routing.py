"""Opt-in review dispatcher with semantic cache keys, sanitization guards, and receipt verification."""

import hashlib
import inspect
import json
import os
import re
import tempfile
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows fallback
    fcntl = None

from . import agents, ledger

SCHEMA_VERSION = "v2"
VALID_STAGES = {"extract", "design", "argument", "synthesis", "final", "fixture"}

UNSAFE_PATTERN = re.compile(
    r"(/Users/|/Volumes/|/home/|[A-Za-z]:\\Users\\|Bearer\s+[A-Za-z0-9._-]+|api[_-]?key\s*=|BEGIN\s+PRIVATE\s+KEY)",
    re.I,
)


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(f.name, path)


def signature(v):
    return hashlib.sha256(
        json.dumps(v, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def cache_key(stage, backend, model, prompt, *, effort="", schema_version=SCHEMA_VERSION):
    """Semantic cache key decoupled from unrelated source-file edits."""
    return signature([schema_version, stage, backend, model, effort, prompt])


def validate(stage, r):
    if (
        not isinstance(r, dict)
        or not isinstance(r.get("issues"), list)
        or not all(isinstance(i, str) for i in r["issues"])
        or not isinstance(r.get("revision"), str)
        or not r["revision"].strip()
    ):
        raise ValueError("invalid response")
    if stage == "final":
        verdict = re.match(r"^(PASS|REVISE)(?![A-Za-z_])", r["revision"].strip())
        if not verdict or (verdict[1] == "PASS" and r["issues"]):
            raise ValueError("inconsistent verdict")
    return r


def dispatch(
    stage,
    body,
    backend,
    *,
    folder=None,
    runner=agents.run,
    retry=False,
    effort=None,
    max_retries=2,
    ledger_path=None,
    config_path=None,
):
    if stage not in VALID_STAGES:
        raise ValueError(f"unknown stage: {stage}")
    if len(body) > 6000 or UNSAFE_PATTERN.search(body):
        raise ValueError("use a short sanitized summary without local paths or credentials")

    prompt = (
        "Do not call tools, browse, or access files. Answer strictly from the provided summary. "
        "Return ONLY a JSON object with keys 'issues' (array of strings) and 'revision' (non-empty string).\n"
        + body
    )
    purpose = {"extract": "extract", "argument": "draft", "synthesis": "draft"}.get(
        stage, "review"
    )
    resolved_effort = agents.resolve_effort(stage=stage, purpose=purpose, effort=effort)
    folder = Path(folder) if folder else (Path.cwd() / "runs" / "routes")
    folder.mkdir(parents=True, exist_ok=True)
    log_target = ledger_path or (folder.parent / "ledger.jsonl")

    def invoke(backend_name, model, call):
        key = cache_key(stage, backend_name, model, prompt, effort=resolved_effort)
        file = folder / (key + ".json")
        with (folder / (key + ".lock")).open("a", encoding="utf-8") as lock:
            if fcntl is not None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            if file.exists():
                data = json.loads(file.read_text(encoding="utf-8"))
                if data.get("key") != key or data.get("digest") != signature(
                    data.get("result")
                ):
                    raise ValueError("damaged receipt")
                if data["status"] == "ok":
                    result = validate(stage, data["result"])
                    ledger.record(
                        {
                            "kind": "llm_review",
                            "stage": stage,
                            "backend": backend_name,
                            "model": model,
                            "effort": resolved_effort,
                            "cached": True,
                            "elapsed": 0.0,
                            "usage": {},
                            "attempts": [],
                        },
                        path=log_target,
                    )
                    return result, True
                if not retry:
                    raise RuntimeError(
                        "previous attempt unfinished or failed; inspect receipt before explicit retry"
                    )
            info = dict(
                key=key,
                schema=SCHEMA_VERSION,
                status="running",
                backend=backend_name,
                model=model,
                effort=resolved_effort,
                stage=stage,
                time=time.time(),
                digest=signature(None),
            )
            save(file, info)
            try:
                result = validate(stage, call())
                info.update(status="ok", result=result, digest=signature(result))
            except Exception as exc:
                info.update(
                    status="paused",
                    reason=str(exc)[:80]
                    if type(exc) is RuntimeError
                    else type(exc).__name__,
                )
                ledger.record(
                    {
                        "kind": "llm_review",
                        "stage": stage,
                        "backend": backend_name,
                        "model": model,
                        "effort": resolved_effort,
                        "cached": False,
                        "status": "paused",
                        "reason": info["reason"],
                        "elapsed": round(time.time() - info["time"], 3),
                    },
                    path=log_target,
                )
                raise
            finally:
                info["elapsed"] = round(time.time() - info["time"], 3)
                save(file, info)
            ledger.record(
                {
                    "kind": "llm_review",
                    "stage": stage,
                    "backend": backend_name,
                    "model": model,
                    "effort": resolved_effort,
                    "cached": False,
                    "status": "ok",
                    "elapsed": info["elapsed"],
                    "usage": result.get("usage", {}),
                    "attempts": result.get("attempts", []),
                    "transport": result.get("transport", "http"),
                },
                path=log_target,
            )
            return result, False

    def capture(text):
        save(
            folder / (signature([backend, prompt, text]) + ".raw.json"),
            {"reply": text, "stage": stage, "backend": backend},
        )

    runner_kwargs = {"task": prompt, "purpose": purpose, "capture": capture}
    sig = inspect.signature(runner)
    if "stage" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    ):
        runner_kwargs.update(
            stage=stage,
            effort=resolved_effort,
            max_retries=max_retries,
            config_path=config_path,
        )
    return runner(backend, invoke, **runner_kwargs)
