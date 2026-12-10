import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.blockchain.chain import Blockchain


class PruningAndArchiveControlTests(unittest.TestCase):
    def test_first_checkpoint_compacts_at_configured_height_10(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            chain = Blockchain(Path(directory))
            for _ in range(10):
                self.assertIsNotNone(chain.mine_block("miner"))
            self.assertEqual(chain.height, 10)
            self.assertEqual([b.index for b in chain.chain], [0, 7, 8, 9, 10])
            latest = chain._read_snapshot()
            previous = chain._read_previous_snapshot()
            self.assertIsNotNone(latest)
            self.assertIsNotNone(previous)
            self.assertEqual(latest["height"], 10)
            self.assertEqual(previous["height"], 10)
            self.assertFalse(chain.recovery_required)
            restored_at_first_checkpoint = Blockchain(Path(directory))
            self.assertFalse(restored_at_first_checkpoint.recovery_required)
            self.assertEqual(restored_at_first_checkpoint.height, 10)
            self.assertEqual([b.index for b in restored_at_first_checkpoint.chain], [0, 7, 8, 9, 10])

            for _ in range(10):
                self.assertIsNotNone(chain.mine_block("miner"))
            self.assertEqual(chain.height, 20)
            self.assertEqual([b.index for b in chain.chain], [0, *range(7, 21)])
            self.assertTrue(chain.is_valid_chain(chain.chain))

    def test_archival_toggle_persists_and_records_future_blocks(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            chain = Blockchain(Path(directory))
            for _ in range(10):
                self.assertIsNotNone(chain.mine_block("miner"))
            self.assertFalse(chain.archive_enabled)

            status = chain.set_archive_enabled(True)
            self.assertTrue(status["enabled"])
            self.assertTrue(status["file_exists"])
            self.assertFalse(status["complete_from_genesis"])

            self.assertIsNotNone(chain.mine_block("miner"))
            archived_hashes = {
                json.loads(line)["hash"]
                for line in (Path(directory) / "archive_history.jsonl").read_text().splitlines()
            }
            self.assertIn(chain.last_block.hash, archived_hashes)

            restored = Blockchain(Path(directory))
            self.assertTrue(restored.archive_enabled)
            self.assertTrue(restored.archive_status()["enabled"])

    def test_archival_can_be_disabled_without_deleting_existing_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            chain = Blockchain(Path(directory))
            enabled = chain.set_archive_enabled(True)
            self.assertTrue(enabled["enabled"])
            archive_path = Path(directory) / "archive_history.jsonl"
            before = archive_path.read_bytes()
            disabled = chain.set_archive_enabled(False)
            self.assertFalse(disabled["enabled"])
            self.assertEqual(archive_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
