import asyncio
import logging
import os
import re
import shutil
import sqlite3
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

import tantivy

logger = logging.getLogger(__name__)

UNIQUE_CONTENT_TYPES = frozenset({"working"})
UNIT_COLUMNS = (
    "id",
    "origin_id",
    "state",
    "timestamp",
    "content",
    "index_text",
    "type",
    "frequency",
    "category",
    "updated_at",
    "updated_at_timestamp",
    "mutable",
)
_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


class Sqlite:
    def __init__(self, path):
        self.path = path
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._conn = None
        self._lock = Lock()
        self._loop = None

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._conn = await self._loop.run_in_executor(self._pool, self._connect)

    async def close(self):
        if self._conn is not None:
            await self._loop.run_in_executor(self._pool, self._conn.close)
            self._conn = None
        await self._loop.run_in_executor(None, self._pool.shutdown, True)

    def _connect(self):
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _run(self, fn, *args):
        with self._lock:
            try:
                return fn(*args)
            except (sqlite3.ProgrammingError, sqlite3.OperationalError) as exc:
                if "closed" not in str(exc).lower() and "cannot operate" not in str(exc).lower():
                    raise
                self._conn = self._connect()
                return fn(*args)

    def _execute(self, sql, parameters):
        cursor = self._conn.cursor()
        cursor.execute(sql, parameters)
        self._conn.commit()
        return cursor

    def _fetchall(self, sql, parameters):
        cursor = self._conn.cursor()
        cursor.execute(sql, parameters)
        return cursor.fetchall()

    def _fetchone(self, sql, parameters):
        cursor = self._conn.cursor()
        cursor.execute(sql, parameters)
        return cursor.fetchone()

    async def execute(self, sql, parameters=()):
        return await self._loop.run_in_executor(self._pool, self._run, self._execute, sql, parameters)

    async def fetchall(self, sql, parameters=()):
        return await self._loop.run_in_executor(self._pool, self._run, self._fetchall, sql, parameters)

    async def fetchone(self, sql, parameters=()):
        return await self._loop.run_in_executor(self._pool, self._run, self._fetchone, sql, parameters)


class Store:
    def __init__(
        self,
        *,
        db_path,
        index_path,
        tokenizer_name=None,
        allow_download=False,
        tokenizer_dir="tokenizers_cache",
    ):
        self.db_path = db_path
        self.index_path = index_path
        self.tokenizer_name = (tokenizer_name or "").strip() or None
        self.allow_download = bool(allow_download)
        self.tokenizer_dir = tokenizer_dir
        self.tokenizer = None
        self.sql = Sqlite(db_path)
        self._index = None
        self._writer = None
        self._schema = None
        self._needs_reindex = False

    async def start(self):
        await self.sql.start()
        await self._init_schema()
        await self._init_tokenizer()
        self._init_index()
        if self._needs_reindex:
            await self._reindex_all()

    async def close(self):
        if self._writer is not None:
            self._writer.wait_merging_threads()
            self._writer = None
        self._index = None
        await self.sql.close()

    async def _init_schema(self):
        await self.sql.execute(
            """
            CREATE TABLE IF NOT EXISTS unit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                origin_id INTEGER,
                state INTEGER,
                timestamp INTEGER,
                content TEXT,
                index_text TEXT,
                type TEXT,
                frequency INTEGER,
                category TEXT,
                updated_at INTEGER,
                updated_at_timestamp INTEGER,
                mutable INTEGER DEFAULT 1
            )
            """
        )
        await self.sql.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                tokenizer_type TEXT
            )
            """
        )
        unit_columns = await self.sql.fetchall("PRAGMA table_info(unit)")
        unit_names = {row[1] for row in unit_columns}
        if "index_text" not in unit_names:
            await self.sql.execute("ALTER TABLE unit ADD COLUMN index_text TEXT")
        await self.sql.execute(
            """
            DELETE FROM unit
            WHERE type = 'working'
              AND id NOT IN (
                SELECT MIN(id) FROM unit WHERE type = 'working' GROUP BY content
              )
            """
        )
        await self.sql.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_unit_working_content
            ON unit(content)
            WHERE type = 'working'
            """
        )

    async def _init_tokenizer(self):
        from transformers import AutoTokenizer

        row = await self.sql.fetchone("SELECT tokenizer_type FROM metadata LIMIT 1")
        stored = row[0] if row else None
        tokenizer_name = self.tokenizer_name
        if not tokenizer_name:
            raise RuntimeError("anya memory.tokenizer_name is required")

        if stored != tokenizer_name:
            await self.sql.execute("DELETE FROM metadata")
            await self.sql.execute(
                "INSERT INTO metadata (tokenizer_type) VALUES (?)",
                (tokenizer_name,),
            )
            self._needs_reindex = True
            if os.path.isdir(self.index_path):
                shutil.rmtree(self.index_path)

        safe_name = tokenizer_name.replace("/", "_").replace("\\", "_")
        local_path = os.path.join(self.tokenizer_dir, safe_name)
        os.makedirs(self.tokenizer_dir, exist_ok=True)

        if os.path.exists(local_path):
            logger.info("anya loading tokenizer from local path=%s", local_path)
            self.tokenizer = AutoTokenizer.from_pretrained(local_path, trust_remote_code=True)
            return

        if not self.allow_download:
            raise RuntimeError(
                "anya tokenizer %r not found at %s and allow_download=false"
                % (tokenizer_name, local_path)
            )

        logger.info("anya downloading tokenizer name=%s", tokenizer_name)
        self.tokenizer = AutoTokenizer.from_pretrained(tokenizer_name, trust_remote_code=True)
        self.tokenizer.save_pretrained(local_path)
        logger.info("anya saved tokenizer path=%s", local_path)

    def _tokenize_for_index(self, text, add_special_tokens=False):
        if not text:
            return ""
        if not self.tokenizer:
            return text
        tokens = self.tokenizer.tokenize(text, add_special_tokens=add_special_tokens)
        return " ".join(tokens)

    def _escape_tantivy_query(self, query):
        if not query:
            return query
        return _SPECIAL_RE.sub(r"\\\1", query)

    def _normalize_query(self, query, *, normalize_space=True):
        if not query:
            return None
        text = unicodedata.normalize("NFC", query)
        parts = set()
        q1 = self._tokenize_for_index(text, add_special_tokens=False)
        if q1:
            parts.add("(%s)" % self._escape_tantivy_query(q1))
        if normalize_space:
            q2 = self._tokenize_for_index(" " + text, add_special_tokens=False)
            if q2:
                parts.add("(%s)" % self._escape_tantivy_query(q2))
        if not parts:
            return None
        return " OR ".join(parts)

    def _init_index(self):
        os.makedirs(self.index_path, exist_ok=True)
        builder = tantivy.SchemaBuilder()
        builder.add_text_field("id", stored=True)
        # LLM-tokenized text is whitespace-joined; use whitespace analyzer like DA.
        builder.add_text_field(
            "index_text",
            stored=False,
            tokenizer_name="whitespace",
        )
        builder.add_text_field(
            "content",
            stored=False,
            tokenizer_name="whitespace",
        )
        self._schema = builder.build()
        try:
            self._index = tantivy.Index(self._schema, path=self.index_path)
        except ValueError:
            shutil.rmtree(self.index_path)
            os.makedirs(self.index_path, exist_ok=True)
            self._index = tantivy.Index(self._schema, path=self.index_path)
            self._needs_reindex = True
        self._writer = self._index.writer()

    async def _reindex_all(self):
        rows = await self.sql.fetchall("SELECT id, content, index_text FROM unit")
        for unit_id, content, index_text in rows:
            self._index_add(unit_id, content or "", index_text or "")
        if rows:
            self._writer.commit()
        self._needs_reindex = False

    def _row_to_unit(self, row):
        return dict(zip(UNIT_COLUMNS, row))

    async def search(self, query, limit):
        self._index.reload()
        searcher = self._index.searcher()
        query_str = self._normalize_query(query)
        if not query_str:
            return []
        parsed = self._index.parse_query(query_str, ["index_text", "content"])
        results = searcher.search(parsed, limit)
        unit_ids = []
        for _score, address in results.hits:
            doc = searcher.doc(address)
            doc_id = doc.get_first("id")
            if not isinstance(doc_id, str) or not doc_id.isdigit():
                raise ValueError("tantivy doc id must be a decimal integer string")
            unit_ids.append(int(doc_id))
        if not unit_ids:
            return []
        placeholders = ",".join(["?"] * len(unit_ids))
        rows = await self.sql.fetchall(
            "SELECT %s FROM unit WHERE id IN (%s)" % (", ".join(UNIT_COLUMNS), placeholders),
            unit_ids,
        )
        by_id = {row[0]: self._row_to_unit(row) for row in rows}
        return [by_id[unit_id] for unit_id in unit_ids if unit_id in by_id]

    async def units_by_type(self, types):
        placeholders = ",".join(["?"] * len(types))
        rows = await self.sql.fetchall(
            "SELECT %s FROM unit WHERE type IN (%s) ORDER BY state DESC, id DESC"
            % (", ".join(UNIT_COLUMNS), placeholders),
            list(types),
        )
        return [self._row_to_unit(row) for row in rows]

    async def count_by_type(self, mem_type):
        row = await self.sql.fetchone("SELECT COUNT(*) FROM unit WHERE type = ?", (mem_type,))
        return row[0] if row else 0

    async def increment_frequency(self, unit_ids):
        if not unit_ids:
            return
        placeholders = ",".join(["?"] * len(unit_ids))
        await self.sql.execute(
            "UPDATE unit SET frequency = frequency + 1 WHERE id IN (%s)" % placeholders,
            list(unit_ids),
        )

    async def find_id_by_content(self, mem_type, content, *, exclude_id=None):
        if mem_type not in UNIQUE_CONTENT_TYPES:
            return None
        if exclude_id is None:
            row = await self.sql.fetchone(
                "SELECT id FROM unit WHERE type = ? AND content = ? LIMIT 1",
                (mem_type, content),
            )
        else:
            row = await self.sql.fetchone(
                "SELECT id FROM unit WHERE type = ? AND content = ? AND id != ? LIMIT 1",
                (mem_type, content, exclude_id),
            )
        return row[0] if row else None

    def _index_add(self, unit_id, content, index_text=""):
        self._writer.add_document(
            tantivy.Document(
                id=str(unit_id),
                content=self._tokenize_for_index(content or ""),
                index_text=self._tokenize_for_index(index_text or ""),
            )
        )

    def _index_delete(self, unit_id):
        self._writer.delete_documents_by_term("id", str(unit_id))

    async def add_unit(
        self, *, content, mem_type, state=0, mutable=True, category=None, index_text=""
    ):
        now = time.time_ns() // 1_000_000_000
        if mem_type in UNIQUE_CONTENT_TYPES and await self.find_id_by_content(mem_type, content):
            return None
        try:
            cursor = await self.sql.execute(
                """
                INSERT INTO unit (
                    content, index_text, type, origin_id, state, timestamp, frequency,
                    updated_at, updated_at_timestamp, mutable, category
                ) VALUES (?, ?, ?, NULL, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    content,
                    index_text or "",
                    mem_type,
                    state,
                    now,
                    state,
                    now,
                    1 if mutable else 0,
                    category,
                ),
            )
        except sqlite3.IntegrityError:
            return None
        unit_id = cursor.lastrowid
        if not unit_id:
            return None
        self._index_add(unit_id, content, index_text or "")
        self._writer.commit()
        return unit_id

    async def update_unit(self, unit_id, content, *, state, index_text=None):
        row = await self.sql.fetchone(
            "SELECT type, index_text FROM unit WHERE id = ?", (unit_id,)
        )
        if row and row[0] in UNIQUE_CONTENT_TYPES:
            if await self.find_id_by_content(row[0], content, exclude_id=unit_id):
                return False
        now = time.time_ns() // 1_000_000_000
        stored_index = index_text if index_text is not None else ((row[1] if row else "") or "")
        try:
            await self.sql.execute(
                """
                UPDATE unit
                SET content = ?, index_text = ?, updated_at = ?, updated_at_timestamp = ?
                WHERE id = ?
                """,
                (content, stored_index, state, now, unit_id),
            )
        except sqlite3.IntegrityError:
            return False
        self._index_delete(unit_id)
        self._index_add(unit_id, content, stored_index)
        self._writer.commit()
        return True

    async def delete_unit(self, unit_id):
        await self.sql.execute("DELETE FROM unit WHERE id = ?", (unit_id,))
        self._index_delete(unit_id)
        self._writer.commit()
        return True
