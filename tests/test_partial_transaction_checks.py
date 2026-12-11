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


class TestPartialTransactionChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_patch = patch.object(
            ObjectDB, "DB_PATH", Path(directory.name) / "objects.db"
        )
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.db = ObjectDB()
        self.callbacks = EngineCallbacks(
            request_object=Mock(), broadcast_object=Mock(),
            send_error=Mock(), schedule_timeout=Mock(), cancel_timeout=Mock(),
        )
        self.engine = ValidationEngine(self.callbacks, db=self.db)
        self.key = Ed25519PrivateKey.from_private_bytes(b"\x01" * 32)
        pubkey = self.key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw,
        ).hex()
        funding = {
            "type": "transaction", "height": 1,
            "outputs": [{"pubkey": pubkey, "value": 10}],
        }
        self.db.store_object(funding)
        self.funding_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(funding)
        )
        self.missing_id = "a" * 64
        self.transaction = {
            "type": "transaction",
            "inputs": [
                {"outpoint": {"txid": self.missing_id, "index": 0}, "sig": "0" * 128},
                {"outpoint": {"txid": self.funding_id, "index": 0}, "sig": "0" * 128},
            ],
            "outputs": [{"pubkey": pubkey, "value": 1}],
        }

    def assert_rejected_without_fetching(self, error_name):
        self.engine.submit_object(self.transaction, "peer")
        self.callbacks.send_error.assert_called_once()
        self.assertEqual(self.callbacks.send_error.call_args.args[2], error_name)
        self.callbacks.request_object.assert_not_called()
        self.callbacks.schedule_timeout.assert_not_called()
        self.callbacks.broadcast_object.assert_not_called()

    def test_bad_known_signature_is_checked_after_missing_input(self):
        self.assert_rejected_without_fetching("INVALID_TX_SIGNATURE")

    def test_bad_known_outpoint_is_checked_after_missing_input(self):
        self.transaction["inputs"][1]["outpoint"]["index"] = 1
        self.assert_rejected_without_fetching("INVALID_TX_OUTPOINT")

    def test_duplicate_missing_outpoint_is_rejected(self):
        self.transaction["inputs"][1]["outpoint"]["txid"] = self.missing_id
        self.assert_rejected_without_fetching("INVALID_TX_CONSERVATION")

    def test_valid_known_signature_allows_waiting_for_other_input(self):
        unsigned = {
            **self.transaction,
            "inputs": [{**item, "sig": None} for item in self.transaction["inputs"]],
        }
        signature = self.key.sign(
            CanonicalJSONHandler.to_canonical_json(unsigned).encode()
        ).hex()
        self.transaction["inputs"][1]["sig"] = signature
        self.engine.submit_object(self.transaction, "peer")
        self.callbacks.send_error.assert_not_called()
        self.callbacks.request_object.assert_called_once_with(self.missing_id)
        self.callbacks.schedule_timeout.assert_called_once()
        self.callbacks.broadcast_object.assert_not_called()
