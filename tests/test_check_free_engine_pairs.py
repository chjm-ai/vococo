import sys
from copy import deepcopy

import pytest

from scripts.check_free_engine_pairs import check_pairs, main


@pytest.fixture
def pair():
    record = dict(upstream="fixture", actual_model="fixture-model", actual_effort="low", state="cold",
                  permission_fingerprint="fixture-scope", start_commit="fixture-commit", fixture_digest="fixture-input",
                  model_evidence="fixture-model-log", effort_evidence="fixture-effort-log",
                  outcome="correct", first_text_ms=10, acceptance_ms=12, cost_usd=None)
    return dict(case="short", sdk=record, free=deepcopy(record))


def test_failure_is_kept_without_inventing_metrics(pair):
    pair["free"].update(outcome="failed", first_text_ms=None, acceptance_ms=None)
    result, = check_pairs([pair])
    assert result["free"] == dict(outcome="failed", first_text_ms=None, acceptance_ms=None, cost_usd=None)
    assert "model_evidence" not in repr(result)


@pytest.mark.parametrize("field", ["actual_model", "actual_effort", "upstream", "permission_fingerprint", "start_commit",
                                  "fixture_digest", "state"])
def test_mismatched_pair_is_not_scored(pair, field):
    pair["free"][field] = "warm" if field == "state" else "different"
    assert check_pairs([pair]) == [{"pair": 1, "excluded": [f"mismatch.{field}"]}]


def test_configuration_alone_is_insufficient(pair):
    pair["sdk"].pop("effort_evidence")
    pair["free"]["cost_usd"] = False
    assert set(check_pairs([pair])[0]["excluded"]) == {"sdk.effort_evidence", "free.cost_usd"}


def test_correct_result_is_counted_even_without_acceptance_timing(pair):
    pair["free"]["acceptance_ms"] = None
    assert check_pairs([pair])[0]["free"]["outcome"] == "correct"


def test_cli_rejects_repeated_fields(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-pair.json"
    path.write_text('[{"sdk": {"actual_model": "a", "actual_model": "b"}}]', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["check_free_engine_pairs.py", str(path)])
    with pytest.raises(SystemExit) as result:
        main()
    assert result.value.code == 2
