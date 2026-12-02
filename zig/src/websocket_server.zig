// websocket_server.zig — RFC 6455 WebSocket protocol for the Zig HTTP server.
//
// Handles:
//   - HTTP upgrade handshake (101 Switching Protocols)
//   - Frame parsing (text, binary, ping, pong, close)
//   - Frame writing (no masking for server→client)
//   - Client frame unmasking (XOR with 4-byte key)
//   - Python handler bridge via C API

const std = @import("std");
const py = @import("py.zig");
const metrics = @import("metrics_py.zig");
const router_mod = @import("router.zig");
const path_param = @import("path_param.zig");
const c = py.c;

const Sha1 = std.crypto.hash.Sha1;

const allocator = std.heap.c_allocator;

// ── Native observability ────────────────────────────────────────────────────
// A always-on counter (visible in the Prometheus scrape) for frames the
// server rejected as malformed/non-conformant — unmasked client frames,
// oversized/fragmented control frames, over-limit payloads. Lets operators
// see hostile or broken clients; a rising rate is a signal, not noise.
//
// Registered on first use under a `metrics.Once`: every connection thread that
// reaches a bump while another is still registering waits for the counter, so
// no rejection is dropped from the count.
var _ws_metrics: metrics.Once = .{};
var _ws_rejected_counter: ?*metrics.DynCounter = null;
var _ws_admission_rejected_counter: ?*metrics.DynCounter = null;

fn registerWsMetrics() void {
    @atomicStore(?*metrics.DynCounter, &_ws_rejected_counter, metrics.registerCounter(
        "hyperdjango_ws_frames_rejected_total",
        "WebSocket frames rejected as malformed/non-conformant (RFC 6455 violations or over-limit).",
    ), .release);
    @atomicStore(?*metrics.DynCounter, &_ws_admission_rejected_counter, metrics.registerCounter(
        "hyperdjango_ws_admission_rejected_total",
        "WebSocket upgrades refused with 503 because the connection cap was already reached.",
    ), .release);
}

fn initWsMetrics() void {
    _ws_metrics.run(registerWsMetrics);
}

/// Tally one frame rejected as malformed or over a limit.
pub fn noteFrameRejected() void {
    initWsMetrics();
    if (@atomicLoad(?*metrics.DynCounter, &_ws_rejected_counter, .acquire)) |cnt| cnt.inc(1);
}

/// Tally one upgrade refused because the connection cap was reached.
pub fn noteAdmissionRejected() void {
    initWsMetrics();
    if (@atomicLoad(?*metrics.DynCounter, &_ws_admission_rejected_counter, .acquire)) |cnt| cnt.inc(1);
}

// ── Admission control ───────────────────────────────────────────────────────
//
// Nothing bounded the number of live WebSocket connections. In the default
// shared-loop model the only ceiling was file descriptors and memory; in
// thread mode each connection pins an accept worker for its lifetime, so a
// client could open exactly THREAD_POOL_SIZE sockets and the HTTP server would
// stop answering entirely — no 503, no log line, just silence.
//
// A slot is taken BEFORE the 101 (in the same gate as the route lookup) so a
// refusal is a 503 the client and every proxy can see, and it costs neither a
// handshake nor a connection registry entry. Ownership then follows the
// connection: handleWebSocket either transfers the slot to the WsConn (released
// by releaseConnection, which is already exactly-once via the `released`
// atomic, and therefore covers a clean close, an abandoned handler and a TCP
// reset alike) or releases it itself on a path that never registers one.

var active_ws: std.atomic.Value(usize) = std.atomic.Value(usize).init(0);
/// Sentinel meaning "the configured cap has not been read from the environment
/// yet"; 0 after resolution means unlimited.
const WS_MAX_UNRESOLVED: usize = std.math.maxInt(usize);
var ws_max_connections: std.atomic.Value(usize) = std.atomic.Value(usize).init(WS_MAX_UNRESOLVED);

/// The declared default of WEBSOCKET_MAX_CONNECTIONS. conf.py mirrors it as
/// DEFAULT_WEBSOCKET_MAX_CONNECTIONS and a test pins the pair.
pub const DEFAULT_WS_MAX_CONNECTIONS: usize = 10_000;

/// The configured ceiling on live WebSocket connections, 0 for unlimited.
/// Published by the settings→native bridge as HYPER_WEBSOCKET_MAX_CONNECTIONS
/// (already reduced there to fit the worker pool in thread mode), read once and
/// cached.
///
/// Zero is a real answer here — "no admission limit at all" — so a value the
/// reader cannot use must never decay into it. The strict reader accepts only a
/// plain run of digits, names a rejected value on stderr, and falls back to the
/// declared default cap: a typo leaves the limit in force rather than switching
/// it off, and never takes the endpoint offline either. A server started
/// without the bridge (no variable at all) gets the same declared default.
fn wsMaxConnections() usize {
    const cached = ws_max_connections.load(.acquire);
    if (cached != WS_MAX_UNRESOLVED) return cached;
    const raw = py.envUnsigned("HYPER_WEBSOCKET_MAX_CONNECTIONS", DEFAULT_WS_MAX_CONNECTIONS);
    // A value past usize (only possible on a 32-bit target) or equal to the
    // unresolved sentinel is a cap no host can reach; it keeps the limit on.
    const limit: usize = if (raw >= WS_MAX_UNRESOLVED) WS_MAX_UNRESOLVED - 1 else @intCast(raw);
    ws_max_connections.store(limit, .release);
    return limit;
}

/// Re-resolve the admission cap and report it, for the server's single
/// configuration pass and the snapshot it publishes. The cached value is
/// dropped first: these are resolved once per SERVER, not once per process, so
/// a second server started in the same process with different settings gets
/// the settings it was started with rather than the first server's.
pub fn resolveMaxConnections() usize {
    ws_max_connections.store(WS_MAX_UNRESOLVED, .release);
    return wsMaxConnections();
}

/// Re-resolve the outbound high-water mark and report it, same reason.
pub fn resolveSendHighWater() usize {
    ws_send_high_water_cached.store(0, .release);
    return sendHighWater();
}

/// Take an admission slot, or report that the server is at capacity.
pub fn tryAcquireWsSlot() bool {
    const max = wsMaxConnections();
    if (max == 0) {
        _ = active_ws.fetchAdd(1, .acq_rel);
        return true;
    }
    var cur = active_ws.load(.acquire);
    while (true) {
        if (cur >= max) {
            noteAdmissionRejected();
            return false;
        }
        cur = active_ws.cmpxchgWeak(cur, cur + 1, .acq_rel, .acquire) orelse return true;
    }
}

/// Return an admission slot. Exactly one call per successful acquire.
pub fn releaseWsSlot() void {
    _ = active_ws.fetchSub(1, .acq_rel);
}

/// Live WebSocket connections holding a slot — what the shutdown drain waits
/// for alongside in-flight requests.
pub fn activeConnections() usize {
    return active_ws.load(.acquire);
}

/// _ws_active_count() -> int — live WebSocket connections holding a slot.
pub fn ws_active_count(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return py.newInt(@intCast(activeConnections()));
}

/// Disable Nagle's algorithm on a connection's socket (IPPROTO_TCP=6,
/// TCP_NODELAY=1 — same numeric values on Linux and macOS). Best-effort:
/// a WebSocket connection is still fully functional without it, just
/// with slightly higher latency on small frames, so a failure here isn't
/// fatal to the connection.
fn setTcpNoDelay(stream: py.NetStream) void {
    var optval: c_int = 1;
    _ = std.c.setsockopt(stream.handle, @as(c_int, std.posix.IPPROTO.TCP), @as(c_int, std.posix.TCP.NODELAY), &optval, @sizeOf(c_int));
}

// ── WebSocket Frame Opcodes ──────────────────────────────────────────────────

pub const Opcode = enum(u4) {
    continuation = 0x0,
    text = 0x1,
    binary = 0x2,
    close = 0x8,
    ping = 0x9,
    pong = 0xA,
    _,
};

pub const Frame = struct {
    fin: bool,
    rsv1: bool = false, // Used by permessage-deflate
    opcode: Opcode,
    payload: []const u8,
    owned: bool = false,

    pub fn deinit(self: *Frame) void {
        if (self.owned) {
            allocator.free(self.payload);
        }
    }
};

// ── WebSocket Configuration ──────────────────────────────────────────────────

/// Maximum message size (bytes). Configurable via _server_set_ws_config.
pub var max_message_size: u64 = 16 * 1024 * 1024; // 16 MB default

/// Server-initiated ping interval (nanoseconds). 0 = disabled.
/// Default 30s — standard WebSocket keepalive interval.
pub var ping_interval_ns: i128 = 30 * std.time.ns_per_s;

/// Pong timeout — close connection if no pong received within this time.
/// Default 120s — generous for mobile/wireless/laptop lid-close scenarios.
/// Most clients reconnect automatically after brief network interruptions.
pub var pong_timeout_ns: i128 = 120 * std.time.ns_per_s;

// ── WebSocket Handshake ──────────────────────────────────────────────────────

const WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

/// Check if an HTTP request is a WebSocket upgrade request.
/// Scans headers for Connection: Upgrade and Upgrade: websocket.
pub fn isWebSocketUpgrade(headers: []const u8) bool {
    var has_upgrade = false;
    var has_websocket = false;

    var line_it = std.mem.splitSequence(u8, headers, "\r\n");
    while (line_it.next()) |line| {
        if (line.len == 0) break;
        if (std.mem.find(u8, line, ":")) |colon| {
            const name = std.mem.trim(u8, line[0..colon], " ");
            const value = std.mem.trim(u8, line[colon + 1 ..], " ");

            if (std.ascii.eqlIgnoreCase(name, "connection")) {
                // Connection header can be comma-separated: "keep-alive, Upgrade"
                var val_it = std.mem.splitScalar(u8, value, ',');
                while (val_it.next()) |part| {
                    if (std.ascii.eqlIgnoreCase(std.mem.trim(u8, part, " "), "upgrade")) {
                        has_upgrade = true;
                    }
                }
            }
            if (std.ascii.eqlIgnoreCase(name, "upgrade")) {
                if (std.ascii.eqlIgnoreCase(value, "websocket")) {
                    has_websocket = true;
                }
            }
        }
    }

    return has_upgrade and has_websocket;
}

/// Extract Sec-WebSocket-Key from headers.
pub fn getWebSocketKey(headers: []const u8) ?[]const u8 {
    var line_it = std.mem.splitSequence(u8, headers, "\r\n");
    while (line_it.next()) |line| {
        if (line.len == 0) break;
        if (std.mem.find(u8, line, ":")) |colon| {
            const name = std.mem.trim(u8, line[0..colon], " ");
            if (std.ascii.eqlIgnoreCase(name, "sec-websocket-key")) {
                return std.mem.trim(u8, line[colon + 1 ..], " ");
            }
        }
    }
    return null;
}

/// RFC 6455 §4.1: Sec-WebSocket-Key is a base64-encoded 16-byte nonce, i.e.
/// EXACTLY 24 standard-base64 characters ending in a single '=' pad. A key that
/// is not a well-formed 16-byte nonce produces a Sec-WebSocket-Accept the client
/// will reject — but only AFTER we have already committed the socket to the
/// upgrade, so validate it while the connection is still plain HTTP and a 400 is
/// still available.
pub fn isValidWebSocketKey(key: []const u8) bool {
    if (key.len != 24) return false;
    // bounded: a WebSocket key is base64 of exactly sixteen bytes, and the line above refuses
    // any key that is not the 24 characters that encodes to.
    var decoded: [16]u8 = undefined;
    const dec = std.base64.standard.Decoder;
    const n = dec.calcSizeForSlice(key) catch return false;
    if (n != 16) return false;
    dec.decode(&decoded, key) catch return false;
    return true;
}

/// The handshake headers whose duplication changes who the request appears to be
/// or which protocol it speaks. First-wins vs last-wins can differ between an
/// edge proxy, this server and the application guard, so a repeat is a request
/// smuggling-shaped ambiguity we refuse rather than resolve.
const SECURITY_HEADERS = [_][]const u8{
    "authorization",
    "origin",
    "sec-websocket-key",
    "sec-websocket-version",
};

/// True if any of SECURITY_HEADERS appears more than once in the header block.
pub fn hasDuplicateSecurityHeader(headers: []const u8) bool {
    // bounded: one flag per name in the compile-time SECURITY_HEADERS list, and the loop below
    // indexes it only by a position in that same list.
    var seen: [SECURITY_HEADERS.len]bool = @splat(false);
    var line_it = std.mem.splitSequence(u8, headers, "\r\n");
    while (line_it.next()) |line| {
        if (line.len == 0) break;
        const colon = std.mem.findScalar(u8, line, ':') orelse continue;
        const name = std.mem.trim(u8, line[0..colon], " \t");
        for (SECURITY_HEADERS, 0..) |candidate, i| {
            if (!std.ascii.eqlIgnoreCase(name, candidate)) continue;
            if (seen[i]) return true;
            seen[i] = true;
            break;
        }
    }
    return false;
}

/// Compute the Sec-WebSocket-Accept value from the client's key.
// bounded: base64 of a twenty-byte SHA-1 digest is exactly 28 characters, whatever the client
// key was.
pub fn computeAcceptKey(client_key: []const u8) [28]u8 {
    // SHA-1(client_key + magic)
    var hasher = Sha1.init(.{});
    hasher.update(client_key);
    hasher.update(WS_MAGIC);
    const hash = hasher.finalResult();

    // Base64 encode the 20-byte hash → 28 chars
    // bounded: base64 of the twenty-byte digest above is exactly 28 characters, and the encoder
    // is given this array by its own length.
    var result: [28]u8 = undefined;
    _ = std.base64.standard.Encoder.encode(&result, &hash);
    return result;
}

/// Select the WebSocket subprotocol to echo in the handshake.
/// RFC 6455 §4.2.2: the server MUST select AT MOST ONE of the client's offered
/// subprotocols. The client sends a comma-separated preference list; we pick the
/// first offered token (a reasonable default preference order) and return only
/// that single value, so the handshake never echoes the whole list back (which
/// would be a conformance violation). Returns null if the header is absent or
/// carries no non-empty token.
pub fn getWebSocketProtocol(headers: []const u8) ?[]const u8 {
    var line_it = std.mem.splitSequence(u8, headers, "\r\n");
    while (line_it.next()) |line| {
        if (line.len == 0) break;
        if (std.mem.find(u8, line, ":")) |colon| {
            const name = std.mem.trim(u8, line[0..colon], " ");
            if (std.ascii.eqlIgnoreCase(name, "sec-websocket-protocol")) {
                const raw = std.mem.trim(u8, line[colon + 1 ..], " ");
                // Take only the first comma-separated token — exactly one.
                var proto_it = std.mem.splitScalar(u8, raw, ',');
                const first = std.mem.trim(u8, proto_it.next() orelse raw, " ");
                if (first.len == 0) return null;
                return first;
            }
        }
    }
    return null;
}

/// Extract Sec-WebSocket-Extensions header.
pub fn getWebSocketExtensions(headers: []const u8) ?[]const u8 {
    var line_it = std.mem.splitSequence(u8, headers, "\r\n");
    while (line_it.next()) |line| {
        if (line.len == 0) break;
        if (std.mem.find(u8, line, ":")) |colon| {
            const name = std.mem.trim(u8, line[0..colon], " ");
            if (std.ascii.eqlIgnoreCase(name, "sec-websocket-extensions")) {
                return std.mem.trim(u8, line[colon + 1 ..], " ");
            }
        }
    }
    return null;
}

/// Send the 101 Switching Protocols handshake response.
/// Optionally includes Sec-WebSocket-Protocol and Sec-WebSocket-Extensions.
pub fn sendHandshake(stream: py.NetStream, client_key: []const u8) !void {
    try sendHandshakeEx(stream, client_key, null, false);
}

/// The longest `Sec-WebSocket-Protocol` token this server will echo.
///
/// The value is the client's, so it has no length this process chooses. A
/// subprotocol name is a token registered with IANA and the longest real one is
/// a few dozen bytes; a request naming a longer one is refused BEFORE the 101
/// (`isEchoableSubprotocol`, checked on the pre-upgrade ladder), because after
/// the 101 there is no status left to refuse with. The ceiling also makes the
/// handshake buffer's bound provable rather than assumed.
pub const MAX_SUBPROTOCOL_LEN: usize = 256;

/// Whether this subprotocol can be echoed in the handshake as the client sent
/// it. The pre-upgrade ladder answers 400 when it cannot: echoing a TRUNCATED
/// subprotocol would name one the client never offered, which RFC 6455 §4.1
/// requires the client to fail the connection over — after we had already
/// committed to a 101 and taken an admission slot.
pub fn isEchoableSubprotocol(subprotocol: ?[]const u8) bool {
    const proto = subprotocol orelse return true;
    return proto.len <= MAX_SUBPROTOCOL_LEN;
}

/// Extended handshake with subprotocol and extension negotiation.
pub fn sendHandshakeEx(
    stream: py.NetStream,
    client_key: []const u8,
    subprotocol: ?[]const u8,
    deflate: bool,
) !void {
    const accept_key = computeAcceptKey(client_key);

    // bounded: 142 bytes of status line, Upgrade, Connection and the 28-byte
    // Accept value, plus at most 24 + MAX_SUBPROTOCOL_LEN + 2 for the echoed
    // subprotocol (the ladder refused a longer one pre-101), plus 104 for the
    // extension line and 2 for the final CRLF — 550 at the outside. Every
    // write still goes through the Builder, which refuses rather than writing
    // a partial handshake, so the arithmetic is a size choice and not the
    // safety argument.
    var buf: [1024]u8 = undefined;
    var b = py.bounds.Builder.init(&buf);

    try b.append("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ");
    try b.append(&accept_key);
    try b.append("\r\n");

    // Optional subprotocol, echoed EXACTLY or not at all.
    if (subprotocol) |proto| {
        if (proto.len > MAX_SUBPROTOCOL_LEN) return error.SubprotocolTooLong;
        try b.append("Sec-WebSocket-Protocol: ");
        try b.append(proto);
        try b.append("\r\n");
    }

    // Optional permessage-deflate
    if (deflate) {
        try b.append("Sec-WebSocket-Extensions: permessage-deflate; server_no_context_takeover; client_no_context_takeover\r\n");
    }

    try b.append("\r\n");
    try stream.writeAll(b.written());
}

// ── Frame Reading ────────────────────────────────────────────────────────────

/// Read a single WebSocket frame from the stream.
/// Client frames MUST be masked (RFC 6455 Section 5.1).
pub fn readFrame(stream: py.NetStream) !Frame {
    // Read first 2 bytes: FIN/opcode + mask/length
    // bounded: the two fixed bytes every RFC 6455 frame begins with; readExact fails rather
    // than returning fewer.
    var header: [2]u8 = undefined;
    try readExact(stream, &header);

    const fin = (header[0] & 0x80) != 0;
    const rsv1 = (header[0] & 0x40) != 0;
    const opcode: Opcode = @fromBackingInt(@intCast(@as(u4, @truncate(header[0] & 0x0F))));
    const masked = (header[1] & 0x80) != 0;
    var payload_len: u64 = header[1] & 0x7F;

    // RFC 6455 §5.2: RSV1/2/3 MUST be zero unless an extension negotiated their
    // use. The server no longer advertises permessage-deflate (it never
    // decompressed the payload), so any reserved bit set is a protocol error.
    if ((header[0] & 0x70) != 0) return error.ProtocolError;

    // RFC 6455 §5.1: client→server frames MUST be masked.
    if (!masked) return error.UnmaskedClientFrame;
    // RFC 6455 §5.5: control frames MUST be ≤125 bytes and unfragmented.
    const is_control = (@backingInt(opcode) & 0x8) != 0;
    if (is_control and (!fin or payload_len > 125)) return error.InvalidControlFrame;

    // Extended payload length
    if (payload_len == 126) {
        // bounded: the sixteen-bit extended length field, which is exactly two bytes when the
        // seven-bit length was 126.
        var ext: [2]u8 = undefined;
        try readExact(stream, &ext);
        payload_len = std.mem.readInt(u16, &ext, .big);
        // RFC 6455 §5.2: minimal length encoding required (mirrors
        // parseFrameFromBuffer) — a length <126 must not use the 16-bit form.
        if (payload_len < 126) return error.ProtocolError;
    } else if (payload_len == 127) {
        // bounded: the sixty-four-bit extended length field, which is exactly eight bytes when
        // the seven-bit length was 127.
        var ext: [8]u8 = undefined;
        try readExact(stream, &ext);
        payload_len = std.mem.readInt(u64, &ext, .big);
        // §5.2: the 64-bit form is valid only for lengths >65535.
        if (payload_len <= 65535) return error.ProtocolError;
    }

    // Limit frame size (configurable, default 16MB)
    if (payload_len > max_message_size) {
        return error.FrameTooLarge;
    }

    // Masked frame (enforced above): read the 4-byte masking key.
    // bounded: RFC 6455 §5.3 fixes the masking key at four bytes.
    var mask_key: [4]u8 = undefined;
    try readExact(stream, &mask_key);

    // Read payload
    // checked: payload_len was refused above unless it is at most
    // max_message_size, which the config path caps well inside usize.
    const len: usize = @intCast(payload_len);
    const payload = try allocator.alloc(u8, len);
    errdefer allocator.free(payload);

    if (len > 0) {
        try readExact(stream, payload);
        unmaskPayload(payload, mask_key); // always masked (enforced above)
    }

    return Frame{
        .fin = fin,
        .rsv1 = rsv1,
        .opcode = opcode,
        .payload = payload,
        .owned = true,
    };
}

// ── Non-blocking frame reading (buffer + MSG_DONTWAIT) ──────────────────────
//
// Bridges the receive path into asyncio without a thread-hop: parse
// whatever's already buffered, and if a full frame isn't available yet,
// let the caller wait for readability (via asyncio's add_reader) and try
// again, rather than blocking a thread on `readExact`. See ws_try_recv
// and hyperdjango/websocket.py's ZigWebSocket._recv_one.

/// Why a frame was refused, so the close code can say which RFC 6455 §7.4.1
/// condition applies instead of dropping the connection mute.
const RejectReason = enum {
    protocol, // §5.2/§5.5 violation → 1002
    too_large, // payload exceeds max_message_size → 1009
    oom, // could not allocate the payload → 1011

    fn closeCode(self: RejectReason) u16 {
        return switch (self) {
            .protocol => 1002,
            .too_large => 1009,
            .oom => 1011,
        };
    }
};

const BufferParseResult = union(enum) {
    frame: struct { frame: Frame, consumed: usize },
    incomplete,
    fatal: RejectReason,
};

/// Upper bound on recv-buffer capacity retained between frames. Small frames
/// keep their (small) buffer for reuse; a connection that received one large
/// frame releases the oversized allocation once drained instead of pinning it
/// for its whole lifetime. Comfortably above the 16 KB read chunk so typical
/// traffic never triggers a realloc.
const RECV_BUF_RETAIN_CAP: usize = 64 * 1024;

/// Parse one frame from an in-memory buffer, WITHOUT consuming/copying out
/// of `buf` — returns how many bytes were consumed so the caller can slide
/// its buffer. Mirrors readFrame's wire format exactly, operating on
/// already-available bytes instead of blocking reads.
fn parseFrameFromBuffer(buf: []const u8) BufferParseResult {
    if (buf.len < 2) return .incomplete;

    const fin = (buf[0] & 0x80) != 0;
    const rsv1 = (buf[0] & 0x40) != 0;
    // checked: the mask keeps only the low four bits, which is exactly the opcode field's
    // width; an opcode the enum does not define is refused by the protocol check below.
    const opcode: Opcode = @fromBackingInt(@intCast(@as(u4, @truncate(buf[0] & 0x0F))));
    const masked = (buf[1] & 0x80) != 0;
    var payload_len: u64 = buf[1] & 0x7F;
    var pos: usize = 2;

    // RFC 6455 §5.2: any set reserved bit is a protocol violation (no extension
    // is negotiated — permessage-deflate is no longer advertised). Fatal → close.
    if ((buf[0] & 0x70) != 0) return .{ .fatal = .protocol };

    // RFC 6455 §5.1: every client→server frame MUST be masked. Reject
    // unmasked frames (fatal → close) rather than processing bytes a
    // conformant client would never send.
    if (!masked) return .{ .fatal = .protocol };

    // RFC 6455 §5.5: control frames (close/ping/pong) MUST have a payload
    // ≤125 bytes and MUST NOT be fragmented. Enforce before trusting the
    // length — a 16 MB "ping" would otherwise be buffered and echoed back.
    const is_control = (@backingInt(opcode) & 0x8) != 0;
    if (is_control and (!fin or payload_len > 125)) return .{ .fatal = .protocol };

    if (payload_len == 126) {
        if (buf.len < pos + 2) return .incomplete;
        payload_len = std.mem.readInt(u16, buf[pos..][0..2], .big);
        pos += 2;
        // RFC 6455 §5.2: minimal length encoding is required — a length <126
        // MUST use the 7-bit form, not the 16-bit form. Reject (Autobahn strict).
        if (payload_len < 126) return .{ .fatal = .protocol };
    } else if (payload_len == 127) {
        if (buf.len < pos + 8) return .incomplete;
        payload_len = std.mem.readInt(u64, buf[pos..][0..8], .big);
        pos += 8;
        // §5.2: the 64-bit form is valid only for lengths >65535.
        if (payload_len <= 65535) return .{ .fatal = .protocol };
    }

    if (payload_len > max_message_size) return .{ .fatal = .too_large };

    // Masked frame: read the 4-byte masking key.
    if (buf.len < pos + 4) return .incomplete;
    // bounded: RFC 6455 §5.3 — the masking key is exactly four bytes, and the
    // check above proved four are present.
    const mask_key: [4]u8 = buf[pos..][0..4].*;
    pos += 4;

    // checked: payload_len was refused above unless it is at most
    // max_message_size, which the config path caps well inside usize.
    const len: usize = @intCast(payload_len);
    if (buf.len < pos + len) return .incomplete;

    const payload = allocator.alloc(u8, len) catch return .{ .fatal = .oom };
    if (len > 0) {
        @memcpy(payload, buf[pos..][0..len]);
        unmaskPayload(payload, mask_key); // always masked (enforced above)
    }
    pos += len;

    return .{ .frame = .{
        .frame = .{ .fin = fin, .rsv1 = rsv1, .opcode = opcode, .payload = payload, .owned = true },
        .consumed = pos,
    } };
}

const TryRecvResult = union(enum) {
    frame: Frame,
    would_block,
    closed, // clean EOF / peer went away
    rejected: RejectReason, // malformed/non-conformant frame — carries its close code
};

/// Get the next complete frame if one is already parseable from
/// `conn.recv_buf`; otherwise attempt non-blocking reads (MSG_DONTWAIT) to
/// pull in more bytes, looping until a full frame is available, the socket
/// would block, or the connection is closed. A single readable notification
/// can contain several frames' worth of bytes, so this drains everything
/// currently available before reporting would_block.
fn tryRecvFrame(conn: *WsConn) TryRecvResult {
    // bounded: one recv of at most this many bytes, which is the length handed to the kernel -
    // the frame itself is accumulated in the growable recv_buf below, against the configured
    // maximum message size.
    var read_buf: [16384]u8 = undefined;
    while (true) {
        // conn.recv_pos is a read cursor: bytes [0, recv_pos) in recv_buf
        // are already-consumed frames we haven't reclaimed yet. Extracting
        // a frame just advances the cursor — no copy — so a single read
        // that contains a batch of several small frames costs zero memmoves
        // to drain. We only ever copy the (small) unconsumed remainder, and
        // only when we're about to block on needing more bytes from the
        // socket, not on every frame.
        switch (parseFrameFromBuffer(conn.recv_buf.items[conn.recv_pos..])) {
            .frame => |r| {
                conn.recv_pos += r.consumed;
                if (conn.recv_pos == conn.recv_buf.items.len) {
                    // Fully drained. Normally an O(1) reset that keeps the
                    // capacity for the next frame — but if a large frame grew
                    // this buffer past the retention cap, free that memory
                    // rather than pin it for the connection's whole life
                    // (matters under the shared model: many long-lived
                    // connections that each saw one big frame). The buffer
                    // manages its own footprint.
                    if (conn.recv_buf.capacity > RECV_BUF_RETAIN_CAP) {
                        conn.recv_buf.clearAndFree(allocator);
                    } else {
                        conn.recv_buf.clearRetainingCapacity();
                    }
                    conn.recv_pos = 0;
                }
                return .{ .frame = r.frame };
            },
            .fatal => |reason| return .{ .rejected = reason },
            .incomplete => {},
        }

        // Not enough buffered to complete a frame — reclaim the consumed
        // prefix (if any) before growing the buffer with a new read.
        if (conn.recv_pos > 0) {
            const remaining = conn.recv_buf.items[conn.recv_pos..];
            std.mem.copyForwards(u8, conn.recv_buf.items[0..remaining.len], remaining);
            conn.recv_buf.shrinkRetainingCapacity(remaining.len);
            conn.recv_pos = 0;
        }

        switch (conn.stream.tryRead(&read_buf)) {
            .would_block => return .would_block,
            .closed => return .closed,
            .n => |n| {
                // checked: n is what tryRead reported, which is at most the length of the
                // buffer it was given; the destination is a growable list, not a fixed one.
                conn.recv_buf.appendSlice(allocator, read_buf[0..n]) catch return .closed;
                // Loop back — either drain more of a large already-available
                // payload, or attempt to parse the now-larger buffer.
            },
        }
    }
}

/// Unmask a WebSocket payload using SIMD XOR when possible.
fn unmaskPayload(data: []u8, mask: [4]u8) void {
    // Expand mask to 16 bytes for SIMD
    const Block16 = @Vector(16, u8);
    const mask16: Block16 = .{
        mask[0], mask[1], mask[2], mask[3],
        mask[0], mask[1], mask[2], mask[3],
        mask[0], mask[1], mask[2], mask[3],
        mask[0], mask[1], mask[2], mask[3],
    };

    var i: usize = 0;

    // SIMD: 16 bytes at a time
    while (i + 16 <= data.len) {
        const chunk: Block16 = data[i..][0..16].*;
        const unmasked = chunk ^ mask16;
        data[i..][0..16].* = unmasked;
        i += 16;
    }

    // Scalar remainder
    while (i < data.len) {
        data[i] ^= mask[i % 4];
        i += 1;
    }
}

// ── Frame Writing ────────────────────────────────────────────────────────────

/// Serialize a server→client frame header (never masked) into `buf`, returning
/// its length (2, 4, or 10 bytes). Shared by the blocking writeFrame path and
/// the non-blocking send path (buildFramedRemainder / sendFramedNonblocking).
fn buildFrameHeader(buf: *[10]u8, opcode: Opcode, payload_len: usize, fin: bool) usize {
    buf[0] = @as(u8, if (fin) 0x80 else 0x00) | @as(u8, @backingInt(opcode));
    if (payload_len < 126) {
        // bounded: the branch condition IS the bound — payload_len < 126 fits u8.
        buf[1] = @intCast(payload_len);
        return 2;
    } else if (payload_len <= 65535) {
        buf[1] = 126;
        // bounded: the branch condition IS the bound — payload_len <= 65535 fits u16.
        std.mem.writeInt(u16, buf[2..4], @intCast(payload_len), .big);
        return 4;
    } else {
        buf[1] = 127;
        // bounded: usize is at most 64 bits on every target this builds for, so
        // widening a length into u64 is exact for anything the branch reaches.
        std.mem.writeInt(u64, buf[2..10], @intCast(payload_len), .big);
        return 10;
    }
}

/// Write a WebSocket frame to the stream (blocking).
/// Server frames are NOT masked. Used by the control-frame helpers
/// (sendClose/sendPong) and the blocking send fallback.
/// RFC 6455 §5.5: a control frame's payload MUST be ≤125 bytes, which also
/// means it MUST use the 7-bit length form. buildFrameHeader happily emits the
/// 126-extended form for a longer payload, and every conformant client rejects
/// that with 1002 — so the write side enforces the cap rather than trusting
/// every caller to.
fn isControlOpcode(opcode: Opcode) bool {
    return (@backingInt(opcode) & 0x8) != 0;
}

pub fn writeFrame(stream: py.NetStream, opcode: Opcode, payload: []const u8, fin: bool) !void {
    if (isControlOpcode(opcode) and payload.len > 125) return error.ControlFrameTooLarge;
    // bounded: RFC 6455 §5.2 — the longest frame header this side can emit is
    // two bytes plus the eight-byte extended length. There is no larger form.
    var header_buf: [10]u8 = undefined;
    const header_len = buildFrameHeader(&header_buf, opcode, payload.len, fin);
    // Single syscall for header + payload (was two separate writes).
    try stream.writeAllVectored2(header_buf[0..header_len], payload);
}

/// Send a text frame.
pub fn sendText(stream: py.NetStream, text: []const u8) !void {
    try writeFrame(stream, .text, text, true);
}

/// Send a binary frame.
pub fn sendBinary(stream: py.NetStream, data: []const u8) !void {
    try writeFrame(stream, .binary, data, true);
}

/// Send a close frame with optional status code and reason.
/// The buffer is 125 bytes — the §5.5 control-frame limit — so a close payload
/// is 2 bytes of status code plus at most 123 bytes of reason. The old 128-byte
/// buffer let a 126-byte reason produce a 128-byte payload, which
/// buildFrameHeader then emitted in the 126-extended length form: a control
/// frame every conformant client rejects with 1002. The reason is truncated on
/// a UTF-8 character boundary so it also stays valid text.
pub fn sendClose(stream: py.NetStream, code: ?u16, reason: []const u8) !void {
    if (code) |status_code| {
        // bounded: RFC 6455 §5.5 caps a control frame's payload at 125 bytes,
        // so this is the largest close frame that exists. The reason is cut to
        // what is left after the two-byte code — the one place in this
        // extension where shortening is right rather than refusing, because
        // the close reason is a diagnostic the peer is told is advisory, the
        // frame is already being sent to END the connection, and the RFC
        // itself is what makes 123 bytes the whole budget. utf8TruncateLen
        // cuts on a code-point boundary so the peer never sees a half
        // character.
        var buf: [125]u8 = undefined;
        std.mem.writeInt(u16, buf[0..2], status_code, .big);
        const rlen = utf8TruncateLen(reason, buf.len - 2);
        // checked: rlen is utf8TruncateLen(reason, buf.len - 2) on the line above, so it is at
        // most 123 - which is what RFC 6455 allows a close reason, the control frame's 125
        // bytes less the two-byte code.
        @memcpy(buf[2..][0..rlen], reason[0..rlen]);
        try writeFrame(stream, .close, buf[0 .. 2 + rlen], true);
    } else {
        try writeFrame(stream, .close, "", true);
    }
}

/// Send a pong frame (in response to a ping).
pub fn sendPong(stream: py.NetStream, payload: []const u8) !void {
    try writeFrame(stream, .pong, payload, true);
}

// ── Non-blocking send path (HOL-blocking fix) ───────────────────────────────
//
// The blocking ws_send* primitives (sendText/sendBinary under writevAll) treat
// EAGAIN — from an SO_SNDTIMEO timeout on a stalled zero-window consumer — as a
// write failure only after up to 30s. On the shared event-loop model that stalls
// EVERY connection multiplexed on that loop for the whole timeout. tryTakeSend
// mirrors the receive path (tryRecvFrame): a SINGLE MSG_DONTWAIT send, with any
// unsent remainder held in a per-connection outbound buffer + offset (symmetric
// to recv_buf/recv_pos). Frame ordering is preserved by the single buffer under
// write_mutex; the Python layer re-arms the write via asyncio add_writer and
// flushes when the socket is writable again — no blocking syscall on the loop
// thread, no extra threads.

/// Result of a non-blocking send/flush. Returned to Python as a small int.
const SendResult = enum(c_int) {
    sent = 0, // fully drained — nothing buffered
    would_block = 1, // partial/buffered — caller must add_writer and flush later
    shed = 2, // outbound buffer past the high-water mark — drop the connection (1013)
    closed = 3, // fd write error / connection already dead — disconnect
};

/// Free an oversized outbound buffer once drained instead of pinning it for the
/// connection's lifetime (matches RECV_BUF_RETAIN_CAP on the receive side).
const SEND_BUF_RETAIN_CAP: usize = 64 * 1024;

/// Outbound high-water mark. Once this many un-sent bytes are queued for a slow
/// consumer, further whole messages are refused (shed) rather than buffered
/// without bound — so one stuck consumer is dropped, never allowed to grow
/// memory without limit or stall its peers. Overridable via env for tests.
var ws_send_high_water_cached: std.atomic.Value(usize) = std.atomic.Value(usize).init(0);
fn sendHighWater() usize {
    const cached = ws_send_high_water_cached.load(.acquire);
    if (cached != 0) return cached;
    const default_hw: u64 = 8 * 1024 * 1024; // 8 MB of queued backlog per connection
    // Strict digits-only: a value the parser cannot use is reported rather than
    // silently leaving the default in place (see py.envUnsigned).
    const v = py.envUnsigned("HYPER_WS_SEND_HIGH_WATER", default_hw);
    const hw: usize = @intCast(if (v > 0) v else default_hw);
    ws_send_high_water_cached.store(hw, .release);
    return hw;
}

/// Reclaim the already-sent prefix of the outbound buffer, then append the
/// framed message at the true end (preserving order). Assumes write_mutex held.
fn appendFramed(conn: *WsConn, header: []const u8, payload: []const u8) !void {
    if (conn.out_pos > 0) {
        const remaining = conn.out_buf.items[conn.out_pos..];
        std.mem.copyForwards(u8, conn.out_buf.items[0..remaining.len], remaining);
        conn.out_buf.shrinkRetainingCapacity(remaining.len);
        conn.out_pos = 0;
    }
    try conn.out_buf.appendSlice(allocator, header);
    try conn.out_buf.appendSlice(allocator, payload);
}

/// Flush the buffered outbound remainder with non-blocking sends. Assumes
/// write_mutex held (and the caller has released the GIL). Advances out_pos and,
/// on full drain, resets the buffer (freeing it if it grew past the retain cap).
fn flushOutboundLocked(conn: *WsConn) SendResult {
    while (conn.out_pos < conn.out_buf.items.len) {
        switch (conn.stream.trySend(conn.out_buf.items[conn.out_pos..])) {
            .n => |n| {
                if (n == 0) return .closed; // no progress → broken transport
                conn.out_pos += n;
            },
            .would_block => return .would_block,
            .closed => return .closed,
        }
    }
    if (conn.out_buf.capacity > SEND_BUF_RETAIN_CAP) {
        conn.out_buf.clearAndFree(allocator);
    } else {
        conn.out_buf.clearRetainingCapacity();
    }
    conn.out_pos = 0;
    return .sent;
}

/// Frame `payload` under `opcode` and send it non-blocking, buffering any
/// remainder. Assumes write_mutex held, GIL released, conn.alive checked.
fn sendFramedLocked(conn: *WsConn, opcode: Opcode, payload: []const u8) SendResult {
    // bounded: the widest RFC 6455 frame header a server sends is ten bytes - two fixed plus
    // the eight-byte extended length - and buildFrameHeader returns how many of them it wrote.
    var header_buf: [10]u8 = undefined;
    const hlen = buildFrameHeader(&header_buf, opcode, payload.len, true);

    // Nothing pending: attempt a direct vectored send; only the unsent tail is
    // copied into the buffer (zero copy in the common fully-sent case).
    if (conn.out_pos == conn.out_buf.items.len) {
        const total = hlen + payload.len;
        // bounded: two segments, the header and the payload, which is what this function sends.
        const iov = [2]std.posix.iovec_const{
            .{ .base = &header_buf, .len = hlen },
            .{ .base = if (payload.len == 0) &header_buf else payload.ptr, .len = payload.len },
        };
        switch (conn.stream.trySendv(iov[0..if (payload.len == 0) 1 else 2])) {
            .n => |n| {
                if (n == total) return .sent;
                // Partial write — buffer exactly the unsent remainder, spanning
                // the header/payload boundary. (out_buf is empty here.) The
                // high-water mark applies to this branch too: an idle
                // connection used to buffer a single message of ANY size in
                // full, so one message larger than the whole backlog budget
                // sailed past the very limit that exists to bound per-connection
                // memory. Shedding after a partial write desyncs the frame
                // stream, but .shed marks the connection dead and it is torn
                // down — so there is no stream left to desync.
                if (total - n > sendHighWater()) return .shed;
                if (n < hlen) {
                    // checked: this branch is entered only when n < hlen, and hlen is what
                    // buildFrameHeader wrote into the ten-byte header buffer; the destination
                    // is a growable list.
                    conn.out_buf.appendSlice(allocator, header_buf[n..hlen]) catch return .closed;
                    conn.out_buf.appendSlice(allocator, payload) catch return .closed;
                } else {
                    conn.out_buf.appendSlice(allocator, payload[n - hlen ..]) catch return .closed;
                }
                conn.out_pos = 0;
                return .would_block;
            },
            .would_block => {
                // Nothing went out at all: the whole framed message is what
                // would be buffered, so it is measured against the same mark.
                if (total > sendHighWater()) return .shed;
                appendFramed(conn, header_buf[0..hlen], payload) catch return .closed;
                return .would_block;
            },
            .closed => return .closed,
        }
    }

    // Data already queued for a slow consumer: preserve order by appending after
    // it. Enforce the high-water mark on the un-sent backlog before piling on —
    // we never shed mid-frame (that would desync the stream), only refuse whole
    // new messages once the backlog is too deep.
    const pending = conn.out_buf.items.len - conn.out_pos;
    if (pending + hlen + payload.len > sendHighWater()) return .shed;
    appendFramed(conn, header_buf[0..hlen], payload) catch return .closed;
    return flushOutboundLocked(conn);
}

/// Shared body for _ws_try_send / _ws_send_ping: look up the connection, frame
/// and non-blocking-send under the write mutex, and return the SendResult as an
/// int. On a shed/closed outcome the connection is marked dead so no further
/// send is attempted. Never blocks the calling (event-loop) thread.
fn wsTrySendImpl(conn_id: u64, opcode: Opcode, data: []const u8) ?*c.PyObject {
    const conn = lookupConnection(conn_id) orelse return py.newInt(@backingInt(SendResult.closed));
    defer unref(conn);

    // Detached BEFORE the write mutex and reattached after it (see
    // `BlockingSend`): nothing Python-facing happens with it held.
    const saved = py.PyEval_SaveThread();
    const res: SendResult = blk: {
        conn.write_mutex.lock();
        defer conn.write_mutex.unlock();
        if (!conn.alive.load(.acquire)) break :blk .closed;
        const r = sendFramedLocked(conn, opcode, data);
        if (r == .shed or r == .closed) conn.alive.store(false, .release);
        break :blk r;
    };
    py.PyEval_RestoreThread(saved);

    return py.newInt(@backingInt(res));
}

/// Enqueue a reply frame (auto-pong / close-echo) through the SAME non-blocking
/// outbound path the data send uses, so a control-frame reply can NEVER
/// head-of-line-block the (shared) event-loop thread. Assumes the GIL is held;
/// takes the write mutex and releases the GIL around the single MSG_DONTWAIT
/// send. A slow/zero-window consumer buffers the frame (up to the high-water
/// mark) and drains later via the writer selector — it does not block here.
/// Returns true if the connection is still usable (sent or buffered), false if
/// the send shed at the high-water mark or the transport died (in which case the
/// connection has been marked dead). Mirrors the shed/closed handling in
/// wsTrySendImpl; the payload is fully sent or copied out before returning, so
/// the caller may free/`deinit` the frame immediately.
fn enqueueReplyNonblocking(conn: *WsConn, opcode: Opcode, payload: []const u8) bool {
    const saved = py.PyEval_SaveThread();
    const usable: bool = blk: {
        conn.write_mutex.lock();
        defer conn.write_mutex.unlock();
        if (!conn.alive.load(.acquire)) break :blk false;
        const res = sendFramedLocked(conn, opcode, payload);
        const dead = (res == .shed or res == .closed);
        if (dead) conn.alive.store(false, .release);
        break :blk !dead;
    };
    py.PyEval_RestoreThread(saved);
    return usable;
}

/// _ws_try_send(conn_id, opcode, data) -> int (SendResult)
/// Non-blocking single send attempt. opcode is the RFC 6455 opcode (0x1 text,
/// 0x2 binary). Buffers any remainder and returns would_block so the caller can
/// register add_writer; returns shed if the per-connection backlog is too deep.
pub fn ws_try_send(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    var opcode_val: c_int = 0;
    var data_c: [*c]const u8 = null;
    var data_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Kiy#", &conn_id_val, &opcode_val, &data_c, &data_len) == 0) return null;
    const opcode: Opcode = @fromBackingInt(@intCast(@as(u4, @truncate(@as(u32, @bitCast(opcode_val))))));
    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative, so the cast to usize is exact.
    return wsTrySendImpl(conn_id_val, opcode, data_c[0..@intCast(data_len)]);
}

/// _ws_flush_send(conn_id) -> int (SendResult)
/// Flush the buffered outbound remainder (the asyncio add_writer callback).
/// Returns sent when fully drained, would_block if more remains, closed on a
/// transport error.
pub fn ws_flush_send(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse return py.newInt(@backingInt(SendResult.closed));
    defer unref(conn);

    const saved = py.PyEval_SaveThread();
    const res: SendResult = blk: {
        conn.write_mutex.lock();
        defer conn.write_mutex.unlock();
        if (!conn.alive.load(.acquire)) break :blk .closed;
        const r = flushOutboundLocked(conn);
        if (r == .closed) conn.alive.store(false, .release);
        break :blk r;
    };
    py.PyEval_RestoreThread(saved);

    return py.newInt(@backingInt(res));
}

/// _ws_send_ping(conn_id, payload) -> int (SendResult)
/// Server-initiated keepalive ping, routed through the SAME non-blocking send
/// path so a ping can never head-of-line-block the loop. (Replaces the old inert
/// sendPing, which had zero callers.)
pub fn ws_send_ping(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    var data_c: [*c]const u8 = null;
    var data_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Ky#", &conn_id_val, &data_c, &data_len) == 0) return null;
    // §5.5: a ping is a control frame, so its payload is capped at 125 bytes.
    // Refuse rather than emit a frame the peer must close the connection over.
    if (data_len > 125) {
        py.setValueError("ws_send_ping: payload is {d} bytes (control frames are limited to 125)", .{data_len});
        return null;
    }
    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // and the branch above refuses a payload past the 125 bytes a control frame allows.
    return wsTrySendImpl(conn_id_val, .ping, data_c[0..@intCast(data_len)]);
}

/// _ws_pong_age(conn_id) -> float | None
/// Seconds since the last inbound frame of ANY kind (data/ping/pong/close) was
/// received — i.e. how long since we last heard the peer is alive. The keepalive
/// layer compares this against pong_timeout. None if the connection is unknown.
pub fn ws_pong_age(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse return py.pyNone();
    defer unref(conn);
    const last = conn.last_recv_ns.load(.acquire);
    const age_ns = py.nanoTimestamp() - @as(i128, last);
    const age_s: f64 = @as(f64, @floatFromInt(age_ns)) / @as(f64, std.time.ns_per_s);
    return c.PyFloat_FromDouble(if (age_s < 0) 0 else age_s);
}

// ── WebSocket Connection Loop ────────────────────────────────────────────────

/// Handle a WebSocket connection after the handshake is complete.
/// Handle a WebSocket connection after handshake.
///
/// Calls the Python handler ONCE with (conn_id, headers_dict, path, query_string,
/// path_params, peer, principal) — `principal` is what the upgrade guard
/// admitted the connection as, or None.
/// The handler drives I/O via the non-blocking _ws_try_send / _ws_try_recv
/// primitives (and their blocking _ws_send / _ws_recv fallbacks). Keepalive
/// pings are driven from the asyncio layer (ZigWebSocket) on top of the
/// non-blocking send path — there is NO background keepalive thread.
/// Returns true if connection ownership was transferred to the registry
/// (i.e. the fd/WsConn will be closed+freed by _ws_release, and server.zig
/// must NOT close the socket). Returns false on an early error before
/// handoff, in which case the caller closes the socket normally.
///
/// Takes ownership of the admission slot the caller acquired: it is either
/// transferred to the registered connection (returned by releaseConnection) or
/// released here on a path that never registers one. The caller must not
/// release it after calling this.
///
/// Also takes ownership of `upgrade`: the route reference the gate retained and
/// the captured path parameters are released here on every path. Carrying the
/// gate's own lookup forward — instead of repeating it — means the connection
/// is served by exactly the route the policy was evaluated against, and holding
/// that ONE owned reference across the whole handshake is what makes the call
/// below safe against a re-registration that drops the previous handler's last
/// reference while this worker is mid-handshake.
pub fn handleWebSocket(stream: py.NetStream, upgrade: WsUpgrade, path: []const u8, query_string: []const u8, headers_section: []const u8, tstate: ?*py.PyThreadState) bool {
    initWsMetrics(); // registers the rejected-frames counter once; a no-op after that

    var match = upgrade.match;
    const route = upgrade.route.?;
    const handler = route.handler;
    py.PyEval_RestoreThread(tstate);
    // The guard's principal (owned) is dropped with the route on every exit.
    const principal = upgrade.principal;

    // Register this connection so Python can drive I/O. From here the admission
    // slot belongs to the WsConn and is returned by releaseConnection.
    const reg = registerConnection(stream);
    if (reg.id == 0) {
        releaseWsRoute(route);
        if (principal) |p| c.Py_DecRef(p);
        _ = py.PyEval_SaveThread();
        match.deinit();
        releaseWsSlot();
        sendClose(stream, 1011, "connection registry full") catch {};
        return false;
    }
    const conn_id = reg.id;

    // Disable Nagle's algorithm — without this, small frames (a 2-10 byte
    // header, or a short control/data frame) can sit buffered waiting for
    // more data or an ACK before the kernel sends them, adding latency to
    // every message. The reference `websockets`/asyncio stack sets this by
    // default; the native server didn't, which was a real (if usually
    // small, on loopback) disadvantage on every send.
    setTcpNoDelay(stream);

    // The GIL is already held (taken above to retain the route) — build the
    // dispatch arguments and invoke the callback.
    var handoff_ok = false;
    build: {
        const py_conn_id = c.PyLong_FromUnsignedLongLong(conn_id) orelse break :build;
        defer c.Py_DecRef(py_conn_id);
        const py_headers = buildHeadersDict(headers_section) orelse break :build;
        defer c.Py_DecRef(py_headers);
        // Wire bytes → str with the never-raising decoders the HTTP path uses.
        // py.newString raises UnicodeDecodeError on a non-UTF-8 byte, and a
        // pending exception left on this worker's thread state would ride into
        // the handler's PyObject_Call below and surface as a bogus failure in
        // unrelated application code. The path decodes as UTF-8/surrogateescape
        // (so a non-ASCII route is text, not mojibake); the query string decodes
        // Latin-1, matching the ASGI scope.
        const py_path = py.newStrPathUtf8(path) orelse break :build;
        defer c.Py_DecRef(py_path);
        const py_qs = py.newStrLossless(query_string) orelse break :build;
        defer c.Py_DecRef(py_qs);
        // The parameters the trie captured, already converted to the types the
        // pattern declared. This is why the route is resolved once at the gate
        // and carried here: re-deriving them would mean re-walking the trie.
        const py_params = buildPathParamsDict(route, &match.params) orelse break :build;
        defer c.Py_DecRef(py_params);
        // The socket peer, through the SAME helper the HTTP scope uses, so the
        // trusted-proxy policy that decides whether a forwarding header may be
        // believed is fed the same address on both protocols. None when the
        // address is unavailable; the Python side then has no peer to trust and
        // says so rather than inventing 127.0.0.1.
        const py_peer = py.buildPeerTuple(stream.handle) orelse blk: {
            c.PyErr_Clear();
            break :blk py.pyNone();
        };
        defer c.Py_DecRef(py_peer);
        // Who the upgrade guard admitted, or None: the handler reads the
        // guard's answer instead of resolving the session again.
        // Borrowed either way: PyTuple_Pack takes its own references.
        const py_principal: *c.PyObject = principal orelse @ptrCast(&c._Py_NoneStruct);
        const py_args = c.PyTuple_Pack(7, py_conn_id, py_headers, py_path, py_qs, py_params, py_peer, py_principal) orelse break :build;
        defer c.Py_DecRef(py_args);

        // Call the Python dispatch callback. In the default (synchronous)
        // mode it runs the handler to completion and calls _ws_release
        // before returning; in shared-loop mode it schedules the handler on
        // an event-loop pool and returns immediately, with _ws_release
        // invoked later when the coroutine finishes. Either way, ownership
        // of the connection now belongs to the registry, not this thread.
        const py_result = c.PyObject_Call(handler, py_args, null);
        if (py_result) |result| {
            c.Py_DecRef(result);
            handoff_ok = true;
        } else {
            c.PyErr_Print();
        }
    }

    // Drop the retained route and principal references with the GIL held and
    // no native lock, then release the GIL before any blocking socket I/O
    // below. The callback holds its own reference to the principal for as long
    // as the connection needs it.
    releaseWsRoute(route);
    if (principal) |p| c.Py_DecRef(p);
    _ = py.PyEval_SaveThread();
    match.deinit();

    if (!handoff_ok) {
        // The Python dispatch never took ownership (couldn't build args or
        // schedule the handler). Send a server-error close frame, then release
        // synchronously so we don't leak the WsConn. This is the only path
        // where the native side sends a close frame — on every normal path the
        // Python ZigWebSocket owns the protocol close (see finalize()).
        sendClose(stream, 1011, "") catch {};
        releaseConnection(conn_id);
    }
    return true;
}

/// Release a connection's transport resources exactly once: close the fd and
/// free the WsConn + its buffers. Idempotent via the `released` atomic. Safe
/// to call from any thread (the accepting worker in thread mode, or an
/// event-loop thread in shared mode). Pure resource release — the protocol
/// close frame is the Python layer's concern (ZigWebSocket.finalize), so this
/// stays a clean single-responsibility teardown. Assumes the GIL is not held
/// (or has been released by the caller — see ws_release).
fn releaseConnection(conn_id: u64) void {
    // Atomically remove-and-take so exactly one caller owns the map's reference,
    // even if _ws_release races with a handoff-failure release.
    conn_mutex.lock();
    const removed = ws_connections.fetchRemove(conn_id);
    conn_mutex.unlock();

    const c_ptr = (removed orelse return).value;
    // Claim the one-time transport close (idempotent belt-and-suspenders).
    if (!c_ptr.released.swap(true, .acq_rel)) {
        c_ptr.alive.store(false, .release);
        // Serialize with any in-flight write, then close the fd.
        c_ptr.write_mutex.lock();
        c_ptr.stream.close();
        c_ptr.write_mutex.unlock();
        // Give back the admission slot this connection has held since before
        // its handshake. Inside the one-time claim, so every way a connection
        // can end — graceful close, abandoned handler, peer RST — returns it
        // exactly once.
        releaseWsSlot();
    }
    // Drop the map's reference. The WsConn is freed here only if no I/O thread
    // still holds a reference (see unref) — otherwise the last such thread frees.
    unref(c_ptr);
}

/// Drop a reference to a WsConn (from lookupConnection, or the map's own ref in
/// releaseConnection). Frees the connection + its buffers when the final
/// reference is released, so an in-flight I/O call can never dereference freed
/// memory (F7).
fn unref(conn: *WsConn) void {
    if (conn.refcount.fetchSub(1, .acq_rel) != 1) return;
    conn.recv_buf.deinit(allocator);
    conn.out_buf.deinit(allocator);
    conn.frag_buf.deinit(allocator);
    allocator.destroy(conn);
}

// ── TEST-ONLY hooks (`test_lock_hold.zig`) ──────────────────────────────────
//
// A connection registered over a socket the test owns, and its write mutex
// handed out so a test can hold it on one thread while another sends through
// the real path. Not reachable from anything but the `_test_*` entry points.

/// Register a connection over `fd` exactly as an accepted upgrade does — an
/// admission slot, then the registry entry — and answer its id, 0 when either
/// is refused. `_ws_release` ends it (and closes `fd`).
pub fn testRegisterConnection(fd: std.posix.fd_t) u64 {
    if (!tryAcquireWsSlot()) return 0;
    const reg = registerConnection(.{ .handle = fd });
    if (reg.id == 0) releaseWsSlot();
    return reg.id;
}

/// The connection a test is holding the write mutex of, retained until
/// `testWriteMutexDone`.
var test_write_conn: ?*WsConn = null;

/// Retain connection `conn_id` and answer its write mutex, or null when it is
/// not a live connection. One at a time.
pub fn testWriteMutex(conn_id: u64) ?*py.Mutex {
    const conn = lookupConnection(conn_id) orelse return null;
    test_write_conn = conn;
    return &conn.write_mutex;
}

/// Drop the reference `testWriteMutex` took.
pub fn testWriteMutexDone() void {
    if (test_write_conn) |conn| unref(conn);
    test_write_conn = null;
}

/// Build a Python dict from raw HTTP headers.
fn buildHeadersDict(headers_section: []const u8) ?*c.PyObject {
    const dict = c.PyDict_New() orelse return null;
    var line_it = std.mem.splitSequence(u8, headers_section, "\r\n");
    while (line_it.next()) |line| {
        if (line.len == 0) continue;
        if (std.mem.find(u8, line, ": ")) |colon_idx| {
            const name = line[0..colon_idx];
            const value = line[colon_idx + 2 ..];
            // Lowercase the header name for consistency. The name is the
            // client's and has no length this process chooses, so the 256-byte
            // stack buffer is a FAST PATH and not the bound: a longer name is
            // lowercased into an allocation rather than clamped to 256 bytes,
            // which would hand the handler a key the client never sent and make
            // any two long names sharing a prefix the same key. The ceiling is
            // the header section the parser already refused to read past.
            // bounded: 256 bytes covers every header name in practice, and a longer one takes
            // the heap allocation on the next line SIZED FROM THE NAME rather than being cut to
            // fit - which would hand the handler a key the client never sent, and make any two
            // long names sharing a prefix one key.
            var lower_stack: [256]u8 = undefined;
            const heap_lower: ?[]u8 = if (name.len > lower_stack.len)
                // bounded: a header name this process has no memory to lower-case is SKIPPED,
                // not truncated - the null flows into the branch below, which leaves the header
                // out of the dictionary rather than adding it under a shortened key.
                allocator.alloc(u8, name.len) catch null
            else
                null;
            defer if (heap_lower) |h| allocator.free(h);
            if (name.len > lower_stack.len and heap_lower == null) continue;
            // bounded: the stack arm is taken only when name.len fits it; the
            // longer arm writes into an allocation of exactly name.len.
            const lower: []u8 = heap_lower orelse lower_stack[0..name.len];
            for (name, 0..) |ch, i| lower[i] = std.ascii.toLower(ch);
            // Header names/values decode Latin-1 losslessly, matching the ASGI
            // scope and never raising on a non-UTF-8 byte. Clear the pending
            // exception on EVERY failure branch anyway so no exception (e.g. a
            // PyDict_SetItem OOM) rides into the handler's PyObject_Call in
            // handleWebSocket. The dict may end up partial, but it is always
            // exception-clean.
            const py_key = py.newStrLossless(lower) orelse {
                c.PyErr_Clear();
                continue;
            };
            const py_val = py.newStrLossless(value) orelse {
                c.PyErr_Clear();
                c.Py_DecRef(py_key);
                continue;
            };
            if (c.PyDict_SetItem(dict, py_key, py_val) != 0) c.PyErr_Clear();
            c.Py_DecRef(py_key);
            c.Py_DecRef(py_val);
        }
    }
    return dict;
}

// ── Python C API: WebSocket I/O ─────────────────────────────────────────────

/// How a blocking send under the write mutex ended. The Python answer — None,
/// or the raised write failure — is built from it after the mutex is released
/// and the thread state is back.
///
/// The discipline every write-mutex site in this file keeps: the calling
/// thread's Python state is released BEFORE the mutex is taken and restored
/// AFTER it is released. The mutex is held across a socket send, which can
/// block for as long as a slow peer leaves its receive window shut. A thread
/// that waited for the mutex while ATTACHED would hold up every stop-the-world
/// pause (a collection on any thread) for that long; and a holder that restored
/// its thread state under the mutex would wait there for a pause in progress,
/// which in turn waits for that attached waiter — a cycle, and the whole process
/// stops. Detached around the whole of it, no waiter is one the pause waits
/// for, and no holder waits for a pause.
const BlockingSend = enum { sent, failed, dead };

/// _ws_send(conn_id, text) — send a text frame to the client.
/// Thread-safe: per-connection write mutex prevents frame interleaving.
pub fn ws_send(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    var text_c: [*c]const u8 = null;
    var text_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Ks#", &conn_id_val, &text_c, &text_len) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse {
        py.setError("ws_send: invalid connection id", .{});
        return null;
    };
    defer unref(conn);

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative, so the cast to usize is exact.
    const text = text_c[0..@intCast(text_len)];

    // Serialize writes with the per-connection mutex, detached for the whole of
    // it — the wait for the mutex and the send (see `BlockingSend`).
    const saved = py.PyEval_SaveThread();
    const outcome: BlockingSend = blk: {
        conn.write_mutex.lock();
        defer conn.write_mutex.unlock();
        // Re-check liveness under the write mutex. releaseConnection sets
        // alive=false BEFORE it acquires this same mutex to close the fd, so
        // once we hold the lock an alive load fully decides the race: if false,
        // the fd is closed/reused and we must not write to it (fd-reuse
        // cross-talk); if true, the fd stays open until we release the lock
        // (releaseConnection is blocked waiting on it).
        if (!conn.alive.load(.acquire)) break :blk .dead;
        sendText(conn.stream, text) catch {
            conn.alive.store(false, .release);
            break :blk .failed;
        };
        break :blk .sent;
    };
    py.PyEval_RestoreThread(saved);
    if (outcome == .failed) {
        py.setError("ws_send: write failed", .{});
        return null;
    }

    return py.pyNone();
}

/// _ws_send_bytes(conn_id, data) — send a binary frame to the client.
pub fn ws_send_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    var data_c: [*c]const u8 = null;
    var data_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Ky#", &conn_id_val, &data_c, &data_len) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse {
        py.setError("ws_send_bytes: invalid connection id", .{});
        return null;
    };
    defer unref(conn);

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative, so the cast to usize is exact.
    const data = data_c[0..@intCast(data_len)];

    const saved = py.PyEval_SaveThread();
    const outcome: BlockingSend = blk: {
        conn.write_mutex.lock();
        defer conn.write_mutex.unlock();
        // Re-check liveness under the write mutex — closes the fd-reuse window
        // (see ws_send). releaseConnection clears alive before taking this lock.
        if (!conn.alive.load(.acquire)) break :blk .dead;
        sendBinary(conn.stream, data) catch {
            conn.alive.store(false, .release);
            break :blk .failed;
        };
        break :blk .sent;
    };
    py.PyEval_RestoreThread(saved);
    if (outcome == .failed) {
        py.setError("ws_send_bytes: write failed", .{});
        return null;
    }

    return py.pyNone();
}

/// _ws_send_text_bytes(conn_id, data) — send a TEXT frame from already-UTF-8 bytes.
/// Fast path for send_json: the payload comes from our own JSON encoder, so it is
/// guaranteed valid UTF-8 — we write a text-opcode frame directly, skipping the
/// decode-to-str / re-encode round-trip. Mirrors ws_send_bytes but uses .text.
pub fn ws_send_text_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    var data_c: [*c]const u8 = null;
    var data_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Ky#", &conn_id_val, &data_c, &data_len) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse {
        py.setError("ws_send_text_bytes: invalid connection id", .{});
        return null;
    };
    defer unref(conn);

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative, so the cast to usize is exact.
    const data = data_c[0..@intCast(data_len)];

    const saved = py.PyEval_SaveThread();
    const outcome: BlockingSend = blk: {
        conn.write_mutex.lock();
        defer conn.write_mutex.unlock();
        // Re-check liveness under the write mutex — closes the fd-reuse window
        // (see ws_send). releaseConnection clears alive before taking this lock.
        if (!conn.alive.load(.acquire)) break :blk .dead;
        sendText(conn.stream, data) catch {
            conn.alive.store(false, .release);
            break :blk .failed;
        };
        break :blk .sent;
    };
    py.PyEval_RestoreThread(saved);
    if (outcome == .failed) {
        py.setError("ws_send_text_bytes: write failed", .{});
        return null;
    }

    return py.pyNone();
}

// ── RFC 6455 §5.4 fragmentation + §8.1 validation ───────────────────────────

/// Outcome of feeding one data/continuation frame through the reassembly state
/// machine. Control frames (ping/pong/close) are handled by the caller and must
/// NOT be passed to handleDataFrame.
const DataFrameResult = union(enum) {
    /// A complete message is ready. `data` is valid until conn.frag_buf is next
    /// mutated (the caller converts it to a Python object immediately).
    message: struct { is_text: bool, data: []const u8 },
    buffered, // fragment stored; keep reading for the rest of the message
    protocol_error, // §5.4 / §5.2 violation → close 1002
    message_too_big, // §7.4.1: reassembled message exceeds the limit → close 1009
    invalid_utf8, // §8.1: text payload is not valid UTF-8 → close 1007
    oom, // reassembly allocation failed → close 1011
};

/// Free the reassembly buffer if a large fragmented message grew it past the
/// retention cap. Callers must have finished reading from it (a completed
/// message's bytes are converted to a Python object first).
fn reclaimFragBuf(conn: *WsConn) void {
    if (conn.frag_buf.capacity > RECV_BUF_RETAIN_CAP) conn.frag_buf.clearAndFree(allocator);
}

/// Apply fragmentation reassembly (§5.4) and text UTF-8 validation (§8.1) to a
/// text/binary/continuation frame. Enforces: a data frame is illegal while a
/// message is in progress; a continuation with no start is illegal; the running
/// reassembled size must stay within max_message_size; unknown opcodes fail.
fn handleDataFrame(conn: *WsConn, frame: *const Frame) DataFrameResult {
    // Release an oversized reassembly buffer left behind by a previous large
    // fragmented message rather than pinning it for the connection's whole life
    // — the same discipline recv_buf already has (RECV_BUF_RETAIN_CAP). Without
    // it, one 16 MB fragmented message held 16 MB per connection forever, which
    // under the shared model means many long-lived connections that each saw
    // one big message. Safe here: no message is in progress, so nothing points
    // into the buffer. `reclaimFragBuf` also runs right after a completed
    // message is converted to a Python object, which is the common case.
    if (!conn.frag_active) reclaimFragBuf(conn);
    switch (frame.opcode) {
        .text, .binary => {
            // §5.4: only continuation frames may follow a non-FIN data frame.
            if (conn.frag_active) return .protocol_error;
            if (frame.fin) {
                if (frame.opcode == .text and !std.unicode.utf8ValidateSlice(frame.payload))
                    return .invalid_utf8;
                return .{ .message = .{ .is_text = frame.opcode == .text, .data = frame.payload } };
            }
            // Start a fragmented message.
            conn.frag_buf.clearRetainingCapacity();
            conn.frag_buf.appendSlice(allocator, frame.payload) catch return .oom;
            conn.frag_active = true;
            conn.frag_is_text = frame.opcode == .text;
            return .buffered;
        },
        .continuation => {
            if (!conn.frag_active) return .protocol_error; // continuation with no start
            // §7.4.1: a message that grows past the limit is "message too big"
            // (1009), not a protocol error (1002) — the peer did nothing
            // malformed, it just sent more than this server accepts.
            if (conn.frag_buf.items.len + frame.payload.len > max_message_size) return .message_too_big;
            conn.frag_buf.appendSlice(allocator, frame.payload) catch return .oom;
            if (!frame.fin) return .buffered;
            // FIN — message complete.
            conn.frag_active = false;
            const is_text = conn.frag_is_text;
            const data = conn.frag_buf.items;
            if (is_text and !std.unicode.utf8ValidateSlice(data)) return .invalid_utf8;
            return .{ .message = .{ .is_text = is_text, .data = data } };
        },
        // Reserved data opcodes (0x3-0x7) and reserved control opcodes reaching
        // here (0xB-0xF) are protocol violations (§5.2). The old `else => {}`
        // silently dropped them.
        else => return .protocol_error,
    }
}

/// Choose the close code to echo when the peer sends a close frame (§5.5.1 /
/// §7.4): a body must be either empty or a valid 2-byte status code followed by
/// a UTF-8 reason. 1-byte body or invalid code → 1002; non-UTF-8 reason → 1007.
fn closeResponseCode(payload: []const u8) u16 {
    if (payload.len == 0) return 1000;
    if (payload.len == 1) return 1002; // truncated status code
    const code = std.mem.readInt(u16, payload[0..2], .big);
    if (!validCloseCode(code)) return 1002;
    if (!std.unicode.utf8ValidateSlice(payload[2..])) return 1007;
    return 1000;
}

/// RFC 6455 §7.4.1 valid close codes a client may send.
fn validCloseCode(code: u16) bool {
    return switch (code) {
        1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011 => true,
        else => code >= 3000 and code <= 4999,
    };
}

/// Close codes this server may put on the wire. Wider than validCloseCode
/// because 1012/1013/1014 are server-initiated conditions (restart, try again
/// later, bad gateway) a client never sends. 1004 is undefined, and
/// 1005/1006/1015 are reserved for local reporting and MUST NOT appear in a
/// close frame at all.
fn validServerCloseCode(code: u16) bool {
    return switch (code) {
        1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014 => true,
        else => code >= 3000 and code <= 4999,
    };
}

/// Longest byte prefix of `s` that is at most `max` bytes AND ends on a UTF-8
/// character boundary. Truncating a close reason mid-sequence would make the
/// frame's reason invalid UTF-8 — itself a §8.1 violation — so back off to the
/// start of the code point that would have been cut.
fn utf8TruncateLen(s: []const u8, max: usize) usize {
    if (s.len <= max) return s.len;
    var n = max;
    while (n > 0 and (s[n] & 0xC0) == 0x80) n -= 1;
    return n;
}

/// Fail the connection: send `code` in a close frame, mark it dead, count a
/// rejected frame. Assumes the GIL is held (releases it around the send).
fn failWs(conn: *WsConn, code: u16) void {
    const saved = py.PyEval_SaveThread();
    conn.write_mutex.lock();
    sendClose(conn.stream, code, "") catch {};
    conn.write_mutex.unlock();
    py.PyEval_RestoreThread(saved);
    conn.alive.store(false, .release);
    noteFrameRejected();
}

/// _ws_recv(conn_id) -> str | bytes | None — read the next frame (blocking).
/// Returns None on close/disconnect. Handles ping/pong transparently.
/// Text frames return str, binary frames return bytes.
pub fn ws_recv(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse {
        return py.pyNone();
    };
    defer unref(conn);

    while (true) {
        if (!conn.alive.load(.acquire)) return py.pyNone();

        // Release GIL while waiting for I/O
        const saved = py.PyEval_SaveThread();
        var frame = readFrame(conn.stream) catch |err| {
            py.PyEval_RestoreThread(saved);
            // Count malformed/non-conformant frames (vs a clean disconnect) and,
            // for protocol violations, send the matching close code (§5.x).
            switch (err) {
                error.UnmaskedClientFrame, error.InvalidControlFrame, error.ProtocolError => failWs(conn, 1002),
                error.FrameTooLarge => failWs(conn, 1009),
                else => {
                    conn.peer_closed.store(true, .release);
                    conn.alive.store(false, .release);
                },
            }
            return py.pyNone();
        };
        py.PyEval_RestoreThread(saved);
        defer frame.deinit();
        // Any inbound frame proves the peer is alive — refresh the keepalive clock.
        conn.last_recv_ns.store(@intCast(py.nanoTimestamp()), .release);

        switch (frame.opcode) {
            .ping => {
                // Auto-pong through the non-blocking outbound path — a
                // ping-flooding peer with a full receive window can no longer
                // block this thread for up to SO_SNDTIMEO. On shed/transport
                // death the connection is marked dead.
                if (!enqueueReplyNonblocking(conn, .pong, frame.payload)) return py.pyNone();
            },
            .pong => {},
            .close => {
                // Echo the close through the non-blocking path (best-effort per
                // §5.5.1), then tear down. The fd close in release delivers the
                // FIN/RST even if the echo could only buffer or shed.
                // bounded: the two bytes of a close status code, which is the whole payload of
                // this echo.
                var code_buf: [2]u8 = undefined;
                std.mem.writeInt(u16, &code_buf, closeResponseCode(frame.payload), .big);
                _ = enqueueReplyNonblocking(conn, .close, &code_buf);
                conn.peer_closed.store(true, .release);
                conn.alive.store(false, .release);
                return py.pyNone();
            },
            // text / binary / continuation / reserved → fragmentation state machine.
            else => switch (handleDataFrame(conn, &frame)) {
                // On a valid message, newString/newBytes only fail on OOM (text
                // is already UTF-8-validated). Propagate that (return null) rather
                // than masking it as None with a dangling exception set. The
                // bytes are copied into the Python object here, so the
                // reassembly buffer can give back its oversized allocation.
                .message => |m| {
                    const obj = if (m.is_text) py.newString(m.data) else py.newBytes(m.data);
                    reclaimFragBuf(conn);
                    return obj;
                },
                .buffered => {}, // keep reading for the rest of the fragmented message
                .protocol_error => {
                    failWs(conn, 1002);
                    return py.pyNone();
                },
                .message_too_big => {
                    failWs(conn, 1009);
                    return py.pyNone();
                },
                .invalid_utf8 => {
                    failWs(conn, 1007);
                    return py.pyNone();
                },
                .oom => {
                    failWs(conn, 1011);
                    return py.pyNone();
                },
            },
        }
    }
}

/// _ws_try_recv(conn_id) -> str | bytes | False | None
///
/// Non-blocking single attempt: returns the next frame if one is already
/// available (buffered or via a MSG_DONTWAIT read that doesn't block),
/// `False` if none is available yet (caller should wait for readability —
/// e.g. via asyncio's loop.add_reader() on the fd from _ws_get_fd — and
/// call again), or `None` on disconnect. Never blocks, so it's safe to call
/// directly from a coroutine without an executor. Handles ping/pong
/// transparently, same as the blocking _ws_recv.
pub fn ws_try_recv(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse return py.pyNone();
    defer unref(conn);

    while (true) {
        if (!conn.alive.load(.acquire)) return py.pyNone();

        conn.recv_mutex.lock();
        const result = tryRecvFrame(conn);
        conn.recv_mutex.unlock();

        switch (result) {
            .would_block => return py.pyFalse(),
            .closed => {
                conn.peer_closed.store(true, .release);
                conn.alive.store(false, .release);
                return py.pyNone();
            },
            .rejected => |reason| {
                // Tell the peer WHY before dropping it. This path used to set
                // alive=false and return, closing the TCP connection with no
                // close frame at all — and since the shared event-loop model is
                // the default, it is the path production actually uses, so a
                // client sending an over-limit or malformed frame got a bare
                // reset and no way to distinguish it from a network failure.
                // failWs also counts the rejected frame.
                failWs(conn, reason.closeCode());
                return py.pyNone();
            },
            .frame => |f| {
                var frame = f;
                defer frame.deinit();
                // Inbound frame → peer is alive; refresh the keepalive clock.
                conn.last_recv_ns.store(@intCast(py.nanoTimestamp()), .release);
                switch (frame.opcode) {
                    .ping => {
                        // Auto-pong through the non-blocking outbound path. This
                        // runs ON the shared event-loop thread, so a blocking
                        // writev here (the old behavior) would stall EVERY
                        // connection multiplexed on the loop for up to
                        // SO_SNDTIMEO when a ping-flooding peer holds its receive
                        // window full — the HOL DoS. Buffer/shed instead of block.
                        if (!enqueueReplyNonblocking(conn, .pong, frame.payload)) return py.pyNone();
                        // Not a data frame — keep looking for one (or would_block/closed).
                    },
                    .pong => {},
                    .close => {
                        // Echo the close non-blocking (best-effort per §5.5.1),
                        // then tear down; the fd close in release delivers the
                        // FIN/RST even if the echo could only buffer or shed.
                        // bounded: the two bytes of a close status code, which is the whole
                        // payload of this echo.
                        var code_buf: [2]u8 = undefined;
                        std.mem.writeInt(u16, &code_buf, closeResponseCode(frame.payload), .big);
                        _ = enqueueReplyNonblocking(conn, .close, &code_buf);
                        conn.peer_closed.store(true, .release);
                        conn.alive.store(false, .release);
                        return py.pyNone();
                    },
                    // text / binary / continuation / reserved → §5.4 reassembly.
                    else => switch (handleDataFrame(conn, &frame)) {
                        .message => |m| {
                            const obj = if (m.is_text) py.newString(m.data) else py.newBytes(m.data);
                            reclaimFragBuf(conn);
                            return obj;
                        },
                        .buffered => {}, // keep reading for the rest of the message
                        .protocol_error => {
                            failWs(conn, 1002);
                            return py.pyNone();
                        },
                        .message_too_big => {
                            failWs(conn, 1009);
                            return py.pyNone();
                        },
                        .invalid_utf8 => {
                            failWs(conn, 1007);
                            return py.pyNone();
                        },
                        .oom => {
                            failWs(conn, 1011);
                            return py.pyNone();
                        },
                    },
                }
            },
        }
    }
}

/// _ws_read_close(conn_id) -> bool
///
/// After this side's close frame: read what the peer still sends until its
/// own close frame, non-blocking. True when the peer's side of the handshake
/// is over -- its close frame read now or before, its stream ended, a frame
/// refused, or the connection already released -- and False when nothing more
/// can be read yet (wait for readability and call again).
///
/// Releasing a connection with the peer's close frame still unread in the
/// receive buffer makes the kernel answer RST instead of FIN, so a client
/// that completes the handshake sees its connection reset. Data, ping and
/// pong frames that arrive behind this side's close are discarded (RFC 6455
/// §5.5.1: nothing more is delivered once a close was sent), and the peer's
/// close is not echoed: this side's close was the first of the two.
pub fn ws_read_close(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    // A close frame sent clears `alive`, so this looks the connection up by
    // registration alone; a released connection is no longer registered.
    const conn = lookupRegistered(conn_id_val) orelse return py.pyTrue();
    defer unref(conn);

    while (true) {
        if (conn.peer_closed.load(.acquire)) return py.pyTrue();

        conn.recv_mutex.lock();
        const result = tryRecvFrame(conn);
        conn.recv_mutex.unlock();

        switch (result) {
            .would_block => return py.pyFalse(),
            .closed, .rejected => {
                conn.peer_closed.store(true, .release);
                return py.pyTrue();
            },
            .frame => |f| {
                var frame = f;
                defer frame.deinit();
                if (frame.opcode == .close) conn.peer_closed.store(true, .release);
            },
        }
    }
}

/// _ws_get_fd(conn_id) -> int | None — raw socket fd, for asyncio's
/// loop.add_reader(). None if the connection is unknown/already closed.
pub fn ws_get_fd(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    const conn = lookupConnection(conn_id_val) orelse return py.pyNone();
    defer unref(conn);
    return c.PyLong_FromLong(@intCast(conn.stream.handle));
}

/// _ws_close(conn_id, code, reason) — send close frame.
pub fn ws_close(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    var code_val: c_int = 1000;
    var reason_c: [*c]const u8 = null;
    var reason_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Kis#", &conn_id_val, &code_val, &reason_c, &reason_len) == 0) return null;

    // Validate BEFORE looking the connection up, so a bad code is always an
    // error the caller sees rather than being silently swallowed on an already
    // closed connection. The old code did `@intCast(code_val)` straight into a
    // u16, which for an out-of-range value is undefined behavior in our
    // ReleaseFast build — a caller typo became a corrupted frame or worse.
    if (code_val < 0 or code_val > 65535 or !validServerCloseCode(@intCast(code_val))) {
        py.setValueError("ws_close: invalid close code {d} (expected 1000-1003, 1007-1014, or 3000-4999)", .{code_val});
        return null;
    }

    const conn = lookupConnection(conn_id_val) orelse {
        return py.pyNone();
    };
    defer unref(conn);

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative, so the cast to usize is exact.
    const reason = reason_c[0..@intCast(reason_len)];
    const saved = py.PyEval_SaveThread();
    conn.write_mutex.lock();
    sendClose(conn.stream, @intCast(code_val), reason) catch {};
    conn.write_mutex.unlock();
    py.PyEval_RestoreThread(saved);
    conn.alive.store(false, .release);

    return py.pyNone();
}

/// _ws_release(conn_id) — close the socket and free the connection, exactly
/// once. Called by Python when a handler finishes (synchronously in the
/// default model, or from an event-loop thread in shared-loop mode). This is
/// the sole owner of the fd close: server.zig never closes a WS socket.
pub fn ws_release(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_id_val: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &conn_id_val) == 0) return null;

    // Release the GIL around the blocking close-frame write + fd close.
    const saved = py.PyEval_SaveThread();
    releaseConnection(@intCast(conn_id_val));
    py.PyEval_RestoreThread(saved);

    return py.pyNone();
}

// ── Active Connection Registry ──────────────────────────────────────────────
//
// Maps connection IDs to active WebSocket streams so Python can drive I/O
// via _ws_send / _ws_recv / _ws_close.

/// WebSocket connection state.
///
/// Lifetime (explicit-release model):
///
///   1. handleWebSocket registers the conn, hands (conn_id, ...) to the Python
///      dispatch callback, and RETURNS without closing the socket or freeing
///      the WsConn — ownership has passed to the connection registry.
///   2. The Python handler drives I/O via _ws_send / _ws_try_recv / _ws_recv,
///      referencing the conn by id (all guarded by the registry mutex + the
///      `alive` / `released` atomics).
///   3. When the handler finishes (client disconnect, error, or graceful
///      close), Python calls _ws_release(conn_id) EXACTLY once.
///   4. ws_release atomically claims the connection (via `released`), sends a
///      best-effort close frame, closes the fd, unregisters, and frees.
///
/// This decouples a connection's lifetime from any single OS thread, which is
/// what lets the handler run either synchronously on the accepting worker
/// thread (default) OR multiplexed on a shared event-loop pool (opt-in
/// HYPER_WS_SHARED_LOOPS) without changing any of the Zig I/O primitives.
///
/// `released` makes _ws_release idempotent and is the single authority for
/// who closes the fd — server.zig never closes a WebSocket socket, so there is
/// exactly one close per connection regardless of which thread triggers it.
const WsConn = struct {
    stream: py.NetStream,
    alive: std.atomic.Value(bool), // false = no more I/O should be attempted
    released: std.atomic.Value(bool) = std.atomic.Value(bool).init(false), // true once close+free has been claimed
    // The peer's side of the close handshake is over: its close frame was read,
    // or its stream ended. `_ws_read_close` answers from it, so a connection
    // whose peer closed first is released at once, never after the bound.
    peer_closed: std.atomic.Value(bool) = std.atomic.Value(bool).init(false),
    // Reference count keeps the allocation alive while a thread is mid-I/O on it
    // (F7). The registry map holds the initial ref; lookupConnection retains one
    // for the caller; unref frees when the last ref drops. Without this, one
    // thread's releaseConnection could destroy the WsConn while another derefs
    // conn.stream / write_mutex (reachable in shared-loop mode).
    refcount: std.atomic.Value(u32) = std.atomic.Value(u32).init(1),
    write_mutex: py.Mutex, // Serializes frame writes AND guards out_buf/out_pos
    recv_buf: std.ArrayList(u8) = .empty, // Non-blocking recv reassembly (see tryRecvFrame)
    recv_pos: usize = 0, // Read cursor into recv_buf — avoids memmove per frame extracted
    recv_mutex: py.Mutex = .{}, // Defensive: protects recv_buf if misused concurrently
    // Non-blocking send backlog (symmetric to recv_buf/recv_pos): framed bytes
    // not yet accepted by the kernel for a slow consumer. out_pos marks the
    // already-sent prefix. Guarded by write_mutex; drained via add_writer +
    // _ws_flush_send. See sendFramedLocked / flushOutboundLocked.
    out_buf: std.ArrayList(u8) = .empty,
    out_pos: usize = 0,
    // Wall-clock (ns) of the last inbound frame of any kind — the keepalive
    // layer reads it via _ws_pong_age to reap peers that have gone silent.
    // Initialized to registration time.
    last_recv_ns: std.atomic.Value(i64) = std.atomic.Value(i64).init(0),
    // RFC 6455 §5.4 fragmentation reassembly. A data frame with FIN=0 starts a
    // message; continuation frames (opcode 0) append until FIN=1. frag_active
    // marks an in-progress message; frag_is_text records whether to UTF-8-validate
    // the reassembled result.
    frag_active: bool = false,
    frag_is_text: bool = false,
    frag_buf: std.ArrayList(u8) = .empty,
};

var next_conn_id: u64 = 1;
var ws_connections: std.AutoHashMapUnmanaged(u64, *WsConn) = .empty;
var conn_mutex: py.Mutex = .{};

fn registerConnection(stream: py.NetStream) struct { id: u64, conn: *WsConn } {
    conn_mutex.lock();
    defer conn_mutex.unlock();
    const id = next_conn_id;
    next_conn_id +%= 1;
    if (next_conn_id == 0) next_conn_id = 1;
    const conn = allocator.create(WsConn) catch return .{ .id = 0, .conn = undefined };
    conn.* = .{
        .stream = stream,
        .alive = std.atomic.Value(bool).init(true),
        .write_mutex = .{},
        .last_recv_ns = std.atomic.Value(i64).init(@intCast(py.nanoTimestamp())),
    };
    ws_connections.put(allocator, id, conn) catch {
        allocator.destroy(conn);
        return .{ .id = 0, .conn = undefined };
    };
    return .{ .id = id, .conn = conn };
}

/// Look up a live connection. Returns null if not found or dead. The
/// returned pointer stays valid because releaseConnection removes the entry
/// from the map (under conn_mutex) before freeing, and every I/O primitive
/// re-looks-up by id under the same mutex rather than caching the pointer.
fn lookupConnection(id: u64) ?*WsConn {
    return lookupIn(id, true);
}

/// Look up a connection that is still registered (not yet released), live or
/// not: the close handshake reads on after this side's close cleared `alive`.
fn lookupRegistered(id: u64) ?*WsConn {
    return lookupIn(id, false);
}

fn lookupIn(id: u64, live_only: bool) ?*WsConn {
    conn_mutex.lock();
    defer conn_mutex.unlock();
    const conn = ws_connections.get(id) orelse return null;
    if (live_only and !conn.alive.load(.acquire)) return null;
    // Retain a reference for the caller while still holding conn_mutex, so a
    // concurrent releaseConnection can't remove+free between the get and the
    // caller's use. The caller MUST pair this with unref(conn) (F7).
    _ = conn.refcount.fetchAdd(1, .acq_rel);
    return conn;
}

// ── WebSocket Handler Registry ───────────────────────────────────────────────
//
// WebSocket patterns resolve through the SAME radix trie the HTTP routes use,
// registered under a synthetic method name. A pattern used to be the literal
// key of an exact-match hash map, so `/ws/chat/{room}` only ever matched a
// request for the eleven characters `/ws/chat/{room}` — every real room got a
// miss. Routing them through the trie gives WebSocket routes the parameter
// segments, the wildcard segments and the `{name:converter}` annotations that
// HTTP routes already have, with one implementation behind both.
//
// The trie is a second, WebSocket-only instance rather than a shared one: an
// HTTP verb can never reach a WebSocket handler and vice versa, so keeping the
// two tries disjoint means a WebSocket registration cannot change how any HTTP
// path resolves (or what a 404/405 means there). The synthetic method still
// matters — it lands in the node's custom-method overflow, which is what makes
// the key unambiguous if the two tries are ever merged.

/// The synthetic method WebSocket patterns are registered under. Not an HTTP
/// verb, so `Method.fromString` refuses it and the trie stores it in the
/// per-node custom-method overflow.
const WS_METHOD = "WEBSOCKET";

/// A path parameter's converter, read off the pattern at registration time.
/// `{room}` is `.str`; `{rid:int}` is `.int`. The grammar of each converter is
/// path_param.zig's, the same one the HTTP server and the Python router use.
const WsParamType = path_param.Kind;

/// One `{name}` / `{name:converter}` segment of a registered pattern. `name`
/// slices into the route's owned `pattern`, so it lives exactly as long.
const WsParamSpec = struct {
    name: []const u8,
    type_tag: WsParamType,
};

/// A registered WebSocket route: the connection handler, an optional upgrade
/// guard evaluated BEFORE the 101 is written, and the pattern's parameter
/// converters. `pattern` and `param_specs` are owned by the map entry and are
/// never freed while the route is registered, so a retained snapshot may keep
/// using them after the registry lock is dropped.
const WsRoute = struct {
    handler: *c.PyObject,
    guard: ?*c.PyObject = null,
    pattern: []const u8 = &.{},
    param_specs: []const WsParamSpec = &.{},
};

/// pattern → route. The trie resolves a request path to a pattern; this maps
/// that pattern back to the Python objects serving it.
var ws_handlers: std.StringHashMapUnmanaged(WsRoute) = .{};
/// The WebSocket trie. Lazily created on the first registration so an app with
/// no WebSocket routes never allocates one.
var ws_router: ?router_mod.Router = null;
var ws_mutex: py.Mutex = .{};

fn parseWsParamType(s: []const u8) WsParamType {
    return path_param.Kind.fromName(s) orelse .str;
}

/// Extract the `{name}` / `{name:converter}` segments of `pattern` in order.
/// Every returned `name` slices into `pattern`. Wildcard segments (`*rest`) are
/// not listed: they capture the remainder of the path, which is always a string
/// and can never fail to convert.
fn parseWsParamSpecs(pattern: []const u8) std.mem.Allocator.Error![]WsParamSpec {
    var count: usize = 0;
    var count_it = std.mem.splitScalar(u8, pattern, '/');
    while (count_it.next()) |seg| {
        if (seg.len >= 2 and seg[0] == '{' and seg[seg.len - 1] == '}') count += 1;
    }
    const specs = try allocator.alloc(WsParamSpec, count);
    var i: usize = 0;
    var it = std.mem.splitScalar(u8, pattern, '/');
    while (it.next()) |seg| {
        if (!(seg.len >= 2 and seg[0] == '{' and seg[seg.len - 1] == '}')) continue;
        const inner = seg[1 .. seg.len - 1];
        if (std.mem.findScalar(u8, inner, ':')) |colon| {
            specs[i] = .{ .name = inner[0..colon], .type_tag = parseWsParamType(inner[colon + 1 ..]) };
        } else {
            specs[i] = .{ .name = inner, .type_tag = .str };
        }
        i += 1;
    }
    return specs;
}

/// Does `value` satisfy `type_tag`? A captured segment that the pattern says is
/// an `int` but isn't means this route does not describe this request, so the
/// gate answers 404 — the same answer an unregistered path gets, and the only
/// one that doesn't hand the handler a value its signature rules out.
///
/// Judged on the percent-decoded segment, as the HTTP server judges it. An
/// allocation failure while decoding refuses the route rather than admitting a
/// value nothing checked.
fn wsParamConverts(type_tag: WsParamType, value: []const u8) bool {
    if (type_tag == .str) return true;
    // bounded: scratch for a decoded segment; longer ones are allocated and freed here.
    var scratch: [64]u8 = undefined;
    const seg = path_param.decodeSegment(value, &scratch, allocator) catch return false;
    defer seg.deinit(allocator);
    return path_param.parse(type_tag, seg.text) != null;
}

/// The Python value of a WebSocket path parameter (read from its decoded
/// segment by the converter the pattern declared), or null with an
/// exception set when it could not be built. The upgrade gate has already
/// refused text the converter does not read, so `.refused` cannot reach here; it
/// is answered as a failure (no value) rather than as a substitute.
fn wsTypedParamObject(type_tag: WsParamType, value: []const u8) ?*c.PyObject {
    // bounded: scratch for a decoded segment; longer ones are allocated and freed here.
    var scratch: [64]u8 = undefined;
    const seg = path_param.decodeSegment(value, &scratch, allocator) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer seg.deinit(allocator);
    const parsed = path_param.parse(type_tag, seg.text) orelse {
        py.setValueError("websocket path parameter does not read as its converter", .{});
        return null;
    };
    return switch (parsed) {
        .int => |n| c.PyLong_FromLongLong(n),
        .float => |f| c.PyFloat_FromDouble(f),
        .boolean => |b| c.PyBool_FromLong(if (b) 1 else 0),
        .text => |s| py.newStrPathUtf8(s),
    };
}

/// Register (or replace) the route for `pattern`. The GIL must be held.
///
/// Transactional across BOTH stores. Replacing an already-registered pattern
/// touches only the Python references — the trie already resolves that pattern
/// and its converters cannot have changed — so a hot reload re-running the
/// decorators never grows the trie. A first registration reserves the map slot,
/// publishes the pattern into the trie, and only then takes the new references;
/// if the trie refuses the pattern the reserved slot is removed again, so the
/// caller sees an exception and the server resolves exactly the routes it
/// resolved before the call.
///
/// The replaced route's references are dropped with ws_mutex released: a
/// Py_DecRef can run an arbitrary Python finalizer, and running one under the
/// registry lock would let application code re-enter registration and deadlock.
pub fn registerWsHandler(
    pattern: []const u8,
    handler: *c.PyObject,
    guard: ?*c.PyObject,
) router_mod.AddRouteError!void {
    var replaced: ?WsRoute = null;
    {
        ws_mutex.lock();
        defer ws_mutex.unlock();

        if (ws_handlers.getEntry(pattern)) |entry| {
            replaced = entry.value_ptr.*;
            c.Py_IncRef(handler);
            if (guard) |g| c.Py_IncRef(g);
            entry.value_ptr.handler = handler;
            entry.value_ptr.guard = guard;
        } else {
            const owned_pattern = try allocator.dupe(u8, pattern);
            errdefer allocator.free(owned_pattern);
            const specs = try parseWsParamSpecs(owned_pattern);
            errdefer allocator.free(specs);

            if (ws_router == null) ws_router = try router_mod.Router.init(allocator);
            const gop = try ws_handlers.getOrPut(allocator, owned_pattern);
            gop.key_ptr.* = owned_pattern;
            // A refused pattern must leave the registry exactly as it was: give
            // the reserved slot back before propagating. `remove` cannot fail.
            ws_router.?.addRoute(WS_METHOD, owned_pattern, owned_pattern) catch |err| {
                _ = ws_handlers.remove(owned_pattern);
                return err;
            };
            c.Py_IncRef(handler);
            if (guard) |g| c.Py_IncRef(g);
            gop.value_ptr.* = .{
                .handler = handler,
                .guard = guard,
                .pattern = owned_pattern,
                .param_specs = specs,
            };
        }
    }

    if (replaced) |old| {
        c.Py_DecRef(old.handler);
        if (old.guard) |g| c.Py_DecRef(g);
    }
}

/// Resolve `path` through the WebSocket trie and retain the route that serves
/// it, filling `out_match` with the captured parameters. The GIL must be held
/// (the increfs publish an owned reference to the caller). Returns null when no
/// pattern matches or a captured segment fails its converter — both are 404.
///
/// The lookup used to hand back a BORROWED pointer that the caller then used
/// across a GIL gap. A concurrent re-registration — which is exactly what hot
/// reload does when it re-runs the `@app.websocket` decorators — could drop the
/// last reference to a handler an accepting worker was about to call. An owned
/// snapshot removes that window entirely. Pair with `releaseWsRoute`.
///
/// On a hit the caller owns `out_match` and must `deinit()` it (a wildcard
/// capture joins the remaining segments into a heap allocation).
fn retainWsRoute(path: []const u8, out_match: *router_mod.RouteMatch) ?WsRoute {
    ws_mutex.lock();
    defer ws_mutex.unlock();
    if (ws_router == null) return null;
    if (!ws_router.?.findRouteInto(WS_METHOD, path, out_match)) return null;
    const route = ws_handlers.get(out_match.handler_key) orelse {
        out_match.deinit();
        return null;
    };
    for (route.param_specs) |spec| {
        const value = out_match.params.get(spec.name) orelse {
            out_match.deinit();
            return null;
        };
        if (!wsParamConverts(spec.type_tag, value)) {
            out_match.deinit();
            return null;
        }
    }
    c.Py_IncRef(route.handler);
    if (route.guard) |g| c.Py_IncRef(g);
    return route;
}

/// Drop a reference taken by `retainWsRoute`. The GIL must be held and NO
/// native lock may be: the final decref can run a Python finalizer, and running
/// one under ws_mutex would let application code re-enter the registry.
fn releaseWsRoute(route: WsRoute) void {
    c.Py_DecRef(route.handler);
    if (route.guard) |g| c.Py_DecRef(g);
}

/// The declared converter for `name` on this route, `.str` when the pattern did
/// not annotate it (which is also the right answer for a wildcard capture).
fn wsParamTypeFor(route: WsRoute, name: []const u8) WsParamType {
    for (route.param_specs) |spec| {
        if (std.mem.eql(u8, spec.name, name)) return spec.type_tag;
    }
    return .str;
}

/// Build the `path_params` mapping the handler receives: every captured segment
/// converted to the type its pattern declared. The GIL must be held.
///
/// The values have already passed `wsParamConverts` at the gate, so a parse
/// here cannot fail on content; one that somehow does is a failure (null, with
/// the exception set), never the raw text under a key whose converter promised
/// an int. Null otherwise only on allocation failure.
fn buildPathParamsDict(route: WsRoute, params: *const router_mod.RouteParams) ?*c.PyObject {
    const dict = c.PyDict_New() orelse return null;
    for (params.entries()) |entry| {
        // Names come from the pattern (ASCII by construction); values come off
        // the wire, so both go through the never-raising decoders — a pending
        // exception here would ride into the handler call.
        const key = py.newStrPathUtf8(entry.key) orelse {
            c.Py_DecRef(dict);
            return null;
        };
        defer c.Py_DecRef(key);
        // Every value is the percent-decoded segment, `str` included: the text
        // the native HTTP server hands a handler and the text an ASGI server's
        // decoded path gives the Python router.
        const value: ?*c.PyObject = wsTypedParamObject(wsParamTypeFor(route, entry.key), entry.value);
        const val = value orelse {
            c.Py_DecRef(dict);
            return null;
        };
        defer c.Py_DecRef(val);
        if (c.PyDict_SetItem(dict, key, val) != 0) {
            c.Py_DecRef(dict);
            return null;
        }
    }
    return dict;
}

// ── Pre-upgrade gate ─────────────────────────────────────────────────────────
//
// Everything that can refuse a WebSocket runs here, while the connection is
// still a plain HTTP request and an ordinary status code is still available.
// Previously the 101 went out first and an unknown path or a failed policy
// check could only be reported as a WebSocket close code — invisible to every
// proxy, load balancer and rate limiter between us and the client, and paid for
// with a completed handshake plus a connection registry slot.

/// The only statuses an upgrade guard may deny with. Anything else (including a
/// raised exception, a coroutine, or a non-integer) collapses to 403: a guard
/// that malfunctions must never accidentally admit a connection.
fn normalizeDenyStatus(value: c_long) u16 {
    return switch (value) {
        // checked: the switch arm admits only the six literal status codes listed on this line,
        // every one of which fits a u16; anything else takes the 403 default.
        400, 401, 403, 404, 429, 503 => @intCast(value),
        else => 403,
    };
}

/// What a guard decided: a status, and — only on an admission that named one —
/// the principal the guard resolved, an OWNED reference.
///
/// A guard that authenticates the handshake has already done the work of
/// deciding who is connecting. Carrying that answer to the connection is what
/// lets the handler read it rather than resolve the session a second time
/// (which is both a second store read and a second decision that could come
/// out differently from the one that admitted the socket).
const GuardVerdict = struct {
    status: u16,
    principal: ?*c.PyObject = null,
};

/// Call a route's upgrade guard with (path, query_string, headers, path_params).
/// The GIL must be held. Status 0 admits; anything else is the HTTP status to
/// deny with.
///
/// Besides the scalar answers below, a guard may admit with the 2-tuple
/// `(0, principal)`: the connection callback is then handed `principal`. A
/// tuple whose first item is a non-zero integer refuses with that status (the
/// principal is dropped), and any other tuple shape fails closed.
///
/// The guard sees the captured path parameters because a policy on a
/// parameterized route is usually ABOUT them — "may this user join room 42" is
/// not answerable from the raw path alone, and re-parsing the path inside every
/// guard would be a second, divergent implementation of the routing it just
/// went through.
///
/// Fail-closed by construction: the guard's own exception text is cleared rather
/// than printed or returned, so a denial can never reflect credentials or
/// internal state back to an unauthenticated peer.
fn invokeUpgradeGuard(
    guard: *c.PyObject,
    path: []const u8,
    query_string: []const u8,
    headers_section: []const u8,
    route: WsRoute,
    params: *const router_mod.RouteParams,
) GuardVerdict {
    const refuse: GuardVerdict = .{ .status = 403 };
    const py_path = py.newStrPathUtf8(path) orelse {
        c.PyErr_Clear();
        return refuse;
    };
    defer c.Py_DecRef(py_path);
    const py_qs = py.newStrLossless(query_string) orelse {
        c.PyErr_Clear();
        return refuse;
    };
    defer c.Py_DecRef(py_qs);
    const py_headers = buildHeadersDict(headers_section) orelse {
        c.PyErr_Clear();
        return refuse;
    };
    defer c.Py_DecRef(py_headers);
    const py_params = buildPathParamsDict(route, params) orelse {
        c.PyErr_Clear();
        return refuse;
    };
    defer c.Py_DecRef(py_params);
    const py_args = c.PyTuple_Pack(4, py_path, py_qs, py_headers, py_params) orelse {
        c.PyErr_Clear();
        return refuse;
    };
    defer c.Py_DecRef(py_args);

    const result = c.PyObject_Call(guard, py_args, null) orelse {
        c.PyErr_Clear();
        return refuse;
    };
    defer c.Py_DecRef(result);

    // An admission that names who is connecting: exactly (0, principal).
    if (c.PyTuple_Check(result) != 0) {
        if (c.PyTuple_Size(result) != 2) return refuse;
        const head = c.PyTuple_GetItem(result, 0) orelse {
            c.PyErr_Clear();
            return refuse;
        };
        // Only an integer status leads the pair; None/True/False are scalar
        // answers and never stand for one here.
        if (c.PyLong_Check(head) == 0 or c.PyBool_Check(head) != 0) return refuse;
        const status = scalarVerdict(head);
        if (status != 0) return .{ .status = status };
        const principal = c.PyTuple_GetItem(result, 1) orelse {
            c.PyErr_Clear();
            return refuse;
        };
        if (py.isNone(principal)) return .{ .status = 0 };
        c.Py_IncRef(principal);
        return .{ .status = 0, .principal = principal };
    }
    return .{ .status = scalarVerdict(result) };
}

/// A guard's scalar answer as a status: 0 admits, anything else refuses.
fn scalarVerdict(result: *c.PyObject) u16 {
    // None admits — the natural return of a guard that only raises on denial.
    if (py.isNone(result)) return 0;
    // A bool is the other intuitive "yes": True admits, False denies. Checked
    // before the integer path because Python bools ARE integers (True == 1),
    // which would otherwise normalize to 403 and silently reject every
    // successful check.
    if (c.PyBool_Check(result) != 0) {
        return if (c.PyObject_IsTrue(result) == 1) 0 else 403;
    }
    // A coroutine (a guard defined with `async def`) is not an int and lands
    // here as a denial — the pre-upgrade gate runs on the accept worker with no
    // event loop, so an awaitable cannot be evaluated and admitting it unchecked
    // would defeat the guard entirely.
    if (c.PyLong_Check(result) == 0) return 403;
    const value = c.PyLong_AsLong(result);
    if (value == -1 and c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        return 403;
    }
    if (value == 0) return 0;
    return normalizeDenyStatus(value);
}

/// The gate's verdict, and — when it admits — the resolved route.
///
/// The route is looked up ONCE, here, and carried through the handshake into
/// the dispatch. That is what lets the connection callback receive the path
/// parameters the gate extracted (a second lookup would have to re-walk the
/// trie and could see a different route after a hot reload), and it closes the
/// window in which the handler a worker is about to call could have its last
/// reference dropped by a concurrent re-registration.
pub const WsUpgrade = struct {
    /// 0 admits; otherwise the HTTP status the caller must answer with.
    status: u16,
    /// Valid only when `status == 0`: an OWNED reference to the route's handler
    /// (and guard). Released by `handleWebSocket` or `releaseUpgrade`.
    route: ?WsRoute = null,
    /// Valid only when `route != null`. Holds the captured path parameters,
    /// whose values slice into the caller's request buffer.
    match: router_mod.RouteMatch = undefined,
    /// The principal the guard admitted with, when it named one: an OWNED
    /// reference, handed to the connection callback by `handleWebSocket` and
    /// dropped by it or by `releaseUpgrade`.
    principal: ?*c.PyObject = null,
};

/// Decide whether this upgrade may proceed. `tstate` is this worker's saved
/// Python thread state; the GIL is re-released before returning.
///
/// A denial returns with nothing retained. An admission hands the caller an
/// owned route which it must pass to `handleWebSocket` or hand back with
/// `releaseUpgrade`.
pub fn preUpgrade(
    path: []const u8,
    query_string: []const u8,
    headers_section: []const u8,
    tstate: ?*py.PyThreadState,
) WsUpgrade {
    // A path that is not UTF-8 once percent-decoded names no route — the same
    // 404 the HTTP dispatch gives it, decided before the GIL is taken.
    // bounded: scratch for the decoded path; longer ones are allocated and freed in decodedIsText.
    var path_scratch: [256]u8 = undefined;
    const path_is_text = path_param.decodedIsText(path, &path_scratch, allocator) catch
        return .{ .status = 503 };
    if (!path_is_text) return .{ .status = 404 };
    py.PyEval_RestoreThread(tstate);
    var match: router_mod.RouteMatch = undefined;
    const route = retainWsRoute(path, &match) orelse {
        _ = py.PyEval_SaveThread();
        return .{ .status = 404 };
    };
    const verdict: GuardVerdict = if (route.guard) |guard|
        invokeUpgradeGuard(guard, path, query_string, headers_section, route, &match.params)
    else
        .{ .status = 0 };
    if (verdict.status != 0) {
        releaseWsRoute(route);
        match.deinit();
        _ = py.PyEval_SaveThread();
        return .{ .status = verdict.status };
    }
    _ = py.PyEval_SaveThread();
    return .{ .status = 0, .route = route, .match = match, .principal = verdict.principal };
}

/// Hand back an admitted upgrade that will never become a connection (the
/// server was at capacity, or the handshake write failed). Takes the GIL to
/// drop the retained references, exactly as the dispatch path would.
pub fn releaseUpgrade(upgrade: *WsUpgrade, tstate: ?*py.PyThreadState) void {
    const route = upgrade.route orelse return;
    py.PyEval_RestoreThread(tstate);
    releaseWsRoute(route);
    if (upgrade.principal) |p| c.Py_DecRef(p);
    _ = py.PyEval_SaveThread();
    upgrade.match.deinit();
    upgrade.route = null;
    upgrade.principal = null;
}

// ── Python API ───────────────────────────────────────────────────────────────

/// Raise the Python exception for a WebSocket pattern the trie refused. A
/// malformed pattern is a defect in the caller's route table, so it names the
/// exact typo rather than registering something subtly different; only a real
/// allocation failure raises RuntimeError.
fn setWsRegistrationError(err: router_mod.AddRouteError, pattern: []const u8) void {
    switch (err) {
        error.InvalidPath => py.setValueError("websocket: pattern must start with '/': {s}", .{pattern}),
        error.UnclosedParam => py.setValueError("websocket: unclosed '{{' in pattern: {s}", .{pattern}),
        error.EmptyParamName => py.setValueError("websocket: empty parameter name in pattern: {s}", .{pattern}),
        error.MalformedParam => py.setValueError("websocket: misplaced '{{' or '}}' in pattern: {s}", .{pattern}),
        error.UnnamedWildcard => py.setValueError("websocket: wildcard needs a name (e.g. '*path') in pattern: {s}", .{pattern}),
        error.WildcardNotLast => py.setValueError(
            "websocket: a wildcard ('*name' or '{{name:path}}') matches every remaining " ++
                "segment, so nothing written after it can match. Move it to the end " ++
                "of the pattern, or use a single-segment parameter: {s}",
            .{pattern},
        ),
        error.TooManyParams => py.setValueError(
            "websocket: pattern declares more than {d} parameters, which a match cannot carry: {s}",
            .{ router_mod.MAX_ROUTE_PARAMS, pattern },
        ),
        error.OutOfMemory => py.setError("websocket: out of memory registering pattern: {s}", .{pattern}),
    }
}

/// _server_add_ws_route(pattern, handler, guard=None) — register a WebSocket
/// handler and an optional pre-upgrade guard. The pattern may carry `{name}` /
/// `{name:converter}` segments and a trailing `*rest` wildcard, resolved by the
/// same radix trie the HTTP routes use.
pub fn server_add_ws_route(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var path_c: [*c]const u8 = null;
    var handler: ?*c.PyObject = null;
    var guard_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "sO|O", &path_c, &handler, &guard_obj) == 0) return null;

    if (c.PyCallable_Check(handler.?) == 0) {
        py.setValueError("websocket: handler must be callable", .{});
        return null;
    }
    // Normalize an explicit None to "no guard" so callers can pass the kwarg
    // through unconditionally.
    var guard: ?*c.PyObject = guard_obj;
    if (guard) |g| {
        if (py.isNone(g)) {
            guard = null;
        } else if (c.PyCallable_Check(g) == 0) {
            py.setValueError("websocket: guard must be callable", .{});
            return null;
        }
    }

    const pattern = std.mem.span(path_c);
    registerWsHandler(pattern, handler.?, guard) catch |err| {
        setWsRegistrationError(err, pattern);
        return null;
    };

    return py.pyNone();
}

// ── Python C API: WebSocket Configuration ────────────────────────────────────

/// _server_set_ws_config(max_msg_size, ping_interval_s, pong_timeout_s)
/// Configure WebSocket protocol parameters.
pub fn server_set_ws_config(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var msg_size: c_long = 0;
    var ping_s: c_long = 0;
    var pong_s: c_long = 0;
    if (c.PyArg_ParseTuple(args, "lll", &msg_size, &ping_s, &pong_s) == 0) return null;

    if (msg_size > 0) max_message_size = @intCast(msg_size);
    ping_interval_ns = @as(i128, ping_s) * std.time.ns_per_s;
    pong_timeout_ns = @as(i128, pong_s) * std.time.ns_per_s;

    return py.pyNone();
}

/// _server_get_ws_config() -> (max_msg_size, ping_interval_s, pong_timeout_s)
pub fn server_get_ws_config(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const msg = c.PyLong_FromUnsignedLongLong(max_message_size) orelse return null;
    defer c.Py_DecRef(msg);
    const ping_s: i64 = @intCast(@divTrunc(ping_interval_ns, std.time.ns_per_s));
    const pong_s: i64 = @intCast(@divTrunc(pong_timeout_ns, std.time.ns_per_s));
    const ping = c.PyLong_FromLongLong(ping_s) orelse return null;
    defer c.Py_DecRef(ping);
    const pong = c.PyLong_FromLongLong(pong_s) orelse return null;
    defer c.Py_DecRef(pong);
    // PyTuple_Pack INCREFs each item; without these defers the three fresh
    // PyLongs would leak on every _server_get_ws_config call.
    return c.PyTuple_Pack(3, msg, ping, pong);
}

// ── Helpers ──────────────────────────────────────────────────────────────────

fn readExact(stream: py.NetStream, buf: []u8) !void {
    var total: usize = 0;
    while (total < buf.len) {
        const n = try stream.read(buf[total..]);
        if (n == 0) return error.ConnectionClosed;
        total += n;
    }
}

// ── Unit tests (fixtures) ───────────────────────────────────────────────────

/// Build a minimal WsConn for exercising the pure fragmentation state machine.
/// handleDataFrame only touches the frag_* fields, so stream can be undefined.
fn testConn() WsConn {
    return .{
        .stream = undefined,
        .alive = std.atomic.Value(bool).init(true),
        .write_mutex = .{},
    };
}

test "handleDataFrame: unfragmented text and binary" {
    var conn = testConn();
    defer conn.frag_buf.deinit(allocator);

    const t = Frame{ .fin = true, .opcode = .text, .payload = "hi" };
    switch (handleDataFrame(&conn, &t)) {
        .message => |m| {
            try std.testing.expect(m.is_text);
            try std.testing.expectEqualStrings("hi", m.data);
        },
        else => return error.TestUnexpectedResult,
    }
    const b = Frame{ .fin = true, .opcode = .binary, .payload = &[_]u8{ 0xFF, 0x00 } };
    switch (handleDataFrame(&conn, &b)) {
        .message => |m| try std.testing.expect(!m.is_text),
        else => return error.TestUnexpectedResult,
    }
}

test "handleDataFrame: RFC 6455 §5.4 fragmentation reassembly" {
    var conn = testConn();
    defer conn.frag_buf.deinit(allocator);

    // "He" (start, FIN=0) + "ll" (continuation) + "o" (continuation, FIN=1).
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = false, .opcode = .text, .payload = "He" }) == .buffered);
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = false, .opcode = .continuation, .payload = "ll" }) == .buffered);
    switch (handleDataFrame(&conn, &Frame{ .fin = true, .opcode = .continuation, .payload = "o" })) {
        .message => |m| {
            try std.testing.expect(m.is_text);
            try std.testing.expectEqualStrings("Hello", m.data);
        },
        else => return error.TestUnexpectedResult,
    }
}

test "handleDataFrame: §5.4 violations fail the connection" {
    var conn = testConn();
    defer conn.frag_buf.deinit(allocator);

    // Continuation with no in-progress message.
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = true, .opcode = .continuation, .payload = "x" }) == .protocol_error);

    // A new data frame while a fragmented message is in progress.
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = false, .opcode = .text, .payload = "a" }) == .buffered);
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = true, .opcode = .text, .payload = "b" }) == .protocol_error);

    // Reserved (unknown) opcode.
    var c2 = testConn();
    defer c2.frag_buf.deinit(allocator);
    try std.testing.expect(handleDataFrame(&c2, &Frame{ .fin = true, .opcode = @fromBackingInt(@intCast(0x3)), .payload = "" }) == .protocol_error);
}

test "handleDataFrame: §8.1 text UTF-8 validation, binary exempt" {
    var conn = testConn();
    defer conn.frag_buf.deinit(allocator);

    // Lone 0xFF is invalid UTF-8 → 1007 for text.
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = true, .opcode = .text, .payload = &[_]u8{0xFF} }) == .invalid_utf8);
    // Same bytes in a binary frame are fine.
    switch (handleDataFrame(&conn, &Frame{ .fin = true, .opcode = .binary, .payload = &[_]u8{0xFF} })) {
        .message => |m| try std.testing.expect(!m.is_text),
        else => return error.TestUnexpectedResult,
    }
    // Invalid UTF-8 split across fragments is caught on reassembly.
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = false, .opcode = .text, .payload = &[_]u8{0xE2} }) == .buffered);
    try std.testing.expect(handleDataFrame(&conn, &Frame{ .fin = true, .opcode = .continuation, .payload = &[_]u8{0x28} }) == .invalid_utf8);
}

test "parseFrameFromBuffer: reserved bits are a protocol violation (§5.2)" {
    // FIN + <reserved> + text opcode, masked, len 0. Reserved bit must be fatal.
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0xC1, 0x80 }) == .fatal); // RSV1
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0xA1, 0x80 }) == .fatal); // RSV2
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0x91, 0x80 }) == .fatal); // RSV3
    // No reserved bits, unmasked → still fatal (must be masked), but not for RSV.
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0x81, 0x00 }) == .fatal); // unmasked
}

test "parseFrameFromBuffer: non-minimal length encoding rejected (§5.2)" {
    // len 5 (fits the 7-bit form) sent in the 16-bit form → fatal.
    // 0x81 = FIN+text, 0xFE = masked + 126 marker, then u16 length 5.
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0x81, 0xFE, 0x00, 0x05 }) == .fatal);
    // len 5 sent in the 64-bit form → fatal.
    // 0x81, 0xFF = masked + 127 marker, then u64 length 5.
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0x81, 0xFF, 0, 0, 0, 0, 0, 0, 0, 5 }) == .fatal);
    // Boundary: 126 IS the minimal use of the 16-bit form — not a length error
    // (incomplete here only because no mask key / payload follows).
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0x81, 0xFE, 0x00, 0x7E }) == .incomplete);
    // Boundary: 65536 IS the minimal use of the 64-bit form — not a length error.
    try std.testing.expect(parseFrameFromBuffer(&[_]u8{ 0x81, 0xFF, 0, 0, 0, 0, 0, 1, 0, 0 }) == .incomplete);
}

test "getWebSocketProtocol: selects exactly one subprotocol (§4.2.2)" {
    const h1 = "GET / HTTP/1.1\r\nSec-WebSocket-Protocol: a, b, c\r\n\r\n";
    try std.testing.expectEqualStrings("a", getWebSocketProtocol(h1).?);
    const h2 = "GET / HTTP/1.1\r\nSec-WebSocket-Protocol: chat\r\n\r\n";
    try std.testing.expectEqualStrings("chat", getWebSocketProtocol(h2).?);
    const h3 = "GET / HTTP/1.1\r\nSec-WebSocket-Protocol:   x  ,y\r\n\r\n";
    try std.testing.expectEqualStrings("x", getWebSocketProtocol(h3).?);
    // Absent header → null.
    try std.testing.expect(getWebSocketProtocol("GET / HTTP/1.1\r\nHost: x\r\n\r\n") == null);
}

test "closeResponseCode: §5.5.1/§7.4 validation" {
    try std.testing.expectEqual(@as(u16, 1000), closeResponseCode(""));
    try std.testing.expectEqual(@as(u16, 1002), closeResponseCode(&[_]u8{0x03})); // 1-byte
    try std.testing.expectEqual(@as(u16, 1000), closeResponseCode(&[_]u8{ 0x03, 0xE8 })); // 1000, empty reason
    try std.testing.expectEqual(@as(u16, 1000), closeResponseCode(&[_]u8{ 0x03, 0xE8, 'o', 'k' })); // 1000 + "ok"
    try std.testing.expectEqual(@as(u16, 1002), closeResponseCode(&[_]u8{ 0x03, 0xEC })); // 1004 (invalid)
    try std.testing.expectEqual(@as(u16, 1007), closeResponseCode(&[_]u8{ 0x03, 0xE8, 0xFF })); // bad UTF-8 reason
}
