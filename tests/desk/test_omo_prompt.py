import json

from sniper_office.services.omo_hold_reviews import parse
from sniper_office.services.omo_prompt import HELD_REVIEWS, SYSTEM


def test_persona_reads_narrative_participants_and_value_from_supplied_evidence():
    _, heading, tail = SYSTEM.partition('NARRATIVE, CROWD, AND VALUE\n')
    assert heading
    persona = ' '.join(tail.split('\n\n', 1)[0].split())

    for stage in ('birth', 'insiders and KOLs loading', 'KOL wave', 'retail FOMO', 'exhaustion', 'bagholders'):
        assert stage in persona
    assert 'what observable would move it to the next stage' in persona
    assert 'how retail and whales are reacting' in persona
    assert 'who provides exit liquidity for whom' in persona
    assert all(field in persona for field in ('site', 'repo', 'launchpad', 'contract facts', 'comparable peers'))
    assert 'use supplied evidence only' in persona.lower()
    assert 'label inference as inference' in persona.lower()


def test_persona_tests_coordination_without_buying_on_a_theory():
    _, heading, tail = SYSTEM.partition('NARRATIVE, CROWD, AND VALUE\n')
    assert heading
    persona = ' '.join(tail.split('\n\n', 1)[0].split())

    for sign in ('bundled launch', 'linked or same-funded wallets', 'paid boosts with no socials',
                 'posting waves from fresh or green accounts', 'top-10 concentration'):
        assert sign in persona
    assert 'what observable would confirm or clear it' in persona
    assert 'A theory may justify a pass or stalk. A theory alone never justifies a buy.' in persona


def test_held_review_reply_example_has_every_required_field_even_with_missing_evidence():
    raw = next((line for line in HELD_REVIEWS.splitlines() if line.startswith('{')), '{}')
    example = json.loads(raw)
    assert list(example) == ['position_reviews', 'verdicts']
    review, = example['position_reviews']
    answers = parse(example['position_reviews'], [dict(order_id=review['order_id'])])
    assert answers[review['order_id']]['comparison'] == review['comparison']
    assert 'unknown' in review['comparison']
    assert 'has_forecast is false' in HELD_REVIEWS and 'forecast is required' in HELD_REVIEWS
    assert 'horizon_min' in review['forecast'] and 'stop_price_usd' in review['forecast']
