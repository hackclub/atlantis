import { init as start } from './fusion_viewer.js';

// The FreeCAD preview card on the review pages (root/_rv_freecad.html). It is
// the Fusion viewer (fusion_viewer.js) with FreeCAD's words: the same
// browser, timeline, measuring, move gizmo and ViewCube.
//
// A .FCStd holds exact shapes and no display meshes, so unc has OpenCascade
// triangulate them, from the card's data-occt-base. It is only fetched (about
// 7.6 MB, cached after) once a reviewer opens a FreeCAD card.

export const FREECAD = {
    name: 'FreeCAD',
    format: 'freecad',
    properties: true,
    // FreeCAD saves every shape exactly, so all of it can be drawn; only a
    // body left out to save time, or saved in binary, has no preview.
    hiddenNote: (label) => `${label}: hidden when saved, or too large to preview.`,
    noTimeline: 'No features: no history saved.',
    history: (count) => (count ? `${count} feature${count === 1 ? '' : 's'}` : 'no features'),
    featureNote: () => 'Read-only, as saved in the file.',
};

export const init = (card) => start(card, FREECAD);
