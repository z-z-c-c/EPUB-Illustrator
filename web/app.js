'use strict';

// Tabs stay registered while idle, even when the browser suspends timers.
{
  const endpoint = '/api/tabs/' + crypto.randomUUID().replaceAll('-', '') + '/';
  window.addEventListener('pageshow', () => navigator.sendBeacon(endpoint + 'ping'));
  window.addEventListener('pagehide', () => navigator.sendBeacon(endpoint + 'close'));
}

const $ = (id) => document.getElementById(id);
const settingsForm = $('settings');
const promptSettingFields = ['prompt_format', 'reasoning_effort', 'positive_prefix', 'positive_suffix', 'negative_prefix', 'negative_suffix'];
const sceneOutputFields = ['scene_output_base_tokens', 'scene_output_tokens_per_scene'];
const analysisBatchFields = ['analysis_batch_scene_limit', 'identity_concurrency', 'identities_per_batch',
  'card_concurrency', 'cards_per_batch'];
const liveBatchFields = {identity_audit: 'identity_concurrency', character_cards: 'card_concurrency'};
const concurrencyTitles = {identity_audit: '核对角色称谓', character_cards: '整理角色卡', prompting: '提示词'};
for (const id of ['initial-prompt-fields', 'project-prompt-fields']) {
  const fields = $('prompt-fields').content.cloneNode(true);
  if (id === 'project-prompt-fields') fields.querySelector('[data-analysis-only]').remove();
  $(id).append(fields);
}
const promptRequestFields = $('prompt-request-fields').content;
for (const id of ['initial-prompt-request-fields', 'resume-prompt-request-fields']) {
  const fields = promptRequestFields.cloneNode(true);
  const effort = fields.querySelector('[name="reasoning_effort"]').closest('label');
  $(id).closest('form').querySelector('.text-api-row').append(effort);
  $(id).append(fields);
}
$('project-prompt-fields').querySelector('[name="prompt_format"]').closest('label')
  .after(promptRequestFields.cloneNode(true));
for (const form of [settingsForm, $('prompt-settings-form'), $('resume-form'), $('concurrency-form')]) {
  form.elements.prompt_concurrency_mode.addEventListener('change', () => syncPromptConcurrency(form));
  form.elements.prompt_concurrency.addEventListener('input', (event) => clampPromptConcurrency(event.currentTarget));
}
for (const form of [settingsForm, $('prompt-settings-form'), $('resume-form')]) {
  form.elements.limit_scene_output.addEventListener('change', () => syncSceneOutputFields(form));
}
const keys = new Map();
const keyFields = ['initial-key', 'resume-key', 'card-key', 'review-key'].map($);
const marked = new Set();
const reviewPageSize = $('review-page-size');
const savedReviewPageSize = localStorage.getItem('epub-illustrator-review-page-size');
if (['10', '20', '50', '100'].includes(savedReviewPageSize)) reviewPageSize.value = savedReviewPageSize;
const reviewPagers = [$('review-pager-top'), $('review-pager-bottom')];
for (const pager of reviewPagers) pager.append($('review-pager-template').content.cloneNode(true));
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

function syncKeyFields(key, source) {
  for (const field of keyFields) {
    if (field !== source) field.value = key;
  }
}

function rememberKey(id, value, source) {
  const key = value.trim();
  keys.set(id, key);
  if (project?.id === id) syncKeyFields(key, source);
  return key;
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

function syncSceneOutputFields(form) {
  const enabled = form.elements.limit_scene_output.checked;
  for (const name of sceneOutputFields) form.elements[name].disabled = !enabled;
}

function setSceneOutputFields(form, settings) {
  form.elements.limit_scene_output.checked = settings.limit_scene_output;
  for (const name of sceneOutputFields) form.elements[name].value = settings[name];
  syncSceneOutputFields(form);
}

function readSceneOutputFields(form) {
  const settings = {limit_scene_output: form.elements.limit_scene_output.checked};
  if (settings.limit_scene_output) {
    for (const name of sceneOutputFields) settings[name] = form.elements[name].valueAsNumber;
  }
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

const languageLabels = {prefer_zh: '中英兼容，优先中文', prefer_en: '中英兼容，优先英文', english_only: '纯英文'};
function syncLanguage(changePrefix = false) {
  const fields = settingsForm.elements;
  const mode = fields.prompt_language.value;
  const zh = mode === 'prefer_zh';
  const enabled = fields.translate_features.checked;
  $('translation-options').hidden = zh;
  $('language-help').textContent = zh ? 'AI 优先用中文描述，英文输入原样保留，不调用翻译。'
    : 'AI 使用英文撰写绘图提示词。';
  const previewRule = mode === 'english_only'
    ? '预览时先翻译需要的内容，可能额外调用文本模型。'
    : '角色预览允许中英文混用，不额外调用翻译。';
  $('translation-help').textContent = enabled
    ? '特征和服装用中文展示，正式出图前批量翻译修改内容，可能产生费用。' + previewRule
    : mode === 'english_only' ? '不会自动翻译。请用英文填写绘图内容。' : '用户输入原样用于绘图。';
  const prefix = fields.positive_prefix;
  const defaults = ['anime-style illustration.best quality,', '动漫风格插画，最佳画质，'];
  if (changePrefix && defaults.includes(prefix.value)) prefix.value = defaults[Number(zh)];
}
settingsForm.elements.prompt_language.onchange = () => syncLanguage(true);
settingsForm.elements.translate_features.onchange = () => syncLanguage();

function setup(state) {
  const fields = settingsForm.elements;
  settingsForm.reset();
  for (const [name, value] of Object.entries(state.settings)) {
    const field = fields.namedItem(name);
    if (field?.type === 'checkbox') field.checked = value;
    else if (field && field.type !== 'file') field.value = value;
  }
  syncLanguage();
  initialScoring.sync();
  showContextWindow(settingsForm, state.settings.context_window, state.settings.context_window_unit);
  syncPromptConcurrency(settingsForm);
  syncSceneOutputFields(settingsForm);
  const source = { defaults: '已沿用上次分析时的设置。', project: '已沿用原项目设置。' };
  $('defaults-status').textContent = (source[state.settings_source] || '') +
    '点击「分析小说」并通过校验后，自动记住设置和上传文件。API Key 在当前页面按项目复用，诊断开关不沿用。';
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
  const {scored, images, can_apply: canApply} = project.review_stats;
  $('hq-count').textContent = '最新批次已评分 ' + scored + ' / ' + images + ' 张';
  const enabled = project.settings.hq_enabled;
  $('rerender-score').disabled = !enabled;
  $('rerender-score-label').title = enabled ? '适用于单幕和批量重绘；每幕只有一张成图时可手动补评。' : '请先在项目中启用自动美学评分。';
  $('hq-hint').hidden = $('hq-apply').hidden = !enabled;
  $('hq-fill').disabled = !enabled;
  $('hq-fill').hidden = !enabled || scored === images;
  $('hq-apply').disabled = !canApply;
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
  const supplementing = state.operation === 'supplement';
  const analyzing = state.operation === 'analyze' || supplementing;
  const analysisTitle = supplementing ? '正在补提取缺幕' : '正在分析小说';
  const titles = { imported: '已导入 · 尚未开始', running: analyzing ? analysisTitle : '正在批量出图',
    queued: '等待执行', paused: '任务等待恢复', error: '任务已暂停', review_cards: '分析完成 · 待检查角色卡',
    pausing: '正在暂停任务', canceling: '正在取消任务', canceled: '任务已取消',
    ready: state.stage === 'canceled' ? '重绘已取消' : '已完成批量出图' };
  const stages = { connection: analyzing ? '正在准备分析' : '正在检查 ComfyUI 连接', planning: analyzing ? analysisTitle : '正在准备绘图提示词',
    identity_audit: '正在核对角色称谓', character_cards: '正在整理角色卡',
    feature_translation: '正在翻译角色特征与服装', prompting: '正在撰写绘图提示词', drawing: '正在生成候选图', hq: '正在进行美学评分', export: '正在导出 EPUB' };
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
  const adjust = $('adjust-concurrency');
  adjust.hidden = !state.adjustable_concurrency_stage || stopping;
  adjust.dataset.stage = state.adjustable_concurrency_stage || '';
  const liveLimit = state.live_batch_limit ?? state.live_prompt_limit;
  adjust.dataset.limit = liveLimit ?? '';
  adjust.textContent = liveLimit ? '调整并发（当前上限 ' + liveLimit + '）' : '调整并发';
  if ($('concurrency-dialog').open &&
      (adjust.hidden || $('concurrency-form').dataset.stage !== adjust.dataset.stage)) $('concurrency-dialog').close();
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
  if (switchingProject) $('rerender-score').checked = true;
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
  if (!state) {
    syncKeyFields('');
    return;
  }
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
  syncKeyFields(keys.get(state.id) || '');
  drawProgress(state);
  const resume = state.status === 'error' || state.status === 'paused';
  $('resume-form').hidden = !resume && !(editingCards && state.can_edit_paused_cards);
  $('resume-budget').hidden = !['analyze', 'initial', 'supplement'].includes(state.operation);
  if (resume || state.status === 'canceled') {
    $('resume-url').value = state.settings.api_url;
    $('resume-model').value = state.settings.api_model;
    $('resume-comfy').value = state.settings.comfy_url;
    showContextWindow($('resume-form'), state.settings.context_window, state.settings.context_window_unit);
    $('resume-tokens-per-han-char').value = state.settings.tokens_per_han_char;
    $('resume-context-split-percent').value = state.settings.context_split_percent;
    const form = $('resume-form');
    for (const name of analysisBatchFields) {
      form.elements[name].value = state.settings[name];
    }
    form.elements.reasoning_effort.value = state.settings.reasoning_effort;
    setPromptConcurrency(form, state.settings);
    setSceneOutputFields(form, state.settings);
  }
  if (state.status === 'review_cards' || editingCards) drawCardReview(state);
  if (state.status === 'ready') drawReview();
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
    ['analysis-usage-log', 'analysis-usage.jsonl'],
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
  return card.editable_appearance;
}

function colorNotApplicable(value) {
  return ['不适用', 'not applicable', 'n/a'].includes(value.trim().toLowerCase());
}

// Show the Chinese wording while keeping untouched source values stable in drafts and IDs.
function featureLabel(card, source) {
  return project.settings.translate_features && Object.hasOwn(card.language_pairs || {}, source)
    ? card.language_pairs[source].zh : source;
}
function setFeatureField(field, card, source) {
  field.value = featureLabel(card, source);
  field.dataset.source = source;
  field.dataset.display = field.value;
  field.title = card.language_pairs?.[source]?.en || '';
  if (!field.dataset.translationHint) {
    field.dataset.translationHint = 'true';
    field.addEventListener('input', () => {
      field.title = card.language_pairs?.[readFeature(field)]?.en || '';
    });
  }
  return field;
}
function readFeature(field) {
  return field.value === field.dataset.display ? field.dataset.source : field.value.trim();
}

function readCardEditor(editor) {
  const traits = Array.from(editor.querySelectorAll('[data-character-trait]'), (field) => readFeature(field)).filter(Boolean);
  const tag = editor.querySelector('[data-character-tag]')?.value.trim() ?? '';
  const colors = Object.fromEntries([...editor.querySelectorAll('[data-character-color]')]
    .map((field) => [field.dataset.characterColor, field.disabled ? field.dataset.inapplicableValue : readFeature(field)]));
  const profile = Object.fromEntries([...editor.querySelectorAll('[data-character-profile]')]
    .map((field) => [field.dataset.characterProfile, readFeature(field)]));
  return { traits, tag, colors, ...profile };
}

function showAppearancePrompt(output, card, appearance) {
  const {translate_features: bilingual, prompt_language: mode} = project.settings;
  const pairs = card.language_pairs || {};
  const zh = mode === 'prefer_zh';
  const colors = {hair_color: /\bhair\b|头发|发色|[白黑红蓝棕银金灰紫粉绿橙黄]发$/i,
    eye_color: /\b(?:eyes?|irises)\b|眼睛|瞳[孔色]|[红黑蓝棕金紫绿灰]瞳/i, skin_color: /\b(?:skin|complexion)\b|肤色|皮肤|肌肤/i};
  const seen = new Set();
  let pending = 0;
  output.replaceChildren();
  function part(source, field, raw = false) {
    if (!source || (field && colorNotApplicable(source))) return;
    const pair = bilingual && !raw && Object.hasOwn(pairs, source) ? pairs[source] : null;
    const waiting = bilingual && !raw && !pair;
    let value = pair?.en || source;
    if (waiting) value = '{' + source + '}';
    else if (field && !colors[field].test(value)) value = (zh ? formColorLabels[field] : field.replace('_', ' ') + ' ') + value;
    if (seen.has(value) && !card.preserve_trait_repetitions) return;
    if (seen.size) output.append(', ');
    seen.add(value);
    const span = element('span', value);
    if (pair) span.title = pair.zh;
    if (waiting) {
      pending++;
      span.className = 'translation-pending';
    }
    output.append(span);
  }
  part(appearance.tag, null, true);
  part(appearance.body_form);
  for (const [key, value] of Object.entries(appearance.colors || {})) part(value, key);
  for (const value of appearance.traits) part(value);
  if (!seen.size) output.textContent = '还没有填写外貌';
  if (pending) output.append(element('small', pending + ' 项待翻译，正式绘图前自动处理', 'translation-note'));
  if (mode === 'english_only' && !bilingual && /[\u3400-\u9fff]/.test(output.textContent) && seen.size)
    output.append(element('small', '检测到中文，纯英文模式已关闭自动翻译。', 'translation-note'));
}

function openCharacterPreview(projectId, key, card, editor, cardKey, paused) {
  const strict = project.settings.prompt_language === 'english_only' && project.settings.translate_features;
  function applyPairs(result) {
    if (!result.language_pairs) return;
    card.language_pairs = {...card.language_pairs, ...result.language_pairs};
    for (const field of editor.querySelectorAll('[data-translation-hint]')) {
      const source = readFeature(field);
      if (Object.hasOwn(result.language_pairs, source)) setFeatureField(field, card, source);
    }
    editor.refreshPrompt?.();
  }
  const closet = editor.readWardrobe();
  const readAppearance = editor.readAppearance || (() => readCardEditor(editor));
  const dialog = element('dialog', undefined, 'panel character-preview');
  dialog.setAttribute('aria-label', '角色预览');
  const header = element('div', undefined, 'preview-header');
  header.append(element('h2', characterLabel(card) + ' · 临时预览'), wardrobeButton('关闭', () => dialog.close()));
  const form = element('form');
  const fields = element('fieldset');
  const views = element('div', undefined, 'card-actions');
  const appearanceAtOpen = readAppearance();
  const subjectKind = editor.readSubjectKind?.() || editor.querySelector('[data-subject-kind]').value;
  const useBodyFraming = subjectKind !== 'group' && appearanceAtOpen.form_kind === 'nonhumanoid';
  const angles = [['front', '正面'], ['left', '左侧（朝左）'],
    ['right', '右侧（朝右）'], ['back', '背面']];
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
  const separates = new Option('散装 · 手动搭配', '');
  separates.disabled = !closet.items.length;
  const allOutfits = new Option('全部套装（' + closet.outfits.length + ' 套）', 'all');
  allOutfits.disabled = !closet.outfits.length;
  outfit.append(new Option('AI自行设计服装', 'auto'), new Option('无服装', 'none'), separates, allOutfits,
    ...closet.outfits.map(row => new Option('套装 · ' + row.name, row.id)));
  if (closet.outfits.length) outfit.value = closet.outfits[0].id;
  if (appearanceAtOpen.clothing_policy && appearanceAtOpen.clothing_policy !== 'auto') outfit.value = 'none';
  const controls = element('div', undefined, 'wardrobe-controls');
  const countLabel = element('span');
  const framing = element('select');
  framing.append(new Option('人形角色', 'standard'), new Option('非人形角色', 'body'));
  framing.value = useBodyFraming ? 'body' : 'standard';
  controls.append(wardrobeLabel('服装', outfit));
  if (subjectKind !== 'group') controls.append(wardrobeLabel('构图', framing));
  controls.append(wardrobeLabel('', count));
  count.before(countLabel);
  const pieces = element('div', undefined, 'preview-pieces');
  const choices = [];
  for (const group of [...project.wardrobe_groups, ...closet.groups]) {
    const items = closet.items.filter(item => item.group === group.id);
    if (!items.length) continue;
    const select = element('select');
    select.append(new Option('留空', ''), ...items.map(item => new Option(featureLabel(card, item.prompt), item.id)));
    choices.push(select);
    pieces.append(wardrobeLabel(group.label, select));
  }
  const details = element('p', '', 'hint');
  const apiKey = element('input');
  Object.assign(apiKey, {type: 'password', autocomplete: 'off', spellcheck: false, placeholder: '按需填写', value: cardKey().value});
  const keyLabel = wardrobeLabel('文本 API Key', apiKey);
  controls.append(keyLabel);
  const designs = [];
  function showLook() {
    keyLabel.hidden = outfit.value !== 'auto' && !strict;
    const suit = closet.outfits.find(row => row.id === outfit.value);
    pieces.hidden = !!outfit.value;
    countLabel.textContent = outfit.value === 'all' ? '每套组数（1～20）' : '生成组数（1～20）';
    if (outfit.value === 'all') {
      details.textContent = '按衣柜顺序逐套生成，每组包含所有勾选的角度。';
      return;
    }
    if (outfit.value === 'auto') {
      details.textContent = '每组先由文本模型设计一套新服装，同组各角度使用相同服装描述。不读取或修改衣柜。';
      return;
    }
    if (outfit.value === 'none') {
      details.textContent = project.settings.prompt_language === 'prefer_zh'
        ? '在预览提示词中加入「无服装」。' : '在预览提示词中加入「no clothing」。';
      return;
    }
    details.textContent = suit ? closet.items.filter(item => suit.item_ids.includes(item.id))
      .map(item => featureLabel(card, item.prompt)).join(' · ') : '未选单品时由绘图模型根据角色卡决定着装。';
  }
  outfit.onchange = () => { showLook(); updateTotal(); };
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
  function previewLooks() {
    const mode = outfit.value;
    if (mode === 'all') {
      return closet.outfits.map(row => ({look: {outfit_id: row.id}, label: '套装 · ' + row.name}));
    }
    const look = mode === 'auto' || mode === 'none' ? mode : mode ? {outfit_id: mode}
      : choices.filter(choice => choice.value).map(choice => ({id: choice.value}));
    return [{look, label: outfit.selectedOptions[0].textContent}];
  }
  function updateTotal() {
    const total = previewLooks().length * selected().length * count.valueAsNumber;
    start.disabled = !total || !count.validity.valid;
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
    const appearance = readAppearance();
    const requested = selected();
    const groups = count.valueAsNumber;
    const plan = previewLooks().flatMap(entry => Array(groups).fill(entry));
    const total = plan.length * requested.length;
    const textKey = strict || outfit.value === 'auto' ? rememberKey(projectId, apiKey.value) : '';
    stopped = false;
    fields.disabled = start.disabled = true;
    stop.hidden = stop.disabled = false;
    status.classList.remove('danger-text');
    let done = 0;
    try {
      for (const {look, label: outfitLabel} of plan) {
        if (stopped || !dialog.open) break;
        const body = {character: key, appearance, subject_kind: subjectKind, wardrobe: typeof look === 'string' ? undefined : closet,
          look, body_preview: framing.value === 'body'};
        if (look === 'auto') {
          status.textContent = '正在为第 ' + (groupCount + 1) + ' 组设计服装…';
          const design = await http(route(projectId, 'preview-outfit'), {
            character: key, appearance: body.appearance, subject_kind: body.subject_kind, previous: designs.slice(-20),
            key: textKey, settings: paused ? resumeSettings() : {},
          });
          if (stopped || !dialog.open) break;
          body.outfit = design.outfit;
          applyPairs(design);
        } else if (strict) {
          status.textContent = '正在检查预览所需的英文特征…';
          const prepared = await http(route(projectId, 'preview-character'), {...body, key: textKey,
            prepare_only: true, view: requested[0][0], seed: 0, settings: paused ? resumeSettings() : {}});
          applyPairs(prepared);
          if (stopped || !dialog.open) break;
        }
        const bits = crypto.getRandomValues(new Uint16Array(3));
        const seed = bits[0] * 2 ** 32 + bits[1] * 65536 + bits[2];
        const row = element('div', undefined, 'preview-row');
        for (const [view, label] of requested) {
          if (stopped) break;
          status.textContent = '正在生成 ' + (done + 1) + ' / ' + total + ' · ' + outfitLabel + ' · ' + label;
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

function appearanceVersionChoices(card) {
  return [['', card.default_appearance_name || '默认形态'],
    ...Object.entries(card.appearance_versions || {}).map(([id, version]) => [id, version.name])];
}

function appearanceVersionLabel(card, id, name, includeGroup = true) {
  if (card.form_tree) {
    const {forms, default_form_id} = card.form_tree;
    const fid = id ? Object.keys(forms).find(key => forms[key].ref === id) : default_form_id;
    if (fid) return formPath(forms, fid) + (id ? '' : '（默认）');
  }
  const group = includeGroup ? formGroupFor(card, id) : null;
  return (group ? group.name + ' / ' : '') + name + (id ? '' : '（默认）');
}

function appearanceVersionSelect(card, current, skip) {
  const select = element('select');
  for (const [id, label] of appearanceVersionChoices(card)) {
    if (id === skip) continue;
    select.append(new Option(appearanceVersionLabel(card, id, label), id));
  }
  if ([...select.options].some(option => option.value === current)) select.value = current;
  select.options[select.selectedIndex].defaultSelected = true;
  return select;
}

function sceneAppearanceSelect(card, scene, slot) {
  const select = appearanceVersionSelect(card, scene.resolved_cast_versions?.[slot] || '');
  const binding = scene.tree_positions?.[slot];
  if (binding) {
    const base = [...select.options].find(o => o.value === binding.base_version);
    if (base) base.textContent += binding.manual_form_id ? ' · 恢复原绑定' : ' · 原绑定';
  }
  return select;
}

function sceneCardForVersion(card, version) {
  const tree = card.tree_view?.tree;
  if (tree) {
    const node = version ? Object.values(tree.forms).find(n => n.ref === version) : tree.forms[tree.default_form_id];
    if (node) return {...card, subject_kind: node.resolved.subject_kind, wardrobe: node.effective_wardrobe,
      editable_appearance: treeAppearance(node, card.override?.tag || '')};
  }
  const group = formGroupFor(card, version);
  if (!group) return card;
  const appearance = inheritedAppearance(inheritedBase(group, version), group.forms[version]);
  return {...card, wardrobe: group.forms[version].wardrobe, editable_appearance: appearance};
}

function openAppearanceVersion(projectId, character, card, version, remove) {
  const dialog = element('dialog', undefined, 'appearance-version-dialog');
  const form = element('form', undefined, 'form-section');
  const savedVersion = card.appearance_versions[version];
  const part = card.form_groups ? null : savedVersion;
  const name = savedVersion?.name || card.default_appearance_name;
  const controls = element('div', undefined, 'card-actions');
  const submit = element('button', remove ? '确认删除' : '保存版本');
  const hint = element('p', '', 'hint');
  hint.setAttribute('role', 'status');
  submit.className = remove ? 'danger' : 'primary';
  controls.append(wardrobeButton('取消', () => dialog.close()), submit);
  form.append(element('h3', (remove ? '删除外貌版本「' : '编辑外貌版本「') + name + '」'));
  const payload = {character, version};
  let readChanges;
  let loadAffected;
  if (remove) {
    const usage = element('div', undefined, 'form-removal-usage');
    usage.textContent = '正在读取使用此形态的幕…';
    form.append(usage);
    submit.disabled = true;
    loadAffected = async () => {
      try {
        const {scenes} = await http(route(projectId, 'appearance-version'), {...payload, preview_delete: true});
        if (!dialog.open) return;
        const sorted = [...scenes].sort((a, b) => a.chapter - b.chapter);
        const list = element('ol');
        for (const scene of sorted) {
          list.append(element('li', `第 ${scene.chapter} 章 · ${scene.title}` + (scene.active ? '' : '（备用幕）') +
            (scene.slots > 1 ? ` · ${scene.slots} 个出镜位` : '')));
        }
        usage.replaceChildren(element('p', `关联 ${scenes.length} 幕。已有候选图和提示词会保留。`));
        if (scenes.length) usage.append(list);
        const needsReplacement = scenes.length > 0 || !version;
        const select = element('select');
        select.required = needsReplacement;
        select.append(new Option('请选择替代形态', ''), ...appearanceVersionChoices(card)
          .filter(([id]) => id !== version)
          .map(([id, label]) => new Option(appearanceVersionLabel(card, id, label), 'v:' + id)));
        if (needsReplacement) usage.append(wardrobeLabel(version ? '这些幕改用的形态' : '新的默认形态', select));
        readChanges = () => ({delete: true, scene_ids: scenes.map(scene => scene.id),
          replacement: needsReplacement ? select.value.slice(2) : null});
        submit.disabled = false;
      } catch (error) {
        usage.textContent = error.message;
        usage.classList.add('error');
      }
    };
  } else {
    const title = element('input');
    Object.assign(title, {value: name, required: true});
    form.append(wardrobeLabel('版本名称', title));
    const fields = {};
    const colorFields = new Map();
    let traits;
    if (part) {
      const profile = {...part.profile, ...part.override};
      const colors = element('div', undefined, 'field-row');
      for (const [key, label] of [['hair_color', '发色'], ['eye_color', '瞳色'], ['skin_color', '肤色']]) {
        const field = element('input');
        const inapplicable = element('input');
        inapplicable.type = 'checkbox';
        inapplicable.checked = colorNotApplicable(profile.colors[key]);
        inapplicable.setAttribute('aria-label', label + '不适用');
        Object.assign(field, {value: inapplicable.checked ? '' : profile.colors[key], maxLength: 120});
        const sync = () => {
          field.disabled = inapplicable.checked;
          field.required = !inapplicable.checked;
        };
        sync();
        inapplicable.addEventListener('change', sync);
        const column = element('div', undefined, 'card-color-field');
        const heading = element('div', undefined, 'card-color-heading');
        const title = element('label', label);
        field.id = 'version-color-' + key;
        title.htmlFor = field.id;
        const option = element('label', undefined, 'card-color-option');
        option.append(inapplicable, '不适用');
        heading.append(title, option);
        column.append(heading, field);
        colors.append(column);
        colorFields.set(key, {field, inapplicable});
      }
      form.append(colors);
      fields.body_form = element('input');
      Object.assign(fields.body_form, {value: profile.body_form, maxLength: 240});
      fields.clothing_policy = element('select');
      fields.clothing_policy.append(new Option('自动选衣或补衣', 'auto'), new Option('仅用原文服装', 'grounded'),
        new Option('固定无服装', 'none'));
      fields.clothing_policy.value = profile.clothing_policy;
      traits = element('textarea');
      Object.assign(traits, {rows: 3, value: profile.traits.join('\n')});
      form.append(wardrobeLabel('整体体态（可选）', fields.body_form),
        wardrobeLabel('服装策略', fields.clothing_policy), wardrobeLabel('其他外貌（每行一条）', traits));
      if (part.evidence?.length) {
        const evidence = element('details');
        const list = element('ul');
        list.append(...part.evidence.map(row => element('li', row.anchor + ' · ' + row.quote)));
        evidence.append(element('summary', '原文依据'), list);
        form.append(evidence);
      }
    }
    readChanges = () => {
      const changes = {name: title.value.trim()};
      if (part) {
        changes.appearance = {
          colors: Object.fromEntries([...colorFields].map(([key, {field, inapplicable}]) =>
            [key, inapplicable.checked ? 'not applicable' : field.value.trim()])),
          traits: traits.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean),
          body_form: fields.body_form.value.trim(), clothing_policy: fields.clothing_policy.value,
        };
      }
      return changes;
    };
  }
  form.append(controls, hint);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    action(async () => {
      try {
        await http(route(projectId, 'appearance-version'), {...payload, ...readChanges(), cards: cardChanges()});
        dialog.close();
        await openProject(projectId);
      } catch (error) {
        hint.textContent = error.message;
        hint.classList.add('error');
      }
    });
  });
  dialog.append(form);
  document.body.append(dialog);
  dialog.addEventListener('close', () => dialog.remove(), {once: true});
  dialog.showModal();
  loadAffected?.();
}

function drawAppearanceVersions(projectId, key, card, updateCounts) {
  const panel = element('div', undefined, 'form-section');
  if (!card.form_groups) panel.append(element('h4', '外貌版本'));
  const hasAlternatives = Object.keys(card.appearance_versions || {}).length > 0;
  const counts = card.appearance_version_counts ||= {};
  const countLabels = new Map();
  function showCount(version) {
    const label = countLabels.get(version);
    if (!label) return;
    label.node.textContent = label.name + (version ? '' : '（默认）') + ' · ' + (counts[version] || 0) + ' 幕';
  }
  for (const [version, name] of !card.form_groups && card.default_appearance_name ? appearanceVersionChoices(card) : []) {
    const row = element('div', undefined, 'card-actions');
    const node = element('span');
    countLabels.set(version, {node, name});
    showCount(version);
    row.append(node,
      wardrobeButton('编辑', () => openAppearanceVersion(projectId, key, card, version, false)));
    if (hasAlternatives) row.append(wardrobeButton('删除', () => openAppearanceVersion(projectId, key, card, version, true)));
    panel.append(row);
  }
  if (project.status === 'review_cards') {
    const scenes = project.scenes.filter(scene => scene.cast.includes(key));
    const slotsForCard = scene => (scene.cast_slots || scene.cast.map(id => [id, id])).filter(([, id]) => id === key);
    if (scenes.length && hasAlternatives) {
      const picker = element('details');
      picker.append(element('summary', '调整出镜形态'));
      const sceneSelect = element('select');
      sceneSelect.replaceChildren(...scenes.map(scene => new Option(scene.chapter_title + ' · ' + scene.title, scene.id)));
      const fields = element('div', undefined, 'field-row');
      const hint = element('p', '', 'hint');
      function show() {
        const current = scenes.find(scene => scene.id === sceneSelect.value);
        const selections = slotsForCard(current).map(([slot]) => [slot, sceneAppearanceSelect(card, current, slot)]);
        const versions = () => new Set(slotsForCard(current).map(([slot]) => current.resolved_cast_versions?.[slot] || ''));
        fields.replaceChildren(...selections.map(([slot, field], index) => {
          const label = wardrobeLabel(selections.length > 1 ? '出镜 ' + (index + 1) : '本幕形态', field);
          if (current.cast_form_fallback?.[slot]) label.append(element('small', '按默认形态绘制', 'hint'));
          return label;
        }), wardrobeButton('保存本幕形态', () => action(async () => {
          const cast_versions = Object.fromEntries(selections.map(([slot, field]) => [slot, field.value]));
          const previous = versions();
          try {
            const response = await http(route(projectId, 'scene'), {id: current.id, cast_versions, review_update: true});
            current.resolved_cast_versions = response.scene.resolved_cast_versions;
            current.cast_slots = response.scene.cast_slots;
            current.cast_form_fallback = response.scene.cast_form_fallback;
            current.cast_form_evidence = response.scene.cast_form_evidence;
            const updated = versions();
            for (const version of previous) counts[version] = (counts[version] || 0) - 1;
            for (const version of updated) counts[version] = (counts[version] || 0) + 1;
            for (const version of new Set([...previous, ...updated])) showCount(version);
            updateCounts?.();
            show();
            hint.textContent = '已保存。';
          } catch (error) {
            hint.textContent = error.message;
          }
        })));
      }
      sceneSelect.addEventListener('change', show);
      picker.append(wardrobeLabel('场景', sceneSelect), fields, hint);
      show();
      panel.append(picker);
    }
  }
  return panel;
}

function subjectKindSelect(kind) {
  const select = element('select');
  select.dataset.subjectKind = '';
  select.append(new Option('个体', 'individual'), new Option('群体', 'group'));
  select.value = kind || 'individual';
  return select;
}

function drawCardIdentity(card) {
  const tag = document.createElement('input');
  tag.type = 'text';
  tag.dataset.characterTag = '';
  tag.placeholder = '例如 #neta';
  tag.spellcheck = false;
  tag.value = savedCard(card).tag;
  const tagLabel = element('label', '人物标签（可选）');
  tagLabel.append(tag);
  if (card.form_groups) return tagLabel;
  const identityFields = element('div', undefined, 'field-row card-shape-fields');
  identityFields.append(tagLabel, wardrobeLabel('出镜主体', subjectKindSelect(card.subject_kind)));
  return identityFields;
}

function appendCardRedraw(editor) {
  const label = element('label');
  const redraw = document.createElement('input');
  redraw.type = 'checkbox';
  redraw.dataset.redrawCard = '';
  label.append(redraw, ' 即使角色卡未修改，也重绘此人物的出场场景');
  editor.append(label);
}

function appendTraitRow(list, value, afterRemove) {
  const row = element('div', undefined, 'trait-row');
  const field = element('textarea');
  Object.assign(field, {rows: 1, value, spellcheck: false});
  field.dataset.characterTrait = '';
  field.setAttribute('aria-label', '外貌特征');
  const remove = wardrobeButton('删除', () => { row.remove(); afterRemove(); });
  remove.setAttribute('aria-label', '删除此条外貌特征');
  row.append(field, remove);
  list.append(row);
  return field;
}

function clothingPolicySelect(value) {
  const select = element('select');
  select.append(new Option('自动选衣或补衣（日常穿衣角色，可按场景补充）', 'auto'),
    new Option('仅用原文服装（偶尔穿衣角色，只使用原文服装）', 'grounded'),
    new Option('固定无服装（非人形角色，始终无需穿戴）', 'none'));
  select.value = value || 'auto';
  return select;
}

function attachCardWardrobe(key, card, readAppearance, cardKey, paused) {
  const projectId = project.id;
  return buildWardrobeEditor(card, project.wardrobe_groups, {
    apiKey: () => cardKey().value,
    readAppearance,
    preview: (value, wardrobe, resolutions) => http(route(projectId, 'preview-wardrobe'), {
      character: key, text: value, wardrobe, resolutions,
    }),
    generate: async (preferences, keyValue, wardrobe) => {
      const result = await http(route(projectId, 'generate-wardrobe'), {
        character: key, appearance: readAppearance(), wardrobe, preferences, key: rememberKey(projectId, keyValue),
        settings: paused ? resumeSettings() : {},
      });
      if (result.language_pairs && project?.id === projectId) {
        card.language_pairs = {...card.language_pairs, ...result.language_pairs};
        project.cards[key].language_pairs = card.language_pairs;
      }
      return result;
    },
  });
}

function drawCardEditor(key, card, allowRedraw) {
  if (card.tree_view) return drawTreeCardEditor(key, card, allowRedraw);
  if (card.form_groups) return drawGroupedCardEditor(key, card, allowRedraw);
  const editor = element('article', undefined, 'card-editor panel');
  editor.dataset.cardId = key;
  editor.append(element('h3', characterLabel(card)));
  if (Object.keys(card.appearance_versions || {}).length) editor.append(drawAppearanceVersions(project.id, key, card));
  if (card.aliases?.length) editor.append(element('p', '其他称谓 ' + card.aliases.join('、'), 'hint'));
  if (card.inferred) editor.append(element('p', '外貌含模型补全。', 'hint'));
  editor.append(drawCardIdentity(card));
  const tag = editor.querySelector('[data-character-tag]');
  const colors = new Map();
  const colorFields = element('div', undefined, 'field-row');
  for (const [colorKey, name] of [['hair_color', '发色'],
    ['eye_color', '瞳色'], ['skin_color', '肤色']]) {
    const field = element('input');
    field.id = `card-color-${encodeURIComponent(key)}-${colorKey}`;
    field.dataset.characterColor = colorKey;
    field.maxLength = 120;
    const label = element('label', name);
    label.htmlFor = field.id;
    const inapplicable = element('input');
    inapplicable.type = 'checkbox';
    inapplicable.setAttribute('aria-label', name + '不适用');
    const option = element('label', undefined, 'card-color-option');
    option.append(inapplicable, '不适用');
    const sync = () => {
      field.disabled = inapplicable.checked;
      field.required = !inapplicable.checked;
    };
    inapplicable.addEventListener('input', sync);
    const heading = element('div', undefined, 'card-color-heading');
    heading.append(label, option);
    const column = element('div', undefined, 'card-color-field');
    column.append(heading, field);
    colorFields.append(column);
    colors.set(colorKey, { name, field, inapplicable, sync });
  }
  editor.append(colorFields);
  const bodyForm = element('input');
  bodyForm.maxLength = 240;
  bodyForm.dataset.characterProfile = 'body_form';
  const formKind = element('select');
  formKind.dataset.characterProfile = 'form_kind';
  formKind.append(new Option('未判定', 'unknown'), new Option('人形生物', 'humanoid'), new Option('非人形生物', 'nonhumanoid'));
  const clothingPolicy = clothingPolicySelect();
  clothingPolicy.dataset.characterProfile = 'clothing_policy';
  const policyHint = element('p', '', 'hint');
  const shapeFields = element('div', undefined, 'field-row card-shape-fields');
  shapeFields.append(wardrobeLabel('整体体态（可选）', bodyForm), wardrobeLabel('形态', formKind));
  editor.append(shapeFields);

  const traits = element('div', undefined, 'trait-list');
  traits.setAttribute('role', 'group');
  traits.setAttribute('aria-label', '其他外貌');
  const actions = element('div', undefined, 'card-actions');
  const add = element('button', '添加特征');
  const clear = element('button', '清空其他特征');
  const reset = element('button', '恢复生成版');
  for (const button of [add, clear, reset]) button.type = 'button';
  actions.append(add, clear, reset);

  const preview = element('pre');
  function updatePreview() {
    const values = readCardEditor(editor);
    showAppearancePrompt(preview, card, values);
    const marker = project.settings.prompt_language === 'prefer_zh' ? '无服装' : 'no clothing';
    policyHint.textContent = {
      auto: '启用衣柜时按衣柜设置选衣。未启用时优先用原文穿着，缺少依据时自动补衣。',
      grounded: '使用原文支持的本幕穿戴，或你为这幕指定的搭配。两者都没有时写入「' + marker + '」。',
      none: '每幕写入「' + marker + '」。手持道具照常处理。',
    }[clothingPolicy.value];
    clear.disabled = !traits.childElementCount;
  }
  function addTrait(value) {
    return setFeatureField(appendTraitRow(traits, value, () => { updatePreview(); add.focus(); }), card, value);
  }
  function loadValues(values) {
    if (tag) tag.value = values.tag;
    setFeatureField(bodyForm, card, values.body_form || '');
    formKind.value = values.form_kind || 'unknown';
    clothingPolicy.value = values.clothing_policy || 'auto';
    for (const [key, {field, inapplicable, sync}] of colors) {
      const value = values.colors[key] || '';
      inapplicable.checked = colorNotApplicable(value);
      field.dataset.inapplicableValue = inapplicable.checked ? value : '不适用';
      setFeatureField(field, card, inapplicable.checked ? '' : value);
      sync();
    }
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
  reset.addEventListener('click', () => loadValues(card.original_appearance));
  editor.refreshPrompt = updatePreview;
  editor.addEventListener('input', updatePreview);

  const evidence = element('details');
  const inferred = (card.inferred_colors || []).map((key) => colors.get(key)?.name);
  evidence.append(element('summary', '查看生成版和外貌依据'), element('p',
    [card.original_appearance.body_form, ...Object.values(card.original_appearance.colors), ...card.original_appearance.traits]
      .filter(Boolean).join(', '), 'hint'));
  if (inferred.length) evidence.append(element('p', '生成版由 AI 补全 ' + inferred.join('、'), 'hint'));
  if (card.evidence?.length) {
    const list = element('ul', undefined, 'hint');
    for (const row of card.evidence) list.append(element('li', row.description));
    evidence.append(list);
  } else {
    evidence.append(element('p', '分析时未提取到明确的原文外貌特征。', 'hint'));
  }
  const output = element('div');
  output.append(element('p', '人物提示词预览', 'hint'), preview);
  editor.append(element('strong', '其他外貌'), traits, actions, output, evidence);
  if (allowRedraw) appendCardRedraw(editor);
  const projectId = project.id;
  const paused = editingCards && project.can_edit_paused_cards;
  const cardKey = () => $(paused ? 'resume-key' : 'card-key');
  const readAppearance = () => readCardEditor(editor);
  const clothing = attachCardWardrobe(key, card, readAppearance, cardKey, paused);
  editor.append(wardrobeLabel('服装策略', clothingPolicy), policyHint, clothing.panel);
  editor.readWardrobe = clothing.read;
  actions.append(wardrobeButton('预览角色', () => openCharacterPreview(projectId, key, card, editor, cardKey, paused)));
  loadValues(savedCard(card));
  return editor;
}

const formColorLabels = {hair_color: '发色', eye_color: '瞳色', skin_color: '肤色'};

function formGroupFor(card, version) {
  return Object.values(card.form_groups || {}).find(group => Object.hasOwn(group.forms, version));
}

function inheritedAppearance(shared, change) {
  const appearance = {body_form: change.body_form ?? shared.body_form, form_kind: shared.form_kind,
    clothing_policy: change.clothing_policy || 'auto'};
  appearance.colors = {...shared.colors, ...change.colors};
  appearance.traits = shared.traits.filter(trait => !change.hidden_traits?.includes(trait.id)).map(trait => trait.text)
    .concat(change.traits || []);
  return appearance;
}

function inheritedBase(group, version) {
  const chain = [];
  const seen = new Set([version]);
  let form = group.forms[version];
  while (form.parent !== undefined) {
    if (seen.has(form.parent) || !Object.hasOwn(group.forms, form.parent)) throw new Error('形态继承关系无效');
    seen.add(form.parent);
    form = group.forms[form.parent];
    chain.push(form);
  }
  let base = group.shared;
  for (const parent of chain.reverse()) {
    const traits = base.traits.filter(item => !parent.hidden_traits?.includes(item.id));
    (parent.traits || []).forEach((text, index) => traits.push({id: parent.trait_ids?.[index], text}));
    base = {...base, colors: {...base.colors, ...parent.colors}, body_form: parent.body_form ?? base.body_form, traits};
  }
  return base;
}

function formRelativeTo(group, version, shared) {
  const form = group.forms[version];
  const base = inheritedBase(group, version);
  const effective = inheritedAppearance(base, form);
  const change = {clothing_policy: form.clothing_policy, wardrobe: form.wardrobe};
  if (effective.body_form !== shared.body_form) change.body_form = effective.body_form;
  const colors = Object.fromEntries(Object.entries(effective.colors).filter(([field, color]) => color !== shared.colors[field]));
  const sharedTexts = new Set(shared.traits.map(trait => trait.text));
  const hidden = shared.traits.filter(trait => !effective.traits.includes(trait.text)).map(trait => trait.id);
  const traits = effective.traits.filter(text => !sharedTexts.has(text));
  if (Object.keys(colors).length) change.colors = colors;
  if (hidden.length) change.hidden_traits = hidden;
  if (traits.length) {
    const ids = new Map(base.traits.map(row => [row.text, row.id]));
    (form.traits || []).forEach((text, i) => ids.set(text, form.trait_ids?.[i]));
    change.traits = traits;
    change.trait_ids = traits.map(text => ids.get(text) || wardrobeId());
  }
  return change;
}

function drawFormAppearance(shared, change, onChange, singleForm, card) {
  const child = change.parent !== undefined;
  const panel = element('section', undefined, 'card-shared-fields');
  const colors = element('div', undefined, 'field-row');
  const choices = new Map();
  let bodyField;

  for (const [key, label] of Object.entries({...formColorLabels, body_form: '整体体态'})) {
    const body = key === 'body_form';
    const value = body ? change.body_form : change.colors?.[key];
    const absent = !body && value !== undefined && colorNotApplicable(value);
    const mode = element('select');
    mode.append(new Option(child ? '继承父形态' : '适用共享', 'inherit'));
    if (!body) mode.append(new Option('不适用', 'absent'));
    mode.append(new Option('自定义', 'override'));
    mode.value = value === undefined ? 'inherit' : absent ? 'absent' : 'override';
    mode.setAttribute('aria-label', label + '设置方式');
    const input = element('input');
    input.maxLength = body ? 240 : 120;
    input.setAttribute('aria-label', label);
    const title = element('div', undefined, 'form-override-heading');
    title.append(element('strong', label), mode);
    const column = element('div', undefined, 'form-override-field');
    column.append(title, input);
    const choice = {key, mode, input, body, previousMode: mode.value, custom: mode.value === 'override' ? value : undefined,
      absentValue: absent ? value : '不适用'};
    mode.addEventListener('change', () => {
      if (choice.previousMode === 'inherit' && mode.value === 'override') choice.custom = readFeature(input);
      choice.previousMode = mode.value;
      fill(choice);
      onChange();
    });
    input.addEventListener('input', () => {
      if (mode.value === 'inherit') {
        if (body) shared.body_form = readFeature(input);
        else shared.colors[key] = readFeature(input);
      } else {
        choice.custom = readFeature(input);
      }
      onChange();
    });
    choices.set(key, choice);
    fill(choice);
    if (body) bodyField = column;
    else colors.append(column);
  }

  function fill(choice) {
    const {key, mode, input, body} = choice;
    const current = body ? shared.body_form : shared.colors[key];
    const notApplicable = !body && colorNotApplicable(current || '');
    const usingShared = mode.value === 'inherit';
    input.readOnly = child && usingShared;
    input.disabled = mode.value === 'absent';
    input.required = !body && mode.value === 'override';
    if (mode.value === 'override' && choice.custom === undefined) {
      choice.custom = notApplicable ? '' : current || '';
    }
    setFeatureField(input, card, usingShared ? (notApplicable ? '' : current || '') : mode.value === 'override' ? choice.custom : '');
    input.placeholder = input.disabled || (usingShared && notApplicable) ? '不适用' : '';
  }

  const sharedTraits = element('div', undefined, 'trait-list');
  const originalHidden = new Set(change.hidden_traits || []);
  const sharedRows = new Map();
  const addSharedButton = wardrobeButton('添加共享特征', () => addShared('').focus());
  function addShared(text, id = wardrobeId()) {
    const field = appendTraitRow(sharedTraits, text, () => {
      sharedRows.delete(id);
      onChange();
      addSharedButton.focus();
    });
    const check = element('input');
    check.type = 'checkbox';
    setFeatureField(field, card, text);
    check.checked = originalHidden.has(id);
    check.addEventListener('change', onChange);
    const option = element('label', undefined, 'form-trait-applicability');
    option.append(check, '不适用');
    field.parentElement.classList.add('form-shared-trait-row');
    if (child) {
      field.readOnly = true;
      field.parentElement.querySelector('button').hidden = true;
    }
    field.after(option);
    sharedRows.set(id, {field, check});
    return field;
  }
  shared.traits.forEach(({id, text}) => addShared(text, id));

  const extra = element('div', undefined, 'trait-list');
  const addExtraButton = wardrobeButton(singleForm ? '添加特征' : '添加独有特征', () => addExtra('').focus());
  function addExtra(value, id = wardrobeId()) {
    const field = appendTraitRow(extra, value, () => { onChange(); addExtraButton.focus(); });
    setFeatureField(field, card, value);
    field.dataset.traitId = id;
    return field;
  }
  (change.traits || []).forEach((text, index) => addExtra(text, change.trait_ids?.[index]));

  function readShared() {
    return {...shared, traits: [...sharedRows].flatMap(([id, {field}]) => {
      const text = readFeature(field);
      return text ? [{id, text}] : [];
    })};
  }

  function read() {
    const values = {};
    const colors = {};
    for (const [key, {mode, body, custom, absentValue}] of choices) {
      if (mode.value === 'inherit') continue;
      if (body) values[key] = custom.trim();
      else colors[key] = mode.value === 'absent' ? absentValue : custom.trim();
    }
    if (Object.keys(colors).length) values.colors = colors;
    const hiddenTraits = [...sharedRows].filter(([, {field, check}]) => check.checked && field.value.trim()).map(([id]) => id);
    if (hiddenTraits.length) values.hidden_traits = hiddenTraits;
    const fields = [...extra.querySelectorAll('[data-character-trait]')].filter(field => field.value.trim());
    if (fields.length) {
      values.traits = fields.map(readFeature);
      values.trait_ids = fields.map(field => field.dataset.traitId);
    }
    if (child) values.parent = change.parent;
    return values;
  }

  const sharedActions = element('div', undefined, 'card-actions');
  sharedActions.append(addSharedButton);
  const extraActions = element('div', undefined, 'card-actions');
  extraActions.append(addExtraButton);
  sharedActions.hidden = child;
  panel.append(element('h4', '外貌'), element('p', child ? '继承值随父形态更新。可自定义本形态的差异。' :
    '适用共享时，编辑输入框会更新组内共享值。', 'hint'),
    colors, bodyField, element('strong', child ? '继承特征' : '共享特征'), sharedTraits, sharedActions,
    element('strong', singleForm ? '其他外貌' : '独有特征'), extra, extraActions);
  for (const list of [sharedTraits, extra]) list.addEventListener('input', onChange);
  return {panel, read, readShared};
}

function openFormWardrobeCopy(projectId, key, groups, current, outgoing, applyDraft) {
  const title = outgoing ? '复制到其他形态' : '从其他形态复制';
  const dialog = element('dialog', undefined, 'panel appearance-version-dialog');
  dialog.setAttribute('aria-label', title);
  const form = element('form', undefined, 'form-section');
  const select = element('select');
  select.required = true;
  select.append(new Option('请选择形态', ''), ...Object.entries(groups).filter(([id]) => id !== current)
    .map(([id, group]) => new Option(group.name, id)));
  const feedback = element('p', '', 'hint');
  feedback.setAttribute('role', 'status');
  const result = element('div', undefined, 'form-copy-preview');
  const footer = element('div', undefined, 'card-actions');
  const preview = element('button', '预览复制');
  const apply = wardrobeButton('复制到衣柜草稿', () => {
    if (!draft) return;
    applyDraft(draft.target, draft.wardrobe);
    dialog.close();
  });
  apply.disabled = true;
  let draft;
  select.addEventListener('change', () => {
    draft = null;
    apply.disabled = true;
    result.replaceChildren();
    feedback.textContent = '';
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (preview.disabled) return;
    const source = outgoing ? current : select.value;
    const target = outgoing ? select.value : current;
    draft = null;
    apply.disabled = select.disabled = preview.disabled = true;
    result.replaceChildren();
    feedback.classList.remove('error');
    feedback.textContent = '正在检查服装组和套装引用…';
    try {
      const copied = await http(route(projectId, 'copy-form-wardrobe'), {
        character: key, source: groups[source].wardrobe, target: groups[target].wardrobe,
      });
      if (!dialog.open) return;
      draft = {target, wardrobe: copied.wardrobe};
      const {groups: groupCount, items, outfits} = copied.added;
      feedback.textContent = copied.changed ? `新增 ${groupCount} 个服装组、${items} 件单品、${outfits} 套搭配。`
        : '目标形态已包含可复制的内容。';
      const changes = element('ul');
      for (const rename of copied.renamed) {
        changes.append(element('li', `${rename.kind}重名，「${rename.before}」复制为「${rename.after}」。`));
      }
      const destination = groups[target].wardrobe;
      for (const [field, label, name] of [['groups', '服装组', 'label'], ['items', '单品', 'prompt'], ['outfits', '套装', 'name']]) {
        const ids = new Set(destination[field].map(row => row.id));
        const additions = copied.wardrobe[field].filter(row => !ids.has(row.id));
        for (const row of additions) changes.append(element('li', `${label} · ${row[name]}`));
      }
      if (copied.reused.length) changes.append(element('li', '沿用目标衣柜中的同款单品 · ' + copied.reused.join('、')));
      if (changes.childElementCount) result.append(changes);
      apply.disabled = !copied.changed;
    } catch (error) {
      feedback.textContent = error.message;
      feedback.classList.add('error');
    } finally {
      select.disabled = preview.disabled = false;
    }
  });
  footer.append(preview, apply, wardrobeButton('关闭', () => dialog.close()));
  form.append(element('h3', title), wardrobeLabel(outgoing ? '目标形态' : '来源形态', select), feedback, result, footer);
  dialog.append(form);
  document.body.append(dialog);
  dialog.addEventListener('close', () => dialog.remove(), {once: true});
  dialog.showModal();
}

function drawFormTabs(tabList, panel, idPrefix, entries, active, select) {
  const buttons = entries.map(([id, label], index) => {
    const tab = wardrobeButton(label, () => select(id));
    tab.id = idPrefix + '-' + index;
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-selected', String(id === active));
    tab.setAttribute('aria-controls', panel.id);
    tab.tabIndex = id === active ? 0 : -1;
    tab.addEventListener('keydown', event => {
      const position = {ArrowLeft: (index + entries.length - 1) % entries.length,
        ArrowRight: (index + 1) % entries.length, Home: 0, End: entries.length - 1}[event.key];
      if (position === undefined) return;
      event.preventDefault();
      select(entries[position][0]);
    });
    return tab;
  });
  tabList.replaceChildren(...buttons);
  const selected = tabList.querySelector('[aria-selected="true"]');
  if (selected) panel.setAttribute('aria-labelledby', selected.id);
  else panel.removeAttribute('aria-labelledby');
}

function drawGroupedCardEditor(key, card, allowRedraw) {
  const projectId = project.id;
  const groupDrafts = structuredClone(card.form_groups);
  const names = Object.fromEntries(appearanceVersionChoices(card));
  let groupId = Object.keys(groupDrafts).find(id => Object.hasOwn(groupDrafts[id].forms, ''));
  const selectedForms = new Map();
  const editor = element('article', undefined, 'card-editor panel');
  editor.dataset.cardId = key;
  editor.append(element('h3', characterLabel(card)), drawCardIdentity(card));
  if (card.aliases?.length) editor.append(element('p', '其他称谓 ' + card.aliases.join('、'), 'hint'));
  const tag = editor.querySelector('[data-character-tag]');
  const idPrefix = 'forms-' + encodeURIComponent(key);
  const groupTabs = element('div', undefined, 'form-tabs');
  groupTabs.setAttribute('role', 'tablist');
  groupTabs.setAttribute('aria-label', '形态组');
  const tabs = element('div', undefined, 'form-tabs');
  tabs.setAttribute('role', 'tablist');
  tabs.setAttribute('aria-label', '具体形态');
  const groupContent = element('div', undefined, 'card-shared-fields');
  groupContent.id = idPrefix + '-group';
  groupContent.setAttribute('role', 'tabpanel');
  const formPanel = element('div', undefined, 'card-shared-fields');
  formPanel.id = idPrefix + '-form';
  formPanel.setAttribute('role', 'tabpanel');
  const preview = element('pre');
  const groupName = element('input');
  Object.assign(groupName, {required: true});
  const subjectKind = subjectKindSelect();
  const formKind = element('select');
  formKind.append(new Option('未判定', 'unknown'), new Option('人形生物', 'humanoid'), new Option('非人形生物', 'nonhumanoid'));
  const groupIdentity = element('div', undefined, 'field-row form-group-identity');
  groupIdentity.append(wardrobeLabel('组名', groupName), wardrobeLabel('组内出镜主体', subjectKind),
    wardrobeLabel('组内形态', formKind));
  groupContent.append(groupIdentity, tabs, formPanel);
  if (allowRedraw) appendCardRedraw(editor);
  editor.append(groupTabs, groupContent);
  const paused = editingCards && project.can_edit_paused_cards;
  const apiKey = () => $(paused ? 'resume-key' : 'card-key');
  let appearanceEditor, clothing, policy;
  const group = () => groupDrafts[groupId];
  const versionId = () => selectedForms.get(groupId) ?? null;
  const readAppearance = () => ({...inheritedAppearance({...appearanceEditor.readShared(), form_kind: formKind.value},
    {...appearanceEditor.read(), clothing_policy: policy.value}), tag: tag.value.trim()});
  function updatePreview() {
    if (!appearanceEditor) return;
    const appearance = readAppearance();
    showAppearancePrompt(preview, card, appearance);
  }
  function saveDraft() {
    const current = group();
    current.name = groupName.value.trim();
    current.subject_kind = subjectKind.value;
    current.shared.form_kind = formKind.value;
    if (!appearanceEditor) return;
    if (current.forms[versionId()].parent === undefined) {
      current.shared = {...appearanceEditor.readShared(), form_kind: formKind.value};
    }
    current.forms[versionId()] = {clothing_policy: policy.value, wardrobe: clothing.read(), ...appearanceEditor.read()};
    for (const [id, form] of Object.entries(current.forms)) {
      if (!form.hidden_traits) continue;
      const ids = new Set(inheritedBase(current, id).traits.map(trait => trait.id));
      form.hidden_traits = form.hidden_traits.filter(id => ids.has(id));
      if (!form.hidden_traits.length) delete form.hidden_traits;
    }
  }
  function drawTabs() {
    const entries = Object.keys(names).filter(id => Object.hasOwn(group().forms, id)).map(id => {
      const count = card.appearance_version_counts?.[id] || 0;
      return [id, names[id] + (id ? '' : '（默认）') + ' · ' + count + ' 幕'];
    });
    tabs.hidden = !entries.length;
    drawFormTabs(tabs, formPanel, idPrefix + '-form-tab', entries, versionId(), id => {
      if (id === versionId()) return;
      saveDraft();
      selectedForms.set(groupId, id);
      drawTabs();
      drawForm();
      tabs.querySelector('[aria-selected="true"]')?.focus();
    });
  }
  function copyWardrobe(version, outgoing) {
    saveDraft();
    const entries = {};
    for (const [id, group] of Object.entries(groupDrafts)) {
      for (const [formId, form] of Object.entries(group.forms)) {
        entries['v:' + formId] = {name: group.name + ' / ' + names[formId], wardrobe: form.wardrobe, form};
      }
      if (!outgoing && group.wardrobe) {
        entries['g:' + id] = {name: group.name + '（旧组衣柜）', wardrobe: group.wardrobe};
      }
    }
    const current = 'v:' + version;
    openFormWardrobeCopy(projectId, key, entries, current, outgoing, (target, wardrobe) => {
      entries[target].form.wardrobe = wardrobe;
      if (target === current) drawForm();
      notice('已复制到「' + entries[target].name + '」的衣柜草稿，随角色卡一起保存。');
    });
  }
  function drawForm() {
    const version = versionId();
    appearanceEditor = null;
    if (version === null) {
      formPanel.replaceChildren(element('p', '此形态组暂无形态。', 'hint'), wardrobeButton('删除空组', () => {
        saveDraft();
        if ((group().wardrobe?.items.length || group().wardrobe?.groups.length) &&
            !confirm('删除此形态组及其旧衣柜？')) return;
        delete groupDrafts[groupId];
        groupId = Object.keys(groupDrafts)[0];
        drawGroup();
      }));
      return;
    }
    const form = group().forms[version];
    const parent = element('select');
    parent.append(new Option('形态组共享特征', 'group'));
    for (const id of Object.keys(group().forms)) {
      let ancestor = id;
      while (ancestor !== undefined && ancestor !== version) ancestor = group().forms[ancestor].parent;
      if (ancestor === undefined) parent.append(new Option(names[id], 'form:' + id));
    }
    parent.value = form.parent === undefined ? 'group' : 'form:' + form.parent;
    parent.addEventListener('change', () => {
      saveDraft();
      const current = group();
      if (parent.value === 'group') {
        current.forms[version] = formRelativeTo(current, version, current.shared);
      } else {
        const selected = parent.value.slice(5);
        const source = current.forms[selected];
        if (source.traits && !source.trait_ids) source.trait_ids = source.traits.map(() => wardrobeId());
        current.forms[version].parent = selected;
      }
      for (const [id, child] of Object.entries(current.forms)) {
        if (child.hidden_traits) {
          const ids = new Set(inheritedBase(current, id).traits.map(trait => trait.id));
          child.hidden_traits = child.hidden_traits.filter(t => ids.has(t));
        }
      }
      drawForm();
    });
    appearanceEditor = drawFormAppearance(inheritedBase(group(), version), form, updatePreview,
      Object.keys(names).length === 1, card);
    policy = clothingPolicySelect(form.clothing_policy);
    clothing = attachCardWardrobe(key, {...card, wardrobe: form.wardrobe}, readAppearance, apiKey, paused);
    const copyButtons = [];
    if (Object.keys(names).length > 1) {
      copyButtons.push(wardrobeButton('复制到其他形态', () => copyWardrobe(version, true)));
    }
    if (Object.keys(names).length > 1 || Object.values(groupDrafts).some(group => group.wardrobe)) {
      copyButtons.push(wardrobeButton('从其他形态复制', () => copyWardrobe(version, false)));
    }
    clothing.controls.append(...copyButtons);
    const destination = element('select');
    destination.append(new Option('选择形态组', ''), ...Object.entries(groupDrafts).filter(([id]) => id !== groupId)
      .map(([id, group]) => new Option(group.name, id)), new Option('新建形态组', 'new'));
    const moveHint = element('p', '', 'hint');
    moveHint.setAttribute('role', 'status');
    moveHint.hidden = true;
    const controls = element('div', undefined, 'card-actions');
    const manage = remove => {
      saveDraft();
      openAppearanceVersion(projectId, key, {...card, form_groups: groupDrafts}, version, remove);
    };
    controls.append(wardrobeButton('重命名形态', () => manage(false)),
      wardrobeButton('预览角色', () => openCharacterPreview(projectId, key, card, editor, apiKey, paused)));
    if (Object.keys(names).length > 1) controls.append(wardrobeButton('删除此形态', () => manage(true)));
    destination.addEventListener('change', () => {
      if (!destination.value) return;
      moveHint.hidden = true;
      saveDraft();
      const previous = group().forms[version];
      const effective = inheritedAppearance(inheritedBase(group(), version), previous);
      let target = destination.value;
      if (target === 'new') {
        target = wardrobeId();
        const used = new Set(Object.values(groupDrafts).map(group => group.name));
        let label = names[version];
        for (let suffix = 2; used.has(label); suffix++) label = names[version] + '（' + suffix + '）';
        const {clothing_policy, traits, ...shared} = effective;
        groupDrafts[target] = {name: label, forms: {}, subject_kind: group().subject_kind,
          shared: {...shared, traits: traits.map(text => ({id: wardrobeId(), text}))}};
      } else {
        const destinationGroup = groupDrafts[target];
        const shared = destinationGroup.shared;
        if (Object.keys(destinationGroup.forms).some(id => names[id] === names[version])) {
          destination.value = '';
          moveHint.textContent = '目标组已有同名形态，请先重命名。';
          moveHint.hidden = false;
          return;
        }
        if (destinationGroup.subject_kind !== group().subject_kind ||
          (effective.form_kind !== 'unknown' && shared.form_kind !== 'unknown' && effective.form_kind !== shared.form_kind)) {
          destination.value = '';
          moveHint.textContent = '请选择出镜主体和人形／非人形分类相容的形态组。';
          moveHint.hidden = false;
          return;
        }
      }
      const change = formRelativeTo(group(), version, groupDrafts[target].shared);
      for (const [id, child] of Object.entries(group().forms)) {
        if (child.parent === version) group().forms[id] = formRelativeTo(group(), id, group().shared);
      }
      delete group().forms[version];
      selectedForms.delete(groupId);
      groupDrafts[target].forms[version] = change;
      groupId = target;
      selectedForms.set(target, version);
      drawGroup();
    });
    const parentField = wardrobeLabel('外貌继承自', parent);
    parentField.hidden = parent.options.length === 1;
    formPanel.replaceChildren(wardrobeLabel('移动此形态到', destination), moveHint, parentField, appearanceEditor.panel,
      controls, element('p', '生效的外貌提示词', 'hint'), preview,
      wardrobeLabel('本形态服装策略', policy), clothing.panel);
    updatePreview();
  }
  function drawGroup() {
    const current = group();
    drawFormTabs(groupTabs, groupContent, idPrefix + '-group-tab', Object.entries(groupDrafts)
      .map(([id, group]) => [id, group.name]), groupId, id => {
      if (id === groupId) return;
      saveDraft();
      groupId = id;
      drawGroup();
      groupTabs.querySelector('[aria-selected="true"]')?.focus();
    });
    groupName.value = current.name;
    subjectKind.value = current.subject_kind || card.subject_kind || 'individual';
    formKind.value = current.shared.form_kind;
    if (!Object.hasOwn(current.forms, versionId())) selectedForms.set(groupId, Object.keys(current.forms)[0] ?? null);
    drawTabs();
    drawForm();
  }
  groupName.addEventListener('input', () => { groupTabs.querySelector('[aria-selected="true"]').textContent = groupName.value; });
  editor.refreshPrompt = updatePreview;
  tag.addEventListener('input', updatePreview);
  editor.readAppearance = readAppearance;
  editor.readSubjectKind = () => subjectKind.value;
  editor.readWardrobe = () => clothing.read();
  editor.readFormGroups = () => { saveDraft(); return groupDrafts; };
  editor.readChanges = () => {
    saveDraft();
    const changes = {};
    if (JSON.stringify(groupDrafts) !== JSON.stringify(card.form_groups)) changes.form_groups = groupDrafts;
    if (tag.value.trim() !== savedCard(card).tag) changes.tag = tag.value.trim();
    return changes;
  };
  drawGroup();
  if (project.status === 'review_cards') groupTabs.before(drawAppearanceVersions(projectId, key, card, drawTabs));
  return editor;
}

function castCountFields(scene, state) {
  const panel = element('div', undefined, 'field-row');
  const inputs = new Map();
  for (const key of scene.cast) {
    if ((scene.cast_subject_kinds?.[key] || state.cards[key].subject_kind) === 'group') continue;
    const field = element('input');
    Object.assign(field, { type: 'number', min: '1', required: true });
    field.value = scene.cast_counts?.[key] || 1;
    field.defaultValue = field.value;
    inputs.set(key, field);
    panel.append(wardrobeLabel(characterLabel(state.cards[key]) + ' · 出镜数量', field));
  }
  return {panel, read: (versions) => {
    const applicable = [...inputs].filter(([key]) => {
      if (!Object.hasOwn(versions, key)) return true;
      const card = state.cards[key];
      const version = versions[key];
      const part = card.appearance_versions?.[version];
      const kind = formGroupFor(card, version)?.subject_kind ||
        part?.subject_kind || part?.profile?.subject_kind || card.subject_kind;
      return kind !== 'group';
    });
    return applicable.some(([, field]) => field.value !== field.defaultValue)
      ? Object.fromEntries(applicable.map(([key, field]) => [key, field.valueAsNumber])) : null;
  }};
}

function drawScenePlan(state) {
  const review = state.status === 'review_cards';
  $('scene-plan').hidden = !review;
  $('card-form').hidden = false;
  if (!review) return;
  const rows = state.scene_exceptions || [];
  const skipped = rows.reduce((sum, row) => sum + row.skipped, 0);
  const missing = rows.reduce((sum, row) => sum + row.missing, 0);
  const canSupplement = missing && state.allow_supplement;
  $('card-form').hidden = !state.scenes.length && !canSupplement;
  $('supplement-scenes').hidden = !canSupplement;
  const result = state.supplement_result;
  const feedback = $('supplement-feedback');
  feedback.textContent = result ? `补提取完成 · 新增 ${result.added} 幕 · AI 留空 ${result.skipped} 幕` : '';
  feedback.classList.remove('error');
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
  const cards = orderedCardEntries(state);
  const paused = editingCards && state.can_edit_paused_cards;
  const allowRedraw = paused && !['analyze', 'supplement'].includes(state.operation);
  let message = '已选场景没有需要审核的角色卡，可以直接出图。';
  if (cards.length) {
    message = '逐条调整外貌特征。';
    message += '只想使用人物标签时，清空原外貌即可。';
  }
  if (allowRedraw) message += '改卡后会重绘受影响的幕，旧图保留供对照。';
  drawScenePlan(state);
  if (!state.scenes.length && !editingCards) {
    message = state.allow_supplement && state.scene_exceptions?.some(row => row.missing)
      ? '暂未选中场景。可以点击「补提取缺幕」继续选幕。'
      : '没有可绘制的场景。可以调整选幕要求后重新分析。';
  }
  const ready = state.status === 'ready';
  if (ready) message = '仅保存会保留原图和选图。选择重绘时，仅处理受影响且未跳过的幕，每幕生成 ' + state.settings.candidate_count +
    ' 张。多人同幕只重绘一次，新图生成成功后解除该幕旧图的锁定，只从新图中选用。旧图仍可手动选回。';
  $('redraw-changed-cards').hidden = !ready;
  $('redraw-changed-cards').disabled = !ready;
  $('save-cards').textContent = ready ? '仅保存角色卡' : '保存角色卡';
  $('card-review-summary').textContent = message;
  $('generate').hidden = state.status === 'ready' || (state.status === 'review_cards' && !state.scenes.length);
  $('card-key-field').hidden = paused;
  $('resume-without-cards').hidden = !paused;
  $('generate').textContent = allowRedraw ? '保存并继续' : editingCards
    ? '保存并继续分析' : '开始出图并自动导出';
  $('save-cards').hidden = !cards.length;
  $('card-feedback').textContent = '';
  $('card-feedback').classList.remove('error');
  $('card-editors').replaceChildren(...cards.map(([key, card]) => drawCardEditor(key, card, allowRedraw)));
}

function updateRerenderButtons() {
  for (const id of ['rerender', 'rerender-bottom']) {
    const button = $(id);
    button.disabled = marked.size === 0;
    button.textContent = marked.size ? '重绘勾选场景（' + marked.size + ' 幕）' : '重绘勾选场景';
  }
}

function updateReviewTotals() {
  $('review-meta').textContent = `已选 ${project.review_stats.selected} 张 · 目标 ${project.target} 张`;
  updateRerenderButtons();
  updateHqPanel();
}

function drawReview() {
  const cards = orderedCardEntries(project).map(([, card]) => card);
  $('cards-panel').hidden = !cards.length;
  $('cards').replaceChildren(...cards.map((card) => {
    const row = element('div', undefined, 'card-line');
    const kind = formGroupFor(card, '')?.subject_kind || card.subject_kind;
    row.append(element('strong', characterLabel(card) + (kind === 'group' ? ' · 群体' : '') +
      (card.inferred ? ' · 含补全外貌' : '')), element('p', card.appearance));
    return row;
  }));
  drawReviewPage();
}

function drawReviewPage(keepCards = false, exclude = '') {
  const info = project.review_page;
  const filter = $('scene-filter');
  filter.querySelector('option[value="redrawn"]').hidden = !project.last_redraw?.ids.length;
  filter.value = info.filter;
  reviewPageSize.value = info.page_size;
  for (const pager of reviewPagers) {
    const input = pager.querySelector('input[name="page"]');
    input.value = info.page;
    input.max = info.pages;
    input.disabled = info.pages <= 1;
    pager.querySelector('[data-page-total]').textContent = '共 ' + info.pages + ' 页 · ' + info.total + ' 幕';
    pager.querySelector('button[type="submit"]').disabled = input.disabled;
    pager.querySelector('[data-page-step="-1"]').disabled = info.page <= 1;
    pager.querySelector('[data-page-step="1"]').disabled = info.page >= info.pages;
  }
  const list = $('scenes');
  const existing = keepCards ? new Map([...list.children].map(card => [card.dataset.sceneId, card])) : new Map();
  existing.delete(exclude);
  const cards = project.scenes.map(scene => existing.get(scene.id) || drawScene(scene));
  list.replaceChildren(...(cards.length ? cards : [element('p', '当前没有场景。', 'hint')]));
  updateReviewTotals();
}

function drawScene(scene) {
  const id = project.id;
  const article = element('article', undefined, 'panel scene');
  article.dataset.sceneId = scene.id;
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
  skip.dataset.sceneControl = 'skip';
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
      choose.dataset.sceneControl = candidate.id;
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
      const candidateCards = candidate.cast_slots
        ? Object.fromEntries(candidate.cast_slots.map(([key, card], index) => [key, {
          name: `Person ${index + 1} · ${candidate.cast_forms?.[key]?.name || project.cards[card]?.name || card}`,
        }])) : project.cards;
      for (const [key, saved] of Object.entries(candidate.cast_forms || {})) {
        if (saved.path) info.append(element('p', candidateCards[key].name + ' · ' + saved.path.join(' › '), 'hint'));
      }
      for (const line of describeLooks(candidate.looks, candidateCards, candidate.clothing)) {
        info.append(element('p', line, 'hint'));
      }
      for (const [key, items] of Object.entries(candidate.plot_items || {})) {
        for (const item of items) {
          const name = candidateCards[key]?.name || key;
          info.append(element('p', `${name}　${item.prompt}（${plotStatus(item)}）`, 'hint'));
        }
      }
      if (Object.keys(candidate.language_pairs || {}).length) {
        const pairs = element('details', undefined, 'feature-pairs');
        pairs.append(element('summary', '中文特征与造型对照'));
        for (const [slot, rows] of Object.entries(candidate.language_pairs)) {
          pairs.append(element('strong', candidateCards[slot]?.name || slot));
          for (const pair of rows) pairs.append(element('p', pair.zh + '　·　' + pair.en));
        }
        info.append(pairs);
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
  const pendingPlot = pendingPlotCount(scene);
  const pendingClothes = Object.entries(scene.wardrobe_status || {}).reduce((count, [person, decisions]) => count +
    Object.entries(decisions).filter(([item, decision]) => decision.state === 'uncertain' &&
      !scene.manual_wardrobe_adjustments?.[person]?.[item]).length, 0);
  const pendingLabels = [pendingPlot && `${pendingPlot} 项剧情道具`, pendingClothes && `${pendingClothes} 件服装`].filter(Boolean);
  const editLabel = pendingLabels.length ? `调整提示词与本幕造型（${pendingLabels.join('、')}待确认）` : '调整提示词与本幕造型';
  details.append(element('summary', editLabel));
  if (scene.visual_context) {
    for (const [key, name] of [['location', '地点'], ['time', '时间'], ['lighting', '光线']]) {
      const value = scene.visual_context[key];
      form.append(element('p', name + ' · ' + (value ? `${value.text}（${value.anchor} ${value.quote}）` : '原文未确认'), 'hint'));
    }
  }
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
  const versionInputs = new Map();
  const clothingInputs = new Map();
  const plotEditors = new Map();
  const slots = scene.cast_slots || scene.cast.map(key => [key, key]);
  const sceneCards = Object.fromEntries(slots.map(([slot, id]) => {
    const saved = project.cards[id];
    const card = {...saved, subject_kind: scene.cast_subject_kinds?.[slot] || saved.subject_kind};
    const version = scene.resolved_cast_versions?.[slot] || '';
    return [slot, sceneCardForVersion(card, version)];
  }));
  const lookEditors = new Map();
  const loadLooks = [];
  const looks = element('div');
  details.addEventListener('toggle', () => {
    if (details.open) loadLooks.forEach(load => load());
  });
  const countEditor = castCountFields(scene, project);
  if (countEditor.panel.childElementCount) form.append(countEditor.panel);
  for (const [index, [key, owner]] of slots.entries()) {
    let card = sceneCards[key];
    const section = element('fieldset', undefined, 'scene-person');
    const legend = element('legend');
    section.append(legend);
    if (Object.keys(card.appearance_versions || {}).length) {
      const select = sceneAppearanceSelect(card, scene, key);
      section.append(wardrobeLabel('本幕外貌版本', select));
      versionInputs.set(key, select);
    }
    const preview = element('p', '', 'hint');
    section.append(preview);
    const proof = element('div');
    section.append(proof);
    if (scene.cast_form_fallback?.[key]) proof.append(element('p', '按默认形态绘制', 'hint'));
    const evidence = scene.cast_form_evidence?.[key];
    if (evidence) {
      const label = evidence.source === 'continuity' ? '沿用形态依据' : '形态依据';
      proof.append(element('p', `${label} · ${evidence.anchor} ${evidence.quote}`, 'hint'));
    }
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
    const camera = [['正面', 'front view'], ['斜前方', 'three-quarter front view'], ['侧面', 'side view'],
      ['斜后方', 'three-quarter rear view'], ['背面', 'back view'], ['不适用', 'not applicable']];
    for (const [field, title, choices] of [['camera_view', '身体与镜头角度', camera],
      ['head_view', '头部与镜头角度', [...camera, ['头部在画外', 'head out of frame'], ['头部被遮挡', 'head obscured']]]]) {
      const input = element('select');
      input.append(new Option('使用已有提示词', ''), ...choices.map(([label, value]) => new Option(label, value)));
      input.value = row?.[field] || '';
      input.defaultValue = input.value;
      section.append(wardrobeLabel(title, input));
      inputs[field] = input;
    }
    const free = element('label', '本幕服装（自由文本）');
    const input = element('textarea');
    input.rows = 2;
    input.maxLength = 600;
    input.defaultValue = scene.looks?.[key] ? '' : scene.clothing?.[key]?.text || '';
    free.append(input);
    section.append(free);
    const plotGroups = () => [...project.wardrobe_groups, ...(card.wardrobe?.groups || [])];
    const plot = buildPlotEditor(scene.plot_items?.[key] || [],
      new Map((scene.plot_status?.[key] || []).map((item) => [item.id, item])), plotGroups());
    section.append(plot.panel);
    plotEditors.set(key, plot);
    actors.set(key, inputs);
    form.append(section);
    const host = element('div');
    looks.append(host);
    const select = versionInputs.get(key);
    const editors = new Map();
    const originalClosetEnabled = card.wardrobe?.enabled;
    function refreshPosition() {
      const version = select?.value || '';
      const changed = version !== (scene.resolved_cast_versions?.[key] || '');
      proof.hidden = changed;
      const p = savedCard(card);
      legend.textContent = 'Person ' + (index + 1) + ' · ' + characterLabel(card) +
        (card.subject_kind === 'group' ? ' · 群体' : '');
      preview.hidden = !card.form_tree;
      if (card.form_tree) {
        showAppearancePrompt(preview, card, p);
      }
      free.hidden = !!card.wardrobe?.enabled || p.clothing_policy === 'none';
      if (free.hidden) clothingInputs.delete(key);
      else clothingInputs.set(key, input);
      host.replaceChildren();
      lookEditors.delete(key);
      if (!details.open || p.clothing_policy === 'none') return;
      if (!editors.has(version)) {
        const previous = scene.looks?.[key];
        const keep = !changed || (previous?.mode === 'manual' &&
          (card.wardrobe?.enabled || !originalClosetEnabled) &&
          (!previous.outfit_id || card.wardrobe?.outfits.some(o => o.id === previous.outfit_id)) &&
          previous.items.every(i => i.source === 'temporary' ? plotGroups().some(g => g.id === i.group)
            : card.wardrobe?.items.some(t => t.id === i.id)));
        const context = {...scene, cast: [key]};
        if (!keep) Object.assign(context, {looks: {}, clothing: {}, manual_wardrobe_adjustments: {}, wardrobe_status: {}});
        const editor = buildSceneWardrobe(context, sceneCards, project.wardrobe_groups);
        for (const line of describeLooks(context.looks?.[key] ? {[key]: context.looks[key]} : {}, sceneCards)) {
          editor.panel.prepend(element('p', line, 'hint'));
        }
        editors.set(version, editor);
      }
      const editor = editors.get(version);
      if (scene.cast_counts?.[owner] > 1) {
        const summary = editor.panel.querySelector('summary');
        if (summary) summary.textContent = 'Person ' + (index + 1) + ' · ' + card.name + '的本幕搭配';
      }
      host.append(editor.panel);
      lookEditors.set(key, editor);
    }
    loadLooks.push(refreshPosition);
    refreshPosition();
    if (card.form_tree && select) select.addEventListener('change', () => {
      card = sceneCards[key] = sceneCardForVersion(project.cards[owner], select.value);
      plot.setGroups(plotGroups());
      refreshPosition();
      updateShuffle();
    });
  }
  form.append(looks, element('p', '程序会把每人的角色卡、本幕服装和场景动作放在一起。', 'hint'));
  const controls = element('div', undefined, 'card-actions');
  const save = element('button', '保存设置');
  const render = element('button', '重绘此幕');
  const shuffle = element('button', '随机换装并重绘');
  const needsPlot = slots.some(([key]) => !Object.hasOwn(scene.plot_items || {}, key));
  const detect = element('button', needsPlot ? '重写提示词、识别剧情道具并重绘' : '重写提示词并重绘');
  render.value = 'render';
  render.className = 'primary';
  shuffle.value = 'shuffle';
  detect.value = 'detect';
  function updateShuffle() {
    shuffle.hidden = !slots.some(([key]) => sceneCards[key].wardrobe?.enabled && sceneCards[key].wardrobe.items.length &&
      savedCard(sceneCards[key]).clothing_policy === 'auto');
  }
  updateShuffle();
  detect.hidden = !scene.cast.length;
  controls.append(save, render, shuffle, detect);
  const feedback = element('p', '', 'hint');
  feedback.setAttribute('role', 'status');
  form.append(controls, feedback);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    action(async () => {
      const method = event.submitter?.value;
      const values = {};
      const versions = Object.fromEntries([...versionInputs].filter(([, field]) =>
        !field.options[field.selectedIndex].defaultSelected).map(([slot, field]) => [slot, field.value]));
      if (Object.keys(versions).length) values.cast_versions = versions;
      const counts = countEditor.read(versions);
      if (counts) values.cast_counts = counts;
      const changedActors = [...actors.values()].some((row) =>
        Object.values(row).some((field) => field.value !== field.defaultValue));
      if (changedActors) {
        values.people = Object.fromEntries([...actors].map(([key, row]) => [key, {
          position: row.position.value, action: row.action.value,
          camera_view: row.camera_view.value, head_view: row.head_view.value,
          props: row.props.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
        }]));
      }
      if (fields.positive.value !== scene.positive || fields.negative.value !== scene.negative || changedActors) {
        values.positive = fields.positive.value;
        values.negative = fields.negative.value;
      }
      const changes = Object.assign({}, ...[...lookEditors.values()].map(editor => editor.read()));
      if (Object.keys(changes).length) values.looks = changes;
      const adjustments = Object.assign({}, ...[...lookEditors.values()].map(editor => editor.readAdjustments()));
      if (Object.keys(adjustments).length) values.manual_wardrobe_adjustments = adjustments;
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
          const focus = { sceneId: scene.id, filter: project.review_page?.filter || 'all' };
          await http(route(id, 'rerender'), { ids: [scene.id], count: Number(count.value), scope: 'scene',
            score: $('rerender-score').checked, key: rememberKey(id, $('review-key').value), edits: { [scene.id]: values } });
          sessionStorage.setItem(reviewFocusKey(id), JSON.stringify(focus));
          await openProject(id);
        } else {
          await refreshChangedScene(id, { id: scene.id, ...values }, true);
          notice('已保存此幕的提示词和搭配。');
        }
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

function reviewFocusKey(id) {
  return 'epub-illustrator-redraw-focus-' + id;
}

function reviewRoute(id, page = 1, filter = 'all', redrawExport = '', focusScene = '') {
  const query = new URLSearchParams({page, filter, page_size: reviewPageSize.value, redraw_export: redrawExport});
  if (focusScene) query.set('focus_scene', focusScene);
  return route(id) + '?' + query;
}

async function openProject(id, resetForm = false) {
  const version = ++viewVersion;
  clearTimeout(polling);
  selectedProject = id;
  const same = id === project?.id;
  const focus = id ? JSON.parse(sessionStorage.getItem(reviewFocusKey(id))) : null;
  const next = id ? await http(reviewRoute(id, same ? project.review_page?.page : undefined,
    focus?.filter ?? (same ? project.review_page?.filter : undefined),
    same ? project.last_redraw?.export : undefined, focus?.sceneId)) : null;
  if (version !== viewVersion) return;
  draw(next, resetForm);
  if (focus && (next.status === 'ready' || next.status === 'canceled')) {
    sessionStorage.removeItem(reviewFocusKey(id));
    if (next.status === 'ready' && next.stage === 'complete') {
      requestAnimationFrame(() => {
        if (version !== viewVersion) return;
        [...$('scenes').children].find(card => card.dataset.sceneId === focus.sceneId)
          ?.scrollIntoView({block: 'start'});
      });
    }
  }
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

async function loadReviewPage(page, filter, changedScene = '') {
  const id = project.id;
  const result = await http(reviewRoute(id, page, filter, project.last_redraw?.export));
  if (result.status !== 'ready') {
    await openProject(id);
    return;
  }
  Object.assign(project, result);
  drawReviewPage(Boolean(changedScene), changedScene);
  if (!changedScene) $('review-pager-top').scrollIntoView({block: 'nearest'});
}

function pendingPlotCount(scene) {
  return Object.values(scene.plot_status || {}).flat()
    .filter((item) => !['applied', 'disabled'].includes(item.status)).length;
}

async function refreshChangedScene(id, data, savedEditor = false) {
  const result = await http(route(id, 'scene'), {...data, review_update: true});
  const info = project.review_page;
  const scene = result.scene;
  const remains = info.filter === 'selected' ? scene.selected && !scene.skipped
    : info.filter === 'unselected' ? !scene.selected && !scene.skipped
    : info.filter === 'skipped' ? scene.skipped
    : info.filter === 'plot_pending' ? pendingPlotCount(scene) > 0 : true;
  if (!remains) {
    await loadReviewPage(info.page, info.filter, scene.id);
    return;
  }
  const index = project.scenes.findIndex(row => row.id === scene.id);
  const card = [...$('scenes').children].find(node => node.dataset.sceneId === scene.id);
  if (index >= 0 && card) {
    project.scenes[index] = scene;
    const replacement = drawScene(scene);
    const details = card.lastElementChild;
    const control = card.contains(document.activeElement) && document.activeElement.dataset.sceneControl;
    if (savedEditor) replacement.lastElementChild.open = details.open;
    else replacement.lastElementChild.replaceWith(details);
    card.replaceWith(replacement);
    if (control) {
      [...replacement.querySelectorAll('[data-scene-control]')]
        .find(button => button.dataset.sceneControl === control)?.focus({preventScroll: true});
    }
  }
  project.review_stats = result.review_stats;
  updateReviewTotals();
}

function changeScene(id, data, message = '已更新选图。可以导出新版 EPUB。') {
  return action(async () => {
    await refreshChangedScene(id, data);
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
      if (settings.prompt_language === 'prefer_zh') settings.translate_features = false;
      settings.prompt_skill = await readPromptSkill(settingsForm, settings.prompt_skill);
      const key = rememberKey(id, $('initial-key').value);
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
    if (editor.readChanges) {
      const changes = editor.readChanges();
      return Object.keys(changes).length ? [[key, changes]] : [];
    }
    const values = readCardEditor(editor);
    const saved = project.cards[key];
    const clothing = editor.readWardrobe();
    const changed = JSON.stringify(values) !== JSON.stringify(savedCard(saved));
    const subjectKind = editor.querySelector('[data-subject-kind]').value;
    if (subjectKind !== (saved.subject_kind || 'individual')) values.subject_kind = subjectKind;
    const savedClothing = { ...blankWardrobe(), ...saved.wardrobe };
    if (JSON.stringify(clothing) !== JSON.stringify(savedClothing)) values.wardrobe = clothing;
    return changed || values.subject_kind || values.wardrobe ? [[key, values]] : [];
  }));
}

function characterLabel(card) {
  return card.scope ? card.name + ' · 第 ' + card.scope + ' 章' : card.name;
}

function orderedCardEntries(state) {
  return (state.card_order || Object.keys(state.cards)).map(key => [key, state.cards[key]]);
}

for (const id of ['merge-review-cards', 'merge-ready-cards']) {
  $(id).addEventListener('click', () => {
    if (locked || !project?.can_merge_cards) return;
    for (const field of ['merge-source', 'merge-target']) {
      $(field).replaceChildren(new Option('请选择角色', ''),
        ...orderedCardEntries(project).map(([key, card]) => new Option(characterLabel(card), key)));
    }
    $('merge-same-name').checked = false;
    updateMergeMode();
    $('merge-dialog').showModal();
  });
}
function updateMergeMode() {
  const same = $('merge-same-name').checked;
  $('merge-source-field').hidden = $('merge-source').disabled = same;
  for (const option of $('merge-target').options) {
    option.disabled = same && !!project.cards[option.value]?.scope;
  }
  if ($('merge-target').selectedOptions[0]?.disabled) $('merge-target').value = '';
  updateMergeFormGroups();
  $('merge-feedback').classList.remove('error');
  $('merge-feedback').textContent = same ? '选择全局角色，核对章节列表后再合并。' : '';
  $('merge-form').querySelector('button[type="submit"]').textContent = same ? '核对同名角色' : '确认合并';
}
function mergeTargetCard() {
  const key = $('merge-target').value;
  const card = project.cards[key];
  const editor = [...$('card-editors').children].find(row => row.dataset.cardId === key);
  const groups = !$('card-review').hidden ? editor?.readFormGroups?.() : null;
  return groups ? {...card, form_groups: groups} : card;
}

function updateMergeFormGroups() {
  const card = mergeTargetCard();
  const select = $('merge-form-group');
  const tree = !!(card?.form_tree || (!$('merge-same-name').checked && project.cards[$('merge-source').value]?.form_tree));
  $('merge-tree-note').hidden = !tree;
  $('merge-legacy-note').hidden = tree;
  const groups = tree ? [] : Object.entries(card?.form_groups || {}).filter(([, group]) => Object.keys(group.forms).length);
  select.replaceChildren(new Option('请选择目标形态组', ''), ...groups.map(([id, group]) => new Option(group.name, id)));
  $('merge-form-group-field').hidden = select.disabled = !groups.length;
  if (groups.length === 1) select.value = groups[0][0];
  updateMergeFormVersions(card);
}

function updateMergeFormVersions(card) {
  const select = $('merge-form-version');
  const group = card?.form_groups?.[$('merge-form-group').value];
  const visible = $('merge-tree-note').hidden && !!(card?.form_groups || Object.keys(card?.appearance_versions || {}).length);
  const versions = visible ? appearanceVersionChoices(card).filter(([id]) =>
    !card.form_groups || group && Object.hasOwn(group.forms, id)) : [];
  select.replaceChildren(new Option('请选择目标形态', ''), ...versions.map(([id, label]) =>
    new Option(appearanceVersionLabel(card, id, label, false), 'v:' + id)));
  $('merge-form-version-field').hidden = select.disabled = !visible;
  if (versions.length === 1) select.value = 'v:' + versions[0][0];
}

$('merge-same-name').addEventListener('change', updateMergeMode);
$('merge-source').addEventListener('change', updateMergeFormGroups);
$('merge-target').addEventListener('change', updateMergeFormGroups);
$('merge-form-group').addEventListener('change', () => updateMergeFormVersions(mergeTargetCard()));
$('close-merge').addEventListener('click', () => $('merge-dialog').close());
$('merge-form').addEventListener('submit', (event) => {
  event.preventDefault();
  action(async () => {
    const { id } = project;
    const feedback = $('merge-feedback');
    const source = $('merge-source').value;
    const target = $('merge-target').value;
    const shape = $('merge-form-version');
    const targetVersion = shape.disabled ? undefined : shape.value.slice(2);
    const targetForm = shape.disabled ? '' : ' · ' + [!$('merge-form-group').disabled &&
      $('merge-form-group').selectedOptions[0]?.textContent, shape.selectedOptions[0]?.textContent].filter(Boolean).join(' / ');
    if (!$('card-review').hidden) await Promise.all([...$('card-editors').children].map(e => e.waitForTree?.()));
    const cards = $('card-review').hidden ? {} : cardChanges();
    try {
      const path = route(id, 'merge-characters');
      if ($('merge-same-name').checked) {
        const {sources} = await http(path, {target, same_name: true});
        if (!$('merge-dialog').open || !$('merge-same-name').checked || $('merge-target').value !== target) return;
        if (!sources.length) throw new Error('未找到符合条件的同名叙述者。');
        const chapters = sources.map(key => project.cards[key].scope).sort((a, b) => a - b);
        if (!confirm('将第 ' + chapters.join('、') + ' 章的 ' + sources.length + ' 张角色卡并入「'
          + characterLabel(project.cards[target]) + targetForm + '」？')) return;
        await http(path, {target, target_version: targetVersion, cards, same_name: true, sources});
      } else {
        await http(path, {source, target, target_version: targetVersion, cards});
      }
      $('merge-dialog').close();
      await openProject(id);
      notice('角色已合并。受影响的已出图场景可以重新绘制。');
    } catch (error) {
      feedback.textContent = error.message;
      feedback.classList.add('error');
    }
  });
});

$('adjust-concurrency').addEventListener('click', (event) => {
  if (locked || !project) return;
  const {stage, limit} = event.currentTarget.dataset;
  if (!stage) return;
  const form = $('concurrency-form');
  form.dataset.stage = stage;
  const batchField = liveBatchFields[stage];
  $('concurrency-title').textContent = '调整' + concurrencyTitles[stage] + '并发';
  $('prompt-concurrency-fields').hidden = Boolean(batchField);
  $('batch-concurrency-field').hidden = !batchField;
  form.elements.batch_concurrency.disabled = !batchField;
  setPromptConcurrency(form, project.settings);
  if (batchField) {
    form.elements.prompt_concurrency.disabled = true;
    form.elements.batch_concurrency.value = limit || project.settings[batchField];
  }
  $('concurrency-feedback').hidden = true;
  $('concurrency-dialog').showModal();
});
$('close-concurrency').addEventListener('click', () => $('concurrency-dialog').close());
$('concurrency-form').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  action(async () => {
    const id = project.id;
    try {
      const stage = form.dataset.stage;
      const batchField = liveBatchFields[stage];
      const settings = batchField ? {[batchField]: form.elements.batch_concurrency.valueAsNumber}
        : readPromptConcurrency(form);
      const info = await http(route(id, 'prompt-concurrency'), {stage, ...settings});
      if (project?.id !== id || !runningStatuses.includes(project.status)) return;
      Object.assign(project.settings, info.changes);
      $('concurrency-dialog').close();
      drawProgress(info);
      notice('已更新本项目的' + concurrencyTitles[stage] + '并发设置。');
    } catch (error) {
      const feedback = $('concurrency-feedback');
      feedback.textContent = error.message;
      feedback.hidden = false;
    }
  });
});

$('edit-prompt-settings').addEventListener('click', () => {
  if (locked || !project?.can_edit_prompts) return;
  const form = $('prompt-settings-form');
  for (const key of promptSettingFields) form.elements.namedItem(key).value = project.settings[key] || '';
  setSceneOutputFields(form, project.settings);
  setPromptConcurrency(form, project.settings);
  form.elements.replace_plot_clothing.checked = project.settings.replace_plot_clothing;
  $('locked-language').textContent = '绘图模型语言 · ' + languageLabels[project.settings.prompt_language] +
    (project.settings.translate_features ? ' · 中文展示与自动翻译' : '') + '（已锁定）';
  form.elements.allow_model_clothing_exclusion.checked = project.settings.allow_model_clothing_exclusion;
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
      Object.assign(settings, readPromptConcurrency(form), readSceneOutputFields(form));
      settings.replace_plot_clothing = form.elements.replace_plot_clothing.checked;
      settings.allow_model_clothing_exclusion = form.elements.allow_model_clothing_exclusion.checked;
      if (form.elements.prompt_skill_file.files.length || form.elements.clear_prompt_skill.checked) {
        settings.prompt_skill = await readPromptSkill(form, project.settings.prompt_skill);
      }
      await http(route(id, 'prompt-settings'), settings);
      $('prompt-dialog').close();
      if ($('card-review').hidden) {
        await openProject(id);
      } else {
        // Refresh settings and pending redraws while preserving unsaved card edits.
        const updated = await http(reviewRoute(id, project.review_page?.page,
          project.review_page?.filter, project.last_redraw?.export));
        Object.assign(project, {settings: updated.settings, scenes: updated.scenes,
          review_page: updated.review_page, review_stats: updated.review_stats});
        if (updated.review_page) drawReviewPage();
      }
      notice('提示词设置已保存。');
    } catch (error) {
      const feedback = $('prompt-settings-feedback');
      feedback.textContent = error.message;
      feedback.classList.add('error');
    }
  });
});
for (const field of keyFields) {
  field.addEventListener('input', () => {
    if (project) rememberKey(project.id, field.value, field);
  });
}

$('supplement-scenes').addEventListener('click', () => action(async () => {
  const {id} = project;
  const key = rememberKey(id, $('card-key').value);
  const button = $('supplement-scenes');
  const feedback = $('supplement-feedback');
  button.disabled = true;
  feedback.classList.remove('error');
  feedback.textContent = '正在提交补提取任务…';
  try {
    await Promise.all([...$('card-editors').children].map(e => e.waitForTree?.()));
    await http(route(id, 'supplement'), {key, cards: cardChanges()});
    await openProject(id);
  } catch (error) {
    feedback.textContent = error.message;
    feedback.classList.add('error');
  } finally {
    button.disabled = false;
  }
}));

$('card-form').addEventListener('submit', (event) => {
  event.preventDefault();
  action(async () => {
    const { id } = project;
    const generate = event.submitter?.id === 'generate';
    const redrawChanges = event.submitter?.id === 'redraw-changed-cards';
    const paused = editingCards && project.can_edit_paused_cards;
    const editors = Array.from($('card-editors').children);
    await Promise.all(editors.map(editor => editor.waitForTree?.()));
    const cards = cardChanges();
    const redrawCards = editors.filter((editor) => editor.querySelector('[data-redraw-card]')?.checked)
      .map((editor) => editor.dataset.cardId);
    const feedback = $('card-feedback');
    const hasEdits = Object.keys(cards).length > 0 || redrawCards.length > 0;
    const key = rememberKey(id, $(paused ? 'resume-key' : 'card-key').value);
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
  const form = $('resume-form');
  const settings = {
    api_url: $('resume-url').value, api_model: $('resume-model').value, comfy_url: $('resume-comfy').value,
    reasoning_effort: form.elements.reasoning_effort.value,
    ...readPromptConcurrency(form),
    ...readSceneOutputFields(form),
  };
  if (!$('resume-budget').hidden) {
    Object.assign(settings, readContextWindow(form));
    settings.tokens_per_han_char = Number($('resume-tokens-per-han-char').value);
    settings.context_split_percent = Number($('resume-context-split-percent').value);
    for (const name of analysisBatchFields) settings[name] = Number(form.elements[name].value);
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
    const key = rememberKey(id, $('resume-key').value);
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

function navigateReview(page, filter = project.review_page.filter) {
  if (locked) {
    $('scene-filter').value = project.review_page.filter;
    reviewPageSize.value = project.review_page.page_size;
    return;
  }
  return action(async () => {
    try {
      await loadReviewPage(page, filter);
    } catch (error) {
      $('scene-filter').value = project.review_page.filter;
      reviewPageSize.value = project.review_page.page_size;
      throw error;
    }
  });
}

$('scene-filter').addEventListener('change', event => navigateReview(1, event.target.value));
reviewPageSize.addEventListener('change', async () => {
  const size = reviewPageSize.value;
  await navigateReview(1);
  if (project?.review_page && Number(size) === project.review_page.page_size) {
    localStorage.setItem('epub-illustrator-review-page-size', size);
  }
});
for (const pager of reviewPagers) {
  for (const button of pager.querySelectorAll('[data-page-step]')) {
    button.addEventListener('click', () => navigateReview(project.review_page.page + Number(button.dataset.pageStep)));
  }
  pager.querySelector('form').addEventListener('submit', event => {
    event.preventDefault();
    navigateReview(event.target.elements.page.valueAsNumber);
  });
}
const rerenderMarked = () => action(async () => {
  if (!marked.size) return;
  const field = $('rerender-count');
  if (!field.reportValidity()) return;
  const { id } = project;
  await http(route(id, 'rerender'), { ids: [...marked], count: Number(field.value),
    score: $('rerender-score').checked, key: rememberKey(id, $('review-key').value) });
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
