// caca's own resizable file list, copied as it is from its site
// (https://github.com/hackclub/caca, site/src/file-list.js, GPL-3.0), which
// isn't part of the @arcaege/caca package. review.css has its styles, under
// rv-files-full.

// The edge between the list of files and the one being shown: dragged, or moved
// with the arrow keys, it sets how wide the list is, kept for next time. A
// double click puts it back. style.css keeps the width within the page.
const KEY = 'caca-files-width';
const STEP = 24;

export function resizable(box) {
    const pane = box.querySelector('.cad-files-pane');
    const edge = document.createElement('div');
    edge.className = 'files-edge';
    edge.tabIndex = 0;
    edge.title = 'Drag to resize. Double-click to reset.';
    edge.setAttribute('role', 'separator');
    edge.setAttribute('aria-orientation', 'vertical');
    edge.setAttribute('aria-label', 'Width of the file list');
    const width = () => Math.round(pane.getBoundingClientRect().width);
    const set = (to) => {
        if (to) box.style.setProperty('--files-width', `${Math.round(to)}px`);
        else box.style.removeProperty('--files-width');
        edge.setAttribute('aria-valuenow', String(width()));
    };
    const keep = () => {
        try {
            if (box.style.getPropertyValue('--files-width')) localStorage.setItem(KEY, String(width()));
            else localStorage.removeItem(KEY);
        } catch { /* kept until the page closes */ }
    };
    box.append(edge);
    let saved = 0;
    try { saved = Number(localStorage.getItem(KEY)); } catch { /* storage is off */ }
    set(saved > 0 && saved < 10_000 ? saved : 0);

    // Where on the edge it was picked up, so that it doesn't jump.
    let grip = null;
    edge.addEventListener('pointerdown', (event) => {
        if (event.button) return;
        event.preventDefault();
        edge.focus();
        edge.setPointerCapture(event.pointerId);
        grip = event.clientX - pane.getBoundingClientRect().right;
        edge.classList.add('is-dragging');
    });
    edge.addEventListener('pointermove', (event) => {
        if (grip !== null) set(Math.max(1, event.clientX - grip - box.getBoundingClientRect().left));
    });
    const drop = () => {
        if (grip === null) return;
        grip = null;
        edge.classList.remove('is-dragging');
        // What the page had room for, not where the pointer went.
        set(width());
        keep();
    };
    edge.addEventListener('pointerup', drop);
    edge.addEventListener('pointercancel', drop);
    edge.addEventListener('dblclick', () => { set(0); keep(); });
    edge.addEventListener('keydown', (event) => {
        const by = { ArrowLeft: -STEP, ArrowRight: STEP }[event.key];
        if (!by) return;
        event.preventDefault();
        set(Math.max(1, width() + by));
        set(width());
        keep();
    });
}
