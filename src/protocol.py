"""Kerma protocol layer for Task 1: handshake, peer discovery and protocol errors.

This module knows the protocol rules but nothing about sockets. The networking
layer (a separate module) owns TCP, receive buffering and threads/event loops,
and talks to this module through the contract below.

Networking layer -> ProtocolHandler
    on_connection_opened(conn_id, outgoing_peer)
        Once per connection, right after connecting or accepting. outgoing_peer
        is the "host:port" we dialled, or None for an incoming connection (an
        incoming connection's source port is not its listening port).
    on_line(conn_id, line)
        Once per complete message: the raw bytes of one line, without the
        trailing b"\\n". The networking layer splits the byte stream on b"\\n"
        and never decodes or parses it.
    on_connection_closed(conn_id)
        Once, when the socket is gone (closed by either side).
    check_timeouts()
        Periodically, e.g. once per second. Enforces the 20 s hello deadline.
    on_connect_failed(peer)
        When an outgoing connection attempt to "host:port" fails.

ProtocolHandler -> networking layer (the Transport given to the constructor)
    send(conn_id, data)
        data is one complete message: canonical JSON, UTF-8 encoded, already
        ending in b"\\n". Write it unchanged, in call order.
    close(conn_id)
        Write everything already passed to send() for this connection, then
        close it. Errors are always sent with send() before close() is called.

Both Transport methods are called while this module holds its lock, so they
must not block for long (queue the data or use non-blocking writes) and must
not wait for another thread that is calling into this handler.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any, Protocol

from src.canonical_json_handler import CanonicalJSONHandler
from src.block_validator import (
    BlockValidator,
    BlockValidationError,
    MissingTransactions,
)
from src.peers_storage import PeersStorage
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.transaction_validator import TransactionValidationError, validate_transaction
from src.validation_engine import EngineCallbacks, ValidationEngine

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "0.10.0"
HANDSHAKE_TIMEOUT_SECONDS = 20.0
MAX_PEERS_PER_MESSAGE = 30
MAX_AGENT_LENGTH = 128

INVALID_FORMAT = "INVALID_FORMAT"
INVALID_HANDSHAKE = "INVALID_HANDSHAKE"
UNKNOWN_OBJECT = "UNKNOWN_OBJECT"

# "0.10.x with x a single decimal digit"
_VERSION_PATTERN = re.compile(r"0\.10\.[0-9]")

# Protocol message types that Task 1 does not process. The task says we are
# not required to check their validity and must not close the connection.
_LATER_TASK_TYPES = frozenset({
    "getobject", "ihaveobject", "object", "getchaintip", "chaintip",
    "getmempool", "mempool", "error",
})

ConnectionId = Hashable


class Transport(Protocol):
    """What the networking layer provides to the protocol layer."""

    def send(self, conn_id: ConnectionId, data: bytes) -> None: ...

    def close(self, conn_id: ConnectionId) -> None: ...


class ProtocolViolation(Exception):
    """The remote peer broke the protocol. It gets an error message and is disconnected."""

    def __init__(self, name: str, msg: str) -> None:
        super().__init__(f"{name}: {msg}")
        self.name = name
        self.msg = msg


@dataclass
class ConnectionState:
    conn_id: ConnectionId
    outgoing_peer: str | None
    handshake_deadline: float
    hello_received: bool = False
    closing: bool = False


@dataclass
class PendingBlock:
    block: dict[str, Any]
    missing_ids: set[str]
    deadline: float
    sources: list[ConnectionState]

@dataclass
class PendingTransaction:
    transaction: dict[str, Any]
    missing_ids: set[str]
    deadline: float
    sources: list[ConnectionState]


def is_printable_ascii(text: str) -> bool:
    return all(0x20 <= ord(char) <= 0x7E for char in text)


def is_valid_peer_address(peer: object) -> bool:
    """Check a "host:port" string against the rules in the protocol's Peers section."""
    # PeersStorage.is_valid_peer uses str.isdecimal() and the regex \d, which also
    # accept non-ASCII digits such as "١". Valid addresses are pure ASCII.
    return isinstance(peer, str) and peer.isascii() and PeersStorage.is_valid_peer(peer)


def select_peers_to_share(known_peers: list[str], own_address: str | None) -> list[str]:
    """Choose at most 30 peers for a "peers" message. known_peers is oldest first.

    Our own address goes first, followed by the most recently learned peers.
    The one exception: the spec requires every valid peer we learned to appear
    in our replies while we know at most 30, so with exactly 30 known peers we
    send all of them and leave our own address out.
    """
    if own_address is None or len(known_peers) == MAX_PEERS_PER_MESSAGE:
        return known_peers[-MAX_PEERS_PER_MESSAGE:]
    return [own_address, *known_peers[-(MAX_PEERS_PER_MESSAGE - 1):]]


def parse_message(line: bytes) -> dict[str, Any]:
    """Turn one received line into a validated message, or raise ProtocolViolation.

    Incoming JSON does not have to be canonical; any valid JSON is accepted.
    """
    try:
        message = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError) as error:
        # ValueError covers both invalid UTF-8 and invalid JSON.
        raise ProtocolViolation(INVALID_FORMAT, f"Message is not valid JSON: {error}") from None

    if not isinstance(message, dict):
        raise ProtocolViolation(INVALID_FORMAT, "Message is not a JSON object")

    msg_type = message.get("type")
    if not isinstance(msg_type, str):
        raise ProtocolViolation(INVALID_FORMAT, 'Message has no string "type" key')

    if msg_type in _VALIDATORS:
        _VALIDATORS[msg_type](message)
    elif msg_type not in _LATER_TASK_TYPES:
        raise ProtocolViolation(INVALID_FORMAT, f"Unknown message type {_shorten(msg_type)}")
    return message


def _reject_constant(name: str) -> None:
    # json.loads accepts NaN and Infinity by default, but they are not valid JSON.
    raise ValueError(f"{name} is not valid JSON")


def _shorten(value: str, limit: int = 40) -> str:
    """Quote peer-supplied text for an error message without echoing huge strings."""
    return repr(value if len(value) <= limit else value[:limit] + "...")


def _require_exact_keys(message: dict[str, Any], expected: set[str]) -> None:
    keys = set(message)
    problems = []
    if missing := sorted(expected - keys):
        problems.append(f"missing keys {missing}")
    if extra := sorted(keys - expected):
        problems.append(f"unexpected keys [{', '.join(_shorten(key) for key in extra)}]")
    if problems:
        raise ProtocolViolation(INVALID_FORMAT, f'"{message["type"]}" message has {" and ".join(problems)}')


def _validate_hello(message: dict[str, Any]) -> None:
    _require_exact_keys(message, {"type", "version", "agent"})

    version = message["version"]
    if not isinstance(version, str) or not _VERSION_PATTERN.fullmatch(version):
        raise ProtocolViolation(INVALID_FORMAT, 'Version must have the form "0.10.x" with x a single digit')

    agent = message["agent"]
    if not isinstance(agent, str) or len(agent) > MAX_AGENT_LENGTH or not is_printable_ascii(agent):
        raise ProtocolViolation(INVALID_FORMAT, "Agent must be printable ASCII of at most 128 characters")


def _validate_getpeers(message: dict[str, Any]) -> None:
    _require_exact_keys(message, {"type"})


def _validate_peers(message: dict[str, Any]) -> None:
    _require_exact_keys(message, {"type", "peers"})

    peers = message["peers"]
    if not isinstance(peers, list):
        raise ProtocolViolation(INVALID_FORMAT, "peers must be a list")
    if len(peers) > MAX_PEERS_PER_MESSAGE:
        raise ProtocolViolation(INVALID_FORMAT, "peers must not contain more than 30 entries")
    for peer in peers:
        if not is_valid_peer_address(peer):
            shown = _shorten(peer) if isinstance(peer, str) else type(peer).__name__
            raise ProtocolViolation(INVALID_FORMAT, f"Invalid peer address {shown}")


def _validate_object_message(message: dict[str, Any]) -> None:
    _require_exact_keys(message, {"type", "object"})
    if not isinstance(message["object"], dict):
        raise ProtocolViolation(INVALID_FORMAT, "object must be a JSON object")


def _validate_object_id_message(message: dict[str, Any]) -> None:
    _require_exact_keys(message, {"type", "objectid"})
    object_id = message["objectid"]
    if not isinstance(object_id, str) or re.fullmatch(r"[0-9a-f]{64}", object_id) is None:
        raise ProtocolViolation(INVALID_FORMAT, "objectid must be 64 lowercase hex characters")



def _validate_chaintip(message: dict[str, Any]) -> None:
    _require_exact_keys(message, {"type", "blockid"})
    block_id = message["blockid"]

    if (
        not isinstance(block_id, str)
        or re.fullmatch(r"[0-9a-f]{64}", block_id) is None
    ):
        raise ProtocolViolation(
            INVALID_FORMAT,
            "blockid must be 64 lowercase hex characters",
        )



_VALIDATORS: dict[str, Callable[[dict[str, Any]], None]] = {
    "hello": _validate_hello,
    "getpeers": _validate_getpeers,
    "peers": _validate_peers,
    "object": _validate_object_message,
    "ihaveobject": _validate_object_id_message,
    "getobject": _validate_object_id_message,
    "getchaintip": _validate_getpeers,
    "chaintip": _validate_chaintip,
}


class ProtocolHandler:
    """Per-connection protocol state and message handling for Task 1.

    Safe to call from several threads: every entry point holds one lock.
    """

    def __init__(
            self,
            transport: Transport,
            *,
            agent: str,
            advertised_address: str | None = None,
            storage: type[PeersStorage] = PeersStorage,
            clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        agent: name sent in our hello.
        advertised_address: "host:port" where other nodes can reach us, sent
            first in our peers messages. None means we do not advertise ourselves.
        storage: peer storage, already initialised (PeersStorage.init()).
        clock: monotonic time in seconds; replaceable in tests.
        """
        if len(agent) > MAX_AGENT_LENGTH or not is_printable_ascii(agent):
            raise ValueError("agent must be printable ASCII of at most 128 characters")
        if advertised_address is not None and not is_valid_peer_address(advertised_address):
            raise ValueError(f"advertised_address {advertised_address!r} is not a valid public peer address")

        self._transport = transport
        self._agent = agent
        self._advertised_address = advertised_address
        self._storage = storage
        self._object_db: ObjectDB | None = None
        self._validation_engine: ValidationEngine | None = None
        self._clock = clock
        self._validation_timeouts: dict[
            str, tuple[float, Callable[[], None]]
        ] = {}
        self._connections: dict[ConnectionId, ConnectionState] = {}
        self._pending_blocks: dict[str, PendingBlock] = {}
        self._pending_transactions: dict[str, PendingTransaction] = {}
        self._resuming_transactions = False
        self._lock = threading.RLock()

    def on_connection_opened(self, conn_id: ConnectionId, outgoing_peer: str | None = None) -> None:
        with self._lock:
            if conn_id in self._connections:
                raise ValueError(f"Connection {conn_id!r} is already open")

            state = ConnectionState(conn_id, outgoing_peer, self._clock() + HANDSHAKE_TIMEOUT_SECONDS)
            self._connections[conn_id] = state
            # Our hello must come first; getpeers follows immediately, without
            # waiting for the remote hello.
            self._send(state, {"type": "hello", "version": PROTOCOL_VERSION, "agent": self._agent})
            self._send(state, {"type": "getpeers"})
            self._send(state, {"type": "getchaintip"})

    def on_line(self, conn_id: ConnectionId, line: bytes) -> None:
        with self._lock:
            state = self._connections.get(conn_id)
            if state is None or state.closing:
                return
            if (
                    not state.hello_received
                    and self._clock() >= state.handshake_deadline
            ):
                self._reject(
                    state,
                    ProtocolViolation(
                        INVALID_HANDSHAKE,
                        "No hello received within 20 seconds",
                    ),
                )
                return
            if not line.strip():
                return  # tolerate blank lines, e.g. from "\r\n" or "\n\n"

            try:
                message = parse_message(line)
                self._handle(state, message)
            except ProtocolViolation as violation:
                self._reject(state, violation)
            except Exception:
                # A bug or local failure, not the peer's fault: log it, drop
                # this connection only, and keep the peer in storage.
                logger.exception("Internal error while handling a message on %r", conn_id)
                self._close(state)

    def on_connection_closed(self, conn_id: ConnectionId) -> None:
        with self._lock:
            self._connections.pop(conn_id, None)



    def _engine_request_object(self, object_id: str) -> None:
        with self._lock:
            message = {
                "type": "getobject",
                "objectid": object_id,
            }

            for peer in list(self._connections.values()):
                if peer.hello_received and not peer.closing:
                    self._send(peer, message)

    def _engine_broadcast_object(self, object_id: str) -> None:
        with self._lock:
            message = {
                "type": "ihaveobject",
                "objectid": object_id,
            }

            for peer in list(self._connections.values()):
                if peer.hello_received and not peer.closing:
                    self._send(peer, message)

    def _engine_send_error(
            self,
            peer_id: ConnectionId | None,
            object_id: str | None,
            error_name: str,
            message: str,
            close_connection: bool,
    ) -> None:
        with self._lock:
            state = self._connections.get(peer_id)

            if state is None or state.closing:
                return

            if close_connection:
                self._reject(
                    state,
                    ProtocolViolation(error_name, message),
                )
            else:
                self._send(state, {
                    "type": "error",
                    "name": error_name,
                    "msg": message,
                })


    def _schedule_validation_timeout(
            self,
            object_id: str,
            seconds: float,
            callback: Callable[[], None],
    ) -> None:
        with self._lock:
            self._validation_timeouts[object_id] = (
                self._clock() + seconds,
                callback,
            )

    def _cancel_validation_timeout(self, object_id: str) -> None:
        with self._lock:
            self._validation_timeouts.pop(object_id, None)



    def check_timeouts(self) -> None:
        with self._lock:
            now = self._clock()

            for object_id in list(self._validation_timeouts):
                timer = self._validation_timeouts.get(object_id)

                if timer is not None and now >= timer[0]:
                    self._validation_timeouts.pop(object_id)
                    timer[1]()

            expired_connections = [
                state
                for state in self._connections.values()
                if (
                    not state.closing
                    and not state.hello_received
                    and now >= state.handshake_deadline
                )
            ]

            for state in expired_connections:
                self._reject(
                    state,
                    ProtocolViolation(
                        INVALID_HANDSHAKE,
                        "No hello received within 20 seconds",
                    ),
                )

            expired_blocks = [
                block_id
                for block_id, pending in self._pending_blocks.items()
                if now >= pending.deadline
            ]

            for block_id in expired_blocks:
                pending = self._pending_blocks.pop(block_id)

                for source in pending.sources:
                    if not source.closing:
                        self._send(source, {
                            "type": "error",
                            "name": "UNFINDABLE_OBJECT",
                            "msg": (
                                f"Could not obtain all transactions "
                                f"for block {block_id} within 5 seconds"
                            ),
                        })

            expired_transactions = [
                object_id
                for object_id, pending in self._pending_transactions.items()
                if now >= pending.deadline
            ]

            for object_id in expired_transactions:
                pending = self._pending_transactions.pop(object_id)

                for source in pending.sources:
                    if not source.closing:
                        self._send(source, {
                            "type": "error",
                            "name": "UNFINDABLE_OBJECT",
                            "msg": (
                                f"Could not obtain all dependencies "
                                f"for transaction {object_id} within 5 seconds"
                            ),
                        })

    def on_connect_failed(self, peer: str) -> None:
        """Forget a peer we could not reach ("if you discover that a node is offline, you should forget it")."""
        with self._lock:
            self._forget(peer)

    def _handle(self, state: ConnectionState, message: dict[str, Any]) -> None:
        msg_type = message["type"]

        if not state.hello_received:
            if msg_type != "hello":
                raise ProtocolViolation(INVALID_HANDSHAKE, f'Received "{msg_type}" before "hello"')
            state.hello_received = True
            logger.info("Handshake completed with %r (agent %r)", state.conn_id, message["agent"])
            return

        if msg_type == "hello":
            raise ProtocolViolation(INVALID_HANDSHAKE, 'Received a second "hello"')
        if msg_type == "getpeers":
            self._send(state, {"type": "peers", "peers": self._peers_to_share()})
        elif msg_type == "peers":
            self._store_peers(message["peers"])
        elif msg_type == "getchaintip":
            block_id, _ = self._get_validation_engine().get_longest_chain_tip()
            self._send(state, {
                "type": "chaintip",
                "blockid": block_id,
            })
        elif msg_type == "chaintip":
            self._receive_chaintip(state, message["blockid"])
        elif msg_type == "object":
            self._get_validation_engine().submit_object(
                message["object"],
                peer_id=state.conn_id,
            )
        elif msg_type == "ihaveobject":
            object_id = message["objectid"]
            if not self._get_object_db().check_object_contained(object_id):
                self._send(state, ObjectHandler.get_get_object_message(object_id))
        elif msg_type == "getobject":
            object_id = message["objectid"]
            obj = self._get_object_db().get_object_with_id(object_id)
            if obj is None:
                self._send(state, {
                    "type": "error",
                    "name": UNKNOWN_OBJECT,
                    "msg": f"Unknown object {object_id}",
                })
            else:
                self._send(state, ObjectHandler.get_object_message(obj))
        elif msg_type == "error":
            logger.warning("%r reported error %r: %r", state.conn_id, message.get("name"), message.get("msg"))
        else:
            logger.debug("Ignoring %r message from %r (not part of Task 1)", msg_type, state.conn_id)



    def _get_validation_engine(self) -> ValidationEngine:
        if self._validation_engine is None:
            callbacks = EngineCallbacks(
                request_object=self._engine_request_object,
                broadcast_object=self._engine_broadcast_object,
                send_error=self._engine_send_error,
                schedule_timeout=self._schedule_validation_timeout,
                cancel_timeout=self._cancel_validation_timeout,
            )

            self._validation_engine = ValidationEngine(
                callbacks=callbacks,
                db=self._get_object_db(),
            )

        return self._validation_engine


    def _receive_chaintip(
            self,
            state: ConnectionState,
            block_id: str,
    ) -> None:
        known_object = self._get_object_db().get_object_with_id(
            block_id,
            as_dict=True,
        )

        if (
            known_object is not None
            and known_object.get("type") != "block"
        ):
            raise ProtocolViolation(
                INVALID_FORMAT,
                "Chain tip must identify a block",
            )

        if int(block_id, 16) >= int(ValidationEngine.FIXED_TARGET, 16):
            raise ProtocolViolation(
                "INVALID_BLOCK_POW",
                "Chain tip does not satisfy proof of work",
            )

        if known_object is None:
            self._engine_request_object(block_id)


    def _get_object_db(self) -> ObjectDB:
        if self._object_db is None:
            self._object_db = ObjectDB()
        return self._object_db

    def _receive_object(
        self,
        state: ConnectionState,
        transaction: dict[str, Any],
    ) -> None:
        db = self._get_object_db()
        canonical_json = CanonicalJSONHandler.to_canonical_json(transaction)
        object_id = ObjectHandler.to_object_id(canonical_json)

        pending = self._pending_transactions.get(object_id)
        if pending is not None and self._clock() >= pending.deadline:
            self.check_timeouts()
            return

        try:
            validate_transaction(transaction, db)
        except TransactionValidationError as error:
            if error.name != UNKNOWN_OBJECT:
                self._discard_pending_dependents(object_id)
                self._pending_transactions.pop(object_id, None)
                raise ProtocolViolation(error.name, str(error)) from error


            missing_ids = {
                tx_input["outpoint"]["txid"]
                for tx_input in transaction["inputs"]
                if not db.check_object_contained(
                    tx_input["outpoint"]["txid"]
                )
            }

            if pending is None:
                pending = PendingTransaction(
                    transaction=transaction,
                    missing_ids=missing_ids,
                    deadline=self._clock() + 5.0,
                    sources=[state],
                )
                self._pending_transactions[object_id] = pending
            else:
                pending.missing_ids = missing_ids

                if not any(source is state for source in pending.sources):
                    pending.sources.append(state)

            for missing_id in sorted(missing_ids):
                request = ObjectHandler.get_get_object_message(missing_id)

                for peer in self._connections.values():
                    if peer.hello_received and not peer.closing:
                        self._send(peer, request)

            return

        self._pending_transactions.pop(object_id, None)

        if db.store_object(canonical_json):
            announcement = ObjectHandler.get_i_have_object_message(object_id)

            for peer in self._connections.values():
                if peer.hello_received and not peer.closing:
                    self._send(peer, announcement)

        self._resume_pending_blocks(object_id)
        self._resume_pending_transactions()

    def _peers_to_share(self) -> list[str]:
        try:
            stored = self._storage.read_all_peers()
        except OSError:
            logger.exception("Could not read stored peers")
            stored = []
        # Never send an invalid entry: the receiver would consider us faulty.
        known = [
            peer for peer in dict.fromkeys(stored)
            if peer != self._advertised_address and is_valid_peer_address(peer)
        ]
        return select_peers_to_share(known, self._advertised_address)

    def _store_peers(self, peers: list[str]) -> None:
        new_peers = [peer for peer in dict.fromkeys(peers) if peer != self._advertised_address]
        if not self._storage.add_all_to_file(new_peers):
            logger.error("Could not save discovered peers")

    def _forget(self, peer: str) -> None:
        if not self._storage.remove_from_file(peer):
            logger.error("Could not remove peer %s from storage", peer)

    def _reject(self, state: ConnectionState, violation: ProtocolViolation) -> None:
        logger.warning("Disconnecting %r: %s", state.conn_id, violation)
        self._send(state, {"type": "error", "name": violation.name, "msg": violation.msg})
        # Only peers we dialled can be forgotten reliably (see "Edge cases when
        # forgetting nodes" in the protocol description).
        if state.outgoing_peer is not None:
            self._forget(state.outgoing_peer)
        self._close(state)

    def _close(self, state: ConnectionState) -> None:
        if state.closing:
            return
        state.closing = True
        self._transport.close(state.conn_id)

    def _send(self, state: ConnectionState, message: dict[str, Any]) -> None:
        if state.closing:
            return
        line = CanonicalJSONHandler.to_canonical_json(message) + "\n"
        self._transport.send(state.conn_id, line.encode("utf-8"))



    def _discard_pending_dependents(self, object_id: str) -> None:
        failed_ids = [object_id]

        while failed_ids:
            failed_id = failed_ids.pop()

            for pending_objects in (
                self._pending_transactions,
                self._pending_blocks,
            ):
                for pending_id, pending in list(pending_objects.items()):
                    if failed_id not in pending.missing_ids:
                        continue

                    pending_objects.pop(pending_id, None)
                    failed_ids.append(pending_id)

                    for source in pending.sources:
                        if not source.closing:
                            self._send(source, {
                                "type": "error",
                                "name": "INVALID_ANCESTRY",
                                "msg": (
                                    f"Object {pending_id} depends on "
                                    f"invalid object {failed_id}"
                                ),
                            })


    def _resume_pending_transactions(self) -> None:
        if self._resuming_transactions:
            return

        self._resuming_transactions = True

        try:
            db = self._get_object_db()

            while True:
                ready = [
                    (object_id, pending)
                    for object_id, pending in self._pending_transactions.items()
                    if (
                        self._clock() < pending.deadline
                        and all(
                            db.check_object_contained(missing_id)
                            for missing_id in pending.missing_ids
                        )
                    )
                ]

                if not ready:
                    break

                for object_id, pending in ready:
                    self._pending_transactions.pop(object_id, None)

                    try:
                        self._receive_object(
                            pending.sources[0],
                            pending.transaction,
                        )
                    except ProtocolViolation as violation:
                        for source in pending.sources:
                            if not source.closing:
                                self._reject(source, violation)
        finally:
            self._resuming_transactions = False

    def _resume_pending_blocks(self, object_id: str) -> None:
        for block_id, pending in list(self._pending_blocks.items()):
            if object_id not in pending.missing_ids:
                continue

            pending.missing_ids.discard(object_id)

            if pending.missing_ids:
                continue

            if self._clock() >= pending.deadline:
                continue

            try:
                self._receive_block(pending.sources[0], pending.block)
            except ProtocolViolation as violation:
                for source in pending.sources:
                    if not source.closing:
                        self._reject(source, violation)


    # TODO check method pls
    def _receive_block(
        self,
        state: ConnectionState,
        block: dict[str, Any],
    ) -> None:
        db = self._get_object_db()
        canonical_json = CanonicalJSONHandler.to_canonical_json(block)
        block_id = ObjectHandler.to_object_id(canonical_json)
        pending = self._pending_blocks.get(block_id)
        if pending is not None and self._clock() >= pending.deadline:
            self.check_timeouts()
            return

        if db.check_object_contained(block_id):
            return

        try:
            height, utxos = BlockValidator.validate_block(block)

        except MissingTransactions as error:
            pending = self._pending_blocks.get(block_id)

            if pending is None:
                pending = PendingBlock(
                    block=block,
                    missing_ids=set(error.transaction_ids),
                    deadline=self._clock() + 5.0,
                    sources=[state],
                )
                self._pending_blocks[block_id] = pending

                for tx_id in error.transaction_ids:
                    request = ObjectHandler.get_get_object_message(tx_id)

                    for peer in self._connections.values():
                        if peer.hello_received and not peer.closing:
                            self._send(peer, request)
            else:
                pending.missing_ids = set(error.transaction_ids)

                if not any(source is state for source in pending.sources):
                    pending.sources.append(state)

            return

        except BlockValidationError as error:
            self._pending_blocks.pop(block_id, None)

            if error.error_name in {"UNKNOWN_OBJECT", "UNFINDABLE_OBJECT"}:
                self._send(state, {
                    "type": "error",
                    "name": error.error_name,
                    "msg": str(error),
                })
                return

            raise ProtocolViolation(
                error.error_name,
                str(error),
            ) from error

        self._pending_blocks.pop(block_id, None)

        if db.store_validated_block(block, height, utxos):
            announcement = ObjectHandler.get_i_have_object_message(block_id)

            for peer in self._connections.values():
                if peer.hello_received and not peer.closing:
                    self._send(peer, announcement)