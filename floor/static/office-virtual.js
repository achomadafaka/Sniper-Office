/* A read-only building composed from the newsroom snapshot. */
(function () {
  const make = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const finite = Number.isFinite;
  const COLORS = ['#72b9ca','#d7a56c','#9abf9d','#72adb8','#c39dc5','#9eadd8','#d99e9e','#d4b274','#8ebcb6','#b2a9d4','#a5bf84','#79bbae','#dda97c','#91a9c7'];
  function stationSprite(seat, label, index, tag = 'div') {
    const station = make('div', null, 'vo-station');
    station.dataset.station = seat;
    const desk = make('div', null, 'vo-furniture');
    desk.setAttribute('aria-hidden', 'true');
    desk.append(make('div', null, 'vo-screen'), make('div', null, 'vo-keyboard'));
    const agent = make(tag, null, 'vo-agent');
    agent.dataset.seat = seat;
    agent.style.setProperty('--vo-color', COLORS[index % COLORS.length]);
    const person = make('span', null, 'vo-person');
    person.setAttribute('aria-hidden', 'true');
    for (const part of ['shadow', 'legs', 'body', 'head']) person.append(make('i', null, 'vo-' + part));
    agent.append(person, make('span', label, 'vo-agent-name'));
    station.append(desk, agent);
    return {station, agent};
  }

  const SEAT_NAMES = {judge_gpt: 'Judge GPT', head: 'Head (Hermes)'};
  const field = value => typeof value === 'string' && value.trim() ? value.trim().replaceAll('_', ' ') : null;
  const line = (...parts) => parts.filter(part => part != null && part !== '').join(' · ');
  const age = at => {
    if (!finite(at)) return null;
    const seconds = Math.max(0, (Date.now() / 1000 - at) | 0);
    return seconds < 60 ? seconds + 's ago' : seconds < 3600 ? (seconds / 60 | 0) + 'm ago' : (seconds / 3600 | 0) + 'h ago';
  };
  // Each room's wall boards: [name, material, reader] lists (or a function of the page's data), filled in by office-live.js. A reader returns lines, or {figure, lines}.
  const FURNITURE = {};

  function checked(book, reading) {
    const opened = reading?.last_reply?.opened;
    if (!Array.isArray(opened)) return 'Checked ' + book;
    return opened.length ? 'Opened ' + opened.join(', ') : 'Checked ' + book + ', no new trade';
  }
  const activeSeat = (reading, at = Date.now() / 1000) => finite(reading?.last_at) && at - reading.last_at >= 0 && at - reading.last_at <= 300;
  window.OfficeFloor = {
    furniture: FURNITURE,
    activeSeat,
    seatName: seat => SEAT_NAMES[seat] || (seat.replace(/^pm_/, 'PM_').replaceAll('_', ' ').replace(/^./, c => c.toUpperCase())),
    boards(id, data) {
      const wall = make('div', null, 'vo-board-wall');
      const defined = FURNITURE[id];     // a room's boards are a list, or a function of the page's data (this office's books vary)
      const definitions = typeof defined === 'function' ? defined(data) : defined ?? [];
      for (const [name, material, read] of definitions) {
        const panel = make('section', null, 'od-floor-board vo-board-' + material);
        panel.dataset.furniture = name;
        panel.append(make('h3', name));
        const reading = read(data) ?? [];
        const shown = Array.isArray(reading) || !reading.figure ? [] : [reading.figure];
        if (shown.length) {
          const row = make('div', null, 'od-figures');
          for (const figure of shown) {
            const node = make('div', null, 'od-figure ' + (figure.tone ?? ''));
            node.append(make('strong', figure.value), make('span', figure.label));
            row.append(node);
          }
          panel.append(row);
        }
        const scroll = make('div', null, 'vo-board-lines');
        for (const value of (Array.isArray(reading) ? reading : reading.lines).filter(Boolean)) {
          const text = value.text ?? value;
          const line = make('p', window.OfficeNames ? window.OfficeNames.scrub(text) : text);
          if (value.title) line.title = value.title;
          scroll.append(line);
        }
        if (!scroll.children.length && !shown.length) scroll.append(make('p', 'Nothing recorded yet'));
        if (scroll.children.length) panel.append(scroll);
        wall.append(panel);
      }
      return wall;
    },
    fitBoards(floor) {
      for (const bubble of floor.querySelectorAll('.vo-seat-bubble')) {
        bubble.style.margin = '0px';
        const box = bubble.getBoundingClientRect();
        const room = bubble.closest('[data-tile]').getBoundingClientRect();
        bubble.style.marginLeft = Math.max(room.left + 5 - box.left, Math.min(0, room.right - 5 - box.right)) + 'px';
        bubble.style.marginBottom = -Math.max(0, room.top + 5 - box.top) + 'px';
      }
      for (const badge of floor.querySelectorAll('.vo-room-more')) badge.remove();
      const hiddenByRoom = new Map();
      for (const box of floor.querySelectorAll('.vo-board-lines')) {
        const lines = [...box.querySelectorAll('p')];
        for (const line of lines) {
          line.dataset.fullText ??= line.textContent;
          line.textContent = line.dataset.fullText;
          line.hidden = false;
        }
        const fits = () => box.scrollHeight <= box.clientHeight + 1 && box.scrollWidth <= box.clientWidth + 1;
        let count = 0;
        for (const line of [...lines].reverse()) {
          if (fits()) break;
          line.hidden = true;
          count++;
        }
        if (!count) continue;
        const next = lines.find(line => line.hidden);
        if (next && count === lines.length) {
          const words = next.dataset.fullText.split(/\s+/);
          next.hidden = false;
          let low = 1, high = words.length - 1, fit = 0;
          while (low <= high) {
            const mid = Math.floor((low + high) / 2);
            next.textContent = words.slice(0, mid).join(' ') + '…';
            if (fits()) {
              fit = mid;
              low = mid + 1;
            } else high = mid - 1;
          }
          next.hidden = fit === 0;
          if (fit) next.textContent = words.slice(0, fit).join(' ') + '…';
        }
        const room = box.closest('[data-tile]');
        hiddenByRoom.set(room, (hiddenByRoom.get(room) ?? 0) + count);
      }
      for (const [room, count] of hiddenByRoom) {
        const badge = make('span', '+' + count + ' more', 'vo-room-more');
        const opener = room.querySelector('.od-room-open');
        opener.setAttribute('aria-label', opener.firstChild.textContent);
        opener.append(badge);
      }
    },
    station(seat, reading, index, live, health) {
      const name = this.seatName(seat);
      const {station, agent} = stationSprite(seat, name, index);
      const recent = activeSeat(reading);
      const state = reading?.status === 'failed' ? 'Failed'
        : live && reading?.status === 'working' ? 'Working' : recent ? 'Active' : 'Idle';
      agent.dataset.active = String(recent || state === 'Working');
      const healthState = field(health?.state);
      if (healthState) station.dataset.health = health.state;
      const elapsed = state === 'Working' ? null : age(reading?.last_at);
      const elapsedLabel = elapsed?.replace(/(\d+)m ago$/, '$1 min ago').replace(/(\d+)h ago$/, '$1 h ago').replace(/(\d+)s ago$/, '$1 s ago');
      const status = make('span', line(state, elapsed?.replace(' ago', '')), 'vo-agent-status');
      agent.append(status);
      const fullStatus = line(state, elapsedLabel);
      status.setAttribute('aria-label', fullStatus);
      const raw = reading?.last_action || '';
      const action = raw === 'head abstain' ? 'Abstained'
        : raw === 'free hour' ? 'Explored'
        : raw === 'desk review' ? 'Reviewed the desk'
        : raw === 'perp snapshot' ? checked('perps', reading)
        : raw === 'stock screener' ? checked('stocks', reading)
        : raw.replaceAll('_', ' ');
      const subject = ['perp snapshot', 'stock screener'].includes(raw) ? null : reading?.last_item;
      const sentence = [action, subject && subject !== raw ? subject : ''].filter(Boolean).join(' · ');
      if (healthState && !['healthy', 'ok', 'unknown'].includes(healthState)) {
        agent.append(make('span', healthState, 'vo-agent-health'));
      }
      station.title = [name, fullStatus, reading?.model, sentence, healthState, health?.last_error?.text].filter(Boolean).join(' · ');
      if (live && state !== 'Failed' && (recent || state === 'Working')) {
        station.classList.add('vo-seat-recent');
      }
      return station;
    },
    replay(floor, events) {
      const first = floor.firstElementChild;
      events.forEach((event, index) => setTimeout(() => {
        if (floor.firstElementChild === first && !floor.hidden && !document.hidden) this.replayEvent(floor, event);
      }, index * 2300));
    },
    replayEvent(floor, event) {
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) return;
      if (window.OfficeLive?.replay(floor, event) === 'done') return;      // story cards, mail between desks
      const room = id => floor.querySelector(`[data-tile="${id}"]`);
      const target = room(event.room);
      if (target) {
        const bubble = make('span', event.title, 'vo-replay-bubble');
        target.append(bubble);
        setTimeout(() => bubble.remove(), 1800);
      }
    },
  };
})();
