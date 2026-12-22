//! Fusion's exact geometry: the reading fusion_brep.js and
//! fusion_history.js did, done here so a big design's records live in a
//! few flat arrays instead of millions of small JavaScript ones.
//!
//! The .smbh file is Autodesk ShapeManager's binary format (an ACIS SAB
//! file, "ASM BinaryFile4" or "ASM BinaryFile8"): a list of records, each a
//! run of tagged values ending in 0x11. The records before the history are
//! the design as saved, starting with one "body" per Fusion body; after
//! them comes the modelling kernel's own undo history, one delta state per
//! operation, then the old copies of what each changed.
//!
//! Every step follows the JavaScript it replaces, operation for operation,
//! so the triangles come out the same to the last bit; helices (threads and
//! coils) and extruded curves, which it couldn't read, are the exception. Where JavaScript
//! would have thrown, a function here returns Err, and the caller does
//! what the JavaScript's caller did with the exception.

use crate::mesh::{self, Helix, Shape, Surface};
use crate::{hypot, jmax, jmin, or, truthy, V3};
use std::collections::HashMap;
use std::f64::consts::PI;

#[link(wasm_import_module = "env")]
extern "C" {
    fn cos(x: f64) -> f64;
    fn sin(x: f64) -> f64;
    fn acos(x: f64) -> f64;
    fn atan(x: f64) -> f64;
}

const TWO_PI: f64 = 2.0 * PI;

/// Where JavaScript would have thrown.
pub struct Thrown;
type R<T> = Result<T, Thrown>;

// ---------- vectors (fusion_brep.js's, which measure with Math.hypot) ----------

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
    let l = or(length3(a), 1.0);
    [a[0] / l, a[1] / l, a[2] / l]
}
fn distance3(a: V3, b: V3) -> f64 {
    length3(sub3(a, b))
}
fn across(n: V3) -> V3 {
    let other = if n[0].abs() < 0.9 { [1.0, 0.0, 0.0] } else { [0.0, 1.0, 0.0] };
    unit3(cross3(n, other))
}
/// A value that may be missing (JavaScript's undefined), as a vector one
/// is about to use: missing throws.
fn need(v: Option<V3>) -> R<V3> {
    v.ok_or(Thrown)
}

// ---------- tokens ----------

const P: u8 = 1;
const I: u8 = 2;
const D: u8 = 3;
const S: u8 = 4;
const B: u8 = 5;
const ID: u8 = 6;
const SUB: u8 = 7;
const OPEN: u8 = 8;
const CLOSE: u8 = 9;
const VEC3: u8 = 10;
const VEC2: u8 = 11;

/// One token: its tag and its value. Strings and vectors are kept apart,
/// `n` their index; a logical is 1 or 0.
#[derive(Clone, Copy)]
struct Tok {
    tag: u8,
    n: f64,
}

/// A record's tokens: a run of the file's own, or (where it took in a
/// sub-type written before) a list of them.
enum Toks {
    Run(u32, u32),
    List(Vec<u32>),
}

impl Toks {
    fn len(&self) -> usize {
        match self {
            Toks::Run(a, b) => (b - a) as usize,
            Toks::List(l) => l.len(),
        }
    }
    fn at(&self, k: usize) -> u32 {
        match self {
            Toks::Run(a, _) => a + k as u32,
            Toks::List(l) => l[k],
        }
    }
}

pub struct Sab {
    toks: Vec<Tok>,
    strs: Vec<Vec<u8>>,
    vecs: Vec<V3>,
    recs: Vec<Toks>,
    names: HashMap<Vec<u8>, u32>,
    /// Interned names compared with.
    s_ref: u32,
    s_nubs: u32,
    s_nurbs: u32,
    s_helix_curve: u32,
    s_helix_line: u32,
    s_extruded: u32,
    s_intcurve: u32,
    /// Whether each record (as saved) is a body: 0 unknown, 1 no, 2 yes.
    body: Vec<u8>,
    history: Option<History>,
    /// Spline surfaces made so far, by the token their spline starts at.
    splines: HashMap<u32, Option<SplineSurface>>,
}

#[derive(Clone, Copy)]
pub(crate) struct SplineSurface {
    pub(crate) handle: usize,
    pub(crate) periodic: [bool; 2],
    pub(crate) step: [f64; 2],
    pub(crate) poles: [f64; 8],
    pub(crate) derived: bool,
}

impl Drop for Sab {
    fn drop(&mut self) {
        for s in self.splines.values().flatten() {
            crate::drop_surface(s.handle);
        }
    }
}

fn intern(names: &mut HashMap<Vec<u8>, u32>, strs: &mut Vec<Vec<u8>>, bytes: &[u8]) -> u32 {
    if let Some(&k) = names.get(bytes) {
        return k;
    }
    let k = strs.len() as u32;
    strs.push(bytes.to_vec());
    names.insert(bytes.to_vec(), k);
    k
}

/// readSab: every record, sub-types written again as "ref n" swapped for
/// what they point to. Err for a file that isn't one.
pub fn read(bytes: &[u8]) -> Option<Sab> {
    if bytes.len() < 15 {
        return None;
    }
    let magic = &bytes[..15];
    let wide = if magic == b"ASM BinaryFile8" {
        true
    } else if magic == b"ASM BinaryFile4" {
        false
    } else {
        return None;
    };
    let size = if wide { 8 } else { 4 };
    let mut names = HashMap::new();
    let mut strs = Vec::new();
    let mut toks: Vec<Tok> = Vec::with_capacity(bytes.len() / 6);
    let mut vecs: Vec<V3> = Vec::new();
    let mut runs: Vec<(u32, u32)> = Vec::new();
    let mut at = 15 + 4 * size;
    let mut from = 0u32;
    let len = bytes.len();
    // A read past the end stops the file there (DataView would throw;
    // such a file is cut short anyway).
    let f64_at = |k: usize| -> Option<f64> { bytes.get(k..k + 8).map(|b| f64::from_le_bytes(b.try_into().unwrap())) };
    let whole = |k: usize| -> Option<f64> {
        if wide {
            bytes.get(k..k + 8).map(|b| i64::from_le_bytes(b.try_into().unwrap()) as f64)
        } else {
            bytes.get(k..k + 4).map(|b| i32::from_le_bytes(b.try_into().unwrap()) as f64)
        }
    };
    'file: while at < len {
        let tag = bytes[at];
        at += 1;
        macro_rules! or_stop {
            ($e:expr) => {
                match $e {
                    Some(v) => v,
                    None => break 'file,
                }
            };
        }
        let mut string = |start: usize, n: usize, toks: &mut Vec<Tok>, kind: u8| -> bool {
            match bytes.get(start..start + n) {
                Some(b) => {
                    let k = intern(&mut names, &mut strs, b);
                    toks.push(Tok { tag: kind, n: k as f64 });
                    true
                }
                None => false,
            }
        };
        match tag {
            0x02 => {
                let v = *or_stop!(bytes.get(at));
                toks.push(Tok { tag: I, n: v as f64 });
                at += 1;
            }
            0x03 => {
                let v = or_stop!(bytes.get(at..at + 2)).try_into().unwrap();
                toks.push(Tok { tag: I, n: i16::from_le_bytes(v) as f64 });
                at += 2;
            }
            0x04 | 0x15 => {
                toks.push(Tok { tag: I, n: or_stop!(whole(at)) });
                at += size;
            }
            0x05 => {
                let v = or_stop!(bytes.get(at..at + 4)).try_into().unwrap();
                toks.push(Tok { tag: D, n: f32::from_le_bytes(v) as f64 });
                at += 4;
            }
            0x06 => {
                toks.push(Tok { tag: D, n: or_stop!(f64_at(at)) });
                at += 8;
            }
            0x07 | 0x0d | 0x0e => {
                let n = *or_stop!(bytes.get(at)) as usize;
                let kind = match tag {
                    0x07 => S,
                    0x0d => ID,
                    _ => SUB,
                };
                if !string(at + 1, n, &mut toks, kind) {
                    break 'file;
                }
                at += 1 + n;
            }
            0x08 => {
                let n = u16::from_le_bytes(or_stop!(bytes.get(at..at + 2)).try_into().unwrap()) as usize;
                if !string(at + 2, n, &mut toks, S) {
                    break 'file;
                }
                at += 2 + n;
            }
            0x09 | 0x12 => {
                let n = u32::from_le_bytes(or_stop!(bytes.get(at..at + 4)).try_into().unwrap()) as usize;
                if !string(at + 4, n, &mut toks, S) {
                    break 'file;
                }
                at += 4 + n;
            }
            0x0a => toks.push(Tok { tag: B, n: 1.0 }),
            0x0b => toks.push(Tok { tag: B, n: 0.0 }),
            0x0c => {
                toks.push(Tok { tag: P, n: or_stop!(whole(at)) });
                at += size;
            }
            0x0f => toks.push(Tok { tag: OPEN, n: 0.0 }),
            0x10 => toks.push(Tok { tag: CLOSE, n: 0.0 }),
            0x11 => {
                let to = toks.len() as u32;
                runs.push((from, to));
                from = to;
            }
            0x13 | 0x14 => {
                let x = or_stop!(f64_at(at));
                let y = or_stop!(f64_at(at + 8));
                let z = or_stop!(f64_at(at + 16));
                toks.push(Tok { tag: VEC3, n: vecs.len() as f64 });
                vecs.push([x, y, z]);
                at += 24;
            }
            0x16 => {
                let x = or_stop!(f64_at(at));
                let y = or_stop!(f64_at(at + 8));
                toks.push(Tok { tag: VEC2, n: vecs.len() as f64 });
                vecs.push([x, y, 0.0]);
                at += 16;
            }
            // A tag this doesn't know: stop with what is read.
            _ => break 'file,
        }
    }
    toks.truncate(from as usize);
    let s_ref = intern(&mut names, &mut strs, b"ref");
    let s_nubs = intern(&mut names, &mut strs, b"nubs");
    let s_nurbs = intern(&mut names, &mut strs, b"nurbs");
    let s_helix_curve = intern(&mut names, &mut strs, b"helix_int_cur");
    let s_helix_line = intern(&mut names, &mut strs, b"helix_spl_line");
    let s_extruded = intern(&mut names, &mut strs, b"cyl_spl_sur");
    let s_intcurve = intern(&mut names, &mut strs, b"intcurve");
    let mut sab = Sab {
        toks,
        strs,
        vecs,
        recs: Vec::new(),
        names,
        s_ref,
        s_nubs,
        s_nurbs,
        s_helix_curve,
        s_helix_line,
        s_extruded,
        s_intcurve,
        body: Vec::new(),
        history: None,
        splines: HashMap::new(),
    };
    sab.recs = sab.with_subtypes(&runs);
    sab.body = vec![0; sab.recs.len()];
    sab.history = sab.read_history();
    Some(sab)
}

impl Sab {
    fn is_str(&self, t: Tok, s: u32) -> bool {
        matches!(t.tag, S | ID | SUB) && t.n as u32 == s
    }
    fn is_id(&self, t: Tok, s: u32) -> bool {
        t.tag == ID && t.n as u32 == s
    }
    fn name(&self, s: &[u8]) -> Option<u32> {
        self.names.get(s).copied()
    }

    /// withSubtypes.
    fn with_subtypes(&self, runs: &[(u32, u32)]) -> Vec<Toks> {
        // Every sub-type that isn't itself a reference, nested ones
        // included, in the order they start: its record and where.
        let mut subtypes: Vec<(usize, usize)> = Vec::new();
        for (r, &(a, b)) in runs.iter().enumerate() {
            for k in a..b {
                if self.toks[k as usize].tag != OPEN {
                    continue;
                }
                if k + 1 < b && self.is_id(self.toks[(k + 1) as usize], self.s_ref) {
                    continue;
                }
                subtypes.push((r, (k - a) as usize));
            }
        }
        let mut ends: Vec<Option<usize>> = vec![None; subtypes.len()];
        let mut out = Vec::with_capacity(runs.len());
        for &(a, b) in runs {
            let tokens: Vec<u32> = (a..b).collect();
            if !self.has_ref(&tokens) {
                out.push(Toks::Run(a, b));
                continue;
            }
            let expanded = self.expand(&tokens, 0, runs, &subtypes, &mut ends);
            out.push(Toks::List(expanded));
        }
        out
    }

    fn has_ref(&self, tokens: &[u32]) -> bool {
        (0..tokens.len()).any(|k| self.toks[tokens[k] as usize].tag == OPEN && k + 1 < tokens.len() && self.is_str(self.toks[tokens[k + 1] as usize], self.s_ref))
    }

    fn closing(&self, tokens: &[u32], from: usize) -> usize {
        let mut depth = 0i64;
        for k in from..tokens.len() {
            let tag = self.toks[tokens[k] as usize].tag;
            if tag == OPEN {
                depth += 1;
            } else if tag == CLOSE {
                depth -= 1;
                if depth == 0 {
                    return k;
                }
            }
        }
        tokens.len().wrapping_sub(1)
    }

    fn expand(&self, tokens: &[u32], depth: usize, runs: &[(u32, u32)], subtypes: &[(usize, usize)], ends: &mut Vec<Option<usize>>) -> Vec<u32> {
        if depth > 8 || !self.has_ref(tokens) {
            return tokens.to_vec();
        }
        let mut out = Vec::with_capacity(tokens.len());
        let mut k = 0;
        while k < tokens.len() {
            let t = self.toks[tokens[k] as usize];
            if t.tag == OPEN && k + 1 < tokens.len() && self.is_id(self.toks[tokens[k + 1] as usize], self.s_ref) {
                // subtypes[tokens[k + 2]?.[1]]
                let target = tokens.get(k + 2).map(|&i| self.toks[i as usize]).and_then(|v| {
                    if matches!(v.tag, I | D | P) && v.n >= 0.0 && v.n.fract() == 0.0 && (v.n as usize) < subtypes.len() {
                        Some(v.n as usize)
                    } else {
                        None
                    }
                });
                if let Some(s) = target {
                    let (r, from) = subtypes[s];
                    let (a, b) = runs[r];
                    let own: Vec<u32> = (a..b).collect();
                    if ends[s].is_none() {
                        ends[s] = Some(self.closing(&own, from));
                    }
                    let to = ends[s].unwrap();
                    let slice = &own[from..(to + 1).min(own.len())];
                    let inner = self.expand(slice, depth + 1, runs, subtypes, ends);
                    out.extend_from_slice(&inner);
                }
                k = self.closing(tokens, k);
                k = k.wrapping_add(1);
                continue;
            }
            out.push(tokens[k]);
            k += 1;
        }
        out
    }

    // ---------- the history (fusion_history.js readHistory) ----------

    fn read_history(&self) -> Option<History> {
        let s_stream = self.name(b"history_stream")?;
        let start = (0..self.recs.len()).find(|&r| {
            let t = &self.recs[r];
            (0..t.len()).any(|k| self.is_id(self.toks[t.at(k) as usize], s_stream))
        })?;
        let s_delta = self.name(b"delta_state");
        let mut stop = start + 1;
        while stop < self.recs.len() {
            let t = &self.recs[stop];
            if t.len() > 0 && s_delta.is_some_and(|d| self.is_id(self.toks[t.at(0) as usize], d)) {
                stop += 1;
            } else {
                break;
            }
        }
        let header = stop - start;
        let mut states: Vec<State> = Vec::new();
        for at in start + 1..stop {
            let t = &self.recs[at];
            let number = if t.len() > 1 {
                let v = self.toks[t.at(1) as usize];
                if matches!(v.tag, I | D | P) && v.n.is_finite() {
                    Some(v.n)
                } else {
                    None
                }
            } else {
                None
            };
            let mut bulletins = Vec::new();
            let mut k = 12;
            while k + 2 < t.len() {
                let (a, b, c) = (self.toks[t.at(k) as usize], self.toks[t.at(k + 1) as usize], self.toks[t.at(k + 2) as usize]);
                if a.tag == I && b.tag == P && c.tag == P {
                    bulletins.push((b.n, c.n));
                    k += 2;
                }
                k += 1;
            }
            if let Some(number) = number {
                states.push(State { number, bulletins });
            }
        }
        // Array.prototype.sort is stable.
        states.sort_by(|a, b| a.number.partial_cmp(&b.number).unwrap_or(std::cmp::Ordering::Equal));
        let count = self.recs.len() - header;
        // The first old copy shares its record with the marker that ends
        // the history; anything before its name is dropped.
        let mut start_from = 0;
        if let Some(st) = self.recs.get(start + header) {
            for k in 1..st.len() {
                if self.toks[st.at(k) as usize].tag == ID && self.toks[st.at(k - 1) as usize].tag == ID {
                    start_from = k;
                    break;
                }
            }
        }
        // What modelAt works out the same for every state.
        let mut owner = vec![-1i64; count];
        let mut made: HashMap<i64, f64> = HashMap::new();
        let mut removed: HashMap<i64, f64> = HashMap::new();
        let mut backups: HashMap<i64, Vec<(f64, i64)>> = HashMap::new();
        for state in &states {
            for &(older, newer) in &state.bulletins {
                if older >= 0.0 && newer >= 0.0 {
                    if (older as usize) < count {
                        // An Int32Array keeps the whole number.
                        owner[older as usize] = (newer as i64 as i32) as i64;
                    }
                    backups.entry(newer as i64).or_default().push((state.number, older as i64));
                } else if newer >= 0.0 {
                    made.insert(newer as i64, state.number);
                } else if older >= 0.0 {
                    removed.insert(older as i64, state.number);
                }
            }
        }
        Some(History { start, header, states: states.iter().map(|s| s.number).collect(), count, start_from, owner, made, removed, backups })
    }

    /// The design's bodies (readBrepBodies) or, with a history, the model's
    /// at state `number` (readBrepHistory's `at`).
    pub fn bodies(&mut self, number: Option<f64>) -> R<Vec<Option<Body>>> {
        let (indices, finished): (Vec<usize>, Option<Vec<usize>>) = match number {
            None => {
                let end = (0..self.recs.len()).find(|&r| self.type_of(&Rec::Real(r, 0)).windows(7).any(|w| w == b"History")).unwrap_or(self.recs.len());
                ((0..end).filter(|&r| self.is_body(r)).collect(), None)
            }
            Some(number) => {
                let h = self.history.as_ref().ok_or(Thrown)?;
                let start = h.start;
                let count = h.count;
                let finished: Vec<usize> = (0..start).filter(|&r| self.is_body(r)).collect();
                let mut bodies = Vec::new();
                for k in 0..count {
                    let rec = self.model_rec(number, k);
                    let is_body = match rec {
                        Rec::Gone => false,
                        Rec::Real(r, 0) => self.is_body(r),
                        Rec::Real(..) => self.type_of(&rec) == b"body",
                    };
                    if is_body {
                        bodies.push(k);
                    }
                }
                bodies.sort_by_key(|&k| ((k < start) as i32, k));
                (bodies, Some(finished))
            }
        };
        let view = View { number };
        let mut out = Vec::with_capacity(indices.len());
        for &index in &indices {
            let mut body = self.body_of(&view, index as f64)?;
            if let (Some(b), Some(f)) = (body.as_mut(), finished.as_ref()) {
                b.finished = f.iter().position(|&x| x == index).map(|x| x as f64).unwrap_or(-1.0);
            }
            out.push(body);
        }
        Ok(out)
    }

    pub fn states(&self) -> Option<&[f64]> {
        self.history.as_ref().map(|h| &h.states[..])
    }

    fn is_body(&mut self, r: usize) -> bool {
        if self.body[r] == 0 {
            self.body[r] = if self.type_of(&Rec::Real(r, 0)) == b"body" { 2 } else { 1 };
        }
        self.body[r] == 2
    }

    // ---------- records as a state left them (modelAt) ----------

    /// The model's record for entity `k` (0 <= k < count) at `number`.
    fn model_rec(&self, number: f64, k: usize) -> Rec {
        let h = self.history.as_ref().unwrap();
        if h.owner[k] >= 0 || !h.alive(k as i64, number) {
            return Rec::Gone;
        }
        let content = h.content_of(k as i64, number);
        // recordOf
        if (content as usize) < h.start {
            return Rec::Real(content as usize, 0);
        }
        let r = content as usize + h.header;
        if r >= self.recs.len() {
            return Rec::Gone;
        }
        Rec::Real(r, if content as usize == h.start { h.start_from } else { 0 })
    }

    /// records[x]: None for undefined.
    fn rec(&self, view: &View, x: Option<f64>) -> Option<Rec> {
        let x = x?;
        if !(x >= 0.0) || x.fract() != 0.0 {
            return None;
        }
        let k = x as usize;
        match view.number {
            None => (k < self.recs.len()).then_some(Rec::Real(k, 0)),
            Some(number) => {
                let h = self.history.as_ref().unwrap();
                (k < h.count).then(|| self.model_rec(number, k))
            }
        }
    }

    /// records[x] about to be read from: undefined throws.
    fn need(&self, view: &View, x: Option<f64>) -> R<Rec> {
        self.rec(view, x).ok_or(Thrown)
    }

    /// The record's i-th token (counting from where it starts).
    fn tok(&self, rec: &Rec, k: usize) -> Option<(Tok, u32)> {
        match rec {
            Rec::Gone => {
                if k == 0 {
                    Some((Tok { tag: ID, n: -1.0 }, u32::MAX))
                } else {
                    None
                }
            }
            Rec::Real(r, from) => {
                let t = &self.recs[*r];
                let at = from + k;
                (at < t.len()).then(|| {
                    let i = t.at(at);
                    (self.toks[i as usize], i)
                })
            }
        }
    }

    fn rec_len(&self, rec: &Rec) -> usize {
        match rec {
            Rec::Gone => 1,
            Rec::Real(r, from) => self.recs[*r].len() - from,
        }
    }

    /// A pointer's value as the state left it.
    fn pointer(&self, view: &View, v: f64) -> f64 {
        match view.number {
            None => v,
            Some(number) => {
                let h = self.history.as_ref().unwrap();
                if v < 0.0 || v >= h.count as f64 {
                    return v;
                }
                let e = h.entity_of(v as i64);
                if h.alive(e, number) {
                    e as f64
                } else {
                    -1.0
                }
            }
        }
    }

    /// typeOf: its sub-type names, then its name, as "ellipse-curve".
    fn type_of(&self, rec: &Rec) -> Vec<u8> {
        if let Rec::Gone = rec {
            return b"gone".to_vec();
        }
        let mut out = Vec::new();
        for k in 0..self.rec_len(rec) {
            let (t, _) = self.tok(rec, k).unwrap();
            if t.tag == SUB {
                out.extend_from_slice(&self.strs[t.n as usize]);
                out.push(b'-');
            } else if t.tag == ID {
                out.extend_from_slice(&self.strs[t.n as usize]);
                return out;
            }
        }
        out
    }

    /// values(record, kind), up to its first sub-type: numbers.
    fn values(&self, view: &View, rec: &Rec, kind: u8) -> Vec<f64> {
        let mut out = Vec::new();
        for k in 0..self.rec_len(rec) {
            let (t, _) = self.tok(rec, k).unwrap();
            if t.tag == OPEN {
                break;
            }
            if t.tag == kind {
                out.push(if kind == P { self.pointer(view, t.n) } else { t.n });
            }
        }
        out
    }

    /// values(record, '3').
    fn vectors(&self, rec: &Rec) -> Vec<V3> {
        let mut out = Vec::new();
        for k in 0..self.rec_len(rec) {
            let (t, _) = self.tok(rec, k).unwrap();
            if t.tag == OPEN {
                break;
            }
            if t.tag == VEC3 {
                out.push(self.vecs[t.n as usize]);
            }
        }
        out
    }

    /// values(record, 'b')[0] === true.
    fn first_true(&self, rec: &Rec) -> bool {
        for k in 0..self.rec_len(rec) {
            let (t, _) = self.tok(rec, k).unwrap();
            if t.tag == OPEN {
                break;
            }
            if t.tag == B {
                return t.n == 1.0;
            }
        }
        false
    }

    /// A token's value as Number() makes it, for a reader taking values in
    /// turn (readSpline's next()): Err past the end.
    fn number_at(&self, rec: &Rec, k: usize) -> R<f64> {
        let (t, _) = self.tok(rec, k).ok_or(Thrown)?;
        Ok(match t.tag {
            P | I | D => t.n,
            B => t.n,
            _ => f64::NAN,
        })
    }

    // ---------- curves ----------

    /// readSpline.
    fn read_spline(&self, rec: &Rec, at: usize) -> R<SplineCurve> {
        let (first, _) = self.tok(rec, at).ok_or(Thrown)?;
        let rational = self.is_str(first, self.s_nurbs);
        let mut k = at + 1;
        let mut next = || -> R<f64> {
            let v = self.number_at(rec, k);
            k += 1;
            v
        };
        let degree = next()?;
        next()?;
        let distinct = next()?;
        let mut knots = Vec::new();
        let mut n = 0.0;
        while n < distinct {
            let knot = next()?;
            let mut times = next()?;
            if n == 0.0 || n == distinct - 1.0 {
                times += 1.0;
            }
            let mut m = 0.0;
            while m < times {
                knots.push(knot);
                m += 1.0;
            }
            n += 1.0;
        }
        let count = knots.len() as f64 - degree - 1.0;
        let mut points = Vec::new();
        let mut weights = Vec::new();
        let mut n = 0.0;
        while n < count {
            points.push([next()?, next()?, next()?]);
            weights.push(if rational { next()? } else { 1.0 });
            n += 1.0;
        }
        Ok(SplineCurve { degree, knots, points, weights })
    }

    /// curveOf: None for a line (or anything else it doesn't read).
    fn curve_of(&self, rec: &Rec) -> R<Option<Curve>> {
        let ty = self.type_of(rec);
        if ty == b"ellipse-curve" {
            let v = self.vectors(rec);
            let centre = need(v.first().copied())?;
            let normal = need(v.get(1).copied())?;
            let major = need(v.get(2).copied())?;
            let ratio = self.values(&View { number: None }, rec, D).first().copied().unwrap_or(1.0);
            let minor = scale3(cross3(unit3(normal), major), ratio);
            return Ok(Some(Curve::Ellipse { centre, major, minor }));
        }
        if ty == b"intcurve-curve" {
            if let Some(helix) = self.read_helix(rec, self.s_helix_curve) {
                return Ok(Some(Curve::Helix(helix.curve)));
            }
            let at = (0..self.rec_len(rec)).find(|&k| {
                let (t, _) = self.tok(rec, k).unwrap();
                t.tag == ID && (t.n as u32 == self.s_nubs || t.n as u32 == self.s_nurbs)
            });
            let Some(at) = at else { return Ok(None) };
            return Ok(Some(Curve::Spline(self.read_spline(rec, at)?)));
        }
        Ok(None)
    }

    /// A record whose definition is the helix sub-type `name`: a curve
    /// ("helix_int_cur") or the surface a straight line makes carried along
    /// one ("helix_spl_line"). Both are written as their ranges, then the
    /// helix's centre, major and minor radius vectors, pitch vector, taper
    /// and axis; the surface then has its line's direction, in radii away
    /// from the axis, in radii round it and in centimetres along it.
    fn read_helix(&self, rec: &Rec, name: u32) -> Option<HelixDefinition> {
        let len = self.rec_len(rec);
        let start = (0..len).find(|&k| self.tok(rec, k).unwrap().0.tag == OPEN)?;
        if !self.is_id(self.tok(rec, start + 1)?.0, name) {
            return None;
        }
        let mut vectors: Vec<V3> = Vec::new();
        let mut range = Vec::new();
        let mut taper = 0.0;
        for k in start + 1..len {
            let (t, _) = self.tok(rec, k).unwrap();
            match t.tag {
                OPEN | CLOSE => break,
                VEC3 => vectors.push(self.vecs[t.n as usize]),
                D if vectors.is_empty() => range.push(t.n),
                D if vectors.len() == 4 => taper = t.n,
                _ => {}
            }
        }
        let &[centre, major, minor, pitch, raw_axis, ..] = &vectors[..] else { return None };
        let axis = unit3(raw_axis);
        // Round, and rising along its axis: anything else isn't known here.
        let (a, b) = (length3(major), length3(minor));
        let rise = dot3(pitch, axis);
        if !(a > 1e-9 && (a - b).abs() < a * 1e-6 && dot3(major, minor).abs() < a * a * 1e-6) {
            return None;
        }
        if !(rise.abs() > 1e-9 && length3(sub3(pitch, scale3(axis, rise))) < rise.abs() * 1e-6) {
            return None;
        }
        Some(HelixDefinition { curve: Helix { centre, major, minor, pitch, axis, taper }, line: vectors.get(5).copied(), range })
    }

    // ---------- surfaces ----------

    /// The surface a straight line makes carried along a helix (a thread's
    /// flank), where the line runs straight out from or along the axis.
    fn helix_surface(&self, rec: &Rec) -> Option<Face> {
        let HelixDefinition { curve: helix, line, range } = self.read_helix(rec, self.s_helix_line)?;
        let [out, round, along] = line?;
        if round.abs() > 1e-6 || !(out.abs() > 1e-9 || along.abs() > 1e-9) {
            return None;
        }
        let middle = match range[..] {
            [from, to, ..] => (from + to) / 2.0,
            _ => 0.0,
        };
        Some(Face {
            surface: Surface {
                shape: Shape::Helix { helix, out, along, middle },
                periodic: [false, false],
                step: [angle_step(length3(helix.major)), f64::INFINITY],
                outside: 0.0,
            },
            describe: Describe::Spline,
            cone: None,
            derived: true,
        })
    }

    /// readSplineSurface: the numbers kernels.spline() was given.
    fn read_spline_surface(&self, rec: &Rec, at: usize) -> R<Vec<f64>> {
        let (first, _) = self.tok(rec, at).ok_or(Thrown)?;
        let rational = self.is_str(first, self.s_nurbs);
        let mut k = at + 1;
        let mut next = || -> R<f64> {
            let v = self.number_at(rec, k);
            k += 1;
            v
        };
        let du = next()?;
        let dv = next()?;
        for _ in 0..4 {
            next()?;
        }
        let nu = next()?;
        let nv = next()?;
        let mut knots_of = |count: f64| -> R<Vec<f64>> {
            let mut knots = Vec::new();
            let mut n = 0.0;
            while n < count {
                let knot = next()?;
                let mut times = next()?;
                if n == 0.0 || n == count - 1.0 {
                    times += 1.0;
                }
                let mut m = 0.0;
                while m < times {
                    knots.push(knot);
                    m += 1.0;
                }
                n += 1.0;
            }
            Ok(knots)
        };
        let ku = knots_of(nu)?;
        let kv = knots_of(nv)?;
        let cu = ku.len() as f64 - du - 1.0;
        let cv = kv.len() as f64 - dv - 1.0;
        // Array.from({ length: cu }): ToLength.
        let columns = if cu.is_nan() || cu <= 0.0 { 0 } else { cu.min(1e9).floor() as usize };
        let mut grid: Vec<Vec<[f64; 4]>> = vec![Vec::new(); columns];
        let mut j = 0.0;
        while j < cv {
            let mut i = 0.0;
            while i < cu {
                let p = [next()?, next()?, next()?];
                let w = if rational { next()? } else { 1.0 };
                // points[i][j] = { p, w }: row j of column i, set in order.
                let column = &mut grid[i as usize];
                let jj = j as usize;
                if column.len() <= jj {
                    column.resize(jj + 1, [f64::NAN; 4]);
                }
                column[jj] = [p[0], p[1], p[2], w];
                i += 1.0;
            }
            j += 1.0;
        }
        // kernels.spline's numbers.
        let rows = grid.iter().map(|c| c.len()).max().unwrap_or(0);
        let mut numbers = vec![du, dv, ku.len() as f64];
        numbers.extend_from_slice(&ku);
        numbers.push(kv.len() as f64);
        numbers.extend_from_slice(&kv);
        numbers.push(columns as f64);
        numbers.push(rows as f64);
        for column in &grid {
            for j in 0..rows {
                match column.get(j) {
                    Some(c) => numbers.extend_from_slice(&[c[0], c[1], c[2], c[3], 1.0]),
                    None => numbers.extend_from_slice(&[0.0; 5]),
                }
            }
        }
        Ok(numbers)
    }

    /// splineSurfaceFor: the first "nubs"/"nurbs" surface written directly
    /// inside the record's definition, made once per file.
    fn spline_surface_for(&mut self, rec: &Rec) -> R<Option<SplineSurface>> {
        let len = self.rec_len(rec);
        let Some(start) = (0..len).find(|&k| self.tok(rec, k).unwrap().0.tag == OPEN) else { return Ok(None) };
        let mut depth = 0i64;
        for k in start..len {
            let (t, key) = self.tok(rec, k).unwrap();
            if t.tag == OPEN {
                depth += 1;
            } else if t.tag == CLOSE {
                depth -= 1;
            } else if depth == 1 && t.tag == ID && (t.n as u32 == self.s_nubs || t.n as u32 == self.s_nurbs) && self.tok(rec, k + 4).is_some_and(|(x, _)| x.tag == I) {
                if !self.splines.contains_key(&key) {
                    let made = match self.read_spline_surface(rec, k) {
                        Ok(numbers) => Some(spline_surface(&numbers)),
                        Err(_) => None,
                    };
                    self.splines.insert(key, made);
                }
                return Ok(self.splines[&key]);
            }
        }
        // Not written out as a spline, but an extruded curve makes one.
        let Some((name, key)) = self.tok(rec, start + 1) else { return Ok(None) };
        if !self.is_id(name, self.s_extruded) {
            return Ok(None);
        }
        if !self.splines.contains_key(&key) {
            let made = self.read_extruded(rec, start).map(|numbers| SplineSurface { derived: true, ..spline_surface(&numbers) });
            self.splines.insert(key, made);
        }
        Ok(self.splines[&key])
    }

    /// The surface a B-spline curve makes extruded along a direction
    /// ("cyl_spl_sur"), as the B-spline surface it is: the curve's own
    /// spline in u, straight in v. It is written as the curve, its range,
    /// the direction, a point, then the surface's ranges in u and v.
    fn read_extruded(&self, rec: &Rec, start: usize) -> Option<Vec<f64>> {
        let mut depth = 0i64;
        let mut curve = None;
        let mut spline = None;
        let mut direction = None;
        let mut range = Vec::new();
        for k in start..self.rec_len(rec) {
            let (t, _) = self.tok(rec, k).unwrap();
            match t.tag {
                OPEN => depth += 1,
                CLOSE => {
                    depth -= 1;
                    if depth == 0 {
                        break;
                    }
                }
                ID if depth == 1 && curve.is_none() && k > start + 1 => curve = Some(t.n as u32),
                ID if depth == 2 && spline.is_none() && (t.n as u32 == self.s_nubs || t.n as u32 == self.s_nurbs) => spline = Some(k),
                VEC3 if depth == 1 && direction.is_none() => direction = Some(self.vecs[t.n as usize]),
                D if depth == 1 && direction.is_some() => range.push(t.n),
                _ => {}
            }
        }
        if curve != Some(self.s_intcurve) {
            return None;
        }
        let &[_, _, from, to, ..] = &range[..] else { return None };
        let direction = direction?;
        if !(to > from) {
            return None;
        }
        let s = self.read_spline(rec, spline?).ok()?;
        let mut numbers = vec![s.degree, 1.0, s.knots.len() as f64];
        numbers.extend_from_slice(&s.knots);
        numbers.extend_from_slice(&[4.0, from, from, to, to, s.points.len() as f64, 2.0]);
        for (&p, &w) in s.points.iter().zip(&s.weights) {
            for v in [from, to] {
                let q = add3(p, scale3(direction, v));
                numbers.extend_from_slice(&[q[0], q[1], q[2], w, 1.0]);
            }
        }
        Some(numbers)
    }

    /// surfaceOf.
    fn surface_of(&mut self, view: &View, rec: &Rec) -> R<Option<Face>> {
        let ty = self.type_of(rec);
        let vectors = self.vectors(rec);
        let numbers = self.values(view, rec, D);
        let v = |k: usize| vectors.get(k).copied();
        let d = |k: usize| numbers.get(k).copied();
        match &ty[..] {
            b"plane-surface" => plane_surface(v(0), v(1), v(2)).map(Some),
            b"cone-surface" => cone_surface(v(0), v(1), v(2), d(1).unwrap_or(0.0), d(2).unwrap_or(1.0)).map(Some),
            b"sphere-surface" => sphere_surface(v(0), d(0).map(f64::abs).unwrap_or(f64::NAN), v(1), v(2)).map(Some),
            b"torus-surface" => torus_surface(v(0), v(1), v(2), d(0).unwrap_or(f64::NAN), d(1).unwrap_or(f64::NAN), None).map(Some),
            b"spline-surface" => {
                if let Some(helix) = self.helix_surface(rec) {
                    return Ok(Some(helix));
                }
                Ok(self.spline_surface_for(rec)?.map(Face::spline))
            }
            _ => Ok(None),
        }
    }

    // ---------- faces ----------

    /// edgePoints.
    fn edge_points(&self, view: &View, edge: &Rec) -> R<Vec<V3>> {
        let ptrs = self.values(view, edge, P);
        let ds = self.values(view, edge, D);
        let start_param = ds.first().copied().unwrap_or(0.0);
        let end_param = ds.get(1).copied().unwrap_or(0.0);
        let reversed = self.first_true(edge);
        let position = |vertex: Option<f64>| -> R<Option<V3>> {
            let v = self.need(view, vertex)?;
            let point = self.rec(view, self.values(view, &v, P).get(3).copied());
            Ok(match point {
                None => None,
                Some(p) => self.vectors(&p).first().copied(),
            })
        };
        let start = position(ptrs.get(2).copied())?;
        let end = position(ptrs.get(3).copied())?;
        let (Some(start), Some(end)) = (start, end) else { return Ok(Vec::new()) };
        let curve = match ptrs.get(5) {
            Some(&c) if c >= 0.0 => self.curve_of(&self.need(view, Some(c))?)?,
            _ => None,
        };
        let Some(curve) = curve else { return Ok(vec![start, end]) };
        let size = jmax(distance3(start, end), 1e-3);
        let mut from = start_param;
        let mut to = end_param;
        let fits = |a: f64, b: f64| -> R<bool> {
            Ok(distance3(curve.at(a)?, start) < size * 0.05 + 1e-4 && distance3(curve.at(b)?, end) < size * 0.05 + 1e-4)
        };
        let straight = fits(from, to)?;
        if !straight && fits(-start_param, -end_param)? {
            from = -start_param;
            to = -end_param;
        } else if reversed && !straight && fits(end_param, start_param)? {
            from = end_param;
            to = start_param;
        }
        if from == to && distance3(start, end) < 1e-9 {
            to = from + TWO_PI;
        }
        let pieces = curve.pieces(from, to);
        let mut out = vec![start];
        let mut n = 1.0;
        while n < pieces {
            out.push(curve.at(from + ((to - from) * n) / pieces)?);
            n += 1.0;
        }
        out.push(end);
        Ok(out)
    }

    /// faceLoops.
    fn face_loops(&self, view: &View, face: &Rec, edges: &mut EdgeCache) -> R<Vec<Vec<V3>>> {
        let mut loops = Vec::new();
        let mut lp = self.values(view, face, P).get(3).copied();
        let mut guard = 0;
        while lp.is_some_and(|x| x >= 0.0) && {
            guard += 1;
            guard - 1 < 10000
        } {
            let loop_rec = self.need(view, lp)?;
            let first = self.values(view, &loop_rec, P).get(3).copied();
            let mut ring: Vec<V3> = Vec::new();
            let mut coedge = first;
            let mut steps = 0;
            while coedge.is_some_and(|x| x >= 0.0) && {
                steps += 1;
                steps - 1 < 100000
            } {
                let co = self.need(view, coedge)?;
                let cp = self.values(view, &co, P);
                let edge_index = cp.get(5).copied();
                let key = edge_index.map(|x| (x + 0.0).to_bits());
                let cached = key.and_then(|k| edges.index.get(&k).copied());
                let at = match cached {
                    Some(at) => at,
                    None => {
                        let edge = self.need(view, edge_index)?;
                        let points = self.edge_points(view, &edge)?;
                        edges.list.push(points);
                        let at = edges.list.len() - 1;
                        edges.index.insert(key.unwrap(), at);
                        at
                    }
                };
                let points = &edges.list[at];
                let backwards = self.first_true(&co);
                let mut push = |p: V3| {
                    if ring.is_empty() || distance3(*ring.last().unwrap(), p) > 1e-7 {
                        ring.push(p);
                    }
                };
                if backwards {
                    for &p in points.iter().rev() {
                        push(p);
                    }
                } else {
                    for &p in points.iter() {
                        push(p);
                    }
                }
                coedge = cp.get(2).copied();
                if coedge == first {
                    break;
                }
            }
            if ring.len() > 1 && distance3(ring[0], *ring.last().unwrap()) < 1e-7 {
                ring.pop();
            }
            if ring.len() >= 2 {
                loops.push(ring);
            }
            lp = self.values(view, &loop_rec, P).get(2).copied();
        }
        Ok(loops)
    }

    /// tessellateFace: the face's triangles and what it lies on.
    fn tessellate_face(&mut self, view: &View, face: &Rec, edges: &mut EdgeCache) -> R<Option<(mesh::Piece, Describe)>> {
        let fp = self.values(view, face, P);
        let surface_rec = self.rec(view, fp.get(6).copied());
        let loops = self.face_loops(view, face, edges)?;
        if loops.is_empty() {
            return Ok(None);
        }
        let flat: Vec<V3> = loops.iter().flatten().copied().collect();
        let mut face = match surface_rec {
            Some(rec) => self.surface_of(view, &rec)?,
            None => None,
        };
        // One the boundary doesn't lie on (to 0.01 mm) was misread.
        if face.as_ref().is_some_and(|f| f.derived && !flat.iter().all(|&p| f.surface.holds(p, 1e-3))) {
            face = None;
        }
        if face.is_none() {
            face = sphere_through(&flat)?;
        }
        if let Some(f) = face.as_mut() {
            f.fit(&flat);
        }
        let piece = mesh::mesh_face(face.as_ref().map(|f| &f.surface), &loops).map_err(|_| Thrown)?;
        Ok(piece.map(|p| (p, face.as_ref().map(|f| f.describe()).unwrap_or(Describe::None))))
    }

    // ---------- bodies ----------

    /// bodyFaces.
    fn body_faces(&self, view: &View, index: f64) -> R<Vec<f64>> {
        let mut faces = Vec::new();
        let body = self.need(view, Some(index))?;
        let mut lump = self.values(view, &body, P).get(2).copied();
        let mut guard = 0u64;
        fn more(g: &mut u64, limit: u64) -> bool {
            *g += 1;
            *g - 1 < limit
        }
        while lump.is_some_and(|x| x >= 0.0) && more(&mut guard, 100000) {
            let lump_rec = self.need(view, lump)?;
            let mut shell = self.values(view, &lump_rec, P).get(3).copied();
            while shell.is_some_and(|x| x >= 0.0) && more(&mut guard, 100000) {
                let shell_rec = self.need(view, shell)?;
                let mut face = self.values(view, &shell_rec, P).get(4).copied();
                while face.is_some_and(|x| x >= 0.0) && more(&mut guard, 1000000) {
                    faces.push(face.unwrap());
                    let face_rec = self.need(view, face)?;
                    face = self.values(view, &face_rec, P).get(2).copied();
                }
                shell = self.values(view, &shell_rec, P).get(2).copied();
            }
            lump = self.values(view, &lump_rec, P).get(2).copied();
        }
        Ok(faces)
    }

    /// bodyTransform.
    fn body_transform(&self, view: &View, index: f64) -> R<Option<Move>> {
        let body = self.need(view, Some(index))?;
        let at = self.values(view, &body, P).get(4).copied();
        let Some(at) = at else { return Ok(None) };
        if at < 0.0 {
            return Ok(None);
        }
        let rec = self.need(view, Some(at))?;
        if self.type_of(&rec) != b"transform" {
            return Ok(None);
        }
        let v = self.vectors(&rec);
        let (x, y, z, t) = (v.first().copied(), v.get(1).copied(), v.get(2).copied(), v.get(3).copied());
        let scale = self.values(view, &rec, D).first().copied().unwrap_or(1.0);
        // [x, y, z].every(row => row.every(...)): a missing row throws
        // when it is reached.
        let mut identity = true;
        for (i, row) in [x, y, z].iter().enumerate() {
            let row = need(*row)?;
            if !row.iter().enumerate().all(|(j, &value)| (value - if i == j { 1.0 } else { 0.0 }).abs() < 1e-12) {
                identity = false;
                break;
            }
        }
        if identity {
            identity = need(t)?.iter().all(|&value| value.abs() < 1e-12) && (scale - 1.0).abs() < 1e-12;
        }
        if identity {
            return Ok(None);
        }
        Ok(Some(Move { x, y, z, t, scale }))
    }

    /// materialOf.
    fn material_of(&self, view: &View, index: f64) -> Option<Vec<u8>> {
        let face = self.rec(view, Some(index))?;
        let mut at = self.values(view, &face, P).first().copied();
        let mut n = 0;
        while at.is_some_and(|x| x >= 0.0) && n < 32 {
            let Some(record) = self.rec(view, at) else { break };
            let ty = self.type_of(&record);
            if !ty.ends_with(b"attrib") {
                return None;
            }
            let strings: Vec<&[u8]> = (0..self.rec_len(&record))
                .filter_map(|k| {
                    let (t, _) = self.tok(&record, k).unwrap();
                    (t.tag == S).then(|| &self.strs[t.n as usize][..])
                })
                .collect();
            if strings.first() == Some(&&b"NEUTRON_Material_attrib_def"[..]) {
                let id = strings.get(1).copied().unwrap_or(b"");
                if id.len() == 36 && id.iter().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(c) || *c == b'-') {
                    return Some(id.to_vec());
                }
            }
            at = self.values(view, &record, P).get(1).copied();
            n += 1;
        }
        None
    }

    /// One entry of bodiesOf.
    fn body_of(&mut self, view: &View, index: f64) -> R<Option<Body>> {
        let faces = self.body_faces(view, index)?;
        if faces.is_empty() {
            return Ok(None);
        }
        let mv = self.body_transform(view, index)?;
        let mut edges = EdgeCache { index: HashMap::new(), list: Vec::new() };
        let mut positions: Vec<f64> = Vec::new();
        let mut normals: Vec<f64> = Vec::new();
        let mut face_starts = Vec::with_capacity(faces.len());
        let mut surfaces = Vec::with_capacity(faces.len());
        for &face in &faces {
            let piece = match self.need(view, Some(face)) {
                Ok(rec) => self.tessellate_face(view, &rec, &mut edges).unwrap_or(None),
                Err(_) => None,
            };
            face_starts.push((positions.len() / 9) as u32);
            match piece {
                Some((p, describe)) => {
                    surfaces.push(describe);
                    positions.extend_from_slice(&p.positions);
                    normals.extend_from_slice(&p.normals);
                }
                None => surfaces.push(Describe::None),
            }
        }
        let mut edge_points = Vec::new();
        let mut edge_starts = Vec::new();
        for points in &edges.list {
            if points.len() < 2 {
                continue;
            }
            edge_starts.push((edge_points.len() / 6) as u32);
            for k in 0..points.len() - 1 {
                edge_points.extend_from_slice(&points[k]);
                edge_points.extend_from_slice(&points[k + 1]);
            }
        }
        let place = |array: &[f64], normal: bool| -> R<Vec<f32>> {
            let Some(m) = &mv else { return Ok(array.iter().map(|&x| x as f32).collect()) };
            let origin = if normal { Some(m.at([0.0, 0.0, 0.0])?) } else { None };
            let mut out = Vec::with_capacity(array.len());
            // Points and normals come three numbers at a time.
            for c in array.chunks_exact(3) {
                let mut p = m.at([c[0], c[1], c[2]])?;
                if let Some(o) = origin {
                    p = unit3(sub3(p, o));
                }
                out.extend(p.iter().map(|&x| x as f32));
            }
            Ok(out)
        };
        // What each face lies on, placed as the body is.
        let mut placed = Vec::with_capacity(surfaces.len());
        for s in surfaces {
            placed.push(match (&mv, s) {
                (Some(m), s) if !matches!(s, Describe::None) => s.moved(m)?,
                (_, s) => s,
            });
        }
        let triangles = place(&positions, false)?;
        let normals = place(&normals, true)?;
        let edges_out = place(&edge_points, false)?;
        let materials = faces.iter().map(|&f| self.material_of(view, f)).collect();
        Ok(Some(Body {
            surfaces: placed,
            triangles,
            normals,
            face_starts,
            edges: edges_out,
            edge_starts,
            faces: faces.len(),
            materials,
            finished: f64::NAN,
        }))
    }
}

struct State {
    number: f64,
    bulletins: Vec<(f64, f64)>,
}

struct History {
    start: usize,
    header: usize,
    states: Vec<f64>,
    count: usize,
    start_from: usize,
    owner: Vec<i64>,
    made: HashMap<i64, f64>,
    removed: HashMap<i64, f64>,
    backups: HashMap<i64, Vec<(f64, i64)>>,
}

impl History {
    fn entity_of(&self, k: i64) -> i64 {
        let mut e = k;
        let mut guard = 0;
        while guard < 64 && e >= 0 && (e as usize) < self.owner.len() && self.owner[e as usize] >= 0 {
            e = self.owner[e as usize];
            guard += 1;
        }
        e
    }
    fn alive(&self, e: i64, number: f64) -> bool {
        if let Some(&born) = self.made.get(&e) {
            if born > number {
                return false;
            }
        }
        if let Some(&gone) = self.removed.get(&e) {
            if gone <= number {
                return false;
            }
        }
        true
    }
    fn content_of(&self, e: i64, number: f64) -> i64 {
        if let Some(list) = self.backups.get(&e) {
            for &(at, copy) in list {
                if at > number {
                    return copy;
                }
            }
        }
        e
    }
}

/// Which records are read: the design as saved (number None), or the
/// model as a state left it.
struct View {
    number: Option<f64>,
}

#[derive(Clone, Copy)]
enum Rec {
    Gone,
    /// A record and where in it this one starts.
    Real(usize, usize),
}

struct EdgeCache {
    index: HashMap<u64, usize>,
    list: Vec<Vec<V3>>,
}

struct SplineCurve {
    degree: f64,
    knots: Vec<f64>,
    points: Vec<V3>,
    weights: Vec<f64>,
}

enum Curve {
    Ellipse { centre: V3, major: V3, minor: V3 },
    Spline(SplineCurve),
    Helix(Helix),
}

/// A helix as a record defines it: the curve, the line carried along it
/// (for a surface) and the ranges written first.
struct HelixDefinition {
    curve: Helix,
    line: Option<V3>,
    range: Vec<f64>,
}

impl Curve {
    /// How many straight pieces to draw the curve in between two parameters.
    fn pieces(&self, from: f64, to: f64) -> f64 {
        match self {
            Curve::Ellipse { .. } => jmin(96.0, jmax(2.0, ((to - from).abs() / (PI / 36.0)).ceil())),
            // Usually 24, but a curve can wind round a thread many times.
            Curve::Spline(s) => jmin(20000.0, jmax(24.0, (s.turning(from, to) / (PI / 24.0)).ceil())),
            Curve::Helix(h) => jmin(20000.0, jmax(2.0, ((to - from).abs() / angle_step(length3(h.major))).ceil())),
        }
    }
    fn at(&self, t: f64) -> R<V3> {
        match self {
            Curve::Ellipse { centre, major, minor } => Ok(unsafe { add3(*centre, add3(scale3(*major, cos(t)), scale3(*minor, sin(t)))) }),
            Curve::Spline(s) => eval_spline(s, t),
            Curve::Helix(h) => Ok(h.at(t)),
        }
    }
}

impl SplineCurve {
    /// How far the curve turns between two parameters, by the angles its
    /// control points turn through: never less than the curve itself does.
    fn turning(&self, from: f64, to: f64) -> f64 {
        let (lo, hi) = (jmin(from, to), jmax(from, to));
        let reach = self.degree as usize + 1;
        let mut turned = 0.0;
        let mut last: Option<V3> = None;
        let mut before: Option<V3> = None;
        for (i, &p) in self.points.iter().enumerate() {
            let (Some(&starts), Some(&ends)) = (self.knots.get(i), self.knots.get(i + reach)) else { break };
            if starts >= hi || ends <= lo {
                continue;
            }
            if let Some(q) = last {
                let step = sub3(p, q);
                // Points on top of one another have no direction.
                if length3(step) < 1e-6 {
                    continue;
                }
                let way = unit3(step);
                if let Some(b) = before {
                    turned += unsafe { acos(jmax(-1.0, jmin(1.0, dot3(b, way)))) };
                }
                before = Some(way);
            }
            last = Some(p);
        }
        turned
    }
}

/// evalSpline.
fn eval_spline(s: &SplineCurve, t: f64) -> R<V3> {
    let degree = s.degree;
    let knots = &s.knots;
    let knot = |i: f64| -> f64 {
        if i >= 0.0 && i.fract() == 0.0 && (i as usize) < knots.len() {
            knots[i as usize]
        } else {
            f64::NAN
        }
    };
    let lo = knot(degree);
    let hi = knot(knots.len() as f64 - degree - 1.0);
    let t = jmin(hi, jmax(lo, t));
    let mut span = degree;
    while span < knots.len() as f64 - degree - 2.0 && t >= knot(span + 1.0) {
        span += 1.0;
    }
    let mut d: Vec<[f64; 4]> = Vec::new();
    let mut j = 0.0;
    while j <= degree {
        let i = span - degree + j;
        if !(i >= 0.0) || i.fract() != 0.0 || i as usize >= s.points.len() {
            return Err(Thrown);
        }
        let p = s.points[i as usize];
        let w = s.weights.get(i as usize).copied().unwrap_or(f64::NAN);
        d.push([p[0] * w, p[1] * w, p[2] * w, w]);
        j += 1.0;
    }
    let mut r = 1.0;
    while r <= degree {
        let mut j = degree;
        while j >= r {
            let i = span - degree + j;
            let denominator = knot(i + degree - r + 1.0) - knot(i);
            let alpha = if truthy(denominator) { (t - knot(i)) / denominator } else { 0.0 };
            let (ju, jl) = (j as usize, j as usize - 1);
            for c in 0..4 {
                d[ju][c] = (1.0 - alpha) * d[jl][c] + alpha * d[ju][c];
            }
            j -= 1.0;
        }
        r += 1.0;
    }
    let last = d.get(degree as usize).ok_or(Thrown)?;
    let [x, y, z, w] = *last;
    Ok([x / w, y / w, z / w])
}

// ---------- surfaces as the mesher takes them ----------

/// How far apart grid lines go round an arc of this radius (angleStep).
pub(crate) fn angle_step(radius: f64) -> f64 {
    let r = radius.abs();
    if !(r > 0.004) {
        return PI / 24.0;
    }
    jmin(PI / 24.0, jmax(PI / 96.0, 2.0 * unsafe { acos(1.0 - 0.004 / r) }))
}

/// What a face lies on, as the viewer is told (describe()).
#[derive(Clone, Copy)]
pub enum Describe {
    None,
    Plane { point: V3, normal: V3 },
    Cylinder { point: V3, axis: V3, radius: f64 },
    Cone { point: V3, axis: V3, angle: f64 },
    Sphere { point: V3, radius: f64 },
    Torus { point: V3, axis: V3, major: f64, minor: f64 },
    Spline,
}

impl Describe {
    fn moved(self, m: &Move) -> R<Describe> {
        let origin = m.at([0.0, 0.0, 0.0])?;
        let dir = |v: V3| -> R<V3> { Ok(unit3(sub3(m.at(v)?, origin))) };
        Ok(match self {
            Describe::Plane { point, normal } => Describe::Plane { point: m.at(point)?, normal: dir(normal)? },
            Describe::Cylinder { point, axis, radius } => Describe::Cylinder { point: m.at(point)?, axis: dir(axis)?, radius },
            Describe::Cone { point, axis, angle } => Describe::Cone { point: m.at(point)?, axis: dir(axis)?, angle },
            Describe::Sphere { point, radius } => Describe::Sphere { point: m.at(point)?, radius },
            Describe::Torus { point, axis, major, minor } => Describe::Torus { point: m.at(point)?, axis: dir(axis)?, major, minor },
            other => other,
        })
    }
}

/// A body's transform: a point times the 3x3, scaled, plus the
/// translation. Rows may be missing, which throws when used.
struct Move {
    x: Option<V3>,
    y: Option<V3>,
    z: Option<V3>,
    t: Option<V3>,
    scale: f64,
}

impl Move {
    fn at(&self, p: V3) -> R<V3> {
        let (x, y, z) = (need(self.x)?, need(self.y)?, need(self.z)?);
        let q = [0, 1, 2].map(|j| p[0] * x[j] + p[1] * y[j] + p[2] * z[j]);
        Ok(add3(scale3(q, self.scale), need(self.t)?))
    }
}

/// A face's surface: what the mesher takes, what the viewer is told, and
/// for a cone what it needs to fit itself to the face's boundary.
pub(crate) struct Face {
    pub(crate) surface: Surface,
    describe: Describe,
    cone: Option<V3>,
    /// Worked out here from a definition, so only trusted where the face's
    /// boundary lies on it.
    derived: bool,
}

impl Face {
    /// A B-spline surface's face.
    pub(crate) fn spline(s: SplineSurface) -> Face {
        Face {
            surface: Surface { shape: Shape::Spline { handle: s.handle, poles: s.poles }, periodic: s.periodic, step: s.step, outside: 0.0 },
            describe: Describe::Spline,
            cone: None,
            derived: s.derived,
        }
    }

    /// A surface of any other kind (a grid surface's), told nothing.
    pub(crate) fn other(surface: Surface) -> Face {
        Face { surface, describe: Describe::None, cone: None, derived: false }
    }

    fn describe(&self) -> Describe {
        match (&self.surface.shape, self.describe) {
            (Shape::Cone { centre, axis, radius, slope, .. }, _) => {
                if slope.abs() < 1e-9 {
                    Describe::Cylinder { point: *centre, axis: *axis, radius: radius.abs() }
                } else {
                    Describe::Cone { point: add3(*centre, scale3(*axis, -radius / slope)), axis: *axis, angle: unsafe { atan(slope.abs()) } * 180.0 / PI }
                }
            }
            (_, d) => d,
        }
    }

    /// coneSurface's fit: r = radius + slope * h by least squares over the
    /// boundary; spec() then takes the new radius.
    pub(crate) fn fit(&mut self, points: &[V3]) {
        if self.cone.is_none() {
            return;
        }
        if let Shape::Cone { centre, axis, radius, slope, .. } = &mut self.surface.shape {
            let (mut sh, mut sr, mut shh, mut shr) = (0.0, 0.0, 0.0, 0.0);
            for &p in points {
                let q = sub3(p, *centre);
                let h = dot3(q, *axis);
                let r = length3(sub3(q, scale3(*axis, h)));
                sh += h;
                sr += r;
                shh += h * h;
                shr += h * r;
            }
            let n = points.len() as f64;
            let spread = n * shh - sh * sh;
            // Points all at one height (one circle, round a drilled hole's
            // tip) don't say how the cone widens, only how wide it is there.
            let level = spread.abs() <= (n * sr.abs() / n * 1e-4).powi(2);
            if n > 2.0 && spread.abs() > 1e-12 && !level {
                *slope = (n * shr - sh * sr) / spread;
                *radius = (sr - *slope * sh) / n;
            } else if truthy(n) {
                *radius = (sr - *slope * sh) / n;
            }
            self.surface.step[0] = angle_step(jmax(radius.abs(), 1e-6));
        }
    }
}

/// planeSurface.
pub(crate) fn plane_surface(origin: Option<V3>, raw_normal: Option<V3>, raw_u: Option<V3>) -> R<Face> {
    let raw_u = match raw_u {
        Some(u) => u,
        None => across(unit3(need(raw_normal)?)),
    };
    let n = unit3(need(raw_normal)?);
    let u = unit3(raw_u);
    let v = cross3(n, u);
    let origin = need(origin)?;
    Ok(Face {
        surface: Surface { shape: Shape::Plane { origin, n, u, v }, periodic: [false, false], step: [f64::INFINITY, f64::INFINITY], outside: 0.0 },
        describe: Describe::Plane { point: origin, normal: n },
        cone: None,
        derived: false,
    })
}

/// coneSurface.
pub(crate) fn cone_surface(centre: Option<V3>, raw_axis: Option<V3>, major: Option<V3>, sine: f64, cosine: f64) -> R<Face> {
    let axis = unit3(need(raw_axis)?);
    let major = need(major)?;
    let a = unit3(major);
    let b = cross3(axis, a);
    let radius = length3(major);
    let slope = if truthy(cosine) { sine / cosine } else { 0.0 };
    let centre = need(centre)?;
    Ok(Face {
        surface: Surface {
            shape: Shape::Cone { centre, axis, a, b, radius, slope },
            periodic: [true, false],
            step: [angle_step(jmax(radius.abs(), 1e-6)), f64::INFINITY],
            outside: 0.0,
        },
        describe: Describe::None,
        cone: Some(centre),
        derived: false,
    })
}

/// sphereSurface.
pub(crate) fn sphere_surface(centre: Option<V3>, radius: f64, raw_a: Option<V3>, raw_pole: Option<V3>) -> R<Face> {
    let pole = unit3(need(raw_pole)?);
    let raw_a = need(raw_a)?;
    let a = unit3(sub3(raw_a, scale3(pole, dot3(raw_a, pole))));
    let b = cross3(pole, a);
    let step = angle_step(radius);
    let centre = need(centre)?;
    Ok(Face {
        surface: Surface { shape: Shape::Sphere { centre, radius, a, b, pole }, periodic: [true, false], step: [step, step], outside: 0.0 },
        describe: Describe::Sphere { point: centre, radius },
        cone: None,
        derived: false,
    })
}

/// The angle round its tube at which a lemon or apple torus (one whose tube
/// crosses the axis, as a revolved arc's does) meets the axis: a pole a face
/// can end at.
pub(crate) fn lemon_pole(major: f64, minor: f64) -> Option<f64> {
    (major.abs() < minor.abs()).then(|| unsafe { acos(-major / minor.abs()) })
}

/// torusSurface.
pub(crate) fn torus_surface(centre: Option<V3>, raw_normal: Option<V3>, raw_a: Option<V3>, major: f64, minor: f64, lemon: Option<f64>) -> R<Face> {
    let n = unit3(need(raw_normal)?);
    let a = match raw_a {
        Some(raw_a) => unit3(sub3(raw_a, scale3(n, dot3(raw_a, n)))),
        None => across(n),
    };
    let b = cross3(n, a);
    let centre = need(centre)?;
    Ok(Face {
        surface: Surface {
            shape: Shape::Torus { centre, n, a, b, major, minor, lemon },
            periodic: [true, true],
            step: [angle_step(major.abs() + minor.abs()), jmin(PI / 12.0, angle_step(minor))],
            outside: 0.0,
        },
        describe: Describe::Torus { point: centre, axis: n, major, minor: minor.abs() },
        cone: None,
        derived: false,
    })
}

/// sphereThrough: the sphere through a vertex blend's boundary, when one
/// fits to within 1% of its radius.
fn sphere_through(points: &[V3]) -> R<Option<Face>> {
    let Some(fit) = mesh::fit_sphere(points) else { return Ok(None) };
    if fit.worst > fit.radius * 0.01 || fit.radius > fit.span * 20.0 {
        return Ok(None);
    }
    let out = unit3(sub3(fit.c, fit.centre));
    let pole = across(out);
    sphere_surface(Some(fit.centre), fit.radius, Some(out), Some(pole)).map(Some)
}

/// splineSurface, from the numbers kernels.spline() took.
pub(crate) fn spline_surface(numbers: &[f64]) -> SplineSurface {
    let handle = crate::spline_from(numbers);
    let du = numbers[0];
    let dv = numbers[1];
    let nku = numbers[2] as usize;
    let ku = &numbers[3..3 + nku];
    let nkv = numbers[3 + nku] as usize;
    let kv = &numbers[4 + nku..4 + nku + nkv];
    let index = |k: &[f64], i: f64| -> f64 {
        if i >= 0.0 && i.fract() == 0.0 && (i as usize) < k.len() {
            k[i as usize]
        } else {
            f64::NAN
        }
    };
    let u0 = index(ku, du);
    let u1 = index(ku, ku.len() as f64 - du - 1.0);
    let v0 = index(kv, dv);
    let v1 = index(kv, kv.len() as f64 - dv - 1.0);
    let raw = |u: f64, v: f64| crate::spline(handle).eval(u, v);
    let size = {
        let mut lo = [f64::INFINITY; 3];
        let mut hi = [f64::NEG_INFINITY; 3];
        for i in 0..=4 {
            for j in 0..=4 {
                let p = raw(u0 + ((u1 - u0) * i as f64) / 4.0, v0 + ((v1 - v0) * j as f64) / 4.0);
                for k in 0..3 {
                    lo[k] = jmin(lo[k], p[k]);
                    hi[k] = jmax(hi[k], p[k]);
                }
            }
        }
        jmax(1e-9, distance3(lo, hi))
    };
    let same = |a: V3, b: V3| distance3(a, b) < size * 1e-6;
    let samples = [0.0, 0.13, 0.37, 0.5, 0.71, 1.0];
    let closed_u = samples.iter().all(|&t| same(raw(u0, v0 + (v1 - v0) * t), raw(u1, v0 + (v1 - v0) * t)));
    let closed_v = samples.iter().all(|&t| same(raw(u0 + (u1 - u0) * t, v0), raw(u0 + (u1 - u0) * t, v1)));
    let pinched = |point: &dyn Fn(f64) -> V3| {
        let first = point(0.0);
        samples.iter().all(|&t| same(point(t), first))
    };
    let pole_v = if closed_u {
        [pinched(&|t| raw(u0 + (u1 - u0) * t, v0)), pinched(&|t| raw(u0 + (u1 - u0) * t, v1))]
    } else {
        [false, false]
    };
    let pole_u = if closed_v {
        [pinched(&|t| raw(u0, v0 + (v1 - v0) * t)), pinched(&|t| raw(u1, v0 + (v1 - v0) * t))]
    } else {
        [false, false]
    };
    let to_u = |u: f64| if closed_u { ((u - u0) / (u1 - u0)) * TWO_PI } else { u };
    let to_v = |v: f64| if closed_v { ((v - v0) / (v1 - v0)) * TWO_PI } else { v };
    crate::spline_setup(handle, u0, u1, v0, v1, closed_u as u32, closed_v as u32);
    // How far the surface bends along each parameter, by its control
    // points: a thread's flank or a spring's wire goes round many times.
    let points = &numbers[6 + nku + nkv..];
    let (columns, rows) = (numbers[4 + nku + nkv] as usize, numbers[5 + nku + nkv] as usize);
    let control = |i: usize, j: usize| -> V3 {
        let at = (i * rows + j) * 5;
        [points[at], points[at + 1], points[at + 2]]
    };
    let bend_u = (0..rows).map(|j| crate::turning((0..columns).map(move |i| control(i, j)))).fold(0.0, f64::max);
    let bend_v = (0..columns).map(|i| crate::turning((0..rows).map(move |j| control(i, j)))).fold(0.0, f64::max);
    let cells = |bend: f64, closed: bool| crate::pieces_for(bend, if closed { 48.0 } else { 16.0 });
    let (cells_u, cells_v) = (cells(bend_u, closed_u), cells(bend_v, closed_v));
    // Cells are all one size, so a rounded corner between flat sides needs
    // them smaller than its bend shared out along the whole surface would.
    let finer = |axis: usize, cells: f64| -> f64 {
        let s = crate::spline(handle);
        let ends = [[u0, u1], [v0, v1]];
        let mut at = |t: f64, side: f64| {
            let along = ends[axis][0] + (ends[axis][1] - ends[axis][0]) * t;
            let other = ends[1 - axis][0] + (ends[1 - axis][1] - ends[1 - axis][0]) * side;
            if axis == 0 { s.eval(along, other) } else { s.eval(other, along) }
        };
        let mut n = cells;
        while n < cells * 4.0 && n < 1024.0 {
            let mut coarse = false;
            for side in [0.0, 0.5, 1.0] {
                let mut a = at(0.0, side);
                let mut k = 1.0;
                while k <= n && !coarse {
                    let b = at(k / n, side);
                    let off = length3(sub3(at((k - 0.5) / n, side), scale3(add3(a, b), 0.5)));
                    // More than 0.04 mm off, and a turn of over 7.5 degrees.
                    coarse = off > 0.004 && off > distance3(a, b) * crate::TURN / 8.0;
                    a = b;
                    k += 1.0;
                }
            }
            if !coarse {
                break;
            }
            n *= 2.0;
        }
        n
    };
    let search = |cells: f64| if cells > 48.0 { cells as usize } else { 16 };
    crate::spline_steps(handle, [search(cells_u), search(cells_v)]);
    let (cells_u, cells_v) = (finer(0, cells_u), finer(1, cells_v));
    let flag = |b: bool| if b { 1.0 } else { 0.0 };
    SplineSurface {
        handle,
        periodic: [closed_u, closed_v],
        step: [if closed_u { TWO_PI } else { u1 - u0 } / cells_u, if closed_v { TWO_PI } else { v1 - v0 } / cells_v],
        poles: [flag(pole_v[0]), to_v(v0), flag(pole_v[1]), to_v(v1), flag(pole_u[0]), to_u(u0), flag(pole_u[1]), to_u(u1)],
        derived: false,
    }
}

/// One body as bodiesOf gives it.
pub struct Body {
    pub surfaces: Vec<Describe>,
    pub triangles: Vec<f32>,
    pub normals: Vec<f32>,
    pub face_starts: Vec<u32>,
    pub edges: Vec<f32>,
    pub edge_starts: Vec<u32>,
    pub faces: usize,
    pub materials: Vec<Option<Vec<u8>>>,
    /// Which of the finished model's bodies it is (-1 for none; NaN when
    /// reading the design as saved).
    pub finished: f64,
}
