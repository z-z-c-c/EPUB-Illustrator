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

function treeAppearance(node, tag) {
  const p = node.resolved;
  const colors = {};
  for (const field of ['hair_color', 'eye_color', 'skin_color']) {
    colors[field] = p.fields[field]?.value || 'not applicable';
  }
  const traits = Object.values(p.shared_traits).filter(t => t.mode === 'set').map(t => t.value);
  return {tag, colors, body_form: p.fields.body_form?.value || '',
    traits: traits.concat(p.private_traits.map(t => t.text)), form_kind: p.form_kind, clothing_policy: p.clothing_policy};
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
  for (const [id, name] of [['all', '统一分配'], ['chapter', '按章节'], ['each', '逐幕分配']]) {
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
      const id = {all: 'all', chapter: row.chapter, each: i}[mode.value];
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(i);
    });
    for (const [id, indexes] of groups) {
      const first = rows[indexes[0]];
      const item = element('div', undefined, 'tree-assignment');
      const details = element('details');
      const label = {all: '全部出场', chapter: '第 ' + id + ' 章',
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
  async function closetUpdate(op) {
    if (op.action === 'deny') {
      view = await request(op);
      updateUndo();
      return true;
    }
    const plan = await request({...op, preview: true});
    if (!plan.changed) {
      if (op.action === 'collect') notice('已开启衣柜的形态均已整理。');
      if (op.action === 'copy_closet') notice('目标衣柜已有这些服装。');
      if (op.action === 'clear_local') notice('本形态没有自有散件或套装。');
      return;
    }
    const messages = [];
    if (plan.affected.length) messages.push('影响形态　' + plan.affected.join('、'));
    if (plan.outfits.length) messages.push('不再可用的套装　' + plan.outfits.join('、'));
    if (plan.invalid.length) messages.push('保存后需要重新选衣　' + plan.invalid.join('、'));
    if (op.action === 'delete_resource') messages.unshift('从来源删除此项，同时移除依赖它的套装和引用。');
    if (op.action === 'clear_local') messages.unshift('清空「' + forms()[op.id].name +
      '」自有的全部散件和套装，保留继承的衣物。后代中引用这些散件的套装也会删除。');
    if (op.action === 'copy_closet') messages.unshift('将可用衣物和套装复制到「' + forms()[op.id].name + '」，保留原有内容。');
    if (op.action === 'collect') messages.unshift('仅为主动开启或继承开启衣柜的形态恢复各自的原作服装，保留自建衣物。');
    if ((plan.invalid.length || plan.outfits.length || ['delete_resource', 'clear_local', 'copy_closet', 'collect'].includes(op.action))
        && !window.confirm(messages.join('\n') + '\n继续操作？')) return false;
    view = await request(op);
    updateUndo();
    return true;
  }
  async function flushCloset() {
    const closet = closetChange();
    if (closet) {
      if (await closetUpdate({action: 'wardrobe', ...closet}) === false) throw new Error('已取消衣柜改动，请检查当前草稿。');
      initialCloset = JSON.stringify(closet.value);
    }
  }
  function changeCloset(op) {
    enqueue(async () => {
      await flushCloset();
      await closetUpdate({id: selected, ...op});
      const refocus = extra.querySelector('.closet-activation input:focus');
      draw();
      if (refocus) extra.querySelector('.closet-activation input:checked')?.focus({preventScroll: true});
    });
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
    if (closetChange()) {
      status.textContent = '';
      await flushCloset();
    }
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
  editor.readAppearance = () => treeAppearance(current(), tag.value.trim());
  editor.readWardrobe = () => current().effective_wardrobe;
  editor.readSubjectKind = () => current().resolved.subject_kind;
  const output = element('pre');
  function updatePreview() {
    const p = editor.readAppearance();
    showAppearancePrompt(output, card, p);
  }
  editor.refreshPrompt = updatePreview;
  tag.oninput = updatePreview;
  const undo = wardrobeButton('撤销', () => {
    if (closetChange()) draw();
    else run({action: 'undo'});
  });
  function updateUndo() {
    undo.disabled = !view.undo && !closetChange();
    undo.textContent = '撤销 (' + view.undo + '/2)';
  }
  function sourceMark(source, section, trait) {
    const own = source === selected;
    const mark = element('span', undefined, 'tree-source');
    const origin = forms()[source];
    const donor = origin.body_source;
    const label = donor ? '来自 ' + donor.character + ' / ' + donor.form
      : (own ? '本形态 · ' : '来自 ') + origin.name;
    const button = wardrobeButton(label, () => go(source));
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
    row.dataset.section = section;
    const input = element('textarea');
    const base = !privateOnly && node.parent_id && forms()[node.parent_id].resolved[section][trait];
    const ownShared = section === 'shared_traits' && local && !base;
    const na = entry?.mode === 'na';
    let original = base?.value || '';
    for (let p = node.parent_id; na && p && !original; p = forms()[p].parent_id) {
      original = forms()[p].resolved[section][trait]?.value || '';
    }
    Object.assign(input, {value, rows: 1, disabled: na, spellcheck: false,
      placeholder: na ? '不适用' + (original ? ' · ' + original : '') : '输入' + label});
    input.setAttribute('aria-label', label);
    const edit = {action: 'edit', id: fid, section, trait};
    setFeatureField(input, card, value);
    let lastValue = value;
    input.onchange = input.onblur = () => {
      const next = readFeature(input);
      if (next === lastValue) return;
      if (!next) {
        setFeatureField(input, card, lastValue);
        notice(ownShared || privateOnly ? '移除此特征请使用删除。' : '清空特征请使用继承或不适用。', true);
        return;
      }
      lastValue = next;
      run({...edit, mode: source ? 'source' : 'set', value: next}, fid, !!source);
    };
    const tools = element('div', undefined, 'tree-property-tools');
    if (ownShared && na) {
      // Older cards may still have a local trait marked as inapplicable.
      tools.append(wardrobeButton('重新定义', () =>
        treeInput('重新定义共享特征', '', next => run({...edit, mode: 'set', value: next}))));
    } else if (!privateOnly && !ownShared) {
      const mode = element('select');
      mode.setAttribute('aria-label', label + '状态');
      if (node.parent_id && (section === 'fields' || base)) {
        mode.append(new Option(base?.mode === 'na' ? '继承不适用' : '继承', 'inherit'));
      }
      mode.append(new Option(node.body_source ? '引用' : base ? '重构' : '自有', 'set'), new Option('不适用', 'na'));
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
    function append(id, label, depth, group, hue) {
      const node = forms()[id];
      const button = wardrobeButton('', () => go(id));
      button.className = 'tree-node';
      button.style.setProperty('--depth', Math.min(7, depth));
      button.style.setProperty('--node-color', `hsl(${hue} 45% 38%)`);
      button.title = formPath(forms(), id);
      if (!group && selected === id) button.setAttribute('aria-current', 'true');
      button.append(element('span', label), element('small', group ? '' : node.scene_count + ' 幕'));
      sidebar.append(button);
    }
    while (stack.length) {
      const [id, depth] = stack.pop();
      const branch = children.get(id);
      const node = forms()[id];
      const colorDepth = branch ? depth : Math.max(0, depth - 1);
      const hue = (162 + colorDepth * 137) % 360;
      append(id, node.name + (id === view.tree.default_form_id ? ' · 默认' : ''), depth, !!branch, hue);
      if (branch) {
        append(id, '基础形态', depth + 1, false, hue);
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
        if (row.manual) select.append(new Option('恢复原绑定 · ' + formPath(forms(), row.base), ''));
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
      add('新增根形态', 'add', null), undo, wardrobeButton('恢复原始形态树', () => preview('restore')));
    drawList();
    const header = element('div', undefined, 'card-actions tree-head');
    const remove = wardrobeButton('删除形态', () => preview('delete'));
    remove.disabled = total === 1;
    header.append(element('h3', node.name), add('重命名', 'rename', fid, node.name),
      add('新增子形态', 'add', fid), add('复制为独立根形态', 'copy', fid, node.name + ' 副本'), remove);
    content.replaceChildren(element('p', formPath(forms(), fid) + ' · ' + node.scene_count + ' 幕', 'eyebrow'), header);
    if (node.body_source) content.append(element('p', '外貌来源 · ' +
      node.body_source.character + ' / ' + node.body_source.form +
      '。在这里修改外貌，保存后会同步到来源形态和其他引用方。', 'hint'));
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
    const closetEditor = treeClosetControls(forms(), fid, go, changeCloset);
    clothing = attachCardWardrobe(key, {...card, treeCloset: closetEditor, wardrobe: node.effective_wardrobe},
      editor.readAppearance, apiKey, paused);
    initialCloset = JSON.stringify(clothing.read());
    clothing.panel.addEventListener('input', () => { undo.disabled = false; });
    extra.replaceChildren();
    if (view.positions.length && total > 1) extra.append(positions());
    extra.append(closetEditor.panel);
    if (node.effective_wardrobe.enabled) extra.append(clothing.panel);
    updateUndo();
  }
  draw();
  return editor;
}

function treeClosetControls(forms, fid, go, change) {
  const node = forms[fid], local = node.wardrobe || {};
  const {owners, enabled_by: enabled, settings, unavailable_required: missing} = node.wardrobe_info;
  const panel = element('section', undefined, 'tree-closet');
  const ancestors = [];
  for (let id = node.parent_id; id; id = forms[id].parent_id) ancestors.push(id);
  ancestors.reverse();
  const line = () => element('div', undefined, 'tree-closet-line');
  function controlRow(label, ...controls) {
    const row = element('div', undefined, 'closet-control');
    const actions = line();
    actions.append(...controls);
    row.append(element('strong', label), actions);
    panel.append(row);
  }
  function badge(id) {
    const button = wardrobeButton((id === fid ? '本形态 · ' : '来自 ') + forms[id].name, () => go(id));
    button.className = 'closet-origin';
    button.style.setProperty('--tone', formHue(id));
    button.title = formPath(forms, id);
    return button;
  }
  const setting = (field, value) => change({action: 'closet_setting', field, value});
  const rules = local.deny || [];
  const rule = (field, trait, value) => change({action: 'deny', field, trait, value});
  const saved = (kind, id) => Object.hasOwn(owners[kind], id);
  const remove = (field, trait) => change({action: 'delete_resource', field, trait});
  function tools(kind, id) {
    const row = line();
    const owner = owners[kind][id] || fid;
    row.append(badge(owner));
    if (owner !== fid) {
      row.append(wardrobeButton(kind === 'outfit' ? '仅否决套装' : '本形态否决', () => rule(kind, id, true)));
      if (kind === 'outfit') row.append(wardrobeButton('否决套装及散件', () => rule('outfit_items', id, true)));
    }
    if (saved(kind, id)) row.append(wardrobeButton('从来源删除', () => remove(kind, id)));
    return row;
  }
  const closet = node.effective_wardrobe;
  const head = line();
  head.classList.add('closet-head');
  const active = element('div', undefined, 'closet-activation');
  active.setAttribute('role', 'radiogroup');
  active.setAttribute('aria-label', '自定义衣柜开启方式');
  const activation = local.disabled_here ? 'deny' : local.enabled_here ? 'on' : 'inherit';
  const groupName = 'closet-activation-' + wardrobeId();
  for (const [value, text] of [['on', '开启'], ['inherit', '继承'], ['deny', '否决开启']]) {
    const option = element('label');
    const radio = element('input');
    Object.assign(radio, {type: 'radio', name: groupName, value, checked: value === activation});
    radio.onchange = () => {
      // Keep the confirmed choice if saving the pending wardrobe draft fails.
      active.querySelector('input[value="' + activation + '"]').checked = true;
      setting('activation', value);
    };
    option.append(radio, element('span', text));
    active.append(option);
  }
  const state = element('span', closet.enabled ? '已开启' : '未开启', 'closet-state');
  state.classList.toggle('is-enabled', closet.enabled);
  head.append(element('h3', '自定义衣柜'), active, state);
  if (activation === 'inherit' && enabled.length) head.append(badge(enabled.at(-1)));
  const collect = wardrobeButton('整理原作服装', () => change({action: 'collect'}));
  collect.disabled = !Object.values(forms).some(form => form.effective_wardrobe.enabled && form.original_clothes?.length);
  collect.title = '仅整理本角色已开启衣柜的形态（含继承开启）';
  head.append(collect);
  panel.append(head);
  if (ancestors.length) {
    const owner = settings.required_groups;
    controlRow('强制选择', owner ? badge(owner) : element('span', '默认', 'hint'),
      owner === fid
        ? wardrobeButton('恢复继承', () => setting('required_groups', 'inherit'))
        : wardrobeButton('独立设置', () => setting('required_groups', 'local')));
  }
  const others = Object.keys(forms).filter(id => id !== fid);
  if (others.length) {
    const target = element('select');
    target.setAttribute('aria-label', '复制衣柜的其他形态');
    for (const id of others) target.append(new Option(formPath(forms, id), id));
    controlRow('复制衣柜', target,
      wardrobeButton('所选形态 → 本形态', () => change({action: 'copy_closet', value: target.value})),
      wardrobeButton('本形态 → 所选形态', () => change({action: 'copy_closet', id: target.value, value: fid})));
  }
  if (ancestors.length) {
    const origin = element('select');
    origin.setAttribute('aria-label', '否决衣柜来源');
    for (const id of ancestors) {
      if (!rules.some(r => r.kind === 'source' && r.id === id)) origin.append(new Option(formPath(forms, id), id));
    }
    if (origin.options.length) {
      controlRow('否决来源', origin, wardrobeButton('否决此来源全部服装', () => rule('source', origin.value, true)));
    }
  }
  const labels = {source: '来源', group: '服装组', item: '散件', outfit: '仅套装', outfit_items: '套装及散件'};
  for (const {kind, id} of rules) {
    const row = line();
    const type = kind === 'outfit_items' ? 'outfit' : kind;
    const owner = type === 'source' ? id : owners[type][id];
    const resource = type === 'source' ? forms[id] : forms[owner].wardrobe[type + 's'].find(r => r.id === id);
    row.append(element('span', '已否决 · ' + labels[kind] + ' · ' +
      (resource.name || resource.label || resource.prompt)), badge(owner),
      wardrobeButton('解除否决', () => rule(kind, id, false)));
    panel.append(row);
  }
  if (missing.length) panel.append(element('p', '有 ' + missing.length + ' 个设为「强制选择」的服装组被否决，本形态暂不使用。', 'hint'));
  if (closet.enabled && closet.mode === 'ai_outfit' && !closet.outfits.length) {
    panel.append(element('p', '没有可选套装。请解除否决、添加套装或修改选衣方式后再保存。', 'error'));
  }
  const summary = element('span', '', 'closet-summary');
  if (closet.enabled) head.append(summary);
  const clearLocal = wardrobeButton('清空本形态衣物', () => change({action: 'clear_local'}));
  clearLocal.title = '清空本形态自有的散件和套装，保留继承的衣物';
  clearLocal.classList.add('danger-text');
  const hasLocal = () => local.items?.length || local.outfits?.length;
  return {panel, tools, saved, remove, summary, clearLocal, hasLocal};
}
