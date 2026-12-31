import json
from datetime import datetime

XAI_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
XAI_SETTINGS_URL = "https://cli-chat-proxy.grok.com/v1/settings"

def _ext_dict(name, value):
    if type(value) is not dict:
        raise ValueError("%s must be object" % name)
    return value

def _ext_str(name, value, default=""):
    if value is None:
        return default
    if type(value) is not str:
        raise ValueError("%s must be string" % name)
    return value.strip()

def _ext_list(name, value):
    if type(value) is not list:
        raise ValueError("%s must be list" % name)
    return value

def _ext_number(name, value):
    if type(value) is bool or type(value) not in (int, float):
        raise ValueError("%s must be number" % name)
    return float(value)

def xai_billing_headers(access_token, *, user_id=""):
    token = _ext_str("access_token", access_token)
    if not token:
        raise ValueError("access_token is required")
    headers = {
        "Authorization": "Bearer %s" % token,
        "Accept": "application/json",
        "X-XAI-Token-Auth": "xai-grok-cli",
        "x-authenticateresponse": "authenticate-response",
        "x-grok-client-mode": "headless",
        "x-grok-client-version": "2.0.25",
        "x-grok-client-identifier": "grok-shell",
    }
    user_id = _ext_str("user_id", user_id)
    if user_id:
        headers["x-userid"] = user_id
    return headers

def _money_cents(name, value):
    if value is None:
        return None
    value = _ext_dict(name, value)
    amount = value.get("val")
    if amount is None:
        return 0
    return int(_ext_number("%s.val" % name, amount))

def _percent(name, value):
    if value is None:
        return None
    if type(value) is str:
        text = _ext_str(name, value).rstrip("%")
        if not text:
            return None
        return float(text)
    return _ext_number(name, value)

def _reset_label(iso_text):
    text = _ext_str("period end", iso_text)
    if not text:
        return ""
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    stamp = datetime.fromisoformat(text)
    return stamp.strftime("%b %d, %H:%M")

def parse_xai_billing(data):
    data = _ext_dict("billing response", data)
    config = _ext_dict("billing config", data.get("config"))
    period = config.get("currentPeriod")
    if period is None:
        period = config.get("current_period")
    period_type = ""
    period_end = ""
    if period is not None:
        period = _ext_dict("billing currentPeriod", period)
        raw_type = period.get("type")
        if raw_type is not None:
            period_type = _ext_str("billing currentPeriod.type", raw_type)
        raw_end = period.get("end")
        if raw_end is not None:
            period_end = _ext_str("billing currentPeriod.end", raw_end)
    if not period_end:
        raw_end = config.get("billingPeriodEnd")
        if raw_end is None:
            raw_end = config.get("billing_period_end")
        if raw_end is not None:
            period_end = _ext_str("billing billingPeriodEnd", raw_end)
    used = _percent("creditUsagePercent", config.get("creditUsagePercent"))
    if used is None:
        used = _percent("credit_usage_percent", config.get("credit_usage_percent"))
    if used is None:
        limit = _money_cents("monthlyLimit", config.get("monthlyLimit") if config.get("monthlyLimit") is not None else config.get("monthly_limit"))
        spent = _money_cents("used", config.get("used"))
        if limit and spent is not None and limit > 0:
            used = spent / limit * 100.0
            if not period_type:
                period_type = "MONTH"
    products = []
    raw_products = config.get("productUsage")
    if raw_products is None:
        raw_products = config.get("product_usage")
    if raw_products is not None:
        for item in _ext_list("billing productUsage", raw_products):
            item = _ext_dict("billing productUsage item", item)
            name = _ext_str("billing productUsage product", item.get("product"))
            if not name:
                continue
            products.append({
                "product": name,
                "usage_percent": _percent("billing usagePercent", item.get("usagePercent") if item.get("usagePercent") is not None else item.get("usage_percent")),
            })
    extra = config.get("additionalUsageLimit")
    if extra is None:
        extra = config.get("additional_usage_limit")
    extra_state = ""
    if extra is not None:
        extra = _ext_dict("billing additionalUsageLimit", extra)
        extra_state = _ext_str("billing additionalUsageLimit.state", extra.get("state"))
    tier = data.get("subscriptionTier")
    if tier is None:
        tier = data.get("subscription_tier")
    return {
        "plan": _ext_str("subscriptionTier", tier),
        "period_type": period_type,
        "period_end": period_end,
        "used_percent": used,
        "products": products,
        "prepaid_cents": _money_cents("prepaidBalance", config.get("prepaidBalance") if config.get("prepaidBalance") is not None else config.get("prepaid_balance")),
        "on_demand_used_cents": _money_cents("onDemandUsed", config.get("onDemandUsed") if config.get("onDemandUsed") is not None else config.get("on_demand_used")),
        "on_demand_cap_cents": _money_cents("onDemandCap", config.get("onDemandCap") if config.get("onDemandCap") is not None else config.get("on_demand_cap")),
        "additional_usage_state": extra_state,
    }

def xai_billing_exhausted(data):
    snap = parse_xai_billing(data)
    used = snap["used_percent"]
    if used is None:
        raise ValueError("billing usage missing")
    prepaid = snap["prepaid_cents"] or 0
    if prepaid > 0:
        return False
    cap = snap["on_demand_cap_cents"]
    spent = snap["on_demand_used_cents"] or 0
    if cap is not None and cap > 0 and spent < cap:
        return False
    state = snap["additional_usage_state"]
    if state and state != "STATE_NONE":
        return False
    return used >= 100.0

def format_xai_usage_lines(data, *, plan_name=""):
    snap = parse_xai_billing(data)
    lines = []
    plan = _ext_str("plan_name", plan_name) or snap["plan"]
    if plan:
        lines.append("Plan: %s" % plan)
    period_type = snap["period_type"].upper()
    label = "Included usage"
    if "WEEK" in period_type:
        label = "Weekly pool"
    elif "MONTH" in period_type:
        label = "Monthly pool"
    used = snap["used_percent"]
    if used is None:
        lines.append("%s: unavailable" % label)
    else:
        left = max(0.0, 100.0 - used)
        line = "%s: %.0f%% used (%.0f%% left)" % (label, used, left)
        reset = _reset_label(snap["period_end"]) if snap["period_end"] else ""
        if reset:
            line += " • resets %s" % reset
        lines.append(line)
    products = []
    for item in snap["products"]:
        pct = item["usage_percent"]
        if pct is None:
            products.append(item["product"])
        else:
            products.append("%s %.0f%%" % (item["product"], pct))
    if products:
        lines.append("By product: %s" % ", ".join(products))
    prepaid = snap["prepaid_cents"]
    if prepaid is None:
        prepaid = 0
    lines.append("Extra credits: $%.2f" % (prepaid / 100.0))
    on_used = snap["on_demand_used_cents"]
    on_cap = snap["on_demand_cap_cents"]
    if on_used is not None and on_cap is not None:
        lines.append("On-demand: $%.2f of $%.2f" % (on_used / 100.0, on_cap / 100.0))
    return lines

def format_xai_usage_text(data, *, plan_name=""):
    return "\n".join(format_xai_usage_lines(data, plan_name=plan_name))

async def _read_json(resp):
    raw = await resp.text()
    if not raw:
        return None, raw
    content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if "json" not in content_type and raw.lstrip()[:1] not in {"{", "["}:
        return None, raw
    return json.loads(raw), raw

async def fetch_xai_billing(*, access_token, user_id="", session=None):
    import aiohttp
    from station.client.retry import client_connector, client_session
    from station.errors import ExternalError

    headers = xai_billing_headers(access_token, user_id=user_id)
    timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_connect=10, sock_read=20)
    owns = False
    active = session
    if active is None or active.closed:
        active = client_session(
            timeout=timeout,
            trust_env=True,
            request_retry=False,
            connector=client_connector(ssl=True, force_close=True, limit=8),
        )
        owns = True
    try:
        plan_name = ""
        async with active.get(XAI_SETTINGS_URL, headers=headers, timeout=timeout) as settings_resp:
            settings_data, _ = await _read_json(settings_resp)
            if settings_resp.status < 400 and settings_data is not None:
                settings_data = _ext_dict("settings response", settings_data)
                tier = settings_data.get("subscription_tier_display")
                if tier is not None:
                    plan_name = _ext_str("subscription_tier_display", tier)
        async with active.get(XAI_BILLING_URL, headers=headers, timeout=timeout) as resp:
            data, raw = await _read_json(resp)
            if resp.status >= 400:
                raise ExternalError("xAI billing HTTP %s" % resp.status)
            data = _ext_dict("billing response", data)
            return data, plan_name
    finally:
        if owns:
            await active.close()

async def fetch_xai_usage_text(*, access_token, user_id="", session=None):
    data, plan_name = await fetch_xai_billing(access_token=access_token, user_id=user_id, session=session)
    return format_xai_usage_text(data, plan_name=plan_name)
