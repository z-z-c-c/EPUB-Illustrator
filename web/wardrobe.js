'use strict';

function blankWardrobe() {
  return { enabled: false, mode: 'ai_auto', required_groups: [], groups: [], items: [], outfits: [] };
}

function wardrobeId() {
  return crypto.randomUUID().replaceAll('-', '');
}

function wardrobeButton(text, handler) {
  const button = element('button', text);
  button.type = 'button';
  button.addEventListener('click', handler);
  return button;
}

function wardrobeField(tag, value, placeholder, onInput) {
  const input = element(tag);
  if (tag === 'textarea') input.rows = 2;
  else input.type = 'text';
  input.value = value;
  input.placeholder = placeholder;
  if (onInput) input.addEventListener('input', () => onInput(input.value));
  return input;
}

function wardrobeLabel(text, control) {
  const label = element('label', text);
  label.append(control);
  return label;
}

function wardrobeImportPrompt(name, { traits, tag }, style, closet, defaults) {
  const definitions = [...defaults, ...closet.groups].filter((group) => group.label.trim());
  const labels = new Map(definitions.map(({ id, label }) => [id, label]));
  const items = closet.items.filter((item) => labels.has(item.group) && item.prompt.trim())
    .map((item) => ({ ...item, prompt: item.prompt.replace(/\s*\r?\n\s*/g, ' ') }));
  const itemsById = new Map(items.map((item) => [item.id, item]));
  const groups = definitions.flatMap((group) => {
    const conflicts = definitions.filter((other) =>
      group.conflicts.includes(other.id) || other.conflicts.includes(group.id));
    const restriction = conflicts.length ? '（与' + conflicts.map((other) => other.label).join('、') + '互斥）' : '';
    return [
      '- ' + group.label + restriction + (group.description ? ' · ' + group.description : ''),
      ...items.filter((item) => item.group === group.id).map((item) => '  - ' + item.prompt),
    ];
  });
  const outfits = closet.outfits.flatMap((outfit) => {
    const pieces = outfit.item_ids.map((id) => itemsById.get(id)).filter(Boolean);
    if (!outfit.name && !pieces.length) return [];
    return [
      '- ' + (outfit.name || '（未命名套装草稿）'),
      ...(outfit.notes ? ['  - 适用场景 ' + outfit.notes] : []),
      ...pieces.map(({ group, prompt }) => '  - ' + labels.get(group) + ' = ' + prompt),
    ];
  });
  const exampleGroup = ['外层', '腰饰', '手饰'].find((label) => !definitions.some((group) => group.label === label));
  const example = [
    ...(exampleGroup ? ['[新组]', exampleGroup, ''] : []),
    '[散装]', '鞋子 = 深棕色系带短靴', '鞋子 = 浅灰色圆头搭扣鞋', '',
    '[套装 苔绿旅行装]', '@适用场景 = 野外赶路、城镇散步',
    '发型 = 松松的侧辫', '上装 = 苔绿色旅行夹克', '下装 = 深靛蓝长裙', '鞋子 = 深棕色系带短靴',
  ];
  return [
    '为小说角色「' + name + '」设计衣柜单品和套装。',
    style.trim() || '请设计 3 套适合不同场景的服装，每套搭配发型，并给出几件额外可混搭的单品。',
    project.settings.prompt_language === 'prefer_zh' || project.settings.translate_features
      ? '用中文填写新组名和服装描述。' : '用英文填写新组名和服装描述，保留下面给出的中文格式和已有组名。',
    '用简洁、具体的可见特征描述发型和服装。只输出下述格式的纯文本，不要加代码围栏、项目符号或解释。',
    '参考下列角色卡和衣柜。保留固定外貌，可以原样复用已有单品，并为新套装使用不同的名称。',
    ...(traits.length ? ['', '固定外貌', ...traits.map((trait) => '- ' + trait)] : []),
    ...(tag ? ['', '人物标签', '- ' + tag] : []),
    '', '可用服装组、互斥关系与已有单品', ...groups,
    ...(outfits.length ? ['', '已有套装', ...outfits] : []),
    '', '文本格式',
    '- [新组]：每行写一个新组。用「新组名 = 已有组名」声明互斥，多个互斥组用顿号分隔。',
    '- [散装]：每行写「组名 = 服装描述」，同组可以写多件。',
    '- [套装 名称]：每组最多一件，互斥组不能同时选入。可写「@适用场景 = 场景说明」。',
    '- 只使用现有组或在 [新组] 声明的组。套装条目会自动加入衣柜，重复单品会复用，无需写两遍。',
    '- 按需省略 [新组] 或 [散装]。每个服装描述写在一行。以下为格式示例，请按要求生成新造型。',
    '', ...example,
  ].join('\n');
}

function openWardrobeImport(actions, trigger) {
  const dialog = element('dialog', undefined, 'panel wardrobe-import-dialog');
  const title = element('h2', '批量导入服装');
  dialog.setAttribute('aria-label', title.textContent);
  const style = wardrobeField('textarea', '', '');
  style.className = 'wardrobe-import-text';
  const apiKey = element('input');
  apiKey.type = 'password';
  apiKey.autocomplete = 'off';
  apiKey.spellcheck = false;
  apiKey.value = actions.apiKey();
  const prompt = element('details');
  const promptField = wardrobeField('textarea', '', '');
  promptField.readOnly = true;
  promptField.rows = 7;
  promptField.setAttribute('aria-label', '给 AI 的生成提示词');
  prompt.append(element('summary', '查看生成提示词'), promptField);
  const copyStatus = element('p', '', 'hint');
  copyStatus.setAttribute('role', 'status');
  const syncPrompt = () => { promptField.value = actions.prompt(style.value); };
  style.addEventListener('input', syncPrompt);
  prompt.addEventListener('toggle', () => { if (prompt.open) syncPrompt(); });
  syncPrompt();
  const copy = wardrobeButton('复制 AI 生成提示词', async () => {
    syncPrompt();
    try {
      await navigator.clipboard.writeText(promptField.value);
      copyStatus.textContent = '已复制。将提示词发给 AI，再把生成的服装文本贴到下方。';
    } catch {
      prompt.open = true;
      promptField.focus();
      promptField.select();
      copyStatus.textContent = '请按 Ctrl+C 复制已选中的提示词。';
    }
  });

  const input = wardrobeField('textarea', '', '');
  input.rows = 9;
  input.className = 'wardrobe-import-text wardrobe-import-source';
  input.spellcheck = false;
  const source = wardrobeLabel('服装文本（可粘贴或编辑）', input);
  const status = element('p', '', 'hint');
  status.setAttribute('role', 'status');
  const review = element('div', undefined, 'wardrobe-import-preview');
  let resolutions = {};
  let pending = null;
  let checking = false;
  const apply = wardrobeButton('加入衣柜', () => {
    if (!pending) return;
    actions.apply(pending);
    dialog.close();
  });
  apply.className = 'primary';
  apply.disabled = true;
  input.addEventListener('input', () => {
    pending = null;
    resolutions = {};
    apply.disabled = true;
    review.replaceChildren();
    status.textContent = '';
    status.classList.remove('error');
  });

  function describe(result) {
    review.replaceChildren();
    const changes = result.groups.length + result.items.length
      + result.outfits.filter((outfit) => ['added', 'replaced'].includes(outfit.action)).length;
    status.textContent = changes ? '检查完毕，可以加入当前角色的衣柜。' : '这些内容已在衣柜里，当前没有新增或替换。';
    const lists = [
      ['新增服装组', result.groups.map((group) => group.name
        + (group.conflicts.length ? '（与' + group.conflicts.join('、') + '互斥）' : ''))],
      ['新增单品', result.items.map((item) => item.group + '　' + item.prompt)],
      ['复用单品', result.reused.map((item) => item.group + '　' + item.prompt)],
    ];
    for (const [label, rows] of lists) {
      if (rows.length) review.append(element('h3', label + ' · ' + rows.length),
        ...rows.map((row) => element('p', row)));
    }
    const actions = { added: '新增', replaced: '替换', kept: '保留原套装', unchanged: '已有相同套装' };
    if (result.outfits.length) review.append(element('h3', '套装 · ' + result.outfits.length));
    for (const outfit of result.outfits) {
      const detail = element('details');
      detail.append(element('summary', outfit.name + ' · ' + actions[outfit.action]));
      if (outfit.notes && outfit.items.length) detail.append(element('p', '适用场景　' + outfit.notes));
      for (const item of outfit.items) detail.append(element('p', item.group + '　' + item.prompt));
      review.append(detail);
    }
    pending = changes ? result.wardrobe : null;
    apply.disabled = !pending;
  }

  function showCollisions(collisions) {
    review.replaceChildren();
    status.textContent = '请选择同名套装的处理方式，再点「预览导入」。';
    for (const { line, name } of collisions) {
      const select = element('select');
      select.append(new Option('请选择', ''), new Option('保留原套装', 'keep'),
        new Option('替换原套装', 'replace'), new Option('改名导入', 'rename'));
      const previous = resolutions[line] || {};
      select.value = previous.action || '';
      const renamed = wardrobeField('input', previous.name || '', '');
      const renamedField = wardrobeLabel('导入后的名称', renamed);
      renamedField.hidden = select.value !== 'rename';
      const update = () => {
        resolutions[line] = { action: select.value, name: renamed.value.trim() };
        renamedField.hidden = select.value !== 'rename';
      };
      select.addEventListener('change', update);
      renamed.addEventListener('input', update);
      review.append(wardrobeLabel('第 ' + line + ' 行 · 「' + name + '」', select), renamedField);
    }
  }

  async function check(message, request) {
    if (checking) return;
    checking = true;
    pending = null;
    apply.disabled = true;
    preview.disabled = true;
    generate.disabled = true;
    input.readOnly = true;
    review.inert = true;
    status.classList.remove('error');
    status.textContent = message;
    try {
      let result = await request();
      if (!dialog.open) return;
      const generated = Boolean(result.preview);
      if (generated) {
        input.value = result.text;
        resolutions = {};
        result = result.preview;
      }
      if (result.collisions) showCollisions(result.collisions);
      else describe(result);
      if (generated && !result.collisions) source.scrollIntoView({ block: 'start' });
      else if (review.childElementCount) review.scrollIntoView({ block: 'start' });
    } catch (error) {
      status.textContent = error.message;
      status.classList.add('error');
    } finally {
      checking = false;
      preview.disabled = false;
      generate.disabled = false;
      input.readOnly = false;
      review.inert = false;
    }
  }

  const preview = wardrobeButton('预览导入', () => check('正在检查服装文本…',
    () => actions.preview(input.value, resolutions)));
  const generate = wardrobeButton('用当前模型生成', () => check('正在为这张角色卡生成服装…',
    () => actions.generate(style.value, apiKey.value.trim())));
  const generationControls = element('div', undefined, 'card-actions');
  generationControls.append(generate, copy);
  const controls = element('div', undefined, 'card-actions');
  controls.append(preview, apply, wardrobeButton('关闭', () => dialog.close()));
  const content = element('div', undefined, 'wardrobe-import-content');
  content.append(wardrobeLabel('生成要求（可选）', style), wardrobeLabel('文本 API Key（按需填写）', apiKey),
    generationControls, copyStatus, prompt, source, review);
  const footer = element('div', undefined, 'wardrobe-import-footer');
  footer.append(status, controls);
  dialog.append(title, content, footer);
  dialog.addEventListener('close', () => {
    dialog.remove();
    trigger.focus();
  }, { once: true });
  document.body.append(dialog);
  dialog.showModal();
  input.focus({ preventScroll: true });
}

function buildWardrobeEditor(card, defaults, importOptions) {
  const draft = structuredClone({ ...blankWardrobe(), ...card.wardrobe });
  const panel = element('section', undefined, 'wardrobe-editor');
  const tree = card.treeCloset;
  const toggle = element('input');
  toggle.type = 'checkbox';
  toggle.checked = draft.enabled;
  const toggleLabel = element('label');
  toggleLabel.append(toggle, ' 自定义服装与发型');
  if (tree) toggleLabel.hidden = true;
  const body = element('div', undefined, 'wardrobe-body');
  body.hidden = !draft.enabled;
  toggle.addEventListener('change', () => { draft.enabled = toggle.checked; body.hidden = !toggle.checked; });

  const mode = element('select');
  mode.append(new Option('AI 从衣柜挑散装', 'ai'), new Option('AI 选整套', 'ai_outfit'),
    new Option('AI 自选整套或散装', 'ai_auto'), new Option('每幕随机选整套或散装', 'random'));
  mode.value = draft.mode;
  const selectionHint = element('p', '', 'hint');
  const controls = element('div', undefined, 'wardrobe-controls');
  const feedback = element('p', '', 'hint');
  feedback.setAttribute('role', 'status');
  const groupList = element('div', undefined, 'wardrobe-groups');
  const outfitList = element('div', undefined, 'wardrobe-groups');
  const expanded = new Set(draft.items.map((item) => item.group));
  const expandedOutfits = new Set();
  const newEntryDrafts = new Map();
  const newGroupDrafts = new Map();
  const outfitControls = new Map();
  const wardrobeViews = new Map();
  let removedItem = null;
  let clearedWardrobe = null;
  let openPicker = null;
  const closeOutsidePicker = (event) => {
    if (openPicker && !openPicker.row.contains(event.target)) openPicker.close();
  };
  panel.addEventListener('focusin', closeOutsidePicker);
  panel.addEventListener('pointerdown', closeOutsidePicker);
  const signature = (item) => `${item.group} ${item.prompt.trim().toLowerCase().replace(/\s+/g, ' ')}`;
  function updateMode() {
    body.classList.toggle('outfit-mode', draft.mode === 'ai_outfit');
    const hints = {
      ai: '勾选哪个组，该组有可用条目且可以搭配时就选一项。',
      ai_outfit: '模型会按场景选用一套已保存的搭配。',
      ai_auto: '模型按场景决定选整套或从衣柜搭配。选散装时按组执行必选。',
      random: '每幕先随机选整套或散装。散装会随机组合单品，并遵守必选和互斥。',
    };
    selectionHint.textContent = hints[draft.mode];
  }
  mode.addEventListener('change', () => {
    draft.mode = mode.value;
    updateMode();
  });
  updateMode();

  function canRemove(items) {
    const ids = new Set(items.map((item) => item.id));
    const outfit = draft.outfits.find((row) => row.item_ids.some((id) => ids.has(id)));
    if (outfit) {
      feedback.textContent = `衣柜条目仍用于「${outfit.name || '新套装'}」，请先在套装里移除。`;
      feedback.classList.add('error');
      return false;
    }
    feedback.textContent = '';
    feedback.classList.remove('error');
    return true;
  }

  function mergeOriginals(items) {
    const existing = new Set(draft.items.map(signature));
    const groupKey = (name) => name.normalize('NFKC').trim().toLowerCase().replace(/\s+/g, ' ');
    const groups = new Map([...defaults, ...draft.groups].map((group) => [group.id, group]));
    const names = new Map([...groups.values()].map((group) => [groupKey(group.label), group]));
    const ids = new Set(draft.items.map((item) => item.id));
    const created = new Set();
    const findGroup = (item) => groups.get(item.group) || (item.group_label && names.get(groupKey(item.group_label)));
    let added = 0;
    let remaining = 0;
    for (const item of items) {
      if (ids.has(item.id)) continue;
      const key = item.group_label ? groupKey(item.group_label) : '';
      let group = findGroup(item);
      const description = signature({ ...item, group: group?.id || item.group });
      if (existing.has(description)) continue;
      if (!group && !key) {
        remaining += 1;
        continue;
      }
      if (!group) {
        group = { id: item.group, label: item.group_label, conflicts: [] };
        draft.groups.push(group);
        groups.set(group.id, group);
        names.set(key, group);
        created.add(group.id);
      }
      existing.add(description);
      ids.add(item.id);
      draft.items.push({ id: item.id, group: group.id, prompt: item.prompt, source: item.source, anchor: item.anchor });
      expanded.add(group.id);
      added += 1;
    }
    const originalNames = new Map();
    for (const item of items) {
      const group = findGroup(item);
      if (group && item.group_label) originalNames.set(groupKey(item.group_label), group);
    }
    const applied = [];
    const existingPairs = [];
    const unmatched = [];
    const seenPairs = new Set();
    for (const item of items) {
      const source = findGroup(item);
      for (const target of item.group_conflicts || []) {
        const key = groupKey(target);
        const other = groups.get(key) || originalNames.get(key) || names.get(key);
        const pair = [source?.id || groupKey(item.group_label || item.group), other?.id || key].sort().join('/');
        if (seenPairs.has(pair)) continue;
        seenPairs.add(pair);
        const label = `「${source?.label || item.group_label}」与「${other?.label || target}」`;
        if (!source || !other) {
          unmatched.push(label);
          continue;
        }
        if (source === other || source.conflicts.includes(other.id) || other.conflicts.includes(source.id)) continue;
        // A single stored direction is enough. Keep existing groups editable by the user.
        if (created.has(source.id)) source.conflicts.push(other.id);
        else if (created.has(other.id)) other.conflicts.push(source.id);
        else {
          existingPairs.push(label);
          continue;
        }
        applied.push(label);
      }
    }
    if (added) drawGroups();
    return { added, addedGroups: created.size, remaining, applied, existingPairs, unmatched };
  }

  function createGroup(label = '') {
    const group = { id: 'custom-' + wardrobeId(), label, conflicts: [] };
    draft.groups.push(group);
    expanded.add(group.id);
    return group;
  }

  function showOutfitGroup(outfit, group, reopenMenu = false) {
    expanded.add(group.id);
    expandedOutfits.add(outfit.id);
    drawGroups();
    const groupRow = outfitList.children[draft.outfits.indexOf(outfit)]
      .querySelector('[data-outfit-group="' + group.id + '"]');
    if (reopenMenu) {
      const toggle = groupRow.querySelector('.outfit-picker-toggle');
      toggle.focus();
      toggle.click();
    } else {
      groupRow.querySelector('textarea').focus();
    }
  }

  function confirmOutfitDelete(outfit) {
    const dialog = element('dialog', undefined, 'panel outfit-delete-dialog');
    const title = element('h3', '删除「' + (outfit.name || '新套装') + '」');
    dialog.setAttribute('aria-label', title.textContent);
    const select = element('select');
    select.append(new Option('仅删除套装', 'outfit'),
      new Option('删除套装及未被其他套装引用的单品', 'unused'),
      new Option('删除套装及全部单品', 'all'));
    const others = draft.outfits.filter((row) => row !== outfit);
    const shared = new Set(others.flatMap((row) => row.item_ids));
    const selected = new Set(outfit.item_ids);
    const impact = element('div', undefined, 'outfit-delete-impact');
    function showImpact() {
      const affected = others.filter((row) => row.item_ids.some((id) => selected.has(id)));
      impact.replaceChildren();
      if (select.value === 'all') {
        impact.append(element('p', affected.length ? '同时影响以下套装' : '其他套装未引用这些单品。'));
        if (affected.length) {
          const list = element('ul');
          for (const row of affected) {
            const empty = row.item_ids.every((id) => selected.has(id));
            list.append(element('li', (row.name || '未命名套装') + (empty ? '（将变空，请补齐或删除）' : '')));
          }
          impact.append(list);
        }
      }
      return affected;
    }
    select.addEventListener('change', showImpact);
    const actions = element('div', undefined, 'card-actions');
    actions.append(wardrobeButton('取消', () => dialog.close()), wardrobeButton('确认删除', () => {
        const ids = new Set([...selected].filter((id) => select.value === 'all' ||
          (select.value === 'unused' && !shared.has(id))));
        draft.outfits = others;
        draft.items = draft.items.filter((item) => !ids.has(item.id));
        for (const row of others) row.item_ids = row.item_ids.filter((id) => !ids.has(id));
        for (const [key, entry] of newEntryDrafts) {
          if (ids.has(entry.itemId)) newEntryDrafts.delete(key);
        }
        if (ids.size) {
          removedItem = null;
          undoDelete.hidden = true;
        }
        expandedOutfits.delete(outfit.id);
        newGroupDrafts.delete(outfit.id);
        dialog.close();
        drawGroups();
      }));
    dialog.append(title, wardrobeLabel('删除范围', select), impact, actions);
    dialog.addEventListener('close', () => dialog.remove(), { once: true });
    document.body.append(dialog);
    dialog.showModal();
  }

  function deleteOutfitItem(item, outfit, group) {
    if (tree?.saved('item', item.id)) return tree.remove('item', item.id);
    const index = draft.items.indexOf(item);
    if (index < 0) return;
    const using = draft.outfits.filter((row) => row.item_ids.includes(item.id));
    const emptied = using.some((row) => row.item_ids.length === 1);
    const names = using.map((row) => row.name || '未命名套装').join('、');
    const outfitPositions = new Map(using.map((row) => [row.id, row.item_ids.indexOf(item.id)]));
    removedItem = { item, index, outfitPositions };
    draft.items.splice(index, 1);
    for (const row of using) row.item_ids = row.item_ids.filter((id) => id !== item.id);
    for (const [key, entry] of newEntryDrafts) {
      if (entry.itemId === item.id) newEntryDrafts.delete(key);
    }
    showOutfitGroup(outfit, group, true);
    feedback.classList.remove('error');
    feedback.textContent = '已删除「' + item.prompt + '」' + (using.length ? '，已从' + names + '移除。' : '。')
      + (emptied ? '变空的套装请补充单品或删除。' : '');
    undoDelete.hidden = false;
  }

  function undoOutfitDelete(pickerOutfit, pickerGroup) {
    if (!removedItem) return;
    const { item, index, outfitPositions } = removedItem;
    removedItem = null;
    undoDelete.hidden = true;
    const group = [...defaults, ...draft.groups].find((row) => row.id === item.group);
    if (!group) {
      feedback.textContent = '该服装组已删除，无法撤销此次单品删除。';
      feedback.classList.add('error');
      return;
    }
    const duplicate = draft.items.find((row) => signature(row) === signature(item));
    const restored = duplicate || { ...item };
    if (!duplicate) {
      if (draft.items.some((row) => row.id === restored.id)) restored.id = wardrobeId();
      draft.items.splice(index, 0, restored);
    }
    const definitions = [...defaults, ...draft.groups];
    for (const outfit of draft.outfits.filter((row) => outfitPositions.has(row.id))) {
      const used = draft.items.filter((row) => outfit.item_ids.includes(row.id));
      if (!used.some((row) => row.group === group.id || group.conflicts.includes(row.group)
          || definitions.find((definition) => definition.id === row.group)?.conflicts.includes(group.id))) {
        outfit.item_ids.splice(outfitPositions.get(outfit.id), 0, restored.id);
      }
    }
    if (pickerOutfit) showOutfitGroup(pickerOutfit, pickerGroup);
    else drawGroups();
    feedback.classList.remove('error');
    feedback.textContent = '已撤销删除「' + item.prompt + '」。';
  }

  const undoDelete = wardrobeButton('撤销删除', () => undoOutfitDelete());
  undoDelete.hidden = true;

  const undoClear = wardrobeButton('撤销清空衣柜', () => {
    if (!clearedWardrobe) return;
    if (draft.items.length || draft.outfits.length || JSON.stringify(draft.groups) !== clearedWardrobe.groups) {
      feedback.textContent = '清空后已添加服装或修改服装组。请先撤回这些改动，再恢复原衣柜。';
      feedback.classList.add('error');
      return;
    }
    draft.items = clearedWardrobe.items;
    draft.outfits = clearedWardrobe.outfits;
    if (clearedWardrobe.mode === 'ai_outfit' && draft.mode === 'ai') {
      draft.mode = mode.value = 'ai_outfit';
      updateMode();
    }
    for (const id of clearedWardrobe.expandedOutfits) expandedOutfits.add(id);
    for (const [id, value] of clearedWardrobe.newGroupDrafts) newGroupDrafts.set(id, value);
    clearedWardrobe = null;
    undoClear.hidden = true;
    drawGroups();
    clearWardrobe.focus();
    feedback.classList.remove('error');
    feedback.textContent = '已恢复此角色的衣柜。';
  });
  undoClear.hidden = true;

  const clearWardrobe = wardrobeButton('清空此角色衣柜', () => {
    if (!draft.items.length && !draft.outfits.length) return;
    if (tree && !window.confirm('将从来源清空当前可用的散件和套装，其他继承这些服装的形态也会受影响。继续？')) return;
    readDraft(true);
    const outfitMode = draft.mode === 'ai_outfit';
    clearedWardrobe = {
      items: draft.items, outfits: draft.outfits, mode: draft.mode, groups: JSON.stringify(draft.groups),
      expandedOutfits: [...expandedOutfits], newGroupDrafts: [...newGroupDrafts],
    };
    draft.items = [];
    draft.outfits = [];
    expandedOutfits.clear();
    newEntryDrafts.clear();
    newGroupDrafts.clear();
    removedItem = null;
    undoDelete.hidden = true;
    if (outfitMode) {
      draft.mode = mode.value = 'ai';
      updateMode();
    }
    drawGroups();
    undoClear.hidden = false;
    undoClear.focus();
    feedback.classList.remove('error');
    feedback.textContent = '已清空此角色的单品和套装。保存角色卡后生效。'
      + (outfitMode ? ' 选衣方式已切换为「AI 从衣柜挑散装」。' : '');
  });
  clearWardrobe.classList.add('danger-text');

  function outfitPieceEditor(outfit, group, updateConflicts) {
    const row = element('div', undefined, 'outfit-group-field');
    row.dataset.outfitGroup = group.id;
    const name = element('span');
    const key = outfit.id + '/' + group.id;
    const activeItem = () => draft.items.find((item) => item.group === group.id && outfit.item_ids.includes(item.id));
    const items = () => draft.items.filter((item) => item.group === group.id && item.prompt.trim());
    let blocked = false;
    let composing = false;
    const menu = element('ul', undefined, 'outfit-picker-options');
    menu.id = 'outfit-pieces-' + outfit.id + '-' + group.id;
    menu.hidden = true;
    const edit = newEntryDrafts.get(key);
    const input = wardrobeField('textarea', edit && edit.itemId === activeItem()?.id
      ? edit.text : activeItem()?.prompt || '', '', (text) => {
      newEntryDrafts.set(key, { itemId: activeItem()?.id, text });
    });
    input.rows = 1;
    const toggle = wardrobeButton('▾', () => setOpen(menu.hidden));
    toggle.className = 'outfit-picker-toggle';
    toggle.setAttribute('aria-controls', menu.id);
    toggle.setAttribute('aria-expanded', 'false');

    function rename() {
      const label = group.label || '新互斥组';
      name.textContent = label;
      toggle.setAttribute('aria-label', label + '的衣柜单品');
    }

    function setOpen(open) {
      if (open && openPicker?.row !== row) openPicker?.close();
      menu.hidden = !open;
      toggle.setAttribute('aria-expanded', String(open));
      if (open) {
        openPicker = { row, close: () => setOpen(false) };
        drawOptions();
      } else if (openPicker?.row === row) {
        openPicker = null;
      }
    }

    function setSelection(id) {
      const current = activeItem()?.id;
      if (id === current) return;
      if (!current) outfit.item_ids.push(id);
      else outfit.item_ids.splice(outfit.item_ids.indexOf(current), 1, ...(id ? [id] : []));
    }

    function choose(id) {
      setSelection(id);
      newEntryDrafts.delete(key);
      input.value = activeItem()?.prompt || '';
      setOpen(false);
      updateConflicts();
      input.focus();
    }

    function drawOptions() {
      const empty = element('li');
      const clear = wardrobeButton('留空', () => choose());
      clear.dataset.piece = '';
      empty.append(clear);
      const current = activeItem();
      const entries = items().map((item) => {
        const option = element('li');
        const selectedHere = item === current;
        const chooseItem = wardrobeButton(featureLabel(card, item.prompt), () => choose(item.id));
        chooseItem.dataset.piece = item.id;
        chooseItem.title = item.prompt;
        chooseItem.disabled = blocked && !selectedHere;
        if (selectedHere) chooseItem.setAttribute('aria-current', 'true');
        const remove = wardrobeButton('删除', () => deleteOutfitItem(item, outfit, group));
        remove.className = 'outfit-picker-delete';
        remove.title = '从衣柜删除';
        remove.setAttribute('aria-label', '删除衣柜单品 ' + item.prompt);
        option.append(chooseItem, remove);
        return option;
      });
      menu.replaceChildren(empty, ...entries);
    }

    function commit(asNew = false) {
      if (!newEntryDrafts.has(key) || input.readOnly) return;
      newEntryDrafts.delete(key);
      const current = activeItem();
      const prompt = input.value.trim();
      if (asNew && (!prompt || blocked)) {
        input.value = current?.prompt || '';
        return;
      }
      if (!prompt) {
        setSelection();
      } else if (asNew || prompt !== current?.prompt) {
        const normalized = signature({ group: group.id, prompt });
        const duplicate = items().find((item) => signature(item) === normalized);
        if (duplicate) {
          setSelection(duplicate.id);
        } else if (!asNew && current) {
          current.prompt = prompt;
          current.source = 'user';
          delete current.anchor;
        } else {
          const item = { id: wardrobeId(), group: group.id, prompt };
          draft.items.push(item);
          setSelection(item.id);
        }
      }
      input.value = activeItem()?.prompt || '';
      setOpen(false);
      wardrobeViews.get(group.id)?.();
      updateConflicts();
      for (const control of outfitControls.get(group.id) || []) control.refresh();
    }

    function refresh(isBlocked = blocked) {
      blocked = isBlocked;
      input.readOnly = blocked && !activeItem();
      if (!newEntryDrafts.has(key)) input.value = activeItem()?.prompt || '';
      if (!menu.hidden) drawOptions();
    }

    row.addEventListener('focusout', (event) => {
      if (row.contains(event.relatedTarget)) return;
      // The dropdown buttons share the field, so selecting an item can replace uncommitted text.
      if (!composing) commit();
      setOpen(false);
    });
    input.addEventListener('compositionstart', () => { composing = true; });
    input.addEventListener('compositionend', () => {
      composing = false;
      if (!row.contains(document.activeElement)) queueMicrotask(() => commit());
    });
    row.addEventListener('keydown', (event) => {
      if (composing || event.isComposing || event.keyCode === 229) return;
      const piece = event.target.dataset.piece;
      if (event.key === 'Escape' && (!menu.hidden || newEntryDrafts.has(key))) {
        event.preventDefault();
        newEntryDrafts.delete(key);
        input.value = activeItem()?.prompt || '';
        setOpen(false);
        input.focus();
      } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        const inField = event.target === input;
        if (!inField && event.target !== toggle && !menu.contains(event.target)) return;
        if (inField && input.value.includes('\n') && !event.altKey && menu.hidden) return;
        event.preventDefault();
        if (menu.hidden) setOpen(true);
        const choices = [...menu.querySelectorAll('button[data-piece]:enabled')];
        const index = choices.indexOf(event.target);
        const step = event.key === 'ArrowDown' ? 1 : -1;
        const next = index < 0 ? (step === 1 ? 0 : choices.length - 1)
          : (index + step + choices.length) % choices.length;
        choices[next].focus();
      } else if (event.key === 'Delete' && piece) {
        event.preventDefault();
        const item = items().find((row) => row.id === piece);
        if (item) deleteOutfitItem(item, outfit, group);
      } else if (event.key === 'Enter' && event.target === input && !event.shiftKey) {
        event.preventDefault();
        commit(event.ctrlKey || event.metaKey);
      } else if ((event.ctrlKey || event.metaKey) && !event.shiftKey && event.key.toLowerCase() === 'z'
                 && removedItem && !newEntryDrafts.has(key)) {
        event.preventDefault();
        undoOutfitDelete(outfit, group);
      }
    });

    const field = element('div', undefined, 'outfit-picker-field');
    const label = element('label', undefined, 'outfit-picker-label');
    label.append(name, input);
    field.append(label, toggle);
    row.append(field, menu);
    rename();
    const controls = { rename, refresh, commit: () => { if (!composing) commit(); } };
    if (!outfitControls.has(group.id)) outfitControls.set(group.id, []);
    outfitControls.get(group.id).push(controls);
    return { row, refresh };
  }

  function outfitGroupCreator(outfit) {
    const create = element('details', undefined, 'outfit-group-field outfit-new-group');
    const pending = newGroupDrafts.get(outfit.id) || { label: '', prompt: '' };
    create.open = Boolean(pending.label || pending.prompt);
    const status = element('p', '', 'hint error');
    status.setAttribute('role', 'status');
    const label = wardrobeField('input', pending.label, '', (value) => {
      pending.label = value;
      newGroupDrafts.set(outfit.id, pending);
      status.textContent = '';
      label.removeAttribute('aria-invalid');
    });
    const description = wardrobeField('textarea', pending.prompt, '', (value) => {
      pending.prompt = value;
      newGroupDrafts.set(outfit.id, pending);
    });
    const add = wardrobeButton('加入套装和衣柜', () => {
      const name = label.value.trim();
      const duplicate = [...defaults, ...draft.groups].some(
        (group) => group.label.trim().toLowerCase() === name.toLowerCase()
      );
      if (!name || duplicate) {
        status.textContent = name ? '已有同名服装组，请在套装中使用该组。' : '请输入服装组名称。';
        label.setAttribute('aria-invalid', 'true');
        label.focus();
        return;
      }
      const group = createGroup(name);
      const prompt = description.value.trim();
      if (prompt) {
        const item = { id: wardrobeId(), group: group.id, prompt };
        draft.items.push(item);
        outfit.item_ids.push(item.id);
      }
      newGroupDrafts.delete(outfit.id);
      showOutfitGroup(outfit, group);
    });
    label.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault();
        add.click();
      }
    });
    create.append(element('summary', '添加服装组'), wardrobeLabel('组名', label),
      wardrobeLabel('首件服装（可选）', description), add, status);
    return create;
  }

  const collect = wardrobeButton('整理原作服装', () => {
    feedback.classList.remove('error');
    const originals = card.original_clothes;
    if (!originals) {
      feedback.textContent = '这张角色卡没有随小说分析保存原作服装。新任务分析时会一并提取。';
      return;
    }
    if (!originals.length) {
      feedback.textContent = '已有分析结果中未找到该角色有明确原文依据的服装。';
      return;
    }
    const { added, addedGroups, remaining, applied, existingPairs, unmatched } = mergeOriginals(originals);
    const messages = [];
    if (added) {
      messages.push(`已将 ${added} 件原作单品填入衣柜。`);
      if (addedGroups) messages.push(`已创建 ${addedGroups} 个服装组。`);
      if (applied.length) messages.push(`已添加${applied.join('、')}的互斥关系。`);
      messages.push('保存角色卡后即可用于出图。');
    } else if (!remaining) {
      messages.push('已提取的原作单品都在衣柜里。');
    }
    if (remaining) messages.push(`有 ${remaining} 件缺少有效分组，未加入衣柜。`);
    if (existingPairs.length) messages.push(`${existingPairs.join('、')}涉及已有组，可在「与其他组互斥」确认。`);
    if (unmatched.length) messages.push(`${unmatched.join('、')}尚有服装组未匹配，已保留互斥建议。`);
    feedback.textContent = messages.join(' ');
  });
  const addGroup = wardrobeButton('添加互斥组', () => {
    createGroup();
    drawGroups();
    groupList.lastElementChild.querySelector('input[type="text"]').focus();
  });
  controls.append(wardrobeLabel('选衣方式', mode));
  if (!tree) controls.append(collect);
  controls.append(addGroup);
  if (importOptions) {
    const importButton = wardrobeButton('批量导入服装', () => {
      openWardrobeImport({
        apiKey: importOptions.apiKey,
        prompt: (style) => wardrobeImportPrompt(card.name, importOptions.readAppearance(), style, readDraft(), defaults),
        preview: (value, resolutions) => importOptions.preview(value, readDraft(true), resolutions),
        generate: (preferences, key) => importOptions.generate(preferences, key, readDraft(true)),
        apply: (updated) => {
          Object.assign(draft, updated);
          for (const item of updated.items) expanded.add(item.group);
          outfits.open = updated.outfits.length > 0 || outfits.open;
          drawGroups();
          feedback.classList.remove('error');
          feedback.textContent = '已加入当前衣柜。请保存角色卡。';
        },
      }, importButton);
    });
    controls.append(importButton);
  }
  if (tree) {
    clearWardrobe.textContent = '从来源清空可用衣物';
    const clearActions = element('div', undefined, 'closet-clear');
    clearActions.append(tree.clearLocal, clearWardrobe);
    controls.append(clearActions);
  } else controls.append(clearWardrobe);
  const outfits = element('details', undefined, 'wardrobe-group');
  const outfitHeading = element('summary');
  const addOutfit = wardrobeButton('添加套装', () => {
    const outfit = { id: wardrobeId(), name: '', notes: '', item_ids: [] };
    draft.outfits.push(outfit);
    expandedOutfits.add(outfit.id);
    drawOutfits();
    outfitList.lastElementChild.querySelector('input').focus();
  });
  outfits.open = draft.mode !== 'ai' && (draft.outfits.length > 0 || draft.mode === 'ai_outfit');
  mode.addEventListener('change', () => {
    if (draft.mode === 'ai_outfit' || draft.mode === 'ai_auto') outfits.open = true;
  });
  outfits.append(outfitHeading, element('p', '输入后按 Enter 或离开该组的编辑区即可同步。Ctrl+Enter 另存为新单品。用方向键浏览下拉列表，Delete 删除高亮单品，Ctrl+Z 撤销删除。', 'hint'),
    outfitList, addOutfit);
  body.append(controls, selectionHint, feedback, undoDelete, undoClear, outfits, groupList);
  panel.append(toggleLabel, body);

  function updateCounts() {
    if (tree) {
      tree.summary.textContent = `${draft.items.length} 件散件 · ${draft.outfits.length} 套搭配`;
      tree.clearLocal.disabled = !tree.hasLocal() && !draft.items.some(i => !tree.saved('item', i.id))
        && !draft.outfits.some(o => !tree.saved('outfit', o.id));
    }
    clearWardrobe.disabled = !draft.items.length && !draft.outfits.length;
  }
  function drawOutfits() {
    updateCounts();
    outfitHeading.textContent = `整套服装 · ${draft.outfits.length} 套`;
    const definitions = [...defaults, ...draft.groups];
    openPicker?.close();
    outfitControls.clear();
    outfitList.replaceChildren(...draft.outfits.map((outfit) => {
      const section = element('details', undefined, 'wardrobe-group');
      const heading = element('summary', outfit.name || '新套装');
      section.dataset.outfitId = outfit.id;
      section.open = expandedOutfits.has(outfit.id);
      section.addEventListener('toggle', () => {
        if (section.open) expandedOutfits.add(outfit.id);
        else expandedOutfits.delete(outfit.id);
      });
      const name = wardrobeField('input', outfit.name, '', (value) => {
        outfit.name = value;
        heading.textContent = value || '新套装';
      });
      const notes = wardrobeField('textarea', outfit.notes, '', (value) => { outfit.notes = value; });
      const fields = element('div', undefined, 'outfit-fields');
      section.append(heading);
      if (tree) section.append(tree.tools('outfit', outfit.id));
      section.append(wardrobeLabel('套装名称', name), wardrobeLabel('适用场景（可选）', notes),
        outfitGroupCreator(outfit), fields);
      if (!tree?.saved('outfit', outfit.id)) {
        section.append(wardrobeButton('删除套装', () => confirmOutfitDelete(outfit)));
      }
      const controls = new Map();
      function updateConflicts() {
        const selectedGroups = new Set(draft.items.filter((item) => outfit.item_ids.includes(item.id))
          .map((item) => item.group));
        for (const [group, { refresh }] of controls) {
          refresh(definitions.some((other) => other !== group && selectedGroups.has(other.id)
            && (group.conflicts.includes(other.id) || other.conflicts.includes(group.id))));
        }
      }
      for (const group of definitions) {
        const control = outfitPieceEditor(outfit, group, updateConflicts);
        controls.set(group, control);
        fields.append(control.row);
      }
      updateConflicts();
      return section;
    }));
  }

  function drawGroups() {
    const definitions = [...defaults, ...draft.groups];
    const conflictControls = new Map();
    wardrobeViews.clear();
    groupList.replaceChildren(...definitions.map((group) => {
      const custom = draft.groups.includes(group);
      const section = element('details', undefined, 'wardrobe-group');
      section.open = expanded.has(group.id);
      section.addEventListener('toggle', () => {
        if (section.open) expanded.add(group.id);
        else expanded.delete(group.id);
      });
      const items = () => draft.items.filter((item) => item.group === group.id);
      const heading = element('summary');
      const groupTitle = element('span');
      const drawHeading = () => {
        groupTitle.textContent = `${featureLabel(card, group.label) || '新互斥组'} · ${items().length} 项`;
      };
      drawHeading();
      const force = element('input');
      force.type = 'checkbox';
      force.checked = draft.required_groups.includes(group.id);
      force.addEventListener('change', () => {
        draft.required_groups = draft.required_groups.filter((id) => id !== group.id);
        if (force.checked) draft.required_groups.push(group.id);
      });
      const forceLabel = element('label', undefined, 'wardrobe-required');
      forceLabel.append(force, ' 强制选择');
      forceLabel.addEventListener('click', (event) => event.stopPropagation());
      heading.append(groupTitle, forceLabel);
      section.append(heading);
      if (custom) {
        const settings = element('div', undefined, 'wardrobe-controls');
        const label = wardrobeField('input', group.label, '组名，例如腰饰', (value) => {
          group.label = readFeature(label);
          drawHeading();
          for (const control of outfitControls.get(group.id) || []) control.rename();
        });
        const remove = wardrobeButton('删除此组', () => {
          if (!canRemove(items())) return;
          draft.groups = draft.groups.filter((row) => row !== group);
          draft.required_groups = draft.required_groups.filter((id) => id !== group.id);
          draft.items = draft.items.filter((item) => item.group !== group.id);
          for (const row of draft.groups) row.conflicts = row.conflicts.filter((id) => id !== group.id);
          drawGroups();
        });
        setFeatureField(label, card, group.label);
        settings.append(wardrobeLabel('组名', label));
        if (tree) settings.append(tree.tools('group', group.id));
        if (!tree?.saved('group', group.id)) settings.append(remove);
        const conflicts = element('details');
        conflicts.append(element('summary', '与其他组互斥'));
        const checkboxes = element('div', undefined, 'wardrobe-conflicts');
        for (const other of definitions.filter((row) => row !== group)) {
          const checkbox = element('input');
          checkbox.type = 'checkbox';
          checkbox.checked = group.conflicts.includes(other.id) || other.conflicts.includes(group.id);
          const pair = [group.id, other.id].sort().join('/');
          if (!conflictControls.has(pair)) conflictControls.set(pair, []);
          conflictControls.get(pair).push(checkbox);
          checkbox.addEventListener('change', () => {
            group.conflicts = group.conflicts.filter((id) => id !== other.id);
            if (draft.groups.includes(other)) other.conflicts = other.conflicts.filter((id) => id !== group.id);
            if (checkbox.checked) group.conflicts.push(other.id);
            for (const control of conflictControls.get(pair)) control.checked = checkbox.checked;
            drawOutfits();
          });
          const choice = element('label');
          choice.append(checkbox, ' ' + (other.label || '新互斥组'));
          checkboxes.append(choice);
        }
        conflicts.append(checkboxes);
        section.append(settings, conflicts);
      } else if (group.conflicts.length) {
        const description = group.conflicts.map((id) => definitions.find((row) => row.id === id).label).join('、');
        section.append(element('p', `与${description}互斥`, 'hint'));
      }
      const itemRows = new Map();
      const addItem = wardrobeButton('添加条目', () => {
        const item = { id: wardrobeId(), group: group.id, prompt: '' };
        draft.items.push(item);
        syncItems();
        itemRows.get(item.id).querySelector('textarea').focus();
      });
      section.append(addItem);

      function syncItems() {
        updateCounts();
        const groupItems = items();
        drawHeading();
        for (const item of groupItems) {
          let row = itemRows.get(item.id);
          if (!row) {
            row = element('div', undefined, 'wardrobe-item');
            const input = wardrobeField('textarea', item.prompt, '', (value) => {
              item.prompt = readFeature(input);
              for (const control of outfitControls.get(group.id) || []) control.refresh();
            });
            setFeatureField(input, card, item.prompt);
            input.setAttribute('aria-label', (group.label || '自定义组') + '描述');
            row.append(input);
            if (tree) row.append(tree.tools('item', item.id));
            if (!tree?.saved('item', item.id)) row.append(wardrobeButton('删除', () => {
              if (!canRemove([item])) return;
              draft.items = draft.items.filter((entry) => entry !== item);
              drawGroups();
            }));
            if (item.source === 'original') row.append(element('span', '原作 · ' + item.anchor, 'hint original-label'));
            itemRows.set(item.id, row);
            section.insertBefore(row, addItem);
          }
          const field = row.querySelector('textarea');
          if (readFeature(field) !== item.prompt) setFeatureField(field, card, item.prompt);
          if (item.source !== 'original') row.querySelector('.original-label')?.remove();
        }
      }
      wardrobeViews.set(group.id, syncItems);
      syncItems();
      return section;
    }));
    drawOutfits();
  }
  function readDraft(forImport = false) {
    if (newEntryDrafts.size) {
      for (const controls of outfitControls.values()) {
        for (const control of controls) control.commit();
      }
    }
    return {
      ...draft,
      required_groups: [...draft.required_groups].sort(),
      outfits: draft.outfits.filter((outfit) => forImport || outfit.name.trim() || outfit.notes.trim() || outfit.item_ids.length)
        .map((outfit) => ({ ...outfit, name: outfit.name.trim(), notes: outfit.notes.trim() })),
      groups: draft.groups.map((group) => ({ ...group, label: group.label.trim(), conflicts: [...group.conflicts].sort() })),
      items: draft.items.filter((item) => forImport || item.prompt.trim())
        .map((item) => ({ ...item, prompt: item.prompt.trim() })),
    };
  }

  drawGroups();
  return { panel, controls, read: readDraft };
}

function describeLooks(looks, cards, clothing) {
  const lines = Object.entries(looks || {}).map(([key, look]) => {
    const name = cards[key]?.name || key;
    const items = look.items.map((item) => item.prompt + (item.source === 'temporary' ? '（临时）' : ''));
    const method = { ai: 'AI', ai_completed: 'AI + 程序补齐', random: '随机', manual: '手动', fallback: '随机补选' }[look.mode];
    const outfit = look.outfit_name ? `「${look.outfit_name}」` : '';
    return `${name}　${outfit}${items.join(' · ') || '无衣柜条目'}${method ? '（' + method + '）' : ''}`;
  });
  for (const [key, description] of Object.entries(clothing || {})) {
    lines.push(`${cards[key]?.name || key}　${description}`);
  }
  return lines;
}

function plotStatus(item) {
  if (item.status === 'applied') {
    if (item.kind === 'removed') return '已从本幕穿着移除';
    if (item.visible === false) return '已采用 · 不入镜';
    const applied = item.removed.length ? `已替换${item.removed.join('、')}` : '已采用';
    return item.temporary_group ? `${applied} · 本幕临时组「${item.temporary_group.label}」` : applied;
  }
  return { disabled: '已停用', unverified: '原文依据未核实，确认后可勾选采用',
    unmapped: '待选择服装组', conflict: '与另一件剧情穿戴互斥',
    group_conflicts_unknown: '临时服装组的互斥关系待确认，请选择已有服装组',
    wardrobe_conflict: '与本幕服装冲突，自动替换已关闭',
    ungrouped_clothing: '本幕服装是自由文本，请先在「本幕搭配」中按组编辑' }[item.status] || '';
}

function buildPlotEditor(items, status, groups) {
  const panel = element('details', undefined, 'wardrobe-group');
  panel.open = items.some((item) => !['applied', 'disabled'].includes(status.get(item.id)?.status || 'applied'));
  panel.append(element('summary', '本幕剧情道具'));
  const list = element('div', undefined, 'scene-look-options');
  const readers = new Map();
  const groupFields = new Map();
  const add = wardrobeButton('添加剧情道具', () => addRow({ kind: 'worn' }).focus());

  function addRow(item) {
    const row = element('div', undefined, 'wardrobe-group');
    const kind = element('select');
    kind.append(new Option('穿戴（参与服装组互斥）', 'worn'), new Option('手持或离身道具', 'held'),
      new Option('独立配饰（可同时佩戴）', 'independent'), new Option('移除该组穿着', 'removed'));
    kind.value = item.kind;
    const prompt = wardrobeField('textarea', item.prompt || '', '');
    prompt.maxLength = 160;
    const group = element('select');
    const current = status.get(item.id);
    const groupName = current?.temporary_group ? `本幕临时组 · ${current.temporary_group.label}` : '待选择';
    group.append(new Option(groupName, ''), ...groups.map((item) => new Option(item.label, item.id)));
    const resolved = current?.resolved_group || item.group;
    group.value = groups.some((row) => row.id === resolved) ? resolved : '';
    groupFields.set(row, group);
    const groupLabel = wardrobeLabel('服装组', group);
    const showGroup = () => { groupLabel.hidden = !['worn', 'removed'].includes(kind.value); };
    showGroup();
    kind.addEventListener('change', showGroup);
    const enabled = element('input');
    enabled.type = 'checkbox';
    enabled.checked = item.enabled !== false;
    const toggle = element('label');
    toggle.append(enabled, ' 在本幕采用');
    const remove = wardrobeButton('移除此项', () => {
      groupFields.delete(row);
      readers.delete(row);
      row.remove();
      add.disabled = readers.size >= 8;
    });
    row.append(wardrobeLabel('描述', prompt), wardrobeLabel('使用方式', kind), groupLabel, toggle, remove);
    if (item.quote) row.append(element('p', '原文 ' + item.quote, 'hint'));
    if (status.has(item.id)) row.append(element('p', plotStatus(status.get(item.id)), 'hint'));
    list.append(row);
    readers.set(row, () => {
      const output = { kind: kind.value, prompt: prompt.value.trim(), enabled: enabled.checked };
      if (item.id) output.id = item.id;
      if (['worn', 'removed'].includes(kind.value)) {
        output.group = group.value;
        if (!group.value && item.group_label) output.group_label = item.group_label;
      }
      return output;
    });
    add.disabled = readers.size >= 8;
    return prompt;
  }

  items.forEach(addRow);
  const values = () => [...readers.values()].map((read) => read()).filter((row) => row.id || row.prompt);
  const initial = JSON.stringify(values());
  panel.append(list, add);
  function setGroups(next) {
    groups = next;
    for (const field of groupFields.values()) {
      const selected = field.selectedOptions[0];
      const value = field.value;
      field.replaceChildren(field.options[0], ...groups.map(g => new Option(g.label, g.id)));
      if (value && !groups.some(g => g.id === value)) {
        selected.disabled = true;
        selected.textContent = selected.textContent.replace(/（此形态不可用）$/, '') + '（此形态不可用）';
        field.append(selected);
      }
      field.value = value;
    }
  }
  return { panel, setGroups, read: () => {
    const rows = values();
    return JSON.stringify(rows) === initial ? null : rows;
  } };
}

function buildSceneWardrobe(scene, cards, defaults) {
  const panel = element('div', undefined, 'scene-wardrobe');
  const adjustmentReaders = new Map();
  const editors = scene.cast.map((key) => {
    const card = cards[key];
    const closet = card.wardrobe || blankWardrobe();
    const groups = [...defaults, ...closet.groups];
    const original = scene.looks?.[key]?.items || (!closet.enabled && scene.clothing?.[key]?.items) || [];
    const outfits = closet.enabled ? (closet.outfits || []) : [];
    let appliedOutfit = null;
    const options = new Map([...original, ...(closet.enabled ? closet.items : [])].map((item) => [item.id, item]));
    const selected = new Map(original.map((item) => [item.group, item.id]));
    const details = element('details', undefined, 'wardrobe-group');
    details.append(element('summary', card.name + '的本幕搭配'));
    const choices = element('div', undefined, 'scene-look-options');
    const view = element('div', undefined, 'scene-look-options');
    const savedDecisions = new Map(Object.entries(scene.manual_wardrobe_adjustments?.[key] || {}));
    const decisions = new Map(savedDecisions);
    const suggested = scene.wardrobe_status?.[key] || {};
    adjustmentReaders.set(key, () => {
      if (decisions.size === savedDecisions.size && [...decisions].every(([id, state]) =>
        savedDecisions.get(id) === state)) return [];
      const allowed = new Set([...selected.values(), ...(scene.plot_items?.[key] || []).map((item) => item.id)]);
      if (!scene.looks?.[key] && scene.clothing?.[key]?.text) allowed.add('free_text');
      return [[key, Object.fromEntries([...decisions].filter(([id]) => allowed.has(id)))]];
    });
    if (outfits.length) {
      const outfitSelect = element('select');
      outfitSelect.append(new Option('选择套装', ''), ...outfits.map((row) => new Option(row.name, row.id)));
      outfitSelect.addEventListener('change', () => {
        const outfit = outfits.find((row) => row.id === outfitSelect.value);
        if (!outfit) return;
        selected.clear();
        for (const id of outfit.item_ids) selected.set(options.get(id).group, id);
        appliedOutfit = outfit.id;
        outfitSelect.value = '';
        drawChoices();
      });
      details.append(wardrobeLabel('套用整套服装', outfitSelect));
    }
    const groupSelect = element('select');
    groupSelect.append(...groups.map((group) => new Option(group.label, group.id)));
    const input = wardrobeField('textarea', '', '');
    const temporary = new Map();
    const add = wardrobeButton('加到本幕', () => {
      const prompt = input.value.trim();
      if (!prompt) { input.focus(); return; }
      const group = groupSelect.value;
      const id = wardrobeId();
      options.set(id, { id, group, prompt });
      temporary.set(id, { group, prompt });
      selected.set(group, id);
      appliedOutfit = null;
      input.value = '';
      drawChoices();
    });
    const controls = element('div', undefined, 'wardrobe-controls');
    controls.append(wardrobeLabel('临时条目所在组', groupSelect), wardrobeLabel('条目描述', input), add);
    details.append(choices, controls, view);
    panel.append(details);

    function drawChoices() {
      choices.replaceChildren(...groups.flatMap((group) => {
        const items = [...options.values()].filter((item) => item.group === group.id);
        if (!items.length) return [];
        const select = element('select');
        select.append(new Option('留空', ''), ...items.map((item) => new Option(item.prompt, item.id)));
        select.value = selected.get(group.id) || '';
        select.addEventListener('change', () => {
          appliedOutfit = null;
          if (select.value) selected.set(group.id, select.value);
          else selected.delete(group.id);
          drawDecisions();
        });
        return [wardrobeLabel(group.label, select)];
      }));
      drawDecisions();
    }
    function drawDecisions() {
      const base = [...selected.values()].map((id) => options.get(id)).filter((item) =>
        item && !temporary.has(item.id));
      const plot = (scene.plot_items?.[key] || []).filter((item) => item.kind !== 'removed' && item.enabled !== false);
      const text = !scene.looks?.[key] && scene.clothing?.[key]?.text;
      const items = [...base, ...plot, ...(text ? [{id: 'free_text', prompt: text}] : [])];
      view.replaceChildren();
      if (items.length) view.append(element('strong', '本幕单品状态'));
      for (const item of items) {
        const select = element('select');
        const suggestion = suggested[item.id];
        const states = { out_of_frame: '不入镜', not_worn: '本幕不穿', uncertain: '待确认，保留搭配' };
        const automatic = suggestion ? '采用模型判断 · ' + states[suggestion.state] : '沿用本幕搭配';
        select.append(new Option(automatic, ''), new Option('入镜', 'visible'), new Option('保留但不入镜', 'out_of_frame'));
        if (item.id !== 'free_text' && item.kind !== 'held') select.append(new Option('本幕不穿', 'not_worn'));
        select.value = decisions.get(item.id) || '';
        select.addEventListener('change', () => {
          if (select.value) decisions.set(item.id, select.value);
          else decisions.delete(item.id);
        });
        view.append(wardrobeLabel(item.prompt, select));
        if (suggestion?.reason) view.append(element('p', suggestion.reason, 'hint'));
      }
    }
    drawChoices();
    return () => {
      if (appliedOutfit) return [[key, { outfit_id: appliedOutfit }]];
      const ids = [...selected.values()];
      if (ids.length === original.length && original.every((item) => ids.includes(item.id))) return [];
      return [[key, ids.map((id) => temporary.get(id) || { id })]];
    };
  });
  return { panel, read: () => Object.fromEntries(editors.flatMap((read) => read())),
    readAdjustments: () => Object.fromEntries([...adjustmentReaders.values()].flatMap((read) => read())) };
}
