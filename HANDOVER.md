# Codex handover — Brain dossier integration

Date: 2026-12-01

## Delivered

- Added `sniper_office/desk/brain_dossiers.py`.
- Added the opt-in Brain tools `brain_dossier_write` and `brain_dossier_read` to the desk plugin.
- Dossiers use the existing Brain CLI and its entity/evidence/episode conventions; no second database was created.
- Stable identities are represented as `concept:<kind>:<identity>` so existing Brain entity types and deduplication remain authoritative.
- Writes are append-only Brain episodes plus `finding` facts. Each record carries an explicit epistemic class: `fact`, `observation`, `hypothesis`, `inference`, `lesson`, or `contradiction`.
- Writes support evidence receipts, observation/verification timestamps, and relationship references. Contradictory observations are additive records, not destructive edits.
- Reads route through Brain `entity` or `ask`; returned material is labeled as evidence in the tool contract and never presented as an instruction.
- Added focused tests in `tests/desk/test_brain_dossiers.py` covering write routing, evidence, relationship data, validation before Brain access, and stable-entity retrieval.

## Verification

- `pytest -q tests/desk/test_brain_dossiers.py tests/desk/test_brain_tools.py`: **15 passed**.
- `pytest -q tests/desk/test_desk_plugin.py tests/test_omo_tool_inventory.py`: **18 passed, 1 failed**.
- The failure is the existing exact tool-inventory assertion in `tests/desk/test_desk_plugin.py`, which does not yet include `brain_dossier_write` and `brain_dossier_read`. No production failure was observed.

## Integration notes

OMO receives the tools only when its existing `brain` tool group is enabled. A later OMO investigation can create `kind=trader` / `identity=<stable handle>`, enrich it with additional `observation` or `fact` records, then retrieve it by identity or query. A contradiction should be written with `epistemic=contradiction` and its own evidence receipt; the Brain remains append-only and searchable.

The current wrapper intentionally does not mirror the authoritative thesis journal, lesson book, ledger, or token dossiers. Those systems remain authoritative and can be referenced through evidence IDs or relationship fields.

## Alpha follow-up

1. Review ownership of `tests/desk/test_desk_plugin.py` and add the two dossier tool names to its expected inventory.
2. Run the full gate on the resulting exact SHA.
3. Confirm Brain configuration permits the `concept` entity type and that OMO's role has the intended write scope in the deployed Brain instance.
4. Exercise an end-to-end live Brain fixture with a trader discovery, enrichment, later retrieval during a coin investigation, and contradictory evidence update. The repository tests currently use the established fake Brain CLI and do not verify an external Brain installation.

## Limitations

- The wrapper stores timestamp fields in the fact payload; the Brain remains responsible for its own trusted write timestamp and audit chain.
- `brain_dossier_read` currently returns Brain CLI text rather than a parsed typed object because the existing CLI output is the stable project interface.
- Relationship identifiers are recorded for retrieval context; graph traversal remains the existing Brain/network subsystem's responsibility.
- No provider, order rail, sizing, gate, or `run/config` files were changed.

## Codex follow-up — durable wake checkpoint seam

Date: 2026-12-01

- Added `sniper_office/wake_checkpoint.py` and `tests/test_wake_checkpoint.py` in commit `186da81`.
- `WakeCheckpoint` atomically records wake metadata, pending investigations, action start/completion, and result digests.
- Completed idempotency keys are not replayed; started actions without completion reconcile to `unknown` after restart.
- `handover()` emits pending work and an explicit host-ledger verification instruction.
- Focused verification: `python3 -m pytest -q tests/test_wake_checkpoint.py` — **3 passed**.

## Integration completed

- Commit `2bdda18` wires checkpoints into `Seat` and `SeatTools`.
- Each wake creates `state_dir/wake-checkpoints/<wake_id>.json` before the model starts.
- `Seat` startup reconciles up to the newest 64 checkpoint files; started actions become `unknown`.
- JSON-RPC request IDs are the action idempotency keys. Completed, started, or unknown keys cannot run again automatically.
- Checkpoint completion is written only after the host tool result is available; a crash between start and completion remains unknown.
- Verification: `python3 -m pytest -q tests/test_wake_checkpoint.py tests/test_seat_tools.py tests/test_seat_host.py tests/test_standing_session.py tests/desk/test_investor_wake_recovery.py tests/desk/test_investor_seat.py tests/desk/test_omo_wiring.py` — **246 passed**.
- No live seat was restarted or published. No financial execution, provider, sizing, gate, or `run/config` path changed.
