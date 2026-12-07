import tempfile
import time
import unittest

import hub


class HubStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = hub.Hub(self.tmp.name)

    def test_empty_state_is_really_empty(self):
        self.assertEqual(self.hub.conversations(), [])
        self.assertEqual(self.hub.activity(), [])
        self.assertEqual(self.hub.task_list(), [])
        self.assertEqual(self.hub.pending_cards(), [])

    def test_history_persists_across_restart(self):
        cid = self.hub.new_conversation()
        self.hub.add_message(cid, "user", "Hello there, Testarossa", "voice")
        self.hub.add_message(cid, "assistant", "Yes, Master.", "voice")
        self.hub.db.close()
        reopened = hub.Hub(self.tmp.name)
        conv = reopened.conversation(cid)
        self.assertEqual([m["role"] for m in conv["messages"]], ["user", "assistant"])
        self.assertEqual(conv["messages"][0]["channel"], "voice")
        self.assertEqual(conv["title"], "Hello there, Testarossa")
        self.assertGreater(conv["messages"][0]["created"], 0)

    def test_search_delete_and_unknown_ids(self):
        a, b = self.hub.new_conversation(), self.hub.new_conversation()
        self.hub.add_message(a, "user", "render the character")
        self.hub.add_message(b, "user", "list my files")
        self.assertEqual([c["id"] for c in self.hub.conversations(query="render")], [a])
        self.assertEqual(self.hub.conversations(query="100%"), [])  # LIKE wildcards escaped
        self.assertTrue(self.hub.delete_conversation(a))
        self.assertIsNone(self.hub.conversation(a))
        self.assertFalse(self.hub.delete_conversation("not-a-real-id"))
        with self.assertRaises(ValueError):
            self.hub.add_message("x" * 36, "user", "orphan")
        with self.assertRaises(ValueError):
            self.hub.add_message(b, "system", "bad role")

    def test_activity_order_cursor_and_clipping(self):
        first = self.hub.log("screen", "one", "ok")
        second = self.hub.log("blender", "two", "error", "x" * 2000)
        self.hub.log("x", "three", "not-a-status")
        rows = self.hub.activity()
        self.assertEqual([r["title"] for r in rows], ["one", "two", "three"])
        self.assertEqual(rows[2]["status"], "info")
        self.assertLessEqual(len(rows[1]["detail"]), hub.MAX_DETAIL)
        self.assertEqual([r["title"] for r in self.hub.activity(after=first)], ["two", "three"])
        self.assertEqual(self.hub.last_seq(), second + 1)

    def test_task_lifecycle_logs_real_outcome(self):
        t = self.hub.start_task("blender", "Plan A")
        self.assertIsNone(self.hub.task_list()[0]["progress"])  # indeterminate, never invented
        self.hub.update_task(t, progress=0.5, note="halfway")
        self.assertEqual(self.hub.task_list()[0]["progress"], 0.5)
        self.hub.finish_task(t, False, error="boom")
        task = self.hub.task_list()[0]
        self.assertEqual((task["state"], task["error"]), ("failed", "boom"))
        self.assertEqual(self.hub.activity()[-1]["status"], "error")
        self.hub.update_task(t, progress=0.9)  # ignored after finishing
        self.assertEqual(self.hub.task_list()[0]["progress"], 0.5)

    def test_cards_expire_and_pop(self):
        self.hub.register_card({"proposal_id": "p1", "type": "directory", "expires_in": 300})
        self.hub.register_card({"proposal_id": "p2", "expires_in": 300, "content": "x" * 9000})
        cards = self.hub.pending_cards()
        self.assertEqual(len(cards), 2)
        self.assertTrue(next(c for c in cards if c["proposal_id"] == "p2")["content_truncated"])
        self.hub.cards["p1"]["expires_at"] = time.time() - 1
        self.assertEqual([c["proposal_id"] for c in self.hub.pending_cards()], ["p2"])
        self.assertIsNotNone(self.hub.pop_card("p2"))
        self.assertIsNone(self.hub.pop_card("p2"))

    def test_control_grant_expires_and_revokes(self):
        self.assertEqual(self.hub.grant_remaining("b"), 0)
        self.hub.grant("b", 60)
        self.assertGreater(self.hub.grant_remaining("b"), 50)
        self.assertEqual(self.hub.grant_remaining("other"), 0)
        self.hub.grants["b"] = time.time() - 1
        self.assertEqual(self.hub.grant_remaining("b"), 0)
        self.hub.grant("b", 60)
        self.assertTrue(self.hub.revoke("b"))
        self.assertFalse(self.hub.revoke("b"))


if __name__ == "__main__":
    unittest.main()
