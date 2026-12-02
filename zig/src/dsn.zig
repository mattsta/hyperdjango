//! The one reader of a PostgreSQL connection URL on the native side.
//!
//! A connection URL carries two kinds of thing: an ADDRESS (hosts, ports,
//! user, password, database) and SETTINGS in its query string (`options`,
//! `sslmode`, `target_session_attrs`, …). Every native entry point that is
//! handed a URL — the pool (`_db_configure`), the dedicated LISTEN connection
//! (`_db_listen`), and `_dsn_parse` — reads it here, so they cannot disagree
//! about what a URL means.
//!
//! The rule this module holds: every query parameter is either HONOURED or
//! REFUSED BY NAME. None is ignored. A parameter that is silently dropped is
//! worse than one that is refused, because the connection it produces looks
//! like the one asked for — the schema-isolation locator
//! `?options=-csearch_path%3D<schema>` used to be dropped whole, so a pool built
//! from it queried `public` and served a same-named table from the wrong schema
//! without a single error.
//!
//! Honoured, with libpq's meaning
//! (https://www.postgresql.org/docs/current/libpq-connect.html):
//!
//! * The address: `postgresql://user:password@host:port,host:port/dbname`,
//!   or the keywords `host`, `port`, `user`, `password`, `dbname`. `host` may
//!   be a comma-separated list (with `port` one value for all, or one per
//!   host); a host beginning with `/` is a Unix-domain socket directory (in
//!   the authority it is percent-encoded: `postgresql://%2Ftmp/db`). A value
//!   that contradicts the same part of the URL's authority is refused rather
//!   than one of them being picked.
//! * `hostaddr` — a numeric IPv4/IPv6 address (a comma list, one entry per
//!   host, or with no `host` at all): the connection goes to the address with
//!   no name lookup, and `host` is still the name `verify-full` checks the
//!   certificate against, the SNI sent, and the password file's host. An
//!   empty entry leaves its host to be looked up. A host list whose length is
//!   not the hostaddr list's is refused, as libpq refuses it, and so is an
//!   entry that is not a numeric address.
//! * `options` — libpq passes it to the server as command-line switches; the
//!   only switches that make sense on a connection are settings, `-c name=value`
//!   (also `-cname=value` and `--name=value`), whitespace-separated with `\`
//!   escaping the next byte. Each becomes a STARTUP PARAMETER of its own, so it
//!   is part of every connection the pool will ever open. Any other switch is
//!   refused by name.
//! * `search_path` — this framework's own spelling of the same setting.
//! * `application_name`, `fallback_application_name` — a startup parameter.
//! * TLS: `sslmode` (default `prefer`, as libpq), `sslnegotiation`,
//!   `sslrootcert` (`system` = the platform trust store), `sslcert`, `sslkey`,
//!   `sslpassword`, `sslsni`, `sslcertmode` (disable, allow),
//!   `ssl_min_protocol_version`, `ssl_max_protocol_version`, `sslcompression`
//!   (0 only), `channel_binding`, `sslcrl`, `sslcrldir` (`pg/tls.zig` says
//!   what each does).
//! * GSSAPI (Kerberos): `gssencmode` (disable, prefer — the default, as in a
//!   libpq built with GSSAPI — require), `krbsrvname` (default `postgres`),
//!   `gsslib` (`gssapi`; `sspi` is Windows's and refused by name),
//!   `gssdelegation` (0, 1). `pg/gss.zig` says what each does.
//!   `gssencmode=require` with `channel_binding=require` is refused: a
//!   GSS-encrypted session never carries the TLS binding.
//! * `target_session_attrs`, `load_balance_hosts` — host selection
//!   (`pg/conn.zig` `Conn.connect`).
//! * `service`, `servicefile` — a connection service file section supplies
//!   every parameter the URL does not set (the URL wins), looked up in
//!   `servicefile`, else `$PGSERVICEFILE`, else `~/.pg_service.conf`, and then
//!   `$PGSYSCONFDIR/pg_service.conf`. A key in the section this driver does
//!   not support is refused by name, like one in the URL.
//! * `passfile` — when the target names no password, the password file
//!   (`passfile`, else `$PGPASSFILE`, else `~/.pgpass`) is read for each host,
//!   libpq's matching rules. A file with group or world access is REFUSED,
//!   naming it, where libpq warns and ignores it: ignoring it ends later in an
//!   authentication failure that no longer says why.
//!
//! The environment is read only to LOCATE files ($HOME, $PGPASSFILE,
//! $PGSERVICEFILE, $PGSYSCONFDIR) and for the default user ($PGUSER); the
//! parameter-setting variables ($PGHOST, $PGSSLMODE, $PGSERVICE, …) are not
//! read here: the URL is the one authority on what a connection is.
//!
//! Precedence of the schema, stated once: the caller's explicit `search_path`
//! argument, then the `search_path` query parameter, then a `-c search_path`
//! inside `options`. It is the order `hyperdjango.conf.split_search_path` and
//! `Database(search_path=...)` already use.
//!
//! Settings the DRIVER owns are not the URL's to change: `timezone` is always
//! `UTC` (the TIMESTAMPTZ decoder labels what it receives as UTC), and
//! `statement_timeout` belongs to the `query_timeout` argument when one is
//! given. A URL asking for a different value is refused by name.
//!
//! Every URL component is percent-decoded, as libpq decodes it. A malformed
//! escape or an encoded NUL (which would end the value early inside a startup
//! packet) is refused.

const std = @import("std");
const pg = @import("pg");
const repeat = @import("repeat").repeat;
const tls = pg.tls;
const gss = pg.gss;
const fileio = pg.fileio;

/// Widest `search_path` this driver will put in a startup message. Mirrored by
/// `conf.MAX_SEARCH_PATH_LEN`.
pub const MAX_SEARCH_PATH_LEN: usize = 512;

/// Widest single setting value accepted from a URL. A startup packet is not the
/// place a caller should discover it passed a document.
pub const MAX_SETTING_VALUE_LEN: usize = 1024;

/// Most settings one URL may carry. The server has a few hundred GUCs; no
/// connection needs more than a handful set at startup.
pub const MAX_SETTINGS: usize = 32;

/// Longest setting name. PostgreSQL's GUC names (including dotted extension
/// ones) are well inside this.
pub const MAX_SETTING_NAME_LEN: usize = 63;

/// Most hosts one target may name (`pg.MAX_HOSTS`).
pub const MAX_HOSTS: usize = pg.MAX_HOSTS;

/// Largest password or service file read. Both are a few lines (64 KiB is a
/// thousand password-file entries); anything past this is refused unread.
pub const MAX_CONN_FILE_BYTES: usize = 64 * 1024;

/// libpq's default Unix-socket directory: a socket host in it matches the
/// password-file host `localhost`.
const DEFAULT_SOCKET_DIR = "/tmp";

const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT: u16 = 5432;

/// Every parameter name this parser honours, for refusal messages and for the
/// Python helper that merges parameters into a URL (`_dsn_parameters`).
pub const SUPPORTED_PARAMETERS = [_][]const u8{
    "host",                      "port",                     "user",                     "password",
    "dbname",                    "options",                  "search_path",              "application_name",
    "fallback_application_name", "sslmode",                  "sslnegotiation",           "sslrootcert",
    "sslcert",                   "sslkey",                   "sslpassword",              "sslsni",
    "sslcertmode",               "ssl_min_protocol_version", "ssl_max_protocol_version", "sslcompression",
    "channel_binding",           "gssencmode",               "target_session_attrs",     "load_balance_hosts",
    "service",                   "servicefile",              "passfile",                 "hostaddr",
    "sslcrl",                    "sslcrldir",                "krbsrvname",               "gsslib",
    "gssdelegation",
};

/// Parameters libpq knows that this driver refuses, each with why.
// bounded: a constant table written out here, read only by name lookup.
const REFUSED_PARAMETERS = [_]struct { []const u8, []const u8 }{
    .{ "connect_timeout", "is not read from the URL: the connect budget is the platform's CONNECT_TIMEOUT_MS setting (env HYPER_CONNECT_TIMEOUT_MS)" },
    .{ "keepalives", "is not read from the URL: TCP keepalive is the platform's DB_TCP_KEEPALIVE setting (env HYPER_DB_TCP_KEEPALIVE)" },
    .{ "keepalives_idle", "is not read from the URL: it is the platform's DB_TCP_KEEPALIVE_IDLE_SECONDS setting (env HYPER_DB_TCP_KEEPALIVE_IDLE_SECONDS)" },
    .{ "keepalives_interval", "is not read from the URL: it is the platform's DB_TCP_KEEPALIVE_INTERVAL_SECONDS setting (env HYPER_DB_TCP_KEEPALIVE_INTERVAL_SECONDS)" },
    .{ "keepalives_count", "is not read from the URL: it is the platform's DB_TCP_KEEPALIVE_COUNT setting (env HYPER_DB_TCP_KEEPALIVE_COUNT)" },
    .{ "tcp_user_timeout", "is not read from the URL: it is the platform's DB_TCP_USER_TIMEOUT_MS setting (env HYPER_DB_TCP_USER_TIMEOUT_MS)" },
    .{ "client_encoding", "is not supported: the driver decodes text as the server reports it" },
    .{ "sslkeylogfile", "is not supported: writing TLS secrets to a file is refused" },
    .{ "requirepeer", "is not supported by this driver" },
    .{ "require_auth", "is not supported by this driver" },
    .{ "replication", "is not supported: a replication connection is not a pool connection" },
    .{ "min_protocol_version", "is not supported: this driver speaks protocol 3.0" },
    .{ "max_protocol_version", "is not supported: this driver speaks protocol 3.0" },
};

/// What a refusal names. The parameter is copied here (bounded) because the
/// buffers it came from are freed before the caller formats the message.
pub const Refusal = struct {
    // bounded: MAX_SETTING_NAME_LEN + 1; `set` clips the name it is given.
    name_buf: [MAX_SETTING_NAME_LEN + 1]u8 = undefined,
    name_len: usize = 0,
    reason: []const u8 = "",

    pub fn name(self: *const Refusal) []const u8 {
        return self.name_buf[0..self.name_len];
    }

    fn set(self: *Refusal, param: []const u8, reason: []const u8) void {
        // bounded: the copy is clipped to the fixed buffer; a name longer than
        // any real parameter is still recognisable from its first 64 bytes.
        const n = @min(param.len, self.name_buf.len);
        @memcpy(self.name_buf[0..n], param[0..n]);
        self.name_len = n;
        self.reason = reason;
    }
};

/// `InvalidUrl`: the string is not a URL at all. `Refused`: it is one, and
/// `Refusal` names the part of it that is refused and why.
pub const Error = error{ InvalidUrl, Refused, OutOfMemory };

/// What the caller supplies beside the URL.
pub const Explicit = struct {
    /// The caller's own schema argument; wins over anything on the URL.
    search_path: ?[]const u8 = null,
    /// The caller's statement timeout in ms; 0 = the caller set none.
    statement_timeout_ms: u32 = 0,
};

/// A parsed connection target. Every slice is owned by `arena`.
pub const Target = struct {
    arena: std.heap.ArenaAllocator,
    /// Every host, in the order given; at least one.
    hosts: []pg.Host,
    /// `hosts[0]`, for messages.
    host: []const u8,
    port: u16,
    username: []const u8,
    password: ?[]const u8,
    database: []const u8,
    /// Startup parameters: `timezone`, plus every setting the URL and the
    /// explicit arguments named. Keys are lower-case setting names.
    params: std.StringHashMap([]const u8),
    tls: tls.Config,
    gss: gss.Config,
    target_session_attrs: pg.SessionAttrs,
    load_balance_hosts: pg.LoadBalance,
    /// The service section the target came from, when it named one.
    service: ?[]const u8,
    /// The password file read for the hosts' passwords, when one was.
    passfile: ?[]const u8,

    pub fn deinit(self: *Target) void {
        self.params.deinit();
        self.arena.deinit();
    }

    pub fn searchPath(self: *const Target) ?[]const u8 {
        return self.params.get("search_path");
    }
};

/// One `name=value` the target carries, and where it came from.
const Pair = struct {
    key: []const u8,
    value: []const u8,
    from_service: bool = false,
};

/// Everything the parameters say, before it is checked as a whole.
const Builder = struct {
    host_text: ?[]const u8 = null,
    port_text: ?[]const u8 = null,
    hostaddr_text: ?[]const u8 = null,
    /// The authority's hosts and ports, comma lists as libpq would read them.
    authority_hosts: ?[]const u8 = null,
    authority_ports: ?[]const u8 = null,
    username: ?[]const u8 = null,
    password: ?[]const u8 = null,
    database: ?[]const u8 = null,
    schema_query: ?[]const u8 = null,
    schema_options: ?[]const u8 = null,
    application_name: ?[]const u8 = null,
    fallback_application_name: ?[]const u8 = null,
    tls: tls.Config = .{ .mode = .prefer },
    gss: gss.Config = .{},
    sslmode_given: bool = false,
    target_session_attrs: pg.SessionAttrs = .any,
    load_balance_hosts: pg.LoadBalance = .disable,
    service: ?[]const u8 = null,
    servicefile: ?[]const u8 = null,
    passfile: ?[]const u8 = null,
};

/// Parse `url`. On `error.Refused`, `refusal` names the parameter and why.
pub fn parse(
    gpa: std.mem.Allocator,
    url: []const u8,
    explicit: Explicit,
    default_user: []const u8,
    refusal: *Refusal,
) Error!Target {
    var arena = std.heap.ArenaAllocator.init(gpa);
    errdefer arena.deinit();
    const a = arena.allocator();

    var params = std.StringHashMap([]const u8).init(gpa);
    errdefer params.deinit();

    const parts = splitUrl(url) orelse {
        refusal.set("url", "is not a URL of the form postgresql://user:password@host:port/database");
        return error.InvalidUrl;
    };
    if (!std.mem.eql(u8, parts.scheme, "postgresql") and !std.mem.eql(u8, parts.scheme, "postgres")) {
        refusal.set(parts.scheme, "is not a PostgreSQL URL scheme (postgresql:// or postgres://)");
        return error.Refused;
    }
    if (parts.has_fragment) {
        refusal.set("#fragment", "is not part of a connection URL; a '#' in a password must be percent-encoded as %23");
        return error.Refused;
    }

    var b: Builder = .{};
    try readAuthority(a, parts.authority, &b, refusal);
    if (parts.path.len > 1) b.database = try decodeComponent(a, "dbname", parts.path[1..], refusal);

    // The query string's pairs, decoded, each name at most once.
    var pairs: std.ArrayList(Pair) = .empty;
    if (parts.query) |q| {
        var it = std.mem.splitScalar(u8, q, '&');
        // bounded: one iteration per `&`-separated piece of a string the
        // caller holds; each piece is decoded into the arena.
        while (it.next()) |piece| {
            if (piece.len == 0) continue;
            const eq = std.mem.findScalar(u8, piece, '=') orelse {
                refusal.set(piece, "has no value; a connection URL parameter is name=value");
                return error.Refused;
            };
            const key = try decodeComponent(a, piece[0..eq], piece[0..eq], refusal);
            const value = try decodeComponent(a, key, piece[eq + 1 ..], refusal);
            for (pairs.items) |seen| if (std.mem.eql(u8, seen.key, key)) {
                refusal.set(key, "appears more than once in the connection URL");
                return error.Refused;
            };
            try pairs.append(a, .{ .key = key, .value = value });
        }
    }

    // A service section supplies what the URL does not set.
    for (pairs.items) |pair| {
        if (std.mem.eql(u8, pair.key, "service")) b.service = pair.value;
        if (std.mem.eql(u8, pair.key, "servicefile")) b.servicefile = pair.value;
    }
    if (b.service) |name| try mergeService(a, name, b.servicefile, &b, &pairs, refusal);

    try putSetting(&params, "timezone", "UTC", refusal);
    if (explicit.statement_timeout_ms > 0) {
        const text = try a.print("{d}", .{explicit.statement_timeout_ms});
        try putSetting(&params, "statement_timeout", text, refusal);
    }
    for (pairs.items) |pair| try applyParam(a, &params, &b, pair, refusal);

    if (b.application_name orelse b.fallback_application_name) |name| {
        try putSetting(&params, "application_name", name, refusal);
    }

    // The schema, by the precedence stated at the top of this file.
    const chosen: ?[]const u8 = blk: {
        if (explicit.search_path) |sp| if (sp.len > 0) break :blk sp;
        if (b.schema_query) |sp| break :blk sp;
        break :blk b.schema_options;
    };
    if (chosen) |sp| {
        if (sp.len > MAX_SEARCH_PATH_LEN) {
            refusal.set("search_path", "is longer than the 512 bytes this driver will send");
            return error.Refused;
        }
        if (sp.len > 0) {
            const owned = try a.dupe(u8, sp);
            try params.put("search_path", owned);
        }
    }

    try checkTlsCombination(&b, refusal);

    const username = b.username orelse try a.dupe(u8, default_user);
    const database = b.database orelse try a.dupe(u8, "postgres");
    const hosts = try buildHosts(a, &b, refusal);

    // An empty password is no password (libpq: the password file is read for
    // it, and an empty one is never what authenticates). Carried as "" it
    // outranked the password file's entry at connect (`conn.connectHost` takes
    // a host's file password only when the target's is null).
    const password: ?[]const u8 = if (b.password) |p| (if (p.len > 0) p else null) else null;
    var passfile_used: ?[]const u8 = null;
    if (password == null) {
        passfile_used = try fillFromPassfile(a, b.passfile, hosts, database, username, refusal);
    }

    return .{
        .arena = arena,
        .hosts = hosts,
        .host = hosts[0].host,
        .port = hosts[0].port,
        .username = username,
        .password = password,
        .database = database,
        .params = params,
        .tls = b.tls,
        .gss = b.gss,
        .target_session_attrs = b.target_session_attrs,
        .load_balance_hosts = b.load_balance_hosts,
        .service = b.service,
        .passfile = passfile_used,
    };
}

const UrlParts = struct {
    scheme: []const u8,
    authority: []const u8,
    path: []const u8,
    query: ?[]const u8,
    has_fragment: bool,
};

/// `scheme://authority/path?query#fragment`, split by hand: the authority may
/// list several `host:port` (libpq's multi-host URL), which no single-host URL
/// parser reads.
fn splitUrl(url: []const u8) ?UrlParts {
    const sep = std.mem.find(u8, url, "://") orelse return null;
    const scheme = url[0..sep];
    if (scheme.len == 0) return null;
    for (scheme) |ch| if (!(std.ascii.isAlphanumeric(ch) or ch == '+' or ch == '-' or ch == '.')) return null;
    var rest = url[sep + 3 ..];
    var has_fragment = false;
    if (std.mem.findScalar(u8, rest, '#')) |h| {
        has_fragment = true;
        rest = rest[0..h];
    }
    for (rest) |ch| if (ch <= ' ' or ch == 0x7f) return null;
    const auth_end = std.mem.findAny(u8, rest, "/?") orelse rest.len;
    const authority = rest[0..auth_end];
    const after = rest[auth_end..];
    const q = std.mem.findScalar(u8, after, '?');
    return .{
        .scheme = scheme,
        .authority = authority,
        .path = if (q) |i| after[0..i] else after,
        .query = if (q) |i| after[i + 1 ..] else null,
        .has_fragment = has_fragment,
    };
}

/// `[user[:password]@]host[:port][,host[:port]...]`.
fn readAuthority(a: std.mem.Allocator, authority: []const u8, b: *Builder, refusal: *Refusal) Error!void {
    var hostlist = authority;
    if (std.mem.findScalarLast(u8, authority, '@')) |at| {
        const userinfo = authority[0..at];
        hostlist = authority[at + 1 ..];
        if (std.mem.findScalar(u8, userinfo, ':')) |colon| {
            const user = try decodeComponent(a, "user", userinfo[0..colon], refusal);
            if (user.len > 0) b.username = user;
            // libpq stores neither an empty user nor an empty password from
            // the authority: `u:@h` names no password, so a service section
            // and the password file still supply one.
            const password = try decodeComponent(a, "password", userinfo[colon + 1 ..], refusal);
            if (password.len > 0) b.password = password;
        } else {
            const user = try decodeComponent(a, "user", userinfo, refusal);
            if (user.len > 0) b.username = user;
        }
    }
    if (hostlist.len == 0) return;

    var hosts: std.ArrayList(u8) = .empty;
    var ports: std.ArrayList(u8) = .empty;
    var any_port = false;
    var any_host = false;
    var it = std.mem.splitScalar(u8, hostlist, ',');
    var first = true;
    // bounded: one iteration per comma-separated entry of the authority.
    while (it.next()) |entry| {
        if (!first) {
            try hosts.append(a, ',');
            try ports.append(a, ',');
        }
        first = false;
        var host_part = entry;
        var port_part: []const u8 = "";
        if (entry.len > 0 and entry[0] == '[') {
            const close = std.mem.findScalar(u8, entry, ']') orelse {
                refusal.set("host", "has an IPv6 address with no closing ']'");
                return error.Refused;
            };
            host_part = entry[1..close];
            const tail = entry[close + 1 ..];
            if (tail.len > 0) {
                if (tail[0] != ':') {
                    refusal.set("host", "has text after an IPv6 address that is not :port");
                    return error.Refused;
                }
                port_part = tail[1..];
            }
        } else if (std.mem.findScalarLast(u8, entry, ':')) |colon| {
            host_part = entry[0..colon];
            port_part = entry[colon + 1 ..];
        }
        const decoded = try decodeComponent(a, "host", host_part, refusal);
        if (decoded.len > 0) any_host = true;
        try hosts.appendSlice(a, decoded);
        if (port_part.len > 0) {
            _ = try parsePort(port_part, refusal);
            any_port = true;
            try ports.appendSlice(a, port_part);
        }
    }
    if (any_host) b.authority_hosts = hosts.items;
    if (any_port) b.authority_ports = ports.items;
}

fn parsePort(text: []const u8, refusal: *Refusal) Error!u16 {
    const p = std.fmt.parseInt(u16, text, 10) catch {
        refusal.set("port", "is not a TCP port number");
        return error.Refused;
    };
    if (p == 0) {
        refusal.set("port", "is not a TCP port number");
        return error.Refused;
    }
    return p;
}

/// Percent-decode one URL component into the arena. `what` names it in a
/// refusal. A malformed escape and an encoded NUL are both refused: the first
/// cannot be read, and the second would end the value early inside a startup
/// packet whose fields are NUL-terminated.
fn decodeComponent(a: std.mem.Allocator, what: []const u8, text: []const u8, refusal: *Refusal) Error![]const u8 {
    const out = try a.alloc(u8, text.len);
    var o: usize = 0;
    var i: usize = 0;
    // bounded: `out` is as long as `text` and a decoded component is never
    // longer than its encoding; every read of `text[i + 1]` / `text[i + 2]` is
    // behind the `i + 2 < text.len` test.
    while (i < text.len) {
        const ch = text[i];
        if (ch == '%') {
            if (i + 2 >= text.len) {
                refusal.set(what, "has a malformed percent-escape");
                return error.Refused;
            }
            const hi = std.fmt.charToDigit(text[i + 1], 16) catch {
                refusal.set(what, "has a malformed percent-escape");
                return error.Refused;
            };
            const lo = std.fmt.charToDigit(text[i + 2], 16) catch {
                refusal.set(what, "has a malformed percent-escape");
                return error.Refused;
            };
            const byte: u8 = (hi << 4) | lo;
            if (byte == 0) {
                refusal.set(what, "contains an encoded NUL byte (%00)");
                return error.Refused;
            }
            out[o] = byte;
            o += 1;
            i += 3;
            continue;
        }
        out[o] = ch;
        o += 1;
        i += 1;
    }
    return out[0..o];
}

fn isKey(key: []const u8, name: []const u8) bool {
    return std.mem.eql(u8, key, name);
}

fn parseBoolFlag(key: []const u8, value: []const u8, refusal: *Refusal) Error!bool {
    if (isKey(value, "1")) return true;
    if (isKey(value, "0")) return false;
    refusal.set(key, "is 0 or 1");
    return error.Refused;
}

/// One `name=value` of the target (from the query string or the service file).
fn applyParam(
    a: std.mem.Allocator,
    params: *std.StringHashMap([]const u8),
    b: *Builder,
    pair: Pair,
    refusal: *Refusal,
) Error!void {
    const key = pair.key;
    const value = pair.value;
    if (isKey(key, "options")) return applyOptions(a, params, value, b, refusal);
    if (isKey(key, "search_path")) {
        b.schema_query = value;
        return;
    }
    if (isKey(key, "application_name")) {
        b.application_name = value;
        return;
    }
    if (isKey(key, "fallback_application_name")) {
        b.fallback_application_name = value;
        return;
    }
    if (isKey(key, "user")) return mergeAddress(&b.username, key, value, refusal);
    if (isKey(key, "password")) return mergeAddress(&b.password, key, value, refusal);
    if (isKey(key, "dbname")) return mergeAddress(&b.database, key, value, refusal);
    if (isKey(key, "host")) {
        if (b.authority_hosts) |existing| if (!std.mem.eql(u8, existing, value)) {
            refusal.set("host", "contradicts the hosts in the URL's authority");
            return error.Refused;
        };
        b.host_text = value;
        return;
    }
    if (isKey(key, "port")) {
        var it = std.mem.splitScalar(u8, value, ',');
        // bounded: one iteration per comma-separated port.
        while (it.next()) |p| if (p.len > 0) {
            _ = try parsePort(p, refusal);
        };
        if (b.authority_ports) |existing| if (!std.mem.eql(u8, existing, value)) {
            refusal.set("port", "contradicts the port in the URL's authority");
            return error.Refused;
        };
        b.port_text = value;
        return;
    }
    if (isKey(key, "sslmode")) {
        b.tls.mode = tls.SslMode.parse(value) orelse {
            refusal.set("sslmode", "is not one of disable, allow, prefer, require, verify-ca, verify-full");
            return error.Refused;
        };
        b.sslmode_given = true;
        return;
    }
    if (isKey(key, "sslnegotiation")) {
        if (isKey(value, "postgres")) b.tls.negotiation = .postgres else if (isKey(value, "direct")) b.tls.negotiation = .direct else {
            refusal.set("sslnegotiation", "is not one of postgres, direct");
            return error.Refused;
        }
        return;
    }
    if (isKey(key, "hostaddr")) {
        b.hostaddr_text = value;
        return;
    }
    if (isKey(key, "sslrootcert")) return setPath(&b.tls.rootcert, key, value, refusal);
    if (isKey(key, "sslcrl")) return setPath(&b.tls.crl, key, value, refusal);
    if (isKey(key, "sslcrldir")) return setPath(&b.tls.crldir, key, value, refusal);
    if (isKey(key, "sslcert")) return setPath(&b.tls.cert, key, value, refusal);
    if (isKey(key, "sslkey")) return setPath(&b.tls.key, key, value, refusal);
    if (isKey(key, "sslpassword")) {
        b.tls.password = value;
        return;
    }
    if (isKey(key, "sslsni")) {
        b.tls.sni = try parseBoolFlag(key, value, refusal);
        return;
    }
    if (isKey(key, "sslcompression")) {
        if (try parseBoolFlag(key, value, refusal)) {
            refusal.set(key, "asks for TLS compression, which this driver never uses (it is a known attack surface)");
            return error.Refused;
        }
        return;
    }
    if (isKey(key, "sslcertmode")) {
        if (isKey(value, "allow")) b.tls.cert_mode = .allow else if (isKey(value, "disable")) b.tls.cert_mode = .disable else if (isKey(value, "require")) {
            refusal.set(key, "require is not supported: this driver cannot tell whether the server asked for a certificate");
            return error.Refused;
        } else {
            refusal.set(key, "is not one of disable, allow");
            return error.Refused;
        }
        return;
    }
    if (isKey(key, "ssl_min_protocol_version") or isKey(key, "ssl_max_protocol_version")) {
        const v = tls.ProtocolVersion.parse(value) orelse {
            refusal.set(key, "is not one of TLSv1, TLSv1.1, TLSv1.2, TLSv1.3");
            return error.Refused;
        };
        if (isKey(key, "ssl_min_protocol_version")) b.tls.min_protocol = v else b.tls.max_protocol = v;
        return;
    }
    if (isKey(key, "channel_binding")) {
        if (isKey(value, "disable")) b.tls.channel_binding = .disable else if (isKey(value, "prefer")) b.tls.channel_binding = .prefer else if (isKey(value, "require")) b.tls.channel_binding = .require else {
            refusal.set(key, "is not one of disable, prefer, require");
            return error.Refused;
        }
        return;
    }
    if (isKey(key, "gssencmode")) {
        b.gss.enc_mode = gss.EncMode.parse(value) orelse {
            refusal.set(key, "is not one of disable, prefer, require");
            return error.Refused;
        };
        return;
    }
    if (isKey(key, "krbsrvname")) {
        if (value.len == 0 or value.len > gss.MAX_SRVNAME_LEN) {
            refusal.set(key, "is empty or longer than 63 bytes; a Kerberos service name is a short word such as postgres");
            return error.Refused;
        }
        if (std.mem.findScalar(u8, value, '@') != null or std.mem.findScalar(u8, value, '/') != null) {
            refusal.set(key, "contains '@' or '/'; it is the service part of the principal, which the driver completes as krbsrvname@host");
            return error.Refused;
        }
        b.gss.srvname = value;
        return;
    }
    if (isKey(key, "gsslib")) {
        // libpq: the GSS library on Windows, where SSPI is the other choice;
        // empty is the default.
        if (value.len == 0 or isKey(value, "gssapi")) return;
        if (isKey(value, "sspi")) {
            refusal.set(key, "is sspi, Windows's SSPI library, which this driver does not have: use gssapi");
            return error.Refused;
        }
        refusal.set(key, "is not gssapi");
        return error.Refused;
    }
    if (isKey(key, "gssdelegation")) {
        b.gss.delegation = try parseBoolFlag(key, value, refusal);
        return;
    }
    if (isKey(key, "target_session_attrs")) {
        b.target_session_attrs = pg.SessionAttrs.parse(value) orelse {
            refusal.set(key, "is not one of any, read-write, read-only, primary, standby, prefer-standby");
            return error.Refused;
        };
        return;
    }
    if (isKey(key, "load_balance_hosts")) {
        if (isKey(value, "disable")) b.load_balance_hosts = .disable else if (isKey(value, "random")) b.load_balance_hosts = .random else {
            refusal.set(key, "is not one of disable, random");
            return error.Refused;
        }
        return;
    }
    if (isKey(key, "service")) {
        if (pair.from_service) {
            refusal.set(key, "is set inside a service file section; nested service specifications are not supported");
            return error.Refused;
        }
        return; // read before the parameters were applied
    }
    if (isKey(key, "servicefile")) {
        if (pair.from_service) {
            refusal.set(key, "is set inside a service file section, where it cannot change which file was read");
            return error.Refused;
        }
        return;
    }
    if (isKey(key, "passfile")) return setPath(&b.passfile, key, value, refusal);
    for (REFUSED_PARAMETERS) |entry| if (isKey(key, entry[0])) {
        refusal.set(key, entry[1]);
        return error.Refused;
    };
    refusal.set(key, if (pair.from_service)
        "is set in the service file and is not a connection parameter this driver supports (see SUPPORTED_PARAMETERS in zig/src/dsn.zig, or hyperdjango.connparams.SUPPORTED_PARAMETERS)"
    else
        "is not a connection parameter this driver supports (see SUPPORTED_PARAMETERS in zig/src/dsn.zig, or hyperdjango.connparams.SUPPORTED_PARAMETERS)");
    return error.Refused;
}

fn setPath(slot: *?[]const u8, key: []const u8, value: []const u8, refusal: *Refusal) Error!void {
    if (value.len == 0) {
        refusal.set(key, "names an empty path");
        return error.Refused;
    }
    if (value.len >= std.Io.Dir.max_path_bytes) {
        refusal.set(key, "names a path longer than the platform's PATH_MAX");
        return error.Refused;
    }
    slot.* = value;
}

fn mergeAddress(slot: *?[]const u8, key: []const u8, value: []const u8, refusal: *Refusal) Error!void {
    if (slot.*) |existing| {
        if (!std.mem.eql(u8, existing, value)) {
            refusal.set(key, "contradicts the same part of the URL's authority");
            return error.Refused;
        }
        return;
    }
    slot.* = value;
}

/// libpq's rules for TLS parameters that are only meaningful together.
fn checkTlsCombination(b: *Builder, refusal: *Refusal) Error!void {
    const is_system = if (b.tls.rootcert) |r| std.mem.eql(u8, r, "system") else false;
    if (is_system) {
        // libpq: sslrootcert=system with no sslmode means verify-full, and a
        // weaker sslmode beside it is refused.
        if (!b.sslmode_given) b.tls.mode = .verify_full;
        if (b.tls.mode != .verify_full) {
            refusal.set("sslrootcert", "is system, which needs sslmode=verify-full (a weaker sslmode would accept any certificate the system trusts for any host)");
            return error.Refused;
        }
    }
    if (b.tls.negotiation == .direct and !b.tls.mode.requiresTls()) {
        refusal.set("sslnegotiation", "is direct, which needs sslmode=require, verify-ca or verify-full (direct TLS has no clear-text fallback)");
        return error.Refused;
    }
    if (b.tls.channel_binding == .require and b.tls.mode == .disable) {
        refusal.set("channel_binding", "is require, and sslmode=disable never opens the TLS session it binds to");
        return error.Refused;
    }
    if (b.tls.channel_binding == .require and b.gss.enc_mode == .require) {
        refusal.set("gssencmode", "is require, and channel_binding=require needs a TLS session, which a GSS-encrypted connection never has");
        return error.Refused;
    }
    if (b.tls.max_protocol) |max| if (@backingInt(max) < @backingInt(b.tls.min_protocol)) {
        refusal.set("ssl_max_protocol_version", "is below ssl_min_protocol_version");
        return error.Refused;
    };
}

/// Is `text` a numeric address getaddrinfo's AI_NUMERICHOST may take: an
/// IPv4 dotted quad, or an IPv6 literal (hex digits, colons, an embedded
/// dotted quad, and a `%zone`)? The connect parses it for real and never
/// looks it up; this refuses, by name, what could never be one.
fn isNumericAddress(text: []const u8) bool {
    if (text.len == 0 or text.len > 255) return false;
    if (std.mem.findScalar(u8, text, ':') == null) {
        var parts = std.mem.splitScalar(u8, text, '.');
        var n: usize = 0;
        // bounded: one iteration per dot-separated piece; past four is refused.
        while (parts.next()) |part| : (n += 1) {
            if (n >= 4 or part.len == 0 or part.len > 3) return false;
            const v = std.fmt.parseInt(u16, part, 10) catch return false;
            if (v > 255) return false;
        }
        return n == 4;
    }
    const zone = std.mem.findScalar(u8, text, '%');
    const addr = text[0 .. zone orelse text.len];
    if (std.mem.findNone(u8, addr, "0123456789abcdefABCDEF:.") != null) return false;
    if (zone) |z| {
        const name = text[z + 1 ..];
        if (name.len == 0 or std.mem.findNone(u8, name, "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-.") != null) return false;
    }
    return true;
}

/// The host list, with a port each, from `host`/`port` (or the authority),
/// and `hostaddr` paired with it entry by entry (libpq's `connectOptions2`).
fn buildHosts(a: std.mem.Allocator, b: *Builder, refusal: *Refusal) Error![]pg.Host {
    const host_text = b.host_text orelse b.authority_hosts orelse "";
    const port_text = b.port_text orelse b.authority_ports orelse "";
    const hostaddr_text = b.hostaddr_text orelse "";
    const names_count = if (host_text.len == 0) 1 else std.mem.count(u8, host_text, ",") + 1;
    const addr_count = if (hostaddr_text.len == 0) 0 else std.mem.count(u8, hostaddr_text, ",") + 1;
    // With hostaddr the list is as long as it is, and a host list beside it
    // must be exactly as long (libpq: "could not match N host names to M
    // hostaddr values").
    const host_count = if (addr_count > 0) addr_count else names_count;
    const port_count = if (port_text.len == 0) 0 else std.mem.count(u8, port_text, ",") + 1;
    if (host_count > MAX_HOSTS) {
        refusal.set(if (addr_count > 0) "hostaddr" else "host", "lists more than the 64 hosts one connection target may name");
        return error.Refused;
    }
    if (addr_count > 0 and host_text.len > 0 and names_count != addr_count) {
        refusal.set("hostaddr", "lists a number of addresses that is not the number of host names (give one hostaddr per host, or no host)");
        return error.Refused;
    }
    if (port_count > 1 and port_count != host_count) {
        refusal.set("port", "lists a number of ports that is neither one nor one per host");
        return error.Refused;
    }
    const hosts = try a.alloc(pg.Host, host_count);
    var single_port: ?u16 = null;
    if (port_count == 1) single_port = try parsePort(port_text, refusal);
    var hit = std.mem.splitScalar(u8, host_text, ',');
    var pit = std.mem.splitScalar(u8, port_text, ',');
    var ait = std.mem.splitScalar(u8, hostaddr_text, ',');
    for (hosts) |*h| {
        const name = hit.next() orelse "";
        const addr_entry = if (addr_count > 0) ait.next() orelse "" else "";
        const port_entry = if (port_count > 1) pit.next() orelse "" else "";
        const port: u16 = if (single_port) |p| p else if (port_entry.len > 0) try parsePort(port_entry, refusal) else DEFAULT_PORT;
        if (name.len > 255) {
            refusal.set("host", "names a host longer than 255 bytes");
            return error.Refused;
        }
        if (name.len > 0 and name[0] == '/' and name.len + ".s.PGSQL.65535".len + 1 > pg.stream.UNIX_PATH_MAX) {
            refusal.set("host", "names a socket directory too long for a Unix-domain socket path");
            return error.Refused;
        }
        if (addr_entry.len > 0) {
            if (!isNumericAddress(addr_entry)) {
                refusal.set("hostaddr", "names an entry that is not a numeric IPv4 or IPv6 address (hostaddr is never looked up; give a name as host)");
                return error.Refused;
            }
            // The name stays what the URL said, possibly nothing: it is what
            // TLS verifies and the password file is matched by.
            h.* = .{ .host = name, .port = port, .hostaddr = addr_entry };
            continue;
        }
        h.* = .{ .host = if (name.len == 0) DEFAULT_HOST else name, .port = port };
    }
    return hosts;
}

// ── connection service file ─────────────────────────────────────────────────

/// Add the section `name` of the service file to `pairs`, for every key the
/// URL does not set (the URL wins), the authority counting as setting the
/// address keys it carries.
fn mergeService(
    a: std.mem.Allocator,
    name: []const u8,
    servicefile: ?[]const u8,
    b: *const Builder,
    pairs: *std.ArrayList(Pair),
    refusal: *Refusal,
) Error!void {
    // The user file first: `servicefile`, else $PGSERVICEFILE, else
    // ~/.pg_service.conf. A file the caller NAMED must exist.
    const named_user_file = servicefile orelse fileio.env("PGSERVICEFILE");
    const user_file: ?[:0]const u8 = if (named_user_file) |f|
        try a.dupeSentinel(u8, f, 0)
    else if (fileio.homeDir()) |h|
        try fileio.joinZ(a, &.{ h, "/.pg_service.conf" })
    else
        null;
    var section: ?[]const Pair = null;
    if (user_file) |path| {
        section = try readServiceSection(a, path, name, named_user_file != null, refusal);
    }
    if (section == null) if (fileio.env("PGSYSCONFDIR")) |dir| {
        const path = try fileio.joinZ(a, &.{ dir, "/pg_service.conf" });
        section = try readServiceSection(a, path, name, false, refusal);
    };
    const found = section orelse {
        refusal.set("service", "names a service with no section in the service files read (servicefile, $PGSERVICEFILE or ~/.pg_service.conf, then $PGSYSCONFDIR/pg_service.conf)");
        return error.Refused;
    };
    for (found) |entry| {
        var set_by_url = false;
        for (pairs.items) |p| if (std.mem.eql(u8, p.key, entry.key)) {
            set_by_url = true;
        };
        if (isKey(entry.key, "host") and b.authority_hosts != null) set_by_url = true;
        if (isKey(entry.key, "port") and b.authority_ports != null) set_by_url = true;
        if (isKey(entry.key, "user") and b.username != null) set_by_url = true;
        if (isKey(entry.key, "password") and b.password != null) set_by_url = true;
        if (isKey(entry.key, "dbname") and b.database != null) set_by_url = true;
        if (!set_by_url) try pairs.append(a, entry);
    }
}

/// The `[name]` section of the service file at `path`, null when the file
/// (unless `must_exist`) or the section is absent.
fn readServiceSection(a: std.mem.Allocator, path: [:0]const u8, name: []const u8, must_exist: bool, refusal: *Refusal) Error!?[]const Pair {
    const contents = fileio.readSmall(a, path, MAX_CONN_FILE_BYTES) catch |err| switch (err) {
        error.FileNotFound => {
            if (!must_exist) return null;
            refusal.set("servicefile", "names a service file that does not exist");
            return error.Refused;
        },
        error.FileTooLarge => {
            refusal.set("servicefile", "names a service file larger than the 64 KiB this driver reads");
            return error.Refused;
        },
        error.OutOfMemory => return error.OutOfMemory,
        else => {
            refusal.set("servicefile", "names a service file that cannot be read");
            return error.Refused;
        },
    };
    return parseServiceSection(a, contents.data, name, refusal);
}

/// libpq's service file: `[name]` headers, `key=value` lines, `#` comments,
/// blank lines. Keys and values are trimmed of surrounding whitespace.
pub fn parseServiceSection(a: std.mem.Allocator, text: []const u8, name: []const u8, refusal: *Refusal) Error!?[]const Pair {
    var out: std.ArrayList(Pair) = .empty;
    var in_section = false;
    var found = false;
    var lines = std.mem.splitScalar(u8, text, '\n');
    // bounded: one iteration per line of a file read under MAX_CONN_FILE_BYTES.
    while (lines.next()) |raw| {
        const line = std.mem.trim(u8, raw, " \t\r");
        if (line.len == 0 or line[0] == '#') continue;
        if (line[0] == '[') {
            if (line[line.len - 1] != ']') {
                refusal.set("service", "file has a section header with no closing ']'");
                return error.Refused;
            }
            if (in_section) break; // the section ended; first match wins
            in_section = std.mem.eql(u8, line[1 .. line.len - 1], name);
            if (in_section) found = true;
            continue;
        }
        if (!in_section) continue;
        const eq = std.mem.findScalar(u8, line, '=') orelse {
            refusal.set("service", "file has a line in the section that is not key=value");
            return error.Refused;
        };
        const key = std.mem.trim(u8, line[0..eq], " \t");
        const value = std.mem.trim(u8, line[eq + 1 ..], " \t");
        for (out.items) |seen| if (std.mem.eql(u8, seen.key, key)) {
            refusal.set(key, "appears more than once in the service file section");
            return error.Refused;
        };
        try out.append(a, .{ .key = try a.dupe(u8, key), .value = try a.dupe(u8, value), .from_service = true });
    }
    return if (found) out.items else null;
}

// ── password file ───────────────────────────────────────────────────────────

/// Fill each host's password from the password file when the target named
/// none. Returns the path read, or null when there was no file to read.
fn fillFromPassfile(a: std.mem.Allocator, passfile: ?[]const u8, hosts: []pg.Host, database: []const u8, username: []const u8, refusal: *Refusal) Error!?[]const u8 {
    const named = passfile orelse fileio.env("PGPASSFILE");
    const path: [:0]const u8 = if (named) |p|
        try a.dupeSentinel(u8, p, 0)
    else if (fileio.homeDir()) |h|
        try fileio.joinZ(a, &.{ h, "/.pgpass" })
    else
        return null;
    const contents = fileio.readSmall(a, path, MAX_CONN_FILE_BYTES) catch |err| switch (err) {
        error.FileNotFound => {
            if (named == null) return null;
            refusal.set("passfile", "names a password file that does not exist");
            return error.Refused;
        },
        error.FileTooLarge => {
            refusal.set("passfile", "names a password file larger than the 64 KiB this driver reads");
            return error.Refused;
        },
        error.NotARegularFile => {
            refusal.set("passfile", "names a password file that is not a plain file");
            return error.Refused;
        },
        error.OutOfMemory => return error.OutOfMemory,
        else => {
            refusal.set("passfile", "names a password file that cannot be read");
            return error.Refused;
        },
    };
    if (contents.info.groupOrWorldAccess()) {
        refusal.set("passfile", "has group or world access; permissions should be u=rw (0600) or less (libpq ignores such a file with a warning; this driver refuses it, so the authentication failure that would follow is not left to explain itself)");
        return error.Refused;
    }
    for (hosts) |*h| {
        // libpq: the host name is the key, the hostaddr when there is none.
        const key_host = if (h.host.len == 0) (h.hostaddr orelse DEFAULT_HOST) else h.host;
        const match_host = if (key_host[0] == '/')
            (if (std.mem.eql(u8, std.mem.trimEnd(u8, key_host, "/"), DEFAULT_SOCKET_DIR)) "localhost" else key_host)
        else
            key_host;
        // bounded: a u16 in decimal is at most five characters.
        var port_buf: [5]u8 = undefined;
        // unreachable: a u16 in decimal is at most five characters, the size
        // of the buffer it is printed into.
        const port_text = std.mem.print(&port_buf, "{d}", .{h.port}) catch unreachable;
        h.passfile_password = try lookupPassword(a, contents.data, match_host, port_text, database, username);
    }
    return path;
}

/// The password the `.pgpass` text holds for this host/port/database/user,
/// libpq's matching: the first line whose four fields each match (or are `*`),
/// `\` escaping `:` and `\`, `#` lines comments.
pub fn lookupPassword(a: std.mem.Allocator, text: []const u8, host: []const u8, port: []const u8, database: []const u8, username: []const u8) Error!?[]const u8 {
    var lines = std.mem.splitScalar(u8, text, '\n');
    // bounded: one iteration per line of a file read under MAX_CONN_FILE_BYTES.
    while (lines.next()) |raw| {
        const line = std.mem.trimEnd(u8, raw, "\r");
        if (line.len == 0 or line[0] == '#') continue;
        var fields: [5][]const u8 = undefined;
        var pos: usize = 0;
        var ok = true;
        // bounded: four field reads, each walking the line once.
        for (0..4) |f| {
            const end = fieldEnd(line, pos) orelse {
                ok = false;
                break;
            };
            fields[f] = line[pos..end];
            pos = end + 1;
        }
        if (!ok) continue;
        fields[4] = line[pos..];
        const want = [4][]const u8{ host, port, database, username };
        var matches = true;
        for (want, 0..) |w, f| {
            if (std.mem.eql(u8, fields[f], "*")) continue;
            if (!try fieldEquals(a, fields[f], w)) {
                matches = false;
                break;
            }
        }
        if (!matches) continue;
        return try unescape(a, fields[4]);
    }
    return null;
}

/// The index of the `:` ending the field that starts at `start`, honouring `\`.
fn fieldEnd(line: []const u8, start: usize) ?usize {
    var i = start;
    // bounded: one pass over the line; an escape steps over the next byte, and
    // the index is re-tested before every read.
    while (i < line.len) : (i += 1) {
        if (line[i] == '\\' and i + 1 < line.len) {
            i += 1;
            continue;
        }
        if (line[i] == ':') return i;
    }
    return null;
}

fn unescape(a: std.mem.Allocator, field: []const u8) Error![]const u8 {
    const out = try a.alloc(u8, field.len);
    var o: usize = 0;
    var i: usize = 0;
    // bounded: the output is as long as the field and never longer than it.
    while (i < field.len) : (i += 1) {
        if (field[i] == '\\' and i + 1 < field.len) i += 1;
        out[o] = field[i];
        o += 1;
    }
    return out[0..o];
}

fn fieldEquals(a: std.mem.Allocator, field: []const u8, want: []const u8) Error!bool {
    if (std.mem.findScalar(u8, field, '\\') == null) return std.mem.eql(u8, field, want);
    return std.mem.eql(u8, try unescape(a, field), want);
}

// ── options and settings ────────────────────────────────────────────────────

/// Startup-packet keys that are protocol, not settings. A `-c user=x` turned
/// into a startup parameter would REPLACE the role being authenticated, so
/// these are refused rather than forwarded.
const PROTOCOL_KEYS = [_][]const u8{ "user", "database", "options", "replication" };

/// Split libpq's `options` value into settings.
fn applyOptions(
    a: std.mem.Allocator,
    params: *std.StringHashMap([]const u8),
    value: []const u8,
    b: *Builder,
    refusal: *Refusal,
) Error!void {
    var tokens: std.ArrayList([]const u8) = .empty;
    try splitOptions(a, value, &tokens);
    var i: usize = 0;
    // bounded: one iteration per whitespace-separated token of a value already
    // held in the arena; `-c` consumes the next token and the index is
    // re-tested before it is read.
    while (i < tokens.items.len) : (i += 1) {
        const tok = tokens.items[i];
        const setting: []const u8 = if (std.mem.eql(u8, tok, "-c")) blk: {
            if (i + 1 >= tokens.items.len) {
                refusal.set("options", "ends in -c with no setting after it");
                return error.Refused;
            }
            i += 1;
            break :blk tokens.items[i];
        } else if (std.mem.startsWith(u8, tok, "--"))
            tok[2..]
        else if (std.mem.startsWith(u8, tok, "-c"))
            tok[2..]
        else {
            refusal.set(tok, "is an options switch that is not a -c setting; only settings may ride on a connection URL");
            return error.Refused;
        };
        const eq = std.mem.findScalar(u8, setting, '=') orelse {
            refusal.set(setting, "is an options setting with no =value");
            return error.Refused;
        };
        const raw_name = setting[0..eq];
        const val = setting[eq + 1 ..];
        if (raw_name.len == 0 or raw_name.len > MAX_SETTING_NAME_LEN) {
            refusal.set(if (raw_name.len == 0) "options" else raw_name, "names a setting that is empty or longer than any PostgreSQL setting name");
            return error.Refused;
        }
        // PostgreSQL reads `-` in a switch-given name as `_` and matches
        // setting names case-insensitively; the startup packet is keyed the
        // same way here so duplicates are seen as duplicates.
        const name = try a.alloc(u8, raw_name.len);
        for (raw_name, 0..) |ch, j| {
            const lower = std.ascii.toLower(ch);
            name[j] = if (lower == '-') '_' else lower;
            if (!(std.ascii.isAlphanumeric(lower) or lower == '_' or lower == '-' or lower == '.')) {
                refusal.set(raw_name, "is not a PostgreSQL setting name");
                return error.Refused;
            }
        }
        if (std.mem.eql(u8, name, "search_path")) {
            b.schema_options = val;
            continue;
        }
        try putSetting(params, name, val, refusal);
    }
}

/// libpq/PostgreSQL's split of an `options` value: whitespace separates
/// tokens, a backslash makes the next byte literal.
fn splitOptions(a: std.mem.Allocator, value: []const u8, tokens: *std.ArrayList([]const u8)) Error!void {
    var cur: std.ArrayList(u8) = .empty;
    var i: usize = 0;
    // bounded: one pass over a value already bounded by the URL it came from;
    // the escape step re-tests the index before reading the escaped byte.
    while (i < value.len) : (i += 1) {
        const ch = value[i];
        if (ch == '\\' and i + 1 < value.len) {
            i += 1;
            try cur.append(a, value[i]);
            continue;
        }
        if (std.ascii.isWhitespace(ch)) {
            if (cur.items.len > 0) {
                try tokens.append(a, try cur.toOwnedSlice(a));
            }
            continue;
        }
        try cur.append(a, ch);
    }
    if (cur.items.len > 0) try tokens.append(a, try cur.toOwnedSlice(a));
}

/// Add one setting as a startup parameter, refusing protocol keys, values the
/// driver owns, oversized values, and a second different value for a setting
/// already named.
fn putSetting(params: *std.StringHashMap([]const u8), name: []const u8, value: []const u8, refusal: *Refusal) Error!void {
    for (PROTOCOL_KEYS) |k| if (std.mem.eql(u8, name, k)) {
        refusal.set(name, "is a startup-protocol field, not a setting; it cannot be set through options");
        return error.Refused;
    };
    if (std.mem.startsWith(u8, name, "_pq_")) {
        refusal.set(name, "is a protocol-extension field, not a setting");
        return error.Refused;
    }
    if (value.len > MAX_SETTING_VALUE_LEN) {
        refusal.set(name, "has a value longer than the 1024 bytes this driver will send");
        return error.Refused;
    }
    if (params.get(name)) |existing| {
        if (std.mem.eql(u8, name, "timezone") and std.ascii.eqlIgnoreCase(value, "UTC")) return;
        if (std.mem.eql(u8, existing, value)) return;
        if (std.mem.eql(u8, name, "timezone")) {
            refusal.set(name, "must be UTC: this driver decodes TIMESTAMPTZ as UTC, so any other session timezone returns wrong instants");
            return error.Refused;
        }
        if (std.mem.eql(u8, name, "statement_timeout")) {
            refusal.set(name, "contradicts the query timeout the caller passed (QUERY_TIMEOUT_MS); set it in one place");
            return error.Refused;
        }
        refusal.set(name, "is set twice with different values");
        return error.Refused;
    }
    if (params.count() >= MAX_SETTINGS) {
        refusal.set(name, "is one setting more than the 32 a connection URL may carry");
        return error.Refused;
    }
    try params.put(name, value);
}

// ── Tests ────────────────────────────────────────────────────────────────────

const t = std.testing;

fn expectRefused(url: []const u8, explicit: Explicit, name: []const u8) !void {
    var r: Refusal = .{};
    const got = parse(t.allocator, url, explicit, "me", &r);
    if (got) |ok| {
        var tgt = ok;
        tgt.deinit();
        return error.TestExpectedRefusal;
    } else |err| {
        try t.expectEqual(error.Refused, err);
        try t.expectEqualStrings(name, r.name());
    }
}

/// Parse with no password file in reach: tests below set `passfile` to a path
/// that does not exist only where they mean to.
fn parseNoFiles(url: []const u8, explicit: Explicit) !Target {
    var r: Refusal = .{};
    return parse(t.allocator, url, explicit, "me", &r);
}

test "dsn: the schema-isolation locator reaches the startup parameters" {
    var tgt = try parseNoFiles("postgres://u:pw@h:6543/db?options=-csearch_path%3Dhd_s1", .{});
    defer tgt.deinit();
    try t.expectEqualStrings("hd_s1", tgt.searchPath().?);
    try t.expectEqualStrings("UTC", tgt.params.get("timezone").?);
    try t.expectEqual(@as(u16, 6543), tgt.port);
    try t.expectEqualStrings("db", tgt.database);
}

test "dsn: libpq's spaced and long spellings, other -c settings" {
    var tgt = try parseNoFiles("postgres://u:pw@h/db?options=-c%20search_path%3Dx%20--lock-timeout%3D5s%20-cwork_mem%3D8MB", .{});
    defer tgt.deinit();
    try t.expectEqualStrings("x", tgt.searchPath().?);
    try t.expectEqualStrings("5s", tgt.params.get("lock_timeout").?);
    try t.expectEqualStrings("8MB", tgt.params.get("work_mem").?);
}

test "dsn: schema precedence is explicit, then search_path, then options" {
    const url = "postgres://u:pw@h/db?search_path=q&options=-csearch_path%3Do";
    var a = try parseNoFiles(url, .{ .search_path = "e" });
    defer a.deinit();
    try t.expectEqualStrings("e", a.searchPath().?);
    var b = try parseNoFiles(url, .{});
    defer b.deinit();
    try t.expectEqualStrings("q", b.searchPath().?);
}

test "dsn: every component is percent-decoded" {
    var tgt = try parseNoFiles("postgres://a%40b:p%23w%25@h/d%62?application_name=x%20y", .{});
    defer tgt.deinit();
    try t.expectEqualStrings("a@b", tgt.username);
    try t.expectEqualStrings("p#w%", tgt.password.?);
    try t.expectEqualStrings("db", tgt.database);
    try t.expectEqualStrings("x y", tgt.params.get("application_name").?);
}

test "dsn: refusals name the parameter" {
    try expectRefused("postgres://u@h/db?sslmode=fastest", .{}, "sslmode");
    try expectRefused("postgres://u@h/db?target_session_attrs=primaryish", .{}, "target_session_attrs");
    try expectRefused("postgres://u@h/db?connect_timeout=5", .{}, "connect_timeout");
    try expectRefused("postgres://u@h/db?hostaddr=db.example", .{}, "hostaddr");
    try expectRefused("postgres://u@h1,h2/db?hostaddr=10.0.0.1", .{}, "hostaddr");
    try expectRefused("postgres://u@h/db?gsslib=sspi", .{}, "gsslib");
    try expectRefused("postgres://u@h/db?gsslib=heimdal", .{}, "gsslib");
    try expectRefused("postgres://u@h/db?gssencmode=always", .{}, "gssencmode");
    try expectRefused("postgres://u@h/db?krbsrvname=", .{}, "krbsrvname");
    try expectRefused("postgres://u@h/db?krbsrvname=postgres@REALM", .{}, "krbsrvname");
    try expectRefused("postgres://u@h/db?krbsrvname=postgres/h", .{}, "krbsrvname");
    // One over the limit: the hostile-length detector.
    try expectRefused("postgres://u@h/db?krbsrvname=" ++ repeat("s", gss.MAX_SRVNAME_LEN + 1), .{}, "krbsrvname");
    try expectRefused("postgres://u@h/db?gssdelegation=yes", .{}, "gssdelegation");
    try expectRefused("postgres://u@h/db?sslcrl=", .{}, "sslcrl");
    try expectRefused("postgres://u@h/db?sslcompression=1", .{}, "sslcompression");
    try expectRefused("postgres://u@h/db?sslcertmode=require", .{}, "sslcertmode");
    try expectRefused("postgres://u@h/db?options=-cuser%3Dpostgres", .{}, "user");
    try expectRefused("postgres://u@h/db?options=-B%20100", .{}, "-B");
    try expectRefused("postgres://u@h/db?options=-ctimezone%3DEurope/Paris", .{}, "timezone");
    try expectRefused("postgres://u@h/db?options=-cstatement_timeout%3D5", .{ .statement_timeout_ms = 10 }, "statement_timeout");
    try expectRefused("postgres://u@h/db?user=other", .{}, "user");
    try expectRefused("postgres://u@h/db?host=other", .{}, "host");
    try expectRefused("postgres://u@h:1/db?port=2", .{}, "port");
    try expectRefused("postgres://u@h/db?application_name=a&application_name=b", .{}, "application_name");
    try expectRefused("postgres://u@h/db?dbname=x%00y", .{}, "dbname");
    try expectRefused("postgres://u@h/db%zz", .{}, "dbname");
    try expectRefused("postgresql://h:notaport/db", .{}, "port");
    try expectRefused("postgresql://h:0/db", .{}, "port");
    try expectRefused("mysql://u@h/db", .{}, "mysql");
    try expectRefused("postgres://u@h/db#frag", .{}, "#fragment");
    try expectRefused("postgres://u@[::1/db", .{}, "host");
}

test "dsn: TLS parameters that only make sense together are refused apart" {
    try expectRefused("postgres://u@h/db?sslrootcert=system&sslmode=require", .{}, "sslrootcert");
    try expectRefused("postgres://u@h/db?sslnegotiation=direct", .{}, "sslnegotiation");
    try expectRefused("postgres://u@h/db?sslnegotiation=direct&sslmode=prefer", .{}, "sslnegotiation");
    try expectRefused("postgres://u@h/db?channel_binding=require&sslmode=disable", .{}, "channel_binding");
    try expectRefused("postgres://u@h/db?ssl_min_protocol_version=TLSv1.3&ssl_max_protocol_version=TLSv1.2", .{}, "ssl_max_protocol_version");
    try expectRefused("postgres://u@h/db?gssencmode=require&channel_binding=require", .{}, "gssencmode");
}

test "dsn: GSSAPI parameters are read with libpq's meaning" {
    // No GSSAPI parameter: libpq-with-GSSAPI's defaults.
    var plain = try parseNoFiles("postgres://u@h/db", .{});
    defer plain.deinit();
    try t.expectEqual(gss.EncMode.prefer, plain.gss.enc_mode);
    try t.expectEqualStrings("postgres", plain.gss.srvname);
    try t.expect(!plain.gss.delegation);
    var tgt = try parseNoFiles("postgres://u@h/db?gssencmode=require&krbsrvname=pgsvc&gsslib=gssapi&gssdelegation=1", .{});
    defer tgt.deinit();
    try t.expectEqual(gss.EncMode.require, tgt.gss.enc_mode);
    try t.expectEqualStrings("pgsvc", tgt.gss.srvname);
    try t.expect(tgt.gss.delegation);
    var off = try parseNoFiles("postgres://u@h/db?gssencmode=disable&gsslib=", .{});
    defer off.deinit();
    try t.expectEqual(gss.EncMode.disable, off.gss.enc_mode);
    // At the limit is read.
    var long = try parseNoFiles("postgres://u@h/db?krbsrvname=" ++ repeat("s", gss.MAX_SRVNAME_LEN), .{});
    defer long.deinit();
    try t.expectEqual(gss.MAX_SRVNAME_LEN, long.gss.srvname.len);
}

test "dsn: TLS parameters are read with libpq's meaning" {
    var tgt = try parseNoFiles("postgres://u:pw@h/db?sslmode=verify-full&sslrootcert=/ca.crt&sslcert=/c.crt&sslkey=/c.key&sslsni=0&sslnegotiation=direct&ssl_min_protocol_version=TLSv1.3&channel_binding=require", .{});
    defer tgt.deinit();
    try t.expectEqual(tls.SslMode.verify_full, tgt.tls.mode);
    try t.expectEqualStrings("/ca.crt", tgt.tls.rootcert.?);
    try t.expectEqualStrings("/c.key", tgt.tls.key.?);
    try t.expect(!tgt.tls.sni);
    try t.expectEqual(tls.Negotiation.direct, tgt.tls.negotiation);
    try t.expectEqual(tls.ProtocolVersion.tls1_3, tgt.tls.min_protocol);
    try t.expectEqual(tls.ChannelBinding.require, tgt.tls.channel_binding);
    // sslrootcert=system alone means verify-full, as in libpq 16+.
    var sys = try parseNoFiles("postgres://u:pw@h/db?sslrootcert=system", .{});
    defer sys.deinit();
    try t.expectEqual(tls.SslMode.verify_full, sys.tls.mode);
    // No sslmode at all is libpq's default, prefer.
    var plain = try parseNoFiles("postgres://u:pw@h/db", .{});
    defer plain.deinit();
    try t.expectEqual(tls.SslMode.prefer, plain.tls.mode);
}

test "dsn: several hosts in the authority, with and without ports, and IPv6" {
    var tgt = try parseNoFiles("postgres://u:pw@a:5433,b,[::1]:6000/db?target_session_attrs=read-write&load_balance_hosts=random", .{});
    defer tgt.deinit();
    try t.expectEqual(@as(usize, 3), tgt.hosts.len);
    try t.expectEqualStrings("a", tgt.hosts[0].host);
    try t.expectEqual(@as(u16, 5433), tgt.hosts[0].port);
    try t.expectEqualStrings("b", tgt.hosts[1].host);
    try t.expectEqual(@as(u16, 5432), tgt.hosts[1].port);
    try t.expectEqualStrings("::1", tgt.hosts[2].host);
    try t.expectEqual(@as(u16, 6000), tgt.hosts[2].port);
    try t.expectEqual(pg.SessionAttrs.read_write, tgt.target_session_attrs);
    try t.expectEqual(pg.LoadBalance.random, tgt.load_balance_hosts);
}

test "dsn: host and port lists in the query, one port for all or one each" {
    var one = try parseNoFiles("postgres://u:pw@/db?host=a,b&port=7000", .{});
    defer one.deinit();
    try t.expectEqual(@as(u16, 7000), one.hosts[0].port);
    try t.expectEqual(@as(u16, 7000), one.hosts[1].port);
    var each = try parseNoFiles("postgres:///db?user=u&password=pw&host=a,b&port=7000,7001", .{});
    defer each.deinit();
    try t.expectEqual(@as(u16, 7001), each.hosts[1].port);
    try expectRefused("postgres:///db?host=a,b,c&port=1,2", .{}, "port");
}

test "dsn: a Unix-domain socket directory, in the authority or the query" {
    var auth = try parseNoFiles("postgres://u:pw@%2Fvar%2Frun%2Fpostgresql:5444/db", .{});
    defer auth.deinit();
    try t.expectEqualStrings("/var/run/postgresql", auth.hosts[0].host);
    try t.expectEqual(@as(u16, 5444), auth.hosts[0].port);
    var query = try parseNoFiles("postgres:///db?user=u&password=pw&host=/tmp", .{});
    defer query.deinit();
    try t.expectEqualStrings("/tmp", query.hosts[0].host);
}

test "dsn: a string that is not a URL is told apart from a refused parameter" {
    var r: Refusal = .{};
    try t.expectError(error.InvalidUrl, parse(t.allocator, "not a valid uri at all", .{}, "me", &r));
    try t.expectError(error.InvalidUrl, parse(t.allocator, "postgres://h/db?x=a b", .{}, "me", &r));
}

test "dsn: a full URL keeps every part of its address" {
    var tgt = try parseNoFiles("postgres://meshuser:s3cret@db.internal:6543/mesh_dev", .{});
    defer tgt.deinit();
    try t.expectEqualStrings("db.internal", tgt.host);
    try t.expectEqual(@as(u16, 6543), tgt.port);
    try t.expectEqualStrings("mesh_dev", tgt.database);
    try t.expectEqualStrings("meshuser", tgt.username);
    try t.expectEqualStrings("s3cret", tgt.password.?);
}

test "dsn: clear-text sslmodes and matching duplicates are honoured" {
    var tgt = try parseNoFiles("postgres://u:pw@h/db?sslmode=prefer&options=-ctimezone%3Dutc&user=u", .{ .statement_timeout_ms = 7 });
    defer tgt.deinit();
    try t.expectEqualStrings("UTC", tgt.params.get("timezone").?);
    try t.expectEqualStrings("7", tgt.params.get("statement_timeout").?);
    try t.expectEqualStrings("u", tgt.username);
}

test "dsn: fallback_application_name applies only without application_name" {
    var fb = try parseNoFiles("postgres://u:pw@h/db?fallback_application_name=fb", .{});
    defer fb.deinit();
    try t.expectEqualStrings("fb", fb.params.get("application_name").?);
    var both = try parseNoFiles("postgres://u:pw@h/db?fallback_application_name=fb&application_name=app", .{});
    defer both.deinit();
    try t.expectEqualStrings("app", both.params.get("application_name").?);
}

test "dsn: a password file line is matched by libpq's rules" {
    var arena = std.heap.ArenaAllocator.init(t.allocator);
    defer arena.deinit();
    const a = arena.allocator();
    const text =
        \\# comment
        \\other:5432:db:u:wrong
        \\h:5432:db:u:p\:with\\colon
        \\*:*:*:u:fallback
    ;
    try t.expectEqualStrings("p:with\\colon", (try lookupPassword(a, text, "h", "5432", "db", "u")).?);
    try t.expectEqualStrings("fallback", (try lookupPassword(a, text, "z", "1", "x", "u")).?);
    try t.expect((try lookupPassword(a, text, "h", "5432", "db", "nobody")) == null);
    // An escaped colon in a match field is part of the field.
    try t.expectEqualStrings("v6", (try lookupPassword(a, "fe80\\:\\:1:5432:*:*:v6", "fe80::1", "5432", "d", "u")).?);
}

test "dsn: an empty password names no password, so the password file still supplies one" {
    // `u:@h` and `?password=` are libpq's "no password": carried as "" the
    // target outranked the password file's entry for the host at connect.
    var authority = try parseNoFiles("postgres://u:@h/db", .{});
    defer authority.deinit();
    try t.expect(authority.password == null);
    try t.expectEqualStrings("u", authority.username);
    var keyword = try parseNoFiles("postgres://u@h/db?password=", .{});
    defer keyword.deinit();
    try t.expect(keyword.password == null);
    var given = try parseNoFiles("postgres://u:pw@h/db", .{});
    defer given.deinit();
    try t.expectEqualStrings("pw", given.password.?);
}

test "dsn: a service file section is read, first section of the name winning" {
    var arena = std.heap.ArenaAllocator.init(t.allocator);
    defer arena.deinit();
    var r: Refusal = .{};
    const text =
        \\# services
        \\[other]
        \\host=x
        \\
        \\[mydb]
        \\host = db.example
        \\port=6543
        \\sslmode=verify-full
        \\[mydb]
        \\host=ignored
    ;
    const section = (try parseServiceSection(arena.allocator(), text, "mydb", &r)).?;
    try t.expectEqual(@as(usize, 3), section.len);
    try t.expectEqualStrings("host", section[0].key);
    try t.expectEqualStrings("db.example", section[0].value);
    try t.expect(section[0].from_service);
    try t.expect((try parseServiceSection(arena.allocator(), text, "absent", &r)) == null);
    try t.expectError(error.Refused, parseServiceSection(arena.allocator(), "[x]\nnot a pair\n", "x", &r));
}

test "dsn: an explicitly named password file that does not exist is refused by name" {
    try expectRefused("postgres://u@h/db?passfile=/nonexistent/hd_pgpass_none", .{}, "passfile");
    try expectRefused("postgres://u@h/db?service=x&servicefile=/nonexistent/hd_service_none", .{}, "servicefile");
}

test "dsn: every supported parameter name is accepted by the parser's switch" {
    // A name listed as supported that the switch does not handle would be
    // refused as unknown; each is fed a value its own branch accepts.
    for (SUPPORTED_PARAMETERS) |name| {
        if (isKey(name, "service") or isKey(name, "servicefile") or isKey(name, "passfile") or isKey(name, "host") or isKey(name, "port") or isKey(name, "user") or isKey(name, "password") or isKey(name, "dbname")) continue;
        const value: []const u8 = if (isKey(name, "sslmode")) "require" else if (isKey(name, "sslnegotiation")) "postgres" else if (isKey(name, "sslsni") or isKey(name, "sslcompression")) "0" else if (isKey(name, "sslcertmode")) "allow" else if (std.mem.startsWith(u8, name, "ssl_")) "TLSv1.2" else if (isKey(name, "channel_binding")) "prefer" else if (isKey(name, "gssencmode")) "disable" else if (isKey(name, "krbsrvname")) "postgres" else if (isKey(name, "gsslib")) "gssapi" else if (isKey(name, "gssdelegation")) "0" else if (isKey(name, "target_session_attrs")) "any" else if (isKey(name, "load_balance_hosts")) "disable" else if (isKey(name, "options")) "-cwork_mem=1MB" else if (isKey(name, "hostaddr")) "127.0.0.1" else "/x";
        const url = try t.allocator.print("postgres://u:pw@h/db?{s}={s}", .{ name, value });
        defer t.allocator.free(url);
        var tgt = parseNoFiles(url, .{}) catch |err| {
            std.debug.print("supported parameter {s} refused: {}\n", .{ name, err });
            return err;
        };
        tgt.deinit();
    }
}

test "dsn: hostaddr pairs with host, keeps the name for TLS, and is numeric only" {
    var one = try parseNoFiles("postgres://u:pw@db.example:6543/db?hostaddr=10.0.0.7&sslcrl=/r.crl&sslcrldir=/crls", .{});
    defer one.deinit();
    try t.expectEqual(@as(usize, 1), one.hosts.len);
    try t.expectEqualStrings("db.example", one.hosts[0].host);
    try t.expectEqualStrings("10.0.0.7", one.hosts[0].hostaddr.?);
    try t.expectEqual(@as(u16, 6543), one.hosts[0].port);
    try t.expectEqualStrings("/r.crl", one.tls.crl.?);
    try t.expectEqualStrings("/crls", one.tls.crldir.?);
    // No host at all: the address alone, with no name.
    var bare = try parseNoFiles("postgres://u:pw@/db?hostaddr=::1,127.0.0.1&port=1,2", .{});
    defer bare.deinit();
    try t.expectEqual(@as(usize, 2), bare.hosts.len);
    try t.expectEqualStrings("", bare.hosts[0].host);
    try t.expectEqualStrings("::1", bare.hosts[0].hostaddr.?);
    try t.expectEqual(@as(u16, 2), bare.hosts[1].port);
    // An empty entry leaves its host to be looked up.
    var mixed = try parseNoFiles("postgres://u:pw@a,b/db?hostaddr=,10.0.0.2", .{});
    defer mixed.deinit();
    try t.expect(mixed.hosts[0].hostaddr == null);
    try t.expectEqualStrings("a", mixed.hosts[0].host);
    try t.expectEqualStrings("10.0.0.2", mixed.hosts[1].hostaddr.?);
    try expectRefused("postgres://u@h/db?hostaddr=10.0.0.256", .{}, "hostaddr");
    try expectRefused("postgres://u@h/db?hostaddr=10.0.0", .{}, "hostaddr");
    try expectRefused("postgres://u@h/db?hostaddr=fe80::1%25", .{}, "hostaddr");
    var zoned = try parseNoFiles("postgres://u:pw@h/db?hostaddr=fe80::1%25en0", .{});
    zoned.deinit();
}

test "dsn: a host list is bounded at MAX_HOSTS, one over refused" {
    var list: std.ArrayList(u8) = .empty;
    defer list.deinit(t.allocator);
    try list.appendSlice(t.allocator, "postgres://u:pw@/db?host=");
    for (0..MAX_HOSTS) |i| {
        if (i > 0) try list.append(t.allocator, ',');
        try list.append(t.allocator, 'h');
    }
    var at_bound = try parseNoFiles(list.items, .{});
    try t.expectEqual(MAX_HOSTS, at_bound.hosts.len);
    at_bound.deinit();
    try list.appendSlice(t.allocator, ",h");
    try expectRefused(list.items, .{}, "host");
}

test "dsn: a host name is bounded at 255 bytes, one over refused" {
    const at_bound = repeat("a", 255);
    const url = "postgres://u:pw@" ++ at_bound ++ "/db";
    var ok = try parseNoFiles(url, .{});
    try t.expectEqual(@as(usize, 255), ok.host.len);
    ok.deinit();
    try expectRefused("postgres://u:pw@" ++ at_bound ++ "a/db", .{}, "host");
}

test "dsn: a socket directory longer than a Unix socket path holds is refused" {
    const dir = "/" ++ repeat("d", pg.stream.UNIX_PATH_MAX - ".s.PGSQL.65535".len - 1);
    var ok = try parseNoFiles("postgres:///db?user=u&password=pw&host=" ++ dir[0 .. dir.len - 1], .{});
    ok.deinit();
    try expectRefused("postgres:///db?user=u&password=pw&host=" ++ dir, .{}, "host");
}
