"""Additive HTTP routes for the redesigned Testarossa interface.

Installed from server.py with ``hub_routes.bind(globals())``. Handlers look up
server functions through that namespace at call time, so the existing,
validated implementations (broker calls, Windows observer client, approval
manager, desktop-control validation) are the ones that run. Nothing here
relaxes an existing approval gate.
"""
import json
import os
import re
import importlib.util
import sys
from pathlib import Path
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import parse_qs

import hub

_VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor"
if _VENDOR_DIR.is_dir() and str(_VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(_VENDOR_DIR))

S = {}
_BLENDER_CACHE = {"at": 0.0, "value": None}
BLENDER_CACHE_SECONDS = 3.0
STT_MAX_BYTES = 8 * 1024 * 1024


def bind(namespace):
    S.clear()
    S["ns"] = namespace


def _srv(name):
    return S["ns"][name]


def _hub():
    return hub.get_hub()


# ---- authentication (identical rules to the existing vision routes) -------
def _auth_get(h):
    ns = S["ns"]
    origin, host = h.headers.get("Origin"), h.headers.get("Host", "")
    if (origin and origin != ns["APP_ORIGIN"]) or (
        not origin and host != ns["APP_NETLOC"]
    ):
        h.send(403, {"error": "Valid browser origin required"})
        return None
    browser = h.browser_session()
    if not browser:
        h.send(403, {"error": "Browser session required"})
        return None
    return browser


def _auth_post(h):
    if not h.valid_origin():
        h.send(403, {"error": "Valid browser origin required"})
        return None
    browser = h.browser_session()
    if not browser:
        h.send(403, {"error": "Browser session required"})
        return None
    return browser


def _q1(query, name, default=None):
    values = query.get(name, [])
    return values[0] if len(values) == 1 else default


def _int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


# ---- GET -----------------------------------------------------------------
def handle_get(h, path, query):
    routes = {
        "/api/history": _get_history,
        "/api/history/item": _get_history_item,
        "/api/activity": _get_activity,
        "/api/hub/state": _get_state,
        "/api/blender/state": _get_blender,
        "/api/blender/stream": _get_blender_stream,
        "/api/voice/config": _get_voice_config,
    }
    fn = routes.get(path)
    if fn is None:
        return False
    browser = _auth_get(h)
    if browser:
        try:
            fn(h, browser, query)
        except Exception as exc:  # never leak internals to the browser
            print(f"Hub route {path} failed: {type(exc).__name__}", flush=True)
            h.send(500, {"error": "Request failed"})
    return True


def _get_history(h, browser, query):
    q = (_q1(query, "q", "") or "")[:100]
    h.send(200, {"ok": True, "conversations": _hub().conversations(
        _int(_q1(query, "limit"), 100, 1, 500), q or None)})


def _get_history_item(h, browser, query):
    conv = _hub().conversation(_q1(query, "id", ""))
    if conv is None:
        h.send(404, {"error": "Conversation not found"})
    else:
        h.send(200, {"ok": True, "conversation": conv})


def _get_activity(h, browser, query):
    h.send(200, {"ok": True, "activity": _hub().activity(
        _int(_q1(query, "after"), 0, 0, 2**62), _int(_q1(query, "limit"), 50, 1, 200))})


def _get_state(h, browser, query):
    hb = _hub()
    after = _int(_q1(query, "after"), 0, 0, 2**62)
    h.send(200, {
        "ok": True,
        "last_seq": hb.last_seq(),
        "activity": hb.activity(after, 100) if after else hb.activity(0, 12),
        "tasks": hb.task_list(),
        "approvals": hb.pending_cards(),
        "control_grant_seconds": hb.grant_remaining(browser),
    })


def _get_voice_config(h, browser, query):
    ns = S["ns"]
    h.send(200, {
        "ok": True,
        "secure_origin": str(ns["APP_ORIGIN"]).startswith("https://"),
        "stt_proxy": bool(os.environ.get("TESTAROSSA_STT_URL")),
        "wake_word": os.environ.get("TESTAROSSA_WAKE_WORD", "testarossa"),
        "neural_voice": _kokoro_paths_available(),
        "voice_name": "Testarossa • Kokoro af_sarah",
        "chat_stream": True,
    })


def _safe(label, fn):
    try:
        return fn(), None
    except Exception as exc:
        return None, f"{label}: {type(exc).__name__}"



def _get_blender_stream(h, browser, query):
    """Proxy one persistent authenticated Windows MJPEG stream to this browser."""
    h.close_connection = True
    upstream = _srv("open_blender_window_stream")()
    try:
        h.send_response(200)
        h.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        h.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        h.send_header("Pragma", "no-cache")
        h.send_header("Connection", "close")
        h.send_header("X-Accel-Buffering", "no")
        h.end_headers()

        with upstream:
            while True:
                chunk = upstream.read1(65536)
                if not chunk:
                    break
                h.wfile.write(chunk)
                h.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return
    except Exception as exc:
        print("Blender stream proxy ended: " + type(exc).__name__, flush=True)
        return

def _get_blender(h, browser, query):
    now = time.time()
    if _BLENDER_CACHE["value"] is not None and now - _BLENDER_CACHE["at"] < BLENDER_CACHE_SECONDS:
        value = dict(_BLENDER_CACHE["value"])
    else:
        inspect = _srv("inspect_computer")
        errors = {}
        status, err = _safe("status", lambda: inspect("blender_status"))
        if err:
            errors["status"] = err
        scene = project = None
        if status and status.get("running"):
            scene, err = _safe("scene", lambda: inspect("blender_scene_snapshot"))
            if err:
                errors["scene"] = err
            project, err = _safe("project", lambda: inspect("blender_project_snapshot"))
            if err:
                errors["project"] = err
        value = {
            "ok": True,
            "observer_reachable": status is not None,
            "connected": bool(status and status.get("running") and scene is not None),
            "status": status, "scene": scene, "project": project, "errors": errors,
            "checked_at": now,
        }
        _BLENDER_CACHE.update(at=now, value=dict(value))
    value["tasks"] = [t for t in _hub().task_list() if t["kind"] == "blender"][:5]
    h.send(200, value)



def _kokoro_paths_available():
    model = os.environ.get("TESTAROSSA_KOKORO_MODEL", "")
    voices = os.environ.get("TESTAROSSA_KOKORO_VOICES", "")
    return bool(model and voices and os.path.isfile(model) and os.path.isfile(voices)
                and importlib.util.find_spec("kokoro_onnx") is not None)


def _post_blender_capture(h, browser, route):
    data = _body(h, 64)
    if data != {}:
        raise ValueError("Blender capture accepts an empty object only")
    result, error = _safe("capture", _srv("inspect_blender_window"))
    if error:
        h.send(200, {"ok": True, "available": False, "error": error})
        return
    h.send(200, {"ok": True, "available": True, "capture": result})


_KOKORO = {
    "instance": None,
    "lock": __import__("threading").Lock(),
    "generation_lock": __import__("threading").Lock(),
}
_TTS_VOICE = "af_sarah"
_TTS_LANG = "en-us"
_TTS_STATE = {"lock": __import__("threading").Lock(), "latest": {}}
_TTS_CACHE = {"lock": __import__("threading").Lock(), "items": {}, "bytes": 0}
_TTS_CACHE_MAX_ITEMS = 24
_TTS_CACHE_MAX_BYTES = 8 * 1024 * 1024


def _int_env(name):
    try:
        value = int(os.environ.get(name, "").strip())
    except ValueError:
        return None
    return value if 1 <= value <= 64 else None


def _prof(event, **fields):
    try:
        S["ns"]["_profile"](event, **fields)
    except Exception:
        pass


def _build_kokoro(model, voices):
    from kokoro_onnx import Kokoro
    threads = _int_env("TESTAROSSA_KOKORO_THREADS")
    if threads and hasattr(Kokoro, "from_session"):
        # Optional: pin ONNX Runtime threads so synthesis does not fight the
        # speech-to-text service for cores. Falls back to the stock loader.
        try:
            import onnxruntime as ort
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads
            options.inter_op_num_threads = 1
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            session = ort.InferenceSession(
                model, sess_options=options, providers=["CPUExecutionProvider"]
            )
            return Kokoro.from_session(session, voices)
        except Exception as exc:
            print("Kokoro tuned session unavailable: " + type(exc).__name__, flush=True)
    return Kokoro(model, voices)


def _kokoro_instance():
    model = os.environ.get("TESTAROSSA_KOKORO_MODEL", "")
    voices = os.environ.get("TESTAROSSA_KOKORO_VOICES", "")
    if not model or not voices or not os.path.isfile(model) or not os.path.isfile(voices):
        raise RuntimeError("Testarossa neural voice model files are not installed")
    with _KOKORO["lock"]:
        if _KOKORO["instance"] is None:
            try:
                import kokoro_onnx  # noqa: F401
            except ImportError as exc:
                raise RuntimeError("kokoro-onnx is not installed") from exc
            started = time.perf_counter()
            _KOKORO["instance"] = _build_kokoro(model, voices)
            _prof("tts_model_loaded",
                  duration_ms=round((time.perf_counter() - started) * 1000, 2))
        return _KOKORO["instance"]


def warm_voice():
    """Load Kokoro and run one tiny synthesis so the first reply is not cold."""
    kokoro = _kokoro_instance()
    started = time.perf_counter()
    with _KOKORO["generation_lock"]:
        kokoro.create("Ready.", voice=_TTS_VOICE, speed=1.0, lang=_TTS_LANG)
    _prof("tts_warm", duration_ms=round((time.perf_counter() - started) * 1000, 2))


def warm_voice_async():
    """Warm the voice in the background. Only when its assets are installed."""
    flag = os.environ.get("TESTAROSSA_KOKORO_WARM", "1").strip().lower()
    if flag in {"0", "false", "no", "off"} or not _kokoro_paths_available():
        return False

    def run():
        try:
            warm_voice()
        except Exception as exc:
            print("Voice warm-up skipped: " + type(exc).__name__, flush=True)

    __import__("threading").Thread(target=run, name="testarossa-tts-warm", daemon=True).start()
    return True


def _pcm16_bytes(samples, sample_rate):
    """Float audio -> trimmed mono little-endian PCM16 bytes."""
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is not None:
        audio = np.nan_to_num(
            np.asarray(samples, dtype=np.float32).reshape(-1),
            nan=0.0, posinf=1.0, neginf=-1.0,
        )
        np.clip(audio, -1.0, 1.0, out=audio)
        if os.environ.get("TESTAROSSA_TTS_TRIM", "1").strip().lower() not in {"0", "false", "no", "off"}:
            # Kokoro pads each utterance with silence; trimming it shortens
            # the gap before first audio and between sentences.
            loud = np.flatnonzero(np.abs(audio) > 0.002)
            if loud.size:
                lead = int(0.02 * sample_rate)
                tail = int(0.08 * sample_rate)
                audio = audio[max(0, loud[0] - lead): min(audio.size, loud[-1] + 1 + tail)]
        return (audio * 32767.0).astype("<i2").tobytes()
    import array
    pcm = array.array("h")
    for sample in samples:
        pcm.append(int(max(-1.0, min(1.0, float(sample))) * 32767))
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm.tobytes()


def _wav_bytes(pcm, sample_rate):
    import io
    import wave
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(pcm)
    return out.getvalue()


def _cache_get(key):
    with _TTS_CACHE["lock"]:
        value = _TTS_CACHE["items"].pop(key, None)
        if value is not None:
            _TTS_CACHE["items"][key] = value  # most recently used
        return value


def _cache_put(key, value):
    with _TTS_CACHE["lock"]:
        old = _TTS_CACHE["items"].pop(key, None)
        if old is not None:
            _TTS_CACHE["bytes"] -= len(old)
        _TTS_CACHE["items"][key] = value
        _TTS_CACHE["bytes"] += len(value)
        while (len(_TTS_CACHE["items"]) > _TTS_CACHE_MAX_ITEMS
               or _TTS_CACHE["bytes"] > _TTS_CACHE_MAX_BYTES):
            _, dropped = next(iter(_TTS_CACHE["items"].items()))
            del _TTS_CACHE["items"][next(iter(_TTS_CACHE["items"]))]
            _TTS_CACHE["bytes"] -= len(dropped)


def _superseded(browser, session):
    """A newer speech session from this browser makes older requests moot."""
    if session is None:
        return False
    with _TTS_STATE["lock"]:
        latest = _TTS_STATE["latest"].get(browser, 0)
        if session > latest:
            if len(_TTS_STATE["latest"]) > 64:
                _TTS_STATE["latest"].clear()
            _TTS_STATE["latest"][browser] = session
            return False
        return session < latest


def _post_voice_speak(h, browser, route):
    data = _body(h, 8192)
    session = data.get("session")
    if (set(data) - {"session"} != {"text", "rate"} or type(data["text"]) is not str
            or not data["text"].strip() or len(data["text"]) > 3000
            or type(data["rate"]) not in (int, float)
            or not 0.7 <= float(data["rate"]) <= 1.4
            or (session is not None and (type(session) is not int
                                         or not 0 <= session < 2**53))):
        raise ValueError("Invalid speech request")
    text = re.sub(r"\s+", " ", data["text"]).strip()
    rate = float(data["rate"])
    try:
        S["ns"]["ACTIVITY"].touch()
    except Exception:
        pass
    if _superseded(browser, session):
        h.send(409, {"error": "Superseded by a newer speech request"})
        return

    key = (text, round(rate, 3))
    cached = _cache_get(key)
    if cached is not None:
        _prof("tts_synth", chars=len(text), cached=True)
        h.send(200, cached, "audio/wav")
        return

    try:
        kokoro = _kokoro_instance()
        waited = time.perf_counter()
        with _KOKORO["generation_lock"]:
            # Stale requests (the user interrupted or a newer reply started)
            # must not hold the single synthesizer for their full duration.
            if _superseded(browser, session):
                h.send(409, {"error": "Superseded by a newer speech request"})
                return
            started = time.perf_counter()
            samples, sample_rate = kokoro.create(
                text, voice=_TTS_VOICE, speed=rate, lang=_TTS_LANG
            )
            synth_ms = (time.perf_counter() - started) * 1000
    except RuntimeError as exc:
        h.send(503, {"error": str(exc)})
        return
    wav = _wav_bytes(_pcm16_bytes(samples, int(sample_rate)), sample_rate)
    audio_ms = max(0.0, (len(wav) - 44) / 2 / float(sample_rate) * 1000)
    _cache_put(key, wav)
    _prof(
        "tts_synth", chars=len(text), cached=False,
        queue_ms=round((started - waited) * 1000, 2),
        synth_ms=round(synth_ms, 2), audio_ms=round(audio_ms, 2),
        rtf=round(synth_ms / audio_ms, 3) if audio_ms else None,
    )
    h.send(200, wav, "audio/wav")


def _post_chat_prewarm(h, browser, route):
    data = _body(h, 64)
    if data:
        raise ValueError("Prewarm accepts an empty object only")
    ns = S["ns"]
    ns["note_interactive_intent"]()
    started = ns["prewarm_chat_model_async"]()
    h.send(200, {"ok": True, "started": bool(started)})


# ---- POST ----------------------------------------------------------------
def handle_post(h, route):
    table = {
        "/api/history/delete": _post_history_delete,
        "/api/files/list": _post_files,
        "/api/files/read": _post_files,
        "/api/files/validate": _post_files,
        "/api/files/propose-dir": _post_propose_dir,
        "/api/control/request": _post_control_request,
        "/api/control/approve": _post_control_decide,
        "/api/control/reject": _post_control_decide,
        "/api/control/revoke": _post_control_revoke,
        "/api/control/act": _post_control_act,
        "/api/voice/transcribe": _post_transcribe,
        "/api/blender/capture": _post_blender_capture,
        "/api/voice/speak": _post_voice_speak,
        "/api/chat/prewarm": _post_chat_prewarm,
    }
    fn = table.get(route)
    if fn is None:
        return False
    browser = _auth_post(h)
    if not browser:
        return True
    try:
        fn(h, browser, route)
    except ValueError as exc:
        print(f"Hub rejected {route}: {exc}", flush=True)
        h.send(400, {"error": "Invalid request"})
    except Exception as exc:
        print(f"Hub route {route} failed: {type(exc).__name__}", flush=True)
        _hub().log("error", "Request failed: " + route.rsplit("/", 1)[-1], "error", type(exc).__name__)
        h.send(502, {"error": "The operation was rejected or could not be completed"})
    return True


def _body(h, maximum=8192):
    data = _srv("read_body")(h, maximum)
    if type(data) is not dict:
        raise ValueError("Body must be an object")
    return data


def _post_history_delete(h, browser, route):
    data = _body(h, 1024)
    if set(data) != {"id"} or type(data["id"]) is not str:
        raise ValueError("Invalid conversation id")
    ok = _hub().delete_conversation(data["id"])
    h.send(200 if ok else 404, {"ok": ok})


def _post_files(h, browser, route):
    data = _body(h, 2048)
    if set(data) != {"path"} or type(data["path"]) is not str or not data["path"].strip():
        raise ValueError("Invalid path")
    op = {"/api/files/list": "list_files", "/api/files/read": "read_file",
          "/api/files/validate": "validate_python"}[route]
    try:
        result = _srv("development_request")(op, {"path": data["path"]})
    except ValueError:
        raise
    except Exception as exc:
        _hub().log("files", f"{op.replace('_', ' ').title()} failed", "error", type(exc).__name__)
        h.send(502, {"ok": False, "error": "File service unavailable or request rejected"})
        return
    _hub().log("files", f"{op.replace('_', ' ').title()}: {data['path'][:80]}", "ok")
    h.send(200, {"ok": True, "operation": op, "result": result})


def _post_propose_dir(h, browser, route):
    data = _body(h, 2048)
    card = _srv("propose_directory")(data)  # existing validation; broker prepares the write
    card["type"] = "directory"
    _hub().register_card(card)
    _hub().log("approval", "Directory creation awaiting approval", "pending", card.get("path", ""))
    h.send(200, {"ok": True, "proposal": card})


def _post_control_request(h, browser, route):
    data = _body(h, 1024)
    if set(data) - {"reason"}:
        raise ValueError("Invalid request")
    reason = data.get("reason", "")
    if type(reason) is not str:
        raise ValueError("Invalid reason")
    card = {
        "type": "desktop_control", "proposal_id": str(uuid.uuid4()),
        "title": "Desktop control",
        "summary": "Allow Testarossa to use the mouse and keyboard on the Windows desktop "
                   f"for {hub.CONTROL_GRANT_SECONDS // 60} minutes.",
        "reason": reason[:200], "expires_in": 180, "status": "awaiting your approval",
    }
    _hub().register_card(card)
    _hub().log("approval", "Desktop control awaiting approval", "pending", reason[:200])
    h.send(200, {"ok": True, "proposal": card})


def _post_control_decide(h, browser, route):
    data = _body(h, 1024)
    if set(data) != {"proposal_id"} or type(data["proposal_id"]) is not str:
        raise ValueError("Invalid proposal id")
    item = _hub().pop_card(data["proposal_id"])
    if not item or item["card"].get("type") != "desktop_control" or item["expires_at"] < time.time():
        h.send(410, {"error": "Request expired or already used"})
        return
    if route.endswith("/approve"):
        _hub().grant(browser)
        _hub().log("control", "Desktop control approved", "ok",
                   f"Active for {hub.CONTROL_GRANT_SECONDS // 60} minutes")
        h.send(200, {"ok": True, "control_grant_seconds": _hub().grant_remaining(browser)})
    else:
        _hub().log("control", "Desktop control rejected", "info")
        h.send(200, {"ok": True, "rejected": True})


def _post_control_revoke(h, browser, route):
    data = _body(h, 64)
    if data:
        raise ValueError("Invalid request")
    if _hub().revoke(browser):
        _hub().log("control", "Desktop control revoked", "info")
    h.send(200, {"ok": True, "control_grant_seconds": 0})


_UI_ACTIONS = {"click", "move", "drag", "scroll", "type_text", "press_key", "press_chord",
               "launch_app", "switch_window", "close_window"}


def _post_control_act(h, browser, route):
    data = _body(h, 4096)
    action, args = data.get("action"), data.get("args", {})
    if set(data) - {"action", "args"} or action not in _UI_ACTIONS or type(args) is not dict:
        raise ValueError("Invalid control request")
    if not _hub().grant_remaining(browser):
        h.send(403, {"error": "Desktop control is not approved. Request approval first."})
        return
    args = dict(args)
    if action == "close_window":  # Alt+F4 aimed at an explicitly named foreground window
        action, args = "press_chord", {"keys": ["ALT", "F4"], "window_title": args.get("window_title")}
    if action in ("click", "move", "drag"):
        # Coordinates must refer to the exact frame the user clicked.
        # Geometry and image dimensions come only from this browser's
        # authenticated observation context, never from request-supplied data.
        coordinate_capture_at = args.pop("captured_at", None)
        if type(coordinate_capture_at) not in (int, float):
            h.send(409, {"error": "Screenshot timestamp is missing; capture the screen again"})
            return
        ns = S["ns"]
        with ns["STATE_LOCK"]:
            session = ns["VISION_SESSIONS"].get(browser)
            context = dict(session.get("visual_context") or {}) if session else {}
        captured_at = context.get("captured_at", 0)
        if (
            not context.get("desktop_geometry")
            or type(captured_at) not in (int, float)
            or time.time() - captured_at > 45
        ):
            h.send(409, {"error": "Screenshot is stale; capture again before clicking"})
            return
        if abs(float(coordinate_capture_at) - float(captured_at)) > 0.001:
            h.send(409, {"error": "Screenshot changed after the click target was located; click again on the latest frame"})
            return
        width, height = context.get("width"), context.get("height")
        if (
            type(width) is not int or not 1 <= width <= 32768
            or type(height) is not int or not 1 <= height <= 32768
        ):
            h.send(409, {"error": "Screenshot dimensions are unavailable; capture the screen again"})
            return
        args["desktop_geometry"] = {
            **context["desktop_geometry"],
            "image_width": width,
            "image_height": height,
        }
    title = (args.get("window_title") or args.get("title") or args.get("app") or "")
    try:
        result = _srv("control_computer")(action, args)
    except ValueError as exc:
        _hub().log("control", f"{action} rejected", "error", str(exc)[:200])
        h.send(400, {"ok": False, "error": str(exc)[:200]})
        return
    except Exception as exc:
        _hub().log("control", f"{action} failed", "error", type(exc).__name__)
        h.send(502, {"ok": False, "error": "Desktop action failed: " + type(exc).__name__})
        return
    _hub().log("control", f"{action.replace('_', ' ')} sent", "ok", str(title)[:120])
    h.send(200, {"ok": True, "result": result,
                 "note": "Accepted input is not proof of the outcome. Capture and check the screen."})


# ---- speech-to-text proxy (optional; Brave has no built-in recognition) ---
def _multipart(fields, filename, content_type, payload):
    boundary = "----tsr" + uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                  f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n').encode())
    parts.append(payload)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), boundary


def _post_transcribe(h, browser, route):
    url = os.environ.get("TESTAROSSA_STT_URL", "").strip()
    if not url:
        h.send(501, {"error": "No speech-to-text service is configured"})
        return
    try:  # The user just spoke: a chat request follows. Free the GPU for it.
        S["ns"]["note_interactive_intent"]()
    except Exception:
        pass
    ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not re.fullmatch(r"(audio|video)/[a-z0-9.+-]+", ctype):
        raise ValueError("Unsupported audio type")
    try:
        length = int(h.headers.get("Content-Length", "0"))
    except ValueError:
        raise ValueError("Bad length")
    if not 1 <= length <= STT_MAX_BYTES:
        raise ValueError("Audio size out of range")
    audio = h.rfile.read(length)
    if len(audio) != length:
        raise ValueError("Incomplete audio")
    ext = "webm" if "webm" in ctype else "ogg" if "ogg" in ctype else "wav" if "wav" in ctype else "mp4"
    body, boundary = _multipart(
        {"model": os.environ.get("TESTAROSSA_STT_MODEL", "whisper-1")}, f"speech.{ext}", ctype, audio)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            reply = json.loads(resp.read(1_000_000).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        _hub().log("voice", "Speech transcription failed", "error", type(exc).__name__)
        h.send(502, {"error": "Speech-to-text service unavailable"})
        return
    text = reply.get("text") if isinstance(reply, dict) else None
    if not isinstance(text, str):
        h.send(502, {"error": "Speech-to-text service returned an invalid response"})
        return
    h.send(200, {"ok": True, "text": text.strip()[:4000]})
