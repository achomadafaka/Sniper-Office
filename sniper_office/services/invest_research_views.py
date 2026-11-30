"""Read-only research pages for the active Investor."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from html import escape
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from ..desk import invest_runs, investor
from . import invest_receipts as R, invest_thesis as T, invest_workspace as W


ROUTE = '/investor/research'
ROWS = 40
REVISIONS = 20
DAY = 86400
_PRIVATE_QUERY = re.compile(r'token|key|auth|sig|secret|session|code|password|pass|jwt|cred',re.I)
_LINK = re.compile(r'(?<!!)\[([^\]\n]{1,160})\]\(([^)\s]{1,2000})\)')
_WAKE = re.compile(r'[0-9a-f]{32}')


@contextmanager
def reader(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)) as db:
        db.row_factory = sqlite3.Row
        deadline = time.monotonic()+1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        yield db


def active_actor(office):
    with reader(office) as db:
        rows = db.execute("SELECT actor_id FROM office_v2_roster WHERE role='omo_investor' AND sealed=0 LIMIT 2").fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _object(raw):
    value = json.loads(raw)
    return value if isinstance(value, dict) else {}


def _thesis_row(raw, now):
    result = dict(raw)
    doc = _object(result.pop('doc'))
    identity = doc.get('identity') or {}
    result.update(name=identity.get('name') or 'Unknown project', ticker=identity.get('ticker') or identity.get('symbol'), doc=doc)
    before, score = result.pop('previous_score', None), result['conviction']
    result['delta'] = score-before if type(score) is int and type(before) is int else None
    try:
        recent_buy = result['action'] == 'buy' and 0 <= now-result['at'] <= investor.BUY_AGE_S
        result['thesis_buy_block'] = investor._buy_thesis_refusal(doc if recent_buy else None, result['strategy'], now)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        result['thesis_buy_block'] = 'thesis_unverifiable'
    return result


def theses(path, actor, *, now, network='', action='', thesis_class='', score_min=None, score_max=None, offset=0):
    if (network and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{1,31}', network)
            or action not in ('', *T.ACTIONS) or thesis_class not in ('', *T.CLASSES)
            or any(value is not None and not 0 <= value <= 100 for value in (score_min, score_max))
            or score_min is not None and score_max is not None and score_min > score_max or not 0 <= offset <= 10000):
        raise ValueError('invalid filters')
    with reader(path) as db:
        rows = db.execute('''WITH ranked AS (
            SELECT t.*,count(*) OVER (PARTITION BY network,mint) revisions,
              row_number() OVER (PARTITION BY network,mint ORDER BY seq DESC) position
            FROM invest_theses t WHERE actor_id=:actor AND at<=:now AND (:network='' OR network=:network)
        ) SELECT a.*, (SELECT b.conviction FROM invest_theses b WHERE b.actor_id=a.actor_id AND b.network=a.network
                      AND b.mint=a.mint AND b.seq<a.seq AND b.at<=:now AND b.conviction IS NOT NULL
                      ORDER BY b.seq DESC LIMIT 1) previous_score
          FROM ranked a WHERE a.position=1 AND (:action='' OR a.action=:action) AND (:class='' OR a.class=:class)
          AND (:score_min IS NULL OR a.conviction>=:score_min) AND (:score_max IS NULL OR a.conviction<=:score_max)
          ORDER BY a.at DESC,a.network,a.mint LIMIT :limit OFFSET :offset''',
                          dict(actor=actor, now=now, network=network, action=action, **{'class':thesis_class},
                               score_min=score_min,score_max=score_max,limit=ROWS+1,offset=offset)).fetchall()
    return dict(rows=[_thesis_row(row, now) for row in rows[:ROWS]], next_offset=offset+ROWS if len(rows)>ROWS else None)


def detail(path, actor, network, mint, *, now, offset=0):
    key = invest_runs.scope(dict(network=network, mint=mint))
    if key is None or not 0 <= offset <= 10000:
        raise ValueError('invalid subject or history offset')
    with reader(path) as db:
        where = 'WHERE network=? AND mint=? AND actor_id=? AND at<=? ORDER BY seq DESC LIMIT ? OFFSET ?'
        args = (*key, actor, now)
        latest = db.execute('SELECT * FROM invest_theses '+where, (*args,1,0)).fetchone()
        if latest is None:
            return None
        current = _thesis_row(latest, now)
        rows = db.execute('SELECT seq,at,action,conviction,reason FROM invest_theses '+where,
                          (*args,REVISIONS+1,offset)).fetchall()
        history = []
        for index,row in enumerate(rows[:REVISIONS]):
            entry = dict(row)
            if index+1 < len(rows):
                try:
                    entry['diff'] = T.diff(db, *key, rows[index+1]['seq'], row['seq'])
                except (ValueError, KeyError, TypeError):
                    entry['diff'] = None
            history.append(entry)
        receipts = {rid: {'source_url':receipt.get('source_url'),'publisher':receipt.get('publisher')}
                    for rid,receipt in R.get(db, list(T._refs(current['doc']))[:300]).items()
                    if receipt.get('actor_id') == actor and receipt['retrieved_at'] <= now}
    return dict(current, history=history, receipts=receipts, next_offset=offset+REVISIONS if len(rows)>REVISIONS else None)


def safe_href(url):
    if not isinstance(url,str) or not 0<len(url)<=2200 or any(ord(ch)<=32 or ord(ch)>=127 for ch in url) or '\\' in url:
        return None
    try:
        target = urlsplit(url)
        if target.scheme in ('https','http') and target.hostname and target.username is None and target.password is None:
            _ = target.port
            if W.PRIVATE_TEXT.search(target.path):
                return None
            pairs=parse_qsl(target.query,keep_blank_values=True,max_num_fields=64)
            kept=[(key,value) for key,value in pairs if not _PRIVATE_QUERY.search(key)]
            return url if len(kept)==len(pairs) else urlunsplit(target._replace(query=urlencode(kept)))
    except ValueError:
        pass
    return None


def _external(url, label):
    href=safe_href(url)
    return (f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">{escape(str(label))}</a>'
            if href is not None else escape(str(label)))


def _value(value):
    return escape(str(value) if value is not None else 'Unknown')


def _url(**params):
    args = {key: value for key,value in params.items() if value not in (None,'')}
    return ROUTE+('?' + urlencode(args) if args else '')


def _link(label, **params):
    return f'<a href="{escape(_url(**params))}">{_value(label)}</a>'


def _when(at):
    if type(at) not in (float,int) or not math.isfinite(at):
        return 'Unknown time'
    return datetime.fromtimestamp(at,timezone.utc).strftime('%d %b %Y, %H:%M UTC')


def _inline(text):
    parts, index = [], 0
    for match in _LINK.finditer(text):
        parts.extend((escape(text[index:match.start()]),_external(match[2],match[1])))
        index=match.end()
    return ''.join([*parts,escape(text[index:])])


def markdown(text):
    result, code = [], None
    for line in text.splitlines():
        if line.startswith('```'):
            if code is None:
                code=[]
            else:
                result.append('<pre>'+escape('\n'.join(code))+'</pre>')
                code=None
        elif code is not None:
            code.append(line)
        elif match := re.fullmatch(r'(#{1,3}) (.+)',line):
            level=len(match[1])+1
            result.append(f'<h{level}>{_inline(match[2])}</h{level}>')
        elif line.strip():
            result.append('<p>'+_inline(line)+'</p>')
    if code is not None:
        result.append('<pre>'+escape('\n'.join(code))+'</pre>')
    return ''.join(result)


def _section(title, content):
    return f'<section class="evidence"><h2>{escape(title)}</h2>{content}</section>'


def _wire(doc):
    return '<pre>'+escape(json.dumps(doc,ensure_ascii=True,indent=2))+'</pre>'


def _fields(doc):
    if isinstance(doc,dict):
        return '<dl>'+''.join(f'<dt>{_value(str(key).replace("_"," "))}</dt><dd>{_fields(value)}</dd>'
                             for key,value in doc.items())+'</dl>' if doc else '<span class="muted">No entries</span>'
    if isinstance(doc,list):
        return '<ul>'+''.join('<li>'+_fields(row)+'</li>' for row in doc)+'</ul>' if doc else '<span class="muted">No entries</span>'
    return _value(doc)


def _options(values, selected):
    return '<option value="">Any</option>'+''.join(f'<option value="{escape(value)}"'+(' selected' if value==selected else '')+
                                                       f'>{escape(value)}</option>' for value in values)


def list_html(data, filters, network_options):
    filters = dict(filters)
    parts = ['<h1>Investor research</h1><form class="research-filters" id="research-filters">',
             f'<label>Verdict<select name="action">{_options(T.ACTIONS,filters.get("action"))}</select></label>',
             f'<label>Class<select name="class">{_options(T.CLASSES,filters.get("class"))}</select></label>',
             f'<label>Network<select name="network">{_options(network_options,filters.get("network"))}</select></label>']
    for side,label in (('min','Min. conviction'),('max','Max. conviction')):
        value=escape(str(filters.get('score_'+side) if filters.get('score_'+side) is not None else ''))
        parts.append(f'<label>{label}<input type="number" min="0" max="100" name="score_{side}" value="{value}"></label>')
    parts.append('<button type="submit">Apply filters</button></form>')
    parts.append('<div class="wrap"><table><thead><tr><th scope="col">Project</th><th scope="col">Verdict</th>'
                 '<th scope="col">Conviction</th><th scope="col">Readiness</th><th scope="col">Reason</th>'
                 '<th scope="col">Last reviewed</th></tr></thead><tbody>')
    for row in data['rows']:
        network, mint = row['network'],row['mint']
        score = _value(row['conviction'])
        if row['delta'] is not None:
            score += f' <span class="muted">({row["delta"]:+d})</span>'
        reason = ' '.join(str(row['reason']).split())
        parts.append(f'<tr><td>{_link(row["name"],view="detail",network=network,mint=mint)} '
                     f'<span class="muted">{_value(row["ticker"] or "")}</span><small>{_value(network)} '
                     f'<code>{_value(mint[:8]+"…"+mint[-5:])}</code></small></td><td><strong>{_value(row["action"])}</strong>'
                     f'<small>{_value(row["class"])} / {_value(row["strategy"])}</small></td><td>{score}</td>'
                     f'<td>{_value(row["readiness"])}<small>{_value(row["thesis_buy_block"] or "Thesis checks clear")}</small></td>'
                     f'<td class="reason">{_value(reason[:220])}</td><td>{_when(row["at"])}'
                     f'<small>{row["revisions"]} revisions</small></td></tr>')
    parts.append('</tbody></table></div>' if data['rows'] else '</tbody></table></div><p>No matching theses.</p>')
    if data['next_offset'] is not None:
        parts.append(_link('More theses', **dict(filters,offset=data['next_offset'])))
    return ''.join(parts)


def _receipt_links(ids, receipts):
    entries=[]
    for rid in ids:
        row = receipts.get(rid, {}) if isinstance(rid,str) else {}
        url = row.get('source_url')
        publisher = row.get('publisher') or 'Source unavailable'
        entries.append('<li><code>'+_value(rid)+'</code> '+_external(url,publisher)+'</li>')
    return '<ul class="sources">'+''.join(entries)+'</ul>' if entries else '<p class="muted">No receipts</p>'


def detail_html(row, runs, dossier=None):
    doc, network, mint = row['doc'],row['network'],row['mint']
    header = (f'<h1>{_value(row["name"])}</h1><p class="subtitle">{_value(network)} <code>{_value(mint)}</code></p>'
              f'<p class="decision"><strong>{_value(row["action"])}</strong> {_value(row["strategy"])} / {_value(row["class"])}</p>'
              f'<p class="lead">{_value(row["reason"])}</p><p>{_when(row["at"])} · Conviction {_value(row["conviction"])} · '
              f'{_value(row["readiness"])} · Thesis buy block: {_value(row["thesis_buy_block"] or "Clear")}</p>')
    encoded=quote(mint,safe='')
    ledger_urls={'bsc':'https://bscscan.com/token/','ethereum':'https://etherscan.io/token/',
                 'base':'https://basescan.org/token/','solana':'https://solscan.io/token/','arbitrum':'https://arbiscan.io/token/',
                 'polygon':'https://polygonscan.com/token/','optimism':'https://optimistic.etherscan.io/token/',
                 'avalanche':'https://snowtrace.io/token/','sui':'https://suiscan.xyz/mainnet/coin/'}
    links=[_external(f'https://dexscreener.com/{quote(network,safe="")}/{encoded}','DexScreener')]
    if network in ledger_urls:
        links.append(_external(ledger_urls[network]+encoded,'Explorer'))
    if network=='solana' and mint.endswith('pump'):
        links.append(_external('https://pump.fun/coin/'+encoded,'Pump.fun'))
    parts=[header,'<p class="related">'+' '.join(links)+'</p>']
    parts.append(_section('Conviction and conflicts',_fields({k:doc[k] for k in
        ('conviction_explain','conflicts','assessment','readiness') if k in doc})))
    parts.append(_section('Open questions and invalidators',_fields({k:doc[k] for k in
        ('open_questions','invalidators','strengtheners','strategy_reason','demand_driver') if k in doc})))
    claims=[]
    for item in doc.get('claims',()):
        ids=[citation.get('receipt') for citation in item.get('citations',()) if isinstance(citation,dict)]
        claims.append(f'<article><h3>{_value(item.get("id"))} · {_value(item.get("status"))} · {_value(item.get("label"))}</h3>'
                      f'<p>{_value(item.get("text"))}</p>'+_receipt_links(ids,row['receipts'])+
                      '<details><summary>Citation details</summary>'+_fields(item.get('citations',[]))+'</details></article>')
    parts.append(_section('Claims',''.join(claims) or '<p class="muted">No claims</p>'))
    modules=[]
    for name,item in doc.get('modules',{}).items():
        modules.append(f'<article><h3>{_value(name.replace("_"," "))} · {_value(item.get("status"))}</h3>'
                       f'<p>{_value(item.get("reason") or "")}</p>'+_receipt_links(item.get('receipts',[]),row['receipts'])+'</article>')
    parts.append(_section('Research modules',''.join(modules) or '<p class="muted">No modules</p>'))
    for label,key in (('Valuation','valuation'),('Milestones','milestones'),('Traders','traders'),('Unverified notes','unverified_notes')):
        if key in doc:
            parts.append(_section(label,_fields(doc[key])))
    if dossier is not None:
        parts.append(_section('Dossier', markdown(dossier)))
    history=[]
    for entry in row['history']:
        history.append(f'<details><summary>Revision {entry["seq"]} · {_when(entry["at"])} · {_value(entry["action"])} · '
                       f'{_value(entry["conviction"])}</summary><p>{_value(entry["reason"])}</p>'+_fields(entry.get('diff'))+'</details>')
    if row['next_offset'] is not None:
        history.append(_link('Older revisions',view='detail',network=network,mint=mint,offset=row['next_offset']))
    parts.append(_section('Revision history',''.join(history)))
    parts.append(_section('Related audited wakes','<ul>'+''.join('<li>'+_link(_when(run['started_at']),view='runs',run=run['run_id'],
        day=datetime.fromtimestamp(run['started_at'],timezone.utc).date().isoformat())+'</li>'
                           for run in runs)+'</ul>' if runs else '<p class="muted">No related wake in the available window.</p>'))
    parts.append('<details><summary>Raw JSON</summary>'+_wire(doc)+'</details>')
    return ''.join(parts)


def _reports(office,path,actor,day, *, run_id=None):
    left = datetime.combine(day,datetime.min.time(),timezone.utc).timestamp()
    return list(reversed(invest_runs.report(office,path,actor=actor,since=left,until=left+DAY,run_id=run_id)['runs']))


def _reports_html(runs,day,offset):
    entries=[]
    for run in runs[offset:offset+ROWS]:
        header=_link(_when(run['started_at']),view='runs',run=run['run_id'],day=day.isoformat())
        coins=[]
        for row in run.get('coins',()):
            key=invest_runs.scope(row) if isinstance(row,dict) else None
            if key:
                coins.append('<li>'+_link(key[0]+'/'+key[1],view='detail',network=key[0],mint=key[1])+' · '
                             +_value(row.get('action','Unknown'))+' · '+_value(row.get('buy_block') or '')+'</li>')
        entries.append(f'<article><h2>{header}</h2><p>{_value(run.get("trigger"))} · {_value(run.get("outcome"))}</p>'
                       '<ul>'+''.join(coins)+'</ul><details><summary>Tool refusals</summary>'
                       +_fields(run.get('refusals',{}))+'</details></article>')
    more = _link('More wakes',view='runs',day=day.isoformat(),offset=offset+ROWS) if len(runs)>offset+ROWS else ''
    form=(f'<form id="research-filters" class="research-filters"><input type="hidden" name="view" value="runs">'
          f'<label>UTC date<input type="date" name="day" value="{day.isoformat()}"></label>'
          '<button type="submit">Show wakes</button></form>')
    return '<h1>Audited wakes</h1>'+form+(''.join(entries) or '<p>No wakes for this date.</p>')+more


def _files_html(snapshot,file,folder,offset):
    files=snapshot['files']
    notice=f'<p class="muted">Captured {_when(snapshot.get("at"))}'+(' · Snapshot is partial' if snapshot['truncated'] else '')+'</p>'
    if file:
        W.parts(file)
        if file not in files:
            return 404,'<h1>File unavailable</h1><p>The file is absent from the latest workspace snapshot.</p>'
        text=files[file]
        if file in snapshot.get('truncated_files',()):
            notice+='<p class="muted">Preview ends at the file size limit.</p>'
        parent=file.rpartition('/')[0]
        return 200,'<h1>'+_value(file)+'</h1>'+notice+_link('Back to files',view='files',folder=parent)+(
            markdown(text) if Path(file).suffix.lower()=='.md' else '<pre>'+escape(text)+'</pre>')
    W.parts(folder)
    prefix=folder+'/' if folder else ''
    children={}
    for name in files:
        if name.startswith(prefix):
            first,sep,_=name[len(prefix):].partition('/')
            children[first]=bool(sep)
    if folder and not children:
        return 404,'<h1>Folder unavailable</h1><p>The folder is absent from the latest workspace snapshot.</p>'
    ordered=sorted(children.items(),key=lambda item: (not item[1],item[0].casefold(),item[0]))
    entries=[]
    if folder:
        entries.append('<li>'+_link('Parent folder',view='files',folder=folder.rpartition('/')[0])+'</li>')
    for name,is_folder in ordered[offset:offset+ROWS]:
        param='folder' if is_folder else 'file'
        entries.append('<li>'+_link(name+('/' if is_folder else ''),view='files',**{param:prefix+name})+'</li>')
    more=_link('More files',view='files',folder=folder,offset=offset+ROWS) if len(ordered)>offset+ROWS else ''
    return 200,'<h1>Workspace files</h1>'+notice+'<p>'+_value(folder or 'Workspace')+'</p><ul>'+''.join(entries)+'</ul>'+more


def _filters(query):
    def get(key,default=''):
        return query.get(key,[default])[0]

    return dict(action=get('action'), **{'class':get('class')}, network=get('network'),
                **{key:int(get(key)) if get(key) else None for key in ('score_min','score_max')})


def page(office,path,workspace,query,now):
    """Select a bounded read and return an escaped HTML fragment and its status."""
    def get(key,default=''):
        return query.get(key,[default])[0]

    try:
        view=get('view','list')
        if view not in ('list','detail','runs','files') or not 0 <= (offset:=int(get('offset','0'))) <= 10000:
            raise ValueError
        today=datetime.fromtimestamp(now,timezone.utc).date()
        actor=active_actor(office)
        if actor is None:
            return 503,'<h1>Research unavailable</h1><p>The active Investor seat could not be identified.</p>'
        if view in ('files','detail'):
            try:
                snapshot=dict(W.capture(workspace),at=now) if workspace else W.load(office,actor)
            except OSError:
                snapshot=None
        if view=='files':
            if snapshot is None:
                return 503,'<h1>Workspace snapshot unavailable</h1><p>The Investor publishes it after completing a wake.</p>'
            return _files_html(snapshot,get('file'),get('folder'),offset)
        if view=='runs':
            day=date.fromisoformat(get('day',today.isoformat()))
            run=get('run') or None
            if not 0 <= (today-day).days <= 30 or run is not None and not _WAKE.fullmatch(run):
                raise ValueError
            return 200,_reports_html(_reports(office,path,actor,day,run_id=run),day,offset)
        if view=='detail':
            row=detail(path,actor,get('network'),get('mint'),now=now,offset=offset)
            if row is None:
                return 404,'<h1>Thesis unavailable</h1><p>No saved revision for this subject.</p>'
            dossier=snapshot['files'].get(f'research/{row["network"]}/{row["mint"]}.md') if snapshot else None
            runs=[]
            days={datetime.fromtimestamp(entry['at'],timezone.utc).date() for entry in [row,*row['history']]}
            for day in sorted((day for day in days if 0 <= (today-day).days <= 30),reverse=True)[:5]:
                try:
                    runs.extend(run for run in _reports(office,path,actor,day) if any(
                        isinstance(coin,dict) and invest_runs.scope(coin)==(row['network'],row['mint'])
                        for coin in run.get('coins',())))
                except (OSError,sqlite3.Error,ValueError):
                    continue
                if len(runs) >= 12:
                    break
            return 200,detail_html(row,runs[:12],dossier)
        filters=_filters(query)
        with reader(path) as db:
            available=tuple(row[0] for row in db.execute('SELECT DISTINCT network FROM invest_theses WHERE actor_id=? '
                                                         'AND at<=? ORDER BY network LIMIT 60',(actor,now)))
        args=dict(filters)
        args['thesis_class']=args.pop('class')
        return 200,list_html(theses(path,actor,now=now,offset=offset,**args),filters,available)
    except ValueError:
        return 400,'<h1>Research unavailable</h1><p>Check the requested filters or file path.</p>'
    except (OSError,sqlite3.Error,TypeError,RecursionError,OverflowError):
        return 503,'<h1>Research unavailable</h1><p>The read-only source could not be opened.</p>'
