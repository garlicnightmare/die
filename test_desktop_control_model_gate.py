import tempfile
import json
import time
import unittest
from unittest.mock import patch

import server


class DesktopControlModelApprovalTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.original_hub = server.hub.HUB
        self.test_hub = server.hub.reset_for_tests(self.tempdir.name)
        self.browser = "desktop-control-model-gate-test"

    def tearDown(self):
        try:
            self.test_hub.close()
        except Exception:
            pass
        server.hub.HUB = self.original_hub
        self.tempdir.cleanup()

    def invoke_model_tool(self, browser):
        tool_response = {
            "message": {
                "content": "",
                "tool_calls": [{
                    "function": {
                        "name": "control_computer",
                        "arguments": {
                            "action": "launch_app",
                            "args": {"app": "notepad"}
                        }
                    }
                }]
            }
        }
        final_response = {
            "message": {
                "content": "The request was processed."
            }
        }
        with patch.object(
            server, "ask", side_effect=[tool_response, final_response]
        ) as ask_mock, patch.object(
            server, "control_computer",
            return_value={"accepted": True, "action": "launch_app"}
        ) as control_mock:
            result = server.chat_with_development_tools(
                [{"role": "user", "content": "Open Notepad"}],
                browser=browser
            )
        return result, control_mock, ask_mock

    def test_model_control_rejected_without_browser_session(self):
        with self.assertRaises(PermissionError):
            self.invoke_model_tool(None)

    def test_missing_approval_creates_request_without_running_action(self):
        (answer, proposals), control_mock, _ = self.invoke_model_tool(
            self.browser
        )
        self.assertIn("approval", answer.lower())
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["type"], "desktop_control")
        self.assertEqual(
            proposals[0]["status"], "awaiting your approval"
        )
        self.assertEqual(proposals[0]["expires_in"], 180)
        control_mock.assert_not_called()

    def test_active_approval_allows_control(self):
        self.test_hub.grant(self.browser, seconds=300)
        (answer, proposals), control_mock, _ = self.invoke_model_tool(
            self.browser
        )
        self.assertEqual(answer, "The request was processed.")
        self.assertEqual(proposals, [])
        control_mock.assert_called_once_with(
            "launch_app", {"app": "notepad"}
        )

    def test_revoked_approval_requires_new_request(self):
        self.test_hub.grant(self.browser, seconds=300)
        self.test_hub.revoke(self.browser)
        (answer, proposals), control_mock, _ = self.invoke_model_tool(
            self.browser
        )
        self.assertIn("approval", answer.lower())
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["type"], "desktop_control")
        control_mock.assert_not_called()


class LocateScreenTargetDispatchTests(unittest.TestCase):
    def run_location(self, location):
        browser = "locate-screen-target-regression"
        session = {
            "visual_context": {
                "image_b64": "test-image",
                "width": 100,
                "height": 80,
                "captured_at": time.time(),
            }
        }

        with server.STATE_LOCK:
            previous = server.VISION_SESSIONS.get(browser)
            server.VISION_SESSIONS[browser] = session

        tool_response = {
            "message": {
                "content": "",
                "tool_calls": [{
                    "function": {
                        "name": "locate_screen_target",
                        "arguments": {"target": "Notepad editor"},
                    }
                }]
            }
        }
        vision_response = {
            "message": {"content": json.dumps(location)}
        }
        final_response = {
            "message": {"content": "Location lookup completed."}
        }

        try:
            with patch.object(
                server, "ask",
                side_effect=[tool_response, vision_response, final_response]
            ) as ask_mock:
                result = server.chat_with_development_tools(
                    [{"role": "user", "content": "Locate the Notepad editor."}],
                    browser=browser,
                )
            return result, ask_mock
        finally:
            with server.STATE_LOCK:
                if previous is None:
                    server.VISION_SESSIONS.pop(browser, None)
                else:
                    server.VISION_SESSIONS[browser] = previous

    def test_not_found_with_none_confidence_is_accepted(self):
        result, ask_mock = self.run_location({
            "found": False,
            "x": None,
            "y": None,
            "confidence": "none",
            "evidence": "Target is not visible.",
        })
        self.assertEqual(result[0], "Location lookup completed.")
        self.assertEqual(ask_mock.call_count, 3)
        vision_prompt = ask_mock.call_args_list[1].args[1]["messages"][0]["content"]
        self.assertIn("confidence must be exactly none", vision_prompt)

    def test_not_found_with_low_confidence_is_rejected(self):
        with self.assertRaisesRegex(
            RuntimeError, "Inconsistent target-not-found response"
        ):
            self.run_location({
                "found": False,
                "x": None,
                "y": None,
                "confidence": "low",
                "evidence": "Target may be obscured.",
            })

    def test_found_with_valid_coordinates_is_accepted(self):
        result, _ = self.run_location({
            "found": True,
            "x": 40,
            "y": 30,
            "confidence": "high",
            "evidence": "Visible editor area.",
        })
        self.assertEqual(result[0], "Location lookup completed.")

    def test_found_with_out_of_bounds_coordinates_is_rejected(self):
        with self.assertRaisesRegex(
            RuntimeError, "Target coordinates are invalid or outside screenshot"
        ):
            self.run_location({
                "found": True,
                "x": 100,
                "y": 30,
                "confidence": "high",
                "evidence": "Invalid coordinate.",
            })


if __name__ == "__main__":
    unittest.main()
