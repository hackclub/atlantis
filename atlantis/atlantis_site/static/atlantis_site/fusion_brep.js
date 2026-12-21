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
//
// The surfaces here are the ones the Onshape and SolidWorks readers
// (onshape_brep.js, parasolid_brep.js) hand the same mesher. Lengths are
// centimetres.

import kernels from './cad_kernels.js';

// ---------- vectors ----------

const sub3 = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const add3 = (a, b) => [a[0] + b[0], a[1] + b[1], a[2] + b[2]];
const scale3 = (a, s) => [a[0] * s, a[1] * s, a[2] * s];
const dot3 = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const cross3 = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const length3 = (a) => Math.hypot(a[0], a[1], a[2]);
const unit3 = (a) => { const l = length3(a) || 1; return [a[0] / l, a[1] / l, a[2] / l]; };
const distance3 = (a, b) => length3(sub3(a, b));
// Any unit vector square to `n`.
function across(n) {
    const other = Math.abs(n[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0];
    return unit3(cross3(n, other));
}

// ---------- surfaces ----------

// How far apart grid lines go round an arc of this radius (cm) so that a
// chord strays from it by about 0.04 mm at most: 7.5 degrees on small
// arcs, finer on big ones, down to under 2 degrees.
function angleStep(radius) {
    const r = Math.abs(radius);
    if (!(r > 0.004)) return Math.PI / 24;
    return Math.min(Math.PI / 24, Math.max(Math.PI / 96, 2 * Math.acos(1 - 0.004 / r)));
}

// A sphere: longitude round the pole from `rawA`, latitude from the equator.
export function sphereSurface(centre, radius, rawA, rawPole) {
    const pole = unit3(rawPole);
    const a = unit3(sub3(rawA, scale3(pole, dot3(rawA, pole))));
    const b = cross3(pole, a);
    const step = angleStep(radius);
    const surface = {
        kind: 'sphere',
        describe: () => ({ kind: 'sphere', point: centre, radius }),
        spec: () => [2, 1, 0, step, step, surface.outside || 0, ...centre, radius, ...a, ...b, ...pole],
    };
    return surface;
}

// A surface as the mesher (cad_kernels.js meshFace) takes it: `spec()`
// gives its kind, which parameters wrap (by 2pi), how far apart grid lines
// go in each (for a curved surface; a plane needs none), which way the
// face looks against it where the reader knows (`outside`), and its shape.
// A plane through `origin`, its u direction `rawU` (any, if not given).
export function planeSurface(origin, rawNormal, rawU = null) {
    if (!rawU) rawU = across(unit3(rawNormal));
    const n = unit3(rawNormal);
    const u = unit3(rawU);
    const v = cross3(n, u);
    const surface = {
        kind: 'plane',
        describe: () => ({ kind: 'plane', point: origin, normal: n }),
        spec: () => [0, 0, 0, Infinity, Infinity, surface.outside || 0, ...origin, ...n, ...u, ...v],
    };
    return surface;
}

// A cone about `rawAxis` through `centre`, `major` its radius there as a
// vector; a cylinder when `sine` is 0.
export function coneSurface(centre, rawAxis, major, sine = 0, cosine = 1) {
    const axis = unit3(rawAxis);
    const a = unit3(major);
    const b = cross3(axis, a);
    const radius = length3(major);
    // The radius grows along the axis by the half angle; fitted again
    // from the face's own boundary, since the sign convention varies.
    const surface = {
        kind: 'cone',
        slope: cosine ? sine / cosine : 0,
        radius,
        describe: () => (Math.abs(surface.slope) < 1e-9
            ? { kind: 'cylinder', point: centre, axis, radius: Math.abs(surface.radius) }
            : { kind: 'cone', point: add3(centre, scale3(axis, -surface.radius / surface.slope)), axis,
                angle: Math.atan(Math.abs(surface.slope)) * 180 / Math.PI }),
        spec: () => [1, 1, 0, angleStep(Math.max(Math.abs(surface.radius), 1e-6)), Infinity, surface.outside || 0,
            ...centre, ...axis, ...a, ...b, surface.radius, surface.slope],
        fit(points) {
            // r = radius + slope * h, by least squares over the boundary.
            let sh = 0; let sr = 0; let shh = 0; let shr = 0;
            for (const p of points) {
                const q = sub3(p, centre);
                const h = dot3(q, axis);
                const r = length3(sub3(q, scale3(axis, h)));
                sh += h; sr += r; shh += h * h; shr += h * r;
            }
            const n = points.length;
            const spread = n * shh - sh * sh;
            if (n > 2 && Math.abs(spread) > 1e-12) {
                surface.slope = (n * shr - sh * sr) / spread;
                surface.radius = (sr - surface.slope * sh) / n;
            } else if (n) {
                surface.slope = 0;
                surface.radius = sr / n;
            }
        },
    };
    return surface;
}

// A torus about `rawNormal`, `rawA` where its angle starts. A lemon or
// apple torus (its tube crosses the axis) has poles a face can end at:
// `surface.lemon` is then { pole, inward }, inward when the face's outside
// is the surface's inside.
export function torusSurface(centre, rawNormal, rawA, major, minor) {
    const n = unit3(rawNormal);
    const a = rawA ? unit3(sub3(rawA, scale3(n, dot3(rawA, n)))) : across(n);
    const b = cross3(n, a);
    const surface = {
        kind: 'torus',
        describe: () => ({ kind: 'torus', point: centre, axis: n, major, minor: Math.abs(minor) }),
        spec: () => [3, 1, 1, angleStep(Math.abs(major) + Math.abs(minor)), Math.min(Math.PI / 12, angleStep(minor)), surface.outside || 0,
            ...centre, ...n, ...a, ...b, major, minor,
            surface.lemon ? 1 : 0, surface.lemon ? surface.lemon.pole : 0, surface.lemon?.inward ? 1 : 0],
    };
    return surface;
}

// A B-spline surface: {du, dv, ku, kv, points[i][j] = {p, w}}.
export function splineSurface(spline) {
    const u0 = spline.ku[spline.du];
    const u1 = spline.ku[spline.ku.length - spline.du - 1];
    const v0 = spline.kv[spline.dv];
    const v1 = spline.kv[spline.kv.length - spline.dv - 1];
    // The sums run in the WebAssembly module (cad_kernels.js).
    const fast = kernels.spline(spline);
    const raw = fast.eval;
    // A surface that closes on itself in u or v (a revolved or extruded
    // closed curve) wraps there like a cylinder; it is then given in turns
    // of 2pi so the wrapping faces' boundaries can run across its seam. A
    // side of the domain that shrinks to one point is a pole.
    const size = (() => {
        let lo = [Infinity, Infinity, Infinity]; let hi = [-Infinity, -Infinity, -Infinity];
        for (let i = 0; i <= 4; i++) for (let j = 0; j <= 4; j++) {
            const p = raw(u0 + ((u1 - u0) * i) / 4, v0 + ((v1 - v0) * j) / 4);
            lo = lo.map((x, k) => Math.min(x, p[k])); hi = hi.map((x, k) => Math.max(x, p[k]));
        }
        return Math.max(1e-9, distance3(lo, hi));
    })();
    const same = (a, b) => distance3(a, b) < size * 1e-6;
    const samples = [0, 0.13, 0.37, 0.5, 0.71, 1];
    const closedU = samples.every((t) => same(raw(u0, v0 + (v1 - v0) * t), raw(u1, v0 + (v1 - v0) * t)));
    const closedV = samples.every((t) => same(raw(u0 + (u1 - u0) * t, v0), raw(u0 + (u1 - u0) * t, v1)));
    const pinched = (point) => samples.every((t) => same(point(t), point(0)));
    const poles = {
        u: closedV ? [pinched((t) => raw(u0, v0 + (v1 - v0) * t)), pinched((t) => raw(u1, v0 + (v1 - v0) * t))] : [false, false],
        v: closedU ? [pinched((t) => raw(u0 + (u1 - u0) * t, v0)), pinched((t) => raw(u0 + (u1 - u0) * t, v1))] : [false, false],
    };
    // Parameters as the mesher sees them: a wrapping one in radians.
    const toU = (u) => (closedU ? ((u - u0) / (u1 - u0)) * TWO_PI : u);
    const toV = (v) => (closedV ? ((v - v0) / (v1 - v0)) * TWO_PI : v);
    fast.setup(u0, u1, v0, v1, closedU, closedV);
    // The pole a face round it reaches along each parameter, on the low and
    // the high side of the other: whether there is one, then where.
    const poleTable = [
        poles.v[0] ? 1 : 0, toV(v0), poles.v[1] ? 1 : 0, toV(v1),
        poles.u[0] ? 1 : 0, toU(u0), poles.u[1] ? 1 : 0, toU(u1),
    ];
    const step = [closedU ? TWO_PI / 48 : (u1 - u0) / 16, closedV ? TWO_PI / 48 : (v1 - v0) / 16];
    const surface = {
        kind: 'spline',
        describe: () => ({ kind: 'spline' }),
        spec: () => [4, closedU ? 1 : 0, closedV ? 1 : 0, ...step, surface.outside || 0, fast.handle, ...poleTable],
    };
    return surface;
}

// ---------- faces ----------

const TWO_PI = Math.PI * 2;

// One face from its surface (null if unknown) and its loops as rings of
// points in space (centimetres), each run with the face on its left seen
// from outside: its triangles' positions and normals, three points each.
// The WebAssembly module does the work (cad_kernels.js): the loops are laid
// out in the surface's parameters, the domain cut along grid lines into
// cells, each triangulated and mapped onto the surface. A face whose
// surface it can't use is triangulated in the plane that fits its boundary
// best, lifted onto a sphere or quadratic fitted to that boundary.
export function tessellateLoops(surface, loops) {
    if (!loops.length) return null;
    return kernels.meshFace(surface ? surface.spec() : null, loops);
}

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
