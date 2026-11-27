(() => {
  'use strict';
  const root = document.getElementById('office-desk');
  if (!root) return;
  const rooms = new Map();
  const unknown = 'unknown';
  const value = v => v ?? unknown;
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const age = at => {
    if (!Number.isFinite(at)) return unknown;
    const seconds = Math.max(0, Math.floor(Date.now() / 1000 - at));
    if (seconds < 60) return `${seconds} s ago`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
    return `${Math.floor(seconds / 3600)} h ago`;
  };
  function clock(at) {
    const time = el('time', age(at));
    if (Number.isFinite(at)) {
      const date = new Date(at * 1000);
      time.dateTime = date.toISOString();
      time.title = `${date.toUTCString()} / ${date.toLocaleString()}`;
    }
    return time;
  }
  const header = el('header', null, 'od-header');
  const grid = el('section', null, 'od-grid od-floor');
  const feed = el('div', null, 'od-feed');
  const floor = el('section', null, 'od-floor-view');
  const activity = el('details', null, 'od-floor-activity');
  activity.append(el('summary', 'Recent activity'), feed);
  floor.append(el('h2', 'Office floor'), grid, activity);
  const pnl = el('section', null, 'od-desk-pnl');
  const marketsStrip = el('section', null, 'od-market-strip');
  marketsStrip.setAttribute('aria-label', 'Market prices and sessions');
  const body = el('div', null, 'od-body');
  const detail = el('dialog', null, 'od-detail od-game-drawer');
  detail.setAttribute('aria-label', 'Room details');
  body.append(pnl, marketsStrip, floor);
  root.append(header, body, detail);
  detail.addEventListener('cancel', event => { event.preventDefault(); close(); });
  grid.setAttribute('aria-label', 'Office rooms');
  let data = {}, failed = false, active = null, opener = null, busy = false;
  let scannerTickets = null, storyWatches = null, ticketDecisions = new Map(), copyDecisions = new Map();
  let seen = null, incoming = new Set(), changedRooms = new Set();
  const eventKey = event => JSON.stringify([event.kind, event.room, event.item_id, event.at]);
  const placeholders = [
    ['decision', 'Decision', 10], ['trading', 'Trading', 30],
    ['newsroom', 'Newsroom', 40], ['research', 'Research', 50], ['explorer', 'Explorer', 60],
    ['memes', 'Memes', 70], ['sports', 'Sports', 80], ['lab', 'Lab', 90],
    ['coach', 'Coach and skills', 100], ['control', 'Control', 110], ['strategies', 'Strategy Lab', 12],
    ['situation', 'Situation', 35],
  ];
  for (const [id, title, order] of placeholders) {
    rooms.set(id, {id, title, order, seats: [], summary: () => el('p', unknown), detail: () => el('p', unknown)});
  }
  window.OfficeRooms = {
    get: id => rooms.get(id),
    register(room) {
      if (!/^[a-z][a-z0-9-]*$/.test(room.id) || !Number.isFinite(room.order) || typeof room.detail !== 'function') {
        throw new TypeError('Invalid Office room');
      }
      rooms.set(room.id, room);
      render();
    },
  };
  const activeRoles = () => new Set((data.desk_now?.seats ?? []).map(row => row.role));
  const hasOmoDesk = () => activeRoles().has('omo') || Boolean(data.floor?.capital?.some(row => row.book_id === 'omo-1' && row.kind === 'initial'));
  const hasRoom = room => room.id === 'newsroom'
    || (room.id === 'memes' && hasOmoDesk()) || room.seats?.some(seat => activeRoles().has(seat));
  const canOpen = id => id === 'control' || Boolean(rooms.has(id) && hasRoom(rooms.get(id)));
  const seatName = role => role === 'omo' ? 'omo' : window.OfficeFloor.seatName(role);
  const clean = input => typeof input === 'string' ? window.OfficeNames.scrub(input.replace(/\s+/g, ' ').trim()) : '';
  const toolLabels = {
    browse: 'Checking a source', web_search: 'Looking for sources', db_read: 'Checking stored data',
    mail_read: 'Reading mail', mail_send: 'Sending a handoff', shell: 'Working in the notebook',
    brain_read: 'Checking earlier findings', brain_note: 'Saving a finding', story_list: 'Scanning stories',
    story_read: 'Checking a story', sleep: 'Finishing this turn',
  };
  const toolLabel = tool => toolLabels[tool] ?? 'Using ' + tool.replaceAll('_', ' ');
  function renderHeader() {
    const identity = el('a', 'Office', 'od-brand');
    identity.href = location.pathname + location.search;
    const status = el('p', null, 'od-snapshot');
    const asOf = data.desk_now?.as_of ?? data.as_of;
    status.append(failed ? 'Refresh failed · last read ' : 'Desk updated ', clock(asOf));
    status.classList.toggle('od-snapshot-stale', failed || (Number.isFinite(asOf) && Date.now() / 1000 - asOf > 45));
    const control = el('a', 'Control', 'od-control-link');
    control.href = '#room=control';
    const time = el('time', null, 'od-game-clock');
    header.replaceChildren(identity, time, status, control);
    tickGameClock();
    window.OfficeLive?.header(data);
  }
  function localClock(at) {
    if (!Number.isFinite(at)) return unknown;
    const date = new Date(at * 1000);
    const local = new Date();
    const settings = {hour: 'numeric', minute: '2-digit'};
    if (date.toDateString() !== local.toDateString()) Object.assign(settings, {month: 'short', day: 'numeric'});
    return date.toLocaleString(undefined, settings);
  }
  const runtime = (unit, at, maxAge) => window.OfficeAdapter.runtime(data, unit, at, maxAge);
  const seatRuntime = row => window.OfficeAdapter.seatRuntime(data, row);
  function runtimeText(reading) {
    const label = ({running: 'Running', stopped: 'Stopped', halted: 'Halted', stale: 'Stale'})[reading.state] ?? 'Status unknown';
    if (reading.state === 'stale') {
      const at = reading.last_cycle_at ?? reading.at;
      return Number.isFinite(at) ? label + ' · last reading ' + age(at) : label;
    }
    return ['halted', 'stopped'].includes(reading.state) && Number.isFinite(reading.since)
      ? label + ' · since ' + localClock(reading.since) : label;
  }
  function tickGameClock() {
    const display = header.querySelector('.od-game-clock');
    const now = Date.now();
    if (display) display.textContent = new Date(now).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit', second: '2-digit'});
    for (const item of root.querySelectorAll('[data-floor-at]')) {
      const reading = (item.dataset.floorAgeLabel ?? '') + age(Number(item.dataset.floorAt));
      if (item.textContent !== reading) item.textContent = reading;
    }
    for (const item of root.querySelectorAll('[data-watch-until], [data-stalk-until]')) {
      const remaining = Math.max(0, Math.ceil((Number(item.dataset.stalkUntil ?? item.dataset.watchUntil) - now / 1000) / 60));
      const reading = remaining ? Math.floor(remaining / 60) + 'h ' + remaining % 60 + 'm left'
        : item.dataset.stalkUntil ? 'Stalk expired' : 'Watch ended';
      if (item.textContent !== reading) item.textContent = reading;
    }
    for (const item of root.querySelectorAll('[data-held-since]')) {
      const seconds = now / 1000 - Number(item.dataset.heldSince);
      const reading = item.classList.contains('od-position-age') ? heldDuration(seconds) : heldLabel(seconds);
      if (item.textContent !== reading) item.textContent = reading;
    }
    for (const item of root.querySelectorAll('[data-forecast-until]')) {
      const reading = forecastTimeLeft(Number(item.dataset.forecastUntil), now / 1000);
      if (item.textContent !== reading) item.textContent = reading;
    }
    for (const item of grid.querySelectorAll('[data-omo-thinking-at]')) {
      const seconds = Math.max(0, Math.floor(now / 1000 - Number(item.dataset.omoThinkingAt)));
      const reading = 'Opus thinking · ' + seconds + ' s';
      if (item.textContent !== reading) item.textContent = reading;
    }
    for (const item of grid.querySelectorAll('[data-sleep-until]')) {
      const seconds = Math.max(0, Math.ceil(Number(item.dataset.sleepUntil) - now / 1000));
      item.textContent = seconds === 0 ? 'Sleep ended' : seconds >= 3600
        ? 'Sleep ' + Math.floor(seconds / 3600) + 'h' + Math.floor(seconds % 3600 / 60) + 'm'
        : 'Sleep ' + Math.floor(seconds / 60) + 'm' + (seconds % 60) + 's';
    }
  }
  function seatState(row) {
    if (row.status === 'working') return 'Working';
    if (row.status === 'sleeping') return Number.isFinite(row.sleep_until) ? 'Sleeping until ' + localClock(row.sleep_until) : 'Sleeping';
    if (row.status === 'parked') return 'Parked';
    return '';
  }
  const sentences = new Intl.Segmenter('en', {granularity: 'sentence'});
  const statement = text => text && (/[.!?]$/.test(text) ? text : text + '.');
  function actionOptions(row, thought) {
    const options = [...sentences.segment(thought)].map(part => part.segment.trim())
      .filter(line => /^["“‘'(]*[\p{Lu}\d]/u.test(line) && /[.!?]["”’')]*$/.test(line) && !/(?:…|\.\.\.)$/.test(line))
      .reverse();
    const tool = clean(row.current_tool);
    const at = row.last_activity_at ?? data.seats?.[row.role]?.last_at ?? row.last_output?.at;
    return [...options, statement(tool ? toolLabel(tool) : ''),
      Number.isFinite(at) ? 'Last active at ' + localClock(at) + '.' : ''].filter(Boolean);
  }
  let activityLines = [];
  function fitActions() {
    for (const [line, options] of activityLines) {
      // Prefer a full thought, then a complete shorter sentence. Never clip the action.
      const style = getComputedStyle(line);
      const height = 2 * parseFloat(style.lineHeight) + parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      for (const text of options) {
        line.textContent = text;
        if (line.scrollHeight <= height + 1) break;
      }
    }
  }
  const outputNames = {order: 'Paper order', call: 'Paper call', news_call: 'Paper call', brief: 'Brief', strategy: 'Strategy', review: 'Review', loss_review: 'Loss review'};
  function seatTarget(row) {
    const today = row.today ?? {};
    const target = row.assignment?.target;
    const unit = clean(target?.what);
    if (!Number.isInteger(target?.count) || !unit) return null;
    const key = /^(paper )?orders?$/i.test(unit) ? 'orders'
      : /^(work )?outputs?$/i.test(unit) ? 'outputs'
      : /^(mails?|messages?)$/i.test(unit) ? 'mails'
      : ({calls: 'news_call', briefs: 'brief', strategies: 'strategy', reviews: 'review'})[unit.toLowerCase()];
    if (!key) return null;
    const count = ['orders', 'outputs', 'mails'].includes(key) ? today[key]
      : today.by_kind ? (today.by_kind[key] ?? 0) : null;
    if (!Number.isInteger(count)) return null;
    const wording = count + '/' + target.count + ' ' + unit;
    const panel = el('div', null, 'od-seat-target');
    panel.append(el('span', wording));
    if (target.count > 0) {
      const bar = el('span', null, 'od-target-pips');
      bar.setAttribute('role', 'progressbar');
      bar.setAttribute('aria-label', wording);
      bar.setAttribute('aria-valuemax', String(target.count));
      bar.setAttribute('aria-valuenow', String(Math.min(count, target.count)));
      const n = Math.min(8, target.count);
      for (let i = 0; i < n; i++) bar.append(el('i', null,
        i < Math.floor(n * count / target.count) ? 'od-pip-done' : ''));
      panel.append(bar);
    }
    return panel;
  }
  function seatBadges(row) {
    const badges = el('div', null, 'od-seat-meta');
    if (row.pipeline) {
      const age = floorTime(row.last_activity_at, 'Cycle');
      if (age) {
        const badge = el('span', null, 'od-output-badge');
        badge.append(age);
        badges.append(badge);
      }
      badges.append(el('span', Number.isInteger(row.today.orders) ? row.today.orders + ' orders today' : 'Orders today unavailable', 'od-output-badge'),
        el('span', Number.isFinite(row.costToday) ? amount(row.costToday, 6) + ' cost today (UTC)' : 'Cost today unavailable', 'od-output-badge'));
      return badges;
    }
    const output = row.last_output;
    const type = outputNames[output?.kind];
    if (type) {
      const badge = el('span', type, 'od-output-badge');
      if (Number.isFinite(output.at)) badge.append(' ', clock(output.at));
      badges.append(badge);
    }
    const counts = Object.entries({orders: 'order', outputs: 'output'})
      .filter(([key]) => Number.isInteger(row.today?.[key]))
      .map(([key, word]) => row.today[key] + ' ' + (row.today[key] === 1 ? word : key));
    if (counts.length) badges.append(el('span', counts.join(' · ') + ' today', 'od-output-badge'));
    return badges;
  }
  const seatDialog = el('dialog', null, 'od-seat-dialog od-game-drawer');
  seatDialog.setAttribute('aria-labelledby', 'od-seat-dialog-title');
  root.append(seatDialog);
  function drawer(titleText, findTrigger) {
    const title = el('h2', titleText);
    title.id = 'od-seat-dialog-title';
    const closeButton = el('button', 'Close');
    closeButton.type = 'button';
    closeButton.addEventListener('click', () => seatDialog.close());
    const heading = el('header');
    heading.append(title, closeButton);
    const panel = el('div', null, 'od-drawer-content');
    seatDialog.replaceChildren(heading, panel);
    seatDialog.addEventListener('close', () => findTrigger()?.focus({preventScroll: true}), {once: true});
    seatDialog.showModal();
    closeButton.focus();
    return panel;
  }
  function showSeat(row) {
    const panel = drawer(seatName(row.role), () => grid.querySelector(`[data-station="${CSS.escape(row.role)}"] .od-figure-hit`));
    const unit = seatRuntime(row);
    const working = unit.state === 'running' && row.status === 'working';
    const entries = [
      ['Seat status', unit.state === 'running' ? seatState(row) || 'Idle' : runtimeText(unit)],
      [working ? 'Current tool' : 'Last tool', row.current_tool ? toolLabel(clean(row.current_tool)) : ''],
      [working ? 'Current action' : 'Last action', clean(row.thought), row.thought_at],
      ['Why parked', clean(row.parked_reason)],
      ['From Head', clean(row.assignment?.text), row.assignment?.at],
      [outputNames[row.last_output?.kind] ?? 'Last output', clean(row.last_output?.text), row.last_output?.at],
      ['Target', row.assignment?.target ? [row.assignment.target.count, clean(row.assignment.target.what)].join(' ') : ''],
      ['Target due', clean(row.assignment?.target?.due)],
    ];
    for (const [label, text, at] of entries) {
      if (!text) continue;
      const item = el('section');
      const line = el('h3', label);
      if (Number.isFinite(at)) line.append(' ', clock(at));
      item.append(line, el('p', text));
      panel.append(item);
    }
    const calls = (data.activity ?? []).filter(event => event.kind === 'tool' && event.seat === row.role).slice(0, 10);
    if (calls.length) {
      const list = el('ul', null, 'od-drawer-tools');
      for (const call of calls) {
        const item = el('li', clean(call.title).replaceAll('_', ' ') + ' · ');
        item.append(clock(call.at));
        list.append(item);
      }
      const section = el('section');
      section.append(el('h3', 'Recent tool calls'), list);
      panel.append(section);
    }
  }
  const marketBooks = [
    ['Perps Trader (AI)', 'perps', 'perps-perps_trader'],
    ['Stocks Trader (AI)', 'stocks', 'stocks-perps_trader'],
    ['Rules: perps', 'perps', 'perps-rules'],
    ['Rules: stocks', 'stocks', 'stocks-rules'],
  ];
  const paperStartUsd = 1000; // default start_cash for the floor's markets policy
  const amount = (n, digits = 2) => Number.isFinite(n)
    ? new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: digits}).format(n) : null;
  const returnPct = n => Number.isFinite(n) ? n.toFixed(2) + '%' : null;
  const add = (rows, field) => rows.every(row => Number.isFinite(row[field]))
    ? rows.reduce((total, row) => total + row[field], 0) : null;
  function priceCell(value, unit, markAt) {
    if (!Number.isFinite(value)) return null;
    const node = window.OfficeDetail.marketPriceNode(value, unit);
    if (Number.isFinite(markAt)) node.title += ' · Mark ' + clock(markAt).title;
    return node;
  }
  function positionAge(opened) {
    if (!Number.isFinite(opened)) return null;
    const node = clock(opened);
    node.className = 'od-position-age';
    node.title = 'Opened ' + node.dateTime + ' · ' + new Date(opened * 1000).toLocaleString();
    node.textContent = heldDuration(Date.now() / 1000 - opened);
    node.dataset.heldSince = opened;
    node.dataset.sortNumber = opened;
    return node;
  }
  function marketPosition(position, book, bookId) {
    const quote = position.live;
    const side = ({long: 'Long', short: 'Short'})[position.side] ?? position.side;
    return {id: position.pos_id, label: position.label ?? position.instrument, book, bookId, side,
      entryPrice: position.entry_price, markPrice: quote?.price ?? quote?.mid ?? quote?.bid, exitPrice: position.exit_price,
      priceUnit: position.lane === 'polymarket' ? '¢' : 'USD', stopPrice: position.sl_price, targetPrice: position.tp_price,
      liquidationPrice: position.leverage > 1 ? position.liq_price : null, markAt: quote?.mark_at, unrealized: quote?.unrealized, pct: quote?.pnl_pct_of_margin,
      opened: position.entry_at, closed: position.exit_at, net: position.realized,
      strategy: position.strategy_id};
  }
  function coinPosition(row, book) {
    const mark = Number.isFinite(row.mark_value) && Number.isFinite(row.spend_usd) && Number.isFinite(row.mark_at)
      ? row.mark_value - row.spend_usd - (row.costs_usd ?? 0) : null;
    const closed = Number.isFinite(row.exit_usd) && Number.isFinite(row.spend_usd)
      ? row.exit_usd - row.spend_usd - (row.costs_usd ?? 0) : null;
    return {id: row.order_id, label: window.OfficeNames.text(row.network_id, row.mint, row.ticker), book, bookId: row.book_id, side: 'Long',
      entryPrice: row.entry_price_usd, markPrice: row.mark_price, markAt: row.mark_at, unrealized: mark,
      pct: Number.isFinite(mark) && row.spend_usd > 0 ? 100 * mark / row.spend_usd : null, opened: row.filled_at,
      closed: row.closed_at, net: closed, strategy: row.strategy_id, coin: row, voided: window.OfficeAdapter.isVoidedOrder(row)};
  }
  function paperBooks(includeCopy = false) {
    const books = [];
    const labs = data.mk?.paper_labs;
    for (const [title, lane, id] of marketBooks) {
      const metadata = data.mk?.control?.books?.find(book => book.lane === lane && book.role === 'perps_trader');
      const book = labs?.books?.find(row => row.book_id === id
        || (!id.endsWith('-rules') && row.book_id === metadata?.book_id));
      if (!book) {
        const empty = Array.isArray(labs?.books);
        books.push({title, lane, start: empty ? paperStartUsd : null, equity: empty ? paperStartUsd : null,
          realized: empty ? 0 : null, today: empty ? 0 : null, unrealized: empty ? 0 : null, orders: empty ? 0 : null,
          open: [], closes: [], empty, known: empty});
        continue;
      }
      const open = (book.open ?? []).map(row => marketPosition(row, title, book.book_id));
      const closes = (book.closed_recent ?? []).map(row => marketPosition(row, title, book.book_id));
      const dayStart = data.desk_now?.day_start;
      const orders = Number.isFinite(dayStart) && (book.closed_n === closes.length || closes[0]?.opened < dayStart)
        ? [...open, ...closes].filter(row => row.opened >= dayStart).length : null;
      books.push({title, start: book.start_cash, equity: book.equity, realized: book.realized_total, today: book.realized_today, lane,
        unrealized: book.unrealized_total, orders, known: true, open, closes, empty: !open.length && book.closed_n === 0});
    }
    const coin = data.sources?.orders;
    const starts = (data.floor?.capital ?? []).filter(row => row.kind === 'initial');
    const hasBook = id => Boolean(data.floor?.capital?.some(row => row.book_id === id && row.kind === 'initial'));
    const coinSeats = [['scout', data.office?.epoch, 'Coin desk paper'], ['omo', 'omo-1', 'omo'], ['scalp', 'scalp-1', 'Scalp rules']]
      .filter(([role, id]) => role === 'omo' ? hasOmoDesk() : role === 'scalp' ? hasBook(id) : activeRoles().has(role));
    const current = coinSeats.flatMap(([role, id, title]) => {
      const matched = starts.filter(row => row.book_id === id);
      if (!matched.length) books.push({title, role, open: [], closes: [], known: false});
      return matched.map(start => ({start, role, title: matched.length > 1 ? title + ' · ' + start._source : title}));
    });
    const copies = includeCopy ? starts.filter(row => row.book_id !== data.office?.epoch && row.book_id !== 'omo-1' && row.book_id !== 'scalp-1'
      && (window.OfficeLive?.state().books ?? []).some(book => book.book_id === row.book_id)) : [];
    for (const {start, role, title} of [...current, ...copies.map(start => ({start, title: 'J7 copy paper · ' + start.book_id}))]) {
      const rows = (coin?.rows ?? []).filter(row => row.book_id === start.book_id && row._source === start._source);
      if (copies.includes(start) && !rows.some(row => row.state === 'open' || row.state === 'closed')) continue;
      const inBook = rows.filter(row => !window.OfficeAdapter.isVoidedOrder(row));
      const open = inBook.filter(row => row.state === 'open').map(row => coinPosition(row, title));
      const closes = rows.filter(row => row.state === 'closed').map(row => coinPosition(row, title));
      const settled = closes.filter(row => !row.voided);
      const flows = data.floor.capital.filter(row => row.book_id === start.book_id && row._source === start._source);
      const capital = add(flows, 'usd');
      // The named order source is bounded at 150 rows. A full page cannot prove lifetime totals.
      const complete = coin?.state === 'known' && coin.rows.length < 150;
      const realized = complete ? add(settled, 'net') : null;
      const unrealized = complete ? add(open, 'unrealized') : null;
      const priced = [capital, realized, unrealized].every(Number.isFinite);
      const dayStart = data.desk_now?.day_start;
      const orders = complete && Number.isFinite(dayStart) ? inBook.filter(row => row.filled_at >= dayStart).length : null;
      books.push({title, role, start: start.usd, equity: priced ? capital + realized + unrealized : null,
        realized, today: complete && Number.isFinite(dayStart) ? add(settled.filter(row => row.closed >= dayStart), 'net') : null, unrealized, orders, open, closes, empty: complete && !rows.length, known: complete,
        chartCapital: flows.length === 1 ? start.usd : null,
        olderMark: open.length ? Math.min(...open.map(row => row.markAt ?? Infinity)) : null});
    }
    return books;
  }
  function equityChart(book) {
    // Rebuild only the available sequence of settled closes, then add the current mark.
    const capital = book.chartCapital === undefined ? book.start : book.chartCapital;
    if (!Number.isFinite(capital) || !Number.isFinite(book.realized)) return null;
    const closed = book.closes.filter(row => !row.voided).sort((a, b) => a.closed - b.closed);
    const recent = add(closed, 'net');
    if (!Number.isFinite(recent)) return null;
    let previous = capital + book.realized - recent;
    const values = [previous, ...closed.map(row => previous += row.net)];
    if (Number.isFinite(book.equity)) values.push(book.equity);
    if (values.length < 2) return null;
    const min = Math.min(...values), range = Math.max(...values) - min;
    const namespace = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(namespace, 'svg');
    svg.setAttribute('viewBox', '0 0 132 38');
    svg.setAttribute('class', 'od-equity-spark');
    svg.setAttribute('role', 'img');
    const label = book.empty ? 'Starting paper balance: ' + amount(book.start)
      : 'Equity across recent closes and the latest available mark';
    svg.setAttribute('aria-label', label);
    const title = document.createElementNS(namespace, 'title');
    title.textContent = label;
    const line = document.createElementNS(namespace, 'polyline');
    line.setAttribute('points', values.map((v, index) => [3 + index * 126 / (values.length - 1), range ? 34 - (v - min) * 30 / range : 19].join(',')).join(' '));
    svg.append(title, line);
    return svg;
  }
  function pnlCard(book) {
    const isOmo = book.role === 'omo';
    const card = el(isOmo ? 'div' : 'button', null, 'od-pnl-card');
    if (isOmo) card.append(omoPipelineLine('od-omo-runtime'));
    if (book.role === 'scalp') card.append(el('span', runtimeText(runtime('office-scalp')), 'od-pnl-note'));
    const opener = isOmo ? el('button', 'Positions and closes') : card;
    opener.type = 'button';
    opener.dataset.bookDrawer = book.title;
    opener.setAttribute('aria-label', book.title + ', positions and closes');
    opener.addEventListener('click', () => {
      const panel = drawer(book.title, () => [...pnl.querySelectorAll('[data-book-drawer]')].find(node => node.dataset.bookDrawer === book.title));
      renderBookRecords([book], panel, book.lane);
    });
    const top = el('span', null, 'od-pnl-card-top');
    const title = el('span');
    title.append(el('span', book.title + ' · Equity', 'od-pnl-label'), el('strong', amount(book.equity) ?? 'Unavailable', 'od-pnl-equity'));
    top.append(title);
    const chart = equityChart(book);
    if (chart) top.append(chart);
    const metrics = el('span', null, 'od-pnl-metrics');
    for (const [label, value] of [['Realized today (UTC)', amount(book.today)], ['Open', book.known ? book.open.length : null], ['Orders today', book.orders]]) {
      const metric = el('span', label);
      const reading = el('strong', value ?? '—');
      if (label.startsWith('Realized') && book.today) reading.className = book.today > 0 ? 'od-pnl-gain' : 'od-pnl-loss';
      metric.append(reading);
      metrics.append(metric);
    }
    card.append(top, metrics);
    if (book.empty) card.append(el('span', 'No trades yet', 'od-pnl-note'));
    if (isOmo) {
      card.classList.add('od-omo-book');
      card.append(opener);
      card.append(el('span', null, 'od-omo-latest-cycle'));
      if (!latestOmoCycle && activeRoles().has('omo')) {
        const omo = data.desk_now?.seats.find(seat => seat.role === 'omo')?.omo;
        const names = Array.isArray(omo?.shortlist) ? omo.shortlist.slice(0, 3)
          .map(row => clean(typeof row === 'string' ? row : row?.symbol ?? row?.ticker ?? row?.name ?? row?.mint)).filter(Boolean) : null;
        const shortlist = el('span', 'Shortlist ' + (names?.length ? names.join(' · ') : names ? 'empty' : 'unavailable'), 'od-pnl-note');
        shortlist.dataset.legacyOmo = '';
        card.append(shortlist);
      }
      card.append(el('span', null, 'od-latest-seal'));
    }
    return card;
  }
  function deskTable(title, empty, columns, rows, values, key, options) {
    return rows?.length ? window.OfficeDetail.table(title, columns, rows, values, key, options)
      : window.OfficeDetail.section(title, el('p', empty));
  }
  function renderPnl() {
    const books = paperBooks();
    const tiles = el('div', null, 'od-pnl-cards');
    tiles.style.setProperty('--od-book-count', String(Math.max(1, books.length)));
    tiles.append(...books.map(pnlCard));
    const buttons = el('div', null, 'od-hud-actions');
    const journal = el('button', 'Trades & strategies');
    journal.type = 'button';
    journal.dataset.gameJournal = 'true';
    journal.addEventListener('click', () => renderBookRecords(paperBooks(true),
      drawer('Paper desk', () => pnl.querySelector('[data-game-journal]'))));
    buttons.append(journal);
    if (hasOmoDesk()) {
      const proof = el('button', 'Coin desk proof');
      proof.type = 'button';
      proof.dataset.coinProof = 'true';
      proof.addEventListener('click', openProof);
      buttons.append(proof);
    }
    pnl.replaceChildren(tiles, buttons);
    if (!books.length) pnl.prepend(el('p', 'Waiting for the paper ledgers.'));
    paintLatestProof();
    paintLatestOmoCycle();
  }
  let latestProof, readingProof = false;
  function paintLatestProof() {
    for (const slot of pnl.querySelectorAll('.od-latest-seal')) {
      const proof = latestProof;
      const verification = proof?.seal?.verification?.state;
      const verdict = proof?.seal?.preimage?.verdict;
      slot.replaceChildren(liveChip(verification === 'verified' ? '✓ Seal verified' : proof ? 'Seal ' + (verification ?? 'unavailable')
        : latestProof === null ? 'No sealed decision' : 'Latest seal unavailable', verification === 'verified' ? 'good' : proof ? 'bad' : ''),
      verdict ? ' ' + humanValue(verdict) + ' ' : ' ', floorTime(proof?.at));
    }
    paintOmoJar();
  }
  async function refreshLatestProof() {
    if (readingProof || document.hidden || !hasOmoDesk()) return;
    readingProof = true;
    try {
      const response = await fetch('/api/office/proof?book_id=omo-1&limit=1', {cache: 'no-store', signal: AbortSignal.timeout(2500)});
      const page = response.ok ? await response.json() : null;
      const decision = page?.rows?.[0];
      latestProof = (decision?.book_id ?? decision?.seal?.preimage?.request?.epoch_id) === 'omo-1' ? decision
        : page?.state === 'known' && page.rows?.length === 0 ? null : undefined;
    } catch {
      latestProof = undefined;
    } finally {
      readingProof = false;
      paintLatestProof();
    }
  }
  function operatorOverrideRecord(value) {
    if (typeof value === 'string') {
      try { value = JSON.parse(value); }
      catch { return null; }
    }
    const {kind, operator, reason, note, at, book, network, mint, pool} = value ?? {};
    if (typeof kind !== 'string' || !kind.trim() || typeof operator !== 'string' || !operator.trim()) return null;
    const text = [kind.replaceAll('_', ' '), operator, reason, note, book, network, mint, pool]
      .filter(part => typeof part === 'string' && part.trim()).join(' · ');
    const record = el('p');
    record.append(el('strong', 'Operator override'), ' · ' + text);
    if (Number.isFinite(at)) record.append(' · ', clock(at));
    return record;
  }
  function proofDecision(row) {
    const entry = el('details', null, 'od-proof-decision');
    const seal = row.seal ?? {};
    const state = seal.verification?.state;
    const verified = state === 'verified';
    const status = {
      verified: 'Verified local SHA-256', tampered: 'Seal mismatch', missing: 'Seal missing',
    }[state] ?? 'Verification unavailable';
    const body = state === 'tampered' ? null : seal.preimage;
    const override = operatorOverrideRecord(body?.request?.detail?.operator_override);
    const summary = el('summary');
    summary.append(el('strong', [row.network_id, row.mint].filter(Boolean).join(' · ') || 'Decision ' + row.decision_id),
      el('span', status, verified ? 'od-proof-good' : 'od-proof-bad'));
    if (override) summary.append(' · Operator override');
    if (Number.isFinite(row.at)) summary.append(clock(row.at));
    entry.append(summary);
    const read = value => typeof value === 'string' ? value.replaceAll('_', ' ') : '';
    const line = (label, value, tag = 'span') => {
      if (value == null || value === '') return;
      const field = el('p', label + ' ');
      field.append(value instanceof Node ? value : el(tag, value));
      entry.append(field);
    };

    const plan = body?.request?.detail?.plan;
    line('Decision', read(body?.verdict));
    if (override) entry.append(override);
    line('Thesis', plan?.thesis);
    line('Invalidation', plan?.disproof);
    line('Exit plan', plan?.exit_plan);
    line('Entry reason', body?.request?.reason);
    if (!body) line('Decision record', 'Unavailable');
    const visibleGates = cycleRows(body?.gate_results).filter(gate => gate.id !== 'crowd_heat');
    if (visibleGates.length) {
      entry.append(el('h4', 'Gate results'));
      const gates = el('ul');
      for (const gate of visibleGates) {
        const result = gate.pass === true ? 'Pass' : gate.pass === false ? 'Fail' : 'Unavailable';
        gates.append(el('li', [read(gate.id) || 'Gate', result, read(gate.detail)].filter(Boolean).join(' · ')));
      }
      entry.append(gates);
    } else if (body) line('Gate results', 'No gates recorded');
    line('Seal SHA-256', seal.sha256, 'code');
    line('Seal nonce', seal.nonce, 'code');
    line('Verification', verified
      ? (seal.verification.scope === 'record_and_request' ? 'Local seal and linked request' : 'Local decision record')
      : read(seal.verification?.reason));

    const fill = row.fill;
    entry.append(el('h4', 'Paper fill'));
    if (fill?.state === 'known') {
      line('Order', fill.order_id);
      const voided = fill.order_state === 'voided';
      if (voided) line('Voided', [localClock(fill.voided_at), fill.voided_by, fill.void_reason].filter(Boolean).join(' · '));
      line('Entry price', priceCell(fill.entry_price_usd));
      line('Paper spend', amount(fill.spend_usd));
      line('Costs', amount(fill.costs_usd));
      if (Number.isFinite(fill.filled_at)) line('Filled', localClock(fill.filled_at));
      if (Number.isFinite(fill.closed_at)) line('Closed', localClock(fill.closed_at));
      line('Exit proceeds', amount(fill.exit_usd));
      line('Exit reason', read(fill.exit_reason));
      if ([fill.exit_usd, fill.spend_usd, fill.costs_usd].every(Number.isFinite)) {
        line(voided ? 'Recorded P&L' : 'Realized P&L', amount(fill.exit_usd - fill.spend_usd - fill.costs_usd));
      }
    } else entry.append(el('p', fill?.state === 'absent' ? 'No paper fill' : 'Paper fill unavailable'));
    const outcome = row.outcome;
    const disposition = outcome?.state === 'known' ? read(outcome.outcome)
      : ({pending: 'Pending', not_queued: 'Not queued', absent: 'No outcome recorded'})[outcome?.state];
    line('Outcome', [disposition || 'Unavailable', read(visibleOmoReason(outcome?.reason)),
      Number.isFinite(outcome?.at) ? localClock(outcome.at) : ''].filter(Boolean).join(' · '));

    const fomo = row.fomo;
    entry.append(el('h4', 'Fomo holder theses'));
    if (fomo?.state === 'known' && Array.isArray(fomo.theses)) {
      for (const thesis of fomo.theses) line('Thesis', typeof thesis === 'string' ? thesis : thesis?.text);
      if (!fomo.theses.length) entry.append(el('p', 'No holder theses recorded'));
    } else entry.append(el('p', fomo?.reason === 'login_required' ? 'Sign in to Fomo to read holder theses.' : 'Holder theses unavailable.'));
    try {
      const url = new URL(fomo?.url);
      if (url.origin === 'https://fomo.family' && !url.username && !url.password && url.pathname.startsWith('/tokens/')) {
        const link = el('a', 'Open coin on Fomo');
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        entry.append(link);
      }
    } catch {}
    return entry;
  }
  let latestOmoCycle, completedOmoCycle, normalOmoCycle, omoToday, activeStalks, latestOmoPipeline, readingOmoCycle = false;
  const cycleRows = rows => Array.isArray(rows) ? rows : [];
  const cycleOutcome = cycle => cycle?.outcome?.state ?? (cycle?.state === 'completed' ? 'completed' : 'unknown');
  function cycleState(cycle) {
    const {reason, ended_by: endedBy} = cycle?.outcome ?? {};
    const detail = humanValue(reason ?? cycle?.reason);
    switch (cycleOutcome(cycle)) {
      case 'completed': return 'Completed';
      case 'running': return reason === 'pipeline_state_unknown' ? 'Run recorded · pipeline status unknown' : 'Running';
      case 'timed_out': return 'Timed out · ' + (endedBy === 'stall' ? 'no SDK progress' : endedBy === 'ceiling' ? 'runtime ceiling' : detail || 'model timeout');
      case 'failed': return 'Failed · ' + (detail || 'reason unknown');
      case 'interrupted': return 'Interrupted' + (detail ? ' · ' + detail : '');
      default: return cycle ? 'Outcome unknown' : 'Unavailable';
    }
  }
  const cycleTime = cycle => floorTime(cycle.completed_at ?? cycle.at,
    cycleOutcome(cycle) === 'completed' ? 'Completed' : Number.isFinite(cycle.completed_at) ? 'Ended' : 'Started');
  function omoPipeline() {
    if (latestOmoPipeline) return latestOmoPipeline;
    const unit = runtime('office-omo-pipeline');
    return unit.state === 'stopped' ? {...unit, state: 'halted'} : unit;
  }
  function omoPipelineLine(cls) {
    const pipeline = omoPipeline();
    const line = el('span', null, cls);
    line.append(el('strong', 'Pipeline ' + (({running: 'running', halted: 'halted', stale: 'stale'})[pipeline.state] ?? 'status unknown')));
    if (Number.isFinite(pipeline.since)) {
      const since = clock(pipeline.since);
      since.textContent = localClock(pipeline.since);
      line.append(' · since ', since);
    }
    if (pipeline.state === 'stale') {
      const at = pipeline.last_cycle_at ?? pipeline.at;
      if (Number.isFinite(at)) line.append(' · ', floorTime(at, pipeline.last_cycle_at == null ? 'Last reading' : 'Last cycle'));
      else if (Number.isFinite(pipeline.age_s)) line.append(' · ', floorTime(Date.now() / 1000 - pipeline.age_s, 'Last activity'));
    }
    return line;
  }
  const cycleCost = cycle => Number.isFinite(cycle.cost_usd) ? amount(cycle.cost_usd, 6) : 'Cost unavailable';
  const cycleScreen = cycle => Number.isInteger(cycle.screen_count) ? cycle.screen_count + ' screened' : 'Screen size unavailable';
  const cycleToken = row => clean(row.symbol ?? row.mint) || 'Coin unavailable';
  function cycleVerdictLabel(verdict, orders, heldReviews) {
    const status = verdict.status ?? verdict.call;
    if (status === 'ungraded' && clean(verdict.order_id)) {
      return cycleReviewNotDue(verdict, heldReviews) ? 'Review not due' : 'Position review unavailable';
    }
    if (status === 'sell') {
      const exit = cycleRows(heldReviews?.results).find(row => row.order_id === verdict.order_id)?.exit;
      if (!exit) return 'Sell → no exit recorded';
      if (exit.state === 'queued') return 'Sell → exit queued';
      const reason = humanValue(exit.reason);
      return 'Sell → ' + (exit.state === 'refused' ? 'exit refused' : 'exit outcome unknown') + (reason ? ': ' + reason : '');
    }
    if (status !== 'buying') return ({stalking: 'Stalking', pass: 'Pass', hold: 'Hold'})[status] ?? 'Verdict unavailable';
    const order = cycleOrderFor(verdict, orders);
    if (!order) return 'Buying → no order recorded';
    if (['queued', 'ordered'].includes(order.state)) return 'Buying → queued';
    if (order.state === 'duplicate') return 'Buying → existing order';
    const raw = visibleOmoReason(order.reason);
    const reason = raw === 'rug_check_unknown:round_trip_loss_pct' ? 'sell test unknown' : humanValue(raw);
    const outcome = order.state === 'refused' ? 'refused' : 'order outcome unknown';
    return 'Buying → ' + outcome + (reason ? ': ' + reason : '');
  }
  function cycleReviewNotDue(verdict, heldReviews) {
    return (verdict.status ?? verdict.call) === 'ungraded' && clean(verdict.order_id) &&
      (verdict.reason === 'position_review_not_due' || heldReviews?.due === 0);
  }
  function cycleVerdictReason(verdict, heldReviews) {
    if (cycleReviewNotDue(verdict, heldReviews)) return 'A recent position review is on file.';
    if (verdict.reason === 'model_omitted_position_review' && clean(verdict.order_id)) {
      return 'No valid hold or sell review returned.';
    }
    return clean(verdict.reason);
  }
  function cycleOrderFor(verdict, orders) {
    const mint = clean(verdict.mint);
    if (!mint || !clean(verdict.network)) return null;
    return cycleRows(orders).find(order => order.network === verdict.network && (mint === order.mint ||
      mint.startsWith('0x') && clean(order.mint).startsWith('0x') && mint.toLowerCase() === order.mint.toLowerCase()));
  }
  function cycleVerdictGroups(cycle) {
    const verdicts = cycleRows(cycle?.verdicts);
    const groups = new Map();
    for (const kind of ['buying', 'sell', 'hold', 'stalking', 'pass']) {
      for (const row of verdicts.filter(row => (row.status ?? row.call) === kind)) {
        const label = cycleVerdictLabel(row, cycle.orders, cycle.held_reviews);
        const tone = label === 'Buying → queued' ? 'good' : kind === 'stalking' ? 'warm' : '';
        if (!groups.has(label)) groups.set(label, {label, tone, rows: []});
        groups.get(label).rows.push(row);
      }
    }
    return [...groups.values()];
  }
  const cycleGroupText = group => group.rows.length + ' ' + group.label[0].toLowerCase() + group.label.slice(1);
  function pipelineFigureRow(cycle, today = {}, completed = cycle) {
    const pipeline = omoPipeline();
    const working = pipeline.state === 'running' && cycleOutcome(cycle) === 'running';
    const groups = cycleVerdictGroups(completed);
    const short = groups.map(cycleGroupText).join(' · ');
    const highlights = groups.flatMap(group => group.rows).slice(0, 2).map(row => {
      const reason = clean(row.reason).split(/\s+/).slice(0, 5).join(' ').replace(/[.!?]$/, '');
      return [cycleToken(row), reason].filter(Boolean).join(' ');
    });
    const actions = pipeline.state !== 'running' ? (cycle ? [statement(cycleState(cycle))] : [])
      : short ? [statement(short + ': ' + highlights.join(', ')), statement(short)]
        : [working ? 'Screening candidates.' : cycle ? statement(cycleState(cycle)) : 'No pipeline cycle recorded.'];
    return {role: 'omo', pipeline: true, status: working ? 'working' : 'idle',
      pipelineLabel: working ? 'Running · working' : runtimeText(pipeline),
      last_activity_at: cycle?.completed_at ?? cycle?.at,
      today: {orders: today?.state === 'known' ? today.orders_queued : null},
      costToday: today?.state === 'known' && today.cost_state === 'known' ? today.cost_usd : null, actions};
  }
  function paintPipelineFigure() {
    const spot = grid.querySelector('[data-omo-pipeline]');
    if (!spot) return;
    const row = pipelineFigureRow(latestOmoCycle, omoToday, completedOmoCycle);
    const frame = JSON.stringify(row);
    if (spot.dataset.frame === frame) return;
    spot.dataset.frame = frame;
    const restoreFocus = spot.contains(document.activeElement);
    spot.replaceChildren(figureAt(row, 0, false, null));
    fitActions();
    tickGameClock();
    if (restoreFocus) spot.querySelector('.od-figure-hit')?.focus({preventScroll: true});
  }
  const omoTheater = el('section', null, 'od-omo-theater');
  const omoJar = el('div', null, 'od-omo-jar');
  function paintOmoJar() {
    const jar = omoTheater.querySelector('.od-omo-jar');
    if (!jar) return;
    const orders = cycleRows(completedOmoCycle?.orders).filter(order => order.state === 'queued' || order.state === 'ordered');
    const matching = orders.find(order => order.request_id && order.request_id === latestProof?.request_id);
    const hash = matching ? latestProof?.seal?.sha256 : null;
    const key = JSON.stringify([completedOmoCycle?.id, orders.length, hash]);
    if (jar.dataset.frame === key) return;
    jar.dataset.frame = key;
    jar.replaceChildren(el('strong', 'omo-1 paper jar'), el('span', orders.length + ' queued last cycle'));
    if (orders.length) jar.append(el('span', '●', 'od-omo-coin-drop'));
    if (hash) {
      const verified = latestProof.seal.verification?.state === 'verified';
      jar.append(liveChip(verified ? 'Seal verified' : 'Seal recorded', verified ? 'good' : ''),
        el('code', hash, 'od-omo-stamp'));
    }
  }
  function paintOmoTheater() {
    const cycle = latestOmoCycle;
    const output = completedOmoCycle;
    const pipeline = omoPipeline();
    const running = pipeline.state === 'running' && cycleOutcome(cycle) === 'running';
    const triggers = cycleRows(cycle?.triggers);
    const preview = cycleRows(cycle?.candidates_preview);
    const frame = JSON.stringify([pipeline.state, pipeline.since, pipeline.last_cycle_at, cycle?.id, cycle?.outcome, cycle?.thinking_at, preview, triggers, output?.id, omoToday?.cycles, omoToday?.cost_usd, omoToday?.cost_state]);
    if (omoTheater.dataset.frame === frame) return;
    omoTheater.dataset.frame = frame;
    const banner = el('div', null, 'od-omo-banner');
    banner.append(omoPipelineLine());
    if (running && Number.isFinite(cycle.thinking_at)) {
      const status = el('span', 'Opus thinking');
      status.dataset.omoThinkingAt = cycle.thinking_at;
      status.classList.add('od-omo-thinking');
      status.title = 'Elapsed time since reasoning started, including quota admission';
      banner.append(status);
    } else if (running) {
      banner.append(el('span', 'Screening candidates'));
    } else if (cycle) {
      banner.append(el('span', 'Cycle ' + cycle.id + ' · ' + cycleState(cycle)));
    }
    if (omoToday?.state === 'known') banner.append(el('span',
      omoToday.cycles + ' cycles today · ' + (omoToday.cost_state === 'known' ? amount(omoToday.cost_usd, 4) + ' cost' : 'Cost incomplete') + ' (UTC)'));
    const sources = el('div', null, 'od-omo-sources');
    const sourceKinds = [['copy', 'Copy buy', ['j7', 'copy', 'copy_buy']], ['boost', 'New boost', ['dex', 'boost']], ['story', 'Story', ['story']]];
    for (const [className, label, aliases] of sourceKinds) {
      const triggered = running && triggers.some(trigger => aliases.includes(trigger.kind ?? trigger.source));
      sources.append(el('span', label, 'od-omo-source od-omo-' + className + (triggered ? ' is-arriving' : '')));
    }
    const tape = el('div', null, 'od-omo-tape');
    const watch = el('div', null, 'od-omo-watch');
    watch.append(el('strong', 'Watch tray'));
    const verdicts = cycleRows(output?.verdicts);
    const cards = running ? (preview.length ? preview : triggers) : verdicts;
    for (const [index, card] of cards.slice(0, 5).entries()) {
      const kind = card.status ?? card.call ?? 'reading';
      const label = running ? 'Reading' : cycleVerdictLabel(card, output?.orders, output?.held_reviews);
      const state = label === 'Buying → queued' ? 'buying' : ['stalking', 'pass', 'hold', 'sell'].includes(kind) ? kind : 'reading';
      const origin = sourceKinds.find(([, , aliases]) => aliases.includes(card.source ?? card.kind))?.[0] ?? 'screen';
      const node = el('article', null, 'od-omo-tape-card is-' + state + ' from-' + origin);
      node.style.setProperty('--omo-delay', index * 280 + 'ms');
      node.append(el('strong', cycleToken(card)), el('span', label, 'od-omo-verdict'));
      const reason = running ? '' : cycleVerdictReason(card, output?.held_reviews);
      if (reason) node.append(el('p', reason));
      if (state === 'stalking' && !running) watch.append(node);
      else tape.append(node);
    }
    if (cards.length > 5 || running && cycle.screen_count > cards.length) {
      const link = el('button', 'See all in Proof');
      link.type = 'button';
      link.addEventListener('click', openProof);
      tape.append(link);
    }
    if (!cards.length) tape.append(el('p', running ? 'Waiting for the market screen.' : 'No verdicts in the latest completed cycle.'));
    const side = el('div', null, 'od-omo-side');
    side.append(omoJar);
    if (watch.childElementCount > 1) side.append(watch);
    omoTheater.replaceChildren(banner, sources, tape, side);
    omoTheater.classList.add('od-omo-animate');
    paintOmoJar();
    tickGameClock();
  }
  async function readOmoCycles(limit, before = null) {
    const query = new URLSearchParams({limit: String(limit)});
    if (before !== null) query.set('before_id', String(before));
    const response = await fetch('/api/office/omo-cycles?' + query, {cache: 'no-store', signal: AbortSignal.timeout(3500)});
    const page = response.ok ? await response.json() : null;
    if (page?.book_id !== 'omo-1' || !Array.isArray(page.cycles)) throw new Error('Omo cycles unavailable');
    return page;
  }
  function visibleOmoReason(reason) {
    return ['omo_gate:crowd_heat', 'repeated_gate_refusal:crowd_heat'].includes(reason) ? '' : reason;
  }
  function stalkSummary(rows, now) {
    const active = cycleRows(rows).filter(row => Number.isFinite(row?.expires_at) && row.expires_at > now);
    if (!active.length) return null;
    const list = el('span', null, 'od-omo-latest-cycle');
    list.append(el('span', 'Active stalks (' + active.length + ')'));
    for (const row of active) {
      const time = el('span');
      time.dataset.stalkUntil = row.expires_at;
      const record = el('span', null, 'od-pnl-note');
      const check = [humanValue(row.last_status), clean(visibleOmoReason(row.last_reason))].filter(Boolean).join(' · ');
      record.append(el('strong', [cycleToken(row), clean(row.network)].filter(Boolean).join(' · ')), ' · ', time,
        el('span', 'Entry ' + (clean(row.entry) || 'condition unavailable'), 'od-pnl-note'),
        el('span', row.last_status || row.last_reason ? 'Last check ' + check : 'Awaiting first check', 'od-pnl-note'),
        floorTime(row.last_checked_at));
      list.append(record);
    }
    return list;
  }
  function omoCycleDiagnostics(cycle) {
    const details = [];
    const counts = cycle?.candidate_source_counts;
    if (counts) {
      const sources = [['j7_armed', 'J7 armed'], ['j7_watch', 'J7 watch'], ['j7_tracked', 'J7 tracked'],
        ['screen', 'Screen'], ['trigger', 'Trigger'], ['scanner', 'Scanner']];
      details.push(el('span', 'Normal cycle ' + cycle.id + ' · Candidates: ' +
        sources.map(([key, label]) => label + ' ' + (counts[key] ?? 0)).join(' · ')));
    }
    const receipts = cycleRows(cycle?.evidence_receipts);
    if (receipts.length) {
      const disclosure = el('details');
      const count = value => Number.isInteger(value) ? value : 'unknown';
      disclosure.append(el('summary', 'Evidence by coin (' + receipts.length + ')'), ...receipts.map(row => {
        const theses = row.fomo_theses;
        const reason = clean(theses?.reason);
        const fomo = theses?.state === 'known' ? count(theses.count) :
          (theses?.state || 'unknown') + (reason ? ' (' + reason + ')' : '');
        const facts = row.thesis_facts;
        const observed = value => typeof value === 'string' ? value : count(value);
        const thesisSummary = facts?.state === 'known' ?
          'FOMO theses 15m ' + observed(facts.theses_15m) + ' / 60m ' + observed(facts.theses_60m) +
          ' / all-time ' + observed(facts.theses_all_time) : 'FOMO theses ' + fomo;
        const included = [['research', 'Research'], ['web', 'Web'], ['dossier', 'Dossier']]
          .filter(([key]) => row[key]).map(([, label]) => label);
        return el('p', [cycleToken(row), clean(row.network), thesisSummary, 'Traders ' + count(row.traders),
          'Story matches ' + count(row.story_matches), 'Included: ' + (included.join(', ') || 'none of Research, Web, Dossier')]
          .filter(Boolean).join(' · '), 'od-pnl-note');
      }));
      details.push(disclosure);
    }
    return details;
  }
  function paintLatestOmoCycle() {
    for (const slot of pnl.querySelectorAll('.od-omo-runtime')) slot.replaceWith(omoPipelineLine('od-omo-runtime'));
    for (const slot of pnl.querySelectorAll('.od-omo-book > .od-omo-latest-cycle')) {
      const cycle = latestOmoCycle;
      const stalks = stalkSummary(activeStalks, Date.now() / 1000);
      if (!cycle) {
        slot.textContent = cycle === null ? 'No pipeline cycles recorded' : 'Pipeline cycle unavailable';
        if (stalks) slot.append(stalks);
        continue;
      }
      const completed = completedOmoCycle;
      const orders = cycleRows(completed?.orders);
      const at = cycleTime(cycle);
      const choices = cycleVerdictGroups(completed).map(group => liveChip(cycleGroupText(group), group.tone));
      const evidenceOpen = slot.querySelector('details')?.open ?? false;
      slot.replaceChildren(
        el('span', 'Cycle ' + cycle.id + ' · ' + cycleState(cycle)),
        el('span', completed ? 'Last completed: ' + cycleScreen(completed) + ' · ' + orders.length + ' order decisions' : 'No completed cycle'),
        el('span', null, 'od-omo-verdicts'),
        el('span', (clean(completed?.model ?? cycle.model) || 'Model unavailable') + ' · ' + (completed ? cycleCost(completed) : 'Cost unavailable')),
        at,
        ...omoCycleDiagnostics(normalOmoCycle),
      );
      slot.querySelector('.od-omo-verdicts').append(...choices);
      const evidence = slot.querySelector('details');
      if (evidence) evidence.open = evidenceOpen;
      for (const legacy of slot.parentElement.querySelectorAll('[data-legacy-omo]')) legacy.remove();
      if (stalks) slot.append(stalks);
    }
  }
  async function refreshOmoCycle() {
    if (readingOmoCycle || document.hidden || !hasOmoDesk()) return;
    readingOmoCycle = true;
    try {
      const page = await readOmoCycles(completedOmoCycle ? 1 : 10);
      latestOmoCycle = page.cycles[0] ?? null;
      latestOmoPipeline = page.pipeline;
      if (page.state !== 'known') latestOmoCycle = undefined;
      completedOmoCycle = page.latest_completed ?? page.cycles.find(cycle => cycle.state === 'completed') ?? completedOmoCycle;
      normalOmoCycle = page.latest_completed_normal;
      omoToday = page.today;
      activeStalks = page.active_stalks;
    } catch {
      latestOmoCycle = undefined;
      latestOmoPipeline = undefined;
      normalOmoCycle = undefined;
      omoToday = undefined;
      activeStalks = undefined;
    } finally {
      readingOmoCycle = false;
      paintLatestOmoCycle();
      paintOmoTheater();
      paintPipelineFigure();
    }
  }
  function omoCycleDetail(cycle) {
    const box = el('details', null, 'od-proof-decision od-omo-cycle');
    const summary = el('summary');
    summary.append(el('strong', 'Cycle ' + cycle.id + ' · ' + cycleState(cycle)),
      cycleTime(cycle));
    box.append(summary, el('p', [cycleScreen(cycle), clean(cycle.model) || 'Model unavailable', cycleCost(cycle)].join(' · ')));
    if (clean(cycle.reason)) box.append(el('p', clean(cycle.reason)));
    const triggers = cycleRows(cycle.triggers);
    if (triggers.length) {
      box.append(el('h5', 'Triggers'));
      for (const trigger of triggers) box.append(floorLine(
        ({j7: 'Copy buy', dex: 'New boost', story: 'Story match', heartbeat: 'Scheduled cycle'})[trigger.kind] ?? humanValue(trigger.kind),
        trigger.symbol ?? clean(trigger.mint), clean(trigger.network), floorTime(trigger.at ?? trigger.seen_at)));
    }
    const screen = cycleRows(cycle.candidates_preview);
    if (screen.length) {
      box.append(el('h5', 'Screen preview'), el('p', screen.map(cycleToken).join(' · ')));
    }
    box.append(el('h5', 'Verdicts'));
    const verdicts = cycleRows(cycle.verdicts);
    if (!verdicts.length) box.append(el('p', 'No verdicts recorded.'));
    for (const verdict of verdicts) {
      const record = el('div', null, 'od-omo-record');
      record.append(el('strong', [cycleToken(verdict), clean(verdict.network), cycleVerdictLabel(verdict, cycle.orders, cycle.held_reviews)].filter(Boolean).join(' · ')));
      for (const [label, text] of [['Reason', cycleVerdictReason(verdict, cycle.held_reviews)], ['Entry', verdict.entry], ['Invalidation', verdict.invalidation]]) {
        if (clean(text)) record.append(el('p', label + ' ' + clean(text)));
      }
      const checks = cycleRows(verdict.checks).map(clean).filter(Boolean);
      if (checks.length) {
        const list = el('ul');
        list.append(...checks.map(check => el('li', check)));
        record.append(list);
      }
      box.append(record);
    }
    box.append(el('h5', 'Paper orders'));
    const orders = cycleRows(cycle.orders);
    if (!orders.length) box.append(el('p', 'No paper order decisions recorded.'));
    for (const order of orders) {
      const identity = verdicts.find(v => v.network === order.network && v.mint === order.mint);
      box.append(el('p', [cycleToken(identity ?? order), clean(order.network), humanValue(order.state) || 'State unavailable',
        humanValue(visibleOmoReason(order.reason)),
        order.request_id ? 'Request ' + clean(order.request_id) : ''].filter(Boolean).join(' · ')));
    }
    return box;
  }
  function omoCycleHistory(panel) {
    const section = el('section');
    const status = el('p');
    status.setAttribute('role', 'status');
    const list = el('div');
    const more = el('button', 'Load older cycles');
    more.type = 'button';
    let before = null;
    const load = async () => {
      more.disabled = true;
      status.textContent = 'Loading pipeline cycles…';
      try {
        const page = await readOmoCycles(10, before);
        if (page.state !== 'known') throw new Error('Omo journal unavailable');
        if (!panel.isConnected || !seatDialog.open) return;
        list.append(...page.cycles.map(omoCycleDetail));
        before = page.cycles.length && Number.isSafeInteger(page.next_before_id) && page.next_before_id > 0
          && (before === null || page.next_before_id < before) ? page.next_before_id : null;
        status.textContent = list.childElementCount ? '' : 'No pipeline cycles recorded.';
        more.hidden = before === null;
        more.textContent = 'Load older cycles';
      } catch {
        status.textContent = before === null ? 'Pipeline cycles are unavailable.' : 'Older cycles could not be loaded.';
        more.textContent = 'Retry cycles';
      } finally {
        more.disabled = false;
      }
    };
    more.addEventListener('click', load);
    section.append(el('h3', 'Pipeline cycles'), list, status, more);
    panel.append(section);
    load();
  }
  async function openProof(event) {
    const fromFigure = event?.currentTarget?.classList.contains('od-figure-hit');
    const panel = drawer('omo-1 decision proof', () => fromFigure
      ? grid.querySelector('[data-omo-pipeline] .od-figure-hit') : pnl.querySelector('[data-coin-proof]'));
    const status = el('p');
    status.setAttribute('role', 'status');
    const rows = el('div');
    const more = el('button', 'Load older decisions');
    more.type = 'button';
    let before = null;
    const load = async () => {
      more.disabled = true;
      status.textContent = 'Loading paper decisions…';
      try {
        const query = new URLSearchParams({limit: '10', book_id: 'omo-1'});
        if (before !== null) query.set('before', String(before));
        const response = await fetch('/api/office/proof?' + query, {cache: 'no-store', signal: AbortSignal.timeout(8000)});
        const page = response.ok ? await response.json() : null;
        if (!panel.isConnected || !seatDialog.open) return;
        if (page?.reason === 'operator_view_only') {
          status.textContent = 'Proof is available in the local operator view.';
          more.hidden = true;
          return;
        }
        if (page?.state !== 'known' || !Array.isArray(page.rows)) throw new Error('Proof unavailable');
        const matching = page.rows.filter(row => (row.book_id ?? row.seal?.preimage?.request?.epoch_id) === 'omo-1');
        rows.append(...matching.map(proofDecision));
        before = page.rows.length && Number.isSafeInteger(page.next_before) && page.next_before > 0
          && (before === null || page.next_before < before) ? page.next_before : null;
        more.hidden = before === null;
        status.textContent = rows.childElementCount ? '' : before !== null
          ? 'No omo-1 decisions on this page.' : 'No sealed omo-1 paper decisions recorded.';
        more.textContent = 'Load older decisions';
      } catch {
        status.textContent = before === null ? 'Paper decision proof is unavailable.' : 'Older decisions could not be loaded.';
        more.textContent = 'Retry';
      } finally {
        more.disabled = false;
      }
    };
    more.addEventListener('click', load);
    omoCycleHistory(panel);
    panel.append(el('h3', 'Sealed paper decisions'), el('p', 'Local SHA-256 verification'), rows, status, more);
    await load();
  }
  function coinTrace(row) {
    if (!row.coin) return null;
    const coin = row.coin;
    const trace = coin.trace ?? {};
    const override = operatorOverrideRecord(coin.operator_override);
    const details = el('details', null, 'od-coin-trace');
    const summary = ['Coin details', row.voided && 'Voided', override && 'Operator override'].filter(Boolean).join(' · ');
    details.append(el('summary', summary));
    if (row.voided) {
      const record = el('p', 'Voided ');
      record.append(clock(coin.voided_at));
      if (clean(coin.voided_by)) record.append(' · ' + clean(coin.voided_by));
      if (clean(coin.void_reason)) record.append(' · ' + clean(coin.void_reason));
      details.append(record);
    }
    if (override) details.append(override);
    if (typeof coin.mint === 'string' && coin.mint) {
      const address = el('div', null, 'od-coin-address');
      const short = coin.mint.length > 13 ? coin.mint.slice(0, 6) + '…' + coin.mint.slice(-4) : coin.mint;
      address.append(el('code', short));
      const copy = el('button', 'Copy address');
      copy.type = 'button';
      copy.addEventListener('click', async () => {
        try { await navigator.clipboard.writeText(coin.mint); copy.textContent = 'Copied'; }
        catch { copy.textContent = 'Copy unavailable'; }
      });
      address.append(copy);
      details.append(address);
    }
    for (const [label, href] of [['Open on FOMO', trace.url]]) {
      if (typeof href !== 'string') continue;
      try {
        const url = new URL(href);
        const allowed = url.origin === 'https://fomo.family' && !url.username && !url.password;
        if (!allowed) continue;
        const link = el('a', label);
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        const line = el('p');
        line.append(link);
        details.append(line);
      } catch {}
    }
    const trigger = trace.trigger;
    const part = (label, value) => Number.isFinite(value) ? value + ' ' + label : '';
    const ticket = trigger?.ticket_id ? 'Stored ticket ' + trigger.ticket_id : '';
    const reserve = part('WBNB reserve', trigger?.reserve_bnb) || part('SOL reserve', trigger?.reserve_sol);
    const cause = trigger?.kind === 'ticket' ? [ticket, reserve,
      part('% pool share', trigger.share_pct), part('buys in 5m', trigger.buys), part('sells in 5m', trigger.sells), part('s old', trigger.age_s)]
      : trigger?.kind === 'j7' ? [ticket, trigger.handle, trigger.side, amount(trigger.usd), trigger.signal_id ? 'Signal ' + trigger.signal_id : null] : [ticket];
    const exits = {tp: 'Take profit', stop: 'Stop loss', trail: 'Trailing stop', catastrophe: 'Catastrophe rail'};
    const fills = {priced_at_trigger_fetch: 'Priced at trigger quote'};
    const exit = coin.exit_reason?.startsWith('requested:') ? 'Manual: ' + coin.exit_reason.slice(10).trim()
      : exits[coin.exit_reason] ?? clean(coin.exit_reason).replaceAll('_', ' ');
    const priceBasis = fills[coin.exit_fill_kind] ?? clean(coin.exit_fill_kind).replaceAll('_', ' ');
    const entries = [['Trigger', cause.filter(Boolean).join(' · ')], ['Entry reason', trace.reason], ['Thesis', trace.thesis],
      ['Disproof', trace.disproof], ['Exit plan', trace.exit_plan],
      ['Rails', [part('% stop', trace.sl_pct), part('% target', trace.tp_pct)].filter(Boolean).join(' · ')],
      ['Exit', [exit, priceBasis].filter(Boolean).join(' · ')]];
    for (const [label, value] of entries) if (value) details.append(el('p', label + ': ' + String(value).trim()));
    return details;
  }
  function renderBookRecords(books, records, lane) {
    records.classList.add('od-desk-records');
    if (books.length === 1) {
      const book = books[0];
      records.append(el('p', 'Realized ' + (amount(book.realized) ?? 'unavailable') + ' · Unrealized ' + (amount(book.unrealized) ?? 'unavailable')));
    }
    const ordered = field => books.flatMap(book => book[field]);
    const strategies = data.mk?.strategies?.strategies;
    const backtests = data.mk?.strategies?.backtests;
    const backtestRows = backtests?.rows?.filter(row => !lane || row.lane === lane);
    const strategyNames = new Map((strategies ?? []).map(row => [row.strategy_id, row.name]));
    const opens = ordered('open').sort((a, b) => b.opened - a.opened);
    const closes = ordered('closes').sort((a, b) => b.closed - a.closed);
    const complete = books.length && books.every(book => book.known);
    const openPositions = deskTable('Open positions', complete ? 'No open paper positions.' : 'Open positions are unavailable for one or more books.',
      ['Book', 'Coin', 'Side', 'Entry', 'Now', 'P&L $', 'P&L %', 'Age', 'Trace'],
      opens, row => [({'omo-1': 'omo', 'scalp-1': 'scalp'})[row.bookId] ?? row.book, row.label, row.side, priceCell(row.entryPrice, row.priceUnit),
        priceCell(row.markPrice, row.priceUnit, row.markAt), amount(row.unrealized), returnPct(row.pct),
        positionAge(row.opened), coinTrace(row)], row => row.id, {fixedColumns: true});
    openPositions.classList.add('od-open-positions');
    records.append(
      openPositions,
      deskTable('Recent closes', complete ? 'No paper closes in the current ledger.' : 'Close history is unavailable for one or more books.',
        ['Book', 'Instrument', 'Side', 'Entry', 'Exit', 'Realized (USD)', 'Closed', 'Strategy', 'Trace'], closes,
        row => [row.book, row.voided ? row.label + ' · Voided' : row.label, row.side,
          priceCell(row.entryPrice, row.priceUnit), priceCell(row.exitPrice, row.priceUnit),
          row.voided && Number.isFinite(row.net) ? amount(row.net) + ' recorded' : amount(row.net), clock(row.closed),
          strategyNames.get(row.strategy) ?? row.strategy, coinTrace(row)], row => row.id),
      deskTable('Strategies', Array.isArray(strategies) ? 'No strategies recorded.' : 'Strategy results unavailable.',
        ['Name', 'Lane', 'Owner', 'Status', 'Backtest', 'Settled trades', 'Open trades', 'Win rate', 'Sum of net returns (% of margin)'],
        strategies?.filter(row => !row.owner || activeRoles().has(row.owner)).filter(row => !lane || row.book === lane)
          .sort((a, b) => Number(Boolean(b.owner)) - Number(Boolean(a.owner))),
        row => [row.name ?? row.strategy_id, row.book, row.owner ? seatName(row.owner) : null, row.status ?? 'Catalog',
          row.backtest_status, row.settled_n, row.open_n, row.settled_n > 0 ? returnPct(100 * row.wins / row.settled_n) : 'Unscored',
          row.settled_n > 0 ? returnPct(row.settled_sum_pct) : 'No closes'], row => row.book + ':' + row.strategy_id),
      deskTable('Backtests', backtests?.state === 'known' ? 'No backtests recorded.' : 'Backtest history unavailable.',
        ['Symbols', 'Owner', 'Holdout trades', 'Mean net return', 'Verdict', 'Equity curve'],
        backtestRows, row => [row.symbols.join(', '), seatName(row.role), row.stats.n,
          Number.isFinite(row.stats.mean_return) ? returnPct(100 * row.stats.mean_return) : null,
          row.verdict, window.OfficeBacktestCurve?.(row)], row => row.id),
    );
    limitTables(records, 'desk-records');
  }

  let operatorChat = null;
  const chatReplies = new Map();
  const chatPath = '/api/office/operator-chat';

  function askBadge(seats) {
    const count = seats.reduce((sum, seat) => sum + (operatorChat?.open_by_seat?.[seat] ?? 0), 0);
    if (!Number.isInteger(count) || count < 1) return null;
    const badge = el('a', count + (count === 1 ? ' ask' : ' asks'), 'od-ask-badge');
    badge.href = '#room=control&item=operator-chat';
    return badge;
  }

  let toolRequests = null, readingTools = false;
  async function refreshToolRequests() {
    if (active !== 'control' || readingTools) return;
    readingTools = true;
    try {
      const response = await fetch('/api/office/tool-requests', {cache: 'no-store', signal: AbortSignal.timeout(2500)});
      toolRequests = response.ok ? await response.json() : {state: 'unknown'};
    } catch {
      toolRequests = {state: 'unknown'};
    } finally {
      readingTools = false;
      if (active === 'control') render();
    }
  }
  function toolRequestsPanel() {
    const panel = el('section');
    panel.dataset.itemId = 'tools-requests';
    panel.append(el('h3', 'Tools / Requests'));
    const queue = toolRequests;
    if (queue?.state !== 'known' || !Array.isArray(queue.items)) {
      const reasons = {
        dispositions_unavailable: 'The tool status file is unavailable.',
        dispositions_invalid: 'The tool status file could not be read.',
        requests_unavailable: 'The seat request log is unavailable.',
      };
      panel.append(el('p', queue ? queue.reason?.startsWith('dispositions_invalid:') ? 'Invalid tool status for request ' + queue.reason.split(':')[1] + '.' : reasons[queue.reason] ?? 'The tool request queue is unavailable.' : 'Reading requests…'));
      return panel;
    }
    const summary = el('p', (queue.limited ? 'Latest ' : '') + queue.items.length + (queue.items.length === 1 ? ' request · updated ' : ' requests · updated '));
    summary.append(clock(queue.as_of));
    panel.append(summary);
    if (queue.dispositions === 'unavailable') panel.append(el('p', 'Status file missing. Requests appear as New until status can be read.'));
    if (!queue.items.length) return panel;
    const labels = {new: 'New', building: 'Building', shipped: 'Shipped', refused: 'Refused'};
    panel.append(el('p', 'Shipped means the approved host source landed.'));
    const table = window.OfficeDetail.table('Request queue', ['Requested', 'Seat', 'Kind', 'Request', 'State', 'Decision', 'Tool'],
      queue.items, row => {
        const request = el('div');
        request.append(el('p', clean(row.text)));
        if (row.why) request.append(el('p', 'Why: ' + clean(row.why)));
        return [clock(row.at), row.role ? seatName(row.role) : null, clean(row.kind).replaceAll('_', ' '),
          request, labels[row.state], clean(row.reason), row.state === 'shipped' && row.tool_name ? el('code', row.tool_name) : null];
      }, row => row.id);
    panel.append(table);
    return panel;
  }

  function operatorChatPanel() {
    if (!operatorChat) return null;
    const panel = el('section');
    panel.dataset.itemId = 'operator-chat';
    panel.append(el('h3', 'Operator chat'));
    if (operatorChat.status === 'unavailable') {
      panel.append(el('p', 'Operator chat unavailable.'));
      return panel;
    }
    const roles = activeRoles();
    const asks = (operatorChat.asks ?? []).filter(ask => roles.has(ask.seat));
    if (!asks.length) panel.append(el('p', 'No asks recorded.'));
    if (operatorChat.damaged_rows) panel.append(el('p', operatorChat.damaged_rows + ' unreadable rows'));
    for (const ask of [...asks].reverse()) {
      const item = el('article');
      item.append(el('h4', '#' + ask.id + ' · ' + ask.seat + ' · ' + ask.mark),
        el('p', ask.text));
      if (ask.choices?.length) item.append(el('p', 'Choices: ' + ask.choices.join(' · ')));
      if (ask.if_unanswered) item.append(el('p', 'If unanswered: ' + ask.if_unanswered));
      if (Number.isFinite(ask.deadline_at)) {
        const due = el('p', ask.status === 'deadline_passed' ? 'Deadline passed · ' : 'Due ');
        due.append(clock(ask.deadline_at));
        item.append(due);
      }
      if (ask.answer) {
        item.append(el('p', 'Answered via ' + (ask.answer.path === 'telegram' ? 'Telegram' : 'Office')),
          el('p', ask.answer.text), clock(ask.answer.at));
        chatReplies.delete(ask.id);
      } else if (ask.mark !== 'i') {
        item.append(operatorAnswerForm(ask.id));
      }
      panel.append(item);
    }
    for (const message of [...(operatorChat.messages ?? [])].reverse()) {
      const recipients = message.seats.filter(seat => roles.has(seat));
      if (!recipients.length) continue;
      const row = el('article');
      row.append(el('h4', 'Message to ' + recipients.map(seatName).join(', ')),
        el('p', message.text), clock(message.at));
      panel.append(row);
    }
    return panel;
  }

  function operatorAnswerForm(askId) {
    const form = el('form');
    const input = el('textarea');
    input.setAttribute('aria-label', 'Answer #' + askId);
    input.required = true;
    const button = el('button', 'Send answer');
    button.type = 'submit';
    const status = el('p');
    status.setAttribute('role', 'status');
    const draft = chatReplies.get(askId) ?? {text: '', busy: false};
    input.value = draft.text;
    input.disabled = button.disabled = draft.busy || Boolean(draft.done);
    status.textContent = draft.status ?? '';
    input.addEventListener('input', () => {
      if (input.value !== draft.text) draft.id = null;
      draft.text = input.value;
      chatReplies.set(askId, draft);
    });
    form.append(input, button, status);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (draft.busy || draft.done || !input.value.trim()) return;
      draft.text = input.value;
      draft.id ??= crypto.randomUUID();
      draft.busy = input.disabled = button.disabled = true;
      chatReplies.set(askId, draft);
      try {
        const response = await fetch(chatPath, {method: 'POST', credentials: 'same-origin',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ask_id: askId, client_id: draft.id, text: draft.text})});
        const result = await response.json();
        draft.done = response.ok || result.status === 'already_answered';
        draft.status = response.ok ? 'Answer saved.'
          : result.status === 'already_answered' ? 'Already answered via ' + (result.path === 'telegram' ? 'Telegram.' : 'Office.')
            : 'Answer refused.';
      } catch {
        draft.status = 'Delivery unknown. Retry to check.';
      } finally {
        draft.busy = false;
        input.disabled = button.disabled = Boolean(draft.done);
        status.textContent = draft.status;
        if (draft.done) refresh();
      }
    });
    return form;
  }

  let memesSnapshot = {}, readingMemes = false;
  const memesMirrorCards = new Map();
  async function readMemesSource(path, params) {
    try {
      const query = new URLSearchParams(params);
      const response = await fetch('/api/office/' + path + '?' + query, {cache: 'no-store', signal: AbortSignal.timeout(4500)});
      const payload = response.ok ? await response.json() : null;
      if (payload?.state !== 'known') return null;
      if (path === 'proof' && Array.isArray(payload.rows)) return {...payload, rows: payload.rows.filter(row => row.book_id === 'omo-1')};
      return payload.book_id === 'omo-1' ? payload : null;
    } catch {
      return null;
    }
  }
  async function refreshMemesDrawer() {
    if (readingMemes || active !== 'memes') return;
    readingMemes = true;
    try {
      const [cycles, book, misses, proof] = await Promise.all([
        readMemesSource('omo-cycles', {limit: 10}), readMemesSource('omo-book', {limit: 20}),
        readMemesSource('omo-misses', {limit: 20}), readMemesSource('proof', {limit: 10, book_id: 'omo-1'}),
      ]);
      memesSnapshot = {cycles, book, misses, proof};
      const ids = new Set(book?.positions?.map(row => row.order_id));
      for (const id of memesMirrorCards.keys()) if (!ids.has(id)) memesMirrorCards.delete(id);
      if (active === 'memes') renderDetail();
    } finally {
      readingMemes = false;
    }
  }
  function memesTab(title, ...children) {
    const tab = el('section');
    tab.append(el('h3', title), ...children);
    return tab;
  }
  function memesHistory(key, title, endpoint, listKey, cursorKey, queryKey, render, params, empty) {
    const snapshot = memesSnapshot[key];
    const rows = snapshot[listKey] ?? [];
    const tab = memesTab(title, ...rows.map(render));
    if (!rows.length) tab.append(el('p', empty));
    const before = snapshot[cursorKey];
    if (!Number.isSafeInteger(before) || before <= 0) return tab;
    const more = el('button', 'Load older ' + title.toLowerCase());
    more.type = 'button';
    more.addEventListener('click', async () => {
      more.disabled = true;
      const page = await readMemesSource(endpoint, {...params, [queryKey]: before});
      if (!page) {
        more.textContent = 'Retry';
        more.disabled = false;
        return;
      }
      if (memesSnapshot[key] !== snapshot) return;
      const next = Number.isSafeInteger(page[cursorKey]) && page[cursorKey] < before ? page[cursorKey] : null;
      memesSnapshot[key] = {...page, [listKey]: rows.concat(page[listKey] ?? []), [cursorKey]: next};
      if (active === 'memes') renderDetail();
    });
    tab.append(more);
    return tab;
  }
  function memesPositions(book) {
    const tab = memesTab('Positions');
    const tiles = el('div', null, 'od-position-chart-grid');
    for (const order of book.positions ?? []) {
      const row = coinPosition(order, 'omo');
      const card = openCharts.get(order.order_id);
      let mirror = memesMirrorCards.get(order.order_id);
      if (!mirror) {
        const node = el('figure', null, 'od-position-chart');
        node.dataset.memesPosition = order.order_id;
        mirror = {row, room: 'memes', tf: 300, payload: null, node};
        memesMirrorCards.set(order.order_id, mirror);
      }
      mirror.row = row;
      if (card && card.mirror !== mirror.node) {
        card.mirror = mirror.node;
        card.key = null;
      }
      positionChart(card ?? mirror);
      tiles.append(mirror.node);
      if (!card && !mirror.readAbort) readPositionChart(order.order_id, mirror);

    }
    if (tiles.childElementCount) tab.append(tiles);
    else tab.append(el('p', 'No open positions.'));
    const coin = row => window.OfficeNames.node(row.network_id, row.mint);
    tab.append(deskTable('Recent closes', 'No closed positions.',
      ['Coin', 'Closed', 'Net P&L', 'Exit'], book.closes,
      row => [coin(row), clock(row.closed_at), pnlAmount(row.net_usd), humanValue(row.exit_reason)], row => row.order_id));
    const pending = (book.orders ?? []).filter(row => row.state !== 'open' && row.state !== 'closed');
    if (pending.length) tab.append(deskTable('Other recent orders', '', ['Coin', 'Requested', 'State', 'Paper spend'], pending,
      row => [coin(row), clock(row.requested_at), humanValue(row.state), amount(row.spend_usd)], row => row.order_id));
    return tab;
  }
  function missDetail(row) {
    const facts = el('div', null, 'od-live-meta');
    for (const horizon of ['15m', '1h', '4h']) {
      const mark = row.marks?.[horizon];
      const value = mark?.state === 'known' && Number.isFinite(mark.return_pct) ? returnPct(mark.return_pct)
        : mark?.state === 'pending' ? 'Pending' : 'No price';
      facts.append(liveChip(horizon + ' ' + value, pnlTone(mark?.return_pct)));
    }
    const item = floorLine(cycleToken(row), clean(row.network), humanValue(row.decision), floorTime(row.at),
      row.missed ? liveChip('Ran >50%', 'warm') : '', clean(row.reason));
    item.append(facts);
    return item;
  }
  function memesStoryWatch(row) {
    const timer = el('span', null, 'od-live-chip');
    if (Number.isFinite(row.watch_until)) timer.dataset.watchUntil = row.watch_until;
    const item = floorLine(clean(row.title), clean(row.name), timer, floorTime(row.watch_started_at));
    for (const launch of row.launches ?? []) {
      item.append(floorLine(window.OfficeNames.node(launch.network_id, launch.mint, launch.symbol),
        humanValue(launch.match_kind), Number.isFinite(launch.latency_s) ? launch.latency_s + ' s after headline' : '', floorTime(launch.seen_at)));
    }
    return item;
  }
  function omoMemesDetail() {
    const box = el('div');
    if (memesSnapshot.cycles) box.append(memesHistory('cycles', 'Cycles', 'omo-cycles',
      'cycles', 'next_before_id', 'before_id', omoCycleDetail, {limit: 10}, 'No cycles recorded.'));
    if (memesSnapshot.book) box.append(memesPositions(memesSnapshot.book));
    if (memesSnapshot.misses) box.append(memesHistory('misses', 'Misses', 'omo-misses',
      'misses', 'next_before_id', 'before_id', missDetail, {limit: 20}, 'No misses recorded.'));
    if (memesSnapshot.proof) box.append(memesHistory('proof', 'Proof', 'proof',
      'rows', 'next_before', 'before', proofDecision, {limit: 10, book_id: 'omo-1'}, 'No sealed paper decisions.'));
    if (storyWatches) box.append(memesTab('Story watches',
      ...storyWatches.map(memesStoryWatch), ...(storyWatches.length ? [] : [el('p', 'No open story watches.')])));
    return box;
  }
  function roomContent(room, mode) {
    if (room.id === 'memes' && mode === 'detail') return omoMemesDetail();
    try {
      return room[mode](data) ?? el("div");   // a room with nothing to show returns null
    } catch (error) {
      console.error('Office room failed', room.id, error);
      return el('p', unknown);
    }
  }
  const seatHome = {head: 'decision', scout: 'memes', omo: 'memes', pm_trader: 'trading', perps_trader: 'trading',
    newsdesk: 'newsroom', researcher: 'research', coach: 'coach'};
  function taskRoom(row) {
    if (row.status !== 'working' || seatRuntime(row).state !== 'running') return seatHome[row.role];
    const tool = row.current_tool ?? '';
    if (/^(pm_|perp_|stock_|paper_|book_view|results_view|office_books)/.test(tool)) return 'trading';
    if (/^story_|^news_/.test(tool)) return 'newsroom';
    if (/^explorer_|^wallet_/.test(tool)) return 'explorer';
    if (/^review_|^lesson_|^skill_/.test(tool)) return 'coach';
    if (tool === 'browse' || tool === 'web_search') return row.role === 'newsdesk' ? 'newsroom' : 'research';
    return seatHome[row.role];
  }
  const latestFills = new Map();
  function showFill(row, station) {
    const fill = row.last_output;
    if (fill?.kind !== 'order' || !Number.isFinite(fill.at)) return;
    const previous = latestFills.get(row.role);
    latestFills.set(row.role, fill.at);
    if ((previous == null && Date.now() / 1000 - fill.at > 25) || previous >= fill.at
        || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const coin = el('span', '● Fill', 'od-fill-burst');
    coin.setAttribute('aria-hidden', 'true');
    station.append(coin);
    coin.addEventListener('animationend', () => coin.remove(), {once: true});
  }
  function figureAt(row, index, live, previous) {
    const wrap = el('div', null, 'od-game-figure');
    const unit = row.pipeline ? null : seatRuntime(row);
    const running = row.pipeline || unit.state === 'running';
    wrap.dataset.state = running ? row.status || 'idle' : 'idle';
    wrap.append(seatBadges(row));
    const target = seatTarget(row);
    if (target) wrap.append(target);
    const station = window.OfficeFloor.station(row.role, running ? data.seats?.[row.role] : null, index,
      live && running, running ? data.health?.seats?.[row.role] : null);
    if (row.role === 'omo') station.querySelector('.vo-agent').style.setProperty('--vo-color', '#c99bf5');
    const figureName = station.querySelector('.vo-agent-name');
    figureName.textContent = {head: 'Head', perps_trader: 'Perps'}[row.role] ?? seatName(row.role);
    const state = station.querySelector('.vo-agent-status');
    state.textContent = row.pipelineLabel ?? (running ? seatState(row) || 'Idle' : runtimeText(unit));
    state.setAttribute('aria-label', state.textContent);
    if (!running || row.pipeline) station.title = figureName.textContent + ' · ' + state.textContent;
    if (running && row.status === 'sleeping' && Number.isFinite(row.sleep_until)) {
      state.dataset.sleepUntil = row.sleep_until;
      state.title = state.textContent;
    }
    const hit = el('button', null, 'od-figure-hit');
    hit.type = 'button';
    hit.setAttribute('aria-label', 'Details for ' + seatName(row.role));
    hit.addEventListener('click', event => { event.stopPropagation(); if (row.pipeline) openProof(event); else showSeat(row); });
    station.append(hit);
    wrap.append(station);
    const options = row.actions ?? (running ? actionOptions(row, clean(row.thought)) : []);
    if (options.length) {
      const bubble = el('p', options[0], 'od-game-speech');
      activityLines.push([bubble, options]);
      wrap.append(bubble);
    }
    showFill(row, station);
    if (previous && !matchMedia('(prefers-reduced-motion: reduce)').matches) requestAnimationFrame(() => {
      if (!station.isConnected) return;
      const rect = station.getBoundingClientRect();
      const x = previous.left - rect.left, y = previous.top - rect.top;
      if (Math.abs(x) + Math.abs(y) < 10) return;
      station.animate([{transform: `translate(${x}px,${y}px)`, zIndex: 5},
        {transform: `translate(${x / 2}px,${y / 2 - 7}px)`, zIndex: 5}, {transform: 'translate(0,0)', zIndex: 5}],
        {duration: Math.min(760, 270 + Math.hypot(x, y) / 2), easing: 'ease-out'});
    });
    return wrap;
  }
  const floorRows = new Map();
  const humanValue = text => clean(text).replaceAll('_', ' ');
  function floorTime(at, label = '') {
    if (!Number.isFinite(at)) return '';
    const node = clock(at);
    node.dataset.floorAt = at;
    if (label) {
      node.dataset.floorAgeLabel = label + ' ';
      node.textContent = label + ' ' + node.textContent;
    }
    return node;
  }
  function displayLink(text, href) {
    const label = clean(text);
    try {
      const url = new URL(href);
      if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) {
        const link = el('a', label);
        link.href = url.href;
        link.rel = 'noopener noreferrer';
        link.target = '_blank';
        return link;
      }
    } catch {}
    return el('span', label);
  }
  function floorLine(title, ...parts) {
    const row = el('article', null, 'od-live-line');
    const heading = el('strong');
    heading.append(title);
    row.append(heading);
    const meta = el('div', null, 'od-live-meta');
    for (const part of parts) if (part != null && part !== '') meta.append(typeof part === 'string' ? el('span', part) : part);
    if (meta.childElementCount) row.append(meta);
    return row;
  }
  function floorBoard(id, title, rows, render, empty, producer) {
    const box = el('section', null, 'od-live-board');
    const reading = producer && producer.state !== 'running' ? ' · ' + runtimeText(producer) : '';
    box.append(el('h3', title + reading));
    const stream = el('div', null, 'od-live-stream');
    stream.dataset.deskBoard = id;
    stream.tabIndex = 0;
    stream.setAttribute('aria-label', title);
    if (!rows?.length) stream.append(el('p', rows == null ? title + ' unavailable' : empty));
    const ids = new Set();
    const previous = floorRows.get(id);
    for (const [key, value] of rows ?? []) {
      const row = render(value);
      if (previous && !previous.has(key)) row.classList.add('od-live-arrival');
      ids.add(key);
      stream.append(row);
    }
    floorRows.set(id, ids);
    box.append(stream);
    return box;
  }
  const keyed = (rows, key, limit = 10) => Array.isArray(rows) ? rows.slice(0, limit).map((row, i) => [row[key] ?? i, row]) : null;
  const liveChip = (label, tone) => el('span', label, 'od-live-chip' + (tone ? ' is-' + tone : ''));
  const pnlTone = n => !Number.isFinite(n) || n === 0 ? '' : n > 0 ? 'good' : 'bad';
  const pnlAmount = n => Number.isFinite(n) ? (n > 0 ? '+' : '') + amount(n) : null;
  function renderMarketStrip() {
    const board = data.mk?.board;
    const prices = ['BTC', 'ETH', 'SOL', 'HYPE'].map(symbol => {
      const quote = board?.market_strip?.[symbol];
      const quoteAge = floorTime(quote?.at);
      const change = Number.isFinite(quote?.change_1h_pct) ? returnPct(quote.change_1h_pct) + ' / 1 h' : '1 h change unavailable';
      const feed = runtime('office-markets-feed@perps', quote?.at, 90);
      return floorLine(symbol, feed.state === 'running' ? '' : liveChip(runtimeText(feed)),
        priceCell(quote?.price) ?? 'Price unavailable', liveChip(change, pnlTone(quote?.change_1h_pct)), quoteAge);
    });
    const session = board?.stock_session;
    const eastern = at => new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/New_York', weekday: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
    }).format(new Date(at * 1000));
    const reason = humanValue(session?.reason);
    prices.push(floorLine('US stocks', session?.state === 'open' ? 'Open' : session?.state === 'closed' ? 'Closed' : 'Session unavailable',
      reason, Number.isFinite(session?.next_open) ? 'Opens ' + eastern(session.next_open) : '',
      Number.isFinite(session?.next_close) ? (session.early_close ? 'Early close ' : 'Closes ') + eastern(session.next_close) : '',
      floorTime(board?.as_of)));
    marketsStrip.replaceChildren(...prices);
  }
  function scannerBoard() {
    const rows = scannerTickets ?? data.floor?.tickets;
    const byId = Array.isArray(rows) ? new Map() : null;
    for (const row of rows ?? []) {
      if (!byId.has(row.ticket_id)) byId.set(row.ticket_id, row);
    }
    return floorBoard('tickets', 'Scanner tickets', byId ? [...byId].slice(0, 16) : null, row => {
      const decision = ticketDecisions.get(row.ticket_id);
      const pass = /^(pass|passed|allow|accepted)$/i.test(row.verdict ?? '');
      const skip = /^(skip|skipped|refused|fail|failed|reject|rejected)$/i.test(row.verdict ?? '');
      const name = window.OfficeNames.text(row.network_id, row.mint, row.symbol);
      const href = row.fomo_url ?? row.link ?? row.dexscreener_url;
      const at = row.at ?? (typeof row.ts === 'string' ? Date.parse(row.ts) / 1000 : row.ts);
      return floorLine(displayLink(name, href), liveChip(row.network_id || 'Chain unavailable'),
        liveChip(pass ? 'PASS' : skip ? 'SKIP' : humanValue(row.verdict) || 'Awaiting verdict', pass ? 'good' : skip ? 'bad' : ''),
        humanValue(row.reason), amtLabel(row.liquidity_usd, 'liquidity'),
        Number.isFinite(row.pool_share_pct) ? row.pool_share_pct.toFixed(1) + '% pool share' : '',
        Number.isFinite(row.holder_count) ? row.holder_count.toLocaleString() + ' holders' : '', floorTime(row.holder_count_at, 'Holder read'),
        decision?.seat === 'omo' ? liveChip(decision.decision === 'ordered' ? 'omo ordered' : 'omo skipped',
          decision.decision === 'ordered' ? 'good' : 'bad') : '',
        decision?.seat === 'omo' ? humanValue(visibleOmoReason(decision.reason)) : '', floorTime(at, 'Ticket'));
    }, 'No scanner tickets recorded.');
  }
  function copyBoard() {
    const signals = window.OfficeLive?.state().signals?.filter(signal => signal.side === 'buy');
    return floorBoard('copy', 'Copy signals', keyed(signals, 'signal_id', 12), signal => {
      const decision = copyDecisions.get(signal.signal_id) ?? ticketDecisions.get(signal.ticket_id);
      const verdict = decision?.seat === 'omo' ? decision.decision : null;
      const tier = signal.tier ?? decision?.tier;
      return floorLine(window.OfficeNames.node(signal.network_id ?? signal.chain, signal.token, signal.symbol),
        signal.handle ?? 'Trader unavailable', tier == null ? '' : 'Tier ' + tier,
        liveChip(humanValue(signal.side) || 'Side unavailable'), amtLabel(signal.usd, 'signal'),
        verdict ? liveChip(verdict === 'ordered' ? 'omo chose copy' : 'omo skipped', verdict === 'ordered' ? 'good' : 'bad')
          : decision ? 'No omo decision recorded' : 'omo decision unavailable',
        verdict ? humanValue(visibleOmoReason(decision.reason)) : '', floorTime(signal.recv_at));
    }, 'No recent buy signals.', runtime('office-j7-listener'));
  }
  const amtLabel = (amountUsd, label) => Number.isFinite(amountUsd) ? amount(amountUsd, 0) + ' ' + label : '';
  function watchBoard() {
    const watches = storyWatches ?? data.mk?.meme_story_leads;
    const asOf = data.mk?.newsroom?.as_of ?? data.desk_now?.as_of;
    return floorBoard('watches', 'Story watches', keyed(watches, 'news_id', 5), row => {
      const at = row.watch_started_at ?? (Number.isFinite(row.age_s) && Number.isFinite(asOf) ? asOf - row.age_s : null);
      const end = row.watch_until;
      const timer = Number.isFinite(end) ? el('span', null, 'od-live-chip') : '';
      if (timer) timer.dataset.watchUntil = end;
      const matches = Array.isArray(row.launches) ? row.launches : [];
      return floorLine(displayLink(row.title, row.url), timer || 'Watch window unavailable', row.source, clean(row.name),
        ...matches.slice(0, 3).flatMap(launch => [
          liveChip(clean(launch.symbol ?? launch.name) || 'Matched launch', 'good'),
          Number.isFinite(launch.latency_s) ? Math.round(launch.latency_s / 60) + ' min after headline' : '',
          floorTime(launch.seen_at),
        ]), floorTime(at));
    }, 'No story leads in the current window.', runtime('office-story-watch'));
  }
  function ruleTileState(rule, stockSession) {
    const status = rule.state ?? rule.status;
    if (status === 'warming') {
      return rule.warm ? 'Warming ' + rule.warm.n + '/' + rule.warm.needed + ' bars' : 'Warming';
    }
    if (status === 'blocked') {
      const waiting = {
        closed_session_or_quote_unavailable: rule.lane === 'stocks' && stockSession === 'closed' ? 'Market closed' : 'Quote unavailable',
        closed_bar_stale_or_session_mismatch: 'Waiting for current bars',
        required_volume_or_session_or_funding_unavailable: 'Waiting for market data',
      };
      const reasons = Object.keys(rule.outcome ?? {});
      if (reasons.length && reasons.every(reason => Object.hasOwn(waiting, reason))) return waiting[reasons[0]];
      return reasons.length ? 'Blocked' : 'Runner status unavailable';
    }
    if (rule.lane === 'stocks' && stockSession === 'closed' && [undefined, 'unknown', 'no_trigger'].includes(status)) return 'Market closed';
    return ({no_trigger: 'No setup', fired: 'Fired', open: 'Open', closed: 'Closed', inactive: 'Inactive'})[status];
  }
  const chartTimeframes = [[60, '1m'], [300, '5m'], [900, '15m'], [3600, '1h'], [14400, '4h']];
  function positionPlot(points, rails, fills, candles = [], windowRange = {}, timeframe = 300) {
    const {marketPrice, marketPriceTitle} = window.OfficeDetail;
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 340 155');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', 'USD candles with fills and price levels');
    const shape = (tag, attrs, value) => {
      const node = document.createElementNS(svg.namespaceURI, tag);
      for (const [name, part] of Object.entries(attrs)) node.setAttribute(name, part);
      if (value !== undefined) node.textContent = value;
      svg.append(node);
      return node;
    };
    const area = {left: 8, right: 272, top: 12, bottom: 125};
    const times = [...points.map(([at]) => at), ...fills.map(fill => fill.at), ...candles.map(candle => candle.t)];
    const first = Math.min(...times), last = Math.max(...times);
    const start = Number.isFinite(windowRange.start) ? Math.min(windowRange.start, first) : first;
    const end = Number.isFinite(windowRange.end) ? Math.max(windowRange.end, last) : last;
    const values = [
      ...points.map(([, price]) => price), ...fills.map(fill => fill.price),
      ...candles.flatMap(({h, l}) => [h, l]),
      ...rails.filter(([, , kind]) => !['liquidation', 'catastrophe'].includes(kind)).map(([, price]) => price),
    ];
    const low = Math.min(...values), high = Math.max(...values);
    const spread = high - low || Math.max(Math.abs(high) * .01, Number.EPSILON);
    const min = Math.max(0, low - spread * .08);
    const max = high + spread * .08;
    const x = at => end > start ? area.left + (area.right - area.left) * (at - start) / (end - start) : 140;
    const y = price => area.bottom - (area.bottom - area.top) * (price - min) / (max - min);
    const line = (x1, x2, y1, y2, cls) => shape('line', {x1, x2, y1, y2, class: cls});
    const label = (xPos, yPos, text, attrs = {}) => shape('text', {x: xPos, y: yPos, class: 'od-candle-label', ...attrs}, text);
    const tooltip = (node, text) => {
      const title = document.createElementNS(svg.namespaceURI, 'title');
      title.textContent = text;
      node.append(title);
    };
    for (const fraction of [0, .25, .5, .75, 1]) {
      const price = min + (max - min) * fraction;
      const yy = y(price);
      line(area.left, area.right, yy, yy, 'od-candle-gridline');
      tooltip(label(area.right + 4, yy + 3, marketPrice(price)), marketPriceTitle(price));
    }
    const formatTime = new Intl.DateTimeFormat(undefined, end - start >= 86400
      ? {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}
      : {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
    for (const [fraction, anchor] of [[0, 'start'], [.5, 'middle'], [1, 'end']]) {
      const at = start + (end - start) * fraction;
      if (Number.isFinite(at)) label(x(at), 145, formatTime.format(new Date(at * 1000)), {'text-anchor': anchor});
    }
    for (const [name, price, kind] of rails) {
      const style = 'od-rail od-rail-' + kind;
      const yy = y(price);
      if (yy < area.top || yy > area.bottom) {
        const above = yy < area.top;
        const xPos = kind === 'catastrophe' ? area.left + 7 : area.left + 100;
        tooltip(label(xPos, above ? area.top + 10 : area.bottom - 4,
          (above ? '↑ ' : '↓ ') + name + ' ' + marketPrice(price), {class: 'od-candle-label od-rail-' + kind}),
        name + ' ' + marketPriceTitle(price));
      } else {
        tooltip(line(area.left, area.right, yy, yy, style), name + ' ' + marketPriceTitle(price));
        if (kind.startsWith('forecast-')) {
          label(area.left + 3, Math.max(area.top + 7, yy - 3), name, {class: 'od-candle-label od-rail-' + kind});
        }
      }
    }
    const entry = windowRange.entry ?? fills.find(fill => fill.kind === 'entry')?.at;
    if (Number.isFinite(entry)) tooltip(line(x(entry), x(entry), area.top, area.bottom, 'od-candle-entry'), 'Entry ' + formatTime.format(new Date(entry * 1000)));
    if (candles.length) {
      const width = Math.max(1, Math.min(10, (area.right - area.left) * timeframe / Math.max(timeframe, end - start) * .65));
      for (const {t, o, h, l, c} of candles) {
        const center = x(Math.max(start, Math.min(end, t + timeframe / 2)));
        const cls = c >= o ? 'od-candle-up' : 'od-candle-down';
        line(center, center, y(h), y(l), cls);
        const body = shape('rect', {x: center - width / 2, y: y(Math.max(o, c)), width,
          height: Math.max(1, Math.abs(y(o) - y(c))), class: cls});
        tooltip(body, [formatTime.format(new Date(t * 1000)), 'O ' + marketPriceTitle(o), 'H ' + marketPriceTitle(h),
          'L ' + marketPriceTitle(l), 'C ' + marketPriceTitle(c)].join(' · '));
      }
    } else if (points.length === 1) {
      tooltip(shape('circle', {cx: x(points[0][0]), cy: y(points[0][1]), r: 3, class: 'od-series-price'}), marketPriceTitle(points[0][1]));
    } else if (points.length > 1) {
      shape('polyline', {points: points.map(([at, price]) => x(at).toFixed(2) + ',' + y(price).toFixed(2)).join(' '), class: 'od-series-price'});
    }
    for (const fill of fills) {
      const marker = shape('circle', {cx: x(fill.at), cy: y(fill.price), r: 3.5, class: 'od-series-fill'});
      tooltip(marker, fill.kind + ' fill at ' + marketPriceTitle(fill.price) + (fill.reason ? ' (' + fill.reason + ')' : ''));
    }
    return svg;
  }
  function heldDuration(seconds) {
    const minutes = Math.max(0, Math.floor(seconds / 60));
    return minutes < 1 ? '<1 min' : minutes < 60 ? minutes + ' min' : Math.floor(minutes / 60) + 'h ' + minutes % 60 + 'm';
  }
  const heldLabel = seconds => 'Held ' + heldDuration(seconds);
  function forecastTimeLeft(end, now) {
    if (!Number.isFinite(end)) return 'Time left unavailable';
    return end > now ? heldDuration(end - now) + ' left' : 'Horizon elapsed';
  }
  function positionChart(card) {
    const {row, payload} = card;
    const forecast = payload?.forecast;
    const candles = cycleRows(payload?.candles).filter(candle => ['t', 'o', 'h', 'l', 'c'].every(key => Number.isFinite(candle[key])));
    const points = (payload?.points ?? []).filter(point => Array.isArray(point)
      && Number.isFinite(point[0]) && Number.isFinite(point[1]));
    const rails = [
      ['Entry', payload?.levels?.entry ?? row.entryPrice, 'entry'],
      ['Stop', payload?.levels?.stop ?? row.stopPrice, 'stop'],
      ['Target', payload?.levels?.target ?? row.targetPrice, 'target'],
      ['Catastrophe', payload?.levels?.catastrophe, 'catastrophe'],
      ['Liquidation', payload?.levels?.liquidation ?? row.liquidationPrice, 'liquidation'],
      ['Forecast target', forecast?.target_price_usd, 'forecast-target'],
      ['Forecast stop', forecast?.stop_price_usd, 'forecast-stop'],
    ].filter(([, price]) => Number.isFinite(price) && price > 0);
    const fills = (payload?.fills ?? []).filter(fill => Number.isFinite(fill.at) && Number.isFinite(fill.price));
    if (!fills.length && Number.isFinite(row.opened) && Number.isFinite(row.entryPrice)) {
      fills.push({at: row.opened, price: row.entryPrice, kind: 'Entry'});
    }
    const net = payload ? payload.pnl?.usd : row.unrealized;
    const pct = payload ? payload.pnl?.pct : row.pct;
    const markAt = payload?.mark?.at ?? points.at(-1)?.[0] ?? row.markAt;
    const markPrice = payload?.mark?.price ?? points.at(-1)?.[1];
    const unpricedAt = payload?.mark?.last_unpriced_at;
    const status = card.failed ? (card.payload ? 'Last available series' : 'Price history unavailable')
      : candles.length || points.length ? '' : payload ? 'No price marks since entry' : 'Loading price history…';
    const windowRange = payload?.window ?? {};
    const preEntry = payload?.pre_entry?.state === 'unavailable' ? 'No data before the fill.' : '';
    const heldStopped = payload?.status === 'closed' && Number.isFinite(payload.held_s) ? payload.held_s : null;
    const key = JSON.stringify([points, candles, rails, fills, forecast, windowRange, card.tf, net, pct, markAt, markPrice, unpricedAt, status, heldStopped, preEntry, row.label, row.side, row.book, row.opened]);
    if (key === card.key) return;
    card.key = key;
    const caption = el('figcaption', row.label);
    const meta = el('div', null, 'od-live-meta');
    const duration = heldStopped ?? (Number.isFinite(row.opened) ? Date.now() / 1000 - row.opened : null);
    const held = el('time', duration === null ? 'Open time unavailable' : heldLabel(duration));
    if (heldStopped === null && duration !== null) held.dataset.heldSince = row.opened;
    meta.append(el('span', [row.book, row.side].filter(Boolean).join(' · ')),
      liveChip([pnlAmount(net), returnPct(pct)].filter(Boolean).join(' · ') || 'P&L unavailable', pnlTone(net)),
      held, floorTime(markAt, 'Mark'));
    if (Number.isFinite(pct)) {
      const bar = el('meter', null, 'od-live-meter is-' + pnlTone(pct));
      bar.max = 25;
      bar.value = Math.min(25, Math.abs(pct));
      bar.setAttribute('aria-label', 'Absolute unrealized return, percent, scaled to 25');
      meta.append(bar);
    }
    if (Number.isFinite(markPrice)) {
      const mark = el('span');
      mark.append('Mark ', priceCell(markPrice));
      meta.append(mark);
    }
    if (Number.isFinite(unpricedAt) && (!Number.isFinite(markAt) || unpricedAt > markAt)) {
      meta.append(floorTime(unpricedAt, 'Unpriced update'));
    }
    const legend = el('div', null, 'od-position-legend');
    for (const [label, price, kind] of rails) {
      const estimated = kind.startsWith('forecast-')
        ? kind === 'forecast-target' && forecast?.target_price_basis === 'entry_market_cap_ratio'
        : payload?.kind === 'paper' && kind !== 'entry';
      const item = el('span', null, 'od-rail-key od-rail-' + kind);
      item.append(label + (estimated ? ' ≈' : ' '), priceCell(price));
      legend.append(item);
    }
    if (forecast?.state === 'known') {
      if (Number.isFinite(forecast.target_mcap_usd)) {
        legend.append(el('span', 'Forecast target ' + amount(forecast.target_mcap_usd, 0) + ' market cap', 'od-rail-forecast-target'));
      }
      const measuredAt = heldStopped === null ? Date.now() / 1000 : windowRange.end;
      const remaining = el('time', forecastTimeLeft(forecast.horizon_ends_at, measuredAt));
      if (heldStopped === null && Number.isFinite(forecast.horizon_ends_at)) remaining.dataset.forecastUntil = forecast.horizon_ends_at;
      meta.append(el('span', 'Horizon ' + heldDuration(forecast.horizon_min * 60)), remaining);
    } else if (forecast) {
      meta.append(el('span', forecast.state === 'missing' ? 'No target set' : 'Forecast unavailable'));
    }
    if (fills.length) legend.append(el('span', '● Fill', 'od-fill-key'));
    const group = el('div', null, 'od-chart-timeframes');
    group.setAttribute('role', 'group');
    group.setAttribute('aria-label', 'Candle timeframe');
    for (const [seconds, name] of chartTimeframes) {
      const button = el('button', name);
      button.type = 'button';
      button.dataset.timeframe = seconds;
      button.setAttribute('aria-pressed', String(seconds === (card.tf ?? 300)));
      group.append(button);
    }
    const contents = [caption, meta, group];
    if (candles.length || points.length || fills.length) contents.push(positionPlot(points, rails, fills, candles, windowRange, payload?.tf_s ?? card.tf ?? 300));
    if (status) contents.push(el('p', status, 'od-position-status'));
    if (preEntry) contents.push(el('p', preEntry, 'od-position-status'));
    if (legend.childElementCount) contents.push(legend);
    for (const node of [card.node, card.mirror].filter(Boolean)) {
      const focus = node.contains(document.activeElement) ? document.activeElement.dataset.timeframe : null;
      node.replaceChildren(...contents.map(part => part.cloneNode(true)));
      for (const control of node.querySelectorAll('[data-timeframe]')) control.addEventListener('click', () => {
        const seconds = Number(control.dataset.timeframe);
        if (seconds === (card.tf ?? 300)) return;
        card.tf = seconds;
        card.payload = null;
        card.failed = false;
        positionChart(card);
        readPositionChart(row.id, card);
      });
      if (focus) node.querySelector(`[data-timeframe="${CSS.escape(focus)}"]`)?.focus({preventScroll: true});
    }
  }

  const openCharts = new Map();
  let fetchingCharts = false;
  function syncOpenCharts(books) {
    const active = new Set();
    for (const book of books) {
      if (!book.lane && book.role !== 'omo') continue;
      const room = book.role === 'omo' ? 'memes' : 'trading';
      for (const row of book.open) {
        if (typeof row.id !== 'string' || !row.id) continue;
        active.add(row.id);
        const card = openCharts.get(row.id) ?? {node: el('figure', null, 'od-position-chart')};
        card.node.dataset.position = row.id;
        card.row = row;
        card.room = room;
        openCharts.set(row.id, card);
        positionChart(card);
      }
    }
    for (const id of openCharts.keys()) if (!active.has(id)) openCharts.delete(id);
  }
  function positionCharts(room) {
    const cards = [...openCharts.values()].filter(card => card.room === room);
    if (!cards.length) return null;
    const section = el('section', null, 'od-position-charts');
    const tiles = el('div', null, 'od-position-chart-grid');
    tiles.append(...cards.map(card => card.node));
    section.append(el('h3', 'Open position charts'), tiles);
    return section;
  }
  async function readPositionChart(id, card) {
    card.readAbort?.abort();
    const abort = new AbortController();
    card.readAbort = abort;
    try {
      const query = new URLSearchParams({pos_id: id, tf: card.tf ?? 300});
      const signal = AbortSignal.any([abort.signal, AbortSignal.timeout(3500)]);
      const response = await fetch('/api/office/position_series?' + query, {cache: 'no-store', signal});
      const payload = response.ok ? await response.json() : null;
      if (!['known', 'partial'].includes(payload?.state) || !Array.isArray(payload.points)) throw new Error('Series unavailable');
      if (abort.signal.aborted) return;
      card.payload = payload;
      card.failed = false;
    } catch {
      if (abort.signal.aborted) return;
      card.failed = true;
    }
    positionChart(card);
  }
  async function refreshPositionCharts() {
    if (fetchingCharts || document.hidden) return;
    const due = [...openCharts];
    if (active === 'memes') {
      for (const [id, chart] of memesMirrorCards) if (!openCharts.has(id) && chart.node.isConnected) due.push([id, chart]);
    }
    if (!due.length) return;
    fetchingCharts = true;
    try {
      for (let start = 0; start < due.length; start += 4) {
        await Promise.all(due.slice(start, start + 4).map(([id, card]) =>
          openCharts.get(id) === card || card.node.isConnected ? readPositionChart(id, card) : null));
      }
    } finally {
      fetchingCharts = false;
    }
  }
  function tradeBoards() {
    const books = paperBooks();
    const opens = books.flatMap(book => book.open).sort((a, b) => b.opened - a.opened);
    const closes = books.flatMap(book => book.closes).sort((a, b) => b.closed - a.closed);
    const ruleBooks = new Set(['perps-rules', 'stocks-rules']);
    const market = data.mk?.board;
    const strategies = market?.rules ?? data.mk?.strategies?.strategies?.filter(row => row.owner === 'rules');
    return [
      floorBoard('rules', 'Rule runner', keyed(strategies, 'strategy_id', 50), rule => {
        const position = opens.find(row => ruleBooks.has(row.bookId) && row.strategy === rule.strategy_id);
        const close = closes.find(row => ruleBooks.has(row.bookId) && row.strategy === rule.strategy_id);
        const runner = runtime('office-markets-feed@rules', rule.as_of, 90);
        const recorded = position ? 'Open' : ruleTileState(rule, market?.stock_session?.state) ?? (close ? 'Closed' : 'Awaiting runner status');
        const state = runner.state === 'running' ? recorded : runtimeText(runner);
        const net = position?.unrealized ?? (recorded === 'Closed' ? close?.net ?? rule.last_close?.pnl_usd : null);
        const gross = rule.position?.unrealized_usd;
        const tone = ({stopped: 'bad', stale: 'warm'})[runner.state] || (runner.state === 'running'
          && (pnlTone(net ?? gross) || (state.startsWith('Warming') ? 'warm' : ({Fired: 'good', Blocked: 'bad', Open: 'open'})[state])));
        const closedAt = recorded !== 'Closed' ? rule.last_close?.at ?? close?.closed : null;
        return floorLine(humanValue(rule.name ?? rule.strategy_id), liveChip(state, tone),
          runner.state !== 'running' && recorded === 'Open' ? 'Recorded open position' : '',
          rule.side, Number.isFinite(rule.tf_s) ? rule.tf_s / 60 + ' min bars' : '',
          pnlAmount(net) ?? (Number.isFinite(gross) ? pnlAmount(gross) + ' gross' : ''),
          floorTime(position?.markAt ?? rule.position?.mark_at ?? (recorded === 'Closed' ? rule.last_close?.at ?? close?.closed : rule.as_of)),
          Number.isFinite(closedAt) ? liveChip('Last close ' + (pnlAmount(rule.last_close?.pnl_usd ?? close?.net) ?? 'Unpriced'),
            pnlTone(rule.last_close?.pnl_usd ?? close?.net)) : '', floorTime(closedAt));
      }, 'No rule runtime observations yet.', strategies?.length ? null : runtime('office-markets-feed@rules')),
      floorBoard('closes', 'Recent closes', keyed(closes.length || books.every(b => b.known) ? closes : null, 'id'), row =>
        floorLine(row.label, row.book, row.voided ? liveChip('Voided') : liveChip(pnlAmount(row.net) ?? 'Unpriced', pnlTone(row.net)),
          floorTime(row.closed)), 'No recent paper closes.'),
    ];
  }
  function liveRoomBoards(room) {
    const box = el('div', null, 'od-live-boards');
    if (room === 'memes') box.append(scannerBoard(), copyBoard(), watchBoard());
    else if (room === 'trading') box.append(...tradeBoards());
    else if (room === 'newsroom') box.append(floorBoard('wire', 'Latest headlines', keyed(window.OfficeLive?.liveHeadlines(data.mk?.newsroom?.wire), 'news_id', 7), row =>
      floorLine(displayLink(row.title, row.url), row.source, ...window.OfficeLive.headlineTags(row).map(tag => liveChip(tag)),
        floorTime(row.published ?? row.fetched_at)), 'No headlines routed to live rooms.',
      window.OfficeLive?.feedRuntime(data, 'news') ?? runtime('office-markets-feed@news')));
    else if (room === 'research') box.append(
      floorBoard('video', 'Video Lab rules', keyed(data.mk?.lab?.rules, 'rule_id', 3), row =>
        floorLine(displayLink(row.title ?? row.rule_text, row.source_url), row.instrument,
          row.status === 'testing' ? 'Awaiting replay' : humanValue(row.status),
          clean(row.replay?.reason), floorTime(row.at)), 'No video rules recorded.'),
      floorBoard('backtests', 'Backtests', keyed(data.mk?.strategies?.backtests?.rows, 'id', 4), row =>
        floorLine(data.mk?.lab?.rules?.find(rule => rule.rule_id === row.rule_id)?.title || row.symbols?.join(', ') || 'Backtest',
          liveChip(row.verdict === 'Holdout coverage is incomplete.' ? 'Incomplete coverage'
            : row.verdict?.startsWith('Holdout met') ? 'Holdout passed'
            : row.verdict?.startsWith('Holdout needs') ? 'Holdout criteria unmet' : humanValue(row.verdict) || 'Verdict unavailable'),
          Number.isInteger(row.stats?.n) ? row.stats.n + ' holdout trades' : '',
          Number.isFinite(row.stats?.mean_return) ? returnPct(100 * row.stats.mean_return) + ' mean net return' : '',
          row.stats?.n === 0 ? '' : window.OfficeBacktestCurve?.(row), floorTime(row.at)), 'No backtests recorded.'));
    else if (room === 'coach') box.append(floorBoard('lesson', 'Latest lesson', keyed(data.mk?.coach?.lessons, 'id', 1), row =>
      floorLine(clean(row.lesson ?? row.change), floorTime(row.at)), 'No lesson recorded.'));
    else if (room === 'decision') {
      const seats = (data.desk_now?.seats ?? []).filter(row => row.assignment?.target);
      box.append(floorBoard('targets', 'Today’s targets', keyed(seats, 'role'), row => {
        const target = row.assignment.target;
        return floorLine(seatName(row.role), seatTarget(row) ?? [target.count, clean(target.what)].join(' '),
          clean(target.due), floorTime(target.at));
      }, 'Head has recorded no targets today.'));
    } else return null;
    return box;
  }
  document.addEventListener('office:copy-signals', () => {
    const stream = grid.querySelector('[data-desk-board="copy"]');
    const board = stream?.parentElement;
    if (!board) return;
    const next = copyBoard();
    board.replaceWith(next);
    next.querySelector('.od-live-stream').scrollTop = stream.scrollTop;
  });
  function renderGrid() {
    const focused = document.activeElement?.dataset.room;
    const focusedBoard = document.activeElement?.dataset.deskBoard;
    const focusedSeat = document.activeElement?.classList.contains('od-figure-hit')
      ? document.activeElement.closest('[data-station]')?.dataset.station : null;
    const lag = Date.now() / 1000 - data.desk?.heartbeat_at;
    const live = !failed && data.desk?.state === 'running' && lag >= 0 && lag <= 900;
    const previous = new Map([...grid.querySelectorAll('[data-station]')].map(node => [node.dataset.station, node.getBoundingClientRect()]));
    const order = {trading: 0, memes: 1, newsroom: 2, research: 3, decision: 4, coach: 5};
    const stage = [...rooms.values()].filter(room => room.id !== 'control' && hasRoom(room))
      .sort((a, b) => (order[a.id] ?? 6) - (order[b.id] ?? 6) || a.order - b.order);
    const boardScrolls = new Map([...grid.querySelectorAll('[data-desk-board]')].map(node => [node.dataset.deskBoard, node.scrollTop]));
    const locations = new Map(stage.map(room => [room.id, []]));
    for (const row of data.desk_now?.seats ?? []) {
      const choices = [taskRoom(row), seatHome[row.role], ...stage.filter(room => room.seats.includes(row.role)).map(room => room.id), ...locations.keys()];
      const room = choices.find(id => id !== 'newsroom' && locations.has(id) && locations.get(id).length < 2);
      if (room) locations.get(room).push(row);
    }
    activityLines = [];

    const merged = new Map([['explorer', 'research']]
      .filter(([room, parent]) => locations.has(room) && !locations.get(room).length && locations.has(parent)));
    const visible = stage.filter(room => !merged.has(room.id));
    syncOpenCharts(paperBooks());
    grid.replaceChildren(...visible.map(room => {
      const tile = el('article', null, 'od-tile od-floor-room');
      tile.dataset.tile = room.id;
      if (changedRooms.has(room.id)) tile.classList.add('od-new-event');
      const button = el('button', room.title, 'od-room-open');
      button.type = 'button';
      button.dataset.room = room.id;
      button.addEventListener('click', () => open(room.id, button));
      const boards = liveRoomBoards(room.id) ?? window.OfficeFloor.boards(room.id, data);
      const panels = boards.classList.contains('vo-board-wall') ? [...boards.children] : [];
      for (const panel of panels) {
        for (const line of panel.querySelectorAll('.vo-board-lines p')) {
          const text = line.textContent.trim();
          if (/^(nothing recorded yet|unknown)$/i.test(text)) line.remove();
          else {
            line.textContent = text.replace(/(?:^|\s+)\S*…(?=\s|$)/g, '').trim();
            if (!line.textContent) line.remove();
          }
        }
      }
      const populated = panels.filter(panel => panel.querySelector('.od-figure, .vo-board-lines p'));
      const selected = populated[0];
      if (panels.length) boards.replaceChildren(...(selected ? [selected] : []));
      const stations = el('div', null, 'od-floor-stations');
      const everyone = locations.get(room.id);
      stations.style.setProperty('--ol-cols', String(Math.max(everyone.length, 1)));
      for (const [index, row] of everyone.entries()) stations.append(figureAt(row, index, live, previous.get(row.role)));
      if (room.id === 'memes' && hasOmoDesk() && !activeRoles().has('omo')) stations.dataset.omoPipeline = '';
      if (room.id === 'situation') {
        const map = roomContent(room, 'summary');
        const board = el('div', null, 'od-floor-board vo-situation-wall');
        board.append(map);
        tile.append(button, board);
      } else {
        tile.append(button, boards);
        const charts = positionCharts(room.id);
        if (charts) tile.append(charts);
        if (room.id === 'memes' && hasOmoDesk()) tile.append(omoTheater);
        tile.append(stations);
      }
      for (const [id, parent] of merged) {
        if (parent !== room.id) continue;
        const link = el('button', rooms.get(id).title, 'od-merged-room');
        link.type = 'button';
        link.dataset.room = id;
        link.addEventListener('click', () => open(id, link));
        tile.append(link);
      }
      const roomBadge = room.id === 'newsroom' ? null : askBadge(room.seats ?? []);
      if (roomBadge) tile.append(roomBadge);
      tile.addEventListener('click', event => {
        if (!event.target.closest('a, button, input, select, textarea, summary')) open(room.id, button);
      });
      return tile;
    }));
    paintPipelineFigure();
    for (const node of grid.querySelectorAll('[data-desk-board]')) node.scrollTop = boardScrolls.get(node.dataset.deskBoard) ?? 0;
    fitActions();
    tickGameClock();
    window.OfficeFloor.fitBoards(grid);
    if (live && incoming.size) {
      const fresh = data.activity.filter(event => canOpen(event.room) && (!event.seat || activeRoles().has(event.seat)) && incoming.has(eventKey(event)));
      const replay = [...['story', 'mail', 'tool'].flatMap(kind => fresh.filter(event => event.kind === kind).slice(0, 1)),
        ...fresh.filter(event => !['story', 'mail', 'tool'].includes(event.kind)).slice(0, 2)];
      if (fresh.some(event => event.kind === 'story') && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
        const newsroom = grid.querySelector('[data-tile="newsroom"]');
        const card = el('span', 'New story', 'od-story-drop');
        if (newsroom) {
          newsroom.append(card);
          card.addEventListener('animationend', () => card.remove(), {once: true});
        }
      }
      window.OfficeFloor.replay(grid, replay.map(event => event.kind === 'tool' && event.seat
        ? {...event, room: [...locations].find(([, rows]) => rows.some(row => row.role === event.seat))?.[0] ?? event.room, title: toolLabel(clean(event.title) || 'tool')} : event));
    }
    if (focusedSeat) grid.querySelector(`[data-station="${CSS.escape(focusedSeat)}"] .od-figure-hit`)?.focus({preventScroll: true});
    if (focused) grid.querySelector(`[data-room="${CSS.escape(focused)}"]`)?.focus({preventScroll: true});
    if (focusedBoard) grid.querySelector(`[data-desk-board="${CSS.escape(focusedBoard)}"]`)?.focus({preventScroll: true});
  }
  const feedLabels = {story: 'Story', j7: 'J7', mail: 'Mail'};
  function renderFeed() {
    const scroll = feed.scrollTop;
    feed.replaceChildren();
    const events = Array.isArray(data.activity) ? [...data.activity].filter(e => canOpen(e.room) && (!e.seat || activeRoles().has(e.seat))).sort((a, b) => b.at - a.at).slice(0, 50) : [];
    if (!events.length) feed.append(el('p', Array.isArray(data.activity) ? 'No recorded events' : unknown));
    const rows = [];
    for (const event of events) {
      const label = feedLabels[event.kind] ?? value(event.type ?? event.kind).replaceAll('_', ' ');
      const item = el('button', null, 'od-feed-item');
      item.type = 'button';
      if (incoming.has(eventKey(event))) item.classList.add('od-new-feed');
      item.hidden = rows.length >= 10;
      const meta = el('span', null, 'od-feed-meta');
      meta.append(el('strong', label, `od-feed-type type-${label.toLowerCase()}`), clock(event.at));
      item.append(meta, el('span', window.OfficeNames.scrub(value(event.title))));
      item.addEventListener('click', () => open(event.room, item, event.item_id));
      rows.push(item);
      feed.append(item);
    }
    if (rows.length > 10) showMore(feed, rows);
    feed.scrollTop = scroll;
  }
  const chosenTab = new Map(), expandedTables = new Map();
  const rowLimit = 10;
  function showMore(container, rows, reveal = rowLimit, onChange = () => {}) {
    const more = el('button', null, 'od-show-all');
    more.type = 'button';
    function update() {
      rows.forEach((row, index) => { row.hidden = index >= reveal; });
      more.hidden = reveal >= rows.length;
      more.textContent = 'Show more (' + Math.min(rowLimit, Math.max(0, rows.length - reveal)) + ')';
    }
    more.addEventListener('click', () => { reveal += rowLimit; onChange(reveal); update(); });
    container.append(more);
    update();
  }
  function limitTables(panel, key, roomKey = key) {
    const labelledTables = new Map();
    for (const [index, table] of [...panel.querySelectorAll('table')].entries()) {
      const rows = [...table.tBodies].flatMap(body => [...body.rows]);
      const id = key + '|' + index;
      const wrap = el('div', null, 'od-table-wrap');
      const label = table.closest('section')?.querySelector(':scope > h3')?.textContent
        ?? table.tHead?.textContent ?? '';
      const occurrence = labelledTables.get(label) ?? 0;
      labelledTables.set(label, occurrence + 1);
      wrap.dataset.tableScrollKey = JSON.stringify([roomKey, label, occurrence]);
      wrap.tabIndex = 0;
      wrap.setAttribute('role', 'region');
      wrap.setAttribute('aria-label', 'Scrollable table');
      table.replaceWith(wrap);
      wrap.append(table);
      if (rows.length <= rowLimit) continue;
      showMore(wrap, rows, expandedTables.get(id) ?? rowLimit, count => expandedTables.set(id, count));
    }
  }
  const diagnostic = /^(tools used|pages read|activity|timed jobs|universe|pipeline state|wakes|services|book events|feeds?|markets feeds health|news sources|halts and retirements)\b/i;
  function renderDetail() {
    const room = rooms.get(active);
    const view = detail.querySelector('.od-detail-scroll');
    const offsets = new Map([...view.querySelectorAll('[data-table-scroll-key]')]
      .map(wrap => [wrap.dataset.tableScrollKey, wrap.scrollLeft]));
    const restoreTableScroll = () => {
      for (const wrap of view.querySelectorAll('[data-table-scroll-key]')) {
        wrap.scrollLeft = offsets.get(wrap.dataset.tableScrollKey) ?? 0;
      }
    };
    const showDiagnostics = view.querySelector('.od-room-diagnostics')?.open;
    const content = roomContent(room, 'detail');
    if (active === 'control') {
      content.prepend(toolRequestsPanel());
      const chat = operatorChatPanel();
      if (chat) content.append(chat);
    }
    const sections = [...content.children].filter(node => node.tagName === 'SECTION' && node.querySelector(':scope > h3'));
    const body = el('div', null, 'od-room-body');
    view.replaceChildren(body);
    const rest = [...content.children].filter(node => !sections.includes(node) && node.textContent.trim());
    const diagnostics = sections.filter(node => diagnostic.test(node.querySelector(':scope > h3').textContent));
    if (diagnostics.length) {
      const more = el('details', null, 'od-room-diagnostics');
      more.open = showDiagnostics ?? false;
      more.append(el('summary', 'Diagnostics'), ...diagnostics);
      body.after(more);
      limitTables(more, room.id + '|diagnostics', room.id);
      for (const node of diagnostics) sections.splice(sections.indexOf(node), 1);
    }
    if (sections.length < 2) {
      const panel = el('div', null, 'od-room-panel');
      panel.append(content);
      limitTables(panel, room.id);
      body.append(panel);
      restoreTableScroll();
      return;
    }
    const tabs = el('div', null, 'od-tabs'), panel = el('div', null, 'od-room-panel');
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', 'Inside ' + room.title);
    panel.setAttribute('role', 'tabpanel');
    panel.id = 'od-room-panel';
    const names = sections.map(node => node.querySelector(':scope > h3').textContent);
    const item = new URLSearchParams(location.hash.slice(1)).get('item');
    const linked = item != null && !chosenTab.has(room.id) ? sections.findIndex(node => node.dataset.itemId === item || [...node.querySelectorAll('[data-item-id]')].some(n => n.dataset.itemId === item)) : -1;
    const selected = Math.max(0, linked >= 0 ? linked : names.indexOf(chosenTab.get(room.id)));
    if (linked >= 0) chosenTab.set(room.id, names[linked]);
    const choose = index => {
      chosenTab.set(room.id, names[index]);
      renderDetail();
      detail.querySelectorAll('.od-tabs [role="tab"]')[index]?.focus({preventScroll: true});
    };
    names.forEach((name, index) => {
      const tab = el('button', name);
      tab.type = 'button';
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-selected', String(index === selected));
      tab.setAttribute('aria-controls', 'od-room-panel');
      tab.tabIndex = index === selected ? 0 : -1;
      tab.addEventListener('click', () => choose(index));
      tab.addEventListener('keydown', event => {
        const step = {ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1}[event.key];
        if (step) { event.preventDefault(); choose((index + step + names.length) % names.length); }
      });
      tabs.append(tab);
    });
    const shown = el('div', null, 'od-room-section');
    shown.append(sections[selected]);
    panel.append(shown);
    limitTables(panel, room.id + '|' + names[selected], room.id);
    if (rest.length && selected === 0) panel.append(...rest);
    if (names.length > 8) body.classList.add('od-side-index');
    body.append(tabs, panel);
    restoreTableScroll();
  }
  function open(id, trigger, itemId, syncHash = true) {
    if (!canOpen(id)) return;
    opener = trigger;
    if (syncHash) {
      const params = new URLSearchParams({room: id});
      if (itemId != null) params.set('item', itemId);
      history.pushState(null, '', '#' + params);
    }
    active = id;
    const back = el('button', 'Close');
    back.type = 'button';
    back.addEventListener('click', () => close());
    const bar = el('div', null, 'od-detail-bar');
    bar.append(back, el('h2', rooms.get(id).title));
    chosenTab.delete(id);
    detail.replaceChildren(bar, el('div', null, 'od-detail-scroll'));
    renderDetail();
    if (!detail.open) detail.showModal();
    back.focus({preventScroll: true});
    if (id === 'control') refreshToolRequests();
    if (id === 'memes') refreshMemesDrawer();
    if (itemId != null) {
      const target = [...detail.querySelectorAll('[data-item-id]')].find(node => node.dataset.itemId === String(itemId));
      target?.scrollIntoView({block: 'nearest'});
    }
  }
  function close(syncHash = true) {
    if (!active) return;
    if (syncHash) history.pushState(null, '', location.pathname + location.search);
    const id = active;
    active = null;
    detail.close();
    (opener?.isConnected ? opener : grid.querySelector(`[data-room="${CSS.escape(id)}"]`))?.focus({preventScroll: true});
    opener = null;
  }
  function followHash() {
    const params = new URLSearchParams(location.hash.slice(1));
    const room = params.get('room');
    if (canOpen(room)) open(room, null, params.get('item'), false);
    else close(false);
  }
  function render() {
    renderHeader();
    renderPnl();
    renderMarketStrip();
    renderGrid();
    renderFeed();
    if (active && !canOpen(active)) close(false);
    if (active) {
      const view = detail.querySelector('.od-detail-scroll');
      const scroll = view.scrollTop;
      const selection = document.activeElement;
      if (!view.contains(selection) || selection.closest('.od-tabs')) {
        const tabFocus = selection.closest?.('.od-tabs') ? true : false;
        const pageScroll = window.scrollY;
        renderDetail();
        view.scrollTop = scroll;
        window.scrollTo(0, pageScroll);
        if (tabFocus) detail.querySelector('.od-tabs [aria-selected="true"]')?.focus({preventScroll: true});
        const item = new URLSearchParams(location.hash.slice(1)).get('item');
        if (item != null && scroll === 0) {
          [...view.querySelectorAll('[data-item-id]')].find(node => node.dataset.itemId === item)?.scrollIntoView({block: 'nearest'});
        }
      }
    }
  }
  async function adaptDesk(response) {
    const raw = await response.json();
    if (Array.isArray(raw.desk_now?.seats)) {
      raw.desk_now.seats = raw.desk_now.seats.filter(row => row.role !== 'newsdesk');
    }
    return window.OfficeAdapter.adapt(raw);
  }
  async function refreshCoinDecisions() {
    try {
      const response = await fetch('/api/office/decisions', {cache: 'no-store', signal: AbortSignal.timeout(2000)});
      const snapshot = response.ok ? await response.json() : null;
      scannerTickets = snapshot?.tickets?.state === 'known' && Array.isArray(snapshot.tickets.rows) ? snapshot.tickets.rows : null;
      storyWatches = snapshot?.stories?.state === 'known' && Array.isArray(snapshot.stories.rows) ? snapshot.stories.rows : null;
      ticketDecisions = new Map((snapshot?.decisions?.rows ?? []).map(row => [row.ticket_id, row]));
      copyDecisions = new Map((snapshot?.copy?.rows ?? []).map(row =>
        [row.signal_id, {...ticketDecisions.get(row.ticket_id), ...row, decision: row.decision ?? ticketDecisions.get(row.ticket_id)?.decision}]));
    } catch {
      scannerTickets = null;
      storyWatches = null;
      ticketDecisions = new Map();
      copyDecisions = new Map();
    }
  }
  async function refresh() {
    if (busy) return;
    busy = true;
    const firstRead = !seen;
    try {
      const response = await fetch('/api/office/newsroom', {cache: 'no-store'});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      [data] = await Promise.all([adaptDesk(response), refreshCoinDecisions()]);
      for (const room of rooms.values()) room.seats = data.rooms?.[room.id] ?? [];
      try {
        const privateResponse = await fetch(chatPath, {cache: 'no-store', credentials: 'same-origin',
          signal: AbortSignal.timeout(2500)});
        operatorChat = privateResponse.ok ? await privateResponse.json()
          : privateResponse.status >= 500 ? {status: 'unavailable'} : null;
      } catch {
        operatorChat = null;
      }
      const events = Array.isArray(data.activity) ? data.activity : [];
      incoming = new Set();
      changedRooms = new Set();
      if (seen) {
        for (const event of events) {
          const key = eventKey(event);
          if (seen.has(key)) continue;
          incoming.add(key);
          changedRooms.add(event.room);
        }
      } else {
        incoming = new Set(events.slice(0, 5).map(eventKey));
      }
      seen = new Set(events.map(eventKey));
      failed = false;
    } catch {
      failed = true;
    } finally {
      busy = false;
      render();
      refreshLatestProof();
      refreshOmoCycle();
      refreshPositionCharts();
      if (firstRead && !active && location.hash) followHash();
      if (active === 'control') refreshToolRequests();
      incoming.clear();
      changedRooms.clear();
    }
  }
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && active) close();
  });
  window.addEventListener('hashchange', followHash);
  new ResizeObserver(() => { window.OfficeFloor.fitBoards(grid); fitActions(); }).observe(grid);
  document.fonts.ready.then(() => { window.OfficeFloor.fitBoards(grid); fitActions(); });
  render();
  followHash();
  refresh();
  setInterval(refresh, 15000);
  setInterval(refreshOmoCycle, 2500);
  setInterval(tickGameClock, 1000);
})();
