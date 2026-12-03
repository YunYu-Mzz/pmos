"""Identify the mounted date and option form without running its preparation."""
from .transport import _FIND


OPTION_LIST_MOUNT_JS = r"""({queryText, component, dateLabels, period, generation, selectCount = 1}) => {
  if (typeof queryText !== 'string' || !Array.isArray(dateLabels) || !dateLabels.length) return null;
  const visible = e => e?.isConnected && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const label = value => String(value ?? '').trim().replace(/\s+/g, ' ');
  const buttons = [...document.querySelectorAll('button,a,[role=button]')].filter(e =>
    visible(e) && !e.disabled && !e.closest('.el-table,table,.el-pagination') &&
    label(e.innerText || e.textContent) === label(queryText));
  if (buttons.length !== 1) return null;
  const [button] = buttons;
""" + _FIND + r"""
  let owner;
  if (component) {
    const owners = pmosFind(component).filter(vm => visible(vm.$el) && vm.$el.contains(button));
    if (owners.length !== 1) return null;
    [owner] = owners;
  } else {
    for (let node = button; node && !owner; node = node.parentElement) owner = node.__vue__;
  }
  if (!visible(owner?.$el)) return null;
  const root = component ? owner.$el : document;
  const dateLabel = e => label(e.closest('.el-form-item')?.querySelector('.el-form-item__label')?.textContent ||
    e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.name);
  const labels = dateLabels.map(label);
  const inputs = [...root.querySelectorAll('input:not([type=password]):not([type=hidden])')].filter(e =>
    visible(e) && !e.closest('.el-select,.el-pagination,.el-table,table') && labels.includes(dateLabel(e)));
  const selects = pmosFind('ElSelect').filter(vm => visible(vm.$el) && !vm.$el.closest('.el-pagination,.el-table,table') &&
    (!component || root.contains(vm.$el)));
  if (inputs.length !== labels.length || selects.length !== selectCount || inputs.some((input, i) =>
      input.disabled || input.readOnly || dateLabel(input) !== labels[i])) return null;
  // The document, Vue instances and real controls must all still be the same objects.
  const key = Symbol.for('pmos.production.optionListMount');
  const members = [location.href, owner, owner.$el, owner.viewId, button, ...inputs, ...selects.flatMap(vm => [vm, vm.$el])];
  const prior = document[key];
  if (!prior || members.length !== prior.members.length || !members.every((member, i) => member === prior.members[i])) {
    document[key] = {members, generation};
  }
  return {mount: document[key].generation, date_matches: inputs.every(input => input.value === period)};
}"""
