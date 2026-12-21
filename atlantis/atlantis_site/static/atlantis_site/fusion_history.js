// Rolling a Fusion design's exact shapes back along its timeline.
//
// Fusion saves its bodies' B-rep with the modelling kernel's own undo
// history: after the model come one delta state per operation, each a list
// of bulletins (an entity made, removed, or changed from an old copy to a
// new one), then the old copies themselves. Each timeline feature carries
// the number of the state it ended on, so the shapes at any step are the
// model with every later state undone, exactly as Fusion's own rollback
// shows them, with no modelling redone here.
//
// Pointers count entities, not records: the history's own records (the
// stream and its states) take no number, so the old copies after them are
// numbered on from the last entity of the model.

// The history in a file's records, or null if it has none: each state's
// number and bulletins ([old, new] entity numbers, -1 for none), in the
// order they were made, and a way to the record of an entity number.
export function readHistory(records, typeOf) {
    const start = records.findIndex((record) => record.some((t) => t[0] === 'id' && t[1] === 'history_stream'));
    if (start < 0) return null;
    let stop = start + 1;
    while (stop < records.length && records[stop][0]?.[0] === 'id' && records[stop][0][1] === 'delta_state') stop++;
    const header = stop - start;
    const states = [];
    for (let at = start + 1; at < stop; at++) {
        const tokens = records[at];
        const number = tokens[1]?.[1];
        const bulletins = [];
        // After the state's header, its bulletin boards: each a pointer and
        // a kind, then its bulletins, each "1, old, new".
        for (let k = 12; k + 2 < tokens.length; k++) {
            if (tokens[k][0] === 'i' && tokens[k + 1][0] === 'p' && tokens[k + 2][0] === 'p') {
                bulletins.push([tokens[k + 1][1], tokens[k + 2][1]]);
                k += 2;
            }
        }
        if (Number.isFinite(number)) states.push({ number, bulletins });
    }
    states.sort((a, b) => a.number - b.number);
    // The first old copy shares its record with the marker that ends the
    // history; anything before its name is dropped.
    const recordOf = (entity) => {
        if (entity < start) return records[entity];
        const record = records[entity + header];
        if (!record) return null;
        if (entity === start) {
            const at = record.findIndex((t, k) => t[0] === 'id' && k > 0 && record[k - 1][0] === 'id');
            return at > 0 ? record.slice(at) : record;
        }
        return record;
    };
    const count = records.length - header;
    return { start, states, recordOf, count, typeOf };
}

// The model as it stood once state `number` was done: a record list,
// indexed by entity number, whose pointers lead to each entity as it was
// then, and the entity numbers of its bodies. Entities made later, or
// already removed, are left empty.
export function modelAt(history, number) {
    const { states, recordOf, count, start, typeOf } = history;
    // A changed entity stays itself; the state keeps a copy of how it was
    // before. An entity made or removed is the entity itself.
    const owner = new Int32Array(count).fill(-1);  // backup copy -> its entity
    const made = new Map();     // entity -> state number that made it
    const removed = new Map();  // entity -> state number that removed it
    const backups = new Map();  // entity -> [[state number, copy of it before]]
    for (const state of states) {
        for (const [older, newer] of state.bulletins) {
            if (older >= 0 && newer >= 0) {
                owner[older] = newer;
                if (!backups.has(newer)) backups.set(newer, []);
                backups.get(newer).push([state.number, older]);
            } else if (newer >= 0) {
                made.set(newer, state.number);
            } else if (older >= 0) {
                removed.set(older, state.number);
            }
        }
    }
    const entityOf = (k) => {
        let e = k;
        for (let guard = 0; owner[e] >= 0 && guard < 64; guard++) e = owner[e];
        return e;
    };
    const alive = (e) => {
        const born = made.get(e);
        if (born !== undefined && born > number) return false;
        const gone = removed.get(e);
        if (gone !== undefined && gone <= number) return false;
        return true;
    };
    // Its content then: the copy kept by the first change after `number`,
    // or, with none, as it was saved.
    const contentOf = (e) => {
        const list = backups.get(e);
        if (list) for (const [at, copy] of list) if (at > number) return copy;
        return e;
    };
    const model = new Array(count);
    const bodies = [];
    for (let k = 0; k < count; k++) {
        if (owner[k] >= 0 || !alive(k)) { model[k] = [['id', 'gone']]; continue; }
        const tokens = recordOf(contentOf(k));
        if (!tokens) { model[k] = [['id', 'gone']]; continue; }
        model[k] = tokens.map((t) => {
            if (t[0] !== 'p' || t[1] < 0 || t[1] >= count) return t;
            const e = entityOf(t[1]);
            return ['p', alive(e) ? e : -1];
        });
        if (typeOf(model[k]) === 'body') bodies.push(k);
    }
    // Bodies of the model first, in its order, then restored ones.
    bodies.sort((a, b) => (a < start) - (b < start) || a - b);
    return { records: model, bodies };
}
