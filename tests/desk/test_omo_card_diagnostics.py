import json
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for floor renderer test')
def test_omo_cycle_diagnostics_show_thesis_facts_and_omit_legacy_heat():
    script = (Path(__file__).resolve().parents[2] / 'floor/static/office-desk.js').read_text()
    start = script.index('  function omoCycleDiagnostics(')
    end = script.index('  function paintLatestOmoCycle(', start)
    js = """
const el = (tag, text) => tag === 'details' ? {append(...rows) { this.rows = rows; }} : text;
const clean = value => typeof value === 'string' ? value.trim() : '';
const cycleRows = rows => Array.isArray(rows) ? rows : [];
const cycleToken = row => row.symbol ?? row.mint;
"""
    js += script[start:end]
    js += """
const warnings = [
  {id: 'crowd_heat', pass: true, detail: 'would_block:high', heat: 100},
  {id: 'crowd_heat', pass: true, detail: 'would_block:unknown', heat: null},
  {id: 'crowd_heat', pass: false, detail: 'outside range', heat: 99},
  {id: 'other', pass: true, detail: 'would_block:other', heat: 99},
];
const cycle = {id: 19, candidate_source_counts: {
  j7_armed: 2, j7_watch: 1, j7_tracked: 5, screen: 4, trigger: 2, scanner: 3
}, verdicts: [{network: 'sol', mint: 'abc', symbol: 'COIN'}],
orders: [{network: 'sol', mint: 'abc', rules: warnings}, {network: 'base', mint: 'def'}],
evidence_receipts: [
  {network: 'sol', symbol: 'COIN', fomo_theses: {state: 'known', count: 0},
   thesis_facts: {state: 'known', theses_15m: 0, theses_60m: 'at least 2', theses_all_time: 'at least 12'},
   traders: 3, story_matches: 0, research: true, web: false, dossier: true},
  {network: 'base', symbol: 'OTHER', fomo_theses: {state: 'refused', count: null, reason: 'rate limited'},
   traders: null, story_matches: null, research: false, web: true, dossier: false}
]};
console.log(JSON.stringify([omoCycleDiagnostics(cycle), omoCycleDiagnostics({id: 18})]));
"""
    rendered, legacy = json.loads(subprocess.check_output(['node', '-e', js], text=True))
    assert rendered == [
        'Normal cycle 19 · Candidates: J7 armed 2 · J7 watch 1 · J7 tracked 5 · Screen 4 · Trigger 2 · Scanner 3',
        {'rows': [
            'Evidence by coin (2)',
            'COIN · sol · FOMO theses 15m 0 / 60m at least 2 / all-time at least 12 · Traders 3 · Story matches 0 · Included: Research, Dossier',
            'OTHER · base · FOMO theses refused (rate limited) · Traders unknown · Story matches unknown · Included: Web',
        ]},
    ]
    assert legacy == []


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for floor renderer test')
def test_buying_uses_its_own_order_outcome_in_the_cycle_labels():
    script = (Path(__file__).resolve().parents[2] / 'floor/static/office-desk.js').read_text()
    start = script.index('  function cycleVerdictLabel(')
    end = script.index('  function paintPipelineFigure(', start)
    js = """
const el = (_, text) => text;
const clean = value => typeof value === 'string' ? value.trim() : '';
const humanValue = value => clean(value).replaceAll('_', ' ');
const cycleRows = rows => Array.isArray(rows) ? rows : [];
const cycleToken = row => row.symbol ?? row.mint;
const statement = input => input;
const visibleOmoReason = input => input;
const omoPipeline = () => ({state: 'running'});
const cycleOutcome = () => 'completed';
const runtimeText = () => 'Running';
"""
    js += script[start:end]
    js += """
const cycle = {verdicts: [
  {network: 'bsc', mint: '0xAB', status: 'buying', symbol: 'GANG'},
  {network: 'base', mint: '0xab', status: 'buying', symbol: 'OTHER'},
  {network: 'solana', mint: 'SOL', status: 'buying', symbol: 'MISSING'},
  {network: 'solana', mint: 'WATCH', status: 'stalking', symbol: 'WATCH'},
  {order_id: 'held', status: 'hold', symbol: 'HELD'},
  {order_id: 'unreviewed', status: 'ungraded', symbol: 'UNREVIEWED', reason: 'model_omitted_position_review'},
  {order_id: 'recent', status: 'ungraded', symbol: 'RECENT', reason: 'position_review_not_due'},
  {status: 'ungraded', symbol: 'UNGRADED', reason: 'model_omitted_verdict'},
  {order_id: 'first', status: 'sell', symbol: 'SAME'},
  {order_id: 'second', status: 'sell', symbol: 'SAME'},
], orders: [
  {network: 'base', mint: '0xab', state: 'queued'},
  {network: 'bsc', mint: '0xab', state: 'refused', reason: 'rug_check_unknown:round_trip_loss_pct'},
], held_reviews: {results: [
  {order_id: 'second', exit: {state: 'refused', reason: 'position_changed'}},
  {order_id: 'first', exit: {state: 'queued'}},
]}};
const reasons = cycle.verdicts.map(v => cycleVerdictReason(v, cycle.held_reviews));
const legacy = [cycleVerdictLabel(cycle.verdicts[5], [], {due: 0}), cycleVerdictReason(cycle.verdicts[5], {due: 0})];
console.log(JSON.stringify([cycle.verdicts.map(v => cycleVerdictLabel(v, cycle.orders, cycle.held_reviews)), pipelineFigureRow(cycle).actions, reasons, legacy]));
"""
    labels, actions, reasons, legacy = json.loads(subprocess.check_output(['node', '-e', js], text=True))
    assert labels == ['Buying → refused: sell test unknown', 'Buying → queued', 'Buying → no order recorded', 'Stalking',
                      'Hold', 'Position review unavailable', 'Review not due', 'Verdict unavailable', 'Sell → exit queued',
                      'Sell → exit refused: position changed']
    assert reasons[5:8] == ['No valid hold or sell review returned.', 'A recent position review is on file.', 'model_omitted_verdict']
    assert legacy == ['Review not due', 'A recent position review is on file.']
    assert '1 buying → refused: sell test unknown' in actions[-1]
    assert '1 buying → queued' in actions[-1] and '1 buying → no order recorded' in actions[-1]
    assert '1 hold' in actions[-1] and '1 sell → exit queued' in actions[-1] and '1 sell → exit refused' in actions[-1]


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for floor renderer test')
def test_position_chart_shows_advisory_levels_horizon_and_missing_target():
    script = (Path(__file__).resolve().parents[2] / 'floor/static/office-desk.js').read_text()
    start = script.index('  function heldDuration(')
    end = script.index('  const openCharts', start)
    js = '''
class Node {
  constructor(text) { this.text = text; this.children = []; this.dataset = {}; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  cloneNode() { return this; }
  contains() { return false; }
  querySelectorAll() { return []; }
  setAttribute() {}
  get childElementCount() { return this.children.length; }
}
const el = (_, text) => new Node(text);
const cycleRows = rows => Array.isArray(rows) ? rows : [];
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
  positionChart({node, row, payload: {kind: 'paper', status: 'open', points: [[120, .04]], levels: {stop: .01}, forecast}});
  out.push(text(node).replace(/\s+/g, ' '));
}
console.log(JSON.stringify([out, plots]));
'''
    rendered, plots = json.loads(subprocess.check_output(['node', '-e', js], text=True))
    assert 'Forecast target $0.06' in rendered[0] and 'Forecast stop $0.02' in rendered[0]
    assert 'Horizon 15 min' in rendered[0] and '10 min left' in rendered[0]
    assert ['Stop', .01, 'stop'] in plots[0] and ['Forecast stop', .02, 'forecast-stop'] in plots[0]
    assert 'No target set' in rendered[1] and 'Forecast stop' not in rendered[1]
