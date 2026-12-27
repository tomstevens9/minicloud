"""Services, why their tasks stopped, and what their containers have written.

Nothing here has an API for logs, so the permission for them is the one that CloudWatch Logs would
need. See "Decisions made" in SPEC.md.
"""

from starlette.responses import Response

from minicloud.console.errors import PageNotFound
from minicloud.console.pages import address, page
from minicloud.console.visit import PAGE_SIZE, Visit
from minicloud.identity import ACCOUNT
from minicloud.services import Status

_VIEW_LOGS = "logs:FilterLogEvents"
_VIEW_TASKS = "ecs:DescribeTasks"


def show_services(visit: Visit) -> Response:
    visit.require("ecs:ListServices", "*")
    after = visit.query.get("after", "")
    names = sorted(f"{service.cluster}/{service.name}" for service in visit.services.all_services())
    names = [name for name in names if name > after]
    more = len(names) > PAGE_SIZE
    names = names[:PAGE_SIZE]
    next_page = address("services", query={"after": names[-1]}) if more else None
    return page("names.html", title="Services", kind="services", names=names, next_page=next_page)


def show_service(visit: Visit) -> Response:
    cluster, _, name = visit.names[0].partition("/")
    arn = visit.services.arn("service", f"{cluster}/{name}")
    visit.require("ecs:DescribeServices", arn)
    service = visit.services.get_service(cluster, name)
    if service.status is Status.INACTIVE:
        raise PageNotFound("There is no service with that name.")
    definition = visit.services.get_definition(service.family, service.revision)
    tasks = None
    if visit.allows(_VIEW_TASKS, visit.services.arn("task", f"{cluster}/*")):
        found = visit.services.list_tasks(cluster, name)
        tasks = sorted(found, key=lambda task: task.created_at, reverse=True)
    logs = None
    group = f"arn:aws:logs:{visit.region}:{ACCOUNT}:log-group:/ecs/{service.family}"
    if visit.allows(_VIEW_LOGS, group):
        logs = {
            container: log.decode(errors="replace")
            for container, log in visit.services.logs(service).items()
        }
    return page(
        "service.html",
        service=service,
        arn=arn,
        # Never the values of variables, which may be secrets.
        containers=definition.settings.containers,
        tasks=tasks,
        tasks_action=_VIEW_TASKS,
        events=visit.services.events(service),
        logs=logs,
        logs_action=_VIEW_LOGS,
    )
