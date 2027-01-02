"""The one question "is this a person who may say yes?", for what is agreed by talking (v0.181.434).

The rule is the one of the watching Owner's acts (owner_acts.person): somebody's own sign-in on a protected page, or a
key with no other scope than admin and operator that is not named like a program's and that a person made. The name
comes from the sign-in, never from the request. In doubt it is nobody, and the answer says why and what helps.
"""

from __future__ import annotations

from fastapi import Request

from .client_auth import INTERNAL_ACTOR_HEADER, INTERNAL_ADMIN_HEADER, current

NOBODY = "only a person says this: it is not known who asks"        # where nobody looked


def nobody(request: Request, s: dict) -> str:
    """Why no person stands behind this session, with the way in ("" = one does)."""
    from .chat_engine import ChatError
    from .owner_acts import person
    inside = bool(current().get("internal")) or any(h in request.headers for h in (INTERNAL_ACTOR_HEADER,
                                                                                   INTERNAL_ADMIN_HEADER))
    try:
        person(request.app.state.services, s, inside)
    except ChatError as e:
        return str(e) or NOBODY
    return ""


__all__ = ["nobody", "NOBODY"]
