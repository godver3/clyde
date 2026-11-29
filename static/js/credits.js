// Clyde 1.0 one-time contributors/credits popup.
// GET /base/api/credits -> {success, show, version, data}; POST /base/api/credits/seen when auto-opened (retried on close).
// The "Credits" nav link opens it with ?force=1 and does not post "seen".
(function () {
    'use strict';

    var API = '/base/api/credits';
    var state = { data: null, pages: [], index: 0, open: false, markSeen: false, seenSent: false, lastFocus: null };

    function $(id) { return document.getElementById(id); }

    function esc(v) {
        return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function num(n) {
        var v = Number(n);
        return isFinite(v) ? v.toLocaleString() : '0';
    }

    function fmtDate(s) {
        if (!s) return '';
        var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(s));
        if (!m) return String(s);
        var d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
        return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' });
    }

    function initials(name) {
        var parts = String(name || '?').trim().split(/\s+/).filter(Boolean);
        var s = parts.length > 1 ? parts[0][0] + parts[parts.length - 1][0] : (parts[0] || '?').slice(0, 2);
        return s.toUpperCase();
    }

    function avatar(c) {
        var ini = esc(initials(c.name));
        if (!c.github) return '<span class="credits-avatar credits-avatar-fallback">' + ini + '</span>';
        var src = 'https://github.com/' + encodeURIComponent(c.github) + '.png?size=64';
        return '<span class="credits-avatar"><span class="credits-avatar-ini">' + ini + '</span>' +
            '<img src="' + esc(src) + '" alt="" loading="lazy" referrerpolicy="no-referrer"></span>';
    }

    function who(c) {
        var name = '<span class="credits-name">' + esc(c.name) + '</span>';
        if (!c.github) return name;
        return '<a class="credits-name" href="https://github.com/' + encodeURIComponent(c.github) +
            '" target="_blank" rel="noopener">' + esc(c.name) + '</a>';
    }

    function contributorList(list, opts) {
        opts = opts || {};
        list = (list || []).slice().sort(function (a, b) { return (b.commits || 0) - (a.commits || 0); });
        if (!list.length) return '<p class="credits-muted">No contributors recorded.</p>';
        var max = Math.max.apply(null, list.map(function (c) { return c.commits || 0; }).concat([1]));
        return '<ol class="credits-list">' + list.map(function (c, i) {
            var pct = Math.max(2, Math.round(((c.commits || 0) / max) * 100));
            var top = opts.highlight && i < 3 ? ' credits-top credits-top-' + (i + 1) : '';
            var meta = (c.first || c.last) ? '<span class="credits-meta">' + esc(fmtDate(c.first)) +
                (c.last && c.last !== c.first ? ' \u2013 ' + esc(fmtDate(c.last)) : '') + '</span>' : '';
            return '<li class="credits-row' + top + '">' +
                '<span class="credits-rank">' + (i + 1) + '</span>' + avatar(c) +
                '<span class="credits-row-main"><span class="credits-row-top">' + who(c) +
                '<span class="credits-count">' + num(c.commits) + ' <small>' + (c.commits === 1 ? 'commit' : 'commits') + '</small></span></span>' +
                '<span class="credits-bar"><span class="credits-bar-fill" style="width:' + pct + '%"></span></span>' +
                meta + '</span></li>';
        }).join('') + '</ol>';
    }

    function buildPages(data) {
        var pages = [];
        var eras = data.eras || [];
        var allTime = (data.all_time && data.all_time.contributors) || [];
        var range = data.first_commit_date ? 'Since ' + fmtDate(data.first_commit_date) : '';

        pages.push({
            title: 'Clyde 1.0',
            html: '<div class="credits-intro">' +
                '<div class="credits-kicker">Clyde 1.0</div>' +
                '<div class="credits-big">' + esc(num(data.total_commits)) + '</div>' +
                '<div class="credits-big-label">commits' + (range ? ' &middot; ' + esc(range) : '') + '</div>' +
                '<p class="credits-lead">Clyde has been built by a lot of people over a lot of years. ' +
                'Take a minute to see who got it here.</p></div>'
        });

        eras.forEach(function (era) {
            var end = era.end ? fmtDate(era.end) : 'Present';
            var maintainer = era.maintainer_github
                ? '<a href="https://github.com/' + encodeURIComponent(era.maintainer_github) +
                  '" target="_blank" rel="noopener">' + esc(era.maintainer) + '</a>'
                : esc(era.maintainer);
            pages.push({
                title: era.title || 'Era',
                html: '<div class="credits-era-head">' +
                    '<h4 class="credits-era-title">' + esc(era.title) + '</h4>' +
                    '<div class="credits-era-sub">Maintained by ' + maintainer + '</div>' +
                    '<div class="credits-era-dates">' + esc(fmtDate(era.start)) + ' \u2013 ' + esc(end) + '</div>' +
                    (era.blurb ? '<p class="credits-blurb">' + esc(era.blurb) + '</p>' : '') +
                    '<div class="credits-era-total"><strong>' + esc(num(era.total_commits)) + '</strong> commits in this era</div>' +
                    '</div>' + contributorList(era.contributors)
            });
        });

        pages.push({
            title: 'Where we are now',
            html: '<h4 class="credits-era-title">Where we are now</h4>' +
                '<p class="credits-blurb">Everyone who has contributed, ranked by commits across all eras.</p>' +
                contributorList(allTime, { highlight: true })
        });
        return pages;
    }

    function render() {
        var page = state.pages[state.index];
        if (!page) return;
        var last = state.index === state.pages.length - 1;
        $('creditsTitle').textContent = state.index === 0 ? 'Clyde 1.0' : 'Clyde 1.0 \u00b7 Credits';
        var body = $('creditsBody');
        body.innerHTML = page.html;
        body.scrollTop = 0;
        // avatars: swap to initials if the image fails (or is blocked)
        body.querySelectorAll('.credits-avatar img').forEach(function (img) {
            img.addEventListener('error', function () {
                img.parentNode.classList.add('credits-avatar-fallback');
                img.remove();
            });
        });
        $('creditsBack').style.visibility = state.index === 0 ? 'hidden' : 'visible';
        $('creditsNext').textContent = last ? 'Finish' : 'Next';
        var dots = $('creditsDots');
        dots.innerHTML = state.pages.map(function (p, i) {
            return '<button type="button" class="credits-dot' + (i === state.index ? ' active' : '') +
                '" data-i="' + i + '" role="tab" aria-selected="' + (i === state.index) +
                '" aria-label="Page ' + (i + 1) + ': ' + esc(p.title) + '"></button>';
        }).join('');
    }

    function go(i) {
        if (i < 0 || i >= state.pages.length) return;
        state.index = i;
        render();
    }

    function postSeen() {
        if (!state.markSeen || state.seenSent) return;
        state.seenSent = true;
        try {
            // keepalive so a quick navigation away doesn't cancel it; on failure allow a retry on close
            fetch(API + '/seen', { method: 'POST', credentials: 'same-origin', keepalive: true, headers: { 'Content-Type': 'application/json' }, body: '{}' })
                .then(function (r) { if (!r.ok) state.seenSent = false; })
                .catch(function () { state.seenSent = false; });
        } catch (e) { state.seenSent = false; }
    }

    function open(data, markSeen) {
        if (state.open || !$('creditsPopup')) return;
        state.data = data;
        state.pages = buildPages(data);
        state.index = 0;
        state.markSeen = !!markSeen;
        state.seenSent = false;
        state.open = true;
        state.lastFocus = document.activeElement;
        $('creditsPopup').style.display = 'flex';
        $('creditsOverlay').style.display = 'block';
        document.body.classList.add('modal-open');
        render();
        $('creditsNext').focus();
        // Record "seen" as soon as it is shown (not only on dismiss) so a reload or a
        // second tab doesn't show it again; close() retries if this POST failed.
        postSeen();
    }

    function close() {
        if (!state.open) return;
        state.open = false;
        $('creditsPopup').style.display = 'none';
        $('creditsOverlay').style.display = 'none';
        document.body.classList.remove('modal-open');
        postSeen();
        if (state.lastFocus && state.lastFocus.focus) { try { state.lastFocus.focus(); } catch (e) {} }
    }

    function next() {
        if (state.index >= state.pages.length - 1) close();
        else go(state.index + 1);
    }

    function fetchCredits(force) {
        return fetch(API + (force ? '?force=1' : ''), { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .catch(function () { return null; });
    }

    function isSkippedPage() {
        if (document.body && document.body.dataset.isOnboarding === 'true') return true;
        var p = window.location.pathname;
        return /^\/(onboarding|login|auth\/login)(\/|$)/.test(p) || /^\/auth\/(login|register)/.test(p);
    }

    function init() {
        if (!$('creditsPopup')) return;

        $('creditsClose').addEventListener('click', close);
        $('creditsOverlay').addEventListener('click', close);
        $('creditsNext').addEventListener('click', next);
        $('creditsBack').addEventListener('click', function () { go(state.index - 1); });
        $('creditsDots').addEventListener('click', function (e) {
            var b = e.target.closest ? e.target.closest('.credits-dot') : null;
            if (b) go(parseInt(b.getAttribute('data-i'), 10));
        });
        document.addEventListener('keydown', function (e) {
            if (!state.open) return;
            if (e.key === 'Escape') { e.preventDefault(); close(); }
            else if (e.key === 'ArrowRight') { e.preventDefault(); go(state.index + 1); }
            else if (e.key === 'ArrowLeft') { e.preventDefault(); go(state.index - 1); }
        });

        // "Credits" links (reopen on demand; does not mark seen)
        document.querySelectorAll('.credits-link').forEach(function (el) {
            el.addEventListener('click', function (e) {
                e.preventDefault();
                fetchCredits(true).then(function (res) {
                    if (res && res.success && res.data) open(res.data, false);
                });
            });
        });

        if (isSkippedPage()) return;
        fetchCredits(false).then(function (res) {
            if (res && res.success && res.show && res.data) open(res.data, true);
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();

    window.ClydeCredits = { open: function (d) { open(d, false); }, close: close };
})();
