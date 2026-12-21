import { readBrepBodies } from './fusion_brep.js';

// Reads a Fusion file's exact geometry (fusion_brep.js) off the page's own
// thread, so that the preview stays responsive while it works: given the
// .smbh file's bytes, it posts back every body's triangles and faces.
onmessage = ({ data }) => {
    try {
        const bodies = readBrepBodies(new Uint8Array(data));
        const transfer = [];
        for (const body of bodies) {
            if (!body) continue;
            for (const key of ['triangles', 'normals', 'faceStarts', 'edges', 'edgeStarts']) {
                if (ArrayBuffer.isView(body[key])) transfer.push(body[key].buffer);
            }
        }
        postMessage({ bodies }, transfer);
    } catch (error) {
        postMessage({ error: String(error?.message || error) });
    }
};
