
// Reads a Fusion file's exact geometry (fusion_brep.js) off the page's own
// thread, so that the preview stays responsive while it works: given the
// .smbh file's bytes, it posts back every body's triangles and faces.

// The readers wait for their WebAssembly module to load (cad_kernels.js),
// so they are imported here rather than at the top: a module worker still
// loading its imports drops the messages it is sent meanwhile, and the
// first ask would never be answered. The handler is set at once instead,
// and each message waits for them, in the order they came.
const reader = import('./fusion_brep.js');

onmessage = async ({ data }) => {
    try {
        const { readBrepBodies } = await reader;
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
