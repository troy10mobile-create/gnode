# OGENESIS (OG) Account-Balance Blockchain Node — v0.7.1

This is an experimental peer-to-peer blockchain prototype using an **account-balance ledger** and custom pruning snapshots. It is not Bitcoin's UTXO model. Every independently deployed node keeps its own local chain/state files and discovers peers dynamically; the software does not assume a fixed number of nodes.

## Main behavior

- ECDSA wallet (secp256k1), signed transactions, block rewards and proof-of-work.
- Per-block difficulty retargeting, with the target interval configured by `BLOCK_TIME_TARGET`.
- Chain selection by accumulated proof-of-work, not simply by the largest height.
- Peer-to-peer block and transaction propagation, plus periodic peer synchronization.
- Account-balance pruning snapshots committed by a hash in the checkpoint block.
- A bounded overlap retains Genesis and enough recent checkpoint/block history to recover from the previous snapshot and validate coinbase maturity. The node does not retain Genesis-to-tip history after pruning.
- Coinbase rewards mature after **5 blocks** by default. Until mature, they remain part of confirmed balance but are excluded from spendable balance. Maturity is checked during mempool admission, mining, incoming-block validation, and chain replay.
- Snapshot writes use temporary files, flush/fsync, atomic replacement, read-back verification, and a previous-snapshot copy.
- If local state cannot be reconstructed safely, the node enters `recovery_required` mode. It reports the balance as unavailable (not zero), and disables spending/mining until peer synchronization repairs it.
- Full local explorer interface: paginated/searchable block index, block detail view, transaction history/detail view, and address balance/activity lookup.
- Six fixed OGENESIS statement rewards: 500 OG per statement, deterministically derived reward addresses, H+5 public key calculator, H+10 protocol issuance, and checkpoint-persisted reward-event commitments.
- Optional local-only archival history (`ARCHIVE_HISTORY=true`). It is not used for consensus or peer synchronization.

## Upgrade warning

**Upgrade every node in the same network to this version before allowing mining to resume.** This release enforces coinbase maturity as a consensus rule. All nodes must use the same `COINBASE_MATURITY` value; a mismatch can make nodes disagree about block validity. Mixing old and new consensus implementations can cause nodes to accept/reject different blocks.

Back up each node's complete `DATA_DIR` before upgrading. Preserve `blockchain.json`, `latest_snapshot.json`, `previous_snapshot.json` (if present), archive files, and wallet files. Do not delete the data directory or regenerate wallets as part of an upgrade.

## Quick start

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env
# Set DISCOVERY_URL and NETWORK_SECRET to match your discovery service.
python -m app.main
```

On Render, the node uses `RENDER_EXTERNAL_URL` automatically unless `PUBLIC_URL` is explicitly set. Use the start command `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Each deployment needs its own persistent storage if you expect its chain and wallet to survive restarts. Render ephemeral disk may be lost on service replacement; keep external backups of `DATA_DIR`.

## Important settings

| Setting | Meaning |
|---|---|
| `DISCOVERY_URL` | Discovery service base URL |
| `NETWORK_SECRET` | Shared discovery secret |
| `NETWORK_ID` | Network identifier |
| `PUBLIC_URL` | Optional public URL override |
| `HTTP_PORT` | HTTP API port (default 8332; Render start command should use `$PORT`) |
| `MINING_ENABLED` | Allows or blocks manual/continuous mining controls (default `true`) |
| `INITIAL_DIFFICULTY` | Initial difficulty units |
| `BLOCK_TIME_TARGET` | Target block interval in seconds (default 120) |
| `INITIAL_BLOCK_REWARD` | Initial block reward |
| `COINBASE_MATURITY` | Number of blocks before a mining reward can be spent (default 5) |
| `PRUNE_INTERVAL` | Checkpoint interval; this fixed message-protocol build requires `10` |
| `DATA_DIR` | Local node data directory |
| `ARCHIVE_HISTORY` | Initial archival setting; can also be toggled in the dashboard and is persisted in `archive_history.meta.json` |

## API highlights

- `GET /api/status`
- `GET /api/chain`
- `GET /api/wallet`
- `GET /api/balance/{address}`
- `GET /api/mempool`
- `GET /api/blocks?limit=25&offset=0&q=<height-or-hash>`
- `GET /api/block/{height-or-hash}`
- `GET /api/address/{address}`
- `GET /api/message-rewards`
- `POST /api/message-rewards/calculate` with `completion_block_hash` and `fifth_block_hash`
- `GET /api/archive/status`
- `POST /api/archive/toggle` with `{"enabled": true}` or `{"enabled": false}`
- `GET /api/archive/download`
- `GET /api/transactions?limit=50&offset=0`
- `GET /api/transaction/{txid}`
- `GET /api/snapshot`
- `GET /api/snapshot/previous`
- `POST /api/send`
- `POST /api/mine`
- `POST /api/mining/start`
- `POST /api/mining/stop`

## Recovery behavior

If the latest snapshot is invalid, the node attempts to use the previous checkpoint snapshot and replay the retained interval. If full history to the checkpoint is still present, it may rebuild from Genesis. If neither route verifies, the node remains online in recovery-only mode so it can attempt peer-assisted synchronization. The UI and `/api/status` show `recovery_required`; balance is `null`/unavailable, and spending/mining are disabled. Do not manually replace the balance with zero or delete the damaged files before preserving a copy for diagnosis.

A peer can repair a node only if it can supply a valid chain and a usable committed snapshot. A successful same-tip recovery is possible; a recovery cannot be guaranteed if all peers are unavailable or their snapshots are also damaged.

## Explorer implementation

The web explorer includes:
- Paginated block index with block-height and partial/full block-hash search.
- Block detail view with header fields, proof-of-work context, commitments, and transaction links.
- Paginated confirmed transaction history, transaction-hash lookup, and full transaction details.
- Address lookup with current confirmed/spendable/immature balances and available transaction activity.
- Message reward schedule, reward addresses, issuance status, and the publicly derivable private-key calculator after H+5.

**Historical-data boundary:** this is a full-featured explorer over the data the node actually retains. Pruning deletes old block bodies. If `ARCHIVE_HISTORY=true` was not enabled before pruning, those deleted historical block bodies cannot be displayed or reconstructed. If enabled, the local archive extends the explorer's history, but archived fork records are labelled and are not consensus proof. A node syncing from a pruned peer cannot retroactively obtain missing archive history.

## Explorer history

The explorer shows transactions in retained chain blocks. Transactions older than the retained checkpoint interval are only available if this node's optional local archive had been enabled before those blocks were pruned. Archives may contain blocks from branches that later lost a fork; the explorer labels archived records accordingly. An archive is not proof of canonical history and is never used to sync a node.

## Coinbase maturity behavior

If a miner receives a 50 OG reward in block `#10` and maturity is 5, that reward cannot be spent in blocks `#11` through `#14`; it becomes spendable in block `#15`. The dashboard and wallet/balance APIs report total confirmed balance, spendable balance, and immature coinbase balance separately. A transaction that tries to spend immature rewards is rejected, and a block containing such a spend is invalid. The lock is reconstructed from recent retained coinbase transactions, so pruning does not need to preserve a growing per-reward database. The first block mined by the upgraded software commits the maturity activation height into its header. Rewards from before that activation are grandfathered as mature; only rewards created at or after activation receive the five-block lock. This avoids retroactively invalidating old transfers.

## Known limitations — read before deployment
- **Deep reorganization across already-pruned checkpoints is not fully implemented.** A finalized-checkpoint/deep-reorg policy is still required before production use.
- A snapshot root proves that snapshot bytes match the checkpoint commitment. It cannot, by itself, mathematically prove every state transition or all historical accumulated work from blocks that have already been deleted. The checkpoint therefore creates an explicit historical trust boundary. The retained checkpoint overlap preserves the previous committed snapshot and recent coinbase history needed for maturity checks and recovery. The first checkpoint at height 10 now compacts immediately while preserving the recent maturity window. The first retained non-Genesis header is treated as a compacted anchor and its carried parent timing/difficulty context is checked; subsequent checkpoints retain the previous checkpoint and its maturity overlap as the recovery base.
- Amounts still use Python floating-point values rounded to eight decimal places; this is not yet an integer-satoshi ledger.
- Transaction replay/nonce protection across pruning is not fully implemented.
- The HTTP API has no authentication. `/api/send` signs with the node's local wallet. Do not expose a node holding valuable funds or keys to an untrusted public network.
- This package has not been validated under a live Render deployment, real network partitions, or a large number of simultaneously connected nodes.
- Reward derivation, peer block acceptance, a 61-block issuance/pruning/restart test, and a branch-change test that replaces the reward address when H/H+5 hashes change were run locally. Live multi-node Render consensus and network-partition testing remain outstanding.
- Ordinary wallet ECDSA transaction signing/verification still depends on the listed `ecdsa` and `base58` requirements; install all requirements before deployment.

This is a development/test build, not production-ready financial software. Use test balances only.

## v0.7.1 pruning behavior
With `PRUNE_INTERVAL=10`, pruning checkpoints are heights 10, 20, 30, and so on. The node compacts immediately after validating and persisting the checkpoint snapshot. At height 10 it keeps Genesis and the maturity overlap (#7–#10); at height 20 it keeps Genesis, the previous checkpoint's overlap (#7–#10), and blocks #11–#20; at height 30 it advances the recovery base to checkpoint #20, retains its maturity overlap (#17–#20), and removes blocks #7–#16. The current and previous snapshots are retained separately. The dashboard reports the latest checkpoint, next checkpoint distance, and retained chain length.

Use the supplied `.env.example` as the complete environment template. Copy it to `.env`, replace `NETWORK_SECRET`, and keep `PRUNE_INTERVAL=10` because the message schedule is fixed to that interval. The dashboard archival switch persists its setting in the node data directory; it is not necessary to redeploy just to enable or disable archival recording.

## OGENESIS progressive message protocol (v0.7.1)

This build includes the fixed, release-time message schedule for the current
OGENESIS test network message. Nodes do not generate or distribute the schedule. The official
software contains the fixed assignments in `app/blockchain/message_protocol.py`
and the matching read-only manifest at
`app/protocol/ogenesis_message_definition_test.json`.

Test parameters:

- Pruning interval: 10 blocks.
- First statement completes at pruning sequence #2 (ordinary height 20).
- Statement completion heights: 20, 26, 32, 39, 45, 51.
- Final message completion: ordinary block height 51.
- Each block commits its assigned words in its block hash.
- Each pruning snapshot stores the complete accumulated readable message and
  its SHA-256 message root; the pruning block header commits to that root.
- After height 51, no new message fragments are scheduled.

`GET /api/messages` returns the currently revealed text, next-height words,
statement schedule, and definition fingerprint.

The message is fixed in the official OGENESIS software. No generator, regeneration workflow, or runtime message editing is included.

### Security limitation

The predefined message is an additional deterministic consistency check, not
proof that a peer's entire chain is honest. Anyone who knows the public schedule
can copy its words into fabricated data. The words are committed into block
hashes and pruning message roots, but proof-of-work, transaction validation,
state commitments, and accumulated-work chain selection remain authoritative.

### OGENESIS statement rewards — implemented in this test build

Each of the six fixed statements has a 500 OG protocol issuance. For a statement
completed in block H:

1. The node records the completion block hash.
2. At H+5, the H+5 block hash is available and the deterministic private key can
   be calculated. The key is intentionally public/derivable by anyone; this is
   a race/teaser, not a secrecy mechanism.
3. The completion and H+5 hashes are passed through the domain-separated
   SHA-256 derivation `OGENESIS-MESSAGE-REWARD-v1|`, reduced to a valid secp256k1
   scalar, and converted to the project's normal OGENESIS address format.
4. At H+10, a special consensus-validated `MESSAGE_REWARD` issuance transaction
   credits exactly 500 OG to that address. It is not a normal signed transfer
   and cannot be inserted through the mempool.
5. Each pruning checkpoint commits to the accumulated reward-event ledger root;
   the corresponding snapshot preserves the event hashes, derived address,
   issuance height, and reward transaction ID. Reorganization/replay validation
   recalculates rewards from the candidate branch's H and H+5 block hashes.

Test schedule: statement completion heights 20, 26, 32, 39, 45, 51; reward
issuance heights 30, 36, 42, 49, 55, 61. Total scheduled message issuance is
3,000 OG. The node's `/api/message-rewards` endpoint and dashboard calculator
show the private key only after H+5. Do not treat public derivability as a
security boundary; anyone can calculate the same key once both hashes exist.

### Network compatibility

This is a protocol-changing test build. Blocks now commit to the fixed message
assignments and pruning snapshots validate the message payload. Do not mix it
with older v0.5.1, v0.6.0, or v0.6.1 nodes. Use a fresh test network/data directory, and deploy the
same build and configuration to every test node. Preserve backups of any
existing wallet and data directory before testing.
