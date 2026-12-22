import { createUnc, ready } from '@arcaege/unc';
import { onshape } from './onshape_plugin.js';

// Everything the CAD cards on the review pages know about files comes from
// unc (https://github.com/ArcaEge/unc): it fetches and reads them, works out
// assemblies, rolls timelines back and measures. The viewers here draw what it
// gives and word it. Onshape documents come from this site's own API, so they
// are a plugin of ours (onshape_plugin.js).

// The geometry module, loaded before any viewer starts, so that a card says
// the viewer couldn't load when it doesn't.
await ready();

// unc for a card. `data-occt-base` on the card is where OpenCascade is served
// from, for FreeCAD, STEP, IGES and BREP files.
export function uncFor(card) {
    return createUnc({ plugins: [onshape], ...(card.dataset.occtBase ? { occtBase: card.dataset.occtBase } : {}) });
}

const megabytes = (bytes) => `${(bytes / 1048576).toFixed(1)} MB`;

// What a viewer says while a file is opening, from unc's progress.
export function progressText(event) {
    switch (event.stage) {
        case 'downloading': return `Downloading ${megabytes(event.received)}${event.total ? ` of ${megabytes(event.total)}` : ''}…`;
        case 'unpacking': return event.what === 'parts' ? 'Unpacking the parts…' : 'Unpacking…';
        case 'asking': return `${event.slow ? 'Still reading' : 'Reading'} ${event.name}…`;
        case 'placing': return event.name ? `Placing ${event.name}…` : `Placing parts (${event.done} of ${event.total})…`;
        case 'meshing': return `Meshing ${event.name} (${event.done} of ${event.total})…`;
        default: return event.what === 'assembly' ? 'Reading the assembly…' : 'Reading the design…';
    }
}
