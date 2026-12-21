// The number-heavy parts of the CAD previews, run as WebAssembly built from
// Rust (cad_kernels/src, rebuilt by cad_kernels/build.sh): reading Fusion's
// exact geometry and its history, meshing a face from its exact surface and
// loops (with the B-spline surfaces and the surfaces swept, spun or rolled
// from a curve that faces lie on), and the shortest distance between two
// things picked in the viewer.

import wasmBase64 from './cad_kernels_wasm.js';

async function load() {
    const binary = atob(wasmBase64);
    const bytes = new Uint8Array(binary.length);
    for (let k = 0; k < binary.length; k++) bytes[k] = binary.charCodeAt(k);
    // The module takes its trigonometry from here, so its numbers match
    // the page's to the last digit.
    const env = { cos: Math.cos, sin: Math.sin, atan2: Math.atan2, asin: Math.asin, acos: Math.acos, atan: Math.atan };
    const { instance } = await WebAssembly.instantiate(bytes, { env });
    return api(instance.exports);
}

function api(e) {
    let view = new Float64Array(e.memory.buffer);
    const heap = () => {
        if (view.buffer !== e.memory.buffer) view = new Float64Array(e.memory.buffer);
        return view;
    };
    const outAt = e.out() >>> 3;
    const out3 = () => { const v = heap(); return [v[outAt], v[outAt + 1], v[outAt + 2]]; };
    // Copies numbers into the module's scratch buffer.
    const write = (numbers) => {
        const at = e.scratch(numbers.length) >>> 3;
        heap().set(numbers, at);
    };
    // A surface is forgotten in the module once nothing here holds it.
    const forget = new FinalizationRegistry((handle) => e.drop_surface(handle));
    const kept = (handle, methods) => {
        const surface = { handle, ...methods };
        forget.register(surface, handle);
        return surface;
    };

    return {
        // A B-spline surface as fusion_brep.js's splineSurface takes it:
        // { du, dv, ku, kv, points: columns of rows of { p, w } }. Its
        // handle goes into a face's spec() for meshFace.
        spline(spline) {
            const columns = spline.points.length;
            let rows = 0;
            for (const column of spline.points) rows = Math.max(rows, column ? column.length : 0);
            const numbers = [spline.du, spline.dv, spline.ku.length, ...spline.ku, spline.kv.length, ...spline.kv, columns, rows];
            for (const column of spline.points) {
                for (let j = 0; j < rows; j++) {
                    const c = column ? column[j] : undefined;
                    if (c) numbers.push(Number(c.p[0]), Number(c.p[1]), Number(c.p[2]), Number(c.w), 1);
                    else numbers.push(0, 0, 0, 0, 0);
                }
            }
            write(numbers.map(Number));
            const h = e.spline_new();
            const surface = kept(h, {
                eval: (u, v) => { e.spline_eval(surface.handle, u, v); return out3(); },
                setup: (u0, u1, v0, v1, closedU, closedV) => e.spline_setup(surface.handle, u0, u1, v0, v1, closedU ? 1 : 0, closedV ? 1 : 0),
            });
            return surface;
        },
        // A surface parasolid_brep.js's gridSurface makes from a curve:
        // { kind: 'sweep' | 'spin' | 'blend', points, lengths, ... }.
        grid(spec, [u0, u1], [v0, v1], uPeriodic, vPeriodic) {
            const kind = { sweep: 0, spin: 1, blend: 2 }[spec.kind];
            const dim = spec.points[0].length;
            const numbers = [kind, u0, u1, v0, v1, uPeriodic ? 1 : 0, vPeriodic ? 1 : 0, dim, spec.points.length];
            for (const p of spec.points) numbers.push(...p);
            numbers.push(...spec.lengths);
            if (spec.kind === 'sweep') numbers.push(...spec.along);
            else if (spec.kind === 'spin') numbers.push(...spec.origin, ...spec.axis, ...spec.x, ...spec.y);
            else {
                numbers.push(spec.radius);
                for (const [a, b] of spec.frames) numbers.push(...a, ...b);
            }
            write(numbers.map(Number));
            const h = e.grid_new();
            const surface = kept(h, {
                normal: (p) => { e.grid_normal(surface.handle, p[0], p[1], p[2]); return out3(); },
            });
            return surface;
        },
        // The shortest distance between two picks in the viewer, each
        // { triangles: [[a, b, c]], segments: [[a, b]] } of [x, y, z]
        // corners: { gap, pair: [p, q] }, or null with nothing to measure.
        closestBetween(one, two) {
            const numbers = [];
            for (const pick of [one, two]) {
                numbers.push(pick.triangles.length);
                for (const t of pick.triangles) for (const c of t) numbers.push(c[0], c[1], c[2]);
                numbers.push(pick.segments.length);
                for (const s of pick.segments) for (const c of s) numbers.push(c[0], c[1], c[2]);
            }
            write(numbers);
            e.closest_between();
            const v = heap();
            if (v[outAt] < 0) return null;
            return { gap: v[outAt], pair: [[v[outAt + 1], v[outAt + 2], v[outAt + 3]], [v[outAt + 4], v[outAt + 5], v[outAt + 6]]] };
        },
        // One face's triangles from its surface's spec() (or null for none)
        // and its loops (rings of [x, y, z]): { positions, normals }, three
        // corners a triangle, or null when it can't be meshed.
        meshFace(spec, loops) {
            // Written straight into the module's scratch buffer.
            let size = (spec ? 1 + spec.length : 1) + 1;
            for (const ring of loops) size += 1 + 3 * ring.length;
            let at = e.scratch(size) >>> 3;
            const v = heap();
            if (spec) {
                v[at++] = 1;
                for (const x of spec) v[at++] = Number(x);
            } else v[at++] = 0;
            v[at++] = loops.length;
            for (const ring of loops) {
                v[at++] = ring.length;
                for (const p of ring) { v[at++] = Number(p[0]); v[at++] = Number(p[1]); v[at++] = Number(p[2]); }
            }
            const length = e.mesh_face();
            if (!length) return null;
            const count = length - 1;
            const buffer = e.memory.buffer;
            return {
                positions: new Float64Array(buffer, e.positions(), count).slice(),
                normals: new Float64Array(buffer, e.normals(), count).slice(),
            };
        },
        // Joins runs of numbers (arrays or typed arrays) into one
        // Float64Array.
        join(runs) {
            let length = 0;
            for (const run of runs) length += run.length;
            const out = new Float64Array(length);
            let at = 0;
            for (const run of runs) { out.set(run, at); at += run.length; }
            return out;
        },
        // A Fusion .smbh file (an ACIS SAB file), read and kept in the
        // module: its handle, for sabStates and sabBodies, until closeSab.
        openSab(bytes) {
            const at = e.bytes(bytes.length);
            new Uint8Array(e.memory.buffer, at, bytes.length).set(bytes);
            const file = e.sab_open();
            if (file < 0) throw new Error('not an ASM binary file');
            return file;
        },
        closeSab(file) {
            e.sab_close(file);
        },
        // The numbers of the file's history states, in order, or null with
        // no history.
        sabStates(file) {
            const count = e.sab_states(file);
            if (count < 0) return null;
            return Array.from(new Float64Array(e.memory.buffer, e.result(), count));
        },
        // The design's bodies (number null) or the model's after history
        // state `number`, as fusion_brep.js's readBrepBodies gives them.
        sabBodies(file, number) {
            const state = number !== null && number !== undefined;
            if (!e.sab_bodies(file, state ? 1 : 0, state ? number : 0)) throw new Error("couldn't read the file's bodies");
            return bodiesFrom(e, state);
        },
        count: () => e.surface_count(),
    };
}

// sab_bodies' results: for each body 0 (none) or 1, which of the finished
// model's bodies it is, its face count and its arrays' lengths, then each
// face's surface (a kind and eight numbers) and material (where its id
// starts in the text, or -1). The arrays follow one another in `floats`
// (triangles, normals, edges) and `wholes` (face starts, edge starts).
const SURFACE_KINDS = [null, 'plane', 'cylinder', 'cone', 'sphere', 'torus', 'spline'];
function bodiesFrom(e, state) {
    const buffer = e.memory.buffer;
    const r = new Float64Array(buffer, e.result(), e.result_len());
    const floatsAt = e.floats();
    const wholesAt = e.wholes();
    const text = new Uint8Array(buffer, e.text());
    let at = 0;
    let f = 0;
    let w = 0;
    const floats = (n) => { const out = new Float32Array(buffer, floatsAt + 4 * f, n).slice(); f += n; return out; };
    const wholes = (n) => { const out = new Uint32Array(buffer, wholesAt + 4 * w, n).slice(); w += n; return out; };
    const bodies = [];
    const count = r[at++];
    for (let b = 0; b < count; b++) {
        if (!r[at++]) { bodies.push(null); continue; }
        const [finished, faces, triangles, normals, faceStarts, edges, edgeStarts] = r.subarray(at, at + 7);
        at += 7;
        const surfaces = [];
        for (let k = 0; k < faces; k++, at += 9) {
            const kind = SURFACE_KINDS[r[at]];
            const v = (j) => [r[at + j], r[at + j + 1], r[at + j + 2]];
            if (!kind) surfaces.push(null);
            else if (kind === 'plane') surfaces.push({ kind, point: v(1), normal: v(4) });
            else if (kind === 'cylinder') surfaces.push({ kind, point: v(1), axis: v(4), radius: r[at + 7] });
            else if (kind === 'cone') surfaces.push({ kind, point: v(1), axis: v(4), angle: r[at + 7] });
            else if (kind === 'sphere') surfaces.push({ kind, point: v(1), radius: r[at + 7] });
            else if (kind === 'torus') surfaces.push({ kind, point: v(1), axis: v(4), major: r[at + 7], minor: r[at + 8] });
            else surfaces.push({ kind });
        }
        const faceMaterials = [];
        for (let k = 0; k < faces; k++) {
            const from = r[at++];
            // A material's id is 36 characters (a UUID).
            faceMaterials.push(from < 0 ? null : String.fromCharCode(...text.subarray(from, from + 36)));
        }
        const body = {
            surfaces,
            triangles: floats(triangles),
            normals: floats(normals),
            faceStarts: wholes(faceStarts),
            edges: floats(edges),
            edgeStarts: wholes(edgeStarts),
            faces,
            faceMaterials,
        };
        if (state) body.finished = finished;
        bodies.push(body);
    }
    return bodies;
}

const kernels = await load();
export default kernels;
