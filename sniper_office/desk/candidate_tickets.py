"""Host-only admission of exact pairs from Omo discovery and the J7 relay."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from ..services import common
from ..services.creator import _proofs
from . import chains as CH, cluster_watch as CW, feed, market, network_feed, rugrails, seals
from .feed import Feed

SOURCES = frozenset({'omo_screen', 'j7', 'omo_invest'})
OPERATOR_TICKET_PREFIX = 'omo:operator:'


class TicketWriter:
    def __init__(self, cfg, *, clock=time.time):
        self.cfg, self.clock = cfg, clock
        self.desk = Path(cfg['desk_db'])
        self.config_dir = self.desk.parent.parent / 'config'

    def _config(self, name):
        return common.load_config(Path(self.cfg.get(name + '_config') or self.config_dir / (name + '.json')))

    def _signal(self, network, mint, signal_id, now):
        path = self.cfg.get('j7_db')
        if not path or not isinstance(signal_id, str) or not 1 <= len(signal_id) <= 256:
            return None
        with closing(seals.readonly(path)) as conn:
            row = conn.execute("""SELECT s.token,t.inputs_json FROM j7_signals s JOIN desk_tickets t ON t.ticket_id=s.ticket_id
                                  WHERE s.signal_id=? AND s.chain=? AND s.side='buy' AND s.recv_at<=? AND s.watch_until>=?
                                    AND t.stage='hard_filter' AND t.verdict='PASS'""",
                               (signal_id, network, now, now)).fetchone()
        if row is not None and CH.same_address(row[0], mint):
            original = json.loads(row[1])['evidence']
            trader = original.get('trader') or {}
            if trader.get('tier') in ('armed', 'watch'):
                return dict(signal=original['signal'], trader=trader, protocol=original.get('protocol'))
        return None

    def ticket_for_pair(self, network, mint, pool, source, now, *, signal_id=None, operator_override=None):
        if (not isinstance(source, str) or source not in SOURCES or not CH.valid_chain(network)
                or not all(isinstance(v, str) and market._addr_ok(network, v) for v in (mint, pool))
                or not feed.finite(now) or not 0 <= now <= 253402300799):
            return None, 'SKIP', 'candidate_identity_invalid'
        if operator_override is not None and (
            source != 'omo_screen' or network == 'solana' or not rugrails.valid_sell_override(
                operator_override, book=self.cfg.get('ledger_epoch'), network=network, mint=mint, pool=pool)
        ):
            return None, 'SKIP', 'candidate_operator_override_invalid'
        try:
            if source == 'j7':
                binding = self._signal(network, mint, signal_id, now)
                if binding is None:
                    return None, 'SKIP', 'j7_candidate_not_bound'
            else:
                binding = {}
            # Same candidate at the same decision time is idempotent; later evaluations are separate evidence.
            identity = (source, network, mint, pool, signal_id, now)
            if operator_override is not None:
                identity += (operator_override,)
            key = json.dumps(identity, sort_keys=True, separators=(',', ':'))
            prefix = OPERATOR_TICKET_PREFIX if operator_override is not None else 'omo:' + source + ':'
            rid = prefix + hashlib.sha256(key.encode()).hexdigest()[:32]
            started = self.clock()

            def clock():
                return now + max(0., self.clock() - started)

            with closing(feed.open_db(self.desk)) as db:
                existing = self._saved(db, rid)
                if existing is not None:
                    return existing
                if network == 'solana':
                    ticket = self._solana(mint, pool, source, clock)
                else:
                    ticket = self._network(db, network, mint, pool, source, clock, operator_override=operator_override)
                if binding:
                    doc = json.loads(ticket['inputs_json'])
                    doc['evidence'].update(binding)
                    ticket['inputs_json'] = json.dumps(doc)
                feed.write_ticket(db, dict(ticket, ticket_id=rid))
                return self._saved(db, rid)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            return None, 'SKIP', 'candidate_filter_unavailable'

    @staticmethod
    def _saved(db, rid):
        row = db.execute("SELECT verdict,reason FROM desk_tickets WHERE ticket_id=? AND stage='hard_filter'", (rid,)).fetchone()
        return (rid, *row) if row is not None else None

    def _omo_policy(self):
        if self.cfg.get('ledger_epoch') in ('omo-1', 'omo-invest') and self.cfg.get('book_policy'):
            return common.load_config(Path(self.cfg['book_policy']))['policy']
        return {}

    def _solana(self, mint, pool, source, clock):
        cfg = dict(self._config('desk_feed'), desk_db=str(self.desk),
                   omo_newborn_fade=self._omo_policy().get('omo_newborn_fade') is True,
                   holders_top10_kill_pct=60., top_funder_kill_pct=None)   # omo's exact tickets keep the pre-2026-11-26 rules; only scanner tickets got the tighter ones
        if self.cfg.get('cluster_watch_db'):
            cfg['cluster_watch_db'] = self.cfg['cluster_watch_db']
        collector = Feed(cfg, clock=clock)
        with closing(collector.db):
            url = 'https://api.dexscreener.com/latest/dex/pairs/solana/' + pool
            doc, why = collector.net.get(url)
            rows = doc.get('pairs') if isinstance(doc, dict) else None
            pair = feed.best_pair(dict(pairs=[r for r in rows if isinstance(r, dict) and r.get('pairAddress') == pool]), mint) if isinstance(rows, list) else None
            at = clock()
            claim = dict(fetched_at=at)
            if pair is None:
                return collector.row(mint, pool, source, claim, at, {}, 'SKIP',
                                     'unknown:market_data:' + (why or 'exact_pair_not_found'))
            return collector.evaluate(mint, source, claim, at, pair=pair, watch_low_cap=False)

    def _network(self, db, network, mint, pool, source, clock, *, operator_override=None):
        cfg = self._config('network_feed')
        spec = next((row for row in cfg['networks'] if row['id'] == network), None)
        spec = network_feed.Network(**(spec or dict(id=network, gecko=CH.gecko_network(network) or network)))
        policy = common.load_config(Path(cfg['book_policy']))
        watch_path = CW.config_path({**cfg, **self.cfg}, self.desk)
        _proofs.CLOCK_FILE = self.cfg.get('clock_file') or cfg.get('clock_file')
        scanner = network_feed.Scanner(db, watch_path, rails=policy['policy']['rug_rails'],
                                       clock=clock, metadata_net=market.net())
        advisory = self._omo_policy().get('rug_rails_advisory')
        advisory = tuple(key for key in advisory if isinstance(key, str)) if isinstance(advisory, list) else ()
        return scanner.evaluate(spec, mint, pool, source=source, advisory=advisory,
                                operator_override=operator_override)
