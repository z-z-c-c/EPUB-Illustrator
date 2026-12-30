'use strict';

function formPath(forms, id, stop) {
  const path = [];
  while (id) {
    path.push(forms[id].name);
    if (id === stop) break;
    id = forms[id].parent_id;
  }
  return path.reverse().join(' › ');
}

function formHue(id) {
  let hash = 17;
  for (const c of id) hash = (hash * 31 + c.codePointAt(0)) % 360;
  return (hash * 137) % 360;
}

function treeDialog(title) {
  const dialog = element('dialog', undefined, 'panel tree-dialog');
  dialog.setAttribute('aria-label', title);
  dialog.append(element('h2', title));
  dialog.addEventListener('close', () => dialog.remove());
  document.body.append(dialog);
  return dialog;
}

function treeInput(title, initial, save, cancel = () => {}) {
  const dialog = treeDialog(title);
  const form = element('form');
  const field = element('input');
  Object.assign(field, {type: 'text', value: initial, required: true});
  field.setAttribute('aria-label', title);
  const buttons = element('div', undefined, 'card-actions');
  const submit = element('button', '确认', 'primary');
  buttons.append(wardrobeButton('取消', () => dialog.close()), submit);
  form.append(field, buttons);
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (!field.value.trim()) return field.focus();
    dialog.close('ok');
    save(field.value.trim());
  });
  dialog.addEventListener('close', () => { if (dialog.returnValue !== 'ok') cancel(); });
  dialog.append(form);
  dialog.showModal();
  field.select();
}

function treePlanDialog(plan, restore, submit) {
  const dialog = treeDialog(restore ? '恢复原始形态树' : '删除形态');
  const notes = element('ul');
  for (const note of plan.notes) notes.append(element('li', note));
  if (plan.notes.length) dialog.append(notes);
  const rows = plan.rows.filter(row => row.assign);
  const count = new Set(rows.map(row => row.scene)).size;
  dialog.append(element('strong', count + ' 幕 · ' + rows.length + ' 个出镜位置'),
    element('p', restore ? '还原初次分析时的形态和绑定。保留后补的幕、候选图、选图和导出。'
      : '只分配被删除的形态。已手动指定其他形态的位置仅更新原绑定。', 'hint'));
  const controls = element('div', undefined, 'card-actions');
  const list = element('div', undefined, 'tree-assignments');
  const feedback = element('p', '', 'hint');
  const actions = element('div', undefined, 'card-actions');
  const targets = rows.map(row => row.target);
  const confirm = wardrobeButton(restore ? '确认恢复' : '确认删除', async () => {
    const assignments = rows.map((row, i) => [row.scene, row.slot, targets[i]]);
    confirm.disabled = true;
    try {
      await submit(assignments);
      dialog.close();
    } catch (error) {
      feedback.textContent = error.message;
      confirm.disabled = false;
    }
  });
  confirm.classList.add('primary');
  const mode = element('select');
  mode.setAttribute('aria-label', '分配方式');
  for (const [id, name] of [['all', '统一分配'], ['chapter', '按章节'], ['interval', '按原时间区间'], ['each', '逐幕分配']]) {
    mode.append(new Option(name, id));
  }
  function summary() {
    const pending = targets.filter(t => !t).length;
    confirm.disabled = pending > 0 || (!rows.length && !plan.notes.length);
    const invalid = plan.rows.filter(row => row.invalid).length;
    feedback.textContent = [pending ? '还有 ' + pending + ' 个位置待分配' : '',
      invalid ? invalid + ' 个位置的搭配将失效' : ''].filter(Boolean).join(' · ');
  }
  function draw() {
    list.replaceChildren();
    const groups = new Map();
    rows.forEach((row, i) => {
      const id = {all: 'all', chapter: row.chapter, interval: row.interval, each: i}[mode.value];
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(i);
    });
    for (const [id, indexes] of groups) {
      const first = rows[indexes[0]];
      const item = element('div', undefined, 'tree-assignment');
      const details = element('details');
      const label = {all: '全部出场', chapter: '第 ' + id + ' 章',
        interval: first.interval_label || '其他出场',
        each: '第 ' + first.chapter + ' 章 · ' + first.title + ' · ' + first.slot}[mode.value];
      details.append(element('summary', label + (indexes.length > 1 ? '（' + indexes.length + ' 个位置）' : '')));
      for (const i of indexes) {
        const row = rows[i];
        details.append(element('p', [row.anchor, row.title, row.slot, row.source,
          row.hidden ? '仅原绑定' : '', row.active ? '' : '已停用', row.invalid ? '搭配失效' : ''].filter(Boolean).join(' · ')));
      }
      const select = element('select');
      select.setAttribute('aria-label', label + '的去向');
      select.append(new Option('请选择形态', ''));
      for (const key of Object.keys(plan.choices)) select.append(new Option(formPath(plan.choices, key), key));
      const choices = new Set(indexes.map(i => targets[i]));
      if (choices.size > 1) select.options[0].text = '保留各自分配';
      select.value = choices.size === 1 ? targets[indexes[0]] || '' : '';
      select.disabled = restore;
      select.onchange = () => {
        for (const i of indexes) targets[i] = select.value;
        summary();
      };
      item.append(details, select);
      list.append(item);
    }
    summary();
  }
  mode.onchange = draw;
  if (restore) mode.value = 'each';
  else if (rows.length) controls.append(wardrobeLabel('分配方式 ', mode));
  actions.append(wardrobeButton('取消', () => dialog.close()), confirm);
  dialog.append(controls, list, feedback, actions);
  draw();
  dialog.showModal();
}

function drawTreeCardEditor(key, card, allowRedraw) {
  const projectId = project.id;
  const paused = editingCards && project.can_edit_paused_cards;
  const apiKey = () => $(paused ? 'resume-key' : 'card-key');
  const editor = element('article', undefined, 'card-editor panel tree-editor');
  editor.dataset.cardId = key;
  const identity = element('div', undefined, 'tree-identity');
  const title = element('div');
  title.append(element('h3', characterLabel(card)));
  if (card.aliases?.length) title.append(element('p', card.aliases.join('、'), 'hint'));
  identity.append(title, drawCardIdentity(card));
  const tag = identity.querySelector('[data-character-tag]');
  const status = element('p', '', 'error');
  status.setAttribute('role', 'alert');
  const toolbar = element('div', undefined, 'tree-tools card-actions');
  const area = element('div', undefined, 'tree-area');
  const sidebar = element('nav', undefined, 'tree-list');
  sidebar.setAttribute('aria-label', characterLabel(card) + '的形态');
  const content = element('div', undefined, 'tree-content');
  const extra = element('div', undefined, 'card-shared-fields');
  area.append(sidebar, content);
  editor.append(identity, toolbar, status, area, extra);
  if (allowRedraw) appendCardRedraw(editor);
  let view = card.tree_view;
  let selected = view.tree.default_form_id;
  let clothing, initialCloset, pickerOpen = false;
  let pending = Promise.resolve();
  let busy = 0;
  const forms = () => view.tree.forms;
  const current = () => forms()[selected];
  const request = op => http(route(projectId, 'tree-editor'), {
    character: key, stamp: view.stamp, draft: view.draft, op,
  });
  const closetChange = () => {
    if (!clothing) return null;
    const value = clothing.read();
    return JSON.stringify(value) !== initialCloset ? {id: selected, value} : null;
  };
  function enqueue(task) {
    busy++;
    const next = pending.then(async () => {
      status.textContent = '';
      await task();
    });
    pending = next.catch(error => {
      status.textContent = error.message;
    }).finally(() => { busy--; });
    return next;
  }
  async function flushCloset() {
    const closet = closetChange();
    if (closet) {
      view = await request({action: 'wardrobe', ...closet});
      initialCloset = JSON.stringify(closet.value);
    }
  }
  function select(id, focus = false) {
    selected = id;
    draw();
    if (focus) sidebar.querySelector('[aria-current="true"]')?.focus();
  }
  function go(id) {
    enqueue(async () => {
      await flushCloset();
      select(id, true);
    });
  }
  function run(op, focus, text = false) {
    return enqueue(async () => {
      await flushCloset();
      view = await request(op);
      if (text) {
        // Keep the next focused field and any text already typed into it.
        updatePreview();
        updateUndo();
      } else select(focus || view.focus);
    });
  }
  function preview(action) {
    enqueue(async () => {
      await flushCloset();
      updateUndo();
      const op = {action, id: selected};
      const plan = await request({...op, preview: true});
      treePlanDialog(plan, action === 'restore', async assignments => {
        const command = {...op, assignments};
        if (action === 'delete') {
          const finalPlan = await request({...command, preview: true});
          const invalid = finalPlan.rows.filter(row => row.invalid);
          if (invalid.length && !window.confirm('以下出镜搭配将失效，是否继续？\n' +
            invalid.map(r => r.title + ' · ' + r.slot).join('\n'))) throw new Error('可以重新选择分配去向。');
        }
        await run(command);
      });
    });
  }
  editor.waitForTree = async () => {
    await pending;
    if (status.textContent) throw new Error(status.textContent);
  };
  editor.readChanges = () => {
    if (busy) throw new Error('正在更新形态树，请稍后再试。');
    const changes = {};
    if (view.draft) changes.draft = view.draft;
    if (tag.value.trim() !== savedCard(card).tag) changes.tag = tag.value.trim();
    const closet = closetChange();
    if (closet) changes.closet = closet;
    if (Object.keys(changes).length) changes.stamp = view.stamp;
    return changes;
  };
  editor.readAppearance = () => {
    const p = current().resolved;
    const colors = {};
    for (const field of ['hair_color', 'eye_color', 'skin_color']) {
      colors[field] = p.fields[field]?.value || 'not applicable';
    }
    const traits = Object.values(p.shared_traits).filter(t => t.mode === 'set').map(t => t.value);
    return {tag: tag.value.trim(), colors, body_form: p.fields.body_form?.value || '',
      traits: traits.concat(p.private_traits.map(t => t.text)), form_kind: p.form_kind, clothing_policy: p.clothing_policy};
  };
  editor.readWardrobe = () => current().effective_wardrobe;
  editor.readSubjectKind = () => current().resolved.subject_kind;
  const output = element('pre');
  function updatePreview() {
    const p = editor.readAppearance();
    output.textContent = [p.tag, p.body_form, ...Object.values(p.colors).filter(v => !colorNotApplicable(v)),
      ...p.traits].filter(Boolean).join(', ') || '还没有填写外貌';
  }
  tag.oninput = updatePreview;
  const undo = wardrobeButton('撤销', () => run({action: 'undo'}));
  function updateUndo() {
    undo.disabled = !view.undo;
    undo.textContent = '撤销 (' + view.undo + '/2)';
  }
  function sourceMark(source, section, trait) {
    const own = source === selected;
    const mark = element('span', undefined, 'tree-source');
    const origin = forms()[source];
    const button = wardrobeButton((own ? '本形态 · ' : '来自 ') + origin.name, () => go(source));
    button.style.setProperty('--tone', formHue(source));
    const [count, scenes, rendered] = origin.impact[section][trait];
    const tip = element('span', formPath(forms(), selected, source) + '\n影响 ' + count +
      ' 个形态 · ' + scenes + ' 幕 · 已出图 ' + rendered + ' 幕', 'tree-tooltip');
    tip.id = 'source-' + wardrobeId();
    tip.setAttribute('role', 'tooltip');
    button.setAttribute('aria-describedby', tip.id);
    mark.append(button, tip);
    return mark;
  }
  function traitRow(section, trait, label, entry) {
    const fid = selected, node = current();
    const privateOnly = section === 'private_traits';
    const source = privateOnly ? fid : entry?.source;
    const local = source === fid;
    const value = privateOnly ? entry.text : entry?.value || '';
    const row = element('div', undefined, 'tree-property');
    const input = element('textarea');
    const base = !privateOnly && node.parent_id && forms()[node.parent_id].resolved[section][trait];
    const na = entry?.mode === 'na';
    let original = base?.value || '';
    for (let p = node.parent_id; na && p && !original; p = forms()[p].parent_id) {
      original = forms()[p].resolved[section][trait]?.value || '';
    }
    Object.assign(input, {value, rows: 1, disabled: na, spellcheck: false,
      placeholder: na ? '不适用' + (original ? ' · ' + original : '') : '输入' + label});
    input.setAttribute('aria-label', label);
    const edit = {action: 'edit', id: fid, section, trait};
    let lastValue = value;
    input.onchange = input.onblur = () => {
      const next = input.value.trim();
      if (next === lastValue) return;
      if (!next) {
        input.value = lastValue;
        notice('清空特征请使用删除、继承或不适用。', true);
        return;
      }
      lastValue = next;
      run({...edit, mode: source ? 'source' : 'set', value: next}, fid, !!source);
    };
    const tools = element('div', undefined, 'tree-property-tools');
    if (!privateOnly) {
      const mode = element('select');
      mode.setAttribute('aria-label', label + '状态');
      if (node.parent_id && (section === 'fields' || base)) {
        mode.append(new Option(base?.mode === 'na' ? '继承不适用' : '继承', 'inherit'));
      }
      mode.append(new Option(base ? '重构' : '自有', 'set'), new Option('不适用', 'na'));
      mode.value = local ? entry.mode : node.parent_id ? 'inherit' : 'set';
      mode.onchange = () => {
        const choice = mode.value;
        mode.value = local ? entry.mode : node.parent_id ? 'inherit' : 'set';
        if (choice === 'set' && !value) {
          treeInput('重新定义' + label, original, next => run({...edit, mode: 'set', value: next}));
        } else run({...edit, mode: choice});
      };
      tools.append(mode);
    }
    if (section !== 'fields' && local) {
      if (!na) tools.append(wardrobeButton(privateOnly ? '转共享' : '转私有',
        () => run({action: 'convert', id: fid, trait, private: !privateOnly})));
      if (privateOnly || !base) tools.append(wardrobeButton('删除', () => {
        if (privateOnly || window.confirm('从来源删除该共享特征？仍在继承它的形态也会同步移除。')) {
          run({action: 'remove', id: fid, trait});
        }
      }));
    }
    row.append(element('span', label, 'tree-field-label'), input, tools,
      source ? sourceMark(source, section, trait) : element('span', '未定义', 'hint'));
    return row;
  }
  function drawList() {
    const children = new Map();
    for (const [id, node] of Object.entries(forms())) {
      const parent = node.parent_id || null;
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(id);
    }
    sidebar.replaceChildren();
    const stack = children.get(null).map(id => [id, 0]).reverse();
    function append(id, label, depth, group) {
      const node = forms()[id];
      const button = wardrobeButton('', () => go(id));
      button.className = 'tree-node';
      button.style.setProperty('--depth', Math.min(7, depth));
      button.style.setProperty('--tone', formHue(id));
      button.title = formPath(forms(), id);
      if (!group && selected === id) button.setAttribute('aria-current', 'true');
      button.append(element('span', label), element('small', group ? '' : node.scene_count + ' 幕'));
      sidebar.append(button);
    }
    while (stack.length) {
      const [id, depth] = stack.pop();
      const branch = children.get(id);
      const node = forms()[id];
      append(id, node.name + (id === view.tree.default_form_id ? ' · 默认' : ''), depth, !!branch);
      if (branch) {
        append(id, '基础形态', depth + 1, false);
        for (const child of branch.slice().reverse()) stack.push([child, depth + 1]);
      }
    }
  }
  function positions() {
    const details = element('details');
    details.append(element('summary', '调整出镜形态 · ' + view.positions.length + ' 个位置'));
    details.open = pickerOpen;
    function populate() {
      if (!details.open || details.childElementCount > 1) return;
      for (const row of view.positions) {
        const select = element('select');
        const options = Object.keys(forms()).map(fid => new Option(formPath(forms(), fid), fid));
        select.append(...options);
        if (row.manual) select.append(new Option('恢复原绑定', ''));
        select.value = row.form;
        select.onchange = () => run({action: 'assign', id: select.value, slot: row.slot, scene: row.scene}, selected);
        const label = wardrobeLabel('第 ' + row.chapter + ' 章 · ' + row.title + ' · ' + row.slot, select);
        label.className = 'tree-assignment';
        details.append(label);
      }
    }
    details.ontoggle = () => { pickerOpen = details.open; populate(); };
    populate();
    return details;
  }
  function draw() {
    const node = current(), fid = selected, profile = node.resolved;
    const total = Object.keys(forms()).length;
    const add = (title, action, id, initial = '') =>
      wardrobeButton(title, () => treeInput(title, initial, name => run({action, id, name})));
    updateUndo();
    toolbar.replaceChildren(element('strong', '形态树 · ' + total),
      add('新增根形态', 'add', null), undo, wardrobeButton('恢复原始形态树', () => preview('restore')),
      element('span', '撤销仅限本次编辑，保存角色卡后清空', 'hint'));
    drawList();
    const header = element('div', undefined, 'card-actions tree-head');
    const remove = wardrobeButton('删除形态', () => preview('delete'));
    remove.disabled = total === 1;
    header.append(element('h3', node.name), add('重命名', 'rename', fid, node.name),
      add('新增子形态', 'add', fid), add('复制为独立根形态', 'copy', fid, node.name + ' 副本'), remove);
    content.replaceChildren(element('p', formPath(forms(), fid) + ' · ' + node.scene_count + ' 幕', 'eyebrow'), header);
    if (node.body_reference) content.append(element('p', '借身快照 · ' +
      node.body_reference.character_id + ' / ' + node.body_reference.form_id, 'hint'));
    const policies = element('div', undefined, 'field-row form-group-identity');
    const kind = element('select');
    kind.append(new Option('未判定', 'unknown'), new Option('人形生物', 'humanoid'), new Option('非人形生物', 'nonhumanoid'));
    for (const [field, label, control] of [['subject_kind', '出镜主体', subjectKindSelect(profile.subject_kind)],
      ['form_kind', '整体分类', kind], ['clothing_policy', '服装策略', clothingPolicySelect(profile.clothing_policy)]]) {
      control.value = profile[field];
      control.onchange = () => run({action: 'policy', id: fid, field, value: control.value});
      policies.append(wardrobeLabel(label, control));
    }
    content.append(policies, element('p', '直接编辑继承值会同步修改来源。只改当前分支请选择重构。悬停或聚焦来源可查看影响范围。', 'hint'));
    for (const [field, label] of [['hair_color', '发色'], ['eye_color', '瞳色'], ['skin_color', '肤色'], ['body_form', '体态']]) {
      content.append(traitRow('fields', field, label, profile.fields[field]));
    }
    for (const [trait, entry] of Object.entries(profile.shared_traits)) {
      content.append(traitRow('shared_traits', trait, '共享', entry));
    }
    for (const entry of profile.private_traits) content.append(traitRow('private_traits', entry.id, '私有', entry));
    const tools = element('div', undefined, 'card-actions');
    for (const [label, local] of [['添加共享特征', false], ['添加私有特征', true]]) {
      tools.append(wardrobeButton(label, () => treeInput(label, '', value => run({action: 'trait', id: fid, private: local, value}))));
    }
    tools.append(wardrobeButton('预览角色', () => enqueue(async () => {
      await flushCloset();
      openCharacterPreview(projectId, key, card, editor, apiKey, paused);
    })));
    updatePreview();
    content.append(tools, output);
    const {enabled_here, ...local} = node.wardrobe || {};
    clothing = attachCardWardrobe(key, {...card, original_clothes: node.original_clothes || [],
      wardrobe: {...blankWardrobe(), ...local, enabled: !!enabled_here}}, editor.readAppearance, apiKey, paused);
    initialCloset = JSON.stringify(clothing.read());
    extra.replaceChildren();
    if (view.positions.length && total > 1) extra.append(positions());
    if (node.parent_id) extra.append(element('p', '这里编辑本形态自有衣柜，继承的衣物请在来源形态编辑。', 'hint'));
    extra.append(clothing.panel);
  }
  draw();
  return editor;
}
