from sniper_office.services.omo_prompt import SYSTEM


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
