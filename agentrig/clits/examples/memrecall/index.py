"""Transaction-bound SQLite FTS5 projection over active archive text."""

from __future__ import annotations

import re
import sqlite3


class MemoryIndex:
    _TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")

    def initialize(self, conn: sqlite3.Connection) -> None:
        try:
            conn.execute("""CREATE VIRTUAL TABLE memory_fts
                            USING fts5(terms, tokenize="unicode61 tokenchars '_'")""")
        except sqlite3.Error as error:
            raise ValueError("SQLite FTS5 is required") from error

    def index(self, conn: sqlite3.Connection, seq: int, text: str) -> None:
        conn.execute("INSERT INTO memory_fts(rowid,terms) VALUES(?,?)", (seq, " ".join(self._terms(text))))

    def remove(self, conn: sqlite3.Connection, seq: int) -> None:
        conn.execute("DELETE FROM memory_fts WHERE rowid=?", (seq,))

    def search(self, conn: sqlite3.Connection, query: str, top_k: int, kind: str | None = None) -> list[int]:
        terms = dict.fromkeys(self._terms(query))
        if not terms:
            return []
        # Only normalized tokens enter the MATCH expression, never user FTS syntax.
        sql = """SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?
                 AND EXISTS (SELECT 1 FROM memory m WHERE m.seq=memory_fts.rowid AND m.state='ACTIVE'"""
        args = [" OR ".join(f'"{term}"' for term in terms)]
        if kind is not None:
            sql += " AND m.kind=?"
            args.append(kind)
        sql += ") ORDER BY bm25(memory_fts), rowid LIMIT ?"
        return [row[0] for row in conn.execute(sql, [*args, top_k])]

    def rebuild(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM memory_fts")
        for seq, text in conn.execute("SELECT seq,text FROM memory WHERE state='ACTIVE'"):
            self.index(conn, seq, text)

    def _terms(self, text: str):
        for run in self._TOKEN_PATTERN.findall(text.casefold()):
            if run.isascii():
                yield run
            else:
                yield from run
                for i in range(len(run)-1):
                    yield run[i:i+2]
