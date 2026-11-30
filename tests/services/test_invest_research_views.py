from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sniper_office.desk.invest_runs import ACTOR
from sniper_office.seat_host import Seat
from sniper_office.services import invest_receipts as R, invest_thesis as T
from sniper_office.services import invest_research_views as V
from sniper_office.services import invest_workspace as W


MINT = '0x' + 'ab' * 20
HOSTILE = '<script>alert(1)</script>'


@pytest.fixture
def journal(tmp_path):
    path = tmp_path/'journal.db'
    with closing(sqlite3.connect(path)) as conn, conn:
        T.ensure_schema(conn)
        rid = R.record(conn, actor_id=ACTOR, kind='web', source_url='https://publisher.example/item', text=HOSTILE,
                       now=99, query={}, scope={'network':'bsc','mint':MINT}, http_status=200)
        for seq, score in enumerate((20,None,40),1):
            doc = {**T.watch_example(), 'identity':{'name':HOSTILE,'ticker':'DEMO'}, 'reason':HOSTILE,
                   'claims':[{'id':'C1','text':HOSTILE,'label':'inference','status':'uncertain','citations':[{'receipt':rid}]}],
                   'milestones':[], 'traders':[]}
            conn.execute('INSERT INTO invest_theses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                         ('bsc',MINT,seq,100+seq,ACTOR,'unknown','trade','watch','watch',score,HOSTILE,json.dumps(doc)))
    return path


def test_research_list_tracks_previous_scored_revision_and_filters(journal):
    page = V.theses(journal, ACTOR, now=110, network='bsc', action='watch', score_min=40)
    [row] = page['rows']
    assert row['conviction'] == 40 and row['delta'] == 20 and row['revisions'] == 3
    assert row['thesis_buy_block'] == 'buy_revision_required'
    assert not V.theses(journal, ACTOR, now=110, network='bsc', score_min=41)['rows']
    with V.reader(journal) as db:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('CREATE TABLE forbidden (id TEXT)')


def test_detail_renders_hostile_text_as_text_and_keeps_safe_source_links(journal):
    page = V.detail(journal, ACTOR, 'bsc', MINT, now=110)
    output = V.detail_html(page, [])
    assert HOSTILE not in output and '&lt;script&gt;alert(1)&lt;/script&gt;' in output
    assert 'https://publisher.example/item' in output and 'rel="noopener noreferrer"' in output
    assert V.safe_href('javascript:alert(1)') is None and V.safe_href('https://secret@example.com/item') is None
    assert V.safe_href('https://publisher.example/item?id=7&session=example') == 'https://publisher.example/item?id=7'
    assert 'Raw JSON' in output and 'Revision history' in output


def test_workspace_is_confined_and_bounded(tmp_path):
    root = tmp_path/'workspace'
    root.mkdir()
    (root/'.env').write_text('fixture only')
    (root/'hidden.env').write_text('fixture only')
    (root/'notes.md').write_text('# Topic\n' + HOSTILE + '\n![image](https://img.example/demo)')
    (root/'large.txt').write_bytes(b'x'*(W.FILE_BYTES+1))
    outside = tmp_path/'outside.txt'
    outside.write_text('outside workspace')
    (root/'out.txt').symlink_to(outside)
    (root/'out_dir').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises((ValueError,OSError)):
        W.parts('../outside.txt')
    snapshot = W.capture(root)
    assert snapshot['truncated'] and list(snapshot['files']) == ['notes.md']
    rendered = V.markdown(snapshot['files']['notes.md'])
    assert '<h2>Topic</h2>' in rendered and HOSTILE not in rendered and '<img' not in rendered


def test_workspace_snapshot_is_private_and_bound_to_actor(tmp_path):
    root=tmp_path/'workspace'
    root.mkdir()
    office=tmp_path/'office.db'
    (root/'notes.md').write_text('Project notes\napi_key=fixture_private_value')
    (root/'analysis.py').write_text('not a projected text or markdown file')
    (root/'secrets.txt').write_text('fixture only')
    (root/'link.txt').symlink_to(root/'notes.md')
    data=W.capture(root)
    assert list(data['files'])==['notes.md'] and 'fixture_private_value' not in data['files']['notes.md']
    W.publish(office,ACTOR,100,json.dumps(data).encode())
    assert W.load(office,ACTOR)['files']==data['files'] and W.load(office,'other') is None
    path=W.snapshot_root(office)/W.FILENAME
    assert path.stat().st_mode & 0o777==0o600
    assert path.parent.stat().st_mode & 0o777==0o700
    W.publish(office,ACTOR,101,b'{"files":{"notes.md":"replacement"},"truncated":false}')
    assert W.load(office,ACTOR)['at']==101 and W.load(office,ACTOR)['files']=={'notes.md':'replacement'}
    with pytest.raises(ValueError):
        W.publish(office,ACTOR,102,b'{"files":{"../outside.txt":"hostile"},"truncated":false}')
    assert W.load(office,ACTOR)['at']==101


def test_snapshot_cannot_exceed_total_budget_or_read_a_link(tmp_path):
    root=tmp_path/'workspace'
    root.mkdir()
    for i in range(12):
        (root/f'note-{i}.txt').write_text('x'*W.FILE_BYTES)
    snapshot=W.capture(root)
    assert snapshot['truncated'] and sum(map(len,snapshot['files'].values()))==W.TOTAL_BYTES
    office=tmp_path/'office.db'
    W.publish(office,ACTOR,100,json.dumps(snapshot).encode())
    path=W.snapshot_root(office)/W.FILENAME
    copy=path.with_name('copy')
    path.rename(copy)
    path.symlink_to(copy)
    assert W.load(office,ACTOR) is None
    snapshot['files']['over.md']='x'
    with pytest.raises(ValueError):
        W.publish(office,ACTOR,101,json.dumps(snapshot).encode())


def test_large_handover_gets_a_line_bounded_preview(tmp_path):
    root=tmp_path/'workspace'
    root.mkdir()
    (root/'HANDOVER.md').write_text('# Current notes\n'+'a working note across a complete line.\n'*4000+'end after cap')
    data=W.capture(root)
    assert data['truncated'] and data['truncated_files']==['HANDOVER.md']
    text=data['files']['HANDOVER.md']
    assert text.startswith('# Current notes\n') and text.endswith('\n') and len(text.encode())<=W.FILE_BYTES
    assert 'end after cap' not in text
    office=tmp_path/'office.db'
    W.publish(office,ACTOR,110,json.dumps(data).encode())
    status,html=V._files_html(W.load(office,ACTOR),'HANDOVER.md','',0)
    assert status==200 and 'Preview ends at the file size limit.' in html and 'Current notes' in html


def test_investor_wake_publishes_snapshot_the_pages_use(tmp_path,journal,monkeypatch):
    office=tmp_path/'office.db'
    monkeypatch.setattr(V,'active_actor',lambda _:ACTOR)
    dossier=f'research/bsc/{MINT}.md'
    data=json.dumps(dict(files={dossier:'# Example dossier\n'+HOSTILE},truncated=False)).encode()
    calls=[]

    def sandbox(*argv,**options):
        calls.append(argv)
        return SimpleNamespace(returncode=0,stdout=data if options.get('timeout')==10 else b'')

    seat=SimpleNamespace(cfg={'role':'researcher','office_db':str(office)}, actor=ACTOR, clock=lambda: 109,
                         _in_sandbox=sandbox,_event=lambda *a,**kw:None,_save=lambda:None,state={})
    Seat._publish_workspace(seat)
    assert len(calls)==2 and not W.snapshot_root(office).exists()
    seat.cfg['role']='omo_investor'
    Seat._publish_workspace(seat)
    assert len(calls)==5 and calls[2][-1].endswith('/services/invest_workspace.py')
    status,html=V.page(office,journal,None,{'view':['files'],'file':[dossier]},110)
    assert status==200 and 'Example dossier' in html and HOSTILE not in html
    status,html=V.page(office,journal,None,{'view':['detail'],'network':['bsc'],'mint':[MINT]},110)
    assert status==200 and 'Example dossier' in html and 'Dossier' in html
