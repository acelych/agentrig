"""Operation-scoped transactions over one persistent memory archive."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from ....utils.context import TurnContext
from ....utils.misc import Json
from .index import MemoryIndex
from .record import MemoryKind, MemoryRecord, MemoryState


class MemoryArchive:
    """Own the facts, their provenance, and the transaction shared by the index."""

    _FORMAT = 0x41474D52  # AGMR
    _VERSION = 1
    _EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
    _SCHEMA = (
        """CREATE TABLE memory (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL CHECK(kind IN ('ORIGINAL','MERGED')),
            state TEXT NOT NULL CHECK(state IN ('ACTIVE','SUPERSEDED','DELETED')),
            created_at INTEGER NOT NULL, context_id TEXT, text TEXT, turns_json TEXT,
            revision INTEGER NOT NULL CHECK(revision > 0), deleted_at INTEGER,
            CHECK(CASE
                WHEN state='DELETED' THEN text IS NULL AND context_id IS NULL
                    AND turns_json IS NULL AND deleted_at IS NOT NULL
                WHEN kind='ORIGINAL' THEN context_id IS NOT NULL AND turns_json IS NOT NULL
                    AND text IS NOT NULL AND deleted_at IS NULL
                ELSE context_id IS NULL AND turns_json IS NULL AND text IS NOT NULL
                    AND deleted_at IS NULL END))""",
        """CREATE TABLE memory_source (
            memory_seq INTEGER NOT NULL REFERENCES memory(seq),
            source_seq INTEGER NOT NULL REFERENCES memory(seq),
            ordinal INTEGER NOT NULL, PRIMARY KEY(memory_seq, ordinal),
            UNIQUE(source_seq), CHECK(source_seq < memory_seq))""",
        """CREATE TABLE archive_origin (
            origin_key TEXT PRIMARY KEY, memory_seq INTEGER NOT NULL UNIQUE REFERENCES memory(seq),
            content_digest TEXT)""",
        "CREATE INDEX memory_browse ON memory(state, created_at, seq)",
        "CREATE INDEX memory_context ON memory(state, context_id, created_at, seq)",
    )

    def __init__(self, path: Path):
        if not isinstance(path, Path) or path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("expected a database file")
        self.path = path.absolute()
        self._index = MemoryIndex()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(write=True, initialize=True) as db:
            if not db.execute("PRAGMA application_id").fetchone()[0]:
                for statement in self._SCHEMA:
                    db.execute(statement)
                self._index.initialize(db)
                db.execute(f"PRAGMA application_id={self._FORMAT}")
                db.execute(f"PRAGMA user_version={self._VERSION}")
            else:
                for statement in self._SCHEMA:
                    name = statement.split()[2]
                    row = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
                    if not row or row[0] != statement:
                        raise ValueError(f"invalid archive schema for {name}")
                db.execute("SELECT terms FROM memory_fts LIMIT 0")

    @contextmanager
    def _transaction(self, *, write=False, initialize=False):
        if self.path.is_symlink():
            raise ValueError("memory database cannot be a symbolic link")
        mode = "rwc" if initialize else "rw"
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True,
                                         timeout=5, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                if initialize:
                    self._checkFormat(db, allow_empty=True)
                    if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                        raise ValueError("memory archive requires WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                self._checkFormat(db, allow_empty=initialize)
                yield db
                try:
                    db.commit()
                except sqlite3.Error as error:
                    if not write:
                        raise
                    if db.in_transaction:
                        try:
                            db.rollback()
                        except sqlite3.Error:
                            pass
                        else:
                            raise ValueError("memory write rolled back at commit") from error
                    raise ValueError("memory commit outcome unknown; reread affected records before retrying") from error
        except (sqlite3.Error, OverflowError) as exc:
            raise ValueError(f"memory database operation failed: {exc}") from exc

    def _checkFormat(self, db, allow_empty):
        identity = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if allow_empty and not identity and not version and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
            return
        if (identity, version) != (self._FORMAT, self._VERSION):
            raise ValueError("unknown memory database format or version")

    @classmethod
    def _time(cls, value=None):
        if value is None:
            instant = datetime.now(UTC)
        elif isinstance(value, str):
            instant = datetime.fromisoformat(value)
        else:
            raise ValueError("expected ISO timestamp")
        if instant.tzinfo is None:
            raise ValueError("timestamp must include timezone")
        return (instant - cls._EPOCH) // timedelta(microseconds=1)

    @classmethod
    def _iso(cls, value):
        return (cls._EPOCH + timedelta(microseconds=value)).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _positive(value):
        if type(value) is not int or not 0 < value < 2**63:
            raise ValueError("expected a positive integer in SQLite range")
        return value

    def archiveRounds(self, context_id: str, groups: list[list[TurnContext]]) -> list[int]:
        with self._transaction(write=True) as db:
            ids = []
            for group in groups:
                if not group or not all(isinstance(turn, TurnContext) for turn in group):
                    raise ValueError("expected recorded interaction turns")
                turns = [turn.toJson() for turn in group]
                ids.append(self._store(db, context_id, turns, MemoryRecord.textValue(turns), self._time()))
            return ids

    def _store(self, db, context_id, turns, text, created, seq=None):
        if not isinstance(context_id, str) or not context_id or not turns or not isinstance(text, str):
            raise ValueError("invalid archived round")
        ids = [turn["id"] for turn in turns]
        if any(not isinstance(key, str) or not key for key in ids) or len(set(ids)) != len(ids):
            raise ValueError("invalid or duplicate turn identity")
        key = json.dumps([context_id, ids], ensure_ascii=False, separators=(",", ":"))
        body = json.dumps(turns, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        canonical = json.dumps(turns, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        old = db.execute("SELECT memory_seq,content_digest FROM archive_origin WHERE origin_key=?", (key,)).fetchone()
        if old:
            if seq is not None or old[1] not in (None, digest):
                raise ValueError("duplicate or conflicting archive origin")
            return old[0]
        seq = db.execute("""INSERT INTO memory(seq,kind,state,created_at,context_id,text,turns_json,revision)
                            VALUES(?,'ORIGINAL','ACTIVE',?,?,?,?,1)""",
                         (seq, created, context_id, text, body)).lastrowid
        db.execute("INSERT INTO archive_origin VALUES(?,?,?)", (key, seq, digest))
        self._index.index(db, seq, text)
        return seq

    def _record(self, db, row):
        sources = ()
        if row["kind"] == "MERGED":
            sources = tuple(source[0] for source in db.execute(
                "SELECT source_seq FROM memory_source WHERE memory_seq=? ORDER BY ordinal", (row["seq"],)))
        return MemoryRecord(seq=row["seq"], kind=row["kind"], state=row["state"],
                            created_at=self._iso(row["created_at"]), context_id=row["context_id"],
                            text=row["text"], turns=tuple(Json.loads(row["turns_json"] or "[]")),
                            sources=sources, revision=row["revision"])

    def get(self, seq):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM memory WHERE seq=?", (self._positive(seq),)).fetchone()
            if row is None:
                raise ValueError("unknown memory sequence")
            return self._record(db, row)

    def _active(self, db, seqs):
        if not seqs:
            return {}
        marks = ",".join("?" for _ in seqs)
        rows = db.execute(f"SELECT * FROM memory WHERE state='ACTIVE' AND seq IN ({marks})", seqs)
        return {row["seq"]: self._record(db, row) for row in rows}

    def active(self, seqs):
        if not seqs:
            return {}
        with self._transaction() as db:
            return self._active(db, [self._positive(seq) for seq in seqs])

    def search(self, query, top_k, kind=None):
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be nonempty")
        if kind is not None:
            kind = MemoryKind(kind).value
        with self._transaction() as db:
            seqs = self._index.search(db, query, self._positive(top_k), kind)
            rows = self._active(db, seqs)
            return [rows[seq] for seq in seqs]

    @staticmethod
    def _cursor(key, *values):
        raw = json.dumps([key, *values], separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode()

    @staticmethod
    def _position(cursor, key, size):
        try:
            raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
            decoded = Json.loads(raw.decode())
            if (isinstance(decoded, list) and len(decoded) == size + 1 and decoded[0] == key
                    and all(type(v) is int and -(2**63) <= v < 2**63 for v in decoded[1:])):
                return decoded[1:]
        except (TypeError, ValueError):
            pass
        raise ValueError("invalid cursor or changed filters")

    _PREVIEW = """m.seq,m.kind,m.state,m.revision,m.created_at,m.context_id,
                  substr(m.text,1,240) AS text,length(m.text)>240 AS truncated"""

    def _preview(self, row):
        item = dict(row)
        item["created_at"] = self._iso(item["created_at"])
        item["truncated"] = bool(item["truncated"])
        if item["state"] == "DELETED":
            for name in ("text", "truncated", "context_id"):
                item.pop(name)
        return item

    @staticmethod
    def _pageLimit(limit):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        return limit

    def browse(self, *, kind=None, state="ACTIVE", context_id=None, since=None, until=None,
               order="desc", limit=20, cursor=None):
        limit = self._pageLimit(limit)
        if order not in ("asc", "desc"):
            raise ValueError("invalid order")
        if context_id is not None and (not isinstance(context_id, str) or not context_id):
            raise ValueError("invalid context_id")
        clauses = ["m.state=?"]
        values = [MemoryState(state).value]
        for clause, value in (("kind=?", MemoryKind(kind).value if kind is not None else None),
                              ("context_id=?", context_id), ("created_at>=?", self._time(since) if since is not None else None),
                              ("created_at<?", self._time(until) if until is not None else None)):
            if value is not None:
                clauses.append(clause)
                values.append(value)
        if since is not None and until is not None and values[-2] >= values[-1]:
            raise ValueError("since must precede until")
        key = [order, kind, state, context_id, since, until]
        with self._transaction() as db:
            if cursor is None:
                ceiling = db.execute("SELECT coalesce(max(seq),0) FROM memory").fetchone()[0]
            else:
                ceiling, timestamp, seq = self._position(cursor, key, 3)
                op = ">" if order == "asc" else "<"
                clauses.append(f"(m.created_at,m.seq) {op} (?,?)")
                values.extend([timestamp, seq])
            rows = db.execute(f"""SELECT {self._PREVIEW} FROM memory m
                WHERE {' AND '.join(clauses)} AND seq<=?
                ORDER BY created_at {order},seq {order} LIMIT ?""", [*values, ceiling, limit+1]).fetchall()
            token = None
            if len(rows) > limit:
                last = rows[limit-1]
                token = self._cursor(key, ceiling, last["created_at"], last["seq"])
            return {"items": [self._preview(row) for row in rows[:limit]], "next_cursor": token}

    def getSources(self, seq, direction="sources", limit=20, cursor=None):
        key = [self._positive(seq), direction]
        limit = self._pageLimit(limit)
        if direction not in ("sources", "derived"):
            raise ValueError("invalid direction")
        offset = 0 if cursor is None else self._position(cursor, key, 1)[0]
        source, target = ("memory_seq", "source_seq") if direction == "sources" else ("source_seq", "memory_seq")
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM memory WHERE seq=?", (seq,)).fetchone():
                raise ValueError("unknown memory sequence")
            rows = db.execute(f"""SELECT {self._PREVIEW} FROM memory_source s JOIN memory m ON m.seq=s.{target}
                WHERE s.{source}=? ORDER BY s.ordinal LIMIT ? OFFSET ?""", (seq, limit+1, offset)).fetchall()
            token = self._cursor(key, offset+limit) if len(rows) > limit else None
            return {"items": [self._preview(row) for row in rows[:limit]], "next_cursor": token}

    def delete(self, seq, revision):
        with self._transaction(write=True) as db:
            updated = db.execute("""UPDATE memory SET state='DELETED', text=NULL, turns_json=NULL,
                context_id=NULL, deleted_at=?, revision=revision+1
                WHERE seq=? AND revision=? AND state!='DELETED'""",
                                 (self._time(), self._positive(seq), self._positive(revision)))
            if updated.rowcount != 1:
                raise ValueError(f"missing or deleted memory or revision conflict: {seq}")
            db.execute("UPDATE archive_origin SET content_digest=NULL WHERE memory_seq=?", (seq,))
            self._index.remove(db, seq)
            return {"seq": seq, "state": "DELETED", "revision": revision+1}

    def merge(self, sources, text):
        if not isinstance(sources, list) or len(sources) < 2 or not isinstance(text, str) or not text.strip():
            raise ValueError("merge requires at least two sources and nonempty text")
        versions = {}
        for source in sources:
            Json.expectKeys(source, ("seq", "revision"))
            seq = self._positive(source["seq"])
            if seq in versions:
                raise ValueError("duplicate source")
            versions[seq] = self._positive(source["revision"])
        with self._transaction(write=True) as db:
            for seq, revision in versions.items():
                changed = db.execute("""UPDATE memory SET state='SUPERSEDED', revision=revision+1
                    WHERE seq=? AND revision=? AND state='ACTIVE'""", (seq, revision))
                if changed.rowcount != 1:
                    raise ValueError(f"source missing, inactive or revision conflict: {seq}")
                self._index.remove(db, seq)
            new = db.execute("""INSERT INTO memory(kind,state,created_at,text,revision)
                                VALUES('MERGED','ACTIVE',?,?,1)""", (self._time(), text)).lastrowid
            db.executemany("INSERT INTO memory_source VALUES(?,?,?)",
                           ((new, seq, i) for i, seq in enumerate(versions)))
            self._index.index(db, new, text)
            return self._record(db, db.execute("SELECT * FROM memory WHERE seq=?", (new,)).fetchone())

    @classmethod
    def migrate(cls, source: Path, destination: Path) -> Path:
        source, destination = Path(source), Path(destination)
        if source.suffix != ".jsonl" or source.is_symlink() or not source.is_file():
            raise ValueError("expected an existing JSONL file")
        if destination.is_symlink() or destination.exists() or destination.suffix not in (".db", ".sqlite", ".sqlite3"):
            raise ValueError("destination must be a new SQLite file")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # The destination becomes visible only after close and verification.
        # Linking on the same filesystem never overwrites a competing writer.
        with TemporaryDirectory(dir=destination.parent) as directory:
            stage = cls(Path(directory) / "import.sqlite")
            with stage._transaction(write=True) as db, source.open("rb") as stream:
                count = 0
                for number, raw in enumerate(stream, 1):
                    if not raw.strip():
                        continue
                    try:
                        item = Json.loads(raw.decode())
                        Json.expectKeys(item, ("seq", "archived_at", "context_id", "turns", "text"))
                        turns = item["turns"]
                        if not isinstance(turns, list) or not turns:
                            raise ValueError("missing turns")
                        for turn in turns:
                            cls._validateStoredTurn(turn)
                        stage._store(db, item["context_id"], turns, item["text"],
                                     cls._time(item["archived_at"]), cls._positive(item["seq"]))
                    except (ValueError, TypeError, KeyError, OverflowError, sqlite3.Error) as error:
                        raise ValueError(f"invalid JSONL line {number}: {error}") from error
                    count += 1
                for table in ("memory", "archive_origin", "memory_fts"):
                    if db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != count:
                        raise ValueError("incomplete memory import")
                db.execute("INSERT INTO memory_fts(memory_fts) VALUES('integrity-check')")
            with closing(sqlite3.connect(stage.path)) as db:
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise ValueError("could not finish migration")
            os.link(stage.path, destination)
        return destination

    @staticmethod
    def _validateStoredTurn(turn):
        if not isinstance(turn, dict):
            raise ValueError("invalid turn")
        # Archived attachments are references. Never open their original paths.
        if turn.get("type") in ("prompt", "read") and isinstance(turn.get("content"), list):
            turn = dict(turn)
            items = []
            for item in turn["content"]:
                if isinstance(item, dict) and item.get("type") == "file":
                    Json.expectKeys(item, ("type", "path"))
                    if not isinstance(item["path"], str) or not Path(item["path"]).is_absolute():
                        raise ValueError("invalid archived attachment")
                    items.append({"type": "text", "text": "attachment"})
                else:
                    items.append(item)
            turn["content"] = items
        TurnContext.fromJson(turn)
