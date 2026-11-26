"""Open story-watch windows for the floor, read-only: each story guess (narrative.db guesses, source 'story', run_id = news_id) still inside its
window, with the launches matched to it (exact or fuzzy). A missing or unreadable store reads unknown."""
from contextlib import closing
from pathlib import Path
import sqlite3

LIMIT = 50


def windows(path, *, now, limit=LIMIT):
    if not path or not Path(path).is_file():
        return dict(state='unknown', reason='narrative_db_missing', rows=[], limited=False)
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
            raw = conn.execute("SELECT guess_id,run_id,rationale,theme_id,known_at,expires_at FROM guesses WHERE source='story' AND known_at<=? AND expires_at>? "
                               "ORDER BY known_at DESC LIMIT ?", (now, now, limit + 1)).fetchall()
            rows = []
            for gid, news_id, title, theme, start, until in raw[:limit]:
                hits = conn.execute("SELECT m.network_id,m.mint,l.name,l.symbol,l.first_seen_known_at,m.guess_age_s,m.match_kind FROM matches m "
                                    "LEFT JOIN launches l ON l.network_id=m.network_id AND l.mint=m.mint WHERE m.guess_id=? AND m.match_kind IN ('exact','fuzzy') "
                                    "ORDER BY m.matched_at DESC LIMIT 20", (gid,)).fetchall()
                rows.append(dict(news_id=news_id, title=title, name=theme.split(':', 1)[1] if isinstance(theme, str) and ':' in theme else theme,
                                 watch_started_at=start, watch_until=until, remaining_s=round(until - now),
                                 launches=[dict(network_id=n, mint=m, name=nm, symbol=sym, seen_at=seen, latency_s=lat, match_kind=kind) for n, m, nm, sym, seen, lat, kind in hits]))
    except sqlite3.Error as exc:
        return dict(state='unknown', reason='narrative_unreadable:' + type(exc).__name__, rows=[], limited=False)
    return dict(state='known', rows=rows, limited=len(raw) > limit)
