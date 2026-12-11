import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.canonical_json_handler import CanonicalJSONHandler
from src.genesis import GENESIS_BLOCK_ID
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.protocol import ProtocolHandler


class TestPendingBlocks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_patch = patch.object(
            ObjectDB, "DB_PATH", Path(directory.name) / "objects.db"
        )
        db_patch.start()
        self.addCleanup(db_patch.stop)

        self.now = 0.0
        self.transport = MagicMock()
        self.handler = ProtocolHandler(
            self.transport,
            agent="TestNode",
            storage=MagicMock(),
            clock=lambda: self.now,
        )
        for peer in ("block-peer", "tx-peer"):
            self.handler.on_connection_opened(peer)
            self.handler.on_line(
                peer,
                b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}',
            )
        self.transport.reset_mock()

    def send_object(self, peer, obj):
        self.handler.on_line(
            peer,
            json.dumps({"type": "object", "object": obj}).encode(),
        )

    def queue_block(self, tx_id):
        block = {
            "type": "block",
            "T": "0000abc000000000000000000000000000000000000000000000000000000000",
            "created": 1671148800,
            "nonce": "0" * 64,
            "previd": GENESIS_BLOCK_ID,
            "txids": [tx_id],
        }
        engine = self.handler._get_validation_engine()
        # Isolate dependency handling from mining a new proof of work.
        with patch.object(engine, "_check_block_pow", return_value=True):
            self.send_object("block-peer", block)
        block_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(block)
        )
        self.assertIn(block_id, engine.pending_objects)
        return block_id

    def test_missing_transaction_timeout_keeps_connection_open(self):
        tx_id = "a" * 64
        block_id = self.queue_block(tx_id)
        requests = [
            (call.args[0], json.loads(call.args[1]))
            for call in self.transport.send.call_args_list
        ]
        for peer in ("block-peer", "tx-peer"):
            self.assertIn(
                (peer, {"type": "getobject", "objectid": tx_id}), requests
            )

        self.transport.reset_mock()
        self.now = 4.9
        self.handler.check_timeouts()
        self.transport.send.assert_not_called()
        self.now = 5.0
        self.handler.check_timeouts()

        response = json.loads(self.transport.send.call_args.args[1])
        self.assertEqual(response["type"], "error")
        self.assertEqual(response["name"], "UNFINDABLE_OBJECT")
        self.transport.close.assert_not_called()
        engine = self.handler._get_validation_engine()
        self.assertNotIn(block_id, engine.pending_objects)
        self.assertNotIn(block_id, engine.invalid_objects)
        self.assertIsNone(engine.db.get_object_with_id(block_id))
        self.queue_block(tx_id)  # A later attempt is allowed.

    def test_invalid_transaction_rejects_waiting_block(self):
        transaction = {
            "type": "transaction",
            "height": 1,
            "outputs": [{"pubkey": "a" * 64, "value": -1}],
        }
        tx_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(transaction)
        )
        block_id = self.queue_block(tx_id)
        self.transport.reset_mock()
        self.send_object("tx-peer", transaction)

        messages = [
            json.loads(call.args[1])
            for call in self.transport.send.call_args_list
        ]
        errors = [m["name"] for m in messages if m["type"] == "error"]
        self.assertIn("INVALID_FORMAT", errors)
        self.assertIn("INVALID_ANCESTRY", errors)
        engine = self.handler._get_validation_engine()
        self.assertNotIn(block_id, engine.pending_objects)
        self.assertEqual(engine.invalid_objects[block_id], "INVALID_ANCESTRY")
        self.assertIsNone(engine.db.get_object_with_id(block_id))
        self.assertIsNone(engine.db.get_object_with_id(tx_id))
        self.assertFalse(any(m["type"] == "ihaveobject" for m in messages))
