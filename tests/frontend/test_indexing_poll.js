// P3.6.5 -- frontend indexing-status polling: bounded, read-only, stops when done / gone / leaving the chat.
// Loads only the polling block of chat.js into a vm with stubbed browser globals.
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const src = fs.readFileSync(__dirname + '/../../frontend/js/chat.js', 'utf8');
const start = src.indexOf('const INDEXING_LABEL'), end = src.indexOf('const ATTACHMENT_LIFECYCLE_LABEL');
assert(start > 0 && end > start, 'polling block not found');
const block = src.slice(start, end);

function run(responses, opts = {}) {
  const timers = [], calls = [], toasts = []; let panel = 0;
  const ctx = {
    currentSessionId: 's1', API_BASE_URL: '', _authHeaders: () => ({}), showToast: (m) => toasts.push(m),
    refreshAttachmentsPanel: () => { panel++; }, window: { addEventListener() {} },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout() {},
    fetch: async (url) => { calls.push(url); const r = responses.shift() || { status: 200, state: 'pending' };
      return { status: r.status, ok: r.status === 200, json: async () => ({ data: { indexing: { state: r.state } } }) }; },
    console,
  };
  vm.createContext(ctx); vm.runInContext(block + '; this.pollIndexing = pollIndexing; this._polls = _indexingPolls;', ctx);
  return { ctx, timers, calls, toasts, panel: () => panel };
}
async function drain(h, max = 100) { let n = 0; while (h.timers.length && n++ < max) { const t = h.timers.shift(); await t.fn(); } }

(async () => {
  // pending -> in_progress -> indexed: stops, announces once, polls only the status endpoint
  let h = run([{ status: 200, state: 'pending' }, { status: 200, state: 'in_progress' }, { status: 200, state: 'indexed' }]);
  h.ctx.pollIndexing('d1'); await drain(h);
  assert.strictEqual(h.calls.length, 3); assert(h.calls.every(u => u.endsWith('/attachments/d1/indexing')));
  assert.deepStrictEqual(h.toasts, ['Search indexing finished']); assert.strictEqual(Object.keys(h.ctx._polls).length, 0);
  // never starts a second poll for the same document
  h = run([]); h.ctx.pollIndexing('d1'); h.ctx.pollIndexing('d1'); assert.strictEqual(h.timers.length, 1);
  // 404 (deleted / expired) stops
  h = run([{ status: 404 }]); h.ctx.pollIndexing('d2'); await drain(h); assert.strictEqual(h.calls.length, 1);
  assert.strictEqual(Object.keys(h.ctx._polls).length, 0);
  // permanent failure / disabled stop without a success toast
  h = run([{ status: 200, state: 'failed' }]); h.ctx.pollIndexing('d3'); await drain(h);
  assert.strictEqual(h.calls.length, 1); assert.strictEqual(h.toasts.length, 0);
  // leaving the chat session stops polling without another request
  h = run([]); h.ctx.pollIndexing('d4'); h.ctx.currentSessionId = 's2'; await drain(h); assert.strictEqual(h.calls.length, 0);
  // bounded: a document that never finishes is polled at most 40 times, then abandoned
  h = run([]); h.ctx.pollIndexing('d5'); await drain(h, 500); assert.strictEqual(h.calls.length, 40);
  assert.strictEqual(Object.keys(h.ctx._polls).length, 0);
  // interval: 3 s first, then 8 s
  h = run([]); h.ctx.pollIndexing('d6'); assert.strictEqual(h.timers[0].ms, 3000);
  console.log('PASS indexing poll tests');
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
