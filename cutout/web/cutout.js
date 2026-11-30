'use strict';

const el = id => document.getElementById(id);
let sources = [];
let refreshingSources = false;
let recoveryEntries = [];
let directOpenV3RepairEntries = [];
let refreshingQueue = false;

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {cache: 'no-store'} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) {
    const error = Error(result.error || '本地服务请求失败');
    error.status = response.status;
    throw error;
  }
  return result;
}

function labelText(value) {
  if (typeof value === 'string') return value.trim();
  if (value && typeof value === 'object') return labelText(value.name || value.title || value.label);
  return '';
}

function mediaName(item) {
  const country = labelText(item.market || item.country);
  const product = labelText(item.product || item.product_name || item.keyword);
  const video = labelText(item.video_id);
  const name = labelText(item.name || item.source_name);
  const parts = [country, product, video ? `视频 ${video}` : '', name].filter(Boolean);
  return [...new Set(parts)].join(' · ') || item.id || item.media_id || '未命名素材';
}

function renderSources() {
  const list = el('sources');
  list.replaceChildren();
  if (!sources.length) list.textContent = '暂无已核验原片。通过采集规则并完成身份核验的原片会显示在这里。';
  for (const source of sources) {
    const row = document.createElement('div');
    row.className = 'row';
    const text = document.createElement('span');
    text.textContent = mediaName(source);
    row.append(text);
    list.append(row);
  }
}

function recoveryLabel(entry) {
  const name = labelText(entry.display_name || entry.source_name);
  const job = labelText(entry.job_id);
  return [name || `队列项 ${entry.id || '未登记'}`, job ? `中断作业 ${job}` : '中断作业未登记'].join(' · ');
}

function isRecoveryBlocked(entry) {
  return entry && entry.status === 'recovery_blocked' && entry.recovery_required === true
    && typeof entry.id === 'string' && typeof entry.job_id === 'string';
}

function isDirectOpenV3Repairable(entry) {
  return entry && entry.direct_open_draft_receipt_v3_repair_eligible === true
    && typeof entry.id === 'string' && typeof entry.job_id === 'string';
}

async function resumeImport(entry, button) {
  if (!isRecoveryBlocked(entry)) return;
  const status = el('recovery-status');
  button.disabled = true;
  status.textContent = '正在登记一次性重新导入…';
  try {
    const result = await request(`api/matting-queue/${encodeURIComponent(entry.id)}/resume-import`, {
      job_id: entry.job_id,
      automated_handoff: true,
    });
    status.textContent = `已重新排队：${result.job_id}。该项不会在服务重启后自动重放。`;
    await refreshQueue();
  } catch (error) {
    status.textContent = `无法恢复导入：${error.message}`;
    button.disabled = false;
  }
}

async function repairDirectOpenV3(entry, button) {
  if (!isDirectOpenV3Repairable(entry)) return;
  const status = el('recovery-status');
  button.disabled = true;
  status.textContent = '正在登记一次性剪映直开草稿回执修复…';
  try {
    const result = await request(`api/matting-queue/${encodeURIComponent(entry.id)}/retry-direct-open-draft-receipt-v3`, {
      job_id: entry.job_id,
      automated_handoff: true,
      import_strategy_revision: 'direct-open-draft-receipt-v3',
    });
    status.textContent = `已按直开草稿回执 v3 策略重新排队：${result.job_id}。不会重复恢复。`;
    await refreshQueue();
  } catch (error) {
    status.textContent = `无法应用直开草稿回执修复：${error.message}`;
    button.disabled = false;
  }
}

function renderRecovery() {
  const list = el('recovery');
  list.replaceChildren();
  if (!recoveryEntries.length && !directOpenV3RepairEntries.length) {
    list.textContent = '没有需要人工确认的中断导入。';
    return;
  }
  for (const entry of recoveryEntries) {
    const row = document.createElement('div');
    row.className = 'row';
    const text = document.createElement('span');
    text.textContent = recoveryLabel(entry);
    const resume = document.createElement('button');
    resume.type = 'button';
    resume.className = 'primary';
    resume.textContent = '确认重新导入（仅一次）';
    resume.onclick = () => resumeImport(entry, resume);
    row.append(text, resume);
    list.append(row);
  }
  for (const entry of directOpenV3RepairEntries) {
    const row = document.createElement('div');
    row.className = 'row';
    const text = document.createElement('span');
    text.textContent = `${recoveryLabel(entry)} · 直开草稿回执中断；可使用已验证的直接导入修复一次`;
    const repair = document.createElement('button');
    repair.type = 'button';
    repair.className = 'primary';
    repair.textContent = '一键修复：剪映直开草稿回执 v3（仅一次）';
    repair.onclick = () => repairDirectOpenV3(entry, repair);
    row.append(text, repair);
    list.append(row);
  }
}

async function refreshEngine() {
  const status = el('engine-status');
  if (!status) return;
  try {
    const health = await request('api/health');
    const engine = health.engine || {};
    const engineReady = engine.id === 'jianying-ui-rpa'
      && engine.execution_ready === true
      && engine.review_required === false
      && engine.automatic_handoff_after_alpha_quality_gate === true;
    const rootsMatch = typeof health.data_root === 'string' && typeof health.approved_root === 'string';
    status.textContent = engineReady
      ? `当前执行器：剪映智能抠像 · 精细；启动后 10 分钟自动导出${rootsMatch ? '；自动交接路径已确认' : ''}。`
      : `剪映精细抠像暂不可入队：${engine.reason || '执行器或 Alpha 能力未就绪'}。`;
  } catch (error) {
    status.textContent = `无法核对剪映执行器：${error.message}`;
  }
}

async function refreshSources(manual = false) {
  if (refreshingSources) return;
  refreshingSources = true;
  try {
    const result = await request('api/handoff');
    sources = Array.isArray(result.media) ? result.media : [];
    if (manual) el('sources-status').textContent = `已同步 ${sources.length} 条已核验原片。`;
    renderSources();
  } catch (error) {
    el('sources-status').textContent = `素材同步失败：${error.message}`;
  } finally {
    refreshingSources = false;
  }
}

async function refreshQueue() {
  if (refreshingQueue) return;
  refreshingQueue = true;
  try {
    const result = await request('api/matting-queue');
    const entries = Array.isArray(result.entries) ? result.entries : [];
    recoveryEntries = entries.filter(isRecoveryBlocked);
    directOpenV3RepairEntries = entries.filter(isDirectOpenV3Repairable);
    renderRecovery();
  } catch (error) {
    el('recovery-status').textContent = `无法读取中断导入：${error.message}`;
  } finally {
    refreshingQueue = false;
  }
}

el('refresh').onclick = () => refreshSources(true);

Promise.all([refreshEngine(), refreshSources(), refreshQueue()]);
setInterval(refreshEngine, 15000);
setInterval(refreshSources, 5000);
setInterval(refreshQueue, 5000);
