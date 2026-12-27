"""What can go wrong for a reason that the user can act on."""


class StopError(Exception):
    """The run cannot go on, with the reason for the user."""


class UsageError(StopError):
    """The command was given in a way that cannot work."""


class LimitError(Exception):
    """A query took longer than it may."""
