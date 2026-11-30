"""Startup identity selection uses no models, Kubernetes mutations or GPUs."""
from copy import deepcopy
import unittest

import httpx

from verdantflare_music_mcp.music3_bootstrap import probe_startup_identity, same_runtime_identity


class Music3BootstrapTest(unittest.TestCase):
    def setUp(self):
        self.pod = {
            "metadata": {"uid": "pod-music3"},
            "status": {"phase": "Running", "podIP": "10.42.0.20", "containerStatuses": [
                {"name": "api", "containerID": "containerd://actual", "state": {"running": {"startedAt": "now"}}},
            ]},
        }
        self.identity = {
            "pod_uid": "pod-music3", "container_id": "pod-pod-music3-api",
            "boot_id": "64100501-91eb-44f6-aab1-8535a914bcf0",
            "supervisor_pid": 41, "supervisor_starttime_ticks": 23701,
            "visible_gpu_uuids": ["GPU-11111111-1111-1111-1111-111111111111",
                                  "GPU-22222222-2222-2222-2222-222222222222"],
        }
        self.requests = []

    def probe(self, *, pods=None, identity=None, status=503, service="http://music-minimax-music3:8000"):
        def reply(request):
            self.requests.append(request)
            return httpx.Response(status, json={"status": "unavailable", "runtime_identity": identity or self.identity},
                                  headers={"Location": "http://example.com/should-not-be-followed"})
        return probe_startup_identity([self.pod] if pods is None else pods, service,
                                      transport=httpx.MockTransport(reply))

    def test_warming_503_provides_identity_without_readiness(self):
        self.assertEqual(self.probe(), self.identity)
        req = self.requests[0]
        self.assertEqual(str(req.url), "http://10.42.0.20:8000/health")
        self.assertNotIn("authorization", req.headers)
        self.assertNotIn("cookie", req.headers)

    def test_ready_200_can_also_supply_identity(self):
        self.assertEqual(self.probe(status=200), self.identity)

    def test_cross_pod_container_and_malformed_identity_are_rejected(self):
        changes = [{"pod_uid": "other"}, {"container_id": "other-container"}, {"boot_id": "unknown"},
                   {"supervisor_pid": 0}, {"supervisor_starttime_ticks": True},
                   {"visible_gpu_uuids": [self.identity["visible_gpu_uuids"][0]] * 2},
                   {"visible_gpu_uuids": [{}, {}]}]
        for change in changes:
            with self.subTest(change=change):
                self.assertEqual(self.probe(identity={**self.identity, **change}), {})

    def test_actual_container_id_is_accepted(self):
        identity = {**self.identity, "container_id": "containerd://actual"}
        self.assertEqual(self.probe(identity=identity), identity)

    def test_only_one_current_running_pod_can_be_selected(self):
        for pods in [[], [self.pod, deepcopy(self.pod)],
                     [{**self.pod, "metadata": {"uid": "pod-music3", "deletionTimestamp": "now"}}],
                     [{**self.pod, "status": {**self.pod["status"], "phase": "Pending"}}]]:
            with self.subTest(pods=pods):
                before = len(self.requests)
                self.assertEqual(self.probe(pods=pods), {})
                self.assertEqual(len(self.requests), before)

    def test_public_loopback_link_local_and_invalid_addresses_are_rejected_before_http(self):
        for addr in ["8.8.8.8", "127.0.0.1", "169.254.169.254", "::1", "0.0.0.0", "224.1.1.1", "bad"]:
            with self.subTest(addr=addr):
                p = deepcopy(self.pod)
                p["status"]["podIP"] = addr
                before = len(self.requests)
                self.assertEqual(self.probe(pods=[p]), {})
                self.assertEqual(len(self.requests), before)

    def test_service_credentials_queries_and_bad_ports_are_rejected(self):
        for service in ["https://worker", "http://u:p@worker", "http://worker/path", "http://worker?q=x",
                        "http://worker#x", "http://worker:bad"]:
            with self.subTest(service=service):
                before = len(self.requests)
                self.assertEqual(self.probe(service=service), {})
                self.assertEqual(len(self.requests), before)

    def test_redirect_and_other_errors_are_not_identity_evidence(self):
        for status in [302, 401, 403, 404, 500]:
            with self.subTest(status=status):
                before = len(self.requests)
                self.assertEqual(self.probe(status=status), {})
                self.assertEqual(len(self.requests), before + 1)

    def test_same_identity_includes_boot_process_and_physical_gpus(self):
        self.assertTrue(same_runtime_identity(self.identity, deepcopy(self.identity)))
        reordered = {**self.identity, "visible_gpu_uuids": list(reversed(self.identity["visible_gpu_uuids"]))}
        self.assertTrue(same_runtime_identity(self.identity, reordered))
        for change in [{"pod_uid": "replacement"}, {"boot_id": "replacement"}, {"supervisor_pid": 42},
                       {"supervisor_starttime_ticks": 23702}, {"visible_gpu_uuids": []}]:
            self.assertFalse(same_runtime_identity(self.identity, {**self.identity, **change}))


if __name__ == "__main__":
    unittest.main()
