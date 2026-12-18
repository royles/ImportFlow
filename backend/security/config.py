"""Names and rules specific to ImportFlow."""

import re

APP = "ImportFlow"
PREFIX = "IMPORTFLOW"
TOKEN_PREFIX = "if"

# Shown on the OAuth consent page, after "wants to use ... as you."
CONSENT_NOTE = "It will see the datasets and documents you can see, and anything it uploads will be recorded under your name."

# Requests that need the admin role, as (methods, path pattern). Everything else
# under /api needs only a signed-in user with the role for the surface used.
# Datasets are not listed: any user may upload, and only an owner, editor or admin
# may change one (checked by the catalog in SQL).
_WRITE = {"POST", "PUT", "PATCH", "DELETE"}
ADMIN_ROUTES = [
    ({"GET", *_WRITE}, re.compile(r"^/api/connections(/.*)?$")),
    ({"GET", *_WRITE}, re.compile(r"^/api/models(/.*)?$")),
    ({"GET"}, re.compile(r"^/api/audit(/export)?$")),
    ({"GET", *_WRITE}, re.compile(r"^/api/auth/users(/.*)?$")),
    ({"PUT"}, re.compile(r"^/api/(settings|peers)$")),
    ({"POST"}, re.compile(r"^/api/jobs/rescan$")),
]
