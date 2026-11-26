import json
import unittest
from unittest.mock import MagicMock, patch

from src.block_validator import MissingTransactions
from src.protocol import ProtocolHandler

from src.canonical_json_handler import CanonicalJSONHandler
from src.object_handler import ObjectHandler


class TestPendingBlocks(unittest.TestCase):
    def test_missing_transaction_timeout_keeps_connection_open(self):
        now = [0.0]
        transport = MagicMock()
        handler = ProtocolHandler(
            transport,
            agent="TestNode",
            storage=MagicMock(),
            clock=lambda: now[0],
        )

        handler._object_db = MagicMock()
        handler._object_db.check_object_contained.return_value = False

        handler.on_connection_opened("peer")
        handler.on_line(
            "peer",
            b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}',
        )
        transport.reset_mock()

        tx_id = "a" * 64
        block = {
            "type": "block",
            "T": "0000abc000000000000000000000000000000000000000000000000000000000",
            "created": 1,
            "nonce": "0" * 64,
            "previd": "b" * 64,
            "txids": [tx_id],
        }

        with patch(
            "src.protocol.BlockValidator.validate_block",
            side_effect=MissingTransactions([tx_id]),
        ):
            message = {"type": "object", "object": block}
            handler.on_line("peer", json.dumps(message).encode())

        request = json.loads(transport.send.call_args.args[1])
        self.assertEqual(
            request,
            {"type": "getobject", "objectid": tx_id},
        )
        handler._object_db.store_object.assert_not_called()

        transport.reset_mock()
        now[0] = 4.9
        handler.check_timeouts()
        transport.send.assert_not_called()

        now[0] = 5.0
        handler.check_timeouts()

        response = json.loads(transport.send.call_args.args[1])
        self.assertEqual(response["type"], "error")
        self.assertEqual(response["name"], "UNFINDABLE_OBJECT")
        transport.close.assert_not_called()
        self.assertEqual(handler._pending_blocks, {})


    def test_invalid_transaction_rejects_waiting_block(self):
        transport = MagicMock()
        handler = ProtocolHandler(
            transport,
            agent="TestNode",
            storage=MagicMock(),
            clock=lambda: 0.0,
        )

        db = MagicMock()
        db.check_object_contained.return_value = False
        handler._object_db = db

        handler.on_connection_opened("peer")
        handler.on_line(
            "peer",
            b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}',
        )

        invalid_transaction = {
            "type": "transaction",
            "height": 1,
            "outputs": [{"pubkey": "a" * 64, "value": -1}],
        }
        tx_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(invalid_transaction)
        )

        block = {"type": "block", "txids": [tx_id]}

        # Isolate the handler's response to a missing transaction.
        with patch(
            "src.protocol.BlockValidator.validate_block",
            side_effect=MissingTransactions([tx_id]),
        ):
            handler.on_line(
                "peer",
                json.dumps({"type": "object", "object": block}).encode(),
            )

        self.assertEqual(len(handler._pending_blocks), 1)
        transport.reset_mock()

        handler.on_line(
            "peer",
            json.dumps({
                "type": "object",
                "object": invalid_transaction,
            }).encode(),
        )

        messages = [
            json.loads(call.args[1])
            for call in transport.send.call_args_list
        ]
        error_names = [
            message["name"]
            for message in messages
            if message["type"] == "error"
        ]

        self.assertIn("INVALID_ANCESTRY", error_names)
        self.assertIn("INVALID_FORMAT", error_names)
        self.assertEqual(handler._pending_blocks, {})
        db.store_object.assert_not_called()
        db.store_validated_block.assert_not_called()
        self.assertFalse(
            any(message["type"] == "ihaveobject" for message in messages)
        )