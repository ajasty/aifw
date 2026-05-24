from __future__ import annotations

import unittest

from lib.workspace_protocol.codec import agent_response_request_from_dict


class WorkspaceProtocolCodecTests(unittest.TestCase):
    def test_agent_response_request_accepts_authorization_user_ids(self) -> None:
        request = agent_response_request_from_dict(
            {
                "id": "request-1",
                "conversation_id": 7,
                "requesting_user_id": 1,
                "cause_user_id": 2,
            }
        )

        self.assertEqual(request.requesting_user_id, 1)
        self.assertEqual(request.cause_user_id, 2)
        self.assertIsNone(request.requested_by_user_id)


if __name__ == "__main__":
    unittest.main()
