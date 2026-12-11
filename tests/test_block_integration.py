import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.object_db import ObjectDB
from src.protocol import ProtocolHandler

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.canonical_json_handler import CanonicalJSONHandler
from src.object_handler import ObjectHandler


class TestBlockIntegration(unittest.TestCase):
    def test_block_resumes_when_missing_transaction_arrives(self):
        tx_id = (
            "6ebfb4c8e8e9b19dcf54c6ce3e1e143da1f473ea986e70c5cb8899a4671c933a"
        )
        block_id = (
            "000020cb0002575a71955763adf365c78182f0bb5bee767794ebc7346e0a2194"
        )

        coinbase = {
            "height": 1,
            "outputs": [{
                "pubkey": (
                    "3f0bc71a375b574e4bda3ddf502fe1afd99aa020bf6049adfe525d9ad18ff33f"
                ),
                "value": 50000000000000,
            }],
            "type": "transaction",
        }

        block = {
            "T": "0000abc000000000000000000000000000000000000000000000000000000000",
            "created": 1671148800,
            "miner": "grader",
            "nonce": (
                "00000000000000000000000000000000000000000000000000000000000463cf"
            ),
            "note": "This block has a coinbase transaction",
            "previd": (
                "00002fa163c7dab0991544424b9fd302bb1782b185e5a3bbdf12afb758e57dee"
            ),
            "txids": [tx_id],
            "type": "block",
        }

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "objects.db"

            with patch.object(ObjectDB, "DB_PATH", database_path):
                transport = MagicMock()
                handler = ProtocolHandler(
                    transport,
                    agent="TestNode",
                    storage=MagicMock(),
                    clock=lambda: 0.0,
                )
                db = ObjectDB()
                handler._object_db = db

                for peer in ("sender", "observer"):
                    handler.on_connection_opened(peer)
                    handler.on_line(
                        peer,
                        b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}',
                    )

                transport.reset_mock()

                handler.on_line(
                    "sender",
                    json.dumps({"type": "object", "object": block}).encode(),
                )

                self.assertIn(block_id, handler._get_validation_engine().pending_objects)
                self.assertIsNone(db.get_object_with_id(block_id))

                requests = [
                    (call.args[0], json.loads(call.args[1]))
                    for call in transport.send.call_args_list
                ]
                self.assertIn(
                    ("sender", {"type": "getobject", "objectid": tx_id}),
                    requests,
                )

                transport.reset_mock()

                handler.on_line(
                    "sender",
                    json.dumps({"type": "object", "object": coinbase}).encode(),
                )

                self.assertEqual(db.get_object_with_id(block_id), block)
                self.assertEqual(
                    db.get_block_state(block_id),
                    (1, {(tx_id, 0)}),
                )
                self.assertEqual(handler._get_validation_engine().pending_objects, {})

                announcements = [
                    (call.args[0], json.loads(call.args[1]))
                    for call in transport.send.call_args_list
                ]
                self.assertIn(
                    (
                        "observer",
                        {"type": "ihaveobject", "objectid": block_id},
                    ),
                    announcements,
                )
                transport.close.assert_not_called()


    def test_transaction_waits_for_its_dependency(self):
        private_key = Ed25519PrivateKey.generate()
        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()

        funding = {
            "type": "transaction",
            "height": 1,
            "outputs": [{"pubkey": public_key, "value": 10}],
        }
        funding_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(funding)
        )

        spending = {
            "type": "transaction",
            "inputs": [{
                "outpoint": {"txid": funding_id, "index": 0},
                "sig": None,
            }],
            "outputs": [{"pubkey": public_key, "value": 9}],
        }

        signing_bytes = CanonicalJSONHandler.to_canonical_json(
            spending
        ).encode("utf-8")
        spending["inputs"][0]["sig"] = private_key.sign(
            signing_bytes
        ).hex()

        spending_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(spending)
        )

        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "objects.db"

            with patch.object(ObjectDB, "DB_PATH", database_path):
                transport = MagicMock()
                handler = ProtocolHandler(
                    transport,
                    agent="TestNode",
                    storage=MagicMock(),
                    clock=lambda: 0.0,
                )
                db = ObjectDB()
                handler._object_db = db

                handler.on_connection_opened("peer")
                handler.on_line(
                    "peer",
                    b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}',
                )

                # Receive the spending transaction before its funding.
                handler.on_line(
                    "peer",
                    json.dumps({
                        "type": "object",
                        "object": spending,
                    }).encode(),
                )

                self.assertIn(
                    spending_id, handler._get_validation_engine().pending_objects
                )
                self.assertIsNone(db.get_object_with_id(spending_id))

                # Funding arrives, allowing the spending transaction to resume.
                handler.on_line(
                    "peer",
                    json.dumps({
                        "type": "object",
                        "object": funding,
                    }).encode(),
                )

                self.assertEqual(
                    db.get_object_with_id(spending_id), spending
                )
                self.assertEqual(handler._get_validation_engine().pending_objects, {})
                transport.close.assert_not_called()