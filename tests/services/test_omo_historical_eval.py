from sniper_office.services.omo_historical_eval import run_case, score


def test_blinded_case_excludes_future_fields_and_labels():
    prompt = run_case({"identity": "x", "cutoff": 10, "early": {"idea": "infra", "outcome": "collapsed", "future_market_cap": 1_000_000}, "hidden": "x"}, [{"name": "analog", "status": "failure", "outcome": "bad"}])
    assert "outcome" not in prompt["early"] and "future_market_cap" not in prompt["early"]
    assert "status" not in prompt["comparisons"][0]


def test_score_requires_counterarguments_and_no_hindsight():
    response = {k: ["x"] for k in ("similarities", "differences", "promising", "risks", "explanations", "next_evidence")}
    response.update(uncertainty="unknown", assessment="conditional")
    result = score(response, comparisons=[{"reason": "collapse"}], hidden={"outcome": "collapsed"})
    assert result["required_fields"] == 8 and result["failure_counterexample"] and not result["hindsight_leakage"]
