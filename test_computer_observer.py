import copy
import unittest
from computer_observer import (
    validate_result, ALLOWED_OPERATIONS,
    _validate_desktop_control_args, _validate_desktop_control_result,
)


def valid_object():
    return {
        "name": "Cube", "type": "MESH", "collections": ["Collection"],
        "location": [0.0, 0.0, 0.0],
        "rotation_euler": [0.0, 0.0, 0.0],
        "scale": [1.0, 1.0, 1.0], "dimensions": [2.0, 2.0, 2.0],
        "parent": None, "parent_type": "OBJECT",
        "hidden_viewport": False, "hidden_render": False,
        "modifiers": [],
        "materials": ["Material"],
        "constraints": [],
        "animation": {
            "action": None, "keyframes": None,
            "keyframes_available": False, "layers": 0, "slots": 0
        },
        "geometry": {"vertices": 8, "edges": 12, "polygons": 6}
    }


def valid_scene():
    return {
        "schema_version": 1,
        "captured_at": 1795164368.95,
        "blender_version": "5.3.0",
        "scene": {
            "name": "Scene", "frame_current": 1, "frame_start": 1,
            "frame_end": 250, "render_engine": "BLENDER_EEVEE",
            "resolution_x": 1920, "resolution_y": 1080,
            "resolution_percentage": 100, "camera": "Camera",
            "active_object": "Cube"
        },
        "summary": {
            "object_count": 1, "object_type_counts": {"MESH": 1},
            "objects_truncated": False, "mesh_count": 1,
            "armature_count": 0, "camera_count": 0, "light_count": 0
        },
        "objects": [valid_object()],
        "read_only": True
    }


def valid_project():
    obj = valid_object()
    global_obj = copy.deepcopy(obj)
    global_obj["scenes"] = ["Scene"]
    return {
        "schema_version": 3,
        "captured_at": 1795164368.95,
        "blender_version": "5.3.0",
        "project": {
            "filepath": "", "filename": None,
            "is_saved": False, "is_dirty": False,
            "scene_count": 1, "collection_count": 1,
            "material_count": 1, "action_count": 0, "object_count": 1
        },
        "scenes": [{
            "name": "Scene", "frame_current": 1, "frame_start": 1,
            "frame_end": 250, "render_engine": "BLENDER_EEVEE",
            "resolution_x": 1920, "resolution_y": 1080,
            "resolution_percentage": 100, "camera": "Camera",
            "active_object": "Cube", "object_count": 1,
            "objects": [copy.deepcopy(obj)], "objects_truncated": False
        }],
        "scenes_truncated": False,
        "collections": [{
            "name": "Collection", "parent": None, "children": [],
            "objects": ["Cube"], "objects_truncated": False
        }],
        "collections_truncated": False,
        "materials": [{"name": "Material", "users": 1, "use_nodes": True}],
        "materials_truncated": False,
        "actions": [],
        "actions_truncated": False,
        "objects": [global_obj],
        "objects_truncated": False,
        "summary": {
            "scene_count": 1, "collection_count": 1,
            "material_count": 1, "action_count": 0,
            "object_count": 1, "mesh_count": 1,
            "armature_count": 0, "camera_count": 0,
            "light_count": 0, "objects_truncated": False
        },
        "read_only": True
    }


class ObserverValidationTests(unittest.TestCase):
    def test_allowed_operations(self):
        self.assertEqual(ALLOWED_OPERATIONS, {
            "workstation", "blender_status",
            "blender_scene_snapshot", "blender_project_snapshot"
        })

    def test_valid_workstation(self):
        data = {
            "hostname": "DESKTOP", "os": "Windows",
            "architecture": "AMD64", "processor": "CPU", "python": "3.13.0"
        }
        self.assertEqual(validate_result("workstation", data), data)

    def test_rejects_extra_workstation_fields(self):
        data = {
            "hostname": "DESKTOP", "os": "Windows",
            "architecture": "AMD64", "processor": "CPU",
            "python": "3.13.0", "extra": "unexpected"
        }
        with self.assertRaises(ValueError):
            validate_result("workstation", data)

    def test_valid_blender_status(self):
        data = {
            "installed": True, "executable": r"D:\blender\blender.exe",
            "version": "Blender 5.3.0", "version_error": None, "running": True
        }
        self.assertEqual(validate_result("blender_status", data), data)

    def test_rejects_non_boolean_blender_flags(self):
        data = {
            "installed": "true", "executable": r"D:\blender\blender.exe",
            "version": "Blender", "version_error": None, "running": False
        }
        with self.assertRaises(ValueError):
            validate_result("blender_status", data)

    def test_rejects_unknown_operation(self):
        with self.assertRaises(ValueError):
            validate_result("execute_command", {})

    def test_rejects_wrong_result_type(self):
        with self.assertRaises(ValueError):
            validate_result("workstation", [])

    def test_valid_blender_scene(self):
        data = valid_scene()
        self.assertEqual(validate_result("blender_scene_snapshot", data), data)

    def test_scene_accepts_constraints_and_blender_53_animation(self):
        data = valid_scene()
        data["objects"][0]["constraints"] = [{
            "name": "Track", "type": "TRACK_TO", "target": "Camera"
        }]
        data["objects"][0]["animation"] = {
            "action": "Walk", "keyframes": 24,
            "keyframes_available": True, "layers": 1, "slots": 1
        }
        self.assertEqual(validate_result("blender_scene_snapshot", data), data)

    def test_rejects_scene_not_read_only(self):
        data = valid_scene()
        data["read_only"] = False
        with self.assertRaises(ValueError):
            validate_result("blender_scene_snapshot", data)

    def test_rejects_unknown_scene_fields(self):
        data = valid_scene()
        data["scene"]["execute"] = "anything"
        with self.assertRaises(ValueError):
            validate_result("blender_scene_snapshot", data)

    def test_rejects_non_finite_transform(self):
        data = valid_scene()
        data["objects"][0]["location"][0] = float("nan")
        with self.assertRaises(ValueError):
            validate_result("blender_scene_snapshot", data)

    def test_rejects_invalid_mesh_geometry(self):
        data = valid_scene()
        data["objects"][0]["geometry"]["vertices"] = -1
        with self.assertRaises(ValueError):
            validate_result("blender_scene_snapshot", data)

    def test_rejects_duplicate_scene_object_names(self):
        data = valid_scene()
        data["summary"]["object_count"] = 2
        data["objects"].append(copy.deepcopy(data["objects"][0]))
        with self.assertRaises(ValueError):
            validate_result("blender_scene_snapshot", data)

    def test_rejects_scene_object_overflow(self):
        data = valid_scene()
        data["objects"] = [data["objects"][0]] * 501
        with self.assertRaises(ValueError):
            validate_result("blender_scene_snapshot", data)

    def test_valid_project_snapshot(self):
        data = valid_project()
        self.assertEqual(validate_result("blender_project_snapshot", data), data)

    def test_project_requires_read_only(self):
        data = valid_project()
        data["read_only"] = False
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_wrong_schema(self):
        data = valid_project()
        data["schema_version"] = 2
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_unknown_top_level_field(self):
        data = valid_project()
        data["execute"] = True
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_non_finite_timestamp(self):
        data = valid_project()
        data["captured_at"] = float("inf")
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_invalid_action_metadata(self):
        data = valid_project()
        data["actions"] = [{
            "name": "Walk", "users": 1, "layers": 1, "slots": 1,
            "keyframes": None, "keyframes_available": True
        }]
        data["project"]["action_count"] = 1
        data["summary"]["action_count"] = 1
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_inconsistent_counts(self):
        data = valid_project()
        data["summary"]["object_count"] = 9
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_bad_constraint(self):
        data = valid_project()
        data["objects"][0]["constraints"] = [{"name": "Bad"}]
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)

    def test_project_rejects_non_finite_transform(self):
        data = valid_project()
        data["objects"][0]["location"][1] = float("nan")
        with self.assertRaises(ValueError):
            validate_result("blender_project_snapshot", data)


def valid_desktop_geometry():
    return {
        "image_source_width": 2560, "image_source_height": 1440,
        "virtual_left": 0, "virtual_top": 0,
        "virtual_width": 2560, "virtual_height": 1440,
        "image_width": 1280, "image_height": 720,
    }


class DesktopControlContractTests(unittest.TestCase):
    def test_click_contract_and_default_button(self):
        args = {
            "x": 1279, "y": 719,
            "desktop_geometry": valid_desktop_geometry(),
            "window_title": "Notepad",
        }
        normalized = _validate_desktop_control_args("click", args)
        self.assertEqual(normalized["button"], "left")
        self.assertEqual(normalized["x"], 1279)

    def test_click_rejects_coordinate_outside_captured_image(self):
        args = {
            "x": 1280, "y": 10,
            "desktop_geometry": valid_desktop_geometry(),
            "window_title": "Notepad",
        }
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("click", args)

    def test_click_rejects_boolean_coordinate(self):
        args = {
            "x": True, "y": 10,
            "desktop_geometry": valid_desktop_geometry(),
            "window_title": "Notepad",
        }
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("click", args)

    def test_click_rejects_malformed_geometry(self):
        geometry = valid_desktop_geometry()
        geometry["virtual_width"] = 0
        args = {
            "x": 10, "y": 10, "desktop_geometry": geometry,
            "window_title": "Notepad",
        }
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("click", args)

    def test_click_rejects_extra_fields(self):
        args = {
            "x": 10, "y": 10, "desktop_geometry": valid_desktop_geometry(),
            "window_title": "Notepad", "command": "unexpected",
        }
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("click", args)

    def test_input_requires_bounded_window_title(self):
        for title in ("", "   ", "x" * 121, 42):
            with self.subTest(title=title):
                with self.assertRaises(ValueError):
                    _validate_desktop_control_args(
                        "type_text", {"text": "hello", "window_title": title}
                    )

    def test_scroll_is_bounded_and_rejects_bool(self):
        self.assertEqual(
            _validate_desktop_control_args(
                "scroll", {"amount": -10, "window_title": "Browser"}
            )["amount"],
            -10,
        )
        for amount in (-11, 11, True, 1.5):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    _validate_desktop_control_args(
                        "scroll", {"amount": amount, "window_title": "Browser"}
                    )

    def test_text_input_is_bounded(self):
        self.assertEqual(
            len(_validate_desktop_control_args(
                "type_text", {"text": "x" * 500, "window_title": "Notepad"}
            )["text"]),
            500,
        )
        for value in ("", "x" * 501, 123):
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(ValueError):
                    _validate_desktop_control_args(
                        "type_text", {"text": value, "window_title": "Notepad"}
                    )

    def test_key_chord_normalizes_and_rejects_invalid_order(self):
        self.assertEqual(
            _validate_desktop_control_args(
                "press_chord", {"keys": ["ctrl", "shift", "s"], "window_title": "Editor"}
            )["keys"],
            ["CTRL", "SHIFT", "S"],
        )
        for keys in (["CTRL"], ["CTRL", "ALT"], ["S", "CTRL"],
                     ["CTRL", "CTRL", "S"], ["CTRL", "UNKNOWN"]):
            with self.subTest(keys=keys):
                with self.assertRaises(ValueError):
                    _validate_desktop_control_args(
                        "press_chord", {"keys": keys, "window_title": "Editor"}
                    )

    def test_launch_app_is_allowlisted_and_normalized(self):
        self.assertEqual(
            _validate_desktop_control_args("launch_app", {"app": "Notepad"}),
            {"app": "notepad"},
        )
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("launch_app", {"app": "powershell"})

    def test_switch_window_title_is_bounded(self):
        self.assertEqual(
            _validate_desktop_control_args("switch_window", {"title": "Blender"})["title"],
            "Blender",
        )
        for title in ("", " " * 2, "x" * 121, None):
            with self.subTest(title=title):
                with self.assertRaises(ValueError):
                    _validate_desktop_control_args("switch_window", {"title": title})

    def test_rejects_unknown_action_and_non_object_arguments(self):
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("execute", {})
        with self.assertRaises(ValueError):
            _validate_desktop_control_args("click", [])

    def test_validates_click_result_shape_and_values(self):
        result = {
            "action": "click", "accepted": True,
            "x": 2558, "y": 1438, "button": "left",
        }
        self.assertEqual(_validate_desktop_control_result("click", result), result)

    def test_rejects_unaccepted_or_mismatched_action_result(self):
        for result in (
            {"action": "move", "accepted": True, "x": 1, "y": 2},
            {"action": "click", "accepted": False, "x": 1, "y": 2, "button": "left"},
        ):
            with self.subTest(result=result):
                with self.assertRaises(RuntimeError):
                    _validate_desktop_control_result("click", result)

    def test_rejects_malformed_click_result(self):
        for button in ("launch", None, []):
            result = {
                "action": "click", "accepted": True,
                "x": 1, "y": 2, "button": button,
            }
            with self.subTest(button=button):
                with self.assertRaises(RuntimeError):
                    _validate_desktop_control_result("click", result)


    def test_rejects_malformed_returned_key_chords(self):
        for keys in (["CTRL", "CTRL"], ["CTRL", "UNKNOWN"],
                     ["S", "CTRL"], ["CTRL"], ["CTRL", 1]):
            result = {"action": "press_chord", "accepted": True, "keys": keys}
            with self.subTest(keys=keys):
                with self.assertRaises(RuntimeError):
                    _validate_desktop_control_result("press_chord", result)

    def test_accepts_supplementary_unicode_event_count(self):
        # "Aé😀" contains 3 Unicode code points but 4 UTF-16 code units.
        result = {
            "action": "type_text", "accepted": True,
            "characters": 3, "code_units": 4, "events": 8,
        }
        self.assertEqual(
            _validate_desktop_control_result("type_text", result), result
        )

    def test_rejects_wrong_utf16_code_unit_count(self):
        result = {
            "action": "type_text", "accepted": True,
            "characters": 3, "code_units": 2, "events": 4,
        }
        with self.assertRaises(RuntimeError):
            _validate_desktop_control_result("type_text", result)

    def test_rejects_wrong_keyboard_event_count(self):
        result = {
            "action": "type_text", "accepted": True,
            "characters": 3, "code_units": 4, "events": 6,
        }
        with self.assertRaises(RuntimeError):
            _validate_desktop_control_result("type_text", result)


if __name__ == "__main__":
    unittest.main()
