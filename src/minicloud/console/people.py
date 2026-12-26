"""Users and roles. The console only shows them."""

from starlette.responses import Response

from minicloud.console.pages import address, page
from minicloud.console.visit import PAGE_SIZE, Visit
from minicloud.identity import Kind, entity_arn

_TITLES = {Kind.USER: "User", Kind.ROLE: "Role"}
# More than anyone can have, because the size of all of them together is limited.
_ALL = 10_000


def show_users(visit: Visit) -> Response:
    return _show_all(visit, Kind.USER)


def show_roles(visit: Visit) -> Response:
    return _show_all(visit, Kind.ROLE)


def show_user(visit: Visit) -> Response:
    return _show(visit, Kind.USER)


def show_role(visit: Visit) -> Response:
    return _show(visit, Kind.ROLE)


def _show_all(visit: Visit, kind: Kind) -> Response:
    title = f"{_TITLES[kind]}s"
    visit.require(f"iam:List{title}", entity_arn(kind, ""))
    found = visit.identity.list_entities(kind, after=visit.query.get("after", ""), limit=PAGE_SIZE)
    names = [entity.name for entity in found.entries]
    path = title.lower()
    next_page = address(path, query={"after": names[-1]}) if found.truncated else None
    return page("names.html", title=title, kind=path, names=names, next_page=next_page)


def _show(visit: Visit, kind: Kind) -> Response:
    [name] = visit.names
    title = _TITLES[kind]
    arn = entity_arn(kind, name)
    visit.require(f"iam:Get{title}", arn)
    entity = visit.identity.get_entity(kind, name)

    keys_action = "iam:ListAccessKeys" if kind is Kind.USER else None
    keys = None
    if keys_action and visit.allows(keys_action, arn):
        keys = visit.identity.list_access_keys(name, limit=_ALL).entries

    policy_actions = [f"iam:List{title}Policies", f"iam:Get{title}Policy"]
    missing = [action for action in policy_actions if not visit.allows(action, arn)]
    policies = []
    if not missing:
        listed = visit.identity.list_policies(kind, name, limit=_ALL).entries
        policies = [(policy, visit.identity.get_policy(kind, name, policy)) for policy in listed]
    return page(
        "entity.html",
        title=title,
        entity=entity,
        arn=arn,
        keys_action=keys_action,
        keys=keys,
        missing=missing,
        policies=policies,
    )
