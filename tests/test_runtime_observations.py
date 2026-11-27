"""Offline producer contracts: no provider, clock file or service."""
import importlib

import pytest

from sniper_office import broker as B, capabilities as C, store as S


@pytest.fixture
def db(tmp_path):
    conn = S.open_store(tmp_path / 'office.db')
    try:
        yield conn
    finally:
        conn.close()


def observations():
    return importlib.import_module('sniper_office.runtime_observations')


def receipt(conn, *, kind='memo.commit', actor='alice', at=900., refs=None, **extra):
    return S.append(conn, 'receipts', dict(kind=kind, actor_id=actor, known_at=at,
        outcome='success', refs=[] if refs is None else refs, **extra))


def test_additive_typed_tables_indexes_and_update_fence(db):
    required = {
        'model_calls':{'seq','call_id','actor_id','generation','turn_id','decision_id','requested_provider',
            'requested_model','served_provider','served_model','started_at','ended_at','latency_s','outcome',
            'reason','input_tokens','output_tokens','cached_tokens','cost_usd','usage_state','cost_basis'},
        'handoff_events':{'seq','event_id','at','from_actor_id','to_actor_id','from_record_kind',
            'from_record_id','to_record_kind','to_record_id','decision_id','order_id','kind','public_summary'},
    }
    for table, fields in required.items():
        assert fields <= {r[1] for r in db.execute('PRAGMA table_info('+table+')')}
    indexes = {r[0]:r[1] for r in db.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}
    assert any('(actor_id, ended_at, call_id)' in sql for sql in indexes.values())
    assert any('(ended_at, call_id)' in sql for sql in indexes.values())
    assert any('(at, event_id)' in sql for sql in indexes.values())
    assert any('(from_actor_id, at)' in sql for sql in indexes.values())
    assert any('(to_actor_id, at)' in sql for sql in indexes.values())
    db.execute("INSERT INTO model_calls(call_id,actor_id,generation,turn_id,requested_provider,requested_model,outcome,usage_state,cost_basis)"
               " VALUES('one','head',1,'turn','claude','m','success','known','unknown')")
    with pytest.raises(Exception, match='insert_only'):
        db.execute("UPDATE model_calls SET outcome='invalid'")


def test_typed_reference_validation(db):
    O = observations()
    first = receipt(db)
    refs = [{'kind':'memo','receipt_id':first}]
    assert O.validate_refs(db,refs,before=1000.)==refs


@pytest.mark.parametrize('bad',['missing','wrong_kind','future','private','malformed'])
def test_reference_requires_known_public_kind_and_prior_receipt(db,bad):
    O = observations()
    key = receipt(db,at=1001. if bad=='future' else 900.,
                  evaluation_derived=bad=='private')
    ref = {'kind':'proposal' if bad=='wrong_kind' else 'memo',
           'receipt_id':'0'*64 if bad=='missing' else key}
    if bad=='malformed':ref['memo']='SECRET'
    with pytest.raises(ValueError):O.validate_refs(db,[ref],before=1000.)


def test_broker_refuses_unknown_typed_reference_before_persisting_it(db):
    cut={'basis':'corrected_utc','receipt_cut':1000.,'knowledge_cut':1000.,'slot_cut':None,
         'clock_sample':{'corrected_utc':1000.,'offset_s':0.}}
    ctx=C.Context('reviewer','reviewer','pilot-floor',1,'d',dict(cut,slot_cut=10))
    bad={'kind':'memo','receipt_id':'0'*64}
    tool=B.Tool(lambda args,c:B.ToolResult({'memo':'public'}, {},None,[bad],'observed'),{},'test')
    broker=B.Broker(db,None,{'decision.bundle':tool},generation_check=lambda _:True)
    result=broker.execute(B.ToolRequest('reviewer','decision.bundle',{},'d',ctx.cut),context=ctx)
    assert result.outcome=='refused' and result.source_refs==[]
    assert '0'*64 not in db.execute('SELECT payload_json FROM receipts').fetchone()[0]
