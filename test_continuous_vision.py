import base64
import io
import json
import threading
import time
import unittest
from unittest import mock

import hub
import hub_routes
import server


class DummyHub:
    def __init__(self):
        self.finished = []
        self.updated = []
        self.logs = []

    def update_task(self, task_id, **kwargs):
        self.updated.append((task_id, kwargs))

    def start_task(self, category, title):
        return "task-test"

    def finish_task(self, task_id, success, note):
        self.finished.append((task_id, success, note))

    def log(self, *args):
        self.logs.append(args)


class FakeHandler:
    def __init__(self, path, body=None):
        self.path = path
        raw = b"" if body is None else json.dumps(body).encode()
        self.rfile = io.BytesIO(raw)
        self.headers = {
            "Origin": server.APP_ORIGIN,
            "Host": server.APP_NETLOC,
            "Cookie": "baby_approval_session=browser-test",
            "Content-Length": str(len(raw)),
        }
        self.response = None

    def valid_origin(self):
        return True

    def browser_session(self):
        return "browser-test"

    def send(self, code, payload, kind="application/json"):
        self.response = (code, payload)


def make_session(interval=0.01, refresh_at=None):
    now = time.time()
    return {
        "token": "t" * 40,
        "expires_at": now + 60,
        "refresh_token_at": now + 40 if refresh_at is None else refresh_at,
        "captures": 0,
        "last_capture": 0.0,
        "last_observer_capture_at": 0.0,
        "visual_context": None,
        "interval_seconds": interval,
        "last_success_at": 0.0,
        "last_error": None,
        "last_error_at": 0.0,
        "cleanup_pending": False,
        "stop_event": threading.Event(),
        "capture_lock": threading.Lock(),
        "task_id": "task-test",
    }


def screenshot(stamp):
    return {
        "image_b64": base64.b64encode(b"fake-jpeg").decode("ascii"),
        "media_type": "image/jpeg",
        "width": 64,
        "height": 48,
        "desktop_geometry": {
            "image_source_width": 64,
            "image_source_height": 48,
            "virtual_left": 0,
            "virtual_top": 0,
            "virtual_width": 64,
            "virtual_height": 48,
        },
        "captured_at": stamp,
        "window_title": "Test Application",
        "process_name": "test-app",
        "process_id": 1234,
        "foreground_captured_at": stamp,
    }


class VisionRefreshTests(unittest.TestCase):
    def test_refresh_is_scheduled_before_short_or_standard_expiry(self):
        self.assertAlmostEqual(server._vision_refresh_delay(60), 40)
        self.assertAlmostEqual(server._vision_refresh_delay(30), 20)
        self.assertAlmostEqual(server._vision_refresh_delay(3), 2)

    def test_invalid_lifetime_is_rejected(self):
        for value in (0, -1, True, "60", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    server._vision_refresh_delay(value)


    def test_refresh_rotates_token_and_clears_previous_token(self):
        session = make_session(refresh_at=0)
        session["expires_at"] = time.time() - 1
        server.VISION_SESSIONS["browser-test"] = session
        calls = []

        def inspect(operation, token=None):
            calls.append((operation, token))
            if operation == "vision_start":
                return {
                    "session_token": "n" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_stop":
                return {"active": False, "session_cleared": True}
            raise AssertionError(operation)

        with mock.patch.object(server, "inspect_visual", side_effect=inspect):
            self.assertTrue(
                server._refresh_vision_observer_token("browser-test", session)
            )

        self.assertEqual(session["token"], "n" * 40)
        self.assertEqual(session["renewals"], 1)
        self.assertGreater(session["refresh_token_at"], time.time())
        self.assertEqual(calls, [
            ("vision_start", None),
            ("vision_stop", "t" * 40),
        ])


class ContinuousVisionWorkerTests(unittest.TestCase):
    def setUp(self):
        self.sessions = mock.patch.dict(server.VISION_SESSIONS, {}, clear=True)
        self.sessions.start()
        self.addCleanup(self.sessions.stop)
        self.dummy_hub = DummyHub()
        self.hub_patch = mock.patch.object(hub, "get_hub", return_value=self.dummy_hub)
        self.hub_patch.start()
        self.addCleanup(self.hub_patch.stop)

    def wait_for(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return bool(predicate())

    def test_worker_repeatedly_captures_analyses_and_stops(self):
        browser = "browser-test"
        session = make_session(interval=0.1)
        server.VISION_SESSIONS[browser] = session
        capture_times = iter((100.0, 101.0, 102.0, 103.0))
        observed_tokens = []

        def inspect(operation, token=None):
            if operation == "vision_capture":
                observed_tokens.append(token)
                return screenshot(next(capture_times))
            if operation == "vision_stop":
                return {"active": False, "session_cleared": True}
            self.fail("Unexpected observer operation: " + operation)

        def analyse(*args, **kwargs):
            count = len(observed_tokens)
            return {"message": {"content": "Desktop frame " + str(count)}}

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            server, "ask", side_effect=analyse
        ):
            worker = threading.Thread(
                target=server._testarossa_continuous_vision_worker,
                args=(browser, session),
                daemon=True,
            )
            session["worker"] = worker
            worker.start()
            self.assertTrue(self.wait_for(lambda: session["captures"] >= 2))
            session["stop_event"].set()
            worker.join(1.0)

        self.assertFalse(worker.is_alive())
        self.assertGreaterEqual(len(observed_tokens), 2)
        self.assertEqual(session["visual_context"]["analysis"], "Desktop frame 2")
        self.assertEqual(session["last_capture"], 101.0)
        self.assertIsNone(session["last_error"])

    def test_worker_renews_token_and_clears_superseded_token(self):
        browser = "browser-test"
        session = make_session(refresh_at=0)
        server.VISION_SESSIONS[browser] = session
        calls = []

        def inspect(operation, token=None):
            calls.append((operation, token))
            if operation == "vision_start":
                return {
                    "session_token": "n" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_capture":
                self.assertEqual(token, "n" * 40)
                return screenshot(200.0)
            if operation == "vision_stop":
                return {"active": False, "session_cleared": True}
            raise AssertionError(operation)

        def analyse(*args, **kwargs):
            return {"message": {"content": "Renewed desktop frame"}}

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            server, "ask", side_effect=analyse
        ):
            worker = threading.Thread(
                target=server._testarossa_continuous_vision_worker,
                args=(browser, session),
                daemon=True,
            )
            worker.start()
            self.assertTrue(self.wait_for(lambda: session["last_success_at"] > 0))
            session["stop_event"].set()
            worker.join(1.0)

        self.assertIn(("vision_stop", "t" * 40), calls)
        self.assertIn(("vision_capture", "n" * 40), calls)
        self.assertEqual(session["renewals"], 1)
        self.assertEqual(session["token"], "n" * 40)
        self.assertGreater(session["refresh_token_at"], time.time())

    def test_stop_during_model_inference_discards_late_analysis(self):
        browser = "browser-test"
        session = make_session()
        server.VISION_SESSIONS[browser] = session
        inference_started = threading.Event()
        release_inference = threading.Event()

        def inspect(operation, token=None):
            return screenshot(300.0)

        def analyse(*args, **kwargs):
            inference_started.set()
            release_inference.wait(1.0)
            return {"message": {"content": "This result must be discarded"}}

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            server, "ask", side_effect=analyse
        ):
            worker = threading.Thread(
                target=server._testarossa_continuous_vision_worker,
                args=(browser, session),
                daemon=True,
            )
            worker.start()
            self.assertTrue(inference_started.wait(1.0))
            session["stop_event"].set()
            release_inference.set()
            worker.join(1.0)

        self.assertFalse(worker.is_alive())
        self.assertIsNone(session["visual_context"])
        self.assertEqual(session["captures"], 0)

    def test_invalid_model_response_is_reported_then_worker_recovers(self):
        browser = "browser-test"
        session = make_session()
        server.VISION_SESSIONS[browser] = session
        capture_counter = [0]
        model_counter = [0]

        def inspect(operation, token=None):
            capture_counter[0] += 1
            return screenshot(400.0 + capture_counter[0])

        def analyse(*args, **kwargs):
            model_counter[0] += 1
            if model_counter[0] == 1:
                return {"message": {"content": "   "}}
            return {"message": {"content": "Recovered desktop analysis"}}

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            server, "ask", side_effect=analyse
        ):
            worker = threading.Thread(
                target=server._testarossa_continuous_vision_worker,
                args=(browser, session),
                daemon=True,
            )
            worker.start()
            self.assertTrue(self.wait_for(lambda: session["last_success_at"] > 0))
            session["stop_event"].set()
            worker.join(1.0)

        self.assertEqual(model_counter[0], 2)
        self.assertEqual(session["visual_context"]["analysis"], "Recovered desktop analysis")
        self.assertIsNone(session["last_error"])

    def test_cleanup_failure_is_propagated_and_local_stop_is_set(self):
        session = make_session()

        with mock.patch.object(
            server, "inspect_visual", side_effect=RuntimeError("observer unavailable")
        ):
            with self.assertRaisesRegex(RuntimeError, "observer unavailable"):
                server._stop_vision_observer_session(session)

        self.assertTrue(session["stop_event"].is_set())


class VisionRouteLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.sessions = mock.patch.dict(server.VISION_SESSIONS, {}, clear=True)
        self.sessions.start()
        self.addCleanup(self.sessions.stop)
        self.dummy_hub = DummyHub()
        self.hub_patch = mock.patch.object(hub, "get_hub", return_value=self.dummy_hub)
        self.hub_patch.start()
        self.addCleanup(self.hub_patch.stop)
        self.routes_patch = mock.patch.object(hub_routes, "handle_post", return_value=False)
        self.routes_patch.start()
        self.addCleanup(self.routes_patch.stop)
        self.thread_patch = mock.patch.object(server.threading, "Thread", FakeThread)
        self.thread_patch.start()
        self.addCleanup(self.thread_patch.stop)

    def test_start_and_stop_are_end_to_end_and_cleanup_is_confirmed(self):
        calls = []

        def inspect(operation, token=None):
            calls.append((operation, token))
            if operation == "vision_start":
                return {
                    "session_token": "s" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_stop":
                return {"active": False, "session_cleared": True}
            raise AssertionError(operation)

        with mock.patch.object(server, "inspect_visual", side_effect=inspect):
            start = FakeHandler("/api/vision/start", {"interval_seconds": 5})
            server.App.do_POST(start)
            self.assertEqual(start.response[0], 200)
            self.assertTrue(start.response[1]["continuous"])
            self.assertIn("browser-test", server.VISION_SESSIONS)

            stop = FakeHandler("/api/vision/stop", {})
            server.App.do_POST(stop)
            self.assertEqual(stop.response, (200, {"ok": True, "active": False}))
            self.assertNotIn("browser-test", server.VISION_SESSIONS)

        self.assertEqual(calls[0][0], "vision_start")
        self.assertEqual(calls[1], ("vision_stop", "s" * 40))
        self.assertTrue(self.dummy_hub.finished)

    def test_verify_screen_releases_capture_lock_and_preserves_newer_context(self):
        browser = "browser-test"
        session = make_session()
        session["visual_context"] = {
            "captured_at": 590.0, "analysis": "Previous frame",
        }
        server.VISION_SESSIONS[browser] = session
        screenshot_calls = []

        def inspect(operation, token=None):
            screenshot_calls.append((operation, token))
            if operation == "vision_capture":
                return screenshot(600.0)
            raise AssertionError(operation)

        tool_response = {
            "message": {
                "content": "",
                "tool_calls": [{
                    "function": {
                        "name": "verify_screen",
                        "arguments": {"question": "Did the dialog close?"},
                    }
                }],
            }
        }

        ask_calls = [0]

        def fake_ask(path, payload=None, *, priority="interactive"):
            ask_calls[0] += 1
            if ask_calls[0] == 1:
                return tool_response
            if payload and payload.get("model") == server.VISION_MODEL:
                self.assertFalse(session["capture_lock"].locked())
                # Simulate the continuous worker completing a newer frame
                # while verification analyses its own captured screenshot.
                session["visual_context"] = {
                    "captured_at": 700.0, "analysis": "Newer worker frame",
                }
                return {"message": {"content": json.dumps({
                    "status": "confirmed", "evidence": "The dialog is closed",
                })}}
            return {"message": {"content": "Verification completed"}}

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            server, "ask", side_effect=fake_ask
        ):
            answer, proposals = server.chat_with_development_tools(
                [{"role": "user", "content": "Verify the dialog closed"}],
                browser=browser,
            )

        self.assertEqual(answer, "Verification completed")
        self.assertEqual(proposals, [])
        self.assertEqual(screenshot_calls, [("vision_capture", "t" * 40)])
        self.assertEqual(session["visual_context"]["captured_at"], 700.0)
        self.assertEqual(session["visual_context"]["analysis"], "Newer worker frame")
        self.assertEqual(session["captures"], 1)

    def test_worker_start_failure_rolls_back_visual_session(self):
        calls = []

        def inspect(operation, token=None):
            calls.append((operation, token))
            if operation == "vision_start":
                return {
                    "session_token": "f" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_stop":
                return {"active": False, "session_cleared": True}
            raise AssertionError(operation)

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            FakeThread, "start", side_effect=RuntimeError("thread start failed")
        ):
            handler = FakeHandler("/api/vision/start", {"interval_seconds": 5})
            server.App.do_POST(handler)

        self.assertEqual(handler.response[0], 502)
        self.assertEqual(calls, [
            ("vision_start", None),
            ("vision_stop", "f" * 40),
        ])
        self.assertNotIn("browser-test", server.VISION_SESSIONS)
        self.assertIn(("task-test", False, "Observation startup failed; Windows cleanup confirmed"),
                      self.dummy_hub.finished)

    def test_worker_start_failure_retains_retryable_cleanup_if_windows_stop_fails(self):
        calls = []

        def inspect(operation, token=None):
            calls.append((operation, token))
            if operation == "vision_start":
                return {
                    "session_token": "g" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_stop":
                raise RuntimeError("observer unavailable")
            raise AssertionError(operation)

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            FakeThread, "start", side_effect=RuntimeError("thread start failed")
        ):
            handler = FakeHandler("/api/vision/start", {"interval_seconds": 5})
            server.App.do_POST(handler)

        self.assertEqual(handler.response[0], 502)
        retained = server.VISION_SESSIONS["browser-test"]
        self.assertTrue(retained["stop_event"].is_set())
        self.assertTrue(retained["cleanup_pending"])
        self.assertEqual(retained["last_error"], "ObserverCleanupFailed")

    def test_manual_capture_renews_expired_observer_token_before_capture(self):
        session = make_session(refresh_at=0)
        server.VISION_SESSIONS["browser-test"] = session
        calls = []

        def inspect(operation, token=None):
            calls.append((operation, token))
            if operation == "vision_start":
                return {
                    "session_token": "m" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_capture":
                self.assertEqual(token, "m" * 40)
                return screenshot(500.0)
            if operation == "vision_stop":
                return {"active": False, "session_cleared": True}
            raise AssertionError(operation)

        with mock.patch.object(server, "inspect_visual", side_effect=inspect), mock.patch.object(
            server, "ask", return_value={"message": {"content": "Manual frame analysis"}}
        ):
            handler = FakeHandler("/api/vision/capture", {})
            server.App.do_POST(handler)

        self.assertEqual(handler.response[0], 200)
        self.assertEqual(calls, [
            ("vision_start", None),
            ("vision_stop", "t" * 40),
            ("vision_capture", "m" * 40),
        ])
        self.assertEqual(session["token"], "m" * 40)
        self.assertEqual(session["captures"], 1)
        self.assertEqual(session["visual_context"]["analysis"], "Manual frame analysis")

    def test_status_reports_cleanup_pending_as_not_active(self):
        session = make_session()
        session["cleanup_pending"] = True
        session["stop_event"].set()
        session["worker"] = FakeThread()
        server.VISION_SESSIONS["browser-test"] = session

        with mock.patch.object(hub_routes, "handle_get", return_value=False):
            handler = FakeHandler("/api/vision/status?after=0")
            server.App.do_GET(handler)

        self.assertEqual(handler.response[0], 200)
        payload = handler.response[1]
        self.assertFalse(payload["active"])
        self.assertFalse(payload["continuous"])
        self.assertFalse(payload["worker_alive"])
        self.assertTrue(payload["cleanup_pending"])

    def test_failed_stop_keeps_retryable_cleanup_state(self):
        calls = []

        def inspect(operation, token=None):
            calls.append(operation)
            if operation == "vision_start":
                return {
                    "session_token": "r" * 40,
                    "expires_in": 60,
                    "screenshot_persistence": False,
                }
            if operation == "vision_stop":
                if calls.count("vision_stop") == 1:
                    raise RuntimeError("temporary observer outage")
                return {"active": False, "session_cleared": True}
            raise AssertionError(operation)

        with mock.patch.object(server, "inspect_visual", side_effect=inspect):
            start = FakeHandler("/api/vision/start", {})
            server.App.do_POST(start)
            self.assertEqual(start.response[0], 200)

            first_stop = FakeHandler("/api/vision/stop", {})
            server.App.do_POST(first_stop)
            self.assertEqual(first_stop.response[0], 502)
            retained = server.VISION_SESSIONS["browser-test"]
            self.assertTrue(retained["cleanup_pending"])
            self.assertTrue(retained["stop_event"].is_set())

            retry_stop = FakeHandler("/api/vision/stop", {})
            server.App.do_POST(retry_stop)
            self.assertEqual(retry_stop.response[0], 200)
            self.assertNotIn("browser-test", server.VISION_SESSIONS)





class VisionChatObservationToolTests(unittest.TestCase):
    def setUp(self):
        self.sessions = mock.patch.dict(server.VISION_SESSIONS, {}, clear=True)
        self.sessions.start()
        self.addCleanup(self.sessions.stop)
        self.dummy_hub = DummyHub()
        self.hub_patch = mock.patch.object(hub, "get_hub", return_value=self.dummy_hub)
        self.hub_patch.start()
        self.addCleanup(self.hub_patch.stop)

    def run_tool(self, tool_name, arguments, browser="browser-test"):
        first = {
            "message": {
                "content": "",
                "tool_calls": [{
                    "function": {"name": tool_name, "arguments": arguments}
                }],
            }
        }
        with mock.patch.object(
            server, "ask",
            side_effect=[first, {"message": {"content": "Completed."}}],
        ):
            return server.chat_with_development_tools(
                [{"role": "user", "content": "Manage screen observation."}],
                browser=browser,
            )

    def test_screen_observation_tools_are_registered(self):
        names = {
            item["function"]["name"] for item in server.DEVELOPMENT_TOOLS
        }
        self.assertIn("start_screen_observation", names)
        self.assertIn("stop_screen_observation", names)

    def test_first_frame_wait_requires_fresh_analysed_context(self):
        session = make_session()
        session["visual_context"] = {
            "captured_at": time.time(),
            "analysis": "Fresh desktop frame",
        }
        self.assertTrue(server._wait_for_first_vision_frame(session, timeout=0.1))

    def test_first_frame_wait_rejects_stale_context(self):
        session = make_session()
        session["visual_context"] = {
            "captured_at": time.time() - 90,
            "analysis": "Old desktop frame",
        }
        session["worker"] = type("LiveWorker", (), {"is_alive": lambda self: True})()
        self.assertFalse(server._wait_for_first_vision_frame(session, timeout=0.01))

    def test_first_frame_wait_exits_when_worker_stops(self):
        session = make_session()
        session["worker"] = FakeThread()
        self.assertFalse(server._wait_for_first_vision_frame(session, timeout=1.0))

    def test_start_tool_starts_continuous_observation(self):
        with mock.patch.object(server, "inspect_visual", return_value={
            "session_token": "s" * 40,
            "expires_in": 60,
            "screenshot_persistence": False,
        }), mock.patch.object(server, "_wait_for_first_vision_frame", return_value=True), mock.patch.object(server.threading, "Thread", FakeThread):
            answer, proposals = self.run_tool("start_screen_observation", {
                "interval_seconds": 10
            })

        session = server.VISION_SESSIONS["browser-test"]
        self.assertEqual(answer, "Completed.")
        self.assertEqual(proposals, [])
        self.assertEqual(session["interval_seconds"], 10)
        self.assertTrue(session["worker"].started)
        self.assertTrue(self.dummy_hub.updated)

    def test_start_tool_reuses_existing_live_observation(self):
        class LiveFakeThread(FakeThread):
            def is_alive(self):
                return True

        session = make_session(interval=15)
        session["worker"] = LiveFakeThread()
        session["worker"].start()
        server.VISION_SESSIONS["browser-test"] = session
        with mock.patch.object(server, "inspect_visual") as inspect, mock.patch.object(
            server, "_wait_for_first_vision_frame", return_value=True
        ), mock.patch.object(server.threading, "Thread", FakeThread):
            answer, _ = self.run_tool("start_screen_observation", {})

        self.assertEqual(answer, "Completed.")
        inspect.assert_not_called()
        self.assertIs(server.VISION_SESSIONS["browser-test"], session)

    def test_stop_tool_clears_windows_token_and_session(self):
        session = make_session()
        session["worker"] = FakeThread()
        server.VISION_SESSIONS["browser-test"] = session
        with mock.patch.object(server, "inspect_visual", return_value={
            "active": False, "session_cleared": True
        }) as inspect:
            answer, proposals = self.run_tool("stop_screen_observation", {})

        self.assertEqual(answer, "Completed.")
        self.assertEqual(proposals, [])
        self.assertNotIn("browser-test", server.VISION_SESSIONS)
        self.assertTrue(session["stop_event"].is_set())
        inspect.assert_called_once_with("vision_stop", session["token"])


class FakeThread:
    def __init__(self, *args, **kwargs):
        self.started = False

    def start(self):
        self.started = True

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


if __name__ == "__main__":
    unittest.main()
