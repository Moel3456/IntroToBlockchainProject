
import unittest
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.canonical_json_handler import CanonicalJSONHandler
from src.block_validator import (
    BlockValidator,
    BlockValidationError,
    MissingTransactions,
)


class TestBlockValidator(unittest.TestCase):

    def setUp(self):
        self.valid_block = {
            "T": "0000abc000000000000000000000000000000000000000000000000000000000",
            "created": 1671062400,
            "miner": "Marabu",
            "nonce": "00000000000000000000000000000000000000000000000000000000005bb0f2",
            "note": "Test block",
            "previd": None,
            "txids": [],
            "type": "block",
        }

    # ---------------------------------------------------------
    # validate_block
    # ---------------------------------------------------------

    def test_validate_block_calls_all_validation_steps(self):
        with (
            patch.object(BlockValidator, "check_all_fields_exist"),
            patch.object(BlockValidator, "check_target"),
            patch.object(BlockValidator, "check_pow"),
            patch.object(BlockValidator, "check_previous_block"),
            patch.object(BlockValidator, "check_transactions_in_db"),
            patch.object(
                BlockValidator,
                "check_each_transaction_in_block",
                return_value=(1, {("a" * 64, 0)}, 0),
            ),
            patch.object(BlockValidator, "validate_coinbase_transaction"),
        ):
            result = BlockValidator.validate_block(self.valid_block)

        self.assertEqual(result, (1, {("a" * 64, 0)}))

    # ---------------------------------------------------------
    # Block format
    # ---------------------------------------------------------

    def test_check_all_fields_exist_valid_block(self):
        BlockValidator.check_all_fields_exist(self.valid_block)

    def test_check_all_fields_exist_missing_field(self):
        block = self.valid_block.copy()
        del block["nonce"]

        with self.assertRaises(BlockValidationError):
            BlockValidator.check_all_fields_exist(block)

    def test_check_all_fields_exist_unexpected_field(self):
        block = self.valid_block.copy()
        block["unexpected"] = "value"

        with self.assertRaises(BlockValidationError):
            BlockValidator.check_all_fields_exist(block)

    def test_optional_fields_can_be_omitted(self):
        block = self.valid_block.copy()
        block.pop("miner")
        block.pop("note")

        BlockValidator.check_all_fields_exist(block)

    def test_invalid_block_type(self):
        block = self.valid_block.copy()
        block["type"] = "transaction"

        with self.assertRaises(BlockValidationError):
            BlockValidator.check_all_fields_exist(block)

    def test_invalid_previd_format(self):
        block = self.valid_block.copy()
        block["previd"] = "not-a-valid-id"

        with self.assertRaises(BlockValidationError):
            BlockValidator.check_all_fields_exist(block)

    # ---------------------------------------------------------
    # Target and proof of work
    # ---------------------------------------------------------

    def test_check_target_valid(self):
        BlockValidator.check_target(self.valid_block)

    def test_check_target_invalid(self):
        block = self.valid_block.copy()
        block["T"] = "f" * 64

        with self.assertRaises(BlockValidationError):
            BlockValidator.check_target(block)

    def test_check_pow_valid(self):
        with patch(
            "src.block_validator.ObjectHandler.to_object_id",
            return_value="0000000000000000000000000000000000000000000000000000000000000001",
        ):
            BlockValidator.check_pow(self.valid_block)

    def test_check_pow_invalid(self):
        with patch(
            "src.block_validator.ObjectHandler.to_object_id",
            return_value="f" * 64,
        ):
            with self.assertRaises(BlockValidationError) as context:
                BlockValidator.check_pow(self.valid_block)

        self.assertEqual(context.exception.error_name, "INVALID_BLOCK_POW")

    # ---------------------------------------------------------
    # Transaction dependencies
    # ---------------------------------------------------------

    def test_all_transactions_already_present(self):
        block = self.valid_block.copy()
        block["txids"] = ["a" * 64, "b" * 64]

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            db = mock_db_class.return_value
            db.check_object_contained.return_value = True

            BlockValidator.check_transactions_in_db(block)

            self.assertEqual(db.check_object_contained.call_count, 2)

    def test_missing_transaction_raises_missing_transactions(self):
        tx_id = "a" * 64
        block = self.valid_block.copy()
        block["txids"] = [tx_id]

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            db = mock_db_class.return_value
            db.check_object_contained.return_value = False

            with self.assertRaises(MissingTransactions) as context:
                BlockValidator.check_transactions_in_db(block)

        self.assertEqual(context.exception.transaction_ids, [tx_id])

    def test_all_missing_transactions_are_reported_once(self):
        first_id = "a" * 64
        second_id = "b" * 64

        block = self.valid_block.copy()
        block["txids"] = [first_id, second_id, first_id]

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            db = mock_db_class.return_value
            db.check_object_contained.return_value = False

            with self.assertRaises(MissingTransactions) as context:
                BlockValidator.check_transactions_in_db(block)

        self.assertEqual(
            context.exception.transaction_ids,
            [first_id, second_id],
        )
        self.assertEqual(db.check_object_contained.call_count, 2)

    # ---------------------------------------------------------
    # Previous block
    # ---------------------------------------------------------

    def test_genesis_block_is_accepted(self):
        # The genesis block must have the exact protocol genesis ID.
        # This test checks the actual configured genesis block.
        from src.genesis import GENESIS_BLOCK

        BlockValidator.check_previous_block(GENESIS_BLOCK)

    def test_unknown_parent_is_rejected_by_validator(self):
        block = self.valid_block.copy()
        block["previd"] = "a" * 64
        block["created"] += 1

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db_class.return_value.get_object_with_id.return_value = None

            with self.assertRaises(BlockValidationError):
                BlockValidator.check_previous_block(block)

    def test_parent_must_be_a_block(self):
        block = self.valid_block.copy()
        block["previd"] = "a" * 64
        block["created"] += 1

        parent = {
            "type": "transaction",
            "created": block["created"] - 1,
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = parent

            with self.assertRaises(BlockValidationError):
                BlockValidator.check_previous_block(block)

    def test_block_timestamp_must_be_after_parent(self):
        block = self.valid_block.copy()
        block["previd"] = "a" * 64

        parent = {
            "type": "block",
            "created": block["created"],
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = parent
            mock_db.get_block_state.return_value = set()

            with self.assertRaises(BlockValidationError):
                BlockValidator.check_previous_block(block)

    # ---------------------------------------------------------
    # Coinbase
    # ---------------------------------------------------------

    def test_valid_coinbase_transaction(self):
        tx_id = "a" * 64
        block = self.valid_block.copy()
        block["txids"] = [tx_id]

        coinbase = {
            "type": "transaction",
            "height": 1,
            "outputs": [
                {
                    "pubkey": "b" * 64,
                    "value": 50 * 10**12,
                }
            ],
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db_class.return_value.get_object_with_id.return_value = coinbase

            BlockValidator.validate_coinbase_transaction(
                block,
                height=1,
                total_fees=0,
            )

    def test_coinbase_height_must_match_block_height(self):
        tx_id = "a" * 64
        block = self.valid_block.copy()
        block["txids"] = [tx_id]

        coinbase = {
            "type": "transaction",
            "height": 2,
            "outputs": [
                {
                    "pubkey": "b" * 64,
                    "value": 50 * 10**12,
                }
            ],
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db_class.return_value.get_object_with_id.return_value = coinbase

            with self.assertRaises(BlockValidationError) as context:
                BlockValidator.validate_coinbase_transaction(
                    block,
                    height=1,
                    total_fees=0,
                )

        self.assertEqual(
            context.exception.error_name,
            "INVALID_BLOCK_COINBASE",
        )

    def test_coinbase_cannot_exceed_reward_and_fees(self):
        tx_id = "a" * 64
        block = self.valid_block.copy()
        block["txids"] = [tx_id]

        coinbase = {
            "type": "transaction",
            "height": 1,
            "outputs": [
                {
                    "pubkey": "b" * 64,
                    "value": 50 * 10**12 + 1,
                }
            ],
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db_class.return_value.get_object_with_id.return_value = coinbase

            with self.assertRaises(BlockValidationError):
                BlockValidator.validate_coinbase_transaction(
                    block,
                    height=1,
                    total_fees=0,
                )

    # ---------------------------------------------------------
    # UTXO and regular transaction execution
    # ---------------------------------------------------------

    def test_execute_transaction_updates_utxos(self):
        private_key = Ed25519PrivateKey.generate()

        public_key = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()

        funding_id = "a" * 64
        transaction_id = "b" * 64

        funding_transaction = {
            "type": "transaction",
            "height": 1,
            "outputs": [
                {
                    "pubkey": public_key,
                    "value": 10,
                }
            ],
        }

        transaction = {
            "type": "transaction",
            "inputs": [
                {
                    "outpoint": {
                        "txid": funding_id,
                        "index": 0,
                    },
                    "sig": None,
                }
            ],
            "outputs": [
                {
                    "pubkey": public_key,
                    "value": 9,
                }
            ],
        }

        signing_bytes = CanonicalJSONHandler.to_canonical_json(
            transaction
        ).encode("utf-8")

        transaction["inputs"][0]["sig"] = private_key.sign(
            signing_bytes
        ).hex()

        db = MagicMock()
        db.get_object_with_id.return_value = funding_transaction

        utxos = {(funding_id, 0)}

        fee = BlockValidator.execute_regular_transaction(
            transaction_id,
            transaction,
            utxos,
            db,
        )

        self.assertEqual(fee, 1)
        self.assertEqual(utxos, {(transaction_id, 0)})

    def test_spent_output_cannot_be_spent_again(self):
        transaction_id = "b" * 64
        funding_id = "a" * 64

        transaction = {
            "type": "transaction",
            "inputs": [
                {
                    "outpoint": {
                        "txid": funding_id,
                        "index": 0,
                    },
                    "sig": "0" * 128,
                }
            ],
            "outputs": [
                {
                    "pubkey": "c" * 64,
                    "value": 9,
                }
            ],
        }

        db = MagicMock()
        utxos = {(transaction_id, 0)}

        with self.assertRaises(BlockValidationError):
            BlockValidator.execute_regular_transaction(
                transaction_id,
                transaction,
                utxos,
                db,
            )


if __name__ == "__main__":
    unittest.main()
