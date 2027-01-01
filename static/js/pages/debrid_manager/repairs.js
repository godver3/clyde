// Page script for templates/debrid_manager.html.
// ── REPAIRS TAB (usenet + debrid) ──────────────────────────────────────────
// Every repair sends the broken file's item back to Wanted; the old file stays
// until a replacement is collected. Rows carry a USENET or DEBRID tag.
window._repairsLoaded = false;
let _rpActivityOffset = 0;
let _rpActivityTotal = 0;
const _rpActivityLimit = 25;
let _rpBrokenItems = [];
let _rpRunPollTimer = null;
let _rpScanPollTimer = null;

const _RP_ORANGE = '#e8601c';

function _rpTag(protocol) {
    return protocol === 'debrid'
        ? '<span class="dr-proto-badge dr-proto-debrid">DEBRID</span>'
        : '<span class="dr-proto-badge dr-proto-nzb">USENET</span>';
}

function _rpProtocolOf(row) {
    return (row.broken_nzb_id || '').startsWith('debrid:') ? 'debrid' : 'usenet';
}

function _rpShow(id, on) {
    const el = document.getElementById(id);
    if (el) el.style.display = on ? '' : 'none';
}

function _rpStatus(text) {
    const el = document.getElementById('rp-status-text');
    if (el) el.textContent = text;
    _rpShow('rp-running', !!text);
}

async function loadRepairsTab() {
    window._repairsLoaded = true;
    _rpShow('rp-loading', true);
    _rpShow('rp-content', false);
    _rpShow('rp-error', false);
    // Open the page straight away and fill the counts in when they arrive: a slow
    // summary (many broken entries, a slow mount) used to leave the tab on "Loading…".
    for (const id of ['rp-stat-healthy', 'rp-stat-broken', 'rp-stat-unknown', 'rp-stat-sent', 'rp-stat-reinserted']) {
        const el = document.getElementById(id);
        if (el) el.textContent = '…';
    }
    _rpShow('rp-loading', false);
    _rpShow('rp-content', true);
    const fail = e => {
        const err = document.getElementById('rp-error');
        if (err) { err.style.display = 'block'; err.textContent = 'Failed to load: ' + e.message; }
    };
    _rpLoadSummary().catch(fail);
    try {
        await repairsLoadActivity();
    } catch (e) {
        fail(e);
    }
    _rpCheckRunning();
    _rpScanPoll();
}

async function _rpLoadSummary() {
    const r = await fetch('/debrid_manager/api/repairs/summary');
    const d = await r.json();
    if (!d.success) throw new Error(d.error || 'Failed to load repair summary');
    _rpRenderSummary(d.health || {}, d.activity || {});
}

function _rpRenderSummary(health, activity) {
    const sum = key => Object.values(health).reduce((n, h) => n + ((h && h[key]) || 0), 0);
    const split = key => Object.entries(health)
        .map(([p, h]) => `${(h && h[key]) || 0} ${p}`).join(' · ');
    const set = (id, val, tip) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.textContent = val;
        if (tip) el.title = tip;
    };
    const broken = sum('broken');
    set('rp-stat-healthy', sum('healthy').toLocaleString(), split('healthy'));
    set('rp-stat-broken', broken.toLocaleString(), split('broken'));
    set('rp-stat-unknown', sum('unknown').toLocaleString(), split('unknown'));
    set('rp-stat-sent', (activity.sent_to_wanted || 0).toLocaleString());
    set('rp-stat-reinserted', (activity.reinserted || 0).toLocaleString());
    for (const id of ['rp-broken-badge', 'repairs-tab-badge']) {
        const b = document.getElementById(id);
        if (!b) continue;
        b.textContent = broken;
        b.style.display = broken > 0 ? 'inline-block' : 'none';
    }
}

// ── broken list ──
async function repairsViewBroken(forceOpen) {
    const list = document.getElementById('rp-broken-list');
    if (!forceOpen && list.style.display !== 'none') { list.style.display = 'none'; return; }
    const tbody = document.getElementById('rp-broken-tbody');
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#666;padding:20px 12px">Loading…</td></tr>';
    list.style.display = 'block';
    try {
        const r = await fetch('/debrid_manager/api/repairs/broken');
        const d = await r.json();
        _rpBrokenItems = (d.success && d.items) || [];
        if (!_rpBrokenItems.length) {
            tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#666;padding:20px 12px">Nothing is broken</td></tr>';
            return;
        }
        const unused = _rpBrokenItems.filter(i => !i.in_library && !i.is_ghost).length;
        const delAll = document.getElementById('rp-delete-unused-btn');
        if (delAll) {
            delAll.style.display = unused ? '' : 'none';
            document.getElementById('rp-unused-count').textContent = unused ? `(${unused})` : '';
        }
        tbody.innerHTML = _rpBrokenItems.map((i, idx) => {
            const bg = idx % 2 === 0 ? 'transparent' : 'rgba(128,128,128,0.04)';
            const files = Array.isArray(i.broken_files) ? i.broken_files : [];
            const tip = _esc(files.map(f => (f && f.file_name ? f.file_name : '?') + (f && f.reason ? ' — ' + f.reason : '')).join('\n'));
            const count = i.broken_count || files.length || '?';
            let action;
            if (!i.in_library && !i.is_ghost) {
                action = `<button onclick="repairsDeleteUnused(${idx}, this)" class="un-btn un-btn-sm" style="color:#ef4444" title="No library item uses this: delete it from the mount${i.protocol === 'debrid' ? ' and your debrid account' : ''}"><i class="fa-solid fa-trash"></i> Delete</button>`;
            } else if (i.is_ghost) {
                action = `<button onclick="repairsDeleteGhostSingle(${_jsArg(i.entry_name)}, this)" class="un-btn un-btn-sm" style="color:#f59e0b;border-color:#f59e0b" title="Not on the mount any more: remove its health record"><i class="fa-solid fa-ghost"></i> Delete</button>`;
            } else if (i.readd) {
                action = `<button onclick="repairsFix(${idx}, this, true)" class="un-btn un-btn-sm" title="The debrid link is missing: add the same torrent again">Re-add</button>`
                       + ` <button onclick="repairsFix(${idx}, this, false)" class="un-btn un-btn-sm" title="Send back to Wanted for a different release">Send to Wanted</button>`;
            } else {
                action = `<button onclick="repairsFix(${idx}, this, false)" class="un-btn un-btn-sm" title="Send back to Wanted for a different release">Send to Wanted</button>`;
            }
            return `<tr style="border-bottom:1px solid var(--border-color,#2a2a2a);background:${bg};${i.is_ghost ? 'opacity:0.5' : ''}">
                <td style="padding:8px 12px">${_rpTag(i.protocol)}</td>
                <td style="padding:8px 12px;font-weight:500;word-break:break-word">${_esc(i.entry_name || '—')}</td>
                <td style="padding:8px 12px;font-size:12px;color:#aaa">${i.in_library || i.is_ghost
                    ? _esc((i.reason || '—').replace(/_/g, ' '))
                    : `<span style="color:#ffaa44;cursor:help" title="${_esc('Mount says: ' + (i.reason || 'broken').replace(/_/g, ' '))}">Not in library</span>`}</td>
                <td style="padding:8px 12px;color:#ff4444;font-weight:600;text-align:right;white-space:nowrap" title="${tip}">${_esc(String(count))}</td>
                <td style="padding:8px 12px;text-align:center;white-space:nowrap">${action}</td>
            </tr>`;
        }).join('');
    } catch (e) {
        tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;color:#f87171;padding:20px 12px">Failed to load: ${_esc(e.message)}</td></tr>`;
    }
}

const _RP_RESULT_TEXT = {
    sent_to_wanted: 'Sent back to Wanted',
    reinserted: 'Re-added to the debrid',
    waiting: 'Already sent back; waiting for a replacement',
    unused_file: 'No library item plays this file; hidden on the mount',
    not_found: 'No library item plays this',
    orphan_removed: 'No library item plays this; removed from the mount',
    ambiguous: 'Could not tell which item plays this; left alone',
    kept_shared: 'Left alone: other episodes still use this torrent',
    skipped_junk_source: 'Junk file (sample or wrong size); not repaired',
    not_clyde: "Not added by Clyde (another app uses it); left alone",
};

async function repairsFix(idx, btn, readd) {
    const item = _rpBrokenItems[idx];
    if (!item) return;
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '…';
    try {
        const r = await fetch('/debrid_manager/api/repairs/fix', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                protocol: item.protocol, entry_name: item.entry_name, info_hash: item.info_hash,
                broken_files: item.broken_files || [], job_id: item.job_id || '', readd: !!readd,
            }),
        });
        const d = await r.json();
        if (!d.success) throw new Error(d.error || 'failed');
        const res = d.result || {};
        // Usenet answers with the loop summary, debrid with one outcome.
        const summary = res.summary || null;
        const outcome = summary
            ? (summary.sent_to_wanted ? 'sent_to_wanted' : Object.keys(_RP_RESULT_TEXT).find(k => summary[k]) || '')
            : res.outcome;
        const ok = ['sent_to_wanted', 'reinserted', 'unused_file', 'orphan_removed', 'waiting'].includes(outcome);
        btn.textContent = ok ? '✓' : '✗';
        btn.style.color = ok ? '#4caf50' : '#ffaa44';
        _rpStatus(_RP_RESULT_TEXT[outcome] || res.message || outcome || 'Nothing changed');
        setTimeout(() => { repairsViewBroken(true); _rpLoadSummary().catch(() => {}); repairsLoadActivity(); }, 1500);
    } catch (e) {
        btn.textContent = orig;
        btn.disabled = false;
        alert('Repair failed: ' + e.message);
    }
}

// ── broken releases no library item uses ──
async function repairsDeleteUnused(idx, btn) {
    const one = idx === null ? null : _rpBrokenItems[idx];
    const what = one ? `"${one.entry_name}"` : 'every broken release that no library item uses';
    if (!confirm(`Delete ${what}?\n\nIt is removed from the mount${(!one || one.protocol === 'debrid') ? ' and your debrid account' : ''}. ` +
                 'Clyde checks again first and keeps anything a library item still uses.')) return;
    btn.disabled = true;
    try {
        const body = one ? {protocol: one.protocol, entry_name: one.entry_name, info_hash: one.info_hash} : {all: true};
        const d = await (await fetch('/debrid_manager/api/repairs/delete_unused', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
        })).json();
        _rpStatus((d.message || d.error || 'Done') + (d.kept && d.kept.length ? ' — kept: ' + d.kept.join('; ') : ''));
        repairsViewBroken(true);
        _rpLoadSummary().catch(() => {});
        repairsLoadActivity();
    } catch (e) {
        alert('Delete failed: ' + e.message);
    } finally { btn.disabled = false; }
}

// ── repair now ──
async function repairsRun() {
    const btn = document.getElementById('rp-run-btn');
    btn.disabled = true;
    btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Starting…';
    try {
        const r = await fetch('/debrid_manager/api/repairs/run', {method: 'POST'});
        const d = await r.json();
        if (d.success) {
            _rpStatus('Repair running…');
            _rpPollRun();
        } else {
            _rpStatus(d.message || 'A repair is already running');
            _rpPollRun();
        }
    } catch (e) {
        _rpResetRunBtn();
        alert('Could not start the repair: ' + e.message);
    }
}

function _rpResetRunBtn() {
    const btn = document.getElementById('rp-run-btn');
    if (!btn) return;
    btn.disabled = false;
    btn.innerHTML = `<i class="fa-solid fa-wrench" style="color:${_RP_ORANGE}"></i> Repair Now`;
}

async function _rpCheckRunning() {
    try {
        const d = await (await fetch('/debrid_manager/api/repairs/progress')).json();
        if (d.is_running) { _rpStatus('Repair running…'); _rpPollRun(); }
    } catch (e) { /* ignore */ }
}

function _rpSummaryText(summary) {
    const parts = [];
    let busy = false;
    for (const [protocol, s] of Object.entries(summary || {})) {
        if (!s) continue;
        if (s.skipped === 'already_running') { busy = true; continue; }
        if (s.skipped === 'cache_problem') return "Nothing repaired: cli_mount can't write to its cache, so good files can look broken.";
        const bits = [];
        if (s.sent_to_wanted) bits.push(`${s.sent_to_wanted} sent to Wanted`);
        if (s.reinserted) bits.push(`${s.reinserted} re-added`);
        if (s.waiting) bits.push(`${s.waiting} already waiting`);
        if (s.ambiguous) bits.push(`${s.ambiguous} unclear`);
        if (s.errors) bits.push(`${s.errors} errors`);
        parts.push(`${protocol}: ${bits.length ? bits.join(', ') : 'nothing broken'}`);
    }
    if (busy && !parts.length) return 'The automatic repair was already running; its results are in the log below.';
    return 'Done — ' + (parts.join(' · ') || 'nothing broken');
}

function _rpPollRun() {
    const btn = document.getElementById('rp-run-btn');
    if (btn) { btn.disabled = true; btn.innerHTML = `<i class="fa-solid fa-spinner fa-spin" style="color:${_RP_ORANGE}"></i> Repairing…`; }
    clearTimeout(_rpRunPollTimer);
    _rpRunPollTimer = setTimeout(async () => {
        try {
            const d = await (await fetch('/debrid_manager/api/repairs/progress')).json();
            if (d.is_running) { _rpPollRun(); return; }
            _rpResetRunBtn();
            if (d.status === 'error') _rpStatus('Error: ' + (d.error || 'unknown'));
            else if (d.status === 'done') _rpStatus(_rpSummaryText(d.summary));
            _rpLoadSummary().catch(() => {});
            repairsLoadActivity();
        } catch (e) { _rpResetRunBtn(); }
    }, 3000);
}

// ── health scan ──
async function repairsTriggerScan(full) {
    const btn = document.getElementById('rp-scan-btn');
    btn.disabled = true;
    btn.innerHTML = `<i class="fa-solid fa-rotate fa-spin" style="color:${_RP_ORANGE}"></i> Starting…`;
    try {
        const d = await (await fetch('/debrid_manager/api/repairs/scan' + (full ? '?full=true' : ''), {method: 'POST'})).json();
        btn.disabled = false;
        if (!d.success) { _rpSetScanning(false); alert(d.error || 'The scan did not start'); return; }
        _rpStatus(d.message || '');
        _rpScanPoll();
    } catch (e) { btn.disabled = false; _rpSetScanning(false); }
}

function _rpSetScanning(scanning) {
    const btn = document.getElementById('rp-scan-btn');
    if (!btn) return;
    _rpShow('rp-scan-select', !scanning);
    _rpShow('rp-scan-chevron', !scanning);
    if (scanning) {
        btn.style.paddingRight = '';
        btn.onclick = repairsStopScan;
        btn.innerHTML = `<i class="fa-solid fa-rotate fa-spin" style="color:${_RP_ORANGE}"></i> Scanning… <i class="fa-solid fa-stop" style="color:#ef4444;margin-left:4px;font-size:0.8em"></i>`;
    } else {
        btn.style.paddingRight = '28px';
        btn.onclick = () => repairsTriggerScan(false);
        btn.innerHTML = `<i class="fa-solid fa-rotate" style="color:${_RP_ORANGE}"></i> Run Health Scan`;
    }
}

async function repairsStopScan() {
    try {
        const d = await (await fetch('/debrid_manager/api/repairs/scan/stop', {method: 'POST'})).json();
        if (!d.success) alert('Could not stop the scan: ' + (d.error || 'unknown error'));
    } catch (e) { /* the poll below settles the button */ }
    _rpScanPoll();
}

async function _rpScanPoll() {
    clearTimeout(_rpScanPollTimer);
    try {
        const d = await (await fetch('/debrid_manager/api/repairs/scan/status')).json();
        _rpSetScanning(!!d.is_scanning);
        if (d.is_scanning) {
            _rpLoadSummary().catch(() => {});
            _rpScanPollTimer = setTimeout(_rpScanPoll, 3000);
        }
    } catch (e) { _rpSetScanning(false); }
}

// ── ghosts (debrid health records whose torrent left the mount) ──
async function repairsDeleteGhostEntries() {
    if (!confirm('Delete ghost entries?\n\nThis removes health records of debrid torrents that are no longer on the mount. Torrents that are on the mount are not touched.')) return;
    const btn = document.getElementById('rp-delete-ghosts-btn');
    btn.disabled = true;
    try {
        const d = await (await fetch('/debrid_manager/api/debrid/repair/delete_ghost_entries', {method: 'POST'})).json();
        _rpStatus(d.success ? d.message : 'Failed: ' + (d.error || 'unknown error'));
        _rpLoadSummary().catch(() => {});
    } finally { btn.disabled = false; }
}

async function repairsDeleteGhostSingle(entryName, btn) {
    btn.disabled = true;
    try {
        const d = await (await fetch('/debrid_manager/api/debrid/repair/delete_ghost_single', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({entry_name: entryName}),
        })).json();
        if (d.success) btn.closest('tr').remove();
        else { btn.disabled = false; alert('Failed: ' + (d.error || 'unknown error')); }
    } catch (e) { btn.disabled = false; }
}

// ── repair log ──
const _RP_OUTCOMES = {
    sent_to_wanted:      ['Sent to Wanted', '#ff6b35'],
    reinserted:          ['Re-added', '#a78bfa'],
    not_found:           ['Not in library', '#888'],
    not_clyde:           ["Not Clyde's", '#666'],
    orphan_removed:      ['Removed (unused)', '#888'],
    ambiguous:           ['Skipped (unclear)', '#ffaa44'],
    kept_shared:         ['Kept (shared)', '#888'],
    skipped_junk_source: ['Junk', '#888'],
    unused_file:         ['Unused file', '#888'],
    // Rows from before repairs went through Wanted.
    replaced:            ['Replaced', '#00d4aa'],
    plex_deleted:        ['Sent to Wanted', '#ff6b35'],
    no_replacement:      ['No replacement', '#ff4444'],
    submission_failed:   ['Submit failed', '#ff4444'],
    skipped_max_attempts:['Gave up', '#ff4444'],
    manual_retry:        ['Retried', '#4488ff'],
    cancelled:           ['Cancelled', '#888'],
    error:               ['Error', '#ff4444'],
};

const _RP_TRIGGERS = {
    auto_detected: "Found by the mount's health check",
    scheduled: 'Scheduled repair',
    manual: 'Started by hand',
    manual_single: 'Started by hand',
    debrid_repair: 'Debrid repair',
};

function _rpOutcomeTip(r) {
    const lines = ['Trigger: ' + (_RP_TRIGGERS[r.triggered_by] || r.triggered_by || 'unknown')];
    if (r.outcome === 'sent_to_wanted') {
        if (r.replacement_title) lines.push('Reason: ' + r.replacement_title);
        if (r.current_replacement_title) lines.push('Replaced by: ' + r.current_replacement_title);
        else if (r.current_item_state) lines.push('Now: ' + r.current_item_state + ' (the old file plays until a replacement is collected)');
    } else if (_RP_RESULT_TEXT[r.outcome]) {
        lines.push(_RP_RESULT_TEXT[r.outcome]);
        if (r.outcome === 'skipped_junk_source' && r.replacement_title) lines.push('Reason: ' + r.replacement_title);
    }
    return lines.join('\n');
}

async function repairsLoadActivity() {
    _rpActivityOffset = 0;
    await _rpFetchActivity();
}

function repairsActivityPage(dir) {
    _rpActivityOffset = Math.max(0, _rpActivityOffset + dir * _rpActivityLimit);
    _rpFetchActivity();
}

async function repairsClearActivity() {
    const source = document.getElementById('rp-source-select')?.value || '';
    const which = source ? source + ' ' : '';
    if (!confirm(`Clear the ${which}repair log?\n\nOnly the log is cleared; no files, library items or media-server entries change. Repair still remembers what it did this week (a torrent already re-added is not re-added again).`)) return;
    try {
        const d = await (await fetch('/debrid_manager/api/repairs/activity/clear' + (source ? `?source=${source}` : ''), {method: 'POST'})).json();
        if (!d.success) throw new Error(d.error || 'unknown error');
        repairsLoadActivity();
    } catch (e) { alert('Could not clear the log: ' + e.message); }
}

async function repairsSendToWanted(btn) {
    if (!confirm('Send this item back to Wanted? It keeps its current file until a replacement is collected.')) return;
    btn.disabled = true;
    try {
        const d = await (await fetch('/debrid_manager/api/repairs/send_to_wanted', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({item_id: btn.dataset.itemId, broken_nzb_id: btn.dataset.brokenId || ''}),
        })).json();
        if (!d.success) throw new Error((d.result && d.result.message) || d.error || 'unknown error');
        repairsLoadActivity();
    } catch (e) { btn.disabled = false; alert('Could not send it back: ' + e.message); }
}

async function _rpFetchActivity() {
    const container = document.getElementById('rp-activity-container');
    const pagination = document.getElementById('rp-activity-pagination');
    if (!container) return;
    const source = document.getElementById('rp-source-select')?.value || '';
    const outcome = document.getElementById('rp-outcome-select')?.value || '';
    let url = `/debrid_manager/api/repairs/activity?limit=${_rpActivityLimit}&offset=${_rpActivityOffset}`;
    if (source) url += `&source=${source}`;
    if (outcome) url += `&outcome=${outcome}`;
    try {
        const d = await (await fetch(url)).json();
        if (!d.success) throw new Error(d.error || 'failed');
        _rpActivityTotal = d.total || 0;
        _rpRenderActivity(d.rows || [], container, pagination);
    } catch (e) {
        container.innerHTML = `<p style="color:#f87171;padding:20px 0">Failed to load the log: ${_esc(e.message)}</p>`;
    }
}

function _rpRenderActivity(rows, container, pagination) {
    if (!rows.length) {
        container.innerHTML = '<p style="color:var(--text-secondary,#666);padding:20px 0">Nothing logged yet.</p>';
        if (pagination) pagination.style.display = 'none';
        return;
    }
    let html = `<table style="width:100%;border-collapse:collapse;font-size:13px;table-layout:fixed">
        <thead><tr style="border-bottom:2px solid var(--border-color,#333);text-align:left">
            <th style="padding:8px 12px;color:var(--text-secondary,#888);font-weight:600;width:145px">Date / Time</th>
            <th style="padding:8px 12px;color:var(--text-secondary,#888);font-weight:600;width:80px">Type</th>
            <th style="padding:8px 12px;color:var(--text-secondary,#888);font-weight:600;width:200px">Title</th>
            <th style="padding:8px 12px;color:var(--text-secondary,#888);font-weight:600">Broken / Replaced by</th>
            <th style="padding:8px 12px;color:var(--text-secondary,#888);font-weight:600;width:170px">Outcome</th>
        </tr></thead><tbody>`;
    rows.forEach((r, idx) => {
        const bg = idx % 2 === 0 ? 'transparent' : 'rgba(128,128,128,0.04)';
        const time = r.updated_at || r.created_at;
        const ts = time ? new Date(time + (time.endsWith('Z') ? '' : 'Z')).toLocaleString() : '—';
        const ep = r.season_number ? `<br><span style="font-size:11px;color:#888">S${String(r.season_number).padStart(2, '0')}E${String(r.episode_number || 0).padStart(2, '0')}</span>` : '';
        const [label, color] = _RP_OUTCOMES[r.outcome] || [r.outcome || '—', '#888'];
        const broken = r.broken_nzb_title || r.broken_nzb_id || '—';
        const replacedBy = r.outcome === 'sent_to_wanted' ? r.current_replacement_title
            : (r.outcome === 'replaced' ? r.replacement_title : '');
        const brokenCell = `<div style="font-size:12px;color:#888;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${_esc(broken)}">${_esc(broken)}</div>`
            + (replacedBy ? `<div style="font-size:12px;color:#00d4aa;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${_esc(replacedBy)}">${_esc(replacedBy)}</div>` : '');
        let status = '';
        if (r.outcome === 'sent_to_wanted') {
            status = r.current_replacement_title
                ? '<div style="font-size:11px;color:#00d4aa">replaced</div>'
                : (r.current_item_state ? `<div style="font-size:11px;color:#888">now ${_esc(r.current_item_state)}</div>` : '');
        }
        const sendBtn = (r.item_id && ['ambiguous', 'skipped_junk_source', 'skipped_max_attempts', 'no_replacement', 'submission_failed'].includes(r.outcome))
            ? ` <button class="un-btn un-btn-sm" data-item-id="${_esc(r.item_id)}" data-broken-id="${_esc(r.broken_nzb_id || '')}" onclick="repairsSendToWanted(this)" title="Send back to Wanted for a different release">Send to Wanted</button>`
            : '';
        html += `<tr style="border-bottom:1px solid var(--border-color,#2a2a2a);background:${bg}">
            <td style="padding:8px 12px;white-space:nowrap;font-family:monospace;font-size:11px;color:var(--text-secondary,#888)">${ts}</td>
            <td style="padding:8px 12px">${_rpTag(_rpProtocolOf(r))}</td>
            <td style="padding:8px 12px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${_esc(r.title || '')}">${_esc(r.title || '—')}${ep}</td>
            <td style="padding:8px 12px;overflow:hidden">${brokenCell}</td>
            <td style="padding:8px 12px"><span style="color:${color};font-weight:600;font-size:12px;cursor:help" title="${_esc(_rpOutcomeTip(r))}">${_esc(label)}</span>${status}${sendBtn}</td>
        </tr>`;
    });
    container.innerHTML = html + '</tbody></table>';

    const pages = Math.ceil(_rpActivityTotal / _rpActivityLimit);
    if (!pagination) return;
    if (pages > 1) {
        pagination.style.display = 'flex';
        document.getElementById('rp-activity-info').textContent =
            `Page ${Math.floor(_rpActivityOffset / _rpActivityLimit) + 1} of ${pages} (${_rpActivityTotal} events)`;
        document.getElementById('rp-prev-btn').disabled = _rpActivityOffset === 0;
        document.getElementById('rp-next-btn').disabled = _rpActivityOffset + _rpActivityLimit >= _rpActivityTotal;
    } else {
        pagination.style.display = 'none';
    }
}

// ── ACTIVE FILES WIDGET ────────────────────────────────────────────────────
var _afTimer = null;

function afFmtDuration(seconds) {
    if (!seconds || seconds < 0) return '0s';
    if (seconds < 60) return seconds + 's';
    const m = Math.floor(seconds / 60), s = seconds % 60;
    if (m < 60) return m + 'm ' + s + 's';
    const h = Math.floor(m / 60), mm = m % 60;
    return h + 'h ' + mm + 'm';
}

function afFmtSize(bytes) {
    if (!bytes) return '—';
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1048576) return (bytes/1024).toFixed(1) + ' KB';
    if (bytes < 1073741824) return (bytes/1048576).toFixed(1) + ' MB';
    return (bytes/1073741824).toFixed(2) + ' GB';
}

function afFmtSpeed(bytesPerSec) {
    if (!bytesPerSec) return '';
    return ' · ' + afFmtSize(bytesPerSec) + '/s';
}

async function afLoad() {
    try {
        const r = await fetch('/debrid_manager/api/active_files');
        const d = await r.json();
        if (!d.success) { console.warn('[ActiveFiles]', d.error); return; }

        const list = document.getElementById('af-list');
        const badge = document.getElementById('af-count-badge');
        const empty = document.getElementById('af-empty');
        if (!list) return;

        const now = Math.floor(Date.now() / 1000);
        const items = [];

        // DFS / WebDAV streams
        for (const s of (d.dfs_streams || [])) {
            const dur = s.started_at ? Math.max(0, now - s.started_at) : 0;
            items.push({
                mode: 'dfs',
                name: s.file_name || s.entry_name,
                entryName: s.entry_name,
                source: s.source || 'dfs',
                size: s.file_size,
                durationSeconds: dur,
                cliDebridId: s.cli_debrid_id,
                cliDebridIds: s.cli_debrid_ids || {},
                speed: 0,
                progress: 0,
            });
        }

        // Rclone transfers are omitted — in rclone mode the same file already
        // appears as a DFS/NZB/torrent stream above, so showing both is redundant.
        if (false) for (const t of (d.rclone_transfers || [])) {
            items.push({
                mode: 'rclone',
                name: t.name || '—',
                entryName: t.entry_name || '',
                source: 'rclone',
                size: t.size,
                durationSeconds: 0,
                cliDebridId: null, // not available in rclone mode — delete uses entry_name
                speed: t.speed || 0,
                progress: t.progress || 0,
                bytesTransferred: t.bytes,
            });
        }

        const count = items.length;
        badge.textContent = count;
        badge.className = 'af-count-badge' + (count ? ' af-has-items' : '');

        // Keep existing rows to avoid flicker — rebuild only if count changed
        const existingRows = list.querySelectorAll('.af-item');
        if (existingRows.length !== count || count === 0) {
            list.innerHTML = '';
            if (empty) list.appendChild(empty);
        }

        if (count === 0) {
            if (empty) empty.style.display = '';
            return;
        }
        if (empty) empty.style.display = 'none';

        // Rebuild rows
        const newRows = [];
        for (const item of items) {
            const srcClass = item.source === 'nzb' ? 'af-source-nzb'
                           : item.source === 'torrent' ? 'af-source-torrent'
                           : 'af-source-rclone';
            const srcLabel = item.source.toUpperCase();
            const dur = item.durationSeconds > 0 ? afFmtDuration(item.durationSeconds) : '';
            const sz = afFmtSize(item.size);
            const spd = afFmtSpeed(item.speed);
            const prog = item.progress > 0 ? `<div class="af-progress-bar"><div class="af-progress-fill" style="width:${Math.min(100,item.progress)}%"></div></div>` : '';
            const canDelete = item.cliDebridId != null || item.entryName;
            // Only the episode being played goes back; the rest of a pack keeps playing.
            const delBtn = canDelete
                ? `<button class="af-del-btn" data-id="${escHtml(String(item.cliDebridId ?? ''))}" data-entry="${escHtml(item.entryName||'')}" onclick="afDelete(this)" title="Send this episode back to Wanted for a different release">Replace</button>`
                : '';

            const div = document.createElement('div');
            div.className = 'af-item';
            div.innerHTML = `
                <div class="af-item-info">
                    <div class="af-item-name" title="${escHtml(item.name)}">${escHtml(item.name)}</div>
                    <div class="af-item-meta">
                        <span class="af-source-badge ${srcClass}">${srcLabel}</span>
                        ${dur ? `<span class="af-duration">⏱ ${dur}</span>` : ''}
                        ${sz !== '—' ? `<span class="af-size">${sz}</span>` : ''}
                        ${spd ? `<span class="af-size">${spd.trim()}</span>` : ''}
                    </div>
                    ${prog}
                </div>
                ${delBtn}`;
            newRows.push(div);
        }

        // Replace content
        if (empty) empty.style.display = 'none';
        while (list.firstChild) list.removeChild(list.firstChild);
        newRows.forEach(r => list.appendChild(r));

    } catch (e) {
        console.warn('[ActiveFiles] fetch error:', e);
    }
}

async function afDelete(btn) {
    const entryName = btn.dataset.entry || '';
    const itemId = btn.dataset.id || '';
    if (!confirm('Send this item back to Wanted? It keeps playing until a replacement is collected. Other episodes in the same pack are not touched.')) return;
    btn.disabled = true;
    btn.textContent = '…';
    try {
        const r = await fetch('/debrid_manager/api/active_files/delete', {
            method: 'POST',
            headers: {'Content-Type':'application/json'},
            body: JSON.stringify({entry_name: entryName, cli_debrid_id: itemId || null}),
        });
        const d = await r.json();
        if (d.success) {
            afLoad();
        } else {
            btn.disabled = false;
            btn.textContent = 'Replace';
            alert('Could not send it back: ' + (d.error || 'unknown error'));
        }
    } catch (e) {
        btn.disabled = false;
        btn.textContent = 'Replace';
        alert('Could not send it back: ' + e.message);
    }
}

// Auto-refresh every 10s while the Repairs tab is visible
function afStartPolling() {
    afLoad();
    clearInterval(_afTimer);
    _afTimer = setInterval(() => { if (!document.hidden) afLoad(); }, 10000);
}
function afStopPolling() {
    clearInterval(_afTimer);
    _afTimer = null;
}
