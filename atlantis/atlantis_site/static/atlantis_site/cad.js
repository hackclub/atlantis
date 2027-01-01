import { createUnc, ready } from '@arcaege/unc';
import { mount, mountFiles } from '@arcaege/caca';
import { resizable } from './file_list.js';
import { onshape } from './onshape_plugin.js';
import { cachedBuffer, fileName, remembering } from './prefetch.js';

// The CAD cards on the review pages. The files are read by unc
// (https://github.com/ArcaEge/unc) and drawn by caca's viewer
// (https://github.com/ArcaEge/caca), both node packages. What is here is what
// belongs to this site: where a card's file comes from, its summary line, and
// the viewer's colours (review.css). Onshape documents
// come from this site's own API, so they are a plugin of ours
// (onshape_plugin.js).

// The geometry module, loaded before any viewer starts, so that a card says
// the viewer couldn't load when it doesn't.
await ready();

// unc for a card. `data-occt-base` on the card is where OpenCascade is served
// from, for FreeCAD, STEP, IGES and BREP files. `remember` has unc look for
// (and keep) OpenCascade's meshes on disk: on for a ship whose meshes were
// made ahead (prefetch.js), which deletes them once they are done with.
export function uncFor(card, remember = remembering()) {
    return createUnc({ plugins: [onshape], remember, ...(card?.dataset.occtBase ? { occtBase: card.dataset.occtBase } : {}) });
}

// The card's file: the copy fetched ahead, when there is one, or its address.
export async function sourceOf(url) {
    const buffer = await cachedBuffer(url);
    return buffer ? { source: buffer, name: fileName(url) } : { source: url };
}

// Markdown files the list looks through for Onshape links, as many as caca's
// page looks through in dropped files.
const NOTES = 500;

// Lists a card's files (caca's mountFiles) in `host`, with caca's search box,
// Key files and All files tabs, and resizable edge (file_list.js). Those only
// show in full page, where the list goes beside the preview as a sidebar, as
// caca's own page lays them out (the rv-files-full rules in review.css); in
// the card the list is the plain tree above the preview. Each preview is a
// viewer of its own, so full page is carried over to the next file picked,
// and only ends when someone leaves it: with the viewer's button or key, or
// with Esc or the sidebar's button while the file on show isn't a design.
// Returns what mountFiles does.
export function showFiles(host, collection) {
    const list = mountFiles(host, collection, { keyFiles: { notes: NOTES } });
    const box = host.querySelector('.cad-files');
    const preview = box.querySelector('.cad-files-preview');
    const pane = box.querySelector('.cad-files-pane');
    const exit = document.createElement('button');
    exit.type = 'button';
    exit.className = 'rv-files-exit';
    exit.textContent = 'Exit full page (Esc)';
    pane.prepend(exit);
    resizable(box);

    // The tabs caca's page starts on, for full page; the card has the tree.
    const tabs = [...box.querySelectorAll('.cad-files-tab')];
    const start = tabs.find((tab) => tab.getAttribute('aria-selected') === 'true');
    const search = box.querySelector('.cad-files-search input');
    const toTree = () => {
        if (search?.value) {
            search.value = '';
            search.dispatchEvent(new Event('input'));
        }
        tabs[1]?.click();
    };
    toTree();

    let full = false;
    let frame = null;
    const set = (on) => {
        full = on;
        box.classList.toggle('rv-files-full', on);
        document.documentElement.classList.toggle('cad-locked', on);
        if (on) start?.click(); else toTree();
    };
    // A board's viewer has no data attribute on its button.
    const fullButton = (of) => of.querySelector('[data-cad-full]')
        ?? [...of.querySelectorAll('button.cad-tool[aria-pressed]')].find((button) => /full page/i.test(button.textContent));
    const check = () => {
        const now = preview.querySelector('.cad');
        const on = Boolean(now?.classList.contains('is-fullpage'));
        if (now && now === frame && !on && full) {
            set(false);
        } else if (on && !full) {
            set(true);
        } else if (now && now !== frame && !on && full) {
            fullButton(now)?.click();
        }
        frame = now;
        // A viewer taken down lets go of the page's scrolling.
        if (full) document.documentElement.classList.add('cad-locked');
    };
    new MutationObserver(check).observe(preview, { subtree: true, childList: true, attributes: true, attributeFilter: ['class'] });
    exit.addEventListener('click', () => set(false));
    // With a design on show, its viewer has Esc.
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape' || !full || preview.querySelector('.cad') || /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)) return;
        event.preventDefault();
        set(false);
    }, true);
    return list;
}

// Shows a card's uploaded design (root/_rv_cad_viewer.html), read as `format`.
// `app` is what the viewer says about the program it comes from.
export function showCard(card, app, format) {
    const summary = card.querySelector('[data-fusion-summary]');
    return mount(card.querySelector('[data-cad-viewer]'), {
        app,
        open: async (options) => {
            const { source, name } = await sourceOf(card.dataset.fusionUrl);
            return uncFor(card).open(source, { ...options, format, ...(name ? { name } : {}) });
        },
        onSummary: (text) => { summary.textContent = text; },
    });
}
