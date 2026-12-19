// Reads STEP and STL files into the same shape of design as the Fusion and
// FreeCAD readers, so the zip pane can show them in the same viewer. Neither
// format has a history or sketches: a STEP file is finished shapes (meshed
// by OpenCascade, passed in as `mesh`), an STL a bare triangle mesh.
//
// Both are in millimetres and the viewer works in Fusion's centimetres, so
// coordinates are divided by ten on the way out.

import { bodyFrom, chains } from './freecad_format.js';

const TO_CM = [0.1, 0, 0, 0, 0, 0.1, 0, 0, 0, 0, 0.1, 0];

const design = (bodies) => ({
    name: null, rootName: null, references: [],
    components: [{ name: null, bodies, sketches: [], hidden: [] }],
    timeline: [], hiddenBodies: [], upAxis: 'z',
});

// ---------- STEP ----------

export async function readStepFile(buffer, mesh) {
    const meshes = (await mesh(new Uint8Array(buffer), 'step')).filter((m) => m.index.length);
    if (!meshes.length) throw new Error('it holds no shapes this preview can draw');
    const bodies = meshes.map((m, k) => {
        const body = bodyFrom([m], TO_CM);
        body.name = m.name || `Body${k + 1}`;
        // A colour per face where the file gives them, else the part's own.
        const faceColours = m.faceColors.map((c) => c || m.color);
        if (faceColours.some(Boolean) && new Set(faceColours.map(String)).size > 1) {
            body.colors = new Float32Array(body.triangles.length);
            faceColours.forEach((rgb, f) => {
                const from = body.faceStarts[f] * 9;
                const to = f + 1 < body.faceStarts.length ? body.faceStarts[f + 1] * 9 : body.colors.length;
                for (let v = from; v < to; v += 3) body.colors.set(rgb || [0.63, 0.63, 0.63], v);
            });
        } else if (faceColours[0] || m.color) {
            body.color = faceColours[0] || m.color;
        }
        return body;
    });
    return design(bodies);
}

// ---------- STL ----------

// Triangles from a binary or text STL, in millimetres.
function stlTriangles(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    if (bytes.length >= 84) {
        const count = view.getUint32(80, true);
        if (84 + count * 50 === bytes.length) {
            const out = new Float32Array(count * 9);
            for (let t = 0; t < count; t++) {
                for (let v = 0; v < 9; v++) out[t * 9 + v] = view.getFloat32(84 + t * 50 + 12 + v * 4, true);
            }
            return out;
        }
    }
    const text = new TextDecoder().decode(bytes);
    if (!/^\s*solid/.test(text)) throw new Error("it isn't an STL file this preview can read");
    const values = [];
    for (const match of text.matchAll(/vertex\s+(\S+)\s+(\S+)\s+(\S+)/g)) values.push(+match[1], +match[2], +match[3]);
    if (!values.length || values.length % 9) throw new Error("its triangles couldn't be read");
    return Float32Array.from(values);
}

// An STL has no faces, so flat regions are found by joining neighbouring
// triangles that lie in one plane; that is what measuring picks as a face.
// Edges are where neighbours meet at a sharp angle, or where the mesh is
// open, chained so each one measures as one line or curve.
const SHARP = Math.cos((30 * Math.PI) / 180);
const FLAT = Math.cos((0.5 * Math.PI) / 180);
// Past this many triangles the regions and edges take too long to work out
// in a page, so the mesh is drawn as one face with no edges.
const DETAIL_LIMIT = 400000;

export function readStlFile(buffer) {
    const raw = stlTriangles(new Uint8Array(buffer));
    const count = raw.length / 9;
    if (!count) throw new Error('it has no triangles');
    for (let k = 0; k < raw.length; k++) raw[k] *= 0.1;

    const normals = new Float32Array(count * 3);
    for (let t = 0; t < count; t++) {
        const p = raw.subarray(t * 9, t * 9 + 9);
        const ux = p[3] - p[0]; const uy = p[4] - p[1]; const uz = p[5] - p[2];
        const vx = p[6] - p[0]; const vy = p[7] - p[1]; const vz = p[8] - p[2];
        const nx = uy * vz - uz * vy; const ny = uz * vx - ux * vz; const nz = ux * vy - uy * vx;
        const length = Math.hypot(nx, ny, nz) || 1;
        normals.set([nx / length, ny / length, nz / length], t * 3);
    }
    const flatNormals = (triangles, order) => {
        const out = new Float32Array(triangles.length);
        order.forEach((t, k) => { for (let c = 0; c < 3; c++) out.set(normals.subarray(t * 3, t * 3 + 3), k * 9 + c * 3); });
        return out;
    };
    if (count > DETAIL_LIMIT) {
        const order = Array.from({ length: count }, (_, k) => k);
        return design([{ name: 'Mesh', triangles: raw, normals: flatNormals(raw, order), faceStarts: [0], edges: null, edgeStarts: [] }]);
    }

    // Corners matched by position, and each side's triangles.
    let min = Infinity;
    let max = -Infinity;
    for (const value of raw) { if (value < min) min = value; if (value > max) max = value; }
    const step = Math.max(max - min, 1e-9) * 1e-6;
    const keyOf = (v) => `${Math.round(raw[v * 3] / step)},${Math.round(raw[v * 3 + 1] / step)},${Math.round(raw[v * 3 + 2] / step)}`;
    const keys = Array.from({ length: count * 3 }, (_, v) => keyOf(v));
    const sides = new Map();
    for (let t = 0; t < count; t++) {
        for (let c = 0; c < 3; c++) {
            const a = keys[t * 3 + c];
            const b = keys[t * 3 + ((c + 1) % 3)];
            if (a === b) continue;
            const key = a < b ? `${a}|${b}` : `${b}|${a}`;
            if (!sides.has(key)) sides.set(key, { triangles: [], a: t * 3 + c, b: t * 3 + ((c + 1) % 3), ka: a, kb: b });
            sides.get(key).triangles.push(t);
        }
    }
    const dot = (s, t) => normals[s * 3] * normals[t * 3] + normals[s * 3 + 1] * normals[t * 3 + 1] + normals[s * 3 + 2] * normals[t * 3 + 2];

    // Flat regions, by flooding across sides whose triangles share a plane.
    const neighbours = Array.from({ length: count }, () => []);
    for (const side of sides.values()) {
        if (side.triangles.length !== 2) continue;
        const [s, t] = side.triangles;
        if (dot(s, t) > FLAT) { neighbours[s].push(t); neighbours[t].push(s); }
    }
    const region = new Int32Array(count).fill(-1);
    const order = [];
    const faceStarts = [];
    for (let seed = 0; seed < count; seed++) {
        if (region[seed] >= 0) continue;
        faceStarts.push(order.length);
        const id = faceStarts.length - 1;
        const stack = [seed];
        region[seed] = id;
        while (stack.length) {
            const t = stack.pop();
            order.push(t);
            for (const n of neighbours[t]) if (region[n] < 0) { region[n] = id; stack.push(n); }
        }
    }
    const triangles = new Float32Array(count * 9);
    order.forEach((t, k) => triangles.set(raw.subarray(t * 9, t * 9 + 9), k * 9));

    // Sharp and open sides, grouped by the regions they part, then chained.
    const groups = new Map();
    for (const side of sides.values()) {
        const [s, t] = side.triangles;
        const sharp = side.triangles.length !== 2 || (region[s] !== region[t] && dot(s, t) < SHARP);
        if (!sharp) continue;
        const key = side.triangles.map((x) => region[x]).sort((x, y) => x - y).join('|');
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(side);
    }
    const edges = [];
    const edgeStarts = [];
    const point = (v) => [raw[v * 3], raw[v * 3 + 1], raw[v * 3 + 2]];
    for (const group of groups.values()) {
        for (const chain of chains(group)) {
            edgeStarts.push(edges.length / 6);
            for (const [a, b] of chain) edges.push(...point(a), ...point(b));
        }
    }
    return design([{
        name: 'Mesh', triangles, normals: flatNormals(triangles, order), faceStarts,
        edges: new Float32Array(edges), edgeStarts,
    }]);
}
