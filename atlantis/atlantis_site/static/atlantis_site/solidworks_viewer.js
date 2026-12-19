import { init as start } from './fusion_viewer.js';
import { readSolidWorksFile } from './solidworks_format.js';

// The SolidWorks preview card on the review pages (root/_rv_solidworks.html),
// also used for parts in the zip pane. It is the Fusion viewer
// (fusion_viewer.js) fed by a SolidWorks reader: the same browser, history,
// measuring, move gizmo and ViewCube.
//
// A part is drawn from the meshes SolidWorks saves in it for display, and
// its history from the list of features and dimensions it also saves. What
// each feature's dialog holds (end conditions, directions, which sketch it
// used) is in SolidWorks' own closed records, so the history shows names and
// dimensions only.

const SOLIDWORKS = {
    name: 'SolidWorks',
    hiddenNote: (label) => `${label} isn't in the part's display data. Open the file in SolidWorks to see it.`,
    noTimeline: 'No features: this part has no feature list saved with it.',
    history: (count) => (count ? `${count} feature${count === 1 ? '' : 's'}` : 'no features'),
    featureNote: () => 'Names and dimensions as saved in the file. The other settings of a feature are only readable in SolidWorks.',
};

// `extra` overrides any of SOLIDWORKS's fields, as the zip pane does with load.
export function init(card, extra = {}) {
    return start(card, {
        ...SOLIDWORKS,
        read: (buffer) => readSolidWorksFile(buffer),
        ...extra,
    });
}
