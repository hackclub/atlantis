// Draws Fusion bodies from their exact geometry (B-rep), for the bodies a
// design file has no display mesh of: Fusion saves meshes only for what was
// shown, but every body's B-rep is in Breps.BlobParts, and for rolling a
// design back along its timeline.
//
// The .smbh file there is Autodesk ShapeManager's binary format (an ACIS
// SAB file). The WebAssembly module reads it (cad_kernels/src/brep.rs):
// its records, the modelling kernel's own undo history after them, and
// each body's lumps, shells, faces, loops and edges, meshed on the faces'
// planes, cylinders and cones, spheres, tori and B-spline surfaces.

import kernels from './cad_kernels.js';

// ---------- bodies ----------

// The WebAssembly module reads the file (cad_kernels/src/brep.rs): its
// records stay there, in a few flat arrays, which keeps a big design's
// history to a fraction of the memory.

// Every body of the saved design, in Fusion's order (Body1 first), each as
// the display bodies are: non-indexed triangles with normals, where each
// face's triangles start (`faceStarts`), and its edges as line segments
// (`edges`, one curve per `edgeStarts` entry). A body some later feature
// used up comes back as null.
export function readBrepBodies(bytes) {
    const file = kernels.openSab(bytes);
    try {
        return kernels.sabBodies(file, null);
    } finally {
        kernels.closeSab(file);
    }
}

// Once a history is no longer held, the module forgets its file.
const forgetFile = new FinalizationRegistry((file) => kernels.closeSab(file));

// The design's bodies as they stood at each step of its timeline, from the
// kernel's own history in the file: a function of a state number that gives
// that state's bodies (as readBrepBodies does, each also saying which of
// the finished model's bodies it is, as `finished`), or null without a
// history.
export function readBrepHistory(bytes) {
    const file = kernels.openSab(bytes);
    const states = kernels.sabStates(file);
    if (!states || !states.length) {
        kernels.closeSab(file);
        return null;
    }
    const cache = new Map();
    const at = (number) => {
        if (!cache.has(number)) cache.set(number, kernels.sabBodies(file, number));
        return cache.get(number);
    };
    at.states = states;
    forgetFile.register(at, file);
    return at;
}
