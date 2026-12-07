import json
import unittest
from unittest.mock import patch

import server


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


class ModelResidencyTests(unittest.TestCase):

    def test_switch_unloads_only_other_managed_model(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request)
            if request.full_url.endswith("/api/ps"):
                return FakeResponse({"models": [
                    {"name": server.VISION_MODEL},
                    {"name": "unrelated-local-model"},
                ]})
            return FakeResponse({"done": True})

        with patch.object(
            server.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            server.MODEL_RESIDENCY.prepare(server.MODEL)

        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].full_url.endswith("/api/ps"))
        self.assertTrue(calls[1].full_url.endswith("/api/generate"))
        unload = json.loads(calls[1].data)
        self.assertEqual(unload["model"], server.VISION_MODEL)
        self.assertEqual(unload["keep_alive"], 0)

    def test_does_not_unload_requested_or_unrelated_models(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request)
            return FakeResponse({"models": [
                {"name": server.MODEL},
                {"name": "unrelated-local-model"},
            ]})

        with patch.object(
            server.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            server.MODEL_RESIDENCY.prepare(server.MODEL)

        self.assertEqual(len(calls), 1)

    def test_unknown_model_is_not_managed(self):
        with patch.object(server.urllib.request, "urlopen") as mocked:
            server.MODEL_RESIDENCY.prepare("unrelated-local-model")
        mocked.assert_not_called()

    def test_ask_adds_keep_alive_and_uses_scheduler(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request)
            if request.full_url.endswith("/api/ps"):
                return FakeResponse({"models": []})
            return FakeResponse({"message": {"content": "ok"}})

        with patch.object(
            server.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            result = server.ask("/api/chat", {
                "model": server.MODEL,
                "messages": [{"role": "user", "content": "test"}],
            })

        self.assertEqual(result["message"]["content"], "ok")
        self.assertEqual(len(calls), 2)
        payload = json.loads(calls[1].data)
        self.assertEqual(payload["keep_alive"], "5m")

    def test_unload_failure_prevents_target_inference(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request)
            if request.full_url.endswith("/api/ps"):
                return FakeResponse({"models": [
                    {"name": server.VISION_MODEL}
                ]})
            raise OSError("simulated unload failure")

        with patch.object(
            server.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            with self.assertRaises(OSError):
                server.ask("/api/chat", {
                    "model": server.MODEL,
                    "messages": [],
                })

        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].full_url.endswith("/api/generate"))


if __name__ == "__main__":
    unittest.main()
