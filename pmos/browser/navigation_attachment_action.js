// Keep the native listener in control of requests. Suppress repeat row
// clicks and generated URLs while the browser guard observes the one action.
(state, run, control, body, ids, pathPattern, popup, verify) => {
  const events = [];
  const record = (kind, same_origin = null, path = null) => {
    if (events.length < 16) events.push({kind, same_origin, path});
  };
  const original = URL.createObjectURL;
  const create = function (...args) {
    record('blob');
    return Reflect.apply(original, this, args);
  };
  const generated = url => ['blob:', 'data:'].includes(url.protocol);
  const href = value => { try { return new URL(value, document.baseURI); } catch { return null; } };
  const originalOpen = window.open;
  const status = {trusted_click: false, open_called: false, open_accepted: false,
    popup_handle: null, activation_at_open: null, noopener: false};
  let clickAtMs = null;
  let popupUsed = false;
  const open = function (...args) {
    status.open_called = true;
    const url = href(args[0] === undefined || args[0] === '' ? 'about:blank' : args[0]);
    const blank = url?.href === 'about:blank';
    const path = url ? pathPattern(url.pathname, ids) : null;
    const name = String(args[1] ?? '_blank');
    const target = name.toLowerCase();
    const safeTarget = !target || target === '_blank' || (popup.named && name !== window.name && !target.startsWith('_'));
    if (!status.trusted_click) record('popup_without_trusted_click');
    else if (!blank && url?.origin !== location.origin) record('popup_off_origin', false, path);
    else if (url.username || url.password || (!blank && url.pathname !== popup.path) || !safeTarget)
      record('popup_path_refused', !blank, path);
    else if (popupUsed) record('popup_limit', true, path);
    else {
      popupUsed = true;
      status.open_accepted = true;
      status.activation_at_open = navigator.userActivation?.isActive ?? null;
      // A successful noopener/noreferrer open can also return null.
      status.noopener = typeof args[2] === 'string' && /(?:^|[,\s])(?:noopener|noreferrer)(?=[=,\s]|$)/i.test(args[2]);
      const handle = Reflect.apply(originalOpen, this, args);
      status.popup_handle = handle !== null;
      return handle;
    }
    return null;
  };
  const hit = target => target && (target === control || control.contains(target));
  const suppress = event => {
    event.preventDefault();
    event.stopImmediatePropagation();
  };
  const pointer = event => {
    if (!status.trusted_click && (!event.isTrusted || !hit(event.target) || !verify())) {
      suppress(event);
      record('control_hit_refused');
    }
  };
  const click = event => {
    const target = event.target;
    if (!status.trusted_click) {
      if (!event.isTrusted || !hit(target) || !verify()) {
        suppress(event);
        record('control_hit_refused');
        return;
      }
      status.trusted_click = true;
      if (popup?.preopenWrites) clickAtMs = performance.timeOrigin + performance.now();
    } else if (body.contains(target)) {
      suppress(event);
      record('repeat_click');
      return;
    }
    const anchor = target.closest?.('a[href]');
    const url = anchor && href(anchor.href);
    if (url && generated(url)) {
      event.preventDefault();
      record('blob');
    }
    if (popup && anchor?.target && anchor.target.toLowerCase() !== '_self') event.preventDefault();
  };
  const navigate = event => {
    const url = href(event.destination.url);
    if (!url) return;
    if (generated(url)) {
      if (event.cancelable) event.preventDefault();
      record('blob');
    } else if (event.destination.sameDocument && url.href !== location.href && event.cancelable) {
      event.preventDefault();
      record('detail_page', url.origin === location.origin,
        pathPattern(url.hash.slice(1).split('?')[0].startsWith('/') ? url.hash.slice(1).split('?')[0] : url.pathname, ids));
    }
  };
  if (!window.navigation || typeof original !== 'function') return 'guard_unavailable';
  control.scrollIntoView({block:'center', inline:'center', behavior:'instant'});
  const rect = control.getBoundingClientRect();
  const x = Math.floor((Math.max(0, rect.left) + Math.min(innerWidth, rect.right)) / 2);
  const y = Math.floor((Math.max(0, rect.top) + Math.min(innerHeight, rect.bottom)) / 2);
  if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight || !hit(document.elementFromPoint(x, y)) || !verify())
    return 'control_hit_unconfirmed';
  const pointerEvents = ['pointerdown','mousedown','pointerup','mouseup'];
  const cleanup = () => {
    for (const name of pointerEvents) window.removeEventListener(name, pointer, true);
    window.removeEventListener('click', click, true);
    window.navigation.removeEventListener('navigate', navigate);
    if (URL.createObjectURL === create) URL.createObjectURL = original;
    if (window.open === open) window.open = originalOpen;
  };
  try {
    URL.createObjectURL = create;
    if (popup) window.open = open;
    for (const name of pointerEvents) window.addEventListener(name, pointer, true);
    window.addEventListener('click', click, true);
    window.navigation.addEventListener('navigate', navigate);
  } catch {
    cleanup();
    return 'guard_unavailable';
  }
  state.fileAction = {run, events, cleanup, status, writeWindow: () => ({click_at_ms: clickAtMs,
      open_called: status.open_called})};
  return {x, y};
}
