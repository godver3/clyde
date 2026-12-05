(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    async function api(path, body) {
        try {
            return await (await fetch('/music/api/' + path, body ? {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
            } : {})).json();
        } catch (e) { return { success: false, error: 'Clyde did not answer.' }; }
    }
    function option(value, text) {
        const o = document.createElement('option');
        o.value = value; o.textContent = text;
        return o;
    }
    async function load() {
        const d = await api('library');
        if (!d.success) return;
        const s = d.settings;
        $('ms-path').value = s.library_path; $('ms-quality').value = s.quality; $('ms-source').value = s.source; $('ms-fallback').checked = s.fallback; $('ms-download').checked = s.download; $('ms-knaben').checked = s.knaben;
        $('ms-warn').textContent = d.unavailable; $('ms-warn').hidden = !d.unavailable;
        // Until Plex answers, keep the linked library selected: saving must not unlink it.
        if (s.plex_library) { $('ms-plex').replaceChildren(option('', 'Not linked'), option(s.plex_library, 'Linked library')); $('ms-plex').value = s.plex_library; }
        const j = await api('jellyfin-libraries');
        $('ms-jelly-row').hidden = j.success && !j.enabled && !s.jellyfin_library;
        $('ms-jelly').replaceChildren(option('', 'Not linked'), ...(j.libraries || []).map(l => option(l.key, l.title)),
            ...(j.success ? [option('new', 'Create a new Music library')] : s.jellyfin_library ? [option(s.jellyfin_library, 'Linked library')] : []));
        $('ms-jelly').value = [...$('ms-jelly').options].some(o => o.value === s.jellyfin_library) ? s.jellyfin_library : '';
        const p = await api('plex-libraries');
        if (!p.success) { $('ms-hint').textContent = p.error; return; }
        $('ms-plex').replaceChildren(option('', 'Not linked'), ...p.libraries.map(l => option(l.key, l.title + ' (' + p.server + ')')), option('new', 'Create a new Music library'));
        $('ms-plex').value = p.libraries.some(l => l.key === s.plex_library) ? s.plex_library : '';
        $('ms-folders').replaceChildren(...p.libraries.flatMap(l => l.folders).map(f => option(f, f)));
        $('ms-plex').onchange = () => {  // the library's own folder is the natural choice
            const l = p.libraries.find(x => x.key === $('ms-plex').value);
            if (l && !l.folders.includes($('ms-path').value)) $('ms-path').value = l.folders[0] || '';
        };
    }
    $('ms-form').onsubmit = async e => {
        e.preventDefault();
        const b = e.target.querySelector('button');
        b.disabled = true;
        const r = await api('settings', { library_path: $('ms-path').value, quality: $('ms-quality').value, source: $('ms-source').value,
            fallback: $('ms-fallback').checked, download: $('ms-download').checked, knaben: $('ms-knaben').checked, plex_library: $('ms-plex').value, jellyfin_library: $('ms-jelly').value });
        b.disabled = false;
        if (!r.success) { alert(r.error); return; }
        b.textContent = 'Saved';
        setTimeout(() => { b.textContent = 'Save'; }, 2000);
        load();
    };
    async function key(body) {
        const r = await api('lidarr-key', body);
        if (r.success) $('ms-key').value = r.key; else alert(r.error);
    }
    $('ms-host').textContent = location.host;
    $('ms-key-new').onclick = () => { if (!$('ms-key').value || confirm('The old key stops working.')) key({ on: true }); };
    $('ms-key-off').onclick = () => key({ on: false });
    key();
    load();
})();
