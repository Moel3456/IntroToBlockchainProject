import unittest
from unittest.mock import Mock

from src.validation_engine import ValidationEngine, EngineCallbacks


class TestValidationEngine(unittest.TestCase):

    def setUp(self):
        self.callbacks = EngineCallbacks(
            request_object=Mock(),
            broadcast_object=Mock(),
            send_error=Mock(),
            schedule_timeout=Mock(),
            cancel_timeout=Mock(),
        )

        # init engine without real db
        self.engine = ValidationEngine.__new__(ValidationEngine)
        self.engine.cb = self.callbacks
        self.engine.db = Mock()

        self.engine.invalid_objects = {}
        self.engine.pending_objects = {}
        self.engine.pending_peer_ids = {}
        self.engine.waiting_for = {}
        self.engine.awaiting_arrival = {}
        self.engine.dependents_of = {}

    def test_missing_dependency_starts_timeout_and_requests_object(self):
        self.engine.db.check_object_contained.return_value = False

        self.engine._wait_for_dependencies(
            "object1",
            {"type": "transaction"},
            {"dependency1"},
            "peer1",
        )

        self.assertIn("object1", self.engine.pending_objects)
        self.assertEqual(
            self.engine.awaiting_arrival["object1"],
            {"dependency1"},
        )

        self.callbacks.request_object.assert_called_once_with(
            "dependency1"
        )
        self.callbacks.schedule_timeout.assert_called_once()

    def test_dependency_arrival_cancels_timeout(self):
        self.engine.awaiting_arrival["object1"] = {
            "dependency1"
        }
        self.engine.dependents_of["dependency1"] = {
            "object1"
        }

        self.engine._on_dependency_arrived("dependency1")

        self.assertEqual(
            self.engine.awaiting_arrival["object1"],
            set(),
        )
        self.callbacks.cancel_timeout.assert_called_once_with(
            "object1"
        )

    def test_timeout_rejects_pending_object(self):
        self.engine.pending_objects["object1"] = {
            "type": "transaction"
        }
        self.engine.pending_peer_ids["object1"] = "peer1"
        self.engine.awaiting_arrival["object1"] = {
            "dependency1"
        }

        self.engine._on_timeout("object1")

        self.assertNotIn("object1", self.engine.pending_objects)
        self.assertNotIn("object1", self.engine.invalid_objects)
        self.callbacks.send_error.assert_called_once()
        self.assertEqual(self.callbacks.send_error.call_args.args[2], "UNFINDABLE_OBJECT")
        self.assertIs(self.callbacks.send_error.call_args.args[4], False)

    def test_invalid_dependency_rejects_dependent_object(self):
        self.engine.pending_objects["object1"] = {
            "type": "transaction"
        }
        self.engine.pending_peer_ids["object1"] = "peer1"
        self.engine.waiting_for["object1"] = {"dependency1"}
        self.engine.dependents_of["dependency1"] = {"object1"}

        self.engine._reject_object(
            "dependency1",
            "peer2",
            "INVALID_FORMAT",
            "Invalid dependency",
        )

        self.assertEqual(
            self.engine.invalid_objects["dependency1"],
            "INVALID_FORMAT",
        )
        self.assertEqual(
            self.engine.invalid_objects["object1"],
            "INVALID_ANCESTRY",
        )
        self.assertNotIn("object1", self.engine.pending_objects)

    def test_multiple_dependencies_wait_for_all(self):
        self.engine.db.check_object_contained.return_value = False

        self.engine._wait_for_dependencies(
            "object1",
            {"type": "transaction"},
            {"dependency1", "dependency2"},
            "peer1",
        )

        self.engine._on_dependency_arrived("dependency1")

        self.callbacks.cancel_timeout.assert_not_called()

        self.engine._on_dependency_arrived("dependency2")

        self.callbacks.cancel_timeout.assert_called_once_with(
            "object1"
        )

    def test_object_resumes_after_all_dependencies_validated(self):
        self.engine.db.check_object_contained.return_value = False

        obj = {
            "type": "transaction",
            "height": 0,
            "outputs": [{"pubkey": "a" * 64, "value": 0}],
        }

        self.engine._wait_for_dependencies(
            "object1",
            obj,
            {"dependency1", "dependency2"},
            "peer1",
        )

        self.engine.submit_object = Mock()

        self.engine._on_dependency_received("dependency1")
        self.engine.submit_object.assert_not_called()

        self.engine._on_dependency_received("dependency2")

        self.engine.submit_object.assert_called_once_with(
            obj, "peer1"
        )


if __name__ == "__main__":
    unittest.main()

