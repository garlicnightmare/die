import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import hub
import server

CAPTURE_GEOMETRY = {
    "image_source_width": 1920, "image_source_height": 1080,
    "virtual_left": 0, "virtual_top": 0, "virtual_width": 1920, "virtual_height": 1080,
}
GEOMETRY = {**CAPTURE_GEOMETRY, "image_width": 1280, "image_height": 720}


class HubRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = hub.reset_for_tests(self.tmp.name)
        hub_routes_cache = server.hub_routes._BLENDER_CACHE
        hub_routes_cache.update(at=0.0, value=None)
        self.token = "hub-route-test-browser-session"
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        with server.STATE_LOCK:
            server.SESSIONS[self.token] = time.time() + 600
        self.addCleanup(self.cleanup_server)
        self.addCleanup(self.restore_hub)

    def restore_hub(self):
        self.hub.db.close()
        hub.HUB = None

    def cleanup_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        with server.STATE_LOCK:
            server.SESSIONS.pop(self.token, None)
            server.VISION_SESSIONS.pop(self.token, None)

    def call(self, method, route, payload=None, origin=server.APP_ORIGIN, cookie=True, host=None):
        headers = {"Content-Type": "application/json"}
        if origin is not None:
            headers["Origin"] = origin
        if cookie:
            headers["Cookie"] = "baby_approval_session=" + self.token
        if host:
            headers["Host"] = host
        data = None if method == "GET" else json.dumps({} if payload is None else payload).encode()
        req = urllib.request.Request(self.url + route, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    # ---- authentication -------------------------------------------------
    def test_every_new_route_requires_session_and_origin(self):
        for route in ("/api/history", "/api/activity", "/api/hub/state",
                      "/api/blender/state", "/api/voice/config"):
            self.assertEqual(self.call("GET", route, cookie=False)[0], 403, route)
            self.assertEqual(self.call("GET", route, origin="http://evil.example")[0], 403, route)
        for route in ("/api/history/delete", "/api/files/list", "/api/control/request",
                      "/api/control/act", "/api/voice/transcribe", "/api/files/propose-dir",
                      "/api/blender/capture", "/api/voice/speak"):
            self.assertEqual(self.call("POST", route, {}, cookie=False)[0], 403, route)
            self.assertEqual(self.call("POST", route, {}, origin="http://evil.example")[0], 403, route)

    def test_blender_capture_route_returns_dedicated_image(self):
        capture = {
            "image_b64": " /9j/ ".strip(), "media_type": "image/jpeg",
            "width": 800, "height": 600, "window_title": "Blender",
            "captured_at": int(time.time()),
        }
        with patch("server.inspect_blender_window", return_value=capture):
            status, body = self.call("POST", "/api/blender/capture", {})
        self.assertEqual(status, 200)
        self.assertTrue(body["available"])
        self.assertEqual(body["capture"]["window_title"], "Blender")

    def test_blender_capture_route_reports_unavailable_without_failing_state(self):
        with patch("server.inspect_blender_window", side_effect=RuntimeError("observer offline")):
            status, body = self.call("POST", "/api/blender/capture", {})
        self.assertEqual(status, 200)
        self.assertFalse(body["available"])
        self.assertIn("RuntimeError", body["error"])

    def test_blender_capture_route_rejects_extra_fields(self):
        status, _ = self.call("POST", "/api/blender/capture", {"anything": True})
        self.assertEqual(status, 400)

    def test_voice_config_reports_neural_voice_assets(self):
        with patch.dict(os.environ, {"TESTAROSSA_KOKORO_MODEL": "/missing/model.onnx",
                                     "TESTAROSSA_KOKORO_VOICES": "/missing/voices.bin"}):
            status, body = self.call("GET", "/api/voice/config")
        self.assertEqual(status, 200)
        self.assertFalse(body["neural_voice"])

    def test_neural_speech_endpoint_returns_wav(self):
        class FakeKokoro:
            def create(self, text, voice, speed, lang):
                self.assertions = (text, voice, speed, lang)
                return [0.0, 0.25, -0.25, 0.0], 24000
        class FakeHandler:
            def __init__(self):
                self.result = None
            def send(self, code, payload, kind="application/json"):
                self.result = (code, payload, kind)
        handler = FakeHandler()
        with patch("server.hub_routes._body", return_value={"text": "Hello, Master.", "rate": 1.0}), \
             patch("server.hub_routes._kokoro_instance", return_value=FakeKokoro()):
            server.hub_routes._post_voice_speak(handler, self.token, "/api/voice/speak")
        code, payload, kind = handler.result
        self.assertEqual((code, kind), (200, "audio/wav"))
        self.assertTrue(payload.startswith(b"RIFF"))
        self.assertIn(b"WAVE", payload[:16])

    def test_storage_failure_never_breaks_the_real_operation(self):
        self.hub.db.close()  # simulate a broken/unavailable database
        with patch("server.chat_with_development_tools", return_value=("Still answered.", [])):
            status, body = self.call("POST", "/api/chat", {"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual((status, body["response"]), (200, "Still answered."))
        self.assertEqual(self.hub.log("x", "y"), 0)

    # ---- chat history -----------------------------------------------------
    def test_chat_is_persisted_and_reopenable(self):
        with patch("server.chat_with_development_tools", return_value=("Hello, Master.", [])):
            status, body = self.call("POST", "/api/chat", {
                "messages": [{"role": "user", "content": "Hi Testarossa"}], "channel": "voice"})
        self.assertEqual(status, 200)
        cid = body["conversation_id"]
        with patch("server.chat_with_development_tools", return_value=("Second.", [])):
            _, body2 = self.call("POST", "/api/chat", {
                "messages": [{"role": "user", "content": "again"}], "conversation_id": cid})
        self.assertEqual(body2["conversation_id"], cid)
        listing = self.call("GET", "/api/history")[1]["conversations"]
        self.assertEqual((len(listing), listing[0]["messages"], listing[0]["channel"]), (1, 4, "text"))
        conv = self.call("GET", "/api/history/item?id=" + cid)[1]["conversation"]
        self.assertEqual([m["content"] for m in conv["messages"]],
                         ["Hi Testarossa", "Hello, Master.", "again", "Second."])
        self.assertEqual(conv["messages"][0]["channel"], "voice")
        self.assertEqual(self.call("GET", "/api/history/item?id=nope")[0], 404)
        self.assertEqual(self.call("POST", "/api/history/delete", {"id": cid})[0], 200)
        self.assertEqual(self.call("GET", "/api/history")[1]["conversations"], [])

    def test_failed_chat_is_logged_not_hidden(self):
        with patch("server.chat_with_development_tools", side_effect=RuntimeError("down")):
            status, _ = self.call("POST", "/api/chat", {"messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(status, 502)
        last = self.call("GET", "/api/activity")[1]["activity"][-1]
        self.assertEqual((last["kind"], last["status"]), ("chat", "error"))

    # ---- approvals -------------------------------------------------------
    def test_proposals_appear_as_pending_and_can_be_decided(self):
        card = {"proposal_id": "11111111-1111-4111-8111-111111111111", "type": "directory",
                "path": "/work/new", "expires_in": 300, "status": "awaiting your approval"}
        with patch("server.chat_with_development_tools", return_value=("Proposed.", [card])):
            self.call("POST", "/api/chat", {"messages": [{"role": "user", "content": "make dir"}]})
        state = self.call("GET", "/api/hub/state")[1]
        self.assertEqual([a["proposal_id"] for a in state["approvals"]], [card["proposal_id"]])
        server.PENDING_SECRETS[card["proposal_id"]] = "secret"
        with patch("server.broker_call", return_value={"ok": True}) as broker:
            status, _ = self.call("POST", "/api/approve", {"proposal_id": card["proposal_id"]})
        self.assertEqual(status, 200)
        self.assertEqual(broker.call_args[0][0]["action"], "approve_write")
        self.assertEqual(self.call("GET", "/api/hub/state")[1]["approvals"], [])
        self.assertIn("Change approved", self.call("GET", "/api/activity")[1]["activity"][-1]["title"])

    def test_reject_removes_card_and_failure_is_logged(self):
        pid = "22222222-2222-4222-8222-222222222222"
        self.hub.register_card({"proposal_id": pid, "type": "directory", "path": "/p"})
        server.PENDING_SECRETS[pid] = "s"
        with patch("server.broker_call", side_effect=RuntimeError("broker down")):
            self.assertEqual(self.call("POST", "/api/reject", {"proposal_id": pid})[0], 502)
        self.assertEqual(self.call("GET", "/api/activity")[1]["activity"][-1]["status"], "error")

    # ---- Blender state ------------------------------------------------------
    def test_blender_state_reports_connection_truthfully(self):
        status_ok = {"installed": True, "executable": "C:/b.exe", "version": "Blender 5.3.0",
                     "version_error": None, "running": True}
        scene = {"scene": {"name": "Scene"}, "summary": {}, "objects": []}

        def inspect(op):
            return {"blender_status": status_ok, "blender_scene_snapshot": scene,
                    "blender_project_snapshot": {"project": {"name": "p"}}}[op]
        with patch("server.inspect_computer", side_effect=inspect):
            body = self.call("GET", "/api/blender/state")[1]
        self.assertTrue(body["connected"])
        self.assertEqual(body["status"]["version"], "Blender 5.3.0")

    def test_blender_state_when_observer_is_down_invents_nothing(self):
        with patch("server.inspect_computer", side_effect=OSError("unreachable")):
            body = self.call("GET", "/api/blender/state")[1]
        self.assertFalse(body["connected"])
        self.assertFalse(body["observer_reachable"])
        self.assertIsNone(body["scene"])
        self.assertIn("status", body["errors"])

    def test_blender_approval_creates_task_with_outcome(self):
        pid = "33333333-3333-4333-8333-333333333333"
        self.hub.register_card({"proposal_id": pid, "type": "blender", "project_slug": "demo"})
        mgr = server.blender_approval_manager()
        with patch.object(mgr, "approve", side_effect=server.BridgeExecutionError("bridge offline")):
            status, _ = self.call("POST", "/api/blender/approve", {"proposal_id": pid})
        self.assertEqual(status, 502)
        task = self.hub.task_list()[0]
        self.assertEqual((task["kind"], task["state"]), ("blender", "failed"))
        self.assertIn("bridge offline", task["error"])

    # ---- desktop control gate ------------------------------------------------
    def seed_vision(self, age=1.0):
        captured_at = time.time() - age
        with server.STATE_LOCK:
            server.VISION_SESSIONS[self.token] = {
                "token": "t", "expires_at": time.time() + 60, "captures": 0, "last_capture": 0.0,
                "visual_context": {"captured_at": captured_at, "desktop_geometry": dict(CAPTURE_GEOMETRY),
                                   "analysis": "desktop", "image_b64": "AA==", "width": 1280, "height": 720}}
        return captured_at

    def grant(self):
        card = self.call("POST", "/api/control/request", {"reason": "test"})[1]["proposal"]
        self.assertEqual(self.call("POST", "/api/control/approve", {"proposal_id": card["proposal_id"]})[0], 200)

    def test_control_is_refused_without_approval(self):
        with patch("server.control_computer") as ctl:
            status, body = self.call("POST", "/api/control/act", {"action": "launch_app", "args": {"app": "notepad"}})
        self.assertEqual(status, 403)
        ctl.assert_not_called()

    def test_control_request_reject_revoke_and_single_use(self):
        card = self.call("POST", "/api/control/request", {})[1]["proposal"]
        self.assertEqual(card["type"], "desktop_control")
        self.assertIn(card["proposal_id"], [a["proposal_id"] for a in self.call("GET", "/api/hub/state")[1]["approvals"]])
        self.assertTrue(self.call("POST", "/api/control/reject", {"proposal_id": card["proposal_id"]})[1]["rejected"])
        self.assertEqual(self.call("POST", "/api/control/approve", {"proposal_id": card["proposal_id"]})[0], 410)
        self.grant()
        self.assertGreater(self.call("GET", "/api/hub/state")[1]["control_grant_seconds"], 250)
        self.call("POST", "/api/control/revoke", {})
        self.assertEqual(self.call("GET", "/api/hub/state")[1]["control_grant_seconds"], 0)

    def test_approved_click_uses_server_side_geometry_not_request_geometry(self):
        captured_at = self.seed_vision()
        self.grant()
        forged = dict(GEOMETRY, virtual_left=9999)
        with patch("server.control_computer", return_value={"action": "click", "accepted": True}) as ctl:
            status, body = self.call("POST", "/api/control/act", {"action": "click", "args": {
                "x": 100, "y": 50, "window_title": "Notepad",
                "captured_at": captured_at, "desktop_geometry": forged}})
        self.assertEqual(status, 200)
        sent = ctl.call_args[0][1]
        self.assertEqual(sent["desktop_geometry"], GEOMETRY)
        self.assertNotIn("captured_at", sent)
        self.assertIn("not proof", body["note"])

    def test_approved_drag_uses_server_side_geometry_not_request_geometry(self):
        captured_at = self.seed_vision()
        self.grant()
        forged = dict(GEOMETRY, virtual_left=9999)
        with patch("server.control_computer", return_value={"action": "drag", "accepted": True}) as ctl:
            status, body = self.call("POST", "/api/control/act", {"action": "drag", "args": {
                "start_x": 100, "start_y": 50, "end_x": 300, "end_y": 250,
                "window_title": "Blender", "captured_at": captured_at,
                "desktop_geometry": forged}})
        self.assertEqual(status, 200)
        sent = ctl.call_args[0][1]
        self.assertEqual(sent["desktop_geometry"], GEOMETRY)
        self.assertNotIn("captured_at", sent)
        self.assertIn("not proof", body["note"])

    def test_click_rejects_missing_or_changed_frame_timestamp(self):
        captured_at = self.seed_vision()
        self.grant()
        with patch("server.control_computer") as ctl:
            missing = self.call("POST", "/api/control/act", {"action": "click", "args": {
                "x": 100, "y": 50, "window_title": "Notepad"}})
            changed = self.call("POST", "/api/control/act", {"action": "click", "args": {
                "x": 100, "y": 50, "window_title": "Notepad",
                "captured_at": captured_at - 1}})
        self.assertEqual(missing[0], 409)
        self.assertEqual(changed[0], 409)
        ctl.assert_not_called()

    def test_click_needs_fresh_observation(self):
        self.grant()
        with patch("server.control_computer") as ctl:
            self.assertEqual(self.call("POST", "/api/control/act", {"action": "click", "args": {
                "x": 1, "y": 1, "window_title": "N", "captured_at": time.time()}})[0], 409)
            stale_at = self.seed_vision(age=500)
            self.assertEqual(self.call("POST", "/api/control/act", {"action": "click", "args": {
                "x": 1, "y": 1, "window_title": "N", "captured_at": stale_at}})[0], 409)
        ctl.assert_not_called()

    def test_close_window_is_alt_f4_on_named_window_and_validation_errors_surface(self):
        self.grant()
        with patch("server.control_computer", return_value={"accepted": True}) as ctl:
            self.call("POST", "/api/control/act", {"action": "close_window", "args": {"window_title": "Notepad"}})
        self.assertEqual(ctl.call_args[0], ("press_chord", {"keys": ["ALT", "F4"], "window_title": "Notepad"}))
        status, body = self.call("POST", "/api/control/act", {"action": "launch_app", "args": {"app": "cmd"}})
        self.assertEqual(status, 400)  # the existing allowlist still applies (real validator, no mock)
        self.assertEqual(self.call("POST", "/api/control/act", {"action": "rm_rf", "args": {}})[0], 400)
        self.assertEqual(self.hub.activity()[-1]["status"], "error")

    def test_windows_side_failure_is_reported_not_hidden(self):
        self.grant()
        with patch("server.control_computer", side_effect=RuntimeError("Target window is not the foreground application")):
            status, body = self.call("POST", "/api/control/act", {"action": "type_text", "args": {
                "text": "hi", "window_title": "Notepad"}})
        self.assertEqual((status, body["ok"]), (502, False))

    # ---- files -----------------------------------------------------------------
    def test_files_list_goes_through_existing_broker_request(self):
        with patch("server.development_request", return_value={"entries": ["a.py"]}) as dev:
            status, body = self.call("POST", "/api/files/list", {"path": "/opt/x"})
        self.assertEqual((status, body["result"]), (200, {"entries": ["a.py"]}))
        dev.assert_called_once_with("list_files", {"path": "/opt/x"})
        self.assertEqual(self.call("POST", "/api/files/read", {"path": ""})[0], 400)

    def test_propose_directory_registers_pending_card(self):
        broker = {"proposal_id": "44444444-4444-4444-8444-444444444444", "approval_secret": "S3CR3T-VALUE-9f2",
                  "path": "/opt/x/new", "expires_in": 300}
        with patch("server.broker_call", return_value=broker):
            status, body = self.call("POST", "/api/files/propose-dir", {"path": "/opt/x/new"})
        self.assertEqual(status, 200)
        self.assertNotIn("S3CR3T-VALUE-9f2", json.dumps(body))  # secret never reaches the browser
        approvals = self.call("GET", "/api/hub/state")[1]["approvals"]
        self.assertEqual(approvals[0]["path"], "/opt/x/new")
        self.assertNotIn("S3CR3T-VALUE-9f2", json.dumps(approvals))
        self.assertEqual(server.PENDING_SECRETS[broker["proposal_id"]], "S3CR3T-VALUE-9f2")  # kept server-side only

    # ---- vision observation bookkeeping -------------------------------------------
    def test_observation_start_stop_create_task_and_activity(self):
        started = {"session_token": "tok", "expires_in": 60}
        with patch("server.inspect_visual", return_value=started) as vis, \
             patch("server._testarossa_continuous_vision_worker"):
            self.assertEqual(self.call("POST", "/api/vision/start", {"interval_seconds": 10})[0], 200)
            tasks = self.call("GET", "/api/hub/state")[1]["tasks"]
            self.assertEqual((tasks[0]["kind"], tasks[0]["state"]), ("screen", "running"))
            self.assertEqual(self.call("POST", "/api/vision/stop", {})[0], 200)
        tasks = self.call("GET", "/api/hub/state")[1]["tasks"]
        self.assertEqual(tasks[0]["state"], "done")
        titles = [a["title"] for a in self.call("GET", "/api/activity")[1]["activity"]]
        self.assertIn("Desktop observation started", titles)
        self.assertIn("Screen observation completed", titles)

    # ---- speech-to-text proxy ---------------------------------------------------------
    def raw_post(self, route, body, ctype):
        req = urllib.request.Request(self.url + route, data=body, method="POST", headers={
            "Content-Type": ctype, "Origin": server.APP_ORIGIN,
            "Cookie": "baby_approval_session=" + self.token})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_transcribe_not_configured_is_explicit(self):
        with patch.dict(os.environ, {"TESTAROSSA_STT_URL": ""}):
            self.assertEqual(self.raw_post("/api/voice/transcribe", b"abc", "audio/webm")[0], 501)

    def test_transcribe_forwards_audio_to_configured_service(self):
        seen = {}

        class Fake(BaseHTTPRequestHandler):
            def do_POST(inner):
                seen["body"] = inner.rfile.read(int(inner.headers["Content-Length"]))
                seen["ctype"] = inner.headers["Content-Type"]
                out = json.dumps({"text": " open notepad "}).encode()
                inner.send_response(200); inner.send_header("Content-Length", str(len(out))); inner.end_headers()
                inner.wfile.write(out)

            def log_message(inner, *a):
                pass
        stt = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=stt.serve_forever, daemon=True).start()
        self.addCleanup(stt.server_close)
        self.addCleanup(stt.shutdown)
        with patch.dict(os.environ, {"TESTAROSSA_STT_URL": "http://127.0.0.1:%d/v1/audio/transcriptions" % stt.server_address[1]}):
            status, body = self.raw_post("/api/voice/transcribe", b"RIFFfakeaudio", "audio/webm;codecs=opus")
            bad = self.raw_post("/api/voice/transcribe", b"x", "text/html")
        self.assertEqual((status, body["text"]), (200, "open notepad"))
        self.assertIn(b"RIFFfakeaudio", seen["body"])
        self.assertTrue(seen["ctype"].startswith("multipart/form-data"))
        self.assertEqual(bad[0], 400)

    def test_voice_config_reports_actual_configuration(self):
        with patch.dict(os.environ, {"TESTAROSSA_STT_URL": ""}):
            body = self.call("GET", "/api/voice/config")[1]
        self.assertFalse(body["stt_proxy"])
        self.assertFalse(body["secure_origin"])  # test origin is plain http


if __name__ == "__main__":
    unittest.main()


class SessionReuseTests(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.App)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/" % self.httpd.server_address[1]
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def load(self, cookie=None):
        req = urllib.request.Request(self.url, headers={"Cookie": cookie} if cookie else {})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.headers.get("Set-Cookie", "").split(";")[0]

    def test_reload_keeps_the_same_session_so_observation_is_not_orphaned(self):
        first = self.load()
        self.assertTrue(first.startswith("baby_approval_session="))
        self.assertEqual(self.load(first), first)
        self.assertNotEqual(self.load("baby_approval_session=forged-or-expired"), "baby_approval_session=forged-or-expired")


class HttpsOriginTests(unittest.TestCase):
    """The secure-microphone configuration: HTTPS origin behind a hostname."""
    def test_secure_cookie_and_hostname_origin(self):
        with patch.object(server, "APP_ORIGIN", "https://testarossa.lan:8775"), \
             patch.object(server, "APP_NETLOC", "testarossa.lan:8775"):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.App)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close); self.addCleanup(httpd.shutdown)
            base = "http://127.0.0.1:%d" % httpd.server_address[1]
            r = urllib.request.urlopen(urllib.request.Request(base + "/", headers={"Host": "testarossa.lan:8775"}), timeout=5)
            cookie = r.headers["Set-Cookie"]
            self.assertIn("Secure", cookie); self.assertIn("HttpOnly", cookie); self.assertIn("SameSite=Strict", cookie)
            sess = cookie.split(";")[0]
            ok = urllib.request.Request(base + "/api/hub/state", headers={"Host": "testarossa.lan:8775", "Cookie": sess})
            self.assertEqual(urllib.request.urlopen(ok, timeout=5).status, 200)
            wrong = urllib.request.Request(base + "/api/hub/state", headers={"Host": "evil.example:8775", "Cookie": sess})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(wrong, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

    def test_tls_is_off_without_certificate_variables(self):
        src = (server.__file__ and open(server.__file__, encoding="utf-8").read())
        self.assertIn('TESTAROSSA_TLS_CERT', src)
        self.assertFalse(os.environ.get("TESTAROSSA_TLS_CERT"))
