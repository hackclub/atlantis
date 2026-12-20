import { init as fusionViewer } from './fusion_viewer.js';

// The Onshape card on the review pages (root/_rv_onshape.html). An Onshape
// link has no file to fetch, so this asks the site, which reads the document
// through Onshape's API as the reviewer (onshape.py) and answers with each
// tab's parts already meshed and its feature list. The document's Part
// Studios and Assemblies are tabs along the bottom, as in Onshape; each one
// opens in the viewer the Fusion card uses, with its browser, measuring,
// properties and feature list.
//
// Onshape meshes every face on its own, so a part's edges are where two of
// its faces meet: found here, they cost no call to Onshape and come out as
// exactly the model's edges, one curve per pair of faces.

const SVG = (inner) => `<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">${inner}</svg>`;
// Fixed markup in the spirit of Onshape's own tab icons, never file data.
const TAB_ICONS = {
    PARTSTUDIO: SVG('<path d="M2.5 5.5L8 3l5.5 2.5v5.5L8 13.5 2.5 11z" fill="#9cc3ea" stroke="#1f5fa8" stroke-width=".9"/><path d="M2.5 5.5L8 8l5.5-2.5M8 8v5.5" fill="none" stroke="#1f5fa8" stroke-width=".9"/>'),
    ASSEMBLY: SVG('<path d="M1.5 6.5l4-2 4 2v4l-4 2-4-2z" fill="#a9d7a1" stroke="#2f7a3a" stroke-width=".9"/><path d="M7.5 4.5l4-2 3 1.5v4l-3 1.5" fill="#d6ecd2" stroke="#2f7a3a" stroke-width=".9"/>'),
};

// The feature types Onshape names its features by, mapped to the viewer's
// icons and dialog titles.
const KINDS = {
    newSketch: ['sketch', 'Sketch'], extrude: ['extrude', 'Extrude'], revolve: ['revolve', 'Revolve'],
    sweep: ['extrude', 'Sweep'], loft: ['extrude', 'Loft'], thicken: ['extrude', 'Thicken'],
    fillet: ['fillet', 'Fillet'], chamfer: ['chamfer', 'Chamfer'], hole: ['hole', 'Hole'],
    booleanBodies: ['combine', 'Boolean'], transform: ['move', 'Transform'], splitPart: ['split', 'Split'],
    mirror: ['mirror', 'Mirror'], linearPattern: ['pattern', 'Linear Pattern'],
    circularPattern: ['pattern', 'Circular Pattern'], curvePattern: ['pattern', 'Curve Pattern'],
    shell: ['shell', 'Shell'], cPlane: ['plane', 'Plane'], mate: ['other', 'Mate'],
};

const ONSHAPE = {
    name: 'Onshape',
    properties: true,
    bodiesLabel: 'Parts',
    bodyWords: ['part', 'parts'],
    componentWord: 'instances',
    // The feature list names the sketches, but their curves aren't fetched.
    noSketches: true,
    hiddenNote: (label) => `${label} is hidden in the document.`,
    noTimeline: 'No features in this tab.',
    history: (count) => (count ? `${count} feature${count === 1 ? '' : 's'}` : 'no features'),
    featureNote: (step) => (step.state ? `${step.state}. ` : '') + 'Read-only, as Onshape gave it.',
};

function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

function floats(base64) {
    if (!base64) return null;
    const raw = atob(base64);
    const bytes = new Uint8Array(raw.length);
    for (let k = 0; k < raw.length; k++) bytes[k] = raw.charCodeAt(k);
    return new Float32Array(bytes.buffer);
}

async function getJson(url) {
    const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
    let body = null;
    try { body = await response.json(); } catch { /* answered below */ }
    if (!response.ok || !body?.ok) {
        const error = new Error(body?.message || `the site answered ${response.status}`);
        error.body = body;
        throw error;
    }
    return body;
}

// The edges of a part: every triangle side that two different faces share
// (or that only one triangle has), grouped by the pair of faces and chained
// into curves, so measuring picks a whole edge.
function edgesOf(positions, faceStarts) {
    const count = positions.length / 9;
    let span = 0;
    for (let k = 0; k < positions.length; k++) span = Math.max(span, Math.abs(positions[k]));
    const step = (span || 1) * 1e-6;
    const key = (v) => `${Math.round(positions[v * 3] / step)},${Math.round(positions[v * 3 + 1] / step)},${Math.round(positions[v * 3 + 2] / step)}`;
    const sides = new Map();
    let face = 0;
    for (let t = 0; t < count; t++) {
        while (face + 1 < faceStarts.length && faceStarts[face + 1] <= t) face++;
        const keys = [key(t * 3), key(t * 3 + 1), key(t * 3 + 2)];
        for (let e = 0; e < 3; e++) {
            const [a, b] = [keys[e], keys[(e + 1) % 3]];
            if (a === b) continue;
            const id = a < b ? `${a}|${b}` : `${b}|${a}`;
            let side = sides.get(id);
            if (!side) {
                side = { a, b, from: t * 3 + e, to: t * 3 + (e + 1) % 3, faces: new Set(), uses: 0 };
                sides.set(id, side);
            }
            side.faces.add(face);
            side.uses++;
        }
    }
    const groups = new Map();
    for (const side of sides.values()) {
        if (side.faces.size < 2 && side.uses !== 1) continue;
        const pair = [...side.faces].sort((x, y) => x - y).join('|');
        if (!groups.has(pair)) groups.set(pair, []);
        groups.get(pair).push(side);
    }
    const out = [];
    const starts = [];
    const point = (v) => [positions[v * 3], positions[v * 3 + 1], positions[v * 3 + 2]];
    for (const group of groups.values()) {
        // Chained end to end, so a curve's segments come in order.
        const byEnd = new Map();
        for (const side of group) {
            for (const end of [side.a, side.b]) {
                if (!byEnd.has(end)) byEnd.set(end, []);
                byEnd.get(end).push(side);
            }
        }
        const used = new Set();
        // Open chains are walked from an end; what is left is closed loops.
        const isEnd = (side) => byEnd.get(side.a).length === 1 || byEnd.get(side.b).length === 1;
        const ordered = [...group.filter(isEnd), ...group.filter((side) => !isEnd(side))];
        for (const first of ordered) {
            if (used.has(first)) continue;
            starts.push(out.length / 6);
            let side = first;
            let at = byEnd.get(first.a).length === 1 || byEnd.get(first.b).length !== 1 ? first.a : first.b;
            while (side && !used.has(side)) {
                used.add(side);
                const forward = side.a === at;
                const [p, q] = forward ? [side.from, side.to] : [side.to, side.from];
                const [startKey, endKey] = forward ? [side.a, side.b] : [side.b, side.a];
                const [from, to] = key(p) === startKey ? [p, q] : [q, p];
                out.push(...point(from), ...point(to));
                at = endKey;
                side = (byEnd.get(at) || []).find((next) => !used.has(next));
            }
        }
    }
    return { edges: out.length ? Float32Array.from(out) : null, edgeStarts: Uint32Array.from(starts) };
}

// One part as the viewer draws a body, placed by `transform` (Onshape's
// row-major 4x4, in metres) when it is an assembly occurrence.
function bodyOf(part, name, transform = null) {
    let triangles = floats(part.positions);
    let normals = floats(part.normals);
    if (transform) {
        const m = transform;
        triangles = triangles.slice();
        for (let k = 0; k < triangles.length; k += 3) {
            const [x, y, z] = [triangles[k], triangles[k + 1], triangles[k + 2]];
            triangles[k] = m[0] * x + m[1] * y + m[2] * z + m[3] * 100;
            triangles[k + 1] = m[4] * x + m[5] * y + m[6] * z + m[7] * 100;
            triangles[k + 2] = m[8] * x + m[9] * y + m[10] * z + m[11] * 100;
        }
        if (normals) {
            normals = normals.slice();
            for (let k = 0; k < normals.length; k += 3) {
                const [x, y, z] = [normals[k], normals[k + 1], normals[k + 2]];
                normals[k] = m[0] * x + m[1] * y + m[2] * z;
                normals[k + 1] = m[4] * x + m[5] * y + m[6] * z;
                normals[k + 2] = m[8] * x + m[9] * y + m[10] * z;
            }
        }
    }
    const faceStarts = Uint32Array.from(part.faceStarts || [0]);
    const body = {
        name, triangles, normals, faceStarts,
        ...edgesOf(triangles, faceStarts),
        color: part.color || null,
        hidden: Boolean(part.hidden),
        appearanceName: null,
        material: part.material || null,
        density: part.density || null,
    };
    if (part.faceColors) {
        const colors = new Float32Array(triangles.length);
        part.faceColors.forEach((rgb, k) => {
            const from = faceStarts[k] * 9;
            const to = k + 1 < faceStarts.length ? faceStarts[k + 1] * 9 : colors.length;
            for (let v = from; v < to; v += 3) colors.set(rgb || part.color || [0.63, 0.63, 0.63], v);
        });
        body.colors = colors;
    }
    return body;
}

function stepsOf(features) {
    return (features || []).map((feature) => {
        const [kind, title] = KINDS[feature.type] || ['other', null];
        const state = feature.suppressed ? 'Suppressed' : feature.failed ? 'Failed to regenerate' : '';
        return {
            name: feature.name,
            kind,
            title: title || feature.name,
            sketch: feature.type === 'newSketch',
            parameters: feature.parameters || [],
            settings: feature.settings || [],
            state,
        };
    });
}

// Onshape's length units as the viewer's.
const UNITS = { inch: 'in', foot: 'in', yard: 'in', millimeter: 'mm', centimeter: 'cm', meter: 'mm' };

// A tab's answer as the design the viewer draws. A Part Studio's feature
// list comes apart, when the timeline is opened, so its timeline is null.
function designOf(data) {
    const base = {
        name: data.tab.name, rootName: null, timeline: data.features ? stepsOf(data.features) : null,
        unit: UNITS[String(data.tab.units || '').toLowerCase()] || 'mm',
        hiddenBodies: [], references: [], upAxis: 'z', material: null, picture: null,
    };
    if (data.kind === 'PARTSTUDIO') {
        const bodies = data.bodies.map((part) => bodyOf(part, part.name || 'Part'));
        return { ...base, components: [{ name: null, bodies, sketches: [], planes: [], hidden: [] }] };
    }
    // An assembly: each instance at its top level is a component in the
    // browser, holding its parts placed where the assembly puts them.
    const groups = new Map();
    for (const occurrence of data.occurrences) {
        const part = data.parts[occurrence.part];
        if (!part) continue;
        const top = occurrence.path[0] || part.name;
        if (!groups.has(top)) groups.set(top, { name: top, label: top, bodies: [], sketches: [], planes: [], hidden: [] });
        const name = occurrence.path.length > 1 ? occurrence.path.slice(1).join(' / ') : (part.name || top);
        const body = bodyOf(part, name, occurrence.transform);
        // Hiding a part in its Part Studio doesn't hide it in an assembly.
        body.hidden = Boolean(occurrence.hidden);
        groups.get(top).bodies.push(body);
    }
    const components = [{ name: null, bodies: [], sketches: [], planes: [], hidden: [] }, ...groups.values()];
    // Mates as joints between the components, frames in centimetres.
    const indexOf = (name) => { const k = components.findIndex((c, i) => i && c.name === name); return k > 0 ? k : null; };
    const cm = (v) => v.map((x) => x * 100);
    const joints = (data.joints || []).map((joint) => ({
        name: joint.name, type: joint.type, label: joint.label,
        a: indexOf(joint.a), b: indexOf(joint.b),
        origin: cm(joint.origin), x: joint.x, z: joint.z,
    })).filter((joint) => joint.a !== null && joint.b !== null);
    const grounded = (data.fixed || []).map(indexOf).filter((k) => k !== null);
    return { ...base, components, joints, grounded };
}

export function init(card) {
    if (card.dataset.onshapeStarted) return;
    card.dataset.onshapeStarted = '1';
    const statusLine = card.querySelector('[data-onshape-status]');
    const summary = card.querySelector('[data-onshape-summary]');
    const strip = card.querySelector('[data-onshape-tabs]');
    const preview = card.querySelector('[data-onshape-preview]');
    const template = card.querySelector('[data-onshape-viewer-template]');
    const connect = card.querySelector('[data-onshape-connect]');
    const foot = card.querySelector('[data-onshape-foot]');
    const status = (text) => { statusLine.hidden = !text; statusLine.textContent = text || ''; };

    let current = null;
    let picked = null;

    function showTab(tab, button) {
        picked?.classList.remove('is-selected');
        picked?.setAttribute('aria-selected', 'false');
        picked = button;
        button.classList.add('is-selected');
        button.setAttribute('aria-selected', 'true');
        current?.destroy();
        current = null;
        const host = el('div', 'rv-zip-viewer rv-onshape-viewer');
        const head = el('div', 'rv-zip-viewer-head');
        head.append(el('span', 'rv-zip-viewer-name', tab.name), el('span', 'rv-zip-viewer-summary', ''));
        head.lastChild.dataset.fusionSummary = '';
        host.append(head, template.content.cloneNode(true));
        if (tab.type === 'ASSEMBLY') {
            host.querySelector('[data-fusion-pane-title]').textContent = 'Instances';
            host.querySelector('.rv-fusion-browser').setAttribute('aria-label', 'Instances');
            host.querySelector('[data-fusion-timeline]').setAttribute('aria-label', 'Mates');
        }
        preview.replaceChildren(host);
        preview.hidden = false;
        current = fusionViewer(host, {
            ...ONSHAPE,
            noTimeline: tab.type === 'ASSEMBLY' ? 'No mates in this assembly.' : ONSHAPE.noTimeline,
            history: tab.type === 'ASSEMBLY'
                ? (count) => (count ? `${count} mate${count === 1 ? '' : 's'}` : 'no mates')
                : ONSHAPE.history,
            async load(update) {
                update(`Reading ${tab.name} from Onshape…`);
                return getJson(tab.url);
            },
            read: async (data) => designOf(data),
            timelineButton: 'Show the feature list',
            timelineButtonTitle: 'Read this Part Studio\'s features from Onshape',
            loadTimeline: async () => stepsOf((await getJson(tab.featuresUrl)).features),
        });
    }

    status('Opening the document…');
    getJson(card.dataset.onshapeUrl)
        .then((doc) => {
            status('');
            summary.textContent = [
                `${doc.tabs.length} tab${doc.tabs.length === 1 ? '' : 's'} to preview`,
                doc.otherTabs ? `${doc.otherTabs} other` : null,
            ].filter(Boolean).join(' · ');
            foot.hidden = false;
            foot.querySelector('[data-onshape-link]').href = doc.link;
            foot.querySelector('[data-onshape-as]').textContent = `Read as ${doc.as}`;
            foot.querySelector('[data-onshape-disconnect]').hidden = doc.as === "the site's Onshape key";
            if (!doc.tabs.length) {
                status('This document has no Part Studios or Assemblies to preview.');
                return;
            }
            strip.setAttribute('role', 'tablist');
            let first = null;
            for (const tab of doc.tabs) {
                const button = el('button', 'rv-onshape-tab');
                button.type = 'button';
                button.setAttribute('role', 'tab');
                button.setAttribute('aria-selected', 'false');
                button.title = `${tab.type === 'ASSEMBLY' ? 'Assembly' : 'Part Studio'}: ${tab.name}`;
                button.innerHTML = TAB_ICONS[tab.type] || '';
                button.append(el('span', 'rv-onshape-tab-name', tab.name));
                button.addEventListener('click', () => { if (picked !== button) showTab(tab, button); });
                strip.append(button);
                if (tab.id === doc.start) first = [tab, button];
            }
            strip.hidden = false;
            showTab(...(first || [doc.tabs[0], strip.firstChild]));
        })
        .catch((error) => {
            const body = error.body || {};
            status(body.message || `Couldn't open the document: ${error.message}.`);
            summary.textContent = body.error === 'connect' || body.error === 'reconnect' ? 'Needs your Onshape account' : 'Preview unavailable';
            if ((body.error === 'connect' || body.error === 'reconnect') && body.canConnect) connect.hidden = false;
            if (body.link) {
                foot.hidden = false;
                foot.querySelector('[data-onshape-link]').href = body.link;
            }
        });
}
