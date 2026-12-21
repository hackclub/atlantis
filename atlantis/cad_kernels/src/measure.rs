//! The shortest distance between two things picked in the viewer
//! (fusion_viewer.js's measuring): faces as triangles, edges and curves as
//! segments. A face also counts its inside, so each end point of the other
//! pick is measured against its triangles too.
//!
//! Both picks are put in bounding-box trees and walked together, nearest
//! boxes first, so pairs that can't beat the best distance so far are
//! skipped: two big faces measure in milliseconds rather than the seconds a
//! check of every pair took.

use crate::{jmax, jmin};

type V3 = [f64; 3];

#[inline]
fn sub(a: V3, b: V3) -> V3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}
#[inline]
fn dot(a: V3, b: V3) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}
#[inline]
fn along(a: V3, d: V3, s: f64) -> V3 {
    [a[0] + d[0] * s, a[1] + d[1] * s, a[2] + d[2] * s]
}
#[inline]
fn distance(a: V3, b: V3) -> f64 {
    let d = sub(a, b);
    (d[0] * d[0] + d[1] * d[1] + d[2] * d[2]).sqrt()
}

/// The point of triangle a, b, c nearest p (three.js's
/// Triangle.closestPointToPoint, after Ericson 5.1.5).
fn closest_on_triangle(p: V3, a: V3, b: V3, c: V3) -> V3 {
    let ab = sub(b, a);
    let ac = sub(c, a);
    let ap = sub(p, a);
    let d1 = dot(ab, ap);
    let d2 = dot(ac, ap);
    if d1 <= 0.0 && d2 <= 0.0 {
        return a;
    }
    let bp = sub(p, b);
    let d3 = dot(ab, bp);
    let d4 = dot(ac, bp);
    if d3 >= 0.0 && d4 <= d3 {
        return b;
    }
    let vc = d1 * d4 - d3 * d2;
    if vc <= 0.0 && d1 >= 0.0 && d3 <= 0.0 {
        let v = d1 / (d1 - d3);
        return along(a, ab, v);
    }
    let cp = sub(p, c);
    let d5 = dot(ab, cp);
    let d6 = dot(ac, cp);
    if d6 >= 0.0 && d5 <= d6 {
        return c;
    }
    let vb = d5 * d2 - d1 * d6;
    if vb <= 0.0 && d2 >= 0.0 && d6 <= 0.0 {
        let w = d2 / (d2 - d6);
        return along(a, ac, w);
    }
    let va = d3 * d6 - d5 * d4;
    if va <= 0.0 && (d4 - d3) >= 0.0 && (d5 - d6) >= 0.0 {
        let bc = sub(c, b);
        let w = (d4 - d3) / ((d4 - d3) + (d5 - d6));
        return along(b, bc, w);
    }
    let denom = 1.0 / (va + vb + vc);
    let v = vb * denom;
    let w = vc * denom;
    along(along(a, ab, v), ac, w)
}

/// The closest points of two segments (Ericson 5.1.9), as the viewer's
/// closestOnSegments. A point is a segment from itself to itself.
fn closest_on_segments(p1: V3, q1: V3, p2: V3, q2: V3) -> (V3, V3) {
    let d1 = sub(q1, p1);
    let d2 = sub(q2, p2);
    let r = sub(p1, p2);
    let a = dot(d1, d1);
    let e = dot(d2, d2);
    let f = dot(d2, r);
    let clamp = |x: f64| jmin(1.0, jmax(0.0, x));
    let mut s = 0.0;
    let mut t = 0.0;
    if a > 1e-14 || e > 1e-14 {
        if a <= 1e-14 {
            t = clamp(f / e);
        } else {
            let c = dot(d1, r);
            if e <= 1e-14 {
                s = clamp(-c / a);
            } else {
                let b = dot(d1, d2);
                let denominator = a * e - b * b;
                s = if denominator > 1e-14 { clamp((b * f - c * e) / denominator) } else { 0.0 };
                t = (b * s + f) / e;
                if t < 0.0 {
                    t = 0.0;
                    s = clamp(-c / a);
                } else if t > 1.0 {
                    t = 1.0;
                    s = clamp((b - c) / a);
                }
            }
        }
    }
    (along(p1, d1, s), along(p2, d2, t))
}

// ---------- bounding-box trees ----------

struct Node {
    lo: V3,
    hi: V3,
    /// Children, or for a leaf the range of `order` it holds.
    left: usize,
    right: usize,
    leaf: bool,
}

struct Tree {
    nodes: Vec<Node>,
    order: Vec<usize>,
}

const LEAF: usize = 8;

/// A tree over items with `points` corners each, read from `data`
/// (3 numbers a corner).
fn build(data: &[f64], count: usize, points: usize) -> Tree {
    let stride = points * 3;
    let mut lo = vec![[0.0; 3]; count];
    let mut hi = vec![[0.0; 3]; count];
    for k in 0..count {
        let item = &data[k * stride..(k + 1) * stride];
        let mut l = [f64::INFINITY; 3];
        let mut h = [f64::NEG_INFINITY; 3];
        for c in 0..points {
            for m in 0..3 {
                let x = item[c * 3 + m];
                if x < l[m] {
                    l[m] = x;
                }
                if x > h[m] {
                    h[m] = x;
                }
            }
        }
        lo[k] = l;
        hi[k] = h;
    }
    let mut tree = Tree { nodes: Vec::new(), order: (0..count).collect() };
    if count > 0 {
        split(&mut tree, &lo, &hi, 0, count);
    }
    tree
}

fn split(tree: &mut Tree, lo: &[V3], hi: &[V3], from: usize, to: usize) -> usize {
    let mut l = [f64::INFINITY; 3];
    let mut h = [f64::NEG_INFINITY; 3];
    for &k in &tree.order[from..to] {
        for m in 0..3 {
            l[m] = l[m].min(lo[k][m]);
            h[m] = h[m].max(hi[k][m]);
        }
    }
    let index = tree.nodes.len();
    tree.nodes.push(Node { lo: l, hi: h, left: from, right: to, leaf: true });
    if to - from <= LEAF {
        return index;
    }
    // Halve along the box's longest side, at the median of the items' middles.
    let size = sub(h, l);
    let axis = if size[0] >= size[1] && size[0] >= size[2] { 0 } else if size[1] >= size[2] { 1 } else { 2 };
    let mid = (from + to) / 2;
    let middle = |k: usize| lo[k][axis] + hi[k][axis];
    tree.order[from..to].select_nth_unstable_by(mid - from, |&a, &b| middle(a).partial_cmp(&middle(b)).unwrap_or(std::cmp::Ordering::Equal));
    let left = split(tree, lo, hi, from, mid);
    let right = split(tree, lo, hi, mid, to);
    let node = &mut tree.nodes[index];
    node.left = left;
    node.right = right;
    node.leaf = false;
    index
}

/// The distance between two boxes (0 if they overlap).
fn box_gap(a: &Node, b: &Node) -> f64 {
    let mut sum = 0.0;
    for m in 0..3 {
        let d = jmax(0.0, jmax(a.lo[m] - b.hi[m], b.lo[m] - a.hi[m]));
        sum += d * d;
    }
    sum.sqrt()
}

/// Walks two trees together, nearest pairs of boxes first, calling `pair`
/// on items of leaves that could still beat `best`.
fn walk(a: &Tree, b: &Tree, best: &mut f64, pair: &mut dyn FnMut(usize, usize, &mut f64)) {
    if a.nodes.is_empty() || b.nodes.is_empty() {
        return;
    }
    let mut stack = vec![(0usize, 0usize)];
    while let Some((i, j)) = stack.pop() {
        let (na, nb) = (&a.nodes[i], &b.nodes[j]);
        if box_gap(na, nb) >= *best {
            continue;
        }
        if na.leaf && nb.leaf {
            for &x in &a.order[na.left..na.right] {
                for &y in &b.order[nb.left..nb.right] {
                    pair(x, y, best);
                }
            }
            continue;
        }
        // Open the bigger box (or the one that isn't a leaf).
        let open_a = !na.leaf && (nb.leaf || volume(na) >= volume(nb));
        let children = if open_a {
            [(na.left, j), (na.right, j)]
        } else {
            [(i, nb.left), (i, nb.right)]
        };
        let gaps = children.map(|(x, y)| box_gap(&a.nodes[x], &b.nodes[y]));
        // The nearer pair goes on top of the stack.
        if gaps[0] <= gaps[1] {
            stack.push(children[1]);
            stack.push(children[0]);
        } else {
            stack.push(children[0]);
            stack.push(children[1]);
        }
    }
}

fn volume(n: &Node) -> f64 {
    let s = sub(n.hi, n.lo);
    s[0] + s[1] + s[2]
}

#[inline]
fn corner(data: &[f64], k: usize) -> V3 {
    [data[k * 3], data[k * 3 + 1], data[k * 3 + 2]]
}

/// The two picks from the scratch buffer: for each, its triangle count
/// and triangles (9 numbers each), then its segment count and segments
/// (6 numbers each). Writes the gap and the two closest points to `out`,
/// or a gap of -1 when there is nothing to measure.
pub fn closest_between(data: &[f64], out: &mut [f64; 16]) {
    let mut at = 0;
    let mut read = |n: usize| {
        let s = &data[at..at + n];
        at += n;
        s
    };
    let mut picks = Vec::new();
    for _ in 0..2 {
        let t = read(1)[0] as usize;
        let triangles = read(t * 9);
        let s = read(1)[0] as usize;
        let segments = read(s * 6);
        picks.push((triangles, t, segments, s));
    }
    let mut best = f64::INFINITY;
    let mut found: Option<(V3, V3)> = None;
    // A face against the other pick's end points.
    for (face, other, flip) in [(0, 1, false), (1, 0, true)] {
        let (triangles, t, _, _) = picks[face];
        let (_, _, segments, s) = picks[other];
        if t == 0 || s == 0 {
            continue;
        }
        let faces = build(triangles, t, 3);
        let ends = build(segments, s * 2, 1);
        walk(&faces, &ends, &mut best, &mut |x, y, best| {
            let p = corner(segments, y);
            let q = closest_on_triangle(p, corner(triangles, x * 3), corner(triangles, x * 3 + 1), corner(triangles, x * 3 + 2));
            let gap = distance(q, p);
            if gap < *best {
                *best = gap;
                found = Some(if flip { (p, q) } else { (q, p) });
            }
        });
    }
    let (_, _, one, s1) = picks[0];
    let (_, _, two, s2) = picks[1];
    let first = build(one, s1, 2);
    let second = build(two, s2, 2);
    walk(&first, &second, &mut best, &mut |x, y, best| {
        let (p, q) = closest_on_segments(corner(one, x * 2), corner(one, x * 2 + 1), corner(two, y * 2), corner(two, y * 2 + 1));
        let gap = distance(p, q);
        if gap < *best {
            *best = gap;
            found = Some((p, q));
        }
    });
    match found {
        Some((p, q)) => {
            out[0] = best;
            out[1..4].copy_from_slice(&p);
            out[4..7].copy_from_slice(&q);
        }
        None => out[0] = -1.0,
    }
}
