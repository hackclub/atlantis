import { decompress } from 'fzstd';
import { listZip, unzipEntry } from './fusion_format.js';
import { init as fusionViewer, download, FUSION, showText } from './fusion_viewer.js';
import { init as startFreeCAD, mesher } from './freecad_viewer.js';
import { readStepFile, readStlFile, read3mfFile, readObjFile, objLibraries, readMtl, readGcodeFile, readDxfFile, readPlyFile, meshDesign } from './model_format.js';
import { init as startSolidWorks } from './solidworks_viewer.js';
import { readPreviewImage } from './solidworks_format.js';

// The project files card on the review pages (root/_rv_zip.html), for a
// project uploaded as a .zip: the archive's folders and files, read in the
// browser, and a preview of any Fusion, FreeCAD, SolidWorks, STEP, IGES,
// BREP, STL, 3MF, OBJ, PLY, glTF, DXF or G-code file in it, in the same viewer as the CAD cards; of
// notes and code as text; and of photos as pictures. A SolidWorks drawing has no shapes of its own, so it shows the
// picture SolidWorks saved with it.

// The Fusion viewer takes the whole description of the program, so the
// zip's loader is added to Fusion's own (FreeCAD's init merges it itself).
const startFusion = (host, extra) => fusionViewer(host, { ...FUSION, ...extra });

// STEP and STL in the same viewer: neither has a history or sketches. A
// STEP file is meshed by OpenCascade, in the worker the FreeCAD viewer uses.
const NO_HISTORY = {
    // Volume, area and size from the mesh (no material, so no mass).
    properties: true,
    // A STEP assembly's top holds nothing of its own, so it isn't counted.
    componentWord: 'components',
    hiddenNote: (label) => `${label} isn't in the file's display data.`,
    history: () => 'no history',
    featureNote: () => 'Read-only, as saved in the file.',
};
// Neither format names the design, so the browser's top entry takes the
// file's name.
const named = (design, fileName) => ({ ...design, name: (fileName || '').replace(/(\.gcode)?\.[^.]+$/i, '') || null });
// IGES and BREP files are exchange formats like STEP, so OpenCascade reads
// them the same way.
const startExchange = (format, label) => (host, extra) => {
    const worker = mesher(host.dataset.occtBase);
    const handle = fusionViewer(host, {
        ...NO_HISTORY,
        name: 'a CAD program',
        noTimeline: `No history: ${label} file keeps only the shapes.`,
        async read(buffer) {
            try {
                return named(await readStepFile(buffer, (bytes, kind) => worker.mesh(bytes, kind), format), extra.fileName);
            } finally {
                worker.stop();
            }
        },
        ...extra,
    });
    return { destroy() { worker.stop(); handle?.destroy(); } };
};
const startStep = startExchange('step', 'a STEP');
const startStl = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a slicer or CAD program',
    noTimeline: 'No history: an STL file is just a mesh.',
    read: async (buffer) => named(readStlFile(buffer), extra.fileName),
    ...extra,
});
// A 3MF is a zip of its own; its picture and slicer details come along.
const start3mf = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a slicer or CAD program',
    noTimeline: 'No history: a 3MF file is just meshes to print.',
    componentWord: 'plates',
    read: async (buffer) => named(await read3mfFile(listZip(new Uint8Array(buffer)), (entry) => unzipEntry(entry, decompress)), extra.fileName),
    ...extra,
});
// A glTF binary (.glb, from Blender, Onshape or a game engine), read by
// three.js's own loader and flattened into triangles: metres, Y up.
const GLTF_TRIANGLES = 1e7;
async function readGlb(buffer) {
    const [THREE, { GLTFLoader }] = await Promise.all([import('three'), import('three/addons/loaders/GLTFLoader.js')]);
    const gltf = await new Promise((resolve, reject) => new GLTFLoader().parse(buffer, '', resolve,
        (error) => reject(new Error(/version|magic|JSON|Unexpected/i.test(String(error?.message)) ? "it isn't a glTF file this preview can read" : 'it uses glTF data this preview can\'t read'))));
    if (!gltf.scene) throw new Error('it has no faces');
    gltf.scene.updateMatrixWorld(true);
    const meshes = [];
    let triangles = 0;
    const point = new THREE.Vector3();
    const colour = new THREE.Color();
    gltf.scene.traverse((object) => {
        // Triangles only: points and lines aren't a part's surface.
        if (!object.isMesh || object.isPoints || object.isLine || !object.geometry?.attributes?.position) return;
        const geometry = object.geometry;
        const index = geometry.index;
        const corners = index ? index.count : geometry.attributes.position.count;
        const count = corners - (corners % 3);
        // A mesh drawn several times (Blender's GPU instances) is each copy.
        const copies = object.isInstancedMesh ? object.count : 1;
        triangles += (count / 3) * copies;
        if (triangles > GLTF_TRIANGLES) throw new Error('it is too large to preview here');
        // Each corner as posed (bones, morph targets), then placed.
        const local = new Float32Array(count * 3);
        for (let k = 0; k < count; k++) {
            object.getVertexPosition(index ? index.getX(k) : k, point);
            local.set([point.x, point.y, point.z], k * 3);
        }
        const positions = new Float32Array(count * 3 * copies);
        const place = new THREE.Matrix4();
        for (let i = 0; i < copies; i++) {
            if (object.isInstancedMesh) object.getMatrixAt(i, place).premultiply(object.matrixWorld);
            else place.copy(object.matrixWorld);
            for (let k = 0; k < count; k++) {
                point.fromArray(local, k * 3).applyMatrix4(place);
                const at = (i * count + k) * 3;
                positions[at] = point.x * 100; positions[at + 1] = point.y * 100; positions[at + 2] = point.z * 100;
            }
        }
        // The material's base colour, as the screen shows it, for every
        // triangle (a mesh's groups can each have their own).
        const materials = Array.isArray(object.material) ? object.material : [object.material];
        const colours = new Float32Array(count * copies);
        const shade = (material) => {
            const c = material?.color ? colour.copy(material.color).convertLinearToSRGB() : colour.setRGB(0.63, 0.63, 0.63);
            return [c.r, c.g, c.b];
        };
        const groups = geometry.groups?.length ? geometry.groups : [{ start: 0, count, materialIndex: 0 }];
        for (const group of groups) {
            const rgb = shade(materials[group.materialIndex] || materials[0]);
            for (let i = 0; i < copies; i++) {
                for (let t = Math.floor(group.start / 3); t < Math.min(count, group.start + group.count) / 3; t++) colours.set(rgb, (i * count / 3 + t) * 3);
            }
        }
        // Colours painted on the corners (COLOR_0), averaged per triangle,
        // over the material's own colour.
        const painted = geometry.attributes.color;
        if (painted) {
            for (let t = 0; t < count / 3; t++) {
                colour.setRGB(0, 0, 0);
                let r = 0; let g = 0; let b = 0;
                for (let c = 0; c < 3; c++) {
                    const v = index ? index.getX(t * 3 + c) : t * 3 + c;
                    r += painted.getX(v) / 3; g += painted.getY(v) / 3; b += painted.getZ(v) / 3;
                }
                colour.setRGB(r, g, b).convertLinearToSRGB();
                for (let i = 0; i < copies; i++) colours.set([colour.r, colour.g, colour.b], (i * count / 3 + t) * 3);
            }
        }
        meshes.push({ name: object.name, positions, colours });
    });
    return meshDesign(meshes, 'y');
}
const startGlb = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a 3D program',
    noTimeline: 'No history: a glTF file is just meshes.',
    read: async (buffer) => named(await readGlb(buffer), extra.fileName),
    ...extra,
});
const startPly = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a scanner or CAD program',
    noTimeline: 'No history: a PLY file is just a mesh.',
    read: async (buffer) => named(readPlyFile(buffer), extra.fileName),
    ...extra,
});
// A DXF drawing (laser cutting, CNC): each layer's outlines, from above.
const startDxf = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a CAD program',
    noSketches: true,
    noTimeline: 'No history: a DXF file is a flat drawing.',
    read: async (buffer) => named(readDxfFile(buffer), extra.fileName),
    ...extra,
});
// Sliced G-code: the path the nozzle prints, drawn as lines.
const startGcode = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a slicer',
    noSketches: true,
    noTimeline: 'No history: G-code is the printer\'s instructions.',
    read: async (buffer) => named(readGcodeFile(buffer), extra.fileName),
    ...extra,
});
const startObj = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a CAD program',
    noTimeline: 'No history: an OBJ file is just a mesh.',
    // Colours come from the material library beside it, when it's there.
    async read(buffer) {
        const materials = new Map();
        for (const library of objLibraries(buffer)) {
            try {
                const bytes = await extra.sibling?.(library);
                if (bytes) for (const [name, rgb] of readMtl(bytes)) materials.set(name, rgb);
            } catch { /* colours are a nicety */ }
        }
        return named(readObjFile(buffer, materials), extra.fileName);
    },
    ...extra,
});
const MESH_LABELS = { pane: 'Browser', up: 'Which axis points up (Z unless you switch it)', history: 'History' };

// Text is shown as it is, up to this much; past it, the start of it.
const TEXT_LIMIT = 512 * 1024;

// What can be previewed, by extension, and how.
const VIEWERS = {
    '.f3d': { label: 'Fusion', pane: 'Browser', up: "Which axis points up (read from the design, Z up if it doesn't say)", history: 'Timeline', start: startFusion },
    '.f3z': { label: 'Fusion', pane: 'Browser', up: "Which axis points up (read from the design, Z up if it doesn't say)", history: 'Timeline', start: startFusion },
    '.fcstd': { label: 'FreeCAD', pane: 'Model', up: 'Which axis points up (FreeCAD designs are Z up)', history: 'Features', start: startFreeCAD },
    '.step': { label: 'STEP', ...MESH_LABELS, start: startStep },
    '.stp': { label: 'STEP', ...MESH_LABELS, start: startStep },
    '.igs': { label: 'IGES', ...MESH_LABELS, start: startExchange('iges', 'an IGES') },
    '.iges': { label: 'IGES', ...MESH_LABELS, start: startExchange('iges', 'an IGES') },
    '.brep': { label: 'BREP', ...MESH_LABELS, start: startExchange('brep', 'a BREP') },
    '.brp': { label: 'BREP', ...MESH_LABELS, start: startExchange('brep', 'a BREP') },
    '.stl': { label: 'STL', ...MESH_LABELS, start: startStl },
    '.3mf': { label: '3MF', ...MESH_LABELS, start: start3mf },
    '.obj': { label: 'OBJ', ...MESH_LABELS, start: startObj },
    '.ply': { label: 'PLY', ...MESH_LABELS, start: startPly },
    '.glb': { label: 'glTF', ...MESH_LABELS, up: 'Which axis points up (Y, as glTF files are made)', start: startGlb },
    // A laser-cut DXF or a print's G-code sits beside the model it came
    // from, so neither counts against showing that model straight away.
    '.dxf': { label: 'DXF', ...MESH_LABELS, start: startDxf, secondary: true },
    '.gcode': { label: 'G-code', ...MESH_LABELS, start: startGcode, secondary: true },
    '.sldprt': { label: 'SolidWorks', pane: 'Model', up: 'Which axis points up (Z up to start; SolidWorks itself shows designs Y up)', history: 'Features', start: startSolidWorks },
    '.sldasm': { label: 'SolidWorks', pane: 'Model', up: 'Which axis points up (Z up to start; SolidWorks itself shows designs Y up)', history: 'Features', start: startSolidWorks },
    '.slddrw': { label: 'SolidWorks', image: 'drawing' },
    '.txt': { label: 'Text', text: true },
    // A project's notes and its code-made CAD (OpenSCAD, CadQuery) as text.
    '.md': { label: 'Text', text: true },
    '.scad': { label: 'OpenSCAD', text: true },
    '.py': { label: 'Python', text: true },
    '.csv': { label: 'Text', text: true },
    '.json': { label: 'Text', text: true },
    // Photos and renders, as pictures.
    '.png': { label: 'Image', image: 'photo', mime: 'image/png' },
    '.jpg': { label: 'Image', image: 'photo', mime: 'image/jpeg' },
    '.jpeg': { label: 'Image', image: 'photo', mime: 'image/jpeg' },
    '.gif': { label: 'Image', image: 'photo', mime: 'image/gif' },
    '.webp': { label: 'Image', image: 'photo', mime: 'image/webp' },
    // A laser-cut or drawing's SVG, shown as a picture (an <img> runs none
    // of its scripts).
    '.svg': { label: 'SVG', image: 'photo', mime: 'image/svg+xml' },
};
// Above this the archive waits for a click: the whole file has to come down
// to read even its list of contents.
const ASK_ABOVE = 100 * 1048576;
// What zipping on a Mac or Windows adds that nobody uploaded on purpose.
// (macOS's ._name files are its own notes on a file, not the file.)
const CLUTTER = /(^|\/)(__MACOSX\/|\.DS_Store$|\._[^/]*$|Thumbs\.db$|desktop\.ini$)/i;

const extension = (name) => (name.match(/\.[^./]+$/)?.[0] || '').toLowerCase();

function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

function size(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${(bytes / 1048576).toFixed(1)} MB`;
}

// Fixed markup, never file data.
const SVG = (inner) => `<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">${inner}</svg>`;
const FOLDER = SVG('<path d="M1.5 4h5l1.3 1.5h6.7v8h-13z" fill="#f3c759" stroke="#a07a17" stroke-width=".8"/>');
const FILE = SVG('<path d="M3.5 1.5h6l3 3v10h-9z" fill="#fff" stroke="#8a929b"/><path d="M9.5 1.5v3h3" fill="none" stroke="#8a929b"/>');
const DESIGN = SVG('<path d="M3.5 1.5h6l3 3v10h-9z" fill="#e3effb" stroke="#2f7fd1"/><path d="M5.5 9.5L8 8l2.5 1.5v3L8 14l-2.5-1.5z" fill="#d9b36c" stroke="#7a5a22" stroke-width=".6"/>');

// Folders first, then files, each by name with numbers in order.
const byName = (a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: 'base' });

// A project zipped twice (or with its source zipped inside) is shown as
// one tree: an archive inside is opened like a folder, one level deep, when
// they aren't too big, together, to unpack in the page.
const INNER_LIMIT = 256 * 1048576;
async function withInnerArchives(entries) {
    const out = new Map();
    let budget = INNER_LIMIT;
    for (const [path, entry] of entries) {
        if (extension(path) !== '.zip' || entry.encrypted || entry.size > budget || CLUTTER.test(path)) {
            out.set(path, entry);
            continue;
        }
        budget -= entry.size;
        try {
            const inner = listZip(await unzipEntry(entry, decompress));
            for (const [name, item] of inner) out.set(`${path}/${name}`, item);
        } catch {
            out.set(path, entry);
        }
    }
    return out;
}

function tree(entries) {
    const root = { folders: new Map(), files: [] };
    for (const [path, entry] of entries) {
        const parts = path.split('/').filter(Boolean);
        let folder = root;
        for (const part of parts.slice(0, -1)) {
            if (!folder.folders.has(part)) folder.folders.set(part, { folders: new Map(), files: [] });
            folder = folder.folders.get(part);
        }
        folder.files.push({ name: parts[parts.length - 1], path, entry });
    }
    return root;
}

export function init(card) {
    if (card.dataset.zipStarted) return;
    card.dataset.zipStarted = '1';
    const statusLine = card.querySelector('[data-zip-status]');
    const list = card.querySelector('[data-zip-tree]');
    const summary = card.querySelector('[data-zip-summary]');
    const preview = card.querySelector('[data-zip-preview]');
    const template = card.querySelector('[data-zip-viewer-template]');
    const status = (text) => { statusLine.hidden = !text; showText(statusLine, text); };

    let current = null;
    let picked = null;
    let entries = null;

    function show(file, row) {
        picked?.classList.remove('is-selected');
        picked = row;
        row.classList.add('is-selected');
        current?.destroy();
        current = null;
        const kind = VIEWERS[extension(file.name)];
        if (kind.text) {
            showTextFile(file);
            return;
        }
        if (kind.image) {
            showImage(file, kind);
            return;
        }
        const host = el('div', 'rv-zip-viewer');
        host.dataset.occtBase = card.dataset.occtBase;
        const head = el('div', 'rv-zip-viewer-head');
        const summaryLine = el('span', 'rv-zip-viewer-summary', '');
        summaryLine.dataset.fusionSummary = '';
        head.append(el('span', 'rv-zip-viewer-name', file.path), summaryLine, saveButton(file));
        host.append(head, template.content.cloneNode(true));
        host.querySelector('[data-fusion-pane-title]').textContent = kind.pane;
        host.querySelector('.rv-fusion-browser').setAttribute('aria-label', kind.pane);
        host.querySelector('[data-fusion-up]').title = kind.up;
        host.querySelector('[data-fusion-timeline]').setAttribute('aria-label', kind.history);
        preview.replaceChildren(host);
        preview.hidden = false;
        current = kind.start(host, {
            fileName: file.name,
            // Another file in the archive by name, wherever it is, for an
            // assembly's parts. Matched without case, as Windows does.
            async sibling(name) {
                const wanted = name.toLowerCase();
                // The one in this file's own folder first, then any.
                const folder = file.path.slice(0, file.path.lastIndexOf('/') + 1).toLowerCase();
                const named = entries.filter(([path, entry]) => !entry.encrypted && path.split('/').pop().toLowerCase() === wanted);
                const found = named.find(([path]) => path.toLowerCase() === folder + wanted) || named[0];
                if (!found) return null;
                const bytes = await unzipEntry(found[1], decompress);
                return bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength ? bytes.buffer : bytes.slice().buffer;
            },
            async load(update) {
                update('Unpacking…');
                const bytes = await unzipEntry(file.entry, decompress);
                // The readers take a buffer of their own.
                return bytes.byteOffset === 0 && bytes.byteLength === bytes.buffer.byteLength ? bytes.buffer : bytes.slice().buffer;
            },
        });
    }

    // A button that saves the file being previewed, unpacked from the
    // archive, so a reviewer can open it in their own program.
    const DOWNLOAD_ICON = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.5v8M4.5 7 8 10.5 11.5 7M3 13.5h10" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    function saveButton(file) {
        const save = el('button', 'rv-zip-save');
        save.type = 'button';
        save.innerHTML = DOWNLOAD_ICON;
        save.title = `Download ${file.name}`;
        save.setAttribute('aria-label', `Download ${file.name}`);
        save.addEventListener('click', async () => {
            save.disabled = true;
            save.title = `Download ${file.name}`;
            try {
                const bytes = await unzipEntry(file.entry, decompress);
                // Saved as plain bytes, so a browser never opens it as a page.
                const url = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }));
                const link = Object.assign(document.createElement('a'), { href: url, download: file.name });
                document.body.append(link);
                link.click();
                link.remove();
                setTimeout(() => URL.revokeObjectURL(url), 10000);
            } catch (error) {
                save.title = `Couldn't unpack ${file.name}: ${error.message}`;
            } finally {
                save.disabled = false;
            }
        });
        return save;
    }

    // A text file as text, in a box of its own under the list.
    function showTextFile(file) {
        const host = el('div', 'rv-zip-viewer');
        const head = el('div', 'rv-zip-viewer-head');
        const note = el('span', 'rv-zip-viewer-summary');
        showText(note, 'Unpacking…');
        head.append(el('span', 'rv-zip-viewer-name', file.path), note, saveButton(file));
        const body = el('pre', 'rv-zip-text');
        host.append(head, body);
        preview.replaceChildren(host);
        preview.hidden = false;
        unzipEntry(file.entry, decompress).then((bytes) => {
            if (preview.firstChild !== host) return;
            const cut = bytes.length > TEXT_LIMIT;
            body.textContent = new TextDecoder().decode(cut ? bytes.subarray(0, TEXT_LIMIT) : bytes);
            const lines = body.textContent.split('\n').length;
            showText(note, cut
                ? `the first ${size(TEXT_LIMIT)} of ${size(bytes.length)}`
                : `${lines} line${lines === 1 ? '' : 's'}`);
        }).catch((error) => {
            showText(note, `Couldn't read this file: ${error.message}.`);
        });
    }

    // The picture saved in a SolidWorks drawing, under the list.
    function showImage(file, kind) {
        const host = el('div', 'rv-zip-viewer');
        const head = el('div', 'rv-zip-viewer-head');
        const note = el('span', 'rv-zip-viewer-summary');
        showText(note, 'Unpacking…');
        head.append(el('span', 'rv-zip-viewer-name', file.path), note, saveButton(file));
        const body = el('div', 'rv-zip-image');
        host.append(head, body);
        preview.replaceChildren(host);
        preview.hidden = false;
        let url = null;
        current = { destroy() { if (url) URL.revokeObjectURL(url); } };
        unzipEntry(file.entry, decompress)
            .then((bytes) => (kind.mime ? new Blob([bytes], { type: kind.mime }) : readPreviewImage(bytes.slice().buffer)))
            .then(async (png) => {
                if (preview.firstChild !== host) return;
                if (!png) throw new Error('it has no saved picture');
                const image = el('img');
                // An SVG can carry scripts. In an <img> they don't run, but a
                // blob: address is this site's own, so opening the picture in
                // a tab would run them here; a data: address can't be opened
                // as a page.
                if (kind.mime === 'image/svg+xml') {
                    image.src = await new Promise((resolve, reject) => {
                        const reader = new FileReader();
                        reader.onload = () => resolve(reader.result);
                        reader.onerror = () => reject(reader.error);
                        reader.readAsDataURL(png);
                    });
                    if (preview.firstChild !== host) return;
                } else {
                    url = URL.createObjectURL(png);
                    image.src = url;
                }
                image.alt = kind.mime ? file.name : `The picture SolidWorks saved with ${file.name}`;
                if (kind.mime) image.addEventListener('load', () => { showText(note, `${image.naturalWidth} × ${image.naturalHeight}`); }, { once: true });
                image.addEventListener('error', () => { showText(note, "Couldn't show this picture."); }, { once: true });
                body.append(image);
                showText(note, kind.mime ? '' : `the ${kind.image}'s saved picture`);
            })
            .catch((error) => {
                showText(note, `Couldn't read this file: ${error.message}.`);
            });
    }

    function render(folder, into, depth) {
        for (const name of [...folder.folders.keys()].sort(byName)) {
            const item = el('li', 'rv-zip-node');
            const details = el('details', 'rv-zip-folder');
            // Open the first two levels; deeper folders wait for a click.
            details.open = depth < 2;
            const head = el('summary', 'rv-zip-row');
            head.innerHTML = FOLDER;
            head.append(el('span', 'rv-zip-name', name));
            const children = el('ul', 'rv-zip-children');
            details.append(head, children);
            item.append(details);
            into.append(item);
            render(folder.folders.get(name), children, depth + 1);
        }
        for (const file of folder.files.sort((a, b) => byName(a.name, b.name))) {
            const item = el('li', 'rv-zip-node');
            const kind = VIEWERS[extension(file.name)];
            const row = el(kind && !file.entry.encrypted ? 'button' : 'div', 'rv-zip-row rv-zip-file');
            row.innerHTML = kind && !kind.text && !kind.image ? DESIGN : FILE;
            row.append(el('span', 'rv-zip-name', file.name));
            if (kind && !file.entry.encrypted) {
                row.type = 'button';
                row.title = `Preview ${file.name}`;
                row.append(el('span', 'rv-zip-tag', kind.label));
                row.dataset.path = file.path;
                row.addEventListener('click', () => show(file, row));
                file.row = row;
            } else if (file.entry.encrypted) {
                row.append(el('span', 'rv-zip-tag is-muted', 'encrypted'));
            }
            row.append(el('span', 'rv-zip-size', size(file.entry.size)));
            item.append(row);
            into.append(item);
        }
    }

    async function open(buffer) {
        status('Reading the archive…');
        const all = await withInnerArchives(listZip(new Uint8Array(buffer)));
        entries = [...all].filter(([path]) => !CLUTTER.test(path));
        const files = entries.length;
        const designs = entries.filter(([path, entry]) => VIEWERS[extension(path)] && !entry.encrypted);
        const total = entries.reduce((sum, [, entry]) => sum + entry.size, 0);
        summary.textContent = [
            `${files} file${files === 1 ? '' : 's'}`,
            size(total),
            designs.length ? `${designs.length} to preview` : 'nothing to preview',
        ].join(' · ');
        const root = tree(entries);
        list.replaceChildren();
        render(root, list, 0);
        status(files ? '' : 'The archive is empty.');
        if (!designs.length && files) status('Nothing in here this preview can show.');
        // A SolidWorks assembly is the whole design, so it is shown straight
        // away. With several, the one in the fewest folders, and of those
        // the biggest, since it carries the meshes of everything under it.
        // Otherwise one model is what the reviewer came for, so it is shown;
        // a text file or a drawing beside it doesn't change that. Nor does an
        // export beside the design it came from: one Fusion, FreeCAD or
        // SolidWorks file is shown over STEP, IGES and BREP exports, and one
        // of those over STL, 3MF and OBJ meshes.
        const models = designs.filter(([path]) => !VIEWERS[extension(path)].text && !VIEWERS[extension(path)].image && !VIEWERS[extension(path)].secondary);
        const depth = (path) => path.split('/').length;
        const assemblies = models.filter(([path]) => extension(path) === '.sldasm')
            .sort(([a, x], [b, y]) => depth(a) - depth(b) || y.size - x.size);
        // A DXF or G-code alone in the archive is what there is to show.
        const others = designs.filter(([path]) => VIEWERS[extension(path)].secondary);
        const tierOf = (path) => (['.f3d', '.f3z', '.fcstd', '.sldprt'].includes(extension(path)) ? 0
            : ['.step', '.stp', '.igs', '.iges', '.brep', '.brp'].includes(extension(path)) ? 1 : 2);
        let single = null;
        for (const tier of [0, 1, 2]) {
            const these = models.filter(([path]) => tierOf(path) === tier);
            if (these.length) { single = these.length === 1 ? these[0] : null; break; }
        }
        const pick = assemblies[0] || single || (!models.length && others.length === 1 ? others[0] : null);
        if (pick) {
            const [path] = pick;
            [...list.querySelectorAll('button.rv-zip-file')].find((b) => b.dataset.path === path)?.click();
        }
    }

    const url = card.dataset.zipUrl;
    status('Checking the archive…');
    fetch(url, { method: 'HEAD', credentials: 'same-origin' })
        .then((response) => Number(response.headers.get('Content-Length')) || 0)
        .catch(() => 0)
        .then((bytes) => {
            const fetchIt = () => download(url, status).then(open);
            if (bytes <= ASK_ABOVE) return fetchIt();
            status('');
            summary.textContent = `${size(bytes)} archive, loads on request`;
            const ask = el('button', 'rv-zip-load', `Load the archive (${size(bytes)})`);
            ask.type = 'button';
            statusLine.after(ask);
            return new Promise((resolve, reject) => {
                ask.addEventListener('click', () => { ask.remove(); fetchIt().then(resolve, reject); }, { once: true });
            });
        })
        .catch((error) => {
            status(`Couldn't read this archive: ${error.message}.`);
            summary.textContent = 'Preview failed';
        });
}
