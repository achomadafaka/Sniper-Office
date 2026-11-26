"""omo's floor card: its fomo heat and top-3 shortlist, parsed from the workspace text the seat host already publishes (NOTEBOOK.md tail and the
SHORTLIST.md pin). Read-only and local: no provider or network call. Formats are the ones omo's prompt pins:
  NOTEBOOK.md  `OMO <UTC ISO time> fomo=<0-100> ...`   (the newest such line counts)
  SHORTLIST.md `<rank>. $<TICKER> [<mint>] <buying|stalking|holding|pass> - <note>`"""
import re
from datetime import datetime

ROLE = 'omo'
HEAT = re.compile(r'^OMO\s+(\S+)\s+fomo\s*=\s*(\d{1,3})\b', re.M)
ENTRY = re.compile(r'^\s*(\d)\.\s*\$?([A-Za-z0-9]{1,16})\s+(?:([1-9A-HJ-NP-Za-km-z]{32,44})\s+)?(?:-\s*)?(buying|stalking|holding|pass)\b\s*[-—:]?\s*(.*)$', re.M)


def _at(stamp, fallback):
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
    except (ValueError, AttributeError):
        return fallback


def card(workspace):
    ws = workspace if isinstance(workspace, dict) else {}
    marks = ws.get('marks') if isinstance(ws.get('marks'), dict) else {}
    tail = ws.get('notebook_tail') if isinstance(ws.get('notebook_tail'), str) else ''
    # the OMO heat line opens each long notebook entry, so it is usually outside the 1200-byte tail: the host publishes it as a mark
    text, pins = '\n'.join([tail] + [v for v in (marks.get('OMO'),) if isinstance(v, str)]) or None, ws.get('pins') if isinstance(ws.get('pins'), dict) else {}
    heat = at = None
    if isinstance(text, str):
        hits = list(HEAT.finditer(text))
        if hits and 0 <= int(hits[-1].group(2)) <= 100:
            heat, at = int(hits[-1].group(2)), _at(hits[-1].group(1), ws.get('at'))
    raw = pins.get('SHORTLIST.md')
    shortlist = None
    if isinstance(raw, str):
        rows = sorted(ENTRY.finditer(raw), key=lambda m: int(m.group(1)))[:3]
        shortlist = [dict(symbol=m.group(2).upper(), mint=m.group(3), verdict=m.group(4), note=m.group(5).strip()[:200]) for m in rows]
    return dict(fomo_heat=heat, fomo_heat_at=at, shortlist=shortlist)


def decorate(doc):
    """Adds `omo` to omo's desk_now row in place. Never raises: on any failure the doc is left as built and doc['omo'] says unknown."""
    try:
        for row in ((doc or {}).get('desk_now') or {}).get('seats') or []:
            if isinstance(row, dict) and row.get('role') == ROLE:
                row['omo'] = card(row.get('workspace'))
    except Exception as exc:     # the floor's one read must not fail over a card
        if isinstance(doc, dict):
            doc['omo'] = dict(state='unknown', reason=type(exc).__name__)
    return None
