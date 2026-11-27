/**
 * WorldMap: the D3 Natural Earth story map of the Situation room.
 * Requires D3 v7 (loaded globally as `d3`) and topojson-client.
 */
const WorldMap = (() => {
  let worldPromise;
  function countries() {
    if (!worldPromise) {
      worldPromise = d3.json('/static/world-110m.json').then(topo => topojson.feature(topo, topo.objects.countries))
        .catch(error => { worldPromise = undefined; throw error; });
    }
    return worldPromise;
  }
  const projection = (width, height) => d3.geoNaturalEarth1().scale(width / 6.2).translate([width / 2, height / 2]);

  const storyStates = {
    holding: {label: 'Holding', color: '#7fe7b4'},
    review_pending: {label: 'Review pending', color: '#ffab9d'},
    debating: {label: 'Debating', color: '#87c9ff'},
    watching: {label: 'Watching', color: '#e0cc96'},
    headlines_only: {label: 'Headlines only', color: '#c7b9ed'},
  };

  function storyOrder(stories, asOf = Date.now() / 1000) {
    const today = Math.floor(asOf / 86400) * 86400;
    const importance = story => {
      if (story.state === 'holding' || story.counts?.open_calls > 0) return 3;
      if (story.state === 'review_pending' || story.counts?.pending_reviews > 0) return 2;
      return story.markets?.some(row => row.at >= today && row.at <= asOf) || story.state === 'debating' ? 1 : 0;
    };
    return [...stories].sort((a, b) => importance(b) - importance(a)
      || (b.counts?.headlines ?? 0) - (a.counts?.headlines ?? 0)
      || (a.rank ?? Infinity) - (b.rank ?? Infinity)
      || (b.newest_at ?? 0) - (a.newest_at ?? 0)
      || String(a.id).localeCompare(String(b.id)));
  }

  function storyMap(host, stories, onSelect, compact = false, asOf) {
    const width = 680, height = 350;
    const mapProjection = projection(width, height);
    const svg = d3.select(host).append('svg').attr('viewBox', `0 0 ${width} ${height}`)
      .attr('role', compact ? 'img' : 'group').attr('aria-label', 'Desk stories by recorded place');
    const base = svg.append('g').attr('class', 'situation-countries');
    countries().then(map => {
      base.selectAll('path').data(map.features).join('path').attr('d', d3.geoPath(mapProjection));
    }).catch(() => {
      if (!compact) d3.select(host).append('p').text('World outline could not load. Story details are listed below.');
    });

    const clusters = [];
    for (const story of storyOrder(stories, asOf)) {
      const point = story.places?.[0];
      if (!Number.isFinite(point?.lat) || !Number.isFinite(point?.lon)
          || Math.abs(point.lat) > 90 || Math.abs(point.lon) > 180) continue;
      const [x, y] = mapProjection([point.lon, point.lat]);
      const activity = Object.values(story.counts ?? {}).reduce((sum, n) => sum + (Number.isFinite(n) ? n : 0), 0);
      let cluster = clusters.find(pin => Math.hypot(pin.x - x, pin.y - y) <= 15);
      if (!cluster) {
        cluster = {x, y, stories: [], activity: 0, color: (storyStates[story.state] ?? storyStates.watching).color};
        clusters.push(cluster);
      }
      cluster.stories.push(story);
      cluster.activity += activity;
    }

    for (const pin of clusters) {
      pin.radius = Math.min(13, Math.max(pin.stories.length > 1 ? 8 : 4, 4 + Math.sqrt(pin.activity)));
      pin.label = pin.stories[0].name;
    }
    const pins = svg.append('g').selectAll('g').data(clusters).join('g')
      .attr('class', 'situation-pin').attr('transform', pin => `translate(${pin.x},${pin.y})`);
    pins.append('title').text(pin => pin.stories.map(story => story.name).join('\n'));
    pins.append('circle').attr('class', 'situation-ring').attr('r', pin => pin.radius + 2).attr('stroke', pin => pin.color);
    pins.append('circle').attr('class', 'situation-dot').attr('r', pin => pin.radius).attr('fill', pin => pin.color);
    pins.filter(pin => pin.stories.length > 1).append('text').attr('class', 'situation-cluster-count')
      .attr('text-anchor', 'middle').attr('dominant-baseline', 'central').text(pin => pin.stories.length);

    if (!compact) {
      pins.attr('role', 'button').attr('tabindex', 0).attr('aria-label', pin => pin.stories.length === 1
        ? pin.label : `${pin.stories.length} nearby stories: ${pin.stories[0].name}`)
        .on('click', (_, pin) => onSelect(pin.stories.map(story => story.id)))
        .on('keydown', (event, pin) => {
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            onSelect(pin.stories.map(story => story.id));
          }
        });

      requestAnimationFrame(() => {
        if (!host.isConnected) return;
        const labels = svg.append('g').attr('aria-hidden', 'true');
        const occupied = clusters.map(pin => {
          const reach = (pin.radius + 2) * 1.6 + 2;
          return {left: pin.x - reach, right: pin.x + reach, top: pin.y - reach, bottom: pin.y + reach};
        });
        const intersects = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
        let shown = 0;
        for (const pin of clusters) {
          if (shown === 6) break;
          const label = labels.append('text').attr('class', 'situation-map-label').text(pin.label);
          const bounds = label.node().getBBox();
          // Offset from the entire animated ring and reserve a margin for the label stroke.
          const gap = (pin.radius + 2) * 1.6 + 6;
          const options = [
            [pin.x + gap, pin.y - bounds.y - bounds.height / 2],
            [pin.x - gap - bounds.width, pin.y - bounds.y - bounds.height / 2],
            [pin.x - bounds.width / 2, pin.y - gap - bounds.y - bounds.height],
            [pin.x - bounds.width / 2, pin.y + gap - bounds.y],
          ];
          let placed = false;
          for (const [x, y] of options) {
            const box = {left: x + bounds.x - 3, right: x + bounds.x + bounds.width + 3,
              top: y + bounds.y - 3, bottom: y + bounds.y + bounds.height + 3};
            if (box.left < 0 || box.top < 0 || box.right > width || box.bottom > height
                || occupied.some(other => intersects(box, other))) continue;
            label.attr('x', x).attr('y', y);
            occupied.push(box);
            shown++;
            placed = true;
            break;
          }
          if (!placed) label.remove();
        }
      });
    }
    return id => pins.attr('aria-pressed', pin => String(pin.stories.some(story => story.id === id)));
  }

  return {storyMap, storyOrder, storyStates};
})();
