(() => {
  const page = document.querySelector('[data-lte-page]');
  const overview = document.querySelector('[data-lte-overview]');
  const formatBytes = value => {
    if (value == null || !Number.isFinite(value)) return '—';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let unit = 0;
    while (value >= 1000 && unit < units.length - 1) { value /= 1000; unit++; }
    return `${value.toLocaleString(undefined, {maximumFractionDigits: unit ? 2 : 0})} ${units[unit]}`;
  };
  const formatRate = value => value == null ? '—' : `${(value / 1000000).toLocaleString(undefined, {maximumFractionDigits: 2})} Mbit/s`;
  const reading = (value, unit) => value == null ? '—' : `${Number(value).toLocaleString(undefined, {maximumFractionDigits: 1})} ${unit}`;
  const stamp = value => value ? new Date(value).toLocaleString() : '';
  const get = async url => {
    const response = await fetch(url, {headers: {'Accept': 'application/json'}});
    if (response.status === 403) { location.assign('/login/'); throw new Error('Please sign in again.'); }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Unable to load LTE statistics.');
    return data;
  };
  const sum = (points, key) => {
    const values = points.map(p => p[key]).filter(v => v != null);
    return values.length ? values.reduce((a, b) => a + b, 0) : null;
  };
  if (overview) {
    get(`${overview.dataset.url}?period=24h`).then(data => {
      const rx = sum(data.points, 'rx_bytes'), tx = sum(data.points, 'tx_bytes');
      overview.querySelector('[data-overview-total]').textContent = rx == null || tx == null ? '—' : formatBytes(rx + tx);
      overview.querySelector('[data-overview-split]').textContent = `↓ ${formatBytes(rx)} · ↑ ${formatBytes(tx)}`;
      const transfer = data.latest?.transfer, signal = data.latest?.signal;
      overview.querySelector('[data-overview-rate]').textContent = transfer ? `↓ ${formatRate(transfer.rx_bps)} · ↑ ${formatRate(transfer.tx_bps)}` : '—';
      overview.querySelector('[data-overview-signal]').textContent = reading(signal?.rsrp, 'dBm');
      const times = [];
      if (transfer) times.push(`Transfer rate: ${stamp(transfer.observed_at)} (${Math.round(transfer.coverage_seconds)}s average)`);
      if (signal) times.push(`Signal: ${stamp(signal.observed_at)}`);
      overview.querySelector('[data-overview-time]').textContent = times.join(' · ');
    }).catch(() => { overview.querySelector('[data-overview-time]').textContent = 'LTE statistics are unavailable.'; });
  }
  if (!page) return;
  const find = selector => page.querySelector(selector);
  const put = (name, value) => { find(`[data-${name}]`).textContent = value; };
  const metrics = {
    rsrp: {unit:'dBm', scale:[-120, -70], help:'More negative means weaker reception. If the reading stays low, try moving the LTE Pro closer to a window and check whether it improves.'},
    rsrq: {unit:'dB', scale:[-24, -4], help:'If RSRQ drops while RSRP stays steady, interference or a busy tower may be affecting the link. Check if the dips recur at the same time of day.'},
    sinr: {unit:'dB', scale:[-10, 30], help:'Near 0 dB, the LTE signal is about as strong as the interference and noise combined. If speeds dip at the same time, try a different spot for the LTE Pro.'},
  };
  const chartSizes = {
    traffic: ['rx_bytes', 'tx_bytes'],
    rate: ['rx_bps', 'tx_bps'],
    history: ['rx_bytes', 'tx_bytes'],
  };
  const labels = {
    '24h': ['Usage per hour', 'Hourly averages'],
    '7d': ['Usage per 6 hours', '6-hour averages'],
    '30d': ['Usage per day', 'Daily averages'],
  };
  let panel = 'recent';
  let period = '24h';
  let metric = 'sinr';
  let group = 'day';
  let recentData;
  let requestId = 0;
  let historyId = 0;

  function select(attr, value) {
    for (const button of page.querySelectorAll(`[data-${attr}]`)) {
      button.setAttribute('aria-pressed', String(button.dataset[attr] === value));
    }
  }

  function showError(message = '') {
    const element = find('[data-error]');
    element.hidden = !message;
    element.textContent = message;
  }

  function svgNode(tag, attrs, content) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (content !== undefined) node.textContent = content;
    return node;
  }

  function drawLines(svg, points, keys, x, y, signal) {
    keys.forEach((key, series) => {
      const color = signal ? 'var(--lte-signal)' : series ? 'var(--lte-up)' : 'var(--lte-down)';
      const path = [];
      points.forEach((point, index) => {
        if (point[key] == null) return;
        const startsLine = points[index - 1]?.[key] == null;
        const position = [x(index), y(point[key])];
        path.push(`${startsLine ? 'M' : 'L'}${position.join(' ')}`);
        if (startsLine && points[index + 1]?.[key] == null) {
          svg.append(svgNode('circle', {cx: position[0], cy: position[1], r: 2, fill: color, stroke: 'none'}));
        }
      });
      if (!path.length) return;
      svg.append(svgNode('path', {
        d: path.join(' '),
        stroke: color,
        'stroke-width': 2,
        ...(series ? {'stroke-dasharray': '5 4'} : {}),
      }));
    });
  }

  function drawBars(svg, points, keys, x, y, cellWidth) {
    const width = Math.min(20, cellWidth * .72);
    points.forEach((point, index) => {
      let base = 0;
      keys.forEach((key, series) => {
        const value = point[key];
        if (value == null || value === 0) return;
        svg.append(svgNode('rect', {
          x: x(index) - width / 2,
          y: y(base + value),
          width,
          height: y(base) - y(base + value),
          fill: series ? 'var(--lte-up)' : 'var(--lte-down)',
          stroke: 'none',
        }));
        base += value;
      });
      if (keys.every(key => point[key] === 0)) {
        svg.append(svgNode('line', {
          x1: x(index) - width / 2, x2: x(index) + width / 2,
          y1: y(0), y2: y(0), class: 'lte-zero',
        }));
      }
    });
  }

  function plot(name, points, options) {
    const container = find(`[data-plot="${name}"]`);
    container.observer?.disconnect();
    container.replaceChildren();
    const keys = options.signal ? [metric] : chartSizes[name];
    const values = points.flatMap(point => keys.map(key => point[key])).filter(Number.isFinite);
    if (!values.length) {
      const empty = document.createElement('p');
      empty.className = 'lte-empty muted';
      empty.textContent = 'No data for this range';
      container.append(empty);
      return;
    }
    const plotArea = document.createElement('div');
    plotArea.className = 'lte-plot-area';
    plotArea.tabIndex = 0;
    plotArea.setAttribute('role', 'group');
    plotArea.setAttribute('aria-label', `${options.label}. Use the arrow keys to inspect intervals.`);
    const details = document.createElement('output');
    details.className = 'lte-plot-detail muted';
    details.hidden = true;
    container.append(plotArea, details);

    const stacked = options.bars ? points.map(point => keys.reduce((total, key) => total + (point[key] ?? 0), 0)) : [];
    const max = Math.max(...values, ...stacked);
    const low = options.signal ? Math.min(metrics[metric].scale[0], ...values) : 0;
    const high = options.signal ? Math.max(metrics[metric].scale[1], max) : max + Math.max(.01, max * .1);
    let svg, cursor, position, left, cellWidth;
    let selected = -1;

    function draw() {
      const width = plotArea.clientWidth;
      const height = plotArea.clientHeight;
      if (!width || !height) return;
      const top = 14;
      const bottom = height - 31;
      left = 64;
      const right = width - 14;
      cellWidth = (right - left) / points.length;
      position = index => left + cellWidth * (index + .5);
      const y = value => bottom - (value - low) / (high - low) * (bottom - top);
      svg = svgNode('svg', {viewBox: `0 0 ${width} ${height}`, 'aria-hidden': 'true'});
      for (let tick = 0; tick <= 4; tick++) {
        const value = low + (high - low) * tick / 4;
        const axisY = y(value);
        svg.append(
          svgNode('line', {x1: left, y1: axisY, x2: right, y2: axisY, class: 'lte-gridline'}),
          svgNode('text', {x: left - 8, y: axisY + 4, 'text-anchor': 'end'}, options.axis(value)),
        );
      }
      const indexes = points.length > 2 && width >= 480 ? [0, Math.floor(points.length / 2), points.length - 1] : [0, points.length - 1];
      for (const index of new Set(indexes)) {
        const alignment = index === 0 ? 'start' : index === points.length - 1 ? 'end' : 'middle';
        const labelX = points.length === 1 ? left : alignment === 'start' ? left : alignment === 'end' ? right : position(index);
        svg.append(svgNode('text', {x: labelX, y: bottom + 21, 'text-anchor': alignment}, options.date(points[index])));
      }
      if (options.bars) drawBars(svg, points, keys, position, y, cellWidth);
      else drawLines(svg, points, keys, position, y, options.signal);
      cursor = svgNode('line', {x1: 0, x2: 0, y1: top, y2: bottom, class: 'lte-cursor', visibility: 'hidden'});
      svg.append(cursor);
      plotArea.replaceChildren(svg);
      if (selected >= 0) inspect(selected);
    }

    function inspect(index) {
      selected = Math.min(points.length - 1, Math.max(0, index));
      const point = points[selected];
      const readings = keys.map((key, series) => {
        const label = options.signal ? key.toUpperCase() : ['Download', 'Upload'][series];
        return `${label} ${options.reading(point[key])}`;
      });
      const hasData = keys.some(key => point[key] != null);
      const summary = hasData ? readings.join(' · ') : 'No data';
      const covered = !options.signal && point.coverage_seconds > 0
        ? ` · ${point.coverage_seconds < 60 ? '<1' : Math.round(point.coverage_seconds / 60).toLocaleString()} min measured` : '';
      details.textContent = `${options.detailDate(point)} · ${summary}${covered}`;
      details.hidden = false;
      if (!cursor) return;
      cursor.setAttribute('x1', position(selected));
      cursor.setAttribute('x2', position(selected));
      cursor.setAttribute('visibility', 'visible');
    }

    function inspectPointer(event) {
      if (!svg) return;
      const index = Math.floor((event.clientX - svg.getBoundingClientRect().left - left) / cellWidth);
      if (index !== selected) inspect(index);
    }
    plotArea.addEventListener('pointermove', event => {
      if (event.pointerType !== 'touch') inspectPointer(event);
    });
    plotArea.addEventListener('pointerup', event => {
      if (event.pointerType === 'touch') inspectPointer(event);
    });
    plotArea.addEventListener('pointerleave', () => {
      if (document.activeElement === plotArea) return;
      selected = -1;
      cursor?.setAttribute('visibility', 'hidden');
      details.hidden = true;
    });
    plotArea.addEventListener('focus', () => inspect(selected < 0 ? points.length - 1 : selected));
    plotArea.addEventListener('keydown', event => {
      const positions = {ArrowLeft: selected - 1, ArrowRight: selected + 1, Home: 0, End: points.length - 1};
      if (!Object.hasOwn(positions, event.key)) return;
      event.preventDefault();
      inspect(positions[event.key]);
    });
    container.observer = new ResizeObserver(draw);
    container.observer.observe(plotArea);
    draw();
  }

  function renderSignal() {
    const {unit, help} = metrics[metric];
    put('help', help);
    if (!recentData) return;
    plot('signal', recentData.points, {
      signal: true,
      label: `${metric.toUpperCase()} signal quality in ${unit}`,
      axis: value => value.toFixed(0),
      reading: value => reading(value, unit),
      date: recentDate,
      detailDate: point => stamp(point.start),
    });
  }

  function recentDate(point) {
    return new Date(point.start).toLocaleString(undefined, {
      month: 'short',
      day: 'numeric',
      ...(period === '24h' ? {hour: '2-digit', minute: '2-digit'} : {}),
    });
  }

  function renderRecent() {
    const {points, latest} = recentData;
    const rx = sum(points, 'rx_bytes');
    const tx = sum(points, 'tx_bytes');
    put('total', rx == null || tx == null ? '—' : formatBytes(rx + tx));
    put('download', formatBytes(rx));
    put('upload', formatBytes(tx));
    put('bucket', labels[period][0]);
    put('rate-caption', `${labels[period][1]} · Measured idle intervals show 0`);
    for (const [key, {unit}] of Object.entries(metrics)) {
      find(`[data-reading="${key}"]`).textContent = reading(latest?.signal?.[key], unit);
    }
    put('last-sample', latest?.signal ? `Signal reading: ${stamp(latest.signal.observed_at)}` : '');
    plot('traffic', points, {
      bars: true, label: 'Mobile data usage',
      axis: formatBytes, reading: formatBytes, date: recentDate, detailDate: point => stamp(point.start),
    });
    plot('rate', points, {
      label: 'Observed transfer rate',
      axis: value => (value / 1000000).toLocaleString(undefined, {maximumFractionDigits: 3}),
      reading: formatRate, date: recentDate, detailDate: point => stamp(point.start),
    });
    renderSignal();
  }

  async function loadRecent() {
    const id = ++requestId;
    const section = find('[data-section="recent"]');
    section.setAttribute('aria-busy', 'true');
    try {
      const data = await get(`${page.dataset.recentUrl}?period=${period}`);
      if (id !== requestId) return;
      recentData = data;
      if (panel === 'recent') showError();
      renderRecent();
    } catch (error) {
      if (id === requestId && panel === 'recent') showError(error.message);
    } finally {
      if (id === requestId) section.removeAttribute('aria-busy');
    }
  }

  function historyPoints(data, monthly) {
    const byDate = new Map(data.rows.map(row => [row.date, row]));
    const points = [];
    const cursor = new Date(`${data.from}T00:00:00Z`);
    const end = new Date(`${data.to}T00:00:00Z`);
    if (monthly) cursor.setUTCDate(1);
    while (cursor <= end) {
      const date = cursor.toISOString().slice(0, monthly ? 7 : 10);
      points.push(byDate.get(date) || {date, rx_bytes: null, tx_bytes: null});
      if (monthly) cursor.setUTCMonth(cursor.getUTCMonth() + 1);
      else cursor.setUTCDate(cursor.getUTCDate() + 1);
    }
    return points;
  }

  async function loadHistory() {
    const from = find('[data-date="from"]');
    const to = find('[data-date="to"]');
    const section = find('[data-section="history"]');
    const params = new URLSearchParams({group});
    if (from.value) params.set('from', from.value);
    if (to.value) params.set('to', to.value);
    const id = ++historyId;
    section.setAttribute('aria-busy', 'true');
    try {
      const data = await get(`${page.dataset.historyUrl}?${params}`);
      if (id !== historyId) return;
      if (panel === 'history') showError();
      from.value = data.from;
      to.value = data.to;
      from.min = to.min = data.min_date;
      from.max = to.max = data.max_date;
      put('history-download', formatBytes(data.totals.rx_bytes));
      put('history-upload', formatBytes(data.totals.tx_bytes));
      plot('history', historyPoints(data, group === 'month'), {
        bars: true, label: 'Traffic history by date in UTC',
        axis: formatBytes, reading: formatBytes, date: point => point.date, detailDate: point => point.date,
      });
    } catch (error) {
      if (id === historyId && panel === 'history') showError(error.message);
    } finally {
      if (id === historyId) section.removeAttribute('aria-busy');
    }
  }

  function showPanel(view) {
    panel = view;
    select('panel', view);
    for (const section of page.querySelectorAll('[data-section]')) {
      section.hidden = section.dataset.section !== view;
    }
    showError();
    if (view === 'history') loadHistory();
    else loadRecent();
  }

  page.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    if (button.dataset.panel) showPanel(button.dataset.panel);
    if (button.dataset.period) {
      period = button.dataset.period;
      select('period', period);
      loadRecent();
    }
    if (button.dataset.metric) {
      metric = button.dataset.metric;
      select('metric', metric);
      renderSignal();
    }
    if (button.dataset.group) {
      group = button.dataset.group;
      select('group', group);
      loadHistory();
    }
  });
  for (const input of page.querySelectorAll('[data-date]')) input.addEventListener('change', loadHistory);
  renderSignal();
  showPanel(new URLSearchParams(location.search).get('view') === 'history' ? 'history' : 'recent');
})();
