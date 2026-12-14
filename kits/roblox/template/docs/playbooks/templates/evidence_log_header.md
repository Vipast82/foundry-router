# <SPRINT ID> — raw evidence log (docs/progress/<SPRINT ID>_EVIDENCE_RAW.log)

Rules (AGENT_RULES §13): paste RAW tool output only; one block per item; never summarize inside a block.

```
=== ITEM <n>: <acceptance line or deliverable> ===
COMMAND: <exact command or MCP tool call + args>
HEAD: <git rev-parse --short HEAD>   HASH: <file> live=<fnv> head=<fnv> MATCH|MISMATCH
OUTPUT:
<verbatim output>
RESULT: PASS | FAIL | NOTE
```

Start every playtest block with the boot-gate lines:
```
=== BOOT GATE ===
[ServiceLoader] ... Start phase complete ...   expected: GateRunner.expectedBoot server, 0 errors
[ControllerLoader] ... Boot complete ...        expected: GateRunner.expectedBoot client, 0 errors
```
Images: `CAPTURE ... hash=<FNV> VALID=OK` line + path + one-line OBSERVATION (what you SEE vs intent).
