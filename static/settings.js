// Settings page: the automatic paging rules (what Forewarned's changes page,
// where, with what signalling and message) and the two-tone (QCII) pagers.
// Typing updates the model in place; structural changes (toggles, adding,
// removing) redraw only the card they touch, so fields never lose focus.

const $ = id => document.getElementById(id);

// ---------------------------------------------------------------------------
//  API (same token handling as the dispatch console)
// ---------------------------------------------------------------------------

function apiToken() {
    try { return localStorage.getItem('ccpApiToken') || ''; } catch (e) { return ''; }
}

function askToken() {
    const t = window.prompt('Saving settings needs the API token (web.api_token):', '');
    if (t !== null) { try { localStorage.setItem('ccpApiToken', t); } catch (e) { /* private mode */ } }
    return t;
}

async function apiGet(url) {
    const r = await fetch(url, { cache: 'no-store' });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
}

async function apiPost(url, data, { prompt = true } = {}) {
    const send = () => fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Api-Token': apiToken() },
        body: JSON.stringify(data || {}),
    });
    let r = await send();
    if (r.status === 401 && prompt && askToken() !== null) r = await send();
    if (!r.ok) {
        let msg = `HTTP ${r.status}`;
        try { msg = (await r.json()).error || msg; } catch (e) { /* not JSON */ }
        throw new Error(msg);
    }
    return r.json();
}

// ---------------------------------------------------------------------------
//  Small DOM helpers
// ---------------------------------------------------------------------------

function el(tag, props = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
        if (k === 'class') e.className = v;
        else if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
        else if (k in e) e[k] = v;
        else e.setAttribute(k, v);
    }
    for (const c of children) if (c != null) e.append(c);
    return e;
}

function chip(text, on, onToggle, extra = '', small = '') {
    const b = el('button', { class: `chip ${extra}`, type: 'button', 'aria-pressed': on ? 'true' : 'false' }, text);
    if (small) b.append(el('small', {}, small));
    b.addEventListener('click', () => {
        const now = b.getAttribute('aria-pressed') !== 'true';
        b.setAttribute('aria-pressed', now ? 'true' : 'false');
        onToggle(now);
    });
    return b;
}

function select(options, value, onChange) {
    const s = el('select');
    for (const [v, label] of options) s.append(new Option(label, v));
    s.value = value;
    s.addEventListener('change', () => onChange(s.value));
    return s;
}

function labelled(text, ...children) {
    return el('div', {}, el('span', { class: 'field-label' }, text), ...children);
}

function setStatus(id, text, kind = '') {
    const e = $(id);
    e.textContent = text;
    e.className = `status ${kind}`;
}

function showSource(id, saved) {
    const e = $(id);
    e.textContent = saved ? 'Saved here (replaces config.yaml)' : 'From config.yaml';
    e.classList.toggle('saved', saved);
}

const dirty = { routing: false, signalling: false };

function markDirty(kind) {
    dirty[kind] = true;
    $(`${kind}-save`).disabled = false;
    setStatus(`${kind}-status`, 'Unsaved changes');
}

function markClean(kind, text) {
    dirty[kind] = false;
    $(`${kind}-save`).disabled = true;
    setStatus(`${kind}-status`, text || '', text ? 'ok' : '');
}

// ---------------------------------------------------------------------------
//  Automatic paging rules
// ---------------------------------------------------------------------------

let meta = null;          // events, levels, destinations, alert tones, pagers
let rules = [];           // editor copies

const OPS = [['is', 'is'], ['contains', 'contains'], ['at_least', 'at least']];
const LEVEL_FIELDS = new Set(['level', 'previous_level']);
const SUGGEST = { level: 'dl-levels', previous_level: 'dl-levels', direction: 'dl-direction',
                  state: 'dl-eoc', previous_state: 'dl-eoc' };

function fromServer(r) {
    return {
        name: r.name || '',
        enabled: r.enabled !== false,
        events: [...(r.events || [])],
        conditions: (r.conditions || []).map(c => ({ field: c.field, op: c.op, values: [...c.values] })),
        destinations: [...(r.destinations || [])],
        sigMode: (r.pagers || []).length ? 'qcii' : (r.sound ? 'tone' : ''),
        sound: r.sound || '',
        pagers: [...(r.pagers || [])],
        msgMode: r.message == null ? 'default' : (r.message === '' ? 'none' : 'custom'),
        message: r.message || '',
    };
}

function toServer(r) {
    return {
        name: r.name.trim(),
        enabled: r.enabled,
        events: r.events,
        conditions: r.conditions.filter(c => c.field && c.values.length),
        destinations: r.destinations,
        sound: r.sigMode === 'tone' ? r.sound : '',
        pagers: r.sigMode === 'qcii' ? r.pagers : [],
        message: r.msgMode === 'default' ? null : (r.msgMode === 'none' ? '' : r.message),
    };
}

function eventInfo(id) { return meta.events.find(e => e.id === id); }

function fieldsFor(rule) {
    const evs = rule.events.length ? rule.events : meta.events.map(e => e.id);
    const set = new Set();
    for (const id of evs) for (const f of eventInfo(id).fields) set.add(f);
    for (const c of rule.conditions) if (c.field) set.add(c.field);
    return [...set];
}

function loadRouting(data) {
    meta = data;
    rules = data.rules.map(fromServer);
    $('dl-levels').replaceChildren(...data.levels.map(l => new Option('', l)));
    $('dl-eoc').replaceChildren(...data.eoc_states.map(s => new Option('', s)));
    showSource('routing-source', data.saved);
    renderRules();
}

function renderRules() {
    const list = $('rules');
    if (!rules.length) {
        list.replaceChildren(el('li', { class: 'cond-none' }, 'No rules - nothing is paged automatically.'));
        return;
    }
    list.replaceChildren(...rules.map((r, i) => ruleCard(r, i)));
}

function redraw(i) {
    const card = $('rules').children[i];
    if (card) card.replaceWith(ruleCard(rules[i], i));
}

function ruleCard(r, i) {
    const li = el('li', { class: `rule${r.enabled ? '' : ' off'}` });
    const change = () => markDirty('routing');

    // head: on/off, name, order, delete
    const on = el('input', { type: 'checkbox', checked: r.enabled });
    on.addEventListener('change', () => { r.enabled = on.checked; li.classList.toggle('off', !r.enabled); change(); });
    const name = el('input', { type: 'text', class: 'name-in', value: r.name, placeholder: 'Rule name', maxLength: 80,
                               'aria-label': 'Rule name' });
    name.addEventListener('input', () => { r.name = name.value; change(); });
    const move = (d) => {
        const j = i + d;
        if (j < 0 || j >= rules.length) return;
        [rules[i], rules[j]] = [rules[j], rules[i]];
        renderRules();
        change();
    };
    const head = el('div', { class: 'rule-head' },
        el('label', { class: 'switch', title: 'Turn this rule on or off' }, on, 'On'),
        name,
        el('button', { class: 'icon-btn', type: 'button', title: 'Move up', 'aria-label': 'Move up',
                       disabled: i === 0, on: { click: () => move(-1) } }, '↑'),
        el('button', { class: 'icon-btn', type: 'button', title: 'Move down', 'aria-label': 'Move down',
                       disabled: i === rules.length - 1, on: { click: () => move(1) } }, '↓'),
        el('button', { class: 'icon-btn danger', type: 'button', title: 'Delete rule', 'aria-label': 'Delete rule',
                       on: { click: () => {
                           if (!confirm(`Delete the rule "${r.name || 'unnamed'}"?`)) return;
                           rules.splice(i, 1); renderRules(); change();
                       } } }, '✕'));

    // when: event types
    const when = labelled('When Forewarned reports',
        el('div', { class: 'chips' }, ...meta.events.map(ev => chip(ev.label, r.events.includes(ev.id), now => {
            r.events = now ? [...r.events, ev.id] : r.events.filter(x => x !== ev.id);
            change();
            redraw(i);                       // condition fields and placeholders follow the events
        }))));
    when.classList.add('wide');

    // only if: conditions
    const fields = fieldsFor(r);
    const conds = el('div', { class: 'conds' });
    if (!r.conditions.length) conds.append(el('p', { class: 'cond-none' }, 'Every time (no conditions)'));
    r.conditions.forEach((c, k) => {
        const values = el('input', { type: 'text', class: 'cond-values', value: c.values.join(', '),
                                     placeholder: 'value, or a, b, c', 'aria-label': 'Values' });
        if (SUGGEST[c.field]) values.setAttribute('list', SUGGEST[c.field]);
        values.addEventListener('input', () => {
            c.values = values.value.split(',').map(v => v.trim()).filter(Boolean);
            change();
        });
        const ops = LEVEL_FIELDS.has(c.field) ? OPS : OPS.filter(o => o[0] !== 'at_least');
        conds.append(el('div', { class: 'cond' },
            select(fields.map(f => [f, f.replace(/_/g, ' ')]), c.field, v => {
                c.field = v;
                if (c.op === 'at_least' && !LEVEL_FIELDS.has(v)) c.op = 'is';
                change(); redraw(i);
            }),
            select(ops, c.op, v => { c.op = v; change(); }),
            values,
            el('button', { class: 'icon-btn danger', type: 'button', title: 'Remove condition', 'aria-label': 'Remove condition',
                           on: { click: () => { r.conditions.splice(k, 1); change(); redraw(i); } } }, '✕')));
    });
    const onlyIf = labelled('Only if',
        conds,
        el('button', { class: 'mini-btn', type: 'button', style: 'margin-top:8px',
                       on: { click: () => {
                           r.conditions.push({ field: fields.includes('level') ? 'level' : fields[0], op: 'is', values: [] });
                           change(); redraw(i);
                       } } }, '+ Add condition'));
    onlyIf.classList.add('wide');

    // send to: destinations
    const dests = labelled('Page',
        el('div', { class: 'chips' }, ...meta.destinations.map(d => chip(d.name, r.destinations.includes(d.id), now => {
            r.destinations = now ? [...r.destinations, d.id] : r.destinations.filter(x => x !== d.id);
            change();
        }, 'dest', d.backend))));
    if (!meta.destinations.length) dests.append(el('p', { class: 'cond-none' }, 'No paging destinations in config.yaml'));

    // signalling first
    const sig = el('div', { class: 'sig-row' },
        select([['', 'None'], ['tone', 'Alert tone'], ['qcii', 'QCII (Two-Tone)']], r.sigMode, v => {
            r.sigMode = v;
            if (v === 'tone' && !r.sound && meta.alert_tones.length) r.sound = meta.alert_tones[0].id;
            change(); redraw(i);
        }));
    if (r.sigMode === 'tone') {
        sig.append(select(meta.alert_tones.map(t => [t.id, t.label]), r.sound, v => { r.sound = v; change(); }));
    }
    const signalling = labelled('Signalling first', sig);
    if (r.sigMode === 'qcii') {
        signalling.append(meta.pagers.length
            ? el('div', { class: 'chips sig-pagers' }, ...meta.pagers.map(p => chip(p.name, r.pagers.includes(p.id), now => {
                r.pagers = now ? [...r.pagers, p.id] : r.pagers.filter(x => x !== p.id);
                change();
            })))
            : el('p', { class: 'cond-none sig-pagers' }, 'No pagers yet - add them under Signalling'));
    }

    // message
    const firstEvent = r.events[0] || meta.events[0].id;
    const preview = el('div', { class: 'preview' });
    const text = el('textarea', { rows: 2, maxLength: 2000, value: r.message,
                                  placeholder: eventInfo(firstEvent).default_message, 'aria-label': 'Message' });
    text.addEventListener('input', () => { r.message = text.value; change(); schedulePreview(r, preview); });
    const insert = f => {
        const tok = `{${f}}`;
        const s = text.selectionStart ?? text.value.length, e = text.selectionEnd ?? s;
        text.value = text.value.slice(0, s) + tok + text.value.slice(e);
        text.focus();
        text.selectionStart = text.selectionEnd = s + tok.length;
        text.dispatchEvent(new Event('input'));
    };
    const msgFields = el('div', { class: 'fields' }, el('span', { class: 'lead' }, 'Insert:'),
        ...fieldsFor({ ...r, conditions: [] }).map(f => el('button', { class: 'field-chip', type: 'button',
                                                                        on: { click: () => insert(f) } }, `{${f}}`)));
    const message = labelled('Message spoken',
        el('div', { class: 'msg-mode' }, select(
            [['default', 'Default for the event'], ['custom', 'Custom message'], ['none', 'Nothing - signalling only']],
            r.msgMode, v => { r.msgMode = v; change(); redraw(i); })));
    if (r.msgMode === 'custom') message.append(text, msgFields);
    message.append(preview);
    message.classList.add('wide');
    schedulePreview(r, preview, 0);

    li.append(head, el('div', { class: 'rule-body' }, when, onlyIf, dests, signalling, message));
    return li;
}

const previewTimers = new WeakMap();

function schedulePreview(r, box, delay = 400) {
    clearTimeout(previewTimers.get(box));
    previewTimers.set(box, setTimeout(async () => {
        if (r.msgMode === 'none') {
            box.replaceChildren(el('span', { class: 'lead' }, 'Spoken'), 'Nothing - only the signalling is sent');
            return;
        }
        const event = r.events[0] || meta.events[0].id;
        try {
            const p = await apiPost('/api/settings/routing/preview',
                { event, message: r.msgMode === 'custom' ? r.message : null }, { prompt: false });
            box.replaceChildren(el('span', { class: 'lead' }, `Example - ${eventInfo(event).label}`), p.text || '(empty)');
        } catch (e) {
            box.replaceChildren(el('span', { class: 'lead' }, 'Example'), e.message);
        }
    }, delay));
}

async function saveRouting() {
    const bad = rules.findIndex(r => !r.name.trim());
    if (bad >= 0) { setStatus('routing-status', `Rule ${bad + 1} needs a name`, 'error'); return; }
    $('routing-save').disabled = true;
    setStatus('routing-status', 'Saving...');
    try {
        loadRouting(await apiPost('/api/settings/routing', { rules: rules.map(toServer) }));
        markClean('routing', 'Saved - in use now');
    } catch (e) {
        $('routing-save').disabled = false;
        setStatus('routing-status', e.message, 'error');
    }
}

async function resetRouting() {
    if (!confirm('Throw away the rules saved here and go back to alert_routing in config.yaml?')) return;
    try {
        loadRouting(await apiPost('/api/settings/routing/reset'));
        markClean('routing', 'Back to config.yaml');
    } catch (e) { setStatus('routing-status', e.message, 'error'); }
}

// ---------------------------------------------------------------------------
//  Two-tone pagers
// ---------------------------------------------------------------------------

let sigMeta = null;
let pagers = [];

function slug(text) {
    return text.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 40);
}

function resolveTone(text) {
    const s = String(text || '').trim();
    if (!s) return null;
    if (sigMeta.codes[s] != null) return { hz: sigMeta.codes[s], how: `code ${s}` };
    const g = s.match(/^(\d{1,2})\s*-\s*(\d)$/);
    if (g) {
        const group = sigMeta.groups[g[1]];
        return group ? { hz: group[Number(g[2])], how: `group ${g[1]} tone ${g[2]}` } : { error: `no group ${g[1]}` };
    }
    const hz = Number(s.replace(/\s*hz$/i, ''));
    if (!Number.isFinite(hz)) return { error: 'Hz, a code (111) or group-tone (1-1)' };
    if (hz < 250 || hz > 3500) return { error: '250-3500 Hz' };
    return { hz };
}

function loadSignalling(data) {
    sigMeta = data;
    pagers = data.pagers.map(p => ({
        name: p.name || '', id: p.id, idTouched: true,
        type: p.stack ? 'stack' : ((p.tones || []).length === 1 ? 'single' : 'two'),
        a: (p.tones || [])[0] || '', b: (p.tones || [])[1] || '', stack: [...(p.stack || [])],
    }));
    for (const k of Object.keys(data.timing)) $(`t-${k}`).value = data.timing[k];
    showSource('signalling-source', data.saved);
    renderPagers();
}

function renderPagers() {
    const list = $('pagers');
    if (!pagers.length) {
        list.replaceChildren(el('li', { class: 'cond-none' }, 'No pagers yet.'));
        return;
    }
    list.replaceChildren(...pagers.map((p, i) => pagerRow(p, i)));
}

function toneCell(p, key, label) {
    const out = el('span', { class: 'resolved' });
    const show = () => {
        const r = resolveTone(p[key]);
        out.classList.toggle('bad', !!(r && r.error));
        out.textContent = !r ? '' : r.error ? r.error : `${r.hz} Hz${r.how ? ' (' + r.how + ')' : ''}`;
        input.classList.toggle('bad', !!(r && r.error));
    };
    const input = el('input', { type: 'text', value: p[key], placeholder: label, 'aria-label': label, inputMode: 'decimal' });
    input.addEventListener('input', () => { p[key] = input.value; show(); markDirty('signalling'); });
    show();
    return el('div', { class: 'tone-cell' }, input, out);
}

function pagerRow(p, i) {
    const change = () => markDirty('signalling');
    const name = el('input', { type: 'text', value: p.name, placeholder: 'Name', maxLength: 60, 'aria-label': 'Name' });
    const id = el('input', { type: 'text', value: p.id, placeholder: 'id', maxLength: 40, 'aria-label': 'ID',
                             title: 'Used in routing rules and the API (letters, digits, _ and -)' });
    name.addEventListener('input', () => {
        p.name = name.value;
        if (!p.idTouched) { p.id = slug(p.name); id.value = p.id; }
        change();
    });
    id.addEventListener('input', () => { p.id = id.value.trim(); p.idTouched = true; change(); });
    const type = select([['two', 'Two-tone'], ['single', 'Single tone'], ['stack', 'Stack of pagers']], p.type, v => {
        p.type = v; change(); renderPagers();
    });
    let tones;
    if (p.type === 'stack') {
        const others = pagers.filter(o => o !== p && o.type !== 'stack' && o.id);
        tones = others.length
            ? el('div', { class: 'chips' }, ...others.map(o => chip(o.name || o.id, p.stack.includes(o.id), now => {
                p.stack = now ? [...p.stack, o.id] : p.stack.filter(x => x !== o.id);
                change();
            })))
            : el('p', { class: 'cond-none' }, 'Add some two-tone pagers first');
    } else {
        tones = el('div', { class: `tones-in${p.type === 'single' ? ' single' : ''}` },
            toneCell(p, 'a', p.type === 'single' ? 'Tone' : 'Tone A'),
            p.type === 'two' ? toneCell(p, 'b', 'Tone B') : null);
    }
    return el('li', { class: 'pager' }, name, id, type, el('div', { class: 'tone-col' }, tones),
        el('button', { class: 'icon-btn danger', type: 'button', title: 'Delete pager', 'aria-label': 'Delete pager',
                       on: { click: () => {
                           if (!confirm(`Delete the pager "${p.name || p.id || 'unnamed'}"?`)) return;
                           pagers.splice(i, 1);
                           for (const o of pagers) o.stack = o.stack.filter(x => x !== p.id);
                           renderPagers(); change();
                       } } }, '✕'));
}

async function saveSignalling() {
    const data = {
        pagers: pagers.map(p => p.type === 'stack'
            ? { id: p.id, name: p.name.trim(), stack: p.stack }
            : { id: p.id, name: p.name.trim(), tones: p.type === 'single' ? [p.a] : [p.a, p.b] }),
        timing: Object.fromEntries(Object.keys(sigMeta.timing).map(k => [k, Number($(`t-${k}`).value)])),
    };
    $('signalling-save').disabled = true;
    setStatus('signalling-status', 'Saving...');
    try {
        loadSignalling(await apiPost('/api/settings/signalling', data));
        markClean('signalling', 'Saved - in use now');
        loadRouting(await apiGet('/api/settings/routing'));       // the rules' pager list follows
    } catch (e) {
        $('signalling-save').disabled = false;
        setStatus('signalling-status', e.message, 'error');
    }
}

async function resetSignalling() {
    if (!confirm('Throw away the pagers saved here and go back to two_tone in config.yaml?')) return;
    try {
        loadSignalling(await apiPost('/api/settings/signalling/reset'));
        markClean('signalling', 'Back to config.yaml');
        loadRouting(await apiGet('/api/settings/routing'));
    } catch (e) { setStatus('signalling-status', e.message, 'error'); }
}

// ---------------------------------------------------------------------------

function showTab(name) {
    for (const t of ['routing', 'signalling']) {
        $(`tab-${t}`).setAttribute('aria-selected', t === name ? 'true' : 'false');
        $(`panel-${t}`).classList.toggle('hidden', t !== name);
    }
    history.replaceState(null, '', `#${name}`);
}

document.addEventListener('DOMContentLoaded', async () => {
    $('tab-routing').addEventListener('click', () => showTab('routing'));
    $('tab-signalling').addEventListener('click', () => showTab('signalling'));
    showTab(location.hash === '#signalling' ? 'signalling' : 'routing');

    $('rule-add').addEventListener('click', () => {
        rules.push(fromServer({ name: '', events: ['level_changed'], destinations: [] }));
        renderRules();
        markDirty('routing');
        const names = $('rules').querySelectorAll('.name-in');
        names[names.length - 1].focus();
    });
    $('routing-save').addEventListener('click', saveRouting);
    $('routing-reset').addEventListener('click', resetRouting);

    $('pager-add').addEventListener('click', () => {
        pagers.push({ name: '', id: '', idTouched: false, type: 'two', a: '', b: '', stack: [] });
        renderPagers();
        markDirty('signalling');
        const rows = $('pagers').querySelectorAll('.pager input[type=text]');
        rows[rows.length - 4]?.focus();
    });
    document.querySelectorAll('.timing input').forEach(i => i.addEventListener('input', () => markDirty('signalling')));
    $('signalling-save').addEventListener('click', saveSignalling);
    $('signalling-reset').addEventListener('click', resetSignalling);

    window.addEventListener('beforeunload', e => {
        if (dirty.routing || dirty.signalling) { e.preventDefault(); e.returnValue = ''; }
    });

    try {
        const [r, s] = await Promise.all([apiGet('/api/settings/routing'), apiGet('/api/settings/signalling')]);
        loadSignalling(s);
        loadRouting(r);
    } catch (e) {
        setStatus('routing-status', `Could not load settings: ${e.message}`, 'error');
    }
});
