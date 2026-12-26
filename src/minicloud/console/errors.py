"""Reasons the console refuses a request. The messages are shown to the person."""


class ConsoleError(Exception):
    status = 400


class BadRequest(ConsoleError):
    pass


class PageNotFound(ConsoleError):
    status = 404


class MethodNotAllowed(ConsoleError):
    status = 405


class FromAnotherSite(ConsoleError):
    """Another site made the person's browser send this."""

    status = 403

    def __init__(self) -> None:
        super().__init__("This request came from another site, so nothing was done.")


class TooLarge(ConsoleError):
    status = 413


class NotAllowed(ConsoleError):
    """The person's policies don't allow this."""

    status = 403

    def __init__(self, action: str) -> None:
        super().__init__(f"You need permission for {action} to do this.")
        self.action = action
