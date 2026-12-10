"""Fixed, release-time OGENESIS message definition for the current TEST network.

This module is consensus-adjacent protocol data, not a node-side scheduler.
Every official node loads this same immutable definition and verifies block
fragments against it. There is no node-side or maintainer-side message generator.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path

NETWORK = "OGENESIS-TEST"
PRUNE_INTERVAL = 10
FIRST_STATEMENT_PRUNE = 2
FIRST_STATEMENT_HEIGHT = FIRST_STATEMENT_PRUNE * PRUNE_INTERVAL
FINAL_MESSAGE_HEIGHT = 51

STATEMENTS = [
    "Hi there everyone :).",
    "Welcome to OGENESIS, the new crypto.",
    "Full name is OGENESIS if you're asking btw.",
    "Oh and I'm who cares bruh :).",
    "Alright, see you all in the future.",
    "End message.",
]


def _milestones():
    n = len(STATEMENTS)
    distance = FINAL_MESSAGE_HEIGHT - FIRST_STATEMENT_HEIGHT
    return [FIRST_STATEMENT_HEIGHT + (i * distance + (n - 1) // 2) // (n - 1)
            for i in range(n)]


def _spread(tokens, start, end):
    span = end - start + 1
    result = {}
    if len(tokens) == 1:
        return {end: [tokens[0]]}
    for i, token in enumerate(tokens):
        offset = (i * (span - 1) + (len(tokens) - 1) // 2) // (len(tokens) - 1)
        height = start + offset
        result.setdefault(height, []).append(token)
    return result


STATEMENT_COMPLETION_HEIGHTS = _milestones()
BLOCK_WORDS = {}
STATEMENT_RECORDS = []
_previous = 0
for _idx, (_statement, _completion) in enumerate(zip(STATEMENTS, STATEMENT_COMPLETION_HEIGHTS), 1):
    _tokens = _statement.split()
    _placements = _spread(_tokens, _previous + 1, _completion)
    for _height, _words in _placements.items():
        BLOCK_WORDS.setdefault(_height, []).extend(_words)
    STATEMENT_RECORDS.append({
        "statement_id": _idx,
        "text": _statement,
        "start_height": _previous + 1,
        "completion_height": _completion,
        "completion_prune_sequence": (_completion // PRUNE_INTERVAL
                                       if _completion % PRUNE_INTERVAL == 0 else None),
        "tokens": _tokens,
    })
    _previous = _completion

FULL_MESSAGE = " ".join(STATEMENTS)
DEFINITION = {
    "format": "ogenesis-progressive-message-v1",
    "network": NETWORK,
    "prune_interval": PRUNE_INTERVAL,
    "first_statement_prune_sequence": FIRST_STATEMENT_PRUNE,
    "first_statement_completion_height": FIRST_STATEMENT_HEIGHT,
    "final_message_completion_height": FINAL_MESSAGE_HEIGHT,
    "statement_count": len(STATEMENTS),
    "statements": STATEMENT_RECORDS,
    "block_assignments": [
        {"height": h, "words": BLOCK_WORDS.get(h, [])}
        for h in range(1, FINAL_MESSAGE_HEIGHT + 1)
    ],
    "post_final_message_rule": "no_new_message_fragments",
    "pruning_payload_rule": "each_pruning_block_contains_full_accumulated_readable_message",
}
DEFINITION_BYTES = json.dumps(DEFINITION, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")).encode("utf-8")
DEFINITION_SHA256 = hashlib.sha256(DEFINITION_BYTES).hexdigest()


def words_for_height(height: int) -> list[str]:
    return list(BLOCK_WORDS.get(int(height), []))


def expected_message_through(height: int) -> str:
    words = []
    for h in range(1, min(int(height), FINAL_MESSAGE_HEIGHT) + 1):
        words.extend(words_for_height(h))
    return " ".join(words)


def message_root(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def expected_completion_events(height: int) -> list[dict]:
    return [r for r in STATEMENT_RECORDS if r["completion_height"] == int(height)]
