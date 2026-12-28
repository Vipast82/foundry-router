"""v0.181.388: the router tells a coordinator the window and output cap a persona's sessions run
with, beside its routes, so the coding client's config can follow it."""

from __future__ import annotations

from foundry_router.facade import ollama_api as OA
from tests.test_lead_server_api import COORD, LEAD, _clients, _persona, fleet  # noqa: F401


def test_the_route_answer_carries_the_personas_limits(fleet, client):  # noqa: F811
    _clients(fleet)
    _persona(fleet)
    fleet.personas.upsert(LEAD, context_window=640000)
    d = client.get(f"/v1/foundry/personas/{LEAD}/routes", headers=COORD).json()
    meta = OA.persona_meta(fleet, fleet.personas.get(LEAD))
    assert d["limits"] == {"context": meta["context_length"], "output": meta["max_output_tokens"]}
    # a strict persona reports the lowest window of its chain, never more than the persona's own
    assert 0 < d["limits"]["context"] <= 640000


def test_a_figure_that_moves_with_the_backends_is_not_given(fleet, client):  # noqa: F811
    """A persona that is not strict and has no window of its own reports the largest window
    among the models reachable now. A config file must not follow that, so none is given."""
    _clients(fleet)
    _persona(fleet, routing="auto")
    fleet.personas.upsert(LEAD, context_window=0)
    d = client.get(f"/v1/foundry/personas/{LEAD}/routes", headers=COORD).json()
    assert d["exists"] is True and d["limits"] is None
    fleet.personas.upsert(LEAD, context_window=300000)       # its own window: given
    d = client.get(f"/v1/foundry/personas/{LEAD}/routes", headers=COORD).json()
    assert d["limits"]["context"] == 300000


def test_a_persona_that_does_not_exist_has_no_limits(fleet, client):  # noqa: F811
    _clients(fleet)
    d = client.get("/v1/foundry/personas/No-Such-Persona/routes", headers=COORD).json()
    assert d["exists"] is False and "limits" not in d
