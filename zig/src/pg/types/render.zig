//! PostgreSQL binary → canonical-text renderers: the one renderer per type.
//!
//! These turn PG binary wire values (NUMERIC, the date/time family, UUID,
//! MONEY, MACADDR, INET/CIDR, PG_LSN, TIMETZ, INTERVAL, BIT/VARBIT) into the
//! exact text the Python object path's value renders as:
//!   * datetime/date/time → `isoformat()`  (naive — no UTC offset)
//!   * Decimal            → `str(Decimal)`  (scale-padded decimal string)
//!   * UUID               → `str(UUID)`     (lowercase hyphenated)
//!
//! This module owns them. It lives in the `pg` module (as `pg.types.render`)
//! so that every renderer reaches the same functions: db.zig's object path
//! builds its Decimal/UUID/datetime/ipaddress from these strings, and both JSON
//! writers — db.zig's `_db_query_json` and the auto-CRUD row writer in
//! result.zig — dispatch through `jsonText` below. Before it moved here it sat
//! outside the `pg` module, result.zig could not import it, and the auto-CRUD
//! writer carried inline copies of some renderers and no arm at all for the
//! rest, so a column the two JSON paths both served could be written two ways.
//!
//! Kept dependency-free (only `std`) so it can be unit-tested standalone with
//! `zig test src/pg/types/render.zig`.

const std = @import("std");

// ── Calendar arithmetic ─────────────────────────────────────────────────────

pub const Civil = struct { y: i64, m: u32, d: u32 };

/// Howard Hinnant's civil-from-days: `z` = days since 1970-01-01 (proleptic
/// Gregorian). Returns (year, month[1-12], day[1-31]). Valid across the full
/// representable range.
pub fn civilFromDays(z_in: i64) Civil {
    const z = z_in + 719468; // shift epoch to 0000-03-01
    const era = @divFloor(if (z >= 0) z else z - 146096, 146097);
    // checked: era is @divFloor of z by 146097 with the negative case shifted, so z - era *
    // 146097 is in [0, 146096] for every z - the algorithm's own invariant - and z itself is
    // bounded by the callers: a day count derived from an i64 microsecond value or an i32 day,
    // far inside i64.
    const doe: u64 = @intCast(z - era * 146097); // [0, 146096]
    const yoe: u64 = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365; // [0, 399]
    // checked: yoe is a u64 in [0, 399] by the line above, so it converts exactly.
    const y: i64 = @as(i64, @intCast(yoe)) + era * 400;
    const doy: u64 = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    const mp: u64 = (5 * doy + 2) / 153; // [0, 11]
    // checked: doy is in [0, 365] and mp in [0, 11], so the day is in [1, 31].
    const d: u32 = @intCast(doy - (153 * mp + 2) / 5 + 1); // [1, 31]
    // checked: mp is in [0, 11], so the month is in [1, 12].
    const m: u32 = @intCast(if (mp < 10) mp + 3 else mp - 9); // [1, 12]
    return .{ .y = y + @as(i64, @intFromBool(m <= 2)), .m = m, .d = d };
}

/// Append `.ffffff` (6-digit microseconds) iff usec != 0 — matches how
/// isoformat() only emits a fractional part for non-zero microseconds.
fn writeIsoMicros(buf: []u8, pos: usize, usec: u32) usize {
    if (usec == 0) return pos;
    var p = pos;
    if (p + 7 > buf.len) return p;
    buf[p] = '.';
    p += 1;
    const s = std.mem.print(buf[p..], "{d:0>6}", .{usec}) catch return pos;
    return p + s.len;
}

/// Bytes `writeIsoTimestampTz` appends past the civil part: `+00:00`.
pub const UTC_OFFSET_LEN: usize = 6;

/// TIMESTAMPTZ (µs since 2000-01-01, session pinned to UTC) →
/// `YYYY-MM-DDTHH:MM:SS[.ffffff]+00:00`.
///
/// The offset is what makes this column's rendering answerable. A TIMESTAMPTZ
/// names an instant; the same instant written without a zone is a wall clock
/// whose zone the reader has to guess, and readers guess differently — a JSON
/// client reads it as local time, and a re-read of the row compares unequal to
/// the aware value that was written. The suffix is a literal because the
/// session timezone is pinned to UTC at connect, so the microseconds on the
/// wire are already UTC.
///
/// Byte-identical to `datetime.isoformat()` on the aware datetime the object
/// decode path builds from the same value, which is what keeps the JSON fast
/// path and the hydrate-then-serialize path rendering one row one way.
pub fn writeIsoTimestampTz(buf: []u8, usec: i64) ?[]const u8 {
    const civil = writeIsoTimestamp(buf, usec) orelse return null;
    const end = civil.len;
    if (end + UTC_OFFSET_LEN > buf.len) return null;
    @memcpy(buf[end..][0..UTC_OFFSET_LEN], "+00:00");
    return buf[0 .. end + UTC_OFFSET_LEN];
}

/// TIMESTAMP (µs since 2000-01-01) → `YYYY-MM-DDTHH:MM:SS[.ffffff]`.
/// NAIVE — no UTC offset — matching the naive datetime the converter builds
/// for a column that genuinely states no zone. TIMESTAMPTZ takes
/// `writeIsoTimestampTz` instead.
pub fn writeIsoTimestamp(buf: []u8, usec: i64) ?[]const u8 {
    const pg_epoch_offset: i64 = 946684800; // seconds Unix→PG epoch
    // @divFloor (not @divTrunc) so total_sec pairs correctly with @mod, which
    // always floors (rem_usec ∈ [0, 1e6)). @divTrunc rounds toward zero, which
    // for a negative usec with a nonzero fraction leaves total_sec one second
    // too high — e.g. -500000 µs → (0 s, 500000 µs) instead of (-1 s, 500000 µs),
    // rendering '1999-12-31 23:59:59.5' as '2000-01-01 00:00:00.5'.
    const total_sec = @divFloor(usec, 1_000_000) + pg_epoch_offset;
    // checked: @mod with a positive divisor is non-negative in Zig, so the remainder is in [0,
    // 1000000).
    const rem_usec: u32 = @intCast(@mod(usec, 1_000_000));
    const days = @divFloor(total_sec, 86400);
    const sod = total_sec - days * 86400; // seconds of day [0, 86399]
    const civ = civilFromDays(days);
    // Python's datetime only spans years 1..9999. A BC/overflow year would also
    // trap the `@intCast(civ.y)` to unsigned below (silent wrap in ReleaseFast).
    // Return null so the caller falls back to the Python object path.
    if (civ.y < 1 or civ.y > 9999) return null;
    var pos: usize = 0;
    // Year cast to unsigned for formatting — {d:0>4} on a signed int emits '+'.
    const head = std.mem.print(buf[pos..], "{d:0>4}-{d:0>2}-{d:0>2}T{d:0>2}:{d:0>2}:{d:0>2}", .{
        // checked: the line above refuses a year outside 1..9999, so the cast to unsigned is
        // exact; the month and day come from civilFromDays in [1,12] and [1,31].
        @as(u64, @intCast(civ.y)),                civ.m,                                              civ.d,
        // checked: sod is total_sec - days * 86400 with days = @divFloor(total_sec, 86400), so
        // it is in [0, 86399] and every component of it is too.
        @as(u32, @intCast(@divTrunc(sod, 3600))), @as(u32, @intCast(@divTrunc(@mod(sod, 3600), 60))), @as(u32, @intCast(@mod(sod, 60))),
    }) catch return null;
    pos += head.len;
    pos = writeIsoMicros(buf, pos, rem_usec);
    return buf[0..pos];
}

/// DATE (days since 2000-01-01) → `YYYY-MM-DD` (matches date.isoformat()).
pub fn writeIsoDate(buf: []u8, days: i32) ?[]const u8 {
    // 2000-01-01 is unix day 10957.
    const civ = civilFromDays(@as(i64, days) + 10957);
    // date only spans years 1..9999; a BC/overflow year would trap the unsigned
    // cast below. Null → caller falls back to the Python object path.
    if (civ.y < 1 or civ.y > 9999) return null;
    // checked: the line above refuses a year outside 1..9999, so the cast to unsigned is exact;
    // the month and day come from civilFromDays in [1,12] and [1,31]. bufPrint's only failure
    // is a buffer too small, and null is this function's documented answer for a value it
    // cannot render.
    return std.mem.print(buf, "{d:0>4}-{d:0>2}-{d:0>2}", .{ @as(u64, @intCast(civ.y)), civ.m, civ.d }) catch null;
}

/// TIME (µs since midnight) → `HH:MM:SS[.ffffff]` (matches time.isoformat()).
pub fn writeIsoTime(buf: []u8, usec: i64) ?[]const u8 {
    // A TIME is microseconds since midnight and PostgreSQL's own range for
    // it is [0, 24:00:00]. The value arrives from the wire, so a negative
    // or absurd one is possible, and @divTrunc of a negative usec is
    // negative - which @intCast to u32 wraps in ReleaseFast (a garbage
    // hour rendered into the row) and panics on in Debug (the process).
    // Refuse it; the caller answers with null for the value.
    if (usec < 0 or usec > 86_400_000_000) return null;
    const total_sec = @divTrunc(usec, 1_000_000);
    // checked: @mod with a positive divisor is non-negative in Zig, so the remainder is in [0,
    // 1000000).
    const rem_usec: u32 = @intCast(@mod(usec, 1_000_000));
    var pos: usize = 0;
    const head = std.mem.print(buf[pos..], "{d:0>2}:{d:0>2}:{d:0>2}", .{
        // checked: the guard at the top of this function refuses a usec outside a single day,
        // so total_sec is in [0, 86400] and every component of it is non-negative.
        @as(u32, @intCast(@divTrunc(total_sec, 3600))),
        // checked: the guard at the top of this function refuses a usec outside a single day,
        // so total_sec is in [0, 86400] and every component of it is non-negative.
        @as(u32, @intCast(@divTrunc(@mod(total_sec, 3600), 60))),
        // checked: the guard at the top of this function refuses a usec outside a single day,
        // so total_sec is in [0, 86400] and every component of it is non-negative.
        @as(u32, @intCast(@mod(total_sec, 60))),
    }) catch return null;
    pos += head.len;
    pos = writeIsoMicros(buf, pos, rem_usec);
    return buf[0..pos];
}

// ── NUMERIC ─────────────────────────────────────────────────────────────────

/// Render a PostgreSQL NUMERIC binary value into its canonical decimal string
/// (the exact text `Decimal(...)` is built from, and thus what `str(Decimal)`
/// reproduces — including trailing zeros padded out to `dscale`). Returns the
/// written slice, or null on a malformed/oversized value. `buf` must cover the
/// worst case: 64 base-10000 groups = 256 decimal digits, plus a sign and a
/// decimal point = 258 bytes; use >= 288 for scientific-exponent slack.
pub fn pgNumericToStr(data: []const u8, buf: []u8) ?[]const u8 {
    // Layout: ndigits(2), weight(2), sign(2), dscale(2), then ndigits base-10000 digits.
    if (data.len < 8) return null;
    const ndigits = std.mem.readInt(i16, data[0..2], .big);
    const weight = std.mem.readInt(i16, data[2..4], .big);
    const sign = std.mem.readInt(u16, data[4..6], .big);
    const dscale = std.mem.readInt(i16, data[6..8], .big);

    // Special values are encoded purely in the sign field (ndigits is 0). They
    // MUST be branched on BEFORE the ndigits==0 zero path, which would otherwise
    // render them as "0"/"0.0000". Python's Decimal accepts all three spellings,
    // so this string both builds the Decimal (object path) and is emitted as a
    // JSON string (query_json) — keeping the two paths byte-identical.
    switch (sign) {
        0xC000 => return copyLiteral(buf, "NaN"), // NUMERIC_NAN
        0xD000 => return copyLiteral(buf, "Infinity"), // NUMERIC_PINF
        0xF000 => return copyLiteral(buf, "-Infinity"), // NUMERIC_NINF
        else => {},
    }

    if (ndigits == 0) {
        // Zero coefficient, but dscale still dictates the rendered scale so the
        // string round-trips through Decimal unchanged. str(Decimal) gives:
        //   dscale 0      → "0"
        //   dscale 1..6   → "0." + dscale zeros           (e.g. "0.0000")
        //   dscale >= 7   → "0E-{dscale}"                 (scientific; adjusted
        //                    exponent -dscale drops below -6, e.g. "0E-7")
        // checked: @max(0, dscale) cannot be negative, so the cast to usize is exact.
        const udscale: usize = @intCast(@max(0, dscale));
        if (udscale == 0) {
            if (buf.len < 1) return null;
            buf[0] = '0';
            return buf[0..1];
        }
        if (udscale >= 7) {
            return std.mem.print(buf, "0E-{d}", .{udscale}) catch return null;
        }
        if (buf.len < 2 + udscale) return null;
        buf[0] = '0';
        buf[1] = '.';
        @memset(buf[2 .. 2 + udscale], '0');
        return buf[0 .. 2 + udscale];
    }

    // Zero-initialised, not `undefined`. `ndigits` is the count the WIRE
    // claims; the loop below stops early when the payload does not actually
    // carry that many, and the render loops afterwards still read every slot
    // index below `nd`. With `undefined` those slots hold whatever the stack
    // held, so a NUMERIC whose header over-claims renders bytes of this
    // process's stack into the caller's row. Zeroing costs 128 bytes and makes
    // a digit that never arrived a harmless 0, which is also what a correctly
    // truncated value means.
    // bounded: 64 base-10000 groups is the widest NUMERIC PostgreSQL encodes, and the nd >
    // digits.len test two lines below refuses anything claiming more.
    var digits: [64]i16 = @splat(0);
    // checked: @max(0, ndigits) cannot be negative; the count is bounded against digits.len on
    // the next line.
    const nd: usize = @intCast(@max(0, ndigits));
    if (nd > digits.len) return null;
    for (0..nd) |i| {
        const offset = 8 + i * 2;
        if (offset + 2 > data.len) break;
        digits[i] = std.mem.readInt(i16, data[offset..][0..2], .big);
    }

    var pos: usize = 0;
    if (sign == 0x4000) { // negative
        if (pos >= buf.len) return buf[0..pos];
        buf[pos] = '-';
        pos += 1;
    }

    // Integer part: base-10000 digits with a non-negative exponent, i.e. indices
    // 0..weight (place value 10000^(weight-i)). When weight < 0 there are none.
    // checked: @max(0, weight + 1) cannot be negative, and weight is an i16 so the sum cannot
    // overflow the i32 it is computed in.
    const int_digits: usize = @intCast(@max(0, @as(i32, weight) + 1));
    if (int_digits == 0) {
        if (pos >= buf.len) return buf[0..pos];
        buf[pos] = '0';
        pos += 1;
    } else {
        for (0..int_digits) |i| {
            const dd: i16 = if (i < nd) digits[i] else 0;
            if (i == 0) {
                const s = std.mem.print(buf[pos..], "{d}", .{dd}) catch break;
                pos += s.len;
            } else {
                // checked: dd is an i16 and @max(0, dd) puts it in 0..32767, inside u16.
                const s = std.mem.print(buf[pos..], "{d:0>4}", .{@as(u16, @intCast(@max(0, dd)))}) catch break;
                pos += s.len;
            }
        }
    }

    // Fractional part
    if (dscale > 0) {
        if (pos >= buf.len) return buf[0..pos];
        buf[pos] = '.';
        pos += 1;
        // checked: @max(0, dscale) cannot be negative.
        const udscale: usize = @intCast(@max(0, dscale));
        var frac_written: usize = 0;

        // Leading zero groups implied by weight < -1 (|value| < 0.0001). The first
        // STORED fractional digit (index int_digits, which is 0 here) has decimal
        // exponent -(-weight) base-10000 groups past the point — everything before
        // it is zero. Emitting these was the bug: a value like 0.00001234
        // (weight=-2) was rendered 0.12340000 (10^4× too large) because the first
        // stored group was placed immediately after the point.
        if (weight < -1) {
            const lead_groups: i32 = -@as(i32, weight) - 1;
            // checked: this branch runs only when weight < -1, so lead_groups is at least 1,
            // and weight is an i16 so lead_groups * 4 is at most 131068 - non-negative and far
            // inside i32.
            var lead: usize = @intCast(lead_groups * 4);
            while (lead > 0 and frac_written < udscale and pos < buf.len) {
                buf[pos] = '0';
                pos += 1;
                frac_written += 1;
                lead -= 1;
            }
        }

        // Stored fractional digit groups begin at index int_digits. A while-loop
        // (not `for (int_digits..nd)`) so int_digits > nd — e.g. 10000.00, where
        // int_digits=2 and nd=1 — cannot form a reversed range (safety-panic /
        // UB in ReleaseFast).
        var i: usize = int_digits;
        while (i < nd and frac_written < udscale) : (i += 1) {
            // checked: digits[i] is an i16 and @max(0, ...) puts it in 0..32767, inside u16.
            const dd: u16 = @intCast(@max(0, digits[i]));
            // bounded: exactly the four characters {d:0>4} writes for one base-10000 digit.
            var tmp: [4]u8 = undefined;
            // bounded: a base-10000 digit formatted {d:0>4} is exactly four characters, which
            // is the size of tmp.
            const s = std.mem.print(&tmp, "{d:0>4}", .{dd}) catch break;
            const remaining = udscale - frac_written;
            const avail = @min(remaining, s.len);
            if (pos + avail > buf.len) break;
            @memcpy(buf[pos .. pos + avail], s[0..avail]);
            pos += avail;
            frac_written += avail;
        }
        // dscale can exceed the significant fractional digits — pad with zeros
        // so str(Decimal) shows the full scale (matches Decimal(str) round-trip).
        while (frac_written < udscale and pos < buf.len) {
            buf[pos] = '0';
            pos += 1;
            frac_written += 1;
        }
    }

    // The plain string above is the correct value, but Python's Decimal.__str__
    // switches to scientific notation once the adjusted exponent drops below -6
    // (e.g. 0.000000005 → "5E-9"). pgNumericToStr's whole contract is to equal
    // str(Decimal), and this string both builds the Decimal (pgNumericToPyDecimal)
    // AND is emitted verbatim by the query_json fast path — so both must match
    // the object path byte-for-byte. Canonicalize the sub-1e-6 case.
    return canonicalizeDecimal(buf, pos, sign == 0x4000);
}

/// Reformat the plain decimal magnitude in `buf[0..pos]` into the exact form
/// Python's Decimal.__str__ produces. Only pure-fractional values whose first
/// significant digit sits more than 6 places past the decimal point (adjusted
/// exponent < -6) change — those render in scientific notation. Every other
/// value is already canonical and is returned unchanged. Scientific form is
/// always shorter than the plain form it replaces, so it fits in `buf`.
fn canonicalizeDecimal(buf: []u8, pos: usize, negative: bool) []const u8 {
    const sign_len: usize = if (negative) 1 else 0;
    if (pos < sign_len + 2) return buf[0..pos];
    const mag = buf[sign_len..pos];
    // Only "0.xxxx" magnitudes can have an adjusted exponent < -6.
    if (mag[0] != '0' or mag[1] != '.') return buf[0..pos];
    const frac = mag[2..];
    // Locate the first significant (non-zero) fractional digit.
    var first: usize = 0;
    while (first < frac.len and frac[first] == '0') first += 1;
    if (first >= frac.len) return buf[0..pos]; // all zeros → "0.000…" stays plain
    const k = first + 1; // 1-based position after the point == -(adjusted exponent)
    if (k <= 6) return buf[0..pos]; // adjusted >= -6 → plain form is already canonical

    // Scientific: coefficient = frac[first..] (trailing zeros preserved), exp = -k.
    const coeff = frac[first..];
    // bounded: every write into this buffer is preceded by an explicit n + len > tmp.len test
    // that returns the already-written prefix instead.
    var tmp: [512]u8 = undefined;
    var n: usize = 0;
    if (negative) {
        tmp[n] = '-';
        n += 1;
    }
    if (n + 1 > tmp.len) return buf[0..pos];
    tmp[n] = coeff[0];
    n += 1;
    if (coeff.len > 1) {
        if (n + 1 + (coeff.len - 1) > tmp.len) return buf[0..pos];
        tmp[n] = '.';
        n += 1;
        @memcpy(tmp[n..][0 .. coeff.len - 1], coeff[1..]);
        n += coeff.len - 1;
    }
    const es = std.mem.print(tmp[n..], "E-{d}", .{k}) catch return buf[0..pos];
    n += es.len;
    if (n > buf.len) return buf[0..pos];
    @memcpy(buf[0..n], tmp[0..n]);
    return buf[0..n];
}

/// Copy a fixed literal into `buf`, returning the written slice (or null if it
/// does not fit). Used for the NUMERIC special values.
fn copyLiteral(buf: []u8, literal: []const u8) ?[]const u8 {
    if (buf.len < literal.len) return null;
    @memcpy(buf[0..literal.len], literal);
    return buf[0..literal.len];
}

// ── MONEY ───────────────────────────────────────────────────────────────────

/// Render a PostgreSQL MONEY value (int64 in the smallest currency unit — cents
/// for the default 2-fraction-digit locale) as its canonical decimal string,
/// e.g. -50 → "-0.50", 12345 → "123.45", 0 → "0.00". This equals str(Decimal)
/// for the Decimal the object path builds, so the object and query_json paths
/// stay byte-identical. The sign is derived from `cents < 0` and applied as an
/// explicit '-' prefix on the absolute value — deriving it from @divTrunc(cents,
/// 100) drops the sign for -1..-99 cents (|value| < $1), e.g. -50 → "0.50".
pub fn pgMoneyToStr(cents: i64, buf: []u8) ?[]const u8 {
    const neg = cents < 0;
    const abs_cents: u64 = @abs(cents);
    return std.mem.print(buf, "{s}{d}.{d:0>2}", .{
        if (neg) "-" else "",
        abs_cents / 100,
        abs_cents % 100,
        // bounded: the widest output is a sign, twenty digits of an absolute i64 divided by a
        // hundred, a point and two more digits - twenty-four characters - and bufPrint's only
        // failure is a buffer smaller than that, which null reports.
    }) catch null;
}

// ── INET / CIDR ─────────────────────────────────────────────────────────────

/// Widest INET/CIDR text form: a fully expanded IPv6 address plus `/128`.
pub const INET_TEXT_MAX: usize = 64;

/// The mask byte at `index` of an address whose first `prefix` bits are the
/// network: all ones before the prefix ends, all zeros after, and the leading
/// `prefix % 8` bits of the byte it ends in.
pub fn prefixMaskByte(prefix: usize, index: usize) u8 {
    const start = index * 8;
    if (prefix >= start + 8) return 0xFF;
    if (prefix <= start) return 0;
    // checked: the two lines above leave prefix - start in 1..7, so the shift is in 1..7.
    return @as(u8, 0xFF) << @intCast(8 - (prefix - start));
}

/// Why a CIDR value's address and prefix are not a network PostgreSQL could
/// have sent, or null when they are one.
pub const CidrDefect = enum { prefix_too_long, host_bits_set };

/// Check a CIDR value's prefix against the family's width and its address
/// for host bits, before either is used to index or build anything.
pub fn cidrDefect(addr: []const u8, prefix: usize, max_bits: usize) ?CidrDefect {
    if (prefix > max_bits) return .prefix_too_long;
    for (addr, 0..) |b, i| {
        if (b & ~prefixMaskByte(prefix, i) != 0) return .host_bits_set;
    }
    return null;
}

/// Why an INET/CIDR payload is not a value PostgreSQL could have sent: the
/// defect, which of the two types the payload says it is, its prefix byte and
/// the family's width — what the refusal names.
pub const InetDefect = struct {
    defect: CidrDefect,
    is_cidr: bool,
    prefix: u8,
    max_bits: usize,
};

/// The defect of an INET/CIDR payload whose header and address length are
/// well formed, or null. An INET value may have host bits set (`10.1.2.3/24`
/// is an interface); a CIDR value may not — PostgreSQL refuses one on input
/// and on binary receive — and neither may have a prefix longer than its
/// family's width. The object path (db.zig `newIpNetwork`/`newIpInterface`)
/// and `pgInetToStr` below refuse exactly these payloads, so the object and
/// JSON forms of one column cannot disagree about which values exist.
pub fn inetPayloadDefect(data: []const u8) ?InetDefect {
    if (data.len < 4) return null;
    const family = data[0];
    const mask_bits = data[1];
    const is_cidr = data[2] != 0;
    const addr_len = data[3];
    if (data.len < 4 + @as(usize, addr_len)) return null;
    const max_bits: usize = if (family == 2 and addr_len == 4)
        32
    else if (family == 3 and addr_len == 16)
        128
    else
        return null;
    const addr = data[4 .. 4 + @as(usize, addr_len)];
    const defect: CidrDefect = if (is_cidr)
        cidrDefect(addr, mask_bits, max_bits) orelse return null
    else if (mask_bits > max_bits)
        .prefix_too_long
    else
        return null;
    return .{ .defect = defect, .is_cidr = is_cidr, .prefix = mask_bits, .max_bits = max_bits };
}

/// Render a PostgreSQL INET/CIDR binary value as its text form —
/// `192.0.2.1`, `10.0.0.0/8`, `10.1.2.3/24`, or the expanded 8-group IPv6
/// spelling, with the prefix length appended when the value is a CIDR or an
/// INET whose prefix is shorter than the family's width. This is the one place the
/// wire layout is turned into text for the JSON renderer. The object path
/// (db.zig) builds its `ipaddress` value from the wire bytes, and both refuse
/// the same payloads through `inetPayloadDefect`.
///
/// Binary layout: family(1) + mask_bits(1) + is_cidr(1) + addr_len(1) + addr.
/// Returns null for a length or family this driver does not decode, and for
/// a payload `inetPayloadDefect` refuses (a prefix wider than the family, a
/// CIDR with host bits set) — the payloads the object path refuses by name.
pub fn pgInetToStr(data: []const u8, buf: []u8) ?[]const u8 {
    if (data.len < 4) return null;
    const family = data[0]; // 2 = IPv4, 3 = IPv6
    const mask_bits = data[1];
    const is_cidr = data[2];
    const addr_len = data[3];
    if (data.len < 4 + @as(usize, addr_len)) return null;
    if (inetPayloadDefect(data) != null) return null;

    if (family == 2 and addr_len == 4) {
        const a = data[4..8];
        // A CIDR always spells its prefix; an INET spells it when it is
        // shorter than the family's width (`10.1.2.3/24`) — the prefix is part
        // of that value — and is the bare address at /32, as PostgreSQL's own
        // text form is.
        if (is_cidr != 0 or mask_bits != 32) {
            // bounded: four decimal bytes, three dots, a slash and a mask of at most three
            // digits fit INET_TEXT_MAX; bufPrint refuses rather than writing a partial address
            // and the catch answers null, which every caller renders as a missing value.
            return std.mem.print(buf, "{d}.{d}.{d}.{d}/{d}", .{ a[0], a[1], a[2], a[3], mask_bits }) catch null;
        }
        // bounded: four decimal bytes and three dots fit INET_TEXT_MAX; bufPrint refuses rather
        // than writing a partial address and the catch answers null.
        return std.mem.print(buf, "{d}.{d}.{d}.{d}", .{ a[0], a[1], a[2], a[3] }) catch null;
    }
    if (family == 3 and addr_len == 16) {
        const a = data[4..20];
        if (is_cidr != 0 or mask_bits != 128) {
            return std.mem.print(buf, "{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}/{d}", .{
                a[0],      a[1], a[2],  a[3],  a[4],  a[5],  a[6],  a[7],
                a[8],      a[9], a[10], a[11], a[12], a[13], a[14], a[15],
                mask_bits,
                // bounded: sixteen bytes as thirty-two hex digits, seven colons, a slash and a
                // mask of at most three digits is 43 characters, inside INET_TEXT_MAX; bufPrint
                // refuses rather than writing a partial address and the catch answers null.
            }) catch null;
        }
        return std.mem.print(buf, "{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}:{x:0>2}{x:0>2}", .{
            a[0], a[1], a[2],  a[3],  a[4],  a[5],  a[6],  a[7],
            a[8], a[9], a[10], a[11], a[12], a[13], a[14], a[15],
            // bounded: sixteen bytes as thirty-two hex digits and seven colons is 39
            // characters, inside INET_TEXT_MAX; bufPrint refuses rather than writing a partial
            // address and the catch answers null.
        }) catch null;
    }
    return null;
}

// ── PG_LSN ──────────────────────────────────────────────────────────────────

/// Widest LSN text form: two eight-digit hexadecimal halves and a slash.
pub const LSN_TEXT_MAX: usize = 24;

/// Render a PostgreSQL pg_lsn as `XXXXXXXX/XXXXXXXX`, PostgreSQL's own ::text
/// form. Shared by the object path (which hands the string to Python) and the
/// JSON renderer.
pub fn pgLsnToStr(lsn: u64, buf: []u8) ?[]const u8 {
    // bounded: two halves of a u64 in hexadecimal and a slash is seventeen characters, inside
    // LSN_TEXT_MAX; bufPrint refuses rather than writing a partial value and the catch answers
    // null, which the caller renders as a missing value.
    return std.mem.print(buf, "{X}/{X}", .{ lsn >> 32, lsn & 0xFFFFFFFF }) catch null;
}

// ── TIMETZ ──────────────────────────────────────────────────────────────────

/// Widest TIMETZ text form: `HH:MM:SS.ffffff` plus `+HH:MM:SS`.
pub const TIMETZ_TEXT_MAX: usize = 40;

/// TIME WITH TIME ZONE → `HH:MM:SS[.ffffff]±HH:MM[:SS]`, which is what
/// `datetime.time.isoformat()` produces for the same value and what
/// `time.fromisoformat()` reads back. `tz_offset` is PostgreSQL's seconds WEST
/// of UTC; the rendered sign is east, as ISO 8601 requires.
pub fn writeIsoTimeTz(buf: []u8, usec: i64, tz_offset: i32) ?[]const u8 {
    const t = writeIsoTime(buf, usec) orelse return null;
    var pos = t.len;
    const east: i64 = -@as(i64, tz_offset);
    const off_sign: u8 = if (east < 0) '-' else '+';
    const abs_off: u64 = @abs(east);
    const oh: u64 = abs_off / 3600;
    const om: u64 = (abs_off % 3600) / 60;
    const os: u64 = abs_off % 60;
    const tail = if (os != 0)
        std.mem.print(buf[pos..], "{c}{d:0>2}:{d:0>2}:{d:0>2}", .{ off_sign, oh, om, os }) catch return null
    else
        std.mem.print(buf[pos..], "{c}{d:0>2}:{d:0>2}", .{ off_sign, oh, om }) catch return null;
    pos += tail.len;
    return buf[0..pos];
}

// ── INTERVAL ────────────────────────────────────────────────────────────────

/// An interval reduced to the three components Python's `timedelta` carries.
/// PostgreSQL's months are folded in at thirty days each, which is the
/// approximation the object path has always made; keeping the reduction here
/// is what makes the timedelta and the rendered duration the same value.
pub const IntervalParts = struct { days: i64, seconds: i64, usec: i64 };

/// Decompose a PostgreSQL INTERVAL binary value (µs(8) + days(4) + months(4)).
/// `seconds`/`usec` are floored together, so a negative sub-second interval
/// reduces the way `timedelta` normalizes it rather than an second off.
pub fn pgIntervalParts(data: []const u8) ?IntervalParts {
    if (data.len < 16) return null;
    const usec = std.mem.readInt(i64, data[0..8], .big);
    const days = std.mem.readInt(i32, data[8..12], .big);
    const months = std.mem.readInt(i32, data[12..16], .big);
    return .{
        .days = @as(i64, days) + @as(i64, months) * 30,
        .seconds = @divFloor(usec, 1_000_000),
        .usec = @mod(usec, 1_000_000),
    };
}

/// Widest ISO 8601 duration this renders: sign, a 20-digit day count and a
/// fully written time part.
pub const INTERVAL_TEXT_MAX: usize = 64;

/// Render an INTERVAL as an ISO 8601 duration — `P400DT1H2M3.500000S`, the
/// interchange form for a duration, from the SAME reduction the object path
/// turns into a `timedelta`. A zero interval is `PT0S`.
pub fn pgIntervalToIso(parts: IntervalParts, buf: []u8) ?[]const u8 {
    // Normalize to a signed total so the sign is written once, in front, as
    // ISO 8601 requires — not once per component.
    const total_usec: i128 = (@as(i128, parts.days) * 86_400 + @as(i128, parts.seconds)) * 1_000_000 + @as(i128, parts.usec);
    if (total_usec == 0) return copyLiteral(buf, "PT0S");
    const neg = total_usec < 0;
    // checked: the negation is taken on an i128 whose magnitude is at most a day count of
    // 2^31 times 86400 seconds times a million, about 1.9e23 — far inside an i128 — so the
    // absolute value is non-negative and representable as a u128.
    const mag: u128 = @intCast(if (neg) -total_usec else total_usec);
    const days: u128 = mag / (86_400 * 1_000_000);
    var rem: u128 = mag % (86_400 * 1_000_000);
    const hours: u128 = rem / (3_600 * 1_000_000);
    rem %= 3_600 * 1_000_000;
    const minutes: u128 = rem / (60 * 1_000_000);
    rem %= 60 * 1_000_000;
    const secs: u128 = rem / 1_000_000;
    const micros: u128 = rem % 1_000_000;

    var pos: usize = 0;
    if (neg) {
        if (buf.len < 1) return null;
        buf[0] = '-';
        pos = 1;
    }
    const head = std.mem.print(buf[pos..], "P", .{}) catch return null;
    pos += head.len;
    if (days != 0) {
        const d = std.mem.print(buf[pos..], "{d}D", .{days}) catch return null;
        pos += d.len;
    }
    if (hours == 0 and minutes == 0 and secs == 0 and micros == 0) return buf[0..pos];
    const t = std.mem.print(buf[pos..], "T", .{}) catch return null;
    pos += t.len;
    if (hours != 0) {
        const h = std.mem.print(buf[pos..], "{d}H", .{hours}) catch return null;
        pos += h.len;
    }
    if (minutes != 0) {
        const m = std.mem.print(buf[pos..], "{d}M", .{minutes}) catch return null;
        pos += m.len;
    }
    if (secs != 0 or micros != 0) {
        const sec_txt = if (micros != 0)
            std.mem.print(buf[pos..], "{d}.{d:0>6}S", .{ secs, micros }) catch return null
        else
            std.mem.print(buf[pos..], "{d}S", .{secs}) catch return null;
        pos += sec_txt.len;
    }
    return buf[0..pos];
}

// ── MACADDR / MACADDR8 ──────────────────────────────────────────────────────

/// Render a PostgreSQL MACADDR (6 bytes) or MACADDR8 (8 bytes) as its canonical
/// lowercase colon-separated hex string, e.g. `08:00:2b:01:02:03`. This matches
/// PostgreSQL's own ::text output and psycopg's str form. Returns null on a
/// length that is neither 6 nor 8.
pub fn pgMacaddrToStr(data: []const u8, buf: []u8) ?[]const u8 {
    if (data.len != 6 and data.len != 8) return null;
    // Each byte → 2 hex + a separator; last has no trailing ':'.
    const needed = data.len * 3 - 1;
    if (buf.len < needed) return null;
    const hex = "0123456789abcdef";
    var pos: usize = 0;
    for (data, 0..) |b, i| {
        if (i != 0) {
            buf[pos] = ':';
            pos += 1;
        }
        buf[pos] = hex[b >> 4];
        buf[pos + 1] = hex[b & 0x0f];
        pos += 2;
    }
    return buf[0..pos];
}

// ── UUID ────────────────────────────────────────────────────────────────────

/// Render a PostgreSQL UUID (16 bytes) as its canonical lowercase hyphenated
/// string (`xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` — exactly `str(UUID)`).
/// `buf` must be >= 36 bytes; returns the slice.
pub fn pgUuidToStr(data: []const u8, buf: []u8) ?[]const u8 {
    if (data.len < 16 or buf.len < 36) return null;
    const hex = "0123456789abcdef";
    var pos: usize = 0;
    for (0..16) |i| {
        if (i == 4 or i == 6 or i == 8 or i == 10) {
            buf[pos] = '-';
            pos += 1;
        }
        buf[pos] = hex[data[i] >> 4];
        buf[pos + 1] = hex[data[i] & 0x0f];
        pos += 2;
    }
    return buf[0..pos];
}

// ── BIT / VARBIT ────────────────────────────────────────────────────────────

/// The number of bits a BIT/VARBIT payload carries, or null when its four-byte
/// header is negative or claims more bits than the packed bytes after it hold.
pub fn bitCount(data: []const u8) ?usize {
    if (data.len < 4) return null;
    const raw = std.mem.readInt(i32, data[0..4], .big);
    if (raw < 0) return null;
    // checked: raw was confirmed non-negative on the line above.
    const n: usize = @intCast(raw);
    if (n > (data.len - 4) * 8) return null;
    return n;
}

/// Write a BIT/VARBIT value out as its `'0'`/`'1'` digits — PostgreSQL's own
/// ::text form, and the one place the packed layout is unpacked. The object
/// path hands the digits to `PyLong_FromString` and the JSON writers quote
/// them, so the integer a caller reads through one path and the digit string it
/// reads through another describe the same bits, leading zeros included.
/// `out` must hold at least `nbits` bytes, `nbits` as `bitCount` answered.
pub fn writeBitDigits(data: []const u8, nbits: usize, out: []u8) void {
    for (0..nbits) |i| {
        const byte_idx = 4 + i / 8;
        // checked: a bit index within a byte is 0..7, which is exactly a u3.
        const bit_idx: u3 = @intCast(7 - (i % 8));
        if (byte_idx < data.len) {
            out[i] = if ((data[byte_idx] >> bit_idx) & 1 == 1) '1' else '0';
        } else {
            out[i] = '0';
        }
    }
}

// ── OID, XID, CID, XID8, TID and the reg* types ─────────────────────────────

/// The type OID of `tid`, a row's physical location.
pub const OID_TID: i32 = 27;

/// The width of the binary form of a type that is an unsigned integer on the
/// wire, or null for any other type: four bytes for `oid`, `xid`, `cid` and
/// every reg* type (`regproc`, `regprocedure`, `regoper`, `regoperator`,
/// `regclass`, `regtype`, `regconfig`, `regdictionary`, `regnamespace`,
/// `regrole`, `regcollation`), eight for `xid8`. A reg* type's text form is
/// the name the catalogue gives the OID, but what it sends in binary is the
/// OID alone; the driver renders that number on every path rather than ask the
/// catalogue for a name per value.
pub fn unsignedWidth(oid: i32) ?usize {
    return switch (oid) {
        26, 28, 29, 24, 2202, 2203, 2204, 2205, 2206, 3734, 3769, 4089, 4096, 4191 => 4,
        5069 => 8,
        else => null,
    };
}

/// The value of a type `unsignedWidth` names, or null when `oid` is not one
/// of them or `data` is not exactly its width — a payload of any other length
/// is not a value of the type it claims.
pub fn unsignedValue(oid: i32, data: []const u8) ?u64 {
    const width = unsignedWidth(oid) orelse return null;
    if (data.len != width) return null;
    return if (width == 4) std.mem.readInt(u32, data[0..4], .big) else std.mem.readInt(u64, data[0..8], .big);
}

/// Widest TID text form: `(4294967295,65535)`.
pub const TID_TEXT_MAX: usize = 24;

/// Render a TID — a four-byte block number and a two-byte line pointer — as
/// `(block,offset)`, PostgreSQL's ::text form. Null for a payload that is not
/// exactly six bytes.
pub fn tidToStr(data: []const u8, buf: []u8) ?[]const u8 {
    if (data.len != 6) return null;
    const block = std.mem.readInt(u32, data[0..4], .big);
    const offset = std.mem.readInt(u16, data[4..6], .big);
    // bounded: two parentheses, a comma, ten digits of a u32 and five of a u16 is eighteen
    // characters, inside TID_TEXT_MAX; bufPrint refuses rather than writing a partial value
    // and the catch answers null.
    return std.mem.print(buf, "({d},{d})", .{ block, offset }) catch null;
}

// ── FLOAT4 / FLOAT8 ─────────────────────────────────────────────────────────

/// The widest text `floatText` writes: seventeen significant digits, a sign, a
/// point and `e-308` is twenty-five; the fixed form's longest is `-0.000` and
/// seventeen digits, twenty-three.
pub const FLOAT_TEXT_MAX: usize = 32;

/// A finite float as the shortest decimal that reads back to the same value AT
/// ITS OWN WIDTH, in the notation Python's `repr(float)` uses — which is what
/// the platform's JSON encoder (`fast_json_dumps`) writes for a Python float:
/// positional with at least one fractional digit (`1.0`, `-0.0`, `0.0001`,
/// `1000000000000000.0`) while the decimal exponent is in [-4, 15], otherwise
/// scientific with a signed exponent of at least two digits (`1e-05`,
/// `1.5e+16`). A float4 is printed as an f32, so `0.1::float4` is `0.1` — the
/// text PostgreSQL's own float4out gives — never the widened double's
/// `0.10000000149011612`. Null for NaN and ±Infinity, which have no decimal
/// text; `jsonFloat` writes their tokens.
pub fn floatText(comptime T: type, v: T, out: *[FLOAT_TEXT_MAX]u8) ?[]const u8 {
    if (!std.math.isFinite(v)) return null;
    // bounded: std.fmt.float's scientific form needs min_buffer_size (53) bytes, and a shortest
    // f64 in scientific form is at most twenty-five of them.
    var sci_buf: [std.fmt.float.min_buffer_size]u8 = undefined;
    const sci = std.fmt.float.render(&sci_buf, v, .{ .mode = .scientific }) catch return null;
    // `sci` is `[-]D[.DDDD]e[-]X`: the shortest digits and the exponent of the first.
    var i: usize = 0;
    const negative = sci[0] == '-';
    if (negative) i = 1;
    // bounded: a shortest f64 has at most seventeen significant digits; one more is refused.
    var digits: [24]u8 = undefined;
    var nd: usize = 0;
    while (i < sci.len and sci[i] != 'e') : (i += 1) {
        if (sci[i] == '.') continue;
        if (nd == digits.len) return null;
        digits[nd] = sci[i];
        nd += 1;
    }
    if (i >= sci.len or nd == 0) return null;
    const exp = std.fmt.parseInt(i32, sci[i + 1 ..], 10) catch return null;
    // Shortest digits carry no trailing zero past the first digit.
    while (nd > 1 and digits[nd - 1] == '0') nd -= 1;
    const d = digits[0..nd];

    var w: FloatWriter = .{ .buf = out };
    if (negative) w.byte('-');
    if (exp >= -4 and exp <= 15) {
        if (exp >= 0) {
            // checked: exp is in [0, 15] on this branch.
            const int_len: usize = @intCast(exp + 1);
            if (nd <= int_len) {
                w.slice(d);
                w.zeros(int_len - nd);
                w.slice(".0");
            } else {
                w.slice(d[0..int_len]);
                w.byte('.');
                w.slice(d[int_len..]);
            }
        } else {
            w.slice("0.");
            // checked: exp is in [-4, -1] on this branch.
            w.zeros(@intCast(-exp - 1));
            w.slice(d);
        }
    } else {
        w.byte(d[0]);
        if (nd > 1) {
            w.byte('.');
            w.slice(d[1..]);
        }
        w.byte('e');
        w.byte(if (exp < 0) '-' else '+');
        // checked: the decimal exponent of a finite f64 is within [-324, 308].
        const mag: u32 = @intCast(if (exp < 0) -exp else exp);
        if (mag < 10) w.byte('0');
        // bounded: an exponent magnitude of at most 324 is three digits.
        var eb: [4]u8 = undefined;
        // bounded: three digits fit eb's four bytes; bufPrint refuses rather than overruns, and
        // FloatWriter stops at FLOAT_TEXT_MAX and reports the overflow.
        w.slice(std.mem.print(&eb, "{d}", .{mag}) catch return null);
    }
    if (w.overflow) return null;
    return out[0..w.len];
}

/// The double a float4 value is to Python: the one nearest the float4's
/// shortest text, so the object path's float reads `0.1` for `0.1::float4` —
/// as the text protocol's decode (which parses PostgreSQL's float4out text)
/// and `floatText` do. Non-finite values widen as they are.
pub fn float4AsDouble(v: f32) f64 {
    // bounded: FLOAT_TEXT_MAX covers every floatText output.
    var tbuf: [FLOAT_TEXT_MAX]u8 = undefined;
    const text = floatText(f32, v, &tbuf) orelse return @floatCast(v);
    return std.fmt.parseFloat(f64, text) catch @floatCast(v);
}

/// A bounded append cursor for `floatText`: a write past the buffer sets
/// `overflow` and the caller answers null.
const FloatWriter = struct {
    buf: *[FLOAT_TEXT_MAX]u8,
    len: usize = 0,
    overflow: bool = false,

    fn byte(self: *FloatWriter, b: u8) void {
        if (self.len >= self.buf.len) {
            self.overflow = true;
            return;
        }
        self.buf[self.len] = b;
        self.len += 1;
    }
    fn slice(self: *FloatWriter, s: []const u8) void {
        for (s) |b| self.byte(b);
    }
    fn zeros(self: *FloatWriter, n: usize) void {
        var k: usize = 0;
        while (k < n) : (k += 1) self.byte('0');
    }
};

/// A float4 or float8 wire value as JSON: `floatText`'s number, or the bare
/// `NaN` / `Infinity` / `-Infinity` token for a non-finite value — what
/// `fast_json_dumps` writes for the Python float the object path decodes the
/// same value to, and what `json.loads` and the platform's parser read back as
/// that float. `null` would delete the value and a quoted `"NaN"` would be a
/// str where the object path holds a float; both lose data.
// bounded: JSON_TEXT_MAX (288) holds FLOAT_TEXT_MAX (32), the widest text floatJsonText writes,
// and the fixed-width read is preceded by its width check.
fn jsonFloat(oid: i32, data: []const u8, buf: *[JSON_TEXT_MAX]u8) JsonText {
    // bounded: FLOAT_TEXT_MAX (32) is far inside JSON_TEXT_MAX (288).
    const out: *[FLOAT_TEXT_MAX]u8 = buf[0..FLOAT_TEXT_MAX];
    const text = if (oid == 700) blk: {
        if (data.len < 4) return .malformed;
        break :blk floatJsonText(f32, @bitCast(std.mem.readInt(u32, data[0..4], .big)), out);
    } else blk: {
        if (data.len < 8) return .malformed;
        break :blk floatJsonText(f64, @bitCast(std.mem.readInt(u64, data[0..8], .big)), out);
    };
    return if (text) |t| .{ .number = t } else .malformed;
}

/// A float as the bare JSON text every JSON path writes for it: `floatText`
/// for a finite value, the `NaN` / `Infinity` / `-Infinity` token otherwise —
/// what `fast_json_dumps` writes and `json.loads` and the platform's parser
/// read back as the float. A float4 column, a float4[] element and a pgvector
/// element all render through this at f32 width. Null only if `floatText`
/// refuses, which a finite value never makes it do.
pub fn floatJsonText(comptime T: type, v: T, out: *[FLOAT_TEXT_MAX]u8) ?[]const u8 {
    if (std.math.isNan(v)) return "NaN";
    if (std.math.isInf(v)) return if (v > 0) "Infinity" else "-Infinity";
    return floatText(T, v, out);
}

// ── One JSON rendering per type ─────────────────────────────────────────────

/// How a value `jsonText` rendered goes into a JSON document.
pub const JsonText = union(enum) {
    /// Written bare: digits, or a non-finite float's `NaN` / `Infinity` /
    /// `-Infinity` token, which reads back as the float.
    number: []const u8,
    /// ASCII text that needs no escape, written quoted.
    string: []const u8,
    /// JSON `null`: a value the object path answers as None (a date outside
    /// the years Python's date can hold).
    null_value,
    /// Bytes that are not a value of the type they claim to be; the object
    /// path fails on them, and so does the JSON writer.
    malformed,
};

/// The widest text any `jsonText` arm writes: a NUMERIC of 64 base-10000
/// groups is 256 digits, a sign and a point, and its scientific form has the
/// slack `pgNumericToStr` asks for.
pub const JSON_TEXT_MAX: usize = 288;

/// The JSON rendering of one value of type `oid`, or null when `oid` is not
/// one of the types rendered here. Both JSON writers — `_db_query_json` in
/// db.zig and the auto-CRUD row writer in result.zig — call this for every
/// OID their own arms do not take, so each type listed here is written the same
/// way by both, and the text is the one the object path's value renders as.
// bounded: JSON_TEXT_MAX is the widest text any arm writes - a 64-group NUMERIC - and every
// arm's renderer refuses rather than writing past the buffer it is given.
pub fn jsonText(oid: i32, data: []const u8, buf: *[JSON_TEXT_MAX]u8) ?JsonText {
    return switch (oid) {
        // FLOAT4 / FLOAT8 → `floatText` at the value's own width; NaN and
        // ±Infinity → the bare token that reads back as the float.
        700, 701 => jsonFloat(oid, data, buf),
        // DATE → `YYYY-MM-DD`; a day outside the years 1..9999 is the object
        // path's None.
        1082 => blk: {
            if (data.len < 4) break :blk .malformed;
            const s = writeIsoDate(buf, std.mem.readInt(i32, data[0..4], .big)) orelse break :blk .null_value;
            break :blk .{ .string = s };
        },
        // TIME → `HH:MM:SS[.ffffff]`.
        1083 => if (data.len < 8) .malformed else quoted(writeIsoTime(buf, std.mem.readInt(i64, data[0..8], .big))),
        // TIMESTAMP → naive ISO 8601; TIMESTAMPTZ → the same with `+00:00`. A
        // year outside 1..9999 is one the object path's datetime cannot hold.
        1114 => if (data.len < 8) .malformed else quoted(writeIsoTimestamp(buf, std.mem.readInt(i64, data[0..8], .big))),
        1184 => if (data.len < 8) .malformed else quoted(writeIsoTimestampTz(buf, std.mem.readInt(i64, data[0..8], .big))),
        // NUMERIC → the exact decimal string, quoted: a JSON number is a double
        // to most readers and would lose digits past the seventeenth.
        1700 => quoted(pgNumericToStr(data, buf)),
        // UUID → canonical lowercase hyphenated.
        2950 => quoted(pgUuidToStr(data, buf)),
        // MONEY → the sign-correct decimal string `str(Decimal)` gives. Its
        // wire form is exactly eight bytes.
        790 => if (data.len != 8) .malformed else quoted(pgMoneyToStr(std.mem.readInt(i64, data[0..8], .big), buf)),
        // MACADDR / MACADDR8 → colon-hex.
        829, 774 => quoted(pgMacaddrToStr(data, buf)),
        // INET / CIDR → the address text `ipaddress` parses back.
        869, 650 => quoted(pgInetToStr(data, buf)),
        // PG_LSN → `XXXXXXXX/XXXXXXXX`; exactly eight bytes on the wire.
        3220 => if (data.len != 8) .malformed else quoted(pgLsnToStr(std.mem.readInt(u64, data[0..8], .big), buf)),
        // TIMETZ → `HH:MM:SS[.ffffff]±HH:MM`, what `time.isoformat()` gives
        // for the value the object path builds.
        1266 => if (data.len < 12) .malformed else quoted(writeIsoTimeTz(buf, std.mem.readInt(i64, data[0..8], .big), std.mem.readInt(i32, data[8..12], .big))),
        // INTERVAL → an ISO 8601 duration from the reduction the object path
        // turns into a `timedelta`, months folded at thirty days.
        1186 => if (pgIntervalParts(data)) |parts| quoted(pgIntervalToIso(parts, buf)) else .malformed,
        // TID → `(block,offset)`, its ::text form.
        OID_TID => quoted(tidToStr(data, buf)),
        // OID, XID, CID, XID8 and the reg* types (`unsignedWidth` names them)
        // → the number, as their ::text is. A reg* type's text is a catalogue
        // name, but its binary form is the OID alone, and the number is what
        // is rendered.
        else => blk: {
            if (unsignedWidth(oid) == null) break :blk null;
            const v = unsignedValue(oid, data) orelse break :blk .malformed;
            // bounded: a u64 in decimal is at most twenty digits, far inside JSON_TEXT_MAX.
            break :blk .{ .number = std.mem.print(buf, "{d}", .{v}) catch break :blk .malformed };
        },
    };
}

/// A renderer's answer as a JSON string, or `malformed` when it refused.
fn quoted(s: ?[]const u8) JsonText {
    return if (s) |text| .{ .string = text } else .malformed;
}

// ── JSON whitespace compaction ──────────────────────────────────────────────

/// Copy a JSON document into `out`, dropping insignificant whitespace (that
/// which is NOT inside a string literal). PostgreSQL's canonical JSONB text
/// uses `": "` / `", "` spacing; removing it yields the compact form
/// fast_json_dumps (separators `(",", ":")`) emits after parsing JSONB into a
/// Python object — keeping the native and Python JSON paths byte-identical.
/// Escape-aware so whitespace inside string values is preserved. Returns the
/// number of bytes written (may be <= data.len; out should be >= data.len).
pub fn compactJson(data: []const u8, out: []u8) usize {
    var in_str = false;
    var escaped = false;
    var n: usize = 0;
    for (data) |ch| {
        if (in_str) {
            if (n < out.len) {
                out[n] = ch;
                n += 1;
            }
            if (escaped) {
                escaped = false;
            } else if (ch == '\\') {
                escaped = true;
            } else if (ch == '"') {
                in_str = false;
            }
        } else switch (ch) {
            ' ', '\t', '\n', '\r' => {}, // insignificant whitespace → drop
            else => {
                if (ch == '"') in_str = true;
                if (n < out.len) {
                    out[n] = ch;
                    n += 1;
                }
            },
        }
    }
    return n;
}

/// The JSONB binary format's one version.
pub const JSONB_VERSION: u8 = 1;

pub const JsonDocumentError = error{ Malformed, NoSpace };

/// A json (114) or jsonb (3802) value as the JSON document both JSON writers
/// emit: its text — past jsonb's version byte — with the insignificant
/// whitespace removed by `compactJson`. PostgreSQL's jsonb text is spaced
/// (`{"a": 1}`), a json value is stored as it was written; the compact form is
/// what `fast_json_dumps` writes for the value the object path parses either
/// into. A jsonb payload that is empty or names another version is not a jsonb
/// value (`Malformed`); `out` shorter than the text is `NoSpace`, so a caller
/// with a fixed buffer grows it and retries.
pub fn jsonDocument(oid: i32, data: []const u8, out: []u8) JsonDocumentError!usize {
    const text = if (oid == 3802) (jsonbText(data) orelse return error.Malformed) else data;
    if (out.len < text.len) return error.NoSpace;
    return compactJson(text, out);
}

/// A jsonb wire value's JSON text, past the version byte, or null when the
/// payload has no version byte or names one this reader does not know.
pub fn jsonbText(data: []const u8) ?[]const u8 {
    if (data.len == 0 or data[0] != JSONB_VERSION) return null;
    return data[1..];
}

// ── Unit tests (fixtures) ───────────────────────────────────────────────────

test "civilFromDays: epoch, PG epoch, boundary" {
    const a = civilFromDays(0); // 1970-01-01
    try std.testing.expectEqual(@as(i64, 1970), a.y);
    try std.testing.expectEqual(@as(u32, 1), a.m);
    try std.testing.expectEqual(@as(u32, 1), a.d);
    const b = civilFromDays(10957); // 2000-01-01
    try std.testing.expectEqual(@as(i64, 2000), b.y);
    try std.testing.expectEqual(@as(u32, 1), b.m);
    try std.testing.expectEqual(@as(u32, 1), b.d);
    const c = civilFromDays(10957 - 1); // 1999-12-31
    try std.testing.expectEqual(@as(i64, 1999), c.y);
    try std.testing.expectEqual(@as(u32, 12), c.m);
    try std.testing.expectEqual(@as(u32, 31), c.d);
}

test "writeIsoTimestamp: naive ISO 8601, µs only when non-zero" {
    var buf: [40]u8 = undefined;
    try std.testing.expectEqualStrings("2000-01-01T00:00:00", writeIsoTimestamp(&buf, 0).?);
    try std.testing.expectEqualStrings("2000-01-01T00:00:01", writeIsoTimestamp(&buf, 1_000_000).?);
    try std.testing.expectEqualStrings("2000-01-02T00:00:00", writeIsoTimestamp(&buf, 86_400_000_000).?);
    try std.testing.expectEqualStrings("2000-01-01T00:00:00.123456", writeIsoTimestamp(&buf, 123_456).?);
    // 2024-01-15T10:30:45.123456 — µs since 2000-01-01 (verified via Python).
    try std.testing.expectEqualStrings("2024-01-15T10:30:45.123456", writeIsoTimestamp(&buf, 758_629_845_123_456).?);
}

test "writeIsoTimestamp: pre-2000 negative offsets with fractional seconds (divFloor)" {
    var buf: [40]u8 = undefined;
    // All values below are µs since 2000-01-01 computed from Python datetime, and
    // the expected strings are datetime.isoformat(). @divTrunc rendered every
    // fractional-negative case one second too late (e.g. the first as
    // "2000-01-01T00:00:00.500000"); @divFloor fixes it.
    try std.testing.expectEqualStrings("1999-12-31T23:59:59.500000", writeIsoTimestamp(&buf, -500000).?);
    try std.testing.expectEqualStrings("1969-07-20T20:17:40.123456", writeIsoTimestamp(&buf, -960867739876544).?);
    try std.testing.expectEqualStrings("1950-01-01T00:00:00.123456", writeIsoTimestamp(&buf, -1577836799876544).?);
    try std.testing.expectEqualStrings("1900-01-01T12:30:15.000007", writeIsoTimestamp(&buf, -3155628584999993).?);
    // Zero-fraction negative: no ".ffffff", and must stay exact (not shifted).
    try std.testing.expectEqualStrings("1999-12-31T23:59:59", writeIsoTimestamp(&buf, -1000000).?);
    // Positive path unchanged.
    try std.testing.expectEqualStrings("2024-01-15T10:30:45.123456", writeIsoTimestamp(&buf, 758629845123456).?);
}

test "writeIsoTimestampTz: the civil part plus the profile's UTC offset" {
    // Every expected string is `datetime.isoformat()` on the AWARE datetime the
    // object decode path builds from the same microseconds, which is the
    // guarantee that matters: a REST endpoint may render one row through either
    // path and the bytes must not depend on which.
    var buf: [40 + UTC_OFFSET_LEN]u8 = undefined;
    try std.testing.expectEqualStrings(
        "2000-01-01T00:00:00+00:00",
        writeIsoTimestampTz(&buf, 0).?,
    );
    try std.testing.expectEqualStrings(
        "2000-01-01T00:00:00.123456+00:00",
        writeIsoTimestampTz(&buf, 123_456).?,
    );
    try std.testing.expectEqualStrings(
        "2024-01-15T10:30:45.123456+00:00",
        writeIsoTimestampTz(&buf, 758_629_845_123_456).?,
    );
    // The negative-with-fraction case, where the offset must not disturb the
    // floor arithmetic the civil part depends on.
    try std.testing.expectEqualStrings(
        "1999-12-31T23:59:59.500000+00:00",
        writeIsoTimestampTz(&buf, -500000).?,
    );
    // A year off the calendar answers null rather than rendering a wrong one,
    // the same way the naive form does.
    try std.testing.expect(writeIsoTimestampTz(&buf, std.math.maxInt(i64)) == null);
}

test "writeIsoTimestampTz: a buffer too short for the offset answers null" {
    // The civil part fits and the offset does not. Answering null keeps a
    // truncated timestamp — which would parse as a DIFFERENT instant — out of
    // the document, rather than emitting the prefix that happened to fit.
    var exact: [19]u8 = undefined;
    try std.testing.expectEqualStrings("2000-01-01T00:00:00", writeIsoTimestamp(&exact, 0).?);
    try std.testing.expect(writeIsoTimestampTz(&exact, 0) == null);
}

test "writeIsoTime: a time outside the day is refused, not wrapped" {
    // `usec` is wire data. @divTrunc of a negative one is negative, and
    // @intCast of that to u32 wraps in ReleaseFast — rendering an hour of
    // 1193046 into the row — and panics in Debug. Both answers are wrong; null
    // is the one the caller already knows how to handle.
    var buf: [20]u8 = undefined;
    try std.testing.expect(writeIsoTime(&buf, -1) == null);
    try std.testing.expect(writeIsoTime(&buf, -86_400_000_000) == null);
    try std.testing.expect(writeIsoTime(&buf, std.math.minInt(i64)) == null);
    try std.testing.expect(writeIsoTime(&buf, 86_400_000_001) == null);
    try std.testing.expect(writeIsoTime(&buf, std.math.maxInt(i64)) == null);
    // The boundaries themselves still render: midnight, and the 24:00:00 that
    // PostgreSQL's own TIME range includes.
    try std.testing.expectEqualStrings("00:00:00", writeIsoTime(&buf, 0).?);
    try std.testing.expectEqualStrings("24:00:00", writeIsoTime(&buf, 86_400_000_000).?);
}

/// Fill the region of stack a following call will use with a recognisable
/// pattern, so that reading an uninitialised local there produces that pattern
/// rather than an accidental zero.
fn dirtyStack(comptime byte: u8) void {
    // bounded: a fixed scratch frame that exists only to be overwritten; nothing is read out of
    // it and no input reaches it.
    var scratch: [4096]u8 = @splat(byte);
    std.mem.doNotOptimizeAway(&scratch);
}

test "pgNumericToStr: a truncated NUMERIC renders zeros, not the stack" {
    // The header says eight base-10000 digits and the payload carries none.
    // That is a malformed value, and the only two honest renderings of it are a
    // refusal or the digits it did carry — never whatever the stack held where
    // the digit array happened to sit. So: render it twice with two different
    // patterns written over that stack first, and render the value that spells
    // the missing digits out as zeros, and require all three to agree.
    const truncated = [_]u8{ 0, 8, 0, 1, 0, 0, 0, 4 };
    var zero_filled: [8 + 16]u8 = @splat(0);
    @memcpy(zero_filled[0..8], &truncated);

    var buf_a: [288]u8 = undefined;
    var buf_b: [288]u8 = undefined;
    var buf_z: [288]u8 = undefined;

    dirtyStack(0xAA);
    const a = pgNumericToStr(&truncated, &buf_a) orelse return error.RefusedUnexpectedly;
    var keep: [288]u8 = undefined;
    @memcpy(keep[0..a.len], a);
    const kept = keep[0..a.len];

    dirtyStack(0x5C);
    const b = pgNumericToStr(&truncated, &buf_b) orelse return error.RefusedUnexpectedly;
    const z = pgNumericToStr(&zero_filled, &buf_z) orelse return error.RefusedUnexpectedly;

    try std.testing.expectEqualStrings(kept, b);
    try std.testing.expectEqualStrings(z, b);
}

test "writeIsoDate: days since 2000-01-01" {
    var buf: [16]u8 = undefined;
    try std.testing.expectEqualStrings("2000-01-01", writeIsoDate(&buf, 0).?);
    try std.testing.expectEqualStrings("2000-02-01", writeIsoDate(&buf, 31).?);
    try std.testing.expectEqualStrings("1999-12-31", writeIsoDate(&buf, -1).?);
    try std.testing.expectEqualStrings("2001-01-01", writeIsoDate(&buf, 366).?); // 2000 is leap
}

test "writeIsoTime: HH:MM:SS[.ffffff]" {
    var buf: [20]u8 = undefined;
    try std.testing.expectEqualStrings("00:00:00", writeIsoTime(&buf, 0).?);
    try std.testing.expectEqualStrings("01:01:01", writeIsoTime(&buf, 3_661_000_000).?);
    try std.testing.expectEqualStrings("10:30:45.123456", writeIsoTime(&buf, 37_845_123_456).?);
}

test "pgNumericToStr: decimal string with scale padding" {
    var buf: [128]u8 = undefined;
    // 123.456 → ndigits=2 weight=0 sign=0 dscale=3 digits=[123, 4560]
    const n1 = [_]u8{ 0, 2, 0, 0, 0, 0, 0, 3, 0, 123, 0x11, 0xD0 };
    try std.testing.expectEqualStrings("123.456", pgNumericToStr(&n1, &buf).?);
    // 0 → ndigits=0
    const zero = [_]u8{ 0, 0, 0, 0, 0, 0, 0, 0 };
    try std.testing.expectEqualStrings("0", pgNumericToStr(&zero, &buf).?);
    // -99.99 → ndigits=2 weight=0 sign=0x4000 dscale=2 digits=[99, 9900]
    const neg = [_]u8{ 0, 2, 0, 0, 0x40, 0, 0, 2, 0, 99, 0x26, 0xAC };
    try std.testing.expectEqualStrings("-99.99", pgNumericToStr(&neg, &buf).?);
    // 100 at scale 4 → ndigits=1 weight=0 sign=0 dscale=4 digits=[100] → "100.0000"
    const padded = [_]u8{ 0, 1, 0, 0, 0, 0, 0, 4, 0, 100 };
    try std.testing.expectEqualStrings("100.0000", pgNumericToStr(&padded, &buf).?);
}

test "pgNumericToStr: zero coefficient honors dscale (str(Decimal) fidelity)" {
    var buf: [128]u8 = undefined;
    // ndigits=0 with varying dscale. str(Decimal("0"))=="0",
    // str(Decimal("0.0000"))=="0.0000", str(Decimal("0.0000000"))=="0E-7".
    const z0 = [_]u8{ 0, 0, 0, 0, 0, 0, 0, 0 }; // dscale 0
    try std.testing.expectEqualStrings("0", pgNumericToStr(&z0, &buf).?);
    const z4 = [_]u8{ 0, 0, 0, 0, 0, 0, 0, 4 }; // dscale 4
    try std.testing.expectEqualStrings("0.0000", pgNumericToStr(&z4, &buf).?);
    const z6 = [_]u8{ 0, 0, 0, 0, 0, 0, 0, 6 }; // dscale 6 — last plain scale
    try std.testing.expectEqualStrings("0.000000", pgNumericToStr(&z6, &buf).?);
    const z7 = [_]u8{ 0, 0, 0, 0, 0, 0, 0, 7 }; // dscale 7 — scientific
    try std.testing.expectEqualStrings("0E-7", pgNumericToStr(&z7, &buf).?);
    const z10 = [_]u8{ 0, 0, 0, 0, 0, 0, 0, 10 }; // dscale 10 — scientific
    try std.testing.expectEqualStrings("0E-10", pgNumericToStr(&z10, &buf).?);
}

test "pgNumericToStr: 64-group (256-digit) NUMERIC round-trips without truncation" {
    var buf: [288]u8 = undefined;
    // 64 base-10000 integer groups, negative (weight=63, dscale=0). At the old
    // [256] buffer the last decimal digit was truncated. Bytes + expected string
    // generated from Python; str(Decimal(expected)) == expected.
    const big = [_]u8{ 0x00, 0x40, 0x00, 0x3f, 0x40, 0x00, 0x00, 0x00, 0x03, 0xe8, 0x04, 0x71, 0x04, 0xfa, 0x05, 0x83, 0x06, 0x0c, 0x06, 0x95, 0x07, 0x1e, 0x07, 0xa7, 0x08, 0x30, 0x08, 0xb9, 0x09, 0x42, 0x09, 0xcb, 0x0a, 0x54, 0x0a, 0xdd, 0x0b, 0x66, 0x0b, 0xef, 0x0c, 0x78, 0x0d, 0x01, 0x0d, 0x8a, 0x0e, 0x13, 0x0e, 0x9c, 0x0f, 0x25, 0x0f, 0xae, 0x10, 0x37, 0x10, 0xc0, 0x11, 0x49, 0x11, 0xd2, 0x12, 0x5b, 0x12, 0xe4, 0x13, 0x6d, 0x13, 0xf6, 0x14, 0x7f, 0x15, 0x08, 0x15, 0x91, 0x16, 0x1a, 0x16, 0xa3, 0x17, 0x2c, 0x17, 0xb5, 0x18, 0x3e, 0x18, 0xc7, 0x19, 0x50, 0x19, 0xd9, 0x1a, 0x62, 0x1a, 0xeb, 0x1b, 0x74, 0x1b, 0xfd, 0x1c, 0x86, 0x1d, 0x0f, 0x1d, 0x98, 0x1e, 0x21, 0x1e, 0xaa, 0x1f, 0x33, 0x1f, 0xbc, 0x20, 0x45, 0x20, 0xce, 0x21, 0x57, 0x21, 0xe0, 0x22, 0x69, 0x22, 0xf2, 0x23, 0x7b, 0x24, 0x04, 0x24, 0x8d, 0x25, 0x16, 0x25, 0x9f };
    const expected = "-1000113712741411154816851822195920962233237025072644278129183055319233293466360337403877401441514288442545624699483649735110524753845521565857955932606962066343648066176754689170287165730274397576771378507987812482618398853586728809894690839220935794949631";
    try std.testing.expectEqualStrings(expected, pgNumericToStr(&big, &buf).?);
}

test "pgNumericToStr: weight <= -2 leading zero groups (data-corruption regression)" {
    var buf: [128]u8 = undefined;
    // 0.00001234 = 1234 * 10000^-2 → ndigits=1 weight=-2 sign=0 dscale=8 digits=[1234].
    // Bug rendered this "0.12340000" (10^4× too large). Adjusted exp -5 ≥ -6 →
    // Decimal.__str__ keeps plain form "0.00001234".
    const n1 = [_]u8{ 0, 1, 0xFF, 0xFE, 0, 0, 0, 8, 0x04, 0xD2 };
    try std.testing.expectEqualStrings("0.00001234", pgNumericToStr(&n1, &buf).?);
    // 0.000000005 = 5000 * 10000^-3 → ndigits=1 weight=-3 sign=0 dscale=9 digits=[5000].
    // Bug rendered "0.500000000". Value is 5e-9; adjusted exp -9 < -6 → str(Decimal)
    // is scientific "5E-9".
    const n2 = [_]u8{ 0, 1, 0xFF, 0xFD, 0, 0, 0, 9, 0x13, 0x88 };
    try std.testing.expectEqualStrings("5E-9", pgNumericToStr(&n2, &buf).?);
    // 0.0001 = 1 * 10000^-1 → weight=-1, adjusted -4 → plain "0.0001".
    const n3 = [_]u8{ 0, 1, 0xFF, 0xFF, 0, 0, 0, 4, 0, 1 };
    try std.testing.expectEqualStrings("0.0001", pgNumericToStr(&n3, &buf).?);
    // 0.00000001 = 1e-8 = 1 * 10000^-2 → dscale=8, adjusted -8 < -6 → "1E-8".
    const n4 = [_]u8{ 0, 1, 0xFF, 0xFE, 0, 0, 0, 8, 0, 1 };
    try std.testing.expectEqualStrings("1E-8", pgNumericToStr(&n4, &buf).?);
    // 0.000012 = 1200 * 10000^-2 → weight=-2 dscale=6, adjusted -5 → plain "0.000012".
    const n5 = [_]u8{ 0, 1, 0xFF, 0xFE, 0, 0, 0, 6, 0x04, 0xB0 };
    try std.testing.expectEqualStrings("0.000012", pgNumericToStr(&n5, &buf).?);
    // 0.0000000050 = 5000 * 10000^-3 rendered at dscale=10 → the trailing zero is
    // significant, so str(Decimal) is "5.0E-9".
    const n6 = [_]u8{ 0, 1, 0xFF, 0xFD, 0, 0, 0, 10, 0x13, 0x88 };
    try std.testing.expectEqualStrings("5.0E-9", pgNumericToStr(&n6, &buf).?);
}

test "pgNumericToStr: int_digits > nd underflow guard (10000.00)" {
    var buf: [128]u8 = undefined;
    // 10000.00 = 1 * 10000^1 → ndigits=1 weight=1 sign=0 dscale=2 digits=[1].
    // int_digits (=2) > nd (=1): the old `for (int_digits..nd)` reversed range
    // safety-panicked. Must render "10000.00".
    const n1 = [_]u8{ 0, 1, 0, 1, 0, 0, 0, 2, 0, 1 };
    try std.testing.expectEqualStrings("10000.00", pgNumericToStr(&n1, &buf).?);
    // 32 integer digits + fractional: 12345678901234567890123456789012.50
    //   = 8 base-10000 integer groups + one fractional group, weight=7 dscale=2.
    const big = [_]u8{
        0, 9, // ndigits=9
        0, 7, // weight=7 → 8 integer groups
        0, 0, // sign=+
        0, 2, // dscale=2
        0x04, 0xD2, // 1234
        0x16, 0x2E, // 5678
        0x23, 0x34, // 9012
        0x0D, 0x80, // 3456
        0x1E, 0xD2, // 7890
        0x04, 0xD2, // 1234
        0x16, 0x2E, // 5678
        0x23, 0x34, // 9012
        0x13, 0x88, // 5000 (fractional group → ".50")
    };
    try std.testing.expectEqualStrings("12345678901234567890123456789012.50", pgNumericToStr(&big, &buf).?);
}

test "writeIsoTimestamp: rejects out-of-range (BC) years" {
    var buf: [40]u8 = undefined;
    // A large-negative µs offset lands before year 1 (proleptic Gregorian BC).
    // PG can store it; Python datetime cannot → must return null (caller falls back).
    try std.testing.expectEqual(@as(?[]const u8, null), writeIsoTimestamp(&buf, -100_000_000_000_000_000));
    // Year 0000 (a BC year in proleptic terms) also rejected.
    // 2000-01-01 minus 2000 years worth of days · 86400 · 1e6 lands < year 1.
    try std.testing.expectEqual(@as(?[]const u8, null), writeIsoTimestamp(&buf, -63_100_000_000_000_000));
}

test "pgNumericToStr: NaN / Infinity / -Infinity special values" {
    var buf: [16]u8 = undefined;
    // Special values: ndigits=0, weight=0, dscale=0, only the sign word varies.
    const nan = [_]u8{ 0, 0, 0, 0, 0xC0, 0x00, 0, 0 };
    try std.testing.expectEqualStrings("NaN", pgNumericToStr(&nan, &buf).?);
    const pinf = [_]u8{ 0, 0, 0, 0, 0xD0, 0x00, 0, 0 };
    try std.testing.expectEqualStrings("Infinity", pgNumericToStr(&pinf, &buf).?);
    const ninf = [_]u8{ 0, 0, 0, 0, 0xF0, 0x00, 0, 0 };
    try std.testing.expectEqualStrings("-Infinity", pgNumericToStr(&ninf, &buf).?);
}

test "pgMoneyToStr: sign preserved for |value| < $1" {
    var buf: [32]u8 = undefined;
    try std.testing.expectEqualStrings("-0.50", pgMoneyToStr(-50, &buf).?);
    try std.testing.expectEqualStrings("-0.01", pgMoneyToStr(-1, &buf).?);
    try std.testing.expectEqualStrings("-0.99", pgMoneyToStr(-99, &buf).?);
    try std.testing.expectEqualStrings("0.50", pgMoneyToStr(50, &buf).?);
    try std.testing.expectEqualStrings("0.00", pgMoneyToStr(0, &buf).?);
    try std.testing.expectEqualStrings("123.45", pgMoneyToStr(12345, &buf).?);
    try std.testing.expectEqualStrings("-123.45", pgMoneyToStr(-12345, &buf).?);
    try std.testing.expectEqualStrings("-1.00", pgMoneyToStr(-100, &buf).?);
}

test "pgMacaddrToStr: 6-byte and 8-byte colon-hex" {
    var buf: [24]u8 = undefined;
    const mac6 = [_]u8{ 0x08, 0x00, 0x2b, 0x01, 0x02, 0x03 };
    try std.testing.expectEqualStrings("08:00:2b:01:02:03", pgMacaddrToStr(&mac6, &buf).?);
    const mac8 = [_]u8{ 0x08, 0x00, 0x2b, 0x01, 0x02, 0x03, 0x04, 0x05 };
    try std.testing.expectEqualStrings("08:00:2b:01:02:03:04:05", pgMacaddrToStr(&mac8, &buf).?);
    const bad = [_]u8{ 0x08, 0x00, 0x2b };
    try std.testing.expectEqual(@as(?[]const u8, null), pgMacaddrToStr(&bad, &buf));
}

test "pgUuidToStr: canonical lowercase hyphenated" {
    var buf: [36]u8 = undefined;
    const bytes = [_]u8{ 0x55, 0x0e, 0x84, 0x00, 0xe2, 0x9b, 0x41, 0xd4, 0xa7, 0x16, 0x44, 0x66, 0x55, 0x44, 0x00, 0x00 };
    try std.testing.expectEqualStrings("550e8400-e29b-41d4-a716-446655440000", pgUuidToStr(&bytes, &buf).?);
    const zero: [16]u8 = @splat(0);
    try std.testing.expectEqualStrings("00000000-0000-0000-0000-000000000000", pgUuidToStr(&zero, &buf).?);
}

test "compactJson: strips insignificant whitespace, preserves in-string" {
    var out: [128]u8 = undefined;
    const a = "{\"a\": 1, \"b\": [2, 3]}";
    try std.testing.expectEqualStrings("{\"a\":1,\"b\":[2,3]}", out[0..compactJson(a, &out)]);
    // whitespace inside a string value is preserved
    const b = "{\"name\": \"John  Doe\"}";
    try std.testing.expectEqualStrings("{\"name\":\"John  Doe\"}", out[0..compactJson(b, &out)]);
    // escaped quote inside string doesn't end the string early
    const c = "{\"q\": \"a\\\" b\"}";
    try std.testing.expectEqualStrings("{\"q\":\"a\\\" b\"}", out[0..compactJson(c, &out)]);
}

test "inetPayloadDefect: the payloads the object path refuses, and why" {
    // Well formed: an INET with host bits (an interface), a CIDR network.
    try std.testing.expect(inetPayloadDefect(&[_]u8{ 2, 24, 0, 4, 10, 1, 2, 3 }) == null);
    try std.testing.expect(inetPayloadDefect(&[_]u8{ 2, 24, 1, 4, 10, 1, 2, 0 }) == null);
    try std.testing.expect(inetPayloadDefect(&[_]u8{ 2, 0, 1, 4, 0, 0, 0, 0 }) == null);
    // A CIDR with a host bit set, by the prefix it says.
    const host = inetPayloadDefect(&[_]u8{ 2, 24, 1, 4, 10, 1, 2, 3 }).?;
    try std.testing.expectEqual(CidrDefect.host_bits_set, host.defect);
    try std.testing.expect(host.is_cidr);
    try std.testing.expectEqual(@as(u8, 24), host.prefix);
    try std.testing.expectEqual(@as(usize, 32), host.max_bits);
    const host0 = inetPayloadDefect(&[_]u8{ 2, 0, 1, 4, 0, 0, 0, 1 }).?;
    try std.testing.expectEqual(CidrDefect.host_bits_set, host0.defect);
    // One past the family's width, for both types and both families.
    const wide4 = inetPayloadDefect(&[_]u8{ 2, 33, 0, 4, 10, 1, 2, 3 }).?;
    try std.testing.expectEqual(CidrDefect.prefix_too_long, wide4.defect);
    try std.testing.expect(!wide4.is_cidr);
    const wide6 = inetPayloadDefect(&([_]u8{ 3, 129, 1, 16 } ++ @as([16]u8, @splat(0)))).?;
    try std.testing.expectEqual(CidrDefect.prefix_too_long, wide6.defect);
    try std.testing.expectEqual(@as(usize, 128), wide6.max_bits);
    // Short, or a family and length it does not decode: not this refusal.
    try std.testing.expect(inetPayloadDefect(&[_]u8{ 2, 24, 1 }) == null);
    try std.testing.expect(inetPayloadDefect(&[_]u8{ 2, 24, 1, 4, 10 }) == null);
    try std.testing.expect(inetPayloadDefect(&[_]u8{ 9, 24, 1, 4, 10, 1, 2, 3 }) == null);
}

test "jsonText: the shared arms, and null for an OID it does not render" {
    var buf: [JSON_TEXT_MAX]u8 = undefined;
    var money: [8]u8 = undefined;
    std.mem.writeInt(i64, &money, -50, .big);
    try std.testing.expectEqualStrings("-0.50", jsonText(790, &money, &buf).?.string);
    try std.testing.expect(jsonText(790, money[0..7], &buf).? == .malformed);
    const inet = [_]u8{ 2, 32, 0, 4, 192, 0, 2, 1 };
    try std.testing.expectEqualStrings("192.0.2.1", jsonText(869, &inet, &buf).?.string);
    // An INET's shorter prefix is part of its value, host bits and all.
    const inet24 = [_]u8{ 2, 24, 0, 4, 192, 0, 2, 33 };
    try std.testing.expectEqualStrings("192.0.2.33/24", jsonText(869, &inet24, &buf).?.string);
    const inet6_64 = [_]u8{ 3, 64, 0, 16, 0x20, 0x01, 0x0d, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0xde, 0xad, 0xbe, 0xef };
    try std.testing.expectEqualStrings("2001:0db8:0000:0000:0000:0000:dead:beef/64", jsonText(869, &inet6_64, &buf).?.string);
    // A prefix wider than the family is malformed, never rendered.
    const inet33 = [_]u8{ 2, 33, 0, 4, 192, 0, 2, 1 };
    try std.testing.expect(jsonText(869, &inet33, &buf).? == .malformed);
    // A CIDR is a network: its prefix always spelled, and a payload with a
    // host bit set past the prefix is malformed, as the object path says.
    const cidr24 = [_]u8{ 2, 24, 1, 4, 192, 0, 2, 0 };
    try std.testing.expectEqualStrings("192.0.2.0/24", jsonText(650, &cidr24, &buf).?.string);
    const cidr32 = [_]u8{ 2, 32, 1, 4, 192, 0, 2, 1 };
    try std.testing.expectEqualStrings("192.0.2.1/32", jsonText(650, &cidr32, &buf).?.string);
    const cidr24_host = [_]u8{ 2, 24, 1, 4, 192, 0, 2, 1 };
    try std.testing.expect(jsonText(650, &cidr24_host, &buf).? == .malformed);
    const cidr6_64_host = [_]u8{ 3, 64, 1, 16, 0x20, 0x01, 0x0d, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1 };
    try std.testing.expect(jsonText(650, &cidr6_64_host, &buf).? == .malformed);
    const cidr6_129 = [_]u8{ 3, 129, 1, 16, 0x20, 0x01, 0x0d, 0xb8, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0 };
    try std.testing.expect(jsonText(650, &cidr6_129, &buf).? == .malformed);
    var lsn: [8]u8 = undefined;
    std.mem.writeInt(u64, &lsn, 0x16_B374D848, .big);
    try std.testing.expectEqualStrings("16/B374D848", jsonText(3220, &lsn, &buf).?.string);
    var interval: [16]u8 = @splat(0);
    std.mem.writeInt(i64, interval[0..8], 3_500_000, .big);
    std.mem.writeInt(i32, interval[8..12], 1, .big);
    try std.testing.expectEqualStrings("P1DT3.500000S", jsonText(1186, &interval, &buf).?.string);
    var date: [4]u8 = undefined;
    std.mem.writeInt(i32, &date, std.math.maxInt(i32), .big);
    try std.testing.expect(jsonText(1082, &date, &buf).? == .null_value);
    try std.testing.expectEqual(@as(?JsonText, null), jsonText(25, "text", &buf));
    // oid 4294967295 and xid8's top value are unsigned, never a negative number.
    try std.testing.expectEqualStrings("4294967295", jsonText(26, &[_]u8{ 0xff, 0xff, 0xff, 0xff }, &buf).?.number);
    try std.testing.expectEqualStrings("18446744073709551615", jsonText(5069, &@as([8]u8, @splat(0xff)), &buf).?.number);
    try std.testing.expectEqualStrings("576463425", jsonText(2205, "\"\\\"A", &buf).?.number);
    try std.testing.expect(jsonText(28, "abc", &buf).? == .malformed);
    try std.testing.expectEqualStrings("(4294967295,65535)", jsonText(27, &@as([6]u8, @splat(0xff)), &buf).?.string);
    try std.testing.expect(jsonText(27, &@as([5]u8, @splat(0)), &buf).? == .malformed);
}

test "bitCount/writeBitDigits: the digits, and a header the payload cannot hold" {
    const bits = [_]u8{ 0, 0, 0, 10, 0b1011_0011, 0b0100_0000 };
    const n = bitCount(&bits).?;
    try std.testing.expectEqual(@as(usize, 10), n);
    var out: [10]u8 = undefined;
    writeBitDigits(&bits, n, &out);
    try std.testing.expectEqualStrings("1011001101", &out);
    try std.testing.expectEqual(@as(?usize, null), bitCount(&[_]u8{ 0, 0, 0, 17, 0xff, 0xff }));
    try std.testing.expectEqual(@as(?usize, null), bitCount(&[_]u8{ 0xff, 0xff, 0xff, 0xff }));
}

test "floatText: Python repr notation, each width's shortest digits" {
    var b: [FLOAT_TEXT_MAX]u8 = undefined;
    const cases64 = [_]struct { v: f64, s: []const u8 }{
        .{ .v = 1.0, .s = "1.0" },
        .{ .v = -0.0, .s = "-0.0" },
        .{ .v = 0.0, .s = "0.0" },
        .{ .v = 0.1, .s = "0.1" },
        .{ .v = 100.0, .s = "100.0" },
        .{ .v = 0.0001, .s = "0.0001" },
        .{ .v = 1e-05, .s = "1e-05" },
        .{ .v = 1.5e-07, .s = "1.5e-07" },
        .{ .v = 1e15, .s = "1000000000000000.0" },
        .{ .v = 1e16, .s = "1e+16" },
        .{ .v = 1.7976931348623157e308, .s = "1.7976931348623157e+308" },
        .{ .v = 5e-324, .s = "5e-324" },
        .{ .v = 123456.789, .s = "123456.789" },
    };
    for (cases64) |c| try std.testing.expectEqualStrings(c.s, floatText(f64, c.v, &b).?);
    try std.testing.expectEqualStrings("0.1", floatText(f32, 0.1, &b).?);
    try std.testing.expectEqualStrings("3.4028235e+38", floatText(f32, std.math.floatMax(f32), &b).?);
    try std.testing.expectEqualStrings("1e-45", floatText(f32, std.math.floatTrueMin(f32), &b).?);
    try std.testing.expectEqual(@as(?[]const u8, null), floatText(f64, std.math.nan(f64), &b));
    try std.testing.expectEqual(@as(?[]const u8, null), floatText(f32, -std.math.inf(f32), &b));
    try std.testing.expectEqual(@as(f64, 0.1), float4AsDouble(0.1));
}

test "jsonText: a non-finite float is the bare token that reads back as the float" {
    var buf: [JSON_TEXT_MAX]u8 = undefined;
    const Case = struct { oid: i32, bits: u64, want: []const u8 };
    const cases = [_]Case{
        .{ .oid = 701, .bits = @bitCast(std.math.nan(f64)), .want = "NaN" },
        .{ .oid = 701, .bits = @bitCast(std.math.inf(f64)), .want = "Infinity" },
        .{ .oid = 701, .bits = @bitCast(-std.math.inf(f64)), .want = "-Infinity" },
    };
    for (cases) |c| {
        var wire: [8]u8 = undefined;
        std.mem.writeInt(u64, &wire, c.bits, .big);
        try std.testing.expectEqualStrings(c.want, jsonText(c.oid, &wire, &buf).?.number);
    }
    const f4 = [_]struct { v: f32, want: []const u8 }{
        .{ .v = std.math.nan(f32), .want = "NaN" },
        .{ .v = std.math.inf(f32), .want = "Infinity" },
        .{ .v = -std.math.inf(f32), .want = "-Infinity" },
    };
    for (f4) |c| {
        var wire: [4]u8 = undefined;
        std.mem.writeInt(u32, &wire, @bitCast(c.v), .big);
        try std.testing.expectEqualStrings(c.want, jsonText(700, &wire, &buf).?.number);
    }
}

test "jsonDocument: compact text, jsonb past its version byte" {
    var out: [64]u8 = undefined;
    const n = try jsonDocument(3802, "\x01{\"a\": [1, 2], \"b\": \"x y\"}", &out);
    try std.testing.expectEqualStrings("{\"a\":[1,2],\"b\":\"x y\"}", out[0..n]);
    try std.testing.expectError(error.Malformed, jsonDocument(3802, "", &out));
    try std.testing.expectError(error.Malformed, jsonDocument(3802, "\x02{}", &out));
    try std.testing.expectError(error.NoSpace, jsonDocument(114, "[1, 2]", out[0..3]));
}
