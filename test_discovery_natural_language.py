import unittest

from testarossa_intelligence.discovery import ToolDiscovery
from testarossa_intelligence.registry import TOOLS


class NaturalLanguageDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.discovery = ToolDiscovery(TOOLS)

    def names(self, query, include_mutations=False):
        return {
            result.tool.name
            for result in self.discovery.discover(
                query,
                include_mutations=include_mutations,
                limit=20,
            )
        }

    def test_read_only_query_returns_read_capabilities(self):
        results = self.discovery.discover("read-only", limit=20)
        self.assertTrue(results)
        self.assertTrue(all(
            item.tool.risk == "read" and not item.tool.approval_required
            for item in results
        ))
        names = {item.tool.name for item in results}
        self.assertIn("inspect_blender", names)
        self.assertIn("read_workspace_file", names)

    def test_inspect_blender_query(self):
        names = self.names("inspect Blender")
        self.assertIn("inspect_blender", names)
        self.assertIn("inspect_scene", names)
        self.assertIn("inspect_project", names)

    def test_read_files_query(self):
        names = self.names("read files")
        self.assertIn("read_workspace_file", names)
        self.assertIn("list_workspace_files", names)

    def test_hyphen_and_underscore_are_equivalent(self):
        self.assertEqual(
            self.names("read-only"),
            self.names("read_only"),
        )

    def test_mutations_hidden_by_default(self):
        names = self.names("read-only")
        self.assertNotIn("propose_file_change", names)
        self.assertNotIn("propose_directory", names)
        self.assertNotIn("testarossa_propose_blender_plan", names)

    def test_mutations_discoverable_only_when_requested(self):
        names = self.names("mutation approval", include_mutations=True)
        self.assertIn("propose_file_change", names)
        self.assertIn("propose_directory", names)
        self.assertIn("testarossa_propose_blender_plan", names)


if __name__ == "__main__":
    unittest.main()
