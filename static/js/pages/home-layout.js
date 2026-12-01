// Home page edit mode: show/hide, reorder (drag or arrows) and width per section.
// The section list and the allowed widths come from the server-rendered markup
// (utilities/home_layout.py is the only registry). Saved per user via /home/layout.
(function () {
    'use strict';
    var wrapper = document.querySelector('.statistics-wrapper');
    var grid = document.getElementById('home-grid');
    var openBtn = document.getElementById('hm-customize');
    if (!wrapper || !grid || !openBtn) return;
    var saveBtn = document.getElementById('hm-save');
    var cancelBtn = document.getElementById('hm-cancel');
    var resetBtn = document.getElementById('hm-reset');
    var statusEl = document.getElementById('hm-status');
    var sortable = null;
    var snapshot = null;

    function sections() { return Array.prototype.slice.call(grid.querySelectorAll(':scope > .home-section')); }

    function setWidth(sec, w) {
        sec.className = sec.className.replace(/\bhm-w-\S+/g, '').replace(/\s+/g, ' ').trim() + ' hm-w-' + w;
        sec.setAttribute('data-width', w);
        Array.prototype.forEach.call(sec.querySelectorAll('.hm-w'), function (b) {
            b.classList.toggle('active', b.getAttribute('data-w') === String(w));
        });
    }
    function setHidden(sec, hidden) {
        sec.classList.toggle('hm-hidden', hidden);
        sec.setAttribute('data-hidden', hidden ? 'true' : 'false');
        var eye = sec.querySelector('.hm-eye');
        if (eye) {
            eye.setAttribute('aria-pressed', hidden ? 'true' : 'false');
            var i = eye.querySelector('i');
            if (i) i.className = 'fas ' + (hidden ? 'fa-eye-slash' : 'fa-eye');
        }
    }
    function readState() {
        return sections().map(function (sec) {
            var w = sec.getAttribute('data-width');
            return { id: sec.getAttribute('data-section-id'),
                     width: w === 'auto' ? 'auto' : parseInt(w, 10),
                     hidden: sec.getAttribute('data-hidden') === 'true' };
        });
    }
    function applyState(state) {
        var byId = {};
        sections().forEach(function (s) { byId[s.getAttribute('data-section-id')] = s; });
        state.forEach(function (st) {
            var sec = byId[st.id];
            if (!sec) return;
            grid.appendChild(sec);
            setWidth(sec, st.width);
            setHidden(sec, st.hidden);
        });
    }
    function say(msg, ok) {
        statusEl.textContent = msg || '';
        statusEl.classList.toggle('ok', !!ok);
    }

    function enter() {
        snapshot = readState();
        wrapper.classList.add('home-editing');
        document.body.classList.add('home-editing-page');
        grid.classList.add('hm-active');
        say('');
        if (typeof Sortable === 'undefined') {
            grid.classList.add('hm-no-sortable');   // CDN blocked: arrows only
        } else if (!sortable) {
            sortable = Sortable.create(grid, {
                handle: '.hm-handle', draggable: '.home-section', animation: 150,
                ghostClass: 'sortable-ghost', forceFallback: true, fallbackTolerance: 3,
                disabled: window.matchMedia('(max-width: 768px)').matches
            });
        } else {
            sortable.option('disabled', window.matchMedia('(max-width: 768px)').matches);
        }
        if (saveBtn) saveBtn.disabled = false;
    }
    function leave() {
        wrapper.classList.remove('home-editing');
        document.body.classList.remove('home-editing-page');
        grid.classList.remove('hm-active');
        say('');
    }

    Array.prototype.forEach.call(document.querySelectorAll('.hm-customize-open'), function (b) {
        b.addEventListener('click', function () { enter(); window.scrollTo({ top: 0, behavior: 'smooth' }); });
    });
    cancelBtn.addEventListener('click', function () { applyState(snapshot); leave(); });
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && wrapper.classList.contains('home-editing')) { applyState(snapshot); leave(); }
    });

    grid.addEventListener('click', function (e) {
        var t = e.target.closest('button');
        if (!t || !wrapper.classList.contains('home-editing')) return;
        var sec = t.closest('.home-section');
        if (!sec) return;
        if (t.classList.contains('hm-eye')) {
            setHidden(sec, sec.getAttribute('data-hidden') !== 'true');
        } else if (t.classList.contains('hm-w')) {
            var w = t.getAttribute('data-w');
            setWidth(sec, w === 'auto' ? 'auto' : parseInt(w, 10));
        } else if (t.classList.contains('hm-up')) {
            var prev = sec.previousElementSibling;
            if (prev) grid.insertBefore(sec, prev);
            sec.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        } else if (t.classList.contains('hm-down')) {
            var next = sec.nextElementSibling;
            if (next) grid.insertBefore(next, sec);
            sec.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        }
    });

    function call(method, body) {
        var opts = { method: method, headers: { 'Accept': 'application/json' }, credentials: 'same-origin' };
        if (body) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
        return fetch('/home/layout', opts).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (j) {
                if (!r.ok || !j.success) throw new Error(j.error || ('HTTP ' + r.status));
                return j;
            });
        });
    }
    saveBtn.addEventListener('click', function () {
        saveBtn.disabled = true; say('Saving...', true);
        call('PUT', { sections: readState() }).then(function () { leave(); })
            .catch(function (err) { say('Could not save: ' + err.message); })
            .then(function () { saveBtn.disabled = false; });
    });
    resetBtn.addEventListener('click', function () {
        if (!window.confirm('Reset the Home layout to the default?')) return;
        say('Resetting...', true);
        call('DELETE').then(function () { window.location.reload(); })
            .catch(function (err) { say('Could not reset: ' + err.message); });
    });
})();
