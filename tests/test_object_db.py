import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from src.genesis import GENESIS_BLOCK, GENESIS_BLOCK_ID
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler

from src.canonical_json_handler import CanonicalJSONHandler


class TestObjectHandler(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        db_path = Path(temp_dir) / "data" / "known_objects.db"
        self.enterContext(patch.object(ObjectDB, "DB_PATH", db_path))
        self.db = ObjectDB()

    def test_init(self):
        # Check database file exists
        self.assertTrue(self.db.DB_PATH.exists())

        # Check table exists
        result = self.db._execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = ?",
            ("known_objects",)
        )

        self.assertEqual(len(result), 1)

    def test_check_object_contained(self):
        obj_json = {"test": "test"}
        obj_id = ObjectHandler.to_object_id(CanonicalJSONHandler.to_canonical_json(obj_json))

        contained = self.db.check_object_contained(obj_id)
        self.assertFalse(contained)

        success = self.db.store_object(obj_json)
        self.assertTrue(success)

        contained = self.db.check_object_contained(obj_id)
        self.assertTrue(contained)

    def test_store_object(self):
        obj_json = '{"test":"test"}'

        self.assertTrue(self.db.store_object(obj_json))
        self.assertFalse(self.db.store_object(obj_json))

    def test_store_object_from_dict(self):
        obj = {"test": "test"}

        self.assertTrue(self.db.store_object(obj))

        obj_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(obj)
        )
        self.assertEqual(
            CanonicalJSONHandler.to_canonical_json(obj),
            self.db.get_object_with_id(obj_id, False)
        )

    def test_store_duplicate_dict(self):
        obj = {"test": "test"}

        self.assertTrue(self.db.store_object(obj))
        self.assertFalse(self.db.store_object(obj))

    def test_store_invalid_json(self):
        invalid_json = '{"test":'

        self.assertFalse(self.db.store_object(invalid_json))

    def test_store_non_string_non_dict(self):
        self.assertFalse(self.db.store_object(None))
        self.assertFalse(self.db.store_object(123))
        self.assertFalse(self.db.store_object(["test"]))

    def test_get_object_with_id(self):
        expected = '{"test":"test"}'
        obj_id = ObjectHandler.to_object_id(expected)

        self.db.store_object(expected)
        actual = self.db.get_object_with_id(obj_id, False)
        self.assertEqual(expected, actual)

    def test_get_object_with_id_fail(self):
        obj_id = ObjectHandler.to_object_id('{"test":"test"}')

        actual = self.db.get_object_with_id(obj_id)
        self.assertEqual(actual, None)

    def test_delete_object_with_id(self):
        obj_json = '{"test":"test"}'
        obj_id = ObjectHandler.to_object_id(obj_json)

        self.assertIsNone(self.db.delete_object_with_id(obj_id))

        self.db.store_object(obj_json)
        self.assertIsNone(self.db.delete_object_with_id(obj_id))

        self.assertIsNone(self.db.get_object_with_id(obj_id, False))

    def test_get_block_height(self):
        self.assertEqual(self.db.get_block_height(GENESIS_BLOCK_ID), 0)
        self.assertIsNone(self.db.get_block_height("0" * 64))

        block_1 = {**GENESIS_BLOCK, "previd": GENESIS_BLOCK_ID}
        block_1_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(block_1)
        )
        self.db.store_validated_block(block_1, 1, set())
        self.assertEqual(self.db.get_block_height(block_1_id), 1)

    def test_get_longest_chain_tip(self):
        tip_id, tip_height = self.db.get_longest_chain_tip()
        self.assertEqual((tip_id, tip_height), (GENESIS_BLOCK_ID, 0))

        block_1 = {**GENESIS_BLOCK, "previd": GENESIS_BLOCK_ID}
        block_1_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(block_1)
        )
        self.db.store_validated_block(block_1, 1, set())

        block_2 = {**GENESIS_BLOCK, "previd": block_1_id}
        block_2_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(block_2)
        )
        self.db.store_validated_block(block_2, 2, set())

        self.assertEqual(self.db.get_longest_chain_tip(), (block_2_id, 2))

    def test_store_validated_block_returns_true_on_first_insert(self) -> None:
        block_1 = {
            **GENESIS_BLOCK,
            "previd": GENESIS_BLOCK_ID,
            "created": GENESIS_BLOCK["created"] + 100,
            "nonce": "0" * 63 + "1",
        }
        block_1_id = ObjectHandler.to_object_id(
            CanonicalJSONHandler.to_canonical_json(block_1)
        )
        utxos = {("tx_1", 0)}

        result = self.db.store_validated_block(block_1, height=1, utxos=utxos)

        self.assertTrue(result)
        self.assertEqual(self.db.get_block_height(block_1_id), 1)
        self.assertEqual(self.db.get_block_state(block_1_id), (1, utxos))

    def test_store_validated_block_returns_false_on_duplicate(self) -> None:
        block_1 = {
            **GENESIS_BLOCK,
            "previd": GENESIS_BLOCK_ID,
            "created": GENESIS_BLOCK["created"] + 100,
            "nonce": "0" * 63 + "1",
        }
        utxos = {("tx_1", 0)}

        first_result = self.db.store_validated_block(block_1, height=1, utxos=utxos)
        second_result = self.db.store_validated_block(block_1, height=1, utxos=utxos)

        self.assertTrue(first_result)
        self.assertFalse(second_result)
