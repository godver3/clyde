// State history popup for media items: state changes, grabs and why each
// release won (GET /database/item_history/<id>, database/state_history.py).
// Used by the Database page and the Library show and movie pages.
//
// window.showItemHistory(ids, heading): ids is one item id or a list (an
// episode's versions); each item gets its own section.
(function () {
    const esc = value => String(value ?? '').replace(/[&<>"']/g,
        c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
    const when = value => {
        const date = new Date(value);
        return isNaN(date) ? esc(value) : esc(date.toLocaleString());
    };
    const num = v => (typeof v === 'number' ? (Math.round(v * 100) / 100).toString() : esc(v));
    const label = key => key.replace(/_breakdown$/, '').replace(/_score$/, '').replace(/_/g, ' ');

    function grabWhy(d) {
        if (!d) return '';
        const parts = Object.entries(d.score_parts || {})
            .filter(([k, v]) => typeof v === 'number' && k !== 'total_score')
            .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, 8)
            .map(([k, v]) => `${esc(label(k))} ${num(v)}`).join(', ');
        const prefs = ['preferred_filter_in_breakdown', 'preferred_filter_out_breakdown']
            .filter(k => d.score_parts && d.score_parts[k])
            .map(k => `${esc(label(k))}: ${esc(Object.keys(d.score_parts[k]).join(', '))}`).join('; ');
        const list = (items, fn) => items && items.length
            ? `<ul style="margin:2px 0 4px 16px;padding:0">${items.map(fn).join('')}</ul>` : '';
        const rank = d.winner_rank > 1
            ? `<div>Ranked #${d.winner_rank}: the higher-ranked releases were passed over (not cached or failed).</div>` : '';
        const more = (d.rejected_total || 0) > (d.rejected || []).length
            ? `<div>...and ${d.rejected_total - d.rejected.length} more rejected.</div>` : '';
        return `<details style="margin:2px 0 6px 0"><summary style="cursor:pointer">Why this release</summary>` +
            (d.considered ? `<div>${d.considered} releases considered.</div>` : '') + rank +
            (parts ? `<div>Score parts: ${parts}</div>` : '') + (prefs ? `<div>${prefs}</div>` : '') +
            (d.runners_up && d.runners_up.length ? '<div>Next best:</div>' : '') +
            list(d.runners_up, r => `<li>${esc(r.title)} <span style="opacity:.7">(score ${num(r.score)}${r.source ? ', ' + esc(r.source) : ''})</span></li>`) +
            (d.rejected && d.rejected.length ? '<div>Rejected:</div>' : '') +
            list(d.rejected, r => `<li>${esc(r.title)} <span style="opacity:.7">: ${esc(r.reason)}</span></li>`) + more +
            `</details>`;
    }

    function itemSection(data) {
        // One stacked entry per change: the change and time on one line, who/why
        // underneath. A 4-column table wrapped into tall rows in the narrow popup.
        let lastVersion = null;
        const rows = data.history.map((h, i) => {
            const version = h.version || '';
            const showVersion = version && (i === 0 ? false : version !== lastVersion);
            lastVersion = version || lastVersion;
            return `<div class="ih-row">` +
                `<div class="ih-line"><span class="ih-change">${esc(h.old_state || 'new')} &rarr; <b>${esc(h.new_state || '')}</b>` +
                (showVersion ? ` <span class="ih-chip">${esc(version)}</span>` : '') + `</span>` +
                `<span class="ih-when">${when(h.changed_at)}</span></div>` +
                (h.reason ? `<div class="ih-why">${esc(h.reason)}</div>` : '') + `</div>`;
        }).join('');
        const table = rows
            ? `<div class="ih-list">${rows}</div>`
            : `<div style="font-size:12px;opacity:.8">No state changes recorded yet.</div>`;
        const grabs = (data.grabs || []).map(g =>
            `<div style="padding:4px 0;border-top:1px solid rgba(128,128,128,.25)">` +
            `<div><b>${esc(g.release_title || '')}</b></div>` +
            `<div style="opacity:.8">${when(g.grabbed_at)} · ${esc(g.source || '')}${g.indexer ? ' / ' + esc(g.indexer) : ''}` +
            `${g.score != null ? ' · score ' + num(g.score) : ''} · ${esc(g.trigger || '')} · ${esc(g.outcome || '')}` +
            `${g.outcome_reason ? ' (' + esc(g.outcome_reason) + ')' : ''}</div>` + grabWhy(g.decision) + `</div>`).join('');
        const grabsHtml = grabs
            ? `<div style="margin-top:10px;font-size:12px"><div style="font-weight:600;margin-bottom:4px">Grabs</div>${grabs}</div>` : '';
        return table + grabsHtml;
    }

    async function fetchHistory(id) {
        const response = await fetch(`/database/item_history/${encodeURIComponent(id)}`);
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error(data.error || response.statusText);
        return data;
    }

    window.showItemHistory = async function (ids, heading) {
        ids = (Array.isArray(ids) ? ids : String(ids).split(',')).map(String).map(s => s.trim()).filter(Boolean);
        if (!ids.length) return;
        let results;
        try {
            results = await Promise.all(ids.map(fetchHistory));
        } catch (err) {
            window.showPopup({ type: window.POPUP_TYPES.ERROR, title: 'State history', message: esc(err.message || 'Request failed') });
            return;
        }
        const sections = results.map(data => {
            const version = (data.history.find(h => h.version) || {}).version;
            const title = results.length > 1
                ? `<div style="font-weight:600;margin:10px 0 4px">${esc(version || 'Item')} <span style="opacity:.6;font-weight:400">(item ${esc(data.item_id)})</span></div>` : '';
            return title + itemSection(data);
        }).join('');
        const keptSince = results.map(r => r.kept_since).filter(Boolean).sort()[0];
        const since = keptSince ? `Kept since ${when(keptSince)}, up to 90 days.` : '';
        window.showPopup({
            type: window.POPUP_TYPES.INFO,
            title: heading ? `State history: ${esc(heading)}` : `State history: item ${esc(ids[0])}`,
            message: `<div class="ih-body">${sections}</div>` +
                     `<div style="margin-top:8px;font-size:11px;opacity:.7">${since}</div>`,
            autoClose: 0,
        });
        // The theme caps popups at 360px; this one holds a log, so widen it.
        const popups = document.querySelectorAll('.universal-popup .popup-content');
        const last = popups[popups.length - 1];
        if (last) last.classList.add('item-history-popup');
    };
})();
