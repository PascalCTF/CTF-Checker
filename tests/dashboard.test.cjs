const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

function dashboard(fetch) {
    const elements = Object.fromEntries(['refresh-state', 'last-update', 'total-count', 'active-count', 'success-rate'].map(id => [id, {
        textContent: '', classList: {add() {}, remove() {}, toggle() {}}
    }]));
    const intervals = new Map();
    let next = 1;
    const context = vm.createContext({
        document: {addEventListener() {}, getElementById: id => elements[id], querySelectorAll: () => []},
        appUrl: path => '/checkers/' + path,
        fetch, AbortSignal, Date, console,
        setInterval(fn, ms) { const id = next++; intervals.set(id, {fn, ms}); return id; },
        clearInterval(id) { intervals.delete(id); },
        window: {location: {reload() { throw new Error('Unexpected reload'); }}}
    });
    vm.runInContext(fs.readFileSync('static/dashboard.js', 'utf8'), context);
    return {context, elements, intervals};
}

test('polling uses the mount prefix and shows an honest empty state', async () => {
    const urls = [];
    const {context, elements} = dashboard(async url => {
        urls.push(url);
        return {ok: true, json: async () => ({checkers: [], server_time: null, polled_at: '2026-01-01T10:00:00'})};
    });
    await context.refreshStatus();
    assert.deepEqual(urls, ['/checkers/api/checker_status']);
    assert.equal(elements['last-update'].textContent, 'Not reported yet');
    assert.equal(elements['total-count'].textContent, 0);
    assert.equal(elements['success-rate'].textContent, 'N/A');
});

test('stale scheduler display never starts additional requests', async () => {
    let requests = 0;
    const {context, elements} = dashboard(async () => {
        requests++;
        return {ok: true, json: async () => ({checkers: [], server_time: '2026-01-01T09:00:00', polled_at: '2026-01-01T10:00:00'})};
    });
    await context.refreshStatus();
    for (let i = 0; i < 100; i++) context.updateLastUpdateDisplay();
    assert.equal(requests, 1);
    assert.equal(elements['last-update'].textContent, '1h ago');
});

test('refresh timer is unique and errors leave a useful connection message', async () => {
    const {context, elements, intervals} = dashboard(async () => { throw new Error('Offline'); });
    context.startAutoRefresh();
    context.startAutoRefresh();
    assert.equal(intervals.size, 1);
    assert.equal([...intervals.values()][0].ms, 30000);
    await context.refreshStatus();
    assert.match(elements['refresh-state'].textContent, /Connection lost/);
    context.stopAutoRefresh();
    assert.equal(intervals.size, 0);
});

test('overlapping refreshes share one in-flight request', async () => {
    let release;
    let requests = 0;
    const {context} = dashboard(() => {
        requests++;
        return new Promise(resolve => { release = resolve; });
    });
    const pending = context.refreshStatus();
    await context.refreshStatus();
    assert.equal(requests, 1);
    release({ok: true, json: async () => ({checkers: [], server_time: null})});
    await pending;
});

test('invalid scheduler timestamps do not display NaN', async () => {
    const {context, elements} = dashboard(async () => ({
        ok: true, json: async () => ({checkers: [], server_time: 'invalid', polled_at: 'invalid'})
    }));
    await context.refreshStatus();
    assert.equal(elements['last-update'].textContent, 'Not reported yet');
    assert.match(elements['refresh-state'].textContent, /^Updated/);
});

test('an unrelated server response shows a connection error', async () => {
    const {context, elements} = dashboard(async () => ({ok: true, json: async () => ({other: 'application'})}));
    await context.refreshStatus();
    assert.match(elements['refresh-state'].textContent, /Connection lost/);
});
