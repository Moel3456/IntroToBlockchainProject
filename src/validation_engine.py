from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from src.canonical_json_handler import CanonicalJSONHandler
from src.genesis import GENESIS_BLOCK_ID
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.block_validator import (
    BlockValidator,
    BlockValidationError,
    MissingTransactions,
)
from src.transaction_validator import (
    TransactionValidationError,
    get_referenced_output,
    validate_transaction_format,
    validate_transaction,
)


@dataclass
class EngineCallbacks:
    """Connect validation logic to networking and timer management."""

    request_object: Callable[[str], None]
    broadcast_object: Callable[[str], None]
    send_error: Callable[[str | None, str, str, str, bool], None]
    schedule_timeout: Callable[[str, float, Callable[[], None]], None]
    cancel_timeout: Callable[[str], None]


def validate_block_syntax(
        block: dict[str, Any],
) -> tuple[bool, str, str]:
    """Check block rules that do not require other objects."""
    try:
        BlockValidator.check_all_fields_exist(block)
        BlockValidator.check_target(block)
    except BlockValidationError as error:
        return False, error.error_name, str(error)

    if block["created"] > time.time():
        return (
            False,
            "INVALID_BLOCK_TIMESTAMP",
            "Block timestamp is in the future",
        )

    return True, "", ""


class ValidationEngine:
    """Validate transactions and blocks with recursive dependency fetching."""

    FIXED_TARGET = (
        "0000abc000000000000000000000000000000000000000000000000000000000"
    )
    DEPENDENCY_TIMEOUT = 5.0

    def __init__(self, callbacks: EngineCallbacks, db: ObjectDB | None = None) -> None:
        self.db = db if db is not None else ObjectDB()
        self.cb = callbacks

        self.longest_tip_id, self.longest_height = (
            self.db.get_longest_chain_tip()
        )

        self.invalid_objects: dict[str, str] = {}

        # Objects that have arrived but are not yet fully validated.
        self.pending_objects: dict[str, dict[str, Any]] = {}
        self.pending_peer_ids: dict[str, str | None] = {}

        # object_id -> dependencies not yet successfully validated.
        self.waiting_for: dict[str, set[str]] = {}

        # object_id -> dependencies not yet received.
        self.awaiting_arrival: dict[str, set[str]] = {}

        # dependency_id -> objects waiting for this dependency.
        self.dependents_of: dict[str, set[str]] = {}

    # =========================================================
    # Public API
    # =========================================================

    def submit_object(
            self,
            obj: object,
            peer_id: str | None = None,
    ) -> None:
        """Submit an incoming object for validation."""

        if not isinstance(obj, dict):
            self._send_error(
                peer_id,
                None,
                "INVALID_FORMAT",
                "Object must be a JSON object",
            )
            return

        try:
            obj_id = self._get_object_id(obj)
        except (TypeError, ValueError):
            self._send_error(
                peer_id,
                None,
                "INVALID_FORMAT",
                "Object cannot be converted to canonical JSON",
            )
            return

        # Notify dependents immediately when this object arrives.
        self._on_dependency_arrived(obj_id)

        if self._is_already_known(obj_id, peer_id):
            return

        obj_type = obj.get("type")

        if obj_type == "transaction":
            self._handle_transaction(obj_id, obj, peer_id)
        elif obj_type == "block":
            self._handle_block(obj_id, obj, peer_id)
        else:
            self._reject_object(
                obj_id,
                peer_id,
                "INVALID_FORMAT",
                f"Unsupported object type: {obj_type}",
            )

        for dependent_id in list(self.dependents_of.get(obj_id, set())):
            self._recheck_pending_object(dependent_id)

    def get_longest_chain_tip(self) -> tuple[str, int]:
        """Return the longest valid chain tip and its height."""

        return self.longest_tip_id, self.longest_height

    # =========================================================
    # General object helpers
    # =========================================================

    @staticmethod
    def _get_object_id(obj: dict[str, Any]) -> str:
        canonical_json = CanonicalJSONHandler.to_canonical_json(obj)
        return ObjectHandler.to_object_id(canonical_json)

    def _is_already_known(
            self,
            obj_id: str,
            peer_id: str | None,
    ) -> bool:
        """Return True if the object is invalid, stored or pending."""

        if obj_id in self.invalid_objects:
            error_name = self.invalid_objects[obj_id]
            self._send_error(
                peer_id,
                obj_id,
                error_name,
                f"Object is already known to be invalid: {error_name}",
            )
            return True

        if self.db.check_object_contained(obj_id):
            return True

        return obj_id in self.pending_objects

    def _send_error(
            self,
            peer_id: str | None,
            obj_id: str | None,
            error_name: str,
            message: str,
    ) -> None:
        self.cb.send_error(
            peer_id,
            obj_id,
            error_name,
            message,
            error_name != "UNFINDABLE_OBJECT",
        )

    def _refresh_longest_tip(self) -> None:
        self.longest_tip_id, self.longest_height = (
            self.db.get_longest_chain_tip()
        )

    # =========================================================
    # Transaction validation
    # =========================================================

    def _handle_transaction(
            self,
            tx_id: str,
            tx: dict[str, Any],
            peer_id: str | None,
    ) -> None:
        """Validate a transaction or wait for its input transactions."""

        try:
            validate_transaction(
                tx, self.db, allow_missing=True,
                received_objects=self.pending_objects,
            )
        except TransactionValidationError as error:
            self._reject_object(
                tx_id, peer_id, error.name, str(error)
            )
            return
        except ValueError as error:
            self._reject_object(
                tx_id,
                peer_id,
                "INVALID_FORMAT",
                str(error),
            )
            return

        missing_ids = self._get_missing_transaction_dependencies(tx)

        if self._reject_invalid_dependencies(
                tx_id, peer_id, missing_ids
        ):
            return

        if missing_ids:
            self._wait_for_dependencies(
                tx_id, tx, missing_ids, peer_id
            )
            return

        self._validate_and_store_transaction(tx_id, tx, peer_id)

    def _get_missing_transaction_dependencies(
            self,
            tx: dict[str, Any],
    ) -> set[str]:
        """Find input transactions that are not stored yet."""

        if "height" in tx:
            return set()

        missing_ids = set()

        for tx_input in tx["inputs"]:
            dependency_id = tx_input["outpoint"]["txid"]

            if not self.db.check_object_contained(dependency_id):
                missing_ids.add(dependency_id)

        return missing_ids

    def _validate_and_store_transaction(
            self,
            tx_id: str,
            tx: dict[str, Any],
            peer_id: str | None,
    ) -> None:
        try:
            validate_transaction(tx, self.db)
        except TransactionValidationError as error:
            self._reject_object(
                tx_id, peer_id, error.name, str(error)
            )
            return

        self._store_transaction(tx_id, tx)

    def _store_transaction(
            self,
            tx_id: str,
            tx: dict[str, Any],
    ) -> None:
        """Store and announce a validated transaction."""

        stored = self.db.store_object(tx)

        if stored:
            self.cb.broadcast_object(tx_id)

        if self.db.check_object_contained(tx_id):
            self._on_dependency_received(tx_id)

    # =========================================================
    # Block validation
    # =========================================================

    def _handle_block(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
    ) -> None:
        """Validate a block or wait for its dependencies."""

        if not self._check_block_syntax(block_id, block, peer_id):
            return

        if not self._check_block_pow(block_id, peer_id):
            return

        dependency_ids = self._get_block_dependency_ids(block)

        if self._reject_invalid_dependencies(
                block_id, peer_id, dependency_ids
        ):
            return

        if not self._check_known_parent(block_id, block, peer_id):
            return

        if not self._check_known_coinbases(block_id, block, peer_id):
            return

        if not self._check_known_block_fees(block_id, block, peer_id):
            return

        missing_ids = self._get_missing_dependencies(dependency_ids)

        if missing_ids:
            self._wait_for_dependencies(
                block_id, block, missing_ids, peer_id
            )
            return

        self._validate_and_store_block(block_id, block, peer_id)

    def _check_block_syntax(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
    ) -> bool:
        valid, error_name, message = validate_block_syntax(block)

        if not valid:
            self._reject_object(
                block_id, peer_id, error_name, message
            )
            return False

        return True

    def _check_block_pow(
            self,
            block_id: str,
            peer_id: str | None,
    ) -> bool:
        """Check the block hash against the protocol's fixed target."""

        try:
            block_number = int(block_id, 16)
            target = int(self.FIXED_TARGET, 16)
        except (ValueError, TypeError):
            block_number = target = -1

        if 0 <= block_number < target and target >= 0:
            return True

        self._reject_object(
            block_id,
            peer_id,
            "INVALID_BLOCK_POW",
            "Block proof-of-work is invalid",
        )
        return False

    @staticmethod
    def _get_block_dependency_ids(
            block: dict[str, Any],
    ) -> set[str]:
        """Return the parent ID and all transaction IDs."""

        dependencies = set(block["txids"])

        if block["previd"] is not None:
            dependencies.add(block["previd"])

        return dependencies

    def _get_missing_dependencies(
            self,
            dependency_ids: set[str],
    ) -> set[str]:
        return {
            dependency_id
            for dependency_id in dependency_ids
            if not self.db.check_object_contained(dependency_id)
        }

    def _check_known_parent(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
    ) -> bool:
        parent_id = block["previd"]

        if parent_id is None:
            if block_id != GENESIS_BLOCK_ID:
                self._reject_object(
                    block_id, peer_id, "INVALID_GENESIS",
                    "Only the protocol's genesis block may have no parent",
                )
                return False
            return True

        parent = self.db.get_object_with_id(parent_id, as_dict=True)
        if parent is None:
            parent = self.pending_objects.get(parent_id)
        if parent is None:
            return True

        if parent.get("type") != "block":
            self._reject_object(
                block_id, peer_id, "INVALID_FORMAT",
                "Block previd must reference a block",
            )
            return False

        if block["created"] <= parent["created"]:
            self._reject_object(
                block_id, peer_id, "INVALID_BLOCK_TIMESTAMP",
                "Block timestamp must be strictly later than its parent's",
            )
            return False

        return True

    def _check_known_coinbases(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
    ) -> bool:
        parent_state = self.db.get_block_state(block["previd"])
        known_transactions = []
        coinbase_id = None

        try:
            for position, tx_id in enumerate(block["txids"]):
                transaction = self.db.get_object_with_id(tx_id, as_dict=True)
                if transaction is None:
                    transaction = self.pending_objects.get(tx_id)
                if transaction is None:
                    continue

                validate_transaction_format(transaction)
                known_transactions.append(transaction)

                if "height" in transaction:
                    if position != 0:
                        raise BlockValidationError(
                            "INVALID_BLOCK_COINBASE",
                            "A coinbase may appear only at position 0",
                        )
                    coinbase_id = tx_id
                    if parent_state is not None and transaction["height"] != parent_state[0] + 1:
                        raise BlockValidationError(
                            "INVALID_BLOCK_COINBASE",
                            "Coinbase height does not match block height",
                        )

            if coinbase_id is not None:
                for transaction in known_transactions:
                    for tx_input in transaction.get("inputs", []):
                        if tx_input["outpoint"]["txid"] == coinbase_id:
                            raise BlockValidationError(
                                "INVALID_TX_OUTPOINT",
                                "The block's coinbase cannot be spent in the same block",
                            )

        except BlockValidationError as error:
            self._reject_object(block_id, peer_id, error.error_name, str(error))
            return False
        except ValueError as error:
            self._reject_object(block_id, peer_id, "INVALID_FORMAT", str(error))
            return False

        return True

    def _check_known_block_fees(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
    ) -> bool:
        transactions = []
        for tx_id in block["txids"]:
            transaction = self.db.get_object_with_id(tx_id, as_dict=True)
            if transaction is None:
                transaction = self.pending_objects.get(tx_id)
            if transaction is None:
                return True
            transactions.append(transaction)

        if not transactions or "height" not in transactions[0]:
            return True

        try:
            total_fees = 0
            for transaction in transactions[1:]:
                validate_transaction(
                    transaction, self.db,
                    received_objects=self.pending_objects,
                )
                input_value = sum(
                    get_referenced_output(
                        tx_input, self.db, self.pending_objects
                    )["value"]
                    for tx_input in transaction["inputs"]
                )
                output_value = sum(
                    output["value"] for output in transaction["outputs"]
                )
                total_fees += input_value - output_value

            payment = transactions[0]["outputs"][0]["value"]
            if payment > 50 * 10**12 + total_fees:
                self._reject_object(
                    block_id, peer_id, "INVALID_BLOCK_COINBASE",
                    "Coinbase payment exceeds reward plus fees",
                )
                return False

        except TransactionValidationError as error:
            if error.name == "UNKNOWN_OBJECT":
                return True
            self._reject_object(block_id, peer_id, error.name, str(error))
            return False

        return True

    def _validate_and_store_block(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
    ) -> None:
        try:
            height, utxos = BlockValidator.validate_block(block)

        except MissingTransactions as error:
            self._handle_missing_block_transactions(
                block_id,
                block,
                peer_id,
                set(error.transaction_ids),
            )
            return

        except TransactionValidationError as error:
            self._reject_object(
                block_id, peer_id, error.name, str(error)
            )
            return

        except BlockValidationError as error:
            self._reject_object(
                block_id, peer_id, error.error_name, str(error)
            )
            return

        except ValueError as error:
            self._reject_object(
                block_id,
                peer_id,
                "INVALID_FORMAT",
                str(error),
            )
            return

        self._store_block(block_id, block, height, utxos)

    def _handle_missing_block_transactions(
            self,
            block_id: str,
            block: dict[str, Any],
            peer_id: str | None,
            missing_ids: set[str],
    ) -> None:
        if not missing_ids:
            self._reject_object(
                block_id,
                peer_id,
                "INVALID_BLOCK",
                "Block validation failed because transactions are missing",
            )
            return

        if self._reject_invalid_dependencies(
                block_id, peer_id, missing_ids
        ):
            return

        self._wait_for_dependencies(
            block_id, block, missing_ids, peer_id
        )

    def _store_block(
            self,
            block_id: str,
            block: dict[str, Any],
            height: int,
            utxos: Any,
    ) -> None:
        """Store a validated block and update the longest chain tip."""

        self.db.store_validated_block(block, height, utxos)
        self._refresh_longest_tip()

        self.cb.broadcast_object(block_id)
        self._on_dependency_received(block_id)

    # =========================================================
    # Dependency validation
    # =========================================================

    def _reject_invalid_dependencies(
            self,
            obj_id: str,
            peer_id: str | None,
            dependency_ids: set[str],
    ) -> bool:
        """Reject an object if any referenced dependency is invalid."""

        for dependency_id in dependency_ids:
            if dependency_id in self.invalid_objects:
                self._reject_object(
                    obj_id,
                    peer_id,
                    "INVALID_ANCESTRY",
                    f"Dependency {dependency_id} is invalid",
                )
                return True

        return False

    def _wait_for_dependencies(
            self,
            obj_id: str,
            obj: dict[str, Any],
            missing_ids: set[str],
            peer_id: str | None,
    ) -> None:
        """Register dependencies, request missing objects and start timeout."""

        invalid_ids = {
            dep_id
            for dep_id in missing_ids
            if dep_id in self.invalid_objects
        }

        if invalid_ids:
            self._reject_object(
                obj_id,
                peer_id,
                "INVALID_ANCESTRY",
                f"Dependency {next(iter(invalid_ids))} is invalid",
            )
            return

        missing_ids = self._get_missing_dependencies(missing_ids)

        if not missing_ids:
            self.submit_object(obj, peer_id)
            return

        self.pending_objects[obj_id] = obj
        self.pending_peer_ids[obj_id] = peer_id
        self.waiting_for[obj_id] = set(missing_ids)

        # Dependencies already pending have already arrived.
        awaiting = {
            dep_id
            for dep_id in missing_ids
            if dep_id not in self.pending_objects
        }

        self.awaiting_arrival[obj_id] = awaiting

        for dependency_id in missing_ids:
            self.dependents_of.setdefault(
                dependency_id, set()
            ).add(obj_id)

        # Start timeout only if some dependencies have not arrived.
        if awaiting:
            self.cb.schedule_timeout(
                obj_id,
                self.DEPENDENCY_TIMEOUT,
                lambda oid=obj_id: self._on_timeout(oid),
            )

        # Request dependencies that have not arrived yet.
        for dependency_id in awaiting:
            self.cb.request_object(dependency_id)

    def _on_dependency_arrived(
            self,
            dependency_id: str,
    ) -> None:
        """Notify dependents that a dependency has arrived."""

        dependent_ids = self.dependents_of.get(dependency_id, set())

        for obj_id in dependent_ids:
            awaiting = self.awaiting_arrival.get(obj_id)

            if awaiting is None:
                continue

            awaiting.discard(dependency_id)

            if not awaiting:
                self.cb.cancel_timeout(obj_id)

    def _on_dependency_received(
            self,
            dependency_id: str,
    ) -> None:
        """Resume validation after a dependency was validated and stored."""

        dependent_ids = self.dependents_of.pop(
            dependency_id, set()
        )

        for obj_id in dependent_ids:
            missing = self.waiting_for.get(obj_id)

            if missing is None:
                continue

            missing.discard(dependency_id)

            if not missing:
                self._resume_pending_object(obj_id)
            else:
                self._recheck_pending_object(obj_id)

    def _recheck_pending_object(self, obj_id: str) -> None:
        """Check newly available information without restarting arrival timers."""
        obj = self.pending_objects.get(obj_id)
        if obj is None:
            return
        peer_id = self.pending_peer_ids.get(obj_id)

        if obj["type"] == "transaction":
            try:
                validate_transaction(
                    obj, self.db, allow_missing=True,
                    received_objects=self.pending_objects,
                )
            except TransactionValidationError as error:
                self._reject_object(obj_id, peer_id, error.name, str(error))
        elif obj["type"] == "block":
            if not self._check_known_parent(obj_id, obj, peer_id):
                return
            if not self._check_known_coinbases(obj_id, obj, peer_id):
                return
            self._check_known_block_fees(obj_id, obj, peer_id)

    def _resume_pending_object(self, obj_id: str) -> None:
        """Cancel timeout and restart object validation."""

        self.cb.cancel_timeout(obj_id)

        self.waiting_for.pop(obj_id, None)
        self.awaiting_arrival.pop(obj_id, None)

        obj = self.pending_objects.pop(obj_id, None)
        peer_id = self.pending_peer_ids.pop(obj_id, None)

        if obj is not None:
            self.submit_object(obj, peer_id)

    def _on_timeout(self, obj_id: str) -> None:
        """Reject an object if dependencies did not arrive in time."""

        if obj_id not in self.pending_objects:
            return

        if not self.awaiting_arrival.get(obj_id):
            return

        peer_id = self.pending_peer_ids.get(obj_id)

        self._reject_object(
            obj_id,
            peer_id,
            "UNFINDABLE_OBJECT",
            "A required dependency was not received within 5 seconds",
        )

    # =========================================================
    # Rejection and cleanup
    # =========================================================

    def _reject_object(
            self,
            obj_id: str,
            peer_id: str | None,
            error_name: str,
            message: str,
            dependent_error_name: str | None = None,
    ) -> None:
        """Reject an object and recursively reject its dependents."""

        if obj_id in self.invalid_objects:
            return

        if error_name != "UNFINDABLE_OBJECT":
            self.invalid_objects[obj_id] = error_name

        self._remove_pending_state(obj_id)

        dependent_ids = self.dependents_of.pop(
            obj_id, set()
        )

        if dependent_error_name is None:
            dependent_error_name = (
                "UNFINDABLE_OBJECT"
                if error_name == "UNFINDABLE_OBJECT"
                else "INVALID_ANCESTRY"
            )

        self._reject_dependents(
            obj_id,
            dependent_ids,
            dependent_error_name,
        )

        self._send_error(
            peer_id,
            obj_id,
            error_name,
            message,
        )

    def _remove_pending_state(self, obj_id: str) -> None:
        """Remove an object's pending state and reverse dependencies."""

        self.pending_objects.pop(obj_id, None)
        self.pending_peer_ids.pop(obj_id, None)
        self.awaiting_arrival.pop(obj_id, None)

        dependencies = self.waiting_for.pop(obj_id, set())

        self.cb.cancel_timeout(obj_id)

        for dependency_id in dependencies:
            dependents = self.dependents_of.get(dependency_id)

            if dependents is None:
                continue

            dependents.discard(obj_id)

            if not dependents:
                self.dependents_of.pop(dependency_id, None)

    def _reject_dependents(
            self,
            obj_id: str,
            dependent_ids: set[str],
            error_name: str,
    ) -> None:
        """Recursively reject every object depending on obj_id."""

        for dependent_id in dependent_ids:
            peer_id = self.pending_peer_ids.get(dependent_id)

            self._reject_object(
                dependent_id,
                peer_id,
                error_name,
                f"Dependency {obj_id} is unavailable or invalid",
                error_name,
            )

