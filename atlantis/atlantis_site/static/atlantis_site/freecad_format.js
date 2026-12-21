// Reads a FreeCAD document (.FCStd) far enough to preview it: its bodies and
// sketches, and the feature tree, as the Fusion reader does for .f3d files
// (fusion_format.js), and in the same shape, so one viewer draws both.
//
// A .FCStd is a zip. Document.xml lists every object with its properties,
// GuiDocument.xml how each was shown (visibility, colours), and each object's
// shape is a separate OpenCascade BREP file. Unlike a Fusion design, nothing
// in it is a display mesh: a BREP is exact geometry, so faces have to be
// triangulated, which takes OpenCascade itself. The caller passes that in as
// `mesh(bytes)` (occt-import-js, run in a worker by freecad_viewer.js), which
// keeps this module free of imports beyond the zip reader. Edges and sketch
// curves are read from the BREP text here.
//
// FreeCAD works in millimetres and the viewer, written for Fusion, in
// centimetres, so every coordinate is divided by ten on the way out.

import { listZip, unzipEntry } from './fusion_format.js';
import { FREECAD_MATERIALS } from './freecad_materials.js';

const utf8 = new TextDecoder();
const MM = 0.1;

// ---------- XML ----------

// Document.xml and GuiDocument.xml are machine-written, so a small tag reader
// is enough: elements and their attributes, no text content (FreeCAD keeps
// every value in an attribute).
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" };
function decodeEntities(text) {
    return text.replace(/&(#x[0-9a-f]+|#\d+|\w+);/gi, (all, name) => {
        if (name[0] === '#') {
            const code = name[1] === 'x' || name[1] === 'X' ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10);
            return Number.isFinite(code) ? String.fromCodePoint(code) : all;
        }
        return ENTITIES[name] ?? all;
    });
}

function parseXml(text) {
    const root = { name: '#document', attrs: {}, children: [] };
    const stack = [root];
    const tags = /<!--[\s\S]*?-->|<\?[\s\S]*?\?>|<!\[CDATA\[[\s\S]*?\]\]>|<!DOCTYPE[^>]*>|<\/([^\s>]+)\s*>|<([^\s/>!?]+)((?:\s+[^\s=/>]+\s*=\s*(?:"[^"]*"|'[^']*'))*)\s*(\/?)>/g;
    for (const match of text.matchAll(tags)) {
        if (match[1]) {
            for (let k = stack.length - 1; k > 0; k--) {
                if (stack[k].name === match[1]) { stack.length = k; break; }
            }
        } else if (match[2]) {
            const attrs = {};
            for (const [, key, double, single] of match[3].matchAll(/([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g)) {
                attrs[key] = decodeEntities(double ?? single);
            }
            const node = { name: match[2], attrs, children: [] };
            stack[stack.length - 1].children.push(node);
            if (!match[4]) stack.push(node);
        }
    }
    return root;
}

const childrenOf = (node, name) => (node ? node.children.filter((child) => child.name === name) : []);
const childOf = (node, name) => (node ? node.children.find((child) => child.name === name) || null : null);
function descend(node, ...names) {
    for (const name of names) node = childOf(node, name);
    return node;
}

// An object's properties by name, from <Properties> (and its extensions').
function propertiesOf(node) {
    const out = new Map();
    for (const property of childrenOf(childOf(node, 'Properties'), 'Property')) out.set(property.attrs.name, property);
    return out;
}

const valueOf = (property, tag) => childOf(property, tag)?.attrs.value;
const text = (property) => valueOf(property, 'String') ?? '';
const flag = (property) => valueOf(property, 'Bool') === 'true';
const number = (property) => Number(valueOf(property, 'Float') ?? valueOf(property, 'Integer') ?? NaN);
const link = (property) => valueOf(property, 'Link') || valueOf(property, 'LinkSub') || valueOf(property, 'XLink') || '';
function links(property) {
    const list = childOf(property, 'LinkList');
    return list ? childrenOf(list, 'Link').map((item) => item.attrs.value).filter(Boolean) : [];
}
// A link to some of another object's faces, edges or vertices: the object and
// the names of the parts, from a LinkSub or a LinkSubList.
function linkSubs(property) {
    const single = childOf(property, 'LinkSub');
    if (single) return single.attrs.value ? [{ object: single.attrs.value, subs: childrenOf(single, 'Sub').map((s) => s.attrs.value).filter(Boolean) }] : [];
    const list = childOf(property, 'LinkSubList');
    if (!list) return [];
    const out = [];
    for (const item of childrenOf(list, 'Link')) {
        const object = item.attrs.obj;
        if (!object) continue;
        let entry = out.find((e) => e.object === object);
        if (!entry) out.push(entry = { object, subs: [] });
        if (item.attrs.sub) entry.subs.push(item.attrs.sub);
    }
    return out;
}
// An enumeration's chosen name, when the file lists the names (a custom
// enumeration); otherwise its index, for the caller to name.
function enumeration(property) {
    const integer = childOf(property, 'Integer');
    if (!integer) return { index: NaN, name: null };
    const index = Number(integer.attrs.value);
    const names = childrenOf(childOf(integer, 'CustomEnumList'), 'Enum').map((e) => e.attrs.value);
    return { index, name: names[index] ?? null };
}

// A placement as a 3x4 matrix (rotation rows, then translation), from its
// position and quaternion.
function placementMatrix(property) {
    const p = childOf(property, 'PropertyPlacement');
    if (!p) return null;
    const [x, y, z, w] = ['Q0', 'Q1', 'Q2', 'Q3'].map((k) => Number(p.attrs[k]) || 0);
    const [px, py, pz] = ['Px', 'Py', 'Pz'].map((k) => Number(p.attrs[k]) || 0);
    return [
        1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w), px,
        2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w), py,
        2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y), pz,
    ];
}

// ---------- 3x4 matrices: rotation rows with the translation last ----------

const IDENTITY = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0];
function multiply(a, b) {
    const out = new Array(12);
    for (let r = 0; r < 3; r++) {
        for (let c = 0; c < 4; c++) {
            out[r * 4 + c] = a[r * 4] * b[c] + a[r * 4 + 1] * b[4 + c] + a[r * 4 + 2] * b[8 + c] + (c === 3 ? a[r * 4 + 3] : 0);
        }
    }
    return out;
}
// The inverse of a rigid placement, which is all BREP locations are.
function invert(m) {
    const t = [m[3], m[7], m[11]];
    const out = [m[0], m[4], m[8], 0, m[1], m[5], m[9], 0, m[2], m[6], m[10], 0];
    for (let r = 0; r < 3; r++) out[r * 4 + 3] = -(out[r * 4] * t[0] + out[r * 4 + 1] * t[1] + out[r * 4 + 2] * t[2]);
    return out;
}
const isIdentity = (m) => m.every((v, k) => Math.abs(v - IDENTITY[k]) < 1e-12);
function apply(m, [x, y, z]) {
    return [m[0] * x + m[1] * y + m[2] * z + m[3], m[4] * x + m[5] * y + m[6] * z + m[7], m[8] * x + m[9] * y + m[10] * z + m[11]];
}
function applyAll(m, values) {
    if (!m || isIdentity(m)) return values;
    for (let k = 0; k + 2 < values.length; k += 3) values.set(apply(m, [values[k], values[k + 1], values[k + 2]]), k);
    return values;
}
function rotateAll(m, values) {
    if (!m || isIdentity(m)) return values;
    const r = [...m.slice(0, 3), 0, ...m.slice(4, 7), 0, ...m.slice(8, 11), 0];
    return applyAll(r, values);
}

// ---------- BREP text: locations, curves and edges ----------

// A BREP text file is a set of numbered tables (locations, curves, surfaces,
// triangulations) and then the shapes, each written as its geometry lines, a
// line of seven flags and the list of its sub-shapes. Only what drawing
// edges takes is read: the locations, the 3D curves, and each edge's curve,
// parameter range and placement.

class Tokens {
    constructor(text) { this.items = text.split(/\s+/).filter(Boolean); this.at = 0; }
    next() { return this.items[this.at++]; }
    num() { return Number(this.next()); }
    nums(n) { const out = []; for (let k = 0; k < n; k++) out.push(this.num()); return out; }
}

function readLocations(tokens, count) {
    const locations = [IDENTITY];
    for (let k = 1; k <= count; k++) {
        const type = tokens.num();
        if (type === 1) {
            locations.push(tokens.nums(12));
        } else {
            let m = IDENTITY;
            for (;;) {
                const index = tokens.num();
                if (!index) break;
                const power = tokens.num();
                const base = locations[index] || IDENTITY;
                const step = power < 0 ? invert(base) : base;
                for (let p = 0; p < Math.abs(power); p++) m = multiply(m, step);
            }
            locations.push(m);
        }
    }
    return locations;
}

// One 3D curve, as a function of its parameter (and its natural range for
// the closed ones), or null for a kind this reader doesn't evaluate.
function readCurve(tokens) {
    const type = tokens.num();
    const axis = () => ({ p: tokens.nums(3), n: tokens.nums(3), x: tokens.nums(3), y: tokens.nums(3) });
    const at = (a, u, v) => [0, 1, 2].map((i) => a.p[i] + u * a.x[i] + v * a.y[i]);
    switch (type) {
    case 1: {
        const p = tokens.nums(3);
        const d = tokens.nums(3);
        return { kind: 'line', point: (t) => [0, 1, 2].map((i) => p[i] + t * d[i]) };
    }
    case 2: {
        const a = axis();
        const r = tokens.num();
        return { kind: 'conic', point: (t) => at(a, r * Math.cos(t), r * Math.sin(t)) };
    }
    case 3: {
        const a = axis();
        const [major, minor] = tokens.nums(2);
        return { kind: 'conic', point: (t) => at(a, major * Math.cos(t), minor * Math.sin(t)) };
    }
    case 4: {
        const a = axis();
        const focal = tokens.num();
        return { kind: 'free', point: (t) => at(a, (t * t) / (4 * focal), t) };
    }
    case 5: {
        const a = axis();
        const [major, minor] = tokens.nums(2);
        return { kind: 'free', point: (t) => at(a, major * Math.cosh(t), minor * Math.sinh(t)) };
    }
    case 6: {
        const rational = tokens.num() === 1;
        const degree = tokens.num();
        const poles = [];
        for (let k = 0; k <= degree; k++) poles.push([...tokens.nums(3), rational ? tokens.num() : 1]);
        return { kind: 'free', point: (t) => bezier(poles, t) };
    }
    case 7: {
        const rational = tokens.num() === 1;
        const periodic = tokens.num() === 1;
        const degree = tokens.num();
        const poleCount = tokens.num();
        const knotCount = tokens.num();
        const poles = [];
        for (let k = 0; k < poleCount; k++) poles.push([...tokens.nums(3), rational ? tokens.num() : 1]);
        const knots = [];
        const mults = [];
        for (let k = 0; k < knotCount; k++) { knots.push(tokens.num()); mults.push(tokens.num()); }
        const spline = bspline(poles, knots, mults, degree, periodic);
        return { kind: 'free', spans: knots.length - 1, point: spline };
    }
    case 8: {
        tokens.nums(2);
        return readCurve(tokens);
    }
    case 9: {
        const offset = tokens.num();
        const direction = tokens.nums(3);
        const basis = readCurve(tokens);
        if (!basis) return null;
        return { kind: 'free', spans: basis.spans, point: (t) => {
            const h = 1e-6;
            const a = basis.point(t - h);
            const b = basis.point(t + h);
            const tangent = [0, 1, 2].map((i) => b[i] - a[i]);
            const side = [
                tangent[1] * direction[2] - tangent[2] * direction[1],
                tangent[2] * direction[0] - tangent[0] * direction[2],
                tangent[0] * direction[1] - tangent[1] * direction[0],
            ];
            const length = Math.hypot(...side) || 1;
            const p = basis.point(t);
            return [0, 1, 2].map((i) => p[i] + (offset * side[i]) / length);
        } };
    }
    default:
        return null;
    }
}

function bezier(poles, t) {
    const work = poles.map(([x, y, z, w]) => [x * w, y * w, z * w, w]);
    for (let level = work.length - 1; level > 0; level--) {
        for (let k = 0; k < level; k++) {
            for (let i = 0; i < 4; i++) work[k][i] = (1 - t) * work[k][i] + t * work[k + 1][i];
        }
    }
    const [x, y, z, w] = work[0];
    return [x / w, y / w, z / w];
}

// A B-spline as OpenCascade stores it: distinct knots with multiplicities.
// A periodic one is unrolled the way OpenCascade's BSplCLib does: degree + 1
// - (first multiplicity) knots carried over from each end, and the poles
// taken round again.
function bspline(poles, knots, mults, degree, periodic) {
    const flat = [];
    knots.forEach((knot, k) => { for (let m = 0; m < mults[k]; m++) flat.push(knot); });
    let unrolled = poles;
    if (periodic) {
        const period = knots[knots.length - 1] - knots[0];
        const extra = Math.max(0, degree + 1 - mults[0]);
        const inner = flat.slice(0, flat.length - mults[mults.length - 1]);
        const before = inner.slice(inner.length - extra).map((u) => u - period);
        const after = flat.slice(mults[0], mults[0] + extra).map((u) => u + period);
        flat.unshift(...before);
        flat.push(...after);
        const count = flat.length - degree - 1;
        unrolled = Array.from({ length: count }, (_, j) => poles[j % poles.length]);
    }
    const homogeneous = unrolled.map(([x, y, z, w]) => [x * w, y * w, z * w, w]);
    const last = homogeneous.length - 1;
    return (t) => {
        let span = degree;
        while (span < last && flat[span + 1] <= t) span++;
        const d = [];
        for (let j = 0; j <= degree; j++) d.push([...homogeneous[Math.min(last, Math.max(0, span - degree + j))]]);
        for (let r = 1; r <= degree; r++) {
            for (let j = degree; j >= r; j--) {
                const i = span - degree + j;
                const left = flat[i];
                const right = flat[i + degree + 1 - r];
                const alpha = right === left ? 0 : (t - left) / (right - left);
                for (let c = 0; c < 4; c++) d[j][c] = (1 - alpha) * d[j - 1][c] + alpha * d[j][c];
            }
        }
        const [x, y, z, w] = d[degree];
        return [x / w, y / w, z / w];
    };
}

// The section headers, so the tables this reader doesn't need (2D curves,
// polygons, surfaces, triangulations) can be stepped over whole.
const SECTIONS = ['Locations', 'Curve2ds', 'Curves', 'Polygon3D', 'PolygonOnTriangulations', 'Surfaces', 'Triangulations', 'TShapes'];

// Every edge in a BREP text, as a list of points along it (in millimetres,
// placed), one list per edge. Binary BREP isn't read.
export function readBrepEdges(source) {
    const lines = source.split(/\r?\n/);
    const starts = {};
    lines.forEach((line, k) => {
        const match = line.match(/^(\w+) (\d+)\s*$/);
        if (match && SECTIONS.includes(match[1]) && !(match[1] in starts)) starts[match[1]] = { line: k, count: Number(match[2]) };
    });
    if (!starts.TShapes) throw new Error('not a BREP text file');
    const block = (name) => {
        const start = starts[name];
        if (!start) return null;
        const following = SECTIONS.map((s) => starts[s]?.line).filter((l) => l > start.line);
        const end = following.length ? Math.min(...following) : lines.length;
        return new Tokens(lines.slice(start.line + 1, end).join(' '));
    };

    const locations = starts.Locations ? readLocations(block('Locations'), starts.Locations.count) : [IDENTITY];
    const curves = [null];
    if (starts.Curves) {
        const tokens = block('Curves');
        for (let k = 0; k < starts.Curves.count; k++) {
            const before = tokens.at;
            const curve = readCurve(tokens);
            curves.push(curve);
            // An unknown kind leaves the rest unreadable.
            if (!curve && tokens.at === before + 1) break;
        }
    }

    // The shapes, written last first: the k-th written is number count - k.
    const count = starts.TShapes.count;
    const shapes = new Array(count + 1);
    let k = starts.TShapes.line + 1;
    for (let written = 0; written < count && k < lines.length; written++) {
        while (k < lines.length && !lines[k].trim()) k++;
        const type = lines[k++].trim();
        const geometry = [];
        while (k < lines.length && !/^\s*[01]{7}\s*$/.test(lines[k])) geometry.push(lines[k++]);
        k++;
        const subs = [];
        for (let done = false; k < lines.length && !done; k++) {
            const parts = lines[k].trim().split(/\s+/).filter(Boolean);
            for (let p = 0; p < parts.length; p++) {
                if (parts[p] === '*') { done = true; break; }
                subs.push({ index: Math.abs(Number(parts[p])), location: Number(parts[++p]) });
            }
        }
        const shape = { type, subs };
        if (type === 'Ed') {
            for (const line of geometry.slice(1)) {
                const t = line.trim().split(/\s+/).map(Number);
                if (t[0] === 1) { shape.curve = { index: t[1], location: t[2], first: t[3], last: t[4] }; break; }
            }
        }
        shapes[count - written] = shape;
    }
    // The root shape and its location follow the table.
    let root = null;
    for (; k < lines.length; k++) {
        const match = lines[k].trim().match(/^[+\-]?(\d+)\s+(\d+)/);
        if (match) { root = { index: Number(match[1]), location: Number(match[2]) }; break; }
    }
    if (!root) return [];

    const edges = [];
    const seen = new Set();
    const walk = (index, matrix, path) => {
        const shape = shapes[index];
        if (!shape) return;
        if (shape.type === 'Ed') {
            const key = `${index}@${path}`;
            if (seen.has(key) || !shape.curve) return;
            seen.add(key);
            const curve = curves[shape.curve.index];
            if (!curve) return;
            const placed = multiply(matrix, locations[shape.curve.location] || IDENTITY);
            edges.push(sample(curve, shape.curve.first, shape.curve.last).map((point) => apply(placed, point)));
            return;
        }
        for (const sub of shape.subs) {
            walk(sub.index, multiply(matrix, locations[sub.location] || IDENTITY), sub.location ? `${path}/${sub.location}` : path);
        }
    };
    walk(root.index, locations[root.location] || IDENTITY, String(root.location));
    return edges;
}

// Points along a curve: two for a line, enough for a smooth circle or arc,
// and several per span for a free-form curve.
function sample(curve, first, last) {
    let count = 1;
    if (curve.kind === 'conic') count = Math.max(8, Math.ceil((Math.abs(last - first) / (2 * Math.PI)) * 72));
    else if (curve.kind === 'free') count = Math.min(400, Math.max(24, (curve.spans || 1) * 8));
    const points = [];
    for (let s = 0; s <= count; s++) points.push(curve.point(first + ((last - first) * s) / count));
    return points;
}

// ---------- meshes from OpenCascade ----------

// Flattens what the mesher returns into the viewer's body: unindexed
// triangles with normals, where each BREP face starts, and the edges between
// faces. A face is meshed on its own, so its outline is the triangle sides
// used once within it, matched by position; a seam (a cylinder's, say) is
// used twice and drops out. Outline pieces are grouped by the faces on either
// side and chained, so each edge measures as one curve.
// `options.edges` false skips the edge lines (an assembly part doesn't
// draw them), which is most of the work on a large mesh.
export function bodyFrom(meshes, matrix, { edges: withEdges = true } = {}) {
    let triangleCount = 0;
    for (const mesh of meshes) triangleCount += mesh.index.length / 3;
    const triangles = new Float32Array(triangleCount * 9);
    const normals = new Float32Array(triangleCount * 9);
    const faceStarts = [];
    const faceOf = new Int32Array(triangleCount);
    let t = 0;
    let face = 0;
    for (const mesh of meshes) {
        const faces = mesh.faces.length ? mesh.faces : [[0, mesh.index.length / 3 - 1]];
        for (const [first, last] of faces) {
            faceStarts.push(t);
            for (let tri = first; tri <= last; tri++, t++) {
                faceOf[t] = face;
                for (let c = 0; c < 3; c++) {
                    const v = mesh.index[tri * 3 + c];
                    for (let i = 0; i < 3; i++) {
                        triangles[t * 9 + c * 3 + i] = mesh.position[v * 3 + i];
                        if (mesh.normal) normals[t * 9 + c * 3 + i] = mesh.normal[v * 3 + i];
                    }
                }
            }
            face++;
        }
    }
    applyAll(matrix, triangles);
    rotateAll(matrix, normals);
    if (!withEdges) {
        return { triangles, normals: meshes.every((mesh) => mesh.normal) ? normals : null, faceStarts, edges: null, edgeStarts: [] };
    }

    let min = Infinity;
    let max = -Infinity;
    for (const value of triangles) { if (value < min) min = value; if (value > max) max = value; }
    const step = Math.max(max - min, 1e-9) * 1e-6;
    const keyOf = (v) => `${Math.round(triangles[v * 3] / step)},${Math.round(triangles[v * 3 + 1] / step)},${Math.round(triangles[v * 3 + 2] / step)}`;

    // Each face's outline pieces, and which faces meet along each piece.
    const pieces = new Map();
    for (let f = 0; f < faceStarts.length; f++) {
        const from = faceStarts[f];
        const to = f + 1 < faceStarts.length ? faceStarts[f + 1] : triangleCount;
        const uses = new Map();
        for (let tri = from; tri < to; tri++) {
            for (let c = 0; c < 3; c++) {
                const a = tri * 3 + c;
                const b = tri * 3 + ((c + 1) % 3);
                const ka = keyOf(a);
                const kb = keyOf(b);
                if (ka === kb) continue;
                const key = ka < kb ? `${ka}|${kb}` : `${kb}|${ka}`;
                const use = uses.get(key);
                if (use) use.count++;
                else uses.set(key, { count: 1, a, b, ka, kb });
            }
        }
        for (const [key, use] of uses) {
            if (use.count !== 1) continue;
            const piece = pieces.get(key);
            if (piece) piece.faces.add(f);
            else pieces.set(key, { ...use, faces: new Set([f]) });
        }
    }
    const groups = new Map();
    for (const piece of pieces.values()) {
        const key = [...piece.faces].sort((x, y) => x - y).join('|');
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(piece);
    }
    const edges = [];
    const edgeStarts = [];
    const point = (v) => [triangles[v * 3], triangles[v * 3 + 1], triangles[v * 3 + 2]];
    for (const group of groups.values()) {
        for (const chain of chains(group)) {
            edgeStarts.push(edges.length / 6);
            for (const [a, b] of chain) edges.push(...point(a), ...point(b));
        }
    }
    return {
        triangles, normals: meshes.every((mesh) => mesh.normal) ? normals : null,
        faceStarts, edges: new Float32Array(edges), edgeStarts,
    };
}

// Joins segments that share end points into runs, each oriented end to end.
export function chains(pieces) {
    const at = new Map();
    for (const piece of pieces) {
        for (const key of [piece.ka, piece.kb]) {
            if (!at.has(key)) at.set(key, []);
            at.get(key).push(piece);
        }
    }
    const used = new Set();
    const out = [];
    const run = (piece, from) => {
        const chain = [];
        let key = from;
        for (let current = piece; current && !used.has(current);) {
            used.add(current);
            const forward = current.ka === key;
            chain.push(forward ? [current.a, current.b] : [current.b, current.a]);
            key = forward ? current.kb : current.ka;
            const next = at.get(key);
            current = next && next.length === 2 ? next.find((p) => !used.has(p)) : null;
        }
        return chain;
    };
    // Open runs from their ends first, then whatever is left is a loop.
    for (const [key, list] of at) {
        if (list.length === 2) continue;
        for (const piece of list) if (!used.has(piece)) out.push(run(piece, key));
    }
    for (const piece of pieces) if (!used.has(piece)) out.push(run(piece, piece.ka));
    return out;
}

// ---------- colours ----------

// FreeCAD packs a colour as 0xRRGGBBAA.
const unpack = (packed) => [(packed >>> 24) & 255, (packed >>> 16) & 255, (packed >>> 8) & 255].map((v) => v / 255);

// A ShapeAppearance file (FreeCAD 1.0 on): a count, then per material its
// ambient, diffuse, specular and emissive colours, shininess, transparency
// and some strings. Only the diffuse colours are kept.
function readMaterials(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const count = view.getUint32(0, true);
    const colours = [];
    let at = 4;
    for (let k = 0; k < count && at + 24 <= bytes.length; k++) {
        colours.push(unpack(view.getUint32(at + 4, true)));
        at += 24;
        // Image, image path and (from version 3) a UUID, each a length and bytes.
        for (let s = 0; s < 3 && at + 4 <= bytes.length; s++) at += 4 + view.getUint32(at, true);
    }
    return colours;
}

// A DiffuseColor file (before FreeCAD 1.0): a count, then a colour per face.
function readColourList(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const count = view.getUint32(0, true);
    const colours = [];
    for (let k = 0; k < count && 4 + k * 4 + 4 <= bytes.length; k++) colours.push(unpack(view.getUint32(4 + k * 4, true)));
    return colours;
}

// ---------- the feature tree ----------

// What each FreeCAD feature is called in its dialog, which of the viewer's
// icons it takes, and which of its properties are worth showing.
const FEATURES = {
    'PartDesign::Pad': { title: 'Pad', kind: 'extrude', read: extrude('Pad') },
    'PartDesign::Pocket': { title: 'Pocket', kind: 'extrude', read: extrude('Pocket') },
    'PartDesign::Revolution': { title: 'Revolution', kind: 'revolve', read: revolve },
    'PartDesign::Groove': { title: 'Groove', kind: 'revolve', read: revolve },
    'PartDesign::Hole': { title: 'Hole', kind: 'hole', read: hole },
    'PartDesign::Fillet': { title: 'Fillet', kind: 'fillet', read: fillet },
    'PartDesign::Chamfer': { title: 'Chamfer', kind: 'chamfer', read: chamfer },
    'PartDesign::Draft': { title: 'Draft', kind: 'other', read: (p, s) => s.length('Angle', p, true) },
    'PartDesign::Thickness': { title: 'Thickness', kind: 'shell', read: thickness },
    'PartDesign::Mirrored': { title: 'Mirrored', kind: 'mirror', read: (p, s) => s.link('Mirror Plane', p.get('MirrorPlane')) },
    'PartDesign::LinearPattern': { title: 'Linear Pattern', kind: 'pattern', read: pattern('Length') },
    'PartDesign::PolarPattern': { title: 'Polar Pattern', kind: 'pattern', read: pattern('Angle') },
    'PartDesign::MultiTransform': { title: 'Multi Transform', kind: 'pattern', read: (p, s) => s.setting('Transformations', String(links(p.get('Transformations')).length)) },
    'PartDesign::Scaled': { title: 'Scaled', kind: 'pattern', read: generic },
    'PartDesign::Boolean': { title: 'Boolean', kind: 'combine', read: (p, s) => s.choice('Operation', p.get('Type'), ['Fuse', 'Cut', 'Common']) },
    'Part::Cut': { title: 'Cut', kind: 'combine', read: boolean },
    'Part::Fuse': { title: 'Union', kind: 'combine', read: boolean },
    'Part::MultiFuse': { title: 'Union', kind: 'combine', read: boolean },
    'Part::Common': { title: 'Intersection', kind: 'combine', read: boolean },
    'Part::MultiCommon': { title: 'Intersection', kind: 'combine', read: boolean },
    'Part::Extrusion': { title: 'Extrude', kind: 'extrude', read: generic },
    'Part::Revolution': { title: 'Revolve', kind: 'revolve', read: generic },
    'Part::Fillet': { title: 'Fillet', kind: 'fillet', read: partEdges },
    'Part::Chamfer': { title: 'Chamfer', kind: 'chamfer', read: partEdges },
    'Part::Mirroring': { title: 'Mirror', kind: 'mirror', read: generic },
    'Part::Thickness': { title: 'Thickness', kind: 'shell', read: generic },
};
const TITLE_OF = (type) => (FEATURES[type]?.title || type.split('::').pop().replace(/Python$/, '').replace(/([a-z])([A-Z])/g, '$1 $2'));
function kindOfType(type) {
    if (FEATURES[type]) return FEATURES[type].kind;
    if (/Sketch/.test(type)) return 'sketch';
    if (/Additive|Subtractive/.test(type)) return /Subtractive/.test(type) ? 'extrude' : 'extrude';
    return 'other';
}

// Collects a feature's dialog: settings (words) and parameters (numbers),
// with any expression a number is bound to.
class Sheet {
    constructor(expressions, labels) {
        this.expressions = expressions;
        this.labels = labels;
        this.settings = [];
        this.parameters = [];
    }
    setting(label, value) { if (value !== null && value !== undefined && value !== '') this.settings.push([label, value]); return this; }
    yes(label, property) { if (property) this.setting(label, flag(property) ? 'Yes' : 'No'); return this; }
    choice(label, property, names) {
        if (!property) return null;
        const { index, name } = enumeration(property);
        const chosen = name ?? names[index] ?? (Number.isFinite(index) ? `Option ${index + 1}` : null);
        this.setting(label, chosen);
        return chosen;
    }
    link(label, property) {
        if (!property) return this;
        const found = linkSubs(property);
        if (!found.length && link(property)) found.push({ object: link(property), subs: [] });
        const targets = found.map(({ object, subs }) => [this.labels.get(object) || object, ...subs].join(' '));
        return this.setting(label, targets.join(', ') || 'None');
    }
    parameter(role, path, value, unit) {
        if (!Number.isFinite(value)) return this;
        this.parameters.push({ role, name: this.expressions.get(path) ? `= ${this.expressions.get(path)}` : '', expression: quantity(value, unit) });
        return this;
    }
    length(name, properties, skipZero = false, role = name) {
        const value = number(properties.get(name));
        if (!(skipZero && !value)) this.parameter(role, name, value, 'mm');
        return this;
    }
    angle(name, properties, skipZero = false, role = name) {
        const value = number(properties.get(name));
        if (!(skipZero && !value)) this.parameter(role, name, value, 'deg');
        return this;
    }
    count(name, properties, role = name) { return this.parameter(role, name, number(properties.get(name)), ''); }
}

function quantity(value, unit) {
    // At most six decimals and six significant figures past the point, as
    // FreeCAD would show them rather than as stored; float noise is 0.
    const fixed = Number(value.toFixed(6));
    const rounded = Math.abs(fixed) >= 1 ? Number(fixed.toFixed(Math.max(0, 6 - String(Math.trunc(Math.abs(fixed))).length))) : fixed;
    if (unit === 'deg') return `${rounded} deg`;
    return unit ? `${rounded} ${unit}` : String(rounded);
}

// Pad and Pocket: how far, which way, from which profile.
function extrude(what) {
    const types = what === 'Pad'
        ? ['Dimension', 'To last', 'To first', 'Up to face', 'Two dimensions', 'Up to shape']
        : ['Dimension', 'Through all', 'To first', 'Up to face', 'Two dimensions', 'Up to shape'];
    return (p, s) => {
        s.link('Profile', p.get('Profile'));
        const type = s.choice('Type', p.get('Type'), types);
        const sides = p.get('SideType') ? s.choice('Side', p.get('SideType'), ['One side', 'Two sides', 'Symmetric to plane']) : null;
        if (!sides && p.get('Midplane') && flag(p.get('Midplane'))) s.setting('Side', 'Symmetric to plane');
        s.yes('Reversed', p.get('Reversed'));
        if (type === 'Dimension' || type === 'Two dimensions') s.length('Length', p);
        if (type === 'Two dimensions' || sides === 'Two sides') {
            const second = p.get('Type2') ? s.choice('Type (side 2)', p.get('Type2'), types) : 'Dimension';
            if (second === 'Dimension') s.length('Length2', p, false, 'Length (side 2)');
        }
        if (/face|shape|first|last/i.test(type || '')) s.length('Offset', p, true);
        s.angle('TaperAngle', p, true, 'Taper Angle');
        s.angle('TaperAngle2', p, true, 'Taper Angle (side 2)');
        s.link('Up to face', /face/i.test(type || '') ? p.get('UpToFace') : null);
    };
}

function revolve(p, s) {
    s.link('Profile', p.get('Profile'));
    s.link('Axis', p.get('ReferenceAxis'));
    const type = s.choice('Type', p.get('Type'), ['Dimension', 'Through all', 'To first', 'Up to face', 'Two dimensions']);
    s.yes('Symmetric to plane', p.get('Midplane'));
    s.yes('Reversed', p.get('Reversed'));
    if (!type || /dimension/i.test(type)) s.angle('Angle', p);
    if (/two/i.test(type || '')) s.angle('Angle2', p, false, 'Angle (side 2)');
}

function hole(p, s) {
    s.yes('Threaded', p.get('Threaded'));
    s.length('Diameter', p);
    const depth = s.choice('Depth Type', p.get('DepthType'), ['Dimension', 'Through all']);
    if (depth !== 'Through all') s.length('Depth', p);
    const point = s.choice('Drill Point', p.get('DrillPoint'), ['Flat', 'Angled']);
    if (point === 'Angled') s.angle('DrillPointAngle', p, false, 'Tip Angle');
}

function edgeCount(p, s) {
    const base = linkSubs(p.get('Base'));
    const edges = base.reduce((total, b) => total + b.subs.length, 0);
    if (p.get('UseAllEdges') && flag(p.get('UseAllEdges'))) s.setting('Edges', 'All');
    else if (edges) s.setting('Edges', String(edges));
}

function fillet(p, s) {
    edgeCount(p, s);
    s.length('Radius', p);
}

function chamfer(p, s) {
    edgeCount(p, s);
    const type = s.choice('Chamfer Type', p.get('ChamferType'), ['Equal distance', 'Two distances', 'Distance and angle']);
    s.length('Size', p);
    if (type === 'Two distances') s.length('Size2', p, false, 'Size 2');
    if (type === 'Distance and angle') s.angle('Angle', p);
    s.yes('Flip Direction', p.get('FlipDirection'));
}

function thickness(p, s) {
    s.choice('Mode', p.get('Mode'), ['Skin', 'Pipe', 'Recto Verso']);
    s.choice('Join Type', p.get('Join'), ['Arc', 'Intersection']);
    s.yes('Make thickness inwards', p.get('Reversed'));
    s.length('Value', p, false, 'Thickness');
}

function pattern(measure) {
    return (p, s) => {
        s.link(measure === 'Length' ? 'Direction' : 'Axis', p.get(measure === 'Length' ? 'Direction' : 'Axis'));
        s.yes('Reversed', p.get('Reversed'));
        if (measure === 'Length') s.length('Length', p);
        else s.angle('Angle', p);
        s.count('Occurrences', p);
    };
}

function boolean(p, s) {
    s.link('Base', p.get('Base'));
    s.link('Tool', p.get('Tool'));
    if (p.get('Shapes')) s.setting('Shapes', links(p.get('Shapes')).map((name) => s.labels.get(name) || name).join(', '));
}

// Part workbench fillets and chamfers keep a size per edge.
function partEdges(p, s) {
    const list = childOf(p.get('Edges'), 'FilletEdges');
    const edges = childrenOf(list, 'FilletEdge');
    s.setting('Edges', String(edges.length));
    const sizes = [...new Set(edges.flatMap((e) => [Number(e.attrs.radius1), Number(e.attrs.radius2)]).filter(Number.isFinite))];
    sizes.slice(0, 4).forEach((size, k) => s.parameter(sizes.length > 1 ? `Size ${k + 1}` : 'Size', '', size, 'mm'));
}

// Anything else: its numbers, leaving out FreeCAD's own housekeeping.
const NUMERIC = /PropertyLength|PropertyDistance|PropertyAngle|PropertyFloat|PropertyInteger|PropertyQuantity|PropertyPercent/;
const HOUSEKEEPING = /^(_|Fuzzy|ArcFitTolerance|MapPathParameter|AttacherEngine|Refine|Placement|Visibility|ExpressionEngine)/;
function generic(p, s) {
    for (const [name, property] of p) {
        if (HOUSEKEEPING.test(name) || !NUMERIC.test(property.attrs.type || '') || /Enumeration/.test(property.attrs.type)) continue;
        const value = number(property);
        if (!Number.isFinite(value) || !value) continue;
        const unit = /Angle/.test(property.attrs.type) ? 'deg' : /Length|Distance/.test(property.attrs.type) ? 'mm' : '';
        s.parameter(name, name, value, unit);
        if (s.parameters.length >= 12) break;
    }
}

// Draft's ShapeString: text drawn as outlines.
function shapeString(p, s) {
    s.setting('Text', text(p.get('String')));
    s.setting('Font', text(p.get('FontFile')).split(/[\\/]/).pop());
    s.length('Size', p);
    s.length('Tracking', p, true);
}

// Sketcher's dimensional constraints, by type number.
const DIMENSIONS = { 6: 'Distance', 7: 'Horizontal Distance', 8: 'Vertical Distance', 9: 'Angle', 11: 'Radius', 18: 'Diameter' };
function sketchDimensions(p, s) {
    const list = childOf(p.get('Constraints'), 'ConstraintList');
    childrenOf(list, 'Constrain').forEach((constraint, k) => {
        const role = DIMENSIONS[constraint.attrs.Type];
        if (!role) return;
        const name = constraint.attrs.Name || `Constraint${k + 1}`;
        const bound = s.expressions.get(`.Constraints.${constraint.attrs.Name}`) || s.expressions.get(`Constraints[${k}]`);
        const value = Number(constraint.attrs.Value);
        const driving = constraint.attrs.IsDriving !== '0';
        s.parameters.push({
            role: driving ? role : `${role} (reference)`,
            name: bound ? `${name} = ${bound}` : name,
            expression: role === 'Angle' ? quantity((value * 180) / Math.PI, 'deg') : quantity(value, 'mm'),
        });
    });
}

function expressionsOf(properties) {
    const out = new Map();
    const engine = childOf(properties.get('ExpressionEngine'), 'ExpressionEngine');
    for (const expression of childrenOf(engine, 'Expression')) {
        if (expression.attrs.path) out.set(expression.attrs.path.replace(/^\./, ''), expression.attrs.expression);
        if (expression.attrs.path?.startsWith('.Constraints')) out.set(expression.attrs.path, expression.attrs.expression);
    }
    return out;
}

// ---------- the document ----------

// A shape's material, as { name, density } (g/cm³; density may be null):
// FreeCAD 1.0 names one from its library by UUID (ShapeMaterial); older
// files keep the material's own card in a Material map. Null where the
// shape has FreeCAD's Default material or none.
function materialOf(properties) {
    const uuid = childOf(properties.get('ShapeMaterial'), 'PropertyMaterial')?.attrs.uuid;
    const known = uuid && FREECAD_MATERIALS[uuid];
    if (known) return { name: known[0], density: known[1] };
    const card = new Map(childrenOf(childOf(properties.get('Material'), 'Map'), 'Item').map((item) => [item.attrs.key, item.attrs.value]));
    const name = card.get('Name') || card.get('CardName');
    if (!name || name === 'Default') return null;
    const match = /^([\d.eE+-]+)\s*(kg\/m\^3|g\/cm\^3|kg\/mm\^3)?/.exec(card.get('Density') || '');
    const scale = { 'kg/m^3': 1e-3, 'g/cm^3': 1, 'kg/mm^3': 1e6 }[match?.[2] || 'kg/m^3'];
    const density = match ? Number(match[1]) * scale : NaN;
    return { name, density: Number.isFinite(density) && density > 0 ? density : null };
}

const ORIGIN_TYPES = /^App::(Origin|Line|Plane|Point)$|^PartDesign::(Plane|Line|Point|CoordinateSystem)$/;
const isSketch = (type) => /^Sketcher::SketchObject/.test(type);
// 2D objects that aren't sketches (Draft shapes, ShapeStrings) go with the
// sketches: they are outlines, not bodies.
const isFlat = (type) => isSketch(type) || /Part2DObject|^Part::Part2D/.test(type);
// Containers that place what they hold: FreeCAD's parts, and assemblies.
const isContainer = (type) => /^(App::Part|Assembly::AssemblyObject)/.test(type);

function shapeFile(property) {
    const part = childOf(property, 'Part');
    return part?.attrs.file || '';
}

// A mesh object (an imported STL or OBJ, or one made in the Mesh
// workbench) keeps its triangles in a file of its own: a magic number and
// version, 256 bytes of filler, the point and triangle counts, the points as
// three floats each and the triangles as three corners and three neighbours.
// The object's placement moves it; the points don't include it.
function meshFile(property) {
    return childOf(property, 'Mesh')?.attrs.file || '';
}
export function readMeshKernel(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    if (bytes.length < 272 || view.getUint32(0, true) !== 0xA0B0C0D0 || view.getUint32(4, true) !== 0x010000) {
        throw new Error('a mesh is in a form this preview can\'t read');
    }
    const points = view.getUint32(264, true);
    const facets = view.getUint32(268, true);
    if (272 + points * 12 + facets * 24 > bytes.length) throw new Error('a mesh is cut short');
    const position = new Float32Array(points * 3);
    for (let k = 0; k < points * 3; k++) position[k] = view.getFloat32(272 + k * 4, true);
    const index = new Uint32Array(facets * 3);
    const from = 272 + points * 12;
    for (let f = 0; f < facets; f++) {
        for (let c = 0; c < 3; c++) {
            const v = view.getUint32(from + f * 24 + c * 4, true);
            if (v >= points) throw new Error('a mesh refers to a point it lacks');
            index[f * 3 + c] = v;
        }
    }
    return { position, normal: null, index, faces: [] };
}

// The design in a .FCStd file. `mesh(bytes)` triangulates a BREP file and
// resolves to [{ position, normal, index, faces: [[first, last], ...] }].
// ---------- assembly joints ----------

// FreeCAD's Assembly workbench (1.0 on) keeps its joints as Python features
// (JointObject.py's Joint): JointType names the kind, and each side has a
// Reference (a link to an object, with the path to a face, an edge or a
// vertex) and a Placement, the joint's coordinate system in the coordinates
// of the object that path leads to (a body, a plain shape or a link). FreeCAD
// 1.0 links each reference from the assembly, with the whole path; later
// versions link the moving part itself. A grounded part has a GroundedJoint
// with ObjectToGround. In the viewer's terms: the components the joint joins,
// and its frame in centimetres.
const JOINT_TYPES = ['Fixed', 'Revolute', 'Cylindrical', 'Slider', 'Ball', 'Distance', 'Parallel', 'Perpendicular', 'Angle', 'RackPinion', 'Screw', 'Gears', 'Belt'];
const JOINT_KINDS = { Fixed: 'fastened', Revolute: 'revolute', Cylindrical: 'cylindrical', Slider: 'slider', Ball: 'ball' };
const ELEMENT = /^(Face|Edge|Vertex)\d+$|^$/;

function readJoints(objects, order, { components, componentFor, partOf, partMatrix, placementOf, toCm }) {
    const joints = [];
    const grounded = [];
    const python = (object) => childOf(object.properties.get('Proxy'), 'Python')?.attrs.class || '';
    const suppressed = (object) => {
        const off = object.properties.get('Suppressed');
        const on = object.properties.get('Activated');
        return Boolean((off && flag(off)) || (on && !flag(on)));
    };
    const isAssembly = (name) => objects.get(name)?.type.startsWith('Assembly::AssemblyObject');
    const indexOf = (name) => {
        if (!name) return null;
        const k = components.indexOf(componentFor(name));
        return k > 0 ? k : null;
    };
    // The moving part a reference leads to, and the reference object's
    // placement in the document (millimetres).
    const side = (property) => {
        const link = childOf(property, 'XLink') || childOf(property, 'LinkSub');
        const name = link?.attrs.name || link?.attrs.value;
        if (!name || !objects.has(name) || link.attrs.file) return null;
        const sub = link.attrs.sub ?? childrenOf(link, 'Sub').map((s) => s.attrs.value)[0] ?? '';
        const path = sub.split('.');
        if (ELEMENT.test(path[path.length - 1])) path.pop();
        let moving = name;
        let matrix;
        let chain;
        if (isAssembly(name)) {
            // From the assembly: the path's first name is the moving part,
            // unless it is an assembly inside this one.
            matrix = partMatrix(name);
            chain = path;
            moving = path.find((step) => objects.has(step) && !isAssembly(step)) || null;
        } else {
            matrix = partMatrix(partOf(name));
            chain = [name, ...path];
        }
        // Down the path to the object the placement is in: a link or a body
        // or a plain shape ends it (an assembly or part carries on).
        let skip = null;
        for (const step of chain) {
            const object = objects.get(step);
            if (!object) break;
            if (step === skip) continue;
            if (/^App::Link/.test(object.type)) {
                const target = childOf(object.properties.get('LinkedObject'), 'XLink') || childOf(object.properties.get('LinkedObject'), 'Link');
                matrix = multiply(matrix, placementMatrix(object.properties.get('LinkPlacement')) || placementOf(step));
                skip = target?.attrs.name || target?.attrs.value || null;
                if (!isContainer(objects.get(skip)?.type || '')) break;
                continue;
            }
            matrix = multiply(matrix, placementOf(step));
            if (!isContainer(object.type) && !isAssembly(step)) break;
        }
        return { moving, matrix };
    };
    for (const name of order) {
        const object = objects.get(name);
        if (!object || !/^App::FeaturePython/.test(object.type) || suppressed(object)) continue;
        const kind = python(object);
        if (kind === 'GroundedJoint' || object.properties.has('ObjectToGround')) {
            const target = childOf(object.properties.get('ObjectToGround'), 'Link')?.attrs.value
                || childOf(object.properties.get('ObjectToGround'), 'XLink')?.attrs.name;
            const k = indexOf(target);
            if (k !== null && !grounded.includes(k)) grounded.push(k);
            continue;
        }
        if (!object.properties.has('JointType') || !object.properties.has('Reference1')) continue;
        const { index, name: chosen } = enumeration(object.properties.get('JointType'));
        const typeName = chosen || JOINT_TYPES[index] || 'Joint';
        const one = side(object.properties.get('Reference1'));
        const two = side(object.properties.get('Reference2'));
        if (!one || !two) continue;
        const a = indexOf(one.moving);
        const b = indexOf(two.moving);
        if (a === null && b === null) continue;
        const frame = toCm(multiply(one.matrix, placementMatrix(object.properties.get('Placement1')) || IDENTITY));
        const kind2 = JOINT_KINDS[typeName] || 'other';
        joints.push({
            name: object.label,
            type: kind2,
            label: kind2 === 'other' ? `${typeName.replace(/([a-z])([A-Z])/g, '$1 $2')} joint, not followed here` : null,
            a, b,
            origin: [frame[3], frame[7], frame[11]],
            // The frame's axes, as columns of its rotation (toCm scales them).
            x: [frame[0] / MM, frame[4] / MM, frame[8] / MM],
            z: [frame[2] / MM, frame[6] / MM, frame[10] / MM],
        });
    }
    return { joints, grounded };
}

// `sibling(name)`, where given, fetches another file beside this one (in the
// same archive), so links into other documents (Assembly4's parts, say) can
// be drawn; `depth` keeps that from going round in circles.
export async function readFreeCADFile(buffer, mesh, { status = () => {}, hiddenLimit = 8 * 1048576, sibling = null, depth = 0 } = {}) {
    const bytes = new Uint8Array(buffer);
    const entries = listZip(bytes);
    const documentEntry = entries.get('Document.xml');
    if (!documentEntry) throw new Error('not a FreeCAD document');
    const read = async (name) => {
        const entry = entries.get(name);
        return entry ? unzipEntry(entry) : null;
    };
    const documentXml = parseXml(utf8.decode(await read('Document.xml')));
    const guiBytes = await read('GuiDocument.xml');
    const guiXml = guiBytes ? parseXml(utf8.decode(guiBytes)) : null;

    const doc = childOf(documentXml, 'Document');
    const docProperties = propertiesOf(doc);
    const types = new Map();
    for (const object of childrenOf(childOf(doc, 'Objects'), 'Object')) types.set(object.attrs.name, object.attrs.type);
    const order = [...types.keys()];
    const objects = new Map();
    for (const object of childrenOf(childOf(doc, 'ObjectData'), 'Object')) {
        const name = object.attrs.name;
        const properties = propertiesOf(object);
        objects.set(name, { name, type: types.get(name) || '', properties, label: text(properties.get('Label')) || name });
    }
    const labels = new Map([...objects.values()].map((o) => [o.name, o.label]));

    const views = new Map();
    for (const provider of childrenOf(descend(guiXml, 'Document', 'ViewProviderData'), 'ViewProvider')) {
        views.set(provider.attrs.name, propertiesOf(provider));
    }
    const shown = (object) => {
        const view = views.get(object.name)?.get('Visibility') || object.properties.get('Visibility');
        return view ? flag(view) : true;
    };
    async function coloursOf(object) {
        const view = views.get(object.name);
        if (!view) return [];
        const appearance = childOf(view.get('ShapeAppearance'), 'MaterialList')?.attrs.file;
        if (appearance) {
            const data = await read(appearance);
            if (data && data.length >= 28) return readMaterials(data);
        }
        const diffuse = childOf(view.get('DiffuseColor'), 'ColorList')?.attrs.file;
        if (diffuse) {
            const data = await read(diffuse);
            if (data && data.length >= 8) {
                const list = readColourList(data);
                if (list.length) return list;
            }
        }
        const single = valueOf(view.get('ShapeColor'), 'PropertyColor');
        return single ? [unpack(Number(single))] : [];
    }

    // Who holds whom: bodies hold their features, parts, assemblies and
    // groups their contents.
    const parent = new Map();
    for (const object of objects.values()) {
        if (!/^(PartDesign::Body|App::DocumentObjectGroup|Assembly::)/.test(object.type) && !isContainer(object.type)) continue;
        for (const child of links(object.properties.get('Group'))) parent.set(child, object.name);
    }
    const ancestors = (name) => {
        const out = [];
        for (let p = parent.get(name); p && !out.includes(p); p = parent.get(p)) out.push(p);
        return out;
    };
    const bodyOf = (name) => ancestors(name).find((p) => objects.get(p)?.type.startsWith('PartDesign::Body')) || null;
    const partOf = (name) => ancestors(name).find((p) => isContainer(objects.get(p)?.type || '')) || null;
    const placementOf = (name) => placementMatrix(objects.get(name)?.properties.get('Placement')) || IDENTITY;
    // Where a part puts its contents, nested parts included.
    const partMatrix = (part) => {
        let m = IDENTITY;
        for (let p = part; p; p = partOf(p)) m = multiply(placementOf(p), m);
        return m;
    };
    const toCm = (m) => multiply([MM, 0, 0, 0, 0, MM, 0, 0, 0, 0, MM, 0], m);

    // A component per part (or assembly), the root first.
    const components = [{ name: null, part: null, bodies: [], sketches: [], hidden: [] }];
    const componentOf = new Map([[null, components[0]]]);
    for (const name of order) {
        const object = objects.get(name);
        if (!object || !isContainer(object.type)) continue;
        const component = { name: object.label, label: object.label, part: name, bodies: [], sketches: [], hidden: [] };
        components.push(component);
        componentOf.set(name, component);
    }
    // In an assembly (FreeCAD's Assembly workbench), each part placed straight
    // in it, a body, a link or a plain shape, is a component of its own too,
    // so that it can move as its joints allow. It is placed by the assembly.
    const movingOf = new Map();
    for (const name of order) {
        const assembly = objects.get(name);
        if (!assembly?.type.startsWith('Assembly::AssemblyObject')) continue;
        for (const child of links(assembly.properties.get('Group'))) {
            const object = objects.get(child);
            if (!object || isContainer(object.type) || ORIGIN_TYPES.test(object.type) || isFlat(object.type)
                || /^(Assembly::|App::DocumentObjectGroup|App::FeaturePython$)/.test(object.type)) continue;
            const component = { name: object.label, label: object.label, part: name, bodies: [], sketches: [], hidden: [] };
            components.push(component);
            movingOf.set(child, component);
        }
    }
    const componentFor = (name) => movingOf.get(name) || movingOf.get(bodyOf(name)) || componentOf.get(partOf(name)) || components[0];

    // What to draw. A PartDesign body is drawn as a whole (its Shape is its
    // tip's); the features inside it are its history, not more bodies. Any
    // other object with a 3D shape outside a body is drawn too, and so is
    // each link to one (as an assembly places its parts): shown as saved, or
    // hidden but ready to show, up to a size where meshing everything hidden
    // would keep the reviewer waiting.
    const hasShape = (object) => {
        const file = object && shapeFile(object.properties.get('Shape'));
        return file && entries.has(file) && entries.get(file).size > 0 ? file : null;
    };
    const solids = [];
    const flats = [];
    const references = [];
    const externals = [];
    for (const name of order) {
        const object = objects.get(name);
        if (!object) continue;
        const { type, properties } = object;
        if (/^App::Link/.test(type)) {
            const linked = childOf(properties.get('LinkedObject'), 'XLink') || childOf(properties.get('LinkedObject'), 'Link');
            const targetName = linked?.attrs.name || linked?.attrs.value;
            if (linked?.attrs.file) {
                const file = linked.attrs.file.split(/[\\/]/).pop();
                const transform = properties.get('LinkTransform') && flag(properties.get('LinkTransform'));
                if (sibling && depth < 2) externals.push({ object, file, targetName, transform, placement: placementMatrix(properties.get('LinkPlacement')) || placementOf(name) });
                else references.push(`${file} (${targetName || 'linked object'})`);
                continue;
            }
            const target = objects.get(targetName);
            const file = hasShape(target);
            if (!file || isFlat(target.type)) continue;
            // A link moves its target to its own placement, unless it is set
            // to add its placement to the target's.
            const placement = placementMatrix(properties.get('LinkPlacement')) || placementOf(name);
            const transform = properties.get('LinkTransform') && flag(properties.get('LinkTransform'));
            solids.push({ object, file, source: target, matrix: transform ? placement : multiply(placement, invert(placementOf(targetName))) });
            continue;
        }
        if (ORIGIN_TYPES.test(type)) continue;
        // A BIM level or building (BuildingPart) keeps the shapes of all it
        // holds as its own, which FreeCAD doesn't draw: its contents are
        // drawn themselves.
        if (childOf(properties.get('Proxy'), 'Python')?.attrs.class === 'BuildingPart') continue;
        const file = hasShape(object);
        if (!file) {
            const mesh = meshFile(properties.get('Mesh'));
            if (mesh && entries.has(mesh) && entries.get(mesh).size > 0) solids.push({ object, file: mesh, source: object, matrix: placementOf(name) });
            continue;
        }
        if (isFlat(type)) { flats.push(object); continue; }
        if (bodyOf(name)) continue;
        solids.push({ object, file, source: object, matrix: IDENTITY });
    }

    let hiddenBytes = 0;
    const meshed = [];
    const counted = new Set();
    for (const solid of solids) {
        const component = componentFor(solid.object.name);
        const visible = shown(solid.object);
        const size = counted.has(solid.file) ? 0 : entries.get(solid.file).size;
        if (!/\.(brp|bms)$/.test(solid.file) || (!visible && hiddenBytes + size > hiddenLimit)) {
            component.hidden.push(solid.object.label);
            continue;
        }
        if (!visible) hiddenBytes += size;
        counted.add(solid.file);
        meshed.push({ ...solid, component, visible });
    }

    // Shapes several links share are meshed once. The next few shapes are
    // handed to the mesher ahead, so it never waits on one being unpacked,
    // without unpacking a big document all at once.
    const cache = new Map();
    const failures = [];
    let ahead = 0;
    const startUpTo = (end) => {
        for (; ahead < Math.min(end, meshed.length); ahead++) {
            const { file } = meshed[ahead];
            if (cache.has(file)) continue;
            const job = file.endsWith('.bms') ? read(file).then((bytes) => [readMeshKernel(bytes)]) : read(file).then((bytes) => mesh(bytes));
            job.catch(() => {});
            cache.set(file, job);
        }
    };
    for (let k = 0; k < meshed.length; k++) {
        const { object, file, source, matrix, component, visible } = meshed[k];
        let meshes;
        try {
            startUpTo(k + 3);
            status(`Meshing ${object.label} (${k + 1} of ${meshed.length})…`);
            meshes = await cache.get(file);
        } catch (error) {
            // One shape that won't mesh is listed instead of drawn; none
            // meshing at all means the mesher itself failed, which is the
            // preview failing.
            failures.push(error);
            component.hidden.push(object.label);
            continue;
        }
        if (!meshes.length || !meshes.some((m) => m.index.length)) continue;
        const body = bodyFrom(meshes, toCm(multiply(partMatrix(component.part), matrix)));
        // A link shows its target's colours unless it overrides them.
        const override = views.get(object.name)?.get('OverrideMaterial');
        const colours = await coloursOf(source === object || (override && flag(override)) ? object : source);
        if (colours.length > 1 && colours.length === body.faceStarts.length && colours.some((c) => c.join() !== colours[0].join())) {
            body.colors = new Float32Array(body.triangles.length);
            colours.forEach((rgb, f) => {
                const from = body.faceStarts[f] * 9;
                const to = f + 1 < body.faceStarts.length ? body.faceStarts[f + 1] * 9 : body.colors.length;
                for (let v = from; v < to; v += 3) body.colors.set(rgb, v);
            });
        } else if (colours.length) {
            body.color = colours[0];
        }
        body.name = object.label;
        body.object = object.name;
        body.hidden = !visible;
        const material = materialOf(object.properties) || (source !== object ? materialOf(source.properties) : null);
        if (material) {
            body.material = material.name;
            if (material.density) body.density = material.density;
        }
        component.bodies.push(body);
    }

    if (meshed.length && failures.length === meshed.length) throw failures[0];

    // Links into other documents beside this one: the linked body, or the
    // bodies of the linked part and the parts inside it, moved by the link
    // as a link in the same document would be. A hidden link isn't read,
    // and one whose document or object isn't there is listed as a reference.
    const linkedDocs = new Map();
    for (const { object, file, targetName, transform, placement } of externals) {
        const component = componentFor(object.name);
        if (!shown(object)) {
            component.hidden.push(object.label);
            continue;
        }
        if (!linkedDocs.has(file)) {
            linkedDocs.set(file, (async () => {
                const other = await sibling(file);
                return other ? readFreeCADFile(other, mesh, { status, sibling, depth: depth + 1 }) : null;
            })().catch(() => null));
        }
        const other = await linkedDocs.get(file);
        const all = other ? other.components.flatMap((c) => c.bodies) : [];
        const exact = all.filter((b) => b.object === targetName);
        const inside = (part) => {
            for (let p = part; p; p = other.parentOf(p)) if (p === targetName) return true;
            return false;
        };
        const drawn = !other ? []
            : !targetName ? all.filter((b) => !b.hidden)
                : exact.length ? exact
                    : other.components.filter((c) => c.part && inside(c.part)).flatMap((c) => c.bodies.filter((b) => !b.hidden));
        if (!drawn.length) {
            references.push(`${file} (${targetName || 'linked object'})`);
            continue;
        }
        // A link puts its target at its own placement, unless it adds to
        // the target's; the placement is in millimetres, the bodies in cm.
        const moved = transform ? placement : multiply(placement, invert(other.placementOf(targetName)));
        const m = multiply(partMatrix(component.part), moved).map((v, k) => (k % 4 === 3 ? v * MM : v));
        for (const body of drawn) {
            component.bodies.push({
                ...body,
                name: drawn.length === 1 ? object.label : `${object.label}: ${body.name}`,
                hidden: false,
                object: object.name,
                triangles: applyAll(m, body.triangles.slice()),
                normals: body.normals ? rotateAll(m, body.normals.slice()) : null,
                edges: body.edges ? applyAll(m, body.edges.slice()) : body.edges,
            });
        }
    }

    for (const object of flats) {
        const file = shapeFile(object.properties.get('Shape'));
        const component = componentFor(object.name);
        const sketch = { name: object.label, lines: null, lineStarts: [] };
        if (file.endsWith('.brp')) {
            try {
                // A sketch in a body is placed in the body's coordinates.
                const body = bodyOf(object.name);
                let m = toCm(partMatrix(component.part));
                if (body) m = multiply(m, placementMatrix(objects.get(body).properties.get('Placement')) || IDENTITY);
                const edges = readBrepEdges(utf8.decode(await read(file)));
                const lines = [];
                for (const points of edges) {
                    sketch.lineStarts.push(lines.length / 6);
                    for (let p = 0; p + 1 < points.length; p++) lines.push(...apply(m, points[p]), ...apply(m, points[p + 1]));
                }
                if (lines.length) sketch.lines = new Float32Array(lines);
            } catch { /* an outline is a nicety */ }
        }
        component.sketches.push(sketch);
    }

    // The history: each body's features in order, then the features outside
    // bodies in document order. Sketches are steps too, as in Fusion's
    // timeline, and every feature that uses a sketch names it, so selecting
    // the feature lights the sketch up.
    const timeline = [];
    const step = (object) => {
        const sheet = new Sheet(expressionsOf(object.properties), labels);
        // A Python feature (Draft and most add-ons) is named by its class.
        const python = childOf(object.properties.get('Proxy'), 'Python')?.attrs.class || null;
        if (isSketch(object.type)) sketchDimensions(object.properties, sheet);
        else if (python === 'ShapeString') shapeString(object.properties, sheet);
        else (FEATURES[object.type]?.read || generic)(object.properties, sheet);
        if (object.properties.get('Suppressed') && flag(object.properties.get('Suppressed'))) sheet.settings.unshift(['State', 'Suppressed']);
        const profile = linkSubs(object.properties.get('Profile'))[0]?.object;
        timeline.push({
            name: object.label,
            object: object.name,
            title: isSketch(object.type) ? 'Sketch' : python ? python.replace(/([a-z])([A-Z])/g, '$1 $2') : TITLE_OF(object.type),
            kind: kindOfType(object.type),
            sketch: isSketch(object.type),
            profile: profile ? labels.get(profile) || profile : null,
            settings: sheet.settings,
            parameters: sheet.parameters,
        });
    };
    const inBodies = new Set();
    for (const name of order) {
        const object = objects.get(name);
        if (!object?.type.startsWith('PartDesign::Body')) continue;
        for (const feature of links(object.properties.get('Group'))) {
            inBodies.add(feature);
            const child = objects.get(feature);
            if (child && !ORIGIN_TYPES.test(child.type)) step(child);
        }
    }
    for (const name of order) {
        const object = objects.get(name);
        if (!object || inBodies.has(name) || ORIGIN_TYPES.test(object.type)) continue;
        // A spreadsheet's named cells are often the design's own parameters
        // (FreeCAD designs are driven from them), so they are a step too.
        if (object.type === 'Spreadsheet::Sheet') {
            const cells = (childOf(object.properties.get('cells'), 'Cells')?.children || []).filter((c) => c.name === 'Cell' && c.attrs.alias);
            if (cells.length) {
                timeline.push({
                    name: object.label, title: 'Spreadsheet', kind: 'other', sketch: false, profile: null, settings: [],
                    parameters: cells.slice(0, 200).map((c) => ({ role: c.attrs.alias, name: '', expression: (c.attrs.content || '').replace(/^=/, '= ') })),
                });
            }
            continue;
        }
        // Containers, links and plain imported shapes have no history to show.
        if (/^(PartDesign::Body|App::Part|App::DocumentObjectGroup|App::Link|Assembly::|Spreadsheet::|App::FeaturePython$|App::MaterialObject|Part::Feature$)/.test(object.type)) continue;
        if (!shapeFile(object.properties.get('Shape'))) continue;
        step(object);
    }

    // An assembly whose parts are all components of their own is left with
    // nothing to show, so it isn't listed (FreeCAD lists the parts under it).
    const placed = new Set([...movingOf.values()].map((c) => c.part));
    for (let k = components.length - 1; k > 0; k--) {
        const c = components[k];
        if (placed.has(c.part) && c === componentOf.get(c.part) && !c.bodies.length && !c.sketches.length && !c.hidden.length) components.splice(k, 1);
    }
    const { joints, grounded } = readJoints(objects, order, { components, componentFor, partOf, partMatrix, placementOf, toCm });

    // The model as it was after the first `count` steps of the history. A
    // PartDesign feature keeps its body's whole shape as of that feature,
    // so a body is drawn as its last solid feature before the marker; any
    // other step's own shape is drawn unless a step before the marker used
    // it (a cut uses up the box it cut), as FreeCAD shows them. Bodies the
    // history doesn't make (links, imported shapes) stay as they are.
    // `meshWith(bytes)` triangulates a shape file, as `mesh` does.
    const stepObjects = timeline.map((s) => s.object || null);
    const replaced = new Set();
    for (const name of stepObjects) if (name) replaced.add(bodyOf(name) || name);
    const DATUM = /^PartDesign::(Plane|Line|Point|CoordinateSystem|ShapeBinder|SubShapeBinder|Body)/;
    const usedBy = (object) => {
        const out = new Set();
        for (const [key, property] of object.properties) {
            // What it's attached to or grouped with isn't used up by it.
            if (/^(Group|ExpressionEngine|Support|AttachmentSupport|MapMode|Origin|Tip|BaseFeature)$/.test(key)) continue;
            for (const name of links(property)) out.add(name);
            for (const { object: name } of linkSubs(property)) out.add(name);
            const single = link(property);
            if (single) out.add(single);
        }
        return out;
    };
    const rolled = new Map();
    // A body stops at its Tip, as FreeCAD draws it; features after the Tip
    // are kept but not shown.
    const pastTip = new Set();
    for (const object of objects.values()) {
        if (!object.type.startsWith('PartDesign::Body')) continue;
        const features = links(object.properties.get('Group'));
        const tip = link(object.properties.get('Tip'));
        const at = features.indexOf(tip);
        if (at >= 0) for (const name of features.slice(at + 1)) pastTip.add(name);
    }
    async function rollback(count, meshWith) {
        const before = stepObjects.slice(0, count).filter(Boolean);
        const last = new Map();
        const free = [];
        for (const name of before) {
            const object = objects.get(name);
            if (!object || isFlat(object.type) || !hasShape(object)) continue;
            const body = bodyOf(name);
            if (body) { if (!DATUM.test(object.type) && !pastTip.has(name)) last.set(body, name); } else free.push(name);
        }
        // Whatever a step before the marker used (a body a cut took, a box
        // a body was built on) is used up by then.
        const used = new Set();
        for (const name of before) {
            const object = objects.get(name);
            const owner = bodyOf(name) || name;
            for (const other of usedBy(object)) if (other !== name && other !== owner && bodyOf(other) !== owner) used.add(bodyOf(other) || other);
            const base = link(object?.properties.get('BaseFeature'));
            if (base && bodyOf(name) && !bodyOf(base)) used.add(base);
        }
        // What a later step uses was hidden by that step, not by the user.
        const usedLater = new Set();
        for (const name of stepObjects.slice(count).filter(Boolean)) {
            const object = objects.get(name);
            if (!object) continue;
            for (const other of usedBy(object)) usedLater.add(bodyOf(other) || other);
            const base = link(object.properties.get('BaseFeature'));
            if (base) usedLater.add(bodyOf(base) || base);
        }
        const drawn = [...last].filter(([owner]) => !used.has(owner)).map(([owner, name]) => ({ owner, name }))
            .concat(free.filter((name) => !used.has(name)).map((name) => ({ owner: name, name })));
        const bodies = [];
        for (const { owner, name } of drawn) {
            const file = hasShape(objects.get(name));
            if (!file.endsWith('.brp')) continue;
            if (!rolled.has(file)) {
                const job = read(file).then((bytes) => meshWith(bytes));
                // A failed mesh is tried again next time.
                job.catch(() => rolled.delete(file));
                rolled.set(file, job);
            }
            let meshes;
            try { meshes = await rolled.get(file); } catch { continue; }
            if (!meshes.length || !meshes.some((m) => m.index.length)) continue;
            const component = componentFor(owner);
            const body = bodyFrom(meshes, toCm(partMatrix(component.part)));
            // The owner's colour: a feature's faces don't match its body's.
            const colours = await coloursOf(objects.get(owner));
            if (colours.length) body.color = colours[0];
            body.name = objects.get(owner).label;
            body.object = owner;
            // Saved hidden, and not by a later step that used it, stays hidden.
            body.hidden = !shown(objects.get(owner)) && !usedLater.has(owner);
            const index = components.indexOf(component);
            bodies.push({ component: index < 0 ? 0 : index, body });
        }
        return { bodies, replaces: (body) => replaced.has(body.object) };
    }

    // Who made the file and when, as FreeCAD keeps them on the document.
    const detail = (label, value) => (value ? [[label, value]] : []);
    const when = (value) => (value ? value.replace('T', ' ').replace(/([+-]\d\d:\d\d|Z)$/, ' ($1)') : '');
    const details = [
        ...detail('Created', when(text(docProperties.get('CreationDate')))),
        ...detail('Created by', text(docProperties.get('CreatedBy'))),
        ...detail('Last changed', when(text(docProperties.get('LastModifiedDate')))),
        ...detail('Last changed by', text(docProperties.get('LastModifiedBy'))),
        ...detail('Company', text(docProperties.get('Company'))),
        ...detail('Comment', text(docProperties.get('Comment'))),
        ...detail('License', text(docProperties.get('License'))),
        ...detail('Saved with', doc?.attrs?.ProgramVersion ? `FreeCAD ${doc.attrs.ProgramVersion}` : ''),
    ];

    // The thumbnail FreeCAD saves with the document (when its setting is on).
    let picture = null;
    try { picture = entries.has('thumbnails/Thumbnail.png') ? await read('thumbnails/Thumbnail.png') : null; } catch { /* a nicety */ }
    return {
        name: text(docProperties.get('Label')) || null,
        rootName: null,
        references,
        components,
        joints,
        grounded,
        details,
        timeline,
        hiddenBodies: components.flatMap((c) => c.hidden),
        upAxis: 'z',
        picture,
        // For a document that links into this one: where an object sits,
        // and which part holds a part.
        placementOf,
        parentOf: (name) => partOf(name),
        rollbackWith: stepObjects.some(Boolean) ? rollback : null,
    };
}
