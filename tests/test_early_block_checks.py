import copy
import unittest
from unittest.mock import Mock, patch

from src.validation_engine import (
    EngineCallbacks,
    ValidationEngine,
    validate_block_syntax,
)


class TestEarlyBlockChecks(unittest.TestCase):
    def block(self):
        return {
            "type": "block",
            "T": ValidationEngine.FIXED_TARGET,
            "created": 1,
            "nonce": "0" * 64,
            "previd": "b" * 64,
            "txids": ["a" * 64],
        }

    def test_bad_fields_are_rejected_without_fetching_dependencies(self):
        changes = [
            {"nonce": "short"},
            {"T": "f" * 64},
            {"previd": "bad-parent-id"},
            {"txids": ["bad-transaction-id"]},
            {"created": -1},
            {"created": True},
            {"unexpected": 1},
            {"miner": "x" * 129},
            {"note": "line\nbreak"},
        ]
        for change in changes:
            with self.subTest(change=change):
                callbacks = EngineCallbacks(
                    request_object=Mock(),
                    broadcast_object=Mock(),
                    send_error=Mock(),
                    schedule_timeout=Mock(),
                    cancel_timeout=Mock(),
                )
                db = Mock()
                db.get_longest_chain_tip.return_value = ("0" * 64, 0)
                db.check_object_contained.return_value = False
                engine = ValidationEngine(callbacks, db=db)
                block = copy.deepcopy(self.block())
                block.update(change)

                engine.submit_object(block, "peer")

                callbacks.send_error.assert_called_once()
                self.assertEqual(
                    callbacks.send_error.call_args.args[2], "INVALID_FORMAT"
                )
                callbacks.request_object.assert_not_called()
                callbacks.schedule_timeout.assert_not_called()
                callbacks.broadcast_object.assert_not_called()
                db.store_validated_block.assert_not_called()
                self.assertEqual(engine.pending_objects, {})

    def test_timestamp_equal_to_current_time_is_not_future(self):
        block = self.block()
        block["created"] = 10
        with patch("src.validation_engine.time.time", return_value=10.0):
            self.assertEqual(validate_block_syntax(block), (True, "", ""))
