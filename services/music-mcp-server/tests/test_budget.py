import json
import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from verdantflare_music_mcp import server
from verdantflare_music_mcp.budget import LIMITS


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def query(self, name, **args):
        result = await server.mcp.call_tool("music.budget", dict(tool=name, arguments=args))
        return result.structured_content

    async def test_internal_worker_and_bridge_selection(self):
        services = SimpleNamespace(music3="http://music-minimax-music3:8000", uvr5="https://other.invalid")
        args = dict(project_id="p", lyrics="private", instructions="private", candidate_number=1)
        with (patch.object(server, "budget_permitted", return_value=True),
              patch.object(server.executor, "service_urls", services),
              patch.object(server, "_forward_music_operator", side_effect=AssertionError("operator invoked")),
              patch.dict(os.environ, {"MUSIC3_OPERATOR_MCP_URL": "", "UVR5_OPERATOR_MCP_URL": ""})):
            quote = await self.query("music.generate", **args)
            self.assertEqual((quote["status"], quote["items"], quote["reason"], quote["points"]),
                             ("free", [], None, None))
            os.environ["MUSIC3_OPERATOR_MCP_URL"] = "http://music-minimax-music3-control:8080/mcp"
            with patch.object(server.budget.httpx, "get") as probe:
                http = server.budget.httpx
                request = http.Request("GET", "http://music-minimax-music3-control:8080/healthz")
                for flag, status in ((None, "unknown"), (False, "unknown"), (True, "free")):
                    probe.return_value = http.Response(200, request=request, json={
                        "appId": "music-minimax-music3", "status": "ok", "localOnly": flag})
                    self.assertEqual((await self.query("music.generate", **args))["status"], status)
                local = b'{"appId":"music-minimax-music3","status":"ok","localOnly":true}'
                for code, prefix in ((200, b'"localOnly":false,'), (200, b'"appId":"other",'),
                                     (200, b'"status":"draining",'), (202, b''), (307, b'')):
                    with self.subTest(code=code, prefix=prefix):
                        probe.return_value = http.Response(code, request=request, content=b'{' + prefix + local[1:])
                        self.assertEqual((await self.query("music.generate", **args))["status"], "unknown")
                self.assertEqual(probe.call_args.args, ("http://music-minimax-music3-control:8080/healthz",))
                probe.side_effect = server.budget.httpx.ConnectError("offline")
                self.assertEqual((await self.query("music.generate", **args))["status"], "unknown")
            stem = dict(project_id="p", audio_asset_id="a")
            self.assertEqual((await self.query("stems.separate", **stem))["status"], "unknown")
            os.environ["UVR5_OPERATOR_MCP_URL"] = "http://music-uvr5-control.verdantflare-app.svc.cluster.local:8080/mcp"
            self.assertEqual((await self.query("stems.separate", **stem))["status"], "free")

    async def test_status_quote_requires_one_locator(self):
        request = "018fa210-1234-7000-8000-123456789abc"
        with (patch.object(server, "budget_permitted", return_value=True) as grant,
              patch.object(server.song_requests, "receipt", side_effect=AssertionError("receipt access"))):
            for args, field in [
                ({}, "task_id"), ({"project_id": "p"}, "request_id"),
                ({"request_id": request}, "project_id"),
                ({"project_id": "p", "request_id": "invalid"}, "request_id"),
                ({"task_id": "a", "project_id": "p"}, "task_id"),
                ({"creation_spec": True, "task_id": "a"}, "creation_spec"),
                ({"task_id": "../bad"}, "task_id"),
            ]:
                self.assertEqual((await self.query("music.status", **args))["error"]["field"], "arguments." + field)
            self.assertEqual((await self.query("music.status", creation_spec=True))["status"], "free")
            grant.assert_not_called()
            self.assertEqual((await self.query("music.status", project_id="p", request_id=request))["status"], "free")
            grant.assert_called_once_with("p", write=False)

    async def test_task_quotes_use_readonly_index_and_current_project_access(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tasks = server.TaskStore(SimpleNamespace(root=root))
            rows = {k: {"task_id": k, "project_id": "p", "artifacts": [{"artifact_id": k + "-out"}]}
                    for k in ("available", "blocked", "hidden", "deleted")}
            tasks.tasks_file.write_text(json.dumps({"tasks": rows, "deleted_task_ids": ["deleted"]}))
            with (patch.object(server, "_active_tasks", return_value=tasks),
                  patch.object(server, "budget_permitted", return_value=True) as grant,
                  patch.object(tasks, "sync_from_artifacts", side_effect=AssertionError("scan")),
                  patch.object(server, "_delivery_task", side_effect=AssertionError("recovery"))):
                denied = {"error": {"code": "project_access_denied"}}
                self.assertEqual(await self.query("music.result", task_id="available"), denied)
                self.assertFalse(tasks.db_path.exists())
                db = sqlite3.connect(tasks.db_path)
                with db:
                    db.execute("CREATE TABLE content_ratings (version_id TEXT PRIMARY KEY, rating TEXT)")
                    db.execute("INSERT INTO content_ratings VALUES ('blocked','nsfw'),('hidden-out','nsfw')")
                db.close()
                def snapshot():
                    return {p.name: p.read_bytes() for p in root.iterdir()}
                before = snapshot()
                for tool in ("music.result", "music.status"):
                    grant.reset_mock()
                    for key in ("missing", "deleted", "blocked", "hidden"):
                        self.assertEqual(await self.query(tool, task_id=key), denied)
                    grant.assert_not_called()
                    grant.return_value = True
                    quote = await self.query(tool, task_id="available")
                    self.assertEqual(quote["status"], "free")
                    self.assertNotIn("available", json.dumps(quote))
                    grant.assert_called_once_with("p", write=False)
                    grant.return_value = False
                    self.assertEqual(await self.query(tool, task_id="available"), denied)
                self.assertEqual(snapshot(), before)

    async def test_quote_never_resolves_execution_tracks(self):
        from verdantflare_music_mcp.access import Access, CURRENT

        token = CURRENT.set(Access("org", "user"))
        fixed = "vfa1_019a00b0-0000-7000-8000-000000000001"
        try:
            with (patch.object(server.mcp, "resolve_audio") as resolve,
                  patch.object(server, "budget_permitted", return_value=True) as authorize):
                args = dict(project_id="p", audio_asset_id=fixed, start_seconds=5, end_seconds=9,
                            instructions="test", revision_number=3)
                envelope = dict(tool="music.redraw", arguments=args)
                for field, value in (("audio_asset_id", fixed), ("audio_asset_ids", [fixed])):
                    result = await server.mcp.call_tool("music.budget", {**envelope, field: value})
                    self.assertTrue(result.is_error)
                    self.assertEqual(result.structured_content["error"]["code"], "invalid_argument")
                authorize.assert_not_called()
                self.assertEqual((await self.query("music.redraw", **args))["status"], "unknown")
                authorize.assert_called_once_with("p", write=True)
                resolve.assert_not_called()
        finally:
            CURRENT.reset(token)

    async def test_project_budget_preflight(self):
        import httpx
        from verdantflare_music_mcp.access import Access, CURRENT
        from verdantflare_music_mcp.project_audio import _PeerHTTPClient, ProjectAudioImporter, ExecutionError

        path = "/internal/v1/project/budget_access"
        seen = []
        mode = "ok"

        def dispatch(request):
            args = json.loads(request.content)
            seen.append((request.url.path, args))
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["X-User-Id"], "user")
            self.assertEqual(request.headers["X-Organization-Id"], "org")
            if mode == "execution":
                self.assertEqual(request.url.path, "/internal/v1/project/open")
                return httpx.Response(403)
            self.assertEqual(request.url.path, path)
            if mode == "no_head":
                return httpx.Response(409)
            if mode == "missing":
                return httpx.Response(404)
            if mode == "forbidden":
                return httpx.Response(403)
            headers = {"X-Request-Id": request.headers["X-Request-Id"], "Content-Type": "application/json"}
            basis = {"operation": "open", "count": 1, "require_write": args.get("require_write", False)}
            reply = {"tool": "project.open", "status": "free", "items": [], "basis": basis,
                     "estimated_at": "2026-12-26T12:00:00Z", "reason": None, "points": None}
            if mode == "write":
                basis["require_write"] = 1
            elif mode == "wrong":
                basis["require_write"] = False
            elif mode == "id":
                headers["X-Request-Id"] = "other"
            elif mode == "type":
                headers["Content-Type"] = "text/plain"
            elif mode == "items":
                reply["items"] = [{"amount": 0}]
            elif mode == "points":
                del reply["points"]
            elif mode == "duplicate":
                return httpx.Response(200, headers=headers, content='{"status":"paid",' + json.dumps(reply)[1:])
            return httpx.Response(200, headers=headers, json=reply)

        client = _PeerHTTPClient("https://project.invalid", "test", service_label="Project",
                                 transport=httpx.MockTransport(dispatch))
        self.addCleanup(client.close)
        actor = Access("org", "user")
        token = CURRENT.set(actor)
        try:
            with (patch.object(ProjectAudioImporter, "_project", return_value=(client, False)),
                  patch.dict(os.environ, {"MUSIC3_OPERATOR_MCP_URL": ""}),
                  patch.object(server.executor, "service_urls", SimpleNamespace(music3="http://music-minimax-music3:8000"))):
                args = dict(project_id="p", lyrics="private", instructions="private", candidate_number=1)
                value = await self.query("music.generate", **args)
                self.assertEqual(value.get("status"), "free", (value, seen))
                self.assertEqual((await self.query("music.list", project_id="p"))["status"], "free")
                self.assertEqual(seen, [(path, {"project_id": "p", "require_write": True}),
                                        (path, {"project_id": "p"})])
                self.assertEqual(actor.decisions, {})
                for mode in ("missing", "forbidden"):
                    self.assertEqual((await self.query("music.generate", **args))["error"]["code"],
                                     "project_access_denied")
                for mode in ("write", "wrong", "id", "type", "items", "points", "duplicate"):
                    with self.subTest(mode=mode), self.assertRaises(ExecutionError):
                        actor.check_budget("p", True)
                for mode, expected in (("no_head", "project_not_ready"), ("wrong", "project_unavailable")):
                    result = await self.query("music.generate", **args)
                    self.assertEqual(result, {"error": {"code": expected}})
                mode = "execution"
                self.assertFalse(actor.check("p", True))
                self.assertEqual(len(seen), 14)
        finally:
            CURRENT.reset(token)

    async def test_read_only(self):
        with (patch.object(server, "budget_permitted", return_value=True),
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
        with patch.object(server, "budget_permitted", return_value=False):
            self.assertEqual((await self.query("music.list", project_id="p"))["error"]["code"], "project_access_denied")
        self.assertTrue({"budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"} <= LIMITS)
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
        with (patch.object(server, "budget_permitted", return_value=True),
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
        with patch.object(server, "budget_permitted", return_value=True):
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
        services = SimpleNamespace(music3="http://music-minimax-music3:8000", music_editor="http://music-ace-step:8001",
                                   uvr5="http://music-uvr5:8000", rvc="http://music-rvc:8000", yue2="http://music-yue2:8000")
        env = {k + "_OPERATOR_MCP_URL": "" for k in ("MUSIC3", "ACESTEP", "UVR5", "RVC", "YUE2")}
        with (patch.object(server, "budget_permitted", return_value=True), patch.dict(os.environ, env),
              patch.object(server.executor, "service_urls", services)):
            for case in cases:
                with self.subTest(tool=case["mcp"]):
                    value = await self.query(case["mcp"], **case["args"])
                    self.assertEqual(value["basis"], case["basis"])
                    self.assertEqual(value["items"], [])
                    self.assertEqual(value["status"], "free")
                    self.assertIsNone(value["reason"])
                    self.assertIsNone(value["points"])
