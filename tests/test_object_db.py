import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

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
