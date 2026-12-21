// Reads Parasolid's neutral binary transmits (the kernel SolidWorks builds
// its parts in) and the history SolidWorks keeps beside them, so the
// timeline can show a part's bodies as they were after each feature.
//
// A transmit is a header and then nodes, each a type, its index and its
// fields. The first node of each type also says how its fields differ from
// Parasolid's base schema (parasolid_schema.js). Values are big-endian.
//
// SolidWorks keeps a part's kernel state as a "partition" transmit, which
// holds the finished bodies, and a "deltas" transmit. The deltas are a chain
// of marks, newest first, each with the changes that take the partition from
// that mark back to the one before: nodes to add, nodes to remove, and nodes
// to put back as they were. Replaying the chain gives every stored state.

import { BASE_SCHEMA } from './parasolid_schema.js';

const SIZES = { v: 3, h: 3, b: 6, i: 2 };

let base = null;

// The base schema's types: number -> { name, variable, fields }.
function baseSchema() {
    if (base) return base;
    base = new Map();
    for (const [number, text] of Object.entries(BASE_SCHEMA)) {
        const [head, ...fields] = text.split(' ').filter(Boolean);
        const variable = head.endsWith('*');
        base.set(Number(number), {
            name: variable ? head.slice(0, -1) : head,
            variable,
            fields: fields.map((field) => {
                const [name, type] = field.split(':');
                const array = type.match(/^(\w)\[(\d*)\]$/);
                // n: 1 a single value, 0 the variable field, k an array of k.
                return { name, type: array ? array[1] : type, n: array ? (array[2] ? Number(array[2]) : 0) : 1 };
            }),
        });
    }
    return base;
}

class Reader {
    constructor(bytes) {
        this.bytes = bytes;
        this.view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        this.at = 0;
        // Each node type's fields, as this transmit lays them out.
        this.layouts = new Map();
        // Within a deltas transmit's changes, every node index carries a
        // byte after it.
        this.tagged = false;
    }

    need(n) {
        if (!(n >= 0) || this.at + n > this.bytes.length) throw new Error(`the Parasolid data ends early (${this.at})`);
    }

    u8() { this.need(1); return this.bytes[this.at++]; }
    i16() { this.need(2); const v = this.view.getInt16(this.at); this.at += 2; return v; }
    i32() { this.need(4); const v = this.view.getInt32(this.at); this.at += 4; return v; }
    f64() { this.need(8); const v = this.view.getFloat64(this.at); this.at += 8; return v; }

    chars(n) {
        this.need(n);
        let s = '';
        for (let k = 0; k < n; k++) s += String.fromCharCode(this.bytes[this.at + k]);
        this.at += n;
        return s;
    }

    // A node index: small ones in one short (plus one), big ones in two.
    index() {
        let r = this.i16();
        let q = 0;
        if (r < 0) {
            q = this.i16();
            r = -r;
        }
        return q * 32767 + r - 1;
    }

    header() {
        if (this.chars(4) !== 'PS\0\0') throw new Error("it isn't a binary Parasolid transmit");
        this.at = 4;
        this.modeller = this.chars(this.i16());
        this.schema = this.chars(this.i32());
        if (!/_13006$/.test(this.schema)) throw new Error(`Parasolid schema ${this.schema} isn't one this preview reads`);
        // An embedded schema: the highest node type, then the user field size.
        this.i16();
        this.i32();
    }

    field() {
        const name = this.chars(this.u8());
        const pointer = this.i16();
        const elements = this.index();
        const type = pointer ? 'p' : this.chars(this.u8());
        // 1 marks the variable field, which also says whether it's sent.
        if (elements === 1) {
            this.u8();
            return { name, type, n: 0 };
        }
        return { name, type, n: elements || 1 };
    }

    // The first node of a type says how its fields differ from the base.
    layout(type) {
        const known = baseSchema().get(type);
        const first = this.u8();
        if (first === 0xff) {
            if (!known) throw new Error(`Parasolid node type ${type} has no schema`);
            return { name: known.name, variable: known.variable, fields: known.fields };
        }
        if (!known) {
            const name = this.chars(this.u8());
            this.chars(this.u8());
            const fields = [];
            for (let k = 0; k < first; k++) fields.push(this.field());
            return { name, variable: fields.length > 0 && fields[fields.length - 1].n === 0, fields };
        }
        const fields = [];
        let k = 0;
        for (;;) {
            const op = this.chars(1);
            if (op === 'C') fields.push(known.fields[k++]);
            else if (op === 'D') k++;
            else if (op === 'I' || op === 'A') fields.push(this.field());
            else if (op === 'Z') break;
            else throw new Error('the Parasolid schema changes are damaged');
        }
        return { name: known.name, variable: known.variable, fields };
    }

    one(type) {
        switch (type) {
        case 'p': {
            const v = this.index();
            if (this.tagged) this.u8();
            return v;
        }
        case 'u': case 'l': return this.u8();
        case 'c': return String.fromCharCode(this.u8());
        case 'n': case 'w': return this.i16();
        case 'd': return this.i32();
        case 'f': return this.f64();
        case 'h': {
            // Inside the changes an intersection's points carry eleven
            // values: the position comes first.
            const p = [this.f64(), this.f64(), this.f64()];
            if (this.tagged) for (let k = 0; k < 8; k++) this.f64();
            return p;
        }
        default: {
            const out = [];
            for (let k = 0; k < SIZES[type]; k++) out.push(this.f64());
            return out;
        }
        }
    }

    // One node, or null at the 0001 0001 that ends a run of nodes.
    node() {
        const type = this.i16();
        if (type === 1) {
            this.index();
            return null;
        }
        let layout = this.layouts.get(type);
        if (!layout) {
            layout = this.layout(type);
            this.layouts.set(type, layout);
        }
        const count = layout.variable ? this.i32() : 1;
        if (count < 0 || count > this.bytes.length) throw new Error('the Parasolid data is damaged');
        const index = this.index();
        const node = { type: layout.name };
        layout.fields.forEach((field, k) => {
            const n = field.n === 0 ? count : field.n;
            if (field.n === 1) node[field.name] = this.one(field.type);
            else if (field.type === 'c') node[field.name] = this.chars(n);
            else {
                const values = [];
                for (let j = 0; j < n; j++) values.push(this.one(field.type));
                node[field.name] = values;
            }
        });
        return [index, node];
    }
}

// A transmit's nodes, by index.
export function readTransmit(bytes) {
    const r = new Reader(bytes);
    r.header();
    const nodes = new Map();
    for (let entry = r.node(); entry; entry = r.node()) nodes.set(entry[0], entry[1]);
    return nodes;
}

// A deltas transmit's marks, by index, and the newest mark.
function readDeltas(bytes) {
    const r = new Reader(bytes);
    r.header();
    let current = 0;
    const marks = new Map();
    for (;;) {
        const type = r.i16();
        if (type === 1) {
            r.index();
            break;
        }
        let layout = r.layouts.get(type);
        if (!layout) {
            layout = r.layout(type);
            r.layouts.set(type, layout);
        }
        const index = r.index();
        const node = {};
        for (const field of layout.fields) node[field.name] = r.one(field.type);
        if (layout.name === 'PARTITION') {
            current = node.current_pmark;
            continue;
        }
        if (layout.name !== 'PMARK') throw new Error('the Parasolid history is damaged');
        // A mark with one before it keeps the changes that lead back to it.
        if (node.preceding) {
            r.tagged = true;
            const add = [];
            for (let entry = r.node(); entry; entry = r.node()) add.push(entry);
            const remove = [];
            for (let at = r.index(); at; at = r.index()) {
                remove.push(at);
                r.i16();
            }
            r.i32();
            const restore = [];
            for (let entry = r.node(); entry; entry = r.node()) restore.push(entry);
            r.tagged = false;
            node.changes = { add, remove, restore };
        }
        marks.set(index, node);
    }
    return { current, marks };
}

// Every state the history keeps, oldest first: the mark's id and the
// nodes. The last is the partition itself.
export function readHistory(partition, deltas) {
    let nodes = readTransmit(partition);
    if (!deltas) return [{ id: null, nodes }];
    const { current, marks } = readDeltas(deltas);
    const states = [];
    const seen = new Set();
    for (let at = current; marks.has(at) && !seen.has(at);) {
        seen.add(at);
        const mark = marks.get(at);
        states.push({ id: mark.id, nodes });
        if (!mark.changes) break;
        const next = new Map(nodes);
        for (const [k, node] of mark.changes.add) next.set(k, node);
        for (const k of mark.changes.remove) next.delete(k);
        for (const [k, node] of mark.changes.restore) next.set(k, node);
        nodes = next;
        at = mark.preceding;
    }
    return states.reverse();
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
// feature that last changed it.
export function featureNames(nodes) {
    const names = new Set();
    for (const node of nodes.values()) {
        if (node.type !== 'UNICODE_VALUES' || !Array.isArray(node.values)) continue;
        if (node.values.length && node.values.length < 200) names.add(String.fromCodePoint(...node.values));
    }
    return [...names];
}
