import tempfile
import unittest

from testarossa_intelligence.discovery import ToolDiscovery
from testarossa_intelligence.gateway import ToolGateway
from testarossa_intelligence.registry import Registry, TOOLS
from testarossa_intelligence.runtime import TestarossaRuntime


class FakeExecutor:
    def __init__(self):
        self.calls = []

    def execute(self, prepared):
        self.calls.append(prepared)
        return {"ok": True, "tool": prepared.tool_name}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.discovery = ToolDiscovery(TOOLS)

    def test_mutations_hidden_by_default(self):
        results = self.discovery.discover("file change")
        self.assertTrue(all(
            item.tool.risk == "read" and not item.tool.approval_required
            for item in results
        ))

    def test_mutations_can_be_discovered_without_execution_permission(self):
        results = self.discovery.discover(
            "file change", include_mutations=True
        )
        self.assertTrue(any(item.tool.risk == "mutation" for item in results))
        self.assertTrue(all(
            item.tool.approval_required
            for item in results if item.tool.risk == "mutation"
        ))

    def test_blank_query_rejected(self):
        with self.assertRaises(ValueError):
            self.discovery.discover("   ")

    def test_limit_is_bounded(self):
        with self.assertRaises(ValueError):
            self.discovery.discover("Blender", limit=21)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.gateway = ToolGateway()

    def test_exact_argument_schema_is_required(self):
        with self.assertRaises(ValueError):
            self.gateway.prepare("inspect_scene", {"extra": True})

    def test_mutation_requires_explicit_approval(self):
        with self.assertRaises(PermissionError):
            self.gateway.prepare("propose_directory", {"path": "example"})

    def test_read_call_is_prepared_without_approval(self):
        result = self.gateway.prepare("inspect_scene", {})
        self.assertFalse(result.approved)
        self.assertFalse(result.approval_required)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.executor = FakeExecutor()
        self.runtime = TestarossaRuntime(
            observer=lambda operation: {"operation": operation},
            memory_directory=self.temp.name,
            executor=self.executor,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_ranked_discovery_is_connected_to_runtime(self):
        results = self.runtime.discover_tools(query="Blender scene inspect")
        self.assertTrue(results)
        self.assertTrue(any(item["name"] == "inspect_scene" for item in results))
        self.assertIn("score", results[0])

    def test_mutation_discovery_does_not_execute_mutation(self):
        results = self.runtime.discover_tools(
            query="file change", include_mutations=True
        )
        # Discovery includes read and mutation matches; it never executes them.
        self.assertTrue(any(item["risk"] == "mutation" for item in results))
        self.assertTrue(all(item["approval_required"] for item in results
                            if item["risk"] == "mutation"))
        self.assertEqual(self.executor.calls, [])

    def test_mutations_hidden_by_default(self):
        results = self.runtime.discover_tools(query="file change")
        self.assertTrue(all(item["risk"] == "read" for item in results))

    def test_invalid_goal_is_rejected_before_executor(self):
        with self.assertRaises(ValueError):
            self.runtime.execute_read_tool("inspect_scene", {}, goal="")
        self.assertEqual(self.executor.calls, [])

    def test_invalid_stage_is_rejected_before_executor(self):
        with self.assertRaises(ValueError):
            self.runtime.execute_read_tool("inspect_scene", {}, stage=" ")
        self.assertEqual(self.executor.calls, [])

    def test_read_execution_records_success(self):
        result = self.runtime.execute_read_tool("inspect_scene", {})
        self.assertTrue(result["ok"])
        self.assertEqual(len(self.executor.calls), 1)
        self.assertTrue(self.runtime.recent_experiences())

    def test_unapproved_mutation_capability_plan_is_rejected(self):
        proposal = {
            "goal": "Change a workspace file",
            "steps": [{
                "id": "write",
                "title": "Prepare file change",
                "description": "Prepare a change for review",
                "capability": "workspace.write",
                "depends_on": [],
                "verification": "Review proposal",
                "requires_user_approval": False,
            }],
        }
        with self.assertRaisesRegex(
            ValueError, "approval_required_for_mutation_capability"
        ):
            self.runtime.validate_plan(proposal)

    def test_approved_mutation_plan_validates_but_cannot_execute(self):
        proposal = {
            "goal": "Prepare a workspace change",
            "steps": [{
                "id": "write",
                "title": "Prepare file change",
                "description": "Prepare a change for review",
                "capability": "workspace.write",
                "depends_on": [],
                "verification": "Review proposal",
                "requires_user_approval": True,
            }],
        }
        plan = self.runtime.validate_plan(proposal)
        with self.assertRaises(PermissionError):
            self.runtime.execute_plan_step(
                plan, "write", "propose_file_change",
                {"path": "x", "content": "y", "expected_sha256": "0" * 64},
            )

    def test_approved_plan_step_only_stages_pending_proposal(self):
        proposal = {
            "goal": "Prepare a workspace change",
            "steps": [{
                "id": "write",
                "title": "Prepare file change",
                "description": "Stage a change for user review",
                "capability": "workspace.write",
                "depends_on": [],
                "verification": "Approve the pending file proposal",
                "requires_user_approval": True,
            }],
        }
        staged = []
        runtime = TestarossaRuntime(
            observer=lambda operation: {},
            memory_directory=self.temp.name,
            executor=self.executor,
            proposal_executor=lambda name, args: staged.append((name, args)) or {
                "proposal_id": "pending-123",
                "status": "awaiting your approval",
            },
        )
        plan = runtime.validate_plan(proposal)
        result = runtime.prepare_plan_step(
            plan, "write", "propose_file_change",
            {"path": "x.py", "content": "x = 1", "expected_sha256": None},
        )
        self.assertEqual(result["status"], "awaiting your approval")
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0][0], "propose_file_change")
        self.assertEqual(self.executor.calls, [])

    def test_approved_plan_step_requires_proposal_executor(self):
        proposal = {
            "goal": "Prepare a workspace change",
            "steps": [{
                "id": "write",
                "title": "Prepare file change",
                "description": "Stage a change for user review",
                "capability": "workspace.write",
                "depends_on": [],
                "verification": "Approve the pending file proposal",
                "requires_user_approval": True,
            }],
        }
        plan = self.runtime.validate_plan(proposal)
        with self.assertRaisesRegex(
            RuntimeError, "approval_proposal_executor_unavailable"
        ):
            self.runtime.prepare_plan_step(
                plan, "write", "propose_file_change",
                {"path": "x.py", "content": "x", "expected_sha256": None},
            )

    def test_custom_registry_is_used_by_gateway(self):
        custom = Registry([TOOLS[0]])
        runtime = TestarossaRuntime(
            observer=lambda operation: {},
            memory_directory=self.temp.name,
            registry=custom,
            executor=self.executor,
        )
        self.assertEqual(
            runtime.gateway.prepare("inspect_workstation", {}).tool_name,
            "inspect_workstation",
        )
        with self.assertRaises(ValueError):
            runtime.gateway.prepare("inspect_scene", {})


if __name__ == "__main__":
    unittest.main()
