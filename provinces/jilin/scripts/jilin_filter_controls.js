({action, position, expected, choice, allowMultiple}) => {
  const visible = element => Boolean(element?.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden');
  const app = document.querySelector('#app');
  if (!app || document.readyState !== 'complete') return null;
  const controls = [...app.querySelectorAll('.el-select, .el-cascader, select')]
    .filter(element => visible(element) && !element.parentElement.closest('.el-select, .el-cascader, select'));
  const text = element => (element?.textContent || '').trim();
  const disabled = element => element?.matches(':disabled, .is-disabled, [aria-disabled=true]') === true;
  const primitive = value => value == null || ['string', 'number', 'boolean'].includes(typeof value);
  const sameModel = (current, expected) => current === expected ||
    Array.isArray(current) && Array.isArray(expected) && current.length === expected.length &&
    current.every((value, index) => value === expected[index]);
  const components = new Map();
  const visited = new Set();
  const visit = vnode => {
    if (!vnode || typeof vnode !== 'object' || visited.has(vnode)) return;
    visited.add(vnode);
    const name = vnode.component?.type?.name;
    if (vnode.el && ['ElSelect', 'ElOption', 'ElCascader'].includes(name)) {
      const matches = components.get(vnode.el) || [];
      matches.push(vnode.component);
      components.set(vnode.el, matches);
    }
    visit(vnode.component?.subTree);
    if (Array.isArray(vnode.children)) vnode.children.forEach(visit);
  };
  visit(app._vnode);
  const componentProps = (element, name) => {
    const matches = components.get(element)?.filter(component => component.type.name === name) || [];
    if (matches.length) return matches.length === 1 ? matches[0].props : null;
    const instance = element.__vue__ || element.__vueParentComponent?.proxy;
    return instance?.$props ?? (name === 'ElOption' ? {value: instance?.value} : null);
  };
  const describe = (element, index) => {
    const input = element.querySelector('input');
    const form = element.closest('.el-form-item');
    const label = form?.querySelector(':scope > .el-form-item__label, :scope > .el-form-item__label-wrap > .el-form-item__label');
    const props = componentProps(element, element.matches('.el-cascader') ? 'ElCascader' : 'ElSelect');
    const value = element.matches('select') ? element.value : props?.modelValue ?? props?.value;
    const nativeValue = primitive(value) ? value ?? null :
      Array.isArray(value) && value.every(primitive) ? [...value] : null;
    return {position: index + 1, kind: element.matches('select') ? 'select' :
      element.matches('.el-cascader') ? 'cascader' : 'element',
      pagination: Boolean(element.closest('.el-pagination')), label: text(label),
      placeholder: input?.getAttribute('placeholder') || '', text: input?.value ?? null,
      nativeValue, modelBound: element.matches('select') || Boolean(props && ('value' in props || 'modelValue' in props)),
      disabled: disabled(element) || disabled(input), multiple: Boolean(element.multiple || props?.multiple || element.querySelector('.el-select__tags, .el-select__selection .el-tag'))};
  };
  if (action === 'closed') return ![...document.querySelectorAll('.el-select-dropdown')].some(visible);
  if (action === 'inventory') return controls.map(describe);
  const control = controls[position - 1];
  const vue2 = control?.__vue__;
  const nativeTrigger = vue2?.$el === control && vue2?.$options?.name === 'ElSelect' ? control : null;
  if (action === 'close') {
    if (!control || !control.matches('.el-select')) return false;
    const trigger = nativeTrigger || control.querySelector('input[role=combobox], input, .el-select__wrapper') || control;
    if (!visible(trigger)) return false;
    const input = control.querySelector('input[role=combobox]') || control.querySelector('input');
    if (nativeTrigger ? vue2.visible === false : input?.getAttribute('aria-expanded') === 'false') return true;
    trigger.click();
    return true;
  }
  if (action === 'open') {
    if (!control || !control.matches('.el-select') || control.closest('.el-pagination')) return false;
    const current = describe(control, position - 1);
    if (current.disabled || !expected || !sameModel(current.nativeValue, expected.nativeValue) ||
        ['kind', 'label', 'placeholder', 'text', 'multiple'].some(key => current[key] !== expected[key])) return false;
    const trigger = nativeTrigger || control.querySelector('input[role=combobox], input, .el-select__wrapper');
    if (!visible(trigger || control)) return false;
    (trigger || control).click();
    return true;
  }
  if (!['options', 'choose', 'popup-diagnostic'].includes(action) || !control || control.closest('.el-pagination')) return null;
  const field = describe(control, position - 1);
  if (action === 'choose' && (!expected || !choice || field.disabled || !field.modelBound ||
      (field.multiple && (allowMultiple !== true || field.kind !== 'element' ||
        !Array.isArray(field.nativeValue) || field.nativeValue.length !== 0)) ||
      ['kind', 'label', 'placeholder'].some(key => expected[key] !== field[key]))) return false;
  const sameChoice = option => !option.disabled && option.label === choice?.label && option.value === choice.value;
  if (control.matches('select')) {
    const options = [...control.options].map(option => ({label: text(option), value: option.value,
      selected: option.selected, disabled: disabled(option) || disabled(option.closest('optgroup'))}));
    if (action === 'options') return options;
    const matches = options.filter(sameChoice);
    if (matches.length !== 1) return false;
    if (!matches[0].selected) {
      control.value = matches[0].value;
      control.dispatchEvent(new Event('input', {bubbles: true}));
      control.dispatchEvent(new Event('change', {bubbles: true}));
    }
    return true;
  }
  if (!control.matches('.el-select')) return null;
  const input = control.querySelector('input[aria-controls]') || control.querySelector('input');
  const controlled = document.getElementById(input?.getAttribute('aria-controls') || '');
  const popper = vue2?.$refs?.popper;
  const nativeMenu = vue2?.$el === control && popper?.$el?.matches('.el-select-dropdown') ? popper.$el : null;
  if (action === 'popup-diagnostic') return {
    expanded: input?.getAttribute('aria-expanded') === 'true', vueOpened: vue2?.visible === true,
    controlled: Boolean(controlled), controlledVisible: visible(controlled),
    nativeMenu: Boolean(nativeMenu), nativeMenuVisible: visible(nativeMenu),
    visibleMenus: [...document.querySelectorAll('.el-select-dropdown')].filter(visible).length
  };
  if (nativeMenu && (!vue2.visible || !visible(nativeMenu) ||
      (visible(controlled) && controlled !== nativeMenu && !nativeMenu.contains(controlled)))) return null;
  const menus = nativeMenu ? [nativeMenu] : visible(controlled) ? [controlled] :
    [...document.querySelectorAll('.el-select-dropdown')].filter(visible);
  if (menus.length !== 1) return null;
  const entries = [...menus[0].querySelectorAll('.el-select-dropdown__item, [role=option]')].filter(visible);
  const options = entries.map(option => {
      const value = componentProps(option, 'ElOption')?.value ?? option.getAttribute('data-value');
      return {label: text(option), value: typeof value === 'string' || typeof value === 'number' ? value : null,
        selected: option.matches('.selected, .is-selected, [aria-selected=true]'), disabled: disabled(option)};
    });
  if (action === 'options') return options;
  const matches = entries.filter((_, index) => sameChoice(options[index]));
  if (matches.length !== 1) return false;
  matches[0].click();
  return true;
}
