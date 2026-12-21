import { readBrepHistory } from './fusion_brep.js';

// Keeps Fusion B-rep histories (fusion_brep.js) off the page's own thread: a
// big one takes seconds to read and each state a while to mesh, and the
// timeline should stay draggable meanwhile. Each history is loaded once,
// under a key, then asked for one state's bodies at a time.
const histories = new Map();

onmessage = ({ data }) => {
    const { id, kind, key } = data;
    try {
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
