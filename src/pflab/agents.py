"""Config-driven stateless OpenAI-compatible LLM adapter with tiered reasoning and retry/circuit policy."""

import json
import os
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

EFFORT_BY_STAGE = {
    "extract": "low",
    "fixture": "low",
    "final": "low",
    "argument": "medium",
    "design": "high",
    "synthesis": "high",
}

TRANSIENT_HTTP_CODES = {502, 503, 504}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _strip_json_fences(text):
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def normalize_review(data):
    revision = data.get("revision")
    if (
        isinstance(revision, list)
        and revision
        and all(isinstance(line, str) and line.strip() for line in revision)
    ):
        return dict(data, revision="\n".join(revision))
    return data


def resolve_effort(stage=None, purpose="review", effort=None):
    if effort is not None:
        return effort
    if stage in EFFORT_BY_STAGE:
        return EFFORT_BY_STAGE[stage]
    return "low" if purpose == "extract" else "high"


def load_config(config_path=None):
    """Load backend definitions from pflab.toml (or PFLAB_CONFIG env)."""
    candidates = []
    if config_path:
        candidates.append(Path(config_path))
    if os.environ.get("PFLAB_CONFIG"):
        candidates.append(Path(os.environ["PFLAB_CONFIG"]))
    candidates.extend([Path.cwd() / "pflab.toml", Path.home() / ".config/pflab/pflab.toml"])

    for path in candidates:
        if path.exists():
            return tomllib.loads(path.read_text(encoding="utf-8"))
    return {"backends": {}}


def get_backend_spec(name, *, config_path=None):
    cfg = load_config(config_path)
    backends = cfg.get("backends", {})
    if name not in backends:
        raise ValueError(
            f"backend '{name}' not configured. Copy pflab.example.toml to pflab.toml "
            f"and set [backends.{name}] with base_url, model, family, and api_key_env."
        )
    spec = dict(backends[name])
    key_env = spec.get("api_key_env", "")
    api_key = os.environ.get(key_env, "") if key_env else spec.get("api_key", "")
    if not api_key and not spec.get("allow_empty_key", False):
        raise RuntimeError(f"missing API key environment variable: {key_env or 'api_key'}")
    spec["resolved_api_key"] = api_key
    return spec


def http_request(
    name,
    base_url,
    api_key,
    model,
    task,
    *,
    effort=None,
    send_effort=True,
    loopback_only=False,
    capture=None,
    timeout=300,
    max_retries=2,
    backoff=1.5,
):
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("unsupported gateway scheme")
    if loopback_only and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ValueError("non-loopback gateway refused")

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": task}],
        "stream": False,
        "max_tokens": 8192,
    }
    if effort and send_effort:
        payload["reasoning_effort"] = effort

    handlers = [_NoRedirect()]
    if parsed.hostname in ("localhost", "127.0.0.1"):
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    attempts = []
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    overall_start = time.monotonic()

    for attempt_idx in range(max_retries + 1):
        req = urllib.request.Request(
            base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
        )
        t0 = time.monotonic()
        try:
            with opener.open(req, timeout=timeout) as res:
                response = json.load(res)
            elapsed = round(time.monotonic() - t0, 3)
            usage = {
                k: v
                for k, v in (response.get("usage") or {}).items()
                if isinstance(v, int)
            }
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                total_usage[k] += int(usage.get(k, 0))
            attempts.append({"status": 200, "elapsed": elapsed, "usage": usage})

            msg = response["choices"][0]["message"]["content"]
            if capture:
                capture(msg)
            data = normalize_review(json.loads(_strip_json_fences(msg)))
            if (
                not isinstance(data.get("issues"), list)
                or not all(isinstance(x, str) for x in data["issues"])
                or not isinstance(data.get("revision"), str)
                or not data["revision"].strip()
            ):
                raise ValueError("invalid agent response")
            return {
                "issues": data["issues"],
                "revision": data["revision"],
                "seconds": round(time.monotonic() - overall_start, 2),
                "usage": total_usage,
                "attempts": attempts,
                "transport": "http",
                "effort": effort or "default",
                "served_model": response.get("model", model),
            }
        except urllib.error.HTTPError as exc:
            elapsed = round(time.monotonic() - t0, 3)
            code = exc.code
            attempts.append({"status": code, "elapsed": elapsed, "error": f"http_{code}"})
            if code in TRANSIENT_HTTP_CODES and attempt_idx < max_retries:
                time.sleep(backoff * (attempt_idx + 1))
                continue
            raise RuntimeError(f"agent {code}") from exc
        except (urllib.error.URLError, TimeoutError, ConnectionResetError) as exc:
            elapsed = round(time.monotonic() - t0, 3)
            attempts.append({"status": 0, "elapsed": elapsed, "error": type(exc).__name__})
            if attempt_idx < max_retries and not isinstance(exc, TimeoutError):
                time.sleep(backoff * (attempt_idx + 1))
                continue
            reason = "timeout" if isinstance(exc, TimeoutError) else "unavailable"
            raise RuntimeError(f"agent {reason}") from exc


def run(
    name,
    invoke=None,
    *,
    task="",
    capture=None,
    purpose="review",
    stage=None,
    effort=None,
    max_retries=2,
    config_path=None,
):
    spec = get_backend_spec(name, config_path=config_path)
    allowed_stages = spec.get("allowed_stages")
    if allowed_stages and stage and stage not in allowed_stages:
        raise ValueError(f"backend '{name}' not eligible for stage '{stage}'")

    limit = int(spec.get("draft_timeout", 900) if purpose == "draft" else spec.get("timeout", 300))
    resolved_effort = resolve_effort(stage=stage, purpose=purpose, effort=effort)
    model = spec["model"]

    def call():
        return http_request(
            name,
            spec["base_url"],
            spec["resolved_api_key"],
            model,
            task,
            effort=resolved_effort,
            send_effort=bool(spec.get("send_reasoning_effort", True)),
            loopback_only=bool(spec.get("loopback_only", False)),
            capture=capture,
            timeout=limit,
            max_retries=max_retries,
        )

    if invoke:
        return invoke(name, model, call)
    return call()
