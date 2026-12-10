"""Deterministic OGENESIS progressive-message reward protocol.

The private key is intentionally publicly derivable once both committed block
hashes exist. This is a public race/claim mechanism, NOT a secret key scheme.
"""
from __future__ import annotations
import hashlib, json, math
from typing import Optional
from app.blockchain.models import Transaction
from app.blockchain.message_protocol import STATEMENT_RECORDS

REWARD_AMOUNT = 500.0
KEY_DELAY = 5
ISSUANCE_DELAY = 10
DOMAIN = b"OGENESIS-MESSAGE-REWARD-v1|"


# secp256k1 constants; raw public-key serialization matches ecdsa.VerifyingKey.to_string().
_FIELD = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _point_add(a, b):
    if a is None: return b
    if b is None: return a
    x1, y1 = a; x2, y2 = b
    if x1 == x2 and (y1 != y2 or y1 == 0): return None
    if a == b:
        slope = (3 * x1 * x1) * pow(2 * y1, -1, _FIELD) % _FIELD
    else:
        slope = (y2 - y1) * pow((x2 - x1) % _FIELD, -1, _FIELD) % _FIELD
    x3 = (slope * slope - x1 - x2) % _FIELD
    y3 = (slope * (x1 - x3) - y1) % _FIELD
    return x3, y3


def _public_key_bytes(secret: int) -> bytes:
    result = None
    addend = _G
    scalar = secret
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    if result is None:
        raise ValueError("Invalid derived private scalar")
    return result[0].to_bytes(32, "big") + result[1].to_bytes(32, "big")


def _base58(data: bytes) -> str:
    zeros = len(data) - len(data.lstrip(b"\0"))
    number = int.from_bytes(data, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = _ALPHABET[remainder] + encoded
    return "1" * zeros + (encoded or ("" if zeros else "1"))


def _address_from_public_key(public_key: bytes) -> str:
    sha = hashlib.sha256(public_key).digest()
    ripe = hashlib.new("ripemd160", sha).digest()
    versioned = b"\x00" + ripe
    checksum = hashlib.sha256(hashlib.sha256(versioned).digest()).digest()[:4]
    return _base58(versioned + checksum)


def derive_reward_material(completion_hash: str, fifth_hash: str) -> dict:
    if len(completion_hash) != 64 or len(fifth_hash) != 64:
        raise ValueError("Both block hashes must be 32-byte hexadecimal hashes")
    digest = hashlib.sha256(DOMAIN + bytes.fromhex(completion_hash) + bytes.fromhex(fifth_hash)).digest()
    secret = (int.from_bytes(digest, "big") % (_ORDER - 1)) + 1
    public_key = _public_key_bytes(secret)
    return {"private_key": secret.to_bytes(32, "big").hex(),
            "public_key": public_key.hex(),
            "address": _address_from_public_key(public_key)}


def event_for_statement(statement: dict, history: list) -> Optional[dict]:
    h = int(statement["completion_height"])
    h5 = h + KEY_DELAY
    by_height = {int(b.index): b for b in history}
    completion = by_height.get(h)
    fifth = by_height.get(h5)
    if completion is None or fifth is None:
        return None
    material = derive_reward_material(completion.hash, fifth.hash)
    return {"statement_id": int(statement["statement_id"]),
            "completion_height": h, "completion_block_hash": completion.hash,
            "fifth_height": h5, "fifth_block_hash": fifth.hash,
            "fifth_block_timestamp": float(fifth.timestamp),
            "derived_address": material["address"],
            "amount": REWARD_AMOUNT, "key_available_height": h5,
            "issuance_height": h + ISSUANCE_DELAY,
            "private_key": material["private_key"],
            "public_key": material["public_key"]}


def reward_tx(event: dict) -> Transaction:
    tx = Transaction(sender="MESSAGE_REWARD", recipient=event["derived_address"],
                     amount=REWARD_AMOUNT, timestamp=float(event["fifth_block_timestamp"]), public_key=event["public_key"],
                     tx_type="MESSAGE_REWARD", statement_id=event["statement_id"],
                     completion_height=event["completion_height"],
                     completion_block_hash=event["completion_block_hash"],
                     fifth_height=event["fifth_height"],
                     fifth_block_hash=event["fifth_block_hash"])
    tx.compute_txid()
    return tx


def reward_ledger_root(events: list[dict]) -> str:
    clean = []
    for event in sorted(events, key=lambda x: int(x["statement_id"])):
        clean.append({k: event[k] for k in ("statement_id", "completion_height", "completion_block_hash",
                      "fifth_height", "fifth_block_hash", "fifth_block_timestamp", "derived_address", "amount",
                      "key_available_height", "issuance_height", "reward_txid") if k in event})
    raw = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def expected_statements_for_issuance(height: int) -> list[dict]:
    return [r for r in STATEMENT_RECORDS if int(r["completion_height"]) + ISSUANCE_DELAY == int(height)]


def validate_reward_ledger(events: list[dict], checkpoint_height: int) -> bool:
    """Validate the complete deterministic reward-event ledger in a snapshot."""
    try:
        by_id = {int(event["statement_id"]): event for event in events}
        if len(by_id) != len(events):
            return False
        expected_ids = {int(row["statement_id"]) for row in STATEMENT_RECORDS
                        if int(row["completion_height"]) + ISSUANCE_DELAY <= int(checkpoint_height)}
        if set(by_id) != expected_ids:
            return False
        for row in STATEMENT_RECORDS:
            sid = int(row["statement_id"])
            if sid not in by_id:
                continue
            event = by_id[sid]
            h = int(row["completion_height"])
            if (int(event["completion_height"]) != h
                    or int(event["fifth_height"]) != h + KEY_DELAY
                    or int(event["key_available_height"]) != h + KEY_DELAY
                    or int(event["issuance_height"]) != h + ISSUANCE_DELAY
                    or not isinstance(event["fifth_block_timestamp"], (int, float))
                    or not math.isfinite(float(event["fifth_block_timestamp"]))
                    or not isinstance(event["amount"], (int, float))
                    or not math.isfinite(float(event["amount"]))
                    or float(event["amount"]) != REWARD_AMOUNT):
                return False
            material = derive_reward_material(event["completion_block_hash"], event["fifth_block_hash"])
            if event["derived_address"] != material["address"]:
                return False
            expected = reward_tx({**event, **material})
            if event.get("reward_txid") != expected.txid:
                return False
        return True
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
