import unittest

from computer_observer import (
    MAX_VISUAL_IMAGE,
    _validate_blender_jpeg,
    _validate_desktop_control_args,
    _validate_desktop_control_result,
)


class BlenderJpegValidationTests(unittest.TestCase):
    def test_accepts_bounded_complete_jpeg_framing(self):
        payload = bytes((255, 216, 255, 217))
        self.assertIs(_validate_blender_jpeg(payload), payload)

    def test_rejects_missing_start_marker(self):
        with self.assertRaises(RuntimeError):
            _validate_blender_jpeg(b"not-a-jpeg" + bytes((255, 217)))

    def test_rejects_truncated_jpeg_without_end_marker(self):
        with self.assertRaises(RuntimeError):
            _validate_blender_jpeg(bytes((255, 216, 255)) + b"truncated")

    def test_rejects_oversized_jpeg(self):
        payload = bytes((255, 216, 255)) + (b"x" * (MAX_VISUAL_IMAGE - 2)) + bytes((255, 217))
        with self.assertRaises(RuntimeError):
            _validate_blender_jpeg(payload)

    def test_rejects_non_bytes_payload(self):
        with self.assertRaises(RuntimeError):
            _validate_blender_jpeg("not-bytes")

    def test_accepts_single_letter_blender_shortcut(self):
        args = {"key": "g", "window_title": "Blender"}
        self.assertEqual(
            _validate_desktop_control_args("press_key", args)["key"], "G"
        )

    def test_rejects_unapproved_single_key(self):
        with self.assertRaises(ValueError):
            _validate_desktop_control_args(
                "press_key", {"key": "@", "window_title": "Blender"}
            )

    def test_accepts_single_letter_key_confirmation(self):
        result = {
            "action": "press_key",
            "accepted": True,
            "key": "G",
        }
        self.assertIs(
            _validate_desktop_control_result("press_key", result), result
        )

    def test_rejects_unapproved_key_confirmation(self):
        with self.assertRaises(RuntimeError):
            _validate_desktop_control_result(
                "press_key",
                {"action": "press_key", "accepted": True, "key": "@"},
            )


if __name__ == "__main__":
    unittest.main()
