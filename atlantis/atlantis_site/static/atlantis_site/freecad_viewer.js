import { init as start } from './fusion_viewer.js';
import { readFreeCADFile } from './freecad_format.js';

// The FreeCAD preview card on the review pages (root/_rv_freecad.html). It is
// the Fusion viewer (fusion_viewer.js) fed by a FreeCAD reader: the same
// browser, timeline, measuring, move gizmo and ViewCube.
//
// A .FCStd holds exact shapes (OpenCascade BREP) and no display meshes, so
// the faces are triangulated in the browser by OpenCascade itself, compiled
// to WebAssembly (occt-import-js). It runs in a worker so the page stays
// responsive, and it is only fetched (about 7.6 MB, cached after) once a
// reviewer opens a FreeCAD card.

// A worker built from text, since a worker's script must be same-origin; it
// loads occt-import-js from `base` (the card's data-occt-base) and meshes one
// BREP, STEP or IGES file per message. Also used for those in the zip pane.
export function mesher(base) {
    const source = `
        importScripts(${JSON.stringify(`${base}occt-import-js.js`)});
        const ready = occtimportjs({ locateFile: (name) => ${JSON.stringify(base)} + name });
        // FreeCAD's own defaults: 0.2% of the size, and about 28 degrees.
        const params = { linearDeflectionType: 'bounding_box_ratio', linearDeflection: 0.002, angularDeflection: 0.5 };
        onmessage = async ({ data }) => {
            try {
                const occt = await ready;
                const read = { step: occt.ReadStepFile, iges: occt.ReadIgesFile }[data.format] || occt.ReadBrepFile;
                const result = read(new Uint8Array(data.bytes), params);
                if (!result.success) throw new Error("it holds no shape this preview can read");
                const meshes = result.meshes.map((mesh) => ({
                    position: Float32Array.from(mesh.attributes.position.array),
                    normal: mesh.attributes.normal ? Float32Array.from(mesh.attributes.normal.array) : null,
                    index: Uint32Array.from(mesh.index.array),
                    faces: mesh.brep_faces.map((face) => [face.first, face.last]),
                    // A STEP file names its parts and may colour them.
                    name: mesh.name || '',
                    color: mesh.color || null,
                    faceColors: mesh.brep_faces.map((face) => face.color || null),
                }));
                const buffers = meshes.flatMap((m) => [m.position.buffer, m.index.buffer, ...(m.normal ? [m.normal.buffer] : [])]);
                // A STEP file's assembly tree: names, and which meshes each holds.
                postMessage({ id: data.id, meshes, root: result.root || null }, buffers);
            } catch (error) {
                postMessage({ id: data.id, error: String((error && error.message) || error) });
            }
        };`;
    const url = URL.createObjectURL(new Blob([source], { type: 'text/javascript' }));
    const worker = new Worker(url);
    URL.revokeObjectURL(url);
    const waiting = new Map();
    let next = 0;
    let broken = null;
    const fail = (error) => {
        broken = error;
        for (const { reject } of waiting.values()) reject(error);
        waiting.clear();
    };
    worker.onmessage = ({ data }) => {
        const job = waiting.get(data.id);
        waiting.delete(data.id);
        if (!job) return;
        if (data.error) job.reject(new Error(data.error));
        else job.resolve(Object.assign(data.meshes, { root: data.root }));
    };
    // A script or WebAssembly file that won't load stops every job.
    worker.onerror = (event) => { event.preventDefault(); fail(new Error("the shape reader couldn't load")); };
    return {
        // `format` is 'brep' (FreeCAD's shapes) or 'step'.
        mesh(bytes, format = 'brep') {
            if (broken) return Promise.reject(broken);
            const id = next++;
            const copy = bytes.slice().buffer;
            return new Promise((resolve, reject) => {
                waiting.set(id, { resolve, reject });
                worker.postMessage({ id, bytes: copy, format }, [copy]);
            });
        },
        // Jobs still waiting fail, so nothing waits on them forever.
        stop() { worker.terminate(); fail(new Error('the shape reader was stopped')); },
    };
}

const FREECAD = {
    name: 'FreeCAD',
    properties: true,
    // FreeCAD saves every shape exactly, so all of it can be drawn; only a
    // body left out to save time, or saved in binary, has no preview.
    hiddenNote: (label) => `${label}: hidden when saved, or too large to preview.`,
    noTimeline: 'No features: no history saved.',
    history: (count) => (count ? `${count} feature${count === 1 ? '' : 's'}` : 'no features'),
    featureNote: () => 'Read-only, as saved in the file.',
};

// `extra` overrides any of FREECAD's fields, as the zip pane does with load.
export function init(card, extra = {}) {
    let worker = null;
    return start(card, {
        ...FREECAD,
        async read(buffer, status) {
            worker = mesher(card.dataset.occtBase);
            let design;
            try {
                design = await readFreeCADFile(buffer, (bytes) => worker.mesh(bytes), { status, sibling: extra.sibling || null });
            } finally {
                worker.stop();
            }
            // Rolling the timeline back meshes the features' own shapes, in
            // a mesher started when it's first needed and stopped once it has
            // been idle a while.
            if (design.rollbackWith) {
                let rolling = null;
                let idle = null;
                let busy = 0;
                const meshWith = (bytes) => {
                    clearTimeout(idle);
                    rolling ||= mesher(card.dataset.occtBase);
                    busy++;
                    const job = rolling.mesh(bytes);
                    const done = () => {
                        busy--;
                        if (busy) return;
                        clearTimeout(idle);
                        idle = setTimeout(() => { rolling?.stop(); rolling = null; }, 60000);
                    };
                    job.then(done, done);
                    return job;
                };
                design.dispose = () => { clearTimeout(idle); rolling?.stop(); rolling = null; };
                design.rollback = (count) => design.rollbackWith(count, meshWith);
                // Fusion's marker rebuilds the model as it is dragged; the
                // shapes FreeCAD saved can be drawn as quickly.
                design.rollbackLive = true;
            }
            return design;
        },
        ...extra,
    });
}
