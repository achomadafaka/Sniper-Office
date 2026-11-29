(() => {
  'use strict';
  // The newer rooms of the floor: the markets plug-in (newsroom, situation, strategy lab, explorer, video lab, control), the J7 listener and tick recorder status,
  // the books with PnL, and the animations (routed-story cards and mail between desks). Every value comes from the host's read-only routes; nothing is invented, and
  // whatever a source does not hold is said to be unknown. All text from feeds and seats goes in with textContent (the helpers below), never as markup.
  const D = window.OfficeDetail, {table, section, block, line, time, text, marketPrice, marketPriceNode, marketPriceTitle} = D;
  const N = window.OfficeNames;
  const fin = Number.isFinite;
  const el = (tag, content, cls) => { const n = document.createElement(tag); if (content != null) n.textContent = content; if (cls) n.className = cls; return n; };
  const short = (value, n = 80) => { const c = N.scrub(String(value ?? '')).replace(/\s+/g, ' ').trim(); return c.length > n ? c.slice(0, n - 1).trimEnd() + '…' : c; };
  const usd = (n, d = 2) => fin(n) ? (n < 0 ? '-$' : '+$') + Math.abs(n).toFixed(d) : null;
  const money = (n, d = 2) => fin(n) ? '$' + n.toFixed(d) : null;
  const pct = (n, d = 1) => fin(n) ? (n > 0 ? '+' : '') + n.toFixed(d) + '%' : null;
  const cents = n => marketPriceNode(n, '¢');
  const quantity = n => !fin(n) ? null : n >= 1000 ? n.toFixed(1) : n >= 1 ? n.toFixed(3) : n.toPrecision(4);
  const positionPrice = (row, n) => marketPriceNode(n, row.lane === 'polymarket' ? '¢' : 'USD');
  const tone = n => !fin(n) || n === 0 ? '' : n > 0 ? 'ol-pos' : 'ol-neg';
  const human = v => String(v ?? '').replaceAll('_', ' ');
  const ageText = at => {
    if (!fin(at)) return null;
    const s = Math.max(0, Date.now() / 1000 - at);
    return s < 60 ? Math.floor(s) + ' s ago' : s < 3600 ? Math.floor(s / 60) + ' min ago' : s < 86400 ? Math.floor(s / 3600) + ' h ago' : Math.floor(s / 86400) + ' d ago';
  };
  const nameOf = seat => window.OfficeFloor.seatName(seat);
  const colored = (value, n) => { const s = el('span', value ?? 'unknown'); if (tone(n)) s.className = tone(n); return s; };
  const getJson = async url => { try { const r = await fetch(url, {cache: 'no-store'}); return r.ok ? await r.json() : null; } catch { return null; } };
  const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const runtime = (data, unit, at, maxAge) => window.OfficeAdapter.runtime(data, unit, at, maxAge);
  function unitLabel(reading) {
    if (reading.state === 'stopped') return 'Stopped' + (fin(reading.since) ? ' ' + ageText(reading.since) : '');
    if (reading.state === 'stale') return 'Stale' + (fin(reading.at) ? ' · last reading ' + ageText(reading.at) : '');
    return reading.state === 'running' ? 'Running' : 'Status unknown';
  }

  // ---- live state: the tick recorder's resolution for the Control room's Pipeline state, polled with the 15 s read
  const S = {resolution: null};
  async function poll() {
    if (document.hidden) return;
    const doc = await getJson('/api/office/live?since=' + Math.floor(Date.now() / 1000 - 5));      // the route returns only the newest ticks
    if (doc?.resolution) S.resolution = doc.resolution;
  }

  const hasSeat = (d, role) => Array.isArray(d.desk_now?.seats)
    ? d.desk_now.seats.some(seat => seat.role === role) : Boolean(d.seats?.[role]);
  const traderRole = {perps: 'perps_trader', stocks: 'perps_trader'};
  const staffedLane = (d, lane) => hasSeat(d, traderRole[lane]);
  const staffedBooks = d => (d.mk?.paper_labs?.books ?? []).filter(book => staffedLane(d, book.lane));

  // ---- totals across the books (the Books table)
  function bookRows(d) {
    const rows = [];
    for (const b of staffedBooks(d)) rows.push({key: 'mk:' + b.book_id, book: b.book_id, lane: b.lane, equity: b.equity, cash: b.cash, realized: b.realized_total, unrealized: b.unrealized_total, open: (b.open ?? []).length, closed: b.closed_n, wins: b.wins, halted: b.halted, start: b.start_cash});
    if (hasSeat(d, 'omo_investor')) {
      const b = d.investor?.book;
      rows.push({key: 'paper:omo-invest', book: 'omo-invest', lane: 'investor', equity: b?.equity_usd,
        realized: b?.realized_usd, unrealized: b?.unrealized_usd, open: b?.open_n, closed: b?.closed_n,
        wins: b?.wins, unpriced: b?.unpriced_n, start: b?.initial_usd});
    }
    return rows;
  }
  function totals(d) {
    const rows = bookRows(d);
    const known = rows.filter(r => fin(r.realized) || fin(r.unrealized));
    // a book with open positions it could not price has no unrealized figure: the total says so rather than counting it as zero
    const unpriced = rows.filter(r => (r.open > 0 && !fin(r.unrealized)) || r.unpriced > 0).length;
    const total = known.reduce((n, r) => n + (r.realized ?? 0) + (r.unrealized ?? 0), 0);
    return {rows, total: known.length ? total : null, unpriced, n: known.length};
  }
  const pnlText = d => { const t = totals(d); return t.total == null ? 'unknown' : usd(t.total) + (t.unpriced ? ' (' + t.unpriced + ' book' + (t.unpriced > 1 ? 's' : '') + ' unpriced)' : ''); };
  const ROOM_OF = {stocks: 'trading', perps: 'trading'};
  const roomLabel = {trading: 'Trading'};
  const headlineTags = row => [...new Set(row.routes.map(route => ({perps: 'Perps', stocks: 'Stocks'})[route.room]))];
  const liveHeadlines = wire => Array.isArray(wire) ? wire.map(row => ({
    ...row, routes: Array.isArray(row.routes) ? row.routes.filter(route => Object.hasOwn(ROOM_OF, route?.room)) : [],
  })).filter(row => row.routes.length) : null;
  // ---- table helpers: unknown vs. empty is always said
  // a feed that fails with a network error on a host that cannot reach it is a known external block, not a fault of ours
  const EXTERNAL = {polymarket: 'Polymarket unreachable from this host (external block)'};
  const MARKET_FEEDS = {
    polymarket: 'polymarket', polymarket_tags: 'polymarket', polymarket_held: 'polymarket', polymarket_trackers: 'polymarket',
    perps: 'perps', stocks: 'stocks', news: 'news', book_engine: 'books',
  };
  const RETIRED_FEEDS = new Set(['sports', 'gemini_sports', 'rules']);    // disabled units: no row in the feed or job lists
  const FEED_CADENCE = {perps: 30, stocks: 60, news: 30, books: 15, intel_hl: 15, polymarket: 60};
  const feedAt = (row, asOf) => fin(row?.at) ? row.at : fin(row?.age_s) && fin(asOf) ? asOf - row.age_s : null;
  function feedRuntime(d, name, row, asOf) {
    if (!row) {
      const page = d.mk?.control ?? d.mk?.newsroom;
      row = page?.feeds?.find(feed => feed.feed === name);
      asOf = page?.as_of;
    }
    const job = MARKET_FEEDS[name] ?? name;
    const unit = name === 'intel_hl' ? 'office-markets-intel-hl'
      : Object.hasOwn(MARKET_FEEDS, name) ? 'office-markets-feed@' + job : null;
    const interval = d.mk?.control?.jobs?.find(item => item.name === job)?.every_s ?? FEED_CADENCE[job];
    return runtime(d, unit, feedAt(row, asOf), fin(interval) ? Math.max(60, interval * 3) : null);
  }
  function feedTable(title, d, source, empty) {
    return T(title, source.feeds?.filter(row => !RETIRED_FEEDS.has(row.feed)), [
      ['Feed', row => row.feed],
      ['Last poll', row => ageText(feedAt(row, source.as_of))],
      ['Status', row => {
        const state = feedRuntime(d, row.feed, row, source.as_of);
        if (state.state !== 'running') return colored(unitLabel(state), state.state === 'stopped' ? -1 : 0);
        if (!fin(feedAt(row, source.as_of))) return 'Poll status unknown';
        if (!row.ok && EXTERNAL[row.feed] && /timed out|URLError|unreachable|refused/i.test(row.detail ?? '')) return 'External block';
        return colored(row.ok ? 'OK' : 'Failed', row.ok ? 1 : -1);
      }],
      ['Detail', row => short(row.detail, 120)],
    ], empty);
  }
  function T(title, rows, cols, empty, id, why) {
    if (rows == null) return section(title, el('p', 'Unknown: ' + (why ?? 'this source could not be read.')));
    if (!rows.length) return section(title, el('p', empty ?? 'Nothing recorded yet.'));
    return table(title, cols.map(c => c[0]), rows, r => cols.map(c => c[1](r)), id ?? undefined);
  }
  const when = at => fin(at) ? time(at) : null;
  const json = v => { try { return typeof v === 'string' ? JSON.parse(v) : v; } catch { return null; } };
  const flat = v => Array.isArray(v) ? v.filter(item => typeof item === 'string').join(', ')
    : typeof v === 'number' || typeof v === 'string' ? v : null;
  function eventDetail(row) {
    const detail = json(row.detail_json);
    if (typeof detail?.reason === 'string') return short(human(detail.reason), 140);
    if (row.kind === 'strategy_retired') return 'Automatic retirement after ' + (detail?.n ?? 'an unknown number of') + ' closes';
    return typeof detail?.instrument === 'string' ? detail.instrument : null;
  }

  // ---- rooms
  const noMarkets = (d, key) => section('Markets', el('p', 'Unknown: ' + (d.mkUnknown?.[key] ?? d.mk?.[key]?.reason
    ?? (d.mk ? 'this room source could not be read.' : 'the markets database is not readable.'))));
  function newsroom(d) {
    const n = d.mk?.newsroom;
    if (n?.state === 'unknown' || !Array.isArray(n?.wire)) return [noMarkets(d, 'newsroom')];
    return [T('Stories', liveHeadlines(n.wire), [['When', r => when(r.fetched_at)], ['Source', r => r.source],
      ['Story', r => r.title], ['Room', r => headlineTags(r).join(' · ')]],
      'No headlines routed to live rooms.', r => r.news_id)];
  }
  function backtestCurve(row) {
    const equity = (row.equity_curve ?? []).map(point => point.equity).filter(Number.isFinite);
    if (equity.length < 2) return 'Too few equity marks';
    const low = Math.min(...equity), range = Math.max(...equity) - low;
    if (range === 0) return 'Equity unchanged';
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 120 32');
    svg.setAttribute('width', '120');
    svg.setAttribute('height', '32');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', 'Out-of-sample equity curve');
    const line = document.createElementNS(ns, 'polyline');
    line.setAttribute('points', equity.map((v, i) => (2 + 116 * i / (equity.length - 1)) + ',' + (30 - 28 * (v - low) / range)).join(' '));
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke', 'currentColor');
    svg.append(line);
    return svg;
  }
  window.OfficeBacktestCurve = backtestCurve;

  const strategyKey = r => r.book + ':' + r.strategy_id;
  function strategies(d) {
    const s = d.mk?.strategies;
    if (s?.state === 'unknown' || !Array.isArray(s?.strategies)) return [noMarkets(d, 'strategies')];
    const lanes = s.totals_by_lane ? Object.entries(s.totals_by_lane) : null;
    return [
      T('Strategies', s.strategies.filter(r => r.owner !== 'rules'), [['Name', r => r.name ?? r.strategy_id], ['Lane', r => r.book],
        ['Owner', r => r.owner ? nameOf(r.owner) : null],
        ['Status', r => r.status === 'testing' && r.settled_n === 0 && r.open_n === 0 ? 'Registered, no entries' : r.status ?? (r.name ? 'Catalog' : null)],
        ['Backtest', r => r.backtest_status], ['Settled', r => r.settled_n], ['Wins', r => r.wins], ['Mean net return (% of margin)', r => pct(r.settled_mean_pct, 2)],
        ['Open', r => r.open_n], ['Verdict', r => r.verdict], ['Thesis', r => r.thesis], ['Entry rule', r => r.entry],
        ['Exit rule', r => r.exit], ['Fails when', r => r.fails_when], ['Automatic retirement', r => {
          const conditions = [];
          if (fin(r.kill_mean_lt)) conditions.push('mean realized USD/trade < ' + r.kill_mean_lt);
          if (fin(r.kill_winrate_lt)) conditions.push('win rate < ' + pct(100 * r.kill_winrate_lt));
          return conditions.length ? 'After ' + r.min_n + ' closes: ' + conditions.join(' or ') : 'None configured';
        }]], 'No strategies in this ledger.', strategyKey),
      T('Backtests', s.backtests?.state === 'known' ? s.backtests.rows : null,
        [['Symbols', r => r.symbols.join(', ')], ['Owner', r => nameOf(r.role)],
          ['Holdout trades', r => r.stats.n], ['Verdict', r => r.verdict], ['Equity', backtestCurve]],
        'No backtests in this epoch.', r => r.id, s.backtests?.reason),
      T('By lane', lanes, [['Lane', ([k]) => k], ['Settled', ([, v]) => v.settled_n], ['Wins', ([, v]) => v.wins],
        ['Open', ([, v]) => v.open_n], ['Sum of net returns (% of margin)', ([, v]) => v.settled_n ? pct(v.settled_sum_pct, 2) : '—']], 'No lane totals yet.'),
    ];
  }
  const walletRows = d => d.sources?.wallet_findings?.state === 'known' ? d.sources.wallet_findings.rows : null;
  function explorer(d) {
    const e = d.mk?.explorer, c = d.svc?.creator;
    const launches = c?.state === 'known' ? c.launches : null;
    return [
      e ? T('Briefs', e.notes, [['When', r => when(r.at)], ['Seat', r => nameOf(r.role)], ['Topic', r => r.topic], ['Why this', r => short(r.why_this, 160)], ['Notebook', r => short(r.notebook, 400)]], 'No explorer brief yet.', r => 'note-' + r.id) : noMarkets(d, 'explorer'),
      e ? T('Leads (scored at resolution)', e.leads, [['Question', r => short(r.question, 120)], ['Side', r => r.side], ['Price at note', r => cents(r.price_at)], ['Bid now', r => cents(r.bid_now)], ['Resolved', r => fin(r.resolved_pp) ? r.resolved_pp.toFixed(1) + ' pp' : null]], 'No lead recorded yet.') : null,
      T('Wallet findings', walletRows(d), [['When', r => when(r.created_at)], ['Wallet', r => r.wallet], ['Finding', r => human(r.finding_type)], ['Severity', r => r.severity], ['Message', r => short(r.message, 240)]], 'No wallet finding recorded.', null, 'no wallet analyzer database (start office-ui with --wallet-db).'),
      T('Creator launches (BSC collector)', launches, [['Token', r => N.node('bsc', r.token)], ['Transaction', r => short(r.tx_hash, 20)]], c?.status ? 'The collector has seen no launch yet (' + c.status + ').' : 'No launch seen.', null, c?.reason ?? 'no creator checkpoint'),
    ].filter(Boolean);
  }
  function lab(d) {
    const l = d.mk?.lab;
    if (!l) return [noMarkets(d, 'lab')];
    return [T('Video Lab rules', l.rules, [
      ['Added', r => when(r.at)], ['Video', r => short(r.title, 80)],
      ['Rule', r => short(r.rule_text, 300)], ['Instrument', r => r.instrument],
      ['Status', r => r.status === 'testing' ? 'Awaiting replay' : r.status],
      ['Replay', r => r.replay?.reason ?? (r.backtest_json ? flat(json(r.backtest_json)) : 'Awaiting replay')],
    ], 'No video rule recorded yet.', r => r.rule_id)];
  }

  // ---- Control: services, health, halts (token gated), operator notes
  let token = '', writable = null;
  getJson('/api/overview').then(o => { writable = o?.writable ?? null; });
  async function post(path, body) {
    try {
      const r = await fetch(path, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-Office-Token': token}, body: JSON.stringify(body)});
      const out = await r.json();
      const label = r.ok ? 'done: ' + (out.state ?? 'ok') : 'refused (' + r.status + '): ' + (out.error ?? out.reason ?? 'unknown');
      return {ok: r.ok, label, out};
    } catch { return {ok: false, label: 'Request status unknown'}; }
  }
  function haltPanel(d) {
    const books = d.mk?.control?.books?.filter(b => hasSeat(d, b.role));      // retired books are not halted from here
    if (!books) return section('Halt a book', el('p', 'Unknown: ' + (d.mkUnknown?.control ?? d.mk?.control?.reason
      ?? (d.mk ? 'no control data.' : 'the markets database is not readable.'))));
    const box = block();
    const status = el('p', writable === false ? 'Actions are off: start office-ui with --token-file to enable halting.' : 'Halting stops new entries in one book; exits and rails keep running. Needs the operator token.', 'ol-status');
    status.setAttribute('role', 'status');
    const input = el('input');
    input.type = 'password'; input.autocomplete = 'off'; input.placeholder = 'operator token'; input.setAttribute('aria-label', 'operator token'); input.value = token;
    input.addEventListener('input', () => { token = input.value; });
    box.append(input);
    if (!books.length) box.append(el('p', 'No markets paper books in this ledger.'));
    for (const b of books) {
      const row = el('div', null, 'ol-halt');
      const state = el('span', (b.halted ? 'HALTED' : 'running') + ' · cash ' + (money(b.cash) ?? 'unknown'), b.halted ? 'ol-neg' : '');
      const go = el('button', b.halted ? 'Resume' : 'Halt');
      go.type = 'button';
      go.disabled = writable === false;
      go.addEventListener('click', async () => { status.textContent = 'sending…'; status.textContent = (await post('/api/markets/halt', {book_id: b.book_id, halted: !b.halted, reason: 'operator from the floor'})).label; });
      row.append(el('strong', b.book_id), ' ', state, ' ', go);
      box.append(row);
    }
    const say = el('form', null, 'ol-say');
    const to = el('input'); to.placeholder = 'seat role or all'; to.setAttribute('aria-label', 'recipient role or all seats'); to.maxLength = 40; to.required = true;
    const msg = el('input'); msg.placeholder = 'operator note'; msg.setAttribute('aria-label', 'message'); msg.maxLength = 500;
    const send = el('button', 'Queue note'); send.type = 'submit'; send.disabled = writable === false;
    say.append(to, msg, send);
    say.addEventListener('submit', async e => {
      e.preventDefault();
      const role = to.value.trim(), text = msg.value;
      if (!role || !text.trim() || send.disabled) return;
      send.disabled = true;
      status.textContent = 'Queueing note…';
      const result = await post('/api/markets/say', {to_role: role, text});
      send.disabled = writable === false;
      if (result.ok && result.out.state === 'recorded') {
        const count = result.out.recipient_n;
        status.textContent = 'Queued for ' + count + (count === 1 ? ' seat' : ' seats');
        if (msg.value === text) msg.value = '';
      } else status.textContent = result.label;
    });
    box.append(say, status);
    return section('Halt a book, operator note', box);
  }
  function unitTable(d) {
    const svc = d.svc;
    if (!svc) return section('Services', el('p', 'Unknown: the services read failed.'));
    const units = svc.runtime_units && svc.units !== null ? Object.keys(svc.runtime_units)
      .filter(name => svc.runtime_units[name].state !== 'unknown' || svc.units?.[name]).sort() : null;
    return T('Services', units, [['Unit', name => name], ['Status', name => {
      const reading = runtime(d, name);
      const timed = svc.units?.[name];
      if (timed?.active?.startsWith('timer ') && reading.state !== 'stale') {
        return colored(timed.active + (timed.note ? ' · ' + timed.note : ''), timed.ok ? 1 : -1);
      }
      return colored(unitLabel(reading), reading.state === 'running' ? 1 : reading.state === 'stopped' ? -1 : 0);
    }]], 'No unit state recorded.', null, 'systemctl could not be read.');
  }
  function serviceFacts(d) {
    const s = d.svc;
    if (!s) return section('Pipeline', el('p', 'Unknown: the services read failed.'));
    const g = s.guard, r = S.resolution, crew = s.crew;
    const fact = (label, value) => value == null || value === '' ? null : line(label, value);
    const state = (unit, detail, at, maxAge) => [unitLabel(runtime(d, unit, at, maxAge)), detail].filter(Boolean).join(' · ');
    return section('Pipeline state', block(
      fact('Host watchdog guard', state('office-host-watchdog', g ? 'Last guard reading ' + [g.state, g.reason, g.latched ? 'latched' : null, ageText(g.at)].filter(Boolean).join(' · ') : 'Guard reading unknown', g?.at, 30)),
      fact('J7 listener', state('office-j7-listener', s.j7?.state === 'known' ? s.j7.signals_total + ' signals stored, ' + s.j7.signals_1h + ' in the last hour, newest ' + (ageText(s.j7.last_recv_at) ?? 'never') : 'J7 history unknown')),
      fact('Tick recorder', state('office-j7-ticks', s.ticks?.state === 'known' ? 'newest tick ' + (ageText(s.ticks.last_at) ?? 'never') + ', ' + s.ticks.coins_60s + ' coins in the last minute' : 'Tick history unknown', s.ticks?.last_at, 120)),
      fact('Ticks resolution', r ? 'poll gap median ' + (fin(r.poll_gap_median_s) ? r.poll_gap_median_s.toFixed(2) : 'unknown') + ' s; price change gap median ' + (fin(r.price_gap_median_s) ? r.price_gap_median_s.toFixed(1) : 'unknown') + ' s (last ' + r.window_s + ' s, ' + r.coins + ' coins)' : 'unknown until ticks arrive'),
      fact('Crew bridge', state('office-crew-host', crew?.state === 'known' ? Object.entries(crew.cursors).map(([k, v]) => k + ' ' + v).join(' · ') || 'Cursor table empty' : 'Crew cursor unknown')),
      fact('Creator collector', state('office-creator-collect', s.creator?.state === 'known' ? [s.creator.status ? 'Last checkpoint ' + s.creator.status : null, s.creator.calls != null ? s.creator.calls + ' calls' : null, s.creator.launches.length + ' launches', s.creator.venue_discoveries != null ? s.creator.venue_discoveries + ' venue discovery files' : null, s.creator.last_error].filter(Boolean).join(' · ') : 'Checkpoint unknown'))));
  }
  function control(d) {
    const c = d.mk?.control;
    return [
      serviceFacts(d), unitTable(d),
      c ? feedTable('Markets feeds health', d, c, 'No feed has reported.') : noMarkets(d, 'control'),
      c ? T('Timed jobs (markets)', c.jobs?.filter(job => !RETIRED_FEEDS.has(job.name)), [['Job', r => r.name], ['Every', r => r.every_s + ' s']], 'No jobs.') : null,
      c ? section('Universe', line(Object.entries(c.universe ?? {}).map(([k, v]) => human(k) + ' ' + v).join(' · '))) : null,
      haltPanel(d),
      c ? T('Book events', c.events, [['When', r => when(r.at)], ['Book', r => r.book_id], ['Kind', r => r.kind], ['Detail', eventDetail]], 'No event yet.') : null,
      c ? T('Operator notes', c.operator_chat, [['When', r => when(r.at)], ['From', r => r.sender],
        ['To', r => r.to_role ?? 'All seats'], ['Text', r => short(r.text, 300)],
        ['Delivery', r => r.delivery === 'delivered' ? 'Delivered (' + r.delivered_n + '/' + r.recipient_n + ')'
          : r.delivery === 'pending' ? 'Pending (' + r.delivered_n + '/' + r.recipient_n + ' delivered)' : 'No receipt tracked']], 'No note recorded.') : null,
    ].filter(Boolean);
  }

  // ---- Trading: every book, with live PnL, positions, tp/sl, fills and live charts
  function booksSection(d) {
    const t = totals(d);
    const box = block(el('p', 'Total across books: ' + pnlText(d) + '. Unknown parts are left out, never counted as zero.'));
    const rows = t.rows;
    box.append(T('Books', rows, [['Book', r => r.book], ['Lane', r => r.lane], ['Equity', r => r.equity == null ? 'unknown (position unpriced)' : money(r.equity)],
      ['Realized', r => colored(usd(r.realized) ?? 'unknown', r.realized)],
      ['Unrealized', r => r.unrealized == null ? 'unknown' : colored(usd(r.unrealized), r.unrealized)],
      ['Open', r => r.open], ['Closed', r => r.closed], ['Wins', r => r.wins], ['Halted', r => r.halted ? 'YES' : null]], 'No book yet.'));
    return section('All books', box);
  }
  const posCols = [['Market', r => r.label ?? r.instrument], ['Side', r => r.side], ['Qty', r => quantity(r.qty)],
    ['Entry', r => positionPrice(r, r.entry_price)], ['Live', r => r.live?.state === 'unknown' ? 'unpriced' : positionPrice(r, r.live?.price ?? r.live?.mid ?? r.live?.bid)],
    ['Unrealized', r => r.live?.state === 'unknown' ? 'unknown' : colored(usd(r.live?.unrealized), r.live?.unrealized)],
    ['tp', r => positionPrice(r, r.tp_price)], ['sl', r => positionPrice(r, r.sl_price)], ['Liq', r => positionPrice(r, r.liq_price)],
    ['Lev', r => r.leverage > 1 ? r.leverage + 'x' : null], ['Opened', r => when(r.entry_at)], ['Thesis', r => short(r.thesis, 100)]];
  const closedCols = [['Closed', r => when(r.exit_at)], ['Market', r => r.label ?? r.instrument], ['Side', r => r.side],
    ['Entry', r => positionPrice(r, r.entry_price)], ['Exit (fill)', r => positionPrice(r, r.exit_price)],
    ['Realized', r => colored(usd(r.realized), r.realized)], ['Why', r => human(r.exit_reason)]];
  const laneSection = (d, lane, title) => {
    const allBooks = d.mk?.paper_labs?.books;
    if (!Array.isArray(allBooks)) return noMarkets(d, 'paper_labs');
    const books = allBooks.filter(b => b.lane === lane);
    if (!books.length) return section(title, el('p', 'No ' + lane + ' order filled in this ledger yet.'));
    return section(title, ...books.flatMap(b => [line(b.book_id, 'cash ' + (money(b.cash) ?? 'unknown'), 'equity ' + (b.equity == null ? 'unknown (position unpriced)' : money(b.equity)), 'realized ' + usd(b.realized_total), 'unrealized ' + (b.unrealized_total == null ? 'unknown' : usd(b.unrealized_total)), b.halted ? 'HALTED' : null),
      T('Open positions', b.open, posCols, 'No open position.'), T('Fills (closed, newest last)', b.closed_recent, closedCols, 'Nothing closed yet.')]));
  };
  function investorSection(d) {
    const book = d.investor?.book;
    const coin = row => window.OfficeNames.node(row.network_id, row.mint);
    return section('Omo Investor',
      T('Open positions', book?.open, [['Coin', coin], ['Chain', r => r.network_id], ['Qty', r => quantity(r.qty)],
        ['Entry', r => positionPrice(r, r.entry_price_usd)], ['Last mark', r => positionPrice(r, r.mark_price)],
        ['Marked at', r => when(r.mark_at)], ['Unrealized', r => colored(usd(r.pnl_usd) ?? 'unpriced', r.pnl_usd)],
        ['Opened', r => when(r.filled_at)]], 'No open position.', r => r.order_id),
      T('Closed positions', book?.closed, [['Coin', coin], ['Chain', r => r.network_id],
        ['Closed', r => when(r.closed_at)], ['Realized', r => colored(usd(r.pnl_usd) ?? 'unknown', r.pnl_usd)],
        ['Why', r => human(r.exit_reason)]], 'Nothing closed yet.', r => r.order_id),
      T('Latest theses', d.investor?.theses, [['Coin', r => {
        const label = el('span', r.coin ?? window.OfficeNames.shortCa(r.mint));
        label.title = r.mint;
        return label;
      }],
        ['Chain', r => r.chain], ['Action', r => human(r.action)], ['Conviction', r => r.conviction ?? 'Unknown'],
        ['Time', r => when(r.at)]], 'No theses recorded.', r => r.chain + ':' + r.mint));
  }
  function trading(d) {
    return [booksSection(d),
      ...Object.keys(traderRole).filter(lane => staffedLane(d, lane))
        .map(lane => laneSection(d, lane, {perps: 'Perps', stocks: 'Stocks'}[lane])),
      hasSeat(d, 'omo_investor') ? investorSection(d) : null];
  }

  function ledgerArchive(id, d) {
    const boundary = d.ledgerBoundary;
    if (!boundary || !['control', 'trading', 'strategies', 'explorer'].includes(id)) return [];
    const history = boundary.history;
    const date = fin(boundary.started_at) ? new Date(boundary.started_at * 1000) : null;
    const sameDay = date?.toDateString() === new Date().toDateString();
    const timeOptions = {hour: 'numeric', minute: '2-digit'};
    const stamp = date?.toLocaleString(undefined, sameDay ? timeOptions : {...timeOptions, month: 'short', day: 'numeric'});
    const text = stamp ? 'Paper trading records restarted at ' + stamp + (sameDay ? ' today.' : '.')
      : 'The paper trading reset time is unavailable.';
    const hasHistory = history && ['trading', 'explorer'].includes(id);
    const note = hasHistory ? ' Earlier records are marked “Before reset”.'
      : boundary.archive_path && !history ? ' Earlier records are unavailable.' : '';
    const sections = [section('Paper trading reset', el('p', text + note))];
    if (!history) return sections;
    const archive = ' · Before reset';
    if (id === 'trading') sections.push(T('Closed positions' + archive, history.closes?.filter(row => staffedLane(d, row.lane)),
      [['Closed', r => when(r.exit_at)], ['Lane', r => r.lane], ['Instrument', r => r.label ?? r.instrument],
        ['Net', r => usd(r.realized)]], 'No archived closes.', r => r.pos_id));
    if (id === 'explorer') sections.push(T('Explorer briefs' + archive, history.explorer,
      [['When', r => when(r.at)], ['By', r => nameOf(r.role)], ['Topic', r => r.topic],
        ['Notebook', r => short(r.notebook, 500)]], 'No archived briefs.', r => r.id));
    return sections;
  }

  // ---- wiring into the rooms: our sections come first, the room's own after them
  const add = {newsroom, strategies, explorer, lab, control, trading};
  function wire() {
    for (const [id, build] of Object.entries(add)) {
      const base = window.OfficeRooms.get(id);
      if (!base || base.live) continue;
      window.OfficeRooms.register({...base, live: true, detail(d) {
        let mine = [];
        try { mine = build(d).filter(n => n?.textContent.trim()); } catch (error) { console.error('Office live room failed', id, error); }
        if (id === 'newsroom') return block(...mine);
        const original = base.detail(d);
        const rest = original?.tagName === 'DIV' ? [...original.children].filter(n => !(id === 'trading' && /^(Stocks|Perps)$/.test(n.querySelector?.('h3')?.textContent ?? ''))) : [];
        const box = block();
        box.append(...ledgerArchive(id, d), ...mine, ...rest);
        return box;
      }});
    }
  }

  // ---- the wall: boards in the room tiles
  const F = window.OfficeFloor.furniture;
  const figure = (value, label, n) => value == null ? null : {value, label, tone: !fin(n) || n === 0 ? '' : n > 0 ? 'positive' : 'negative'};
  const laneLine = (k, v) => [k, fin(v?.settled_n) ? v.settled_n + ' settled' : null, fin(v?.wins) ? v.wins + ' won' : null, fin(v?.open_n) ? v.open_n + ' open' : null].filter(Boolean).join(' · ');
  const lines = (d, make) => d.mk ? make(d.mk) : [];
  Object.assign(F, {
    strategies: [['Strategies', 'gold', d => lines(d, mk => (mk.strategies?.strategies ?? []).filter(s => s.owner !== 'rules').slice(0, 4).map(s => [short(s.name ?? s.strategy_id, 26), s.status, s.settled_n + ' settled'].join(' · ')))],
      ['By lane', 'screen', d => lines(d, mk => Object.entries(mk.strategies?.totals_by_lane ?? {}).slice(0, 4).map(([k, v]) => laneLine(k, v)))]],
    explorer: [['Newest brief', 'notebook', d => lines(d, mk => (mk.explorer?.notes ?? []).slice(0, 1).flatMap(n => [n.topic, ageText(n.at)]))], ['Wallet findings', 'paper', d => (walletRows(d) ?? []).slice(0, 3).map(w => human(w.finding_type) + ' · ' + w.severity)]],
    lab: [['Video rules', 'cabinet', d => lines(d, mk => (mk.lab?.rules ?? []).slice(0, 3).map(r => short(r.title ?? r.rule_text, 50) + ' · ' + r.status))]],
  });

  // ---- situation: the map reads stories in the shape the original page used
  function situation(s, debated) {
    if (s?.state === 'unknown' || !Array.isArray(s?.stories)) return {state: 'unknown', reason: s?.reason, as_of: s?.as_of};
    const stories = s.stories.map((x, i) => ({id: x.news_id, name: x.title, state: debated?.has(x.news_id) ? 'debating' : (x.rooms ?? []).includes('polymarket') ? 'watching' : 'headlines_only', age_s: x.age_s, newest_at: Date.now() / 1000 - (x.age_s ?? 0), rank: i,
      places: x.places.map(p => ({name: p.name, lat: p.lat, lon: p.lon})), counts: {headlines: 1}, headlines: [{title: x.title + ' (' + x.source + ')', age_s: x.age_s}], geography_status: 'named'}));
    return {stories, as_of: s.as_of, note: s.note};
  }

  // ---- animations driven by the 15 s read
  function events(mk, now, mail) {
    const out = [], once = new Set();
    const wire = liveHeadlines(mk?.newsroom?.wire);
    for (const w of wire?.slice(0, 10) ?? []) for (const r of w.routes) {
      const room = ROOM_OF[r.room];
      if (once.has(w.news_id + ':' + room)) continue;      // stocks and perps both land in Trading: one card
      once.add(w.news_id + ':' + room);
      out.push({kind: 'story', type: 'story', room, from_room: 'newsroom', item_id: w.news_id + ':' + room, at: w.fetched_at, seat: null, title: 'Story to ' + (roomLabel[room] ?? room) + ': ' + short(w.title, 90)});
    }
    return out;
  }
  // replay hook for virtual.js: returns true when the event animated here
  function replay(floor, event) {
    if (reduced()) return false;
    const box = id => floor.querySelector(`[data-tile="${id}"]`)?.getBoundingClientRect();
    const origin = floor.getBoundingClientRect();
    const fly = (glyph, label, a, b, cls) => {
      if (!a || !b) return;
      const chip = el('span', null, 'ol-fly ' + cls);
      chip.setAttribute('aria-hidden', 'true');
      chip.append(el('b', glyph), label ? el('span', label) : '');
      floor.append(chip);
      const at = r => `translate(${r.left - origin.left + r.width / 2}px, ${r.top - origin.top + r.height / 2}px)`;
      const move = chip.animate([{transform: at(a), opacity: 0}, {transform: at(a), opacity: 1, offset: .12}, {transform: at(b), opacity: 1, offset: .88}, {transform: at(b), opacity: 0}], {duration: 2000, easing: 'ease-in-out'});
      move.onfinish = () => chip.remove();
    };
    if (event.kind === 'story') {
      fly('▤', short(event.title.replace(/^Story to \w+: /, ''), 40), box(event.from_room ?? 'newsroom'), box(event.room), 'ol-card');
      const tile = floor.querySelector(`[data-tile="${event.room}"]`);
      if (tile) { tile.classList.add('ol-arrive'); setTimeout(() => tile.classList.remove('ol-arrive'), 2200); }
      return false;
    }
    if (event.kind === 'mail' && event.from && event.to) {
      const st = id => floor.querySelector(`[data-station="${CSS.escape(id)}"]`)?.getBoundingClientRect() ?? (id.startsWith('crew') || id === 'operator_cli' || id === 'operator' ? box('control') : null);
      fly('✉', null, st(event.from), st(event.to), 'ol-mail');
      return false;
    }
    return false;
  }
  window.OfficeLive = {liveHeadlines, headlineTags, feedRuntime, events, replay, situation, totals};

  wire();
  setInterval(poll, 15000);
  poll();
})();
