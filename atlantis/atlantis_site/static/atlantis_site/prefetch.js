// Fetching the next project ahead, on the review pages, so its CAD card opens
// without the wait (root/_rv_prefetch.html starts it; next_project_prefetch in
// queue.py says what to fetch): its CAD file, and a STEP file uploaded from
// Printables.
//
// What is fetched is kept in this browser under the ship it belongs to, and
// thrown away as soon as that ship is decided or stops being next:
//
//   - files and Onshape answers go in Cache Storage (CACHE), which the cards
//     read before going to the network (cad.js, zip_viewer.js,
//     onshape_plugin.js);
//   - what was meshed from a FreeCAD, STEP or Fusion file goes in unc's own
//     IndexedDB store ('unc'), where its `remember` option finds it again.
//
// Which ship owns what is a list in localStorage (MANIFEST). Every review page
// and desk keeps only the ship on screen and the one it fetches for, and
// deletes the rest; anything older than LIFETIME goes either way.
//
// Everything here is a help and no more: with no storage, or when it fails,
// the cards fetch and read their files as they would without it.

const CACHE = 'rv-prefetch';
const MANIFEST = 'rv-prefetch';
const MOST_BYTES = 100 * 1048576;
const LIFETIME = 60 * 60 * 1000;
const DELAY_MS = 3000;
// Meshing ahead takes cores and memory from the review on screen, so only a
// machine that says it has plenty of both does it.
const MESH_MEMORY_GB = 8;
const MESH_CORES = 4;
// The formats unc keeps meshes of (its `remember`): OpenCascade's, and a
// Fusion design's exact shapes. SolidWorks has nothing to mesh: it is drawn
// from the meshes saved in the file, which is quick next to the download.
const MESHED = ['freecad', 'step', 'fusion'];

const absolute = (url) => new URL(url, location.href).href;
const fileName = (url) => decodeURIComponent(new URL(url, location.href).pathname.split('/').pop());

function settings() {
    return document.getElementById('rv-prefetch')?.dataset || {};
}

function readManifest() {
    try { return JSON.parse(localStorage.getItem(MANIFEST)) || {}; } catch { return {}; }
}

function writeManifest(manifest) {
    try { localStorage.setItem(MANIFEST, JSON.stringify(manifest)); } catch { /* nothing kept, nothing used */ }
}

function cache() {
    return 'caches' in window ? caches.open(CACHE) : Promise.reject(new Error('no Cache Storage'));
}

// What was fetched ahead for `url`, or null.
export async function cachedResponse(url) {
    try { return (await (await cache()).match(absolute(url))) || null; } catch { return null; }
}

export async function cachedBuffer(url) {
    const response = await cachedResponse(url);
    return response ? response.arrayBuffer() : null;
}

export { fileName };

// Whether the cards on this page should look for meshes made ahead: only for
// a ship that has some, so a card never leaves meshes of its own behind.
export function remembering() {
    const item = settings().item;
    return Boolean(item && readManifest()[item]?.meshes?.length);
}

// ---------- unc's mesh store ----------

// Opened as unc opens it, with the same stores, so neither depends on which
// of the two opened it first. A newer unc with another layout is left alone.
function meshStore() {
    return new Promise((resolve, reject) => {
        const asked = indexedDB.open('unc', 1);
        asked.onupgradeneeded = () => {
            asked.result.createObjectStore('about', { keyPath: 'key' });
            asked.result.createObjectStore('models');
        };
        asked.onsuccess = () => resolve(asked.result);
        asked.onerror = () => reject(asked.error);
        asked.onblocked = () => reject(new Error('blocked'));
    });
}

async function meshKeys() {
    const base = await meshStore();
    try {
        return await new Promise((resolve, reject) => {
            const request = base.transaction('about').objectStore('about').getAllKeys();
            request.onsuccess = () => resolve(request.result.map(String));
            request.onerror = () => reject(request.error);
        });
    } finally {
        base.close();
    }
}

async function removeMeshes(keys) {
    if (!keys.length) return;
    const base = await meshStore();
    try {
        await new Promise((resolve, reject) => {
            const deal = base.transaction(['about', 'models'], 'readwrite');
            for (const key of keys) {
                deal.objectStore('about').delete(key);
                deal.objectStore('models').delete(key);
            }
            deal.oncomplete = resolve;
            deal.onabort = () => reject(deal.error);
        });
    } finally {
        base.close();
    }
}

// ---------- clearing up ----------

// Keeps what belongs to `keep` (ship keys) and is under LIFETIME old, and
// deletes everything else, including anything no ship owns.
async function purge(keep) {
    const manifest = readManifest();
    const now = Date.now();
    for (const [key, entry] of Object.entries(manifest)) {
        if (!keep.includes(key) || !(now - entry.at < LIFETIME)) delete manifest[key];
    }
    writeManifest(manifest);
    const urls = new Set(Object.values(manifest).flatMap((entry) => entry.urls || []));
    const meshes = new Set(Object.values(manifest).flatMap((entry) => entry.meshes || []));
    try {
        const store = await cache();
        for (const request of await store.keys()) {
            if (!urls.has(request.url)) await store.delete(request);
        }
    } catch { /* nothing was kept there */ }
    try {
        await removeMeshes((await meshKeys()).filter((key) => !meshes.has(key)));
    } catch { /* nothing was kept there */ }
}

function record(item, change) {
    const manifest = readManifest();
    const entry = manifest[item] || { at: Date.now(), urls: [], meshes: [] };
    change(entry);
    manifest[item] = entry;
    writeManifest(manifest);
}

// ---------- fetching ahead ----------

async function keep(item, url, response) {
    const address = absolute(url);
    // Owned before it is stored, so a purge on another page can't miss it.
    record(item, (entry) => { if (!entry.urls.includes(address)) entry.urls.push(address); });
    await (await cache()).put(address, response);
}

async function fetchJson(url) {
    const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
    if (!response.ok) return null;
    const body = await response.clone().json();
    return body?.ok ? { body, response } : null;
}

async function prefetchOnshape(item, url) {
    const doc = await fetchJson(url);
    if (!doc || !doc.body.tabs?.length) return;
    await keep(item, url, doc.response);
    // Every Part Studio and Assembly (the only tabs the document answer
    // lists), the one the card opens on first, as onshape_plugin.js picks it.
    // One at a time, so the reads the site makes of Onshape for the next
    // project never crowd out those for the one on screen.
    const { tabs, start } = doc.body;
    const first = tabs.find((t) => t.id === start) || tabs[0];
    for (const tab of [first, ...tabs.filter((t) => t !== first)]) {
        try {
            const parts = await fetchJson(tab.url);
            // A tab with parts Onshape was slow on is fetched again by the card.
            if (parts && !parts.body.pending) await keep(item, tab.url, parts.response);
        } catch { /* the card fetches this tab itself */ }
    }
}

function canMesh() {
    const { deviceMemory, hardwareConcurrency } = navigator;
    return deviceMemory >= MESH_MEMORY_GB && hardwareConcurrency >= MESH_CORES;
}

// Opens the file as its card will, so OpenCascade's meshes are made now and
// kept by unc. Only the MESHED formats, and the model a zip opens on.
// Notes a file it opened, so it is only meshed once.
async function mesh(item, url, buffer) {
    const { uncFor } = await import('./cad.js');
    // Its OpenCascade base is the cards', which unc's keys include.
    // Everything it makes is kept, however quick: the point is the next page.
    const unc = uncFor(document.getElementById('rv-prefetch'), { slow: 0 });
    const name = fileName(url);
    const format = unc.formatOf(name)?.id;
    const before = new Set(await meshKeys());
    const stop = new AbortController();
    try {
        if (MESHED.includes(format)) {
            await unc.open(buffer, { name, signal: stop.signal });
        } else if (format === 'zip') {
            const archive = await unc.open(buffer, { name, format: 'zip', signal: stop.signal });
            const first = archive.suggested;
            if (first && MESHED.includes(first.format?.id)) await first.open({ signal: stop.signal });
        } else {
            return;
        }
    } finally {
        // Ends the workers it started.
        stop.abort();
    }
    // unc writes what it keeps after handing the design back: wait for the
    // store to settle, then own what is new.
    let keys = await meshKeys();
    for (let tries = 0; tries < 10; tries++) {
        await new Promise((resolve) => setTimeout(resolve, 1000));
        const now = await meshKeys();
        if (now.length === keys.length) break;
        keys = now;
    }
    const made = keys.filter((key) => !before.has(key));
    record(item, (entry) => {
        entry.meshes = [...new Set([...entry.meshes, ...made])];
        entry.meshed = [...new Set([...(entry.meshed || []), absolute(url)])];
    });
}

async function prefetchFile(item, url) {
    let buffer = await cachedBuffer(url);
    if (!buffer) {
        const head = await fetch(url, { method: 'HEAD', credentials: 'same-origin' });
        const bytes = Number(head.headers.get('Content-Length')) || 0;
        if (!head.ok || !bytes || bytes > MOST_BYTES) return;
        const response = await fetch(url, { credentials: 'same-origin' });
        if (!response.ok) return;
        await keep(item, url, response.clone());
        buffer = await response.arrayBuffer();
    }
    // Each file once per ship: a ship can have its editor file and a STEP
    // file from Printables to mesh.
    if (canMesh() && document.visibilityState === 'visible' && !readManifest()[item]?.meshed?.includes(absolute(url))) {
        await mesh(item, url, buffer);
    }
}

function whenQuiet(run) {
    const later = () => setTimeout(() => {
        if ('requestIdleCallback' in window) window.requestIdleCallback(run, { timeout: 10000 });
        else run();
    }, DELAY_MS);
    if (document.readyState === 'complete') later();
    else window.addEventListener('load', later, { once: true });
}

// Clears out what no ship on this page needs, then fetches ahead for the next
// one once the page has loaded and gone quiet.
// The project's own file first, then the STEP file it uploaded from
// Printables (printables), one after the other.
export function start() {
    const { item, next, onshape, file, printables } = settings();
    const keepers = [item, next].filter(Boolean);
    const cleared = purge(keepers);
    if (!next || !(onshape || file || printables)) return;
    const quietly = (work) => work().catch(() => { /* the card will fetch it itself */ });
    whenQuiet(() => {
        cleared
            .then(() => quietly(() => (onshape ? prefetchOnshape(next, onshape) : file ? prefetchFile(next, file) : Promise.resolve())))
            .then(() => printables && quietly(() => prefetchFile(next, printables)));
    });
}
