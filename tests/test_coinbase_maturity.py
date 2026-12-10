import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch
import time

from app.blockchain.chain import Blockchain
from app.blockchain.models import Block, Transaction


class _TestWallet:
    @staticmethod
    def verify_transaction(_tx):
        return True


class CoinbaseMaturityTests(unittest.TestCase):
    def test_reward_is_locked_until_five_blocks_and_then_spendable(self):
        fake_wallet_module = types.ModuleType("app.wallet.wallet")
        fake_wallet_module.Wallet = _TestWallet
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            sys.modules, {"app.wallet.wallet": fake_wallet_module}
        ), patch("app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001):
            chain = Blockchain(Path(directory))
            miner = "miner-address"

            for _ in range(4):
                self.assertIsNotNone(chain.mine_block(miner))
            self.assertEqual(chain.height, 4)
            self.assertEqual(chain.get_balance(miner), 200.0)
            self.assertEqual(chain.get_spendable_balance(miner), 0.0)

            too_early = Transaction(
                sender=miner, recipient="recipient-address", amount=1.0,
                public_key="test-public-key", signature="test-signature",
            )
            too_early.compute_txid()
            self.assertFalse(chain.add_transaction(too_early))

            # A peer cannot bypass the mempool rule by placing the same spend
            # directly inside an otherwise valid proof-of-work block.
            coinbase = Transaction(sender="COINBASE", recipient=miner,
                                   amount=chain.current_block_reward(5))
            coinbase.compute_txid()
            parent = chain.last_block
            difficulty = chain.calculate_next_difficulty()
            forged = Block(
                index=5,
                timestamp=max(time.time(), parent.timestamp + 0.001),
                previous_timestamp=parent.timestamp,
                parent_previous_timestamp=parent.previous_timestamp,
                parent_difficulty=parent.difficulty,
                transactions=[coinbase, too_early],
                previous_hash=parent.hash,
                difficulty=difficulty,
                cumulative_work=chain.chain_work() + chain.block_work_for_difficulty(difficulty),
                coinbase_maturity_activation_height=1,
                coinbase_maturity_blocks=5,
            )
            forged.compute_hash()
            while not chain.meets_difficulty(forged.hash, forged.difficulty):
                forged.nonce += 1
                forged.compute_hash()
            self.assertFalse(chain.apply_block(forged))

            self.assertIsNotNone(chain.mine_block(miner))  # block 5
            self.assertEqual(chain.get_balance(miner), 250.0)
            self.assertEqual(chain.immature_coinbase_balance(miner), 200.0)
            self.assertEqual(chain.get_spendable_balance(miner), 50.0)

            now_mature = Transaction(
                sender=miner, recipient="recipient-address", amount=50.0,
                public_key="test-public-key", signature="test-signature",
            )
            now_mature.compute_txid()
            self.assertTrue(chain.add_transaction(now_mature))
            mined = chain.mine_block(miner)  # block 6 includes the transfer
            self.assertIsNotNone(mined)
            self.assertEqual([tx.txid for tx in mined.transactions[1:]], [now_mature.txid])
            self.assertEqual(chain.get_balance("recipient-address"), 50.0)
            self.assertEqual(chain.get_balance(miner), 250.0)
            self.assertEqual(chain.get_spendable_balance(miner), 50.0)

    def test_maturity_survives_checkpoint_compaction_and_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            chain = Blockchain(Path(directory))
            for _ in range(30):
                self.assertIsNotNone(chain.mine_block("miner-address"))
            self.assertEqual(chain.height, 30)
            self.assertLess(len(chain.chain), 31)
            self.assertEqual(chain.immature_coinbase_balance("miner-address"), 200.0)
            self.assertEqual(chain.get_spendable_balance("miner-address"), 1300.0)

            restarted = Blockchain(Path(directory))
            self.assertFalse(restarted.recovery_required, restarted.recovery_reason)
            self.assertEqual(restarted.height, 30)
            self.assertEqual(restarted.immature_coinbase_balance("miner-address"), 200.0)
            self.assertEqual(restarted.get_spendable_balance("miner-address"), 1300.0)


if __name__ == "__main__":
    unittest.main()
