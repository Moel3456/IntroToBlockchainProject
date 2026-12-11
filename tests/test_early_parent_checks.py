import unittest
from unittest.mock import Mock, patch

from src.validation_engine import EngineCallbacks, ValidationEngine


class TestEarlyParentChecks(unittest.TestCase):
    def setUp(self):
        self.callbacks = EngineCallbacks(
            request_object=Mock(),
            broadcast_object=Mock(),
            send_error=Mock(),
            schedule_timeout=Mock(),
            cancel_timeout=Mock(),
        )
        self.db = Mock()
        self.db.get_longest_chain_tip.return_value = ("0" * 64, 0)
        self.db.check_object_contained.return_value = False
        self.db.get_object_with_id.return_value = None
        self.engine = ValidationEngine(self.callbacks, db=self.db)
        self.block = {
            "type": "block",
            "T": ValidationEngine.FIXED_TARGET,
            "created": 2,
            "nonce": "0" * 64,
            "previd": "b" * 64,
            "txids": ["a" * 64],
        }

    def assert_rejected_before_fetching(self, error_name):
        # These tests isolate parent checks from proof of work.
        with patch.object(self.engine, "_check_block_pow", return_value=True):
            self.engine.submit_object(self.block, "peer")
        self.callbacks.send_error.assert_called_once()
        self.assertEqual(
            self.callbacks.send_error.call_args.args[2], error_name
        )
        self.callbacks.request_object.assert_not_called()
        self.callbacks.schedule_timeout.assert_not_called()
        self.callbacks.broadcast_object.assert_not_called()
        self.db.store_validated_block.assert_not_called()
        self.assertEqual(self.engine.pending_objects, {})

    def test_false_genesis_is_rejected_with_missing_transactions(self):
        self.block["previd"] = None
        self.assert_rejected_before_fetching("INVALID_GENESIS")

    def test_parent_cannot_be_a_transaction(self):
        self.db.get_object_with_id.return_value = {"type": "transaction"}
        self.assert_rejected_before_fetching("INVALID_FORMAT")

    def test_known_parent_timestamp_is_checked_before_fetching(self):
        self.db.get_object_with_id.return_value = {
            "type": "block", "created": 2,
        }
        self.assert_rejected_before_fetching("INVALID_BLOCK_TIMESTAMP")

    def test_pending_parent_timestamp_is_also_checked(self):
        self.engine.pending_objects["b" * 64] = {
            "type": "block", "created": 2,
        }
        with patch.object(self.engine, "_check_block_pow", return_value=True):
            self.engine.submit_object(self.block, "peer")
        self.assertEqual(
            self.callbacks.send_error.call_args.args[2],
            "INVALID_BLOCK_TIMESTAMP",
        )
        self.callbacks.request_object.assert_not_called()
