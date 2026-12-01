from test_desk_plugin import call, fake_brain, seat, brain_calls


def test_dossier_write_uses_brain_entity_episode_and_evidence(tmp_path, monkeypatch):
    cfg, log = fake_brain(tmp_path)
    t = seat(tmp_path, monkeypatch, cfg=dict(cfg, role='omo'))
    err, _ = call(t, 'brain_dossier_write', kind='trader', identity='alice',
                  statement='original research preceded three profitable calls',
                  epistemic='observation', evidence=['url:https://example.test/post/1'],
                  relates_to=['concept:project:foo'])
    assert not err
    got = brain_calls(log)
    assert got[0][0:4] == ['episode', '--role', 'omo', '--kind']
    assert got[1][0:8] == ['write', '--role', 'omo', '--kind', 'finding', '--entity', 'concept:trader:alice', '--entity']
    assert '--evidence' in got[1] and 'url:https://example.test/post/1' in got[1]
    assert 'epistemic' in got[1][-1] and 'relationships' in got[1][-1]


def test_dossier_rejects_unknown_epistemic_before_brain(tmp_path, monkeypatch):
    cfg, log = fake_brain(tmp_path)
    t = seat(tmp_path, monkeypatch, cfg=dict(cfg, role='omo'))
    err, doc = call(t, 'brain_dossier_write', kind='project', identity='foo', statement='x', epistemic='opinion')
    assert err and doc['reason'] == 'epistemic_invalid'
    assert brain_calls(log) == []


def test_dossier_read_routes_to_stable_brain_entity(tmp_path, monkeypatch):
    cfg, log = fake_brain(tmp_path, entity=(0, '[unverified] 12345678 finding: trader evidence'))
    t = seat(tmp_path, monkeypatch, cfg=dict(cfg, role='omo'))
    err, text = call(t, 'brain_dossier_read', kind='trader', identity='alice')
    assert not err and '12345678' in text
    assert brain_calls(log) == [['entity', '--', 'concept', 'trader:alice']]
