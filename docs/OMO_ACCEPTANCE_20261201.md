# OMO isolated continuity acceptance

Status: partial, with a provider execution gap and a host-browser gap.

## Verified

- Test actor: `ag_omo_test`; live unit was not restarted.
- Codex binary: `codex-cli 0.172.0`; configured SHA256 `ad83b94c093f0cdd8176a6bc8005a461bdf23a759863e157d40f562b8a9d664d`.
- Native session resumed as `01a2322d-6b84-74c1-92e5-1e21cf129d29`.
- Urgent J7 signal: `acceptance-j7-urgent-001`; original research remained pending and resumed.
- Brain handover episode: `84358c0c-7d15-4ede-9463-4fdbb477dd48`.
- Successor session: `01a23247-8adf-7c32-baa5-097dfdfe1457`; incarnation 2.
- Real compact-route probe originated as the isolated `office` peer and was counted in `/tmp/omo-investor-test/data/quota.db`:
  - route: `/backend-api/codex/responses/compact`
  - outcome: `status_404`
  - provider request ID: `aa36725d-c670-4a36-909b-76337ff288bb`
  - response: `{"detail":"Not Found"}`
  - no retry occurred; the existing HANDOVER/rotation path was used.
- The isolated Codex config now accepts `remote_compaction_v2=true` under `--strict-config`.
- The bounded app-server compact probe produced no compact response or new compact accounting row before timeout.
- Browser continuity has a durable checkpoint in `OMO_CONTINUITY.json` and `HANDOVER.md` with `tab_handle: unavailable`, objective, and reconciliation action.

## Not verified

- Successful v2 provider compaction and same-session continuation: no `compaction_trigger` request or returned thread ID was observed.
- Browser broker tab handle: browser access host was unavailable, so no live handle was fabricated. The unavailable checkpoint is durable.

## Cleanup and live-seat boundary

- Only `office-seat@omo_investor_test.service` is stopped after this record.
- `office-seat@omo_investor.service` is checked separately and is not restarted, stopped, or guard-cleared.
- No cookies or credentials were copied into the test workspace or handover.
