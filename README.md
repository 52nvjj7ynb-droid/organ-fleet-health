# Fleet Health Organ

A **pure decider** that classifies the fleet's **silent-fleet symptoms** — is
the local-cron work queue still *producing* and *completing* work, or has it
gone quiet without producing a visible widget action? Extracted from
discovery-engine's `app/services/fleet_health.py` (`check_fleet_health`, the
module's namesake).

> **Silence on the metrics that matter is the alarm.** A persona can fail
> repeatedly, a worker can die mid-task, the queue can stall — and the operator
> only finds out by noticing nothing is shipping. This organ is the cheap
> failure-to-escalation tripwire: it reads the freshest *create* and *complete*
> timestamps and decides whether to page the operator — while suppressing the
> alarm when the fleet is *legitimately* idle.

## What it does

Given the already-fetched activity atoms for the fleet, the organ makes one pure
decision the source draws:

- **`silent` + `issues`** — the silent-fleet symptom check. Two probes over the
  quiet window (default 30m):
  1. *No item created* in the window → producers (conductor / personas /
     operator) are all quiet.
  2. *No item completed* in the window → workers may be stuck mid-claim or none
     are online.
  Each failing probe adds a human-readable line to `issues`; any issue ⇒
  `silent=true` ⇒ `recommendation="page_operator"`.

The source's **two false-positive avoiders** are reproduced faithfully:

1. **Dormant-fleet guard.** If nothing was created in the last `dormant_hours`
   (default 24h), the platform is genuinely idle (fresh install / deliberate
   pause / weekend) — the organ returns no issues with
   `reason_skipped="fleet_dormant_24h"` and never alarms.
2. **Conservative fail-safe.** With no state, no clock, and no timestamps to
   anchor the window, the organ **holds** (`recommendation="hold"`, low
   confidence). It never raises a confident-wrong "the fleet is dead".

## What stays the spine's job (kept out of the organ)

- Fetching the measurement atoms from the DB — the freshest
  `LocalCronWorkItem.created_at` across all items and the freshest
  `completed_at` across *completed* items (the organ is *handed* these in
  `state`).
- Running `unscoped()` and reading the wall clock — `now` is passed in `state`
  (or derived deterministically from the freshest timestamp).
- Actually inserting the `silent_fleet_alert` PendingWidgetAction and paging the
  operator — the organ only **advises**.

## Interface

Input (`{ "state": {...}, "context": {...} }` on stdin or `ORGAN_INPUT` file):

```json
{
  "state": {
    "now": "2026-06-11T12:00:00Z",
    "last_created_at": "2026-06-11T11:58:00Z",
    "last_completed_at": "2026-06-11T11:55:00Z"
  },
  "context": { "window_seconds": 1800, "dormant_hours": 24 }
}
```

`context` is optional; the organ works with it absent. `now` is optional — when
absent it is anchored to the freshest of `last_created_at` / `last_completed_at`.

Output:

```json
{
  "output": {
    "issues": ["No LocalCronWorkItem created in last 30min — ..."],
    "silent": true,
    "reason_skipped": null,
    "window_seconds": 1800,
    "checked_at": "2026-06-11T12:00:00",
    "recommendation": "page_operator"
  },
  "rationale": "Fleet is SILENT on ...",
  "self_metric": { "confidence": 1.0, "decision_path": "silent", "silent": true, "issue_count": 1 }
}
```

`recommendation` ∈ `none` (healthy / dormant) · `page_operator` (silent) · `hold`
(fail-safe).

## Typed ports (the connection standard)

`ports.json` is this organ's **typed wiring manifest** (the Lego stud — see
`CONNECTORS.md` in the orchestrator). `name` is the literal address decide()
reads under `state` / writes under `output`; `type` is a name from the shared
vocabulary `types.json`. Two organ ports connect iff their `type` matches.

- **inputs** — `last_created_at` (`Timestamp`, required), `last_completed_at`
  (`Timestamp`), `now` (`Timestamp`).
- **outputs** — `issues` (`StrList`), `silent` (`Bool`), `reason_skipped`
  (`Str`), `window_seconds` (`Int`), `checked_at` (`Timestamp`),
  `recommendation` (`Str`).

`types.json` is a **vendored** snapshot of the orchestrator vocabulary so
conformance is self-contained (no network in CI). The orchestrator ref was
unreachable at build time, so the foundational scalars first proposed by
`organ-ci-runner-health` (`Bool`/`Int`/`Number`/`Str`/`Timestamp`) are carried
forward unchanged, and this organ **proposes one new type**:

- **`StrList`** — a JSON array of strings (`array<str>`). The vocabulary pins
  structured domain arrays and scalars but no plain list-of-strings stud, which
  is the common shape for an organ emitting a list of human-readable issue /
  reason lines. Precise (not a generic array) so it connects only to other
  string-list ports. **These proposed types must be upstreamed into the
  canonical orchestrator `types.json`.**

`check_ports.py` (run in the conformance Action) asserts: ports.json parses and
is structurally valid; every referenced type exists in the vocabulary; decide()
reads each declared input name under `state`; and decide() writes each declared
output name under `output` on every committed sample.

## Run

```bash
# one sample
ORGAN_INPUT=samples/silent_fleet_page.json python3 organ.py

# port manifest conformance
python3 check_ports.py

# tests
python -m pytest -v
```

Pure: no DB, no network, no clock reads. Deterministic. Stdlib-only.
