import ast
import getpass
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from claude_mcp_config import normalize_claude_mcp_server
from openrouter_4o import MODEL, is_4o
from openrouter_cache import merge_custom_headers


class ClaudeMcpTransportTests(unittest.TestCase):
    def test_legacy_urls_get_transport_from_path_not_query(self):
        cases = [
            ("http://localhost:8001/mcp/token/sse", "sse"),
            ("http://localhost:8001/mcp/token/sse/?auth=secret", "sse"),
            ("https://read.example/mcp", "http"),
            ("https://read.example/mcp?token=/sse", "http"),
        ]
        for url, transport in cases:
            with self.subTest(url=url):
                source = {"url": url, "headers": {"Authorization": "Bearer test"}}
                result = normalize_claude_mcp_server(source)
                self.assertEqual(result, {**source, "type": transport})
                self.assertNotIn("type", source)
                self.assertEqual(normalize_claude_mcp_server(result), result)

    def test_explicit_transport_and_stdio_are_preserved(self):
        for source in [
            {"type": "sse", "url": "https://example/events"},
            {"type": "http", "url": "https://example/sse"},
            {"type": "stdio", "command": "node", "args": ["server.js"]},
            {"command": "node", "args": ["server.js"], "env": {"TOKEN": "test"}},
        ]:
            with self.subTest(source=source):
                self.assertEqual(normalize_claude_mcp_server(source), source)


class OpenRouterMcpProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = {"mcpServers": {
            "claude_ai_Erik_tools": {"url": "http://localhost:8001/mcp/test/sse"},
            "claude_ai_coreading": {"url": "https://old.example/mcp"},
            "stock-scanner": {"url": "http://localhost:8090/sse"},
        }, "permissions": {"allow": ["Read", "mcp__stock-scanner"]}}
        self.local = {"mcpServers": {"claude_ai_coreading": {
            "url": "https://read.example/mcp",
            "headers": {"Authorization": "Bearer test-only"},
        }}}
        gateway = Path(__file__).resolve().parents[1] / "cc_ws_gateway.py"
        tree = ast.parse(gateway.read_text(encoding="utf-8"))
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                        and n.name == "_ensure_openrouter_runtime_config")
        self.scope = {
            "Path": Path, "os": os, "json": json, "getpass": getpass,
            "log": Mock(), "CC_USER": getpass.getuser(),
            "_openrouter_api_key": lambda: "test-only-key",
            "_openrouter_proxy_secret": lambda: "test-only-proxy",
            "read_claude_settings": lambda: self.project,
            "read_claude_local_settings": lambda: self.local,
            "normalize_claude_mcp_server": normalize_claude_mcp_server,
            "merge_custom_headers": merge_custom_headers, "is_4o": is_4o,
            "OPENROUTER_CONFIG_DIR": self.root,
            "OPENROUTER_MCP_CONFIG_PATH": self.root / "mcp.json",
            "OPENROUTER_CACHE_CONFIG": SimpleNamespace(
                proxy_base_url="http://localhost:8081/openrouter", session_id="test"),
            "OPENROUTER_4O_MODEL": MODEL,
            "OPENROUTER_CLAUDE_MODEL": "anthropic/claude-opus-4.6",
            "DENY_TOOLS": ["ToolSearch"], "SHARED_DENY_TOOLS": [],
        }
        exec(compile(ast.Module(body=[function], type_ignores=[]),
                     str(gateway), "exec"), self.scope)

    def write_profile(self, model, allowlist):
        with patch.dict(os.environ, {"OPENROUTER_MCP_SERVERS": allowlist}):
            settings_path = self.scope["_ensure_openrouter_runtime_config"](model=model)
        settings = json.loads(settings_path.read_text())
        mcp = json.loads((self.root / "mcp.json").read_text())
        self.assertEqual(settings["mcpServers"], mcp["mcpServers"])
        self.assertEqual(settings_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / "mcp.json").stat().st_mode & 0o777, 0o600)
        return settings

    def test_both_or_models_write_usable_transports_and_preserve_local_auth(self):
        for model in (MODEL, "anthropic/claude-opus-4.6"):
            with self.subTest(model=model):
                settings = self.write_profile(
                    model, "claude_ai_Erik_tools,claude_ai_coreading")
                servers = settings["mcpServers"]
                self.assertEqual(set(servers), {
                    "claude_ai_Erik_tools", "claude_ai_coreading"})
                self.assertEqual(servers["claude_ai_Erik_tools"]["type"], "sse")
                self.assertEqual(servers["claude_ai_coreading"], {
                    **self.local["mcpServers"]["claude_ai_coreading"], "type": "http"})
                self.assertEqual(settings["env"]["ENABLE_TOOL_SEARCH"],
                                 "false" if is_4o(model) else "true")
        self.assertNotIn("type", self.project["mcpServers"]["claude_ai_Erik_tools"])
        self.assertNotIn("type", self.local["mcpServers"]["claude_ai_coreading"])

    def test_palace_only_allowlist_does_not_reenable_other_servers(self):
        settings = self.write_profile(MODEL, "claude_ai_Erik_tools")
        self.assertEqual(list(settings["mcpServers"]), ["claude_ai_Erik_tools"])
        self.assertEqual(settings["permissions"]["allow"], [
            "Read", "mcp__claude_ai_Erik_tools"])


if __name__ == "__main__":
    unittest.main()
