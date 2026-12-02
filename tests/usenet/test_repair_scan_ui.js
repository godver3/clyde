'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '../../static/js/pages/debrid_manager/repair_scan.js'), 'utf8');

class Element {
    children = [];
    style = {};

    replaceChildren() { this.children = []; }
    append(element) { this.children.push(element); }
    addEventListener(_, fn) { this.click = fn; }
}

function scanPage(fetch) {
    const roots = ['nzb', 'torrent'].map(protocol => {
        const elements = new Map();
        return {
            getAttribute: () => protocol,
            querySelector(selector) {
                if (!elements.has(selector)) elements.set(selector, new Element());
                return elements.get(selector);
            },
            querySelectorAll() { return this.querySelector('[data-rs="controls"]').children; },
        };
    });
    const window = { confirm: () => true };
    const document = {
        querySelectorAll: selector => selector === '[data-rs-root]' ? roots : [],
        createElement: () => new Element(),
    };
    vm.runInNewContext(script, { window, document, fetch, console: { warn() {} } });
    return { window, roots };
}

const response = data => ({ ok: true, json: async () => ({ success: true, ...data }) });
const status = { configured: true, window_open: true, target_window_start: 100 };
const buttons = root => root.querySelector('[data-rs="controls"]').children;

test('paging ignores both paging and Refresh clicks while fetching', async () => {
    const offsets = [];
    let finishPage;
    const { window, roots } = scanPage(url => {
        const offset = Number(new URL(url, 'https://example.invalid').searchParams.get('offset'));
        offsets.push(offset);
        const page = { total: 60, status, runs: [{ status: 'finished', message: 'Offset ' + offset }] };
        if (offset === 0) return response(page);
        return new Promise(resolve => { finishPage = () => resolve(response(page)); });
    });
    await window.repairScanLoad();
    const page = window.repairScanPage(1);
    window.repairScanPage(1);
    window.repairScanRefresh();
    finishPage();
    await page;
    assert.deepEqual(offsets, [0, 20]);
    for (const root of roots) {
        assert.match(root.querySelector('[data-rs="page-info"]').textContent, /^Page 2 of 3/);
        assert.match(root.querySelector('[data-rs="runs-container"]').innerHTML, /Offset 20/);
    }
});

test('both tabs use the successful POST status when refreshing history fails', async () => {
    let sent;
    const { window, roots } = scanPage((_, options) => {
        if (options) {
            sent = JSON.parse(options.body);
            return response({ status: { ...status, control: { action: 'paused', window_start: 100 } } });
        }
        if (sent) return { ok: false, status: 503 };
        return response({ status, runs: [] });
    });
    await window.repairScanLoad();
    await buttons(roots[0])[0].click();
    assert.deepEqual(sent, { action: 'pause', window_start: 100 });
    for (const root of roots) {
        assert.deepEqual(buttons(root).map(button => button.textContent), ['Resume', 'Skip tonight']);
        assert.equal(buttons(root)[0].disabled, false);
        assert.match(root.querySelector('[data-rs="runs-container"]').innerHTML, /history unavailable/);
    }
});

test('coverage omits a zero or undersized denominator', async () => {
    let libraryTotal = 0;
    const { window, roots } = scanPage(() => response({
        status: { ...status, library_total: libraryTotal, checked_ever: 5 }, runs: [],
    }));
    for (const [total, expected] of [[0, '5 files checked so far'], [4, '5 files checked so far'], [5, '5 of 5 files checked']]) {
        libraryTotal = total;
        await window.repairScanLoad();
        assert.equal(roots[0].querySelector('[data-rs="coverage"]').textContent, expected);
    }
});

test('settings summary shows the last started run and the upcoming skip', async () => {
    const template = fs.readFileSync(path.join(__dirname, '../../templates/settings_tabs/cards/repairs.html'), 'utf8');
    const summary = new Element();
    let requested;
    const context = {
        document: { getElementById: () => summary },
        fetch: async url => {
            requested = url;
            return response({
                runs: [{ started_at: 100, status: 'finished', checked: 4 }],
                status: { window_open: false, control: { action: 'skipped' } },
            });
        },
    };
    vm.runInNewContext(template.match(/<script>([\s\S]*?)<\/script>/)[1], context);
    await new Promise(resolve => setImmediate(resolve));
    assert.match(requested, /started_only=1/);
    assert.match(summary.textContent, /^Last run: .+4 checked.+Next window skipped$/);
});
