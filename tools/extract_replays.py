"""Extract anonymous RPC projections from eight explicitly supplied Run directories.

Supply --rest, --next, --wave-a, --wave-b, --wave-c, --vision-1, --vision-2,
--vision-3 in any order. Only run.json and rpc.jsonl in each directory are read.
"""
import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path, PureWindowsPath


CASES = ("rest", "next", "wave-a", "wave-b", "wave-c", "vision-1", "vision-2", "vision-3")
TOKEN_FIELDS = ("inputTokens", "cachedInputTokens", "outputTokens",
                "reasoningOutputTokens", "totalTokens", "cacheWriteInputTokens")
OUTPUT = "item/commandExecution/outputDelta"
ITEMS = {"commandExecution", "fileChange", "collabAgentToolCall", "agentMessage"}


def error_code(error):
    # Structured Codex errors can contain arbitrary details and server text.
    if error["codexErrorInfo"] != "usageLimitExceeded":
        raise ValueError("Unexpected error type in the historical traces")
    return {"codexErrorInfo": "usageLimitExceeded"}


def aliases(prefix):
    names = {}

    def lookup(value):
        return names.setdefault(value, f"{prefix}{len(names) + 1}")

    return lookup


def extract(directory, target, thread, turn):
    run = json.loads((directory / "run.json").read_bytes())
    root = PureWindowsPath(run["cwd"])
    file_id, item_id, command = aliases("f"), aliases("i"), aliases("cmd-")
    model = aliases("m")

    def anonymous_path(value):
        path = PureWindowsPath(value)
        if path.is_absolute():
            path = path.relative_to(root)
        return (".tmp/" if path.parts[0] == ".tmp" else "") + file_id(path)

    def project_item(item):
        kind = item["type"]
        result = {"type": kind, "id": item_id(item["id"])}
        if kind == "agentMessage":
            return dict(result, phase=item["phase"], text="[message]")
        result["status"] = item["status"]
        if kind == "commandExecution":
            result.update(command=command(item["command"]), exitCode=item["exitCode"],
                          durationMs=item["durationMs"],
                          aggregatedOutput="[output]" if item["aggregatedOutput"] else None)
            for key in ("startedAtMs", "completedAtMs"):
                result[key] = item[key] - start if item[key] is not None else None
        elif kind == "fileChange":
            result["changes"] = [{"path": anonymous_path(c["path"]),
                                  "kind": {"type": c["kind"]["type"]}}
                                 for c in item["changes"]]
        elif kind == "collabAgentToolCall":
            result.update(tool=item["tool"], senderThreadId=thread(item["senderThreadId"]),
                          receiverThreadIds=[thread(t) for t in item["receiverThreadIds"]],
                          agentsStates={thread(t): {"status": state["status"]}
                                        for t, state in item["agentsStates"].items()})
            if item.get("model"):
                result["model"] = model(item["model"])
            if item.get("reasoningEffort"):
                result["reasoningEffort"] = item["reasoningEffort"]
        return result

    def project(method, params):
        if method == "thread/started":
            return {"thread": {"id": thread(params["thread"]["id"])}}
        result = {}
        if params.get("threadId"):
            result["threadId"] = thread(params["threadId"])
        if params.get("turnId"):
            result["turnId"] = turn(params["turnId"])
        if method in ("item/started", "item/completed"):
            item = params["item"]
            if item["type"] in ITEMS:
                result["item"] = project_item(item)
            elif item["type"] == "userMessage" and any(
                x.get("text", "").startswith("Time budget notice") for x in item["content"]
            ):
                result["item"] = {"type": "userMessage", "id": item_id(item["id"]),
                                  "content": [{"type": "text", "text": "[budget notice]"}]}
            else:
                return None
        elif method in ("turn/started", "turn/completed"):
            data = params["turn"]
            result["turn"] = {"id": turn(data["id"]), "status": data["status"]}
            if data["error"]:
                result["turn"]["error"] = error_code(data["error"])
        elif method == "thread/tokenUsage/updated":
            usage = params["tokenUsage"]
            result["tokenUsage"] = {"modelContextWindow": usage["modelContextWindow"]}
            for field in ("last", "total"):
                result["tokenUsage"][field] = {k: usage[field][k] for k in TOKEN_FIELDS}
        elif method == "thread/status/changed":
            result["status"] = {"type": params["status"]["type"]}
        elif method == "error":
            result.update(willRetry=params["willRetry"], error=error_code(params["error"]))
        elif method == "turn/diff/updated":
            result["diff"] = "[diff]"
        elif method == OUTPUT:
            result.update(itemId=item_id(params["itemId"]), delta="[chunk]")
        else:
            return None
        return result

    sizes, counts = Counter(), Counter()
    digest = hashlib.sha256()
    events, last_chunk = {}, {}
    primary = thread(run["thread_id"])
    with (directory / "rpc.jsonl").open("rb") as rpc:
        for index, raw in enumerate(rpc):
            digest.update(raw)
            event = json.loads(raw)
            method = event["method"]
            sizes[method] += len(raw)  # Includes the original line ending.
            counts[method] += 1
            if index == 0:
                start = event["emittedAtMs"]
            params = project(method, event["params"])
            if params is None:
                continue
            if method == OUTPUT:
                # Retain the last chunk's position and identity, never its content.
                key = params["threadId"], params["itemId"]
                if key in last_chunk:
                    del events[last_chunk[key]]
                last_chunk[key] = index
            events[index] = {"method": method, "params": params,
                             "emittedAtMs": event["emittedAtMs"] - start}

    with target.open("wb") as out, gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0) as stream:
        for event in events.values():
            stream.write(json.dumps(event, separators=(",", ":")).encode("ascii") + b"\n")
    return {
        "sha256": digest.hexdigest(),
        "raw": {m: {"count": counts[m], "bytes": size} for m, size in sorted(sizes.items())},
        "retained": len(events),
        "primary_thread_id": primary,
        "primary_usage": {k: run["usage"][k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")},
        "status": run["status"],
        "soft_brake_accepted": run["soft_brake_accepted"],
        "workspace_delta_files": [anonymous_path(path) for path in run["workspace_delta_files"]],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in CASES:
        parser.add_argument("--" + name, dest=name, type=Path, required=True, metavar="RUN_DIR")
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "tests/fixtures")
    args = vars(parser.parse_args())
    out = args["out"]
    out.mkdir(parents=True, exist_ok=True)
    # Share aliases across the resumed product discussion, including its old Turn notifications.
    thread, turn = aliases("t"), aliases("v")
    manifest = {name: extract(args[name], out / f"{name}.jsonl.gz", thread, turn) for name in CASES}
    (out / "replays.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="ascii", newline="\n")


if __name__ == "__main__":
    main()
