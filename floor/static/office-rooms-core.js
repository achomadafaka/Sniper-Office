(() => {
  'use strict';
  const unknown = 'unknown';
  const text = value => value == null || value === '' ? unknown : String(value);
  const pct = value => Number.isFinite(value) ? `${value.toFixed(2)}%` : unknown;
  const clock = value => Number.isFinite(value) ? new Date(value * 1000).toISOString().slice(0, 16).replace('T', ' ') + ' UTC' : unknown;
  const missing = value => value == null || (typeof value === 'object' && !(value instanceof Node))
    || /^(?:unknown|unreviewed|none recorded|—)?$/i.test(String(value).trim());
  const addressPattern = /\b(?:0x[a-f0-9]{40,64}|[1-9A-HJ-NP-Za-km-z]{44})\b/gi;
  const dateFor = value => clock(Number(value) / (value.length === 13 ? 1000 : 1));
  const plain = value => String(value)
    .replace(addressPattern, id => id.slice(0, 6) + '…' + id.slice(-4))
    .replace(/\b(?:1[5-9]\d{8}|2[0-4]\d{8})(?:\d{3})?\b/g, dateFor)
    .replace(/[{}\[\]]/g, '')
    .replace(/\b\w+(?:_\w+)+\b/g, key => key.replaceAll('_', ' '));
  function readable(node, value) {
    if (missing(value)) return;
    const source = String(value);
    let end = 0;
    for (const match of source.matchAll(addressPattern)) {
      const id = match[0];
      node.append(plain(source.slice(end, match.index)), window.OfficeNames ? window.OfficeNames.scrub(id) : plain(id));
      if (node.tagName !== 'BUTTON') {
        const copy = document.createElement('button');
        copy.type = 'button';
        copy.textContent = 'Copy';
        copy.setAttribute('aria-label', 'Copy address');
        copy.addEventListener('click', async () => {
          try {
            await navigator.clipboard.writeText(id);
            copy.textContent = 'Copied';
          } catch {
            copy.textContent = 'Copy unavailable';
          }
        });
        node.append(' ', copy);
      }
      end = match.index + id.length;
    }
    node.append(plain(source.slice(end)));
  }
  const priceDigits = new Intl.NumberFormat('en-US', {minimumSignificantDigits: 4, maximumSignificantDigits: 4});
  function marketPrice(value, unit = 'USD') {
    if (!Number.isFinite(value)) return null;
    const magnitude = Math.abs(unit === '¢' ? value * 100 : value);
    const digits = magnitude === 0 ? '0' : magnitude < 0.01 ? magnitude.toExponential(3) : priceDigits.format(magnitude);
    const sign = value < 0 ? '-' : '';
    return unit === 'USD' ? sign + '$' + digits : sign + digits + (unit === '¢' ? unit : ' ' + unit);
  }
  function marketPriceTitle(value, unit = 'USD') {
    if (!Number.isFinite(value)) return '';
    if (unit === 'USD') return (value < 0 ? '-$' : '$') + Math.abs(value);
    return value + ' ' + (unit === '¢' ? 'USD' : unit);
  }
  function marketPriceNode(value, unit) {
    if (!Number.isFinite(value)) return null;
    const node = document.createElement('span');
    node.className = 'od-price';
    node.textContent = marketPrice(value, unit);
    node.title = marketPriceTitle(value, unit);
    node.dataset.sortNumber = value;
    return node;
  }
  window.OfficeDetail = {missing, readable, marketPrice, marketPriceNode, marketPriceTitle};
  const bookList = data => data.floor?.book_list ?? [['stocks', 'Stocks'], ['crypto', 'Perps']];
  const age = value => {
    if (!Number.isFinite(value) || value <= 0) return null;
    const seconds = Math.max(0, Date.now() / 1000 - value);
    const [scale, unit] = seconds >= 86400 ? [86400, 'd'] : seconds >= 3600 ? [3600, 'h'] : seconds >= 60 ? [60, 'min'] : [1, 's'];
    return Math.floor(seconds / scale) + ' ' + unit + ' ago';
  };
  function el(tag, value) {
    const node = document.createElement(tag);
    if (value != null) readable(node, value);
    return node;
  }
  function block(...children) {
    const node = el('div');
    node.append(...children.filter(Boolean));
    return node;
  }
  function section(title, ...children) {
    const node = el('section');
    const visible = children.filter(child => child?.textContent.trim() || child?.querySelector('canvas'));
    if (visible.length) node.append(el('h3', title), ...visible);
    return node;
  }
  function rows(headers, items, cells, id) {
    if (!Array.isArray(items) || !items.length) return el('div');
    const values = items.map(cells);
    const columns = headers.map((_, index) => index).filter(index => values.some(row =>
      row[index] instanceof Node ? row[index].textContent.trim() : !missing(row[index])));
    if (!columns.length) return el('div');
    const table = el('table');
    const header = el('tr');
    let sortColumn = -1, descending = false;
    const collator = new Intl.Collator(undefined, {numeric: true, sensitivity: 'base'});
    for (const [index, original] of columns.entries()) {
      const heading = headers[original];
      const th = el('th');
      const button = el('button', heading);
      button.type = 'button';
      button.addEventListener('click', () => {
        descending = sortColumn === index && !descending;
        sortColumn = index;
        const entries = [...body.rows];
        const sortValue = row => row.cells[index].querySelector('[data-sort-number]')?.dataset.sortNumber
          ?? row.cells[index].textContent;
        entries.sort((a, b) => {
          const x = sortValue(a), y = sortValue(b);
          if (missing(x) || missing(y)) return Number(missing(x)) - Number(missing(y));
          const nx = Number.parseFloat(x), ny = Number.parseFloat(y);
          const order = Number.isFinite(nx) && Number.isFinite(ny) && !x.includes(' UTC') && !y.includes(' UTC')
            ? nx - ny : collator.compare(x, y);
          return descending ? -order : order;
        });
        for (const item of header.cells) item.removeAttribute('aria-sort');
        th.setAttribute('aria-sort', descending ? 'descending' : 'ascending');
        body.append(...entries);
      });
      th.append(button);
      th.scope = 'col';
      header.append(th);
    }
    const head = el('thead');
    head.append(header);
    const body = el('tbody');
    for (const [i, item] of items.entries()) {
      const row = el('tr');
      const key = id?.(item);
      if (key != null) row.dataset.itemId = key;
      for (const index of columns) {
        const cell = values[i][index];
        const td = el('td');
        td.dataset.label = headers[index];
        if (cell instanceof Node) td.append(cell);
        else if (missing(cell)) {
          td.textContent = '—';
          td.title = 'No value was recorded for this row';
        } else readable(td, cell);
        row.append(td);
      }
      body.append(row);
    }
    table.append(head, body);
    const wrap = block(table);
    wrap.className = 'od-table';
    return wrap;
  }
  const laneName = value => value === 'experiment' ? 'Experiment' : value === 'main' ? 'Main' : null;
  // Rooms whose own sections come from office-rooms-office.js and office-live.js: the base holds the id, title and order.
  OfficeRooms.register({id: 'paper-labs', title: 'Paper Labs', order: 14, seats: [], detail() { return null; }});
  OfficeRooms.register({id: 'decision', title: 'Decision', order: 10, seats: [], detail() { return null; }});
  OfficeRooms.register({id: 'memes', title: 'Memes', order: 70, seats: ['memes'], detail() { return null; }});

  OfficeRooms.register({id: 'strategies', title: 'Strategy Lab', order: 12, seats: [], detail() { return null; }}); // rendered from the markets ledger by office-live.js
  const trades = book => book?.calls?.filter(c => !c.outcome);
  const tradeCells = (c, asset) => [c.symbol, c.side, marketPriceNode(c.entry, asset), pct(c.stop_pct), pct(c.target_pct), marketPriceNode(c.mark, asset), laneName(c.book_lane)];
  const tradeHeaders = ['Symbol', 'Side', 'Entry', 'Stop %', 'Target %', 'Mark', 'Lane'];
  const tradeId = (book, c) => `${book}:${c.symbol}:${c.at}`;
  function charts(series) {
    if (!series?.length) return el('div');
    return block(...series.map(chart => {
      const bars = (chart.bars ?? []).filter(bar => Number.isFinite(bar.close));
      const item = section(`${text(chart.symbol)} · ${text(chart.source)}${chart.voided ? ' · Voided' : ''}`,
        el('p', [age(chart.observed_at), Number.isFinite(chart.interval_s) ? `${Math.round(chart.interval_s)} s bars` : null].filter(Boolean).join(' · ')));
      if (bars.length < 2) {
        item.append(el('p', missing(chart.reason) ? 'Fewer than two closing prices were saved.' : chart.reason));
        return item;
      }
      const canvas = el('canvas');
      const closes = bars.map(bar => bar.close);
      const lo = Math.min(...closes), hi = Math.max(...closes);
      canvas.width = 560;
      canvas.height = 100;
      canvas.setAttribute('role', 'img');
      canvas.setAttribute('aria-label', `${chart.symbol} recorded close prices from ${marketPrice(lo, chart.quote_asset)} to ${marketPrice(hi, chart.quote_asset)}`);
      canvas.title = 'Range ' + marketPriceTitle(lo, chart.quote_asset) + ' to ' + marketPriceTitle(hi, chart.quote_asset);
      const ctx = canvas.getContext('2d');
      ctx.strokeStyle = '#8be2d0';
      ctx.lineWidth = 2;
      ctx.beginPath();
      closes.forEach((price, i) => {
        const x = 4 + 552 * i / (closes.length - 1);
        const y = hi === lo ? 50 : 94 - 88 * (price - lo) / (hi - lo);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      const caption = el('p');
      caption.append(marketPriceNode(lo, chart.quote_asset), '–', marketPriceNode(hi, chart.quote_asset),
        ' · latest ', marketPriceNode(closes.at(-1), chart.quote_asset));
      item.append(canvas, caption);
      return item;
    }));
  }
  function tradeSummary(book) {
    return [Number.isFinite(book?.summary?.open) ? `${book.summary.open} open` : null,
      Number.isFinite(book?.today_net_pct) ? `Main today ${pct(book.today_net_pct)} net` : null,
      Number.isFinite(book?.summary?.net_usd) ? `Closed net ${book.summary.net_usd < 0 ? '-' : '+'}$${Math.abs(book.summary.net_usd).toFixed(2)} · ${book.summary.wins} of ${book.summary.scored} won` : null,
      !Number.isFinite(book?.summary?.net_usd) && Number.isFinite(book?.summary?.sum_net_pct) ? `Main total ${pct(book.summary.sum_net_pct)} net` : null].filter(Boolean).join(' · ');
  }
  OfficeRooms.register({
    id: 'trading', title: 'Trading', order: 30, seats: [],
    detail(data) {
      return block(...bookList(data).map(([key, label]) => {
        const book = data[key], asset = key === 'crypto' ? 'USDT' : 'USD';
        return section(label, el('p', tradeSummary(book)), el('p', text(book?.read)),
          section('Open positions', rows(tradeHeaders, trades(book), c => tradeCells(c, asset), c => tradeId(key, c))),
          section('Charts', charts(book?.price_series)),
          section('Tickets and outcomes', rows(['Symbol', 'Side', 'Entry', 'Outcome', 'Net', 'Clock', 'Lane'], book?.calls,
            c => [c.symbol, c.side, marketPriceNode(c.entry, asset), c.voided && c.void_reason ? 'Voided · ' + c.void_reason : c.outcome ?? 'Open',
              c.voided && Number.isFinite(c.net_pct) ? pct(c.net_pct) + ' recorded' : pct(c.net_pct),
              clock(c.exit_at ?? c.at), laneName(c.book_lane)], c => tradeId(key, c))),
          section('Queued entries', rows(['Symbol', 'Side', 'Trigger price', 'Order direction', 'Reason', 'Lane'], book?.pending,
            c => [c.symbol, c.side, marketPriceNode(c.trigger_price, asset), c.trigger_direction, c.thesis ?? c.reason, laneName(c.book_lane)])),
          section('Refusals', rows(['Symbol', 'Reason', 'Clock'], book?.refused, r => [r.symbol, r.why, clock(r.at)])),
          section('Autopsies', rows(['Symbol', 'Result', 'Verdict', 'After 1 h', 'After 4 h', 'Best move', 'Worst move'],
            data.trade_autopsies?.filter(a => a.book === key), a => [a.symbol, pct(a.net_pct), a.autopsy?.verdict ?? a.autopsy?.error ?? a.error,
              pct(a.autopsy?.direction_at_60m_pct), pct(a.autopsy?.direction_at_240m_pct),
              pct(a.autopsy?.best_move_in_window_pct), pct(a.autopsy?.worst_move_in_window_pct)])));
      }));
    },
  });
})();
