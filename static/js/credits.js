// Clyde 1.0 one-time contributors/credits popup.
// GET /base/api/credits -> {success, show, version, data}; POST /base/api/credits/seen when auto-opened (retried on close).
// The "Credits" nav link opens it with ?force=1 and does not post "seen".
// Charts are plain inline SVG/HTML (no libraries). v2 fields (timeline, milestones, totals, ai_models,
// per-contributor ai_assisted / lines_* / prs_merged) are optional: older JSON still renders.
(function () {
    'use strict';

    var API = '/base/api/credits';
    var ERA_CLASS = { godver3: 'era-c0', mash2k3: 'era-c1', zab1996: 'era-c2' };
    var MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    var METRICS = {
        commits: { label: 'Commits', unit: 'commit', val: function (c) { return c.commits || 0; } },
        lines: { label: 'Lines changed', unit: 'line', val: function (c) { return (c.lines_added || 0) + (c.lines_removed || 0); } },
        prs: { label: 'PRs merged', unit: 'PR', val: function (c) { return c.prs_merged || 0; } }
    };
    var state = { data: null, version: '', pages: [], index: 0, open: false, markSeen: false, seenSent: false,
                  lastFocus: null, tab: 'commits', anim: 0 };

    function $(id) { return document.getElementById(id); }

    function esc(v) {
        return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function n0(v) { var x = Number(v); return isFinite(x) ? x : 0; }
    function num(v) { return n0(v).toLocaleString(); }
    function compact(v) {
        var x = n0(v);
        if (x >= 1e6) return (x / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
        if (x >= 1e3) return (x / 1e3).toFixed(x >= 1e4 ? 0 : 1).replace(/\.0$/, '') + 'k';
        return String(Math.round(x));
    }
    function plural(n, word) { return n === 1 ? word : word + 's'; }
    function has(v) { return v !== undefined && v !== null; }

    function fmtDate(s) {
        if (!s) return '';
        var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(s));
        if (!m) return String(s);
        var d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
        return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' });
    }
    function fmtMonth(ym) {
        var m = /^(\d{4})-(\d{2})/.exec(String(ym || ''));
        return m ? MON[+m[2] - 1] + ' ' + m[1] : String(ym || '');
    }

    function initials(name) {
        var parts = String(name || '?').trim().split(/\s+/).filter(Boolean);
        var s = parts.length > 1 ? parts[0][0] + parts[parts.length - 1][0] : (parts[0] || '?').slice(0, 2);
        return s.toUpperCase();
    }

    function eraClass(era, i) { return ERA_CLASS[era && era.id] || ('era-c' + ((i || 0) % 3)); }

    // ---------- people ----------
    function avatar(c) {
        var ini = esc(initials(c.name));
        if (!c.github) return '<span class="credits-avatar credits-avatar-fallback">' + ini + '</span>';
        var src = 'https://github.com/' + encodeURIComponent(c.github) + '.png?size=64';
        return '<span class="credits-avatar"><span class="credits-avatar-ini">' + ini + '</span>' +
            '<img src="' + esc(src) + '" alt="" loading="lazy" referrerpolicy="no-referrer"></span>';
    }

    function who(c) {
        if (!c.github) return '<span class="credits-name">' + esc(c.name) + '</span>';
        return '<a class="credits-name" href="https://github.com/' + encodeURIComponent(c.github) +
            '" target="_blank" rel="noopener">' + esc(c.name) + '</a>';
    }

    // Optional timeline extras: a recreated terminal, a people row, a bundled screenshot.
    function tlExtras(m) {
        var out = '';
        var t = m.terminal;
        if (t && t.choices && t.choices.length) {
            out += '<div class="credits-term" aria-label="The original terminal menu">' +
                '<div class="credits-term-bar"><span></span><span></span><span></span></div>' +
                '<pre class="credits-term-body"><span class="credits-term-ps">$</span> ' + esc(t.command || '') + '\n' +
                '<span class="credits-term-q">?</span> <b>' + esc(t.prompt || '') + '</b> <span class="credits-term-dim">(Use arrow keys)</span>\n' +
                t.choices.map(function (c, i) {
                    return i === 0 ? '<span class="credits-term-sel">\u00bb ' + esc(c) + '</span>' : '  ' + esc(c);
                }).join('\n') + '</pre></div>';
        }
        if (m.people && m.people.length) {
            out += '<div class="credits-tl-people">' +
                (m.people_label ? '<span class="credits-tl-people-label">' + esc(m.people_label) + '</span>' : '') +
                m.people.map(function (pp) { return '<span class="credits-tl-person">' + avatar(pp) + who(pp) + '</span>'; }).join('') +
                '</div>';
        }
        if (m.image && /^[\w\/.-]+$/.test(m.image)) {
            out += '<figure class="credits-tl-fig"><img src="/static/' + esc(m.image) + '" alt="' + esc(m.caption || m.title || '') +
                '" loading="lazy">' + (m.caption ? '<figcaption>' + esc(m.caption) + '</figcaption>' : '') + '</figure>';
        }
        return out;
    }

    function anyV2(list) {
        return (list || []).some(function (c) { return has(c.lines_added) || has(c.prs_merged) || has(c.ai_assisted); });
    }

    function legend(showAi) {
        return '<div class="credits-legend"><span><i class="credits-sw credits-sw-human"></i>Human-authored</span>' +
            (showAi ? '<span><i class="credits-sw credits-sw-ai"></i>AI-assisted</span>' : '') + '</div>';
    }

    function metaLine(c, v2) {
        if (!v2) {
            return (c.first || c.last) ? '<span class="credits-meta">' + esc(fmtDate(c.first)) +
                (c.last && c.last !== c.first ? ' \u2013 ' + esc(fmtDate(c.last)) : '') + '</span>' : '';
        }
        return '<span class="credits-meta">lines <b class="credits-plus">+' + esc(compact(c.lines_added)) +
            '</b> / <b class="credits-minus">-' + esc(compact(c.lines_removed)) + '</b> \u00b7 ' +
            (has(c.prs_opened) ? 'PRs ' + esc(num(c.prs_opened)) + ' opened / ' + esc(num(c.prs_merged)) + ' merged'
                : esc(num(c.prs_merged)) + ' ' + plural(n0(c.prs_merged), 'PR') + ' merged') + '</span>';
    }

    // list: contributors; metric: key in METRICS; opts.highlight => top 3 styling; opts.stacked => human/AI split on commits
    function contributorList(list, metric, opts) {
        opts = opts || {};
        var M = METRICS[metric] || METRICS.commits;
        var v2 = anyV2(list);
        var rows = (list || []).slice().sort(function (a, b) {
            return (M.val(b) - M.val(a)) || ((b.commits || 0) - (a.commits || 0));
        });
        if (metric !== 'commits') rows = rows.filter(function (c) { return M.val(c) > 0; });
        if (!rows.length) return '<p class="credits-muted">Nothing recorded yet.</p>';
        var max = Math.max.apply(null, rows.map(M.val).concat([1]));
        return '<ol class="credits-list">' + rows.map(function (c, i) {
            var val = M.val(c);
            var pct = Math.max(2, Math.round((val / max) * 100));
            var top = opts.highlight && i < 3 ? ' credits-top credits-top-' + (i + 1) : '';
            var ai = metric === 'commits' && opts.stacked ? Math.min(n0(c.ai_assisted), val) : 0;
            var segs = '<span class="credits-seg credits-seg-human" style="flex-grow:' + (val - ai) + '"></span>' +
                (ai > 0 ? '<span class="credits-seg credits-seg-ai" style="flex-grow:' + ai + '"></span>' : '');
            var tip = metric === 'commits' && has(c.ai_assisted) ? ' title="' + esc(num(c.ai_assisted)) + ' AI-assisted"' : '';
            return '<li class="credits-row' + top + '" style="--i:' + i + '">' +
                '<span class="credits-rank">' + (i + 1) + '</span>' + avatar(c) +
                '<span class="credits-row-main"><span class="credits-row-top">' + who(c) +
                '<span class="credits-count">' + esc(metric === 'lines' ? compact(val) : num(val)) +
                ' <small>' + esc(plural(val, M.unit)) + '</small></span></span>' +
                '<span class="credits-bar"' + tip + '><span class="credits-bar-fill" style="width:' + pct + '%">' + segs + '</span></span>' +
                metaLine(c, v2) + '</span></li>';
        }).join('') + '</ol>';
    }

    // ---------- charts ----------
    function eraOfMonth(ym, eras) {
        for (var i = eras.length - 1; i >= 0; i--) {
            if (eras[i].start && ym >= String(eras[i].start).slice(0, 7)) return i;
        }
        return 0;
    }

    // Columns of commits per month (era coloured, AI-assisted share overlaid). HTML overlays carry the text so it
    // stays readable on narrow screens; the SVG just stretches.
    function columnsChart(months, eras, o) {
        o = o || {};
        if (!months || !months.length) return '';
        var W = 600, H = 100, n = months.length, step = W / n, bw = Math.max(1, step * 0.74);
        var max = Math.max.apply(null, months.map(function (m) { return n0(m.total); }).concat([1]));
        var idx = months.map(function (m) { return eraOfMonth(m.month, eras); });
        var bands = '', labels = '', cols = '';
        if (o.bands) {
            for (var s = 0; s < n;) {
                var e = s; while (e + 1 < n && idx[e + 1] === idx[s]) e++;
                var era = eras[idx[s]] || {};
                var cls = eraClass(era, idx[s]);
                bands += '<rect class="credits-band ' + cls + '" x="' + (s * step).toFixed(2) + '" y="0" width="' +
                    ((e - s + 1) * step).toFixed(2) + '" height="' + H + '"/>';
                labels += '<span class="credits-band-label ' + cls + '" style="left:' + (s / n * 100).toFixed(2) +
                    '%;width:' + ((e - s + 1) / n * 100).toFixed(2) + '%">' + esc(era.maintainer || era.title || '') + '</span>';
                s = e + 1;
            }
        }
        months.forEach(function (m, i) {
            var t = n0(m.total), a = Math.min(n0(m.ai_assisted), t);
            var h = t / max * (H - (o.bands ? 16 : 4)), x = i * step + (step - bw) / 2;
            var tipText = fmtMonth(m.month) + ': ' + num(t) + ' ' + plural(t, 'commit') + (a ? ' (' + num(a) + ' AI-assisted)' : '');
            cols += '<g class="credits-col ' + eraClass(eras[idx[i]], idx[i]) + '" style="animation-delay:' + (i * 18) + 'ms">' +
                '<rect class="credits-col-bar" x="' + x.toFixed(2) + '" y="' + (H - h).toFixed(2) + '" width="' + bw.toFixed(2) +
                '" height="' + Math.max(h, t ? 1 : 0).toFixed(2) + '" rx="1"/>' +
                (a ? '<rect class="credits-col-ai" x="' + x.toFixed(2) + '" y="' + (H - a / max * (H - (o.bands ? 16 : 4))).toFixed(2) +
                    '" width="' + bw.toFixed(2) + '" height="' + (a / max * (H - (o.bands ? 16 : 4))).toFixed(2) + '"/>' : '') +
                '<title>' + esc(tipText) + '</title></g>';
        });
        var axis = '';
        function tick(i, pos, text) {
            axis += '<span class="credits-tick credits-tick-' + pos + '" style="left:' + ((i + 0.5) / n * 100).toFixed(2) + '%">' + esc(text) + '</span>';
        }
        if (o.edges) {
            tick(0, 'left', fmtMonth(months[0].month));
            if (n > 1) tick(n - 1, 'right', fmtMonth(months[n - 1].month));
        } else {
            tick(0, 'left', fmtMonth(months[0].month));
            months.forEach(function (m, i) { if (i >= 3 && /-01$/.test(m.month)) tick(i, 'mid', m.month.slice(0, 4)); });
        }
        return '<div class="credits-chart' + (o.small ? ' credits-chart-small' : '') + '">' +
            '<div class="credits-chart-cap"><span>Commits per month</span><span>peak ' + esc(num(max)) + '</span></div>' +
            '<div class="credits-plot"><svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" role="img" aria-label="Commits per month">' +
            bands + cols + '</svg>' + labels + '</div><div class="credits-axis">' + axis + '</div></div>';
    }

    function donut(models) {
        models = (models || []).filter(function (m) { return n0(m.commits) > 0; });
        if (!models.length) return '';
        var shown = models.slice(0, 5), rest = models.slice(5);
        if (rest.length) shown.push({ name: 'Other', commits: rest.reduce(function (s, m) { return s + n0(m.commits); }, 0) });
        var total = shown.reduce(function (s, m) { return s + n0(m.commits); }, 0);
        var R = 42, C = 2 * Math.PI * R, off = 0, arcs = '', leg = '';
        shown.forEach(function (m, i) {
            var frac = n0(m.commits) / total, len = frac * C;
            arcs += '<circle class="credits-arc credits-m' + i + '" cx="60" cy="60" r="' + R + '" stroke-dasharray="' +
                Math.max(len - 1, 0.01).toFixed(2) + ' ' + (C - Math.max(len - 1, 0.01)).toFixed(2) + '" stroke-dashoffset="' +
                (-off).toFixed(2) + '" style="animation-delay:' + (i * 90) + 'ms"><title>' + esc(m.name) + ': ' + esc(num(m.commits)) + '</title></circle>';
            off += len;
            leg += '<li><i class="credits-sw credits-swm' + i + '"></i><span class="credits-leg-name">' + esc(m.name) +
                '</span><span class="credits-leg-val">' + esc(num(m.commits)) + ' <small>(' + Math.round(frac * 100) + '%)</small></span></li>';
        });
        return '<div class="credits-donut-wrap"><svg class="credits-donut" viewBox="0 0 120 120" role="img" aria-label="AI models">' +
            '<circle class="credits-arc-bg" cx="60" cy="60" r="' + R + '"/>' + arcs +
            '<text x="60" y="58" text-anchor="middle" class="credits-donut-n">' + esc(compact(total)) + '</text>' +
            '<text x="60" y="73" text-anchor="middle" class="credits-donut-l">AI co-authors</text></svg>' +
            '<ul class="credits-donut-legend">' + leg + '</ul></div>';
    }

    function chips(items) {
        items = items.filter(Boolean);
        if (!items.length) return '';
        return '<div class="credits-chips">' + items.map(function (it) {
            var attrs = it.count != null ? ' data-count="' + it.count + '"' + (it.dec ? ' data-dec="' + it.dec + '"' : '') +
                (it.compact ? ' data-compact="1"' : '') + (it.suffix ? ' data-suffix="' + esc(it.suffix) + '"' : '') : '';
            return '<div class="credits-chip"><b' + attrs + '>' + esc(it.text) + '</b><span>' + esc(it.label) + '</span></div>';
        }).join('') + '</div>';
    }

    function chip(count, text, label, o) {
        o = o || {};
        return { count: count, text: text, label: label, dec: o.dec, compact: o.compact, suffix: o.suffix };
    }

    function pct(a, b) { return b > 0 ? a / b * 100 : 0; }

    // ---------- pages ----------
    function buildPages(data, version) {
        var pages = [];
        var eras = data.eras || [];
        var timeline = data.timeline || [];
        var allTime = (data.all_time && data.all_time.contributors) || [];
        var totals = data.totals || {};
        var totalCommits = n0(has(totals.commits) ? totals.commits : data.total_commits);
        var v2 = anyV2(allTime);
        var aiTotal = n0(totals.ai_assisted);
        if (!has(totals.ai_assisted) && v2) aiTotal = allTime.reduce(function (s, c) { return s + n0(c.ai_assisted); }, 0);

        // 1. Intro
        var contribCount = has(totals.contributors) ? totals.contributors : allTime.length;
        var chipList = [];
        if (contribCount) chipList.push(chip(n0(contribCount), num(contribCount), 'contributors'));
        if (has(totals.prs_merged)) chipList.push(chip(n0(totals.prs_merged), num(totals.prs_merged), 'PRs merged'));
        if (has(totals.lines_added) || has(totals.lines_removed)) {
            var lines = n0(totals.lines_added) + n0(totals.lines_removed);
            chipList.push(chip(lines, compact(lines), 'lines changed', { compact: true }));
        }
        if (has(totals.ai_assisted) && totalCommits > 0) {
            var p = pct(aiTotal, totalCommits);
            chipList.push(chip(p, p.toFixed(1) + '%', 'AI-assisted', { dec: 1, suffix: '%' }));
        }
        var range = data.first_commit_date ? 'Since ' + fmtDate(data.first_commit_date) : '';
        pages.push({
            title: 'Clyde 1.0',
            html: '<div class="credits-intro"><div class="credits-kicker">Clyde 1.0</div>' +
                '<div class="credits-big" data-count="' + totalCommits + '">' + esc(num(totalCommits)) + '</div>' +
                '<div class="credits-big-label">commits' + (range ? ' &middot; ' + esc(range) : '') + '</div></div>' +
                chips(chipList) + columnsChart(timeline, eras, { bands: true }) +
                (timeline.length ? '<div class="credits-legend">' + eras.map(function (e, i) {
                    return '<span><i class="credits-sw ' + eraClass(e, i) + ' credits-sw-era"></i>' + esc(e.title || e.id) + '</span>';
                }).join('') + (v2 ? '<span><i class="credits-sw credits-sw-ai"></i>AI-assisted</span>' : '') + '</div>' : '') +
                '<p class="credits-lead">Clyde has been built by a lot of people over a lot of years. Take a minute to see who got it here.</p>'
        });

        // 2. How it evolved
        var ms = (data.milestones || []).slice().sort(function (a, b) { return String(a.date).localeCompare(String(b.date)); });
        if (ms.length) {
            var eraById = {};
            eras.forEach(function (e, i) { eraById[e.id] = eraClass(e, i); });
            var ver = String(version || '1.0');
            ms.push({ date: data.last_commit_date || '', era: eras.length ? eras[eras.length - 1].id : '', title: ver, detail: 'You are here.', last: true });
            pages.push({
                title: 'How it evolved',
                html: '<h4 class="credits-era-title">How it evolved</h4>' +
                    '<p class="credits-blurb">It started as a terminal program: a Python script with arrow-key menus, run by a handful of users. This is how it grew from there.</p>' +
                    '<ol class="credits-tl">' + ms.map(function (m, i) {
                        return '<li class="credits-tl-item ' + (eraById[m.era] || 'era-c2') + (m.last ? ' credits-tl-last' : '') + '" style="--i:' + i + '">' +
                            '<span class="credits-tl-dot"></span><div class="credits-tl-card">' +
                            '<div class="credits-tl-date">' + esc(fmtDate(m.date)) + '</div>' +
                            '<div class="credits-tl-title">' + esc(m.title) + '</div>' +
                            (m.detail ? '<div class="credits-tl-detail">' + esc(m.detail) + '</div>' : '') +
                            tlExtras(m) + '</div></li>';
                    }).join('') + '</ol>'
            });
        }

        // 3.. era pages
        eras.forEach(function (era, ei) {
            var end = era.end ? fmtDate(era.end) : 'Present';
            var maintainer = era.maintainer_github
                ? '<a href="https://github.com/' + encodeURIComponent(era.maintainer_github) + '" target="_blank" rel="noopener">' + esc(era.maintainer) + '</a>'
                : esc(era.maintainer);
            var s = String(era.start || '').slice(0, 7), e = era.end ? String(era.end).slice(0, 7) : '9999-99';
            var slice = timeline.filter(function (m) { return m.month >= s && m.month <= e && eraOfMonth(m.month, eras) === ei; });
            var eraChips = [chip(n0(era.total_commits), num(era.total_commits), 'commits')];
            if (has(era.prs_merged)) eraChips.push(chip(n0(era.prs_merged), num(era.prs_merged), 'PRs merged'));
            if (has(era.lines_added) || has(era.lines_removed)) {
                var l = n0(era.lines_added) + n0(era.lines_removed);
                eraChips.push(chip(l, compact(l), 'lines changed', { compact: true }));
            }
            if (has(era.ai_assisted) && n0(era.total_commits) > 0) {
                var ap = pct(n0(era.ai_assisted), n0(era.total_commits));
                eraChips.push(chip(ap, ap.toFixed(1) + '%', 'AI-assisted', { dec: 1, suffix: '%' }));
            }
            var eraV2 = anyV2(era.contributors);
            pages.push({
                title: era.title || 'Era',
                html: '<div class="' + eraClass(era, ei) + '"><div class="credits-era-head">' +
                    '<h4 class="credits-era-title">' + esc(era.title) + '</h4>' +
                    '<div class="credits-era-sub">Maintained by ' + maintainer + '</div>' +
                    '<div class="credits-era-dates">' + esc(fmtDate(era.start)) + ' \u2013 ' + esc(end) + '</div>' +
                    (era.blurb ? '<p class="credits-blurb">' + esc(era.blurb) + '</p>' : '') + '</div>' +
                    chips(eraChips) + (slice.length > 1 ? columnsChart(slice, eras, { small: true, edges: true }) : '') +
                    (eraV2 ? legend(true) : '') + contributorList(era.contributors, 'commits', { stacked: true }) + '</div>'
            });
        });

        // last. Where we are now
        pages.push({ title: 'Where we are now', leaderboard: true, html: '' });
        return pages;
    }

    function leaderboardHtml(data) {
        var allTime = (data.all_time && data.all_time.contributors) || [];
        var v2 = anyV2(allTime);
        if (!v2) state.tab = 'commits';
        var tabs = v2 ? '<div class="credits-tabs" role="tablist">' + Object.keys(METRICS).map(function (k) {
            return '<button type="button" class="credits-tab' + (k === state.tab ? ' active' : '') + '" role="tab" data-tab="' + k +
                '" aria-selected="' + (k === state.tab) + '">' + esc(METRICS[k].label) + '</button>';
        }).join('') + '</div>' : '';
        var models = data.ai_models || [];
        return '<h4 class="credits-era-title">Where we are now</h4>' +
            '<p class="credits-blurb">Everyone who has contributed, ranked across all eras.' +
            (v2 ? ' Switch tabs: a few big commits are not the only way to move Clyde forward.' : '') + '</p>' + tabs +
            '<div id="creditsLb">' + (v2 && state.tab === 'commits' ? legend(true) : '') +
            contributorList(allTime, state.tab, { highlight: true, stacked: true }) + '</div>' +
            (models.length ? '<h5 class="credits-sub">Built with help from</h5>' + donut(models) : '') +
            (v2 ? '<p class="credits-foot">AI-assisted counts only commits tagged with an AI co-author trailer, so untagged AI help isn\u2019t counted.</p>' : '');
    }

    // ---------- rendering ----------
    function reducedMotion() {
        try { return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches); } catch (e) { return false; }
    }

    function countUp(root) {
        var els = root.querySelectorAll ? root.querySelectorAll('[data-count]') : [];
        if (reducedMotion() || !els.length) return;
        var token = ++state.anim, t0 = null, dur = 900;
        var raf = window.requestAnimationFrame || function (f) { return setTimeout(function () { f(Date.now()); }, 16); };
        function fmt(el, v) {
            var dec = parseInt(el.getAttribute('data-dec') || '0', 10);
            var suffix = el.getAttribute('data-suffix') || '';
            if (el.getAttribute('data-compact')) return compact(v) + suffix;
            return (dec ? v.toFixed(dec) : Math.round(v).toLocaleString()) + suffix;
        }
        var items = Array.prototype.map.call(els, function (el) { return { el: el, to: n0(el.getAttribute('data-count')) }; });
        items.forEach(function (it) { it.el.textContent = fmt(it.el, 0); });
        function step(ts) {
            if (token !== state.anim) return;
            if (t0 === null) t0 = ts;
            var k = Math.min(1, (ts - t0) / dur), e = 1 - Math.pow(1 - k, 3);
            items.forEach(function (it) { it.el.textContent = fmt(it.el, it.to * e); });
            if (k < 1) raf(step);
        }
        raf(step);
    }

    function wireAvatars(body) {
        body.querySelectorAll('.credits-avatar img').forEach(function (img) {
            img.addEventListener('error', function () {
                img.parentNode.classList.add('credits-avatar-fallback');
                img.remove();
            });
        });
    }

    function renderLeaderboardOnly() {
        var allTime = (state.data.all_time && state.data.all_time.contributors) || [];
        var lb = $('creditsLb');
        if (!lb) return;
        lb.innerHTML = (state.tab === 'commits' ? legend(true) : '') +
            contributorList(allTime, state.tab, { highlight: true, stacked: true });
        wireAvatars(lb);
        document.querySelectorAll('.credits-tab').forEach(function (t) {
            var on = t.getAttribute('data-tab') === state.tab;
            t.classList.toggle('active', on);
            t.setAttribute('aria-selected', on ? 'true' : 'false');
        });
    }

    function render() {
        var page = state.pages[state.index];
        if (!page) return;
        var last = state.index === state.pages.length - 1;
        $('creditsTitle').textContent = state.index === 0 ? 'Clyde 1.0' : 'Clyde 1.0 \u00b7 Credits';
        var body = $('creditsBody');
        body.innerHTML = page.leaderboard ? leaderboardHtml(state.data) : page.html;
        body.scrollTop = 0;
        wireAvatars(body);
        countUp(body);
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

    function open(data, markSeen, version) {
        if (state.open || !$('creditsPopup')) return;
        state.data = data;
        state.version = version || '';
        state.pages = buildPages(data, version);
        state.index = 0;
        state.tab = 'commits';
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
        state.anim++;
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
        $('creditsBody').addEventListener('click', function (e) {
            var t = e.target.closest ? e.target.closest('.credits-tab') : null;
            if (!t) return;
            var k = t.getAttribute('data-tab');
            if (METRICS[k] && k !== state.tab) { state.tab = k; renderLeaderboardOnly(); }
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
                    if (res && res.success && res.data) open(res.data, false, res.version);
                });
            });
        });

        if (isSkippedPage()) return;
        fetchCredits(false).then(function (res) {
            if (res && res.success && res.show && res.data) open(res.data, true, res.version);
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();

    window.ClydeCredits = { open: function (d, v) { open(d, false, v); }, close: close };
})();
