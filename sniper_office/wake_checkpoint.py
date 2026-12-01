"""Durable, host-owned checkpoint for one persistent seat wake.

The checkpoint is deliberately separate from the model transcript and the paper
ledger. It records intent and completion, not financial state. An action that
was started but has no durable completion marker is unknown after restart and
must be reconciled by the host rather than replayed automatically.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class WakeCheckpoint:
    VERSION = 1

    def __init__(self, path: str | os.PathLike[str], *, wake_id: str, session_id: str | None,
                 incarnation: str, clock):
        self.path = Path(path)
        self.clock = clock
        self.doc = {
            'version': self.VERSION,
            'wake_id': wake_id,
            'session_id': session_id,
            'incarnation': incarnation,
            'created_at': clock(),
            'updated_at': clock(),
            'actions': {},
            'pending_investigations': [],
        }

    @classmethod
    def load(cls, path: str | os.PathLike[str], *, clock):
        path = Path(path)
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise ValueError('checkpoint_unreadable') from exc
        if not isinstance(doc, dict) or doc.get('version') != cls.VERSION:
            raise ValueError('checkpoint_invalid')
        if not isinstance(doc.get('actions'), dict) or not isinstance(doc.get('pending_investigations'), list):
            raise ValueError('checkpoint_invalid')
        obj = cls.__new__(cls)
        obj.path, obj.clock, obj.doc = path, clock, doc
        return obj

    def _save(self):
        self.doc['updated_at'] = self.clock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.checkpoint-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as out:
                json.dump(self.doc, out, sort_keys=True, separators=(',', ':'))
                out.write('\n')
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass

    def set_pending_investigations(self, items: list[Any]):
        self.doc['pending_investigations'] = list(items)
        self._save()

    def start(self, key: str, *, tool: str, args_digest: str | None = None):
        if not isinstance(key, str) or not key:
            raise ValueError('checkpoint_key_invalid')
        old = self.doc['actions'].get(key)
        if old and old.get('state') == 'completed':
            return dict(old, replay=False, already_completed=True)
        if old and old.get('state') in ('started', 'unknown'):
            return dict(old, replay=False, already_completed=False, reconciliation_required=True)
        record = {'key': key, 'tool': str(tool), 'state': 'started', 'started_at': self.clock()}
        if args_digest is not None:
            record['args_digest'] = str(args_digest)
        self.doc['actions'][key] = record
        self._save()
        return dict(record, replay=True, already_completed=False)

    def complete(self, key: str, *, result_digest: str | None = None):
        record = self.doc['actions'].get(key)
        if not record:
            raise ValueError('checkpoint_action_unknown')
        record['state'] = 'completed'
        record['completed_at'] = self.clock()
        if result_digest is not None:
            record['result_digest'] = str(result_digest)
        self._save()
        return dict(record)

    def reconcile_interrupted(self):
        changed = []
        for record in self.doc['actions'].values():
            if record.get('state') == 'started':
                record['state'] = 'unknown'
                record['reconciled_at'] = self.clock()
                changed.append(record['key'])
        if changed:
            self._save()
        return changed

    def handover(self) -> dict[str, Any]:
        return {
            'wake_id': self.doc['wake_id'],
            'session_id': self.doc['session_id'],
            'incarnation': self.doc['incarnation'],
            'actions': [dict(v) for v in self.doc['actions'].values()],
            'pending_investigations': list(self.doc['pending_investigations']),
            'verification': 'Reconcile unknown actions against the host ledger before continuing.',
            'updated_at': self.doc['updated_at'],
        }
