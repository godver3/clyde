// Settings -> Music (templates/settings_tabs/cards/music.html): fills the Plex and Jellyfin library lists and the
// folder suggestions, and runs the SeerrNG key buttons. The rest is saved by Save Settings.
(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    if (!$('music-plex_library')) return;
    async function api(path, body) {
        try {
            const r = await fetch('/music/api/' + path, body ? {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
            } : {});
            return await r.json();
        } catch (e) { return { success: false, error: 'Clyde did not answer.' }; }
    }
    function option(value, text) {
        const o = document.createElement('option');
        o.value = value; o.textContent = text;
        return o;
    }
    // Until the server answers, the linked library stays selected (the template renders it): saving must not unlink it.
    async function loadPlex() {
        const select = $('music-plex_library'), linked = select.value;
        const p = await api('plex-libraries');
        if (!p.success) { $('music-plex-hint').textContent = p.error; return; }
        select.replaceChildren(option('', 'Not linked'), ...p.libraries.map(l => option(l.key, l.title + ' (' + p.server + ')')),
            option('new', 'Create a new Music library'));
        select.value = p.libraries.some(l => l.key === linked) ? linked : '';
        $('music-folders').replaceChildren(...p.libraries.flatMap(l => l.folders).map(f => option(f, f)));
        select.addEventListener('change', () => {  // the library's own folder is the natural choice
            const l = p.libraries.find(x => x.key === select.value);
            if (l && !l.folders.includes($('music-library_path').value)) $('music-library_path').value = l.folders[0] || '';
        });
    }
    async function loadJellyfin() {
        const select = $('music-jellyfin_library'), linked = select.value;
        const j = await api('jellyfin-libraries');
        $('music-jellyfin-row').hidden = j.success && !j.enabled && !linked;
        if (!j.success) return;
        select.replaceChildren(option('', 'Not linked'), ...(j.libraries || []).map(l => option(l.key, l.title)),
            option('new', 'Create a new Music library'));
        select.value = [...select.options].some(o => o.value === linked) ? linked : '';
    }
    async function key(body) {
        const r = await api('lidarr-key', body);
        if (r.success) $('music-lidarr-key').value = r.key; else alert(r.error);
    }
    $('music-qbit-test').onclick = async () => {
        const out = $('music-qbit-result'), b = $('music-qbit-test'), v = id => $(id).value;
        b.disabled = true; out.textContent = 'Testing…';
        const r = await api('qbit-test', { qbit_url: v('music-qbit_url'), qbit_username: v('music-qbit_username'),
            qbit_password: v('music-qbit_password'), download_path: v('music-download_path'),
            vpn_check_url: v('music-vpn_check_url'), vpn_check_key: v('music-vpn_check_key'),
            slsk_url: $('music-slsk_on').checked ? v('music-slsk_url') : '', slsk_key: v('music-slsk_key') });
        b.disabled = false;
        out.textContent = r.success ? r.message : (r.error || 'Failed.');
        out.style.color = r.success ? '#4ade80' : '#f87171';
    };
    $('music-host').textContent = location.host;
    $('music-lidarr-new').onclick = () => { if (!$('music-lidarr-key').value || confirm('The old key stops working.')) key({ on: true }); };
    $('music-lidarr-off').onclick = () => key({ on: false });
    loadPlex();
    loadJellyfin();
})();
