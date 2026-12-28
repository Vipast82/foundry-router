"""An eval that outlives robloxstudio-mcp's own 30 s wait: the gate reads its result with
get_request_status instead of calling it a failed call. Replies as recorded on 2026-12-27 (a check
of 47 s)."""
import json

import pytest

from foundry_coordinator import mcp_stdio as M
from foundry_coordinator.projects.roblox import studio_gate as SG

RID = "8aff65c5-cd28-498a-a6a3-d59483b1a439"
TIMEOUT = {"error": "request_timeout", "message": f"Request timeout: {RID}; executing; unknown; "
           "waiter ended, execution is not cancelled or rolled back", "requestId": RID,
           "targetPeerId": "peer:a", "stage": "executing", "outcome": "unknown",
           "executionStartedAt": 1798393781922, "executionOutcome": "unknown"}
RUNNING = {"requestId": RID, "stage": "executing", "state": "pending", "outcome": "unknown"}
EVAL = {"ok": True, "bridge": "ok", "output": [],
        "result": "PASS: MV2_10 seed 1 wall cells block a ray 4/4\nFAIL: MV2_10 seed 7 x"}
SETTLED = {"requestId": RID, "stage": "response_delivery", "state": "settled", "outcome": "success",
           "executionOutcome": "success", "response": EVAL, "waitCappedMs": 25000}


def reply(d, err=False):
    return {"text": json.dumps(d), "images": [], "is_error": err, "raw": {}}


class Client:
    def __init__(self, first, statuses, first_err=True):
        self.first, self.statuses, self.calls = reply(first, first_err), list(statuses), []

    def call_tool(self, name, args=None, *, timeout=120.0):
        self.calls.append((name, dict(args or {})))
        if name != "get_request_status":
            return self.first
        s = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(s, Exception):
            raise s
        return s if "raw" in s else reply(s)


@pytest.fixture
def clock(monkeypatch):
    """Time passes only in the waits, so a call that never settles ends at once."""
    now = [0.0]
    monkeypatch.setattr(M.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(M.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    orig = Client.call_tool

    def slow(self, name, args=None, *, timeout=120.0):
        now[0] += (args or {}).get("wait_ms", 0) / 1000.0 if name == "get_request_status" else 30.0
        return orig(self, name, args, timeout=timeout)
    monkeypatch.setattr(Client, "call_tool", slow)
    return now


def community(client):
    c = M.CommunityStudio.__new__(M.CommunityStudio)
    c.client, c.instance_id, c._resolved = client, None, True
    return c


def test_the_late_result_is_read_like_a_quick_one(clock):
    cl = Client(TIMEOUT, [RUNNING, SETTLED])
    got = SG.unwrap_community(community(cl).call_tool("eval_server_runtime", {"code": "x"}))
    quick = SG.unwrap_community(reply(EVAL))
    assert got["text"] == quick["text"] and got["is_error"] is quick["is_error"] is False
    assert [n for n, _ in cl.calls] == ["eval_server_runtime"] + ["get_request_status"] * 2
    assert all(a["request_id"] == RID for n, a in cl.calls[1:])


def test_a_lua_error_in_the_late_result_stays_an_error(clock):
    bad = {**SETTLED, "response": {"ok": False, "bridge": "ok", "error": "boom", "output": []}}
    got = SG.unwrap_community(community(Client(TIMEOUT, [bad])).call_tool("eval_server_runtime"))
    assert got["is_error"] and "boom" in got["text"]


@pytest.mark.parametrize("status", [
    RUNNING,                                                             # never settles
    {"requestId": RID, "state": "unknown", "outcome": "unknown"},        # record is gone
    {**SETTLED, "executionOutcome": "tool_failed"},
    {**SETTLED, "outcome": "unknown"},
    {k: v for k, v in SETTLED.items() if k != "response"},               # reply evicted
    {**SETTLED, "response": "PASS: not an envelope"},
    reply({"error": "no such tool"}, True),
    M.McpError("server gone"),
])
def test_without_a_settled_reply_it_stays_the_timeout(clock, status):
    got = SG.unwrap_community(
        community(Client(TIMEOUT, [status])).call_tool("eval_server_runtime", timeout=120.0))
    assert got["is_error"] and "request_timeout" in got["text"] and "PASS" not in got["text"]
    assert clock[0] <= 121.0                                             # the caller's limit holds


@pytest.mark.parametrize("first,err", [
    (EVAL, False),
    ({**TIMEOUT, "stage": "response_delivery"}, True),
    ({**TIMEOUT, "outcome": "not_executed"}, True),
    ({"error": "not_connected", "requestId": RID, "stage": "executing"}, True),
    ({"error": "request_timeout", "stage": "executing"}, True),          # no id to ask for
])
def test_every_other_reply_is_left_alone(clock, first, err):
    cl = Client(first, [SETTLED], err)
    assert community(cl).call_tool("eval_server_runtime") is cl.first and len(cl.calls) == 1
