import asyncio
import json
import time
from fractions import Fraction

from station import logger

_APPEND_CHAR_LIMIT = 1400
_FRAMELESS_APPEND_MAX_BYTES = 500
_ICE_GATHER_TIMEOUT_S = 2.0
_CONTEXT_MAX_CHARS = 6000

_FRAMELESS_APPEND_CHANNEL = {
    "session.commentary.append": "speakable",
    "session.instructions.append": "commentary",
    "session.thinking.append": "commentary",
}
_FRAMELESS_RENAMED = {
    "session.input_audio.mute": "input_audio.pause",
    "session.input_audio.unmute": "input_audio.resume",
}


def _chunk_utf8(text, limit=_FRAMELESS_APPEND_MAX_BYTES):
    chunks = []
    current = ""
    size = 0
    for char in text:
        piece = len(char.encode("utf-8"))
        if size + piece > limit and current:
            chunks.append(current)
            current = ""
            size = 0
        current += char
        size += piece
    if current:
        chunks.append(current)
    return chunks


def encode_client_event(protocol, event):
    if protocol != "frameless_bidi":
        return [event]
    kind = str(event.get("type") or "")
    channel = _FRAMELESS_APPEND_CHANNEL.get(kind)
    if channel:
        delegation = event.get("delegation_id") if type(event.get("delegation_id")) is str else ""
        text = event.get("content") if type(event.get("content")) is str else ""
        frames = []
        for index, piece in enumerate(_chunk_utf8(text)):
            frame = {
                "channel": channel,
                "content": [{"text": piece, "type": "input_text"}],
                "type": "delegation.context.append" if delegation else "session.context.append",
            }
            if delegation:
                frame["delegation_item_id"] = delegation
            event_id = event.get("event_id")
            if type(event_id) is str:
                frame["event_id"] = "%s_%s" % (event_id, index) if index else event_id
            frames.append(frame)
        return frames
    renamed = _FRAMELESS_RENAMED.get(kind)
    if renamed:
        out = dict(event)
        out["type"] = renamed
        return [out]
    return [event]


def decode_server_event(event):
    kind = str(event.get("type") or "")
    if kind == "delegation.created":
        item = event.get("item") if type(event.get("item")) is dict else {}
        if item.get("type") != "delegation" or item.get("target") != "client" or type(item.get("id")) is not str:
            return {"type": "delegation.ignored"}
        return {
            "delegation": {"id": item["id"], "target": "client", "type": "delegation"},
            "type": "session.delegation.created",
        }
    if kind in {"input_transcript.added", "output_transcript.added"}:
        item = event.get("item") if type(event.get("item")) is dict else {}
        text = item.get("text") if type(item.get("text")) is str else ""
        return {
            "delta": text,
            "end_ms": event.get("end_ms"),
            "start_ms": event.get("start_ms"),
            "type": "session.input_transcript.delta" if kind.startswith("input_") else "session.output_transcript.delta",
        }
    return event


def _frame_to_s16le_mono_48k(frame):
    import audioop
    import numpy as np

    raw = frame.to_ndarray()
    if raw.ndim == 2:
        if raw.shape[0] <= 8 and raw.shape[0] < raw.shape[1]:
            channels = raw.shape[0]
            mono = raw[0] if channels == 1 else raw.mean(axis=0)
        else:
            channels = raw.shape[1]
            mono = raw[:, 0] if channels == 1 else raw.mean(axis=1)
    else:
        mono = raw
    mono = np.asarray(mono, dtype=np.float64)
    fmt = (frame.format.name if frame.format is not None else "").lower()
    if "flt" in fmt or "f32" in fmt or mono.dtype == np.float32 or abs(mono).max(initial=0) <= 1.5:
        pcm = np.clip(mono * 32767.0, -32768, 32767).astype(np.int16).tobytes()
    else:
        pcm = np.clip(mono, -32768, 32767).astype(np.int16).tobytes()
    src_rate = frame.sample_rate or 48000
    if src_rate != 48000:
        pcm, _ = audioop.ratecv(pcm, 2, 1, src_rate, 48000, None)
    return pcm


class GptLiveSession:
    def __init__(
        self,
        *,
        open_session,
        release_session=None,
        push_audio_pcm_48k=None,
        on_delegation=None,
    ):
        self._open_session = open_session
        self._release_session = release_session
        self._push_audio_pcm_48k = push_audio_pcm_48k
        self._on_delegation = on_delegation
        self._pc = None
        self._channel = None
        self._track = None
        self._protocol = "live"
        self._release_id = ""
        self._closed = False
        self._tasks = []
        self._transcript = []
        self._event_seq = 0
        self._delegation_lock = asyncio.Lock()

    async def start(self):
        import numpy as np
        import av
        from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription

        session = self

        class OutboundPCMTrack(MediaStreamTrack):
            kind = "audio"

            def __init__(self):
                super().__init__()
                self._sample_rate = 48000
                self._samples = 960
                self._time_base = Fraction(1, self._sample_rate)
                self._pts = 0
                self._t0 = time.time()
                self._buf = bytearray()

            async def push_pcm_mono_s16le(self, pcm):
                if pcm:
                    self._buf.extend(pcm)

            async def recv(self):
                target = self._t0 + (self._pts / self._sample_rate)
                delay = target - time.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                need = self._samples * 2
                if len(self._buf) >= need:
                    chunk = bytes(self._buf[:need])
                    del self._buf[:need]
                else:
                    chunk = bytes(self._samples * 2)
                mono = np.frombuffer(chunk, dtype=np.int16)
                if mono.size < self._samples:
                    mono = np.pad(mono, (0, self._samples - mono.size))
                stereo = np.column_stack((mono, mono)).reshape(-1)
                frame = av.AudioFrame(format="s16", layout="stereo", samples=self._samples)
                frame.planes[0].update(stereo.astype(np.int16).tobytes())
                frame.sample_rate = self._sample_rate
                frame.pts = self._pts
                frame.time_base = self._time_base
                self._pts += self._samples
                return frame

        pc = RTCPeerConnection()
        track = OutboundPCMTrack()
        pc.addTrack(track)
        channel = pc.createDataChannel("oai-events")
        self._pc = pc
        self._track = track
        self._channel = channel

        @channel.on("message")
        def on_message(message):
            asyncio.create_task(session._handle_message(message))

        @pc.on("track")
        def on_track(remote):
            if remote.kind == "audio":
                session._tasks.append(asyncio.create_task(session._pump_remote(remote)))

        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        await self._wait_ice(pc)
        sdp = pc.localDescription.sdp if pc.localDescription is not None else ""
        if not sdp:
            raise RuntimeError("GPT-Live local SDP offer is missing")
        opened = await self._open_session(sdp)
        if type(opened) is not dict or not opened.get("ok"):
            raise RuntimeError((opened or {}).get("error") or "GPT-Live session creation failed")
        answer = str(opened.get("sdp") or "").strip()
        if not answer.startswith("v=0"):
            raise RuntimeError("GPT-Live session creation returned no SDP answer")
        self._protocol = "frameless_bidi" if opened.get("protocol") == "frameless_bidi" else "live"
        self._release_id = str(opened.get("release_id") or "")
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))

    async def append_pcm_48k_mono(self, pcm_s16le_mono_48k):
        if self._closed or self._track is None or not pcm_s16le_mono_48k:
            return
        await self._track.push_pcm_mono_s16le(pcm_s16le_mono_48k)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        if self._pc is not None:
            try:
                await self._pc.close()
            except Exception:
                pass
            self._pc = None
        release_id = self._release_id
        self._release_id = ""
        if release_id and self._release_session is not None:
            try:
                await self._release_session(release_id)
            except Exception as exc:
                logger.info("GPT-Live release failed error=%s", exc)

    async def _wait_ice(self, pc):
        if pc.iceGatheringState == "complete":
            return
        done = asyncio.Event()

        @pc.on("icegatheringstatechange")
        def on_ice():
            if pc.iceGatheringState == "complete":
                done.set()

        try:
            await asyncio.wait_for(done.wait(), _ICE_GATHER_TIMEOUT_S)
        except asyncio.TimeoutError:
            return

    async def _pump_remote(self, track):
        while not self._closed:
            try:
                frame = await track.recv()
            except Exception:
                return
            if self._push_audio_pcm_48k is None:
                continue
            pcm = _frame_to_s16le_mono_48k(frame)
            result = self._push_audio_pcm_48k(pcm)
            if asyncio.iscoroutine(result):
                await result

    async def _handle_message(self, message):
        if self._closed:
            return
        raw = message.decode("utf-8", "replace") if isinstance(message, (bytes, bytearray)) else str(message)
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            return
        if type(event) is not dict:
            return
        event = decode_server_event(event)
        kind = str(event.get("type") or "")
        if kind == "session.input_transcript.delta":
            delta = event.get("delta") if type(event.get("delta")) is str else ""
            if delta:
                self._transcript.append(delta)
                joined = "".join(self._transcript)
                if len(joined) > _CONTEXT_MAX_CHARS:
                    self._transcript = [joined[-_CONTEXT_MAX_CHARS:]]
            return
        if kind == "session.delegation.created":
            delegation = event.get("delegation") if type(event.get("delegation")) is dict else {}
            delegation_id = delegation.get("id") if type(delegation.get("id")) is str else ""
            asyncio.create_task(self._run_delegation(delegation_id))

    async def _run_delegation(self, delegation_id):
        if self._on_delegation is None:
            return
        async with self._delegation_lock:
            request = "".join(self._transcript).strip() or "The user asked for help on the live call."
            try:
                reply = await self._on_delegation(delegation_id, request)
            except Exception as exc:
                logger.error("GPT-Live delegation failed error=%s", exc, exc_info=exc)
                reply = "I could not finish that request."
            text = (reply or "").strip() or "Done."
            self._append_commentary(delegation_id, text)

    def _next_event_id(self):
        self._event_seq += 1
        return "say_%s" % self._event_seq

    def _append_commentary(self, delegation_id, content):
        if self._channel is None:
            return
        text = content or ""
        start = 0
        while start < len(text):
            chunk = text[start : start + _APPEND_CHAR_LIMIT]
            start += _APPEND_CHAR_LIMIT
            event = {
                "content": chunk,
                "delegation_id": delegation_id or None,
                "event_id": self._next_event_id(),
                "type": "session.commentary.append",
            }
            for frame in encode_client_event(self._protocol, event):
                try:
                    self._channel.send(json.dumps(frame))
                except Exception as exc:
                    logger.info("GPT-Live commentary send failed error=%s", exc)
                    return
