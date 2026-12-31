import hmac

from aiohttp import web

from station import logger
from station.errors import ExternalError
from station.prototypes.boundary import ext_dict, ext_list, ext_str


def station_send_url(app):
    config = app["config"]
    host = (config.host or "").strip()
    if host in {"", "0.0.0.0", "::"}:
        host = "127.0.0.1"
    return "http://%s:%s/send_message" % (host, config.port)


def register_send_route(app):
    app.router.add_post("/send_message", handle_send_message)


async def handle_send_message(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    try:
        body = ext_dict("send_message", body)
        model_id = ext_str("model_id", body.get("model_id")).strip()
        acct_id = ext_str("acct_id", body.get("acct_id"))
        chat_id = ext_str("chat_id", body.get("chat_id"))
        user_id = ext_str("user_id", body.get("user_id"))
        text = ext_str("text", body.get("text"))
        files = body.get("files")
        if files is None:
            files = []
        files = ext_list("files", files)
    except ExternalError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    instance = request.app["instances"].get(model_id) if model_id else None
    expected = getattr(instance, "_send_token", "") if instance is not None else ""
    got = (request.headers.get("X-Station-Send-Token") or "").strip()
    if not expected or not got or not hmac.compare_digest(got, expected):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    send = getattr(instance, "send_chat_message", None)
    if not callable(send):
        return web.json_response({"ok": False, "error": "send_message is not available"}, status=404)
    try:
        result = await send(
            acct_id=acct_id,
            chat_id=chat_id,
            user_id=user_id,
            text=text,
            files=files,
        )
    except Exception as exc:
        logger.exception("send_message failed model_id=%s", model_id)
        return web.json_response({"ok": False, "error": str(exc)}, status=500)
    return web.json_response(result)
