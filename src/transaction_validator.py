import re

from src.object_db import ObjectDB
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from src.canonical_json_handler import CanonicalJSONHandler

def _validate_output(output: object) -> None:
    if not isinstance(output, dict) or set(output) != {"pubkey", "value"}:
        raise ValueError("An output must contain exactly pubkey and value")

    pubkey = output["pubkey"]
    if not isinstance(pubkey, str) or re.fullmatch(r"[0-9a-f]{64}", pubkey) is None:
        raise ValueError("pubkey must be a 32-byte lowercase hex string")

    value = output["value"]
    if type(value) is not int or value < 0:
        raise ValueError("Output value must be a non-negative integer")


def validate_coinbase(transaction: object) -> None:
    """Raise ValueError if a coinbase transaction has an invalid format."""
    if not isinstance(transaction, dict) or set(transaction) != {
        "type", "height", "outputs"
    }:
        raise ValueError("A coinbase must contain exactly type, height and outputs")

    if transaction["type"] != "transaction":
        raise ValueError('Coinbase type must be "transaction"')

    if type(transaction["height"]) is not int:
        raise ValueError("Coinbase height must be an integer")

    outputs = transaction["outputs"]
    if not isinstance(outputs, list) or len(outputs) != 1:
        raise ValueError("A coinbase must have exactly one output")

    _validate_output(outputs[0])



def validate_transaction_format(transaction: object) -> None:
    """Raise ValueError if a transaction has an invalid format."""
    if not isinstance(transaction, dict) or transaction.get("type") != "transaction":
        raise ValueError('Expected an object with type "transaction"')

    if "height" in transaction:
        validate_coinbase(transaction)
        return

    if set(transaction) != {"type", "inputs", "outputs"}:
        raise ValueError("A regular transaction must contain exactly type, inputs and outputs")

    inputs = transaction["inputs"]
    if not isinstance(inputs, list) or not inputs:
        raise ValueError("inputs must be a non-empty list")

    outputs = transaction["outputs"]
    if not isinstance(outputs, list):
        raise ValueError("outputs must be a list")

    for tx_input in inputs:
        _validate_input(tx_input)
    for output in outputs:
        _validate_output(output)


def _validate_input(tx_input: object) -> None:
    if not isinstance(tx_input, dict) or set(tx_input) != {"outpoint", "sig"}:
        raise ValueError("An input must contain exactly outpoint and sig")

    outpoint = tx_input["outpoint"]
    if not isinstance(outpoint, dict) or set(outpoint) != {"txid", "index"}:
        raise ValueError("An outpoint must contain exactly txid and index")

    txid = outpoint["txid"]
    if not isinstance(txid, str) or re.fullmatch(r"[0-9a-f]{64}", txid) is None:
        raise ValueError("txid must be a 32-byte lowercase hex string")

    index = outpoint["index"]
    if type(index) is not int or index < 0:
        raise ValueError("Outpoint index must be a non-negative integer")

    sig = tx_input["sig"]
    if not isinstance(sig, str) or re.fullmatch(r"[0-9a-f]{128}", sig) is None:
        raise ValueError("sig must be a 64-byte lowercase hex string")


class TransactionValidationError(ValueError):
    def __init__(self, name: str, message: str) -> None:
        super().__init__(message)
        self.name = name


def get_referenced_output(
        tx_input: dict,
        object_db: ObjectDB,
        received_objects: dict[str, dict] | None = None,
) -> dict:
    """Find the previous output for an input whose format has been checked."""
    txid = tx_input["outpoint"]["txid"]
    index = tx_input["outpoint"]["index"]
    previous_tx = object_db.get_object_with_id(txid)
    if previous_tx is None and received_objects is not None:
        previous_tx = received_objects.get(txid)

    if previous_tx is None:
        raise TransactionValidationError("UNKNOWN_OBJECT", f"Unknown transaction {txid}")

    if previous_tx.get("type") != "transaction":
        raise TransactionValidationError("INVALID_FORMAT", "Outpoint must refer to a transaction")

    outputs = previous_tx["outputs"]
    if index >= len(outputs):
        raise TransactionValidationError("INVALID_TX_OUTPOINT", f"Transaction {txid} has no output {index}")

    return outputs[index]


def validate_transaction(
        transaction: dict,
        object_db: ObjectDB,
        *,
        allow_missing: bool = False,
        received_objects: dict[str, dict] | None = None,
) -> None:
    """Validate a transaction for Task 2."""
    try:
        validate_transaction_format(transaction)
    except ValueError as error:
        raise TransactionValidationError("INVALID_FORMAT", str(error)) from error

    if "height" in transaction:
        return

    unsigned_transaction = {
        **transaction,
        "inputs": [{**tx_input, "sig": None} for tx_input in transaction["inputs"]],
    }
    signing_bytes = CanonicalJSONHandler.to_canonical_json(
        unsigned_transaction
    ).encode("utf-8")

    seen_outpoints = set()
    total_input = 0
    missing_inputs = False

    for tx_input in transaction["inputs"]:
        outpoint = tx_input["outpoint"]
        key = (outpoint["txid"], outpoint["index"])
        if key in seen_outpoints:
            raise TransactionValidationError(
                "INVALID_TX_CONSERVATION", "The same output is spent twice"
            )
        seen_outpoints.add(key)

        try:
            previous_output = get_referenced_output(
                tx_input, object_db, received_objects
            )
        except TransactionValidationError as error:
            if allow_missing and error.name == "UNKNOWN_OBJECT":
                missing_inputs = True
                continue
            raise
        public_key = Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(previous_output["pubkey"])
        )
        try:
            public_key.verify(bytes.fromhex(tx_input["sig"]), signing_bytes)
        except InvalidSignature as error:
            raise TransactionValidationError(
                "INVALID_TX_SIGNATURE", "Input signature does not match its previous output"
            ) from error

        total_input += previous_output["value"]

    total_output = sum(output["value"] for output in transaction["outputs"])
    if not missing_inputs and total_output > total_input:
        raise TransactionValidationError(
            "INVALID_TX_CONSERVATION", "Output value exceeds input value"
        )
