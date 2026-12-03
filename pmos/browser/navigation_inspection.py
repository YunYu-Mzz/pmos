"""Page-side read boundary for the registered navigation inspector."""
from pathlib import Path


def inspection_expression(script, *, attachments=False):
    attachment_probe = (Path(__file__).with_name("navigation_attachment_controls.js").read_text(encoding="utf-8")
                        if attachments else "() => 'view_unconfirmed'")
    attachment_action = (Path(__file__).with_name("navigation_attachment_action.js").read_text(encoding="utf-8")
                         if attachments else "() => 'view_unconfirmed'")
    return r"""async ({phase, run, component, origin, documentPath, route, menuSha256, expectedMount, attachmentPlan, wireRow,
                   attachmentPopup}) => {
  const attachmentsEnabled = """ + ("true" if attachments else "false") + r""";
  const visible = el => el?.nodeType === 1 && el.isConnected && el.getClientRects().length &&
    !el.closest('[hidden],[aria-hidden="true"]') && getComputedStyle(el).visibility !== 'hidden';
  const current = () => {
    const seen = new Set();
    const visit = vm => {
      if (!vm || seen.has(vm)) return;
      seen.add(vm);
      for (const child of vm.$children || []) visit(child);
    };
    for (const el of document.querySelectorAll('*')) visit(el.__vue__?.$root || el.__vue__);
    return [...seen].filter(vm => vm.$options?.name === component && !vm._isDestroyed && visible(vm.$el));
  };
  const key = Symbol.for('pmos.navigationInspection');
  if (!document[key]) Object.defineProperty(document, key, {value: {mounts: new WeakMap()}});
  const state = document[key];
  if (attachmentsEnabled && phase === 'attachment_write_window') {
    const action = state.fileAction;
    return action?.run === run && action.status.trusted_click && location.origin === origin &&
      location.pathname === documentPath && location.hash.slice(1).split('?')[0] === route ? action.writeWindow() : null;
  }
  if (attachmentsEnabled && ['attachment_events', 'attachment_cleanup', 'attachment_action_status'].includes(phase)) {
    const action = state.fileAction;
    if (phase === 'attachment_action_status') return action?.run === run ? {...action.status} : null;
    if (action?.run !== run) return [];
    if (phase === 'attachment_cleanup') action.cleanup();
    return action.events.slice();
  }
  const generation = vm => {
    const root = vm.$el;
    if (state.mounts.get(vm)?.root !== root)
      state.mounts.set(vm, {root, id: crypto.randomUUID().replaceAll('-', '')});
    return state.mounts.get(vm).id;
  };
  const owners = current();
  if (phase === 'component') return owners.length === 1;
  if (phase === 'before') {
    delete state.read;
    return owners.map(generation);
  }
  const stable = phase === 'stable';
  const attachmentAction = attachmentsEnabled && ['attachment_query', 'attachments', 'attachment_file'].includes(phase);
  const settled = () => document.readyState === 'complete' &&
    ![...document.querySelectorAll('.el-loading-mask')].some(visible);
  if (stable && !settled()) return 'not_settled';
  if (owners.length !== 1) return attachmentAction ? 'view_unconfirmed' : 'component_not_unique';
  const [vm] = owners;
  const root = vm.$el;
  const mount_generation = generation(vm);
  const at_ms = Date.now();

  const sameMount = () => {
    const after = current();
    return after.length === 1 && after[0] === vm && vm.$el === root && generation(vm) === mount_generation;
  };
  const attachmentReady = () => settled() && vm.loading !== true && vm.$data?.loading !== true;
  const confirmAttachmentView = async () => {
    const path = attachmentPlan.modelPath.split('.');
    const model = value => path.reduce((item, key) => item?.[key], value);
    const snapshot = () => [vm.$data?.viewId ?? vm.$props?.viewId, model(vm.$data), model(vm.$props)];
    const values = snapshot();
    const [view, ...models] = values;
    const present = models.filter(value => value !== undefined);
    const scalar = value => (typeof value === 'string' && value !== '') || Number.isSafeInteger(value);
    const digest = async value => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',
      new TextEncoder().encode(value))), byte => byte.toString(16).padStart(2, '0')).join('');
    const sameView = () => location.origin === origin && location.pathname === documentPath &&
      location.hash.slice(1).split('?')[0] === route && snapshot().every((value, i) => value === values[i]);
    if (typeof view !== 'string' || !view || !present.length || !present.every(scalar) || !sameView() ||
        await digest(view) !== menuSha256 ||
        !(await Promise.all(present.map(value => digest(JSON.stringify(value))))).every(hash => hash === attachmentPlan.modelSha256))
      return null;
    return sameView() ? sameView : null;
  };
  if (attachmentAction) {
    const read = state.read;
    if (!attachmentPlan || read?.run !== run || read.menu !== menuSha256 ||
        read.first !== expectedMount || mount_generation !== expectedMount || !attachmentReady()) return 'view_unconfirmed';
    if (phase === 'attachment_query') {
      if (state.clickedRun === run) return 'already_clicked';
      if (!read.attachmentView?.()) return 'view_unconfirmed';
      const label = text => text.trim().replace(/\s+/g, ' ');
      const belongsToReport = button => {
        for (let node = button; node && node !== root; node = node.parentElement) {
          const child = node.__vue__;
          if (child && child !== vm && child.$el === node &&
              (child.$data?.viewId ?? child.$props?.viewId ?? child.viewId) != null) return false;
        }
        return true;
      };
      const buttons = [...root.querySelectorAll('button,[role="button"]:not([href])')].filter(button =>
        visible(button) && (button.checkVisibility?.({opacityProperty: true, visibilityProperty: true}) ?? true) &&
        !button.matches(':disabled') && !button.closest('[inert],[aria-disabled="true"],.is-disabled,.is-loading') &&
        getComputedStyle(button).pointerEvents !== 'none' &&
        !button.closest('table,.el-table,[role="table"],[role="grid"],.el-pagination') &&
        label(button.innerText || button.textContent || '') === label(attachmentPlan.queryText) && belongsToReport(button));
      if (buttons.length !== 1) return buttons.length ? 'button_not_unique' : 'button_not_found';
      const [button] = buttons;
      if (!sameMount() || !read.attachmentView() || !attachmentReady() || !root.contains(button)) return 'view_unconfirmed';
      // No asynchronous work between the final proof and the native action.
      state.clickedRun = run;
      HTMLElement.prototype.click.call(button);
      return 'clicked';
    }
    const sameView = await confirmAttachmentView();
    if (!sameView || !sameMount() || !attachmentReady()) return 'view_unconfirmed';
    if (phase === 'attachment_file') {
      if (state.fileAction?.run === run) return 'already_clicked';
      if (!wireRow) return 'wire_row_unconfirmed';
      return await (""" + attachment_probe + r""")(vm, {origin, ...attachmentPlan}, visible, sameView, {
        ...wireRow,
        matches(control, structure) {
          return control === read.attachmentSelection?.control && JSON.stringify(structure) === read.attachmentSelection.structure;
        },
        prepare(control, body, ids, pathPattern, stillSelected) {
          if (state.fileAction?.run === run) return 'already_clicked';
          const verify = () => state.read === read && sameMount() && attachmentReady() && stillSelected();
          if (!verify()) return 'view_unconfirmed';
          return (""" + attachment_action + r""")(state, run, control, body, ids, pathPattern, attachmentPopup, verify);
        },
      });
    }
    delete read.attachmentSelection;
    const result = await (""" + attachment_probe + r""")(vm, {origin, ...attachmentPlan}, visible, sameView, null,
      (control, structure) => { read.attachmentSelection = {control, structure: JSON.stringify(structure)}; });
    return sameMount() && sameView() && attachmentReady() ? result : 'view_unconfirmed';
  }
  if (!state.read || state.read.run !== run || state.read.menu !== menuSha256) {
    const factory = (
""" + script + r"""
    );
    state.read = {run, menu: menuSha256, probe: factory({origin, documentPath, route, menuSha256}), first: null};
  }
  const read = state.read;
  if (stable && read.first !== null && read.first !== mount_generation) return 'mount_changed';
  const reply = await read.probe(stable && read.first !== null);
  const after = current();
  if (state.read !== read || after.length !== 1 || after[0] !== vm || vm.$el !== root) return 'mount_changed';
  if (reply === null) return 'read_unavailable';
  if (!reply || typeof reply !== 'object') return 'read_invalid';
  const {fields, generation: scriptGeneration} = reply;
  const scalar = new Set(['string', 'empty', 'number', 'boolean', 'null']);
  const unavailable = new Set(['missing', 'array', 'object', 'number', 'string']);
  const fieldPath = /^\$(data|props)(\.[a-zA-Z_][a-zA-Z0-9_]*){1,8}$/;
  const digest = /^[0-9a-f]{64}$/;
  const keys = Object.keys(reply).sort().join(',');
  if (!['fields,generation', 'fields,generation,menu_matches'].includes(keys) || typeof scriptGeneration !== 'string' ||
      (keys === 'fields,generation,menu_matches' && typeof reply.menu_matches !== 'boolean') ||
      !/^[a-f0-9]{32}$/.test(scriptGeneration) || !Array.isArray(fields) || fields.length > 144 || fields.some(field =>
      !field || typeof field !== 'object' || Object.keys(field).sort().join(',') !== 'path,sha256,type' ||
      typeof field.path !== 'string' || field.path.length > 160 || !fieldPath.test(field.path) ||
      !((scalar.has(field.type) && typeof field.sha256 === 'string' && digest.test(field.sha256)) ||
        (unavailable.has(field.type) && field.sha256 === null)))) {
    return 'read_invalid';
  }
  if (!stable) {
    read.first = mount_generation;
    read.firstMenuMatches = reply.menu_matches === true;
  } else if (attachmentsEnabled && attachmentPlan) {
    read.attachmentView = read.firstMenuMatches && reply.menu_matches === true && read.first === mount_generation && attachmentReady()
      ? await confirmAttachmentView() : null;
    if (state.read !== read || !sameMount()) return 'mount_changed';
  }
  return {mount_generation, at_ms, fields: fields.map(({path, type, sha256}) => ({path, type, sha256})),
    ...(keys === 'fields,generation,menu_matches' ? {menu_matches: reply.menu_matches} : {})};
}"""
