from pathlib import Path

from sniper_office import ui
from sniper_office.desk import omo_card as OC

MINT = 'So1aMint' + '1' * 36


def doc(notebook, shortlist=None, role='omo', at=100.):
    return dict(desk_now=dict(seats=[dict(role=role, workspace=dict(at=at, notebook_tail=notebook, pins={'SHORTLIST.md': shortlist} if shortlist is not None else {}))]))


def test_the_last_fomo_line_and_the_top_three_shortlist_entries():
    d = doc('OMO 2026-11-26T13:00:00Z fomo=40 dead tape\nOMO 2026-11-26T13:05:00Z fomo=72 everyone chasing',
            '1. $ABC %s stalking - buyers led the hour\n2. $DEF %s buying - base held\n3. $GHI - pass - nobody behind it\n4. $JKL %s stalking - x' % (MINT, MINT, MINT))
    OC.decorate(d)
    omo = d['desk_now']['seats'][0]['omo']
    assert omo['fomo_heat'] == 72 and omo['fomo_heat_at'] == 1795698300.0
    assert omo['shortlist'] == [dict(symbol='ABC', mint=MINT, verdict='stalking', note='buyers led the hour'), dict(symbol='DEF', mint=MINT, verdict='buying', note='base held'),
                                dict(symbol='GHI', mint=None, verdict='pass', note='nobody behind it')]


def test_missing_files_read_null_and_other_seats_are_untouched():
    d = doc('no heat here', None)
    d['desk_now']['seats'].append(dict(role='coach', workspace=None))
    OC.decorate(d)
    assert d['desk_now']['seats'][0]['omo'] == dict(fomo_heat=None, fomo_heat_at=None, shortlist=None) and 'omo' not in d['desk_now']['seats'][1]
    assert OC.decorate(dict(desk_now=None)) is None and OC.decorate({}) is None


def test_a_heat_out_of_range_is_null_and_a_broken_doc_never_raises():
    d = doc('OMO x fomo=140')
    OC.decorate(d)
    assert d['desk_now']['seats'][0]['omo']['fomo_heat'] is None
    bad = dict(desk_now=dict(seats=[dict(role='omo', workspace=dict(at='x', notebook_tail=5, pins=7))]))
    OC.decorate(bad)
    assert bad['desk_now']['seats'][0]['omo'] == dict(fomo_heat=None, fomo_heat_at=None, shortlist=None) and 'omo' not in bad


def test_an_exception_leaves_the_doc_and_says_unknown(monkeypatch):
    monkeypatch.setattr(OC, 'card', lambda ws: 1 / 0)
    d = doc('OMO x fomo=10')
    OC.decorate(d)
    assert d['omo'] == dict(state='unknown', reason='ZeroDivisionError') and 'omo' not in d['desk_now']['seats'][0]


def test_the_heat_line_counts_when_only_the_host_mark_carries_it():
    # omo writes `OMO <time> fomo=N` first, then ~10 kB of verdict lines: the 1200-byte tail never holds the heat line.
    ws = dict(at=1.0, notebook_tail='mint:abc pass checks=6 entry=... ' * 30, pins={}, marks={'OMO': 'OMO 2026-11-26T14:48:25Z fomo=20 basis=20 stored passes'})
    doc = OC.card(ws)
    assert doc['fomo_heat'] == 20 and doc['fomo_heat_at'] is not None
    assert OC.card(dict(ws, marks={}))['fomo_heat'] is None


def test_floor_newsroom_keeps_historic_seat_without_omo_decoration(tmp_path):
    floor_dir = Path(__file__).resolve().parents[2] / 'floor'
    _, _, _, hook = ui.floor_routes(floor_dir, dict(office_db=str(tmp_path / 'office.db')))
    newsroom = doc('OMO 2026-11-26T13:05:00Z fomo=72 everyone chasing')
    ui.apply_newsroom_extra(hook, newsroom)
    assert newsroom['desk_now']['seats'][0]['role'] == 'omo'
    assert 'omo' not in newsroom['desk_now']['seats'][0]
