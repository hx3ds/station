# Simplify Station

Do not remove a kind, a command, or a platform. Each binary stays. The repeated Python around it goes.

## Stuck

`Prototype` is nine mixins. Lia inherits voice and WebRTC it never calls. The features are real. They are on the wrong class.

Grok, OpenCode, and Pi each reimplement the same lifecycle Hermes already has: overlay, `/model`, `/effort`, start, kill, one worker. What is actually different:

- Grok: CLI, model buttons, logout.
- OpenCode: HTTP server client, local-LLM config file.
- Pi: CLI, provider-to-key map.

Eva copies Hermes again in `hermes_supervisor.py` (~950 lines) instead of calling the Hermes gateway.

## Do this

1. One gateway supervisor. A kind supplies a launch spec: command, settings object, process client, which key field to write. Grok buttons, OpenCode's client, and Pi's key map stay as the spec. Delete the copied start/stop/overlay code, not the kind.
2. Eva calls that supervisor. Delete the second Hermes implementation. Eva's own turn stays.
3. Voice, WebRTC, Discord voice, and echo move off the base class onto the kinds that use them. Lia stops inheriting them. Nothing is deleted.
4. Effort ladders and key field names are data on the spec. Do not add another settings object or command handler per kind.

Leave the conductor and the database alone.
