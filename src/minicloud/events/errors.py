"""Reasons the events component refuses a request. The messages are meant for the client."""


class EventNotFound(Exception):
    """There is no failed event with that ID. It may have been retried or deleted already."""


class ScheduleError(Exception):
    """Base class for refusals. Anything else that is raised is a bug or a broken disk."""


class InvalidSchedule(ScheduleError):
    """A name, expression or other setting is not valid."""


class ScheduleExists(ScheduleError):
    pass


class ScheduleNotFound(ScheduleError):
    pass
