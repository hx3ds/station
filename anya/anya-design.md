# Anya design

Station kind `anya`: Anya is the agent. Hermes is the engine. Eva's prototype supplies the chat turn. Memory tools stay.

`AnyaPrototype` subclasses `HermesPrototype`. Hermes owns the gateway, the model, provider login, and the tool process. Eva owns how a turn is claimed and how a reply is addressed. User-facing name, errors, and `SOUL.md` are Anya.

## Chat

One Anya session is shared by every chat. A user message is stored unread. A turn fetches unread messages, newest first, and marks them read. The final Anya assistant message is the reply in the chat that started the turn. `send_message` carries progress, files, or a message to another chat that has already started.

During the turn Anya can call `check_unread_messages` until none remain, plus `list_chats`, `get_chat_history`, and `view_attachment`. Each later model round in the same turn re-reads leftover unread and, if any remain, injects Eva's leftover-unread notice at the end of the messages. The notice is not the new Telegram text. Call `check_unread_messages` to read it. Messages that arrive during the turn stay unread until that call.

## Tools

| Tool | Owner |
|---|---|
| `file`, `terminal`, `web`, `vision`, `image_gen`, `tts` | Hermes |
| `x_search` | Hermes, when a stored xAI credential exists |
| `video`, `video_gen` | Hermes, when `[media] video = true` |
| `send_message` | Hermes `station-chat` plugin |
| `list_chats`, `get_chat_history`, `check_unread_messages`, `view_attachment` | anya, calling Eva's chat helpers |
| `search_memory`, `add_memory`, `update_memory`, `delete_memory` | anya |
| `prop_status`, `prop_record`, `prop_channels`, `prop_payloads`, `prop_session`, `prop_simulate`, `prop_job`, `prop_runs` | prop, when `[prop] enabled = true` |

Native Hermes `memory` stays off. Vision, STT, and TTS are on. Video and live voice stay off until config turns them on. The anya plugin posts tool calls to a localhost server in the Station process.

## Media and search

Anya keeps every OAuth login and API key. For every task it uses the last saved credential first, then other stored credentials that support that task. `/model <task> <provider> <model>` and `/<task> <provider> <model>` pin the model that provider uses for that task. `/model <name>` still sets the current chat model. Pins live in `model_overlay.json` and survive Hermes config rewrite. A 401/403 or quota error continues to the next stored credential. Vision and video understand follow the selected model: Nous and local vision only when that model sees images, MiniMax vision and video understand on MiniMax-M3 or later, and video understand only when the model takes video. Inbound photos attach to the Hermes session. When the last saved chat model sees images, Hermes uses native image input. When it cannot, Hermes runs `vision_analyze` with the last saved vision-capable credential, then fallback. `view_attachment` returns the local path plus image and video metadata, and a viewed image is injected into the next model request. `/image <prompt>` generates a photo and sends it to the current chat. Generated images, videos, and speech from Hermes tools are delivered to the current chat. Speech is sent as a voice note. Inbound audio and audio in fetched unread messages are transcribed and the transcript is stored with the user message. `voice.reply_mode` defaults to `voice_only`. Live voice stays chained until `[voice] live = true`. Then a Discord or WebRTC call uses the last saved credential’s live engine, then fallback. Grok-live uses the xAI realtime websocket. GPT-Live uses WebRTC SDP with the ChatGPT sign-in, an OpenAI key, or Nous credits. The call answers on the line and hands tool work to Hermes.

## Request

Every Anya model request has three parts: system prompt, tools, and messages. Working memory stays out of the system prompt. Tools sit behind the system prompt.

Messages are conversation text in this order: earlier messages, working memory, notes, the current user message, later tool calls and results, then an unread-remain notice when leftover unread exists. Working memory, notes, and the unread notice are messages. They are rebuilt on every provider call and are not stored as old user turns.

The Anya plugin injects working memory and notes with Hermes `llm_request` middleware. It asks Station for the latest working-memory text on each call. Working memory is present even when empty, and it carries the memory instructions. Notes are the standing chat rules, once per request, including the rule that each round reports leftover unread. If unread remain, the plugin appends the leftover-unread notice after the rest of the messages.

The current user message keeps the facts of that turn: current-chat ids, fetched messages, and per-message ids. Hermes first-contact and TUI notes are turned off for Anya sessions and dropped from the messages sent to the model.

## LLM history

`[history] enabled = true` appends every Hermes model request and its response to `{storage_dir}/anya/llm_history.jsonl`. A turn that calls tools writes one line per model call. The input is the system prompt, tools, and messages, including working memory and notes. The output is the assistant content, tool calls, reasoning, finish reason, and any other fields the model returned. A failed call stores the error instead of an output. `fetch_n` is separate: it is how many unread messages a turn fetches.

## Memory

SQLite is the source of truth. Tantivy indexes LLM-tokenizer tokens. Working memory, except `category=developer`, is injected as its own message after earlier messages.

`unit_size=2048`, `max_working_units=16`, search limit 30. Paths: `{storage_dir}/anya/memory.db` and `tantivy_db/`.

## Layout

```text
src/station/prototypes/anya/
  prototype.py    Hermes core, Eva turn, memory startup
  tools.py        memory and chat tool handlers, localhost tool server
  memory.py       working and long-term memory API
  store.py        sqlite + tantivy
  plugin_files/   tool schemas that run inside the Hermes process
  prop.py         Prop HTTP client, autostart, and clipped tool results
```

## Prop

Anya is a general-purpose agent. When a task places a payload on channels and measures the result, it uses Prop. `[prop]` in `config/prototypes/anya/config.toml` names the URL, the Prop tree, and whether Station starts `python -m sim.serve`. If Prop is down, `prop_status` says so and the other Anya tools still run. A Prop tool result is clipped to one turn.
