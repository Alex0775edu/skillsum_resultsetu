"""
Guarded HTTP for portal connectors.

Two things a connector must not do:

* follow a redirect to a host it is not allowed to talk to (redirect-based
  SSRF), and
* follow redirects at all without knowing where it ended up.

``requests`` follows redirects by default, so every connector call goes through
:func:`request_with_guard`, which refuses automatic redirects and walks them
one at a time, validating each target against the connector's hostname
allowlist before it is fetched.
"""
from typing import Any, Optional

import requests

MAX_REDIRECTS = 3
REDIRECT_CODES = (301, 302, 303, 307, 308)


class BlockedRedirect(requests.RequestException):
    """A redirect pointed outside the connector's allowed hosts."""


def request_with_guard(
    session: requests.Session,
    method: str,
    url: str,
    connector_id: str,
    timeout: Any = (10, 35),
    **kwargs: Any,
) -> requests.Response:
    """Send one request, following at most MAX_REDIRECTS validated hops."""
    # Imported here, not at module level: engine.security is imported by the
    # engine package, which imports the connectors, so a top-level import would
    # be circular.
    from engine.security import validate_portal_for_connector

    current_url = url
    current_method = method.upper()
    payload = kwargs.pop("data", None)

    for _hop in range(MAX_REDIRECTS + 1):
        allowed, why = validate_portal_for_connector(current_url, connector_id)
        if not allowed:
            raise BlockedRedirect(f"Blocked portal URL: {why}")

        response = session.request(
            current_method,
            current_url,
            timeout=timeout,
            allow_redirects=False,
            data=payload,
            **kwargs,
        )
        if response.status_code not in REDIRECT_CODES:
            return response

        location = response.headers.get("location") or ""
        if not location:
            return response
        current_url = requests.compat.urljoin(current_url, location)
        # A 303 (and the browser behaviour for 301/302 on POST) becomes a GET.
        if response.status_code == 303 or (
            response.status_code in (301, 302) and current_method == "POST"
        ):
            current_method = "GET"
            payload = None
        kwargs.pop("headers", None)

    raise BlockedRedirect("The portal redirected too many times.")
