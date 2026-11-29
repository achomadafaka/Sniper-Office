(() => {
  'use strict';
  // Turns the one read, /api/office/newsroom, into the shape the rooms were written for. What this office does not hold is left out, so the page says unknown.
  const fin = Number.isFinite;
  const known = (raw, name) => raw.sources?.[name]?.state === 'known' ? raw.sources[name].rows : null;
  const symbolOf = order => window.OfficeNames ? window.OfficeNames.text(order.network_id, order.mint, order.ticker) : order.ticker || (order.mint ? order.mint.slice(0, 4) + '…' + order.mint.slice(-4) : 'unknown');
  const getJson = async url => { try { const r = await fetch(url, {cache: 'no-store'}); return r.ok ? await r.json() : null; } catch { return null; } };
  function runtime(data, unit, at = null, maxAge = null) {
    const observed = data?.svc?.as_of;
    const reading = data?.svc?.runtime_units?.[unit];
    const now = Date.now() / 1000;
    if (fin(observed) && now - observed > 45) return {state: 'stale', at: observed};
    if (reading?.state === 'running' && fin(at) && fin(maxAge) && now - at > maxAge) {
      return {state: 'stale', at};
    }
    return reading ?? {state: 'unknown'};
  }
  function seatRuntime(data, row) {
    const unit = 'office-seat@' + row.role;
    const at = row.last_activity_at;
    if (row.status === 'working') return runtime(data, unit, at, 900);
    if (row.status === 'sleeping' && fin(row.sleep_until) && Date.now() / 1000 - row.sleep_until > 90) {
      return runtime(data, unit, fin(at) ? at : row.sleep_until, 90);
    }
    return runtime(data, unit);
  }
  const isVoidedOrder = order => fin(order?.voided_at);
  const netUsd = o => o.state === 'closed' && fin(o.exit_usd) && fin(o.spend_usd) ? o.exit_usd - o.spend_usd - (o.costs_usd ?? 0) : null;
  // a room-level {state:'unknown',reason} inside a known envelope is not room data: keep it out of mk and say why in mkUnknown
  const splitRooms = m => { const mk = {}, mkUnknown = {}; if (m?.state !== 'known') return {mk: null, mkUnknown: null}; for (const [k, v] of Object.entries(m.rooms ?? {})) { if (v?.state === 'unknown') mkUnknown[k] = v.reason ?? 'unknown'; else mk[k] = v; } return {mk, mkUnknown}; };

  async function adapt(raw) {
    const now = Date.now() / 1000;
    const [markets, services, investor] = await Promise.all([getJson('/api/office/markets'), getJson('/api/office/services'),
      raw.seats?.omo_investor ? getJson('/api/office/investor') : null]);
    const {mk, mkUnknown} = splitRooms(markets);
    await window.OfficeNames?.ensure(((raw.sources?.orders?.rows) ?? []).map(o => [o.network_id, o.mint]));
    const seatMap = raw.seats ?? null;
    const roleOf = Object.fromEntries(Object.entries(seatMap ?? {}).map(([role, s]) => [s.actor_id, role]));
    const roleName = actor => roleOf[actor] ?? actor;
    const wakes = (known(raw, 'wakes') ?? []).map(w => ({role: roleName(w.actor_id), at: w.at, started_at: w.started_at, tokens: w.used, model: w.model, outcome: w.outcome, state: w.state}));
    const modelOf = {};
    for (const w of wakes) if (w.model && !modelOf[w.role]) modelOf[w.role] = w.model;
    const failedRun = role => { let n = 0; for (const w of wakes) if (w.role === role) { if (w.outcome === 'ok') break; n++; } return n; };

    const seats = seatMap && Object.fromEntries(Object.entries(seatMap).map(([role, s]) => [role, {
      model: modelOf[role] ?? null, turns: s.wakes_today, errors: failedRun(role), office_status: s.status,
      status: s.status === 'working' ? 'working' : s.status ? 'idle' : null,
      last_action: s.last_action, last_at: s.last_at, age_s: fin(s.last_at) ? Math.max(0, now - s.last_at) : null,
      wakes_today: s.wakes_today, tokens_today: s.tokens_today, unread_mail: s.unread_mail, last_tool: s.last_tool,
      last_thought: s.last_thought, last_thought_at: s.last_thought_at, sleep_until: s.sleep_until, parked_reason: s.parked_reason, actor_id: s.actor_id, requests: s.requests,
    }]));

    // The paper books: one per ledger file.
    const orders = known(raw, 'orders')?.filter(order => order.book_id !== 'omo-1' || order.state === 'closed');
    const capital = known(raw, 'capital') ?? [];
    // The old coin desk paper books (one per ledger file) are retired: their orders stay in the order tables and the close history, with no book section or chart.
    const floor = {book_list: [], mail: raw.mail, requests: raw.requests, tasks: raw.tasks, wakes, orders: orders ?? [], capital,
      outcomes: known(raw, 'outcomes'), paper_requests: known(raw, 'requests'), halts: known(raw, 'halts'),
      reads: known(raw, 'results_reads'), standups: (known(raw, 'standups') ?? []).map(r => ({...r, role: roleName(r.actor_id)})),
      visits: (known(raw, 'visits') ?? []).map(r => ({...r, role: roleName(r.actor_id)})), notebooks: Object.fromEntries((known(raw, 'notebooks') ?? []).map(r => [roleName(r.actor_id), r])),
      tools: (known(raw, 'tool_counts') ?? []).map(r => ({...r, role: roleName(r.actor_id)})), filler: known(raw, 'filler')?.[0] ?? null};
    if (!mk) floor.book_list.push(['stocks', 'Stocks'], ['crypto', 'Perps']);   // without the markets plug-in this office holds no margin books: these two stay, and say unknown

    const activity = [...(raw.activity ?? []).map(e => ({...e, type: e.kind})), ...(window.OfficeLive?.events(mk, now, raw.mail) ?? [])].sort((a, b) => b.at - a.at).slice(0, 120);
    const heartbeat = raw.office?.heartbeat_at;
    const halt = floor.halts?.find(h => h.action) ;
    const idle = seats ? Object.entries(seats) : [];
    const activeSeats = (raw.desk_now?.seats ?? []).map(row => seatRuntime({svc: services}, row));
    const state = activeSeats.some(row => row.state === 'running') ? 'running'
      : activeSeats.length && activeSeats.every(row => row.state === 'stopped') ? 'stopped'
      : activeSeats.some(row => row.state === 'stale') ? 'stale' : null;
    const filler = floor.filler;
    const fillerAt = fin(filler?.last_mark_at) || fin(filler?.last_outcome_at) ? Math.max(filler.last_mark_at ?? 0, filler.last_outcome_at ?? 0) : null;
    const hasOpen = floor.orders.some(order => order.state === 'open' || order.state === 'pending');
    const fillerRuntime = runtime({svc: services}, 'office-paper-filler', hasOpen ? fillerAt : null, 90);
    return {
      ...raw, floor, activity, seats, mk, mkUnknown, investor, ledgerBoundary: markets?.ledger_boundary ?? null, svc: services,
      desk: {state, epoch: raw.office?.epoch, heartbeat_at: heartbeat, halt_reason: halt?.action === 'halt' ? halt.reason : null},
      health: {
        jobs: [{id: 'paper-filler', label: 'Paper filler (marks and outcomes)', runtime: fillerRuntime, last_success_at: fillerAt, last_error: null,
          consecutive_failures: null, schedule_note: 'Writes marks and outcomes for active or pending orders'}],
        seats: Object.fromEntries(idle.map(([role, s]) => [role, {seat: role, state: s.office_status === 'parked' ? 'down' : s.office_status ? 'ok' : null, last_success_at: s.last_at,
          last_error: s.office_status === 'parked' ? {text: 'Parked: ' + (s.parked_reason ?? 'reason unknown'), at: s.last_at} : null, consecutive_failures: s.errors ?? null}])),
      },
      situation: window.OfficeLive ? window.OfficeLive.situation(mk?.situation, new Set(Object.keys(mk?.newsroom?.debates ?? {}))) : null,   // the mapper says unknown on missing data
    };
  }

  window.OfficeAdapter = {adapt, runtime, seatRuntime, isVoidedOrder};
})();
