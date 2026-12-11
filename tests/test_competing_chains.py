import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.canonical_json_handler import CanonicalJSONHandler
from src.object_db import ObjectDB
from src.object_handler import ObjectHandler
from src.protocol import ProtocolHandler

# These blocks have real proofs of work. No mining or PoW mocking is used by tests.
FIXTURES = {'ca': {'type': 'transaction',
        'height': 1,
        'outputs': [{'pubkey': '6e7a1cdd29b0b78fd13af4c5598feff4ef2a97166e3ca6f2e4fbfccd80505bf1',
                     'value': 10}]},
 'cb1': {'type': 'transaction',
         'height': 1,
         'outputs': [{'pubkey': '6e7a1cdd29b0b78fd13af4c5598feff4ef2a97166e3ca6f2e4fbfccd80505bf1',
                      'value': 20}]},
 'cb2': {'type': 'transaction',
         'height': 2,
         'outputs': [{'pubkey': '6e7a1cdd29b0b78fd13af4c5598feff4ef2a97166e3ca6f2e4fbfccd80505bf1',
                      'value': 30}]},
 'sa': {'type': 'transaction',
        'inputs': [{'outpoint': {'txid': '1c41a77d1680eb9df279e51dae350f8fb6a36bd29579be29bba5ff1d8d5809f1',
                                 'index': 0},
                    'sig': '65f4c10f1e51170183c85b5bc1bcf67026c0d607efacf5d1be629caa829015387ea0d72117a207bff33aac787ba433b9b6a12f7b70a591ecd71260c8f89b010d'}],
        'outputs': [{'pubkey': '6e7a1cdd29b0b78fd13af4c5598feff4ef2a97166e3ca6f2e4fbfccd80505bf1',
                     'value': 9}]},
 'a1': {'type': 'block',
        'T': '0000abc000000000000000000000000000000000000000000000000000000000',
        'created': 1671062401,
        'previd': '00002fa163c7dab0991544424b9fd302bb1782b185e5a3bbdf12afb758e57dee',
        'txids': ['1c41a77d1680eb9df279e51dae350f8fb6a36bd29579be29bba5ff1d8d5809f1'],
        'nonce': '000000000000000000000000000000000000000000000000000000000001d3e8',
        'note': 'branch A height 1'},
 'a2': {'type': 'block',
        'T': '0000abc000000000000000000000000000000000000000000000000000000000',
        'created': 1671062402,
        'previd': '0000315ec0c29722a83229e4b08e1549e28149df5846f80fa2fd52d01d91ad2b',
        'txids': ['af7f0e76a6977883f58bbe290dec2aaada6baa0db345eb28bcabd24b7adadaf0'],
        'nonce': '0000000000000000000000000000000000000000000000000000000000001b60',
        'note': 'branch A height 2'},
 'b1': {'type': 'block',
        'T': '0000abc000000000000000000000000000000000000000000000000000000000',
        'created': 1671062401,
        'previd': '00002fa163c7dab0991544424b9fd302bb1782b185e5a3bbdf12afb758e57dee',
        'txids': ['9c2d6a2c0ed5c3fec24645f6c133761987241f0617e77e690f0fd6de9dd12960'],
        'nonce': '0000000000000000000000000000000000000000000000000000000000016b2f',
        'note': 'branch B height 1'},
 'b2': {'type': 'block',
        'T': '0000abc000000000000000000000000000000000000000000000000000000000',
        'created': 1671062402,
        'previd': '0000418fa23802ce25cc47c8101f5f8fea6659152f3dee6dba95d8ef26ea1f0c',
        'txids': ['2430f025b6ef407cb39e49b5118571ba06cc673f54f96188d0c5771de203b1c2'],
        'nonce': '0000000000000000000000000000000000000000000000000000000000008bbc',
        'note': 'branch B height 2'},
 'b3': {'type': 'block',
        'T': '0000abc000000000000000000000000000000000000000000000000000000000',
        'created': 1671062403,
        'previd': '0000ab50dd861ccb79d247cc487a1b658ed7a40b959233cbb83d18a8e523e946',
        'txids': [],
        'nonce': '000000000000000000000000000000000000000000000000000000000000956d',
        'note': 'branch B height 3'},
 'bad': {'type': 'block',
         'T': '0000abc000000000000000000000000000000000000000000000000000000000',
         'created': 1671062402,
         'previd': '0000418fa23802ce25cc47c8101f5f8fea6659152f3dee6dba95d8ef26ea1f0c',
         'txids': ['af7f0e76a6977883f58bbe290dec2aaada6baa0db345eb28bcabd24b7adadaf0'],
         'nonce': '0000000000000000000000000000000000000000000000000000000000013ab9',
         'note': 'invalid cross branch spend'}}


def object_id(obj):
    return ObjectHandler.to_object_id(CanonicalJSONHandler.to_canonical_json(obj))


class TestCompetingChains(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_patch = patch.object(ObjectDB, "DB_PATH", Path(directory.name) / "objects.db")
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.transport = MagicMock()
        self.handler = ProtocolHandler(
            self.transport, agent="TestNode", storage=MagicMock(), clock=lambda: 0.0,
        )
        for peer in ("sender", "observer"):
            self.handler.on_connection_opened(peer)
            self.handler.on_line(
                peer, b'{"type":"hello","version":"0.10.0","agent":"TestPeer"}'
            )
        self.engine = self.handler._get_validation_engine()
        for name in ("ca", "cb1", "cb2", "sa"):
            self.send(name)
        self.transport.reset_mock()

    def send(self, name):
        self.handler.on_line(
            "sender", json.dumps({"type": "object", "object": FIXTURES[name]}).encode()
        )

    def assert_tip(self, name, height):
        self.handler.on_line("observer", b'{"type":"getchaintip"}')
        message = json.loads(self.transport.send.call_args.args[1])
        self.assertEqual(message, {"type": "chaintip", "blockid": object_id(FIXTURES[name])})
        self.assertEqual(self.engine.get_longest_chain_tip(), (object_id(FIXTURES[name]), height))

    def test_out_of_order_branches_select_longest_chain_and_keep_separate_utxos(self):
        self.send("a2")
        self.send("a1")
        self.assert_tip("a2", 2)

        self.handler.on_line(
            "sender", json.dumps({"type": "chaintip", "blockid": object_id(FIXTURES["b3"])}).encode()
        )
        self.send("b3")
        self.send("b2")
        self.send("b1")
        self.assert_tip("b3", 3)

        db = self.engine.db
        self.assertEqual(db.get_block_state(object_id(FIXTURES["a2"])), (2, {(object_id(FIXTURES["sa"]), 0)}))
        branch_b_utxos = {(object_id(FIXTURES["cb1"]), 0), (object_id(FIXTURES["cb2"]), 0)}
        self.assertEqual(db.get_block_state(object_id(FIXTURES["b2"])), (2, branch_b_utxos))
        self.assertEqual(db.get_block_state(object_id(FIXTURES["b3"])), (3, branch_b_utxos))
        self.assertEqual(self.engine.pending_objects, {})
        self.transport.close.assert_not_called()

    def test_later_shorter_branch_is_retained_and_can_be_served(self):
        for name in ("b1", "b2", "b3", "a1", "a2"):
            self.send(name)
        self.assert_tip("b3", 3)
        self.handler.on_line(
            "observer", json.dumps({"type": "getobject", "objectid": object_id(FIXTURES["a2"])}).encode()
        )
        message = json.loads(self.transport.send.call_args.args[1])
        self.assertEqual(message, {"type": "object", "object": FIXTURES["a2"]})
        self.transport.close.assert_not_called()

    def test_output_from_other_branch_cannot_be_spent(self):
        for name in ("a1", "b1", "bad"):
            self.send(name)
        bad_id = object_id(FIXTURES["bad"])
        self.assertEqual(self.engine.invalid_objects[bad_id], "INVALID_TX_OUTPOINT")
        self.assertIsNone(self.engine.db.get_object_with_id(bad_id))
        self.assertIsNone(self.engine.db.get_block_state(bad_id))

    def test_longest_tip_and_branch_states_survive_restart(self):
        for name in ("a1", "a2", "b1", "b2", "b3"):
            self.send(name)
        restarted = ProtocolHandler(MagicMock(), agent="Restarted", storage=MagicMock())
        engine = restarted._get_validation_engine()
        self.assertEqual(engine.get_longest_chain_tip(), (object_id(FIXTURES["b3"]), 3))
        self.assertEqual(engine.db.get_block_state(object_id(FIXTURES["a2"])), self.engine.db.get_block_state(object_id(FIXTURES["a2"])))
        self.assertEqual(engine.db.get_block_state(object_id(FIXTURES["b3"])), self.engine.db.get_block_state(object_id(FIXTURES["b3"])))
