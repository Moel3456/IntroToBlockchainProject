import unittest
from unittest.mock import Mock, patch

from src.validation_engine import EngineCallbacks, ValidationEngine


class TestEarlyCoinbaseChecks(unittest.TestCase):
    def setUp(self):
        self.callbacks = EngineCallbacks(
            request_object=Mock(), broadcast_object=Mock(),
            send_error=Mock(), schedule_timeout=Mock(), cancel_timeout=Mock(),
        )
        self.parent_id = "b" * 64
        self.coinbase_id = "c" * 64
        self.missing_id = "a" * 64
        self.coinbase = {
            "type": "transaction", "height": 1,
            "outputs": [{"pubkey": "d" * 64, "value": 50}],
        }
        self.objects = {
            self.parent_id: {"type": "block", "created": 1},
            self.coinbase_id: self.coinbase,
        }
        self.db = Mock()
        self.db.get_longest_chain_tip.return_value = (self.parent_id, 0)
        self.db.get_object_with_id.side_effect = lambda key, **kwargs: self.objects.get(key)
        self.db.check_object_contained.side_effect = lambda key: key in self.objects
        self.db.get_block_state.return_value = (0, set())
        self.engine = ValidationEngine(self.callbacks, db=self.db)
        self.block = {
            "type": "block", "T": ValidationEngine.FIXED_TARGET,
            "created": 2, "nonce": "0" * 64,
            "previd": self.parent_id,
            "txids": [self.coinbase_id, self.missing_id],
        }

    def submit(self):
        # Isolate early transaction checks from proof of work.
        with patch.object(self.engine, "_check_block_pow", return_value=True):
            self.engine.submit_object(self.block, "peer")

    def assert_rejected(self, error_name):
        self.submit()
        self.callbacks.send_error.assert_called_once()
        self.assertEqual(self.callbacks.send_error.call_args.args[2], error_name)
        self.callbacks.request_object.assert_not_called()
        self.callbacks.schedule_timeout.assert_not_called()
        self.callbacks.broadcast_object.assert_not_called()
        self.db.store_validated_block.assert_not_called()

    def test_coinbase_position_checked_with_missing_transaction(self):
        self.block["txids"] = [self.missing_id, self.coinbase_id]
        self.assert_rejected("INVALID_BLOCK_COINBASE")

    def test_coinbase_height_checked_with_missing_transaction(self):
        self.coinbase["height"] = 2
        self.assert_rejected("INVALID_BLOCK_COINBASE")

    def test_same_block_coinbase_spend_checked_with_missing_transaction(self):
        spending_id = "e" * 64
        self.objects[spending_id] = {
            "type": "transaction",
            "inputs": [{
                "outpoint": {"txid": self.coinbase_id, "index": 0},
                "sig": "0" * 128,
            }],
            "outputs": [],
        }
        self.block["txids"] = [self.coinbase_id, spending_id, self.missing_id]
        self.assert_rejected("INVALID_TX_OUTPOINT")

    def test_txid_cannot_reference_a_block(self):
        self.block["txids"] = [self.parent_id, self.missing_id]
        self.assert_rejected("INVALID_FORMAT")

    def test_valid_known_coinbase_allows_fetching_missing_transaction(self):
        self.submit()
        self.callbacks.send_error.assert_not_called()
        self.callbacks.request_object.assert_called_once_with(self.missing_id)
        self.callbacks.schedule_timeout.assert_called_once()
        self.callbacks.broadcast_object.assert_not_called()
