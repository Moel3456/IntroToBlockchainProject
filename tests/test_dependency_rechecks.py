import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.canonical_json_handler import CanonicalJSONHandler
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.validation_engine import EngineCallbacks, ValidationEngine


def object_id(obj):
    return ObjectHandler.to_object_id(CanonicalJSONHandler.to_canonical_json(obj))


class TestDependencyRechecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_patch = patch.object(ObjectDB, "DB_PATH", Path(directory.name) / "objects.db")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.db = ObjectDB()
        self.callbacks = EngineCallbacks(
            request_object=Mock(), broadcast_object=Mock(),
            send_error=Mock(), schedule_timeout=Mock(), cancel_timeout=Mock(),
        )
        self.engine = ValidationEngine(self.callbacks, db=self.db)
        self.key = Ed25519PrivateKey.from_private_bytes(b"\x04" * 32)
        self.pubkey = self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw,
        ).hex()

    def block(self, txids):
        return {
            "type": "block", "T": ValidationEngine.FIXED_TARGET,
            "created": 2, "nonce": "0" * 64,
            "previd": "b" * 64, "txids": txids,
        }

    def coinbase(self, value=50):
        return {
            "type": "transaction", "height": 1,
            "outputs": [{"pubkey": self.pubkey, "value": value}],
        }

    def submit_block(self, block):
        with patch.object(self.engine, "_check_block_pow", return_value=True):
            self.engine.submit_object(block, "block-peer")

    def test_arriving_coinbase_position_checked_before_other_dependencies(self):
        coinbase = self.coinbase()
        block = self.block(["a" * 64, object_id(coinbase)])
        self.submit_block(block)
        self.assertIn(object_id(block), self.engine.pending_objects)
        self.engine.submit_object(coinbase, "tx-peer")
        self.assertEqual(self.engine.invalid_objects[object_id(block)], "INVALID_BLOCK_COINBASE")
        self.assertNotIn(object_id(block), self.engine.pending_objects)

    def test_arriving_coinbase_payment_checked_before_missing_parent(self):
        coinbase = self.coinbase(50 * 10**12 + 1)
        block = self.block([object_id(coinbase)])
        self.submit_block(block)
        self.engine.submit_object(coinbase, "tx-peer")
        self.assertEqual(self.engine.invalid_objects[object_id(block)], "INVALID_BLOCK_COINBASE")

    def pending_parent_transaction(self):
        return {
            "type": "transaction",
            "inputs": [{"outpoint": {"txid": "e" * 64, "index": 0}, "sig": "0" * 128}],
            "outputs": [{"pubkey": self.pubkey, "value": 10}],
        }

    def test_bad_signature_checked_when_referenced_transaction_is_pending(self):
        parent = self.pending_parent_transaction()
        child = {
            "type": "transaction",
            "inputs": [
                {"outpoint": {"txid": "a" * 64, "index": 0}, "sig": "0" * 128},
                {"outpoint": {"txid": object_id(parent), "index": 0}, "sig": "0" * 128},
            ],
            "outputs": [{"pubkey": self.pubkey, "value": 1}],
        }
        self.engine.submit_object(child, "child-peer")
        self.engine.submit_object(parent, "parent-peer")
        self.assertIn(object_id(parent), self.engine.pending_objects)
        self.assertEqual(self.engine.invalid_objects[object_id(child)], "INVALID_TX_SIGNATURE")
        self.assertNotIn(object_id(child), self.engine.pending_objects)

    def test_valid_signature_against_pending_parent_does_not_accept_child(self):
        parent = self.pending_parent_transaction()
        self.engine.submit_object(parent, "parent-peer")
        child = {
            "type": "transaction",
            "inputs": [{"outpoint": {"txid": object_id(parent), "index": 0}, "sig": None}],
            "outputs": [{"pubkey": self.pubkey, "value": 9}],
        }
        child["inputs"][0]["sig"] = self.key.sign(
            CanonicalJSONHandler.to_canonical_json(child).encode()
        ).hex()
        self.engine.submit_object(child, "child-peer")
        self.assertIn(object_id(child), self.engine.pending_objects)
        self.assertIsNone(self.db.get_object_with_id(object_id(child)))
        self.callbacks.send_error.assert_not_called()
        self.callbacks.broadcast_object.assert_not_called()

    def test_partial_arrival_does_not_restart_original_timer(self):
        funding = self.coinbase()
        child = {
            "type": "transaction",
            "inputs": [
                {"outpoint": {"txid": "a" * 64, "index": 0}, "sig": None},
                {"outpoint": {"txid": object_id(funding), "index": 0}, "sig": None},
            ],
            "outputs": [{"pubkey": self.pubkey, "value": 1}],
        }
        signature = self.key.sign(
            CanonicalJSONHandler.to_canonical_json(child).encode()
        ).hex()
        for tx_input in child["inputs"]:
            tx_input["sig"] = signature
        self.engine.submit_object(child, "child-peer")
        self.callbacks.schedule_timeout.assert_called_once()
        self.engine.submit_object(funding, "funding-peer")
        self.callbacks.schedule_timeout.assert_called_once()
        self.callbacks.send_error.assert_not_called()
        self.assertEqual(self.engine.awaiting_arrival[object_id(child)], {"a" * 64})
