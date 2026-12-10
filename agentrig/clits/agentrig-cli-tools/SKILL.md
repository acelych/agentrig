---
name: agentrig-cli-tools
description: Query and submit structured JSON to CLI tools attached to this Agent run.
---

# AgentRig CLI tools

Run `AGENTRIG_TOOL <name>` with empty stdin to see the tool description and accepted JSON schema.

Submit one JSON value with `AGENTRIG_TOOL <name> '<json>'`, `AGENTRIG_TOOL <name> --file <path>`, or by piping JSON to `AGENTRIG_TOOL <name>`. Keep each submission within 1 MiB. Use valid JSON without duplicate object keys or non-finite numbers.

A successful submission exits with code 0 and may return feedback on stdout. On a nonzero exit, read the error on stderr, correct the submission, and try again. A query does not submit an answer; successful submissions can be repeated as the task requires.
