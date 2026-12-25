import unittest
from unittest.mock import patch

from mcp.server.mcpserver import MCPServer

from verdantflare_music_mcp.server import TOOLS_SCHEMA, mcp
from verdantflare_music_mcp.tool_names import AUDIO_IMPORT, PUBLIC


class MusicNamesTest(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_has_one_public_name_per_visible_operation(self):
        tools = await mcp.list_tools()
        visible = {t.name: t.input_schema for t in tools}
        registered = {t["name"]: t["inputSchema"] for t in TOOLS_SCHEMA}
        self.assertEqual(visible, registered)
        self.assertEqual(len(tools), len(TOOLS_SCHEMA))
        self.assertEqual(len(visible), 31)
        self.assertEqual(set(visible["music.audio.bind"]["required"]),
                         {"project_id", "filename", "expected_sha256", "source", "artifact_id"})
        self.assertNotIn("source_url", visible["music.audio.bind"]["properties"])
        self.assertTrue(all(name.startswith("music.") for name in visible))
        self.assertEqual(14, len(PUBLIC))
        self.assertTrue(set(PUBLIC.values()) <= visible.keys())
        self.assertNotIn(AUDIO_IMPORT, visible)

    async def test_aliases_preserve_original_operation_arguments_context_and_audit(self):
        args = {"request_id": "private-request", "project_id": "private-project"}
        context = object()
        with patch.object(MCPServer, "call_tool", autospec=True) as dispatch:
            for operation, canonical in PUBLIC.items():
                for requested in (operation, canonical):
                    with self.subTest(requested=requested):
                        dispatch.reset_mock()
                        with self.assertLogs("verdantflare_music_mcp.tool_names", "INFO") as logs:
                            await mcp.call_tool(requested, args, context)
                        dispatch.assert_awaited_once_with(mcp, operation, args, context)
                        self.assertIn("requested=" + requested + " canonical=" + canonical, logs.output[0])
                        self.assertNotIn("private-", logs.output[0])

    async def test_audio_import_is_not_a_general_alias_and_failure_is_not_retried(self):
        with patch.object(MCPServer, "call_tool", autospec=True, side_effect=RuntimeError) as dispatch:
            with self.assertRaises(ValueError):
                await mcp.call_tool(AUDIO_IMPORT, {"source_url": "https://example.invalid"})
            dispatch.assert_not_called()
            for requested in ("music.asset.import", "music.unknown", "music.mix.render"):
                dispatch.reset_mock()
                with self.assertRaises(RuntimeError):
                    await mcp.call_tool(requested, {})
                dispatch.assert_awaited_once_with(mcp, "mix.render" if requested == "music.mix.render" else requested, {}, None)
