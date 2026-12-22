import { init as fusionViewer, showText } from './fusion_viewer.js';
import kernels from './cad_kernels.js';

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

// The site answers within about 40 seconds however slow Onshape is (what
// isn't back by then comes as still loading), so a request that runs far
// past that has gone astray: it is given up, not left spinning.
const GIVE_UP_AFTER = 75000;

async function getJson(url) {
    const stop = new AbortController();
    const timer = setTimeout(() => stop.abort(), GIVE_UP_AFTER);
    let response;
    try {
        response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' }, signal: stop.signal });
    } catch (error) {
        throw new Error(stop.signal.aborted ? 'no answer came in time' : 'the site could not be reached');
    } finally {
        clearTimeout(timer);
    }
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
    // Each corner as a number for the point it is at (corners at one point
    // share it), so that a side is two numbers, not two strings.
    const welded = new Map();
    const ids = new Uint32Array(count * 3);
    for (let v = 0; v < count * 3; v++) {
        const text = `${Math.round(positions[v * 3] / step)},${Math.round(positions[v * 3 + 1] / step)},${Math.round(positions[v * 3 + 2] / step)}`;
        let id = welded.get(text);
        if (id === undefined) { id = welded.size; welded.set(text, id); }
        ids[v] = id;
    }
    const key = (v) => ids[v];
    const many = welded.size + 1;
    const sides = new Map();
    let face = 0;
    for (let t = 0; t < count; t++) {
        while (face + 1 < faceStarts.length && faceStarts[face + 1] <= t) face++;
        const keys = [ids[t * 3], ids[t * 3 + 1], ids[t * 3 + 2]];
        for (let e = 0; e < 3; e++) {
            const [a, b] = [keys[e], keys[(e + 1) % 3]];
            if (a === b) continue;
            const id = a < b ? a * many + b : b * many + a;
            let side = sides.get(id);
            if (!side) {
                side = { a, b, from: t * 3 + e, to: t * 3 + (e + 1) % 3, faces: [], uses: 0 };
                sides.set(id, side);
            }
            if (!side.faces.includes(face)) side.faces.push(face);
            side.uses++;
        }
    }
    const groups = new Map();
    for (const side of sides.values()) {
        if (side.faces.length < 2 && side.uses !== 1) continue;
        const pair = side.faces.slice().sort((x, y) => x - y).join('|');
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

// One part as the viewer draws it, worked out once however many times an
// assembly places it: its triangles, normals, faces, edges and colours, in
// the part's own coordinates (centimetres).
function partShape(part) {
    const triangles = floats(part.positions);
    const normals = floats(part.normals);
    const faceStarts = Uint32Array.from(part.faceStarts || [0]);
    let colors = null;
    if (part.faceColors) {
        colors = new Float32Array(triangles.length);
        part.faceColors.forEach((rgb, k) => {
            const from = faceStarts[k] * 9;
            const to = k + 1 < faceStarts.length ? faceStarts[k + 1] * 9 : colors.length;
            for (let v = from; v < to; v += 3) colors.set(rgb || part.color || [0.63, 0.63, 0.63], v);
        });
    }
    return { triangles, normals, faceStarts, faceIds: part.faceIds || null, colors, ...edgesOf(triangles, faceStarts) };
}

// Points (x, y, z, x, y, z, ...) moved by Onshape's row-major 4x4 (metres),
// or only turned by it for directions.
function placed(values, m, turnOnly = false) {
    if (!values) return values;
    const out = new Float32Array(values.length);
    const shift = turnOnly ? 0 : 100;
    for (let k = 0; k < values.length; k += 3) {
        const x = values[k];
        const y = values[k + 1];
        const z = values[k + 2];
        out[k] = m[0] * x + m[1] * y + m[2] * z + m[3] * shift;
        out[k + 1] = m[4] * x + m[5] * y + m[6] * z + m[7] * shift;
        out[k + 2] = m[8] * x + m[9] * y + m[10] * z + m[11] * shift;
    }
    return out;
}

// One part as the viewer draws a body, placed by `transform` (Onshape's
// row-major 4x4, in metres) when it is an assembly occurrence.
function bodyOf(part, shape, name, transform = null) {
    const body = {
        name,
        triangles: transform ? placed(shape.triangles, transform) : shape.triangles,
        normals: transform ? placed(shape.normals, transform, true) : shape.normals,
        faceStarts: shape.faceStarts,
        edges: transform ? placed(shape.edges, transform) : shape.edges,
        edgeStarts: shape.edgeStarts,
        color: part.color || null,
        // Glass and other see-through appearances.
        opacity: typeof part.opacity === 'number' && part.opacity < 0.99 ? part.opacity : null,
        hidden: Boolean(part.hidden),
        appearanceName: null,
        material: part.material || null,
        density: part.density || null,
    };
    if (shape.colors) body.colors = shape.colors;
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
async function designOf(data, status = () => {}) {
    const base = {
        name: data.tab.name, rootName: null, timeline: data.features ? stepsOf(data.features) : null,
        unit: UNITS[String(data.tab.units || '').toLowerCase()] || 'mm',
        hiddenBodies: [], references: [], upAxis: 'z', material: null, picture: null,
    };
    if (data.kind === 'PARTSTUDIO') {
        const bodies = data.bodies.map((part) => bodyOf(part, partShape(part), part.name || 'Part'));
        return { ...base, components: [{ name: null, bodies, sketches: [], planes: [], hidden: [] }] };
    }
    // An assembly: each instance at its top level is a component in the
    // browser, holding its parts placed where the assembly puts them.
    const groups = new Map();
    const shapes = new Map();
    let last = performance.now();
    for (const [k, occurrence] of data.occurrences.entries()) {
        const part = data.parts[occurrence.part];
        if (!part) continue;
        // A big assembly takes a while: let the page breathe and say so.
        if (performance.now() - last > 40) {
            status(`Placing parts (${k} of ${data.occurrences.length})…`);
            await new Promise((resolve) => setTimeout(resolve));
            last = performance.now();
        }
        if (!shapes.has(occurrence.part)) shapes.set(occurrence.part, partShape(part));
        const top = occurrence.path[0] || part.name;
        if (!groups.has(top)) groups.set(top, { name: top, label: top, bodies: [], sketches: [], planes: [], hidden: [] });
        const name = occurrence.path.length > 1 ? occurrence.path.slice(1).join(' / ') : (part.name || top);
        const body = bodyOf(part, shapes.get(occurrence.part), name, occurrence.transform);
        // Hiding a part in its Part Studio doesn't hide it in an assembly.
        body.hidden = Boolean(occurrence.hidden);
        groups.get(top).bodies.push(body);
    }
    const components = [{ name: null, bodies: [], sketches: [], planes: [], hidden: [] }, ...groups.values()];
    // Mates as joints between the components, frames in centimetres.
    const indexOf = (name) => { const k = components.findIndex((c, i) => i && c.name === name); return k > 0 ? k : null; };
    const cm = (v) => v.map((x) => x * 100);
    // A side with no name is the assembly's origin (null, the ground); a
    // side whose part isn't drawn drops the joint.
    const side = (name) => (name === null || name === undefined ? { k: null, ok: true } : { k: indexOf(name), ok: indexOf(name) !== null });
    const kept = [];
    for (const joint of data.joints || []) {
        const a = side(joint.a);
        const b = side(joint.b);
        if (!a.ok || !b.ok || a.k === b.k) continue;
        kept.push({
            id: joint.id, name: joint.name, type: joint.type, label: joint.label,
            a: a.k, b: b.k, origin: cm(joint.origin), x: joint.x, z: joint.z,
        });
    }
    // Gear, rack, screw and linear relations, by the joints they tie;
    // lengths in centimetres.
    const at = new Map(kept.map((joint, k) => [joint.id, k]));
    const relations = (data.relations || []).filter((r) => at.has(r.first) && at.has(r.second)).map((r) => ({
        name: r.name, kind: r.kind, first: at.get(r.first), second: at.get(r.second),
        ratio: r.ratio, length: r.length === undefined ? undefined : r.length * 100,
    }));
    const grounded = (data.fixed || []).map(indexOf).filter((k) => k !== null);
    return { ...base, components, joints: kept, relations, grounded };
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
    const status = (text) => { statusLine.hidden = !text; showText(statusLine, text); };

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
        status('');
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
        // The sketches' curves come with the feature list, so the timeline
        // lights each sketch up as Fusion's does.
        const history = async () => {
            const answer = await getJson(tab.featuresUrl);
            return {
                steps: stepsOf(answer.features),
                sketches: (answer.sketches || []).map((sketch) => ({
                    name: sketch.name,
                    lines: new Float32Array(sketch.lines),
                    lineStarts: new Uint32Array(sketch.starts),
                })),
                sketchesFailed: Boolean(answer.sketchesFailed),
                // Its own construction planes, metres to centimetres.
                planes: (answer.planes || []).map((plane) => ({ ...plane, origin: plane.origin.map((v) => v * 100) })),
            };
        };
        current = fusionViewer(host, {
            ...ONSHAPE,
            noTimeline: tab.type === 'ASSEMBLY' ? 'No mates in this assembly.' : ONSHAPE.noTimeline,
            history: tab.type === 'ASSEMBLY'
                ? (count) => (count ? `${count} mate${count === 1 ? '' : 's'}` : 'no mates')
                : ONSHAPE.history,
            async load(update) {
                update(`Reading ${tab.name}…`);
                // The first read of a big tab can take Onshape a while.
                const slow = setTimeout(() => update(`Still reading ${tab.name}…`), 10000);
                try {
                    return await getJson(tab.url);
                } finally {
                    clearTimeout(slow);
                }
            },
            async read(data, update) {
                const design = await designOf(data, update);
                // Dragging the timeline back asks Onshape for the parts as
                // its rollback bar would show them there; an assembly's mates
                // don't roll back.
                if (tab.type === 'PARTSTUDIO' && tab.rollbackUrl) {
                    const states = new Map();
                    // The finished parts' meshes, by part, for faces whose
                    // surface Onshape names only by kind.
                    const finished = new Map(data.bodies.map((part) => [part.id, partShape(part)]));
                    design.rollback = (count) => {
                        if (!states.has(count)) {
                            const job = getJson(tab.rollbackUrl.replace(/\/0\/$/, `/${count}/`)).then((answer) => {
                                let approximate = 0;
                                const bodies = answer.bodies.map((part) => {
                                    const mesh = kernels.meshPart(part.brep || {}, finished.get(part.id));
                                    approximate += mesh.approximate;
                                    const shape = { ...mesh, colors: null, ...edgesOf(mesh.triangles, mesh.faceStarts) };
                                    return { component: 0, body: bodyOf(part, shape, part.name || 'Part') };
                                });
                                return {
                                    bodies,
                                    replaces: () => true,
                                    note: approximate ? `${approximate} curved face${approximate === 1 ? '' : 's'} drawn from ${approximate === 1 ? 'its' : 'their'} edges only.` : null,
                                };
                            });
                            // A failed read is asked again next time.
                            job.catch(() => states.delete(count));
                            states.set(count, job);
                        }
                        return states.get(count);
                    };
                    // As FreeCAD's: the model follows the marker as it is
                    // dragged, each place asked for once it rests there.
                    design.rollbackLive = true;
                } else {
                    design.noRollback = true;
                }
                // Said once the parts are placed, so their progress lines
                // don't write over it.
                if (data.pending) {
                    setTimeout(() => {
                        if (picked === button) status(`Some parts aren't shown yet: Onshape was slow. Open the tab again to load them.`);
                    }, 100);
                }
                return design;
            },
            timelineButton: 'Show the feature list',
            timelineButtonTitle: 'Read this Part Studio\'s features from Onshape',
            loadTimeline: history,
            // An assembly has no sketches of its own.
            loadSketches: tab.type === 'PARTSTUDIO'
                ? async () => { const { sketches, sketchesFailed } = await history(); return { sketches, failed: sketchesFailed }; }
                : null,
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
            summary.textContent = body.poolUrl ? 'Onshape pool is empty' : 'Preview unavailable';
            if (body.poolUrl) connect.hidden = false;
            if (body.link) {
                foot.hidden = false;
                foot.querySelector('[data-onshape-link]').href = body.link;
            }
        });
}
