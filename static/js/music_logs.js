(function () {
    'use strict';
    const $ = id => document.getElementById(id), box = $('ml-log');
    let lines = [], drawn = '';
    function draw() {
        const q = $('ml-q').value.trim().toLowerCase(), bad = $('ml-level').value;
        const hits = lines.filter(l => (!bad || /\| (WARNING|ERROR) \|/.test(l)) && l.toLowerCase().includes(q));
        const text = hits.join('\n');
        if (text === drawn && box.childNodes.length) return;
        drawn = text;
        const follow = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
        box.replaceChildren(...(hits.length ? hits : ['Nothing logged yet.']).map(l => {
            const d = document.createElement('div'), level = /\| (WARNING|ERROR) \|/.exec(l);
            if (level) d.className = level[1];
            d.textContent = l;
            return d;
        }));
        if (follow) box.scrollTop = box.scrollHeight;
    }
    async function load() {
        try {
            const d = await (await fetch('/music/api/logs')).json();
            if (d.success) { lines = d.lines; draw(); }
        } catch (e) { /* Clyde is restarting: the next poll tries again */ }
    }
    $('ml-q').oninput = $('ml-level').onchange = draw;
    load();
    setInterval(() => { if (!document.hidden) load(); }, 3000);
})();
