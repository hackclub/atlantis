import { showFiles, sourceOf, uncFor } from './cad.js';

// The Printables files card on the review pages
// (root/_rv_printables_files.html): the owner's uploaded copies of the STEP,
// STL and 3MF files on their Printables page, listed and previewed by caca's
// file viewer as the zip card shows an archive's files. Each file is fetched
// when it is picked, from the copy fetched ahead (prefetch.js) when there is
// one, and a STEP file meshed ahead is found again by unc's `remember`.
//
// Every file on the Printables page is listed with a badge saying what the
// owner has uploaded of it. Only a copy that matches (or couldn't be
// rechecked) has a URL; every other file goes to caca as `encrypted`, the
// one kind of file caca lists without letting it be picked, and its row is
// then greyed out and relabelled.

const STEP = /\.(step|stp)$/i;

const BADGES = {
    matches: ['rv-chip-good', 'matches', 'Its ETag is the one Printables gives this file now'],
    unchecked: ['rv-chip-quiet', 'not rechecked', "Printables couldn't be reached to recheck it"],
    stale: ['rv-chip-bad', 'no longer matches', "The file has changed or gone on Printables since the owner uploaded it, so it can't be opened"],
    missing: ['rv-chip-quiet', 'not uploaded', "The owner hasn't uploaded this file"],
    no_etag: ['rv-chip-quiet', 'no ETag', 'Printables gives no ETag for this older file, so no copy of it can be matched'],
    unsupported: ['rv-chip-quiet', 'unsupported', 'Only STEP, STL and 3MF files are uploaded here'],
};

// A file row's path in the tree: the folders it sits in, then its name.
function pathOf(row) {
    const parts = [row.querySelector('.cad-files-name').textContent];
    for (let folder = row.closest('.cad-files-folder'); folder; folder = folder.parentElement.closest('.cad-files-folder')) {
        parts.unshift(folder.querySelector(':scope > summary .cad-files-name').textContent);
    }
    return parts.join('/');
}

// A row of the tree, or of the sidebar's key files and search results in full
// page, whose title is the path without the folder all the files share.
function fileOf(row, byPath) {
    if (row.classList.contains('cad-files-file')) return byPath.get(pathOf(row));
    return [...byPath.values()].find((file) => file.path === row.title || file.path.endsWith(`/${row.title}`));
}

function badge(host, byPath) {
    host.querySelectorAll(':is(.cad-files-file, .cad-files-key):not([data-badged])').forEach((row) => {
        const file = fileOf(row, byPath);
        if (!file) return;
        row.dataset.badged = '1';
        const [tone, text, title] = BADGES[file.state];
        const chip = Object.assign(document.createElement('span'), { className: `rv-chip ${tone}`, textContent: text, title });
        const size = row.querySelector('.cad-files-size');
        row.insertBefore(chip, size);
        if (!file.url) {
            row.querySelector('.cad-files-tag.is-muted')?.remove();
            row.classList.add('is-off');
            row.setAttribute('aria-disabled', 'true');
            row.title = title;
        }
    });
}

export function init(card) {
    if (card.dataset.zipStarted) return;
    card.dataset.zipStarted = '1';
    const statusLine = card.querySelector('[data-zip-status]');
    const summary = card.querySelector('[data-zip-summary]');
    const files = JSON.parse(card.querySelector('#printablesViewable').textContent);
    const unc = uncFor(card);

    const entries = files.map((file) => {
        const name = file.path.split('/').pop();
        let bytes = null;
        const buffer = () => {
            bytes ??= sourceOf(file.url).then(async ({ source }) => (
                typeof source === 'string' ? (await fetch(source, { credentials: 'same-origin' })).arrayBuffer() : source
            ));
            return bytes;
        };
        return {
            path: file.path,
            name,
            size: file.size,
            encrypted: !file.url,
            format: unc.formatOf(name),
            bytes: buffer,
            open: async (options = {}) => unc.open(await buffer(), { name, ...options }),
        };
    });
    const openable = entries.filter((entry) => !entry.encrypted);
    const suggested = openable.find((entry) => STEP.test(entry.name)) || openable[0] || null;
    const host = card.querySelector('[data-zip-files]');
    statusLine.hidden = true;
    summary.textContent = showFiles(host, { entries, suggested }).summary;

    // caca fills a closed folder only when it is opened, and draws the
    // sidebar's rows again for each search and tab.
    const byPath = new Map(files.map((file) => [file.path, file]));
    badge(host, byPath);
    new MutationObserver(() => badge(host, byPath)).observe(host, { childList: true, subtree: true });
}
