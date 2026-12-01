"""Blinded comparison harness for historical-research quality."""
from __future__ import annotations

import json
import re

REQUIRED = ("similarities", "differences", "promising", "risks", "explanations", "next_evidence", "uncertainty", "assessment")


def run_case(case: dict, comparisons=None) -> dict:
    """Build model input without exposing future outcome fields."""
    cutoff = case.get("cutoff")
    early = {k: v for k, v in case.get("early", {}).items() if k not in {"outcome", "future_market_cap", "later_announcements", "future_traders"}}
    analogues = []
    for row in comparisons or []:
        analogues.append({k: v for k, v in row.items() if k not in {"outcome", "status", "future_market_cap", "label"}})
    return {"identity": case.get("identity"), "cutoff": cutoff, "early": early, "comparisons": analogues,
            "instruction": "Assess this project using only information above. Return JSON fields: " + ", ".join(REQUIRED)}


def leakage(text: str, hidden: dict) -> list[str]:
    raw = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    hits = []
    for key in ("outcome", "future_market_cap", "later_announcements", "future_traders"):
        value = hidden.get(key)
        if value is not None and str(value).lower() in raw.lower():
            hits.append(key)
    return hits


def score(response: dict, *, comparisons=None, hidden=None) -> dict:
    response = response if isinstance(response, dict) else {}
    missing = [k for k in REQUIRED if not response.get(k)]
    text = json.dumps(response, ensure_ascii=False)
    leaks = leakage(text, hidden or {})
    analogue_count = len(comparisons or [])
    balance = bool(any("fail" in json.dumps(x).lower() or "collapse" in json.dumps(x).lower() for x in comparisons or []))
    return {"required_fields": len(REQUIRED) - len(missing), "missing": missing, "hindsight_leakage": leaks,
            "analogue_count": analogue_count, "failure_counterexample": balance,
            "uncertainty_explicit": bool(response.get("uncertainty")),
            "evidence_requests": len(response.get("next_evidence", [])) if isinstance(response.get("next_evidence"), list) else 0}
