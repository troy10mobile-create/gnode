from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import List, Optional
from fastapi import Query
import asyncio

from app.blockchain.models import Block, Transaction
from app.blockchain.chain import Blockchain
from app.wallet.wallet import Wallet
from app.network.p2p import PeerManager
from app.network.discovery import DiscoveryClient
from app.config import PRUNE_INTERVAL, INITIAL_DIFFICULTY, COINBASE_MATURITY, APP_VERSION, MINING_ENABLED
from app.blockchain.message_protocol import (DEFINITION, DEFINITION_SHA256, expected_message_through, words_for_height, FINAL_MESSAGE_HEIGHT, STATEMENT_RECORDS)
from app.blockchain.message_rewards import event_for_statement, derive_reward_material, REWARD_AMOUNT as MESSAGE_REWARD_AMOUNT, KEY_DELAY, ISSUANCE_DELAY

router = APIRouter()

# These will be injected from main
blockchain: Blockchain = None
wallet: Wallet = None
peer_manager: PeerManager = None
discovery: DiscoveryClient = None

# Continuous mining state
_mining_task: Optional[asyncio.Task] = None
_mining_active: bool = False


def init_routes(bc: Blockchain, w: Wallet, pm: PeerManager, disc: DiscoveryClient):
    global blockchain, wallet, peer_manager, discovery
    blockchain = bc
    wallet = w
    peer_manager = pm
    discovery = disc


class SendTxRequest(BaseModel):
    recipient: str
    amount: float


class ArchiveToggleRequest(BaseModel):
    enabled: bool


class RewardCalculatorRequest(BaseModel):
    completion_block_hash: str
    fifth_block_hash: str


@router.get("/api/status")
async def get_status():
    next_height = blockchain.height + 1 if blockchain else 1
    current_diff = blockchain.get_current_difficulty() if blockchain else INITIAL_DIFFICULTY
    next_diff = blockchain.calculate_next_difficulty() if blockchain else INITIAL_DIFFICULTY
    return {
        "service": "OGENESIS Node",
        "currency_name": "OGENESIS",
        "currency_symbol": "OG",
        "total_supply": round(sum(blockchain.balances.values()), 8) if blockchain and not blockchain.recovery_required else None,
        "version": APP_VERSION,
        "address": wallet.address if wallet else None,
        "balance": (None if blockchain and blockchain.recovery_required else blockchain.get_balance(wallet.address)) if wallet and blockchain else None,
        "spendable_balance": (None if blockchain and blockchain.recovery_required else blockchain.get_spendable_balance(wallet.address)) if wallet and blockchain else None,
        "immature_coinbase_balance": (None if blockchain and blockchain.recovery_required else blockchain.immature_coinbase_balance(wallet.address)) if wallet and blockchain else None,
        "coinbase_maturity": COINBASE_MATURITY,
        "coinbase_maturity_activation_height": blockchain.coinbase_maturity_activation_height(blockchain.chain) if blockchain else None,
        "state_status": "recovery_required" if blockchain and blockchain.recovery_required else "ready",
        "recovery_reason": blockchain.recovery_reason if blockchain else "",
        "height": blockchain.height if blockchain else 0,
        "peers": len(peer_manager.peers) if peer_manager else 0,
        "pending_transactions": len(blockchain.pending_transactions) if blockchain else 0,
        "current_reward": blockchain.current_block_reward(next_height) if blockchain else 50,
        "difficulty": current_diff,
        "next_difficulty": next_diff,
        "next_prune_in": PRUNE_INTERVAL - (blockchain.height % PRUNE_INTERVAL) if blockchain else PRUNE_INTERVAL,
        "prune_interval": PRUNE_INTERVAL,
        "is_pruning_height_next": blockchain.is_pruning_height(next_height) if blockchain else False,
        "mining_active": _mining_active,
        "mining_enabled": MINING_ENABLED,
        "chain_length": len(blockchain.chain) if blockchain else 0,
        "latest_checkpoint_height": (blockchain.latest_checkpoint(blockchain.chain).index if blockchain and blockchain.latest_checkpoint(blockchain.chain) else None),
        "archive_enabled": blockchain.archive_enabled if blockchain else False,
        "message_protocol": "ogenesis-progressive-message-v1",
        "message_definition_sha256": DEFINITION_SHA256,
        "message_final_height": FINAL_MESSAGE_HEIGHT,
    }


@router.get("/api/messages")
async def get_messages():
    height = blockchain.height if blockchain else 0
    return {"definition_sha256": DEFINITION_SHA256, "final_height": FINAL_MESSAGE_HEIGHT,
            "revealed_text": expected_message_through(height),
            "next_height_words": words_for_height(height + 1),
            "statements": DEFINITION["statements"]}


@router.get("/api/message-rewards")
async def get_message_rewards():
    height = blockchain.height if blockchain else 0
    issued = {int(e["statement_id"]): e for e in (blockchain.message_reward_events if blockchain else [])}
    rewards = []
    for statement in STATEMENT_RECORDS:
        sid = int(statement["statement_id"])
        saved = issued.get(sid)
        event = event_for_statement(statement, blockchain.chain) if blockchain else None
        if saved:
            material = derive_reward_material(saved["completion_block_hash"], saved["fifth_block_hash"])
            event = {**saved, **material,
                     "key_available_height": int(saved["key_available_height"]),
                     "issuance_height": int(saved["issuance_height"])}
        if event:
            key_ready = height >= int(event["key_available_height"])
            item = {k: v for k, v in event.items() if k not in ("private_key", "public_key")}
            item.update({"status": "issued" if saved else ("claim_key_available" if key_ready else "waiting_for_hashes"),
                         "issued": bool(saved), "reward_txid": saved.get("reward_txid") if saved else None})
            if key_ready:
                item["private_key"] = event["private_key"]
                item["public_key"] = event["public_key"]
        else:
            completion_height = int(statement["completion_height"])
            completion_exists = any(b.index == completion_height for b in (blockchain.chain if blockchain else []))
            item = {"statement_id": sid, "completion_height": completion_height,
                    "key_available_height": completion_height + KEY_DELAY,
                    "issuance_height": completion_height + ISSUANCE_DELAY,
                    "amount": MESSAGE_REWARD_AMOUNT,
                    "status": "waiting_for_h5_block" if completion_exists else "waiting_for_completion_block",
                    "issued": False, "derived_address": None}
        rewards.append(item)
    return {"currency": "OG", "amount_per_statement": MESSAGE_REWARD_AMOUNT,
            "total_scheduled_issuance": len(STATEMENT_RECORDS) * MESSAGE_REWARD_AMOUNT,
            "height": height, "rewards": rewards,
            "key_derivation": "SHA-256 domain-separated derivation from completion block hash and H+5 block hash; the resulting private key is public by design."}


@router.get("/api/blocks")
async def get_blocks(limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0), q: Optional[str] = None):
    return blockchain.blocks_page(limit=limit, offset=offset, query=q)


@router.get("/api/block/{identifier}")
async def get_block(identifier: str):
    block = blockchain.get_block(identifier)
    if not block:
        raise HTTPException(status_code=404, detail="Block not found in retained chain or local archive")
    return block


@router.get("/api/address/{address}")
async def get_address(address: str, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    if blockchain.recovery_required:
        raise HTTPException(status_code=503, detail="Address state unavailable during recovery")
    return blockchain.address_overview(address, limit=limit, offset=offset)


@router.get("/api/mempool")
async def get_mempool():
    return {
        "count": len(blockchain.pending_transactions),
        "transactions": [tx.to_dict() for tx in blockchain.pending_transactions],
    }


@router.get("/api/chain")
async def get_chain():
    return blockchain.get_chain_dict()


@router.get("/api/transactions")
async def get_transactions(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    address: Optional[str] = None,
):
    return blockchain.transaction_history(limit=limit, offset=offset, address=address)


@router.get("/api/transaction/{txid}")
async def get_transaction(txid: str):
    transaction = blockchain.get_transaction(txid)
    if not transaction:
        raise HTTPException(status_code=404, detail=(
            "Transaction not found in retained history or this node's local archive. "
            "Older history may be unavailable if archival was disabled."
        ))
    return transaction


@router.get("/api/snapshot/previous")
async def get_previous_snapshot():
    snapshot = blockchain._read_previous_snapshot()
    if not snapshot:
        raise HTTPException(status_code=404, detail="No previous checkpoint snapshot available")
    return snapshot


@router.get("/api/snapshot")
async def get_latest_snapshot():
    snapshot = blockchain.get_snapshot_payload()
    if not snapshot:
        raise HTTPException(status_code=404, detail="No committed pruning snapshot available")
    return snapshot


@router.get("/api/archive/status")
async def get_archive_status():
    return blockchain.archive_status()


@router.post("/api/archive/toggle")
async def set_archive_status(req: ArchiveToggleRequest):
    return blockchain.set_archive_enabled(req.enabled)


@router.post("/api/message-rewards/calculate")
async def calculate_message_reward(req: RewardCalculatorRequest):
    try:
        completion_hash = req.completion_block_hash.strip().lower()
        fifth_hash = req.fifth_block_hash.strip().lower()
        material = derive_reward_material(completion_hash, fifth_hash)
        return {
            "completion_block_hash": completion_hash,
            "fifth_block_hash": fifth_hash,
            "derived_address": material["address"],
            "public_key": material["public_key"],
            "private_key": material["private_key"],
            "warning": "This private key is publicly derivable by anyone with these two hashes. Anyone can spend the 500 OG once issued.",
        }
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/api/archive/download")
async def download_archive():
    # Export only. This endpoint is deliberately not used by P2P synchronization.
    if not blockchain.archive_file.exists():
        raise HTTPException(status_code=404, detail="No local archive copy exists")
    return FileResponse(blockchain.archive_file, media_type="application/x-ndjson",
                        filename="blockchain-history-archive.jsonl")


@router.get("/api/balance/{address}")
async def get_balance(address: str):
    if blockchain.recovery_required:
        raise HTTPException(status_code=503, detail="Balance unavailable while node recovery is required")
    return {
        "address": address,
        "balance": blockchain.get_balance(address),
        "spendable_balance": blockchain.get_spendable_balance(address),
        "immature_coinbase_balance": blockchain.immature_coinbase_balance(address),
        "coinbase_maturity": COINBASE_MATURITY,
    }


@router.get("/api/wallet")
async def get_wallet():
    return {
        "address": wallet.address,
        "balance": None if blockchain.recovery_required else blockchain.get_balance(wallet.address),
        "spendable_balance": None if blockchain.recovery_required else blockchain.get_spendable_balance(wallet.address),
        "immature_coinbase_balance": None if blockchain.recovery_required else blockchain.immature_coinbase_balance(wallet.address),
        "coinbase_maturity": COINBASE_MATURITY,
    }


@router.post("/api/transaction")
async def receive_transaction(tx_data: dict):
    try:
        tx = Transaction(**tx_data)
        if not Wallet.verify_transaction(tx):
            raise HTTPException(status_code=400, detail="Invalid signature")
        if blockchain.add_transaction(tx):
            await peer_manager.broadcast_transaction(tx)
            return {"status": "accepted", "txid": tx.txid}
        raise HTTPException(status_code=400, detail="Transaction rejected")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/send")
async def send_transaction(req: SendTxRequest):
    if blockchain.recovery_required:
        raise HTTPException(status_code=503, detail="Sending is disabled until node recovery completes")
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if blockchain.get_spendable_balance(wallet.address) < req.amount:
        raise HTTPException(status_code=400, detail=(
            f"Insufficient spendable balance. Coinbase rewards are locked for "
            f"{COINBASE_MATURITY} blocks; spendable balance is "
            f"{blockchain.get_spendable_balance(wallet.address):.8f}."
        ))

    tx = wallet.create_transaction(req.recipient, req.amount)
    if blockchain.add_transaction(tx):
        await peer_manager.broadcast_transaction(tx)
        return {"status": "broadcasted", "txid": tx.txid, "tx": tx.to_dict()}
    raise HTTPException(status_code=400, detail="Could not add transaction")


@router.post("/api/block")
async def receive_block(block_data: dict):
    try:
        txs = [Transaction(**t) for t in block_data.get("transactions", [])]
        block = Block(
            index=block_data["index"],
            timestamp=block_data["timestamp"],
            previous_timestamp=block_data.get("previous_timestamp"),
            parent_previous_timestamp=block_data.get("parent_previous_timestamp"),
            parent_difficulty=block_data.get("parent_difficulty"),
            transactions=txs,
            previous_hash=block_data["previous_hash"],
            nonce=block_data["nonce"],
            difficulty=block_data["difficulty"],
            hash=block_data["hash"],
            merkle_root=block_data.get("merkle_root", ""),
            snapshot_root=block_data.get("snapshot_root", ""),
            snapshot_accounts=block_data.get("snapshot_accounts", 0),
            cumulative_work=block_data.get("cumulative_work", 0),
            coinbase_maturity_activation_height=block_data.get("coinbase_maturity_activation_height"),
            coinbase_maturity_blocks=block_data.get("coinbase_maturity_blocks"),
            message_words=block_data.get("message_words", []),
            message_root=block_data.get("message_root", ""),
            message_reward_root=block_data.get("message_reward_root", ""),
        )

        if blockchain.apply_block(block):
            print(f"[Node] Accepted block #{block.index} from peer")
            await peer_manager.broadcast_block(block)
            return {"status": "accepted"}
        else:
            # Maybe we are behind — try a sync
            await peer_manager.sync_with_peers()
            return {"status": "ignored_or_synced"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/mine")
async def mine_once():
    if not MINING_ENABLED:
        raise HTTPException(status_code=403, detail="Mining is disabled by MINING_ENABLED=false")
    if blockchain.recovery_required:
        raise HTTPException(status_code=503, detail="Mining is disabled until node recovery completes")
    """Mine a single block (kept for compatibility)."""
    if not blockchain:
        raise HTTPException(status_code=500, detail="Blockchain not ready")
    loop = asyncio.get_event_loop()
    block = await loop.run_in_executor(None, blockchain.mine_block, wallet.address)
    if block:
        await peer_manager.broadcast_block(block)
        return {"status": "mined", "block": block.to_dict()}
    raise HTTPException(status_code=400, detail="Nothing to mine")


async def _continuous_mine_loop():
    """Run mining in a thread so the FastAPI event loop stays responsive."""
    global _mining_active
    print("[Mining] Continuous mining started")
    loop = asyncio.get_event_loop()
    while _mining_active:
        try:
            # Offload the CPU-heavy PoW to a thread — prevents freezing the web server
            block = await loop.run_in_executor(
                None, blockchain.mine_block, wallet.address
            )
            if block:
                await peer_manager.broadcast_block(block)
            # Brief pause between blocks
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[Mining] Error: {e}")
            await asyncio.sleep(1)
    print("[Mining] Continuous mining stopped")


@router.post("/api/mining/start")
async def start_mining():
    if not MINING_ENABLED:
        raise HTTPException(status_code=403, detail="Mining is disabled by MINING_ENABLED=false")
    if blockchain.recovery_required:
        raise HTTPException(status_code=503, detail="Mining is disabled until node recovery completes")
    global _mining_task, _mining_active
    if _mining_active:
        return {"status": "already_mining"}
    _mining_active = True
    _mining_task = asyncio.create_task(_continuous_mine_loop())
    return {"status": "started"}


@router.post("/api/mining/stop")
async def stop_mining():
    global _mining_task, _mining_active
    if not _mining_active:
        return {"status": "not_mining"}
    _mining_active = False
    if _mining_task:
        _mining_task.cancel()
        try:
            await _mining_task
        except asyncio.CancelledError:
            pass
        _mining_task = None
    return {"status": "stopped"}


@router.get("/api/peers")
async def get_peers():
    return {"peers": peer_manager.peers}
