import unittest

from testarossa_intelligence.tool_discipline import ToolCallGuard


class ToolCallGuardTests(unittest.TestCase):
    def test_identical_read_is_suppressed_without_state_change(self):
        guard = ToolCallGuard()
        args = {"path": "src/main.py"}
        self.assertFalse(guard.is_duplicate("read_file", args))
        guard.record("read_file", args)
        self.assertTrue(guard.is_duplicate("read_file", args))

    def test_read_can_repeat_after_state_change(self):
        guard = ToolCallGuard()
        args = {"question": "Is the dialog open?"}
        guard.record("verify_screen", args)
        self.assertTrue(guard.is_duplicate("verify_screen", args))
        guard.note_state_change()
        self.assertFalse(guard.is_duplicate("verify_screen", args))

    def test_mutation_never_repeats_with_same_arguments_in_one_turn(self):
        guard = ToolCallGuard()
        args = {"action": "type_text", "args": {"text": "hello"}}
        guard.record("control_computer", args)
        guard.note_state_change()
        self.assertTrue(guard.is_duplicate("control_computer", args))

    def test_different_arguments_are_not_duplicates(self):
        guard = ToolCallGuard()
        guard.record("read_file", {"path": "a.py"})
        self.assertFalse(guard.is_duplicate("read_file", {"path": "b.py"}))

    def test_argument_key_order_does_not_bypass_duplicate_guard(self):
        guard = ToolCallGuard()
        guard.record("read_file", {"path": "a.py", "mode": "text"})
        self.assertTrue(guard.is_duplicate(
            "read_file", {"mode": "text", "path": "a.py"}
        ))



if __name__ == "__main__":
    unittest.main()
