"""
spool.py - Persistent FIFO queue for readings that have not been uploaded yet.

Backed by SQLite so it survives crashes, reboots and power loss. Readings are
enqueued *before* an upload is attempted and deleted only after the server
acknowledges them, so nothing is lost if the process dies mid-upload.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any, Dict, List, Tuple

log = logging.getLogger(__name__)


class Spool:
    def __init__(self, path: str, max_rows: int = 20000) -> None:
        self.path = path
        self.max_rows = max(1, int(max_rows))
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS spool ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " payload TEXT NOT NULL)"
        )

    def enqueue(self, payload: Dict[str, Any]) -> int:
        """Append a reading. Drops the oldest rows if the spool is over capacity."""
        cur = self._db.execute(
            "INSERT INTO spool (payload) VALUES (?)", (json.dumps(payload),)
        )
        row_id = int(cur.lastrowid)
        overflow = self.count() - self.max_rows
        if overflow > 0:
            self._db.execute(
                "DELETE FROM spool WHERE id IN "
                "(SELECT id FROM spool ORDER BY id LIMIT ?)",
                (overflow,),
            )
            log.warning("Spool full (%d rows); dropped %d oldest reading(s)",
                        self.max_rows, overflow)
        return row_id

    def peek(self, limit: int = 1) -> List[Tuple[int, Dict[str, Any]]]:
        """Return the oldest `limit` entries as (id, payload) without removing them."""
        rows = self._db.execute(
            "SELECT id, payload FROM spool ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
        out: List[Tuple[int, Dict[str, Any]]] = []
        for row_id, text in rows:
            try:
                out.append((row_id, json.loads(text)))
            except ValueError:
                log.error("Discarding corrupt spool row %d", row_id)
                self.delete(row_id)
        return out

    def delete(self, row_id: int) -> None:
        self._db.execute("DELETE FROM spool WHERE id = ?", (row_id,))

    def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM spool").fetchone()[0])

    def close(self) -> None:
        self._db.close()
