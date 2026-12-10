import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.blockchain.chain import Blockchain
from app.blockchain.message_protocol import STATEMENT_RECORDS
from app.blockchain.message_rewards import (
    derive_reward_material, event_for_statement, reward_ledger_root,
)


class MessageRewardTests(unittest.TestCase):
    def test_derivation_is_deterministic_and_valid(self):
        first = derive_reward_material("01" * 32, "02" * 32)
        second = derive_reward_material("01" * 32, "02" * 32)
        self.assertEqual(first, second)
        self.assertEqual(len(first["private_key"]), 64)
        self.assertEqual(len(first["public_key"]), 128)
        self.assertTrue(first["address"])
        self.assertNotEqual(first["address"], derive_reward_material("02" * 32, "01" * 32)["address"])

    def test_full_reward_issuance_pruning_restart_and_explorer(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            chain = Blockchain(Path(directory))
            for _ in range(24):
                self.assertIsNotNone(chain.mine_block("test-miner"))
            self.assertIsNone(event_for_statement(STATEMENT_RECORDS[0], chain.chain))
            self.assertIsNotNone(chain.mine_block("test-miner"))  # H+5: key can now be calculated
            self.assertIsNotNone(event_for_statement(STATEMENT_RECORDS[0], chain.chain))
            for _ in range(36):
                self.assertIsNotNone(chain.mine_block("test-miner"))

            self.assertEqual(chain.height, 61)
            self.assertEqual(len(chain.message_reward_events), 6)
            self.assertEqual(sum(chain.get_balance(e["derived_address"]) for e in chain.message_reward_events), 3000.0)
            self.assertEqual(
                [(e["completion_height"], e["issuance_height"]) for e in chain.message_reward_events],
                [(20, 30), (26, 36), (32, 42), (39, 49), (45, 55), (51, 61)],
            )
            self.assertTrue(chain.is_valid_chain(chain.chain))
            checkpoint = next(b for b in reversed(chain.chain) if b.snapshot_root)
            self.assertEqual(checkpoint.message_reward_root, reward_ledger_root(chain.message_reward_events[:5]))

            restored = Blockchain(Path(directory))
            self.assertFalse(restored.recovery_required)
            self.assertEqual(len(restored.message_reward_events), 6)
            self.assertEqual(sum(restored.get_balance(e["derived_address"]) for e in restored.message_reward_events), 3000.0)
            block_data = restored.get_block("61")
            self.assertIsNotNone(block_data)
            self.assertTrue(any(tx["sender"] == "MESSAGE_REWARD" for tx in block_data["transactions"]))
            self.assertGreaterEqual(restored.blocks_page(limit=10)["total"], 10)
            address_data = restored.address_overview(restored.message_reward_events[-1]["derived_address"])
            self.assertEqual(address_data["balance"], 500.0)
            self.assertEqual(address_data["transaction_count"], 1)

    def test_peer_accepts_consensus_message_reward_block(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as peer_dir, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            source = Blockchain(Path(source_dir))
            for _ in range(29):
                self.assertIsNotNone(source.mine_block("test-miner"))
            for filename in ("blockchain.json", "latest_snapshot.json", "previous_snapshot.json"):
                shutil.copy2(Path(source_dir) / filename, Path(peer_dir) / filename)
            peer = Blockchain(Path(peer_dir))
            self.assertEqual(peer.height, 29)
            reward_block = source.mine_block("test-miner")
            self.assertEqual(reward_block.index, 30)
            self.assertEqual(sum(tx.sender == "MESSAGE_REWARD" for tx in reward_block.transactions), 1)
            self.assertTrue(peer.apply_block(reward_block))
            self.assertEqual(len(peer.message_reward_events), 1)
            self.assertEqual(peer.get_balance(peer.message_reward_events[0]["derived_address"]), 500.0)


    def test_reorganization_replaces_reward_when_source_hashes_change(self):
        with tempfile.TemporaryDirectory() as branch_a_dir, tempfile.TemporaryDirectory() as branch_b_dir, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            branch_a = Blockchain(Path(branch_a_dir))
            for _ in range(20):
                self.assertIsNotNone(branch_a.mine_block("miner-a"))
            for filename in ("blockchain.json", "latest_snapshot.json", "previous_snapshot.json"):
                shutil.copy2(Path(branch_a_dir) / filename, Path(branch_b_dir) / filename)
            branch_b = Blockchain(Path(branch_b_dir))
            for _ in range(10):
                self.assertIsNotNone(branch_a.mine_block("miner-a"))
            for _ in range(11):
                self.assertIsNotNone(branch_b.mine_block("miner-b"))

            old_address = branch_a.message_reward_events[0]["derived_address"]
            new_address = branch_b.message_reward_events[0]["derived_address"]
            self.assertNotEqual(old_address, new_address)
            self.assertTrue(branch_a.replace_chain(branch_b.chain, branch_b.get_snapshot_payload()))
            self.assertEqual(branch_a.height, 31)
            self.assertEqual(branch_a.get_balance(old_address), 0.0)
            self.assertEqual(branch_a.get_balance(new_address), 500.0)
            self.assertEqual(branch_a.message_reward_events[0]["derived_address"], new_address)


if __name__ == "__main__":
    unittest.main()
