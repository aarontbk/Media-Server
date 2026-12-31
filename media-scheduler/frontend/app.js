// Media Scheduler frontend. No build step: one classic script, loaded at the end of <body>.
//
// Layout: constants, pure helpers (unit-tested in tests/test_frontend_app.mjs), state, API client,
// dialogs/toasts, then one block per view, then event wiring and polling.

// --- Constants ---
const PAGE_SIZE = 60;
const MIN_LEAD_SECONDS = 15;
const MAX_ATTEMPTS = 3;
const POLL_MS = { starting: 2000, playing: 5000, idle: 30000, reconnect: 3000, reconnectMax: 15000 };
const TV_POLL_MS = { active: 10000, idle: 30000 };
const TOAST_MS = { success: 4000, info: 5000, warning: 9000, error: 12000 };
const FINISHED_PREVIEW = 5;
const HISTORY_PREVIEW = 10;
const HISTORY_LIMIT = 50;
const WEEKDAY_KEYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'];
const WEEKDAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const PROVIDER_NAMES = { plex: 'Plex', jellyfin: 'Jellyfin' };
const LANGUAGE_NAMES = {
    jpn: 'Japanese', eng: 'English', heb: 'Hebrew', fre: 'French', spa: 'Spanish', ger: 'German', ita: 'Italian', rus: 'Russian',
};
const START_STEPS = ['Connecting', 'Waking TV', 'Opening app', 'Starting', 'Playing'];
const UNREACHABLE_MESSAGE = 'Cannot reach the Media Scheduler server. Check that it is running and that this device is on your home network.';
const ADB_PROMPT_HELP = 'Look at the TV. When it asks "Allow USB debugging?", tick "Always allow from this computer" and choose OK.';
const BROWSER_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';

// --- Escaping ---
// html`...` escapes every interpolated value, so server text is safe in content and attributes.
// `false` renders as nothing (for `cond && ...`), so aria-* booleans need String().
class SafeHtml {
    constructor(text) { this.text = text; }
    toString() { return this.text; }
}

function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function toMarkup(value) {
    if (value === null || value === undefined || value === false) return '';
    if (value instanceof SafeHtml) return value.text;
    if (Array.isArray(value)) return value.map(toMarkup).join('');
    return escapeHtml(value);
}

function html(strings, ...values) {
    return new SafeHtml(strings.reduce((out, part, i) => out + toMarkup(values[i - 1]) + part));
}

// --- Errors ---
class ApiError extends Error {
    constructor(message, { status = 0, body = null, network = false, aborted = false } = {}) {
        super(message);
        this.name = 'ApiError';
        this.status = status;
        this.body = body;
        this.network = network;
        this.aborted = aborted;
    }
}

/** Readable text from any error body: string, {detail}, or FastAPI's list of validation errors. */
function errorText(body, fallback = 'Something went wrong') {
    if (typeof body === 'string') return body.trim() || fallback;
    if (Array.isArray(body)) {
        const parts = body.map((entry) => {
            if (entry && typeof entry === 'object' && entry.msg) {
                const field = Array.isArray(entry.loc) ? entry.loc.filter((p) => p !== 'body').join('.') : '';
                return field ? `${field}: ${entry.msg}` : String(entry.msg);
            }
            return errorText(entry, '');
        }).filter(Boolean);
        return parts.join('; ') || fallback;
    }
    if (body && typeof body === 'object') {
        for (const key of ['detail', 'message', 'error', 'msg']) {
            const text = body[key] ? errorText(body[key], '') : '';
            if (text) return text;
        }
    }
    return fallback;
}

// --- Time in a given timezone ---
// Naive datetimes from the server, and datetime-local values, are wall clock in app_timezone.
const zoneFormatters = new Map();

function zoneFormatter(tz) {
    if (!zoneFormatters.has(tz)) {
        zoneFormatters.set(tz, new Intl.DateTimeFormat('en-US', {
            timeZone: tz, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric',
            hour: 'numeric', minute: 'numeric', second: 'numeric',
        }));
    }
    return zoneFormatters.get(tz);
}

function isValidTimeZone(tz) {
    if (!tz) return false;
    try {
        zoneFormatter(tz);
        return true;
    } catch (e) {
        return false;
    }
}

function zonedParts(ms, tz) {
    const parts = { year: 0, month: 0, day: 0, hour: 0, minute: 0, second: 0 };
    for (const { type, value } of zoneFormatter(tz).formatToParts(new Date(ms))) {
        if (type in parts) parts[type] = Number(value);
    }
    parts.weekday = new Date(Date.UTC(parts.year, parts.month - 1, parts.day)).getUTCDay();
    return parts;
}

function zoneOffset(ms, tz) {
    const p = zonedParts(ms, tz);
    return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) - Math.floor(ms / 1000) * 1000;
}

/** Wall clock -> epoch ms. Clock changes resolve like Python's zoneinfo with fold=0, as on the server. */
function wallToEpoch(wall, tz) {
    const asUtc = Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour, wall.minute, wall.second || 0);
    const before = zoneOffset(asUtc - 86400000, tz);
    const after = zoneOffset(asUtc + 86400000, tz);
    if (zoneOffset(asUtc - before, tz) === before) return asUtc - before;
    if (zoneOffset(asUtc - after, tz) === after) return asUtc - after;
    return asUtc - before;
}

/** Epoch ms from a server datetime or datetime-local value; null if it cannot be read. */
function parseWallTime(text, tz) {
    if (!text) return null;
    const value = String(text).trim();
    if (/(Z|[+-]\d{2}:?\d{2})$/i.test(value.slice(10))) {
        const ms = Date.parse(value.replace(/(\.\d{3})\d+/, '$1'));
        return Number.isNaN(ms) ? null : ms;
    }
    const m = value.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/);
    if (!m) return null;
    const [year, month, day, hour, minute, second] = m.slice(1).map((n) => Number(n || 0));
    return wallToEpoch({ year, month, day, hour, minute, second }, tz);
}

/** Prefer the epoch timestamp; fall back to the naive datetime. */
function pickTime(timestamp, naive, tz) {
    if (typeof timestamp === 'number' && timestamp > 0) return timestamp * 1000;
    return parseWallTime(naive, tz);
}

const pad2 = (n) => String(n).padStart(2, '0');

function formatClock(ms, tz) {
    const p = zonedParts(ms, tz);
    return `${pad2(p.hour)}:${pad2(p.minute)}`;
}

/** Value for <input type="datetime-local"> showing the wall clock of tz. */
function toWallInput(ms, tz) {
    const p = zonedParts(ms, tz);
    return `${p.year}-${pad2(p.month)}-${pad2(p.day)}T${pad2(p.hour)}:${pad2(p.minute)}`;
}

function dayNumber(parts) {
    return Math.round(Date.UTC(parts.year, parts.month - 1, parts.day) / 86400000);
}

function formatDay(ms, nowMs, tz) {
    const day = zonedParts(ms, tz);
    const today = zonedParts(nowMs, tz);
    const diff = dayNumber(day) - dayNumber(today);
    if (diff === 0) return day.hour >= 18 && ms >= nowMs ? 'Tonight' : 'Today';
    if (diff === 1) return 'Tomorrow';
    if (diff === -1) return 'Yesterday';
    if (diff > 1 && diff < 7) return WEEKDAY_NAMES[day.weekday];
    const year = day.year === today.year ? '' : ` ${day.year}`;
    return `${WEEKDAY_NAMES[day.weekday].slice(0, 3)} ${day.day} ${MONTH_NAMES[day.month - 1]}${year}`;
}

function formatWhen(ms, nowMs, tz) {
    return `${formatDay(ms, nowMs, tz)} ${formatClock(ms, tz)}`;
}

/** The same inside a sentence: "yesterday 20:00", but still "Friday 20:00". */
function formatWhenInline(ms, nowMs, tz) {
    return formatWhen(ms, nowMs, tz).replace(/^(Today|Tonight|Tomorrow|Yesterday)/, (word) => word.toLowerCase());
}

function formatIn(diffMs) {
    if (diffMs < 60000) return 'in under a minute';
    const minutes = Math.ceil(diffMs / 60000);
    if (minutes < 60) return `in ${minutes}m`;
    if (minutes < 1440) {
        const rest = minutes % 60;
        return `in ${Math.floor(minutes / 60)}h${rest ? ` ${rest}m` : ''}`;
    }
    const days = Math.floor(minutes / 1440);
    if (days > 1) return `in ${days} days`;
    const hours = Math.floor((minutes % 1440) / 60);
    return `in 1 day${hours ? ` ${hours}h` : ''}`;
}

/** "Tonight 21:00, in 3h 20m" */
function describeNextRun(ms, nowMs, tz) {
    return `${formatWhen(ms, nowMs, tz)}, ${formatIn(ms - nowMs)}`;
}

function formatRuntime(minutes) {
    const m = Math.round(Number(minutes));
    if (!Number.isFinite(m) || m <= 0) return '';
    if (m < 60) return `${m}m`;
    return m % 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m / 60}h`;
}

function formatElapsed(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return '';
    return seconds < 60 ? `${Math.round(seconds)}s` : formatRuntime(seconds / 60);
}

/** 1:02:09 or 4:07 */
function formatPosition(seconds) {
    const s = Math.max(0, Math.floor(seconds || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return h ? `${h}:${pad2(m)}:${pad2(s % 60)}` : `${m}:${pad2(s % 60)}`;
}

function formatCountdown(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    const h = Math.floor(s / 3600);
    const tail = `${pad2(Math.floor((s % 3600) / 60))}m ${pad2(s % 60)}s`;
    return h ? `${h}h ${tail}` : tail;
}

// --- Schedules ---
function parseDays(text) {
    const wanted = String(text || '').toLowerCase().split(',').map((d) => d.trim().slice(0, 3));
    return WEEKDAY_KEYS.filter((d) => wanted.includes(d));
}

function isRecurring(job) {
    return Boolean(job.schedule_type) && job.schedule_type !== 'once';
}

function describeRecurrence(job) {
    const time = job.time_of_day || '';
    if (!isRecurring(job)) return 'One time';
    if (job.schedule_type === 'daily') return `Every day at ${time}`;
    const days = parseDays(job.days_of_week);
    if (days.length === 7) return `Every day at ${time}`;
    const names = days.map((d) => WEEKDAY_NAMES[WEEKDAY_KEYS.indexOf(d)]);
    if (names.length === 1) return `Every ${names[0]} at ${time}`;
    return `${names.map((n) => n.slice(0, 3)).join(', ')} at ${time}`;
}

/** The next `count` start times (epoch ms) of a recurring job. */
function nextOccurrences(job, nowMs, tz, count = 1) {
    const time = String(job.time_of_day || '').match(/^(\d{1,2}):(\d{2})/);
    if (!time || !isRecurring(job)) return [];
    const days = job.schedule_type === 'daily' ? WEEKDAY_KEYS : parseDays(job.days_of_week);
    const today = zonedParts(nowMs, tz);
    const found = [];
    for (let i = 0; days.length && found.length < count && i <= 7 * (count + 1); i += 1) {
        const date = new Date(Date.UTC(today.year, today.month - 1, today.day + i));
        if (!days.includes(WEEKDAY_KEYS[date.getUTCDay()])) continue;
        const ms = wallToEpoch({
            year: date.getUTCFullYear(), month: date.getUTCMonth() + 1, day: date.getUTCDate(),
            hour: Number(time[1]), minute: Number(time[2]),
        }, tz);
        if (ms > nowMs) found.push(ms);
    }
    return found;
}

/** What an upcoming job will do next: {text, tone: "" | "muted" | "warn"}. */
function describeUpcoming(job, nowMs, tz) {
    if (job.enabled === false) return { text: 'Off. It will not run until you turn it on.', tone: 'muted' };
    const next = pickTime(job.next_run_timestamp, job.next_run_at, tz)
        || (isRecurring(job) ? nextOccurrences(job, nowMs, tz)[0] : pickTime(job.scheduled_timestamp, job.scheduled_time, tz));
    if (job.skip_next && isRecurring(job)) {
        const [skipped, following] = nextOccurrences(job, nowMs, tz, 2);
        if (!skipped) return { text: 'The next run will be skipped.', tone: 'warn' };
        // The server may report either the skipped run or the one after it.
        const then = next && next > skipped + 60000 ? next : following;
        return { text: `Skips ${formatWhenInline(skipped, nowMs, tz)}. Then runs ${formatWhenInline(then, nowMs, tz)}.`, tone: 'warn' };
    }
    if (!next) return { text: 'No run is planned. Edit it and set a new time.', tone: 'warn' };
    if (next > nowMs) return { text: describeNextRun(next, nowMs, tz), tone: '' };
    if (nowMs - next < 90000) return { text: 'Starting now...', tone: '' };
    return { text: `Was due ${formatWhenInline(next, nowMs, tz)} but has not started.`, tone: 'warn' };
}

const RESULT_VIEW = {
    completed: { label: 'Finished', tone: 'ok' },
    failed: { label: 'Failed', tone: 'bad' },
    missed: { label: 'Missed', tone: 'bad' },
    stopped: { label: 'Stopped', tone: '' },
    cancelled: { label: 'Stopped', tone: '' },
    skipped: { label: 'Skipped', tone: '' },
    running: { label: 'Running', tone: 'busy' },
};

function resultView(status) {
    return RESULT_VIEW[status] || { label: status || 'Unknown', tone: '' };
}

function isProblem(status) {
    return status === 'failed' || status === 'missed';
}

/** Outcome of the latest run: {status, label, tone, when, error}, or null if it never ran. */
function lastRun(job, nowMs, tz) {
    const status = job.last_run_status || (!isRecurring(job) && job.status !== 'pending' && job.status !== 'running' ? job.status : null);
    if (!status) return null;
    const ms = pickTime(job.last_run_timestamp, job.last_run_at, tz)
        || (isRecurring(job) ? null : pickTime(job.scheduled_timestamp, job.scheduled_time, tz));
    return {
        ...resultView(status),
        status,
        ms,
        when: ms ? formatWhen(ms, nowMs, tz) : '',
        whenInline: ms ? formatWhenInline(ms, nowMs, tz) : '',
        error: isProblem(status) ? (job.last_run_error || job.error_message || 'No reason was recorded.') : '',
    };
}

/** Split jobs into the three sections, each in display order. */
function groupJobs(jobs, tz) {
    const groups = { running: [], upcoming: [], finished: [] };
    for (const job of jobs || []) {
        if (job.status === 'running') groups.running.push(job);
        else if (job.status === 'pending' || isRecurring(job)) groups.upcoming.push(job);
        else groups.finished.push(job);
    }
    const nextOf = (job) => pickTime(job.next_run_timestamp, job.next_run_at, tz)
        || pickTime(job.scheduled_timestamp, job.scheduled_time, tz) || Infinity;
    const endOf = (job) => pickTime(job.last_run_timestamp, job.last_run_at, tz)
        || pickTime(job.scheduled_timestamp, job.scheduled_time, tz) || 0;
    const byName = (a, b) => String(a.name).localeCompare(String(b.name));
    const compare = (x, y) => (x === y ? 0 : x < y ? -1 : 1);
    groups.upcoming.sort((a, b) => (a.enabled === false) - (b.enabled === false) || compare(nextOf(a), nextOf(b)) || byName(a, b));
    groups.finished.sort((a, b) => compare(endOf(b), endOf(a)) || byName(a, b));
    return groups;
}

/**
 * Validate the schedule form and build the request body.
 * Returns {payload} or {error}. Fields that do not apply are left out rather than sent as null.
 */
function buildSchedulePayload(form, { nowMs, tz, editing = false }) {
    const { target, frequency } = form;
    const payload = { name: target.name, schedule_type: frequency };
    if (!editing) {
        const isPlaylist = target.target_type === 'playlist';
        payload.target_type = isPlaylist ? 'playlist' : 'media';
        payload.jellyfin_item_id = target.id;
        payload.item_type = isPlaylist ? 'Playlist' : (target.type || 'Movie');
        payload.image_tag = target.image_tag || null;
    }
    if (frequency === 'once') {
        const ms = parseWallTime(form.datetime, tz);
        if (ms === null) return { error: 'Choose a date and time.' };
        if (ms < nowMs + MIN_LEAD_SECONDS * 1000) {
            return { error: `Choose a time at least ${MIN_LEAD_SECONDS} seconds from now. It is ${formatClock(nowMs, tz)}.` };
        }
        payload.scheduled_time = form.datetime.length === 16 ? `${form.datetime}:00` : form.datetime;
    } else {
        if (!/^\d{2}:\d{2}/.test(form.timeOfDay || '')) return { error: 'Choose a playback time.' };
        payload.time_of_day = form.timeOfDay.slice(0, 5);
        if (frequency === 'weekly') payload.days_of_week = form.weeklyDay;
        if (frequency === 'custom_days') payload.days_of_week = parseDays((form.customDays || []).join(',')).join(',');
        if (frequency !== 'daily' && !payload.days_of_week) return { error: 'Choose at least one day.' };
    }
    payload.auto_turn_off = Boolean(form.autoTurnOff);
    return { payload: { ...payload, ...trackPrefsPayload(form.tracks) } };
}

function trackPrefsPayload(tracks) {
    if (!tracks || !tracks.enabled) return { audio_language: null, subtitle_enabled: null, subtitle_language: null };
    return {
        audio_language: tracks.audio || null,
        subtitle_enabled: Boolean(tracks.subtitles),
        subtitle_language: (tracks.subtitles && tracks.subtitleLanguage) || null,
    };
}

function describeTracks(job) {
    const language = (code) => LANGUAGE_NAMES[code] || String(code).toUpperCase();
    const parts = [];
    if (job.audio_language) parts.push(`${language(job.audio_language)} audio`);
    if (job.subtitle_enabled === false) parts.push('no subtitles');
    if (job.subtitle_enabled === true) parts.push(job.subtitle_language ? `${language(job.subtitle_language)} subtitles` : 'subtitles on');
    return parts.join(', ');
}

// --- A running job ---
function providerName(provider) {
    return PROVIDER_NAMES[provider] || 'the media app';
}

/** {step: 0-4, chip, label, tone, starting} for a running job. */
function describeStage(job) {
    const app = providerName(job.media_provider);
    const start = (step, label) => ({ step, label, chip: 'Starting', tone: 'busy', starting: true });
    switch (job.stage) {
        case 'queued': return start(0, 'Waiting to start');
        case 'connecting': return start(0, 'Connecting to the TV');
        case 'waking': return start(1, 'Waking the TV');
        case 'launching': return start(2, `Opening ${app}`);
        case 'waiting_player': return start(2, `Waiting for ${app} to be ready`);
        case 'starting': return start(3, 'Starting playback');
        case 'confirming': return start(3, 'Checking that it is playing');
        case 'paused': return { step: 4, label: 'Paused', chip: 'Paused', tone: 'warn', starting: false };
        case 'finishing': return { step: 4, label: 'Finishing', chip: 'Finishing', tone: 'busy', starting: false };
        default: return { step: 4, label: 'Playing', chip: 'Playing', tone: 'ok', starting: false };
    }
}

/** What will happen to the TV when this run ends. */
function describeAutoOff(job, nowMs, pauseLimitMinutes) {
    if (!job.auto_turn_off) return 'The TV stays on when this finishes.';
    if (job.stage === 'paused') return `The TV turns off if this stays paused for ${pauseLimitMinutes || 60} minutes.`;
    if (job.stage === 'finishing') return 'Turning the TV off...';
    if (!job.turn_off_timestamp || describeStage(job).starting) return 'The TV turns off when this finishes.';
    const left = job.turn_off_timestamp - nowMs / 1000;
    return left > 0 ? `TV turns off in ${formatCountdown(left)}` : 'Turning the TV off shortly...';
}

/** Position now, advancing locally for at most a minute without news from the server. */
function positionAt(track, nowMs) {
    const elapsed = track.moving ? Math.min(60, Math.max(0, (nowMs - track.at) / 1000)) : 0;
    const position = track.position + elapsed;
    return track.duration ? Math.min(track.duration, position) : position;
}

/**
 * Fold a poll result into the local position. The server refreshes positions every ~10s, so a
 * repeated or slightly older value must not make the bar jump back; a real seek must.
 */
function mergePosition(previous, job, nowMs) {
    if (typeof job.position_seconds !== 'number') return null;
    const next = {
        item: job.now_playing || null,
        duration: job.duration_seconds || null,
        reported: job.position_seconds,
        position: job.position_seconds,
        at: nowMs,
        moving: job.stage === 'playing',
    };
    const continues = previous && previous.moving && next.moving
        && previous.item === next.item && previous.duration === next.duration;
    if (!continues) return next;
    if (previous.reported === next.reported) return previous;
    const estimate = positionAt(previous, nowMs);
    if (estimate > next.reported && estimate - next.reported <= 15) next.position = estimate;
    return next;
}

/** State of a run the user started: "running" | "waiting" | "done" | "failed". */
function watchOutcome(job, watch) {
    if (job.status === 'running') return 'running';
    const ranSince = typeof job.last_run_timestamp === 'number' && job.last_run_timestamp * 1000 >= watch.since - 2000;
    const neverRecorded = !job.last_run_timestamp && !isRecurring(job) && job.status !== 'pending';
    if (!watch.seenRunning && !ranSince && !neverRecorded) return 'waiting';
    return isProblem(isRecurring(job) ? job.last_run_status : job.status) ? 'failed' : 'done';
}

/** Delay before the next schedule poll. */
function nextPollDelay(jobs, nowMs, { watching = false, failures = 0 } = {}) {
    if (failures > 0) return Math.min(POLL_MS.reconnect * failures, POLL_MS.reconnectMax);
    const running = jobs.filter((j) => j.status === 'running');
    if (running.some((j) => describeStage(j).starting)) return POLL_MS.starting;
    if (running.length) return POLL_MS.playing;
    if (watching) return POLL_MS.starting;
    let delay = POLL_MS.idle;
    for (const job of jobs) {
        if (job.status !== 'pending' || job.enabled === false || !job.next_run_timestamp) continue;
        const dueIn = job.next_run_timestamp * 1000 - nowMs;
        if (dueIn > -60000) delay = Math.min(delay, Math.max(POLL_MS.starting, dueIn + 1000));
    }
    return delay;
}

// --- TV status ---
/** /api/tv/status uses adb_state/adb_reachable/adb_message, adb-connect uses state/is_ready/message. */
function normalizeAdbStatus(raw) {
    const status = raw || {};
    return {
        state: status.adb_state ?? status.state ?? 'offline',
        ready: Boolean(status.adb_reachable ?? status.is_ready),
        message: status.adb_message ?? status.message ?? '',
    };
}

function describeTvStatus(status, connected = true) {
    if (!connected) return { label: 'Reconnecting...', led: 'partial', detail: UNREACHABLE_MESSAGE };
    if (!status) return { label: 'Checking TV...', led: '', detail: 'Checking the TV' };
    const { state: adb, ready, message } = normalizeAdbStatus(status);
    const view = (label, led, detail = message) => ({ label, led, detail: detail || label });
    if (adb === 'not_configured' || !status.configured_tv_ip) return view('Set up TV', '', 'Enter the address of your TV in Settings.');
    if (adb === 'unauthorized') return view('Prompt on TV', 'partial', ADB_PROMPT_HELP);
    if (status.playback_state === 'playing' || status.playback_state === 'buffering') return view('TV: Playing', 'connected', status.now_playing || message);
    if (status.playback_state === 'paused') return view('TV: Paused', 'partial', status.now_playing || message);
    if (adb === 'standby' || (ready && status.screen_on === false)) return view('TV: Standby', 'standby');
    if (ready) return view('TV: On', 'connected');
    return view('TV: Offline', 'offline');
}

/** Why upcoming jobs may not work, judging by the TV right now. Empty when there is nothing to say. */
function tvRunWarning(status) {
    if (!status) return '';
    const { state: adb, ready, message } = normalizeAdbStatus(status);
    if (adb === 'not_configured' || !status.configured_tv_ip) return 'No TV address is set, so jobs cannot wake the TV. Add it in Settings.';
    if (adb === 'unauthorized') return `The TV has not approved this app, so jobs cannot wake it. ${ADB_PROMPT_HELP}`;
    if (ready || adb === 'standby' || adb === 'on' || adb === 'device') return '';
    return `The TV is not answering right now, so the next job may not be able to wake it. Leave it in standby, not fully off. ${message}`.trim();
}

// --- Media items ---
function getImageUrl(itemId, tag) {
    const url = `/api/image/${encodeURIComponent(itemId)}`;
    return tag ? `${url}?tag=${encodeURIComponent(tag)}` : url;
}

function extractEpLabel(name) {
    const match = String(name || '').match(/S\d+E\d+|E\d+/i);
    return match ? match[0].toUpperCase() : 'EP';
}

function fallbackLabel(item) {
    if (item.target_type === 'playlist' || item.type === 'Playlist') return 'LIST';
    if (item.type === 'Episode' || / - S\d+E\d+/.test(item.name || '')) return extractEpLabel(item.name);
    return item.type ? String(item.type).toUpperCase() : 'MEDIA';
}

/** Episodes are stored under "Series - S1E2: Title" so they read well outside their series. */
function episodeItem(series, episode) {
    const code = `S${episode.season_number ?? 1}E${episode.episode_number ?? 1}`;
    return {
        id: episode.id,
        name: `${series.name} - ${code}: ${episode.name}`,
        type: 'Episode',
        image_tag: episode.image_tag || null,
        runtime_minutes: episode.runtime_minutes || null,
    };
}

function playlistItemPayload(item) {
    return {
        jellyfin_item_id: item.id,
        name: item.name,
        item_type: item.type || 'Movie',
        image_tag: item.image_tag || null,
        runtime_minutes: item.runtime_minutes || null,
    };
}

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/** Hands out request slots where starting a new one aborts and outdates the previous one. */
function createLatest() {
    let current = null;
    return {
        start() {
            if (current) current.abort();
            const own = new AbortController();
            current = own;
            return {
                signal: own.signal,
                isCurrent: () => current === own,
                done() { if (current === own) current = null; },
            };
        },
        cancel() {
            if (current) current.abort();
            current = null;
        },
        get pending() { return current !== null; },
    };
}

// --- Application State ---
const state = {
    activeView: 'browser', // 'browser' | 'playlists' | 'timeline'
    connected: true,
    pollFailures: 0,
    clockSkewMs: 0,

    settings: {}, // exactly what the server last reported
    settingsLoaded: false,
    settingsDraft: { tv_type: null, media_provider: null }, // picked in the dialog, not saved yet
    dirtyFields: new Set(), // settings inputs edited since the dialog opened
    jellyfinUsers: null,

    library: { type: 'Movie,Series', category: '', query: '', items: new Map(), offset: 0, total: 0, scrollY: 0 },
    series: null, // { item, episodes: Map }
    playlists: [],
    openPlaylistId: null, // set while the playlist detail page is showing
    currentPlaylist: null,
    playlistCheck: '', // library check of the open playlist: 'checking' | 'done' | 'failed'
    playlistEditing: false,
    playlistAvailability: new Map(), // playlist item id -> true | false | null
    editingPlaylistId: null,
    picker: null, // { playlistId, items: Map, offset, total, series, seasons, seasonId, episodes }
    targetForPlaylist: null,

    selectedMedia: null, // what the schedule dialog is about
    editingJob: null,
    frequency: 'once',
    scheduleSession: 0, // changes each time the schedule dialog opens

    jobs: [],
    jobsLoaded: false,
    jobsSignature: null,
    busyJobs: new Set(),
    positions: new Map(),
    watchedRuns: new Map(), // job id -> { name, since, seenRunning }
    failedRun: null, // { id, name, reason }
    showAllFinished: false,
    history: { entries: [], loaded: false, error: '', problemsOnly: false, expanded: false },

    tvStatus: null,
    holdTvStatusUntil: 0,
    tvMove: { dismissed: '', error: '' }, // dismissed: a suggested ip, or 'prompt'
    setupTab: 'tv-tab',
    healthCheckedAt: 0,
};

const latest = {
    settings: createLatest(),
    library: createLatest(),
    seasons: createLatest(),
    episodes: createLatest(),
    playlists: createLatest(),
    playlistDetail: createLatest(),
    playlistOptions: createLatest(),
    picker: createLatest(),
    schedule: createLatest(),
    history: createLatest(),
    tv: createLatest(),
    samsung: createLatest(),
};

const serverNow = () => Date.now() + state.clockSkewMs;
const appTz = () => (isValidTimeZone(state.settings.app_timezone) ? state.settings.app_timezone : BROWSER_TZ);
const jobById = (id) => state.jobs.find((j) => j.id === id);

/** True when the scheduler's wall clock differs from this device's. */
function zonesDiffer(ms = serverNow()) {
    return zoneOffset(ms, appTz()) !== zoneOffset(ms, BROWSER_TZ);
}

// --- DOM Elements Cache ---
const ELEMENT_IDS = [
    // Shell, header and banners
    'appShell', 'headerStatusDot', 'headerStatusLabel', 'tvStatusPill', 'openSettingsBtn',
    'connectionBar', 'connectionText', 'setupBanner', 'bannerMsg', 'bannerActionBtn',
    'healthBanner', 'healthBannerText', 'tvMoveBanner', 'tvMoveText', 'tvMoveUseBtn', 'tvMoveDismissBtn',
    'pendingCountBadge', 'playlistsCountBadge', 'browserView', 'playlistsView', 'timelineView',
    // Library
    'searchInput', 'clearSearchBtn', 'refreshMediaBtn', 'mediaContainer', 'loadMoreWrap', 'loadMoreBtn', 'libraryCount',
    'seriesView', 'backToLibraryBtn', 'seriesHero', 'seasonsSlider', 'episodesList',
    // Playlists
    'playlistsMainContainer', 'playlistsGrid', 'emptyPlaylistsState', 'openCreatePlaylistBtn', 'createFirstPlaylistBtn',
    'playlistDetailView', 'backToPlaylistsBtn', 'openAddItemsToPlaylistBtn', 'editPlaylistInfoBtn', 'deletePlaylistBtn',
    'playlistHero', 'playlistCheckNote', 'playPlaylistNowBtn', 'schedulePlaylistBtn', 'playlistItemsList',
    'browseAddItemsModal', 'browseAddItemsModalTitle', 'closeBrowseAddItemsModal', 'closeBrowseAddItemsBtn',
    'playlistSearchInput', 'playlistPickerContainer',
    'addToPlaylistModal', 'closeAddToPlaylistModal', 'addToPlaylistMediaCard', 'targetPlaylistSelect',
    'newPlaylistInlineName', 'cancelAddToPlaylistBtn', 'confirmAddToPlaylistBtn',
    'playlistFormModal', 'closePlaylistFormModal', 'playlistFormModalTitle', 'playlistNameInput', 'playlistDescInput',
    'cancelPlaylistFormBtn', 'savePlaylistFormBtn',
    // Schedule dialog
    'scheduleModal', 'scheduleModalTitle', 'closeScheduleModal', 'modalMediaCard', 'recurrenceToggleGroup',
    'timingOnceSection', 'timingRecurringSection', 'scheduleDatetime', 'weeklyDayGroup', 'scheduleWeeklyDay',
    'customDaysGroup', 'scheduleTimeOfDay', 'scheduleTzNote', 'schedulePreview', 'scheduleError', 'autoTurnOffToggle',
    'toggleTrackPrefs', 'trackPrefsContainer', 'audioLanguageSelect', 'subtitleEnableToggle', 'subtitleLanguageGroup',
    'subtitleLanguageSelect', 'instantPlayBtn', 'confirmScheduleBtn',
    // Schedule view
    'refreshTimelineBtn', 'timelineTzNote', 'timelineState', 'runStatusLive', 'runAlert', 'runAlertTitle', 'runAlertText',
    'runAlertRetryBtn', 'runAlertDismissBtn', 'nowPlayingSection', 'nowPlayingList', 'upcomingSection', 'upcomingTvNote',
    'upcomingList', 'finishedSection', 'finishedList', 'finishedMoreBtn', 'clearFinishedBtn',
    'historySection', 'historyAllBtn', 'historyProblemsBtn', 'historyList', 'historyState', 'historyMoreBtn',
    // Settings dialog
    'settingsModal', 'closeSettingsModal', 'androidTvPanel', 'samsungTvPanel', 'tvTypeNote',
    'adbBoxDot', 'adbBoxTitle', 'adbBoxMessage', 'tvPromptCallout', 'verifyAuthBtn', 'refreshAdbStatusBtn',
    'tvIpInput', 'tvPortInput', 'tvNameInput', 'connectTvBtn', 'saveTvSettingsBtn', 'testWakeBtn', 'testLaunchAppBtn', 'testSleepBtn',
    'samsungStatusDot', 'samsungStatusTitle', 'samsungStatusMessage', 'refreshSamsungStatusBtn', 'samsungIpInput',
    'samsungMacInput', 'samsungAppSelect', 'saveSamsungSettingsBtn', 'samsungWakeBtn', 'samsungLaunchBtn', 'samsungSleepBtn',
    'mediaProviderNote', 'jellyfinPanel', 'plexPanel', 'jfUrlInput', 'jfKeyInput', 'jfUserSelect', 'testJfBtn', 'saveJfSettingsBtn',
    'plexUrlInput', 'plexTokenInput', 'testPlexBtn', 'plexTestResult', 'plexPlayerIpInput', 'savePlexSettingsBtn',
    'timezoneSelect', 'browserTzHint', 'browserClockPreview', 'serverClockPreview', 'saveTimezoneBtn', 'autoDetectTzBtn',
    'pauseLimitInput', 'savePauseLimitBtn',
    // Confirm dialog and toasts
    'confirmModal', 'confirmTitle', 'confirmText', 'confirmOkBtn', 'confirmCancelBtn', 'toastContainer',
];
const elements = Object.fromEntries(ELEMENT_IDS.map((id) => [id, document.getElementById(id)]));

const elementLists = {
    viewTabs: document.querySelectorAll('.view-tab'),
    filterChips: document.querySelectorAll('.filter-chip'),
    presetButtons: document.querySelectorAll('.btn-preset'),
    settingsTabs: document.querySelectorAll('.settings-tab'),
    settingsPanels: document.querySelectorAll('.settings-panel'),
    tvTypeButtons: document.querySelectorAll('.tv-type-btn'),
    mediaProviderButtons: document.querySelectorAll('.media-provider-btn'),
};

// --- DOM helpers ---
function setText(el, text) {
    if (el.textContent !== text) el.textContent = text;
}

/** Skips the write when nothing changed, so focus, menus and images survive a poll. */
function setHtml(el, content) {
    const markup = toMarkup(content);
    if (el.renderedMarkup === markup) return;
    el.renderedMarkup = markup;
    el.innerHTML = markup;
}

function show(el, visible = true) {
    el.classList.toggle('hidden', !visible);
}

/** A lookup that still finds the control after its card has been rebuilt. */
function rememberFocus(el) {
    if (!el || el === document.body) return () => null;
    const root = el.closest('[id]');
    const card = el.closest('[data-key]');
    const { action, id } = el.dataset;
    const inCard = card ? `[data-key="${CSS.escape(card.dataset.key)}"] ` : '';
    const selector = `${inCard}[data-action="${CSS.escape(action || '')}"]${id ? `[data-id="${CSS.escape(id)}"]` : ''}`;
    return () => {
        if (el.isConnected) return el;
        return root && action ? root.querySelector(selector) : null;
    };
}

/**
 * Make container's children match items. A card is replaced only when its markup changed; its
 * image element and keyboard focus carry over.
 */
function reconcileList(container, items, render) {
    const focusedBefore = container.contains(document.activeElement) ? document.activeElement : null;
    const findFocus = rememberFocus(focusedBefore);
    const rendered = items.map((item) => ({ key: String(item.id), markup: toMarkup(render(item)) }));
    const wanted = new Set(rendered.map((r) => r.key));
    const existing = new Map();
    for (const node of [...container.children]) {
        if (wanted.has(node.dataset.key)) existing.set(node.dataset.key, node);
        else node.remove();
    }

    let cursor = container.firstElementChild;
    for (const { key, markup } of rendered) {
        const old = existing.get(key);
        let node = old;
        if (!old || old.renderedMarkup !== markup) {
            const template = document.createElement('template');
            template.innerHTML = markup;
            node = template.content.firstElementChild;
            node.renderedMarkup = markup;
            if (old) {
                const oldImage = old.querySelector('img');
                const newImage = node.querySelector('img');
                if (oldImage && newImage && oldImage.getAttribute('src') === newImage.getAttribute('src')) newImage.replaceWith(oldImage);
                if (cursor === old) cursor = node;
                old.replaceWith(node);
            }
        }
        if (node === cursor) cursor = cursor.nextElementSibling;
        else container.insertBefore(node, cursor);
    }
    if (focusedBefore && document.activeElement !== focusedBefore) findFocus()?.focus({ preventScroll: true });
}

/** Route clicks on [data-action] inside container to handlers[action](button, event). */
function delegate(container, handlers) {
    container.addEventListener('click', (event) => {
        const button = event.target.closest('[data-action]');
        if (!button || !container.contains(button) || isBusy(button)) return;
        handlers[button.dataset.action]?.(button, event);
    });
}

function isBusy(button) {
    return button.getAttribute('aria-disabled') === 'true';
}

/**
 * Run fn with the button marked busy. Repeated clicks are ignored until it settles, and errors
 * become a toast. Uses aria-disabled, not disabled, so the button keeps keyboard focus.
 * fn receives a function that updates the busy label.
 */
async function withBusy(button, busyLabel, fn) {
    if (isBusy(button)) return undefined;
    const label = button.textContent;
    button.setAttribute('aria-disabled', 'true');
    button.setAttribute('aria-busy', 'true');
    let shown = '';
    const setLabel = (text) => {
        shown = text;
        button.textContent = text;
    };
    if (busyLabel) setLabel(busyLabel);
    try {
        return await fn(setLabel);
    } catch (err) {
        reportError(err);
        return undefined;
    } finally {
        button.removeAttribute('aria-disabled');
        button.removeAttribute('aria-busy');
        if (shown && button.textContent === shown) button.textContent = label;
    }
}

/** Set a select's value, adding the option if the list does not have it. */
function selectValue(select, value, label = value) {
    const wanted = value ?? '';
    if (![...select.options].some((o) => o.value === wanted)) select.add(new Option(label, wanted));
    select.value = wanted;
}

function thumb(item, extraClass = '') {
    const url = item.image_tag ? getImageUrl(item.id, item.image_tag) : '';
    const label = fallbackLabel(item);
    if (url && !failedImages.has(url)) {
        return html`<img class="thumb ${extraClass}" src="${url}" alt="" loading="lazy" data-fallback="${label}">`;
    }
    return html`<div class="thumb ${extraClass}" aria-hidden="true">${label}</div>`;
}

const failedImages = new Set();

/** Swap a broken poster for its text tile (many scheduled items are no longer in the library). */
function handleImageError(event) {
    const img = event.target;
    if (img.tagName !== 'IMG' || !img.dataset.fallback) return;
    failedImages.add(img.getAttribute('src'));
    const tile = document.createElement('div');
    tile.className = img.className.replace('poster-img', 'poster-fallback');
    tile.setAttribute('aria-hidden', 'true');
    tile.textContent = img.dataset.fallback;
    img.replaceWith(tile);
}

function loadingBox(text, compact = false) {
    return html`<div class="state-box ${compact ? 'compact' : ''}" role="status"><span class="spinner"></span><p>${text}</p></div>`;
}

function messageBox({ title, text, actions = [], compact = false, alert = false }) {
    return html`
        <div class="state-box ${compact ? 'compact' : ''}" role="${alert ? 'alert' : 'status'}">
            ${title ? html`<h3>${title}</h3>` : ''}
            ${text ? html`<p>${text}</p>` : ''}
            ${actions.length ? html`<div class="flex flex-wrap justify-center gap-2">${actions.map(([action, label], i) => html`
                <button class="btn ${i ? 'btn-secondary' : 'btn-primary'}" data-action="${action}">${label}</button>`)}</div>` : ''}
        </div>`;
}

// --- Toasts ---
function showToast(message, type = 'success') {
    const text = errorText(message, 'Something went wrong');
    const container = elements.toastContainer;
    for (const old of [...container.children]) {
        if (old.dataset.text === text) old.remove();
    }
    while (container.children.length >= 3) container.firstElementChild.remove();

    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.dataset.text = text;
    toast.setAttribute('role', type === 'error' || type === 'warning' ? 'alert' : 'status');
    toast.innerHTML = toMarkup(html`<span class="toast-text">${text}</span><button class="icon-btn" aria-label="Dismiss message">✕</button>`);

    let timer = null;
    const dismiss = () => {
        clearTimeout(timer);
        toast.classList.add('leaving');
        setTimeout(() => toast.remove(), 250);
    };
    const resume = () => {
        clearTimeout(timer);
        timer = setTimeout(dismiss, TOAST_MS[type] || TOAST_MS.info);
    };
    toast.querySelector('button').addEventListener('click', dismiss);
    toast.addEventListener('pointerenter', () => clearTimeout(timer));
    toast.addEventListener('pointerleave', resume);
    container.appendChild(toast);
    resume();
}

function reportError(err) {
    if (err?.aborted) return;
    console.warn(err);
    showToast(err?.message || 'Something went wrong', 'error');
}

// --- Dialogs ---
const openModals = []; // { el, findOpener, beforeClose, onClose }, topmost last

function openModal(el, { focus, beforeClose, onClose } = {}) {
    if (openModals.some((m) => m.el === el)) return;
    openModals.push({ el, findOpener: rememberFocus(document.activeElement), beforeClose, onClose });
    show(el);
    syncModalLayers();
    (focus || el.querySelector('[role="dialog"], [role="alertdialog"]')).focus({ preventScroll: true });
}

function closeModal(el) {
    const index = openModals.findIndex((m) => m.el === el);
    if (index < 0) return;
    const [modal] = openModals.splice(index, 1);
    show(el, false);
    syncModalLayers();
    const opener = modal.findOpener();
    if (opener && opener.getClientRects().length) opener.focus({ preventScroll: true });
    else if (!openModals.length) document.querySelector('.view-section.active h2')?.focus({ preventScroll: true });
    modal.onClose?.();
}

/** Close on the user's request, unless the dialog wants to keep unsaved input. */
async function requestCloseModal(el) {
    const modal = openModals.find((m) => m.el === el);
    if (!modal || (modal.beforeClose && !(await modal.beforeClose()))) return;
    closeModal(el);
}

/** Only the top dialog can be reached; the page and lower dialogs are inert behind it. */
function syncModalLayers() {
    elements.appShell.inert = openModals.length > 0;
    document.body.classList.toggle('modal-open', openModals.length > 0);
    openModals.forEach((m, i) => { m.el.inert = i < openModals.length - 1; });
}

function confirmDialog({ title, text, confirmLabel, cancelLabel = 'Cancel', danger = false }) {
    if (openModals.some((m) => m.el === elements.confirmModal)) return Promise.resolve(false);
    setText(elements.confirmTitle, title);
    setText(elements.confirmText, text);
    setText(elements.confirmOkBtn, confirmLabel);
    setText(elements.confirmCancelBtn, cancelLabel);
    elements.confirmOkBtn.className = `btn ${danger ? 'btn-danger-solid' : 'btn-primary'}`;
    return new Promise((resolve) => {
        let answer = false;
        elements.confirmOkBtn.onclick = () => {
            answer = true;
            closeModal(elements.confirmModal);
        };
        openModal(elements.confirmModal, {
            focus: danger ? elements.confirmCancelBtn : elements.confirmOkBtn,
            onClose: () => resolve(answer),
        });
    });
}

// --- API Client Layer ---
/**
 * Fetch JSON. Throws ApiError with a message fit for the user.
 * `poll` marks background requests, whose timeouts count as a lost connection.
 */
async function requestFull(path, { method = 'GET', body, signal, timeoutMs, fallback = 'The request failed', poll = false } = {}) {
    const controller = new AbortController();
    const forwardAbort = () => controller.abort();
    if (signal?.aborted) forwardAbort();
    signal?.addEventListener('abort', forwardAbort);
    let timedOut = false;
    const timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
    }, timeoutMs || (method === 'GET' ? 45000 : 90000));

    try {
        const res = await fetch(path, {
            method,
            cache: 'no-store',
            headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
            signal: controller.signal,
        });
        const text = await res.text();
        noteConnection(true);
        let data = null;
        if (text) {
            try {
                data = JSON.parse(text);
            } catch (e) {
                data = null; // e.g. an HTML error page from a proxy
            }
        }
        if (!res.ok) throw new ApiError(errorText(data, `${fallback} (error ${res.status}).`), { status: res.status, body: data });
        return { data, headers: res.headers };
    } catch (err) {
        if (err instanceof ApiError) throw err;
        if (signal?.aborted) throw new ApiError('Cancelled', { aborted: true });
        if (timedOut) {
            if (poll) noteConnection(false);
            throw new ApiError(`${fallback}: the server took too long to answer. Try again.`, { network: true });
        }
        noteConnection(false);
        throw new ApiError(UNREACHABLE_MESSAGE, { network: true });
    } finally {
        clearTimeout(timer);
        signal?.removeEventListener('abort', forwardAbort);
    }
}

async function request(path, options) {
    return (await requestFull(path, options)).data;
}

function withQuery(path, params) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
        if (value !== '' && value !== null && value !== undefined) query.append(key, value);
    }
    const text = query.toString();
    return text ? `${path}?${text}` : path;
}

const seg = encodeURIComponent;

const api = {
    getSettings: (signal) => request('/api/settings?check=false', { signal, fallback: 'Could not load the settings' }),
    saveSettings: (updates) => request('/api/settings', { method: 'POST', body: updates, fallback: 'Could not save the settings' }),
    // Without arguments these test the saved connection.
    testJellyfin: (url, apiKey) => request(withQuery('/api/jellyfin/test', { url, api_key: apiKey }), { fallback: 'Could not test Jellyfin' }),
    testPlex: (url, token) => request(withQuery('/api/plex/test', { url, token }), { fallback: 'Could not test Plex' }),
    getHealth: () => request('/api/health', { timeoutMs: 15000, poll: true }),

    getTvStatus: (signal) => request('/api/tv/status', { signal, timeoutMs: 30000, fallback: 'Could not check the TV' }),
    connectAdb: (ip, port) => request('/api/tv/adb-connect', { method: 'POST', body: { ip, port }, fallback: 'Could not connect to the TV' }),
    testWake: () => request('/api/tv/test-wake', { method: 'POST', fallback: 'Could not wake the TV' }),
    testSleep: () => request('/api/tv/test-sleep', { method: 'POST', fallback: 'Could not put the TV in standby' }),
    testLaunch: () => request('/api/tv/test-launch', { method: 'POST', fallback: 'Could not open the media app' }),
    getSamsungStatus: (signal) => request('/api/tv/samsung/status', { signal, fallback: 'Could not check the Samsung TV' }),
    wakeSamsung: (ip, mac) => request('/api/tv/samsung/wake', { method: 'POST', body: { ip, mac }, fallback: 'Could not wake the Samsung TV' }),
    launchSamsungApp: (appId) => request('/api/tv/samsung/launch-app', { method: 'POST', body: { app_id: appId }, fallback: 'Could not open the app' }),
    sendSamsungKey: (key) => request('/api/tv/samsung/key', { method: 'POST', body: { key }, fallback: 'The TV did not accept the key' }),

    async fetchMedia({ query = '', type = 'Movie,Series', category = '', offset = 0, signal }) {
        const path = withQuery('/api/search', { q: query.trim(), type, category, limit: PAGE_SIZE, offset });
        const { data, headers } = await requestFull(path, { signal, fallback: 'Could not load the library' });
        const items = data || [];
        const counted = Number.parseInt(headers.get('X-Total-Count') ?? '', 10);
        return { items, total: Number.isNaN(counted) ? offset + items.length : counted };
    },
    getSeasons: (seriesId, signal) => request(`/api/series/${seg(seriesId)}/seasons`, { signal, fallback: 'Could not load the seasons' }),
    getEpisodes: (seriesId, seasonId, signal) => request(
        withQuery(`/api/series/${seg(seriesId)}/episodes`, { season_id: seasonId }), { signal, fallback: 'Could not load the episodes' }),

    getPlaylists: (signal) => request('/api/playlists', { signal, fallback: 'Could not load the playlists' }),
    getPlaylist: (id, { check = false, signal } = {}) => request(
        withQuery(`/api/playlists/${seg(id)}`, { check: check ? 'true' : '' }), { signal, fallback: 'Could not load the playlist' }),
    createPlaylist: (data) => request('/api/playlists', { method: 'POST', body: data, fallback: 'Could not create the playlist' }),
    updatePlaylist: (id, data) => request(`/api/playlists/${seg(id)}`, { method: 'PUT', body: data, fallback: 'Could not update the playlist' }),
    deletePlaylist: (id, force = false) => request(
        withQuery(`/api/playlists/${seg(id)}`, { force: force ? 'true' : '' }), { method: 'DELETE', fallback: 'Could not delete the playlist' }),
    addItemToPlaylist: (id, item) => request(`/api/playlists/${seg(id)}/items`, { method: 'POST', body: item, fallback: 'Could not add the item' }),
    removeItemFromPlaylist: (id, itemId) => request(
        `/api/playlists/${seg(id)}/items/${seg(itemId)}`, { method: 'DELETE', fallback: 'Could not remove the item' }),
    reorderPlaylist: (id, itemIds) => request(
        `/api/playlists/${seg(id)}/reorder`, { method: 'POST', body: { item_ids: itemIds }, fallback: 'Could not change the order' }),
    playPlaylistNow: (id, options = {}) => request(
        `/api/playlists/${seg(id)}/play-now`, { method: 'POST', body: { auto_turn_off: true, ...options }, fallback: 'Could not start the playlist' }),

    getSchedules: (signal) => request('/api/schedule', { signal, timeoutMs: 15000, poll: true, fallback: 'Could not load the schedule' }),
    createSchedule: (data) => request('/api/schedule', { method: 'POST', body: data, fallback: 'Could not create the schedule' }),
    updateSchedule: (id, data) => request(`/api/schedule/${seg(id)}`, { method: 'PUT', body: data, fallback: 'Could not save the schedule' }),
    deleteSchedule: (id) => request(`/api/schedule/${seg(id)}`, { method: 'DELETE', fallback: 'Could not delete the schedule' }),
    setEnabled: (id, enabled) => request(`/api/schedule/${seg(id)}/enabled`, { method: 'POST', body: { enabled }, fallback: 'Could not change the schedule' }),
    skipNext: (id, skip) => request(`/api/schedule/${seg(id)}/skip-next`, { method: 'POST', body: { skip }, fallback: 'Could not change the schedule' }),
    runJob: (id) => request(`/api/schedule/${seg(id)}/run`, { method: 'POST', fallback: 'Could not start playback' }),
    stopJob: (id, sleepTv) => request(`/api/schedule/${seg(id)}/stop`, { method: 'POST', body: { sleep_tv: sleepTv }, fallback: 'Could not stop playback' }),
    playNow: (data) => request('/api/play-now', { method: 'POST', body: data, fallback: 'Could not start playback' }),
    getHistory: (signal) => request(withQuery('/api/history', { limit: HISTORY_LIMIT }), { signal, fallback: 'Could not load the history' }),
};

// --- Library ---
function showLibraryGrid() {
    latest.seasons.cancel();
    latest.episodes.cancel();
    state.series = null;
    show(elements.seriesView, false);
    show(elements.mediaContainer);
}

async function loadLibraryMedia({ append = false } = {}) {
    const lib = state.library;
    const req = latest.library.start();
    lib.failedOffline = false;
    lib.interrupted = false;
    showLibraryGrid();

    const grid = elements.mediaContainer.querySelector('.media-grid');
    if (!append) {
        lib.offset = 0;
        show(elements.loadMoreWrap, false);
        // Keep the old results on screen, dimmed, instead of flashing a spinner on every keystroke.
        if (grid) grid.style.opacity = '0.4';
        else setHtml(elements.mediaContainer, loadingBox('Loading library...'));
    }

    try {
        const { items, total } = await api.fetchMedia({ ...lib, signal: req.signal });
        if (!req.isCurrent()) return;
        lib.total = total;
        lib.offset += items.length;
        if (append) appendMediaCards(items);
        else renderMediaGrid(items);
        if (!items.length) lib.total = lib.offset; // the server has nothing more, whatever the count said
        renderLoadMore();
    } catch (err) {
        if (!req.isCurrent()) return;
        if (append) {
            reportError(err);
            return;
        }
        lib.failedOffline = err.network;
        setHtml(elements.mediaContainer, messageBox({
            title: 'The library did not load',
            text: err.message,
            actions: [['retry', 'Try again'], ['settings', 'Media server settings']],
            alert: true,
        }));
    } finally {
        req.done();
    }
}

function renderLoadMore() {
    const { offset, total } = state.library;
    show(elements.loadMoreWrap, offset > 0);
    show(elements.loadMoreBtn, offset < total);
    setText(elements.libraryCount, offset < total ? `Showing ${offset} of ${total}` : plural(total, 'title'));
}

function renderMediaGrid(items) {
    const lib = state.library;
    lib.items = new Map(items.map((item) => [String(item.id), item]));
    if (items.length) {
        setHtml(elements.mediaContainer, html`<div class="media-grid">${items.map(mediaCard)}</div>`);
        elements.mediaContainer.firstElementChild.style.opacity = '';
        return;
    }
    if (lib.query) {
        setHtml(elements.mediaContainer, messageBox({
            title: `Nothing found for "${lib.query}"`,
            text: 'Check the spelling, or choose All to search movies and shows.',
            actions: [['clear-search', 'Clear search']],
        }));
    } else {
        setHtml(elements.mediaContainer, messageBox({
            title: 'Nothing here yet',
            text: `${providerName(state.settings.media_provider)} returned no titles for this filter. If that looks wrong, check the media server in Settings.`,
            actions: [['retry', 'Reload'], ['settings', 'Media server settings']],
        }));
    }
}

function appendMediaCards(items) {
    const grid = elements.mediaContainer.querySelector('.media-grid');
    const fresh = items.filter((item) => !state.library.items.has(String(item.id)));
    if (!grid || !fresh.length) return;
    fresh.forEach((item) => state.library.items.set(String(item.id), item));
    const hadFocus = document.activeElement === elements.loadMoreBtn;
    const firstNew = grid.children.length;
    grid.insertAdjacentHTML('beforeend', toMarkup(fresh.map(mediaCard)));
    elements.mediaContainer.renderedMarkup = null;
    if (hadFocus) grid.children[firstNew].querySelector('button').focus({ preventScroll: true });
}

function mediaCard(item) {
    const isSeries = item.type === 'Series';
    const isAnime = (item.genres || []).some((g) => String(g).toLowerCase() === 'anime') || state.library.category === 'anime';
    const kind = isSeries ? 'Series' : 'Movie';
    const badge = isAnime ? (isSeries ? 'Anime' : 'Anime Movie') : kind;
    const meta = [item.year, formatRuntime(item.runtime_minutes)].filter(Boolean).join(' · ');
    const url = item.image_tag ? getImageUrl(item.id, item.image_tag) : '';
    return html`
        <div class="media-card flex flex-col" data-key="${item.id}">
            <button class="poster-wrapper" data-action="${isSeries ? 'open-series' : 'schedule'}" aria-label="${isSeries ? 'Show episodes of' : 'Schedule'} ${item.name}">
                ${url && !failedImages.has(url)
                    ? html`<img class="poster-img" src="${url}" alt="" loading="lazy" data-fallback="${kind}">`
                    : html`<span class="poster-fallback" aria-hidden="true">${kind}</span>`}
                <span class="media-type-badge">${badge}</span>
            </button>
            <div class="mt-2.5 space-y-1">
                <div class="text-xs font-semibold text-white truncate" title="${item.name}">${item.name}</div>
                <div class="text-[11px] text-slate-400">${meta || ' '}</div>
                <div class="flex gap-1.5 pt-1">
                    ${isSeries
                        ? html`<button class="btn btn-secondary flex-1" data-action="open-series">Episodes</button>`
                        : html`<button class="btn btn-primary flex-1" data-action="schedule">Schedule</button>
                               <button class="btn btn-secondary flex-1" data-action="add">+ Playlist</button>`}
                </div>
            </div>
        </div>`;
}

const libraryActions = {
    'open-series': (button) => openSeriesDrilldown(libraryItem(button)),
    schedule: (button) => openScheduleModal({ ...libraryItem(button), target_type: 'media' }),
    add: (button) => openAddToPlaylistModal(libraryItem(button)),
    retry: () => loadLibraryMedia(),
    settings: () => openSettingsModal('media-tab'),
    'clear-search': () => setSearch(''),
};

function libraryItem(button) {
    return state.library.items.get(button.closest('[data-key]').dataset.key);
}

function setSearch(text) {
    clearTimeout(searchTimer);
    if (elements.searchInput.value.trim() !== text) elements.searchInput.value = text;
    show(elements.clearSearchBtn, Boolean(text));
    if (state.library.query === text && !state.series) return;
    state.library.query = text;
    loadLibraryMedia();
}

let searchTimer = null;
let pickerSearchTimer = null;

// --- Series Drill-down View ---
async function openSeriesDrilldown(series) {
    // A library request still in flight must not cover the series page when it lands.
    state.library.interrupted = latest.library.pending;
    latest.library.cancel();
    state.library.scrollY = window.scrollY;
    state.series = { item: series, episodes: new Map(), seasonId: null };
    show(elements.mediaContainer, false);
    show(elements.loadMoreWrap, false);
    show(elements.seriesView);
    window.scrollTo(0, 0);

    setHtml(elements.seriesHero, html`
        <div class="flex gap-4 items-start">
            ${series.image_tag ? thumb(series, 'thumb-hero') : ''}
            <div class="space-y-1.5 min-w-0">
                <h2 class="text-xl font-bold text-white tracking-tight" tabindex="-1">${series.name}</h2>
                <div class="text-xs text-slate-400">${[series.year, 'TV Series'].filter(Boolean).join(' · ')}</div>
                <p class="text-xs text-slate-300 leading-relaxed max-w-2xl">${series.overview}</p>
            </div>
        </div>`);
    elements.seriesHero.querySelector('h2').focus({ preventScroll: true });
    await loadSeasons();
}

async function loadSeasons() {
    const { item } = state.series;
    const req = latest.seasons.start();
    latest.episodes.cancel();
    setHtml(elements.episodesList, '');
    setHtml(elements.seasonsSlider, loadingBox('Loading seasons...', true));
    try {
        const seasons = await api.getSeasons(item.id, req.signal) || [];
        if (!req.isCurrent()) return;
        if (!seasons.length) {
            setHtml(elements.seasonsSlider, messageBox({ title: 'No seasons found', text: 'The media server lists no seasons for this show.', compact: true }));
            return;
        }
        setHtml(elements.seasonsSlider, seasons.map((season) => html`
            <button class="btn season-btn rounded-full whitespace-nowrap" data-action="season" data-id="${season.id}">${season.name || `Season ${season.season_number ?? 1}`}</button>`));
        loadSeasonEpisodes(seasons[0].id);
    } catch (err) {
        if (!req.isCurrent()) return;
        setHtml(elements.seasonsSlider, messageBox({
            title: 'The seasons did not load', text: err.message, actions: [['retry', 'Try again']], compact: true, alert: true,
        }));
    } finally {
        req.done();
    }
}

async function loadSeasonEpisodes(seasonId) {
    const { series } = state;
    const req = latest.episodes.start();
    series.seasonId = String(seasonId);
    elements.seasonsSlider.querySelectorAll('.season-btn').forEach((btn) => {
        const active = btn.dataset.id === series.seasonId;
        btn.classList.toggle('btn-primary', active);
        btn.classList.toggle('btn-secondary', !active);
        btn.setAttribute('aria-pressed', String(active));
    });
    setHtml(elements.episodesList, loadingBox('Loading episodes...', true));

    try {
        const episodes = await api.getEpisodes(series.item.id, seasonId, req.signal) || [];
        if (!req.isCurrent()) return;
        series.episodes = new Map(episodes.map((ep) => [String(ep.id), episodeItem(series.item, ep)]));
        setHtml(elements.episodesList, episodes.length ? episodes.map((ep) => episodeRow(ep, html`
            <button class="btn btn-primary" data-action="schedule">Schedule</button>
            <button class="btn btn-secondary" data-action="add">+ Playlist</button>`))
            : messageBox({ title: 'No episodes in this season', compact: true }));
    } catch (err) {
        if (!req.isCurrent()) return;
        setHtml(elements.episodesList, messageBox({
            title: 'The episodes did not load', text: err.message, actions: [['retry', 'Try again']], compact: true, alert: true,
        }));
    } finally {
        req.done();
    }
}

function episodeRow(ep, buttons, note = '') {
    const overview = ep.overview && ep.overview.length > 100 ? `${ep.overview.slice(0, 100)}...` : ep.overview;
    return html`
        <div class="row-card stackable" data-key="${ep.id}">
            <div class="w-9 h-9 rounded bg-[#1a1d27] text-indigo-300 font-bold text-xs flex items-center justify-center flex-shrink-0">E${ep.episode_number ?? 1}</div>
            <div class="row-main">
                <div class="row-name">${ep.name}</div>
                <div class="row-sub">${[formatRuntime(ep.runtime_minutes), note, overview].filter(Boolean).join(' · ')}</div>
            </div>
            <div class="row-actions">${buttons}</div>
        </div>`;
}

const seriesActions = {
    season: (button) => loadSeasonEpisodes(button.dataset.id),
    retry: () => (state.series.seasonId ? loadSeasonEpisodes(state.series.seasonId) : loadSeasons()),
    schedule: (button) => openScheduleModal({ ...seriesEpisode(button), target_type: 'media' }),
    add: (button) => openAddToPlaylistModal(seriesEpisode(button)),
};

function seriesEpisode(button) {
    return state.series.episodes.get(button.closest('[data-key]').dataset.key);
}

function backToLibrary() {
    const { interrupted, scrollY } = state.library;
    showLibraryGrid();
    if (interrupted || !elements.mediaContainer.querySelector('.media-grid')) {
        loadLibraryMedia();
        return;
    }
    renderLoadMore();
    window.scrollTo(0, scrollY);
}

// --- Playlists View Management ---
function showPlaylistsOverview() {
    latest.playlistDetail.cancel();
    state.openPlaylistId = null;
    state.currentPlaylist = null;
    show(elements.playlistDetailView, false);
    show(elements.playlistsMainContainer);
}

async function loadPlaylists({ quiet = false } = {}) {
    const req = latest.playlists.start();
    if (!quiet) {
        showPlaylistsOverview();
        if (!elements.playlistsGrid.querySelector('.playlist-card')) setHtml(elements.playlistsGrid, loadingBox('Loading playlists...'));
        show(elements.emptyPlaylistsState, false);
    }
    try {
        const playlists = await api.getPlaylists(req.signal) || [];
        if (!req.isCurrent()) return;
        state.playlists = playlists;
        show(elements.playlistsCountBadge, playlists.length > 0);
        setText(elements.playlistsCountBadge, String(playlists.length));
        show(elements.emptyPlaylistsState, playlists.length === 0);
        setHtml(elements.playlistsGrid, playlists.map(playlistCard));
    } catch (err) {
        if (!req.isCurrent() || quiet) return;
        setHtml(elements.playlistsGrid, html`<div class="col-span-full">${messageBox({
            title: 'The playlists did not load', text: err.message, actions: [['retry', 'Try again']], alert: true,
        })}</div>`);
    } finally {
        req.done();
    }
}

function playlistCard(pl) {
    return html`
        <div class="playlist-card bg-[#11131a] hover:bg-[#161922] border border-white/[0.08] rounded-xl p-4 flex flex-col justify-between transition" data-key="${pl.id}">
            <div class="space-y-1 min-w-0">
                <h3><button class="playlist-card-title text-sm font-semibold text-white text-left break-words" data-action="open">${pl.name}</button></h3>
                <p class="text-xs text-slate-400 line-clamp-2">${pl.description || 'No description.'}</p>
            </div>
            <div class="pt-3 border-t border-white/[0.08] mt-3 flex items-center justify-between text-xs text-slate-400">
                <span class="bg-[#1a1d27] px-2 py-0.5 rounded text-[11px] font-medium text-slate-300">${plural(pl.items_count, 'item')}</span>
                <span>${formatRuntime(pl.total_runtime_minutes) || '0m'}</span>
            </div>
            <div class="playlist-card-actions flex flex-wrap gap-1.5 mt-3">
                <button class="btn btn-primary flex-1" data-action="play">Play</button>
                <button class="btn btn-secondary flex-1" data-action="schedule">Schedule</button>
                <button class="btn btn-secondary flex-1" data-action="open">Edit</button>
                <button class="btn btn-danger" data-action="delete">Delete</button>
            </div>
        </div>`;
}

const playlistGridActions = {
    open: (button) => openPlaylistDetail(cardPlaylist(button).id),
    play: (button) => playPlaylist(cardPlaylist(button), button),
    schedule: (button) => schedulePlaylist(cardPlaylist(button)),
    delete: (button) => deletePlaylist(cardPlaylist(button), button),
    retry: () => loadPlaylists(),
};

function cardPlaylist(button) {
    const { key } = button.closest('[data-key]').dataset;
    return state.playlists.find((p) => p.id === key);
}

/** An empty playlist would only fail later, when nobody is watching. */
function hasItems(pl) {
    if (pl.items_count > 0) return true;
    showToast(`"${pl.name}" is empty. Add movies or episodes to it first.`, 'warning');
    return false;
}

function playPlaylist(pl, button) {
    if (!hasItems(pl)) return undefined;
    return startRun(pl.name, button, () => api.playPlaylistNow(pl.id));
}

function schedulePlaylist(pl) {
    if (!hasItems(pl)) return;
    openScheduleModal({
        id: pl.id, name: pl.name, type: 'Playlist', runtime_minutes: pl.total_runtime_minutes, target_type: 'playlist',
    });
}

async function deletePlaylist(pl, button) {
    const sure = await confirmDialog({
        title: `Delete "${pl.name}"?`, text: 'The movies and episodes stay in your library.', confirmLabel: 'Delete playlist', danger: true,
    });
    if (!sure) return;
    await withBusy(button, 'Deleting...', async () => {
        try {
            await api.deletePlaylist(pl.id);
        } catch (err) {
            if (err.status !== 409) throw err;
            const force = await confirmDialog({
                title: `"${pl.name}" is used by schedules`,
                text: `${err.message.replace(/[.\s]*$/, '.')} Deleting it also removes those schedules, so they will not run.`,
                confirmLabel: 'Delete playlist and schedules',
                cancelLabel: 'Keep it',
                danger: true,
            });
            if (!force) return;
            await api.deletePlaylist(pl.id, true);
            loadTimeline();
        }
        showToast(`Deleted "${pl.name}"`);
        loadPlaylists();
    });
}

async function openPlaylistDetail(playlistId) {
    const req = latest.playlistDetail.start();
    const isReload = state.currentPlaylist?.id === playlistId;
    state.openPlaylistId = playlistId;
    show(elements.playlistsMainContainer, false);
    show(elements.playlistDetailView);
    if (!isReload) {
        state.currentPlaylist = state.playlists.find((p) => p.id === playlistId) || null;
        state.playlistAvailability.clear();
        setHtml(elements.playlistItemsList, '');
        if (state.currentPlaylist) renderPlaylistDetail();
        else setHtml(elements.playlistHero, loadingBox('Loading playlist...', true));
    }
    state.playlistCheck = 'checking';
    renderPlaylistCheck();

    try {
        // Checking every item against the library can take a while, so show the plain list first.
        const plain = await api.getPlaylist(playlistId, { signal: req.signal });
        if (!req.isCurrent()) return;
        applyPlaylist(plain);
        const checked = await api.getPlaylist(playlistId, { check: true, signal: req.signal });
        if (!req.isCurrent()) return;
        state.playlistCheck = 'done';
        applyPlaylist(checked);
    } catch (err) {
        if (!req.isCurrent()) return;
        state.playlistCheck = 'failed';
        renderPlaylistCheck();
        if (!state.currentPlaylist) {
            setHtml(elements.playlistHero, messageBox({ title: 'The playlist did not load', text: err.message, compact: true, alert: true }));
        } else reportError(err);
    } finally {
        req.done();
    }
}

/** Show a playlist returned by the server. Edits do not re-check items, so keep what is known. */
function applyPlaylist(pl) {
    for (const item of pl.items) {
        if (typeof item.available === 'boolean') state.playlistAvailability.set(item.id, item.available);
    }
    const stored = state.playlists.findIndex((p) => p.id === pl.id);
    if (stored >= 0) state.playlists[stored] = pl;
    if (state.openPlaylistId !== pl.id) return;
    state.currentPlaylist = pl;
    renderPlaylistDetail();
}

const missingItems = (pl) => pl.items.filter((item) => state.playlistAvailability.get(item.id) === false);

function renderPlaylistDetail() {
    const pl = state.currentPlaylist;
    setHtml(elements.playlistHero, html`
        <h2 class="text-xl font-bold text-white tracking-tight break-words" tabindex="-1">${pl.name}</h2>
        <p class="text-xs text-slate-400">${pl.description || 'No description.'}</p>
        <div class="flex items-center flex-wrap gap-3 pt-2 text-xs">
            <span class="bg-indigo-500/10 text-indigo-300 border border-indigo-500/20 px-2.5 py-0.5 rounded-full font-medium">${plural(pl.items_count, 'item')}</span>
            <span class="text-slate-400">Total: <strong class="text-white font-medium">${formatRuntime(pl.total_runtime_minutes) || '0m'}</strong></span>
        </div>`);
    renderPlaylistCheck();

    if (pl.items.length) {
        elements.playlistItemsList.querySelector('.state-box')?.remove();
        elements.playlistItemsList.renderedMarkup = null;
        reconcileList(elements.playlistItemsList, pl.items, (item) => playlistItemRow(item, pl.items));
    } else {
        setHtml(elements.playlistItemsList, messageBox({
            title: 'This playlist is empty', text: 'Add movies or episodes to play them one after another.', actions: [['add-media', 'Add Media']], compact: true,
        }));
    }
}

function renderPlaylistCheck() {
    const pl = state.currentPlaylist;
    const missing = pl ? missingItems(pl).length : 0;
    let content = '';
    if (missing) {
        const text = missing === pl.items.length
            ? 'Nothing in this playlist is in the library any more, so it cannot play.'
            : `${missing} of ${plural(pl.items.length, 'item')} ${missing === 1 ? 'is' : 'are'} no longer in the library and will be skipped.`;
        content = html`<div class="note warn flex flex-wrap items-center justify-between gap-2" role="status">
            <span>${text}</span><button class="btn btn-secondary" data-action="remove-missing">Remove ${missing === 1 ? 'it' : `all ${missing}`}</button></div>`;
    } else if (state.playlistCheck === 'checking' && pl?.items.length) {
        content = html`<p class="text-xs text-slate-400 flex items-center gap-2" role="status"><span class="spinner"></span>Checking that every item is still in the library...</p>`;
    } else if (state.playlistCheck === 'failed' && pl) {
        content = html`<p class="text-xs text-slate-400">Could not check whether these items are still in the library.</p>`;
    }
    setHtml(elements.playlistCheckNote, content);
}

function playlistItemRow(item, items) {
    const index = items.indexOf(item);
    const missing = state.playlistAvailability.get(item.id) === false;
    const other = item.media_provider && state.settings.media_provider && item.media_provider !== state.settings.media_provider;
    const media = { id: item.jellyfin_item_id, name: item.name, type: item.item_type, image_tag: item.image_tag };
    return html`
        <div class="row-card stackable ${missing ? 'unavailable' : ''}" data-key="${item.id}">
            <span class="text-xs font-bold text-slate-400 w-5 text-center">${pad2(index + 1)}</span>
            ${thumb(media)}
            <div class="row-main">
                <div class="row-name">${item.name}</div>
                <div class="row-sub">${[item.item_type || 'Media', formatRuntime(item.runtime_minutes), other ? `added from ${providerName(item.media_provider)}` : ''].filter(Boolean).join(' · ')}</div>
                ${missing ? html`<span class="chip-status warn">No longer in library</span>` : ''}
            </div>
            <div class="row-actions">
                <button class="btn btn-secondary" data-action="up" aria-label="Move ${item.name} up" ${index === 0 ? new SafeHtml('aria-disabled="true"') : ''}>Up</button>
                <button class="btn btn-secondary" data-action="down" aria-label="Move ${item.name} down" ${index === items.length - 1 ? new SafeHtml('aria-disabled="true"') : ''}>Down</button>
                <button class="btn btn-danger" data-action="remove" aria-label="Remove ${item.name}">Remove</button>
            </div>
        </div>`;
}

/** Run one playlist edit at a time and show the playlist the server returns. */
async function editPlaylist(change) {
    if (state.playlistEditing || !state.currentPlaylist) return;
    state.playlistEditing = true;
    const { id } = state.currentPlaylist;
    // A detail load in flight predates this edit; its answer must not undo it.
    const wasChecking = latest.playlistDetail.pending;
    latest.playlistDetail.cancel();
    try {
        const updated = await change(state.currentPlaylist);
        if (updated) applyPlaylist(updated);
    } catch (err) {
        reportError(err);
        if (state.currentPlaylist?.id === id) openPlaylistDetail(id);
        return;
    } finally {
        state.playlistEditing = false;
    }
    if (wasChecking && state.currentPlaylist?.id === id) openPlaylistDetail(id);
}

function movePlaylistItem(button, step) {
    const { key } = button.closest('[data-key]').dataset;
    return editPlaylist((pl) => {
        const ids = pl.items.map((item) => item.id);
        const from = ids.indexOf(key);
        const to = from + step;
        if (from < 0 || to < 0 || to >= ids.length) return null;
        [ids[from], ids[to]] = [ids[to], ids[from]];
        return api.reorderPlaylist(pl.id, ids);
    });
}

const playlistDetailActions = {
    up: (button) => movePlaylistItem(button, -1),
    down: (button) => movePlaylistItem(button, 1),
    remove: (button) => editPlaylist((pl) => api.removeItemFromPlaylist(pl.id, button.closest('[data-key]').dataset.key)),
    'add-media': () => openBrowseAddItemsModal(),
    'remove-missing': (button) => removeMissingItems(button),
};

async function removeMissingItems(button) {
    const missing = missingItems(state.currentPlaylist);
    const sure = await confirmDialog({
        title: `Remove ${plural(missing.length, 'item')}?`,
        text: 'They are no longer in the library, so they cannot play.',
        confirmLabel: 'Remove',
        danger: true,
    });
    if (!sure) return;
    await withBusy(button, 'Removing...', () => editPlaylist(async (pl) => {
        let updated = null;
        for (const item of missing) updated = await api.removeItemFromPlaylist(pl.id, item.id);
        showToast(`Removed ${plural(missing.length, 'item')}`);
        return updated;
    }));
}

// --- Create / Edit Playlist Dialog ---
function openPlaylistForm(pl = null) {
    state.editingPlaylistId = pl ? pl.id : null;
    setText(elements.playlistFormModalTitle, pl ? 'Edit Playlist' : 'New Playlist');
    elements.playlistNameInput.value = pl ? pl.name : '';
    elements.playlistDescInput.value = pl ? pl.description || '' : '';
    openModal(elements.playlistFormModal, { focus: elements.playlistNameInput });
}

function savePlaylistForm() {
    const name = elements.playlistNameInput.value.trim();
    const description = elements.playlistDescInput.value.trim();
    if (!name) {
        showToast('Enter a playlist title', 'warning');
        elements.playlistNameInput.focus();
        return undefined;
    }
    return withBusy(elements.savePlaylistFormBtn, 'Saving...', async () => {
        const id = state.editingPlaylistId;
        const saved = id ? await api.updatePlaylist(id, { name, description }) : await api.createPlaylist({ name, description });
        closeModal(elements.playlistFormModal);
        showToast(id ? 'Playlist updated' : `Created "${name}"`);
        if (id) {
            applyPlaylist(saved);
        } else {
            state.playlists.unshift(saved);
            openPlaylistDetail(saved.id);
            loadPlaylists({ quiet: true });
        }
    });
}

// --- Browse & Add Items to Playlist Dialog ---
function openBrowseAddItemsModal() {
    const pl = state.currentPlaylist;
    if (!pl) return;
    state.picker = { playlistId: pl.id, query: '', items: new Map(), offset: 0, total: 0, series: null };
    setText(elements.browseAddItemsModalTitle, `Add Media to "${pl.name}"`);
    elements.playlistSearchInput.value = '';
    // Focusing the search box on a phone would cover the list with the keyboard.
    const hasKeyboard = !window.matchMedia('(pointer: coarse)').matches;
    openModal(elements.browseAddItemsModal, {
        focus: hasKeyboard ? elements.playlistSearchInput : undefined,
        onClose: () => {
            clearTimeout(pickerSearchTimer);
            latest.picker.cancel();
        },
    });
    loadPlaylistPickerResults('');
}

async function loadPlaylistPickerResults(query = state.picker.query, { append = false } = {}) {
    const { picker } = state;
    const req = latest.picker.start();
    picker.series = null;
    picker.query = query;
    if (!append) {
        picker.offset = 0;
        picker.items = new Map();
        setHtml(elements.playlistPickerContainer, loadingBox('Searching the library...', true));
    }
    try {
        const { items, total } = await api.fetchMedia({ query, offset: picker.offset, signal: req.signal });
        if (!req.isCurrent()) return;
        items.forEach((item) => picker.items.set(String(item.id), item));
        picker.offset += items.length;
        picker.total = items.length ? total : picker.offset;
        renderPicker();
    } catch (err) {
        if (!req.isCurrent()) return;
        if (append) {
            reportError(err);
            renderPicker();
            return;
        }
        setHtml(elements.playlistPickerContainer, messageBox({
            title: 'The search did not work', text: err.message, actions: [['retry', 'Try again']], compact: true, alert: true,
        }));
    } finally {
        req.done();
    }
}

function renderPicker() {
    const { picker } = state;
    if (picker.series) {
        renderPickerSeries();
        return;
    }
    if (!picker.items.size) {
        setHtml(elements.playlistPickerContainer, messageBox({
            title: picker.query ? `Nothing found for "${picker.query}"` : 'The library is empty', text: picker.query ? 'Check the spelling.' : '', compact: true,
        }));
        return;
    }
    const rows = [...picker.items.values()].map((item) => {
        const isSeries = item.type === 'Series';
        const meta = [isSeries ? 'Series' : item.type, item.year, formatRuntime(item.runtime_minutes)].filter(Boolean).join(' · ');
        return html`
            <div class="row-card" data-key="${item.id}">
                ${thumb(item)}
                <div class="row-main"><div class="row-name">${item.name}</div><div class="row-sub">${meta}</div></div>
                <div class="row-actions">${isSeries
                    ? html`<button class="btn btn-secondary" data-action="open-series" aria-label="Show episodes of ${item.name}">Episodes</button>`
                    : pickerAddButton(item)}</div>
            </div>`;
    });
    setHtml(elements.playlistPickerContainer, html`
        ${rows}
        ${picker.offset < picker.total ? html`<button class="btn btn-secondary w-full" data-action="more">Load more (${picker.offset} of ${picker.total})</button>` : ''}`);
}

function inPickerPlaylist(id) {
    const pl = state.currentPlaylist;
    return Boolean(pl) && pl.id === state.picker.playlistId && pl.items.some((item) => item.jellyfin_item_id === String(id));
}

function pickerAddButton(item) {
    return inPickerPlaylist(item.id)
        ? html`<button class="btn btn-done" data-action="add" aria-label="${item.name} is in the playlist. Add it again.">Added</button>`
        : html`<button class="btn btn-primary" data-action="add" aria-label="Add ${item.name}">+ Add</button>`;
}

async function openPickerSeries(item) {
    const { picker } = state;
    const req = latest.picker.start();
    picker.series = { item, seasons: [], seasonId: null, episodes: null, error: '' };
    renderPickerSeries();
    elements.playlistPickerContainer.scrollTop = 0;
    try {
        const seasons = await api.getSeasons(item.id, req.signal) || [];
        if (!req.isCurrent()) return;
        picker.series.seasons = seasons;
        if (seasons.length) {
            loadPickerSeason(seasons[0].id);
            return;
        }
        picker.series.episodes = [];
    } catch (err) {
        if (!req.isCurrent()) return;
        picker.series.error = err.message;
    } finally {
        req.done();
    }
    renderPickerSeries();
}

async function loadPickerSeason(seasonId) {
    const { series } = state.picker;
    const req = latest.picker.start();
    Object.assign(series, { seasonId: String(seasonId), episodes: null, error: '' });
    renderPickerSeries();
    try {
        const episodes = await api.getEpisodes(series.item.id, seasonId, req.signal) || [];
        if (!req.isCurrent()) return;
        series.episodes = episodes;
    } catch (err) {
        if (!req.isCurrent()) return;
        series.error = err.message;
    } finally {
        req.done();
    }
    renderPickerSeries();
}

function renderPickerSeries() {
    const { series } = state.picker;
    const { episodes } = series;
    let body;
    if (series.error) {
        body = messageBox({ title: 'The episodes did not load', text: series.error, actions: [['retry-series', 'Try again']], compact: true, alert: true });
    } else if (!episodes) {
        body = loadingBox('Loading episodes...', true);
    } else if (!episodes.length) {
        body = messageBox({ title: 'No episodes found', compact: true });
    } else {
        body = html`
            <button class="btn btn-primary w-full" data-action="add-season">Add whole season (${plural(episodes.length, 'episode')})</button>
            ${episodes.map((ep) => episodeRow(ep, pickerAddButton(episodeItem(series.item, ep))))}`;
    }
    setHtml(elements.playlistPickerContainer, html`
        <button class="btn btn-secondary" data-action="back">← Back to results</button>
        <div class="space-y-1.5 py-1" data-key="picker-series">
            <h4 class="text-sm font-semibold text-white">${series.item.name}</h4>
            <p class="text-xs text-slate-400">Pick episodes to add. A whole series cannot be added as one item.</p>
            <div class="flex flex-wrap gap-1.5">${series.seasons.map((season) => html`
                <button class="btn ${String(season.id) === series.seasonId ? 'btn-primary' : 'btn-secondary'}" data-action="season" data-id="${season.id}"
                    aria-pressed="${String(String(season.id) === series.seasonId)}">${season.name || `Season ${season.season_number ?? 1}`}</button>`)}</div>
        </div>
        ${body}`);
}

const pickerActions = {
    more: (button) => withBusy(button, 'Loading...', () => loadPlaylistPickerResults(state.picker.query, { append: true })),
    retry: () => loadPlaylistPickerResults(),
    back: () => {
        latest.picker.cancel();
        state.picker.series = null;
        if (state.picker.items.size) renderPicker();
        else loadPlaylistPickerResults();
    },
    'open-series': (button) => openPickerSeries(state.picker.items.get(button.closest('[data-key]').dataset.key)),
    season: (button) => loadPickerSeason(button.dataset.id),
    'retry-series': () => {
        const { series } = state.picker;
        return series.seasonId ? loadPickerSeason(series.seasonId) : openPickerSeries(series.item);
    },
    add: (button) => {
        const { key } = button.closest('[data-key]').dataset;
        const { series, items } = state.picker;
        const item = series ? episodeItem(series.item, series.episodes.find((ep) => String(ep.id) === key)) : items.get(key);
        return withBusy(button, 'Adding...', () => addToPickerPlaylist([item]));
    },
    'add-season': (button) => {
        const { series } = state.picker;
        const all = series.episodes.map((ep) => episodeItem(series.item, ep));
        const fresh = all.filter((item) => !inPickerPlaylist(item.id));
        if (!fresh.length) {
            showToast('Every episode of this season is already in the playlist', 'info');
            return undefined;
        }
        return withBusy(button, 'Adding...', (setLabel) => addToPickerPlaylist(fresh, all.length - fresh.length, setLabel));
    },
};

/** Add items in order. On failure, say how far it got. */
async function addToPickerPlaylist(items, alreadyThere = 0, onProgress = null) {
    const { picker } = state;
    let added = 0;
    try {
        for (const item of items) {
            onProgress?.(`Adding ${added + 1} of ${items.length}...`);
            const updated = await api.addItemToPlaylist(picker.playlistId, playlistItemPayload(item));
            state.playlistAvailability.set(updated.items.at(-1)?.id, true); // picked from the library just now
            applyPlaylist(updated);
            added += 1;
            markPickerRowsAdded();
        }
        // A single item needs no message: its button now says "Added".
        if (onProgress) showToast(`Added ${plural(added, 'episode')}.${alreadyThere ? ` ${alreadyThere} already in the playlist.` : ''}`);
    } catch (err) {
        reportError(items.length === 1 ? err : new Error(`Added ${added} of ${items.length} episodes, then stopped: ${err.message}`));
    }
}

/** Flip the buttons in place: rebuilding the list would lose the scroll position and focus. */
function markPickerRowsAdded() {
    elements.playlistPickerContainer.querySelectorAll('[data-action="add"].btn-primary').forEach((button) => {
        if (!inPickerPlaylist(button.closest('[data-key]').dataset.key)) return;
        button.className = 'btn btn-done';
        button.textContent = 'Added';
        button.setAttribute('aria-label', 'Added. Press to add it again.');
    });
    elements.playlistPickerContainer.renderedMarkup = null;
}

// --- Add To Playlist Dialog (from library cards) ---
function mediaSummary(item, typeLabel) {
    return html`${thumb(item)}
        <div class="min-w-0">
            <h4 class="text-sm font-semibold text-white break-words">${item.name}</h4>
            <p class="text-xs text-slate-400">${[typeLabel || item.type || 'Media', formatRuntime(item.runtime_minutes)].filter(Boolean).join(' · ')}</p>
        </div>`;
}

async function openAddToPlaylistModal(item) {
    state.targetForPlaylist = item;
    setHtml(elements.addToPlaylistMediaCard, mediaSummary(item));
    elements.newPlaylistInlineName.value = '';
    const select = elements.targetPlaylistSelect;
    const fill = (options, disabled) => {
        select.replaceChildren(...options.map(([label, value]) => new Option(label, value)));
        select.disabled = disabled;
    };
    fill([['Loading playlists...', '']], true);
    openModal(elements.addToPlaylistModal, { onClose: () => latest.playlistOptions.cancel() });

    const req = latest.playlistOptions.start();
    try {
        const playlists = await api.getPlaylists(req.signal) || [];
        if (!req.isCurrent()) return;
        if (playlists.length) fill(playlists.map((p) => [`${p.name} (${plural(p.items_count, 'item')})`, p.id]), false);
        else fill([['No playlists yet. Name a new one below.', '']], true);
    } catch (err) {
        if (!req.isCurrent()) return;
        fill([['The playlists did not load', '']], true);
        reportError(err);
    } finally {
        req.done();
    }
}

function confirmAddToPlaylist() {
    const item = state.targetForPlaylist;
    const newName = elements.newPlaylistInlineName.value.trim();
    const select = elements.targetPlaylistSelect;
    if (!newName && !select.value) {
        showToast('Choose a playlist, or name a new one', 'warning');
        return undefined;
    }
    return withBusy(elements.confirmAddToPlaylistBtn, 'Adding...', async () => {
        if (newName) {
            const created = await api.createPlaylist({ name: newName });
            // If adding the item fails below, a retry must use this playlist, not create another.
            selectValue(select, created.id, created.name);
            select.disabled = false;
            elements.newPlaylistInlineName.value = '';
        }
        await api.addItemToPlaylist(select.value, playlistItemPayload(item));
        if (state.targetForPlaylist === item) closeModal(elements.addToPlaylistModal);
        showToast(`Added "${item.name}"`);
        loadPlaylists({ quiet: true });
    });
}

// --- Schedule Dialog ---
function openScheduleModal(target) {
    state.editingJob = null;
    const start = serverNow() + 5 * 60000;
    fillScheduleModal(target, {
        schedule_type: 'once', time_of_day: formatClock(start, appTz()), days_of_week: '', auto_turn_off: true,
    }, start);
}

function openEditScheduleModal(job) {
    state.editingJob = job;
    const tz = appTz();
    const now = serverNow();
    let start = pickTime(job.scheduled_timestamp, job.scheduled_time, tz) || now + 5 * 60000;
    if (start <= now) {
        // The original time has passed: offer the same time of day, next time it comes round.
        [start] = nextOccurrences({ schedule_type: 'daily', time_of_day: formatClock(start, tz) }, now, tz);
    }
    fillScheduleModal({
        id: job.jellyfin_item_id, name: job.name, type: job.item_type, image_tag: job.image_tag,
        runtime_minutes: job.runtime_minutes, target_type: job.target_type,
    }, job, start);
}

function fillScheduleModal(target, job, startMs) {
    const editing = Boolean(state.editingJob);
    const tz = appTz();
    state.selectedMedia = target;
    state.scheduleSession += 1;

    setText(elements.scheduleModalTitle, editing ? 'Edit Schedule' : 'Schedule Playback');
    setText(elements.confirmScheduleBtn, editing ? 'Save Changes' : 'Schedule');
    show(elements.instantPlayBtn, !editing);
    setHtml(elements.modalMediaCard, mediaSummary(target, target.target_type === 'playlist' ? 'Playlist' : ''));
    showScheduleError('');

    const days = parseDays(job.days_of_week);
    // "Weekly" has room for one day; anything else needs the day buttons.
    const frequency = job.schedule_type === 'weekly' && days.length !== 1 ? 'custom_days' : (job.schedule_type || 'once');
    elements.scheduleDatetime.value = toWallInput(startMs, tz);
    elements.scheduleTimeOfDay.value = String(job.time_of_day || '20:00').slice(0, 5).padStart(5, '0');
    elements.scheduleWeeklyDay.value = days[0] || 'fri';
    const checked = days.length ? days : ['fri', 'sat'];
    elements.customDaysGroup.querySelectorAll('input').forEach((input) => { input.checked = checked.includes(input.value); });
    elements.autoTurnOffToggle.checked = job.auto_turn_off !== false;

    const hasTracks = Boolean(job.audio_language) || typeof job.subtitle_enabled === 'boolean';
    elements.toggleTrackPrefs.checked = hasTracks;
    elements.subtitleEnableToggle.checked = Boolean(job.subtitle_enabled);
    selectValue(elements.audioLanguageSelect, job.audio_language || '');
    selectValue(elements.subtitleLanguageSelect, job.subtitle_language || '');
    show(elements.trackPrefsContainer, hasTracks);
    show(elements.subtitleLanguageGroup, Boolean(job.subtitle_enabled));

    setRecurrenceFrequency(frequency);
    openModal(elements.scheduleModal);
}

function setRecurrenceFrequency(frequency) {
    state.frequency = frequency;
    elements.recurrenceToggleGroup.querySelectorAll('.toggle-btn').forEach((btn) => {
        const active = btn.dataset.freq === frequency;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', String(active));
    });
    show(elements.timingOnceSection, frequency === 'once');
    show(elements.timingRecurringSection, frequency !== 'once');
    show(elements.weeklyDayGroup, frequency === 'weekly');
    show(elements.customDaysGroup, frequency === 'custom_days');
    updateSchedulePreview();
}

function readScheduleForm() {
    return {
        target: state.selectedMedia,
        frequency: state.frequency,
        datetime: elements.scheduleDatetime.value,
        timeOfDay: elements.scheduleTimeOfDay.value,
        weeklyDay: elements.scheduleWeeklyDay.value,
        customDays: [...elements.customDaysGroup.querySelectorAll('input')].filter((input) => input.checked).map((input) => input.value),
        autoTurnOff: elements.autoTurnOffToggle.checked,
        tracks: {
            enabled: elements.toggleTrackPrefs.checked,
            audio: elements.audioLanguageSelect.value,
            subtitles: elements.subtitleEnableToggle.checked,
            subtitleLanguage: elements.subtitleLanguageSelect.value,
        },
    };
}

/** Say when the job would run, and in whose clock, while the form is being filled in. */
function updateSchedulePreview() {
    const form = readScheduleForm();
    const tz = appTz();
    const now = serverNow();
    const ms = form.frequency === 'once'
        ? parseWallTime(form.datetime, tz)
        : nextOccurrences({
            schedule_type: form.frequency,
            time_of_day: form.timeOfDay,
            days_of_week: form.frequency === 'weekly' ? form.weeklyDay : form.customDays.join(','),
        }, now, tz)[0];
    let text = '';
    if (ms) {
        if (ms <= now) text = 'This time has passed. Choose a later one.';
        else text = `${form.frequency === 'once' ? 'Plays' : 'First run'}: ${describeNextRun(ms, now, tz)}`;
    }
    setText(elements.schedulePreview, text);

    const differs = zonesDiffer(ms || now);
    show(elements.scheduleTzNote, differs);
    if (differs) {
        const here = ms ? ` ${formatClock(ms, tz)} there is ${formatWhenInline(ms, now, BROWSER_TZ)} on this device.` : '';
        setText(elements.scheduleTzNote, `Times are in ${tz}, the scheduler's timezone, where it is now ${formatClock(now, tz)}.${here}`);
    }
}

function handlePresetClick(btn) {
    const tz = appTz();
    const now = serverNow();
    let ms;
    if (btn.dataset.offset) {
        // The field holds whole minutes; rounding to the nearest keeps "+1m" safely ahead of now.
        ms = Math.round((now + Number(btn.dataset.offset) * 60000) / 60000) * 60000;
    } else {
        [ms] = nextOccurrences({ schedule_type: 'daily', time_of_day: btn.dataset.time }, now, tz);
    }
    elements.scheduleDatetime.value = toWallInput(ms, tz);
    showScheduleError('');
    updateSchedulePreview();
}

function showScheduleError(message) {
    setText(elements.scheduleError, message);
    show(elements.scheduleError, Boolean(message));
}

function handleConfirmSchedule() {
    const { editingJob, scheduleSession } = state;
    const { payload, error } = buildSchedulePayload(readScheduleForm(), { nowMs: serverNow(), tz: appTz(), editing: Boolean(editingJob) });
    showScheduleError(error || '');
    if (error) return undefined;

    return withBusy(elements.confirmScheduleBtn, 'Saving...', async () => {
        let job;
        try {
            job = editingJob ? await api.updateSchedule(editingJob.id, payload) : await api.createSchedule(payload);
        } catch (err) {
            if (state.scheduleSession !== scheduleSession) throw err;
            showScheduleError(err.message);
            return;
        }
        // The dialog may have been closed, or reopened for something else, while this was saving.
        if (state.scheduleSession === scheduleSession) closeModal(elements.scheduleModal);
        if (job?.status === 'failed') showToast(job.error_message || 'The schedule was saved but could not be set up', 'error');
        else showToast(editingJob ? 'Schedule saved' : `Scheduled "${payload.name}"`);
        if (job?.id) putJob(job);
        switchView('timeline');
    });
}

function handleInstantPlay() {
    const target = state.selectedMedia;
    const form = readScheduleForm();
    const { scheduleSession } = state;
    const options = { auto_turn_off: form.autoTurnOff, ...trackPrefsPayload(form.tracks) };
    return startRun(target.name, elements.instantPlayBtn, async () => {
        const result = target.target_type === 'playlist'
            ? await api.playPlaylistNow(target.id, options)
            : await api.playNow({
                item_ids: [target.id],
                name: target.name,
                target_type: 'media',
                item_type: target.type || 'Movie',
                image_tag: target.image_tag || null,
                ...options,
            });
        if (state.scheduleSession === scheduleSession) closeModal(elements.scheduleModal);
        return result;
    });
}

// --- Starting and following a run ---
/** Start playback, then follow it in the Schedule view. The server answers before the TV is awake. */
async function startRun(name, button, start) {
    const playing = state.jobs.find((j) => j.status === 'running');
    if (playing) {
        const sure = await confirmDialog({
            title: 'Replace what is playing?',
            text: `"${playing.name}" is running now. Starting "${name}" stops it.`,
            confirmLabel: 'Stop it and play',
        });
        if (!sure) return;
    }
    await withBusy(button, 'Starting...', () => followRun(name, start));
}

async function followRun(name, start) {
    const since = serverNow();
    dismissFailedRun();
    const result = await start();
    const id = result?.job_id || result?.id;
    if (id) state.watchedRuns.set(id, { name, since, seenRunning: result.status === 'running' });
    showToast(`Starting "${name}" on the TV...`, 'info');
    switchView('timeline');
    window.scrollTo(0, 0);
    return result;
}

function checkWatchedRuns() {
    for (const [id, watch] of state.watchedRuns) {
        const job = jobById(id);
        const outcome = job ? watchOutcome(job, watch) : 'waiting';
        if (outcome === 'running') {
            watch.seenRunning = true;
        } else if (outcome === 'waiting') {
            if (serverNow() - watch.since > 60000) state.watchedRuns.delete(id);
        } else {
            state.watchedRuns.delete(id);
            if (outcome === 'failed') showFailedRun(job);
        }
    }
}

function showFailedRun(job) {
    const reason = job.last_run_error || job.error_message || 'The server gave no reason. See History below.';
    state.failedRun = { id: job.id, name: job.name };
    setText(elements.runAlertTitle, `"${job.name}" did not play`);
    setText(elements.runAlertText, reason);
    show(elements.runAlert);
    if (state.activeView === 'timeline') window.scrollTo(0, 0);
    else showToast(`"${job.name}" did not play: ${reason}`, 'error');
}

function dismissFailedRun() {
    state.failedRun = null;
    show(elements.runAlert, false);
}

// --- Schedule View ---
async function loadTimeline() {
    const req = latest.schedule.start();
    clearTimeout(timers.schedule);
    try {
        const jobs = await api.getSchedules(req.signal);
        if (!req.isCurrent()) return;
        state.pollFailures = 0;
        applyJobs(jobs || []);
        renderTimelineState('');
    } catch (err) {
        if (!req.isCurrent() || err.aborted) return;
        state.pollFailures += 1;
        renderTimelineState(err.message);
    } finally {
        if (req.isCurrent()) {
            req.done();
            queueSchedulePoll();
        }
    }
}

/** Nothing loaded yet: loading or an error with a retry. Otherwise only a note that the list is old. */
function renderTimelineState(error) {
    let content = '';
    if (error && !state.jobsLoaded) {
        content = messageBox({ title: 'The schedule did not load', text: error, actions: [['retry', 'Try again']], alert: true });
    } else if (error && state.connected) {
        content = html`<div class="note bad" role="alert">The schedule could not be refreshed, so this may be out of date. ${error}</div>`;
    } else if (!state.jobsLoaded) {
        content = loadingBox('Loading schedule...');
    } else if (!state.jobs.length) {
        content = messageBox({
            title: 'Nothing scheduled',
            text: 'Choose a movie, episode or playlist, then pick when it should play.',
            actions: [['browse', 'Browse Library']],
        });
    }
    setHtml(elements.timelineState, content);
}

function applyJobs(jobs) {
    const now = serverNow();
    state.jobs = jobs;
    const signature = jobs.map((j) => `${j.id}:${j.status}:${j.last_run_timestamp || ''}`).join('|');
    const changed = signature !== state.jobsSignature;
    const first = !state.jobsLoaded;
    state.jobsSignature = signature;
    state.jobsLoaded = true;

    const positions = new Map();
    for (const job of jobs) {
        const track = job.status === 'running' ? mergePosition(state.positions.get(job.id), job, now) : null;
        if (track) positions.set(job.id, track);
    }
    state.positions = positions;

    checkWatchedRuns();
    renderScheduleBadge();
    announceRunning();
    renderTimeline();
    if (changed && state.activeView === 'timeline') loadHistory();
    else if (changed) state.history.loaded = false;
    if (changed && !first) queueTvPoll(1000);
}

/** Show one changed job at once; the next poll confirms it. */
function putJob(job) {
    latest.schedule.cancel();
    const known = jobById(job.id);
    applyJobs(known ? state.jobs.map((j) => (j === known ? job : j)) : [...state.jobs, job]);
}

function renderScheduleBadge() {
    const now = serverNow();
    const running = state.jobs.some((j) => j.status === 'running');
    const upcoming = state.jobs.filter((j) => j.status === 'pending' && j.enabled !== false).length;
    const problem = !running && state.jobs.some((job) => {
        const run = lastRun(job, now, appTz());
        return run && isProblem(run.status) && run.ms && now - run.ms < 86400000;
    });
    const badge = elements.pendingCountBadge;
    badge.className = `nav-badge ${running ? 'live' : problem ? 'problem' : ''}`;
    show(badge, running || problem || upcoming > 0);
    setText(badge, running ? 'On' : problem ? '!' : String(upcoming));
    badge.title = running ? 'Playing now' : problem ? 'A job failed in the last 24 hours' : `${upcoming} upcoming`;
    badge.setAttribute('aria-label', badge.title);
}

/** Screen readers hear a line only when the stage changes, not on every poll. */
function announceRunning() {
    const job = state.jobs.find((j) => j.status === 'running');
    setText(elements.runStatusLive, job ? `${job.name}: ${describeStage(job).label}` : '');
}

function renderTimeline() {
    const now = serverNow();
    const tz = appTz();
    const groups = groupJobs(state.jobs, tz);

    show(elements.nowPlayingSection, groups.running.length > 0);
    reconcileList(elements.nowPlayingList, groups.running, runningCard);

    show(elements.upcomingSection, groups.upcoming.length > 0);
    reconcileList(elements.upcomingList, groups.upcoming, (job) => upcomingCard(job, now, tz));

    show(elements.finishedSection, groups.finished.length > 0);
    const visible = state.showAllFinished ? groups.finished : groups.finished.slice(0, FINISHED_PREVIEW);
    reconcileList(elements.finishedList, visible, (job) => finishedCard(job, now, tz));
    show(elements.finishedMoreBtn, groups.finished.length > FINISHED_PREVIEW);
    setText(elements.finishedMoreBtn, state.showAllFinished ? 'Show fewer' : `Show all ${groups.finished.length}`);

    show(elements.timelineTzNote, zonesDiffer(now));
    setText(elements.timelineTzNote, `Times are in ${tz}, where it is now ${formatClock(now, tz)}.`);
    renderTvRunWarning();
    updateLiveValues();
}

function renderTvRunWarning() {
    const willRun = state.jobs.some((j) => j.status === 'pending' && j.enabled !== false);
    // The banner at the top already says it, with a button that fixes it.
    const covered = describeTvMove(state.tvStatus, state.tvMove);
    const warning = willRun && state.connected && !covered ? tvRunWarning(state.tvStatus) : '';
    setText(elements.upcomingTvNote, warning);
    show(elements.upcomingTvNote, Boolean(warning));
}

const jobMedia = (job) => ({ id: job.jellyfin_item_id, name: job.name, type: job.item_type, image_tag: job.image_tag, target_type: job.target_type });

function jobButton(job, action, label, style = 'secondary', extra = '') {
    const busy = state.busyJobs.has(job.id) ? new SafeHtml('aria-disabled="true"') : '';
    return html`<button class="btn btn-${style}" data-action="${action}" ${busy} ${extra}>${label}</button>`;
}

// Values that change every second are left out of the markup and filled in by updateLiveValues(),
// so a card is only rebuilt when something about the job really changed.
function runningCard(job) {
    const stage = describeStage(job);
    const track = state.positions.get(job.id);
    const title = job.now_playing && job.now_playing !== job.name ? job.now_playing : '';
    const message = job.stage_message && job.stage_message !== stage.label ? job.stage_message : '';
    return html`
        <article class="job-card running" data-key="${job.id}">
            <div class="job-main">
                ${thumb(jobMedia(job))}
                <div class="job-body">
                    <div class="job-title-row">
                        <h4 class="job-name">${job.name}</h4>
                        <span class="chip-status ${stage.tone}"><span class="live-dot"></span>${stage.chip}</span>
                    </div>
                    ${title ? html`<div class="job-meta">${title}</div>` : ''}
                    ${stage.starting ? html`
                        <div class="stage-line"><span class="spinner"></span>Step ${stage.step + 1} of ${START_STEPS.length}: ${stage.label}</div>
                        <div class="steps" aria-hidden="true">${START_STEPS.map((name, i) => html`
                            <div class="step ${i < stage.step ? 'done' : i === stage.step ? 'current' : ''}">${name}</div>`)}</div>` : ''}
                    ${job.attempts > 1 ? html`<div class="job-meta">Attempt ${job.attempts} of ${Math.max(MAX_ATTEMPTS, job.attempts)}</div>` : ''}
                    ${message ? html`<div class="job-meta">${message}</div>` : ''}
                    ${!stage.starting && track ? html`
                        <div class="progress ${job.stage === 'paused' ? 'paused' : ''}" role="progressbar" aria-label="Playback position"
                            aria-valuemin="0" aria-valuemax="100" data-live="bar"><div class="progress-fill"></div></div>
                        <div class="progress-times"><span data-live="position"></span><span data-live="remaining"></span></div>` : ''}
                    <div class="countdown" data-live="autooff"></div>
                    ${job.warning ? html`<div class="note warn">${job.warning}</div>` : ''}
                </div>
            </div>
            <div class="job-actions">
                ${jobButton(job, 'stop', 'Stop')}
                ${jobButton(job, 'stop-off', 'Stop & turn off TV', 'danger')}
            </div>
        </article>`;
}

function upcomingCard(job, now, tz) {
    const recurring = isRecurring(job);
    const on = job.enabled !== false;
    const run = lastRun(job, now, tz);
    const tracks = describeTracks(job);
    const details = [
        describeRecurrence(job),
        job.target_type === 'playlist' ? 'Playlist' : job.item_type,
        formatRuntime(job.runtime_minutes),
        job.auto_turn_off ? 'TV turns off after' : 'TV stays on after',
        tracks,
    ].filter(Boolean).join(' · ');
    return html`
        <article class="job-card ${on ? '' : 'off'}" data-key="${job.id}">
            <div class="job-main">
                ${thumb(jobMedia(job))}
                <div class="job-body">
                    <h4 class="job-name">${job.name}</h4>
                    <div class="job-when" data-live="next"></div>
                    <div class="job-meta">${details}</div>
                    ${run && !run.error ? html`<div class="job-meta">Last run: ${run.label.toLowerCase()}${run.when ? ` ${run.whenInline}` : ''}</div>` : ''}
                    ${run && run.error ? html`<div class="note bad"><strong>Last run ${run.label.toLowerCase()}${run.when ? ` ${run.whenInline}` : ''}:</strong> ${run.error}</div>` : ''}
                    ${job.warning ? html`<div class="note warn">${job.warning}</div>` : ''}
                </div>
            </div>
            <div class="job-actions">
                ${jobButton(job, 'toggle', html`<span class="switch-track"></span>${on ? 'On' : 'Off'}`, 'link switch',
                    html`role="switch" aria-checked="${String(on)}" aria-label="Run ${job.name}"`)}
                ${recurring && on ? jobButton(job, 'skip', job.skip_next ? 'Undo skip' : 'Skip next') : ''}
                ${jobButton(job, 'run', 'Run now')}
                ${jobButton(job, 'edit', 'Edit')}
                ${jobButton(job, 'delete', 'Delete', 'danger')}
            </div>
        </article>`;
}

function finishedCard(job, now, tz) {
    const run = lastRun(job, now, tz);
    const problem = isProblem(run.status);
    return html`
        <article class="job-card" data-key="${job.id}">
            <div class="job-main">
                ${thumb(jobMedia(job))}
                <div class="job-body">
                    <div class="job-title-row">
                        <h4 class="job-name">${job.name}</h4>
                        <span class="chip-status ${run.tone}">${run.label}</span>
                    </div>
                    <div class="job-meta">${[run.when, job.target_type === 'playlist' ? 'Playlist' : job.item_type].filter(Boolean).join(' · ')}</div>
                    ${run.error ? html`<div class="note bad">${run.error}</div>` : ''}
                    ${job.warning ? html`<div class="note warn">${job.warning}</div>` : ''}
                </div>
            </div>
            <div class="job-actions">
                ${problem ? jobButton(job, 'run', 'Retry', 'primary') : jobButton(job, 'run', 'Play again')}
                ${jobButton(job, 'edit', 'Reschedule')}
                ${jobButton(job, 'delete', 'Delete', 'danger')}
            </div>
        </article>`;
}

/** Countdowns, positions and "in 3h 20m", refreshed every second without rebuilding cards. */
function updateLiveValues() {
    const now = serverNow();
    const tz = appTz();
    elements.timelineView.querySelectorAll('[data-live]').forEach((el) => {
        const job = jobById(el.closest('[data-key]').dataset.key);
        if (!job) return;
        const track = state.positions.get(job.id);
        const position = track ? positionAt(track, now) : 0;
        switch (el.dataset.live) {
            case 'next': {
                const { text, tone } = describeUpcoming(job, now, tz);
                setText(el, text);
                el.className = `job-when ${tone}`;
                break;
            }
            case 'autooff':
                setText(el, describeAutoOff(job, now, state.settings.pause_limit_minutes));
                break;
            case 'bar': {
                const percent = track?.duration ? Math.min(100, (position / track.duration) * 100) : 0;
                el.firstElementChild.style.width = `${percent.toFixed(2)}%`;
                el.setAttribute('aria-valuenow', String(Math.round(percent)));
                break;
            }
            case 'position':
                setText(el, track ? formatPosition(position) : '');
                break;
            case 'remaining':
                setText(el, track?.duration ? `${formatPosition(track.duration - position)} left of ${formatPosition(track.duration)}` : '');
                break;
            default:
        }
    });
}

/** Run one request for a job at a time; its buttons stay busy until the list has been refreshed. */
async function jobRequest(job, fn) {
    if (state.busyJobs.has(job.id)) return undefined;
    state.busyJobs.add(job.id);
    renderTimeline();
    try {
        const result = await fn();
        state.busyJobs.delete(job.id);
        if (result?.id === job.id) putJob(result);
        return result;
    } catch (err) {
        reportError(err);
        return undefined;
    } finally {
        state.busyJobs.delete(job.id);
        loadTimeline();
    }
}

const jobActions = {
    async stop(job, sleepTv = false) {
        const stopped = await jobRequest(job, () => api.stopJob(job.id, sleepTv));
        if (!stopped) return;
        if (stopped.warning) showToast(stopped.warning, 'warning');
        else showToast(sleepTv ? 'Stopped. The TV is turning off.' : `Stopped "${job.name}"`);
    },
    'stop-off': (job) => jobActions.stop(job, true),
    toggle: (job) => jobRequest(job, () => api.setEnabled(job.id, job.enabled === false)),
    skip: (job) => jobRequest(job, () => api.skipNext(job.id, !job.skip_next)),
    edit: (job) => openEditScheduleModal(job),
    async run(job) {
        const playing = state.jobs.find((j) => j.status === 'running' && j.id !== job.id);
        if (playing && !(await confirmDialog({
            title: 'Replace what is playing?',
            text: `"${playing.name}" is running now. Starting "${job.name}" stops it.`,
            confirmLabel: 'Stop it and play',
        }))) return;
        await jobRequest(job, () => followRun(job.name, () => api.runJob(job.id)));
    },
    async delete(job) {
        const upcoming = job.status === 'pending';
        const sure = await confirmDialog({
            title: `Delete "${job.name}"?`,
            text: upcoming ? `It will not run${isRecurring(job) ? ' again' : ''}. Past runs stay in History.` : 'It is removed from this list. The run stays in History.',
            confirmLabel: 'Delete',
            danger: true,
        });
        if (!sure) return;
        await jobRequest(job, async () => {
            await api.deleteSchedule(job.id);
            state.jobs = state.jobs.filter((j) => j.id !== job.id);
            if (state.failedRun?.id === job.id) dismissFailedRun();
            showToast(`Deleted "${job.name}"`);
        });
    },
};

async function clearFinished() {
    const finished = groupJobs(state.jobs, appTz()).finished;
    const sure = await confirmDialog({
        title: `Clear ${plural(finished.length, 'finished job')}?`, text: 'The runs stay in History.', confirmLabel: 'Clear', danger: true,
    });
    if (!sure) return;
    await withBusy(elements.clearFinishedBtn, 'Clearing...', async () => {
        try {
            for (const job of finished) {
                await api.deleteSchedule(job.id).catch((err) => {
                    if (err.status !== 404) throw err; // already gone is what we wanted
                });
            }
            dismissFailedRun();
        } finally {
            loadTimeline();
        }
    });
}

// --- History ---
async function loadHistory() {
    const req = latest.history.start();
    const { history } = state;
    try {
        const entries = await api.getHistory(req.signal) || [];
        if (!req.isCurrent()) return;
        history.entries = entries;
        history.loaded = true;
        history.error = '';
    } catch (err) {
        if (!req.isCurrent()) return;
        history.error = err.message;
    } finally {
        req.done();
    }
    renderHistory();
}

function renderHistory() {
    const { entries, loaded, error, problemsOnly, expanded } = state.history;
    const now = serverNow();
    const tz = appTz();
    const matching = problemsOnly ? entries.filter((e) => isProblem(e.status)) : entries;
    const visible = expanded ? matching : matching.slice(0, HISTORY_PREVIEW);

    elements.historyAllBtn.setAttribute('aria-pressed', String(!problemsOnly));
    elements.historyProblemsBtn.setAttribute('aria-pressed', String(problemsOnly));
    show(elements.historyList, visible.length > 0);
    reconcileList(elements.historyList, visible, (entry) => historyRow(entry, now, tz));
    show(elements.historyMoreBtn, matching.length > HISTORY_PREVIEW);
    setText(elements.historyMoreBtn, expanded ? 'Show fewer' : `Show all ${matching.length}`);

    let content = '';
    if (error) content = messageBox({ title: 'The history did not load', text: error, actions: [['retry', 'Try again']], compact: true });
    else if (!loaded) content = loadingBox('Loading history...', true);
    else if (!matching.length) content = html`<p class="text-xs text-slate-400 py-3">${problemsOnly ? 'No failed or missed runs.' : 'Runs are listed here after they start.'}</p>`;
    setHtml(elements.historyState, content);
}

function historyRow(entry, now, tz) {
    const result = resultView(entry.status);
    const started = pickTime(entry.started_timestamp, entry.started_at, tz);
    const finished = pickTime(entry.finished_timestamp, entry.finished_at, tz);
    const problem = isProblem(entry.status);
    const trigger = { schedule: 'Timer', manual: 'Started by hand', retry: 'Retry' }[entry.trigger] || entry.trigger;
    const stage = entry.status === 'failed' && entry.stage ? describeStage(entry) : null;
    const details = [
        trigger,
        started && finished && entry.status !== 'missed' && entry.status !== 'skipped' ? formatElapsed((finished - started) / 1000) : '',
        entry.attempts > 1 ? `${entry.attempts} attempts` : '',
        stage?.starting ? `stopped at step ${stage.step + 1}: ${stage.label}` : '',
    ].filter(Boolean).join(' · ');
    return html`
        <li class="history-row" data-key="${entry.id}">
            <span class="chip-status ${result.tone}">${result.label}</span>
            <div class="history-main min-w-0">
                <div class="row-name">${entry.job_name}</div>
                <div class="row-sub">${details}</div>
                ${entry.message ? html`<div class="text-xs break-words ${problem ? 'text-rose-300' : 'text-slate-300'}">${entry.message}</div>` : ''}
            </div>
            <span class="history-time">${started ? formatWhen(started, now, tz) : ''}</span>
        </li>`;
}

// --- TV Status ---
async function loadTvStatus() {
    const req = latest.tv.start();
    clearTimeout(timers.tv);
    try {
        const status = await api.getTvStatus(req.signal);
        if (!req.isCurrent()) return;
        // Right after a connect the server may still answer from its short cache.
        if (Date.now() >= state.holdTvStatusUntil) state.tvStatus = status;
        renderTvStatus();
    } catch (err) {
        if (!req.isCurrent() || err.aborted) return;
        if (!err.network) {
            state.tvStatus = null;
            renderTvStatus();
            setText(elements.headerStatusLabel, 'TV: Unknown');
            elements.tvStatusPill.title = err.message;
        }
    } finally {
        if (req.isCurrent()) {
            req.done();
            queueTvPoll();
        }
    }
    if (Date.now() - state.healthCheckedAt > 60000) loadHealth();
}

function renderTvStatus() {
    const view = describeTvStatus(state.tvStatus, state.connected);
    elements.headerStatusDot.className = `w-2 h-2 rounded-full status-led ${view.led}`;
    setText(elements.headerStatusLabel, view.label);
    elements.tvStatusPill.title = view.detail;
    renderAdbStatusBox(state.tvStatus);
    renderTvMoveBanner();
    renderTvRunWarning();
}

function renderAdbStatusBox(status) {
    const box = { dot: 'offline', title: 'TV Offline', message: 'Turn the TV on and check that it is on your network.', prompt: false };
    const { state: adb, ready, message } = normalizeAdbStatus(status);
    if (!status) {
        Object.assign(box, { dot: '', title: 'Checking TV Status...', message: 'Connecting to the TV...' });
    } else if (state.settings.tv_type === 'samsung') {
        Object.assign(box, { dot: '', title: 'Not in use', message: 'Samsung is the TV in use. Press Save Settings to switch to this one.' });
    } else if (ready || adb === 'device') {
        Object.assign(box, { dot: 'connected', title: 'TV Connected & Ready', message: message || 'The TV can be woken, played to and put in standby.' });
    } else if (adb === 'unauthorized') {
        Object.assign(box, { dot: 'partial', title: 'Waiting for Permission', message: 'The TV was found but has not approved this app yet.', prompt: true });
    } else if (adb === 'not_configured') {
        Object.assign(box, { dot: '', title: 'TV Address Not Set', message: 'Enter the TV IP address below, then press Connect.' });
    } else {
        box.title = adb === 'cannot_connect' ? 'Cannot Reach TV' : 'TV Offline';
        box.message = message || box.message;
    }
    elements.adbBoxDot.className = `w-2 h-2 rounded-full status-led ${box.dot}`;
    setText(elements.adbBoxTitle, box.title);
    setText(elements.adbBoxMessage, box.message);
    show(elements.tvPromptCallout, box.prompt);
}

/** Banner for the two TV problems the user can fix from here: {text, button, ip} or null. */
function describeTvMove(status, { dismissed = '', error = '' } = {}) {
    if (!status) return null;
    if (normalizeAdbStatus(status).state === 'unauthorized') {
        return dismissed === 'prompt' ? null
            : { key: 'prompt', text: `Your TV is asking for permission. ${ADB_PROMPT_HELP}`, button: 'Check again', ip: status.configured_tv_ip };
    }
    const ip = status.suggested_tv_ip;
    if (!ip || dismissed === ip) return null;
    const name = status.suggested_tv_name ? ` (${status.suggested_tv_name})` : '';
    const detail = error ? `That did not work: ${error}` : 'Jobs cannot wake it until the address is updated.';
    return { key: ip, text: `Your TV seems to have moved to ${ip}${name}. ${detail}`, button: 'Use this address', ip };
}

function renderTvMoveBanner() {
    const view = state.connected ? describeTvMove(state.tvStatus, state.tvMove) : null;
    show(elements.tvMoveBanner, Boolean(view));
    if (!view) return;
    setText(elements.tvMoveText, view.text);
    if (!isBusy(elements.tvMoveUseBtn)) setText(elements.tvMoveUseBtn, view.button);
}

function useSuggestedAddress() {
    const view = describeTvMove(state.tvStatus, state.tvMove);
    if (!view) return undefined;
    return withBusy(elements.tvMoveUseBtn, 'Connecting...', () => connectTv(view.ip, state.settings.adb_port || 5555))
        .finally(renderTvMoveBanner);
}

function dismissTvMove() {
    state.tvMove.dismissed = describeTvMove(state.tvStatus, state.tvMove)?.key || '';
    renderTvMoveBanner();
    renderTvRunWarning();
}

/** Connect to a TV address (the server saves it), show the outcome everywhere, say what to do next. */
async function connectTv(ip, port) {
    const oldIp = state.settings.tv_ip;
    latest.tv.cancel();
    const result = await api.connectAdb(ip, port);
    const { state: adb, ready, message } = normalizeAdbStatus(result);
    const reached = ready || adb === 'unauthorized';
    state.holdTvStatusUntil = Date.now() + 6000;
    state.tvStatus = {
        ...state.tvStatus,
        adb_state: adb,
        adb_reachable: ready,
        adb_message: message,
        configured_tv_ip: result.configured_ip || ip,
        screen_on: null,
        suggested_tv_ip: reached ? null : state.tvStatus?.suggested_tv_ip,
    };
    state.tvMove = { dismissed: '', error: reached ? '' : message };
    renderTvStatus();
    queueTvPoll(6500);

    if (ready) showToast(`Connected to the TV at ${ip}`);
    else if (adb === 'unauthorized') showToast('Found the TV. It is asking for permission on its screen.', 'warning');
    else showToast(message || `Could not reach a TV at ${ip}`, 'error');

    state.dirtyFields.delete('tvIpInput');
    state.dirtyFields.delete('tvPortInput');
    await loadSettings();
    if (reached) await movePlexPlayerIp(oldIp, ip);
}

/** Plex commands go to the player's own address, so a TV that moved needs that updated as well. */
async function movePlexPlayerIp(oldIp, newIp) {
    if (!oldIp || oldIp === newIp || state.settings.plex_player_ip !== oldIp) return;
    applySettings(await api.saveSettings({ plex_player_ip: newIp }));
    showToast(`The Plex player address was updated to ${newIp} too`, 'info');
}

async function loadHealth() {
    state.healthCheckedAt = Date.now();
    let health;
    try {
        health = await api.getHealth();
    } catch (err) {
        if (err.status !== 503 || !err.body) return;
        health = err.body.status ? err.body : err.body.detail;
    }
    if (!health || typeof health !== 'object') return;
    if (health.server_timestamp) {
        // Judge "in the future" and countdowns by the scheduler's clock if this device's is off.
        const skew = health.server_timestamp * 1000 - Date.now();
        state.clockSkewMs = Math.abs(skew) > 5000 ? skew : 0;
    }
    let problem = '';
    if (health.database_ok === false) problem = 'The database is not working, so jobs may not run. Restart Media Scheduler.';
    else if (health.scheduler_running === false) problem = 'The timer is not running, so scheduled jobs will not start. Restart Media Scheduler.';
    else if (health.status === 'degraded') problem = 'Media Scheduler reports a problem and jobs may not run. Try restarting it.';
    setText(elements.healthBannerText, problem);
    show(elements.healthBanner, Boolean(problem));
}

// --- Settings ---
const SETTINGS_FIELDS = {
    tvIpInput: 'tv_ip',
    tvPortInput: 'adb_port',
    tvNameInput: 'tv_device_name',
    samsungIpInput: 'samsung_tv_ip',
    samsungMacInput: 'samsung_tv_mac',
    samsungAppSelect: 'samsung_app_id',
    jfUrlInput: 'jellyfin_url',
    jfKeyInput: 'jellyfin_api_key',
    plexUrlInput: 'plex_url',
    plexTokenInput: 'plex_token',
    plexPlayerIpInput: 'plex_player_ip',
    timezoneSelect: 'app_timezone',
    pauseLimitInput: 'pause_limit_minutes',
};

const chosenTvType = () => state.settingsDraft.tv_type || state.settings.tv_type || 'android';
const chosenProvider = () => state.settingsDraft.media_provider || state.settings.media_provider || 'jellyfin';

async function loadSettings() {
    const req = latest.settings.start();
    try {
        const settings = await api.getSettings(req.signal);
        if (req.isCurrent()) applySettings(settings);
    } catch (err) {
        if (req.isCurrent() && !err.network) reportError(err);
    } finally {
        req.done();
    }
}

function applySettings(settings) {
    const before = state.settings;
    state.settings = settings;
    state.settingsLoaded = true;
    if (settings.jellyfin_users?.length) state.jellyfinUsers = settings.jellyfin_users;
    if (before.media_provider !== settings.media_provider) failedImages.clear();

    // Fields being edited keep what the user typed.
    for (const [id, key] of Object.entries(SETTINGS_FIELDS)) {
        const el = elements[id];
        if (state.dirtyFields.has(id)) continue;
        const value = String(settings[key] ?? '');
        if (el.tagName === 'SELECT') selectValue(el, value, value || 'Not set');
        else el.value = value;
    }
    fillJellyfinUsers();
    renderSettingsChoices();
    renderSetupBanner();
    renderAdbStatusBox(state.tvStatus);
    updateClockPreviews();
    if (state.jobsLoaded) renderTimeline();
}

function renderSettingsChoices() {
    const draw = (buttons, key, chosen, inUse, note, howTo) => {
        buttons.forEach((btn) => {
            const value = btn.dataset[key];
            btn.setAttribute('aria-pressed', String(value === chosen));
            setHtml(btn, html`${btn.dataset.label}${state.settingsLoaded && value === inUse ? html`<span class="in-use-tag">In use</span>` : ''}`);
        });
        const pending = state.settingsLoaded && inUse && chosen !== inUse;
        setText(note, pending ? howTo : '');
        show(note, Boolean(pending));
    };
    const tv = chosenTvType();
    draw(elementLists.tvTypeButtons, 'type', tv, state.settings.tv_type, elements.tvTypeNote,
        `${state.settings.tv_type === 'samsung' ? 'Samsung' : 'Android TV'} is still in use. Press Save Settings below to switch.`);
    show(elements.androidTvPanel, tv === 'android');
    show(elements.samsungTvPanel, tv === 'samsung');

    const provider = chosenProvider();
    draw(elementLists.mediaProviderButtons, 'provider', provider, state.settings.media_provider, elements.mediaProviderNote,
        `${providerName(state.settings.media_provider)} is still in use. Press Save ${providerName(provider)} Settings below to switch.`);
    show(elements.jellyfinPanel, provider === 'jellyfin');
    show(elements.plexPanel, provider === 'plex');
}

function renderSetupBanner() {
    const s = state.settings;
    const samsung = s.tv_type === 'samsung';
    const plex = s.media_provider === 'plex';
    const tvReady = samsung ? s.samsung_tv_ip : s.tv_ip;
    const mediaReady = plex ? s.plex_url && s.plex_token : s.jellyfin_url && s.jellyfin_api_key;
    let text = '';
    if (!tvReady) text = `Enter the IP address of your ${samsung ? 'Samsung ' : ''}TV so it can be woken automatically.`;
    else if (!mediaReady) text = plex ? 'Enter your Plex server address and token to load your library.' : 'Enter your Jellyfin address and API key to load your library.';
    state.setupTab = tvReady ? 'media-tab' : 'tv-tab';
    setText(elements.bannerMsg, text);
    show(elements.setupBanner, Boolean(text));
}

function fillJellyfinUsers() {
    const select = elements.jfUserSelect;
    const wanted = state.dirtyFields.has('jfUserSelect') ? select.value : state.settings.jellyfin_user_id || '';
    const users = state.jellyfinUsers || [];
    select.replaceChildren(...users.map((u) => new Option(`${u.name}${u.is_admin ? ' (Admin)' : ''}`, u.id)));
    // Never drop the saved profile just because the profile list is not loaded: saving would clear it.
    selectValue(select, wanted, wanted ? 'Saved profile' : users.length ? 'Choose a profile' : 'Test the connection to load profiles');
}

/** Load profile names from the saved connection the first time the Jellyfin panel is shown. */
async function loadJellyfinUsers() {
    if (state.jellyfinUsers || !state.settings.jellyfin_api_key || chosenProvider() !== 'jellyfin') return;
    try {
        const result = await api.testJellyfin();
        if (!result?.users?.length || state.jellyfinUsers) return;
        state.jellyfinUsers = result.users;
        fillJellyfinUsers();
    } catch (err) {
        console.warn('Jellyfin profiles not loaded:', err);
    }
}

async function openSettingsModal(tabName = 'tv-tab') {
    state.dirtyFields.clear();
    state.settingsDraft = { tv_type: null, media_provider: null };
    if (state.settingsLoaded) applySettings(state.settings);
    openModal(elements.settingsModal, { beforeClose: confirmDiscardSettings });
    switchSettingsTab(tabName);
    loadTvStatus();
    await loadSettings();
    if (tabName === 'media-tab') loadJellyfinUsers();
}

function confirmDiscardSettings() {
    const changed = state.dirtyFields.size > 0
        || (state.settingsLoaded && (chosenTvType() !== state.settings.tv_type || chosenProvider() !== state.settings.media_provider));
    if (!changed) return true;
    return confirmDialog({
        title: 'Close without saving?', text: 'You changed settings that are not saved yet.', confirmLabel: 'Discard changes', cancelLabel: 'Keep editing', danger: true,
    });
}

function switchSettingsTab(tabName) {
    elementLists.settingsTabs.forEach((tab) => {
        const active = tab.dataset.tab === tabName;
        tab.classList.toggle('active', active);
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
    });
    elementLists.settingsPanels.forEach((panel) => {
        panel.classList.toggle('active', panel.id === tabName);
        show(panel, panel.id === tabName);
    });
    if (tabName === 'media-tab') loadJellyfinUsers();
}

/**
 * Save settings, then show what the server says it stored. `check` lists the keys whose stored
 * value must match exactly. Resolves to true on success.
 */
function saveSettings(button, updates, fieldIds, message, check = []) {
    return withBusy(button, 'Saving...', async () => {
        latest.settings.cancel(); // a load in flight would bring the old values back
        const wasDirty = fieldIds.filter((id) => state.dirtyFields.delete(id));
        let saved;
        try {
            saved = await api.saveSettings(updates);
        } catch (err) {
            wasDirty.forEach((id) => state.dirtyFields.add(id));
            throw err;
        }
        if ('tv_type' in updates) state.settingsDraft.tv_type = null;
        if ('media_provider' in updates) state.settingsDraft.media_provider = null;
        applySettings(saved);
        const wrong = check.find((key) => String(saved[key]) !== String(updates[key]));
        if (wrong) throw new Error(`The server did not keep the new ${wrong.replace('app_', '').replaceAll('_', ' ')}. It is still ${saved[wrong] ?? 'unknown'}.`);
        showToast(message);
        queueTvPoll(500);
        return true;
    });
}

function readPort() {
    const port = Number(elements.tvPortInput.value || 5555);
    if (Number.isInteger(port) && port >= 1 && port <= 65535) return port;
    showToast('The ADB port must be a number from 1 to 65535. It is usually 5555.', 'error');
    return null;
}

function handleConnectTv(button) {
    const ip = elements.tvIpInput.value.trim();
    const port = readPort();
    if (port === null) return undefined;
    if (!ip) {
        showToast('Enter the TV IP address first', 'warning');
        elements.tvIpInput.focus();
        return undefined;
    }
    return withBusy(button, 'Connecting...', () => connectTv(ip, port));
}

async function handleSaveTvSettings() {
    const port = readPort();
    if (port === null) return;
    const oldIp = state.settings.tv_ip;
    const ip = elements.tvIpInput.value.trim();
    const saved = await saveSettings(elements.saveTvSettingsBtn, {
        tv_type: 'android', tv_ip: ip, adb_port: port, tv_device_name: elements.tvNameInput.value.trim(),
    }, ['tvIpInput', 'tvPortInput', 'tvNameInput'], 'Android TV settings saved');
    if (saved && ip) await movePlexPlayerIp(oldIp, ip).catch(reportError);
}

function handleSaveSamsungSettings() {
    return saveSettings(elements.saveSamsungSettingsBtn, {
        tv_type: 'samsung',
        samsung_tv_ip: elements.samsungIpInput.value.trim(),
        samsung_tv_mac: elements.samsungMacInput.value.trim(),
        samsung_app_id: elements.samsungAppSelect.value,
    }, ['samsungIpInput', 'samsungMacInput', 'samsungAppSelect'], 'Samsung TV settings saved');
}

async function handleSaveProvider(button, updates, fieldIds, message) {
    const before = state.settings.media_provider;
    if (!(await saveSettings(button, updates, fieldIds, message))) return;
    if (!state.dirtyFields.size) closeModal(elements.settingsModal);
    if (before !== state.settings.media_provider) setSearch('');
    loadLibraryMedia();
}

function handleSaveJfSettings() {
    return handleSaveProvider(elements.saveJfSettingsBtn, {
        media_provider: 'jellyfin',
        jellyfin_url: elements.jfUrlInput.value.trim(),
        jellyfin_api_key: elements.jfKeyInput.value.trim(),
        jellyfin_user_id: elements.jfUserSelect.value,
    }, ['jfUrlInput', 'jfKeyInput', 'jfUserSelect'], 'Jellyfin settings saved');
}

function handleSavePlexSettings() {
    return handleSaveProvider(elements.savePlexSettingsBtn, {
        media_provider: 'plex',
        plex_url: elements.plexUrlInput.value.trim(),
        plex_token: elements.plexTokenInput.value.trim(),
        plex_player_ip: elements.plexPlayerIpInput.value.trim(),
    }, ['plexUrlInput', 'plexTokenInput', 'plexPlayerIpInput'], 'Plex settings saved');
}

async function handleSaveTimezone(button = elements.saveTimezoneBtn) {
    const tz = elements.timezoneSelect.value;
    if (!isValidTimeZone(tz)) {
        showToast('Choose a timezone first', 'warning');
        return;
    }
    const saved = await saveSettings(button, { app_timezone: tz }, ['timezoneSelect'], `Timezone saved: ${tz}`, ['app_timezone']);
    if (saved) loadTimeline();
}

function handleAutoDetectTimezone() {
    selectValue(elements.timezoneSelect, BROWSER_TZ);
    state.dirtyFields.add('timezoneSelect');
    return handleSaveTimezone(elements.autoDetectTzBtn);
}

function handleSavePauseLimit() {
    const minutes = Number(elements.pauseLimitInput.value);
    if (!Number.isInteger(minutes) || minutes < 5 || minutes > 720) {
        showToast('The pause limit must be from 5 to 720 minutes', 'warning');
        elements.pauseLimitInput.focus();
        return undefined;
    }
    return saveSettings(elements.savePauseLimitBtn, { pause_limit_minutes: minutes }, ['pauseLimitInput'],
        `The TV turns off after ${minutes} minutes on pause`, ['pause_limit_minutes']);
}

function handleTestJellyfin() {
    return withBusy(elements.testJfBtn, 'Testing...', async () => {
        const result = await api.testJellyfin(elements.jfUrlInput.value.trim(), elements.jfKeyInput.value.trim());
        if (!result.connected) throw new Error(result.error || 'Could not connect. Check the address and API key.');
        showToast(`Connected to "${result.server_name}" (v${result.version})`);
        state.jellyfinUsers = result.users || [];
        fillJellyfinUsers();
    });
}

function handleTestPlex() {
    const url = elements.plexUrlInput.value.trim();
    const token = elements.plexTokenInput.value.trim();
    if (!url || !token) {
        showToast('Enter the Plex server URL and token first', 'warning');
        return undefined;
    }
    return withBusy(elements.testPlexBtn, 'Testing...', async () => {
        let content;
        try {
            const result = await api.testPlex(url, token);
            if (!result.connected) throw new Error(result.error || 'Could not connect. Check the address and token.');
            const libraries = result.libraries || [];
            content = html`<div class="text-emerald-400 font-medium">Connected to "${result.server_name}" (v${result.version})</div>
                <div class="text-slate-400 mt-1">Libraries (${libraries.length}): ${libraries.map((l) => l.title).join(', ') || 'None'}</div>`;
        } catch (err) {
            content = html`<div class="text-rose-300">${err.message}</div>`;
        }
        setHtml(elements.plexTestResult, content);
        show(elements.plexTestResult);
    });
}

/** Buttons that send one command to the TV and report the answer. */
function tvCommand(button, send, done) {
    return withBusy(button, 'Sending...', async () => {
        const result = await send();
        showToast(result?.message || done);
        queueTvPoll(6000);
    });
}

function checkSamsungStatus() {
    return withBusy(elements.refreshSamsungStatusBtn, 'Checking...', async () => {
        const req = latest.samsung.start();
        const status = await api.getSamsungStatus(req.signal);
        const led = status.state === 'standby' ? 'standby' : status.is_ready ? 'connected' : 'offline';
        elements.samsungStatusDot.className = `w-2 h-2 rounded-full status-led ${led}`;
        setText(elements.samsungStatusTitle, status.device_name ? `Samsung TV (${status.device_name})` : 'Samsung TV Status');
        setText(elements.samsungStatusMessage, status.message || (status.is_ready ? 'The TV is reachable.' : 'The TV is not answering.'));
    });
}

function updateClockPreviews() {
    const now = serverNow();
    const clock = (tz) => `${formatClock(now, tz)}:${pad2(zonedParts(now, tz).second)}`;
    const tz = elements.timezoneSelect.value;
    elements.browserClockPreview.value = clock(BROWSER_TZ);
    elements.serverClockPreview.value = isValidTimeZone(tz) ? clock(tz) : 'Unknown';
}

// --- Navigation & View Switching ---
function switchView(viewName) {
    state.activeView = viewName;
    elementLists.viewTabs.forEach((tab) => {
        const active = tab.dataset.view === viewName;
        tab.classList.toggle('active', active);
        if (active) tab.setAttribute('aria-current', 'page');
        else tab.removeAttribute('aria-current');
    });
    for (const [name, view] of [['browser', elements.browserView], ['playlists', elements.playlistsView], ['timeline', elements.timelineView]]) {
        view.classList.toggle('active', name === viewName);
        show(view, name === viewName);
    }
    // Focus left behind in a hidden view would send keyboard users back to the top of the page.
    const focused = document.activeElement;
    if (!openModals.length && (!focused || focused === document.body || !focused.getClientRects().length)) {
        document.querySelector('.view-section.active h2')?.focus({ preventScroll: true });
    }

    if (viewName === 'playlists') {
        loadPlaylists();
    } else if (viewName === 'timeline') {
        renderTimelineState('');
        renderTimeline();
        renderHistory();
        loadTimeline();
        loadHistory();
    }
}

// --- Polling ---
const timers = { schedule: null, tv: null, tick: null, minute: null };

function queueSchedulePoll(delay) {
    clearTimeout(timers.schedule);
    if (document.hidden) return;
    const failures = state.connected ? state.pollFailures : Math.max(1, state.pollFailures);
    timers.schedule = setTimeout(loadTimeline, delay ?? nextPollDelay(state.jobs, serverNow(), { watching: state.watchedRuns.size > 0, failures }));
}

function queueTvPoll(delay) {
    clearTimeout(timers.tv);
    if (document.hidden) return;
    const active = state.jobs.some((j) => j.status === 'running') || openModals.some((m) => m.el === elements.settingsModal);
    timers.tv = setTimeout(loadTvStatus, delay ?? (active ? TV_POLL_MS.active : TV_POLL_MS.idle));
}

/** Everything that changes with the clock hangs off this one interval. */
function tick() {
    const isOpen = (el) => openModals.some((m) => m.el === el);
    if (isOpen(elements.scheduleModal)) updateSchedulePreview();
    if (isOpen(elements.settingsModal)) updateClockPreviews();
    if (state.activeView !== 'timeline') return;
    updateLiveValues();
    const minute = Math.floor(serverNow() / 60000);
    if (minute !== timers.minute) {
        timers.minute = minute;
        renderTimeline(); // "Today" becomes "Yesterday"
        renderHistory();
    }
}

function handleVisibility() {
    clearInterval(timers.tick);
    if (document.hidden) {
        clearTimeout(timers.schedule);
        clearTimeout(timers.tv);
        return;
    }
    timers.tick = setInterval(tick, 1000);
    tick();
    loadTimeline();
    loadTvStatus();
}

function noteConnection(ok) {
    if (ok === state.connected) return;
    if (!ok && document.hidden) return; // phones cut requests off when the browser goes to the background
    state.connected = ok;
    show(elements.connectionBar, !ok);
    setText(elements.connectionText, ok ? '' : 'Reconnecting to the server... What you see may be out of date.');
    renderTvStatus();
    if (!ok) {
        queueSchedulePoll();
        return;
    }
    state.pollFailures = 0;
    queueSchedulePoll(200);
    queueTvPoll(200);
    if (!state.settingsLoaded) loadSettings();
    if (state.library.failedOffline) loadLibraryMedia();
}

// --- Event Listeners Setup ---
function setupEventListeners() {
    const on = (el, type, handler) => el.addEventListener(type, handler);
    const e = elements;

    document.addEventListener('error', handleImageError, true);
    document.addEventListener('visibilitychange', handleVisibility);
    window.addEventListener('pageshow', (event) => { if (event.persisted) handleVisibility(); });
    window.addEventListener('online', () => loadTimeline());

    // Header and banners
    elementLists.viewTabs.forEach((tab) => on(tab, 'click', () => switchView(tab.dataset.view)));
    on(e.tvStatusPill, 'click', () => openSettingsModal('tv-tab'));
    on(e.openSettingsBtn, 'click', () => openSettingsModal('tv-tab'));
    on(e.bannerActionBtn, 'click', () => openSettingsModal(state.setupTab));
    on(e.tvMoveUseBtn, 'click', useSuggestedAddress);
    on(e.tvMoveDismissBtn, 'click', dismissTvMove);

    // Library
    on(e.searchInput, 'input', () => {
        const text = e.searchInput.value.trim();
        show(e.clearSearchBtn, Boolean(e.searchInput.value));
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => setSearch(text), 200);
    });
    on(e.searchInput, 'keydown', (event) => { if (event.key === 'Escape') setSearch(''); });
    on(e.clearSearchBtn, 'click', () => {
        setSearch('');
        e.searchInput.focus();
    });
    elementLists.filterChips.forEach((chip) => on(chip, 'click', () => {
        elementLists.filterChips.forEach((other) => {
            other.classList.toggle('active', other === chip);
            other.setAttribute('aria-pressed', String(other === chip));
        });
        state.library.type = chip.dataset.type;
        state.library.category = chip.dataset.category || '';
        loadLibraryMedia();
    }));
    on(e.refreshMediaBtn, 'click', () => {
        failedImages.clear();
        loadLibraryMedia();
    });
    on(e.loadMoreBtn, 'click', () => withBusy(e.loadMoreBtn, 'Loading...', () => loadLibraryMedia({ append: true })));
    on(e.backToLibraryBtn, 'click', backToLibrary);
    delegate(e.mediaContainer, libraryActions);
    delegate(e.seasonsSlider, seriesActions);
    delegate(e.episodesList, seriesActions);

    // Playlists
    on(e.openCreatePlaylistBtn, 'click', () => openPlaylistForm());
    on(e.createFirstPlaylistBtn, 'click', () => openPlaylistForm());
    on(e.backToPlaylistsBtn, 'click', () => loadPlaylists());
    on(e.openAddItemsToPlaylistBtn, 'click', openBrowseAddItemsModal);
    on(e.editPlaylistInfoBtn, 'click', () => { if (state.currentPlaylist) openPlaylistForm(state.currentPlaylist); });
    on(e.deletePlaylistBtn, 'click', () => { if (state.currentPlaylist) deletePlaylist(state.currentPlaylist, e.deletePlaylistBtn); });
    on(e.playPlaylistNowBtn, 'click', () => { if (state.currentPlaylist) playPlaylist(state.currentPlaylist, e.playPlaylistNowBtn); });
    on(e.schedulePlaylistBtn, 'click', () => { if (state.currentPlaylist) schedulePlaylist(state.currentPlaylist); });
    delegate(e.playlistsGrid, playlistGridActions);
    delegate(e.playlistItemsList, playlistDetailActions);
    delegate(e.playlistCheckNote, playlistDetailActions);
    delegate(e.playlistPickerContainer, pickerActions);
    on(e.playlistSearchInput, 'input', () => {
        clearTimeout(pickerSearchTimer);
        pickerSearchTimer = setTimeout(() => loadPlaylistPickerResults(e.playlistSearchInput.value.trim()), 200);
    });
    on(e.savePlaylistFormBtn, 'click', savePlaylistForm);
    on(e.playlistNameInput, 'keydown', (event) => { if (event.key === 'Enter') savePlaylistForm(); });
    on(e.confirmAddToPlaylistBtn, 'click', confirmAddToPlaylist);
    on(e.newPlaylistInlineName, 'keydown', (event) => { if (event.key === 'Enter') confirmAddToPlaylist(); });

    // Schedule dialog
    e.recurrenceToggleGroup.querySelectorAll('.toggle-btn').forEach((btn) => on(btn, 'click', () => {
        showScheduleError('');
        setRecurrenceFrequency(btn.dataset.freq);
    }));
    elementLists.presetButtons.forEach((btn) => on(btn, 'click', () => handlePresetClick(btn)));
    for (const field of [e.scheduleDatetime, e.scheduleTimeOfDay, e.scheduleWeeklyDay, e.customDaysGroup]) {
        on(field, 'input', () => {
            showScheduleError('');
            updateSchedulePreview();
        });
    }
    on(e.toggleTrackPrefs, 'change', () => show(e.trackPrefsContainer, e.toggleTrackPrefs.checked));
    on(e.subtitleEnableToggle, 'change', () => show(e.subtitleLanguageGroup, e.subtitleEnableToggle.checked));
    on(e.confirmScheduleBtn, 'click', handleConfirmSchedule);
    on(e.instantPlayBtn, 'click', handleInstantPlay);

    // Schedule view
    on(e.refreshTimelineBtn, 'click', () => withBusy(e.refreshTimelineBtn, 'Refreshing...', () => Promise.all([loadTimeline(), loadHistory(), loadTvStatus()])));
    delegate(e.timelineState, { retry: () => loadTimeline(), browse: () => switchView('browser') });
    const onJob = Object.fromEntries(Object.keys(jobActions).map((action) => [action, (button) => {
        const job = jobById(button.closest('[data-key]').dataset.key);
        if (job) jobActions[action](job);
    }]));
    for (const list of [e.nowPlayingList, e.upcomingList, e.finishedList]) delegate(list, onJob);
    on(e.finishedMoreBtn, 'click', () => {
        state.showAllFinished = !state.showAllFinished;
        renderTimeline();
    });
    on(e.clearFinishedBtn, 'click', clearFinished);
    on(e.runAlertDismissBtn, 'click', dismissFailedRun);
    on(e.runAlertRetryBtn, 'click', () => {
        const job = jobById(state.failedRun?.id);
        if (job) jobActions.run(job);
        else dismissFailedRun();
    });
    const filterHistory = (problemsOnly) => () => {
        Object.assign(state.history, { problemsOnly, expanded: false });
        renderHistory();
    };
    on(e.historyAllBtn, 'click', filterHistory(false));
    on(e.historyProblemsBtn, 'click', filterHistory(true));
    on(e.historyMoreBtn, 'click', () => {
        state.history.expanded = !state.history.expanded;
        renderHistory();
    });
    delegate(e.historyState, { retry: () => loadHistory() });

    // Settings
    const markDirty = (event) => { if (event.target.id) state.dirtyFields.add(event.target.id); };
    on(e.settingsModal, 'input', markDirty);
    elementLists.settingsTabs.forEach((tab, i, tabs) => {
        on(tab, 'click', () => switchSettingsTab(tab.dataset.tab));
        on(tab, 'keydown', (event) => {
            const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
            if (!step) return;
            const next = tabs[(i + step + tabs.length) % tabs.length];
            switchSettingsTab(next.dataset.tab);
            next.focus();
        });
    });
    elementLists.tvTypeButtons.forEach((btn) => on(btn, 'click', () => {
        state.settingsDraft.tv_type = btn.dataset.type;
        renderSettingsChoices();
    }));
    elementLists.mediaProviderButtons.forEach((btn) => on(btn, 'click', () => {
        state.settingsDraft.media_provider = btn.dataset.provider;
        renderSettingsChoices();
        loadJellyfinUsers();
    }));
    on(e.connectTvBtn, 'click', () => handleConnectTv(e.connectTvBtn));
    on(e.verifyAuthBtn, 'click', () => handleConnectTv(e.verifyAuthBtn));
    on(e.saveTvSettingsBtn, 'click', handleSaveTvSettings);
    on(e.refreshAdbStatusBtn, 'click', () => withBusy(e.refreshAdbStatusBtn, 'Checking...', loadTvStatus));
    on(e.testWakeBtn, 'click', () => tvCommand(e.testWakeBtn, api.testWake, 'The TV screen is on'));
    on(e.testSleepBtn, 'click', () => tvCommand(e.testSleepBtn, api.testSleep, 'The TV is going to standby'));
    on(e.testLaunchAppBtn, 'click', () => tvCommand(e.testLaunchAppBtn, api.testLaunch, 'The app is opening on the TV'));
    on(e.refreshSamsungStatusBtn, 'click', checkSamsungStatus);
    on(e.saveSamsungSettingsBtn, 'click', handleSaveSamsungSettings);
    on(e.samsungWakeBtn, 'click', () => tvCommand(e.samsungWakeBtn,
        () => api.wakeSamsung(e.samsungIpInput.value.trim(), e.samsungMacInput.value.trim()), 'Wake command sent'));
    on(e.samsungLaunchBtn, 'click', () => tvCommand(e.samsungLaunchBtn, () => api.launchSamsungApp(e.samsungAppSelect.value), 'The app is opening on the TV'));
    on(e.samsungSleepBtn, 'click', () => tvCommand(e.samsungSleepBtn, () => api.sendSamsungKey('KEY_POWER'), 'Power key sent'));
    on(e.testJfBtn, 'click', handleTestJellyfin);
    on(e.saveJfSettingsBtn, 'click', handleSaveJfSettings);
    on(e.testPlexBtn, 'click', handleTestPlex);
    on(e.savePlexSettingsBtn, 'click', handleSavePlexSettings);
    on(e.saveTimezoneBtn, 'click', () => handleSaveTimezone());
    on(e.autoDetectTzBtn, 'click', handleAutoDetectTimezone);
    on(e.timezoneSelect, 'change', updateClockPreviews);
    on(e.savePauseLimitBtn, 'click', handleSavePauseLimit);

    // Closing dialogs: close buttons, backdrop, Escape
    for (const [button, modal] of [
        [e.closeScheduleModal, e.scheduleModal], [e.closeBrowseAddItemsModal, e.browseAddItemsModal], [e.closeBrowseAddItemsBtn, e.browseAddItemsModal],
        [e.closeAddToPlaylistModal, e.addToPlaylistModal], [e.cancelAddToPlaylistBtn, e.addToPlaylistModal],
        [e.closePlaylistFormModal, e.playlistFormModal], [e.cancelPlaylistFormBtn, e.playlistFormModal],
        [e.closeSettingsModal, e.settingsModal], [e.confirmCancelBtn, e.confirmModal],
    ]) on(button, 'click', () => requestCloseModal(modal));
    for (const modal of [e.scheduleModal, e.browseAddItemsModal, e.addToPlaylistModal, e.playlistFormModal, e.settingsModal, e.confirmModal]) {
        // Selecting text and releasing outside the dialog is not a click on the backdrop.
        let pressedBackdrop = false;
        on(modal, 'pointerdown', (event) => { pressedBackdrop = event.target === modal; });
        on(modal, 'click', (event) => { if (event.target === modal && pressedBackdrop) requestCloseModal(modal); });
    }
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape' || event.isComposing || !openModals.length) return;
        event.preventDefault();
        requestCloseModal(openModals.at(-1).el);
    });
}

// --- Initialization ---
async function initApp() {
    setupEventListeners();
    setText(elements.browserTzHint, `This device: ${BROWSER_TZ}`);
    loadLibraryMedia();
    loadPlaylists({ quiet: true });
    loadHealth();
    await loadSettings(); // times are shown in the scheduler's timezone, so it comes before the schedule
    handleVisibility();
}

// Start application on DOM ready
document.addEventListener('DOMContentLoaded', initApp);
