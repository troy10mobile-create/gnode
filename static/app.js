const $ = (id) => document.getElementById(id);
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const shortHash = (v, a=16, b=8) => v ? `${String(v).slice(0,a)}…${String(v).slice(-b)}` : '—';
const timeText = (v) => { if (!v) return '—'; const d = new Date(Number(v)*1000); return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString(); };
const amountText = (v) => `${Number(v || 0).toLocaleString(undefined,{maximumFractionDigits:8})} OG`;
const notice = (id, message, error=false) => { const el=$(id); if (!el) return; el.hidden=false; el.textContent=message; el.classList.toggle('notice-error',error); };
async function api(path, options={}) {
  const response = await fetch(path, {headers:{'Content-Type':'application/json',...(options.headers||{})}, ...options});
  const data = await response.json().catch(() => ({detail:`HTTP ${response.status}`}));
  if (!response.ok) throw new Error(data.detail || data.message || `Request failed (${response.status})`);
  return data;
}

let blockOffset=0, blockQuery='', txOffset=0, addressOffset=0, currentAddress='', currentTab='blocks', pruneInterval=10;
const BLOCK_SIZE=20, TX_SIZE=40, ADDRESS_SIZE=30;

function switchTab(name) {
  currentTab=name;
  document.querySelectorAll('.explorer-tab').forEach(b=>b.classList.toggle('active',b.dataset.tab===name));
  document.querySelectorAll('.explorer-view').forEach(v=>v.classList.toggle('active',v.id===`view-${name}`));
  const placeholders={blocks:'Block height or full / partial block hash',transactions:'Transaction ID (full hash)',address:'OGENESIS address',rewards:'Reward calculator uses the two block hashes below'};
  $('explorer-mode').value=name==='rewards'?'blocks':name;
  $('explorer-query').placeholder=placeholders[name];
  $('explorer-query').disabled=name==='rewards';
  $('explorer-search-form').querySelector('button[type="submit"]').disabled=name==='rewards';
  if(name==='blocks') loadBlocks(true);
  if(name==='transactions') loadTransactions(false);
  if(name==='rewards') loadMessageRewards();
}

async function loadDashboard() {
  try {
    const [status,wallet,chain,mempool,peers,history,archive]=await Promise.all([
      api('/api/status'),api('/api/wallet'),api('/api/chain'),api('/api/mempool'),api('/api/peers'),api(`/api/transactions?limit=${TX_SIZE}&offset=0`),api('/api/archive/status')
    ]);
    $('status-dot').className='status-dot online'; $('network-label').textContent='Node responding';
    $('height').textContent=status.height ?? '—';
    $('peer-count').textContent=Array.isArray(peers.peers)?peers.peers.length:Object.keys(peers.peers||{}).length;
    $('pending-count').textContent=mempool.count ?? (mempool.transactions||[]).length;
    $('network-state').textContent=status.state_status==='recovery_required'?'RECOVERY':'ONLINE';
    $('state-detail').textContent=status.state_status==='recovery_required'?'Recovery required':'Network '+(status.message_protocol||'active');
    $('node-version').textContent=status.version||'—';
    $('balance').textContent=status.state_status==='recovery_required'||wallet.balance===null?'Unavailable':Number(wallet.balance||0).toLocaleString(undefined,{maximumFractionDigits:8});
    $('address').textContent=wallet.address||status.address||'No wallet address';
    $('coinbase-lock-info').textContent=status.state_status==='recovery_required'?'Spendable balance unavailable during recovery.':`Spendable: ${amountText(wallet.spendable_balance)} · Immature mining rewards: ${amountText(wallet.immature_coinbase_balance)} · Maturity: ${wallet.coinbase_maturity||5} blocks`;
    const recovering=status.state_status==='recovery_required';
    $('recovery-banner').hidden=!recovering;
    $('recovery-banner').textContent=recovering?`RECOVERY REQUIRED — balances, sending and mining are disabled. ${status.recovery_reason||''}`:'';
    $('send-btn').disabled=recovering;
    $('current-reward').textContent=amountText(status.current_reward);
    $('difficulty').textContent=status.difficulty??'—'; $('next-difficulty').textContent=status.next_difficulty??'—';
    $('next-prune').textContent=`${status.next_prune_in??'—'} blocks`;
    $('chain-length').textContent=status.chain_length??chain.length;
    $('latest-checkpoint').textContent=status.latest_checkpoint_height===null?'None':`#${status.latest_checkpoint_height}`;
    pruneInterval=Number(status.prune_interval||10);
    const mining=!!status.mining_active;
    $('mining-status-tag').textContent=mining?'MINING':'STOPPED'; $('mining-status-tag').classList.toggle('active',mining);
    $('start-mine-btn').disabled=recovering||status.mining_enabled===false||mining; $('stop-mine-btn').disabled=!mining;
    renderMempool(mempool.transactions||[]);
    if(currentTab!=='transactions') renderTransactions(history,false);
    updateArchive(archive);
    await Promise.all([loadBlocks(false),loadMessageRewards()]);
    $('last-updated').textContent=`Updated ${new Date().toLocaleTimeString()}`;
  } catch(err) {
    $('status-dot').className='status-dot offline'; $('network-label').textContent='Node API unavailable';
    $('network-state').textContent='OFFLINE'; $('state-detail').textContent=err.message; $('last-updated').textContent=err.message;
  }
}

function updateArchive(data) {
  const enabled=!!data.enabled;
  $('archive-state').textContent=enabled?'ENABLED':'DISABLED';
  $('archive-state').classList.toggle('active',enabled);
  $('archive-toggle').textContent=enabled?'Disable archival node':'Enable archival node';
  $('archive-toggle').dataset.enabled=String(enabled);
  $('archive-size').textContent=data.file_size_bytes?`${(data.file_size_bytes/1024/1024).toFixed(2)} MB`:'0 MB';
  $('archive-range').textContent=data.first_height===null||data.first_height===undefined?'No blocks recorded':`#${data.first_height} → #${data.last_height}`;
  $('archive-note').textContent=data.complete_from_genesis?'Archive contains a continuous record from Genesis.':enabled?'Archive is active, but it does not contain a complete Genesis-to-tip history. Previously pruned blocks cannot be reconstructed automatically.':'Enable to preserve currently retained blocks and all future blocks. Existing archive data is preserved when disabled.';
}

function renderMempool(txs) {
  $('mempool-tag').textContent=`${txs.length} ITEM${txs.length===1?'':'S'}`;
  $('mempool-list').innerHTML=txs.length?txs.slice(0,8).map(tx=>`<div class="mempool-row"><button class="hash-button" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid,18,8))}</button><span>${amountText(tx.amount)}</span></div>`).join(''):'<p class="empty">No pending transactions.</p>';
  $('mempool-list').querySelectorAll('[data-txid]').forEach(b=>b.onclick=()=>openTransaction(b.dataset.txid));
}

async function loadBlocks(reset=false) {
  if(reset) blockOffset=0;
  const body=$('blocks-body');
  try {
    const p=new URLSearchParams({limit:String(BLOCK_SIZE),offset:String(blockOffset)}); if(blockQuery)p.set('q',blockQuery);
    const data=await api(`/api/blocks?${p}`);
    $('block-total').textContent=`${data.total} available`;
    $('explorer-count').textContent=`${data.total} BLOCK RECORDS`;
    const start=data.total?data.offset+1:0, end=Math.min(data.offset+data.blocks.length,data.total);
    $('blocks-page-label').textContent=`${start}–${end} of ${data.total}`;
    $('blocks-newer').disabled=blockOffset===0; $('blocks-older').disabled=blockOffset+data.blocks.length>=data.total;
    body.innerHTML=data.blocks.length?data.blocks.map(b=>`<tr><td><button class="table-link" data-block="${esc(b.height)}">#${esc(b.height)}</button></td><td><button class="hash-button" data-block="${esc(b.hash)}">${esc(shortHash(b.hash,20,8))}</button></td><td>${esc(b.transactions)}</td><td>${timeText(b.timestamp)}</td><td><span class="mini-tag ${b.canonical?'canonical':'archived'}">${b.canonical?'CANONICAL':'ARCHIVE'}</span>${b.height>0&&b.height%pruneInterval===0?' <span class="mini-tag checkpoint">CHECKPOINT</span>':''}</td></tr>`).join(''):'<tr><td colspan="5" class="empty">No matching blocks found.</td></tr>';
    body.querySelectorAll('[data-block]').forEach(b=>b.onclick=()=>openBlock(b.dataset.block));
  } catch(err) { body.innerHTML=`<tr><td colspan="5" class="empty">${esc(err.message)}</td></tr>`; }
}

async function loadTransactions(append=false) {
  try {
    const data=await api(`/api/transactions?limit=${TX_SIZE}&offset=${append?txOffset:0}`);
    renderTransactions(data,append);
  } catch(err) { $('transactions-body').innerHTML=`<tr><td colspan="6" class="empty">${esc(err.message)}</td></tr>`; }
}
function renderTransactions(data,append=false) {
  const rows=data.transactions||[];
  if(!append) txOffset=0;
  const html=rows.map(tx=>`<tr><td><button class="hash-button" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid,18,8))}</button></td><td><button class="table-link" data-address="${esc(tx.sender)}">${esc(shortHash(tx.sender,12,5))}</button></td><td><button class="table-link" data-address="${esc(tx.recipient)}">${esc(shortHash(tx.recipient,12,5))}</button></td><td>${amountText(tx.amount)}</td><td><button class="table-link" data-block="${esc(tx.block_height)}">#${esc(tx.block_height)}</button></td><td>${tx.confirmations===null?'Archive':esc(tx.confirmations)}</td></tr>`).join('');
  const body=$('transactions-body');
  if(!append) body.innerHTML=html||'<tr><td colspan="6" class="empty">No transaction records in available history.</td></tr>';
  else if(html) body.insertAdjacentHTML('beforeend',html);
  txOffset+=rows.length;
  $('tx-history-tag').textContent=`${data.total??txOffset} records`;
  $('tx-history-note').textContent=data.archive_enabled?'Includes retained blocks and this node’s local archive.':'Only retained blocks are available; enable archival before pruning to preserve future older history.';
  $('load-older-tx').hidden=txOffset>=(data.total??txOffset)||rows.length===0;
  body.querySelectorAll('[data-txid]').forEach(b=>b.onclick=()=>openTransaction(b.dataset.txid));
  body.querySelectorAll('[data-block]').forEach(b=>b.onclick=()=>openBlock(b.dataset.block));
  body.querySelectorAll('[data-address]').forEach(b=>b.onclick=()=>showAddress(b.dataset.address));
}

function showDialog(kind,title,html) {
  $('detail-eyebrow').textContent=kind.toUpperCase(); $('detail-title').textContent=title; $('detail-content').innerHTML=html;
  if(!$('detail-dialog').open) $('detail-dialog').showModal();
}
async function openBlock(identifier) {
  showDialog('BLOCK DETAILS',`Block ${identifier}`,'<p class="empty">Loading block details…</p>');
  try {
    const b=await api(`/api/block/${encodeURIComponent(identifier)}`);
    const fields=[['Height',`#${b.index}`],['Block hash',b.hash],['Previous hash',b.previous_hash],['Timestamp',timeText(b.timestamp)],['Difficulty',b.difficulty],['Nonce',b.nonce],['Accumulated work',b.cumulative_work],['Confirmations',b.confirmations??'Unavailable'],['Record source',b.source],['Canonical',b.canonical?'Yes':'No'],['Message fragments',(b.message_words||[]).join(' ')||'None'],['Message root',b.message_root||'—'],['Reward ledger root',b.message_reward_root||'—'],['State snapshot root',b.snapshot_root||'—']];
    let html=fields.map(([k,v])=>`<div class="detail-row"><span>${esc(k)}</span><code>${esc(v)}</code></div>`).join('');
    html+='<h3>Transactions in this block</h3>'+(b.transactions||[]).map(tx=>`<div class="detail-row"><span>${esc(tx.tx_type||tx.sender)} · ${amountText(tx.amount)}</span><button class="hash-button" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid,22,8))}</button></div>`).join('');
    $('detail-content').innerHTML=html||'<p class="empty">No transactions.</p>';
    $('detail-content').querySelectorAll('[data-txid]').forEach(x=>x.onclick=()=>openTransaction(x.dataset.txid));
  } catch(err) {$('detail-content').innerHTML=`<p class="notice notice-error">${esc(err.message)}</p>`;}
}
async function openTransaction(txid) {
  showDialog('TRANSACTION DETAILS',`Transaction ${shortHash(txid,10,6)}`,'<p class="empty">Loading transaction…</p>');
  try {
    const tx=await api(`/api/transaction/${encodeURIComponent(txid)}`);
    const kind=tx.tx_type==='MESSAGE_REWARD'?`OGENESIS message reward #${tx.statement_id}`:tx.sender==='COINBASE'?'Mining reward':'Ordinary transfer';
    const fields=[['Transaction hash',tx.txid],['Type',kind],['Sender',tx.sender],['Recipient',tx.recipient],['Amount',amountText(tx.amount)],['Transaction time',timeText(tx.timestamp)],['Block height',`#${tx.block_height}`],['Block hash',tx.block_hash],['Block time',timeText(tx.block_timestamp)],['Position in block',tx.transaction_index],['Confirmations',tx.confirmations??'Not available'],['Canonicality',tx.canonicality],['Record source',tx.source],['Public key',tx.public_key||'—'],['Signature',tx.signature||'—'],['Statement ID',tx.statement_id??'—'],['Completion block hash',tx.completion_block_hash||'—'],['H+5 block hash',tx.fifth_block_hash||'—']];
    $('detail-content').innerHTML=fields.map(([k,v])=>{
      if(k==='Sender'||k==='Recipient')return `<div class="detail-row"><span>${esc(k)}</span><button class="table-link" data-address="${esc(v)}">${esc(v)}</button></div>`;
      if(k==='Block height')return `<div class="detail-row"><span>${esc(k)}</span><button class="table-link" data-block="${esc(tx.block_height)}">${esc(v)}</button></div>`;
      if(k==='Block hash'&&tx.block_hash)return `<div class="detail-row"><span>${esc(k)}</span><button class="hash-button" data-block="${esc(tx.block_hash)}">${esc(v)}</button></div>`;
      return `<div class="detail-row"><span>${esc(k)}</span><code>${esc(v)}</code></div>`;
    }).join('');
    $('detail-content').querySelectorAll('[data-address]').forEach(b=>b.onclick=()=>{ $('detail-dialog').close(); showAddress(b.dataset.address); });
    $('detail-content').querySelectorAll('[data-block]').forEach(b=>b.onclick=()=>openBlock(b.dataset.block));
  } catch(err) {$('detail-content').innerHTML=`<p class="notice notice-error">${esc(err.message)}</p>`;}
}
async function showAddress(address,append=false) {
  switchTab('address'); $('explorer-query').value=address; currentAddress=address;
  if(!append)addressOffset=0;
  if(!append) $('address-result').innerHTML='<p class="empty">Loading address details…</p>';
  try {
    const d=await api(`/api/address/${encodeURIComponent(currentAddress)}?limit=${ADDRESS_SIZE}&offset=${addressOffset}`);
    const rows=(d.transactions||[]).map(tx=>`<tr><td><button class="hash-button" data-txid="${esc(tx.txid)}">${esc(shortHash(tx.txid,18,8))}</button></td><td>${esc(shortHash(tx.sender,12,5))}</td><td>${esc(shortHash(tx.recipient,12,5))}</td><td>${amountText(tx.amount)}</td><td><button class="table-link" data-block="${esc(tx.block_height)}">#${esc(tx.block_height)}</button></td></tr>`).join('');
    if(!append) $('address-result').innerHTML=`<div class="address-metrics"><div><small>ADDRESS</small><code>${esc(d.address)}</code></div><div><small>CONFIRMED</small><b>${amountText(d.balance)}</b></div><div><small>SPENDABLE</small><b>${amountText(d.spendable_balance)}</b></div><div><small>IMMATURE MINING</small><b>${amountText(d.immature_coinbase_balance)}</b></div><div><small>TRANSACTION RECORDS</small><b>${esc(d.transaction_count)}</b></div></div><div class="table-scroll"><table><thead><tr><th>TRANSACTION</th><th>FROM</th><th>TO</th><th>AMOUNT</th><th>BLOCK</th></tr></thead><tbody id="address-rows">${rows||'<tr><td colspan="5" class="empty">No available activity.</td></tr>'}</tbody></table></div><div class="pager"><button class="button button-quiet" id="address-more" type="button" ${d.transaction_count<=d.transactions.length?'hidden':''}>Load more activity</button><span>${d.archive_enabled?'Includes local archive records where available.':'Only retained history is available.'}</span></div>`;
    else if(rows)$('address-rows').insertAdjacentHTML('beforeend',rows);
    addressOffset+=d.transactions.length;
    const more=$('address-more');if(more){more.hidden=addressOffset>=d.transaction_count;more.onclick=()=>showAddress(currentAddress,true);}
    $('address-result').querySelectorAll('[data-txid]').forEach(b=>b.onclick=()=>openTransaction(b.dataset.txid));
    $('address-result').querySelectorAll('[data-block]').forEach(b=>b.onclick=()=>openBlock(b.dataset.block));
  } catch(err){$('address-result').innerHTML=`<p class="notice notice-error">${esc(err.message)}</p>`;}
}

async function loadMessageRewards() {
  try {
    const data=await api('/api/message-rewards');
    $('message-rewards-body').innerHTML=data.rewards.map(r=>`<tr><td>#${esc(r.statement_id)}</td><td>#${esc(r.completion_height)}</td><td>#${esc(r.key_available_height)}</td><td>#${esc(r.issuance_height)}</td><td><span class="mini-tag ${r.issued?'canonical':'checkpoint'}">${esc(r.status)}${r.issued?' · 500 OG':''}</span></td><td>${r.derived_address?`<code>${esc(r.derived_address)}</code>${r.reward_txid?`<br><button class="hash-button" data-txid="${esc(r.reward_txid)}">Reward transaction</button>`:''}${r.private_key?`<details class="key-details"><summary>Reveal private key</summary><code>${esc(r.private_key)}</code></details>`:''}`:'Not yet derived'}</td></tr>`).join('');
    $('message-rewards-body').querySelectorAll('[data-txid]').forEach(b=>b.onclick=()=>openTransaction(b.dataset.txid));
  } catch(err){$('message-rewards-body').innerHTML=`<tr><td colspan="6" class="empty">${esc(err.message)}</td></tr>`;}
}

$('refresh-btn').onclick=loadDashboard;
$('explorer-mode').onchange=()=>switchTab($('explorer-mode').value);
document.querySelectorAll('.explorer-tab').forEach(b=>b.onclick=()=>switchTab(b.dataset.tab));
$('explorer-search-form').onsubmit=(e)=>{e.preventDefault();const mode=$('explorer-mode').value,q=$('explorer-query').value.trim();if(!q)return;if(mode==='blocks'){blockQuery=q;switchTab('blocks');loadBlocks(true);}else if(mode==='transactions'){openTransaction(q);}else if(mode==='address'){showAddress(q);}};
$('explorer-clear').onclick=()=>{$('explorer-query').value='';blockQuery='';if(currentTab==='blocks')loadBlocks(true);else if(currentTab==='transactions')loadTransactions(false);else if(currentTab==='address')$('address-result').innerHTML='<p class="empty">Enter an address in the search bar above.</p>';};
$('blocks-newer').onclick=()=>{blockOffset=Math.max(0,blockOffset-BLOCK_SIZE);loadBlocks();};
$('blocks-older').onclick=()=>{blockOffset+=BLOCK_SIZE;loadBlocks();};
$('load-older-tx').onclick=()=>loadTransactions(true);
$('close-detail').onclick=()=>$('detail-dialog').close();
$('detail-dialog').addEventListener('click',e=>{if(e.target===$('detail-dialog'))$('detail-dialog').close();});
$('copy-address').onclick=async()=>{try{await navigator.clipboard.writeText($('address').textContent);$('copy-address').textContent='Copied';setTimeout(()=>$('copy-address').textContent='Copy',1200);}catch{notice('send-notice','Select and copy the address manually.',true);}};
$('send-form').onsubmit=async e=>{e.preventDefault();$('send-btn').disabled=true;try{const r=await api('/api/send',{method:'POST',body:JSON.stringify({recipient:$('recipient').value.trim(),amount:Number($('amount').value)})});notice('send-notice',`Transaction broadcast. ID: ${r.txid}`);$('send-form').reset();await loadDashboard();}catch(err){notice('send-notice',err.message,true);}finally{$('send-btn').disabled=false;}};
$('start-mine-btn').onclick=async()=>{try{await api('/api/mining/start',{method:'POST',body:'{}'});notice('mine-notice','Continuous mining started.');await loadDashboard();}catch(err){notice('mine-notice',err.message,true);}};
$('stop-mine-btn').onclick=async()=>{try{await api('/api/mining/stop',{method:'POST',body:'{}'});notice('mine-notice','Mining stopped.');await loadDashboard();}catch(err){notice('mine-notice',err.message,true);}};
$('archive-toggle').onclick=async()=>{const enabled=$('archive-toggle').dataset.enabled!=='true';$('archive-toggle').disabled=true;try{const result=await api('/api/archive/toggle',{method:'POST',body:JSON.stringify({enabled})});updateArchive(result);notice('archive-notice',enabled?'Archival recording enabled. Retained blocks were copied where available; future blocks will be archived.':'Archival recording disabled. Existing archive file was preserved.');}catch(err){notice('archive-notice',err.message,true);}finally{$('archive-toggle').disabled=false;}};
$('reward-calc-form').onsubmit=async e=>{e.preventDefault();const btn=$('calculate-reward-btn'),out=$('reward-calc-result');btn.disabled=true;btn.textContent='Calculating…';out.innerHTML='<div class="result-placeholder">Calculating deterministic key material…</div>';try{const result=await api('/api/message-rewards/calculate',{method:'POST',body:JSON.stringify({completion_block_hash:$('reward-completion-hash').value.trim(),fifth_block_hash:$('reward-fifth-hash').value.trim()})});out.innerHTML=`<div class="result-label">DERIVED OGENESIS REWARD ADDRESS</div><code class="result-value">${esc(result.derived_address)}</code><div class="result-label">PUBLIC KEY</div><code class="result-value">${esc(result.public_key)}</code><div class="result-label">PUBLIC-BY-DESIGN PRIVATE KEY</div><code class="result-value secret-value">${esc(result.private_key)}</code><p class="result-warning">${esc(result.warning)}</p>`;}catch(err){out.innerHTML=`<div class="notice notice-error">${esc(err.message)}</div>`;}finally{btn.disabled=false;btn.textContent='Calculate reward address and key';}};

loadDashboard();
setInterval(loadDashboard,15000);
