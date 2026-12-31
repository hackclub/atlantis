import { meshExactPart } from '@arcaege/unc/kit';
import { cachedResponse } from './prefetch.js';

// Onshape documents, as a plugin for unc (cad.js adds it). An Onshape link has
// no file to fetch, so this asks the site, which reads the document through
// Onshape's API as the reviewer (onshape.py) and answers with each tab's parts
// already meshed and its feature list.
//
// Onshape meshes every face on its own, so a part's edges are where two of
// its faces meet: found here, they cost no call to Onshape and come out as
// exactly the model's edges, one curve per pair of faces.
//
// unc.open({ kind: 'onshape', url }) gives the document as a collection, one
// entry for each Part Studio and Assembly, and each entry opens as a design.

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
    // Parts brought in from an uploaded file or another Part Studio, which
    // the timeline marks as imports (cad.js).
    importForeign: ['base', 'Import'], importDerived: ['component', 'Derived'],
};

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

async function getJson(url, signal = null) {
    // The document and its tabs, when they were fetched ahead
    // (prefetch.js): only answers that were whole are kept there.
    const kept = await cachedResponse(url);
    if (kept) {
        try { return await kept.json(); } catch { /* fetched again below */ }
    }
    const stop = new AbortController();
    const timer = setTimeout(() => stop.abort(), GIVE_UP_AFTER);
    signal?.addEventListener('abort', () => stop.abort(), { once: true });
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

// One part as the viewers draw it, worked out once however many times an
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
            // A construction plane lights up in the canvas as a sketch does.
            profile: feature.type === 'cPlane' ? feature.name : null,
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
async function designOf(data, progress) {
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
            progress({ stage: 'placing', done: k, total: data.occurrences.length });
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
            // Turns in radians as they are; slides in centimetres.
            limits: joint.limits ? {
                turn: joint.limits.turn || null,
                slide: joint.limits.slide ? joint.limits.slide.map((v) => (v === null ? null : v * 100)) : null,
            } : null,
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

// The rolled back parts' exact shapes come with Onshape's own names for the
// kinds of curve and surface; unc has names of its own.
const CURVES = { LINE: 'line', CIRCLE: 'circle', ELLIPSE: 'ellipse', BCURVE: 'bspline' };
const SURFACES = { PLANE: 'plane', CYLINDER: 'cylinder', CONE: 'cone', SPHERE: 'sphere', TORUS: 'torus', SWEEP: 'extruded' };
const curveOf = (curve) => (curve ? { ...curve, type: CURVES[curve.type] || curve.type } : curve);
function exactPart(brep) {
    return {
        edges: (brep?.edges || []).map((edge) => (edge ? { ...edge, curve: curveOf(edge.curve) } : edge)),
        faces: (brep?.faces || []).map((face) => ({
            ...face,
            surface: face.surface ? { ...face.surface, type: SURFACES[face.surface.type] || face.surface.type, profile: curveOf(face.surface.profile) } : face.surface,
        })),
    };
}

// Dragging the timeline back asks Onshape for the parts as its rollback bar
// would show them there.
function rollbackOf(tab, data) {
    const states = new Map();
    // The finished parts' meshes, by part, for faces whose surface Onshape
    // names only by kind.
    const finished = new Map(data.bodies.map((part) => [part.id, partShape(part)]));
    return (count) => {
        if (!states.has(count)) {
            const job = getJson(tab.rollbackUrl.replace(/\/0\/$/, `/${count}/`)).then((answer) => {
                let approximate = 0;
                const bodies = answer.bodies.map((part) => {
                    const mesh = meshExactPart(exactPart(part.brep), finished.get(part.id));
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
}

async function openTab(tab, { progress, signal }) {
    progress({ stage: 'asking', name: tab.name });
    // The first read of a big tab can take Onshape a while.
    const slow = setTimeout(() => progress({ stage: 'asking', name: tab.name, slow: true }), 10000);
    let data;
    try {
        data = await getJson(tab.url, signal);
    } finally {
        clearTimeout(slow);
    }
    progress({ stage: 'reading' });
    const design = await designOf(data, progress);
    // Some parts weren't back from Onshape in time.
    design.pending = Boolean(data.pending);
    if (tab.type === 'PARTSTUDIO' && tab.rollbackUrl) {
        design.rollback = rollbackOf(tab, data);
        // As FreeCAD's: the model follows the marker as it is dragged, each
        // place asked for once it rests there.
        design.rollbackLive = true;
    } else {
        // An assembly's mates don't roll back.
        design.noRollback = true;
    }
    // The sketches' curves come with the feature list, so the timeline
    // lights each sketch up as Fusion's does.
    design.loadTimeline = async () => {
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
    // An assembly has no sketches of its own.
    if (tab.type === 'PARTSTUDIO') {
        design.loadSketches = async () => {
            const { sketches, sketchesFailed } = await design.loadTimeline();
            return { sketches, failed: sketchesFailed };
        };
    }
    return design;
}

export const onshape = {
    id: 'onshape',
    async open({ source }, context) {
        if (source.tab) return openTab(source.tab, context);
        const { tabs, otherTabs, link, start } = await getJson(source.url, context.signal);
        const entries = tabs.map((tab) => ({ path: tab.name, name: tab.name, size: 0, encrypted: false, tab, source: { kind: 'onshape', tab } }));
        return { kind: 'collection', entries, suggested: entries.find(({ tab }) => tab.id === start) || entries[0] || null, otherTabs, link };
    },
};
