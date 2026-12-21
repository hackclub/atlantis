//! Which of a fixed set of points is nearest a given one, as a plain loop
//! over all of them would find it (the first of equally near ones), but
//! looking only where the answer can be: the points sit in a k-d tree and
//! boxes that are surely farther than the best so far are skipped.

pub enum Metric {
    /// x² + y² + z², as parasolid_brep.js's grid search measures.
    Squared,
    /// V8's Math.hypot, as fusion_brep.js's spline search measures.
    Hypot,
}

struct Node {
    lo: [f64; 3],
    hi: [f64; 3],
    from: usize,
    to: usize,
    left: usize,
    right: usize,
}

pub struct Nearest {
    points: Vec<[f64; 3]>,
    order: Vec<usize>,
    nodes: Vec<Node>,
    metric: Metric,
}

const LEAF: usize = 12;

impl Nearest {
    pub fn new(points: Vec<[f64; 3]>, metric: Metric) -> Nearest {
        // A point with a NaN never wins the plain loop, so it is left out.
        let order: Vec<usize> = (0..points.len()).filter(|&k| points[k].iter().all(|x| !x.is_nan())).collect();
        let mut tree = Nearest { points, order, nodes: Vec::new(), metric };
        let n = tree.order.len();
        if n > 0 {
            tree.split(0, n);
        }
        tree
    }

    fn split(&mut self, from: usize, to: usize) -> usize {
        let mut lo = [f64::INFINITY; 3];
        let mut hi = [f64::NEG_INFINITY; 3];
        for &k in &self.order[from..to] {
            for m in 0..3 {
                lo[m] = lo[m].min(self.points[k][m]);
                hi[m] = hi[m].max(self.points[k][m]);
            }
        }
        let index = self.nodes.len();
        self.nodes.push(Node { lo, hi, from, to, left: usize::MAX, right: usize::MAX });
        if to - from <= LEAF {
            return index;
        }
        let size = [hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]];
        let axis = if size[0] >= size[1] && size[0] >= size[2] { 0 } else if size[1] >= size[2] { 1 } else { 2 };
        let mid = (from + to) / 2;
        let points = &self.points;
        self.order[from..to].select_nth_unstable_by(mid - from, |&a, &b| {
            points[a][axis].partial_cmp(&points[b][axis]).unwrap_or(std::cmp::Ordering::Equal)
        });
        let left = self.split(from, mid);
        let right = self.split(mid, to);
        self.nodes[index].left = left;
        self.nodes[index].right = right;
        index
    }

    fn measure(&self, k: usize, p: [f64; 3]) -> f64 {
        let q = self.points[k];
        match self.metric {
            Metric::Squared => {
                let (x, y, z) = (q[0] - p[0], q[1] - p[1], q[2] - p[2]);
                x * x + y * y + z * z
            }
            Metric::Hypot => crate::hypot3(q[0] - p[0], q[1] - p[1], q[2] - p[2]),
        }
    }

    /// A number no point in the box can measure below (with room for
    /// rounding).
    fn floor(&self, node: &Node, p: [f64; 3]) -> f64 {
        let mut sum = 0.0;
        for m in 0..3 {
            let d = (node.lo[m] - p[m]).max(p[m] - node.hi[m]).max(0.0);
            sum += d * d;
        }
        let floor = match self.metric {
            Metric::Squared => sum,
            Metric::Hypot => sum.sqrt(),
        };
        floor * (1.0 - 1e-9)
    }

    /// The index of the nearest point (0 when none is nearer than
    /// infinity, as the plain loop leaves it).
    pub fn find(&self, p: [f64; 3]) -> usize {
        let mut best = 0;
        let mut best_value = f64::INFINITY;
        if self.nodes.is_empty() || p.iter().any(|x| x.is_nan()) {
            return best;
        }
        let mut stack = vec![0usize];
        while let Some(i) = stack.pop() {
            let node = &self.nodes[i];
            if self.floor(node, p) > best_value {
                continue;
            }
            if node.left == usize::MAX {
                for &k in &self.order[node.from..node.to] {
                    let value = self.measure(k, p);
                    if value < best_value || (value == best_value && k < best) {
                        best_value = value;
                        best = k;
                    }
                }
                continue;
            }
            let (l, r) = (node.left, node.right);
            if self.floor(&self.nodes[l], p) <= self.floor(&self.nodes[r], p) {
                stack.push(r);
                stack.push(l);
            } else {
                stack.push(l);
                stack.push(r);
            }
        }
        best
    }
}
