'use strict';

// Each tab has its own lease. A reload gets a new ID and a short grace period.
{
  const id = crypto.randomUUID().replaceAll('-', '');
  const endpoint = '/api/tabs/' + id + '/';
  let timer;
  function ping() {
    fetch(endpoint + 'ping', { method: 'POST' }).catch(() => {});
  }
  window.addEventListener('pageshow', () => {
    ping();
    timer = setInterval(ping, 30000);
  });
  window.addEventListener('pagehide', () => {
    clearInterval(timer);
    navigator.sendBeacon(endpoint + 'close');
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) ping();
  });
}

const $ = (id) => document.getElementById(id);
const settingsForm = $('settings');
const promptSettingFields = ['prompt_format', 'positive_prefix', 'positive_suffix', 'negative_prefix', 'negative_suffix'];
for (const id of ['initial-prompt-fields', 'project-prompt-fields']) {
  $(id).append($('prompt-fields').content.cloneNode(true));
}
for (const form of [settingsForm, $('prompt-settings-form'), $('resume-form')]) {
  form.elements.prompt_concurrency_mode.addEventListener('change', () => syncPromptConcurrency(form));
  form.elements.prompt_concurrency.addEventListener('input', (event) => clampPromptConcurrency(event.currentTarget));
}
const keys = new Map();
const marked = new Set();
const runningStatuses = ['running', 'queued', 'pausing', 'canceling'];
const cancelRequests = new Set();
let project = null;
let selectedProject = '';
let polling = null;
let viewVersion = 0;
let resumeRequest = null;
let editingCards = false;
let openCardsWhenPaused = null;
let locked = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function notice(text, error = false) {
  const banner = $('notice');
  banner.textContent = text;
  banner.classList.toggle('error', error);
  banner.hidden = !text;
}

async function http(path, data, contentType = 'application/json') {
  const options = data === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': contentType },
    body: contentType === 'application/json' ? JSON.stringify(data) : data,
  };
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || `HTTP ${response.status}`);
  return value;
}

async function action(task) {
  if (locked) return;
  locked = true;
  notice('');
  try {
    await task();
  } catch (error) {
    notice(error.message, true);
  } finally {
    locked = false;
  }
}

function route(id, suffix = '') {
  return `/api/projects/${id}${suffix ? '/' + suffix : ''}`;
}

function density() {
  const mode = settingsForm.elements.mode.value;
  $('group-control').hidden = mode !== 'group';
  $('target-label').textContent = { book: '全书插图张数', chapter: '每章插图张数', group: '每组插图张数' }[mode];
}

function syncPromptConcurrency(form) {
  const field = form.elements.prompt_concurrency;
  field.disabled = form.elements.prompt_concurrency_mode.value !== 'manual';
  field.closest('label').hidden = field.disabled;
}

function clampPromptConcurrency(field) {
  if (field.validity.badInput) field.value = '';
  if (field.value === '') return;
  const value = Math.trunc(field.valueAsNumber);
  const clamped = String(Math.min(Number(field.max), Math.max(Number(field.min), value)));
  if (field.value !== clamped) field.value = clamped;
}

function setPromptConcurrency(form, settings) {
  form.elements.prompt_concurrency_mode.value = settings.prompt_concurrency_mode;
  form.elements.prompt_concurrency.value = settings.prompt_concurrency;
  syncPromptConcurrency(form);
}

function readPromptConcurrency(form) {
  const mode = form.elements.prompt_concurrency_mode.value;
  const settings = { prompt_concurrency_mode: mode };
  if (mode === 'manual') settings.prompt_concurrency = Number(form.elements.prompt_concurrency.value);
  return settings;
}

const contextUnits = { M: 1_000_000, K: 1_000 };

function showContextWindow(form, tokens, unit) {
  const { context_amount: amount, context_unit: select } = form.elements;
  select.value = unit;
  amount.dataset.unit = unit;
  amount.min = String(1 / contextUnits[unit]);
  amount.value = Number.isFinite(tokens) ? String(tokens / contextUnits[unit]) : '';
}

function readContextWindow(form) {
  const { context_amount: amount, context_unit: select } = form.elements;
  const scale = contextUnits[select.value];
  const tokens = Math.round(amount.valueAsNumber * scale);
  if (!Number.isSafeInteger(tokens) || tokens < 1 || tokens / scale !== amount.valueAsNumber) {
    throw new Error('上下文上限须大于零，M 最多保留 6 位小数，K 最多保留 3 位小数。');
  }
  return { context_window: tokens, context_window_unit: select.value };
}

for (const form of [settingsForm, $('resume-form')]) {
  const { context_amount: amount, context_unit: select } = form.elements;
  select.addEventListener('change', () => {
    const previous = amount.dataset.unit;
    const tokens = Math.round(amount.valueAsNumber * contextUnits[previous]);
    if (amount.value && tokens / contextUnits[previous] !== amount.valueAsNumber) {
      select.value = previous;
      notice('请先将上限填写到整数 token 精度，再切换单位。', true);
      return;
    }
    showContextWindow(form, tokens, select.value);
  });
}

function scoringFields(container) {
  container.append($('scoring-fields').content.cloneNode(true));
  const enabled = container.querySelector('[name=hq_enabled]');
  const url = container.querySelector('[name=hq_url]');
  const unloadComfy = container.querySelector('[name=unload_comfy]');
  const unloadScorer = container.querySelector('[name=unload_scorer]');
  const button = container.querySelector('.test-scoring');
  const status = container.querySelector('.scoring-status');
  let version = 0;
  function sync() {
    version++;
    url.disabled = button.disabled = !enabled.checked;
    unloadComfy.disabled = unloadScorer.disabled = !enabled.checked;
    status.textContent = '';
  }
  enabled.addEventListener('change', sync);
  url.addEventListener('input', sync);
  button.addEventListener('click', async () => {
    if (!url.reportValidity()) return;
    const request = ++version;
    button.disabled = true;
    status.textContent = '正在检测…';
    try {
      const info = await http(route(project.id, 'hq-test'), { hq_url: url.value.trim() });
      if (request === version) status.textContent = '连接成功 · ' + info.model;
    } catch (error) {
      if (request === version) status.textContent = error.message;
    } finally {
      if (request === version) button.disabled = false;
    }
  });
  return { enabled, url, unloadComfy, unloadScorer, status, sync };
}

const initialScoring = scoringFields($('initial-scoring'));
const projectScoring = scoringFields($('project-scoring'));
$('edit-scoring').addEventListener('click', () => {
  projectScoring.enabled.checked = project.settings.hq_enabled;
  projectScoring.url.value = project.settings.hq_url;
  projectScoring.unloadComfy.checked = project.settings.unload_comfy;
  projectScoring.unloadScorer.checked = project.settings.unload_scorer;
  projectScoring.sync();
  $('scoring-dialog').showModal();
});
$('cancel-scoring').addEventListener('click', () => $('scoring-dialog').close());
$('scoring-form').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const id = project.id;
    const { enabled, url, status } = projectScoring;
    projectScoring.sync();
    try {
      const config = await http(route(id, 'hq-settings'), {
        hq_enabled: enabled.checked,
        unload_comfy: projectScoring.unloadComfy.checked,
        unload_scorer: projectScoring.unloadScorer.checked,
        hq_url: enabled.checked ? url.value.trim() : project.settings.hq_url
      });
      if (project?.id === id) Object.assign(project.settings, config);
    } catch (error) {
      status.textContent = error.message;
      return;
    }
    $('scoring-dialog').close();
    if (project.id !== id) return;
    if (project.status === 'ready') await openProject(id);
    notice('已保存本项目的美学评分设置。');
  });
});

function setup(state) {
  const fields = settingsForm.elements;
  settingsForm.reset();
  for (const [name, value] of Object.entries(state.settings)) {
    const field = fields.namedItem(name);
    if (field?.type === 'checkbox') field.checked = value;
    else if (field && field.type !== 'file') field.value = value;
  }
  initialScoring.sync();
  showContextWindow(settingsForm, state.settings.context_window, state.settings.context_window_unit);
  syncPromptConcurrency(settingsForm);
  $('initial-key').value = keys.get(state.id) || '';
  const source = { defaults: '已沿用上次分析时的设置。', project: '已沿用原项目设置。' };
  $('defaults-status').textContent = (source[state.settings_source] || '') +
    '点击「分析小说」并通过校验后，自动记住设置和上传文件。API Key 和诊断开关不沿用。';
  for (const field of ['guide', 'workflow']) showSetupFile(field, state.settings);
  resetPromptSkill(settingsForm, state.settings.prompt_skill);
  const preview = state.chapter_preview;
  $('chapter-preview').hidden = !preview;
  $('chapter-preview').open = Boolean(preview);
  $('chapter-preview-hint').hidden = !preview || preview.detected;
  $('chapter-preview-summary').textContent = 'TXT 章节预览 · ' + (preview?.titles.length ?? 0) + ' 章';
  const titles = document.createDocumentFragment();
  for (const title of preview?.titles ?? []) titles.append(element('li', title));
  $('chapter-preview-titles').replaceChildren(titles);
  startFeedback('填写文本模型 ID 后，点击「分析小说」。', false, state);
  density();
}

function startFeedback(text, error, state = project) {
  const feedback = $('start-feedback');
  feedback.textContent = text;
  feedback.classList.toggle('error', error);
  if (state?.status === 'imported') {
    $('project-status').textContent = error ? '启动失败 · 请检查设置' : '已导入 · 尚未开始';
    $('project-status').dataset.status = error ? 'error' : 'imported';
  }
}

function usesWaifu(url) {
  return /^http:\/\/(127\.0\.0\.1|localhost|\[::1\]):9934\/?$/i.test(url);
}

function updateHqPanel() {
  const images = project.scenes.flatMap(scene => scene.candidates.filter(c =>
    c.status === 'done' && c.file && (c.card_revision ?? 0) === (scene.card_revision ?? 0)));
  const scored = images.filter(c => Number.isFinite(c.hq)).length;
  $('hq-count').textContent = '最新批次已评分 ' + scored + ' / ' + images.length + ' 张';
  const enabled = project.settings.hq_enabled;
  $('hq-hint').hidden = $('hq-apply').hidden = !enabled;
  $('hq-fill').disabled = !enabled;
  $('hq-fill').hidden = !enabled || scored === images.length;
  $('hq-apply').disabled = !project.scenes.some(scene =>
    scene.hq_recommended && scene.selected && scene.selected !== scene.hq_recommended &&
    !scene.manual_selection && !scene.skipped);
  const url = project.settings.hq_url;
  const service = usesWaifu(url) ? 'Waifu Scorer V3 · ' + url : url;
  $('hq-status').textContent = enabled ? (project.hq_warning || service) : '自动评分已关闭，保留历史分数。';
}

function runHq(apply) {
  return action(async () => {
    const id = project.id;
    const status = $('hq-status');
    const button = $(apply ? 'hq-apply' : 'hq-fill');
    if (apply && !confirm('将全书未锁定的已选图片换为美学评分推荐，保留手选和已跳过的场景。继续吗？')) return;
    button.disabled = true;
    status.textContent = apply ? '正在更新选图…' : '正在补评，首次加载模型需要一些时间…';
    try {
      const result = await http(route(id, apply ? 'apply-hq' : 'hq'), {});
      if (id !== selectedProject) return;
      await openProject(id);
      if (id !== selectedProject) return;
      status.textContent = apply ? '已更新 ' + result.changed + ' 幕，请导出新版 EPUB。'
        : result.warning || '已补评 ' + Object.keys(result.scores).length + ' 张，原有选择已保留。';
    } catch (error) {
      button.disabled = false;
      status.textContent = error.message;
    }
  });
}

$('hq-fill').addEventListener('click', () => runHq(false));
$('hq-apply').addEventListener('click', () => runHq(true));

function drawProgress(state) {
  updateProjectEditor(state);
  $('edit-prompt-settings').hidden = !state.can_edit_prompts;
  $('merge-review-cards').hidden = !state.can_merge_cards;
  $('merge-ready-cards').hidden = !state.can_merge_cards;
  const analyzing = state.operation === 'analyze';
  const titles = { imported: '已导入 · 尚未开始', running: analyzing ? '正在分析小说' : '正在批量出图',
    queued: '等待执行', paused: '任务等待恢复', error: '任务已暂停', review_cards: '分析完成 · 待检查角色卡',
    pausing: '正在暂停任务', canceling: '正在取消任务', canceled: '任务已取消',
    ready: state.stage === 'canceled' ? '重绘已取消' : '已完成批量出图' };
  const stages = { connection: analyzing ? '正在准备分析' : '正在检查 ComfyUI 连接', planning: analyzing ? '正在分析小说' : '正在准备绘图提示词',
    drawing: '正在生成候选图', hq: '正在进行美学评分', export: '正在导出 EPUB' };
  const active = runningStatuses.includes(state.status);

  const canceling = state.status === 'canceling' || cancelRequests.has(state.id);
  const pausing = state.status === 'pausing';
  const stopping = pausing || canceling;
  const canceled = state.status === 'canceled';
  const canStartNew = state.status === 'canceling' || state.stage === 'canceled';
  const cancel = $('cancel-job');
  cancel.hidden = !state.can_cancel && !canceling;
  cancel.disabled = canceling;
  cancel.textContent = canceling ? '正在取消…' : canceled ? '重试取消' : '取消任务';
  const pause = $('pause-to-edit');
  pause.hidden = !pausing && (canceling || !state.can_pause_to_edit);
  pause.disabled = pausing;
  pause.textContent = pausing ? '正在暂停…' : '暂停并修改角色卡';
  const editCards = $('edit-paused-cards');
  const ready = state.status === 'ready';
  const anchor = ready ? $(editingCards ? 'merge-review-cards' : 'merge-ready-cards') : $('new-task');
  if (editCards.nextElementSibling !== anchor) anchor.before(editCards);
  editCards.hidden = !state.can_edit_cards || canceling;
  editCards.textContent = editingCards ? '收起角色卡' : '修改角色卡';
  editCards.setAttribute('aria-expanded', String(editingCards));
  $('new-task').hidden = !canStartNew;
  $('resume-canceled').hidden = !canceled || editingCards;
  $('job-actions').hidden = cancel.hidden && pause.hidden && (ready || editCards.hidden) && !canceled && !canStartNew;
  $('project-status').textContent = state.status === 'running' ? stages[state.stage] || titles.running : titles[state.status];
  $('project-status').dataset.status = state.status;
  $('job').hidden = state.status === 'imported' || state.status === 'review_cards';
  $('job-title').textContent = titles[state.status] || '';
  $('job-message').textContent = state.status === 'paused' && state.stage !== 'paused'
    ? '可以继续上次未完成的任务。' : state.message;
  $('job-progress').hidden = !active;
  $('job-connection').hidden = true;
  const [done, total, failed] = state.progress || [0, 0, 0];
  const remaining = total - done - failed;
  const outstanding = remaining && !stopping
    ? `，${remaining} 张${active ? '待完成' : '未完成'}` : '';
  $('job-count').textContent = total ? `候选图 ${done} 张已完成，${failed} 张失败${outstanding}`
    : active && !analyzing && !stopping ? '准备完成后，候选图会自动进入 ComfyUI 队列。' : '';
}

function draw(state, resetForm = false) {
  const switchingProject = project?.id !== state?.id;
  const redraw = state?.last_redraw;
  if (switchingProject || (state?.status === 'ready' && redraw?.export !== project?.last_redraw?.export)) {
    $('scene-filter').value = redraw?.ids.length ? 'redrawn' : 'all';
  }
  if (switchingProject || !state?.can_edit_cards) editingCards = false;
  if (state && openCardsWhenPaused === state.id && !runningStatuses.includes(state.status)) {
    editingCards = state.can_edit_cards;
    openCardsWhenPaused = null;
  }
  project = state;
  $('edit-project').disabled = !state;
  $('import-panel').hidden = !!state;
  $('project-panel').hidden = !state;
  $('edit-scoring').hidden = !state || state.status === 'imported' || runningStatuses.includes(state.status);
  $('setup').hidden = !state || state.status !== 'imported';
  $('card-review').hidden = !state || (state.status !== 'review_cards' && !editingCards);
  $('review').hidden = !state || state.status !== 'ready' || editingCards;
  $('job').hidden = !state;
  if (!state) return;
  $('book-meta').textContent = `${(state.source_format || 'epub').toUpperCase()} · ${projectMetaLabel(state)}`;
  $('project-title').textContent = state.project_name || '插图项目';
  const latest = state.exports.at(-1);
  for (const id of ['download', 'download-bottom']) {
    const download = $(id);
    download.hidden = !latest;
    if (latest) download.href = route(state.id, latest.filename);
    else download.removeAttribute('href');
  }
  if (state.status === 'imported' && resetForm) setup(state);
  drawProgress(state);
  const resume = state.status === 'error' || state.status === 'paused';
  $('resume-form').hidden = !resume && !(editingCards && state.can_edit_paused_cards);
  $('resume-budget').hidden = !['analyze', 'initial'].includes(state.operation);
  if (resume || state.status === 'canceled') {
    $('resume-key').value = keys.get(state.id) || '';
    $('resume-url').value = state.settings.api_url;
    $('resume-model').value = state.settings.api_model;
    $('resume-comfy').value = state.settings.comfy_url;
    showContextWindow($('resume-form'), state.settings.context_window, state.settings.context_window_unit);
    $('resume-tokens-per-han-char').value = state.settings.tokens_per_han_char;
    $('resume-context-split-percent').value = state.settings.context_split_percent;
    setPromptConcurrency($('resume-form'), state.settings);
  }
  if (state.status === 'review_cards' || editingCards) drawCardReview(state);
  if (state.status === 'ready') {
    $('review-key').value = keys.get(state.id) || '';
    drawReview();
  }
}

function projectMetaLabel(state) {
  return `${state.chapter_count} 章 · ${state.id.slice(0, 8)}`;
}

function projectLabel(state) {
  return state.project_name ? `${state.project_name} · ${state.id.slice(0, 8)}` : projectMetaLabel(state);
}

function showFile(input, savedName, emptyText, clear = null) {
  const row = input.closest('.file-row');
  const status = row.querySelector('[role="status"]');
  const file = input.files[0];
  if (clear) clear.closest('label').hidden = !savedName;
  const active = file || (savedName && !clear?.checked);
  row.querySelector('[data-file-action]').textContent = active ? '替换文件' : '选择文件';
  status.classList.toggle('active-file', Boolean(active));
  status.textContent = file ? '已选择 ' + file.name
    : clear?.checked ? '待移除 ' + savedName
    : savedName ? '已保存 ' + savedName : emptyText;
}

function showWorkflow(input, settings, clear) {
  const saved = settings.workflow && (settings.workflow_name || '工作流');
  showFile(input, saved, '出图前请上传 API 格式 JSON', clear);
}

async function readWorkflow(file) {
  try {
    return JSON.parse(await file.text());
  } catch {
    throw new Error('无法读取工作流文件。请上传 ComfyUI 导出的 API 格式 JSON。');
  }
}

function showPromptSkillStatus(form, skill) {
  const fields = form.elements;
  showFile(fields.prompt_skill_file, skill?.name, '未添加 Skill', fields.clear_prompt_skill);
}

function resetPromptSkill(form, skill) {
  const fields = form.elements;
  fields.prompt_skill_file.value = '';
  fields.clear_prompt_skill.checked = false;
  showPromptSkillStatus(form, skill);
}

async function readPromptSkill(form, current) {
  const file = form.elements.prompt_skill_file.files[0];
  if (!file) return form.elements.clear_prompt_skill.checked ? null : current ?? null;
  if (!file.name.toLowerCase().endsWith('.md')) throw new Error('请选择 Markdown 格式的 Skill 文件。');
  const bytes = await file.arrayBuffer();
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes).trim();
  } catch {
    throw new Error('请将 Skill 文件保存为 UTF-8 后重新上传。');
  }
  if (!text || text.includes('\0')) throw new Error('请选择有内容的 UTF-8 Markdown 文件。');
  return { name: file.name, text };
}

for (const form of [settingsForm, $('prompt-settings-form')]) {
  const file = form.elements.prompt_skill_file;
  const clear = form.elements.clear_prompt_skill;
  file.addEventListener('change', () => {
    if (file.files.length) clear.checked = false;
    showPromptSkillStatus(form, project?.settings.prompt_skill);
  });
  clear.addEventListener('change', () => {
    if (clear.checked) file.value = '';
    showPromptSkillStatus(form, project?.settings.prompt_skill);
  });
}

function updateProjectEditor(state) {
  const busy = !state.can_delete;
  $('project-busy').hidden = !busy;
  for (const id of ['project-name', 'save-project-name', 'project-workflow', 'ask-delete-project',
    'confirm-delete-project', 'log-raw-scene-responses', 'save-project-diagnostics']) {
    $(id).disabled = busy;
  }
  $('save-project-workflow').disabled = busy || !$('project-workflow').files.length;
  for (const [id, filename] of [['scene-errors-log', 'text-api-errors.jsonl'],
    ['scene-responses-log', 'text-api-responses.jsonl']]) {
    const link = $(id);
    link.hidden = !(state.scene_logs || []).includes(filename);
    link.href = route(state.id, filename);
  }
}

function showDeleteConfirmation(show) {
  $('project-settings').hidden = show;
  $('project-delete-confirm').hidden = !show;
  $('project-editor-feedback').textContent = '';
  $('project-editor-feedback').classList.remove('error');
}

function savedCard(card) {
  return card.override ?? { traits: card.traits, tag: '' };
}

function readCardEditor(editor) {
  const traits = Array.from(editor.querySelectorAll('[data-character-trait]'), (field) => field.value.trim()).filter(Boolean);
  const tag = editor.querySelector('[data-character-tag]')?.value.trim() ?? '';
  return { traits, tag };
}

function openCharacterPreview(projectId, key, card, editor, cardKey, paused) {
  const closet = editor.readWardrobe();
  const dialog = element('dialog', undefined, 'panel character-preview');
  dialog.setAttribute('aria-label', '角色预览');
  const header = element('div', undefined, 'preview-header');
  header.append(element('h2', characterLabel(card) + ' · 临时预览'), wardrobeButton('关闭', () => dialog.close()));
  const form = element('form');
  const fields = element('fieldset');
  const views = element('div', undefined, 'card-actions');
  const angles = [['front', '正面'], ['left', '左侧（朝左）'], ['right', '右侧（朝右）'], ['back', '背面']];
  const checks = angles.map(([value, label]) => {
    const box = element('input');
    box.type = 'checkbox';
    box.checked = value === 'front';
    const option = element('label');
    option.append(box, label);
    views.append(option);
    return box;
  });
  const selected = () => angles.filter((_, index) => checks[index].checked);
  const count = element('input');
  Object.assign(count, {type: 'number', min: '1', max: '20', value: '1', required: true});
  const outfit = element('select');
  outfit.append(new Option('AI自行设计服装', 'auto'), new Option('散装 · 手动搭配', ''),
    ...closet.outfits.map(row => new Option('套装 · ' + row.name, row.id)));
  if (closet.outfits.length) outfit.value = closet.outfits[0].id;
  outfit.options[1].disabled = !closet.items.length;
  const controls = element('div', undefined, 'wardrobe-controls');
  controls.append(wardrobeLabel('服装', outfit), wardrobeLabel('生成组数（1～20）', count));
  const pieces = element('div', undefined, 'preview-pieces');
  const choices = [];
  for (const group of [...project.wardrobe_groups, ...closet.groups]) {
    const items = closet.items.filter(item => item.group === group.id);
    if (!items.length) continue;
    const select = element('select');
    select.append(new Option('留空', ''), ...items.map(item => new Option(item.prompt, item.id)));
    choices.push(select);
    pieces.append(wardrobeLabel(group.label, select));
  }
  const details = element('p', '', 'hint');
  const apiKey = element('input');
  Object.assign(apiKey, {type: 'password', autocomplete: 'off', placeholder: '按需填写', value: cardKey().value});
  const keyLabel = wardrobeLabel('文本 API Key', apiKey);
  controls.append(keyLabel);
  const designs = [];
  function showLook() {
    keyLabel.hidden = outfit.value !== 'auto';
    const suit = closet.outfits.find(row => row.id === outfit.value);
    pieces.hidden = !!outfit.value;
    if (outfit.value === 'auto') {
      details.textContent = '每组先由文本模型设计一套新服装，同组各角度使用相同服装描述。不读取或修改衣柜。';
      return;
    }
    details.textContent = suit ? closet.items.filter(item => suit.item_ids.includes(item.id))
      .map(item => item.prompt).join(' · ') : '未选单品时由绘图模型根据角色卡决定着装。';
  }
  outfit.onchange = showLook;
  showLook();
  fields.append(views, controls, pieces, details);
  const actions = element('div', undefined, 'card-actions');
  const start = element('button', '生成预览', 'primary');
  let stopped = false;
  const stop = wardrobeButton('停止后续生成', () => {
    stopped = true;
    stop.disabled = true;
    status.textContent = '正在等待当前请求完成…';
  });
  stop.hidden = true;
  const status = element('p', '', 'hint');
  status.setAttribute('role', 'status');
  actions.append(start, stop, status);
  function updateTotal() {
    const total = selected().length * count.valueAsNumber;
    start.disabled = !selected().length || !count.validity.valid;
    start.textContent = start.disabled ? '请选择角度和组数' : '生成预览（' + total + ' 张）';
  }
  fields.oninput = updateTotal;
  updateTotal();
  form.append(fields, actions);
  const gallery = element('div', undefined, 'preview-gallery');
  let groupCount = 0;
  const urls = [];
  function clearImages() {
    gallery.replaceChildren();
    urls.splice(0).forEach(url => URL.revokeObjectURL(url));
  }
  dialog.append(header, element('p', '使用当前未保存的角色卡和项目工作流。同组共用种子，每个角度单独出图。新组追加在下方，关闭后清空预览。', 'hint'), form, gallery);
  dialog.addEventListener('close', () => {
    stopped = true;
    clearImages();
    dialog.remove();
  });
  form.onsubmit = async event => {
    event.preventDefault();
    if (fields.disabled || start.disabled) return;
    const look = outfit.value === 'auto' ? 'auto' : outfit.value ? {outfit_id: outfit.value}
      : choices.filter(choice => choice.value).map(choice => ({id: choice.value}));
    const body = {character: key, appearance: readCardEditor(editor), wardrobe: look === 'auto' ? undefined : closet, look};
    const outfitLabel = outfit.selectedOptions[0].textContent;
    const requested = selected();
    const groups = count.valueAsNumber;
    const total = groups * requested.length;
    stopped = false;
    fields.disabled = start.disabled = true;
    stop.hidden = stop.disabled = false;
    status.classList.remove('danger-text');
    let done = 0;
    try {
      for (let group = 1; group <= groups && !stopped; group++) {
        if (look === 'auto') {
          status.textContent = '正在为第 ' + (groupCount + 1) + ' 组设计服装…';
          const design = await http(route(projectId, 'preview-outfit'), {
            character: key, appearance: body.appearance, previous: designs.slice(-20),
            key: apiKey.value.trim(), settings: paused ? resumeSettings() : {},
          });
          if (stopped || !dialog.open) break;
          body.outfit = design.outfit;
        }
        const bits = crypto.getRandomValues(new Uint16Array(3));
        const seed = bits[0] * 2 ** 32 + bits[1] * 65536 + bits[2];
        const row = element('div', undefined, 'preview-row');
        for (const [view, label] of requested) {
          if (stopped) break;
          status.textContent = '正在生成 ' + (done + 1) + ' / ' + total + ' · ' + label;
          const response = await fetch(route(projectId, 'preview-character'), {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({...body, view, seed}),
          });
          if (!response.ok) throw new Error((await response.json()).error || '预览失败');
          const blob = await response.blob();
          if (!dialog.open) return;
          if (!row.childElementCount) {
            groupCount++;
            gallery.append(element('h3', '第 ' + groupCount + ' 组 · ' + outfitLabel));
            if (look === 'auto') {
              designs.push(body.outfit);
              gallery.append(element('p', body.outfit, 'hint'));
            }
            gallery.append(row);
          }
          const image = element('img');
          image.src = URL.createObjectURL(blob);
          urls.push(image.src);
          image.alt = label;
          const enlarge = wardrobeButton('', () => {
            $('candidate-preview-image').src = image.src;
            $('candidate-preview-image').alt = label;
            candidatePreview.showModal();
          });
          enlarge.append(image, label);
          row.append(enlarge);
          done++;
        }
      }
      status.textContent = (stopped && done < total ? '已停止，完成 ' : '已完成 ') + done + ' / ' + total;
    } catch (error) {
      status.classList.add('danger-text');
      status.textContent = error.message;
    } finally {
      stop.hidden = true;
      fields.disabled = false;
      updateTotal();
    }
  };
  document.body.append(dialog);
  dialog.showModal();
}

function drawCardEditor(key, card, allowRedraw) {
  const editor = element('article', undefined, 'card-editor panel');
  editor.dataset.cardId = key;
  editor.append(element('h3', characterLabel(card)));
  if (card.aliases?.length) editor.append(element('p', '其他称谓 ' + card.aliases.join('、'), 'hint'));
  if (card.inferred) editor.append(element('p', '外貌含模型补全。', 'hint'));
  const tag = document.createElement('input');
  tag.type = 'text';
  tag.dataset.characterTag = '';
  tag.placeholder = '例如 #neta';
  tag.spellcheck = false;
  const tagLabel = element('label', '人物标签（可选）');
  tagLabel.append(tag);
  editor.append(tagLabel);

  const traits = element('div', undefined, 'trait-list');
  traits.setAttribute('role', 'group');
  traits.setAttribute('aria-label', '固定外貌特征');
  const actions = element('div', undefined, 'card-actions');
  const add = element('button', '添加特征');
  const clear = element('button', '清空外貌');
  const reset = element('button', '恢复生成版');
  for (const button of [add, clear, reset]) button.type = 'button';
  actions.append(add, clear, reset);

  const preview = element('pre');
  function updatePreview() {
    const values = readCardEditor(editor);
    preview.textContent = [values.tag, ...values.traits].filter(Boolean).join(', ') || '请添加外貌特征或人物标签。';
    clear.disabled = !traits.childElementCount;
  }
  function addTrait(value) {
    const row = element('div', undefined, 'trait-row');
    const field = document.createElement('textarea');
    field.rows = 1;
    field.dataset.characterTrait = '';
    field.value = value;
    field.setAttribute('aria-label', '外貌特征');
    field.spellcheck = false;
    const remove = element('button', '删除');
    remove.type = 'button';
    remove.setAttribute('aria-label', '删除此条外貌特征');
    remove.addEventListener('click', () => {
      row.remove();
      updatePreview();
      add.focus();
    });
    row.append(field, remove);
    traits.append(row);
    return field;
  }
  function loadValues(values) {
    tag.value = values.tag;
    traits.replaceChildren();
    values.traits.forEach(addTrait);
    updatePreview();
  }
  add.addEventListener('click', () => {
    addTrait('').focus();
    updatePreview();
  });
  clear.addEventListener('click', () => {
    traits.replaceChildren();
    updatePreview();
  });
  reset.addEventListener('click', () => loadValues({ traits: card.traits, tag: '' }));
  editor.addEventListener('input', updatePreview);

  const evidence = element('details');
  evidence.append(element('summary', '查看生成版和外貌依据'), element('p', card.traits.join(', '), 'hint'));
  if (card.evidence?.length) {
    const list = element('ul', undefined, 'hint');
    for (const row of card.evidence) list.append(element('li', row.description));
    evidence.append(list);
  } else {
    evidence.append(element('p', '分析时未提取到明确的原文外貌特征。', 'hint'));
  }
  const output = element('div');
  output.append(element('p', '人物提示词预览', 'hint'), preview);
  editor.append(element('strong', '固定外貌'), traits, actions, output, evidence);
  if (allowRedraw) {
    const label = element('label');
    const redraw = document.createElement('input');
    redraw.type = 'checkbox';
    redraw.dataset.redrawCard = '';
    label.append(redraw, ' 即使角色卡未修改，也重绘此人物的出场场景');
    editor.append(label);
  }
  const projectId = project.id;
  const paused = editingCards && project.can_edit_paused_cards;
  const cardKey = () => $(paused ? 'resume-key' : 'card-key');
  const readAppearance = () => readCardEditor(editor);
  const clothing = buildWardrobeEditor(card, project.wardrobe_groups, {
      apiKey: () => cardKey().value,
      readAppearance,
      preview: (value, wardrobe, resolutions) => http(route(projectId, 'preview-wardrobe'), {
        character: key, text: value, wardrobe, resolutions,
      }),
      generate: (preferences, keyValue, wardrobe) => {
        cardKey().value = keyValue;
        keys.set(projectId, keyValue);
        return http(route(projectId, 'generate-wardrobe'), {
          character: key, appearance: readAppearance(), wardrobe, preferences, key: keyValue,
          settings: paused ? resumeSettings() : {},
        });
      },
    });
  editor.append(clothing.panel);
  editor.readWardrobe = clothing.read;
  actions.append(wardrobeButton('预览角色', () => openCharacterPreview(projectId, key, card, editor, cardKey, paused)));
  loadValues(savedCard(card));
  return editor;
}

function drawScenePlan(state) {
  const review = state.status === 'review_cards';
  $('scene-plan').hidden = !review;
  $('card-form').hidden = review && !state.scenes.length;
  if (!review) return;
  const rows = state.scene_exceptions || [];
  const skipped = rows.reduce((sum, row) => sum + row.skipped, 0);
  const missing = rows.reduce((sum, row) => sum + row.missing, 0);
  $('scene-plan-totals').textContent = [
    '原定 ' + (state.target + skipped) + ' 幕', '已选 ' + state.scenes.length + ' 幕',
    'AI 留空 ' + skipped + ' 幕', '仍缺 ' + missing + ' 幕',
  ].join(' · ');
  $('scene-plan-details').hidden = !rows.length;
  $('scene-plan-list').replaceChildren(...rows.map(row => {
    const range = row.first === row.last ? row.first : row.first + '～' + row.last;
    const label = state.settings.mode === 'book' ? '全书' : row.first ? '第 ' + range + ' 章'
      : state.settings.mode === 'chapter' ? '第 ' + row.group + ' 章' : '第 ' + row.group + ' 组';
    const parts = [label];
    if (row.skipped) parts.push('AI 留空 ' + row.skipped + ' 幕');
    if (row.missing) parts.push('仍缺 ' + row.missing + ' 幕');
    return element('li', parts.join(' · '));
  }));
  $('empty-new-task').hidden = Boolean(state.scenes.length);
}

function drawCardReview(state) {
  const cards = Object.entries(state.cards);
  const paused = editingCards && state.can_edit_paused_cards;
  const allowRedraw = paused && state.operation !== 'analyze';
  let message = '已选场景没有需要审核的角色卡，可以直接出图。';
  if (cards.length) {
    message = '逐条调整外貌特征。';
    message += '只想使用人物标签时，清空原外貌即可。';
  }
  if (allowRedraw) message += '改卡后会重绘该人物的出场场景，旧图保留供对照。';
  drawScenePlan(state);
  if (!state.scenes.length && !editingCards) message = '没有可绘制的场景。可以调整选幕要求后重新分析。';
  const ready = state.status === 'ready';
  if (ready) message = '修改角色后，重绘该角色出场且未跳过的场景，每幕生成 ' + state.settings.candidate_count +
    ' 张。多人同幕只重绘一次，新图生成成功后解除该幕旧图的锁定，只从新图中选用。旧图仍可手动选回。';
  $('redraw-changed-cards').hidden = !ready;
  $('redraw-changed-cards').disabled = !ready;
  $('save-cards').textContent = ready ? '仅保存角色卡' : '保存角色卡';
  $('card-review-summary').textContent = message;
  $('generate').hidden = state.status === 'ready';
  $('card-key-field').hidden = paused;
  $('resume-without-cards').hidden = !paused;
  $('generate').textContent = allowRedraw ? '保存并继续' : editingCards
    ? '保存并继续分析' : '开始出图并自动导出';
  $('card-key').value = keys.get(state.id) || '';
  $('save-cards').hidden = !cards.length;
  $('card-feedback').textContent = '';
  $('card-feedback').classList.remove('error');
  $('card-editors').replaceChildren(...cards.map(([key, card]) => drawCardEditor(key, card, allowRedraw)));
}

function updateRerenderButtons() {
  $('rerender').disabled = $('rerender-bottom').disabled = marked.size === 0;
}

function drawReview() {
  const scenes = project.scenes;
  const selected = scenes.filter((scene) => !scene.skipped && scene.selected).length;
  $('review-meta').textContent = `已选 ${selected} 张 · 目标 ${project.target} 张`;
  updateRerenderButtons();
  const cards = Object.values(project.cards);
  $('cards-panel').hidden = !cards.length;
  $('cards').replaceChildren(...cards.map((card) => {
    const row = element('div', undefined, 'card-line');
    row.append(element('strong', characterLabel(card) + (card.inferred ? ' · 含补全外貌' : '')), element('p', card.appearance));
    return row;
  }));
  const redrawIds = new Set(project.last_redraw?.ids);
  const filter = $('scene-filter');
  filter.querySelector('option[value="redrawn"]').hidden = !redrawIds.size;
  const visible = scenes.filter((scene) => filter.value === 'all'
    || (filter.value === 'redrawn' && redrawIds.has(scene.id))
    || (filter.value === 'selected' && scene.selected && !scene.skipped)

    || (filter.value === 'unselected' && !scene.selected && !scene.skipped)
    || (filter.value === 'skipped' && scene.skipped));
  $('scenes').replaceChildren(...(visible.length ? visible.map(drawScene) : [element('p', '当前没有场景。', 'hint')]));
  updateHqPanel();
}

function drawScene(scene) {
  const id = project.id;
  const article = element('article', undefined, 'panel scene');
  const header = element('div', undefined, 'scene-header');
  const heading = element('div');
  heading.append(element('h3', scene.title), element('p', `${scene.chapter_title} · ${scene.anchor}${scene.skipped ? ' · 已跳过' : ''}`, 'hint'));
  const actions = element('div', undefined, 'scene-actions');
  const label = element('label');
  const checkbox = element('input');
  checkbox.type = 'checkbox';
  checkbox.checked = marked.has(scene.id);
  checkbox.addEventListener('change', () => {
    if (checkbox.checked) marked.add(scene.id);
    else marked.delete(scene.id);
    updateRerenderButtons();
  });
  label.append(checkbox, ' 重绘');
  const skip = element('button', scene.skipped ? '恢复插图' : '跳过此幕');
  skip.addEventListener('click', () => changeScene(id, { id: scene.id, skipped: !scene.skipped }));
  const latest = scene.candidates.filter(c => c.status === 'done' && c.file &&
    (c.card_revision ?? 0) === (scene.card_revision ?? 0));
  const ranked = latest.filter(c => Number.isFinite(c.hq)).map(c => c.hq).sort((a, b) => b - a);
  actions.append(label, skip);
  header.append(heading, actions);
  article.append(header, element('p', scene.text, 'passage'));
  if (scene.card_redraw_count) article.append(element('p', '重绘时将更新本幕提示词。', 'hint'));
  const gallery = element('div', undefined, 'gallery');
  for (const [index, candidate] of [...scene.candidates.entries()].reverse()) {
    if (candidate.status === 'superseded') continue;
    const option = element('div', undefined, 'candidate' + (scene.selected === candidate.id && !scene.skipped ? ' chosen' : ''));
    if (candidate.file) {
      const preview = element('a');
      preview.href = route(id, 'images/' + candidate.file);
      preview.className = 'candidate-zoom';
      preview.setAttribute('aria-haspopup', 'dialog');
      const image = element('img');
      image.src = preview.href;
      image.alt = `${scene.title} · 候选 ${index + 1}`;
      image.loading = 'lazy';
      preview.append(image);
      preview.addEventListener('click', (event) => {
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        const enlarged = $('candidate-preview-image');
        enlarged.alt = image.alt;
        enlarged.src = preview.href;
        candidatePreview.showModal();
      });
      const selected = scene.selected === candidate.id && !scene.skipped;
      const best = scene.hq_recommended === candidate.id;
      const current = (candidate.card_revision ?? 0) === (scene.card_revision ?? 0);
      const result = element('div', undefined, 'hq-result');
      let label = current && latest.length > 1 ? '待评分' : '未评分';
      if (Number.isFinite(candidate.hq)) {
        label = usesWaifu(project.settings.hq_url)
          ? 'Waifu ' + (candidate.hq * 10).toFixed(3) + ' / 10'
          : '美学 ' + (candidate.hq * 100).toFixed(2) + '%';
      }
      result.hidden = !project.settings.hq_enabled && !Number.isFinite(candidate.hq);
      result.append(element('strong', label));
      if (best) result.append(element('span', '推荐', 'hq-best'));
      else if (current && scene.hq_recommended && Number.isFinite(candidate.hq)) {
        result.append(element('span', '第 ' + (ranked.indexOf(candidate.hq) + 1) + ' 名', 'hint'));
      }
      const choose = element('button', selected
        ? (scene.manual_selection ? '已锁定 · 解除锁定' : '已选 · 锁定此图') : '选用候选 ' + (index + 1));
      choose.type = 'button';
      choose.addEventListener('click', () => {
        if (selected && scene.manual_selection) changeScene(id, { id: scene.id, unlock: true }, '已解除锁定，当前选图保持不变。');
        else changeScene(id, { id: scene.id, selected: candidate.id });
      });
      option.append(element('strong', '候选 ' + (index + 1)), preview, result, choose);
      if ((candidate.card_revision ?? 0) !== (scene.card_revision ?? 0)) {
        option.append(element('p', '历史候选', 'hint'));
      }
    } else {
      option.append(element('p', `候选 ${index + 1} · ${candidate.status === 'failed' ? '生成失败' : '待生成'}`, 'hint'));
      if (candidate.error) option.append(element('p', candidate.error, 'hint'));
    }
    if (candidate.positive && candidate.negative) {
      const info = element('details', undefined, 'candidate-info');
      info.append(element('summary', '实际提示词与造型'));
      for (const line of describeLooks(candidate.looks, project.cards, candidate.clothing)) {
        info.append(element('p', line, 'hint'));
      }
      for (const [key, items] of Object.entries(candidate.plot_items || {})) {
        for (const item of items) {
          const name = project.cards[key]?.name || key;
          info.append(element('p', `${name}　${item.prompt}（${plotStatus(item)}）`, 'hint'));
        }
      }
      info.addEventListener('toggle', () => {
        if (!info.open || info.querySelector('pre')) return;
        info.append(element('p', '正向', 'hint'), element('pre', candidate.positive),
          element('p', '负向', 'hint'), element('pre', candidate.negative));
      });
      option.append(info);
    }
    gallery.append(option);
  }
  article.append(gallery);
  const details = element('details');
  const form = element('form', undefined, 'edit-prompts');
  const fields = {};
  const pendingPlot = Object.values(scene.plot_status || {}).flat()
    .filter((item) => !['applied', 'disabled'].includes(item.status)).length;
  const editLabel = pendingPlot ? `调整提示词与本幕造型（${pendingPlot} 项剧情道具待确认）` : '调整提示词与本幕造型';
  details.append(element('summary', editLabel));
  for (const [key, label] of [['positive', '正向正文'], ['negative', '负向正文']]) {
    const labelNode = element('label', label);
    const field = element('textarea');
    field.rows = key === 'positive' ? 3 : 2;
    field.required = !scene.card_redraw_count;
    field.value = scene[key];
    labelNode.append(field);
    fields[key] = field;
    form.append(labelNode);
  }
  const actors = new Map();
  const clothingInputs = new Map();
  const plotEditors = new Map();
  for (const [index, key] of scene.cast.entries()) {
    const section = element('fieldset', undefined, 'scene-person');
    section.append(element('legend', 'Person ' + (index + 1) + ' · ' + characterLabel(project.cards[key])));
    const row = scene.people?.[key];
    const inputs = {};
    for (const [field, title] of [['position', '站位'], ['action', '动作'], ['props', '道具（每行一项）']]) {
      const label = element('label', title);
      const input = element('textarea');
      input.rows = 2;
      input.value = field === 'props' ? (row?.props ?? []).join('\n') : row?.[field] ?? '';
      input.defaultValue = input.value;
      label.append(input);
      section.append(label);
      inputs[field] = input;
    }
    if (!project.cards[key].wardrobe?.enabled) {
      const label = element('label', '本幕服装（自由文本）');
      const input = element('textarea');
      input.rows = 2;
      input.maxLength = 600;
      input.value = scene.looks?.[key] ? '' : scene.clothing?.[key]?.text || '';
      input.defaultValue = input.value;
      label.append(input);
      section.append(label);
      clothingInputs.set(key, input);
    }
    const plot = buildPlotEditor(scene.plot_items?.[key] || [],
      new Map((scene.plot_status?.[key] || []).map((item) => [item.id, item])),
      [...project.wardrobe_groups, ...(project.cards[key].wardrobe?.groups || [])]);
    section.append(plot.panel);
    plotEditors.set(key, plot);
    actors.set(key, inputs);
    form.append(section);
  }
  const looks = element('div');
  let lookEditor;
  details.addEventListener('toggle', () => {
    if (!details.open || lookEditor) return;
    lookEditor = buildSceneWardrobe(scene, project.cards, project.wardrobe_groups);
    looks.append(lookEditor.panel);
  });
  for (const line of describeLooks(scene.looks, project.cards)) form.append(element('p', line, 'hint'));
  form.append(looks, element('p', '程序会把每人的角色卡、本幕服装和场景动作放在一起。', 'hint'));
  const controls = element('div', undefined, 'card-actions');
  const save = element('button', '保存设置');
  const render = element('button', '重绘此幕');
  const shuffle = element('button', '随机换装并重绘');
  const needsPlot = scene.cast.some((key) => !Object.hasOwn(scene.plot_items || {}, key));
  const detect = element('button', needsPlot ? '重写提示词、识别剧情道具并重绘' : '重写提示词并重绘');
  render.value = 'render';
  render.className = 'primary';
  shuffle.value = 'shuffle';
  detect.value = 'detect';
  shuffle.hidden = !scene.cast.some((key) => project.cards[key].wardrobe?.enabled && project.cards[key].wardrobe.items.length);
  detect.hidden = !needsPlot && !Object.values(scene.clothing || {}).some((row) => row.text && !row.manual);
  controls.append(save, render, shuffle, detect);
  const feedback = element('p', '', 'hint');
  feedback.setAttribute('role', 'status');
  form.append(controls, feedback);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    action(async () => {
      const method = event.submitter?.value;
      const values = {};
      const changedActors = [...actors.values()].some((row) =>
        Object.values(row).some((field) => field.value !== field.defaultValue));
      if (changedActors) {
        values.people = Object.fromEntries([...actors].map(([key, row]) => [key, {
          position: row.position.value, action: row.action.value,
          props: row.props.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
        }]));
      }
      if (fields.positive.value !== scene.positive || fields.negative.value !== scene.negative || changedActors) {
        values.positive = fields.positive.value;
        values.negative = fields.negative.value;
      }
      const changes = lookEditor?.read() || {};
      if (Object.keys(changes).length) values.looks = changes;
      const clothing = Object.fromEntries([...clothingInputs].filter(([, input]) => input.value !== input.defaultValue)
        .map(([key, input]) => [key, input.value.trim()]));
      if (Object.keys(clothing).length) values.clothing = clothing;
      const plotItems = Object.fromEntries([...plotEditors].flatMap(([key, editor]) => {
        const rows = editor.read();
        return rows === null ? [] : [[key, rows]];
      }));
      if (Object.keys(plotItems).length) values.plot_items = plotItems;
      feedback.classList.remove('error');
      try {
        if (method === 'render' || method === 'shuffle' || method === 'detect') {
          const count = $('rerender-count');
          if (!count.reportValidity()) return;
          if (method === 'shuffle') values.shuffle = true;
          if (method === 'detect') values.detect_plot = true;
          feedback.textContent = '正在提交重绘任务…';
          await http(route(id, 'rerender'), { ids: [scene.id], count: Number(count.value), scope: 'scene',
            key: $('review-key').value.trim(), edits: { [scene.id]: values } });
        } else {
          await http(route(id, 'scene'), { id: scene.id, ...values });
          notice('已保存此幕的提示词和搭配。');
        }
        await openProject(id);
      } catch (error) {
        feedback.textContent = error.message;
        feedback.classList.add('error');
      }
    });
  });
  details.append(form);
  article.append(details);
  return article;
}

async function refreshList() {
  const items = await http('/api/projects');
  const list = $('projects');
  list.replaceChildren(new Option('新项目', ''), ...items.map((item) => new Option(projectLabel(item), item.id)));
  list.value = selectedProject;
}

async function openProject(id, resetForm = false) {
  const version = ++viewVersion;
  clearTimeout(polling);
  selectedProject = id;
  const next = id ? await http(route(id)) : null;
  if (version !== viewVersion) return;
  draw(next, resetForm);
  if (next && runningStatuses.includes(next.status)) polling = setTimeout(() => poll(id), 1700);
}

async function openImportedProject(id) {
  marked.clear();
  await openProject(id, true);
  localStorage.setItem('epub-illustrator-project', id);
  await refreshList();
}

async function poll(id) {
  if (id !== selectedProject) return;
  const version = viewVersion;
  try {
    const info = await http(route(id, 'progress'));
    if (version !== viewVersion) return;
    if (runningStatuses.includes(info.status)) {
      if (project?.id === id) project.scene_logs = info.scene_logs;
      drawProgress(info);
      polling = setTimeout(() => poll(id), 1700);
    } else {
      await openProject(id);
    }
  } catch (error) {
    if (version !== viewVersion) return;
    const connection = $('job-connection');
    connection.textContent = `暂时无法刷新进度，正在重试。${error.message}`;
    connection.hidden = false;
    polling = setTimeout(() => poll(id), 3500);
  }
}

function changeScene(id, data, message = '已更新选图。可以导出新版 EPUB。') {
  return action(async () => {
    await http(route(id, 'scene'), data);
    await openProject(id);
    notice(message);
  });
}

$('projects').addEventListener('change', () => action(async () => {
  marked.clear();
  const id = $('projects').value;
  localStorage.setItem('epub-illustrator-project', id);
  await openProject(id, true);
}));

$('edit-project').addEventListener('click', () => {
  if (locked || !project) return;
  $('project-dialog-meta').textContent = projectLabel(project);
  $('project-name').value = project.project_name || '';
  $('project-workflow').value = '';
  showWorkflow($('project-workflow'), project.settings);
  $('log-raw-scene-responses').checked = project.settings.log_raw_scene_responses;
  updateProjectEditor(project);
  showDeleteConfirmation(false);
  $('project-dialog').showModal();
  const focus = $('project-name').disabled ? $('close-project-editor') : $('project-name');
  focus.focus();
});
$('close-project-editor').addEventListener('click', () => $('project-dialog').close());
$('ask-delete-project').addEventListener('click', () => {
  showDeleteConfirmation(true);
  $('back-project-editor').focus();
});
$('back-project-editor').addEventListener('click', () => {
  showDeleteConfirmation(false);
  $('ask-delete-project').focus();
});
$('project-workflow').addEventListener('change', () => {
  showWorkflow($('project-workflow'), project.settings);
  updateProjectEditor(project);
});
$('project-editor').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!project || !project.can_delete || !$('project-delete-confirm').hidden) return;
  const saveWorkflow = event.submitter?.id === 'save-project-workflow';
  const saveDiagnostics = event.submitter?.id === 'save-project-diagnostics';
  const file = $('project-workflow').files[0];
  if (saveWorkflow && !file) return;
  action(async () => {
    const { id } = project;
    const feedback = $('project-editor-feedback');
    const fields = $('project-editor-fields');
    feedback.textContent = saveWorkflow ? '正在保存工作流…' : saveDiagnostics ? '正在保存诊断设置…' : '正在保存名称…';
    feedback.classList.remove('error');
    fields.disabled = true;
    try {
      if (saveWorkflow) {
        const { workflow } = await http(route(id, 'workflow'), { workflow: await readWorkflow(file), workflow_name: file.name });
        project.settings.workflow = workflow;
        project.settings.workflow_name = file.name;
        $('workflow').value = '';
        $('clear-workflow').checked = false;
        showSetupFile('workflow', project.settings);
        $('project-dialog').close();
        notice('ComfyUI 工作流已保存。');
        return;
      }
      if (saveDiagnostics) {
        const enabled = $('log-raw-scene-responses').checked;
        const saved = await http(route(id, 'diagnostics'), { log_raw_scene_responses: enabled });
        project.settings.log_raw_scene_responses = saved.log_raw_scene_responses;
        feedback.textContent = '诊断设置已保存。';
        return;
      }
      const saved = await http(route(id, 'rename'), { name: $('project-name').value.trim() });
      project.project_name = saved.project_name;
      $('project-title').textContent = saved.project_name || '插图项目';
      $('project-dialog').close();
      await refreshList();
      notice('项目名称已保存。');
    } catch (error) {
      feedback.textContent = error.message;
      feedback.classList.add('error');
    } finally {
      fields.disabled = false;
    }
  });
});
$('confirm-delete-project').addEventListener('click', () => action(async () => {
  if (!project || $('project-delete-confirm').hidden || $('confirm-delete-project').disabled) return;
  const { id } = project;
  const feedback = $('project-editor-feedback');
  const fields = $('project-editor-fields');
  feedback.textContent = '正在删除项目…';
  feedback.classList.remove('error');
  fields.disabled = true;
  try {
    await http(route(id, 'delete'), { confirm: id });
    keys.delete(id);
    marked.clear();
    localStorage.removeItem('epub-illustrator-project');
    $('project-dialog').close();
    await openProject('');
    await refreshList();
    notice('项目已删除。');
  } catch (error) {
    feedback.textContent = error.message;
    feedback.classList.add('error');
  } finally {
    fields.disabled = false;
  }
}));

$('book').addEventListener('change', () => action(async () => {
  const input = $('book');
  const file = input.files[0];
  if (!file) return;
  input.value = '';
  const extension = file.name.split('.').at(-1).toLowerCase();
  if (extension !== 'txt' && extension !== 'epub') throw new Error('请选择 EPUB 或 TXT 文件。');
  notice('正在导入 ' + extension.toUpperCase() + '…');
  const result = await http('/api/import', file, extension === 'txt' ? 'text/plain' : 'application/epub+zip');
  await openImportedProject(result.id);
  notice('');
}));
settingsForm.elements.mode.addEventListener('change', density);
function showSetupFile(field, settings) {
  const clear = $('clear-' + field);
  if (field === 'workflow') showWorkflow($(field), settings, clear);
  else showFile($(field), settings.guide && (settings.guide_name || '提示词指南'), '未添加提示词指南', clear);
}

for (const field of ['guide', 'workflow']) {
  const input = $(field);
  const clear = $('clear-' + field);
  input.addEventListener('change', () => {
    if (input.files.length) clear.checked = false;
    showSetupFile(field, project.settings);
  });
  clear.addEventListener('change', () => {
    if (clear.checked) input.value = '';
    showSetupFile(field, project.settings);
  });
}

$('reset-defaults').addEventListener('click', () => action(async () => {
  if (!project || project.status !== 'imported') return;
  if (!confirm('恢复当前表单的初始设置并清除下次导入的默认配置？已选文件和未提交的修改将清空，其他项目不受影响。')) return;
  const id = project.id;
  const state = await http(route(id, 'reset-defaults'), {});
  keys.delete(id);
  if (project?.id === id) {
    draw(state, true);
    notice('已恢复初始设置。');
  }
}));

settingsForm.addEventListener('submit', (event) => {
  event.preventDefault();
  const invalid = settingsForm.querySelector(':invalid');
  if (invalid) {
    const label = invalid.labels?.[0]?.textContent.trim() || invalid.name;
    const message = invalid.validity.valueMissing ? `请先填写「${label}」。` : `请检查「${label}」的填写格式。`;
    startFeedback(message, true);
    invalid.reportValidity();
    return;
  }
  action(async () => {
    const { id } = project;
    const button = $('start-job');
    button.disabled = true;
    button.textContent = '正在提交任务…';
    startFeedback('正在提交任务…', false);
    $('project-status').textContent = '正在提交任务';
    try {
      const fields = settingsForm.elements;
      const settings = { ...project.settings, ...readContextWindow(settingsForm) };
      for (const [name, value] of Object.entries(settings)) {
        const field = fields.namedItem(name);
        if (field?.type === 'checkbox') settings[name] = field.checked;
        else if (field && !field.disabled && field.type !== 'file') settings[name] = typeof value === 'number' ? Number(field.value) : field.value;
      }
      for (const field of ['guide', 'workflow']) {
        const file = $(field).files[0];
        if (file) {
          settings[field] = field === 'workflow' ? await readWorkflow(file) : await file.text();
          settings[field + '_name'] = file.name;
        } else if ($('clear-' + field).checked) {
          settings[field] = field === 'workflow' ? null : '';
          settings[field + '_name'] = '';
        }
      }
      settings.prompt_skill = await readPromptSkill(settingsForm, settings.prompt_skill);
      const key = $('initial-key').value.trim();
      keys.set(id, key);
      const info = await http(route(id, 'start'), { settings, key });
      if (info.defaults_warning) notice(info.defaults_warning, true);
      draw({ ...project, ...info, settings });
      polling = setTimeout(() => poll(id), 0);
    } catch (error) {
      startFeedback(error.message, true);
    } finally {
      button.disabled = false;
      button.textContent = '分析小说';
    }
  });
});
$('pause-to-edit').addEventListener('click', () => action(async () => {
  if (!project || cancelRequests.has(project.id)) return;
  const { id } = project;
  const button = $('pause-to-edit');
  button.disabled = true;
  openCardsWhenPaused = id;
  try {
    await http(route(id, 'pause'), {});
    await openProject(id);
  } catch (error) {
    openCardsWhenPaused = null;
    button.disabled = false;
    throw error;
  }
}));
$('edit-paused-cards').addEventListener('click', () => {
  if (locked || !project?.can_edit_cards || cancelRequests.has(project.id)) return;
  if (editingCards && project.status === 'ready' && Object.keys(cardChanges()).length &&
      !confirm('放弃尚未保存的角色卡修改并返回审图页吗？')) return;
  editingCards = !editingCards;
  $('card-review').hidden = !editingCards;
  if (project.status === 'ready') $('review').hidden = editingCards;
  else $('resume-form').hidden = !editingCards && project.status === 'canceled';
  drawProgress(project);
  if (editingCards) drawCardReview(project);
});
function cardChanges() {
  return Object.fromEntries([...$('card-editors').children].flatMap((editor) => {
    const key = editor.dataset.cardId;
    const values = readCardEditor(editor);
    const saved = project.cards[key];
    const clothing = editor.readWardrobe();
    const changed = JSON.stringify(values) !== JSON.stringify(savedCard(saved));
    const savedClothing = { ...blankWardrobe(), ...saved.wardrobe };
    if (JSON.stringify(clothing) !== JSON.stringify(savedClothing)) values.wardrobe = clothing;
    return changed || values.wardrobe ? [[key, values]] : [];
  }));
}

function characterLabel(card) {
  return card.scope ? card.name + ' · 第 ' + card.scope + ' 章' : card.name;
}

for (const id of ['merge-review-cards', 'merge-ready-cards']) {
  $(id).addEventListener('click', () => {
    if (locked || !project?.can_merge_cards) return;
    for (const field of ['merge-source', 'merge-target']) {
      $(field).replaceChildren(new Option('请选择角色', ''),
        ...Object.entries(project.cards).map(([key, card]) => new Option(characterLabel(card), key)));
    }
    $('merge-feedback').textContent = '';
    $('merge-dialog').showModal();
  });
}
$('close-merge').addEventListener('click', () => $('merge-dialog').close());
$('merge-form').addEventListener('submit', (event) => {
  event.preventDefault();
  action(async () => {
    const { id } = project;
    const feedback = $('merge-feedback');
    const source = $('merge-source').value;
    const target = $('merge-target').value;
    const cards = $('card-review').hidden ? {} : cardChanges();
    try {
      await http(route(id, 'merge-characters'), { source, target, cards });
      $('merge-dialog').close();
      await openProject(id);
      notice('角色已合并。受影响的已出图场景可以重新绘制。');
    } catch (error) {
      feedback.textContent = error.message;
      feedback.classList.add('error');
    }
  });
});

$('edit-prompt-settings').addEventListener('click', () => {
  if (locked || !project?.can_edit_prompts) return;
  const form = $('prompt-settings-form');
  for (const key of promptSettingFields) form.elements.namedItem(key).value = project.settings[key] || '';
  setPromptConcurrency(form, project.settings);
  form.elements.replace_plot_clothing.checked = project.settings.replace_plot_clothing;
  resetPromptSkill(form, project.settings.prompt_skill);
  $('prompt-settings-feedback').textContent = '';
  $('prompt-dialog').showModal();
});
$('close-prompt-settings').addEventListener('click', () => $('prompt-dialog').close());
$('prompt-settings-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  action(async () => {
    const { id } = project;
    try {
      const settings = Object.fromEntries(promptSettingFields.map((key) => [key, form.elements.namedItem(key).value]));
      Object.assign(settings, readPromptConcurrency(form));
      settings.replace_plot_clothing = form.elements.replace_plot_clothing.checked;
      if (form.elements.prompt_skill_file.files.length || form.elements.clear_prompt_skill.checked) {
        settings.prompt_skill = await readPromptSkill(form, project.settings.prompt_skill);
      }
      await http(route(id, 'prompt-settings'), settings);
      $('prompt-dialog').close();
      if ($('card-review').hidden) {
        await openProject(id);
      } else {
        // Refresh settings and pending redraws while preserving unsaved card edits.
        const updated = await http(route(id));
        project.settings = updated.settings;
        project.scenes = updated.scenes;
      }
      notice('提示词设置已保存。');
    } catch (error) {
      const feedback = $('prompt-settings-feedback');
      feedback.textContent = error.message;
      feedback.classList.add('error');
    }
  });
});
$('review-key').addEventListener('input', (event) => {
  if (project) keys.set(project.id, event.target.value.trim());
});

$('card-form').addEventListener('submit', (event) => {
  event.preventDefault();
  action(async () => {
    const { id } = project;
    const generate = event.submitter?.id === 'generate';
    const redrawChanges = event.submitter?.id === 'redraw-changed-cards';
    const paused = editingCards && project.can_edit_paused_cards;
    const editors = Array.from($('card-editors').children);
    const cards = cardChanges();
    const redrawCards = editors.filter((editor) => editor.querySelector('[data-redraw-card]')?.checked)
      .map((editor) => editor.dataset.cardId);
    const feedback = $('card-feedback');
    const hasEdits = Object.keys(cards).length > 0 || redrawCards.length > 0;
    const key = $(paused ? 'resume-key' : 'card-key').value.trim();
    keys.set(id, key);
    const fields = $('card-fields');
    fields.disabled = true;
    feedback.classList.remove('error');
    feedback.textContent = redrawChanges ? '正在保存并安排重绘…' : !generate ? '正在保存角色卡…' : paused ? '正在继续任务…' : '正在提交出图任务…';
    try {
      const body = { cards, key, redraw_cards: redrawCards, redraw_changes: redrawChanges };
      if (paused && generate) {
        await submitResume(id, { ...(hasEdits ? body : { key }), settings: resumeSettings() });
      } else {
        const result = await http(route(id, generate ? 'generate' : 'cards'), body);
        if (project.status === 'ready') {
          editingCards = false;
          if (result.redraw_count) {
            marked.clear();
            notice('角色卡已保存，已安排重绘 ' + result.redraw_count + ' 幕。');
          } else {
            notice(redrawChanges ? '已保存，没有需要重绘的出场场景。' : '角色卡已保存。');
          }
        }
        if (!cancelRequests.has(id)) await openProject(id);
        if (!generate) feedback.textContent = paused && project.operation !== 'analyze'
          ? '角色卡已保存。恢复任务时会重绘已安排的场景。' : '角色卡已保存。';
      }
    } catch (error) {
      feedback.textContent = error.message;
      feedback.classList.add('error');
    } finally {
      fields.disabled = false;
    }
  });
});

function resumeSettings() {
  const settings = {
    api_url: $('resume-url').value, api_model: $('resume-model').value, comfy_url: $('resume-comfy').value,
    ...readPromptConcurrency($('resume-form')),
  };
  if (!$('resume-budget').hidden) {
    Object.assign(settings, readContextWindow($('resume-form')));
    settings.tokens_per_han_char = Number($('resume-tokens-per-han-char').value);
    settings.context_split_percent = Number($('resume-context-split-percent').value);
  }
  return settings;
}

async function submitResume(id, body) {
  const request = http(route(id, 'resume'), body);
  resumeRequest = { id, request };
  try {
    await request;
    if (!cancelRequests.has(id)) await openProject(id);
  } finally {
    resumeRequest = null;
  }
}

$('resume-form').addEventListener('submit', (event) => {
  event.preventDefault();
  action(async () => {
    if (editingCards && (Object.keys(cardChanges()).length ||
        $('card-editors').querySelector('[data-redraw-card]:checked')) &&
        !confirm('放弃本次未保存的角色卡修改和重绘勾选，按已保存的内容继续任务吗？')) return;
    const { id } = project;
    const key = $('resume-key').value.trim();
    keys.set(id, key);
    const buttons = [$('resume-job'), $('resume-without-cards')];
    for (const button of buttons) button.disabled = true;
    try {
      await submitResume(id, { key, settings: resumeSettings() });
    } finally {
      for (const button of buttons) button.disabled = false;
    }
  });
});
$('resume-canceled').addEventListener('click', () => {
  $('resume-canceled').hidden = true;
  $('job-actions').hidden = $('cancel-job').hidden && $('new-task').hidden && $('edit-paused-cards').hidden;
  $('resume-form').hidden = false;
  $('resume-key').focus();
});
async function startNewTask(button) {
  const { id } = project;
  button.disabled = true;
  try {
    const next = await http(route(id, 'new-task'), {});
    const key = keys.get(id);
    if (key) keys.set(next.id, key);
    await openImportedProject(next.id);
    notice('已为当前小说创建新任务。调整设置后，点击「分析小说」。');
  } finally {
    button.disabled = false;
  }
}
for (const button of [$('new-task'), $('empty-new-task')]) {
  button.addEventListener('click', () => action(() => startNewTask(button)));
}
$('cancel-job').addEventListener('click', async () => {
  const id = project?.id;
  if (!id || cancelRequests.has(id)) return;
  cancelRequests.add(id);
  const button = $('cancel-job');
  button.disabled = true;
  button.textContent = '正在取消…';
  notice('');
  try {
    if (resumeRequest?.id === id) await resumeRequest.request.catch(() => {});
    await http(route(id, 'cancel'), {});
    cancelRequests.delete(id);
    if (id === selectedProject) await openProject(id);
  } catch (error) {
    if (id === selectedProject) {
      button.disabled = false;
      button.textContent = project.status === 'canceled' ? '重试取消' : '取消任务';
      notice(error.message, true);
    }
  } finally {
    cancelRequests.delete(id);
  }
});
const candidatePreview = $('candidate-preview');
let previewBackdropPressed = false;
candidatePreview.addEventListener('pointerdown', (event) => {
  previewBackdropPressed = event.target === candidatePreview;
});
candidatePreview.addEventListener('click', (event) => {
  if (previewBackdropPressed && event.target === candidatePreview) candidatePreview.close();
});
candidatePreview.addEventListener('close', () => {
  if (candidatePreview.open) return;
  previewBackdropPressed = false;
  $('candidate-preview-image').removeAttribute('src');
});
$('close-candidate-preview').addEventListener('click', () => candidatePreview.close());

$('scene-filter').addEventListener('change', drawReview);
const rerenderMarked = () => action(async () => {
  if (!marked.size) return;
  const field = $('rerender-count');
  if (!field.reportValidity()) return;
  const { id } = project;
  await http(route(id, 'rerender'), { ids: [...marked], count: Number(field.value), key: $('review-key').value.trim() });
  marked.clear();
  await openProject(id);
});
$('rerender').addEventListener('click', rerenderMarked);
$('rerender-bottom').addEventListener('click', rerenderMarked);
$('export').addEventListener('click', () => action(async () => {
  const { id } = project;
  await http(route(id, 'export'), {});
  await openProject(id);
  notice('新版 EPUB 已导出。');
}));

action(async () => {
  await refreshList();
  const last = localStorage.getItem('epub-illustrator-project') || '';
  if ([...$('projects').options].some((option) => option.value === last)) {
    $('projects').value = last;
    await openProject(last, true);
  }
});
