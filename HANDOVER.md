# Codex handover — OMO browser recovery

Implemented on the current checkout:

- `sniper_office/browser_host.py`: host-side interruption classification from title, URL, visible text and DOM; typed states for authentication, expired session, rate limit, CAPTCHA, verification and clear pages; host-side diagnostic screenshots; durable task IDs and interruption state; bounded `recover` reload/re-diagnosis with human-challenge refusal and retry exhaustion.
- `sniper_office/seat_tools.py`: exposes `diagnose` and `recover` to the OMO investor only; screenshot paths are reduced to basenames before entering OMO context.
- `docs/OMO-BROWSER.md`: broker and limitation notes.
- `tests/test_browser_host.py`: controlled auth/session, CAPTCHA, clear recovery, restart persistence, redaction and human-intervention tests.

Verification: `python3 -m pytest -n 2 tests/test_browser_host.py tests/test_omo_tool_inventory.py tests/test_host_auth.py` — 25 passed. `py_compile` passed.

Provider limits: no arbitrary CAPTCHA bypass, no credential access, no provider exemption assumed. FOMO/J7 remain `host-managed`; `auth_start` and `auth_status` are allowlisted but require provisioned authorized sessions. Live provider authentication, real MFA, provider-approved automation accounts and production browser service behavior were not verified in this sandbox.

The project has `.brain/` and `office-build`; this session was already registered as Codex (`role_already_registered`). No crewlink config exists and none was created. Existing unrelated changes in `sniper_office/services/omo_historical_research.py` and `logs/` were left untouched.
