// The same reviewed click script, run against a synthetic DOM without a browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {script, args} = JSON.parse(fs.readFileSync(0, 'utf8'));
const invoke = eval(script);

function run(edit, count) {
  const actual = JSON.parse(JSON.stringify(args));
  const {view, action} = actual;
  const map = {rows: [
    {id: 'a', attachment: JSON.stringify([{id: 'file1'}])},
    {id: 'b', attachment: JSON.stringify([{id: 'file1'}])},
  ]};
  let clicked = 0;
  const box = {isConnected: true, getClientRects: () => [1], closest: () => null};
  const link = {...box, href: 'https://example.invalid/fixture-download?fileId=file1&rowId=a', tagName: 'A',
    attrs: {'data-file': 'file1', href: 'relative'}, getAttribute(key) {return this.attrs[key] ?? null;},
    hasAttribute(key) {return key in this.attrs;}, click() {++clicked;}};
  const row = {...box, attrs: {'data-row': 'a'}, getAttribute(key) {return this.attrs[key];},
    querySelectorAll(selector) {return selector === action.control ? [link] : [];}};
  link.closest = selector => selector === action.row ? row : null;
  const root = {...box, querySelectorAll: () => [row], matches: () => false};
  const vm = {$el: {...box, querySelectorAll: () => [root], matches: () => false}, $options: {name: view.component},
    query: {sort: 'native-id-ascending'}, pager: {page: view.page, size: view.page_size, total: actual.total}, visibleRows: map.rows};
  global.document = {querySelectorAll: () => [{__vue__: vm}], querySelector: () => null};
  global.location = {href: actual.frame_url, origin: 'https://example.invalid'};
  global.getComputedStyle = () => ({visibility: 'visible'});
  if (edit) edit({actual, link, vm, row});
  assert.equal(invoke(actual), Boolean(count));
  assert.equal(clicked, count);
}

run(null, 1);
run(({link}) => {link.tagName = 'BUTTON'; link.type = 'button';}, 1);
run(({link}) => {link.href += '&extra=1';}, 0);
run(({link}) => {link.href = link.href.replace('example.invalid', 'elsewhere.invalid');}, 0);
run(({link}) => {link.attrs.target = '_blank';}, 0);
run(({link}) => {link.attrs['data-file'] = 'wrong';}, 0);
run(({row}) => {row.attrs['data-row'] = 'b';}, 0);
run(({vm}) => {vm.visibleRows[0].attachment = '[{"id":"wrong"}]';}, 0);
run(({vm}) => {vm.pager.page += 1;}, 0);
run(() => {location.href += '?different';}, 0);
