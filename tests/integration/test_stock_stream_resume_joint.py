import asyncio
import json
import os
import socket
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
import uvicorn
from aiohttp import web
from websockets.asyncio.server import serve

from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import api as proxy_api
from tests.integration.model_source_helpers import _create_model_source, stub_source_upstreams
from tests.integration.test_chat_bridge_request_recovery import _chat_key, _reservation_statuses
from tests.integration.test_chat_lite_bridge import _install_bridge
from tests.integration.test_chat_pre_dispatch_retry import _loopback_transport
from tests.integration.test_chat_zero_event_retry import _ZeroEventLoopbackPeer
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "exhausted",
        "lifecycle_abort",
        "raw_source",
        "raw_buffered",
        "raw_source_bom",
        "raw_buffered_bom",
        "completed_tools_same_attempt",
        "partial_tools_same_attempt",
        "mixed_same_attempt",
        "duplicate_same_attempt",
        "malformed_same_attempt",
        "unsupported_same_attempt",
        "missing_same_attempt",
        "contradiction_same_attempt",
        "wrong_item_same_attempt",
        "wrong_response_same_attempt",
        "connection_limit_same_attempt",
        "review_conflicting_response_same_attempt",
        "review_blank_response_same_attempt",
        "review_matching_response_same_attempt",
        "review_conflicting_item_same_attempt",
        "review_missing_item_same_attempt",
        "review_changed_slot_same_attempt",
        "review_missing_slot_same_attempt",
        "review_disguised_tool_same_attempt",
        "review_genuine_message_same_attempt",
        "lifecycle_outer_call_conflict_same_attempt",
        "lifecycle_inner_call_conflict_same_attempt",
        "lifecycle_message_alias_conflict_same_attempt",
        "lifecycle_reasoning_alias_conflict_same_attempt",
        "lifecycle_agreeing_aliases_same_attempt",
        "lifecycle_genuine_reasoning_same_attempt",
        "structured_root_conflicting_id_same_attempt",
        "structured_root_conflicting_tool_call_id_same_attempt",
        "structured_item_conflicting_tool_call_id_same_attempt",
        "structured_shadowed_delta_id_same_attempt",
        "structured_direct_id_conflict_same_attempt",
        "structured_name_conflict_same_attempt",
        "structured_agreeing_same_attempt",
        "structured_mixed_sibling_same_attempt",
        "identity_shadowed_call_conflicts_same_attempt",
        "identity_shadowed_name_conflicts_same_attempt",
        "identity_shadowed_kind_conflicts_same_attempt",
        "identity_structured_tool_name_conflicts_same_attempt",
        "identity_structured_kind_conflicts_same_attempt",
        "identity_split_item_conflicts_same_attempt",
        "identity_split_slot_conflicts_same_attempt",
        "identity_shadowed_agrees_same_attempt",
        "identity_split_item_agrees_same_attempt",
        "identity_split_slot_agrees_same_attempt",
        "identity_mixed_sibling_conflicts_same_attempt",
        "identity_unprojected_before_conflict_same_attempt",
        "identity_unprojected_after_conflict_same_attempt",
        "identity_unprojected_agrees_same_attempt",
        "identity_unprojected_unrelated_message_same_attempt",
        "identity_unprojected_partial_same_attempt",
        "identity_unprojected_missing_owner_same_attempt",
        "identity_unprojected_split_owners_same_attempt",
        "ownership_message_first_same_attempt",
        "ownership_tool_first_same_attempt",
        "ownership_shadow_message_first_same_attempt",
        "ownership_shadow_tool_first_same_attempt",
        "ownership_disjoint_same_attempt",
        "ownership_no_done_same_attempt",
    ],
)
async def test_stock_bounded_stream_resume_joint(async_client, app_instance, monkeypatch, outcome, tmp_path):
    entry = os.environ.get("CLB_STREAM_RESUME_JOINT_SCRIPT")
    if not entry:
        pytest.skip("set CLB_STREAM_RESUME_JOINT_SCRIPT to the archived-stock runner")
    script = Path(entry).resolve(strict=True)
    await _install_bridge(async_client, monkeypatch, [])
    _install_proxy_settings(
        monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=_make_dashboard_settings()
    )
    monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.001)
    lifecycle = outcome == "lifecycle_abort"
    source_case = outcome.startswith("raw_")
    fixture_case = lifecycle or source_case
    model = "fixture-resume-source" if source_case else "gpt-5.4"
    buffered = outcome.startswith("raw_buffered")
    bom_field = outcome.endswith("_bom")
    if source_case and not buffered:
        key_id, key_headers = None, {"Authorization": "Bearer synthetic-unlimited-fixture"}
    else:
        key_id, key_headers = await _chat_key(async_client)
    source_requests = 0
    raw_prefix = (
        'data: {"id":"chatcmpl_source","object":"chat.completion.chunk","created":1,'
        '"model":"fixture-resume-source","choices":[{"index":0,"delta":{"role":"assistant",'
        '"content":"SOURCE_PARTIAL"},"finish_reason":null}]}\r\n\r\n'
    )

    if bom_field:
        raw_prefix = ": fixture progress\r\n\ufeff" + raw_prefix
    raw_usage = 'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}\r\n\r\n'
    raw_fields = ": fixture comment\r\nid: source-terminal\r\n\ufeffevent: error\r\n" if bom_field else ""
    raw_error = '{"error":{"type":"server_error", "code":"websocket_no_close_frame",'
    raw_error += '"message":"synthetic source terminal"}}'

    async def source_response(request):
        nonlocal source_requests
        source_requests += 1
        assert (await request.json())["model"] == model
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(raw_prefix.encode())
        if buffered:
            await response.write(raw_usage.encode())
        if source_requests == 1:
            await response.write(raw_fields.encode())
            await response.write((("\ufeff" if bom_field else "") + "data: " + raw_error + "\r\n\r\n").encode())
        else:
            # An unexpected replacement is answered; the real POST count is the failing assertion.
            await response.write(raw_prefix.replace("SOURCE_PARTIAL", "REPLACEMENT_SOURCE").encode())
        await response.write(b"data: [DONE]\r\n\r\n")
        return response

    peer = _ZeroEventLoopbackPeer(stall_handshakes=0)
    requests, sends, handshakes, timeline = [], [], [], []
    started = [asyncio.Event(), asyncio.Event()]
    visible = [asyncio.Event(), asyncio.Event()]
    limit_code = "websocket_connection_limit_reached"
    tool_case = outcome.endswith("same_attempt")
    complete_tool = outcome in {
        "completed_tools_same_attempt",
        "mixed_same_attempt",
        "connection_limit_same_attempt",
        "review_matching_response_same_attempt",
        "lifecycle_agreeing_aliases_same_attempt",
        "structured_agreeing_same_attempt",
        "structured_mixed_sibling_same_attempt",
        "identity_shadowed_agrees_same_attempt",
        "identity_split_item_agrees_same_attempt",
        "identity_split_slot_agrees_same_attempt",
        "identity_unprojected_agrees_same_attempt",
        "identity_unprojected_unrelated_message_same_attempt",
        "ownership_disjoint_same_attempt",
    }
    partial_tool = outcome in {
        "partial_tools_same_attempt",
        "review_genuine_message_same_attempt",
        "lifecycle_genuine_reasoning_same_attempt",
        "identity_unprojected_partial_same_attempt",
        "ownership_no_done_same_attempt",
    }
    zero = b"x-codex-lb-zero-event-retry"
    pre = b"x-codex-lb-pre-dispatch-retry"
    markers = ["FIRST_PARTIAL", "REPLACEMENT_PARTIAL"]

    async def handshake(ws, request):
        assert zero.decode() not in request.headers and pre.decode() not in request.headers
        handshakes.append({"id": str(ws.id), "account": request.headers["chatgpt-account-id"]})
        timeline.append(["connected", str(ws.id)])
        return await peer.process_request(ws, request)

    async def fail_after_output(ws, post):
        identifier = f"resp_partial_{post}"
        for event in (
            {"type": "response.created", "response": {"id": identifier}},
            {"type": "response.output_text.delta", "delta": markers[post - 1], "output_index": 0},
        ):
            await ws.send(json.dumps(event))
        await asyncio.wait_for(visible[post - 1].wait(), timeout=5)
        await ws.send(
            json.dumps(
                {
                    "type": "error",
                    "status": 400,
                    "error": {"code": limit_code, "type": "server_error", "message": "synthetic lifetime limit"},
                }
            )
        )
        # The peer doesn't initiate close: witness that CLB retires it.
        await asyncio.wait_for(ws.wait_closed(), timeout=5)
        timeline.append(["retired-by-clb", str(ws.id), ws.close_code])

    async def fail_after_tool(ws):
        response_id = "resp_joint_tool"
        item = {"id": "fc_joint", "call_id": "call_joint", "type": "function_call", "name": "working_directory"}
        events = [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.added", "item": {**item, "arguments": ""}, "output_index": 0},
            {"type": "response.function_call_arguments.delta", "item_id": "fc_joint", "output_index": 0, "delta": "{}"},
        ]
        if outcome == "lifecycle_outer_call_conflict_same_attempt":
            events[1]["tool_call_id"] = "call_wrong"
        elif outcome == "lifecycle_inner_call_conflict_same_attempt":
            events[1]["item"]["tool_call_id"] = "call_wrong"
        elif outcome == "lifecycle_agreeing_aliases_same_attempt":
            events[1]["tool_call_id"] = item["call_id"]
            events[1]["item"]["tool_call_id"] = item["call_id"]
        if outcome.startswith("structured_"):
            prefix = events[2]
            agreeing = {"id": "call_joint", "call_id": "call_joint", "tool_call_id": "call_joint", "arguments": "{}"}
            prefix["delta"] = agreeing
            if outcome == "structured_root_conflicting_id_same_attempt":
                agreeing["call_id"] = "call_wrong"
            elif outcome == "structured_root_conflicting_tool_call_id_same_attempt":
                del agreeing["id"]
                agreeing["tool_call_id"] = "call_wrong"
            elif outcome == "structured_item_conflicting_tool_call_id_same_attempt":
                prefix["item"] = {
                    "type": "function_call",
                    "call_id": "call_joint",
                    "delta": {"tool_call_id": "call_wrong", "arguments": "{}"},
                }
                del prefix["delta"]
            elif outcome == "structured_shadowed_delta_id_same_attempt":
                prefix["call_id"] = "call_joint"
                agreeing["id"] = "call_wrong"
            elif outcome == "structured_direct_id_conflict_same_attempt":
                prefix["call_id"] = "call_joint"
                prefix["id"] = "call_wrong"
            elif outcome == "structured_name_conflict_same_attempt":
                agreeing["name"] = "working_directory"
                agreeing["function"] = {"name": "wrong_name"}
            elif outcome == "structured_mixed_sibling_same_attempt":
                events.extend(
                    [
                        {
                            "type": "response.output_item.added",
                            "output_index": 1,
                            "item": {**item, "id": "fc_partial", "call_id": "call_partial", "arguments": ""},
                        },
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": "fc_partial",
                            "output_index": 1,
                            "delta": {"id": "call_partial", "tool_call_id": "call_partial", "arguments": "{}"},
                        },
                    ]
                )
        if outcome.startswith("identity_shadowed_"):
            prefix = events[2]
            prefix["item"] = {"type": "function_call", "arguments": "{}"}
            if outcome == "identity_shadowed_call_conflicts_same_attempt":
                prefix["delta"] = {"call_id": "call_wrong"}
            elif outcome == "identity_shadowed_name_conflicts_same_attempt":
                prefix["delta"] = {"name": "wrong_name"}
            elif outcome == "identity_shadowed_kind_conflicts_same_attempt":
                prefix["item"] = {"arguments": "{}"}
                prefix["tool_type"] = "custom_tool_call"
                del prefix["delta"]
            else:
                prefix["delta"] = {
                    "call_id": "call_joint",
                    "name": "working_directory",
                    "tool_name": "working_directory",
                    "type": "function",
                }
                prefix["tool_type"] = "function_call"
        if outcome.startswith("identity_structured_"):
            prefix = events[2]
            prefix["item"] = {"type": "function_call", "arguments": "{}"}
            prefix["delta"] = (
                {"tool_name": "wrong_name"}
                if outcome == "identity_structured_tool_name_conflicts_same_attempt"
                else {"type": "custom_tool_call"}
            )
        if outcome.startswith("identity_split_"):
            first = {"type": "response.output_item.added", "item": {**item, "arguments": ""}}
            if outcome.startswith("identity_split_item_"):
                if "conflicts" in outcome:
                    first["item"]["id"] = "fc_wrong"
            else:
                del first["item"]["id"]
                first["output_index"] = 1 if "conflicts" in outcome else 0
            events.insert(1, first)
        if outcome.startswith("identity_unprojected_"):
            prefix = {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_joint",
                "output_index": 0,
                "item": {"type": "function_call"},
                "delta": {"call_id": "call_joint" if complete_tool else "call_wrong"},
            }
            if outcome == "identity_unprojected_unrelated_message_same_attempt":
                events.insert(
                    1,
                    {
                        "type": "response.output_item.added",
                        "output_index": 1,
                        "item": {"type": "message", "id": "msg_unrelated", "role": "assistant"},
                    },
                )
            if outcome == "identity_unprojected_missing_owner_same_attempt":
                prefix.update(item_id="fc_unowned", output_index=2, delta={})
            if outcome == "identity_unprojected_split_owners_same_attempt":
                prefix.update(output_index=1, delta={})
                events.append(
                    {
                        "type": "response.output_item.added",
                        "output_index": 1,
                        "item": {**item, "id": "fc_other", "call_id": "call_other", "arguments": ""},
                    }
                )
            events.insert(2 if outcome == "identity_unprojected_after_conflict_same_attempt" else 1, prefix)
        if outcome.startswith("ownership_"):
            message = {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {"type": "message", "id": "fc_joint", "role": "assistant"},
            }
            if outcome == "ownership_disjoint_same_attempt":
                message["output_index"] = 1
                message["item"]["id"] = "msg_other"
                events.append(
                    {
                        "type": "response.output_item.added",
                        "output_index": 2,
                        "item": {"type": "reasoning", "id": "rs_other", "summary": []},
                    }
                )
            elif outcome.startswith("ownership_shadow_") or partial_tool:
                message["delta"] = {"call_id": "call_wrong"}
            events.insert(2 if "tool_first" in outcome else 1, message)
        done = {**item, "arguments": "{}", "status": "completed"}
        if outcome == "malformed_same_attempt":
            done["arguments"] = "{"
        elif outcome == "unsupported_same_attempt":
            done["type"] = "custom_tool_call"
        elif outcome == "missing_same_attempt":
            del done["name"]
        elif outcome == "wrong_item_same_attempt":
            done["id"] = "fc_unmatched"
        elif outcome == "contradiction_same_attempt":
            done["arguments"] = '{"other":true}'
        done_event = {"type": "response.output_item.done", "item": done, "output_index": 0}
        if outcome == "review_conflicting_item_same_attempt":
            done_event["item_id"] = "fc_joint"
            done["id"] = "fc_wrong"
        elif outcome == "review_missing_item_same_attempt":
            del done["id"]
        elif outcome == "review_changed_slot_same_attempt":
            done_event["output_index"] = 1
        elif outcome == "review_missing_slot_same_attempt":
            del done_event["output_index"]
        elif outcome == "review_disguised_tool_same_attempt":
            done["type"] = "message"
        if outcome == "lifecycle_message_alias_conflict_same_attempt":
            done_event = {
                "type": "response.output_item.done",
                "item_id": "fc_joint",
                "item": {"type": "message", "id": "msg_wrong", "role": "assistant", "content": []},
            }
        elif outcome == "lifecycle_reasoning_alias_conflict_same_attempt":
            done_event = {
                "type": "response.output_item.done",
                "item_id": "rs_wrong",
                "output_index": 1,
                "item": {"type": "reasoning", "id": "fc_joint", "summary": []},
            }
        elif outcome == "lifecycle_agreeing_aliases_same_attempt":
            done_event["item_id"] = item["id"]
            done_event["tool_call_id"] = item["call_id"]
            done["tool_call_id"] = item["call_id"]
        if outcome == "lifecycle_genuine_reasoning_same_attempt":
            events.append(
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {"type": "reasoning", "id": "rs_unrelated", "summary": []},
                }
            )
        elif outcome == "review_genuine_message_same_attempt":
            events.append(
                {
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {"type": "message", "id": "msg_joint", "role": "assistant", "content": []},
                }
            )
        elif not partial_tool:
            events.append(done_event)
        if outcome == "duplicate_same_attempt":
            events.append(events[-1])
        if outcome == "mixed_same_attempt":
            events.append(
                {
                    "type": "response.output_item.added",
                    "output_index": 1,
                    "item": {**item, "id": "fc_partial", "call_id": "call_partial", "arguments": "{}"},
                }
            )
        if outcome == "identity_mixed_sibling_conflicts_same_attempt":
            events.extend(
                [
                    {
                        "type": "response.output_item.added",
                        "output_index": 1,
                        "item": {**item, "id": "fc_partial", "call_id": "call_partial", "arguments": ""},
                    },
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": "fc_partial",
                        "output_index": 1,
                        "item": {"type": "function_call", "arguments": "{}"},
                        "delta": {"call_id": "call_wrong"},
                    },
                ]
            )
        for event in events:
            identity = {"response_id": response_id}
            if event["type"] == "response.output_item.done":
                # The real upstream may omit response_id on an output frame.
                identity = {"response_id": "resp_wrong"} if outcome == "wrong_response_same_attempt" else {}
                if outcome == "review_conflicting_response_same_attempt":
                    identity = {"response_id": response_id, "response": {"id": "resp_wrong"}}
                elif outcome == "review_blank_response_same_attempt":
                    identity = {"response_id": " "}
                elif outcome == "review_matching_response_same_attempt":
                    identity = {"response_id": response_id, "response": {"id": response_id}}
            await ws.send(json.dumps({**event, **identity}))
        await asyncio.wait_for(visible[0].wait(), timeout=5)
        if outcome == "connection_limit_same_attempt":
            await ws.send(
                json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {"code": limit_code, "type": "server_error", "message": "synthetic lifetime limit"},
                    }
                )
            )
        else:
            ws.transport.abort()
        await ws.wait_closed()

    async def respond(ws):
        # Count every actual response.create received, even if a regression sends
        # more than once on one socket instead of opening a fresh connection.
        async for raw in ws:
            post = len(requests)
            sends.append({"post": post, "id": str(ws.id), "frame": json.loads(raw)})
            timeline.append(["send", str(ws.id)])
            ordinal = len(sends)
            if lifecycle and ordinal == 1:
                await asyncio.wait_for(started[0].wait(), timeout=5)
                for kind in ("response.created", "response.in_progress"):
                    await ws.send(json.dumps({"type": kind, "response": {"id": "resp_joint_lifecycle"}}))
                ws.transport.abort()
                await ws.wait_closed()
                return
            if lifecycle:
                await peer.send_success(ws, raw)
            elif tool_case and ordinal == 1:
                await fail_after_tool(ws)
                return  # expected TCP abort
            elif tool_case:
                await peer.send_success(ws, raw)
            elif ordinal == 1:
                await asyncio.wait_for(started[0].wait(), timeout=5)
                ws.transport.abort()  # no upstream application event
                await ws.wait_closed()
                timeline.append(["aborted-zero-event", str(ws.id)])
                return  # expected TCP abort; do not resume ws.__aiter__ on this closed socket
            elif ordinal == 2:
                await fail_after_output(ws, 1)
            elif ordinal == 3 and outcome == "exhausted":
                await fail_after_output(ws, 2)
            else:
                # Reply even to an unexpected send; the exact count fails below.
                await peer.send_success(ws, raw)

    async def app(scope, receive, send):
        assert scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == "/v1/chat/completions"
        index = len(requests)
        record = {
            "zero": [v.decode() for k, v in scope["headers"] if k == zero],
            "pre": [v.decode() for k, v in scope["headers"] if k == pre],
            "sse": "",
            "ended": False,
        }
        requests.append(record)

        async def capture(event):
            await send(event)
            if event["type"] == "http.response.start":
                record["status"] = event["status"]
                record["type"] = dict(event["headers"])[b"content-type"].decode()
                if index < len(started):
                    started[index].set()
            if event["type"] == "http.response.body":
                record["sse"] += event.get("body", b"").decode()
                if index < len(visible) and f'"content":"{markers[index]}"' in record["sse"]:
                    visible[index].set()
                if tool_case and index == 0 and '"arguments":"{}"' in record["sse"]:
                    visible[0].set()
                if not event.get("more_body", False):
                    record["ended"] = True

        await app_instance(scope, receive, capture)

    output = ""
    code = None
    try:
        async with AsyncExitStack() as stack:
            if source_case:
                start_source = await stack.enter_async_context(stub_source_upstreams())
                source_url = await start_source(source_response)
                await _create_model_source(async_client, name="joint-source", model=model, base_url=source_url)
            upstream = await stack.enter_async_context(serve(respond, "127.0.0.1", 0, process_request=handshake))
            _loopback_transport(monkeypatch, upstream.sockets[0].getsockname()[1])
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
                assert port != 2455
                http = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", lifespan="off", log_level="error"))
                task = asyncio.create_task(http.serve(sockets=[listener]))
                try:
                    async with asyncio.timeout(5):
                        while not http.started:
                            await asyncio.sleep(0.01)
                    child = await asyncio.create_subprocess_exec(
                        "node",
                        *(
                            [
                                str(Path(__file__).with_name("run_stock_resume_boundary.mjs")),
                                str(script),
                                model,
                                str(tmp_path),
                            ]
                            if fixture_case
                            else [str(script)]
                        ),
                        f"http://127.0.0.1:{port}/v1",
                        outcome,
                        env={
                            **os.environ,
                            "CLB_JOINT_FIXTURE_KEY": key_headers["Authorization"].removeprefix("Bearer "),
                        },
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    try:
                        raw, _ = await asyncio.wait_for(child.communicate(), timeout=45)
                        output = raw.decode()
                        code = child.returncode
                    finally:
                        if child.returncode is None:
                            child.kill()
                            await child.wait()
                finally:
                    http.should_exit = True
                    await task
    finally:
        trace = tmp_path / "stock-clb-resume-wire.json"
        trace.write_text(
            json.dumps(
                {
                    "outcome": outcome,
                    "posts": requests,
                    "physical_sends": sends,
                    "handshakes": handshakes,
                    "timeline": timeline,
                    "stock_exit": code,
                    "stock_stdout": output,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"joint wire trace: {trace}")
        print(output)

    if fixture_case:
        first, *replacement = requests
        assert first["status"] == 200 and first["type"].startswith("text/event-stream")
        events = [json.loads(line[6:]) for line in first["sse"].splitlines() if line.startswith("data: {")]
        if lifecycle:
            assert events[-1]["error"]["code"] == "websocket_no_close_frame", first["sse"]
            assert all("choices" not in event for event in events)
            assert len(replacement) == 1 and '"content":"OK"' in replacement[0]["sse"]
            assert replacement[0]["zero"] == ["v=1; retries=0; initial-backoff-ms=37"]
            assert [s["post"] for s in sends] == [1, 2]
            assert len({s["id"] for s in sends}) == 2
        else:
            assert len(requests) == source_requests == 1, output
            assert not sends and not handshakes
            assert first["sse"].startswith(raw_prefix + (raw_usage if buffered else "") + raw_fields)
            assert "REPLACEMENT_SOURCE" not in first["sse"]
            assert "websocket_no_close_frame" not in first["sse"]
            assert events[-1]["error"] == {
                "type": "server_error",
                "code": "stream_incomplete",
                "message": "synthetic source terminal",
            }
        assert code == 0, output
        return

    if tool_case:
        first, *replacement = requests
        assert first["status"] == 200 and first["type"].startswith("text/event-stream")
        # The client may cancel after reading the terminal before Uvicorn
        # emits its empty final body event. Assert the actual SSE ordering.
        frames = [line[6:] for line in first["sse"].splitlines() if line.startswith("data: ")]
        assert frames[-1] == "[DONE]"
        error = json.loads(frames[-2])["error"]
        assert error["code"] == (
            limit_code if outcome == "connection_limit_same_attempt" else "websocket_no_close_frame"
        )
        assert all(choice.get("finish_reason") is None for raw in frames[:-2] for choice in json.loads(raw)["choices"])
        if complete_tool:
            assert error["completed_tools"] == [
                {"call_id": "call_joint", "item_type": "function_call", "name": "working_directory", "arguments": "{}"}
            ]
        elif not partial_tool:
            assert "completed_tools" in error and error["completed_tools"] is None
        if not partial_tool:
            assert replacement == []
            assert [s["post"] for s in sends] == [1]
        else:
            assert "completed_tools" not in error
            assert len(replacement) == 1 and '"content":"OK"' in replacement[0]["sse"]
            assert replacement[0]["zero"] == ["v=1; retries=0; initial-backoff-ms=37"]
            assert [s["post"] for s in sends] == [1, 2]
        assert code == 0, output
        assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
        assert sorted(await _reservation_statuses(key_id)) == (
            ["finalized", "released"] if partial_tool else ["released"]
        )
        return

    assert code == 0, output
    assert [r["zero"] for r in requests] == [
        ["v=1; retries=1; initial-backoff-ms=37"],
        ["v=1; retries=0; initial-backoff-ms=37"],
    ]
    assert [r["pre"] for r in requests] == [["v=1; retries=0; initial-backoff-ms=750"]] * 2
    assert [s["post"] for s in sends] == [1, 1, 2]
    assert all(s["frame"]["type"] == "response.create" for s in sends)
    assert sends[0]["frame"] == sends[1]["frame"]
    socket_ids = [item["id"] for item in sends]
    assert socket_ids == [item["id"] for item in handshakes] and len(set(socket_ids)) == 3
    assert len({item["account"] for item in handshakes}) == 1
    retirement = [event for event in timeline if event[:2] == ["retired-by-clb", socket_ids[1]]]
    assert len(retirement) == 1 and retirement[0][2] == 1000
    assert timeline.index(retirement[0]) < timeline.index(["send", socket_ids[2]])

    for index, record in enumerate(requests):
        assert record["status"] == 200 and record["type"].startswith("text/event-stream")
        assert record["ended"]
        assert markers[1 - index] not in record["sse"]
        payloads = [line[6:] for line in record["sse"].splitlines() if line.startswith("data: ")]
        objects = [json.loads(p) for p in payloads if p != "[DONE]"]
        content = [c["delta"]["content"] for obj in objects for c in obj.get("choices", []) if "content" in c["delta"]]
        errors = [obj["error"]["code"] for obj in objects if "error" in obj]
        if index == 0 or outcome == "exhausted":
            assert content == [markers[index]] and errors == [limit_code]
            assert objects[-1]["error"]["code"] == limit_code
        else:
            assert content == ["OK"] and not errors and payloads.count("[DONE]") == 1
            assert payloads[-1] == "[DONE]" and record["ended"]

    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    assert sorted(await _reservation_statuses(key_id)) == (
        ["finalized", "released"] if outcome == "success" else ["released", "released"]
    )
