/*
 * Reviewer-desk behaviour, shared by the four review queues and the four
 * review pages.
 *
 * The whole point of this file is keystrokes. A reviewer works the same three
 * or four motions a few hundred times a week — read, decide, next — and every
 * one of them that costs a mouse trip costs the whole queue. So:
 *
 *   - anything with `data-key="x"` is clickable by pressing x,
 *   - anything with `data-focus="x"` is focusable by pressing x,
 *   - anything with `data-mod-key="x"` is clickable by pressing Cmd/Ctrl+x,
 *   - anything with `data-mod-focus="x"` is focusable by pressing Cmd/Ctrl+x,
 *   - `data-alt-key="x"` and `data-alt-focus="x"` do the same with Alt/Option+x,
 *     for page tools whose Cmd/Ctrl letter the browser already owns,
 *   - a card with `data-jump="x"` is opened, scrolled to and focused by
 *     Shift+x (jumpToCard),
 *   - the primary decision is one Cmd/Ctrl+Enter away from inside any text box,
 *   - and `?` shows the reviewer what all of that is.
 *
 * The split is deliberate. Bare letters *open* things — the owner's profile,
 * the Printables listing, the next item — and are safe to press by accident.
 * Anything that writes a decision wants Cmd/Ctrl held down with it, so a
 * verdict is never one stray keystroke away.
 *
 * Single-letter keys never fire while the reviewer is typing (Escape gets them
 * back); modified ones fire anywhere, because they don't collide with prose.
 *
 * Everything degrades: with JavaScript off, every shortcut here has a real
 * link or button behind it, the panels are <details> that still open, and the
 * forms still post.
 */
(function () {
    'use strict';

    var STORAGE_PREFIX = 'rv-card:';

    function isTypingContext(el) {
        if (!el || !el.tagName) return false;
        var tag = el.tagName;
        return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
    }

    // The note and the token are the site's (atlantis.js, loaded by the
    // banner on every page); these are only the short names this file uses.
    function csrfToken() {
        return window.Atlantis.csrf();
    }

    function toast(text, tone) {
        window.Atlantis.toast(text, tone);
    }

    /* ------------------------------------------------------------- drafts */

    /*
     * What the reviewer has written into a decision form — the feedback, the
     * justification, the deductions, the boxes ticked — is kept in this
     * browser as they write it, per page. It used to live only in the form,
     * so a mistake the server caught (a deduction too large, feedback over
     * the limit) came back as an empty form and a rewrite.
     *
     * Sending doesn't throw the draft away, because the send may yet bounce;
     * it marks it sent. The next page decides: one that arrives saying
     * something went wrong (a .is-bad note from the server) gets the draft
     * back, any other means the decision landed and the draft is spent. A
     * draft that was never sent — a reload, a stray click away — always
     * comes back. Old ones are dropped after a day either way.
     */
    var DRAFT_PREFIX = 'rv-draft:';
    var DRAFT_MAX_AGE_MS = 24 * 60 * 60 * 1000;

    function draftFields(form) {
        return Array.prototype.filter.call(form.elements, function (el) {
            if (!el.name || el.disabled || el.name === 'csrfmiddlewaretoken') return false;
            if (el.type === 'checkbox') return true;
            if (el.tagName === 'TEXTAREA') return true;
            return el.tagName === 'INPUT' && (el.type === 'text' || el.type === 'number');
        });
    }

    function draftFieldKey(el) {
        return el.type === 'checkbox' ? el.name + '=' + el.value : el.name;
    }

    function readDraft(key) {
        try {
            var draft = JSON.parse(localStorage.getItem(key) || 'null');
            if (draft && Date.now() - draft.at < DRAFT_MAX_AGE_MS) return draft;
            localStorage.removeItem(key);
        } catch (e) { /* private mode, or not ours; no draft */ }
        return null;
    }

    function writeDraft(key, draft) {
        try {
            localStorage.setItem(key, JSON.stringify(draft));
        } catch (e) { /* private mode; the form still submits */ }
    }

    function setupDrafts() {
        var bounced = Boolean(document.querySelector('#message-banner .is-bad'));
        document.querySelectorAll('form.rv-form').forEach(function (form, index) {
            var key = DRAFT_PREFIX + window.location.pathname + '#' + index;
            var fields = draftFields(form);
            if (!fields.length) return;

            var draft = readDraft(key);
            if (draft && draft.sent && !bounced) {
                try { localStorage.removeItem(key); } catch (e) { /* gone anyway */ }
                draft = null;
            }
            if (draft) {
                fields.forEach(function (el) {
                    var saved = draft.values[draftFieldKey(el)];
                    if (saved === undefined) return;
                    if (el.type === 'checkbox') {
                        if (el.checked === saved) return;
                        el.checked = saved;
                    } else {
                        // Only into an empty box: the server's own value wins.
                        if (el.value && el.value !== el.defaultValue) return;
                        if (el.value === saved) return;
                        el.value = saved;
                    }
                    // So the counters, the payout preview and the checklist
                    // gate catch up with what was put back.
                    el.dispatchEvent(new Event(el.type === 'checkbox' ? 'change' : 'input', { bubbles: true }));
                });
            }

            var save = function (sent) {
                var values = {};
                fields.forEach(function (el) {
                    values[draftFieldKey(el)] = el.type === 'checkbox' ? el.checked : el.value;
                });
                writeDraft(key, { at: Date.now(), sent: Boolean(sent), values: values });
            };
            form.addEventListener('input', function () { save(false); });
            form.addEventListener('change', function () { save(false); });
            form.addEventListener('submit', function () { save(true); });
        });
    }

    /* ------------------------------------------------- collapsible panels */

    /*
     * Panels remember whether they were open, keyed on what they are rather
     * than which review they were on: a reviewer who keeps the journal open
     * wants it open on the next ship too, not just this one.
     */
    function setupCards() {
        var cards = document.querySelectorAll('details[data-card]');
        var number = 0;
        cards.forEach(function (card) {
            var key = card.dataset.card;
            try {
                var saved = localStorage.getItem(STORAGE_PREFIX + key);
                if (saved !== null) card.open = saved === '1';
            } catch (e) { /* private mode; the markup's default stands */ }

            card.addEventListener('toggle', function () {
                try {
                    localStorage.setItem(STORAGE_PREFIX + key, card.open ? '1' : '0');
                } catch (e) { /* nothing to do; the panel still toggled */ }
            });

            var slot = card.querySelector('.rv-card-key');
            if (slot && card.dataset.jump) {
                var jump = document.createElement('kbd');
                jump.textContent = '\u21E7' + card.dataset.jump.toUpperCase();
                jump.title = 'Shift+' + card.dataset.jump.toUpperCase() + ' jumps here';
                slot.appendChild(jump);
            }
            if (slot && number < 9) {
                number += 1;
                card.dataset.cardNumber = String(number);
                var kbd = document.createElement('kbd');
                kbd.textContent = String(number);
                slot.appendChild(kbd);
            }
        });
    }

    function toggleCardByNumber(n) {
        var card = document.querySelector('details[data-card-number="' + n + '"]');
        if (!card) return false;
        card.open = !card.open;
        if (card.open) card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        return true;
    }

    /*
     * Shift+M and Shift+P go to the editor file's preview and the Printables
     * files, wherever the page has put them: the card opens, comes to the top
     * of the window, and takes the focus. Focus inside the viewer is what lets
     * its own keys (full page, section, and the rest) work without the
     * pointer over it; until the viewer is up, the card's heading has it.
     */
    function jumpToCard(key) {
        var card = document.querySelector('details[data-jump="' + key + '"]');
        if (!card) return false;
        card.open = true;
        card.scrollIntoView({ block: 'start', behavior: 'smooth' });
        var frame = card.querySelector('.cad');
        if (frame) {
            focusable(frame);
            frame.focus({ preventScroll: true });
            keysFollowFocus();
        } else {
            card.querySelector('summary').focus({ preventScroll: true });
        }
        return true;
    }

    /*
     * A CAD viewer (caca) takes its keys while the pointer is over it, or
     * while it has the keyboard focus, except focus that a click left there,
     * which it ignores until Tab is pressed. Here a viewer that has the focus
     * keeps its keys wherever the pointer goes, however it got the focus: a
     * click inside it focuses it (the canvas alone can't take focus, so the
     * viewer is made focusable), and caca is told, by the Tab it listens for,
     * that this focus counts. Esc gives the focus back to the page once the
     * viewer has nothing left of its own to close.
     */
    function focusable(frame) {
        if (!frame.hasAttribute('tabindex')) frame.tabIndex = -1;
    }

    function keysFollowFocus() {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }));
    }

    function focusedViewer() {
        var active = document.activeElement;
        var frame = active && active.closest && active.closest('details[data-card] .cad');
        return frame || null;
    }

    function setupViewerFocus() {
        // After caca's own pointerdown on the viewer, which marks the click.
        document.addEventListener('pointerdown', function (event) {
            var frame = event.target.closest && event.target.closest('details[data-card] .cad');
            if (!frame) return;
            focusable(frame);
            keysFollowFocus();
            // The canvas's own pointer handling stops the browser focusing
            // anything, so once the click has landed the viewer takes the
            // focus itself, unless a control in it (a button, the search
            // box) already has it.
            setTimeout(function () {
                if (!frame.contains(document.activeElement)) frame.focus({ preventScroll: true });
            }, 0);
        });
    }

    /* ------------------------------------------------------------ shortcuts */

    function shortcutTarget(key) {
        return document.querySelector('[data-key="' + key.replace(/"/g, '') + '"]:not([disabled])');
    }

    function focusTarget(key) {
        return document.querySelector('[data-focus="' + key.replace(/"/g, '') + '"]');
    }

    function modTarget(key) {
        return document.querySelector('[data-mod-key="' + key.replace(/"/g, '') + '"]:not([disabled])');
    }

    function modFocusTarget(key) {
        return document.querySelector('[data-mod-focus="' + key.replace(/"/g, '') + '"]');
    }

    function altTarget(key) {
        return document.querySelector('[data-alt-key="' + key + '"]:not([disabled])');
    }

    function altFocusTarget(key) {
        return document.querySelector('[data-alt-focus="' + key + '"]');
    }

    /*
     * A decision button may name a field it can't be pressed without —
     * "Reject" without feedback is not a decision, it's a shrug. When that
     * field is empty the shortcut puts the cursor in it instead of firing,
     * which is the thing the reviewer was going to have to do anyway.
     */
    function firePrerequisite(button) {
        var selectors = (button.dataset.requires || '').split(',');
        for (var i = 0; i < selectors.length; i++) {
            var selector = selectors[i].trim();
            var field = selector && document.querySelector(selector);
            if (!field || field.value.trim()) continue;
            field.focus();
            toast(field.dataset.missingMessage || button.dataset.requiresMessage
                || 'Write the feedback first. It goes to the shipper.', 'bad');
            return true;
        }
        return false;
    }

    // The same check for a mouse click. A field only some verdicts need can't
    // carry `required`, so the button has to ask for it.
    function setupPrerequisites() {
        document.addEventListener('click', function (event) {
            var button = event.target.closest && event.target.closest('button[data-requires]');
            if (button && !button.disabled && firePrerequisite(button)) event.preventDefault();
        });
    }

    /*
     * The reviewer's checklist, and the verdict it holds shut.
     *
     * Same shape as firePrerequisite above and the same reason for existing:
     * an approval from somebody who hasn't opened the files isn't a review.
     * t1_decision refuses one server-side too — this is so the button says so
     * before the round trip rather than after it.
     *
     * A verdict disabled for some other reason (a locked project) was
     * disabled in the markup and stays that way; only the ones this function
     * turned off carry the marker, and only those are ever turned back on.
     */
    function checklistHeld() {
        return document.querySelector('[data-checklist-held="1"]');
    }

    function setupChecklist() {
        var boxes = Array.prototype.slice.call(document.querySelectorAll('[data-checklist-box]'));
        var gated = Array.prototype.slice.call(document.querySelectorAll('[data-needs-checklist]'));
        var readout = document.querySelector('[data-checklist-count]');
        if (!boxes.length) return;

        // Anything already off at load is off for a reason of its own. A page
        // with nothing left to gate still keeps the count and Tick all.
        gated = gated.filter(function (button) { return !button.disabled; });

        function render() {
            var left = boxes.filter(function (box) { return !box.checked; }).length;
            gated.forEach(function (button) {
                button.disabled = left > 0;
                if (left > 0) {
                    button.dataset.checklistHeld = '1';
                    button.dataset.checklistLeft = String(left);
                    button.title = left + ' checklist item' + (left === 1 ? '' : 's') + ' left to confirm.';
                } else {
                    delete button.dataset.checklistHeld;
                    delete button.dataset.checklistLeft;
                    button.removeAttribute('title');
                }
            });
            if (readout) {
                readout.textContent = left ? left + ' left' : 'all confirmed';
                readout.classList.toggle('is-done', left === 0);
            }
        }

        boxes.forEach(function (box) { box.addEventListener('change', render); });

        // One press for the whole list. Each box gets its own change event so
        // the draft saves it like a click would, and the gate re-renders.
        var all = document.querySelector('[data-checklist-all]');
        if (all) {
            all.addEventListener('click', function () {
                boxes.forEach(function (box) {
                    if (box.checked) return;
                    box.checked = true;
                    box.dispatchEvent(new Event('change', { bubbles: true }));
                });
            });
        }
        render();
    }

    /*
     * The shortcut lookups skip disabled buttons, so a held verdict would
     * answer Cmd/Ctrl+P with nothing at all. Say what's holding it instead.
     */
    function fireChecklistGate(modKey) {
        var button = checklistHeld();
        if (!button) return false;
        if (modKey && button.dataset.modKey !== modKey) return false;
        var fieldset = document.querySelector('[data-checklist]');
        if (fieldset) fieldset.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        toast('Work through the checklist first: ' + button.dataset.checklistLeft + ' left.', 'bad');
        return true;
    }

    function primaryButton() {
        // Anywhere on the page: the reviewer shell keeps its decision in an
        // .rv-form, the timelapse page keeps its submit in the sign-off panel
        // (live only while that panel is open, so Cmd/Ctrl+Enter raises it
        // first and posts on the second press), and both mean the same thing —
        // the one action Cmd/Ctrl+Enter performs.
        return document.querySelector('[data-primary]:not([disabled])');
    }

    function submitPrimary() {
        var button = primaryButton();
        if (!button || !button.form) return fireChecklistGate(null);
        if (firePrerequisite(button)) return true;
        // requestSubmit, not submit(): it runs the form's own validation and
        // carries the button's name/value, which is what names the decision.
        button.form.requestSubmit(button);
        return true;
    }

    function shortcutsDialog() {
        return document.getElementById('rv-shortcuts');
    }

    function onKeyDown(event) {
        if (event.defaultPrevented) return;
        var dialog = shortcutsDialog();

        if (event.key === 'Escape') {
            if (dialog && dialog.open) { dialog.close(); return; }
            if (isTypingContext(event.target)) { event.target.blur(); return; }
            // Reached only when the viewer had nothing open to close.
            var viewer = focusedViewer();
            if (viewer) { document.activeElement.blur(); return; }
            return;
        }

        // Cmd/Ctrl+Enter submits the primary decision — the one shortcut worth
        // taking from the browser, and the only one that works mid-sentence.
        if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
            if (submitPrimary()) event.preventDefault();
            return;
        }

        // Alt/Option+letter: page tools that also fire from inside a text box.
        // Matched on the physical key, because Option on a Mac types µ or å
        // instead of the letter; preventDefault keeps that character out of
        // the field. Ctrl+Alt is left alone: it's AltGr on Windows layouts.
        if (event.altKey && !event.metaKey && !event.ctrlKey && /^Key[A-Z]$/.test(event.code)) {
            var altKey = event.code.charAt(3).toLowerCase();
            var altFocusable = altFocusTarget(altKey);
            var altButton = altFocusable ? null : altTarget(altKey);
            if (altFocusable) {
                event.preventDefault();
                altFocusable.focus();
            } else if (altButton) {
                event.preventDefault();
                altButton.click();
            }
            return;
        }

        // The modified family: decisions and the fields they're written in.
        // These fire from inside a textarea, which is where a reviewer is
        // sitting when they finish writing and want to submit.
        if ((event.metaKey || event.ctrlKey) && !event.altKey) {
            var modKey = event.key.toLowerCase();
            var focusable = modFocusTarget(modKey);
            if (focusable) {
                event.preventDefault();
                focusable.focus();
                if (focusable.select) focusable.select();
                return;
            }
            var decision = modTarget(modKey);
            if (decision) {
                event.preventDefault();
                if (!firePrerequisite(decision)) decision.click();
                return;
            }
            if (fireChecklistGate(modKey)) event.preventDefault();
            return;
        }

        if (event.metaKey || event.ctrlKey || event.altKey) return;
        // Any open modal owns the unmodified keys — the shortcut sheet, and
        // the timelapse sign-off panel. Cmd/Ctrl+Enter is handled above and
        // still submits from inside one, which is the point of raising it.
        if (document.querySelector('dialog[open]')) return;

        // Enter in a single-line field would fire the form's first submit
        // button — which on these forms is a decision. Never that by accident.
        if (event.key === 'Enter' && event.target && event.target.tagName === 'INPUT') {
            var owner = event.target.form;
            if (owner && owner.classList.contains('rv-form')) {
                event.preventDefault();
                return;
            }
        }

        if (isTypingContext(event.target)) return;

        var key = event.key.toLowerCase();

        if (key === '?') {
            event.preventDefault();
            if (dialog) dialog.showModal();
            return;
        }

        if (event.shiftKey && jumpToCard(key)) {
            event.preventDefault();
            return;
        }

        // A digit toggles a numbered card where the page has one; where it
        // doesn't (the admin home numbers its desks), it is an ordinary
        // data-key like any letter.
        if (key >= '1' && key <= '9' && toggleCardByNumber(key)) {
            event.preventDefault();
            return;
        }

        var plainFocusable = focusTarget(key);
        if (plainFocusable) {
            event.preventDefault();
            plainFocusable.focus();
            if (plainFocusable.select) plainFocusable.select();
            return;
        }

        var target = shortcutTarget(event.key === 'Enter' ? 'enter' : key);
        if (target) {
            event.preventDefault();
            target.click();
        }
    }

    /* -------------------------------------------------- forms and decisions */

    /*
     * Decision forms ask before they post (`data-confirm`) and refuse to post
     * twice; both are the site's now (atlantis.js), so every other form on the
     * site gets them too and the lock and flag forms beside the decision
     * aren't a special case.
     */

    function setupCounters() {
        document.querySelectorAll('[data-counter-for]').forEach(function (counter) {
            var field = document.getElementById(counter.dataset.counterFor);
            if (!field) return;
            var max = parseInt(counter.dataset.max, 10) || 0;
            var render = function () {
                var used = field.value.length;
                // Silent until it starts to matter — a counter on an empty box
                // is noise, a counter at 90% is a warning.
                if (!max || used < max * 0.8) {
                    counter.textContent = '';
                    counter.classList.remove('rv-counter-near');
                    return;
                }
                counter.textContent = used + ' / ' + max;
                counter.classList.toggle('rv-counter-near', used >= max * 0.95);
            };
            field.addEventListener('input', render);
            render();
        });
    }

    /*
     * "Notes" is a button in the top bar and a card in the column, because the
     * reviewer notes and the previous decisions are the same conversation and
     * splitting them into a panel and a history would mean reading both.
     */
    function setupNotes() {
        var button = document.querySelector('[data-toggle-notes]');
        var card = document.querySelector('[data-notes]');
        if (!button || !card) return;
        button.addEventListener('click', function () {
            card.open = !card.open;
            if (!card.open) return;
            card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
            var box = card.querySelector('textarea');
            if (box) box.focus();
        });
    }

    function setupCopy() {
        document.addEventListener('click', function (event) {
            var button = event.target.closest('[data-copy]');
            if (!button) return;
            var value = button.dataset.copy;
            if (!value || !navigator.clipboard) return;
            navigator.clipboard.writeText(value).then(function () {
                toast('Copied ' + value);
            }, function () {
                toast('Could not copy that', 'bad');
            });
        });
    }

    /* ----------------------------------------------------- payout previews */

    /*
     * Mirrors layers_for_minutes() in views/helpers.py, banker's rounding
     * included, so what the reviewer is shown is what the reviewer awards.
     */
    function roundHalfEven(value) {
        var nearest = Math.round(value);
        var isTie = Math.abs(value % 1) === 0.5;
        return isTie && nearest % 2 !== 0 ? nearest - 1 : nearest;
    }

    function layersFor(minutes, pearlsPerHour, multiplier) {
        return roundHalfEven(Math.floor(minutes / 6) * (pearlsPerHour / 10) * multiplier);
    }

    /*
     * Split `total` across buckets in proportion to their weights, losing
     * nothing to rounding: floor each share, then hand the remainder to
     * whoever was rounded down hardest. Mirrors challenge._apportion, which is
     * what the server will actually pay.
     */
    function apportion(total, buckets) {
        var weight = buckets.reduce(function (sum, b) { return sum + b.weight; }, 0);
        if (!weight || total <= 0) return buckets.map(function () { return 0; });

        var exact = buckets.map(function (b) { return total * b.weight / weight; });
        var out = exact.map(Math.floor);
        var left = total - out.reduce(function (a, b) { return a + b; }, 0);
        exact
            .map(function (value, i) { return { i: i, frac: value - out[i] }; })
            .sort(function (a, b) { return b.frac - a.frac; })
            .slice(0, left)
            .forEach(function (entry) { out[entry.i] += 1; });
        return out;
    }

    /*
     * What a payout is worth once its minutes are spread over the weeks the
     * work was recorded in. An hour is no longer worth one thing: inside a
     * week's first five hours it pays the base rate, above them the bonus
     * rate, and prep hours pay the old flat rate. Mirrors
     * challenge.payout_breakdown: every bucket priced on its exact minutes,
     * then one rounding at the end to the nearest pearl, a half up.
     *
     * Rates and the multiplier are exact in tenths, so the sum is kept in
     * whole minute-tenth-tenths (minutes x rate x 10 x multiplier x 10), where
     * 6000 is one pearl. Integers here, so a half pearl is exactly a half and
     * float error can't tip it the other way.
     */
    function layersForSplit(minutes, buckets, multiplier) {
        var shares = apportion(minutes, buckets);
        var tenths = Math.round(multiplier * 10);
        var units = 0;
        buckets.forEach(function (bucket, i) {
            var share = shares[i];
            if (!share) return;
            var base = Math.min(share, bucket.room);
            var bonus = share - base;
            units += base * Math.round(bucket.base * 10) * tenths;
            units += bonus * Math.round(bucket.bonus * 10) * tenths;
        });
        return Math.floor((units + 3000) / 6000);
    }

    function setupPayout() {
        document.querySelectorAll('[data-payout]').forEach(function (panel) {
            var mode = panel.dataset.payout;
            var logged = parseInt(panel.dataset.logged, 10) || 0;
            var perHour = parseFloat(panel.dataset.pearlsPerHour) || 0;
            var out = panel.querySelector('[data-payout-out]');
            var inLabel = panel.querySelector('[data-payout-in]');
            var input = document.querySelector('[data-payout-input]');
            var slider = panel.dataset.multiplier ? document.getElementById(panel.dataset.multiplier) : null;
            var readout = document.getElementById('multiplier_value');
            if (!out) return;

            /*
             * The weeks this ship's hours fall in, with the rates each one
             * prices at. Absent (or empty) on a ship with no approved time,
             * where the flat rate is all there is to fall back on.
             */
            var buckets = [];
            try {
                buckets = JSON.parse(panel.dataset.payoutBuckets || '[]');
            } catch (err) {
                buckets = [];
            }

            var render = function () {
                var multiplier = slider ? parseFloat(slider.value) : 1;
                var minutes;
                if (mode === 'deduct') {
                    var deducted = Math.min(Math.max(parseInt(input && input.value, 10) || 0, 0), logged);
                    minutes = logged - deducted;
                } else {
                    minutes = Math.max(parseInt(input && input.value, 10) || 0, 0);
                }
                var price = buckets.length
                    ? function (m) { return layersForSplit(m, buckets, multiplier); }
                    : function (m) { return layersFor(m, perHour, multiplier); };
                var unscaled = buckets.length
                    ? layersForSplit(minutes, buckets, 1)
                    : layersFor(minutes, perHour, 1);
                var base = unscaled;
                var paid = price(minutes);
                if (inLabel) inLabel.textContent = minutes + ' min';
                if (readout) readout.textContent = multiplier.toFixed(1) + '×';
                out.textContent = base === paid
                    ? paid + ' pearls'
                    : base + ' → ' + paid + ' pearls';
                panel.classList.toggle('rv-payout-scaled', base !== paid);
            };

            if (input) input.addEventListener('input', render);
            if (slider) slider.addEventListener('input', render);
            render();
        });
    }

    /* ----------------------------------------------------------- heartbeat */

    /*
     * Renews the lease on the open review. The interesting answer is 409:
     * somebody else has it now, and the reviewer needs to know that before
     * they finish writing feedback that is about to be refused.
     */
    function setupHeartbeat() {
        var script = document.querySelector('script[data-heartbeat-url]');
        if (!script) return;
        var url = script.dataset.heartbeatUrl;
        if (!url) return;
        var seconds = parseInt(script.dataset.heartbeatSeconds, 10) || 90;
        var failures = 0;
        var timer = setInterval(function () {
            fetch(url, {
                method: 'POST',
                headers: { 'X-CSRFToken': csrfToken(), 'Accept': 'application/json' },
                credentials: 'same-origin',
            }).then(function (response) {
                if (response.ok) {
                    failures = 0;
                    return;
                }
                if (response.status === 409) {
                    clearInterval(timer);
                    response.json().then(function (body) {
                        toast((body.holder || 'Another reviewer') + ' has taken over this review.', 'bad');
                    }, function () {
                        toast('Another reviewer has taken over this review.', 'bad');
                    });
                    return;
                }
                failures += 1;
            }, function () {
                failures += 1;
            }).then(function () {
                if (failures >= 3) {
                    clearInterval(timer);
                    toast('Lost contact with the server. Your claim on this review may have lapsed.', 'bad');
                }
            });
        }, seconds * 1000);
    }

    /* --------------------------------------------------------- queue tables */

    /*
     * Whole-row links plus j/k/Enter. A desk is a list of things to open one
     * after another, and it should be walkable like one.
     */
    function setupQueueTable() {
        var rows = Array.prototype.slice.call(document.querySelectorAll('.rq-row[data-href]'));
        if (!rows.length) return;

        // A row behaves like the link it stands for: Cmd/Ctrl-click or a
        // middle click opens it in a new tab, so a reviewer can line up
        // several without losing the queue.
        function openRow(row, event) {
            if (event.metaKey || event.ctrlKey || event.button === 1) {
                window.open(row.dataset.href, '_blank', 'noopener');
            } else {
                window.location.href = row.dataset.href;
            }
        }

        rows.forEach(function (row) {
            row.addEventListener('click', function (event) {
                if (event.target.closest('a, button, input, label')) return;
                openRow(row, event);
            });
            row.addEventListener('auxclick', function (event) {
                if (event.button !== 1 || event.target.closest('a, button, input, label')) return;
                event.preventDefault();
                openRow(row, event);
            });
            row.addEventListener('keydown', function (event) {
                if (event.key === 'Enter') {
                    event.preventDefault();
                    openRow(row, event);
                }
            });
        });

        document.addEventListener('keydown', function (event) {
            if (event.metaKey || event.ctrlKey || event.altKey) return;
            if (isTypingContext(event.target)) return;
            var key = event.key.toLowerCase();
            if (key !== 'j' && key !== 'k') return;
            event.preventDefault();
            var current = rows.indexOf(document.activeElement);
            var next = key === 'j'
                ? Math.min(current + 1, rows.length - 1)
                : Math.max(current - 1, 0);
            if (current === -1) next = 0;
            rows[next].focus();
            rows[next].scrollIntoView({ block: 'nearest' });
        });
    }

    /* ------------------------------------------------------------ rollback */

    function setupRollback() {
        var dialog = document.getElementById('rq-rollback');
        if (!dialog) return;
        var form = document.getElementById('rq-rollback-form');
        var subject = dialog.querySelector('[data-rollback-subject]');
        var reason = document.getElementById('rq-rollback-reason');

        document.querySelectorAll('[data-rollback-url]').forEach(function (button) {
            button.addEventListener('click', function () {
                form.action = button.dataset.rollbackUrl;
                subject.textContent = button.dataset.rollbackLabel;
                reason.value = '';
                dialog.showModal();
                reason.focus();
            });
        });

        dialog.querySelector('[data-rollback-cancel]').addEventListener('click', function () {
            dialog.close();
        });
    }

    /* ------------------------------------------------ airtable screenshot */

    /*
     * The T2 form's thumbnail follows whatever will go to Airtable: the
     * project's own screenshot until an upload or a link replaces it. Only
     * one of the two can be sent, so picking one clears the other.
     */
    /*
     * A URL, reparsed, if it's one an <img> can safely load: http(s) for a
     * pasted link, blob: for an upload's own object URL. `javascript:` and
     * friends never reach an href; anything else comes back empty and just
     * isn't previewed. The server checks a pasted link again either way.
     */
    function imageLinkOrEmpty(value, protocols) {
        var parsed;
        try {
            parsed = new URL(value);
        } catch (e) {
            return '';
        }
        if (protocols.indexOf(parsed.protocol) === -1) return '';
        return parsed.href;
    }

    function setupAirtableShot() {
        var field = document.querySelector('[data-airtable-shot]');
        if (!field) return;
        var standard = field.querySelector('[data-airtable-shot-default]');
        var custom = field.querySelector('[data-airtable-shot-custom]');
        var preview = custom.querySelector('img');
        var note = field.querySelector('[data-airtable-shot-note]');
        var file = field.querySelector('[data-airtable-shot-file]');
        var url = field.querySelector('[data-airtable-shot-url]');
        var reset = field.querySelector('[data-airtable-shot-reset]');
        var defaultNote = note.textContent;
        var hadDefault = !standard.hidden;
        var objectUrl = null;

        var forgetUpload = function () {
            if (!objectUrl) return;
            URL.revokeObjectURL(objectUrl);
            objectUrl = null;
        };
        // `src` is a blob: URL or what imageLinkOrEmpty let through, never
        // anything read back out of the page. Empty shows the project's.
        var show = function (src, text) {
            if (src) {
                preview.src = src;
                custom.href = src;
            } else {
                preview.removeAttribute('src');
                custom.removeAttribute('href');
            }
            custom.hidden = !src;
            standard.hidden = Boolean(text) || !hadDefault;
            note.textContent = text || defaultNote;
            reset.hidden = !text;
        };

        file.addEventListener('change', function () {
            forgetUpload();
            var chosen = file.files && file.files[0];
            if (!chosen) {
                show('', '');
                return;
            }
            url.value = '';
            var next = URL.createObjectURL(chosen);
            objectUrl = next;
            show(imageLinkOrEmpty(next, ['blob:']), 'Your upload is sent to Airtable instead.');
        });
        url.addEventListener('input', function () {
            var value = url.value.trim();
            if (!value) {
                show('', '');
                return;
            }
            file.value = '';
            forgetUpload();
            show(imageLinkOrEmpty(value, ['http:', 'https:']), 'This link is sent to Airtable instead.');
        });
        reset.addEventListener('click', function () {
            file.value = '';
            url.value = '';
            forgetUpload();
            show('', '');
        });
    }

    /* -------------------------------------------------------------- charts */

    /*
     * A <select data-autosubmit> submits its form as soon as it changes, so
     * the button beside it is only there for when this file isn't.
     */
    function setupAutoSubmit() {
        document.querySelectorAll('select[data-autosubmit]').forEach(function (select) {
            var button = select.form && select.form.querySelector('[data-autosubmit-button]');
            if (button) button.hidden = true;
            select.addEventListener('change', function () { select.form.requestSubmit(); });
        });
    }

    function setupBars() {
        document.querySelectorAll('[data-bar]').forEach(function (el) {
            el.style.width = el.dataset.bar + '%';
        });
        document.querySelectorAll('[data-progress]').forEach(function (el) {
            var of = parseFloat(el.dataset.progressOf) || 1;
            el.style.width = Math.min(100, (parseFloat(el.dataset.progress) / of) * 100) + '%';
        });
    }

    function setupLeaderboards() {
        document.querySelectorAll('[data-leaderboard]').forEach(function (board) {
            var tabs = board.querySelectorAll('[data-leaderboard-tab]');
            tabs.forEach(function (tab) {
                tab.addEventListener('click', function () {
                    var period = tab.dataset.leaderboardTab;
                    tabs.forEach(function (other) {
                        other.setAttribute('aria-pressed', String(other === tab));
                    });
                    board.querySelectorAll('[data-leaderboard-panel]').forEach(function (panel) {
                        panel.hidden = panel.dataset.leaderboardPanel !== period;
                    });
                });
            });
        });
    }

    // A sideways-scrolling row fades out on each side that has more to
    // scroll to (the CSS draws the fade from these two classes).
    function setupScrollFades() {
        document.querySelectorAll('[data-scroll-fade]').forEach(function (row) {
            function mark() {
                var left = row.scrollLeft, room = row.scrollWidth - row.clientWidth;
                row.classList.toggle('is-cut-start', left > 1);
                row.classList.toggle('is-cut-end', left < room - 1);
            }
            row.addEventListener('scroll', mark, { passive: true });
            if ('ResizeObserver' in window) {
                var observer = new ResizeObserver(mark);
                observer.observe(row);
                Array.prototype.forEach.call(row.children, function (child) { observer.observe(child); });
            } else {
                window.addEventListener('resize', mark);
            }
            mark();
        });
    }

    function init() {
        // First, so everything after it reads the restored fields.
        setupDrafts();
        setupCards();
        setupViewerFocus();
        setupChecklist();
        setupPrerequisites();
        setupCounters();
        setupNotes();
        setupCopy();
        setupPayout();
        setupAirtableShot();
        setupHeartbeat();
        setupQueueTable();
        setupRollback();
        setupAutoSubmit();
        setupBars();
        setupLeaderboards();
        setupScrollFades();
        document.addEventListener('keydown', onKeyDown);
        var help = document.querySelector('[data-shortcut-help]');
        var dialog = shortcutsDialog();
        if (help && dialog) {
            help.addEventListener('click', function () { dialog.showModal(); });
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    window.rvToast = toast;
})();
