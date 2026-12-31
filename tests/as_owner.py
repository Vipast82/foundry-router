"""v0.181.426: to give a user more needs an admin who signed in (user_access.raised). A test about
something else says so with `with as_owner():` around the save."""
from contextlib import contextmanager
from unittest import mock

import pytest


@contextmanager
def as_owner():
    from foundry_router import user_access
    with mock.patch.object(user_access, "raised", lambda old, new: ""), \
            mock.patch.object(user_access, "needs_admin", lambda svc, what: None):
        yield


@pytest.fixture(autouse=True)
def signed_in_admin():
    """Import it: every save of the module's tests is one of an admin who signed in."""
    with as_owner():
        yield
