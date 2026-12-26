"""Deterministic dual-review gates enforcing cross-family independence."""

from concurrent.futures import ThreadPoolExecutor

from . import agents
from .routing import dispatch, validate


def _is_pass(result):
    return result["revision"].strip().startswith("PASS") and not result["issues"]


def independent(left, right, *, families=None, config_path=None):
    """Ensure two reviewers come from distinct model families and neither is extract-only."""
    if families is None:
        cfg = agents.load_config(config_path)
        backends = cfg.get("backends", {})
        if left in backends and right in backends:
            fam_l = backends[left].get("family", left)
            fam_r = backends[right].get("family", right)
            if backends[left].get("extract_only") or backends[right].get("extract_only"):
                return False
            return fam_l != fam_r
        return left != right
    return families.get(left, left) != families.get(right, right)


def pair(
    body,
    left,
    right,
    *,
    retry=False,
    send=dispatch,
    parallel=False,
    families=None,
    config_path=None,
    **kwargs,
):
    if not independent(left, right, families=families, config_path=config_path):
        raise ValueError("requires two distinct eligible model families")
    reviews = {}
    if not parallel:
        for name in (left, right):
            result, hit = send("final", body, name, retry=retry, **kwargs)
            validate("final", result)
            reviews[name] = dict(result=result, cached=hit)
            if not _is_pass(result):
                return "REOPEN", reviews
        return "SUMMARY_PASS", reviews

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            name: pool.submit(send, "final", body, name, retry=retry, **kwargs)
            for name in (left, right)
        }
        for name in (left, right):
            result, hit = futures[name].result()
            validate("final", result)
            reviews[name] = dict(result=result, cached=hit)
    if any(not _is_pass(reviews[name]["result"]) for name in (left, right)):
        return "REOPEN", reviews
    return "SUMMARY_PASS", reviews


def pair_parallel(body, left, right, *, retry=False, send=dispatch, families=None, config_path=None, **kwargs):
    return pair(
        body,
        left,
        right,
        retry=retry,
        send=send,
        parallel=True,
        families=families,
        config_path=config_path,
        **kwargs,
    )
