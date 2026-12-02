// time_ops.zig — UTC clock reads and calendar conversion that do not serialise.
//
// Why this exists, measured rather than assumed (scripts/bench_time_ops.py):
// libc's `gmtime_r`/`localtime_r` take a process-global mutex, so every Python
// operation that converts an epoch value into calendar fields stops scaling the
// moment a second thread joins in. On this machine `datetime.now(UTC)` — the
// call every model makes on every INSERT and every UPDATE — delivers 6.56
// Mops/sec on one thread and 2.25 Mops/sec on twenty-four. Extra threads
// subtract throughput.
//
// The benchmark also isolates which half is at fault, because the fix depends
// on it: `time.gmtime(s)` does the libc conversion and builds no object, and
// collapses to 0.43x; `datetime(y, m, d, ..., tzinfo=tz)` builds the object and
// makes no libc call, and reaches 9.16x. So the object is free and the libc
// call is the whole cost. Everything here computes calendar fields arithmetically
// — no libc, no `TZ` lookup, no shared state of any kind — and then hands them
// to datetime's C API.
//
// Raw clock reads (`time.time()`, `time.monotonic()`) already scale at the
// machine ceiling and are NOT the reason this module exists; `_time_realtime_ns`
// and `_time_monotonic_ns` are here as the integer input type the formatters
// take, and as a way to read a clock without a float round trip.
//
// UTC only, deliberately. Local-time rendering is a presentation concern that
// belongs in formats.py, and it is the one thing that genuinely needs the tz
// database.

const std = @import("std");
const py = @import("py.zig");
const pynames = @import("names.zig");
const c = py.c;

// ── Calendar arithmetic ─────────────────────────────────────────────────────
//
// Days-since-epoch <-> proleptic Gregorian civil date, by the era method: shift
// the year to start in March so the leap day lands at the end of the year, then
// the 400-year era has a closed form and no branching on leap rules at all.
// Valid across the whole i64 nanosecond range and far beyond it, including
// before the epoch.

pub const CivilDate = struct {
    year: i64,
    month: u8,
    day: u8,
};

/// Civil date for a count of days since 1970-01-01. Negative days are before
/// the epoch and are handled by the same expression — the floored division is
/// what makes that work, so it must stay floored and not truncated.
pub fn civilFromDays(days: i64) CivilDate {
    // Shift the epoch to 0000-03-01 so a leap day is always the last day of
    // the shifted year.
    const z = days + 719468;
    const era = @divFloor(z, 146097);
    // checked: era is @divFloor(z, 146097), so z - era * 146097 is in [0, 146096] for every z -
    // the algorithm's own invariant, restated in the comment on this line.
    const doe: u64 = @intCast(z - era * 146097); // day of era, [0, 146096]
    const yoe: u64 = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365; // [0, 399]
    const doy: u64 = doe - (365 * yoe + yoe / 4 - yoe / 100); // day of shifted year, [0, 365]
    const mp: u64 = (5 * doy + 2) / 153; // shifted month, [0, 11] = March..February
    const day: u64 = doy - (153 * mp + 2) / 5 + 1; // [1, 31]
    const month: u64 = if (mp < 10) mp + 3 else mp - 9; // [1, 12]
    // checked: yoe is a u64 in [0, 399] by the line that computes it.
    const shifted_year = @as(i64, @intCast(yoe)) + era * 400;
    return .{
        .year = shifted_year + @as(i64, if (month <= 2) 1 else 0),
        // checked: month is in [1, 12] by the line that computes it.
        .month = @intCast(month),
        // checked: day is in [1, 31] by the line that computes it.
        .day = @intCast(day),
    };
}

/// Days since 1970-01-01 for a civil date — the exact inverse of
/// `civilFromDays`, which is what the round-trip tests check.
pub fn daysFromCivil(year: i64, month: u32, day: u32) i64 {
    const shifted_year = year - @as(i64, if (month <= 2) 1 else 0);
    const era = @divFloor(shifted_year, 400);
    // checked: era is @divFloor(shifted_year, 400), so the difference is in [0, 399].
    const yoe: u64 = @intCast(shifted_year - era * 400); // [0, 399]
    const shifted_month: u64 = if (month > 2) month - 3 else month + 9;
    const doy: u64 = (153 * shifted_month + 2) / 5 + day - 1; // [0, 365]
    const doe: u64 = yoe * 365 + yoe / 4 - yoe / 100 + doy; // [0, 146096]
    // checked: doe is in [0, 146096] by the line that computes it.
    return era * 146097 + @as(i64, @intCast(doe)) - 719468;
}

/// A UTC instant split into the fields a datetime is built from.
pub const UtcParts = struct {
    year: i64,
    month: u8,
    day: u8,
    hour: u8,
    minute: u8,
    second: u8,
    microsecond: u32,
    /// 0 = Sunday. 1970-01-01 was a Thursday, hence the +4.
    weekday: u8,
};

/// Split epoch nanoseconds into UTC calendar fields.
///
/// Every division here is floored, so an instant before the epoch lands on the
/// preceding day with a positive time-of-day rather than a negative one — the
/// same convention Python's integer division gives, which is what keeps the
/// parity test honest for negative inputs.
pub fn partsFromNanos(nanos: i64) UtcParts {
    return partsFromMicros(@divFloor(nanos, 1_000));
}

/// Split epoch MICROseconds into UTC calendar fields.
///
/// The microsecond is the widest unit that still reaches both ends of the
/// proleptic calendar a Python `datetime` can express: year 9999 is 2.5e17 µs
/// from the epoch, which fits an i64 with room to spare, where the same instant
/// in nanoseconds overflows it by a factor of twenty-seven. Anything converting
/// a caller's arbitrary `datetime` therefore works in microseconds and
/// `partsFromNanos` is the thin wrapper, not the other way round.
pub fn partsFromMicros(total_us: i64) UtcParts {
    // bounded: @mod with a positive divisor is non-negative and strictly below
    // it, for ANY i64 the caller passes — so this is 0..999_999 and the cast
    // can neither wrap nor carry a negative into an unsigned type.
    const microsecond: u32 = @intCast(@mod(total_us, 1_000_000));
    const total_s = @divFloor(total_us, 1_000_000);
    // bounded: @mod by 86_400 is 0..86_399, whatever the instant.
    const day_secs: u64 = @intCast(@mod(total_s, 86_400));
    const days = @divFloor(total_s, 86_400);
    const date = civilFromDays(days);
    return .{
        .year = date.year,
        .month = date.month,
        .day = date.day,
        .hour = @intCast(day_secs / 3_600), // bounded: day_secs < 86_400, so 0..23
        .minute = @intCast((day_secs % 3_600) / 60), // bounded: 0..59 by construction
        .second = @intCast(day_secs % 60), // bounded: 0..59 by construction
        .microsecond = microsecond,
        .weekday = @intCast(@mod(days + 4, 7)), // bounded: @mod by 7 is 0..6
    };
}

// ── Clock sources ───────────────────────────────────────────────────────────

/// Epoch nanoseconds. One read, deliberately: taking seconds and sub-second
/// digits from two separate reads lets a second boundary fall between them and
/// produces a stamp that is a whole second wrong in the direction of the past.
pub fn realtimeNanos() i64 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
    // bounded: the offset is at most MAX_REALTIME_OFFSET_NS (about a century)
    // either way, so the sum stays inside the i64 nanosecond range for every
    // wall-clock reading before the year 2160.
    return @as(i64, ts.sec) * std.time.ns_per_s + @as(i64, ts.nsec) + realtime_offset_ns.load(.monotonic);
}

// ── The shifted wall clock ──────────────────────────────────────────────────
//
// Every wall-clock read the platform makes — `_time_utc_datetime`,
// `_time_realtime_ns`, `_time_utc_parts`, the log timestamp — comes through
// `realtimeNanos`, so this one offset is the seam a test moves time through:
// a trial that ends in fourteen days is observed ending by advancing the
// offset past its end, instead of opening a one-second trial and racing the
// test's own round trips against it. Zero in every process that never sets
// it; the read is one relaxed atomic load. It moves only the clocks read
// here: PostgreSQL's `now()` and the stdlib's `datetime.now()` are not
// shifted, and the monotonic clock never is.

/// The largest offset, either way: about a century. Bounds the sum in
/// `realtimeNanos` and keeps every shifted reading inside the calendar range
/// `partsFromNanos` serves.
pub const MAX_REALTIME_OFFSET_NS: i64 = 100 * 366 * std.time.ns_per_day;

var realtime_offset_ns = std.atomic.Value(i64).init(0);

/// `_time_realtime_offset()` → the current wall-clock offset in nanoseconds.
pub fn time_realtime_offset(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromLongLong(realtime_offset_ns.load(.monotonic));
}

/// `_time_set_realtime_offset(ns)` → the previous offset. Refuses an offset
/// past `MAX_REALTIME_OFFSET_NS` either way, and a non-int, by name.
pub fn time_set_realtime_offset(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const nanos = c.PyLong_AsLongLong(arg);
    if (nanos == -1 and c.PyErr_Occurred() != null) return null;
    if (nanos > MAX_REALTIME_OFFSET_NS or nanos < -MAX_REALTIME_OFFSET_NS) {
        c.PyErr_SetString(
            c.PyExc_ValueError,
            "wall-clock offset is past the ceiling of about a century (MAX_REALTIME_OFFSET_NS) either way",
        );
        return null;
    }
    return c.PyLong_FromLongLong(realtime_offset_ns.swap(nanos, .monotonic));
}

/// A monotonic nanosecond counter. Comparable only to other values from this
/// function — the origin is unspecified and is NOT `time.monotonic()`'s.
pub fn monotonicNanos() i64 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.MONOTONIC, &ts);
    return @as(i64, ts.sec) * std.time.ns_per_s + @as(i64, ts.nsec);
}

// ── Local time, once a second ───────────────────────────────────────────────
//
// The broken-down LOCAL time — what `date.today()` and `strftime` over "now"
// read — comes from libc's `localtime_r`, which consults the zone under a
// process-wide lock (and on some libcs polls for a zone change). Asked per
// call from every rendering thread it serialised them: `date.today()` measured
// 9 % of the machine's control at 24 threads. The answer only changes when the
// second does, so each thread keeps the broken-down time of the second it last
// asked about and recomputes when the second rolls — midnight included, and a
// zone change (`TZ` plus `time.tzset()`) reaches it within one second. DST and
// the zone still come from libc, so the answer is the one `localtime` gives.

pub const CTm = extern struct {
    tm_sec: c_int = 0,
    tm_min: c_int = 0,
    tm_hour: c_int = 0,
    tm_mday: c_int = 0,
    tm_mon: c_int = 0,
    tm_year: c_int = 0,
    tm_wday: c_int = 0,
    tm_yday: c_int = 0,
    tm_isdst: c_int = 0,
    tm_gmtoff: c_long = 0,
    tm_zone: ?[*:0]const u8 = null,
};

extern fn localtime_r(timep: *const i64, result: *CTm) ?*CTm;

/// The cached broken-down time, and the second it describes.
const LocalTimeCache = struct {
    at: i64 = std.math.minInt(i64),
    tm: CTm = .{},
};

threadlocal var local_time_cache: LocalTimeCache = .{};

/// Local time for now, from libc, recomputed when the second changes.
pub fn localNow() ?*const CTm {
    const now = py.timestamp();
    const cache = &local_time_cache;
    if (cache.at == now) return &cache.tm;
    if (localtime_r(&now, &cache.tm) == null) return null;
    cache.at = now;
    return &cache.tm;
}

// ── Formatting ──────────────────────────────────────────────────────────────

/// Width of `formatIso` output: "YYYY-MM-DDTHH:MM:SS.ffffff+00:00".
pub const ISO_LEN: usize = 32;

/// Width of `formatHttp` output: "Www, DD Mmm YYYY HH:MM:SS GMT".
pub const HTTP_LEN: usize = 29;

/// Width of `formatRfc3339` output: "YYYY-MM-DDTHH:MM:SSZ".
pub const RFC3339_LEN: usize = 20;

/// Width of `formatRfc822` output: "Www, DD Mmm YYYY HH:MM:SS +0000".
pub const RFC822_LEN: usize = 31;

/// "YYYY-MM-DDTHH:MM:SS" — the civil part every W3C datetime starts with.
const CIVIL_LEN: usize = 19;

/// Widest offset rendering: sign + `HH:MM:SS` + '.' + six fraction digits.
const OFFSET_MAX: usize = 16;

/// Widest `time_format_w3c` output: the civil part plus the widest offset.
pub const W3C_MAX: usize = CIVIL_LEN + OFFSET_MAX;

// bounded: seven three-character names, written out in full at compile time, indexed only by a
// weekday the civil-date maths produces in [0, 6].
const WEEKDAY_NAMES = [_][3]u8{
    "Sun".*, "Mon".*, "Tue".*, "Wed".*, "Thu".*, "Fri".*, "Sat".*,
};
// bounded: twelve three-character names, written out in full at compile time, indexed only by a
// month the civil-date maths produces in [1, 12].
const MONTH_NAMES = [_][3]u8{
    "Jan".*, "Feb".*, "Mar".*, "Apr".*, "May".*, "Jun".*,
    "Jul".*, "Aug".*, "Sep".*, "Oct".*, "Nov".*, "Dec".*,
};

/// Fixed-width zero-padded decimal into `buf` at `offset`.
fn writeDecimal(buf: []u8, offset: usize, width: usize, value: u64) void {
    var remaining = value;
    var i: usize = width;
    while (i > 0) : (i -= 1) {
        // checked: a remainder modulo ten plus '0' is in '0'..'9', inside a u8; the caller
        // passes a width its own buffer covers.
        buf[offset + i - 1] = @intCast(remaining % 10 + '0');
        remaining /= 10;
    }
}

/// ISO 8601 with a fixed six-digit fraction and an explicit `+00:00` offset.
///
/// The fraction is always written, where Python's `isoformat()` drops it when
/// the microsecond is zero. Fixed width is the point: log lines and sort keys
/// stay aligned, and one instant in a million does not change shape. The
/// Python equivalent is `isoformat(timespec="microseconds")`, which is what
/// the parity test compares against.
pub fn formatIso(parts: UtcParts, buf: *[ISO_LEN]u8) void {
    // bounded: @mod by 10_000 is 0..9_999, which is exactly the four digits
    // writeDecimal is being given room for; a year outside that wraps into
    // range rather than writing a fifth digit past the field.
    writeDecimal(buf, 0, 4, @intCast(@mod(parts.year, 10_000)));
    buf[4] = '-';
    writeDecimal(buf, 5, 2, parts.month);
    buf[7] = '-';
    writeDecimal(buf, 8, 2, parts.day);
    buf[10] = 'T';
    writeDecimal(buf, 11, 2, parts.hour);
    buf[13] = ':';
    writeDecimal(buf, 14, 2, parts.minute);
    buf[16] = ':';
    writeDecimal(buf, 17, 2, parts.second);
    buf[19] = '.';
    writeDecimal(buf, 20, 6, parts.microsecond);
    @memcpy(buf[26..32], "+00:00");
}

/// The fixed-length form RFC 7231 requires in a `Date` header, which is also
/// the only form `Expires` and the conditional-request headers may use.
pub fn formatHttp(parts: UtcParts, buf: *[HTTP_LEN]u8) void {
    @memcpy(buf[0..3], &WEEKDAY_NAMES[parts.weekday]);
    buf[3] = ',';
    buf[4] = ' ';
    writeDecimal(buf, 5, 2, parts.day);
    buf[7] = ' ';
    @memcpy(buf[8..11], &MONTH_NAMES[parts.month - 1]);
    buf[11] = ' ';
    // bounded: @mod by 10_000 is 0..9_999 — the four digits this field holds.
    writeDecimal(buf, 12, 4, @intCast(@mod(parts.year, 10_000)));
    buf[16] = ' ';
    writeDecimal(buf, 17, 2, parts.hour);
    buf[19] = ':';
    writeDecimal(buf, 20, 2, parts.minute);
    buf[22] = ':';
    writeDecimal(buf, 23, 2, parts.second);
    @memcpy(buf[25..29], " GMT");
}

/// The civil fields of a date or datetime, as they are held rather than as an
/// instant. A `date` leaves the time-of-day members at zero.
pub const CivilFields = struct {
    year: u32,
    month: u8,
    day: u8,
    hour: u8 = 0,
    minute: u8 = 0,
    second: u8 = 0,
    microsecond: u32 = 0,
};

/// "YYYY-MM-DD" at the start of `buf`.
pub fn formatCivilDate(buf: []u8, f: CivilFields) void {
    writeDecimal(buf, 0, 4, f.year);
    buf[4] = '-';
    writeDecimal(buf, 5, 2, f.month);
    buf[7] = '-';
    writeDecimal(buf, 8, 2, f.day);
}

/// "YYYY-MM-DDTHH:MM:SS" at the start of `buf`. No fraction and no offset:
/// this is the part both of the feed forms and the sitemap form share.
pub fn formatCivilDateTime(buf: []u8, f: CivilFields) void {
    formatCivilDate(buf, f);
    buf[10] = 'T';
    writeDecimal(buf, 11, 2, f.hour);
    buf[13] = ':';
    writeDecimal(buf, 14, 2, f.minute);
    buf[16] = ':';
    writeDecimal(buf, 17, 2, f.second);
}

/// A UTC offset in the colon-separated form the W3C datetime profile names as
/// its zone designator, returning the byte count written at the start of
/// `buf`.
///
/// The profile spells the designator `+hh:mm` / `-hh:mm`, and a sitemap
/// `<lastmod>` is defined in terms of that profile — so the colon is not
/// cosmetic. A crawler holding the profile's grammar rejects the colonless
/// `±hhmm` that `strftime`'s `%z` writes.
///
/// The grammar widens past the profile only where the profile cannot express
/// the value at all: `±hh:mm:ss` once the offset carries a seconds component,
/// `±hh:mm:ss.ffffff` once it carries a microsecond one. That is exactly how
/// `datetime.isoformat` widens, and it is the only rendering that stays
/// lossless — truncating to whole minutes would move the stated instant.
/// Every zone in civil use is a whole number of minutes, so the widened forms
/// are reachable only from a hand-built `timezone(timedelta(...))`.
///
/// The sign is taken first and the magnitude formatted from the absolute
/// value, so a negative offset with a fraction reads `-00:00:00.000001`
/// rather than borrowing across fields.
pub fn formatOffset(buf: []u8, total_us: i64) usize {
    buf[0] = if (total_us < 0) '-' else '+';
    // `@abs`, not `-total_us`: negating i64.min has no i64 result, so the
    // conditional negation this replaces was one input away from an overflow
    // panic in a safety build and a wrapped, positive-looking magnitude in a
    // release one. `@abs` on a signed value yields the unsigned type, where
    // every magnitude including that one is representable.
    // bounded: @abs(i64) is 0..2^63, which a u64 holds exactly.
    const abs_us: u64 = @abs(total_us);
    writeDecimal(buf, 1, 2, abs_us / 3_600_000_000);
    buf[3] = ':';
    const rem_hours = abs_us % 3_600_000_000;
    writeDecimal(buf, 4, 2, rem_hours / 60_000_000);
    const rem_minutes = rem_hours % 60_000_000;
    const seconds = rem_minutes / 1_000_000;
    const micros = rem_minutes % 1_000_000;
    if (seconds == 0 and micros == 0) return 6;
    buf[6] = ':';
    writeDecimal(buf, 7, 2, seconds);
    if (micros == 0) return 9;
    buf[9] = '.';
    writeDecimal(buf, 10, 6, micros);
    return 16;
}

/// RFC 3339 with a `Z` designator and no fraction — the form an Atom feed's
/// `<updated>` and `<published>` elements take. `parts` is already UTC.
pub fn formatRfc3339(parts: UtcParts, buf: *[RFC3339_LEN]u8) void {
    formatCivilDateTime(buf, .{
        // bounded: @mod by 10_000 is 0..9_999, the four-digit year field.
        .year = @intCast(@mod(parts.year, 10_000)),
        .month = parts.month,
        .day = parts.day,
        .hour = parts.hour,
        .minute = parts.minute,
        .second = parts.second,
    });
    buf[19] = 'Z';
}

/// RFC 822 with a numeric `+0000` zone — the form an RSS `<pubDate>` takes.
/// Same shape as `formatHttp` but for a different consumer, which is why the
/// zone differs: HTTP requires the literal `GMT`, RSS wants the offset.
pub fn formatRfc822(parts: UtcParts, buf: *[RFC822_LEN]u8) void {
    @memcpy(buf[0..3], &WEEKDAY_NAMES[parts.weekday]);
    buf[3] = ',';
    buf[4] = ' ';
    writeDecimal(buf, 5, 2, parts.day);
    buf[7] = ' ';
    @memcpy(buf[8..11], &MONTH_NAMES[parts.month - 1]);
    buf[11] = ' ';
    // bounded: @mod by 10_000 is 0..9_999 — the four digits this field holds.
    writeDecimal(buf, 12, 4, @intCast(@mod(parts.year, 10_000)));
    buf[16] = ' ';
    writeDecimal(buf, 17, 2, parts.hour);
    buf[19] = ':';
    writeDecimal(buf, 20, 2, parts.minute);
    buf[22] = ':';
    writeDecimal(buf, 23, 2, parts.second);
    @memcpy(buf[25..31], " +0000");
}

// ── datetime C API ──────────────────────────────────────────────────────────

/// Bind datetime's C API. Called once from the module-exec slot, before any
/// entry point below can run, so the pointer is published before any thread
/// can read it and no per-call initialisation check is needed.
/// Returns 0 on success, -1 with a pending exception on failure.
pub fn initDatetimeApi() c_int {
    c.PyDateTimeAPI = @ptrCast(@alignCast(c.PyCapsule_Import(c.PyDateTime_CAPSULE_NAME, 0)));
    if (c.PyDateTimeAPI == null) return -1;
    fixed_zone_layout = probeFixedZoneLayout();
    return 0;
}

/// A `datetime.timezone` instance as CPython lays it out
/// (`PyDateTime_TimeZone` in `_datetimemodule.c`): the object header, the
/// offset `timedelta`, the name. `datetime.h` does not publish the struct, so
/// the layout is confirmed against a live zone once, at module init
/// (`probeFixedZoneLayout`), and read only when it matched.
const TimeZoneObject = extern struct {
    ob_base: c.PyObject,
    offset: ?*c.PyObject,
    name: ?*c.PyObject,
};

/// Whether `TimeZoneObject` is this interpreter's `timezone` layout. Written
/// once by `initDatetimeApi`, from the module-exec slot, before any entry point
/// can run on any thread; read-only after.
var fixed_zone_layout: bool = false;

/// Build `timezone(timedelta(hours=5, minutes=30))` and check that the
/// struct's `offset` member is the very timedelta handed to the constructor,
/// which stores its own reference to it. A mismatch leaves the fast path off
/// and every fixed zone is asked through its method, as before.
fn probeFixedZoneLayout() bool {
    const api = c.PyDateTimeAPI.?;
    const delta = api.*.Delta_FromDelta.?(0, 19_800, 0, 1, api.*.DeltaType) orelse {
        c.PyErr_Clear();
        return false;
    };
    defer c.Py_DecRef(delta);
    const zone = api.*.TimeZone_FromTimeZone.?(delta, null) orelse {
        c.PyErr_Clear();
        return false;
    };
    defer c.Py_DecRef(zone);
    if (!isFixedOffsetZone(zone)) return false;
    const view: *const TimeZoneObject = @ptrCast(@alignCast(zone));
    return view.offset == delta;
}

/// The offset of a `datetime.timezone`, in microseconds, read from the zone's
/// own timedelta with no reference taken — or null when `tz` is not one (or
/// the layout was not confirmed).
///
/// `timezone.utcoffset(dt)` answers a new reference to that one timedelta,
/// whatever `dt` is: the offset is fixed. A zone like this is shared — the
/// database driver pins one per whole-minute offset and hands it to every
/// value it decodes — so asking the method from every thread wrote the
/// timedelta's reference count, and the method was found by a name the call
/// builds from a C string, whose lookup queues on a reference count the zone's
/// type shares: `format_datetime(dt, "r")` held at 26 % of the machine's
/// control at 24 threads. Read here, nothing is written.
fn fixedZoneOffsetMicros(tz: *c.PyObject) ?i64 {
    if (!fixed_zone_layout or !isFixedOffsetZone(tz)) return null;
    const view: *const TimeZoneObject = @ptrCast(@alignCast(tz));
    const offset = view.offset orelse return null;
    const delta: *const c.PyDateTime_Delta = @ptrCast(@alignCast(offset));
    return (@as(i64, delta.days) * 86_400 + @as(i64, delta.seconds)) * 1_000_000 +
        @as(i64, delta.microseconds);
}

/// Is `obj` an instance of `t`, allowing a subclass? The exact-type check is
/// first because it answers for every `datetime` and `date` the stdlib builds.
fn isInstanceOf(obj: *c.PyObject, t: *c.PyTypeObject) bool {
    const obj_type = c.Py_TYPE(obj);
    return obj_type == t or c.PyType_IsSubtype(obj_type, t) != 0;
}

/// Read a `datetime.date`'s civil fields.
///
/// CPython packs them into a byte array on the object and exposes the
/// unpacking only as C macros, which do not survive translation into Zig — so
/// this reads the same four bytes the macros read, off the translated struct.
fn dateFields(obj: *c.PyObject) CivilFields {
    const d: *c.PyDateTime_Date = @ptrCast(@alignCast(obj));
    return .{
        .year = (@as(u32, d.data[0]) << 8) | d.data[1],
        .month = d.data[2],
        .day = d.data[3],
    };
}

/// Read a `datetime.datetime`'s civil fields — the same packing, ten bytes
/// wide, with the microsecond held big-endian across the last three.
fn dateTimeFields(obj: *c.PyObject) CivilFields {
    const d: *c.PyDateTime_DateTime = @ptrCast(@alignCast(obj));
    return .{
        .year = (@as(u32, d.data[0]) << 8) | d.data[1],
        .month = d.data[2],
        .day = d.data[3],
        .hour = d.data[4],
        .minute = d.data[5],
        .second = d.data[6],
        .microsecond = (@as(u32, d.data[7]) << 16) |
            (@as(u32, d.data[8]) << 8) |
            @as(u32, d.data[9]),
    };
}

/// The `tzinfo` a datetime carries, or null when it is naive.
///
/// A naive datetime has no `tzinfo` member at all — the object is allocated
/// without it and `hastzinfo` says so — so the flag has to be read before the
/// member, not after.
fn dateTimeTzinfo(obj: *c.PyObject) ?*c.PyObject {
    const d: *c.PyDateTime_DateTime = @ptrCast(@alignCast(obj));
    if (d.hastzinfo == 0) return null;
    const tz = d.tzinfo orelse return null;
    if (py.isNone(tz)) return null;
    return tz;
}

/// The `tzinfo` of `obj` when it is an aware `datetime.datetime` (or a
/// subclass), else null — a date, a time, a naive datetime, anything else.
pub fn awareDatetimeTzinfo(obj: *c.PyObject) ?*c.PyObject {
    if (!isInstanceOf(obj, c.PyDateTimeAPI.?.*.DateTimeType)) return null;
    return dateTimeTzinfo(obj);
}

/// The `tzinfo` of `obj` when it is a `datetime.time` (or a subclass) that
/// carries one, else null. A time's struct has the same `hastzinfo` flag and
/// optional member a datetime's has, read in the same order.
pub fn awareTimeTzinfo(obj: *c.PyObject) ?*c.PyObject {
    if (!isInstanceOf(obj, c.PyDateTimeAPI.?.*.TimeType)) return null;
    const t: *c.PyDateTime_Time = @ptrCast(@alignCast(obj));
    if (t.hastzinfo == 0) return null;
    const tz = t.tzinfo orelse return null;
    if (py.isNone(tz)) return null;
    return tz;
}

/// Is `tz` a `datetime.timezone` — a fixed offset, whose `isoformat()` text
/// reads back as an equal `datetime.timezone`. The class cannot be
/// subclassed, so its type is compared by identity with the type of the
/// module's own UTC instance.
pub fn isFixedOffsetZone(tz: *c.PyObject) bool {
    const utc = c.PyDateTimeAPI.?.*.TimeZone_UTC orelse return false;
    return c.Py_TYPE(tz) == c.Py_TYPE(utc);
}

/// What a datetime says about its offset from UTC.
const Offset = union(enum) {
    /// No tzinfo at all.
    naive,
    /// A tzinfo that declines to state an offset (`utcoffset()` → None).
    unspecified,
    /// A stated offset, in microseconds, signed.
    micros: i64,
};

/// Ask a datetime for its UTC offset. Errors only when a caller-supplied
/// `tzinfo` raises or answers with something that is not a `timedelta`.
///
/// An EXACT datetime's offset is asked of its tzinfo directly
/// (`tzinfoOffset`), which is what `datetime.utcoffset` does inside. Going
/// through the datetime's own method instead cost the whole of CPython's
/// `call_tzinfo_method`, which looks `utcoffset` up by a name it builds from a
/// C string on every call — on the free-threaded build a type-cache miss that
/// queues on the tzinfo's biased reference count, the one shared object every
/// value in a zone carries. A subclass may override `utcoffset`, so it is
/// asked through its own method.
fn readOffset(obj: *c.PyObject) error{Python}!Offset {
    const tz = dateTimeTzinfo(obj) orelse return .naive;
    if (c.Py_TYPE(obj) == c.PyDateTimeAPI.?.*.DateTimeType) return tzinfoOffset(tz, obj);
    const result = c.PyObject_CallMethodNoArgs(obj, pynames.get(.utcoffset)) orelse
        return error.Python;
    defer c.Py_DecRef(result);
    return offsetOf(result);
}

/// `tz.utcoffset(arg)` — `arg` is the datetime, or None for a time — asked by
/// the interned name, with the UTC singleton answered without a call. Refuses
/// what `datetime.utcoffset` refuses: an answer that is not a timedelta or
/// None, and one outside the open 24-hour window.
///
/// The measured ceiling of a `ZoneInfo` zone. Its `utcoffset` answers with a
/// timedelta the zone owns — one object per offset the zone has ever had — and
/// returns a new reference to it, so every thread writing a value in that zone
/// takes and drops a reference on the same object: sampled at twenty-four
/// threads, the zone's own `Py_NewRef` and the shared release here are the
/// two largest self-times of the dump, and the zone's `key` read is under a
/// tenth of theirs, so a per-thread copy of the key would not move the row.
/// Nothing correct
/// avoids the call. `ZoneInfo` exposes no transition table, only this point
/// query, and nothing bounds how close two transitions may lie (New York's
/// 1883 change was at 12:03:58 local), so no window of instants learned from
/// answers can be proved to hold one offset; a cache of exact
/// (zone, wall time, fold) answers is correct but a page of distinct
/// timestamps never hits it; and pinning the zone's timedeltas would leak them
/// for every zone that is dropped (`ZoneInfo.no_cache`, `clear_cache`), which
/// the process does not bound. A fixed-offset `datetime.timezone` shares
/// nothing and scales.
fn tzinfoOffset(tz: *c.PyObject, arg: *c.PyObject) error{Python}!Offset {
    if (c.PyDateTimeAPI.?.*.TimeZone_UTC) |utc| {
        if (tz == utc) return .{ .micros = 0 };
    }
    // A fixed offset is answered from the zone itself; `timezone()` refuses
    // one outside the 24-hour window at construction, so no check is due.
    if (fixedZoneOffsetMicros(tz)) |us| return .{ .micros = us };
    const result = c.PyObject_CallMethodOneArg(tz, pynames.get(.utcoffset), arg) orelse
        return error.Python;
    defer c.Py_DecRef(result);
    const offset = try offsetOf(result);
    switch (offset) {
        .micros => |us| if (us <= -DAY_MICROS or us >= DAY_MICROS) {
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "offset must be a timedelta strictly between -timedelta(hours=24) and timedelta(hours=24), not %R.",
                result,
            );
            return error.Python;
        },
        else => {},
    }
    return offset;
}

const DAY_MICROS: i64 = 86_400 * 1_000_000;

/// The offset a `utcoffset()` answer states.
fn offsetOf(result: *c.PyObject) error{Python}!Offset {
    if (py.isNone(result)) return .unspecified;
    const api = c.PyDateTimeAPI.?;
    if (!isInstanceOf(result, api.*.DeltaType)) {
        c.PyErr_SetString(
            c.PyExc_TypeError,
            "utcoffset() must return a timedelta or None",
        );
        return error.Python;
    }
    const delta: *c.PyDateTime_Delta = @ptrCast(@alignCast(result));
    // A timedelta normalises to a possibly-negative day count with a
    // non-negative seconds and microseconds remainder, so the signed total is
    // the straight sum rather than a sign applied to three magnitudes.
    return .{ .micros = (@as(i64, delta.days) * 86_400 + @as(i64, delta.seconds)) *
        1_000_000 + @as(i64, delta.microseconds) };
}

/// Which of the three ISO-formatted classes `obj` is an instance of, a
/// subclass included. A `datetime` is a `date` subclass, so it is asked first.
pub const IsoKind = enum { datetime, date, time };

pub fn isoKind(obj: *c.PyObject) ?IsoKind {
    const api = c.PyDateTimeAPI.?;
    if (isInstanceOf(obj, api.*.DateTimeType)) return .datetime;
    if (isInstanceOf(obj, api.*.DateType)) return .date;
    if (isInstanceOf(obj, api.*.TimeType)) return .time;
    return null;
}

/// Is `obj` exactly a `datetime`, `date` or `time` — the values
/// `isoformatNative` writes. Three pointer compares; a subclass is not one.
pub fn isExactIsoType(obj: *c.PyObject) bool {
    const api = c.PyDateTimeAPI.?;
    const t = c.Py_TYPE(obj);
    return t == api.*.DateTimeType or t == api.*.DateType or t == api.*.TimeType;
}

/// Widest `isoformatNative` output: a datetime's `YYYY-MM-DDTHH:MM:SS.ffffff`
/// (26) and the widest offset (16).
pub const ISOFORMAT_MAX: usize = 26 + OFFSET_MAX;

/// `o.isoformat()` for an EXACT `datetime`, `date` or `time`, written here
/// with no call into the object: byte for byte what CPython writes — the
/// four-digit year, the `T` separator, a `.ffffff` fraction only when the
/// microsecond is non-zero, and the offset in `formatOffset`'s form (which is
/// `isoformat`'s own widening) when the tzinfo states one.
///
/// Why not call it: `datetime.isoformat` formats through libc `sprintf`, which
/// takes the process-wide locale lock on every number it writes, and for an
/// aware value asks its tzinfo for the offset by a name built per call. A
/// payload of datetimes ran at 12 % of the machine's control across
/// twenty-four threads, every thread queued on one of those two locks.
///
/// Null — with no exception pending — for anything else: a subclass (whose
/// `isoformat` may be its own), or a tzinfo whose `utcoffset` raised or
/// answered out of range, which the caller then asks the object itself about
/// so the answer, refusal included, is the one it always was.
pub fn isoformatNative(obj: *c.PyObject, buf: *[ISOFORMAT_MAX]u8) ?[]const u8 {
    const api = c.PyDateTimeAPI.?;
    const t = c.Py_TYPE(obj);
    if (t == api.*.DateType) {
        formatCivilDate(buf, dateFields(obj));
        return buf[0..10];
    }
    var len: usize = 0;
    var micro: u32 = 0;
    var offset: Offset = .naive;
    if (t == api.*.DateTimeType) {
        const f = dateTimeFields(obj);
        formatCivilDateTime(buf, f);
        len = CIVIL_LEN;
        micro = f.microsecond;
        if (dateTimeTzinfo(obj)) |tz| {
            offset = tzinfoOffset(tz, obj) catch {
                c.PyErr_Clear();
                return null;
            };
        }
    } else if (t == api.*.TimeType) {
        const tm: *c.PyDateTime_Time = @ptrCast(@alignCast(obj));
        writeDecimal(buf, 0, 2, tm.data[0]);
        buf[2] = ':';
        writeDecimal(buf, 3, 2, tm.data[1]);
        buf[5] = ':';
        writeDecimal(buf, 6, 2, tm.data[2]);
        len = 8;
        micro = (@as(u32, tm.data[3]) << 16) | (@as(u32, tm.data[4]) << 8) | @as(u32, tm.data[5]);
        // A time's offset is asked with None: it has no date to ask about.
        if (tm.hastzinfo != 0) {
            if (tm.tzinfo) |tz| {
                if (!py.isNone(tz)) {
                    offset = tzinfoOffset(tz, py.borrowedNone()) catch {
                        c.PyErr_Clear();
                        return null;
                    };
                }
            }
        }
    } else return null;
    if (micro != 0) {
        buf[len] = '.';
        writeDecimal(buf, len + 1, 6, micro);
        len += 7;
    }
    switch (offset) {
        .naive, .unspecified => {},
        .micros => |us| len += formatOffset(buf[len..], us),
    }
    return buf[0..len];
}

/// Longest `strftime` spec `strftimeNative` writes; a longer one is left to
/// CPython. A log format's or a date filter's spec is a handful of directives.
pub const STRFTIME_SPEC_MAX: usize = 64;
/// Most bytes one spec byte can write: `%z` with a microsecond offset writes
/// `+HHMMSS.ffffff` (14) for two spec bytes, a full name at most nine, a
/// literal one.
const STRFTIME_BYTES_PER_SPEC_BYTE: usize = 7;
/// Widest `strftimeNative` output: at most seven bytes per spec byte.
pub const STRFTIME_OUT_MAX: usize = STRFTIME_SPEC_MAX * STRFTIME_BYTES_PER_SPEC_BYTE;

// bounded: seven day names written out in full at compile time, indexed only by a weekday the
// civil-date maths produces in [0, 6] (0 = Sunday, as WEEKDAY_NAMES).
const WEEKDAY_FULL_NAMES = [_][]const u8{
    "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
};
// bounded: twelve month names written out in full at compile time, indexed only by a month a
// datetime holds, in [1, 12].
const MONTH_FULL_NAMES = [_][]const u8{
    "January", "February", "March",     "April",   "May",      "June",
    "July",    "August",   "September", "October", "November", "December",
};

/// `offset` as `strftime`'s `%z` writes it: `±HHMM`, widened to `±HHMMSS`
/// when the offset has a seconds part and `±HHMMSS.ffffff` when it has a
/// microsecond part — CPython's `format_utcoffset` with no separator. The sign
/// is taken first and the magnitude formatted from the absolute value, as
/// CPython negates a negative offset before splitting it. Returns the byte
/// count written at the start of `buf` (at most 14).
fn formatOffsetCompact(buf: []u8, total_us: i64) usize {
    buf[0] = if (total_us < 0) '-' else '+';
    // bounded: @abs(i64) is 0..2^63, which a u64 holds exactly.
    const abs_us: u64 = @abs(total_us);
    writeDecimal(buf, 1, 2, abs_us / 3_600_000_000);
    const rem_hours = abs_us % 3_600_000_000;
    writeDecimal(buf, 3, 2, rem_hours / 60_000_000);
    const rem_minutes = rem_hours % 60_000_000;
    const seconds = rem_minutes / 1_000_000;
    const micros = rem_minutes % 1_000_000;
    if (seconds == 0 and micros == 0) return 5;
    writeDecimal(buf, 5, 2, seconds);
    if (micros == 0) return 7;
    buf[7] = '.';
    writeDecimal(buf, 8, 6, micros);
    return 14;
}

/// `format(value, spec)` — `value.strftime(spec)` — for an EXACT `datetime`
/// (aware or naive) or `date`, whose spec uses only the directives below,
/// written here with no call into the object:
///
///   numeric  `%Y %m %d %H %I %M %S %f %y %j %w`
///   names    `%a %A %b %B %p` — the C locale's English names, which is what
///            `strftime` writes in a process that never sets `LC_TIME` (the
///            interpreter sets only `LC_CTYPE` at startup, and the platform
///            renders localised dates through its own i18n, never libc's)
///   offset   `%z` — `±HHMM[SS[.ffffff]]` from the tzinfo's `utcoffset`,
///            empty for a naive datetime, a tzinfo that states none, or a date
///   `%%`
///
/// A date renders its time fields as zero, as `date.strftime` does.
///
/// Why: `strftime` builds a time tuple, looks `time.strftime` up through the
/// import system and runs libc `strftime` — per call, on objects every thread
/// shares. A log line's timestamp rendered on twenty-four threads that way
/// measured 3 % of the machine's control, and a date filter or a relative day
/// in a template is the same call per rendered value.
///
/// Null — nothing pending — for anything else: a subclass (whose
/// `__format__` may be its own), a year outside 1000..9999 (whose `%Y`
/// padding is platform-dependent), a spec longer than `STRFTIME_SPEC_MAX`, a
/// trailing `%`, any other directive (`%Z` included — a zone NAME is the
/// tzinfo's to answer), or a tzinfo whose `utcoffset` raised or answered out
/// of range for `%z`. The caller then asks the object itself, so every other
/// spec answers — or refuses — as it always did.
// bounded: a spec longer than STRFTIME_SPEC_MAX is refused before any byte is written, and each
// spec byte writes at most STRFTIME_BYTES_PER_SPEC_BYTE (a two-byte directive writes at most
// fourteen), so the output never passes STRFTIME_OUT_MAX.
pub fn strftimeNative(obj: *c.PyObject, spec: []const u8, buf: *[STRFTIME_OUT_MAX]u8) ?[]const u8 {
    const api = c.PyDateTimeAPI.?;
    const t = c.Py_TYPE(obj);
    const is_datetime = t == api.*.DateTimeType;
    if (!is_datetime and t != api.*.DateType) return null;
    if (spec.len > STRFTIME_SPEC_MAX) return null;
    const f = if (is_datetime) dateTimeFields(obj) else dateFields(obj);
    if (f.year < 1000 or f.year > 9999) return null;
    const days = daysFromCivil(f.year, f.month, f.day);
    // bounded: @mod by 7 is 0..6; 1970-01-01 was a Thursday, hence the +4 (0 = Sunday).
    const weekday: usize = @intCast(@mod(days + 4, 7));
    var out: usize = 0;
    var i: usize = 0;
    while (i < spec.len) {
        const ch = spec[i];
        if (ch != '%') {
            // bounded: out <= 7 * i <= 7 * STRFTIME_SPEC_MAX - 1 here (one byte per literal,
            // at most fourteen per two-byte directive), inside STRFTIME_OUT_MAX.
            buf[out] = ch;
            out += 1;
            i += 1;
            continue;
        }
        if (i + 1 >= spec.len) return null;
        switch (spec[i + 1]) {
            'Y' => {
                writeDecimal(buf, out, 4, f.year);
                out += 4;
            },
            'y' => {
                writeDecimal(buf, out, 2, f.year % 100);
                out += 2;
            },
            'm' => {
                writeDecimal(buf, out, 2, f.month);
                out += 2;
            },
            'd' => {
                writeDecimal(buf, out, 2, f.day);
                out += 2;
            },
            'H' => {
                writeDecimal(buf, out, 2, f.hour);
                out += 2;
            },
            'I' => {
                const twelve: u8 = if (f.hour % 12 == 0) 12 else f.hour % 12;
                writeDecimal(buf, out, 2, twelve);
                out += 2;
            },
            'M' => {
                writeDecimal(buf, out, 2, f.minute);
                out += 2;
            },
            'S' => {
                writeDecimal(buf, out, 2, f.second);
                out += 2;
            },
            'f' => {
                writeDecimal(buf, out, 6, f.microsecond);
                out += 6;
            },
            'j' => {
                const ordinal = days - daysFromCivil(f.year, 1, 1) + 1;
                // checked: a day of a year is 1..366, non-negative and three digits wide.
                writeDecimal(buf, out, 3, @intCast(ordinal));
                out += 3;
            },
            'w' => {
                writeDecimal(buf, out, 1, weekday);
                out += 1;
            },
            'a' => {
                @memcpy(buf[out .. out + 3], &WEEKDAY_NAMES[weekday]);
                out += 3;
            },
            'A' => {
                const name = WEEKDAY_FULL_NAMES[weekday];
                @memcpy(buf[out .. out + name.len], name);
                out += name.len;
            },
            'b' => {
                @memcpy(buf[out .. out + 3], &MONTH_NAMES[f.month - 1]);
                out += 3;
            },
            'B' => {
                const name = MONTH_FULL_NAMES[f.month - 1];
                @memcpy(buf[out .. out + name.len], name);
                out += name.len;
            },
            'p' => {
                @memcpy(buf[out .. out + 2], if (f.hour < 12) "AM" else "PM");
                out += 2;
            },
            'z' => {
                if (is_datetime) {
                    if (dateTimeTzinfo(obj)) |tz| {
                        const offset = tzinfoOffset(tz, obj) catch {
                            c.PyErr_Clear();
                            return null;
                        };
                        switch (offset) {
                            .naive, .unspecified => {},
                            .micros => |us| out += formatOffsetCompact(buf[out..], us),
                        }
                    }
                }
            },
            '%' => {
                buf[out] = '%';
                out += 1;
            },
            else => return null,
        }
        i += 2;
    }
    return buf[0..out];
}

/// Epoch microseconds for a set of civil fields read as UTC.
fn microsFromCivilFields(f: CivilFields) i64 {
    const day_seconds = @as(i64, f.hour) * 3_600 +
        @as(i64, f.minute) * 60 +
        @as(i64, f.second);
    return (daysFromCivil(f.year, f.month, f.day) * 86_400 + day_seconds) *
        1_000_000 + @as(i64, f.microsecond);
}

/// A datetime's instant as UTC calendar fields, shifting by whatever offset it
/// states. A datetime that states none — naive, or a `tzinfo` that answers
/// None — is read as UTC, which is the reading both feed renderers already
/// applied to a naive value and the only one that lets a single odd entry
/// render instead of aborting the whole feed.
fn utcPartsOfDateTime(obj: *c.PyObject) error{Python}!UtcParts {
    const fields = dateTimeFields(obj);
    const offset_us: i64 = switch (try readOffset(obj)) {
        .naive, .unspecified => 0,
        .micros => |us| us,
    };
    const parts = partsFromMicros(microsFromCivilFields(fields) - offset_us);
    // Shifting an instant within one offset of either end of the calendar
    // lands outside the years a four-digit field can state. Both formats here
    // are fixed-width, so the alternative to refusing is emitting a date that
    // parses and is wrong — year 10000 rendered as 0000. Refuse: a feed that
    // fails loudly on an unrepresentable entry is recoverable, one that
    // publishes the year zero is not.
    if (parts.year < 1 or parts.year > 9999) {
        c.PyErr_SetString(
            c.PyExc_ValueError,
            "UTC instant falls outside year 1-9999 and cannot be rendered",
        );
        return error.Python;
    }
    return parts;
}

/// Longest ISO 8601 duration `formatIsoDuration` writes: a timedelta's
/// magnitude is below 10**9 days, so `-P999999999DT23H59M59.999999S` (29
/// bytes) is the widest form.
pub const DURATION_MAX: usize = 32;

/// A timedelta as its ISO 8601 duration — the JSON form of a model's timedelta
/// field, byte-identical to `format_duration` in
/// `hyperdjango/validation/core/coercion.py`. Days, then a `T` part with only
/// the non-zero hours, minutes and seconds; the fraction is the microseconds
/// with trailing zeros dropped; zero is `PT0S`; a negative value is `-` plus
/// the duration of its magnitude. Exact to the microsecond, and no years or
/// months, whose length a reader would have to guess.
///
/// The inputs are a timedelta's normalised fields (`days` signed, `seconds`
/// 0..86399, `micros` 0..999999); the magnitude is computed in i128 because
/// 10**9 days of microseconds passes i64.
pub fn formatIsoDuration(days: i64, seconds: i64, micros: i64, buf: *[DURATION_MAX]u8) []const u8 {
    const total: i128 = (@as(i128, days) * 86_400 + seconds) * 1_000_000 + micros;
    // bounded: the absolute value of an i128 built from three i64 fields far
    // inside the i128 range is non-negative and fits u128.
    const magnitude: u128 = @intCast(if (total < 0) -total else total);
    // bounded: a remainder modulo 1_000_000 is below 10**6.
    const us: u64 = @intCast(magnitude % 1_000_000);
    const all_seconds: u128 = magnitude / 1_000_000;
    const d: u128 = all_seconds / 86_400;
    // bounded: a remainder modulo 86_400 is below 86_400.
    const in_day: u64 = @intCast(all_seconds % 86_400);
    const h = in_day / 3_600;
    const m = (in_day % 3_600) / 60;
    const s = in_day % 60;

    var out = DurationWriter{ .buf = buf };
    if (total < 0) out.put("-", .{});
    out.put("P", .{});
    if (d != 0) out.put("{d}D", .{d});
    if (in_day != 0 or us != 0) {
        out.put("T", .{});
        if (h != 0) out.put("{d}H", .{h});
        if (m != 0) out.put("{d}M", .{m});
        if (s != 0 or us != 0) {
            out.put("{d}", .{s});
            if (us != 0) {
                // The six fraction digits without their trailing zeros: `us`
                // is non-zero, so at least one digit is kept.
                // bounded: six digits, the width of a microsecond count below 10**6.
                var frac: [6]u8 = undefined;
                var rest: u64 = us;
                var i: usize = 6;
                while (i > 0) {
                    i -= 1;
                    // bounded: a remainder modulo 10 is one decimal digit.
                    frac[i] = '0' + @as(u8, @intCast(rest % 10));
                    rest /= 10;
                }
                var n: usize = 6;
                while (frac[n - 1] == '0') n -= 1;
                out.put(".{s}", .{frac[0..n]});
            }
            out.put("S", .{});
        }
    } else if (d == 0) {
        out.put("T0S", .{});
    }
    return buf[0..out.len];
}

/// Appends into the fixed duration buffer.
const DurationWriter = struct {
    buf: *[DURATION_MAX]u8,
    len: usize = 0,

    fn put(self: *DurationWriter, comptime fmt: []const u8, args: anytype) void {
        // bounded: DURATION_MAX is above the widest duration the fields of a
        // timedelta can produce (documented on the constant), so no write here
        // can reach the end of the buffer; bufPrint would refuse rather than
        // overrun in any case.
        const written = std.mem.print(self.buf[self.len..], fmt, args) catch unreachable;
        self.len += written.len;
    }
};

/// Is `obj` a `datetime.timedelta` (or a subclass)? The datetime C API is bound
/// before any entry point can run (`initDatetimeApi`).
pub fn isTimedelta(obj: *c.PyObject) bool {
    return isInstanceOf(obj, c.PyDateTimeAPI.?.*.DeltaType);
}

/// Write a timedelta's ISO 8601 duration into `buf`.
pub fn timedeltaIsoDuration(obj: *c.PyObject, buf: *[DURATION_MAX]u8) []const u8 {
    const delta: *c.PyDateTime_Delta = @ptrCast(@alignCast(obj));
    return formatIsoDuration(delta.days, delta.seconds, delta.microseconds, buf);
}

/// Build a tz-aware UTC `datetime.datetime` from already-computed fields.
fn buildDatetime(parts: UtcParts) ?*c.PyObject {
    const api = c.PyDateTimeAPI.?;
    // Every field here is narrowed into the c_int the datetime C API takes,
    // and every one of them is bounded by how it was produced rather than by
    // anything checked here. Both callers build `parts` from
    // `partsFromNanos`, whose input is an i64 NANOSECOND count: that reaches
    // years 1678..2262, which a 32-bit c_int holds with four orders of
    // magnitude to spare. The rest come out of `partsFromMicros` already
    // narrowed by the calendar arithmetic above.
    return api.*.DateTime_FromDateAndTime.?(
        @intCast(parts.year), // bounded: i64 nanoseconds span years 1678..2262
        @intCast(parts.month), // bounded: u8 1..12 from civilFromDays
        @intCast(parts.day), // bounded: u8 1..31 from civilFromDays
        @intCast(parts.hour), // bounded: u8 0..23 from partsFromMicros
        @intCast(parts.minute), // bounded: u8 0..59 from partsFromMicros
        @intCast(parts.second), // bounded: u8 0..59 from partsFromMicros
        @intCast(parts.microsecond), // bounded: u32 0..999_999 from partsFromMicros
        api.*.TimeZone_UTC,
        api.*.DateTimeType,
    );
}

// ── Python entry points ─────────────────────────────────────────────────────

/// `_time_realtime_ns()` → int epoch nanoseconds.
pub fn time_realtime_ns(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromLongLong(realtimeNanos());
}

/// `_time_unix_seconds()` → float epoch seconds, `time.time()`'s shape, read
/// on the same clock as `_time_realtime_ns` (the test offset included). For a
/// caller that holds its clock as a function reference and calls it per
/// operation — a cache's TTL, a log file's rotation — one C call, as
/// `time.time` was.
pub fn time_unix_seconds(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyFloat_FromDouble(@as(f64, @floatFromInt(realtimeNanos())) / 1_000_000_000.0);
}

/// `_time_monotonic_ns()` → int monotonic nanoseconds.
pub fn time_monotonic_ns(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromLongLong(monotonicNanos());
}

/// `_time_utc_datetime()` → `datetime.datetime` for now, `tzinfo=UTC`.
/// The replacement for `datetime.now(UTC)` on any path that runs per request,
/// per row, or per task.
pub fn time_utc_datetime(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return buildDatetime(partsFromNanos(realtimeNanos()));
}

/// `_time_utc_datetime_from_ns(ns)` → `datetime.datetime`, `tzinfo=UTC`.
/// The replacement for `datetime.fromtimestamp(x, UTC)`; takes nanoseconds so
/// the conversion is exact rather than routed through a float.
pub fn time_utc_datetime_from_ns(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const nanos = c.PyLong_AsLongLong(arg);
    if (nanos == -1 and c.PyErr_Occurred() != null) return null;
    return buildDatetime(partsFromNanos(nanos));
}

/// `_time_utc_parts()` → `(year, month, day, hour, minute, second, microsecond)`.
pub fn time_utc_parts(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const parts = partsFromNanos(realtimeNanos());
    return c.Py_BuildValue(
        "(iiiiiii)",
        @as(c_int, @intCast(parts.year)),
        @as(c_int, parts.month),
        @as(c_int, parts.day),
        @as(c_int, parts.hour),
        @as(c_int, parts.minute),
        @as(c_int, parts.second),
        @as(c_int, @intCast(parts.microsecond)),
    );
}

/// `_time_format_iso(ns)` → `str`, ISO 8601 UTC with six fraction digits.
pub fn time_format_iso(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const nanos = c.PyLong_AsLongLong(arg);
    if (nanos == -1 and c.PyErr_Occurred() != null) return null;
    // bounded: ISO_LEN is the exact width of the ISO 8601 form this writes, and formatIso fills
    // precisely that many bytes.
    var buf: [ISO_LEN]u8 = undefined;
    formatIso(partsFromNanos(nanos), &buf);
    return c.PyUnicode_FromStringAndSize(&buf, ISO_LEN);
}

/// `_time_format_w3c(obj)` → `str`, a sitemap `<lastmod>` value.
///
/// A `datetime` renders as `YYYY-MM-DDTHH:MM:SS` followed by its own offset in
/// the profile's `+hh:mm` form — the fields are NOT shifted to UTC, because a
/// sitemap's W3C datetime states an instant with its zone and re-basing it
/// would change the string for no reader's benefit. A naive datetime is read
/// as UTC and takes `+00:00`; the pathological case of a `tzinfo` that
/// declines to state an offset takes no suffix, which is the only reading of
/// an unstated zone the profile leaves open. A plain `date` renders as
/// `YYYY-MM-DD`, the profile's shortest complete form.
///
/// The whole string is what `datetime.isoformat(timespec="seconds")` produces,
/// which is the profile's grammar wherever the profile can express the value.
pub fn time_format_w3c(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const obj = arg.?;
    const api = c.PyDateTimeAPI.?;
    // bounded: W3C_MAX is the civil part plus the widest offset the profile can express, which
    // is the widest output this function has.
    var buf: [W3C_MAX]u8 = undefined;
    // datetime first: it is a subclass of date, so the order decides which
    // branch a datetime takes.
    if (isInstanceOf(obj, api.*.DateTimeType)) {
        formatCivilDateTime(&buf, dateTimeFields(obj));
        const offset = readOffset(obj) catch return null;
        const len = CIVIL_LEN + switch (offset) {
            .naive => formatOffset(buf[CIVIL_LEN..], 0),
            .unspecified => 0,
            .micros => |us| formatOffset(buf[CIVIL_LEN..], us),
        };
        // checked: len is CIVIL_LEN plus what formatOffset wrote, and formatOffset returns at
        // most OFFSET_MAX - so it is at most W3C_MAX, the size of buf.
        return c.PyUnicode_FromStringAndSize(&buf, @intCast(len));
    }
    if (isInstanceOf(obj, api.*.DateType)) {
        formatCivilDate(&buf, dateFields(obj));
        return c.PyUnicode_FromStringAndSize(&buf, 10);
    }
    c.PyErr_SetString(
        c.PyExc_TypeError,
        "lastmod must be a datetime.date or datetime.datetime",
    );
    return null;
}

/// `_time_format_rfc3339(dt)` → `str`, `YYYY-MM-DDTHH:MM:SSZ` in UTC.
/// The Atom 1.0 date form. Any sub-second part is dropped, not rounded.
pub fn time_format_rfc3339(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const obj = arg.?;
    if (!isInstanceOf(obj, c.PyDateTimeAPI.?.*.DateTimeType)) {
        c.PyErr_SetString(c.PyExc_TypeError, "expected a datetime.datetime");
        return null;
    }
    const parts = utcPartsOfDateTime(obj) catch return null;
    // bounded: RFC3339_LEN is the exact width of the form formatRfc3339 writes.
    var buf: [RFC3339_LEN]u8 = undefined;
    formatRfc3339(parts, &buf);
    return c.PyUnicode_FromStringAndSize(&buf, RFC3339_LEN);
}

/// `_time_format_rfc822(dt)` → `str`, `Www, DD Mmm YYYY HH:MM:SS +0000` in UTC.
/// The RSS 2.0 date form.
pub fn time_format_rfc822(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const obj = arg.?;
    if (!isInstanceOf(obj, c.PyDateTimeAPI.?.*.DateTimeType)) {
        c.PyErr_SetString(c.PyExc_TypeError, "expected a datetime.datetime");
        return null;
    }
    const parts = utcPartsOfDateTime(obj) catch return null;
    // bounded: RFC822_LEN is the exact width of the form formatRfc822 writes.
    var buf: [RFC822_LEN]u8 = undefined;
    formatRfc822(parts, &buf);
    return c.PyUnicode_FromStringAndSize(&buf, RFC822_LEN);
}

/// `_time_format_http(ns)` → `str`, the RFC 7231 `Date:` header form.
pub fn time_format_http(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const nanos = c.PyLong_AsLongLong(arg);
    if (nanos == -1 and c.PyErr_Occurred() != null) return null;
    // bounded: HTTP_LEN is the exact width of an RFC 7231 Date header value, which is a fixed-
    // width grammar.
    var buf: [HTTP_LEN]u8 = undefined;
    formatHttp(partsFromNanos(nanos), &buf);
    return c.PyUnicode_FromStringAndSize(&buf, HTTP_LEN);
}

/// `_time_strftime(value, spec)` → `format(value, spec)` as a str, or None
/// when `strftimeNative` does not write that value or that spec, in which case
/// the caller formats it through the object (`hyperdjango.timeformat`, and the
/// logging package's time fields).
pub fn time_strftime(_: ?*c.PyObject, args: [*]?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (nargs != 2) {
        py.setTypeError("_time_strftime takes (value, spec)", .{});
        return null;
    }
    // checked: nargs was tested for exactly two a few lines above, so both indices are present.
    const value = args[0].?;
    // checked: as above — index 1 of a two-argument vectorcall array.
    const spec_obj = args[1].?;
    if (c.PyUnicode_Check(spec_obj) == 0) {
        py.setTypeError("_time_strftime spec must be str", .{});
        return null;
    }
    var spec_len: c.Py_ssize_t = 0;
    const spec_ptr = c.PyUnicode_AsUTF8AndSize(spec_obj, &spec_len) orelse return null;
    // checked: the pointer and the length came together out of one PyUnicode_AsUTF8AndSize call,
    // which fails rather than returning a pointer that does not cover its length; the length is a
    // non-negative Py_ssize_t, so the cast to usize is exact.
    const spec = spec_ptr[0..@intCast(spec_len)];
    // bounded: strftimeNative writes at most STRFTIME_OUT_MAX bytes — seven per spec byte, and it
    // refuses a spec longer than STRFTIME_SPEC_MAX before writing any.
    var buf: [STRFTIME_OUT_MAX]u8 = undefined;
    const text = strftimeNative(value, spec, &buf) orelse return py.pyNone();
    return py.newString(text);
}

/// `_time_local_today()` → `date.today()`: the local date of now, from the
/// once-a-second local time (`localNow`) — the same `localtime_r` answer
/// `date.today()` computes, recomputed when the second rolls rather than per
/// call. Raises OSError when libc cannot convert the time, as `date.today()`
/// does.
pub fn time_local_today(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const tm = localNow() orelse {
        _ = c.PyErr_SetFromErrno(c.PyExc_OSError);
        return null;
    };
    const api = c.PyDateTimeAPI.?;
    // checked: localtime_r fills tm_year as years since 1900 and tm_mon as
    // 0..11 for any time_t it converts, and tm_mday as 1..31; the date
    // constructor refuses a year outside 1..9999 with its own ValueError, as
    // date.today() does.
    return api.*.Date_FromDate.?(tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, api.*.DateType);
}

/// `_time_utcoffset_us(dt)` → the datetime's UTC offset in microseconds, or
/// None when it is naive or its tzinfo states no offset — `dt.utcoffset()`
/// as an int, asked the way the native formatters ask it (`readOffset`): a
/// fixed-offset zone read from the zone with nothing written, UTC answered
/// without a call, any other tzinfo asked through its method, with its
/// refusals. TypeError for anything that is not a datetime.
pub fn time_utcoffset_us(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // checked: METH_O always passes its one argument.
    const obj = arg.?;
    if (!isInstanceOf(obj, c.PyDateTimeAPI.?.*.DateTimeType)) {
        py.setTypeError("_time_utcoffset_us expects a datetime", .{});
        return null;
    }
    const offset = readOffset(obj) catch return null;
    return switch (offset) {
        .naive, .unspecified => py.pyNone(),
        .micros => |us| c.PyLong_FromLongLong(us),
    };
}

// ── Tests ───────────────────────────────────────────────────────────────────

const testing = std.testing;

test "civil date round trip across four centuries" {
    // Every day from 1600-01-01 to 2400-01-01 — 800 years, which covers every
    // position in the 400-year era cycle twice and every leap rule with it.
    var days = daysFromCivil(1600, 1, 1);
    const end = daysFromCivil(2400, 1, 1);
    while (days <= end) : (days += 1) {
        const date = civilFromDays(days);
        try testing.expectEqual(days, daysFromCivil(date.year, date.month, date.day));
    }
}

test "epoch boundary and the day either side of it" {
    try testing.expectEqual(@as(i64, 0), daysFromCivil(1970, 1, 1));
    const epoch = civilFromDays(0);
    try testing.expectEqual(@as(i64, 1970), epoch.year);
    try testing.expectEqual(@as(u8, 1), epoch.month);
    try testing.expectEqual(@as(u8, 1), epoch.day);

    const before = civilFromDays(-1);
    try testing.expectEqual(@as(i64, 1969), before.year);
    try testing.expectEqual(@as(u8, 12), before.month);
    try testing.expectEqual(@as(u8, 31), before.day);

    const after = civilFromDays(1);
    try testing.expectEqual(@as(i64, 1970), after.year);
    try testing.expectEqual(@as(u8, 1), after.month);
    try testing.expectEqual(@as(u8, 2), after.day);
}

test "leap rules: 2000 is a leap year, 1900 and 2100 are not" {
    // 2000 divides by 400, so February has 29 days.
    const feb29_2000 = civilFromDays(daysFromCivil(2000, 2, 29));
    try testing.expectEqual(@as(u8, 2), feb29_2000.month);
    try testing.expectEqual(@as(u8, 29), feb29_2000.day);
    // One day past 1900-02-28 must be March, not a 29th: 1900 divides by 100
    // but not 400. Same for 2100, which is the century boundary a naive
    // "divisible by four" rule gets wrong and which is inside the lifetime of
    // data this platform will store.
    try testing.expectEqual(
        daysFromCivil(1900, 3, 1),
        daysFromCivil(1900, 2, 28) + 1,
    );
    try testing.expectEqual(
        daysFromCivil(2100, 3, 1),
        daysFromCivil(2100, 2, 28) + 1,
    );
    // And 2104 IS a leap year, so the same arithmetic must give the 29th.
    try testing.expectEqual(
        daysFromCivil(2104, 2, 29),
        daysFromCivil(2104, 2, 28) + 1,
    );
}

test "parts from nanos: known instants, including before the epoch" {
    const epoch = partsFromNanos(0);
    try testing.expectEqual(@as(i64, 1970), epoch.year);
    try testing.expectEqual(@as(u8, 1), epoch.month);
    try testing.expectEqual(@as(u8, 1), epoch.day);
    try testing.expectEqual(@as(u8, 0), epoch.hour);
    try testing.expectEqual(@as(u32, 0), epoch.microsecond);
    try testing.expectEqual(@as(u8, 4), epoch.weekday); // Thursday

    // 2026-03-23T14:30:45.123456Z
    const known = partsFromNanos(
        (daysFromCivil(2026, 3, 23) * 86_400 + 14 * 3_600 + 30 * 60 + 45) * 1_000_000_000 + 123_456_000,
    );
    try testing.expectEqual(@as(i64, 2026), known.year);
    try testing.expectEqual(@as(u8, 3), known.month);
    try testing.expectEqual(@as(u8, 23), known.day);
    try testing.expectEqual(@as(u8, 14), known.hour);
    try testing.expectEqual(@as(u8, 30), known.minute);
    try testing.expectEqual(@as(u8, 45), known.second);
    try testing.expectEqual(@as(u32, 123_456), known.microsecond);

    // One nanosecond before the epoch floors onto the previous day with a
    // positive time of day — the property that keeps negative timestamps
    // matching Python's floored integer division.
    const just_before = partsFromNanos(-1);
    try testing.expectEqual(@as(i64, 1969), just_before.year);
    try testing.expectEqual(@as(u8, 12), just_before.month);
    try testing.expectEqual(@as(u8, 31), just_before.day);
    try testing.expectEqual(@as(u8, 23), just_before.hour);
    try testing.expectEqual(@as(u8, 59), just_before.minute);
    try testing.expectEqual(@as(u8, 59), just_before.second);
    try testing.expectEqual(@as(u32, 999_999), just_before.microsecond);
}

test "weekday tracks seven consecutive days" {
    // 2026-03-23 is a Monday.
    const base = daysFromCivil(2026, 3, 23) * 86_400 * 1_000_000_000;
    const expected = [_]u8{ 1, 2, 3, 4, 5, 6, 0 };
    for (expected, 0..) |want, offset| {
        const parts = partsFromNanos(base + @as(i64, @intCast(offset)) * 86_400 * 1_000_000_000);
        try testing.expectEqual(want, parts.weekday);
    }
}

test "iso duration forms of a timedelta's fields" {
    var buf: [DURATION_MAX]u8 = undefined;
    try std.testing.expectEqualStrings("PT0S", formatIsoDuration(0, 0, 0, &buf));
    try std.testing.expectEqualStrings("P1DT0.000001S", formatIsoDuration(1, 0, 1, &buf));
    // timedelta(microseconds=-1) normalises to days=-1, 86399 s, 999999 µs.
    try std.testing.expectEqualStrings("-PT0.000001S", formatIsoDuration(-1, 86_399, 999_999, &buf));
    // timedelta(days=-1, seconds=1): a magnitude of 86399 seconds.
    try std.testing.expectEqualStrings("-PT23H59M59S", formatIsoDuration(-1, 1, 0, &buf));
    try std.testing.expectEqualStrings("PT1H0.5S", formatIsoDuration(0, 3_600, 500_000, &buf));
    try std.testing.expectEqualStrings("P2D", formatIsoDuration(2, 0, 0, &buf));
    // timedelta.max and timedelta.min: the widest forms, past the i64 range.
    try std.testing.expectEqualStrings(
        "P999999999DT23H59M59.999999S",
        formatIsoDuration(999_999_999, 86_399, 999_999, &buf),
    );
    try std.testing.expectEqualStrings("-P999999999D", formatIsoDuration(-999_999_999, 0, 0, &buf));
}

test "iso and http formatting of a known instant" {
    const parts = partsFromNanos(
        (daysFromCivil(2026, 3, 23) * 86_400 + 14 * 3_600 + 30 * 60 + 45) * 1_000_000_000 + 123_456_000,
    );
    var iso: [ISO_LEN]u8 = undefined;
    formatIso(parts, &iso);
    try testing.expectEqualStrings("2026-03-23T14:30:45.123456+00:00", &iso);

    var http: [HTTP_LEN]u8 = undefined;
    formatHttp(parts, &http);
    try testing.expectEqualStrings("Mon, 23 Mar 2026 14:30:45 GMT", &http);
}

test "iso formatting keeps six fraction digits when the microsecond is zero" {
    var iso: [ISO_LEN]u8 = undefined;
    formatIso(partsFromNanos(0), &iso);
    try testing.expectEqualStrings("1970-01-01T00:00:00.000000+00:00", &iso);
}

test "offset grammar widens only when the offset needs it" {
    var buf: [OFFSET_MAX]u8 = undefined;
    const cases = [_]struct { us: i64, want: []const u8 }{
        // Every zone in civil use lands here: the profile's own `+hh:mm`.
        .{ .us = 0, .want = "+00:00" },
        .{ .us = 5 * 3_600_000_000 + 30 * 60_000_000, .want = "+05:30" },
        .{ .us = 5 * 3_600_000_000 + 45 * 60_000_000, .want = "+05:45" },
        .{ .us = -8 * 3_600_000_000, .want = "-08:00" },
        .{ .us = 23 * 3_600_000_000, .want = "+23:00" },
        // A seconds component adds a third group; a microsecond one adds a
        // fraction to it, and forces the seconds group even when it is zero.
        // Both signs, because the sign is taken before the magnitude is
        // formatted and reversing that yields a plausible wrong answer.
        .{ .us = 30_000_000, .want = "+00:00:30" },
        .{ .us = -30_000_000, .want = "-00:00:30" },
        .{ .us = 1, .want = "+00:00:00.000001" },
        .{ .us = -1, .want = "-00:00:00.000001" },
        .{ .us = 999_999, .want = "+00:00:00.999999" },
        .{
            .us = -(3 * 3_600_000_000 + 25 * 60_000_000 + 7_654_321),
            .want = "-03:25:07.654321",
        },
    };
    for (cases) |case| {
        const len = formatOffset(&buf, case.us);
        try testing.expectEqualStrings(case.want, buf[0..len]);
    }
}

test "strftime's %z offset: no separators, widened the way CPython widens" {
    // bounded: 14 is the widest `+HHMMSS.ffffff` formatOffsetCompact writes.
    var buf: [14]u8 = undefined;
    const cases = [_]struct { us: i64, want: []const u8 }{
        .{ .us = 0, .want = "+0000" },
        .{ .us = 5 * 3_600_000_000 + 30 * 60_000_000, .want = "+0530" },
        .{ .us = -8 * 3_600_000_000, .want = "-0800" },
        .{ .us = 23 * 3_600_000_000 + 59 * 60_000_000, .want = "+2359" },
        .{ .us = 30_000_000, .want = "+000030" },
        .{ .us = -30_000_000, .want = "-000030" },
        .{ .us = 1, .want = "+000000.000001" },
        .{ .us = -1, .want = "-000000.000001" },
        .{
            .us = -(3 * 3_600_000_000 + 25 * 60_000_000 + 7_654_321),
            .want = "-032507.654321",
        },
    };
    for (cases) |case| {
        const len = formatOffsetCompact(&buf, case.us);
        try testing.expectEqualStrings(case.want, buf[0..len]);
    }
}

test "feed date forms render a known instant" {
    const parts = partsFromMicros(
        (daysFromCivil(2026, 3, 23) * 86_400 + 14 * 3_600 + 30 * 60 + 45) * 1_000_000 +
            123_456,
    );
    var rfc3339: [RFC3339_LEN]u8 = undefined;
    formatRfc3339(parts, &rfc3339);
    // No fraction in either form: the sub-second part is dropped, not rounded.
    try testing.expectEqualStrings("2026-03-23T14:30:45Z", &rfc3339);

    var rfc822: [RFC822_LEN]u8 = undefined;
    formatRfc822(parts, &rfc822);
    try testing.expectEqualStrings("Mon, 23 Mar 2026 14:30:45 +0000", &rfc822);
}

test "feed date forms pad a year below 1000 to four digits" {
    // The four-digit year field is not optional in either format, and the
    // Python renderer this replaced interpolated it unpadded.
    var rfc822: [RFC822_LEN]u8 = undefined;
    formatRfc822(partsFromMicros(daysFromCivil(1, 1, 1) * 86_400 * 1_000_000), &rfc822);
    try testing.expectEqualStrings("Mon, 01 Jan 0001 00:00:00 +0000", &rfc822);

    var rfc3339: [RFC3339_LEN]u8 = undefined;
    formatRfc3339(
        partsFromMicros(daysFromCivil(999, 12, 31) * 86_400 * 1_000_000),
        &rfc3339,
    );
    try testing.expectEqualStrings("0999-12-31T00:00:00Z", &rfc3339);
}

test "microsecond conversion reaches both ends of the datetime calendar" {
    // The reason anything converting a caller's datetime works in
    // microseconds: year 9999 in NANOseconds overflows i64 by a factor of
    // twenty-seven, so the same code in the nanosecond unit would wrap.
    for ([_][3]i64{
        .{ 1, 1, 1 },
        .{ 999, 12, 31 },
        .{ 1970, 1, 1 },
        .{ 2024, 2, 29 },
        .{ 9999, 12, 31 },
    }) |ymd| {
        const micros = daysFromCivil(ymd[0], @intCast(ymd[1]), @intCast(ymd[2])) *
            86_400 * 1_000_000;
        const parts = partsFromMicros(micros);
        try testing.expectEqual(ymd[0], parts.year);
        try testing.expectEqual(@as(u8, @intCast(ymd[1])), parts.month);
        try testing.expectEqual(@as(u8, @intCast(ymd[2])), parts.day);
    }
}

test "the civil helpers agree with the fixed-width formatters" {
    // formatIso/formatHttp predate formatCivilDateTime; the shared prefix must
    // be the same bytes, or the module has two calendars in it.
    const parts = partsFromMicros(1_774_276_245_123_456);
    var iso: [ISO_LEN]u8 = undefined;
    formatIso(parts, &iso);
    var civil: [CIVIL_LEN]u8 = undefined;
    formatCivilDateTime(&civil, .{
        .year = @intCast(parts.year),
        .month = parts.month,
        .day = parts.day,
        .hour = parts.hour,
        .minute = parts.minute,
        .second = parts.second,
    });
    try testing.expectEqualStrings(iso[0..CIVIL_LEN], &civil);
}

test "nanosecond range extremes stay on a real calendar date" {
    // i64 nanoseconds reach roughly 1677..2262, and both ends must still round
    // trip rather than wrapping into a nonsense year.
    for ([_]i64{ std.math.minInt(i64) + 1, -1, 0, 1, std.math.maxInt(i64) }) |nanos| {
        const parts = partsFromNanos(nanos);
        try testing.expect(parts.month >= 1 and parts.month <= 12);
        try testing.expect(parts.day >= 1 and parts.day <= 31);
        try testing.expect(parts.hour < 24);
        try testing.expect(parts.minute < 60);
        try testing.expect(parts.second < 60);
        try testing.expect(parts.microsecond < 1_000_000);
        try testing.expect(parts.weekday < 7);
        try testing.expectEqual(
            daysFromCivil(parts.year, parts.month, parts.day),
            @divFloor(@divFloor(@divFloor(nanos, 1_000), 1_000_000), 86_400),
        );
    }
}
