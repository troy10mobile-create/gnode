from __future__ import annotations

import hashlib
import json
import math
import os
import time
import threading
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone

from app.blockchain.models import Block, Transaction
from app.config import (
    DATA_DIR, INITIAL_DIFFICULTY, INITIAL_BLOCK_REWARD,
    REWARD_REDUCTION_INTERVAL, REWARD_REDUCTION_FACTOR,
    BLOCK_TIME_TARGET, MIN_DIFFICULTY,
    GENESIS_TIMESTAMP, GENESIS_PREV_HASH, PRUNE_INTERVAL, ARCHIVE_HISTORY,
    MIN_SNAPSHOT_BALANCE,
    COINBASE_MATURITY,
)
from app.blockchain.message_rewards import (
    REWARD_AMOUNT as MESSAGE_REWARD_AMOUNT, event_for_statement, reward_tx,
    reward_ledger_root, expected_statements_for_issuance, derive_reward_material, validate_reward_ledger,
)
from app.blockchain.message_protocol import (
    words_for_height, expected_message_through, message_root as calculate_message_root,
    expected_completion_events, DEFINITION_SHA256, FINAL_MESSAGE_HEIGHT, STATEMENT_RECORDS,
    PRUNE_INTERVAL as MESSAGE_PRUNE_INTERVAL,
)


class Blockchain:
    """Pruned full node with a single replaceable state snapshot.

    A checkpoint commits to the account state AFTER all transactions in that
    checkpoint block. The snapshot itself is stored outside the block and only
    the latest snapshot is retained. Old blocks are not needed for node sync.
    """

    def __init__(self, data_dir: Path = DATA_DIR):
        if PRUNE_INTERVAL != MESSAGE_PRUNE_INTERVAL:
            raise RuntimeError(
                f"PRUNE_INTERVAL={PRUNE_INTERVAL} conflicts with the embedded OGENESIS message "
                f"definition interval {MESSAGE_PRUNE_INTERVAL}. All nodes must use the "
                "same release-time message schedule."
            )
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.chain_file = self.data_dir / "blockchain.json"
        self.snapshot_file = self.data_dir / "latest_snapshot.json"
        self.previous_snapshot_file = self.data_dir / "previous_snapshot.json"
        self.recovery_required = False
        self.recovery_reason = ""
        self.archive_file = self.data_dir / "archive_history.jsonl"
        self.archive_meta_file = self.data_dir / "archive_history.meta.json"
        self._archive_hashes = set()
        self._explorer_archive_cache: Optional[Dict[str, dict]] = None
        self.chain: List[Block] = []
        self.pending_transactions: List[Transaction] = []
        self.message_reward_events: List[dict] = []
        self.balances: Dict[str, float] = {}
        self.archive_enabled = ARCHIVE_HISTORY
        self._chain_lock = threading.RLock()
        self._mining_lock = threading.Lock()
        self._mining_cancel = threading.Event()
        self._load_archive_hashes()
        self._ensure_archive_metadata(load_existing=True)
        self.load()

    # ---------------------------- Persistence ----------------------------
    def load(self):
        """Load state conservatively; never turn a damaged snapshot into zero balances."""
        try:
            if self.chain_file.exists():
                with self.chain_file.open("r", encoding="utf-8") as f:
                    self.chain = [Block(**b) for b in json.load(f)]
                if not self.chain:
                    self.create_genesis_block()
                    return
                if not self.is_valid_chain(self.chain):
                    self._enter_recovery("Stored chain headers or proof-of-work validation failed.")
                    return
                checkpoint = self.latest_checkpoint(self.chain)
                if checkpoint and checkpoint.snapshot_root:
                    snapshot = self._read_snapshot()
                    if snapshot and self._snapshot_matches_block(snapshot, checkpoint):
                        self.balances = self._normalise_balances(snapshot["balances"])
                        self.message_reward_events = list(snapshot.get("message_reward_events", []))
                    else:
                        backup = self._read_previous_snapshot()
                        backup_checkpoint = next((b for b in self.chain if backup and b.index == backup.get("height") and b.hash == backup.get("block_hash") and b.snapshot_root), None)
                        if backup_checkpoint and self._snapshot_matches_block(backup, backup_checkpoint):
                            self.balances = self._normalise_balances(backup["balances"])
                            self.message_reward_events = list(backup.get("message_reward_events", []))
                            backup_pos = next(i for i, b in enumerate(self.chain) if b.index == backup_checkpoint.index)
                            replay_ok = True
                            latest_pos = next(i for i, b in enumerate(self.chain) if b.index == checkpoint.index)
                            for replay_block in self.chain[backup_pos + 1:latest_pos + 1]:
                                replayed = self._validate_block_transactions(replay_block, self.balances, self.chain)
                                if replayed is None:
                                    replay_ok = False
                                    break
                                self.balances = replayed
                                try:
                                    self.message_reward_events = self._message_reward_events_after_block(replay_block, self.chain[:self.chain.index(replay_block)])
                                except Exception:
                                    replay_ok = False
                                    break
                                if replay_block.snapshot_root:
                                    canonical_replayed = self._normalise_balances(self.balances)
                                    if (self.snapshot_root_for(canonical_replayed) != replay_block.snapshot_root
                                            or len(canonical_replayed) != replay_block.snapshot_accounts
                                            or replay_block.message_reward_root != reward_ledger_root(self.message_reward_events)):
                                        replay_ok = False
                                        break
                                    self.balances = canonical_replayed
                            if replay_ok:
                                self._write_snapshot(checkpoint, self._normalise_balances(self.balances))
                            else:
                                self._enter_recovery("Backup snapshot exists, but retained blocks do not replay to the latest checkpoint.")
                                return
                        else:
                            # Full replay is safe only if every block from Genesis to
                            # the checkpoint is present. Otherwise enter peer recovery.
                            pos = next(i for i, b in enumerate(self.chain) if b.index == checkpoint.index)
                            prefix = self.chain[:pos + 1]
                            if prefix and all(b.index == i for i, b in enumerate(prefix)):
                                rebuilt: Dict[str, float] = {}
                                ok = True
                                for block in prefix[1:]:
                                    state = self._validate_block_transactions(block, rebuilt, prefix[:prefix.index(block)])
                                    if state is None:
                                        ok = False
                                        break
                                    rebuilt = state
                                    try:
                                        self.message_reward_events = self._message_reward_events_after_block(block, prefix[:prefix.index(block)])
                                    except Exception:
                                        ok = False
                                        break
                                canonical = self._normalise_balances(rebuilt)
                                if (ok and self.snapshot_root_for(canonical) == checkpoint.snapshot_root
                                        and len(canonical) == checkpoint.snapshot_accounts
                                        and checkpoint.message_reward_root == reward_ledger_root(self.message_reward_events)):
                                    self.balances = canonical
                                    self._write_snapshot(checkpoint, canonical)
                                else:
                                    self._enter_recovery("Checkpoint snapshot is damaged and retained history cannot reconstruct its committed state.")
                                    return
                            else:
                                self._enter_recovery("Both current and backup snapshots are unavailable or invalid; older blocks were pruned, so balances cannot safely be inferred.")
                                return
                    pos = next(i for i, b in enumerate(self.chain) if b.index == checkpoint.index)
                    for block in self.chain[pos + 1:]:
                        state = self._validate_block_transactions(block, self.balances, self.chain)
                        if state is None:
                            self._enter_recovery(f"Retained block #{block.index} failed state validation.")
                            return
                        self.balances = state
                        try:
                            self.message_reward_events = self._message_reward_events_after_block(block, self.chain[:self.chain.index(block)])
                        except Exception:
                            self._enter_recovery(f"Retained block #{block.index} message reward history failed validation.")
                            return
                else:
                    self.recalculate_balances()
                self._compact_to_latest_checkpoint()
            else:
                self.create_genesis_block()
            self._ensure_archive_metadata()
        except Exception as exc:
            self._enter_recovery(f"Local chain/state could not be loaded safely: {exc}")

    def _enter_recovery(self, reason: str):
        self.recovery_required = True
        self.recovery_reason = str(reason)
        self.balances = {}
        # Preserve the damaged files. Keep a valid in-memory Genesis anchor so
        # the HTTP service can remain available for peer-assisted repair.
        try:
            genesis = Block(index=0, timestamp=GENESIS_TIMESTAMP, transactions=[],
                            previous_hash=GENESIS_PREV_HASH, nonce=0, difficulty=INITIAL_DIFFICULTY)
            genesis.compute_hash()
            self.chain = [genesis]
        except Exception:
            self.chain = []
        print(f"[Recovery] Spending/mining disabled: {self.recovery_reason}")

    def _read_previous_snapshot(self) -> Optional[dict]:
        try:
            with self.previous_snapshot_file.open("r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError, TypeError):
            return None

    def save(self):
        tmp = self.chain_file.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump([b.to_dict() for b in self.chain], f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.chain_file)
        self._fsync_directory()

    def _fsync_directory(self):
        try:
            fd = os.open(str(self.data_dir), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except (OSError, AttributeError):
            pass

    def _write_snapshot(self, block: Block, balances: Dict[str, float]):
        canonical_balances = self._normalise_balances(balances)
        data = {
            "format": 1,
            "height": block.index,
            "block_hash": block.hash,
            "snapshot_root": block.snapshot_root,
            # Count exactly the entries represented by snapshot_root. Counting
            # pre-normalized balances caused valid snapshots to be rejected.
            "account_count": len(canonical_balances),
            "balances": canonical_balances,
            "message_text": expected_message_through(block.index),
            "message_root": calculate_message_root(expected_message_through(block.index)),
            "message_definition_sha256": DEFINITION_SHA256,
            "message_reward_events": self.message_reward_events,
        }
        old = self._read_snapshot()
        old_checkpoint = next((b for b in self.chain if old and b.index == old.get("height")
                                and b.hash == old.get("block_hash") and b.snapshot_root), None)
        old_is_valid = bool(old_checkpoint and self._snapshot_matches_block(old, old_checkpoint))
        if old_is_valid and old.get("block_hash") != block.hash:
            backup_tmp = self.previous_snapshot_file.with_suffix(".json.tmp")
            with backup_tmp.open("w", encoding="utf-8") as bf:
                json.dump(old, bf, sort_keys=True, separators=(",", ":"))
                bf.flush()
                os.fsync(bf.fileno())
            backup_tmp.replace(self.previous_snapshot_file)
            self._fsync_directory()
        elif not self.previous_snapshot_file.exists() and old_is_valid:
            self.previous_snapshot_file.write_text(json.dumps(old, sort_keys=True), encoding="utf-8")
        tmp = self.snapshot_file.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, sort_keys=True, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.snapshot_file)
        if not self.previous_snapshot_file.exists():
            backup_tmp = self.previous_snapshot_file.with_suffix(".json.tmp")
            with backup_tmp.open("w", encoding="utf-8") as bf:
                json.dump(data, bf, sort_keys=True, separators=(",", ":"))
                bf.flush()
                os.fsync(bf.fileno())
            backup_tmp.replace(self.previous_snapshot_file)
        self._fsync_directory()

    def _read_snapshot(self) -> Optional[dict]:
        try:
            with self.snapshot_file.open("r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError, TypeError):
            return None

    @staticmethod
    def _normalise_balances(balances: Dict[str, float]) -> Dict[str, float]:
        """Return the canonical snapshot state, retaining balances >= 1 satoshi.

        Amounts are represented to eight decimal places in this prototype. A
        positive balance below one satoshi cannot be usefully represented in a
        pruning snapshot, so it is omitted from the canonical snapshot state.
        Zero, negative, and sub-satoshi dust entries are not serialized.
        """
        result = {}
        for address, value in sorted(balances.items()):
            numeric = float(value)
            if not math.isfinite(numeric) or numeric < -1e-12:
                raise ValueError(f"Invalid negative/non-finite balance for address {address!r}; snapshot aborted")
            rounded = round(numeric, 8)
            if rounded >= MIN_SNAPSHOT_BALANCE:
                result[address] = rounded
        return result

    @staticmethod
    def snapshot_root_for(balances: Dict[str, float]) -> str:
        canonical = json.dumps(Blockchain._normalise_balances(balances), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _snapshot_matches_block(self, snapshot: dict, block: Block) -> bool:
        try:
            balances = self._normalise_balances(snapshot["balances"])
            return (
                int(snapshot["height"]) == block.index
                and snapshot["block_hash"] == block.hash
                and snapshot["snapshot_root"] == block.snapshot_root
                and int(snapshot["account_count"]) == len(balances)
                and self.snapshot_root_for(balances) == block.snapshot_root
                and len(balances) == block.snapshot_accounts
                and snapshot.get("message_text") == expected_message_through(block.index)
                and snapshot.get("message_root") == calculate_message_root(expected_message_through(block.index))
                and snapshot.get("message_definition_sha256") == DEFINITION_SHA256
                and block.message_root == calculate_message_root(expected_message_through(block.index))
                and snapshot.get("message_reward_events", []) is not None
                and validate_reward_ledger(snapshot.get("message_reward_events", []), block.index)
                and block.message_reward_root == reward_ledger_root(snapshot.get("message_reward_events", []))
            )
        except (KeyError, TypeError, ValueError):
            return False

    def create_genesis_block(self):
        genesis = Block(index=0, timestamp=GENESIS_TIMESTAMP, transactions=[],
                        previous_hash=GENESIS_PREV_HASH, nonce=0, difficulty=INITIAL_DIFFICULTY)
        genesis.compute_hash()
        self.chain = [genesis]
        self.balances = {}
        self.save()
        self._archive_block(genesis)
        print(f"[Blockchain] Genesis block created → {genesis.hash[:16]}...")

    # ------------------------------ Archive ------------------------------
    def _ensure_archive_metadata(self, load_existing: bool = False):
        if self.archive_meta_file.exists():
            if load_existing:
                try:
                    meta = json.loads(self.archive_meta_file.read_text(encoding="utf-8"))
                    self.archive_enabled = bool(meta.get("enabled", self.archive_enabled))
                except (OSError, ValueError, TypeError):
                    pass
            return
        meta = {"enabled": self.archive_enabled, "complete_from_genesis": False,
                "first_height": None, "last_height": None,
                "note": "Local archival copy only; never used for node synchronization."}
        self._write_archive_meta(meta)

    def set_archive_enabled(self, enabled: bool) -> dict:
        """Persist the archival-node switch and begin recording available blocks.

        Enabling after pruning cannot restore block bodies that have already
        been deleted. It copies every block still retained locally, then records
        future blocks as they are accepted/mined.
        """
        enabled = bool(enabled)
        self.archive_enabled = enabled
        self._ensure_archive_metadata()
        try:
            meta = json.loads(self.archive_meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            meta = {"enabled": enabled, "complete_from_genesis": False,
                    "first_height": None, "last_height": None}
        meta["enabled"] = enabled
        if enabled:
            meta["note"] = (
                "Local export of blocks available when archival was enabled plus future observed blocks. "
                "Previously pruned history cannot be recovered automatically. Archive is never used for peer sync."
            )
            self._write_archive_meta(meta)
            self._explorer_archive_cache = None
            for block in self.chain:
                self._archive_block(block)
        else:
            meta["note"] = "Archival recording disabled. Existing archive file is preserved."
            self._write_archive_meta(meta)
        return self.archive_status()

    def _write_archive_meta(self, meta: dict):
        tmp = self.archive_meta_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        tmp.replace(self.archive_meta_file)

    def _load_archive_hashes(self):
        if not self.archive_file.exists():
            return
        try:
            with self.archive_file.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        raw = json.loads(line)
                        if raw.get("hash"):
                            self._archive_hashes.add(raw["hash"])
                    except (ValueError, TypeError):
                        continue
        except OSError:
            pass

    def _archive_block(self, block: Block):
        if not self.archive_enabled:
            return
        self._ensure_archive_metadata()
        try:
            meta = json.loads(self.archive_meta_file.read_text(encoding="utf-8"))
        except Exception:
            meta = {"enabled": True, "complete_from_genesis": False, "first_height": None, "last_height": None}
        # Deduplicate by block hash, not height. Competing branches can contain
        # different blocks at the same height; an archive should retain both
        # observed records and let the explorer label their canonicality.
        if block.hash in self._archive_hashes:
            return
        with self.archive_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(block.to_dict(), separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self._archive_hashes.add(block.hash)
        if self._explorer_archive_cache is not None:
            self._explorer_archive_cache[block.hash] = block.to_dict()
        old_first = meta.get("first_height")
        old_last = meta.get("last_height")
        meta["enabled"] = True
        meta["first_height"] = block.index if old_first is None else min(int(old_first), block.index)
        meta["last_height"] = block.index if old_last is None else max(int(old_last), block.index)
        if old_last is None and block.index == 0:
            meta["complete_from_genesis"] = True
        elif old_last is not None and block.index > int(old_last) + 1:
            meta["complete_from_genesis"] = False
        meta["may_contain_orphan_branches"] = True
        meta["note"] = "Local export of observed blocks; may contain competing/orphan branches. Never used for peer sync or consensus."
        self._write_archive_meta(meta)

    def archive_status(self) -> dict:
        self._ensure_archive_metadata()
        try:
            meta = json.loads(self.archive_meta_file.read_text(encoding="utf-8"))
        except Exception:
            meta = {"enabled": self.archive_enabled, "complete_from_genesis": False}
        meta["file_exists"] = self.archive_file.exists()
        meta["file_size_bytes"] = self.archive_file.stat().st_size if self.archive_file.exists() else 0
        return meta

    # --------------------------- Chain properties -------------------------
    @property
    def last_block(self) -> Block:
        return self.chain[-1]

    @property
    def height(self) -> int:
        return self.last_block.index

    def get_balance(self, address: str) -> float:
        return self.balances.get(address, 0.0)

    @staticmethod
    def coinbase_maturity_activation_height(history: Optional[List[Block]] = None) -> Optional[int]:
        for block in (history or []):
            if block.coinbase_maturity_activation_height is not None:
                return int(block.coinbase_maturity_activation_height)
        return None

    def immature_coinbase_balance(self, address: str, spend_height: Optional[int] = None,
                                  history: Optional[List[Block]] = None) -> float:
        """Coinbase funds that cannot yet be spent in the given block height.

        A coinbase created at height k becomes spendable in block k + maturity.
        The compacted chain deliberately retains enough recent block headers and
        transactions to reconstruct these locks without bloating snapshots.
        """
        if spend_height is None:
            spend_height = self.height + 1
        if history is None:
            history = self.chain
        activation_height = self.coinbase_maturity_activation_height(history)
        if activation_height is None:
            return 0.0
        cutoff = int(spend_height) - COINBASE_MATURITY
        locked = 0.0
        for block in history:
            if (block.index <= cutoff or block.index >= spend_height
                    or block.index < activation_height):
                continue
            for tx in block.transactions:
                if tx.sender == "COINBASE" and tx.recipient == address:
                    locked += float(tx.amount)
        return round(locked, 8)

    def get_spendable_balance(self, address: str, spend_height: Optional[int] = None) -> float:
        if spend_height is None:
            spend_height = self.height + 1
        return max(0.0, round(self.get_balance(address) -
                              self.immature_coinbase_balance(address, spend_height), 8))

    def current_block_reward(self, block_index: int = None) -> float:
        if block_index is None:
            block_index = self.height + 1
        era = block_index // REWARD_REDUCTION_INTERVAL
        return round(INITIAL_BLOCK_REWARD * (REWARD_REDUCTION_FACTOR ** era), 8)

    def is_pruning_height(self, height: int) -> bool:
        return height > 0 and height % PRUNE_INTERVAL == 0

    def get_current_difficulty(self) -> float:
        return INITIAL_DIFFICULTY if len(self.chain) < 2 else self.last_block.difficulty

    @staticmethod
    def _difficulty_after_parent(parent: Block, prior: Optional[Block] = None) -> float:
        """Smoothly retarget after EVERY block, using the preceding interval.

        Difficulty uses hexadecimal-zero equivalents but supports fractions.
        A +0.25 change doubles expected work. Retargeting is damped and capped
        at +/-0.25 per block (at most 2x harder/easier), avoiding abrupt 16x
        jumps from the old integer-only scheme.

        previous_timestamp is carried in each block so pruning does not erase
        the interval needed for the next retarget. Genesis's historical date
        is excluded from the first adjustment.
        """
        old = float(parent.difficulty)
        if parent.index <= 1:
            return max(MIN_DIFFICULTY, round(old, 6))

        parent_time = parent.previous_timestamp
        if parent_time is None and prior is not None and prior.index + 1 == parent.index:
            parent_time = prior.timestamp
        if parent_time is None:
            return max(MIN_DIFFICULTY, round(old, 6))

        elapsed = float(parent.timestamp) - float(parent_time)
        if elapsed <= 0:
            adjustment = 0.25
        else:
            with localcontext() as ctx:
                ctx.prec = 50
                ratio = Decimal(str(BLOCK_TIME_TARGET)) / Decimal(str(elapsed))
                raw = ratio.ln() / Decimal(16).ln()
                adjustment = float(raw * Decimal("0.25"))
        adjustment = max(-0.25, min(0.25, adjustment))
        return max(MIN_DIFFICULTY, round(old + adjustment, 6))

    @staticmethod
    def meets_difficulty(block_hash: str, difficulty: float) -> bool:
        """Check proof of work against a precise 256-bit target."""
        try:
            difficulty = float(difficulty)
            if not math.isfinite(difficulty) or difficulty < MIN_DIFFICULTY:
                return False
            with localcontext() as ctx:
                ctx.prec = 100
                scale = Decimal(16) ** Decimal(str(round(difficulty, 6)))
                target = int(Decimal((1 << 256) - 1) / scale)
            return int(block_hash, 16) <= target
        except (ValueError, ArithmeticError):
            return False

    def calculate_next_difficulty(self) -> float:
        prior = self.chain[-2] if len(self.chain) >= 2 else None
        return self._difficulty_after_parent(self.last_block, prior)

    # ---------------------------- State engine ----------------------------
    @staticmethod
    def _apply_transactions(state: Dict[str, float], transactions: List[Transaction]):
        for tx in transactions:
            if tx.sender == "PRUNE":  # legacy compatibility only
                continue
            if tx.sender not in ("COINBASE", "PRUNE"):
                state[tx.sender] = state.get(tx.sender, 0.0) - float(tx.amount)
            state[tx.recipient] = state.get(tx.recipient, 0.0) + float(tx.amount)
        for addr in list(state):
            state[addr] = round(state[addr], 8)
            if abs(state[addr]) <= 1e-12:
                del state[addr]

    def recalculate_balances(self):
        self.balances = {}
        checkpoint = self.latest_checkpoint(self.chain)
        if checkpoint:
            snap = self._read_snapshot()
            if checkpoint.snapshot_root:
                if not snap or not self._snapshot_matches_block(snap, checkpoint):
                    raise RuntimeError(
                        f"Checkpoint #{checkpoint.index} snapshot is missing or invalid; "
                        "refusing to reconstruct balances from incomplete history."
                    )
                self.balances = self._normalise_balances(snap["balances"])
                pos = next(i for i, b in enumerate(self.chain) if b.index == checkpoint.index)
                for block in self.chain[pos + 1:]:
                    state = self._validate_block_transactions(block, self.balances, self.chain)
                    if state is None:
                        raise RuntimeError(f"Block #{block.index} failed transaction/state validation.")
                    self.balances = state
                return
            # Backward compatibility for the previous PRUNE-transaction format.
            for tx in checkpoint.transactions:
                if tx.sender == "PRUNE":
                    self.balances[tx.recipient] = self.balances.get(tx.recipient, 0.0) + tx.amount
            pos = next(i for i, b in enumerate(self.chain) if b.index == checkpoint.index)
            for block in self.chain[pos + 1:]:
                state = self._validate_block_transactions(block, self.balances, self.chain)
                if state is None:
                    raise RuntimeError(f"Legacy retained block #{block.index} failed state validation.")
                self.balances = state
            return
        for block in self.chain[1:]:
            state = self._validate_block_transactions(block, self.balances, self.chain)
            if state is None:
                raise RuntimeError(f"Block #{block.index} failed transaction/state validation.")
            self.balances = state

    @staticmethod
    def latest_checkpoint(chain: List[Block]) -> Optional[Block]:
        for block in reversed(chain):
            if block.snapshot_root or any(tx.sender == "PRUNE" for tx in block.transactions):
                return block
        return None

    @staticmethod
    def _transaction_id_is_valid(tx: Transaction) -> bool:
        supplied = tx.txid
        try:
            expected = Transaction(
                sender=tx.sender, recipient=tx.recipient, amount=tx.amount,
                timestamp=tx.timestamp, signature=tx.signature,
                public_key=tx.public_key,
            ).compute_txid()
            return bool(supplied) and supplied == expected
        except Exception:
            return False

    def _validate_and_apply_regular_transaction(self, state: Dict[str, float], tx: Transaction,
                                                spendable_limits: Optional[Dict[str, float]] = None) -> bool:
        if tx.sender in ("COINBASE", "PRUNE", "MESSAGE_REWARD") or tx.tx_type != "TRANSFER" or not tx.recipient or tx.amount <= 0:
            return False
        from app.wallet.wallet import Wallet
        if not self._transaction_id_is_valid(tx) or not Wallet.verify_transaction(tx):
            return False
        raw_amount = float(tx.amount)
        amount = round(raw_amount, 8)
        if (not math.isfinite(raw_amount) or amount < MIN_SNAPSHOT_BALANCE
                or not math.isclose(raw_amount, amount, rel_tol=0.0, abs_tol=1e-12)
                or (state.get(tx.sender, 0.0) if spendable_limits is None else
                    spendable_limits.get(tx.sender, 0.0)) + 1e-12 < amount):
            return False
        state[tx.sender] = round(state.get(tx.sender, 0.0) - amount, 8)
        state[tx.recipient] = round(state.get(tx.recipient, 0.0) + amount, 8)
        for address in (tx.sender, tx.recipient):
            if abs(state.get(address, 0.0)) <= 1e-12:
                state.pop(address, None)
        return True

    def _message_reward_events_after_block(self, block: Block, history: List[Block], base_events: Optional[List[dict]] = None) -> List[dict]:
        events = list(self.message_reward_events if base_events is None else base_events)
        for tx in block.transactions:
            if tx.sender != "MESSAGE_REWARD":
                continue
            statement = next((r for r in STATEMENT_RECORDS
                              if int(r["statement_id"]) == int(tx.statement_id or 0)), None)
            if statement is None:
                raise ValueError("Unknown message reward statement")
            event = event_for_statement(statement, history)
            if event is None:
                raise ValueError("Message reward source hashes are unavailable")
            record = {k: v for k, v in event.items() if k not in ("private_key", "public_key")}
            record["reward_txid"] = tx.txid
            events = [e for e in events if int(e["statement_id"]) != int(tx.statement_id)] + [record]
        return sorted(events, key=lambda e: int(e["statement_id"]))

    def _validate_block_transactions(self, block: Block, base_state: Dict[str, float],
                                     history: Optional[List[Block]] = None) -> Optional[Dict[str, float]]:
        """Validate the complete block against a temporary state.

        Exactly one correctly-sized coinbase must be first. Ordinary
        transactions are applied sequentially and cannot spend this block's
        coinbase reward.
        """
        if not block.transactions or block.transactions[0].sender != "COINBASE":
            return None
        coinbases = [tx for tx in block.transactions if tx.sender == "COINBASE"]
        if len(coinbases) != 1:
            return None
        coinbase = block.transactions[0]
        expected_reward = self.current_block_reward(block.index)
        if (coinbase.amount != expected_reward or not coinbase.recipient
                or coinbase.signature is not None or coinbase.public_key is not None
                or not self._transaction_id_is_valid(coinbase)):
            return None
        state = dict(base_state)
        if history is None:
            history = self.chain
        # Message rewards are protocol-created issuance, never mempool transfers.
        # Every statement has exactly one issuance block at completion + 10.
        due_statements = expected_statements_for_issuance(block.index)
        supplied_rewards = [tx for tx in block.transactions if tx.sender == "MESSAGE_REWARD"]
        if len(supplied_rewards) != len(due_statements):
            return None
        expected_reward_events = []
        for statement in due_statements:
            event = event_for_statement(statement, history)
            if event is None:
                return None
            expected_tx = reward_tx(event)
            matches = [tx for tx in supplied_rewards if tx.statement_id == statement["statement_id"]]
            if len(matches) != 1:
                return None
            actual = matches[0]
            if actual.to_dict() != expected_tx.to_dict():
                return None
            expected_reward_events.append(event)
        spendable_limits: Dict[str, float] = {}
        cutoff = block.index - COINBASE_MATURITY
        activation_height = (self.coinbase_maturity_activation_height(history)
                             or block.coinbase_maturity_activation_height)
        for prior_block in history:
            if (prior_block.index <= cutoff or prior_block.index >= block.index
                    or activation_height is None or prior_block.index < activation_height):
                continue
            for prior_tx in prior_block.transactions:
                if prior_tx.sender == "COINBASE":
                    spendable_limits[prior_tx.recipient] = round(
                        spendable_limits.get(prior_tx.recipient, 0.0) + float(prior_tx.amount), 8)
        for address, balance in state.items():
            spendable_limits[address] = round(max(0.0, balance - spendable_limits.get(address, 0.0)), 8)
        seen_txids = {coinbase.txid}
        for tx in block.transactions[1:]:
            if not tx.txid or tx.txid in seen_txids:
                return None
            seen_txids.add(tx.txid)
            if tx.sender == "MESSAGE_REWARD":
                continue
            if not self._validate_and_apply_regular_transaction(state, tx, spendable_limits):
                return None
            spendable_limits[tx.sender] = round(spendable_limits.get(tx.sender, 0.0) - float(tx.amount), 8)
            spendable_limits[tx.recipient] = round(spendable_limits.get(tx.recipient, 0.0) + float(tx.amount), 8)
        state[coinbase.recipient] = round(state.get(coinbase.recipient, 0.0) + coinbase.amount, 8)
        for event in expected_reward_events:
            state[event["derived_address"]] = round(state.get(event["derived_address"], 0.0) + MESSAGE_REWARD_AMOUNT, 8)
        return state

    def add_transaction(self, tx: Transaction) -> bool:
        if self.recovery_required:
            return False
        if tx.sender in ("COINBASE", "PRUNE", "MESSAGE_REWARD") or tx.tx_type != "TRANSFER" or tx.amount <= 0 or not tx.recipient:
            return False
        from app.wallet.wallet import Wallet
        if not tx.txid:
            tx.compute_txid()
        if not self._transaction_id_is_valid(tx) or not Wallet.verify_transaction(tx):
            return False
        if any(t.txid == tx.txid for t in self.pending_transactions):
            return False
        # Reserve funds across the whole mempool. Two individually affordable
        # transactions must not collectively overspend the same confirmed coins.
        projected = dict(self.balances)
        spendable_limits = {
            address: self.get_spendable_balance(address, self.height + 1)
            for address in self.balances
        }
        for pending in self.pending_transactions:
            if not self._validate_and_apply_regular_transaction(projected, pending, spendable_limits):
                return False
            spendable_limits[pending.sender] = round(spendable_limits.get(pending.sender, 0.0) - pending.amount, 8)
            spendable_limits[pending.recipient] = round(spendable_limits.get(pending.recipient, 0.0) + pending.amount, 8)
        if not self._validate_and_apply_regular_transaction(projected, tx, spendable_limits):
            return False
        self.pending_transactions.append(tx)
        return True

    def _remove_included_pending(self, transactions: List[Transaction]):
        """Remove only mempool transactions confirmed by this accepted block.

        Transactions not included in the block remain pending. This matters at
        pruning checkpoints, which deliberately do not consume the mempool.
        """
        included_ids = {tx.txid for tx in transactions if tx.txid}
        if included_ids:
            self.pending_transactions = [
                tx for tx in self.pending_transactions if tx.txid not in included_ids
            ]

    # ---------------------------- Mining/pruning --------------------------
    def mine_block(self, miner_address: str) -> Optional[Block]:
        if self.recovery_required:
            return None
        # Only one local miner may build a candidate at a time. Incoming blocks
        # can still be applied while proof-of-work runs; they cancel this attempt.
        if not self._mining_lock.acquire(blocking=False):
            return None
        try:
            return self._mine_block_locked(miner_address)
        finally:
            self._mining_lock.release()

    def _mine_block_locked(self, miner_address: str) -> Optional[Block]:
        self._mining_cancel.clear()
        parent_hash = self.last_block.hash
        parent_height = self.height
        parent_timestamp = self.last_block.timestamp
        next_height = parent_height + 1
        coinbase = Transaction(sender="COINBASE", recipient=miner_address,
                               amount=self.current_block_reward(next_height))
        coinbase.compute_txid()

        # A pruning checkpoint closes the confirmed-state snapshot at this
        # height. It must not pull unconfirmed mempool transactions into that
        # snapshot. Those transactions remain pending for a later normal block.
        is_checkpoint = self.is_pruning_height(next_height)
        transactions = [coinbase]
        due_reward_events = []
        for statement in expected_statements_for_issuance(next_height):
            event = event_for_statement(statement, self.chain)
            if event is None:
                print(f"[Mining] Cannot issue message reward: missing completion or H+5 block for statement {statement['statement_id']}.")
                return None
            due_reward_events.append(event)
            transactions.append(reward_tx(event))
        if not is_checkpoint:
            transactions.extend(self.pending_transactions.copy())

        # Calculate the exact post-block state before committing its root.
        # Validate the candidate's ordinary transactions against a temporary
        # state before committing the coinbase reward. Pending txs are rechecked
        # because the confirmed state may have changed since admission.
        valid_transactions = [coinbase]
        projected = dict(self.balances)
        spendable_limits = {
            address: self.get_spendable_balance(address, next_height)
            for address in self.balances
        }
        for tx in transactions[1:]:
            if tx.sender == "MESSAGE_REWARD":
                valid_transactions.append(tx)
                continue
            if self._validate_and_apply_regular_transaction(projected, tx, spendable_limits):
                valid_transactions.append(tx)
                spendable_limits[tx.sender] = round(spendable_limits.get(tx.sender, 0.0) - tx.amount, 8)
                spendable_limits[tx.recipient] = round(spendable_limits.get(tx.recipient, 0.0) + tx.amount, 8)
        transactions = valid_transactions
        projected[miner_address] = round(projected.get(miner_address, 0.0) + coinbase.amount, 8)
        for event in due_reward_events:
            projected[event["derived_address"]] = round(projected.get(event["derived_address"], 0.0) + MESSAGE_REWARD_AMOUNT, 8)
        resulting_state = projected
        canonical_state = self._normalise_balances(resulting_state)
        snapshot_root = self.snapshot_root_for(canonical_state) if self.is_pruning_height(next_height) else ""
        assigned_message_words = words_for_height(next_height)
        accumulated_message = expected_message_through(next_height)
        committed_message_root = calculate_message_root(accumulated_message) if self.is_pruning_height(next_height) else ""
        prospective_events = list(self.message_reward_events)
        for event in due_reward_events:
            event_record = {k: v for k, v in event.items() if k not in ("private_key", "public_key")}
            event_record["reward_txid"] = next(tx.txid for tx in transactions if tx.sender == "MESSAGE_REWARD" and tx.statement_id == event["statement_id"])
            prospective_events = [e for e in prospective_events if int(e["statement_id"]) != int(event["statement_id"])] + [event_record]
        committed_reward_root = reward_ledger_root(prospective_events) if self.is_pruning_height(next_height) else ""

        next_difficulty = self.calculate_next_difficulty()
        activation_height = (self.coinbase_maturity_activation_height(self.chain)
                             or next_height)
        block = Block(index=next_height, timestamp=datetime.now(timezone.utc).timestamp(),
                      previous_timestamp=parent_timestamp,
                      parent_previous_timestamp=self.last_block.previous_timestamp,
                      parent_difficulty=self.last_block.difficulty,
                      transactions=transactions, previous_hash=parent_hash,
                      difficulty=next_difficulty, snapshot_root=snapshot_root,
                      snapshot_accounts=len(canonical_state) if snapshot_root else 0,
                      cumulative_work=self.chain_work() + self.block_work_for_difficulty(next_difficulty),
                      coinbase_maturity_activation_height=activation_height,
                      coinbase_maturity_blocks=COINBASE_MATURITY,
                      message_words=assigned_message_words, message_root=committed_message_root,
                      message_reward_root=committed_reward_root)
        last_timestamp_refresh = time.monotonic()
        while True:
            if self._mining_cancel.is_set():
                print(f"[Mining] Abandoned stale candidate for height #{next_height}.")
                return None
            # Keep the block timestamp close to when the proof is actually
            # found. The timestamp is part of the hash, so changing it simply
            # starts searching a new header/nonce space; nonce remains valid
            # as a search counter.
            now_mono = time.monotonic()
            if now_mono - last_timestamp_refresh >= 5:
                block.timestamp = max(
                    datetime.now(timezone.utc).timestamp(),
                    block.previous_timestamp + 0.001,
                )
                last_timestamp_refresh = now_mono
            block.compute_hash()
            if self.meets_difficulty(block.hash, block.difficulty):
                break
            block.nonce += 1

        with self._chain_lock:
            # A peer may have advanced the chain between the last nonce check
            # and this commit. Never append a block on an obsolete parent.
            if (self._mining_cancel.is_set() or self.height != parent_height
                    or self.last_block.hash != parent_hash):
                print(f"[Mining] Discarded stale proof for height #{next_height}.")
                return None
            self.chain.append(block)
            self._remove_included_pending(transactions)
            self.message_reward_events = self._message_reward_events_after_block(block, self.chain[:-1])
            self.balances = canonical_state if snapshot_root else resulting_state
            self._archive_block(block)
            # Persist the checkpoint header before replacing snapshot bytes.
            self.save()
            if snapshot_root:
                self._write_snapshot(block, self.balances)
                verified = self._read_snapshot()
                if not verified or not self._snapshot_matches_block(verified, block):
                    self._enter_recovery("New checkpoint snapshot failed read-back verification.")
                    return None
                self._compact_to_latest_checkpoint()
                self.save()
        print(f"[Blockchain] Mined block #{block.index} → {block.hash[:16]}... (nonce={block.nonce})")
        return block

    def _compact_to_latest_checkpoint(self):
        checkpoint = self.latest_checkpoint(self.chain)
        if not checkpoint:
            return
        checkpoints = [b for b in self.chain
                       if b.snapshot_root or any(t.sender == "PRUNE" for t in b.transactions)]
        # Keep the immediately previous committed checkpoint as the recovery
        # base. At the FIRST checkpoint, the just-written snapshot is also
        # copied to previous_snapshot.json, so the node can safely compact to
        # Genesis + that checkpoint + the live tail immediately. The old
        # implementation searched for a checkpoint *before* the previous
        # checkpoint's maturity window; with a 10-block interval and 5-block
        # maturity this condition could never be met until height 30.
        recovery_checkpoint = checkpoints[-2] if len(checkpoints) >= 2 else checkpoint
        # Keep the maturity window immediately before the recovery checkpoint.
        # For the first checkpoint at #10 with 5-block maturity this means
        # Genesis + blocks #7–#10. The first retained non-Genesis block is a
        # compacted anchor: its parent is pruned, but its own PoW and carried
        # parent timing/difficulty context remain checkable. Later checkpoints
        # preserve the same overlap while advancing the recovery base.
        floor = max(1, recovery_checkpoint.index - COINBASE_MATURITY + 2)
        kept = [self.chain[0]] + [b for b in self.chain if b.index >= floor]
        if len(kept) != len(self.chain):
            removed = len(self.chain) - len(kept)
            self.chain = kept
            print(f"[Blockchain] Pruned {removed} historical blocks; retained maturity/recovery overlap from #{floor} and latest checkpoint #{checkpoint.index}.")

    # -------------------------- Validation / sync -------------------------
    @staticmethod
    def block_work_for_difficulty(difficulty: float) -> int:
        with localcontext() as ctx:
            ctx.prec = 100
            return int(Decimal(16) ** Decimal(str(round(float(difficulty), 6))))

    @classmethod
    def block_work(cls, block: Block) -> int:
        return cls.block_work_for_difficulty(block.difficulty)

    def chain_work(self, chain: Optional[List[Block]] = None) -> int:
        selected = chain or self.chain
        if selected and selected[-1].cumulative_work:
            return int(selected[-1].cumulative_work)
        return sum(self.block_work(b) for b in selected if b.index > 0)

    def is_valid_chain(self, chain: List[Block] = None) -> bool:
        chain = chain or self.chain
        if not chain or chain[0].index != 0 or chain[0].previous_hash != GENESIS_PREV_HASH:
            return False
        if chain[0].compute_hash() != chain[0].hash:
            return False
        prev = chain[0]
        last_height = 0
        active_maturity_height: Optional[int] = None
        for position, current in enumerate(chain[1:], start=1):
            if current.index <= last_height:
                return False
            is_checkpoint = bool(current.snapshot_root) or any(tx.sender == "PRUNE" for tx in current.transactions)
            is_compacted_anchor = (position == 1 and prev.index == 0 and current.index > 1
                                   and any(b.snapshot_root for b in chain[position:]))
            marker = current.coinbase_maturity_activation_height
            if marker is None:
                if active_maturity_height is not None:
                    return False
            else:
                marker = int(marker)
                if current.coinbase_maturity_blocks != COINBASE_MATURITY:
                    return False
                if active_maturity_height is None:
                    if marker < 1 or marker > current.index:
                        return False
                    # If the activation block itself is present, it must mark
                    # itself. A later checkpoint may carry the original marker
                    # after that activation block has been pruned.
                    if current.index == prev.index + 1 and marker != current.index:
                        return False
                    if current.index != prev.index + 1 and not (is_checkpoint or is_compacted_anchor):
                        return False
                    active_maturity_height = marker
                elif marker != active_maturity_height:
                    return False
            if current.index == prev.index + 1:
                if current.previous_hash != prev.hash:
                    return False
            elif not (prev.index == 0 and (is_checkpoint or is_compacted_anchor)):
                return False
            if current.parent_difficulty is not None and current.parent_previous_timestamp is not None:
                if current.index == prev.index + 1:
                    if (not math.isclose(float(current.parent_difficulty), float(prev.difficulty), abs_tol=1e-6)
                            or current.parent_previous_timestamp != prev.previous_timestamp):
                        return False
                elif not (is_checkpoint or is_compacted_anchor):
                    return False
                # At a compacted checkpoint/anchor, validate its difficulty
                # using the parent's carried context, even though that parent was pruned.
                elapsed = float(current.previous_timestamp or 0) - float(current.parent_previous_timestamp)
                if is_compacted_anchor and not (
                    current.timestamp > float(current.previous_timestamp or 0)
                    and float(current.previous_timestamp or 0) > float(current.parent_previous_timestamp)
                ):
                    return False
                if current.index > 2:
                    if elapsed <= 0:
                        adjustment = 0.25
                    else:
                        with localcontext() as ctx:
                            ctx.prec = 50
                            ratio = Decimal(str(BLOCK_TIME_TARGET)) / Decimal(str(elapsed))
                            adjustment = float((ratio.ln() / Decimal(16).ln()) * Decimal("0.25"))
                    adjustment = max(-0.25, min(0.25, adjustment))
                    expected = max(MIN_DIFFICULTY, round(float(current.parent_difficulty) + adjustment, 6))
                    if not math.isclose(float(current.difficulty), expected, rel_tol=0.0, abs_tol=1e-6):
                        return False
            if current.index == prev.index + 1 and current.previous_timestamp is not None:
                # New-format blocks carry their parent's timestamp and are
                # checked against the per-block retarget rule. Older blocks
                # without this field remain readable during network upgrade.
                if (current.previous_timestamp != prev.timestamp
                        or current.timestamp <= prev.timestamp
                        or current.timestamp > time.time() + 7200):
                    return False
                prior = chain[position - 2] if position >= 2 else None
                expected_difficulty = self._difficulty_after_parent(prev, prior)
                if not math.isclose(float(current.difficulty), expected_difficulty, rel_tol=0.0, abs_tol=1e-6):
                    return False
            if current.message_words != words_for_height(current.index):
                return False
            expected_message_root = (calculate_message_root(expected_message_through(current.index))
                                     if self.is_pruning_height(current.index) else "")
            if current.message_root != expected_message_root:
                return False
            if current.compute_hash() != current.hash or not self.meets_difficulty(current.hash, current.difficulty):
                return False
            if current.previous_timestamp is not None:
                if not current.cumulative_work:
                    return False
                if current.index == prev.index + 1:
                    parent_work = int(prev.cumulative_work) if prev.cumulative_work else sum(
                        self.block_work(b) for b in chain[:position] if b.index > 0
                    )
                    if current.cumulative_work != parent_work + self.block_work(current):
                        return False
                elif current.cumulative_work < self.block_work(current):
                    # A compact checkpoint's earlier cumulative work cannot be
                    # reconstructed after old headers are deleted. This is a
                    # trust boundary, not proof that its historical total is true.
                    return False
            # A compacted checkpoint must be at the configured interval.
            if current.snapshot_root and not self.is_pruning_height(current.index):
                return False
            if current.snapshot_root and not current.message_reward_root:
                return False
            if not current.snapshot_root and current.message_reward_root:
                return False
            prev, last_height = current, current.index
        if active_maturity_height is not None:
            required_start = max(active_maturity_height,
                                 chain[-1].index - COINBASE_MATURITY + 2)
            retained_heights = {block.index for block in chain}
            if any(height not in retained_heights
                   for height in range(required_start, chain[-1].index + 1)):
                # Without these recent coinbase transactions a node could
                # mistake locked rewards for spendable balance after sync.
                return False
        return True

    def apply_block(self, block: Block) -> bool:
        if self.recovery_required:
            return False
        if block.index != self.height + 1 or block.previous_hash != self.last_block.hash:
            return False
        if block.previous_timestamp is None or block.previous_timestamp != self.last_block.timestamp:
            return False
        active_maturity_height = self.coinbase_maturity_activation_height(self.chain)
        expected_maturity_height = active_maturity_height if active_maturity_height is not None else block.index
        if (block.coinbase_maturity_activation_height != expected_maturity_height
                or block.coinbase_maturity_blocks != COINBASE_MATURITY):
            return False
        if (block.parent_difficulty is None or block.parent_previous_timestamp is None
                or not math.isclose(float(block.parent_difficulty), float(self.last_block.difficulty), abs_tol=1e-6)
                or block.parent_previous_timestamp != self.last_block.previous_timestamp):
            return False
        if block.timestamp <= self.last_block.timestamp or block.timestamp > time.time() + 7200:
            return False
        if not math.isclose(float(block.difficulty), self.calculate_next_difficulty(), rel_tol=0.0, abs_tol=1e-6):
            return False
        if block.message_words != words_for_height(block.index):
            print(f"[Node] Rejected block #{block.index}: predefined message fragment mismatch")
            return False
        expected_message_root = (calculate_message_root(expected_message_through(block.index))
                                 if self.is_pruning_height(block.index) else "")
        if block.message_root != expected_message_root:
            print(f"[Node] Rejected block #{block.index}: message checkpoint commitment mismatch")
            return False
        if block.compute_hash() != block.hash or not self.meets_difficulty(block.hash, block.difficulty):
            return False
        expected_work = self.chain_work() + self.block_work(block)
        if block.cumulative_work != expected_work:
            return False
        state = self._validate_block_transactions(block, self.balances, self.chain)
        if state is None:
            return False
        canonical_state = self._normalise_balances(state)
        try:
            candidate_reward_events = self._message_reward_events_after_block(block, self.chain)
        except (ValueError, TypeError, StopIteration):
            return False
        if self.is_pruning_height(block.index):
            if (not block.snapshot_root
                    or self.snapshot_root_for(canonical_state) != block.snapshot_root
                    or len(canonical_state) != block.snapshot_accounts
                    or block.message_reward_root != reward_ledger_root(candidate_reward_events)):
                print(f"[Node] Rejected checkpoint #{block.index}: state/reward commitment mismatch")
                return False
        elif block.snapshot_root or block.message_reward_root:
            return False
        with self._chain_lock:
            # Re-check the parent under the commit lock.
            if block.index != self.height + 1 or block.previous_hash != self.last_block.hash:
                return False
            self._mining_cancel.set()
            self.chain.append(block)
            self.message_reward_events = candidate_reward_events
            self.balances = canonical_state if block.snapshot_root else state
            self._remove_included_pending(block.transactions)
            self._archive_block(block)
            self.save()
            if block.snapshot_root:
                self._write_snapshot(block, self.balances)
                verified = self._read_snapshot()
                if not verified or not self._snapshot_matches_block(verified, block):
                    self._enter_recovery("Received checkpoint snapshot failed read-back verification.")
                    return False
                self._compact_to_latest_checkpoint()
                self.save()
        return True

    def replace_chain(self, new_chain: List[Block], snapshot: Optional[dict] = None) -> bool:
        if not new_chain:
            return False
        if not self.is_valid_chain(new_chain):
            return False
        local_maturity_activation = self.coinbase_maturity_activation_height(self.chain)
        remote_maturity_activation = self.coinbase_maturity_activation_height(new_chain)
        if local_maturity_activation is not None and remote_maturity_activation is None:
            return False
        remote_work = self.chain_work(new_chain)
        local_work = self.chain_work(self.chain)
        if not self.recovery_required and remote_work <= local_work:
            return False

        checkpoint = self.latest_checkpoint(new_chain)
        new_state: Dict[str, float] = {}
        checkpoint_state: Optional[Dict[str, float]] = None
        if checkpoint and checkpoint.snapshot_root:
            if snapshot is None:
                print("[Sync] Refusing checkpoint: missing state snapshot.")
                return False
            base_checkpoint = next((b for b in new_chain if b.snapshot_root
                                     and b.index == snapshot.get("height")
                                     and b.hash == snapshot.get("block_hash")), None)
            if base_checkpoint is None or not self._snapshot_matches_block(snapshot, base_checkpoint):
                print("[Sync] Refusing checkpoint: snapshot does not match a checkpoint in supplied chain.")
                return False
            new_state = self._normalise_balances(snapshot["balances"])
            new_reward_events = list(snapshot.get("message_reward_events", []))
            pos = next(i for i, b in enumerate(new_chain) if b.index == base_checkpoint.index)
            for block in new_chain[pos + 1:]:
                block_pos = next(i for i, candidate in enumerate(new_chain) if candidate.index == block.index)
                validated_state = self._validate_block_transactions(block, new_state, new_chain[:block_pos])
                if validated_state is None:
                    return False
                new_state = validated_state
                try:
                    new_reward_events = self._message_reward_events_after_block(block, new_chain[:block_pos], new_reward_events)
                except Exception:
                    return False
                if block.snapshot_root:
                    canonical_state = self._normalise_balances(new_state)
                    if (self.snapshot_root_for(canonical_state) != block.snapshot_root
                            or len(canonical_state) != block.snapshot_accounts
                            or block.message_reward_root != reward_ledger_root(new_reward_events)):
                        return False
                    if block.index == checkpoint.index:
                        checkpoint_state = canonical_state
                    new_state = canonical_state
            if base_checkpoint.index == checkpoint.index:
                checkpoint_state = self._normalise_balances(snapshot["balances"])
            if checkpoint_state is None:
                return False
        else:
            # No checkpoint: only replayable chains can be adopted.
            new_reward_events = []
            if new_chain[0].index != 0 or any(b.index != i for i, b in enumerate(new_chain)):
                return False
            for block in new_chain[1:]:
                block_pos = next(i for i, candidate in enumerate(new_chain) if candidate.index == block.index)
                validated_state = self._validate_block_transactions(block, new_state, new_chain[:block_pos])
                if validated_state is None:
                    return False
                new_state = validated_state
                try:
                    new_reward_events = self._message_reward_events_after_block(block, new_chain[:block_pos], new_reward_events)
                except Exception:
                    return False
                if block.snapshot_root:
                    canonical_state = self._normalise_balances(new_state)
                    if (self.snapshot_root_for(canonical_state) != block.snapshot_root
                            or len(canonical_state) != block.snapshot_accounts
                            or block.message_reward_root != reward_ledger_root(new_reward_events)):
                        return False

        if self.archive_enabled:
            self._ensure_archive_metadata()
            try:
                meta = json.loads(self.archive_meta_file.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
            archive_last = meta.get("last_height")
            if checkpoint and checkpoint.index > 0 and (archive_last is None or int(archive_last) < checkpoint.index):
                # A compact peer chain cannot refill archival history this node missed.
                meta["complete_from_genesis"] = False
                meta["archive_gap_reason"] = "Node synchronized from a pruned checkpoint; missing historical blocks are unavailable."
                self._write_archive_meta(meta)
            elif not checkpoint:
                # A peer supplied a replayable full chain: fill any gaps in the local copy.
                start_after = int(archive_last) if archive_last is not None else -1
                for archived_block in new_chain:
                    if archived_block.index > start_after:
                        self._archive_block(archived_block)
        with self._chain_lock:
            if not self.recovery_required and self.chain_work(self.chain) >= remote_work:
                return False
            self._mining_cancel.set()
            self.chain = list(new_chain)
            self.balances = new_state
            self.message_reward_events = new_reward_events
            self.recovery_required = False
            self.recovery_reason = ""
        self._compact_to_latest_checkpoint()
        latest = self.latest_checkpoint(self.chain)
        if latest and latest.snapshot_root and checkpoint_state is not None:
            self._write_snapshot(latest, checkpoint_state)
            verified = self._read_snapshot()
            if not verified or not self._snapshot_matches_block(verified, latest):
                self._enter_recovery("Synchronized checkpoint snapshot failed read-back verification.")
                return False
        self.recalculate_balances()
        self.save()
        print(f"[Blockchain] Synced. Height={self.height}, stored_blocks={len(self.chain)}")
        return True

    def _state_at_checkpoint(self, base_snapshot: dict, chain: List[Block], checkpoint: Block) -> Dict[str, float]:
        # The supplied snapshot corresponds to the latest checkpoint returned by peer.
        return self._normalise_balances(base_snapshot.get("balances", {}))

    def get_snapshot_payload(self) -> Optional[dict]:
        snap = self._read_snapshot()
        checkpoint = self.latest_checkpoint(self.chain)
        if checkpoint and checkpoint.snapshot_root and snap and self._snapshot_matches_block(snap, checkpoint):
            return snap
        return None

    def _transaction_records_from_blocks(self, blocks: List[Block], source: str) -> List[dict]:
        records = []
        active_hashes = {b.index: b.hash for b in self.chain}
        checkpoint = self.latest_checkpoint(self.chain)
        for block in blocks:
            for position, tx in enumerate(block.transactions):
                txid = tx.txid or tx.compute_txid()
                active_hash = active_hashes.get(block.index)
                if active_hash is not None:
                    canonicality = "canonical" if active_hash == block.hash else "not_canonical"
                    confirmations = max(0, self.height - block.index + 1) if active_hash == block.hash else 0
                elif checkpoint and block.index < checkpoint.index:
                    canonicality = "archive_only_unverified_against_current_checkpoint"
                    confirmations = None
                else:
                    canonicality = "historical_archive"
                    confirmations = None
                records.append({
                    **tx.to_dict(),
                    "txid": txid,
                    "block_height": block.index,
                    "block_hash": block.hash,
                    "block_timestamp": block.timestamp,
                    "transaction_index": position,
                    "confirmations": confirmations,
                    "canonicality": canonicality,
                    "source": source,
                })
        return records

    def transaction_history(self, limit: int = 50, offset: int = 0, address: Optional[str] = None) -> dict:
        """Return confirmed transactions from retained blocks and local archive.

        The normal pruned node can show retained history. Older transactions are
        available only when its optional local archive was enabled and complete.
        """
        by_id: Dict[str, dict] = {}
        # Archive first, then overwrite with retained-chain records, which have
        # stronger current-canonicality information.
        if self.archive_file.exists():
            try:
                with self.archive_file.open("r", encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            raw = json.loads(line)
                            block = Block(**raw)
                            for record in self._transaction_records_from_blocks([block], "local_archive"):
                                if address and address not in (record["sender"], record["recipient"]):
                                    continue
                                by_id[record["txid"]] = record
                        except (ValueError, TypeError, KeyError):
                            continue
            except OSError:
                pass
        retained = self._transaction_records_from_blocks(self.chain, "retained_chain")
        for record in retained:
            if address and address not in (record["sender"], record["recipient"]):
                continue
            by_id[record["txid"]] = record
        records = sorted(by_id.values(), key=lambda r: (r["block_height"], r["transaction_index"]), reverse=True)
        total = len(records)
        return {"total": total, "limit": limit, "offset": offset,
                "archive_enabled": self.archive_enabled,
                "transactions": records[offset:offset + limit]}

    def get_transaction(self, txid: str) -> Optional[dict]:
        # Search retained canonical data first.
        for block in reversed(self.chain):
            for record in self._transaction_records_from_blocks([block], "retained_chain"):
                if record["txid"] == txid:
                    return record
        # Then search the optional append-only local archive without loading it
        # all into memory. Archive-only records are explicitly labelled as such.
        if self.archive_file.exists():
            try:
                with self.archive_file.open("r", encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            block = Block(**json.loads(line))
                        except (ValueError, TypeError, KeyError):
                            continue
                        for record in self._transaction_records_from_blocks([block], "local_archive"):
                            if record["txid"] == txid:
                                return record
            except OSError:
                pass
        return None


    def _all_available_blocks(self) -> List[dict]:
        """Merge retained canonical blocks with this node's optional local archive."""
        if self._explorer_archive_cache is None:
            self._explorer_archive_cache = {}
            if self.archive_file.exists():
                try:
                    with self.archive_file.open("r", encoding="utf-8") as stream:
                        for line in stream:
                            try:
                                block = Block(**json.loads(line))
                                self._explorer_archive_cache[block.hash] = block.to_dict()
                            except (ValueError, TypeError, KeyError):
                                continue
                except OSError:
                    pass
        by_hash = dict(self._explorer_archive_cache)
        for block in self.chain:
            by_hash[block.hash] = block.to_dict()
        return sorted(by_hash.values(), key=lambda b: (int(b["index"]), str(b["hash"])))

    def blocks_page(self, limit: int = 25, offset: int = 0, query: Optional[str] = None) -> dict:
        blocks = self._all_available_blocks()
        if query:
            q = query.strip().lower().lstrip("#")
            if q.isdigit():
                blocks = [b for b in blocks if int(b["index"]) == int(q)]
            else:
                blocks = [b for b in blocks if q in str(b.get("hash", "")).lower()]
        total = len(blocks)
        selected = list(reversed(blocks))[offset:offset + limit]
        active = {b.index: b.hash for b in self.chain}
        rows = []
        for b in selected:
            rows.append({"height": b["index"], "hash": b["hash"],
                         "transactions": len(b.get("transactions", [])),
                         "timestamp": b["timestamp"],
                         "canonical": active.get(b["index"]) == b["hash"],
                         "source": "retained_chain" if active.get(b["index"]) == b["hash"] else "local_archive"})
        return {"total": total, "limit": limit, "offset": offset,
                "archive_enabled": self.archive_enabled,
                "archive_status": self.archive_status(), "blocks": rows}

    def get_block(self, identifier: str) -> Optional[dict]:
        key = str(identifier).strip().lower().lstrip("#")
        for block in reversed(self.chain):
            if key == str(block.index) or key == block.hash.lower():
                result = block.to_dict()
                result["source"] = "retained_chain"
                result["canonical"] = True
                result["confirmations"] = self.height - block.index + 1
                return result
        if self.archive_file.exists():
            try:
                with self.archive_file.open("r", encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            block = Block(**json.loads(line))
                        except (ValueError, TypeError, KeyError):
                            continue
                        if key == str(block.index) or key == block.hash.lower():
                            active_hash = next((b.hash for b in self.chain if b.index == block.index), None)
                            return {**block.to_dict(), "source": "local_archive",
                                    "canonical": active_hash == block.hash,
                                    "confirmations": (self.height - block.index + 1 if active_hash == block.hash else None)}
            except OSError:
                pass
        return None

    def address_overview(self, address: str, limit: int = 50, offset: int = 0) -> dict:
        history = self.transaction_history(limit=limit, offset=offset, address=address)
        return {"address": address,
                "balance": self.get_balance(address),
                "spendable_balance": self.get_spendable_balance(address),
                "immature_coinbase_balance": self.immature_coinbase_balance(address),
                "transaction_count": history["total"],
                "transactions": history["transactions"],
                "archive_enabled": history["archive_enabled"]}

    def get_chain_dict(self) -> List[dict]:
        return [b.to_dict() for b in self.chain]
