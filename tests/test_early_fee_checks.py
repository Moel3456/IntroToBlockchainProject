import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.canonical_json_handler import CanonicalJSONHandler
from src.validation_engine import EngineCallbacks, ValidationEngine


class TestEarlyFeeChecks(unittest.TestCase):
    def setUp(self):
        self.callbacks = EngineCallbacks(
            request_object=Mock(), broadcast_object=Mock(),
            send_error=Mock(), schedule_timeout=Mock(), cancel_timeout=Mock(),
        )
        self.parent_id = "b" * 64
        self.coinbase_id = "c" * 64
        self.coinbase = {
            "type": "transaction", "height": 1,
            "outputs": [{"pubkey": "d" * 64, "value": 50 * 10**12}],
        }
        self.objects = {self.coinbase_id: self.coinbase}
        self.db = Mock()
        self.db.get_longest_chain_tip.return_value = ("0" * 64, 0)
        self.db.get_object_with_id.side_effect = lambda key, **kwargs: self.objects.get(key)
        self.db.check_object_contained.side_effect = lambda key: key in self.objects
        self.db.get_block_state.return_value = None
        self.engine = ValidationEngine(self.callbacks, db=self.db)
        self.block = {
            "type": "block", "T": ValidationEngine.FIXED_TARGET,
            "created": 2, "nonce": "0" * 64,
            "previd": self.parent_id, "txids": [self.coinbase_id],
        }

    def submit(self):
        # Isolate reward checking from proof of work.
        with patch.object(self.engine, "_check_block_pow", return_value=True):
            self.engine.submit_object(self.block, "peer")

    def test_excessive_reward_rejected_while_parent_is_missing(self):
        self.coinbase["outputs"][0]["value"] += 1
        self.submit()
        self.assertEqual(
            self.callbacks.send_error.call_args.args[2], "INVALID_BLOCK_COINBASE"
        )
        self.callbacks.request_object.assert_not_called()
        self.callbacks.schedule_timeout.assert_not_called()
        self.db.store_validated_block.assert_not_called()

    def test_reward_at_limit_allows_fetching_parent(self):
        self.submit()
        self.callbacks.send_error.assert_not_called()
        self.callbacks.request_object.assert_called_once_with(self.parent_id)

    def test_fees_are_included_in_allowed_payment(self):
        key = Ed25519PrivateKey.from_private_bytes(b"\x02" * 32)
        pubkey = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw,
        ).hex()
        funding_id, spending_id = "e" * 64, "f" * 64
        self.objects[funding_id] = {
            "type": "transaction", "height": 0,
            "outputs": [{"pubkey": pubkey, "value": 10}],
        }
        spending = {
            "type": "transaction",
            "inputs": [{"outpoint": {"txid": funding_id, "index": 0}, "sig": None}],
            "outputs": [{"pubkey": pubkey, "value": 9}],
        }
        spending["inputs"][0]["sig"] = key.sign(
            CanonicalJSONHandler.to_canonical_json(spending).encode()
        ).hex()
        self.objects[spending_id] = spending
        self.block["txids"].append(spending_id)
        self.coinbase["outputs"][0]["value"] += 1
        self.submit()
        self.callbacks.send_error.assert_not_called()
        self.callbacks.request_object.assert_called_once_with(self.parent_id)

    def test_missing_transaction_defers_payment_check(self):
        self.coinbase["outputs"][0]["value"] += 100
        missing_id = "a" * 64
        self.block["txids"].append(missing_id)
        self.submit()
        self.callbacks.send_error.assert_not_called()
        requested = {call.args[0] for call in self.callbacks.request_object.call_args_list}
        self.assertEqual(requested, {self.parent_id, missing_id})
