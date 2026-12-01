"""Typed, append-only dossier integration over the existing project Brain.

The Brain remains the authority: dossier records are episodes plus evidence-linked
facts on stable ``concept:<type>:<identity>`` entities.  No local dossier database
is introduced.  Facts state their epistemic class explicitly so repetition cannot
turn an observation or hypothesis into a verified fact.
"""
import json
import re
import subprocess

from ..seat_tools import MAX_OUTPUT, result
from . import brain as BR
from . import paper as P

KINDS = frozenset(("trader", "wallet", "developer", "project", "product", "narrative", "event", "thesis", "pattern"))
EPISTEMICS = frozenset(("fact", "observation", "hypothesis", "inference", "lesson", "contradiction"))
IDENTITY = re.compile(r"^[A-Za-z0-9_.:/-]{1,120}$")


def _entity(kind, identity):
    if kind not in KINDS or not isinstance(identity, str) or not IDENTITY.fullmatch(identity):
        return None
    return "concept:%s:%s" % (kind, identity)


def _unconfigured(tools):
    return None if tools.cfg.get('brain_dir') and tools.cfg.get('brain_package') else P.unknown('brain_config_unknown')


def dossier_write(tools, kind, identity, statement, epistemic="observation", evidence=None, observed_at=None, verified_at=None, relates_to=None):
    entity = _entity(kind, identity)
    if entity is None:
        return P.refused('dossier_identity_invalid')
    if epistemic not in EPISTEMICS:
        return P.refused('epistemic_invalid', allowed=sorted(EPISTEMICS))
    if not isinstance(statement, str) or not statement.strip() or len(statement) > 600:
        return P.refused('statement_invalid', max=600)
    if evidence is not None and (not isinstance(evidence, list) or not all(isinstance(x, str) and x.strip() for x in evidence)):
        return P.refused('evidence_invalid')
    if relates_to is not None and (not isinstance(relates_to, list) or not all(isinstance(x, str) and ':' in x for x in relates_to)):
        return P.refused('relationships_invalid')
    payload = dict(epistemic=epistemic, observed_at=observed_at, verified_at=verified_at, statement=statement.strip())
    if relates_to:
        payload['relationships'] = list(dict.fromkeys(relates_to))
    text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    role = tools.cfg['role']
    try:
        ep = BR.run(tools.cfg, 'episode', '--role', role, '--kind', 'dossier', '--', text)
        match = re.search(r'episode ([0-9a-f-]{36})', ep.stdout)
        if ep.returncode == 2:
            return P.refused('brain_refused', detail=(ep.stdout + ep.stderr).strip()[-300:])
        if ep.returncode or not match:
            return P.unknown('brain_unavailable', rc=ep.returncode)
        state = {'fact': 'verified', 'hypothesis': 'hypothesis', 'lesson': 'lesson'}.get(epistemic, epistemic)
        args = ['dossier', 'write', '--role', role, '--type', kind, '--name', identity,
                '--field', 'statement', '--value', json.dumps(statement.strip()), '--state', state,
                '--episode', match.group(1), '--section', tools.cfg.get('brain_section', 'general')]
        for ref in evidence or []:
            args += ['--evidence', ref]
        if not evidence:
            args += ['--evidence', 'episode:' + match.group(1)]
        done = BR.run(tools.cfg, *args)
    except (OSError, subprocess.SubprocessError) as exc:
        return P.unknown('brain_unavailable', error=type(exc).__name__)
    if done.returncode == 2:
        return P.refused('brain_refused', detail=(done.stdout + done.stderr).strip()[-300:])
    if done.returncode not in (0, 3):
        return P.unknown('brain_unavailable', rc=done.returncode)
    if relates_to:
        for target in dict.fromkeys(relates_to):
            parts = target.split(':', 2)
            if len(parts) != 3 or parts[0] != 'concept' or parts[1] not in KINDS:
                return P.refused('relationships_invalid')
            linked = BR.run(tools.cfg, 'dossier', 'relate', '--role', role,
                            '--from-type', kind, '--from-name', identity,
                            '--to-type', parts[1], '--to-name', parts[2], '--rel', 'candidate',
                            '--section', tools.cfg.get('brain_section', 'general'))
            if linked.returncode:
                return P.unknown('brain_unavailable', rc=linked.returncode)
    return result(done.stdout[-MAX_OUTPUT:] or 'dossier stored')


def dossier_read(tools, kind, identity=None, query=None, limit=10):
    entity = _entity(kind, identity) if identity is not None else None
    if kind not in KINDS or (identity is not None and entity is None):
        return P.refused('dossier_identity_invalid')
    if identity is None and (not isinstance(query, str) or not query.strip()):
        return P.refused('query_required')
    if type(limit) is not int or not 1 <= limit <= 20:
        return P.refused('limit_invalid')
    try:
        done = BR.run(tools.cfg, 'entity', '--', *entity.split(':', 1)) if entity else BR.run(tools.cfg, 'ask', '--', query)
    except (OSError, subprocess.SubprocessError) as exc:
        return P.unknown('brain_unavailable', error=type(exc).__name__)
    if done.returncode:
        return P.unknown('brain_unavailable', rc=done.returncode)
    lines = [x for x in done.stdout.splitlines() if 'concept:%s:' % kind in x or entity is not None]
    return result('\n'.join(lines[:limit])[-MAX_OUTPUT:] or json.dumps(dict(state='known', facts=0)))
