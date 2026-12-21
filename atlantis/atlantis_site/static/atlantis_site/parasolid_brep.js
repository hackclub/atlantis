// Meshes the bodies of one Parasolid state (parasolid_format.js) from their
// exact shapes: each face's surface and the curves round its loops.
//
// Parasolid works in metres. Edges run from their backward vertex to their
// forward vertex, along their curve when the curve's sense is positive. A
// loop runs with its face on the left, seen from the side the face's normal
// points to; that side is the solid's outside when the face's back shell
// belongs to a solid region.

import { meshPart } from './onshape_brep.js';
import { splineSurface, torusSurface } from './fusion_brep.js';

const sub3 = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const add3 = (a, b) => [a[0] + b[0], a[1] + b[1], a[2] + b[2]];
const scale3 = (a, s) => [a[0] * s, a[1] * s, a[2] * s];
const dot3 = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const cross3 = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const length3 = (a) => Math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2]);
const unit3 = (a) => { const l = length3(a) || 1; return [a[0] / l, a[1] / l, a[2] / l]; };
const distance3 = (a, b) => length3(sub3(a, b));
const across = (n) => unit3(cross3(n, Math.abs(n[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0]));
const TWO_PI = 2 * Math.PI;
const CM = 100;

// How many pieces an arc of this radius (metres) and angle needs, so a
// chord strays from it by about 0.04 mm at most.
function arcPieces(radius, angle) {
    const r = Math.abs(radius) * CM;
    const step = r > 0.004 ? Math.min(Math.PI / 24, Math.max(Math.PI / 96, 2 * Math.acos(1 - 0.004 / r))) : Math.PI / 24;
    return Math.min(720, Math.max(2, Math.ceil(Math.abs(angle) / step)));
}

// ---------- B-splines ----------

// A NURBS node's knots, expanded, and its control points ([x, y, z, w] or
// fewer coordinates, weights divided out).
function nurbsOf(get, nurbs) {
    if (!nurbs) return null;
    // A node's arrays can run past the counts the curve gives (padding at
    // the end); only the counted part is the curve's.
    const set = get(nurbs.knots)?.knots?.slice(0, nurbs.n_knots ?? Infinity);
    const mult = get(nurbs.knot_mult)?.mult?.slice(0, nurbs.n_knots ?? Infinity);
    const raw = get(nurbs.bspline_vertices)?.vertices?.slice(0, (nurbs.n_vertices ?? Infinity) * nurbs.vertex_dim);
    if (!set || !mult || !raw) return null;
    const knots = [];
    set.forEach((k, i) => { for (let m = 0; m < mult[i]; m++) knots.push(k); });
    const dim = nurbs.vertex_dim;
    const rational = !!nurbs.rational;
    const points = [];
    for (let k = 0; k + dim <= raw.length; k += dim) {
        const w = rational ? raw[k + dim - 1] : 1;
        const p = [];
        for (let m = 0; m < (rational ? dim - 1 : dim); m++) p.push(raw[k + m] / w);
        points.push({ p, w });
    }
    if (knots.length !== points.length + nurbs.degree + 1) return null;
    return { degree: nurbs.degree, knots, points };
}

// de Boor's algorithm on homogeneous points, any dimension.
function deBoor(degree, knots, points, t) {
    const lo = knots[degree];
    const hi = knots[knots.length - degree - 1];
    t = Math.min(hi, Math.max(lo, t));
    let span = degree;
    while (span < knots.length - degree - 2 && t >= knots[span + 1]) span++;
    const dim = points[0].p.length;
    const d = [];
    for (let j = 0; j <= degree; j++) {
        const c = points[span - degree + j];
        d.push([...c.p.map((x) => x * c.w), c.w]);
    }
    for (let r = 1; r <= degree; r++) {
        for (let j = degree; j >= r; j--) {
            const i = span - degree + j;
            const den = knots[i + degree - r + 1] - knots[i];
            const a = den ? (t - knots[i]) / den : 0;
            for (let m = 0; m <= dim; m++) d[j][m] = (1 - a) * d[j - 1][m] + a * d[j][m];
        }
    }
    const w = d[degree][dim] || 1;
    return d[degree].slice(0, dim).map((x) => x / w);
}

function splineCurveOf(get, curve) {
    const n = nurbsOf(get, get(curve.nurbs));
    if (!n || n.points.length < 2) return null;
    const lo = n.knots[n.degree];
    const hi = n.knots[n.knots.length - n.degree - 1];
    return { lo, hi, at: (t) => deBoor(n.degree, n.knots, n.points, t), count: n.points.length };
}

// ---------- surfaces' own parameters (for curves drawn on them) ----------

// A function (u, v) -> point for a surface, in Parasolid's own
// parameterisation, or null where this doesn't know it.
function surfaceAt(get, surface) {
    if (!surface) return null;
    const x = surface.x_axis && unit3(surface.x_axis);
    switch (surface.type) {
    case 'PLANE': {
        const y = cross3(surface.normal, x);
        return (u, v) => add3(surface.pvec, add3(scale3(x, u), scale3(y, v)));
    }
    case 'CYLINDER': {
        const y = cross3(surface.axis, x);
        return (u, v) => add3(surface.pvec, add3(scale3(surface.axis, v), add3(scale3(x, surface.radius * Math.cos(u)), scale3(y, surface.radius * Math.sin(u)))));
    }
    case 'CONE': {
        const y = cross3(surface.axis, x);
        const slope = surface.sin_half_angle / surface.cos_half_angle;
        return (u, v) => {
            const r = surface.radius + v * slope;
            return add3(surface.pvec, add3(scale3(surface.axis, v), add3(scale3(x, r * Math.cos(u)), scale3(y, r * Math.sin(u)))));
        };
    }
    case 'SPHERE': {
        const y = cross3(surface.axis, x);
        return (u, v) => add3(surface.centre, add3(scale3(surface.axis, surface.radius * Math.sin(v)),
            scale3(add3(scale3(x, Math.cos(u)), scale3(y, Math.sin(u))), surface.radius * Math.cos(v))));
    }
    case 'TORUS': {
        const y = cross3(surface.axis, x);
        return (u, v) => {
            const r = surface.major_radius + surface.minor_radius * Math.cos(v);
            return add3(surface.centre, add3(scale3(surface.axis, surface.minor_radius * Math.sin(v)), add3(scale3(x, r * Math.cos(u)), scale3(y, r * Math.sin(u)))));
        };
    }
    case 'B_SURFACE': {
        const s = splineOf(get, surface);
        return s ? (u, v) => s.at(u, v) : null;
    }
    default:
        return null;
    }
}

// A B-surface as rows of control points in u (each a row in v).
function splineOf(get, surface) {
    const nurbs = get(surface.nurbs);
    if (!nurbs) return null;
    const expand = (set, mult, count) => {
        const out = [];
        (get(set)?.knots || []).slice(0, count).forEach((k, i) => { for (let m = 0; m < (get(mult)?.mult || [])[i]; m++) out.push(k); });
        return out;
    };
    const ku = expand(nurbs.u_knots, nurbs.u_knot_mult, nurbs.n_u_knots ?? Infinity);
    const kv = expand(nurbs.v_knots, nurbs.v_knot_mult, nurbs.n_v_knots ?? Infinity);
    const nu = nurbs.n_u_vertices;
    const nv = nurbs.n_v_vertices;
    const dim = nurbs.vertex_dim;
    const raw = get(nurbs.bspline_vertices)?.vertices?.slice(0, nu * nv * dim);
    if (!raw || raw.length !== nu * nv * dim || ku.length !== nu + nurbs.u_degree + 1 || kv.length !== nv + nurbs.v_degree + 1) return null;
    const rows = [];
    // v runs fastest through the vertices.
    for (let i = 0; i < nu; i++) {
        const row = [];
        for (let j = 0; j < nv; j++) {
            const k = (i * nv + j) * dim;
            const w = nurbs.rational ? raw[k + 3] : 1;
            row.push({ p: [raw[k] / w, raw[k + 1] / w, raw[k + 2] / w], w });
        }
        rows.push(row);
    }
    const at = (u, v) => {
        // Each row along v, then down the column of results along u.
        const column = rows.map((row) => {
            const hom = deBoor(nurbs.v_degree, kv, row.map(({ p, w }) => ({ p: [...p.map((c) => c * w), w], w: 1 })), v);
            return { p: hom.slice(0, 3).map((c) => c / hom[3]), w: hom[3] };
        });
        return deBoor(nurbs.u_degree, ku, column, u);
    };
    return { at, du: nurbs.u_degree, dv: nurbs.v_degree, ku, kv, rows };
}

// ---------- edges ----------

const pointOf = (get, vertex) => get(get(vertex)?.point)?.pvec || null;

// The positions an edge passes through, from its backward vertex to its
// forward vertex (or once round, for an edge with no vertices).
function edgeRun(get, edge) {
    const fin = get(edge.halfedge);
    let start = null;
    let end = null;
    if (fin) {
        const forward = pointOf(get, fin.vertex);
        const backward = pointOf(get, get(fin.other)?.vertex);
        [start, end] = fin.sense === '-' ? [forward, backward] : [backward, forward];
    }
    let curve = get(edge.curve);
    // A tolerant edge has no curve of its own; its fins' curves stand in.
    for (let f = fin, n = 0; !curve && f && n < 8; f = get(f.other), n++) curve = get(f.curve);
    let sense = curve?.sense !== '-';
    // A trimmed curve runs as the curve it trims.
    if (curve?.type === 'TRIMMED_CURVE') curve = get(curve.basis_curve);
    const points = curveRun(get, curve, start, end, sense);
    if (points) return points;
    return start && end ? [start, end] : null;
}

function curveRun(get, curve, start, end, sense) {
    if (!curve) return null;
    const ring = !start || !end;
    switch (curve.type) {
    case 'LINE':
        return ring ? null : [start, end];
    case 'CIRCLE':
    case 'ELLIPSE': {
        const c = curve.centre;
        const n = unit3(curve.normal);
        const x = unit3(curve.x_axis);
        const y = cross3(n, x);
        const a = curve.type === 'CIRCLE' ? curve.radius : curve.major_radius;
        const b = curve.type === 'CIRCLE' ? curve.radius : curve.minor_radius;
        const at = (t) => add3(c, add3(scale3(x, a * Math.cos(t)), scale3(y, b * Math.sin(t))));
        const param = (p) => { const q = sub3(p, c); return Math.atan2(dot3(q, y) / b, dot3(q, x) / a); };
        let t0 = ring ? 0 : param(start);
        let sweep;
        if (ring || distance3(start, end) < 1e-9) sweep = TWO_PI;
        else {
            const t1 = param(end);
            sweep = (((sense ? t1 - t0 : t0 - t1) % TWO_PI) + TWO_PI) % TWO_PI || TWO_PI;
        }
        const turn = sense ? 1 : -1;
        const pieces = arcPieces(a, sweep);
        const out = [ring ? at(t0) : start];
        for (let k = 1; k < pieces; k++) out.push(at(t0 + (turn * sweep * k) / pieces));
        out.push(ring ? at(t0) : end);
        return out;
    }
    case 'B_CURVE': {
        const spline = splineCurveOf(get, curve);
        if (!spline) return null;
        return parametricRun(spline, start, end, sense, Math.min(512, Math.max(16, spline.count * 6)));
    }
    case 'INTERSECTION': {
        const chart = get(curve.chart)?.hvec;
        if (!chart || chart.length < 2) return null;
        if (ring) return sense ? chart : chart.slice().reverse();
        const nearest = (p) => {
            let best = 0;
            chart.forEach((q, k) => { if (distance3(q, p) < distance3(chart[best], p)) best = k; });
            return best;
        };
        let i0 = nearest(start);
        let i1 = nearest(end);
        const run = [];
        const closed = distance3(chart[0], chart[chart.length - 1]) < 1e-9;
        // An open chart has one run between two of its points, whichever
        // way the edge goes along it.
        if (!closed) {
            if (i0 < i1) for (let k = i0 + 1; k < i1; k++) run.push(chart[k]);
            else for (let k = i0 - 1; k > i1; k--) run.push(chart[k]);
        } else if (sense) {
            if (i1 < i0 && closed) i1 += chart.length - 1;
            for (let k = i0 + 1; k < i1; k++) run.push(chart[k % (chart.length - 1)]);
        } else {
            if (i1 > i0 && closed) i0 += chart.length - 1;
            for (let k = i0 - 1; k > i1; k--) run.push(chart[k % (chart.length - 1)]);
        }
        return [start, ...run, end];
    }
    case 'SP_CURVE': {
        const on = surfaceAt(get, get(curve.surface));
        const flat = get(curve.b_curve);
        const spline = flat && splineCurveOf(get, flat);
        if (!on || !spline) return null;
        const space = { lo: spline.lo, hi: spline.hi, at: (t) => { const [u, v] = spline.at(t); return on(u, v); } };
        return parametricRun(space, start, end, sense, Math.min(512, Math.max(16, spline.count * 6)));
    }
    default:
        return null;
    }
}

// The run of a curve given as a function of its parameter, from `start` to
// `end`, the parameter rising when `sense` is true.
function parametricRun(curve, start, end, sense, pieces) {
    const span = curve.hi - curve.lo;
    const closed = distance3(curve.at(curve.lo), curve.at(curve.hi)) < 1e-9;
    const nearest = (p) => {
        const samples = 400;
        let best = 0;
        let bestDistance = Infinity;
        for (let k = 0; k <= samples; k++) {
            const d = distance3(curve.at(curve.lo + (span * k) / samples), p);
            if (d < bestDistance) { bestDistance = d; best = k; }
        }
        let a = curve.lo + (span * Math.max(0, best - 1)) / samples;
        let b = curve.lo + (span * Math.min(samples, best + 1)) / samples;
        for (let n = 0; n < 50; n++) {
            const m1 = a + (b - a) / 3;
            const m2 = b - (b - a) / 3;
            if (distance3(curve.at(m1), p) < distance3(curve.at(m2), p)) b = m2; else a = m1;
        }
        return (a + b) / 2;
    };
    let t0;
    let t1;
    if (!start || !end) {
        [t0, t1] = sense ? [curve.lo, curve.hi] : [curve.hi, curve.lo];
    } else {
        t0 = nearest(start);
        t1 = nearest(end);
        if (closed) {
            if (distance3(start, end) < 1e-9) t1 = t0 + (sense ? span : -span);
            else if (sense && t1 < t0) t1 += span;
            else if (!sense && t1 > t0) t1 -= span;
        }
    }
    const wrap = (t) => (closed ? curve.lo + ((((t - curve.lo) % span) + span) % span) : t);
    const out = [start || curve.at(wrap(t0))];
    for (let k = 1; k < pieces; k++) out.push(curve.at(wrap(t0 + ((t1 - t0) * k) / pieces)));
    out.push(end || curve.at(wrap(t1)));
    return out;
}

// ---------- faces ----------

// What the mesher needs of a face's surface: a description it knows, a
// B-spline, or a surface object of its own (in centimetres).
function faceSurface(get, surface, inward = false) {
    if (!surface) return {};
    switch (surface.type) {
    case 'PLANE':
        return { surface: { type: 'PLANE', origin: surface.pvec, normal: surface.normal } };
    case 'CYLINDER':
        return { surface: { type: 'CYLINDER', origin: surface.pvec, axis: surface.axis, radius: surface.radius } };
    case 'CONE':
        return { surface: { type: 'CONE', origin: surface.pvec, axis: surface.axis, radius: surface.radius, halfAngle: Math.atan2(surface.sin_half_angle, surface.cos_half_angle) } };
    case 'SPHERE':
        return { surface: { type: 'SPHERE', origin: surface.centre, radius: surface.radius } };
    case 'TORUS': {
        const major = surface.major_radius;
        const minor = Math.abs(surface.minor_radius);
        if (Math.abs(major) >= minor) {
            return { surface: { type: 'TORUS', origin: surface.centre, axis: surface.axis, majorRadius: major, minorRadius: minor } };
        }
        // A lemon or apple torus (its tube crosses the axis, as a revolved
        // arc's does): its points on the axis are poles a face can end at.
        return {
            make: () => {
                const s = torusSurface(scale3(surface.centre, CM), surface.axis, surface.x_axis, major * CM, minor * CM);
                const pole = Math.acos(Math.max(-1, Math.min(1, -major / minor)));
                s.poleAt = (axis, high, near) => {
                    if (axis !== 0 || near === undefined) return null;
                    // The mesher takes the face's outside as the surface's
                    // own; where it's the other side, so is the pole.
                    if (inward) high = !high;
                    // The nearest pole past the face's loop, on the side it lies.
                    let best = null;
                    for (const p of [pole, -pole]) {
                        for (let k = -2; k <= 2; k++) {
                            const v = p + k * TWO_PI;
                            if (high ? v > near : v < near) {
                                if (best === null || Math.abs(v - near) < Math.abs(best - near)) best = v;
                            }
                        }
                    }
                    return best;
                };
                return s;
            },
        };
    }
    case 'B_SURFACE': {
        const s = splineOf(get, surface);
        if (!s) return {};
        return { make: () => splineSurface({
            du: s.du, dv: s.dv, ku: s.ku, kv: s.kv,
            points: s.rows.map((row) => row.map(({ p, w }) => ({ p: scale3(p, CM), w }))),
        }) };
    }
    case 'OFFSET_SURF':
        return offsetSurface(get, surface);
    case 'SWEPT_SURF':
        return sweptSurface(get, surface);
    case 'SPUN_SURF':
        return spunSurface(get, surface);
    case 'BLENDED_EDGE':
        return blendSurface(get, surface);
    default:
        return {};
    }
}

// The way a surface's own normal points, as Parasolid defines it.
function naturalSign(surface) {
    return surface.sense === '-' ? -1 : 1;
}

// An offset of a plane, cylinder, cone, sphere or torus is another of the
// same; other offsets this doesn't evaluate.
function offsetSurface(get, surface) {
    const under = get(surface.surface);
    if (!under) return {};
    const d = surface.offset * naturalSign(under);
    switch (under.type) {
    case 'PLANE':
        return faceSurface(get, { ...under, pvec: add3(under.pvec, scale3(unit3(under.normal), d)) });
    case 'CYLINDER':
        return faceSurface(get, { ...under, radius: under.radius + d });
    case 'SPHERE':
        return faceSurface(get, { ...under, radius: under.radius + d });
    case 'TORUS':
        return faceSurface(get, { ...under, minor_radius: under.minor_radius + d });
    case 'CONE': {
        // Moved out along its normal: the same half angle, a wider radius.
        return faceSurface(get, { ...under, radius: under.radius + d / under.cos_half_angle });
    }
    default:
        return {};
    }
}

// Sample points along a whole curve, as a polyline in metres.
function wholeCurve(get, curve) {
    if (!curve) return null;
    if (curve.type === 'TRIMMED_CURVE') return wholeCurve(get, get(curve.basis_curve));
    if (curve.type === 'B_CURVE') {
        const s = splineCurveOf(get, curve);
        if (!s) return null;
        const n = Math.min(1024, Math.max(32, s.count * 8));
        return Array.from({ length: n + 1 }, (_, k) => s.at(s.lo + ((s.hi - s.lo) * k) / n));
    }
    if (curve.type === 'INTERSECTION') return get(curve.chart)?.hvec || null;
    if (curve.type === 'CIRCLE' || curve.type === 'ELLIPSE') return curveRun(get, curve, null, null, true);
    return null;
}

// A surface object (centimetres) from a grid of points: `columns` points
// along u, each a function of v. Used for sweeps, spins and blends, whose
// shape is a curve carried along another.
function gridSurface(at, uRange, vRange, uPeriodic, vPeriodic) {
    const [u0, u1] = uRange;
    const [v0, v1] = vRange;
    const toU = (u) => (uPeriodic ? ((u - u0) / (u1 - u0)) * TWO_PI : u);
    const toV = (v) => (vPeriodic ? ((v - v0) / (v1 - v0)) * TWO_PI : v);
    const fromU = (U) => (uPeriodic ? u0 + (u1 - u0) * ((((U / TWO_PI) % 1) + 1) % 1) : U);
    const fromV = (V) => (vPeriodic ? v0 + (v1 - v0) * ((((V / TWO_PI) % 1) + 1) % 1) : V);
    const point = (U, V) => scale3(at(fromU(U), fromV(V)), CM);
    const n = 48;
    // The grid's points in flat arrays: finding the nearest is the hot path.
    const gridUv = new Float64Array(2 * (n + 1) * (n + 1));
    const gridAt = new Float64Array(3 * (n + 1) * (n + 1));
    for (let i = 0, k = 0; i <= n; i++) for (let j = 0; j <= n; j++, k++) {
        const U = toU(u0 + ((u1 - u0) * i) / n);
        const V = toV(v0 + ((v1 - v0) * j) / n);
        const q = point(U, V);
        gridUv[2 * k] = U; gridUv[2 * k + 1] = V;
        gridAt[3 * k] = q[0]; gridAt[3 * k + 1] = q[1]; gridAt[3 * k + 2] = q[2];
    }
    const du = (toU(u1) - toU(u0)) * 1e-5 || 1e-6;
    const dv = (toV(v1) - toV(v0)) * 1e-5 || 1e-6;
    const normalAt = (U, V) => unit3(cross3(sub3(point(U + du, V), point(U - du, V)), sub3(point(U, V + dv), point(U, V - dv))));
    const toUv = (p) => {
        let best = 0;
        let bestSquared = Infinity;
        for (let k = 0; k < gridAt.length / 3; k++) {
            const x = gridAt[3 * k] - p[0];
            const y = gridAt[3 * k + 1] - p[1];
            const z = gridAt[3 * k + 2] - p[2];
            const squared = x * x + y * y + z * z;
            if (squared < bestSquared) { bestSquared = squared; best = k; }
        }
        let U = gridUv[2 * best];
        let V = gridUv[2 * best + 1];
        // A few Newton steps towards the nearest point.
        for (let k = 0; k < 12; k++) {
            const q = point(U, V);
            const pu = scale3(sub3(point(U + du, V), point(U - du, V)), 1 / (2 * du));
            const pv = scale3(sub3(point(U, V + dv), point(U, V - dv)), 1 / (2 * dv));
            const r = sub3(p, q);
            const a = dot3(pu, pu); const b = dot3(pu, pv); const c = dot3(pv, pv);
            const det = a * c - b * b;
            if (Math.abs(det) < 1e-18) break;
            const x = dot3(r, pu); const y = dot3(r, pv);
            const sU = (c * x - b * y) / det;
            const sV = (a * y - b * x) / det;
            U += sU; V += sV;
            if (!uPeriodic) U = Math.min(Math.max(U, toU(u0) - (toU(u1) - toU(u0))), toU(u1) + (toU(u1) - toU(u0)));
            if (!vPeriodic) V = Math.min(Math.max(V, toV(v0) - (toV(v1) - toV(v0))), toV(v1) + (toV(v1) - toV(v0)));
            if (Math.abs(sU) < 1e-12 && Math.abs(sV) < 1e-12) break;
        }
        return [U, V];
    };
    const surface = {
        kind: 'grid',
        sign: 1,
        toUv,
        fromUv: ([U, V]) => point(U, V),
        normal: (p) => { const [U, V] = toUv(p); return scale3(normalAt(U, V), surface.sign); },
        periodic: [uPeriodic, vPeriodic],
        step: [uPeriodic ? Math.PI / 24 : (toU(u1) - toU(u0)) / 24, vPeriodic ? Math.PI / 24 : (toV(v1) - toV(v0)) / 24],
    };
    return surface;
}

// Which way the surface faces, from the face's outer loop: its normal turns
// to agree with the loop's winding.
function orient(surface, loops) {
    if (!surface || !loops.length) return surface;
    let best = null;
    let bestSize = -1;
    for (const ring of loops) {
        let sum = [0, 0, 0];
        for (let i = 0; i < ring.length; i++) {
            const a = ring[i];
            const b = ring[(i + 1) % ring.length];
            sum = add3(sum, [(a[1] - b[1]) * (a[2] + b[2]), (a[2] - b[2]) * (a[0] + b[0]), (a[0] - b[0]) * (a[1] + b[1])]);
        }
        if (length3(sum) > bestSize) { bestSize = length3(sum); best = { ring, sum }; }
    }
    if (!best || bestSize < 1e-12) return surface;
    let agree = 0;
    for (let k = 0; k < best.ring.length; k += Math.max(1, Math.floor(best.ring.length / 16))) agree += dot3(surface.normal(best.ring[k]), best.sum);
    if (agree < 0) surface.sign = -surface.sign;
    return surface;
}

// A curve moved along a straight line.
function sweptSurface(get, surface) {
    const section = wholeCurve(get, get(surface.section));
    if (!section || section.length < 2) return {};
    const along = surface.sweep;
    const lengths = [0];
    for (let k = 1; k < section.length; k++) lengths.push(lengths[k - 1] + distance3(section[k], section[k - 1]));
    const total = lengths[lengths.length - 1];
    if (!(total > 0)) return {};
    const onSection = (s) => polylineAt(section, lengths, s);
    const closed = distance3(section[0], section[section.length - 1]) < 1e-9;
    return {
        make: (loops) => {
            const reach = loops.flat().map((p) => dot3(sub3(scale3(p, 1 / CM), section[0]), along) / dot3(along, along));
            const lo = Math.min(...reach) - 1e-3;
            const hi = Math.max(...reach) + 1e-3;
            return orient(gridSurface((u, v) => add3(onSection(u), scale3(along, v)), [0, total], [lo, hi], closed, false), loops);
        },
    };
}

// A curve turned about an axis.
function spunSurface(get, surface) {
    const profile = wholeCurve(get, get(surface.profile));
    if (!profile || profile.length < 2) return {};
    const axis = unit3(surface.axis);
    const origin = surface.base;
    const x = across(axis);
    const y = cross3(axis, x);
    const lengths = [0];
    for (let k = 1; k < profile.length; k++) lengths.push(lengths[k - 1] + distance3(profile[k], profile[k - 1]));
    const total = lengths[lengths.length - 1];
    if (!(total > 0)) return {};
    // The profile as heights along the axis and distances from it, so it
    // can be swung round to any angle.
    const flat = profile.map((p) => {
        const q = sub3(p, origin);
        const h = dot3(q, axis);
        return [h, length3(sub3(q, scale3(axis, h)))];
    });
    return {
        make: (loops) => orient(gridSurface((s, angle) => {
            const [h, r] = polylineAt(flat, lengths, s);
            return add3(origin, add3(scale3(axis, h), add3(scale3(x, r * Math.cos(angle)), scale3(y, r * Math.sin(angle)))));
        }, [0, total], [0, TWO_PI], false, true), loops),
    };
}

// A rolling-ball blend: the ball's centre runs along the spine, and the
// face is the arc of the ball between the two surfaces it touches.
function blendSurface(get, surface) {
    const spine = wholeCurve(get, get(surface.spine));
    const radius = Math.abs(surface.range?.[0] || 0);
    if (!spine || spine.length < 2 || !(radius > 0)) return {};
    const lengths = [0];
    for (let k = 1; k < spine.length; k++) lengths.push(lengths[k - 1] + distance3(spine[k], spine[k - 1]));
    const total = lengths[lengths.length - 1];
    const closed = distance3(spine[0], spine[spine.length - 1]) < 1e-9;
    // A frame carried along the spine without twisting.
    const tangents = spine.map((_, k) => unit3(sub3(spine[Math.min(k + 1, spine.length - 1)], spine[Math.max(k - 1, 0)])));
    const frames = [];
    let ref = across(tangents[0]);
    tangents.forEach((t) => {
        ref = unit3(sub3(ref, scale3(t, dot3(ref, t))));
        frames.push([ref, cross3(t, ref)]);
    });
    const at = (s, angle) => {
        const c = polylineAt(spine, lengths, s);
        const k = segmentOf(lengths, s);
        const f = Math.min(1, Math.max(0, (s - lengths[k]) / ((lengths[k + 1] - lengths[k]) || 1)));
        const a = unit3(add3(scale3(frames[k][0], 1 - f), scale3(frames[k + 1][0], f)));
        const b = unit3(add3(scale3(frames[k][1], 1 - f), scale3(frames[k + 1][1], f)));
        return add3(c, add3(scale3(a, radius * Math.cos(angle)), scale3(b, radius * Math.sin(angle))));
    };
    return { make: (loops) => orient(gridSurface(at, [0, total], [0, TWO_PI], closed, true), loops) };
}

function segmentOf(lengths, s) {
    let lo = 0;
    let hi = lengths.length - 2;
    while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (lengths[mid] <= s) lo = mid; else hi = mid - 1;
    }
    return Math.max(0, lo);
}

function polylineAt(points, lengths, s) {
    const k = segmentOf(lengths, s);
    const span = lengths[k + 1] - lengths[k] || 1;
    const f = (s - lengths[k]) / span;
    return points[k].map((x, m) => x + (points[k + 1][m] - x) * f);
}

// ---------- bodies ----------

// The bodies of one state, each with its faces meshed: { name, triangles,
// normals, faceStarts, approximate }. `nodes` is the state's node map.
export function meshBodies(nodes) {
    const get = (k) => (k ? nodes.get(k) || null : null);
    const bodies = new Map();
    const shellBody = (shell) => {
        if (!shell) return null;
        if (shell.body) return shell.body;
        return get(shell.region)?.body || null;
    };
    const edges = new Map();
    const edgeList = [];
    const edgeAt = (k) => {
        if (!edges.has(k)) {
            edges.set(k, edgeList.length);
            let points = null;
            try { points = edgeRun(get, get(k)); } catch { points = null; }
            edgeList.push({ points: points || [] });
        }
        return edges.get(k);
    };
    for (const [index, face] of nodes) {
        if (face.type !== 'FACE') continue;
        const back = get(face.shell);
        const front = get(face.front_shell);
        const body = shellBody(back) || shellBody(front);
        if (!body) continue;
        // The face's normal points out of the solid when the solid is behind it.
        const backSolid = get(back?.region)?.type === 'S';
        const frontSolid = get(front?.region)?.type === 'S';
        const reversed = frontSolid && !backSolid;
        const loops = [];
        for (let loop = get(face.loop), n = 0; loop && n < 10000; loop = get(loop.next), n++) {
            const ring = [];
            const first = loop.halfedge;
            for (let k = first, m = 0; k && m < 100000; m++) {
                const fin = get(k);
                if (!fin) break;
                if (fin.edge) ring.push([edgeAt(fin.edge), fin.sense !== '-']);
                k = fin.forward;
                if (k === first) break;
            }
            loops.push(reversed ? ring.reverse().map(([e, forward]) => [e, !forward]) : ring);
        }
        if (!bodies.has(body)) bodies.set(body, []);
        // Whether the face's outside is the other side of its surface from
        // the surface's own normal.
        const surface = get(face.surface);
        const inward = ((face.sense === '-') !== (surface?.sense === '-')) !== reversed;
        bodies.get(body).push({ id: index, loops, outside: inward ? -1 : 1, ...faceSurface(get, surface, inward) });
    }
    const out = [];
    for (const [body, faces] of bodies) {
        const mesh = meshPart({ faces, edges: edgeList });
        out.push({ body, ...mesh });
    }
    return out;
}
