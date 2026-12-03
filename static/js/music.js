(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    const LABEL = { wanted: 'Queued', working: 'Fetching', ready: 'In library', failed: 'Failed' };
    const LIBRARY = document.querySelector('.mu').dataset.page === 'library';
    let mine = new Map(), view = 0, timer = null, openId = '';

    function el(tag, cls, text) {
        const e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text !== undefined) e.textContent = text;
        return e;
    }
    async function api(path, body) {
        try {
            const r = await fetch('/music/api/' + path, body ? {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
            } : {});
            return await r.json();
        } catch (e) {
            return { success: false, error: 'Clyde did not answer.' };
        }
    }
    function note(text) { $('mu-note').textContent = text || ''; $('mu-note').hidden = !text; }
    function cover(a) {
        const c = el('div', 'mu-cover');
        c.append(el('i', 'fa-solid fa-music'));
        if (/^https:\/\//.test(a.cover || '')) {
            const img = el('img');
            img.loading = 'lazy'; img.alt = ''; img.src = a.cover;
            img.onerror = () => img.remove();
            c.append(img);
        }
        return c;
    }
    function draw(albums) {
        $('mu-grid').replaceChildren(...albums.map(a => {
            const b = el('button', 'mu-card'), c = cover(a), m = mine.get(a.mbid);
            if (m) c.append(el('div', 'mu-badge ' + m.state, label(m)));
            b.append(c, el('b', '', a.title), el('span', '', a.artist), el('span', '', [a.year, a.kind].filter(Boolean).join(' · ')));
            b.onclick = () => open(a);
            return b;
        }));
    }

    function label(m) {
        const n = m.only.length;
        return m.state === 'ready' && n ? n + (n === 1 ? ' song' : ' songs') : LABEL[m.state];
    }

    async function loadMine() {
        const d = await api('library');
        if (!d.success) return;
        mine = new Map(d.albums.map(a => [a.mbid, a]));
        $('mu-warn').textContent = d.unavailable; $('mu-warn').hidden = !d.unavailable;
        if (LIBRARY) {
            if (!$('mu-set').contains(document.activeElement)) {
                $('mu-path').value = d.settings.library_path;
                $('mu-quality').value = d.settings.quality;
                $('mu-source').value = d.settings.source;
            }
            drawMine();
        }
        clearTimeout(timer);
        if (d.albums.some(a => a.state === 'wanted' || a.state === 'working')) timer = setTimeout(poll, 3000);
    }
    function drawMine() {
        const q = $('mu-q').value.trim().toLowerCase(), all = [...mine.values()];
        const hits = all.filter(a => (a.artist + ' ' + a.title).toLowerCase().includes(q));
        draw(hits);
        note(hits.length ? '' : all.length ? 'Nothing matches.' : 'No albums yet. Find one under Music, Discover.');
    }
    async function poll() {
        const before = openId && (mine.get(openId) || {}).state;
        await loadMine();
        if (openId && (mine.get(openId) || {}).state !== before) open({ mbid: openId });
    }
    async function discover(row, q) {
        const id = ++view;
        $('mu-grid').replaceChildren();
        note('Loading…');
        const d = await api('discover/' + row + (q ? '?q=' + encodeURIComponent(q) : ''));
        if (id !== view) return;
        note(d.success ? (d.albums.length ? '' : 'Nothing found.') : d.error);
        if (d.success) draw(d.albums);
    }
    function close() { $('mu-modal').hidden = true; openId = ''; }
    async function open(a) {
        const box = $('mu-box'), first = $('mu-modal').hidden;
        const mark = openId = a.mbid || 'pending';
        if (first) box.replaceChildren(el('p', 'mu-muted', 'Loading…'));
        $('mu-modal').hidden = false;
        const d = await api('album?' + new URLSearchParams(a.mbid ? { mbid: a.mbid } : { artist: a.artist, title: a.title }));
        if (openId !== mark) return;
        if (!d.success) { box.replaceChildren(el('p', '', d.error)); return; }
        const al = d.album, m = d.mine, head = el('div', 'mu-head'), info = el('div'), acts = el('div', 'mu-acts');
        openId = al.mbid;
        info.append(el('h3', '', al.title), el('div', '', al.artist),
            el('div', 'mu-muted', [al.year, al.kind, al.tracks.length + ' tracks'].filter(Boolean).join(' · ')));
        if (m) info.append(el('div', 'mu-muted', label(m) + (m.error ? ': ' + m.error : '') + (m.release_name ? ' · ' + m.release_name : '')));
        const button = (text, cls, fn) => { const b = el('button', 'mu-btn ' + cls, text); b.onclick = () => fn(b); acts.append(b); };
        const ask = async (b, body) => {
            b.disabled = true;
            const r = await api('request', { mbid: al.mbid, ...body });
            if (!r.success) { b.disabled = false; alert(r.error); return; }
            await loadMine(); open(al);
        };
        if (m && m.state === 'failed') button('Try again', '', b => ask(b, { retry: true }));
        if (!m || (m.only.length && (m.state === 'ready' || m.state === 'failed'))) button('Add album', m && m.state === 'failed' ? 'sec' : '', b => ask(b, {}));
        if (m) {
            button('Remove', 'sec', async () => {
                if (!confirm('Remove "' + al.title + '" from your library and the mount?')) return;
                await api('remove', { mbid: al.mbid }); close(); loadMine();
            });
        }
        button('Close', 'sec', close);
        info.append(acts); head.append(cover(al), info);
        const list = el('ol', 'mu-tracks');
        al.tracks.forEach((t, i) => {
            const li = el('li');
            li.append(el('span', 'mu-muted', i + 1), el('span', 't', t.title));
            if (t.ms) li.append(el('span', 'mu-muted', Math.floor(t.ms / 60000) + ':' + String(Math.floor(t.ms / 1000) % 60).padStart(2, '0')));
            if (!m || (m.state === 'ready' && m.only.length && !m.only.includes(t.title))) {
                const b = el('button', 'mu-btn sec', 'Add song');
                b.onclick = () => ask(b, { song: t.title });
                li.append(b);
            } else if (m.only.includes(t.title)) li.append(el('span', 'mu-muted', '✓'));
            list.append(li);
        });
        box.replaceChildren(head, list);
    }

    document.querySelectorAll('.mu-chip').forEach(b => {
        b.onclick = () => {
            document.querySelectorAll('.mu-chip').forEach(x => x.classList.toggle('on', x === b));
            discover(b.dataset.row, b.dataset.q);
        };
    });
    if (LIBRARY) $('mu-q').oninput = drawMine;
    else $('mu-q').onkeydown = e => {
        const q = $('mu-q').value.trim();
        if (e.key !== 'Enter' || !q) return;
        document.querySelectorAll('.mu-chip').forEach(x => x.classList.remove('on'));
        discover('search', q);
    };
    if (LIBRARY) $('mu-set').onsubmit = async e => {
        e.preventDefault();
        const r = await api('settings', { library_path: $('mu-path').value, quality: $('mu-quality').value, source: $('mu-source').value });
        if (!r.success) alert(r.error);
        document.activeElement.blur();
        loadMine();
    };
    $('mu-modal').onclick = e => { if (e.target === $('mu-modal')) close(); };
    document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
    loadMine().then(() => { if (!LIBRARY) discover('charts'); });
})();
