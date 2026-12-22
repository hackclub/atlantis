import { FREECAD } from '@arcaege/caca';
import { showCard } from './cad.js';

// The FreeCAD preview card on the review pages (root/_rv_freecad.html). A
// .FCStd holds exact shapes and no display meshes, so unc has OpenCascade
// triangulate them, from the card's data-occt-base. It is only fetched (about
// 7.6 MB, cached after) once a reviewer opens a FreeCAD card.
export const init = (card) => showCard(card, FREECAD, 'freecad');
