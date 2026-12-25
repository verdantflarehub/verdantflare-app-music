from __future__ import annotations

import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import wave

from starlette.applications import Starlette
from starlette.testclient import TestClient

from verdantflare_music_mcp import __version__, server
from verdantflare_music_mcp.artifacts import ArtifactStore
from verdantflare_music_mcp.dashboard import MusicDashboard
from verdantflare_music_mcp.dashboard_assets import DashboardAssets, build as build_dashboard_assets
from verdantflare_music_mcp.executor import MusicExecutor, ServiceURLs
from verdantflare_music_mcp.registry import EtcdRegistry
from verdantflare_music_mcp.tasks import TaskStore


def _make_wav_bytes(duration_sec: float = 1.0, rate: int = 32000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00\x00\x00" * int(rate * duration_sec))
    return buf.getvalue()


class DashboardAndTasksTest(unittest.TestCase):
    def test_dashboard_assets_build_and_verify(self) -> None:
        source_dir = Path(server.__file__).resolve().parent / "dashboard_src"
        with tempfile.TemporaryDirectory() as out_dir:
            declaration = build_dashboard_assets(source_dir, out_dir, version=__version__)
            self.assertEqual(declaration["appId"], "music-mcp")
            self.assertEqual(declaration["appVersion"], __version__)
            self.assertEqual(declaration["dashboard"]["adapter"], "wujie")
            self.assertEqual(declaration["dashboard"]["appApiPolicyRef"], "music-mcp-dashboard-v1")

            assets = DashboardAssets(out_dir, version=__version__)
            html_bytes, mime = assets.asset("index.html")
            self.assertEqual(mime, "text/html; charset=utf-8")
            html_str = html_bytes.decode("utf-8")
            self.assertIn("Music MCP", html_str)
            self.assertIn(f"v{__version__}", html_str)
            self.assertNotIn("5090dev", html_str)
            self.assertNotIn("应用中心 /", html_str)
            self.assertNotIn("detailTriSteps", html_str)
            self.assertIn("1. 提示词与编曲指令", html_str)
            self.assertIn("2. 结构化歌词 / LRC 时间轴", html_str)
            self.assertIn("3. 参考音频 / 输入分轨干声", html_str)
            self.assertIn("4. 角色声线模型（RVC Voice Model）", html_str)
            self.assertIn('id="appHeader"', html_str)
            self.assertIn('id="appTabs"', html_str)
            self.assertNotIn("参考图像与封面", html_str)
            self.assertNotIn("detail-link", html_str)
            self.assertNotIn("Higgsfield", html_str)
            self.assertNotIn("Snapshot · 1 渠道 / 6 项", html_str)
            self.assertNotIn('data-tab="studio"', html_str)
            self.assertEqual(html_str.count('id="newMusic"'), 1)
            self.assertIn("26 项工具", html_str)

            css_key = next(k for k in assets.files if k.endswith(".css"))
            css_bytes, _ = assets.asset(css_key)
            css_str = css_bytes.decode("utf-8")
            self.assertIn("--vf-shadow-card", css_str)
            self.assertIn("tabular-nums", css_str)
            self.assertIn("object-fit: contain", css_str)
            self.assertIn(".ref-empty-box", css_str)
            self.assertIn(".wave-bars", css_str)
            self.assertIn(".card-more-btn", css_str)
            self.assertIn(".card-action-menu", css_str)
            self.assertIn(".nsfw-badge", css_str)
            self.assertNotIn(".tri-steps", css_str)

            mjs_key = next(k for k in assets.files if k.endswith(".mjs"))
            mjs_bytes, _ = assets.asset(mjs_key)
            mjs_str = mjs_bytes.decode("utf-8")
            self.assertIn("Math.pow(rawNorm, 0.7)", mjs_str)
            self.assertIn("card-more-btn", mjs_str)
            self.assertIn("card-action-menu", mjs_str)
            self.assertIn('data-task-action="edit"', mjs_str)
            self.assertIn('data-task-action="toggle-nsfw"', mjs_str)
            self.assertIn('data-task-action="delete"', mjs_str)
            self.assertIn("标记为 18+ (NSFW)", mjs_str)
            self.assertIn("移除 18+ 标记", mjs_str)
            self.assertIn("stable-whisper-small-align", mjs_str)
            self.assertIn("voice.tune", mjs_str)
            self.assertIn("voice.process", mjs_str)
            self.assertIn("music.instrument_render", mjs_str)
            self.assertIn("mix.render", mjs_str)
            self.assertIn("data-status-badge", mjs_str)
            self.assertIn("data-open-operator", mjs_str)
            self.assertIn("navigation.openApp", mjs_str)
            self.assertIn("music-minimax-music3", mjs_str)
            self.assertIn("music-ace-step", mjs_str)
            self.assertIn("music-uvr5", mjs_str)
            self.assertIn("music-rvc", mjs_str)
            self.assertIn("music-yue2", mjs_str)
            self.assertIn("打开算子", mjs_str)
            self.assertNotIn("higgsfield-minimax-music-3", mjs_str)
            self.assertNotIn("higgsfield-suno-v4-5", mjs_str)
            self.assertNotIn("faster-whisper-small-align", mjs_str)
            self.assertNotIn("detail-link", mjs_str)
            self.assertNotIn(">查看<", mjs_str)
            self.assertNotIn("查看模型与渠道详情", mjs_str)
            self.assertNotIn("model-expand-trigger", mjs_str)
            self.assertNotIn("令牌直通", mjs_str)

    def test_task_store_and_dashboard_routes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ArtifactStore(Path(directory), "https://music.example")
            wav_payload = _make_wav_bytes(duration_sec=2.0, rate=40000)
            rec = store.create(
                project_id="mengsk-comfort",
                operation="voice.convert",
                filename="vocal_dry_cloned.wav",
                media_type="audio/wav",
                payload=wav_payload,
            )
            lrc_rec = store.create(
                project_id="mengsk-comfort",
                operation="lyrics.align",
                filename="aligned.lrc",
                media_type="text/plain; charset=utf-8",
                payload="[00:01.00] 夜雾漫过铁桥的边缘\n".encode("utf-8"),
            )

            tasks = TaskStore(store)
            synced = tasks.list_tasks()
            old, count = tasks.query_tasks(operation="voice.convert")
            self.assertEqual(count, 1)
            current, _ = tasks.query_tasks(operation="music.voice.convert")
            self.assertEqual([t["task_id"] for t in old], [t["task_id"] for t in current])
            self.assertEqual(len(synced), 2)

            exec_inst = MusicExecutor(store, ServiceURLs(None, None, None, None, None, None))
            reg = EtcdRegistry(
                domain="music",
                tools=server.TOOLS_SCHEMA,
                version=__version__,
                etcd_endpoints="http://127.0.0.1:2379",
            )
            dash = MusicDashboard(
                store=store,
                tasks=tasks,
                executor=exec_inst,
                registry=reg,
                tools_schema=server.TOOLS_SCHEMA,
            )
            test_app = Starlette(routes=dash.routes())
            test_app.add_middleware(server.BearerAuthMiddleware, token="secret-token")

            auth_headers = {"Authorization": "Bearer secret-token","X-User-Id":"alice","X-Organization-Id":"org",
                            "X-VF-Personal-Project":"mengsk-comfort"}
            def owns(access, project, write):
                return access.organization == "org" and access.user == "alice" and project == "mengsk-comfort"
            self.enterContext(mock.patch.object(server.Access, "_verify", owns))
            forged_headers = {
                "X-User-Id": "forged-user",
                "X-Organization-Id": "forged-org",
                "X-Request-Id": "forged-req",
            }

            with TestClient(test_app) as client:
                # 0. A03 Option A: In-cluster unauthenticated calls to /internal/dashboard* and /api/* MUST return 401
                seed_task_id = synced[0]["task_id"]
                for protected_path in (
                    "/internal/dashboard-declaration",
                    "/music/internal/dashboard-declaration",
                    "/internal/dashboard-index",
                    "/internal/dashboard/index.html",
                    "/api/dashboard",
                    "/api/tasks",
                    "/music/api/tasks",
                    f"/api/tasks/{seed_task_id}",
                    "/api/model-catalog",
                    "/api/mcp/status",
                    f"/api/artifacts/{rec.artifact_id}/preview",
                    f"/api/artifacts/{rec.artifact_id}/chunk/0",
                ):
                    self.assertEqual(client.get(protected_path).status_code, 401, protected_path)
                    self.assertEqual(client.get(protected_path, headers=forged_headers).status_code, 401, protected_path)
                self.assertEqual(client.post(f"/api/tasks/{seed_task_id}/delete", json={}).status_code, 401)

                # 1. Internal declaration & index accessible with Studio Bearer token
                decl_resp = client.get("/internal/dashboard-declaration", headers=auth_headers)
                self.assertEqual(decl_resp.status_code, 200)
                self.assertEqual(decl_resp.json()["appId"], "music-mcp")

                idx_resp = client.get("/internal/dashboard-index", headers=auth_headers)
                self.assertEqual(idx_resp.status_code, 200)
                self.assertIn("index.html", idx_resp.json()["files"])

                entry_resp = client.get("/internal/dashboard/index.html", headers=auth_headers)
                self.assertEqual(entry_resp.status_code, 200)
                self.assertIn("Music MCP", entry_resp.text)

                for other in ({"X-User-Id":"bob"}, {"X-Organization-Id":"other"}, {"X-User-Id":""}):
                    headers = {**auth_headers, **other}
                    self.assertEqual(client.get("/api/dashboard",headers=headers).json()["tasks"], [])
                    self.assertEqual(client.get("/api/tasks?project_id=mengsk-comfort",headers=headers).json()["total"],0)
                    for path in (f"/api/tasks/{seed_task_id}", f"/api/artifacts/{rec.artifact_id}/preview",
                                 f"/api/artifacts/{rec.artifact_id}/chunk/0"):
                        self.assertEqual(client.get(path, headers=headers).status_code,404)
                    for action, data in (("title", {"title":"x"}), ("delete", {}), ("content-rating", {"action":"mark"})):
                        self.assertEqual(client.post(f"/api/tasks/{seed_task_id}/{action}",headers=headers,json=data).status_code,404)
                # 2. Dashboard summary API
                dash_resp = client.get("/api/dashboard", headers=auth_headers)
                self.assertEqual(dash_resp.status_code, 200)
                dash_json = dash_resp.json()
                self.assertEqual(dash_json["app_version"], __version__)
                self.assertEqual(len(dash_json["tasks"]), 2)

                task_id = dash_json["tasks"][0]["task_id"]

                # 3. Task detail & title rename persistence
                detail_resp = client.get(f"/api/tasks/{task_id}", headers=auth_headers)
                self.assertEqual(detail_resp.status_code, 200)
                self.assertIn("夜雾漫过铁桥的边缘", detail_resp.json()["task"]["lyrics_lrc"] or "")

                rename_resp = client.post(
                    f"/api/tasks/{task_id}/title",
                    headers=auth_headers,
                    json={"title": "孟斯克声线翻唱验收版"},
                )
                self.assertEqual(rename_resp.status_code, 200)
                self.assertEqual(rename_resp.json()["task"]["title"], "孟斯克声线翻唱验收版")
                self.assertEqual(rename_resp.json()["task"]["title_revision"], 2)

                # Re-instantiate TaskStore to verify persistence on disk
                reloaded = TaskStore(store).get_task(task_id)
                self.assertEqual(reloaded["title"], "孟斯克声线翻唱验收版")

                # 4. Model catalog & MCP status
                cat_resp = client.get("/api/model-catalog", headers=auth_headers)
                self.assertEqual(cat_resp.status_code, 200)
                cat_json = cat_resp.json()
                self.assertEqual(len(cat_json["models"]), 7)
                self.assertEqual(len(cat_json["channels"]), 1)
                self.assertEqual(cat_json["channels"][0]["channel_id"], "local")
                models_by_id = {m["id"]: m for m in cat_json["models"]}
                self.assertEqual(models_by_id["local-minimax-music3"]["caps"], ["T2M · 文生音乐"])
                self.assertEqual(models_by_id["local-minimax-music3"]["tools"], ["music.generate"])
                self.assertEqual(models_by_id["local-minimax-music3"]["outputSpecs"], ["32kHz", "≤ 200S", "WAV"])
                self.assertEqual(models_by_id["local-whisper-small"]["modelId"], "stable-whisper-small-align")
                self.assertEqual(models_by_id["local-whisper-small"]["outputSpecs"], ["16kHz+", "≤ 600S", "LRC (zh)"])
                self.assertEqual(models_by_id["local-uvr5-roformer"]["outputSpecs"], ["48kHz", "≤ 600S", "WAV"])

                mcp_resp = client.get("/api/mcp/status", headers=auth_headers)
                self.assertEqual(mcp_resp.status_code, 200)
                self.assertEqual(len(mcp_resp.json()["tools"]), 31)
                self.assertIn("music.audio.bind", [t["name"] for t in mcp_resp.json()["tools"]])
                dash_mcp_resp = client.get("/dashboard/api/mcp")
                self.assertEqual(dash_mcp_resp.status_code, 200)
                self.assertEqual(len(dash_mcp_resp.json()["tools"]), 31)
                self.assertIn("music.audio.bind", [t["name"] for t in dash_mcp_resp.json()["tools"]])

                # 5. Audio preview & lossless chunk download
                prev_resp = client.get(f"/api/artifacts/{rec.artifact_id}/preview", headers=auth_headers)
                self.assertEqual(prev_resp.status_code, 200)
                self.assertTrue(prev_resp.json()["data_url"].startswith("data:audio/"))

                chunk_resp = client.get(f"/api/artifacts/{rec.artifact_id}/chunk/0", headers=auth_headers)
                self.assertEqual(chunk_resp.status_code, 200)
                raw_back = base64.b64decode(chunk_resp.json()["data_b64"])
                self.assertEqual(raw_back, wav_payload)

                # 6. Task card three-dots menu APIs: content-rating (mark & clear) and delete
                mark_resp = client.post(
                    f"/api/tasks/{task_id}/content-rating",
                    headers=auth_headers,
                    json={"action": "mark", "reason": "manual mark from card menu"},
                )
                self.assertEqual(mark_resp.status_code, 200)
                self.assertEqual(
                    mark_resp.json(),
                    {
                        "status": "ok",
                        "task_id": task_id,
                        "content_rating": "nsfw",
                        "rating": "nsfw",
                    },
                )
                # Hidden from default list, visible with X-VF-Include-NSFW: 1
                self.assertEqual(len(client.get("/api/tasks", headers=auth_headers).json()["tasks"]), 1)
                inc_tasks = client.get(
                    "/api/tasks",
                    headers={**auth_headers, "X-VF-Include-NSFW": "1"},
                ).json()["tasks"]
                self.assertEqual(len(inc_tasks), 2)
                marked_item = next(t for t in inc_tasks if t["task_id"] == task_id)
                self.assertEqual(marked_item["content_rating"]["rating"], "nsfw")

                clear_resp = client.post(
                    f"/music/api/tasks/{task_id}/content-rating",
                    headers=auth_headers,
                    json={"action": "clear", "reason": "manual clear from card menu"},
                )
                self.assertEqual(clear_resp.status_code, 200)
                self.assertEqual(clear_resp.json()["content_rating"], "general")
                self.assertEqual(len(client.get("/api/tasks", headers=auth_headers).json()["tasks"]), 2)

                del_resp = client.post(f"/api/tasks/{task_id}/delete", headers=auth_headers, json={})
                self.assertEqual(del_resp.status_code, 200)
                self.assertEqual(del_resp.json(), {"status": "deleted", "task_id": task_id})
                self.assertEqual(len(client.get("/api/tasks", headers=auth_headers).json()["tasks"]), 1)
                self.assertEqual(client.get(f"/api/tasks/{task_id}", headers=auth_headers).status_code, 404)
                self.assertEqual(client.delete(f"/music/api/tasks/{task_id}", headers=auth_headers).status_code, 404)
                # Verify deleted task is not resurrected by sync_from_artifacts
                self.assertEqual(len(TaskStore(store).list_tasks()), 1)

    def test_yue2_model_catalog_on_demand_and_ready_and_dynamic_schema_renderer(self) -> None:
        from pathlib import Path
        from verdantflare_music_mcp.dashboard import MusicDashboard
        from verdantflare_music_mcp.executor import MusicExecutor, ServiceURLs
        import httpx

        for yue2_ready, expected_status in ((False, "on_demand"), (True, "ready")):
            def handler(request: httpx.Request, _ready: bool = yue2_ready) -> httpx.Response:
                if request.url.host == "yue2":
                    return httpx.Response(200 if _ready else 503, json={"ready": _ready})
                return httpx.Response(200, json={"status": "ok", "data": []})

            with tempfile.TemporaryDirectory() as tmp:
                store = ArtifactStore(Path(tmp))
                ex = MusicExecutor(
                    store=store,
                    service_urls=ServiceURLs(
                        music3="http://music3:8000",
                        uvr5="http://uvr5:8000",
                        rvc="http://rvc:8000",
                        lyrics_aligner="http://aligner:8000",
                        mixer="http://mixer:8000",
                        music_editor="http://acestep:8001",
                        yue2="http://yue2:8002",
                    ),
                    client=httpx.Client(transport=httpx.MockTransport(handler)),
                )
                dash = MusicDashboard(
                    store=store,
                    tasks=TaskStore(store),
                    executor=ex,
                    registry=None,
                    tools_schema=[],
                )
                catalog = dash.build_model_catalog()
                local_ch = next(c for c in catalog["channels"] if c["channel_id"] == "local")
                yue2_card = next(m for m in local_ch["models"] if m["model_id"] == "yue2-3b-sheetsage2")
                self.assertEqual(yue2_card["status"], expected_status)
                self.assertEqual(yue2_card["license"], "CC-BY-NC-4.0")
                flat_card = next(m for m in catalog["models"] if m["modelId"] == "yue2-3b-sheetsage2")
                self.assertEqual(flat_card["status"], expected_status)

        mjs_path = Path(__file__).resolve().parents[1] / "verdantflare_music_mcp" / "dashboard_src" / "dashboard.mjs"
        mjs_text = mjs_path.read_text(encoding="utf-8")
        self.assertIn("formatToolInputSchema", mjs_text)
        self.assertIn("data-param-name", mjs_text)
        self.assertIn("data-param-type", mjs_text)
        self.assertIn("data-param-required", mjs_text)


if __name__ == "__main__":
    unittest.main()
