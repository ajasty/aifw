from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from lib.node_refs import backend_authority, local_sql_node_id, parse_node_ref


class NodeRefProtocolTests(unittest.TestCase):
    def test_workspace_payload_uses_backend_qualified_node_refs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            created = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_project",
                    "params": {"name": "Me", "description": ""},
                },
            )
            root_ref = created["root_node"]["id"]
            authority = backend_authority("127.0.0.1", 0)

            self.assertIsInstance(root_ref, str)
            self.assertTrue(str(root_ref).startswith(f"{authority}/"))

            category = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_category",
                    "params": {"selected_node_id": root_ref, "title": "WhatsApp"},
                },
            )["node"]
            self.assertTrue(str(category["id"]).startswith(f"{authority}/"))
            self.assertEqual(category["parent_id"], root_ref)

            local_root_id = str(root_ref).split("/", 1)[1]
            fetched = server.dispatch(
                client_id,
                {"method": "workspace.get_node", "params": {"node_id": f"/{local_root_id}"}},
            )
            self.assertEqual(fetched["id"], root_ref)

    def test_ipv6_authorities_are_bracketed_and_parsed(self) -> None:
        authority = backend_authority("::1", 8765)

        self.assertEqual(authority, "[::1]:8765")
        self.assertEqual(local_sql_node_id(f"{authority}/42", expected_authority=authority), 42)

    def test_unbracketed_ipv6_authority_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            parse_node_ref("::1:8765/42")


if __name__ == "__main__":
    unittest.main()
