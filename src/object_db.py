import sqlite3
import json
from pathlib import Path
from typing import Any
from src.genesis import GENESIS_BLOCK, GENESIS_BLOCK_ID

PROJECT_ROOT = Path(__file__).resolve().parents[1]
db_path = PROJECT_ROOT / "data" / "known_objects.db"

from src.object_handler import ObjectHandler
from src.canonical_json_handler import CanonicalJSONHandler


class ObjectDB:
    PROJECT_ROOT = Path(__file__).resolve().parents[1]
    DB_PATH = PROJECT_ROOT / "data" / "known_objects.db"

    def __init__(self):
        self.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_table_exists()
        self.store_validated_block(GENESIS_BLOCK, 0, set())

    def _execute(self, query, params=()):
        connection = sqlite3.connect(self.DB_PATH, timeout=10)

        try:
            cursor = connection.execute(query, params)
            result = cursor.fetchall()
            connection.commit()
            return result
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def ensure_table_exists(self):
        self._execute(
            "CREATE TABLE IF NOT EXISTS known_objects "
            "(obj_id TEXT PRIMARY KEY, "
            "obj_json TEXT NOT NULL, "
            "saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        self._execute(
            "CREATE TABLE IF NOT EXISTS block_states "
            "(block_id TEXT PRIMARY KEY, "
            "height INTEGER NOT NULL, "
            "utxo_json TEXT NOT NULL)"
        )

    def get_block_state(
            self,
            block_id: str,
    ) -> tuple[int, set[tuple[str, int]]] | None:
        rows = self._execute(
            "SELECT height, utxo_json FROM block_states WHERE block_id = ?",
            (block_id,),
        )

        if not rows:
            return None

        height, utxo_json = rows[0]
        utxos = {
            (tx_id, index)
            for tx_id, index in json.loads(utxo_json)
        }
        return height, utxos

    def store_validated_block(
            self,
            block: dict[str, Any],
            height: int,
            utxos: set[tuple[str, int]],
    ) -> bool:
        canonical_json = CanonicalJSONHandler.to_canonical_json(block)
        block_id = ObjectHandler.to_object_id(canonical_json)
        utxo_json = json.dumps(sorted(utxos))
        connection = sqlite3.connect(self.DB_PATH, timeout=10)

        try:
            connection.execute("BEGIN IMMEDIATE")

            connection.execute(
                "INSERT OR IGNORE INTO known_objects "
                "(obj_id, obj_json) VALUES (?, ?)",
                (block_id, canonical_json),
            )

            cursor = connection.execute(
                "INSERT OR IGNORE INTO block_states "
                "(block_id, height, utxo_json) VALUES (?, ?, ?)",
                (block_id, height, utxo_json),
            )

            stored = cursor.rowcount == 1
            connection.commit()
            return stored

        except Exception:
            connection.rollback()
            raise

        finally:
            connection.close()

    def store_object(self, obj: str | dict) -> bool:
        """Store a canonical JSON object if it does not already exist.
        obj: canonical JSON of object or the object (dict) itself
        Returns True if stored, False if already present or invalid."""

        if isinstance(obj, dict):
            obj_json = CanonicalJSONHandler.to_canonical_json(obj)
        elif CanonicalJSONHandler.is_canonical_json(obj):
            obj_json = obj
        else:
            return False

        o_id = ObjectHandler.to_object_id(obj_json)
        if self.check_object_contained(o_id):
            return False
        query = "INSERT INTO known_objects (obj_id, obj_json) VALUES (?,?)"
        self._execute(query, (o_id, obj_json))
        return True

    def check_object_contained(self, obj_id: str) -> bool:
        """Check whether an object ID exists in the database. true if contained"""
        query = "SELECT 1 FROM known_objects WHERE obj_id = ?"
        return bool(self._execute(query, (obj_id,)))

    def get_object_with_id(self, obj_id: str, as_dict: bool = True) -> str | dict[str, Any] | None:
        """Return the stored object as a dict or canonical JSON string."""

        query = "SELECT obj_json FROM known_objects WHERE obj_id = ?"
        result = self._execute(query, (obj_id,))

        if not result:
            return None

        obj_json = result[0][0]

        if as_dict:
            return CanonicalJSONHandler.to_dict(obj_json)[0]

        return obj_json

    def delete_object_with_id(self, obj_id: str) -> None:
        """Delete an object from the database.
        Returns None if deleted or not present"""
        query = "DELETE FROM known_objects WHERE obj_id = ?"
        self._execute(query, (obj_id,))

    def get_block_height(self, block_id: str) -> int | None:
        """Return the height of a block with specified ID."""
        rows = self._execute(
            "SELECT height FROM block_states WHERE block_id = ?",
            (block_id,),
        )
        return rows[0][0] if rows else None

    def get_longest_chain_tip(self) -> tuple[str, int]:
        """Return (tip_block_id, height) of the longest validated chain."""
        rows = self._execute(
            "SELECT block_id, height FROM block_states "
            "ORDER BY height DESC, rowid DESC LIMIT 1"
        )
        if not rows:
            return GENESIS_BLOCK_ID, 0
        return rows[0][0], rows[0][1]
