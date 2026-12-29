"""What the Pi's two HTTP clients, the uplink and pairing, share."""

from __future__ import annotations

import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib follows a redirect as a body-less GET, to whatever host the Location names, http included.
    The cloud then never sees the request and the reply comes from somewhere nobody chose. Surface the
    3xx instead."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None
