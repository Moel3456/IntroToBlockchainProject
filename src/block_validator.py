import time
from typing import Any, Callable

from src.canonical_json_handler import CanonicalJSONHandler
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler


class BlockValidationError(Exception):
    def __init__(self, error_name: str, message: str):
        self.error_name = error_name  # z. B. "UNFINDABLE_OBJECT", "INVALID_BLOCK_POW", etc.
        super().__init__(message)


class BlockValidator:
    @staticmethod
    def validate_block(block: dict[str, Any], request_object_callback: Callable[[str], None] | None = None) -> None:
        """
        Validates a block according to the Kerma protocol.

        Raises:
            BlockValidationError: If the block is invalid or if required
                                  transactions cannot be found within 5s
                                  (e.g., UNFINDABLE_OBJECT). The caller
                                  must catch this and notify the peer via network
                                  without closing the connection.
        """
        BlockValidator.check_all_fields_exist(block)
        BlockValidator.check_target(block)
        BlockValidator.check_pow(block)
        BlockValidator.check_previous_block(block)
        BlockValidator.check_transactions_in_db(block, request_object_callback)
        BlockValidator.check_each_transaction_in_block(block)
        BlockValidator.check_for_coinbase_transaction(block)
        BlockValidator.validate_coinbase_transaction(block)

    @staticmethod
    def check_previous_block(block: dict[str, Any]) -> None:
        pass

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
        # note and miner optional
        required_keys = ["T", "created", "nonce", "previd", "txids", "type"]
        allowed_keys = ["miner", "note"] + required_keys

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
    def check_transactions_in_db(block: dict[str, Any],
                                 request_object_callback: Callable[[str], None] | None = None) -> None:
        db = ObjectDB()

        for tx_id in block.get("txids", []):
            # Check if the transaction is already in the local DB
            if not db.check_object_contained(tx_id):
                if request_object_callback is not None:
                    request_object_callback(tx_id)

                # 5-second timeout waiting logic (polling)
                start_time = time.time()
                found = False
                timeout = 5.0  # 5 seconds limit according to protocol

                while time.time() - start_time < timeout:
                    if db.check_object_contained(tx_id):
                        found = True
                        break
                    time.sleep(0.1)  # Short sleep to prevent 100% CPU usage

                # If the transaction still hasn't arrived after 5 seconds -> fail
                if not found:
                    raise BlockValidationError(
                        "UNFINDABLE_OBJECT",
                        f"Transaction {tx_id} could not be found within 5s"
                    )

    @staticmethod
    def check_each_transaction_in_block(block: dict[str, Any]) -> None:
        """
        Step 8: Validate each transaction against the UTXO set and update state sequentially.

        ====================================================================
        ! TEAM NOTICE (STEP 8 - UTXO STATE INTEGRATION) !
        This method assumes the UTXO set management logic is implemented
        and accessible via `utxo_manager` following state formula:
        u' = (u \\ inputs) U outputs
        ====================================================================
        """
        txids = block.get("txids", [])
        db = ObjectDB()

        if len(txids) != len(set(txids)):
            raise BlockValidationError(
                "DUPLICATE_TRANSACTION_IN_BLOCK",
                "Block contains duplicate transaction IDs"
            )

        for tx_id in txids:
            tx_data = db.get_object_with_id(tx_id)

            # --- PLACEHOLDER / MOCK FOR UTXO INTEGRATION ---
            # 1. Check if all inputs exist in current UTXO set
            # 2. Check signatures and conservation law
            # 3. Apply changes to UTXO set (remove spent, add new outputs)
            # TODO do after UTXO helper is completed
            # ------------------------------------------------
            pass

    @staticmethod
    def check_for_coinbase_transaction(block: dict[str, Any]) -> None:
        """
        Check for coinbase transactions according to the protocol:
        - At most one coinbase transaction in a block.
        - If present, must be at index 0 in txids.
        - The coinbase transaction cannot be spent in another transaction in the same block.
        - Coinbase is optional (even if txids is not empty, it might not be present).
        """
        tx_ids = block.get("txids", [])
        if not tx_ids:
            return

        db = ObjectDB()
        first_tx_id = tx_ids[0]

        # check if first transaction is coinbase transaction
        first_tx = db.get_object_with_id(first_tx_id)
        if first_tx is None:
            raise BlockValidationError(
                "UNFINDABLE_OBJECT",
                f"Transaction {first_tx_id} not found in database"
            )

        has_coinbase = "inputs" not in first_tx or len(first_tx["inputs"]) == 0

        # If we have a coinbase, check from index one onward. If not, check all txs from index 0.
        txs_to_check = tx_ids[1:] if has_coinbase else tx_ids

        for tx_id in txs_to_check:
            tx_data = db.get_object_with_id(tx_id)
            if tx_data and len(tx_data.get("inputs", [])) == 0:
                if has_coinbase:
                    raise BlockValidationError(
                        "INVALID_COINBASE_TRANSACTION",
                        "At most one coinbase transaction is allowed in a block"
                    )
                else:
                    raise BlockValidationError(
                        "INVALID_COINBASE_TRANSACTION",
                        "A coinbase transaction must be at index 0 if present"
                    )

        # If we have a coinbase, additionally check that it's not spent in the block
        if has_coinbase:
            for tx_id in tx_ids[1:]:
                tx_data = db.get_object_with_id(tx_id)
                if tx_data:
                    for inp in tx_data.get("inputs", []):
                        if inp.get("txid") == first_tx_id or inp.get("objectid") == first_tx_id:
                            raise BlockValidationError(
                                "INVALID_COINBASE_TRANSACTION",
                                "Coinbase transaction cannot be spent in the same block"
                            )

    @staticmethod
    def validate_coinbase_transaction(block: dict[str, Any]) -> None:
        """
        8. Validate the coinbase transaction IF there is one.
        If the block has no coinbase transaction, returns early.
        (a) Check that the coinbase transaction has no inputs, exactly one output and a height.
        (b) Verify the law of conservation for the coinbase transaction.
        """
        tx_ids = block.get("txids", [])
        if not tx_ids:
            return

        db = ObjectDB()
        first_tx_id = tx_ids[0]
        coinbase_tx_as_dict = db.get_object_with_id(first_tx_id)
        if not coinbase_tx_as_dict:
            return

        # Fast check: If the first transaction has inputs, it's a regular transaction
        # -> No coinbase exists in this block, so we skip validation safely.
        inputs = coinbase_tx_as_dict.get("inputs", [])
        if len(inputs) > 0:
            return

        # --- From here on, we validate the actual coinbase transaction (Rule 8a & 8b) ---
        outputs = coinbase_tx_as_dict.get("outputs", [])
        height = coinbase_tx_as_dict.get("height")
        pubkey = outputs[0].get("pubkey") if outputs else None

        if len(outputs) != 1:
            raise BlockValidationError(
                "INVALID_COINBASE_TRANSACTION",
                "Coinbase transaction must have exactly one output"
            )

        if height is None or not isinstance(height, int) or height < 0:
            raise BlockValidationError(
                "INVALID_COINBASE_TRANSACTION",
                "Coinbase transaction must have a valid height format"
            )

        if not pubkey or not isinstance(pubkey, str):
            raise BlockValidationError(
                "INVALID_COINBASE_TRANSACTION",
                "Coinbase transaction must have a valid public key format"
            )

        # (b) Verify the law of conservation
        block_reward = 50 * 10 ** 12  # 50 * 10^12 picaker

        total_fees = 0
        for tx_id in tx_ids[1:]:
            tx_data = db.get_object_with_id(tx_id)
            if tx_data:
                input_sum = sum(inp.get("value", 0) for inp in tx_data.get("inputs", []))
                output_sum = sum(out.get("value", 0) for out in tx_data.get("outputs", []))
                total_fees += max(0, input_sum - output_sum)

        coinbase_output_value = outputs[0].get("value", 0)
        max_allowed_output = block_reward + total_fees

        if coinbase_output_value > max_allowed_output:
            raise BlockValidationError(
                "INVALID_COINBASE_TRANSACTION",
                f"Coinbase output value ({coinbase_output_value}) exceeds allowed reward + fees ({max_allowed_output})"
            )
