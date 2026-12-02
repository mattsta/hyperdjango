//! TLS for the PostgreSQL wire, with libpq's meaning of every `ssl*`
//! connection parameter (https://www.postgresql.org/docs/current/libpq-ssl.html).
//!
//! One `Context` per pool (or per LISTEN connection), built from a `Config` by
//! the first connection that negotiates TLS (`Source`) and shared by every
//! connection opened from it after: the root certificates, the client
//! certificate and key, the protocol range and ALPN are loaded once. A target
//! whose server never offers TLS never builds one. One `SSL` per connection,
//! made by `handshake` on a connected socket under the connect's deadline.
//!
//! What each mode does, as libpq does it:
//!
//! * `disable` — never TLS.
//! * `allow` — clear text first; TLS only if the server refuses the clear-text
//!   session (an ErrorResponse during startup), on a new connection.
//! * `prefer` (libpq's default, and this driver's when a URL names none) —
//!   ask for TLS; a server that answers `N` gets the same connection in clear
//!   text; a TLS session the server refuses during startup, or a handshake that
//!   fails, is retried in clear text on a new connection.
//! * `require` — TLS or nothing. The chain is NOT verified, unless a root
//!   certificate file exists (`sslrootcert`, else `~/.postgresql/root.crt`),
//!   in which case it is, exactly as libpq does.
//! * `verify-ca` — the chain must verify against the root certificates.
//! * `verify-full` — and the certificate must name the host (DNS name, with a
//!   leftmost wildcard, or an IP address SAN for an address literal).
//!
//! `sslrootcert=system` is the platform's trust store (OpenSSL's default
//! verify paths), and like libpq it is accepted only with `verify-full`.
//!
//! Revocation, as libpq checks it: whenever a root certificate FILE is
//! loaded (so the chain is verified), `sslcrl` (a file of CRLs) and
//! `sslcrldir` (a directory of them under `openssl rehash` names) are added to
//! the verification, and when neither is named `~/.postgresql/root.crl` is,
//! if it exists. With any list loaded every certificate of the chain must be
//! covered by a CRL from its issuer (OpenSSL's CRL_CHECK | CRL_CHECK_ALL, the
//! flags libpq sets), and a revoked server certificate fails the handshake
//! ("certificate verify failed: certificate revoked"). Where libpq silently
//! skips a list it cannot load, this driver refuses: a list that was named
//! and is missing or unreadable, or a `root.crl` that exists and does not
//! load, is a revocation check that would not happen. For the same reason a
//! NAMED `sslcrl` / `sslcrldir` is checked with `sslrootcert=system` too,
//! where libpq ignores it (`root.crl` is not: it goes with `root.crt`).
//! A certificate, key or list path that names something other than a
//! regular file (a FIFO, a device) is refused before OpenSSL opens it.
//! A Unix-domain socket never uses TLS (libpq does not either).
//!
//! Every failure is a named error, and the reason OpenSSL gave is kept for the
//! thread that saw it (`takeFailure`) so the message an operator reads says
//! "certificate verify failed: unable to get local issuer certificate" rather
//! than an error name.
const std = @import("std");
const ssl = @import("openssl.zig");
const fileio = @import("fileio.zig");
const compat = @import("pg.zig");
const blocking = compat.blocking;
const posix = std.posix;

pub const SslMode = enum {
    disable,
    allow,
    prefer,
    require,
    verify_ca,
    verify_full,

    pub fn parse(spelling: []const u8) ?SslMode {
        inline for (.{ .{ "disable", .disable }, .{ "allow", .allow }, .{ "prefer", .prefer }, .{ "require", .require }, .{ "verify-ca", .verify_ca }, .{ "verify-full", .verify_full } }) |pair| {
            if (std.mem.eql(u8, spelling, pair[0])) return pair[1];
        }
        return null;
    }

    pub fn text(self: SslMode) []const u8 {
        return switch (self) {
            .disable => "disable",
            .allow => "allow",
            .prefer => "prefer",
            .require => "require",
            .verify_ca => "verify-ca",
            .verify_full => "verify-full",
        };
    }

    /// The mode refuses a connection that is not encrypted.
    pub fn requiresTls(self: SslMode) bool {
        return @backingInt(self) >= @backingInt(SslMode.require);
    }
};

pub const Negotiation = enum { postgres, direct };
pub const CertMode = enum { allow, disable };
pub const ChannelBinding = enum { disable, prefer, require };

pub const ProtocolVersion = enum {
    tls1,
    tls1_1,
    tls1_2,
    tls1_3,

    pub fn parse(spelling: []const u8) ?ProtocolVersion {
        if (std.ascii.eqlIgnoreCase(spelling, "TLSv1")) return .tls1;
        if (std.ascii.eqlIgnoreCase(spelling, "TLSv1.1")) return .tls1_1;
        if (std.ascii.eqlIgnoreCase(spelling, "TLSv1.2")) return .tls1_2;
        if (std.ascii.eqlIgnoreCase(spelling, "TLSv1.3")) return .tls1_3;
        return null;
    }

    fn wire(self: ProtocolVersion) c_long {
        return switch (self) {
            .tls1 => ssl.TLS1_VERSION,
            .tls1_1 => ssl.TLS1_1_VERSION,
            .tls1_2 => ssl.TLS1_2_VERSION,
            .tls1_3 => ssl.TLS1_3_VERSION,
        };
    }
};

/// The `ssl*` parameters of one connection target. Strings are borrowed; a
/// `Context` keeps none of them past `create` except the key password, which
/// it copies.
pub const Config = struct {
    mode: SslMode = .disable,
    negotiation: Negotiation = .postgres,
    /// Null: `~/.postgresql/root.crt` when it exists. "system": the platform's
    /// trust store.
    rootcert: ?[]const u8 = null,
    /// Null: `~/.postgresql/postgresql.crt` when it exists.
    cert: ?[]const u8 = null,
    /// Null: `~/.postgresql/postgresql.key`.
    key: ?[]const u8 = null,
    /// The client key's passphrase. Never prompted for: with none, an
    /// encrypted key is refused.
    password: ?[]const u8 = null,
    /// `sslcrl`: a file of certificate revocation lists. With neither this
    /// nor `crldir`, `~/.postgresql/root.crl` when it exists.
    crl: ?[]const u8 = null,
    /// `sslcrldir`: a directory of CRLs named by `openssl rehash`.
    crldir: ?[]const u8 = null,
    sni: bool = true,
    min_protocol: ProtocolVersion = .tls1_2,
    max_protocol: ?ProtocolVersion = null,
    cert_mode: CertMode = .allow,
    channel_binding: ChannelBinding = .prefer,
};

// ── the reason a TLS step failed, kept for the thread that saw it ──

/// Widest reason kept. OpenSSL's reason strings and a path are well inside it;
/// a longer one is cut, never overrun.
pub const FAILURE_MAX: usize = 384;

pub const Failure = struct {
    // bounded: FAILURE_MAX; `note` clips what it is given to this buffer.
    buf: [FAILURE_MAX]u8 = undefined,
    len: usize = 0,

    pub fn text(self: *const Failure) []const u8 {
        return self.buf[0..self.len];
    }
};

threadlocal var last_failure: Failure = .{};
threadlocal var has_failure: bool = false;

/// Keep why a TLS step failed for this thread's caller to report.
pub fn note(comptime fmt: []const u8, args: anytype) void {
    // bounded: a fixed writer over the buffer writes what fits and stops; a
    // reason longer than it is clipped, never written past it.
    var w: std.Io.Writer = .fixed(&last_failure.buf);
    w.print(fmt, args) catch {};
    last_failure.len = w.end;
    has_failure = true;
}

/// The reason the last TLS step on this thread failed, once.
pub fn takeFailure() ?Failure {
    if (!has_failure) return null;
    has_failure = false;
    return last_failure;
}

/// Forget a reason a later success made stale.
pub fn clearFailure() void {
    has_failure = false;
}

/// OpenSSL's reason for the most recent error on this thread's queue, in
/// `out`, and the queue cleared.
fn opensslReason(out: []u8) []const u8 {
    const code = ssl.ERR_peek_last_error();
    defer ssl.ERR_clear_error();
    if (code == 0) return "no further detail from OpenSSL";
    if (ssl.ERR_reason_error_string(code)) |r| {
        const s = std.mem.span(r);
        const n = @min(s.len, out.len);
        @memcpy(out[0..n], s[0..n]);
        return out[0..n];
    }
    // bounded: ERR_error_string_n writes at most out.len bytes, NUL included.
    ssl.ERR_error_string_n(code, out.ptr, out.len);
    return std.mem.sliceTo(out, 0);
}

pub const Error = error{
    TlsUnavailable, // libssl could not create a context (OOM, a broken install)
    TlsRootCertificateMissing, // verify-ca / verify-full with no root certificate file
    TlsRootCertificateUnreadable,
    TlsRevocationListUnreadable, // sslcrl / sslcrldir / root.crl named or present, and not loadable
    TlsClientCertificateMissing, // sslcert named a file that does not exist
    TlsClientCertificateUnreadable,
    TlsClientKeyMissing,
    TlsClientKeyPermissions, // group/world access, as libpq refuses
    TlsClientKeyUnreadable, // not a key, or the passphrase did not open it
    TlsClientKeyMismatch,
    TlsProtocolRange,
    TlsHandshakeFailed,
    TlsHandshakeTimedOut,
    TlsHostNameMissing, // verify-full with no host name to check (a hostaddr-only target)
    TlsCertificateVerifyFailed,
    TlsAlpnMismatch, // direct TLS without the `postgresql` ALPN answer
    OutOfMemory,
};

/// The client key's permission rule, libpq's: owned by the current user, no
/// group or world access at all; owned by root, at most group-readable.
fn keyPermissionsAcceptable(st: fileio.FileInfo) bool {
    if (st.uid == std.c.geteuid()) return !st.groupOrWorldAccess();
    if (st.uid == 0) return st.mode & 0o037 == 0;
    return true;
}

fn passwordCallback(buf: [*]u8, size: c_int, _: c_int, userdata: ?*anyopaque) callconv(.c) c_int {
    const ctx: *const Context = @ptrCast(@alignCast(userdata orelse return 0));
    const pw = ctx.key_password orelse return 0;
    if (size <= 0) return 0;
    // checked: size is positive here.
    const cap: usize = @intCast(size);
    const n = @min(pw.len, cap);
    // bounded: n is the smaller of the password's length and the size OpenSSL gave the buffer.
    @memcpy(buf[0..n], pw[0..n]);
    // checked: n is at most cap, which came from a positive c_int.
    return @intCast(n);
}

/// The `postgresql` ALPN protocol, length-prefixed as the extension carries it.
const ALPN_PROTOCOLS = "\x0apostgresql";
const ALPN_POSTGRESQL = "postgresql";

/// A loaded TLS configuration, shared by every connection opened from it.
/// Heap-allocated: OpenSSL holds a pointer to it for the key-password callback.
pub const Context = struct {
    ctx: *ssl.SSL_CTX,
    verify_chain: bool,
    verify_host: bool,
    negotiation: Negotiation,
    sni: bool,
    channel_binding: ChannelBinding,
    mode: SslMode,
    key_password: ?[]u8,

    pub fn create(allocator: std.mem.Allocator, cfg: Config) Error!*Context {
        ssl.ERR_clear_error();
        const self = try allocator.create(Context);
        errdefer allocator.destroy(self);
        const method = ssl.TLS_client_method() orelse return error.TlsUnavailable;
        const ctx = ssl.SSL_CTX_new(method) orelse {
            note("OpenSSL could not create a TLS context", .{});
            return error.TlsUnavailable;
        };
        errdefer ssl.SSL_CTX_free(ctx);
        self.* = .{
            .ctx = ctx,
            .verify_chain = false,
            .verify_host = cfg.mode == .verify_full,
            .negotiation = cfg.negotiation,
            .sni = cfg.sni,
            .channel_binding = cfg.channel_binding,
            .mode = cfg.mode,
            .key_password = if (cfg.password) |p| try allocator.dupe(u8, p) else null,
        };
        errdefer if (self.key_password) |p| allocator.free(p);

        _ = ssl.SSL_CTX_ctrl(ctx, ssl.SSL_CTRL_MODE, ssl.SSL_MODE_AUTO_RETRY, null);
        if (ssl.SSL_CTX_ctrl(ctx, ssl.SSL_CTRL_SET_MIN_PROTO_VERSION, cfg.min_protocol.wire(), null) != 1) {
            note("ssl_min_protocol_version is not one this OpenSSL supports", .{});
            return error.TlsProtocolRange;
        }
        if (cfg.max_protocol) |max| {
            if (ssl.SSL_CTX_ctrl(ctx, ssl.SSL_CTRL_SET_MAX_PROTO_VERSION, max.wire(), null) != 1) {
                note("ssl_max_protocol_version is not one this OpenSSL supports", .{});
                return error.TlsProtocolRange;
            }
        }
        // ALPN on every TLS connection, as libpq 17+ sends it: PostgreSQL 17
        // requires it for direct TLS and checks it whenever it is sent.
        if (ssl.SSL_CTX_set_alpn_protos(ctx, ALPN_PROTOCOLS, ALPN_PROTOCOLS.len) != 0) {
            note("OpenSSL refused the ALPN protocol list", .{});
            return error.TlsUnavailable;
        }
        // Always a callback, so OpenSSL never prompts on the process's
        // terminal for an encrypted key's passphrase.
        ssl.SSL_CTX_set_default_passwd_cb(ctx, passwordCallback);
        ssl.SSL_CTX_set_default_passwd_cb_userdata(ctx, self);

        var scratch = std.heap.ArenaAllocator.init(allocator);
        defer scratch.deinit();
        const a = scratch.allocator();
        const home = fileio.homeDir();

        // ── root certificates ──
        const root_path: ?[:0]const u8 = if (cfg.rootcert) |p|
            try a.dupeSentinel(u8, p, 0)
        else if (home) |h|
            try fileio.joinZ(a, &.{ h, "/.postgresql/root.crt" })
        else
            null;
        var have_root = false;
        if (root_path) |p| {
            if (std.mem.eql(u8, p, "system")) {
                if (ssl.SSL_CTX_set_default_verify_paths(ctx) != 1) {
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var why: [160]u8 = undefined;
                    note("could not load the system's trusted root certificates: {s}", .{opensslReason(&why)});
                    return error.TlsRootCertificateUnreadable;
                }
                have_root = true;
                // The lists the URL NAMES are checked against the system's
                // roots too. libpq skips them here without a word; a list
                // that was named and is not checked is a revocation check
                // that does not happen (the rule at the top of this file).
                // `~/.postgresql/root.crl` goes with `root.crt`, not with
                // the system store, and is not read.
                try loadRevocationLists(ctx, cfg, a, null);
            } else if (fileio.info(p)) |st| {
                // OpenSSL opens the path itself, and a FIFO would hold that
                // open outside the connect deadline.
                if (!st.isRegular()) {
                    note("root certificate file \"{s}\" is not a regular file", .{p});
                    return error.TlsRootCertificateUnreadable;
                }
                if (ssl.SSL_CTX_load_verify_locations(ctx, p.ptr, null) != 1) {
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var why: [160]u8 = undefined;
                    note("could not read root certificate file \"{s}\": {s}", .{ p, opensslReason(&why) });
                    return error.TlsRootCertificateUnreadable;
                }
                have_root = true;
                try loadRevocationLists(ctx, cfg, a, home);
            }
        }
        if (!have_root and (cfg.mode == .verify_ca or cfg.mode == .verify_full)) {
            note("root certificate file \"{s}\" does not exist; provide it with sslrootcert, use the system's trusted roots with sslrootcert=system, or change sslmode to one that does not verify the server certificate", .{root_path orelse "~/.postgresql/root.crt"});
            return error.TlsRootCertificateMissing;
        }
        self.verify_chain = have_root;
        ssl.SSL_CTX_set_verify(ctx, if (have_root) ssl.SSL_VERIFY_PEER else ssl.SSL_VERIFY_NONE, null);

        // ── client certificate ──
        if (cfg.cert_mode != .disable) {
            const cert_path: ?[:0]const u8 = if (cfg.cert) |p|
                try a.dupeSentinel(u8, p, 0)
            else if (home) |h|
                try fileio.joinZ(a, &.{ h, "/.postgresql/postgresql.crt" })
            else
                null;
            const cert_info: ?fileio.FileInfo = if (cert_path) |p| fileio.info(p) else null;
            const have_cert = cert_info != null;
            if (have_cert and !cert_info.?.isRegular()) {
                // OpenSSL opens the path itself (a FIFO would hold it).
                note("certificate file \"{s}\" is not a regular file", .{cert_path.?});
                return error.TlsClientCertificateUnreadable;
            }
            if (!have_cert and cfg.cert != null) {
                note("certificate file \"{s}\" does not exist", .{cfg.cert.?});
                return error.TlsClientCertificateMissing;
            }
            if (!have_cert and cfg.key != null) {
                note("sslkey \"{s}\" is named but there is no client certificate for it (sslcert)", .{cfg.key.?});
                return error.TlsClientCertificateMissing;
            }
            if (have_cert) {
                const cp = cert_path.?;
                if (ssl.SSL_CTX_use_certificate_chain_file(ctx, cp.ptr) != 1) {
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var why: [160]u8 = undefined;
                    note("could not read certificate file \"{s}\": {s}", .{ cp, opensslReason(&why) });
                    return error.TlsClientCertificateUnreadable;
                }
                const key_path: [:0]const u8 = if (cfg.key) |p|
                    try a.dupeSentinel(u8, p, 0)
                else if (home) |h|
                    try fileio.joinZ(a, &.{ h, "/.postgresql/postgresql.key" })
                else {
                    note("certificate present, but no private key file (sslkey)", .{});
                    return error.TlsClientKeyMissing;
                };
                const st = fileio.info(key_path) orelse {
                    note("certificate present, but not private key file \"{s}\"", .{key_path});
                    return error.TlsClientKeyMissing;
                };
                if (!st.isRegular()) {
                    note("private key file \"{s}\" is not a regular file", .{key_path});
                    return error.TlsClientKeyUnreadable;
                }
                if (!keyPermissionsAcceptable(st)) {
                    note("private key file \"{s}\" has group or world access; file must have permissions u=rw (0600) or less if owned by the current user, or permissions u=rw,g=r (0640) or less if owned by root", .{key_path});
                    return error.TlsClientKeyPermissions;
                }
                if (ssl.SSL_CTX_use_PrivateKey_file(ctx, key_path.ptr, ssl.SSL_FILETYPE_PEM) != 1) {
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var why: [160]u8 = undefined;
                    note("could not load private key file \"{s}\": {s}", .{ key_path, opensslReason(&why) });
                    return error.TlsClientKeyUnreadable;
                }
                if (ssl.SSL_CTX_check_private_key(ctx) != 1) {
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var why: [160]u8 = undefined;
                    note("private key file \"{s}\" does not match certificate \"{s}\": {s}", .{ key_path, cp, opensslReason(&why) });
                    return error.TlsClientKeyMismatch;
                }
            }
        }
        return self;
    }

    /// Add the revocation lists to the context's verification, libpq's
    /// choice of which (see the top of this file), and turn CRL checking on
    /// when any was loaded. `home` null: only the lists the URL names (the
    /// system store, which has no `root.crl` beside it).
    fn loadRevocationLists(ctx: *ssl.SSL_CTX, cfg: Config, a: std.mem.Allocator, home: ?[]const u8) Error!void {
        const store = ssl.SSL_CTX_get_cert_store(ctx) orelse {
            note("OpenSSL gave the TLS context no certificate store", .{});
            return error.TlsUnavailable;
        };
        const named_file = cfg.crl != null;
        const file: ?[:0]const u8 = if (cfg.crl) |f|
            try a.dupeSentinel(u8, f, 0)
        else if (cfg.crldir == null and home != null)
            try fileio.joinZ(a, &.{ home.?, "/.postgresql/root.crl" })
        else
            null;
        var loaded = false;
        if (file) |path| {
            const st = fileio.info(path);
            if (st == null) {
                // The default list is used only when it exists, as libpq.
                if (named_file) {
                    note("certificate revocation list file \"{s}\" does not exist", .{path});
                    return error.TlsRevocationListUnreadable;
                }
            } else if (!st.?.isRegular()) {
                // OpenSSL opens the path itself (a FIFO would hold it).
                note("certificate revocation list file \"{s}\" is not a regular file", .{path});
                return error.TlsRevocationListUnreadable;
            } else {
                const method = ssl.X509_LOOKUP_file() orelse return error.TlsUnavailable;
                const lookup = ssl.X509_STORE_add_lookup(store, method) orelse return error.TlsUnavailable;
                if (ssl.X509_load_crl_file(lookup, path.ptr, ssl.X509_FILETYPE_PEM) < 1) {
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var why: [160]u8 = undefined;
                    note("could not read certificate revocation list file \"{s}\": {s}", .{ path, opensslReason(&why) });
                    return error.TlsRevocationListUnreadable;
                }
                loaded = true;
            }
        }
        if (cfg.crldir) |d| {
            const dir = try a.dupeSentinel(u8, d, 0);
            const st = fileio.info(dir) orelse {
                note("certificate revocation list directory \"{s}\" does not exist", .{dir});
                return error.TlsRevocationListUnreadable;
            };
            if (!st.isDirectory()) {
                note("sslcrldir \"{s}\" is not a directory", .{dir});
                return error.TlsRevocationListUnreadable;
            }
            const method = ssl.X509_LOOKUP_hash_dir() orelse return error.TlsUnavailable;
            const lookup = ssl.X509_STORE_add_lookup(store, method) orelse return error.TlsUnavailable;
            if (ssl.X509_LOOKUP_ctrl(lookup, ssl.X509_L_ADD_DIR, dir.ptr, ssl.X509_FILETYPE_PEM, null) != 1) {
                // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                var why: [160]u8 = undefined;
                note("could not add certificate revocation list directory \"{s}\": {s}", .{ dir, opensslReason(&why) });
                return error.TlsRevocationListUnreadable;
            }
            loaded = true;
        }
        if (loaded) _ = ssl.X509_STORE_set_flags(store, ssl.X509_V_FLAG_CRL_CHECK | ssl.X509_V_FLAG_CRL_CHECK_ALL);
        ssl.ERR_clear_error();
    }

    pub fn destroy(self: *Context, allocator: std.mem.Allocator) void {
        ssl.SSL_CTX_free(self.ctx);
        if (self.key_password) |p| {
            std.crypto.secureZero(u8, p);
            allocator.free(p);
        }
        allocator.destroy(self);
    }

    /// TLS over the connected socket `fd`, finished by `deadline_ns`. `host`
    /// is what the URL named, for SNI and `verify-full`.
    pub fn handshake(self: *const Context, fd: posix.socket_t, host: []const u8, deadline_ns: i128) Error!*ssl.SSL {
        ssl.ERR_clear_error();
        const s = ssl.SSL_new(self.ctx) orelse {
            note("OpenSSL could not create a TLS session", .{});
            return error.TlsUnavailable;
        };
        errdefer ssl.SSL_free(s);

        const bare = if (host.len >= 2 and host[0] == '[' and host[host.len - 1] == ']') host[1 .. host.len - 1] else host;
        // bounded: the connect path refused any host at or past 256 bytes
        // before this socket existed; the NUL after it fits.
        var host_z: [257]u8 = undefined;
        if (bare.len >= host_z.len) {
            note("host name is too long for TLS", .{});
            return error.TlsHandshakeFailed;
        }
        @memcpy(host_z[0..bare.len], bare);
        host_z[bare.len] = 0;
        const hz: [*:0]const u8 = @ptrCast(&host_z);
        const literal = isAddressLiteral(bare);
        // libpq: verify-full needs a name to verify. A target that gave only
        // a hostaddr has none (the address is where to connect, not who the
        // server is), and is refused rather than checked against nothing.
        if (self.verify_host and bare.len == 0) {
            note("host name must be specified for a verified SSL connection (sslmode=verify-full with only a hostaddr; give the name to verify as host)", .{});
            return error.TlsHostNameMissing;
        }

        // SNI for a name, never for an address (RFC 6066 §3).
        if (self.sni and !literal and bare.len > 0) {
            _ = ssl.SSL_ctrl(s, ssl.SSL_CTRL_SET_TLSEXT_HOSTNAME, ssl.TLSEXT_NAMETYPE_host_name, @ptrCast(@constCast(hz)));
        }
        if (self.verify_host) {
            const ok = if (literal)
                ssl.X509_VERIFY_PARAM_set1_ip_asc(ssl.SSL_get0_param(s) orelse return error.TlsUnavailable, hz)
            else
                ssl.SSL_set1_host(s, hz);
            if (ok != 1) {
                note("OpenSSL refused \"{s}\" as the name to verify", .{bare});
                return error.TlsHandshakeFailed;
            }
        }
        if (ssl.SSL_set_fd(s, fd) != 1) {
            note("OpenSSL could not take the socket", .{});
            return error.TlsUnavailable;
        }

        // The handshake runs non-blocking, polled against the connect's one
        // deadline: a peer that accepts and never answers, or answers a byte at
        // a time, cannot hold it past the budget the connect was given.
        const flags = fcntl(fd, F_GETFL, @as(c_int, 0));
        _ = fcntl(fd, F_SETFL, flags | O_NONBLOCK);
        defer _ = fcntl(fd, F_SETFL, flags);
        while (true) {
            const rc = rc: {
                const section = blocking.begin();
                defer section.end();
                break :rc ssl.SSL_connect(s);
            };
            if (rc == 1) break;
            const why = ssl.SSL_get_error(s, rc);
            const events: i16 = switch (why) {
                ssl.SSL_ERROR_WANT_READ => posix.POLL.IN,
                ssl.SSL_ERROR_WANT_WRITE => posix.POLL.OUT,
                else => {
                    const verify = ssl.SSL_get_verify_result(s);
                    if (verify != ssl.X509_V_OK) {
                        ssl.ERR_clear_error();
                        note("certificate verify failed: {s}", .{std.mem.span(ssl.X509_verify_cert_error_string(verify))});
                        return error.TlsCertificateVerifyFailed;
                    }
                    if (why == ssl.SSL_ERROR_SYSCALL and ssl.ERR_peek_last_error() == 0) {
                        note("the server closed the connection during the TLS handshake", .{});
                        return error.TlsHandshakeFailed;
                    }
                    // bounded: opensslReason clips OpenSSL's reason to this buffer (ERR_error_string_n is given its length).
                    var reason: [160]u8 = undefined;
                    note("TLS handshake failed: {s}", .{opensslReason(&reason)});
                    return error.TlsHandshakeFailed;
                },
            };
            const left_ns = deadline_ns - compat.nanoTimestamp();
            if (left_ns <= 0) {
                note("the TLS handshake did not finish within the connect budget", .{});
                return error.TlsHandshakeTimedOut;
            }
            // bounded: one descriptor, the socket being handshaken.
            var fds = [1]std.c.pollfd{.{ .fd = fd, .events = events, .revents = 0 }};
            // bounded: left_ns is at most one connect budget, a u32 of
            // milliseconds; the clamp keeps a sub-millisecond rest from asking
            // poll for zero, which would not wait at all.
            const wait_ms: c_int = @intCast(@max(@min(@divTrunc(left_ns, std.time.ns_per_ms), std.math.maxInt(c_int)), 1));
            const polled = polled: {
                const section = blocking.begin();
                defer section.end();
                break :polled std.c.poll(&fds, 1, wait_ms);
            };
            if (polled == 0) {
                note("the TLS handshake did not finish within the connect budget", .{});
                return error.TlsHandshakeTimedOut;
            }
            // A negative poll is EINTR; any revents (HUP/ERR included) is
            // handed back to SSL_connect, which reports what the socket says.
        }

        if (self.negotiation == .direct) {
            var proto: ?[*]const u8 = null;
            var proto_len: c_uint = 0;
            ssl.SSL_get0_alpn_selected(s, &proto, &proto_len);
            const selected = if (proto) |p| p[0..proto_len] else "";
            if (!std.mem.eql(u8, selected, ALPN_POSTGRESQL)) {
                note("the direct TLS connection was established without the \"postgresql\" ALPN protocol", .{});
                return error.TlsAlpnMismatch;
            }
        }
        ssl.ERR_clear_error();
        return s;
    }
};

/// The TLS context one connection target's connections share (a pool's, or a
/// LISTEN connection's), built by the first connection that actually
/// negotiates TLS and kept until `deinit`.
///
/// Built on demand rather than with the pool because most of the time it is
/// never needed: `prefer` is the default sslmode, and a server without TLS
/// answers the SSLRequest with `N` — libpq reads no certificate file and makes
/// no TLS context then either. A context built with every pool and freed with
/// it was OpenSSL work no connection used, and the C heap does not come back
/// flat from it: a bare `SSL_CTX_new`/`SSL_CTX_free` loop leaves the heap's
/// in-use bytes higher with every cycle (measured 2026-11-06, OpenSSL 3.6:
/// ~3.5 bytes a cycle on an idle host, 60-80 interleaved with pool open/close
/// cycles under load), so a process that opens and closes pools — per
/// tenant, per test, per Django connection — grew for every pool that never
/// spoke TLS (`scripts/test_pool_close_frees_its_strings.py`). A file the
/// context reads that is missing or unusable is still refused by name, by the
/// connect that needed it: `Pool.init` opens its first connection itself.
///
/// Thread-safe: the pool's connections open on many threads, and the first to
/// get here builds the context under the lock while the rest wait for it. A
/// build that FAILED is not kept — the next connection tries again, so a file
/// fixed after the failure is read.
pub const Source = struct {
    allocator: std.mem.Allocator,
    /// Borrowed: its strings outlive the source (a pool's arena, a listener's
    /// parsed target).
    cfg: Config,
    mutex: compat.Mutex = .{},
    ctx: ?*Context = null,

    /// A source for `cfg`; nothing is built until `get`.
    pub fn init(allocator: std.mem.Allocator, cfg: Config) Source {
        return .{ .allocator = allocator, .cfg = cfg };
    }

    pub fn enabled(self: *const Source) bool {
        return self.cfg.mode != .disable;
    }

    /// The context, built now if no connection has built it yet.
    pub fn get(self: *Source) Error!*const Context {
        if (@atomicLoad(?*Context, &self.ctx, .acquire)) |built| return built;
        // The build reads files and may wait for the lock: a blocking
        // section, begun before the lock is taken (blocking.zig's rule).
        const section = blocking.begin();
        defer section.end();
        self.mutex.lock();
        defer self.mutex.unlock();
        if (self.ctx) |built| return built;
        const built = try Context.create(self.allocator, self.cfg);
        @atomicStore(?*Context, &self.ctx, built, .release);
        return built;
    }

    /// Free the context, if one was built. Every TLS session made from it
    /// holds its own reference to the `SSL_CTX`, so a session still open
    /// keeps working.
    pub fn deinit(self: *Source) void {
        if (self.ctx) |built| built.destroy(self.allocator);
        self.ctx = null;
    }
};

const F_GETFL: c_int = 3;
const F_SETFL: c_int = 4;
const O_NONBLOCK: c_int = if (@import("builtin").target.os.tag == .linux) 0o4000 else 0o0004;
extern "c" fn fcntl(fd: c_int, cmd: c_int, ...) c_int;

/// An IPv4 dotted quad or an IPv6 literal (any colon): TLS verifies these
/// against IP-address SANs and never sends them as SNI.
pub fn isAddressLiteral(host: []const u8) bool {
    if (std.mem.findScalar(u8, host, ':') != null) return true;
    if (host.len == 0) return false;
    return std.mem.findNone(u8, host, "0123456789.") == null;
}

/// The `tls-server-end-point` channel-binding data (RFC 5929): the server
/// certificate hashed with its signature's digest, SHA-256 in place of MD5 or
/// SHA-1. Written into `out`; null when the peer sent no certificate or its
/// signature names no digest (Ed25519, Ed448) — libpq cannot bind to such a
/// certificate either, and the caller refuses rather than not binding.
pub fn serverEndPoint(s: *ssl.SSL, out: *[64]u8) ?[]const u8 {
    const cert = ssl.SSL_get1_peer_certificate(s) orelse return null;
    defer ssl.X509_free(cert);
    return certificateEndPoint(cert, out);
}

/// `serverEndPoint` for one certificate. The digest comes from
/// `X509_get_signature_info`, as libpq takes it: it reads RSASSA-PSS's hash
/// out of the signature's parameters, where `OBJ_find_sigid_algs` answers
/// "no digest" for every PSS certificate.
pub fn certificateEndPoint(cert: *ssl.X509, out: *[64]u8) ?[]const u8 {
    var digest_nid: c_int = ssl.NID_undef;
    if (ssl.X509_get_signature_info(cert, &digest_nid, null, null, null) != 1) return null;
    if (digest_nid == ssl.NID_undef) return null;
    if (digest_nid == ssl.NID_md5 or digest_nid == ssl.NID_sha1) digest_nid = ssl.NID_sha256;
    const name = ssl.OBJ_nid2sn(digest_nid) orelse return null;
    const md = ssl.EVP_get_digestbyname(name) orelse return null;
    var len: c_uint = 0;
    // bounded: EVP_MAX_MD_SIZE is 64, the size of `out`.
    if (ssl.X509_digest(cert, md, out, &len) != 1) return null;
    if (len > out.len) return null;
    return out[0..len];
}

/// The linked OpenSSL's version line, for `hyper doctor` and error messages.
pub fn versionText() []const u8 {
    return std.mem.span(ssl.OpenSSL_version(ssl.OPENSSL_VERSION));
}

test "tls: sslmode spellings and what requires TLS" {
    try std.testing.expectEqual(SslMode.verify_full, SslMode.parse("verify-full").?);
    try std.testing.expect(SslMode.parse("verify_full") == null);
    try std.testing.expect(SslMode.require.requiresTls());
    try std.testing.expect(!SslMode.prefer.requiresTls());
    try std.testing.expectEqual(ProtocolVersion.tls1_3, ProtocolVersion.parse("tlsv1.3").?);
}

test "tls: address literals are told from names" {
    try std.testing.expect(isAddressLiteral("127.0.0.1"));
    try std.testing.expect(isAddressLiteral("::1"));
    try std.testing.expect(!isAddressLiteral("db.example.com"));
    try std.testing.expect(!isAddressLiteral("10.example"));
}

test "tls: the linked OpenSSL is 3.x or later" {
    try std.testing.expect(ssl.OpenSSL_version_num() >= 0x30000000);
}

test "tls: a failure reason past FAILURE_MAX is clipped to the buffer, never written past it" {
    const long = @import("repeat").repeat("r", FAILURE_MAX + 1);
    note("{s}", .{long});
    const got = takeFailure().?;
    try std.testing.expectEqual(FAILURE_MAX, got.text().len);
    try std.testing.expect(takeFailure() == null);
}

/// A self-signed Ed25519 certificate: its signature names no digest.
const ED25519_CERT_PEM =
    \\-----BEGIN CERTIFICATE-----
    \\MIIBQDCB86ADAgECAhQSakm5Suoqi3P0irsJJuPVD75gkDAFBgMrZXAwFTETMBEG
    \\A1UEAwwKaGQtZWQyNTUxOTAgFw0yNjExMDcyMzUwMTdaGA8yMTI2MTAxNDIzNTAx
    \\N1owFTETMBEGA1UEAwwKaGQtZWQyNTUxOTAqMAUGAytlcAMhAJNQJZHSihAWJy/c
    \\Od78iWbK8KcmrcwRPzJacRVBoCVXo1MwUTAdBgNVHQ4EFgQUpXNPHminn6/B3yxW
    \\UoG/sdYFiJgwHwYDVR0jBBgwFoAUpXNPHminn6/B3yxWUoG/sdYFiJgwDwYDVR0T
    \\AQH/BAUwAwEB/zAFBgMrZXADQQCpU2/URN1WmSQYkpc9RswFH5QEz/epmwUdegrt
    \\59POxt0D+HMlHeJ6a1LgFCalITe28Q1YuwNaH3KLEnmgiJAH
    \\-----END CERTIFICATE-----
;

/// A self-signed RSASSA-PSS certificate signed with SHA-384, and the SHA-384
/// of its DER (`openssl x509 -outform der | openssl dgst -sha384`).
const RSA_PSS_SHA384_CERT_PEM =
    \\-----BEGIN CERTIFICATE-----
    \\MIICZjCCAZugAwIBAgIUS/dHwwf1Iqj8sBQfSe7D7r0aMY0wQQYJKoZIhvcNAQEK
    \\MDSgDzANBglghkgBZQMEAgIFAKEcMBoGCSqGSIb3DQEBCDANBglghkgBZQMEAgIF
    \\AKIDAgEwMBExDzANBgNVBAMMBmhkLXBzczAgFw0yNjExMDcyMzUwMTdaGA8yMTI2
    \\MTAxNDIzNTAxN1owETEPMA0GA1UEAwwGaGQtcHNzMIGdMAsGCSqGSIb3DQEBCgOB
    \\jQAwgYkCgYEA7i8qDfXZDt3lm/dvRcm79ABnwhkWeytZAtH16UPADcccep2+F8x0
    \\/kU1thz6aSI9SiXioRNbAn4vwqIXOStWQieQuE15UAlN/aE4CMb6FlNRWklHv1Rq
    \\+cfJi1YxSnGr3BPa0eckmjR59QO6wLD6Q/8sMgkDGCQnM2PaaOY02xsCAwEAAaNT
    \\MFEwHQYDVR0OBBYEFAsgKyo3gr5iHt9oF3qdOkmgI6LcMB8GA1UdIwQYMBaAFAsg
    \\Kyo3gr5iHt9oF3qdOkmgI6LcMA8GA1UdEwEB/wQFMAMBAf8wQQYJKoZIhvcNAQEK
    \\MDSgDzANBglghkgBZQMEAgIFAKEcMBoGCSqGSIb3DQEBCDANBglghkgBZQMEAgIF
    \\AKIDAgEwA4GBAGIHvYvudcbahOS/u9xiZyo15Y3N9sN2Hz/84QO4KjzUGEw78HHw
    \\MyOrFA1cyZfUf1Wgq6/7r1EDSALOvcN7rP7vPGokdYgRmNgeGoYozgv4kngBypWd
    \\DhvNr0S5bx8U0ytBND66QmDVBwKY5NGlVwdWOIeglMngc2qZvXiAltTL
    \\-----END CERTIFICATE-----
;
const RSA_PSS_SHA384_DER_DIGEST_HEX = "10d22a19c4c9e6597aa7926b26c31550c744074f82d0de453be671bc9f8125049e276989ee807b0244e78186b16295ab";

fn parseCertForTest(pem: []const u8) !*ssl.X509 {
    // bounded: test-only, pem is one of this file's embedded certificates (a few KiB).
    const bio = ssl.BIO_new_mem_buf(pem.ptr, @intCast(pem.len)) orelse return error.OutOfMemory;
    defer _ = ssl.BIO_free(bio);
    return ssl.PEM_read_bio_X509(bio, null, null, null) orelse error.TestUnexpectedResult;
}

test "tls: the end point of an RSA-PSS certificate is hashed with the digest its PSS parameters name" {
    const cert = try parseCertForTest(RSA_PSS_SHA384_CERT_PEM);
    defer ssl.X509_free(cert);
    // bounded: EVP_MAX_MD_SIZE.
    var out: [64]u8 = undefined;
    const got = certificateEndPoint(cert, &out) orelse return error.TestUnexpectedResult;
    // bounded: a SHA-384 digest, 48 bytes.
    var want: [48]u8 = undefined;
    _ = try std.fmt.hexToBytes(&want, RSA_PSS_SHA384_DER_DIGEST_HEX);
    try std.testing.expectEqualSlices(u8, &want, got);
}

test "tls: an Ed25519 certificate has no end point to bind to" {
    const cert = try parseCertForTest(ED25519_CERT_PEM);
    defer ssl.X509_free(cert);
    // bounded: EVP_MAX_MD_SIZE.
    var out: [64]u8 = undefined;
    try std.testing.expect(certificateEndPoint(cert, &out) == null);
    ssl.ERR_clear_error();
}

test "tls: a Source builds nothing until a connection asks, builds once, and frees what it built" {
    // cert_mode=disable: no client certificate is looked for, and prefer
    // does not need a root certificate, so the subject is the lifecycle.
    var source = Source.init(std.testing.allocator, .{ .mode = .prefer, .cert_mode = .disable });
    defer source.deinit();
    try std.testing.expect(source.enabled());
    try std.testing.expect(source.ctx == null);
    const first = try source.get();
    const again = try source.get();
    try std.testing.expectEqual(first, again);
}

test "tls: a disabled Source is not enabled and has nothing to free" {
    var source = Source.init(std.testing.allocator, .{ .mode = .disable });
    defer source.deinit();
    try std.testing.expect(!source.enabled());
    try std.testing.expect(source.ctx == null);
}
