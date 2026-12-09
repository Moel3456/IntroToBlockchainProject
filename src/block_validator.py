import re
import time
from typing import Any

from src.canonical_json_handler import CanonicalJSONHandler
from src.genesis import GENESIS_BLOCK_ID
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.transaction_validator import (
    TransactionValidationError,
    get_referenced_output,
    validate_transaction,
    validate_transaction_format,
)


class BlockValidationError(Exception):
    def __init__(self, error_name: str, message: str):
        self.error_name = error_name  # z. B. "UNFINDABLE_OBJECT", "INVALID_BLOCK_POW", etc.
        super().__init__(message)


class MissingTransactions(Exception):
    def __init__(self, transaction_ids: list[str]):
        self.transaction_ids = transaction_ids
        super().__init__("Block validation is waiting for transactions")


class BlockValidator:
    @staticmethod
    def validate_block(
            block: dict[str, Any],
    ) -> tuple[int, set[tuple[str, int]]]:
        BlockValidator.check_all_fields_exist(block)
        BlockValidator.check_target(block)
        BlockValidator.check_pow(block)
        BlockValidator.check_previous_block(block)
        BlockValidator.check_transactions_in_db(block)

        height, utxos, total_fees = (
            BlockValidator.check_each_transaction_in_block(block)
        )

        BlockValidator.validate_coinbase_transaction(
            block,
            height,
            total_fees,
        )

        return height, utxos

    @staticmethod
    def check_previous_block(block: dict[str, Any]) -> None:
        if block["created"] > time.time():
            raise BlockValidationError(
                "INVALID_BLOCK_TIMESTAMP",
                "Block timestamp is in the future"
            )

        previous_id = block["previd"]

        if previous_id is None:
            canonical_json = CanonicalJSONHandler.to_canonical_json(block)
            block_id = ObjectHandler.to_object_id(canonical_json)

            if block_id != GENESIS_BLOCK_ID:
                raise BlockValidationError(
                    "INVALID_GENESIS",
                    "Only the protocol's genesis block may have no parent"
                )
            return

        db = ObjectDB()
        parent = db.get_object_with_id(previous_id)

        if parent is None:
            raise BlockValidationError(
                "UNKNOWN_OBJECT",
                f"Unknown parent block {previous_id}"
            )

        if parent.get("type") != "block":
            raise BlockValidationError(
                "INVALID_FORMAT",
                "Block previd must reference a block"
            )

        if db.get_block_state(previous_id) is None:
            raise BlockValidationError(
                "UNKNOWN_OBJECT",
                "Parent block has no validated block state"
            )

        if block["created"] <= parent["created"]:
            raise BlockValidationError(
                "INVALID_BLOCK_TIMESTAMP",
                "Block timestamp must be strictly later than its parent's"
            )

    @staticmethod
    def check_target(block: dict[str, Any]) -> None:
        expected = "0000abc000000000000000000000000000000000000000000000000000000000"
        if block.get("T") != expected:
            raise BlockValidationError(
                "INVALID_FORMAT",
                "Target does not match protocol requirements"
            )

    @staticmethod
    def check_all_fields_exist(block: dict[str, Any]) -> None:
        if not isinstance(block, dict):
            raise BlockValidationError(
                "INVALID_FORMAT",
                "Block must be a JSON object"
            )

        required_keys = {"T", "created", "nonce", "previd", "txids", "type"}
        allowed_keys = required_keys | {"miner", "note"}

        for field in required_keys:
            if field not in block:
                raise BlockValidationError(
                    "INVALID_FORMAT",
                    f"Missing required field: {field}"
                )

        for field in block:
            if field not in allowed_keys:
                raise BlockValidationError(
                    "INVALID_FORMAT",
                    f"Unexpected field present: {field}"
                )

        if block["type"] != "block":
            raise BlockValidationError(
                "INVALID_FORMAT",
                'Block type must be "block"'
            )

        if type(block["created"]) is not int or block["created"] < 0:
            raise BlockValidationError(
                "INVALID_FORMAT",
                "Block created must be a non-negative integer"
            )

        if not isinstance(block["txids"], list):
            raise BlockValidationError(
                "INVALID_FORMAT",
                "Block txids must be a list"
            )

        for field in ("T", "nonce"):
            value = block[field]
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise BlockValidationError(
                    "INVALID_FORMAT",
                    f"Block {field} must be 64 lowercase hexadecimal characters"
                )

        previous_id = block["previd"]
        if previous_id is not None:
            if not isinstance(previous_id, str) or re.fullmatch(r"[0-9a-f]{64}", previous_id) is None:
                raise BlockValidationError(
                    "INVALID_FORMAT",
                    "Block previd must be null or 64 lowercase hexadecimal characters"
                )

        for tx_id in block["txids"]:
            if not isinstance(tx_id, str) or re.fullmatch(r"[0-9a-f]{64}", tx_id) is None:
                raise BlockValidationError(
                    "INVALID_FORMAT",
                    "Each transaction ID must be 64 lowercase hexadecimal characters"
                )

        for field in ("miner", "note"):
            if field in block:
                value = block[field]
                if (
                    not isinstance(value, str)
                    or len(value) > 128
                    or any(not 0x20 <= ord(char) <= 0x7E for char in value)
                ):
                    raise BlockValidationError(
                        "INVALID_FORMAT",
                        f"Block {field} must be printable ASCII of at most 128 characters"
                    )

    @staticmethod
    def check_pow(block: dict[str, Any]) -> None:
        c_json = CanonicalJSONHandler.to_canonical_json(block)
        obj_id = ObjectHandler.to_object_id(c_json)
        if obj_id >= block["T"]:
            raise BlockValidationError(
                "INVALID_BLOCK_POW",
                f"Block {obj_id} does not meet mining target"
            )

    @staticmethod
    def check_transactions_in_db(
            block: dict[str, Any],
    ) -> None:
        db = ObjectDB()

        missing_ids = [
            tx_id
            for tx_id in dict.fromkeys(block["txids"])
            if not db.check_object_contained(tx_id)
        ]

        if missing_ids:
            raise MissingTransactions(missing_ids)



    @staticmethod
    def execute_regular_transaction(
        tx_id: str,
        transaction: dict[str, Any],
        utxos: set[tuple[str, int]],
        db: ObjectDB,
    ) -> int:
        try:
            validate_transaction_format(transaction)
        except ValueError as error:
            raise BlockValidationError("INVALID_FORMAT", str(error)) from error

        if "height" in transaction:
            raise BlockValidationError(
                "INVALID_FORMAT",
                "Expected a regular transaction"
            )

        spent_outputs = [
            (tx_input["outpoint"]["txid"], tx_input["outpoint"]["index"])
            for tx_input in transaction["inputs"]
        ]

        for outpoint in spent_outputs:
            if outpoint not in utxos:
                raise BlockValidationError(
                    "INVALID_TX_OUTPOINT",
                    f"Output {outpoint} is unavailable or already spent"
                )

        try:
            validate_transaction(transaction, db)
            total_input = sum(
                get_referenced_output(tx_input, db)["value"]
                for tx_input in transaction["inputs"]
            )
        except TransactionValidationError as error:
            raise BlockValidationError(error.name, str(error)) from error

        total_output = sum(
            output["value"] for output in transaction["outputs"]
        )

        utxos.difference_update(spent_outputs)
        utxos.update(
            (tx_id, index)
            for index in range(len(transaction["outputs"]))
        )

        return total_input - total_output

    @staticmethod
    def check_each_transaction_in_block(
        block: dict[str, Any],
    ) -> tuple[int, set[tuple[str, int]], int]:
        if block["previd"] is None:
            return 0, set(), 0

        db = ObjectDB()
        parent_state = db.get_block_state(block["previd"])

        if parent_state is None:
            raise BlockValidationError(
                "UNKNOWN_OBJECT",
                "The parent block has no validated UTXO state"
            )

        parent_height, parent_utxos = parent_state
        height = parent_height + 1
        utxos = parent_utxos.copy()
        total_fees = 0
        coinbase_id = None

        for position, tx_id in enumerate(block["txids"]):
            transaction = db.get_object_with_id(tx_id)

            if transaction is None:
                raise MissingTransactions([tx_id])

            try:
                validate_transaction_format(transaction)
            except ValueError as error:
                raise BlockValidationError(
                    "INVALID_FORMAT", str(error)
                ) from error

            if "height" in transaction:
                if position != 0:
                    raise BlockValidationError(
                        "INVALID_BLOCK_COINBASE",
                        "A coinbase may appear only at position 0"
                    )

                coinbase_id = tx_id
                continue

            for tx_input in transaction["inputs"]:
                if tx_input["outpoint"]["txid"] == coinbase_id:
                    raise BlockValidationError(
                        "INVALID_TX_OUTPOINT",
                        "The block's coinbase cannot be spent in the same block"
                    )

            total_fees += BlockValidator.execute_regular_transaction(
                tx_id, transaction, utxos, db
            )

        if coinbase_id is not None:
            utxos.add((coinbase_id, 0))

        return height, utxos, total_fees

    @staticmethod
    def validate_coinbase_transaction(
        block: dict[str, Any],
        height: int,
        total_fees: int,
    ) -> None:
        if not block["txids"]:
            return

        db = ObjectDB()
        first_tx_id = block["txids"][0]
        transaction = db.get_object_with_id(first_tx_id)

        if transaction is None:
            raise MissingTransactions([first_tx_id])

        if "height" not in transaction:
            return

        try:
            validate_transaction_format(transaction)
        except ValueError as error:
            raise BlockValidationError(
                "INVALID_FORMAT", str(error)
            ) from error

        if transaction["height"] != height:
            raise BlockValidationError(
                "INVALID_BLOCK_COINBASE",
                (
                    f"Coinbase height {transaction['height']} "
                    f"does not match block height {height}"
                )
            )

        block_reward = 50 * 10**12
        maximum_payment = block_reward + total_fees
        actual_payment = transaction["outputs"][0]["value"]

        if actual_payment > maximum_payment:
            raise BlockValidationError(
                "INVALID_BLOCK_COINBASE",
                (
                    f"Coinbase payment {actual_payment} exceeds "
                    f"reward plus fees {maximum_payment}"
                )
            )