// Reads SolidWorks parts (.SLDPRT) into the same shape of design as the
// Fusion and FreeCAD readers, so the review pages can show them in the same
// viewer.
//
// SolidWorks' own format is closed, but since SolidWorks 2015 a file is a
// run of named sections, each compressed with plain deflate. Every section
// starts with the bytes 14 00 06 00 08 00, then a checksum, a u32 nobody
// needs here, the compressed size, the unpacked size and the length of the
// name, then the name (each byte with its two halves swapped) and the data.
// Three sections are read:
//
// - Contents/DisplayLists: the meshes SolidWorks draws the part with, kept
//   so the file opens quickly. Each face is a list of triangle-strip lengths
//   followed by its corners and their normals, in metres.
// - swXmlContents/KeyWords: an XML list of the part's features and sketches,
//   with each one's dimensions, which becomes the history.
// - PreviewPNG: the picture SolidWorks shows in Windows Explorer, used for
//   assemblies and drawings, whose display data lives in their parts.
//
// Older files (SolidWorks 2014 and before) are OLE compound documents laid
// out quite differently, and aren't read.

import { bodyFrom } from './freecad_format.js';

const MARKER = [0x14, 0x00, 0x06, 0x00, 0x08, 0x00];
// Metres to Fusion's centimetres, the viewer's unit.
const TO_CM = [100, 0, 0, 0, 0, 100, 0, 0, 0, 0, 100, 0];

const swap = (byte) => ((byte << 4) | (byte >> 4)) & 0xff;

async function inflate(bytes) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
}

// The file's sections, by name. A name can appear more than once, since the
// file also keeps short records about its sections that look the same, so
// each name keeps every candidate and the first that unpacks is used.
export function listSections(bytes) {
    if (bytes[0] === 0xd0 && bytes[1] === 0xcf && bytes[2] === 0x11 && bytes[3] === 0xe0) {
        throw new Error('it was saved by SolidWorks 2014 or older, which this preview can\'t read');
    }
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const sections = new Map();
    for (let at = 0; at + 26 < bytes.length; at++) {
        if (bytes[at] !== MARKER[0] || bytes[at + 1] || bytes[at + 2] !== MARKER[2] || bytes[at + 3]
            || bytes[at + 4] !== MARKER[4] || bytes[at + 5]) continue;
        const compressed = view.getUint32(at + 14, true);
        const size = view.getUint32(at + 18, true);
        const nameLength = view.getUint32(at + 22, true);
        const start = at + 26 + nameLength;
        if (!nameLength || nameLength > 256 || start + compressed > bytes.length || !size) continue;
        let name = '';
        for (let k = 0; k < nameLength; k++) name += String.fromCharCode(swap(bytes[at + 26 + k]));
        if (!/^[\x20-\x7e]+$/.test(name)) continue;
        if (!sections.has(name)) sections.set(name, []);
        sections.get(name).push({ data: bytes.subarray(start, start + compressed), compressed, size });
    }
    if (!sections.size) throw new Error("it isn't a SolidWorks file this preview can read");
    return sections;
}

async function section(sections, name) {
    const found = [...(sections.get(name) || [])].sort((a, b) => b.compressed - a.compressed);
    for (const candidate of found) {
        try {
            const data = await inflate(candidate.data);
            if (data.length === candidate.size) return data;
        } catch {
            // Not this one.
        }
    }
    return null;
}

// ---------- display meshes ----------

// A block: u32 bytes per item, u32 type (8 for whole numbers, 100 for
// points), u32 2, u32 count, then the items.
function block(view, at) {
    if (at + 16 > view.byteLength) return null;
    const stride = view.getUint32(at, true);
    const type = view.getUint32(at + 4, true);
    const count = view.getUint32(at + 12, true);
    if (view.getUint32(at + 8, true) !== 2 || !stride || stride > 64) return null;
    const end = at + 16 + stride * count;
    if (end > view.byteLength) return null;
    return { stride, type, count, start: at + 16, end };
}

// Every face: its strip lengths, then as many corners, then as many normals.
function readFaces(lists) {
    const view = new DataView(lists.buffer, lists.byteOffset, lists.byteLength);
    const faces = [];
    for (let at = 0; at + 48 < lists.length;) {
        const strips = block(view, at);
        if (!strips || strips.stride !== 4 || strips.type !== 8 || !strips.count || strips.count > 100000) { at++; continue; }
        const lengths = [];
        let corners = 0;
        for (let k = 0; k < strips.count; k++) {
            const length = view.getUint32(strips.start + k * 4, true);
            lengths.push(length);
            corners += length;
        }
        const points = block(view, strips.end);
        const normals = points && block(view, points.end);
        if (corners < 3 || !points || points.stride !== 12 || points.type !== 100 || points.count !== corners
            || !normals || normals.stride !== 12 || normals.type !== 100 || normals.count !== corners) { at++; continue; }
        faces.push({
            lengths,
            position: new Float32Array(lists.buffer.slice(lists.byteOffset + points.start, lists.byteOffset + points.end)),
            normal: new Float32Array(lists.buffer.slice(lists.byteOffset + normals.start, lists.byteOffset + normals.end)),
        });
        at = normals.end;
    }
    return faces;
}

// The faces as one mesh, each strip turned into triangles.
function meshOf(faces) {
    let corners = 0;
    let triangles = 0;
    for (const face of faces) {
        corners += face.position.length / 3;
        for (const length of face.lengths) triangles += Math.max(0, length - 2);
    }
    const position = new Float32Array(corners * 3);
    const normal = new Float32Array(corners * 3);
    const index = new Uint32Array(triangles * 3);
    const ranges = [];
    let base = 0;
    let t = 0;
    for (const face of faces) {
        position.set(face.position, base * 3);
        normal.set(face.normal, base * 3);
        const first = t;
        let start = base;
        for (const length of face.lengths) {
            for (let k = 0; k + 2 < length; k++) {
                const a = start + k;
                // Every other triangle of a strip turns the other way.
                index.set(k % 2 ? [a + 1, a, a + 2] : [a, a + 1, a + 2], t * 3);
                t++;
            }
            start += length;
        }
        if (t > first) ranges.push([first, t - 1]);
        base += face.position.length / 3;
    }
    return { position, normal, index, faces: ranges };
}

// ---------- features ----------

// What the feature tree holds that isn't modelling: folders, planes, lights.
const NOT_FEATURES = new Set([
    'Annotations', 'Surface Bodies', 'Solid Bodies', 'SOLIDWORKS Materials', 'Ambient', 'Directional', 'Spot', 'Point',
    'Equations', 'Notes', 'Exploded Views', 'Markups', 'Sensors', 'Favorites', 'History', 'Selection Sets',
    'Lights and Cameras', 'Design Binder', 'Comments', 'Origin', 'Plane', 'PLANE', 'Live Section Planes', 'Mates',
    'ConfigurationManager',
]);

const KINDS = [
    [/extrude|extrusion/i, 'extrude'], [/revolve/i, 'revolve'], [/fillet/i, 'fillet'], [/chamfer/i, 'chamfer'],
    [/hole/i, 'hole'], [/shell/i, 'shell'], [/mirror/i, 'mirror'], [/pattern/i, 'pattern'], [/combine/i, 'combine'],
    [/split/i, 'split'], [/move|copy/i, 'move'],
];

const unescape = (text) => text.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&amp;/g, '&');

// A dimension as SolidWorks shows it; <MOD-DIAM> is its diameter sign.
// Other markup in the value is dropped by removing every angle bracket that
// is left, so nothing tag-like survives however it was nested. The viewer
// sets the result as text, never as HTML.
const dimension = (text) => unescape(text).replace(/<MOD-DIAM>/g, '⌀').replace(/[<>]/g, '').trim();

// The file gives each dimension a name (D1, D2…) and its value, so what it
// measures is told from how SolidWorks writes the value.
const roleOf = (value) => (/^R/.test(value) ? 'Radius' : /^⌀/.test(value) ? 'Diameter' : /°$/.test(value) ? 'Angle' : 'Dimension');

export function readFeatures(xml) {
    const start = xml.indexOf('<Keywords');
    if (start < 0) return [];
    const body = xml.slice(start);
    const steps = [];
    const pattern = /<(Sketch|Extrusion|Feature)\b([^>]*?)(\/>|>([\s\S]*?)<\/\1>)/g;
    for (const match of body.matchAll(pattern)) {
        const attributes = Object.fromEntries([...match[2].matchAll(/(\w+)="([^"]*)"/g)].map(([, key, value]) => [key, unescape(value)]));
        const id = Number(attributes.id);
        const type = attributes.Type || (match[1] === 'Sketch' ? 'Sketch' : match[1]);
        if (!attributes.Name || !Number.isFinite(id) || NOT_FEATURES.has(type) || NOT_FEATURES.has(attributes.Name)) continue;
        const sketch = match[1] === 'Sketch';
        const parameters = [...(match[4] || '').matchAll(/<Dimension Name="([^"]*)">([\s\S]*?)<\/Dimension>/g)]
            .map(([, name, value]) => ({ name: unescape(name), role: roleOf(dimension(value)), expression: dimension(value) }))
            .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
        const kind = sketch ? 'sketch' : (KINDS.find(([test]) => test.test(type) || test.test(attributes.Name)) || [null, 'other'])[1];
        const title = sketch ? 'Sketch' : type === 'Extrusion' ? 'Extrude' : type.replace(/([a-z])([A-Z])/g, '$1 $2');
        steps.push({ id, name: attributes.Name, title, kind, sketch, profile: null, settings: [], parameters });
    }
    // The tree's order is the order the features were made in, which is
    // the order of their ids.
    return steps.sort((a, b) => a.id - b.id);
}

// ---------- the part ----------

export async function readSolidWorksFile(buffer) {
    const sections = listSections(new Uint8Array(buffer));
    const lists = await section(sections, 'Contents/DisplayLists');
    const faces = lists ? readFaces(lists) : [];
    if (!faces.length) throw new Error('it was saved without display data, so there is nothing to draw. Open it in SolidWorks and save it again');
    const body = bodyFrom([meshOf(faces)], TO_CM);
    body.name = 'Body1';
    const keywords = await section(sections, 'swXmlContents/KeyWords');
    const xml = keywords ? new TextDecoder().decode(keywords) : '';
    const name = xml.match(/<Keywords\b[^>]*\bName="([^"]*)"/)?.[1];
    return {
        name: name ? unescape(name) : null,
        rootName: null,
        references: [],
        components: [{ name: null, bodies: [body], sketches: [], hidden: [] }],
        timeline: readFeatures(xml),
        hiddenBodies: [],
        // SolidWorks' default views put Y up.
        upAxis: 'y',
    };
}

// The picture SolidWorks saved with the file, as a PNG, or null.
export async function readPreviewImage(buffer) {
    const sections = listSections(new Uint8Array(buffer));
    const png = await section(sections, 'PreviewPNG');
    return png && png[0] === 0x89 && png[1] === 0x50 ? new Blob([png], { type: 'image/png' }) : null;
}
