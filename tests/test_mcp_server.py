"""Offline MCP protocol, panel policy and cross-session Run tests."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from support import FAKE_APP, OfflineCase, SCRIPTS
from bridge import ipc, manager, mcp_server as mcp, views


SERVER = SCRIPTS / "bridge" / "mcp_server.py"
URI = "ui://agy-codex/panel.html"
INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}


def rpc(method, params=None, rid=1):
    frame = {"jsonrpc": "2.0", "method": method, "params": {} if params is None else params}
    if rid is not None:
        frame["id"] = rid
    return frame


def call(name, rid=2, **arguments):
    return rpc("tools/call", {"name": name, "arguments": arguments}, rid)


def wire(message):
    return json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"


def session(cwd, *messages, data_dir=None, **env):
    command = [sys.executable, "-B", str(SERVER)]
    if data_dir is not None:
        command += ["--data-dir", str(data_dir)]
    requests = [rpc("initialize", INIT, 0), rpc("notifications/initialized", rid=None), *messages]
    done = subprocess.run(command, cwd=cwd, env={**os.environ, **env}, input=b"".join(map(wire, requests)),
                          capture_output=True, timeout=30)
    if done.returncode or done.stderr:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    responses = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in responses] == [r["id"] for r in requests if "id" in r], responses
    return responses


class McpProtocolTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.server = mcp.Server(self.state_root)
        self.server.handle(rpc("initialize", INIT))
        self.server.handle(rpc("notifications/initialized", rid=None))

    def test_stdio_discovery_without_extension_capabilities(self):
        init, pong, listing, resources, templates = session(
            self.tmp, rpc("ping", rid="ping"), rpc("tools/list", rid=2), rpc("resources/list", rid=3),
            rpc("resources/templates/list", rid=4))
        self.assertEqual(init["result"]["protocolVersion"], INIT["protocolVersion"])
        self.assertEqual(init["result"]["serverInfo"]["name"], "agy-codex")
        self.assertTrue({"tools", "resources"} <= init["result"]["capabilities"].keys())
        self.assertEqual(pong["result"], {})
        items = listing["result"]["tools"]
        tools = {t["name"]: t for t in items}
        self.assertEqual(len(items), 7)
        self.assertEqual(set(tools), {"codex_submit", "codex_inspect", "codex_control", "codex_respond",
                                      "codex_consult", "panel_snapshot", "panel_action"})
        for tool in items:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
        meta = tools["codex_inspect"]["_meta"]
        self.assertEqual(meta["ui"]["resourceUri"], URI)
        self.assertEqual(meta["com.google.antigravity/ui"]["entrypoints"], [
            {"type": "aux_pane", "title": "AGY Codex", "hideFloatingComposer": True},
            {"type": "global", "title": "AGY Codex"}])
        self.assertEqual(tools["codex_inspect"]["inputSchema"]["required"], [])
        self.assertNotIn("_meta", tools["codex_submit"])
        for name in ("panel_snapshot", "panel_action"):
            self.assertEqual(tools[name]["_meta"]["ui"]["visibility"], ["app"])
        fields = tools["codex_submit"]["inputSchema"]["properties"]
        self.assertEqual(fields["blind_review"]["type"], "boolean")
        self.assertEqual(fields["enable_host_actions"]["type"], "boolean")
        self.assertEqual(set(fields["sandbox"]["enum"]), {"read-only", "workspace-write", "danger-full-access"})
        self.assertEqual(set(tools["codex_consult"]["inputSchema"]["properties"]),
                         {"run_id", "question", "effort", "allow_in_progress"})
        resource, = resources["result"]["resources"]
        self.assertEqual(resource["uri"], URI)
        self.assertEqual(resource["mimeType"], "text/html;profile=mcp-app")
        self.assertIs(resource["_meta"]["ui"]["prefersBorder"], False)
        self.assertEqual(templates["result"]["resourceTemplates"], [])
        self.assertFalse((self.state_root / "manager.json").exists())

    def test_stdio_content_length_is_utf8_bytes_and_notifications_are_silent(self):
        def framed(frame):
            body = wire(frame).rstrip(b"\n")
            return b"Content-Length: %d\r\nContent-Type: application/json\r\n\r\n" % len(body) + body

        frames = [rpc("initialize", dict(INIT, protocolVersion="unknown"), "握手"),
                  rpc("notifications/initialized", rid=None), rpc("ping", rid=0)]
        done = subprocess.run([sys.executable, "-B", str(SERVER)], cwd=self.tmp,
                              input=b"".join(map(framed, frames)), capture_output=True, timeout=10, check=True)
        stream = io.BytesIO(done.stdout)
        for rid in ("握手", 0):
            header = stream.readline()
            self.assertTrue(header.startswith(b"Content-Length: "))
            self.assertEqual(stream.readline(), b"\r\n")
            response = json.loads(stream.read(int(header.split(b":")[1])))
            self.assertEqual(response["id"], rid)
            if rid == "握手":
                self.assertEqual(response["result"]["protocolVersion"], mcp.PROTOCOLS[0])
        self.assertEqual(stream.read(), b"")

    def test_packaged_panel_and_extended_client_get_the_same_seven_tools(self):
        requests = [rpc("initialize", dict(INIT, capabilities={"extensions": {"io.modelcontextprotocol/ui": {}}})),
                    rpc("notifications/initialized", rid=None), rpc("tools/list", rid=2),
                    rpc("resources/read", {"uri": URI}, 3)]
        output = io.BytesIO()
        with mock.patch.dict(os.environ, AGY_CODEX_PANEL_HTML=""):
            mcp.serve(self.state_root, io.BytesIO(b"".join(map(wire, requests))), output)
        _, tools, page = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
        self.assertEqual(tools, self.server.handle(rpc("tools/list"))["result"])
        self.assertEqual(page["contents"][0]["text"].encode(), SERVER.with_name("panel.html").read_bytes())

    def test_resource_override_only_serves_registered_uri_and_limits_raw_bytes(self):
        panel = self.tmp / "面板.html"
        html = "<!doctype html><p>工程状态</p>"
        panel.write_bytes(html.encode())
        _, result, invalid = session(self.tmp, rpc("resources/read", {"uri": URI}),
                                     rpc("resources/read", {"uri": panel.as_uri()}, 3),
                                     AGY_CODEX_PANEL_HTML=str(panel))
        item, = result["result"]["contents"]
        self.assertEqual(item["uri"], URI)
        self.assertEqual(item["mimeType"], "text/html;profile=mcp-app")
        self.assertIs(item["_meta"]["ui"]["prefersBorder"], False)
        self.assertEqual(item["text"], html)
        self.assertIn("error", invalid)
        with mock.patch.dict(os.environ, AGY_CODEX_PANEL_HTML=str(panel)):
            request = rpc("resources/read", {"uri": URI})
            panel.write_bytes("图".encode() * (10 * 1024 * 1024 // 3) + b"!")
            self.assertIn("result", self.server.handle(request))
            with panel.open("ab") as stream:
                stream.write(b"!")
            self.assertIn("error", self.server.handle(request))

    def test_parse_protocol_and_tool_errors_are_distinct_and_recoverable(self):
        incoming = [[], rpc("tools/list"), rpc("initialize", INIT), rpc("notifications/initialized", rid=None),
                    call("codex_submit", rid=None, prompt="never run"), rpc("bad-method"), rpc("tools/call", []),
                    call("stop_if_idle"), call("codex_inspect"), call("codex_inspect"), rpc("ping", rid="ok")]
        output = io.BytesIO()
        with mock.patch.object(manager, "request", side_effect=[ValueError("missing Run"), OSError("offline")]) as send:
            mcp.serve(self.state_root, io.BytesIO(b"{\n" + b"".join(map(wire, incoming))), output)
        self.assertEqual(send.call_count, 2)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r.get("error", {}).get("code") for r in replies[:7]],
                         [-32700, -32600, -32002, None, -32601, -32602, -32602])
        for reply, message in zip(replies[7:9], ("missing Run", "offline")):
            self.assertTrue(reply["result"]["isError"])
            self.assertIn(message, reply["result"]["content"][0]["text"])
        self.assertEqual(replies[-1], {"jsonrpc": "2.0", "id": "ok", "result": {}})

    def test_invalid_utf8_surrogates_and_non_json_numbers_do_not_break_stdio(self):
        malformed = (b'\xff\n' + b'{"jsonrpc":"2.0","method":"ping","id":"\\ud800"}\n'
                     + b'{"jsonrpc":"2.0","method":"ping","id":NaN}\n')
        output = io.BytesIO()
        mcp.serve(self.state_root, io.BytesIO(malformed + wire(rpc("ping"))), output)
        errors = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([r["error"]["code"] for r in errors[:-1]], [-32700] * 3)
        self.assertEqual(errors[-1]["result"], {})

    def test_model_summary_preserves_handles_without_copying_the_panel(self):
        pending = {"name": "host_capture_ui", "request_id": "q", "status": "pending",
                   "arguments": {"target": "private detail"}}
        data = {"runs": [{"run_id": "r"}], "selected": {"run_id": "r", "status": "running",
                "revision": 11, "tail": ["private logs"], "last_message": "界面\n" * 8000, "requests": [pending]}}
        result = mcp.tool_result(data)
        self.assertEqual(result["structuredContent"], data)
        text = result["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), 4096)
        self.assertNotIn("private", text)
        summary = json.loads(text)
        self.assertEqual(summary["requests"][0]["request_id"], "q")
        self.assertEqual(summary["revision"], 11)
        self.assertIn("界面", summary["last_message"])

    def test_resource_summary_precedes_history_and_distinguishes_spawn_effort(self):
        row = {"run_id": "r", "usage": {"observed_total": {"input_tokens": 143828191,
               "cached_input_tokens": 140000000, "output_tokens": 400000},
               "descendant_threads": {"input_tokens": 93060863}},
               "progress": {"context": {"estimated_utilization": .685}},
               "quota": {"primary_used_percent": 82, "primary_observed_at": 970,
                         "secondary_used_percent": 0, "observed_at": 990},
               "subagent_effort": "persistent", "max_subagents": 6,
               "provenance": {"subagent_effort": "explicit", "max_subagents": "profile", "model": "native"},
               "spawn_efforts": {"high": 6}, "last_message": "报告" * 5000}
        row = views.detail(dict(row, status="running", cwd=str(self.tmp), isolation_mode="test",
                                text=row["last_message"]))
        with mock.patch.object(mcp.time, "time", return_value=1000):
            text = mcp.tool_result({"selected": row, "runs": [{"run_id": "界" * 150}] * 10})["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), 4096)
        result = json.loads(text)
        self.assertNotIn("run_ids", result)
        self.assertIn("报告", result["last_message"])
        self.assertEqual(result["usage"], {"input_m": 143.8282, "cached_m": 140, "output_m": .4,
                                           "subagent_input_m": 93.0609})
        self.assertEqual(result["context"], {"context_pct": 68.5})
        self.assertEqual(result["quota"], {"quota_used_pct": 82, "quota_age_s": 30,
                                           "secondary_used_pct": 0, "secondary_age_s": 10})
        for key in ("subagent_effort", "max_subagents", "spawn_efforts"):
            self.assertEqual(result[key], row[key])
        self.assertEqual(result["provenance"], {"subagent_effort": "explicit", "max_subagents": "profile"})
        self.assertEqual(mcp._summary(dict(row, quota_applies=False))["quota"], {"quota_applies": False})

    def test_result_limit_includes_escaping_and_multibyte_text(self):
        large = '中"\\\n' * 130000
        for value in ({"runs": [], "selected": {"run_id": "r", "revision": 5, "tail": [large]}},
                      {"run_id": "r", "text": large}, ValueError(large)):
            with mock.patch.object(manager, "request", side_effect=[value]):
                result = self.server.handle(call("codex_inspect"))["result"]
            self.assertLess(len(wire(result)), 1024 * 1024)
            data = result["structuredContent"]
            self.assertTrue(data["truncated"])
            self.assertLessEqual(len(result["content"][0]["text"].encode()), 4096)
            if not result["isError"]:
                self.assertEqual(data.get("selected", data)["run_id"], "r")

    def test_dispatch_and_workspace_selection(self):
        with mock.patch.object(manager, "request", return_value={}) as send:
            for name, args, method in (
                ("codex_submit", {}, "inspect"), ("panel_snapshot", {"run_id": "r"}, "inspect"),
                ("codex_submit", {"prompt": "任务", "enable_host_actions": True}, "submit"),
                ("codex_submit", {"resume": "r"}, "submit"), ("codex_submit", {"fork_from": "r"}, "submit"),
                ("codex_submit", {"handoff_from": "r"}, "submit"),
                ("codex_submit", {"blind_review": True, "review_of": "r", "review_diff": "差异"}, "submit"),
                ("codex_consult", {"run_id": "r", "question": "?", "effort": "low", "allow_in_progress": True},
                 "consult"),
                ("codex_respond", {"run_id": "r", "request_id": "q", "status": "declined"}, "respond"),
                ("codex_control", {"run_id": "r", "action": "compact"}, "control"),
                ("codex_control", {"run_id": "r", "action": "reconcile"}, "control"),
                ("panel_action", {"action": "refresh"}, "inspect"),
                ("panel_action", {"action": "refresh", "run_id": "r"}, "inspect"),
                ("panel_action", {"action": "steer", "run_id": "r", "text": "更新", "images": ["图.png"]},
                 "control"),
            ):
                with self.subTest(name=name, args=args):
                    send.reset_mock()
                    self.assertFalse(self.server.handle(call(name, **args))["result"]["isError"])
                    expected = dict(args)
                    if "prompt" in args:
                        expected["cwd"] = str(Path.cwd().resolve())
                    if method == "inspect":
                        expected.pop("action", None)
                    send.assert_called_once_with(self.state_root, method, expected)

    def test_invalid_and_privileged_arguments_never_reach_manager(self):
        with mock.patch.object(manager, "request") as send:
            for request in (call("codex_submit", prompt="x", sandbox="danger-full-access"),
                            call("codex_submit", blind_review="true"), call("codex_submit", enable_host_actions=1),
                            call("codex_submit", timeout=True), call("codex_submit", images=[{}]),
                            call("codex_respond", run_id="r", request_id="q", status="completed"),
                            call("codex_control", run_id="r", action="reconcile", text=""),
                            call("codex_control", run_id="r", action="reconcile", images=[]),
                            call("codex_control", action="reconcile"),
                            call("codex_control", action="kill"), call("panel_action", action="kill"),
                            call("panel_action", action="compact", run_id="r"),
                            call("panel_action", action="submit", prompt="x"),
                            call("panel_action", action="refresh", text="x"),
                            call("panel_action", action="queue", run_id="r", text="update", images=["x"]),
                            call("panel_action", action="steer", run_id="r", status="fulfilled"),
                            call("panel_action", action="respond", run_id="r", request_id="q",
                                 status="fulfilled", name_override="host_request_decision")):
                self.assertTrue(self.server.handle(request)["result"]["isError"], request)
            send.assert_not_called()
        cfg_path = Path(os.environ["AGY_CODEX_CONFIG"])
        cfg_path.write_text(json.dumps({"sandbox": "danger-full-access", "network": "enabled"}), encoding="utf-8")
        with mock.patch.object(manager, "request", return_value={}) as send:
            res = self.server.handle(call("codex_submit", prompt="x", sandbox="danger-full-access"))["result"]
            self.assertFalse(res["isError"])
            send.assert_called_once()
        cfg_path.unlink()

    def test_panel_answers_only_existing_pending_requests_on_requested_run(self):
        args = {"run_id": "r", "request_id": "q", "result": "回复"}
        for name in ("host_prepare_dependencies", "host_capture_ui", "host_run_validation",
                     "host_git_operation", "host_request_decision"):
            row = {"name": name, "request_id": "q", "status": "pending"}
            selected = {"run_id": "r", "requests": [row]}
            for status in ("declined", "fulfilled"):
                with mock.patch.object(manager, "request", side_effect=[{"selected": selected}, {}]) as send:
                    reply = self.server.handle(call("panel_action", action="respond", status=status, **args))
                    self.assertFalse(reply["result"]["isError"], reply)
                    self.assertEqual(send.call_args_list, [
                        mock.call(self.state_root, "inspect", {"run_id": "r"}),
                        mock.call(self.state_root, "respond", dict(args, status=status))])
        for bad in (None, dict(selected, run_id="other"), dict(selected, requests=[dict(row, name="shell")]),
                    dict(selected, requests=[dict(row, request_id="unknown")]),
                    dict(selected, requests=[dict(row, status="fulfilled")])):
            with mock.patch.object(manager, "request", return_value={"selected": bad}) as send:
                reply = self.server.handle(call("panel_action", action="respond", status="fulfilled", **args))
                self.assertTrue(reply["result"]["isError"])
                send.assert_called_once_with(self.state_root, "inspect", {"run_id": "r"})


class McpEndToEndTests(OfflineCase):
    def test_disconnect_respond_reconnect_consult_and_compact(self):
        # Keep the real IPC endpoint in this test process so the only detached
        # child is the Run Owner. Capture its process handle for deterministic cleanup.
        cwd = self.make_nongit()
        host = manager.Manager(self.state_root, launcher=[sys.executable, "-B", str(FAKE_APP)])
        self.mode(host_calls=[{"tool": "host_run_validation",
                               "arguments": {"workspace": str(cwd), "suite": "offline"}}],
                  final_text="验证完成")
        owners = {}
        detach = ipc.detach

        def start_owner(script, root, run_id):
            child = detach(script, root, run_id)
            owners[run_id] = child
            return child

        def invoke(folder, name, **args):
            _, reply = session(folder, call(name, **args), data_dir=self.state_root,
                               AGY_CODEX_STATE_DIR=str(self.tmp / "not-used"), AGY_CODEX_EXE=sys.executable)
            result = reply["result"]
            self.assertFalse(result["isError"], result["content"])
            return result["structuredContent"]

        with ipc.Server(self.state_root / "manager.json", host.dispatch).running(), \
                mock.patch.object(ipc, "detach", start_owner), \
                mock.patch.dict(os.environ, AGY_CODEX_ACTION_TIMEOUT="20"):
            try:
                _, empty = session(cwd, call("codex_submit"))
                self.assertEqual(empty["result"]["structuredContent"], {"runs": [], "selected": None})
                receipt = invoke(cwd, "codex_submit", prompt="验证任务", enable_host_actions=True)
                rid = receipt["run_id"]
                event = host.wait(rid, timeout=15)
                self.assertEqual(event["event"], "escalation", host.inspect(rid))
                selected = invoke(self.tmp, "panel_snapshot", run_id=rid)["selected"]
                self.assertEqual(Path(selected["workspace"]), cwd)
                question, = selected["requests"]
                self.assertEqual(question["name"], "host_run_validation")
                answer = invoke(self.tmp, "panel_action", run_id=rid, action="respond",
                                request_id=question["request_id"], status="fulfilled", result="通过")
                self.assertEqual(answer["status"], "fulfilled")
                self.assertEqual(host.wait(rid, after=event["revision"], notify_on=["done"], timeout=15)["event"],
                                 "done")
                self.assertEqual(owners[rid].wait(timeout=10), 0)
                final = invoke(self.tmp, "codex_inspect", run_id=rid)["selected"]
                self.assertEqual(final["status"], "completed", final)
                self.assertIn("验证完成", final["last_message"])
                self.assertGreater(final["revision"], event["revision"])
                answer = invoke(self.tmp, "codex_consult", run_id=rid, question="结果？", effort="low")
                self.assertEqual(answer["text"], "Fixture consultation")
                compact = invoke(self.tmp, "codex_control", run_id=rid, action="compact")
                self.assertEqual(compact["status"], "completed")
                self.assertEqual(len(self.calls("turn/start")), 1)
                self.mode(final_text="复审完成")
                review = invoke(self.tmp, "codex_submit", blind_review=True, review_of=rid, review_diff="冻结的差异")
                review_id = review["run_id"]
                self.assertEqual(Path(review["workspace"]), cwd)
                self.assertEqual(host.wait(review_id, timeout=15)["run_status"], "completed", host.inspect(review_id))
                self.assertEqual(owners[review_id].wait(timeout=10), 0)
                reviewed = invoke(self.tmp, "panel_action", action="refresh", run_id=review_id)["selected"]
                self.assertTrue(reviewed["blind_review"])
                self.assertEqual(reviewed["review_of"], rid)
                self.assertFalse((self.tmp / "not-used").exists())
            finally:
                for run_id, child in owners.items():
                    if child.poll() is None:
                        with contextlib.suppress(ValueError, OSError):
                            host.dispatch("control", {"run_id": run_id, "action": "kill"})
                    child.wait(timeout=15)
