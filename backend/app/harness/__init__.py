"""Iris Coding Harness: a self-contained coding Agent Runtime.

The harness is intentionally decoupled from the Claude CLI/Agent SDK path:
  * ``provider`` exposes a small model-provider interface
  * ``tools`` implements the built-in read/write/edit/bash tools
  * ``permissions`` is the allow/ask/deny policy layer
  * ``runtime`` runs the agent loop and emits ``AgentEvent`` events
  * ``runner`` bridges the runtime to Session/Turn persistence and cancellation
"""
