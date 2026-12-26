"""Reading policies, and deciding what they allow.

https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_grammar.html

Anything that can't be followed exactly is refused when the policy is stored. Ignoring part of a
policy could allow something that its author meant to prevent.
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from minicloud.identity.errors import MalformedPolicy
from minicloud.identity.models import Service

# Policy variables, such as ${aws:username}, exist only in the current version. In the older one,
# which is also the default, they are ordinary text.
_CURRENT_VERSION = "2012-10-17"
_VERSIONS = ("2008-10-17", _CURRENT_VERSION)

_ACTION = re.compile(r"[A-Za-z0-9-]+:[^\s:]+")
_ARN_FIELDS = 6


@dataclass(frozen=True)
class Statement:
    allow: bool
    actions: tuple[str, ...]
    """Patterns in lower case, because the case of an action doesn't matter."""
    resources: tuple[tuple[str, ...], ...]
    """Patterns for each field of an ARN."""

    def covers(self, action: str, resource: tuple[str, ...]) -> bool:
        return any(_matches(pattern, action) for pattern in self.actions) and any(
            all(map(_matches, patterns, resource)) for patterns in self.resources
        )


def is_allowed(statements: Iterable[Statement], action: str, resource: str) -> bool:
    """Whether some statement allows the action on an ARN, and none denies it."""
    action = action.lower()
    fields = _split_arn(resource)
    allowed = False
    for statement in statements:
        if statement.covers(action, fields):
            if not statement.allow:
                return False
            allowed = True
    return allowed


def parse_policy(document: str) -> tuple[Statement, ...]:
    """Read a policy that says what a user or role may do."""
    version, statements = _parse_document(document)
    return tuple(
        _parse_statement(statement, variables=version == _CURRENT_VERSION)
        for statement in statements
    )


def parse_trust_policy(document: str) -> frozenset[Service]:
    """Read a policy that says what may use a role."""
    _, statements = _parse_document(document)
    trusted: set[Service] = set()
    for statement in statements:
        _check_elements(statement, {"Effect", "Principal", "Action"})
        if statement["Effect"] != "Allow":
            raise MalformedPolicy("The Effect of a trust policy must be Allow.")
        principal = statement["Principal"]
        if not isinstance(principal, dict) or principal.keys() != {"Service"}:
            raise MalformedPolicy("The only Principal supported is a Service.")
        try:
            trusted.update(Service(name) for name in _strings(principal, "Service"))
        except ValueError:
            raise MalformedPolicy(
                f"The only Services supported are {' and '.join(Service)}."
            ) from None
        if {action.lower() for action in _strings(statement, "Action")} != {"sts:assumerole"}:
            raise MalformedPolicy("The Action of a trust policy must be sts:AssumeRole.")
    return frozenset(trusted)


def _parse_document(document: str) -> tuple[str, list[dict[str, Any]]]:
    """Return a policy's version and statements, checking what all kinds of policy share."""
    try:
        policy = json.loads(document, object_pairs_hook=_refuse_repeated_names)
    # The last is for deeply nested documents.
    except (ValueError, RecursionError):
        raise MalformedPolicy("The policy is not valid JSON.") from None
    if not isinstance(policy, dict):
        raise MalformedPolicy("The policy must be a JSON object.")
    _refuse_unknown(policy, {"Version", "Statement"})
    version = policy.get("Version", _VERSIONS[0])
    if version not in _VERSIONS:
        raise MalformedPolicy(f"The policy's Version must be {_CURRENT_VERSION}.")

    statements = policy.get("Statement")
    if isinstance(statements, dict):
        statements = [statements]
    if (
        not isinstance(statements, list)
        or not statements
        or not all(isinstance(statement, dict) for statement in statements)
    ):
        raise MalformedPolicy("The policy must have at least one Statement.")
    _check_statement_ids(statements)
    return version, statements


def _refuse_repeated_names(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Python would keep only the last value, and so might ignore a Deny."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise MalformedPolicy("The policy has the same element twice in one place.")
    return result


def _check_statement_ids(statements: list[dict[str, Any]]) -> None:
    seen = set()
    for statement in statements:
        sid = statement.get("Sid", "")
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9]*", sid):
            raise MalformedPolicy("A Sid may contain only letters and digits.")
        if sid and sid in seen:
            raise MalformedPolicy("Each Sid in a policy must be different.")
        seen.add(sid)


def _parse_statement(statement: dict[str, Any], *, variables: bool) -> Statement:
    _check_elements(statement, {"Effect", "Action", "Resource"})
    if statement["Effect"] not in ("Allow", "Deny"):
        raise MalformedPolicy("Effect must be Allow or Deny.")
    actions = _strings(statement, "Action")
    for action in actions:
        if action != "*" and not _ACTION.fullmatch(action):
            raise MalformedPolicy("Each Action must be * or a service and a name, as in s3:Get*.")
    resources = _strings(statement, "Resource")
    if variables and any("${" in resource for resource in resources):
        raise MalformedPolicy("Policy variables are not supported.")
    return Statement(
        statement["Effect"] == "Allow",
        tuple(action.lower() for action in actions),
        tuple(_parse_resource(resource) for resource in resources),
    )


def _parse_resource(resource: str) -> tuple[str, ...]:
    if resource == "*":
        return ("*",) * _ARN_FIELDS
    fields = _split_arn(resource)
    if (
        len(fields) < 3
        or fields[0] != "arn"
        or fields[1] not in ("aws", "*")
        or not re.fullmatch(r"[a-z0-9-]+", fields[2])
    ):
        raise MalformedPolicy("Each Resource must be * or an ARN, as in arn:aws:s3:::bucket/*.")
    # AWS completes an ARN that has too few fields with wildcards.
    return fields + ("*",) * (_ARN_FIELDS - len(fields))


def _split_arn(arn: str) -> tuple[str, ...]:
    """The last field may contain colons of its own."""
    return tuple(arn.split(":", _ARN_FIELDS - 1))


def _check_elements(statement: dict[str, Any], required: set[str]) -> None:
    _refuse_unknown(statement, required | {"Sid"})
    missing = sorted(required - statement.keys())
    if missing:
        raise MalformedPolicy(f"A statement has no {missing[0]}.")


def _refuse_unknown(element: dict[str, Any], known: set[str]) -> None:
    unknown = sorted(element.keys() - known)
    if unknown:
        raise MalformedPolicy(f"The policy element {unknown[0]!a} is not supported here.")


def _strings(element: dict[str, Any], name: str) -> list[str]:
    """The value of an element that may be one string or a list of them."""
    value = element[name]
    values = value if isinstance(value, list) else [value]
    if not values or not all(isinstance(entry, str) for entry in values):
        raise MalformedPolicy(f"{name} must be a string or a list of strings.")
    return values


def _matches(pattern: str, text: str) -> bool:
    """Whether a pattern with * and ? matches the whole text.

    A regular expression could take practically for ever on a pattern with many wildcards. This
    only ever goes back to the latest *, so the time is limited by the product of the lengths.
    """
    position = 0
    index = 0
    star = -1
    star_position = 0
    while position < len(text):
        # Before comparing characters, because the text may contain a * too.
        if index < len(pattern) and pattern[index] == "*":
            star, star_position = index, position
            index += 1
        elif index < len(pattern) and pattern[index] in ("?", text[position]):
            index += 1
            position += 1
        elif star >= 0:
            # Let the latest * take one more character.
            star_position += 1
            index, position = star + 1, star_position
        else:
            return False
    return all(character == "*" for character in pattern[index:])
