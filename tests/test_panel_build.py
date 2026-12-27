"""Offline checks for the exact MCP App the bridge distributes."""
import base64
import hashlib
from html.parser import HTMLParser
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "tools/build_panel.py"
SRC = ROOT / "panel-src"
PANEL = ROOT / "skills/agy-codex/scripts/bridge/panel.html"
HOST = Path(__file__).with_name("panel_host.mjs")


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def attrs(self, name):
        return [attrs for tag, attrs in self.tags if tag == name]


class PanelBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = PANEL.read_text(encoding="utf-8")
        cls.doc = Document(cls.html)
        cls.script = cls.html.split('<script type="module">', 1)[1].split("</script>", 1)[0]
        cls.style = cls.html.split("<style>", 1)[1].split("</style>", 1)[0]

    def test_repeatable_build_matches_distributed_resource(self):
        build = runpy.run_path(str(BUILDER))["build"]
        data = build()
        self.assertLess(PANEL.stat().st_size, 350_000)
        self.assertTrue(data == build(), "Builder output changed between calls")
        self.assertTrue(data == self.html.encode("utf-8"), "Run python tools/build_panel.py")
        notice = (SRC / "vendor/LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", notice)
        self.assertIn("MIT License", notice)
        self.assertTrue(notice in self.html)
        sdk = (SRC / "vendor/app-with-deps.js").read_text(encoding="utf-8").encode("utf-8")
        self.assertEqual(hashlib.sha256(sdk).hexdigest(),
                         "be6f5bafeff83ef89d8722df37714f462e87704cd9ed9ea01e9cb289ae40b3f2")

    def test_csp_allows_only_bundled_code(self):
        def source_hash(text):
            return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"

        self.assertEqual(self.doc.attrs("script"), [{"type": "module"}])
        self.assertEqual(self.doc.attrs("style"), [{}])
        policies = [attrs["content"] for attrs in self.doc.attrs("meta")
                    if attrs.get("http-equiv", "").lower() == "content-security-policy"]
        self.assertEqual(policies, [
            f"default-src 'none'; script-src {source_hash(self.script)}; style-src {source_hash(self.style)}; "
            "img-src data: blob:; base-uri 'none'; form-action 'none'"
        ])
        self.assertLess(self.html.index("Content-Security-Policy"), self.html.index("<style>"))
        # URLs in the verbatim license and JSON Schema identifiers are inert.
        for tag, attrs in self.doc.tags:
            self.assertNotIn(tag, {"base", "link", "iframe", "embed", "object", "form"})
            for key in attrs:
                self.assertNotIn(key, {"src", "srcset", "href", "action", "style", "xlink:href"})
                self.assertFalse(key.startswith("on"))
        self.assertNotRegex(self.style, r"(?i)@import|url\s*\(")
        forbidden = r"\b(?:fetch|eval|import|new Function|WebSocket|XMLHttpRequest)\s*\("
        self.assertIsNone(re.search(forbidden, self.script))
        self.assertNotIn("export{", self.script)

    def test_history_starts_collapsed_and_has_bounded_output(self):
        history, = [attrs for attrs in self.doc.attrs("details") if attrs.get("id") == "history"]
        self.assertNotIn("open", history)
        self.assertRegex(self.style, r"#historyText[^{]*\{[^}]*max-height:[^}]*overflow: auto")

    def test_host_callbacks_registered_before_connect(self):
        source = (SRC / "panel.js").read_text(encoding="utf-8")
        self.assertTrue(self.script.endswith(source))
        self.assertNotRegex(source, r"postMessage|innerHTML|outerHTML|insertAdjacentHTML|https?://")
        for name in ("ontoolinput", "ontoolresult", "ontoolcancelled", "onhostcontextchanged"):
            self.assertLess(source.index("app." + name + " ="), source.index("await app.connect()"))

    def test_node_module_and_sdk_handshake(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "The panel handshake test requires Node.js")
        for mode in ("syntax", "aux_pane", "global"):
            with self.subTest(mode=mode):
                args = (["--input-type=module", "--check", "-"] if mode == "syntax" else
                        ["--disallow-code-generation-from-strings", str(HOST), str(PANEL), mode])
                process = subprocess.run([node, *args], timeout=15, capture_output=True,
                                         input=self.script.encode() if mode == "syntax" else None)
                error = process.stderr.decode("utf-8", "replace")
                self.assertEqual(process.returncode, 0, "\n".join(line[:200] for line in error.splitlines()[-30:]))
                if mode != "syntax":
                    self.assertIn("ui/initialize OK " + mode, process.stdout.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
