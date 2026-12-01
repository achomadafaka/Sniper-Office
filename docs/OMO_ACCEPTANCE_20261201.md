# OMO isolated continuity acceptance

Status: partial, with typed provider and host-browser gaps.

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

## Not verified

- Successful provider compaction and same-session continuation: the provider rejected the legacy endpoint with 404.
- Browser broker tab handle: browser access host was unavailable, so no tab was fabricated or persisted.

## Cleanup and live-seat boundary

- Only `office-seat@omo_investor_test.service` is stopped after this record.
- `office-seat@omo_investor.service` is checked separately and is not restarted, stopped, or guard-cleared.
- No cookies or credentials were copied into the test workspace or handover.
