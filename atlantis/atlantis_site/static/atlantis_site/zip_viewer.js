import { mountFiles, progressText, showText, sizeText } from '@arcaege/caca';
import { fullPageFiles, sourceOf, uncFor } from './cad.js';
import { icons } from './cad_icons.js';

// The project files card on the review pages (root/_rv_zip.html), for a
// project uploaded as a .zip: the archive's folders and files, and a preview
// of any of them that caca can show.

// Above this the archive waits for a click: the whole file has to come down
// to read even its list of contents.
const ASK_ABOVE = 100 * 1048576;

export function init(card) {
    if (card.dataset.zipStarted) return;
    card.dataset.zipStarted = '1';
    const statusLine = card.querySelector('[data-zip-status]');
    const summary = card.querySelector('[data-zip-summary]');
    const status = (text) => { statusLine.hidden = !text; showText(statusLine, text); };

    const unc = uncFor(card);
    const url = card.dataset.zipUrl;
    status('Checking the archive…');
    // A copy fetched ahead (prefetch.js) is never over ASK_ABOVE.
    sourceOf(url)
        .then(({ source, name }) => Promise.all([source, name, source === url ? unc.sizeOf(url) : 0]))
        .then(([source, name, bytes]) => {
            const onProgress = (event) => status(event.stage === 'reading' ? 'Reading the archive…' : progressText(event));
            const fetchIt = () => unc.open(source, { format: 'zip', onProgress, ...(name ? { name } : {}) }).then((archive) => {
                status('');
                const host = card.querySelector('[data-zip-files]');
                summary.textContent = mountFiles(host, archive, { icons }).summary;
                fullPageFiles(host);
            });
            if (bytes <= ASK_ABOVE) return fetchIt();
            status('');
            summary.textContent = `${sizeText(bytes)} archive, loads on request`;
            const ask = document.createElement('button');
            ask.className = 'rv-zip-load';
            ask.textContent = `Load the archive (${sizeText(bytes)})`;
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
