// Page script for templates/debrid_manager.html.
// ── NIGHTLY REPAIR SCAN HISTORY (Repairs tab) ──
(function () {
    'use strict';

    // Three runs per page; the arrows page through older ones.
    const _RS_LIMIT = 3;
    let _rsOffset = 0;
    let _rsTotal = 0;
    let _rsLoaded = false;
    let _rsInFlight = null;
    let _rsChangingControl = false;

    const _RS_RESULT_META = {
        window_closed: { label: 'Window closed',     cls: 'rs-badge-window_closed' },
        finished:      { label: 'Library pass done', cls: 'rs-badge-finished' },
        running:       { label: 'Running',           cls: 'rs-badge-running' },
        paused:        { label: 'Paused',            cls: 'rs-badge-paused' },
        skipped:       { label: 'Skipped',           cls: 'rs-badge-skipped' },
        stopped:       { label: 'Stopped',           cls: 'rs-badge-stopped' },
        error:         { label: 'Error',             cls: 'rs-badge-error' },
    };

    function _rsEsc(s) {
        if (s == null) return '';
        return String(s)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function _rsToDate(epochSec) {
        if (epochSec == null || epochSec === '') return null;
        const n = Number(epochSec);
        if (!Number.isFinite(n) || n <= 0) return null;
        const d = new Date(n * 1000);
        return Number.isNaN(d.getTime()) ? null : d;
    }

    function _rsFmtDateTime(epochSec) {
        const d = _rsToDate(epochSec);
        return d ? d.toLocaleString() : '—';
    }

    function _rsRoots() {
        return Array.from(document.querySelectorAll('[data-rs-root]'));
    }

    function _rsSetLoading() {
        _rsRoots().forEach(root => {
            const c = root.querySelector('[data-rs="runs-container"]');
            if (c && !_rsLoaded) {
                c.innerHTML = '<p style="color:var(--text-secondary,#666);padding:14px 0;margin:0">Loading scan history…</p>';
            }
        });
    }

    function _rsRenderError(msg) {
        _rsRoots().forEach(root => {
            const c = root.querySelector('[data-rs="runs-container"]');
            const p = root.querySelector('[data-rs="pagination"]');
            if (c) {
                c.innerHTML = `<p style="color:var(--text-secondary,#666);padding:14px 0;margin:0">${_rsEsc(msg)}</p>`;
            }
            if (p) p.style.display = 'none';
        });
    }

    function _rsRenderStatus(root, st) {
        const runningEl = root.querySelector('[data-rs="running"]');
        if (runningEl) runningEl.style.display = st.running ? 'inline-flex' : 'none';

        const control = st.control?.action;
        const controlState = root.querySelector('[data-rs="control-state"]');
        const controlLabel = control === 'paused' ? 'Paused' : (control === 'skipped' ? 'Skipped' : '');
        controlState.hidden = !controlLabel;
        controlState.textContent = controlLabel && !st.window_open ? 'Next window skipped' : controlLabel;
        controlState.className = controlLabel ? 'rs-badge rs-badge-' + control : '';
        const controls = root.querySelector('[data-rs="controls"]');
        controls.replaceChildren();
        const addButton = (action, label) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'un-btn';
            button.textContent = label;
            button.disabled = _rsChangingControl;
            const windowStart = st.control?.window_start ?? st.target_window_start;
            button.addEventListener('click', () => _rsChangeControl(action, label, windowStart));
            controls.append(button);
        };
        if (st.window_open && control !== 'skipped') {
            if (control === 'paused') addButton('resume', 'Resume');
            else addButton('pause', 'Pause tonight');
            addButton('skip', 'Skip tonight');
        } else if (!st.window_open && st.configured) {
            if (control === 'skipped') addButton('unskip', 'Undo skip');
            else addButton('skip', 'Skip next window');
        }

        const windowEl = root.querySelector('[data-rs="window"]');
        if (windowEl) {
            if (st.configured && (st.window_start || st.window_end)) {
                const range = `${st.window_start || ''}\u2013${st.window_end || ''}`;
                const winStr = st.timezone ? `${range} ${st.timezone}` : range;
                const nextDt = !st.running ? _rsToDate(st.next_window_at) : null;
                const nextTip = nextDt ? ` title="${_rsEsc('Next window: ' + nextDt.toLocaleString())}"` : '';
                windowEl.innerHTML = `<span${nextTip}>Window: <strong style="color:var(--text,#e0e0e0);font-weight:500">${_rsEsc(winStr)}</strong></span>`;
            } else {
                windowEl.innerHTML = 'No repair window set &mdash; set one in <a href="/settings#library-files">Settings &rarr; Library &amp; Files &rarr; Repairs</a>';
            }
        }

        const covEl = root.querySelector('[data-rs="coverage"]');
        const sepEl = root.querySelector('[data-rs="sep"]');
        if (covEl) {
            const libTotal = Number(st.library_total) || 0;
            const checkedEver = Number(st.checked_ever) || 0;
            const oldestDt = _rsToDate(st.oldest_check_at);
            let covText = libTotal > 0 && libTotal >= checkedEver
                ? `${checkedEver.toLocaleString()} of ${libTotal.toLocaleString()} files checked`
                : `${checkedEver.toLocaleString()} files checked so far`;
            if (oldestDt) {
                covText += ` \u00b7 oldest check ${oldestDt.toLocaleDateString()}`;
            }
            covEl.textContent = covText;
            if (sepEl) sepEl.style.display = 'inline';
        }
    }

    function _rsRenderRuns(root, runs) {
        const container = root.querySelector('[data-rs="runs-container"]');
        const pagination = root.querySelector('[data-rs="pagination"]');
        if (!container) return;

        // 'all' (the Repairs tab) shows usenet and debrid under each total.
        const rootKind = root.getAttribute('data-rs-root');
        const protoKeys = rootKind === 'all' ? ['nzb', 'torrent'] : [rootKind === 'torrent' ? 'torrent' : 'nzb'];
        const protoLabels = {nzb: 'usenet', torrent: 'debrid'};

        if (!runs || runs.length === 0) {
            container.innerHTML = '<p style="color:var(--text-secondary,#666);padding:14px 0;margin:0">No nightly scan has run yet.</p>';
            if (pagination) pagination.style.display = 'none';
            return;
        }

        let html = `<table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
                <tr style="border-bottom:2px solid var(--border-color,#333);text-align:left;">
                    <th style="padding:8px 12px;white-space:nowrap;color:var(--text-secondary,#888);font-weight:600">Started</th>
                    <th style="padding:8px 12px;white-space:nowrap;color:var(--text-secondary,#888);font-weight:600">Ended</th>
                    <th style="padding:8px 12px;white-space:nowrap;color:var(--text-secondary,#888);font-weight:600">Result</th>
                    <th style="padding:8px 12px;white-space:nowrap;color:var(--text-secondary,#888);font-weight:600;text-align:right">Checked</th>
                    <th style="padding:8px 12px;white-space:nowrap;color:var(--text-secondary,#888);font-weight:600;text-align:right">Broken</th>
                    <th style="padding:8px 12px;white-space:nowrap;color:var(--text-secondary,#888);font-weight:600;text-align:right">Left</th>
                </tr>
            </thead>
            <tbody>`;

        runs.forEach((r, idx) => {
            const bg = idx % 2 === 0 ? 'transparent' : 'rgba(128,128,128,0.04)';
            const started = _rsEsc(_rsFmtDateTime(r.started_at));
            const ended = _rsEsc(_rsFmtDateTime(r.ended_at));

            const statusKey = String(r.status || '');
            const meta = Object.hasOwn(_RS_RESULT_META, statusKey) ? _RS_RESULT_META[statusKey] : {
                label: statusKey || '—',
                cls: 'rs-badge-other',
            };
            const msg = r.message ? String(r.message) : '';
            const badgeTip = msg ? ` title="${_rsEsc(msg)}" style="cursor:help"` : '';
            const resultBadge = `<span class="rs-badge ${meta.cls}"${badgeTip}>${_rsEsc(meta.label)}</span>`;

            const bp = (r.by_protocol && typeof r.by_protocol === 'object') ? r.by_protocol : {};
            const pStats = protoKeys
                .map(k => [k, (bp[k] && typeof bp[k] === 'object') ? bp[k] : null])
                .filter(([, v]) => v);
            const nzbStats = (bp.nzb && typeof bp.nzb === 'object') ? bp.nzb : null;
            const torStats = (bp.torrent && typeof bp.torrent === 'object') ? bp.torrent : null;

            const tipParts = [];
            if (r.total != null) tipParts.push(`Total listed: ${Number(r.total || 0).toLocaleString()}`);
            if (nzbStats) {
                tipParts.push(`Usenet: ${Number(nzbStats.checked || 0).toLocaleString()} checked, ${Number(nzbStats.broken || 0).toLocaleString()} broken`);
            }
            if (torStats) {
                tipParts.push(`Debrid: ${Number(torStats.checked || 0).toLocaleString()} checked, ${Number(torStats.broken || 0).toLocaleString()} broken`);
            }
            const protoTipAttr = tipParts.length ? ` title="${_rsEsc(tipParts.join(' \u00b7 '))}"` : '';

            const checkedNum = Number(r.checked || 0).toLocaleString();
            const checkedSub = pStats.length
                ? `<span class="rs-proto-sub">${pStats.map(([k, v]) => `${Number(v.checked || 0).toLocaleString()} ${_rsEsc(protoLabels[k])}`).join(' · ')}</span>`
                : '';

            const brokenVal = Number(r.broken || 0);
            const brokenColor = brokenVal > 0 ? '#ff6b6b' : 'var(--text-secondary,#888)';
            const brokenWeight = brokenVal > 0 ? '600' : '400';
            const brokenSub = pStats.length
                ? `<span class="rs-proto-sub">${pStats.map(([k, v]) => `${Number(v.broken || 0).toLocaleString()} ${_rsEsc(protoLabels[k])}`).join(' · ')}</span>`
                : '';

            const leftText = r.remaining != null ? Number(r.remaining).toLocaleString() : '—';

            html += `<tr style="border-bottom:1px solid var(--border-color,#2a2a2a);background:${bg};">
                <td style="padding:8px 12px;white-space:nowrap;font-family:monospace;font-size:11px;color:var(--text-secondary,#888)">${started}</td>
                <td style="padding:8px 12px;white-space:nowrap;font-family:monospace;font-size:11px;color:var(--text-secondary,#888)">${ended}</td>
                <td style="padding:8px 12px;white-space:nowrap">${resultBadge}</td>
                <td style="padding:8px 12px;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums"${protoTipAttr}>${_rsEsc(checkedNum)}${checkedSub}</td>
                <td style="padding:8px 12px;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums"${protoTipAttr}><span style="color:${brokenColor};font-weight:${brokenWeight}">${_rsEsc(brokenVal.toLocaleString())}</span>${brokenSub}</td>
                <td style="padding:8px 12px;white-space:nowrap;text-align:right;font-variant-numeric:tabular-nums;color:var(--text-secondary,#aaa)">${_rsEsc(leftText)}</td>
            </tr>`;
        });

        html += '</tbody></table>';
        container.innerHTML = html;

        const totalPages = Math.ceil(_rsTotal / _RS_LIMIT);
        const currentPage = Math.floor(_rsOffset / _RS_LIMIT) + 1;
        if (pagination) {
            if (totalPages > 1) {
                pagination.style.display = 'flex';
                const infoEl = root.querySelector('[data-rs="page-info"]');
                const prevBtn = root.querySelector('[data-rs="prev-btn"]');
                const nextBtn = root.querySelector('[data-rs="next-btn"]');
                if (infoEl) infoEl.textContent = `Page ${currentPage} of ${totalPages} (${_rsTotal.toLocaleString()} runs)`;
                if (prevBtn) prevBtn.disabled = _rsOffset === 0;
                if (nextBtn) nextBtn.disabled = _rsOffset + _RS_LIMIT >= _rsTotal;
            } else {
                pagination.style.display = 'none';
            }
        }
    }

    function _rsRenderPayload(data) {
        _rsTotal = Number(data.total) || 0;
        const st = (data.status && typeof data.status === 'object') ? data.status : {};
        const runs = Array.isArray(data.runs) ? data.runs : [];
        _rsRoots().forEach(root => {
            _rsRenderStatus(root, st);
            _rsRenderRuns(root, runs);
        });
    }

    function repairScanFetch() {
        if (_rsInFlight || !_rsRoots().length) return _rsInFlight;
        _rsSetLoading();
        _rsInFlight = _rsLoadHistory().finally(() => { _rsInFlight = null; });
        return _rsInFlight;
    }

    async function _rsLoadHistory() {
        try {
            const url = `/debrid_manager/api/repair/scan/runs?limit=${_RS_LIMIT}&offset=${_rsOffset}`;
            const r = await fetch(url);
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const d = await r.json();
            if (!d || !d.success) throw new Error((d && d.error) || 'Failed to load nightly scan history');
            _rsLoaded = true;
            _rsRenderPayload(d);
        } catch (e) {
            console.warn('[RepairScan] load error:', e);
            _rsRenderError('Nightly scan history unavailable.');
        }
    }

    async function _rsChangeControl(action, label, windowStart) {
        if (_rsChangingControl || (action === 'skip' && !window.confirm(label + '?'))) return;
        _rsChangingControl = true;
        const roots = _rsRoots();
        roots.forEach(root => {
            root.querySelector('[data-rs="control-error"]').textContent = '';
            root.querySelectorAll('[data-rs="controls"] button').forEach(button => { button.disabled = true; });
        });
        let status;
        try {
            const response = await fetch('/debrid_manager/api/repair/scan/control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action, window_start: windowStart }),
            });
            const data = await response.json();
            if (!response.ok || !data.success) throw new Error(data.error || 'Could not change the nightly scan.');
            status = data.status;
        } catch (error) {
            roots.forEach(root => {
                root.querySelector('[data-rs="control-error"]').textContent = error.message;
            });
        } finally {
            await _rsInFlight;
            if (status) {
                roots.forEach(root => _rsRenderStatus(root, status));
                _rsOffset = 0;
            }
            await repairScanFetch();
            _rsChangingControl = false;
            roots.forEach(root => {
                root.querySelectorAll('[data-rs="controls"] button').forEach(button => { button.disabled = false; });
            });
        }
    }

    function repairScanRefresh() {
        if (_rsInFlight || _rsChangingControl) return;
        _rsOffset = 0;
        return repairScanFetch();
    }

    function repairScanPage(dir) {
        if (_rsInFlight || _rsChangingControl) return;
        const offset = _rsOffset + dir * _RS_LIMIT;
        if (offset < 0 || offset >= _rsTotal) return;
        _rsOffset = offset;
        return repairScanFetch();
    }

    window.repairScanRefresh = repairScanRefresh;
    window.repairScanPage = repairScanPage;
    window.repairScanLoad = repairScanFetch;

    // Load when the Repairs tab opens (including the initial dmOpenInitialTab() click).
    document.querySelectorAll('.dm-tab[data-tab="repairs"]').forEach(btn => {
        btn.addEventListener('click', () => repairScanFetch());
    });
})();
