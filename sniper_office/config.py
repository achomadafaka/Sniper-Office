"""One JSON file names everything project-specific: roles, their tools, extra tables. Nothing is granted by default.

    config.load('office.json', expected_sha256=PINNED)   # before store.open_store()

Keys (all optional; a missing key leaves that module's fail-closed default):
  roles              {role: [tool, ...]}          capabilities.CAPS
  cut_free_tools     [tool, ...]                  tools allowed when the cut has no slot_cut
  role_aliases       {stored role: context role}  supervisor
  deferrable_reasons [reason, ...]                supervisor
  memory             {roles, quarantined, source_keys}
  tables             {append_only, private, columns, indexes}   store.extend_schema
  crew_roles         [role, ...]                  who may mail seats as 'crew:<role>' (seat_events)
  host               {bridge, home, user}         sandbox host layout (seat_sandbox)
"""
import hashlib
import json

from . import capabilities, memory, seat_events, seat_sandbox, store, supervisor

KEYS = frozenset({'roles', 'cut_free_tools', 'role_aliases', 'deferrable_reasons', 'memory', 'tables', 'crew_roles', 'host'})


class ConfigMismatch(Exception):
    pass


def apply(cfg):
    if not isinstance(cfg, dict) or set(cfg) - KEYS:
        raise ValueError('config_unknown_key')      # a typo must not read as "nothing configured"
    if 'roles' in cfg:
        capabilities.configure(roles=cfg['roles'], cut_free_tools=cfg.get('cut_free_tools', ()))
    elif 'cut_free_tools' in cfg:
        raise ValueError('config_roles_required')
    if 'role_aliases' in cfg or 'deferrable_reasons' in cfg:
        supervisor.configure(role_aliases=cfg.get('role_aliases'), deferrable_reasons=cfg.get('deferrable_reasons'))
    if 'memory' in cfg:
        memory.configure(**cfg['memory'])
    if 'tables' in cfg:
        store.extend_schema(**cfg['tables'])
    if 'crew_roles' in cfg:
        seat_events.configure(crew_roles=cfg['crew_roles'])
    if 'host' in cfg:
        seat_sandbox.configure(**cfg['host'])
    return cfg


def load(path, expected_sha256=None):
    """Read, check the pin when one is given, apply. A changed file with a pin is refused, never applied."""
    raw = open(path, 'rb').read()
    got = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and got != expected_sha256:
        raise ConfigMismatch('config sha256 %s != pinned %s' % (got, expected_sha256))
    return apply(json.loads(raw))
