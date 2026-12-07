import threading
import time
import unittest

import server


class InferenceSchedulerTests(unittest.TestCase):

    def test_only_one_inference_slot_is_active(self):
        scheduler = server._InferenceScheduler()
        lock = threading.Lock()
        active = 0
        maximum = 0
        errors = []

        def worker():
            nonlocal active, maximum
            try:
                with scheduler.slot("interactive"):
                    with lock:
                        active += 1
                        maximum = max(maximum, active)
                    time.sleep(0.04)
                    with lock:
                        active -= 1
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(maximum, 1)

    def test_interactive_request_precedes_waiting_background(self):
        scheduler = server._InferenceScheduler()
        order = []
        background_started = threading.Event()
        interactive_started = threading.Event()

        def wait_for_waiters(count):
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with scheduler._condition:
                    if len(scheduler._waiting) >= count:
                        return
                time.sleep(0.005)
            self.fail("Timed out waiting for scheduler queue")

        with scheduler.slot("foreground"):
            background = threading.Thread(
                target=lambda: self._record(
                    scheduler, "background", order, background_started
                )
            )
            background.start()
            wait_for_waiters(1)

            interactive = threading.Thread(
                target=lambda: self._record(
                    scheduler, "interactive", order, interactive_started
                )
            )
            interactive.start()
            wait_for_waiters(2)

        background.join(timeout=5)
        interactive.join(timeout=5)

        self.assertFalse(background.is_alive())
        self.assertFalse(interactive.is_alive())
        self.assertEqual(order, ["interactive", "background"])
        self.assertTrue(interactive_started.is_set())
        self.assertTrue(background_started.is_set())

    @staticmethod
    def _record(scheduler, name, order, started):
        with scheduler.slot(name):
            order.append(name)
            started.set()

    def test_invalid_priority_is_rejected(self):
        scheduler = server._InferenceScheduler()
        with self.assertRaises(ValueError):
            with scheduler.slot("urgent"):
                pass


if __name__ == "__main__":
    unittest.main()
