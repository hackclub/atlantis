import { featureNames, partitionTransmits, readHistory } from './parasolid_format.js';
import { meshBodies } from './parasolid_brep.js';

// Keeps a SolidWorks part's Parasolid history (parasolid_format.js) off the
// page's own thread: reading it takes a moment and meshing a state can take
// seconds, and the timeline should stay draggable meanwhile.
let states = null;

onmessage = async ({ data }) => {
    const { id, kind } = data;
    try {
        if (kind === 'load') {
            const transmits = await partitionTransmits(new Uint8Array(data.bytes));
            states = transmits.length ? readHistory(transmits[0], transmits[1]) : null;
            postMessage({ id, names: states ? states.map((state) => featureNames(state.nodes)) : null });
            return;
        }
        if (kind === 'state') {
            if (!states?.[data.index]) throw new Error('no such state');
            const transfer = [];
            const bodies = meshBodies(states[data.index].nodes).map(({ triangles, normals, faceStarts }) => {
                transfer.push(triangles.buffer, normals.buffer, faceStarts.buffer);
                return { triangles, normals, faceStarts };
            });
            postMessage({ id, bodies }, transfer);
        }
    } catch (error) {
        postMessage({ id, error: String(error?.message || error) });
    }
};
