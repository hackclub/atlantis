import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { TransformControls } from 'three/addons/controls/TransformControls.js';
import { decompress } from 'fzstd';
import { readFusionFile } from './fusion_format.js';
import { createSolver } from './assembly_solver.js';
import kernels from './cad_kernels.js';

// Past this many parts moving together, a drag follows the joint tree
// instead of solving every joint on each pointer move.
const SOLVE_LIMIT = 50;

// The Fusion preview card on the review pages (root/_rv_fusion.html), laid
// out like Fusion: a browser floating over the canvas with a light bulb on
// every body, sketch and folder, a move gizmo on whatever is selected, and a
// timeline of feature icons along the bottom. Clicking a feature opens its
// parameters and settings in a dialog like Fusion's Edit Feature, and a
// sketch also lights up in the canvas. A measure tool reads lengths, radii,
// distances and angles off edges, sketch curves and their end points. The
// file holds only what Fusion last drew, so the timeline can't roll the
// design back, and it has no controls that would.

// Fusion's default Steel appearance.
const BODY = 0xa0a0a0;
const EDGE = 0x1b1f24;
// Edges with no faces behind them (wireframe), light on the dark backdrop.
const WIRE = 0xdce9f7;
const SKETCH = 0x2a7fd4;
const PICKED = 0xff8a00;
const MEASURED = 0x18b4ff;
// A body mesh's volume and centroid in its own coordinates, treating it as
// solid and evenly dense: the volume-weighted centroid of the tetrahedra its
// triangles make with the origin. That only holds for a closed mesh, so it
// also says whether any edge is used by just one triangle. Fusion tessellates
// each face on its own, so corners are matched by position to find edges.
function massOf(geometry) {
    if (geometry.userData.mass) return geometry.userData.mass;
    const position = geometry.attributes.position;
    geometry.computeBoundingSphere();
    const step = (geometry.boundingSphere.radius || 1) * 1e-5;
    const key = (k) => `${Math.round(position.getX(k) / step)},${Math.round(position.getY(k) / step)},${Math.round(position.getZ(k) / step)}`;
    const [a, b, c, cross] = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
    const centroid = new THREE.Vector3();
    const edges = new Map();
    let volume = 0;
    for (let k = 0; k + 2 < position.count; k += 3) {
        a.fromBufferAttribute(position, k);
        b.fromBufferAttribute(position, k + 1);
        c.fromBufferAttribute(position, k + 2);
        const v = a.dot(cross.crossVectors(b, c)) / 6;
        volume += v;
        centroid.addScaledVector(a.add(b).add(c), v / 4);
        const keys = [key(k), key(k + 1), key(k + 2)];
        for (let e = 0; e < 3; e++) {
            const [p, q] = [keys[e], keys[(e + 1) % 3]];
            if (p === q) continue;
            const edge = p < q ? `${p}|${q}` : `${q}|${p}`;
            edges.set(edge, (edges.get(edge) || 0) + 1);
        }
    }
    let closed = Math.abs(volume) > 1e-12;
    for (const uses of edges.values()) if (uses % 2) { closed = false; break; }
    if (closed) centroid.divideScalar(volume);
    geometry.userData.mass = { volume: Math.abs(volume), centroid, closed };
    return geometry.userData.mass;
}

// A mesh's surface area, in its own units squared.
function surfaceArea(geometry) {
    const position = geometry.attributes.position;
    const triangle = new THREE.Triangle();
    let area = 0;
    for (let k = 0; k + 2 < position.count; k += 3) {
        triangle.setFromAttributeAndIndices(position, k, k + 1, k + 2);
        area += triangle.getArea();
    }
    return area;
}

// The centre of mass of the shown bodies in `object`, in world space, or the
// centre of their bounding box if any of them isn't closed.
function centreOfMass(object) {
    const box = new THREE.Box3();
    const sum = new THREE.Vector3();
    let volume = 0;
    let closed = true;
    object.updateMatrixWorld(true);
    object.traverseVisible((mesh) => {
        if (!mesh.isMesh || !mesh.userData.body) return;
        box.expandByObject(mesh);
        const mass = massOf(mesh.geometry);
        if (!mass.closed) { closed = false; return; }
        sum.addScaledVector(mass.centroid.clone().applyMatrix4(mesh.matrixWorld), mass.volume);
        volume += mass.volume;
    });
    if (box.isEmpty()) box.setFromObject(object);
    return closed && volume > 0 ? sum.divideScalar(volume) : box.getCenter(new THREE.Vector3());
}

// Fusion's axis colours, shared by the grid, the origin and the ViewCube.
const AXIS_X = 0xe0383e;
const AXIS_Y = 0x2ea043;
const AXIS_Z = 0x2f6fe0;
const BETWEEN = 0xff3d7f;
// Section analysis paints the inside of a cut body in this colour, as
// Fusion does.
const CAP = 0xd9534f;

const mounted = new WeakSet();

// What the viewer says about the program a file comes from, and how it reads
// one. Fusion's by default; freecad_viewer.js passes FreeCAD's, whose reader
// returns the same shape of design.
export const FUSION = {
    name: 'Fusion',
    read: async (buffer) => withHistory(await readFusionFile(buffer, decompress)),
    // Fusion only saves display meshes for what was shown when the file was
    // saved; a hidden body exists only as exact geometry, which this preview
    // doesn't draw.
    hiddenNote: (label) => `${label} was hidden when saved.`,
    noTimeline: 'No timeline: this design has no history.',
    history: (count) => (count ? `${count} timeline steps` : 'no timeline'),
    featureNote: () => 'Read-only, as saved.',
};
// A Fusion file keeps its modelling kernel's undo history with the B-rep,
// and each timeline feature the state it ended on, so the shapes at any
// step are read straight from it (cad_kernels/src/brep.rs), as Fusion's own
// rollback shows them. Only a design whose bodies all sit in one component
// rolls back its bodies; the others roll back their sketches only.
function withHistory(design) {
    if (design.links?.length) return withLinks(design);
    if (design.componentHistories && design.timeline.length) return withComponentHistories(design);
    const holding = design.components.filter((component) => component.bodies.length);
    if (holding.length !== 1 || !design.timeline.length || !design.brepHistory) return design;
    const component = holding[0];
    const at = design.components.indexOf(component);
    const own = new Set(component.bodies);
    let history = null;
    design.rollback = async (count) => {
        history ||= design.brepHistory().catch((error) => { history = null; throw error; });
        const states = await history;
        if (!states) throw new Error('this file keeps no history to roll back with');
        // The state the last feature before the marker ended on; before
        // the first, none.
        const done = design.timeline.slice(0, count).map((step) => step.id).filter((id) => Number.isFinite(id) && id >= 0);
        const number = done.length ? Math.max(...done) : -Infinity;
        // A file can keep fewer states than features (the kernel merges
        // older ones); a step between two kept ones can't be shown as it was.
        if (number !== -Infinity && !states.states.includes(number)) {
            return { bodies: null, note: 'Bodies shown finished: the file skips this step.' };
        }
        return {
            bodies: (await states(number)).map((body) => ({ component: at, body })),
            replaces: (body) => own.has(body),
        };
    };
    design.rollbackLive = true;
    return design;
}

// An assembly keeps each component's history in that component's own B-rep
// file, and each timeline feature is a state of the one it changed. A
// feature's id can turn up in more than one component's history (each
// counts its own); it belongs to the one whose record comes last before
// the feature in the design.
function withComponentHistories(design) {
    let loading = null;
    design.rollback = async (count) => {
        loading ||= design.componentHistories().catch((error) => { loading = null; throw error; });
        const histories = await loading;
        if (!histories.some(Boolean)) throw new Error('this file keeps no history to roll back with');
        const sections = design.componentSections || [];
        const owner = (step) => {
            const candidates = histories.map((h, k) => (h && h.states.includes(step.id) ? k : -1)).filter((k) => k >= 0);
            if (candidates.length < 2) return candidates[0] ?? -1;
            const before = candidates.filter((k) => sections[k] >= 0 && sections[k] <= step.at);
            const pick = (list) => list.reduce((best, k) => (sections[k] > sections[best] ? k : best), list[0]);
            return before.length ? pick(before) : candidates[0];
        };
        const done = design.timeline.slice(0, count).filter((step) => Number.isFinite(step.id) && step.id >= 0);
        const bodies = [];
        const replaced = new Set();
        let kept = false;
        for (let k = 0; k < histories.length; k++) {
            const states = histories[k];
            if (!states) continue;
            const own = done.filter((step) => owner(step) === k).map((step) => step.id);
            // Before its first feature the component has no bodies yet.
            const number = own.length ? Math.max(...own) : -Infinity;
            if (number !== -Infinity && !states.states.includes(number)) {
                kept = true;
                continue;
            }
            for (const body of await states(number)) bodies.push({ component: k, body });
            for (const body of design.components[k].bodies) replaced.add(body);
        }
        return {
            bodies,
            replaces: (body) => replaced.has(body),
            note: kept ? 'Some bodies shown finished: their files skip this step.' : null,
        };
    };
    design.rollbackLive = true;
    return design;
}

// An assembly of linked designs: each rolls back along its own steps, which
// follow its insert step in the timeline, and before that step it isn't
// there at all.
function withLinks(design) {
    const parts = design.links.map((link) => {
        const own = withHistory({
            components: design.components.slice(link.first, link.first + link.count),
            timeline: link.design.timeline || [],
            brepHistory: link.design.brepHistory,
            componentHistories: link.design.componentHistories,
            componentSections: link.design.componentSections,
        });
        return { link, own, components: new Set(design.components.slice(link.first, link.first + link.count)) };
    });
    design.rollback = async (count) => {
        const done = design.timeline.slice(0, count);
        const bodies = [];
        const replaced = new Set();
        const notes = [];
        for (const [k, { link, own, components }] of parts.entries()) {
            const inserted = done.some((step) => step.link === k && !step.linked);
            const steps = done.filter((step) => step.link === k && step.linked).length;
            const mine = (body) => [...components].some((component) => component.bodies.includes(body));
            if (!inserted) {
                for (const component of components) for (const body of component.bodies) replaced.add(body);
                continue;
            }
            if (steps >= (link.design.timeline || []).length || !own.rollback) continue;
            const state = await own.rollback(steps);
            if (!state.bodies) { if (state.note) notes.push(state.note); continue; }
            for (const { component, body } of state.bodies) bodies.push({ component: component + link.first, body });
            for (const component of components) for (const body of component.bodies) if (state.replaces(body) || mine(body)) replaced.add(body);
            if (state.note) notes.push(state.note);
        }
        return { bodies, replaces: (body) => replaced.has(body), note: notes[0] || null };
    };
    design.rollbackLive = true;
    return design;
}

// Small icons in the spirit of Fusion's own timeline: solids in a pale
// steel blue, the part a feature works on in orange, directions in a deep
// blue, sketches on a white sheet and construction geometry in amber.
// Drawn here, fixed markup, never file data.
const SVG = (inner) => `<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">${inner}</svg>`;
const STEEL = 'fill="#c9d8ea" stroke="#3f6894" stroke-width=".8" stroke-linejoin="round"';
const LIGHT = 'fill="#e9f0f8" stroke="#3f6894" stroke-width=".8" stroke-linejoin="round"';
const HOT = 'fill="#f5a23a" stroke="#a85a07" stroke-width=".7" stroke-linejoin="round"';
const ARROW = 'fill="none" stroke="#1b5fb3" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"';
// A block seen from above and to the side: its top, then its two sides.
const BLOCK = (top = LIGHT) => `<path d="M2.5 6.2 8 3.7l5.5 2.5L8 8.7z" ${top}/><path d="M2.5 6.2 8 8.7v5L2.5 11.2z" ${STEEL}/><path d="M13.5 6.2 8 8.7v5l5.5-2.5z" ${STEEL}/>`;
const ICONS = {
    sketch: SVG('<rect x="1.5" y="2.5" width="11" height="11" rx=".5" fill="#fff" stroke="#1b6fc8"/><path d="M1.5 6.2h11M1.5 9.8h11M5.2 2.5v11M8.8 2.5v11" stroke="#a9cbef" stroke-width=".6"/><path d="M7.2 12.2l.9-2.5 5.4-5.4 1.6 1.6-5.4 5.4z" fill="#f5a23a" stroke="#8a4b05" stroke-width=".6"/><path d="M7.2 12.2l.9-2.5 1.6 1.6z" fill="#3b2a12"/>'),
    extrude: SVG(`<path d="M2.5 9.2 8 6.7l5.5 2.5L8 11.7z" ${HOT}/><path d="M2.5 9.2 8 11.7v2.6L2.5 11.8z" ${STEEL}/><path d="M13.5 9.2 8 11.7v2.6l5.5-2.5z" ${STEEL}/><path d="M8 8.8V1.8M5.9 3.9 8 1.8l2.1 2.1" ${ARROW}/>`),
    revolve: SVG(`<path d="M5 4.5h3.2v8.5H5z" ${HOT}/><path d="M10.5 3.2v10.6" stroke="#1b5fb3" stroke-width="1" stroke-dasharray="1.6 1.1"/><path d="M2.2 9.5a6.2 2.6 0 0 0 12 .6" ${ARROW}/><path d="M12.6 8.4l1.6 1.8-2.2.7" ${ARROW}/>`),
    hole: SVG(`${BLOCK()}<ellipse cx="8" cy="6.2" rx="2.2" ry="1" ${HOT}/><path d="M8 7.2v3.6" stroke="#a85a07" stroke-width="1" stroke-dasharray="1.2 .9"/>`),
    fillet: SVG(`<path d="M2.5 13.5V4.5h4.2a6.8 6.8 0 0 1 6.8 6.8v2.2z" ${STEEL}/><path d="M6.7 4.5a6.8 6.8 0 0 1 6.8 6.8h-2.4a4.4 4.4 0 0 0-4.4-4.4z" ${HOT}/>`),
    chamfer: SVG(`<path d="M2.5 13.5V4.5h5.5l5.5 5.5v3.5z" ${STEEL}/><path d="M8 4.5l5.5 5.5-1.8 1.8L6.2 6.3z" ${HOT}/>`),
    combine: SVG(`<path d="M1.8 2.8h7.6v7.6H1.8z" ${STEEL}/><path d="M6.6 5.6h7.6v7.6H6.6z" ${LIGHT} fill-opacity=".9"/><path d="M6.6 5.6h2.8v4.8H6.6z" ${HOT}/>`),
    move: SVG('<path d="M8 1.6v12.8M1.6 8h12.8" fill="none" stroke="#1b5fb3" stroke-width="1.3"/><path d="M8 1.2 6 3.6h4zM8 14.8l-2-2.4h4zM1.2 8l2.4-2v4zM14.8 8l-2.4-2v4z" fill="#1b5fb3"/><circle cx="8" cy="8" r="1.7" fill="#f5a23a" stroke="#a85a07" stroke-width=".6"/>'),
    moveFace: SVG(`${BLOCK(HOT)}<path d="M8 6.2V1.4M6.2 3.2 8 1.4l1.8 1.8" ${ARROW}/>`),
    offsetFaces: SVG(`${BLOCK()}<path d="M2.5 6.2 8 3.7l5.5 2.5L8 8.7z" ${HOT} transform="translate(0 -1.6)"/>`),
    split: SVG(`${BLOCK()}<path d="M1 10.5 15 5" stroke="#d0342c" stroke-width="1.4" stroke-linecap="round"/>`),
    mirror: SVG(`<path d="M1.6 3.6l4.6 2v7.2L1.6 10.8z" ${STEEL}/><path d="M14.4 3.6l-4.6 2v7.2l4.6-2z" ${HOT}/><path d="M8 1.4v13.2" stroke="#1b5fb3" stroke-width="1" stroke-dasharray="1.6 1.1"/>`),
    pattern: SVG(`<g ${STEEL}><rect x="1.5" y="1.5" width="5" height="5"/><rect x="9.5" y="1.5" width="5" height="5"/><rect x="1.5" y="9.5" width="5" height="5"/></g><rect x="9.5" y="9.5" width="5" height="5" ${HOT}/>`),
    shell: SVG(`<path d="M2.5 4.5h11v9h-11z" ${STEEL}/><path d="M4.3 4.5v7.2h7.4V4.5" fill="#fff4e2" stroke="#a85a07" stroke-width=".8"/>`),
    sweep: SVG(`<path d="M2 13c1.5-6 7-9.5 12-10" fill="none" stroke="#1b5fb3" stroke-width="1" stroke-dasharray="1.6 1.1"/><path d="M1.8 11.4l2.6-.8.8 2.6-2.6.8z" ${HOT}/><path d="M3.6 12.6c1.6-5.2 6.4-8.4 10.6-8.8" fill="none" stroke="#3f6894" stroke-width="2.6" stroke-linecap="round"/>`),
    loft: SVG(`<path d="M2.5 12.5h5l4-8h-3z" ${STEEL}/><path d="M2 12.2h6l-.6 1.6H1.4z" ${HOT}/><path d="M8.6 4.2h3.8l-.5 1.2H8.1z" ${HOT}/>`),
    draft: SVG(`<path d="M3.5 13.5 5.5 3.5h5l2 10z" ${STEEL}/><path d="M10.5 3.5l2 10h-2.2l-1.9-10z" ${HOT}/>`),
    scale: SVG(`<rect x="1.5" y="7.5" width="5" height="5" ${STEEL}/><rect x="1.5" y="2.5" width="10" height="10" fill="none" stroke="#3f6894" stroke-width=".8" stroke-dasharray="1.4 1"/><path d="M7.2 6.8 12.8 1.6M10.2 1.6h2.6v2.6" ${ARROW}/>`),
    emboss: SVG(`${BLOCK()}<path d="M5.6 5.4h4.8M8 5.4v2.4" stroke="#a85a07" stroke-width="1.6" stroke-linecap="round"/>`),
    deleteFace: SVG(`${BLOCK()}<path d="M5.8 4.6l4.4 3.2M10.2 4.6 5.8 7.8" stroke="#d0342c" stroke-width="1.4" stroke-linecap="round"/>`),
    primitive: SVG('<circle cx="8" cy="8" r="5.8" fill="#c9d8ea" stroke="#3f6894" stroke-width=".8"/><ellipse cx="8" cy="8" rx="5.8" ry="2" fill="none" stroke="#3f6894" stroke-width=".6"/><ellipse cx="6.2" cy="5.8" rx="1.8" ry="1.2" fill="#f5a23a" fill-opacity=".85"/>'),
    base: SVG('<path d="M2.5 6.2 8 3.7l5.5 2.5v5L8 13.7l-5.5-2.5z" fill="#d6dde5" stroke="#5b6570" stroke-width=".8" stroke-linejoin="round"/><path d="M2.5 6.2 8 8.7l5.5-2.5M8 8.7v5M5.2 5l5.5 2.4M5.2 10.2 8 8.7l2.8 1.5" fill="none" stroke="#5b6570" stroke-width=".6"/>'),
    component: SVG(`<rect x="1.5" y="4" width="8" height="8" rx=".8" ${STEEL}/><rect x="6.5" y="1.5" width="8" height="8" rx=".8" ${LIGHT}/><path d="M9 4.5h3M9 6.5h3" stroke="#3f6894" stroke-width=".8"/><path d="M10.5 10.5v4M8.5 12.5h4" stroke="#1b5fb3" stroke-width="1.4" stroke-linecap="round"/>`),
    joint: SVG(`<path d="M1.5 9.5h5v5h-5z" ${STEEL}/><path d="M9.5 1.5h5v5h-5z" ${LIGHT}/><circle cx="8" cy="8" r="2.6" fill="#fff" stroke="#1b5fb3" stroke-width="1.2"/><circle cx="8" cy="8" r=".9" fill="#1b5fb3"/>`),
    jointOrigin: SVG('<circle cx="8" cy="8" r="5" fill="#fff" stroke="#1b5fb3" stroke-width="1.1"/><path d="M8 3v10M3 8h10" stroke="#1b5fb3" stroke-width=".8"/><circle cx="8" cy="8" r="1.4" fill="#f5a23a" stroke="#a85a07" stroke-width=".5"/>'),
    motion: SVG(`<circle cx="5" cy="9.5" r="3.4" ${STEEL}/><circle cx="11.5" cy="5" r="2.6" ${LIGHT}/><path d="M7.6 7.2l2-1.4" stroke="#1b5fb3" stroke-width="1.4" stroke-linecap="round"/>`),
    canvas: SVG('<rect x="1.5" y="2.5" width="13" height="11" rx=".8" fill="#fff" stroke="#1b6fc8"/><path d="M2.5 12l4-4.5 3 3 2-2 2.5 3.5z" fill="#a9cbef" stroke="#1b6fc8" stroke-width=".6"/><circle cx="11" cy="5.5" r="1.2" fill="#f5a23a"/>'),
    plane: SVG('<path d="M1.5 11l4-6.5h9l-4 6.5z" fill="#f7cd77" fill-opacity=".9" stroke="#b86e0b" stroke-width=".9" stroke-linejoin="round"/>'),
    other: SVG(BLOCK()),
};
const BODY_ICON = SVG('<path d="M2.5 5L8 2.5 13.5 5v6L8 13.5 2.5 11z" fill="#c3cad2" stroke="#5b6570" stroke-width=".8"/><path d="M2.5 5L8 7.5 13.5 5M8 7.5v6" fill="none" stroke="#5b6570" stroke-width=".8"/>');
const ORIGIN_ICON = SVG('<path d="M3 13V3M3 13h10M3 13l6-4" fill="none" stroke="#5b6570" stroke-width="1.2"/><path d="M3 3l-1.5 2h3zM13 13l-2-1.5v3z" fill="#5b6570"/>');
const VIEW_ICON = SVG('<rect x="1.5" y="3.5" width="9" height="9" rx="1" fill="#e3effb" stroke="#2f7fd1"/><path d="M10.5 6.5l4-2v7l-4-2z" fill="#9cc3ea" stroke="#2f7fd1" stroke-width=".8"/>');
const SETTING_ICON = SVG('<circle cx="8" cy="8" r="3" fill="none" stroke="#5b6570" stroke-width="1.4"/><path d="M8 1.5v2.5M8 12v2.5M1.5 8H4M12 8h2.5M3.4 3.4l1.8 1.8M10.8 10.8l1.8 1.8M3.4 12.6l1.8-1.8M10.8 5.2l1.8-1.8" stroke="#5b6570" stroke-width="1.3"/>');
const HOME_ICON = SVG('<path d="M2 8.2L8 2.8l6 5.4M4 7v6.5h3v-4h2v4h3V7" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>');
const FOLDER_ICON = SVG('<path d="M1.5 4h5l1.3 1.5h6.7v8h-13z" fill="#f3c759" stroke="#a07a17" stroke-width=".8"/>');
const COMPONENT_ICON = SVG('<rect x="2" y="2.5" width="12" height="11" rx="1" fill="#fff" stroke="#5b6570"/><path d="M2 5.5h12" stroke="#5b6570"/><rect x="4.5" y="7.5" width="7" height="4" fill="#c3cad2" stroke="#5b6570" stroke-width=".7"/>');
const BULB = SVG('<path class="bulb-glass" d="M8 1.8a4.2 4.2 0 0 0-2.4 7.6c.5.4.7.9.7 1.4v.7h3.4v-.7c0-.5.2-1 .7-1.4A4.2 4.2 0 0 0 8 1.8z"/><path d="M6.3 13h3.4M6.8 14.6h2.4" stroke="#6b737c" stroke-width="1.1"/>');
const INFO_ICON = SVG('<circle cx="8" cy="8" r="6.2" fill="none" stroke="currentColor" stroke-width="1.2"/><path d="M8 7v4.5" stroke="currentColor" stroke-width="1.5"/><circle cx="8" cy="4.9" r=".95" fill="currentColor"/>');
const PICTURE_ICON = SVG('<rect x="1.5" y="2.5" width="13" height="11" rx="1" fill="#e3effb" stroke="#2f7fd1"/><path d="M2.5 12l4-4.5 3 3 2-2 2.5 3.5z" fill="#9cc3ea" stroke="#2f7fd1" stroke-width=".6"/><circle cx="11" cy="5.5" r="1.2" fill="#f2a93b"/>');
const PLANE = 0xf2a93b;
const CARET = SVG('<path d="M5.5 4l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.5"/>');

// Fusion names a feature after its type in the user's language, so the type
// is read from the name. The common languages are covered; the rest get the
// generic icon.
const KINDS = [
    ['sketch', /sketch|schizzo|skizze|esquisse|croquis|boceto|esbo|szkic/],
    ['extrude', /extru|estrus|wyci/],
    ['revolve', /revol|rivolu|rotation|drehen/],
    ['hole', /hole|forat|bohr|per[cç]age|trou|agujero|furo|otw/],
    ['fillet', /fillet|raccord|verrund|cong[ée]|empalme|arredond|zaokr/],
    ['chamfer', /chamfer|smuss|fase|chanfr|chafl/],
    ['combine', /combin|kombin|po[lł][aą]cz/],
    ['moveFace', /^moveface/],
    ['offsetFaces', /offsetface|pressp|press pull/],
    ['deleteFace', /deleteface|^delete/],
    ['jointOrigin', /jointorigin/],
    ['joint', /joint|as-built|assemble|rigid/],
    ['motion', /motionlink|motion/],
    ['move', /move|sposta|verschieb|d[ée]plac|mover|przesu/],
    ['split', /split|divid|teil|scinder|divis|podzi/],
    ['mirror', /mirror|specchi|spiegel|sym[ée]tr|simetr|lustr/],
    ['pattern', /pattern|serie|muster|r[ée]seau|patr[oó]n|padr[aã]o|szyk/],
    ['shell', /shell|gusci|wandung|coque|vaciado|casca|skorup/],
    ['sweep', /sweep|ausf[uü]hr|balay|barrido|varred/],
    ['loft', /loft|erhebung|lissage|solevaci|transi/],
    ['draft', /draft|formschr|d[ée]pouille|desmold|sformo/],
    ['scale', /scale|skalier|[ée]chelle|escala|scala/],
    ['emboss', /emboss|pr[aä]g|bossel|relieve/],
    ['primitive', /primitive|^sphere|^box$|^cylinder|^torus|^coil/],
    ['base', /base ?feature|basisel|fonction de base/],
    ['component', /createcomponent|^component/],
    ['canvas', /canvas|decal|leinwand|toile|lienzo/],
    // A construction plane ("WorkPlane1" in the file).
    ['plane', /^(work|construction)?plane$|^ebene$|^piano$|^plan$|^plano$/],
];

const TITLES = {
    sketch: 'Sketch', extrude: 'Extrude', revolve: 'Revolve', hole: 'Hole', fillet: 'Fillet', chamfer: 'Chamfer',
    combine: 'Combine', move: 'Move/Copy', moveFace: 'Move Face', offsetFaces: 'Offset Faces', deleteFace: 'Delete Face',
    split: 'Split', mirror: 'Mirror', pattern: 'Pattern', shell: 'Shell', sweep: 'Sweep', loft: 'Loft', draft: 'Draft',
    scale: 'Scale', emboss: 'Emboss', primitive: 'Primitive', base: 'Base Feature', component: 'New Component',
    joint: 'Joint', jointOrigin: 'Joint Origin', motion: 'Motion Link', canvas: 'Canvas', plane: 'Construction Plane',
    other: 'Feature',
};

const ROLES = {
    AlongDistance: 'Distance', TaperAngle: 'Taper Angle', HoleDiameter: 'Diameter', HoleDepth: 'Depth', TipAngle: 'Tip Angle',
    countU: 'Quantity', CountV: 'Quantity (direction 2)', uSpaceDistance: 'Distance', vSpaceDistance: 'Distance (direction 2)',
    ProfileOffset: 'Offset',
};

// A parameter's role as Fusion's dialogs label it.
function roleLabel(role) {
    if (ROLES[role]) return ROLES[role];
    const pattern = role.match(/^([RC])-Pattern(\d+)-([uv])(Count|Distance)$/);
    if (pattern) {
        const what = pattern[4] === 'Count' ? 'Quantity' : 'Distance';
        return `${pattern[1] === 'R' ? 'Rectangular' : 'Circular'} Pattern ${pattern[2]}: ${what}${pattern[3] === 'v' ? ' (direction 2)' : ''}`;
    }
    const text = role.match(/^Text(\d+)-(\w+)$/);
    if (text) return `Text ${text[1]}: ${text[2]}`;
    return role.replace(/([a-z])([A-Z])/g, '$1 $2').replace(/-(\d+)$/, ' $1');
}

function kindOf(name) {
    const lower = name.toLowerCase().replace(/\d+$/, '');
    return (KINDS.find(([, pattern]) => pattern.test(lower)) || ['other'])[0];
}

function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

// Toolbar and menu icons: thin strokes in the text colour, so they follow
// the button's state and the light and dark themes.
const LINE = (d, extra = '') => SVG(`<path d="${d}" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>${extra}`);
// The history marker's buttons, drawn like the timeline's playback controls.
const PLAY_ICONS = {
    first: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 3v10M12.5 3.5 6 8l6.5 4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
    back: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M11 3.5 4.5 8l6.5 4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
    forward: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5 11.5 8 5 12.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
    last: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M12 3v10M3.5 3.5 10 8l-6.5 4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
};
const TOOL_ICONS = {
    move: LINE('M8 2v12M2 8h12M6 4l2-2 2 2M6 12l2 2 2-2M4 6L2 8l2 2M12 6l2 2-2 2'),
    rotate: LINE('M13 8a5 5 0 1 1-1.6-3.7M13.2 2.6v2.6h-2.6'),
    isolate: LINE('M8 2.5v2M8 11.5v2M2.5 8h2M11.5 8h2', '<circle cx="8" cy="8" r="4.2" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="8" cy="8" r="1.4" fill="currentColor"/>'),
    reset: LINE('M3 3.5v3.5h3.5M3.4 7a5 5 0 1 1 .9 4.3'),
    fit: LINE('M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10'),
    projection: LINE('M8 2l5.5 3v6L8 14l-5.5-3V5zM2.5 5L8 8l5.5-3M8 8v6'),
    up: LINE('M8 13.5V2.5M4.5 6L8 2.5 11.5 6'),
    display: SVG('<circle cx="8" cy="8" r="5.5" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M8 2.5a5.5 5.5 0 0 1 0 11z" fill="currentColor"/>'),
    inspect: LINE('M10.2 10.2L14 14', '<circle cx="6.8" cy="6.8" r="4.3" fill="none" stroke="currentColor" stroke-width="1.3"/>'),
    full: LINE('M2.5 6V2.5H6M2.5 2.5l3.5 3.5M10 2.5h3.5V6M13.5 2.5L10 6M13.5 10v3.5H10M13.5 13.5L10 10M6 13.5H2.5V10M2.5 13.5L6 10'),
    exit: LINE('M6 2.5V6H2.5M6 6L2.5 2.5M10 2.5V6h3.5M10 6l3.5-3.5M10 13.5V10h3.5M10 10l3.5 3.5M6 13.5V10H2.5M6 10l-3.5 3.5'),
    section: LINE('M2.5 4.5L8 2l5.5 2.5v7L8 14l-5.5-2.5zM2 10l12-4', ''),
    overhang: LINE('M2.5 13.5h6L13.5 5.5M8.5 13.5a3 3 0 0 1 1.7-2.6'),
    explode: LINE('M2.5 2.5h4v4h-4zM9.5 2.5h4v4h-4zM2.5 9.5h4v4h-4zM9.5 9.5h4v4h-4z'),
    list: LINE('M5.5 4h8M5.5 8h8M5.5 12h8', '<circle cx="2.8" cy="4" r=".9" fill="currentColor"/><circle cx="2.8" cy="8" r=".9" fill="currentColor"/><circle cx="2.8" cy="12" r=".9" fill="currentColor"/>'),
    capture: LINE('M2.5 5.5h2.2l1.2-1.8h4.2l1.2 1.8h2.2v7h-11z', '<circle cx="8" cy="9" r="2.2" fill="none" stroke="currentColor" stroke-width="1.3"/>'),
};

// Gives a toolbar button or menu item an icon before its words and, where
// it has one, its keyboard shortcut as a keycap after them, as the review
// page's own buttons show theirs.
function decorate(node, icon, key = '') {
    if (!node || node.querySelector('.rv-fusion-label')) return node;
    const words = node.textContent.trim();
    node.textContent = '';
    if (icon) node.append(Object.assign(el('span', 'rv-fusion-icon'), { innerHTML: icon }));
    node.append(el('span', 'rv-fusion-label', words));
    if (key) {
        node.append(Object.assign(el('kbd', '', key), { ariaHidden: 'true' }));
        node.setAttribute('aria-keyshortcuts', key);
    }
    return node;
}
const relabel = (node, words) => { (node.querySelector('.rv-fusion-label') || node).textContent = words; };

// Sets a line's text; one that ends in an ellipsis is work under way, so
// the line shows a spinner with it.
export function showText(node, text) {
    node.textContent = text || '';
    node.classList.toggle('is-busy', /…$/.test(text || ''));
}
const reicon = (node, icon) => { const slot = node.querySelector('.rv-fusion-icon'); if (slot) slot.innerHTML = icon; };

function button(className, html, title) {
    const node = el('button', className);
    node.type = 'button';
    node.innerHTML = html;
    node.title = title;
    node.setAttribute('aria-label', title);
    return node;
}

function megabytes(bytes) {
    return `${(bytes / 1048576).toFixed(1)} MB`;
}

export async function download(url, status) {
    const response = await fetch(url, { credentials: 'same-origin' });
    if (!response.ok) throw new Error(`the file couldn't be fetched (${response.status})`);
    const total = Number(response.headers.get('Content-Length')) || 0;
    if (!response.body) return response.arrayBuffer();
    const reader = response.body.getReader();
    const chunks = [];
    let received = 0;
    // The size shows as soon as it is known, then how much has come.
    status(`Downloading ${megabytes(received)}${total ? ` of ${megabytes(total)}` : ''}…`);
    for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        received += value.length;
        status(`Downloading ${megabytes(received)}${total ? ` of ${megabytes(total)}` : ''}…`);
    }
    const bytes = new Uint8Array(received);
    let at = 0;
    for (const chunk of chunks) { bytes.set(chunk, at); at += chunk.length; }
    return bytes.buffer;
}

function bodyObject(body, label) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(body.triangles, 3));
    const hasNormals = body.normals && body.normals.some((value) => value !== 0);
    if (hasNormals) geometry.setAttribute('normal', new THREE.BufferAttribute(body.normals, 3));
    else geometry.computeVertexNormals();
    // The appearance colour Fusion paints it with (sRGB), one per vertex when
    // faces have their own; Fusion's default steel grey otherwise.
    const color = new THREE.Color(BODY);
    if (body.color) color.setRGB(...body.color, THREE.SRGBColorSpace);
    if (body.colors) {
        const linear = new Float32Array(body.colors.length);
        const c = new THREE.Color();
        for (let k = 0; k < linear.length; k += 3) {
            c.setRGB(body.colors[k], body.colors[k + 1], body.colors[k + 2], THREE.SRGBColorSpace);
            linear[k] = c.r; linear[k + 1] = c.g; linear[k + 2] = c.b;
        }
        geometry.setAttribute('color', new THREE.BufferAttribute(linear, 3));
    }
    geometry.userData = {};
    const group = new THREE.Group();
    const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({
        color: body.colors ? 0xffffff : color, vertexColors: Boolean(body.colors),
        metalness: 0.1, roughness: 0.6, side: THREE.DoubleSide,
        // Pushed back a little so the edges drawn on its faces stay visible.
        polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1,
        // A see-through appearance (glass, clear plastic), where the file
        // gives one.
        ...(typeof body.opacity === 'number' && body.opacity < 0.99
            ? { transparent: true, opacity: Math.max(0.15, body.opacity), depthWrite: false } : {}),
    }));
    mesh.userData = { body: true, source: body, faceStarts: body.faceStarts, surfaces: body.faceSurfaces || null, label: `Face of ${label}` };
    group.add(mesh);
    if (body.edges) {
        const edges = new THREE.BufferGeometry();
        edges.setAttribute('position', new THREE.BufferAttribute(body.edges, 3));
        const line = new THREE.LineSegments(edges, new THREE.LineBasicMaterial({ color: EDGE }));
        line.userData = { starts: body.edgeStarts, label: `Edge of ${label}` };
        group.add(line);
    }
    return group;
}

function sketchObject(sketch, label) {
    if (!sketch.lines) return new THREE.Group();
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(sketch.lines, 3));
    const line = new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ color: sketch.color ?? SKETCH }));
    line.userData = { starts: sketch.lineStarts, label: `Curve in ${label}` };
    return line;
}

// A plane known only by where it lies (`origin`, `normal` and `x`, as Onshape
// and FreeCAD give it) as a quad to draw, a little bigger than the design and
// level with its middle.
function planeQuad(plane, box) {
    const normal = new THREE.Vector3(...plane.normal).normalize();
    const across = new THREE.Vector3(...plane.x);
    across.addScaledVector(normal, -across.dot(normal)).normalize();
    const up = normal.clone().cross(across);
    const origin = new THREE.Vector3(...plane.origin);
    const middle = box.isEmpty() ? origin.clone() : box.getCenter(new THREE.Vector3());
    middle.addScaledVector(normal, origin.clone().sub(middle).dot(normal));
    const half = (box.isEmpty() ? 2 : box.getSize(new THREE.Vector3()).length()) * 0.4;
    const corner = (a, b) => middle.clone().addScaledVector(across, a * half).addScaledVector(up, b * half).toArray();
    const [a, b, c, d] = [corner(-1, -1), corner(1, -1), corner(1, 1), corner(-1, 1)];
    return {
        name: plane.name,
        fill: new Float32Array([...a, ...b, ...c, ...a, ...c, ...d]),
        outline: new Float32Array([...a, ...b, ...b, ...c, ...c, ...d, ...d, ...a]),
    };
}

// The plane a list of points (x, y, z, x, y, z, ...) lies in, as a point and
// a normal, or null when they don't share one or all line up.
function planeThrough(values) {
    const at = (k, out) => out.fromArray(values, k);
    if (!values || values.length < 9) return null;
    const first = at(0, new THREE.Vector3());
    const p = new THREE.Vector3();
    const far = new THREE.Vector3();
    let reach = 0;
    let size = first.length();
    for (let k = 3; k < values.length; k += 3) {
        const d = at(k, p).distanceTo(first);
        size = Math.max(size, p.length());
        if (d > reach) { reach = d; far.copy(p); }
    }
    if (!reach) return null;
    const along = far.sub(first).divideScalar(reach);
    const normal = new THREE.Vector3();
    const cross = new THREE.Vector3();
    let wide = 0;
    for (let k = 3; k < values.length; k += 3) {
        const d = cross.crossVectors(along, at(k, p).sub(first)).length();
        if (d > wide) { wide = d; normal.copy(cross); }
    }
    // Within what the coordinates' own rounding allows.
    const near = Math.max(reach * 1e-4, size * 1e-6);
    if (wide <= near * 10) return null;
    normal.divideScalar(wide);
    for (let k = 3; k < values.length; k += 3) if (Math.abs(at(k, p).sub(first).dot(normal)) > near) return null;
    return { point: first, normal };
}

// A construction plane as Fusion draws it: a see-through orange quad and its
// outline, which can be measured like an edge.
function planeObject(plane) {
    const group = new THREE.Group();
    const fill = new THREE.BufferGeometry();
    fill.setAttribute('position', new THREE.BufferAttribute(plane.fill, 3));
    group.add(new THREE.Mesh(fill, new THREE.MeshBasicMaterial({
        color: PLANE, transparent: true, opacity: 0.22, side: THREE.DoubleSide, depthWrite: false,
    })));
    if (plane.outline) {
        const outline = new THREE.BufferGeometry();
        outline.setAttribute('position', new THREE.BufferAttribute(plane.outline, 3));
        const line = new THREE.LineSegments(outline, new THREE.LineBasicMaterial({ color: PLANE }));
        line.userData = { starts: new Uint32Array([0]), label: `Edge of ${plane.name || 'a construction plane'}` };
        group.add(line);
    }
    return group;
}

// Thousands with commas, as Fusion's Properties dialog shows them.
function grouped(value, digits) {
    return value.toLocaleString('en', { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

// ---- measuring: geometry helpers, all in the design's own coordinates ----

// The centre of the circle through three points, or null when they line up.
function circumcenter(a, b, c) {
    const ab = b.clone().sub(a);
    const ac = c.clone().sub(a);
    const n = ab.clone().cross(ac);
    if (n.lengthSq() < 1e-10 * ab.lengthSq() * ac.lengthSq()) return null;
    const sum = n.clone().cross(ab).multiplyScalar(ac.lengthSq()).add(ac.clone().cross(n).multiplyScalar(ab.lengthSq()));
    return a.clone().add(sum.divideScalar(2 * n.lengthSq()));
}

// What one picked curve is: a line, a circle, an arc or a free curve, with
// the sizes Fusion's Measure shows for each. Fusion draws curves as short
// straight pieces, so circles and arcs are recognised by fitting a circle.
function describeCurve(segments) {
    const points = [segments[0][0], ...segments.map((segment) => segment[1])];
    const length = segments.reduce((total, [a, b]) => total + a.distanceTo(b), 0);
    const first = points[0];
    const last = points[points.length - 1];
    const span = first.distanceTo(last);
    const line = new THREE.Line3(first, last);
    const near = Math.max(length * 2e-3, 1e-6);
    if (span > near && points.every((p) => line.closestPointToPoint(p, false, new THREE.Vector3()).distanceTo(p) < near)) {
        return { type: 'Line', length: span, direction: last.clone().sub(first).normalize() };
    }
    if (points.length >= 4) {
        const n = points.length - 1;
        const closed = span < near;
        const center = closed
            ? circumcenter(points[0], points[Math.floor(n / 3)], points[Math.floor((2 * n) / 3)])
            : circumcenter(first, points[Math.floor(n / 2)], last);
        const radius = center && center.distanceTo(first);
        if (center && points.every((p) => Math.abs(p.distanceTo(center) - radius) < radius * 0.01)) {
            if (closed) return { type: 'Circle', radius, center, length: 2 * Math.PI * radius };
            let angle = 0;
            for (let k = 0; k < n; k++) angle += points[k].clone().sub(center).angleTo(points[k + 1].clone().sub(center));
            return { type: 'Arc', radius, center, angle, length: angle * radius };
        }
    }
    return { type: 'Curve', length };
}

// The closest points of two picks, worked out in the WebAssembly module
// (cad_kernels.js).
function closestBetween(one, two) {
    const xyz = (v) => [v.x, v.y, v.z];
    const flat = (pick) => ({
        triangles: (pick.triangles || []).map((t) => [xyz(t.a), xyz(t.b), xyz(t.c)]),
        segments: pick.segments.map(([a, b]) => [xyz(a), xyz(b)]),
    });
    const found = kernels.closestBetween(flat(one), flat(two));
    if (!found) return { gap: 0, pair: [new THREE.Vector3(), new THREE.Vector3()] };
    return { gap: found.gap, pair: found.pair.map((p) => new THREE.Vector3(...p)) };
}

// The unit most of the design's parameters use, for showing measurements.
// Fusion stores lengths in centimetres.
function designUnit(timeline, fallback = 'mm') {
    const counts = { mm: 0, cm: 0, in: 0 };
    if (!timeline) return fallback;
    for (const step of timeline) {
        for (const parameter of step.parameters) {
            const unit = parameter.expression.trim().match(/(mm|cm|in)$/);
            if (unit) counts[unit[1]]++;
        }
    }
    // No parameter says: the unit the file itself gives, if any.
    if (!counts.mm && !counts.cm && !counts.in) return fallback;
    return Object.keys(counts).reduce((a, b) => (counts[b] > counts[a] ? b : a), 'mm');
}

// Measurements are always shown in millimetres, whatever the design's unit.
// Fusion stores geometry in centimetres, so an inch design converts as well.
function lengthText(centimetres) {
    return `${(centimetres * 10).toFixed(2)} mm`;
}

// ---- feature settings ----

// The settings a feature's dialog shows besides its numbers. The extrude
// operation is read from the file; the rest follow from which parameters the
// feature saved, the way Fusion only saves a parameter a setting needs.
function settingsOf(step, kind) {
    const roles = step.parameters.map((parameter) => parameter.role);
    const has = (pattern) => roles.some((role) => pattern.test(role));
    const distances = step.parameters.filter((parameter) => parameter.role === 'AlongDistance');
    const out = [];
    if (kind === 'extrude' || distances.length) {
        out.push(['Type', has(/WallThickness/) ? 'Thin' : 'Solid']);
        out.push(['Start', has(/^ProfileOffset$/) ? 'Offset' : 'Profile Plane']);
        if (distances.length > 1) {
            out.push(['Direction', 'Two Sides']);
        } else if (distances.length) {
            out.push(['Direction', distances[0].expression.trim().startsWith('-') ? 'One Side (flipped)' : 'One Side']);
        }
        out.push(['Extent', distances.length ? 'Distance' : 'To Object or All']);
        if (step.operation) out.push(['Operation', step.operation]);
    } else if (kind === 'hole' || has(/^HoleDiameter$/)) {
        out.push(['Hole Type', 'Simple']);
        out.push(['Extent', has(/^HoleDepth$/) ? 'Distance' : 'All or To Object']);
        out.push(['Drill Point', has(/^TipAngle$/) ? 'Angle' : 'Flat']);
    } else if (kind === 'fillet' || has(/^Radius$/)) {
        const sets = roles.filter((role) => role === 'Radius').length;
        out.push(['Type', 'Fillet']);
        out.push(['Radius Type', 'Constant']);
        if (sets > 1) out.push(['Edge Sets', String(sets)]);
    } else if (kind === 'chamfer') {
        out.push(['Chamfer Type', has(/^Distance 2$/) ? 'Two Distances' : has(/Angle/) ? 'Distance and Angle' : 'Equal Distance']);
    } else if (kind === 'pattern' || has(/^countU$/i)) {
        if (has(/^CountV$/)) {
            out.push(['Pattern Type', 'Rectangular']);
            out.push(['Directions', 'Two']);
        } else if (has(/mirror/i) || kind === 'mirror') {
            out.push(['Pattern Type', 'Mirror']);
        }
    }
    return out;
}

function byNumber(a, b) {
    return (a.name || '').localeCompare(b.name || '', undefined, { numeric: true });
}

// One browser entry: a caret when it has children, a light bulb when it can
// be shown and hidden, its icon and its name. Returns the entry and the list
// its children go in.
function entry({ label, icon, object = null, onChange = null, onSelect = null, selectTitle = null, open = true, off = false, offTitle = '', note = null }) {
    const item = el('li', 'rv-fusion-node');
    const row = el('div', 'rv-fusion-row');
    const children = el('ul', 'rv-fusion-children');
    const caret = button('rv-fusion-caret', CARET, open ? `Collapse ${label}` : `Expand ${label}`);
    caret.addEventListener('click', () => {
        const isOpen = item.classList.toggle('is-open');
        caret.title = `${isOpen ? 'Collapse' : 'Expand'} ${label}`;
        caret.setAttribute('aria-label', caret.title);
    });
    item.classList.toggle('is-open', open);
    row.append(caret);

    // Puts the bulb right after something else showed or hid the object.
    let sync = () => {};
    if (object) {
        const bulb = button('rv-fusion-bulb', BULB, '');
        sync = () => {
            bulb.setAttribute('aria-pressed', String(object.visible));
            bulb.title = `${object.visible ? 'Hide' : 'Show'} ${label}`;
            bulb.setAttribute('aria-label', bulb.title);
            item.classList.toggle('is-off', !object.visible);
        };
        bulb.addEventListener('click', () => { object.visible = !object.visible; sync(); onChange(); });
        sync();
        row.append(bulb);
    } else if (off) {
        // A body the file has no preview of (see FUSION.hiddenNote). Say so
        // instead of offering a dead bulb.
        item.classList.add('is-off', 'is-unavailable');
        row.title = offTitle;
        row.append(el('span', 'rv-fusion-bulb-gap'));
        note = 'hidden in file';
    } else {
        row.append(el('span', 'rv-fusion-bulb-gap'));
    }
    const glyph = el('span', 'rv-fusion-icon');
    glyph.innerHTML = icon;
    const name = el('span', 'rv-fusion-name', label);
    if (onSelect) {
        name.classList.add('is-selectable');
        name.title = selectTitle || `Select ${label} to move it`;
        name.addEventListener('click', onSelect);
    }
    row.append(glyph, name);
    if (note !== null) row.append(el('span', 'rv-fusion-count', note));
    item.append(row, children);
    return { item, row, children, sync };
}

function setLeaf(node) {
    node.item.classList.add('is-leaf');
    return node;
}

// Starts the viewer in `card`. `app` says what program the file is from and
// how to read it (Fusion's by default); `app.load` fetches the file, the
// card's data-fusion-url unless it says otherwise. Returns a handle whose
// destroy() takes the viewer down again, for a card that shows one file
// after another (the zip pane).
export function init(card, app = FUSION) {
    if (mounted.has(card)) return null;
    mounted.add(card);
    // Everything to undo when the viewer goes: listeners on the document,
    // renderers (browsers allow only a few WebGL contexts), observers.
    const stop = new AbortController();
    const cleanups = [];
    let destroyed = false;
    const handle = {
        destroy() {
            if (destroyed) return;
            destroyed = true;
            stop.abort();
            cleanups.forEach((step) => step());
            document.documentElement.classList.remove('rv-fusion-locked');
        },
    };

    const frame = card.querySelector('.rv-fusion');
    const stage = card.querySelector('[data-fusion-stage]');
    const statusLine = card.querySelector('[data-fusion-status]');
    const summary = card.querySelector('[data-fusion-summary]');
    const dialog = card.querySelector('[data-fusion-dialog]');
    const status = (text) => { statusLine.hidden = !text; showText(statusLine, text); };
    // Escape closes what is open, innermost first; each layer adds itself.
    const escapes = [];

    // The full-page switch works before the design has loaded.
    const fullButton = decorate(card.querySelector('[data-fusion-full]'), TOOL_ICONS.full, 'F');
    // The other toolbar buttons get theirs here too, once each.
    const tools0 = card.querySelector('[data-fusion-tools]');
    if (tools0 && !tools0.dataset.decorated) {
        tools0.dataset.decorated = '1';
        const pick = (selector) => tools0.querySelector(selector);
        decorate(pick('[data-fusion-mode="translate"]'), TOOL_ICONS.move);
        decorate(pick('[data-fusion-mode="rotate"]'), TOOL_ICONS.rotate);
        decorate(pick('[data-fusion-isolate]'), TOOL_ICONS.isolate, 'I');
        decorate(pick('[data-fusion-reset]'), TOOL_ICONS.reset);
        decorate(pick('[data-fusion-fit]'), TOOL_ICONS.fit);
        decorate(pick('[data-fusion-projection]'), TOOL_ICONS.projection);
        decorate(pick('[data-fusion-up]'), TOOL_ICONS.up);
        const [display, inspect] = tools0.querySelectorAll('[data-fusion-menu-button]');
        if (display) decorate(display, TOOL_ICONS.display);
        if (inspect) decorate(inspect, TOOL_ICONS.inspect);
    }
    const setFull = (on) => {
        frame.classList.toggle('is-fullpage', on);
        document.documentElement.classList.toggle('rv-fusion-locked', on);
        relabel(fullButton, on ? 'Exit full page' : 'Full page');
        reicon(fullButton, on ? TOOL_ICONS.exit : TOOL_ICONS.full);
        fullButton.setAttribute('aria-pressed', String(on));
    };
    fullButton.addEventListener('click', () => setFull(!frame.classList.contains('is-fullpage')));
    // F toggles full page while the pointer is over the viewer, or while
    // keyboard focus is in it, so it never fires for a key typed elsewhere
    // on the page. Focus left behind by a click doesn't count (until Tab
    // moves it): after clicking Fit and moving away, S should still skip.
    let clicked = false;
    frame.addEventListener('pointerdown', () => { clicked = true; }, { signal: stop.signal });
    document.addEventListener('keydown', (event) => { if (event.key === 'Tab') clicked = false; }, { capture: true, signal: stop.signal });
    const viewerKeys = () => frame.matches(':hover') || frame.classList.contains('is-fullpage')
        || (!clicked && frame.contains(document.activeElement));
    document.addEventListener('keydown', (event) => {
        if (event.key.toLowerCase() !== 'f' || event.metaKey || event.ctrlKey || event.altKey || event.repeat) return;
        if (/^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName) || event.target.isContentEditable) return;
        if (!viewerKeys()) return;
        event.preventDefault();
        event.stopPropagation();
        setFull(!frame.classList.contains('is-fullpage'));
    }, { capture: true, signal: stop.signal });
    escapes.push(() => {
        if (!frame.classList.contains('is-fullpage')) return false;
        setFull(false);
        return true;
    });
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape' || /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)) return;
        for (let k = escapes.length - 1; k >= 0; k--) {
            if (escapes[k]()) { event.preventDefault(); event.stopPropagation(); return; }
        }
    }, { capture: true, signal: stop.signal });

    status('Downloading…');
    (app.load ? app.load(status) : download(card.dataset.fusionUrl, status))
        .then((buffer) => {
            status('Reading the design…');
            if (buffer instanceof ArrayBuffer && buffer.byteLength === 0) throw new Error('the file is empty');
            // A reader tripping over the file's own data (not a message it
            // chose) means the file is damaged or of a kind it doesn't know;
            // the reader's own words go to the console for whoever debugs it.
            return Promise.resolve().then(() => app.read(buffer, status)).catch((error) => {
                const message = error?.message || '';
                const tripped = error instanceof TypeError || error instanceof RangeError || error?.name === 'TypeError' || /zstd|incorrect header|invalid (block|distance|code)/i.test(message);
                // A lost connection is a TypeError too, and says so plainly.
                if (tripped && !/fetch|network|load failed/i.test(message)) {
                    console.error(error);
                    throw new Error("it may be damaged, or saved in a way this preview can't read");
                }
                throw error;
            });
        })
        .then((design) => { if (!destroyed) show(design); })
        .catch((error) => {
            if (destroyed) return;
            status(`Couldn't preview this file: ${error.message}.`);
            summary.textContent = 'Preview failed';
        });

    function show(design) {
        // Whatever the reader keeps running for the design (a mesher for
        // rolling the timeline back) stops with the viewer.
        if (design.dispose) cleanups.push(() => design.dispose());
        if (design.picture) {
            pictureUrl = URL.createObjectURL(new Blob([design.picture], { type: 'image/png' }));
            cleanups.push(() => URL.revokeObjectURL(pictureUrl));
        }
        const components = design.components || [];
        const bodyCount = components.reduce((total, c) => total + c.bodies.length, 0) + design.hiddenBodies.length;
        // Hidden bodies the file has no preview of, and (FreeCAD) hidden ones
        // that are drawn but start switched off.
        // When every drawn body was saved hidden they are all shown (see
        // scene), so none of them counts as hidden.
        const allHidden = components.some((c) => c.bodies.length) && components.every((c) => c.bodies.every((b) => b.hidden));
        const hiddenCount = design.hiddenBodies.length + (allHidden ? 0 : components.reduce((total, c) => total + c.bodies.filter((b) => b.hidden).length, 0));
        let sketchCount = components.reduce((total, c) => total + c.sketches.length, 0);
        // Sketches that come with a timeline loaded later (Onshape's) are
        // counted once they arrive, even where the app's own aren't.
        let lateSketches = 0;
        // A program can name its own parts and leave out sketches it doesn't draw.
        const [one, many] = app.bodyWords || ['body', 'bodies'];
        const summarize = (added = 0) => {
            lateSketches += added;
            sketchCount += added;
            summary.textContent = [
            bodyCount || !sketchCount ? `${bodyCount} ${bodyCount === 1 ? one : many}` : null,
            hiddenCount ? `${hiddenCount} hidden` : null,
            // Zero sketches or an empty history is no news, so it isn't said.
            ((app.noSketches || design.sketchFolder) && !lateSketches) || !sketchCount ? null : `${sketchCount} sketch${sketchCount === 1 ? '' : 'es'}`,
            // A timeline the app loads on request isn't counted until then.
            design.timeline?.length ? app.history(design.timeline.length) : null,
            // (Onshape's root holds no parts of its own, so it isn't counted.)
            components.length > 1 ? (app.componentWord ? `${components.length - 1} ${app.componentWord}` : `${components.length} components`) : null,
            design.references.length ? `${design.references.length} referenced designs` : null,
            // What a reader sums up itself (G-code's layers, a sliced print's time).
            design.summary || null,
            ].filter(Boolean).join(' · ');
        };
        summarize();

        const viewer = components.some((c) => c.bodies.length || c.sketches.some((s) => s.lines))
            ? scene(design, components, designUnit(design.timeline, design.unit))
            : null;
        if (!viewer) {
            status(design.components
                ? 'Nothing to draw: no bodies or sketches.'
                : 'Nothing to draw: no display data saved.');
            // Fusion's own picture of it, when the file has one.
            if (pictureUrl) {
                const image = el('img', 'rv-fusion-picture is-stage');
                image.src = pictureUrl;
                image.alt = 'The picture saved with the design';
                statusLine.prepend(image);
                statusLine.classList.add('has-picture');
            }
        }
        if (design.timeline) {
            timeline(design.timeline, viewer, design);
        } else {
            timelineOnRequest(design, viewer, summarize);
        }
    }

    function scene(design, components, unit) {
        status('');
        const three = new THREE.Scene();
        // Orthographic by default, as Fusion's reviewers usually look; the
        // toolbar swaps to perspective. The frustum's half height sets the
        // orthographic view's size, and `zoom` scales it as the wheel turns.
        const perspective = new THREE.PerspectiveCamera(40, 1, 0.01, 1000);
        const orthographic = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.01, 1000);
        let camera = orthographic;
        const halfFov = THREE.MathUtils.degToRad(perspective.fov) / 2;
        const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
        cleanups.push(() => { renderer.dispose(); renderer.forceContextLoss(); });
        renderer.setClearColor(0x000000, 0);
        renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
        stage.prepend(renderer.domElement);
        three.add(new THREE.HemisphereLight(0xffffff, 0x8a96a3, 1.6));
        const key = new THREE.DirectionalLight(0xffffff, 1.4);
        camera.add(key);
        key.position.set(1, 2, 3);
        three.add(perspective, orthographic);

        const controls = new OrbitControls(camera, renderer.domElement);
        // The grid and the ViewCube follow the camera on every frame.
        const beforeRender = [];
        const afterRender = [];
        const render = () => {
            beforeRender.forEach((step) => step());
            renderer.render(three, camera);
            afterRender.forEach((step) => step());
        };
        controls.addEventListener('change', render);

        const model = new THREE.Group();
        three.add(model);
        // The sketch the timeline is on, drawn over everything.
        const picked = new THREE.Group();
        model.add(picked);
        const sketchesByName = new Map();
        // The construction planes and sketches a section can be cut along,
        // as { name, kind, object, group } (its component), and word to the
        // section's panel of new ones.
        const cutBases = [];
        let cutBasesChanged = () => {};
        const meshes = [];
        // Every drawn body and its object, for rolling the timeline back.
        const everyBody = [];
        // What a click can land on: shown, not cut away by a section, and
        // inside what is isolated. The section and isolate code below set
        // the last two.
        const cut = { plane: null };
        let isolated = null;
        const within = (object) => {
            if (!isolated) return true;
            for (let o = object; o; o = o.parent) if (o === isolated) return true;
            return false;
        };
        const keptPoint = (point) => !cut.plane || cut.plane.distanceToPoint(point) >= -1e-6;
        const kept = (hit) => isShown(hit.object) && within(hit.object) && keptPoint(hit.point);

        // ---- moving things: a gizmo on the selected body or component ----
        const gizmo = new TransformControls(camera, renderer.domElement);
        gizmo.setSize(0.8);
        three.add(gizmo);
        const rows = new Map();
        const home = new Map();
        const tools = card.querySelector('[data-fusion-tools]');
        const modeButtons = [...tools.querySelectorAll('[data-fusion-mode]')];
        const resetButton = tools.querySelector('[data-fusion-reset]');
        let selected = null;
        let onGizmo = false;
        // The gizmo sits on a pivot at the selection's centre of mass, lined
        // up with the design's axes, and the selection follows the pivot.
        const pivot = new THREE.Object3D();
        three.add(pivot);
        gizmo.setSpace('local');
        const pivotStart = new THREE.Matrix4();
        const selectedStart = new THREE.Matrix4();

        // ---- assemblies: a part moves only as its joints allow ----
        // design.joints (from the Onshape reader, for one) lists joints
        // between components: a type, the two components' indexes (null for
        // the ground) and the joint's frame in the design's coordinates.
        // Components fastened together move as one cluster. Dragging one
        // moves it as near the pointer as its joints allow, and every
        // cluster joined to it, directly, through others or by a gear, rack
        // or screw relation (design.relations), moves too so each joint
        // still holds, as a CAD program does. The gizmo shows the motions of
        // the joint that reaches the cluster first from the grounded ones.
        const componentGroups = [];
        let mechanism = null;
        const DOF = {
            fastened: { move: [0, 0, 0], turn: [0, 0, 0], label: 'Fastened' },
            revolute: { move: [0, 0, 0], turn: [0, 0, 1], label: 'Revolute' },
            slider: { move: [0, 0, 1], turn: [0, 0, 0], label: 'Slider' },
            cylindrical: { move: [0, 0, 1], turn: [0, 0, 1], label: 'Cylindrical' },
            pinSlot: { move: [1, 0, 0], turn: [0, 0, 1], label: 'Pin slot' },
            planar: { move: [1, 1, 0], turn: [0, 0, 1], label: 'Planar' },
            ball: { move: [0, 0, 0], turn: [1, 1, 1], label: 'Ball' },
        };
        function buildMechanism() {
            const joints = (design.joints || []).filter((joint) => joint && (joint.a !== joint.b));
            if (!joints.length || !componentGroups.length) return null;
            model.updateMatrixWorld(true);
            const toModel = model.matrixWorld.clone().invert();
            const start = new Map(componentGroups.map((g) => [g, toModel.clone().multiply(g.matrixWorld)]));
            // Clusters: components joined by fastened joints, by union-find.
            const parent = componentGroups.map((_, k) => k);
            const find = (k) => (parent[k] === k ? k : (parent[k] = find(parent[k])));
            const key = (index) => (index === null || index === undefined ? -1 : find(index));
            for (const joint of joints) {
                if (joint.type === 'fastened' && joint.a !== null && joint.b !== null) parent[find(joint.a)] = find(joint.b);
            }
            const clusters = new Map();
            componentGroups.forEach((group, k) => {
                if (!k) return; // the root component's own bodies stay put
                const c = find(k);
                if (!clusters.has(c)) clusters.set(c, { id: c, groups: [], joint: null, parent: null, children: [], locked: false, extra: [] });
                clusters.get(c).groups.push(group);
            });
            const grounded = new Set((design.grounded || []).map((k) => find(k)));
            // The root component's own bodies stay put, and so does what is
            // fastened to them.
            grounded.add(find(0));
            // A joint to the ground (null) grounds its other side when fastened.
            for (const joint of joints) {
                if (joint.type !== 'fastened') continue;
                if (joint.a === null && joint.b !== null) grounded.add(find(joint.b));
                if (joint.b === null && joint.a !== null) grounded.add(find(joint.a));
            }
            const frameOf = (joint) => {
                const z = new THREE.Vector3(...joint.z).normalize();
                const x = new THREE.Vector3(...joint.x);
                x.addScaledVector(z, -x.dot(z)).normalize();
                const y = new THREE.Vector3().crossVectors(z, x);
                return new THREE.Matrix4().makeBasis(x, y, z).setPosition(...joint.origin);
            };
            const links = joints.filter((joint) => joint.type !== 'fastened' || joint.a === null || joint.b === null)
                .map((joint) => ({ ...joint, source: design.joints.indexOf(joint), ka: key(joint.a), kb: key(joint.b), frame: frameOf(joint) }))
                .filter((joint) => joint.ka !== joint.kb);
            // Out from the ground: the first joint to reach a cluster is its
            // own; any more joints between placed clusters must agree with it
            // (two hinges on one axis do), or the cluster is locked.
            const placed = new Set();
            const queue = [];
            const root = (c) => { placed.add(c); queue.push(c); };
            for (const c of grounded) if (clusters.has(c)) { clusters.get(c).locked = true; root(c); }
            for (const link of links) {
                if (link.ka === -1 && clusters.has(link.kb) && !placed.has(link.kb)) { clusters.get(link.kb).joint = link; root(link.kb); }
                if (link.kb === -1 && clusters.has(link.ka) && !placed.has(link.ka)) { clusters.get(link.ka).joint = link; root(link.ka); }
            }
            const walk = () => {
                while (queue.length) {
                    const c = queue.shift();
                    for (const link of links) {
                        const other = link.ka === c ? link.kb : link.kb === c ? link.ka : null;
                        if (other === null || other === -1 || !clusters.has(other)) continue;
                        const cluster = clusters.get(other);
                        if (!placed.has(other)) {
                            cluster.joint = link;
                            cluster.parent = c;
                            clusters.get(c)?.children.push(other);
                            placed.add(other);
                            queue.push(other);
                        } else if (cluster.joint !== link && clusters.get(c)?.joint !== link && cluster.parent !== null
                            && cluster.parent !== c && clusters.get(c)?.parent !== other) {
                            cluster.extra.push(link);
                        }
                    }
                }
            };
            walk();
            // What is left floats free, carrying what hangs off it.
            for (const c of clusters.keys()) if (!placed.has(c)) { root(c); walk(); }
            const clusterOf = (object) => {
                for (let o = object; o; o = o.parent) {
                    const k = componentGroups.indexOf(o);
                    if (k > 0) return clusters.get(find(k));
                }
                return null;
            };
            // Where a group is now, against where it started (design space).
            // The model's own turn now, which the up-axis switch changes
            // after this was built.
            const moved = (group) => model.matrixWorld.clone().invert().multiply(group.matrixWorld).multiply(start.get(group).clone().invert());

            // The solver: each cluster a part, each joint between clusters
            // (or to the ground) a joint, the relations between them.
            const list = [...clusters.values()];
            list.forEach((cluster, k) => { cluster.index = k; });
            const partOf = (k) => (clusters.has(k) ? clusters.get(k).index : null);
            const scale = toModel.getMaxScaleOnAxis();
            const centres = list.map((cluster) => {
                const box = new THREE.Box3();
                cluster.groups.forEach((group) => box.expandByObject(group));
                return box.isEmpty() ? [0, 0, 0] : box.getCenter(new THREE.Vector3()).applyMatrix4(toModel).toArray();
            });
            const whole = new THREE.Box3();
            componentGroups.forEach((group) => whole.expandByObject(group));
            const size = (whole.isEmpty() ? 1 : whole.getSize(new THREE.Vector3()).length() * scale) || 1;
            const solverJoints = [];
            const bySource = new Map();
            for (const link of links) {
                const a = partOf(link.ka);
                const b = partOf(link.kb);
                if (a === b) continue;
                bySource.set(link.source, solverJoints.length);
                solverJoints.push({ a, b, type: link.type, frame: link.frame.elements.slice() });
            }
            const relations = (design.relations || [])
                .map((r) => ({ ...r, first: bySource.get(r.first), second: bySource.get(r.second) }))
                .filter((r) => r.first !== undefined && r.second !== undefined);
            const solver = list.length ? createSolver({
                parts: list.length,
                fixed: list.filter((cluster) => cluster.locked).map((cluster) => cluster.index),
                joints: solverJoints,
                relations,
                centres,
                size,
            }) : null;
            return {
                solver,
                // Every cluster's pose now, against where it was drawn.
                poses: () => list.map((cluster) => moved(cluster.groups[0]).elements.slice()),
                // Puts every cluster where `poses` says.
                place(poses) {
                    model.updateMatrixWorld(true);
                    const pose = new THREE.Matrix4();
                    list.forEach((cluster, k) => {
                        pose.fromArray(poses[k]);
                        for (const group of cluster.groups) {
                            const world = model.matrixWorld.clone().multiply(pose).multiply(start.get(group));
                            world.premultiply(group.parent.matrixWorld.clone().invert());
                            world.decompose(group.position, group.quaternion, group.scale);
                            group.updateMatrixWorld(true);
                        }
                    });
                },
                index: (cluster) => cluster.index,
                groupsOf: (cluster) => cluster.groups,
                every: () => list.flatMap((cluster) => cluster.groups),
                toDesign: () => model.matrixWorld.clone().invert(),
                clusterOf,
                // Everything that moves with the cluster: its groups and those
                // of every cluster hanging off it.
                movers(cluster) {
                    const out = [];
                    const visit = (c) => { out.push(...c.groups); c.children.forEach((k) => visit(clusters.get(k))); };
                    visit(cluster);
                    return out;
                },
                // The cluster's joint frame where it is now, in world space,
                // and the motion it allows; null for no joint.
                // Whether a drag of this cluster goes through the solver: not
                // in exploded view, and not when so many parts move with it
                // that solving each pointer move would stall the page.
                solves(cluster) {
                    return Boolean(solver) && !explode.on && solver.reach(cluster.index).length <= SOLVE_LIMIT;
                },
                motion(cluster) {
                    if (cluster.locked) return { locked: true, label: cluster.joint ? DOF[cluster.joint.type]?.label : 'Grounded' };
                    // Joined in a loop (more joints than its own): only the
                    // solver can move it without pulling a joint apart.
                    if (cluster.extra.length && !this.solves(cluster)) return { locked: true, label: 'Closed loop' };
                    const joint = cluster.joint;
                    if (!joint) return null;
                    const dof = DOF[joint.type];
                    if (!dof) return { free: true, label: joint.label || 'Not enforced' };
                    // The joint's frame goes with the cluster itself, so it is
                    // right wherever the drag left the clusters around it.
                    model.updateMatrixWorld(true);
                    const placedFrame = moved(cluster.groups[0]).multiply(joint.frame);
                    return { ...dof, name: joint.name, frame: model.matrixWorld.clone().multiply(placedFrame) };
                },
                count: joints.length,
            };
        }
        let movers = [];
        let explodedOffset = () => null;
        const moverStarts = new Map();
        let motion = null;
        // The gizmo shows only the handles the joint allows.
        function fitGizmo() {
            const mode = gizmo.getMode();
            const allowed = motion && motion.frame ? (mode === 'rotate' ? motion.turn : motion.move) : [1, 1, 1];
            const locked = motion?.locked;
            gizmo.showX = !locked && Boolean(allowed[0]);
            gizmo.showY = !locked && Boolean(allowed[1]);
            gizmo.showZ = !locked && Boolean(allowed[2]);
            modeButtons.forEach((b) => {
                const own = motion && motion.frame ? (b.dataset.fusionMode === 'rotate' ? motion.turn : motion.move) : [1, 1, 1];
                b.hidden = !selected || locked || !own.some(Boolean);
            });
            if (motion && motion.frame && !allowed.some(Boolean)) {
                const other = mode === 'rotate' ? 'translate' : 'rotate';
                const otherAllowed = other === 'rotate' ? motion.turn : motion.move;
                if (otherAllowed.some(Boolean)) {
                    gizmo.setMode(other);
                    modeButtons.forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.fusionMode === other)));
                    fitGizmo();
                }
            }
        }
        function placePivot() {
            pivot.position.copy(centreOfMass(selected));
            model.getWorldQuaternion(pivot.quaternion);
            if (motion?.frame) {
                // At the joint, lined up with it.
                motion.frame.decompose(pivot.position, pivot.quaternion, new THREE.Vector3());
            }
            pivot.updateMatrixWorld();
        }

        const isShown = (object) => {
            for (let o = object; o; o = o.parent) if (!o.visible) return false;
            return true;
        };
        function select(object) {
            if (selected) rows.get(selected)?.classList.remove('is-selected');
            if (mechanism === null && design.joints?.length) mechanism = buildMechanism() || false;
            // In an assembly with joints, a part is picked up with its cluster
            // (what is fastened to it) and moves as the cluster's joint allows.
            const cluster = object && mechanism ? mechanism.clusterOf(object) : null;
            selected = object && isShown(object) ? object : null;
            motion = cluster && selected ? mechanism.motion(cluster) : null;
            movers = cluster && selected ? mechanism.movers(cluster) : selected ? [selected] : [];
            if (selected) {
                placePivot();
                if (motion?.locked) gizmo.detach();
                else gizmo.attach(pivot);
                rows.get(selected)?.classList.add('is-selected');
            } else {
                gizmo.detach();
            }
            modeButtons.forEach((b) => { b.hidden = !selected; });
            fitGizmo();
            showMotion();
            render();
        }
        // A line under the toolbar saying what the joint lets the part do.
        const motionNote = el('p', 'rv-fusion-motion');
        motionNote.hidden = true;
        stage.append(motionNote);
        function showMotion() {
            if (!motion || !selected) { motionNote.hidden = true; return; }
            const name = motion.name ? ` (${motion.name})` : '';
            motionNote.textContent = motion.locked
                ? `${motion.label === 'Grounded' ? 'Grounded' : `Held by its joints${name}`}: it can't move here.`
                : motion.free ? `Joint${name} not supported here, so it moves freely.`
                    : `${motion.label} joint${name}: moves as its joints allow, and what's joined or geared to it follows.`;
            motionNote.hidden = false;
        }
        const changed = () => {
            if (selected && !isShown(selected)) select(null);
            render();
        };
        gizmo.addEventListener('change', render);
        gizmo.addEventListener('dragging-changed', (event) => { controls.enabled = !event.value; });
        // A drag the solver follows: where the clusters were, the point
        // grabbed (where the gizmo is) in the dragged cluster's own drawn
        // coordinates, and the cluster's pose when the drag began.
        let solving = null;
        gizmo.addEventListener('mouseDown', () => {
            onGizmo = true;
            if (picks.length) setPicks([]);
            resetButton.hidden = false;
            pivot.updateMatrixWorld();
            pivotStart.copy(pivot.matrixWorld).invert();
            moverStarts.clear();
            solving = null;
            const cluster = selected && mechanism ? mechanism.clusterOf(selected) : null;
            if (cluster && mechanism.solves(cluster)) {
                const poses = mechanism.poses();
                const k = mechanism.index(cluster);
                const toDesign = mechanism.toDesign();
                const grabbed = new THREE.Vector3().setFromMatrixPosition(pivot.matrixWorld).applyMatrix4(toDesign);
                const pose = new THREE.Matrix4().fromArray(poses[k]);
                solving = { k, poses, pose, local: grabbed.clone().applyMatrix4(pose.clone().invert()).toArray(), grabbed };
                for (const object of mechanism.every()) {
                    if (!home.has(object)) home.set(object, { position: object.position.clone(), quaternion: object.quaternion.clone() });
                }
                selectedStart.copy(selected.matrixWorld);
                return;
            }
            for (const object of movers) {
                if (!home.has(object)) {
                    const position = object.position.clone();
                    const offset = explodedOffset(object);
                    if (offset) position.sub(offset);
                    home.set(object, { position, quaternion: object.quaternion.clone() });
                }
                object.updateMatrixWorld();
                moverStarts.set(object, object.matrixWorld.clone());
            }
            selectedStart.copy(selected.matrixWorld);
        });
        gizmo.addEventListener('objectChange', () => {
            pivot.updateMatrixWorld();
            const delta = pivot.matrixWorld.clone().multiply(pivotStart);
            if (solving) {
                // The drag in the design's coordinates, and where it asks the
                // grabbed point (and, turning, the cluster) to go.
                const toDesign = mechanism.toDesign();
                const change = toDesign.clone().multiply(delta).multiply(model.matrixWorld);
                const point = solving.grabbed.clone().applyMatrix4(change).toArray();
                const turn = gizmo.getMode() === 'rotate' ? change.clone().multiply(solving.pose).setPosition(0, 0, 0).elements.slice() : null;
                solving.poses = mechanism.solver.drag(solving.poses, solving.k, { local: solving.local, point, turn });
                mechanism.place(solving.poses);
                return;
            }
            for (const object of movers) {
                const matrix = delta.clone().multiply(moverStarts.get(object))
                    .premultiply(object.parent.matrixWorld.clone().invert());
                matrix.decompose(object.position, object.quaternion, object.scale);
            }
        });
        modeButtons.forEach((b) => b.addEventListener('click', () => {
            gizmo.setMode(b.dataset.fusionMode);
            modeButtons.forEach((other) => other.setAttribute('aria-pressed', String(other === b)));
            fitGizmo();
        }));
        // After a drag the solver followed, the gizmo goes back onto the
        // joint (or the part's middle), wherever the drag left it.
        gizmo.addEventListener('mouseUp', () => {
            if (!solving) return;
            solving = null;
            const cluster = selected && mechanism ? mechanism.clusterOf(selected) : null;
            if (cluster) motion = mechanism.motion(cluster);
            if (selected) placePivot();
            fitGizmo();
            render();
        });
        resetButton.addEventListener('click', () => {
            if (mechanism?.solver) mechanism.solver.reset();
            for (const [object, start] of home) {
                object.position.copy(start.position);
                const offset = explodedOffset(object);
                if (offset) object.position.add(offset);
                object.quaternion.copy(start.quaternion);
            }
            home.clear();
            resetButton.hidden = true;
            if (selected) placePivot();
            if (picks.length) setPicks([]);
            render();
        });
        escapes.push(() => {
            if (!selected) return false;
            select(null);
            return true;
        });

        // A click (not a drag) on the canvas selects what's under it.
        const raycaster = new THREE.Raycaster();
        let down = null;
        // The second half of a double click that picked a section's plane.
        let ignoreClicks = 0;
        renderer.domElement.addEventListener('pointerdown', (event) => { down = [event.clientX, event.clientY]; });
        renderer.domElement.addEventListener('pointerup', (event) => {
            const start = down;
            down = null;
            if (onGizmo) { onGizmo = false; return; }
            if (!start || Math.hypot(event.clientX - start[0], event.clientY - start[1]) > 4) return;
            const rect = renderer.domElement.getBoundingClientRect();
            raycaster.setFromCamera(new THREE.Vector2(
                ((event.clientX - rect.left) / rect.width) * 2 - 1,
                -((event.clientY - rect.top) / rect.height) * 2 + 1,
            ), camera);
            if (event.timeStamp < ignoreClicks) return;
            if (section.picking) { pickSection(event, rect); return; }
            const pick = measureAt(event, rect);
            // Clicking what is already picked (as a double click does)
            // keeps it, rather than measuring it against itself.
            if (pick && picks.length === 1 && pick.key === picks[0].key) return;
            if (pick) {
                setPicks(picks.length === 1 ? [picks[0], pick] : [pick]);
            } else {
                setPicks([]);
                select(null);
            }
        });
        // A double click picks up the body under the pointer to move it.
        renderer.domElement.addEventListener('dblclick', (event) => {
            if (section.picking || event.timeStamp < ignoreClicks) return;
            const hit = raycaster.intersectObjects(meshes, false).find(kept);
            if (!hit) return;
            setPicks([]);
            select(hit.object.parent);
        });

        // ---- measuring ----
        // Like Onshape: whatever is clicked is measured straight away, and a
        // second click measures between the two.
        const panel = card.querySelector('[data-fusion-measure-panel]');
        const marks = new THREE.Group();
        model.add(marks);
        let picks = [];

        const toModel = (object) => new THREE.Matrix4().copy(model.matrixWorld).invert().multiply(object.matrixWorld);
        const toScreen = (point, rect) => {
            const p = model.localToWorld(point.clone()).project(camera);
            return [rect.left + ((p.x + 1) / 2) * rect.width, rect.top + ((1 - p.y) / 2) * rect.height];
        };

        // How much of the design one pixel covers.
        const pixelSize = (rect) => (camera.isOrthographicCamera
            ? (camera.top - camera.bottom) / camera.zoom
            : 2 * camera.position.distanceTo(controls.target) * Math.tan(halfFov)) / rect.height;

        // The edge or sketch curve nearest the pointer on screen (within a
        // few pixels) that isn't behind a face, or its end point when the
        // pointer is near one; otherwise the face under the pointer.
        function measureAt(event, rect) {
            const perPixel = pixelSize(rect);
            // Lines of sight run from the eye, or in orthographic straight
            // along the view from behind the point.
            const view = camera.getWorldDirection(new THREE.Vector3());
            const mx = event.clientX - rect.left;
            const my = event.clientY - rect.top;
            const a = new THREE.Vector3();
            const b = new THREE.Vector3();
            const pa = new THREE.Vector3();
            const pb = new THREE.Vector3();
            const near = [];
            model.traverse((object) => {
                if (!object.isLineSegments || !object.userData.starts || object.parent === marks || !isShown(object) || !within(object)) return;
                const position = object.geometry.attributes.position;
                for (let k = 0; k + 1 < position.count; k += 2) {
                    a.fromBufferAttribute(position, k).applyMatrix4(object.matrixWorld);
                    b.fromBufferAttribute(position, k + 1).applyMatrix4(object.matrixWorld);
                    if (!keptPoint(a) && !keptPoint(b)) continue;
                    pa.copy(a).project(camera);
                    pb.copy(b).project(camera);
                    if (pa.z > 1 || pb.z > 1) continue;
                    const ax = ((pa.x + 1) / 2) * rect.width;
                    const ay = ((1 - pa.y) / 2) * rect.height;
                    const dx = ((pb.x + 1) / 2) * rect.width - ax;
                    const dy = ((1 - pb.y) / 2) * rect.height - ay;
                    const t = dx || dy ? Math.min(1, Math.max(0, ((mx - ax) * dx + (my - ay) * dy) / (dx * dx + dy * dy))) : 0;
                    const gap = Math.hypot(ax + t * dx - mx, ay + t * dy - my);
                    if (gap < 8) near.push({ gap, object, index: k, point: a.clone().lerp(b, t) });
                }
            });
            // The nearest one a face doesn't hide: a ray from the camera to
            // it must not meet a face well before it.
            near.sort((x, y) => x.gap - y.gap);
            const sight = new THREE.Raycaster();
            const hit = near.slice(0, 24).find(({ point }) => {
                const distance = point.distanceTo(camera.position);
                if (camera.isOrthographicCamera) sight.set(point.clone().addScaledVector(view, -distance), view);
                else sight.set(camera.position, point.clone().sub(camera.position).normalize());
                sight.far = distance;
                const face = sight.intersectObjects(meshes, false).find(kept);
                return !face || face.distance > distance - Math.max(perPixel * 4, distance * 2e-3);
            });
            if (!hit) return pickFace();

            const { starts, label } = hit.object.userData;
            const position = hit.object.geometry.attributes.position;
            const segment = hit.index / 2;
            let curve = 0;
            while (curve + 1 < starts.length && starts[curve + 1] <= segment) curve++;
            const end = curve + 1 < starts.length ? starts[curve + 1] : position.count / 2;
            const matrix = toModel(hit.object);
            const segments = [];
            for (let k = starts[curve]; k < end; k++) {
                segments.push([
                    new THREE.Vector3().fromBufferAttribute(position, k * 2).applyMatrix4(matrix),
                    new THREE.Vector3().fromBufferAttribute(position, k * 2 + 1).applyMatrix4(matrix),
                ]);
            }
            const key = `${hit.object.uuid} curve ${curve}`;
            let pick = { ...describeCurve(segments), segments, label, key };
            for (const point of [segments[0][0], segments[segments.length - 1][1]]) {
                const [x, y] = toScreen(point, rect);
                if (Math.hypot(x - event.clientX, y - event.clientY) < 9) {
                    pick = { type: 'Point', point, segments: [[point, point]], label, key: `${key} point ${point.toArray()}` };
                    break;
                }
            }
            return pick;
        }

        function pickFace() {
            const hit = raycaster.intersectObjects(meshes, false).find(kept);
            const starts = hit?.object.userData.faceStarts;
            if (!starts || !starts.length) return null;
            let face = 0;
            while (face + 1 < starts.length && starts[face + 1] <= hit.faceIndex) face++;
            const position = hit.object.geometry.attributes.position;
            const end = face + 1 < starts.length ? starts[face + 1] : position.count / 3;
            const matrix = toModel(hit.object);
            const corner = (v) => new THREE.Vector3().fromBufferAttribute(position, v).applyMatrix4(matrix);
            const triangles = [];
            for (let t = starts[face]; t < end; t++) triangles.push(new THREE.Triangle(corner(t * 3), corner(t * 3 + 1), corner(t * 3 + 2)));
            let area = 0;
            const sum = new THREE.Vector3();
            const centre = new THREE.Vector3();
            for (const triangle of triangles) {
                const a = triangle.getArea();
                area += a;
                sum.add(triangle.getNormal(new THREE.Vector3()).multiplyScalar(a));
                centre.add(triangle.getMidpoint(new THREE.Vector3()).multiplyScalar(a));
            }
            if (!area) return null;
            centre.divideScalar(area);
            const normal = sum.clone().normalize();
            // Flat when every piece faces the same way, within half a degree.
            const flat = triangles.every((t) => t.getArea() < area * 1e-9 || t.getNormal(new THREE.Vector3()).dot(normal) > 0.99996);
            const segments = triangles.flatMap((t) => [[t.a, t.b], [t.b, t.c], [t.c, t.a]]);
            // The face's exact surface, where the reader found it, placed
            // as the body is now.
            const exact = hit.object.userData.surfaces?.[face] || null;
            let surface = null;
            if (exact && exact.kind !== 'spline') {
                const turn = new THREE.Matrix3().setFromMatrix4(matrix);
                surface = { ...exact };
                if (exact.point) surface.point = new THREE.Vector3(...exact.point).applyMatrix4(matrix);
                for (const key of ['axis', 'normal']) if (exact[key]) surface[key] = new THREE.Vector3(...exact[key]).applyMatrix3(turn).normalize();
            }
            const type = surface ? surface.kind[0].toUpperCase() + surface.kind.slice(1) : flat ? 'Plane' : 'Face';
            return { type, area, normal: flat ? normal : null, centre, triangles, segments, surface, label: hit.object.userData.label, key: `${hit.object.uuid} face ${face}` };
        }

        function mark(pick) {
            if (pick.triangles) {
                const geometry = new THREE.BufferGeometry().setFromPoints(pick.triangles.flatMap((t) => [t.a, t.b, t.c]));
                const face = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial({
                    color: MEASURED, transparent: true, opacity: 0.45, depthTest: false, side: THREE.DoubleSide,
                }));
                face.renderOrder = 19;
                marks.add(face);
                return;
            }
            if (pick.type === 'Point') {
                marks.add(dots([pick.point], MEASURED));
                return;
            }
            const geometry = new THREE.BufferGeometry().setFromPoints(pick.segments.flat());
            const line = new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ color: MEASURED, depthTest: false }));
            line.renderOrder = 20;
            marks.add(line);
            // A one-pixel line is easy to miss, so its ends get dots too.
            if (pick.type !== 'Circle') marks.add(dots([pick.segments[0][0], pick.segments[pick.segments.length - 1][1]], MEASURED));
        }

        function dots(points, color) {
            const object = new THREE.Points(new THREE.BufferGeometry().setFromPoints(points),
                new THREE.PointsMaterial({ color, size: 8, sizeAttenuation: false, depthTest: false }));
            object.renderOrder = 21;
            return object;
        }

        const areaText = (squareCentimetres) => `${(squareCentimetres * 100).toFixed(2)} mm\u00b2`;
        const describe = (pick) => {
            const s = pick.surface;
            if (s?.kind === 'cylinder') return `Cylinder \u2300 ${lengthText(s.radius * 2)}`;
            if (s?.kind === 'sphere') return `Sphere \u2300 ${lengthText(s.radius * 2)}`;
            if (s?.kind === 'cone') return `Cone ${s.angle.toFixed(1)}\u00b0`;
            if (s?.kind === 'torus') return `Fillet R ${lengthText(s.minor)}`;
            if (pick.triangles) return `${pick.type === 'Plane' ? 'Flat face' : 'Face'} ${areaText(pick.area)}`;
            if (pick.type === 'Point') return 'Point';
            if (pick.type === 'Circle') return `Circle \u2300 ${lengthText(pick.radius * 2)}`;
            if (pick.type === 'Arc') return `Arc R ${lengthText(pick.radius)}`;
            return `${pick.type} ${lengthText(pick.length)}`;
        };
        const degrees = (radians) => `${THREE.MathUtils.radToDeg(radians).toFixed(1)} deg`;

        function results() {
            const rows = [];
            const [one, two] = picks;
            if (!two) {
                const s = one.surface;
                if (s?.kind === 'cylinder' || s?.kind === 'sphere') rows.push(['Diameter', lengthText(s.radius * 2)], ['Radius', lengthText(s.radius)]);
                if (s?.kind === 'cone') rows.push(['Half angle', `${s.angle.toFixed(2)}\u00b0`]);
                if (s?.kind === 'torus') rows.push(['Radius', lengthText(s.minor)], ['Around', lengthText(s.major)]);
                if (s?.axis) rows.push(['Axis', ['x', 'y', 'z'].map((axis) => s.axis[axis].toFixed(3)).join(', ')]);
                if (one.triangles) {
                    rows.push(['Area', areaText(one.area)]);
                    if (one.normal) rows.push(['Normal', ['x', 'y', 'z'].map((axis) => one.normal[axis].toFixed(3)).join(', ')]);
                } else if (one.type === 'Point') {
                    rows.push(['X', lengthText(one.point.x)], ['Y', lengthText(one.point.y)], ['Z', lengthText(one.point.z)]);
                } else if (one.type === 'Circle') {
                    rows.push(['Diameter', lengthText(one.radius * 2)], ['Radius', lengthText(one.radius)], ['Circumference', lengthText(one.length)]);
                } else if (one.type === 'Arc') {
                    rows.push(['Radius', lengthText(one.radius)], ['Arc Length', lengthText(one.length)], ['Angle', degrees(one.angle)]);
                } else {
                    rows.push(['Length', lengthText(one.length)]);
                }
                return rows;
            }
            const { gap, pair } = closestBetween(one, two);
            const delta = pair[1].clone().sub(pair[0]);
            rows.push(['Distance', lengthText(gap)]);
            // Exact surfaces: the distance between two parallel axes, or
            // from an axis to a plane along it.
            const [a, b] = [one.surface, two.surface];
            const lineGap = (p, d, q) => q.clone().sub(p).cross(d).length();
            if (a?.axis && b?.axis && Math.abs(a.axis.dot(b.axis)) > 0.99996) {
                rows.push(['Axis to axis', lengthText(lineGap(a.point, a.axis, b.point))]);
            }
            const axisPlane = (axis, plane) => (axis?.axis && plane?.kind === 'plane' && Math.abs(axis.axis.dot(plane.normal)) < 1e-4
                ? Math.abs(axis.point.clone().sub(plane.point).dot(plane.normal)) : null);
            const toPlane = axisPlane(a, b) ?? axisPlane(b, a);
            if (toPlane !== null) rows.push(['Axis to plane', lengthText(toPlane)]);
            // Two parallel flat faces: how far apart their planes are.
            if (one.normal && two.normal && Math.abs(one.normal.dot(two.normal)) > 0.99996) {
                rows.push(['Plane to Plane', lengthText(Math.abs(one.normal.dot(two.centre.clone().sub(one.centre))))]);
            }
            rows.push(['\u0394X', lengthText(Math.abs(delta.x))], ['\u0394Y', lengthText(Math.abs(delta.y))], ['\u0394Z', lengthText(Math.abs(delta.z))]);
            const axis = (pick) => pick.direction || pick.normal;
            if (axis(one) && axis(two)) {
                let angle = axis(one).angleTo(axis(two));
                angle = Math.min(angle, Math.PI - angle);
                // A line against a face: the angle to the face, not its normal.
                if (Boolean(one.normal) !== Boolean(two.normal)) angle = Math.PI / 2 - angle;
                rows.push(['Angle', degrees(angle)]);
            }
            const centre = (pick) => pick.center || (pick.type === 'Point' ? pick.point : null);
            if ((one.center || two.center) && centre(one) && centre(two)) {
                rows.push(['Centre to Centre', lengthText(centre(one).distanceTo(centre(two)))]);
            }
            if (gap > 0) marks.add(lineBetween(pair), dots(pair, BETWEEN));
            return rows;
        }

        function lineBetween(pair) {
            const line = new THREE.Line(new THREE.BufferGeometry().setFromPoints(pair),
                new THREE.LineBasicMaterial({ color: BETWEEN, depthTest: false }));
            line.renderOrder = 22;
            return line;
        }

        function setPicks(next) {
            picks = next;
            marks.clear();
            picks.forEach(mark);
            const head = el('div', 'rv-fusion-dialog-head');
            const title = el('span', 'rv-fusion-dialog-title');
            title.append(el('span', '', 'MEASURE'));
            const close = button('rv-fusion-dialog-close', '&times;', 'Clear the selection');
            close.addEventListener('click', () => setPicks([]));
            head.append(title, close);
            const body = el('div', 'rv-fusion-dialog-body');
            const list = el('dl', 'rv-fusion-params');
            const row = (label, value, note) => {
                const item = el('div', 'rv-fusion-param');
                const cell = el('dd');
                cell.append(el('span', 'rv-fusion-param-value', value));
                if (note) item.title = note;
                item.append(el('dt', '', label), cell);
                list.append(item);
            };
            picks.forEach((pick, k) => row(`Selection ${k + 1}`, describe(pick), pick.label));
            if (picks.length) results().forEach(([label, value]) => row(label, value));
            if (picks.length) body.append(list);
            body.append(el('p', 'rv-fusion-dialog-note', picks.length === 1
                ? 'Click something else to measure between them.'
                : 'Click again to start over. Esc clears it.'));
            panel.replaceChildren(head, body);
            panel.hidden = !picks.length;
            render();
        }
        escapes.push(() => {
            if (!picks.length) return false;
            setPicks([]);
            return true;
        });

        // ---- the browser, laid out as Fusion lays it out ----
        // The root component holds Document Settings and Named Views, then
        // each component (the root first) its Origin, Bodies and Sketches,
        // with the other components nested under the root as occurrences.
        // Properties and the parameter list, for the programs whose readers
        // give them (Fusion's and Onshape's).
        const fusion = app.properties ?? app.name === 'Fusion';
        const drawn = [];
        const infoButton = (label, open) => {
            const info = button('rv-fusion-info', INFO_ICON, `Properties of ${label}`);
            info.addEventListener('click', open);
            return info;
        };
        // Fusion's Properties dialog, from what the file holds: the area
        // Fusion saved, and volume, size and centre worked out from the
        // display mesh, with the mass the design's physical material gives.
        function showProperties(one) {
            const shown = one ? [one] : drawn.filter(({ object }) => isShown(object));
            // Nothing solid shown (a G-code toolpath, a design of sketches):
            // the size of what is drawn, and what the file says about itself.
            if (!one && !shown.length) {
                const box = new THREE.Box3();
                // In the design's own axes, not the view's.
                const toDesign = model.matrixWorld.clone().invert();
                model.traverseVisible((o) => {
                    if (!o.isLineSegments || !o.geometry || o.parent === marks || !within(o)) return;
                    o.geometry.computeBoundingBox();
                    box.union(o.geometry.boundingBox.clone().applyMatrix4(toDesign.clone().multiply(o.matrixWorld)));
                });
                const rows = [['Bodies', '0', 'Shown bodies (light bulb on)']];
                if (!box.isEmpty()) {
                    const size = box.getSize(new THREE.Vector3());
                    rows.push(['Size', `${[size.x, size.y, size.z].map((v) => grouped(v * 10, 1)).join(' \u00d7 ')} mm`, 'Of the lines shown, along X, Y and Z']);
                }
                rows.push(...(design.details || []).map(([label, value]) => [label, value]));
                showSheet({ icon: COMPONENT_ICON, title: 'Properties', name: design.name || design.rootName || 'Design', rows, note: 'Read-only.' });
                return;
            }
            // Each body's own material where the program gives one (Onshape),
            // else the design's (Fusion).
            const densityOf = (body) => body.density || design.material?.density || null;
            const densities = [...new Set(shown.map(({ body }) => densityOf(body)))];
            const density = densities.length === 1 ? densities[0] : null;
            let grams = shown.every(({ body }) => densityOf(body)) ? 0 : null;
            let volume = 0;
            let area = 0;
            let closed = true;
            const box = new THREE.Box3();
            for (const { body, object } of shown) {
                const geometry = object.children[0].geometry;
                const solid = massOf(geometry);
                // The program's own volume where the file gives one.
                const own = body.volume ?? null;
                closed = closed && (solid.closed || own !== null);
                volume += own ?? solid.volume;
                if (grams !== null) grams += (own ?? solid.volume) * densityOf(body);
                area += body.area ?? surfaceArea(geometry);
                geometry.computeBoundingBox();
                box.union(geometry.boundingBox);
            }
            const rows = [];
            if (!one) rows.push(['Bodies', String(shown.length), 'Shown bodies (light bulb on)']);
            if (closed && grams !== null) rows.push(['Mass', `${grouped(grams, 3)} g`, 'Volume times the physical material\'s density']);
            const exact = shown.every(({ body }) => body.volume != null);
            rows.push(['Volume', closed ? `${grouped(volume * 1000, 2)} mm\u00b3` : 'open mesh',
                !closed ? 'A body here isn\'t closed' : exact ? `${app.name}'s own volume` : 'From the display mesh']);
            rows.push(['Area', `${grouped(area * 100, 2)} mm\u00b2`, `${app.name}'s own surface area where the file names the body, else the display mesh's`]);
            const materials = [...new Set(shown.map(({ body }) => body.material).filter(Boolean))].join(', ');
            if (materials) rows.push(['Material', materials]);
            else if (design.material?.kind) rows.push(['Material', design.material.kind, 'The physical material\'s class, as the file names it']);
            if (density) rows.push(['Density', `${density.toFixed(3)} g/cm\u00b3`, 'The physical material\'s']);
            const look = one ? one.body.appearanceName : [...new Set(shown.map(({ body }) => body.appearanceName).filter(Boolean))].join(', ');
            if (look) rows.push(['Appearance', look]);
            if (!box.isEmpty()) {
                const size = box.getSize(new THREE.Vector3());
                rows.push(['Size', `${[size.x, size.y, size.z].map((v) => grouped(v * 10, 1)).join(' \u00d7 ')} mm`, 'Along the design\'s X, Y and Z']);
            }
            if (one?.body.centreOfMass) {
                rows.push(['Centre of mass', `${one.body.centreOfMass.map((v) => grouped(v * 10, 2)).join(', ')} mm`, `${app.name}'s own, in the design's X, Y and Z`]);
            }
            // Moments of inertia about the centre of mass, along the design's
            // axes, as Fusion's Properties give them (kg mm\u00b2).
            if (one?.body.inertia && density) {
                const kgmm2 = (v) => `${grouped(v * density * 0.1, 2)} kg mm\u00b2`;
                const i = one.body.inertia;
                rows.push(['Ixx', kgmm2(i.xx), 'Moment of inertia about the centre of mass, round X']);
                rows.push(['Iyy', kgmm2(i.yy), 'Round Y']);
                rows.push(['Izz', kgmm2(i.zz), 'Round Z']);
            }
            if (one) rows.push(['Faces', String(one.body.faceStarts?.length || 0)]);
            const fromMesh = [exact ? null : 'Volume', grams !== null && !exact ? 'mass' : null, 'size'].filter(Boolean);
            // A hidden Fusion body is drawn from its exact shape, not a display mesh.
            const source = shown.every(({ body }) => body.fromBrep) ? 'the triangles drawn from its exact shape' : 'the display mesh';
            showSheet({ icon: one ? BODY_ICON : COMPONENT_ICON, title: 'Properties', name: one ? one.name : (design.name || design.rootName || 'Design'),
                rows, note: `Read-only. ${fromMesh.join(', ').replace(/^./, (c) => c.toUpperCase())} ${fromMesh.length > 1 ? 'come' : 'comes'} from ${source}${exact ? '' : `, so curved faces make ${fromMesh.length > 1 ? 'them' : 'it'} a little smaller than ${app.name}'s`}.` });
        }
        const tree = el('ul', 'rv-fusion-tree');
        const root = entry({
            label: design.name || design.rootName || 'Design',
            icon: COMPONENT_ICON, object: model, onChange: changed,
        });
        tree.append(root.item);
        // The design's size, from its bodies' and sketches' own points: the
        // model is still empty here (its parts are added below), and the
        // origin's axes and the grid's steps are sized from this.
        const raw = new THREE.Box3();
        const spread = (values) => {
            if (!values || values.length < 3) return;
            const box = new THREE.Box3().setFromArray(values);
            if (Number.isFinite(box.min.x) && Number.isFinite(box.max.x)) raw.union(box);
        };
        for (const component of components) {
            for (const body of component.bodies) spread(body.triangles);
            for (const sketch of component.sketches) spread(sketch.lines);
        }
        const span = raw.isEmpty() ? 1 : Math.max(raw.getSize(new THREE.Vector3()).length() / 4, 1e-3);

        const settings = entry({ label: 'Document Settings', icon: FOLDER_ICON, open: false });
        settings.children.append(setLeaf(entry({ label: `Units: ${unit}`, icon: SETTING_ICON })).item);
        // Who made the file and when, as the file itself says (dates are
        // as saved, in the saver's own time zone where none is given).
        if (design.details?.length) {
            settings.children.append(setLeaf(entry({ label: 'File details', icon: SETTING_ICON, note: String(design.details.length),
                onSelect: () => showSheet({ icon: SETTING_ICON, title: 'File details', name: design.name || design.rootName || '',
                    rows: design.details.map(([label, value]) => [label, value]),
                    note: 'As the file records them, not proof of who made it.' }),
                selectTitle: 'Who saved the file, and when' })).item);
        }
        // Every parameter the design saved, as Fusion's Change Parameters
        // lists them (read-only).
        // A timeline loaded on request adds this once it arrives.
        const listParameters = (steps) => {
            const parameters = fusion ? steps.flatMap((step) => step.parameters.map((parameter) => ({ ...parameter, step }))) : [];
            if (!parameters.length) return;
            settings.children.append(setLeaf(entry({ label: 'Parameters', icon: SETTING_ICON, note: String(parameters.length),
                onSelect: () => showSheet({ icon: SETTING_ICON, title: 'Parameters', name: `${parameters.length} saved`,
                    rows: parameters.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }))
                        .map((parameter) => {
                            // FreeCAD's parameters are named by what they set
                            // (their role) and carry any formula as "= ...".
                            const formula = parameter.name?.startsWith('= ');
                            const label = (formula ? '' : parameter.name) || parameter.role || '';
                            return [label ? `${label} \u00b7 ${parameter.step.name}` : parameter.step.name,
                                formula ? `${parameter.expression} ${parameter.name}` : parameter.expression, roleLabel(parameter.role)];
                        }),
                    note: 'Read-only, as saved. Hover a row for details.' }),
                selectTitle: 'List every parameter in the design' })).item);
        };
        if (design.timeline) listParameters(design.timeline);
        else timelineArrived = listParameters;
        root.children.append(settings.item);
        const views = entry({ label: 'Named Views', icon: FOLDER_ICON, open: false });
        for (const [label, direction] of [['TOP', [0, 1, 0.0001]], ['FRONT', [0, 0, 1]], ['RIGHT', [1, 0, 0]], ['HOME', [1, 0.8, 1]]]) {
            views.children.append(setLeaf(entry({ label, icon: VIEW_ICON,
                onSelect: () => (label === 'HOME' ? fit() : lookFrom(new THREE.Vector3(...direction))), selectTitle: `Look at the design from the ${label.toLowerCase()}` })).item);
        }
        if (pictureUrl) {
            views.children.append(setLeaf(entry({ label: 'Saved picture', icon: PICTURE_ICON,
                onSelect: () => showPicture(), selectTitle: 'The picture saved with the design' })).item);
        }
        root.children.append(views.item);
        if (fusion) {
            root.row.append(infoButton(design.name || design.rootName || 'Design', () => showProperties(null)));
        }

        // Fusion's origin: three axes and three planes, hidden to start.
        function originObject() {
            const group = new THREE.Group();
            group.visible = false;
            const axis = (to, color) => new THREE.Line(new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), to]),
                new THREE.LineBasicMaterial({ color }));
            group.add(axis(new THREE.Vector3(span, 0, 0), AXIS_X), axis(new THREE.Vector3(0, span, 0), AXIS_Y), axis(new THREE.Vector3(0, 0, span), AXIS_Z));
            const square = (a, b) => new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints([
                new THREE.Vector3(), a.clone(), a.clone().add(b), b.clone(),
            ].map((p) => p.multiplyScalar(0.8))), new THREE.LineBasicMaterial({ color: 0xe0a030 }));
            const [x, y, z] = [new THREE.Vector3(span, 0, 0), new THREE.Vector3(0, span, 0), new THREE.Vector3(0, 0, span)];
            group.add(square(x, y), square(x, z), square(y, z));
            return group;
        }
        function originEntry(group) {
            const object = originObject();
            group.add(object);
            const node = entry({ label: 'Origin', icon: FOLDER_ICON, object, onChange: changed, open: false });
            for (const label of ['O', 'X', 'Y', 'Z', 'XY', 'XZ', 'YZ']) node.children.append(setLeaf(entry({ label, icon: ORIGIN_ICON })).item);
            return node.item;
        }

        const copies = new Map();
        // A component's Sketches folder, hidden to start, as a finished
        // design usually has them: the bodies are what a reviewer looks at
        // first. A design with no bodies at all shows its sketches, since
        // they are all there is. Onshape's come later (see sketchesLater).
        const noBodies = !components.some((c) => c.bodies.length);
        function addSketches(list, group, parent) {
            const sketches = new THREE.Group();
            sketches.visible = noBodies;
            group.add(sketches);
            // A drawing's layers or a print's kinds of move are what it is
            // made of, so their folder is named for them and starts open.
            const folder = entry({ label: design.sketchFolder || 'Sketches', icon: FOLDER_ICON, object: sketches, onChange: changed,
                open: Boolean(design.sketchFolder), note: String(list.length) });
            parent.append(folder.item);
            list.forEach((sketch, k) => {
                const name = sketch.name || `Sketch (${k + 1})`;
                const object = sketchObject(sketch, name);
                sketches.add(object);
                if (sketch.name && sketch.lines) sketchesByName.set(sketch.name, object);
                if (sketch.lines && !design.sketchFolder) cutBases.push({ name, kind: 'sketch', object, group });
                folder.children.append(setLeaf(entry({ label: name, icon: ICONS.sketch, object, onChange: changed })).item);
            });
        }
        // The Sketches folder of a program that is asked for them once the
        // design is open (Onshape): there from the start, with every sketch
        // hidden. A sketch's bulb shows that sketch and the folder's shows
        // them all; asked to show before they have come, it shows them when
        // they do, and after a failed read it asks again.
        let lateSketches = null;
        function sketchesLater(group, parent) {
            const sketches = new THREE.Group();
            group.add(sketches);
            const bulbs = [];
            let state = 'loading';
            let wanted = noBodies;
            let counted = () => {};
            const all = {
                get visible() { return sketches.children.length ? sketches.children.some((sketch) => sketch.visible) : wanted; },
                set visible(on) {
                    wanted = on;
                    for (const sketch of sketches.children) sketch.visible = on;
                    bulbs.forEach((sync) => sync());
                    if (on && state === 'failed') ask();
                },
            };
            const folder = entry({ label: 'Sketches', icon: FOLDER_ICON, object: all, onChange: changed, open: false, note: 'loading…' });
            const count = folder.row.querySelector('.rv-fusion-count');
            parent.append(folder.item);
            function ask() {
                state = 'loading';
                count.textContent = 'loading…';
                app.loadSketches().then((answer) => { arrived(answer.sketches, answer.failed); planesArrived(answer.planes); }, () => arrived([], true));
            }
            function arrived(list, failed) {
                if (destroyed || state === 'ready') return;
                if (failed) {
                    state = 'failed';
                    wanted = noBodies;
                    count.textContent = 'not loaded';
                    folder.row.title = `${app.name} didn't give the sketches. Show them to try again.`;
                    folder.sync();
                    return;
                }
                state = 'ready';
                folder.row.title = '';
                if (!list.length) { folder.item.remove(); return; }
                count.textContent = String(list.length);
                list.forEach((sketch, k) => {
                    const name = sketch.name || `Sketch (${k + 1})`;
                    const object = sketchObject(sketch, name);
                    object.visible = wanted;
                    sketches.add(object);
                    if (sketch.name) sketchesByName.set(sketch.name, object);
                    cutBases.push({ name, kind: 'sketch', object, group });
                    const node = setLeaf(entry({ label: name, icon: ICONS.sketch, object, onChange: () => { folder.sync(); changed(); } }));
                    bulbs.push(node.sync);
                    folder.children.append(node.item);
                });
                folder.sync();
                cutBasesChanged();
                counted(list.length);
                changed();
            }
            return { arrived, whenCounted(tell) { counted = tell; } };
        }
        const allHidden = components.some((c) => c.bodies.length) && components.every((c) => c.bodies.every((b) => b.hidden));
        // The design's own construction planes, hidden to start like the
        // sketches; the timeline lights one up as it does a sketch.
        function addPlanes(list, group, parent) {
            const construction = new THREE.Group();
            construction.visible = false;
            group.add(construction);
            const folder = entry({ label: 'Construction', icon: FOLDER_ICON, object: construction, onChange: changed,
                open: false, note: String(list.length) });
            parent.append(folder.item);
            list.forEach((plane, k) => {
                const name = plane.name || `Plane (${k + 1})`;
                const object = planeObject(plane.fill ? plane : planeQuad(plane, raw));
                construction.add(object);
                const outline = object.children[1];
                if (outline && plane.name) {
                    sketchesByName.set(plane.name, outline);
                    sketchesByName.set(`Work${plane.name}`, outline);
                }
                cutBases.push({ name, kind: 'plane', object: object.children[0], group });
                folder.children.append(setLeaf(entry({ label: name, icon: ICONS.plane, object, onChange: changed })).item);
            });
            cutBasesChanged();
        }
        // Planes that come with the sketches (Onshape's), once.
        let planesCame = false;
        function planesArrived(list) {
            if (destroyed || planesCame || !list?.length) return;
            planesCame = true;
            addPlanes(list, componentGroups[0] || model, root.children);
        }
        const componentNodes = [];
        components.forEach((component, index) => {
            const group = new THREE.Group();
            model.add(group);
            componentGroups[index] = group;
            let parent = root.children;
            if (index) {
                // Fusion shows each placed copy (an occurrence) of a
                // component as its name and the copy's number.
                const name = component.name || `Component${index}`;
                copies.set(name, (copies.get(name) || 0) + 1);
                // A FreeCAD part has a label of its own and no copies.
                const node = entry({ label: component.label || `${name}:${copies.get(name)}`, icon: COMPONENT_ICON, object: group, onChange: changed,
                    onSelect: () => select(group), open: false });
                rows.set(group, node.row);
                // A component inside another sits under it, as in Fusion.
                const holder = component.parent ? componentNodes[component.parent] : null;
                (holder || root.children).append(node.item);
                componentNodes[index] = node.children;
                parent = node.children;
            }
            parent.append(originEntry(group));

            const hidden = component.hidden || [];
            if (component.bodies.length || hidden.length) {
                const bodies = new THREE.Group();
                group.add(bodies);
                // Onshape calls them parts.
                const folder = entry({ label: app.bodiesLabel || 'Bodies', icon: FOLDER_ICON, object: bodies, onChange: changed,
                    note: String(component.bodies.length + hidden.length) });
                parent.append(folder.item);
                const items = [
                    ...component.bodies.map((body, k) => ({ name: body.name || `Body (${k + 1})`, body })),
                    ...hidden.map((name) => ({ name, body: null })),
                ].sort(byNumber);
                for (const { name, body } of items) {
                    let object = null;
                    if (body) {
                        object = bodyObject(body, name);
                        // Drawn, but hidden as it was when the file was saved,
                        // unless every body was: an empty view helps no one.
                        if (body.hidden && !allHidden) object.visible = false;
                        bodies.add(object);
                        meshes.push(object.children[0]);
                        everyBody.push({ body, object });
                    }
                    const node = setLeaf(entry({ label: name, icon: BODY_ICON, object, onChange: changed, off: !body, offTitle: app.hiddenNote(name),
                        onSelect: object ? () => select(object) : null }));
                    if (object) rows.set(object, node.row);
                    if (object && fusion) {
                        drawn.push({ name, body, object });
                        node.row.append(infoButton(name, () => showProperties({ name, body, object })));
                    }
                    folder.children.append(node.item);
                }
            }
            if (component.sketches.length) addSketches(component.sketches, group, parent);
            if (component.planes?.length) addPlanes(component.planes, group, parent);
        });
        if (app.loadSketches) lateSketches = sketchesLater(componentGroups[0] || model, root.children);
        card.querySelector('[data-fusion-tree]').replaceChildren(tree);
        if (design.references.length) {
            card.querySelector('[data-fusion-tree]').append(el('p', 'rv-fusion-note', `References ${design.references.join(', ')} (not drawn).`));
        }

        // Y up or Z up, as the design's modelling orientation says (Z up when
        // the file doesn't say). As in Fusion, the grid lies on the two other
        // axes, and the grid, the origin and the ViewCube always agree.
        let zUp = design.upAxis !== 'y';
        const upButton = tools.querySelector('[data-fusion-up]');

        // From the given direction (the view's, with up as up), or the home view.
        function fit(direction) {
            tween++;
            // Home is from above for a flat drawing (a DXF), else at an angle.
            const home = design.flat ? new THREE.Vector3(0, 1, 0.001) : new THREE.Vector3(1, 0.8, 1);
            const from = (direction instanceof THREE.Vector3 ? direction : home).clone().normalize();
            model.rotation.x = zUp ? -Math.PI / 2 : 0;
            model.updateMatrixWorld(true);
            if (selected) placePivot();
            grid.material.uniforms.otherColor.value.set(zUp ? AXIS_Y : AXIS_Z);
            upAxis.material.color.set(zUp ? AXIS_Z : AXIS_Y);
            model.updateMatrixWorld(true);
            // Only what is shown counts, so a stray construction line far
            // away in a hidden sketch doesn't shrink the model to a dot.
            const box = new THREE.Box3();
            model.traverse((object) => {
                if ((object.isMesh || object.isLineSegments) && object.parent !== marks && isShown(object) && within(object)) box.expandByObject(object);
            });
            if (box.isEmpty()) box.setFromObject(model);
            placeGrid(box);
            const sphere = box.getBoundingSphere(new THREE.Sphere());
            const radius = sphere.radius || 1;
            const distance = (radius / Math.sin(halfFov)) * 0.95;
            for (const each of [perspective, orthographic]) {
                each.near = distance / 1000;
                each.far = distance * 20;
            }
            orthographic.zoom = 1;
            sizeOrthographic(distance * Math.tan(halfFov));
            camera.position.copy(sphere.center).add(from.multiplyScalar(distance));
            camera.updateProjectionMatrix();
            controls.target.copy(sphere.center);
            controls.update();
            relabel(upButton, zUp ? 'Z up' : 'Y up');
            // Framed while pulled apart: the exploded view keeps it framed.
            if (explode.on) explode.view = viewKey();
            render();
        }

        // ---- the ground grid, as Fusion draws it ----
        // A square on the design's ground plane (XY for a Z-up design) a
        // little bigger than the design and centred under it, with thin lines
        // every power of ten of the design's unit and slightly stronger ones
        // every ten. The fine lines fade out where they'd crowd, and the
        // whole square fades out towards its edge.
        const unitBase = unit === 'in' ? 2.54 : 1;
        const minorStep = unitBase * 10 ** Math.round(Math.log10(Math.max(span * 4, 1e-3) / 20 / unitBase));
        const grid = new THREE.Mesh(new THREE.PlaneGeometry(2, 2).rotateX(-Math.PI / 2), new THREE.ShaderMaterial({
            transparent: true, depthWrite: false, side: THREE.DoubleSide,
            polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 4,
            uniforms: {
                minor: { value: minorStep }, major: { value: minorStep * 10 },
                minorColor: { value: new THREE.Color() }, majorColor: { value: new THREE.Color() },
                centre: { value: new THREE.Vector2() }, extent: { value: 1 },
                xColor: { value: new THREE.Color(AXIS_X) }, otherColor: { value: new THREE.Color(AXIS_Y) },
            },
            vertexShader: `
                varying vec3 vWorld;
                void main() {
                    vec4 world = modelMatrix * vec4(position, 1.0);
                    vWorld = world.xyz;
                    gl_Position = projectionMatrix * viewMatrix * world;
                }`,
            fragmentShader: `
                uniform float minor;
                uniform float major;
                uniform vec3 minorColor;
                uniform vec3 majorColor;
                uniform vec2 centre;
                uniform vec3 xColor;
                uniform vec3 otherColor;
                uniform float extent;
                varying vec3 vWorld;
                float lines(vec2 p, float step) {
                    vec2 c = p / step;
                    vec2 g = abs(fract(c - 0.5) - 0.5) / fwidth(c);
                    return 1.0 - min(min(g.x, g.y), 1.0);
                }
                void main() {
                    vec2 p = vWorld.xz;
                    float pixel = max(fwidth(p.x), fwidth(p.y));
                    float a = lines(p, minor) * (1.0 - smoothstep(minor * 0.08, minor * 0.25, pixel)) * 0.55;
                    // The ten-step lines fade too where they crowd, as on a
                    // large design seen at a low angle, or they fill in grey.
                    float b = lines(p, major) * (1.0 - smoothstep(major * 0.08, major * 0.25, pixel)) * 0.8;
                    vec2 d = abs(p - centre) / extent;
                    float edge = 1.0 - smoothstep(0.7, 1.0, max(d.x, d.y));
                    // The axes through the origin, a little wider: X along
                    // world x, and the grid's other axis (Y when Z is up, Z
                    // when Y is up) along world z.
                    vec2 w = fwidth(p) * 1.5;
                    float onX = 1.0 - min(abs(p.y) / w.y, 1.0);
                    float onOther = 1.0 - min(abs(p.x) / w.x, 1.0);
                    float axis = max(onX, onOther);
                    float alpha = max(max(a, b), axis) * edge;
                    if (alpha < 0.01) discard;
                    vec3 line = b >= a ? majorColor : minorColor;
                    if (axis > 0.0) line = mix(line, onX >= onOther ? xColor : otherColor, axis);
                    gl_FragColor = vec4(line, alpha);
                    #include <colorspace_fragment>
                }`,
        }));
        grid.renderOrder = -1;
        three.add(grid);
        // Fusion's origin point at the middle of the axes.
        const originDot = new THREE.Points(new THREE.BufferGeometry().setFromPoints([new THREE.Vector3()]),
            new THREE.PointsMaterial({ color: 0xf2a33a, size: 7, sizeAttenuation: false }));
        three.add(originDot);
        // The up axis, standing up from the origin.
        const upAxis = new THREE.Line(new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), new THREE.Vector3(0, 1, 0)]),
            new THREE.LineBasicMaterial({ color: AXIS_Z }));
        three.add(upAxis);
        // Under what is shown, out to half its size again, in whole major steps.
        function placeGrid(box) {
            const size = box.getSize(new THREE.Vector3());
            const centre = box.getCenter(new THREE.Vector3());
            const major = minorStep * 10;
            const extent = Math.max(major, Math.ceil((Math.max(size.x, size.z) * 0.75 + major * 0.5) / major) * major);
            const x = Math.round(centre.x / minorStep) * minorStep;
            const z = Math.round(centre.z / minorStep) * minorStep;
            grid.position.set(x, 0, z);
            grid.scale.setScalar(extent);
            grid.material.uniforms.centre.value.set(x, z);
            grid.material.uniforms.extent.value = extent;
            upAxis.scale.setScalar(extent * 0.5);
        }

        // ---- the ViewCube ----
        // Top right, styled like Onshape's: a light cube with the design's
        // X/Y/Z triad along its edges and arrows around it that turn the view
        // 90 degrees. Click a face, edge or corner to look from there, drag
        // it to orbit, and the house goes back to the home view.
        // Its faces are the view's own (TOP is up on screen whichever axis
        // the design calls up), the same ones the Named Views use.
        const cubeBox = el('div', 'rv-fusion-cube');
        const cubeRenderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
        cleanups.push(() => { cubeRenderer.dispose(); cubeRenderer.forceContextLoss(); });
        cubeRenderer.setClearColor(0x000000, 0);
        cubeRenderer.setPixelRatio(Math.min(devicePixelRatio, 2));
        cubeRenderer.setSize(104, 104);
        const homeButton = button('rv-fusion-cube-home', HOME_ICON, 'Home view');
        const ARROW = SVG('<path d="M8 3.5L13 11H3z" fill="currentColor"/>');
        const turnButtons = [['up', 'Turn the view up 90°'], ['down', 'Turn the view down 90°'],
            ['left', 'Turn the view left 90°'], ['right', 'Turn the view right 90°']]
            .map(([way, title]) => {
                const b = button(`rv-fusion-cube-turn is-${way}`, ARROW, title);
                b.dataset.way = way;
                return b;
            });
        cubeBox.append(cubeRenderer.domElement, homeButton, ...turnButtons);
        stage.append(cubeBox);
        const cubeScene = new THREE.Scene();
        const cubeCamera = new THREE.OrthographicCamera(-2.15, 2.15, 2.15, -2.15, 0.1, 10);
        const LABELS = ['RIGHT', 'LEFT', 'TOP', 'BOTTOM', 'FRONT', 'BACK'];
        const cubeMaterials = LABELS.map(() => new THREE.MeshBasicMaterial());
        const cube = new THREE.Mesh(new THREE.BoxGeometry(2, 2, 2), cubeMaterials);
        const cubeEdges = new THREE.LineSegments(new THREE.EdgesGeometry(cube.geometry), new THREE.LineBasicMaterial());
        const hover = new THREE.Mesh(new THREE.BoxGeometry(1, 1, 1), new THREE.MeshBasicMaterial({
            color: 0x4aa3e8, transparent: true, opacity: 0.5, depthTest: false,
        }));
        hover.visible = false;
        // The design's axes, from the cube's corner where all three start,
        // so they run along its edges, hidden behind it, and out past them,
        // as in Onshape.
        const triad = new THREE.Group();
        for (const [axis, color, letter] of [[new THREE.Vector3(1, 0, 0), AXIS_X, 'X'],
            [new THREE.Vector3(0, 1, 0), AXIS_Y, 'Y'], [new THREE.Vector3(0, 0, 1), AXIS_Z, 'Z']]) {
            const material = new THREE.MeshBasicMaterial({ color });
            const shaft = new THREE.Mesh(new THREE.CylinderGeometry(0.045, 0.045, 2.7, 8), material);
            const tip = new THREE.Mesh(new THREE.ConeGeometry(0.13, 0.34, 12), material);
            shaft.position.y = 1.35;
            tip.position.y = 2.85;
            const arm = new THREE.Group();
            arm.add(shaft, tip);
            arm.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), axis);
            const canvas = document.createElement('canvas');
            canvas.width = canvas.height = 64;
            const g = canvas.getContext('2d');
            g.fillStyle = `#${new THREE.Color(color).getHexString()}`;
            g.font = '700 44px system-ui, sans-serif';
            g.textAlign = 'center';
            g.textBaseline = 'middle';
            g.fillText(letter, 32, 34);
            const map = new THREE.CanvasTexture(canvas);
            map.colorSpace = THREE.SRGBColorSpace;
            const label = new THREE.Sprite(new THREE.SpriteMaterial({ map, depthTest: false }));
            label.scale.setScalar(0.5);
            label.position.copy(axis).multiplyScalar(3.3);
            triad.add(arm, label);
        }
        cubeScene.add(cube, cubeEdges, triad, hover);
        afterRender.push(() => {
            cubeCamera.position.copy(camera.position).sub(controls.target).normalize().multiplyScalar(4);
            cubeCamera.up.copy(camera.up);
            cubeCamera.lookAt(0, 0, 0);
            triad.quaternion.copy(model.quaternion);
            triad.position.set(-1, -1, -1).applyQuaternion(model.quaternion);
            cubeRenderer.render(cubeScene, cubeCamera);
        });

        function paintCube(dark) {
            // A light cube in both themes, as Onshape draws it, a touch
            // dimmer on a dark page so it doesn't glare.
            LABELS.forEach((label, k) => {
                const canvas = document.createElement('canvas');
                canvas.width = canvas.height = 128;
                const g = canvas.getContext('2d');
                g.fillStyle = dark ? '#d9dee4' : '#f7f8fa';
                g.fillRect(0, 0, 128, 128);
                g.strokeStyle = dark ? '#b9c1ca' : '#dde1e6';
                g.lineWidth = 6;
                g.strokeRect(5, 5, 118, 118);
                g.fillStyle = '#3b4148';
                g.font = '600 24px system-ui, sans-serif';
                g.textAlign = 'center';
                g.textBaseline = 'middle';
                g.fillText(label, 64, 66);
                cubeMaterials[k].map?.dispose();
                cubeMaterials[k].map = new THREE.CanvasTexture(canvas);
                cubeMaterials[k].map.colorSpace = THREE.SRGBColorSpace;
                cubeMaterials[k].needsUpdate = true;
            });
            cubeEdges.material.color.set(dark ? 0x7d8792 : 0x9aa3ad);
            // Fusion's grid: thin grey lines, the major ones only a little stronger.
            grid.material.uniforms.minorColor.value.set(dark ? 0x34485d : 0xc9cfd6);
            grid.material.uniforms.majorColor.value.set(dark ? 0x46607a : 0xaeb6bf);
        }
        // Dark, as the rest of the page is.
        paintCube(true);

        // The face, edge or corner under the pointer, as the direction to
        // look from: one axis for a face, two for an edge, three for a corner.
        const cubeRay = new THREE.Raycaster();
        function cubeRegion(event) {
            const rect = cubeRenderer.domElement.getBoundingClientRect();
            cubeRay.setFromCamera(new THREE.Vector2(
                ((event.clientX - rect.left) / rect.width) * 2 - 1,
                -((event.clientY - rect.top) / rect.height) * 2 + 1,
            ), cubeCamera);
            const hit = cubeRay.intersectObject(cube, false)[0];
            if (!hit) return null;
            const sign = (v) => (Math.abs(v) > 0.6 ? Math.sign(v) : 0);
            return new THREE.Vector3(sign(hit.point.x), sign(hit.point.y), sign(hit.point.z));
        }
        function showHover(region) {
            hover.visible = Boolean(region);
            if (region) {
                for (const axis of ['x', 'y', 'z']) {
                    hover.position[axis] = region[axis] * 0.81;
                    hover.scale[axis] = region[axis] ? 0.42 : 1.2;
                }
            }
            render();
        }

        let cubeDown = null;
        const canvasOfCube = cubeRenderer.domElement;
        canvasOfCube.addEventListener('pointerdown', (event) => {
            cubeDown = { x: event.clientX, y: event.clientY, dragged: false };
            canvasOfCube.setPointerCapture(event.pointerId);
        });
        canvasOfCube.addEventListener('pointermove', (event) => {
            if (!cubeDown) { showHover(cubeRegion(event)); return; }
            const dx = event.clientX - cubeDown.x;
            const dy = event.clientY - cubeDown.y;
            if (!cubeDown.dragged && Math.hypot(dx, dy) < 3) return;
            cubeDown.dragged = true;
            cubeDown.x = event.clientX;
            cubeDown.y = event.clientY;
            tween++;
            const offset = camera.position.clone().sub(controls.target);
            const turn = new THREE.Spherical().setFromVector3(offset);
            turn.theta -= dx * 0.012;
            turn.phi = Math.min(Math.PI - 1e-3, Math.max(1e-3, turn.phi - dy * 0.012));
            camera.position.copy(controls.target).add(offset.setFromSpherical(turn));
            hover.visible = false;
            controls.update();
        });
        canvasOfCube.addEventListener('pointerup', (event) => {
            const down = cubeDown;
            cubeDown = null;
            if (down && !down.dragged) {
                const region = cubeRegion(event);
                if (region) lookFrom(region);
            }
        });
        canvasOfCube.addEventListener('pointerleave', () => { if (!cubeDown) showHover(null); });
        homeButton.addEventListener('click', () => fit());
        // The arrows turn the view 90 degrees: left and right about the
        // vertical, up and down about the screen's horizontal.
        for (const b of turnButtons) {
            b.addEventListener('click', () => {
                const from = camera.position.clone().sub(controls.target).normalize();
                const right = new THREE.Vector3().crossVectors(camera.up, from).normalize();
                const [axis, angle] = {
                    left: [new THREE.Vector3(0, 1, 0), -Math.PI / 2], right: [new THREE.Vector3(0, 1, 0), Math.PI / 2],
                    up: [right, -Math.PI / 2], down: [right, Math.PI / 2],
                }[b.dataset.way];
                lookFrom(from.applyAxisAngle(axis, angle));
            });
        }

        // Turns the camera to look from the given direction (the view's,
        // with up as up), keeping its distance, in a short animation.
        let tween = 0;
        function lookFrom(direction) {
            const to = direction.clone().normalize();
            // Straight down or up, tipped a hair so the front is at the bottom.
            if (Math.abs(to.y) > 0.9999) to.set(0, Math.sign(to.y), 1e-4).normalize();
            const target = controls.target.clone();
            const distance = camera.position.distanceTo(target);
            const from = camera.position.clone().sub(target).normalize();
            const turn = new THREE.Quaternion().setFromUnitVectors(from, to);
            const start = performance.now();
            const id = ++tween;
            const step = (now) => {
                if (id !== tween) return;
                const t = Math.min(1, (now - start) / 300);
                const eased = t * (2 - t);
                const way = from.clone().applyQuaternion(new THREE.Quaternion().slerp(turn, eased));
                camera.position.copy(target).addScaledVector(way, distance);
                controls.update();
                if (t < 1) requestAnimationFrame(step);
            };
            requestAnimationFrame(step);
        }

        // The orthographic frustum for the given half height at zoom 1.
        function sizeOrthographic(half) {
            const aspect = stage.clientWidth / Math.max(stage.clientHeight, 1) || 1;
            orthographic.top = half;
            orthographic.bottom = -half;
            orthographic.left = -half * aspect;
            orthographic.right = half * aspect;
            orthographic.updateProjectionMatrix();
        }

        // Swaps cameras, keeping the view and how big the design looks.
        const projectionButton = tools.querySelector('[data-fusion-projection]');
        function setProjection(ortho) {
            const from = camera;
            const to = ortho ? orthographic : perspective;
            relabel(projectionButton, ortho ? 'Orthographic' : 'Perspective');
            if (from === to) return;
            tween++;
            const offset = from.position.clone().sub(controls.target);
            if (ortho) {
                orthographic.zoom = 1;
                sizeOrthographic(offset.length() * Math.tan(halfFov));
            } else {
                const half = orthographic.top / orthographic.zoom;
                offset.setLength(half / Math.tan(halfFov));
            }
            to.position.copy(controls.target).add(offset);
            to.up.copy(from.up);
            to.near = from.near;
            to.far = Math.max(from.far, offset.length() * 20);
            to.updateProjectionMatrix();
            to.add(key);
            camera = to;
            controls.object = camera;
            gizmo.camera = camera;
            controls.update();
            render();
        }
        projectionButton.addEventListener('click', () => setProjection(!camera.isOrthographicCamera));
        setProjection(true);

        tools.querySelector('[data-fusion-fit]').addEventListener('click', () => fit());
        upButton.addEventListener('click', () => { zUp = !zUp; fit(); });
        tools.querySelectorAll('[data-fusion-scene]').forEach((b) => { b.hidden = false; });

        // ---- display styles, section and overhang analysis, isolate ----
        // The body materials are patched once, the first time any of these
        // is used: the cut side of a section is painted in CAP, and faces a
        // printer would need supports for are tinted.
        const uniforms = {
            uSection: { value: 0 }, uCap: { value: new THREE.Color(CAP) },
            uOverhang: { value: 0 }, uOverhangCos: { value: Math.cos(THREE.MathUtils.degToRad(45)) },
            uBedY: { value: 0 }, uBedTolerance: { value: 0.02 },
        };
        const patched = new WeakSet();
        const edgesOf = (mesh) => mesh.parent ? mesh.parent.children.filter((c) => c.isLineSegments) : [];
        let style = 'edges';
        function prepare(mesh) {
            const material = mesh.material;
            if (patched.has(material)) return;
            patched.add(material);
            material.userData.base = { transparent: material.transparent, opacity: material.opacity, depthWrite: material.depthWrite };
            material.onBeforeCompile = (shader) => {
                Object.assign(shader.uniforms, uniforms);
                shader.fragmentShader = shader.fragmentShader
                    .replace('#include <common>', `#include <common>
uniform float uSection; uniform vec3 uCap; uniform float uOverhang; uniform float uOverhangCos;
uniform float uBedY; uniform float uBedTolerance;`)
                    .replace('#include <dithering_fragment>', `#include <dithering_fragment>
if (uOverhang > 0.5 && gl_FrontFacing) {
    vec3 worldNormal = inverseTransformDirection(normal, viewMatrix);
    vec3 worldPoint = (inverse(viewMatrix) * vec4(-vViewPosition, 1.0)).xyz;
    float down = -worldNormal.y;
    if (down > 0.996 && worldPoint.y < uBedY + uBedTolerance) gl_FragColor.rgb = mix(gl_FragColor.rgb, vec3(0.18, 0.45, 0.9), 0.55);
    else if (down > uOverhangCos) gl_FragColor.rgb = mix(gl_FragColor.rgb, vec3(0.93, 0.2, 0.16), 0.7);
}
if (uSection > 0.5 && !gl_FrontFacing) gl_FragColor = vec4(uCap, 1.0);`);
            };
            material.customProgramCacheKey = () => 'rv-fusion-analysis';
            material.needsUpdate = true;
        }
        // Puts the current style, section and isolation on every body,
        // including bodies drawn after the style was picked.
        function dress() {
            for (const mesh of meshes) {
                prepare(mesh);
                const material = mesh.material;
                const base = material.userData.base;
                const xray = style === 'xray';
                material.visible = style !== 'wireframe';
                material.transparent = xray || base.transparent;
                material.opacity = xray ? 0.28 : base.opacity;
                material.depthWrite = xray ? false : base.depthWrite;
                const planes = cut.plane ? [cut.plane] : [];
                if (material.clippingPlanes?.length !== planes.length) {
                    material.clippingPlanes = planes;
                    material.needsUpdate = true;
                }
                for (const edge of edgesOf(mesh)) {
                    edge.material.visible = style !== 'shaded';
                    edge.material.color.set(style === 'wireframe' ? WIRE : EDGE);
                    if (edge.material.clippingPlanes?.length !== planes.length) {
                        edge.material.clippingPlanes = planes;
                        edge.material.needsUpdate = true;
                    }
                }
            }
        }
        let dressed = 0;
        let dressing = false;
        // A body drawn later (one loaded on request) is dressed on the next
        // frame.
        beforeRender.push(() => {
            if (dressing && meshes.length !== dressed) { dress(); dressed = meshes.length; }
        });
        function restyle() {
            dressing = true;
            dress();
            dressed = meshes.length;
            render();
        }

        // The menus in the toolbar: one open at a time, closed by a click
        // elsewhere or Esc.
        const menus = [...tools.querySelectorAll('[data-fusion-menu-button]')].map((opener) => {
            const menu = opener.nextElementSibling;
            const set = (open) => {
                menu.hidden = !open;
                opener.setAttribute('aria-expanded', String(open));
            };
            opener.addEventListener('click', (event) => {
                event.stopPropagation();
                const open = menu.hidden;
                menus.forEach((other) => other.set(false));
                set(open);
            });
            return { menu, set };
        });
        document.addEventListener('click', (event) => {
            if (!event.target.closest?.('.rv-fusion-menu')) menus.forEach((m) => m.set(false));
        }, { signal: stop.signal });
        escapes.push(() => {
            const open = menus.find((m) => !m.menu.hidden);
            if (!open) return false;
            open.set(false);
            return true;
        });
        function menuItem(menu, label, role, onChoose, title = '', icon = '', key = '') {
            const item = el('button', 'rv-fusion-menu-item', label);
            if (icon || key) decorate(item, icon, key);
            item.type = 'button';
            item.setAttribute('role', role);
            if (title) item.title = title;
            item.addEventListener('click', () => {
                menus.forEach((m) => m.set(false));
                onChoose();
            });
            menu.append(item);
            return item;
        }

        // Fusion's visual styles, the ones a reviewer uses.
        const displayMenu = tools.querySelector('[data-fusion-display-menu]');
        const STYLES = [
            ['edges', 'Shaded with edges', 'Faces and edges'],
            ['shaded', 'Shaded', 'Faces only'],
            ['wireframe', 'Wireframe', 'Edges only, hidden ones too'],
            ['xray', 'X-ray', 'See-through faces'],
        ];
        const styleItems = STYLES.map(([value, label, title]) => {
            const item = menuItem(displayMenu, label, 'menuitemradio', () => setStyle(value), title);
            item.dataset.value = value;
            return item;
        });
        function setStyle(value) {
            style = value;
            styleItems.forEach((item) => item.setAttribute('aria-checked', String(item.dataset.value === value)));
            restyle();
        }
        styleItems.forEach((item) => item.setAttribute('aria-checked', String(item.dataset.value === style)));
        displayMenu.append(el('span', 'rv-fusion-menu-line'));
        menuItem(displayMenu, 'Capture image', 'menuitem', capture, 'Save the view as a PNG', TOOL_ICONS.capture);

        // Saves the view as a PNG on a white background, named for the design.
        function capture() {
            // Light wireframe edges would be lost on the white.
            const recolour = (color) => meshes.forEach((mesh) => edgesOf(mesh).forEach((edge) => edge.material.color.set(color)));
            if (style === 'wireframe') recolour(EDGE);
            render();
            const source = renderer.domElement;
            const out = document.createElement('canvas');
            out.width = source.width;
            out.height = source.height;
            const context = out.getContext('2d');
            context.fillStyle = '#ffffff';
            context.fillRect(0, 0, out.width, out.height);
            context.drawImage(source, 0, 0);
            if (style === 'wireframe') { recolour(WIRE); render(); }
            out.toBlob((blob) => {
                if (!blob) return;
                const link = document.createElement('a');
                link.href = URL.createObjectURL(blob);
                link.download = `${(design.name || design.rootName || 'design').replace(/[\\/:*?"<>|]+/g, '_')}.png`;
                document.body.append(link);
                link.click();
                link.remove();
                setTimeout(() => URL.revokeObjectURL(link.href), 1000);
            }, 'image/png');
        }

        // The box the bodies fill, in the design's own axes.
        function designBox() {
            const box = new THREE.Box3();
            const toDesign = model.matrixWorld.clone().invert();
            for (const mesh of meshes) {
                if (!isShown(mesh) || !within(mesh)) continue;
                if (!mesh.geometry.boundingBox) mesh.geometry.computeBoundingBox();
                box.union(mesh.geometry.boundingBox.clone().applyMatrix4(mesh.matrixWorld).applyMatrix4(toDesign));
            }
            return box;
        }

        // Section analysis: a plane across one of the design's axes, or
        // along a flat face, a sketch or a construction plane, moved with a
        // slider; the side past it is cut away and the cut painted.
        const inspectMenu = tools.querySelector('[data-fusion-inspect-menu]');
        const sectionPanel = card.querySelector('[data-fusion-section-panel]');
        // What the cut runs along: a point and the direction it moves in,
        // in the design's own axes. X, Y and Z start from the origin.
        const AXES = ['X', 'Y', 'Z'].map((name, axis) => ({
            name, axis, point: new THREE.Vector3(), normal: new THREE.Vector3().setComponent(axis, 1),
        }));
        // `at` is how far along `normal` from the base's point the cut is,
        // between `low` and `high`, where the bodies end.
        const section = { base: AXES[2], at: 0, low: 0, high: 0, size: 0, flip: false, picking: false, said: '' };
        const local = new THREE.Plane();
        function placeCut() {
            if (!cut.plane) return;
            const { base, at, low, high, size, flip } = section;
            const hair = size * 2e-5;
            // At either end nothing (or everything) is cut. Exactly on the
            // base, the cut is a hair inside what is kept, so that a face
            // lying in it is cut cleanly rather than flickering.
            let from = base.point.dot(base.normal) + at;
            if (at >= high) from += hair;
            else if (at <= low) from -= hair;
            else if (base.axis === undefined && at === 0) from += flip ? hair : -hair;
            local.normal.copy(base.normal).multiplyScalar(flip ? 1 : -1);
            local.constant = flip ? -from : from;
            cut.plane.copy(local).applyMatrix4(model.matrixWorld);
        }
        beforeRender.push(placeCut);
        // Where the bodies start and end along the base's normal, by their
        // own corners, so that the slider has no dead ends on a tilted plane.
        function measureReach() {
            const { base } = section;
            const start = base.point.dot(base.normal);
            const corner = new THREE.Vector3();
            let low = Infinity;
            let high = -Infinity;
            model.updateMatrixWorld(true);
            for (const mesh of meshes) {
                if (!isShown(mesh) || !within(mesh)) continue;
                const e = toModel(mesh).elements;
                const n = base.normal;
                // The normal in the body's own coordinates.
                corner.set(e[0] * n.x + e[1] * n.y + e[2] * n.z, e[4] * n.x + e[5] * n.y + e[6] * n.z, e[8] * n.x + e[9] * n.y + e[10] * n.z);
                const shift = e[12] * n.x + e[13] * n.y + e[14] * n.z - start;
                const { array } = mesh.geometry.attributes.position;
                for (let k = 0; k < array.length; k += 3) {
                    const d = array[k] * corner.x + array[k + 1] * corner.y + array[k + 2] * corner.z + shift;
                    if (d < low) low = d;
                    if (d > high) high = d;
                }
            }
            if (low > high) return false;
            // An end lying on the base, but for rounding, is on it.
            const round = (value) => (Math.abs(value) < (high - low) * 1e-5 ? 0 : value);
            section.low = round(low);
            section.high = round(high);
            section.size = Math.max(high - low, designBox().getSize(new THREE.Vector3()).length());
            // A plane clear of the bodies can still be cut from.
            if (base.axis === undefined) {
                section.low = Math.min(section.low, 0);
                section.high = Math.max(section.high, 0);
            }
            return true;
        }
        // Cuts along another base: an axis half way through the bodies,
        // anything else exactly where it lies.
        function setBase(base) {
            const was = section.base;
            section.base = base;
            if (!measureReach()) { section.base = was; return; }
            if (base.axis !== undefined) { section.at = (section.low + section.high) / 2; return; }
            // The side towards the viewer is what is cut away, unless that
            // is all there is (a sketch on the ground under a part).
            section.at = 0;
            section.flip = false;
            if (section.low === 0 && section.high > 0) {
                base.normal.negate();
                measureReach();
            }
        }
        const sectionItem = menuItem(inspectMenu, 'Section analysis', 'menuitemcheckbox', () => setSection(!cut.plane),
            'Cut the model open along a plane', TOOL_ICONS.section, 'S');
        function setSection(on) {
            if (on && !cut.plane) {
                // Opened again, it is where it was left.
                const first = !section.size;
                if (!measureReach()) return;
                section.at = first ? (section.low + section.high) / 2 : Math.min(section.high, Math.max(section.low, section.at));
                cut.plane = new THREE.Plane();
                renderer.localClippingEnabled = true;
            } else if (!on) {
                cut.plane = null;
                setPicking(false);
            }
            uniforms.uSection.value = on ? 1 : 0;
            sectionItem.setAttribute('aria-checked', String(on));
            sectionPanel.hidden = !on;
            if (on) drawSectionPanel();
            restyle();
        }
        sectionItem.setAttribute('aria-checked', 'false');

        // The bodies moved (the exploded view): the slider's ends follow and
        // the cut stays where it is.
        let showSection = () => {};
        function refreshSection() {
            if (!cut.plane || !measureReach()) return;
            section.at = Math.min(section.high, Math.max(section.low, section.at));
            showSection();
            render();
        }

        // Picking what to cut along in the view: a flat face, or a sketch or
        // construction plane that is shown.
        function setPicking(on, said = '') {
            section.picking = on;
            section.said = said;
            renderer.domElement.style.cursor = on ? 'crosshair' : '';
        }
        // The plane a sketch or construction plane lies in now, in the
        // design's axes, facing the viewer; null when it isn't flat.
        function planeOf({ name, object }) {
            const flat = object.userData.flat === undefined
                ? (object.userData.flat = planeThrough(object.geometry.attributes.position.array)) : object.userData.flat;
            if (!flat) return null;
            model.updateMatrixWorld(true);
            const matrix = toModel(object);
            return towardsViewer({
                name, object,
                point: flat.point.clone().applyMatrix4(matrix),
                normal: flat.normal.clone().transformDirection(matrix),
            });
        }
        function towardsViewer(base) {
            const view = camera.isOrthographicCamera ? camera.getWorldDirection(new THREE.Vector3())
                : model.localToWorld(base.point.clone()).sub(camera.position);
            if (base.normal.clone().transformDirection(model.matrixWorld).dot(view) > 1e-6) base.normal.negate();
            return base;
        }
        // Whether a point in a sketch's plane is inside its closed loops (a
        // line from it crosses them an odd number of times), or within
        // `near` of a curve. All in the sketch's own coordinates.
        function onSketch(object, point, near) {
            const { array } = object.geometry.attributes.position;
            const { normal } = object.userData.flat;
            const u = new THREE.Vector3(Math.abs(normal.x) < 0.9 ? 1 : 0, Math.abs(normal.x) < 0.9 ? 0 : 1, 0).cross(normal).normalize();
            const v = normal.clone().cross(u);
            const a = new THREE.Vector3();
            const b = new THREE.Vector3();
            let inside = false;
            for (let k = 0; k + 5 < array.length; k += 6) {
                a.fromArray(array, k).sub(point);
                b.fromArray(array, k + 3).sub(point);
                const [ax, ay, bx, by] = [a.dot(u), a.dot(v), b.dot(u), b.dot(v)];
                const [dx, dy] = [bx - ax, by - ay];
                const t = dx || dy ? Math.min(1, Math.max(0, -(ax * dx + ay * dy) / (dx * dx + dy * dy))) : 0;
                if (Math.hypot(ax + t * dx, ay + t * dy) < near) return true;
                if ((ay > 0) !== (by > 0) && ax - (ay * dx) / dy > 0) inside = !inside;
            }
            return inside;
        }
        function pickSection(event, rect) {
            const ray = raycaster.ray;
            const found = [];
            const hit = raycaster.intersectObjects(meshes, false).find(kept);
            for (const base of cutBases) {
                const { object, kind } = base;
                if (!isShown(object) || !within(object)) continue;
                if (kind === 'plane') {
                    const on = raycaster.intersectObject(object, false)[0];
                    if (on) found.push({ base, distance: on.distance });
                    continue;
                }
                if (!planeOf(base)) continue;
                const inverse = object.matrixWorld.clone().invert();
                const { point, normal } = object.userData.flat;
                const own = ray.clone().applyMatrix4(inverse);
                const at = own.intersectPlane(new THREE.Plane().setFromNormalAndCoplanarPoint(normal, point), new THREE.Vector3());
                if (at && onSketch(object, at, pixelSize(rect) * 8)) {
                    found.push({ base, distance: at.applyMatrix4(object.matrixWorld).distanceTo(ray.origin) });
                }
            }
            found.sort((a, b) => a.distance - b.distance);
            // A sketch or plane lying on a face counts as in front of it.
            const named = found.find(({ distance }) => !hit || distance <= hit.distance + section.size * 1e-3);
            let base = null;
            let said = 'Nothing flat there. Click a flat face, or a sketch or plane that is shown.';
            if (named) base = planeOf(named.base);
            else if (hit) {
                const face = pickFace();
                if (face ? face.normal && (!face.surface || face.surface.kind === 'plane') : hit.face) {
                    const normal = face ? face.normal.clone() : hit.face.normal.clone().transformDirection(toModel(hit.object));
                    base = towardsViewer({ name: 'the picked face', point: model.worldToLocal(hit.point.clone()), normal });
                } else said = 'That face is curved. Click a flat one.';
            }
            if (base) {
                setPicking(false);
                ignoreClicks = event.timeStamp + 400;
                setBase(base);
            } else section.said = said;
            drawSectionPanel();
            render();
        }

        function drawSectionPanel() {
            const { base } = section;
            const custom = base.axis === undefined;
            const head = el('div', 'rv-fusion-dialog-head');
            const title = el('span', 'rv-fusion-dialog-title');
            title.append(el('span', '', 'SECTION ANALYSIS'));
            const close = button('rv-fusion-dialog-close', '&times;', 'End the section');
            close.addEventListener('click', () => setSection(false));
            head.append(title, close);
            const body = el('div', 'rv-fusion-dialog-body');
            const buttons = el('div', 'rv-fusion-segmented');
            buttons.setAttribute('role', 'group');
            buttons.setAttribute('aria-label', 'Cut across');
            const choice = (text, tip, pressed, onChoose) => {
                const node = el('button', 'rv-fusion-tool', text);
                node.type = 'button';
                node.title = tip;
                node.setAttribute('aria-pressed', String(pressed));
                node.addEventListener('click', onChoose);
                buttons.append(node);
                return node;
            };
            const choose = (next) => {
                setPicking(false);
                setBase(next);
                drawSectionPanel();
                render();
            };
            for (const axis of AXES) choice(axis.name, `Cut across the ${axis.name} axis`, base === axis && !section.picking, () => choose(axis));
            choice('Pick', 'Cut along a flat face, sketch or plane you click', section.picking || (custom && !base.object), () => {
                setPicking(!section.picking);
                drawSectionPanel();
            });
            choice('Flip', 'Keep the other side', section.flip, (event) => {
                section.flip = !section.flip;
                event.currentTarget.setAttribute('aria-pressed', String(section.flip));
                showSection();
                render();
            });

            // Every construction plane and flat sketch by name, shown or not.
            const list = el('select', 'rv-fusion-section-list');
            list.setAttribute('aria-label', 'Cut along a construction plane or sketch');
            let flats = [];
            cutBasesChanged = () => {
                flats = cutBases.filter((one) => planeOf(one));
                list.hidden = !flats.length;
                const option = (text, value) => {
                    const node = el('option', '', text);
                    node.value = value;
                    return node;
                };
                // Two components can each have a Sketch1.
                const seen = new Map();
                for (const { name } of flats) seen.set(name, (seen.get(name) || 0) + 1);
                const called = ({ name, group }) => {
                    const component = components[componentGroups.indexOf(group)];
                    return seen.get(name) > 1 && component?.name ? `${name} in ${component.name}` : name;
                };
                list.replaceChildren(option('Along a plane or sketch…', ''));
                for (const [kind, label] of [['plane', 'Construction planes'], ['sketch', 'Sketches']]) {
                    const group = el('optgroup');
                    group.label = label;
                    flats.forEach((one, k) => { if (one.kind === kind) group.append(option(called(one), String(k))); });
                    if (group.children.length) list.append(group);
                }
                const now = flats.findIndex((one) => one.object === section.base.object);
                list.value = now < 0 ? '' : String(now);
            };
            cutBasesChanged();
            list.addEventListener('change', () => {
                const one = list.value && flats[Number(list.value)];
                choose(one ? planeOf(one) : AXES[2]);
            });

            const slider = el('input', 'rv-fusion-slider');
            slider.type = 'range';
            slider.min = '0';
            slider.max = '1000';
            slider.setAttribute('aria-label', 'Where to cut');
            const where = el('span', 'rv-fusion-param-value', '');
            const note = el('p', 'rv-fusion-dialog-note');
            showSection = () => {
                const { at, low, high, flip } = section;
                slider.value = String(Math.round(((at - low) / ((high - low) || 1)) * 1000));
                where.textContent = !custom ? `${base.name} = ${lengthText(at)}`
                    : at === 0 ? `On ${base.name}` : `${lengthText(at)} from ${base.name}`;
                // On the design's outside there is nothing to cut off yet,
                // or nothing left.
                const outside = custom && at === (flip ? low : high);
                const nothing = at === (flip ? high : low);
                note.textContent = section.picking ? (section.said || 'Click a flat face, or a sketch or plane that is shown. Esc to cancel.')
                    : outside ? 'This is the outside of the design. Move the slider to cut into it.'
                        : nothing ? 'Everything is cut away here. Move the slider, or flip it.'
                            : 'Cut faces are red. Measuring skips what is cut away.';
            };
            slider.addEventListener('input', () => {
                section.at = section.low + (section.high - section.low) * (Number(slider.value) / 1000);
                showSection();
                render();
            });
            showSection();
            const row = el('div', 'rv-fusion-param');
            const cell = el('dd');
            cell.append(where);
            row.append(el('dt', '', 'Plane'), cell);
            const params = el('dl', 'rv-fusion-params');
            params.append(row);
            body.append(buttons, list, slider, params, note);
            sectionPanel.replaceChildren(head, body);
        }
        escapes.push(() => {
            if (!cut.plane) return false;
            if (section.picking) { setPicking(false); drawSectionPanel(); } else setSection(false);
            return true;
        });

        // Overhang analysis, for 3D printing: faces pointing down more
        // steeply than the angle (from flat, measured from the build plate)
        // need supports. The model is printed the way up it is shown, on
        // its lowest point; faces resting there are the bed contact.
        const overhangPanel = card.querySelector('[data-fusion-overhang-panel]');
        const overhang = { on: false, angle: 45, key: '', stats: null };
        const overhangItem = menuItem(inspectMenu, 'Overhang analysis', 'menuitemcheckbox', () => setOverhang(!overhang.on),
            'Colour faces that need supports', TOOL_ICONS.overhang, 'O');
        overhangItem.setAttribute('aria-checked', 'false');
        function bedY() {
            let lowest = Infinity;
            for (const mesh of meshes) {
                if (!isShown(mesh) || !within(mesh)) continue;
                if (!mesh.geometry.boundingBox) mesh.geometry.computeBoundingBox();
                lowest = Math.min(lowest, mesh.geometry.boundingBox.clone().applyMatrix4(mesh.matrixWorld).min.y);
            }
            return Number.isFinite(lowest) ? lowest : 0;
        }
        beforeRender.push(() => { if (overhang.on) uniforms.uBedY.value = bedY(); });
        function setOverhang(on) {
            overhang.on = on;
            uniforms.uOverhang.value = on ? 1 : 0;
            overhangItem.setAttribute('aria-checked', String(on));
            overhangPanel.hidden = !on;
            overhang.key = '';
            if (on) drawOverhangPanel();
            restyle();
        }
        // The areas, worked out again whenever what is shown or where it
        // sits has changed.
        function overhangAreas() {
            const cosine = Math.cos(THREE.MathUtils.degToRad(overhang.angle));
            const bed = bedY();
            const [a, b, c] = [new THREE.Vector3(), new THREE.Vector3(), new THREE.Vector3()];
            const ab = new THREE.Vector3();
            const ac = new THREE.Vector3();
            let total = 0;
            let support = 0;
            let contact = 0;
            for (const mesh of meshes) {
                if (!isShown(mesh) || !within(mesh)) continue;
                const position = mesh.geometry.attributes.position;
                const index = mesh.geometry.index;
                const count = index ? index.count : position.count;
                for (let k = 0; k + 2 < count; k += 3) {
                    const at = (n) => (index ? index.getX(k + n) : k + n);
                    a.fromBufferAttribute(position, at(0)).applyMatrix4(mesh.matrixWorld);
                    b.fromBufferAttribute(position, at(1)).applyMatrix4(mesh.matrixWorld);
                    c.fromBufferAttribute(position, at(2)).applyMatrix4(mesh.matrixWorld);
                    ab.subVectors(b, a);
                    ac.subVectors(c, a);
                    const normal = ab.cross(ac);
                    const twice = normal.length();
                    if (!twice) continue;
                    const area = twice / 2;
                    total += area;
                    const down = -normal.y / twice;
                    if (down > 0.996 && Math.max(a.y, b.y, c.y) < bed + uniforms.uBedTolerance.value) contact += area;
                    else if (down > cosine) support += area;
                }
            }
            return { total, support, contact };
        }
        function drawOverhangPanel() {
            const stats = overhang.stats;
            const head = el('div', 'rv-fusion-dialog-head');
            const title = el('span', 'rv-fusion-dialog-title');
            title.append(el('span', '', 'OVERHANG ANALYSIS'));
            const close = button('rv-fusion-dialog-close', '&times;', 'End the analysis');
            close.addEventListener('click', () => setOverhang(false));
            head.append(title, close);
            const body = el('div', 'rv-fusion-dialog-body');
            const slider = el('input', 'rv-fusion-slider');
            slider.type = 'range';
            slider.min = '20';
            slider.max = '80';
            slider.value = String(overhang.angle);
            slider.setAttribute('aria-label', 'Steepest overhang printed without supports');
            slider.addEventListener('input', () => {
                overhang.angle = Number(slider.value);
                uniforms.uOverhangCos.value = Math.cos(THREE.MathUtils.degToRad(overhang.angle));
                overhang.key = '';
                render();
            });
            const list = el('dl', 'rv-fusion-params');
            const row = (label, value, hint, swatch) => {
                const item = el('div', 'rv-fusion-param');
                if (hint) item.title = hint;
                const cell = el('dd');
                cell.append(el('span', 'rv-fusion-param-value', value));
                const name = el('dt', '', label);
                if (swatch) name.prepend(el('span', `rv-fusion-swatch is-${swatch}`));
                item.append(name, cell);
                list.append(item);
            };
            const share = (part) => (stats.total ? ` (${((part / stats.total) * 100).toFixed(1)}%)` : '');
            row('Overhang angle', `${overhang.angle}\u00b0`, 'Steeper faces need supports. Most printers manage 45\u00b0');
            if (stats) {
                row('Needs support', `${(stats.support * 100).toFixed(0)} mm\u00b2${share(stats.support)}`, 'Down-facing area steeper than the overhang angle', 'support');
                row('On the build plate', `${(stats.contact * 100).toFixed(0)} mm\u00b2`, 'Flat area resting on the plate at the lowest point', 'contact');
            }
            body.append(slider, list, el('p', 'rv-fusion-dialog-note',
                'Printed as shown. Use the up button to try another way up.'));
            overhangPanel.replaceChildren(head, body);
        }
        afterRender.push(() => {
            if (!overhang.on) return;
            const key = meshes.filter((m) => isShown(m) && within(m)).map((m) => m.matrixWorld.elements.join()).join('|') + overhang.angle;
            if (key === overhang.key) return;
            overhang.key = key;
            overhang.stats = overhangAreas();
            const focused = overhangPanel.contains(document.activeElement) ? document.activeElement.className : null;
            drawOverhangPanel();
            if (focused) overhangPanel.querySelector(`.${focused.split(' ')[0]}`)?.focus();
        });
        escapes.push(() => {
            if (!overhang.on) return false;
            setOverhang(false);
            return true;
        });

        // Exploded view: each part (a component in an assembly, otherwise a
        // body) pushed out from the middle of the design, along the line from
        // there to its own middle, by the slider's amount. The parts' own
        // moves are kept; the explosion goes on top and comes off again.
        const explodePanel = card.querySelector('[data-fusion-explode-panel]');
        const explode = { on: false, amount: 0, parts: [], view: null };
        const explodeItem = menuItem(inspectMenu, 'Exploded view', 'menuitemcheckbox', () => setExplode(!explode.on),
            'Pull the parts apart', TOOL_ICONS.explode, 'E');
        explodeItem.setAttribute('aria-checked', 'false');
        function explodeParts() {
            const groups = componentGroups.slice(1).filter((g) => g && g.children.length);
            const parts = groups.length > 1 ? groups : meshes.map((mesh) => mesh.parent).filter(Boolean);
            const box = new THREE.Box3();
            parts.forEach((part) => box.expandByObject(part));
            const middle = box.getCenter(new THREE.Vector3());
            const size = box.getSize(new THREE.Vector3()).length() || 1;
            return parts.map((part) => {
                const own = new THREE.Box3().setFromObject(part).getCenter(new THREE.Vector3());
                let away = own.clone().sub(middle);
                if (away.length() < size * 1e-3) away = new THREE.Vector3(0, 0, 0);
                // In the part's parent's coordinates, as its position is.
                const parentTurn = new THREE.Matrix3().setFromMatrix4(part.parent.matrixWorld).invert();
                return { part, direction: away.applyMatrix3(parentTurn), size };
            });
        }
        let applied = [];
        // Where a part would be without the exploded view, so that Reset
        // puts parts moved while exploded back where they started.
        explodedOffset = (part) => applied.find((entry) => entry.part === part)?.offset || null;
        // The most the slider pulls apart, in the parts' distances from the
        // middle (times 1.5).
        const EXPLODE_MOST = 5;
        // The corners of the box around each shown body, on the screen.
        function shownCorners() {
            const out = [];
            model.updateMatrixWorld(true);
            for (const mesh of meshes) {
                if (!isShown(mesh) || !within(mesh)) continue;
                if (!mesh.geometry.boundingBox) mesh.geometry.computeBoundingBox();
                const { min, max } = mesh.geometry.boundingBox;
                for (let k = 0; k < 8; k++) {
                    out.push(new THREE.Vector3(k & 1 ? max.x : min.x, k & 2 ? max.y : min.y, k & 4 ? max.z : min.z).applyMatrix4(mesh.matrixWorld));
                }
            }
            return out;
        }
        function inView() {
            camera.updateMatrixWorld();
            return shownCorners().every((point) => {
                const p = point.project(camera);
                return Math.abs(p.x) <= 1.02 && Math.abs(p.y) <= 1.02 && Math.abs(p.z) <= 1;
            });
        }
        // How the view is zoomed and aimed, whichever way it is turned.
        const viewKey = () => [camera.isOrthographicCamera, camera.zoom, camera.position.distanceTo(controls.target).toPrecision(5),
            ...controls.target.toArray().map((v) => v.toPrecision(5))].join();
        // Keeps parts that spread out in view, zooming out from the same
        // side; a view the reviewer has zoomed in or moved is left alone.
        function followExplode(followed) {
            if (followed && !inView()) fit(camera.position.clone().sub(controls.target));
            if (!camera.isOrthographicCamera) return;
            const ours = explode.view === viewKey();
            // Parts can come out past the camera, which would cut them off.
            // Standing further back changes nothing else in this view.
            const view = camera.getWorldDirection(new THREE.Vector3());
            let nearest = Infinity;
            let furthest = 0;
            for (const point of shownCorners()) {
                const depth = point.sub(camera.position).dot(view);
                nearest = Math.min(nearest, depth);
                furthest = Math.max(furthest, depth);
            }
            const back = camera.near * 2 - nearest;
            if (!(back > 0) || !Number.isFinite(back)) return;
            const step = back + (furthest - nearest) * 0.5;
            camera.position.addScaledVector(view, -step);
            camera.far = Math.max(camera.far, (furthest + step) * 2);
            camera.updateProjectionMatrix();
            controls.update();
            if (ours) explode.view = viewKey();
        }
        function applyExplode() {
            const followed = explode.view === viewKey() || inView();
            moveExploded();
            if (explode.on) followExplode(followed);
            else if (explode.view) {
                // Together again: back in close, if this view was framed for
                // the parts pulled apart.
                if (explode.view === viewKey()) fit(camera.position.clone().sub(controls.target));
                explode.view = null;
            }
            refreshSection();
        }
        function moveExploded() {
            applied.forEach(({ part, offset }) => part.position.sub(offset));
            applied = [];
            if (!explode.on || !explode.amount) { render(); return; }
            for (const { part, direction } of explode.parts) {
                const offset = direction.clone().multiplyScalar(explode.amount * 1.5);
                part.position.add(offset);
                applied.push({ part, offset });
            }
            if (selected) placePivot();
            render();
        }
        function setExplode(on) {
            if (on && !explode.on) {
                model.updateMatrixWorld(true);
                explode.parts = explodeParts();
                if (explode.parts.length < 2) return;
            }
            explode.on = on;
            if (!on) explode.amount = 0;
            explodeItem.setAttribute('aria-checked', String(on));
            explodePanel.hidden = !on;
            if (on) {
                const head = el('div', 'rv-fusion-dialog-head');
                const title = el('span', 'rv-fusion-dialog-title');
                title.append(el('span', '', 'EXPLODED VIEW'));
                const close = button('rv-fusion-dialog-close', '&times;', 'Put the parts back together');
                close.addEventListener('click', () => setExplode(false));
                head.append(title, close);
                const body = el('div', 'rv-fusion-dialog-body');
                const slider = el('input', 'rv-fusion-slider');
                slider.type = 'range';
                slider.min = '0';
                slider.max = '1000';
                // Squared, so that small distances are still easy to set.
                const place = () => { slider.value = String(Math.round(Math.sqrt(explode.amount / EXPLODE_MOST) * 1000)); };
                slider.setAttribute('aria-label', 'How far apart');
                slider.addEventListener('input', () => {
                    explode.amount = (Number(slider.value) / 1000) ** 2 * EXPLODE_MOST;
                    applyExplode();
                });
                body.append(slider, el('p', 'rv-fusion-dialog-note',
                    `${explode.parts.length} parts pulled apart. Close to put them back.`));
                explodePanel.replaceChildren(head, body);
                if (!explode.amount) explode.amount = 0.4;
                place();
            }
            applyExplode();
        }
        escapes.push(() => {
            if (!explode.on) return false;
            setExplode(false);
            return true;
        });

        // Isolate: only the selection is drawn (and can be picked) until it
        // is switched off. The browser's light bulbs are left as they were.
        const isolateButton = tools.querySelector('[data-fusion-isolate]');
        const hiddenForIsolate = [];
        beforeRender.push(() => {
            isolateButton.hidden = !(selected || isolated);
            if (!isolated) return;
            model.traverse((object) => {
                if (object.parent === picked || !object.visible || !(object.isMesh || object.isLineSegments || object.isLine)) return;
                if (object.parent === marks || within(object)) return;
                object.visible = false;
                hiddenForIsolate.push(object);
            });
        });
        afterRender.push(() => {
            while (hiddenForIsolate.length) hiddenForIsolate.pop().visible = true;
        });
        function setIsolate(on) {
            isolated = on ? selected : null;
            isolateButton.setAttribute('aria-pressed', String(Boolean(isolated)));
            relabel(isolateButton, isolated ? 'Show all' : 'Isolate');
            isolateButton.title = isolated ? 'Show everything again (I)' : 'Show only the selection (I)';
            if (overhang.on) overhang.key = '';
            // Frame what is left, from where the view is now.
            fit(camera.position.clone().sub(controls.target));
        }
        isolateButton.addEventListener('click', () => setIsolate(!isolated && Boolean(selected)));
        escapes.push(() => {
            if (!isolated) return false;
            setIsolate(false);
            return true;
        });

        // S, O, E and I, like F, while the pointer is over the viewer.
        document.addEventListener('keydown', (event) => {
            if (event.metaKey || event.ctrlKey || event.altKey || event.repeat) return;
            if (/^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName) || event.target.isContentEditable) return;
            if (!viewerKeys()) return;
            const key = event.key.toLowerCase();
            if (key === 's') setSection(!cut.plane);
            else if (key === 'o') setOverhang(!overhang.on);
            else if (key === 'i' && (selected || isolated)) setIsolate(!isolated);
            else if (key === 'e') setExplode(!explode.on);
            else return;
            // Taken before the review page's own keys (S skips, E ends the
            // session), as F is.
            event.preventDefault();
            event.stopPropagation();
        }, { capture: true, signal: stop.signal });

        function resize() {
            const width = stage.clientWidth;
            const height = stage.clientHeight;
            if (!width || !height) return;
            renderer.setSize(width, height);
            perspective.aspect = width / height;
            perspective.updateProjectionMatrix();
            sizeOrthographic(orthographic.top);
            render();
        }
        const observer = new ResizeObserver(resize);
        observer.observe(stage);
        cleanups.push(() => observer.disconnect());
        resize();
        fit();

        // What each face is exactly (a cylinder of this radius, ...), for
        // measuring, worked out once the design is on screen.
        if (design.exactFaces) {
            const later = setTimeout(() => {
                design.exactFaces().then((found) => {
                    if (destroyed || !found) return;
                    for (const mesh of meshes) mesh.userData.surfaces = mesh.userData.source?.faceSurfaces || mesh.userData.surfaces;
                }).catch(() => { /* measuring still reads the display mesh */ });
            }, 200);
            cleanups.push(() => clearTimeout(later));
        }

        // The timeline rolled back: sketches made after the marker hidden,
        // and, where the reader knows how the model looked then, the bodies
        // it replaces hidden and that model drawn in their place.
        const rolledSketches = new Map();
        const rolledBodies = new Map();
        const rolledObjects = [];
        function rollSketches(later) {
            for (const [object, was] of rolledSketches) object.visible = was;
            rolledSketches.clear();
            for (const name of later) {
                const object = sketchesByName.get(name);
                if (!object || rolledSketches.has(object)) continue;
                rolledSketches.set(object, object.visible);
                object.visible = false;
            }
            changed();
        }
        function rollBodies(list, replaces) {
            for (const object of rolledObjects) {
                object.removeFromParent();
                const at = meshes.indexOf(object.children[0]);
                if (at >= 0) meshes.splice(at, 1);
                object.traverse((part) => { part.geometry?.dispose(); part.material?.dispose(); });
            }
            rolledObjects.length = 0;
            for (const [object, was] of rolledBodies) {
                object.visible = was;
                rows.get(object)?.classList.remove('is-rolled');
            }
            rolledBodies.clear();
            if (isolated) setIsolate(false);
            if (list) {
                // As the editors list only what exists at the marker, the
                // bodies it replaces are dimmed in the browser.
                for (const { body, object } of everyBody) {
                    if (!replaces(body)) continue;
                    rolledBodies.set(object, object.visible);
                    object.visible = false;
                    rows.get(object)?.classList.add('is-rolled');
                }
                // Saved hidden stays hidden, unless all of it was (as for
                // the finished model).
                const allOff = list.length && list.every(({ body }) => body.hidden);
                for (const { component, body } of list) {
                    const object = bodyObject(body, body.name || 'Body');
                    if (body.hidden && !allOff) object.visible = false;
                    (componentGroups[component] || model).add(object);
                    rolledObjects.push(object);
                    meshes.push(object.children[0]);
                }
            }
            // The new bodies take the current style, section and overhang.
            dressed = -1;
            overhang.key = '';
            if (destroyed) return;
            if (selected) select(null);
            changed();
        }
        cleanups.push(() => rollBodies(null));

        return {
            rollSketches,
            rollBodies,
            // Sketches that arrive after the design (Onshape's), or word that
            // they couldn't be read; `tell` hears how many there are.
            sketchesArrived(list, failed, tell) {
                lateSketches?.whenCounted(tell);
                lateSketches?.arrived(list, failed);
            },
            planesArrived,
            // Lights up the named sketch, or clears the light when there's none.
            pick(name) {
                picked.clear();
                const sketch = name && sketchesByName.get(name);
                if (sketch) {
                    const line = new THREE.LineSegments(sketch.geometry, new THREE.LineBasicMaterial({ color: PICKED, depthTest: false }));
                    line.userData = sketch.userData;
                    line.renderOrder = 10;
                    picked.add(line);
                }
                render();
                return Boolean(sketch);
            },
        };
    }

    // A read-only dialog in the feature dialog's place: a title, rows of
    // label, value and (on hover) what it is, any extra nodes, and a note.
    function showSheet({ icon, title, name, rows = [], nodes = [], note }) {
        clearStep();
        const head = el('div', 'rv-fusion-dialog-head');
        const heading = el('span', 'rv-fusion-dialog-title');
        heading.innerHTML = icon;
        heading.append(el('span', '', title.toUpperCase()), el('span', 'rv-fusion-dialog-name', name));
        const close = button('rv-fusion-dialog-close', '&times;', 'Close');
        close.addEventListener('click', () => hideFeature());
        head.append(heading, close);
        const body = el('div', 'rv-fusion-dialog-body');
        if (rows.length) {
            const list = el('dl', 'rv-fusion-params rv-fusion-sheet');
            for (const [label, value, hint] of rows) {
                const row = el('div', 'rv-fusion-param');
                if (hint) row.title = hint;
                const cell = el('dd');
                cell.append(el('span', 'rv-fusion-param-value', value));
                row.append(el('dt', '', label), cell);
                list.append(row);
            }
            body.append(list);
        }
        body.append(...nodes);
        if (note) body.append(el('p', 'rv-fusion-dialog-note', note));
        dialog.replaceChildren(head, body);
        dialog.hidden = false;
    }

    // The picture Fusion saved with the design, made once into a URL that
    // goes when the viewer does.
    let pictureUrl = null;
    function showPicture() {
        const image = el('img', 'rv-fusion-picture');
        image.src = pictureUrl;
        image.alt = 'The picture saved with the design';
        showSheet({ icon: PICTURE_ICON, title: 'Saved picture', name: 'from the file', nodes: [image],
            note: app.name === 'Fusion' ? 'Saved by Fusion with the design.' : 'Saved with the file.' });
    }

    // A read-only take on Fusion's Edit Feature dialog.
    function showFeature(step, lit) {
        const kind = step.kind || kindOf(step.name);
        const head = el('div', 'rv-fusion-dialog-head');
        const title = el('span', 'rv-fusion-dialog-title');
        title.innerHTML = ICONS[kind];
        title.append(el('span', '', (step.title || TITLES[kind]).toUpperCase()), el('span', 'rv-fusion-dialog-name', step.name));
        const close = button('rv-fusion-dialog-close', '&times;', 'Close');
        close.addEventListener('click', () => hideFeature());
        head.append(title, close);

        const body = el('div', 'rv-fusion-dialog-body');
        // FreeCAD saves each setting, so its steps carry them; Fusion's are
        // worked out from the parameters.
        const settings = step.settings || settingsOf(step, kind);
        if (settings.length) {
            const list = el('dl', 'rv-fusion-params rv-fusion-settings');
            for (const [label, value] of settings) {
                const row = el('div', 'rv-fusion-param');
                const cell = el('dd');
                cell.append(el('span', 'rv-fusion-param-value rv-fusion-setting', value));
                row.append(el('dt', '', label), cell);
                list.append(row);
            }
            body.append(list);
        }
        if (step.parameters.length) {
            const list = el('dl', 'rv-fusion-params');
            for (const parameter of step.parameters) {
                const row = el('div', 'rv-fusion-param');
                const value = el('dd');
                value.append(el('span', 'rv-fusion-param-value', parameter.expression), el('span', 'rv-fusion-param-name', parameter.name));
                row.append(el('dt', '', roleLabel(parameter.role)), value);
                list.append(row);
            }
            body.append(list);
        } else {
            body.append(el('p', 'rv-fusion-dialog-empty', step.sketch && kind === 'sketch'
                ? 'This sketch has no dimensions.'
                : 'This feature has no numeric parameters.'));
        }
        const notes = [];
        if (lit) notes.push('Shown in orange in the canvas.');
        notes.push(app.featureNote(step));
        body.append(el('p', 'rv-fusion-dialog-note', notes.join(' ')));
        dialog.replaceChildren(head, body);
        dialog.hidden = false;
    }

    let clearStep = () => {};
    // Set by the scene when the timeline is loaded on request.
    let timelineArrived = null;
    function hideFeature() {
        if (dialog.hidden) return false;
        dialog.hidden = true;
        clearStep();
        return true;
    }
    escapes.push(hideFeature);

    // A timeline that costs a request (Onshape's feature list) is asked for
    // as the design opens, or waits for a click where the app says so; then
    // it is drawn as any other.
    function timelineOnRequest(design, viewer, summarize) {
        const bar = card.querySelector('[data-fusion-timeline]');
        const label = bar.querySelector('[data-fusion-step]');
        const load = button('rv-fusion-load-timeline', '', app.timelineButtonTitle || 'Load the timeline');
        load.removeAttribute('aria-label');
        load.textContent = app.timelineButton || 'Load the timeline';
        decorate(load, TOOL_ICONS.list);
        label.replaceChildren(load);
        label.hidden = false;
        load.addEventListener('click', async () => {
            load.disabled = true;
            load.classList.add('is-busy');
            relabel(load, 'Loading…');
            try {
                const answer = await app.loadTimeline();
                if (destroyed) return;
                const steps = Array.isArray(answer) ? answer : answer.steps;
                design.timeline = steps;
                label.replaceChildren();
                label.hidden = true;
                summarize();
                viewer?.sketchesArrived(answer.sketches || [], Boolean(answer.sketchesFailed), summarize);
                viewer?.planesArrived(answer.planes);
                timelineArrived?.(steps);
                timeline(steps, viewer, design);
            } catch (error) {
                if (destroyed) return;
                viewer?.sketchesArrived([], true, summarize);
                load.disabled = false;
                load.classList.remove('is-busy');
                relabel(load, app.timelineButton || 'Load the timeline');
                label.append(` Couldn't load it: ${error.body?.message || error.message}`);
            }
        });
        if (!app.timelineOnClick) load.click();
    }

    function timeline(steps, viewer, design) {
        const bar = card.querySelector('[data-fusion-timeline]');
        const track = bar.querySelector('[data-fusion-steps]');
        const label = bar.querySelector('[data-fusion-step]');
        if (!steps.length) {
            label.textContent = app.noTimeline;
            label.hidden = false;
            return;
        }
        let current = null;
        clearStep = () => {
            current?.classList.remove('is-current');
            current = null;
            viewer?.pick(null);
        };
        const items = [];
        steps.forEach((step, k) => {
            const kind = step.kind || kindOf(step.name);
            const item = button(`rv-fusion-step is-${kind}`, ICONS[kind], `${step.name} (step ${k + 1} of ${steps.length})`);
            item.addEventListener('click', () => {
                if (current === item) { hideFeature(); return; }
                current?.classList.remove('is-current');
                current = item;
                item.classList.add('is-current');
                item.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                // A sketch lights itself up; a FreeCAD feature its profile.
                const lit = viewer ? viewer.pick(step.sketch || step.kind === 'plane' ? step.name : step.profile || null) : false;
                showFeature(step, lit);
            });
            track.append(item);
            items.push(item);
        });
        // One row that scrolls sideways; a plain mouse wheel scrolls it too.
        track.addEventListener('wheel', (event) => {
            if (event.ctrlKey || Math.abs(event.deltaX) >= Math.abs(event.deltaY)) return;
            if (track.scrollWidth <= track.clientWidth) return;
            event.preventDefault();
            track.scrollLeft += event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
        }, { passive: false });
        historyMarker(steps, viewer, design, track, label, items);
    }

    // Fusion's history marker: dragged back along the timeline (or moved by
    // the buttons beside it or the arrow keys), it shows the design as it
    // was after that step. Steps after it are dimmed and sketches made after
    // it hidden; where the reader can say how the model looked then (a
    // FreeCAD file keeps each feature's shape, Onshape can be asked), the
    // model rolls back too, once the marker stops.
    function historyMarker(steps, viewer, design, track, label, items) {
        const total = steps.length;
        if (!viewer || !total || design?.noRollback) return;
        const row = el('div', 'rv-fusion-timeline-row');
        track.replaceWith(row);
        const play = el('div', 'rv-fusion-play');
        let at = total;
        const controls = [
            ['first', 'Back to the start (Home)', () => 0],
            ['back', 'One step back (←)', () => at - 1],
            ['forward', 'One step forward (→)', () => at + 1],
            ['last', 'To the end (End)', () => total],
        ].map(([name, title, to]) => {
            const control = button('rv-fusion-play-button', PLAY_ICONS[name], title);
            control.addEventListener('click', () => go(to(), true));
            play.append(control);
            return control;
        });
        row.append(play, track);
        const marker = el('span', 'rv-fusion-marker');
        marker.tabIndex = 0;
        marker.title = 'Drag back to see the design as it was';
        marker.setAttribute('role', 'slider');
        marker.setAttribute('aria-label', 'History marker');
        marker.setAttribute('aria-valuemin', '0');
        marker.setAttribute('aria-valuemax', String(total));
        let token = 0;
        let pending = null;
        const say = (text) => {
            showText(label, text);
            label.hidden = !text;
            label.classList.toggle('is-rolled', Boolean(text));
        };
        const place = (k) => {
            at = Math.max(0, Math.min(total, k));
            // Moving the marker in the page takes the keyboard focus off it.
            const focused = document.activeElement === marker;
            track.insertBefore(marker, items[at] || null);
            if (focused) marker.focus({ preventScroll: true });
            items.forEach((item, i) => item.classList.toggle('is-rolled', i >= at));
            marker.setAttribute('aria-valuenow', String(at));
            marker.setAttribute('aria-valuetext', at === total ? 'The end of the history' : `After step ${at} of ${total}`);
            const lost = controls.includes(document.activeElement);
            controls[0].disabled = controls[1].disabled = at === 0;
            controls[2].disabled = controls[3].disabled = at === total;
            // A button that just turned itself off hands the keys to the marker.
            if (lost && document.activeElement?.disabled) marker.focus({ preventScroll: true });
            // Scrolled into view within the timeline only, never the page.
            const strip = track.getBoundingClientRect();
            const bar = marker.getBoundingClientRect();
            if (bar.left < strip.left) track.scrollLeft -= strip.left - bar.left + 12;
            else if (bar.right > strip.right) track.scrollLeft += bar.right - strip.right + 12;
        };
        // Sketches follow the marker as it moves; the model (meshing, or a
        // request) waits until it settles.
        const go = (k, settle) => {
            place(k);
            // (By name: a sketch, or a drawing such as FreeCAD's Draft
            // shapes, made after the marker.)
            viewer.rollSketches(steps.slice(at).map((step) => step.name));
            clearTimeout(pending);
            const mine = ++token;
            if (at === total) {
                viewer.rollBodies(null);
                say('');
                return;
            }
            const where = `Step ${at} of ${total}${at ? `: ${steps[at - 1].name}` : ''}.`;
            if (!design?.rollback) {
                say(`${where} ${app.rollbackNote || 'Only sketches roll back in this file.'}`);
                return;
            }
            if (!settle) { say(where); return; }
            say(`${where} Loading…`);
            pending = setTimeout(async () => {
                if (destroyed) return;
                try {
                    const state = await design.rollback(at);
                    if (destroyed || mine !== token) return;
                    viewer.rollBodies(state.bodies, state.replaces);
                    say(state.note ? `${where} ${state.note}` : where);
                } catch (error) {
                    if (destroyed || mine !== token) return;
                    say(`${where} Couldn't load this step: ${error.body?.message || error.message}.`);
                }
            }, 200);
        };
        cleanups.push(() => { clearTimeout(pending); token++; });
        // The marker moves in the page as it is dragged, which would drop
        // pointer capture, so the drag is followed on the window.
        marker.addEventListener('pointerdown', (event) => {
            if (event.button !== 0) return;
            event.preventDefault();
            marker.focus();
            marker.classList.add('is-dragging');
            const drag = new AbortController();
            const move = (moved) => {
                const k = items.filter((item) => {
                    const box = item.getBoundingClientRect();
                    return box.left + box.width / 2 < moved.clientX;
                }).length;
                if (k !== at) go(k, Boolean(design?.rollbackLive));
            };
            const up = () => {
                drag.abort();
                marker.classList.remove('is-dragging');
                if (!destroyed) go(at, true);
            };
            window.addEventListener('pointermove', move, { signal: drag.signal });
            window.addEventListener('pointerup', up, { signal: drag.signal });
            window.addEventListener('pointercancel', up, { signal: drag.signal });
            cleanups.push(() => drag.abort());
        });
        marker.addEventListener('keydown', (event) => {
            const to = { ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: total }[event.key];
            if (to === undefined) return;
            event.preventDefault();
            event.stopPropagation();
            go(to, true);
        });
        place(total);
    }

    return handle;
}
