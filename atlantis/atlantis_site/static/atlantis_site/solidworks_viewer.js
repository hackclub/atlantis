import { init as start } from './fusion_viewer.js';
import { readSolidWorksFile } from './solidworks_format.js';

// The SolidWorks preview card on the review pages (root/_rv_solidworks.html),
// also used for parts and assemblies in the zip pane. It is the Fusion
// viewer (fusion_viewer.js) fed by a SolidWorks reader: the same browser,
// history, measuring, move gizmo and ViewCube.
//
// A part is drawn from the meshes SolidWorks saves in it for display, and
// its history from the list of features and dimensions it also saves. An
// assembly saves a copy of each part's meshes and where the part sits, so it
// needs no part files; where they are beside it (in a zip), each part's own
// face colours are used. What each feature's dialog holds (end conditions,
// directions, which sketch it used) is in SolidWorks' own closed records, so
// the history shows names and dimensions only.

const SOLIDWORKS = {
    name: 'SolidWorks',
    hiddenNote: (label) => `${label} isn't in the file's display data, or its place in the assembly couldn't be read. Open the file in SolidWorks to see it.`,
    noTimeline: 'No features: this file has no feature list saved with it.',
    history: (count) => (count ? `${count} feature${count === 1 ? '' : 's'}` : 'no features'),
    featureNote: () => 'Names and dimensions as saved in the file. The other settings of a feature are only readable in SolidWorks.',
};

// `extra` overrides any of SOLIDWORKS's fields, as the zip pane does with
// load; its `sibling(fileName)`, where given, finds a file beside this one,
// which an assembly uses for its parts' colours.
export function init(card, extra = {}) {
    return start(card, {
        ...SOLIDWORKS,
        read: (buffer, status) => readSolidWorksFile(buffer, { part: extra.sibling || null, status: status || (() => {}) }),
        ...extra,
    });
}
