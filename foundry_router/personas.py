"""Persona system (design doc §4.8): DB-backed registry of named virtual
models. Each row is a routing *policy*, not a real model — `/api/tags`
advertises the enabled rows, and picking one in any client's model dropdown
selects the policy. Growing the system to new workload types (Foundry-Creative
etc.) is adding a row here via the web UI, never a code change.
"""

from __future__ import annotations

import json
from typing import Optional

from .db import Database, utcnow

PERSONA_FIELDS = ["description", "benchmark_category", "local_bias_strength",
                  "escalation_triggers", "preferred_mcp_tools",
                  "guardrail_overrides", "pinned_models", "execution_mode",
                  "pipeline_check_enabled", "outcome_judge", "required_tags",
                  "prefer_permissive", "selection_weights", "brain_handles_tools",
                  "context_window", "prefer_loaded", "review_enabled",
                  "review_model", "review_prefilter", "client_compat",
                  "output_style", "model_allowlist", "reasoning_effort",
                  "escalate_when_local_busy", "expose_tool_trail",
                  "sampling_options", "output_format", "force_reasoning_effort",
                  "mcp_tools_in_direct", "mcp_with_client_tools", "agent_backend", "max_output_tokens",
                  "assist", "fallback_policy", "quiet_narration", "routing", "backend",
                  "capabilities", "kind", "enabled", "route_footer", "mcp_tool_mode",
                  "max_tool_steps", "media_attachments", "queue_class",
                  "divert_when_busy", "pin_conversation", "helpers", "code_checks", "recall",
                  "lessons", "media_job_tool"]


class PersonaStore:
    def __init__(self, db: Database):
        self.db = db

    def list(self, enabled_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM personas"
        if enabled_only:
            sql += " WHERE enabled=1"
        return self.db.query(sql + " ORDER BY virtual_name")

    def get(self, virtual_name: str) -> Optional[dict]:
        """Lookup tolerant of the ':latest'/':tag' suffix Ollama clients love
        to append, and of case differences."""
        base = virtual_name.split(":")[0]
        return self.db.query_one(
            "SELECT * FROM personas WHERE lower(virtual_name) IN (lower(?), lower(?))",
            (virtual_name, base))

    def resolve(self, virtual_name: str) -> Optional[dict]:
        """The persona that ANSWERS for a name a client asked for (v0.181.140).
        A retired persona (persona_setup.py: missing or switched off, and recorded
        with a stand-in) is answered by its stand-in, so a chat program still set
        to the old name keeps working. Editing code uses get(), never this."""
        row = self.get(virtual_name)
        if row is not None and row.get("enabled", 1):
            return row
        from . import persona_setup
        gone = persona_setup.retired(self.db)
        if not gone:
            return row
        base = virtual_name.split(":")[0].lower()
        target = next((t for n, t in gone.items() if n.lower() in (virtual_name.lower(), base)), "")
        if target:
            alt = self.get(target)
            if alt is not None and alt.get("enabled", 1):
                return alt
        return row

    def upsert(self, virtual_name: str, **fields) -> None:
        now = utcnow()
        for k in ("escalation_triggers", "preferred_mcp_tools", "guardrail_overrides",
                  "pinned_models", "required_tags", "selection_weights",
                  "client_compat", "model_allowlist", "sampling_options", "assist",
                  "capabilities", "mcp_with_client_tools", "helpers"):
            if k in fields and not isinstance(fields[k], (str, type(None))):
                fields[k] = json.dumps(fields[k])
        fields = {k: v for k, v in fields.items() if k in PERSONA_FIELDS}
        existing = self.get(virtual_name)
        if existing is None:
            cols = ["virtual_name", "created_at", "updated_at"] + list(fields)
            self.db.execute(
                f"INSERT INTO personas ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [virtual_name, now, now] + list(fields.values()))
        elif fields:
            sets = ",".join(f"{k}=?" for k in fields)
            self.db.execute(
                f"UPDATE personas SET {sets}, updated_at=? WHERE virtual_name=?",
                list(fields.values()) + [now, existing["virtual_name"]])

    def delete(self, virtual_name: str) -> None:
        self.db.execute("DELETE FROM personas WHERE virtual_name=?", (virtual_name,))

    def clone(self, source_name: str, new_name: str) -> Optional[dict]:
        """Duplicate an existing persona under a new name (persona-management
        spec §3) — new variants start from a working configuration instead of
        being rebuilt from scratch. Returns the new row, or None if the source
        is missing or the target name is taken."""
        source = self.get(source_name)
        if source is None or self.get(new_name) is not None:
            return None
        fields = {k: source.get(k) for k in PERSONA_FIELDS}
        fields["description"] = f"(clone of {source['virtual_name']}) " \
                                + (fields.get("description") or "")
        self.upsert(new_name, **fields)
        return self.get(new_name)

    @staticmethod
    def guardrail_overrides(persona: Optional[dict]) -> dict:
        if not persona or not persona.get("guardrail_overrides"):
            return {}
        try:
            parsed = json.loads(persona["guardrail_overrides"])
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
