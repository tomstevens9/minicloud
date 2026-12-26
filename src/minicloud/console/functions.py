"""Functions, their logs, and the events that they failed to handle.

Nothing here has an API for logs or failed events, so the permissions for them are those that
CloudWatch Logs would need. See "Decisions made" in SPEC.md.
"""

from starlette.responses import Response

from minicloud.console.pages import address, page, redirect
from minicloud.console.visit import PAGE_SIZE, Visit
from minicloud.events import FailedEvent
from minicloud.identity import ACCOUNT

_VIEW_LOGS = "logs:FilterLogEvents"


def show_functions(visit: Visit) -> Response:
    visit.require("lambda:ListFunctions", "*")
    found = visit.functions.list_functions(after=visit.query.get("after", ""), limit=PAGE_SIZE)
    names = [function.name for function in found.entries]
    next_page = address("functions", query={"after": names[-1]}) if found.truncated else None
    return page("names.html", title="Functions", kind="functions", names=names, next_page=next_page)


def show_function(visit: Visit) -> Response:
    [name] = visit.names
    visit.require("lambda:GetFunction", visit.functions.arn(name))
    function = visit.functions.get(name)
    invocations = None
    if visit.allows(_VIEW_LOGS, _log_group(visit, name)):
        invocations = [
            (invocation, invocation.log.decode(errors="replace"))
            for invocation in visit.functions.recent_invocations(name)
        ]
    return page(
        "function.html",
        function=function,
        arn=visit.functions.arn(name),
        # Never the values, which may be secrets.
        variables=sorted(function.settings.environment),
        invocations=invocations,
        logs_action=_VIEW_LOGS,
    )


def show_failed_events(visit: Visit) -> Response:
    """Those of functions whose logs the person may view."""
    after = visit.query.get("after", "0")
    position = int(after) if after.isdecimal() and len(after) < 19 else 0
    viewable: dict[str, bool] = {}
    # One more than fits, to see whether there is another page.
    events: list[FailedEvent] = []
    while len(events) <= PAGE_SIZE:
        found = visit.events.failed(after=position, limit=PAGE_SIZE)
        if not found:
            break
        position = found[-1].position
        for event in found:
            if event.function not in viewable:
                group = _log_group(visit, event.function)
                viewable[event.function] = visit.allows(_VIEW_LOGS, group)
            if viewable[event.function]:
                events.append(event)
    next_page = None
    if len(events) > PAGE_SIZE:
        events = events[:PAGE_SIZE]
        next_page = address("failed-events", query={"after": str(events[-1].position)})
    return page("failed_events.html", events=events, next_page=next_page)


def retry(visit: Visit) -> Response:
    event = visit.events.get_failed(visit.names[0])
    visit.require("lambda:InvokeFunction", visit.functions.arn(event.function))
    visit.events.retry(event.id)
    return redirect(address("failed-events"))


def ask_to_delete(visit: Visit) -> Response:
    event = _event_to_delete(visit)
    return page(
        "delete.html",
        title="Delete failed event",
        what=event.id,
        where=event.function,
        action=address("failed-events", event.id, "delete"),
        cancel=address("failed-events"),
    )


def delete(visit: Visit) -> Response:
    visit.events.delete_failed(_event_to_delete(visit).id)
    return redirect(address("failed-events"))


def _event_to_delete(visit: Visit) -> FailedEvent:
    """The event, if the person may delete it."""
    event = visit.events.get_failed(visit.names[0])
    visit.require(
        "logs:DeleteLogStream", f"{_log_group(visit, event.function)}:log-stream:{event.id}"
    )
    return event


def _log_group(visit: Visit, function: str) -> str:
    return f"arn:aws:logs:{visit.region}:{ACCOUNT}:log-group:/aws/lambda/{function}"
