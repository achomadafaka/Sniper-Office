# OMO browser workstation

Interruption recovery: `diagnose` classifies authentication, expired-session, rate-limit, CAPTCHA, verification, or clear states. CAPTCHA and identity verification remain human-required; `recover` only performs bounded reload/re-diagnosis for retryable states. Tab purpose, task ID, interruption and retry count persist in host state. Credentials, cookies and page bodies never enter OMO state.

`office-browser-host.service` owns OMO's persistent Chromium profile under
`run/browser/profile`. The seat never receives the profile, cookies, CDP pipe,
or provider credentials. It receives only stable named tab handles through
the host-mediated `seat_tools` browser tool.

## Broker interface

The loopback broker requires the 0600 token in `run/browser/token` and accepts
JSON POST requests with `X-Browser-Token`:

| operation | purpose |
| --- | --- |
| `contexts` | list host-owned context metadata and authentication state |
| `list` | list stable named tab handles and health state |
| `open` | create or reuse a named tab (`tab`, optional `purpose`) |
| `navigate` | navigate an existing tab (`tab`, `url`) |
| `text`, `screenshot`, `dom`, `accessibility`, `links`, `find` | inspect the rendered page; output is bounded and hashed in the host receipt |
| `click`, `type`, `press`, `scroll`, `hover`, `back`, `forward`, `reload`, `evaluate` | operate on an authorized tab |
| `health` | return host, context, and tab health |
| `reconnect` | reattach recorded tabs after browser/process loss |
| `restore` | return durable context and tab state without secrets |
| `diagnose` | classify a rendered interruption and capture a host-side screenshot receipt |
| `recover` | bounded reload/re-diagnosis for retryable interruptions; human challenges are preserved |

`contexts.json` contains only non-secret metadata. `fomo-auth` and `j7-auth`
are separate host-owned profiles, but remain `unconfigured` until their
authorized authenticated browser sessions are provisioned. That state must
not be treated as authenticated availability.

The host applies the configured egress proxy and blocks local/private targets
unless explicitly enabled for tests. Tabs reopen at their last recorded URL;
Chromium retains cookies and history in the host profile, while DOM and scroll
position are not promised across a process restart.

Session 02 owns visual interaction over these handles. Session 03 owns
continuity and handover state. Neither session receives credentials or raw
profile files.
