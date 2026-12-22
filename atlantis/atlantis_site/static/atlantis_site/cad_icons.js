// The CAD viewer's icons here, in place of the package's own (cad.js passes
// them). What each is for is in @arcaege/caca's icons.js.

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
const steps = {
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

const tree = {
    body: SVG('<path d="M2.5 5L8 2.5 13.5 5v6L8 13.5 2.5 11z" fill="#c3cad2" stroke="#5b6570" stroke-width=".8"/><path d="M2.5 5L8 7.5 13.5 5M8 7.5v6" fill="none" stroke="#5b6570" stroke-width=".8"/>'),
    component: SVG('<rect x="2" y="2.5" width="12" height="11" rx="1" fill="#fff" stroke="#5b6570"/><path d="M2 5.5h12" stroke="#5b6570"/><rect x="4.5" y="7.5" width="7" height="4" fill="#c3cad2" stroke="#5b6570" stroke-width=".7"/>'),
    folder: SVG('<path d="M1.5 4h5l1.3 1.5h6.7v8h-13z" fill="#f3c759" stroke="#a07a17" stroke-width=".8"/>'),
    origin: SVG('<path d="M3 13V3M3 13h10M3 13l6-4" fill="none" stroke="#5b6570" stroke-width="1.2"/><path d="M3 3l-1.5 2h3zM13 13l-2-1.5v3z" fill="#5b6570"/>'),
    view: SVG('<rect x="1.5" y="3.5" width="9" height="9" rx="1" fill="#e3effb" stroke="#2f7fd1"/><path d="M10.5 6.5l4-2v7l-4-2z" fill="#9cc3ea" stroke="#2f7fd1" stroke-width=".8"/>'),
    setting: SVG('<circle cx="8" cy="8" r="3" fill="none" stroke="#5b6570" stroke-width="1.4"/><path d="M8 1.5v2.5M8 12v2.5M1.5 8H4M12 8h2.5M3.4 3.4l1.8 1.8M10.8 10.8l1.8 1.8M3.4 12.6l1.8-1.8M10.8 5.2l1.8-1.8" stroke="#5b6570" stroke-width="1.3"/>'),
    picture: SVG('<rect x="1.5" y="2.5" width="13" height="11" rx="1" fill="#e3effb" stroke="#2f7fd1"/><path d="M2.5 12l4-4.5 3 3 2-2 2.5 3.5z" fill="#9cc3ea" stroke="#2f7fd1" stroke-width=".6"/><circle cx="11" cy="5.5" r="1.2" fill="#f2a93b"/>'),
    bulb: SVG('<path class="bulb-glass" d="M8 1.8a4.2 4.2 0 0 0-2.4 7.6c.5.4.7.9.7 1.4v.7h3.4v-.7c0-.5.2-1 .7-1.4A4.2 4.2 0 0 0 8 1.8z"/><path d="M6.3 13h3.4M6.8 14.6h2.4" stroke="#6b737c" stroke-width="1.1"/>'),
    info: SVG('<circle cx="8" cy="8" r="6.2" fill="none" stroke="currentColor" stroke-width="1.2"/><path d="M8 7v4.5" stroke="currentColor" stroke-width="1.5"/><circle cx="8" cy="4.9" r=".95" fill="currentColor"/>'),
    caret: SVG('<path d="M5.5 4l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.5"/>'),
    home: SVG('<path d="M2 8.2L8 2.8l6 5.4M4 7v6.5h3v-4h2v4h3V7" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>'),
    turn: SVG('<path d="M8 3.5L13 11H3z" fill="currentColor"/>'),
};

// Toolbar and menu icons: thin strokes in the text colour, so they follow
// the button's state and the light and dark themes.
const LINE = (d, extra = '') => SVG(`<path d="${d}" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>${extra}`);
const tools = {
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

// The history marker's buttons, drawn like the timeline's playback controls.
const play = {
    first: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 3v10M12.5 3.5 6 8l6.5 4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
    back: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M11 3.5 4.5 8l6.5 4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
    forward: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5 11.5 8 5 12.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
    last: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M12 3v10M3.5 3.5 10 8l-6.5 4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>',
};

// The archive's file list.
const files = {
    folder: SVG('<path d="M1.5 4h5l1.3 1.5h6.7v8h-13z" fill="#f3c759" stroke="#a07a17" stroke-width=".8"/>'),
    file: SVG('<path d="M3.5 1.5h6l3 3v10h-9z" fill="#fff" stroke="#8a929b"/><path d="M9.5 1.5v3h3" fill="none" stroke="#8a929b"/>'),
    design: SVG('<path d="M3.5 1.5h6l3 3v10h-9z" fill="#e3effb" stroke="#2f7fd1"/><path d="M5.5 9.5L8 8l2.5 1.5v3L8 14l-2.5-1.5z" fill="#d9b36c" stroke="#7a5a22" stroke-width=".6"/>'),
    download: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.5v8M4.5 7 8 10.5 11.5 7M3 13.5h10" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
};

export const icons = { steps, tree, tools, play, files };
