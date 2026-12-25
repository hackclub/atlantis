import { createUnc, ready } from '@arcaege/unc';
import { mount } from '@arcaege/caca';
import { icons } from './cad_icons.js';
import { onshape } from './onshape_plugin.js';
import { cachedBuffer, fileName, remembering } from './prefetch.js';

// The CAD cards on the review pages. The files are read by unc
// (https://github.com/ArcaEge/unc) and drawn by caca's viewer
// (https://github.com/ArcaEge/caca), both node packages. What is here is what
// belongs to this site: where a card's file comes from, its summary line, and
// the viewer's icons and colours (cad_icons.js, review.css). Onshape documents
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

// Shows a card's uploaded design (root/_rv_cad_viewer.html), read as `format`.
// `app` is what the viewer says about the program it comes from.
export function showCard(card, app, format) {
    const summary = card.querySelector('[data-fusion-summary]');
    return mount(card.querySelector('[data-cad-viewer]'), {
        app,
        icons,
        open: async (options) => {
            const { source, name } = await sourceOf(card.dataset.fusionUrl);
            return uncFor(card).open(source, { ...options, format, ...(name ? { name } : {}) });
        },
        onSummary: (text) => { summary.textContent = text; },
    });
}
