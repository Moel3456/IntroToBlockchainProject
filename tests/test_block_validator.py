import unittest

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.canonical_json_handler import CanonicalJSONHandler

from src.block_validator import (
    BlockValidator,
    BlockValidationError,
    MissingTransactions,
)
from unittest.mock import MagicMock, patch


class TestBlockValidator(unittest.TestCase):
    def setUp(self):
        # valid block as base for all tests
        self.valid_block = {
            "T": "0000abc000000000000000000000000000000000000000000000000000000000",
            "created": 1671062400,
            "miner": "Marabu",
            "nonce": "00000000000000000000000000000000000000000000000000000000005bb0f2",
            "note": "The New York Times 2022-12-13: Scientists Achieve Nuclear Fusion Breakthrough With Blast of 192 Lasers",
            "previd": None,
            "txids": [],
            "type": "block"
        }
    def test_validate_block_valid_block(self):
        # Should execute successfully without raising an exception
        try:
            BlockValidator.validate_block(self.valid_block)
        except BlockValidationError as e:
            self.fail(f"validate_block raised BlockValidationError unexpectedly: {e}")

    def test_validate_block_invalid_block_1(self):
        # missing fields -> should raise BlockValidationError
        invalid_block = self.valid_block.copy()
        del invalid_block["nonce"]

        with self.assertRaises(BlockValidationError):
            BlockValidator.validate_block(invalid_block)

    def test_validate_block_invalid_block_2(self):
        # invalid target -> should raise BlockValidationError
        invalid_block = self.valid_block.copy()
        invalid_block["T"] = "ffffffff00000000000000000000000000000000000000000000000000000000"

        with self.assertRaises(BlockValidationError):
            BlockValidator.validate_block(invalid_block)

    def test_validate_block_invalid_block_3(self):
        # invalid POW -> should raise BlockValidationError
        invalid_block = self.valid_block.copy()
        invalid_block["nonce"] = "0000000000000000000000000000000000000000000000000000000000000000"

        with self.assertRaises(BlockValidationError):
            BlockValidator.validate_block(invalid_block)

    # --- submethods ---

    def test_check_target(self):
        # T is exactly as given in the protocol (no exception)
        BlockValidator.check_target(self.valid_block)

        wrong_target_block = self.valid_block.copy()
        wrong_target_block["T"] = "0000000000000000000000000000000000000000000000000000000000000000"
        with self.assertRaises(BlockValidationError):
            BlockValidator.check_target(wrong_target_block)

    def test_check_all_fields_exist(self):
        # All necessary fields contained in the dict and not more than that (no exception)
        BlockValidator.check_all_fields_exist(self.valid_block)

        # Test case 1: Missing required field
        incomplete_block = self.valid_block.copy()
        del incomplete_block["created"]
        with self.assertRaises(BlockValidationError):
            BlockValidator.check_all_fields_exist(incomplete_block)

        # Test case 2: Unexpected/extra key (not allowed by protocol)
        invalid_block_extra_key = self.valid_block.copy()
        invalid_block_extra_key["extra_key"] = "not_allowed"
        with self.assertRaises(BlockValidationError):
            BlockValidator.check_all_fields_exist(invalid_block_extra_key)

        # Test case 3: Missing optional fields (should still be valid)
        block_without_optionals = self.valid_block.copy()
        block_without_optionals.pop("miner", None)
        block_without_optionals.pop("note", None)
        BlockValidator.check_all_fields_exist(block_without_optionals)

    def test_check_pow(self):
        # 1. valid block should pass
        BlockValidator.check_pow(self.valid_block)

        # 2. expect invalid pow error
        invalid_pow_block = self.valid_block.copy()
        invalid_pow_block["nonce"] = "0000000000000000000000000000000000000000000000000000000000000000"

        with self.assertRaises(BlockValidationError) as ctx:
            BlockValidator.check_pow(invalid_pow_block)
        self.assertEqual(ctx.exception.error_name, "INVALID_BLOCK_POW")

    def test_check_transactions_in_db_success_already_present(self):
        # Case 1: Transaction is already in the DB (no callback, no waiting needed)
        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.check_object_contained.return_value = True

            mock_callback = MagicMock()

            # Should pass immediately without errors
            BlockValidator.check_transactions_in_db(self.valid_block, request_object_callback=mock_callback)

            # Callback should not be called since the transaction was already present
            mock_callback.assert_not_called()

    def test_missing_transaction_can_be_checked_again_after_arrival(self):
        block = self.valid_block.copy()
        tx_id = "a" * 64
        block["txids"] = [tx_id]

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            db = mock_db_class.return_value
            db.check_object_contained.return_value = False
            callback = MagicMock()

            with self.assertRaises(MissingTransactions) as context:
                BlockValidator.check_transactions_in_db(block, callback)

            self.assertEqual(context.exception.transaction_ids, [tx_id])
            callback.assert_called_once_with(tx_id)
            db.check_object_contained.assert_called_once_with(tx_id)

            # The transaction arrives before validation is attempted again.
            db.check_object_contained.return_value = True
            callback.reset_mock()

            BlockValidator.check_transactions_in_db(block, callback)

            callback.assert_not_called()

    def test_all_missing_transactions_are_requested_once(self):
        block = self.valid_block.copy()
        first_id = "a" * 64
        second_id = "b" * 64
        block["txids"] = [first_id, second_id, first_id]

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            db = mock_db_class.return_value
            db.check_object_contained.return_value = False
            callback = MagicMock()

            with self.assertRaises(MissingTransactions) as context:
                BlockValidator.check_transactions_in_db(block, callback)

            self.assertEqual(
                context.exception.transaction_ids,
                [first_id, second_id],
            )
            self.assertEqual(
                [call.args[0] for call in callback.call_args_list],
                [first_id, second_id],
            )
            self.assertEqual(db.check_object_contained.call_count, 2)

    def test_check_for_coinbase_valid(self):
        # Valid block with a single coinbase transaction at index 0
        block_with_coinbase = self.valid_block.copy()
        block_with_coinbase["txids"] = ["coinbase_tx_id"]

        coinbase_tx = {
            "height": 1,
            "outputs": [{"pubkey": "some_pubkey", "value": 50000000000000}],
            "type": "transaction"
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = coinbase_tx

            # Should pass without exception
            BlockValidator.check_for_coinbase_transaction(block_with_coinbase)

    def test_check_for_coinbase_multiple_fails(self):
        # Invalid block with multiple coinbase-like transactions (0 inputs)
        block_multiple_cb = self.valid_block.copy()
        block_multiple_cb["txids"] = ["cb_1", "cb_2"]

        cb_tx = {"outputs": [{"pubkey": "key", "value": 50000}],"type": "transaction"}

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = cb_tx

            # Should raise BlockValidationError because there's more than one coinbase
            with self.assertRaises(BlockValidationError) as ctx:
                BlockValidator.check_for_coinbase_transaction(block_multiple_cb)
            self.assertEqual(ctx.exception.error_name, "INVALID_COINBASE_TRANSACTION")

    def test_check_for_coinbase_spent_in_same_block_fails(self):
        # Invalid block where the coinbase is spent by a subsequent transaction in the same block
        block_spent_cb = self.valid_block.copy()
        block_spent_cb["txids"] = ["coinbase_id", "regular_tx_id"]

        cb_tx = {"outputs": [{"pubkey": "key", "value": 50000}], "type": "transaction"}
        regular_tx = {
            "inputs": [{"txid": "coinbase_id", "value": 50000}],
            "outputs": [{"pubkey": "key2", "value": 49000}],
            "type": "transaction"
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.side_effect = lambda oid: cb_tx if oid == "coinbase_id" else regular_tx

            # Should fail because coinbase cannot be spent in the same block
            with self.assertRaises(BlockValidationError) as ctx:
                BlockValidator.check_for_coinbase_transaction(block_spent_cb)
            self.assertEqual(ctx.exception.error_name, "INVALID_COINBASE_TRANSACTION")

    def test_validate_coinbase_valid_with_protocol_example(self):
        # Use the block that contains the exact coinbase txid from the protocol example
        block_cb = self.valid_block.copy()
        coinbase_tx_id = "6ebfb4c8e8e9b19dcf54c6ce3e1e143da1f473ea986e70c5cb8899a4671c933a"
        block_cb["txids"] = [coinbase_tx_id]

        # Exact coinbase transaction object from the protocol example
        coinbase_tx = {
            "height": 1,
            "outputs": [
                {
                    "pubkey": "3f0bc71a375b574e4bda3ddf502fe1afd99aa020bf6049adfe525d9ad18ff33f",
                    "value": 50000000000000
                }
            ],
            "type": "transaction"
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = coinbase_tx

            # Should pass successfully with the exact protocol example data
            BlockValidator.validate_coinbase_transaction(
                block_cb,
                height=1,
                total_fees=0,
            )
            BlockValidator.check_for_coinbase_transaction(block_cb)

    def test_validate_coinbase_invalid_outputs_fails(self):
        # Coinbase with 0 or multiple outputs should fail (must be exactly 1)
        block_cb = self.valid_block.copy()
        block_cb["txids"] = ["cb_id"]

        cb_tx = {
            "height": 1,
            "outputs": [], # Invalid: 0 outputs
            "type": "transaction"
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = cb_tx

            with self.assertRaises(BlockValidationError) as ctx:
                BlockValidator.validate_coinbase_transaction(
                    block_cb,
                    height=1,
                    total_fees=0,
                )
            self.assertEqual(ctx.exception.error_name, "INVALID_FORMAT")

    def test_validate_coinbase_conservation_law_exceeded_fails(self):
        # Coinbase output exceeds reward + fees -> violates conservation law
        block_cb = self.valid_block.copy()
        block_cb["txids"] = ["cb_id"]

        cb_tx = {
            "height": 1,
            "outputs": [{"pubkey": "a" * 64, "value": 999999999999999}], # Too high!
            "type": "transaction"
        }

        with patch("src.block_validator.ObjectDB") as mock_db_class:
            mock_db = mock_db_class.return_value
            mock_db.get_object_with_id.return_value = cb_tx

            with self.assertRaises(BlockValidationError) as ctx:
                BlockValidator.validate_coinbase_transaction(
                    block_cb,
                    height=1,
                    total_fees=0,
                )
            self.assertEqual(
                ctx.exception.error_name,
                "INVALID_BLOCK_COINBASE",
            )


    def test_coinbase_height_must_match_block_height(self):
        block = self.valid_block.copy()
        tx_id = "a" * 64
        block["txids"] = [tx_id]

        coinbase = {
            "type": "transaction",
            "height": 2,
            "outputs": [
                {"pubkey": "b" * 64, "value": 50 * 10**12}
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

    def test_execute_transaction_updates_utxos_and_prevents_double_spend(self):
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
            "outputs": [{"pubkey": public_key, "value": 10}],
        }

        transaction = {
            "type": "transaction",
            "inputs": [{
                "outpoint": {"txid": funding_id, "index": 0},
                "sig": None,
            }],
            "outputs": [{"pubkey": public_key, "value": 9}],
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
            transaction_id, transaction, utxos, db
        )

        self.assertEqual(fee, 1)
        self.assertEqual(utxos, {(transaction_id, 0)})

        with self.assertRaises(BlockValidationError) as context:
            BlockValidator.execute_regular_transaction(
                transaction_id, transaction, utxos, db
            )

        self.assertEqual(
            context.exception.error_name,
            "INVALID_TX_OUTPOINT",
        )
        self.assertEqual(utxos, {(transaction_id, 0)})