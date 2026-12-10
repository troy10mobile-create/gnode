import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.blockchain.chain import Blockchain


class RecoveryTests(unittest.TestCase):
    def test_snapshot_backup_and_peer_recovery(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as damaged_dir, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            source = Blockchain(Path(source_dir))
            for _ in range(30):
                self.assertIsNotNone(source.mine_block("test-miner"))
            self.assertEqual(source.height, 30)
            self.assertTrue(source.is_valid_chain(source.chain))

            # Latest snapshot damaged: the duplicate first checkpoint backup
            # still preserves the committed state.
            (Path(source_dir) / "latest_snapshot.json").write_text("{broken", encoding="utf-8")
            restored = Blockchain(Path(source_dir))
            self.assertFalse(restored.recovery_required)
            self.assertEqual(restored.get_balance("test-miner"), 1500.0)

            # If both snapshots are missing, the node must not invent a zero
            # balance; a peer's valid compacted chain/snapshot can repair it.
            (Path(damaged_dir) / "blockchain.json").write_text(
                (Path(source_dir) / "blockchain.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            damaged = Blockchain(Path(damaged_dir))
            self.assertTrue(damaged.recovery_required)
            self.assertTrue(damaged.replace_chain(source.chain, snapshot=source._read_previous_snapshot()))
            self.assertFalse(damaged.recovery_required)
            self.assertEqual(damaged.get_balance("test-miner"), 1500.0)


if __name__ == "__main__":
    unittest.main()
