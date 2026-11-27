(() => {
  'use strict';

  const {register} = window.OfficeRooms;
  const {missing, readable} = window.OfficeDetail;
  const unknown = 'Unknown';
  const show = value => value === null || value === undefined || value === '' ? unknown : String(value);
  const human = value => show(value).replaceAll('_', ' ');
  const list = value => Array.isArray(value) ? value : [];
  const text = (tag, value) => {
    const node = document.createElement(tag);
    if (value !== undefined) readable(node, value);
    return node;
  };
  const block = (...children) => {
    const node = text('div');
    node.append(...children.filter(Boolean));
    return node;
  };
  const line = (...values) => text('p', values.filter(value => !missing(value)).join(' · '));
  function time(at) {
    if (!Number.isFinite(at) || at <= 0) return text('span', unknown);
    const date = new Date(at * 1000);
    const seconds = Math.max(0, (Date.now() - date.getTime()) / 1000);
    const [scale, unit] = seconds >= 86400 ? [86400, 'd'] : seconds >= 3600 ? [3600, 'h']
      : seconds >= 60 ? [60, 'm'] : [1, 's'];
    const node = text('time', Math.floor(seconds / scale) + ' ' + unit + ' ago');
    node.dateTime = date.toISOString();
    node.title = date.toUTCString() + ' / ' + date.toLocaleString();
    return node;
  }
  function withTime(value, at, extra) {
    const node = text('p');
    if (!missing(value)) node.append(text('span', value), ' · ');
    if (Number.isFinite(at)) node.append(time(at));
    if (extra) node.append(' · ', text('span', extra));
    return node;
  }
  function section(title, ...children) {
    const node = text('section');
    const visible = children.filter(child => child?.textContent.trim());
    if (visible.length) node.append(text('h3', title), ...visible);
    return node;
  }
  const tableSort = new Map();
  const collator = new Intl.Collator(undefined, {numeric: true, sensitivity: 'base'});
  function sortValue(cell) {
    const number = cell.querySelector('[data-sort-number]');
    if (number) return Number(number.dataset.sortNumber);
    const time = cell.querySelector('time');
    if (time) return Date.parse(time.dateTime);
    const value = cell.textContent.trim();
    if (missing(value)) return null;
    const reading = value.match(/^([+-]?\d+(?:\.\d+)?)(?:%|¢| points)?$/);
    return reading ? Number(reading[1]) : value;
  }

  function table(title, headers, rows, cells, key = () => null, {fixedColumns = false} = {}) {
    if (!rows?.length) return text('div');
    const values = rows.map(cells);
    const columns = headers.map((_, index) => index).filter(index => fixedColumns || values.some(row =>
      row[index] instanceof Node ? row[index].textContent.trim() : !missing(row[index])));
    if (!columns.length) return text('div');
    const node = text('table');
    const head = text('thead'), body = text('tbody'), names = text('tr');
    function applySort(index, descending) {
      const sorted = [...body.rows].map(row => ({row, value: sortValue(row.cells[index])}));
      sorted.sort((a, b) => {
        if (a.value === null || b.value === null) return Number(a.value === null) - Number(b.value === null);
        const order = typeof a.value === 'number' && typeof b.value === 'number'
          ? a.value - b.value : collator.compare(a.value, b.value);
        return descending ? -order : order;
      });
      for (const [i, column] of [...names.cells].entries()) {
        const indicator = column.querySelector('[aria-hidden]');
        if (i === index) {
          column.setAttribute('aria-sort', descending ? 'descending' : 'ascending');
          indicator.textContent = descending ? ' ↓' : ' ↑';
        } else {
          column.removeAttribute('aria-sort');
          indicator.textContent = '';
        }
      }
      body.append(...sorted.map(entry => entry.row));
    }
    for (const [index, original] of columns.entries()) {
      const label = headers[original];
      const column = text('th'), button = text('button', label), indicator = text('span');
      column.scope = 'col';
      button.type = 'button';
      indicator.setAttribute('aria-hidden', 'true');
      button.append(indicator);
      button.addEventListener('click', () => {
        const descending = column.getAttribute('aria-sort') === 'ascending';
        tableSort.set(title, [original, descending]);
        applySort(index, descending);
      });
      column.append(button);
      names.append(column);
    }
    head.append(names);
    for (const [i, row] of rows.entries()) {
      const tr = text('tr'), id = key(row);
      if (id !== null && id !== undefined) tr.dataset.itemId = String(id);
      for (const index of columns) {
        const value = values[i][index];
        const cell = text('td');
        cell.dataset.label = headers[index];
        if (value instanceof Node && value.textContent.trim()) cell.append(value);
        else if (!missing(value) && !(value instanceof Node)) readable(cell, value);
        else {
          cell.textContent = '—';
          cell.title = 'No value was recorded for this row';
        }
        tr.append(cell);
      }
      body.append(tr);
    }
    const savedSort = tableSort.get(title);
    if (savedSort && columns.includes(savedSort[0])) applySort(columns.indexOf(savedSort[0]), savedSort[1]);
    node.append(head, body);
    const scroll = block(node);
    scroll.style.overflowX = 'auto';
    return section(title, scroll);
  }
  const events = (d, room) => list(d.activity).filter(event => event.room === room);
  const eventRows = (d, room) => table(room === 'newsroom' ? 'Headline activity' : 'Seat activity', ['When', 'Event', 'Item'], d.activity ? events(d, room) : null,
    row => [time(row.at), human(row.kind), row.title], row => row.item_id);

  Object.assign(window.OfficeDetail, {table, section, block, line, time, text});

  // Rooms whose sections come from office-rooms-office.js and office-live.js: the base holds the id, title and order.
  register({id: 'newsroom', title: 'Newsroom', order: 30, seats: ['scout'], detail() { return null; }});

  register({
    id: 'research', title: 'Research', order: 40, seats: [],
    detail(d) {
      const explorer = d.mk?.explorer;
      if (explorer?.state === 'unknown' || !Array.isArray(explorer?.notes)) {
        return block(section('Research briefs', line('Unavailable', explorer?.reason ?? d.mkUnknown?.explorer)));
      }
      const notes = explorer.notes.filter(row => row.role === 'researcher');
      return block(notes.length ? table('Research briefs', ['Topic', 'Saved', 'Why this', 'Notebook'],
        notes, row => [row.topic, time(row.at), row.why_this, row.notebook], row => 'research-note-' + row.id)
        : section('Research briefs', line('No Researcher briefs in the recent Explorer records.')));
    }
  });

  register({id: 'explorer', title: 'Explorer', order: 60, seats: ['explorer'], detail() { return null; }});
  register({id: 'sports', title: 'Sports', order: 80, seats: [], detail() { return null; }});
  register({id: 'lab', title: 'Video rule lab', order: 90, seats: [], detail() { return null; }});
  register({id: 'coach', title: 'Coach and skills', order: 100, seats: ['coach'], detail() { return null; }});

  const healthState = value => ({ok: 'OK', late: 'Late', failing: 'Failing', down: 'Down'})[value] ?? 'Awaiting evidence';
  const healthError = error => error?.at ? withTime(error.text, error.at) : error?.text;
  function unitStatus(reading) {
    if (reading?.state === 'stopped') return Number.isFinite(reading.since) ? withTime('Stopped', reading.since) : 'Stopped';
    if (reading?.state === 'stale') return Number.isFinite(reading.at) ? withTime('Stale · last reading', reading.at) : 'Stale';
    return reading?.state === 'running' ? 'Running' : 'Status unknown';
  }
  register({
    id: 'control', title: 'Control', order: 110, seats: [],
    detail(d) {
      return block(section('Desk health', line(human(d.desk?.state), d.desk?.epoch),
        d.desk?.heartbeat_at ? withTime('Last heartbeat', d.desk.heartbeat_at)
          : line('The desk has not saved a heartbeat.'),
        d.desk?.halt_reason ? line('Halt reason', d.desk.halt_reason) : null),
      table('Timed jobs', ['Job', 'Health', 'Last completed run', 'Last error', 'Consecutive failures', 'Schedule'],
        d.health?.jobs, row => [row.label, row.runtime ? unitStatus(row.runtime) : healthState(row.state), time(row.last_success_at),
          healthError(row.last_error),
          row.consecutive_failures, row.schedule_note],
        row => 'health:' + row.id),
      table('Seat sessions', ['Seat', 'Activity', 'Health', 'Last completed run', 'Last error', 'Consecutive failures', 'Schedule', 'Session turns', 'Resets today (UTC)', 'Failed handovers'],
        d.seats ? Object.entries(d.seats) : null,
        ([name, seat]) => {
          const health = d.health?.seats?.[name];
          const deskSeat = d.desk_now?.seats?.find(row => row.role === name);
          const live = window.OfficeAdapter.seatRuntime(d, deskSeat ?? {role: name});
          return [name, live.state === 'running' ? human(deskSeat?.status ?? seat.status) : unitStatus(live),
            live.state === 'running' ? healthState(health?.state) : '', time(health?.last_success_at),
            healthError(health?.last_error), health?.consecutive_failures,
            'On demand',
            seat.turns, seat.resets_today, seat.failed_handovers];
        }),
      eventRows(d, 'control'));
    }
  });
})();
