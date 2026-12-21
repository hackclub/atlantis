// Draws Fusion bodies from their exact geometry (B-rep), for the bodies a
// design file has no display mesh of: Fusion saves meshes only for what was
// shown, but every body's B-rep is in Breps.BlobParts.
//
// The .smbh file there is Autodesk ShapeManager's binary format (an ACIS
// SAB file, "ASM BinaryFile4"): a list of records, each a run of tagged
// values ending in 0x11. The records before "Begin-of-ASM-History-Data" are
// the design as saved, starting with one "body" per Fusion body, in the
// design's own order; a body used up by a later feature has no faces. The
// rest is undo history and is skipped.
//
// A body is lumps of shells of faces; a face lies on a surface and is
// bounded by loops of coedges, each one use of an edge on a curve between
// two vertices. This reads planes, cylinders and cones, spheres and tori
// exactly, and edges that are lines, arcs or B-spline curves; a face on a
// blend or other procedural surface is drawn from its boundary only.
//
// Pure, with no imports, like fusion_format.js. Lengths are centimetres.

import { readHistory, modelAt } from './fusion_history.js';

// ---------- reading the records ----------

const text = new TextDecoder('latin1');

// Every record, each a list of [tag, value] tokens: 'p' pointer, 'i'
// integer, 'd' double, 's' string, 'b' logical, 'id' and 'sub' a record or
// sub-type name, '3' a position or vector, '{' and '}' a sub-type's bounds.
export function readSab(bytes) {
    const magic = 'ASM BinaryFile4';
    if (text.decode(bytes.subarray(0, magic.length)) !== magic) throw new Error('not an ASM binary file');
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let at = magic.length + 16;
    const records = [];
    let tokens = [];
    const string = (start, length) => text.decode(bytes.subarray(start, start + length));
    while (at < bytes.length) {
        const tag = bytes[at++];
        switch (tag) {
            case 0x02: tokens.push(['i', bytes[at]]); at += 1; break;
            case 0x03: tokens.push(['i', view.getInt16(at, true)]); at += 2; break;
            case 0x04: tokens.push(['i', view.getInt32(at, true)]); at += 4; break;
            case 0x05: tokens.push(['d', view.getFloat32(at, true)]); at += 4; break;
            case 0x06: tokens.push(['d', view.getFloat64(at, true)]); at += 8; break;
            case 0x07: { const n = bytes[at]; tokens.push(['s', string(at + 1, n)]); at += 1 + n; break; }
            case 0x08: { const n = view.getUint16(at, true); tokens.push(['s', string(at + 2, n)]); at += 2 + n; break; }
            case 0x09: case 0x12: { const n = view.getUint32(at, true); tokens.push(['s', string(at + 4, n)]); at += 4 + n; break; }
            case 0x0a: tokens.push(['b', true]); break;
            case 0x0b: tokens.push(['b', false]); break;
            case 0x0c: tokens.push(['p', view.getInt32(at, true)]); at += 4; break;
            case 0x0d: { const n = bytes[at]; tokens.push(['id', string(at + 1, n)]); at += 1 + n; break; }
            case 0x0e: { const n = bytes[at]; tokens.push(['sub', string(at + 1, n)]); at += 1 + n; break; }
            case 0x0f: tokens.push(['{']); break;
            case 0x10: tokens.push(['}']); break;
            case 0x11: records.push(tokens); tokens = []; break;
            case 0x13: case 0x14:
                tokens.push(['3', [view.getFloat64(at, true), view.getFloat64(at + 8, true), view.getFloat64(at + 16, true)]]);
                at += 24;
                break;
            case 0x15: tokens.push(['i', view.getInt32(at, true)]); at += 4; break;
            case 0x16: tokens.push(['2', [view.getFloat64(at, true), view.getFloat64(at + 8, true)]]); at += 16; break;
            default: return withSubtypes(records); // a tag this doesn't know: stop with what is read
        }
    }
    return withSubtypes(records);
}

// A sub-type written before is written again as "ref n": the n-th sub-type
// in the file, counting every one that isn't itself a reference, nested
// ones included, in the order they start. Each record's references are
// swapped for what they point to.
function withSubtypes(records) {
    const subtypes = [];
    const closing = (tokens, from) => {
        let depth = 0;
        for (let k = from; k < tokens.length; k++) {
            if (tokens[k][0] === '{') depth++;
            else if (tokens[k][0] === '}' && --depth === 0) return k;
        }
        return tokens.length - 1;
    };
    for (const tokens of records) {
        for (let k = 0; k < tokens.length; k++) {
            if (tokens[k][0] !== '{') continue;
            const next = tokens[k + 1];
            if (next && next[0] === 'id' && next[1] === 'ref') continue;
            subtypes.push({ tokens, from: k, to: null });
        }
    }
    const expand = (tokens, depth = 0) => {
        if (depth > 8 || !tokens.some((t, k) => t[0] === '{' && tokens[k + 1]?.[1] === 'ref')) return tokens;
        const out = [];
        for (let k = 0; k < tokens.length; k++) {
            const next = tokens[k + 1];
            if (tokens[k][0] === '{' && next && next[0] === 'id' && next[1] === 'ref') {
                const target = subtypes[tokens[k + 2]?.[1]];
                if (target) {
                    if (target.to === null) target.to = closing(target.tokens, target.from);
                    out.push(...expand(target.tokens.slice(target.from, target.to + 1), depth + 1));
                }
                k = closing(tokens, k);
                continue;
            }
            out.push(tokens[k]);
        }
        return out;
    };
    return records.map((tokens) => expand(tokens));
}

// A record's type, as "ellipse-curve": its sub-type names, then its name.
function typeOf(record) {
    let sub = '';
    for (const [tag, value] of record) {
        if (tag === 'sub') sub += `${value}-`;
        else if (tag === 'id') return sub + value;
    }
    return sub;
}

// The record's values of one kind, in order, up to its first sub-type.
function values(record, kind) {
    const out = [];
    for (const token of record) {
        if (token[0] === '{') break;
        if (token[0] === kind) out.push(token[1]);
    }
    return out;
}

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

// ---------- curves ----------

// A B-spline (or NURBS) curve from the "nubs"/"nurbs" data at `at` in a
// record's tokens. ACIS writes each distinct knot with its multiplicity,
// the end ones one short of a clamped knot vector.
function readSpline(tokens, at) {
    const rational = tokens[at][1] === 'nurbs';
    let k = at + 1;
    const next = () => tokens[k++][1];
    const degree = next();
    next(); // open, closed or periodic
    const distinct = next();
    const knots = [];
    for (let n = 0; n < distinct; n++) {
        const knot = next();
        let times = next();
        if (n === 0 || n === distinct - 1) times += 1;
        for (let m = 0; m < times; m++) knots.push(knot);
    }
    const count = knots.length - degree - 1;
    const points = [];
    const weights = [];
    for (let n = 0; n < count; n++) {
        points.push([next(), next(), next()]);
        weights.push(rational ? next() : 1);
    }
    return { degree, knots, points, weights };
}

function evalSpline(spline, t) {
    const { degree, knots, points, weights } = spline;
    const lo = knots[degree];
    const hi = knots[knots.length - degree - 1];
    t = Math.min(hi, Math.max(lo, t));
    let span = degree;
    while (span < knots.length - degree - 2 && t >= knots[span + 1]) span++;
    // De Boor on homogeneous points.
    const d = [];
    for (let j = 0; j <= degree; j++) {
        const p = points[span - degree + j];
        const w = weights[span - degree + j];
        d.push([p[0] * w, p[1] * w, p[2] * w, w]);
    }
    for (let r = 1; r <= degree; r++) {
        for (let j = degree; j >= r; j--) {
            const i = span - degree + j;
            const denominator = knots[i + degree - r + 1] - knots[i];
            const alpha = denominator ? (t - knots[i]) / denominator : 0;
            for (let c = 0; c < 4; c++) d[j][c] = (1 - alpha) * d[j - 1][c] + alpha * d[j][c];
        }
    }
    const [x, y, z, w] = d[degree];
    return [x / w, y / w, z / w];
}

// A B-spline (or NURBS) surface from "nubs"/"nurbs" at `at`: degrees,
// closures, singularities, knots in u then v, then the control points,
// u running fastest.
function readSplineSurface(tokens, at) {
    const rational = tokens[at][1] === 'nurbs';
    let k = at + 1;
    const next = () => tokens[k++][1];
    const du = next();
    const dv = next();
    next(); next(); next(); next(); // closures and singularities
    const nu = next();
    const nv = next();
    const knotsOf = (count, degree) => {
        const knots = [];
        for (let n = 0; n < count; n++) {
            const knot = next();
            let times = next();
            if (n === 0 || n === count - 1) times += 1;
            for (let m = 0; m < times; m++) knots.push(knot);
        }
        return knots;
    };
    const ku = knotsOf(nu, du);
    const kv = knotsOf(nv, dv);
    const cu = ku.length - du - 1;
    const cv = kv.length - dv - 1;
    const points = Array.from({ length: cu }, () => []);
    for (let j = 0; j < cv; j++) {
        for (let i = 0; i < cu; i++) {
            const p = [next(), next(), next()];
            points[i][j] = { p, w: rational ? next() : 1 };
        }
    }
    return { du, dv, ku, kv, points };
}

// The B-spline basis functions of `degree` at t, and the first one's index.
function basis(knots, degree, t) {
    const lo = knots[degree];
    const hi = knots[knots.length - degree - 1];
    t = Math.min(hi, Math.max(lo, t));
    let span = degree;
    while (span < knots.length - degree - 2 && t >= knots[span + 1]) span++;
    const n = [1];
    const left = [];
    const right = [];
    for (let j = 1; j <= degree; j++) {
        left[j] = t - knots[span + 1 - j];
        right[j] = knots[span + j] - t;
        let saved = 0;
        for (let r = 0; r < j; r++) {
            const denominator = right[r + 1] + left[j - r];
            const temp = denominator ? n[r] / denominator : 0;
            n[r] = saved + right[r + 1] * temp;
            saved = left[j - r] * temp;
        }
        n[j] = saved;
    }
    return { first: span - degree, n };
}

function evalSplineSurface(surface, u, v) {
    const bu = basis(surface.ku, surface.du, u);
    const bv = basis(surface.kv, surface.dv, v);
    let x = 0; let y = 0; let z = 0; let w = 0;
    for (let i = 0; i <= surface.du; i++) {
        const row = surface.points[bu.first + i];
        if (!row) continue;
        for (let j = 0; j <= surface.dv; j++) {
            const c = row[bv.first + j];
            if (!c) continue;
            const f = bu.n[i] * bv.n[j] * c.w;
            x += c.p[0] * f; y += c.p[1] * f; z += c.p[2] * f; w += f;
        }
    }
    return w ? [x / w, y / w, z / w] : [x, y, z];
}

// The surface's B-spline approximation: the first "nubs"/"nurbs" surface
// written directly inside its definition (not inside a curve or surface
// it is built from).
function splineSurfaceOf(record) {
    const start = record.findIndex((token) => token[0] === '{');
    if (start < 0) return null;
    let depth = 0;
    for (let k = start; k < record.length; k++) {
        const [tag, value] = record[k];
        if (tag === '{') depth++;
        else if (tag === '}') depth--;
        else if (depth === 1 && tag === 'id' && (value === 'nubs' || value === 'nurbs') && record[k + 4]?.[0] === 'i') {
            try { return readSplineSurface(record, k); } catch { return null; }
        }
    }
    return null;
}

// A curve record as a function of its parameter, or null for a line.
function curveOf(record) {
    const type = typeOf(record);
    if (type === 'ellipse-curve') {
        const [centre, normal, major] = values(record, '3');
        const ratio = values(record, 'd')[0] ?? 1;
        const minor = scale3(cross3(unit3(normal), major), ratio);
        return (t) => add3(centre, add3(scale3(major, Math.cos(t)), scale3(minor, Math.sin(t))));
    }
    if (type === 'intcurve-curve') {
        const at = record.findIndex(([tag, value]) => tag === 'id' && (value === 'nubs' || value === 'nurbs'));
        if (at < 0) return null;
        const spline = readSpline(record, at);
        const curve = (t) => evalSpline(spline, t);
        curve.spline = true;
        return curve;
    }
    return null;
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
    return {
        kind: 'sphere',
        describe: () => ({ kind: 'sphere', point: centre, radius }),
        toUv: (p) => {
            const q = sub3(p, centre);
            return [Math.atan2(dot3(q, b), dot3(q, a)), Math.asin(Math.max(-1, Math.min(1, dot3(q, pole) / radius)))];
        },
        fromUv: ([lon, lat]) => add3(centre, scale3(add3(scale3(add3(scale3(a, Math.cos(lon)), scale3(b, Math.sin(lon))), Math.cos(lat)),
            scale3(pole, Math.sin(lat))), radius)),
        normal: (p) => unit3(sub3(p, centre)),
        periodic: [true, false],
        step: [angleStep(radius), angleStep(radius)],
    };
}

// A vertex blend (where three fillets meet) has no surface this reads, but
// where the fillets have one radius it is a piece of a sphere: the sphere
// through its boundary, when one fits to within 1% of its radius.
function sphereThrough(points) {
    const fit = fitSphere(points);
    if (!fit) return null;
    const { centre, radius, worst, c, span } = fit;
    if (worst > radius * 0.01 || radius > span * 20) return null;
    // The pole across the patch, so the patch sits on the equator, away
    // from the poles where longitude pinches.
    const out = unit3(sub3(c, centre));
    const pole = across(out);
    return sphereSurface(centre, radius, out, pole);
}

// The sphere nearest the points (least squares), how far the worst point
// is from it, their centroid and how far they spread from it.
function fitSphere(points) {
    if (points.length < 8) return null;
    const c = scale3(points.reduce((sum, p) => add3(sum, p), [0, 0, 0]), 1 / points.length);
    // |p - c|^2 = 2 x.(p - c) + k, by least squares (in x and k).
    const m = Array.from({ length: 4 }, () => [0, 0, 0, 0, 0]);
    for (const p of points) {
        const q = sub3(p, c);
        const row = [2 * q[0], 2 * q[1], 2 * q[2], 1];
        const rhs = dot3(q, q);
        for (let i = 0; i < 4; i++) {
            for (let j = 0; j < 4; j++) m[i][j] += row[i] * row[j];
            m[i][4] += row[i] * rhs;
        }
    }
    for (let i = 0; i < 4; i++) {
        let pivot = i;
        for (let r = i + 1; r < 4; r++) if (Math.abs(m[r][i]) > Math.abs(m[pivot][i])) pivot = r;
        [m[i], m[pivot]] = [m[pivot], m[i]];
        if (Math.abs(m[i][i]) < 1e-18) return null;
        for (let r = 0; r < 4; r++) {
            if (r === i) continue;
            const f = m[r][i] / m[i][i];
            for (let k = i; k < 5; k++) m[r][k] -= f * m[i][k];
        }
    }
    const x = [0, 1, 2, 3].map((i) => m[i][4] / m[i][i]);
    const centre = add3(c, [x[0], x[1], x[2]]);
    const radius = Math.sqrt(Math.max(0, x[3] + dot3(x.slice(0, 3), x.slice(0, 3))));
    if (!(radius > 0)) return null;
    let worst = 0;
    for (const p of points) worst = Math.max(worst, Math.abs(length3(sub3(p, centre)) - radius));
    const span = Math.max(...points.map((p) => length3(sub3(p, c))));
    return { centre, radius, worst, c, span };
}

// A rounded patch (where fillets of different radii meet, near enough a
// sphere): heights over the plane that put each point on that sphere, its
// radius eased at each boundary point to pass through it exactly (by
// inverse distance). Returns (x, y) => [height, dh/dx, dh/dy], or null when
// the boundary is too far from any sphere.
function roundFill(points, origin, u, v, normal) {
    const fit = fitSphere(points);
    if (!fit || fit.worst > fit.radius * 0.15 || fit.radius > fit.span * 5) return null;
    const { centre, radius } = fit;
    const local = sub3(centre, origin);
    const [cx, cy, cz] = [dot3(local, u), dot3(local, v), dot3(local, normal)];
    // The side of the sphere the patch is on.
    const side = Math.sign(points.reduce((sum, p) => sum + dot3(sub3(p, centre), normal), 0)) || 1;
    const misses = points.map((p) => {
        const q = sub3(p, origin);
        return [dot3(q, u), dot3(q, v), length3(sub3(p, centre)) - radius];
    });
    const radiusAt = (x, y) => {
        let sum = 0;
        let weights = 0;
        for (const [px, py, r] of misses) {
            const d2 = (x - px) ** 2 + (y - py) ** 2;
            if (d2 < 1e-18) return radius + r;
            const w = 1 / (d2 * d2);
            sum += w * r;
            weights += w;
        }
        return radius + sum / weights;
    };
    const at = (x, y) => {
        const r = radiusAt(x, y);
        const flat = (x - cx) ** 2 + (y - cy) ** 2;
        return cz + side * Math.sqrt(Math.max(0, r * r - flat));
    };
    const h = 1e-5 * (fit.span || 1);
    return (x, y) => {
        const z = at(x, y);
        return [z, (at(x + h, y) - z) / h, (at(x, y + h) - z) / h];
    };
}

// A surface record as what tessellating a face on it needs: `toUv` and
// `fromUv` map between space and the surface's parameters, `normal` is its
// outward normal at a point, and `periodic` says which parameters wrap
// (by 2pi). `step` is how far apart grid lines are, in each parameter,
// for a curved surface; a plane needs none.
// A plane through `origin`, its u direction `rawU` (any, if not given).
export function planeSurface(origin, rawNormal, rawU = null) {
    if (!rawU) rawU = across(unit3(rawNormal));
    const n = unit3(rawNormal);
    const u = unit3(rawU);
    const v = cross3(n, u);
    return {
        kind: 'plane',
        describe: () => ({ kind: 'plane', point: origin, normal: n }),
        toUv: (p) => { const q = sub3(p, origin); return [dot3(q, u), dot3(q, v)]; },
        fromUv: ([a, b]) => add3(origin, add3(scale3(u, a), scale3(v, b))),
        normal: () => n,
        periodic: [false, false],
    };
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
        toUv: (p) => { const q = sub3(p, centre); return [Math.atan2(dot3(q, b), dot3(q, a)), dot3(q, axis)]; },
        fromUv: ([angle, h]) => {
            const r = surface.radius + surface.slope * h;
            return add3(centre, add3(scale3(axis, h), add3(scale3(a, r * Math.cos(angle)), scale3(b, r * Math.sin(angle)))));
        },
        normal: (p) => {
            const q = sub3(p, centre);
            const h = dot3(q, axis);
            const radial = unit3(sub3(q, scale3(axis, h)));
            return unit3(sub3(radial, scale3(axis, surface.slope)));
        },
        periodic: [true, false],
        get step() { return [angleStep(Math.max(Math.abs(surface.radius), 1e-6)), Infinity]; },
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

// A torus about `rawNormal`, `rawA` where its angle starts.
export function torusSurface(centre, rawNormal, rawA, major, minor) {
    const n = unit3(rawNormal);
    const a = rawA ? unit3(sub3(rawA, scale3(n, dot3(rawA, n)))) : across(n);
    const b = cross3(n, a);
    return {
        kind: 'torus',
        describe: () => ({ kind: 'torus', point: centre, axis: n, major, minor: Math.abs(minor) }),
        toUv: (p) => {
            const q = sub3(p, centre);
            const h = dot3(q, n);
            const x = dot3(q, a);
            const y = dot3(q, b);
            return [Math.atan2(y, x), Math.atan2(h, Math.hypot(x, y) - major)];
        },
        fromUv: ([u, v]) => {
            const r = major + Math.abs(minor) * Math.cos(v);
            return add3(centre, add3(scale3(n, Math.abs(minor) * Math.sin(v)), add3(scale3(a, r * Math.cos(u)), scale3(b, r * Math.sin(u)))));
        },
        normal: (p) => {
            const q = sub3(p, centre);
            const h = dot3(q, n);
            const ring = scale3(unit3(sub3(q, scale3(n, h))), major);
            return unit3(sub3(q, ring));
        },
        periodic: [true, true],
        step: [angleStep(Math.abs(major) + Math.abs(minor)), Math.min(Math.PI / 12, angleStep(minor))],
    };
}

// A B-spline surface: {du, dv, ku, kv, points[i][j] = {p, w}}.
export function splineSurface(spline) {
    const u0 = spline.ku[spline.du];
    const u1 = spline.ku[spline.ku.length - spline.du - 1];
    const v0 = spline.kv[spline.dv];
    const v1 = spline.kv[spline.kv.length - spline.dv - 1];
    const raw = (u, v) => evalSplineSurface(spline, u, v);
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
    const fromU = (U) => {
        if (!closedU) return U;
        const t = (((U / TWO_PI) % 1) + 1) % 1;
        return u0 + (u1 - u0) * t;
    };
    const fromV = (V) => {
        if (!closedV) return V;
        const t = (((V / TWO_PI) % 1) + 1) % 1;
        return v0 + (v1 - v0) * t;
    };
    const at = (U, V) => raw(fromU(U), fromV(V));
    // A coarse grid to start the search for a point's parameters from.
    const grid = [];
    const steps = 16;
    for (let i = 0; i <= steps; i++) {
        for (let j = 0; j <= steps; j++) {
            const u = u0 + ((u1 - u0) * i) / steps;
            const v = v0 + ((v1 - v0) * j) / steps;
            grid.push([u, v, raw(u, v)]);
        }
    }
    const hu = (u1 - u0) * 1e-5 || 1e-6;
    const hv = (v1 - v0) * 1e-5 || 1e-6;
    const rawDerivatives = (u, v) => {
        const p = raw(u, v);
        // One-sided at the far ends of the domain.
        const su = u + hu <= u1 ? scale3(sub3(raw(u + hu, v), p), 1 / hu) : scale3(sub3(p, raw(u - hu, v)), 1 / hu);
        const sv = v + hv <= v1 ? scale3(sub3(raw(u, v + hv), p), 1 / hv) : scale3(sub3(p, raw(u, v - hv)), 1 / hv);
        return [p, su, sv];
    };
    const rawNormal = (u, v) => {
        let [, su, sv] = rawDerivatives(u, v);
        let n = cross3(su, sv);
        if (length3(n) < 1e-12) {
            // At a pole: the normal of a point just off it.
            const du = Math.min(u1, Math.max(u0, u + (u1 - u0) * (u < (u0 + u1) / 2 ? 1e-3 : -1e-3)));
            const dv = Math.min(v1, Math.max(v0, v + (v1 - v0) * (v < (v0 + v1) / 2 ? 1e-3 : -1e-3)));
            [, su, sv] = rawDerivatives(du, dv);
            n = cross3(su, sv);
        }
        return unit3(n);
    };
    const surface = {
        kind: 'spline',
        describe: () => ({ kind: 'spline' }),
        toUv: (point) => {
            let best = grid[0];
            let bestDistance = Infinity;
            for (const g of grid) {
                const d = distance3(g[2], point);
                if (d < bestDistance) { bestDistance = d; best = g; }
            }
            let [u, v] = best;
            // Newton's method on the distance, kept inside the domain.
            for (let n = 0; n < 16; n++) {
                const [p, su, sv] = rawDerivatives(u, v);
                const r = sub3(point, p);
                const a = dot3(su, su); const b = dot3(su, sv); const c = dot3(sv, sv);
                const det = a * c - b * b;
                if (Math.abs(det) < 1e-18) break;
                const ru = dot3(r, su); const rv = dot3(r, sv);
                const du = (c * ru - b * rv) / det;
                const dv = (a * rv - b * ru) / det;
                u = Math.min(u1, Math.max(u0, u + du));
                v = Math.min(v1, Math.max(v0, v + dv));
                if (Math.abs(du) < (u1 - u0) * 1e-9 && Math.abs(dv) < (v1 - v0) * 1e-9) break;
            }
            return [toU(u), toV(v)];
        },
        fromUv: ([U, V]) => at(U, V),
        normalUv: ([U, V]) => rawNormal(fromU(U), fromV(V)),
        normal: (point) => surface.normalUv(surface.toUv(point)),
        periodic: [closedU, closedV],
        // The pole a face round it reaches, on the high or low side of the
        // other parameter, if there is one.
        poleAt: (axis, high) => {
            const list = axis === 0 ? poles.v : poles.u;
            const [lo, hi] = axis === 0 ? [toV(v0), toV(v1)] : [toU(u0), toU(u1)];
            if (high) return list[1] ? hi : null;
            return list[0] ? lo : null;
        },
        step: [closedU ? TWO_PI / 48 : (u1 - u0) / 16, closedV ? TWO_PI / 48 : (v1 - v0) / 16],
    };
    return surface;
}

function surfaceOf(record) {
    const type = typeOf(record);
    const vectors = values(record, '3');
    const numbers = values(record, 'd');
    if (type === 'plane-surface') {
        const [origin, rawNormal, rawU] = vectors;
        return planeSurface(origin, rawNormal, rawU);
    }
    if (type === 'cone-surface') {
        const [centre, rawAxis, major] = vectors;
        const [, sine = 0, cosine = 1] = numbers;
        return coneSurface(centre, rawAxis, major, sine, cosine);
    }
    if (type === 'sphere-surface') {
        const [centre, rawA, rawPole] = vectors;
        return sphereSurface(centre, Math.abs(numbers[0]), rawA, rawPole);
    }
    if (type === 'torus-surface') {
        const [centre, rawNormal, rawA] = vectors;
        const [major, minor] = numbers;
        return torusSurface(centre, rawNormal, rawA, major, minor);
    }
    if (type === 'spline-surface') {
        const spline = splineSurfaceOf(record);
        return spline ? splineSurface(spline) : null;
    }
    return null;
}

// ---------- polygons in a plane ----------

function signedArea(polygon) {
    let area = 0;
    for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
        area += (polygon[j][0] - polygon[i][0]) * (polygon[j][1] + polygon[i][1]);
    }
    return area / 2;
}

// A port of mapbox/earcut 2.2 (ISC licence, Copyright (c) 2016 Mapbox):
// triangulates a polygon with holes. `data` is flat [x0, y0, x1, y1, ...],
// `holeIndices` where each hole starts (in points). Returns index triples.
function earcut(data, holeIndices) {
    const hasHoles = holeIndices && holeIndices.length;
    const outerLen = hasHoles ? holeIndices[0] * 2 : data.length;
    let outerNode = linkedList(data, 0, outerLen, 2, true);
    const triangles = [];
    if (!outerNode || outerNode.next === outerNode.prev) return triangles;
    let minX; let minY; let invSize;
    if (hasHoles) outerNode = eliminateHoles(data, holeIndices, outerNode);
    if (data.length > 80 * 2) {
        minX = Infinity; minY = Infinity;
        let maxX = -Infinity; let maxY = -Infinity;
        for (let i = 0; i < outerLen; i += 2) {
            const x = data[i]; const y = data[i + 1];
            if (x < minX) minX = x; if (y < minY) minY = y;
            if (x > maxX) maxX = x; if (y > maxY) maxY = y;
        }
        invSize = Math.max(maxX - minX, maxY - minY);
        invSize = invSize !== 0 ? 32767 / invSize : 0;
    }
    earcutLinked(outerNode, triangles, 2, minX, minY, invSize, 0);
    return triangles;
}

function linkedList(data, start, end, dim, clockwise) {
    let last;
    if (clockwise === (signedAreaFlat(data, start, end, dim) > 0)) {
        for (let i = start; i < end; i += dim) last = insertNode(i, data[i], data[i + 1], last);
    } else {
        for (let i = end - dim; i >= start; i -= dim) last = insertNode(i, data[i], data[i + 1], last);
    }
    if (last && equals(last, last.next)) { removeNode(last); last = last.next; }
    return last;
}

function filterPoints(start, end) {
    if (!start) return start;
    if (!end) end = start;
    let p = start; let again;
    do {
        again = false;
        if (!p.steiner && (equals(p, p.next) || area(p.prev, p, p.next) === 0)) {
            removeNode(p);
            p = end = p.prev;
            if (p === p.next) break;
            again = true;
        } else {
            p = p.next;
        }
    } while (again || p !== end);
    return end;
}

function earcutLinked(ear, triangles, dim, minX, minY, invSize, pass) {
    if (!ear) return;
    if (!pass && invSize) indexCurve(ear, minX, minY, invSize);
    let stop = ear; let prev; let next;
    while (ear.prev !== ear.next) {
        prev = ear.prev; next = ear.next;
        if (invSize ? isEarHashed(ear, minX, minY, invSize) : isEar(ear)) {
            triangles.push([prev.i / dim, ear.i / dim, next.i / dim]);
            removeNode(ear);
            ear = next.next; stop = next.next;
            continue;
        }
        ear = next;
        if (ear === stop) {
            if (!pass) earcutLinked(filterPoints(ear), triangles, dim, minX, minY, invSize, 1);
            else if (pass === 1) { ear = cureLocalIntersections(filterPoints(ear), triangles, dim); earcutLinked(ear, triangles, dim, minX, minY, invSize, 2); }
            else if (pass === 2) splitEarcut(ear, triangles, dim, minX, minY, invSize);
            break;
        }
    }
}

function isEar(ear) {
    const a = ear.prev; const b = ear; const c = ear.next;
    if (area(a, b, c) >= 0) return false;
    let p = ear.next.next;
    while (p !== ear.prev) {
        if (pointInTriangle(a.x, a.y, b.x, b.y, c.x, c.y, p.x, p.y) && area(p.prev, p, p.next) >= 0) return false;
        p = p.next;
    }
    return true;
}

function isEarHashed(ear, minX, minY, invSize) {
    const a = ear.prev; const b = ear; const c = ear.next;
    if (area(a, b, c) >= 0) return false;
    const minTX = Math.min(a.x, b.x, c.x); const minTY = Math.min(a.y, b.y, c.y);
    const maxTX = Math.max(a.x, b.x, c.x); const maxTY = Math.max(a.y, b.y, c.y);
    const minZ = zOrder(minTX, minTY, minX, minY, invSize);
    const maxZ = zOrder(maxTX, maxTY, minX, minY, invSize);
    let p = ear.prevZ; let n = ear.nextZ;
    while (p && p.z >= minZ && n && n.z <= maxZ) {
        if (p !== ear.prev && p !== ear.next && pointInTriangle(a.x, a.y, b.x, b.y, c.x, c.y, p.x, p.y) && area(p.prev, p, p.next) >= 0) return false;
        p = p.prevZ;
        if (n !== ear.prev && n !== ear.next && pointInTriangle(a.x, a.y, b.x, b.y, c.x, c.y, n.x, n.y) && area(n.prev, n, n.next) >= 0) return false;
        n = n.nextZ;
    }
    while (p && p.z >= minZ) {
        if (p !== ear.prev && p !== ear.next && pointInTriangle(a.x, a.y, b.x, b.y, c.x, c.y, p.x, p.y) && area(p.prev, p, p.next) >= 0) return false;
        p = p.prevZ;
    }
    while (n && n.z <= maxZ) {
        if (n !== ear.prev && n !== ear.next && pointInTriangle(a.x, a.y, b.x, b.y, c.x, c.y, n.x, n.y) && area(n.prev, n, n.next) >= 0) return false;
        n = n.nextZ;
    }
    return true;
}

function cureLocalIntersections(start, triangles, dim) {
    let p = start;
    do {
        const a = p.prev; const b = p.next.next;
        if (!equals(a, b) && intersects(a, p, p.next, b) && locallyInside(a, b) && locallyInside(b, a)) {
            triangles.push([a.i / dim, p.i / dim, b.i / dim]);
            removeNode(p); removeNode(p.next);
            p = start = b;
        }
        p = p.next;
    } while (p !== start);
    return filterPoints(p);
}

function splitEarcut(start, triangles, dim, minX, minY, invSize) {
    let a = start;
    do {
        let b = a.next.next;
        while (b !== a.prev) {
            if (a.i !== b.i && isValidDiagonal(a, b)) {
                let c = splitPolygon(a, b);
                a = filterPoints(a, a.next);
                c = filterPoints(c, c.next);
                earcutLinked(a, triangles, dim, minX, minY, invSize, 0);
                earcutLinked(c, triangles, dim, minX, minY, invSize, 0);
                return;
            }
            b = b.next;
        }
        a = a.next;
    } while (a !== start);
}

function eliminateHoles(data, holeIndices, outerNode) {
    const queue = [];
    for (let i = 0, len = holeIndices.length; i < len; i++) {
        const start = holeIndices[i] * 2;
        const end = i < len - 1 ? holeIndices[i + 1] * 2 : data.length;
        const list = linkedList(data, start, end, 2, false);
        if (!list) continue;
        if (list === list.next) list.steiner = true;
        queue.push(getLeftmost(list));
    }
    queue.sort((a, b) => a.x - b.x);
    for (let i = 0; i < queue.length; i++) outerNode = eliminateHole(queue[i], outerNode);
    return outerNode;
}

function eliminateHole(hole, outerNode) {
    const bridge = findHoleBridge(hole, outerNode);
    if (!bridge) return outerNode;
    const bridgeReverse = splitPolygon(bridge, hole);
    filterPoints(bridgeReverse, bridgeReverse.next);
    return filterPoints(bridge, bridge.next);
}

function findHoleBridge(hole, outerNode) {
    let p = outerNode;
    const hx = hole.x; const hy = hole.y;
    let qx = -Infinity; let m;
    do {
        if (hy <= p.y && hy >= p.next.y && p.next.y !== p.y) {
            const x = p.x + ((hy - p.y) * (p.next.x - p.x)) / (p.next.y - p.y);
            if (x <= hx && x > qx) {
                qx = x;
                m = p.x < p.next.x ? p : p.next;
                if (x === hx) return m;
            }
        }
        p = p.next;
    } while (p !== outerNode);
    if (!m) return null;
    const stop = m; const mx = m.x; const my = m.y;
    let tanMin = Infinity;
    p = m;
    do {
        if (hx >= p.x && p.x >= mx && hx !== p.x &&
            pointInTriangle(hy < my ? hx : qx, hy, mx, my, hy < my ? qx : hx, hy, p.x, p.y)) {
            const tan = Math.abs(hy - p.y) / (hx - p.x);
            if (locallyInside(p, hole) && (tan < tanMin || (tan === tanMin && (p.x > m.x || (p.x === m.x && sectorContainsSector(m, p)))))) {
                m = p; tanMin = tan;
            }
        }
        p = p.next;
    } while (p !== stop);
    return m;
}

function sectorContainsSector(m, p) { return area(m.prev, m, p.prev) < 0 && area(p.next, m, m.next) < 0; }

function indexCurve(start, minX, minY, invSize) {
    let p = start;
    do {
        if (p.z === 0) p.z = zOrder(p.x, p.y, minX, minY, invSize);
        p.prevZ = p.prev; p.nextZ = p.next; p = p.next;
    } while (p !== start);
    p.prevZ.nextZ = null; p.prevZ = null;
    sortLinked(p);
}

function sortLinked(list) {
    let inSize = 1; let numMerges;
    do {
        let p = list; let e; let tail = null;
        list = null; numMerges = 0;
        while (p) {
            numMerges++;
            let q = p; let pSize = 0;
            for (let i = 0; i < inSize; i++) { pSize++; q = q.nextZ; if (!q) break; }
            let qSize = inSize;
            while (pSize > 0 || (qSize > 0 && q)) {
                if (pSize !== 0 && (qSize === 0 || !q || p.z <= q.z)) { e = p; p = p.nextZ; pSize--; }
                else { e = q; q = q.nextZ; qSize--; }
                if (tail) tail.nextZ = e; else list = e;
                e.prevZ = tail; tail = e;
            }
            p = q;
        }
        tail.nextZ = null;
        inSize *= 2;
    } while (numMerges > 1);
    return list;
}

function zOrder(x, y, minX, minY, invSize) {
    x = ((x - minX) * invSize) | 0; y = ((y - minY) * invSize) | 0;
    x = (x | (x << 8)) & 0x00ff00ff; x = (x | (x << 4)) & 0x0f0f0f0f; x = (x | (x << 2)) & 0x33333333; x = (x | (x << 1)) & 0x55555555;
    y = (y | (y << 8)) & 0x00ff00ff; y = (y | (y << 4)) & 0x0f0f0f0f; y = (y | (y << 2)) & 0x33333333; y = (y | (y << 1)) & 0x55555555;
    return x | (y << 1);
}

function getLeftmost(start) {
    let p = start; let leftmost = start;
    do {
        if (p.x < leftmost.x || (p.x === leftmost.x && p.y < leftmost.y)) leftmost = p;
        p = p.next;
    } while (p !== start);
    return leftmost;
}

function pointInTriangle(ax, ay, bx, by, cx, cy, px, py) {
    return (cx - px) * (ay - py) >= (ax - px) * (cy - py) &&
        (ax - px) * (by - py) >= (bx - px) * (ay - py) &&
        (bx - px) * (cy - py) >= (cx - px) * (by - py);
}

function isValidDiagonal(a, b) {
    return a.next.i !== b.i && a.prev.i !== b.i && !intersectsPolygon(a, b) &&
        ((locallyInside(a, b) && locallyInside(b, a) && middleInside(a, b) &&
            (area(a.prev, a, b.prev) || area(a, b.prev, b))) ||
            (equals(a, b) && area(a.prev, a, a.next) > 0 && area(b.prev, b, b.next) > 0));
}

function area(p, q, r) { return (q.y - p.y) * (r.x - q.x) - (q.x - p.x) * (r.y - q.y); }
function equals(p1, p2) { return p1.x === p2.x && p1.y === p2.y; }

function intersects(p1, q1, p2, q2) {
    const o1 = sign(area(p1, q1, p2)); const o2 = sign(area(p1, q1, q2));
    const o3 = sign(area(p2, q2, p1)); const o4 = sign(area(p2, q2, q1));
    if (o1 !== o2 && o3 !== o4) return true;
    if (o1 === 0 && onSegment(p1, p2, q1)) return true;
    if (o2 === 0 && onSegment(p1, q2, q1)) return true;
    if (o3 === 0 && onSegment(p2, p1, q2)) return true;
    if (o4 === 0 && onSegment(p2, q1, q2)) return true;
    return false;
}
function onSegment(p, q, r) { return q.x <= Math.max(p.x, r.x) && q.x >= Math.min(p.x, r.x) && q.y <= Math.max(p.y, r.y) && q.y >= Math.min(p.y, r.y); }
function sign(num) { return num > 0 ? 1 : num < 0 ? -1 : 0; }

function intersectsPolygon(a, b) {
    let p = a;
    do {
        if (p.i !== a.i && p.next.i !== a.i && p.i !== b.i && p.next.i !== b.i && intersects(p, p.next, a, b)) return true;
        p = p.next;
    } while (p !== a);
    return false;
}

function locallyInside(a, b) {
    return area(a.prev, a, a.next) < 0
        ? area(a, b, a.next) >= 0 && area(a, a.prev, b) >= 0
        : area(a, b, a.prev) < 0 || area(a, a.next, b) < 0;
}

function middleInside(a, b) {
    let p = a; let inside = false;
    const px = (a.x + b.x) / 2; const py = (a.y + b.y) / 2;
    do {
        if (((p.y > py) !== (p.next.y > py)) && p.next.y !== p.y && (px < ((p.next.x - p.x) * (py - p.y)) / (p.next.y - p.y) + p.x)) inside = !inside;
        p = p.next;
    } while (p !== a);
    return inside;
}

function splitPolygon(a, b) {
    const a2 = createNode(a.i, a.x, a.y); const b2 = createNode(b.i, b.x, b.y);
    const an = a.next; const bp = b.prev;
    a.next = b; b.prev = a;
    a2.next = an; an.prev = a2;
    b2.next = a2; a2.prev = b2;
    bp.next = b2; b2.prev = bp;
    return b2;
}

function insertNode(i, x, y, last) {
    const p = createNode(i, x, y);
    if (!last) { p.prev = p; p.next = p; }
    else { p.next = last.next; p.prev = last; last.next.prev = p; last.next = p; }
    return p;
}

function removeNode(p) {
    p.next.prev = p.prev; p.prev.next = p.next;
    if (p.prevZ) p.prevZ.nextZ = p.nextZ;
    if (p.nextZ) p.nextZ.prevZ = p.prevZ;
}

function createNode(i, x, y) {
    return { i, x, y, prev: null, next: null, z: 0, prevZ: null, nextZ: null, steiner: false };
}

function signedAreaFlat(data, start, end, dim) {
    let sum = 0;
    for (let i = start, j = end - dim; i < end; i += dim) {
        sum += (data[j] - data[i]) * (data[i + 1] + data[j + 1]);
        j = i;
    }
    return sum;
}

// Triangles (index triples into `points`) filling the polygon `outer`
// less its `holes`, each a list of indices into `points`.
function triangulate(points, outer, holes = []) {
    const order = [outer, ...holes];
    const data = [];
    const index = [];
    const holeIndices = [];
    for (const [k, ring] of order.entries()) {
        if (k) holeIndices.push(index.length);
        for (const i of ring) { data.push(points[i][0], points[i][1]); index.push(i); }
    }
    return earcut(data, holeIndices).map((t) => t.map((n) => index[n]));
}

// A polygon cut to the band lo <= x[axis] <= hi (Sutherland-Hodgman).
function clipBand(polygon, axis, lo, hi) {
    const cut = (points, keep, at) => {
        const out = [];
        for (let i = 0; i < points.length; i++) {
            const a = points[i];
            const b = points[(i + 1) % points.length];
            const inA = keep(a);
            const inB = keep(b);
            if (inA) out.push(a);
            if (inA !== inB) {
                const t = (at - a[axis]) / (b[axis] - a[axis]);
                out.push([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]);
            }
        }
        return out;
    };
    return cut(cut(polygon, (p) => p[axis] >= lo, lo), (p) => p[axis] <= hi, hi);
}

// ---------- faces ----------

const TWO_PI = Math.PI * 2;

// Points along an edge, from its start vertex to its end, at most `step`
// radians apart on an arc and in `pieces` pieces on a spline.
function edgePoints(records, edge) {
    const ptrs = values(edge, 'p');
    const [startParam = 0, endParam = 0] = values(edge, 'd');
    const reversed = values(edge, 'b')[0] === true;
    const position = (vertex) => {
        const point = records[values(records[vertex], 'p')[3]];
        return point ? values(point, '3')[0] : null;
    };
    const start = position(ptrs[2]);
    const end = position(ptrs[3]);
    if (!start || !end) return [];
    const curve = ptrs[5] >= 0 ? curveOf(records[ptrs[5]]) : null;
    if (!curve) return [start, end];
    // The edge's parameters are the curve's, negated when the edge runs
    // against it; whichever way puts the ends on the vertices is used.
    const size = Math.max(distance3(start, end), 1e-3);
    let from = startParam;
    let to = endParam;
    const fits = (a, b) => distance3(curve(a), start) < size * 0.05 + 1e-4 && distance3(curve(b), end) < size * 0.05 + 1e-4;
    if (!fits(from, to) && fits(-startParam, -endParam)) { from = -startParam; to = -endParam; }
    else if (reversed && !fits(from, to) && fits(endParam, startParam)) { from = endParam; to = startParam; }
    if (from === to && distance3(start, end) < 1e-9) to = from + TWO_PI; // a whole circle
    // A spline's parameter is a length, not an angle: it gets a fixed
    // number of pieces, enough for the curves blends and lofts make.
    const pieces = curve.spline ? 24 : Math.min(96, Math.max(2, Math.ceil(Math.abs(to - from) / (Math.PI / 36))));
    const out = [start];
    for (let n = 1; n < pieces; n++) out.push(curve(from + ((to - from) * n) / pieces));
    out.push(end);
    return out;
}

// A face's loops as rings of points in space, each a run of the coedges'
// points in the loop's order, and the edges they lie on.
function faceLoops(records, face, edgeCache) {
    const loops = [];
    let loop = values(face, 'p')[3];
    let guard = 0;
    while (loop >= 0 && guard++ < 10000) {
        const loopRecord = records[loop];
        const first = values(loopRecord, 'p')[3];
        const ring = [];
        let coedge = first;
        let steps = 0;
        while (coedge >= 0 && steps++ < 100000) {
            const coedgeRecord = records[coedge];
            const cp = values(coedgeRecord, 'p');
            const edgeIndex = cp[5];
            if (!edgeCache.has(edgeIndex)) edgeCache.set(edgeIndex, edgePoints(records, records[edgeIndex]));
            let points = edgeCache.get(edgeIndex);
            if (values(coedgeRecord, 'b')[0] === true) points = points.slice().reverse();
            for (const p of points) {
                if (!ring.length || distance3(ring[ring.length - 1], p) > 1e-7) ring.push(p);
            }
            coedge = cp[2];
            if (coedge === first) break;
        }
        if (ring.length > 1 && distance3(ring[0], ring[ring.length - 1]) < 1e-7) ring.pop();
        if (ring.length >= 2) loops.push(ring);
        loop = values(loopRecord, 'p')[2];
    }
    return loops;
}

// A loop's points in the surface's parameters, each wrapping parameter
// unwrapped so it runs on without jumping; `turns` counts how many times
// the loop goes around in each one.
function unwrap(surface, ring) {
    const uv = ring.map((p) => surface.toUv(p));
    const turns = [0, 0];
    for (let axis = 0; axis < 2; axis++) {
        if (!surface.periodic[axis]) continue;
        for (let i = 1; i < uv.length; i++) {
            let delta = uv[i][axis] - uv[i - 1][axis];
            const wrap = Math.round(delta / TWO_PI);
            if (wrap) {
                for (let j = i; j < uv.length; j++) uv[j][axis] -= wrap * TWO_PI;
                delta -= wrap * TWO_PI;
            }
        }
        const closing = uv[0][axis] - uv[uv.length - 1][axis];
        turns[axis] = Math.round(-closing / TWO_PI);
    }
    return { uv, turns };
}

// A loop that goes around once, as a chain from u0 to u0 + 2pi (u being
// the wrapping parameter `axis`), cut where it crosses u0.
function chainFrom(uv, axis, u0, direction) {
    const n = uv.length;
    // Rebuild the loop as one lap: point k + n is point k moved a lap on.
    const lap = (k) => {
        const p = uv[((k % n) + n) % n];
        const laps = Math.floor(k / n);
        const q = p.slice();
        q[axis] += laps * direction * TWO_PI;
        return q;
    };
    // Shift so the lap starts just after u0.
    const first = uv[0][axis];
    const shift = Math.floor((first - u0) / TWO_PI) * TWO_PI;
    const at = (k) => { const q = lap(k); q[axis] -= shift; return q; };
    let k = 0;
    // Walk back to the last point before u0 (going the loop's way).
    while (direction * (at(k)[axis] - u0) > 0 && k > -2 * n) k--;
    while (direction * (at(k + 1)[axis] - u0) <= 0 && k < 2 * n) k++;
    const out = [];
    const crossing = (a, b, target) => {
        const t = (target - a[axis]) / (b[axis] - a[axis]);
        const q = [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
        q[axis] = target;
        return q;
    };
    out.push(crossing(at(k), at(k + 1), u0));
    const end = u0 + direction * TWO_PI;
    for (let j = k + 1; j < k + 1 + n + 2; j++) {
        const p = at(j);
        if (direction * (p[axis] - end) >= 0) {
            out.push(crossing(at(j - 1), p, end));
            break;
        }
        out.push(p);
    }
    return out;
}

// Triangles for one face: positions and normals, three points each.
function tessellateFace(records, face, edgeCache) {
    const fp = values(face, 'p');
    const surfaceRecord = records[fp[6]];
    const loops = faceLoops(records, face, edgeCache);
    if (!loops.length) return null;
    const surface = (surfaceRecord ? surfaceOf(surfaceRecord) : null) || sphereThrough(loops.flat());
    if (surface?.fit) surface.fit(loops.flat());
    const piece = (surface && onSurface(surface, loops)) || fromBoundary(loops);
    if (piece) piece.surface = surface ? surface.describe() : null;
    return piece;
}

// One face from its surface (null if unknown) and its loops as rings of
// points in space (centimetres), each run with the face on its left seen
// from outside: its triangles' positions and normals, three points each.
export function tessellateLoops(surface, loops) {
    if (!loops.length) return null;
    return (surface && onSurface(surface, loops)) || fromBoundary(loops);
}

// A face on a surface this can't evaluate: its boundary, triangulated in
// the plane that fits it best. Fine for the thin strips blends usually are.
function fromBoundary(loops) {
    const all = loops.flat();
    const centre = scale3(all.reduce((s, p) => add3(s, p), [0, 0, 0]), 1 / all.length);
    // Newell's normal of each loop; the biggest is the outer loop's, and
    // since ACIS runs an outer loop anticlockwise about the face's outward
    // normal, it points the way the face faces.
    const newell = (ring) => {
        let sum = [0, 0, 0];
        for (let i = 0; i < ring.length; i++) {
            const a = ring[i];
            const b = ring[(i + 1) % ring.length];
            sum = add3(sum, [(a[1] - b[1]) * (a[2] + b[2]), (a[2] - b[2]) * (a[0] + b[0]), (a[0] - b[0]) * (a[1] + b[1])]);
        }
        return sum;
    };
    const sums = loops.map(newell);
    const outerIndex = sums.reduce((best, sum, k) => (length3(sum) > length3(sums[best]) ? k : best), 0);
    if (length3(sums[outerIndex]) < 1e-12) return null;
    const normal = unit3(sums[outerIndex]);
    loops = [loops[outerIndex], ...loops.filter((_, k) => k !== outerIndex)];
    const u = across(normal);
    const v = cross3(normal, u);
    const points = [];
    const rings = loops.map((ring) => ring.map((p) => {
        const q = sub3(p, centre);
        points.push({ p, uv: [dot3(q, u), dot3(q, v)] });
        return points.length - 1;
    }));
    const triangles = triangulate(points.map((x) => x.uv), rings[0], rings.slice(1));
    const height = roundFill(points.map((x) => x.p), centre, u, v, normal)
        || curvedFill(points.map((x) => [...x.uv, dot3(sub3(x.p, centre), normal)]));
    if (!height) return emit(triangles.map((t) => t.map((k) => points[k].p)), () => normal);
    // A curved patch (a vertex blend where fillets meet): each triangle cut
    // into smaller ones, their new corners lifted onto the fitted surface.
    const lift = ([x, y]) => {
        const [h, hx, hy] = height(x, y);
        return [add3(centre, add3(add3(scale3(u, x), scale3(v, y)), scale3(normal, h))),
            unit3(sub3(normal, add3(scale3(u, hx), scale3(v, hy))))];
    };
    const pieces = 4;
    const out = [];
    for (const [i, j, k] of triangles) {
        const [a, b, c] = [points[i], points[j], points[k]];
        const corner = (m, n) => {
            if (m === pieces && n === 0) return [a.p, lift(a.uv)[1]];
            if (m === 0 && n === pieces) return [b.p, lift(b.uv)[1]];
            if (m === 0 && n === 0) return [c.p, lift(c.uv)[1]];
            const wa = m / pieces;
            const wb = n / pieces;
            const wc = 1 - wa - wb;
            return lift([0, 1].map((axis) => a.uv[axis] * wa + b.uv[axis] * wb + c.uv[axis] * wc));
        };
        for (let m = 0; m < pieces; m++) {
            for (let n = 0; n + m < pieces; n++) {
                out.push([corner(m + 1, n), corner(m, n + 1), corner(m, n)]);
                if (m + n + 2 <= pieces) out.push([corner(m + 1, n), corner(m + 1, n + 1), corner(m, n + 1)]);
            }
        }
    }
    return emit(out, () => normal);
}

// A smooth height over the plane for a patch whose boundary points (x, y,
// height) are given: the quadratic surface that fits them best, plus what
// it misses at the boundary spread inwards (by inverse distance), so that
// it meets the boundary exactly. Returns (x, y) => [height, dh/dx, dh/dy],
// or null where the boundary is flat or too few points to fit.
function curvedFill(samples) {
    if (samples.length < 12) return null;
    const terms = (x, y) => [x * x, x * y, y * y, x, y, 1];
    const m = Array.from({ length: 6 }, () => new Array(7).fill(0));
    for (const [x, y, h] of samples) {
        const row = terms(x, y);
        for (let i = 0; i < 6; i++) {
            for (let j = 0; j < 6; j++) m[i][j] += row[i] * row[j];
            m[i][6] += row[i] * h;
        }
    }
    for (let i = 0; i < 6; i++) {
        let pivot = i;
        for (let r = i + 1; r < 6; r++) if (Math.abs(m[r][i]) > Math.abs(m[pivot][i])) pivot = r;
        [m[i], m[pivot]] = [m[pivot], m[i]];
        if (Math.abs(m[i][i]) < 1e-15) return null;
        for (let r = 0; r < 6; r++) {
            if (r === i) continue;
            const f = m[r][i] / m[i][i];
            for (let k = i; k < 7; k++) m[r][k] -= f * m[i][k];
        }
    }
    const [qa, qb, qc, qd, qe, qf] = [0, 1, 2, 3, 4, 5].map((i) => m[i][6] / m[i][i]);
    const quad = (x, y) => qa * x * x + qb * x * y + qc * y * y + qd * x + qe * y + qf;
    const span = Math.max(...samples.map(([x, y]) => Math.hypot(x, y))) || 1;
    // A flat boundary needs nothing more than the plane.
    if (Math.max(...samples.map(([, , h]) => Math.abs(h))) < span * 1e-3) return null;
    const misses = samples.map(([x, y, h]) => [x, y, h - quad(x, y)]);
    return (x, y) => {
        let sum = 0;
        let weights = 0;
        for (const [px, py, r] of misses) {
            const d2 = (x - px) ** 2 + (y - py) ** 2;
            if (d2 < 1e-18) { sum = r; weights = 1; break; }
            const w = 1 / (d2 * d2);
            sum += w * r;
            weights += w;
        }
        const h = quad(x, y) + (weights ? sum / weights : 0);
        return [h, 2 * qa * x + qb * y + qd, qb * x + 2 * qc * y + qe];
    };
}

// Three points per triangle, wound so their normal agrees with the face's
// outward normal. A triangle's corners are points, or [point, normal].
function emit(triangles, normalAt) {
    const positions = [];
    const normals = [];
    for (const triangle of triangles) {
        let corners = triangle.map((corner) => (Array.isArray(corner[0]) ? corner : [corner, normalAt(corner)]));
        const [a, b, c] = corners.map((corner) => corner[0]);
        const outward = add3(add3(corners[0][1], corners[1][1]), corners[2][1]);
        if (dot3(cross3(sub3(b, a), sub3(c, a)), outward) < 0) corners = [corners[0], corners[2], corners[1]];
        for (const [p, n] of corners) {
            positions.push(...p);
            normals.push(...n);
        }
    }
    return { positions, normals };
}

// Which way a face faces comes from its loops, not from the surface's
// conventions: ACIS runs a face's outer loop anticlockwise about its
// outward normal (holes clockwise), so the face lies to the left of every
// loop. In the parameters, that makes the outward normal the cross product
// of the surface's u and v directions when the outer loop runs
// anticlockwise in (u, v), and the opposite when it runs clockwise.
function onSurface(surface, loops) {
    let facing = 1;
    const unwrapped = loops.map((ring) => unwrap(surface, ring));
    let wrapAxis = surface.periodic[0] ? 0 : surface.periodic[1] ? 1 : -1;
    // Closed both ways (a torus), the loops may go round the other way:
    // round the tube, as on a bent pipe.
    if (surface.periodic[0] && surface.periodic[1] && !unwrapped.some(({ turns }) => turns[0] !== 0) && unwrapped.some(({ turns }) => turns[1] !== 0)) wrapAxis = 1;
    const around = unwrapped.filter(({ turns }) => wrapAxis >= 0 && turns[wrapAxis] !== 0);
    let outer;
    let holes;
    let outerRing = null;
    if (around.length) {
        // The face goes all the way round (a band of a cylinder, say): its
        // domain is cut open at u0, between the loop or loops that go round,
        // or between one and the pole it surrounds.
        const axis = wrapAxis;
        const other = 1 - axis;
        // The cut goes where no hole is, so each hole lies whole on one
        // side of it (a hole across the cut would cross the face's own
        // boundary).
        let u0 = around[0].uv[0][axis];
        const spans = unwrapped.filter((x) => !around.includes(x)).map(({ uv }) => {
            const lo = Math.min(...uv.map((p) => p[axis]));
            const hi = Math.max(...uv.map((p) => p[axis]));
            const from = ((lo - u0) % TWO_PI + TWO_PI) % TWO_PI;
            return [from, from + (hi - lo)];
        }).sort((x, y) => x[0] - y[0]);
        if (spans.length && spans.every(([from, to]) => to - from < TWO_PI)) {
            // The widest gap between holes, going once round.
            let best = null;
            let reach = spans[0][1];
            for (let k = 1; k <= spans.length; k++) {
                const next = k < spans.length ? spans[k][0] : spans[0][0] + TWO_PI;
                if (next - reach > (best ? best[1] - best[0] : 0)) best = [reach, next];
                if (k < spans.length) reach = Math.max(reach, spans[k][1]);
            }
            if (best) u0 += (best[0] + best[1]) / 2;
        }
        const chains = around.map(({ uv, turns }) => {
            const direction = Math.sign(turns[axis]);
            const chain = chainFrom(uv, axis, u0, direction);
            // Every chain spans u0 to a lap on, whichever way its loop runs,
            // so the band between two of them is a plain strip (holes are
            // moved into that same lap).
            if (direction < 0) {
                chain.reverse();
                for (const p of chain) p[axis] += TWO_PI;
            }
            chain.direction = direction;
            return chain;
        });
        // Going round in +u with the face on its left puts the face on the
        // +v side when u then v turn anticlockwise (for the wrapping
        // parameter being v, the other way about).
        const handed = axis === 0 ? 1 : -1;
        if (chains.length >= 2) {
            chains.sort((x, y) => x[0][other] - y[0][other]);
            const low = chains[0];
            const high = chains[chains.length - 1];
            outer = low.concat(high.slice().reverse());
            facing = low.direction * handed;
            // Closed the other way round too (a torus's tube), the band
            // between two loops could be either side of them. A reader that
            // knows which way the face looks (surface.outside: +1 along the
            // surface's own normal, -1 against it) picks the side whose
            // loops run the right way for that.
            if (surface.periodic[other] && surface.outside) {
                const sample = surface.fromUv(low[Math.floor(low.length / 2)]);
                const ahead = low[Math.floor(low.length / 2)].slice(); ahead[other] += 1e-4;
                const along = low[Math.min(low.length - 1, Math.floor(low.length / 2) + 1)].slice(); along[other] = low[Math.floor(low.length / 2)][other];
                const lookingOut = dot3(cross3(sub3(surface.fromUv(along), sample), sub3(surface.fromUv(ahead), sample)), surface.normal(sample)) * low.direction;
                // Between the two loops, the face looks out along the
                // surface's normal when lookingOut > 0.
                if (Math.sign(lookingOut) !== surface.outside) {
                    const wrapped = low.map((p) => { const q = p.slice(); q[other] += TWO_PI; return q; });
                    outer = high.concat(wrapped.slice().reverse());
                    facing = high.direction * handed;
                }
            }
        } else {
            // One loop round a pole (a sphere's cap or a cone's tip): the
            // far side is the pole on the side the face lies.
            const chain = chains[0];
            const high = chain.direction * handed > 0;
            const pole = surface.kind === 'sphere' ? (high ? Math.PI / 2 : -Math.PI / 2) : surface.poleAt ? surface.poleAt(axis, high, chain[0][other]) : null;
            if (pole === null) return null;
            // A surface can hand back the pole on the other side, where the
            // face's outside is the far side of the surface from its own
            // normal; the face then faces the other way too.
            if ((pole > chain[0][other]) !== high) facing = -1;
            const left = chain[0][axis];
            const right = chain[chain.length - 1][axis];
            const cap = [[0, 0], [0, 0]];
            cap[0][axis] = right; cap[0][other] = pole;
            cap[1][axis] = left; cap[1][other] = pole;
            outer = chain.concat(cap);
        }
        const lo = Math.min(u0, u0 + TWO_PI);
        holes = unwrapped.filter((x) => !around.includes(x)).map(({ uv }) => {
            const centre = uv.reduce((s, p) => s + p[axis], 0) / uv.length;
            const shift = Math.floor((centre - lo) / TWO_PI) * TWO_PI;
            return uv.map((p) => { const q = p.slice(); q[axis] -= shift; return q; });
        });
    } else {
        // The loop with the largest area bounds the face; the others are
        // holes, moved by whole turns to sit inside it.
        const areas = unwrapped.map(({ uv }) => Math.abs(signedArea(uv)));
        const outerIndex = areas.indexOf(Math.max(...areas));
        outer = unwrapped[outerIndex].uv;
        outerRing = loops[outerIndex];
        facing = Math.sign(signedArea(outer)) || 1;
        const box = [0, 1].map((axis) => [Math.min(...outer.map((p) => p[axis])), Math.max(...outer.map((p) => p[axis]))]);
        holes = unwrapped.filter((_, k) => k !== outerIndex).map(({ uv }) => uv.map((p) => p.slice())).map((uv) => {
            for (let axis = 0; axis < 2; axis++) {
                if (!surface.periodic[axis]) continue;
                const centre = uv.reduce((s, p) => s + p[axis], 0) / uv.length;
                const middle = (box[axis][0] + box[axis][1]) / 2;
                const shift = Math.round((centre - middle) / TWO_PI) * TWO_PI;
                uv.forEach((p) => { p[axis] -= shift; });
            }
            return uv;
        });
    }
    if (outer.length < 3) return null;

    // The outward normal: the surface's own, turned to agree with the cross
    // product of its parameter directions at a point of the face, times
    // `facing`.
    const sample = outer[Math.floor(outer.length / 2)];
    const h = 1e-4;
    const at = surface.fromUv(sample);
    // One-sided the other way where a step runs off the surface's edge.
    const step = (axis) => {
        const ahead = sample.slice(); ahead[axis] += h;
        const d = sub3(surface.fromUv(ahead), at);
        if (length3(d) > 1e-12) return d;
        const behind = sample.slice(); behind[axis] -= h;
        return sub3(at, surface.fromUv(behind));
    };
    const du = step(0);
    const dv = step(1);
    const across = scale3(cross3(du, dv), facing);
    const turn = dot3(across, surface.normal(at)) < 0 ? -1 : 1;
    const normalAt = (p) => scale3(surface.normal(p), turn);

    if (surface.kind === 'plane') {
        const points = [outer, ...holes].flat();
        let at = 0;
        const rings = [outer, ...holes].map((ring) => ring.map(() => at++));
        const triangles = triangulate(points, rings[0], rings.slice(1));
        return emit(triangles.map((t) => t.map((k) => surface.fromUv(points[k]))), normalAt);
    }

    // A curved face: its domain cut into cells along the grid lines of the
    // curved parameters, each cell triangulated and mapped onto the surface.
    const steps = surface.step;
    const bounds = [0, 1].map((axis) => {
        const all = [outer, ...holes].flat().map((p) => p[axis]);
        return [Math.min(...all), Math.max(...all)];
    });
    const cuts = bounds.map(([lo, hi], axis) => {
        if (!Number.isFinite(steps[axis])) return [lo, hi];
        const count = Math.min(200, Math.max(1, Math.ceil((hi - lo) / steps[axis])));
        return Array.from({ length: count + 1 }, (_, k) => lo + ((hi - lo) * k) / count);
    });
    // The domain cut into the grid's cells (each ring clipped to the cell,
    // which keeps an even-odd region exact) and each cell's piece
    // triangulated on its own: its triangles then stay inside the cell, so
    // no long triangle is mapped onto the curved surface.
    const corner = (uv) => {
        const p = surface.fromUv(uv);
        return [p, surface.normalUv ? scale3(surface.normalUv(uv), turn) : normalAt(p)];
    };
    const rings = [outer, ...holes];
    const boxes = rings.map((ring) => [0, 1].map((axis) => [Math.min(...ring.map((p) => p[axis])), Math.max(...ring.map((p) => p[axis]))]));
    const triangles = [];
    let cellArea = 0;
    for (let i = 0; i + 1 < cuts[0].length; i++) {
        const [u0, u1] = [cuts[0][i], cuts[0][i + 1]];
        const column = rings.map((ring, k) => (boxes[k][0][1] < u0 || boxes[k][0][0] > u1 ? null : clipBand(ring, 0, u0, u1)));
        if (!column[0] || column[0].length < 3) continue;
        for (let j = 0; j + 1 < cuts[1].length; j++) {
            const [v0, v1] = [cuts[1][j], cuts[1][j + 1]];
            const piece = column.map((ring, k) => (!ring || boxes[k][1][1] < v0 || boxes[k][1][0] > v1 ? null : clipBand(ring, 1, v0, v1)))
                .map((ring) => (ring && ring.length >= 3 && Math.abs(signedArea(ring)) > 1e-14 ? ring : null));
            if (!piece[0]) continue;
            const kept = piece.filter(Boolean);
            const net = Math.abs(signedArea(piece[0])) - piece.slice(1).filter(Boolean).reduce((sum, ring) => sum + Math.abs(signedArea(ring)), 0);
            if (net <= Math.abs(signedArea(piece[0])) * 1e-9) continue;
            const points = kept.flat();
            let at = 0;
            const indexRings = kept.map((ring) => ring.map(() => at++));
            const ears = kept.length === 1 && kept[0].length === 3 ? [[0, 1, 2]] : triangulate(points, indexRings[0], indexRings.slice(1));
            for (const [x, y, z] of ears) {
                const flatArea = Math.abs(signedArea([points[x], points[y], points[z]]));
                const reach = Math.max(...[[x, y], [y, z], [z, x]].map(([m, n]) => Math.hypot(points[m][0] - points[n][0], points[m][1] - points[n][1])));
                if (flatArea < 1e-14 || flatArea < reach * reach * 1e-9) continue;
                cellArea += flatArea;
                triangles.push([corner(points[x]), corner(points[y]), corner(points[z])]);
            }
        }
    }
    // Cut into cells, a hole that crosses a cell's edge can come out as a
    // hole touching that piece's own boundary, which the triangulation
    // can't take: the pieces then don't add up to the face. Such a face is
    // triangulated whole instead, and its long triangles split until each
    // is no bigger than a cell.
    const expected = Math.abs(signedArea(outer)) - holes.reduce((sum, ring) => sum + Math.abs(signedArea(ring)), 0);
    if (holes.length && expected > 0 && Math.abs(cellArea - expected) > expected * 0.005) {
        let whole = null;
        // A very large face can be too much for the whole triangulation;
        // it then keeps its cells.
        try { whole = refined(outer, holes, steps); } catch { whole = null; }
        if (whole) {
            triangles.length = 0;
            for (const t of whole) triangles.push(t.map(corner));
        }
    }
    const out = emit(triangles, normalAt);
    // A spline's parameters can fold over or pinch to a point (a blend's
    // surface often does), so the side it faces is checked in space too: the
    // face as a whole must face the way its outer loop says (Newell's normal
    // of the loop, which ACIS runs anticlockwise about the outward normal).
    if (surface.kind === 'spline' && outerRing) {
        let ring = [0, 0, 0];
        for (let i = 0; i < outerRing.length; i++) {
            const a = outerRing[i];
            const b = outerRing[(i + 1) % outerRing.length];
            ring = add3(ring, [(a[1] - b[1]) * (a[2] + b[2]), (a[2] - b[2]) * (a[0] + b[0]), (a[0] - b[0]) * (a[1] + b[1])]);
        }
        let facingNow = [0, 0, 0];
        const p = out.positions;
        for (let i = 0; i + 8 < p.length; i += 9) {
            facingNow = add3(facingNow, cross3([p[i + 3] - p[i], p[i + 4] - p[i + 1], p[i + 5] - p[i + 2]], [p[i + 6] - p[i], p[i + 7] - p[i + 1], p[i + 8] - p[i + 2]]));
        }
        if (dot3(facingNow, ring) < 0) {
            for (let i = 0; i + 8 < p.length; i += 9) {
                for (let k = 0; k < 3; k++) {
                    [p[i + 3 + k], p[i + 6 + k]] = [p[i + 6 + k], p[i + 3 + k]];
                    [out.normals[i + 3 + k], out.normals[i + 6 + k]] = [out.normals[i + 6 + k], out.normals[i + 3 + k]];
                }
            }
            for (let i = 0; i < out.normals.length; i++) out.normals[i] = -out.normals[i];
        }
    }
    return out;
}

// The face's domain triangulated whole, then each triangle split until no
// edge spans more than a cell's step along either parameter. Edges are split
// at their middles, by the edge alone, so two triangles that share an edge
// split it the same way and leave no crack. Null if it can't be done.
function refined(outer, holes, steps) {
    const points = [outer, ...holes].flat().map((p) => p.slice());
    let at = 0;
    const rings = [outer, ...holes].map((ring) => ring.map(() => at++));
    let tris = triangulate(points, rings[0], rings.slice(1));
    if (!tris.length) return null;
    const long = (a, b) => [0, 1].some((axis) => Number.isFinite(steps[axis]) && Math.abs(points[a][axis] - points[b][axis]) > steps[axis] * 1.01);
    const middles = new Map();
    const middle = (a, b) => {
        const key = a < b ? `${a},${b}` : `${b},${a}`;
        if (!middles.has(key)) {
            middles.set(key, points.length);
            points.push([(points[a][0] + points[b][0]) / 2, (points[a][1] + points[b][1]) / 2]);
        }
        return middles.get(key);
    };
    for (let pass = 0; pass < 12; pass++) {
        let split = false;
        const next = [];
        for (const [a, b, c] of tris) {
            const ab = long(a, b) ? middle(a, b) : -1;
            const bc = long(b, c) ? middle(b, c) : -1;
            const ca = long(c, a) ? middle(c, a) : -1;
            const n = (ab >= 0) + (bc >= 0) + (ca >= 0);
            if (!n) { next.push([a, b, c]); continue; }
            split = true;
            if (n === 3) next.push([a, ab, ca], [ab, b, bc], [ca, bc, c], [ab, bc, ca]);
            else if (n === 1) {
                if (ab >= 0) next.push([a, ab, c], [ab, b, c]);
                else if (bc >= 0) next.push([a, b, bc], [a, bc, c]);
                else next.push([a, b, ca], [ca, b, c]);
            } else if (ab < 0) next.push([a, b, bc], [a, bc, ca], [ca, bc, c]);
            else if (bc < 0) next.push([a, ab, ca], [ab, b, c], [ab, c, ca]);
            else next.push([a, ab, c], [ab, b, bc], [ab, bc, c]);
        }
        tris = next;
        if (!split) break;
        // Past this the cells are the better choice.
        if (tris.length > 60000) return null;
    }
    return tris.map((t) => t.map((k) => points[k]));
}

// ---------- bodies ----------

// Where the records of the saved design end and its history begins.
function designEnd(records) {
    const at = records.findIndex((record) => /History/.test(typeOf(record)));
    return at < 0 ? records.length : at;
}

// The faces of the body at `index`, in order.
function bodyFaces(records, index) {
    const faces = [];
    let lump = values(records[index], 'p')[2];
    let guard = 0;
    while (lump >= 0 && guard++ < 100000) {
        let shell = values(records[lump], 'p')[3];
        while (shell >= 0 && guard++ < 100000) {
            let face = values(records[shell], 'p')[4];
            while (face >= 0 && guard++ < 1000000) {
                faces.push(face);
                face = values(records[face], 'p')[2];
            }
            shell = values(records[shell], 'p')[2];
        }
        lump = values(records[lump], 'p')[2];
    }
    return faces;
}

// The body's transform (ACIS rows: a point times the 3x3, scaled, plus the
// translation), or null when it has none or it does nothing.
function bodyTransform(records, index) {
    const at = values(records[index], 'p')[4];
    if (at === undefined || at < 0 || typeOf(records[at]) !== 'transform') return null;
    const [x, y, z, t] = values(records[at], '3');
    const scale = values(records[at], 'd')[0] ?? 1;
    const identity = [x, y, z].every((row, i) => row.every((value, j) => Math.abs(value - (i === j ? 1 : 0)) < 1e-12))
        && t.every((value) => Math.abs(value) < 1e-12) && Math.abs(scale - 1) < 1e-12;
    if (identity) return null;
    return (p) => add3(scale3([0, 1, 2].map((j) => p[0] * x[j] + p[1] * y[j] + p[2] * z[j]), scale), t);
}

// Every body of the saved design, in Fusion's order (Body1 first), each as
// the display bodies are: non-indexed triangles with normals, where each
// face's triangles start (`faceStarts`), and its edges as line segments
// (`edges`, one curve per `edgeStarts` entry). A body some later feature
// used up comes back as null.
export function readBrepBodies(bytes) {
    const records = readSab(bytes);
    const end = designEnd(records);
    const indices = [];
    for (let index = 0; index < end; index++) if (typeOf(records[index]) === 'body') indices.push(index);
    return bodiesOf(records, indices);
}

// The design's bodies as they stood at each step of its timeline, from the
// kernel's own history in the file: a function of a state number that gives
// that state's bodies (as readBrepBodies does), or null without a history.
export function readBrepHistory(bytes) {
    const records = readSab(bytes);
    const history = readHistory(records, typeOf);
    if (!history || !history.states.length) return null;
    // Each body says which of the finished model's bodies it is, by place
    // in the model's body list (-1 for one the model no longer has).
    const finished = [];
    for (let index = 0; index < history.start; index++) if (typeOf(records[index]) === 'body') finished.push(index);
    const cache = new Map();
    const at = (number) => {
        if (!cache.has(number)) {
            const model = modelAt(history, number);
            const bodies = bodiesOf(model.records, model.bodies);
            bodies.forEach((body, k) => { if (body) body.finished = finished.indexOf(model.bodies[k]); });
            cache.set(number, bodies);
        }
        return cache.get(number);
    };
    at.states = history.states.map((state) => state.number);
    return at;
}

function bodiesOf(records, indices) {
    const bodies = [];
    for (const index of indices) {
        const faces = bodyFaces(records, index);
        if (!faces.length) { bodies.push(null); continue; }
        const move = bodyTransform(records, index);
        const edgeCache = new Map();
        const positions = [];
        const normals = [];
        const faceStarts = [];
        const surfaces = [];
        for (const face of faces) {
            let piece = null;
            try { piece = tessellateFace(records, records[face], edgeCache); } catch { piece = null; }
            faceStarts.push(positions.length / 9);
            surfaces.push(piece?.surface || null);
            if (!piece) continue;
            for (const v of piece.positions) positions.push(v);
            for (const v of piece.normals) normals.push(v);
        }
        const edges = [];
        const edgeStarts = [];
        for (const points of edgeCache.values()) {
            if (points.length < 2) continue;
            edgeStarts.push(edges.length / 6);
            for (let k = 0; k + 1 < points.length; k++) edges.push(...points[k], ...points[k + 1]);
        }
        const place = (array, isNormal) => {
            if (!move) return Float32Array.from(array);
            const out = new Float32Array(array.length);
            const origin = isNormal ? move([0, 0, 0]) : null;
            for (let k = 0; k < array.length; k += 3) {
                let p = move([array[k], array[k + 1], array[k + 2]]);
                if (isNormal) p = unit3(sub3(p, origin));
                out.set(p, k);
            }
            return out;
        };
        // What each face lies on, placed as the body is.
        const placed = surfaces.map((surface) => {
            if (!surface || !move) return surface;
            const out = { ...surface };
            const origin = move([0, 0, 0]);
            if (out.point) out.point = move(out.point);
            for (const key of ['axis', 'normal']) if (out[key]) out[key] = unit3(sub3(move(out[key]), origin));
            return out;
        });
        bodies.push({
            surfaces: placed,
            triangles: place(positions, false),
            normals: place(normals, true),
            faceStarts: Uint32Array.from(faceStarts),
            edges: place(edges, false),
            edgeStarts: Uint32Array.from(edgeStarts),
            faces: faces.length,
            // The appearance each face was given on its own, by the id the
            // design knows it by (null for one that has the body's).
            faceMaterials: faces.map((face) => materialOf(records, face)),
        });
    }
    return bodies;
}

// A face's own appearance: Fusion tags it with an attribute naming the
// design's material record.
function materialOf(records, index) {
    for (let at = values(records[index], 'p')[0], n = 0; at >= 0 && records[at] && n < 32; n++) {
        const record = records[at];
        if (!typeOf(record).endsWith('attrib')) return null;
        const strings = record.filter((token) => token[0] === 's').map((token) => token[1]);
        if (strings[0] === 'NEUTRON_Material_attrib_def' && /^[0-9a-f-]{36}$/.test(strings[1] || '')) return strings[1];
        at = values(record, 'p')[1];
    }
    return null;
}

