import json
import shutil
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / 'floor/static/office-desk.js'


def test_floor_has_no_retired_omo_live_panels_or_fetches():
    script = SCRIPT.read_text()
    for token in ('hasOmoDesk', 'od-omo-', 'data-omo-', 'omo-cycles', 'omo-book', 'omo-misses', 'book_id=omo-1'):
        assert token not in script


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for floor renderer test')
def test_historical_omo_closes_remain_in_the_general_history_only():
    script = SCRIPT.read_text()
    start = script.index('  function coinPosition(')
    end = script.index('  function equityChart(', start)
    js = '''
const marketBooks = [], activeRoles = () => new Set(), add = (rows, field) => rows.reduce((n,row) => n+row[field], 0);
const window = {OfficeNames:{text: (network,mint) => mint}, OfficeAdapter:{isVoidedOrder: row => Boolean(row.voided_at)},
  OfficeLive:{state:()=>({books:[{book_id:'omo-1'}]})}};
const data = {floor:{capital:[{kind:'initial',book_id:'omo-1',_source:'ledger',usd:1000}]},sources:{orders:{state:'known',rows:[
  {order_id:'old',book_id:'omo-1',_source:'ledger',state:'closed',mint:'AAA',spend_usd:10,exit_usd:12,costs_usd:.1,closed_at:200},
  {order_id:'open',book_id:'omo-1',_source:'ledger',state:'open',mint:'BBB',spend_usd:10},
  {order_id:'void',book_id:'omo-1',_source:'ledger',state:'closed',mint:'CCC',spend_usd:5,exit_usd:6,voided_at:250,closed_at:225},
]}}};
'''
    js += script[start:end]
    js += '''
const books = paperBooks(true);
console.log(JSON.stringify([books, closedTrades(books), closedTrades(books, true)]));
'''
    books, scoped, history = json.loads(subprocess.check_output(['node', '-e', js], text=True))
    assert books == scoped == []
    assert [(row['id'], row['bookId'], row['voided']) for row in history] == [
        ('void', 'omo-1', True), ('old', 'omo-1', False),
    ]
    assert history[1]['net'] == pytest.approx(1.9)


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for floor renderer test')
def test_position_chart_preserves_real_rails_and_ignores_retired_advisories():
    script = SCRIPT.read_text()
    start = script.index('  function heldDuration(')
    end = script.index('  const openCharts', start)
    js = '''
class Node {
  constructor(text) { this.text = text; this.children = []; this.dataset = {}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  contains() { return false; }
  querySelectorAll() { return []; }
  setAttribute() {}
  get childElementCount() { return this.children.length; }
}
const el = (_, text) => new Node(text);
const priceCell = value => '$' + value;
const floorTime = () => '';
const pnlAmount = () => '', returnPct = () => '', pnlTone = () => '', liveChip = () => '';
const chartTimeframes = [], document = {activeElement: null};
const plots = [];
const positionPlot = (_, levels) => (plots.push(levels), new Node('plot'));
Date.now = () => 200000;
'''
    js += script[start:end]
    js += r'''
const text = node => node instanceof Node ? [node.text, ...node.children.map(text)].filter(Boolean).join(' ') : node;
const row = {label: 'Example', opened: 100, entryPrice: .025};
const out = [];
for (const forecast of [
  {state: 'known', target_price_usd: .06, stop_price_usd: .02, horizon_min: 15, horizon_ends_at: 800},
  {state: 'missing'},
]) {
  const node = new Node();
  positionChart({node, row, payload: {kind: 'paper', status: 'open', points: [[120, .04]], levels: {stop: .01, target: .07}, forecast}});
  out.push(text(node).replace(/\s+/g, ' '));
}
console.log(JSON.stringify([out, plots]));
'''
    rendered, plots = json.loads(subprocess.check_output(['node', '-e', js], text=True))
    assert all('Forecast' not in row and 'Horizon' not in row and 'No target set' not in row for row in rendered)
    assert all(['Stop', .01, 'stop'] in rails and ['Target', .07, 'target'] in rails for rails in plots)
    assert all(not any(kind.startswith('forecast-') for _, _, kind in rails) for rails in plots)
