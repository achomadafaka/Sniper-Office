# OMO temporary research instances

`sniper_office.services.omo_subagents` is the durable orchestration ledger for
temporary OMO research instances. It is separate from the Office roster and
from the coin-review queue.

The primary OMO can use `omo_subagent_spawn`, `omo_subagent_status`, and
`omo_subagent_stop` when the investor plugin is loaded. Spawned records carry a
bounded context manifest and research-only permissions. Orders, signing,
credentials, policy/configuration, and administration are rejected before a
record is created.

The host-side runner claims queued records with a lease, reports a structured
finding, and may reclaim an expired lease. A stale worker cannot complete a
child after ownership is lost. `unknown` remains available for a future crash
reconciliation path; no completed result is inferred from process activity.

This slice does not itself launch a model process, allocate browser tabs, or
write Brain facts. Those integrations must pass through the existing host
launcher, browser broker, and Brain evidence APIs. Until that runner is wired,
the acceptance demonstration is limited to durable lifecycle, permission
fencing, restart/reclaim semantics, and tool visibility.
