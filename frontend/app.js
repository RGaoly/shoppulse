const $ = id => document.getElementById(id);
const channels = {offline:'线下', meituan:'美团外卖', taobao_flash:'淘宝闪购', douyin:'抖音核销'};
const sandbox = {store_id:'sandbox_store', data_mode:'sandbox', start_date:'2026-11-23', end_date:'2026-11-29'};
let current = sandbox;
let merchant = JSON.parse(localStorage.getItem('shoppulse_import') || 'null');
let busy = false;
let snapshot = '';
let agentSessionId = null;
const llmPresets = {
  deepseek: { model: 'deepseek-flash', base_url: 'https://api.deepseek.com' },
  doubao: { model: 'doubao-1-5-pro-32k-250115', base_url: 'https://ark.cn-beijing.volces.com/api/v3' },
  qwen: { model: 'qwen-plus', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1' },
  zhipu: { model: 'glm-4-plus', base_url: 'https://open.bigmodel.cn/api/paas/v4' },
  kimi: { model: 'moonshot-v1-8k', base_url: 'https://api.moonshot.cn/v1' },
  custom: { model: '', base_url: '' },
};
let llmConfig = JSON.parse(sessionStorage.getItem('shoppulse_llm') || 'null');
let serverLlm = { configured: false, provider: null, model: null };
const llmErrorSourceLabels = {
  upstream_llm: '上游模型接口错误',
  proxy_or_network: '网络或代理异常',
  app_validation: '本地配置校验失败',
  app_internal: '应用内部错误',
};
function updateLlmBadge() {
  const b = $('llmBadge');
  if (!b) return;
  if (llmConfig && llmConfig.api_key) {
    b.textContent = 'AI · ' + (llmConfig.model || llmConfig.provider);
    b.className = 'badge ok';
  } else if (serverLlm.configured) {
    b.textContent = 'AI · ' + (serverLlm.model || serverLlm.provider) + '（.env）';
    b.className = 'badge ok';
  } else {
    b.textContent = '规则引擎（降级模式）';
    b.className = 'badge info';
  }
}
async function syncLlmStatus() {
  try {
    const d = await api('/api/llm/providers');
    serverLlm = {
      configured: Boolean(d.server_configured),
      provider: d.server_provider || null,
      model: d.server_model || null,
    };
    if (!llmConfig && serverLlm.configured) {
      if (serverLlm.provider && llmPresets[serverLlm.provider]) {
        $('llmProvider').value = serverLlm.provider;
        $('llmBaseUrl').value = llmPresets[serverLlm.provider].base_url;
      }
      if (serverLlm.model) $('llmModel').value = serverLlm.model;
      $('llmOut').textContent = '已检测到本地 .env 模型配置（' + (serverLlm.model || serverLlm.provider) + '），可直接对话或点击“测试连通性”。';
    }
    updateLlmBadge();
  } catch (_) {}
}
function readLlmForm() {
  return {
    provider: $('llmProvider').value,
    api_key: $('llmKey').value.trim(),
    model: $('llmModel').value.trim(),
    base_url: $('llmBaseUrl').value.trim(),
  };
}
function saveLlmConfig() {
  const cfg = readLlmForm();
  if (!cfg.api_key && !serverLlm.configured) {
    $('llmOut').textContent = '请先粘贴 API Key，或在本地 .env 中配置 DEEPSEEK_API_KEY 后重启服务。';
    return;
  }
  if (!cfg.model || !cfg.base_url) { $('llmOut').textContent = '请填写模型名和 Base URL。'; return; }
  llmConfig = cfg;
  sessionStorage.setItem('shoppulse_llm', JSON.stringify(cfg));
  updateLlmBadge();
  $('llmOut').textContent = cfg.api_key
    ? '已切换到 AI 模式：' + cfg.provider + ' / ' + cfg.model + '（Key 仅保存在当前标签页会话中）。'
    : '正在使用本地 .env 的模型与服务地址；页面不能覆盖服务端配置。';
}
function clearLlmConfig() {
  llmConfig = null;
  sessionStorage.removeItem('shoppulse_llm');
  $('llmKey').value = '';
  updateLlmBadge();
  $('llmOut').textContent = serverLlm.configured
    ? '已清除页面临时 Key，当前继续使用本地 .env 配置（' + (serverLlm.model || serverLlm.provider) + '）。'
    : '已清除 API Key，恢复确定性规则降级模式。';
}
function testLlm() {
  return perform(async () => {
    const cfg = readLlmForm();
    const payload = (cfg.api_key || cfg.model || cfg.base_url) ? cfg : null;
    const d = await post('/api/llm/test', payload);
    if (d.ok) {
      const reqInfo = d.request_id ? '，请求 ID: ' + d.request_id : '';
      $('llmOut').textContent = '连通成功：' + d.model + '（HTTP ' + (d.http_status || 200) + '，耗时 ' + d.latency_ms + ' ms' + reqInfo + '）';
      if (cfg.api_key || serverLlm.configured) {
        llmConfig = cfg;
        sessionStorage.setItem('shoppulse_llm', JSON.stringify(cfg));
        updateLlmBadge();
      }
    } else {
      const srcLabel = llmErrorSourceLabels[d.error_source] || '连接失败';
      const reqInfo = d.request_id ? ' [request_id=' + d.request_id + ']' : '';
      $('llmOut').textContent = srcLabel + '：' + (d.error || '请检查 Key、模型名与网络') + reqInfo;
    }
  }, 'llmOut', '正在测试模型连通性…');
}
const money = fen => {
  if (fen == null) return '还没数';
  const yuan = fen / 100;
  const text = Math.abs(yuan).toFixed(2);
  return yuan < 0 ? '−¥' + text : '¥' + text;
};
const percent = n => n == null ? '不可计算' : (n * 100).toFixed(2) + '%';
function node(tag, value, cls) {
  const el = document.createElement(tag);
  if (value != null) el.textContent = value;
  if (cls) el.className = cls;
  return el;
}
function collectFields(title, labels, defaults = []) {
  const dialog = document.createElement('dialog');
  const form = document.createElement('form');
  form.method = 'dialog';
  form.append(node('h3', title));
  const inputs = labels.map((label, index) => {
    const row = node('label', null, 'field-row');
    const input = document.createElement('input');
    input.required = true;
    input.value = defaults[index] ?? '';
    row.append(node('span', label), input);
    form.append(row);
    return input;
  });
  const submit = node('button', '提交', 'btn sm');
  submit.value = 'submit';
  const cancel = node('button', '取消', 'btn sm');
  cancel.type = 'button';
  cancel.onclick = () => dialog.close();
  form.append(submit, cancel);
  dialog.append(form);
  document.body.append(dialog);
  return new Promise(resolve => {
    dialog.onclose = () => {
      const values = dialog.returnValue === 'submit' ? inputs.map(input => input.value.trim()) : null;
      dialog.remove();
      resolve(values);
    };
    dialog.showModal();
  });
}
function setViewMode(mode) {
  document.body.classList.toggle('lab-mode', mode === 'lab');
  $('btnOwnerMode').classList.toggle('active', mode === 'owner');
  $('btnLabMode').classList.toggle('active', mode === 'lab');
}
function switchTab(idx, el) {
  document.querySelectorAll('.tabs button').forEach(b => b.classList.toggle('active', b === el));
  document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === 'tab' + idx));
}
function number(id, min=0, max=1e9, optional=false, integer=false) {
  const el = $(id);
  if (optional && !el.value && !el.validity.badInput) return null;
  const n = el.valueAsNumber;
  if (!Number.isFinite(n) || n < min || n > max || (integer && !Number.isInteger(n))) {
    el.focus();
    throw Error((el.closest('.field-row')?.querySelector('span')?.textContent || '数量') + '输入无效，请检查取值范围。');
  }
  return n;
}
async function api(path, options) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), path === '/api/chat' ? 65000 : 30000);
  try {
    const r = await fetch(path, {...options,signal:controller.signal,cache:'no-store'});
    let d;
    try { d = await r.json(); } catch {
      if (r.status === 502 || r.status === 503 || r.status === 504) {
        throw Error('代理/网关异常（HTTP ' + r.status + '）：请求未到达本地后端，请确认 ./start.sh 已运行且直接访问 localhost。');
      }
      throw Error('服务返回非 JSON 响应（HTTP ' + r.status + '）');
    }
    if (!r.ok) throw Error(d.detail?.message || d.detail || '请求失败（HTTP ' + r.status + '）');
    return d;
  } catch(e) {
    if (e.name === 'AbortError') throw Error('请求超时，请刷新核对最近快照后重试。');
    if (e instanceof TypeError) throw Error('无法连接服务，请检查网络后重试。');
    throw e;
  } finally { clearTimeout(timer); }
}
const post = (url,data,method='POST') => api(url,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
async function perform(task, output, message='正在处理…') {
  if (busy) return;
  busy = true;
  const notice = $('notice');
  notice.hidden = false;
  notice.textContent = message;
  if (output) $(output).textContent = message;
  const controls = [...document.querySelectorAll('button:not(:disabled), select:not(:disabled)')];
  controls.forEach(b => b.disabled = true);
  try {
    await task();
    notice.hidden = true;
  } catch(e) {
    notice.textContent = e.message + ' 可重新执行该操作。';
    if (output) $(output).textContent = e.message;
  } finally {
    controls.forEach(b => b.disabled = false);
    busy = false;
  }
}
async function dashboard(target=current) {
  const d = await api('/api/store/dashboard?' + new URLSearchParams(target));
  if (current.store_id !== target.store_id || current.data_mode !== target.data_mode ||
      (snapshot && snapshot !== d.store.snapshot_id)) {
    clearDocumentPreview();
    resetChat();
    $('bundleOut').replaceChildren();
    $('adsOut').replaceChildren();
    agentSessionId = null;
  }
  if (current.data_mode !== target.data_mode) {
    for (const id of ['aBudget','aProf','aRed','aRatio','bPrice','bDisc','bFul','subsidy','orderPack','techRate']) {
      $(id).value = target.data_mode === 'merchant' ? '' : $(id).defaultValue;
    }
  }
  current = target;
  snapshot = d.store.snapshot_id;
  await refreshStrategies();
  const s = d.sales.data;
  $('storeTitle').textContent = d.store.store_name;
  $('modeBadge').textContent = target.data_mode === 'merchant' ? '我的店' : '沙盒';
  $('metaPill').textContent = (target.data_mode === 'merchant' ? '本店' : '演练') + ' · ' + target.start_date + ' 至 ' + target.end_date;
  $('placeSandbox').classList.toggle('active', target.data_mode !== 'merchant');
  $('placeMerchant').classList.toggle('active', target.data_mode === 'merchant');
  $('placeMeta').textContent = d.store.store_name + ' · 确认前不会改价或投放';
  $('kpiProfit').textContent = s.daily_operating_profit_fen == null ? '还没流水' : money(s.daily_operating_profit_fen);
  $('kpiProfit').style.color = s.daily_operating_profit_fen == null ? 'var(--muted)' : s.daily_operating_profit_fen < 0 ? 'var(--danger)' : 'var(--ok)';
  $('kpiProfitSub').textContent = s.missing_channels.length ? '还有渠道没接进来' : '已扣广告和日固定成本';
  $('kpiBE').textContent = s.dynamic_break_even_orders == null ? '还没数' : s.dynamic_break_even_orders + ' 单';
  $('kpiBESub').textContent = '对照基准 ' + (s.baseline_break_even_orders ?? '还没数');
  $('kpiAvgP').textContent = s.avg_contribution_profit_fen == null ? '还没数' : money(s.avg_contribution_profit_fen);
  $('kpiOrdersSub').textContent = '日均 ' + (s.daily_avg_orders ?? '—') + ' 单';
  const active = new Set(d.store.active_channels || []);
  const shown = Object.entries(channels).filter(([key]) => !active.size || active.has(key));
  $('channelBar').replaceChildren(...shown.map(([key,label]) => {
    const c=s.by_channel[key], box=node('div',null,'ch-item');
    box.append(node('div',label),node('strong',c ? money(c.avg_contribution_profit_fen)+'/单' : '还没接'),node('div',c ? c.orders+' 单/期' : '—'));
    return box;
  }));
  const ops=d.ops.data?.ops_inventory;
  $('inpPrep').value=ops?.avg_prep_minutes ?? '';
  $('inpStock').value=ops?.stock_status ?? '';
  $('inpPrep').closest('.card-box').hidden=target.data_mode!=='sandbox';
  document.querySelectorAll('.scenario-btn').forEach((b,i) => b.classList.toggle('active',
    target.data_mode==='sandbox' && d.store.store_name.includes('情景'+'ABCD'[i])));
  $('skuInputs').replaceChildren(...d.skus.map(sku => {
    const row=node('label',null,'field-row'), count=node('input');
    count.type='number'; count.min='0'; count.max='100000'; count.step='1';
    count.value=['C001','B001'].includes(sku.sku_id) && sku.availability_status!=='unavailable' ? '1':'0';
    count.dataset.sku=sku.sku_id;
    count.disabled=sku.availability_status==='unavailable';
    row.append(node('span',sku.sku_name+(count.disabled?'（不可售）':'')),count);
    return row;
  }));
  renderActions(d.actions);
}
function renderActions(list) {
  const box=$('actionsList');
  box.replaceChildren();
  if (!list.length) box.textContent='还没有记下的行动。对话里点「记下来」后，会出现在这里，不会自动投放或改价。';
  for (const a of list) {
    const row=node('div',null,'card-box'), select=node('select');
    for(const [k,v] of Object.entries({todo:'待办',in_progress:'执行中',done:'已完成'})) select.add(new Option(v,k));
    select.value=a.status;
    select.onchange=() => perform(async () => {
      try { await post('/api/actions/'+encodeURIComponent(a.action_id),{status:select.value},'PATCH'); a.status=select.value; }
      catch(e){select.value=a.status;throw e;}
    });
    const watch = /^e\d/.test(a.watch_metric || '') ? '对照对话里的数字出处' : (a.watch_metric || '你每天记下的数');
    row.append(node('strong',a.title),node('div','记下后看 · ' + watch),select);
    box.append(row);
  }
}
function loadScenario(sc) {
  return perform(async () => {
    try {
      await api('/api/sandbox/load/'+sc,{method:'POST'});
      await dashboard(sandbox);
    } catch(e) { throw Error(e.message+' 当前显示上次成功读取的快照。'); }
  },null,'正在切换情景…');
}
function applyPatch() {
  return perform(async () => {
    await post('/api/sandbox/patch',{store_id:current.store_id,avg_prep_minutes:number('inpPrep'),stock_status:$('inpStock').value});
    await dashboard();
  });
}
function ruleLine(r) {
  const line = node('div');
  line.append(node('span', MerchantText.merchantRuleText(r), 'owner-rule'));
  line.append(node('span', r.rule_id + ' ' + r.status + ' · ' + r.message, 'lab-only'));
  return line;
}
function openMerchantWorkspace() {
  return perform(async () => {
    const store = await post('/api/merchant', {});
    const today = new Date().toISOString().slice(0,10);
    merchant = {...store, start_date: merchant?.start_date || today, end_date: merchant?.end_date || today};
    localStorage.setItem('shoppulse_import', JSON.stringify(merchant));
    await dashboard(merchant);
  });
}
$('ownerFactForm').onsubmit = event => {
  event.preventDefault();
  if (current.data_mode !== 'merchant') {
    $('documentNotice').textContent = '先点「我的店」，这个数才会记到你自己的店，不会写进演练数据。';
    return;
  }
  const form = event.currentTarget;
  const fields = new FormData(form);
  const value = Number(fields.get('value'));
  if (!Number.isFinite(value) || value < 0) return;
  return perform(async () => {
    await post('/api/merchant/' + current.store_id + '/model', {
      key: fields.get('key'), value, source: 'user_stated', evidence: fields.get('evidence').trim(),
    });
    form.reset();
    await refreshStrategies();
  });
};
$('merchantParameterForm').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget, fields = new FormData(form);
  const raw = fields.get('value').trim();
  const source = fields.get('source');
  const value = source === 'missing' ? null : /^-?\d+(?:\.\d+)?$/.test(raw) ? Number(raw) : raw;
  return perform(async () => {
    await post('/api/merchant/'+current.store_id+'/model', {
      key: fields.get('key').trim(), value, source, evidence: fields.get('evidence').trim(),
      valid_from: fields.get('valid_from') || null, valid_through: fields.get('valid_through') || null
    });
    form.reset();
    await refreshStrategies();
  });
};
$('merchantStrategyForm').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget, fields = new FormData(form);
  const fen = name => Math.round(Number(fields.get(name))*100);
  const economics = prefix => ({
    orders: Number(fields.get(prefix+'_orders')),
    net_revenue_fen: fen(prefix+'_revenue'),
    variable_cost_fen: fen(prefix+'_cost')
  });
  return perform(async () => {
    await post('/api/merchant/'+current.store_id+'/strategies', {
      title: fields.get('title').trim(), hypothesis: fields.get('hypothesis').trim(),
      conditions: fields.get('conditions').trim(), evidence_ids: fields.getAll('evidence_ids'),
      baseline: economics('baseline'), forecast: economics('forecast'), budget_fen: fen('budget'),
      baseline_sample_count: Number(fields.get('baseline_sample_count'))
    });
    form.reset();
    await refreshStrategies();
  });
};
const parameterNames = {
  'profile.floor_area_sqm': '店铺面积（平方米）', 'profile.seats': '座位数', 'profile.operators': '经营人员',
  'hours.open_time': '开门时间', 'hours.close_time': '打烊时间', 'hours.menu_switch_time': '切换菜单时间',
  'cost.rent_monthly_yuan': '月房租（元）', 'cost.labor_monthly_yuan': '月人工（元）',
  'cost.drink_variable_yuan': '一杯原料加包材（元）',
  display_change_baseline: '原陈列预估', display_change_forecast: '调整陈列后预估',
  passersby: '路过人次', signboard_viewers: '看招牌人次', stopped: '驻足人次', purchased: '购买人次'
};
const parameterSources = {simulation_assumption: '临时假设', user_stated: '店主说过', actual: '实际记录',
  missing: '还没数', market_estimate: '市场估算'};
function parameterText(record) {
  const parts = record.key.split('.');
  const name = parameterNames[record.key] || parameterNames[parts.at(-1)] || '已记录的数';
  const period = record.key.startsWith('hourly.')
    ? parts.slice(1, -1).join('.')
    : [record.valid_from, record.valid_through].filter(Boolean).join(' 至 ');
  return [name, record.value ?? '还没数', period, parameterSources[record.source]].filter(v => v !== '').join(' · ');
}
async function openDocumentPanel() {
  if (current.data_mode !== 'merchant') await openMerchantWorkspace();
  if (current.data_mode !== 'merchant') return;
  switchTab(0, document.querySelector('.tabs button'));
  const panel = $('documentPanel');
  panel.open = true;
  panel.scrollIntoView({block:'center'});
  $('documentUploadForm').elements.file.focus();
}
function clearDocumentPreview() {
  $('documentUploadForm').reset();
  $('documentConsentForm').reset();
  $('documentConsentForm').hidden = true;
  $('documentNotice').textContent = '';
}
$('documentUploadForm').elements.file.onchange = () => {
  $('documentConsentForm').reset();
  $('documentConsentForm').hidden = true;
  $('documentNotice').textContent = '';
};
$('documentUploadForm').onsubmit = event => {
  event.preventDefault();
  const file = event.currentTarget.elements.file.files[0];
  const store = current.store_id;
  return perform(async () => {
    if (!file || file.size > 10 * 1024 * 1024) throw Error('请选择 10 MB 以内的文档');
    const data = new FormData();
    data.append('file', file);
    const result = await api('/api/merchant/' + store + '/documents/preview', {method:'POST', body:data});
    if (current.store_id !== store) return;
    const form = $('documentConsentForm');
    form.reset();
    form.dataset.store = store;
    form.elements.title.value = file.name;
    form.elements.text.value = result.text;
    form.hidden = false;
    $('documentNotice').textContent = '已在本地提取正文与表格。请删除不希望模型读取的内容后保存。';
  });
};
$('documentConsentForm').onsubmit = event => {
  event.preventDefault();
  const form = event.currentTarget, store = current.store_id;
  return perform(async () => {
    if (form.dataset.store !== store || !form.elements.authorize.checked) throw Error('请重新核对本店文档');
    await post('/api/merchant/' + store + '/documents', {title:form.elements.title.value,
      text:form.elements.text.value, allow_model_access:true});
    clearDocumentPreview();
    await refreshStrategies();
    $('documentNotice').textContent = '已保存。现在可以在左侧对话框提问这份文档。';
  });
};
function renderDocuments(path, documents) {
  const list = $('documentList');
  list.replaceChildren();
  for (const doc of documents) {
    const row = node('div', null, 'field-row'), remove = node('button', '移除', 'btn secondary sm');
    remove.onclick = () => perform(async () => {
      if (!confirm('从本店资料库移除《' + doc.title + '》？已生成的对话记录会保留。')) return;
      await api(path + '/documents/' + doc.id, {method:'DELETE'});
      await refreshStrategies();
    });
    row.append(node('span', doc.title), remove);
    list.append(row);
  }
}
const planStepLabels = {
  baseline: '查本店基线', data_quality: '核对数据质量', break_even_gap: '计算保本和缺口',
  candidates: '候选动作', simulation: '模拟经济结果', risk_review: '审查风险', owner_confirm: '店主确认',
};
const evidenceLabels = {
  owner_stated_plan: '店主本轮目标', observed: '本店记录', calculated: '计算结果', user_stated: '店主陈述',
  simulation_assumption: '临时假设', planned: '方案预测', store_profile: '门店档案', calendar: '日历核对',
  unverified_hypothesis: '未验证估计',
};
const metricLabels = {
  completed_orders: '有效订单', net_revenue_fen: '净收入', daily_operating_profit_fen: '日经营利润',
  total_contribution_profit_fen: '贡献利润', avg_contribution_profit_fen: '单均贡献',
  'delta_vs_compare.orders_delta': '比对照期订单', 'delta_vs_compare.orders_delta_pct': '订单变化',
  'delta_vs_compare.net_revenue_delta_fen': '比对照期净收入', 'delta_vs_compare.net_revenue_delta_pct': '净收入变化',
  'period.start_date': '开始日期', 'period.end_date': '结束日期', impressions_delta_pct: '曝光变化',
  redemption_rate: '核销率', 'ops_inventory.on_time_rate': '准时率',
  history_days_present: '有订单的天数', daily_avg_orders: '日均订单',
  baseline_break_even_orders: '档案里的保本单量', dynamic_break_even_orders: '按当前数算出的保本单量',
};
function merchantProse(text) {
  return MerchantText.merchantProse(text);
}
function findingName(metric, finding) {
  if (finding && parameterNames[finding.record_key]) return parameterNames[finding.record_key];
  if (metricLabels[metric]) return metricLabels[metric];
  const text = String(metric || '');
  if (text.endsWith('target_orders')) return '订单目标';
  if (text.endsWith('budget_yuan')) return '预算';
  if (text.endsWith('target_incremental_profit_yuan')) return '想多赚';
  if (text.endsWith('operating_days_per_month')) return '每月营业天数';
  if (text.endsWith('history_days_present')) return '有订单的天数';
  if (text.startsWith('amount_') || text.startsWith('phrase_') || text.startsWith('clock_')) return '你这轮说的数字';
  if (text.endsWith('.value')) return '本店记下的数';
  const parts = text.split('.');
  if (parts[0] === 'by_channel' && parts[2] === 'avg_contribution_profit_fen') return (channels[parts[1]] || '该渠道') + '单均贡献';
  if (parts[0] === 'channel_funnel' && parts[2] === 'delta') return (channels[parts[1]] || '该渠道') + '订单变化';
  if (text.endsWith('contribution_margin_rate') || text.endsWith('margin_rate')) return '贡献率';
  if (text.includes('contribution_profit')) return '单份贡献';
  if (text.includes('prep')) return '平均出杯分钟';
  return '已核对的数';
}
function findingValue(finding) {
  const metric = finding.metric || '';
  const value = finding.value;
  if (value == null || value === '') return '还没数';
  if (metric.includes('_fen')) {
    const yuan = Number(value) / 100;
    if (!Number.isFinite(yuan)) return '还没数';
    const amount = Math.abs(yuan).toFixed(2);
    if (yuan < 0) return '少 ¥' + amount;
    if (metric.includes('delta')) return '多 ¥' + amount;
    return '¥' + amount;
  }
  if (metric.endsWith('_pct') || metric.endsWith('_rate') || metric.includes('_rate')) {
    const n = Number(value);
    if (Number.isFinite(n) && Math.abs(n) <= 1) {
      const shown = Math.abs(n * 100).toFixed(2) + '%';
      if (n < 0) return '少 ' + shown;
      if (n > 0 && (metric.includes('delta') || metric.includes('_pct'))) return '多 ' + shown;
      return shown;
    }
  }
  return String(value);
}
function renderGoals(path, goals) {
  const list = $('goalList');
  if (!list) return;
  list.replaceChildren();
  if (!goals.length) {
    list.append(node('p', '还没有待确认目标。店主在对话里提出目标后，会先出现在这里，确认前不会执行。'));
    return;
  }
  for (const goal of goals) {
    const card = node('div', null, 'card-box');
    const bits = [goal.period_text, goal.weekdays_only ? '仅工作日' : '', goal.window_start && goal.window_end ? goal.window_start + '–' + goal.window_end : '',
      goal.target_orders != null ? '订单 ' + goal.target_orders : '', goal.target_incremental_profit_yuan != null ? '增量利润 ' + goal.target_incremental_profit_yuan + ' 元' : '',
      goal.no_loss ? '不得亏损' : '', goal.budget_yuan != null ? '预算 ' + goal.budget_yuan + ' 元' : '',
      goal.labor === 'no_additional_staff' ? '不加人' : ''].filter(Boolean);
    card.append(node('strong', (goal.status === 'confirmed' ? '已确认目标' : goal.status === 'revoked' ? '已撤销' : '待确认目标') + ' · 第 ' + goal.version + ' 版'),
      node('p', bits.join(' · ')), node('p', '执行授权：仍待店主另行确认，不会自动投放、改价或发券。'),
      node('p', '原话：' + (goal.source_quote || '')));
    if (goal.status === 'pending') {
      const confirmGoal = node('button', '确认这个目标', 'btn sm');
      confirmGoal.onclick = () => perform(async () => {
        if (!window.confirm('确认这个目标？确认后仍不会自动投放、改价或发券。')) return;
        await post(path + '/goals/' + goal.goal_id + '/decision', {action: 'confirm'});
        await refreshStrategies();
      });
      const revoke = node('button', '撤销', 'btn secondary sm');
      revoke.onclick = () => perform(async () => {
        await post(path + '/goals/' + goal.goal_id + '/decision', {action: 'revoke'});
        await refreshStrategies();
      });
      const form = node('form');
      form.append(node('p', '修正后仍是待确认，不会执行。原话里要包含改后的数字和时段。'));
      const quote = node('textarea');
      quote.name = 'quote'; quote.required = true; quote.value = goal.source_quote || '';
      const period = node('input'); period.name = 'period'; period.value = goal.period_text || ''; period.required = true;
      const profit = node('input'); profit.name = 'profit'; profit.type = 'number'; profit.step = '0.01'; profit.value = goal.target_incremental_profit_yuan ?? '';
      const orders = node('input'); orders.name = 'orders'; orders.type = 'number'; orders.step = '1'; orders.value = goal.target_orders ?? '';
      const budget = node('input'); budget.name = 'budget'; budget.type = 'number'; budget.step = '0.01'; budget.value = goal.budget_yuan ?? '';
      const start = node('input'); start.name = 'start'; start.value = goal.window_start || '';
      const end = node('input'); end.name = 'end'; end.value = goal.window_end || '';
      form.append(quote, period, profit, orders, budget, start, end);
      const save = node('button', '保存修正', 'btn secondary sm');
      save.type = 'submit';
      form.append(save);
      form.onsubmit = event => {
        event.preventDefault();
        const quoteText = quote.value.trim();
        const orderValue = orders.value === '' ? null : Number(orders.value);
        const profitValue = profit.value === '' ? null : Number(profit.value);
        const budgetValue = budget.value === '' ? null : Number(budget.value);
        return perform(async () => {
          await post(path + '/goals/' + goal.goal_id + '/decision', {action: 'correct', replacement: {
            source_quote: quoteText, period_text: period.value.trim(), weekdays_only: !!goal.weekdays_only,
            window_start: start.value || null, window_end: end.value || null,
            target_orders: orderValue, target_order_scope: orderValue == null ? null : (goal.target_order_scope || 'period'),
            target_incremental_profit_yuan: profitValue, profit_scope: profitValue == null ? null : (goal.profit_scope || 'per_day'),
            no_loss: !!goal.no_loss, budget_yuan: budgetValue, labor: goal.labor || 'unspecified', constraints: [],
          }});
          await refreshStrategies();
        });
      };
      card.append(confirmGoal, document.createTextNode(' '), revoke, form);
    }
    list.append(card);
  }
}
async function refreshStrategies() {
  const list = $('strategyList');
  $('merchantEntry').hidden = current.data_mode !== 'merchant';
  if (current.data_mode !== 'merchant') {
    list.replaceChildren();
    $('strategyEvidence').replaceChildren();
    return;
  }
  const path = '/api/merchant/' + current.store_id;
  const [{strategies}, {parameters}, {drafts}, {documents}, {goals}] = await Promise.all([
    api(path+'/strategies'), api(path+'/model'), api(path+'/model/drafts'), api(path+'/documents'), api(path+'/goals')
  ]);
  renderGoals(path, goals);
  renderDocuments(path, documents);
  const revisions = $('parameterRevisions');
  revisions.replaceChildren();
  for (const draft of drafts) {
    const row = node('div', null, 'card-box');
    row.append(node('strong', '未完成会话的参数草稿'));
    for (const entry of draft.entries) row.append(node('p', entry.key + ' · ' + entry.value + ' · ' + entry.source));
    const accept = node('button', '存为待确认参数', 'btn sm');
    accept.onclick = () => perform(async () => {
      if (!confirm('将这些草稿条目保存为待确认参数？')) return;
      await post(path + '/model/drafts/' + draft.draft_id + '/accept', {});
      await refreshStrategies();
    });
    row.append(accept);
    revisions.append(row);
  }
  const pending = parameters.filter(record => record.confirmation === 'pending');
  const choices = new Map();
  const all = node('input');
  all.type = 'checkbox';
  const accept = node('button', '确认选中项（0）', 'btn sm');
  const selection = () => [...choices].filter(([, box]) => box.checked).map(([id]) => id);
  function updateSelection() {
    const count = selection().length;
    all.checked = count > 0 && count === pending.length;
    all.indeterminate = count > 0 && count < pending.length;
    accept.disabled = !count;
    accept.textContent = '确认选中项（' + count + '）';
  }
  if (pending.length) {
    const label = node('label');
    label.append(all, ' 全选待确认项（' + pending.length + '） ');
    all.onchange = () => {
      for (const box of choices.values()) box.checked = all.checked;
      updateSelection();
    };
    accept.onclick = () => perform(async () => {
      const record_ids = selection();
      if (!record_ids.length) return;
      await post(path + '/model/confirm-selected', {record_ids});
      await refreshStrategies();
    });
    revisions.append(label, accept);
    updateSelection();
  }
  for (const record of parameters) {
    const row = node('div', null, 'card-box');
    const text = parameterText(record);
    if (record.confirmation === 'pending') {
      const box = node('input'), label = node('label');
      box.type = 'checkbox';
      box.onchange = updateSelection;
      choices.set(record.record_id, box);
      label.append(box, ' ' + text + ' · 待确认');
      row.append(label);
    } else {
      row.append(node('p', text + ' · 已确认'));
    }
    for (const [action, label] of [['correct', '修正'], ['withdraw', '撤销']]) {
      const button = node('button', label, 'btn sm');
      button.onclick = () => perform(async () => {
        const payload = {action};
        if (action === 'correct') {
          const values = await collectFields('修正经营参数', ['修正后的值', '修正依据'], [record.value ?? '']);
          if (!values) return;
          const [text, evidence] = values;
          payload.replacement = {key: record.key, valid_from: record.valid_from,
            valid_through: record.valid_through, evidence,
            source: 'user_stated', value: /^-?\d+(?:\.\d+)?$/.test(text.trim()) ? Number(text) : text.trim()};
        }
        if (!confirm(label + ' ' + parameterText(record) + '？')) return;
        await post(path + '/model/' + record.record_id + '/decision', payload);
        await refreshStrategies();
      });
      row.append(button);
    }
    revisions.append(row);
  }
  const select = $('strategyEvidence');
  const selected = new Set([...select.selectedOptions].map(option => option.value));
  select.replaceChildren(...parameters.map(p => new Option(
    [p.key, p.value ?? '缺失', p.valid_from, p.valid_through, p.evidence].filter(v => v != null).join(' · '),
    p.record_id, false, selected.has(p.record_id)
  )));
  list.replaceChildren();
  const valuesById = new Map(parameters.map(p => [p.record_id, p.value]));
  for (const strategy of strategies) {
    const exp = strategy.experiment;
    const card = node('div',null,'card-box');
    card.append(node('strong', strategy.title),node('p',strategy.hypothesis+' · '+strategy.conditions),
      node('p','预测增量利润 '+money(strategy.predicted_incremental_profit_fen)+' · 预算 '+money(strategy.budget_fen)));
    card.append(node('p','基线贡献 '+money(strategy.baseline_contribution_fen)+' · 预测贡献 '+money(strategy.forecast_contribution_fen)));
    if (strategy.baseline_quality === 'limited_sample') card.append(node('p','单个样本不能代表全天经营表现；仅可作为待验证基线。'));
    if (exp) card.append(node('p',exp.status+' · '+exp.start+' 至 '+exp.end+' · '+exp.comparable_window));
    if (exp?.evaluation) {
      card.append(node('p','实际增量 '+money(exp.evaluation.actual_incremental_profit_fen)+' · 预测偏差 '+money(exp.evaluation.prediction_error_fen)),
        node('p',exp.evaluation.feedback+' · '+exp.evaluation.next_decision));
      const calibration = valuesById.get(exp.evaluation.calibration_id);
      if (calibration != null) card.append(node('p','经营模型校准：'+money(calibration)+'/单（实际贡献）'));
    }
    const button = (label, operation) => {
      const b = node('button',label,'btn sm');
      b.onclick = () => perform(async () => { await operation(); await refreshStrategies(); });
      card.append(b);
    };
    if (!exp && strategy.predicted_incremental_profit_fen > 0) {
      button('确认手工实验', async () => {
        const values = await collectFields('确认手工实验', ['开始日（YYYY-MM-DD）', '结束日（YYYY-MM-DD）',
          '每日可比时段（HH:MM-HH:MM）', '整个实验的目标增量利润（元）', '提前终止条件']);
        if (!values) return;
        const [start, end, comparable_window, target, stop_conditions] = values;
        if (!target || !Number.isFinite(Number(target)) || Number(target) < 0) throw Error('目标利润无效');
        await post(path+'/strategies/'+strategy.strategy_id+'/confirm',
          {start,end,comparable_window,stop_conditions,target_incremental_profit_fen:Math.round(Number(target)*100)});
      });
    } else if (exp?.status === 'confirmed') {
      button('标记已手工开始', () => post(path+'/experiments/'+exp.experiment_id,{status:'running'},'PATCH'));
    } else if (exp && ['running','stopped'].includes(exp.status) && !exp.evaluation) {
      button('录入结果', async () => {
        const values = await collectFields('录入实验结果', ['实际订单数', '净收入（元）', '变动成本（元）',
          '额外支出（元）', '实际观察窗口数', '店主反馈', '后续决定（iterate / stop / repeat / insufficient_evidence）'],
          ['', '', '', '', exp.start === exp.end ? '1' : '', '', '']);
        if (!values) return;
        const [orders, revenue, cost, spend, observed_windows] = values.slice(0, 5).map(Number);
        const [, , , , , feedback, next_decision] = values;
        if (!Number.isInteger(orders) || !Number.isInteger(observed_windows) || observed_windows < 1 ||
            !Number.isFinite(revenue) || [orders, cost, spend].some(n => !Number.isFinite(n) || n < 0)) {
          throw Error('实际结果无效');
        }
        await post(path+'/experiments/'+exp.experiment_id+'/results',
          {totals:{orders,net_revenue_fen:Math.round(revenue*100),variable_cost_fen:Math.round(cost*100)},
           actual_spend_fen:Math.round(spend*100),observed_windows,feedback,next_decision});
      });
    }
    if (exp && ['confirmed','running'].includes(exp.status)) {
      button('停止', () => post(path+'/experiments/'+exp.experiment_id,{status:'stopped'},'PATCH'));
    }
    list.append(card);
  }
}
function resetChat() {
  const home = document.getElementById('askHome');
  const body = $('chatBody');
  body.replaceChildren();
  if (home) {
    home.hidden = false;
    body.append(home);
  }
  if ($('tryRow')) $('tryRow').hidden = true;
}
function leadSentences(text) {
  const parts = String(text || '').split(/(?<=[。！？])/);
  return {lead: parts.slice(0, 2).join('').trim(), rest: parts.slice(2).join('').trim()};
}
function offerSpec(d) {
  const goal = d.goal || {};
  const bits = [];
  if (goal.window_start && goal.window_end) bits.push(goal.window_start + '–' + goal.window_end);
  if (goal.weekdays_only) bits.push('仅工作日');
  if (goal.budget_yuan != null) bits.push('预算 ' + goal.budget_yuan + ' 元');
  if (goal.no_loss) bits.push('不得亏损');
  if (goal.labor === 'no_additional_staff') bits.push('不加人');
  if (goal.target_orders != null) bits.push('目标 ' + goal.target_orders + ' 单');
  return bits.join(' / ') || '确认前不会改价、发券或投放';
}
function offpeakNote(userText, findings) {
  const clocks = String(userText || '').match(/(?:[01]?\d|2[0-3]):[0-5]\d/g);
  if (!clocks || clocks.length < 2) return '';
  const hourly = (findings || []).some(f => /hourly|window/i.test(String(f.metric || '')) || (f.windows && f.windows.length));
  if (hourly) return '';
  return '订单按天汇总，拆不开 ' + clocks[0] + '–' + clocks[1] + '。上面的日均单量和利润是全天的，不是这个时段的。请先说这个时段每天大约几单。';
}
function offerFigure(d) {
  const findings = d.findings || [];
  const row = metric => findings.find(f => f.metric === metric && f.value != null);
  const be = row('daily_break_even_revenue_fen');
  if (be) return {now: '¥' + (be.value / 100).toFixed(2), was: '日保本营业额'};
  if (d.goal?.target_incremental_profit_yuan != null) return {now: '¥' + d.goal.target_incremental_profit_yuan, was: '每天想多赚'};
  if (d.goal?.target_orders != null) return {now: String(d.goal.target_orders) + ' 单', was: '订单目标'};
  const orders = row('completed_orders');
  if (orders) return {now: orders.value + ' 单', was: '所查期间成交'};
  const revenue = row('net_revenue_fen');
  if (revenue) return {now: '¥' + (revenue.value / 100).toFixed(2), was: '所查期间净收入'};
  const missing = (d.plan || []).flatMap(step => step.missing || []);
  if (missing.length) return {now: '还缺数', was: missing.slice(0, 2).join('、')};
  return {now: '待你确认', was: '不会自动执行'};
}
function nextTry(d) {
  const missing = [...new Set((d.plan || []).flatMap(step => step.missing || []))];
  if (missing.includes('sales_history') || missing.includes('avg_contribution_profit_yuan')) {
    return '下午这个时段现在每天几单、一杯原料和包材多少钱？这些先当临时假设。';
  }
  if (d.goal) return '把目标数字或预算改一下，再算一次。';
  return (d.clarification_options || [])[0] || '这个方案明天第一步做什么？';
}
function renderOffer(d) {
  const card = node('div', null, 'offer-card');
  const top = node('div', null, 'offer-top');
  top.append(node('span', current.data_mode === 'merchant' ? '我的店' : '沙盒演练'));
  top.append(node('span', d.goal?.status === 'confirmed' ? '目标已确认' : '待你确认'));
  const action = (d.actions || [])[0];
  const canConfirm = d.goal && d.goal.status !== 'confirmed' && current.data_mode === 'merchant';
  const asksExport = /导出|下载|后台|报表|csv/i.test(action?.title || '');
  const said = [...document.querySelectorAll('.msg.user')].pop();
  const windowNote = offpeakNote(said && said.textContent, d.findings);
  const spokenAsk = '不用导出。在下面直接说：最近一个月每天大约几单、营业额大约多少。';
  const title = windowNote ? '先告诉我这个时段每天大约几单。' : (asksExport ? spokenAsk : (action?.title || (d.goal ? '这个目标先试一件事' : '这轮先不下结论')));
  const spec = node('div', null, 'offer-spec');
  spec.append(node('span', offerSpec(d)));
  const edit = node('button', '✎');
  edit.type = 'button';
  edit.title = '改规格';
  edit.onclick = () => {
    $('chatInput').value = '我想改一下：';
    $('chatInput').focus();
  };
  spec.append(edit);
  const price = node('div', null, 'offer-price');
  const figure = offerFigure(d);
  price.append(node('b', figure.now), node('span', figure.was, 'was'));
  const go = node('button', canConfirm ? '确认目标' : (action && !asksExport && !windowNote) ? '记下来' : '接着问', 'offer-go');
  go.type = 'button';
  go.onclick = () => {
    if ((asksExport || windowNote) && !canConfirm) {
      $('chatInput').value = windowNote
        ? '这个时段每天大约  单。这是我先说的临时数，不是账本。'
        : '最近一个月每天大约  单，营业额大约  元。这是我先说的临时数，不是账本。';
      $('chatInput').focus();
      return;
    }
    if (!canConfirm && !action) {
      $('chatInput').focus();
      return;
    }
    return perform(async () => {
    if (canConfirm) {
      if (!confirm('确认这个目标？确认后仍不会自动改价、发券或投放。')) return;
      await post('/api/merchant/' + current.store_id + '/goals/' + d.goal.goal_id + '/decision', {action: 'confirm'});
      go.textContent = '已确认';
      go.disabled = true;
      await refreshStrategies();
      return;
    }
    if (!action) throw Error('还没有可记下的一步。');
    await post('/api/actions', {store_id: current.store_id, title: action.title, watch_metric: action.watch_metric});
    go.textContent = '已记下';
    go.disabled = true;
    await dashboard();
    });
  };
  price.append(go);
  card.append(top, node('div', title, 'offer-title'), spec, price, node('div', '点下去只是确认或记一笔，不会自动上线。', 'offer-note'));
  return card;
}
function sendPrompt(text) {
  const msg=text || $('chatInput').value.trim();
  if (!msg || busy) return;
  const home = document.getElementById('askHome');
  if (home) home.hidden = true;
  $('chatBody').append(node('div', msg, 'msg user'));
  const thinking = node('div', null, 'msg ai thinking');
  thinking.append(node('strong', '店掌脉正在核对'));
  thinking.append(node('p', '先看本店记录和你刚说的数，不会擅自执行。'));
  $('chatBody').append(thinking);
  $('sendBtn').textContent = '处理中';
  $('sendBtn').classList.add('is-busy');
  $('chatBody').scrollTop = $('chatBody').scrollHeight;
  return perform(async () => {
    try {
      const fault=$('chkFaultOps').checked?['get_channel_and_ops_breakdown']:[];
      const payload={...current,message:msg,fault_tools:fault,session_id:agentSessionId};
      if (llmConfig?.api_key) payload.llm_config = llmConfig;
      const d=await post('/api/chat',payload);
      $('chatInput').value='';
      if (d.session_id) agentSessionId = d.session_id;
      const box=node('div',null,'msg ai');
      const spoken = leadSentences(merchantProse((d.summary || '').replace(/\*\*/g,'')));
      const windowNote = offpeakNote(msg, d.findings);
      box.append(node('p', spoken.lead || '这轮没有形成可执行方案。'));
      if (windowNote) box.append(node('p', windowNote));
      if (spoken.rest) {
        const more = node('details');
        more.append(node('summary', '展开说明'), node('p', spoken.rest));
        box.append(more);
      }
      box.append(renderOffer(d));
      if (d.plan?.length) {
        const steps = node('details');
        steps.append(node('summary', '核对了哪些'));
        for (const step of d.plan) steps.append(node('div', (planStepLabels[step.step] || step.step) + ' · ' + ({done:'已看过',pending:'还没做',blocked:'缺数',skipped:'先跳过',failed:'没做成'}[step.status] || step.status) + (step.missing?.length ? ' · 缺 ' + step.missing.join('、') : '')));
        box.append(steps);
      }
      const sourced = (d.findings || []).filter(f => f.evidence_type || f.source);
      if (sourced.length) {
        const basis = node('details');
        basis.append(node('summary', '数字出处'));
        for (const finding of sourced) {
          const kind = evidenceLabels[finding.evidence_type] || finding.evidence_type || finding.source;
          const where = finding.document_title ? ' · 《' + finding.document_title + '》第' + finding.document_position + '段' : '';
          basis.append(node('p', findingName(finding.metric, finding) + ' · ' + findingValue(finding) + ' · ' + kind + where));
        }
        box.append(basis);
      }
      for(const r of d.rule_hits || []) box.append(ruleLine(r));
      for(const b of d.recommended_bundles || []) box.append(node('p',b.name+' · 标价 ¥'+b.proposed_price_yuan+' · 优惠 ¥'+b.merchant_discount_yuan+' · 每笔贡献 ¥'+b.contribution_profit_yuan));
      const citations = new Set((d.findings || []).filter(f => f.document_title)
        .map(f => f.evidence_id.split('.').slice(0,3).join('.')));
      if (citations.size) {
        const sources = node('details');
        sources.append(node('summary', '查看文档出处'));
        for (const tool of d.tool_trace || []) {
          if (tool.tool !== 'search_store_documents') continue;
          (tool.result_preview?.passages || []).forEach((part, index) => {
            if (citations.has(tool.evidence_id + '.passages.' + index)) {
              sources.append(node('strong', part.title + ' · 第' + part.position + '段'), node('p', part.content));
            }
          });
        }
        box.append(sources);
      }
      if (d.agent_trace?.length) {
        const diagnostics = node('details', null, 'lab-only');
        const reason = d.llm_meta?.fallback_reason;
        diagnostics.append(node('summary', reason ? '执行未完成 · ' + reason : '查看执行轨迹'),
          node('pre', JSON.stringify(d.agent_trace, null, 2)));
        box.append(diagnostics);
      }
      const trace=node('details',null,'lab-only');
      trace.append(node('summary','工具执行记录与决策依据'),node('pre',JSON.stringify(d.tool_trace,null,2)));
      box.append(trace);
      $('chatBody').append(box);
      const follow = nextTry(d);
      $('tryText').textContent = follow;
      $('tryRow').hidden = false;
      $('trySend').onclick = () => sendPrompt(follow);
      $('chatBody').scrollTop=$('chatBody').scrollHeight;
      try { await refreshStrategies(); } catch (error) { /* 回答已经给到店主，右侧刷新失败不撤回回答 */ }
    } finally {
      $('sendBtn').textContent = '问店掌脉';
      $('sendBtn').classList.remove('is-busy');
      thinking.remove();
    }
  },null,'正在核对…');
}
function guardText(g) {
  const status = {PASS:'可以按这个算法', WARN:'先看提醒', RESTRICT:'有限制', BLOCK:'不能这么做', UNKNOWN:'还缺条件'}[g.final_status] || '已核对';
  return [status, ...g.rule_hits.map(r => r.message)].filter(Boolean).join(' · ');
}
function runBundleSim() {
  return perform(async () => {
    const items=[...$('skuInputs').querySelectorAll('input')].filter(el=>!el.disabled).map(el=>{
      const qty=el.valueAsNumber;
      if(!Number.isSafeInteger(qty)||qty<0||qty>100000) throw Error('商品数量须为 0 到 100000 的整数。');
      return {sku_id:el.dataset.sku,qty};
    }).filter(it=>it.qty);
    if(!items.length) throw Error('请至少选择一件商品。');
    const promotion=$('promotion').value;
    const req={...current,items,promotion,channel:$('bCh').value,proposed_price_yuan:number('bPrice'),
      merchant_discount_yuan:number('bDisc'),platform_subsidy_yuan:number('subsidy'),platform_tech_fee_rate:number('techRate',0,100)/100,
      merchant_fulfillment_fee_yuan:number('bFul'),order_packaging_yuan:number('orderPack'),threshold_yuan:promotion==='threshold'?number('threshold'):0};
    const discApplied = promotion !== 'threshold' || req.proposed_price_yuan >= req.threshold_yuan;
    if (discApplied && req.merchant_discount_yuan > req.proposed_price_yuan) throw Error('商家承担优惠不能超过标价。');
    const d=await post('/api/simulate/bundle',req), s=d.simulation.data;
    const picked = [...$('skuInputs').querySelectorAll('input')].filter(el => Number(el.value) > 0).map(el => el.previousSibling.textContent.replace('（不可售）','') + ' × ' + el.value);
    $('bundleOut').replaceChildren(node('strong',guardText(d.guardrail)),node('div',picked.join('，')),node('div','实收 '+money(s.net_revenue_fen)+' · 原料 '+money(s.bom_cost_fen)+' · 单品包材 '+money(s.item_packaging_fen)+' · 整单包材 '+money(s.order_packaging_fen)),
      node('div','技术费 '+money(s.tech_fee_fen)+' · 履约 '+money(s.fulfillment_fee_fen)),node('strong','每笔贡献利润 '+money(s.contribution_profit_pre_ad_fen)+' · 贡献率 '+percent(s.margin_rate)));
  },'bundleOut');
}
function runAdsSim() {
  return perform(async () => {
    const ratio=number('aRatio',0,1,true), req={...current,sub_intent:ratio===null?'breakeven_calc':'scenario_sim',budget_yuan:number('aBudget'),
      avg_contribution_profit_yuan:number('aProf',-1e9),estimated_attributed_redemptions:number('aRed',0,1e8,false,true),incremental_ratio:ratio};
    const d=await post('/api/simulate/ads',req), s=d.simulation.data, box=$('adsOut');
    const lines = ['按你填的预算 '+req.budget_yuan+' 元、每笔新单剩 '+req.avg_contribution_profit_yuan+' 元测算。这只是测算，不会投放。'];
    if (s.breakeven_incremental_redemptions == null) lines.push('每笔新单没有正的剩余，算不出回本单量，先不要投。');
    else {
      lines.push('至少需要 '+s.breakeven_incremental_redemptions+' 笔真正的新单，才盖住这笔预算。');
      if (s.theoretical_breakeven_incremental_ratio != null) {
        lines.push('如果平台归因 '+req.estimated_attributed_redemptions+' 单，大约 '+percent(s.theoretical_breakeven_incremental_ratio)+' 必须是新单才回本。按整单数算是 '+percent(s.integer_breakeven_order_ratio)+'。归因单不等于新单。');
      }
    }
    if (s.sensitivity) for (const [k,label] of Object.entries({pessimistic:'偏少',base:'按你估的比例',optimistic:'偏多'})) {
      const profit = s.sensitivity[k+'_net_profit_fen'];
      lines.push(label+'：新单比例 '+percent(s.sensitivity[k+'_ratio'])+'，净增 '+money(profit)+'。'+(profit<=0?'这笔是亏的，先不要投。':'这笔能盖住预算。'));
    }
    box.replaceChildren(...lines.map(text => node('div', text)));
  },'adsOut');
}
function runL0() {
  return perform(async () => {
    const fixed=number('l0Fixed',0,1e9,true);
    const d=await post('/api/estimate/l0',{daily_orders_bucket:$('l0Bucket').value,avg_price_yuan:number('l0Price',0.01),avg_cogs_yuan:number('l0Cogs'),monthly_fixed_cost_yuan:fixed,
      channels:[...document.querySelectorAll('[name=l0Ch]:checked')].map(el=>el.value),pain_point:$('pain').value});
    const range=r=>r.map(v=>'¥'+v.toFixed(2)).join(' 至 ');
    const br=d.conditional_break_even_range_orders;
    const beText=fixed==null?'缺固定成本':(br&&br[0]!=null&&br[1]!=null?br[0]+' 至 '+br[1]+' 单/天（中值 '+d.conditional_break_even_orders+' 单/天）':(d.conditional_break_even_orders==null?'单均贡献非正，无法回本':d.conditional_break_even_orders+' 单/天（下界亏损无法回本）'));
    $('l0Out').replaceChildren(node('strong','L0 加权单均贡献区间 '+range(d.weighted_profit_range_yuan)),node('p','估算中值 ¥'+d.weighted_avg_profit_est_yuan+' · 有条件保本线 '+beText),
      ...Object.entries(d.channel_profit_range_yuan).map(([k,r])=>node('div',channels[k]+' '+range(r))),node('p',d.assumptions));
  },'l0Out');
}
function openMerchant() { if(merchant) return perform(()=>dashboard(merchant)); }
$('importForm').onsubmit = event => {
  event.preventDefault();
  const form=event.currentTarget, body=new FormData(), names=[];
  if(merchant) body.append('store_id',merchant.store_id);
  for(const input of form.querySelectorAll('input')) if(input.files.length) {
    body.append(input.name,input.files[0]); names.push(input.files[0].name);
  }
  if(!names.length){$('importOut').textContent='请先选择 CSV 文件。';return;}
  if(!confirm('导入到本浏览器的独立门店（merchant）？\n'+names.join('\n'))) return;
  perform(async () => {
    const d=await api('/api/import/csv',{method:'POST',body});
    merchant={store_id:d.store_id,data_mode:'merchant',start_date:d.start_date || new Date().toISOString().slice(0,10),end_date:d.end_date || new Date().toISOString().slice(0,10)};
    localStorage.setItem('shoppulse_import',JSON.stringify(merchant));
    $('merchantLinks').hidden=false;
    const o=d.orders;
    $('importOut').textContent='已导入「我的店」，不会写进演练。'+[d.store_profile?'门店档案 1 份':'',d.sku_master?'商品新增 '+d.sku_master.inserted_skus+'，更新 '+d.sku_master.updated_skus:'',o?'新增订单 '+o.imported_orders+'，重复 '+o.deduped_orders+'，新增明细 '+o.imported_items:'',d.ops_traffic?'运营记录 '+d.ops_traffic.inserted_ops_rows+' 条':''].filter(Boolean).join('；');
    form.reset();
    try { await dashboard(merchant); } catch(e) { $('importOut').append('。看板刷新失败，请点击“查看已导入门店”重试。'); }
  },'importOut','正在校验并导入…');
};
function purgeMerchant() {
  if(!merchant || !confirm('确认永久清空本浏览器导入门店的档案、订单和行动？'))return;
  return perform(async()=>{
    await api('/api/merchant/'+encodeURIComponent(merchant.store_id),{method:'DELETE'});
    localStorage.removeItem('shoppulse_import'); merchant=null;
    $('merchantLinks').hidden=true; $('importOut').textContent='已清空导入门店。';
    await dashboard(sandbox);
  });
}
function runEval() {
  return perform(async()=>{
    const d=await api('/api/eval/run');
    $('evalOut').replaceChildren(node('strong','通过 '+d.passed_count+' / '+d.total),...d.cases.map(c=>node('div',c.id+' '+(c.passed?'PASS':'FAIL')+' · '+c.name+' · '+c.summary,'card-box')));
  },'evalOut');
}
const channelFeeDefaults = {
  offline: { techRate: '0', bFul: '0', orderPack: '0' },
  meituan: { techRate: '8', bFul: '3.0', orderPack: '1.2' },
  taobao_flash: { techRate: '8', bFul: '3.0', orderPack: '1.2' },
  douyin: { techRate: '6', bFul: '0', orderPack: '0' },
};
$('bCh').onchange = () => {
  const def = channelFeeDefaults[$('bCh').value];
  if (def && current.data_mode === 'sandbox') {
    $('techRate').value = def.techRate;
    $('bFul').value = def.bFul;
    $('orderPack').value = def.orderPack;
  }
};
$('llmProvider').onchange = () => {
  const p = llmPresets[$('llmProvider').value];
  if (p) { $('llmModel').value = p.model; $('llmBaseUrl').value = p.base_url; }
};
if (llmConfig) {
  $('llmProvider').value = llmConfig.provider || 'deepseek';
  $('llmKey').value = llmConfig.api_key || '';
  $('llmModel').value = llmConfig.model || '';
  $('llmBaseUrl').value = llmConfig.base_url || '';
}
document.querySelectorAll('.ask-card').forEach(btn => {
  btn.onclick = () => sendPrompt(btn.dataset.prompt);
});
$('placeSandbox').onclick = () => perform(() => dashboard(sandbox));
$('placeMerchant').onclick = () => openMerchantWorkspace();
updateLlmBadge();
syncLlmStatus();
$('promotion').onchange=() => $('thresholdRow').hidden=$('promotion').value!=='threshold';
$('merchantLinks').hidden=!merchant;
perform(()=>dashboard());
