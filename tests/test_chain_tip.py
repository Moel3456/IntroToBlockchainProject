import json
import unittest
from unittest.mock import MagicMock

from src.protocol import ProtocolHandler


class TestChainTip(unittest.TestCase):
    def setUp(self):
        self.transport = MagicMock()
        self.handler = ProtocolHandler(
            self.transport,
            agent="TestNode",
            storage=MagicMock(),
        )
        self.db = MagicMock()
        self.db.get_object_with_id.return_value = None
        self.handler._object_db = self.db
        for peer in ("sender", "observer"):
            self.handler.on_connection_opened(peer)
            self.handler.on_line(
                peer,
                b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}',
            )
        self.transport.reset_mock()

    def send_tip(self, block_id):
        self.handler.on_line(
            "sender",
            json.dumps({"type": "chaintip", "blockid": block_id}).encode(),
        )

    def messages(self):
        return [
            (call.args[0], json.loads(call.args[1]))
            for call in self.transport.send.call_args_list
        ]

    def test_unknown_tip_is_requested_from_all_peers(self):
        block_id = "0" * 63 + "1"
        self.send_tip(block_id)
        requests = self.messages()
        self.assertEqual(len(requests), 2)
        for peer in ("sender", "observer"):
            self.assertIn(
                (peer, {"type": "getobject", "objectid": block_id}),
                requests,
            )
        self.transport.close.assert_not_called()

    def test_known_block_is_not_requested_again(self):
        self.db.get_object_with_id.return_value = {"type": "block"}
        self.send_tip("0" * 63 + "1")
        self.transport.send.assert_not_called()
        self.transport.close.assert_not_called()

    def test_known_transaction_cannot_be_a_tip(self):
        self.db.get_object_with_id.return_value = {"type": "transaction"}
        self.send_tip("0" * 63 + "1")
        self.assertEqual(self.messages()[0][1]["name"], "INVALID_FORMAT")
        self.transport.close.assert_called_once_with("sender")

    def test_tip_must_satisfy_proof_of_work(self):
        self.send_tip("f" * 64)
        self.assertEqual(self.messages()[0][1]["name"], "INVALID_BLOCK_POW")
        self.transport.close.assert_called_once_with("sender")

    def test_malformed_tip_is_rejected(self):
        self.send_tip("not-a-block-id")
        self.assertEqual(self.messages()[0][1]["name"], "INVALID_FORMAT")
        self.transport.close.assert_called_once_with("sender")
