//! Meshing one face of a body from its exact surface and its loops: a port
//! of fusion_brep.js's onSurface and fromBoundary (and what they use),
//! statement for statement so the triangles come out the same to the last
//! digit. Vectors measure with V8's Math.hypot, as fusion_brep.js does.
//!
//! The face's loops are rings of points in space (centimetres), each run
//! with the face on its left seen from outside. The result is the face's
//! triangles, three corners each, and a normal at every corner.

use crate::earcut::earcut;
use crate::{hypot, jmax, jmin, truthy, V3};

const PI: f64 = std::f64::consts::PI;
const TWO_PI: f64 = PI * 2.0;

type V2 = [f64; 2];

#[link(wasm_import_module = "env")]
extern "C" {
    fn cos(x: f64) -> f64;
    fn sin(x: f64) -> f64;
    fn atan2(y: f64, x: f64) -> f64;
    fn asin(x: f64) -> f64;
}

// ---------- JavaScript's arithmetic ----------

#[inline]
fn sub3(a: V3, b: V3) -> V3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}
#[inline]
fn add3(a: V3, b: V3) -> V3 {
    [a[0] + b[0], a[1] + b[1], a[2] + b[2]]
}
#[inline]
fn scale3(a: V3, s: f64) -> V3 {
    [a[0] * s, a[1] * s, a[2] * s]
}
#[inline]
fn dot3(a: V3, b: V3) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}
#[inline]
fn cross3(a: V3, b: V3) -> V3 {
    [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
}
#[inline]
fn length3(a: V3) -> f64 {
    hypot(&[a[0], a[1], a[2]])
}
#[inline]
fn unit3(a: V3) -> V3 {
    let l = crate::or(length3(a), 1.0);
    [a[0] / l, a[1] / l, a[2] / l]
}
fn across(n: V3) -> V3 {
    let other = if n[0].abs() < 0.9 { [1.0, 0.0, 0.0] } else { [0.0, 1.0, 0.0] };
    unit3(cross3(n, other))
}

/// Math.sign.
fn sign(x: f64) -> f64 {
    if x.is_nan() {
        f64::NAN
    } else if x > 0.0 {
        1.0
    } else if x < 0.0 {
        -1.0
    } else {
        x
    }
}

/// Math.round.
fn round(x: f64) -> f64 {
    if !x.is_finite() {
        return x;
    }
    let r = x.floor();
    let out = if x - r >= 0.5 { r + 1.0 } else { r };
    if out == 0.0 && x < 0.0 {
        -0.0
    } else {
        out
    }
}

/// Math.min(...values) and Math.max(...values).
fn min_of(values: impl Iterator<Item = f64>) -> f64 {
    values.fold(f64::INFINITY, jmin)
}
fn max_of(values: impl Iterator<Item = f64>) -> f64 {
    values.fold(f64::NEG_INFINITY, jmax)
}

/// A comparison for a stable sort by `a - b`, as Array.prototype.sort
/// takes it (NaN counts as equal).
fn by(a: f64, b: f64) -> std::cmp::Ordering {
    let d = a - b;
    if d < 0.0 {
        std::cmp::Ordering::Less
    } else if d > 0.0 {
        std::cmp::Ordering::Greater
    } else {
        std::cmp::Ordering::Equal
    }
}

/// Set where JavaScript would have thrown (reading past an array, say):
/// the face then gets no triangles at all, not the boundary fallback.
static mut FAILED: bool = false;
fn fail() {
    unsafe { FAILED = true }
}
fn failed() -> bool {
    unsafe { FAILED }
}

// ---------- surfaces ----------

#[derive(Clone)]
pub enum Shape {
    Plane { origin: V3, n: V3, u: V3, v: V3 },
    Cone { centre: V3, axis: V3, a: V3, b: V3, radius: f64, slope: f64 },
    Sphere { centre: V3, radius: f64, a: V3, b: V3, pole: V3 },
    /// `lemon`: the pole a lemon or apple torus has.
    Torus { centre: V3, n: V3, a: V3, b: V3, major: f64, minor: f64, lemon: Option<f64> },
    /// A B-spline kept in lib.rs, and the poles of its sides, each whether
    /// there is one and where: poleAt(0, low), poleAt(0, high),
    /// poleAt(1, low), poleAt(1, high).
    Spline { handle: usize, poles: [f64; 8] },
    /// A grid surface kept in lib.rs, and the sign its normal takes.
    Grid { handle: usize, sign: f64 },
    /// A straight line carried along a helix (a thread's flank): u is the
    /// helix's angle, running on from turn to turn, v how far along the line.
    /// `out` is the line's direction away from the axis, as a share of the
    /// helix's radius, `along` its direction along the axis, and `middle`
    /// the middle of the line.
    Helix { helix: Helix, out: f64, along: f64, middle: f64 },
}

/// A helix: at angle t, `centre` + `major` cos t + `minor` sin t, plus
/// `pitch` (a vector along the unit `axis`) for each turn, its radius
/// growing by `taper` of itself each turn.
#[derive(Clone, Copy)]
pub struct Helix {
    pub centre: V3,
    pub major: V3,
    pub minor: V3,
    pub pitch: V3,
    pub axis: V3,
    pub taper: f64,
}

impl Helix {
    fn spoke(&self, t: f64) -> V3 {
        unsafe { add3(scale3(self.major, cos(t)), scale3(self.minor, sin(t))) }
    }

    /// The point at angle t, moved `out` radii from the axis and `along` it.
    fn point(&self, t: f64, out: f64, along: f64) -> V3 {
        let turns = t / TWO_PI;
        let spoke = scale3(self.spoke(t), 1.0 + self.taper * turns + out);
        add3(self.centre, add3(spoke, add3(scale3(self.pitch, turns), scale3(self.axis, along))))
    }

    pub fn at(&self, t: f64) -> V3 {
        self.point(t, 0.0, 0.0)
    }

    /// The angle and the place along the line of a point on the surface a
    /// line carried along the helix makes. The point's height says which
    /// turn it is on.
    fn to_uv(&self, p: V3, out: f64, along: f64, middle: f64) -> V2 {
        let q = sub3(p, self.centre);
        let x = dot3(q, self.major) / dot3(self.major, self.major);
        let y = dot3(q, self.minor) / dot3(self.minor, self.minor);
        let h = dot3(q, self.axis);
        let rise = dot3(self.pitch, self.axis);
        let angle = unsafe { atan2(y, x) };
        let grown = hypot(&[x, y]) - 1.0;
        let slanted = out.abs() > 1e-9;
        let turns = if slanted {
            (h - grown * along / out) / (rise - self.taper * along / out)
        } else {
            (h - along * middle) / rise
        };
        let t = angle + round(turns - angle / TWO_PI) * TWO_PI;
        let v = if slanted { (grown - self.taper * t / TWO_PI) / out } else { (h - rise * t / TWO_PI) / along };
        [t, v]
    }

    fn normal(&self, uv: V2, out: f64, along: f64) -> V3 {
        let (t, v) = (uv[0], uv[1]);
        let spoke = self.spoke(t);
        let round = unsafe { sub3(scale3(self.minor, cos(t)), scale3(self.major, sin(t))) };
        let radius = 1.0 + self.taper * t / TWO_PI + v * out;
        let du = add3(scale3(round, radius), scale3(add3(self.pitch, scale3(spoke, self.taper)), 1.0 / TWO_PI));
        let dv = add3(scale3(spoke, out), scale3(self.axis, along));
        unit3(cross3(du, dv))
    }
}

pub struct Surface {
    pub shape: Shape,
    pub periodic: [bool; 2],
    pub step: [f64; 2],
    /// Which way the face looks against the surface's own normal, where
    /// the reader knows (0 where not).
    pub outside: f64,
}

impl Surface {
    fn is_plane(&self) -> bool {
        matches!(self.shape, Shape::Plane { .. })
    }

    fn to_uv(&self, p: V3) -> V2 {
        match &self.shape {
            Shape::Plane { origin, u, v, .. } => {
                let q = sub3(p, *origin);
                [dot3(q, *u), dot3(q, *v)]
            }
            Shape::Cone { centre, axis, a, b, .. } => {
                let q = sub3(p, *centre);
                [unsafe { atan2(dot3(q, *b), dot3(q, *a)) }, dot3(q, *axis)]
            }
            Shape::Sphere { centre, radius, a, b, pole } => {
                let q = sub3(p, *centre);
                unsafe { [atan2(dot3(q, *b), dot3(q, *a)), asin(jmax(-1.0, jmin(1.0, dot3(q, *pole) / radius)))] }
            }
            Shape::Torus { centre, n, a, b, major, .. } => {
                let q = sub3(p, *centre);
                let h = dot3(q, *n);
                let x = dot3(q, *a);
                let y = dot3(q, *b);
                unsafe { [atan2(y, x), atan2(h, hypot(&[x, y]) - major)] }
            }
            Shape::Spline { handle, .. } => {
                let (u, v) = crate::spline(*handle).to_uv(p);
                [u, v]
            }
            Shape::Grid { handle, .. } => {
                let (u, v) = crate::grid(*handle).to_uv(p);
                [u, v]
            }
            Shape::Helix { helix, out, along, middle } => helix.to_uv(p, *out, *along, *middle),
        }
    }

    fn from_uv(&self, uv: V2) -> V3 {
        match &self.shape {
            Shape::Plane { origin, u, v, .. } => add3(*origin, add3(scale3(*u, uv[0]), scale3(*v, uv[1]))),
            Shape::Cone { centre, axis, a, b, radius, slope } => {
                let (angle, h) = (uv[0], uv[1]);
                let r = radius + slope * h;
                unsafe { add3(*centre, add3(scale3(*axis, h), add3(scale3(*a, r * cos(angle)), scale3(*b, r * sin(angle))))) }
            }
            Shape::Sphere { centre, radius, a, b, pole } => {
                let (lon, lat) = (uv[0], uv[1]);
                unsafe {
                    add3(
                        *centre,
                        scale3(add3(scale3(add3(scale3(*a, cos(lon)), scale3(*b, sin(lon))), cos(lat)), scale3(*pole, sin(lat))), *radius),
                    )
                }
            }
            Shape::Torus { centre, n, a, b, major, minor, .. } => {
                let (u, v) = (uv[0], uv[1]);
                unsafe {
                    let r = major + minor.abs() * cos(v);
                    add3(*centre, add3(scale3(*n, minor.abs() * sin(v)), add3(scale3(*a, r * cos(u)), scale3(*b, r * sin(u)))))
                }
            }
            Shape::Spline { handle, .. } => {
                let s = crate::spline(*handle);
                let (a, b) = (s.from_u(uv[0]), s.from_v(uv[1]));
                s.place(a, b)
            }
            Shape::Grid { handle, .. } => crate::grid(*handle).place(uv[0], uv[1]),
            Shape::Helix { helix, out, along, .. } => helix.point(uv[0], uv[1] * out, uv[1] * along),
        }
    }

    fn normal(&self, p: V3) -> V3 {
        match &self.shape {
            Shape::Plane { n, .. } => *n,
            Shape::Cone { centre, axis, slope, .. } => {
                let q = sub3(p, *centre);
                let h = dot3(q, *axis);
                let radial = unit3(sub3(q, scale3(*axis, h)));
                unit3(sub3(radial, scale3(*axis, *slope)))
            }
            Shape::Sphere { centre, .. } => unit3(sub3(p, *centre)),
            Shape::Torus { centre, n, major, .. } => {
                let q = sub3(p, *centre);
                let h = dot3(q, *n);
                let ring = scale3(unit3(sub3(q, scale3(*n, h))), *major);
                unit3(sub3(q, ring))
            }
            Shape::Spline { handle, .. } => {
                let s = crate::spline(*handle);
                let (u, v) = s.to_uv(p);
                let (a, b) = (s.from_u(u), s.from_v(v));
                s.normal(a, b)
            }
            Shape::Grid { handle, sign } => {
                let g = crate::grid(*handle);
                let (u, v) = g.to_uv(p);
                scale3(g.normal_at(u, v), *sign)
            }
            Shape::Helix { helix, out, along, .. } => helix.normal(self.to_uv(p), *out, *along),
        }
    }

    /// Whether a point lies on the surface, to within `reach`.
    pub fn holds(&self, p: V3, reach: f64) -> bool {
        self.miss(p) <= reach
    }

    /// How far a point is from the surface.
    pub fn miss(&self, p: V3) -> f64 {
        length3(sub3(self.from_uv(self.to_uv(p)), p))
    }

    /// How many cells a face may be cut into along a parameter. An angle can
    /// run for many turns (round a thread), each needing its full share.
    fn most_cells(&self, axis: usize) -> f64 {
        let turning = self.periodic[axis] || matches!(self.shape, Shape::Spline { .. } | Shape::Grid { .. }) || (axis == 0 && matches!(self.shape, Shape::Helix { .. }));
        if turning {
            20000.0
        } else {
            200.0
        }
    }

    /// surface.normalUv, which only splines and helices have.
    fn normal_uv(&self, uv: V2) -> Option<V3> {
        match &self.shape {
            Shape::Spline { handle, .. } => {
                let s = crate::spline(*handle);
                let (a, b) = (s.from_u(uv[0]), s.from_v(uv[1]));
                Some(s.normal(a, b))
            }
            Shape::Helix { helix, out, along, .. } => Some(helix.normal(uv, *out, *along)),
            _ => None,
        }
    }

    /// The pole a face inside one loop round `axis` runs to, along the other
    /// parameter: the one on the loop's left, or the only one there is. The
    /// left is as seen from outside the face, which for one that faces
    /// against its surface's normal is from the surface's inside.
    fn pole_at(&self, axis: usize, high: bool, near: f64) -> Option<f64> {
        let high = high != (self.outside < 0.0);
        match &self.shape {
            Shape::Sphere { .. } => Some(if high { PI / 2.0 } else { -PI / 2.0 }),
            // A cone's tip: a drilled hole's end, or a point.
            Shape::Cone { radius, slope, .. } => {
                let tip = -radius / slope;
                (tip.is_finite() && tip != near).then_some(tip)
            }
            Shape::Spline { poles, .. } => {
                let at = |high: bool| {
                    let k = (axis * 2 + if high { 1 } else { 0 }) * 2;
                    (poles[k] != 0.0).then(|| poles[k + 1])
                };
                at(high).or_else(|| at(!high))
            }
            Shape::Grid { handle, .. } => {
                if axis != 1 {
                    return None;
                }
                let [low_end, high_end] = crate::grid(*handle).tips();
                if high {
                    high_end.or(low_end)
                } else {
                    low_end.or(high_end)
                }
            }
            Shape::Torus { lemon: Some(pole), .. } => {
                if axis != 0 {
                    return None;
                }
                let mut best: Option<f64> = None;
                for p in [*pole, -*pole] {
                    for k in -2..=2 {
                        let v = p + k as f64 * TWO_PI;
                        if if high { v > near } else { v < near } {
                            match best {
                                None => best = Some(v),
                                Some(b) if (v - near).abs() < (b - near).abs() => best = Some(v),
                                _ => {}
                            }
                        }
                    }
                }
                best
            }
            _ => None,
        }
    }
}

// ---------- polygons in a plane ----------

fn signed_area(polygon: &[V2]) -> f64 {
    let mut area = 0.0;
    let n = polygon.len();
    let mut j = n.wrapping_sub(1);
    for i in 0..n {
        area += (polygon[j][0] - polygon[i][0]) * (polygon[j][1] + polygon[i][1]);
        j = i;
    }
    area / 2.0
}

/// Triangles (index triples into `points`) filling `outer` less `holes`.
fn triangulate(points: &[V2], outer: &[usize], holes: &[Vec<usize>]) -> Vec<[usize; 3]> {
    let mut data = Vec::new();
    let mut index = Vec::new();
    let mut hole_indices = Vec::new();
    for (k, ring) in std::iter::once(outer).chain(holes.iter().map(|h| h.as_slice())).enumerate() {
        if k > 0 {
            hole_indices.push(index.len());
        }
        for &i in ring {
            data.push(points[i][0]);
            data.push(points[i][1]);
            index.push(i);
        }
    }
    let t = earcut(&data, &hole_indices);
    t.chunks_exact(3).map(|c| [index[c[0] as usize], index[c[1] as usize], index[c[2] as usize]]).collect()
}

/// A polygon cut to the band lo <= x[axis] <= hi (Sutherland-Hodgman).
fn clip_band(polygon: &[V2], axis: usize, lo: f64, hi: f64) -> Vec<V2> {
    fn cut(points: &[V2], axis: usize, keep: &dyn Fn(&V2) -> bool, at: f64) -> Vec<V2> {
        let mut out = Vec::new();
        let n = points.len();
        for i in 0..n {
            let a = points[i];
            let b = points[(i + 1) % n];
            let in_a = keep(&a);
            let in_b = keep(&b);
            if in_a {
                out.push(a);
            }
            if in_a != in_b {
                let t = (at - a[axis]) / (b[axis] - a[axis]);
                out.push([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]);
            }
        }
        out
    }
    let first = cut(polygon, axis, &|p: &V2| p[axis] >= lo, lo);
    cut(&first, axis, &|p: &V2| p[axis] <= hi, hi)
}

// ---------- loops in the surface's parameters ----------

struct Unwrapped {
    uv: Vec<V2>,
    turns: [f64; 2],
}

fn unwrap(surface: &Surface, ring: &[V3]) -> Unwrapped {
    let mut uv: Vec<V2> = ring.iter().map(|&p| surface.to_uv(p)).collect();
    let mut turns = [0.0, 0.0];
    for axis in 0..2 {
        if !surface.periodic[axis] {
            continue;
        }
        for i in 1..uv.len() {
            let delta = uv[i][axis] - uv[i - 1][axis];
            let wrap = round(delta / TWO_PI);
            if truthy(wrap) {
                for p in uv[i..].iter_mut() {
                    p[axis] -= wrap * TWO_PI;
                }
            }
        }
        if uv.is_empty() {
            fail();
            return Unwrapped { uv, turns };
        }
        let closing = uv[0][axis] - uv[uv.len() - 1][axis];
        turns[axis] = round(-closing / TWO_PI);
    }
    Unwrapped { uv, turns }
}

/// A loop that goes around once, as a chain from u0 to u0 + 2pi (u being
/// the wrapping parameter `axis`), cut where it crosses u0.
fn chain_from(uv: &[V2], axis: usize, u0: f64, direction: f64) -> Vec<V2> {
    let n = uv.len() as i64;
    let lap = |k: i64| -> V2 {
        let p = uv[(((k % n) + n) % n) as usize];
        let laps = (k as f64 / n as f64).floor();
        let mut q = p;
        q[axis] += laps * direction * TWO_PI;
        q
    };
    let first = uv[0][axis];
    let shift = ((first - u0) / TWO_PI).floor() * TWO_PI;
    let at = |k: i64| -> V2 {
        let mut q = lap(k);
        q[axis] -= shift;
        q
    };
    let mut k: i64 = 0;
    while direction * (at(k)[axis] - u0) > 0.0 && k > -2 * n {
        k -= 1;
    }
    while direction * (at(k + 1)[axis] - u0) <= 0.0 && k < 2 * n {
        k += 1;
    }
    let crossing = |a: V2, b: V2, target: f64| -> V2 {
        let t = (target - a[axis]) / (b[axis] - a[axis]);
        let mut q = [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t];
        q[axis] = target;
        q
    };
    let mut out = vec![crossing(at(k), at(k + 1), u0)];
    let end = u0 + direction * TWO_PI;
    let mut j = k + 1;
    while j < k + 1 + n + 2 {
        let p = at(j);
        if direction * (p[axis] - end) >= 0.0 {
            out.push(crossing(at(j - 1), p, end));
            break;
        }
        out.push(p);
        j += 1;
    }
    out
}

// ---------- triangles out ----------

pub struct Piece {
    pub positions: Vec<f64>,
    pub normals: Vec<f64>,
}

/// Three points per triangle, wound so their normal agrees with the face's
/// outward normal.
fn emit(triangles: &[[(V3, V3); 3]]) -> Piece {
    let mut positions = Vec::with_capacity(triangles.len() * 9);
    let mut normals = Vec::with_capacity(triangles.len() * 9);
    for t in triangles {
        let mut corners = *t;
        let (a, b, c) = (corners[0].0, corners[1].0, corners[2].0);
        let outward = add3(add3(corners[0].1, corners[1].1), corners[2].1);
        if dot3(cross3(sub3(b, a), sub3(c, a)), outward) < 0.0 {
            corners = [corners[0], corners[2], corners[1]];
        }
        for (p, n) in corners {
            positions.extend_from_slice(&p);
            normals.extend_from_slice(&n);
        }
    }
    Piece { positions, normals }
}

// ---------- on the surface ----------

/// A loop with points added where a piece of it, straight or nearly so, is
/// anything but in the surface's parameters: a square's side across a dome
/// is a few points, and joined in angles they would bulge out to an arc.
fn followed(surface: &Surface, ring: &[V3]) -> Vec<V3> {
    if surface.is_plane() || ring.len() < 2 {
        return ring.to_vec();
    }
    let mut out = Vec::with_capacity(ring.len());
    let uv: Vec<V2> = ring.iter().map(|&p| surface.to_uv(p)).collect();
    for k in 0..ring.len() {
        let next = (k + 1) % ring.len();
        out.push(ring[k]);
        follow(surface, (ring[k], uv[k]), (ring[next], uv[next]), 7, &mut out);
    }
    out
}

fn follow(surface: &Surface, a: (V3, V2), b: (V3, V2), deeper: u32, out: &mut Vec<V3>) {
    let long = length3(sub3(b.0, a.0));
    // Joined in the parameters, the short way round.
    let step = [0, 1].map(|axis| {
        let step = b.1[axis] - a.1[axis];
        if surface.periodic[axis] {
            step - round(step / TWO_PI) * TWO_PI
        } else {
            step
        }
    });
    let across = sub3(b.0, a.0);
    let mut off = 0.0;
    for part in [0.25, 0.5, 0.75] {
        let there = surface.from_uv([a.1[0] + step[0] * part, a.1[1] + step[1] * part]);
        off = jmax(off, length3(sub3(there, add3(a.0, scale3(across, part)))));
    }
    let middle = scale3(add3(a.0, b.0), 0.5);
    // An arc drawn every 7.5 degrees is 1.6% of each piece off it.
    if deeper == 0 || !(off > 0.002 && off > long * 0.02) {
        return;
    }
    let there = (middle, surface.to_uv(middle));
    // Not where the surface is nowhere near: more points wouldn't help.
    if !(length3(sub3(surface.from_uv(there.1), middle)) < off / 2.0) {
        return;
    }
    follow(surface, a, there, deeper - 1, out);
    out.push(middle);
    follow(surface, there, b, deeper - 1, out);
}

/// onSurface: None where it can't (and the boundary is used instead).
pub fn on_surface(surface: &Surface, loops: &[Vec<V3>]) -> Option<Piece> {
    let loops: &[Vec<V3>] = &loops.iter().map(|ring| followed(surface, ring)).collect::<Vec<_>>();
    let mut facing = 1.0;
    let unwrapped: Vec<Unwrapped> = loops.iter().map(|ring| unwrap(surface, ring)).collect();
    if failed() {
        return None;
    }
    let mut wrap_axis: i32 = if surface.periodic[0] { 0 } else if surface.periodic[1] { 1 } else { -1 };
    if surface.periodic[0] && surface.periodic[1] && !unwrapped.iter().any(|x| x.turns[0] != 0.0) && unwrapped.iter().any(|x| x.turns[1] != 0.0) {
        wrap_axis = 1;
    }
    let around: Vec<usize> = (0..unwrapped.len()).filter(|&k| wrap_axis >= 0 && unwrapped[k].turns[wrap_axis as usize] != 0.0).collect();
    let mut outer: Vec<V2>;
    let holes: Vec<Vec<V2>>;
    let mut outer_ring: Option<usize> = None;
    if !around.is_empty() {
        let axis = wrap_axis as usize;
        let other = 1 - axis;
        let mut u0 = unwrapped[around[0]].uv[0][axis];
        let rest: Vec<usize> = (0..unwrapped.len()).filter(|k| !around.contains(k)).collect();
        let mut spans: Vec<V2> = rest
            .iter()
            .map(|&k| {
                let uv = &unwrapped[k].uv;
                let lo = min_of(uv.iter().map(|p| p[axis]));
                let hi = max_of(uv.iter().map(|p| p[axis]));
                let from = ((lo - u0) % TWO_PI + TWO_PI) % TWO_PI;
                [from, from + (hi - lo)]
            })
            .collect();
        spans.sort_by(|x, y| by(x[0], y[0]));
        if !spans.is_empty() && spans.iter().all(|s| s[1] - s[0] < TWO_PI) {
            let mut best: Option<V2> = None;
            let mut reach = spans[0][1];
            for k in 1..=spans.len() {
                let next = if k < spans.len() { spans[k][0] } else { spans[0][0] + TWO_PI };
                let width = match best {
                    Some(b) => b[1] - b[0],
                    None => 0.0,
                };
                if next - reach > width {
                    best = Some([reach, next]);
                }
                if k < spans.len() {
                    reach = jmax(reach, spans[k][1]);
                }
            }
            if let Some(b) = best {
                u0 += (b[0] + b[1]) / 2.0;
            }
        }
        let mut chains: Vec<(Vec<V2>, f64)> = around
            .iter()
            .map(|&k| {
                let x = &unwrapped[k];
                let direction = sign(x.turns[axis]);
                let mut chain = chain_from(&x.uv, axis, u0, direction);
                if direction < 0.0 {
                    chain.reverse();
                    for p in chain.iter_mut() {
                        p[axis] += TWO_PI;
                    }
                }
                (chain, direction)
            })
            .collect();
        let handed = if axis == 0 { 1.0 } else { -1.0 };
        if chains.len() >= 2 {
            chains.sort_by(|x, y| by(x.0[0][other], y.0[0][other]));
            let (low, low_direction) = &chains[0];
            let (high, high_direction) = &chains[chains.len() - 1];
            outer = low.iter().chain(high.iter().rev()).copied().collect();
            facing = low_direction * handed;
            if surface.periodic[other] && truthy(surface.outside) {
                let mid = low.len() / 2;
                let sample = surface.from_uv(low[mid]);
                let mut ahead = low[mid];
                ahead[other] += 1e-4;
                let mut along = low[(low.len() - 1).min(mid + 1)];
                along[other] = low[mid][other];
                let looking_out = dot3(cross3(sub3(surface.from_uv(along), sample), sub3(surface.from_uv(ahead), sample)), surface.normal(sample)) * low_direction;
                let s = sign(looking_out);
                if !(s == surface.outside) {
                    let wrapped: Vec<V2> = low
                        .iter()
                        .map(|p| {
                            let mut q = *p;
                            q[other] += TWO_PI;
                            q
                        })
                        .collect();
                    outer = high.iter().copied().chain(wrapped.iter().rev().copied()).collect();
                    facing = high_direction * handed;
                }
            }
        } else {
            let (chain, direction) = &chains[0];
            let high = direction * handed > 0.0;
            let pole = surface.pole_at(axis, high, chain[0][other])?;
            if (pole > chain[0][other]) != high {
                facing = -1.0;
            }
            let left = chain[0][axis];
            let right = chain[chain.len() - 1][axis];
            let mut cap = [[0.0, 0.0], [0.0, 0.0]];
            cap[0][axis] = right;
            cap[0][other] = pole;
            cap[1][axis] = left;
            cap[1][other] = pole;
            outer = chain.clone();
            outer.extend_from_slice(&cap);
        }
        let lo = jmin(u0, u0 + TWO_PI);
        holes = rest
            .iter()
            .map(|&k| {
                let uv = &unwrapped[k].uv;
                let centre = uv.iter().fold(0.0, |s, p| s + p[axis]) / uv.len() as f64;
                let shift = ((centre - lo) / TWO_PI).floor() * TWO_PI;
                uv.iter()
                    .map(|p| {
                        let mut q = *p;
                        q[axis] -= shift;
                        q
                    })
                    .collect()
            })
            .collect();
    } else {
        let areas: Vec<f64> = unwrapped.iter().map(|x| signed_area(&x.uv).abs()).collect();
        let biggest = max_of(areas.iter().copied());
        let outer_index = match areas.iter().position(|&a| a == biggest) {
            Some(k) => k,
            None => {
                fail();
                return None;
            }
        };
        outer = unwrapped[outer_index].uv.clone();
        outer_ring = Some(outer_index);
        facing = crate::or(sign(signed_area(&outer)), 1.0);
        let boxes: Vec<V2> = (0..2).map(|axis| [min_of(outer.iter().map(|p| p[axis])), max_of(outer.iter().map(|p| p[axis]))]).collect();
        holes = (0..unwrapped.len())
            .filter(|&k| k != outer_index)
            .map(|k| {
                let mut uv = unwrapped[k].uv.clone();
                for axis in 0..2 {
                    if !surface.periodic[axis] {
                        continue;
                    }
                    let centre = uv.iter().fold(0.0, |s, p| s + p[axis]) / uv.len() as f64;
                    let middle = (boxes[axis][0] + boxes[axis][1]) / 2.0;
                    let shift = round((centre - middle) / TWO_PI) * TWO_PI;
                    for p in uv.iter_mut() {
                        p[axis] -= shift;
                    }
                }
                uv
            })
            .collect();
    }
    if outer.len() < 3 {
        return None;
    }

    // The outward normal: the surface's own, turned to agree with the cross
    // product of its parameter directions at a point of the face, times
    // `facing`.
    let sample = outer[outer.len() / 2];
    let h = 1e-4;
    let at = surface.from_uv(sample);
    let step = |axis: usize| -> V3 {
        let mut ahead = sample;
        ahead[axis] += h;
        let d = sub3(surface.from_uv(ahead), at);
        if length3(d) > 1e-12 {
            return d;
        }
        let mut behind = sample;
        behind[axis] -= h;
        sub3(at, surface.from_uv(behind))
    };
    let du = step(0);
    let dv = step(1);
    let across = scale3(cross3(du, dv), facing);
    let turn = if dot3(across, surface.normal(at)) < 0.0 { -1.0 } else { 1.0 };
    let normal_at = |p: V3| scale3(surface.normal(p), turn);

    let rings: Vec<&Vec<V2>> = std::iter::once(&outer).chain(holes.iter()).collect();
    if surface.is_plane() {
        let points: Vec<V2> = rings.iter().flat_map(|r| r.iter().copied()).collect();
        let mut at = 0;
        let index_rings: Vec<Vec<usize>> = rings
            .iter()
            .map(|r| {
                r.iter()
                    .map(|_| {
                        at += 1;
                        at - 1
                    })
                    .collect()
            })
            .collect();
        let triangles = triangulate(&points, &index_rings[0], &index_rings[1..]);
        let corners: Vec<[(V3, V3); 3]> = triangles
            .iter()
            .map(|t| {
                let p = t.map(|k| surface.from_uv(points[k]));
                [(p[0], normal_at(p[0])), (p[1], normal_at(p[1])), (p[2], normal_at(p[2]))]
            })
            .collect();
        return Some(emit(&corners));
    }

    // A curved face: its domain cut into cells along the grid lines of the
    // curved parameters, each cell triangulated and mapped onto the surface.
    let steps = surface.step;
    let bounds: Vec<V2> = (0..2)
        .map(|axis| {
            let all = rings.iter().flat_map(|r| r.iter().map(move |p| p[axis]));
            let lo = min_of(all.clone());
            let hi = max_of(all);
            [lo, hi]
        })
        .collect();
    // A face that is long both ways (a coil with a fine section) keeps to a
    // number of cells a page can draw.
    let cells = |axis: usize| -> f64 {
        let [lo, hi] = bounds[axis];
        if steps[axis].is_finite() {
            jmin(surface.most_cells(axis), jmax(1.0, ((hi - lo) / steps[axis]).ceil()))
        } else {
            1.0
        }
    };
    const MOST: f64 = 150000.0;
    let coarser = jmax(1.0, (cells(0) * cells(1) / MOST).sqrt());
    let cuts: Vec<Vec<f64>> = (0..2)
        .map(|axis| {
            let [lo, hi] = bounds[axis];
            if !steps[axis].is_finite() {
                return vec![lo, hi];
            }
            let count = (cells(axis) / coarser).ceil();
            // Array.from({ length: NaN }) is empty.
            if count.is_nan() {
                return Vec::new();
            }
            let count = count as usize;
            (0..=count).map(|k| lo + ((hi - lo) * k as f64) / count as f64).collect()
        })
        .collect();
    let corner = |uv: V2| -> (V3, V3) {
        let p = surface.from_uv(uv);
        match surface.normal_uv(uv) {
            Some(n) => (p, scale3(n, turn)),
            None => (p, normal_at(p)),
        }
    };
    let boxes: Vec<[V2; 2]> = rings
        .iter()
        .map(|ring| {
            let b: Vec<V2> = (0..2).map(|axis| [min_of(ring.iter().map(|p| p[axis])), max_of(ring.iter().map(|p| p[axis]))]).collect();
            [b[0], b[1]]
        })
        .collect();
    let mut triangles: Vec<[(V3, V3); 3]> = Vec::new();
    let mut cell_area = 0.0;
    if cuts[0].len() >= 2 {
        for i in 0..cuts[0].len() - 1 {
            let (u0, u1) = (cuts[0][i], cuts[0][i + 1]);
            let column: Vec<Option<Vec<V2>>> = rings
                .iter()
                .enumerate()
                .map(|(k, ring)| if boxes[k][0][1] < u0 || boxes[k][0][0] > u1 { None } else { Some(clip_band(ring, 0, u0, u1)) })
                .collect();
            match &column[0] {
                Some(c) if c.len() >= 3 => {}
                _ => continue,
            }
            if cuts[1].len() < 2 {
                continue;
            }
            for j in 0..cuts[1].len() - 1 {
                let (v0, v1) = (cuts[1][j], cuts[1][j + 1]);
                let piece: Vec<Option<Vec<V2>>> = column
                    .iter()
                    .enumerate()
                    .map(|(k, ring)| match ring {
                        Some(ring) if !(boxes[k][1][1] < v0 || boxes[k][1][0] > v1) => {
                            let r = clip_band(ring, 1, v0, v1);
                            if r.len() >= 3 && signed_area(&r).abs() > 1e-14 {
                                Some(r)
                            } else {
                                None
                            }
                        }
                        _ => None,
                    })
                    .collect();
                let first = match &piece[0] {
                    Some(r) => r,
                    None => continue,
                };
                let kept: Vec<&Vec<V2>> = piece.iter().flatten().collect();
                let net = signed_area(first).abs() - piece[1..].iter().flatten().fold(0.0, |sum, ring| sum + signed_area(ring).abs());
                if net <= signed_area(first).abs() * 1e-9 {
                    continue;
                }
                let points: Vec<V2> = kept.iter().flat_map(|r| r.iter().copied()).collect();
                let ears: Vec<[usize; 3]> = if kept.len() == 1 && kept[0].len() == 3 {
                    vec![[0, 1, 2]]
                } else {
                    let mut at = 0;
                    let index_rings: Vec<Vec<usize>> = kept
                        .iter()
                        .map(|r| {
                            r.iter()
                                .map(|_| {
                                    at += 1;
                                    at - 1
                                })
                                .collect()
                        })
                        .collect();
                    triangulate(&points, &index_rings[0], &index_rings[1..])
                };
                for [x, y, z] in ears {
                    let flat_area = signed_area(&[points[x], points[y], points[z]]).abs();
                    let reach = max_of(
                        [[x, y], [y, z], [z, x]].iter().map(|&[m, n]| hypot(&[points[m][0] - points[n][0], points[m][1] - points[n][1]])),
                    );
                    if flat_area < 1e-14 || flat_area < reach * reach * 1e-9 {
                        continue;
                    }
                    cell_area += flat_area;
                    triangles.push([corner(points[x]), corner(points[y]), corner(points[z])]);
                }
            }
        }
    }
    // A hole that crosses a cell's edge can come out of the cells wrong:
    // such a face is triangulated whole instead, its long triangles split.
    let expected = signed_area(&outer).abs() - holes.iter().fold(0.0, |sum, ring| sum + signed_area(ring).abs());
    if !holes.is_empty() && expected > 0.0 && (cell_area - expected).abs() > expected * 0.005 {
        if let Some(whole) = refined(&outer, &holes, steps) {
            triangles.clear();
            for t in whole {
                triangles.push([corner(t[0]), corner(t[1]), corner(t[2])]);
            }
        }
    }
    let mut out = emit(&triangles);
    // A spline's parameters can fold over or pinch to a point, so the side
    // it faces is checked in space too, against Newell's normal of the
    // outer loop.
    if let (Shape::Spline { .. }, Some(k)) = (&surface.shape, outer_ring) {
        let ring_points = &loops[k];
        let mut ring = [0.0, 0.0, 0.0];
        let n = ring_points.len();
        for i in 0..n {
            let a = ring_points[i];
            let b = ring_points[(i + 1) % n];
            ring = add3(ring, [(a[1] - b[1]) * (a[2] + b[2]), (a[2] - b[2]) * (a[0] + b[0]), (a[0] - b[0]) * (a[1] + b[1])]);
        }
        let mut facing_now = [0.0, 0.0, 0.0];
        let p = &out.positions;
        let mut i = 0;
        while i + 8 < p.len() {
            facing_now = add3(
                facing_now,
                cross3([p[i + 3] - p[i], p[i + 4] - p[i + 1], p[i + 5] - p[i + 2]], [p[i + 6] - p[i], p[i + 7] - p[i + 1], p[i + 8] - p[i + 2]]),
            );
            i += 9;
        }
        if dot3(facing_now, ring) < 0.0 {
            let mut i = 0;
            while i + 8 < out.positions.len() {
                for k in 0..3 {
                    out.positions.swap(i + 3 + k, i + 6 + k);
                    out.normals.swap(i + 3 + k, i + 6 + k);
                }
                i += 9;
            }
            for v in out.normals.iter_mut() {
                *v = -*v;
            }
        }
    }
    Some(out)
}

/// The face's domain triangulated whole, then each triangle split until no
/// edge spans more than a cell's step along either parameter.
fn refined(outer: &[V2], holes: &[Vec<V2>], steps: [f64; 2]) -> Option<Vec<[V2; 3]>> {
    let mut points: Vec<V2> = outer.iter().chain(holes.iter().flatten()).copied().collect();
    let mut at = 0;
    let mut rings: Vec<Vec<usize>> = Vec::new();
    for ring in std::iter::once(outer).chain(holes.iter().map(|h| h.as_slice())) {
        rings.push(
            ring.iter()
                .map(|_| {
                    at += 1;
                    at - 1
                })
                .collect(),
        );
    }
    let mut tris = triangulate(&points, &rings[0], &rings[1..]);
    if tris.is_empty() {
        return None;
    }
    let mut middles: std::collections::HashMap<(usize, usize), usize> = std::collections::HashMap::new();
    for _ in 0..12 {
        let mut split = false;
        let mut next = Vec::with_capacity(tris.len());
        for &[a, b, c] in &tris {
            let mut mid = |p: usize, q: usize| -> isize {
                let long = (0..2).any(|axis| steps[axis].is_finite() && (points[p][axis] - points[q][axis]).abs() > steps[axis] * 1.01);
                if !long {
                    return -1;
                }
                let key = if p < q { (p, q) } else { (q, p) };
                if let Some(&m) = middles.get(&key) {
                    return m as isize;
                }
                let m = points.len();
                middles.insert(key, m);
                points.push([(points[p][0] + points[q][0]) / 2.0, (points[p][1] + points[q][1]) / 2.0]);
                m as isize
            };
            let ab = mid(a, b);
            let bc = mid(b, c);
            let ca = mid(c, a);
            let n = (ab >= 0) as u32 + (bc >= 0) as u32 + (ca >= 0) as u32;
            if n == 0 {
                next.push([a, b, c]);
                continue;
            }
            split = true;
            let (ab, bc, ca) = (ab as usize, bc as usize, ca as usize);
            let (hab, hbc, hca) = (ab != usize::MAX, bc != usize::MAX, ca != usize::MAX);
            if n == 3 {
                next.extend_from_slice(&[[a, ab, ca], [ab, b, bc], [ca, bc, c], [ab, bc, ca]]);
            } else if n == 1 {
                if hab {
                    next.extend_from_slice(&[[a, ab, c], [ab, b, c]]);
                } else if hbc {
                    next.extend_from_slice(&[[a, b, bc], [a, bc, c]]);
                } else {
                    next.extend_from_slice(&[[a, b, ca], [ca, b, c]]);
                }
            } else if !hab {
                next.extend_from_slice(&[[a, b, bc], [a, bc, ca], [ca, bc, c]]);
            } else if !hbc {
                next.extend_from_slice(&[[a, ab, ca], [ab, b, c], [ab, c, ca]]);
            } else {
                let _ = hca;
                next.extend_from_slice(&[[a, ab, c], [ab, b, bc], [ab, bc, c]]);
            }
        }
        tris = next;
        if !split {
            break;
        }
        if tris.len() > 60000 {
            return None;
        }
    }
    Some(tris.iter().map(|t| [points[t[0]], points[t[1]], points[t[2]]]).collect())
}

// ---------- faces with no surface ----------

pub struct SphereFit {
    pub centre: V3,
    pub radius: f64,
    pub worst: f64,
    pub c: V3,
    pub span: f64,
}

/// The sphere nearest the points (least squares), how far the worst point
/// is from it, their centroid and how far they spread from it.
pub fn fit_sphere(points: &[V3]) -> Option<SphereFit> {
    if points.len() < 8 {
        return None;
    }
    let c = scale3(points.iter().fold([0.0, 0.0, 0.0], |sum, p| add3(sum, *p)), 1.0 / points.len() as f64);
    let mut m = [[0.0f64; 5]; 4];
    for p in points {
        let q = sub3(*p, c);
        let row = [2.0 * q[0], 2.0 * q[1], 2.0 * q[2], 1.0];
        let rhs = dot3(q, q);
        for i in 0..4 {
            for j in 0..4 {
                m[i][j] += row[i] * row[j];
            }
            m[i][4] += row[i] * rhs;
        }
    }
    for i in 0..4 {
        let mut pivot = i;
        for r in i + 1..4 {
            if m[r][i].abs() > m[pivot][i].abs() {
                pivot = r;
            }
        }
        m.swap(i, pivot);
        if m[i][i].abs() < 1e-18 {
            return None;
        }
        for r in 0..4 {
            if r == i {
                continue;
            }
            let f = m[r][i] / m[i][i];
            for k in i..5 {
                m[r][k] -= f * m[i][k];
            }
        }
    }
    let x: Vec<f64> = (0..4).map(|i| m[i][4] / m[i][i]).collect();
    let centre = add3(c, [x[0], x[1], x[2]]);
    let head = [x[0], x[1], x[2]];
    let radius = jmax(0.0, x[3] + dot3(head, head)).sqrt();
    if !(radius > 0.0) {
        return None;
    }
    let mut worst = 0.0;
    for p in points {
        worst = jmax(worst, (length3(sub3(*p, centre)) - radius).abs());
    }
    let span = max_of(points.iter().map(|p| length3(sub3(*p, c))));
    Some(SphereFit { centre, radius, worst, c, span })
}

/// Heights over a plane that put each point on a sphere, its radius eased
/// at each boundary point to pass through it exactly (by inverse distance).
struct Round {
    /// Boundary points: x, y and how far off the sphere they are.
    misses: Vec<f64>,
    radius: f64,
    cx: f64,
    cy: f64,
    cz: f64,
    side: f64,
    h: f64,
}

impl Round {
    fn radius_at(&self, x: f64, y: f64) -> f64 {
        let mut sum = 0.0;
        let mut weights = 0.0;
        for m in self.misses.chunks_exact(3) {
            let (dx, dy) = (x - m[0], y - m[1]);
            let d2 = dx * dx + dy * dy;
            if d2 < 1e-18 {
                return self.radius + m[2];
            }
            let w = 1.0 / (d2 * d2);
            sum += w * m[2];
            weights += w;
        }
        self.radius + sum / weights
    }

    fn at(&self, x: f64, y: f64) -> f64 {
        let r = self.radius_at(x, y);
        let (dx, dy) = (x - self.cx, y - self.cy);
        let flat = dx * dx + dy * dy;
        self.cz + self.side * jmax(0.0, r * r - flat).sqrt()
    }

    /// The height at x, y and its slopes along x and y.
    fn slopes(&self, x: f64, y: f64) -> V3 {
        let z = self.at(x, y);
        [z, (self.at(x + self.h, y) - z) / self.h, (self.at(x, y + self.h) - z) / self.h]
    }
}

/// The quadratic that fits a patch's boundary heights best, plus what it
/// misses at the boundary spread inwards by inverse distance.
struct Curved {
    q: [f64; 6],
    misses: Vec<f64>,
}

impl Curved {
    fn quad(&self, x: f64, y: f64) -> f64 {
        let [qa, qb, qc, qd, qe, qf] = self.q;
        qa * x * x + qb * x * y + qc * y * y + qd * x + qe * y + qf
    }

    /// The height at x, y and its slopes along x and y.
    fn slopes(&self, x: f64, y: f64) -> V3 {
        let mut sum = 0.0;
        let mut weights = 0.0;
        for m in self.misses.chunks_exact(3) {
            let (dx, dy) = (x - m[0], y - m[1]);
            let d2 = dx * dx + dy * dy;
            if d2 < 1e-18 {
                sum = m[2];
                weights = 1.0;
                break;
            }
            let w = 1.0 / (d2 * d2);
            sum += w * m[2];
            weights += w;
        }
        let [qa, qb, qc, qd, qe, _] = self.q;
        let h = self.quad(x, y) + if truthy(weights) { sum / weights } else { 0.0 };
        [h, 2.0 * qa * x + qb * y + qd, qb * x + 2.0 * qc * y + qe]
    }
}

/// A height over the patch's plane: (x, y) -> [height, d/dx, d/dy].
enum Height {
    Round(Round),
    Curved(Curved),
}

impl Height {
    fn at(&self, x: f64, y: f64) -> V3 {
        match self {
            Height::Round(r) => r.slopes(x, y),
            Height::Curved(c) => c.slopes(x, y),
        }
    }
}

fn round_fill(points: &[V3], origin: V3, u: V3, v: V3, normal: V3) -> Option<Height> {
    let fit = fit_sphere(points)?;
    if fit.worst > fit.radius * 0.15 || fit.radius > fit.span * 5.0 {
        return None;
    }
    let (centre, radius) = (fit.centre, fit.radius);
    let local = sub3(centre, origin);
    let (cx, cy, cz) = (dot3(local, u), dot3(local, v), dot3(local, normal));
    let side = crate::or(sign(points.iter().fold(0.0, |sum, p| sum + dot3(sub3(*p, centre), normal))), 1.0);
    let mut misses = Vec::with_capacity(points.len() * 3);
    for p in points {
        let q = sub3(*p, origin);
        misses.extend_from_slice(&[dot3(q, u), dot3(q, v), length3(sub3(*p, centre)) - radius]);
    }
    let h = 1e-5 * crate::or(fit.span, 1.0);
    Some(Height::Round(Round { misses, radius, cx, cy, cz, side, h }))
}

fn curved_fill(samples: &[V3]) -> Option<Height> {
    if samples.len() < 12 {
        return None;
    }
    let mut m = [[0.0f64; 7]; 6];
    for s in samples {
        let (x, y, h) = (s[0], s[1], s[2]);
        let row = [x * x, x * y, y * y, x, y, 1.0];
        for i in 0..6 {
            for j in 0..6 {
                m[i][j] += row[i] * row[j];
            }
            m[i][6] += row[i] * h;
        }
    }
    for i in 0..6 {
        let mut pivot = i;
        for r in i + 1..6 {
            if m[r][i].abs() > m[pivot][i].abs() {
                pivot = r;
            }
        }
        m.swap(i, pivot);
        if m[i][i].abs() < 1e-15 {
            return None;
        }
        for r in 0..6 {
            if r == i {
                continue;
            }
            let f = m[r][i] / m[i][i];
            for k in i..7 {
                m[r][k] -= f * m[i][k];
            }
        }
    }
    let q = [m[0][6] / m[0][0], m[1][6] / m[1][1], m[2][6] / m[2][2], m[3][6] / m[3][3], m[4][6] / m[4][4], m[5][6] / m[5][5]];
    let curved = Curved { q, misses: Vec::new() };
    let span = crate::or(max_of(samples.iter().map(|s| hypot(&[s[0], s[1]]))), 1.0);
    if max_of(samples.iter().map(|s| s[2].abs())) < span * 1e-3 {
        return None;
    }
    let mut misses = Vec::with_capacity(samples.len() * 3);
    for s in samples {
        misses.extend_from_slice(&[s[0], s[1], s[2] - curved.quad(s[0], s[1])]);
    }
    Some(Height::Curved(Curved { q, misses }))
}

/// fromBoundary: a face on a surface this can't evaluate, triangulated in
/// the plane that fits its boundary best (lifted onto a fitted sphere or
/// quadratic where the boundary is curved).
pub fn from_boundary(loops: &[Vec<V3>]) -> Option<Piece> {
    let all: Vec<V3> = loops.iter().flatten().copied().collect();
    let centre = scale3(all.iter().fold([0.0, 0.0, 0.0], |s, p| add3(s, *p)), 1.0 / all.len() as f64);
    let newell = |ring: &Vec<V3>| -> V3 {
        let mut sum = [0.0, 0.0, 0.0];
        let n = ring.len();
        for i in 0..n {
            let a = ring[i];
            let b = ring[(i + 1) % n];
            sum = add3(sum, [(a[1] - b[1]) * (a[2] + b[2]), (a[2] - b[2]) * (a[0] + b[0]), (a[0] - b[0]) * (a[1] + b[1])]);
        }
        sum
    };
    let sums: Vec<V3> = loops.iter().map(newell).collect();
    if sums.is_empty() {
        fail();
        return None;
    }
    let mut outer_index = 0;
    for k in 0..sums.len() {
        if length3(sums[k]) > length3(sums[outer_index]) {
            outer_index = k;
        }
    }
    if length3(sums[outer_index]) < 1e-12 {
        return None;
    }
    let normal = unit3(sums[outer_index]);
    let ordered: Vec<&Vec<V3>> = std::iter::once(&loops[outer_index]).chain(loops.iter().enumerate().filter(|(k, _)| *k != outer_index).map(|(_, r)| r)).collect();
    let u = across(normal);
    let v = cross3(normal, u);
    let mut points: Vec<(V3, V2)> = Vec::new();
    let mut rings: Vec<Vec<usize>> = Vec::new();
    for ring in &ordered {
        let mut indices = Vec::new();
        for p in ring.iter() {
            let q = sub3(*p, centre);
            points.push((*p, [dot3(q, u), dot3(q, v)]));
            indices.push(points.len() - 1);
        }
        rings.push(indices);
    }
    let uvs: Vec<V2> = points.iter().map(|x| x.1).collect();
    let triangles = triangulate(&uvs, &rings[0], &rings[1..]);
    let ps: Vec<V3> = points.iter().map(|x| x.0).collect();
    let height = match round_fill(&ps, centre, u, v, normal) {
        Some(h) => Some(h),
        None => curved_fill(&points.iter().map(|x| [x.1[0], x.1[1], dot3(sub3(x.0, centre), normal)]).collect::<Vec<V3>>()),
    };
    let height = match height {
        Some(h) => h,
        None => {
            let corners: Vec<[(V3, V3); 3]> = triangles.iter().map(|t| t.map(|k| (points[k].0, normal))).collect();
            return Some(emit(&corners));
        }
    };
    let lift = |xy: V2| -> (V3, V3) {
        let [h, hx, hy] = height.at(xy[0], xy[1]);
        (
            add3(centre, add3(add3(scale3(u, xy[0]), scale3(v, xy[1])), scale3(normal, h))),
            unit3(sub3(normal, add3(scale3(u, hx), scale3(v, hy)))),
        )
    };
    let pieces = 4;
    let mut out: Vec<[(V3, V3); 3]> = Vec::new();
    for &[i, j, k] in &triangles {
        let (a, b, c) = (points[i], points[j], points[k]);
        let corner = |m: i32, n: i32| -> (V3, V3) {
            if m == pieces && n == 0 {
                return (a.0, lift(a.1).1);
            }
            if m == 0 && n == pieces {
                return (b.0, lift(b.1).1);
            }
            if m == 0 && n == 0 {
                return (c.0, lift(c.1).1);
            }
            let wa = m as f64 / pieces as f64;
            let wb = n as f64 / pieces as f64;
            let wc = 1.0 - wa - wb;
            lift([0, 1].map(|axis| a.1[axis] * wa + b.1[axis] * wb + c.1[axis] * wc))
        };
        for m in 0..pieces {
            let mut n = 0;
            while n + m < pieces {
                out.push([corner(m + 1, n), corner(m, n + 1), corner(m, n)]);
                if m + n + 2 <= pieces {
                    out.push([corner(m + 1, n), corner(m + 1, n + 1), corner(m, n + 1)]);
                }
                n += 1;
            }
        }
    }
    Some(emit(&out))
}

/// One face: on its surface where there is one and that works, else from
/// its boundary.
/// Err where JavaScript would have thrown.
pub fn mesh_face(surface: Option<&Surface>, loops: &[Vec<V3>]) -> Result<Option<Piece>, ()> {
    unsafe { FAILED = false }
    if loops.is_empty() {
        return Ok(None);
    }
    if let Some(s) = surface {
        let piece = on_surface(s, loops);
        if failed() {
            return Err(());
        }
        if piece.is_some() {
            return Ok(piece);
        }
    }
    let piece = from_boundary(loops);
    if failed() {
        return Err(());
    }
    Ok(piece)
}
