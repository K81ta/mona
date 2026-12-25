"""Errors raised by low-level data and parsing utilities."""


class SpecError(ValueError):
    """A declaration, lock, or selection is invalid."""


class DataError(RuntimeError):
    """An I/O or remote data operation failed."""
