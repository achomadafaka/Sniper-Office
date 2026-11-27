(() => {
  'use strict';
  // What this office's store holds, added to each room as tabs inside.
  const {table, section, block, line, time, text} = window.OfficeDetail;
  const finite = Number.isFinite;
  const short = (value, n = 70) => {
    const clean = String(value ?? '').replace(/\s+/g, ' ').trim();
    return clean.length > n ? clean.slice(0, n - 1).trimEnd() + '…' : clean;
  };
  const age = at => {
    if (!finite(at)) return null;
    const s = Math.max(0, (Date.now() / 1000 - at) | 0);
    return s < 60 ? s + 's ago' : s < 3600 ? (s / 60 | 0) + 'm ago' : s < 86400 ? (s / 3600 | 0) + 'h ago' : (s / 86400 | 0) + 'd ago';
  };
  const name = seat => window.OfficeFloor.seatName(seat);
  const coin = (chain, mint, ticker) => window.OfficeNames.node(chain, mint, ticker);       // Name ($SYMBOL), the address small and secondary
  const usd = n => finite(n) ? (n < 0 ? '-$' : '+$') + Math.abs(n).toFixed(2) : null;
  const dollars = n => finite(n) ? '$' + n.toFixed(2) : null;
  const stamp = at => finite(at) ? time(at) : text('span', 'unknown');
  const human = v => String(v ?? 'unknown').replaceAll('_', ' ');
  const floorOf = d => d.floor ?? {};
  // Paused seats (the Control room's list) drop out of the working tables. An order's id is its request's id; an order with no request in view is kept.
  const paused = d => new Set(d.rooms?.control ?? []);
  const roleOfActor = (d, actor) => d.seats ? Object.keys(d.seats).find(k => d.seats[k].actor_id === actor) ?? actor : actor;
  const requester = d => Object.fromEntries((floorOf(d).paper_requests ?? []).map(r => [r.request_id, roleOfActor(d, r.actor_id)]));
  const orderRows = d => { const off = paused(d), who = requester(d); return (floorOf(d).orders ?? []).filter(o => !off.has(who[o.order_id])); };

  // ---- inside
  const seatTable = (d, roles) => table('Seats', ['Seat', 'State', 'Doing', 'Model', 'Last event', 'Wakes today', 'Tokens today', 'Unread mail', 'Last tool'],
    roles.filter(r => d.seats?.[r]), r => { const s = d.seats[r]; return [name(r), s.office_status, s.last_action, s.model, stamp(s.last_at), s.wakes_today, s.tokens_today, s.unread_mail, s.last_tool]; });
  const mailParts = (value, n = 200) => { const clean = String(value ?? '').replace(/\s+/g, ' ').trim(), cut = clean.search(/[.!?](\s|$)/), first = cut < 0 ? clean : clean.slice(0, cut + 1), rest = clean.slice(first.length).trim(); return {first, rest, preview: rest.length > n ? rest.slice(0, n - 1).trimEnd() + '…' : rest}; };
  const who = role => role === 'operator' ? 'operator' : name(role);
  const mailBody = value => {          // first sentence bold, the rest cut to ~200 chars; click opens the whole text. text() keeps the address Copy buttons.
    const {first, rest, preview} = mailParts(value);
    const lead = text('b', first);
    if (rest === preview) return block(lead, rest ? text('span', ' ' + rest) : null);
    const box = text('details'), summary = text('summary'), more = text('span', ' ' + preview);
    summary.append(lead, more);
    box.append(summary, text('p', rest));
    box.addEventListener('toggle', () => { more.hidden = box.open; });
    return box;
  };
  const mailTable = (d, roles) => {
    const set = new Set(roles);
    return table('Mail', ['When', 'From', 'To', 'Text'], (d.floor?.mail ?? []).filter(m => !roles || set.has(m.from) || (m.to_all ?? [m.to]).some(t => set.has(t))),
      m => [stamp(m.at), who(m.from), (m.to_all ?? [m.to]).map(who).join(', '), mailBody(m.text)]);
  };
  const requestTable = (d, roles) => {
    const set = new Set(roles);
    return table('Requests', ['When', 'Seat', 'Request'], (d.floor?.requests ?? []).filter(r => !roles || set.has(r.seat)), r => [stamp(r.at), r.seat, short(r.text, 600)]);
  };
  const activityTable = (d, roles) => {
    const set = new Set(roles);
    return table('Activity', ['When', 'Seat', 'Kind', 'What'], (d.activity ?? []).filter(e => e.kind !== 'mail' && (!roles || set.has(e.seat))), e => [stamp(e.at), e.seat, e.kind, e.title]);
  };
  const toolTable = (d, roles) => {
    const set = new Set(roles);
    return table('Tools used', ['Seat', 'Tool', 'Calls', 'Last call'], (d.floor?.tools ?? []).filter(t => !roles || set.has(t.role)), t => [name(t.role), t.tool, t.n, stamp(t.at)]);
  };
  const notebookSection = (d, roles) => {
    const items = roles.map(r => [r, d.floor?.notebooks?.[r]]).filter(([, n]) => n?.text);
    if (!items.length) return text('div');
    return section('Notebooks', ...items.map(([role, n]) => {
      const box = text('div'), body = text('p', n.text.slice(0, 6000));
      body.className = 'od-notebook';
      box.append(text('h4', name(role)), line('Saved', age(n.at)), body);
      return box;
    }));
  };
  const taskTable = (d, roles) => {
    const set = new Set(roles);
    return table('Tasks', ['Seat', 'Task', 'Status', 'Note'], (d.floor?.tasks ?? []).filter(t => !roles || set.has(t.seat)), t => [name(t.seat), t.title, t.status, t.note]);
  };
  const standupTable = (d, roles) => {
    const set = new Set(roles);
    return table('Standups', ['When', 'Seat', 'Said'], (d.floor?.standups ?? []).filter(s => !roles || set.has(s.role)), s => [stamp(s.at), name(s.role), short(s.text, 700)]);
  };
  const visitTable = (d, roles) => {
    const set = new Set(roles);
    return table('Pages read', ['When', 'Seat', 'Site', 'Path'], (d.floor?.visits ?? []).filter(v => !roles || set.has(v.role)), v => [stamp(v.at), name(v.role), v.host, v.path]);
  };
  const orderTable = (title, d, wanted) => table(title, ['Ledger', 'Coin', 'Chain', 'Requested', 'Filled', 'Closed', 'Spent', 'Exit value', 'Costs', 'Net', 'Why it ended'],
    orderRows(d).filter(o => wanted.includes(o.state)).sort((a, b) => b.requested_at - a.requested_at),
    o => [o._source, coin(o.network_id, o.mint, o.ticker), o.network_id, stamp(o.requested_at), stamp(o.filled_at), stamp(o.closed_at), dollars(o.spend_usd), dollars(o.exit_usd), dollars(o.costs_usd),
      usd(o.state === 'closed' && finite(o.exit_usd) && finite(o.spend_usd) ? o.exit_usd - o.spend_usd - (o.costs_usd ?? 0) : null),
      finite(o.voided_at) ? ['Voided', o.void_reason].filter(Boolean).join(' · ') : human(o.exit_reason ?? o.reason)], o => o.order_id);
  const filler = d => {
    const f = d.floor?.filler;
    return section('Paper filler', f && (finite(f.last_mark_at) || finite(f.last_outcome_at)) ? block(line('Last mark', finite(f.last_mark_at) ? age(f.last_mark_at) : null), line('Last request outcome', finite(f.last_outcome_at) ? age(f.last_outcome_at) : null), line('Last fill attempt', finite(f.last_attempt_at) ? age(f.last_attempt_at) : null)) : line('The filler has recorded no mark or outcome in this ledger.'));
  };
  const paperRequests = d => table('Requests to the filler', ['When', 'Kind', 'Seat', 'Coin', 'Chain', 'Reason'], (d.floor?.paper_requests ?? []).filter(r => !paused(d).has(roleOfActor(d, r.actor_id))), r => [stamp(r.at), r.kind, roleOfActor(d, r.actor_id), coin(r.network_id, r.mint), r.network_id, r.reason], r => r.request_id);
  const outcomes = d => table('Request outcomes', ['When', 'Kind', 'Outcome', 'Reason'], d.floor?.outcomes, r => [stamp(r.at), r.kind, r.outcome, r.reason], r => r.request_id);
  const capital = d => table('Capital', ['Ledger', 'Book', 'When', 'Kind', 'Amount', 'Note'], d.floor?.capital, c => [c._source, c.book_id, stamp(c.at), c.kind, dollars(c.usd), c.note]);
  const halts = d => table('Halts', ['When', 'Action', 'By', 'Reason'], d.floor?.halts, h => [stamp(h.at), h.action, h.actor_id, h.reason], h => 'halt-' + h.seq);
  const reads = d => table('Results reads', ['Seat', 'First read', 'Last read', 'Items', 'Reads'], d.floor?.reads, r => [r.actor_id, stamp(r.first_at), stamp(r.last_at), r.items_n, r.reads]);
  const wakeTable = (d, roles) => {
    const set = roles && new Set(roles);
    return table('Wakes', ['Ended', 'Seat', 'Model', 'Outcome', 'Tokens', 'Seconds'], (d.floor?.wakes ?? []).filter(w => !set || set.has(w.role)),
      w => [stamp(w.at), name(w.role), w.model, w.outcome, w.tokens, finite(w.started_at) && finite(w.at) ? Math.round(w.at - w.started_at) : null]);
  };

  const extras = {
    research: (d, r) => [seatTable(d, r), requestTable(d, r), visitTable(d, r), mailTable(d, r), toolTable(d, r), notebookSection(d, r), activityTable(d, r)],
    explorer: (d, r) => [seatTable(d, r), notebookSection(d, r), requestTable(d, r), visitTable(d, r), toolTable(d, r), activityTable(d, r)],
    decision: (d, r) => [seatTable(d, r), orderTable('Open orders', d, ['open', 'pending']), orderTable('Closed orders', d, ['closed', 'censored']), requestTable(d, r), mailTable(d, r), taskTable(d, r), halts(d), activityTable(d, r)],
    trading: d => [d.mk ? null : section('Perps and stocks', line('This office holds no margin books, so perps and stock margin returns, tickets and queued entries are unknown.')), orderTable('Orders, every ledger', d, ['open', 'pending', 'closed', 'censored']), paperRequests(d), outcomes(d), capital(d), filler(d), reads(d)],
    control: d => [seatTable(d, Object.keys(d.seats ?? {})), wakeTable(d), toolTable(d), taskTable(d), halts(d), standupTable(d), mailTable(d), requestTable(d)],
  };
  for (const [id, build] of Object.entries(extras)) {
    const base = window.OfficeRooms.get(id);
    if (!base) continue;
    window.OfficeRooms.register({...base, detail(d) {
      const box = block();
      const original = base.detail(d);
      const added = build(d, d.rooms?.[id] ?? []).filter(node => node?.textContent.trim());
      const first = original?.tagName === 'DIV' ? [...original.children] : [];
      box.append(...(id === 'trading' ? [...first, ...added] : [...added, ...first]));
      return box.children.length || !original ? box : original;   // a base detail may return null (nothing to show); the desk needs a node
    }});
  }
})();
