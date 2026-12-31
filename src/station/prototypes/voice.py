import os

from station import logger
from station.prototypes.voice_policy import (
    audio_file_suffix,
    ffmpeg_path,
    is_ogg_opus_audio,
    should_send_voice_reply,
    transcode_audio_to_ogg_opus,
)


class PrototypeVoice:
    async def _prepare_voice_input(self, attachments, *, transcribe, keep_untranscribed=False):
        remaining = []
        transcripts = []
        had_audio = False
        audio_count = sum(
            1
            for attachment in attachments
            if self._is_audio_attachment(attachment, local_path=self._attachment_str(attachment, "local_path"))
        )
        for attachment in attachments:
            local_path = self._attachment_str(attachment, "local_path")
            if not self._is_audio_attachment(attachment, local_path=local_path):
                remaining.append(attachment)
                continue
            had_audio = True
            display_name = self._attachment_display_name(attachment, local_path=local_path)
            if not local_path or not os.path.exists(local_path):
                logger.warning(
                    "voice input missing local audio path model_id=%s attachment=%s",
                    self.model_id,
                    display_name,
                )
                continue
            transcript = (await transcribe(attachment, local_path, display_name) or "").strip()
            if not transcript:
                if keep_untranscribed:
                    remaining.append(attachment)
                continue
            if audio_count > 1:
                transcripts.append("[voice message: %s]\n%s" % (display_name, transcript))
            else:
                transcripts.append(transcript)
        return remaining, "\n\n".join(transcripts), had_audio

    def _combine_user_text(self, *, text, transcript_text):
        parts = []
        if text:
            parts.append(text)
        if transcript_text:
            parts.append(("[voice_transcript]\n" + transcript_text) if text else transcript_text)
        return "\n\n".join(parts).strip()

    def _should_send_voice_reply(self, *, incoming_had_audio, reply_mode="voice_only"):
        return should_send_voice_reply(reply_mode=reply_mode, incoming_had_audio=incoming_had_audio)

    def _voice_attachment_from_bytes(self, audio_bytes, *, content_type="", name="voice"):
        if not audio_bytes:
            return None
        att_type = "voice"
        suffix = ".ogg"
        mime = "audio/ogg"
        if not is_ogg_opus_audio(audio_bytes, content_type):
            if ffmpeg_path():
                converted = transcode_audio_to_ogg_opus(audio_bytes)
                if converted:
                    audio_bytes = converted
                    content_type = "audio/ogg"
            else:
                logger.warning(
                    "ffmpeg missing; sending voice reply as an audio file model_id=%s",
                    self.model_id,
                )
                att_type = "audio"
                mime = (content_type or "audio/mpeg").split(";")[0].strip().lower() or "audio/mpeg"
                suffix = audio_file_suffix(mime)
        if is_ogg_opus_audio(audio_bytes, content_type):
            att_type = "voice"
            suffix = ".ogg"
            mime = "audio/ogg"
        meta = self.save_temp(
            data=audio_bytes,
            original_name="%s%s" % (name, suffix),
            mime_type=mime,
            ext=suffix.lstrip("."),
        )
        return {"type": att_type, "file_id": meta["file_id"]}

    def _voice_attachment_from_path(self, path):
        if not path or not os.path.isfile(path):
            return None
        with open(path, "rb") as handle:
            audio_bytes = handle.read()
        name = os.path.splitext(os.path.basename(path))[0] or "voice"
        return self._voice_attachment_from_bytes(audio_bytes, name=name)

    def _voice_attachments_for_platform(self, attachments, *, platform=""):
        if (platform or "").strip().lower() not in {"telegram", "matrix", "whatsapp", "signal"}:
            return attachments
        out = []
        for item in attachments or []:
            kind = (item.get("type") or "").strip().lower()
            if kind not in {"audio", "voice"}:
                out.append(item)
                continue
            file_id = (item.get("file_id") or "").strip()
            path = ""
            if file_id:
                try:
                    path = self.resolve_file_id(file_id)
                except Exception:
                    path = ""
            converted = self._voice_attachment_from_path(path) if path else None
            out.append(converted or item)
        return out

    async def _send_voice_bytes(
        self,
        *,
        chat_id,
        acct_id,
        audio_bytes,
        content_type="",
        name="voice",
        platform="",
        chat_type="",
    ):
        attachment = self._voice_attachment_from_bytes(
            audio_bytes,
            content_type=content_type,
            name=name,
        )
        if attachment is None:
            return
        await self.send_outbound(
            attachments=[attachment],
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=chat_type)

    async def _send_text_and_maybe_voice(
        self,
        *,
        chat_id,
        acct_id,
        text,
        include_voice,
        synthesize,
        platform="",
        chat_type="",
        reply_to="",
    ):
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=chat_type,
            reply_to=reply_to or "")
        if not include_voice:
            return
        try:
            await synthesize(text)
        except Exception as e:
            logger.error(
                "voice reply failed model_id=%s chat_id=%s acct_id=%s error=%s",
                self.model_id,
                chat_id,
                acct_id,
                e,
                exc_info=e,
            )
