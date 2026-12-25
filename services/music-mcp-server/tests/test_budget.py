import json
import unittest
from unittest.mock import patch

from verdantflare_music_mcp import server
from verdantflare_music_mcp.budget import LIMITS


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def query(self, name, **args):
        result = await server.mcp.call_tool("music.budget", dict(tool=name, arguments=args))
        return result.structured_content

    async def test_read_only(self):
        with (patch.object(server, "permitted", return_value=True),
              patch.object(server, "executor") as executor,
              patch.object(server, "_active_store") as store,
              patch.object(server, "_forward_music_operator") as forward):
            value = await self.query("music.generate", project_id="p", lyrics="private",
                                     instructions="private", candidate_number=9)
            self.assertEqual(value["basis"], {"count": 1, "version_count": 1, "max_duration_seconds": 200})
            self.assertEqual(value["status"], "unknown")
            self.assertIsNone(value["points"])
            self.assertIsNone(value["items"][0]["amount"])
            self.assertNotIn("private", json.dumps(value))
            value = await self.query("music.redraw", project_id="p", audio_asset_id="a", start_seconds=5,
                                     end_seconds=9, instructions="private", revision_number=3)
            self.assertEqual(value["basis"]["duration_seconds"], 4)
            for operation in ("voice.train", "voice.prepare", "stems.separate", "mix.render", "lyrics.align"):
                args = {"project_id": "p"}
                if operation in ("voice.prepare", "mix.render"):
                    args["audio_asset_ids"] = ["a"]
                if operation == "mix.render":
                    args["config"] = {"tracks": []}
                if operation == "lyrics.align":
                    args.update(vocal_asset_id="a", lyrics="private")
                if operation in ("voice.train", "stems.separate"):
                    args["audio_asset_id"] = "a"
                if operation == "voice.train":
                    args["model_id"] = "voice"
                old = await self.query(operation, **args)
                current = await self.query("music." + operation, **args)
                self.assertEqual(current["status"], "unknown")
                for entry in (old, current):
                    entry.pop("estimated_at")
                self.assertEqual(old, current)
            self.assertEqual(executor.mock_calls, [])
            store.assert_not_called()
            forward.assert_not_called()

    async def test_discovery_and_errors(self):
        self.assertEqual((await self.query("workflow.preflight", workflow="generate"))["status"], "free")
        self.assertEqual((await self.query("music.list"))["items"], [])
        for name in ("music.budget", "asset.import", "video.create"):
            self.assertEqual((await self.query(name))["error"]["code"], "tool_not_found")
        with patch.object(server, "permitted", return_value=False):
            self.assertEqual((await self.query("music.list", project_id="p"))["error"]["code"], "project_access_denied")
        for key in LIMITS:
            self.assertEqual((await self.query("music.generate", **{key: 1}))["error"]["field"], key)
            result = await server.mcp.call_tool("music.generate", {key: None})
            self.assertTrue(result.is_error)
            self.assertEqual(result.structured_content["error"]["code"], "unsupported_parameter")
        self.assertEqual((await self.query("music.generate"))["error"]["field"], "arguments.project_id")
