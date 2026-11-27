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
