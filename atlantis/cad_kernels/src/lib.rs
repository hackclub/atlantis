//! The number-heavy parts of the CAD previews, for WebAssembly.
//!
//! Every function here is a straight port of the JavaScript it replaced in
//! static/atlantis_site/fusion_brep.js, fusion_history.js and
//! parasolid_brep.js, written so the results are the same to the last bit:
//! the same operations in the same order, JavaScript's rules for NaN,
//! Math.min and Math.max, and V8's Math.hypot. The trigonometry comes from
//! the page (Math.cos, Math.sin and the rest) for the same reason.
//! cad_kernels.js loads the module.
//!
//! JavaScript hands data over by writing it into the shared buffer that
//! `scratch` returns, then calling a `*_new` function, which copies it into a
//! surface kept here and returns its handle. Results come back in the
//! 16-number buffer that `out` points to. A Fusion file goes into the buffer
//! that `bytes` returns, and brep.rs reads it (`sab_open`); its bodies come
//! back in `result`, `floats`, `wholes` and `text`.

#![allow(static_mut_refs)]
#![allow(clippy::too_many_arguments)]

use std::f64::consts::PI;

mod brep;
mod earcut;
mod measure;
mod mesh;
mod nearest;

use nearest::{Metric, Nearest};

#[link(wasm_import_module = "env")]
extern "C" {
    fn cos(x: f64) -> f64;
    fn sin(x: f64) -> f64;
}

const TWO_PI: f64 = 2.0 * PI;

// ---------- JavaScript's arithmetic rules ----------

/// Math.max(a, b).
#[inline]
pub(crate) fn jmax(a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if a > b {
        a
    } else if b > a {
        b
    } else if a == 0.0 && a.is_sign_negative() {
        b
    } else {
        a
    }
}

/// Math.min(a, b).
#[inline]
pub(crate) fn jmin(a: f64, b: f64) -> f64 {
    if a.is_nan() || b.is_nan() {
        f64::NAN
    } else if a < b {
        a
    } else if b < a {
        b
    } else if a == 0.0 && b.is_sign_negative() {
        b
    } else {
        a
    }
}

/// Whether a number counts as true in JavaScript.
#[inline]
pub(crate) fn truthy(x: f64) -> bool {
    x != 0.0 && !x.is_nan()
}

/// `x || fallback`.
#[inline]
pub(crate) fn or(x: f64, fallback: f64) -> f64 {
    if truthy(x) {
        x
    } else {
        fallback
    }
}

/// V8's Math.hypot for three numbers.
pub(crate) fn hypot3(a: f64, b: f64, c: f64) -> f64 {
    hypot(&[a, b, c])
}

/// V8's Math.hypot: scaled by the largest, summed with Kahan's
/// compensation.
pub(crate) fn hypot(numbers: &[f64]) -> f64 {
    let mut values = [0.0f64; 4];
    for (k, x) in numbers.iter().enumerate() {
        values[k] = x.abs();
    }
    let values = &values[..numbers.len()];
    let mut max = 0.0f64;
    let mut nan = false;
    for &v in values {
        if v.is_nan() {
            nan = true;
        } else if v > max {
            max = v;
        }
    }
    if max == f64::INFINITY {
        return f64::INFINITY;
    }
    if nan {
        return f64::NAN;
    }
    if max == 0.0 {
        return 0.0;
    }
    let mut sum = 0.0f64;
    let mut compensation = 0.0f64;
    for &v in values {
        let n = v / max;
        let summand = n * n - compensation;
        let preliminary = sum + summand;
        compensation = (preliminary - sum) - summand;
        sum = preliminary;
    }
    sum.sqrt() * max
}

pub(crate) type V3 = [f64; 3];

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
/// parasolid_brep.js's length3: a plain square root.
#[inline]
fn length3(a: V3) -> f64 {
    (a[0] * a[0] + a[1] * a[1] + a[2] * a[2]).sqrt()
}
/// parasolid_brep.js's unit3.
#[inline]
fn unit3(a: V3) -> V3 {
    let l = or(length3(a), 1.0);
    [a[0] / l, a[1] / l, a[2] / l]
}
/// fusion_brep.js's unit3, which measures with Math.hypot.
#[inline]
fn unit3_hypot(a: V3) -> V3 {
    let l = or(hypot3(a[0], a[1], a[2]), 1.0);
    [a[0] / l, a[1] / l, a[2] / l]
}

// ---------- buffers shared with JavaScript ----------

static mut SCRATCH: Vec<f64> = Vec::new();
static mut OUT: [f64; 16] = [0.0; 16];

/// A buffer of at least `n` numbers for JavaScript to write a surface into.
/// It moves when it grows, so JavaScript asks for it before every write.
#[no_mangle]
pub extern "C" fn scratch(n: usize) -> *mut f64 {
    unsafe {
        if SCRATCH.len() < n {
            SCRATCH.resize(n, 0.0);
        }
        SCRATCH.as_mut_ptr()
    }
}

#[no_mangle]
pub extern "C" fn out() -> *const f64 {
    unsafe { OUT.as_ptr() }
}

#[inline]
fn put3(p: V3) {
    unsafe {
        OUT[0] = p[0];
        OUT[1] = p[1];
        OUT[2] = p[2];
    }
}

/// Reads the scratch buffer in order.
struct Reader<'a> {
    data: &'a [f64],
    at: usize,
}

impl<'a> Reader<'a> {
    fn next(&mut self) -> f64 {
        let v = self.data[self.at];
        self.at += 1;
        v
    }
    fn count(&mut self) -> usize {
        self.next() as usize
    }
    fn take(&mut self, n: usize) -> Vec<f64> {
        let v = self.data[self.at..self.at + n].to_vec();
        self.at += n;
        v
    }
}

// ---------- surfaces kept here ----------

enum Surface {
    Spline(Box<Spline>),
    Grid(Box<Grid>),
}

static mut SURFACES: Vec<Option<Surface>> = Vec::new();
static mut FREE: Vec<usize> = Vec::new();

fn keep(surface: Surface) -> usize {
    unsafe {
        if let Some(k) = FREE.pop() {
            SURFACES[k] = Some(surface);
            k
        } else {
            SURFACES.push(Some(surface));
            SURFACES.len() - 1
        }
    }
}

/// Forgets a surface once JavaScript no longer has it.
#[no_mangle]
pub extern "C" fn drop_surface(handle: usize) {
    unsafe {
        if handle < SURFACES.len() && SURFACES[handle].is_some() {
            SURFACES[handle] = None;
            FREE.push(handle);
        }
    }
}

/// How many surfaces are kept (for tests).
#[no_mangle]
pub extern "C" fn surface_count() -> usize {
    unsafe { SURFACES.len() - FREE.len() }
}

fn spline(handle: usize) -> &'static mut Spline {
    unsafe {
        match SURFACES[handle].as_mut() {
            Some(Surface::Spline(s)) => s,
            _ => panic!("not a spline"),
        }
    }
}

fn grid(handle: usize) -> &'static mut Grid {
    unsafe {
        match SURFACES[handle].as_mut() {
            Some(Surface::Grid(g)) => g,
            _ => panic!("not a grid"),
        }
    }
}

// ---------- B-spline surfaces (fusion_brep.js splineSurface) ----------

struct Spline {
    du: usize,
    dv: usize,
    ku: Vec<f64>,
    kv: Vec<f64>,
    /// Control points by column (u) then row (v): x, y, z, weight, and
    /// whether the point is there at all.
    rows: usize,
    columns: usize,
    points: Vec<f64>,
    // Filled in by spline_setup.
    u0: f64,
    u1: f64,
    v0: f64,
    v1: f64,
    closed_u: bool,
    closed_v: bool,
    /// The coarse grid toUv starts from: u, v, x, y, z.
    start: Vec<f64>,
    start_tree: Option<Nearest>,
    nu: Vec<f64>,
    nv: Vec<f64>,
    left: Vec<f64>,
    right: Vec<f64>,
}

#[inline]
fn knot(knots: &[f64], k: isize) -> f64 {
    if k < 0 || k as usize >= knots.len() {
        f64::NAN
    } else {
        knots[k as usize]
    }
}

/// fusion_brep.js's basis: fills `n` with the basis functions at t and
/// returns the first one's index.
fn basis(knots: &[f64], degree: usize, t: f64, n: &mut [f64], left: &mut [f64], right: &mut [f64]) -> isize {
    let len = knots.len() as isize;
    let d = degree as isize;
    let lo = knot(knots, d);
    let hi = knot(knots, len - d - 1);
    let t = jmin(hi, jmax(lo, t));
    let mut span = d;
    while span < len - d - 2 && t >= knot(knots, span + 1) {
        span += 1;
    }
    n[0] = 1.0;
    for j in 1..=degree {
        let ji = j as isize;
        left[j] = t - knot(knots, span + 1 - ji);
        right[j] = knot(knots, span + ji) - t;
        let mut saved = 0.0;
        for r in 0..j {
            let denominator = right[r + 1] + left[j - r];
            let temp = if truthy(denominator) { n[r] / denominator } else { 0.0 };
            n[r] = saved + right[r + 1] * temp;
            saved = left[j - r] * temp;
        }
        n[j] = saved;
    }
    span - d
}

impl Spline {
    fn eval(&mut self, u: f64, v: f64) -> V3 {
        let first_u = basis(&self.ku, self.du, u, &mut self.nu, &mut self.left, &mut self.right);
        let first_v = basis(&self.kv, self.dv, v, &mut self.nv, &mut self.left, &mut self.right);
        let (mut x, mut y, mut z, mut w) = (0.0, 0.0, 0.0, 0.0);
        for i in 0..=self.du {
            let column = first_u + i as isize;
            if column < 0 || column as usize >= self.columns {
                continue;
            }
            for j in 0..=self.dv {
                let row = first_v + j as isize;
                if row < 0 || row as usize >= self.rows {
                    continue;
                }
                let at = (column as usize * self.rows + row as usize) * 5;
                let c = &self.points[at..at + 5];
                if c[4] == 0.0 {
                    continue;
                }
                let f = self.nu[i] * self.nv[j] * c[3];
                x += c[0] * f;
                y += c[1] * f;
                z += c[2] * f;
                w += f;
            }
        }
        if truthy(w) {
            [x / w, y / w, z / w]
        } else {
            [x, y, z]
        }
    }

    fn to_u(&self, u: f64) -> f64 {
        if self.closed_u {
            ((u - self.u0) / (self.u1 - self.u0)) * TWO_PI
        } else {
            u
        }
    }
    fn to_v(&self, v: f64) -> f64 {
        if self.closed_v {
            ((v - self.v0) / (self.v1 - self.v0)) * TWO_PI
        } else {
            v
        }
    }
    fn from_u(&self, u: f64) -> f64 {
        if !self.closed_u {
            return u;
        }
        let t = (((u / TWO_PI) % 1.0) + 1.0) % 1.0;
        self.u0 + (self.u1 - self.u0) * t
    }
    fn from_v(&self, v: f64) -> f64 {
        if !self.closed_v {
            return v;
        }
        let t = (((v / TWO_PI) % 1.0) + 1.0) % 1.0;
        self.v0 + (self.v1 - self.v0) * t
    }

    fn hu(&self) -> f64 {
        or((self.u1 - self.u0) * 1e-5, 1e-6)
    }
    fn hv(&self) -> f64 {
        or((self.v1 - self.v0) * 1e-5, 1e-6)
    }

    fn derivatives(&mut self, u: f64, v: f64) -> (V3, V3, V3) {
        let (hu, hv) = (self.hu(), self.hv());
        let p = self.eval(u, v);
        let su = if u + hu <= self.u1 {
            scale3(sub3(self.eval(u + hu, v), p), 1.0 / hu)
        } else {
            scale3(sub3(p, self.eval(u - hu, v)), 1.0 / hu)
        };
        let sv = if v + hv <= self.v1 {
            scale3(sub3(self.eval(u, v + hv), p), 1.0 / hv)
        } else {
            scale3(sub3(p, self.eval(u, v - hv)), 1.0 / hv)
        };
        (p, su, sv)
    }

    fn normal(&mut self, u: f64, v: f64) -> V3 {
        let (_, mut su, mut sv) = self.derivatives(u, v);
        let mut n = cross3(su, sv);
        if hypot3(n[0], n[1], n[2]) < 1e-12 {
            let (u0, u1, v0, v1) = (self.u0, self.u1, self.v0, self.v1);
            let du = jmin(u1, jmax(u0, u + (u1 - u0) * (if u < (u0 + u1) / 2.0 { 1e-3 } else { -1e-3 })));
            let dv = jmin(v1, jmax(v0, v + (v1 - v0) * (if v < (v0 + v1) / 2.0 { 1e-3 } else { -1e-3 })));
            let d = self.derivatives(du, dv);
            su = d.1;
            sv = d.2;
            n = cross3(su, sv);
        }
        unit3_hypot(n)
    }

    fn to_uv(&mut self, point: V3) -> (f64, f64) {
        if self.start.is_empty() {
            let steps = 16;
            let mut start = Vec::with_capacity((steps + 1) * (steps + 1) * 5);
            for i in 0..=steps {
                for j in 0..=steps {
                    let u = self.u0 + ((self.u1 - self.u0) * i as f64) / steps as f64;
                    let v = self.v0 + ((self.v1 - self.v0) * j as f64) / steps as f64;
                    let p = self.eval(u, v);
                    start.extend_from_slice(&[u, v, p[0], p[1], p[2]]);
                }
            }
            self.start_tree = Some(Nearest::new(start.chunks_exact(5).map(|g| [g[2], g[3], g[4]]).collect(), Metric::Hypot));
            self.start = start;
        }
        let best = self.start_tree.as_ref().unwrap().find(point);
        let mut u = self.start[best * 5];
        let mut v = self.start[best * 5 + 1];
        let (u0, u1, v0, v1) = (self.u0, self.u1, self.v0, self.v1);
        for _ in 0..16 {
            let (p, su, sv) = self.derivatives(u, v);
            let r = sub3(point, p);
            let a = dot3(su, su);
            let b = dot3(su, sv);
            let c = dot3(sv, sv);
            let det = a * c - b * b;
            if det.abs() < 1e-18 {
                break;
            }
            let ru = dot3(r, su);
            let rv = dot3(r, sv);
            let du = (c * ru - b * rv) / det;
            let dv = (a * rv - b * ru) / det;
            u = jmin(u1, jmax(u0, u + du));
            v = jmin(v1, jmax(v0, v + dv));
            if du.abs() < (u1 - u0) * 1e-9 && dv.abs() < (v1 - v0) * 1e-9 {
                break;
            }
        }
        (self.to_u(u), self.to_v(v))
    }
}

/// A B-spline surface from the scratch buffer: du, dv, the u knots' count
/// and knots, the v knots' count and knots, the number of columns and rows,
/// then each column's points (x, y, z, weight, 1 if there).
#[no_mangle]
pub extern "C" fn spline_new() -> usize {
    spline_from(unsafe { &SCRATCH[..] })
}

/// A B-spline surface from numbers laid out as spline_new takes them.
fn spline_from(data: &[f64]) -> usize {
    let mut r = Reader { data, at: 0 };
    let du = r.count();
    let dv = r.count();
    let nku = r.count();
    let ku = r.take(nku);
    let nkv = r.count();
    let kv = r.take(nkv);
    let columns = r.count();
    let rows = r.count();
    let points = r.take(columns * rows * 5);
    let size = du.max(dv) + 2;
    keep(Surface::Spline(Box::new(Spline {
        du,
        dv,
        ku,
        kv,
        rows,
        columns,
        points,
        u0: 0.0,
        u1: 0.0,
        v0: 0.0,
        v1: 0.0,
        closed_u: false,
        closed_v: false,
        start: Vec::new(),
        start_tree: None,
        nu: vec![0.0; size],
        nv: vec![0.0; size],
        left: vec![0.0; size],
        right: vec![0.0; size],
    })))
}

/// The surface's domain and whether it closes on itself, as splineSurface
/// worked them out.
#[no_mangle]
pub extern "C" fn spline_setup(handle: usize, u0: f64, u1: f64, v0: f64, v1: f64, closed_u: u32, closed_v: u32) {
    let s = spline(handle);
    s.u0 = u0;
    s.u1 = u1;
    s.v0 = v0;
    s.v1 = v1;
    s.closed_u = closed_u != 0;
    s.closed_v = closed_v != 0;
    s.start.clear();
    s.start_tree = None;
}

/// The point at raw parameters (evalSplineSurface).
#[no_mangle]
pub extern "C" fn spline_eval(handle: usize, u: f64, v: f64) {
    put3(spline(handle).eval(u, v));
}

// ---------- surfaces from a grid of points (parasolid_brep.js gridSurface) ----------

const SWEEP: u32 = 0;
const SPIN: u32 = 1;
const BLEND: u32 = 2;
const CM: f64 = 100.0;
const N: usize = 48;

struct Grid {
    kind: u32,
    /// The curve the surface is made from: section, profile (heights and
    /// distances, two numbers a point) or spine, and its running lengths.
    dim: usize,
    points: Vec<f64>,
    lengths: Vec<f64>,
    /// Sweep: the direction. Spin: origin, axis, x, y. Blend: the frames
    /// along the spine (two vectors a point) and the radius.
    extra: Vec<f64>,
    frames: Vec<f64>,
    radius: f64,
    u0: f64,
    u1: f64,
    v0: f64,
    v1: f64,
    u_periodic: bool,
    v_periodic: bool,
    grid_uv: Vec<f64>,
    grid_tree: Option<Nearest>,
    du: f64,
    dv: f64,
}

fn segment_of(lengths: &[f64], s: f64) -> usize {
    let mut lo: isize = 0;
    let mut hi: isize = lengths.len() as isize - 2;
    while lo < hi {
        let mid = (lo + hi + 1) >> 1;
        if lengths[mid as usize] <= s {
            lo = mid;
        } else {
            hi = mid - 1;
        }
    }
    lo.max(0) as usize
}

impl Grid {
    fn polyline_at(&self, s: f64, out: &mut [f64; 3]) -> usize {
        let k = segment_of(&self.lengths, s);
        let span = or(self.lengths[k + 1] - self.lengths[k], 1.0);
        let f = (s - self.lengths[k]) / span;
        let d = self.dim;
        for m in 0..d {
            let x = self.points[k * d + m];
            out[m] = x + (self.points[(k + 1) * d + m] - x) * f;
        }
        k
    }

    fn at(&self, a: f64, b: f64) -> V3 {
        let mut c = [0.0; 3];
        match self.kind {
            SWEEP => {
                self.polyline_at(a, &mut c);
                let along = [self.extra[0], self.extra[1], self.extra[2]];
                add3(c, scale3(along, b))
            }
            SPIN => {
                self.polyline_at(a, &mut c);
                let (h, r) = (c[0], c[1]);
                let e = &self.extra;
                let origin = [e[0], e[1], e[2]];
                let axis = [e[3], e[4], e[5]];
                let x = [e[6], e[7], e[8]];
                let y = [e[9], e[10], e[11]];
                let (cb, sb) = unsafe { (cos(b), sin(b)) };
                add3(origin, add3(scale3(axis, h), add3(scale3(x, r * cb), scale3(y, r * sb))))
            }
            _ => {
                self.polyline_at(a, &mut c);
                let k = segment_of(&self.lengths, a);
                let f = jmin(1.0, jmax(0.0, (a - self.lengths[k]) / or(self.lengths[k + 1] - self.lengths[k], 1.0)));
                let fr = &self.frames;
                let f0 = |m: usize, q: usize| -> V3 {
                    let at = m * 6 + q * 3;
                    [fr[at], fr[at + 1], fr[at + 2]]
                };
                let aa = unit3(add3(scale3(f0(k, 0), 1.0 - f), scale3(f0(k + 1, 0), f)));
                let bb = unit3(add3(scale3(f0(k, 1), 1.0 - f), scale3(f0(k + 1, 1), f)));
                let (cb, sb) = unsafe { (cos(b), sin(b)) };
                add3(c, add3(scale3(aa, self.radius * cb), scale3(bb, self.radius * sb)))
            }
        }
    }

    fn to_u(&self, u: f64) -> f64 {
        if self.u_periodic {
            ((u - self.u0) / (self.u1 - self.u0)) * TWO_PI
        } else {
            u
        }
    }
    fn to_v(&self, v: f64) -> f64 {
        if self.v_periodic {
            ((v - self.v0) / (self.v1 - self.v0)) * TWO_PI
        } else {
            v
        }
    }
    fn from_u(&self, u: f64) -> f64 {
        if self.u_periodic {
            self.u0 + (self.u1 - self.u0) * ((((u / TWO_PI) % 1.0) + 1.0) % 1.0)
        } else {
            u
        }
    }
    fn from_v(&self, v: f64) -> f64 {
        if self.v_periodic {
            self.v0 + (self.v1 - self.v0) * ((((v / TWO_PI) % 1.0) + 1.0) % 1.0)
        } else {
            v
        }
    }

    fn point(&self, u: f64, v: f64) -> V3 {
        scale3(self.at(self.from_u(u), self.from_v(v)), CM)
    }

    fn build(&mut self) {
        let count = (N + 1) * (N + 1);
        let mut grid_uv = Vec::with_capacity(2 * count);
        let mut grid_at = Vec::with_capacity(3 * count);
        for i in 0..=N {
            for j in 0..=N {
                let u = self.to_u(self.u0 + ((self.u1 - self.u0) * i as f64) / N as f64);
                let v = self.to_v(self.v0 + ((self.v1 - self.v0) * j as f64) / N as f64);
                let q = self.point(u, v);
                grid_uv.extend_from_slice(&[u, v]);
                grid_at.extend_from_slice(&q);
            }
        }
        self.grid_uv = grid_uv;
        self.grid_tree = Some(Nearest::new(grid_at.chunks_exact(3).map(|g| [g[0], g[1], g[2]]).collect(), Metric::Squared));
        self.du = or((self.to_u(self.u1) - self.to_u(self.u0)) * 1e-5, 1e-6);
        self.dv = or((self.to_v(self.v1) - self.to_v(self.v0)) * 1e-5, 1e-6);
    }

    fn normal_at(&self, u: f64, v: f64) -> V3 {
        let (du, dv) = (self.du, self.dv);
        unit3(cross3(
            sub3(self.point(u + du, v), self.point(u - du, v)),
            sub3(self.point(u, v + dv), self.point(u, v - dv)),
        ))
    }

    fn to_uv(&self, p: V3) -> (f64, f64) {
        let best = self.grid_tree.as_ref().unwrap().find(p);
        let mut u = self.grid_uv[2 * best];
        let mut v = self.grid_uv[2 * best + 1];
        let (du, dv) = (self.du, self.dv);
        let (tu0, tu1, tv0, tv1) = (self.to_u(self.u0), self.to_u(self.u1), self.to_v(self.v0), self.to_v(self.v1));
        for _ in 0..12 {
            let q = self.point(u, v);
            let pu = scale3(sub3(self.point(u + du, v), self.point(u - du, v)), 1.0 / (2.0 * du));
            let pv = scale3(sub3(self.point(u, v + dv), self.point(u, v - dv)), 1.0 / (2.0 * dv));
            let r = sub3(p, q);
            let a = dot3(pu, pu);
            let b = dot3(pu, pv);
            let c = dot3(pv, pv);
            let det = a * c - b * b;
            if det.abs() < 1e-18 {
                break;
            }
            let x = dot3(r, pu);
            let y = dot3(r, pv);
            let su = (c * x - b * y) / det;
            let sv = (a * y - b * x) / det;
            u += su;
            v += sv;
            if !self.u_periodic {
                u = jmin(jmax(u, tu0 - (tu1 - tu0)), tu1 + (tu1 - tu0));
            }
            if !self.v_periodic {
                v = jmin(jmax(v, tv0 - (tv1 - tv0)), tv1 + (tv1 - tv0));
            }
            if su.abs() < 1e-12 && sv.abs() < 1e-12 {
                break;
            }
        }
        (u, v)
    }
}

/// A surface from a grid of points, from the scratch buffer: its kind
/// (0 sweep, 1 spin, 2 blend), u0, u1, v0, v1, whether u and v wrap, the
/// curve's point size and count, its points, its running lengths, then
/// the sweep direction (3), the spin's origin, axis, x and y (12) or the
/// blend's radius and frames (1 + 6 a point).
#[no_mangle]
pub extern "C" fn grid_new() -> usize {
    let data = unsafe { &SCRATCH[..] };
    let mut r = Reader { data, at: 0 };
    let kind = r.next() as u32;
    let (u0, u1, v0, v1) = (r.next(), r.next(), r.next(), r.next());
    let u_periodic = r.next() != 0.0;
    let v_periodic = r.next() != 0.0;
    let dim = r.count();
    let n = r.count();
    let points = r.take(n * dim);
    let lengths = r.take(n);
    let (extra, frames, radius) = match kind {
        SWEEP => (r.take(3), Vec::new(), 0.0),
        SPIN => (r.take(12), Vec::new(), 0.0),
        BLEND => {
            let radius = r.next();
            (Vec::new(), r.take(n * 6), radius)
        }
        _ => panic!("unknown grid surface"),
    };
    let mut g = Grid {
        kind,
        dim,
        points,
        lengths,
        extra,
        frames,
        radius,
        u0,
        u1,
        v0,
        v1,
        u_periodic,
        v_periodic,
        grid_uv: Vec::new(),
        grid_tree: None,
        du: 0.0,
        dv: 0.0,
    };
    g.build();
    keep(Surface::Grid(Box::new(g)))
}

/// toUv then normalAt, in one call (surface.normal before its sign).
#[no_mangle]
pub extern "C" fn grid_normal(handle: usize, x: f64, y: f64, z: f64) {
    let g = grid(handle);
    let (u, v) = g.to_uv([x, y, z]);
    put3(g.normal_at(u, v));
}

// ---------- measuring in the viewer ----------

/// The shortest distance between two picks in the scratch buffer (see
/// measure.rs for the layout); the gap and the two points go to `out`.
#[no_mangle]
pub extern "C" fn closest_between() {
    unsafe { measure::closest_between(&SCRATCH, &mut OUT) }
}

// ---------- meshing faces (mesh.rs) ----------

static mut POSITIONS: Vec<f64> = Vec::new();
static mut NORMALS: Vec<f64> = Vec::new();

/// Meshes one face from the scratch buffer: whether a surface follows (1)
/// or not (0), the surface (see cad_kernels.js meshFace for the layout),
/// then the loops' count and each loop's point count and points. Returns
/// how many numbers the triangles take (0 for none); `positions` and
/// `normals` point at them.
#[no_mangle]
pub extern "C" fn mesh_face() -> usize {
    let data = unsafe { &SCRATCH[..] };
    let mut r = Reader { data, at: 0 };
    let surface = if r.next() != 0.0 { Some(read_surface(&mut r)) } else { None };
    let count = r.count();
    let mut loops = Vec::with_capacity(count);
    for _ in 0..count {
        let n = r.count();
        let flat = r.take(n * 3);
        loops.push(flat.chunks_exact(3).map(|c| [c[0], c[1], c[2]]).collect::<Vec<V3>>());
    }
    // A face JavaScript would have thrown on traps, which the caller
    // catches as before.
    let piece = match mesh::mesh_face(surface.as_ref(), &loops) {
        Ok(piece) => piece,
        Err(()) => panic!("face can't be meshed"),
    };
    unsafe {
        match piece {
            Some(p) => {
                POSITIONS = p.positions;
                NORMALS = p.normals;
                // An empty mesh is still a mesh (JavaScript took any object).
                POSITIONS.len() + 1
            }
            None => 0,
        }
    }
}

fn read_v3(r: &mut Reader) -> V3 {
    [r.next(), r.next(), r.next()]
}

fn read_surface(r: &mut Reader) -> mesh::Surface {
    use mesh::Shape;
    let kind = r.next() as u32;
    let periodic = [r.next() != 0.0, r.next() != 0.0];
    let step = [r.next(), r.next()];
    let outside = r.next();
    let shape = match kind {
        0 => Shape::Plane { origin: read_v3(r), n: read_v3(r), u: read_v3(r), v: read_v3(r) },
        1 => Shape::Cone { centre: read_v3(r), axis: read_v3(r), a: read_v3(r), b: read_v3(r), radius: r.next(), slope: r.next() },
        2 => Shape::Sphere { centre: read_v3(r), radius: r.next(), a: read_v3(r), b: read_v3(r), pole: read_v3(r) },
        3 => {
            let (centre, n, a, b) = (read_v3(r), read_v3(r), read_v3(r), read_v3(r));
            let (major, minor) = (r.next(), r.next());
            let lemon = r.next() != 0.0;
            let (pole, inward) = (r.next(), r.next() != 0.0);
            Shape::Torus { centre, n, a, b, major, minor, lemon: if lemon { Some((pole, inward)) } else { None } }
        }
        4 => Shape::Spline { handle: r.count(), poles: [r.next(), r.next(), r.next(), r.next(), r.next(), r.next(), r.next(), r.next()] },
        5 => Shape::Grid { handle: r.count(), sign: r.next() },
        _ => panic!("unknown surface"),
    };
    mesh::Surface { shape, periodic, step, outside }
}

#[no_mangle]
pub extern "C" fn positions() -> *const f64 {
    unsafe { POSITIONS.as_ptr() }
}

#[no_mangle]
pub extern "C" fn normals() -> *const f64 {
    unsafe { NORMALS.as_ptr() }
}

// ---------- reading Fusion's exact geometry (brep.rs) ----------

static mut BYTES: Vec<u8> = Vec::new();
static mut SABS: Vec<Option<Box<brep::Sab>>> = Vec::new();
static mut RESULT: Vec<f64> = Vec::new();
static mut FLOATS: Vec<f32> = Vec::new();
static mut WHOLES: Vec<u32> = Vec::new();
static mut TEXT: Vec<u8> = Vec::new();

/// A buffer of `n` bytes for JavaScript to write a file into.
#[no_mangle]
pub extern "C" fn bytes(n: usize) -> *mut u8 {
    unsafe {
        BYTES = vec![0; n];
        BYTES.as_mut_ptr()
    }
}

/// Reads the file in `bytes`: a handle, or -1 when it isn't an ASM binary
/// file.
#[no_mangle]
pub extern "C" fn sab_open() -> i32 {
    unsafe {
        let sab = brep::read(&BYTES);
        BYTES = Vec::new();
        match sab {
            None => -1,
            Some(sab) => {
                SABS.push(Some(Box::new(sab)));
                (SABS.len() - 1) as i32
            }
        }
    }
}

#[no_mangle]
pub extern "C" fn sab_close(handle: usize) {
    unsafe {
        if handle < SABS.len() {
            SABS[handle] = None;
        }
    }
}

/// The history's state numbers, in `result`: how many, or -1 with no
/// history.
#[no_mangle]
pub extern "C" fn sab_states(handle: usize) -> i32 {
    unsafe {
        let Some(sab) = SABS.get(handle).and_then(|s| s.as_ref()) else { return -1 };
        match sab.states() {
            None => -1,
            Some(list) => {
                RESULT = list.to_vec();
                list.len() as i32
            }
        }
    }
}

/// The design's bodies (`state` 0) or the model's at state `number`
/// (`state` 1), laid out as cad_kernels.js's bodies() reads them: 1, or 0
/// where JavaScript would have thrown.
#[no_mangle]
pub extern "C" fn sab_bodies(handle: usize, state: u32, number: f64) -> i32 {
    unsafe {
        let Some(sab) = SABS.get_mut(handle).and_then(|s| s.as_mut()) else { return 0 };
        let Ok(bodies) = sab.bodies(if state != 0 { Some(number) } else { None }) else { return 0 };
        RESULT = vec![bodies.len() as f64];
        FLOATS = Vec::new();
        WHOLES = Vec::new();
        TEXT = Vec::new();
        for body in &bodies {
            let Some(b) = body else {
                RESULT.push(0.0);
                continue;
            };
            RESULT.extend_from_slice(&[
                1.0,
                b.finished,
                b.faces as f64,
                b.triangles.len() as f64,
                b.normals.len() as f64,
                b.face_starts.len() as f64,
                b.edges.len() as f64,
                b.edge_starts.len() as f64,
            ]);
            FLOATS.extend_from_slice(&b.triangles);
            FLOATS.extend_from_slice(&b.normals);
            FLOATS.extend_from_slice(&b.edges);
            WHOLES.extend_from_slice(&b.face_starts);
            WHOLES.extend_from_slice(&b.edge_starts);
            for s in &b.surfaces {
                use brep::Describe as D;
                let nan = f64::NAN;
                let row: [f64; 9] = match *s {
                    D::None => [0.0, nan, nan, nan, nan, nan, nan, nan, nan],
                    D::Plane { point: p, normal: n } => [1.0, p[0], p[1], p[2], n[0], n[1], n[2], nan, nan],
                    D::Cylinder { point: p, axis: a, radius } => [2.0, p[0], p[1], p[2], a[0], a[1], a[2], radius, nan],
                    D::Cone { point: p, axis: a, angle } => [3.0, p[0], p[1], p[2], a[0], a[1], a[2], angle, nan],
                    D::Sphere { point: p, radius } => [4.0, p[0], p[1], p[2], nan, nan, nan, radius, nan],
                    D::Torus { point: p, axis: a, major, minor } => [5.0, p[0], p[1], p[2], a[0], a[1], a[2], major, minor],
                    D::Spline => [6.0, nan, nan, nan, nan, nan, nan, nan, nan],
                };
                RESULT.extend_from_slice(&row);
            }
            for m in &b.materials {
                match m {
                    None => RESULT.push(-1.0),
                    Some(text) => {
                        RESULT.push(TEXT.len() as f64);
                        TEXT.extend_from_slice(text);
                    }
                }
            }
        }
        1
    }
}

#[no_mangle]
pub extern "C" fn result() -> *const f64 {
    unsafe { RESULT.as_ptr() }
}
#[no_mangle]
pub extern "C" fn result_len() -> usize {
    unsafe { RESULT.len() }
}
#[no_mangle]
pub extern "C" fn floats() -> *const f32 {
    unsafe { FLOATS.as_ptr() }
}
#[no_mangle]
pub extern "C" fn wholes() -> *const u32 {
    unsafe { WHOLES.as_ptr() }
}
#[no_mangle]
pub extern "C" fn text() -> *const u8 {
    unsafe { TEXT.as_ptr() }
}
