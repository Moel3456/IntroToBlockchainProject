"""Run inside a fresh, offline Kerma container using Python stdin."""
import hashlib
import json
import socket
from contextlib import ExitStack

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


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def object_id(obj):
    return hashlib.blake2s(canonical(obj).encode()).hexdigest()


def send(sock, message):
    sock.sendall((canonical(message) + "\n").encode())


def read(reader):
    line = reader.readline()
    assert line, "Node closed the connection unexpectedly"
    message = json.loads(line)
    assert message["type"] != "error", message
    return message


def connect(stack):
    sock = stack.enter_context(socket.create_connection(("127.0.0.1", 18018), timeout=10))
    reader = stack.enter_context(sock.makefile("rb"))
    opening = [read(reader)["type"] for _ in range(3)]
    assert opening == ["hello", "getpeers", "getchaintip"], opening
    send(sock, {"type": "hello", "version": "0.10.0", "agent": "Task4OfflineCheck"})
    return sock, reader


def tip(sock, reader):
    send(sock, {"type": "getchaintip"})
    seen = []
    for _ in range(200):
        message = read(reader)
        seen.append(message)
        if message["type"] == "chaintip":
            return message["blockid"], seen
    raise AssertionError("No chain-tip reply received")


def send_object(sock, name):
    send(sock, {"type": "object", "object": FIXTURES[name]})


with ExitStack() as stack:
    sender, sender_reader = connect(stack)
    observer, observer_reader = connect(stack)
    genesis = "00002fa163c7dab0991544424b9fd302bb1782b185e5a3bbdf12afb758e57dee"
    assert tip(sender, sender_reader)[0] == genesis, "Expected fresh genesis-only storage"
    print("PASS: opening messages and fresh genesis tip", flush=True)

    for name in ("ca", "cb1", "cb2", "sa"):
        send_object(sender, name)
    send_object(sender, "a2")
    current, messages = tip(sender, sender_reader)
    assert current == genesis, "An incomplete block was accepted"
    assert {"type": "getobject", "objectid": object_id(FIXTURES["a1"])} in messages
    send_object(sender, "a1")
    assert tip(sender, sender_reader)[0] == object_id(FIXTURES["a2"])
    print("PASS: child block waits for its parent and then validates", flush=True)

    send(sender, {"type": "chaintip", "blockid": object_id(FIXTURES["b3"])})
    current, messages = tip(sender, sender_reader)
    assert current == object_id(FIXTURES["a2"])
    assert {"type": "getobject", "objectid": object_id(FIXTURES["b3"])} in messages
    for name in ("b3", "b2", "b1"):
        send_object(sender, name)
    assert tip(sender, sender_reader)[0] == object_id(FIXTURES["b3"])
    assert tip(observer, observer_reader)[0] == object_id(FIXTURES["b3"])
    print("PASS: recursive fetching and longest-chain selection", flush=True)

    send(observer, {"type": "getobject", "objectid": object_id(FIXTURES["a2"])})
    for _ in range(200):
        message = read(observer_reader)
        if message["type"] == "object":
            assert message["object"] == FIXTURES["a2"], message
            break
    else:
        raise AssertionError("The shorter branch could not be fetched")
    print("PASS: shorter valid branch remains available", flush=True)

print("PASS: Task 4 offline container checks completed", flush=True)
