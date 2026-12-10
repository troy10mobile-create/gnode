const $ = (id) => document.getElementById(id);
const shortHash = (value, a=12, b=8) => value ? `${value.slice(0,a)}…${value.slice(-b)}` : '—';
const esc = (value) => String(value ?? '').replace(/[&<>\"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[ch]));
const timeText = (stamp) => { if (!stamp) return '—'; const d = new Date(Number(stamp)*1000); return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString(); };
const showNotice = (id, message, error=false) => { const el=$(id); el.hidden=false; el.textContent=message; el.classList.toggle('error',error); };
let txOffset = 0;
let txRows = [];
let blockOffset = 0;
let blockQuery = "";
let currentAddress = "";
let addressOffset = 0;
const BLOCK_PAGE_SIZE = 25;
const ADDRESS_PAGE_SIZE = 50;

async function api(path, options={}) {
  const response = await fetch(path, {
    headers: {'Content-Type': 'application/json', ...(options.headers||{})},
    ...options
  });
  const data = await response.json().catch(() => ({detail: `HTTP ${response.status}`}));
  if (!response.ok) throw new Error(data.detail || data.message || `Request failed (${response.status})`);
  return data;
}

async function loadDashboard() {
  try {
    const [status, wallet, chain, mempool, peerData, txHistory] = await Promise.all([
      api('/api/status'),
      api('/api/wallet'),
      api('/api/chain'),
      api('/api/mempool'),
      api('/api/peers'),
      api('/api/transactions?limit=50&offset=0')
    ]);

    $('status-dot').className = 'pulse online';
    $('network-label').textContent = 'Node responding';
    $('height').textContent = status.height ?? Math.max(0, chain.length - 1);
    $('peer-count').textContent = Array.isArray(peerData.peers) ? peerData.peers.length : Object.keys(peerData.peers || {}).length;
    $('pending-count').textContent = mempool.count ?? (mempool.transactions || []).length;
    $('network-state').textContent = 'ONLINE';
    $('node-version').textContent = `${status.service || 'OGENESIS Node'} · ${status.version || ''}`;
    $('address').textContent = wallet.address || status.address || 'No wallet address';
    $('balance').textContent = status.state_status === 'recovery_required' || wallet.balance === null ? 'Unavailable' : Number(wallet.balance || 0).toLocaleString(undefined, {maximumFractionDigits: 8});
    if ($('coinbase-lock-info')) {
      $('coinbase-lock-info').textContent = status.state_status === 'recovery_required'
        ? 'Spendable balance unavailable during recovery.'
        : `Spendable: ${Number(wallet.spendable_balance || 0).toFixed(8)} OG · Immature mining rewards: ${Number(wallet.immature_coinbase_balance || 0).toFixed(8)} OG · Maturity: ${wallet.coinbase_maturity || status.coinbase_maturity || 5} blocks`;
    }
    const recovering = status.state_status === 'recovery_required';
    if ($('recovery-banner')) { $('recovery-banner').hidden = !recovering; $('recovery-banner').textContent = recovering ? `RECOVERY REQUIRED — balances are unavailable; sending and mining are disabled. ${status.recovery_reason || ''}` : ''; }
    if ($('send-btn')) $('send-btn').disabled = recovering;
    if ($('start-mine-btn')) $('start-mine-btn').disabled = recovering || !!status.mining_active;
    if ($('network-state')) $('network-state').textContent = recovering ? 'RECOVERY' : 'ONLINE';

    // New fields
    if ($('current-reward')) $('current-reward').textContent = Number(status.current_reward || 0).toLocaleString(undefined, {maximumFractionDigits: 8});
    if ($('difficulty')) $('difficulty').textContent = status.difficulty ?? '—';
    if ($('next-difficulty')) $('next-difficulty').textContent = status.next_difficulty ?? '—';
    if ($('next-prune')) $('next-prune').textContent = status.next_prune_in ?? '—';
    if ($('chain-length')) $('chain-length').textContent = status.chain_length ?? chain.length;

    // Mining state
    const mining = !!status.mining_active;
    if ($('mining-status-tag')) {
      $('mining-status-tag').textContent = mining ? 'MINING' : 'STOPPED';
      $('mining-status-tag').style.background = mining ? '#166534' : '';
    }
    if ($('start-mine-btn')) $('start-mine-btn').disabled = mining;
    if ($('stop-mine-btn')) $('stop-mine-btn').disabled = !mining;

    renderBlocks(chain);
    renderMempool(mempool.transactions || []);
    renderTransactions(txHistory);
    await Promise.all([loadBlocks(false), loadMessageRewards()]);
    $('last-updated').textContent = `Updated ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    $('status-dot').className = 'pulse offline';
    $('network-label').textContent = 'Node API unavailable';
    $('network-state').textContent = 'OFFLINE';
    $('last-updated').textContent = error.message;
  }
}

function renderBlocks(chain) {
  const body = $('blocks-body');
  if (!Array.isArray(chain) || !chain.length) {
    body.innerHTML = '<tr><td colspan="4" class="empty">No blocks returned.</td></tr>';
    return;
  }
  body.innerHTML = chain.slice(-12).reverse().map(block => {
    const isPrune = !!block.snapshot_root || (block.transactions || []).some(tx => tx.sender === 'PRUNE');
    const tag = isPrune ? ' <span style="color:#f59e0b;font-size:0.75rem;">PRUNE</span>' : '';
    return `<tr>
      <td>#${block.index}${tag}</td>
      <td><button class="explorer-link" type="button" data-block="${esc(block.index)}"><code title="${esc(block.hash || '')}">${esc(shortHash(block.hash, 16, 8))}</code></button></td>
      <td>${(block.transactions || []).length}</td>
      <td>${timeText(block.timestamp)}</td>
    </tr>`;
  }).join('');
  body.querySelectorAll('[data-block]').forEach(button => button.addEventListener('click', () => openBlock(button.dataset.block)));
}

async function loadBlocks(reset=false) {
  const body = $('all-blocks-body');
  if (!body) return;
  if (reset) blockOffset = 0;
  try {
    const params = new URLSearchParams({limit: String(BLOCK_PAGE_SIZE), offset: String(blockOffset)});
    if (blockQuery) params.set('q', blockQuery);
    const result = await api(`/api/blocks?${params}`);
    $('block-total').textContent = `${result.total} AVAILABLE BLOCKS`;
    $('blocks-page-label').textContent = `Showing ${result.offset + 1}-${Math.min(result.offset + result.blocks.length, result.total)} of ${result.total}`;
    $('blocks-newer').disabled = blockOffset === 0;
    $('blocks-older').disabled = blockOffset + result.blocks.length >= result.total;
    body.innerHTML = result.blocks.length ? result.blocks.map(b => `<tr>
      <td><button class="explorer-link" data-block="${esc(b.height)}" type="button">#${esc(b.height)}</button></td>
      <td><button class="explorer-link" data-block="${esc(b.hash)}" type="button"><code title="${esc(b.hash)}">${esc(shortHash(b.hash,16,8))}</code></button></td>
      <td>${esc(b.transactions)}</td><td>${timeText(b.timestamp)}</td><td>${esc(b.source)}</td></tr>`).join('') : '<tr><td colspan="5" class="empty">No matching blocks found.</td></tr>';
    body.querySelectorAll('[data-block]').forEach(button => button.addEventListener('click', () => openBlock(button.dataset.block)));
  } catch (error) { body.innerHTML = `<tr><td colspan="5" class="empty">${esc(error.message)}</td></tr>`; }
}

async function openBlock(identifier) {
  const dialog = $('transaction-dialog');
  const details = $('transaction-details');
  $('detail-eyebrow').textContent = 'BLOCK DETAILS';
  $('detail-title').textContent = `Block ${identifier}`;
  details.innerHTML = '<p class="empty">Loading block…</p>';
  if (!dialog.open) dialog.showModal();
  try {
    const block = await api(`/api/block/${encodeURIComponent(identifier)}`);
    const fields = [
      ['Block height', `#${block.index}`], ['Block hash', block.hash], ['Previous hash', block.previous_hash],
      ['Timestamp', timeText(block.timestamp)], ['Difficulty', block.difficulty], ['Nonce', block.nonce],
      ['Accumulated work', block.cumulative_work], ['Confirmations', block.confirmations ?? 'Not canonical / unavailable'],
      ['Source', block.source], ['Canonical', block.canonical], ['Message fragments', (block.message_words || []).join(' ') || 'None'],
      ['Message root', block.message_root || '—'], ['Reward ledger root', block.message_reward_root || '—'],
      ['State snapshot root', block.snapshot_root || '—'], ['Transactions', (block.transactions || []).length]
    ];
    details.innerHTML = fields.map(([label,value]) => `<div class="tx-field"><span>${esc(label)}</span><code>${esc(value)}</code></div>`).join('') +
      '<h3>Block transactions</h3>' + (block.transactions || []).map(tx => `<div class="tx-field"><span>${esc(tx.tx_type || (tx.sender === 'COINBASE' ? 'COINBASE' : 'TRANSFER'))} · ${Number(tx.amount).toFixed(8)} OG</span><button class="explorer-link" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid,18,8))}</button></div>`).join('');
    details.querySelectorAll('[data-txid]').forEach(button => button.addEventListener('click', () => openTransaction(button.dataset.txid)));
  } catch (error) { details.innerHTML = `<p class="notice error">${esc(error.message)}</p>`; }
}

async function loadAddress(address, append=false) {
  const box = $('address-result');
  if (!append) {
    currentAddress = address;
    addressOffset = 0;
    box.innerHTML = '<p class="empty">Loading address activity…</p>';
  }
  try {
    const data = await api(`/api/address/${encodeURIComponent(currentAddress)}?limit=${ADDRESS_PAGE_SIZE}&offset=${addressOffset}`);
    const rows = data.transactions.map(tx => `<tr><td><button class="explorer-link" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid,16,8))}</button></td><td><code>${esc(shortHash(tx.sender,12,5))}</code></td><td><code>${esc(shortHash(tx.recipient,12,5))}</code></td><td>${Number(tx.amount).toFixed(8)} OG</td><td><button class="explorer-link" data-block="${esc(tx.block_height)}">#${esc(tx.block_height)}</button></td></tr>`).join('');
    if (!append) {
      box.innerHTML = `<div class="address-summary">
        <div><small>ADDRESS</small><code>${esc(data.address)}</code></div>
        <div><small>CONFIRMED BALANCE</small><strong>${Number(data.balance).toFixed(8)} OG</strong></div>
        <div><small>SPENDABLE</small><strong>${Number(data.spendable_balance).toFixed(8)} OG</strong></div>
        <div><small>IMMATURE MINING REWARDS</small><strong>${Number(data.immature_coinbase_balance).toFixed(8)} OG</strong></div>
        <div><small>TRANSACTION RECORDS</small><strong>${esc(data.transaction_count)}</strong></div>
      </div><h3>Address activity</h3><div class="table-wrap"><table><thead><tr><th>TRANSACTION</th><th>FROM</th><th>TO</th><th>AMOUNT</th><th>BLOCK</th></tr></thead><tbody id="address-transactions-body">${rows || '<tr><td colspan="5" class="empty">No transaction activity available.</td></tr>'}</tbody></table></div><div class="explorer-pager"><button class="button button-secondary" id="load-older-address" type="button" ${data.transaction_count <= data.transactions.length ? 'hidden' : ''}>Load older address activity</button></div><p class="hint">${data.archive_enabled ? 'Includes this node’s retained chain and local archive.' : 'Only retained transaction history is available; pruned history cannot be reconstructed without an archive.'}</p>`;
    } else {
      const tbody = $('address-transactions-body');
      if (tbody && rows) tbody.insertAdjacentHTML('beforeend', rows);
    }
    addressOffset += data.transactions.length;
    const older = $('load-older-address');
    if (older) older.hidden = addressOffset >= data.transaction_count;
    box.querySelectorAll('[data-txid]').forEach(button => button.onclick = () => openTransaction(button.dataset.txid));
    box.querySelectorAll('[data-block]').forEach(button => button.onclick = () => openBlock(button.dataset.block));
    if (older) older.onclick = () => loadAddress(currentAddress, true);
  } catch (error) { box.innerHTML = `<p class="notice error">${esc(error.message)}</p>`; }
}

async function loadMessageRewards() {
  const body = $('message-rewards-body');
  if (!body) return;
  try {
    const data = await api('/api/message-rewards');
    body.innerHTML = data.rewards.map(r => `<tr>
      <td>#${esc(r.statement_id)}</td><td>#${esc(r.completion_height)}</td><td>#${esc(r.key_available_height)}</td><td>#${esc(r.issuance_height)}</td>
      <td class="reward-status">${esc(r.status)}${r.issued ? ' · 500 OG issued' : ''}</td>
      <td>${r.derived_address ? `<code>${esc(r.derived_address)}</code>${r.reward_txid ? `<br><button class="explorer-link" data-txid="${esc(r.reward_txid)}">Reward tx ${esc(shortHash(r.reward_txid,12,6))}</button>` : ''}${r.private_key ? `<details><summary>Show public-by-design private key</summary><code class="reward-key">${esc(r.private_key)}</code></details>` : ''}` : 'Not derived yet'}</td>
      </tr>`).join('');
    body.querySelectorAll('[data-txid]').forEach(button => button.addEventListener('click', () => openTransaction(button.dataset.txid)));
  } catch (error) { body.innerHTML = `<tr><td colspan="6" class="empty">${esc(error.message)}</td></tr>`; }
}

function renderMempool(txs) {
  const list = $('mempool-list');
  $('mempool-tag').textContent = `${txs.length} ITEM${txs.length === 1 ? '' : 'S'}`;
  if (!txs.length) {
    list.innerHTML = '<p class="empty">No pending transactions.</p>';
    return;
  }
  list.innerHTML = txs.slice(0, 8).map(tx =>
    `<div class="list-item"><code title="${esc(tx.txid || '')}">${esc(shortHash(tx.txid, 14, 7))}</code><span>${Number(tx.amount || 0).toLocaleString()} coins</span></div>`
  ).join('');
}

function renderTransactions(history, append=false) {
  const body = $('transactions-body');
  const incoming = history?.transactions || [];
  if (!append) {
    txRows = incoming;
    txOffset = incoming.length;
  } else {
    txRows = txRows.concat(incoming);
    txOffset += incoming.length;
  }
  $('tx-history-tag').textContent = `${history?.total ?? txRows.length} RECORD${(history?.total ?? txRows.length) === 1 ? '' : 'S'}`;
  if ($('tx-history-note')) {
    $('tx-history-note').textContent = history?.archive_enabled
      ? 'Showing retained blocks plus this node’s local archive. Archive-only records may not be independently rechecked against the current pruned checkpoint.'
      : 'Showing transactions still present in this node’s retained chain. Enable ARCHIVE_HISTORY before pruning if you want this node to retain older transaction details.';
  }
  if (!txRows.length) {
    body.innerHTML = '<tr><td colspan="6" class="empty">No confirmed transactions in the available history.</td></tr>';
  } else {
    body.innerHTML = txRows.map(tx => `<tr>
      <td><button class="tx-hash" type="button" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid, 16, 8))}</button></td>
      <td><code>${esc(shortHash(tx.sender, 10, 6))}</code></td>
      <td><code>${esc(shortHash(tx.recipient, 10, 6))}</code></td>
      <td>${Number(tx.amount || 0).toLocaleString(undefined, {maximumFractionDigits:8})} OG</td>
      <td>#${esc(tx.block_height)}</td>
      <td>${tx.confirmations === null ? 'Archive record' : esc(tx.confirmations)}</td>
    </tr>`).join('');
    body.querySelectorAll('[data-txid]').forEach(button => {
      button.addEventListener('click', () => openTransaction(button.dataset.txid));
    });
  }
  const older = $('load-older-tx');
  if (older) older.hidden = txOffset >= (history?.total ?? txRows.length);
}

async function loadOlderTransactions() {
  const button = $('load-older-tx');
  if (!button || button.disabled) return;
  button.disabled = true;
  button.textContent = 'Loading…';
  try {
    const history = await api(`/api/transactions?limit=50&offset=${txOffset}`);
    renderTransactions(history, true);
  } catch (error) {
    showNotice('mine-notice', `Could not load older transactions: ${error.message}`, true);
  } finally {
    button.disabled = false;
    button.textContent = 'Load older transactions';
  }
}

async function openTransaction(txid) {
  const dialog = $('transaction-dialog');
  const details = $('transaction-details');
  $('detail-eyebrow').textContent = 'TRANSACTION DETAILS';
  $('detail-title').textContent = `Transaction ${shortHash(txid,10,6)}`;
  details.innerHTML = '<p class="empty">Loading transaction details…</p>';
  if (!dialog.open) dialog.showModal();
  try {
    const tx = await api(`/api/transaction/${encodeURIComponent(txid)}`);
    const fields = [
      ['Transaction hash', tx.txid],
      ['Type', tx.tx_type === 'MESSAGE_REWARD' ? `OGENESIS statement reward #${tx.statement_id}` : (tx.sender === 'COINBASE' ? 'Mining reward (coinbase)' : 'Ordinary transfer')],
      ['Sender', tx.sender], ['Recipient', tx.recipient],
      ['Amount', `${Number(tx.amount || 0).toLocaleString(undefined,{maximumFractionDigits:8})} OG`],
      ['Transaction timestamp', timeText(tx.timestamp)],
      ['Block height', `#${tx.block_height}`], ['Block hash', tx.block_hash],
      ['Block timestamp', timeText(tx.block_timestamp)],
      ['Position in block', tx.transaction_index],
      ['Confirmations', tx.confirmations === null ? 'Not calculable from retained chain' : tx.confirmations],
      ['History status', tx.canonicality], ['Record source', tx.source],
      ['Public key', tx.public_key || 'Not applicable'],
      ['Digital signature', tx.signature || 'Not applicable'],
      ['Statement ID', tx.statement_id ?? 'Not applicable'], ['Completion block hash', tx.completion_block_hash || 'Not applicable'], ['H+5 block hash', tx.fifth_block_hash || 'Not applicable']
    ];
    details.innerHTML = fields.map(([label,value]) => {
      if (label === 'Sender' || label === 'Recipient') return `<div class="tx-field"><span>${esc(label)}</span><button class="explorer-link" data-address="${esc(value)}">${esc(value)}</button></div>`;
      if (label === 'Block height') return `<div class="tx-field"><span>${esc(label)}</span><button class="explorer-link" data-block="${esc(tx.block_height)}">${esc(value)}</button></div>`;
      if (label === 'Block hash' && tx.block_hash) return `<div class="tx-field"><span>${esc(label)}</span><button class="explorer-link" data-block="${esc(tx.block_hash)}">${esc(value)}</button></div>`;
      return `<div class="tx-field"><span>${esc(label)}</span><code>${esc(value)}</code></div>`;
    }).join('');
    details.querySelectorAll('[data-address]').forEach(button => button.addEventListener('click', () => { $('transaction-dialog').close(); $('address-query').value=button.dataset.address; loadAddress(button.dataset.address); }));
    details.querySelectorAll('[data-block]').forEach(button => button.addEventListener('click', () => openBlock(button.dataset.block)));
  } catch (error) {
    details.innerHTML = `<p class="notice error">${esc(error.message)}</p>`;
  }
}

// Event listeners
$('refresh-btn')?.addEventListener('click', loadDashboard);
$('load-older-tx')?.addEventListener('click', loadOlderTransactions);
$('transaction-search-form')?.addEventListener('submit', (e) => { e.preventDefault(); const txid=$('transaction-query').value.trim(); if(txid) openTransaction(txid); });
$('block-search-form')?.addEventListener('submit', (e) => { e.preventDefault(); blockQuery = $('block-query').value.trim(); loadBlocks(true); });
$('clear-block-search')?.addEventListener('click', () => { $('block-query').value=''; blockQuery=''; loadBlocks(true); });
$('blocks-newer')?.addEventListener('click', () => { blockOffset=Math.max(0,blockOffset-BLOCK_PAGE_SIZE); loadBlocks(); });
$('blocks-older')?.addEventListener('click', () => { blockOffset+=BLOCK_PAGE_SIZE; loadBlocks(); });
$('address-search-form')?.addEventListener('submit', (e) => { e.preventDefault(); loadAddress($('address-query').value.trim()); });
$('close-tx-dialog')?.addEventListener('click', () => $('transaction-dialog')?.close());
$('transaction-dialog')?.addEventListener('click', (event) => {
  if (event.target === $('transaction-dialog')) $('transaction-dialog').close();
});

$('copy-address')?.addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText($('address').textContent);
    $('copy-address').textContent = 'Copied';
    setTimeout(() => $('copy-address').textContent = 'Copy', 1200);
  } catch (e) {
    showNotice('send-notice', 'Could not access clipboard. Select and copy the address manually.', true);
  }
});

$('send-form')?.addEventListener('submit', async (event) => {
  event.preventDefault();
  const btn = $('send-btn');
  btn.disabled = true;
  btn.textContent = 'Submitting…';
  try {
    const result = await api('/api/send', {
      method: 'POST',
      body: JSON.stringify({
        recipient: $('recipient').value.trim(),
        amount: Number($('amount').value)
      })
    });
    showNotice('send-notice', `Transaction accepted and broadcast. ID: ${result.txid}`);
    $('send-form').reset();
    await loadDashboard();
  } catch (error) {
    showNotice('send-notice', error.message, true);
  } finally {
    btn.disabled = false;
    btn.innerHTML = 'Send transaction <span>→</span>';
  }
});

$('start-mine-btn')?.addEventListener('click', async () => {
  try {
    await api('/api/mining/start', { method: 'POST', body: '{}' });
    showNotice('mine-notice', 'Continuous mining started');
    await loadDashboard();
  } catch (error) {
    showNotice('mine-notice', error.message, true);
  }
});

$('stop-mine-btn')?.addEventListener('click', async () => {
  try {
    await api('/api/mining/stop', { method: 'POST', body: '{}' });
    showNotice('mine-notice', 'Mining stopped');
    await loadDashboard();
  } catch (error) {
    showNotice('mine-notice', error.message, true);
  }
});

// Initial load + auto refresh
loadDashboard();
setInterval(loadDashboard, 15000);
