"""Rank headline-only leads for Scout, without assigning a token identity."""

import re

from .router import meme_proposal

ENTITIES = (
    ('Elon Musk', 'Musk'),
    ('Donald Trump', 'Trump'),
    ('Taylor Swift', None),
    ('Jeff Bezos', 'Bezos'),
    ('Mark Zuckerberg', 'Zuckerberg'),
    ('Sam Altman', 'Altman'),
    ('Jensen Huang', None),
    ('Cristiano Ronaldo', 'Ronaldo'),
    ('Lionel Messi', 'Messi'),
    ('LeBron James', None),
    ('Kanye West', None),
    ('MrBeast', None),
    ('OpenAI', None),
    ('SpaceX', None),
    ('Tesla', None),
)
ENTITY_PATTERNS = tuple(
    (name, re.compile(r'\b' + re.escape(term) + r'\b', re.I), strength)
    for name, alias in ENTITIES for term, strength in ((name, 55), (alias, 40)) if term
)


def _meme_why(note):
    sentence = re.split(r'[.!?]\s+', ' '.join(note.split()), maxsplit=1)[0]
    if (not sentence or len(sentence) > 140
            or re.search(r'\b(?:publisher|fetch(?:ed)?|page)\s*[:=]?\s*\d|\d{9,}|'
                         r'\b[0-9a-f]{12,}\b|\b[A-Za-z0-9]{25,}\b|https?://', sentence, re.I)):
        return 'A seat marked this story as a meme candidate.'
    return sentence.rstrip('.!?') + '.'


def meme_candidates(feed, now, n=5, *, since_s=None):
    """Rank distinct stories by the latest seat verdict, falling back to validated rules."""
    rows = feed.execute("""
        SELECT r.*, n.title, n.source, n.url, n.published, n.fetched_at
        FROM mk_routes r JOIN mk_news n USING(news_id)
        WHERE r.room='memes' AND n.dup_of IS NULL AND (? IS NULL OR n.fetched_at>=?)
        ORDER BY r.classifier LIKE 'seat:%' DESC, r.routed_at DESC, r.id DESC
    """, (since_s, now - since_s if since_s is not None else None))
    candidates, seen = [], set()
    for row in rows:
        news_id = row['news_id']
        if news_id in seen:
            continue
        seen.add(news_id)
        seat = row['classifier'].startswith('seat:')
        note = row['reason']
        if seat and (row['score'] <= 20 or re.search(r"\bnot (?:a |an )?meme\b", note, re.I)):
            continue
        rule = meme_proposal(row['title'], row['source'])
        name = ((row['meme_name'] or '').strip() if seat else '') or (rule['name'] if rule else '')
        if not name:
            continue
        candidates.append(dict(news_id=news_id, title=row['title'], source=row['source'],
                               score=row['score'] if seat else rule['score'], name=name,
                               ticker=row['meme_ticker'] if seat else None,
                               why=_meme_why(note) if seat else rule['why'], why_full=note,
                               age_s=round(now - row['fetched_at']), proposed_by=row['classifier'],
                               url=row['url'], published=row['published'], fetched_at=row['fetched_at']))
    return sorted(candidates, key=lambda row: (-row['score'], row['age_s'], row['news_id']))[:n]


def story_leads(feed, now, *, since_s=86400, limit=5):
    """Rank recent canonical headlines by listed entity, distinct feed sources, and age."""
    since = now - max(1, min(since_s, 86400))
    sql = """
        WITH coverage AS (
            SELECT COALESCE(dup_of, news_id) AS story_id, COUNT(DISTINCT source) AS source_count
            FROM mk_news WHERE fetched_at BETWEEN ? AND ? GROUP BY story_id
        )
        SELECT n.news_id, n.title, n.source, n.url, n.published, n.fetched_at,
               c.source_count, v.meme_name, v.score, v.reason
        FROM mk_news n JOIN coverage c ON c.story_id=n.news_id
        LEFT JOIN mk_routes v ON v.id=(
            SELECT r.id FROM mk_routes r WHERE r.news_id=n.news_id AND r.room='memes'
              AND r.classifier LIKE 'seat:%' AND r.routed_at<=?
            ORDER BY r.routed_at DESC,r.id DESC LIMIT 1
        )
        WHERE n.dup_of IS NULL AND n.fetched_at BETWEEN ? AND ?
    """
    ranked = []
    for row in feed.execute(sql, (since, now, now, since, now)):
        title = row['title']
        entities = [(strength, name) for name, pattern, strength in ENTITY_PATTERNS if pattern.search(title)]
        if not entities:
            continue
        if (row['score'] is not None and (row['score'] <= 20 or re.search(r'\bnot (?:a |an )?meme\b', row['reason'], re.I))
                or (row['meme_name'] or '').strip() or meme_proposal(title, row['source'])):
            continue
        published = row['published']
        at = published if published is not None and 0 < published <= now else row['fetched_at']
        if at < since:
            continue
        age_s = round(now - at)
        strength, entity = max(entities)
        source_count = row['source_count']
        score = round(strength + min(20, 5 * (source_count - 1)) + 25 * (1 - age_s / 86400), 1)
        ranked.append(dict(news_id=row['news_id'], title=title, source=row['source'], url=row['url'],
                           entity=entity, entity_strength=strength, source_count=source_count,
                           age_s=age_s, age_basis='published' if at == published else 'fetched',
                           score=score))
    return sorted(ranked, key=lambda row: (-row['score'], row['age_s'], row['news_id']))[:max(0, min(limit, 5))]
