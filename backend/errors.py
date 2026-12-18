"""Errors the API and the MCP tools both understand."""


class BadRequest(Exception):
    """The caller asked for something the service will not do."""


class NotFound(Exception):
    """The data source, table, chat or answer is not in the catalog."""


class Forbidden(Exception):
    """The caller may see this, but not change it: only its owner or an admin can."""
