import json
from pathlib import Path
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

    async def test_cost_sources_and_operator_defaults(self):
        from verdantflare_music_mcp.budget import FREE, SOURCES

        exposed = {entry["name"] for entry in server.TOOLS_SCHEMA} - {"music.budget"}
        self.assertEqual(exposed, FREE | SOURCES.keys())
        self.assertFalse(FREE & SOURCES.keys())
        with (patch.object(server, "permitted", return_value=True),
              patch.object(server, "executor") as executor,
              patch.object(server, "_active_store") as store,
              patch.object(server, "_forward_music_operator") as forward):
            cases = [
                ("music.cover_from_score", "yue2", dict(score_asset_id="private", instructions="private",
                                                       lyrics="private"), {"max_duration_seconds": 60}),
                ("duet.vocal", "ace-step", dict(plan_asset_id="private", instrumental_asset_id="private",
                                               voice="male"), {"input_count": 1}),
                ("voice.tune", "audio-mixer", dict(audio_asset_id="private", config={}), {"input_count": 1}),
                ("voice.process", "audio-mixer", dict(audio_asset_id="private", carrier_asset_id="other",
                                                      config={}), {"input_count": 2}),
                ("music.instrument_render", "audio-mixer", dict(config={}), {"input_count": 0}),
                ("mix.render", "audio-mixer", dict(audio_asset_ids=["private"], config={}), {"input_count": 1}),
                ("voice.train", "rvc", dict(audio_asset_id="private", model_id="v"),
                 {"action": "train", "epochs": 200, "batch_size": 4}),
                ("voice.convert", "rvc", dict(audio_asset_id="private", model_id="v"),
                 {"action": "convert", "input_count": 1}),
                ("stems.separate", "uvr5", dict(audio_asset_id="private"), {"input_count": 1}),
            ]
            for tool, source, args, expected in cases:
                with self.subTest(tool=tool):
                    quote = await self.query(tool, project_id="p", **args)
                    self.assertEqual(quote["items"], [{"source": source, "amount": None, "unit": None}])
                    self.assertEqual(quote["status"], "unknown")
                    self.assertIsNone(quote["points"])
                    self.assertTrue(expected.items() <= quote["basis"].items())
                    self.assertNotIn("private", json.dumps(quote))
            self.assertEqual(executor.mock_calls, [])
            store.assert_not_called()
            forward.assert_not_called()

    async def test_invalid_specs_fail_before_estimation(self):
        with patch.object(server, "permitted", return_value=True):
            for key, value in (("pitch_shift", 25), ("index_rate", 2), ("filter_radius", -1),
                               ("rms_mix_rate", -1), ("protect", 0.51), ("f0_method", "other")):
                result = await self.query("voice.convert", project_id="p", audio_asset_id="a",
                                          model_id="voice", **{key: value})
                self.assertEqual(result["error"]["field"], "arguments." + key)
            for name, args in (("voice.prepare", dict(audio_asset_ids=["a", "a"])),
                               ("mix.render", dict(audio_asset_ids=["a"] * 17, config={})),
                               ("voice.process", dict(audio_asset_id="a", config={"x": "x" * 512000}))):
                result = await self.query(name, project_id="p", **args)
                self.assertEqual(result["error"]["code"], "invalid_argument")

    async def test_shared_operator_cases(self):
        cases = json.loads(Path(__file__).with_name("operator_budget_cases.json").read_text(encoding="utf-8"))
        with patch.object(server, "permitted", return_value=True):
            for case in cases:
                with self.subTest(tool=case["mcp"]):
                    value = await self.query(case["mcp"], **case["args"])
                    self.assertEqual(value["basis"], case["basis"])
                    self.assertEqual(value["items"], [{"source": case["source"], "amount": None, "unit": None}])
                    self.assertEqual(value["status"], "unknown")
                    self.assertEqual(value["reason"], "metering_unavailable")
                    self.assertIsNone(value["points"])
