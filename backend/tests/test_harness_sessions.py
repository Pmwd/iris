from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

import app.harness.runner as harness_runner_module
from app.config import Settings
from app.harness.abort import AbortSignal
from app.harness.context import TurnContext, build_system_prompt
from app.harness.openai_provider import OpenAICompatibleProvider
from app.harness.provider_factory import create_provider
from app.harness.runtime import AgentRuntime
from app.harness.tools.registry import build_tools_for_profile
from tests.conftest import (
    HEADERS,
    create_session,
    create_workspace,
    send_and_wait,
    send_message,
    wait_for_turn,
)


def _sse(chunks: list[dict]) -> bytes:
    lines = [
        "data: " + json.dumps(chunk, ensure_ascii=False) for chunk in chunks
    ]
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode("utf-8")


def _text_response(text: str) -> list[dict]:
    return [
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            },
        },
    ]


def _tool_response(*calls: tuple[str, str, dict]) -> list[dict]:
    chunks: list[dict] = []
    for index, (call_id, name, arguments) in enumerate(calls):
        chunks.append(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": call_id,
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps(
                                            arguments, ensure_ascii=False
                                        ),
                                    },
                                }
                            ]
                        }
                    }
                ]
            }
        )
    chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    return chunks


class ProviderScript:
    """Mock OpenAI-compatible HTTP endpoint driven by a response queue."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self._lock = __import__("threading").Lock()

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        with self._lock:
            self.requests.append(payload)
            self.headers.append(dict(request.headers))
            if not self.responses:
                return httpx.Response(500, text="unexpected provider request")
            item = self.responses.pop(0)
        if isinstance(item, Exception):
            return httpx.Response(500, text=str(item))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(item),
        )


def _harness_client(client_factory, monkeypatch, script: ProviderScript, **overrides):
    def factory(settings: Settings):
        return OpenAICompatibleProvider(
            base_url=settings.harness_base_url,
            api_key=settings.harness_api_key,
            model=settings.harness_model,
            include_stream_usage=settings.harness_stream_usage,
            transport=httpx.MockTransport(script.handler),
        )

    monkeypatch.setattr(harness_runner_module, "create_provider", factory)
    values = dict(
        execution_backend="coding_harness",
        harness_provider="openai_compatible",
        harness_base_url="http://mock.local/v1",
        harness_api_key="sk-secret",
        harness_model="test-model",
        harness_max_iterations=8,
        harness_max_context_chars=20000,
        harness_tool_output_max_chars=4000,
        harness_tool_permissions={},
    )
    values.update(overrides)
    return client_factory(**values)


def _wait_pending(manager, turn_id: str, *, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    last: list = []
    while time.time() < deadline:
        last = manager.repo.list_pending_for_turn(turn_id)
        for item in last:
            if manager.is_pending(item["id"]):
                return item
        time.sleep(0.02)
    raise AssertionError(f"approval did not become pending: {last}")


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            output = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return True
        return str(pid) in output
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_harness_backend_switch_health_session_and_basic_turn(
    client_factory, monkeypatch
):
    script = ProviderScript([_text_response("Hello from harness")])
    client, workspace, _app = _harness_client(client_factory, monkeypatch, script)

    health = client.get("/api/health")
    assert health.status_code == 200
    data = health.json()
    assert data["execution_backend"] == "coding_harness"
    assert data["harness"]["model"] == "test-model"
    assert data["harness"]["base_url"] == "http://mock.local/v1"
    assert data["status"] == "ok"
    assert "sk-secret" not in health.text

    project = create_workspace(client, workspace)
    session = create_session(client, project_id=project["id"])
    loaded = client.get(f"/api/sessions/{session['id']}").json()
    assert loaded["execution_backend"] == "coding_harness"

    turn = send_and_wait(client, session["id"], "Say hello", profile="edit")
    assert turn["status"] == "succeeded", turn
    assert turn["result_text"] == "Hello from harness"
    assert turn["mode"] == "new"

    updated = client.get(f"/api/sessions/{session['id']}").json()
    assert updated["cli_session_id"]
    assert updated["cli_session_confirmed"] is True
    assert turn["cli_session_id"] == updated["cli_session_id"]

    messages = client.get(f"/api/sessions/{session['id']}/messages").json()
    assistant_results = [
        m
        for m in messages
        if m["role"] == "assistant" and m["kind"] == "result"
    ]
    assert [m["content"] for m in assistant_results] == ["Hello from harness"]

    assert len(script.requests) == 1
    request = script.requests[0]
    assert request["model"] == "test-model"
    assert request["stream"] is True
    assert script.headers[0].get("authorization") == "Bearer sk-secret"
    tool_names = [tool["function"]["name"] for tool in request["tools"]]
    assert tool_names == ["read", "write", "edit"]
    assert request["messages"][0]["role"] == "system"
    assert request["messages"][1]["role"] == "user"
    assert "Say hello" in request["messages"][1]["content"]

    metrics_health = client.get("/api/metrics/health").json()
    assert metrics_health["execution_backend"] == "coding_harness"
    assert metrics_health["status"] == "ok"


def test_sdk_alias_still_reports_claude_cli(client_factory):
    client, workspace, _app = client_factory(execution_backend="sdk")
    health = client.get("/api/health").json()
    assert health["execution_backend"] == "claude_cli"
    project = create_workspace(client, workspace)
    session = create_session(client, project_id=project["id"])
    loaded = client.get(f"/api/sessions/{session['id']}").json()
    assert loaded["execution_backend"] == "claude_cli"


def test_harness_autonomous_tools_events_stream_and_resume_history(
    client_factory, monkeypatch
):
    script = ProviderScript(
        [
            _tool_response(("call_read", "read", {"file_path": "README.md"})),
            _tool_response(
                (
                    "call_write",
                    "write",
                    {"file_path": "notes/result.txt", "content": "created by harness\n"},
                )
            ),
            _tool_response(
                (
                    "call_edit",
                    "edit",
                    {
                        "file_path": "notes/result.txt",
                        "old_string": "created",
                        "new_string": "updated",
                    },
                )
            ),
            _text_response("All done from harness"),
            _text_response("Second answer"),
        ]
    )
    client, workspace, _app = _harness_client(client_factory, monkeypatch, script)
    project = create_workspace(client, workspace)
    session = create_session(client, project_id=project["id"])

    first_prompt = "Please use the tools to update notes."
    response = send_message(client, session["id"], first_prompt, profile="edit")
    assert response.status_code == 200, response.text
    turn = wait_for_turn(client, response.json()["turn"]["id"], timeout=20)
    assert turn["status"] == "succeeded", turn
    assert turn["result_text"] == "All done from harness"
    assert turn["mode"] == "new"
    assert (workspace / "notes" / "result.txt").read_text(
        encoding="utf-8"
    ) == "updated by harness\n"

    events = client.get(f"/api/turns/{turn['id']}/events").json()
    kinds = [event["kind"] for event in events]
    assert "tool_start" in kinds
    assert "tool_end" in kinds
    assert kinds.count("tool_end") == 3
    assert kinds.count("tool_error") == 0
    assert "text_delta" in kinds
    assert kinds[-1] == "turn_end"
    assert all(event["payload"].get("turn_id") == turn["id"] for event in events)
    tool_events = [event for event in events if event["kind"].startswith("tool_")]
    assert {event["payload"].get("tool_call_id") for event in tool_events} == {
        "call_read",
        "call_write",
        "call_edit",
    }
    ends = {e["payload"]["tool_call_id"]: e for e in events if e["kind"] == "tool_end"}
    assert "test workspace" in json.loads(ends["call_read"]["payload"]["result"])["content"]
    assert json.loads(ends["call_write"]["payload"]["result"])["created"] is True
    assert json.loads(ends["call_edit"]["payload"]["result"])["replacements"] == 1
    end_payload = events[-1]["payload"]
    assert end_payload["status"] == "succeeded"
    assert end_payload["result"] == "All done from harness"
    assert end_payload["iterations"] == 4
    assert end_payload["usage"] is not None

    with client.stream(
        "GET", f"/api/turns/{turn['id']}/events/stream"
    ) as stream:
        assert stream.status_code == 200
        stream_text = "".join(stream.iter_text())
    assert "event: turn_event" in stream_text
    assert "event: done" in stream_text
    assert '"tool_start"' in stream_text
    assert '"turn_end"' in stream_text

    raw_response = client.get(f"/api/turns/{turn['id']}/raw")
    assert raw_response.status_code == 200
    raw_lines = [
        json.loads(line)
        for line in raw_response.text.splitlines()
        if line.strip()
    ]
    assert any(line["type"] == "turn_end" for line in raw_lines)
    assert any(line["type"] == "tool_end" for line in raw_lines)

    assert len(script.requests) == 4
    assert (workspace / "README.md").exists()

    second = send_and_wait(client, session["id"], "second request", profile="edit")
    assert second["status"] == "succeeded", second
    assert second["result_text"] == "Second answer"
    assert second["mode"] == "resume"
    assert second["cli_session_id"] == turn["cli_session_id"]
    assert len(script.requests) == 5
    second_messages = script.requests[4]["messages"]
    roles_contents = [(m["role"], m.get("content") or "") for m in second_messages]
    assert any(
        role == "assistant" and content == "All done from harness"
        for role, content in roles_contents
    )
    assert any(
        role == "user" and first_prompt in content for role, content in roles_contents
    )
    assert any(
        role == "user" and "second request" in content
        for role, content in roles_contents
    )


def test_harness_approval_bridge_allow_deny_with_existing_system(
    client_factory, monkeypatch
):
    if os.name == "nt":
        allow_command = (
            'Set-Content -Path approved.txt -Value approved; Write-Output approved'
        )
        deny_command = (
            'Set-Content -Path denied.txt -Value denied; Write-Output denied'
        )
    else:
        allow_command = "echo approved > approved.txt; echo approved"
        deny_command = "echo denied > denied.txt; echo denied"
    script = ProviderScript(
        [
            _tool_response(("call_allow", "bash", {"command": allow_command})),
            _tool_response(("call_deny", "bash", {"command": deny_command})),
            _text_response("mixed done"),
        ]
    )
    client, workspace, app = _harness_client(
        client_factory, monkeypatch, script, harness_tool_permissions={}
    )
    manager = app.state.approval_manager
    project = create_workspace(client, workspace, allowed_tools=[])
    session = create_session(client, project_id=project["id"])

    response = send_message(
        client, session["id"], "run two shell commands", profile="execute"
    )
    assert response.status_code == 200, response.text
    turn_id = response.json()["turn"]["id"]

    pending = _wait_pending(manager, turn_id)
    assert pending["tool_name"] == "bash"
    assert pending["input"]["command"] == allow_command
    decided = client.post(
        f"/api/approvals/{pending['id']}/decide",
        headers=HEADERS,
        json={"decision": "allow"},
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "allowed"

    pending2 = _wait_pending(manager, turn_id)
    assert pending2["id"] != pending["id"]
    assert pending2["input"]["command"] == deny_command
    decided2 = client.post(
        f"/api/approvals/{pending2['id']}/decide",
        headers=HEADERS,
        json={"decision": "deny", "message": "not today"},
    )
    assert decided2.status_code == 200, decided2.text
    assert decided2.json()["status"] == "denied"

    turn = wait_for_turn(client, turn_id, timeout=20)
    assert turn["status"] == "succeeded", turn
    assert turn["result_text"] == "mixed done"
    assert (workspace / "approved.txt").exists()
    assert not (workspace / "denied.txt").exists()

    events = client.get(f"/api/turns/{turn_id}/events").json()
    kinds = [event["kind"] for event in events]
    assert "approval.requested" in kinds
    assert "approval.decided" in kinds
    end = next(event for event in events if event["kind"] == "tool_end")
    assert end["payload"]["tool_call_id"] == "call_allow"
    assert json.loads(end["payload"]["result"])["exit_code"] == 0
    error = next(event for event in events if event["kind"] == "tool_error")
    assert error["payload"]["tool_call_id"] == "call_deny"
    assert error["payload"]["status"] == "denied"
    assert error["payload"]["error"]["code"] == "permission_denied"
    messages = script.requests[2]["messages"]
    tool_messages = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == [
        "call_allow",
        "call_deny",
    ]
    assert json.loads(tool_messages[1]["content"])["error"]["code"] == "permission_denied"


def test_harness_cancel_turn_kills_bash_process_tree(client_factory, monkeypatch):
    if os.name == "nt":
        command = (
            "$p = Start-Process -FilePath powershell -ArgumentList "
            "'-NoProfile','-Command','Start-Sleep -Seconds 60' -PassThru "
            "-WindowStyle Hidden; Set-Content -Path long_child.pid -Value $p.Id; "
            "Write-Output 'started'; Start-Sleep -Seconds 60"
        )
    else:
        command = "sleep 60 & echo $! > long_child.pid; echo started; wait"
    script = ProviderScript(
        [_tool_response(("call_long", "bash", {"command": command}))]
    )
    client, workspace, _app = _harness_client(
        client_factory,
        monkeypatch,
        script,
        harness_tool_permissions={"bash": "allow"},
        harness_bash_timeout_seconds=120,
    )
    project = create_workspace(client, workspace, allowed_tools=[])
    session = create_session(client, project_id=project["id"])
    response = send_message(client, session["id"], "run a long command", profile="execute")
    assert response.status_code == 200, response.text
    turn_id = response.json()["turn"]["id"]

    pid_file = workspace / "long_child.pid"
    pid: int | None = None
    deadline = time.time() + 15
    while time.time() < deadline:
        if pid_file.exists():
            raw = pid_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw.isdigit():
                pid = int(raw)
                break
        current = client.get(f"/api/turns/{turn_id}").json()
        if current["status"] not in {"starting", "running", "canceling"}:
            raise AssertionError(f"turn finished before cancel: {current}")
        time.sleep(0.05)
    assert pid is not None, "child process did not start"
    assert _pid_alive(pid)

    canceled = client.post(f"/api/turns/{turn_id}/cancel", headers=HEADERS)
    assert canceled.status_code == 200, canceled.text
    turn = wait_for_turn(client, turn_id, timeout=20)
    assert turn["status"] == "canceled", turn
    assert turn["error_type"] == "canceled"
    assert "canceled" in (turn["error_message"] or "").lower()

    deadline = time.time() + 10
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.05)
    assert not _pid_alive(pid), "bash child process survived turn cancellation"

    events = client.get(f"/api/turns/{turn_id}/events").json()
    kinds = [event["kind"] for event in events]
    assert "tool_start" in kinds
    error = next(event for event in events if event["kind"] == "tool_error")
    assert error["payload"]["tool_call_id"] == "call_long"
    assert error["payload"]["status"] == "canceled"
    assert events[-1]["kind"] == "turn_end"
    assert events[-1]["payload"]["status"] == "canceled"
    assert len(script.requests) == 1


def test_harness_context_limit_fails_turn_before_provider_call(
    client_factory, monkeypatch
):
    script = ProviderScript([])
    client, workspace, _app = _harness_client(
        client_factory, monkeypatch, script, harness_max_context_chars=100
    )
    project = create_workspace(client, workspace, allowed_tools=[])
    session = create_session(client, project_id=project["id"])
    response = send_message(client, session["id"], "hello", profile="edit")
    assert response.status_code == 200, response.text
    turn = wait_for_turn(client, response.json()["turn"]["id"], timeout=15)
    assert turn["status"] == "failed"
    assert turn["error_type"] == "context_limit_exceeded"
    assert script.requests == []
    events = client.get(f"/api/turns/{turn['id']}/events").json()
    assert events[-1]["kind"] == "turn_end"
    assert events[-1]["payload"]["status"] == "failed"
    assert events[-1]["payload"]["error_type"] == "context_limit_exceeded"


def test_harness_provider_config_error_fails_turn(client_factory, monkeypatch):
    def broken_factory(settings: Settings):
        raise harness_runner_module.ProviderError(
            "unsupported harness provider", code="provider_config_error"
        )

    monkeypatch.setattr(harness_runner_module, "create_provider", broken_factory)
    client, workspace, _app = client_factory(execution_backend="coding_harness")
    project = create_workspace(client, workspace, allowed_tools=[])
    session = create_session(client, project_id=project["id"])
    response = send_message(client, session["id"], "hello", profile="edit")
    assert response.status_code == 200, response.text
    turn = wait_for_turn(client, response.json()["turn"]["id"], timeout=15)
    assert turn["status"] == "failed"
    assert turn["error_type"] == "provider_config_error"
    events = client.get(f"/api/turns/{turn['id']}/events").json()
    assert events[-1]["kind"] == "turn_end"
    assert events[-1]["payload"]["status"] == "failed"


_REAL_MODEL_ENABLED = (
    os.environ.get("IRIS_TEST_REAL_HARNESS", "").strip().lower()
    in {"1", "true", "on", "yes"}
    and bool(os.environ.get("IRIS_HARNESS_API_KEY"))
)


@pytest.mark.skipif(
    not _REAL_MODEL_ENABLED,
    reason=(
        "real-model integration test disabled; set IRIS_TEST_REAL_HARNESS=1 "
        "and IRIS_HARNESS_API_KEY (plus optional IRIS_HARNESS_BASE_URL / "
        "IRIS_HARNESS_MODEL)"
    ),
)
def test_real_model_integration_with_coding_harness(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "hello.txt").write_text("hello world\n", encoding="utf-8", newline="")
    settings = Settings(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "iris.db",
        claude_command=["claude"],
        harness_provider=os.environ.get("IRIS_HARNESS_PROVIDER", "openai_compatible"),
        harness_base_url=os.environ.get(
            "IRIS_HARNESS_BASE_URL", "https://api.openai.com/v1"
        ),
        harness_api_key=os.environ["IRIS_HARNESS_API_KEY"],
        harness_model=os.environ.get("IRIS_HARNESS_MODEL", "gpt-4o-mini"),
        harness_max_iterations=8,
        harness_timeout_seconds=180,
        harness_max_context_chars=24000,
        harness_tool_output_max_chars=4000,
        harness_bash_timeout_seconds=30,
        harness_tool_permissions={"bash": "allow"},
    )
    provider = create_provider(settings)
    tools = build_tools_for_profile("edit", settings)
    context = TurnContext(
        max_chars=settings.harness_max_context_chars,
        system_prompt=build_system_prompt(
            "You are a careful coding assistant.",
            workspace=workspace,
            profile="edit",
            tool_names=list(tools),
        ),
        user_prompt=(
            "Read hello.txt, then use the edit tool to replace 'world' with "
            "'iris'. After the edit succeeds, reply with a one-sentence confirmation."
        ),
        history=[],
    )
    events: list = []

    async def run():
        runtime = AgentRuntime(
            provider=provider,
            tools=tools,
            policy=harness_runner_module.PermissionPolicy(
                settings.harness_tool_permissions
            ),
            settings=settings,
            context=context,
            emit_event=events.append,
            emit_raw=lambda _kind, _payload: None,
            approval_manager=None,
            turn_id="real-turn",
            session_id="real-session",
            workspace=workspace,
            profile="edit",
            abort_signal=AbortSignal(),
        )
        return await runtime.run()

    outcome = asyncio.run(run())
    assert outcome.status == "succeeded", outcome
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello iris\n"
    assert any(event.type == "tool_start" for event in events)
    assert any(event.type == "tool_end" for event in events)
    assert any(event.type == "text_delta" for event in events)
