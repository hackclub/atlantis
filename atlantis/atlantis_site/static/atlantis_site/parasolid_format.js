// Reads Parasolid's neutral binary transmits (the kernel SolidWorks builds
// its parts in) and the history SolidWorks keeps beside them, so the
// timeline can show a part's bodies as they were after each feature.
//
// SolidWorks keeps a part's kernel state as a "partition" transmit, which
// holds the finished bodies, and a "deltas" transmit. The deltas are a chain
// of marks, newest first, each with the changes that take the partition from
// that mark back to the one before: nodes to add, nodes to remove, and nodes
// to put back as they were. Replaying the chain gives every stored state.
//
// The WebAssembly module reads the transmits and meshes each state's bodies
// from their exact shapes (ps.rs, through cad_kernels.js); this unpacks the
// transmits from SolidWorks' frames and names the states.

import { BASE_SCHEMA } from './parasolid_schema.js';
import kernels from './cad_kernels.js';

// The base schema as the module takes it: a type a line, its number first.
let schema = null;
const schemaText = () => (schema ??= Object.entries(BASE_SCHEMA).map(([number, text]) => `${number} ${text}`).join('\n'));

// Every state the history keeps, oldest first (the last is the partition
// itself): `names` holds each state's feature names, and `state(index)`
// meshes that state's bodies as { body, triangles, normals, faceStarts,
// faceIds, approximate }.
export function readHistory(partition, deltas) {
    const { file, states } = kernels.openParasolid(partition, deltas, schemaText());
    return {
        names: states.map(featureNames),
        state: (index) => {
            if (!(index >= 0 && index < states.length)) throw new Error('no such state');
            return kernels.parasolidBodies(file, index);
        },
    };
}

// ---------- SolidWorks' frames ----------

const FRAME = [0x23, 0x1d, 0xd5, 0x71, 0xda, 0x81, 0x48, 0xa2, 0xa8, 0x58, 0x98, 0xb2, 0x1b, 0x89, 0xef, 0x99];

async function inflate(bytes) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
}

// The transmits in one of SolidWorks' partition streams. Each is framed by
// its size, a fixed GUID and zlib chunks, then eight zero bytes.
export async function partitionTransmits(stream) {
    const view = new DataView(stream.buffer, stream.byteOffset, stream.byteLength);
    const out = [];
    for (let at = 0; at + 20 <= stream.length;) {
        const size = view.getUint32(at, true);
        if (!FRAME.every((b, k) => stream[at + 4 + k] === b)) break;
        const end = at + 4 + size;
        if (end > stream.length) break;
        const chunks = [];
        for (let p = at + 20; p + 8 <= end - 8;) {
            const packed = view.getUint32(p + 4, true);
            chunks.push(await inflate(stream.subarray(p + 8, p + 8 + packed)));
            p += 8 + packed;
        }
        const total = chunks.reduce((sum, c) => sum + c.length, 0);
        const joined = new Uint8Array(total);
        let k = 0;
        for (const c of chunks) {
            joined.set(c, k);
            k += c.length;
        }
        out.push(joined);
        at = end;
    }
    return out;
}

// The names a state's bodies carry: SolidWorks tags each body with the
// feature that last changed it, as a list of code points.
function featureNames(lists) {
    const names = new Set();
    for (const values of lists) {
        if (values.length && values.length < 200) names.add(String.fromCodePoint(...values));
    }
    return [...names];
}
