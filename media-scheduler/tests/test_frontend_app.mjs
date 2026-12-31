// Frontend tests without a browser: node --test tests/test_frontend_app.mjs
// app.js is loaded in a vm context with a stub document, so its functions run unmodified.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const frontend = new URL('../frontend/', import.meta.url);
const source = fs.readFileSync(new URL('app.js', frontend), 'utf8');
const page = fs.readFileSync(new URL('index.html', frontend), 'utf8');
const styles = fs.readFileSync(new URL('style.css', frontend), 'utf8');

class FakeElement {
    constructor(id = '') {
        this.id = id;
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.children = [];
        this.options = [];
        this.value = '';
        this.textContent = '';
        this.html = '';
        this.classes = new Set();
        this.isConnected = true;
        const classes = this.classes;
        this.classList = {
            add: (c) => classes.add(c),
            remove: (c) => classes.delete(c),
            contains: (c) => classes.has(c),
            toggle: (c, on = !classes.has(c)) => (on ? classes.add(c) : classes.delete(c)),
        };
    }
    get innerHTML() { return this.html; }
    set innerHTML(value) { this.html = value; this.writes = (this.writes || 0) + 1; }
    get firstElementChild() { return this.children[0] || null; }
    getAttribute(name) { return this.attributes[name] ?? null; }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    removeAttribute(name) { delete this.attributes[name]; }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    closest() { return null; }
    contains() { return false; }
    addEventListener() {}
    appendChild(child) { this.children.push(child); }
    add(option) { this.options.push(option); }
    replaceChildren(...options) { this.options = options; }
    getClientRects() { return []; }
    focus() {}
    remove() {}
}

/** Load app.js. `routes(url, options)` answers fetch; return {status, body, headers} or a promise of it. */
function loadApp({ routes = () => ({ body: [] }), timeZone = 'Europe/London' } = {}) {
    const byId = new Map();
    const requests = [];
    const document = {
        hidden: false,
        body: new FakeElement('body'),
        activeElement: null,
        getElementById(id) {
            if (!byId.has(id)) byId.set(id, new FakeElement(id));
            return byId.get(id);
        },
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: () => Object.assign(new FakeElement(), { querySelector: () => new FakeElement() }),
        addEventListener() {},
    };
    const RealFormat = Intl.DateTimeFormat;
    function DateTimeFormat(locale, options) {
        const format = new RealFormat(locale, options);
        if (!options) return { resolvedOptions: () => ({ timeZone }) };
        return format;
    }
    const context = vm.createContext({
        document,
        window: { scrollTo() {}, scrollY: 0, addEventListener() {}, matchMedia: () => ({ matches: false }) },
        Intl: { DateTimeFormat },
        console: { warn() {}, log() {} },
        Option: function Option(label, value) { return { label, value }; },
        CSS: { escape: (s) => s },
        URLSearchParams,
        AbortController,
        setTimeout: () => 0, // no polling in tests
        clearTimeout() {},
        setInterval: () => 0,
        clearInterval() {},
        fetch: async (url, options) => {
            requests.push({ url, options, body: options.body ? JSON.parse(options.body) : undefined });
            const { status = 200, body = null, headers = {} } = await routes(url, options);
            return {
                ok: status < 400,
                status,
                headers: new Headers(headers),
                text: async () => (typeof body === 'string' ? body : body === null ? '' : JSON.stringify(body)),
            };
        },
    });
    vm.runInContext(source, context);
    const run = (code) => vm.runInContext(code, context);
    return { run, el: (id) => document.getElementById(id), requests, document, byId };
}

/** Values made inside the vm have another realm's prototypes; compare them as plain data. */
const plain = (value) => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)));
const same = (actual, expected, message) => assert.deepEqual(plain(actual), expected, message);

/** A promise with its resolver, to answer requests in a chosen order. */
function deferred() {
    let resolve;
    const promise = new Promise((r) => { resolve = r; });
    return { promise, resolve };
}
const settle = () => new Promise((resolve) => setImmediate(resolve));

const TZ = 'Asia/Jerusalem';
const at = (iso) => Date.parse(iso);
const app = loadApp();
const call = (name, ...args) => app.run(name)(...args);

// --- index.html and app.js agree ---
const pageIds = [...page.matchAll(/\sid="([^"]+)"/g)].map((m) => m[1]);

test('ids in index.html are unique', () => {
    same(pageIds.filter((id, i) => pageIds.indexOf(id) !== i), []);
});

test('every element app.js looks up exists in index.html, and every one it uses is looked up', () => {
    const wanted = [...app.byId.keys()];
    assert.ok(wanted.length > 100);
    same(wanted.filter((id) => !pageIds.includes(id)), []);
    const literal = [...source.matchAll(/getElementById\('([^']+)'\)/g)].map((m) => m[1]);
    same(literal.filter((id) => !pageIds.includes(id)), []);
    const used = new Set([...source.matchAll(/\b(?:elements|e)\.([a-z]\w+(?:Btn|Modal|List|View|Input|Select|Banner|Note|Text|Panel|Toggle|Section|Container|Badge|Bar|State|Title|Group|Card|Alert|Dot|Label|Preview|Hint|Shell|Wrap|Count|Error|Live|Datetime|Day|Prefs|Hero|Slider|Grid|Message|Callout|Name|Result))\b/g)].map((m) => m[1]));
    same([...used].filter((id) => !wanted.includes(id)), []);
});

test('labels, dialog titles and tabs point at existing ids', () => {
    const refs = [...page.matchAll(/\s(?:for|aria-labelledby|aria-describedby|aria-controls)="([^"]+)"/g)].flatMap((m) => m[1].split(' '));
    same(refs.filter((id) => !pageIds.includes(id)), []);
    assert.equal((page.match(/role="(?:alert)?dialog"/g) || []).length, (page.match(/modal-overlay/g) || []).length);
    assert.doesNotMatch(page, /user-scalable=no|maximum-scale/);
});

test('every data-action in a template has a handler', () => {
    const actions = new Set([...source.matchAll(/data-action="([a-z-]+)"/g)].map((m) => m[1]));
    for (const [, action] of source.matchAll(/jobButton\(job, '([a-z-]+)'/g)) actions.add(action);
    for (const [, list] of source.matchAll(/actions: (\[\[.*?\]\])/g)) for (const [, action] of list.matchAll(/\['([a-z-]+)',/g)) actions.add(action);
    const handled = [...actions].filter((a) => new RegExp(`(?:^|[\\s{,])(?:async )?(?:'${a}'|${a})(?::|\\()`, 'm').test(source));
    same([...actions].filter((a) => !handled.includes(a)), []);
    assert.ok(actions.size > 15);
});

test('toast types and mobile field sizes are styled', () => {
    for (const type of ['success', 'info', 'warning', 'error']) assert.match(styles, new RegExp(`\\.toast\\.${type}\\b`));
    assert.match(styles, /font-size: 16px !important/);
    assert.match(styles, /prefers-reduced-motion/);
});

// --- Escaping and errors ---
test('html`` escapes text and attributes, keeps nested markup, and drops empty values', () => {
    const out = app.run('html`<a title="${\'"><img onerror=x>\'}">${"<b>"}${html`<i>${"&"}</i>`}${[html`<u></u>`, "\'"]}${null}${false}${0}</a>`').toString();
    assert.equal(out, '<a title="&quot;&gt;&lt;img onerror=x&gt;">&lt;b&gt;<i>&amp;</i><u></u>&#039;0</a>');
});

test('server text cannot break out of a job card', () => {
    app.run('state').positions.clear();
    const evil = '"><script>alert(1)</script>';
    const job = { id: evil, name: evil, jellyfin_item_id: evil, image_tag: `/library/metadata/1/thumb/${evil}`, item_type: evil, status: 'running', stage: 'playing', stage_message: evil, warning: evil, now_playing: evil };
    for (const card of ['runningCard', 'upcomingCard', 'finishedCard']) {
        const markup = call(card, { ...job, status: card === 'finishedCard' ? 'failed' : 'running', error_message: evil }, at('2027-01-01T10:00Z'), TZ).toString();
        assert.match(markup, /&quot;&gt;&lt;script&gt;/);
        assert.doesNotMatch(markup, /<script/i);
    }
});

test('boolean aria attributes always carry a value', () => {
    const job = { id: '1', name: 'A', status: 'pending', schedule_type: 'daily', time_of_day: '20:00' };
    const card = (enabled) => call('upcomingCard', { ...job, enabled }, at('2027-01-01T10:00Z'), TZ).toString();
    assert.match(card(true), /aria-checked="true"/);
    assert.match(card(false), /aria-checked="false"/);
    same([...source.matchAll(/aria-(?:checked|pressed|selected)="\$\{(?!String\()[^}]*\}"/g)].map((m) => m[0]), []);
});

test('image urls encode ids and Plex path tags', () => {
    assert.equal(call('getImageUrl', '12', '/library/metadata/12/thumb/17?a=1&b=2'), '/api/image/12?tag=%2Flibrary%2Fmetadata%2F12%2Fthumb%2F17%3Fa%3D1%26b%3D2');
    assert.equal(call('getImageUrl', 'a/b', null), '/api/image/a%2Fb');
});

test('errorText reads every error shape', () => {
    assert.equal(call('errorText', { detail: 'TV is off' }), 'TV is off');
    assert.equal(call('errorText', { detail: [{ loc: ['body', 'name'], msg: 'Field required' }, { msg: 'Bad' }] }), 'name: Field required; Bad');
    assert.equal(call('errorText', { detail: { message: 'Nested' } }), 'Nested');
    assert.equal(call('errorText', { status: 'x' }, 'Fallback'), 'Fallback');
    assert.equal(call('errorText', null, 'Fallback'), 'Fallback');
});

// --- Time ---
test('wall clock converts both ways, including clock changes', () => {
    assert.equal(call('parseWallTime', '2027-01-10T21:00', TZ), at('2027-01-10T19:00Z'));
    assert.equal(call('parseWallTime', '2027-07-10T21:00:00.123456', TZ), at('2027-07-10T18:00Z'));
    assert.equal(call('parseWallTime', '2027-01-10T21:00:00Z', TZ), at('2027-01-10T21:00Z'));
    assert.equal(call('parseWallTime', '2027-01-10T21:00:00+01:00', TZ), at('2027-01-10T20:00Z'));
    assert.equal(call('parseWallTime', 'soon', TZ), null);
    assert.equal(call('toWallInput', at('2027-01-10T22:30Z'), TZ), '2027-01-11T00:30');
    // Expected values from Python: datetime(..., tzinfo=ZoneInfo("Europe/London")).timestamp()
    assert.equal(call('parseWallTime', '2027-03-28T01:30', 'Europe/London'), at('2027-03-28T01:30Z')); // skipped hour
    assert.equal(call('parseWallTime', '2027-10-31T01:30', 'Europe/London'), at('2027-10-31T00:30Z')); // repeated hour, first one
});

test('next run wording', () => {
    const now = at('2027-01-06T15:40Z'); // Wednesday 17:40 in Jerusalem
    const next = (iso) => call('describeNextRun', at(iso), now, TZ);
    assert.equal(next('2027-01-06T19:00Z'), 'Tonight 21:00, in 3h 20m');
    assert.equal(next('2027-01-06T15:45Z'), 'Today 17:45, in 5m');
    assert.equal(next('2027-01-06T15:40:30Z'), 'Today 17:40, in under a minute');
    assert.equal(next('2027-01-07T18:00Z'), 'Tomorrow 20:00, in 1 day 2h');
    assert.equal(next('2027-01-08T18:00Z'), 'Friday 20:00, in 2 days');
    assert.equal(next('2027-01-15T18:00Z'), 'Fri 15 Jan 20:00, in 9 days');
    assert.equal(call('formatWhen', at('2027-01-05T18:00Z'), now, TZ), 'Yesterday 20:00');
    assert.equal(call('formatWhen', at('2026-12-25T18:00Z'), now, TZ), 'Fri 25 Dec 2026 20:00');
});

test('durations and positions', () => {
    assert.equal(call('formatRuntime', 100), '1h 40m');
    assert.equal(call('formatRuntime', 120), '2h');
    assert.equal(call('formatRuntime', null), '');
    assert.equal(call('formatPosition', 3729), '1:02:09');
    assert.equal(call('formatPosition', 247), '4:07');
    assert.equal(call('formatCountdown', 3723), '1h 02m 03s');
    assert.equal(call('formatElapsed', 42), '42s');
});

test('recurring jobs: occurrences and wording keep the wall-clock time across a clock change', () => {
    const now = at('2027-03-25T19:00Z'); // Thursday; Jerusalem moves to summer time on Friday the 26th
    same(call('nextOccurrences', { schedule_type: 'daily', time_of_day: '20:00' }, now, TZ, 2), [at('2027-03-26T17:00Z'), at('2027-03-27T17:00Z')]);
    same(call('nextOccurrences', { schedule_type: 'weekly', time_of_day: '20:00', days_of_week: 'thu' }, now, TZ, 1), [at('2027-04-01T17:00Z')]);
    same(call('nextOccurrences', { schedule_type: 'custom_days', time_of_day: '20:00', days_of_week: '' }, now, TZ, 1), []);
    assert.equal(call('describeRecurrence', { schedule_type: 'weekly', time_of_day: '20:00', days_of_week: 'fri' }), 'Every Friday at 20:00');
    assert.equal(call('describeRecurrence', { schedule_type: 'custom_days', time_of_day: '20:00', days_of_week: 'sat,fri' }), 'Fri, Sat at 20:00');
    assert.equal(call('describeRecurrence', { schedule_type: 'once' }), 'One time');
});

test('an upcoming job says plainly whether it will run', () => {
    const now = at('2027-01-06T15:40Z');
    const weekly = { schedule_type: 'weekly', time_of_day: '20:00', days_of_week: 'fri', next_run_timestamp: at('2027-01-08T18:00Z') / 1000 };
    const say = (job) => plain(call('describeUpcoming', job, now, TZ));
    assert.equal(say(weekly).text, 'Friday 20:00, in 2 days');
    same(say({ ...weekly, enabled: false }), { text: 'Off. It will not run until you turn it on.', tone: 'muted' });
    const skipped = 'Skips Friday 20:00. Then runs Fri 15 Jan 20:00.';
    assert.equal(say({ ...weekly, skip_next: true }).text, skipped);
    assert.equal(say({ ...weekly, skip_next: true, next_run_timestamp: at('2027-01-15T18:00Z') / 1000 }).text, skipped, 'server already moved on');
    assert.equal(say({ schedule_type: 'once', next_run_timestamp: now / 1000 - 5 }).text, 'Starting now...');
    assert.equal(say({ schedule_type: 'once', next_run_timestamp: now / 1000 - 600 }).tone, 'warn');
    assert.equal(say({ schedule_type: 'once' }).tone, 'warn');
});

test('jobs are grouped and sorted', () => {
    const jobs = [
        { id: 'late', name: 'b', status: 'pending', next_run_timestamp: 300 },
        { id: 'off', name: 'a', status: 'pending', enabled: false, next_run_timestamp: 50 },
        { id: 'old', name: 'c', status: 'failed', schedule_type: 'once', last_run_timestamp: 10 },
        { id: 'soon', name: 'z', status: 'pending', next_run_timestamp: 100 },
        { id: 'run', name: 'r', status: 'running' },
        { id: 'new', name: 'd', status: 'missed', schedule_type: 'once', last_run_timestamp: 20 },
        { id: 'none', name: 'n', status: 'pending', schedule_type: 'daily', time_of_day: '20:00' },
    ];
    const groups = call('groupJobs', jobs, TZ);
    const ids = (list) => plain(list).map((j) => j.id);
    same(ids(groups.running), ['run']);
    same(ids(groups.upcoming), ['soon', 'late', 'none', 'off']);
    same(ids(groups.finished), ['new', 'old']);
});

// --- Schedule form ---
const form = {
    target: { id: 'i1', name: 'Movie', type: 'Movie', image_tag: '/t', target_type: 'media' },
    frequency: 'once', datetime: '2027-01-06T21:00', timeOfDay: '20:00', weeklyDay: 'fri', customDays: ['sat', 'fri'],
    autoTurnOff: false, tracks: { enabled: false },
};
const build = (changes, options = {}) => plain(call('buildSchedulePayload', { ...form, ...changes }, { nowMs: at('2027-01-06T15:40Z'), tz: TZ, ...options }));

test('schedule payloads carry only the fields that apply', () => {
    const noTracks = { audio_language: null, subtitle_enabled: null, subtitle_language: null };
    same(build({}).payload, {
        name: 'Movie', schedule_type: 'once', target_type: 'media', jellyfin_item_id: 'i1', item_type: 'Movie', image_tag: '/t',
        scheduled_time: '2027-01-06T21:00:00', auto_turn_off: false, ...noTracks,
    });
    same(build({ frequency: 'custom_days', autoTurnOff: true }, { editing: true }).payload, {
        name: 'Movie', schedule_type: 'custom_days', time_of_day: '20:00', days_of_week: 'fri,sat', auto_turn_off: true, ...noTracks,
    });
    assert.equal('days_of_week' in build({ frequency: 'daily' }).payload, false);
    const tracks = { enabled: true, audio: 'jpn', subtitles: true, subtitleLanguage: 'eng' };
    assert.equal(build({ tracks }).payload.subtitle_language, 'eng');
    assert.equal(build({ tracks: { ...tracks, subtitles: false } }).payload.subtitle_language, null);
    assert.equal(build({ target: { id: 'p', name: 'P', target_type: 'playlist' } }).payload.item_type, 'Playlist');
});

test('schedule validation uses the scheduler clock and one limit', () => {
    const now = { nowMs: at('2027-01-06T18:59:50Z') }; // 20:59:50 in Jerusalem, 18:59:50 in the browser's London
    assert.match(build({}, now).error, /at least 15 seconds from now. It is 20:59/);
    assert.ok(build({}, { nowMs: at('2027-01-06T18:59:45Z') }).payload);
    assert.match(build({ datetime: '' }).error, /date and time/);
    assert.match(build({ frequency: 'custom_days', customDays: [] }).error, /at least one day/);
    assert.match(build({ frequency: 'daily', timeOfDay: '' }).error, /playback time/);
});

// --- Running jobs ---
test('position advances locally, ignores stale polls, follows seeks and stops on pause', () => {
    const job = { stage: 'playing', now_playing: 'E1', position_seconds: 100, duration_seconds: 600 };
    const step = (track, changes, now) => call('mergePosition', track, { ...job, ...changes }, now);
    const where = (track, now) => call('positionAt', track, now);
    let track = step(null, {}, 0);
    assert.equal(where(track, 5000), 105);
    track = step(track, {}, 5000); // same value again: the server has not refreshed it
    assert.equal(where(track, 8000), 108);
    track = step(track, { position_seconds: 104 }, 10000); // slightly behind: no jump back
    assert.equal(where(track, 10000), 110);
    assert.equal(where(step(track, { position_seconds: 40 }, 11000), 11000), 40, 'seek back');
    assert.equal(where(step(track, { position_seconds: 400 }, 11000), 11000), 400, 'seek forward');
    const paused = step(track, { stage: 'paused', position_seconds: 108 }, 12000);
    assert.equal(where(paused, 60000), 108);
    assert.equal(where(step(null, { position_seconds: 595 }, 0), 30000), 600, 'never past the end');
    assert.equal(where(track, 10000 + 600000), 170, 'freezes without news');
    assert.equal(where(step(track, { now_playing: 'E2', position_seconds: 3 }, 12000), 12000), 3, 'next item');
    assert.equal(step(null, { position_seconds: null }, 0), null);
});

test('stages, auto-off wording and poll rate', () => {
    const stage = (name) => plain(call('describeStage', { stage: name, media_provider: 'plex' }));
    same(['queued', 'connecting', 'waking', 'launching', 'waiting_player', 'starting', 'confirming', 'playing', 'paused', 'finishing'].map((s) => stage(s).step), [0, 0, 1, 2, 2, 3, 3, 4, 4, 4]);
    assert.equal(stage('launching').label, 'Opening Plex');
    const off = (job) => call('describeAutoOff', { auto_turn_off: true, stage: 'playing', turn_off_timestamp: 3723, ...job }, 0, 45);
    assert.equal(off({}), 'TV turns off in 1h 02m 03s');
    assert.match(off({ stage: 'paused' }), /45 minutes/);
    assert.match(off({ auto_turn_off: false }), /stays on/);

    const delay = (jobs, options) => call('nextPollDelay', jobs, 1000000, options);
    assert.equal(delay([{ status: 'running', stage: 'waking' }]), 2000);
    assert.equal(delay([{ status: 'running', stage: 'playing' }]), 5000);
    assert.equal(delay([]), 30000);
    assert.equal(delay([{ status: 'pending', next_run_timestamp: 1010 }]), 11000, 'polls when the next job is due');
    assert.equal(delay([{ status: 'pending', enabled: false, next_run_timestamp: 1010 }]), 30000);
    assert.equal(delay([], { watching: true }), 2000);
    assert.equal(delay([], { failures: 2 }), 6000);
});

test('a run the user started is followed to its real outcome', () => {
    const outcome = (job, seenRunning = false) => call('watchOutcome', job, { since: 1000000, seenRunning });
    const daily = { schedule_type: 'daily', status: 'pending' };
    assert.equal(outcome({ status: 'running' }), 'running');
    assert.equal(outcome({ ...daily, last_run_status: 'failed', last_run_timestamp: 500 }), 'waiting', 'yesterday\'s failure');
    assert.equal(outcome({ ...daily, last_run_status: 'failed', last_run_timestamp: 1001 }), 'failed');
    assert.equal(outcome({ ...daily, last_run_status: 'completed', last_run_timestamp: 500 }, true), 'done');
    assert.equal(outcome({ status: 'failed', schedule_type: 'once' }), 'failed');
    assert.equal(outcome({ status: 'cancelled', schedule_type: 'once' }), 'done');
});

// --- TV status ---
test('TV status wording covers both response shapes', () => {
    const label = (status) => call('describeTvStatus', { configured_tv_ip: '10.0.0.2', adb_state: 'device', adb_reachable: true, ...status }).label;
    assert.equal(label({ playback_state: 'playing' }), 'TV: Playing');
    assert.equal(label({ playback_state: 'paused' }), 'TV: Paused');
    assert.equal(label({ screen_on: true, playback_state: 'idle' }), 'TV: On');
    assert.equal(label({ screen_on: false }), 'TV: Standby');
    assert.equal(label({ screen_on: false, adb_state: 'offline', adb_reachable: false }), 'TV: Offline', 'unreachable is not standby');
    assert.equal(label({ session_found: true, is_active: true, adb_state: 'cannot_connect', adb_reachable: false }), 'TV: Offline', 'a stale player session does not mean the TV can be woken');
    assert.equal(label({ adb_state: 'cannot_connect', adb_reachable: false }), 'TV: Offline');
    assert.equal(label({ adb_state: 'unauthorized', adb_reachable: false }), 'Prompt on TV');
    assert.equal(label({ configured_tv_ip: '' }), 'Set up TV');
    assert.equal(call('describeTvStatus', null, false).label, 'Reconnecting...');
    same(call('normalizeAdbStatus', { state: 'device', is_ready: true, message: 'ok' }), { state: 'device', ready: true, message: 'ok' });
    same(call('normalizeAdbStatus', { adb_state: 'offline', adb_reachable: false, adb_message: 'no' }), { state: 'offline', ready: false, message: 'no' });
});

test('a moved TV and a pending prompt each get a banner that can be dismissed', () => {
    const moved = { configured_tv_ip: '10.0.0.2', adb_state: 'cannot_connect', suggested_tv_ip: '10.0.0.9', suggested_tv_name: 'TCL' };
    assert.equal(call('describeTvMove', moved).text, 'Your TV seems to have moved to 10.0.0.9 (TCL). Jobs cannot wake it until the address is updated.');
    assert.equal(call('describeTvMove', moved, { dismissed: '10.0.0.9' }), null);
    assert.match(call('describeTvMove', { ...moved, adb_state: 'unauthorized' }).text, /Allow USB debugging/);
    assert.equal(call('describeTvMove', { configured_tv_ip: '10.0.0.2', adb_state: 'device' }), null);
});

test('connecting shows the TV as ready straight away', async () => {
    const { run, el, requests } = loadApp({
        routes: (url) => (url.includes('adb-connect')
            ? { body: { configured_ip: '10.0.0.9', configured_port: 5555, state: 'device', is_ready: true, message: 'Ready' } }
            : { body: { tv_ip: '10.0.0.9', plex_player_ip: url === '/api/settings' ? '10.0.0.9' : '10.0.0.2', tv_type: 'android' } }),
    });
    run("state.settings = { tv_ip: '10.0.0.2', plex_player_ip: '10.0.0.2', tv_type: 'android' }; state.settingsLoaded = true");
    await run("connectTv('10.0.0.9', 5555)");
    assert.equal(el('adbBoxTitle').textContent, 'TV Connected & Ready');
    assert.equal(el('headerStatusLabel').textContent, 'TV: On');
    same(requests.find((r) => r.options.method === 'POST' && r.url === '/api/settings').body, { plex_player_ip: '10.0.0.9' }, 'the Plex player moves with the TV');
});

// --- Requests ---
test('an older search answer never replaces a newer one', async () => {
    const answers = { old: deferred(), new: deferred() };
    const { run, el } = loadApp({ routes: (url) => answers[new URL(url, 'http://x').searchParams.get('q')].promise });
    run("state.library.query = 'old'");
    const first = run('loadLibraryMedia()');
    run("state.library.query = 'new'");
    const second = run('loadLibraryMedia()');
    answers.new.resolve({ body: [{ id: '2', name: 'New result', type: 'Movie' }] });
    el('mediaContainer').children = [new FakeElement()];
    await second;
    answers.old.resolve({ body: [{ id: '1', name: 'Old result', type: 'Movie' }] });
    await first;
    assert.match(el('mediaContainer').innerHTML, /New result/);
    assert.doesNotMatch(el('mediaContainer').innerHTML, /Old result/);
});

test('a library answer that lands late does not cover an open series', async () => {
    const library = deferred();
    const { run, el } = loadApp({ routes: (url) => (url.startsWith('/api/search') ? library.promise : { body: [] }) });
    el('seriesHero').querySelector = () => new FakeElement();
    const loading = run('loadLibraryMedia()');
    const opening = run("openSeriesDrilldown({ id: '7', name: 'Show', type: 'Series' })");
    library.resolve({ body: [{ id: '1', name: 'Movie', type: 'Movie' }] });
    await Promise.all([loading, opening]);
    assert.equal(el('seriesView').classes.has('hidden'), false);
    assert.equal(el('mediaContainer').classes.has('hidden'), true);
    assert.equal(run('state.library.interrupted'), true, 'going back reloads the grid');
});

test('library errors, empty results and empty searches look different', async () => {
    const show = async (answer, query = '') => {
        const { run, el } = loadApp({ routes: () => answer });
        run('state').library.query = query;
        await run('loadLibraryMedia()');
        return el('mediaContainer').innerHTML;
    };
    assert.match(await show({ status: 502, body: { detail: 'Plex is not answering' } }), /did not load[\s\S]*Plex is not answering[\s\S]*Try again/);
    assert.match(await show({ status: 502, body: '<html>Bad gateway</html>' }), /error 502/);
    assert.match(await show({ body: [] }), /Nothing here yet/);
    assert.match(await show({ body: [] }, '<zz>'), /Nothing found for &quot;&lt;zz&gt;&quot;/);
});

test('double-clicking a submit button sends one request', async () => {
    const answer = deferred();
    const { run, el, requests } = loadApp({ routes: () => answer.promise });
    el('playlistNameInput').value = 'Friday';
    const first = run('savePlaylistForm()');
    const second = run('savePlaylistForm()');
    answer.resolve({ status: 500, body: { detail: 'Disk full' } });
    await Promise.all([first, second]);
    assert.equal(requests.length, 1);
    assert.equal(el('savePlaylistFormBtn').getAttribute('aria-disabled'), null, 'usable again after an error');
});

test('settings: nothing typed is overwritten, and a value the server dropped is not reported as saved', async () => {
    const stored = { app_timezone: 'UTC', tv_ip: '10.0.0.2', tv_type: 'android', media_provider: 'plex' };
    const { run, el, requests } = loadApp({ routes: () => ({ body: stored }) });
    run("state.dirtyFields.add('tvIpInput')");
    el('tvIpInput').value = '10.0.0.99';
    await run('loadSettings()');
    assert.equal(requests[0].url, '/api/settings?check=false');
    assert.equal(el('tvIpInput').value, '10.0.0.99');

    run("state.settingsDraft.media_provider = 'jellyfin'; renderSettingsChoices()");
    assert.equal(run('state.settings.media_provider'), 'plex', 'a choice is not in use until it is saved');
    assert.match(el('mediaProviderNote').textContent, /Plex is still in use/);

    el('timezoneSelect').value = 'Asia/Jerusalem';
    await run('handleSaveTimezone()');
    const toast = el('toastContainer').children.at(-1);
    assert.match(toast.className, /error/);
    assert.match(toast.dataset.text, /did not keep the new timezone. It is still UTC/);
});

test('losing the server is shown and clears on the next answer', async () => {
    let online = false;
    const { run, el } = loadApp({ routes: () => { if (!online) throw new TypeError('Failed to fetch'); return { body: [] }; } });
    await run('loadTimeline()');
    assert.equal(run('state.connected'), false);
    assert.match(el('connectionText').textContent, /Reconnecting/);
    assert.equal(el('headerStatusLabel').textContent, 'Reconnecting...');
    online = true;
    await run('loadTimeline()');
    await settle();
    assert.equal(run('state.connected'), true);
    assert.equal(el('connectionBar').classes.has('hidden'), true);
});

test('an unchanged poll does not rewrite the page', async () => {
    const { run, el } = loadApp({ routes: () => ({ body: [] }) });
    await run('loadTimeline()');
    const { writes } = el('timelineState');
    await run('loadTimeline()');
    assert.equal(el('timelineState').writes, writes);
});
