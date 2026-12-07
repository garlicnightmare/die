import ast
import unittest
from pathlib import Path


SERVER = Path(__file__).resolve().parents[1] / "server.py"


class ChatGenerationOptionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(SERVER.read_text())
        cls.chat_function = next(
            node for node in cls.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "chat_with_development_tools"
        )

    def get_request_payload(self):
        for node in ast.walk(self.chat_function):
            if not isinstance(node, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name)
                and target.id == "request_payload"
                for target in node.targets
            ):
                continue
            if not isinstance(node.value, ast.Dict):
                continue
            values = {
                key.value: value
                for key, value in zip(node.value.keys, node.value.values)
                if isinstance(key, ast.Constant)
                and isinstance(key.value, str)
            }
            return values
        self.fail("request_payload assignment not found")

    def test_chat_payload_uses_bounded_generation(self):
        payload = self.get_request_payload()
        options = payload.get("options")
        self.assertIsInstance(options, ast.Dict)
        values = {
            key.value: ast.literal_eval(value)
            for key, value in zip(options.keys, options.values)
            if isinstance(key, ast.Constant)
            and isinstance(key.value, str)
        }
        self.assertEqual(values["num_predict"], 128)

    def test_chat_payload_uses_tested_sampling_settings(self):
        payload = self.get_request_payload()
        options = payload["options"]
        values = {
            key.value: ast.literal_eval(value)
            for key, value in zip(options.keys, options.values)
            if isinstance(key, ast.Constant)
            and isinstance(key.value, str)
        }
        self.assertEqual(values["temperature"], 0.2)
        self.assertEqual(values["top_p"], 0.8)
        self.assertEqual(values["repeat_penalty"], 1.15)

    def test_chat_tools_remain_enabled(self):
        payload = self.get_request_payload()
        self.assertIn("tools", payload)
        self.assertIsInstance(payload["tools"], ast.Name)
        self.assertEqual(payload["tools"].id, "DEVELOPMENT_TOOLS")

    def test_chat_thinking_remains_disabled(self):
        payload = self.get_request_payload()
        self.assertIsInstance(payload["think"], ast.Constant)
        self.assertIs(payload["think"].value, False)


if __name__ == "__main__":
    unittest.main()
