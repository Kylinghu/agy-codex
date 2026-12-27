"""Build the offline MCP App with Python 3.10+ and the checked-in SDK."""
import argparse
import base64
import hashlib
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "panel-src"
OUTPUT = ROOT / "skills/agy-codex/scripts/bridge/panel.html"
BINDINGS = ("App", "applyDocumentTheme", "applyHostStyleVariables", "McpUiOpenLinkResultSchema")


def read(name):
    # Universal newlines also keep the CSP digest stable on CRLF checkouts.
    return (SOURCE / name).read_text(encoding="utf-8")


def bundle_sdk():
    body, marker, exports = read("vendor/app-with-deps.js").rpartition("export{")
    if not marker or not exports.rstrip().endswith("};"):
        raise ValueError("Expected a trailing named export list in ext-apps")
    aliases = {}
    for item in exports.rstrip()[:-2].split(","):
        local, public = item.strip().split(" as ")
        if not re.fullmatch(r"[$\w]+", local):
            raise ValueError("Unexpected SDK binding")
        aliases[public] = local

    # The bundled Zod probes for eval even when forbidden. Select its normal
    # non-JIT path without generating a CSP violation at startup.
    probe = 'try{return new Function(""),!0}catch(Q){return!1}'
    if body.count(probe) != 1:
        raise ValueError("Recheck the SDK CSP probe before changing vendor versions")
    body = body.replace(probe, "return!1")
    members = ", ".join(f"{name}: {aliases[name]}" for name in BINDINGS)
    return ("const { " + ", ".join(BINDINGS) + " } = (() => {\n" +
            body + "\nreturn { " + members + " };\n})();\n")


def digest(text):
    return base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def build():
    script = bundle_sdk() + read("panel.js")
    style = read("panel.css")
    notice = read("vendor/LICENSE")
    if "</script" in script.lower() or "</style" in style.lower() or "-->" in notice:
        raise ValueError("Unexpected closing delimiter in embedded source")
    parts = {"SCRIPT": script, "STYLE": style, "LICENSE": notice,
             "SCRIPT_HASH": digest(script), "STYLE_HASH": digest(style)}
    html = re.sub(r"@@([A-Z_]+)@@", lambda m: parts[m[1]], read("template.html"))
    data = html.encode("utf-8")
    if len(data) >= 350_000:
        raise ValueError("Panel exceeds 350 KB budget")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="check the committed HTML without writing")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    data = build()
    if args.check:
        if not args.output.is_file() or args.output.read_bytes().replace(b"\r\n", b"\n") != data:
            parser.error("Stale panel. Run python tools/build_panel.py")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(data)
    print(f"{args.output} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
