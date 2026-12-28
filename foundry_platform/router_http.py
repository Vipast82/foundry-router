"""One HTTP request to the Foundry router, for the callers that send a key with it. urllib follows a
redirect with the same headers, to any host and over plain http too: here none is followed, so the
key goes only where the settings say."""
from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request

HINT = ("a redirect to {to}, which is not followed (the key would go there). Is the address http:// "
        "where it must be https://? Or does your reverse proxy ask for its own sign-in? It must "
        "leave out the paths that machines use (docs/INSTALL_ROUTER.md, section 6)")


class Redirected(urllib.error.URLError):
    """The answer was a redirect: not the router's own answer, and nothing was sent on."""

    def __init__(self, url: str):
        u = urllib.parse.urlsplit(url)
        super().__init__(HINT.format(to=f"{u.scheme}://{u.hostname or '?'}"))

    def __str__(self) -> str:
        return str(self.reason)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise Redirected(newurl)


def open_router(req, timeout: float):
    """urllib.request.urlopen without redirects. Raises what it raises, and Redirected."""
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)
