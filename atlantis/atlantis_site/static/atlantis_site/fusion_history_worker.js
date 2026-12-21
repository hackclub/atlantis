
// Keeps Fusion B-rep histories (fusion_brep.js) off the page's own thread: a
// big one takes seconds to read and each state a while to mesh, and the
// timeline should stay draggable meanwhile. Each history is loaded once,
// under a key, then asked for one state's bodies at a time.

// The readers wait for their WebAssembly module to load (cad_kernels.js),
// so they are imported here rather than at the top: a module worker still
// loading its imports drops the messages it is sent meanwhile, and the
// first ask would never be answered. The handler is set at once instead,
// and each message waits for them, in the order they came.
const reader = import('./fusion_brep.js');
const histories = new Map();

onmessage = async ({ data }) => {
    const { id, kind, key } = data;
    try {
        const { readBrepHistory } = await reader;
        if (kind === 'load') {
            const at = readBrepHistory(new Uint8Array(data.bytes));
            if (at) histories.set(key, at);
            postMessage({ id, states: at ? at.states : null });
            return;
        }
        if (kind === 'state') {
            const at = histories.get(key);
            if (!at) throw new Error('no such history');
            // Copies, since the history keeps its own for the next ask.
            const transfer = [];
            const bodies = at(data.number).map((body) => {
                if (!body) return null;
                const out = { ...body };
                for (const name of ['triangles', 'normals', 'faceStarts', 'edges', 'edgeStarts']) {
                    if (ArrayBuffer.isView(body[name])) {
                        out[name] = body[name].slice();
                        transfer.push(out[name].buffer);
                    }
                }
                return out;
            });
            postMessage({ id, bodies }, transfer);
        }
    } catch (error) {
        postMessage({ id, error: String(error?.message || error) });
    }
};
