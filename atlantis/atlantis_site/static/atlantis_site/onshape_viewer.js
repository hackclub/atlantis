import { init as fusionViewer, showText } from './fusion_viewer.js';
import { uncFor } from './cad.js';

// The Onshape card on the review pages (root/_rv_onshape.html). The document
// is read through the site by unc's Onshape plugin (onshape_plugin.js). Its
// Part Studios and Assemblies are tabs along the bottom, as in Onshape; each
// one opens in the viewer the Fusion card uses, with its browser, measuring,
// properties and feature list.

const SVG = (inner) => `<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">${inner}</svg>`;
// Fixed markup in the spirit of Onshape's own tab icons, never file data.
const TAB_ICONS = {
    PARTSTUDIO: SVG('<path d="M2.5 5.5L8 3l5.5 2.5v5.5L8 13.5 2.5 11z" fill="#9cc3ea" stroke="#1f5fa8" stroke-width=".9"/><path d="M2.5 5.5L8 8l5.5-2.5M8 8v5.5" fill="none" stroke="#1f5fa8" stroke-width=".9"/>'),
    ASSEMBLY: SVG('<path d="M1.5 6.5l4-2 4 2v4l-4 2-4-2z" fill="#a9d7a1" stroke="#2f7a3a" stroke-width=".9"/><path d="M7.5 4.5l4-2 3 1.5v4l-3 1.5" fill="#d6ecd2" stroke="#2f7a3a" stroke-width=".9"/>'),
};

const ONSHAPE = {
    name: 'Onshape',
    properties: true,
    bodiesLabel: 'Parts',
    bodyWords: ['part', 'parts'],
    componentWord: 'instances',
    hiddenNote: (label) => `${label} is hidden in the document.`,
    noTimeline: 'No features in this tab.',
    history: (count) => (count ? `${count} feature${count === 1 ? '' : 's'}` : 'no features'),
    featureNote: (step) => (step.state ? `${step.state}. ` : '') + 'Read-only, as Onshape gave it.',
};

function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

export function init(card) {
    if (card.dataset.onshapeStarted) return;
    card.dataset.onshapeStarted = '1';
    const statusLine = card.querySelector('[data-onshape-status]');
    const summary = card.querySelector('[data-onshape-summary]');
    const strip = card.querySelector('[data-onshape-tabs]');
    const preview = card.querySelector('[data-onshape-preview]');
    const template = card.querySelector('[data-onshape-viewer-template]');
    const connect = card.querySelector('[data-onshape-connect]');
    const foot = card.querySelector('[data-onshape-foot]');
    const status = (text) => { statusLine.hidden = !text; showText(statusLine, text); };

    let current = null;
    let picked = null;

    function showTab(entry, button) {
        const { tab } = entry;
        picked?.classList.remove('is-selected');
        picked?.setAttribute('aria-selected', 'false');
        picked = button;
        button.classList.add('is-selected');
        button.setAttribute('aria-selected', 'true');
        current?.destroy();
        current = null;
        status('');
        const host = el('div', 'rv-zip-viewer rv-onshape-viewer');
        const head = el('div', 'rv-zip-viewer-head');
        head.append(el('span', 'rv-zip-viewer-name', tab.name), el('span', 'rv-zip-viewer-summary', ''));
        head.lastChild.dataset.fusionSummary = '';
        host.append(head, template.content.cloneNode(true));
        if (tab.type === 'ASSEMBLY') {
            host.querySelector('[data-fusion-pane-title]').textContent = 'Instances';
            host.querySelector('.rv-fusion-browser').setAttribute('aria-label', 'Instances');
            host.querySelector('[data-fusion-timeline]').setAttribute('aria-label', 'Mates');
        }
        preview.replaceChildren(host);
        preview.hidden = false;
        current = fusionViewer(host, {
            ...ONSHAPE,
            noTimeline: tab.type === 'ASSEMBLY' ? 'No mates in this assembly.' : ONSHAPE.noTimeline,
            history: tab.type === 'ASSEMBLY'
                ? (count) => (count ? `${count} mate${count === 1 ? '' : 's'}` : 'no mates')
                : ONSHAPE.history,
            async open(options) {
                const design = await entry.open(options);
                // Said once the parts are placed, so their progress lines
                // don't write over it.
                if (design.pending) {
                    setTimeout(() => {
                        if (picked === button) status(`Some parts aren't shown yet: Onshape was slow. Open the tab again to load them.`);
                    }, 100);
                }
                return design;
            },
            timelineButton: 'Show the feature list',
            timelineButtonTitle: 'Read this Part Studio\'s features from Onshape',
        });
    }

    status('Opening the document…');
    uncFor(card).open({ kind: 'onshape', url: card.dataset.onshapeUrl })
        .then((doc) => {
            status('');
            summary.textContent = [
                `${doc.entries.length} tab${doc.entries.length === 1 ? '' : 's'} to preview`,
                doc.otherTabs ? `${doc.otherTabs} other` : null,
            ].filter(Boolean).join(' · ');
            foot.hidden = false;
            foot.querySelector('[data-onshape-link]').href = doc.link;
            if (!doc.entries.length) {
                status('This document has no Part Studios or Assemblies to preview.');
                return;
            }
            strip.setAttribute('role', 'tablist');
            let first = null;
            for (const entry of doc.entries) {
                const { tab } = entry;
                const button = el('button', 'rv-onshape-tab');
                button.type = 'button';
                button.setAttribute('role', 'tab');
                button.setAttribute('aria-selected', 'false');
                button.title = `${tab.type === 'ASSEMBLY' ? 'Assembly' : 'Part Studio'}: ${tab.name}`;
                button.innerHTML = TAB_ICONS[tab.type] || '';
                button.append(el('span', 'rv-onshape-tab-name', tab.name));
                button.addEventListener('click', () => { if (picked !== button) showTab(entry, button); });
                strip.append(button);
                if (entry === doc.suggested) first = button;
            }
            strip.hidden = false;
            showTab(doc.suggested, first);
        })
        .catch((error) => {
            const body = error.body || {};
            status(body.message || `Couldn't open the document: ${error.message}.`);
            summary.textContent = body.poolUrl ? 'Onshape pool is empty' : 'Preview unavailable';
            if (body.poolUrl) connect.hidden = false;
            if (body.link) {
                foot.hidden = false;
                foot.querySelector('[data-onshape-link]').href = body.link;
            }
        });
}
