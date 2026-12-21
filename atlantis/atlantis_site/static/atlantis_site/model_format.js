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

// A STEP string's escapes for letters beyond ASCII: \X2\…\X0\ (UTF-16
// in hex), \X4\…\X0\ (UTF-32), \X\hh (one Latin-1 byte), \S\c (the
// letter 128 above c) and \\ for a backslash, read left to right so an
// escaped backslash is never the start of another escape.
export function stepText(value) {
    if (!value || !value.includes('\\')) return value;
    return value.replace(/\\\\|\\X2\\((?:[0-9A-F]{4})+)\\X0\\|\\X4\\((?:[0-9A-F]{8})+)\\X0\\|\\X\\([0-9A-F]{2})|\\S\\(.)/gi, (match, utf16, utf32, byte, high) => {
        if (match === '\\\\') return '\\';
        if (utf16) return String.fromCharCode(...utf16.match(/.{4}/g).map((h) => parseInt(h, 16)));
        if (utf32) return String.fromCodePoint(...utf32.match(/.{8}/g).map((h) => parseInt(h, 16)));
        if (byte) return String.fromCharCode(parseInt(byte, 16));
        return String.fromCharCode(high.charCodeAt(0) + 128);
    });
}

// What a STEP file's header says about it: FILE_NAME's time stamp, author,
// organisation and the programs that wrote it, and FILE_DESCRIPTION. As
// the file says, so placeholders like 'none' are left out.
export function stepDetails(bytes) {
    const head = new TextDecoder('latin1').decode(bytes.subarray(0, 65536));
    const header = head.slice(head.indexOf('HEADER;'), head.indexOf('ENDSEC;') + 1 || undefined).replace(/\/\*[\s\S]*?\*\//g, '');
    const strings = (entity) => {
        const at = header.search(new RegExp(`\\b${entity}\\s*\\(`));
        if (at < 0) return [];
        const end = header.indexOf(');', at);
        return [...header.slice(at, end < 0 ? undefined : end).matchAll(/'((?:[^']|'')*)'/g)].map(([, v]) => stepText(v.replace(/''/g, "'")).trim());
    };
    const real = (v) => v && !/^(none|unknown|n\/a|-|\s*)$/i.test(v);
    const [, stamp, ...rest] = strings('FILE_NAME');
    const people = rest.slice(0, -3).filter(real);
    const [preprocessor, system] = rest.slice(-3);
    const description = strings('FILE_DESCRIPTION').filter((v) => real(v) && !/^\d+;\d+$/.test(v));
    const rows = [];
    if (real(stamp)) rows.push(['Created', stamp.replace('T', ' ').replace(/([+-]\d\d:\d\d|Z)$/, ' ($1)')]);
    if (people.length) rows.push(['By', people.join(', ')]);
    if (real(system)) rows.push(['Made with', system]);
    if (real(preprocessor) && preprocessor !== system) rows.push(['Exported by', preprocessor]);
    if (description.length) rows.push(['Description', description.join(', ')]);
    return rows;
}

// IGES and plain BREP files go the same way, with `format` 'iges' or 'brep'.
export async function readStepFile(buffer, mesh, format = 'step') {
    const all = await mesh(new Uint8Array(buffer), format);
    const meshes = all.filter((m) => m.index.length);
    if (!meshes.length) throw new Error('it holds no shapes this preview can draw');
    const bodies = meshes.map((m, k) => {
        const body = bodyFrom([m], TO_CM);
        body.name = stepText(m.name) || `Body${k + 1}`;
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
    const result = { ...design(bodies), components: assemblyOf(all.root, all, meshes, bodies) };
    let details = [];
    try {
        if (format === 'step') details = stepDetails(new Uint8Array(buffer));
        if (format === 'iges') details = igesDetails(new Uint8Array(buffer));
    } catch { /* the header is a nicety */ }
    return { ...result, details };
}

// A STEP assembly as components, one for each part or sub-assembly under
// the top, named as the file names them, so the browser lists them as
// Fusion does. A single part, or a file with no tree, stays one list.
function assemblyOf(root, all, meshes, bodies) {
    const flat = [{ name: null, bodies, sketches: [], hidden: [] }];
    const bodyOf = new Map(meshes.map((m, k) => [all.indexOf(m), bodies[k]]));
    const held = (node) => [...(node.meshes || []), ...(node.children || []).flatMap(held)].filter((i) => bodyOf.has(i));
    let top = root;
    while (top && !(top.meshes || []).some((i) => bodyOf.has(i)) && top.children?.length === 1) top = top.children[0];
    const parts = (top?.children || []).filter((child) => held(child).length);
    if (parts.length < 2) return flat;
    const own = (top.meshes || []).filter((i) => bodyOf.has(i)).map((i) => bodyOf.get(i));
    return [
        { name: null, bodies: own, sketches: [], hidden: [] },
        ...parts.map((part, k) => ({ name: stepText(part.name) || `Part${k + 1}`, bodies: held(part).map((i) => bodyOf.get(i)), sketches: [], hidden: [] })),
    ];
}

// A slicer project's objects grouped by the plate they print on, when there
// is more than one plate; otherwise one list.
function byPlate(bodies, platesOf, plateNames) {
    const plates = [...new Set(platesOf.filter(Boolean))].sort((a, b) => a - b);
    const loose = bodies.filter((_, k) => !platesOf[k]);
    if (plates.length < 2) return design(bodies).components;
    return [
        { name: null, bodies: loose, sketches: [], hidden: [] },
        ...plates.map((plate) => ({
            name: `Plate ${plate}`,
            label: plateNames.get(plate) ? `Plate ${plate}: ${plateNames.get(plate)}` : `Plate ${plate}`,
            bodies: bodies.filter((_, k) => platesOf[k] === plate), sketches: [], hidden: [],
        })),
    ];
}

// What an IGES file's global section says about it: the program that wrote
// it, when, by whom and in what unit. The section is the lines marked G in
// column 73, read as fields that are numbers or counted strings (5Hhello).
export function igesDetails(bytes) {
    const text = new TextDecoder('latin1').decode(bytes.subarray(0, 65536));
    const global = text.split(/\r?\n/).filter((line) => line[72] === 'G').map((line) => line.slice(0, 72)).join('');
    if (!global) return [];
    const fields = [];
    let at = 0;
    let delimiter = ',';
    let record = ';';
    while (at < global.length && fields.length < 26) {
        const counted = /^\s*(\d+)H/.exec(global.slice(at, at + 12));
        let value;
        if (counted) {
            const start = at + counted[0].length;
            value = global.slice(start, start + Number(counted[1]));
            at = start + Number(counted[1]);
        } else {
            let end = at;
            while (end < global.length && global[end] !== delimiter && global[end] !== record) end++;
            value = global.slice(at, end).trim();
            at = end;
        }
        fields.push(value);
        if (fields.length === 1 && value) delimiter = value;
        if (fields.length === 2 && value) record = value;
        if (global[at] === record) break;
        at++;
    }
    const field = (n) => (fields[n - 1] || '').trim();
    const date = (value) => {
        const m = /^(\d{2,4})(\d{2})(\d{2})\.(\d{2})(\d{2})/.exec(value);
        if (!m) return '';
        const year = m[1].length === 2 ? `19${m[1]}` : m[1];
        return `${year}-${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
    };
    const real = (value) => value && !/^(unknown|none|n\/a)$/i.test(value);
    return [
        ['Created', date(field(18))],
        ['By', field(21)],
        ['Organisation', field(22)],
        ['Made with', field(5)],
        ['Units', field(15)],
    ].filter(([, value]) => real(value));
}

// ---------- STL ----------

// Triangles from a binary or text STL, in millimetres, and a colour per
// triangle where a binary file stores them in its spare two bytes.
function stlTriangles(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const head = new TextDecoder().decode(bytes.subarray(0, Math.min(bytes.length, 1024)));
    const looksText = /^\s*solid\b/.test(head) && /facet\s+normal/.test(head);
    if (bytes.length >= 84) {
        const count = view.getUint32(80, true);
        // Some exporters pad the end, or write "solid" in a binary header,
        // so a size that fits and no text facets is enough to call it binary.
        if (count === 0 && bytes.length === 84) return { raw: new Float32Array(0), colours: null };
        const fits = count > 0 && 84 + count * 50 <= bytes.length;
        if (fits && (84 + count * 50 === bytes.length || !looksText)) {
            const out = new Float32Array(count * 9);
            for (let t = 0; t < count; t++) {
                for (let v = 0; v < 9; v++) out[t * 9 + v] = view.getFloat32(84 + t * 50 + 12 + v * 4, true);
            }
            return { raw: out, colours: stlColours(bytes, view, count) };
        }
    }
    const text = new TextDecoder().decode(bytes);
    if (!/^\s*solid/.test(text)) throw new Error("it isn't an STL file this preview can read");
    // A text STL can hold several named solids, each a body of its own.
    const solids = [];
    for (const [, name, body] of text.matchAll(/^\s*solid[ \t]*([^\r\n]*)([\s\S]*?)(?:^\s*endsolid\b[^\r\n]*|$(?![\s\S]))/gm)) {
        const values = [];
        for (const match of body.matchAll(/vertex\s+(\S+)\s+(\S+)\s+(\S+)/g)) values.push(+match[1], +match[2], +match[3]);
        if (values.length && values.length % 9 === 0) solids.push({ name: name.trim(), raw: Float32Array.from(values) });
    }
    if (!solids.length) throw new Error("its triangles couldn't be read");
    return { raw: solids[0].raw, colours: null, solids };
}

// Two old conventions for colour in a binary STL's attribute bytes, five
// bits a channel: Materialise writes "COLOR=" in the header and clears the
// top bit on a coloured triangle, red in the low bits; VisCAM and SolidView
// set the top bit, blue in the low bits. Anything else is no colour.
function stlColours(bytes, view, count) {
    const header = new TextDecoder('latin1').decode(bytes.subarray(0, 80));
    const materialise = header.indexOf('COLOR=');
    let base = null;
    if (materialise >= 0 && materialise + 10 <= 80) base = [0, 1, 2].map((k) => bytes[materialise + 6 + k] / 255);
    const colours = new Float32Array(count * 3);
    let any = false;
    let first = -1;
    let same = true;
    for (let t = 0; t < count; t++) {
        const a = view.getUint16(84 + t * 50 + 48, true);
        if (first < 0) first = a; else if (a !== first) same = false;
        const five = (shift) => ((a >> shift) & 31) / 31;
        let rgb = null;
        if (base) rgb = a & 0x8000 ? base : [five(0), five(5), five(10)];
        else if (a & 0x8000) rgb = [five(10), five(5), five(0)];
        if (rgb) { any = true; colours.set(rgb, t * 3); } else colours.set([0.63, 0.63, 0.63], t * 3);
    }
    // All black or all white on every triangle is an exporter filling the
    // bytes in, not a colour anyone chose; one other colour throughout is.
    if (same && !base && [0, 0x7fff, 0x8000, 0xffff].includes(first)) return null;
    return any ? colours : null;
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
    const { raw, colours, solids } = stlTriangles(new Uint8Array(buffer));
    if (!raw.length) throw new Error('it has no triangles');
    const parts = solids || [{ name: '', raw }];
    return design(parts.map((part, k) => {
        for (let v = 0; v < part.raw.length; v++) part.raw[v] *= 0.1;
        return meshBody(part.raw, part.name || (parts.length > 1 ? `Mesh ${k + 1}` : 'Mesh'), solids ? null : colours);
    }));
}

// A body from a bare triangle soup (centimetres, 9 numbers a triangle), as
// an STL, 3MF or OBJ gives it: flat regions as its faces and sharp sides as
// its edges. `colours`, where given, is an RGB per triangle.
// Meshes another reader has already turned into triangles (glTF, through
// three.js's own loader), as a design: each { name, positions, colours }.
export function meshDesign(meshes, upAxis = 'z') {
    const bodies = meshes.filter((m) => m.positions.length >= 9).map((m, k) => meshBody(m.positions, m.name || `Mesh ${k + 1}`, m.colours));
    if (!bodies.length) throw new Error('it has no faces');
    return { ...design(bodies), upAxis };
}

function meshBody(raw, name, colours = null) {
    const count = raw.length / 9;
    const paint = (body, order) => {
        if (!colours) return body;
        const first = colours.subarray(0, 3).join();
        let mixed = false;
        for (let t = 1; t < count && !mixed; t++) mixed = colours.subarray(t * 3, t * 3 + 3).join() !== first;
        if (!mixed) { body.color = Array.from(colours.subarray(0, 3)); return body; }
        body.colors = new Float32Array(count * 9);
        order.forEach((t, k) => { for (let c = 0; c < 3; c++) body.colors.set(colours.subarray(t * 3, t * 3 + 3), k * 9 + c * 3); });
        return body;
    };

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
        return paint({ name, triangles: raw, normals: flatNormals(raw, order), faceStarts: [0], edges: null, edgeStarts: [] }, order);
    }

    // Corners matched by position, to a millionth of the mesh's size, in a
    // hash table of whole numbers (string keys were most of the time on a
    // large mesh), and each side's triangles.
    let min = Infinity;
    let max = -Infinity;
    for (const value of raw) { if (value < min) min = value; if (value > max) max = value; }
    const step = Math.max(max - min, 1e-9) * 1e-6;
    const total = count * 3;
    const q = new Int32Array(total * 3);
    for (let k = 0; k < total * 3; k++) q[k] = Math.round((raw[k] - min) / step);
    let size = 1;
    while (size < total * 2) size <<= 1;
    const table = new Int32Array(size).fill(-1); // corner id per slot
    const first = []; // a vertex of each corner, to compare against
    const keys = new Int32Array(total);
    for (let v = 0; v < total; v++) {
        const x = q[v * 3]; const y = q[v * 3 + 1]; const z = q[v * 3 + 2];
        let slot = (Math.imul(x, 73856093) ^ Math.imul(y, 19349663) ^ Math.imul(z, 83492791)) & (size - 1);
        for (;;) {
            const id = table[slot];
            if (id < 0) { table[slot] = first.length; keys[v] = first.length; first.push(v); break; }
            const w = first[id];
            if (q[w * 3] === x && q[w * 3 + 1] === y && q[w * 3 + 2] === z) { keys[v] = id; break; }
            slot = (slot + 1) & (size - 1);
        }
    }
    const corners = first.length;
    const sides = new Map();
    for (let t = 0; t < count; t++) {
        for (let c = 0; c < 3; c++) {
            const a = keys[t * 3 + c];
            const b = keys[t * 3 + ((c + 1) % 3)];
            if (a === b) continue;
            const key = a < b ? a * corners + b : b * corners + a;
            let side = sides.get(key);
            if (!side) { side = { triangles: [], a: t * 3 + c, b: t * 3 + ((c + 1) % 3), ka: a, kb: b }; sides.set(key, side); }
            side.triangles.push(t);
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
    return paint({
        name, triangles, normals: flatNormals(triangles, order), faceStarts,
        edges: new Float32Array(edges), edgeStarts,
    }, order);
}

// ---------- 3MF ----------

// Lengths in a 3MF's unit, in the viewer's centimetres.
const UNITS_3MF = { micron: 1e-4, millimeter: 0.1, centimeter: 1, inch: 2.54, foot: 30.48, meter: 100 };
const attrs = (text) => Object.fromEntries([...text.matchAll(/([\w:]+)="([^"]*)"/g)].map(([, k, v]) => [k, v]));
const hexColour = (value) => {
    const m = /^#?([0-9a-f]{6})/i.exec(value || '');
    return m ? [0, 2, 4].map((i) => parseInt(m[1].slice(i, i + 2), 16) / 255) : null;
};
// A 3MF transform: 12 numbers, rows of a 4×3 that points multiply on the right.
const transformOf = (text) => {
    const m = (text || '').trim().split(/\s+/).map(Number);
    return m.length === 12 && m.every(Number.isFinite) ? m : null;
};
const IDENTITY_3MF = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0];
const compose = (a, b) => { // a then b
    const out = new Array(12);
    for (let r = 0; r < 4; r++) for (let c = 0; c < 3; c++) {
        out[r * 3 + c] = a[r * 3] * b[c] + a[r * 3 + 1] * b[3 + c] + a[r * 3 + 2] * b[6 + c] + (r === 3 ? b[9 + c] : 0);
    }
    return out;
};

// Which filament a triangle is painted with in a multi-colour print (Bambu
// Studio's paint_color, PrusaSlicer's mmu_segmentation): the slicer's
// triangle-splitting code, read from its last hex digit back. A triangle
// split into smaller ones takes the filament most of its pieces use.
// 0 is the object's own filament.
function paintedFilament(code) {
    let at = code.length - 1;
    const nibble = () => (at >= 0 ? parseInt(code[at--], 16) : 0);
    const counts = new Map();
    const node = (depth) => {
        if (at < 0 || depth > 12) return;
        const bits = nibble();
        const split = bits & 3;
        if (!split) {
            let state = bits >> 2;
            if (state === 3) state = nibble() + 3;
            counts.set(state, (counts.get(state) || 0) + 1);
            return;
        }
        for (let k = 0; k <= split; k++) node(depth + 1);
    };
    node(0);
    let best = 0;
    let most = 0;
    for (const [state, n] of counts) if (n > most) { best = state; most = n; }
    return best;
}

// Reads a 3MF (a slicer's or CAD program's print file): each build item as
// a body, placed, in its material's or filament's colour where the file
// says, and the picture the slicer saved. `entries` are the zip's (see
// listZip), read with `unzip`.
export async function read3mfFile(entries, unzip) {
    try {
        return await readModel3mf(entries, unzip);
    } catch (error) {
        // A sliced plate exported on its own (Bambu Studio's and Orca's
        // .gcode.3mf) can hold the printer's G-code and no model: show what
        // it prints instead.
        const plates = [...entries.keys()].filter((name) => /^Metadata\/plate_\d+\.gcode$/i.test(name))
            .sort((x, y) => Number(/(\d+)\.gcode$/i.exec(x)[1]) - Number(/(\d+)\.gcode$/i.exec(y)[1]));
        if (!plates.length || !/no 3D model|no objects to print/.test(error.message)) throw error;
        const read = [];
        for (const name of plates) {
            const entry = entries.get(name);
            if (entry.size > 512 * 1048576) continue;
            const bytes = await unzip(entry);
            try {
                read.push([Number(/(\d+)\.gcode$/i.exec(name)[1]), readGcodeFile(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength))]);
            } catch { /* a plate with no printing moves is left out */ }
        }
        if (!read.length) throw error;
        // Every plate's G-code is in the printer's own coordinates, so the
        // plates are set side by side, 2 cm apart, rather than on top of
        // one another.
        let offset = 0;
        for (const [, plate] of read) {
            let low = Infinity; let high = -Infinity;
            for (const sketch of plate.components[0].sketches) {
                for (let k = 0; k < sketch.lines.length; k += 3) { low = Math.min(low, sketch.lines[k]); high = Math.max(high, sketch.lines[k]); }
            }
            if (!Number.isFinite(low)) continue;
            const shift = offset - low;
            if (shift && read.length > 1) for (const sketch of plate.components[0].sketches) for (let k = 0; k < sketch.lines.length; k += 3) sketch.lines[k] += shift;
            offset += high - low + 2;
        }
        const [[, first]] = read;
        let picture = null;
        const pictureEntry = entries.get(`Metadata/plate_${read[0][0]}.png`);
        try { picture = pictureEntry ? await unzip(pictureEntry) : null; } catch { /* a nicety */ }
        return {
            ...first,
            picture,
            // One plate is the design itself; several are a component each.
            components: read.length === 1 ? first.components
                : [{ name: null, bodies: [], hidden: [], sketches: [] }, ...read.map(([n, plate]) => ({ ...plate.components[0], name: `Plate ${n}`, label: `Plate ${n}` }))],
            summary: read.length === 1 ? first.summary : null,
            // Each plate's own time and filament, when there are several.
            details: read.length === 1 ? first.details : [
                ...first.details.filter(([label]) => label === 'Sliced with'),
                ...read.flatMap(([n, plate]) => plate.details.filter(([label]) => label !== 'Sliced with')
                    .map(([label, value]) => [`Plate ${n} ${label.toLowerCase()}`, value])),
            ],
        };
    }
}

async function readModel3mf(entries, unzip) {
    const text = async (name) => {
        const entry = entries.get(name) || [...entries.entries()].find(([k]) => k.toLowerCase() === name.toLowerCase())?.[1];
        // A page can't hold a model much past this as text.
        if (entry && entry.size > 256 * 1048576) throw new Error('its model is too large to preview here');
        return entry ? new TextDecoder().decode(await unzip(entry)) : null;
    };
    const rels = (await text('_rels/.rels')) || '';
    const rootPath = (/Target="\/?([^"]+)"[^>]*Type="[^"]*3dmodel"|Type="[^"]*3dmodel"[^>]*Target="\/?([^"]+)"/.exec(rels) || []).slice(1).find(Boolean) || '3D/3dmodel.model';
    const models = new Map(); // path -> { unit, objects, materials, build }
    const parse = (xml) => {
        const unit = UNITS_3MF[(attrs((/<model\b[^>]*>/.exec(xml) || [''])[0]).unit || 'millimeter').toLowerCase()] ?? 0.1;
        const materials = new Map();
        for (const [, head, body] of xml.matchAll(/<(?:\w+:)?basematerials\b([^>]*)>([\s\S]*?)<\/(?:\w+:)?basematerials>/g)) {
            materials.set(attrs(head).id, [...body.matchAll(/<(?:\w+:)?base\b([^>]*)\/?>/g)].map(([, a]) => hexColour(attrs(a).displaycolor)));
        }
        for (const [, head, body] of xml.matchAll(/<(?:\w+:)?colorgroup\b([^>]*)>([\s\S]*?)<\/(?:\w+:)?colorgroup>/g)) {
            materials.set(attrs(head).id, [...body.matchAll(/<(?:\w+:)?color\b([^>]*)\/?>/g)].map(([, a]) => hexColour(attrs(a).color)));
        }
        const objects = new Map();
        for (const [, head, body] of xml.matchAll(/<object\b([^>]*)>([\s\S]*?)<\/object>/g)) {
            const a = attrs(head);
            const object = { id: a.id, name: a.name || '', pid: a.pid, pindex: a.pindex, mesh: null, components: [] };
            const mesh = /<mesh>([\s\S]*?)<\/mesh>/.exec(body);
            if (mesh) {
                const vertices = [];
                for (const [, v] of mesh[1].matchAll(/<vertex\b([^>]*?)\/?>/g)) {
                    const x = /\bx="([^"]*)"/.exec(v); const y = /\by="([^"]*)"/.exec(v); const z = /\bz="([^"]*)"/.exec(v);
                    vertices.push(+x?.[1] || 0, +y?.[1] || 0, +z?.[1] || 0);
                }
                // v1 v2 v3 in the order the spec writes them; any other
                // attributes (a property) are read only where present.
                const triangles = [];
                for (const [, v1, v2, v3, rest] of mesh[1].matchAll(/<triangle\s+v1="(\d+)"\s+v2="(\d+)"\s+v3="(\d+)"([^>]*?)\/?>/g)) {
                    if (!rest.trim()) { triangles.push({ v1, v2, v3 }); continue; }
                    const pid = /\bpid="(\d+)"/.exec(rest);
                    const p1 = /\bp1="(\d+)"/.exec(rest);
                    const paint = /\b(?:paint_color|slic3rpe:mmu_segmentation)="([0-9A-Fa-f]+)"/.exec(rest);
                    triangles.push({ v1, v2, v3, pid: pid?.[1], p1: p1?.[1], paint: paint?.[1] });
                }
                // Any triangle written another way sends the whole mesh down
                // the slower path, so none is dropped.
                let written = 0;
                for (let at = mesh[1].indexOf('<triangle'); at >= 0; at = mesh[1].indexOf('<triangle', at + 9)) {
                    // (not the <triangles> that holds them)
                    if (mesh[1][at + 9] !== 's') written++;
                }
                if (triangles.length < written) {
                    triangles.length = 0;
                    for (const [, t] of mesh[1].matchAll(/<triangle\b([^>]*?)\/?>/g)) {
                        const a = attrs(t);
                        triangles.push({ ...a, paint: a.paint_color || a['slic3rpe:mmu_segmentation'] });
                    }
                }
                object.mesh = { vertices, triangles };
            }
            for (const [, c] of body.matchAll(/<component\b([^>]*?)\/?>/g)) {
                const ca = attrs(c);
                object.components.push({ id: ca.objectid, path: (ca['p:path'] || '').replace(/^\//, ''), transform: transformOf(ca.transform) || IDENTITY_3MF });
            }
            objects.set(object.id, object);
        }
        const build = [...xml.matchAll(/<item\b([^>]*?)\/?>/g)].map(([, i]) => {
            const ia = attrs(i);
            return { id: ia.objectid, path: (ia['p:path'] || '').replace(/^\//, ''), transform: transformOf(ia.transform) || IDENTITY_3MF, printable: ia.printable !== '0' };
        });
        return { unit, objects, materials, build };
    };
    let application = null;
    const load = async (path) => {
        if (!models.has(path)) {
            const xml = await text(path);
            // Which program wrote it, from the root model's head (read here
            // so a large model isn't unpacked twice).
            if (path === rootPath && xml) {
                const head = xml.indexOf('<resources');
                application = /<metadata name="Application">([^<]*)<\/metadata>/i.exec(head > 0 ? xml.slice(0, head) : xml)?.[1] || null;
            }
            models.set(path, xml ? parse(xml) : null);
        }
        return models.get(path);
    };
    const root = await load(rootPath);
    if (!root) throw new Error("it has no 3D model in it");

    // A slicer's filament colours, by extruder: Bambu Studio and Orca keep
    // them in project_settings.config, PrusaSlicer in Slic3r_PE.config.
    let filaments = [];
    const project = await text('Metadata/project_settings.config');
    if (project) { try { filaments = (JSON.parse(project).filament_colour || []).map(hexColour); } catch { /* not JSON */ } }
    if (!filaments.length) {
        const prusa = await text('Metadata/Slic3r_PE.config');
        const line = prusa && /;\s*extruder_colour\s*=\s*(.*)/.exec(prusa);
        if (line) filaments = line[1].split(';').map(hexColour);
    }
    // Each object's extruder, and the slicer's own names for objects.
    const extruders = new Map();
    const names = new Map();
    // Bambu Studio and Orca mark an object's parts: modifiers, negative
    // volumes and support blockers or enforcers aren't printed as solid.
    const notPrinted = new Set();
    // Bambu Studio and Orca put each object copy on a numbered plate.
    const plateOf = new Map();
    const plateNames = new Map();
    for (const file of ['Metadata/model_settings.config', 'Metadata/Slic3r_PE_model.config']) {
        const xml = await text(file);
        if (!xml) continue;
        for (const [, body] of xml.matchAll(/<plate>([\s\S]*?)<\/plate>/g)) {
            const plate = /key="plater_id"\s+value="(\d+)"/.exec(body)?.[1];
            if (!plate) continue;
            plateNames.set(plate, /key="plater_name"\s+value="([^"]*)"/.exec(body)?.[1] || '');
            for (const [, instance] of body.matchAll(/<model_instance>([\s\S]*?)<\/model_instance>/g)) {
                const object = /key="object_id"\s+value="(\d+)"/.exec(instance)?.[1];
                const copy = /key="instance_id"\s+value="(\d+)"/.exec(instance)?.[1] || '0';
                if (object) plateOf.set(`${object}/${copy}`, plate);
            }
        }
        for (const [, head, body] of xml.matchAll(/<object\b([^>]*)>([\s\S]*?)<\/object>/g)) {
            const id = attrs(head).id;
            const extruder = /key="extruder"\s+value="(\d+)"/.exec(body);
            const name = /key="name"\s+value="([^"]*)"/.exec(body);
            if (extruder) extruders.set(id, Number(extruder[1]));
            if (name) names.set(id, name[1]);
            for (const [, part] of body.matchAll(/<part\b([^>]*)>/g)) {
                const pa = attrs(part);
                if (pa.subtype && pa.subtype !== 'normal_part') notPrinted.add(`${id}/${pa.id}`);
            }
        }
    }

    const bodies = [];
    const platesOf = [];
    const copies = new Map();
    let total = 0;
    for (const [k, item] of root.build.entries()) {
        // Which copy of its object this item is, as the plates count them.
        const copy = copies.get(item.id) || 0;
        copies.set(item.id, copy + 1);
        if (!item.printable && root.build.length > 1) continue;
        // An item may name an object in another model file (production
        // extension), as Bambu Studio's and some CAD programs' do.
        const home = item.path ? await load(item.path) : root;
        const top = home?.objects.get(item.id);
        if (!top) continue;
        const fallback = filaments[(extruders.get(item.id) || 1) - 1] || null;
        const positions = [];
        const colours = [];
        // Gathers an object's triangles, placed, following its components
        // (which may be in other model files of the package).
        const gather = async (model, object, transform, depth) => {
            if (!object || depth > 8) return;
            if (object.mesh) {
                const { vertices, triangles } = object.mesh;
                const s = model.unit;
                const own = object.pid !== undefined ? model.materials.get(object.pid)?.[Number(object.pindex) || 0] : null;
                for (const t of triangles) {
                    const corners = [t.v1, t.v2, t.v3].map(Number);
                    if (!corners.every((v) => v >= 0 && v * 3 + 2 < vertices.length)) continue;
                    for (const v of corners) {
                        const x = vertices[v * 3]; const y = vertices[v * 3 + 1]; const z = vertices[v * 3 + 2];
                        positions.push(
                            (x * transform[0] + y * transform[3] + z * transform[6] + transform[9]) * s,
                            (x * transform[1] + y * transform[4] + z * transform[7] + transform[10]) * s,
                            (x * transform[2] + y * transform[5] + z * transform[8] + transform[11]) * s,
                        );
                    }
                    const pid = t.pid ?? object.pid;
                    const painted = t.paint ? paintedFilament(t.paint) : 0;
                    const rgb = (painted && filaments[painted - 1])
                        || (pid !== undefined ? model.materials.get(pid)?.[Number(t.p1 ?? object.pindex) || 0] : null) || own || fallback;
                    colours.push(...(rgb || [0.63, 0.63, 0.63]));
                }
            }
            for (const component of object.components) {
                if (depth === 0 && notPrinted.has(`${item.id}/${component.id}`)) continue;
                const other = component.path ? await load(component.path) : model;
                if (other) await gather(other, other.objects.get(component.id), compose(component.transform, transform), depth + 1);
            }
        };
        await gather(home, top, item.transform, 0);
        if (!positions.length) continue;
        total += positions.length;
        if (total > 3e7) throw new Error('it is too large to preview here');
        const anyColour = colours.some((v, i) => v !== [0.63, 0.63, 0.63][i % 3]);
        bodies.push(meshBody(Float32Array.from(positions), names.get(item.id) || top.name || `Object ${k + 1}`, anyColour ? Float32Array.from(colours) : null));
        platesOf.push(plateOf.get(`${item.id}/${copy}`) || null);
    }
    if (!bodies.length) {
        // Say why, where the file says: models encrypted for one printer
        // (the 3MF secure content extension), or lattices of beams only.
        const relations = (await Promise.all([...entries.keys()].filter((name) => /\.rels$/i.test(name)).slice(0, 20).map((name) => text(name)))).join('');
        if (/encryptedfile/i.test(relations)) throw new Error("its model is encrypted, so this preview can't read it");
        const xml = (await text(rootPath)) || '';
        if (/<(?:\w+:)?beamlattice\b/.test(xml)) throw new Error("it's a lattice of beams, which this preview doesn't draw");
        throw new Error('it has no objects to print');
    }
    // The plate picture a slicer saves (Bambu: Metadata/plate_1.png).
    let picture = null;
    const pictureEntry = ['Metadata/plate_1.png', 'Metadata/thumbnail.png', 'Metadata/plate_1_small.png']
        .map((n) => entries.get(n)).find(Boolean);
    try { picture = pictureEntry ? await unzip(pictureEntry) : null; } catch { /* a nicety */ }

    const details = application ? [['Made with', application.trim()]] : [];
    // A sliced project (Bambu Studio's .gcode.3mf, or a project sliced
    // before saving) says how long each plate prints and what it uses.
    const slices = await text('Metadata/slice_info.config');
    const duration = (seconds) => {
        const minutes = Math.round(seconds / 60);
        return minutes >= 60 ? `${Math.floor(minutes / 60)} h${minutes % 60 ? ` ${minutes % 60} min` : ''}` : `${minutes} min`;
    };
    let printing = 0;
    if (slices) {
        for (const [, plate] of slices.matchAll(/<plate>([\s\S]*?)<\/plate>/g)) {
            const meta = Object.fromEntries([...plate.matchAll(/<metadata key="(\w+)" value="([^"]*)"/g)].map(([, k, v]) => [k, v]));
            const label = `Plate ${meta.index || details.length}`;
            const seconds = Number(meta.prediction);
            const used = [...plate.matchAll(/<filament\b([^>]*)\/>/g)].map(([, f]) => attrs(f))
                .map((f) => `${Number(f.used_g || 0).toFixed(1)} g ${f.type || ''}`.trim());
            if (seconds > 0) {
                printing += seconds;
                details.push([`${label} print time`, duration(seconds)]);
            }
            if (used.length) details.push([`${label} filament`, used.join(', ')]);
            else if (Number(meta.weight) > 0) details.push([`${label} filament`, `${Number(meta.weight).toFixed(1)} g`]);
        }
    }
    // A sliced project's summary says how long it all takes to print.
    return { ...design(bodies), components: byPlate(bodies, platesOf, plateNames), picture, details, summary: printing ? `${duration(printing)} to print` : null };
}

// ---------- OBJ ----------

// Reads a Wavefront OBJ: each object or group a body (polygons fanned into
// triangles), in millimetres, as slicers and most CAD programs export it.
// The material libraries an OBJ names (mtllib), to look up beside it.
export function objLibraries(buffer) {
    const text = new TextDecoder().decode(new Uint8Array(buffer).subarray(0, 1048576));
    // Several may share a line, separated by spaces; a space inside a name
    // is written with a backslash before it.
    return [...text.matchAll(/^[ \t]*mtllib[ \t]+(.+?)\s*$/gm)]
        .flatMap((m) => m[1].replace(/\\ /g, '\u0000').split(/\s+/))
        .map((name) => name.replace(/\u0000/g, ' ').split(/[\\/]/).pop())
        .filter(Boolean);
}

// An MTL file's diffuse colours (Kd), by material name.
export function readMtl(buffer) {
    const colours = new Map();
    let name = null;
    for (const line of new TextDecoder().decode(new Uint8Array(buffer)).split(/\r?\n/)) {
        const words = line.trim().split(/\s+/);
        if (words[0] === 'newmtl') name = words.slice(1).join(' ');
        else if (words[0] === 'Kd' && name !== null && words.length >= 4) {
            const rgb = words.slice(1, 4).map(Number);
            if (rgb.every((v) => v >= 0 && v <= 1)) colours.set(name, rgb);
        }
    }
    return colours;
}

// `materials`, from readMtl, colours the faces that use them.
export function readObjFile(buffer, materials = new Map()) {
    const text = new TextDecoder().decode(new Uint8Array(buffer));
    const vertices = [];
    // Colour per vertex (v x y z r g b, as scanners and MeshLab write).
    const shades = [];
    const groups = [];
    let current = null;
    let colour = null;
    let coloured = false;
    const start = (name) => { current = { name, positions: [], colours: [] }; groups.push(current); };
    // Polylines (l), which some exports hold alone, as a drawing.
    const strokes = [];
    const strokeStarts = [];
    for (const raw of text.split(/\r?\n/)) {
        // Leading spaces and tabs between words are allowed.
        // Most lines are plain; only odd ones (indented, tabs, double
        // spaces, a bare g or o) are tidied, to keep big files quick.
        let line = raw;
        const c = raw.charCodeAt(0);
        if (c === 32 || c === 9 || /^\S+(\t|\s\s)/.test(raw) || raw.endsWith('\r') || raw.endsWith(' ')) line = raw.trim().replace(/^(\S+)\s+/, '$1 ');
        if (line === 'g' || line === 'o') line += ' ';
        if (line.startsWith('l ')) {
            const count = vertices.length / 3;
            const ids = line.split('#')[0].trim().split(/\s+/).slice(1).map((token) => {
                const n = parseInt(token, 10);
                return n < 0 ? count + n : n - 1;
            }).filter((n) => n >= 0 && n < count);
            if (ids.length >= 2 && strokes.length < 6e6) {
                strokeStarts.push(strokes.length / 6);
                for (let k = 0; k + 1 < ids.length; k++) {
                    const [a, b] = [ids[k], ids[k + 1]];
                    strokes.push(vertices[a * 3], vertices[a * 3 + 1], vertices[a * 3 + 2], vertices[b * 3], vertices[b * 3 + 1], vertices[b * 3 + 2]);
                }
            }
        } else if (line.startsWith('v ')) {
            const [, x, y, z, r, g, b] = line.split(/\s+/);
            vertices.push(+x * 0.1, +y * 0.1, +z * 0.1);
            const rgb = b !== undefined ? [+r, +g, +b] : null;
            shades.push(rgb && rgb.every((v) => v >= 0 && v <= 1) ? rgb : null);
        } else if (line.startsWith('o ') || line.startsWith('g ')) {
            const name = line.slice(2).trim();
            if (!current || current.positions.length || current.name !== name) start(name);
        } else if (line.startsWith('usemtl ')) {
            colour = materials.get(line.slice(7).trim()) || null;
            coloured ||= Boolean(colour);
        } else if (line.startsWith('f ')) {
            if (!current) start('Mesh');
            const count = vertices.length / 3;
            const ids = line.split('#')[0].trim().split(/\s+/).slice(1).map((token) => {
                const n = parseInt(token, 10);
                return n < 0 ? count + n : n - 1;
            }).filter((n) => n >= 0 && n < count);
            for (let k = 1; k + 1 < ids.length; k++) {
                const corners = [ids[0], ids[k], ids[k + 1]];
                for (const v of corners) current.positions.push(vertices[v * 3], vertices[v * 3 + 1], vertices[v * 3 + 2]);
                // A triangle takes its corners' average where they have colours.
                const own = corners.map((v) => shades[v]);
                const shade = own.every(Boolean) ? [0, 1, 2].map((i) => (own[0][i] + own[1][i] + own[2][i]) / 3) : null;
                if (shade) coloured = true;
                // A scan's own colours over a default material beside them.
                current.colours.push(...(shade || colour || [0.63, 0.63, 0.63]));
            }
        }
    }
    const bodies = groups.filter((g) => g.positions.length).map((g, k) => meshBody(Float32Array.from(g.positions), g.name || `Mesh ${k + 1}`,
        coloured ? Float32Array.from(g.colours) : null));
    if (!bodies.length && !strokes.length) throw new Error('it has no faces');
    const result = design(bodies);
    if (strokes.length) result.components[0].sketches = [{ name: 'Lines', lines: Float32Array.from(strokes), lineStarts: strokeStarts }];
    return result;
}

// ---------- G-code ----------

// Past this many extruding moves the rest of the print is left out: a page
// can draw this many lines, and the first layers show the part well enough.
const GCODE_MOVES = 1500000;

// A sliced print's G-code as the path the nozzle prints (extruding moves
// only, no travel), in centimetres, one sketch-like outline that the viewer
// draws; and what the slicer's comments say about the print.
const AXIS = Object.fromEntries(['X', 'Y', 'Z', 'E', 'I', 'J'].map((a) => [a, new RegExp(`${a}(-?[\\d.]+)`)]));
// What each slicer calls a kind of printing move, as one plain name: Cura's
// ;TYPE:WALL-OUTER, PrusaSlicer's ;TYPE:External perimeter and Bambu
// Studio's or Orca's ; FEATURE: Outer wall are all the outer wall.
const GCODE_KINDS = [
    [/^(wall-outer|external perimeter|outer wall|outer perimeter)$/i, 'Outer wall', 0xd9534f],
    [/^(wall-inner|perimeter|inner wall|inner perimeter)$/i, 'Inner walls', 0xe8a33d],
    [/^(overhang perimeter|overhang wall)$/i, 'Overhangs', 0x3c78d8],
    [/^(skin|solid infill|top solid infill|top surface|bottom surface|internal solid infill|bridge infill|internal bridge|bridge|solid layer)$/i, 'Top and bottom', 0x8e5bd0],
    [/^(fill|internal infill|sparse infill|infill|gap fill|gap infill)$/i, 'Infill', 0xc7a43a],
    [/^(support|support material|support-interface|support material interface|support interface|support transition|dense support)$/i, 'Support', 0x3aa37a],
    [/^(skirt|skirt\/brim|brim|skirt-brim)$/i, 'Skirt and brim', 0x7a8796],
    [/^(prime-tower|wipe tower|prime tower)$/i, 'Prime tower', 0x5aa0b8],
];
const GCODE_OTHER = 0x2a7fd4;
function gcodeKind(name) {
    for (const [pattern, label, color] of GCODE_KINDS) if (pattern.test(name)) return [label, color];
    const label = name.replace(/[-_]+/g, ' ').toLowerCase().replace(/^./, (c) => c.toUpperCase()).slice(0, 40);
    return [label, GCODE_OTHER];
}

export function readGcodeFile(buffer) {
    const text = new TextDecoder().decode(new Uint8Array(buffer));
    let lines = new Float32Array(Math.min(GCODE_MOVES, Math.max(4096, Math.ceil(text.length / 12))) * 6);
    let n = 0;
    let x = 0; let y = 0; let z = 0; let e = 0;
    let relative = false; let relativeE = false; let scale = 0.1;
    let cut = false;
    const comments = [];
    // The kind of move each printed segment is, when the slicer says.
    let kinds = new Uint8Array(lines.length / 6);
    const kindNames = [];
    const kindIndex = new Map();
    let kind = 0;
    const kindOf = (name) => {
        const [label, color] = gcodeKind(name);
        if (!kindIndex.has(label)) {
            if (kindNames.length >= 250) return kind - 1;
            kindIndex.set(label, kindNames.length);
            kindNames.push([label, color]);
        }
        return kindIndex.get(label);
    };
    // Layers, from the slicer's own layer-change comments where it writes
    // them (PrusaSlicer, Orca and Bambu ;LAYER_CHANGE, Cura ;LAYER:), else
    // from the nozzle rising at least 0.05 mm between printing moves (so a
    // vase-mode spiral isn't a layer per move).
    // Counted by kind of marker, since a slicer may write two kinds.
    const marked = [0, 0, 0, 0];
    let risen = 0;
    let layerZ = -Infinity;
    let at = 0;
    while (at < text.length) {
        let end = text.indexOf('\n', at);
        if (end < 0) end = text.length;
        const raw = text.slice(at, end);
        at = end + 1;
        const semi = raw.indexOf(';');
        if (semi >= 0) {
            // PrusaSlicer and Orca ;LAYER_CHANGE, Cura ;LAYER:, Bambu Studio
            // ; CHANGE_LAYER, Simplify3D ; layer 2, Z = 0.4.
            if (raw.startsWith(';LAYER_CHANGE')) marked[0]++;
            else if (raw.startsWith(';LAYER:')) marked[1]++;
            else if (/^;\s*CHANGE_LAYER\b/.test(raw)) marked[2]++;
            else if (/^;\s*layer \d+, Z\s*=/.test(raw)) marked[3]++;
            // Simplify3D writes "; feature outer perimeter", with no colon.
            const typed = /^;\s*(?:TYPE|FEATURE)\s*:\s*(.+?)\s*$/i.exec(raw) || /^;\s*feature\s+(.+?)\s*$/.exec(raw);
            if (typed && semi === 0) kind = kindOf(typed[1]) + 1;
            if (comments.length < 2000) comments.push(raw.slice(semi + 1).trim());
        }
        // A line number (N12) and checksum (*34) a printer host adds go.
        const code = (semi >= 0 ? raw.slice(0, semi) : raw).replace(/\*.*$/, '').trim().toUpperCase().replace(/^N\d+\s*/, '');
        if (!code) continue;
        const word = code.split(/\s+/)[0];
        // G90 and G91 set X, Y and Z only: slicers set the extruder's mode
        // once with M82 or M83 and switch G90 and G91 around it.
        if (word === 'G90') { relative = false; continue; }
        if (word === 'G91') { relative = true; continue; }
        if (word === 'M82') { relativeE = false; continue; }
        if (word === 'M83') { relativeE = true; continue; }
        if (word === 'G20') { scale = 2.54; continue; }
        if (word === 'G21') { scale = 0.1; continue; }
        if (word === 'G92') { const m = /E(-?[\d.]+)/.exec(code); if (m) e = +m[1]; continue; }
        if (!/^G0?[0-3]$/.test(word)) continue;
        const value = (axis) => { const m = AXIS[axis].exec(code); return m ? +m[1] : null; };
        const nx = value('X'); const ny = value('Y'); const nz = value('Z'); const ne = value('E');
        const tx = nx === null ? x : relative ? x + nx : nx;
        const ty = ny === null ? y : relative ? y + ny : ny;
        const tz = nz === null ? z : relative ? z + nz : nz;
        let extrudes = false;
        if (ne !== null) {
            extrudes = relativeE ? ne > 0 : ne > e;
            e = relativeE ? e + ne : ne;
        }
        // An arc (G2 clockwise, G3 anticlockwise) around the centre I, J
        // from its start, as short pieces; a full circle ends where it began.
        const points = [[tx, ty, tz]];
        const ci = value('I'); const cj = value('J');
        if ((word === 'G2' || word === 'G02' || word === 'G3' || word === 'G03') && (ci !== null || cj !== null)) {
            const cx = x + (ci || 0); const cy = y + (cj || 0);
            const r = Math.hypot(x - cx, y - cy);
            const a0 = Math.atan2(y - cy, x - cx);
            let sweep = Math.atan2(ty - cy, tx - cx) - a0;
            const clockwise = word === 'G2' || word === 'G02';
            if (clockwise && sweep >= 0) sweep -= 2 * Math.PI;
            if (!clockwise && sweep <= 0) sweep += 2 * Math.PI;
            const pieces = Math.max(2, Math.ceil(Math.abs(sweep) / (Math.PI / 24)));
            points.length = 0;
            for (let k = 1; k <= pieces; k++) {
                const a = a0 + (sweep * k) / pieces;
                points.push(k === pieces ? [tx, ty, tz] : [cx + r * Math.cos(a), cy + r * Math.sin(a), z + ((tz - z) * k) / pieces]);
            }
        }
        if (extrudes && tz * scale > layerZ + 0.005) { risen++; layerZ = tz * scale; }
        let [px, py, pz] = [x, y, z];
        for (const [qx, qy, qz] of points) {
            if (extrudes && !cut && (qx !== px || qy !== py)) {
                if (n + 6 > lines.length && lines.length < GCODE_MOVES * 6) {
                    const bigger = new Float32Array(Math.min(GCODE_MOVES * 6, lines.length * 2));
                    bigger.set(lines);
                    lines = bigger;
                    const more = new Uint8Array(bigger.length / 6);
                    more.set(kinds);
                    kinds = more;
                }
                if (n + 6 > lines.length) cut = true;
                else {
                    lines.set([px * scale, py * scale, pz * scale, qx * scale, qy * scale, qz * scale], n);
                    kinds[n / 6] = kind;
                    n += 6;
                }
            }
            [px, py, pz] = [qx, qy, qz];
        }
        x = tx; y = ty; z = tz;
    }
    if (!n) throw new Error('it has no printing moves');
    // PrusaSlicer and others write their summary at the end.
    for (const line of text.slice(-131072).split('\n')) {
        const semi = line.indexOf(';');
        if (semi >= 0) comments.push(line.slice(semi + 1).trim());
    }
    const details = gcodeDetails(comments);
    const layers = Math.max(...marked) || risen;
    // One drawing for each kind of move, in its own colour, so supports or
    // infill can be hidden; moves before the first kind is named go with
    // the rest under Other.
    const segments = n / 6;
    const counts = new Uint32Array(kindNames.length + 1);
    for (let k = 0; k < segments; k++) counts[kinds[k]]++;
    let sketches;
    if (kindNames.length < 2 && counts[0] === 0 || kindNames.length === 0) {
        sketches = [{ name: cut ? 'Toolpath (first part)' : 'Toolpath', lines: lines.slice(0, n), lineStarts: [0] }];
    } else {
        const parts = [...counts].map((count) => ({ lines: new Float32Array(count * 6), at: 0 }));
        for (let k = 0; k < segments; k++) {
            const part = parts[kinds[k]];
            part.lines.set(lines.subarray(k * 6, k * 6 + 6), part.at);
            part.at += 6;
        }
        sketches = parts.map((part, k) => (counts[k] ? {
            name: k ? kindNames[k - 1][0] : 'Other moves',
            color: k ? kindNames[k - 1][1] : GCODE_OTHER,
            lines: part.lines,
            lineStarts: [0],
        } : null)).filter(Boolean);
        if (cut) sketches.forEach((sketch) => { sketch.name += ' (first part)'; });
    }
    return {
        ...design([]),
        components: [{ name: null, bodies: [], hidden: [], sketches }],
        sketchFolder: 'Toolpaths',
        details,
        summary: [`${layers} layer${layers === 1 ? '' : 's'}`, details.find(([label]) => label === 'Print time')?.[1]].filter(Boolean).join(' · '),
    };
}

// What PrusaSlicer, Cura, Bambu Studio, Orca and others write about the
// print in their comments: who sliced it, how long it takes, what it uses.
function gcodeDetails(comments) {
    const find = (pattern) => { for (const c of comments) { const m = pattern.exec(c); if (m) return m[1].trim(); } return null; };
    const seconds = (value) => {
        const minutes = Math.round(Number(value) / 60);
        const h = Math.floor(minutes / 60); const m = minutes % 60;
        return h ? `${h} h${m ? ` ${m} min` : ''}` : `${m} min`;
    };
    // "1d 2h 3m 4s" as the slicers write it, read back into seconds.
    const spelled = (value) => {
        if (!value || !/^\s*(\d+\s*[dhms]\s*)+$/i.test(value)) return value;
        const unit = { d: 86400, h: 3600, m: 60, s: 1 };
        return seconds([...value.matchAll(/(\d+)\s*([dhms])/gi)].reduce((t, [, n, u]) => t + Number(n) * unit[u.toLowerCase()], 0));
    };
    const cura = find(/^TIME:(\d+)/);
    const rows = [
        ['Sliced with', find(/^generated by (.+?)(?: on .*)?$/i) || find(/^Generated with (.+)$/) || find(/^(BambuStudio [\d.]+)/) || find(/^(OrcaSlicer [\d.]+)/)],
        ['Print time', spelled(find(/total estimated time:\s*([^;]+)/i) || find(/^estimated printing time \(normal mode\)\s*=\s*(.+)$/i)
            // Simplify3D: "Build time: 1 hours 5 minutes".
            || find(/^Build time:\s*(.+)$/i)?.replace(/\b(day|hour|minute|second)s?\b/gi, (w) => w[0].toLowerCase())) || (cura ? seconds(cura) : null)],
        ['Filament', find(/^filament used \[g\]\s*=\s*(.+)$/i)?.replace(/^([\d.]+)$/, '$1 g') || find(/^Filament used:\s*(.+)$/) || find(/^Plastic weight:\s*(.+)$/i)],
        ['Material', find(/^filament_type\s*=\s*(.+)$/) || find(/^MATERIAL:(.+)$/)],
        ['Layer height', find(/^layer_height\s*=\s*(.+)$/)?.replace(/^([\d.]+)$/, '$1 mm') || find(/^Layer height:\s*(.+)$/)?.replace(/^([\d.]+)$/, '$1 mm')],
    ];
    return rows.filter(([, v]) => v);
}

// ---------- DXF ----------

// A 2D drawing (a laser-cut or CNC outline, mostly) from a DXF (text or binary): each
// layer's lines, polylines, circles, arcs, ellipses and splines, and the
// blocks inserted into it, as outlines the viewer draws like sketches.
// $INSUNITS codes, as centimetres.
const DXF_UNITS = { 1: 2.54, 2: 30.48, 3: 160934.4, 4: 0.1, 5: 1, 6: 100, 7: 100000, 8: 2.54e-6, 9: 2.54e-3, 10: 91.44, 11: 1e-8, 12: 1e-7, 13: 1e-4, 14: 10, 15: 1000, 16: 10000, 17: 100000 };
const DXF_LIMIT = 2000000;
export function readDxfFile(buffer) {
    const bytes = new Uint8Array(buffer);
    let pairs;
    if (new TextDecoder('latin1').decode(bytes.subarray(0, 18)) === 'AutoCAD Binary DXF') {
        pairs = binaryDxfPairs(bytes);
    } else {
        // Before AutoCAD 2007 (AC1021) text is in the Windows code page.
        const version = /\$ACADVER\s*\r?\n\s*1\s*\r?\n\s*(AC\d{4})/.exec(new TextDecoder('latin1').decode(bytes.subarray(0, 4096)))?.[1];
        const old = version && version < 'AC1021';
        const lines = new TextDecoder(old ? 'windows-1252' : 'utf-8').decode(bytes).split(/\r?\n/);
        pairs = [];
        for (let k = 0; k + 1 < lines.length; k += 2) pairs.push([Number(lines[k].trim()), lines[k + 1].trim()]);
    }
    // Header units, then the blocks and entities as lists of their pairs.
    let scale = 0.1;
    const unitsAt = pairs.findIndex(([code, value]) => code === 9 && value === '$INSUNITS');
    if (unitsAt >= 0 && DXF_UNITS[Number(pairs[unitsAt + 1]?.[1])]) scale = DXF_UNITS[Number(pairs[unitsAt + 1][1])];
    const blocks = new Map();
    const entities = [];
    const layerTable = [];
    let section = null;
    let block = null;
    let current = null;
    for (const [code, value] of pairs) {
        if (code === 0) {
            if (value === 'SECTION') { section = 'pending'; current = null; continue; }
            if (value === 'ENDSEC') { section = null; current = null; continue; }
            if (section === 'BLOCKS' && value === 'BLOCK') { block = { name: '', base: [0, 0, 0], entities: [] }; current = null; continue; }
            if (section === 'BLOCKS' && value === 'ENDBLK') { if (block) blocks.set(block.name, block); block = null; current = null; continue; }
            current = { type: value, data: [] };
            if (section === 'ENTITIES') entities.push(current);
            else if (section === 'TABLES' && value === 'LAYER') layerTable.push(current);
            else if (section === 'BLOCKS' && block) block.entities.push(current);
            continue;
        }
        if (section === 'pending' && code === 2) { section = value; continue; }
        if (section === 'BLOCKS' && block && !current) {
            if (code === 2) block.name = value;
            if (code === 10) block.base[0] = Number(value);
            if (code === 20) block.base[1] = Number(value);
            if (code === 30) block.base[2] = Number(value);
            continue;
        }
        if (current) current.data.push([code, value]);
    }
    // POLYLINE's VERTEX entities follow it until SEQEND: fold them in.
    const fold = (list) => {
        const out = [];
        for (const entity of list) {
            if (entity.type === 'VERTEX' && out.length && out[out.length - 1].type === 'POLYLINE' && !out[out.length - 1].done) {
                out[out.length - 1].vertices.push(entity);
            } else if (entity.type === 'SEQEND' && out.length && out[out.length - 1].type === 'POLYLINE') {
                out[out.length - 1].done = true;
            } else {
                if (entity.type === 'POLYLINE') entity.vertices = [];
                out.push(entity);
            }
        }
        return out;
    };
    for (const b of blocks.values()) b.entities = fold(b.entities);

    const layers = new Map();
    let count = 0;
    let shapes = 0;
    const segment = (layer, a, b) => {
        if (count >= DXF_LIMIT) return;
        if (!layers.has(layer)) layers.set(layer, { lines: [], starts: [] });
        const into = layers.get(layer);
        into.lines.push(a[0] * scale, a[1] * scale, a[2] * scale, b[0] * scale, b[1] * scale, b[2] * scale);
        count++;
    };
    const path = (layer, points, transform) => {
        if (points.length < 2) return;
        if (!layers.has(layer)) layers.set(layer, { lines: [], starts: [] });
        layers.get(layer).starts.push(layers.get(layer).lines.length / 6);
        shapes++;
        const placed = points.map(transform);
        for (let k = 0; k + 1 < placed.length; k++) segment(layer, placed[k], placed[k + 1]);
    };
    const arc = (cx, cy, cz, r, from, to) => {
        if (!Number.isFinite(from) || !Number.isFinite(to)) return [];
        const turn = 2 * Math.PI;
        let sweep = (((to - from) % turn) + turn) % turn;
        // A whole turn (5 to 365 degrees) wraps to a rounding error, not 0.
        if (sweep < 1e-9 || turn - sweep < 1e-9) sweep = turn;
        const pieces = Math.max(2, Math.ceil(sweep / (Math.PI / 32)));
        return Array.from({ length: pieces + 1 }, (_, k) => [cx + r * Math.cos(from + (sweep * k) / pieces), cy + r * Math.sin(from + (sweep * k) / pieces), cz]);
    };
    // The points between two polyline vertices with a bulge (the tangent of
    // a quarter of the arc's angle; 0 is straight).
    const bulged = (a, b, bulge) => {
        if (!bulge) return [a, b];
        const angle = 4 * Math.atan(bulge);
        const chord = Math.hypot(b[0] - a[0], b[1] - a[1]);
        if (!chord) return [a, b];
        // The centre sits off the chord's middle, to the left for an
        // anticlockwise (positive) bulge.
        const left = [-(b[1] - a[1]) / chord, (b[0] - a[0]) / chord];
        const off = chord / 2 / Math.tan(angle / 2);
        const c = [(a[0] + b[0]) / 2 + left[0] * off, (a[1] + b[1]) / 2 + left[1] * off];
        const r = Math.hypot(a[0] - c[0], a[1] - c[1]);
        const from = Math.atan2(a[1] - c[1], a[0] - c[0]);
        const pieces = Math.max(2, Math.ceil(Math.abs(angle) / (Math.PI / 32)));
        return Array.from({ length: pieces + 1 }, (_, k) => (k === pieces ? b
            : [c[0] + r * Math.cos(from + (angle * k) / pieces), c[1] + r * Math.sin(from + (angle * k) / pieces), a[2]]));
    };
    const inside = new Set();
    let inserts = 0;
    let withPaper = false;
    const draw = (list, placed, depth, parentLayer) => {
        for (const entity of list) {
            let transform = placed;
            if (count >= DXF_LIMIT) return;
            const get = (code, fallback = 0) => { const pair = entity.data.find(([c]) => c === code); return pair ? Number(pair[1]) : fallback; };
            const all = (code) => entity.data.filter(([c]) => c === code).map(([, v]) => Number(v));
            // Paper space (a drawing sheet's frame and title block) isn't the part.
            if (!withPaper && get(67) === 1) continue;
            let layer = entity.data.find(([c]) => c === 8)?.[1] || '0';
            if (layer === '0' && parentLayer) layer = parentLayer;
            const z = get(30);
            // An entity drawn facing down (extrusion 0, 0, -1, as some CAM
            // exports write arcs) has its own X mirrored.
            const facing = transform;
            const down = get(230, 1) < 0;
            if (down && (['CIRCLE', 'ARC', 'LWPOLYLINE', 'INSERT', 'HATCH', 'SOLID', 'TRACE'].includes(entity.type) || (entity.type === 'POLYLINE' && !(get(70) & 8)))) {
                transform = ([x, y, w]) => facing([-x, y, -w]);
            }
            switch (entity.type) {
            case 'LINE':
                path(layer, [[get(10), get(20), z], [get(11), get(21), get(31)]], transform);
                break;
            case 'CIRCLE':
                path(layer, arc(get(10), get(20), z, get(40), 0, 2 * Math.PI), transform);
                break;
            case 'ARC':
                path(layer, arc(get(10), get(20), z, get(40), (get(50) * Math.PI) / 180, (get(51) * Math.PI) / 180), transform);
                break;
            case 'LWPOLYLINE': {
                const points = [];
                let bulge = [];
                for (const [code, value] of entity.data) {
                    if (code === 10) { points.push([Number(value), 0, get(38)]); bulge.push(0); }
                    else if (code === 20 && points.length) points[points.length - 1][1] = Number(value);
                    else if (code === 42 && points.length) bulge[bulge.length - 1] = Number(value);
                }
                const closed = get(70) & 1;
                const out = [];
                const n = points.length;
                for (let k = 0; k < (closed ? n : n - 1); k++) {
                    const piece = bulged(points[k], points[(k + 1) % n], bulge[k]);
                    out.push(...(out.length ? piece.slice(1) : piece));
                }
                path(layer, out, transform);
                break;
            }
            case 'POLYLINE': {
                // A polygon or polyface mesh (flags 16, 64) isn't an outline.
                if (get(70) & 80) break;
                const points = entity.vertices.filter((v) => !(Number(v.data.find(([c]) => c === 70)?.[1] || 0) & 128)).map((v) => {
                    const g = (code) => Number(v.data.find(([c]) => c === code)?.[1] || 0);
                    return { p: [g(10), g(20), g(30)], bulge: g(42) };
                });
                const closed = get(70) & 1;
                const out = [];
                const n = points.length;
                for (let k = 0; k < (closed ? n : n - 1); k++) {
                    const piece = bulged(points[k].p, points[(k + 1) % n].p, points[k].bulge);
                    out.push(...(out.length ? piece.slice(1) : piece));
                }
                path(layer, out, transform);
                break;
            }
            case 'ELLIPSE': {
                const c = [get(10), get(20), z];
                const major = [get(11), get(21), get(31)];
                const ratio = get(40, 1);
                const from = get(41, 0);
                const turn = 2 * Math.PI;
                const span = get(42, turn) - from;
                if (!Number.isFinite(span) || !Number.isFinite(from)) break;
                // Parameters past a whole turn come back round to one.
                let sweep = ((span % turn) + turn) % turn;
                if (sweep < 1e-9 || turn - sweep < 1e-9) sweep = turn;
                const to = from + sweep;
                // The minor axis is the normal crossed with the major one.
                const minor = down ? [major[1] * ratio, -major[0] * ratio, 0] : [-major[1] * ratio, major[0] * ratio, 0];
                const pieces = Math.max(8, Math.ceil((to - from) / (Math.PI / 32)));
                path(layer, Array.from({ length: pieces + 1 }, (_, k) => {
                    const t = from + ((to - from) * k) / pieces;
                    return [0, 1, 2].map((i) => c[i] + major[i] * Math.cos(t) + minor[i] * Math.sin(t));
                }), transform);
                break;
            }
            case 'HATCH':
                // A filled area's outlines (an engraving's fill, a section's
                // hatching): each boundary as the shapes it is made of.
                for (const loop of hatchLoops(entity.data)) path(layer, loop.map(([x, y]) => [x, y, z]), transform);
                break;
            case 'SOLID':
            case 'TRACE':
            case '3DFACE': {
                // Three or four corners; a filled 2D SOLID lists its last two
                // crosswise, so its outline goes 1, 2, 4, 3.
                const corners = [0, 1, 2, 3].map((k) => [get(10 + k, get(10 + Math.min(k, 2))), get(20 + k, get(20 + Math.min(k, 2))), get(30 + k, get(30 + Math.min(k, 2)))]);
                const order = entity.type === '3DFACE' ? [0, 1, 2, 3, 0] : [0, 1, 3, 2, 0];
                path(layer, order.map((k) => corners[k]).filter((p, k, list) => k === 0 || p.some((v, i) => v !== list[k - 1][i])), transform);
                break;
            }
            case 'SPLINE': {
                const xs = all(10); const ys = all(20); const zs = all(30);
                const fx = all(11); const fy = all(21); const fz = all(31);
                const control = xs.map((x, k) => [x, ys[k] || 0, zs[k] || 0]);
                const knots = all(40);
                const degree = get(71, 3);
                const weights = all(41);
                if (control.length > degree && knots.length === control.length + degree + 1) {
                    path(layer, nurbs(degree, knots, control, weights.length === control.length ? weights : null), transform);
                } else if (fx.length >= 2) {
                    path(layer, fx.map((x, k) => [x, fy[k] || 0, fz[k] || 0]), transform);
                } else {
                    path(layer, control, transform);
                }
                break;
            }
            case 'INSERT': {
                const name = entity.data.find(([c]) => c === 2)?.[1];
                const inner = blocks.get(name);
                // A block that holds itself, directly or not, isn't followed.
                if (!inner || depth > 8 || inside.has(name) || ++inserts > 100000) break;
                const at = [get(10), get(20), z];
                const sx = get(41, 1); const sy = get(42, 1); const sz = get(43, 1);
                const angle = (get(50) * Math.PI) / 180;
                const cos = Math.cos(angle); const sin = Math.sin(angle);
                // An array insert (MINSERT): columns and rows of copies.
                const columns = Math.max(1, Math.min(1000, get(70, 1))); const rows = Math.max(1, Math.min(1000, get(71, 1)));
                const dx = get(44); const dy = get(45);
                inside.add(name);
                for (let row = 0; row < rows; row++) {
                    for (let column = 0; column < columns; column++) {
                        const place = ([x, y, w]) => {
                            const px = (x - inner.base[0]) * sx + column * dx; const py = (y - inner.base[1]) * sy + row * dy;
                            return transform([at[0] + px * cos - py * sin, at[1] + px * sin + py * cos, at[2] + (w - inner.base[2]) * sz]);
                        };
                        draw(inner.entities, place, depth + 1, layer);
                    }
                }
                inside.delete(name);
                break;
            }
            default:
                break;
            }
        }
    };
    const top = fold(entities);
    draw(top, (p) => p, 0, null);
    // A drawing laid out on its sheet alone has nothing else to show.
    if (!count && entities.some((entity) => entity.data.some(([code, value]) => code === 67 && Number(value) === 1))) {
        withPaper = true;
        shapes = 0;
        inserts = 0;
        draw(top, (p) => p, 0, null);
    }
    if (!count) throw new Error('it has no lines this preview can draw');
    let flat = true;
    for (const l of layers.values()) for (let k = 2; k < l.lines.length && flat; k += 3) flat = Math.abs(l.lines[k]) < 1e-6;
    // Each layer in its own colour, as the drawing sets it (laser cutters
    // often go by colour: one for cutting, another for engraving).
    const colours = new Map();
    for (const entry of layerTable) {
        const get = (code) => entry.data.find(([c]) => c === code)?.[1];
        const name = get(2);
        if (name === undefined) continue;
        const exact = get(420);
        const colour = exact !== undefined ? Number(exact) & 0xffffff : aciColour(Math.abs(Number(get(62))));
        if (colour !== null && Number.isFinite(colour)) colours.set(name, readable(colour));
    }
    const sketches = [...layers].filter(([, l]) => l.lines.length).map(([name, l]) => ({
        name, lines: Float32Array.from(l.lines), lineStarts: l.starts,
        ...(colours.has(name) ? { color: colours.get(name) } : {}),
    }));
    return {
        ...design([]),
        components: [{ name: null, bodies: [], hidden: [], sketches }],
        sketchFolder: 'Layers',
        summary: `${shapes} shape${shapes === 1 ? '' : 's'} on ${sketches.length} layer${sketches.length === 1 ? '' : 's'}${count >= DXF_LIMIT ? ' (first part)' : ''}`,
        details: [],
        flat,
    };
}

// A binary DXF as the same code and value pairs a text one holds: after
// its 22-byte sentinel, each group code (one byte before R13, 255 meaning
// a two-byte code follows; two bytes from R13 on) and a value whose type
// the code's range sets.
function binaryDxfPairs(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let at = 22;
    // R12 and earlier write "0" as one byte, so "SECTION" starts a byte on.
    const wide = bytes[23] === 0;
    let utf8 = false;
    const latin = new TextDecoder('windows-1252');
    const unicode = new TextDecoder('utf-8');
    const pairs = [];
    const need = (n) => { if (at + n > bytes.length) throw new Error('it is cut short'); };
    const string = () => {
        let end = bytes.indexOf(0, at);
        if (end < 0) end = bytes.length;
        const value = (utf8 ? unicode : latin).decode(bytes.subarray(at, end));
        at = end + 1;
        return value;
    };
    while (at < bytes.length && pairs.length < 2e7) {
        let code;
        if (wide) { need(2); code = view.getInt16(at, true); at += 2; }
        else {
            need(1);
            code = bytes[at++];
            if (code === 255) { need(2); code = view.getInt16(at, true); at += 2; }
        }
        let value;
        const between = (low, high) => code >= low && code <= high;
        if (between(10, 59) || between(110, 149) || between(210, 239) || between(460, 469) || between(1010, 1059)) {
            need(8); value = view.getFloat64(at, true); at += 8;
        } else if (between(60, 79) || between(170, 179) || between(270, 289) || between(370, 389) || between(400, 409) || between(1060, 1070)) {
            need(2); value = view.getInt16(at, true); at += 2;
        } else if (between(90, 99) || between(420, 429) || between(440, 459) || code === 1071) {
            need(4); value = view.getInt32(at, true); at += 4;
        } else if (between(160, 169)) {
            need(8); value = Number(view.getBigInt64(at, true)); at += 8;
        } else if (between(290, 299)) {
            need(1); value = bytes[at++];
        } else if (between(310, 319) || code === 1004) {
            need(1); const length = bytes[at++]; need(length); at += length; value = '';
        } else {
            value = string();
        }
        if (pairs.length && pairs[pairs.length - 1][1] === '$ACADVER' && code === 1) utf8 = String(value) >= 'AC1021';
        pairs.push([code, String(value)]);
        if (code === 0 && value === 'EOF') break;
    }
    return pairs;
}

// AutoCAD's colour numbers: 1 to 9 by name, 10 to 249 as 24 hues in five
// shades each (full and half strength), 250 to 255 greys. 7 is black or
// white by the background, so it gets the viewer's own line colour.
function aciColour(n) {
    if (!Number.isInteger(n) || n < 1 || n > 255 || n === 7) return null;
    const named = { 1: 0xff0000, 2: 0xffff00, 3: 0x00ff00, 4: 0x00ffff, 5: 0x0000ff, 6: 0xff00ff, 8: 0x808080, 9: 0xc0c0c0 };
    if (named[n]) return named[n];
    if (n >= 250) return [0x333333, 0x505050, 0x696969, 0x828282, 0xbebebe, 0xffffff][n - 250];
    const hue = Math.floor((n - 10) / 10) * 15;
    const step = (n - 10) % 10;
    const value = [1, 1, 0.8, 0.8, 0.6, 0.6, 0.5, 0.5, 0.3, 0.3][step];
    const saturation = step % 2 ? 0.5 : 1;
    const f = (k) => {
        const h = (k + hue / 60) % 6;
        return value - value * saturation * Math.max(0, Math.min(h, 4 - h, 1));
    };
    return (Math.round(f(5) * 255) << 16) | (Math.round(f(3) * 255) << 8) | Math.round(f(1) * 255);
}
// A colour dark enough to see on the viewer's pale grid; white and pale
// yellow lines would vanish.
function readable(colour) {
    const r = colour >> 16 & 255; const g = colour >> 8 & 255; const b = colour & 255;
    const light = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
    if (light <= 0.62) return colour;
    const k = 0.62 / light;
    return (Math.round(r * k) << 16) | (Math.round(g * k) << 8) | Math.round(b * k);
}

// A HATCH's boundary loops as lists of 2D points, read in order: each loop
// is a polyline (with bulges) or a run of edges (lines, arcs, elliptic arcs
// and splines). A clockwise arc or elliptic arc stores its angles mirrored.
function hatchLoops(data) {
    let at = data.findIndex(([code]) => code === 91);
    if (at < 0) return [];
    const loops = [];
    const count = Number(data[at][1]);
    at++;
    const take = (code) => {
        while (at < data.length && data[at][0] !== code) {
            // A code that starts the next loop or the hatch's tail means
            // this loop is short: stop rather than read into it.
            if (data[at][0] === 92 || data[at][0] === 75 || data[at][0] === 98) return null;
            at++;
        }
        if (at >= data.length) return null;
        return Number(data[at++][1]);
    };
    const angle = (degrees) => (degrees * Math.PI) / 180;
    for (let l = 0; l < count && l < 10000 && at < data.length; l++) {
        while (at < data.length && data[at][0] !== 92) at++;
        if (at >= data.length) break;
        const flags = Number(data[at++][1]);
        const points = [];
        if (flags & 2) {
            const hasBulge = take(72);
            const closed = take(73);
            const n = take(93);
            if (n === null) break;
            const vertices = [];
            for (let k = 0; k < n && at < data.length; k++) {
                const x = take(10); const y = take(20);
                if (!Number.isFinite(x) || !Number.isFinite(y)) break;
                let bulge = 0;
                if (hasBulge && data[at]?.[0] === 42) bulge = Number(data[at++][1]);
                vertices.push([x, y, bulge]);
            }
            for (let k = 0; k < vertices.length - (closed || vertices.length < 3 ? 0 : 1); k++) {
                const [ax, ay, bulge] = vertices[k];
                const [bx, by] = vertices[(k + 1) % vertices.length];
                points.push(...bulgedPoints([ax, ay], [bx, by], bulge).slice(points.length ? 1 : 0));
            }
        } else {
            const edges = take(93);
            if (edges === null) break;
            for (let e = 0; e < edges && e < 100000 && at < data.length; e++) {
                const type = take(72);
                let piece = [];
                if (type === 1) {
                    piece = [[take(10), take(20)], [take(11), take(21)]];
                } else if (type === 2 || type === 3) {
                    const cx = take(10); const cy = take(20);
                    let mx = 0; let my = 0;
                    if (type === 3) { mx = take(11); my = take(21); }
                    const size = take(40);
                    let from = angle(take(50)); let to = angle(take(51));
                    const ccw = take(73);
                    if (!Number.isFinite(from) || !Number.isFinite(to)) break;
                    if (!ccw) [from, to] = [-to, -from];
                    const turn = 2 * Math.PI;
                    from = ((from % turn) + turn) % turn;
                    to = ((to % turn) + turn) % turn;
                    if (to - from < 1e-9) to += turn;
                    const pieces = Math.max(4, Math.ceil((to - from) / (Math.PI / 32)));
                    const major = type === 2 ? [size, 0] : [mx, my];
                    const minor = type === 2 ? [0, size] : [-my * size, mx * size];
                    for (let k = 0; k <= pieces; k++) {
                        // An elliptic edge's ends are true angles, not the
                        // ellipse's own parameter.
                        const a = from + ((to - from) * k) / pieces;
                        const t = type === 3 && size ? Math.atan2(Math.sin(a) / size, Math.cos(a)) : a;
                        piece.push([cx + major[0] * Math.cos(t) + minor[0] * Math.sin(t), cy + major[1] * Math.cos(t) + minor[1] * Math.sin(t)]);
                    }
                    // A clockwise edge runs from its start the other way round.
                    if (!ccw) piece.reverse();
                } else if (type === 4) {
                    const degree = take(94);
                    take(73); take(74);
                    const nKnots = take(95); const nControl = take(96);
                    if (nKnots === null || nControl === null || nKnots > 100000 || nControl > 100000) break;
                    const knots = [];
                    for (let k = 0; k < nKnots; k++) knots.push(take(40));
                    const control = [];
                    const weights = [];
                    for (let k = 0; k < nControl; k++) {
                        control.push([take(10), take(20), 0]);
                        if (data[at]?.[0] === 42) weights.push(Number(data[at++][1]));
                    }
                    if (degree && control.length > degree && knots.length === control.length + degree + 1 && !knots.some((v) => v === null)) {
                        piece = nurbs(degree, knots, control, weights.length === control.length ? weights : null).map(([x, y]) => [x, y]);
                    } else piece = control.map(([x, y]) => [x, y]);
                } else break;
                if (piece.some(([x, y]) => x === null || y === null || !Number.isFinite(x) || !Number.isFinite(y))) break;
                points.push(...piece);
            }
        }
        if (points.length >= 2) loops.push(points);
        // The objects the boundary came from (97, then that many 330s).
        if (data[at]?.[0] === 97) at++;
    }
    return loops;
}

// The points between two polyline vertices with a bulge (the tangent of a
// quarter of the arc's angle; 0 is straight).
function bulgedPoints(a, b, bulge) {
    if (!bulge) return [a, b];
    const angle = 4 * Math.atan(bulge);
    const chord = Math.hypot(b[0] - a[0], b[1] - a[1]);
    if (!chord) return [a, b];
    const left = [-(b[1] - a[1]) / chord, (b[0] - a[0]) / chord];
    const off = chord / 2 / Math.tan(angle / 2);
    const c = [(a[0] + b[0]) / 2 + left[0] * off, (a[1] + b[1]) / 2 + left[1] * off];
    const r = Math.hypot(a[0] - c[0], a[1] - c[1]);
    const from = Math.atan2(a[1] - c[1], a[0] - c[0]);
    const pieces = Math.max(2, Math.ceil(Math.abs(angle) / (Math.PI / 32)));
    return Array.from({ length: pieces + 1 }, (_, k) => (k === pieces ? b
        : [c[0] + r * Math.cos(from + (angle * k) / pieces), c[1] + r * Math.sin(from + (angle * k) / pieces)]));
}

// Points along a NURBS curve, by de Boor's algorithm.
function nurbs(degree, knots, control, weights) {
    const start = knots[degree];
    const end = knots[knots.length - degree - 1];
    const pieces = Math.min(400, Math.max(16, control.length * 8));
    const w = weights || control.map(() => 1);
    const out = [];
    for (let k = 0; k <= pieces; k++) {
        const t = k === pieces ? end - 1e-9 * (end - start) : start + ((end - start) * k) / pieces;
        let span = degree;
        while (span < control.length - 1 && knots[span + 1] <= t) span++;
        const d = [];
        for (let j = 0; j <= degree; j++) {
            const i = span - degree + j;
            const [x, y, z] = control[i];
            d.push([x * w[i], y * w[i], z * w[i], w[i]]);
        }
        for (let r = 1; r <= degree; r++) {
            for (let j = degree; j >= r; j--) {
                const i = span - degree + j;
                const denominator = knots[i + degree - r + 1] - knots[i];
                const a = denominator ? (t - knots[i]) / denominator : 0;
                d[j] = d[j].map((v, m) => (1 - a) * d[j - 1][m] + a * v);
            }
        }
        const [x, y, z, h] = d[degree];
        out.push([x / h, y / h, z / h]);
    }
    return out;
}

// ---------- PLY ----------

// A PLY mesh (3D scans, and some CAD and slicer exports), text or binary:
// its vertices, with colours where it has them, and its faces as triangles.
const PLY_TYPES = {
    char: ['Int8', 1], int8: ['Int8', 1], uchar: ['Uint8', 1], uint8: ['Uint8', 1],
    short: ['Int16', 2], int16: ['Int16', 2], ushort: ['Uint16', 2], uint16: ['Uint16', 2],
    int: ['Int32', 4], int32: ['Int32', 4], uint: ['Uint32', 4], uint32: ['Uint32', 4],
    float: ['Float32', 4], float32: ['Float32', 4], double: ['Float64', 8], float64: ['Float64', 8],
};
export function readPlyFile(buffer) {
    const bytes = new Uint8Array(buffer);
    const headText = new TextDecoder('latin1').decode(bytes.subarray(0, Math.min(bytes.length, 65536)));
    const end = headText.search(/end_header\r?\n/);
    if (!headText.startsWith('ply') || end < 0) throw new Error("it isn't a PLY file this preview can read");
    const bodyAt = end + headText.slice(end).indexOf('\n') + 1;
    const format = /^format\s+(\S+)/m.exec(headText)?.[1];
    const elements = [];
    for (const line of headText.slice(0, end).split(/\r?\n/)) {
        const words = line.trim().split(/\s+/);
        if (words[0] === 'element') elements.push({ name: words[1], count: Number(words[2]), properties: [] });
        else if (words[0] === 'property' && elements.length) {
            elements[elements.length - 1].properties.push(words[1] === 'list'
                ? { list: true, countType: words[2], type: words[3], name: words[4] }
                : { type: words[1], name: words[2] });
        }
    }
    // Colours as 0 to 1: whole-number channels over their largest value.
    const vertexProps = elements.find((e) => e.name === 'vertex')?.properties || [];
    if (!['x', 'y', 'z'].every((axis) => vertexProps.some((p) => p.name === axis))) throw new Error('its vertices have no x, y and z');
    const MAX = { char: 127, int8: 127, uchar: 255, uint8: 255, short: 32767, int16: 32767, ushort: 65535, uint16: 65535, int: 2147483647, int32: 2147483647, uint: 4294967295, uint32: 4294967295 };
    const channel = (name) => vertexProps.find((p) => p.name === name);
    const colourScale = ['red', 'green', 'blue'].every(channel) ? (MAX[channel('red').type] || 1) : 0;
    const vertices = [];
    const shades = [];
    const faces = [];
    if (format === 'ascii') {
        const tokens = new TextDecoder().decode(bytes.subarray(bodyAt)).split(/\s+/).filter(Boolean);
        let at = 0;
        for (const element of elements) {
            for (let k = 0; k < element.count; k++) {
                const row = {};
                for (const p of element.properties) {
                    if (p.list) { const n = Number(tokens[at++]); row[p.name] = tokens.slice(at, at + n).map(Number); at += n; }
                    else row[p.name] = Number(tokens[at++]);
                }
                take(element.name, row);
            }
        }
    } else if (format === 'binary_little_endian' || format === 'binary_big_endian') {
        const little = format === 'binary_little_endian';
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        let at = bodyAt;
        const read = (type) => {
            const [kind, size] = PLY_TYPES[type] || [];
            if (!kind) throw new Error(`its ${type} values can't be read`);
            if (at + size > bytes.length) throw new Error('it is cut short');
            const value = view[`get${kind}`](at, little);
            at += size;
            return value;
        };
        for (const element of elements) {
            for (let k = 0; k < element.count; k++) {
                const row = {};
                for (const p of element.properties) {
                    if (p.list) { const n = read(p.countType); row[p.name] = Array.from({ length: n }, () => read(p.type)); }
                    else row[p.name] = read(p.type);
                }
                take(element.name, row);
            }
        }
    } else {
        throw new Error("it's a PLY file in a form this preview can't read");
    }
    function take(name, row) {
        if (name === 'vertex') {
            vertices.push(row.x * 0.1, row.y * 0.1, row.z * 0.1);
            shades.push(colourScale ? [row.red / colourScale, row.green / colourScale, row.blue / colourScale] : null);
        } else if (name === 'face') {
            faces.push(row.vertex_indices || row.vertex_index || []);
        }
    }
    const count = vertices.length / 3;
    const positions = [];
    const colours = [];
    let coloured = false;
    for (const face of faces) {
        for (let k = 1; k + 1 < face.length; k++) {
            const corners = [face[0], face[k], face[k + 1]];
            if (!corners.every((v) => v >= 0 && v < count)) continue;
            for (const v of corners) positions.push(vertices[v * 3], vertices[v * 3 + 1], vertices[v * 3 + 2]);
            const own = corners.map((v) => shades[v]);
            const shade = own.every(Boolean) ? [0, 1, 2].map((i) => (own[0][i] + own[1][i] + own[2][i]) / 3) : null;
            if (shade) coloured = true;
            colours.push(...(shade || [0.63, 0.63, 0.63]));
        }
    }
    if (!positions.length) throw new Error(count ? 'it is a point cloud with no faces to draw' : 'it has no faces');
    return design([meshBody(Float32Array.from(positions), 'Mesh', coloured ? Float32Array.from(colours) : null)]);
}
