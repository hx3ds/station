from station.errors import ExternalError
from station.prototypes.copyfmt import copy_span, copy_value


def effort_status_text(current, options):
    shown = copy_value(current)
    if options:
        listed = ", ".join(copy_span(option) for option in options)
        usage = "Usage: %s" % " or ".join(copy_span("/effort %s" % option) for option in options)
    else:
        listed = "(none for this model)"
        usage = "This model has no thinking effort options."
    return "Thinking effort: %s\nOptions: %s\n%s" % (shown, listed, usage)


def effort_saved_text(level):
    return "Thinking effort set to %s." % copy_value(level)


def effort_usage(options):
    if options:
        return "Usage: %s" % " or ".join(copy_span("/effort %s" % option) for option in options)
    return "This model has no thinking effort options."


def match_effort(level, options):
    for option in options:
        if option.lower() == level:
            return option
    return ""


class PrototypeEffort:
    def _effort_supported(self):
        return True

    def _effort_overlay_path(self):
        return "model.reasoning_effort"

    def _effort_current(self):
        return self._build_settings().reasoning_effort or ""

    def _effort_default_label(self):
        return "(provider default)"

    async def _effort_options(self):
        levels = getattr(type(self), "effort_levels", None)
        if levels:
            return levels
        raise NotImplementedError

    async def _effort_status(self, *, chat_id, acct_id):
        options = await self._effort_options()
        current = self._effort_current() or self._effort_default_label()
        return effort_status_text(current, options)

    async def _effort_apply(self, level, *, chat_id, acct_id):
        options = await self._effort_options()
        chosen = match_effort(level, options)
        if not chosen:
            raise ExternalError(effort_usage(options))
        await self._commit_overlay(self._effort_overlay_path(), chosen)
        return effort_saved_text(chosen)
