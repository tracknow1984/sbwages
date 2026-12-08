'use strict';
const assert = require('node:assert/strict');
const vm = require('node:vm');
const code = require('node:fs').readFileSync('static/driver-navigation.js','utf8');

const home = '/employee/dashboard', calendar = '/binflow/driver/calendar';
const day = '/binflow/driver/my-day?summary=1', run = '/binflow/driver/1/day?date=2026-12-08';
let saved;
function visit(path, parent=home, scope='driver') {
  let click;
  const back = {
    href:parent, hasAttribute:()=>false, getAttribute:()=>parent,
    setAttribute:(_,v)=>{ back.href=v; }, addEventListener:(_,fn)=>{ click=fn; }
  };
  const message = {hidden:true};
  const selectors = {
    'meta[name="driver-navigation"]':{content:scope, dataset:{page:path}, hasAttribute:()=>path===home},
    '[data-driver-back]':back, '[data-back-message]':message
  };
  const navigator = {onLine:true};
  vm.runInNewContext(code, {
    document:{querySelector:key=>selectors[key]}, window:{addEventListener(){}}, navigator,
    sessionStorage:{getItem:()=>saved, setItem:(_,v)=>{ saved=v; }, removeItem:()=>{ saved=null; }}
  });
  function press() {
    let prevented=false;
    click({preventDefault(){prevented=true;}});
    return prevented ? null : back.href;
  }
  return {press,selectors,message,navigator};
}
visit(home);
visit(calendar);
const tomorrow=calendar+'?date=2026-12-09';
visit(tomorrow);
assert.equal(visit(tomorrow).press(),calendar);
assert.equal(visit(calendar).press(),home);
visit(home);
visit(day);
const scanner=visit(run);
let closed=false;
scanner.selectors['[data-camera-stop]:not([hidden])']={click(){closed=true;}};
scanner.selectors['[data-scan-form][aria-busy="true"]']={};
assert.equal(scanner.press(),null);
assert(!closed && !scanner.message.hidden);
delete scanner.selectors['[data-scan-form][aria-busy="true"]'];
assert.equal(scanner.press(),null);
assert(closed);
delete scanner.selectors['[data-camera-stop]:not([hidden])'];
scanner.navigator.onLine=false;
assert.equal(scanner.press(),null);
scanner.navigator.onLine=true;
assert.equal(scanner.press(),day);
assert.equal(visit(day).press(),home);
// A fresh login or a direct link cannot send Back to another driver's trail.
visit(calendar);
assert.equal(visit(run,day,'other').press(),day);
assert.equal(visit(day,home,'other').press(),home);
saved=JSON.stringify({scope:'driver',paths:['//external.example','https://example.invalid']});
assert.equal(visit(calendar).press(),home);
console.log('Driver Back navigation passed');
