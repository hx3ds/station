import asyncio

from station.prototypes.chat_history import (
    list_unread_messages,
    read_message_keys,
    set_messages_read,
    take_unread_messages,
)
from station.timeouts import BoundedLock


class TurnReadState:
    def __init__(self):
        self.read_before = set()
        self.fetched = []
        self.checked = []


class UnreadTurn:
    def __init__(self, owner, *, lock_where, task_name):
        self.owner = owner
        self.lock = BoundedLock(where=lock_where)
        self.active = False
        self.scheduled = False
        self.task_name = task_name

    def queue_lock(self):
        return self.lock

    def is_active(self):
        return self.active

    def is_busy(self):
        return self.active or self.scheduled

    def hold(self):
        self.active = True

    def release(self):
        self.active = False

    async def claim(self, *, fetch_n):
        async with self.lock:
            if self.active:
                return None
            self.active = True
            self.scheduled = False
            try:
                state = TurnReadState()
                state.read_before = read_message_keys(self.owner.storage_dir)
                fetched = take_unread_messages(self.owner.storage_dir, fetch_n)
                set_messages_read(self.owner.storage_dir, fetched, read=True)
                state.fetched = fetched
                return state, fetched
            except BaseException:
                self.active = False
                raise

    def revert_reads(self, state):
        refs = list(state.fetched)
        for item in state.checked:
            if item["was_read_before"]:
                continue
            refs.append(item["ref"])
        if not refs:
            return
        set_messages_read(self.owner.storage_dir, refs, read=False)

    def next_starter(self, *, after_seq=None):
        for row in list_unread_messages(self.owner.storage_dir):
            if not row.get("starts_turn"):
                continue
            if after_seq is not None and (row.get("seq") or 0) <= after_seq:
                continue
            return row
        return None

    async def kick(self, *, after_seq=None):
        async with self.lock:
            if self.is_busy():
                return
            item = self.next_starter(after_seq=after_seq)
            if item is None:
                return
            item = dict(item)
            self.scheduled = True
        asyncio.create_task(self.owner._run_queued_unread_turn(item), name=self.task_name)
