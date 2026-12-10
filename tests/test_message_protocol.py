import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.blockchain.chain import Blockchain
from app.blockchain.message_protocol import (
    DEFINITION_SHA256, FINAL_MESSAGE_HEIGHT, STATEMENT_COMPLETION_HEIGHTS,
    expected_message_through, words_for_height,
)


class MessageProtocolTests(unittest.TestCase):
    def test_fixed_test_schedule(self):
        self.assertEqual(STATEMENT_COMPLETION_HEIGHTS, [20, 26, 32, 39, 45, 51])
        self.assertEqual(words_for_height(20), [":)."])
        self.assertEqual(FINAL_MESSAGE_HEIGHT, 51)
        self.assertTrue(DEFINITION_SHA256)

    def test_blocks_commit_expected_fragments_and_pruning_carries_full_message(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.blockchain.chain.BLOCK_TIME_TARGET", 0.000001
        ):
            chain = Blockchain(Path(directory))
            for _ in range(20):
                block = chain.mine_block("miner-address")
                self.assertIsNotNone(block)
            self.assertEqual(chain.height, 20)
            self.assertEqual(chain.last_block.message_words, words_for_height(20))
            snapshot = chain._read_snapshot()
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["message_text"], expected_message_through(20))
            self.assertEqual(snapshot["message_definition_sha256"], DEFINITION_SHA256)
            restarted = Blockchain(Path(directory))
            self.assertFalse(restarted.recovery_required, restarted.recovery_reason)
            self.assertEqual(restarted.height, 20)
            self.assertEqual(restarted._read_snapshot()["message_text"], expected_message_through(20))


if __name__ == "__main__":
    unittest.main()
