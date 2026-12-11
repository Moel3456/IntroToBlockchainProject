import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.canonical_json_handler import CanonicalJSONHandler
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.protocol import ProtocolHandler


def object_id(obj):
    return ObjectHandler.to_object_id(CanonicalJSONHandler.to_canonical_json(obj))


class TestRecursiveDependencies(unittest.TestCase):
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
            self.transport, agent="TestNode", storage=MagicMock(),
            clock=lambda: self.now,
        )
        self.handler.on_connection_opened("peer")
        self.handler.on_line(
            "peer", b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}'
        )
        self.transport.reset_mock()
        self.key = Ed25519PrivateKey.from_private_bytes(b"\x03" * 32)
        self.pubkey = self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw,
        ).hex()

    def spend(self, parent, value):
        transaction = {
            "type": "transaction",
            "inputs": [{"outpoint": {"txid": object_id(parent), "index": 0}, "sig": None}],
            "outputs": [{"pubkey": self.pubkey, "value": value}],
        }
        transaction["inputs"][0]["sig"] = self.key.sign(
            CanonicalJSONHandler.to_canonical_json(transaction).encode()
        ).hex()
        return transaction

    def chain(self, invalid_root=False):
        root = {
            "type": "transaction", "height": 1,
            "outputs": [{"pubkey": self.pubkey, "value": -1 if invalid_root else 10}],
        }
        middle = self.spend(root, 9)
        leaf = self.spend(middle, 8)
        return root, middle, leaf

    def send(self, obj):
        self.handler.on_line(
            "peer", json.dumps({"type": "object", "object": obj}).encode()
        )

    def errors(self):
        messages = [json.loads(c.args[1]) for c in self.transport.send.call_args_list]
        return [m for m in messages if m["type"] == "error"]

    def test_arrival_timer_does_not_limit_total_validation_time(self):
        root, middle, leaf = self.chain()
        self.send(leaf)
        self.now = 4.0
        self.send(middle)
        self.now = 5.1
        self.handler.check_timeouts()
        self.assertEqual(self.errors(), [])
        self.now = 8.0
        self.send(root)
        engine = self.handler._get_validation_engine()
        for obj in (root, middle, leaf):
            self.assertEqual(engine.db.get_object_with_id(object_id(obj)), obj)
        self.assertEqual(engine.pending_objects, {})
        self.assertEqual(self.handler._validation_timeouts, {})
        self.assertEqual(self.errors(), [])
        self.transport.close.assert_not_called()

    def test_timeout_propagates_and_whole_chain_can_be_retried(self):
        root, middle, leaf = self.chain()
        self.send(leaf)
        self.now = 4.0
        self.send(middle)
        self.now = 9.0
        self.handler.check_timeouts()
        self.assertEqual([m["name"] for m in self.errors()], ["UNFINDABLE_OBJECT"] * 2)
        engine = self.handler._get_validation_engine()
        self.assertEqual(engine.pending_objects, {})
        self.assertEqual(engine.invalid_objects, {})
        self.assertEqual(engine.dependents_of, {})
        self.transport.close.assert_not_called()
        self.now = 10.0
        self.send(leaf)
        self.send(middle)
        self.send(root)
        self.assertEqual(engine.db.get_object_with_id(object_id(leaf)), leaf)
        self.assertEqual(engine.pending_objects, {})

    def test_invalid_root_rejects_all_descendants(self):
        root, middle, leaf = self.chain(invalid_root=True)
        self.send(leaf)
        self.send(middle)
        self.send(root)
        engine = self.handler._get_validation_engine()
        self.assertEqual(engine.invalid_objects[object_id(root)], "INVALID_FORMAT")
        for obj in (middle, leaf):
            self.assertEqual(engine.invalid_objects[object_id(obj)], "INVALID_ANCESTRY")
            self.assertIsNone(engine.db.get_object_with_id(object_id(obj)))
        self.assertEqual(engine.pending_objects, {})
        self.assertEqual(engine.dependents_of, {})
        self.assertEqual(self.handler._validation_timeouts, {})
