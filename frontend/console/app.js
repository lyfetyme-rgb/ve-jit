// Store Console — same-origin by default; config.js can inject an API base for static hosting.
// eslint-disable-next-line no-undef
const API_BASE = (typeof window !== 'undefined' && window.VEJIT_API_BASE) ? window.VEJIT_API_BASE.replace(/\/+$/, '') : '';

function api(path) {
  if (/^https?:\/\//i.test(path)) return path;
  return API_BASE + path;
}

async function json(path, options) {
  const opts = {
    ...(options || {}),
    headers: { ...((options || {}).headers || {}), ...window.VEJIT_AUTH.headers() },
  };
  const response = await fetch(api(path), opts);
  if (response.status === 401) {
    window.VEJIT_AUTH.clearToken();
    throw new Error("Session expired or missing — use Sign in");
  }
  const body = await response.json();
  if (!response.ok) throw new Error(body.detail ? JSON.stringify(body.detail) : JSON.stringify(body));
  return body;
}

const state = { tenants: [], stores: [], tenantId: '', storeId: '', actor: 'store-manager', view: 'overview', freshness: null };
const $ = (id) => document.getElementById(id);

async function boot() {
  if (!window.VEJIT_AUTH.getToken()) {
    const ok = await window.VEJIT_AUTH.login();
    if (!ok) throw new Error('Sign-in required');
  }
  const me = await json('/api/v1/auth/me');
  state.actor = me.subject;
  $('actorInput').value = me.subject;

  const catalog = await json('/api/v1/console/catalog');
  state.tenants = catalog.tenants;
  state.stores = catalog.stores;
  $('tenantSelect').innerHTML = state.tenants.map(t => `<option value="${t.tenant_id}">${t.name} (${t.vertical})</option>`).join('');
  state.tenantId = state.tenants[0]?.tenant_id || '';
  $('tenantSelect').value = state.tenantId;
  applyTenant();
  wire();
  await refreshAll();
}

function applyTenant() {
  const stores = state.stores.filter(s => s.tenant_id === state.tenantId);
  $('storeSelect').innerHTML = stores.map(s => `<option value="${s.store_id}">${s.name}</option>`).join('');
  state.storeId = stores[0]?.store_id || '';
  updateArch();
}

function updateArch() {
  const store = state.stores.find(s => s.store_id === state.storeId);
  $('storeArch').textContent = store ? `${store.architecture} · ${store.channel}` : '—';
}

function wire() {
  $('tenantSelect').addEventListener('change', (e) => { state.tenantId = e.target.value; applyTenant(); refreshAll(); });
  $('storeSelect').addEventListener('change', (e) => { state.storeId = e.target.value; updateArch(); refreshAll(); });
  $('actorInput').addEventListener('change', (e) => { state.actor = e.target.value || 'store-manager'; });
  document.querySelectorAll('.tab').forEach(tab => tab.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
    tab.classList.add('active');
    state.view = tab.dataset.view;
    $('view-' + state.view).classList.add('active');
    if (state.view === 'sales') loadOrders();
    if (state.view === 'freshness') loadFreshness();
    if (state.view === 'claude') loadClaudeStatus();
  }));
  $('refreshInventory').addEventListener('click', loadInventory);
  $('refreshFreshness').addEventListener('click', loadFreshness);
  $('wasteForm').addEventListener('submit', submitWaste);
  $('ruleForm').addEventListener('submit', submitRule);
  $('wasteLot').addEventListener('change', (e) => {
    const option = e.target.selectedOptions[0];
    if (option && option.dataset.sku) $('wasteSku').value = option.dataset.sku;
  });
  $('refreshRecs').addEventListener('click', loadRecommendations);
  $('refreshClaudeStatus').addEventListener('click', loadClaudeStatus);
  $('claudeForm').addEventListener('submit', submitClaude);
  $('refreshAudit').addEventListener('click', loadAudit);
  $('addLine').addEventListener('click', addSaleLine);
  $('submitSale').addEventListener('click', submitSale);
}

async function refreshAll() {
  await Promise.all([loadOverview(), loadInventory(), loadRecommendations(), loadAudit(), loadContext(), loadFreshness()]);
}

function scoped() { return `tenant_id=${encodeURIComponent(state.tenantId)}&store_id=${encodeURIComponent(state.storeId)}`; }

async function loadOverview() {
  const d = await json('/api/v1/console/overview?' + scoped());
  $('kpis').innerHTML = [
    ['SKUs', d.skus], ['On hand units', d.on_hand_units], ['Low stock', d.low_stock_skus],
    ['Open recs', d.open_recommendations], ['Orders', d.orders], ['Sales total', '$' + d.sales_total.toFixed(2)],
  ].map(([label, value]) => `<div class="kpi"><span>${label}</span><strong>${value}</strong></div>`).join('');
  $('govRule').textContent = d.governance_rule;
}

async function loadInventory() {
  const d = await json('/api/v1/console/inventory?' + scoped());
  const tbody = $('inventoryTable').querySelector('tbody');
  tbody.innerHTML = d.items.map(i => `<tr><td>${i.sku}</td><td>${i.name}</td><td>${i.on_hand}</td><td>${i.reorder_point}</td><td><span class="pill ${i.status.toLowerCase()}">${i.status}</span></td></tr>`).join('') || '<tr><td colspan="5">No items</td></tr>';
}

function money(value) {
  return '$' + Number(value || 0).toFixed(2);
}

async function loadFreshness() {
  try {
    const d = await json('/api/v1/console/freshness?' + scoped());
    state.freshness = d;
    const s = d.summary;
    $('freshKpis').innerHTML = [
      ['At-risk value', money(s.at_risk_value)],
      ['Expired units', s.expired_units],
      ['Critical (≤2d) units', s.critical_units],
      ['Waste cost (30d)', money(d.waste.total_estimated_cost)],
      ['Lots tracked', s.lots],
    ].map(([label, value]) => `<div class="kpi"><span>${label}</span><strong>${value}</strong></div>`).join('');

    const tbody = $('freshnessTable').querySelector('tbody');
    tbody.innerHTML = d.lots.map(l => `<tr>
      <td>${l.sku}</td><td>${l.lot_code}</td><td>${l.quantity_remaining}</td><td>${money(l.value)}</td>
      <td>${l.expiration_date}</td><td>${l.days_to_expiry}</td>
      <td><span class="pill ${l.bucket}">${l.suggested_action}</span></td>
      <td><button class="secondary" data-log-lot="${l.lot_id}" data-sku="${l.sku}" data-qty="${l.quantity_remaining}">Log</button></td>
    </tr>`).join('') || '<tr><td colspan="8">No lots in this window.</td></tr>';

    $('wasteLot').innerHTML = '<option value="">Auto — oldest lot first</option>' + d.lots.map(l =>
      `<option value="${l.lot_id}" data-sku="${l.sku}">${l.lot_code} · ${l.sku} · ${l.quantity_remaining} left</option>`
    ).join('');

    $('wasteSummary').innerHTML = Object.entries(d.waste.by_reason).map(([reason, row]) =>
      `<div class="kv"><span>${reason}</span><strong>${row.units} units · ${money(row.estimated_cost)}</strong></div>`
    ).join('') || '<p class="muted">No waste logged in the last 30 days.</p>';

    $('ruleList').innerHTML = d.rules.map(r => {
      const target = r.sku ? `SKU ${r.sku}` : r.category ? `Category ${r.category}` : 'Default';
      const scope = r.store_id ? `Store ${r.store_id}` : 'Chain-wide';
      return `<div class="rec"><strong>${target}</strong> <span class="pill ok">${scope}</span>
        <p class="muted">${r.shelf_life_days}d shelf life · receipt ≥ ${r.min_remaining_at_receipt_days}d · sale ≥ ${r.min_remaining_at_sale_days}d · markdown after ${r.markdown_after_days}d · ${r.track_lots ? 'lots on' : 'lots off'}</p></div>`;
    }).join('') || '<p class="muted">No rules yet. Add one to start tracking expiration risk.</p>';

    tbody.querySelectorAll('[data-log-lot]').forEach(button => button.addEventListener('click', () => {
      $('wasteLot').value = button.dataset.logLot;
      $('wasteSku').value = button.dataset.sku;
      $('wasteQty').value = button.dataset.qty;
      $('wasteNotes').focus();
    }));
  } catch (err) {
    // A static frontend can deploy before the API. Degrade this tab only,
    // rather than failing the whole console boot.
    $('freshKpis').innerHTML = `<p class="error">Freshness unavailable: ${String(err.message || err)}</p>`;
  }
}

async function submitWaste(event) {
  event.preventDefault();
  const lotId = $('wasteLot').value;
  const body = {
    tenant_id: state.tenantId,
    store_id: state.storeId,
    sku: $('wasteSku').value.trim(),
    quantity: parseInt($('wasteQty').value, 10),
    reason: $('wasteReason').value,
    disposition: $('wasteDisposition').value,
    notes: $('wasteNotes').value.trim() || null,
    event_id: 'console-waste-' + Date.now() + '-' + Math.random().toString(16).slice(2, 8),
    actor: state.actor,
  };
  if (lotId) body.lot_id = parseInt(lotId, 10);
  if (!body.sku || !body.quantity) { $('wasteResult').textContent = 'SKU and quantity are required.'; return; }
  try {
    const d = await json('/api/v1/console/freshness/waste', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
    });
    $('wasteResult').textContent = JSON.stringify(d, null, 2);
    $('wasteQty').value = 1;
    $('wasteNotes').value = '';
    await Promise.all([loadFreshness(), loadInventory(), loadOverview(), loadAudit()]);
  } catch (err) {
    $('wasteResult').textContent = String(err.message || err);
  }
}

async function submitRule(event) {
  event.preventDefault();
  const targetType = $('ruleTargetType').value;
  const target = $('ruleTarget').value.trim();
  if (!target) { $('ruleResult').textContent = 'Enter a category or SKU.'; return; }
  const body = {
    tenant_id: state.tenantId,
    actor: state.actor,
    store_id: $('ruleScope').value === 'store' ? state.storeId : null,
    shelf_life_days: parseInt($('ruleDays').value, 10),
    min_remaining_at_receipt_days: parseInt($('ruleReceipt').value, 10),
    min_remaining_at_sale_days: parseInt($('ruleSale').value, 10),
    markdown_after_days: parseInt($('ruleMarkdown').value, 10),
    track_lots: $('ruleTrackLots').checked,
  };
  body[targetType] = target;
  try {
    const d = await json('/api/v1/console/freshness/rules', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
    });
    $('ruleResult').textContent = JSON.stringify(d, null, 2);
    await loadFreshness();
  } catch (err) {
    $('ruleResult').textContent = String(err.message || err);
  }
}

async function loadRecommendations() {
  const d = await json('/api/v1/console/recommendations?' + scoped());
  $('recList').innerHTML = d.recommendations.map(r => {
    const canApprove = r.status === 'PROPOSED';
    const canExecute = r.status === 'APPROVED';
    return `<div class="rec"><div><strong>${r.uid}</strong> · ${r.kind} · <span class="pill ${r.status.toLowerCase()}">${r.status}</span></div>
      <p>${r.summary}</p><p class="muted">confidence ${(r.confidence * 100).toFixed(0)}% · approved by ${r.approved_by || '—'} · executed by ${r.executed_by || '—'}</p>
      <div>${canApprove ? `<button data-approve="${r.uid}">Approve</button>` : ''}
      ${canExecute ? `<button data-execute="${r.uid}">Execute (Operations)</button>` : ''}</div></div>`;
  }).join('') || '<p class="muted">No recommendations for this store.</p>';

  $('recList').querySelectorAll('[data-approve]').forEach(b => b.addEventListener('click', async () => {
    await json(`/api/v1/console/recommendations/${b.dataset.approve}/approve`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ actor: state.actor, tenant_id: state.tenantId, note: 'Approved in Store Console' })
    });
    await loadRecommendations();
  }));
  $('recList').querySelectorAll('[data-execute]').forEach(b => b.addEventListener('click', async () => {
    await json(`/api/v1/console/recommendations/${b.dataset.execute}/execute`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ actor: state.actor, tenant_id: state.tenantId, note: 'Executed in Store Console' })
    });
    await Promise.all([loadRecommendations(), loadAudit(), loadInventory()]);
  }));
}

async function loadClaudeStatus() {
  const target = $('claudeStatus');
  try {
    const d = await json('/api/v1/intelligence/claude/status');
    target.innerHTML = '';
    const pill = document.createElement('span');
    pill.className = 'pill ' + (d.configured ? 'ok' : 'warning');
    pill.textContent = d.configured ? 'Configured' : 'Not configured (' + d.readiness + ')';
    const text = document.createElement('span');
    text.textContent = ` · ${d.provider} ${d.model} · ${d.api_version} · advisory only, no tools, never executes business actions.`;
    target.append(pill, text);
    if (!d.configured) {
      const setup = document.createElement('p');
      setup.className = 'note';
      setup.textContent = d.setup || 'Set ANTHROPIC_API_KEY on the API service.';
      target.append(setup);
    }
  } catch (err) {
    target.textContent = 'Claude status unavailable: ' + String(err.message || err);
  }
}

async function submitClaude(event) {
  event.preventDefault();
  const question = $('claudeQuestion').value.trim();
  const answer = $('claudeAnswer');
  const recs = $('claudeRecommendations');
  const meta = $('claudeMeta');
  const button = $('askClaude');
  if (!question) { answer.textContent = 'Enter a question first.'; return; }
  button.disabled = true;
  answer.textContent = 'Asking Claude (advisory only)…';
  recs.innerHTML = '';
  meta.textContent = '';
  try {
    const d = await json('/api/v1/intelligence/claude/advise', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        tenant_id: state.tenantId, store_id: state.storeId,
        question, persist_recommendations: true,
      }),
    });
    // Claude text is untrusted model output: render only through textContent.
    answer.textContent = d.answer || '';
    const note = document.createElement('p');
    note.className = 'note';
    note.textContent = d.governance || '';
    answer.append(note);

    if (!Array.isArray(d.recommendations) || !d.recommendations.length) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = 'Claude returned no recommendations for this snapshot.';
      recs.append(empty);
    } else {
      d.recommendations.forEach(r => {
        const card = document.createElement('div');
        card.className = 'rec';
        const title = document.createElement('strong');
        title.textContent = `${r.kind} · ${r.subject_type}: ${r.subject_id}`;
        const pill = document.createElement('span');
        pill.className = 'pill ' + (r.persisted ? 'ok' : 'warning');
        pill.textContent = r.status + (r.persisted ? ' · saved' : (r.duplicate_of ? ' · duplicate' : ' · not saved'));
        const summary = document.createElement('p');
        summary.textContent = r.summary;
        const detail = document.createElement('p');
        detail.className = 'muted';
        detail.textContent = `confidence ${Math.round((Number(r.confidence) || 0) * 100)}%` + (r.uid ? ` · ${r.uid}` : '');
        card.append(title, ' ', pill, summary, detail);
        if (r.rationale) {
          const why = document.createElement('p');
          why.className = 'muted';
          why.textContent = r.rationale;
          card.append(why);
        }
        if (r.recommended_action) {
          const pre = document.createElement('pre');
          pre.className = 'result';
          pre.textContent = JSON.stringify(r.recommended_action, null, 2);
          card.append(pre);
        }
        recs.append(card);
      });
    }
    meta.textContent = JSON.stringify({
      model: d.model, advisory_only: d.advisory_only,
      executes_business_actions: d.executes_business_actions,
      recommendations_created: d.recommendations_created,
      recommendations_duplicate: d.recommendations_duplicate,
      recommendations_invalid: d.recommendations_invalid,
      context_summary: d.context_summary, usage: d.usage,
    }, null, 2);
    await Promise.all([loadRecommendations(), loadOverview()]);
  } catch (err) {
    const message = String(err.message || err);
    answer.textContent = 'Claude advisor unavailable: ' + message +
      (message.includes('503') ? ' — set ANTHROPIC_API_KEY on the API service (Render environment), never in the frontend.' : '');
  } finally {
    button.disabled = false;
  }
}

function addSaleLine() {
  const div = document.createElement('div');
  div.className = 'sale-line';
  div.innerHTML = '<input placeholder="SKU" value="" class="sku" /> <input type="number" min="1" value="1" class="qty" />';
  $('saleLines').appendChild(div);
}

async function submitSale() {
  const lines = [...document.querySelectorAll('.sale-line')].map(l => ({
    sku: l.querySelector('.sku').value.trim(), quantity: parseInt(l.querySelector('.qty').value, 10)
  })).filter(l => l.sku && l.quantity > 0);
  if (!lines.length) { $('saleResult').textContent = 'Add at least one line.'; return; }
  try {
    const d = await json('/api/v1/console/orders', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tenant_id: state.tenantId, store_id: state.storeId, channel: 'pos', lines,
                             client_order_id: 'console-' + Date.now() })
    });
    $('saleResult').textContent = JSON.stringify(d, null, 2);
    $('saleLines').innerHTML = '';
    addSaleLine();
    await Promise.all([loadInventory(), loadOverview(), loadOrders()]);
  } catch (err) {
    $('saleResult').textContent = String(err.message || err);
  }
}

async function loadOrders() {
  try {
    const d = await json('/api/v1/console/audit?' + scoped());
    $('recentOrders').textContent = JSON.stringify(d.ledger.slice(0, 10), null, 2);
  } catch (err) { $('recentOrders').textContent = String(err.message || err); }
}

async function loadAudit() {
  const d = await json('/api/v1/console/audit?' + scoped());
  $('ledgerList').textContent = JSON.stringify(d.ledger.slice(0, 25), null, 2);
  $('actionList').textContent = JSON.stringify(d.authorized_actions, null, 2);
}

async function loadContext() {
  const [planes, pci, bengal] = await Promise.all([
    json('/api/v1/planes'), json('/api/v1/compliance/pci-scope'), json('/api/v1/assurance/bengal/status')
  ]);
  $('planes').textContent = JSON.stringify(planes.planes.map(p => ({ id: p.id, owns: p.owns, responsibility: p.primary_responsibility })), null, 2);
  $('assurance').textContent = JSON.stringify({
    pci_scope: pci.scope, pci_statement: pci.statement,
    bengal_method: bengal.method_version, bengal_protocol: bengal.protocol_version,
    bengal_observation_only: bengal.observation_only
  }, null, 2);
  $('posture').innerHTML = `<p class="pill ok">PCI ${pci.scope}</p><p class="note">${pci.statement}</p>
    <p class="note">BENGAL ${bengal.method_version} · ${bengal.modes.length} modes · observation only</p>`;
}

addSaleLine();
boot().catch(err => { document.body.innerHTML = '<p class="error">Store Console failed to load: ' + String(err.message || err) + '</p>'; });
