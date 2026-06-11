"""Tests for the fleet-health organ. Vanilla pytest, stdlib only."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ORGAN = Path(__file__).parent / "organ.py"
_spec = importlib.util.spec_from_file_location("fleet_health_organ", ORGAN)
organ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(organ)


NOW = "2026-06-11T12:00:00Z"


def _state(**overrides) -> dict:
    base = {
        "now": NOW,
        "last_created_at": None,
        "last_completed_at": None,
    }
    base.update(overrides)
    return base


def _decide(**overrides):
    return organ.decide(_state(**overrides))


# --------------------------------------------------------------------------- #
# the four decision paths                                                      #
# --------------------------------------------------------------------------- #

def test_healthy_when_recent_create_and_complete():
    r = _decide(last_created_at="2026-06-11T11:55:00Z",
                last_completed_at="2026-06-11T11:58:00Z")
    out = r["output"]
    assert out["silent"] is False
    assert out["issues"] == []
    assert out["recommendation"] == "none"
    assert out["reason_skipped"] is None
    assert r["self_metric"]["decision_path"] == "healthy"


def test_silent_both_metrics_pages_operator():
    r = _decide(last_created_at="2026-06-11T10:00:00Z",
                last_completed_at="2026-06-11T09:00:00Z")
    out = r["output"]
    assert out["silent"] is True
    assert len(out["issues"]) == 2
    assert out["recommendation"] == "page_operator"
    assert r["self_metric"]["issue_count"] == 2
    assert r["self_metric"]["decision_path"] == "silent"


def test_workers_stuck_mid_claim_single_issue():
    # created recently (not silent on creation) but nothing completed in window
    r = _decide(last_created_at="2026-06-11T11:58:00Z",
                last_completed_at="2026-06-11T08:00:00Z")
    out = r["output"]
    assert out["silent"] is True
    assert len(out["issues"]) == 1
    assert "completed" in out["issues"][0]
    assert out["recommendation"] == "page_operator"


def test_no_producers_single_issue():
    # completed recently but nothing created in window (and not dormant)
    r = _decide(last_created_at="2026-06-11T11:00:00Z",
                last_completed_at="2026-06-11T11:58:00Z")
    out = r["output"]
    assert out["silent"] is True
    assert len(out["issues"]) == 1
    assert "created" in out["issues"][0]


def test_dormant_guard_suppresses_alarm():
    r = _decide(last_created_at="2026-06-09T08:00:00Z",
                last_completed_at="2026-06-09T08:30:00Z")
    out = r["output"]
    assert out["issues"] == []
    assert out["silent"] is False
    assert out["reason_skipped"] == "fleet_dormant_24h"
    assert out["recommendation"] == "none"
    assert r["self_metric"]["decision_path"] == "dormant"


def test_never_created_is_dormant_not_silent():
    # No items ever created -> dormant guard fires (last_created_at None), never
    # a confident-wrong "the fleet is silent".
    r = _decide(last_created_at=None, last_completed_at=None)
    assert r["output"]["reason_skipped"] == "fleet_dormant_24h"
    assert r["output"]["recommendation"] == "none"


# --------------------------------------------------------------------------- #
# fail-safe / determinism                                                      #
# --------------------------------------------------------------------------- #

def test_empty_state_holds():
    r = organ.decide({}, None)
    assert r["output"]["recommendation"] == "hold"
    assert r["output"]["silent"] is False
    assert r["self_metric"]["decision_path"] == "empty_state"


def test_none_state_holds():
    r = organ.decide(None, None)
    assert r["output"]["recommendation"] == "hold"
    assert r["self_metric"]["confidence"] < 0.5


def test_no_clock_no_timestamps_holds():
    r = organ.decide({"now": None, "last_created_at": None, "last_completed_at": None}, None)
    # last_created_at None with no clock -> no_anchor hold (cannot anchor window)
    assert r["output"]["recommendation"] == "hold"
    assert r["self_metric"]["decision_path"] == "no_anchor"


def test_clock_derived_from_freshest_when_now_absent():
    r = organ.decide({"last_created_at": "2026-06-11T11:55:00Z",
                      "last_completed_at": "2026-06-11T11:58:00Z"}, None)
    # anchored to freshest (11:58); both within 30min window -> healthy
    assert r["output"]["checked_at"] == "2026-06-11T11:58:00"
    assert r["output"]["silent"] is False


def test_malformed_timestamp_is_safe():
    r = _decide(last_created_at="not-a-date", last_completed_at="garbage")
    # unparseable created -> treated as None -> dormant guard fires
    assert r["output"]["recommendation"] in ("none", "hold")


def test_window_context_override():
    # a 2h window makes a 90-min-old creation "recent" -> not silent on creation
    r = organ.decide(
        {"now": NOW, "last_created_at": "2026-06-11T10:30:00Z",
         "last_completed_at": "2026-06-11T11:30:00Z"},
        {"window_seconds": 7200},
    )
    assert r["output"]["window_seconds"] == 7200
    assert r["output"]["silent"] is False


def test_determinism():
    a = _decide(last_created_at="2026-06-11T10:00:00Z", last_completed_at="2026-06-11T09:00:00Z")
    b = _decide(last_created_at="2026-06-11T10:00:00Z", last_completed_at="2026-06-11T09:00:00Z")
    assert a == b


def test_output_always_has_all_keys():
    for r in (
        organ.decide({}, None),
        _decide(last_created_at="2026-06-11T11:55:00Z", last_completed_at="2026-06-11T11:58:00Z"),
        _decide(last_created_at="2026-06-09T08:00:00Z"),
    ):
        out = r["output"]
        assert set(out) == {
            "issues", "silent", "reason_skipped", "window_seconds",
            "checked_at", "recommendation",
        }


# --------------------------------------------------------------------------- #
# CLI entrypoint                                                               #
# --------------------------------------------------------------------------- #

def test_cli_runs_on_samples():
    for s in sorted((Path(__file__).parent / "samples").glob("*.json")):
        out = subprocess.run(
            [sys.executable, str(ORGAN)],
            env={**os.environ, "ORGAN_INPUT": str(s)},
            capture_output=True, text=True,
        )
        assert out.returncode == 0, f"{s.name}: {out.stderr}"
        parsed = json.loads(out.stdout)
        assert "output" in parsed and "self_metric" in parsed
