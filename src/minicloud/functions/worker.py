"""Runs a function's handler, in the container. See supervisor.py, which starts it.

https://docs.aws.amazon.com/lambda/latest/dg/python-handler.html
https://docs.aws.amazon.com/lambda/latest/dg/python-context.html
"""

import importlib
import json
import logging
import math
import os
import re
import sys
import time
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from io import TextIOWrapper
from types import SimpleNamespace
from typing import Any

# The supervisor opens these.
_TASK, _OUTPUT = 3, 4


class _Failure(Exception):
    """The function can't be used. AWS gives each reason a type of its own."""

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type


def main() -> None:
    # Programs that the function starts have no business with these.
    os.set_inheritable(_TASK, False)
    os.set_inheritable(_OUTPUT, False)
    with open(_TASK, "rb") as file:
        settings = json.loads(file.readline())
        event = file.read()
    for stream in (sys.stdout, sys.stderr):
        # Otherwise, text that was printed just before a crash would be lost.
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(line_buffering=True)
    _set_up_logging(settings["context"]["aws_request_id"])
    # Like AWS, look for modules in the function's code first. Not before the imports above.
    sys.path.insert(0, os.getcwd())

    try:
        try:
            handler = _find_handler(settings["handler"])
        finally:
            # From here on, the function's own timeout applies.
            _write(b"R")
            deadline = time.monotonic() + settings["timeout"]
        context = SimpleNamespace(
            **settings["context"],
            get_remaining_time_in_millis=lambda: max(0, int((deadline - time.monotonic()) * 1000)),
        )
        payload = _to_json(handler(json.loads(event), context))
    except Exception as error:  # noqa: BLE001
        # The handler is someone else's code, which can raise anything.
        _finish(b"E", _describe(error))
    else:
        _finish(b"S", payload)


class _Formatter(logging.Formatter):
    """Writes lines like those of AWS's runtime."""

    def __init__(self, request_id: str) -> None:
        super().__init__()
        self._request_id = request_id

    def format(self, record: logging.LogRecord) -> str:
        time = datetime.fromtimestamp(record.created, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        message = super().format(record)
        return f"[{record.levelname}]\t{time}Z\t{self._request_id}\t{message}"


def _set_up_logging(request_id: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_Formatter(request_id))
    logging.getLogger().addHandler(handler)


def _find_handler(name: str) -> Callable[[Any, Any], Any]:
    module_name, dot, function_name = name.replace("/", ".").rpartition(".")
    if not dot:
        raise _Failure("Runtime.MalformedHandlerName", f"Bad handler '{name}': it has no dot")
    try:
        module = importlib.import_module(module_name)
    except ImportError as error:
        raise _Failure(
            "Runtime.ImportModuleError", f"Unable to import module '{module_name}': {error}"
        ) from error
    except SyntaxError as error:
        raise _Failure(
            "Runtime.UserCodeSyntaxError", f"Syntax error in module '{module_name}': {error}"
        ) from error
    handler: Callable[[Any, Any], Any] | None = getattr(module, function_name, None)
    if not callable(handler):
        raise _Failure(
            "Runtime.HandlerNotFound",
            f"Handler '{function_name}' missing on module '{module_name}'",
        )
    return handler


def _to_json(result: object) -> bytes:
    """Like AWS's runtime, accept decimals, and don't escape characters that aren't ASCII."""
    # Python can't write a decimal without losing digits, so these take their place at first. Nobody
    # can guess the mark, so no other text is changed.
    mark = uuid.uuid4().hex

    def convert(value: object) -> object:
        if not isinstance(value, Decimal):
            raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")
        return math.nan if value.is_nan() else f"{mark}{value}"

    try:
        text = json.dumps(result, ensure_ascii=False, default=convert)
        return re.sub(f'"{mark}([^"]*)"', r"\1", text).encode()
    except (TypeError, ValueError, RecursionError) as error:
        raise _Failure("Runtime.MarshalError", f"Unable to marshal response: {error}") from error


def _describe(error: Exception) -> bytes:
    """Log an error, and return it as JSON."""
    frames = traceback.extract_tb(error.__traceback__)
    # Only the function's own code. This program was not read from a file.
    stack = traceback.format_list([frame for frame in frames if frame.filename != "<string>"])
    if isinstance(error, _Failure):
        error_type, stack = error.error_type, []
    else:
        error_type = type(error).__name__
    print(f"[ERROR] {error_type}: {error}")
    if stack:
        print("Traceback (most recent call last):\n" + "".join(stack), end="")
    return json.dumps(
        {"errorMessage": str(error), "errorType": error_type, "stackTrace": stack}
    ).encode()


def _finish(kind: bytes, payload: bytes) -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    # The container is stopped when the last byte arrives.
    _write(kind + len(payload).to_bytes(8, "big") + payload)


def _write(data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(_OUTPUT, view) :]


if __name__ == "__main__":
    main()
