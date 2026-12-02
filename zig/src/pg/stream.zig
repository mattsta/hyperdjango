const std = @import("std");
const lib = @import("lib.zig");
const compat = @import("pg.zig");
const blocking = compat.blocking;
const tls = @import("tls.zig");
const openssl = @import("openssl.zig");
const gss = @import("gss.zig");

const posix = std.posix;

const Allocator = std.mem.Allocator;

/// Where one connection goes: a TCP host and port, or a Unix-domain socket
/// directory (`host` beginning with `/`) and the port that names the socket
/// file in it (`<dir>/.s.PGSQL.<port>`).
pub const Endpoint = struct {
    host: []const u8,
    port: u16 = 5432,
    /// The name TLS verifies and sends as SNI, when it is not `host` (a
    /// `hostaddr` target: `host` is the address, this the name, possibly
    /// empty).
    server_name: ?[]const u8 = null,
    /// `host` is a numeric address that must never be looked up (`hostaddr`).
    numeric_only: bool = false,

    pub fn isUnix(self: Endpoint) bool {
        return !self.numeric_only and self.host.len > 0 and self.host[0] == '/';
    }

    pub fn tlsName(self: Endpoint) []const u8 {
        return self.server_name orelse self.host;
    }
};

/// What the server said to an SSLRequest.
pub const TlsOutcome = enum { encrypted, refused };

/// What the server said to a GSSENCRequest.
pub const GssOutcome = enum { encrypted, refused };

/// The ways a GSS-encrypted packet can fail once the session is up.
pub const GssIoError = error{ GssPacketTooLarge, GssUnwrapFailed, GssWrapFailed, GssNotConfidential };

/// One connection's byte stream: a socket, and the TLS or GSSAPI session on it
/// once one is negotiated. Every read and write of the wire goes through here
/// — the query path, COPY, pipelining, the handshake, LISTEN — so encryption
/// is a property of the stream and none of them branch on it.
///
/// Copied by value (the reader keeps a copy): the TLS and GSSAPI sessions
/// live behind pointers, so every copy is the same session. Only `close`
/// frees them, once.
pub const Stream = struct {
    socket: posix.socket_t,
    tls_session: ?*Session = null,
    gss_session: ?*gss.Session = null,

    pub const Session = struct {
        ssl: *openssl.SSL,
        /// A fatal TLS error was seen: no close_notify is sent on close.
        failed: bool = false,
    };

    pub const ReadError = IoError || GssIoError || error{TlsReadFailed};
    pub const WriteError = IoError || GssIoError || error{TlsWriteFailed};

    /// Connect a plain socket to `endpoint` by `deadline_ns`: name
    /// resolution, every address, and each connect's wait inside it.
    pub fn open(allocator: Allocator, endpoint: Endpoint, deadline_ns: i128) !Stream {
        // The whole connect is one blocking section: the name lookup's wait
        // (a condition wait under the lookup's lock, which is why the section
        // encloses it rather than sitting beside the syscalls), each address's
        // poll for writability, and a Unix-socket connect.
        const section = blocking.begin();
        defer section.end();
        const socket = if (endpoint.isUnix())
            try connectUnix(endpoint.host, endpoint.port, deadline_ns)
        else if (endpoint.numeric_only)
            try tcpConnectNumeric(endpoint.host, endpoint.port, deadline_ns)
        else
            try tcpConnectBy(allocator, endpoint.host, endpoint.port, deadline_ns);
        return .{ .socket = socket };
    }

    /// Open TLS on this connected socket. `negotiate` sends PostgreSQL's
    /// SSLRequest first and reads the server's one-byte answer (a server that
    /// answers `N` is `refused`, the socket still usable in clear text);
    /// without it the handshake starts at once (PostgreSQL 17's direct TLS).
    /// The context is taken from `source` only once the server has agreed to
    /// TLS, so a server that refuses it costs no context.
    pub fn startTls(self: *Stream, allocator: Allocator, source: *tls.Source, host: []const u8, negotiate: bool, deadline_ns: i128) !TlsOutcome {
        if (negotiate) {
            // bounded: the eight bytes of an SSLRequest (length 8, code 80877103).
            try writeSocket(self.socket, &.{ 0, 0, 0, 8, 4, 210, 22, 47 });
            // bounded: the single byte PostgreSQL answers an SSLRequest with.
            var answer = [1]u8{0};
            try readOneBy(self.socket, &answer, deadline_ns);
            switch (answer[0]) {
                'S' => {},
                'N' => return .refused,
                // 'E': a server too old to know the request answers with an
                // ErrorResponse; anything else is not a PostgreSQL server.
                else => {
                    tls.note("the server answered the SSLRequest with 0x{x:0>2}, not 'S' or 'N'", .{answer[0]});
                    return error.TlsHandshakeFailed;
                },
            }
        }
        const ctx = try source.get();
        const s = try ctx.handshake(self.socket, host, deadline_ns);
        errdefer openssl.SSL_free(s);
        const session = try allocator.create(Session);
        session.* = .{ .ssl = s };
        self.tls_session = session;
        return .encrypted;
    }

    pub fn isTls(self: *const Stream) bool {
        return self.tls_session != null;
    }

    pub fn isGss(self: *const Stream) bool {
        return self.gss_session != null;
    }

    /// The negotiated TLS protocol version ("TLSv1.3"), or "" on a stream
    /// that is not TLS.
    pub fn tlsVersion(self: *const Stream) []const u8 {
        const session = self.tls_session orelse return "";
        return std.mem.span(openssl.SSL_get_version(session.ssl));
    }

    /// Open GSSAPI encryption on this connected socket (`gss.zig`): the
    /// GSSENCRequest, the server's one-byte answer (`N` is `refused`, the
    /// socket still usable for the next method), then the context exchange as
    /// length-prefixed tokens toward `cfg.srvname`@`host`, all by
    /// `deadline_ns`. After it every read and write of this stream is a
    /// gss_wrap packet.
    pub fn startGss(self: *Stream, allocator: Allocator, api: *const gss.Api, cfg: gss.Config, host: []const u8, deadline_ns: i128) !GssOutcome {
        try writeSocket(self.socket, &gss.GSSENC_REQUEST);
        // bounded: the single byte PostgreSQL answers a GSSENCRequest with.
        var answer = [1]u8{0};
        try readExactBy(self.socket, &answer, deadline_ns, "the GSSENCRequest");
        switch (answer[0]) {
            'G' => {},
            'N' => return .refused,
            // 'E': a server too old to know the request (PostgreSQL < 12)
            // answers with an ErrorResponse and closes; anything else is not
            // a PostgreSQL server.
            'E' => {
                tls.note("the server answered the GSSENCRequest with an error (a server without GSSAPI encryption)", .{});
                return error.GssHandshakeFailed;
            },
            else => {
                tls.note("the server answered the GSSENCRequest with 0x{x:0>2}, not 'G' or 'N'", .{answer[0]});
                return error.GssHandshakeFailed;
            },
        }
        var flags = gss.ENC_FLAGS;
        if (cfg.delegation) flags |= gss.GSS_C_DELEG_FLAG;
        var exchange = try gss.Exchange.start(api, cfg.srvname, host, flags);
        defer exchange.deinit();
        // The server's tokens, read into one buffer of the protocol's most.
        const token_buf = try allocator.alloc(u8, gss.MAX_TOKEN_LEN);
        defer allocator.free(token_buf);
        var input: []const u8 = &.{};
        while (true) {
            const out = try exchange.step(input, deadline_ns);
            if (out.len > 0) {
                // bounded: the four bytes of a token's length word.
                var head: [4]u8 = undefined;
                // checked: step refuses a token over MAX_TOKEN_LEN (65532), inside a u32.
                std.mem.writeInt(u32, &head, @intCast(out.len), .big);
                try writeSocket(self.socket, &head);
                try writeSocket(self.socket, out);
            }
            if (exchange.complete) break;
            // bounded: the four bytes of a token's length word.
            var head: [4]u8 = undefined;
            try readExactBy(self.socket, &head, deadline_ns, "the GSSAPI exchange");
            if (head[0] == 'E') return serverErrorInExchange(allocator, self.socket, head, deadline_ns);
            const len: usize = std.mem.readInt(u32, &head, .big);
            if (len > gss.MAX_TOKEN_LEN) {
                tls.note("the server sent a GSSAPI token of {d} bytes, more than the {d} the protocol allows", .{ len, gss.MAX_TOKEN_LEN });
                return error.GssTokenTooLarge;
            }
            try readExactBy(self.socket, token_buf[0..len], deadline_ns, "the GSSAPI exchange");
            input = token_buf[0..len];
        }
        if (exchange.ret_flags & gss.GSS_C_CONF_FLAG == 0) {
            tls.note("the GSSAPI security context does not provide confidentiality", .{});
            return error.GssNotConfidential;
        }
        const ctx = exchange.takeContext() orelse return error.GssInitFailed;
        self.gss_session = try gss.Session.create(allocator, api, ctx);
        return .encrypted;
    }

    /// Close the socket, ending TLS first with a close_notify when the
    /// session is healthy. `allocator` frees the session.
    pub fn closeWith(self: *Stream, allocator: Allocator) void {
        if (self.gss_session) |session| {
            session.destroy(allocator);
            self.gss_session = null;
        }
        if (self.tls_session) |session| {
            if (!session.failed) {
                const section = blocking.begin();
                defer section.end();
                openssl.ERR_clear_error();
                _ = openssl.SSL_shutdown(session.ssl);
                openssl.ERR_clear_error();
            }
            openssl.SSL_free(session.ssl);
            allocator.destroy(session);
            self.tls_session = null;
        }
        _ = std.posix.system.close(self.socket);
    }

    /// The best-effort Terminate a closing connection sends. Never fails and
    /// never panics: raw sendto for a plain socket (std.posix's wrappers treat
    /// EPIPE/EBADF as unreachable), one TLS record otherwise.
    pub fn sendTerminate(self: *const Stream) void {
        // bounded: the five bytes of the protocol's Terminate message, a constant.
        const terminate = [_]u8{ 'X', 0, 0, 0, 4 };
        const section = blocking.begin();
        defer section.end();
        if (self.tls_session) |session| {
            if (session.failed) return;
            var written: usize = 0;
            openssl.ERR_clear_error();
            if (openssl.SSL_write_ex(session.ssl, &terminate, terminate.len, &written) != 1) session.failed = true;
            openssl.ERR_clear_error();
            return;
        }
        if (self.gss_session) |session| {
            if (session.failed) return;
            const frame = session.wrapInto(&terminate) catch return;
            _ = std.c.sendto(self.socket, frame.ptr, frame.len, 0, null, 0);
            return;
        }
        _ = std.c.sendto(self.socket, &terminate, terminate.len, 0, null, 0);
    }

    pub fn writeAll(self: *const Stream, data: []const u8) WriteError!void {
        if (self.gss_session) |session| return gssWriteAll(session, self.socket, data);
        const session = self.tls_session orelse return writeSocket(self.socket, data);
        // SSL_write_ex of nothing is an error, not a no-op.
        if (data.len == 0) return;
        var errno: c_int = 0;
        var why: c_int = 0;
        const ok = ok: {
            const section = blocking.begin();
            defer section.end();
            openssl.ERR_clear_error();
            var written: usize = 0;
            const rc = openssl.SSL_write_ex(session.ssl, data.ptr, data.len, &written);
            if (rc == 1 and written == data.len) break :ok true;
            why = openssl.SSL_get_error(session.ssl, rc);
            errno = currentErrno();
            break :ok false;
        };
        if (ok) return;
        session.failed = true;
        if (why == openssl.SSL_ERROR_SYSCALL and errno != 0) return mapIoErrno(errno, error.WriteFailed);
        // bounded: tlsReason clips OpenSSL's reason string to this buffer's length.
        var reason: [160]u8 = undefined;
        tls.note("TLS write failed: {s}", .{tlsReason(&reason)});
        return error.TlsWriteFailed;
    }

    pub fn read(self: *const Stream, buf: []u8) ReadError!usize {
        if (self.gss_session) |session| return gssRead(session, self.socket, buf);
        const session = self.tls_session orelse return readSocket(self.socket, buf);
        var got: usize = 0;
        var errno: c_int = 0;
        var why: c_int = 0;
        const ok = ok: {
            const section = blocking.begin();
            defer section.end();
            openssl.ERR_clear_error();
            const rc = openssl.SSL_read_ex(session.ssl, buf.ptr, buf.len, &got);
            if (rc == 1) break :ok true;
            why = openssl.SSL_get_error(session.ssl, rc);
            errno = currentErrno();
            break :ok false;
        };
        if (ok) return got;
        switch (why) {
            // The socket's receive timeout (SO_RCVTIMEO: the reader's deadline,
            // the listener's wakeup) ends a blocking read with EAGAIN, which
            // OpenSSL reports as WANT_READ; the session is intact and the next
            // read carries on. A signal before any byte moved is EINTR.
            openssl.SSL_ERROR_WANT_READ, openssl.SSL_ERROR_WANT_WRITE => {
                openssl.ERR_clear_error();
                return if (errno == E.INTR) error.Interrupted else error.SocketTimedOut;
            },
            // The peer's close_notify: a clean end of the stream.
            openssl.SSL_ERROR_ZERO_RETURN => {
                session.failed = true;
                return error.EndOfStream;
            },
            openssl.SSL_ERROR_SYSCALL => {
                session.failed = true;
                if (openssl.ERR_peek_last_error() == 0) {
                    openssl.ERR_clear_error();
                    if (errno == 0) return error.EndOfStream;
                    return mapIoErrno(errno, error.ReadFailed);
                }
            },
            else => session.failed = true,
        }
        // bounded: tlsReason clips OpenSSL's reason string to this buffer's length.
        var reason: [160]u8 = undefined;
        tls.note("TLS read failed: {s}", .{tlsReason(&reason)});
        return error.TlsReadFailed;
    }

    /// Whether an IDLE connection has anything to say (see the pool's
    /// `idleConnectionHasSpoken`). Over TLS, bytes on the socket may be a
    /// protocol record with no application data in it (a session ticket, a
    /// key update): they are read non-blocking and only application data, an
    /// alert or the end of the stream counts as spoken.
    pub fn idleHasSpoken(self: *const Stream) bool {
        // GSSAPI packets carry nothing but the protocol: a byte on the socket,
        // or a packet already begun or unwrapped, is the server speaking.
        if (self.gss_session) |session| {
            if (session.pending().len > 0 or session.recv_len > 0) return true;
            return rawPeek(self.socket) != .nothing;
        }
        const session = self.tls_session orelse return rawPeek(self.socket) != .nothing;
        if (openssl.SSL_has_pending(session.ssl) != 0) return true;
        switch (rawPeek(self.socket)) {
            .nothing => return false,
            .closed => return true,
            .bytes => {},
        }
        // Bytes under TLS may be a record that is not the server speaking (a
        // TLS 1.3 session ticket after the handshake): let OpenSSL read it.
        const flags = fcntlInt(self.socket, F_GETFL, 0);
        _ = fcntlInt(self.socket, F_SETFL, flags | O_NONBLOCK_FLAG);
        defer _ = fcntlInt(self.socket, F_SETFL, flags);
        // bounded: one byte peeked; nothing is consumed from the stream.
        var one: [1]u8 = undefined;
        var got: usize = 0;
        openssl.ERR_clear_error();
        const rc = openssl.SSL_peek_ex(session.ssl, &one, 1, &got);
        if (rc == 1) return true;
        const why = openssl.SSL_get_error(session.ssl, rc);
        openssl.ERR_clear_error();
        return why != openssl.SSL_ERROR_WANT_READ;
    }

    /// RFC 5929 `tls-server-end-point` data for SCRAM channel binding, or
    /// null on a clear-text stream.
    // bounded: 64 bytes is EVP_MAX_MD_SIZE, the most X509_digest writes; tls.serverEndPoint checks the length it reports.
    pub fn serverEndPoint(self: *const Stream, out: *[64]u8) ?[]const u8 {
        const session = self.tls_session orelse return null;
        return tls.serverEndPoint(session.ssl, out);
    }
};

fn tlsReason(out: []u8) []const u8 {
    const code = openssl.ERR_peek_last_error();
    defer openssl.ERR_clear_error();
    if (code == 0) return "the connection failed";
    if (openssl.ERR_reason_error_string(code)) |r| {
        const s = std.mem.span(r);
        const n = @min(s.len, out.len);
        @memcpy(out[0..n], s[0..n]);
        return out[0..n];
    }
    return "the connection failed";
}

/// What an idle socket holds, read without consuming or blocking: one
/// recv(MSG_PEEK | MSG_DONTWAIT). Not poll(2): a zero-timeout poll measured
/// 31.6 us per call on macOS (a non-blocking peek, under 1 us), and the
/// thread-owned path asks before every statement.
const Peeked = enum { nothing, bytes, closed };

fn rawPeek(fd: posix.socket_t) Peeked {
    // bounded: one byte peeked; nothing is consumed from the stream.
    var one: [1]u8 = undefined;
    const n = std.c.recv(fd, &one, 1, std.c.MSG.PEEK | std.c.MSG.DONTWAIT);
    if (n > 0) return .bytes;
    if (n == 0) return .closed;
    const errno = currentErrno();
    if (errno == E.AGAIN_LINUX or errno == E.AGAIN_MACOS or errno == E.INTR) return .nothing;
    return .closed;
}

const F_GETFL: c_int = 3;
const F_SETFL: c_int = 4;
const O_NONBLOCK_FLAG: c_int = if (@import("builtin").target.os.tag == .linux) 0o4000 else 0o0004;
fn fcntlInt(fd: c_int, cmd: c_int, arg: c_int) c_int {
    return fcntl(fd, cmd, arg);
}

// ── GSS-encrypted reads and writes ──

/// Fill `buf` from the GSS session: plaintext already unwrapped first, else
/// one whole packet read (exactly its bytes, never into the next one) and
/// unwrapped. A receive timeout part-way through a packet keeps what was
/// read; the next read carries on from it.
fn gssRead(session: *gss.Session, socket: posix.socket_t, buf: []u8) Stream.ReadError!usize {
    if (buf.len == 0) return 0;
    while (session.pending().len == 0) {
        const want = try session.wanted();
        if (want == 0) {
            try session.openPacket();
            continue;
        }
        const n = readSocket(socket, session.recvSlot(want)) catch |err| {
            // A timeout or a signal leaves the session intact; anything else
            // ends it.
            if (err != error.SocketTimedOut and err != error.Interrupted) session.failed = true;
            return err;
        };
        session.recv_len += n;
    }
    const ready = session.pending();
    const n = @min(ready.len, buf.len);
    @memcpy(buf[0..n], ready[0..n]);
    session.consume(n);
    return n;
}

/// Send `data` as GSS packets of at most the session's `max_input` plaintext
/// bytes each.
fn gssWriteAll(session: *gss.Session, socket: posix.socket_t, data: []const u8) Stream.WriteError!void {
    if (session.failed) return error.GssWrapFailed;
    var rest = data;
    // bounded: one iteration per packet; each consumes at least one byte
    // (Session.create refuses a max_input of 0).
    while (rest.len > 0) {
        const n = @min(rest.len, session.max_input);
        const frame = try session.wrapInto(rest[0..n]);
        writeSocket(socket, frame) catch |err| {
            session.failed = true;
            return err;
        };
        rest = rest[n..];
    }
}

/// Read exactly `out.len` bytes by `deadline_ns`, polled, during the GSSAPI
/// negotiation: a server that accepts and never answers cannot hold the
/// connect past its budget.
fn readExactBy(socket: posix.socket_t, out: []u8, deadline_ns: i128, comptime what: []const u8) (IoError || error{GssTimedOut})!void {
    var got: usize = 0;
    while (got < out.len) {
        const left_ns = deadline_ns - compat.nanoTimestamp();
        if (left_ns <= 0) {
            tls.note("the server did not answer " ++ what ++ " within the connect budget", .{});
            return error.GssTimedOut;
        }
        // bounded: one descriptor.
        var fds = [1]std.c.pollfd{.{ .fd = socket, .events = std.c.POLL.IN, .revents = 0 }};
        // A wait on the wire, released like every other (blocking.zig).
        const polled = polled: {
            const section = blocking.begin();
            defer section.end();
            break :polled std.c.poll(&fds, 1, remainingMs(deadline_ns));
        };
        if (polled <= 0) continue; // EINTR, or the deadline test above ends the wait
        got += try readSocket(socket, out[got..]);
    }
}

/// Most bytes of an ErrorResponse the server sends inside the GSSAPI exchange
/// that are read for its message.
const MAX_EXCHANGE_ERROR_LEN: usize = 8192;

/// The server sent an ErrorResponse where a token was expected (`head` is its
/// type byte and the first three bytes of its length): read it, bounded, and
/// fail naming what it said.
fn serverErrorInExchange(allocator: Allocator, socket: posix.socket_t, head: [4]u8, deadline_ns: i128) (IoError || error{ GssHandshakeFailed, GssTimedOut, OutOfMemory }) {
    // bounded: the last byte of the message's length word.
    var last: [1]u8 = undefined;
    readExactBy(socket, &last, deadline_ns, "the GSSAPI exchange") catch |err| return err;
    const len: usize = std.mem.readInt(u32, &.{ head[1], head[2], head[3], last[0] }, .big);
    if (len < 4 or len - 4 > MAX_EXCHANGE_ERROR_LEN) {
        tls.note("the server sent an error of {d} bytes inside the GSSAPI exchange, outside the {d} read", .{ len, MAX_EXCHANGE_ERROR_LEN });
        return error.GssHandshakeFailed;
    }
    const body = allocator.alloc(u8, len - 4) catch return error.OutOfMemory;
    defer allocator.free(body);
    readExactBy(socket, body, deadline_ns, "the GSSAPI exchange") catch |err| return err;
    tls.note("the server refused the GSSAPI exchange: {s}", .{gss.errorMessage(body)});
    return error.GssHandshakeFailed;
}

/// Read exactly one byte by `deadline_ns` (the SSLRequest answer): polled, so
/// a server that accepts and never answers cannot hold the connect past it.
fn readOneBy(socket: posix.socket_t, out: *[1]u8, deadline_ns: i128) !void {
    while (true) {
        const left_ns = deadline_ns - compat.nanoTimestamp();
        if (left_ns <= 0) {
            tls.note("the server did not answer the SSLRequest within the connect budget", .{});
            return error.TlsHandshakeTimedOut;
        }
        // bounded: one descriptor.
        var fds = [1]std.c.pollfd{.{ .fd = socket, .events = std.c.POLL.IN, .revents = 0 }};
        // A wait on the wire, released like every other (blocking.zig).
        const polled = polled: {
            const section = blocking.begin();
            defer section.end();
            break :polled std.c.poll(&fds, 1, remainingMs(deadline_ns));
        };
        if (polled < 0) continue; // EINTR
        if (polled == 0) continue; // the deadline test above ends the wait
        const n = try readSocket(socket, out);
        if (n == 1) return;
    }
}

// ── TCP/Unix connect without an Io: std.Io.net (since 0.16) needs an Io ──
const libc_socket = std.c.socket;
const libc_connect = std.c.connect;

// The calling thread's errno: std.c._errno is the platform's TLS errno
// function (glibc __errno_location, Darwin __error).
inline fn currentErrno() c_int {
    return std.c._errno().*;
}

// ── Specific connect errors (don't collapse different failure modes
//    into a single ConnectionRefused — that hides root causes) ──
//
// Errors are mapped from POSIX errno via mapConnectErrno below. The
// db.zig wrapper turns the variant name into a Python error message so
// users see (e.g.) "DnsResolveFailed" or "SocketCreateFailed" instead
// of a generic "ConnectionRefused" that sends them chasing the wrong
// hypothesis (as happened in CI — auth failures and FD exhaustion both
// surfaced as ConnectionRefused in the original code).
pub const ConnectError = error{
    HostTooLong,
    PortFormatFailed,
    DnsResolveFailed,
    DnsResolveTimedOut, // the name did not resolve within the connect budget
    SocketCreateFailed, // EMFILE / ENOMEM / EAFNOSUPPORT
    ConnectionRefused, // ECONNREFUSED specifically
    ConnectionTimedOut, // ETIMEDOUT or our connect_timeout_ms expired
    NetworkUnreachable, // ENETUNREACH
    HostUnreachable, // EHOSTUNREACH
    AddressInUse, // EADDRINUSE
    AddressNotAvailable, // EADDRNOTAVAIL — ephemeral port exhaustion (TIME_WAIT churn)
    PermissionDenied, // EACCES / EPERM
    PathTooLong, // Unix socket sun_path overflow
    UnixSocketNotFound, // ENOENT
    UnixSocketBadType, // ENOTSOCK
    SocketOptionFailed, // a keepalive setsockopt on a fresh TCP socket failed (errno logged)
    UnknownConnectError, // catch-all (the actual errno is logged)
    HostaddrUnparseable, // a hostaddr getaddrinfo's AI_NUMERICHOST does not take
};

// errno values — POSIX values are stable across Linux/macOS for these.
const E = struct {
    const PERM = 1; // EPERM
    const NOENT = 2; // ENOENT
    const ACCES = 13; // EACCES
    const EXIST = 17; // EEXIST
    const NOTSOCK = 38; // ENOTSOCK (Linux); macOS uses 38 too
    const ADDRINUSE_LINUX = 98;
    const ADDRINUSE_MACOS = 48;
    const ADDRNOTAVAIL_LINUX = 99;
    const ADDRNOTAVAIL_MACOS = 49;
    const NETUNREACH_LINUX = 101;
    const NETUNREACH_MACOS = 51;
    const CONNREFUSED_LINUX = 111;
    const CONNREFUSED_MACOS = 61;
    const HOSTUNREACH_LINUX = 113;
    const HOSTUNREACH_MACOS = 65;
    const TIMEDOUT_LINUX = 110;
    const TIMEDOUT_MACOS = 60;
    const MFILE = 24; // EMFILE
    const NFILE = 23; // ENFILE
    const NOMEM = 12; // ENOMEM
    const AFNOSUPPORT_LINUX = 97;
    const AFNOSUPPORT_MACOS = 47;
    const INTR = 4; // EINTR
    const AGAIN_LINUX = 11; // EAGAIN == EWOULDBLOCK
    const AGAIN_MACOS = 35;
    const PIPE = 32; // EPIPE
    const CONNRESET_LINUX = 104;
    const CONNRESET_MACOS = 54;
    const NOTCONN_LINUX = 107;
    const NOTCONN_MACOS = 57;
    const BADF = 9; // EBADF
    const INVAL = 22; // EINVAL — the same number on Linux and macOS
};

// ── Specific read/write errors on an already-connected socket ──
//
// Same discipline as ConnectError above: collapsing every failure into one
// variant hides the root cause and, worse, makes the failure unclassifiable
// upstream. The pool's handshake retry can only ride out a reset it is able
// to recognise, and the notification demux loop can only tell a benign
// SO_RCVTIMEO wakeup from a dead connection if the two arrive as different
// errors.
pub const IoError = error{
    ConnectionResetByPeer, // ECONNRESET — peer aborted the connection (RST)
    BrokenPipe, // EPIPE — wrote to a socket the peer already closed
    SocketTimedOut, // EAGAIN/EWOULDBLOCK under SO_RCVTIMEO/SO_SNDTIMEO
    Interrupted, // EINTR — signal arrived before any byte moved
    ConnectionTimedOut, // ETIMEDOUT — keepalive/retransmit gave up
    NotConnected, // ENOTCONN — socket is not (or no longer) connected
    SocketClosed, // EBADF — the descriptor was closed out from under the read
    EndOfStream, // clean close: read() returned 0
    ReadFailed, // unmapped read errno (the raw number is logged)
    WriteFailed, // unmapped write errno (the raw number is logged)
};

// Map a read/write errno the way mapConnectErrno maps a connect errno.
// `unmapped` is the direction-specific catch-all so an unrecognised errno
// still tells the caller whether it happened on a read or on a write.
fn mapIoErrno(errno: c_int, comptime unmapped: IoError) IoError {
    return switch (errno) {
        E.CONNRESET_LINUX, E.CONNRESET_MACOS => error.ConnectionResetByPeer,
        E.PIPE => error.BrokenPipe,
        E.AGAIN_LINUX, E.AGAIN_MACOS => error.SocketTimedOut,
        E.INTR => error.Interrupted,
        E.TIMEDOUT_LINUX, E.TIMEDOUT_MACOS => error.ConnectionTimedOut,
        E.NOTCONN_LINUX, E.NOTCONN_MACOS => error.NotConnected,
        // EBADF is the ordinary shape of shutdown: a listener or pool closes
        // the socket while a reader is parked on it. It is a normal wakeup,
        // not a diagnosable fault, so it gets a name rather than a warning.
        E.BADF => error.SocketClosed,
        else => {
            // Self-reporting, as in mapConnectErrno: an unmapped errno must
            // never vanish into an opaque failure. Surface the raw number so
            // the next occurrence is diagnosable and can be given its own case.
            std.debug.print(
                "[HYPER] socket io: unmapped errno={d} → {s}\n",
                .{ errno, @errorName(unmapped) },
            );
            return unmapped;
        },
    };
}

fn mapConnectErrno(errno: c_int) ConnectError {
    return switch (errno) {
        E.CONNREFUSED_LINUX, E.CONNREFUSED_MACOS => error.ConnectionRefused,
        E.TIMEDOUT_LINUX, E.TIMEDOUT_MACOS => error.ConnectionTimedOut,
        E.NETUNREACH_LINUX, E.NETUNREACH_MACOS => error.NetworkUnreachable,
        E.HOSTUNREACH_LINUX, E.HOSTUNREACH_MACOS => error.HostUnreachable,
        E.ADDRINUSE_LINUX, E.ADDRINUSE_MACOS => error.AddressInUse,
        E.ADDRNOTAVAIL_LINUX, E.ADDRNOTAVAIL_MACOS => error.AddressNotAvailable,
        E.ACCES, E.PERM => error.PermissionDenied,
        E.NOENT => error.UnixSocketNotFound,
        E.NOTSOCK => error.UnixSocketBadType,
        E.MFILE, E.NFILE, E.NOMEM, E.AFNOSUPPORT_LINUX, E.AFNOSUPPORT_MACOS => error.SocketCreateFailed,
        else => {
            // Self-reporting: an unmapped errno must never vanish into an
            // opaque "UnknownConnectError". Surface the raw number so the
            // next occurrence is diagnosable (and can be given its own case).
            std.debug.print("[HYPER] connect: unmapped errno={d} → UnknownConnectError\n", .{errno});
            return error.UnknownConnectError;
        },
    };
}

// ── A socket option set on an already-connected socket ──
//
// Setting an option is ordinarily a configuration act, and a refusal is a
// configuration error that no retry can fix. On a CONNECTED socket there is a
// second meaning: the connection is gone. macOS refuses every setsockopt on a
// socket whose peer reset it — the kernel's sosetopt returns EINVAL once the
// socket can neither send nor receive (both halves shut, which is what an RST
// leaves) — and a platform may report the reset itself (ECONNRESET), a
// half-torn connection (EPIPE) or its absence (ENOTCONN). Those are the same
// event the next read would report as ConnectionResetByPeer, so they get that
// name and the handshake retry rides them out like any other reset.
//
// EINVAL is ambiguous: it is also how a kernel refuses a malformed value. The
// errno alone cannot tell the two apart, so an EINVAL is settled by asking the
// socket whether it still has a peer (getpeername). A socket that still has
// one refused the option itself, and that stays SetSockOpt — permanent, named,
// with the raw errno logged.
pub const SockOptError = error{
    ConnectionResetByPeer, // the connection is gone; the option was never the problem
    SocketClosed, // EBADF — the descriptor was closed out from under the caller
    SetSockOpt, // the kernel refused the option on a live socket (errno logged)
};

/// Map a setsockopt errno on a connected socket. `peer_gone` is whether the
/// socket had lost its peer when the call failed; it only decides EINVAL.
pub fn mapSockOptErrno(errno: c_int, peer_gone: bool) SockOptError {
    return switch (errno) {
        E.CONNRESET_LINUX, E.CONNRESET_MACOS, E.PIPE, E.NOTCONN_LINUX, E.NOTCONN_MACOS => error.ConnectionResetByPeer,
        E.BADF => error.SocketClosed,
        E.INVAL => if (peer_gone) error.ConnectionResetByPeer else error.SetSockOpt,
        else => error.SetSockOpt,
    };
}

/// Has this connected socket lost its peer? getpeername answers from the
/// socket's connection state: ENOTCONN once a reset has disconnected it,
/// EINVAL on macOS once both halves are shut, ECONNRESET where a platform
/// reports the reset itself. A socket that still names its peer is connected.
fn peerIsGone(fd: posix.socket_t) bool {
    var addr: std.c.sockaddr.storage = undefined;
    var len: std.c.socklen_t = @sizeOf(std.c.sockaddr.storage);
    if (std.c.getpeername(fd, @ptrCast(&addr), &len) == 0) return false;
    return switch (currentErrno()) {
        E.NOTCONN_LINUX, E.NOTCONN_MACOS, E.INVAL, E.CONNRESET_LINUX, E.CONNRESET_MACOS => true,
        else => false,
    };
}

/// Set SO_RCVTIMEO on a connected socket via libc directly, NOT
/// std.posix.setsockopt. That wrapper asserts `unreachable` on
/// EBADF/ENOTSOCK/EINVAL — exactly the errnos a peer-closed connection socket
/// returns (a reset handshake, or a cancelled or torn-down pinned transaction,
/// leaves such a socket), and the caller's `try` cannot catch a panic raised
/// INSIDE the wrapper: it aborts the worker thread instead. A failure is
/// classified by mapSockOptErrno so a dead connection reads as a reset.
pub fn setRcvTimeout(socket: posix.socket_t, tv: []const u8) SockOptError!void {
    const rc = std.c.setsockopt(
        socket,
        @as(c_int, posix.SOL.SOCKET),
        @as(c_int, posix.SO.RCVTIMEO),
        tv.ptr,
        // bounded: tv is always &std.mem.toBytes(a timeval) — a fixed 16 bytes.
        @intCast(tv.len),
    );
    if (rc == 0) return;
    // Read errno before peerIsGone's own call can overwrite it.
    const errno = currentErrno();
    const err = mapSockOptErrno(errno, errno == E.INVAL and peerIsGone(socket));
    if (err == error.SetSockOpt) {
        std.debug.print("[HYPER] socket: setsockopt SO_RCVTIMEO refused on a connected socket errno={d}\n", .{errno});
    }
    return err;
}

// addrinfo field order is NOT portable: glibc/Linux orders ai_addr BEFORE
// ai_canonname; macOS/BSD orders ai_canonname BEFORE ai_addr. Getting this
// wrong means connect() reads a junk pointer and returns EFAULT — which is
// exactly the bug CI surfaced (every test failed with errno=14 on Linux
// with the macOS-shaped struct in place).
const addrinfo = if (@import("builtin").target.os.tag == .linux) extern struct {
    flags: c_int = 0,
    family: c_int = 0,
    socktype: c_int = 0,
    protocol: c_int = 0,
    addrlen: std.c.socklen_t = 0,
    addr: ?*std.c.sockaddr = null,
    canonname: ?[*:0]u8 = null,
    next: ?*addrinfo = null,
} else extern struct {
    flags: c_int = 0,
    family: c_int = 0,
    socktype: c_int = 0,
    protocol: c_int = 0,
    addrlen: std.c.socklen_t = 0,
    canonname: ?[*:0]u8 = null,
    addr: ?*std.c.sockaddr = null,
    next: ?*addrinfo = null,
};
extern "c" fn getaddrinfo(node: [*:0]const u8, service: [*:0]const u8, hints: ?*const addrinfo, res: *?*addrinfo) c_int;
extern "c" fn freeaddrinfo(res: *addrinfo) void;

extern "c" fn fcntl(fd: c_int, cmd: c_int, ...) c_int;
extern "c" fn getsockopt(fd: c_int, level: c_int, optname: c_int, optval: *anyopaque, optlen: *std.c.socklen_t) c_int;

/// getaddrinfo's AI_NUMERICHOST: parse the host as an address literal and
/// never consult a resolver. The same value on Linux and macOS.
const AI_NUMERICHOST: c_int = 0x0004;

/// Milliseconds left until `deadline_ns`, at least 1 — in poll and in this
/// driver a zero timeout means "do not wait at all" or "block forever", and an
/// exhausted deadline wants neither; the caller checks the deadline itself.
fn remainingMs(deadline_ns: i128) i32 {
    const left_ns = deadline_ns - compat.nanoTimestamp();
    if (left_ns <= 0) return 1;
    // bounded: the deadline is at most a u32 of milliseconds past the moment
    // it was set, so what is left fits an i32 of milliseconds.
    return @intCast(@max(@divTrunc(left_ns, std.time.ns_per_ms), 1));
}

/// Is `host` the name `localhost`? RFC 6761 §6.3 reserves it for the loopback
/// and asks that it be answered without a resolver query.
fn isLocalhost(host: []const u8) bool {
    return std.ascii.eqlIgnoreCase(host, "localhost") or std.ascii.eqlIgnoreCase(host, "localhost.");
}

/// The addresses of an address LITERAL — IPv4 dotted or IPv6, bracketed or
/// not — or null when `host` is not one. AI_NUMERICHOST parses the text and
/// consults no resolver, so this never waits.
fn numericAddresses(host: []const u8, port_z: [*:0]const u8) ?*addrinfo {
    const bare = if (host.len >= 2 and host[0] == '[' and host[host.len - 1] == ']') host[1 .. host.len - 1] else host;
    // bounded: the caller refused any host at or past 256 bytes, and a bracketed
    // literal only shrinks; the NUL after it fits.
    var buf: [256]u8 = undefined;
    if (bare.len >= buf.len) return null;
    @memcpy(buf[0..bare.len], bare);
    buf[bare.len] = 0;
    var hints: addrinfo = .{};
    hints.flags = AI_NUMERICHOST;
    hints.family = std.c.AF.UNSPEC;
    hints.socktype = std.c.SOCK.STREAM;
    var result: ?*addrinfo = null;
    if (getaddrinfo(@ptrCast(&buf), port_z, &hints, &result) != 0) return null;
    return result;
}

/// Test seam: while nonzero, the resolver thread answers nothing for this many
/// milliseconds and then fails, standing in for a name service that does not
/// answer. Set by `_test_resolver_stall`; zero in every real process.
pub var resolver_stall_ms: std.atomic.Value(u32) = .init(0);

/// Hostname lookups started on the connect path since the process began —
/// what lets a test prove an address literal or `localhost` never reached the
/// resolver by the count, not by how quickly its connect happened to finish.
pub var resolver_lookups: std.atomic.Value(u64) = .init(0);

/// One hostname lookup, shared by the connecting thread and the resolver
/// thread that runs getaddrinfo for it. Two references: whichever side lets go
/// last frees it, and frees an answer the connecting thread did not take —
/// because the connecting thread gives up at its deadline and the lookup may
/// finish (or never finish) long after.
const Resolution = struct {
    mutex: compat.Mutex = .{},
    cond: compat.Condition = .{},
    refs: u8 = 2,
    done: bool = false,
    rc: c_int = 0,
    result: ?*addrinfo = null,
    // bounded: the caller refused any host at or past this length; host and
    // port are copied in with their NULs.
    host: [256]u8 = undefined,
    // bounded: a u16 in decimal and its NUL.
    port: [8]u8 = undefined,

    /// Drop one reference; the last frees the lookup and any answer in it.
    /// Called with the mutex HELD, which it releases.
    fn releaseLocked(self: *Resolution) void {
        self.refs -= 1;
        const last = self.refs == 0;
        self.mutex.unlock();
        if (!last) return;
        if (self.result) |res| freeaddrinfo(res);
        std.heap.c_allocator.destroy(self);
    }
};

fn resolverMain(r: *Resolution) void {
    var result: ?*addrinfo = null;
    var rc: c_int = -1;
    const stall = resolver_stall_ms.load(.acquire);
    if (stall > 0) {
        compat.sleep(@as(u64, stall) * std.time.ns_per_ms);
    } else {
        var hints: addrinfo = .{};
        hints.family = std.c.AF.INET;
        hints.socktype = std.c.SOCK.STREAM;
        rc = getaddrinfo(@ptrCast(&r.host), @ptrCast(&r.port), &hints, &result);
    }
    r.mutex.lock();
    r.rc = rc;
    r.result = if (rc == 0) result else null;
    r.done = true;
    r.cond.signal();
    r.releaseLocked();
}

/// Resolve a hostname by the time `deadline_ns` arrives, or fail naming why.
///
/// getaddrinfo takes no timeout, and on macOS a name goes to the mDNS
/// responder, which can hold a caller for as long as it likes: this was the one
/// wait on the connect path the connect budget did not bound. The lookup runs
/// on a thread of its own; this thread waits for it until the deadline and,
/// past it, fails with DnsResolveTimedOut — the connect's accounting then
/// reports the budget it used — and leaves the lookup to finish and free
/// itself.
fn resolveWithin(host_z: []const u8, port_z: []const u8, deadline_ns: i128) ConnectError!*addrinfo {
    _ = resolver_lookups.fetchAdd(1, .monotonic);
    const r = std.heap.c_allocator.create(Resolution) catch return error.SocketCreateFailed;
    r.* = .{};
    // bounded: tcpConnectBy refused any host at or past 256 bytes, so
    // the host and its NUL are at most the 256 bytes of r.host.
    @memcpy(r.host[0..host_z.len], host_z);
    // bounded: a u16 in decimal and its NUL are at most six of r.port's eight
    // bytes.
    @memcpy(r.port[0..port_z.len], port_z);
    const thread = std.Thread.spawn(.{ .stack_size = 256 * 1024 }, resolverMain, .{r}) catch {
        std.heap.c_allocator.destroy(r);
        return error.SocketCreateFailed;
    };
    thread.detach();

    r.mutex.lock();
    while (!r.done) {
        const left_ns = deadline_ns - compat.nanoTimestamp();
        if (left_ns <= 0) break;
        // bounded: the deadline is at most a u32 of milliseconds away, so what
        // is left is a non-negative u64 of nanoseconds.
        r.cond.timedWait(&r.mutex, @intCast(left_ns)) catch {};
    }
    const done = r.done;
    const rc = r.rc;
    const taken = if (done) r.result else null;
    if (done) r.result = null;
    r.releaseLocked();

    if (!done) return error.DnsResolveTimedOut;
    if (rc != 0) return error.DnsResolveFailed;
    return taken orelse error.DnsResolveFailed;
}

/// The two errnos worth reporting after every address has been tried.
const ConnectErrnos = struct {
    socket: c_int = 0,
    connect: c_int = 0,

    /// socket() failure (env-level) wins over connect() failure (server-level)
    /// because it's the more actionable diagnostic.
    fn failure(self: ConnectErrnos) ConnectError {
        if (self.socket != 0) return mapConnectErrno(self.socket);
        if (self.connect != 0) return mapConnectErrno(self.connect);
        return error.UnknownConnectError;
    }
};

/// Connect to `host`:`port` by `deadline_ns` — name resolution, every address
/// tried, and each connect's wait all inside that one deadline.
///
/// An address literal is parsed, never resolved. `localhost` is the loopback,
/// tried as 127.0.0.1 and then ::1, without a lookup: RFC 6761 reserves the
/// name for exactly that, and on macOS asking the resolver for it is a round
/// trip to the mDNS responder that has no deadline. Any other name is looked
/// up under the deadline (`resolveWithin`), IPv4 as before.
fn tcpConnectBy(_: Allocator, host: []const u8, port: u16, deadline_ns: i128) !posix.socket_t {

    // bounded: the line below refuses any host at or past this length rather than copying part
    // of it, so the @memcpy and the NUL that follows both fit.
    var host_buf: [256]u8 = undefined;
    if (host.len >= host_buf.len) return error.HostTooLong;
    @memcpy(host_buf[0..host.len], host);
    host_buf[host.len] = 0;

    // bounded: a port is a u16, so its decimal form is at most five characters plus the NUL
    // written after it.
    var port_buf: [8]u8 = undefined;
    // bounded: a u16 in decimal is at most five characters, inside this eight-byte buffer.
    const port_str = std.mem.print(&port_buf, "{d}", .{port}) catch return error.PortFormatFailed;
    port_buf[port_str.len] = 0;
    const port_z: [*:0]const u8 = @ptrCast(&port_buf);

    var errnos: ConnectErrnos = .{};
    if (isLocalhost(host)) {
        // bounded: the two loopback literals, written out here.
        const loopbacks = [_][]const u8{ "127.0.0.1", "::1" };
        for (loopbacks) |literal| {
            const list = numericAddresses(literal, port_z) orelse continue;
            defer freeaddrinfo(list);
            if (try connectFirst(list, deadline_ns, &errnos)) |fd| return fd;
        }
        return errnos.failure();
    }

    const list = numericAddresses(host, port_z) orelse
        try resolveWithin(host_buf[0 .. host.len + 1], port_buf[0 .. port_str.len + 1], deadline_ns);
    defer freeaddrinfo(list);
    if (try connectFirst(list, deadline_ns, &errnos)) |fd| return fd;
    return errnos.failure();
}

/// Connect to the socket address `storage` (`len` bytes of it: what
/// `getpeername` said a session's socket was connected to) by `deadline_ns`,
/// with the options every TCP socket of this driver gets. A cancel request goes
/// here: the same address as the session it cancels, not a name resolved again.
pub fn connectAddress(storage: *const std.c.sockaddr.storage, len: std.c.socklen_t, deadline_ns: i128) ConnectError!posix.socket_t {
    const sa: *const std.c.sockaddr = @ptrCast(storage);
    var ai: addrinfo = .{};
    ai.family = sa.family;
    ai.socktype = std.c.SOCK.STREAM;
    ai.addrlen = len;
    ai.addr = @constCast(sa);
    const section = blocking.begin();
    defer section.end();
    var errnos: ConnectErrnos = .{};
    if (try connectFirst(&ai, deadline_ns, &errnos)) |fd| return fd;
    return errnos.failure();
}

/// `connectUnix`, for a cancel request to a session's Unix-domain socket.
pub fn connectUnixDir(dir: []const u8, port: u16, deadline_ns: i128) ConnectError!posix.socket_t {
    const section = blocking.begin();
    defer section.end();
    return connectUnix(dir, port, deadline_ns);
}

/// Connect to the numeric address `addr` (a `hostaddr`) by `deadline_ns`:
/// parsed with AI_NUMERICHOST, never resolved. Text that does not parse is
/// `HostaddrUnparseable` (libpq: "could not parse network address").
fn tcpConnectNumeric(addr: []const u8, port: u16, deadline_ns: i128) !posix.socket_t {
    // bounded: a u16 in decimal is at most five characters plus the NUL.
    var port_buf: [8]u8 = undefined;
    // bounded: a u16 in decimal is at most five characters, inside this buffer.
    const port_str = std.mem.print(&port_buf, "{d}", .{port}) catch return error.PortFormatFailed;
    port_buf[port_str.len] = 0;
    const list = numericAddresses(addr, @ptrCast(&port_buf)) orelse return error.HostaddrUnparseable;
    defer freeaddrinfo(list);
    var errnos: ConnectErrnos = .{};
    if (try connectFirst(list, deadline_ns, &errnos)) |fd| return fd;
    return errnos.failure();
}

// ── TCP keepalive on every database socket ──
//
// A database connection whose peer vanished without a FIN or RST — a network
// partition, a crashed database host, a NAT or firewall that dropped the flow —
// is half-open: nothing arrives, so a blocking read on it waits forever. Query
// reads run with no receive timeout (a legitimately long query has none), and
// every worker thread pins its connection, so each thread that had a query in
// flight when the peer went away was lost for the life of the process.
// Keepalive probes are answered by the peer's KERNEL, even while the server is
// busy on a long statement, so they tell a dead peer from a slow one without
// bounding any query: after `idle_s` of silence the kernel probes every
// `interval_s`, and after `count` unanswered probes it fails the connection,
// which ends the parked read with ETIMEDOUT (mapped to ConnectionTimedOut by
// mapIoErrno). The user timeout bounds how long SENT data may stay
// unacknowledged before the same failure — the case keepalive does not cover,
// because keepalive only probes a connection with nothing in flight.
//
// Applied to every TCP socket this driver opens (pool connections and their
// replacements, LISTEN connections, the connections COPY runs on), in
// `connectFirst`, the one place a TCP socket is created. A Unix-domain socket
// has no network between its ends to partition and takes none of these options.
//
// Process-wide: it is a policy of the process's transport, set from the
// settings (`hyperdjango.dbsocket.publish_db_socket_settings`) before a pool or
// listener opens, and read at every connect. The initial values are the
// settings' shipped defaults, so a connect made before any publish (a Zig unit
// test, a script below the Python layer) still gets keepalive.

/// The platform's option numbers.
///
/// Linux (<sys/socket.h>, <netinet/tcp.h>): SOL_SOCKET=1, SO_KEEPALIVE=9,
/// IPPROTO_TCP=6, TCP_KEEPIDLE=4, TCP_KEEPINTVL=5, TCP_KEEPCNT=6,
/// TCP_USER_TIMEOUT=18 (milliseconds).
///
/// macOS / Darwin: SOL_SOCKET=0xffff, SO_KEEPALIVE=0x0008, IPPROTO_TCP=6,
/// TCP_KEEPALIVE=0x10 (Darwin's name for the idle time), TCP_KEEPINTVL=0x101,
/// TCP_KEEPCNT=0x102, and TCP_RXT_CONNDROPTIME=0x80 — Darwin has no
/// TCP_USER_TIMEOUT; this is its bound on retransmission before the connection
/// is dropped, in SECONDS.
pub const KeepaliveOpts = if (@import("builtin").target.os.tag == .linux) struct {
    pub const SOL_SOCKET: c_int = 1;
    pub const SO_KEEPALIVE: c_int = 9;
    pub const IPPROTO_TCP: c_int = 6;
    pub const IDLE: c_int = 4; // TCP_KEEPIDLE
    pub const INTERVAL: c_int = 5; // TCP_KEEPINTVL
    pub const COUNT: c_int = 6; // TCP_KEEPCNT
    pub const USER_TIMEOUT: c_int = 18; // TCP_USER_TIMEOUT
    pub const user_timeout_in_seconds = false;
} else struct {
    pub const SOL_SOCKET: c_int = 0xffff;
    pub const SO_KEEPALIVE: c_int = 0x0008;
    pub const IPPROTO_TCP: c_int = 6;
    pub const IDLE: c_int = 0x10; // TCP_KEEPALIVE
    pub const INTERVAL: c_int = 0x101; // TCP_KEEPINTVL
    pub const COUNT: c_int = 0x102; // TCP_KEEPCNT
    pub const USER_TIMEOUT: c_int = 0x80; // TCP_RXT_CONNDROPTIME
    pub const user_timeout_in_seconds = true;
};

/// Ranges every platform this driver builds for accepts: Linux caps the idle
/// and interval at 32767 s (MAX_TCP_KEEPIDLE / MAX_TCP_KEEPINTVL) and the count
/// at 127 (MAX_TCP_KEEPCNT). The user timeout is an int of milliseconds.
pub const KEEPALIVE_MAX_SECONDS: u32 = 32767;
pub const KEEPALIVE_MAX_COUNT: u32 = 127;
pub const USER_TIMEOUT_MAX_MS: u32 = std.math.maxInt(i32);

pub const TcpKeepalive = struct {
    enabled: bool = true,
    idle_s: u32 = 10,
    interval_s: u32 = 5,
    count: u32 = 3,
    /// 0 leaves the kernel's own bound on unacknowledged data.
    user_timeout_ms: u32 = 30_000,

    /// Why these values cannot be applied, or null when they can.
    pub fn invalid(self: TcpKeepalive) ?[]const u8 {
        if (self.idle_s < 1 or self.idle_s > KEEPALIVE_MAX_SECONDS) return "idle must be 1..32767 seconds";
        if (self.interval_s < 1 or self.interval_s > KEEPALIVE_MAX_SECONDS) return "interval must be 1..32767 seconds";
        if (self.count < 1 or self.count > KEEPALIVE_MAX_COUNT) return "count must be 1..127 probes";
        if (self.user_timeout_ms > USER_TIMEOUT_MAX_MS) return "user timeout must be 0..2147483647 ms";
        return null;
    }
};

const keepalive_defaults: TcpKeepalive = .{};
var keepalive_enabled: std.atomic.Value(bool) = .init(keepalive_defaults.enabled);
var keepalive_idle_s: std.atomic.Value(u32) = .init(keepalive_defaults.idle_s);
var keepalive_interval_s: std.atomic.Value(u32) = .init(keepalive_defaults.interval_s);
var keepalive_count: std.atomic.Value(u32) = .init(keepalive_defaults.count);
var keepalive_user_timeout_ms: std.atomic.Value(u32) = .init(keepalive_defaults.user_timeout_ms);

/// Set the keepalive every later TCP connect applies. The caller has checked
/// it with `TcpKeepalive.invalid`. Connections already open keep what they had.
pub fn setKeepalive(k: TcpKeepalive) void {
    keepalive_idle_s.store(k.idle_s, .monotonic);
    keepalive_interval_s.store(k.interval_s, .monotonic);
    keepalive_count.store(k.count, .monotonic);
    keepalive_user_timeout_ms.store(k.user_timeout_ms, .monotonic);
    keepalive_enabled.store(k.enabled, .release);
}

/// The keepalive the next TCP connect applies.
pub fn currentKeepalive() TcpKeepalive {
    const enabled = keepalive_enabled.load(.acquire);
    return .{
        .enabled = enabled,
        .idle_s = keepalive_idle_s.load(.monotonic),
        .interval_s = keepalive_interval_s.load(.monotonic),
        .count = keepalive_count.load(.monotonic),
        .user_timeout_ms = keepalive_user_timeout_ms.load(.monotonic),
    };
}

fn setIntOpt(fd: c_int, level: c_int, name: c_int, value: c_int, comptime what: []const u8) ConnectError!void {
    const v: c_int = value;
    // checked: option numbers are the small non-negative constants in KeepaliveOpts.
    if (std.c.setsockopt(fd, level, @intCast(name), std.mem.asBytes(&v), @sizeOf(c_int)) != 0) {
        std.debug.print("[HYPER] connect: setsockopt {s}={d} failed errno={d}\n", .{ what, value, currentErrno() });
        return error.SocketOptionFailed;
    }
}

/// Apply the current keepalive to a freshly created TCP socket.
fn applyKeepalive(fd: c_int) ConnectError!void {
    const k = currentKeepalive();
    const O = KeepaliveOpts;
    try setIntOpt(fd, O.SOL_SOCKET, O.SO_KEEPALIVE, @intFromBool(k.enabled), "SO_KEEPALIVE");
    if (!k.enabled) return;
    // checked: every value below passed TcpKeepalive.invalid before
    // setKeepalive stored it (at most 32767, 127, and maxInt(i32)), so each
    // fits a c_int.
    try setIntOpt(fd, O.IPPROTO_TCP, O.IDLE, @intCast(k.idle_s), "keepalive idle");
    try setIntOpt(fd, O.IPPROTO_TCP, O.INTERVAL, @intCast(k.interval_s), "keepalive interval");
    try setIntOpt(fd, O.IPPROTO_TCP, O.COUNT, @intCast(k.count), "keepalive count");
    if (k.user_timeout_ms > 0) {
        const value: u32 = if (O.user_timeout_in_seconds) (k.user_timeout_ms + 999) / 1000 else k.user_timeout_ms;
        // checked: value is at most maxInt(i32) milliseconds, or that in seconds.
        try setIntOpt(fd, O.IPPROTO_TCP, O.USER_TIMEOUT, @intCast(value), "user timeout");
    }
}

/// TCP_NODELAY: the same option number on Linux and macOS.
const TCP_NODELAY: c_int = 1;

/// Turn Nagle off on a freshly created TCP socket, as libpq does on every
/// connection. Every query is a request the driver sends and then waits on;
/// with Nagle on, a send that follows the previous reply interacts with the
/// peer's delayed ACK, and a prepared `SELECT $1::int` over loopback took
/// 36.9 us a round trip against 26.3 us with the option set (a raw-protocol
/// probe on the same host, one write per query either way) — about ten
/// microseconds on every query the platform makes.
fn applyNoDelay(fd: c_int) ConnectError!void {
    try setIntOpt(fd, KeepaliveOpts.IPPROTO_TCP, TCP_NODELAY, 1, "TCP_NODELAY");
}

/// Try each address in `list` until one connects, by `deadline_ns`. Null when
/// none did, with the errnos worth reporting in `errnos`; ConnectionTimedOut
/// when an address took the rest of the deadline.
fn connectFirst(list: *addrinfo, deadline_ns: i128, errnos: *ConnectErrnos) ConnectError!?posix.socket_t {
    var it: ?*addrinfo = list;
    while (it) |ai| {
        // checked: family, socket type and protocol are the small non-negative
        // AF_* / SOCK_* / IPPROTO_* constants getaddrinfo fills in, which fit
        // the c_uint socket() takes.
        const sockfd = libc_socket(@intCast(ai.family), @intCast(ai.socktype), @intCast(ai.protocol));
        if (sockfd < 0) {
            errnos.socket = currentErrno();
            it = ai.next;
            continue;
        }
        // Before connect, so the socket never exists without it. A failure here
        // is the host refusing an option every supported kernel takes; the next
        // address would meet the same refusal.
        applyKeepalive(sockfd) catch |err| {
            _ = std.posix.system.close(sockfd);
            return err;
        };
        applyNoDelay(sockfd) catch |err| {
            _ = std.posix.system.close(sockfd);
            return err;
        };

        // Set non-blocking for connect with timeout. O_NONBLOCK is NOT
        // portable: macOS/BSD uses 0o0004 (= 0x004); Linux uses 0o4000
        // (= 0x800). Hardcoding 0x004 silently leaves the Linux socket
        // BLOCKING, so the subsequent connect() to an unreachable host
        // sits in the kernel for ~127s of SYN backoff before returning
        // ETIMEDOUT — the exact 134s symptom in the connection_timeout
        // test, with poll() never running. Trace evidence:
        //   [HYPER trace] tcpConnect iter=1 connect() immediate errno=110
        //   [HYPER trace] tcpConnect loop done: iters=1 total_elapsed=136322ms requested_timeout=1000ms
        const O_NONBLOCK: c_int = if (@import("builtin").target.os.tag == .linux) 0o4000 else 0o0004;
        const flags = fcntl(sockfd, 3, @as(c_int, 0)); // F_GETFL = 3
        _ = fcntl(sockfd, 4, flags | O_NONBLOCK); // F_SETFL = 4

        const rc = libc_connect(sockfd, ai.addr.?, ai.addrlen);
        if (rc == 0) {
            // Connected immediately — restore blocking mode
            _ = fcntl(sockfd, 4, flags); // F_SETFL = 4
            return sockfd;
        }

        // Check if EINPROGRESS (note: macOS = 36, Linux = 115)
        const err = currentErrno();
        const EINPROGRESS_LINUX: c_int = 115;
        const EINPROGRESS_MACOS: c_int = 36;
        if (err != EINPROGRESS_LINUX and err != EINPROGRESS_MACOS) {
            errnos.connect = err;
            _ = std.posix.system.close(sockfd);
            it = ai.next;
            continue;
        }

        // Poll for writability with timeout
        // bounded: one descriptor, the socket this function just opened.
        var pollfds = [1]std.posix.pollfd{.{
            .fd = sockfd,
            .events = std.posix.POLL.OUT,
            .revents = 0,
        }};

        // posix-safe: poll's only `unreachable` errnos are EFAULT/EINVAL; the
        // pollfds are a stack array (no EFAULT) and nfds=1 (no EINVAL). A dead
        // peer surfaces as POLLHUP/POLLERR/POLLNVAL in revents, never an errno.
        // The wait is what is LEFT of the attempt's deadline: name resolution
        // and earlier addresses have spent part of it, and each address used
        // to be given the whole timeout again.
        const poll_result = std.posix.poll(&pollfds, remainingMs(deadline_ns)) catch {
            _ = std.posix.system.close(sockfd);
            return error.ConnectionTimedOut;
        };

        if (poll_result == 0) {
            // Timeout
            _ = std.posix.system.close(sockfd);
            return error.ConnectionTimedOut;
        }

        // POLLHUP / POLLERR / POLLNVAL in revents = the connect() failed
        // asynchronously; the kernel signals this independently of SO_ERROR.
        // (Pre-existing bug: we only checked SO_ERROR, missed POLLHUP, and
        // returned a dead fd up to auth where setsockopt blew up with EINVAL.
        // Proven by tracing connect to a closed port: poll returned POLLHUP
        // 0x10, never POLLOUT 0x4, and getsockopt failed with rc=-1.)
        const HUP: i16 = 0x010;
        const ERR_REV: i16 = 0x008;
        const NVAL: i16 = 0x020;
        // SOL_SOCKET is platform-dependent: Linux=1, macOS/BSD=0xffff.
        // Hardcoding 1 makes getsockopt() fail with EINVAL on macOS, which
        // surfaced as UnknownConnectError on every connect after the
        // gso_rc check landed.
        const SOL_SOCKET_C: c_int = if (@import("builtin").target.os.tag == .linux) 1 else 0xffff;
        const SO_ERROR_C: c_int = 4;
        if (pollfds[0].revents & (HUP | ERR_REV | NVAL) != 0) {
            // Pull the actual errno via SO_ERROR so we can map it; if
            // getsockopt fails too, fall back to ConnectionRefused (the
            // most common cause of POLLHUP on a freshly-connecting socket).
            var hup_err: c_int = 0;
            var hup_len: std.c.socklen_t = @sizeOf(c_int);
            if (getsockopt(sockfd, SOL_SOCKET_C, SO_ERROR_C, &hup_err, &hup_len) == 0 and hup_err != 0) {
                errnos.connect = hup_err;
            } else {
                errnos.connect = E.CONNREFUSED_LINUX; // mapped to ConnectionRefused
            }
            _ = std.posix.system.close(sockfd);
            it = ai.next;
            continue;
        }

        // Check SO_ERROR. CRITICAL: check getsockopt's return code too —
        // pre-existing bug discarded it via `_ = getsockopt(...)`, so a
        // failed getsockopt left so_err=0 and the dead socket leaked through.
        var so_err: c_int = 0;
        var so_len: std.c.socklen_t = @sizeOf(c_int);
        const gso_rc = getsockopt(sockfd, SOL_SOCKET_C, SO_ERROR_C, &so_err, &so_len);
        if (gso_rc != 0) {
            // getsockopt itself failed — treat as a connect failure rather
            // than assuming connect succeeded.
            errnos.connect = currentErrno();
            _ = std.posix.system.close(sockfd);
            it = ai.next;
            continue;
        }
        if (so_err != 0) {
            errnos.connect = so_err;
            _ = std.posix.system.close(sockfd);
            it = ai.next;
            continue;
        }

        // Connected — restore blocking mode
        _ = fcntl(sockfd, 4, flags);
        return sockfd;
    }

    return null;
}

/// Most bytes of a Unix-domain socket path: `sun_path` is 104 bytes on macOS
/// and 108 on Linux, NUL included; the smaller bound holds on both.
pub const UNIX_PATH_MAX: usize = 103;

/// Connect to the PostgreSQL socket in directory `dir` — libpq's
/// `<dir>/.s.PGSQL.<port>` — by `deadline_ns`. Non-blocking, like the TCP
/// connect: a listen queue that is full makes Linux block a blocking AF_UNIX
/// connect with no bound at all.
///
/// TCP keepalive and the user timeout are TCP options and are not applied: a
/// Unix-domain socket has no network between its ends to lose.
fn connectUnix(dir: []const u8, port: u16, deadline_ns: i128) ConnectError!posix.socket_t {
    var addr = std.mem.zeroes(std.c.sockaddr.un);
    addr.family = std.c.AF.UNIX;
    // bounded: the path is written into the fixed sun_path through a print
    // that refuses rather than truncates; UNIX_PATH_MAX keeps the NUL inside
    // both platforms' sun_path.
    const trimmed = std.mem.trimEnd(u8, dir, "/");
    const path = std.mem.print(addr.path[0..UNIX_PATH_MAX], "{s}/.s.PGSQL.{d}", .{ trimmed, port }) catch return error.PathTooLong;
    addr.path[path.len] = 0;

    const sockfd = libc_socket(std.c.AF.UNIX, std.c.SOCK.STREAM, 0);
    if (sockfd < 0) return mapConnectErrno(currentErrno());
    errdefer _ = std.posix.system.close(sockfd);
    const O_NONBLOCK: c_int = if (@import("builtin").target.os.tag == .linux) 0o4000 else 0o0004;
    const flags = fcntl(sockfd, 3, @as(c_int, 0)); // F_GETFL
    _ = fcntl(sockfd, 4, flags | O_NONBLOCK); // F_SETFL

    if (libc_connect(sockfd, @ptrCast(&addr), @sizeOf(std.c.sockaddr.un)) == 0) {
        _ = fcntl(sockfd, 4, flags);
        return sockfd;
    }
    const err = currentErrno();
    const EINPROGRESS_LINUX: c_int = 115;
    const EINPROGRESS_MACOS: c_int = 36;
    if (err != EINPROGRESS_LINUX and err != EINPROGRESS_MACOS) return mapConnectErrno(err);
    // bounded: one descriptor, the socket this function just opened.
    var pollfds = [1]std.c.pollfd{.{ .fd = sockfd, .events = std.c.POLL.OUT, .revents = 0 }};
    if (std.c.poll(&pollfds, 1, remainingMs(deadline_ns)) <= 0) return error.ConnectionTimedOut;
    var so_err: c_int = 0;
    var so_len: std.c.socklen_t = @sizeOf(c_int);
    const SOL_SOCKET_C: c_int = if (@import("builtin").target.os.tag == .linux) 1 else 0xffff;
    if (getsockopt(sockfd, SOL_SOCKET_C, 4, &so_err, &so_len) != 0) return mapConnectErrno(currentErrno());
    if (so_err != 0) return mapConnectErrno(so_err);
    _ = fcntl(sockfd, 4, flags);
    return sockfd;
}

// Every socket read and write is a blocking section (blocking.zig): a thread
// parked on the wire — a row lock held by another session, a slow query, a
// dead peer before keepalive gives up — releases what it holds for the whole
// wait. Only the syscall is inside; the buffers read and written are this
// driver's own or bytes the caller keeps alive for the call.
fn readSocket(socket: posix.socket_t, buf: []u8) IoError!usize {
    // errno is read inside the section, before taking the thread back can
    // touch it.
    var errno: c_int = 0;
    const rc = rc: {
        const section = blocking.begin();
        defer section.end();
        const n = std.c.read(socket, buf.ptr, buf.len);
        if (n < 0) errno = currentErrno();
        break :rc n;
    };
    if (rc < 0) return mapIoErrno(errno, error.ReadFailed);
    if (rc == 0) return error.EndOfStream;
    // checked: the two lines above return for rc < 0 and rc == 0, so what reaches the cast is a
    // positive byte count no larger than buf.len.
    return @intCast(rc);
}

fn writeSocket(socket: posix.socket_t, data: []const u8) IoError!void {
    const section = blocking.begin();
    defer section.end();
    var written: usize = 0;
    while (written < data.len) {
        const rc = std.c.write(socket, data[written..].ptr, data[written..].len);
        if (rc < 0) {
            const err = mapIoErrno(currentErrno(), error.WriteFailed);
            // EINTR before any byte of this chunk moved is not a failure —
            // POSIX returns a short count instead once bytes are in flight,
            // so resuming the loop can never duplicate or drop data. Every
            // other error leaves the message framing indeterminate and must
            // reach the caller, which closes the connection.
            if (err == error.Interrupted) continue;
            return err;
        }
        // checked: the branch above returns for every rc < 0, so this is a non-negative count
        // no larger than the slice that was offered.
        written += @as(usize, @intCast(rc));
    }
}

// ── mapIoErrno ──
//
// The pool's handshake retry and the listener's demux loop both branch on
// these variants, so a wrong or collapsed mapping is a behaviour change, not a
// cosmetic one. Both platforms' numbers are asserted unconditionally: the
// values are compile-time constants, so a test running on macOS still catches
// a mistyped Linux number.

const testing = std.testing;

test "mapIoErrno: a peer reset is named, on either platform" {
    try testing.expectEqual(IoError.ConnectionResetByPeer, mapIoErrno(E.CONNRESET_LINUX, error.ReadFailed));
    try testing.expectEqual(IoError.ConnectionResetByPeer, mapIoErrno(E.CONNRESET_MACOS, error.ReadFailed));
    try testing.expectEqual(IoError.ConnectionResetByPeer, mapIoErrno(E.CONNRESET_LINUX, error.WriteFailed));
}

test "mapIoErrno: writing to a closed peer is a broken pipe" {
    try testing.expectEqual(IoError.BrokenPipe, mapIoErrno(E.PIPE, error.WriteFailed));
}

test "mapIoErrno: a socket timeout is not a connection failure" {
    try testing.expectEqual(IoError.SocketTimedOut, mapIoErrno(E.AGAIN_LINUX, error.ReadFailed));
    try testing.expectEqual(IoError.SocketTimedOut, mapIoErrno(E.AGAIN_MACOS, error.ReadFailed));
}

test "mapIoErrno: a signal is distinguishable from a timeout" {
    try testing.expectEqual(IoError.Interrupted, mapIoErrno(E.INTR, error.ReadFailed));
}

test "mapIoErrno: the transport timeouts and states keep their own names" {
    try testing.expectEqual(IoError.ConnectionTimedOut, mapIoErrno(E.TIMEDOUT_LINUX, error.ReadFailed));
    try testing.expectEqual(IoError.ConnectionTimedOut, mapIoErrno(E.TIMEDOUT_MACOS, error.ReadFailed));
    try testing.expectEqual(IoError.NotConnected, mapIoErrno(E.NOTCONN_LINUX, error.ReadFailed));
    try testing.expectEqual(IoError.NotConnected, mapIoErrno(E.NOTCONN_MACOS, error.ReadFailed));
    try testing.expectEqual(IoError.SocketClosed, mapIoErrno(E.BADF, error.ReadFailed));
}

test "mapIoErrno: an unmapped errno keeps its direction" {
    // This is the one path that logs the raw number; the two lines it prints
    // are the behaviour under test.
    try testing.expectEqual(IoError.ReadFailed, mapIoErrno(9999, error.ReadFailed));
    try testing.expectEqual(IoError.WriteFailed, mapIoErrno(9999, error.WriteFailed));
}

test "mapIoErrno: no mapped errno falls through to the catch-all" {
    // The whole point of the mapping is that the pool and the listener can
    // branch on it; anything that still lands on ReadFailed is invisible to
    // them and the collapse is back.
    const mapped = [_]c_int{
        E.CONNRESET_LINUX, E.CONNRESET_MACOS, E.PIPE,
        E.AGAIN_LINUX,     E.AGAIN_MACOS,     E.INTR,
        E.TIMEDOUT_LINUX,  E.TIMEDOUT_MACOS,  E.NOTCONN_LINUX,
        E.NOTCONN_MACOS,   E.BADF,
    };
    for (mapped) |errno| {
        const err = mapIoErrno(errno, error.ReadFailed);
        try testing.expect(err != error.ReadFailed);
        try testing.expect(mapIoErrno(errno, error.WriteFailed) != error.WriteFailed);
    }
}

// ── keepalive ──

fn readIntOpt(fd: c_int, level: c_int, name: c_int) !c_int {
    var v: c_int = -1;
    var len: std.c.socklen_t = @sizeOf(c_int);
    if (getsockopt(fd, level, name, &v, &len) != 0) return error.GetSockOpt;
    return v;
}

test "keepalive: a fresh TCP socket carries every configured option, read back from the kernel" {
    const saved = currentKeepalive();
    defer setKeepalive(saved);
    const want: TcpKeepalive = .{ .enabled = true, .idle_s = 17, .interval_s = 4, .count = 6, .user_timeout_ms = 21_500 };
    try testing.expect(want.invalid() == null);
    setKeepalive(want);

    const fd = libc_socket(std.c.AF.INET, std.c.SOCK.STREAM, 0);
    try testing.expect(fd >= 0);
    defer _ = std.posix.system.close(fd);
    try applyKeepalive(fd);

    const O = KeepaliveOpts;
    try testing.expect(try readIntOpt(fd, O.SOL_SOCKET, O.SO_KEEPALIVE) != 0);
    try testing.expectEqual(@as(c_int, 17), try readIntOpt(fd, O.IPPROTO_TCP, O.IDLE));
    try testing.expectEqual(@as(c_int, 4), try readIntOpt(fd, O.IPPROTO_TCP, O.INTERVAL));
    try testing.expectEqual(@as(c_int, 6), try readIntOpt(fd, O.IPPROTO_TCP, O.COUNT));
    const ut: c_int = if (O.user_timeout_in_seconds) 22 else 21_500;
    try testing.expectEqual(ut, try readIntOpt(fd, O.IPPROTO_TCP, O.USER_TIMEOUT));
}

test "nodelay: a fresh TCP socket has Nagle off, read back from the kernel" {
    const fd = libc_socket(std.c.AF.INET, std.c.SOCK.STREAM, 0);
    try testing.expect(fd >= 0);
    defer _ = std.posix.system.close(fd);
    try testing.expectEqual(@as(c_int, 0), try readIntOpt(fd, KeepaliveOpts.IPPROTO_TCP, TCP_NODELAY));
    try applyNoDelay(fd);
    try testing.expect(try readIntOpt(fd, KeepaliveOpts.IPPROTO_TCP, TCP_NODELAY) != 0);
}

test "keepalive: disabled leaves SO_KEEPALIVE off" {
    const saved = currentKeepalive();
    defer setKeepalive(saved);
    setKeepalive(.{ .enabled = false });
    const fd = libc_socket(std.c.AF.INET, std.c.SOCK.STREAM, 0);
    try testing.expect(fd >= 0);
    defer _ = std.posix.system.close(fd);
    try applyKeepalive(fd);
    try testing.expectEqual(@as(c_int, 0), try readIntOpt(fd, KeepaliveOpts.SOL_SOCKET, KeepaliveOpts.SO_KEEPALIVE));
}

test "keepalive: out-of-range values are named" {
    try testing.expect((TcpKeepalive{ .idle_s = 0 }).invalid() != null);
    try testing.expect((TcpKeepalive{ .interval_s = 32768 }).invalid() != null);
    try testing.expect((TcpKeepalive{ .count = 128 }).invalid() != null);
    try testing.expect((TcpKeepalive{ .user_timeout_ms = std.math.maxInt(u32) }).invalid() != null);
    try testing.expect((TcpKeepalive{}).invalid() == null);
}

// ── setsockopt on a connected socket ──

test "mapSockOptErrno: a connection that is gone is a reset, on either platform" {
    for ([_]c_int{ E.CONNRESET_LINUX, E.CONNRESET_MACOS, E.PIPE, E.NOTCONN_LINUX, E.NOTCONN_MACOS }) |errno| {
        try testing.expectEqual(SockOptError.ConnectionResetByPeer, mapSockOptErrno(errno, false));
    }
    try testing.expectEqual(SockOptError.ConnectionResetByPeer, mapSockOptErrno(E.INVAL, true));
}

test "mapSockOptErrno: a refused option on a live socket stays a named configuration error" {
    try testing.expectEqual(SockOptError.SetSockOpt, mapSockOptErrno(E.INVAL, false));
    const ENOPROTOOPT_LINUX: c_int = 92;
    const ENOPROTOOPT_MACOS: c_int = 42;
    const EDOM: c_int = 33;
    try testing.expectEqual(SockOptError.SetSockOpt, mapSockOptErrno(ENOPROTOOPT_LINUX, false));
    try testing.expectEqual(SockOptError.SetSockOpt, mapSockOptErrno(ENOPROTOOPT_MACOS, true));
    try testing.expectEqual(SockOptError.SetSockOpt, mapSockOptErrno(EDOM, true));
    try testing.expectEqual(SockOptError.SocketClosed, mapSockOptErrno(E.BADF, false));
}

const LoopbackPair = struct { client: posix.socket_t, server: posix.socket_t };

/// A connected loopback TCP pair, built from a listener that is closed again.
fn loopbackPair() !LoopbackPair {
    const lfd = libc_socket(std.c.AF.INET, std.c.SOCK.STREAM, 0);
    if (lfd < 0) return error.SocketCreateFailed;
    defer _ = std.posix.system.close(lfd);
    var sa: std.c.sockaddr.in = .{ .port = 0, .addr = std.mem.nativeToBig(u32, 0x7f00_0001) };
    if (std.c.bind(lfd, @ptrCast(&sa), @sizeOf(std.c.sockaddr.in)) != 0) return error.BindFailed;
    if (std.c.listen(lfd, 1) != 0) return error.ListenFailed;
    var len: std.c.socklen_t = @sizeOf(std.c.sockaddr.in);
    if (std.c.getsockname(lfd, @ptrCast(&sa), &len) != 0) return error.GetSockNameFailed;
    const cfd = libc_socket(std.c.AF.INET, std.c.SOCK.STREAM, 0);
    if (cfd < 0) return error.SocketCreateFailed;
    errdefer _ = std.posix.system.close(cfd);
    if (libc_connect(cfd, @ptrCast(&sa), @sizeOf(std.c.sockaddr.in)) != 0) return error.ConnectFailed;
    const sfd = std.c.accept(lfd, null, null);
    if (sfd < 0) return error.AcceptFailed;
    return .{ .client = cfd, .server = sfd };
}

/// A connected client socket whose peer reset it (close with SO_LINGER 0),
/// returned once the reset has ARRIVED — waited for by the socket becoming
/// readable, not by time. The poll timeout only bounds a broken kernel.
fn resetClientSocket() !posix.socket_t {
    const pair = try loopbackPair();
    errdefer _ = std.posix.system.close(pair.client);
    const Linger = extern struct { onoff: c_int, seconds: c_int };
    const lg: Linger = .{ .onoff = 1, .seconds = 0 };
    const rc = std.c.setsockopt(pair.server, @as(c_int, posix.SOL.SOCKET), @as(c_int, posix.SO.LINGER), std.mem.asBytes(&lg), @sizeOf(Linger));
    _ = std.posix.system.close(pair.server);
    if (rc != 0) return error.LingerFailed;
    // bounded: one pollfd for the one socket polled; nothing indexes past it.
    var pfd = [_]std.c.pollfd{.{ .fd = pair.client, .events = std.c.POLL.IN, .revents = 0 }};
    if (std.c.poll(&pfd, 1, 10_000) != 1) return error.ResetNotObserved;
    return pair.client;
}

const test_timeval = std.mem.toBytes(posix.timeval{ .sec = 1, .usec = 0 });

test "setRcvTimeout: arming a timeout on a socket the peer reset is a reset, never a configuration error" {
    const fd = try resetClientSocket();
    defer _ = std.posix.system.close(fd);
    // What the kernel itself says, recorded so the platform's behaviour is on
    // the transcript: macOS refuses the option with EINVAL on a reset socket;
    // Linux accepts it and leaves the reset for the next read.
    const raw = std.c.setsockopt(fd, @as(c_int, posix.SOL.SOCKET), @as(c_int, posix.SO.RCVTIMEO), &test_timeval, test_timeval.len);
    const raw_errno: c_int = if (raw != 0) currentErrno() else 0;
    std.debug.print("[test] setsockopt SO_RCVTIMEO on a reset socket: rc={d} errno={d}\n", .{ raw, raw_errno });
    if (raw != 0) {
        try testing.expectError(error.ConnectionResetByPeer, setRcvTimeout(fd, &test_timeval));
    } else {
        try setRcvTimeout(fd, &test_timeval);
    }
    if (@import("builtin").target.os.tag == .macos) {
        try testing.expectEqual(@as(c_int, E.INVAL), raw_errno);
    }
}

test "setRcvTimeout: an option the kernel refuses on a live socket stays SetSockOpt" {
    const pair = try loopbackPair();
    defer _ = std.posix.system.close(pair.client);
    defer _ = std.posix.system.close(pair.server);
    // A short option length is refused with EINVAL on both platforms — the
    // ambiguous errno — and the socket still has its peer, so it is the
    // option, not the connection, that failed.
    try testing.expectError(error.SetSockOpt, setRcvTimeout(pair.client, test_timeval[0..4]));
    // An out-of-range microsecond count is refused with EDOM.
    const bad = std.mem.toBytes(posix.timeval{ .sec = 0, .usec = 2_000_000 });
    try testing.expectError(error.SetSockOpt, setRcvTimeout(pair.client, &bad));
    // And a well-formed one on the same live socket is accepted.
    try setRcvTimeout(pair.client, &test_timeval);
}

test "Reader: a handshake read bounded by a deadline on a reset socket reports a reset" {
    // The handshake path: the reader arms SO_RCVTIMEO from the connect
    // deadline before every read. On a socket the peer has already reset,
    // that is where the failure lands on macOS, and where it once surfaced as
    // a permanent SetSockOpt that ended the connect's retry early.
    const fd = try resetClientSocket();
    defer _ = std.posix.system.close(fd);
    var reader = try lib.Reader.init(testing.allocator, 256, .{ .socket = fd });
    defer reader.deinit();
    reader.setDeadline(compat.nanoTimestamp() + 5 * std.time.ns_per_s);
    try testing.expectError(error.ConnectionResetByPeer, reader.next());
}
