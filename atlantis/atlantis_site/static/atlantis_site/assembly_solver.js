// Moves an assembly's parts the way a CAD program does when one is dragged:
// the dragged part goes as near the pointer as its mates let it, and every
// part mated to it, directly, through others or through a gear, rack or
// screw relation, moves with it so that each mate still holds. Chains,
// closed loops (a four-bar linkage) and parts left floating are all handled;
// parts that are fixed in place stay put.
//
// Each part (a cluster of fastened components) is a rigid pose, a 4x4
// matrix in column order (as three.js keeps them) from where it was drawn to
// where it is now. Each joint holds two parts together at a frame, also a
// 4x4, given where the parts were drawn. A relation ties the motion of one
// joint to another's (a gear: one hinge turns `ratio` times the other).
//
// The poses are found by damped least squares (Levenberg-Marquardt): the
// joints' and relations' errors weigh heavily, the distance from the drag's
// goal lightly, so the mates hold and the drag is followed as far as they
// allow. The Jacobian is built joint by joint, so a big assembly costs little
// more than the parts the drag reaches.
//
// Kept free of three.js, so it runs anywhere.

// ---------- 4x4 rigid matrices, column order ----------

export function multiply(a, b) {
    const out = new Array(16);
    for (let c = 0; c < 4; c++) {
        for (let r = 0; r < 4; r++) {
            out[c * 4 + r] = a[r] * b[c * 4] + a[4 + r] * b[c * 4 + 1] + a[8 + r] * b[c * 4 + 2] + a[12 + r] * b[c * 4 + 3];
        }
    }
    return out;
}

export function invert(m) {
    // Rotation transposed, translation turned back.
    const out = [m[0], m[4], m[8], 0, m[1], m[5], m[9], 0, m[2], m[6], m[10], 0, 0, 0, 0, 1];
    out[12] = -(out[0] * m[12] + out[4] * m[13] + out[8] * m[14]);
    out[13] = -(out[1] * m[12] + out[5] * m[13] + out[9] * m[14]);
    out[14] = -(out[2] * m[12] + out[6] * m[13] + out[10] * m[14]);
    return out;
}

export const IDENTITY = Object.freeze([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]);

const point = (m, p) => [
    m[0] * p[0] + m[4] * p[1] + m[8] * p[2] + m[12],
    m[1] * p[0] + m[5] * p[1] + m[9] * p[2] + m[13],
    m[2] * p[0] + m[6] * p[1] + m[10] * p[2] + m[14],
];

// A turn by the rotation vector w (radians) about the point p, then a move by v.
function motion(w, v, p) {
    const angle = Math.hypot(w[0], w[1], w[2]);
    let r = [1, 0, 0, 0, 1, 0, 0, 0, 1];
    if (angle > 1e-15) {
        const x = w[0] / angle;
        const y = w[1] / angle;
        const z = w[2] / angle;
        const c = Math.cos(angle);
        const s = Math.sin(angle);
        const t = 1 - c;
        // Columns of Rodrigues' rotation.
        r = [t * x * x + c, t * x * y + s * z, t * x * z - s * y,
            t * x * y - s * z, t * y * y + c, t * y * z + s * x,
            t * x * z + s * y, t * y * z - s * x, t * z * z + c];
    }
    const out = [r[0], r[1], r[2], 0, r[3], r[4], r[5], 0, r[6], r[7], r[8], 0, 0, 0, 0, 1];
    // p + v - R p
    for (let i = 0; i < 3; i++) out[12 + i] = p[i] + v[i] - (r[i] * p[0] + r[3 + i] * p[1] + r[6 + i] * p[2]);
    return out;
}

// The rotation vector of a rotation matrix's upper 3x3.
export function rotationVector(m) {
    const trace = m[0] + m[5] + m[10];
    const cos = Math.max(-1, Math.min(1, (trace - 1) / 2));
    const angle = Math.acos(cos);
    const axis = [m[6] - m[9], m[8] - m[2], m[1] - m[4]];
    if (angle < 1e-9) return [axis[0] / 2, axis[1] / 2, axis[2] / 2];
    if (Math.PI - angle < 1e-6) {
        // Half a turn: the axis from the diagonal, signs taken against its
        // largest part (whose own sign doesn't matter at half a turn).
        const d = [m[0], m[5], m[10]];
        const big = d.indexOf(Math.max(...d));
        const axisOf = [0, 0, 0];
        axisOf[big] = Math.sqrt(Math.max(0, (d[big] + 1) / 2));
        // R[i][j] + R[j][i] = 2 a_i a_j at half a turn (column-major here).
        const pair = (i, j) => m[i * 4 + j] + m[j * 4 + i];
        for (let i = 0; i < 3; i++) if (i !== big && axisOf[big]) axisOf[i] = pair(big, i) / (4 * axisOf[big]);
        return axisOf.map((v) => v * angle);
    }
    const k = angle / (2 * Math.sin(angle));
    return [axis[0] * k, axis[1] * k, axis[2] * k];
}

// The rotation of `m` (its translation dropped) as a rigid matrix.
const turnOf = (m) => [m[0], m[1], m[2], 0, m[4], m[5], m[6], 0, m[8], m[9], m[10], 0, 0, 0, 0, 1];

const wrap = (a) => a - 2 * Math.PI * Math.round(a / (2 * Math.PI));

// ---------- what each kind of joint holds ----------

// The second frame as seen from the first: identity when the joint is as drawn.
const relative = (fa, fb) => multiply(invert(fa), fb);

// The errors of one joint, given the second frame seen from the first: zero
// when it holds. Turning errors are in radians, distances divided by `size`.
function jointErrors(type, m, size) {
    const t = [m[12] / size, m[13] / size, m[14] / size];
    // The second frame's z axis against the first's: all three parts, so a
    // hinge can't hold by turning its part over.
    const z = [m[8], m[9], m[10] - 1];
    switch (type) {
        case 'fastened': return [...rotationVector(m), ...t];
        case 'revolute': return [...z, ...t];
        case 'slider': return [...rotationVector(m), t[0], t[1]];
        case 'cylindrical': return [...z, t[0], t[1]];
        case 'pinSlot': return [...z, t[1], t[2]];
        case 'planar': return [...z, t[2]];
        case 'ball': return t;
        default: return [];
    }
}

// How far a joint has turned about its z axis, and slid along it.
const turnAbout = (m) => Math.atan2(m[1] - m[4], m[0] + m[5]);
const slideAlong = (m) => m[14];
const TURNS = new Set(['revolute', 'cylindrical']);
const SLIDES = new Set(['slider', 'cylindrical']);

const JOINT_WEIGHT = 100;
const DRAG_WEIGHT = 1;
// A step that turns a geared joint further than this (radians) is split, so
// no turn is mistaken for one the other way round.
const LARGEST_TURN = 2.5;

// The solver for one assembly.
//   parts:     how many parts there are (numbered from 0)
//   fixed:     the parts that never move
//   joints:    [{ a, b, type, frame }], a and b a part's number or null for
//              the fixed world, frame where the joint was as drawn
//   relations: [{ kind, first, second, ratio, length }], first and second
//              joints' numbers. kind 'gear': the second joint turns `ratio`
//              times the first; 'linear': slides `ratio` times; 'rack': the
//              slider moves `length` for each whole turn of the hinge;
//              'screw': moves `length` for each whole turn. A negative ratio
//              or length runs the other way.
//   centres:   each part's middle as drawn, which a part with no joints
//              turns about
//   size:      how big the assembly is, so lengths and turns weigh alike
export function createSolver({ parts, fixed = [], joints = [], relations = [], centres = [], size = 1 }) {
    const still = new Set(fixed);
    const used = joints.map((joint, index) => ({ ...joint, index }))
        .filter((joint) => jointErrors(joint.type, IDENTITY, 1).length && joint.a !== joint.b);
    const byIndex = new Map(used.map((joint) => [joint.index, joint]));
    // A relation needs both its joints, of kinds that can do what it asks.
    const ties = relations.map((relation) => {
        const first = byIndex.get(relation.first);
        const second = byIndex.get(relation.second);
        if (!first || !second) return null;
        const kind = relation.kind;
        const can = (joint, how) => (how === 'turn' ? TURNS : SLIDES).has(joint.type);
        let a = 'turn';
        let b = 'turn';
        let gain = Number(relation.ratio) || 0;
        if (kind === 'linear') { a = 'slide'; b = 'slide'; }
        if (kind === 'rack' || kind === 'screw') {
            // Which joint slides and which turns, whichever order they come in.
            // Onshape gives both as travel for one whole turn.
            const per = (Number(relation.length) || 0) / (2 * Math.PI);
            if (can(first, 'turn') && can(second, 'slide') && !(can(first, 'slide') && can(second, 'turn') && first.type === 'slider')) {
                // Slides are counted in sizes of the assembly.
                a = 'turn'; b = 'slide'; gain = per / size;
            } else {
                a = 'slide'; b = 'turn'; gain = per ? size / per : 0;
            }
        }
        if (!gain || !can(first, a) || !can(second, b)) return null;
        return { first, second, a, b, gain };
    }).filter(Boolean);
    const geared = new Set();
    for (const tie of ties) {
        if (tie.a === 'turn') geared.add(tie.first.index);
        if (tie.b === 'turn') geared.add(tie.second.index);
    }

    // Where each part turns about in a step: the middle of its joints (a
    // gear's on its axle), else its own middle. Turning about a point far
    // from the axle it really turns on makes each step's guess poor.
    const pivots = Array.from({ length: parts }, (_, k) => {
        const own = used.filter((joint) => joint.a === k || joint.b === k).map((joint) => [joint.frame[12], joint.frame[13], joint.frame[14]]);
        if (!own.length) return centres[k] || [0, 0, 0];
        return [0, 1, 2].map((i) => own.reduce((sum, p) => sum + p[i], 0) / own.length);
    });

    // Which parts each part moves with, for the parts a drag can reach.
    const neighbours = Array.from({ length: parts }, () => new Set());
    const link = (p, q) => {
        if (p === null || q === null || p === undefined || q === undefined || p === q) return;
        neighbours[p].add(q);
        neighbours[q].add(p);
    };
    for (const joint of used) link(joint.a, joint.b);
    for (const tie of ties) {
        const ends = [tie.first.a, tie.first.b, tie.second.a, tie.second.b];
        for (const p of ends) for (const q of ends) link(p, q);
    }
    const reach = (start) => {
        const seen = new Set([start]);
        const queue = [start];
        while (queue.length) {
            const k = queue.shift();
            for (const n of neighbours[k]) {
                if (seen.has(n) || still.has(n)) continue;
                seen.add(n);
                queue.push(n);
            }
        }
        return [...seen];
    };

    // How far each geared joint has turned since the start, unwound: the
    // last angle read and the whole turns before it.
    let wound = new Map();
    const reset = () => { wound = new Map(); };

    const frameOf = (poses, k, frame) => (k === null || k === undefined ? frame : multiply(poses[k], frame));
    const relativeOf = (poses, joint) => relative(frameOf(poses, joint.a, joint.frame), frameOf(poses, joint.b, joint.frame));
    const turned = (joint, m) => {
        const now = turnAbout(m);
        const was = wound.get(joint.index) || { angle: 0, total: 0 };
        return was.total + wrap(now - was.angle);
    };
    const amount = (joint, how, poses) => {
        const m = relativeOf(poses, joint);
        return how === 'turn' ? turned(joint, m) : slideAlong(m) / size;
    };
    const tieError = (tie, poses) => amount(tie.second, tie.b, poses) - tie.gain * amount(tie.first, tie.a, poses);

    // How far the joints and relations are from holding, largest error.
    function worst(poses) {
        let out = 0;
        for (const joint of used) for (const e of jointErrors(joint.type, relativeOf(poses, joint), size)) out = Math.max(out, Math.abs(e));
        for (const tie of ties) out = Math.max(out, Math.abs(tieError(tie, poses)));
        return out;
    }

    // Each geared joint's angle in these poses, unwound against the last.
    function wind(poses) {
        for (const index of geared) {
            const joint = byIndex.get(index);
            const m = relativeOf(poses, joint);
            wound.set(index, { angle: turnAbout(m), total: turned(joint, m) });
        }
    }

    // One damped least-squares solve towards `goal` (null: the joints alone).
    function settle(poses, moving, dragged, goal, iterations) {
        const index = new Map(moving.map((k, i) => [k, i]));
        const touches = (k) => index.has(k);
        // Each block of rows: the parts it depends on and how to work it out.
        const blocks = [];
        for (const joint of used) {
            const on = [joint.a, joint.b].filter(touches);
            if (on.length) blocks.push({ on, rows: (set) => jointErrors(joint.type, relativeOf(set, joint), size).map((e) => e * JOINT_WEIGHT) });
        }
        for (const tie of ties) {
            const on = [...new Set([tie.first.a, tie.first.b, tie.second.a, tie.second.b].filter(touches))];
            if (on.length) blocks.push({ on, rows: (set) => [tieError(tie, set) * JOINT_WEIGHT] });
        }
        if (goal) {
            blocks.push({
                on: [dragged],
                rows: (set) => {
                    const pose = set[dragged];
                    const at = point(pose, goal.local);
                    const out = [(at[0] - goal.point[0]) / size, (at[1] - goal.point[1]) / size, (at[2] - goal.point[2]) / size];
                    if (goal.turn) out.push(...rotationVector(multiply(invert(goal.turn), turnOf(pose))));
                    return out.map((e) => e * DRAG_WEIGHT);
                },
            });
        }
        const n = moving.length * 6;
        const centreNow = (set, k) => point(set[k], pivots[k]);
        const apply = (set, k, step) => multiply(motion([step[0], step[1], step[2]], [step[3] * size, step[4] * size, step[5] * size], centreNow(set, k)), set[k]);
        const costOf = (set) => {
            let sum = 0;
            for (const block of blocks) for (const e of block.rows(set)) sum += e * e;
            return sum;
        };
        const current = poses.slice();
        let cost = costOf(current);
        // Damping that is nearly Gauss-Newton: a motion none of the rows
        // cares about (a free part's turn while only a point is dragged)
        // stays small, and the rest is solved in a step or two.
        let lambda = 1e-6;
        const h = 1e-7;
        for (let iteration = 0; iteration < iterations && cost > 1e-20; iteration++) {
            const jtj = Array.from({ length: n }, () => new Float64Array(n));
            const jtr = new Float64Array(n);
            for (const block of blocks) {
                const r = block.rows(current);
                const columns = [];
                for (const k of block.on) {
                    for (let d = 0; d < 6; d++) {
                        const step = [0, 0, 0, 0, 0, 0];
                        step[d] = h;
                        const saved = current[k];
                        current[k] = apply(current, k, step);
                        const rt = block.rows(current);
                        current[k] = saved;
                        columns.push({ at: index.get(k) * 6 + d, values: rt.map((v, i) => (v - r[i]) / h) });
                    }
                }
                for (const ci of columns) {
                    let s = 0;
                    for (let q = 0; q < r.length; q++) s += ci.values[q] * r[q];
                    jtr[ci.at] += s;
                    for (const cj of columns) {
                        let t = 0;
                        for (let q = 0; q < r.length; q++) t += ci.values[q] * cj.values[q];
                        jtj[ci.at][cj.at] += t;
                    }
                }
            }
            let improved = false;
            for (let attempt = 0; attempt < 10; attempt++) {
                const a = jtj.map((row, i) => { const copy = Float64Array.from(row); copy[i] += lambda * (1 + 1e-3 * row[i]); return copy; });
                const x = solve(a, Array.from(jtr, (v) => -v));
                if (!x) { lambda *= 10; continue; }
                // A trust region: no part turns more than half a radian or
                // moves more than half the assembly's size in one step, as
                // the step is only right for small motions.
                let largest = 0;
                for (let i = 0; i < moving.length; i++) {
                    largest = Math.max(largest, Math.hypot(x[i * 6], x[i * 6 + 1], x[i * 6 + 2]), Math.hypot(x[i * 6 + 3], x[i * 6 + 4], x[i * 6 + 5]));
                }
                if (largest > 0.5) for (let i = 0; i < n; i++) x[i] *= 0.5 / largest;
                const trial = current.slice();
                moving.forEach((k, i) => { trial[k] = apply(current, k, x.subarray(i * 6, i * 6 + 6)); });
                const trialCost = costOf(trial);
                if (trialCost < cost) {
                    const drop = cost - trialCost;
                    moving.forEach((k) => { current[k] = trial[k]; });
                    cost = trialCost;
                    lambda = Math.max(lambda / 10, 1e-12);
                    improved = true;
                    if (drop < 1e-14) iteration = iterations;
                    break;
                }
                lambda *= 10;
            }
            if (!improved) break;
        }
        return current;
    }

    // How far the relations are from holding.
    function tiesWorst(poses) {
        let out = 0;
        for (const tie of ties) out = Math.max(out, Math.abs(tieError(tie, poses)));
        return out;
    }

    // The largest turn any geared joint makes between two sets of poses.
    function largestTurn(from, to) {
        let out = 0;
        for (const index of geared) {
            const joint = byIndex.get(index);
            out = Math.max(out, Math.abs(wrap(turnAbout(relativeOf(to, joint)) - turnAbout(relativeOf(from, joint)))));
        }
        return out;
    }

    // New poses for every part, with the point `goal.local` of `dragged`
    // (where it was drawn) as near `goal.point` as the mates allow, and the
    // part turned to `goal.turn` (a rigid matrix) if given. `poses` are where
    // the parts are now; they aren't changed.
    function drag(poses, dragged, goal, { iterations = 15 } = {}) {
        if (still.has(dragged)) return poses.slice();
        const moving = reach(dragged);
        // The goal in even steps from where the part is now.
        const from = poses[dragged];
        const fromPoint = point(from, goal.local);
        const fromTurn = turnOf(from);
        const spin = goal.turn ? rotationVector(multiply(goal.turn, invert(fromTurn))) : null;
        const stepGoal = (fraction) => ({
            local: goal.local,
            point: fromPoint.map((v, i) => v + (goal.point[i] - v) * fraction),
            turn: spin ? multiply(motion(spin.map((v) => v * fraction), [0, 0, 0], [0, 0, 0]), fromTurn) : null,
        });
        let current = poses.slice();
        let done = 0;
        let piece = 1;
        let floor = false;
        let solves = 0;
        while (done < 1 - 1e-12) {
            // A bounded amount of work for one pointer move: past it, the
            // rest of the move is taken in one step.
            const fraction = solves > 120 ? 1 : Math.min(1, done + piece);
            solves++;
            let next = settle(current, moving, dragged, stepGoal(fraction), iterations);
            next = settle(next, moving, dragged, null, 4);
            // Too big a step for the gears: a geared joint turned so far it
            // could be read the wrong way round, or the solve settled short
            // with a relation not holding (it can't wind a gear past half a
            // turn in one go). Smaller steps, then.
            const bad = ties.length && (largestTurn(current, next) > LARGEST_TURN || tiesWorst(next) > 1e-4);
            if (bad && piece > 1 / 1024 && solves <= 120) {
                piece /= 2;
                continue;
            }
            // Taken at the smallest step anyway: stay small rather than
            // trying a bigger one that fails again.
            if (bad) floor = true;
            wind(next);
            current = next;
            done = fraction;
            if (piece < 1 && !floor) piece = Math.min(1 - done, piece * 2) || piece;
        }
        return current;
    }

    // Moves the poses back into line after something outside moved a part
    // (a joint pulled apart): the joints alone, nearest the given poses.
    function hold(poses, dragged = null) {
        const moving = dragged === null ? [...Array(parts).keys()].filter((k) => !still.has(k)) : reach(dragged);
        const next = settle(poses, moving, dragged, null, 10);
        wind(next);
        return next;
    }

    return { drag, hold, worst, reach, reset, relations: ties.length };
}

// Solves a x = b for a symmetric positive matrix (Cholesky); null if it isn't.
function solve(a, b) {
    const n = b.length;
    const l = Array.from({ length: n }, () => new Float64Array(n));
    for (let i = 0; i < n; i++) {
        for (let j = 0; j <= i; j++) {
            let sum = a[i][j];
            for (let k = 0; k < j; k++) sum -= l[i][k] * l[j][k];
            if (i === j) {
                if (!(sum > 0)) return null;
                l[i][i] = Math.sqrt(sum);
            } else {
                l[i][j] = sum / l[j][j];
            }
        }
    }
    const y = new Float64Array(n);
    for (let i = 0; i < n; i++) {
        let sum = b[i];
        for (let k = 0; k < i; k++) sum -= l[i][k] * y[k];
        y[i] = sum / l[i][i];
    }
    const x = new Float64Array(n);
    for (let i = n - 1; i >= 0; i--) {
        let sum = y[i];
        for (let k = i + 1; k < n; k++) sum -= l[k][i] * x[k];
        x[i] = sum / l[i][i];
    }
    return x;
}
