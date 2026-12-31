from pathlib import Path

from station.prototypes.boundary import ext_mapping_get as mapping_get

from .store import UNIQUE_CONTENT_TYPES, Store

WORKING = "working"
PERSISTENT = "persistent"
ADD_TYPES = {WORKING, PERSISTENT}
SEARCH_TYPES = {PERSISTENT}
PROTECTED_CATEGORIES = {"developer"}


def _conductor_root():
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "station" / "src").is_dir() and (parent / "config").is_dir():
            return parent
    return here.parents[3]


_CONDUCTOR_ROOT = _conductor_root()
DEFAULT_TOKENIZER_NAME = "Qwen/Qwen3-235B-A22B-Instruct-2507"
DEFAULT_TOKENIZER_DIR = "tokenizers_cache"


def resolve_tokenizer_dir(tokenizer_dir):
    path = Path((tokenizer_dir or DEFAULT_TOKENIZER_DIR).strip() or DEFAULT_TOKENIZER_DIR)
    if not path.is_absolute():
        path = _CONDUCTOR_ROOT / path
    return str(path.resolve())


def memory_options_from_mapping(raw):
    """Read [memory] from anya config / model settings."""
    memory = mapping_get(raw, "memory", (dict,), {})
    tokenizer_name = mapping_get(memory, "tokenizer_name", (str,), DEFAULT_TOKENIZER_NAME).strip()
    if not tokenizer_name:
        raise ValueError("memory.tokenizer_name is required")
    return {
        "unit_size": mapping_get(memory, "unit_size", (int,), 2048),
        "index_size": mapping_get(memory, "index_size", (int,), 256),
        "max_working_units": mapping_get(memory, "max_working_memory_units", (int,), 16),
        "search_limit": mapping_get(
            mapping_get(memory, "search", (dict,), {}),
            "limit",
            (int,),
            30,
        ),
        "tokenizer_name": tokenizer_name,
        "allow_download": mapping_get(memory, "allow_download", (bool,), True),
        "tokenizer_dir": resolve_tokenizer_dir(
            mapping_get(memory, "tokenizer_dir", (str,), DEFAULT_TOKENIZER_DIR)
        ),
    }


class Memory:
    def __init__(
        self,
        *,
        db_path,
        index_path,
        unit_size=2048,
        index_size=256,
        max_working_units=16,
        search_limit=30,
        tokenizer_name=DEFAULT_TOKENIZER_NAME,
        allow_download=True,
        tokenizer_dir=None,
    ):
        self.unit_size = unit_size
        self.index_size = index_size
        self.max_working_units = max_working_units
        self.search_limit = search_limit
        self._state = 0
        self.store = Store(
            db_path=db_path,
            index_path=index_path,
            tokenizer_name=tokenizer_name,
            allow_download=allow_download,
            tokenizer_dir=resolve_tokenizer_dir(tokenizer_dir),
        )

    async def start(self):
        await self.store.start()

    async def stop(self):
        await self.store.close()

    def _next_state(self):
        self._state += 1
        return self._state

    async def working_units(self):
        return await self.store.units_by_type([WORKING])

    async def add(self, contents, mem_type, *, mutable=True, category=None, indexes=None):
        if mem_type not in ADD_TYPES:
            raise ValueError("type must be working or persistent")
        inputs = [item for item in contents if item]
        if not inputs:
            raise ValueError("empty")
        if any(len(item) > self.unit_size for item in inputs):
            raise ValueError("too_long")
        index_list = _normalize_indexes(inputs, indexes)
        if any(len(item) > self.index_size for item in index_list):
            raise ValueError("index_too_long")

        if mem_type in UNIQUE_CONTENT_TYPES:
            unique = []
            unique_indexes = []
            seen = set()
            for item, index_text in zip(inputs, index_list):
                if item in seen:
                    continue
                seen.add(item)
                if await self.store.find_id_by_content(mem_type, item):
                    continue
                unique.append(item)
                unique_indexes.append(index_text)
            if not unique:
                return []
            inputs = unique
            index_list = unique_indexes

        if mem_type == WORKING and self.max_working_units is not None:
            current = await self.store.count_by_type(WORKING)
            if current + len(inputs) > self.max_working_units:
                raise ValueError("limit_reached")

        state = self._next_state()
        ids = []
        for item, index_text in zip(inputs, index_list):
            unit_id = await self.store.add_unit(
                content=item,
                mem_type=mem_type,
                state=state,
                mutable=mutable,
                category=category,
                index_text=index_text,
            )
            if unit_id:
                ids.append(unit_id)
        if not ids:
            if mem_type in UNIQUE_CONTENT_TYPES:
                return []
            raise ValueError("rejected")
        return ids

    async def search(self, query):
        results = await self.store.search(query, self.search_limit)
        hits = []
        found_ids = []
        seen = set()
        for row in results:
            unit_id = row.get("id")
            if unit_id is None or unit_id in seen:
                continue
            if row.get("type") not in SEARCH_TYPES:
                continue
            seen.add(unit_id)
            found_ids.append(unit_id)
            hits.append(
                {
                    "id": unit_id,
                    "type": row.get("type"),
                    "content": row.get("content") or "",
                    "index": row.get("index_text") or "",
                    "category": row.get("category"),
                    "frequency": row.get("frequency") or 0,
                    "state": row.get("state"),
                    "updated_at": row.get("updated_at"),
                }
            )
        if found_ids:
            await self.store.increment_frequency(found_ids)
        return hits

    def _protected(self, row):
        return (row.get("category") or "").strip() in PROTECTED_CATEGORIES

    async def update(self, query, old_content, new_content, *, only_mutable=True, index=None):
        if not query or not old_content or not new_content:
            raise ValueError("Query, old_content, and new_content must be provided")
        if len(old_content) > self.unit_size:
            raise ValueError("old_content_too_long")
        if len(new_content) > self.unit_size:
            raise ValueError("new_content_too_long")
        index = (index or "").strip()
        if len(index) > self.index_size:
            raise ValueError("index_too_long")

        results = await self.store.search(query, self.search_limit)
        planned = []
        needs_index = False
        for row in results:
            if only_mutable and not row.get("mutable", 1):
                continue
            if row.get("type") not in ADD_TYPES:
                continue
            if self._protected(row):
                continue
            content = row.get("content") or ""
            if old_content not in content:
                continue
            updated = content.replace(old_content, new_content)
            if len(updated) > self.unit_size:
                raise ValueError("updated_content_too_long")
            existing_index = (row.get("index_text") or "").strip()
            if existing_index:
                needs_index = True
            planned.append((row["id"], updated, existing_index))

        if needs_index and not index:
            raise ValueError("index is required because matched memory has an index")

        state = self._next_state()
        updated_ids = []
        for unit_id, updated, existing_index in planned:
            next_index = index if existing_index else None
            if await self.store.update_unit(
                unit_id, updated, state=state, index_text=next_index
            ):
                updated_ids.append(unit_id)
        return updated_ids

    async def delete(self, query, *, only_mutable=True):
        if not query:
            raise ValueError("Query must be provided")
        results = await self.store.search(query, self.search_limit)
        deleted_ids = []
        for row in results:
            if only_mutable and not row.get("mutable", 1):
                continue
            if row.get("type") not in ADD_TYPES:
                continue
            if self._protected(row):
                continue
            if await self.store.delete_unit(row["id"]):
                deleted_ids.append(row["id"])
        return deleted_ids


def _normalize_indexes(contents, indexes):
    if indexes is None:
        return [""] * len(contents)
    if isinstance(indexes, str):
        return [indexes.strip()] * len(contents)
    if len(indexes) != len(contents):
        raise ValueError("indexes length must match contents")
    return [(item or "").strip() for item in indexes]
