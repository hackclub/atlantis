import { progressText, uncFor } from './cad.js';
import { init as start, FUSION, showText } from './fusion_viewer.js';
import { FREECAD } from './freecad_viewer.js';
import { SOLIDWORKS } from './solidworks_viewer.js';

// The project files card on the review pages (root/_rv_zip.html), for a
// project uploaded as a .zip: the archive's folders and files, and a preview
// of any CAD file, mesh, drawing or toolpath unc reads, in the same viewer as
// the CAD cards; of notes and code as text; and of photos as pictures. A
// SolidWorks drawing has no shapes of its own, so it shows the picture
// SolidWorks saved with it.

// Files with no history or sketches of their own, in the same viewer.
const NO_HISTORY = {
    // Volume, area and size from the mesh (no material, so no mass).
    properties: true,
    // A STEP assembly's top holds nothing of its own, so it isn't counted.
    componentWord: 'components',
    hiddenNote: (label) => `${label} isn't in the file's display data.`,
    history: () => 'no history',
    featureNote: () => 'Read-only, as saved in the file.',
};
const exchange = (file) => ({ ...NO_HISTORY, name: 'a CAD program', noTimeline: `No history: ${file} file keeps only the shapes.` });
const mesh = (name, noTimeline, more = {}) => ({ ...NO_HISTORY, name, noTimeline, ...more });
const MESH_LABELS = { pane: 'Browser', up: 'Which axis points up (Z unless you switch it)', history: 'History' };

// Text is shown as it is, up to this much; past it, the start of it.
const TEXT_LIMIT = 512 * 1024;

const FUSION_LABELS = { pane: 'Browser', up: "Which axis points up (read from the design, Z up if it doesn't say)", history: 'Timeline' };
const SOLIDWORKS_LABELS = { pane: 'Model', up: 'Which axis points up (Z up to start; SolidWorks itself shows designs Y up)', history: 'Features' };

// How each kind of file is previewed, by extension: `app` is what the viewer
// says about it, and its label is unc's. The others are shown as text or as a
// picture.
const VIEWERS = {
    '.f3d': { ...FUSION_LABELS, app: FUSION },
    '.f3z': { ...FUSION_LABELS, app: FUSION },
    '.fcstd': { pane: 'Model', up: 'Which axis points up (FreeCAD designs are Z up)', history: 'Features', app: FREECAD },
    '.sldprt': { ...SOLIDWORKS_LABELS, app: SOLIDWORKS },
    '.sldasm': { ...SOLIDWORKS_LABELS, app: SOLIDWORKS },
    '.slddrw': { image: 'drawing' },
    '.step': { ...MESH_LABELS, app: exchange('a STEP') },
    '.stp': { ...MESH_LABELS, app: exchange('a STEP') },
    '.igs': { ...MESH_LABELS, app: exchange('an IGES') },
    '.iges': { ...MESH_LABELS, app: exchange('an IGES') },
    '.brep': { ...MESH_LABELS, app: exchange('a BREP') },
    '.brp': { ...MESH_LABELS, app: exchange('a BREP') },
    '.stl': { ...MESH_LABELS, app: mesh('a slicer or CAD program', 'No history: an STL file is just a mesh.') },
    '.3mf': { ...MESH_LABELS, app: mesh('a slicer or CAD program', 'No history: a 3MF file is just meshes to print.', { componentWord: 'plates' }) },
    '.obj': { ...MESH_LABELS, app: mesh('a CAD program', 'No history: an OBJ file is just a mesh.') },
    '.ply': { ...MESH_LABELS, app: mesh('a scanner or CAD program', 'No history: a PLY file is just a mesh.') },
    '.glb': { ...MESH_LABELS, up: 'Which axis points up (Y, as glTF files are made)', app: mesh('a 3D program', 'No history: a glTF file is just meshes.') },
    '.dxf': { ...MESH_LABELS, app: mesh('a CAD program', 'No history: a DXF file is a flat drawing.', { noSketches: true }) },
    '.gcode': { ...MESH_LABELS, app: mesh('a slicer', 'No history: G-code is the printer\'s instructions.', { noSketches: true }) },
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

function tree(entries) {
    const root = { folders: new Map(), files: [] };
    for (const entry of entries) {
        const { path } = entry;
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
        current = start(host, { ...kind.app, open: (options) => file.entry.open(options) });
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
                const bytes = await file.entry.bytes();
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
        file.entry.bytes().then((bytes) => {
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
        (kind.mime ? file.entry.bytes().then((bytes) => new Blob([bytes], { type: kind.mime })) : file.entry.open().then((drawing) => drawing.picture))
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
                row.append(el('span', 'rv-zip-tag', kind.label || file.entry.format.label));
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

    function open({ entries, suggested }) {
        const files = entries.length;
        const designs = entries.filter((entry) => VIEWERS[extension(entry.path)] && !entry.encrypted);
        const total = entries.reduce((sum, entry) => sum + entry.size, 0);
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
        // The assembly, or the one model, that the archive is for is shown
        // straight away.
        if (suggested) [...list.querySelectorAll('button.rv-zip-file')].find((b) => b.dataset.path === suggested.path)?.click();
    }

    const unc = uncFor(card);
    const url = card.dataset.zipUrl;
    status('Checking the archive…');
    unc.sizeOf(url)
        .then((bytes) => {
            const onProgress = (event) => status(event.stage === 'reading' ? 'Reading the archive…' : progressText(event));
            const fetchIt = () => unc.open(url, { format: 'zip', onProgress }).then(open);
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
