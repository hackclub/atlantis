// Reads a Fusion design (.f3d, or the .f3z archive that wraps one) far enough
// to preview it: the bodies and sketches Fusion last drew, and the timeline.
//
// Nothing here rebuilds geometry. A saved design carries the display meshes
// Fusion itself drew (OGS.BlobFolder: a "world" scene graph and the
// "stream_mesh_000" buffers it points into), so a preview is a matter of
// slicing those buffers. The timeline comes from the design segment, where
// every feature is stored as a record holding its name, its number and the id
// of the feature before it.
//
// The format is undocumented, so every read is defensive: a record that does
// not parse is skipped, and a design with no mesh cache or no timeline says so
// rather than failing. Pure (its one import, fusion_brep.js, is too), so it
// can run outside a browser; the caller passes in a Zstandard decoder (newer
// Fusion compresses with it).

const utf16 = new TextDecoder('utf-16le');
const utf8 = new TextDecoder();

import { readBrepBodies, readBrepHistory } from './fusion_brep.js';

// ---------- zip ----------

// The archive's entries by name. Fusion writes small archives, and so do most
// people zipping a project; ZIP64 (over 4 GB or 65535 entries) is refused, and
// only the central directory is trusted for sizes.
export function listZip(bytes) {
    try {
        return readZipList(bytes);
    } catch (error) {
        // A record that points past the end is a damaged archive.
        if (error instanceof RangeError) throw new Error("it's damaged, or isn't the kind of file its name says");
        throw error;
    }
}
function readZipList(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let end = -1;
    for (let i = bytes.length - 22; i >= Math.max(0, bytes.length - 65557); i--) {
        if (view.getUint32(i, true) === 0x06054b50) { end = i; break; }
    }
    if (end < 0) throw new Error("it's damaged, or isn't the kind of file its name says");
    let count = view.getUint16(end + 10, true);
    let at = view.getUint32(end + 16, true);
    // Past 65535 entries or 4 GB the real numbers are in a ZIP64 record,
    // found through the locator just before the end record.
    const big = (offset) => Number(view.getBigUint64(offset, true));
    if ((count === 0xffff || at === 0xffffffff) && end >= 20 && view.getUint32(end - 20, true) === 0x07064b50) {
        const record = big(end - 12);
        if (record + 56 > bytes.length || view.getUint32(record, true) !== 0x06064b50) throw new Error('its ZIP64 record is damaged');
        count = big(record + 32);
        at = big(record + 48);
    }
    // (65535 entries is a legal count by itself; an offset past the end isn't.)
    if (at === 0xffffffff || at >= bytes.length) throw new Error("its ZIP64 record couldn't be found");
    const entries = new Map();
    for (let n = 0; n < count && view.getUint32(at, true) === 0x02014b50; n++) {
        const flags = view.getUint16(at + 8, true);
        const method = view.getUint16(at + 10, true);
        const time = view.getUint16(at + 12, true);
        const date = view.getUint16(at + 14, true);
        let packed = view.getUint32(at + 20, true);
        let size = view.getUint32(at + 24, true);
        const nameLength = view.getUint16(at + 28, true);
        const extraLength = view.getUint16(at + 30, true);
        const skip = nameLength + extraLength + view.getUint16(at + 32, true);
        let header = view.getUint32(at + 42, true);
        // A ZIP64 entry keeps its large numbers in an extra field, in this
        // order, for just the ones marked 0xffffffff.
        if (size === 0xffffffff || packed === 0xffffffff || header === 0xffffffff) {
            for (let x = at + 46 + nameLength; x + 4 <= at + 46 + nameLength + extraLength;) {
                const id = view.getUint16(x, true);
                const length = view.getUint16(x + 2, true);
                if (id === 1) {
                    let y = x + 4;
                    if (size === 0xffffffff) { size = big(y); y += 8; }
                    if (packed === 0xffffffff) { packed = big(y); y += 8; }
                    if (header === 0xffffffff) header = big(y);
                    break;
                }
                x += 4 + length;
            }
        }
        const name = entryName(bytes, at, nameLength, flags);
        at += 46 + skip;
        if (name.endsWith('/')) continue;
        const data = header + 30 + view.getUint16(header + 26, true) + view.getUint16(header + 28, true);
        entries.set(name, { method, size, encrypted: Boolean(flags & 1), raw: bytes.subarray(data, data + packed), saved: dosTime(date, time) });
    }
    return entries;
}

// An entry's name is UTF-8 when its flag says so. Otherwise it is in the
// old DOS code page, which Windows' own zipping still uses for names with
// accents; an Info-ZIP Unicode path field, where there is one, wins.
const CP437 = 'ÇüéâäàåçêëèïîìÄÅÉæÆôöòûùÿÖÜ¢£¥₧ƒáíóúñÑªº¿⌐¬½¼¡«»░▒▓│┤╡╢╖╕╣║╗╝╜╛┐└┴┬├─┼╞╟╚╔╩╦╠═╬╧╨╤╥╙╘╒╓╫╪┘┌█▄▌▐▀αßΓπΣσµτΦΘΩδ∞φε∩≡±≥≤⌠⌡÷≈°∙·√ⁿ²■ ';
function entryName(bytes, at, nameLength, flags) {
    const raw = bytes.subarray(at + 46, at + 46 + nameLength);
    if (flags & 0x800 || raw.every((b) => b < 0x80)) return utf8.decode(raw);
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const extraEnd = at + 46 + nameLength + view.getUint16(at + 30, true);
    for (let x = at + 46 + nameLength; x + 4 <= extraEnd;) {
        const id = view.getUint16(x, true);
        const length = view.getUint16(x + 2, true);
        if (id === 0x7075 && length > 5) return utf8.decode(bytes.subarray(x + 9, x + 4 + length));
        x += 4 + length;
    }
    // Names written as UTF-8 without the flag (common from macOS and Linux)
    // decode cleanly; anything else is read as DOS.
    try { return new TextDecoder('utf-8', { fatal: true }).decode(raw); } catch { /* not UTF-8 */ }
    return Array.from(raw, (b) => (b < 0x80 ? String.fromCharCode(b) : CP437[b - 0x80])).join('');
}

// A zip entry's MS-DOS date and time (local to whoever saved it, to two
// seconds) as "YYYY-MM-DD HH:MM", or null where it is unset.
function dosTime(date, time) {
    if (!date) return null;
    const pad = (n) => String(n).padStart(2, '0');
    const year = 1980 + (date >> 9);
    const month = (date >> 5) & 15;
    const day = date & 31;
    if (!month || month > 12 || !day) return null;
    return `${year}-${pad(month)}-${pad(day)} ${pad(time >> 11)}:${pad((time >> 5) & 63)}`;
}

export async function unzipEntry(entry, zstd) {
    if (entry.method === 0) return entry.raw;
    if (entry.method === 8) {
        const stream = new Blob([entry.raw]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
        return new Uint8Array(await new Response(stream).arrayBuffer());
    }
    if (entry.method === 93) return zstd(entry.raw);
    throw new Error(`unsupported compression (${entry.method})`);
}

// ---------- labels ----------

// The scene graph and the design segment both write strings as a u32 length
// then UTF-16. Walking the buffer once for every length-prefixed ASCII string
// in `wanted` gives each one's position, in file order.
function findLabels(bytes, wanted) {
    const found = [];
    const lengths = new Set([...wanted].map((label) => label.length));
    for (let i = 0; i + 8 < bytes.length; i++) {
        const length = bytes[i];
        if (!lengths.has(length) || bytes[i + 1] || bytes[i + 2] || bytes[i + 3] || bytes[i + 5]) continue;
        const start = i + 4;
        if (start + length * 2 > bytes.length) continue;
        let label = '';
        for (let k = 0; k < length; k++) {
            const lo = bytes[start + k * 2];
            if (bytes[start + k * 2 + 1] || lo < 0x20 || lo > 0x7e) { label = null; break; }
            label += String.fromCharCode(lo);
        }
        if (label && wanted.has(label)) found.push({ label, at: i, end: start + length * 2 });
    }
    return found;
}

// ---------- display meshes ----------

// Primitive types are Direct3D's topology numbers.
const LINE_LIST = 2;
const LINE_STRIP = 3;
const TRIANGLE_LIST = 4;
const TRIANGLE_STRIP = 5;

// The labels that say what the next mesh draws, and the ones that close a
// group: the faces and edges before a "Body" are that body's, the curves
// before a "Sketch3D" that sketch's.
const ROLES = new Set(['Face', 'Edge', 'SketchCurve', 'ProfileFace', 'ProfileEdge', 'SketchConstraint',
    'SketchDimension', 'OriginPlane', 'OriginAxis', 'OriginPoint', 'FTextNode', 'WorkGeometryClientType']);
const CLOSERS = new Set(['Body', 'Sketch3D', 'Component']);
// A component's content is drawn in its own coordinates, inside a
// "SingleNodeWorld", closed by a "Component" label and then an "Instance"
// node: the occurrence, whose transform places that content in the design.
// Content outside those worlds belongs to the root component.
const WORLD = 'SingleNodeWorld';
const INSTANCE = 'Instance';
const MESH = 'OgsSimpleMesh';
// A node's placement: a 4x4 float matrix, column by column, 5 bytes after
// the label. The last one before a "Sketch3D" places that sketch's plane;
// its curves are written in the sketch's own 2D coordinates.
const TRANSFORM = 'TransformAttribute';
const OVERRIDE = 'OverrideTransformAttribute';
const PASSIVE_PATH = 'PersistentPassiveNodePath';
// Written before a face's or a body's label with the id of the appearance
// Fusion paints it with. A face's own appearance wins over its body's.
const APPEARANCE = 'FProteinEffectAttribute';
// Construction geometry (and the origin's) is drawn as "WorkGeometryClientType"
// meshes: a plane as a filled quad and its outline. Its name follows in a text
// node, labelled with what it is; only the user's own planes are kept.
const WORK = 'WorkGeometryClientType';
const PLANE_NAME = 'ConstructionPlaneName';
const ORIGIN_NAMES = new Set(['OriginPlaneName', 'OriginAxisName', 'OriginPointName']);

function readString(view, at, expected) {
    const length = view.getUint32(at, true);
    if (length > 64 || at + 4 + length * 2 > view.byteLength) return null;
    const text = utf16.decode(new Uint8Array(view.buffer, view.byteOffset + at + 4, length * 2));
    if (expected && text !== expected) return null;
    return { text, end: at + 4 + length * 2 };
}

// The first plain string (u32 length, then UTF-16) within `span` bytes of `from`.
function nextString(view, from, span) {
    for (let i = from; i + 6 < Math.min(view.byteLength, from + span); i++) {
        const length = view.getUint32(i, true);
        if (!length || length > 64 || view.getUint8(i + 5)) continue;
        const text = readString(view, i);
        if (text && /^[\p{L}\p{N}\p{P}\p{Zs}\p{S}]+$/u.test(text.text)) return text.text;
    }
    return null;
}

// One mesh record: its primitive type, then a vertex format (written out in
// full the first time an id appears, by reference after that), the vertex
// range in the stream, and, behind a flag byte, the index range. Every mesh
// is read far enough to learn its format, since a later one may refer to it;
// only wanted meshes are decoded.
function readMesh(view, at, formats, stream, wanted) {
    const primitive = view.getUint32(at + 24, true);
    const formatLabel = readString(view, at + 31, 'VertexFormat');
    if (!formatLabel) return null;
    const id = readString(view, formatLabel.end);
    if (!id) return null;
    let q = id.end;
    if (view.getUint32(q + 4, true) !== 0) {
        const count = view.getUint32(q, true);
        if (count > 16) return null;
        let stride = 0;
        let normal = -1;
        for (let k = 0; k < count; k++) {
            const type = view.getUint32(q + 4 + k * 24, true);
            const semantic = view.getUint32(q + 8 + k * 24, true);
            const offset = view.getUint32(q + 12 + k * 24, true);
            stride = Math.max(stride, offset + type + 1);
            if (semantic === 1) normal = offset;
        }
        formats.set(id.text, { stride, normal });
        q += 4 + count * 24;
    }
    const format = formats.get(id.text);
    if (!format || !wanted) return null;
    const vertexAt = view.getUint32(q + 8, true);
    const vertexBytes = view.getUint32(q + 12, true);
    q += 16;
    const strideBytes = format.stride * 4;
    if (!strideBytes || vertexAt + vertexBytes > stream.byteLength || vertexBytes % strideBytes) return null;

    const count = vertexBytes / strideBytes;
    const data = new Float32Array(stream.buffer.slice(stream.byteOffset + vertexAt, stream.byteOffset + vertexAt + vertexBytes));
    const positions = new Float32Array(count * 3);
    const normals = format.normal >= 0 ? new Float32Array(count * 3) : null;
    for (let v = 0; v < count; v++) {
        const base = v * format.stride;
        positions.set(data.subarray(base, base + 3), v * 3);
        if (normals) normals.set(data.subarray(base + format.normal, base + format.normal + 3), v * 3);
    }

    let indices = null;
    if (view.getUint8(q) === 1) {
        const bufferLabel = readString(view, q + 1, 'AIndexBuffer');
        const bufferId = bufferLabel && readString(view, bufferLabel.end);
        if (!bufferId) return null;
        const indexAt = view.getUint32(bufferId.end + 5, true);
        const indexBytes = view.getUint32(bufferId.end + 9, true);
        if (indexAt + indexBytes > stream.byteLength || indexBytes % 4) return null;
        indices = new Uint32Array(stream.buffer.slice(stream.byteOffset + indexAt, stream.byteOffset + indexAt + indexBytes));
        for (const index of indices) if (index >= count) return null;
    }
    return { primitive, positions, normals, indices };
}

// Triangle and line lists the viewer can draw as they are.
function asTriangles(mesh) {
    const order = mesh.indices || Uint32Array.from({ length: mesh.positions.length / 3 }, (_, k) => k);
    if (mesh.primitive === TRIANGLE_LIST) return order;
    if (mesh.primitive !== TRIANGLE_STRIP) return null;
    const out = [];
    for (let k = 0; k + 2 < order.length; k++) {
        if (k % 2) out.push(order[k + 1], order[k], order[k + 2]);
        else out.push(order[k], order[k + 1], order[k + 2]);
    }
    return Uint32Array.from(out);
}

// Line segments as pairs of points.
function asSegments(mesh) {
    const p = mesh.positions;
    const order = mesh.indices || Uint32Array.from({ length: p.length / 3 }, (_, k) => k);
    const pairs = [];
    const step = mesh.primitive === LINE_LIST ? 2 : mesh.primitive === LINE_STRIP ? 1 : 0;
    if (!step) return null;
    for (let k = 0; k + 1 < order.length; k += step) {
        const a = order[k] * 3;
        const b = order[k + 1] * 3;
        pairs.push(p[a], p[a + 1], p[a + 2], p[b], p[b + 1], p[b + 2]);
    }
    return Float32Array.from(pairs);
}

function merge(parts, size) {
    const out = new Float32Array(parts.reduce((total, part) => total + part.length, 0));
    let at = 0;
    for (const part of parts) { out.set(part, at); at += part.length; }
    return out.length >= size ? out : null;
}

// Where each part starts in merge(parts), counted in line segments: one part
// is one curve (an edge or a sketch curve), which is what measuring picks.
function starts(parts) {
    const out = new Uint32Array(parts.length);
    let at = 0;
    parts.forEach((part, k) => { out[k] = at; at += part.length / 6; });
    return out;
}

// The rigid matrix at `at`, or null if there isn't one there.
function readPlacement(view, at) {
    if (at + 64 > view.byteLength) return null;
    const m = Array.from({ length: 16 }, (_, k) => view.getFloat32(at + k * 4, true));
    if (m[3] || m[7] || m[11] || m[15] !== 1 || !m.every(Number.isFinite)) return null;
    for (const c of [0, 4, 8]) if (Math.abs(Math.hypot(m[c], m[c + 1], m[c + 2]) - 1) > 1e-3) return null;
    return m;
}

// The next node id (sixteen hex digits, as a label) within `limit` bytes.
function nodeIdAfter(bytes, from, limit = 200) {
    for (let i = from; i + 36 <= Math.min(bytes.length, from + limit); i++) {
        if (bytes[i] !== 16 || bytes[i + 1] || bytes[i + 2] || bytes[i + 3]) continue;
        let id = '';
        for (let k = 0; k < 16; k++) {
            const c = bytes[i + 4 + k * 2];
            if (bytes[i + 5 + k * 2] || !((c >= 48 && c <= 57) || (c >= 65 && c <= 70))) { id = null; break; }
            id += String.fromCharCode(c);
        }
        if (id) return { id, end: i + 36 };
    }
    return null;
}

// Where a joint or a drag has moved an occurrence, the scene keeps its
// transform as it was made and adds an override that names that transform
// and gives where it now is, in the world.
function readOverrides(world, view) {
    const overrides = new Map();
    for (const { at, end } of findLabels(world, new Set([OVERRIDE]))) {
        const matrix = readPlacement(view, end + 5);
        const path = findLabels(world.subarray(end, Math.min(world.length, end + 400)), new Set([PASSIVE_PATH]))[0];
        if (!matrix || !path) continue;
        const own = nodeIdAfter(world, end + path.end, 120);
        const target = own && nodeIdAfter(world, own.end, 160);
        if (target) overrides.set(target.id, matrix);
    }
    return overrides;
}

function place(lines, m) {
    for (let k = 0; k < lines.length; k += 3) {
        const [x, y, z] = [lines[k], lines[k + 1], lines[k + 2]];
        lines[k] = m[0] * x + m[4] * y + m[8] * z + m[12];
        lines[k + 1] = m[1] * x + m[5] * y + m[9] * z + m[13];
        lines[k + 2] = m[2] * x + m[6] * y + m[10] * z + m[14];
    }
    return lines;
}

function rotate(vectors, m) {
    for (let k = 0; k < vectors.length; k += 3) {
        const [x, y, z] = [vectors[k], vectors[k + 1], vectors[k + 2]];
        vectors[k] = m[0] * x + m[4] * y + m[8] * z;
        vectors[k + 1] = m[1] * x + m[5] * y + m[9] * z;
        vectors[k + 2] = m[2] * x + m[6] * y + m[10] * z;
    }
    return vectors;
}

// How many of the points fall inside the box, grown a little.
function inside(lines, box) {
    let count = 0;
    for (let k = 0; k < lines.length; k += 3) {
        if ([0, 1, 2].every((a) => lines[k + a] >= box[a] - 0.5 && lines[k + a] <= box[a + 3] + 0.5)) count++;
    }
    return count;
}

// Moves one component's content to where its occurrence puts it. Bodies are
// always drawn in the component's own coordinates; sketches mostly are too,
// but some are already written where the design shows them, so a sketch
// keeps whichever position puts more of it beside the component's bodies.
function placeComponent(component, m) {
    const box = [Infinity, Infinity, Infinity, -Infinity, -Infinity, -Infinity];
    for (const body of component.bodies) {
        place(body.triangles, m);
        if (body.normals) rotate(body.normals, m);
        if (body.edges) place(body.edges, m);
        for (let k = 0; k < body.triangles.length; k += 3) {
            for (let a = 0; a < 3; a++) {
                box[a] = Math.min(box[a], body.triangles[k + a]);
                box[a + 3] = Math.max(box[a + 3], body.triangles[k + a]);
            }
        }
    }
    for (const plane of component.planes || []) {
        place(plane.fill, m);
        if (plane.outline) place(plane.outline, m);
    }
    const sketches = component.sketches.filter((sketch) => sketch.lines);
    if (!sketches.length) return;
    const placed = sketches.map((sketch) => place(sketch.lines.slice(), m));
    const before = sketches.reduce((total, sketch) => total + inside(sketch.lines, box), 0);
    const after = placed.reduce((total, lines) => total + inside(lines, box), 0);
    if (after >= before) sketches.forEach((sketch, k) => { sketch.lines = placed[k]; });
}

// Newer Fusion (late 2026 on) packs the display meshes of a body's faces and
// edges into one buffer of their own, OGS/DefaultScene/Fusion_mesh_000, and
// gives no mesh node to each face or edge. The face's or edge's record holds,
// 49 bytes after its label: a layout (6: points with normals, as a line
// strip; 7: points with normals and texture coordinates, then indexed
// triangles), a zero, the byte offset in that buffer, and the number of
// position, normal and (layout 7) texture values and indices. Each point is
// written whole, its values one after another, and the indices (u32) follow
// the points.
const PACKED_AT = 49;
function readPacked(view, at, packed) {
    if (at + 28 > view.byteLength) return null;
    const layout = view.getUint32(at, true);
    if ((layout !== 6 && layout !== 7) || view.getUint32(at + 4, true) !== 0) return null;
    const offset = view.getUint32(at + 8, true);
    const position = view.getUint32(at + 12, true);
    if (!position || position % 3 || view.getUint32(at + 16, true) !== position) return null;
    const count = position / 3;
    const texture = layout === 7 ? view.getUint32(at + 20, true) : 0;
    const indexCount = layout === 7 ? view.getUint32(at + 24, true) : 0;
    if (texture % count || (layout === 7 && (!indexCount || indexCount % 3))) return null;
    const stride = 6 + texture / count;
    const vertexBytes = count * stride * 4;
    if (offset + vertexBytes + indexCount * 4 > packed.byteLength) return null;
    const start = packed.byteOffset + offset;
    const data = new Float32Array(packed.buffer.slice(start, start + vertexBytes));
    const positions = new Float32Array(count * 3);
    const normals = new Float32Array(count * 3);
    for (let v = 0; v < count; v++) {
        positions.set(data.subarray(v * stride, v * stride + 3), v * 3);
        normals.set(data.subarray(v * stride + 3, v * stride + 6), v * 3);
    }
    let indices = null;
    if (layout === 7) {
        indices = new Uint32Array(packed.buffer.slice(start + vertexBytes, start + vertexBytes + indexCount * 4));
        for (const index of indices) if (index >= count) return null;
    }
    return { primitive: layout === 7 ? TRIANGLE_LIST : LINE_STRIP, positions, normals, indices };
}

// Every body (faces as non-indexed triangles, plus its edges) and every sketch
// (its curves), grouped into components. Each group placed by an occurrence
// carries that occurrence's id as `instance`.
function readScene(world, stream, packed = null) {
    const view = new DataView(world.buffer, world.byteOffset, world.byteLength);
    const formats = new Map();
    const components = [];
    let current = { bodies: [], sketches: [], planes: [], instance: null };
    let role = null;
    let faces = [];
    let faceNormals = [];
    let edges = [];
    let curves = [];
    let appearance = null;
    let faceAppearance = null;
    let faceAppearances = [];
    let placement = null;
    let placementId = null;
    const overrides = readOverrides(world, view);
    // The component worlds open around what is being read, innermost last.
    // A world's content is its component's; its "Component" label closes it
    // and the "Instance" after that places it, and everything in it, in the
    // world around it. The root component is the outermost.
    const frames = [{ groups: [], children: [], parent: null }];
    let closing = null;
    // The meshes of the construction plane being read, until its name says
    // whose they are.
    let work = { fill: [], outline: [] };
    // A face's mesh joins the body being collected, an edge's its edges, any
    // other line the sketch's curves.
    function take(kind, mesh) {
        if (kind === WORK) {
            const order = asTriangles(mesh);
            if (order) {
                const triangles = new Float32Array(order.length * 3);
                order.forEach((index, k) => triangles.set(mesh.positions.subarray(index * 3, index * 3 + 3), k * 3));
                work.fill.push(triangles);
            } else {
                const segments = asSegments(mesh);
                if (segments) work.outline.push(segments);
            }
        } else if (kind === 'Face') {
            const order = asTriangles(mesh);
            if (!order) return;
            const triangles = new Float32Array(order.length * 3);
            const normals = new Float32Array(order.length * 3);
            order.forEach((index, k) => {
                triangles.set(mesh.positions.subarray(index * 3, index * 3 + 3), k * 3);
                if (mesh.normals) normals.set(mesh.normals.subarray(index * 3, index * 3 + 3), k * 3);
            });
            faces.push(triangles);
            faceNormals.push(normals);
            faceAppearances.push(faceAppearance);
        } else {
            const segments = asSegments(mesh);
            if (segments) (kind === 'Edge' ? edges : curves).push(segments);
        }
    }
    const close = () => {
        if (current.bodies.length || current.sketches.length || current.planes.length) {
            components.push(current);
            const frame = frames[frames.length - 1];
            current.frame = frame;
            frame.groups.push(current);
        }
        current = { bodies: [], sketches: [], planes: [], instance: null };
        // Faces or curves no body or sketch claimed stay with their own node.
        faces = []; faceNormals = []; edges = []; faceAppearances = []; curves = [];
    };

    const labels = findLabels(world, new Set([...ROLES, ...CLOSERS, MESH, 'VertexFormat', APPEARANCE, TRANSFORM, WORLD, INSTANCE, PLANE_NAME, ...ORIGIN_NAMES]));
    // A "Component" label closes a world only where an "Instance" follows
    // it before the next world or component label; others name something
    // else.
    const closesWorld = (k) => {
        for (let j = k + 1; j < labels.length; j++) {
            if (labels[j].label === INSTANCE) return true;
            if (labels[j].label === WORLD || labels[j].label === 'Component') return false;
        }
        return false;
    };
    for (let index = 0; index < labels.length; index++) {
        const { label, at, end } = labels[index];
        if (label === PLANE_NAME) {
            // The plane's own name is the next string, a little way on.
            const name = nextString(view, end, 240);
            const fill = merge(work.fill, 9);
            if (fill) current.planes.push({ name, fill, outline: merge(work.outline, 6) });
            work = { fill: [], outline: [] };
            continue;
        }
        if (ORIGIN_NAMES.has(label)) {
            work = { fill: [], outline: [] };
            continue;
        }
        if (label === TRANSFORM) {
            placement = end + 5;
            placementId = nodeIdAfter(world, end + 69, 80)?.id ?? null;
            continue;
        }
        if (label === WORLD) {
            close();
            frames.push({ groups: [], children: [], parent: frames[frames.length - 1] });
            continue;
        }
        if (label === INSTANCE) {
            // The occurrence's id sits 10 bytes before its label, its
            // transform in the attribute just before.
            if (!closing) continue;
            const frame = closing;
            closing = null;
            const near = placement !== null && at - placement < 200;
            const moved = near && placementId ? overrides.get(placementId) : null;
            const matrix = moved || (near ? readPlacement(view, placement) : null);
            // Moved, its place is already in the world: the components
            // around it don't move it again.
            frame.moved = Boolean(moved);
            frame.instance = view.getUint32(at - 10, true);
            // A component with nothing of its own drawn (only components
            // inside it) still has its place in the browser.
            if (!frame.groups.length && frame.children.length) {
                const empty = { bodies: [], sketches: [], planes: [], instance: null, frame };
                components.push(empty);
                frame.groups.push(empty);
            }
            for (const group of frame.groups) {
                group.instance = frame.instance;
                group.componentId = frame.component;
                group.offset = matrix ? [matrix[12], matrix[13], matrix[14]] : [0, 0, 0];
                group.matrix = matrix;
                if (matrix) placeComponent(group, matrix);
            }
            // The components inside it move with it.
            if (matrix) {
                const inner = (f) => f.children.filter((child) => !child.moved).flatMap((child) => [...child.groups, ...inner(child)]);
                for (const group of inner(frame)) {
                    placeComponent(group, matrix);
                    group.matrix = group.matrix ? multiply(matrix, group.matrix) : matrix;
                    group.offset = [group.matrix[12], group.matrix[13], group.matrix[14]];
                }
            }
            continue;
        }
        if (label === APPEARANCE) {
            const id = readString(view, end + 5);
            appearance = id && /^[0-9A-Fa-f-]{36}$/.test(id.text) ? id.text.toUpperCase() : null;
            continue;
        }
        if (ROLES.has(label)) {
            role = label;
            faceAppearance = label === 'Face' ? appearance : null;
            appearance = null;
            // A newer file's face or edge carries its mesh in its record.
            if (packed && (label === 'Face' || label === 'Edge' || label === 'ProfileEdge')) {
                let mesh;
                try { mesh = readPacked(view, end + PACKED_AT, packed); } catch { mesh = null; }
                if (mesh) {
                    take(label, mesh);
                    role = null;
                }
            }
            continue;
        }
        if (label === 'Body') {
            const triangles = merge(faces, 9);
            if (triangles) {
                current.bodies.push({
                    triangles, normals: merge(faceNormals, 9), edges: merge(edges, 6), edgeStarts: starts(edges),
                    faceStarts: starts(faces.map((face) => ({ length: face.length * 2 }))).map((at) => at / 3),
                    faceAppearances, appearance, name: null,
                });
            }
            faces = []; faceNormals = []; edges = []; faceAppearances = [];
            appearance = null;
            continue;
        }
        if (label === 'Sketch3D') {
            // Kept even when empty, so the sketches line up with the
            // design's list of them, which is where their names come from.
            const lines = merge(curves, 6);
            const matrix = placement === null ? null : readPlacement(view, placement);
            current.sketches.push({ lines: lines && matrix ? place(lines, matrix) : lines, lineStarts: starts(curves), name: null });
            curves = [];
            continue;
        }
        if (label === 'Component') {
            if (!closesWorld(index)) continue;
            close();
            // The design's id of the component, big-endian, 13 bytes before.
            const id = at >= 13 ? view.getUint32(at - 13, false) : null;
            if (frames.length > 1) {
                closing = frames.pop();
                closing.component = id;
                frames[frames.length - 1].children.push(closing);
            } else {
                frames[0].component = id;
            }
            continue;
        }
        if (label !== MESH) continue;
        // A mesh only counts when a label just said what it is; constraint
        // glyphs and dimension text sit in unlabelled nodes and are skipped.
        const kind = role;
        role = null;
        // A sketch curve that bounds a profile is drawn as a ProfileEdge;
        // arcs and circles mostly come that way.
        const wanted = kind === 'Face' || kind === 'Edge' || kind === 'SketchCurve' || kind === 'ProfileEdge' || kind === WORK;
        let mesh;
        try { mesh = readMesh(view, end, formats, stream, wanted); } catch { mesh = null; }
        if (mesh) take(kind, mesh);
    }
    close();
    // Each group says which occurrence's group it sits in, if any.
    for (const group of components) {
        group.parentInstance = group.frame?.parent?.instance ?? null;
        delete group.frame;
    }
    return components;
}

// a × b, both 4×4 column by column.
function multiply(a, b) {
    const out = new Array(16).fill(0);
    for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) out[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k];
    return out;
}

// ---------- timeline ----------

// A feature record: i32 own id, its name, its number, a run of zeros, a 1,
// then (11 bytes on) the id of the feature before it and the bytes 04 01 00 00.
// Sketches carry -1 for both ids and sit outside that chain.
function readTimeline(segment) {
    const view = new DataView(segment.buffer, segment.byteOffset, segment.byteLength);
    let features = [];
    for (let i = 4; i + 80 < segment.length; i++) {
        const length = segment[i];
        if (!length || length > 48 || segment[i + 1] || segment[i + 2] || segment[i + 3]) continue;
        let q = i + 4 + length * 2;
        if (q + 60 > segment.length) continue;
        const number = view.getUint32(q, true);
        if (number > 100000) continue;
        q += 4;
        let zeros = 0;
        while (zeros < 20 && segment[q + zeros] === 0) zeros++;
        if (zeros < 12 || zeros > 18 || segment[q + zeros] !== 1) continue;
        q += zeros + 1;
        // Some features (a combine, a joint, ...) carry ten more bytes
        // before the id of the one before them: a 1, then a u32.
        const shift = segment[q + 10] === 1 ? 10 : 0;
        // A sketch that came in with a pasted component is written with
        // 0x101; it belongs to that component, not to the design's timeline.
        // Newer Fusion versions write every feature with 0x101, so a file
        // with no 0x104 feature at all has its timeline in those.
        const flags = view.getUint32(q + 15 + shift, true);
        if (flags !== 0x104 && flags !== 0x101) continue;
        const copied = flags === 0x101;
        const name = utf16.decode(segment.subarray(i + 4, i + 4 + length * 2));
        if (/[\u0000-\u001f]/.test(name)) continue;
        features.push({
            copied,
            id: view.getInt32(i - 4, true),
            previous: view.getInt32(q + 11 + shift, true),
            name: `${name}${number || ''}`,
            sketch: view.getInt32(i - 4, true) === -1,
            // What the feature made: for a sketch, an id just past the
            // sketch's own, so sketches sort into creation order by it.
            target: view.getUint32(q, true),
            at: i,
            parameters: [],
            operation: readOperation(segment, view, i),
        });
        i = q;
    }
    // Where most features are 0x104, the 0x101 ones came in with pasted
    // components. Newer files write nearly all with 0x101; there it marks
    // nothing.
    const marked = features.filter((feature) => !feature.copied).length;
    if (marked && marked * 2 > features.length) {
        features = features.filter((feature) => !feature.copied || feature.sketch);
    } else {
        features.forEach((feature) => { feature.copied = false; });
    }
    // File order is nearly the timeline's order; features moved after the
    // fact are not, so lay the chained ones out by their chain, in the slots
    // that chain's features held, and leave each sketch where it was
    // written. An assembly has a chain for each component's own history.
    const chained = features.filter((feature) => !feature.sketch);
    const ids = new Set(chained.map((feature) => feature.id));
    const used = new Set();
    const placed = new Map();
    for (const head of chained.filter((f) => !ids.has(f.previous))) {
        if (used.has(head)) continue;
        const chain = [];
        for (let feature = head; feature && !used.has(feature);) {
            chain.push(feature);
            used.add(feature);
            feature = chained.find((f) => !used.has(f) && f.previous === feature.id);
        }
        const slots = chain.map((feature) => chained.indexOf(feature)).sort((a, b) => a - b);
        chain.forEach((feature, k) => placed.set(slots[k], feature));
    }
    if (placed.size !== chained.length) return features;
    let next = 0;
    return features.map((feature) => (feature.sketch ? feature : placed.get(next++)));
}

// A feature's record starts with a class tag (u32 3, then three digits) and
// its id. In an extrude's, the u32 13 bytes after that (23 when it starts
// from an offset) is the operation the dialog shows: 1 joins, 2 cuts, 4 makes a new body. 3 and 5 follow
// Fusion's order (intersect, new component) but haven't been seen in a
// file. Other features store something else there, so the viewer reads it
// only for extrudes.
const OPERATIONS = { 1: 'Join', 2: 'Cut', 3: 'Intersect', 4: 'New Body', 5: 'New Component' };

function readOperation(segment, view, at) {
    const digit = (k) => segment[k] >= 48 && segment[k] <= 57;
    for (let k = at - 4; k > Math.max(0, at - 600); k--) {
        if (segment[k] !== 3 || segment[k + 1] || segment[k + 2] || segment[k + 3] || !digit(k + 4) || !digit(k + 5) || !digit(k + 6)) continue;
        if (k + 42 > segment.length || segment[k + 20] !== 1) return null;
        // A start offset adds a flag and the id of what it is measured from.
        return OPERATIONS[view.getUint32(segment[k + 25] === 1 ? k + 38 : k + 28, true)] || null;
    }
    return null;
}

// ---------- parameters ----------

function readText(view, bytes, at) {
    if (at + 4 > bytes.length) return null;
    const length = view.getUint32(at, true);
    if (length > 80 || at + 4 + length * 2 > bytes.length) return null;
    const text = utf16.decode(bytes.subarray(at + 4, at + 4 + length * 2));
    if (/[\u0000-\u001f\ufffd]/.test(text)) return null;
    return { text, end: at + 4 + length * 2 };
}

// A parameter: its expression ("4.1 in"), a run of zero bytes, its role in
// the feature ("AlongDistance", "Linear Dimension-2"), an empty string, its
// unit, its name ("d15"), then its value in Fusion's internal units.
function readParameters(segment) {
    const view = new DataView(segment.buffer, segment.byteOffset, segment.byteLength);
    const found = [];
    for (let i = 0; i + 40 < segment.length; i++) {
        const length = segment[i];
        if (!length || length > 60 || segment[i + 1] || segment[i + 2] || segment[i + 3] || segment[i + 5]) continue;
        const expression = readText(view, segment, i);
        // A number with its unit, or a sketch text's quoted string.
        // A text's is followed by a 1 before the zeros.
        const quoted = expression && /^'[^']*'$/.test(expression.text);
        if (!expression || !(quoted || /\d/.test(expression.text))) continue;
        const after = expression.end + (quoted && segment[expression.end] === 1 ? 1 : 0);
        let zeros = 0;
        while (zeros < 20 && segment[after + zeros] === 0) zeros++;
        if (zeros < 8 || zeros > 16) continue;
        const role = readText(view, segment, after + zeros);
        if (!role || !/^[A-Za-z][A-Za-z0-9 _-]*$/.test(role.text)) continue;
        const blank = readText(view, segment, role.end);
        const unit = blank && readText(view, segment, blank.end);
        const name = unit && readText(view, segment, unit.end);
        if (!name || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name.text) || name.end + 8 > segment.length) continue;
        found.push({ at: i, expression: expression.text, role: role.text, unit: unit.text, name: name.text });
        i = name.end + 7;
    }
    return found;
}

// A parameter follows the feature that owns it. A sketch's dimensions,
// patterns and text can be written after later features (they were added
// afterwards), so they go to the last sketch before them; every other
// parameter goes to the last feature before it.
function attachParameters(timeline, parameters) {
    const inFileOrder = [...timeline].sort((a, b) => a.at - b.at);
    for (const parameter of parameters) {
        const sketchy = /Dimension|^[RC]-Pattern\d|^Text\d/.test(parameter.role);
        let owner = null;
        for (const feature of inFileOrder) {
            if (feature.at > parameter.at) break;
            if (feature.sketch === sketchy) owner = feature;
        }
        if (owner) owner.parameters.push(parameter);
    }
}

// ---------- names ----------

function findAscii(bytes, text, from = 0) {
    const first = text.charCodeAt(0);
    for (let i = bytes.indexOf(first, from); i >= 0; i = bytes.indexOf(first, i + 1)) {
        let k = 1;
        while (k < text.length && bytes[i + k] === text.charCodeAt(k)) k++;
        if (k === text.length) return i;
    }
    return -1;
}

function surfaceArea(triangles) {
    let area = 0;
    for (let i = 0; i < triangles.length; i += 9) {
        const ux = triangles[i + 3] - triangles[i], uy = triangles[i + 4] - triangles[i + 1], uz = triangles[i + 5] - triangles[i + 2];
        const vx = triangles[i + 6] - triangles[i], vy = triangles[i + 7] - triangles[i + 1], vz = triangles[i + 8] - triangles[i + 2];
        area += Math.hypot(uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx) / 2;
    }
    return area;
}

// A list of ids: a u32 count, then a flag byte (1) and a u64 id each.
function readIdList(segment, view, at) {
    const count = view.getUint32(at, true);
    if (count > 10000 || at + 4 + count * 11 > segment.length) return null;
    const ids = [];
    for (let k = 0; k < count; k++) {
        if (segment[at + 4 + k * 11] !== 1) return null;
        ids.push(view.getUint32(at + 5 + k * 11, true));
    }
    return ids;
}

// Each wanted body's number and surface area. A body's record is a class
// tag (u32 3 and three digits) with its id, then, within a little way, its
// string id ("0_" and the id), its area, and a GUID; the u32 16 bytes past
// the GUID is the number Fusion names the body by ("Body3"). Fusion counts
// per component and keeps a body's number when it moves to another one.
function readBodies(segment, ids) {
    const view = new DataView(segment.buffer, segment.byteOffset, segment.byteLength);
    const wanted = new Set(ids);
    const found = new Map();
    for (let i = 120; i + 40 < segment.length && found.size < wanted.size; i++) {
        const length = segment[i];
        if (length < 3 || length > 20 || segment[i + 1] || segment[i + 2] || segment[i + 3]) continue;
        if (segment[i + 4] !== 0x30 || segment[i + 5] || segment[i + 6] !== 0x5f || segment[i + 7]) continue;
        let id = 0;
        for (let k = 2; k < length; k++) {
            const digit = segment[i + 4 + k * 2] - 0x30;
            if (digit < 0 || digit > 9 || segment[i + 5 + k * 2]) { id = -1; break; }
            id = id * 10 + digit;
        }
        if (!wanted.has(id) || found.has(id)) continue;
        let tag = i;
        while (tag > i - 120 && !(isTag(segment, tag) && view.getUint32(tag + 7, true) === id)) tag--;
        if (tag <= i - 120) continue;
        const end = i + 4 + length * 2;
        let number = null;
        for (let q = end + 12; q + 4 + 72 + 20 < Math.min(segment.length, i + 600); q++) {
            if (view.getUint32(q, true) !== 36 || !readString(view, q)?.text.match(/^[0-9a-f-]{36}$/i)) continue;
            const value = view.getUint32(q + 4 + 72 + 16, true);
            if (value >= 1 && value <= 100000) number = value;
            break;
        }
        // The area is followed by a zero and the body's centre of mass, then
        // (from 48 bytes on) its moments of volume about the component's
        // origin, as Fusion's Properties work them out, in cm^5: Ixx, Iyy
        // and Izz, then the products of inertia for xy, xz and yz (with
        // their usual minus sign). Its volume comes 172 bytes after it.
        const at = end + 4;
        const area = view.getFloat64(at, true);
        const centre = [16, 24, 32].map((k) => view.getFloat64(at + k, true));
        const volume = at + 180 <= segment.length ? view.getFloat64(at + 172, true) : NaN;
        const record = { number, area, centre: centre.every(Number.isFinite) ? centre : null };
        if (Number.isFinite(volume) && volume > 0 && volume < 1e9 && area > 0) {
            record.volume = volume;
            const [ixx, iyy, izz, pxy, pxz, pyz] = [48, 56, 64, 72, 80, 88].map((k) => view.getFloat64(at + k, true));
            const c = record.centre;
            if (c && [ixx, iyy, izz, pxy, pxz, pyz].every(Number.isFinite) && ixx >= 0 && iyy >= 0 && izz >= 0) {
                // About the centre of mass (parallel axes), still volume only.
                record.inertia = {
                    xx: ixx - volume * (c[1] * c[1] + c[2] * c[2]),
                    yy: iyy - volume * (c[0] * c[0] + c[2] * c[2]),
                    zz: izz - volume * (c[0] * c[0] + c[1] * c[1]),
                    xy: -pxy - volume * c[0] * c[1],
                    xz: -pxz - volume * c[0] * c[2],
                    yz: -pyz - volume * c[1] * c[2],
                };
            }
        }
        found.set(id, record);
    }
    return found;
}

// The bodies with the given ids, in that order, numbered by the file or,
// failing that, by their place in the list.
function bodyRecords(segment, ids, found = readBodies(segment, ids)) {
    return ids.map((id, k) => found.has(id) && { ...found.get(id), number: found.get(id).number ?? k + 1 }).filter(Boolean);
}

// The design's bodies in creation order, each with its surface area. The
// display meshes hold only the bodies still shown, so the area is what ties
// a drawn body back to its entry. The list follows the second "BodiesRoot".
function readBodyRecords(segment) {
    const view = new DataView(segment.buffer, segment.byteOffset, segment.byteLength);
    let at = findAscii(segment, 'BodiesRoot');
    at = at >= 0 ? findAscii(segment, 'BodiesRoot', at + 1) : -1;
    const ids = at < 0 ? null : readIdList(segment, view, at + 10);
    return ids ? bodyRecords(segment, ids) : [];
}

// A closed mesh's centre of mass, or null when it encloses no volume.
function centreOfMass(triangles) {
    let volume = 0;
    const sum = [0, 0, 0];
    for (let i = 0; i < triangles.length; i += 9) {
        const [ax, ay, az, bx, by, bz, cx, cy, cz] = triangles.subarray(i, i + 9);
        const v = (ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx) + az * (bx * cy - by * cx)) / 6;
        volume += v;
        sum[0] += v * (ax + bx + cx) / 4;
        sum[1] += v * (ay + by + cy) / 4;
        sum[2] += v * (az + bz + cz) / 4;
    }
    return Math.abs(volume) > 1e-9 ? sum.map((value) => value / volume) : null;
}

// Names the drawn bodies, and returns the names of the ones not drawn: those
// were hidden when the design was saved. A drawn body is its record when
// their areas agree and, among those, when their centres of mass do, so
// identical bodies side by side keep their own names. A record's centre is
// in its component's coordinates; `matrix` places it where the body is drawn.
function nameBodies(components, records, matrix = null) {
    const unused = records.map((record) => {
        const c = record.centre;
        if (!c || !matrix) return record;
        const m = matrix;
        return { ...record, centre: [0, 1, 2].map((a) => m[a] * c[0] + m[a + 4] * c[1] + m[a + 8] * c[2] + m[a + 12]) };
    });
    for (const body of components.flatMap((component) => component.bodies)) {
        const area = surfaceArea(body.triangles);
        const centre = centreOfMass(body.triangles);
        const score = (record) => {
            const off = Math.abs(record.area - area) / Math.max(record.area, 1e-6);
            if (off > 0.01) return Infinity;
            return centre && record.centre ? Math.hypot(...centre.map((v, a) => v - record.centre[a])) : off;
        };
        let match = -1;
        unused.forEach((record, k) => { if (score(record) < (match < 0 ? Infinity : score(unused[match]))) match = k; });
        if (match < 0) continue;
        body.name = `Body${unused[match].number}`;
        // Fusion's own surface area, exact where the mesh's is near, and
        // its own volume, centre of mass and moments.
        body.area = unused[match].area;
        if (unused[match].volume) body.volume = unused[match].volume;
        if (unused[match].centre) body.centreOfMass = unused[match].centre;
        if (unused[match].inertia && !matrix) body.inertia = unused[match].inertia;
        unused.splice(match, 1);
    }
    // A record with no surface at all is a body some later feature used up
    // (joined into another, say): Fusion lists it nowhere, so neither does
    // the preview. The rest were hidden when the design was saved.
    return unused.filter((record) => record.area > 0).map((record) => `Body${record.number}`);
}

// The root component's name: the first string after "arrangementsContainer"
// that isn't a material, a geometry file or an id.
function readRootName(segment) {
    const view = new DataView(segment.buffer, segment.byteOffset, segment.byteLength);
    const marker = findLabels(segment.subarray(0, Math.min(segment.length, 65536)), new Set(['arrangementsContainer']))[0];
    if (!marker) return null;
    for (let i = marker.end; i + 4 < Math.min(segment.length, marker.end + 4000); i++) {
        const length = view.getUint32(i, true);
        if (!length || length > 80 || i + 4 + length * 2 > segment.length) continue;
        const text = utf16.decode(segment.subarray(i + 4, i + 4 + length * 2));
        if (/[^\p{L}\p{N}\p{P}\p{Zs}\p{S}]/u.test(text)) continue;
        if (/^(PrismMaterial|BREP\.|ProteinAsset)|^[0-9a-f-]{36}$/i.test(text)) { i += 3 + length * 2; continue; }
        return text;
    }
    return null;
}

// The design's up axis, 'y' or 'z', as set by Fusion's modelling orientation.
// The named views are written as TOP, FRONT, RIGHT, each label followed by the
// next view's camera, whose up vector sits 151 bytes after the label.
function readUpAxis(segment) {
    const needle = new Uint8Array(14);
    needle[0] = 5;
    [...'FRONT'].forEach((letter, k) => { needle[4 + k * 2] = letter.charCodeAt(0); });
    for (let i = segment.indexOf(5); i >= 0 && i + 14 + 175 <= segment.length; i = segment.indexOf(5, i + 1)) {
        let k = 1;
        while (k < 14 && segment[i + k] === needle[k]) k++;
        if (k < 14) continue;
        const view = new DataView(segment.buffer, segment.byteOffset + i + 14 + 151, 24);
        const [x, y, z] = [0, 8, 16].map((at) => view.getFloat64(at, true));
        if (Math.abs(y) > 0.99 && Math.abs(x) < 0.01 && Math.abs(z) < 0.01) return 'y';
        if (Math.abs(z) > 0.99 && Math.abs(x) < 0.01 && Math.abs(y) < 0.01) return 'z';
    }
    return null;
}

// Sketches are named in the timeline. Their creation order is the order the
// scene draws them in, so the names fit only when the counts agree.
// Construction features (a plane, say) sit outside the chain as sketches do,
// so when the counts don't agree, only the ones named like sketches count.
function nameSketches(components, timeline) {
    const sketches = components.flatMap((component) => component.sketches);
    let names = timeline.filter((feature) => feature.sketch).sort((a, b) => a.target - b.target);
    if (names.length !== sketches.length) names = names.filter((feature) => SKETCH.test(feature.name.replace(/\d+$/, '')));
    if (names.length !== sketches.length) return;
    sketches.forEach((sketch, k) => { sketch.name = names[k].name; });
}

// ---------- components ----------

// True when a class tag (u32 3 and three ASCII digits) starts at `at`.
// Any tag when `digits` is left out.
function isTag(segment, at, digits) {
    if (segment[at] !== 3 || segment[at + 1] || segment[at + 2] || segment[at + 3]) return false;
    if (!digits) return [4, 5, 6].every((k) => segment[at + k] >= 0x30 && segment[at + k] <= 0x39);
    return segment[at + 4] === digits.charCodeAt(0) && segment[at + 5] === digits.charCodeAt(1) && segment[at + 6] === digits.charCodeAt(2);
}

// Where `text` is written in UTF-16 between `from` and `to`, or -1.
function findUtf16(bytes, text, from, to) {
    const end = Math.min(bytes.length, to) - text.length * 2;
    for (let at = from; at <= end; at++) {
        let k = 0;
        while (k < text.length && bytes[at + k * 2] === text.charCodeAt(k) && bytes[at + k * 2 + 1] === 0) k++;
        if (k === text.length) return at;
    }
    return -1;
}

// The design's components and their occurrences. "ComponentsRoot" lists the
// component ids in creation order (the root first), so an unrenamed one is
// "Component" and its place in that list. A component's record (tag 457) has
// its id 7 bytes in and, when renamed, its name 612 bytes in; the section
// of the segment from there to the next one holds its timeline. An
// occurrence's record (tag 478) has its own id 7 bytes in, its component's
// 25 bytes in, then its placement as row-major doubles. Soon after a
// component's record, a record tagged 471 lists its bodies (count 30 bytes in).
function readComponents(segment) {
    const view = new DataView(segment.buffer, segment.byteOffset, segment.byteLength);
    let at = findAscii(segment, 'ComponentsRoot');
    at = at >= 0 ? findAscii(segment, 'ComponentsRoot', at + 1) : -1;
    if (at < 0) return null;
    at += 14;
    const count = view.getUint32(at, true);
    if (!count || count > 10000) return null;
    const order = Array.from({ length: count }, (_, k) => view.getUint32(at + 5 + k * 11, true));
    const components = new Map(order.map((id, k) => [id, { id, name: k ? `Component${k}` : null, section: -1, bodies: null, sketches: null }]));
    const occurrences = new Map();
    // Newer files number their record classes differently; there, the
    // component's class is the one whose records start with the ids the
    // list above gives.
    let known = false;
    for (let i = 0; i + 700 < segment.length && !known; i++) known = isTag(segment, i, '457') && components.has(view.getUint32(i + 7, true));
    const componentTag = known ? '457' : (() => {
        const counts = new Map();
        for (let i = 0; i + 700 < segment.length; i++) {
            if (!isTag(segment, i) || !components.has(view.getUint32(i + 7, true))) continue;
            const digits = String.fromCharCode(segment[i + 4], segment[i + 5], segment[i + 6]);
            const named = readString(view, i + 612);
            const entry = counts.get(digits) || { ids: new Set(), named: 0 };
            entry.ids.add(view.getUint32(i + 7, true));
            if (named?.text) entry.named++;
            counts.set(digits, entry);
        }
        let best = null;
        for (const [digits, entry] of counts) {
            if (!best || entry.ids.size > best[1].ids.size || (entry.ids.size === best[1].ids.size && entry.named > best[1].named)) best = [digits, entry];
        }
        return best ? best[0] : '457';
    })();
    for (let i = 0; i + 700 < segment.length; i++) {
        if (isTag(segment, i, componentTag)) {
            const component = components.get(view.getUint32(i + 7, true));
            if (!component || component.section >= 0) continue;
            component.section = i;
            // Each component keeps its exact shapes (and their history) in a
            // B-rep file of its own, which its record names.
            const from = findUtf16(segment, 'BREP.', i, i + 2400);
            const brep = from >= 0 ? utf16.decode(segment.subarray(from, from + 92)).match(/^BREP\.[0-9a-f-]{36}\.smbh?/) : null;
            if (brep) component.brep = brep[0];
            const name = readString(view, i + 612);
            if (name && name.text && /^[\p{L}\p{N}\p{P}\p{Zs}\p{S}]+$/u.test(name.text) && !/^\d{4}-\d\d-\d\d/.test(name.text)) component.name = name.text;
        } else if (isTag(segment, i, '478')) {
            const id = view.getUint32(i + 7, true);
            const component = view.getUint32(i + 25, true);
            if (!components.has(component) || occurrences.has(id)) continue;
            const offsets = [];
            for (let k = i + 100; k + 128 < Math.min(segment.length, i + 1200); k++) {
                const m = Array.from({ length: 16 }, (_, j) => view.getFloat64(k + j * 8, true));
                if (m[12] || m[13] || m[14] || m[15] !== 1) continue;
                if ([0, 4, 8].some((r) => Math.abs(Math.hypot(m[r], m[r + 1], m[r + 2]) - 1) > 1e-6)) continue;
                offsets.push([m[3], m[7], m[11]]);
                k += 127;
            }
            occurrences.set(id, { component, offsets });
        }
    }
    // A component whose record doesn't name its B-rep file (one brought in
    // from another design) has it named further on: the first such file
    // with history after its record that no other component has.
    const claimed = new Set([...components.values()].map((c) => c.brep).filter(Boolean));
    for (const component of components.values()) {
        if (component.brep || component.section < 0) continue;
        for (let from = component.section; ;) {
            const at = findUtf16(segment, 'BREP.', from, segment.length);
            if (at < 0) break;
            // Only a file with history is worth taking.
            const name = utf16.decode(segment.subarray(at, at + 92)).match(/^BREP\.[0-9a-f-]{36}\.smbh/)?.[0];
            if (name && !claimed.has(name)) {
                component.brep = name;
                claimed.add(name);
                break;
            }
            from = at + 10;
        }
    }
    for (const component of components.values()) {
        // Only the older numbering says which records list a component's
        // bodies and sketches.
        if (component.section < 0 || !known) continue;
        for (let i = component.section; i + 40 < Math.min(segment.length, component.section + 2000); i++) {
            if (!isTag(segment, i, '471') || !view.getUint32(i + 7, true)) continue;
            component.bodies = readIdList(segment, view, i + 30);
            break;
        }
        // And one tagged 393 lists its sketches (count 78 bytes in).
        for (let i = component.section; i + 90 < Math.min(segment.length, component.section + 4000); i++) {
            if (!isTag(segment, i, '393')) continue;
            component.sketches = readIdList(segment, view, i + 78);
            break;
        }
    }
    const rootAt = findAscii(segment, 'rootInstance');
    return { components, occurrences, root: rootAt >= 12 ? view.getUint32(rootAt - 12, true) : null, rootComponent: order[0] };
}

// Regroups the drawn content by the design's components: the root first
// (whatever its occurrence or none placed), then one entry per occurrence,
// named after its component. The scene numbers some occurrences differently
// from the design, so those are matched by where they are placed.
function nameComponents(drawn, design) {
    const root = { bodies: [], sketches: [], planes: [], name: null, component: design.components.values().next().value, matrix: null };
    const others = new Map();
    for (const group of drawn) {
        if (group.instance === null || group.instance === design.root || (group.componentId !== undefined && group.componentId === design.rootComponent)) {
            root.bodies.push(...group.bodies);
            root.sketches.push(...group.sketches);
            root.planes.push(...group.planes);
            continue;
        }
        let occurrence = design.occurrences.get(group.instance);
        if (!occurrence) {
            const near = (t) => t.every((v, a) => Math.abs(v - group.offset[a]) < 1e-3);
            occurrence = [...design.occurrences.values()].find((o) => o.offsets.some(near));
        }
        // The scene names the component itself where the design's own
        // occurrence records don't say.
        const component = (occurrence ? design.components.get(occurrence.component) : null)
            || (group.componentId !== undefined ? design.components.get(group.componentId) : null) || null;
        let entry = others.get(group.instance);
        if (!entry) {
            entry = { bodies: [], sketches: [], planes: [], name: component?.name || null, component, matrix: group.matrix || null,
                instance: group.instance, parentInstance: group.parentInstance ?? null };
            others.set(group.instance, entry);
        }
        entry.bodies.push(...group.bodies);
        entry.sketches.push(...group.sketches);
        entry.planes.push(...group.planes);
    }
    // Each occurrence inside another goes after it, and says which it is in
    // (by place in the list); the root's own hold none.
    const list = [...others.values()];
    const ordered = [];
    const visit = (entry, depth) => {
        if (ordered.includes(entry) || depth > 32) return;
        const parent = list.find((other) => other !== entry && other.instance === entry.parentInstance);
        if (parent) visit(parent, depth + 1);
        ordered.push(entry);
    };
    list.forEach((entry) => visit(entry, 0));
    const all = [root, ...ordered];
    for (const entry of ordered) {
        const parent = ordered.find((other) => other !== entry && other.instance === entry.parentInstance);
        entry.parent = parent ? all.indexOf(parent) : null;
    }
    return all;
}

// Names each component's sketches from its own list of sketch ids. A sketch
// feature's target is an id allocated just after its sketch's, so a listed
// sketch is named by the feature with the next target up. Only when the
// list and the drawn sketches agree in number.
function nameComponentSketches(components, features) {
    const sketches = features.filter((f) => f.sketch && SKETCH.test(f.name.replace(/\d+$/, '')))
        .sort((a, b) => a.target - b.target);
    for (const component of components) {
        const ids = component.component?.sketches;
        if (!ids || ids.length !== component.sketches.length) continue;
        const names = ids.map((id) => sketches.find((f) => f.target > id));
        if (names.some((f) => !f || f.target - ids[names.indexOf(f)] > 64)) continue;
        component.sketches.forEach((sketch, k) => { sketch.name = names[k].name; });
    }
}

// A sketch feature's name, in the languages Fusion ships in.
const SKETCH = /sketch|schizzo|skizze|esquisse|croquis|boceto|esbo|szkic/i;

// ---------- the design ----------

function entryEnding(entries, suffix) {
    for (const [name, entry] of entries) if (name.endsWith(suffix)) return entry;
    return null;
}

// ---------- appearances ----------

// Each appearance asset (a small zip in ProteinAssets.BlobParts) lists its
// records in AssetData/InstanceProperties.bin: a schema name, then the
// appearance id (with "_Post2015" on the current Prism record), and soon
// after, its colour as four doubles: red, green, blue (sRGB, 0 to 1) and an
// alpha of 1. The physical material's own appearance, used for anything
// without one, follows a "…_physmat_aspects:" name.
const latin1 = new TextDecoder('latin1');

function colourAfter(view, from) {
    for (let k = from; k + 32 <= Math.min(view.byteLength, from + 800); k++) {
        if (view.getFloat64(k + 24, true) !== 1) continue;
        const rgb = [0, 8, 16].map((o) => view.getFloat64(k + o, true));
        if (rgb.every((v) => v === 0 || (v >= 1e-4 && v <= 1)) && rgb.some((v) => v > 0)) return rgb;
    }
    return null;
}

function readAppearances(properties, into) {
    const view = new DataView(properties.buffer, properties.byteOffset, properties.byteLength);
    const text = latin1.decode(properties);
    for (const match of text.matchAll(/(Prism\w*|Generic)Schema[\s\S]{4}([0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12})(_Post2015)?/g)) {
        const prism = match[1] !== 'Generic';
        const known = into.colours.get(match[2]);
        if (known && (known.prism || !prism)) continue;
        const rgb = colourAfter(view, match.index + match[0].length);
        if (rgb) into.colours.set(match[2], { rgb, prism });
    }
    const material = text.indexOf('_physmat_aspects:');
    if (material >= 0 && !into.material) into.material = colourAfter(view, material);
    // Which library appearance each record is: the record's string after
    // its id ends in that appearance's own id ("…:Prism-256"), or is it
    // ("Generic"). The physical material names its appearance the same way.
    const after = (at) => {
        if (at + 4 > view.byteLength) return null;
        const length = view.getUint32(at, true);
        if (!length || length > 200 || at + 4 + length > view.byteLength) return null;
        const value = text.slice(at + 4, at + 4 + length);
        return /^[\w:.-]+$/.test(value) ? value : null;
    };
    for (const match of text.matchAll(/(Prism\w*|Generic)Schema[\s\S]{4}([0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12})(?:_Post2015)?/g)) {
        const id = after(match.index + match[0].length)?.split(':').pop();
        if (id && (match[1] !== 'Generic' || !into.looks.has(match[2]))) into.looks.set(match[2], id);
    }
    const look = text.match(/[\w-]+_physmat_aspects:([\w-]+)/);
    if (look && !into.materialLook) into.materialLook = look[1];
    // A physical material's record, and its density (kg/m\u00b3): the
    // first value Fusion's materials could have, in the structural record.
    for (const match of text.matchAll(/PhysMatSchema[\s\S]{4}([0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12})/g)) into.physical.add(match[1]);
    // Its class in Autodesk's material classification ("...Metal.Ferrous.
    // Carbon Steel"). The material's own name isn't kept, only its library
    // id (PrismMaterial-018 is Fusion's Steel).
    for (const match of text.matchAll(/Autodesk\.Material Classifications\.([\w .-]+)/g)) into.classes.add(match[1].trim());
    for (const match of text.matchAll(/Structural\w*Schema/g)) {
        for (let k = match.index + match[0].length; k + 8 <= Math.min(view.byteLength, match.index + 500); k++) {
            const value = view.getFloat64(k, true);
            if (value >= 100 && value <= 25000 && Math.abs(value * 100 - Math.round(value * 100)) < 1e-6) {
                into.densities.add(value);
                break;
            }
        }
    }
}

// Each library appearance's name, from the asset's
// AssetData/DefinitionIteratorProperties.bin: a schema name and a zero byte,
// the asset's id twice (u32 length, then ASCII), a count of categories and
// each one, then the name ("Steel - satin").
function readAssetNames(definitions, into) {
    const view = new DataView(definitions.buffer, definitions.byteOffset, definitions.byteLength);
    const text = latin1.decode(definitions);
    const ascii = (at) => {
        if (at + 4 > view.byteLength) return null;
        const length = view.getUint32(at, true);
        if (!length || length > 200 || at + 4 + length > view.byteLength) return null;
        const value = text.slice(at + 4, at + 4 + length);
        return /^[\x20-\x7e]+$/.test(value) ? { value, end: at + 4 + length } : null;
    };
    for (const match of text.matchAll(/(Prism\w*|Generic)Schema\0/g)) {
        const id = ascii(match.index + match[0].length);
        const again = id && ascii(id.end);
        if (!again || again.value !== id.value) continue;
        const count = view.getUint32(again.end, true);
        if (count > 10) continue;
        let at = again.end + 4;
        for (let k = 0; k < count && at; k++) at = ascii(at)?.end;
        const name = at && ascii(at);
        if (name && !into.lookNames.has(id.value)) into.lookNames.set(id.value, name.value);
    }
}

// Gives each body a colour, or one per vertex when its faces differ.
function paintBodies(components, appearances) {
    const colourOf = (id) => (id && appearances.colours.get(id)?.rgb) || null;
    const nameOf = (id) => (id && appearances.lookNames.get(appearances.looks.get(id))) || null;
    for (const body of components.flatMap((component) => component.bodies)) {
        body.appearanceName = nameOf(body.appearance) || appearances.lookNames.get(appearances.materialLook) || null;
        const fallback = colourOf(body.appearance) || appearances.material;
        const perFace = body.faceAppearances.map((id) => colourOf(id) || fallback);
        const same = perFace.every((rgb) => rgb === perFace[0]);
        if (same) {
            body.color = perFace[0] || null;
        } else {
            body.colors = new Float32Array(body.triangles.length);
            perFace.forEach((rgb, k) => {
                const from = body.faceStarts[k] * 9;
                const to = k + 1 < perFace.length ? body.faceStarts[k + 1] * 9 : body.colors.length;
                for (let v = from; v < to; v += 3) body.colors.set(rgb || [0.63, 0.63, 0.63], v);
            });
        }
        delete body.faceAppearances;
        delete body.appearance;
    }
}

// Draws the bodies that were hidden when the design was saved (so have no
// display mesh) from their exact geometry, the B-rep in Breps.BlobParts,
// whose bodies come in the order of the design's body list. A drawn body
// must have the surface area Fusion recorded for it, within 3%, so a body
// drawn badly is left listed as before. They start switched off, as Fusion
// would show them.
// The bodies' exact geometry, or null. Skipped for a very big file, which
// would hold the preview up.
async function readBreps(entries, zstd) {
    const entry = [...entries.entries()].find(([name]) => /Breps\.BlobParts\/[^/]+\.smbh$/.test(name))?.[1];
    if (!entry || entry.size > 6 * 1048576) return null;
    try {
        const bytes = await unzipEntry(entry, zstd);
        // In a worker where the browser has them, so the page doesn't
        // stall while the faces are worked out (a second on a big design).
        if (typeof Worker !== 'undefined') {
            try {
                return await new Promise((resolve, reject) => {
                    const worker = new Worker(new URL('./fusion_brep_worker.js', import.meta.url), { type: 'module' });
                    worker.onmessage = ({ data }) => { worker.terminate(); if (data.error) reject(new Error(data.error)); else resolve(data.bodies); };
                    worker.onerror = (event) => { worker.terminate(); event.preventDefault?.(); reject(new Error('worker failed')); };
                    const copy = bytes.slice();
                    worker.postMessage(copy.buffer, [copy.buffer]);
                });
            } catch {
                // A browser that can't start one reads them here.
            }
        }
        return readBrepBodies(bytes);
    } catch {
        return null;
    }
}

// Each drawn face's exact surface (a cylinder's radius and axis, a plane,
// ...) for measuring, matched to the B-rep's faces by where they are and
// how big: the display mesh keeps its faces in another order.
function describeFaces(component, records, breps) {
    const faces = (triangles, starts) => Array.from(starts, (from, k) => {
        const to = k + 1 < starts.length ? starts[k + 1] : triangles.length / 9;
        let area = 0;
        const centre = [0, 0, 0];
        for (let t = from; t < to; t++) {
            const i = t * 9;
            const a = surfaceArea(triangles.subarray(i, i + 9));
            area += a;
            for (let c = 0; c < 3; c++) centre[c] += (a * (triangles[i + c] + triangles[i + 3 + c] + triangles[i + 6 + c])) / 3;
        }
        return { area, centre: centre.map((v) => v / (area || 1)) };
    });
    for (const body of component.bodies) {
        const at = records.findIndex((record) => `Body${record.number}` === body.name);
        const brep = at >= 0 ? breps[at] : null;
        if (!brep || !brep.surfaces || !body.faceStarts) continue;
        if (body.fromBrep) { body.faceSurfaces = brep.surfaces; continue; }
        const drawn = faces(body.triangles, body.faceStarts);
        const exact = faces(brep.triangles, brep.faceStarts).map((face, k) => ({ ...face, surface: brep.surfaces[k] }));
        const taken = new Set();
        body.faceSurfaces = drawn.map((face) => {
            let best = -1;
            let bestDistance = Infinity;
            exact.forEach((candidate, k) => {
                if (taken.has(k) || !candidate.surface) return;
                if (Math.abs(candidate.area - face.area) > Math.max(face.area * 0.05, 1e-4)) return;
                const distance = Math.hypot(...candidate.centre.map((v, c) => v - face.centre[c]));
                if (distance < bestDistance) { bestDistance = distance; best = k; }
            });
            if (best < 0 || bestDistance > 0.05) return null;
            taken.add(best);
            return exact[best].surface;
        });
    }
}

// The design's bodies at each step, from the modelling kernel's own undo
// A B-rep's history, read in a worker where the browser has them (a big
// one takes seconds, and each state a while): its states, and a function
// giving one state's bodies, as a promise.
let historyWorker = null;
let historyAsks = 0;
const historyWaiting = new Map();
async function openHistory(bytes) {
    if (typeof Worker !== 'undefined') {
        try {
            if (!historyWorker) {
                historyWorker = new Worker(new URL('./fusion_history_worker.js', import.meta.url), { type: 'module' });
                historyWorker.onmessage = ({ data }) => {
                    const waiting = historyWaiting.get(data.id);
                    historyWaiting.delete(data.id);
                    if (!waiting) return;
                    if (data.error) waiting.reject(new Error(data.error)); else waiting.resolve(data);
                };
                historyWorker.onerror = (event) => {
                    event.preventDefault?.();
                    for (const waiting of historyWaiting.values()) waiting.reject(new Error('the history reader stopped'));
                    historyWaiting.clear();
                    historyWorker = null;
                };
            }
            const worker = historyWorker;
            const ask = (message, transfer = []) => new Promise((resolve, reject) => {
                const id = ++historyAsks;
                historyWaiting.set(id, { resolve, reject });
                worker.postMessage({ ...message, id }, transfer);
            });
            const key = `h${historyAsks + 1}`;
            const copy = bytes.slice();
            const { states } = await ask({ kind: 'load', key, bytes: copy.buffer }, [copy.buffer]);
            if (!states) return null;
            // One state is worked on at a time; asked for others meanwhile
            // (the timeline being dragged), only the newest waits its turn.
            const cache = new Map();
            let busy = false;
            let next = null;
            const run = (number, settle) => {
                busy = true;
                ask({ kind: 'state', key, number }).then(
                    (reply) => { cache.set(number, reply.bodies); settle.resolve(reply.bodies); },
                    (error) => settle.reject(error),
                ).finally(() => {
                    busy = false;
                    if (next) {
                        const [n, waiting] = next;
                        next = null;
                        if (cache.has(n)) waiting.resolve(cache.get(n)); else run(n, waiting);
                    }
                });
            };
            const state = (number) => {
                if (cache.has(number)) return Promise.resolve(cache.get(number));
                return new Promise((resolve, reject) => {
                    if (!busy) { run(number, { resolve, reject }); return; }
                    next?.[1].reject(new Error('superseded'));
                    next = [number, { resolve, reject }];
                });
            };
            return { states, state };
        } catch {
            // A browser that can't start one reads it here.
        }
    }
    const at = readBrepHistory(bytes);
    return at ? { states: at.states, state: async (number) => at(number) } : null;
}

// The biggest B-rep this reads its history from, unpacked.
const HISTORY_LIMIT = 96 * 1048576;

// history kept with the B-rep: a function of a timeline feature's state
// number giving that step's bodies, named and coloured as the finished
// model's are, or null for a file without the history.
// The appearance a design's material record uses: the first appearance id
// after the record's own (lower-case) id.
const lookCache = new WeakMap();
function lookOf(bulk, id) {
    if (!lookCache.has(bulk)) lookCache.set(bulk, new Map());
    const cache = lookCache.get(bulk);
    if (!cache.has(id)) {
        const at = findUtf16(bulk, id, 0, bulk.length);
        let found = null;
        if (at >= 0) {
            const text = new TextDecoder('utf-16le').decode(bulk.subarray(at - (at % 2 ? 1 : 0), Math.min(bulk.length, at + 480) & ~1));
            found = text.slice(36).match(/[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}/)?.[0] || null;
        }
        cache.set(id, found);
    }
    return cache.get(id);
}

async function readHistoryOf(entries, zstd, component, records, entry = null, faceColour = () => null) {
    entry ||= [...entries.entries()].find(([name]) => /Breps\.BlobParts\/[^/]+\.smbh$/.test(name))?.[1];
    if (!entry || entry.size > HISTORY_LIMIT) return null;
    const at = await openHistory(await unzipEntry(entry, zstd));
    if (!at) return null;
    const byName = new Map(component.bodies.map((body) => [body.name, body]));
    // A component's B-rep is in its own coordinates; its occurrence places
    // it, as the drawn bodies are, and a linked design's root sits where the
    // design that links it puts it.
    const m = records ? (component.reference ? component.matrix : null) : component.matrix;
    const placed = (brep) => {
        if (!m) return brep;
        const triangles = place(Float32Array.from(brep.triangles), m);
        const normals = brep.normals ? rotate(Float32Array.from(brep.normals), m) : brep.normals;
        const edges = brep.edges ? place(Float32Array.from(brep.edges), m) : brep.edges;
        return { ...brep, triangles, normals, edges };
    };
    // Which of a component's finished bodies are drawn: a body the scene
    // doesn't show was hidden when the file was saved.
    // (Matched by size and place, nearest first: the B-rep's own mesh of a
    // swept or blended face can stray a little from Fusion's.)
    let shown = null;
    const last = at.states[at.states.length - 1];
    const finals = new Map();
    for (const brep of await at.state(last)) if (brep && brep.finished >= 0 && brep.triangles.length) finals.set(brep.finished, brep);
    if (!records) {
        const drawn = component.bodies.map((body) => boxOf(body.triangles));
        shown = new Map([...finals.keys()].map((k) => [k, null]));
        const pairs = [];
        for (const [k, brep] of finals) {
            const box = boxOf(placed(brep).triangles);
            const size = Math.hypot(box[3] - box[0], box[4] - box[1], box[5] - box[2]);
            drawn.forEach((d, j) => {
                if (!d) return;
                const off = Math.max(...d.map((v, a) => Math.abs(v - box[a])));
                if (off < Math.max(0.05, size * 0.15)) pairs.push([off, k, j]);
            });
        }
        const taken = new Set();
        for (const [, k, j] of pairs.sort((a, b) => a[0] - b[0])) {
            if (shown.get(k) || taken.has(j)) continue;
            shown.set(k, component.bodies[j]);
            taken.add(j);
        }
    }
    const painted = component.bodies.filter((body) => !body.hidden && colorOf(body)).map((body) => ({ body, box: boxOf(body.triangles) })).filter(({ box }) => box);
    const overlapping = (triangles) => {
        const box = boxOf(triangles);
        if (!box) return null;
        let best = null;
        let most = 0;
        for (const { body, box: other } of painted) {
            let shared = 1;
            for (let a = 0; a < 3; a++) shared *= Math.max(0, Math.min(box[a + 3], other[a + 3]) - Math.max(box[a], other[a]));
            // As a share of both boxes, so a big body around a small one
            // doesn't win for being big.
            const size = (b) => (b[3] - b[0]) * (b[4] - b[1]) * (b[5] - b[2]);
            const share = shared / (size(box) + size(other) - shared || 1);
            if (share > most) { most = share; best = body; }
        }
        return best;
    };
    // Colour where the finished model has its shown bodies: a cell grid of
    // their faces' colours, so a face that ends up part of one (a pad that
    // becomes the track) is painted as that part is.
    let grid = null;
    const paintFromFinished = (brep, triangles) => {
        if (!painted.length || !brep.faceStarts?.length) return null;
        if (!grid) {
            const all = boxOf(Float32Array.from(painted.flatMap(({ box }) => [box[0], box[1], box[2], box[3], box[4], box[5]])));
            const size = Math.max(all[3] - all[0], all[4] - all[1], all[5] - all[2]) / 160 || 1;
            grid = { size, cells: new Map() };
            for (const { body } of painted) {
                const one = colorOf(body);
                const q = body.triangles;
                for (let k = 0; k < q.length; k += 9) {
                    const key = [0, 1, 2].map((a) => Math.floor((q[k + a] + q[k + 3 + a] + q[k + 6 + a]) / 3 / size)).join(',');
                    if (grid.cells.has(key)) continue;
                    grid.cells.set(key, body.colors ? [body.colors[k], body.colors[k + 1], body.colors[k + 2]] : one);
                }
            }
        }
        const near = (p) => {
            const c = p.map((v) => Math.floor(v / grid.size));
            for (let r = 0; r <= 2; r++) {
                for (let x = -r; x <= r; x++) for (let y = -r; y <= r; y++) for (let z = -r; z <= r; z++) {
                    if (Math.max(Math.abs(x), Math.abs(y), Math.abs(z)) !== r) continue;
                    const hit = grid.cells.get(`${c[0] + x},${c[1] + y},${c[2] + z}`);
                    if (hit) return hit;
                }
            }
            return null;
        };
        const colors = new Float32Array(triangles.length);
        let any = false;
        const starts = [...brep.faceStarts, triangles.length / 9];
        for (let f = 0; f + 1 < starts.length; f++) {
            if (starts[f + 1] <= starts[f]) continue;
            // The face's middle triangle stands for it.
            const t = 9 * Math.floor((starts[f] + starts[f + 1]) / 2);
            const rgb = near([0, 1, 2].map((a) => (triangles[t + a] + triangles[t + 3 + a] + triangles[t + 6 + a]) / 3));
            if (rgb) any = true;
            for (let v = starts[f] * 9; v < starts[f + 1] * 9; v += 3) colors.set(rgb || [0.63, 0.63, 0.63], v);
        }
        return any ? colors : null;
    };
    const stateAt = async (number) => (await at.state(number)).flatMap((brep) => {
        if (!brep || !brep.triangles.length) return [];
        let finished;
        let name;
        if (records) {
            const record = brep.finished >= 0 ? records[brep.finished] : null;
            name = record ? `Body${record.number}` : 'Body';
            finished = byName.get(name);
        } else {
            finished = brep.finished >= 0 ? shown.get(brep.finished) : undefined;
            name = finished?.name || 'Body';
        }
        // A body just as it ends up is drawn from Fusion's own mesh of it.
        const final = finals.get(brep.finished);
        if (finished && final && sameMesh(final.triangles, brep.triangles)) {
            return [{ ...finished, hidden: false, fromBrep: false }];
        }
        const body = placed(brep);
        // A body the finished model no longer shows takes, face by face,
        // the colour of the finished model where the face lies, or else the
        // colour of the shown body whose place best matches its own.
        const look = finished && colorOf(finished) ? finished : overlapping(body.triangles);
        return [{
            name, triangles: body.triangles, normals: body.normals, faceStarts: brep.faceStarts,
            edges: body.edges, edgeStarts: brep.edgeStarts, faceSurfaces: brep.surfaces, fromBrep: true,
            // A finished body the scene doesn't draw was hidden.
            hidden: records ? Boolean(finished?.hidden) : finished === null,
            appearance: finished?.appearance ?? null, faceAppearances: Array.from(brep.faceStarts, () => null),
            // Painted as the body ends up: its faces may change, but Fusion
            // keeps the body's appearance as the timeline rolls back.
            color: look ? colorOf(look) : null,
            // Faces with an appearance of their own, painted with it.
            colors: facesPainted(brep, body.triangles, faceColour, look ? colorOf(look) : null)
                || (finished && colorOf(finished) ? null : paintFromFinished(brep, body.triangles)),
            opacity: look?.opacity,
            appearanceName: look?.appearanceName,
        }];
    });
    stateAt.states = at.states;
    return stateAt;
}

// Per-vertex colours where any face has an appearance of its own, else null.
function facesPainted(brep, triangles, faceColour, colour) {
    const own = (brep.faceMaterials || []).map((id) => faceColour(id));
    if (!own.some(Boolean)) return null;
    const colors = new Float32Array(triangles.length);
    const base = colour || [0.63, 0.63, 0.63];
    own.forEach((rgb, k) => {
        const from = brep.faceStarts[k] * 9;
        const to = k + 1 < own.length ? brep.faceStarts[k + 1] * 9 : colors.length;
        for (let v = from; v < to; v += 3) colors.set(rgb || base, v);
    });
    return colors;
}

// A body's one colour: its own, or the colour most of its faces have.
function colorOf(body) {
    if (body.color) return body.color;
    const colors = body.colors;
    if (!colors?.length) return null;
    const counts = new Map();
    let best = null;
    for (let k = 0; k < colors.length; k += 3) {
        const key = `${colors[k]},${colors[k + 1]},${colors[k + 2]}`;
        const n = (counts.get(key) || 0) + 1;
        counts.set(key, n);
        if (!best || n > counts.get(best)) best = key;
    }
    return best.split(',').map(Number);
}

function sameMesh(a, b) {
    if (a === b) return true;
    if (!a || !b || a.length !== b.length) return false;
    for (let k = 0; k < a.length; k++) if (a[k] !== b[k]) return false;
    return true;
}

// The box round some triangles: [x0, y0, z0, x1, y1, z1].
function boxOf(triangles) {
    if (!triangles?.length) return null;
    const box = [Infinity, Infinity, Infinity, -Infinity, -Infinity, -Infinity];
    for (let k = 0; k < triangles.length; k += 3) {
        for (let a = 0; a < 3; a++) {
            box[a] = Math.min(box[a], triangles[k + a]);
            box[a + 3] = Math.max(box[a + 3], triangles[k + a]);
        }
    }
    return box;
}

function drawHiddenBodies(component, records, breps) {
    const still = [];
    for (const name of component.hidden) {
        const at = records.findIndex((record) => `Body${record.number}` === name);
        const record = records[at];
        const brep = at >= 0 ? breps[at] : null;
        const area = brep ? surfaceArea(brep.triangles) : 0;
        if (!brep || !brep.triangles.length || Math.abs(area - record.area) > record.area * 0.03) {
            still.push(name);
            continue;
        }
        component.bodies.push({
            name, triangles: brep.triangles, normals: brep.normals, faceStarts: brep.faceStarts,
            edges: brep.edges, edgeStarts: brep.edgeStarts, area: record.area, hidden: true, fromBrep: true,
            volume: record.volume, centreOfMass: record.centre, inertia: record.inertia,
            faceSurfaces: brep.surfaces,
            // The design's material colour: the B-rep says nothing of looks.
            appearance: null, faceAppearances: Array.from(brep.faceStarts, () => null),
        });
    }
    component.hidden = still;
}

async function readDesign(bytes, zstd) {
    const entries = listZip(bytes);
    const world = entryEnding(entries, 'OGS/DefaultScene/world');
    const stream = entryEnding(entries, 'OGS/DefaultScene/stream_mesh_000');
    const packed = entryEnding(entries, 'OGS/DefaultScene/Fusion_mesh_000');
    const segment = entryEnding(entries, 'FusionDesignSegmentType1/BulkStream.dat');
    let exactFaces = null;
    let brepHistory = null;
    let componentHistories = null;
    let componentSections = null;
    let components = world && stream
        ? readScene(await unzipEntry(world, zstd), await unzipEntry(stream, zstd), packed ? await unzipEntry(packed, zstd) : null)
        : null;
    const bulk = segment ? await unzipEntry(segment, zstd) : null;
    // The colour of a face given its own appearance, by the material id its
    // B-rep tags it with; set once the appearances are read.
    const looks = { colour: () => null };
    const faceColour = (id) => (bulk && id ? looks.colour(lookOf(bulk, id)) : null);
    const features = bulk ? readTimeline(bulk) : [];
    const timeline = features.filter((feature) => !feature.copied);
    if (bulk) attachParameters(timeline, readParameters(bulk));
    const design = components && bulk ? readComponents(bulk) : null;
    if (components && design && components.some((c) => c.instance !== null && c.instance !== design.root)) {
        // Each component names its own bodies; copies of one share them.
        components = nameComponents(components, design);
        const found = readBodies(bulk, components.flatMap((component) => component.component?.bodies || []));
        for (const component of components) {
            const ids = component.component?.bodies;
            component.hidden = ids ? nameBodies([component], bodyRecords(bulk, ids, found), component.matrix) : [];
        }
        nameComponentSketches(components, features);
        // Each component's own history, from the B-rep file its record names.
        const histories = components.map((component) => (component.component?.brep ? entryEnding(entries, component.component.brep) : null));
        if (histories.some(Boolean)) {
            componentHistories = () => Promise.all(components.map((component, k) => (histories[k]
                ? readHistoryOf(entries, zstd, component, null, histories[k], faceColour).catch(() => null) : null)));
            componentSections = components.map((component) => component.component?.section ?? -1);
        }
    } else if (components && bulk) {
        // Everything is the root component's here; a construction plane
        // drawn in a node of its own joins the rest.
        const planesOnly = components.filter((c) => !c.bodies.length && !c.sketches.length);
        const kept = components.filter((c) => c.bodies.length || c.sketches.length);
        if (kept.length && planesOnly.length) {
            kept[0].planes.push(...planesOnly.flatMap((c) => c.planes));
            components = kept;
        }
        // A design whose scene draws nothing of its own (an assembly of
        // designs it references) still has its root component.
        if (!components.length) components.push({ bodies: [], sketches: [], planes: [], instance: null });
        components.forEach((component) => { component.hidden = []; });
        const records = readBodyRecords(bulk);
        if (components.length) components[0].hidden = nameBodies(components, records);
        // The exact geometry draws hidden bodies, so it is read first when
        // there are any. Otherwise it only tells measuring what each face
        // is (a cylinder of this radius, ...), and the viewer asks for it
        // once the design is on screen.
        const root = components[0];
        if (root.hidden.length) {
            const breps = await readBreps(entries, zstd);
            if (breps) {
                drawHiddenBodies(root, records, breps);
                describeFaces(root, records, breps);
            }
        } else {
            exactFaces = async () => {
                const breps = await readBreps(entries, zstd);
                if (breps) describeFaces(root, records, breps);
                return Boolean(breps);
            };
        }
        nameSketches(components, timeline);
        brepHistory = () => readHistoryOf(entries, zstd, root, records, null, faceColour);
    }
    const hiddenBodies = components ? components.flatMap((component) => component.hidden || []) : [];
    // The density of the design's physical material, in g/cm\u00b3.
    let material = null;
    if (components) {
        const appearances = {
            colours: new Map(), material: null, looks: new Map(), lookNames: new Map(), materialLook: null,
            physical: new Set(), densities: new Set(), classes: new Set(),
        };
        for (const [name, entry] of entries) {
            if (!name.endsWith('.protein')) continue;
            try {
                const asset = listZip(await unzipEntry(entry, zstd));
                const properties = entryEnding(asset, 'AssetData/InstanceProperties.bin');
                if (properties) readAppearances(await unzipEntry(properties, zstd), appearances);
                const definitions = entryEnding(asset, 'AssetData/DefinitionIteratorProperties.bin');
                if (definitions) readAssetNames(await unzipEntry(definitions, zstd), appearances);
            } catch { /* colours are a nicety */ }
        }
        paintBodies(components, appearances);
        looks.colour = (id) => (id && appearances.colours.get(id)?.rgb) || null;
        // Only a design with one physical material says which density every
        // body has; a body's own material isn't read.
        if (appearances.physical.size === 1 && appearances.densities.size === 1) {
            material = { density: [...appearances.densities][0] / 1000 };
            if (appearances.classes.size === 1) material.kind = [...appearances.classes][0].split('.').join(' \u203a ');
        }
    }
    // The picture Fusion saved of the design (its own render, as the Data
    // Panel shows it).
    const picture = entryEnding(entries, 'Previews/big.png') || entryEnding(entries, 'Previews/small.png');
    let pictureBytes = null;
    try { pictureBytes = picture ? await unzipEntry(picture, zstd) : null; } catch { /* a nicety too */ }
    return {
        components, timeline, hiddenBodies, material, picture: pictureBytes, exactFaces, brepHistory, componentHistories, componentSections,
        rootName: bulk ? readRootName(bulk) : null,
        upAxis: bulk ? readUpAxis(bulk) : null,
    };
}

// An .f3z's root design can be an assembly of the other designs in it,
// each an external reference ("XREF"): its RedirectionsStream lists them,
// each with a GUID that the root's design segment writes just after (or,
// for some, just before) the reference's placement, a row-major 4×4 of
// doubles. Each referenced design's components join the root's, moved
// there, the referenced design's own root named as Fusion names it, with
// its version. Returns the names of the designs placed.
async function placeReferences(design, rootBytes, entries, zstd, names) {
    const placed = new Set();
    if (!design.components) return placed;
    const rootEntries = listZip(rootBytes);
    const redirections = entryEnding(rootEntries, 'RedirectionsStream.dat');
    const segment = entryEnding(rootEntries, 'FusionDesignSegmentType1/BulkStream.dat');
    if (!redirections || !segment) return placed;
    let stream;
    try { stream = JSON.parse(utf8.decode(await unzipEntry(redirections, zstd))); } catch { return placed; }
    const versions = new Map((stream.designs || []).map((d) => [d.targetFileName, d['file-version']]));
    const bulk = await unzipEntry(segment, zstd);
    const view = new DataView(bulk.buffer, bulk.byteOffset, bulk.byteLength);
    const matrixAt = (k) => {
        if (k < 0 || k + 128 > bulk.length) return null;
        const m = Array.from({ length: 16 }, (_, j) => view.getFloat64(k + j * 8, true));
        if (m[12] || m[13] || m[14] || m[15] !== 1 || !m.every(Number.isFinite)) return null;
        if ([0, 4, 8].some((r) => Math.abs(Math.hypot(m[r], m[r + 1], m[r + 2]) - 1) > 1e-6)) return null;
        // As the scene's are: column by column.
        return [m[0], m[4], m[8], 0, m[1], m[5], m[9], 0, m[2], m[6], m[10], 0, m[3], m[7], m[11], 1];
    };
    for (const reference of stream.references || []) {
        if (reference.type !== 'XREF' || !entries.has(reference.relativePath)) continue;
        const guid = reference.properties?.map((p) => p.neutronRole?.value).find(Boolean);
        const at = guid ? findUtf16(bulk, guid, 0, bulk.length) : -1;
        if (at < 0) continue;
        // The nearest placement to the GUID.
        let matrix = null;
        for (let d = 0; d < 800 && !matrix; d++) matrix = matrixAt(at - 4 - 128 - d) || matrixAt(at + guid.length * 2 + d);
        let referenced;
        try { referenced = await readDesign(await unzipEntry(entries.get(reference.relativePath), zstd), zstd); } catch { continue; }
        if (!referenced.components?.length) continue;
        const name = names.get(reference.relativePath) || 'Design';
        const version = versions.get(reference.relativePath);
        const first = design.components.length;
        referenced.components.forEach((component, k) => {
            if (matrix) {
                placeComponent(component, matrix);
                component.matrix = component.matrix ? multiply(matrix, component.matrix) : matrix;
            }
            if (!k) component.name = version ? `${name} v${version}` : name;
            // Its own components sit under its root.
            component.parent = k ? first + (component.parent ?? 0) : null;
            component.reference = true;
        });
        design.components.push(...referenced.components);
        design.hiddenBodies.push(...(referenced.hiddenBodies || []));
        placed.add(reference.relativePath);
        // Where the root names it, so its insert step can be found; its
        // components, and its own design for its timeline and history.
        (design.links ||= []).push({ at, first, count: referenced.components.length, design: referenced });
    }
    return placed;
}

// A linked design's own timeline follows the step that inserts it, as
// Fusion shows it when the link is opened. The root names each link a little
// before the record of the step that inserts it, so each insert step takes
// the nearest name before it that no other step has taken.
function linkTimelines(design) {
    const links = design.links || [];
    if (!links.length) return;
    const inserts = design.timeline.filter((step) => /insert/i.test(step.name) && Number.isFinite(step.at));
    const pairs = [];
    inserts.forEach((step) => links.forEach((link, k) => { if (link.at < step.at) pairs.push([step.at - link.at, step, k]); }));
    const taken = new Set();
    for (const [, step, k] of pairs.sort((x, y) => x[0] - y[0])) {
        if (step.link !== undefined || taken.has(k)) continue;
        step.link = k;
        taken.add(k);
    }
    const timeline = [];
    for (const step of design.timeline) {
        timeline.push(step);
        if (step.link === undefined) continue;
        for (const own of links[step.link].design.timeline || []) timeline.push({ ...own, link: step.link, linked: true });
    }
    design.timeline = timeline;
}

// The design in a .f3d or .f3z file. An .f3z holds the design (named by its
// manifest) beside any designs it references, which are listed, not drawn.
export async function readFusionFile(buffer, zstd) {
    const bytes = new Uint8Array(buffer);
    const entries = listZip(bytes);
    // When Fusion wrote the file out (the zip's own times; Fusion keeps no
    // other dates in it).
    const saved = [...entries.values()].map((entry) => entry.saved).filter(Boolean).sort().pop();
    const details = saved ? [['Exported', `${saved} (local time)`]] : [];
    const manifest = entries.get('Manifest.json');
    if (!manifest && !entryEnding(entries, 'Manifest.dat')) throw new Error('not a Fusion design');
    if (!manifest) return { name: null, references: [], details, ...(await readDesign(bytes, zstd)) };

    const root = JSON.parse(utf8.decode(await unzipEntry(manifest, zstd))).root;
    const names = new Map();
    const description = entries.get('DesignDescription.json');
    if (description) {
        try {
            const graphs = JSON.parse(utf8.decode(await unzipEntry(description, zstd))).designDescription.designGraphs;
            for (const object of graphs.flatMap((graph) => graph.designObjects)) {
                if (object.relativePath) names.set(object.relativePath, object.displayName || object.friendlyName);
            }
        } catch { /* names are a nicety */ }
    }
    const designs = [...entries.keys()].filter((name) => name.endsWith('.f3d'));
    const rootName = entries.has(root) ? root : designs[0];
    if (!rootName) throw new Error('no design in the archive');
    const rootBytes = await unzipEntry(entries.get(rootName), zstd);
    const design = await readDesign(rootBytes, zstd);
    // Designs the root references (an assembly built from other designs)
    // are drawn where it places them.
    const placedNames = await placeReferences(design, rootBytes, entries, zstd, names);
    linkTimelines(design);
    return {
        name: names.get(rootName) || null,
        references: designs.filter((name) => name !== rootName && !placedNames.has(name)).map((name) => names.get(name) || name),
        details,
        ...design,
    };
}
