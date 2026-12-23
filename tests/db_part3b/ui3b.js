// Part 3B screen tests (no server): runs the page's own bridal functions,
// extracted from index.html, against a fake DOM and a fake apiCall that
// records every request. Usage: TZ=Asia/Kolkata node ui3b.js <index.html> <tag>
const fs = require('fs');
const [html, TAG] = process.argv.slice(2);
const src = fs.readFileSync(html, 'utf8');
function grab(name) {
  const m = new RegExp(`(async\\s+)?function\\s+${name}\\s*\\(`).exec(src);
  if (!m) return '';
  let i = src.indexOf('{', src.indexOf(')', m.index)), d = 0, j = i;
  for (; j < src.length; j++) { if (src[j] === '{') d++; else if (src[j] === '}' && --d === 0) break; }
  return src.slice(m.index, j + 1);
}
const names = ['parseSplitPay', 'isUpiMethod', 'payAmounts', 'withSaveLock', 'buildBridalPayMethod', 'toggleBridalSplit',
  'saveBridal', '_saveBridal', 'selBridalPkg', 'submitBridalPayment', '_submitBridalPayment',
  'ebCalc', 'ebAdvDelta', 'saveBridalEdit', '_saveBridalEdit'];
const ymd = d => d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
global.td = () => ymd(new Date());
const tomorrow = () => { const d = new Date(); d.setDate(d.getDate() + 3); return ymd(d); };
let code = src.includes('const _saveLocks={};') ? 'const _saveLocks={};\n' : '';
for (const n of names) code += grab(n) + '\n';

// ── fake page ──
let els = {};
const mk = (id, props = {}) => (els[id] = Object.assign({ id, value: '', disabled: false, style: {}, dataset: {}, innerHTML: '',
  textContent: '', querySelectorAll: () => [], querySelector: () => null, classList: { add() { }, remove() { } } }, props));
const sel = (id, opts, idx = 0) => mk(id, {
  options: opts.map(([value, text]) => ({ value, text, textContent: text, disabled: false, hidden: false })), selectedIndex: idx,
  get value() { return this.options[this.selectedIndex]?.value ?? ''; },
  set value(x) { const i = this.options.findIndex(o => o.value === x || o.text === x); if (i >= 0) this.selectedIndex = i; }
});
global.document = {
  getElementById: id => els[id] || null,
  querySelector: s => { const m = /onclick\^?="([^"(]+)(?:\('([a-z]+)'\))?/.exec(s); return m ? (els['btn:' + m[1] + (m[2] || '')] ||= mk('btn:' + m[1] + (m[2] || ''))) : null; },
  querySelectorAll: () => [],
};
global.v = id => els[id] || null; global.window = global; global.fmt = n => '₹' + n; global._staffCache = [];
let CONFIRMS = [], CONFIRM_ANSWER = true, CALLS = [], TOASTS = [], LOOKUP_FOUND = false, DELAY = 150;
global.confirm = msg => { CONFIRMS.push(msg); return CONFIRM_ANSWER; };
global.toast = (msg, col) => TOASTS.push({ msg: String(msg).replace(/<[^>]+>/g, '').trim(), red: col === 'var(--rose)' });
for (const f of ['clearBridal', 'bTab', 'renderBridalList', 'updateDash', 'closeInvModal', 'renderPendingDues', 'updateRevKpis',
  'loadAllNotifications', 'brBill', 'apiDownload']) global[f] = async () => { };
global.apiCall = async (method, path, body) => {
  CALLS.push({ method, path, body });
  await new Promise(r => setTimeout(r, DELAY));
  if (path.startsWith('/clients/lookup')) return LOOKUP_FOUND ? { id: 1 } : null;
  if (method === 'POST' && path === '/clients' && LOOKUP_FOUND) { TOASTS.push({ msg: 'Client with this phone already exists', red: true }); return null; }
  if (path === '/bridal') return { id: 1, job_no: 'BR-1' };
  if (path.includes('/payment')) return { new_balance_due: 100 };
  if (path.match(/^\/bridal\/\d+$/)) return { job_no: 'BR-1' };
  return { ok: true };
};
eval(code);

const BRIDE_OPTS = [['', 'Choose package'], ['20999', 'Bridal HD — ₹20,999'], ['20999', 'Bridal Twin — ₹20,999'], ['74999', '5-Function — ₹74,999']];
function bridePage({ pkgIdx = 1, total = '20999', adv = '5000', method = 'Cash', split = ['', '', ''], bkd = td() } = {}) {
  els = {};
  mk('br-n', { value: 'UI Bride' }); sel('br-pkg', BRIDE_OPTS, pkgIdx); mk('br-pa', { value: total }); mk('br-tr'); mk('br-di');
  mk('br-ad', { value: adv }); mk('br-wd', { value: '2027-02-14' }); mk('br-v'); mk('br-ph', { value: '9000031009' }); mk('br-bkd', { value: bkd });
  sel('br-pay-method', [['Cash', 'Cash'], ['GPay/UPI', 'GPay/UPI'], ['Card', 'Card'], ['Split', 'Split']]); els['br-pay-method'].value = method;
  mk('br-split-cash', { value: split[0] }); mk('br-split-upi', { value: split[1] }); mk('br-split-card', { value: split[2] });
  mk('br-fb'); mk('bride-addons-list'); mk('br-notes'); mk('br-rf'); mk('br-travel-addr');
}
function groomPage(rows) {
  els = {};
  mk('gr-n', { value: 'UI Groom' }); mk('gr-pkg-sel', { value: 'Advance Groom' }); mk('gr-pa', { value: '6000' }); mk('gr-tr'); mk('gr-di');
  mk('gr-ad', { value: '0' }); mk('gr-wd', { value: '2027-02-14' }); mk('gr-ph', { value: '9000031008' }); mk('gr-bkd', { value: td() });
  sel('gr-pay-method', [['Cash', 'Cash']]); mk('groom-addons-list'); mk('gr-notes'); mk('gr-rf'); mk('gr-travel-addr');
  mk('gr-fb', { querySelectorAll: () => rows.map(r => ({
    querySelectorAll: s => s === 'select' ? [{ value: r.fn }] : [],
    querySelector: s => ({ 'input[type="date"]': { value: r.date || '' }, 'input[type="time"]': { value: r.time || '' }, 'input[type="text"]': r.hasNotes === false ? null : { value: r.notes || '' } })[s] || null,
  })) });
}
const out = [];
const rec = (test, ok, detail) => { out.push({ test, ok, detail }); console.log(`${ok ? 'PASS' : 'FAIL'}  ${test}${detail ? '  — ' + detail : ''}`); };
const reset = () => { CONFIRMS = []; CALLS = []; TOASTS = []; CONFIRM_ANSWER = true; };
const posts = p => CALLS.filter(c => c.method !== 'GET' && c.path === p);

(async () => {
  console.log(`[${TAG}] save lock in page: ${src.includes('withSaveLock')}`);
  // 1. double click → one booking
  reset(); bridePage(); LOOKUP_FOUND = true;
  await Promise.all([saveBridal('bride'), saveBridal('bride')]);
  rec('Bride Save double click → one booking', posts('/bridal').length === 1, `POST /bridal sent ${posts('/bridal').length}x`);
  // 2. J1: client already exists → no POST /clients, no red toast
  reset(); bridePage(); LOOKUP_FOUND = true; await saveBridal('bride');
  const red = TOASTS.filter(t => t.red).map(t => t.msg);
  rec('Save with existing client → no red error', !red.length && posts('/clients').length === 0, `POST /clients ${posts('/clients').length}x, red toasts: ${JSON.stringify(red)}`);
  reset(); bridePage(); LOOKUP_FOUND = false; await saveBridal('bride');
  rec('Save with new client → client added once', posts('/clients').length === 1 && !TOASTS.some(t => t.red), `POST /clients ${posts('/clients').length}x`);
  LOOKUP_FOUND = true;
  // 3. F8: no package + ₹0 → blocked ; "Choose package" never saved
  reset(); bridePage({ pkgIdx: 0, total: '0', adv: '0' }); await saveBridal('bride');
  rec('No package and ₹0 total → save blocked', posts('/bridal').length === 0, `POST ${posts('/bridal').length}x, toast: ${JSON.stringify(TOASTS.map(t => t.msg))}`);
  reset(); bridePage({ pkgIdx: 0, total: '15000', adv: '0' }); await saveBridal('bride');
  const pn = posts('/bridal')[0]?.body?.package_name;
  rec('No package but an amount → saved, package not "Choose package"', posts('/bridal').length === 1 && pn !== 'Choose package', `package_name sent: ${JSON.stringify(pn)}`);
  // 4. F10: future booking date
  reset(); bridePage({ bkd: tomorrow() }); CONFIRM_ANSWER = false; await saveBridal('bride');
  rec('Future booking date → asks, No = not saved', CONFIRMS.includes('This date is in the future. Are you sure?') && posts('/bridal').length === 0, `confirms: ${JSON.stringify(CONFIRMS)}`);
  reset(); bridePage({ bkd: td() }); await saveBridal('bride');
  rec("Today's booking date → no question", CONFIRMS.length === 0 && posts('/bridal').length === 1, `confirms: ${JSON.stringify(CONFIRMS)}`);
  // 5. J13: split advance mismatch
  reset(); bridePage({ method: 'Split', adv: '5000', split: ['1000', '1000', ''] }); CONFIRM_ANSWER = false; await saveBridal('bride');
  rec('Split advance 1000+1000 ≠ 5000 → asks, No = not saved', CONFIRMS.includes("Amounts don't match the payment. Save anyway?") && posts('/bridal').length === 0, `confirms: ${JSON.stringify(CONFIRMS)}`);
  reset(); bridePage({ method: 'Split', adv: '5000', split: ['2000', '3000', ''] }); await saveBridal('bride');
  rec('Split advance 2000+3000 = 5000 → no question, saved as split', CONFIRMS.length === 0 && posts('/bridal')[0]?.body?.advance_pay_method === 'Split|Cash:2000|UPI:3000|Card:0', `method sent: ${posts('/bridal')[0]?.body?.advance_pay_method}`);
  // 6. J4 / J3: package card picks the option by name; no Staff fee field
  bridePage({ pkgIdx: 0 }); selBridalPkg({ classList: { add() { } } }, 'Bridal Twin', '20999', 'Bridal');
  const picked = els['br-pkg'].options[els['br-pkg'].selectedIndex].text;
  rec('Card "Bridal Twin" (same price as Bridal HD) → that option selected', picked.startsWith('Bridal Twin'), `selected: ${picked}`);
  bridePage({ pkgIdx: 0 }); selBridalPkg({ classList: { add() { } } }, '5-Function Package', '74999', 'Haldi,Bridal');
  rec('Card "5-Function Package" → option "5-Function"', els['br-pkg'].options[els['br-pkg'].selectedIndex].text.startsWith('5-Function'), `selected: ${els['br-pkg'].options[els['br-pkg'].selectedIndex].text}`);
  rec('Bride function rows have no "Staff fee" field', !els['br-fb'].innerHTML.includes('Staff fee'), `cells per row: ${(els['br-fb'].innerHTML.split('</tr>')[0].match(/<td>/g) || []).length}`);
  // 7. J5: groom Wedding Day row
  reset(); groomPage([{ fn: 'Wedding Day' }, { fn: 'Reception', date: '2027-02-15', hasNotes: false }]); await saveBridal('groom');
  let fns = posts('/bridal')[0]?.body?.functions.map(f => f.function_name);
  rec('Groom: untouched Wedding Day row → not saved', JSON.stringify(fns) === '["Reception"]', `functions: ${JSON.stringify(fns)}`);
  reset(); groomPage([{ fn: 'Wedding Day', date: '2027-02-14', time: '18:00' }, { fn: 'Reception', date: '2027-02-15', hasNotes: false }]); await saveBridal('groom');
  fns = posts('/bridal')[0]?.body?.functions;
  rec('Groom: Wedding Day row with date/time → saved', fns?.some(f => f.function_name === 'Wedding Day' && f.fn_date === '2027-02-14'), `functions: ${JSON.stringify(fns?.map(f => [f.function_name, f.fn_date]))}`);
  // 8. Record Payment: double click, split check
  const payPage = (m = 'Cash', amt = '4000', sp = ['', '', '']) => { els = {}; mk('pay-amt', { value: amt }); mk('pay-date', { value: td() }); sel('pay-method', [[m, m]]);
    mk('pay-split-cash', { value: sp[0] }); mk('pay-split-upi', { value: sp[1] }); mk('pay-split-card', { value: sp[2] }); };
  reset(); payPage(); await Promise.all([submitBridalPayment(7, 'X', 10000), submitBridalPayment(7, 'X', 10000)]);
  const pp = CALLS.filter(c => c.method === 'PATCH');
  rec('Record Payment double click → one payment', pp.length === 1, `PATCH sent ${pp.length}x`);
  reset(); payPage('Split', '4000', ['1000', '1000', '']); CONFIRM_ANSWER = false; await submitBridalPayment(7, 'X', 10000);
  rec('Record Payment split 1000+1000 ≠ 4000 → asks, No = not saved', CONFIRMS.includes("Amounts don't match the payment. Save anyway?") && !CALLS.some(c => c.method === 'PATCH'), `confirms: ${JSON.stringify(CONFIRMS)}`);
  // 9. Edit: advance method / missing advance
  const editPage = (adv, orig = '9000') => { els = {}; for (const id of ['eb-name', 'eb-phone', 'eb-wdate', 'eb-bkd', 'eb-venue', 'eb-travel-addr', 'eb-ref', 'eb-pkg', 'eb-amt', 'eb-tr', 'eb-disc', 'eb-notes', 'eb-gross', 'eb-disc-show', 'eb-adv-show', 'eb-due', 'eb-travel-wrap', 'eb-adv-delta']) mk(id);
    mk('eb-adv', { value: adv, dataset: { orig } }); sel('eb-status', [['Active', 'Active']]); mk('eb-adv-pay-wrap', { style: { display: 'none' } });
    sel('eb-adv-pay-method', [['Cash', 'Cash'], ['GPay/UPI', 'GPay/UPI'], ['Card', 'Card'], ['Split', 'Split']]); mk('eb-adv-split-wrap');
    mk('eb-adv-split-cash'); mk('eb-adv-split-upi'); mk('eb-adv-split-card'); };
  if (typeof ebAdvDelta === 'function') {
    editPage('10000'); ebCalc();
    rec('Edit: advance raised → payment method asked', els['eb-adv-pay-wrap'].style.display === 'block', `method row shown: ${els['eb-adv-pay-wrap'].style.display}, change: ${els['eb-adv-delta'].textContent}`);
    editPage('8500'); els['eb-adv-pay-method'].value = 'Split'; ebCalc();
    const so = els['eb-adv-pay-method'].options.find(o => o.text === 'Split');
    rec('Edit: advance lowered → Split not offered', so.hidden && els['eb-adv-pay-method'].value === 'Cash', `Split hidden: ${so.hidden}, method now ${els['eb-adv-pay-method'].value}`);
    editPage('9000'); ebCalc();
    rec('Edit: advance unchanged → no method row', els['eb-adv-pay-wrap'].style.display === 'none', '');
  }
  reset(); editPage('10000'); els['eb-adv-pay-method'].value = 'GPay/UPI'; await saveBridalEdit(3);
  let body = CALLS.find(c => c.method === 'PATCH')?.body || {};
  rec('Edit: raise advance with GPay/UPI → method sent', body.advance_pay_method === 'GPay/UPI', `advance_paid ${body.advance_paid}, advance_pay_method ${JSON.stringify(body.advance_pay_method)}`);
  reset(); editPage(''); await saveBridalEdit(3);
  body = CALLS.find(c => c.method === 'PATCH')?.body || {};
  rec('Edit: advance field empty → not sent as 0', body.advance_paid === null || body.advance_paid === undefined, `advance_paid sent: ${JSON.stringify(body.advance_paid)}`);
  reset(); editPage(''); await Promise.all([saveBridalEdit(3), saveBridalEdit(3)]);
  rec('Edit Save double click → one save', CALLS.filter(c => c.method === 'PATCH').length === 1, `PATCH sent ${CALLS.filter(c => c.method === 'PATCH').length}x`);
  fs.writeFileSync(require('path').join(process.env.TEST_OUT || require('os').tmpdir(), `ui3b_${TAG}.json`), JSON.stringify(out, null, 1));
  const bad = out.filter(r => !r.ok).map(r => r.test);
  console.log('RESULT:', bad.length ? 'FAILED: ' + JSON.stringify(bad) : 'ALL PASS');
  if (TAG === 'after' && bad.length) process.exitCode = 1;
})().catch(e => { console.log('HARNESS ERROR', e.stack); process.exit(1); });
