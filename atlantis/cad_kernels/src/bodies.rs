//! Bodies for the viewer from triangles: what freecad_format.js's bodyFrom
//! (meshes OpenCascade made, face by face, for FreeCAD, SolidWorks and STEP
//! files) and model_format.js's meshBody (a bare triangle soup, from an STL,
//! 3MF, OBJ or glTF) did. Each gives unindexed triangles with normals, where
//! each face's triangles start, and the edges as line segments chained into
//! one run a curve. As with the rest of the crate, every step follows the
//! JavaScript it replaced, so the results are the same to the last bit.

use std::collections::HashMap;
use std::hash::Hash;

#[link(wasm_import_module = "env")]
extern "C" {
    fn cos(x: f64) -> f64;
}

/// Math.round.
fn round(x: f64) -> f64 {
    if !x.is_finite() {
        return x;
    }
    let r = x.floor();
    if x - r >= 0.5 {
        r + 1.0
    } else {
        r
    }
}

/// A number as a key, equal where JavaScript's string of it is: 0 and -0
/// alike, every NaN alike.
fn key_of(x: f64) -> u64 {
    if x == 0.0 {
        0
    } else if x.is_nan() {
        f64::NAN.to_bits()
    } else {
        x.to_bits()
    }
}

/// ToInt32, as an Int32Array stores a number.
fn to_int32(x: f64) -> i32 {
    if !x.is_finite() {
        return 0;
    }
    let t = x.trunc();
    let m = t.rem_euclid(4294967296.0);
    (if m >= 2147483648.0 { m - 4294967296.0 } else { m }) as i32
}

// ---------- chaining segments into runs ----------

/// One segment: its two corners (vertex numbers) and their keys.
struct Piece<K> {
    a: usize,
    b: usize,
    ka: K,
    kb: K,
}

/// chains: joins segments that share end points into runs, each oriented
/// end to end; open runs from their ends first, then the loops.
fn chains<K: Eq + Hash + Copy>(pieces: &[Piece<K>]) -> Vec<Vec<(usize, usize)>> {
    let mut order: Vec<K> = Vec::new();
    let mut at: HashMap<K, Vec<usize>> = HashMap::new();
    for (k, piece) in pieces.iter().enumerate() {
        for key in [piece.ka, piece.kb] {
            at.entry(key)
                .or_insert_with(|| {
                    order.push(key);
                    Vec::new()
                })
                .push(k);
        }
    }
    let mut used = vec![false; pieces.len()];
    let mut out = Vec::new();
    let run = |piece: usize, from: K, used: &mut Vec<bool>| {
        let mut chain = Vec::new();
        let mut key = from;
        let mut current = Some(piece);
        while let Some(c) = current {
            if used[c] {
                break;
            }
            used[c] = true;
            let p = &pieces[c];
            let forward = p.ka == key;
            chain.push(if forward { (p.a, p.b) } else { (p.b, p.a) });
            key = if forward { p.kb } else { p.ka };
            current = match at.get(&key) {
                Some(next) if next.len() == 2 => next.iter().copied().find(|&q| !used[q]),
                _ => None,
            };
        }
        chain
    };
    for key in &order {
        let list = &at[key];
        if list.len() == 2 {
            continue;
        }
        for &piece in list {
            if !used[piece] {
                let chain = run(piece, *key, &mut used);
                out.push(chain);
            }
        }
    }
    for k in 0..pieces.len() {
        if !used[k] {
            let chain = run(k, pieces[k].ka, &mut used);
            out.push(chain);
        }
    }
    out
}

/// Keys kept in the order they first came, as a JavaScript Map keeps them.
struct Ordered<K, V> {
    order: Vec<K>,
    map: HashMap<K, V>,
}

impl<K: Eq + Hash + Clone, V> Ordered<K, V> {
    fn new() -> Self {
        Ordered { order: Vec::new(), map: HashMap::new() }
    }
    fn entry(&mut self, key: K, make: impl FnOnce() -> V) -> &mut V {
        if !self.map.contains_key(&key) {
            self.order.push(key.clone());
            self.map.insert(key.clone(), make());
        }
        self.map.get_mut(&key).unwrap()
    }
    fn values(&self) -> impl Iterator<Item = &V> {
        self.order.iter().map(|k| &self.map[k])
    }
}

/// A body's numbers: triangles, normals (None where a mesh had none),
/// face starts, edges (None where not worked out) and where each edge
/// starts, and for meshBody the triangles' order.
pub struct Body {
    pub triangles: Vec<f32>,
    pub normals: Option<Vec<f32>>,
    pub face_starts: Vec<f64>,
    pub edges: Option<Vec<f32>>,
    pub edge_starts: Vec<f64>,
    pub order: Vec<u32>,
}

fn edges_from(groups: impl Iterator<Item = Vec<Piece<impl Eq + Hash + Copy>>>, point: impl Fn(usize) -> [f32; 3]) -> (Vec<f32>, Vec<f64>) {
    let mut edges: Vec<f32> = Vec::new();
    let mut starts = Vec::new();
    for group in groups {
        for chain in chains(&group) {
            starts.push((edges.len() / 6) as f64);
            for (a, b) in chain {
                edges.extend_from_slice(&point(a));
                edges.extend_from_slice(&point(b));
            }
        }
    }
    (edges, starts)
}

// ---------- bodyFrom: meshes OpenCascade made ----------

/// One mesh as occt-import-js gives it: positions, normals, the triangles'
/// corners, and each B-rep face's first and last triangle.
pub struct Mesh {
    pub position: Vec<f32>,
    pub normal: Option<Vec<f32>>,
    pub index: Vec<f64>,
    pub faces: Vec<(f64, f64)>,
}

const IDENTITY: [f64; 12] = [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0];

/// applyAll: a 3x4 matrix (rotation rows with the translation last) on
/// every point.
fn apply_all(m: Option<&[f64; 12]>, values: &mut [f32]) {
    let Some(m) = m else { return };
    if m.iter().zip(IDENTITY).all(|(v, i)| (v - i).abs() < 1e-12) {
        return;
    }
    let mut k = 0;
    while k + 2 < values.len() {
        let (x, y, z) = (values[k] as f64, values[k + 1] as f64, values[k + 2] as f64);
        values[k] = (m[0] * x + m[1] * y + m[2] * z + m[3]) as f32;
        values[k + 1] = (m[4] * x + m[5] * y + m[6] * z + m[7]) as f32;
        values[k + 2] = (m[8] * x + m[9] * y + m[10] * z + m[11]) as f32;
        k += 3;
    }
}

/// rotateAll: the same without the translation.
fn rotate_all(m: Option<&[f64; 12]>, values: &mut [f32]) {
    let Some(m) = m else { return };
    if m.iter().zip(IDENTITY).all(|(v, i)| (v - i).abs() < 1e-12) {
        return;
    }
    let r = [m[0], m[1], m[2], 0.0, m[4], m[5], m[6], 0.0, m[8], m[9], m[10], 0.0];
    apply_all(Some(&r), values);
}

fn at32(values: &[f32], k: f64) -> f32 {
    if k >= 0.0 && k.fract() == 0.0 && (k as usize) < values.len() {
        values[k as usize]
    } else {
        f32::NAN
    }
}

/// bodyFrom: a face's outline is the triangle sides used once within it,
/// matched by position (a seam, used twice, drops out); outline pieces are
/// grouped by the faces on either side and chained.
pub fn body_from(meshes: &[Mesh], matrix: Option<&[f64; 12]>, with_edges: bool) -> Body {
    let mut triangle_count = 0.0;
    for mesh in meshes {
        triangle_count += mesh.index.len() as f64 / 3.0;
    }
    let total = triangle_count as usize;
    let mut triangles = vec![0f32; total * 9];
    let mut normals = vec![0f32; total * 9];
    let mut face_starts: Vec<f64> = Vec::new();
    let mut t: usize = 0;
    for mesh in meshes {
        let whole = [(0.0, mesh.index.len() as f64 / 3.0 - 1.0)];
        let faces: &[(f64, f64)] = if mesh.faces.is_empty() { &whole } else { &mesh.faces };
        for &(first, last) in faces {
            face_starts.push(t as f64);
            let mut tri = first;
            while tri <= last {
                for c in 0..3 {
                    let at = tri * 3.0 + c as f64;
                    let v = if at >= 0.0 && at.fract() == 0.0 && (at as usize) < mesh.index.len() { mesh.index[at as usize] } else { f64::NAN };
                    for i in 0..3 {
                        let slot = t * 9 + c * 3 + i;
                        if slot < triangles.len() {
                            triangles[slot] = at32(&mesh.position, v * 3.0 + i as f64);
                            if let Some(n) = &mesh.normal {
                                normals[slot] = at32(n, v * 3.0 + i as f64);
                            }
                        }
                    }
                }
                tri += 1.0;
                t += 1;
            }
        }
    }
    apply_all(matrix, &mut triangles);
    rotate_all(matrix, &mut normals);
    let all_normals = meshes.iter().all(|m| m.normal.is_some());
    if !with_edges {
        return Body { triangles, normals: if all_normals { Some(normals) } else { None }, face_starts, edges: None, edge_starts: Vec::new(), order: Vec::new() };
    }

    let mut min = f64::INFINITY;
    let mut max = f64::NEG_INFINITY;
    for &value in &triangles {
        let value = value as f64;
        if value < min {
            min = value;
        }
        if value > max {
            max = value;
        }
    }
    let step = crate::jmax(max - min, 1e-9) * 1e-6;
    let value = |k: usize| triangles.get(k).map(|&x| x as f64).unwrap_or(f64::NAN);
    let key = |v: usize| -> [u64; 3] { [key_of(round(value(v * 3) / step)), key_of(round(value(v * 3 + 1) / step)), key_of(round(value(v * 3 + 2) / step))] };

    // Each face's outline pieces, and which faces meet along each piece.
    struct Use {
        count: u32,
        a: usize,
        b: usize,
        ka: [u64; 3],
        kb: [u64; 3],
    }
    let mut pieces: Ordered<([u64; 3], [u64; 3]), (Use, Vec<usize>)> = Ordered::new();
    for f in 0..face_starts.len() {
        let from = face_starts[f] as usize;
        let to = if f + 1 < face_starts.len() { face_starts[f + 1] as usize } else { total };
        let mut uses: Ordered<([u64; 3], [u64; 3]), Use> = Ordered::new();
        for tri in from..to {
            for c in 0..3 {
                let a = tri * 3 + c;
                let b = tri * 3 + (c + 1) % 3;
                let ka = key(a);
                let kb = key(b);
                if ka == kb {
                    continue;
                }
                let pair = if ka < kb { (ka, kb) } else { (kb, ka) };
                let use_ = uses.entry(pair, || Use { count: 0, a, b, ka, kb });
                use_.count += 1;
            }
        }
        for pair in &uses.order {
            let use_ = &uses.map[pair];
            if use_.count != 1 {
                continue;
            }
            let entry = pieces.entry(*pair, || (Use { count: 1, a: use_.a, b: use_.b, ka: use_.ka, kb: use_.kb }, Vec::new()));
            if !entry.1.contains(&f) {
                entry.1.push(f);
            }
        }
    }
    let mut groups: Ordered<Vec<usize>, Vec<Piece<[u64; 3]>>> = Ordered::new();
    for (piece, faces) in pieces.values() {
        let mut faces = faces.clone();
        faces.sort_unstable();
        groups.entry(faces, Vec::new).push(Piece { a: piece.a, b: piece.b, ka: piece.ka, kb: piece.kb });
    }
    let order = std::mem::take(&mut groups.order);
    let mut map = std::mem::take(&mut groups.map);
    let point = |v: usize| [value(v * 3) as f32, value(v * 3 + 1) as f32, value(v * 3 + 2) as f32];
    let (edges, edge_starts) = edges_from(order.iter().map(|k| map.remove(k).unwrap()), point);
    Body { triangles, normals: if all_normals { Some(normals) } else { None }, face_starts, edges: Some(edges), edge_starts, order: Vec::new() }
}

// ---------- meshBody: a bare triangle soup ----------

// Past this many triangles the regions and edges take too long to work
// out, so the mesh is drawn as one face with no edges.
const DETAIL_LIMIT: usize = 400000;

/// meshBody: flat regions (neighbouring triangles in one plane) as its
/// faces, and sides where neighbours meet at a sharp angle, or where the
/// mesh is open, as its edges.
pub fn mesh_body(raw: &[f32]) -> Body {
    let count = raw.len() / 9;
    let (sharp_limit, flat_limit) = unsafe { (cos((30.0 * std::f64::consts::PI) / 180.0), cos((0.5 * std::f64::consts::PI) / 180.0)) };
    let mut normals = vec![0f32; count * 3];
    for t in 0..count {
        let p = |k: usize| raw[t * 9 + k] as f64;
        let (ux, uy, uz) = (p(3) - p(0), p(4) - p(1), p(5) - p(2));
        let (vx, vy, vz) = (p(6) - p(0), p(7) - p(1), p(8) - p(2));
        let (nx, ny, nz) = (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx);
        let length = crate::or(crate::hypot3(nx, ny, nz), 1.0);
        normals[t * 3] = (nx / length) as f32;
        normals[t * 3 + 1] = (ny / length) as f32;
        normals[t * 3 + 2] = (nz / length) as f32;
    }
    let flat_normals = |order: &[u32]| {
        let mut out = vec![0f32; order.len() * 9];
        for (k, &t) in order.iter().enumerate() {
            let t = t as usize;
            for c in 0..3 {
                out[k * 9 + c * 3..k * 9 + c * 3 + 3].copy_from_slice(&normals[t * 3..t * 3 + 3]);
            }
        }
        out
    };
    if count > DETAIL_LIMIT {
        let order: Vec<u32> = (0..count as u32).collect();
        let normals = flat_normals(&order);
        return Body { triangles: raw.to_vec(), normals: Some(normals), face_starts: vec![0.0], edges: None, edge_starts: Vec::new(), order };
    }

    // Corners matched by position, to a millionth of the mesh's size, in a
    // hash table of whole numbers, and each side's triangles.
    let mut min = f64::INFINITY;
    let mut max = f64::NEG_INFINITY;
    for &value in raw {
        let value = value as f64;
        if value < min {
            min = value;
        }
        if value > max {
            max = value;
        }
    }
    let step = crate::jmax(max - min, 1e-9) * 1e-6;
    let total = count * 3;
    let q: Vec<i32> = (0..total * 3).map(|k| to_int32(round((raw[k] as f64 - min) / step))).collect();
    let mut size: usize = 1;
    while size < total * 2 {
        size <<= 1;
    }
    let mask = (size as i32).wrapping_sub(1);
    let mut table = vec![-1i32; size];
    let mut first: Vec<usize> = Vec::new();
    let mut keys = vec![0usize; total];
    for v in 0..total {
        let (x, y, z) = (q[v * 3], q[v * 3 + 1], q[v * 3 + 2]);
        let mut slot = (x.wrapping_mul(73856093) ^ y.wrapping_mul(19349663) ^ z.wrapping_mul(83492791)) & mask;
        loop {
            let id = table[slot as usize];
            if id < 0 {
                table[slot as usize] = first.len() as i32;
                keys[v] = first.len();
                first.push(v);
                break;
            }
            let w = first[id as usize];
            if q[w * 3] == x && q[w * 3 + 1] == y && q[w * 3 + 2] == z {
                keys[v] = id as usize;
                break;
            }
            slot = (slot + 1) & mask;
        }
    }
    let corners = first.len() as u64;
    struct Side {
        triangles: Vec<usize>,
        a: usize,
        b: usize,
        ka: usize,
        kb: usize,
    }
    let mut sides: Ordered<u64, Side> = Ordered::new();
    for t in 0..count {
        for c in 0..3 {
            let a = keys[t * 3 + c];
            let b = keys[t * 3 + (c + 1) % 3];
            if a == b {
                continue;
            }
            let key = if a < b { a as u64 * corners + b as u64 } else { b as u64 * corners + a as u64 };
            sides.entry(key, || Side { triangles: Vec::new(), a: t * 3 + c, b: t * 3 + (c + 1) % 3, ka: a, kb: b }).triangles.push(t);
        }
    }
    let dot = |s: usize, t: usize| normals[s * 3] as f64 * normals[t * 3] as f64 + normals[s * 3 + 1] as f64 * normals[t * 3 + 1] as f64 + normals[s * 3 + 2] as f64 * normals[t * 3 + 2] as f64;

    // Flat regions, by flooding across sides whose triangles share a plane.
    let mut neighbours: Vec<Vec<usize>> = vec![Vec::new(); count];
    for side in sides.values() {
        if side.triangles.len() != 2 {
            continue;
        }
        let (s, t) = (side.triangles[0], side.triangles[1]);
        if dot(s, t) > flat_limit {
            neighbours[s].push(t);
            neighbours[t].push(s);
        }
    }
    let mut region = vec![-1i32; count];
    let mut order: Vec<u32> = Vec::with_capacity(count);
    let mut face_starts: Vec<f64> = Vec::new();
    for seed in 0..count {
        if region[seed] >= 0 {
            continue;
        }
        face_starts.push(order.len() as f64);
        let id = (face_starts.len() - 1) as i32;
        let mut stack = vec![seed];
        region[seed] = id;
        while let Some(t) = stack.pop() {
            order.push(t as u32);
            for &n in &neighbours[t] {
                if region[n] < 0 {
                    region[n] = id;
                    stack.push(n);
                }
            }
        }
    }
    let mut triangles = vec![0f32; count * 9];
    for (k, &t) in order.iter().enumerate() {
        let t = t as usize;
        triangles[k * 9..k * 9 + 9].copy_from_slice(&raw[t * 9..t * 9 + 9]);
    }

    // Sharp and open sides, grouped by the regions they part, then chained.
    let mut groups: Ordered<Vec<i32>, Vec<Piece<usize>>> = Ordered::new();
    for key in &sides.order {
        let side = &sides.map[key];
        let sharp = side.triangles.len() != 2 || {
            let (s, t) = (side.triangles[0], side.triangles[1]);
            region[s] != region[t] && dot(s, t) < sharp_limit
        };
        if !sharp {
            continue;
        }
        let mut regions: Vec<i32> = side.triangles.iter().map(|&x| region[x]).collect();
        regions.sort_unstable();
        groups.entry(regions, Vec::new).push(Piece { a: side.a, b: side.b, ka: side.ka, kb: side.kb });
    }
    let group_order = std::mem::take(&mut groups.order);
    let mut map = std::mem::take(&mut groups.map);
    let point = |v: usize| [raw[v * 3], raw[v * 3 + 1], raw[v * 3 + 2]];
    let (edges, edge_starts) = edges_from(group_order.iter().map(|k| map.remove(k).unwrap()), point);
    let normals = flat_normals(&order);
    Body { triangles, normals: Some(normals), face_starts, edges: Some(edges), edge_starts, order }
}
