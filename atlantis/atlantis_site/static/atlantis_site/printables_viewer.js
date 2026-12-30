import { mountFiles } from '@arcaege/caca';
import { sourceOf, uncFor } from './cad.js';
import { icons } from './cad_icons.js';

// The Printables files card on the review pages
// (root/_rv_printables_files.html): the owner's uploaded copies of the STEP,
// STL and 3MF files on their Printables page, listed and previewed by caca's
// file viewer as the zip card shows an archive's files. Each file is fetched
// when it is picked, from the copy fetched ahead (prefetch.js) when there is
// one, and a STEP file meshed ahead is found again by unc's `remember`.

const STEP = /\.(step|stp)$/i;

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
            encrypted: false,
            format: unc.formatOf(name),
            bytes: buffer,
            open: async (options = {}) => unc.open(await buffer(), { name, ...options }),
        };
    });
    const suggested = entries.find((entry) => STEP.test(entry.name)) || entries[0] || null;
    statusLine.hidden = true;
    summary.textContent = mountFiles(card.querySelector('[data-zip-files]'), { entries, suggested }, { icons }).summary;
}
