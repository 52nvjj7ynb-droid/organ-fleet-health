#!/usr/bin/env python3
"""
Fleet Health Organ — extracted decision logic from discovery-engine.

A pure decider that classifies the **fleet's silent-fleet symptoms** — is the
local-cron work queue still *producing* and *completing* work, or has it gone
quiet without producing a visible widget action? "Silence on the metrics that
matter is the alarm." It returns the human-readable issues (if any), the
actionable recommendation (page the operator vs. hold), and the dormant-fleet
fail-safe that suppresses false alarms on a genuinely idle platform.

This is the pure core of discovery-engine's ``app/services/fleet_health.py``
(``check_fleet_health`` — the module's namesake). The impure parts are the
spine's job:
  * fetching the measurement atoms from the DB — the freshest
    ``LocalCronWorkItem.created_at`` across all items, and the freshest
    ``LocalCronWorkItem.completed_at`` across *completed* items — the organ is
    *handed* these in ``state``,
  * running ``unscoped()`` and reading the wall clock — ``now`` is passed in
    ``state`` (or derived deterministically from the freshest timestamp),
  * actually inserting the ``silent_fleet_alert`` PendingWidgetAction and
    paging the operator — the organ only *advises*.

The source's two false-positive avoiders are reproduced faithfully:

  1. **Dormant-fleet guard.** If NOTHING was created in the last 24h, the
     platform is genuinely idle (fresh install, deliberate pause, weekend) — the
     organ returns no issues with ``reason_skipped="fleet_dormant_24h"``, exactly
     as the source short-circuits before raising any alarm.

  2. **Conservative empty/anchor fail-safe.** With no state, no clock, and no
     timestamps to anchor the quiet window, the organ holds (no alert, low
     confidence) — it never raises a confident-wrong "the fleet is dead".

Contract (see CONTRACT.md):
  INPUT state: {
    "now": "2026-06-11T12:00:00Z" | null,   # reference clock (optional; when
                                            # absent, anchored deterministically
                                            # to the freshest activity timestamp)
    "last_created_at": "2026-06-11T11:58:00Z" | null,  # freshest
                                            # LocalCronWorkItem.created_at across
                                            # ALL items (None == none ever)
    "last_completed_at": "2026-06-11T11:55:00Z" | null # freshest
                                            # LocalCronWorkItem.completed_at across
                                            # COMPLETED items (None == none yet)
  }

  INPUT context (all optional — organ works with context absent): {
    "window_seconds": 1800,   # the quiet window; silence within it is the alarm
    "dormant_hours": 24       # nothing created in this window == dormant (skip)
  }

  OUTPUT: {
    "output": {
      "issues": ["...", ...],       # human-readable silent-fleet symptoms
      "silent": bool,               # convenience: issues is non-empty
      "reason_skipped": str | null, # "fleet_dormant_24h" when the guard fired
      "window_seconds": int,        # the window actually evaluated
      "checked_at": str | null,     # the anchored reference clock, ISO
      "recommendation": str         # none / page_operator / hold
    },
    "rationale": str,
    "self_metric": {
      "confidence": float,
      "decision_path": str,
      "silent": bool,
      "issue_count": int
    }
  }

The organ is pure: all inputs via JSON, no DB/network/clock calls, deterministic,
fail-safe to the conservative verdict (no issues, ``recommendation="hold"``, low
confidence) on malformed or empty ``state`` — it never raises a confident-wrong
"the fleet is silent". Stdlib-only.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

# Defaults mirror discovery-engine's fleet_health.py constants exactly:
#   FLEET_HEALTH_QUIET_WINDOW_SECONDS (default 30min) and the hard-coded
#   24h dormant guard in check_fleet_health().
_DEFAULT_WINDOW_SECONDS = 30 * 60
_DEFAULT_DORMANT_HOURS = 24.0

# The stable enum key the source returns when the dormant guard fires. Kept
# verbatim so downstream consumers can key off it regardless of dormant_hours.
_DORMANT_REASON = "fleet_dormant_24h"


def _parse_iso(value) -> datetime | None:
    """Parse an ISO-8601 timestamp ('...Z' or '+00:00') to a datetime, or None
    on missing/malformed input. Aware datetimes are normalised to naive UTC (the
    source stores naive UTC via app._time.utcnow_naive)."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _num(value, default: float) -> float:
    """Coerce a context value to float, falling back to ``default`` on
    None/garbage. Mirrors the try/except float() pattern in the source."""
    try:
        if value is None:
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _int(value, default: int) -> int:
    """Coerce a context value to int, falling back to ``default`` on
    None/garbage. Mirrors _quiet_window_seconds()'s try/except int()."""
    try:
        if value is None:
            return int(default)
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def decide(state: dict, context: dict | None = None) -> dict:
    """Classify the fleet's silent-fleet symptoms from handed-in activity atoms.

    Pure, deterministic, fail-safe to ``recommendation="hold"`` (never a
    confident-wrong "the fleet is dead")."""
    context = context or {}

    try:
        window_seconds = _int(context.get("window_seconds"), _DEFAULT_WINDOW_SECONDS)
        if window_seconds <= 0:
            window_seconds = _DEFAULT_WINDOW_SECONDS
        dormant_hours = _num(context.get("dormant_hours"), _DEFAULT_DORMANT_HOURS)

        if not isinstance(state, dict) or not state:
            return _hold(
                "No fleet state supplied — cannot judge fleet health; holding "
                "(no alert).",
                "empty_state", window_seconds, checked_at=None,
            )

        last_created_at = _parse_iso(state.get("last_created_at"))
        last_completed_at = _parse_iso(state.get("last_completed_at"))

        # Resolve the reference clock. The organ never reads the wall clock; the
        # spine passes state.now. For determinism without it, anchor to the
        # freshest known activity timestamp.
        now = _parse_iso(state.get("now"))
        if now is None:
            candidates = [t for t in (last_created_at, last_completed_at) if t is not None]
            now = max(candidates) if candidates else None
        if now is None:
            # No timestamps at all and no clock — cannot anchor the quiet window.
            # Fail safe: hold, do not declare the fleet silent.
            return _hold(
                "No activity timestamps and no clock — cannot anchor the quiet "
                "window; holding (no alert).",
                "no_anchor", window_seconds, checked_at=None,
            )

        window = timedelta(seconds=window_seconds)
        cutoff = now - window
        dormant_cutoff = now - timedelta(hours=dormant_hours)
        win_min = window_seconds // 60

        # --- Dormant-fleet guard (false-positive avoider #1) ------------------
        # If NOTHING was created in the last `dormant_hours`, the platform is
        # genuinely idle. Don't alarm. Faithful to the source's
        # `any_recent_24h is None` short-circuit (created_at is monotonic, so the
        # freshest created decides whether any item landed in the window).
        if last_created_at is None or last_created_at < dormant_cutoff:
            return {
                "output": {
                    "issues": [],
                    "silent": False,
                    "reason_skipped": _DORMANT_REASON,
                    "window_seconds": window_seconds,
                    "checked_at": now.isoformat(),
                    "recommendation": "none",
                },
                "rationale": (
                    "Fleet is DORMANT: nothing created in the last "
                    f"{dormant_hours:g}h (fresh install / deliberate pause / "
                    "weekend). Suppressing the silent-fleet alarm — silence here "
                    "is expected, not a failure."
                ),
                "self_metric": {
                    "confidence": 1.0,
                    "decision_path": "dormant",
                    "silent": False,
                    "issue_count": 0,
                },
            }

        # --- Silent-fleet symptom checks -------------------------------------
        issues: list[str] = []

        # Check 1: any work item created in the quiet window? Producers are the
        # conductor / personas / operator submissions / completion spawn_tasks.
        if last_created_at is None or last_created_at < cutoff:
            issues.append(
                f"No LocalCronWorkItem created in last {win_min}min — "
                "producers (conductor / personas / operator) all quiet."
            )

        # Check 2: any work item completed in the quiet window? Items flowing but
        # not completing means workers are stuck mid-claim or none are online.
        if last_completed_at is None or last_completed_at < cutoff:
            issues.append(
                f"No LocalCronWorkItem completed in last {win_min}min — "
                "workers may be stuck mid-claim or none online."
            )

        silent = bool(issues)
        if silent:
            recommendation, decision_path, confidence = "page_operator", "silent", 1.0
        else:
            recommendation, decision_path, confidence = "none", "healthy", 1.0

        return {
            "output": {
                "issues": issues,
                "silent": silent,
                "reason_skipped": None,
                "window_seconds": window_seconds,
                "checked_at": now.isoformat(),
                "recommendation": recommendation,
            },
            "rationale": _rationale(silent, issues, win_min),
            "self_metric": {
                "confidence": confidence,
                "decision_path": decision_path,
                "silent": silent,
                "issue_count": len(issues),
            },
        }
    except Exception as e:  # noqa: BLE001 — fail-safe to the conservative verdict
        return _hold(
            f"Organ error ({e}) — failing safe to no alert.",
            "decision_error", _DEFAULT_WINDOW_SECONDS, checked_at=None,
            confidence=0.0,
        )


def _rationale(silent: bool, issues: list[str], win_min: int) -> str:
    if not silent:
        return (
            f"Fleet is HEALTHY: work was created AND completed within the last "
            f"{win_min}min. The producers are firing and workers are shipping — "
            "no alarm."
        )
    return (
        f"Fleet is SILENT on {len(issues)} of the metrics that matter "
        f"(quiet window {win_min}min): "
        + " | ".join(issues)
        + " Page the operator — the failure-to-escalation loop has tripped."
    )


def _hold(rationale: str, decision_path: str, window_seconds: int, *,
          checked_at: str | None, confidence: float = 0.3) -> dict:
    """Conservative no-verdict result: no issues, NEVER page (hold)."""
    return {
        "output": {
            "issues": [],
            "silent": False,
            "reason_skipped": None,
            "window_seconds": window_seconds,
            "checked_at": checked_at,
            "recommendation": "hold",
        },
        "rationale": rationale,
        "self_metric": {
            "confidence": confidence,
            "decision_path": decision_path,
            "silent": False,
            "issue_count": 0,
        },
    }


def main() -> int:
    path = os.environ.get("ORGAN_INPUT")
    raw = open(path).read() if path else sys.stdin.read()
    try:
        payload = json.loads(raw)
        state = payload["state"]
    except Exception as e:
        print(json.dumps({"error": f"invalid input: {e}"}), file=sys.stderr)
        return 1
    print(json.dumps(decide(state, payload.get("context")), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
