"""dao in-kind withdrawal-status / withdrawal-propose / withdrawal-process (processWithdrawal approval)."""
import json
from types import SimpleNamespace

import pytest

from signer_agent import confederation_dao_cli as cli
from signer_agent import onchain_transport
from signer_agent.operations import canonical

POOL = "0x" + "aa" * 20
AUTH = "0x" + "bb" * 20
COORD = "0x" + "cc" * 20
ESCROW = "0x" + "dd" * 20
OP = b"\x11" * 32
KEY = b"\x22" * 32
DKG = b"\x33" * 32
SCRIPT = bytes.fromhex("0014" + "44" * 20)


class World:
    def __init__(self):
        self.counter, self.shares, self.op = 1, 9000 * 10**10, OP
        self.prepared = self.cancelled = self.processed = self.approved = False
        self.can_publish = True
        self.sent = []


def setup(monkeypatch, world, **over):
    pool = SimpleNamespace(address=POOL)

    def read(contract, method, *args):
        assert contract is pool
        return {
            "withdrawalCounter": lambda: world.counter,
            "getWithdrawal": lambda: ("0x" + "55" * 20, POOL, world.shares, 8955 * 10**10, SCRIPT, b"",
                                      world.processed, 1, OP),
            cli.WITHDRAWAL_HELPER: lambda: world.op,
            "frostMultisig": lambda: AUTH,
            "withdrawalEscrow": lambda: ESCROW,
            "withdrawalCancelled": lambda: world.cancelled,
            "withdrawalPrepared": lambda: world.prepared,
        }[method]()

    coordinator = SimpleNamespace(address=COORD, kind="FROSTCoordinator", events=SimpleNamespace(
        SessionCreated=lambda: SimpleNamespace(process_receipt=lambda receipt, errors: [dict(args=dict(sessionId=41))])))
    nodes = {AUTH: SimpleNamespace(address=AUTH, kind="DKGAuthorization"), COORD: coordinator,
             ESCROW: SimpleNamespace(address=ESCROW, kind="BitcoinWithdrawalEscrowV2")}

    def contract(w3, address, kind, at):
        assert nodes[address].kind == kind and at == 100
        return nodes[address]

    def chain_read(contract, at, method, *args):
        return {
            ("DKGAuthorization", "coordinator"): lambda: COORD,
            ("DKGAuthorization", "isOperationApproved"): lambda: world.approved,
            ("DKGAuthorization", "dkgId"): lambda: DKG,
            ("BitcoinWithdrawalEscrowV2", "requestKey"): lambda: KEY,
            ("BitcoinWithdrawalEscrowV2", "getRequest"): lambda: (POOL, 0, "0x0", "0x0", 8955 * 10**10, SCRIPT, b"\0" * 32, 1),
        }[(contract.kind, method)]()

    def transact(client, a, name, method, values, *, suffix=""):
        world.sent.append((name, method, values, suffix))
        return dict(status="VERIFIED", tx_hash="0x01")

    monkeypatch.setattr(cli, "_contract", contract)
    monkeypatch.setattr(cli, "_read", chain_read)
    monkeypatch.setattr(cli, "_add", lambda *a: None)
    monkeypatch.setattr(cli, "_transact", transact)
    monkeypatch.setattr(cli, "_caller", lambda a: "0x" + "66" * 20)
    monkeypatch.setattr(onchain_transport, "board_at", lambda w3, board, block: SimpleNamespace(address=board))
    monkeypatch.setattr(onchain_transport, "can_publish_intent", lambda board, sender, at: world.can_publish)
    client = SimpleNamespace(w3=SimpleNamespace(eth=SimpleNamespace(get_transaction_receipt=lambda h: {})),
                             block=SimpleNamespace(number=100), contracts={"conf_pool": pool}, read=read,
                             stable=lambda: None, config=dict(chain_id="1", contracts={}))
    args = dict(action="withdrawal-status", withdrawal="0", session=None, deadline=None, board="0x" + "77" * 20,
                send=True)
    args.update(over)
    return client, SimpleNamespace(**args)


def test_status_reads_request_and_escrow(monkeypatch):
    world = World()
    result = cli._withdrawal(*setup(monkeypatch, world))
    assert result["status"] == "OK" and result["operation_hash"] == "0x" + OP.hex()
    assert result["request_key"] == "0x" + KEY.hex() and result["escrow_state"] == "1"
    assert result["principal"] == str(8955 * 10**10) and world.sent == []


def test_propose_opens_a_bound_session_and_publishes_the_intent(monkeypatch):
    world = World()
    result = cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-propose", deadline="1800000000"))
    assert result["status"] == "AWAITING_PARTICIPANTS" and result["session"] == "41"
    (n1, m1, v1, s1), (n2, m2, v2, s2) = world.sent
    assert (n1, m1, s1) == ("coordinator", "createSessionFromDKG", "-open") and v1 == [DKG, OP, POOL, 1800000000]
    assert (n2, m2, s2) == ("board", "publishIntent", "-publish") and v2[0] == 41
    intent = json.loads(v2[1])
    assert v2[1] == canonical(intent).encode()
    assert intent == dict(chain_id="1", coordinator=COORD, role="conf_ceremony", target=POOL,
                          operation_hash="0x" + OP.hex(), artifact="ConfederationPoolV2",
                          hash_method="getProcessWithdrawalOperationHash", hash_args=["0"], session="41")


def test_propose_needs_a_deadline_and_publishing_rights(monkeypatch):
    world = World()
    with pytest.raises(ValueError, match="S_WITHDRAWAL_SESSION_DEADLINE_REQUIRED"):
        cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-propose"))
    world.can_publish = False
    with pytest.raises(ValueError, match="ULR_BOARD_OPERATOR_REQUIRED"):
        cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-propose", deadline="1800000000"))
    assert world.sent == []


@pytest.mark.parametrize("field,status", [("approved", "S_WITHDRAWAL_AUTHORIZED"), ("prepared", "S_WITHDRAWAL_PREPARED"),
                                          ("cancelled", "S_WITHDRAWAL_CLOSED"), ("processed", "S_WITHDRAWAL_CLOSED")])
def test_propose_does_nothing_once_authorized_prepared_or_closed(monkeypatch, field, status):
    world = World()
    setattr(world, field, True)
    result = cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-propose", deadline="1800000000"))
    assert result["status"] == status and world.sent == []


def test_process_authorizes_the_session_then_prepares(monkeypatch):
    world = World()
    assert cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-process", session="41"))["status"] == "VERIFIED"
    assert world.sent == [("authorization", "authorizeOperation", [41, OP, POOL], "-auth"),
                          ("conf_pool", "processWithdrawal", [0], "-exec")]


def test_process_of_an_authorized_operation_skips_authorization(monkeypatch):
    world = World()
    world.approved = True
    cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-process"))
    assert world.sent == [("conf_pool", "processWithdrawal", [0], "-exec")]


def test_process_without_session_or_send(monkeypatch):
    world = World()
    with pytest.raises(ValueError, match="S_WITHDRAWAL_SESSION_REQUIRED"):
        cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-process"))
    result = cli._withdrawal(*setup(monkeypatch, world, action="withdrawal-process", session="41", send=False))
    assert result["status"] == "AUTHORIZATION_REQUIRED" and world.sent == []


def test_unknown_or_inconsistent_request_is_rejected(monkeypatch):
    world = World()
    world.counter = 0
    with pytest.raises(ValueError, match="S_WITHDRAWAL_UNKNOWN"):
        cli._withdrawal(*setup(monkeypatch, world))
    world.counter, world.shares = 1, 0
    with pytest.raises(ValueError, match="S_WITHDRAWAL_UNKNOWN"):
        cli._withdrawal(*setup(monkeypatch, world))
    world.shares, world.op = 1, b"\x99" * 32
    with pytest.raises(ValueError, match="OPERATION_PARAMETERS_MISMATCH"):
        cli._withdrawal(*setup(monkeypatch, world))
    with pytest.raises(ValueError, match="S_WITHDRAWAL_ID_REQUIRED"):
        cli._withdrawal(*setup(monkeypatch, World(), withdrawal=None))
