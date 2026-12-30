(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    const LABEL = { wanted: 'Queued', working: 'Fetching', ready: 'In library', failed: 'Failed', downloading: 'Downloading' };
    const LIBRARY = document.querySelector('.mu').dataset.page === 'library', ARTIST = document.querySelector('.mu').dataset.artist;
    let mine = new Map(), shown = [], view = 0, timer = null, openId = '';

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
    // Chart albums have no id: they are recognised by artist and title.
    const nameKey = a => (a.artist + '|' + a.title.replace(/\s*[([][^)\]]*[)\]]|\s+-\s+(EP|Single)$/g, '')).toLowerCase();
    const songKey = (artist, title) => artist.toLowerCase().split(/,| & | feat/)[0] + '|' + title.toLowerCase().replace(/\s*[([].*$|\s+-\s+.*$/, '');
    let songs = new Map();  // what is known of single songs: key -> state
    function find(a) {
        if (a.song) { const s = songs.get(songKey(a.artist, a.title)); return s && { state: s, only: [] }; }
        // An album from an import can have an id of its own: go by name then.
        return mine.get(a.mbid) || [...mine.values()].find(m => nameKey(m) === nameKey(a) && (!a.mbid || m.mbid.startsWith('x-')));
    }
    function quick(a, m) {
        const bar = el('div', 'mu-quick');
        const add = (icon, title, cls, fn) => {
            const b = el('button', cls);
            b.type = 'button'; b.title = title; b.setAttribute('aria-label', title + ': ' + a.title);
            b.append(el('i', 'fa-solid ' + icon));
            b.onclick = e => { e.stopPropagation(); fn(b); };
            bar.append(b);
        };
        if (a.song) {
            if (!m || m.state === 'failed') add('fa-plus', m ? 'Try again' : 'Add song', '', async b => {
                b.disabled = true;
                const r = await api('request-song', a);
                if (!r.success) { b.disabled = false; alert(r.error); return; }
                loadMine();
            });
            return bar;
        }
        if (!m || m.state === 'failed' || (m.state === 'ready' && m.only.length)) {
            add('fa-plus', m && m.state === 'failed' ? 'Try again' : 'Add album', '', async b => {
                b.disabled = true;
                const r = await api('request', m ? { mbid: a.mbid || m.mbid, retry: m.state === 'failed' } : a.mbid ? { mbid: a.mbid } : { artist: a.artist, title: a.title });
                if (!r.success) { b.disabled = false; alert(r.error); return; }
                if (!a.mbid) a.mbid = r.mbid;
                loadMine();
            });
        }
        if (m) {
            add('fa-trash', 'Remove', 'del', async b => {
                if (!b.classList.contains('sure')) {  // the second click removes
                    b.classList.add('sure'); b.textContent = 'Remove?';
                    setTimeout(() => { if (b.isConnected && !b.disabled) { b.classList.remove('sure'); b.replaceChildren(el('i', 'fa-solid fa-trash')); } }, 3000);
                    return;
                }
                b.disabled = true;
                await api('remove', { mbid: m.mbid });
                loadMine();
            });
        }
        return bar;
    }
    function draw(albums) {
        shown = albums;
        $('mu-grid').replaceChildren(...albums.map(a => {
            const b = el('div', 'mu-card'), c = cover(a), m = a.song_item ? a : find(a);
            b.tabIndex = 0; b.setAttribute('role', 'button');
            b.onkeydown = e => { if (e.key === 'Enter' && e.target === b) b.click(); };
            if (!a.song_item && !a.song_of_album) c.append(quick(a, m));
            if (m) c.append(el('div', 'mu-badge ' + badgeClass(m), label(m)));
            b.append(c, el('b', '', a.title), el('span', '', a.artist), el('span', '', [a.year, a.kind].filter(Boolean).join(' · ')));
            b.onclick = () => open(a.song || a.song_item ? { artist: a.artist, title: a.album || a.title } : a);
            return b;
        }));
    }

    const badgeClass = m => m.state === 'failed' && !m.blacklisted && m.next_try ? 'sleeping' : m.state;
    function label(m) {
        const n = m.only.length;
        if (m.state === 'failed' && m.blacklisted) return 'Blacklisted';
        if (m.state === 'failed' && m.next_try) return 'Sleeping';  // searched again on its own (music/retry.py)
        if (m.state === 'downloading' && m.progress !== undefined) return 'Downloading ' + Math.floor(m.progress * 100) + '%';  // qBittorrent
        return m.state === 'ready' && n ? n + (n === 1 ? ' song' : ' songs') : LABEL[m.state];
    }

    const state = albums => albums.map(a => a.mbid + a.state + a.only.length).join() + [...songs].join();
    let drawn = '';
    async function loadMine() {
        const d = await api('library');
        if (!d.success) return;
        mine = new Map(d.albums.map(a => [a.mbid, a]));
        openSongs = d.songs || [];
        songs = new Map((d.requested || []).map(([artist, title, s]) => [songKey(artist, title), { ready: 'ready', failed: 'failed', nomatch: 'failed' }[s] || 'working']));
        d.albums.filter(a => a.state === 'ready').forEach(a => a.songs.forEach(s => songs.set(songKey(a.artist, s[0]), 'ready')));
        $('mu-warn').textContent = d.unavailable; $('mu-warn').hidden = !d.unavailable;
        if (LIBRARY) {
            drawMine();
        } else if (shown.length && state(d.albums) !== drawn) draw(shown);
        drawn = state(d.albums);
        clearTimeout(timer);
        if ([...songs.values()].includes('working') || d.albums.some(a => a.state === 'wanted' || a.state === 'working')) timer = setTimeout(poll, 3000);
        else if (d.albums.some(a => a.state === 'downloading')) timer = setTimeout(poll, 30000);  // download progress
    }
    // ---- Library: cards or a list, sorted; both remembered in this browser ----
    const pref = (k, d) => { try { return localStorage.getItem('music.' + k) || d; } catch (e) { return d; } };
    const keep = (k, v) => { try { localStorage.setItem('music.' + k, v); } catch (e) { /* private mode */ } };
    let libView = pref('view', 'cards'), libSort = pref('sort', 'added:desc');
    const QUALITY = { hires: '24-bit FLAC', flac: 'FLAC', mp3: 'MP3' };
    const songCount = a => a.state === 'ready' ? (a.only.length ? a.songs.length : Math.max(a.songs.length, (a.files || []).length)) : 0;
    const statusRank = a => ({ working: 0, wanted: 1, downloading: 2, failed: a.blacklisted ? 5 : 4, ready: 6 })[a.state] ?? 3;
    const text = v => (v || '').toLowerCase();
    const SORTS = {
        added: a => a.added_at || 0, artist: a => text(a.artist), title: a => text(a.title), year: a => parseInt(a.year, 10) || 0,
        songs: a => songCount(a), quality: a => ['hires', 'flac', 'mp3'].indexOf(a.quality) + 1 || 9, status: statusRank,
    };
    function sorted(list) {
        const [key, dir] = libSort.split(':'), get = SORTS[key] || SORTS.added, sign = dir === 'desc' ? -1 : 1;
        const cmp = (x, y) => x < y ? -1 : x > y ? 1 : 0;
        // Ties: artist, then year, then album.
        return list.slice().sort((a, b) => sign * cmp(get(a), get(b)) || cmp(text(a.artist), text(b.artist)) ||
            cmp(SORTS.year(a), SORTS.year(b)) || cmp(text(a.title), text(b.title)));
    }
    function setSort(value) {
        libSort = value; keep('sort', value);
        if (![...$('mu-sort').options].some(o => o.value === value)) $('mu-sort').append(new Option(value, value));
        $('mu-sort').value = value;
        drawMine();
    }
    // ---- Library as a database: albums and the import songs not in yet, by status; select several, act on them ----
    let openSongs = [], libFilter = pref('filter', 'all'), picked = new Set(), songsOnly = pref('songsOnly', '') === '1';
    // A song of an album (Songs only) acts as its album: selecting it selects the album.
    const keyOf = a => a.song_item ? 's:' + a.import_id + ':' + a.pos : 'a:' + (a.parent || a).mbid;
    function albumSongs() {  // Songs only: one row per song of the library's albums (linked, or asked for and on the way)
        const out = [];
        [...mine.values()].forEach(a => {
            const titles = a.state === 'ready' ? a.songs.map(s => s[0]) : a.only;
            titles.forEach(t => out.push({ ...a, parent: a, title: t, album: a.title, only: [t], songs: a.state === 'ready' ? [[t, '']] : [],
                                           files: [], tracks: [], kind: 'Song', song_of_album: true }));
        });
        return out;
    }
    const bucket = a => a.state === 'ready' ? 'library' : a.state === 'failed' ? (a.blacklisted ? 'blacklisted' : a.next_try ? 'sleeping' : 'failed') : 'open';
    const FILTERS = [['all', 'All'], ['library', 'In library'], ['open', 'Not finished'], ['sleeping', 'Sleeping'], ['blacklisted', 'Blacklisted'], ['failed', 'Failed']];
    function songItems() {  // a downloading song is listed by the entry it downloads under
        return openSongs.filter(s => s.state !== 'downloading').map(s => ({
            song_item: true, import_id: s.import_id, pos: s.pos, artist: s.artist, title: s.title, album: s.album, year: s.year,
            cover: s.cover, kind: 'Song', state: s.state === 'failed' ? 'failed' : 'wanted', blacklisted: s.blacklisted,
            next_try: s.next_try, added_at: s.added_at, only: [s.title], songs: [], tracks: [], list: s.list_kind === 'requests' ? 'Requested' : s.list }));
    }
    function drawFilters(all) {
        const counts = { all: all.length };
        all.forEach(a => { counts[bucket(a)] = (counts[bucket(a)] || 0) + 1; });
        $('mu-filter').replaceChildren(...FILTERS.filter(([k]) => k === 'all' || counts[k]).map(([k, name]) => {
            const b = el('button', 'mu-chip' + (k === libFilter ? ' on' : ''), name + ' (' + (counts[k] || 0) + ')');
            b.type = 'button';
            b.onclick = () => { libFilter = k; keep('filter', k); picked.clear(); drawMine(); };
            return b;
        }));
    }
    function drawBulk() {
        $('mu-bulk').hidden = !picked.size;
        $('mu-bulk-n').textContent = picked.size + ' selected';
    }
    async function bulk(action) {
        if (action === 'remove' && !confirm('Remove ' + picked.size + ' from your library (albums with their links and downloads, songs from their import list)?'
            + (songsOnly ? ' A song of an album removes its whole album.' : ''))) return;
        const albums = [], songsSel = [];
        picked.forEach(k => { const [t, x, y] = k.split(':'); if (t === 'a') albums.push(k.slice(2)); else songsSel.push([+x, +y]); });
        document.querySelectorAll('#mu-bulk button').forEach(b => { b.disabled = true; });
        const r = await api('bulk', { action, albums, songs: songsSel });
        document.querySelectorAll('#mu-bulk button').forEach(b => { b.disabled = false; });
        if (!r.success) { alert(r.error); return; }
        picked.clear();
        loadMine();
    }
    function drawList(albums) {
        shown = albums;
        const [key, dir] = libSort.split(':');
        const head = el('div', 'mu-row head'), all = el('input');
        all.type = 'checkbox'; all.title = 'Select all shown'; all.setAttribute('aria-label', all.title);
        all.checked = albums.length > 0 && albums.every(a => picked.has(keyOf(a)));
        all.onchange = () => { albums.forEach(a => all.checked ? picked.add(keyOf(a)) : picked.delete(keyOf(a))); drawMine(); };
        head.append(all, el('span'));
        [['title', 'Album / song', 'asc'], ['artist', 'Artist', 'asc', 1], ['year', 'Year', 'desc', 1], ['songs', 'Songs', 'desc', 1],
         ['quality', 'Quality', 'asc', 1], ['status', 'Status', 'asc'], ['added', 'Added', 'desc', 1]].forEach(([k, name, first, small]) => {
            const b = el('button', k === key ? 'on' : '', name + (k === key ? (dir === 'asc' ? ' ▲' : ' ▼') : ''));
            b.type = 'button'; b.title = 'Sort by ' + name.toLowerCase();
            b.onclick = () => setSort(k + ':' + (k === key ? (dir === 'asc' ? 'desc' : 'asc') : first));
            if (small) b.classList.add('sm-hide');
            head.append(b);
        });
        head.append(el('span'));
        $('mu-grid').replaceChildren(head, ...albums.map(a => {
            const r = el('div', 'mu-row'), m = a.song_item ? a : (find(a) || a), total = (a.tracks || []).length, n = songCount(a);
            r.tabIndex = 0; r.setAttribute('role', 'button');
            r.onkeydown = e => { if (e.key === 'Enter' && e.target === r) r.click(); };
            const box = el('input');
            box.type = 'checkbox'; box.checked = picked.has(keyOf(a)); box.setAttribute('aria-label', 'Select ' + a.title);
            box.onclick = e => e.stopPropagation();
            box.onchange = () => { box.checked ? picked.add(keyOf(a)) : picked.delete(keyOf(a)); drawBulk(); };
            const c = cover(a), status = el('span');
            status.append(el('span', 'mu-badge ' + badgeClass(m), label(m)));
            if (m.error && m.state === 'failed') status.title = m.error;
            const name = el('b', '', a.title);
            if (a.song_item) name.append(el('span', 'kind', ' · song' + (a.list ? ' from ' + a.list : '')));
            else if (a.song_of_album) name.append(el('span', 'kind', ' · ' + a.album));
            name.append(el('span', 'sub', a.artist));  // phones: the artist under the album
            r.append(box, c, name, el('span', 'dim sm-hide', a.artist), el('span', 'dim sm-hide', a.year || ''),
                el('span', 'dim sm-hide', n ? (total && !a.only.length && n <= total ? n + '/' + total : String(n)) : ''),
                el('span', 'dim sm-hide', a.state === 'ready' ? QUALITY[a.quality] || '' : ''), status,
                el('span', 'dim sm-hide', a.added_at ? new Date(a.added_at * 1000).toLocaleDateString() : ''),
                a.song_item || a.song_of_album ? el('span') : quick(a, m));  // a song's trash would remove its whole album
            r.onclick = () => open(a.song_item ? { artist: a.artist, title: a.album || a.title } : a.parent || a);
            return r;
        }));
        drawBulk();
    }
    function drawMine() {
        const q = $('mu-q').value.trim().toLowerCase(), all = songsOnly ? [...albumSongs(), ...songItems()] : [...mine.values(), ...songItems()];
        $('mu-songs').classList.toggle('on', songsOnly);
        drawFilters(all);
        const hits = sorted(all.filter(a => (libFilter === 'all' || bucket(a) === libFilter) && (a.artist + ' ' + a.title).toLowerCase().includes(q)));
        $('mu-grid').classList.toggle('mu-list', libView === 'list');
        document.querySelectorAll('.mu-views button').forEach(b => b.classList.toggle('on', b.dataset.view === libView));
        $('mu-count').textContent = all.length ? (hits.length === all.length ? all.length : hits.length + ' of ' + all.length) +
            (songsOnly ? ' songs' : ' items') : '';
        if (libView === 'list' && hits.length) drawList(hits); else { draw(hits.filter(a => !a.song_item).concat(hits.filter(a => a.song_item))); drawBulk(); }
        note(hits.length ? '' : all.length ? 'Nothing here.' : 'No albums yet. Find one under Music, Discover.');
    }
    async function poll() {
        const before = openId && (mine.get(openId) || {}).state;
        await loadMine();
        if (openId && (mine.get(openId) || {}).state !== before) open({ mbid: openId });
    }
    const artistUrl = mbid => '/music/artist/' + encodeURIComponent(mbid);
    function artistLine(al) {
        const line = el('div');
        if (!al.artist_mbid || al.artist_mbid === ARTIST || al.artist === 'Various Artists') { line.textContent = al.artist; return line; }
        const a = el('a', 'mu-link', al.artist);
        a.href = artistUrl(al.artist_mbid); a.title = 'All releases by this artist';
        line.append(a);
        return line;
    }
    async function findArtists(q) {
        const row = $('mu-artists'), id = view;
        row.hidden = true;
        const d = q ? await api('artists?q=' + encodeURIComponent(q)) : {};
        if (id !== view || !d.success || !d.artists.length) return;
        row.replaceChildren(...d.artists.map(x => {
            const a = el('a', 'mu-chip', x.name + (x.about ? ' (' + x.about + ')' : ''));
            a.href = artistUrl(x.mbid);
            return a;
        }));
        row.hidden = false;
    }
    let artist = null;
    function drawArtist() {
        const q = $('mu-q').value.trim().toLowerCase(), group = document.querySelector('.mu-chip.on').dataset.group;
        const hits = artist.albums.filter(a => a.group === group && a.title.toLowerCase().includes(q));
        draw(hits);
        note(hits.length ? '' : 'Nothing here.');
    }
    async function loadArtist() {
        note('Loading…');
        const d = await api('artist/' + ARTIST);
        if (!d.success) { note(d.error); return; }
        artist = d.artist;
        $('mu-title').textContent = artist.name;
        $('mu-about').textContent = artist.about;
        const chips = [...document.querySelectorAll('.mu-chip')];
        chips.forEach(c => {
            const n = artist.albums.filter(a => a.group === c.dataset.group).length;
            c.textContent += ' (' + n + ')'; c.hidden = !n;
        });
        const first = chips.find(c => !c.hidden) || chips[0];
        chips.forEach(c => c.classList.toggle('on', c === first));
        drawArtist();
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

    // ---- Search releases: the ranked list the automatic search would try, and a pick by hand ----
    const CHECK_FIRST = 8;  // torrents checked against the debrid service on their own; the rest on a click
    const size = b => !b ? '' : b >= 1e9 ? (b / 1e9).toFixed(1) + ' GB' : Math.round(b / 1e6) + ' MB';
    async function releases(al, song) {
        const box = $('mu-box'), mark = openId = al.mbid;
        const back = el('button', 'mu-btn sec', '← Back');
        back.onclick = () => open(al);
        const head = el('div', 'mu-rel-head');
        head.append(back, el('h3', '', 'Releases for ' + (song ? '"' + song + '" (' + al.artist + ')' : al.artist + ' - ' + al.title)));
        box.replaceChildren(head, el('p', 'mu-muted', 'Searching usenet and torrents… this can take a minute.'));
        const d = await api('releases?' + new URLSearchParams(song ? { mbid: al.mbid, song } : { mbid: al.mbid }));
        if (openId !== mark) return;
        if (!d.success) { box.replaceChildren(head, el('p', '', d.error)); return; }
        if (!d.releases.length) { box.replaceChildren(head, el('p', 'mu-muted', 'Nothing matches on your indexers.')); return; }
        const note = el('p', 'mu-muted', 'In the order Clyde would try them. Usenet and torrents cached on '
            + (d.debrid || 'your debrid service') + ' stream'
            + (d.local ? '; a torrent no one has cached is downloaded by qBittorrent.' : '; a torrent no one has cached can\'t be used (local downloads are off).')
            + (d.debrid ? ' The first torrents are checked against ' + d.debrid + ' as you look.' : ''));
        const checks = [];
        const list = el('ol', 'mu-tracks mu-rels');
        d.releases.forEach((r, i) => {
            const li = el('li'), t = el('span', 't');
            t.append(el('b', '', r.name));
            const bits = r.source === 'soulseek' ? [r.indexer, size(r.bytes), r.tracks > 1 ? r.tracks + ' files' : '',
                r.exact ? 'the right length' : 'another version', r.free ? 'free slot' : (r.queue ? r.queue + ' in queue' : 'busy')]
                .filter(Boolean).join(' · ') : [r.source === 'usenet' ? 'Usenet' : 'Torrent', r.indexer, size(r.bytes),
                r.source === 'torrent' ? (r.seeders || 0) + ' seeders' : '',
                song && r.chart ? 'chart pack: may not have it' : song && !r.named ? 'may have it' : '',
                song && r.source === 'torrent' && r.bytes > 1e8 ? 'only the song\'s file is downloaded' : ''].filter(Boolean).join(' · ');
            if (r.source === 'soulseek' && (i === 0 || d.releases[i - 1].source !== 'soulseek'))
                list.append(el('li', 'mu-rel-group', 'Soulseek: people\'s own files (tried after cached copies, before torrents)'));
            t.append(el('div', 'mu-muted', bits));
            if (r.dead || r.not_wanted) t.append(el('div', 'mu-warn-line', r.dead ? 'Failed before (broken or incomplete)' : 'On the Not Wanted list'));
            const q = el('span', 'mu-badge ' + (r.quality === 'mp3' ? '' : 'ready'), { flac: 'FLAC', hires: '24-bit', mp3: 'MP3' }[r.quality] || r.quality || '?');
            q.style.position = 'static';
            const use = el('button', 'mu-btn', 'Use');
            use.onclick = async () => {
                use.disabled = true;
                const res = await api('use-release', { mbid: al.mbid, song, release: r });
                if (!res.success) { use.disabled = false; alert(res.error); return; }
                await loadMine(); open(al);
            };
            li.append(el('span', 'mu-muted', i + 1), q, t, use);
            list.append(li);
            if (r.source === 'torrent' && d.debrid) {
                const status = el('div', 'mu-muted', checks.length < CHECK_FIRST ? 'Checking ' + d.debrid + '…' : '');
                t.append(status);
                const check = async () => {
                    status.textContent = 'Checking ' + d.debrid + '…';
                    const c = await api('release-cached', { release: r, artist: d.artist, song });
                    if (openId !== mark) return;
                    status.replaceChildren();
                    if (c.success && c.cached === true) status.append(el('span', 'mu-cached', 'Cached on ' + c.service));
                    else if (c.success && c.cached === false) status.textContent = 'Not cached' + (d.local ? ' · qBittorrent downloads it' : '');
                    else status.textContent = 'Cache unknown (' + d.debrid + ' busy)';
                };
                if (checks.length < CHECK_FIRST) checks.push(check);
                else {
                    const b = el('button', 'mu-btn sec', 'Check ' + d.debrid);
                    b.onclick = () => { b.remove(); check(); };
                    status.append(b);
                }
            }
        });
        box.replaceChildren(head, note, list);
        for (const check of checks) await check();  // one at a time: the service's request limit is shared
    }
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
        info.append(el('h3', '', al.title), artistLine(al),
            el('div', 'mu-muted', [al.year, al.kind, al.tracks.length + ' tracks'].filter(Boolean).join(' · ')));
        // A failed album's error already says Sleeping / Blacklisted and when (music/retry.py).
        if (m) info.append(el('div', 'mu-muted', (m.state === 'failed' && m.error ? m.error : label(m) + (m.error ? ': ' + m.error : ''))
            + (m.release_name ? ' · ' + m.release_name : '')));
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
                await api('remove', { mbid: m.mbid }); close(); loadMine();
            });
        }
        button('Search releases', 'sec', () => releases(al, ''));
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
            const find = el('button', 'mu-btn sec');
            find.title = 'Search releases for this song'; find.setAttribute('aria-label', find.title + ': ' + t.title);
            find.append(el('i', 'fa-solid fa-magnifying-glass'));
            find.onclick = () => releases(al, t.title);
            li.append(find);
            list.append(li);
        });
        box.replaceChildren(head, list);
    }

    document.querySelectorAll('.mu-mode').forEach(b => {
        b.onclick = () => {
            document.querySelectorAll('.mu-mode').forEach(x => x.classList.toggle('on', x === b));
            const chips = [...document.querySelectorAll('.mu-chip[data-mode]')];
            chips.forEach(c => { c.hidden = c.dataset.mode !== b.dataset.mode; });
            chips.find(c => !c.hidden).click();
        };
    });
    document.querySelectorAll('.mu-chip').forEach(b => {
        b.onclick = () => {
            document.querySelectorAll('.mu-chip').forEach(x => x.classList.toggle('on', x === b));
            if (ARTIST) { if (artist) drawArtist(); return; }
            discover(b.dataset.row, b.dataset.q);
            findArtists('');
        };
    });
    if (LIBRARY) {
        $('mu-q').oninput = drawMine;
        $('mu-sort').value = libSort;
        if ($('mu-sort').value !== libSort) setSort('added:desc');
        $('mu-sort').onchange = () => setSort($('mu-sort').value);
        $('mu-songs').onclick = () => { songsOnly = !songsOnly; keep('songsOnly', songsOnly ? '1' : ''); picked.clear(); drawMine(); };
        document.querySelectorAll('#mu-bulk button[data-act]').forEach(b => {
            b.onclick = () => b.dataset.act === 'clear' ? (picked.clear(), drawMine()) : bulk(b.dataset.act);
        });
        document.querySelectorAll('.mu-views button').forEach(b => {
            b.onclick = () => { libView = b.dataset.view; keep('view', libView); drawMine(); };
        });
    }
    else if (ARTIST) $('mu-q').oninput = () => { if (artist) drawArtist(); };
    else {
        // Searches as you type (MusicBrainz is slow: after a pause), Enter at once; in Songs, songs.
        let typing = null, searched = '';
        const search = () => {
            clearTimeout(typing);
            const q = $('mu-q').value.trim();
            if (q.length < 2 || q === searched) return;
            searched = q;
            const songs = (document.querySelector('.mu-mode.on') || {}).dataset?.mode === 'songs';
            document.querySelectorAll('.mu-chip').forEach(x => x.classList.remove('on'));
            discover(songs ? 'search-songs' : 'search', q);
            findArtists(q);
        };
        $('mu-q').onkeydown = e => { if (e.key === 'Enter') { searched = ''; search(); } };
        $('mu-q').oninput = () => { clearTimeout(typing); typing = setTimeout(search, 700); };
        // Albums <-> Songs with a search typed: the same search in the other mode (after the mode's own list starts)
        document.querySelectorAll('.mu-mode').forEach(b => b.addEventListener('click', () => { searched = ''; search(); }));
    }
    $('mu-modal').onclick = e => { if (e.target === $('mu-modal')) close(); };
    document.addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
    loadMine().then(() => { if (ARTIST) loadArtist(); else if (!LIBRARY) discover('charts'); });
})();
