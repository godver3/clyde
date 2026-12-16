(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    const STATE = { matching: 'Finding albums', matched: 'Ready to start', fetching: 'Fetching', paused: 'Paused', done: 'Done' };
    const open = new Map();  // import id -> its list of missing songs
    let timer = null;

    function el(tag, cls, text) {
        const e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text !== undefined) e.textContent = text;
        return e;
    }
    async function call(path, options) {
        try { return await (await fetch('/music/api/imports' + path, options)).json(); } catch (e) { return { success: false, error: 'Clyde did not answer.' }; }
    }
    function card(i) {
        const c = i.counts, n = k => c[k] || 0, box = el('div', 'card'), row = el('div', 'row');
        const total = Object.values(c).reduce((a, b) => a + b, 0), missing = n('failed') + n('nomatch');
        box.append(el('h3', '', i.name), el('div', '', STATE[i.state] + (i.error ? ': ' + i.error : '')));
        box.append(el('div', 'muted', total + ' songs from ' + i.albums + (i.albums === 1 ? ' album' : ' albums') +
            (n('ready') + missing ? ' · ' + n('ready') + ' in library · ' + missing + ' not found' : '') +
            (n('downloading') ? ' · ' + n('downloading') + ' downloading on Real-Debrid' : '') +
            (i.sleeping ? ' · ' + i.sleeping + ' sleeping (searched again on their own)' : '') +
            (i.blacklisted ? ' · ' + i.blacklisted + ' blacklisted' : '')));
        if (i.state === 'matching' || i.state === 'fetching') {
            const p = el('progress');
            p.max = total; p.value = n('ready') + missing;
            box.append(p);
        }
        const button = (text, cls, fn) => { const b = el('button', 'btn ' + cls, text); b.onclick = () => { b.disabled = true; fn(); }; row.append(b); };
        const act = async name => { const r = await call('/' + i.id + '/' + name, { method: 'POST' }); if (!r.success) alert(r.error); load(); };
        if (i.state === 'matched') button('Start', '', () => act('start'));
        if (i.state === 'paused') button('Continue', '', () => act('start'));
        if (i.state === 'done' && missing) button('Retry ' + missing + (missing === 1 ? ' song' : ' songs'), '', () => act('start'));
        if (i.state === 'matching' || i.state === 'fetching') button('Pause', 'sec', () => act('pause'));
        if (n('ready') && i.kind !== 'requests') button('Update Plex playlist', 'sec', () => act('playlist'));
        if (missing) button(open.has(i.id) ? 'Hide missing songs' : 'Missing songs', 'sec', async () => {
            if (open.has(i.id)) open.delete(i.id);
            else open.set(i.id, (await call('/' + i.id + '/missing')).songs || []);
            load();
        });
        button('Delete list', 'sec', () => { if (confirm('Delete this import? Albums and the Plex playlist stay.')) act('delete'); else load(); });
        box.append(row);
        if (open.has(i.id)) {
            const ul = el('ul');
            open.get(i.id).forEach(s => ul.append(el('li', 'muted', s.artist + ' - ' + s.title + (s.album ? ' (' + s.album + ')' : ''))));
            box.append(ul);
        }
        return box;
    }
    async function load() {
        clearTimeout(timer);
        const d = await call('');
        if (d.success) {
            $('mi-warn').textContent = d.unavailable; $('mi-warn').hidden = !d.unavailable;
            $('mi-list').replaceChildren(...d.imports.map(card));
        }
        timer = setTimeout(load, d.success && d.imports.some(i => i.state === 'matching' || i.state === 'fetching') ? 4000 : 30000);
    }
    $('mi-form').onsubmit = async e => {
        e.preventDefault();
        const body = new FormData(), b = e.target.querySelector('button');
        body.append('file', $('mi-file').files[0]);
        b.disabled = true;
        const r = await call('', { method: 'POST', body });
        b.disabled = false;
        if (!r.success) alert(r.error); else e.target.reset();
        load();
    };
    load();
})();
