//! One part's triangles from its exact shape: what onshape_brep.js's
//! meshPart did, for the Onshape and SolidWorks readers alike.
//!
//! A part is faces (a surface and loops of edges) and edges (a curve and
//! where each starts, passes and ends), in metres. A face on a surface this
//! knows (plane, cylinder, cone, sphere, torus, B-spline, or one a reader
//! made) is meshed on it; one Onshape describes only by kind reuses the
//! finished part's mesh of the same face where it is still the same face,
//! and is otherwise filled from its boundary. As with the rest of the
//! crate, every step follows the JavaScript it replaced, so the results
//! are the same to the last bit.

use crate::brep::{self, Face};
use crate::mesh::{self, Shape, Surface};
use crate::{hypot, jmax, jmin, V3};
use std::f64::consts::PI;

#[link(wasm_import_module = "env")]
extern "C" {
    fn cos(x: f64) -> f64;
    fn sin(x: f64) -> f64;
    fn atan2(y: f64, x: f64) -> f64;
}

const CM: f64 = 100.0;

fn sub3(a: V3, b: V3) -> V3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}
fn add3(a: V3, b: V3) -> V3 {
    [a[0] + b[0], a[1] + b[1], a[2] + b[2]]
}
fn scale3(a: V3, s: f64) -> V3 {
    [a[0] * s, a[1] * s, a[2] * s]
}
fn dot3(a: V3, b: V3) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}
fn cross3(a: V3, b: V3) -> V3 {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}
fn length3(a: V3) -> f64 {
    hypot(&[a[0], a[1], a[2]])
}
fn unit3(a: V3) -> V3 {
    let l = crate::or(length3(a), 1.0);
    [a[0] / l, a[1] / l, a[2] / l]
}
fn distance3(a: V3, b: V3) -> f64 {
    length3(sub3(a, b))
}
fn across(n: V3) -> V3 {
    unit3(cross3(n, if n[0].abs() < 0.9 { [1.0, 0.0, 0.0] } else { [0.0, 1.0, 0.0] }))
}
fn cm(v: Option<V3>) -> Option<V3> {
    v.map(|v| [v[0] * CM, v[1] * CM, v[2] * CM])
}
/// JavaScript's `%`.
fn jmod(a: f64, b: f64) -> f64 {
    a % b
}
/// Math.min(...values) / Math.max(...values).
fn min_all(values: &[f64]) -> f64 {
    values.iter().fold(f64::INFINITY, |a, &b| jmin(a, b))
}
fn max_all(values: &[f64]) -> f64 {
    values.iter().fold(f64::NEG_INFINITY, |a, &b| jmax(a, b))
}

/// angleStep.
fn angle_step(radius: f64) -> f64 {
    brep::angle_step(radius)
}

// ---------- what a reader hands over ----------

/// A B-spline curve as Onshape describes it (metres): `degree` as given
/// (NaN when missing), its knots and control points.
pub struct CurveSpline {
    pub degree: f64,
    pub knots: Vec<f64>,
    pub control: Vec<f64>,
    pub rational: bool,
    pub periodic: bool,
}

pub enum CurveDesc {
    None,
    Circle { origin: Option<V3>, normal: Option<V3>, radius: f64 },
    Ellipse { origin: Option<V3>, normal: Option<V3>, major_axis: Option<V3>, major_radius: f64, minor_radius: f64 },
    BCurve(Option<CurveSpline>),
    Line,
}

pub enum Edge {
    /// Points a reader worked out already, in metres.
    Points(Vec<V3>),
    Described { start: Option<V3>, end: Option<V3>, mid: Option<V3>, quarter: Option<V3>, curve: CurveDesc, sweep: f64 },
}

/// A free-form face's B-spline surface, as FeatureScript gave it (metres).
pub struct FreeForm {
    pub du: f64,
    pub dv: f64,
    pub nu: f64,
    pub nv: f64,
    pub rational: bool,
    pub u_knots: Vec<f64>,
    pub v_knots: Vec<f64>,
    pub periodic: [bool; 2],
    pub points: Vec<f64>,
}

pub enum SurfaceDesc {
    Plane { origin: Option<V3>, normal: Option<V3> },
    Cylinder { origin: Option<V3>, axis: Option<V3>, radius: f64 },
    Cone { origin: Option<V3>, axis: Option<V3>, radius: f64, half_angle: f64 },
    Sphere { origin: Option<V3>, radius: f64 },
    Torus { origin: Option<V3>, axis: Option<V3>, major_radius: f64, minor_radius: f64 },
    Sweep { profile: Option<CurveSpline>, direction: Option<V3> },
    Other,
}

pub struct PartFace {
    /// Where the reader keeps it, given back with the triangles.
    pub id: usize,
    /// Each loop's edges: their place in the edge list and whether the
    /// loop runs along them.
    pub loops: Vec<Vec<(f64, bool)>>,
    pub surface: Option<SurfaceDesc>,
    pub spline: Option<FreeForm>,
    pub box_: Option<[f64; 6]>,
    pub area: f64,
    pub outside: f64,
    /// A surface the reader makes itself, from the face's loops (in
    /// centimetres); None when it has none.
    pub make: Option<Box<dyn Fn(&[Vec<V3>]) -> Option<Face>>>,
    /// The face of the finished part with the same id, if any.
    pub finished: Option<usize>,
}

/// The finished part (as the finished Part Studio has it) for faces to
/// reuse: triangles, normals and where each face's triangles start.
pub struct Finished {
    pub triangles: Vec<f64>,
    pub normals: Option<Vec<f64>>,
    pub face_starts: Vec<f64>,
}

pub struct PartMesh {
    pub triangles: Vec<f32>,
    pub normals: Vec<f32>,
    pub face_starts: Vec<u32>,
    pub face_ids: Vec<usize>,
    pub approximate: u32,
}

// ---------- curves ----------

/// arcPoints.
fn arc_points(centre: V3, normal: V3, start: V3, end: Option<V3>, mid: Option<V3>, sweep: f64, radius_of: &dyn Fn(f64) -> [f64; 2], quarter: Option<V3>) -> Vec<V3> {
    let n = unit3(normal);
    let q0 = sub3(start, centre);
    let u = unit3(sub3(q0, scale3(n, dot3(q0, n))));
    let v = cross3(n, u);
    let angle_of = |p: V3| {
        let q = sub3(p, centre);
        unsafe { atan2(dot3(q, v), dot3(q, u)) }
    };
    let lift = dot3(q0, n);
    let at = |t: f64| -> V3 {
        let r = radius_of(t);
        unsafe { add3(centre, add3(scale3(n, lift), add3(scale3(u, r[0] * cos(t)), scale3(v, r[1] * sin(t))))) }
    };
    let mut total = sweep;
    if !(total > 0.0) {
        // arcPoints is only reached with an end.
        let end_p = end.unwrap_or([f64::NAN; 3]);
        let mut e = angle_of(end_p);
        if distance3(start, end_p) < 1e-7 {
            e = 2.0 * PI;
        }
        total = crate::or(jmod(jmod(e, 2.0 * PI) + 2.0 * PI, 2.0 * PI), 2.0 * PI);
    }
    let mut turn = 1.0;
    let whole = (total - 2.0 * PI).abs() < 1e-6;
    if whole && quarter.is_some() {
        let q = quarter.unwrap();
        if distance3(at(-total / 4.0), q) < distance3(at(total / 4.0), q) {
            turn = -1.0;
        }
    } else if whole && mid.is_some() {
        // Only the sweep's sign is known; nothing tells the way round.
    } else if mid.is_some() && !(sweep > 0.0) {
        let m = mid.unwrap();
        let back = 2.0 * PI - total;
        if distance3(at(-back / 2.0), m) < distance3(at(total / 2.0), m) {
            turn = -1.0;
            total = back;
        }
    } else if let Some(m) = mid {
        let forward = distance3(at(total / 2.0), m);
        let backward = distance3(at(-total / 2.0), m);
        if backward < forward {
            turn = -1.0;
        }
    } else if let Some(e) = end {
        if distance3(at(-total), e) < distance3(at(total), e) {
            turn = -1.0;
        }
    }
    let r0 = radius_of(0.0);
    let radius = max_all(&r0);
    let pieces = jmin(720.0, jmax(2.0, (total / angle_step(radius)).ceil()));
    let mut out = vec![start];
    let mut k = 1.0;
    while k < pieces {
        out.push(at((turn * total * k) / pieces));
        k += 1.0;
    }
    out.push(end.unwrap_or_else(|| at(turn * total)));
    out
}

/// openPeriodic.
fn open_periodic(knots: &[f64], count: usize, degree: f64) -> Option<(Vec<f64>, usize)> {
    if knots.len() != count + 1 {
        return None;
    }
    let period = knots[count] - knots[0];
    // slice(count - degree, count) and slice(1, degree + 1), as JavaScript
    // clamps them.
    let clamp = |x: f64, len: usize| -> usize {
        if x.is_nan() {
            0
        } else if x < 0.0 {
            (len as f64 + x).max(0.0) as usize
        } else {
            (x as usize).min(len)
        }
    };
    let a = clamp(count as f64 - degree, knots.len());
    let b = clamp(count as f64, knots.len());
    let before: Vec<f64> = if a < b { knots[a..b].iter().map(|k| k - period).collect() } else { Vec::new() };
    let c = clamp(1.0, knots.len());
    let d = clamp(degree + 1.0, knots.len());
    let after: Vec<f64> = if c < d { knots[c..d].iter().map(|k| k + period).collect() } else { Vec::new() };
    let mut out = before;
    out.extend_from_slice(knots);
    out.extend_from_slice(&after);
    // repeat: degree (points.slice(0, degree)).
    let repeat = clamp(degree, count);
    Some((out, repeat))
}

/// splineCurve: a B-spline curve in centimetres.
struct SplineCurve {
    degree: usize,
    knots: Vec<f64>,
    points: Vec<(V3, f64)>,
    lo: f64,
    hi: f64,
}

fn spline_curve(d: &CurveSpline) -> Option<SplineCurve> {
    let degree_f = crate::or(d.degree, 1.0);
    let stride = if d.rational { 4 } else { 3 };
    let raw = &d.control;
    let mut points: Vec<(V3, f64)> = Vec::new();
    let mut k = 0;
    while k + stride - 1 < raw.len() {
        points.push(([raw[k] * CM, raw[k + 1] * CM, raw[k + 2] * CM], if stride == 4 { raw[k + 3] } else { 1.0 }));
        k += stride;
    }
    let mut knots = d.knots.clone();
    if d.periodic && knots.len() as f64 != points.len() as f64 + degree_f + 1.0 {
        let (open, repeat) = open_periodic(&knots, points.len(), degree_f)?;
        knots = open;
        let first: Vec<(V3, f64)> = points[..repeat.min(points.len())].to_vec();
        points.extend(first);
    }
    if points.len() < 2 || knots.len() as f64 != points.len() as f64 + degree_f + 1.0 {
        return None;
    }
    let degree = degree_f as usize;
    let lo = knots[degree];
    let hi = knots[knots.len() - degree - 1];
    Some(SplineCurve { degree, knots, points, lo, hi })
}

impl SplineCurve {
    fn at(&self, t: f64) -> V3 {
        let (degree, knots, points) = (self.degree, &self.knots, &self.points);
        let t = jmin(self.hi, jmax(self.lo, t));
        let mut span = degree;
        while (span as f64) < knots.len() as f64 - degree as f64 - 2.0 && t >= knots[span + 1] {
            span += 1;
        }
        let mut d: Vec<[f64; 4]> = (0..=degree)
            .map(|j| {
                let (p, w) = points[span - degree + j];
                [p[0] * w, p[1] * w, p[2] * w, w]
            })
            .collect();
        for r in 1..=degree {
            let mut j = degree;
            while j >= r {
                let i = span - degree + j;
                let denominator = knots[i + degree - r + 1] - knots[i];
                let alpha = if crate::truthy(denominator) { (t - knots[i]) / denominator } else { 0.0 };
                for m in 0..4 {
                    d[j][m] = (1.0 - alpha) * d[j - 1][m] + alpha * d[j][m];
                }
                j -= 1;
            }
        }
        let w = crate::or(d[degree][3], 1.0);
        [d[degree][0] / w, d[degree][1] / w, d[degree][2] / w]
    }
}

/// splinePoints: the run from `start` to `end` (passing `mid`).
fn spline_points(spline: &SplineCurve, start: V3, end: V3, mid: Option<V3>) -> Vec<V3> {
    // One that winds is cut finely enough to follow each turn, and sampled
    // finely enough to tell them apart.
    let least = jmin(256.0, jmax(8.0, (spline.points.len() * 4) as f64));
    let pieces = crate::pieces_for(crate::turning(spline.points.iter().map(|p| p.0)), least);
    let samples = jmax(400.0, if pieces > least { pieces * 4.0 } else { 0.0 }) as usize;
    let ts: Vec<f64> = (0..=samples).map(|k| spline.lo + ((spline.hi - spline.lo) * k as f64) / samples as f64).collect();
    let nearest = |p: V3| -> f64 {
        let mut best = 0usize;
        let mut best_distance = f64::INFINITY;
        for (k, &t) in ts.iter().enumerate() {
            let d = distance3(spline.at(t), p);
            if d < best_distance {
                best_distance = d;
                best = k;
            }
        }
        let mut a = ts[best.saturating_sub(1)];
        let mut b = ts[(best + 1).min(samples)];
        for _ in 0..40 {
            let m1 = a + (b - a) / 3.0;
            let m2 = b - (b - a) / 3.0;
            if distance3(spline.at(m1), p) < distance3(spline.at(m2), p) {
                b = m2;
            } else {
                a = m1;
            }
        }
        (a + b) / 2.0
    };
    let mut t0 = nearest(start);
    let mut t1 = nearest(end);
    let closed = distance3(start, end) < 1e-6;
    if closed {
        t0 = spline.lo;
        t1 = spline.hi;
    }
    if let (Some(m), false) = (mid, closed) {
        let tm = nearest(m);
        if (tm - t0) * (t1 - tm) < 0.0 && distance3(spline.at(spline.lo), spline.at(spline.hi)) < 1e-6 {
            t1 += if t1 > t0 { -(spline.hi - spline.lo) } else { spline.hi - spline.lo };
        }
    }
    let span = spline.hi - spline.lo;
    let wrap = |t: f64| if t < spline.lo { t + span } else if t > spline.hi { t - span } else { t };
    let mut out = vec![start];
    let mut k = 1.0;
    while k < pieces {
        out.push(spline.at(wrap(t0 + ((t1 - t0) * k) / pieces)));
        k += 1.0;
    }
    out.push(end);
    out
}

/// edgePoints: an edge as points from its start to its end, in
/// centimetres.
fn edge_points(edge: &Edge) -> Vec<V3> {
    let (start, end, mid, quarter, curve, sweep) = match edge {
        Edge::Points(points) => return points.iter().map(|&p| scale3(p, CM)).collect(),
        Edge::Described { start, end, mid, quarter, curve, sweep } => (cm(*start), cm(*end), cm(*mid), cm(*quarter), curve, *sweep),
    };
    let (Some(start), Some(end)) = (start, end) else { return Vec::new() };
    match curve {
        CurveDesc::Circle { origin: Some(origin), normal: Some(normal), radius } if crate::truthy(*radius) => {
            let r = radius * CM;
            return arc_points(scale3(*origin, CM), *normal, start, Some(end), mid, sweep, &|_| [r, r], quarter);
        }
        CurveDesc::Ellipse { origin: Some(origin), normal: Some(normal), major_axis: Some(major_axis), major_radius, minor_radius } => {
            let centre = scale3(*origin, CM);
            let n = unit3(*normal);
            let a = unit3(*major_axis);
            let b = cross3(n, a);
            let big = major_radius * CM;
            let small = minor_radius * CM;
            let param = |p: V3| {
                let q = sub3(p, centre);
                unsafe { atan2(dot3(q, b) / small, dot3(q, a) / big) }
            };
            let t0 = param(start);
            let mut t1 = param(end);
            if distance3(start, end) < 1e-7 {
                t1 = t0 + 2.0 * PI;
            }
            let at = |t: f64| unsafe { add3(centre, add3(scale3(a, big * cos(t)), scale3(b, small * sin(t)))) };
            let mut sweep = crate::or(jmod(jmod(t1 - t0, 2.0 * PI) + 2.0 * PI, 2.0 * PI), 2.0 * PI);
            let mut turn = 1.0;
            if quarter.is_some() && (sweep - 2.0 * PI).abs() < 1e-6 {
                let q = quarter.unwrap();
                if distance3(at(t0 - sweep / 4.0), q) < distance3(at(t0 + sweep / 4.0), q) {
                    turn = -1.0;
                }
            } else if let Some(m) = mid {
                if distance3(at(t0 - sweep / 2.0), m) < distance3(at(t0 + sweep / 2.0), m) {
                    turn = -1.0;
                    sweep = crate::or(2.0 * PI - sweep, 2.0 * PI);
                    if distance3(at(t0 - sweep / 2.0), m) > distance3(at(t0 + (2.0 * PI - sweep) / 2.0), m) {
                        turn = 1.0;
                        sweep = 2.0 * PI - sweep;
                    }
                }
            }
            let pieces = jmin(720.0, jmax(4.0, (sweep / angle_step(big)).ceil()));
            let mut out = vec![start];
            let mut k = 1.0;
            while k < pieces {
                out.push(at(t0 + (turn * sweep * k) / pieces));
                k += 1.0;
            }
            out.push(end);
            return out;
        }
        CurveDesc::BCurve(Some(d)) => {
            if let Some(spline) = spline_curve(d) {
                return spline_points(&spline, start, end, mid);
            }
        }
        _ => {}
    }
    if matches!(curve, CurveDesc::Line) {
        return vec![start, end];
    }
    // A curve Onshape describes only by kind: through the points it gives.
    [Some(start), quarter, mid, Some(end)].into_iter().flatten().collect()
}

// ---------- surfaces ----------

/// kernels.spline's numbers for {du, dv, ku, kv, points[i][j] = {p, w}}.
pub(crate) fn spline_numbers(du: f64, dv: f64, ku: &[f64], kv: &[f64], points: &[Vec<(V3, f64)>]) -> Vec<f64> {
    let rows = points.iter().map(|c| c.len()).max().unwrap_or(0);
    let mut numbers = vec![du, dv, ku.len() as f64];
    numbers.extend_from_slice(ku);
    numbers.push(kv.len() as f64);
    numbers.extend_from_slice(kv);
    numbers.push(points.len() as f64);
    numbers.push(rows as f64);
    for column in points {
        for j in 0..rows {
            match column.get(j) {
                Some((p, w)) => numbers.extend_from_slice(&[p[0], p[1], p[2], *w, 1.0]),
                None => numbers.extend_from_slice(&[0.0; 5]),
            }
        }
    }
    numbers
}

/// A spline surface the mesher takes, from kernels.spline's numbers.
pub(crate) fn spline_face(numbers: &[f64], handles: &mut Vec<usize>) -> Face {
    let s = brep::spline_surface(numbers);
    handles.push(s.handle);
    Face::spline(s)
}

/// freeFormSurface.
fn free_form(spline: &FreeForm, handles: &mut Vec<usize>) -> Option<Face> {
    let stride = if spline.rational { 4 } else { 3 };
    let raw = &spline.points;
    let at = |k: usize| raw.get(k).copied().unwrap_or(f64::NAN);
    let mut points: Vec<Vec<(V3, f64)>> = Vec::new();
    let mut i = 0.0;
    while i < spline.nu {
        let mut row = Vec::new();
        let mut j = 0.0;
        while j < spline.nv {
            let k = ((i * spline.nv + j) as usize) * stride;
            row.push(([at(k) * CM, at(k + 1) * CM, at(k + 2) * CM], if spline.rational { at(k + 3) } else { 1.0 }));
            j += 1.0;
        }
        points.push(row);
        i += 1.0;
    }
    let mut u_knots = spline.u_knots.clone();
    let mut v_knots = spline.v_knots.clone();
    let [periodic_u, periodic_v] = spline.periodic;
    if periodic_u && u_knots.len() as f64 != spline.nu + spline.du + 1.0 {
        let (open, repeat) = open_periodic(&u_knots, spline.nu as usize, spline.du)?;
        u_knots = open;
        let first: Vec<Vec<(V3, f64)>> = points[..repeat.min(points.len())].to_vec();
        points.extend(first);
    }
    if periodic_v && v_knots.len() as f64 != spline.nv + spline.dv + 1.0 {
        let (open, repeat) = open_periodic(&v_knots, spline.nv as usize, spline.dv)?;
        v_knots = open;
        for row in points.iter_mut() {
            let first: Vec<(V3, f64)> = row[..repeat.min(row.len())].to_vec();
            row.extend(first);
        }
    }
    let first_len = points.first().map(|r| r.len())?;
    if u_knots.len() as f64 != points.len() as f64 + spline.du + 1.0 || v_knots.len() as f64 != first_len as f64 + spline.dv + 1.0 {
        return None;
    }
    Some(spline_face(&spline_numbers(spline.du, spline.dv, &u_knots, &v_knots, &points), handles))
}

/// The pole for a sphere's face: out through its largest loop, so that the
/// loop goes round it whichever way the face is tilted. A loop that
/// encloses nothing (the seam of a tennis ball) has no middle to go through.
fn sphere_pole(loops: &[Vec<V3>], radius: f64) -> V3 {
    let mut best = [0.0; 3];
    for ring in loops {
        let mut sum = [0.0; 3];
        for (i, &a) in ring.iter().enumerate() {
            sum = add3(sum, cross3(sub3(a, ring[0]), sub3(ring[(i + 1) % ring.len()], ring[0])));
        }
        if length3(sum) > length3(best) {
            best = sum;
        }
    }
    if length3(best) > radius * radius * 1e-6 {
        unit3(best)
    } else {
        [0.0, 0.0, 1.0]
    }
}

/// How far a face's triangles are from the area and box Onshape gives it,
/// as a share of each.
fn mismatch(piece: &mesh::Piece, area: f64, box_: Option<[f64; 6]>) -> f64 {
    let p = &piece.positions;
    let mut covered = 0.0;
    let mut reach = [f64::INFINITY, f64::INFINITY, f64::INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY];
    for t in p.chunks_exact(9) {
        let at = |k: usize| [t[k], t[k + 1], t[k + 2]];
        covered += length3(cross3(sub3(at(3), at(0)), sub3(at(6), at(0)))) / 2.0;
        for k in 0..9 {
            reach[k % 3] = jmin(reach[k % 3], t[k]);
            reach[3 + k % 3] = jmax(reach[3 + k % 3], t[k]);
        }
    }
    let area = area * CM * CM;
    let mut off = if area > 0.0 { (covered - area).abs() / area } else { 0.0 };
    if let Some(b) = box_ {
        let size = distance3([b[0], b[1], b[2]], [b[3], b[4], b[5]]) * CM;
        off += (0..6).map(|k| (reach[k] - b[k] * CM).abs()).fold(0.0, f64::max) / size;
    }
    off
}

/// The other surfaces a face with these edges could be on.
fn other_sides(surface: &Surface, loops: &[Vec<V3>]) -> Vec<Surface> {
    let with = |shape: Shape, outside: f64| Surface { shape, periodic: surface.periodic, step: surface.step, outside };
    match surface.shape {
        Shape::Sphere { .. } | Shape::Torus { .. } => vec![with(surface.shape.clone(), 1.0), with(surface.shape.clone(), -1.0)],
        Shape::Cone { centre, axis, a, b, radius, slope } if slope != 0.0 && loops.len() == 1 => {
            // As wide where its edge is, but widening the other way.
            let ring = &loops[0];
            let height = ring.iter().map(|&p| dot3(sub3(p, centre), axis)).sum::<f64>() / ring.len() as f64;
            vec![with(Shape::Cone { centre, axis, a, b, radius: radius + 2.0 * slope * height, slope: -slope }, surface.outside)]
        }
        _ => Vec::new(),
    }
}

/// surfaceOf: a face's surface, in centimetres; None when Onshape doesn't
/// say what it is.
fn surface_of(description: Option<&SurfaceDesc>, loops: &[Vec<V3>], box_: Option<[f64; 6]>, spline: Option<&FreeForm>, handles: &mut Vec<usize>) -> Result<Option<Face>, brep::Thrown> {
    if let Some(s) = spline {
        if let Some(surface) = free_form(s, handles) {
            return Ok(Some(surface));
        }
    }
    let Some(description) = description else { return Ok(None) };
    Ok(match description {
        SurfaceDesc::Plane { origin, normal } => match (cm(*origin), normal) {
            (Some(o), Some(n)) => Some(brep::plane_surface(Some(o), Some(*n), None)?),
            _ => None,
        },
        SurfaceDesc::Cylinder { origin, axis, radius } => match (cm(*origin), axis) {
            (Some(o), Some(a)) => Some(brep::cone_surface(Some(o), Some(*a), Some(scale3(across(unit3(*a)), radius * CM)), 0.0, 1.0)?),
            _ => None,
        },
        SurfaceDesc::Cone { origin, axis, radius, half_angle } => match (cm(*origin), axis) {
            (Some(o), Some(a)) => {
                let half = crate::or(*half_angle, 0.0);
                let mut s = brep::cone_surface(Some(o), Some(*a), Some(scale3(across(unit3(*a)), crate::or(*radius, 0.0) * CM)), unsafe { sin(half) }, unsafe { cos(half) })?;
                let flat: Vec<V3> = loops.iter().flatten().copied().collect();
                s.fit(&flat);
                Some(s)
            }
            _ => None,
        },
        SurfaceDesc::Sphere { origin, radius } => match cm(*origin) {
            Some(o) => {
                let pole = sphere_pole(loops, radius * CM);
                Some(brep::sphere_surface(Some(o), radius * CM, Some(across(pole)), Some(pole))?)
            }
            None => None,
        },
        SurfaceDesc::Torus { origin, axis, major_radius, minor_radius } => match (cm(*origin), axis) {
            (Some(o), Some(a)) => Some(brep::torus_surface(Some(o), Some(*a), Some(across(unit3(*a))), major_radius * CM, minor_radius * CM, brep::lemon_pole(*major_radius, *minor_radius))?),
            _ => None,
        },
        SurfaceDesc::Sweep { profile, direction } => {
            let (Some(profile), Some(direction)) = (profile, direction) else { return Ok(None) };
            let Some(spline) = spline_curve(profile) else { return Ok(None) };
            let Some(b) = box_ else { return Ok(None) };
            let d = unit3(*direction);
            let mut corners = Vec::new();
            for x in [b[0], b[3]] {
                for y in [b[1], b[4]] {
                    for z in [b[2], b[5]] {
                        corners.push([x * CM, y * CM, z * CM]);
                    }
                }
            }
            let anchor = spline.points[0].0;
            let reach: Vec<f64> = corners.iter().map(|&p| dot3(sub3(p, anchor), d)).collect();
            let size = max_all(&corners.iter().map(|&p| distance3(p, anchor)).collect::<Vec<_>>()) + 1.0;
            let v0 = min_all(&reach) - size;
            let v1 = max_all(&reach) + size;
            let points: Vec<Vec<(V3, f64)>> = spline.points.iter().map(|&(p, w)| vec![(add3(p, scale3(d, v0)), w), (add3(p, scale3(d, v1)), w)]).collect();
            Some(spline_face(&spline_numbers(spline.degree as f64, 1.0, &spline.knots, &[v0, v0, v1, v1], &points), handles))
        }
        SurfaceDesc::Other => None,
    })
}

/// closedSurface: a face with no edges, a whole sphere or torus.
fn closed_surface(description: &SurfaceDesc) -> Option<mesh::Piece> {
    match description {
        SurfaceDesc::Sphere { origin, radius } => {
            let centre = cm(*origin)?;
            let r = radius * CM;
            let at = |u: f64, v: f64| unsafe { add3(centre, [r * cos(v) * cos(u), r * cos(v) * sin(u), r * sin(v)]) };
            let normal_at = |u: f64, v: f64| unsafe { [cos(v) * cos(u), cos(v) * sin(u), sin(v)] };
            let columns = ((2.0 * PI) / angle_step(r)).ceil();
            let rows = jmax(4.0, (columns / 2.0).ceil());
            let lat = |k: f64| -PI / 2.0 + (PI * k) / rows;
            Some(grid(columns, rows, &|i, k| at((2.0 * PI * i) / columns, lat(k)), &|i, k| normal_at((2.0 * PI * i) / columns, lat(k))))
        }
        SurfaceDesc::Torus { origin, axis, major_radius, minor_radius } => {
            let centre = cm(*origin)?;
            let n = unit3((*axis)?);
            let a = across(n);
            let b = cross3(n, a);
            let big = major_radius * CM;
            let small = (minor_radius * CM).abs();
            let ring = |u: f64| unsafe { add3(scale3(a, cos(u)), scale3(b, sin(u))) };
            let columns = ((2.0 * PI) / angle_step(big + small)).ceil();
            let rows = jmax(8.0, ((2.0 * PI) / angle_step(small)).ceil());
            let point = |i: f64, k: f64| {
                let u = (2.0 * PI * i) / columns;
                let v = (2.0 * PI * k) / rows;
                unsafe { add3(centre, add3(scale3(ring(u), big + small * cos(v)), scale3(n, small * sin(v)))) }
            };
            let normal = |i: f64, k: f64| {
                let u = (2.0 * PI * i) / columns;
                let v = (2.0 * PI * k) / rows;
                unsafe { add3(scale3(ring(u), cos(v)), scale3(n, sin(v))) }
            };
            Some(grid(columns, rows, &point, &normal))
        }
        _ => None,
    }
}

/// grid: two triangles for each cell of a grid of points, facing along
/// `normal`.
fn grid(columns: f64, rows: f64, point: &dyn Fn(f64, f64) -> V3, normal: &dyn Fn(f64, f64) -> V3) -> mesh::Piece {
    let mut positions = Vec::new();
    let mut normals = Vec::new();
    let mut i = 0.0;
    while i < columns {
        let mut k = 0.0;
        while k < rows {
            let square = [[i, k], [i + 1.0, k], [i + 1.0, k + 1.0], [i, k + 1.0]];
            for [x, y, z] in [[0, 1, 2], [0, 2, 3]] {
                let tri = [square[x], square[y], square[z]];
                let p: Vec<V3> = tri.iter().map(|&[u, v]| point(u, v)).collect();
                let outward = normal(tri[0][0], tri[0][1]);
                let flip = dot3(cross3(sub3(p[1], p[0]), sub3(p[2], p[0])), outward) < 0.0;
                let ordered = if flip { [tri[0], tri[2], tri[1]] } else { tri };
                if length3(cross3(sub3(p[1], p[0]), sub3(p[2], p[0]))) < 1e-12 {
                    continue;
                }
                for [u, v] in ordered {
                    positions.extend_from_slice(&point(u, v));
                    normals.extend_from_slice(&normal(u, v));
                }
            }
            k += 1.0;
        }
        i += 1.0;
    }
    mesh::Piece { positions, normals }
}

// ---------- faces and parts ----------

/// finishedFaces, for one face: where its triangles are, its area and box.
fn finished_face(part: &Finished, k: usize) -> (usize, usize, f64, [f64; 6]) {
    let t = &part.triangles;
    let from = (part.face_starts[k] * 9.0) as usize;
    let to = if k + 1 < part.face_starts.len() { (part.face_starts[k + 1] * 9.0) as usize } else { t.len() };
    let mut area = 0.0;
    let mut lo = [f64::INFINITY; 3];
    let mut hi = [f64::NEG_INFINITY; 3];
    let mut i = from;
    while i + 8 < to {
        let a = [t[i], t[i + 1], t[i + 2]];
        let b = [t[i + 3], t[i + 4], t[i + 5]];
        let c = [t[i + 6], t[i + 7], t[i + 8]];
        area += length3(cross3(sub3(b, a), sub3(c, a))) / 2.0;
        for p in [a, b, c] {
            for m in 0..3 {
                lo[m] = jmin(lo[m], p[m]);
                hi[m] = jmax(hi[m], p[m]);
            }
        }
        i += 9;
    }
    (from, to, area, [lo[0], lo[1], lo[2], hi[0], hi[1], hi[2]])
}

/// sameFace.
fn same_face(face: &PartFace, area_box: (f64, [f64; 6])) -> bool {
    let Some(b) = face.box_ else { return false };
    let area = face.area * CM * CM;
    if !(area > 0.0) || (area_box.0 - area).abs() > area * 0.005 {
        return false;
    }
    let size = jmax(jmax(b[3] - b[0], b[4] - b[1]), b[5] - b[2]) * CM;
    b.iter().enumerate().all(|(k, v)| (v * CM - area_box.1[k]).abs() <= size * 0.01 + 0.002)
}

/// meshPart.
pub fn mesh_part(faces: &[PartFace], edges: &[Edge], finished: Option<&Finished>) -> PartMesh {
    let edge_runs: Vec<Vec<V3>> = edges.iter().map(edge_points).collect();
    let mut handles: Vec<usize> = Vec::new();
    let mut triangles: Vec<f64> = Vec::new();
    let mut normals: Vec<f64> = Vec::new();
    let mut face_starts = Vec::new();
    let mut face_ids = Vec::new();
    let mut approximate = 0;
    for face in faces {
        let mut loops: Vec<Vec<V3>> = Vec::new();
        for lp in &face.loops {
            let mut ring: Vec<V3> = Vec::new();
            for &(at, forward) in lp {
                let empty = Vec::new();
                let points = if at >= 0.0 && at.fract() == 0.0 { edge_runs.get(at as usize).unwrap_or(&empty) } else { &empty };
                let mut push = |p: V3| {
                    if ring.is_empty() || distance3(*ring.last().unwrap(), p) > 1e-7 {
                        ring.push(p);
                    }
                };
                if forward {
                    points.iter().for_each(|&p| push(p));
                } else {
                    points.iter().rev().for_each(|&p| push(p));
                }
            }
            if ring.len() > 1 && distance3(ring[0], *ring.last().unwrap()) < 1e-7 {
                ring.pop();
            }
            if ring.len() >= 2 {
                loops.push(ring);
            }
        }
        // A reader can bring its own surface, already in centimetres.
        let made = match &face.make {
            Some(make) => Ok(make(&loops)),
            None => surface_of(face.surface.as_ref(), &loops, face.box_, face.spline.as_ref(), &mut handles),
        };
        // surfaceOf threw: meshPart has no catch there, so neither has this;
        // readers make sure it can't.
        let mut surface = made.unwrap_or(None);
        if let Some(s) = surface.as_mut() {
            if crate::truthy(face.outside) {
                s.surface.outside = face.outside;
            }
        }
        let mut piece: Option<mesh::Piece> = None;
        if surface.is_none() {
            if let (Some(k), Some(part)) = (face.finished, finished) {
                let (from, to, area, box_) = finished_face(part, k);
                if same_face(face, (area, box_)) {
                    // Without normals with it, they are worked out below.
                    piece = Some(mesh::Piece {
                        positions: part.triangles[from..to].to_vec(),
                        normals: part.normals.as_ref().map(|n| n[from.min(n.len())..to.min(n.len())].to_vec()).unwrap_or_default(),
                    });
                }
            }
        }
        if piece.is_none() && loops.is_empty() {
            if let Some(d) = &face.surface {
                piece = closed_surface(d);
            }
        }
        if piece.is_none() {
            if loops.is_empty() {
                continue;
            }
            if surface.is_none() {
                approximate += 1;
            }
            piece = mesh::mesh_face(surface.as_ref().map(|f| &f.surface), &loops).unwrap_or(None);
            // Onshape doesn't say which side of its surface a face is on, or
            // which way a cone widens. Where the edges leave that open the
            // face's area and box don't.
            if let (Some(s), true, Some(first)) = (surface.as_mut(), face.outside.is_nan(), &piece) {
                let mut off = mismatch(first, face.area, face.box_);
                let others = if off > 0.02 { other_sides(&s.surface, &loops) } else { Vec::new() };
                for other in others {
                    if let Ok(Some(next)) = mesh::mesh_face(Some(&other), &loops) {
                        let next_off = mismatch(&next, face.area, face.box_);
                        if next_off < off {
                            (piece, off) = (Some(next), next_off);
                        }
                    }
                }
            }
        }
        let Some(piece) = piece else { continue };
        if piece.positions.is_empty() {
            continue;
        }
        face_starts.push((triangles.len() / 9) as u32);
        face_ids.push(face.id);
        triangles.extend_from_slice(&piece.positions);
        if piece.normals.len() == piece.positions.len() {
            normals.extend_from_slice(&piece.normals);
        } else {
            let p = &piece.positions;
            let mut k = 0;
            while k < p.len() {
                let n = unit3(cross3(sub3([p[k + 3], p[k + 4], p[k + 5]], [p[k], p[k + 1], p[k + 2]]), sub3([p[k + 6], p[k + 7], p[k + 8]], [p[k], p[k + 1], p[k + 2]])));
                for _ in 0..3 {
                    normals.extend_from_slice(&n);
                }
                k += 9;
            }
        }
    }
    for h in handles {
        crate::drop_surface(h);
    }
    if face_starts.is_empty() {
        face_starts.push(0);
    }
    PartMesh {
        triangles: triangles.iter().map(|&x| x as f32).collect(),
        normals: normals.iter().map(|&x| x as f32).collect(),
        face_starts,
        face_ids,
        approximate,
    }
}
