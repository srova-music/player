/* SROVA V2.2 TM-ENG-5 — The Listening Room browser controller.
 * The existing player is the sole transport. All collection and TLR-transport
 * mutations use the authoritative generation/revision HTTP contracts.
 * Visible user-facing nomenclature is The Listening Room; wire API stays TM.
 */
(function (global) {
    "use strict";
    var d = global.document;
    var API = "/api/time-machine/";
    var ART = "/ui_web/assets/TLR_CROWN_GOLD_APPROVED.svg?v=tlr-20261110-gold2";
    var state = {
        collection: null, transport: null, view: null, list: null, bar: null,
        rows: new Map(), dragging: false, busy: false, pending: false,
        cancelDrag: null,
        requestSerial: 0, latestRefresh: 0, find: "", matchId: null,
        unavailable: Object.create(null), optionsOpen: false,
        lastError: "", listenersReady: false,
        visualTransportKnown: false,
        hasRenderedVisibleList: false, renderFrame: 0
    };
    function elem(tag, className, text) {
        var n = d.createElement(tag);
        if (className) { n.className = className; }
        if (text !== undefined) { n.textContent = String(text); }
        return n;
    }
    function btn(text, cls, cb, title) {
        var n = elem("button", cls || "queueCtrlBtn", text);
        n.type = "button";
        if (title) { n.title = title; n.setAttribute("aria-label", title); }
        if (cb) { n.addEventListener("click", cb); }
        return n;
    }
    function icon(name) {
        // Self-contained, predictable touch icons even when Google Fonts is offline.
        var ns = "http://www.w3.org/2000/svg";
        var svg = d.createElementNS(ns, "svg");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("width", "22");
        svg.setAttribute("height", "22");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "1.7");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        svg.setAttribute("aria-hidden", "true");
        var path = d.createElementNS(ns, "path");
        var paths = {
            arrow_back: "M19 12H5M12 19l-7-7 7-7",
            close: "M18 6L6 18M6 6l12 12",
            bookmark: "M6 3.5h12v17l-6-4-6 4z",
            more_vert: "M12 5v.01M12 12v.01M12 19v.01",
            queue_music: "M3 6h12M3 11h12M3 16h8M18 10v9m0-6 4-1"
        };
        if (name === "drag_indicator") {
            [7,12,17].forEach(function (y) {
                [9,15].forEach(function (x) {
                    var circle = d.createElementNS(ns, "circle");
                    circle.setAttribute("cx", x);
                    circle.setAttribute("cy", y);
                    circle.setAttribute("r", "1.2");
                    circle.setAttribute("fill", "currentColor");
                    svg.appendChild(circle);
                });
            });
        } else {
            path.setAttribute("d", paths[name] || "");
            svg.appendChild(path);
        }
        return svg;
    }
    function toast(message, error) {
        if (typeof global.showQueueActionToast === "function") {
            global.showQueueActionToast(message, !!error);
        }
    }
    function isVisible() {
        return !!state.view && state.view.style.display !== "none";
    }
    function getRevision() {
        return state.collection && state.collection.collection_revision;
    }
    function getGeneration() {
        if (state.transport && Number.isInteger(state.transport.playback_generation)) {
            return state.transport.playback_generation;
        }
        return null;
    }
    function context() { return {expected_revision: getRevision(), expected_generation: getGeneration()}; }
    function validContext(ctx) {
        return ctx && Number.isInteger(ctx.expected_revision) &&
            Number.isInteger(ctx.expected_generation);
    }
    async function json(path, method, payload) {
        var options = {cache: "no-store", credentials: "same-origin"};
        if (method === "POST") {
            options.method = "POST";
            options.headers = {"Content-Type": "application/json"};
            options.body = JSON.stringify(payload);
        }
        var response = await global.fetch(API + path, options);
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        var data = await response.json();
        if (!data || data.ok !== true) {
            throw new Error((data && data.error) || "The Listening Room is unavailable.");
        }
        return data;
    }
    function failure(error) {
        toast(error && error.message || "The Listening Room request failed.", true);
    }
    function scroller() {
        return typeof global.getSrovaBestScrollContainer === "function"
            ? global.getSrovaBestScrollContainer(state.view) : state.view;
    }
    function scrollTop(s) {
        return typeof global.getSrovaElementScrollTop === "function"
            ? global.getSrovaElementScrollTop(s) : (s && s.scrollTop || 0);
    }
    function restoreScroll(s, value) {
        if (typeof global.setSrovaElementScrollTop === "function") {
            global.setSrovaElementScrollTop(s, value);
        } else if (s) { s.scrollTop = value; }
    }
    function entryScroller() {
        var s = scroller();
        var overflow = s && s.nodeType === 1 ?
            global.getComputedStyle(s).overflowY : "";
        if (s && s !== d.body && s !== d.documentElement &&
            /^(auto|scroll|overlay)$/.test(overflow) &&
            s.scrollHeight > s.clientHeight + 1) {
            return s;
        }
        return d.scrollingElement || d.documentElement || d.body;
    }
    function makeModal(title, description, actions, contentBuilder) {
        var overlay = elem("div", "localLibraryCleanupModal queueRemoveConfirmModal tlrModal");
        overlay.setAttribute("role", "presentation");
        var card = elem("div", "localLibraryCleanupCard");
        card.setAttribute("role", "dialog");
        card.setAttribute("aria-modal", "true");
        var heading = elem("div", "localLibraryCleanupTitle", title);
        var body = elem("div", "localLibraryCleanupBody", description);
        var id = "tlrModalTitle";
        heading.id = id;
        card.setAttribute("aria-labelledby", id);
        card.appendChild(heading);
        card.appendChild(body);
        if (contentBuilder) { contentBuilder(card); }
        var footer = elem("div", "localLibraryCleanupActions");
        var closed = false;
        function close() {
            if (closed) { return; }
            closed = true;
            d.removeEventListener("keydown", onKey);
            if (overlay.parentNode) { overlay.parentNode.removeChild(overlay); }
        }
        function onKey(e) { if (e.key === "Escape") { close(); } }
        var cancel = btn("Cancel", "settingsBtn", close);
        footer.appendChild(cancel);
        (actions || []).forEach(function (action) {
            footer.appendChild(btn(action.label, action.danger
                ? "settingsBtn settingsBtnDanger localLibraryCleanupConfirm"
                : "settingsBtn", function () {
                close();
                action.run();
            }));
        });
        card.appendChild(footer);
        overlay.appendChild(card);
        overlay.addEventListener("click", function (e) { if (e.target === overlay) { close(); } });
        d.body.appendChild(overlay);
        d.addEventListener("keydown", onKey);
        global.setTimeout(function () { cancel.focus(); }, 0);
        return {card: card, close: close};
    }
    function confirm(title, description, actionLabel, action, danger) {
        return makeModal(title, description, [{label: actionLabel, run: action, danger: danger !== false}]);
    }
    async function refresh(force, suppressHeadReveal) {
        if (state.dragging || state.busy) { state.pending = true; return; }
        // Outside TLR, continue discovering authoritative ownership
        // without repeatedly fetching the entire collection.
        var transportOnly = !force && !isVisible() && !isTMOwner(state.transport);
        var serial = ++state.requestSerial;
        try {
            var values = transportOnly ?
                [null, await json("transport", "GET")] :
                await Promise.all([json("state", "GET"), json("transport", "GET")]);
            if (serial !== state.requestSerial) { return; }
            if (transportOnly) {
                state.transport = values[1];
                state.visualTransportKnown = true;
                state.lastError = "";
                syncSharedControls();
                return;
            }
            var newCollection = values[0].collection;
            if (!newCollection || !Array.isArray(newCollection.entries)) {
                throw new Error("The Listening Room state was incomplete.");
            }
            var change = !state.collection ||
                newCollection.collection_revision !== state.collection.collection_revision;
            var headPromoted = change && isPromotedHead(
                state.collection && state.collection.entries, newCollection.entries);
            state.collection = newCollection;
            state.transport = values[1];
            state.visualTransportKnown = true;
            // The transport planner, not the UI, diagnoses original-source
            // resolution failures (including async TIDAL/Qobuz failures).
            // Preserve row metadata/order; a deliberate row click retries
            // its exact original ID. Missing field tolerates older backends.
            var unavailableIds = values[1].unavailable_entry_ids;
            if (Array.isArray(unavailableIds)) {
                var reported = new Set(unavailableIds.filter(function (id) {
                    return typeof id === "string";
                }));
                state.unavailable = Object.create(null);
                newCollection.entries.forEach(function (entry) {
                    if (reported.has(entry.entry_id)) { state.unavailable[entry.entry_id] = true; }
                });
            }
            state.lastError = "";
            if (isVisible()) { render(change, headPromoted && !suppressHeadReveal); }
            syncSharedControls();
        } catch (e) {
            if (serial !== state.requestSerial) { return; }
            // Retain the transport for retry polling, but fail closed
            // visually when authoritative freshness cannot be confirmed.
            state.visualTransportKnown = false;
            syncNavigation();
            if (typeof global.updatePlayerInfinitePlayControl === "function") {
                global.updatePlayerInfinitePlayControl();
            }
            state.lastError = e.message || "Could not load The Listening Room.";
            if (isVisible() && !state.collection) {
                state.list.textContent = state.lastError;
            }
        }
    }
    async function mutate(operation, values, ctx) {
        if (state.busy) { return null; }
        var expected = ctx || context();
        if (!validContext(expected)) {
            await refresh(true);
            expected = ctx || context();
        }
        if (!validContext(expected)) {
            toast("The Listening Room status is unavailable; no changes made.", true);
            return null;
        }
        state.busy = true;
        var result;
        try {
            result = await json("action", "POST", Object.assign({operation: operation}, expected, values || {}));
        } catch (e) { failure(e); }
        state.busy = false;
        await refresh(true, operation !== "add");
        if (state.pending) { state.pending = false; await refresh(true); }
        if (result && result.outcome === "stale") {
            toast("The Listening Room changed. Review the updated list and try again.", true);
        } else if (result && ["not_found", "invalid_decision", "invalid_index", "stop_handler_required"].indexOf(result.outcome) !== -1) {
            toast("The Listening Room could not complete that action (" + result.outcome + ").", true);
        }
        if (result && result.playback_stopped) {
            if (typeof global.pollStatus === "function") { global.pollStatus(); }
        }
        return result;
    }
    async function transportAction(operation, entry, ctx, position) {
        if (state.busy) { return null; }
        if (!state.transport || !state.collection) { await refresh(true); }
        var expected = ctx || context();
        if (!validContext(expected)) { toast("Playback status is unavailable.", true); return null; }
        var body = {operation: operation, expected_generation: expected.expected_generation};
        if (operation === "play") {
            body.expected_revision = expected.expected_revision;
            body.entry_id = entry;
        }
        if (operation === "seek") { body.position = position; }
        state.busy = true;
        try {
            var result = await json("transport", "POST", body);
            if (result.outcome !== "scheduled") {
                toast(result.outcome === "stale" ? "Playback changed; select the recording again." :
                    "Recording unavailable or playback request rejected (" + String(result.outcome) + ").", true);
                // not_found means stale/deleted collection identity, NOT a
                // provider-resolution failure. Await authoritative status.
            }
            return result;
        } catch (e) { failure(e); return null; }
        finally {
            state.busy = false;
            await refresh(true);
            if (typeof global.pollStatus === "function") { global.pollStatus(); }
        }
    }
    function metadata(entry) { return entry && entry.metadata || {}; }
    // Presentation only: never alter persisted metadata or recording identity.
    function displayField(value, kind) {
        if (typeof value === "string") {
            var trimmed = value.trim();
            return trimmed && trimmed !== "[object Object]" ? value : "";
        }
        if (typeof value === "number" && Number.isFinite(value)) {
            return String(value);
        }
        if (!value || typeof value !== "object") { return ""; }
        if (Array.isArray(value)) {
            return kind === "artist" ? value.map(function (item) {
                return displayField(item, "artist");
            }).filter(Boolean).join(", ") : "";
        }
        // Only recognized semantic fields are eligible for display.
        var candidate = kind === "artist" ? value.name :
            (kind === "title" || kind === "album") ? value.title : null;
        return typeof candidate === "string" ?
            displayField(candidate, kind) : "";
    }
    function entryTitle(entry) {
        return displayField(metadata(entry).title, "title") ||
            (entry && typeof entry.recording_id === "string" ? entry.recording_id : "") ||
            "Recording";
    }
    function entryArtist(entry) {
        var m = metadata(entry);
        return displayField(m.artist, "artist") ||
            displayField(m.artists, "artist") ||
            displayField(m.album_artist, "artist");
    }
    function entryAlbum(entry) {
        return displayField(metadata(entry).album, "album");
    }
    function quality(entry) {
        var m = metadata(entry);
        return (displayField(m.quality, "quality") ||
            displayField(m.codec, "quality")).slice(0, 50);
    }
    function rowLabel(entry) {
        return entryTitle(entry) + " — " + entryArtist(entry) +
            " (" + String(entry.source || "") + ")";
    }
    function matchList() {
        var term = state.find.trim().toLocaleLowerCase();
        if (!term || !state.collection) { return []; }
        return state.collection.entries.filter(function (entry) {
            return [entryTitle(entry), entryArtist(entry), entryAlbum(entry)].some(function (v) {
                return v.toLocaleLowerCase().indexOf(term) >= 0;
            });
        });
    }
    function refreshFind(moveToFirst) {
        var matches = matchList();
        if (!matches.length) { state.matchId = null; }
        else if (moveToFirst || !matches.some(function (m) { return m.entry_id === state.matchId; })) {
            state.matchId = matches[0].entry_id;
        }
        var control = d.getElementById("tlrFindStatus");
        if (control) {
            var at = matches.findIndex(function (m) { return m.entry_id === state.matchId; });
            control.textContent = !state.find ? "" : matches.length ?
                ((at + 1) + " of " + matches.length) : "No matches";
        }
        state.rows.forEach(function (row, id) {
            row.classList.toggle("tlrFindMatch", matches.some(function (m) { return m.entry_id === id; }));
            row.classList.toggle("tlrFindCurrent", id === state.matchId && matches.length > 0);
        });
    }
    function jumpToMatch() {
        var row = state.rows.get(state.matchId);
        if (!row) { return; }
        var sticky = state.view && state.view.querySelector(".tlrStickyHeader");
        if (!sticky) {
            row.scrollIntoView({behavior: "smooth", block: "center"});
            return;
        }
        var player = d.getElementById("playerBar");
        var upper = sticky.getBoundingClientRect().bottom;
        var lower = player && !player.classList.contains("hidden") ?
            player.getBoundingClientRect().top : global.innerHeight;
        var available = lower - upper;
        if (available <= 0) { return; }
        var bounds = row.getBoundingClientRect();
        var delta = 0;
        if (bounds.height > available || bounds.top < upper) {
            delta = bounds.top - upper;
        } else if (bounds.bottom > lower) {
            delta = bounds.bottom - lower;
        }
        if (Math.abs(delta) > 0.5) {
            var s = scroller();
            // SROVA may provide a real nested scroll container.
            // In document-scrolling layouts, #tlrView has visible
            // overflow and assigning its scrollTop has no effect.
            var overflow = s && s.nodeType === 1 ?
                global.getComputedStyle(s).overflowY : "";
            var independentlyScrollable = !!(
                s && s !== d.body && s !== d.documentElement &&
                /^(auto|scroll|overlay)$/.test(overflow) &&
                s.scrollHeight > s.clientHeight + 1
            );
            if (independentlyScrollable) {
                restoreScroll(s, scrollTop(s) + delta);
            } else {
                global.scrollBy(0, delta);
            }
        }
    }
    function stepMatch(dir) {
        var matches = matchList();
        if (!matches.length) { return; }
        var at = matches.findIndex(function (entry) { return entry.entry_id === state.matchId; });
        state.matchId = matches[(at + dir + matches.length) % matches.length].entry_id;
        refreshFind(false);
        jumpToMatch();
    }
    function createUI() {
        state.view = d.getElementById("tlrView");
        if (!state.view) { return; }
        state.bar = elem("div", "queueBar tlrBar");
        var back = btn("", "queueBackBtn", function () {
            if (typeof global.goBackFromQueue === "function") { global.goBackFromQueue(); }
        }, "Back");
        back.appendChild(icon("arrow_back"));
        var heading = elem("div", "queueHeaderTitle", "The Listening Room");
        var stat = elem("div", "tlrStats");
        stat.id = "tlrStats";
        var meter = elem("div", "tlrCapacityMeter");
        meter.setAttribute("role", "img");
        meter.setAttribute("aria-label", "Listening Room capacity usage");
        var goldMeter = elem("span", "tlrMeterKept");
        var cyanMeter = elem("span", "tlrMeterUnkept");
        meter.appendChild(goldMeter);
        meter.appendChild(cyanMeter);
        var all = elem("label", "tlrKeepAll");
        var checkbox = elem("input");
        checkbox.type = "checkbox";
        checkbox.id = "tlrKeepAllCheckbox";
        checkbox.addEventListener("change", function () { mutate("keep_all"); });
        all.appendChild(checkbox);
        all.appendChild(d.createTextNode(" Keep All"));
        var clear = btn("Clear", "queueCtrlBtn queueCtrlText", function () { mutate("clear"); }, "Clear Unkept recordings");
        var clearAll = btn("Clear All", "queueCtrlBtn queueCtrlText queueCtrlDanger", function () {
            if (!state.collection || !state.collection.count) { return; }
            var ctx = context();
            confirm("Clear The Listening Room?", "Remove every recording, including Kept recordings? Playback stops only if The Listening Room owns the active transport.",
                "Clear All", function () { mutate("clear_all", {confirmed: true}, ctx); });
        }, "Clear The Listening Room");
        var options = btn("", "queueCtrlBtn tlrOptionsBtn", toggleOptions, "Listening Room options");
        options.appendChild(icon("more_vert"));
        var off = elem("span", "tlrUpdatesOff", "Automatic Updates Off");
        off.id = "tlrUpdatesOff";
        state.bar.appendChild(back);
        state.bar.appendChild(heading);
        state.bar.appendChild(stat);
        state.bar.appendChild(meter);
        state.bar.appendChild(all);
        state.bar.appendChild(clear);
        state.bar.appendChild(clearAll);
        state.bar.appendChild(options);
        state.bar.appendChild(off);
        var findPanel = elem("div", "tlrFindPanel");
        var find = elem("input", "settingsInput tlrFindInput");
        find.type = "search";
        find.placeholder = "Find title, artist or album";
        find.setAttribute("aria-label", "Find within The Listening Room");
        find.addEventListener("input", function () {
            state.find = find.value;
            refreshFind(true);
            if (state.find.trim()) { jumpToMatch(); }
        });
        findPanel.appendChild(find);
        findPanel.appendChild(btn("Previous", "queueCtrlBtn tlrFindStep", function () { stepMatch(-1); }, "Previous match"));
        findPanel.appendChild(btn("Next", "queueCtrlBtn tlrFindStep", function () { stepMatch(1); }, "Next match"));
        findPanel.appendChild(btn("Clear Find", "queueCtrlBtn tlrFindStep", function () {
            find.value = ""; state.find = ""; state.matchId = null; refreshFind(false);
        }, "Clear Find"));
        var status = elem("span", "tlrFindStatus");
        status.id = "tlrFindStatus";
        status.setAttribute("aria-live", "polite");
        findPanel.appendChild(status);
        state.list = elem("div", "tlrList");
        state.list.setAttribute("aria-label", "Listening Room recordings");
        // Toolbar and Find form one sticky section.
        var stickyHeader = elem("div", "tlrStickyHeader");
        stickyHeader.appendChild(state.bar);
        stickyHeader.appendChild(findPanel);
        state.view.appendChild(stickyHeader);
        state.view.appendChild(state.list);
        state.listenersReady = true;
    }
    function updateToolbar() {
        var c = state.collection;
        if (!c) { return; }
        var stats = d.getElementById("tlrStats");
        if (stats) {
            stats.textContent = "Tracks: " + c.count + " / " + c.capacity + " · ";
            stats.appendChild(elem("span", "tlrGoldText", "Kept " + c.kept_count));
            stats.appendChild(d.createTextNode(" · "));
            stats.appendChild(elem("span", "tlrCyanText", "Unkept " + c.unkept_count));
        }
        var kept = state.bar.querySelector(".tlrMeterKept");
        var unkept = state.bar.querySelector(".tlrMeterUnkept");
        var cap = Math.max(1, c.capacity);
        kept.style.width = (100 * c.kept_count / cap) + "%";
        unkept.style.width = (100 * c.unkept_count / cap) + "%";
        state.bar.querySelector(".tlrCapacityMeter").setAttribute("aria-label",
            c.count + " of " + c.capacity + ", " + c.kept_count + " Kept and " + c.unkept_count + " Unkept");
        var check = d.getElementById("tlrKeepAllCheckbox");
        check.checked = c.keep_all_state === "all";
        check.indeterminate = c.keep_all_state === "some";
        check.disabled = c.count === 0;
        d.getElementById("tlrUpdatesOff").hidden = c.automatic_updates !== false;
    }
    // An added or genuinely promoted first entry is distinct from a first-row deletion.
    function isPromotedHead(previous, current) {
        if (!previous || !previous.length || !current || !current.length) { return false; }
        var oldId = previous[0].entry_id;
        var newId = current[0].entry_id;
        if (!oldId || !newId || oldId === newId) { return false; }
        var alreadyListed = previous.some(function (entry) { return entry.entry_id === newId; });
        var oldHeadRetained = current.some(function (entry) { return entry.entry_id === oldId; });
        return !alreadyListed || oldHeadRetained;
    }
    function shouldRevealLatest(forceList, promoted) {
        if (!forceList || !promoted || !state.hasRenderedVisibleList ||
            !state.collection || !state.collection.entries.length) { return false; }
        var latest = state.collection.entries[0];
        // Preserve active Find rather than scrolling to a nonmatching admission.
        return !state.find.trim() || matchList().some(function (entry) {
            return entry.entry_id === latest.entry_id;
        });
    }
    function revealNewestRow(row) {
        if (!isVisible() || !row || !row.isConnected || !state.view.contains(row)) { return; }
        var sticky = state.view.querySelector(".tlrStickyHeader");
        if (!sticky) { return; }
        var s = scroller();
        var overflow = s && s.nodeType === 1 ? global.getComputedStyle(s).overflowY : "";
        var independent = !!(s && s !== d.body && s !== d.documentElement &&
            /^(auto|scroll|overlay)$/.test(overflow) &&
            s.scrollHeight > s.clientHeight + 1);
        var stickyRect = sticky.getBoundingClientRect();
        var headerBottom = stickyRect.bottom;
        var visibleBottom = global.innerHeight;
        var player = d.getElementById("playerBar");
        if (player && !player.classList.contains("hidden")) {
            visibleBottom = Math.min(visibleBottom, player.getBoundingClientRect().top);
        }
        if (independent) {
            visibleBottom = Math.min(visibleBottom, s.getBoundingClientRect().bottom);
        }
        if (visibleBottom <= headerBottom + 1) { return; }
        var delta = row.getBoundingClientRect().top - headerBottom;
        if (!independent) {
            // Near the list's end the sticky header can be pushed above
            // its CSS top offset. Scrolling back towards the newest row
            // returns it to that offset; include the released constraint
            // now, or mobile landscape stops short and clips the row.
            var fixedStickyTop = parseFloat(global.getComputedStyle(sticky).top);
            if (Number.isFinite(fixedStickyTop) && stickyRect.top < fixedStickyTop) {
                delta -= fixedStickyTop - stickyRect.top;
            }
        }
        if (Math.abs(delta) <= 0.5) { return; }
        // Do not focus a row or use scrollIntoView, which ignores sticky controls.
        if (independent) { restoreScroll(s, scrollTop(s) + delta); }
        else { global.scrollBy(0, delta); }
    }
    function captureViewportAnchor() {
        if (!state.list || !isVisible()) { return null; }
        // Keep the same recording at the same viewport offset when a new
        // completion inserts at the top of the ordered collection.
        var viewportTop = Math.max(0, state.list.getBoundingClientRect().top);
        var anchor = Array.prototype.find.call(state.list.querySelectorAll(".tlrRow"), function (row) {
            return row.getBoundingClientRect().bottom > viewportTop;
        });
        return anchor ? {id: anchor.dataset.entryId, top: anchor.getBoundingClientRect().top} : null;
    }
    function render(forceList, revealHead) {
        if (!state.collection || !state.list || state.dragging) { return; }
        var c = state.collection;
        var s = scroller();
        var top = scrollTop(s);
        var entryAtTop = isVisible() && !state.hasRenderedVisibleList &&
            scrollTop(entryScroller()) <= 1;
        var frame = forceList ? ++state.renderFrame : state.renderFrame;
        var revealId = shouldRevealLatest(forceList, revealHead) ? c.entries[0].entry_id : null;
        var anchor = forceList && !revealId && !entryAtTop ?
            captureViewportAnchor() : null;
        updateToolbar();
        var entries = c.entries;
        var keepIds = new Set(entries.map(function (r) { return r.entry_id; }));
        state.rows.forEach(function (row, id) {
            if (!keepIds.has(id)) {
                if (row.parentNode) { row.parentNode.removeChild(row); }
                state.rows.delete(id);
                delete state.unavailable[id];
            }
        });
        if (entries.length === 0) {
            state.rows.forEach(function (row) { if (row.parentNode) { row.parentNode.removeChild(row); } });
            state.rows.clear();
            if (!state.list.querySelector(".tlrEmpty")) {
                state.list.appendChild(elem("div", "tlrEmpty", "Your Listening Room will fill as you complete recordings. You can also add individual tracks from their menus."));
            }
        } else {
            var empty = state.list.querySelector(".tlrEmpty");
            if (empty) { empty.remove(); }
            entries.forEach(function (entry, index) {
                var row = state.rows.get(entry.entry_id);
                if (!row) {
                    row = createRow(entry);
                    state.rows.set(entry.entry_id, row);
                }
                syncRow(row, entry, index);
                var current = state.list.children[index];
                if (current !== row) { state.list.insertBefore(row, current || null); }
            });
        }
        refreshFind(false);
        if (entryAtTop) {
            // Complete the initial entry layout synchronously.
            // Do not schedule another reset after the operator can scroll.
            restoreScroll(entryScroller(), 0);
        } else if (forceList) {
            global.requestAnimationFrame(function () {
                if (!isVisible() || frame !== state.renderFrame) { return; }
                if (revealId) {
                    var newest = state.collection && state.collection.entries[0];
                    if (newest && newest.entry_id === revealId) {
                        revealNewestRow(state.rows.get(revealId));
                    }
                    return;
                }
                var row = anchor && state.rows.get(anchor.id);
                if (row && row.isConnected) {
                    var displacement = row.getBoundingClientRect().top - anchor.top;
                    restoreScroll(s, scrollTop(s) + displacement);
                } else { restoreScroll(s, top); }
            });
        }
        state.hasRenderedVisibleList = true;
    }
    function syncRow(row, entry, index) {
        row.dataset.entryId = entry.entry_id;
        row.dataset.position = String(index);
        row.classList.toggle("queueRowPlaying", !!state.transport && state.transport.tm_active &&
            state.transport.entry_id === entry.entry_id);
        row.querySelector(".tlrKeepButton").classList.toggle("is-kept", !!entry.kept);
        row.querySelector(".tlrKeepButton").title = entry.kept ? "Unkeep recording" : "Keep recording";
        row.querySelector(".tlrKeepButton").setAttribute("aria-pressed", entry.kept ? "true" : "false");
        var un = row.querySelector(".tlrUnavailable");
        un.hidden = !state.unavailable[entry.entry_id];
        // Metadata may become more complete after a normal-listen replay;
        // retain DOM/image nodes and update only fields that actually changed.
        var titleText = entryTitle(entry);
        var title = row.querySelector(".queueTitle");
        if (title.textContent !== titleText) { title.textContent = titleText; }
        var artist = row.querySelector(".queueArtist");
        var artistText = entryArtist(entry);
        if (artist.firstChild && artist.firstChild.nodeType === 3) {
            if (artist.firstChild.nodeValue !== artistText) {
                artist.firstChild.nodeValue = artistText;
            }
        } else if (artistText) {
            artist.insertBefore(d.createTextNode(artistText), artist.firstChild);
        }
        var album = row.querySelector(".tlrAlbum");
        var albumText = entryAlbum(entry);
        if (album) { album.textContent = albumText; album.hidden = !albumText; }
        row.title = "Play original recording: " + rowLabel(entry);
        var label = row.querySelector(".tlrTrackQuality");
        label.textContent = quality(entry);
        label.hidden = !quality(entry);
    }
    function createRow(entry) {
        var m = metadata(entry);
        var displayTitle = entryTitle(entry);
        var displayArtist = entryArtist(entry);
        var displayAlbum = entryAlbum(entry);
        var row = elem("div", "queueRow tlrRow");
        row.tabIndex = 0;
        row.setAttribute("role", "button");
        row.title = "Play original recording: " + rowLabel(entry);
        var img = elem("img", "queueThumb");
        img.alt = ""; img.loading = "lazy";
        var cover = m.artwork_url || m.cover || m.cover_url || m.image || m.artwork || "";
        if (typeof cover === "string" && cover) { img.src = cover; }
        else if (entry.source === "local" && typeof global.localAlbumArtDataUri === "function") {
            img.src = global.localAlbumArtDataUri(displayAlbum || displayTitle, displayArtist);
        }
        if (entry.source === "local" && typeof global.applyLocalArtworkFallback === "function") {
            global.applyLocalArtworkFallback(img, displayAlbum || displayTitle, displayArtist);
        }
        var meta = elem("div", "queueMeta");
        meta.appendChild(elem("div", "queueTitle", displayTitle));
        var artist = elem("div", "queueArtist", displayArtist);
        var pill = elem("span", "queueSourcePill", entry.source === "local" ? "MY MUSIC" :
            entry.source === "qobuz" ? "QOBUZ" : "TIDAL");
        artist.appendChild(pill);
        meta.appendChild(artist);
        var album = elem("div", "tlrAlbum", displayAlbum);
        album.hidden = !displayAlbum;
        meta.appendChild(album);
        var qualityText = elem("div", "tlrTrackQuality");
        meta.appendChild(qualityText);
        var unavailable = elem("div", "tlrUnavailable", "Unavailable — select to retry original source");
        unavailable.hidden = true;
        meta.appendChild(unavailable);
        var duration = Number(m.duration || m.duration_seconds || 0);
        var durationText = typeof global.formatTime === "function" && duration > 0
            ? global.formatTime(duration) : "";
        var dur = elem("div", "queueDuration", durationText);
        var keep = btn("", "tlrKeepButton", function (e) {
            e.stopPropagation();
            var current = state.collection && state.collection.entries.find(function (r) { return r.entry_id === entry.entry_id; });
            if (current) { mutate("keep", {entry_id: entry.entry_id, kept: !current.kept}); }
        }, "Keep recording");
        keep.appendChild(icon("bookmark"));
        var remove = btn("", "queueRemoveBtn", function (e) {
            e.stopPropagation();
            var ctx = context();
            confirm("Remove from The Listening Room?", 'Remove "' + entryTitle(entry) + '" from The Listening Room? If it is currently playing here, playback stops immediately.',
                "Remove Track", function () { mutate("delete", {entry_id: entry.entry_id, confirmed: true}, ctx); });
        }, "Remove from The Listening Room");
        remove.appendChild(icon("close"));
        var drag = btn("", "queueDragHandle tlrDragHandle", null, "Drag to reorder " + entryTitle(entry) + "; keyboard: Alt+Up/Down");
        drag.appendChild(icon("drag_indicator"));
        drag.setAttribute("aria-label", "Reorder " + entryTitle(entry));
        installDrag(drag, row, entry.entry_id);
        row.appendChild(img);
        row.appendChild(meta);
        row.appendChild(dur);
        row.appendChild(keep);
        row.appendChild(remove);
        row.appendChild(drag);
        function play() {
            if (state.dragging || row._suppressClickUntil > Date.now()) { return; }
            if (typeof global.requireNativePlaybackAvailable === "function" && !global.requireNativePlaybackAvailable()) { return; }
            transportAction("play", entry.entry_id);
        }
        row.addEventListener("click", play);
        row.addEventListener("keydown", function (e) {
            if ((e.key === "Enter" || e.key === " ") && e.target === row) {
                e.preventDefault(); play();
            }
        });
        return row;
    }
    function installDrag(handle, row, id) {
        var pointerId = null, moved = false, targetId = null, startingY = 0;
        var placeholder = null, originalStyle = null;
        var offsetX = 0, offsetY = 0, ownsBodyDragClass = false;
        handle.setAttribute("aria-grabbed", "false");

        function lift() {
            if (placeholder) { return; }
            var rect = row.getBoundingClientRect();
            var computed = global.getComputedStyle(row);
            var margin = [
                computed.marginTop, computed.marginRight,
                computed.marginBottom, computed.marginLeft
            ].join(" ");
            originalStyle = row.getAttribute("style");

            // Use the Play Queue paint contract, but retain TLR's
            // original collection order until the authoritative mutation.
            placeholder = elem("div", "queueDragPlaceholder tlrDragPlaceholder");
            placeholder.setAttribute("aria-hidden", "true");
            placeholder.style.setProperty("--queue-placeholder-height", rect.height + "px");
            placeholder.style.setProperty("width", rect.width + "px", "important");
            placeholder.style.setProperty("margin", margin, "important");
            row.parentNode.insertBefore(placeholder, row);

            row.style.setProperty("--queue-drag-left", rect.left + "px");
            row.style.setProperty("--queue-drag-top", rect.top + "px");
            row.style.setProperty("--queue-drag-width", rect.width + "px");
            row.style.setProperty("--queue-drag-height", rect.height + "px");
            row.style.setProperty("box-sizing", "border-box", "important");

            ["width", "min-width", "max-width"].forEach(function (property) {
                row.style.setProperty(property, rect.width + "px", "important");
            });
            ["height", "min-height", "max-height"].forEach(function (property) {
                row.style.setProperty(property, rect.height + "px", "important");
            });

            row.classList.add("is-queue-dragging");

            ownsBodyDragClass = !d.body.classList.contains("is-queue-reordering-drag");
            if (ownsBodyDragClass) { d.body.classList.add("is-queue-reordering-drag"); }
        }

        function moveLiftedRow(e) {
            row.style.setProperty("--queue-drag-left", (e.clientX - offsetX) + "px");
            row.style.setProperty("--queue-drag-top", (e.clientY - offsetY) + "px");
        }

        function restoreLiftedRow() {
            if (!placeholder) { return; }

            row.classList.remove("is-queue-dragging");

            if (originalStyle === null) { row.removeAttribute("style"); }
            else { row.setAttribute("style", originalStyle); }

            placeholder.remove();
            placeholder = null;
            originalStyle = null;

            if (ownsBodyDragClass) { d.body.classList.remove("is-queue-reordering-drag"); }
            ownsBodyDragClass = false;
        }

        function onBlur() { finish(null, true); }

        function clear() {
            var capturedPointer = pointerId;
            pointerId = null;
            state.cancelDrag = null;
            global.removeEventListener("blur", onBlur);
            restoreLiftedRow();

            if (capturedPointer !== null && handle.hasPointerCapture &&
                handle.hasPointerCapture(capturedPointer)) {
                handle.releasePointerCapture(capturedPointer);
            }
            handle.classList.remove("tlrDragging");
            handle.setAttribute("aria-grabbed", "false");
            row.classList.remove("tlrRowDragging");
            state.rows.forEach(function (r) { r.classList.remove("tlrDropTarget"); });
            state.dragging = false;
            row._suppressClickUntil = Date.now() + 350;
            if (state.pending) { state.pending = false; refresh(true); }
        }
        handle.addEventListener("pointerdown", function (e) {
            if (state.busy || state.dragging || e.isPrimary === false ||
                e.button > 0 || !state.collection || row.parentNode !== state.list) { return; }
            e.preventDefault(); e.stopPropagation();

            var rect = row.getBoundingClientRect();
            offsetX = e.clientX - rect.left;
            offsetY = e.clientY - rect.top;
            state.dragging = true;
            pointerId = e.pointerId; startingY = e.clientY; moved = false; targetId = id;

            state.cancelDrag = onBlur;
            global.addEventListener("blur", onBlur);

            try {
                if (handle.setPointerCapture) { handle.setPointerCapture(pointerId); }
            } catch (error) {
                clear();
                return;
            }
            handle.classList.add("tlrDragging");
            handle.setAttribute("aria-grabbed", "true");
            row.classList.add("tlrRowDragging");
        });
        handle.addEventListener("pointermove", function (e) {
            if (pointerId === null || e.pointerId !== pointerId) { return; }
            e.preventDefault();
            moved = moved || Math.abs(e.clientY - startingY) > 5;

            if (moved) {
                lift();
                moveLiftedRow(e);
            }

            var hit = d.elementFromPoint(e.clientX, e.clientY);
            var dest = hit && hit.closest && hit.closest(".tlrRow");

            // The lifted row no longer participates in hit-testing.
            // Its original slot must remain a valid no-op destination.
            if (placeholder && hit === placeholder) { targetId = id; }
            else if (dest) { targetId = dest.dataset.entryId; }
            state.rows.forEach(function (r) { r.classList.toggle("tlrDropTarget", r.dataset.entryId === targetId && targetId !== id); });
            var s = scroller();
            if (s && s !== d.documentElement && s !== d.body && typeof s.getBoundingClientRect === "function") {
                var b = s.getBoundingClientRect();
                if (e.clientY < b.top + 40) { s.scrollTop -= 13; }
                else if (e.clientY > b.bottom - 40) { s.scrollTop += 13; }
            } else if (e.clientY < 65) { global.scrollBy(0, -13); }
            else if (e.clientY > global.innerHeight - 65) { global.scrollBy(0, 13); }
        });
        function finish(e, cancel) {
            if (pointerId === null || (e && e.pointerId !== pointerId)) { return; }
            var target = targetId;
            var movedHere = moved;
            clear();
            if (cancel || !movedHere || !target || target === id ||
                !state.collection || !isVisible()) { return; }
            var destination = state.collection.entries.findIndex(function (r) { return r.entry_id === target; });
            if (destination >= 0) { mutate("reorder", {entry_id: id, index: destination}); }
        }
        handle.addEventListener("pointerup", function (e) { e.stopPropagation(); finish(e, false); });
        handle.addEventListener("pointercancel", function (e) { finish(e, true); });
        handle.addEventListener("lostpointercapture", function () { if (pointerId !== null) { finish(null, true); } });
        handle.addEventListener("keydown", function (e) {
            if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) { return; }
            e.preventDefault(); e.stopPropagation();
            if (!state.collection) { return; }
            var index = state.collection.entries.findIndex(function (r) { return r.entry_id === id; });
            var target = Math.max(0, Math.min(state.collection.entries.length - 1,
                index + (e.key === "ArrowUp" ? -1 : 1)));
            if (index >= 0 && target !== index) {
                row.classList.add("tlrKeyboardMoved");
                global.setTimeout(function () {
                    row.classList.remove("tlrKeyboardMoved");
                }, 650);
                mutate("reorder", {entry_id: id, index: target});
            }
        });
    }
    function toggleOptions(e) {
        if (e) { e.stopPropagation(); }
        var existing = d.getElementById("tlrOptionsPanel");
        if (existing) { existing.remove(); return; }
        if (!state.collection) { return; }
        var panel = elem("div", "tlrOptionsPanel");
        panel.id = "tlrOptionsPanel";
        panel.setAttribute("role", "dialog");
        panel.setAttribute("aria-label", "Listening Room options");
        panel.appendChild(elem("div", "tlrOptionsHeading", "Playlist Capacity"));
        [20, 50, 100].forEach(function (amount) {
            var n = btn(String(amount), "queueCtrlBtn tlrCapacityOption", function () {
                panel.remove(); changeCapacity(amount);
            });
            n.setAttribute("aria-pressed", state.collection.capacity === amount ? "true" : "false");
            panel.appendChild(n);
        });
        panel.appendChild(elem("div", "tlrOptionsHeading", "Automatic Updates to The Listening Room"));
        var autoOption = btn(state.collection.automatic_updates ? "On — turn Off" : "Off — turn On",
            "queueCtrlBtn tlrAutoOption", function () {
                var desired = !state.collection.automatic_updates;
                panel.remove(); mutate("automatic_updates", {enabled: desired});
            });
        autoOption.setAttribute("aria-pressed",
            state.collection.automatic_updates ? "true" : "false");
        panel.appendChild(autoOption);
        state.bar.appendChild(panel);
    }
    function changeCapacity(capacity) {
        if (!state.collection || state.collection.capacity === capacity) { return; }
        var c = state.collection, ctx = context();
        if (capacity < c.kept_count) {
            confirm("Capacity change unavailable", "Unkeep or delete at least " +
                (c.kept_count - capacity) + " Kept recordings before choosing a capacity of " + capacity + ".",
                "OK", function () {}, false);
            return;
        }
        var removed = Math.max(0, c.count - capacity);
        if (removed > 0) {
            confirm("Reduce Listening Room capacity?", "This will remove " + removed +
                " bottommost Unkept recordings while preserving Kept recordings and survivor order.",
                "Reduce Capacity", function () { capacityChange(capacity, ctx); });
        } else { capacityChange(capacity, ctx); }
    }
    async function capacityChange(capacity, ctx) {
        var result = await mutate("capacity", {capacity: capacity, confirmed: true}, ctx);
        if (result && result.outcome === "confirmation_required") {
            toast("Please confirm the updated capacity change.", true);
        }
    }
    function trackPayload(track) {
        var id = track && track.id != null ? String(track.id).trim() : "";
        if (!id || !(/^(local:[0-9a-f]{32}|local-test:[^\s:]+|qobuz:[1-9][0-9]*|[^:\s]+)$/.test(id))) {
            return null;
        }
        var cover = track.cover || track.artwork_url || track.image_url || "";
        var metadata = {};
        ["title", "artist", "album", "album_artist", "artists", "duration", "duration_seconds",
            "track_number", "disc_number", "quality", "codec", "bitrate", "bit_depth",
            "sample_rate", "release_date", "year", "path", "cue_path", "cue_audio_path",
            "cue_track_number", "cue_start_seconds", "cue_duration_seconds", "format"].forEach(function (key) {
            if (track[key] != null) { metadata[key] = track[key]; }
        });
        if (cover && typeof cover === "string") { metadata.cover = cover; }
        if (track.source) { metadata.source = String(track.source).toLowerCase(); }
        if (id.indexOf("qobuz:") === 0) { metadata.provider_track_id = id.slice(6); }
        return {track_id: id, metadata: metadata};
    }
    async function addTrack(track) {
        var payload = trackPayload(track);
        if (!payload) { toast("This source does not expose a valid individual recording ID.", true); return; }
        await refresh(true);
        var result = await mutate("add", payload);
        if (!result) { return; }
        if (result.outcome === "decision_required") {
            offerFullListDecision(payload, result.increase_choices || []);
        } else if (["added", "moved_to_top"].indexOf(result.outcome) !== -1) {
            toast("Added to The Listening Room.", false);
        }
    }
    function offerFullListDecision(payload, choices) {
        if (!state.collection) { return; }
        var c = state.collection, ctx = context();
        var actions = choices.map(function (value) {
            return {label: "Increase to " + value, danger: false, run: function () {
                mutate("add", Object.assign({}, payload, {decision: "increase", new_capacity: value}), ctx);
            }};
        });
        actions.push({label: "Choose Recording to Replace", danger: false, run: function () {
            if (!state.collection || !state.collection.entries.length) { return; }
            var chosen = null;
            var modal = makeModal("Replace a Kept recording?",
                "Select the exact recording to remove. Replacement cannot be undone.",
                [{label: "Replace Selected", danger: true, run: function () {
                    if (!chosen) { toast("No replacement selected.", true); return; }
                    mutate("add", Object.assign({}, payload, {
                        decision: "replace", replacement_entry_id: chosen,
                        replacement_confirmed: true
                    }), ctx);
                }}], function (card) {
                    var select = elem("select", "settingsInput tlrReplaceSelect");
                    select.setAttribute("aria-label", "Recording to replace");
                    select.appendChild(elem("option", "", "Choose recording"));
                    select.options[0].value = "";
                    c.entries.forEach(function (entry) {
                        var option = elem("option", "", rowLabel(entry));
                        option.value = entry.entry_id;
                        select.appendChild(option);
                    });
                    select.addEventListener("change", function () { chosen = select.value || null; });
                    card.appendChild(select);
                });
                return modal;
            }});
        makeModal("The Listening Room is full", "Every recording is Kept. Choose a higher capacity, explicitly replace one recording, or cancel.", actions);
    }
    function isTMOwner(t) {
        return !!t && t.playback_origin === "time_machine" && t.tm_active === true;
    }
    function syncVisualState() {
        // Independent states: page location and authenticated playback origin.
        // Never infer ownership from collection membership or track metadata.
        if (!d.body || !d.body.classList) { return; }
        d.body.classList.toggle("tlrViewing", isVisible());
        d.body.classList.toggle(
            "tlrPlaybackOrigin",
            state.visualTransportKnown && isTMOwner(state.transport)
        );
    }
    async function sharedControl(operation, fallback, maybePosition) {
        // Probe authoritative owner immediately: a cached page/track ID must
        // never decide which collection owns the transport.
        try {
            var status = await json("transport", "GET");
            state.transport = status;
            state.visualTransportKnown = true;
            syncSharedControls();
            if (!isTMOwner(status)) {
                if (typeof fallback === "function") { return fallback(); }
                return;
            }
            if (operation === "repeat" || operation === "shuffle") {
                toast("The Listening Room uses fixed Repeat All; normal Play Queue preferences are unchanged.", false);
                return;
            }
            var actual = operation === "playpause" ?
                (status.phase === "paused" ? "resume" : "pause") : operation;
            if (actual === "seek" && status.phase !== "paused") {
                toast("Seeking is only available when The Listening Room is paused.", true);
                return;
            }
            return transportAction(actual, null, {
                expected_generation: status.playback_generation,
                expected_revision: getRevision() != null ? getRevision() : 0
            }, maybePosition);
        } catch (e) {
            // Fail closed on owner ambiguity, never fall through to normal audio.
            state.visualTransportKnown = false;
            syncNavigation();
            if (typeof global.updatePlayerInfinitePlayControl === "function") {
                global.updatePlayerInfinitePlayControl();
            }
            failure(e);
        }
    }
    function syncSharedControls() {
        var owner = isTMOwner(state.transport);
        syncNavigation();
        if (typeof global.updatePlayerInfinitePlayControl === "function") {
            global.updatePlayerInfinitePlayControl();
        }
        ["btnRepeat", "btnShuffle", "npBtnRepeat", "npBtnShuffle", "playerInfinitePlayBtn"].forEach(function (id) {
            var n = d.getElementById(id);
            if (n) {
                if (n.dataset.tlrOriginalTitle === undefined) {
                    n.dataset.tlrOriginalTitle = n.title || "";
                }
                n.disabled = owner;
                n.setAttribute("aria-disabled", owner ? "true" : "false");
                n.title = owner ? "Playback modes are fixed in The Listening Room" : n.dataset.tlrOriginalTitle;
            }
        });
        if (state.view && isVisible()) {
            state.rows.forEach(function (row) {
                row.classList.toggle("queueRowPlaying", owner && state.transport.entry_id === row.dataset.entryId);
            });
        }
    }
    function syncNavigation() {
        var button = d.getElementById("queueBtn");
        if (!button) { return; }
        var onQueue = !!global.queueView && global.queueView.style.display !== "none" && !isVisible();
        var onTLR = isVisible();
        var verifiedOwner = state.visualTransportKnown &&
            isTMOwner(state.transport);
        var toTLR = onQueue || (!onTLR && verifiedOwner);

        // Do not recreate the focused button's child during routine polling.
        if (toTLR) {
            if (!button.querySelector(".tlrNavigationMonogram")) {
                button.textContent = "";
                var img = elem("img", "tlrNavigationMonogram");
                img.src = ART; img.alt = "";
                img.setAttribute("aria-hidden", "true");
                button.appendChild(img);
            }
        } else if (!button.querySelector("svg")) {
            button.textContent = "";
            button.appendChild(icon("queue_music"));
        }

        button.title = toTLR ? "The Listening Room" : "Play Queue";
        button.setAttribute("aria-label", button.title);
        button.classList.toggle("active", onQueue || onTLR);
        button.classList.toggle("tlrDestination", toTLR);
        syncVisualState();

        var np = d.getElementById("npBtnQueue");
        if (np) {
            np.title = "View Play Queue";
            np.setAttribute("aria-label", "View Play Queue");
        }
    }
    function showListeningRoom() {
        if (!state.view) { return; }
        if (isVisible()) { refresh(true); return; }
        // The intermediate Queue navigation must not hide an already
        // visible shared player bar before TLR is revealed.
        var sharedBar = d.getElementById("playerBar");
        var barWasVisible = !!sharedBar &&
            !sharedBar.classList.contains("hidden");
        if (!global.queueView || global.queueView.style.display === "none") {
            // Queue remains the accepted Back destination.
            global.showQueue();
        }
        global.showView("tlr");
        if (barWasVisible) { sharedBar.classList.remove("hidden"); }
        refresh(true);
    }
    function toggleQueue() {
        if (isVisible()) { global.showView("queue"); global.loadQueue({preserveScroll: true}); }
        else if (global.queueView && global.queueView.style.display !== "none") { showListeningRoom(); }
        else if (state.visualTransportKnown && isTMOwner(state.transport)) { showListeningRoom(); }
        else { global.showQueue(); }
    }
    function confirmNormalClearAll(fn, initial) {
        var initialSig = JSON.stringify({ids: (initial && initial.tracks || []).map(function (t) { return t.id; }),
            at: initial && initial.queue_index});
        confirm("Clear the Play Queue?", "Remove every Play Queue recording? Current normal playback will stop. Playback owned by The Listening Room will not be interrupted.",
            "Clear All", async function () {
                try {
                    var response = await global.fetch("/tidal/queue", {cache: "no-store"});
                    if (!response.ok) { throw new Error("Could not check current queue."); }
                    var latest = await response.json();
                    var currentSig = JSON.stringify({ids: (latest.tracks || []).map(function (t) { return t.id; }), at: latest.queue_index});
                    if (initialSig !== currentSig) {
                        toast("Play Queue changed. Review it and confirm again.", true);
                        global.loadQueue({preserveScroll: true});
                        return;
                    }
                    fn();
                } catch (e) { failure(e); }
            });
    }


    function wire() {
        if (!d.getElementById("tlrView") || typeof global.showView !== "function" ||
            typeof global.showQueue !== "function") { return; }
        createUI();
        var originalShowView = global.showView;
        global.showView = function (name) {
            var wasTLR = isVisible();
            if (wasTLR && name !== "tlr") {
                if (state.cancelDrag) { state.cancelDrag(); }
                state.hasRenderedVisibleList = false;
                state.renderFrame++;
            }
            var sharedBar = d.getElementById("playerBar");
            var verifiedOwner = state.visualTransportKnown &&
                isTMOwner(state.transport);
            var retainBar = !!sharedBar &&
                !sharedBar.classList.contains("hidden") &&
                (wasTLR || name === "tlr" ||
                    (verifiedOwner &&
                        name !== "album" && name !== "playlists"));
            originalShowView(name === "tlr" ? "queue" : name);
            state.view.style.display = name === "tlr" ? "block" : "none";
            if (name === "tlr") {
                global.queueView.style.display = "none";
                global.currentSrovaView = "tlr";
            }
            // Restore only legitimate prior visibility. Never reconstruct
            // the player bar or infer playback ownership from page location.
            if (retainBar) { sharedBar.classList.remove("hidden"); }
            syncNavigation();
            if (!wasTLR && name === "tlr") {
                restoreScroll(entryScroller(), 0);
            }
        };
        var originalShowQueue = global.showQueue;
        global.showQueue = function () {
            if (isVisible()) { global.showView("queue"); global.loadQueue({preserveScroll: true}); }
            else { originalShowQueue(); }
        };
        var queueButton = d.getElementById("queueBtn");
        if (queueButton) { queueButton.onclick = toggleQueue; }
        var originals = {
            nextTrack: global.nextTrack, prevTrack: global.prevTrack,
            togglePlayPause: global.togglePlayPause, requestSeekTo: global.requestSeekTo,
            toggleRepeat: global.toggleRepeat, toggleShuffle: global.toggleShuffle
        };
        global.nextTrack = function () { return sharedControl("next", originals.nextTrack); };
        global.prevTrack = function () { return sharedControl("previous", originals.prevTrack); };
        global.togglePlayPause = function () { return sharedControl("playpause", originals.togglePlayPause); };
        global.requestSeekTo = function (pos) {
            return sharedControl("seek", function () { return originals.requestSeekTo(pos); }, pos);
        };
        global.toggleRepeat = function () { return sharedControl("repeat", originals.toggleRepeat); };
        global.toggleShuffle = function () { return sharedControl("shuffle", originals.toggleShuffle); };
        var originalShowSettings = global.showSettings;
        if (typeof originalShowSettings === "function") {
            global.showSettings = function () {
                var fromTLR = isVisible();
                originalShowSettings();
                if (fromTLR) { global._settingsPreviousView = "tlr"; }
            };
        }
        d.addEventListener("click", function (e) {
            var options = d.getElementById("tlrOptionsPanel");
            if (options && !options.contains(e.target) && !e.target.closest(".tlrOptionsBtn")) {
                options.remove();
            }
        });
        global.setInterval(function () { refresh(false); }, 1700);
        syncNavigation();
    }
    global.tlrAddTrack = addTrack;
    global.showListeningRoom = showListeningRoom;
    global.tlrToggleQueue = toggleQueue;
    global.tlrConfirmNormalQueueClearAll = confirmNormalClearAll;
    global.tlrRefreshCollection = refresh;
    global.tlrTest = {trackPayload: trackPayload, matchList: matchList, context: context,
        entryTitle: entryTitle, entryArtist: entryArtist, entryAlbum: entryAlbum,
        quality: quality,
        isTMOwner: isTMOwner, syncVisualState: syncVisualState,
        isPromotedHead: isPromotedHead, shouldRevealLatest: shouldRevealLatest,
        revealNewestRow: revealNewestRow,
        getState: function () { return state; }};
    if (d.readyState === "loading") { d.addEventListener("DOMContentLoaded", wire); }
    else { wire(); }
}(window));
