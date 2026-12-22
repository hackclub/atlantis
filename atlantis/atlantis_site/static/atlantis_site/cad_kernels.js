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
    // Copies numbers into the module's scratch buffer.
    const write = (numbers) => {
        const at = e.scratch(numbers.length) >>> 3;
        heap().set(numbers, at);
    };

    return {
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
        // A body from meshes OpenCascade made (bodies.rs), as
        // freecad_format.js's bodyFrom gives it: each mesh { position,
        // normal, index, faces: [[first, last]] }, a 3x4 matrix (or null),
        // and whether to work out the edges.
        bodyFrom(meshes, matrix, withEdges) {
            let size = 3 + (matrix ? 12 : 0);
            for (const m of meshes) size += 4 + 2 * m.faces.length + m.position.length * (m.normal ? 2 : 1) + m.index.length;
            let at = e.scratch(size) >>> 3;
            const v = heap();
            v[at++] = withEdges ? 1 : 0;
            v[at++] = matrix ? 1 : 0;
            if (matrix) for (let k = 0; k < 12; k++) v[at++] = Number(matrix[k]);
            v[at++] = meshes.length;
            for (const m of meshes) {
                v[at++] = m.normal ? 1 : 0;
                v[at++] = m.position.length;
                v[at++] = m.index.length;
                v[at++] = m.faces.length;
                for (const [first, last] of m.faces) { v[at++] = Number(first); v[at++] = Number(last); }
                v.set(m.position, at);
                at += m.position.length;
                if (m.normal) { v.set(m.normal, at); at += m.normal.length; }
                v.set(m.index, at);
                at += m.index.length;
            }
            e.body_from();
            const body = bodyOut(e);
            delete body.order;
            return body;
        },
        // A body from a bare triangle soup (bodies.rs), as model_format.js's
        // meshBody works it out: flat regions as faces, sharp and open sides
        // as edges, and `order`, the soup's triangles in the body's order.
        meshBody(raw) {
            const at = e.scratch(raw.length) >>> 3;
            heap().set(raw, at);
            e.mesh_body(raw.length);
            return bodyOut(e);
        },
        // A SolidWorks part's Parasolid history (ps.rs): the partition and
        // deltas transmits (deltas may be missing) and the base schema as
        // text, a type a line. Its handle, for parasolidBodies until
        // closeParasolid, and for each state the lists of values its
        // UNICODE_VALUES nodes hold.
        openParasolid(partition, deltas, schema) {
            const text = new TextEncoder().encode(schema);
            const d = deltas || new Uint8Array(0);
            const at = e.bytes(partition.length + d.length + text.length);
            const into = new Uint8Array(e.memory.buffer, at, partition.length + d.length + text.length);
            into.set(partition, 0);
            into.set(d, partition.length);
            into.set(text, partition.length + d.length);
            const file = e.ps_open(partition.length, d.length, text.length);
            if (file < 0) throw new Error(textOf(e));
            const r = new Float64Array(e.memory.buffer, e.result(), e.result_len());
            let k = 0;
            const states = [];
            for (let s = r[k++]; s > 0; s--) {
                const lists = [];
                for (let n = r[k++]; n > 0; n--) {
                    const length = r[k++];
                    lists.push(Array.from(r.subarray(k, k + length)));
                    k += length;
                }
                states.push(lists);
            }
            return { file, states };
        },
        closeParasolid(file) {
            e.ps_close(file);
        },
        // One state's bodies, meshed, as parasolid_brep.js's meshBodies gave
        // them: { body, triangles, normals, faceStarts, faceIds, approximate }.
        parasolidBodies(file, state) {
            const count = e.ps_bodies(file, state);
            if (count < 0) throw new Error(textOf(e));
            const buffer = e.memory.buffer;
            const r = new Float64Array(buffer, e.result(), e.result_len());
            const floatsAt = e.floats();
            const wholesAt = e.wholes();
            let k = 0;
            let f = 0;
            let w = 0;
            const out = [];
            for (let b = 0; b < count; b++) {
                const [body, triangles, normals, starts, approximate, faces] = r.subarray(k, k + 6);
                k += 6;
                const faceIds = Array.from(r.subarray(k, k + faces));
                k += faces;
                const t = new Float32Array(buffer, floatsAt + 4 * f, triangles).slice();
                f += triangles;
                const n = new Float32Array(buffer, floatsAt + 4 * f, normals).slice();
                f += normals;
                const faceStarts = new Uint32Array(buffer, wholesAt + 4 * w, starts).slice();
                w += starts;
                out.push({ body, triangles: t, normals: n, faceStarts, faceIds, approximate });
            }
            return out;
        },
        // One Onshape part's triangles from its exact shape (part.rs), for
        // the timeline to show a Part Studio as it was: Onshape's own meshes
        // ignore the rollback bar. `brep` is { faces, edges } as the server
        // sends them, in metres: each face's surface, area, box and loops of
        // edges, each edge's curve and where it starts, passes and ends.
        // Faces on surfaces whose shape Onshape gives are meshed on it;
        // those it describes only by kind reuse `finished` (the part as the
        // finished Part Studio has it) where still the same face, and are
        // otherwise filled from their boundary. { triangles, normals,
        // faceStarts, faceIds, approximate }.
        meshPart(brep, finished) {
            const n = [];
            const num = (x) => n.push(x === undefined || x === null ? NaN : Number(x));
            const v3 = (v) => { if (v) n.push(1, Number(v[0]), Number(v[1]), Number(v[2])); else n.push(0); };
            const list = (a) => { a = a || []; n.push(a.length); for (const x of a) n.push(Number(x)); };
            const curveSpline = (c) => { num(c.degree); list(c.knots); list(c.controlPoints); n.push(c.rational ? 1 : 0, c.periodic ? 1 : 0); };
            const edges = brep.edges || [];
            n.push(edges.length);
            for (const edge of edges) {
                if (edge.points) {
                    n.push(1, edge.points.length);
                    for (const p of edge.points) n.push(Number(p[0]), Number(p[1]), Number(p[2]));
                    continue;
                }
                n.push(0);
                v3(edge.start); v3(edge.end); v3(edge.mid); v3(edge.quarter);
                num(edge.sweep);
                const c = edge.curve || {};
                if (c.type === 'CIRCLE') { n.push(1); v3(c.origin); v3(c.normal); num(c.radius); }
                else if (c.type === 'ELLIPSE') { n.push(2); v3(c.origin); v3(c.normal); v3(c.majorAxis); num(c.majorRadius); num(c.minorRadius); }
                else if (c.type === 'BCURVE') { if (c.controlPoints) { n.push(3, 1); curveSpline(c); } else n.push(3, 0); }
                else if (c.type === 'LINE') n.push(4);
                else n.push(0);
            }
            const faces = brep.faces || [];
            const finishedAt = new Map();
            if (finished?.triangles && finished.faceIds) finished.faceIds.forEach((id, k) => finishedAt.set(id, k));
            n.push(faces.length);
            for (const face of faces) {
                const loops = face.loops || [];
                n.push(loops.length);
                for (const loop of loops) {
                    n.push(loop.length);
                    for (const [at, forward] of loop) n.push(Number(at), forward ? 1 : 0);
                }
                const d = face.surface;
                if (!d) n.push(0);
                else if (d.type === 'PLANE') { n.push(1); v3(d.origin); v3(d.normal); }
                else if (d.type === 'CYLINDER') { n.push(2); v3(d.origin); v3(d.axis); num(d.radius); }
                else if (d.type === 'CONE') { n.push(3); v3(d.origin); v3(d.axis); num(d.radius); num(d.halfAngle); }
                else if (d.type === 'SPHERE') { n.push(4); v3(d.origin); num(d.radius); }
                else if (d.type === 'TORUS') { n.push(5); v3(d.origin); v3(d.axis); num(d.majorRadius); num(d.minorRadius); }
                else if (d.type === 'SWEEP') {
                    n.push(6);
                    if (d.profile && d.profile.type === 'BCURVE') { n.push(1); curveSpline(d.profile); } else n.push(0);
                    v3(d.direction);
                } else n.push(7);
                const s = face.spline;
                if (s) {
                    n.push(1); num(s.du); num(s.dv); num(s.nu); num(s.nv); n.push(s.rational ? 1 : 0);
                    list(s.uKnots); list(s.vKnots);
                    const [pu, pv] = s.periodic || [false, false];
                    n.push(pu ? 1 : 0, pv ? 1 : 0);
                    list(s.points);
                } else n.push(0);
                if (face.box) { n.push(1); for (let k = 0; k < 6; k++) num(face.box[k]); } else n.push(0);
                num(face.area);
                num(face.outside);
                n.push(finishedAt.has(face.id) ? finishedAt.get(face.id) : -1);
            }
            if (finishedAt.size) {
                n.push(1);
                list(finished.triangles);
                if (finished.normals) { n.push(1); list(finished.normals); } else n.push(0);
                list(finished.faceStarts);
            } else n.push(0);
            write(n);
            e.mesh_part();
            const buffer = e.memory.buffer;
            const r = new Float64Array(buffer, e.result(), e.result_len());
            const [triangles, normals, starts, count] = r;
            const ids = Array.from(r.subarray(4, 4 + count), (k) => faces[k].id);
            const floats = e.floats();
            return {
                triangles: new Float32Array(buffer, floats, triangles).slice(),
                normals: new Float32Array(buffer, floats + 4 * triangles, normals).slice(),
                faceStarts: new Uint32Array(buffer, e.wholes(), starts).slice(),
                faceIds: ids,
                approximate: r[4 + count],
            };
        },
        count: () => e.surface_count(),
    };
}

// body_from's and mesh_body's results: the counts, the face and edge
// starts in `result`, the triangles, normals and edges in `floats` and the
// triangles' order in `wholes`.
function bodyOut(e) {
    const buffer = e.memory.buffer;
    const r = new Float64Array(buffer, e.result(), e.result_len());
    const [triangles, hasNormals, faceStarts, hasEdges, edges, edgeStarts, order] = r.subarray(0, 7);
    const floatsAt = e.floats();
    let f = 0;
    const floats = (n) => { const out = new Float32Array(buffer, floatsAt + 4 * f, n).slice(); f += n; return out; };
    const body = {
        triangles: floats(triangles),
        normals: hasNormals ? floats(triangles) : null,
        faceStarts: Array.from(r.subarray(7, 7 + faceStarts)),
        edges: hasEdges ? floats(edges) : null,
        edgeStarts: Array.from(r.subarray(7 + faceStarts, 7 + faceStarts + edgeStarts)),
        order: new Uint32Array(buffer, e.wholes(), order).slice(),
    };
    return body;
}

// The reason the module left in `text` for a call that failed.
function textOf(e) {
    return new TextDecoder().decode(new Uint8Array(e.memory.buffer, e.text(), e.text_len()));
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
