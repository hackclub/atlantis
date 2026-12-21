// Meshes a Part Studio's parts from their exact shapes, as Onshape describes
// them with the rollback bar at an earlier feature (its meshes ignore the
// rollback bar, so this is how the timeline shows the parts as they were).
//
// The server sends each part's faces (surface, area, box, loops of edges)
// and edges (curve, and where each starts, passes and ends), in metres.
// Faces on surfaces whose shape Onshape gives (planes, cylinders, cones,
// spheres, tori, and extruded splines) are meshed from that shape; faces on
// the surfaces it describes only by kind (blends, offsets, free-form
// surfaces) reuse the finished part's mesh of the same face where it is
// still the same face, and are otherwise filled from their boundary.

import kernels from './cad_kernels.js';
import { planeSurface, coneSurface, sphereSurface, torusSurface, splineSurface, tessellateLoops } from './fusion_brep.js';

const sub3 = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const add3 = (a, b) => [a[0] + b[0], a[1] + b[1], a[2] + b[2]];
const scale3 = (a, s) => [a[0] * s, a[1] * s, a[2] * s];
const dot3 = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const cross3 = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const length3 = (a) => Math.hypot(a[0], a[1], a[2]);
const unit3 = (a) => { const l = length3(a) || 1; return [a[0] / l, a[1] / l, a[2] / l]; };
const distance3 = (a, b) => length3(sub3(a, b));
const across = (n) => unit3(cross3(n, Math.abs(n[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0]));

// Metres to centimetres, what the viewer measures in.
const CM = 100;
const cm = (v) => (v ? [v[0] * CM, v[1] * CM, v[2] * CM] : null);

// How far apart points go round an arc of this radius (cm) so a chord
// strays from it by about 0.04 mm at most, as the Fusion mesher does.
function angleStep(radius) {
    const r = Math.abs(radius);
    if (!(r > 0.004)) return Math.PI / 24;
    return Math.min(Math.PI / 24, Math.max(Math.PI / 96, 2 * Math.acos(1 - 0.004 / r)));
}

// ---------- curves ----------

// Points round an arc from `start`, `sweep` radians about `normal` through
// `centre`, either way round: whichever passes nearest `mid`.
function arcPoints(centre, normal, start, end, mid, sweep, radiusOf, quarter = null) {
    const n = unit3(normal);
    const q0 = sub3(start, centre);
    const u = unit3(sub3(q0, scale3(n, dot3(q0, n))));
    const v = cross3(n, u);
    const angleOf = (p) => { const q = sub3(p, centre); return Math.atan2(dot3(q, v), dot3(q, u)); };
    const lift = dot3(q0, n);
    const at = (t) => {
        const r = radiusOf(t);
        return add3(centre, add3(scale3(n, lift), add3(scale3(u, r[0] * Math.cos(t)), scale3(v, r[1] * Math.sin(t)))));
    };
    let total = sweep;
    if (!(total > 0)) {
        let e = angleOf(end);
        if (distance3(start, end) < 1e-7) e = 2 * Math.PI;
        total = ((e % (2 * Math.PI)) + 2 * Math.PI) % (2 * Math.PI) || 2 * Math.PI;
    }
    // Which way round: the half-way point nearest the edge's own.
    // Which way round, and so how far: anticlockwise about the normal by
    // `total`, or clockwise by the rest of the turn, whichever passes the
    // edge's own half-way point. (A whole circle's half-way point is the
    // same either way round; its quarter point isn't.)
    let turn = 1;
    const whole = Math.abs(total - 2 * Math.PI) < 1e-6;
    if (whole && quarter) {
        if (distance3(at(-total / 4), quarter) < distance3(at(total / 4), quarter)) turn = -1;
    } else if (whole && mid) {
        // Only the sweep's sign is known; nothing tells the way round.
    } else if (mid && !(sweep > 0)) {
        const back = 2 * Math.PI - total;
        if (distance3(at(-back / 2), mid) < distance3(at(total / 2), mid)) { turn = -1; total = back; }
    } else if (mid) {
        const forward = distance3(at(total / 2), mid);
        const backward = distance3(at(-total / 2), mid);
        if (backward < forward) turn = -1;
    } else if (end) {
        if (distance3(at(-total), end) < distance3(at(total), end)) turn = -1;
    }
    const radius = Math.max(...radiusOf(0));
    const pieces = Math.min(720, Math.max(2, Math.ceil(total / angleStep(radius))));
    const out = [start];
    for (let k = 1; k < pieces; k++) out.push(at((turn * total * k) / pieces));
    out.push(end || at(turn * total));
    return out;
}

// A periodic B-spline as FeatureScript gives it (one knot per control
// point and one to close the period) in the usual open form: the first
// `degree` points repeated at the end and the knots carried a period on
// either side. Null when the knots don't fit that.
function openPeriodic(knots, count, degree) {
    if (knots.length !== count + 1) return null;
    const period = knots[count] - knots[0];
    const before = knots.slice(count - degree, count).map((k) => k - period);
    const after = knots.slice(1, degree + 1).map((k) => k + period);
    return { knots: [...before, ...knots, ...after], repeat: degree };
}

// A B-spline curve's point at t (control points as [x, y, z] or, when
// rational, [x, y, z, w] each, as Onshape lists them).
function splineCurve(description) {
    const degree = description.degree || 1;
    let knots = description.knots || [];
    const raw = description.controlPoints || [];
    const stride = description.rational ? 4 : 3;
    const points = [];
    for (let k = 0; k + stride - 1 < raw.length; k += stride) {
        points.push({ p: [raw[k] * CM, raw[k + 1] * CM, raw[k + 2] * CM], w: stride === 4 ? raw[k + 3] : 1 });
    }
    if (description.periodic && knots.length !== points.length + degree + 1) {
        const open = openPeriodic(knots, points.length, degree);
        if (!open) return null;
        knots = open.knots;
        points.push(...points.slice(0, open.repeat));
    }
    if (points.length < 2 || knots.length !== points.length + degree + 1) return null;
    const lo = knots[degree];
    const hi = knots[knots.length - degree - 1];
    const at = (t) => {
        t = Math.min(hi, Math.max(lo, t));
        let span = degree;
        while (span < knots.length - degree - 2 && t >= knots[span + 1]) span++;
        // de Boor, on homogeneous points.
        const d = [];
        for (let j = 0; j <= degree; j++) {
            const c = points[span - degree + j];
            d.push([c.p[0] * c.w, c.p[1] * c.w, c.p[2] * c.w, c.w]);
        }
        for (let r = 1; r <= degree; r++) {
            for (let j = degree; j >= r; j--) {
                const i = span - degree + j;
                const denominator = knots[i + degree - r + 1] - knots[i];
                const alpha = denominator ? (t - knots[i]) / denominator : 0;
                for (let m = 0; m < 4; m++) d[j][m] = (1 - alpha) * d[j - 1][m] + alpha * d[j][m];
            }
        }
        const w = d[degree][3] || 1;
        return [d[degree][0] / w, d[degree][1] / w, d[degree][2] / w];
    };
    return { at, lo, hi, points, degree, knots };
}

// The run of a spline curve from `start` to `end` (passing `mid`).
function splinePoints(spline, start, end, mid) {
    const samples = 400;
    const ts = Array.from({ length: samples + 1 }, (_, k) => spline.lo + ((spline.hi - spline.lo) * k) / samples);
    const nearest = (p) => {
        let best = 0; let bestDistance = Infinity;
        ts.forEach((t, k) => { const d = distance3(spline.at(t), p); if (d < bestDistance) { bestDistance = d; best = k; } });
        // Refined between the neighbouring samples.
        let a = ts[Math.max(0, best - 1)]; let b = ts[Math.min(samples, best + 1)];
        for (let n = 0; n < 40; n++) {
            const m1 = a + (b - a) / 3; const m2 = b - (b - a) / 3;
            if (distance3(spline.at(m1), p) < distance3(spline.at(m2), p)) b = m2; else a = m1;
        }
        return (a + b) / 2;
    };
    let t0 = nearest(start);
    let t1 = nearest(end);
    const closed = distance3(start, end) < 1e-6;
    if (closed) { t0 = spline.lo; t1 = spline.hi; }
    if (mid && !closed) {
        const tm = nearest(mid);
        if ((tm - t0) * (t1 - tm) < 0 && distance3(spline.at(spline.lo), spline.at(spline.hi)) < 1e-6) {
            // A periodic curve: the run goes the other way round its seam.
            t1 += t1 > t0 ? -(spline.hi - spline.lo) : spline.hi - spline.lo;
        }
    }
    const span = spline.hi - spline.lo;
    const wrap = (t) => (t < spline.lo ? t + span : t > spline.hi ? t - span : t);
    const pieces = Math.min(256, Math.max(8, spline.points.length * 4));
    const out = [start];
    for (let k = 1; k < pieces; k++) out.push(spline.at(wrap(t0 + ((t1 - t0) * k) / pieces)));
    out.push(end);
    return out;
}

// An edge as points from its start to its end, in centimetres.
function edgePoints(edge) {
    // Points worked out already, by a reader that knows the curve exactly.
    if (edge.points) return edge.points.map(cm);
    const start = cm(edge.start);
    const end = cm(edge.end);
    const mid = cm(edge.mid);
    const curve = edge.curve || {};
    if (!start || !end) return [];
    if (curve.type === 'CIRCLE' && curve.origin && curve.normal && curve.radius) {
        const r = curve.radius * CM;
        return arcPoints(cm(curve.origin), curve.normal, start, end, mid, edge.sweep, () => [r, r], cm(edge.quarter));
    }
    if (curve.type === 'ELLIPSE' && curve.origin && curve.normal && curve.majorAxis) {
        const centre = cm(curve.origin);
        const n = unit3(curve.normal);
        const a = unit3(curve.majorAxis);
        const b = cross3(n, a);
        const big = curve.majorRadius * CM;
        const small = curve.minorRadius * CM;
        // As an arc in the ellipse's own angle, started at `start`.
        const param = (p) => { const q = sub3(p, centre); return Math.atan2(dot3(q, b) / small, dot3(q, a) / big); };
        const t0 = param(start);
        let t1 = param(end);
        if (distance3(start, end) < 1e-7) t1 = t0 + 2 * Math.PI;
        const at = (t) => add3(centre, add3(scale3(a, big * Math.cos(t)), scale3(b, small * Math.sin(t))));
        let sweep = ((t1 - t0) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI) || 2 * Math.PI;
        let turn = 1;
        const quarter = cm(edge.quarter);
        if (quarter && Math.abs(sweep - 2 * Math.PI) < 1e-6) {
            if (distance3(at(t0 - sweep / 4), quarter) < distance3(at(t0 + sweep / 4), quarter)) turn = -1;
        } else if (mid && distance3(at(t0 - sweep / 2), mid) < distance3(at(t0 + sweep / 2), mid)) {
            turn = -1;
            sweep = 2 * Math.PI - sweep || 2 * Math.PI;
            if (distance3(at(t0 - sweep / 2), mid) > distance3(at(t0 + (2 * Math.PI - sweep) / 2), mid)) { turn = 1; sweep = 2 * Math.PI - sweep; }
        }
        const pieces = Math.min(720, Math.max(4, Math.ceil(sweep / angleStep(big))));
        const out = [start];
        for (let k = 1; k < pieces; k++) out.push(at(t0 + (turn * sweep * k) / pieces));
        out.push(end);
        return out;
    }
    if (curve.type === 'BCURVE' && curve.controlPoints) {
        const spline = splineCurve(curve);
        if (spline) return splinePoints(spline, start, end, mid);
    }
    if (curve.type === 'LINE') return [start, end];
    // A curve Onshape describes only by kind: through the points it gives.
    const quarter = cm(edge.quarter);
    return [start, quarter, mid, end].filter(Boolean);
}

// ---------- surfaces ----------

// A free-form face's B-spline surface, as FeatureScript gave it (metres).
function freeFormSurface(spline) {
    const { du, dv, nu, nv, rational } = spline;
    let { uKnots, vKnots } = spline;
    const [periodicU, periodicV] = spline.periodic || [false, false];
    const stride = rational ? 4 : 3;
    const raw = spline.points;
    let points = [];
    for (let i = 0; i < nu; i++) {
        const row = [];
        for (let j = 0; j < nv; j++) {
            const k = (i * nv + j) * stride;
            row.push({ p: [raw[k] * CM, raw[k + 1] * CM, raw[k + 2] * CM], w: rational ? raw[k + 3] : 1 });
        }
        points.push(row);
    }
    if (periodicU && uKnots.length !== nu + du + 1) {
        const open = openPeriodic(uKnots, nu, du);
        if (!open) return null;
        uKnots = open.knots;
        points = [...points, ...points.slice(0, open.repeat)];
    }
    if (periodicV && vKnots.length !== nv + dv + 1) {
        const open = openPeriodic(vKnots, nv, dv);
        if (!open) return null;
        vKnots = open.knots;
        points = points.map((row) => [...row, ...row.slice(0, open.repeat)]);
    }
    if (uKnots.length !== points.length + du + 1 || vKnots.length !== points[0].length + dv + 1) return null;
    return splineSurface({ du, dv, ku: uKnots, kv: vKnots, points });
}

// A face's surface, in centimetres, as the Fusion mesher's surfaces are;
// null when Onshape doesn't say what it is.
function surfaceOf(description, loops, box, spline = null) {
    if (spline) {
        const surface = freeFormSurface(spline);
        if (surface) return surface;
    }
    if (!description) return null;
    const origin = cm(description.origin);
    switch (description.type) {
    case 'PLANE':
        return origin && description.normal ? planeSurface(origin, description.normal) : null;
    case 'CYLINDER':
        if (!origin || !description.axis) return null;
        return coneSurface(origin, description.axis, scale3(across(unit3(description.axis)), description.radius * CM), 0, 1);
    case 'CONE': {
        if (!origin || !description.axis) return null;
        const half = description.halfAngle || 0;
        const surface = coneSurface(origin, description.axis, scale3(across(unit3(description.axis)), (description.radius || 0) * CM), Math.sin(half), Math.cos(half));
        // Which way the radius grows, and from where, as the face's own
        // boundary says.
        surface.fit?.(loops.flat());
        return surface;
    }
    case 'SPHERE':
        if (!origin) return null;
        return sphereSurface(origin, description.radius * CM, [1, 0, 0], [0, 0, 1]);
    case 'TORUS':
        if (!origin || !description.axis) return null;
        return torusSurface(origin, description.axis, across(unit3(description.axis)), description.majorRadius * CM, description.minorRadius * CM);
    case 'SWEEP': {
        // A spline profile carried along a straight line: a ruled spline
        // surface, long enough to cover the face's box.
        const profile = description.profile;
        const direction = description.direction;
        if (!profile || profile.type !== 'BCURVE' || !direction) return null;
        const spline = splineCurve(profile);
        if (!spline || !box) return null;
        const d = unit3(direction);
        const corners = [];
        for (const x of [box[0], box[3]]) for (const y of [box[1], box[4]]) for (const z of [box[2], box[5]]) corners.push([x * CM, y * CM, z * CM]);
        const anchor = spline.points[0].p;
        const reach = corners.map((p) => dot3(sub3(p, anchor), d));
        const size = Math.max(...corners.map((p) => distance3(p, anchor))) + 1;
        const v0 = Math.min(...reach) - size;
        const v1 = Math.max(...reach) + size;
        return splineSurface({
            du: spline.degree,
            dv: 1,
            ku: spline.knots,
            kv: [v0, v0, v1, v1],
            points: spline.points.map(({ p, w }) => [{ p: add3(p, scale3(d, v0)), w }, { p: add3(p, scale3(d, v1)), w }]),
        });
    }
    default:
        return null;
    }
}

// A face with no edges: a whole sphere or torus.
function closedSurface(description) {
    const centre = cm(description.origin);
    if (!centre) return null;
    let at;
    let normalAt;
    let rows;
    let columns;
    if (description.type === 'SPHERE') {
        const r = description.radius * CM;
        at = (u, v) => add3(centre, [r * Math.cos(v) * Math.cos(u), r * Math.cos(v) * Math.sin(u), r * Math.sin(v)]);
        normalAt = (u, v) => [Math.cos(v) * Math.cos(u), Math.cos(v) * Math.sin(u), Math.sin(v)];
        columns = Math.ceil((2 * Math.PI) / angleStep(r));
        rows = Math.max(4, Math.ceil(columns / 2));
        const lat = (k) => -Math.PI / 2 + (Math.PI * k) / rows;
        return grid(columns, rows, (i, k) => at((2 * Math.PI * i) / columns, lat(k)), (i, k) => normalAt((2 * Math.PI * i) / columns, lat(k)));
    }
    if (description.type === 'TORUS' && description.axis) {
        const n = unit3(description.axis);
        const a = across(n);
        const b = cross3(n, a);
        const big = description.majorRadius * CM;
        const small = Math.abs(description.minorRadius * CM);
        const ring = (u) => add3(scale3(a, Math.cos(u)), scale3(b, Math.sin(u)));
        columns = Math.ceil((2 * Math.PI) / angleStep(big + small));
        rows = Math.max(8, Math.ceil((2 * Math.PI) / angleStep(small)));
        const point = (i, k) => {
            const u = (2 * Math.PI * i) / columns;
            const v = (2 * Math.PI * k) / rows;
            return add3(centre, add3(scale3(ring(u), big + small * Math.cos(v)), scale3(n, small * Math.sin(v))));
        };
        const normal = (i, k) => {
            const u = (2 * Math.PI * i) / columns;
            const v = (2 * Math.PI * k) / rows;
            return add3(scale3(ring(u), Math.cos(v)), scale3(n, Math.sin(v)));
        };
        return grid(columns, rows, point, normal);
    }
    return null;
}

// Two triangles for each cell of a grid of points, facing along `normal`.
function grid(columns, rows, point, normal) {
    const positions = [];
    const normals = [];
    const corner = (i, k) => { positions.push(...point(i, k)); normals.push(...normal(i, k)); };
    for (let i = 0; i < columns; i++) {
        for (let k = 0; k < rows; k++) {
            const square = [[i, k], [i + 1, k], [i + 1, k + 1], [i, k + 1]];
            for (const [x, y, z] of [[0, 1, 2], [0, 2, 3]]) {
                const tri = [square[x], square[y], square[z]];
                // Facing out: the triangle's own normal agrees with the surface's.
                const p = tri.map(([u, v]) => point(u, v));
                const outward = normal(...tri[0]);
                const flip = dot3(cross3(sub3(p[1], p[0]), sub3(p[2], p[0])), outward) < 0;
                const ordered = flip ? [tri[0], tri[2], tri[1]] : tri;
                if (length3(cross3(sub3(p[1], p[0]), sub3(p[2], p[0]))) < 1e-12) continue;
                for (const [u, v] of ordered) corner(u, v);
            }
        }
    }
    return { positions, normals };
}

// ---------- faces and parts ----------

// A finished part's faces by id: where each one's triangles are, its area
// and its box, to reuse a face that is still the same.
function finishedFaces(part) {
    const out = new Map();
    if (!part?.triangles || !part.faceIds) return out;
    const t = part.triangles;
    part.faceIds.forEach((id, k) => {
        const from = part.faceStarts[k] * 9;
        const to = k + 1 < part.faceStarts.length ? part.faceStarts[k + 1] * 9 : t.length;
        let area = 0;
        const lo = [Infinity, Infinity, Infinity];
        const hi = [-Infinity, -Infinity, -Infinity];
        for (let i = from; i + 8 < to; i += 9) {
            const a = [t[i], t[i + 1], t[i + 2]];
            const b = [t[i + 3], t[i + 4], t[i + 5]];
            const c = [t[i + 6], t[i + 7], t[i + 8]];
            area += length3(cross3(sub3(b, a), sub3(c, a))) / 2;
            for (const p of [a, b, c]) for (let m = 0; m < 3; m++) { lo[m] = Math.min(lo[m], p[m]); hi[m] = Math.max(hi[m], p[m]); }
        }
        out.set(id, { from, to, area, box: lo.concat(hi) });
    });
    return out;
}

// Whether a finished face is the face described: same area and box.
function sameFace(face, finished) {
    if (!finished || !face.box) return false;
    const area = face.area * CM * CM;
    if (!(area > 0) || Math.abs(finished.area - area) > area * 0.005) return false;
    const size = Math.max(face.box[3] - face.box[0], face.box[4] - face.box[1], face.box[5] - face.box[2]) * CM;
    return face.box.every((v, k) => Math.abs(v * CM - finished.box[k]) <= size * 0.01 + 0.002);
}

// One part's triangles, normals and faces from its exact shape, reusing
// `finished` (the part as the finished Part Studio has it) for faces whose
// surface Onshape describes only by kind.
export function meshPart(brep, finished = null) {
    const edgeRuns = (brep.edges || []).map((edge) => {
        try { return edgePoints(edge); } catch { return []; }
    });
    const reuse = finishedFaces(finished);
    const triangles = [];
    const normals = [];
    let filled = 0;
    const faceStarts = [];
    const faceIds = [];
    let approximate = 0;
    for (const face of brep.faces || []) {
        const loops = [];
        for (const loop of face.loops || []) {
            const ring = [];
            for (const [at, forward] of loop) {
                let points = edgeRuns[at] || [];
                if (!forward) points = points.slice().reverse();
                for (const p of points) if (!ring.length || distance3(ring[ring.length - 1], p) > 1e-7) ring.push(p);
            }
            if (ring.length > 1 && distance3(ring[0], ring[ring.length - 1]) < 1e-7) ring.pop();
            if (ring.length >= 2) loops.push(ring);
        }
        let piece = null;
        // A reader can bring its own surface, already in centimetres.
        const surface = face.make ? face.make(loops) : surfaceOf(face.surface, loops, face.box, face.spline);
        // Which way the face looks against its surface's own normal, where
        // the reader knows it.
        if (surface && face.outside) surface.outside = face.outside;
        if (!surface) {
            const same = reuse.get(face.id);
            if (same && sameFace(face, same)) {
                piece = {
                    positions: finished.triangles.subarray(same.from, same.to),
                    normals: finished.normals ? finished.normals.subarray(same.from, same.to) : null,
                };
            }
        }
        if (!piece && !loops.length && face.surface) piece = closedSurface(face.surface);
        if (!piece) {
            if (!loops.length) continue;
            if (!surface) approximate++;
            try { piece = tessellateLoops(surface, loops); } catch { piece = null; }
        }
        if (!piece?.positions?.length) continue;
        faceStarts.push(filled / 9);
        faceIds.push(face.id);
        triangles.push(piece.positions);
        filled += piece.positions.length;
        if (piece.normals && piece.normals.length === piece.positions.length) normals.push(piece.normals);
        else {
            const p = piece.positions;
            const flat = [];
            for (let k = 0; k < p.length; k += 9) {
                const n = unit3(cross3(sub3([p[k + 3], p[k + 4], p[k + 5]], [p[k], p[k + 1], p[k + 2]]), sub3([p[k + 6], p[k + 7], p[k + 8]], [p[k], p[k + 1], p[k + 2]])));
                flat.push(...n, ...n, ...n);
            }
            normals.push(flat);
        }
    }
    return {
        // Each run of a face's numbers, joined.
        triangles: Float32Array.from(kernels.join(triangles)),
        normals: Float32Array.from(kernels.join(normals)),
        faceStarts: Uint32Array.from(faceStarts.length ? faceStarts : [0]),
        faceIds,
        approximate,
    };
}
