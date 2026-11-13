import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const script = readFileSync(new URL("../provinces/jibei/scripts/bind_jibei_menu.js", import.meta.url), "utf8");
const scope = {menu:"fixture-guid", title:"样本", component:"operationOrganizationQuery", info_code:"fixture-code"};
function fixture() {
  const row = {guid:scope.menu,label:scope.title,viewname:scope.component,infoCode:scope.info_code,isMenu:"1"};
  const calls = [];
  const aside = {$options:{name:"chAside"},marketAside:"PHBJB",leftTreedataTem:[row],
                 decryData: rows => rows, handleNodeClick: item => calls.push(item.guid)};
  const ctx = {location:{origin:"https://pmos.jibei.sgcc.com.cn"},document:{querySelector:() => ({__vue__:aside})}};
  return { calls, aside, row, bind:() => vm.runInNewContext("("+script+")",ctx)(scope) };
}
test("preflight is local and the native menu action runs only on invocation", () => {
  const f=fixture(); f.bind(); assert.deepEqual(f.calls,[]);
  f.aside.__pmosJibeiFirstPage(scope.menu); assert.deepEqual(f.calls,[scope.menu]);
});
test("drift between preflight and action, duplicate or external menu cannot dispatch", () => {
  for (const change of [f=>f.row.openWay="2", f=>f.row.infoCode="other", f=>f.aside.marketAside="other",
                        f=>f.aside.leftTreedataTem.push({...f.row})]) {
    const f=fixture(); f.bind(); change(f);
    assert.throws(()=>f.aside.__pmosJibeiFirstPage(scope.menu),/changed/); assert.deepEqual(f.calls,[]);
  }
});

test("only the listed native file from its own menu and publication can be selected", () => {
  const fileScript=readFileSync(new URL("../provinces/jibei/scripts/bind_jibei_file.js",import.meta.url),"utf8");
  const p={$options:{name:"operationOrganizationQuery"},viewId:"M",marketInfoTwo:"PHBJB",messagePropData:{applyId:"P"}};
  const selected={id:"B",name:"same.pdf"}, calls=[];
  const d={$parent:p,$options:{name:"unstructedMessage"},attachment:[{id:"A",name:"same.pdf"},selected],
           fileDownload:x=>calls.push(x)};
  const bind=vm.runInNewContext("("+fileScript+")",{location:{origin:"https://pmos.jibei.sgcc.com.cn"},
                              document:{querySelectorAll:()=>[{__vue__:d}]}});
  bind({menuGuid:"M",publicationGuid:"P",fileId:"B",filename:"same.pdf",key:"K"});
  assert.deepEqual(calls,[]); d.__pmosJibeiDownload("K"); assert.deepEqual(calls,[selected]);
  p.messagePropData.applyId="other"; assert.throws(()=>d.__pmosJibeiDownload("K")); assert.equal(calls.length,1);
});
