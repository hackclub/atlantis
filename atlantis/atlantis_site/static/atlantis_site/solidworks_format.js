// Reads SolidWorks parts (.SLDPRT) into the same shape of design as the
// Fusion and FreeCAD readers, so the review pages can show them in the same
// viewer.
//
// SolidWorks' own format is closed, but since SolidWorks 2015 a file is a
// run of named sections, each compressed with plain deflate. Every section
// starts with the bytes 14 00 06 00 08 00, then a checksum, a u32 nobody
// needs here, the compressed size, the unpacked size and the length of the
// name, then the name (each byte with its two halves swapped) and the data.
// For a part, three sections are read:
//
// - Contents/DisplayLists: the meshes SolidWorks draws the part with, kept
//   so the file opens quickly. Each face is a list of triangle-strip lengths
//   followed by its corners and their normals, in metres. The appearances
//   (colours and finishes) applied to the part come before the faces, and
//   those applied to faces after the faces they cover.
// - swXmlContents/KeyWords: an XML list of the part's features and sketches,
//   with each one's dimensions, which becomes the history.
// - PreviewPNG: the picture SolidWorks shows in Windows Explorer, used for
//   drawings, which hold no shapes of their own.
//
// An assembly keeps a copy of each of its parts' meshes, in the same form,
// in FaceTessellations/…, with FaceTessellations/Directory saying which
// component's are where. swXmlContents/COMPINSTANCETREE gives each
// component's part, position and whether it is hidden, and the assembly's
// own DisplayLists names each component's appearance.
//
// An appearance is named by the file of SolidWorks' library it comes from
// ("polished bronze.p2m"), which is on the computer that made the part, not
// in the file. So its colour is an approximation, from the name.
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

// ---------- appearances ----------

// Approximate colours of SolidWorks' library appearances, as they render.
const LIBRARY = [
    [/gold/, [0.85, 0.68, 0.32]], [/brass/, [0.79, 0.64, 0.36]], [/bronze/, [0.69, 0.48, 0.27]],
    [/copper/, [0.78, 0.47, 0.31]], [/platinum/, [0.85, 0.85, 0.83]], [/silver/, [0.82, 0.82, 0.82]],
    [/chrome/, [0.84, 0.86, 0.87]], [/nickel/, [0.71, 0.69, 0.66]], [/titanium/, [0.73, 0.71, 0.68]],
    [/powder ?coat/, [0.85, 0.87, 0.88]], [/alumin/, [0.79, 0.8, 0.82]], [/zinc/, [0.73, 0.75, 0.77]],
    [/lead/, [0.43, 0.44, 0.46]], [/wrought iron|cast iron/, [0.36, 0.36, 0.36]], [/iron/, [0.45, 0.45, 0.45]],
    [/stainless|steel/, [0.66, 0.68, 0.7]], [/rubber/, [0.15, 0.15, 0.15]], [/glass/, [0.75, 0.85, 0.9]],
    [/wood|oak|maple|pine|walnut/, [0.6, 0.44, 0.27]],
    [/red/, [0.75, 0.22, 0.17]], [/orange/, [0.9, 0.49, 0.13]], [/yellow/, [0.88, 0.69, 0.17]],
    [/green/, [0.23, 0.56, 0.29]], [/blue/, [0.18, 0.44, 0.71]], [/purple|violet/, [0.5, 0.3, 0.6]],
    [/pink/, [0.9, 0.55, 0.65]], [/brown/, [0.45, 0.3, 0.18]], [/black/, [0.17, 0.17, 0.17]],
    [/white/, [0.95, 0.95, 0.95]], [/light grey|light gray/, [0.81, 0.82, 0.83]], [/dark grey|dark gray/, [0.35, 0.36, 0.37]],
    [/grey|gray/, [0.6, 0.61, 0.63]],
];

// Every appearance in `bytes` between `from` and `to`, in order: where it
// is and its colour. Each is a length-prefixed UTF-16 path ending in .p2m,
// followed by an RGB colour, which is the one used for a plain colour
// (color.p2m) and a tint otherwise.
function appearances(bytes, from = 0, to = bytes.length) {
    const out = [];
    for (let at = bytes.indexOf(0x2e, from); at >= 0 && at + 8 <= to; at = bytes.indexOf(0x2e, at + 1)) {
        if (bytes[at] !== 0x2e || bytes[at + 2] !== 0x70 || bytes[at + 4] !== 0x32 || bytes[at + 6] !== 0x6d
            || bytes[at + 1] || bytes[at + 3] || bytes[at + 5] || bytes[at + 7]) continue;
        const end = at + 8;
        // Walk back over the path to its start.
        let start = at;
        while (start >= 2 && bytes[start - 1] === 0 && bytes[start - 2] >= 0x20 && bytes[start - 2] < 0x7f) start -= 2;
        let path = '';
        for (let k = start; k < end; k += 2) path += String.fromCharCode(bytes[k]);
        const name = path.split(/[\\/]/).pop().replace(/\.p2m$/i, '').toLowerCase();
        const tint = end + 3 <= bytes.length ? [bytes[end] / 255, bytes[end + 1] / 255, bytes[end + 2] / 255] : null;
        const known = LIBRARY.find(([test]) => test.test(name));
        out.push({ at: start, name, rgb: name === 'color' && tint ? tint : known ? known[1] : null });
        at = end - 1;
    }
    return out;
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
            at,
            lengths,
            position: new Float32Array(lists.buffer.slice(lists.byteOffset + points.start, lists.byteOffset + points.end)),
            normal: new Float32Array(lists.buffer.slice(lists.byteOffset + normals.start, lists.byteOffset + normals.end)),
        });
        at = normals.end;
    }
    return faces;
}

// Each face's colour. The part's own appearance comes first, before any
// face; after that, an appearance is written after the faces it covers, so
// a face takes the first one after it, and the part's where none follows.
function faceColours(lists, faces) {
    const marks = appearances(lists).filter((mark) => mark.rgb);
    const first = faces.length ? faces[0].at : 0;
    const own = marks.find((mark) => mark.at < first)?.rgb || null;
    return faces.map((face) => marks.find((mark) => mark.at > face.at)?.rgb || own);
}

// Puts the faces' colours on a body built by bodyFrom from those faces:
// one colour for all of it, or one per corner where they differ.
function paint(body, colours) {
    const used = colours.filter(Boolean);
    if (!used.length) return body;
    if (new Set(colours.map(String)).size === 1) {
        body.color = used[0];
        return body;
    }
    const fallback = used[0];
    body.colors = new Float32Array(body.triangles.length);
    body.faceStarts.forEach((start, f) => {
        const end = f + 1 < body.faceStarts.length ? body.faceStarts[f + 1] : body.triangles.length / 9;
        const rgb = colours[f] || fallback;
        for (let v = start * 3; v < end * 3; v++) body.colors.set(rgb, v * 3);
    });
    return body;
}

// The faces as one mesh, each strip turned into triangles. A face too small
// to hold a triangle is left out, and so is its colour.
function meshOf(faces, colours = null) {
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
    const kept = [];
    let base = 0;
    let t = 0;
    faces.forEach((face, f) => {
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
        if (t > first) {
            ranges.push([first, t - 1]);
            kept.push(colours ? colours[f] : null);
        }
        base += face.position.length / 3;
    });
    return { position, normal, index, faces: ranges, colours: kept };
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

// The material the part's configuration names, or null where it has none
// ("Material <not specified>").
function materialOf(xml) {
    const value = xml.match(/Type="ConfigurationManager"[^>]*\bMaterial="([^"]*)"/)?.[1];
    const material = value ? unescape(value).trim() : '';
    return material && !/^Material <not specified>$/i.test(material) ? material : null;
}

// A part or, where the file is one, an assembly (see readSolidWorksAssembly
// for `options`).
// What SolidWorks keeps about the file itself: its length unit and who
// saved it when, from docProps/ISolidWorksInformation.xml.
// SolidWorks' length units (swLengthUnit_e) as the nearest the viewer has.
const SW_LENGTH_UNITS = { 0: 'mm', 1: 'cm', 2: 'cm', 3: 'in', 4: 'in', 5: 'in', 8: 'mm', 9: 'in', 10: 'in' };
async function fileDetails(sections) {
    const bytes = await section(sections, 'docProps/ISolidWorksInformation.xml');
    if (!bytes) return { unit: null, details: [] };
    const xml = new TextDecoder().decode(bytes);
    const values = new Map();
    for (const [, name, value] of xml.matchAll(/<property name="([^"]*)" pid="\d+"[^>]*>\s*<vt:\w+>([^<]*)<\/vt:\w+>/g)) {
        if (name) values.set(name, unescape(value).trim());
    }
    const detail = (label, key) => (values.get(key) ? [[label, values.get(key)]] : []);
    // "Thursday, November 12, 2026 12:33:18 AM" as "2026-11-12 00:33",
    // the saver's local time as written.
    const when = (label, key) => {
        const raw = values.get(key);
        if (!raw) return [];
        const t = new Date(raw.replace(/^[A-Za-z]+,\s*/, ''));
        if (Number.isNaN(t.getTime())) return [[label, raw]];
        const pad = (n) => String(n).padStart(2, '0');
        return [[label, `${t.getFullYear()}-${pad(t.getMonth() + 1)}-${pad(t.getDate())} ${pad(t.getHours())}:${pad(t.getMinutes())}`]];
    };
    // The file's own custom properties (Description, Part number,
    // Material, ...), where they hold text rather than a link to a value
    // SolidWorks works out ("SW-Mass@...").
    const custom = [];
    const customXml = await section(sections, 'docProps/custom.xml').catch(() => null);
    if (customXml) {
        const xml = new TextDecoder().decode(customXml);
        for (const [, name, value] of xml.matchAll(/<property name="([^"]+)" pid="\d+"[^>]*>\s*<vt:\w+>([^<]*)<\/vt:\w+>/g)) {
            const text = unescape(value).trim();
            if (text && !/^"?SW-[^"]*@/.test(text) && custom.length < 12) custom.push([unescape(name), text]);
        }
    }
    return {
        unit: SW_LENGTH_UNITS[values.get('SW_UnitsLinear')] || null,
        details: [
            ...detail('Title', 'SW-Title'),
            ...detail('Author', 'SW-Author'),
            ...when('Created', 'SW-Created Date'),
            ...when('Last saved', 'SW-Last Saved Date'),
            ...detail('Last saved by', 'SW-Last Saved By'),
            ...detail('Configuration', 'SW-Configuration Name'),
            ...detail('Comments', 'SW-Comments'),
            ...detail('Keywords', 'SW-Keywords'),
            ...custom,
        ],
    };
}

export async function readSolidWorksFile(buffer, options = {}) {
    const sections = listSections(new Uint8Array(buffer));
    if (sections.has('swXmlContents/COMPINSTANCETREE')) return readSolidWorksAssembly(buffer, options);
    const lists = await section(sections, 'Contents/DisplayLists');
    const faces = lists ? readFaces(lists) : [];
    if (!faces.length) throw new Error('it has no display data. Saving it again in SolidWorks adds it');
    const mesh = meshOf(faces, faceColours(lists, faces));
    const body = paint(bodyFrom([mesh], TO_CM), mesh.colours);
    body.name = 'Body1';
    const keywords = await section(sections, 'swXmlContents/KeyWords');
    const xml = keywords ? new TextDecoder().decode(keywords) : '';
    const name = xml.match(/<Keywords\b[^>]*\bName="([^"]*)"/)?.[1];
    const material = materialOf(xml);
    if (material) body.material = material;
    const { unit, details } = await fileDetails(sections);
    return {
        name: name ? unescape(name) : null,
        rootName: null,
        references: [],
        unit,
        details,
        components: [{ name: null, bodies: [body], sketches: [], hidden: [] }],
        timeline: readFeatures(xml),
        hiddenBodies: [],
        // Parts and assemblies start Z up. The up button switches to Y up,
        // which is how SolidWorks itself shows them.
        upAxis: 'z',
        // The picture SolidWorks saves with the file.
        picture: await previewBytes(sections),
        ...(await partHistory(sections, readFeatures(xml), body)),
    };
}

// ---------- the part's history ----------

// SolidWorks keeps its modelling kernel's (Parasolid's) undo history in the
// part's Contents/Config-0-Partition: the part as it is, and the changes
// back to each earlier state. Each state's bodies are tagged with the
// feature that last changed them, which places each state in the feature
// tree; a step between two kept states shows the earlier one, as nothing
// that changes bodies comes between. The states are read and meshed in a
// worker (parasolid_history_worker.js).
async function partHistory(sections, timeline, drawn) {
    if (!timeline.length) return {};
    const partition = await section(sections, 'Contents/Config-0-Partition');
    if (!partition) return {};
    let opening = null;
    const open = () => (opening ||= openPartHistory(partition));
    const colour = drawn.color || (drawn.colors ? Array.from(drawn.colors.subarray(0, 3)) : null);
    const order = new Map(timeline.map((step, k) => [step.name, k]));
    return {
        rollbackLive: true,
        rollback: async (count) => {
            const history = await open();
            if (!history) throw new Error('this file keeps no history to roll back with');
            // Each state's step: the latest feature its bodies name.
            const steps = history.names.map((names) => Math.max(-1, ...names.map((name) => order.get(name) ?? -1)));
            let best = -1;
            steps.forEach((step, k) => { if (step < count && (best < 0 || step >= steps[best])) best = k; });
            if (best === steps.length - 1) return { bodies: null };
            const bodies = best < 0 || steps[best] < 0 ? [] : await history.state(best);
            return {
                bodies: bodies.map((brep, k) => ({
                    component: 0,
                    body: { ...brep, name: `Body${k + 1}`, color: colour, edges: null, fromBrep: true },
                })),
                replaces: (body) => body === drawn,
            };
        },
    };
}

let historyWorker = null;
let historyAsks = 0;
const historyWaiting = new Map();

async function openPartHistory(partition) {
    if (typeof Worker !== 'undefined') {
        try {
            if (!historyWorker) {
                historyWorker = new Worker(new URL('./parasolid_history_worker.js', import.meta.url), { type: 'module' });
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
            const copy = partition.slice();
            const { names } = await ask({ kind: 'load', bytes: copy.buffer }, [copy.buffer]);
            if (!names) return null;
            // One state is meshed at a time; asked for others meanwhile (the
            // timeline being dragged), only the newest waits its turn.
            const cache = new Map();
            let busy = false;
            let next = null;
            const run = (index, settle) => {
                busy = true;
                ask({ kind: 'state', index }).then(
                    (reply) => { cache.set(index, reply.bodies); settle.resolve(reply.bodies); },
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
            const state = (index) => {
                if (cache.has(index)) return Promise.resolve(cache.get(index));
                return new Promise((resolve, reject) => {
                    if (!busy) { run(index, { resolve, reject }); return; }
                    next?.[1].reject(new Error('superseded'));
                    next = [index, { resolve, reject }];
                });
            };
            return { names, state };
        } catch {
            // A browser that can't start one reads it here.
        }
    }
    const { featureNames, partitionTransmits, readHistory } = await import('./parasolid_format.js');
    const { meshBodies } = await import('./parasolid_brep.js');
    const transmits = await partitionTransmits(partition);
    if (!transmits.length) return null;
    const states = readHistory(transmits[0], transmits[1]);
    return {
        names: states.map((state) => featureNames(state.nodes)),
        state: async (index) => meshBodies(states[index].nodes),
    };
}

// ---------- the assembly ----------

const attributes = (text) => Object.fromEntries([...text.matchAll(/(\w+)="([^"]*)"/g)].map(([, key, value]) => [key, unescape(value)]));

// Length-prefixed UTF-16 strings (ff fe ff, a length byte, the text), each
// with where it starts.
function strings(bytes) {
    const out = [];
    for (let at = 0; at + 4 < bytes.length; at++) {
        if (bytes[at] !== 0xff || bytes[at + 1] !== 0xfe || bytes[at + 2] !== 0xff) continue;
        const length = bytes[at + 3];
        if (!length || at + 4 + length * 2 > bytes.length) continue;
        let text = '';
        for (let k = 0; k < length; k++) text += String.fromCharCode(bytes[at + 4 + k * 2] | (bytes[at + 5 + k * 2] << 8));
        out.push({ at, text });
        at += 3 + length * 2;
    }
    return out;
}

function find(bytes, needle, from = 0) {
    // The typed array's own indexOf finds each candidate first byte.
    for (let at = bytes.indexOf(needle[0], from); at >= 0 && at + needle.length <= bytes.length; at = bytes.indexOf(needle[0], at + 1)) {
        let k = 1;
        while (k < needle.length && bytes[at + k] === needle[k]) k++;
        if (k === needle.length) return at;
    }
    return -1;
}


// A component's place as SolidWorks writes it: a 4×4 matrix by rows, its
// rotation in the first three rows and its offset in the last, in metres.
// As the viewer's 3×4 (column vectors, centimetres).
function placement(text) {
    const m = (text || '').trim().split(/\s+/).map(Number);
    if (m.length !== 16 || m.some((v) => !Number.isFinite(v))) return null;
    return [
        m[0] * 100, m[4] * 100, m[8] * 100, m[12] * 100,
        m[1] * 100, m[5] * 100, m[9] * 100, m[13] * 100,
        m[2] * 100, m[6] * 100, m[10] * 100, m[14] * 100,
    ];
}

// `part(fileName)`, where given, returns a part file from beside the
// assembly (as in a zip) or null. A part's own file says which of its
// faces have which appearance; the assembly only names one per component.
// ---------- mates ----------

// Contents/Config-0-MatesList holds every mate: its name (SolidWorks names
// a mate for its type, "Concentric3", unless someone renames it), the two
// components it joins ("nosecone-1@Assem1"), and for each side the
// component's placement (a 3x3 rotation, a translation and a scale of 1)
// followed by the mated face's geometry in the assembly's coordinates
// (metres): a point and a direction, the axis of a cylinder (then its
// radius) or a plane's normal. A mate this can't read is left out.
const MATE_TYPES = /^(Concentric|Coincident|Distance|Lock)\d+$/;

function readMates(bytes) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const double = (at) => view.getFloat64(at, true);
    const isUnit = (at) => {
        const x = double(at); const y = double(at + 8); const z = double(at + 16);
        return Number.isFinite(x + y + z) && Math.abs(x * x + y * y + z * z - 1) < 1e-9;
    };
    const isPlacement = (at) => {
        if (!isUnit(at) || !isUnit(at + 24) || !isUnit(at + 48)) return false;
        const dot = (a, b) => double(a) * double(b) + double(a + 8) * double(b + 8) + double(a + 16) * double(b + 16);
        if (Math.abs(dot(at, at + 24)) > 1e-6 || Math.abs(dot(at, at + 48)) > 1e-6) return false;
        for (let k = 0; k < 3; k++) { const t = double(at + 72 + k * 8); if (!Number.isFinite(t) || Math.abs(t) > 1e3) return false; }
        return Math.abs(double(at + 96) - 1) < 1e-9;
    };
    const isGeometry = (at) => {
        for (let k = 0; k < 3; k++) { const p = double(at + k * 8); if (!Number.isFinite(p) || Math.abs(p) > 1e3) return false; }
        return isUnit(at + 24);
    };
    const list = strings(bytes);
    const mates = list.map((s, k) => ({ ...s, k })).filter((s) => MATE_TYPES.test(s.text));
    const out = [];
    mates.forEach((mate, m) => {
        const end = m + 1 < mates.length ? mates[m + 1].at : bytes.length;
        const start = mate.at + 4 + mate.text.length * 2;
        const sides = [];
        for (const s of list.slice(mate.k + 1)) {
            if (s.at >= end) break;
            const name = s.text.split('@')[0];
            if (s.text.includes('@') && !sides.includes(name)) sides.push(name);
        }
        if (sides.length < 2) return;
        // The first side's placement, then the first point and direction
        // after it that isn't another placement.
        const blocks = [];
        for (let at = start; at + 104 <= end && blocks.length < 8; at++) {
            if (isPlacement(at)) { blocks.push(at); at += 103; }
        }
        if (!blocks.length) return;
        const inBlock = (at) => blocks.some((b) => at >= b && at < b + 104);
        let geometry = null;
        for (let at = blocks[0] + 104; at + 56 <= end; at++) {
            if (inBlock(at) || !isGeometry(at)) continue;
            const radius = double(at + 48);
            geometry = {
                point: [double(at), double(at + 8), double(at + 16)],
                direction: [double(at + 24), double(at + 32), double(at + 40)],
                radius: Number.isFinite(radius) && radius > 0 && radius < 100 ? radius : null,
            };
            break;
        }
        const type = mate.text.replace(/\d+$/, '').toLowerCase();
        if (!geometry && type !== 'lock') return;
        out.push({ name: mate.text, type, a: sides[0], b: sides[1], ...geometry });
    });
    return out;
}

// The mates between each pair of components, worked out as one joint:
// concentric mates on one axis make a cylindrical joint, a plane across
// that axis turns it into a revolute one, and so on; mates that leave no
// motion make it fastened. In centimetres, as the viewer draws.
function jointsOf(mates) {
    const pairs = new Map();
    for (const mate of mates) {
        const key = [mate.a, mate.b].sort().join('|');
        if (!pairs.has(key)) pairs.set(key, { a: mate.a, b: mate.b, mates: [] });
        pairs.get(key).mates.push(mate);
    }
    const dot = (u, v) => u[0] * v[0] + u[1] * v[1] + u[2] * v[2];
    const cross = (u, v) => [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]];
    const sub = (u, v) => [u[0] - v[0], u[1] - v[1], u[2] - v[2]];
    const norm = (u) => Math.hypot(...u);
    const parallel = (u, v) => Math.abs(Math.abs(dot(u, v)) - 1) < 1e-6;
    const across = (n) => {
        const other = Math.abs(n[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0];
        const c = cross(n, other);
        return c.map((v) => v / norm(c));
    };
    const joints = [];
    for (const { a, b, mates: list } of pairs.values()) {
        const names = list.map((mate) => mate.name).join(', ');
        const axes = [];
        const planes = [];
        let fastened = list.some((mate) => mate.type === 'lock');
        for (const mate of list) {
            if (mate.type === 'concentric') {
                const same = axes.some((axis) => parallel(axis.direction, mate.direction)
                    && norm(cross(sub(mate.point, axis.point), axis.direction)) < 1e-5);
                if (!same) axes.push(mate);
            } else if (mate.type === 'coincident' || mate.type === 'distance') {
                if (!planes.some((plane) => parallel(plane.direction, mate.direction))) planes.push(mate);
            }
        }
        let type = null;
        let frame = null;
        if (fastened || axes.length >= 2) {
            type = 'fastened';
            frame = axes[0] || planes[0] || list.find((mate) => mate.point) || null;
        } else if (axes.length === 1) {
            const axis = axes[0];
            const across = planes.filter((plane) => parallel(plane.direction, axis.direction));
            const along = planes.filter((plane) => Math.abs(dot(plane.direction, axis.direction)) < 1e-6);
            if (planes.length > across.length + along.length || along.length > 1 || (along.length && across.length)) type = 'fastened';
            else if (along.length) type = 'slider';
            else if (across.length) type = 'revolute';
            else type = 'cylindrical';
            frame = axis;
        } else if (planes.length === 1) {
            type = 'planar';
            frame = planes[0];
        } else if (planes.length === 2) {
            type = 'slider';
            const z = cross(planes[0].direction, planes[1].direction);
            frame = { point: planes[0].point, direction: z.map((v) => v / norm(z)) };
        } else if (planes.length >= 3) {
            type = 'fastened';
            frame = planes[0];
        }
        if (!type || !frame) continue;
        joints.push({
            name: names, type, a, b,
            origin: frame.point.map((v) => v * 100),
            z: frame.direction,
            x: across(frame.direction),
        });
    }
    return joints;
}

export async function readSolidWorksAssembly(buffer, { part = null, status = () => {} } = {}) {
    const sections = listSections(new Uint8Array(buffer));
    status('Reading the assembly…');
    const treeBytes = await section(sections, 'swXmlContents/COMPINSTANCETREE');
    const tree = treeBytes ? new TextDecoder().decode(treeBytes) : '';
    const directoryBytes = await section(sections, 'FaceTessellations/Directory');
    if (!tree || !directoryBytes) throw new Error('its parts have no display data. Saving it again in SolidWorks adds it');

    // Which part file each component is, by the model it refers to.
    const files = new Map([...tree.matchAll(/<swFile\b([^>]*)>/g)].map(([, text]) => attributes(text)).map((a) => [a.id, a.swPath || '']));
    const models = new Map([...tree.matchAll(/<swModel\b([^>]*)>/g)].map(([, text]) => attributes(text)).map((a) => [a.id, files.get(a.swFileRef) || '']));
    const references = [...tree.matchAll(/<swReference\b([^>]*)>/g)].map(([, text]) => attributes(text));

    // Where each component's faces are: its name, then an id, then the
    // section that holds them; its faces start at that id in the section.
    const places = [];
    const list = strings(directoryBytes);
    list.forEach(({ at, text }, k) => {
        if (!/^\d{3}-\d{3}-\d{3}$/.test(text)) return;
        const owner = list.slice(0, k).reverse().find((s) => s.text.includes('@'));
        if (owner && at >= 8) places.push({ name: owner.text, chunk: text, id: directoryBytes.subarray(at - 8, at) });
    });
    const chunks = new Map();
    for (const name of new Set(places.map((p) => p.chunk))) {
        status('Unpacking the parts…');
        chunks.set(name, await section(sections, `FaceTessellations/${name}`));
    }
    for (const placeOf of places) {
        const chunk = chunks.get(placeOf.chunk);
        placeOf.start = chunk ? find(chunk, placeOf.id) : -1;
    }

    const lists = await section(sections, 'Contents/DisplayLists');
    const labels = lists ? strings(lists).filter((s) => s.text.includes('@')) : [];
    const listMarks = lists ? appearances(lists) : [];
    const keywords = await section(sections, 'swXmlContents/KeyWords');
    const xml = keywords ? new TextDecoder().decode(keywords) : '';
    const name = xml.match(/<Keywords\b[^>]*\bName="([^"]*)"/)?.[1];

    const components = [{ name: null, bodies: [], sketches: [], hidden: [] }];
    let drawn = 0;
    for (const reference of references) {
        if (reference.swSuppressed === 'YES') continue;
        const key = `${reference.swName}-${reference.swReferenceNumber}@`;
        const component = { name: reference.swName, label: `${reference.swName}<${reference.swReferenceNumber}>`, bodies: [], sketches: [], hidden: [] };
        components.push(component);
        const placeOf = places.find((p) => p.name.startsWith(key));
        const chunk = placeOf && chunks.get(placeOf.chunk);
        const matrix = placement(reference.swTransform);
        if (!placeOf || !chunk || placeOf.start < 0 || !matrix) {
            component.hidden.push(reference.swName);
            continue;
        }
        status(`Placing ${reference.swName}…`);
        const ends = places.filter((p) => p.chunk === placeOf.chunk && p.start > placeOf.start).map((p) => p.start);
        const faces = readFaces(chunk.subarray(placeOf.start, ends.length ? Math.min(...ends) : chunk.length));
        if (!faces.length) {
            component.hidden.push(reference.swName);
            continue;
        }

        // Colours. The assembly lists the appearances each component is
        // shown with, one set on the component in the assembly first. Where
        // the part's own file is here, its faces' appearances are used,
        // unless the assembly sets one the part doesn't have, which then
        // covers the whole component. Without the part, the first is used.
        const label = labels.find((s) => s.text.startsWith(key));
        const after = label ? labels.find((s) => s.at > label.at) : null;
        const marks = label ? listMarks.filter((m) => m.rgb && m.at > label.at && (!after || m.at < after.at)) : [];
        let colours = null;
        let material = null;
        const file = (models.get(reference.swModelRef) || '').split(/[\\/]/).pop();
        const partBuffer = part && file ? await part(file).catch(() => null) : null;
        if (partBuffer) {
            try {
                const partSections = listSections(new Uint8Array(partBuffer));
                const partLists = await section(partSections, 'Contents/DisplayLists');
                const partWords = await section(partSections, 'swXmlContents/KeyWords');
                material = partWords ? materialOf(new TextDecoder().decode(partWords)) : null;
                const partFaces = partLists ? readFaces(partLists) : [];
                const own = new Set(partLists ? appearances(partLists).map((m) => m.name) : []);
                const added = marks.find((m) => !own.has(m.name));
                if (added) colours = faces.map(() => added.rgb);
                else if (partFaces.length === faces.length) colours = faceColours(partLists, partFaces);
            } catch {
                colours = null;
            }
        }
        if (!colours) colours = faces.map(() => (marks[0] ? marks[0].rgb : null));
        const mesh = meshOf(faces, colours);
        const body = paint(bodyFrom([mesh], matrix, { edges: false }), mesh.colours);
        body.name = reference.swName;
        if (material) body.material = material;
        // No edge lines: in an assembly, the edges of parts just inside
        // another show through its surface as specks. Faces still measure.
        body.edges = null;
        body.edgeStarts = [];
        if (reference.swHidden === 'YES') body.hidden = true;
        component.bodies.push(body);
        drawn++;
    }
    if (!drawn) throw new Error("none of its parts' display data could be read");

    // Mates, as joints between the components they join.
    let joints = [];
    try {
        const matesBytes = await section(sections, 'Contents/Config-0-MatesList');
        if (matesBytes) {
            const index = new Map();
            references.filter((r) => r.swSuppressed !== 'YES').forEach((r, k) => index.set(`${r.swName}-${r.swReferenceNumber}`, k + 1));
            joints = jointsOf(readMates(matesBytes))
                .map((joint) => ({ ...joint, a: index.get(joint.a) ?? null, b: index.get(joint.b) ?? null }))
                .filter((joint) => joint.a !== null && joint.b !== null);
        }
    } catch {
        joints = [];
    }
    // Which part is fixed in place isn't read from the file; SolidWorks
    // fixes the first part put in an assembly unless told otherwise, so
    // that one holds still and the rest move about it.
    const grounded = joints.length && components.length > 1 ? [1] : [];
    const { unit, details } = await fileDetails(sections);
    return {
        joints,
        grounded,
        name: name ? unescape(name) : null,
        rootName: null,
        references: [],
        unit,
        details,
        components,
        timeline: readFeatures(xml),
        hiddenBodies: [],
        // Z up, like parts.
        upAxis: 'z',
        // The picture SolidWorks saves with the file.
        picture: await previewBytes(sections),
    };
}

// The picture SolidWorks saved with the file, as a PNG, or null.
async function previewBytes(sections) {
    try {
        const png = await section(sections, 'PreviewPNG');
        return png && png[0] === 0x89 && png[1] === 0x50 ? png : null;
    } catch {
        return null;
    }
}

export async function readPreviewImage(buffer) {
    const sections = listSections(new Uint8Array(buffer));
    const png = await section(sections, 'PreviewPNG');
    return png && png[0] === 0x89 && png[1] === 0x50 ? new Blob([png], { type: 'image/png' }) : null;
}
