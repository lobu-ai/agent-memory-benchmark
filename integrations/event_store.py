"""Durable append-only FTS reference control, deliberately not labeled Lobu."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from contextlib import closing


class EventStore:
    def __init__(self, path: Path, *, readonly: bool = False):
        self.path = Path(path).resolve()
        self.readonly = readonly
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self.connect()) as db:
                db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS events USING fts5(id UNINDEXED, text, metadata UNINDEXED)')
                db.commit()
        elif not self.path.is_file():
            raise ValueError('Missing frozen memory')

    def connect(self):
        return sqlite3.connect(f'{self.path.as_uri()}?mode=ro', uri=True) if self.readonly else sqlite3.connect(self.path)

    def append(self, key: str, text: str, metadata: dict):
        if self.readonly:
            raise PermissionError('Memory is frozen')
        with closing(self.connect()) as db:
            if db.execute('SELECT 1 FROM events WHERE id=?', (key,)).fetchone():
                raise ValueError(f'Duplicate event: {key}')
            db.execute('INSERT INTO events(id,text,metadata) VALUES (?,?,?)', (key, text, json.dumps(metadata)))
            db.commit()

    def search(self, query: str, limit: int = 8, *, mode: str = 'fts') -> list[dict]:
        if mode not in {'fts', 'empty', 'full'} or not 0 < limit <= 1000:
            raise ValueError('Invalid retrieval mode or limit')
        if mode == 'empty':
            return []
        with closing(self.connect()) as db:
            if mode == 'full':
                rows = db.execute('SELECT id,text,metadata FROM events ORDER BY rowid LIMIT ?', (limit,)).fetchall()
            else:
                tokens = list(dict.fromkeys(re.findall(r'\w+', query.lower())))
                if not tokens:
                    return []
                expression = ' OR '.join('"' + token + '"' for token in tokens)
                rows = db.execute('SELECT id,text,metadata FROM events WHERE events MATCH ? ORDER BY rank LIMIT ?', (expression, limit)).fetchall()
        return [{'id': key, 'text': text, 'metadata': json.loads(metadata)} for key, text, metadata in rows]

    def checkpoint(self) -> dict:
        # Fingerprint logical rows, not SQLite page headers. Open read-only for
        # verification; freeze never substitutes a label for actual state.
        with closing(self.connect()) as db:
            rows = db.execute('SELECT id,text,metadata FROM events ORDER BY rowid').fetchall()
        return {'sha256': hashlib.sha256(json.dumps(rows, ensure_ascii=True).encode()).hexdigest(), 'events': len(rows)}
