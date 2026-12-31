import time

from station.prototypes.boundary import validate_inbound_message_fields
from station.prototypes.chat_history import (
    load_messages,
    new_message_id,
    note_chat_opened,
    remember_chat_route,
    save_messages,
    with_attachment_notes,
)
from station.prototypes.unread_turn import UnreadTurn as SharedUnreadTurn


class UnreadTurn(SharedUnreadTurn):
    def __init__(self, owner):
        super().__init__(owner, lock_where="anya unread turn", task_name="anya-queued-turn")

    def note_arrived_chat(self, data, chat_id, acct_id):
        if not acct_id or not chat_id:
            return
        fields = validate_inbound_message_fields(data)
        note_chat_opened(
            self.owner.storage_dir,
            acct_id,
            chat_id,
            platform=fields["platform"],
            chat_type=fields["chat_type"],
            user_id=fields["user_id"],
            sender=fields["sender"],
        )

    def append_user_turn(
        self,
        *,
        acct_id,
        chat_id,
        user_text,
        sender=None,
        attachments=None,
        platform="",
        chat_type="",
        unread=False,
        starts_turn=False,
    ):
        stored_text = with_attachment_notes(user_text, attachments)
        history = load_messages(self.owner.storage_dir, acct_id, chat_id)
        message_id = None
        if stored_text:
            user_message = {
                "role": "user",
                "content": stored_text,
                "id": new_message_id(),
                "seq": time.time_ns(),
            }
            if unread:
                user_message["read"] = False
            if starts_turn:
                user_message["starts_turn"] = True
            if sender:
                user_message["sender"] = sender
            if attachments:
                user_message["attachments"] = attachments
            history.append(user_message)
            save_messages(self.owner.storage_dir, acct_id, chat_id, history)
            message_id = user_message["id"]
        remember_chat_route(
            self.owner.storage_dir,
            acct_id,
            chat_id,
            platform=platform,
            chat_type=chat_type,
        )
        return message_id
