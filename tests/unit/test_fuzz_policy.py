"""Properties of policies. A simple model says what each pattern matches."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest
from fuzzing import given, json_values, matches, usually
from hypothesis import example
from hypothesis import strategies as st

from minicloud.identity import MalformedPolicy
from minicloud.identity.policy import is_allowed, parse_policy, parse_trust_policy

# Few characters, so that patterns often match.
patterns = st.text("ab*?:/", max_size=10)
plain = st.text("ab*?:/.", max_size=12)
actions = st.sampled_from(["s3:GetObject", "s3:PutObject", "S3:getobject", "iam:GetUser"])
action_patterns = st.sampled_from(
    ["*", "s3:*", "S3:GET*", "s3:?etObject", "s3:GetObject", "s3:Get", "iam:*", "s3:*Object*"]
)


@dataclass(frozen=True)
class Rule:
    allow: bool
    actions: Sequence[str]
    resources: Sequence[str]
    """Patterns for the part of an ARN after arn:aws:s3:::, or * for everything."""

    def covers(self, action: str, name: str) -> bool:
        return any(matches(each.lower(), action.lower()) for each in self.actions) and any(
            each == "*" or matches(each.removeprefix("arn:aws:s3:::"), name)
            for each in self.resources
        )


rules = st.lists(
    st.builds(
        Rule,
        st.booleans(),
        st.lists(action_patterns, min_size=1, max_size=3),
        st.lists(st.just("*") | patterns.map("arn:aws:s3:::{}".format), min_size=1, max_size=3),
    ),
    min_size=1,
    max_size=4,
)


def document(rules: Sequence[Rule]) -> str:
    def one_or_more(values: Sequence[str]) -> object:
        return values[0] if len(values) == 1 else values

    statements = [
        {
            "Effect": "Allow" if rule.allow else "Deny",
            "Action": one_or_more(rule.actions),
            "Resource": one_or_more(rule.resources),
        }
        for rule in rules
    ]
    return json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": statements[0] if len(statements) == 1 else statements,
        }
    )


@given(rules, actions, plain)
def test_deny_wins_and_nothing_is_allowed_by_default(
    rules: Sequence[Rule], action: str, name: str
) -> None:
    resource = f"arn:aws:s3:::{name}"
    covering = [rule.allow for rule in rules if rule.covers(action, name)]
    expected = bool(covering) and all(covering)

    statements = parse_policy(document(rules))
    assert is_allowed(statements, action, resource) == expected
    assert is_allowed(statements[::-1], action, resource) == expected
    assert not is_allowed([], action, resource)
    everything = [parse_policy(document([Rule(allow, ["*"], ["*"])])) for allow in (False, True)]
    assert not is_allowed(statements + everything[0], action, resource)
    assert is_allowed(statements + everything[1], action, resource) == all(covering)


@given(patterns, plain)
@example("*a*a*a*a*b", "a" * 12)
@example("", "")
@example("**", "")
def test_wildcards_match_like_the_model(pattern: str, name: str) -> None:
    [statement] = parse_policy(document([Rule(True, ["*"], [f"arn:aws:s3:::{pattern}"])]))
    allowed = is_allowed([statement], "s3:GetObject", f"arn:aws:s3:::{name}")
    assert allowed == matches(pattern, name)


@given(st.integers(3, 5), st.sampled_from(["s3", "iam"]), plain)
def test_missing_fields_of_an_arn_match_anything(count: int, service: str, name: str) -> None:
    fields = ["arn", "aws", "s3", "home-1", "000000000000", name]
    statements = parse_policy(document([Rule(True, ["*"], [":".join(fields[:count])])]))
    fields[2] = service
    assert is_allowed(statements, "s3:GetObject", ":".join(fields)) == (service == "s3")


def test_many_wildcards_do_not_take_for_ever() -> None:
    """With a regular expression, this would not finish."""
    pattern = "arn:aws:s3:::" + "*a" * 500 + "b"
    statements = parse_policy(document([Rule(True, ["*"], [pattern])]))
    assert not is_allowed(statements, "s3:GetObject", "arn:aws:s3:::" + "a" * 1024)


# Documents that are nearly policies

values = st.one_of(
    json_values,
    st.sampled_from(
        [
            "2012-10-17",
            "Allow",
            "Deny",
            "*",
            "s3:*",
            "s3:a b",
            "arn:aws:s3:::a",
            "arn:aws",
            "arn:",
            "arn:aws:s3:::${aws:username}",
            "sts:AssumeRole",
            "lambda.amazonaws.com",
            "id",
        ]
    ),
)
names = ["Version", "Statement", "Sid", "Effect", "Action", "Resource", "Principal", "NotAction"]
elements = st.dictionaries(
    st.sampled_from([*names, "Condition", "Service"]),
    values | st.lists(values, max_size=3) | st.fixed_dictionaries({"Service": values}),
)


def changed(document: st.SearchStrategy[dict[str, Any]]) -> st.SearchStrategy[dict[str, Any]]:
    """Half of them have one element that is new, or has another value."""
    name = st.sampled_from([*names, "Condition", "Id", "NotResource", "effect"])
    change = st.dictionaries(name, values | elements, min_size=1, max_size=1)
    return document | st.builds(lambda right, wrong: right | wrong, document, change)


permission = st.fixed_dictionaries(
    {
        "Effect": st.sampled_from(["Allow", "Deny"]),
        "Action": st.sampled_from(["*", "s3:*", ["s3:Get*", "iam:*"]]),
        "Resource": st.sampled_from(["*", "arn:aws:s3:::a", ["arn:aws:s3"]]),
    },
    optional={"Sid": st.sampled_from(["", "a", "b"])},
)
trust = st.just(
    {
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Principal": {"Service": "lambda.amazonaws.com"},
    }
)


def nearly(statement: st.SearchStrategy[dict[str, Any]]) -> st.SearchStrategy[dict[str, Any]]:
    """Policies that are right but for a few elements. Random ones would never be accepted."""
    one = changed(statement)
    return changed(
        st.fixed_dictionaries(
            {"Statement": one | st.lists(one, min_size=1, max_size=2)},
            optional={"Version": st.just("2012-10-17")},
        )
    )


KNOWN = {"Version", "Statement", "Sid", "Effect", "Action", "Resource", "Principal"}


def used_names(document: Any) -> set[str]:
    statements = document["Statement"]
    entries = statements if isinstance(statements, list) else [statements]
    return set(document) | {name for entry in entries for name in entry}


@given(
    usually(
        (nearly(permission) | nearly(trust)).map(json.dumps),
        st.text() | (json_values | elements).map(json.dumps),
    )
)
@example("[" * 100_000)
@example('{"Statement":' * 100_000)
def test_any_document_is_followed_exactly_or_refused(document: str) -> None:
    for parse in (parse_policy, parse_trust_policy):
        try:
            parse(document)
        except MalformedPolicy:
            continue
        # Ignoring anything could allow what its author meant to prevent.
        assert used_names(json.loads(document)) <= KNOWN


@given(rules, st.sampled_from(["Version", "Statement"]), st.booleans())
def test_repeated_elements_are_refused(rules: Sequence[Rule], name: str, first: bool) -> None:
    original = json.loads(document(rules))
    extra = f'"{name}": {json.dumps(original[name])}'
    body = document(rules)[1:-1]
    repeated = f"{{{extra}, {body}}}" if first else f"{{{body}, {extra}}}"
    with pytest.raises(MalformedPolicy):
        parse_policy(repeated)
