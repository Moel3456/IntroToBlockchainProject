import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.canonical_json_handler import CanonicalJSONHandler
from src.genesis import GENESIS_BLOCK, GENESIS_BLOCK_ID
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler


class TestAtomicBlockStorage(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_patch = patch.object(
            ObjectDB, "DB_PATH", Path(directory.name) / "objects.db"
        )
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.db = ObjectDB()
        # Storage tests use a distinct block without testing proof of work.
        self.block = {**GENESIS_BLOCK, "previd": GENESIS_BLOCK_ID, "nonce": "1" * 64}
        self.block_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(self.block)
        )

    def test_failed_state_write_rolls_back_block_write(self):
        self.db._execute(
            "CREATE TRIGGER reject_state BEFORE INSERT ON block_states "
            "BEGIN SELECT RAISE(ABORT, 'simulated state write failure'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.store_validated_block(self.block, 1, set())

        self.assertIsNone(self.db.get_object_with_id(self.block_id))
        self.assertIsNone(self.db.get_block_state(self.block_id))
        self.assertEqual(self.db.get_longest_chain_tip(), (GENESIS_BLOCK_ID, 0))

        self.db._execute("DROP TRIGGER reject_state")
        self.assertTrue(self.db.store_validated_block(self.block, 1, set()))
        self.assertEqual(self.db.get_block_state(self.block_id), (1, set()))

    def test_repeat_save_preserves_original_state_after_restart(self):
        utxos = {("a" * 64, 0)}
        self.assertTrue(self.db.store_validated_block(self.block, 1, utxos))
        self.assertFalse(self.db.store_validated_block(self.block, 99, set()))

        reopened = ObjectDB()
        self.assertEqual(reopened.get_object_with_id(self.block_id), self.block)
        self.assertEqual(reopened.get_block_state(self.block_id), (1, utxos))
        self.assertEqual(reopened.get_longest_chain_tip(), (self.block_id, 1))
