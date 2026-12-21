//! Triangulating a polygon with holes: a port of the earcut that
//! fusion_brep.js used (mapbox/earcut 2.2, ISC licence, Copyright (c) 2016
//! Mapbox), node for node, so it gives the same triangles. Nodes live in
//! one list and point at each other by index; NONE is a null pointer.

const NONE: usize = usize::MAX;

#[derive(Clone)]
struct Node {
    i: usize,
    x: f64,
    y: f64,
    prev: usize,
    next: usize,
    z: i32,
    prev_z: usize,
    next_z: usize,
    steiner: bool,
}

struct Earcut<'a> {
    nodes: Vec<Node>,
    data: &'a [f64],
    triangles: Vec<u32>,
    min_x: f64,
    min_y: f64,
    inv_size: f64,
}

#[inline]
fn truthy(x: f64) -> bool {
    x != 0.0 && !x.is_nan()
}

/// JavaScript's `x | 0`.
fn to_int32(x: f64) -> i32 {
    if !x.is_finite() {
        return 0;
    }
    let t = x.trunc();
    let m = t.rem_euclid(4294967296.0);
    (m as u64 as u32) as i32
}

fn z_order(x: f64, y: f64, min_x: f64, min_y: f64, inv_size: f64) -> i32 {
    let mut x = to_int32((x - min_x) * inv_size);
    let mut y = to_int32((y - min_y) * inv_size);
    x = (x | x.wrapping_shl(8)) & 0x00ff00ff;
    x = (x | x.wrapping_shl(4)) & 0x0f0f0f0f;
    x = (x | x.wrapping_shl(2)) & 0x33333333;
    x = (x | x.wrapping_shl(1)) & 0x55555555;
    y = (y | y.wrapping_shl(8)) & 0x00ff00ff;
    y = (y | y.wrapping_shl(4)) & 0x0f0f0f0f;
    y = (y | y.wrapping_shl(2)) & 0x33333333;
    y = (y | y.wrapping_shl(1)) & 0x55555555;
    x | y.wrapping_shl(1)
}

#[inline]
fn point_in_triangle(ax: f64, ay: f64, bx: f64, by: f64, cx: f64, cy: f64, px: f64, py: f64) -> bool {
    (cx - px) * (ay - py) >= (ax - px) * (cy - py)
        && (ax - px) * (by - py) >= (bx - px) * (ay - py)
        && (bx - px) * (cy - py) >= (cx - px) * (by - py)
}

#[inline]
fn sign(num: f64) -> i32 {
    if num > 0.0 {
        1
    } else if num < 0.0 {
        -1
    } else {
        0
    }
}

/// Math.max(a, b) and Math.min(a, b) for the comparisons onSegment makes.
#[inline]
fn jmax(a: f64, b: f64) -> f64 {
    crate::jmax(a, b)
}
#[inline]
fn jmin(a: f64, b: f64) -> f64 {
    crate::jmin(a, b)
}

impl<'a> Earcut<'a> {
    #[inline]
    fn n(&self, k: usize) -> &Node {
        &self.nodes[k]
    }

    fn create_node(&mut self, i: usize, x: f64, y: f64) -> usize {
        self.nodes.push(Node { i, x, y, prev: NONE, next: NONE, z: 0, prev_z: NONE, next_z: NONE, steiner: false });
        self.nodes.len() - 1
    }

    fn insert_node(&mut self, i: usize, x: f64, y: f64, last: usize) -> usize {
        let p = self.create_node(i, x, y);
        if last == NONE {
            self.nodes[p].prev = p;
            self.nodes[p].next = p;
        } else {
            let last_next = self.nodes[last].next;
            self.nodes[p].next = last_next;
            self.nodes[p].prev = last;
            self.nodes[last_next].prev = p;
            self.nodes[last].next = p;
        }
        p
    }

    fn remove_node(&mut self, p: usize) {
        let (prev, next, prev_z, next_z) = (self.nodes[p].prev, self.nodes[p].next, self.nodes[p].prev_z, self.nodes[p].next_z);
        self.nodes[next].prev = prev;
        self.nodes[prev].next = next;
        if prev_z != NONE {
            self.nodes[prev_z].next_z = next_z;
        }
        if next_z != NONE {
            self.nodes[next_z].prev_z = prev_z;
        }
    }

    #[inline]
    fn area(&self, p: usize, q: usize, r: usize) -> f64 {
        let (p, q, r) = (self.n(p), self.n(q), self.n(r));
        (q.y - p.y) * (r.x - q.x) - (q.x - p.x) * (r.y - q.y)
    }

    #[inline]
    fn equals(&self, a: usize, b: usize) -> bool {
        self.n(a).x == self.n(b).x && self.n(a).y == self.n(b).y
    }

    fn signed_area_flat(&self, start: usize, end: usize, dim: usize) -> f64 {
        let data = self.data;
        let mut sum = 0.0;
        let mut i = start;
        let mut j = end.wrapping_sub(dim);
        while i < end {
            sum += (data[j] - data[i]) * (data[i + 1] + data[j + 1]);
            j = i;
            i += dim;
        }
        sum
    }

    fn linked_list(&mut self, start: usize, end: usize, dim: usize, clockwise: bool) -> usize {
        let mut last = NONE;
        if clockwise == (self.signed_area_flat(start, end, dim) > 0.0) {
            let mut i = start;
            while i < end {
                last = self.insert_node(i, self.data[i], self.data[i + 1], last);
                i += dim;
            }
        } else if end >= dim {
            let mut i = end as isize - dim as isize;
            while i >= start as isize {
                let k = i as usize;
                last = self.insert_node(k, self.data[k], self.data[k + 1], last);
                i -= dim as isize;
            }
        }
        if last != NONE && self.equals(last, self.n(last).next) {
            self.remove_node(last);
            last = self.n(last).next;
        }
        last
    }

    fn filter_points(&mut self, start: usize, end: usize) -> usize {
        if start == NONE {
            return start;
        }
        let mut end = if end == NONE { start } else { end };
        let mut p = start;
        loop {
            let mut again = false;
            let (prev, next) = (self.n(p).prev, self.n(p).next);
            if !self.n(p).steiner && (self.equals(p, next) || self.area(prev, p, next) == 0.0) {
                self.remove_node(p);
                p = self.n(p).prev;
                end = p;
                if p == self.n(p).next {
                    break;
                }
                again = true;
            } else {
                p = next;
            }
            if !(again || p != end) {
                break;
            }
        }
        end
    }

    fn earcut_linked(&mut self, ear: usize, dim: usize, pass: u32) {
        if ear == NONE {
            return;
        }
        let mut ear = ear;
        if pass == 0 && truthy(self.inv_size) {
            self.index_curve(ear);
        }
        let mut stop = ear;
        while self.n(ear).prev != self.n(ear).next {
            let prev = self.n(ear).prev;
            let next = self.n(ear).next;
            let is_ear = if truthy(self.inv_size) { self.is_ear_hashed(ear) } else { self.is_ear(ear) };
            if is_ear {
                self.triangles.extend_from_slice(&[(self.n(prev).i / dim) as u32, (self.n(ear).i / dim) as u32, (self.n(next).i / dim) as u32]);
                self.remove_node(ear);
                ear = self.n(next).next;
                stop = self.n(next).next;
                continue;
            }
            ear = next;
            if ear == stop {
                if pass == 0 {
                    let e = self.filter_points(ear, NONE);
                    self.earcut_linked(e, dim, 1);
                } else if pass == 1 {
                    let e = self.filter_points(ear, NONE);
                    let e = self.cure_local_intersections(e, dim);
                    self.earcut_linked(e, dim, 2);
                } else if pass == 2 {
                    self.split_earcut(ear, dim);
                }
                break;
            }
        }
    }

    fn is_ear(&self, ear: usize) -> bool {
        let (a, b, c) = (self.n(ear).prev, ear, self.n(ear).next);
        if self.area(a, b, c) >= 0.0 {
            return false;
        }
        let (na, nb, nc) = (self.n(a), self.n(b), self.n(c));
        let mut p = self.n(self.n(ear).next).next;
        while p != self.n(ear).prev {
            let np = self.n(p);
            if point_in_triangle(na.x, na.y, nb.x, nb.y, nc.x, nc.y, np.x, np.y) && self.area(np.prev, p, np.next) >= 0.0 {
                return false;
            }
            p = np.next;
        }
        true
    }

    fn is_ear_hashed(&self, ear: usize) -> bool {
        let (a, b, c) = (self.n(ear).prev, ear, self.n(ear).next);
        if self.area(a, b, c) >= 0.0 {
            return false;
        }
        let (na, nb, nc) = (self.n(a), self.n(b), self.n(c));
        let min_tx = jmin(jmin(na.x, nb.x), nc.x);
        let min_ty = jmin(jmin(na.y, nb.y), nc.y);
        let max_tx = jmax(jmax(na.x, nb.x), nc.x);
        let max_ty = jmax(jmax(na.y, nb.y), nc.y);
        let min_z = z_order(min_tx, min_ty, self.min_x, self.min_y, self.inv_size);
        let max_z = z_order(max_tx, max_ty, self.min_x, self.min_y, self.inv_size);
        let (ear_prev, ear_next) = (self.n(ear).prev, self.n(ear).next);
        let hit = |p: usize| -> bool {
            let np = self.n(p);
            p != ear_prev && p != ear_next && point_in_triangle(na.x, na.y, nb.x, nb.y, nc.x, nc.y, np.x, np.y) && self.area(np.prev, p, np.next) >= 0.0
        };
        let mut p = self.n(ear).prev_z;
        let mut n = self.n(ear).next_z;
        while p != NONE && self.n(p).z >= min_z && n != NONE && self.n(n).z <= max_z {
            if hit(p) {
                return false;
            }
            p = self.n(p).prev_z;
            if hit(n) {
                return false;
            }
            n = self.n(n).next_z;
        }
        while p != NONE && self.n(p).z >= min_z {
            if hit(p) {
                return false;
            }
            p = self.n(p).prev_z;
        }
        while n != NONE && self.n(n).z <= max_z {
            if hit(n) {
                return false;
            }
            n = self.n(n).next_z;
        }
        true
    }

    fn cure_local_intersections(&mut self, start: usize, dim: usize) -> usize {
        let mut start = start;
        let mut p = start;
        loop {
            let a = self.n(p).prev;
            let b = self.n(self.n(p).next).next;
            let pn = self.n(p).next;
            if !self.equals(a, b) && self.intersects(a, p, pn, b) && self.locally_inside(a, b) && self.locally_inside(b, a) {
                self.triangles.extend_from_slice(&[(self.n(a).i / dim) as u32, (self.n(p).i / dim) as u32, (self.n(b).i / dim) as u32]);
                self.remove_node(p);
                let pn = self.n(p).next;
                self.remove_node(pn);
                p = b;
                start = b;
            }
            p = self.n(p).next;
            if p == start {
                break;
            }
        }
        self.filter_points(p, NONE)
    }

    fn split_earcut(&mut self, start: usize, dim: usize) {
        let mut a = start;
        loop {
            let mut b = self.n(self.n(a).next).next;
            while b != self.n(a).prev {
                if self.n(a).i != self.n(b).i && self.is_valid_diagonal(a, b) {
                    let c = self.split_polygon(a, b);
                    let an = self.n(a).next;
                    let a2 = self.filter_points(a, an);
                    let cn = self.n(c).next;
                    let c2 = self.filter_points(c, cn);
                    self.earcut_linked(a2, dim, 0);
                    self.earcut_linked(c2, dim, 0);
                    return;
                }
                b = self.n(b).next;
            }
            a = self.n(a).next;
            if a == start {
                break;
            }
        }
    }

    fn eliminate_holes(&mut self, holes: &[usize], outer: usize) -> usize {
        let mut queue = Vec::new();
        let len = holes.len();
        for i in 0..len {
            let start = holes[i] * 2;
            let end = if i < len - 1 { holes[i + 1] * 2 } else { self.data.len() };
            let list = self.linked_list(start, end, 2, false);
            if list == NONE {
                continue;
            }
            if list == self.n(list).next {
                self.nodes[list].steiner = true;
            }
            queue.push(self.get_leftmost(list));
        }
        // Array.prototype.sort is stable, and so is sort_by.
        queue.sort_by(|&a, &b| {
            let d = self.n(a).x - self.n(b).x;
            if d < 0.0 {
                std::cmp::Ordering::Less
            } else if d > 0.0 {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        });
        let mut outer = outer;
        for hole in queue {
            outer = self.eliminate_hole(hole, outer);
        }
        outer
    }

    fn eliminate_hole(&mut self, hole: usize, outer: usize) -> usize {
        let bridge = self.find_hole_bridge(hole, outer);
        if bridge == NONE {
            return outer;
        }
        let bridge_reverse = self.split_polygon(bridge, hole);
        let next = self.n(bridge_reverse).next;
        self.filter_points(bridge_reverse, next);
        let next = self.n(bridge).next;
        self.filter_points(bridge, next)
    }

    fn find_hole_bridge(&self, hole: usize, outer: usize) -> usize {
        let mut p = outer;
        let (hx, hy) = (self.n(hole).x, self.n(hole).y);
        let mut qx = f64::NEG_INFINITY;
        let mut m = NONE;
        loop {
            let (np, nn) = (self.n(p), self.n(self.n(p).next));
            if hy <= np.y && hy >= nn.y && nn.y != np.y {
                let x = np.x + ((hy - np.y) * (nn.x - np.x)) / (nn.y - np.y);
                if x <= hx && x > qx {
                    qx = x;
                    m = if np.x < nn.x { p } else { np.next };
                    if x == hx {
                        return m;
                    }
                }
            }
            p = np.next;
            if p == outer {
                break;
            }
        }
        if m == NONE {
            return NONE;
        }
        let stop = m;
        let (mx, my) = (self.n(m).x, self.n(m).y);
        let mut tan_min = f64::INFINITY;
        p = m;
        loop {
            let np = self.n(p);
            if hx >= np.x
                && np.x >= mx
                && hx != np.x
                && point_in_triangle(if hy < my { hx } else { qx }, hy, mx, my, if hy < my { qx } else { hx }, hy, np.x, np.y)
            {
                let tan = (hy - np.y).abs() / (hx - np.x);
                if self.locally_inside(p, hole)
                    && (tan < tan_min
                        || (tan == tan_min && (np.x > self.n(m).x || (np.x == self.n(m).x && self.sector_contains_sector(m, p)))))
                {
                    m = p;
                    tan_min = tan;
                }
            }
            p = np.next;
            if p == stop {
                break;
            }
        }
        m
    }

    fn sector_contains_sector(&self, m: usize, p: usize) -> bool {
        self.area(self.n(m).prev, m, self.n(p).prev) < 0.0 && self.area(self.n(p).next, m, self.n(m).next) < 0.0
    }

    fn index_curve(&mut self, start: usize) {
        let mut p = start;
        loop {
            if self.nodes[p].z == 0 {
                let (x, y) = (self.nodes[p].x, self.nodes[p].y);
                self.nodes[p].z = z_order(x, y, self.min_x, self.min_y, self.inv_size);
            }
            self.nodes[p].prev_z = self.nodes[p].prev;
            self.nodes[p].next_z = self.nodes[p].next;
            p = self.nodes[p].next;
            if p == start {
                break;
            }
        }
        let pz = self.nodes[p].prev_z;
        self.nodes[pz].next_z = NONE;
        self.nodes[p].prev_z = NONE;
        self.sort_linked(p);
    }

    fn sort_linked(&mut self, list: usize) -> usize {
        let mut list = list;
        let mut in_size = 1;
        loop {
            let mut p = list;
            let mut tail = NONE;
            list = NONE;
            let mut merges = 0;
            while p != NONE {
                merges += 1;
                let mut q = p;
                let mut p_size = 0;
                for _ in 0..in_size {
                    p_size += 1;
                    q = self.nodes[q].next_z;
                    if q == NONE {
                        break;
                    }
                }
                let mut q_size = in_size;
                while p_size > 0 || (q_size > 0 && q != NONE) {
                    let e;
                    if p_size != 0 && (q_size == 0 || q == NONE || self.nodes[p].z <= self.nodes[q].z) {
                        e = p;
                        p = self.nodes[p].next_z;
                        p_size -= 1;
                    } else {
                        e = q;
                        q = self.nodes[q].next_z;
                        q_size -= 1;
                    }
                    if tail != NONE {
                        self.nodes[tail].next_z = e;
                    } else {
                        list = e;
                    }
                    self.nodes[e].prev_z = tail;
                    tail = e;
                }
                p = q;
            }
            self.nodes[tail].next_z = NONE;
            in_size *= 2;
            if merges <= 1 {
                break;
            }
        }
        list
    }

    fn get_leftmost(&self, start: usize) -> usize {
        let mut p = start;
        let mut leftmost = start;
        loop {
            let (np, nl) = (self.n(p), self.n(leftmost));
            if np.x < nl.x || (np.x == nl.x && np.y < nl.y) {
                leftmost = p;
            }
            p = np.next;
            if p == start {
                break;
            }
        }
        leftmost
    }

    fn is_valid_diagonal(&self, a: usize, b: usize) -> bool {
        let (na, nb) = (self.n(a), self.n(b));
        self.n(na.next).i != nb.i
            && self.n(na.prev).i != nb.i
            && !self.intersects_polygon(a, b)
            && ((self.locally_inside(a, b)
                && self.locally_inside(b, a)
                && self.middle_inside(a, b)
                && (truthy(self.area(na.prev, a, nb.prev)) || truthy(self.area(a, nb.prev, b))))
                || (self.equals(a, b) && self.area(na.prev, a, na.next) > 0.0 && self.area(nb.prev, b, nb.next) > 0.0))
    }

    fn intersects(&self, p1: usize, q1: usize, p2: usize, q2: usize) -> bool {
        let o1 = sign(self.area(p1, q1, p2));
        let o2 = sign(self.area(p1, q1, q2));
        let o3 = sign(self.area(p2, q2, p1));
        let o4 = sign(self.area(p2, q2, q1));
        if o1 != o2 && o3 != o4 {
            return true;
        }
        if o1 == 0 && self.on_segment(p1, p2, q1) {
            return true;
        }
        if o2 == 0 && self.on_segment(p1, q2, q1) {
            return true;
        }
        if o3 == 0 && self.on_segment(p2, p1, q2) {
            return true;
        }
        if o4 == 0 && self.on_segment(p2, q1, q2) {
            return true;
        }
        false
    }

    fn on_segment(&self, p: usize, q: usize, r: usize) -> bool {
        let (p, q, r) = (self.n(p), self.n(q), self.n(r));
        q.x <= jmax(p.x, r.x) && q.x >= jmin(p.x, r.x) && q.y <= jmax(p.y, r.y) && q.y >= jmin(p.y, r.y)
    }

    fn intersects_polygon(&self, a: usize, b: usize) -> bool {
        let (ai, bi) = (self.n(a).i, self.n(b).i);
        let mut p = a;
        loop {
            let np = self.n(p);
            let ni = self.n(np.next).i;
            if np.i != ai && ni != ai && np.i != bi && ni != bi && self.intersects(p, np.next, a, b) {
                return true;
            }
            p = np.next;
            if p == a {
                break;
            }
        }
        false
    }

    fn locally_inside(&self, a: usize, b: usize) -> bool {
        let na = self.n(a);
        if self.area(na.prev, a, na.next) < 0.0 {
            self.area(a, b, na.next) >= 0.0 && self.area(a, na.prev, b) >= 0.0
        } else {
            self.area(a, b, na.prev) < 0.0 || self.area(a, na.next, b) < 0.0
        }
    }

    fn middle_inside(&self, a: usize, b: usize) -> bool {
        let mut p = a;
        let mut inside = false;
        let px = (self.n(a).x + self.n(b).x) / 2.0;
        let py = (self.n(a).y + self.n(b).y) / 2.0;
        loop {
            let (np, nn) = (self.n(p), self.n(self.n(p).next));
            if ((np.y > py) != (nn.y > py)) && nn.y != np.y && (px < ((nn.x - np.x) * (py - np.y)) / (nn.y - np.y) + np.x) {
                inside = !inside;
            }
            p = np.next;
            if p == a {
                break;
            }
        }
        inside
    }

    fn split_polygon(&mut self, a: usize, b: usize) -> usize {
        let (ai, ax, ay) = (self.n(a).i, self.n(a).x, self.n(a).y);
        let (bi, bx, by) = (self.n(b).i, self.n(b).x, self.n(b).y);
        let a2 = self.create_node(ai, ax, ay);
        let b2 = self.create_node(bi, bx, by);
        let an = self.nodes[a].next;
        let bp = self.nodes[b].prev;
        self.nodes[a].next = b;
        self.nodes[b].prev = a;
        self.nodes[a2].next = an;
        self.nodes[an].prev = a2;
        self.nodes[b2].next = a2;
        self.nodes[a2].prev = b2;
        self.nodes[bp].next = b2;
        self.nodes[b2].prev = bp;
        b2
    }
}

/// Triangles (index triples) for the polygon in `data` (x, y pairs), with
/// holes starting at the points `holes` gives.
pub fn earcut(data: &[f64], holes: &[usize]) -> Vec<u32> {
    let mut e = Earcut { nodes: Vec::with_capacity(data.len()), data, triangles: Vec::new(), min_x: 0.0, min_y: 0.0, inv_size: 0.0 };
    let has_holes = !holes.is_empty();
    let outer_len = if has_holes { holes[0] * 2 } else { data.len() };
    let mut outer = e.linked_list(0, outer_len, 2, true);
    if outer == NONE || e.n(outer).next == e.n(outer).prev {
        return e.triangles;
    }
    if has_holes {
        outer = e.eliminate_holes(holes, outer);
    }
    if data.len() > 80 * 2 {
        let (mut min_x, mut min_y) = (f64::INFINITY, f64::INFINITY);
        let (mut max_x, mut max_y) = (f64::NEG_INFINITY, f64::NEG_INFINITY);
        let mut i = 0;
        while i < outer_len {
            let (x, y) = (data[i], data[i + 1]);
            if x < min_x {
                min_x = x;
            }
            if y < min_y {
                min_y = y;
            }
            if x > max_x {
                max_x = x;
            }
            if y > max_y {
                max_y = y;
            }
            i += 2;
        }
        let size = jmax(max_x - min_x, max_y - min_y);
        e.inv_size = if size != 0.0 { 32767.0 / size } else { 0.0 };
        e.min_x = min_x;
        e.min_y = min_y;
    }
    e.earcut_linked(outer, 2, 0);
    e.triangles
}
