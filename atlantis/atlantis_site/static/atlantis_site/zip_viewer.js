import { decompress } from 'fzstd';
import { listZip, unzipEntry } from './fusion_format.js';
import { init as fusionViewer, download, FUSION } from './fusion_viewer.js';
import { init as startFreeCAD, mesher } from './freecad_viewer.js';
import { readStepFile, readStlFile } from './model_format.js';
import { init as startSolidWorks } from './solidworks_viewer.js';
import { readPreviewImage } from './solidworks_format.js';

// The project files card on the review pages (root/_rv_zip.html), for a
// project uploaded as a .zip: the archive's folders and files, read in the
// browser, and a preview of any Fusion, FreeCAD, SolidWorks, STEP or STL
// file in it, in the same viewer as the CAD cards, or of a text file as
// text. A SolidWorks drawing has no shapes of its own, so it shows the
// picture SolidWorks saved with it.

// The Fusion viewer takes the whole description of the program, so the
// zip's loader is added to Fusion's own (FreeCAD's init merges it itself).
const startFusion = (host, extra) => fusionViewer(host, { ...FUSION, ...extra });

// STEP and STL in the same viewer: neither has a history or sketches. A
// STEP file is meshed by OpenCascade, in the worker the FreeCAD viewer uses.
const NO_HISTORY = {
    hiddenNote: (label) => `${label} isn't in the file's display data.`,
    history: () => 'no history',
    featureNote: () => 'Read-only, as saved in the file.',
};
// Neither format names the design, so the browser's top entry takes the
// file's name.
const named = (design, fileName) => ({ ...design, name: (fileName || '').replace(/\.[^.]+$/, '') || null });
const startStep = (host, extra) => {
    const worker = mesher(host.dataset.occtBase);
    const handle = fusionViewer(host, {
        ...NO_HISTORY,
        name: 'a CAD program',
        noTimeline: 'No history: a STEP file holds only the finished shapes.',
        async read(buffer) {
            try {
                return named(await readStepFile(buffer, (bytes, format) => worker.mesh(bytes, format)), extra.fileName);
            } finally {
                worker.stop();
            }
        },
        ...extra,
    });
    return { destroy() { worker.stop(); handle?.destroy(); } };
};
const startStl = (host, extra) => fusionViewer(host, {
    ...NO_HISTORY,
    name: 'a slicer or CAD program',
    noTimeline: 'No history: an STL file is only a mesh of triangles.',
    read: async (buffer) => named(readStlFile(buffer), extra.fileName),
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
    '.stl': { label: 'STL', ...MESH_LABELS, start: startStl },
    '.sldprt': { label: 'SolidWorks', pane: 'Model', up: 'Which axis points up (Z up to start; SolidWorks itself shows designs Y up)', history: 'Features', start: startSolidWorks },
    '.sldasm': { label: 'SolidWorks', pane: 'Model', up: 'Which axis points up (Z up to start; SolidWorks itself shows designs Y up)', history: 'Features', start: startSolidWorks },
    '.slddrw': { label: 'SolidWorks', image: 'drawing' },
    '.txt': { label: 'Text', text: true },
};
// Above this the archive waits for a click: the whole file has to come down
// to read even its list of contents.
const ASK_ABOVE = 100 * 1048576;
// What zipping on a Mac or Windows adds that nobody uploaded on purpose.
const CLUTTER = /(^|\/)(__MACOSX\/|\.DS_Store$|Thumbs\.db$|desktop\.ini$)/i;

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
    const status = (text) => { statusLine.hidden = !text; statusLine.textContent = text || ''; };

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
            showText(file);
            return;
        }
        if (kind.image) {
            showImage(file, kind.image);
            return;
        }
        const host = el('div', 'rv-zip-viewer');
        host.dataset.occtBase = card.dataset.occtBase;
        const head = el('div', 'rv-zip-viewer-head');
        head.append(el('span', 'rv-zip-viewer-name', file.path), el('span', 'rv-zip-viewer-summary', ''));
        head.lastChild.dataset.fusionSummary = '';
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
                const found = entries.find(([path, entry]) => !entry.encrypted && path.split('/').pop().toLowerCase() === wanted);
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

    // A text file as text, in a box of its own under the list.
    function showText(file) {
        const host = el('div', 'rv-zip-viewer');
        const head = el('div', 'rv-zip-viewer-head');
        const note = el('span', 'rv-zip-viewer-summary', 'Unpacking…');
        head.append(el('span', 'rv-zip-viewer-name', file.path), note);
        const body = el('pre', 'rv-zip-text');
        host.append(head, body);
        preview.replaceChildren(host);
        preview.hidden = false;
        unzipEntry(file.entry, decompress).then((bytes) => {
            if (preview.firstChild !== host) return;
            const cut = bytes.length > TEXT_LIMIT;
            body.textContent = new TextDecoder().decode(cut ? bytes.subarray(0, TEXT_LIMIT) : bytes);
            const lines = body.textContent.split('\n').length;
            note.textContent = cut
                ? `the first ${size(TEXT_LIMIT)} of ${size(bytes.length)}`
                : `${lines} line${lines === 1 ? '' : 's'}`;
        }).catch((error) => {
            note.textContent = `Couldn't read this file: ${error.message}.`;
        });
    }

    // The picture saved in a SolidWorks drawing, under the list.
    function showImage(file, what) {
        const host = el('div', 'rv-zip-viewer');
        const head = el('div', 'rv-zip-viewer-head');
        const note = el('span', 'rv-zip-viewer-summary', 'Unpacking…');
        head.append(el('span', 'rv-zip-viewer-name', file.path), note);
        const body = el('div', 'rv-zip-image');
        host.append(head, body);
        preview.replaceChildren(host);
        preview.hidden = false;
        let url = null;
        current = { destroy() { if (url) URL.revokeObjectURL(url); } };
        unzipEntry(file.entry, decompress)
            .then((bytes) => readPreviewImage(bytes.slice().buffer))
            .then((png) => {
                if (preview.firstChild !== host) return;
                if (!png) throw new Error('it has no saved picture');
                url = URL.createObjectURL(png);
                const image = el('img');
                image.src = url;
                image.alt = `The picture SolidWorks saved with ${file.name}`;
                body.append(image);
                note.textContent = `the ${what}'s saved picture`;
            })
            .catch((error) => {
                note.textContent = `Couldn't read this file: ${error.message}.`;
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

    function open(buffer) {
        status('Reading the archive…');
        const all = listZip(new Uint8Array(buffer));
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
        if (!designs.length && files) status('No Fusion, FreeCAD, SolidWorks, STEP, STL or text files in here to preview. Download the archive to open the others.');
        // A SolidWorks assembly is the whole design, so it is shown straight
        // away. With several, the one in the fewest folders, and of those
        // the biggest, since it carries the meshes of everything under it.
        // Otherwise one model is what the reviewer came for, so it is shown;
        // a text file or a drawing beside it doesn't change that.
        const models = designs.filter(([path]) => !VIEWERS[extension(path)].text && !VIEWERS[extension(path)].image);
        const depth = (path) => path.split('/').length;
        const assemblies = models.filter(([path]) => extension(path) === '.sldasm')
            .sort(([a, x], [b, y]) => depth(a) - depth(b) || y.size - x.size);
        const pick = assemblies[0] || (models.length === 1 ? models[0] : null);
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
            status(`Couldn't read this archive: ${error.message}. Download it to look inside.`);
            summary.textContent = 'Preview failed';
        });
}
