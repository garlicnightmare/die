"""Prevent repeated identical tool calls from trapping a task in retry loops."""
import hashlib
import json


class ToolCallGuard:
    """Suppress identical calls until task state changes; never repeats mutations."""

    _MUTATING_TOOLS = {
        "control_computer",
        "propose_directory",
        "propose_file_change",
        "testarossa_propose_blender_plan",
        "testarossa_prepare_plan_step",
        "start_screen_observation",
        "stop_screen_observation",
    }

    def __init__(self):
        self._seen = {}
        self._revision = 0

    @staticmethod
    def _fingerprint(name, arguments):
        raw = json.dumps(
            [name, arguments],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def is_duplicate(self, name, arguments):
        fingerprint = self._fingerprint(name, arguments)
        previous_revision = self._seen.get(fingerprint)
        if previous_revision is None:
            return False
        if name in self._MUTATING_TOOLS:
            return True
        return previous_revision == self._revision

    def record(self, name, arguments):
        self._seen[self._fingerprint(name, arguments)] = self._revision

    def note_state_change(self):
        """Allow fresh read/verification calls after a successful state change."""
        self._revision += 1
