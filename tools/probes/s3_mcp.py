"""Check installed stdio discovery and bundled UI without starting a model."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


def exchange(plugin, data, calls, *, ui=False):
    version = json.loads((plugin / "plugin.json").read_text(encoding="utf-8"))["version"]
    config = json.loads((plugin / "mcp_config.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["agy-codex"]
    args = [arg.replace("${PLUGIN_ROOT}", str(plugin)).replace("${PLUGIN_DATA}", str(data))
            for arg in server["args"]]
    env = {**os.environ, **server["env"]}
    for key in ("PYTHONPATH", "AGY_CODEX_PANEL_HTML"):
        env.pop(key, None)
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "agy-probe", "version": version},
            "protocolVersion": "2025-11-25",
            "capabilities": {"extensions": {"io.modelcontextprotocol/ui": {}}} if ui else {}}},
        {"method": "notifications/initialized"},
    ]
    for index, (method, params) in enumerate(calls, 2):
        messages.append({"id": index, "method": method, "params": params})
    payload = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages)
    run = subprocess.run([server["command"], *args], cwd=data, env=env, input=payload,
                         capture_output=True, encoding="utf-8", timeout=25)
    if run.returncode:
        raise RuntimeError(run.stderr[-1024:])
    replies = [json.loads(line) for line in run.stdout.splitlines()]
    if [r.get("id") for r in replies] != list(range(1, len(calls) + 2)):
        raise RuntimeError("Incomplete or unexpected MCP replies")
    for reply in replies:
        if "error" in reply or reply["result"].get("isError"):
            raise RuntimeError(str(reply.get("error") or reply["result"]["structuredContent"].get("error")))
    if replies[0]["result"]["serverInfo"]["version"] != version:
        raise RuntimeError("MCP and plugin versions differ")
    return [r["result"] for r in replies]


def probe(plugin):
    with tempfile.TemporaryDirectory() as temp:
        data = Path(temp)
        init, plain, resources = exchange(plugin, data, [("tools/list", {}), ("resources/list", {})])
        names = {t["name"] for t in plain["tools"]
                 if t.get("_meta", {}).get("ui", {}).get("visibility") != ["app"]}
        if names != {"codex_submit", "codex_inspect", "codex_control", "codex_respond", "codex_consult"}:
            raise RuntimeError("Unexpected standard tool set")
        uri = "ui://agy-codex/panel.html"
        entrypoints = []
        for tool in plain["tools"]:
            meta = tool.get("_meta") or {}
            if tool["name"] == "codex_inspect":
                if meta.get("ui", {}).get("resourceUri") != uri or meta.get("com.google.antigravity/ui", {}).get("entrypoints") != [
                        {"type": "aux_pane", "title": "AGY Codex", "hideFloatingComposer": True},
                        {"type": "global", "title": "AGY Codex"}]:
                    raise RuntimeError("Invalid entrypoints on codex_inspect")
                entrypoints.append(tool["name"])
            elif meta.get("com.google.antigravity/ui", {}).get("entrypoints"):
                raise RuntimeError(f"Duplicate entrypoints declared on {tool['name']}")
        if entrypoints != ["codex_inspect"]:
            raise RuntimeError("Expected single entrypoint tool codex_inspect")
        _, extended, page = exchange(plugin, data, [("tools/list", {}), ("resources/read", {"uri": uri})], ui=True)
        if {t["name"] for t in extended["tools"]} != names | {"panel_snapshot", "panel_action"}:
            raise RuntimeError("Unexpected app tool set")
        content = page["contents"][0]
        for resource in (resources["resources"][0], content):
            if (resource["uri"] != uri or resource["mimeType"] != "text/html;profile=mcp-app"
                    or resource["_meta"]["ui"]["prefersBorder"] is not False):
                raise RuntimeError("Incorrect MCP App resource declaration")
        html = (plugin / "skills/agy-codex/scripts/bridge/panel.html").read_bytes().decode("utf-8")
        if not html.strip() or content["text"] != html or content["uri"] != uri:
            raise RuntimeError("Installed panel differs from returned MCP resource")
        version = init["serverInfo"]["version"]
        return {"version": version, "tools": sorted(names), "panel": uri, "bytes": len(html.encode()),
                "app_only": ["panel_action", "panel_snapshot"], "entrypoints": ["aux_pane", "global"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", type=Path, required=True)
    print(json.dumps(probe(parser.parse_args().plugin.resolve())))
