//! GSSAPI (Kerberos) for the PostgreSQL wire, with libpq's meaning of
//! `gssencmode`, `krbsrvname`, `gsslib` and `gssdelegation`
//! (https://www.postgresql.org/docs/current/libpq-connect.html).
//!
//! Two uses of one security context, as PostgreSQL has them:
//!
//! * AUTHENTICATION (`AuthenticationGSS` = 7, `AuthenticationSSPI` = 9 — a
//!   driver with no SSPI answers it through GSSAPI, as libpq does): the
//!   client's tokens go to the server in GSSResponse messages and the server's
//!   come back in `AuthenticationGSSContinue` = 8, until the context is
//!   established and the server says AuthenticationOk (`auth.zig`).
//! * TRANSPORT ENCRYPTION (`gssencmode`): a GSSENCRequest before the startup
//!   message; a server that answers `G` runs the context exchange as
//!   length-prefixed tokens, and every byte after it travels in
//!   length-prefixed `gss_wrap` packets of at most PQ_GSS_MAX_PACKET_SIZE
//!   (16384, the length word included) with confidentiality required in both
//!   directions (`Session`, carried by `stream.Stream` for every read and
//!   write path, as TLS is).
//!
//! What each `gssencmode` does, as libpq does it:
//!
//! * `disable` — never GSS encryption.
//! * `prefer` (libpq's default when it has GSSAPI, and this driver's) — on a
//!   TCP connection whose process has Kerberos credentials (a credential
//!   cache `gss_acquire_cred` finds, with time left), ask for GSS encryption first; a
//!   server that answers `N` gets the same connection for the next method
//!   (the SSLRequest or clear text, by `sslmode`); a context exchange that
//!   fails, or a GSS-encrypted session the server refuses, is retried without
//!   GSS on a new connection. No credentials, a Unix-domain socket, or no
//!   GSSAPI library on this host: no GSS encryption, nothing asked. With
//!   `channel_binding=require` GSS encryption is not attempted: it can never
//!   carry the TLS binding that setting demands.
//! * `require` — GSS encryption or nothing; refused by name with no library
//!   (`GssUnavailable`), no credentials (`GssNoCredentials`), on a Unix
//!   socket (`GssEncryptionUnixSocket`), or when the server answers `N`
//!   (`GssRefusedByServer`).
//!
//! A GSS-encrypted connection is not wrapped in TLS as well, whatever
//! `sslmode` says: libpq's documented rule ("if GSSAPI encryption is
//! possible, that will be used in preference to SSL encryption, regardless of
//! the value of sslmode").
//!
//! The target is the host-based service `krbsrvname@host` (default
//! `postgres`), the host being the connection's host NAME (a `hostaddr`
//! target's name, or its address when it gave none). `gssdelegation=1`
//! delegates the client's credentials (GSS_C_DELEG_FLAG).
//!
//! The library is the host's: GSS.framework on macOS (Heimdal), libgssapi_krb5
//! (MIT) on Linux, falling back to Heimdal's libgssapi. It is resolved with
//! `dlopen` at the first use of GSSAPI, never linked: the extension loads on a
//! host without it, and a connection that needs it is refused by name
//! (`GssUnavailable`) while every other connection is unaffected. The few
//! functions used are declared here by hand, as `openssl.zig` declares
//! OpenSSL's.
//!
//! No wait outside the connect budget: every call into the library that may
//! go to the network (`gss_init_sec_context` asks the KDC for a service
//! ticket; `gss_acquire_cred` may ask a credential daemon) runs on one of a
//! few library threads that live for the process (`MAX_WORKERS`, started on
//! demand) while the connecting thread waits for it until the connect's
//! deadline, and past it fails with `GssTimedOut` and leaves the call to
//! finish and free what it holds. Every token and packet is bounded: a server token over
//! MAX_TOKEN_LEN (`GssTokenTooLarge`) or a packet over MAX_PACKET_LEN
//! (`GssPacketTooLarge`) is refused by name before anything is allocated for
//! it.
const std = @import("std");
const builtin = @import("builtin");
const compat = @import("pg.zig");
const blocking = compat.blocking;
const tls = @import("tls.zig");

// ── parameters ───────────────────────────────────────────────────────────────

pub const EncMode = enum {
    disable,
    prefer,
    require,

    pub fn parse(spelling: []const u8) ?EncMode {
        if (std.mem.eql(u8, spelling, "disable")) return .disable;
        if (std.mem.eql(u8, spelling, "prefer")) return .prefer;
        if (std.mem.eql(u8, spelling, "require")) return .require;
        return null;
    }

    pub fn text(self: EncMode) []const u8 {
        return @tagName(self);
    }
};

/// The service name libpq uses when `krbsrvname` names none.
pub const DEFAULT_SRVNAME = "postgres";

/// Longest `krbsrvname` accepted. Kerberos service names are short words
/// (`postgres`, `HTTP`); the URL parser refuses a longer one by name.
pub const MAX_SRVNAME_LEN: usize = 63;

/// Longest host a principal is built from (the connect path refuses a host at
/// or past 256 bytes before any socket exists).
pub const MAX_HOST_LEN: usize = 255;

/// Largest context-exchange token sent or accepted, in either use: libpq and
/// PostgreSQL 18's PQ_GSS_AUTH_BUFFER_SIZE (65536) less the length word. A
/// Kerberos AP-REQ with a large authorization-data field (an Active Directory
/// PAC) is well inside it.
pub const MAX_TOKEN_LEN: usize = 65536 - 4;

/// Largest GSS-encrypted packet, its 4-byte length word included:
/// PQ_GSS_MAX_PACKET_SIZE, the most every PostgreSQL release (12 on) sends
/// and accepts.
pub const MAX_PACKET_LEN: usize = 16384;

/// The most a packet's token may be.
pub const MAX_PACKET_PAYLOAD: usize = MAX_PACKET_LEN - 4;

/// GSSENCRequest: length 8, code 1234 << 16 | 5680.
// bounded: the eight bytes of a GSSENCRequest, a constant.
pub const GSSENC_REQUEST = [8]u8{ 0, 0, 0, 8, 0x04, 0xd2, 0x16, 0x30 };

pub const Config = struct {
    enc_mode: EncMode = .prefer,
    /// `krbsrvname`. Borrowed.
    srvname: []const u8 = DEFAULT_SRVNAME,
    /// `gssdelegation`.
    delegation: bool = false,
};

pub const Error = error{
    GssUnavailable, // no GSSAPI library on this host (or one missing a function)
    GssNoCredentials, // gssencmode=require with no credential cache
    GssEncryptionUnixSocket, // gssencmode=require on a Unix-domain socket
    GssRefusedByServer, // gssencmode=require and the server answered `N`
    GssHandshakeFailed, // the server's answer to the GSSENCRequest, or an error inside the exchange
    GssHostNameMissing, // no host name or address to name the server's principal by
    GssInitFailed, // gss_init_sec_context refused (its status is noted)
    GssTimedOut, // the exchange did not finish inside the connect budget
    GssHelperThreadFailed, // no thread could be started for a library call
    GssTokenTooLarge, // a context token over MAX_TOKEN_LEN, either way
    GssPacketTooLarge, // an encrypted packet over MAX_PACKET_LEN
    GssWrapFailed,
    GssUnwrapFailed,
    GssNotConfidential, // a context or packet without confidentiality
    GssMutualAuthIncomplete, // AuthenticationOk before the context authenticated the server
    OutOfMemory,
};

// ── the GSSAPI C interface (RFC 2744), declared by hand ─────────────────────

pub const Name = opaque {};
pub const Ctx = opaque {};
pub const Cred = opaque {};

/// Apple's and MIT's gssapi.h pack their structs to 2 bytes on x86_64 macOS
/// (compatibility with the PowerPC-era Kerberos.framework); on arm64 and on
/// every other platform the layout is natural.
const apple_packed = builtin.target.os.tag.isDarwin() and builtin.target.cpu.arch == .x86_64;

pub const Oid = if (apple_packed) extern struct {
    length: u32 align(2),
    elements: ?*const anyopaque align(2),
} else extern struct {
    length: u32,
    elements: ?*const anyopaque,
};

pub const Buffer = extern struct {
    length: usize = 0,
    value: ?*anyopaque = null,

    fn bytes(self: *const Buffer) []const u8 {
        const v = self.value orelse return &.{};
        const p: [*]const u8 = @ptrCast(v);
        // bounded: a descriptor the GSSAPI library filled: `length` is the size
        // of the allocation it returned at `value` (RFC 2744 gss_buffer_desc).
        return p[0..self.length];
    }
};

pub const GSS_S_COMPLETE: u32 = 0;
pub const GSS_S_CONTINUE_NEEDED: u32 = 1;
/// The calling-error and routine-error fields: GSS_ERROR(x).
const GSS_ERROR_MASK: u32 = 0xffff0000;
const GSS_S_DEFECTIVE_TOKEN: u32 = 9 << 16;
const GSS_S_NO_CRED: u32 = 7 << 16;
const GSS_S_FAILURE: u32 = 13 << 16;

pub const GSS_C_DELEG_FLAG: u32 = 1;
pub const GSS_C_MUTUAL_FLAG: u32 = 2;
pub const GSS_C_REPLAY_FLAG: u32 = 4;
pub const GSS_C_SEQUENCE_FLAG: u32 = 8;
pub const GSS_C_CONF_FLAG: u32 = 16;
pub const GSS_C_INTEG_FLAG: u32 = 32;
const GSS_C_INITIATE: c_int = 1;
const GSS_C_GSS_CODE: c_int = 1;
const GSS_C_MECH_CODE: c_int = 2;
const GSS_C_QOP_DEFAULT: u32 = 0;

/// The flags libpq asks for on a GSS-encrypted connection.
pub const ENC_FLAGS: u32 = GSS_C_MUTUAL_FLAG | GSS_C_REPLAY_FLAG | GSS_C_SEQUENCE_FLAG | GSS_C_CONF_FLAG | GSS_C_INTEG_FLAG;
/// The flags libpq asks for in GSS authentication.
pub const AUTH_FLAGS: u32 = GSS_C_MUTUAL_FLAG;

pub fn isError(major: u32) bool {
    return major & GSS_ERROR_MASK != 0;
}

/// GSS_C_NT_HOSTBASED_SERVICE, 1.2.840.113554.1.2.1.4, by value: MIT exports
/// it as a variable and Heimdal as a different one behind a macro, and both
/// compare name types by content.
// bounded: the ten DER bytes of the OID, a constant.
const HOSTBASED_SERVICE_BYTES = [10]u8{ 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x12, 0x01, 0x02, 0x01, 0x04 };
const hostbased_service: Oid = .{ .length = HOSTBASED_SERVICE_BYTES.len, .elements = &HOSTBASED_SERVICE_BYTES };

/// The Kerberos 5 mechanism, 1.2.840.113554.1.2.2: what a minor status is
/// decoded against.
// bounded: the nine DER bytes of the OID, a constant.
const KRB5_MECHANISM_BYTES = [9]u8{ 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x12, 0x01, 0x02, 0x02 };
const krb5_mechanism: Oid = .{ .length = KRB5_MECHANISM_BYTES.len, .elements = &KRB5_MECHANISM_BYTES };

/// The functions this driver calls, resolved from the library (or the test
/// mechanism's, `fake_api`).
pub const Api = struct {
    import_name: *const fn (minor: *u32, name: *const Buffer, name_type: ?*const Oid, out: *?*Name) callconv(.c) u32,
    release_name: *const fn (minor: *u32, name: *?*Name) callconv(.c) u32,
    acquire_cred: *const fn (minor: *u32, name: ?*Name, time_req: u32, mechs: ?*anyopaque, usage: c_int, out: *?*Cred, actual_mechs: ?*?*anyopaque, time_rec: ?*u32) callconv(.c) u32,
    release_cred: *const fn (minor: *u32, cred: *?*Cred) callconv(.c) u32,
    inquire_cred: *const fn (minor: *u32, cred: ?*Cred, name: ?*?*Name, lifetime: ?*u32, usage: ?*c_int, mechs: ?*?*anyopaque) callconv(.c) u32,
    init_sec_context: *const fn (minor: *u32, cred: ?*Cred, ctx: *?*Ctx, target: *Name, mech: ?*const Oid, flags: u32, time_req: u32, bindings: ?*anyopaque, input: ?*const Buffer, actual_mech: ?*?*Oid, output: *Buffer, ret_flags: ?*u32, time_rec: ?*u32) callconv(.c) u32,
    delete_sec_context: *const fn (minor: *u32, ctx: *?*Ctx, output: ?*Buffer) callconv(.c) u32,
    release_buffer: *const fn (minor: *u32, buf: *Buffer) callconv(.c) u32,
    wrap: *const fn (minor: *u32, ctx: *Ctx, conf_req: c_int, qop: u32, input: *const Buffer, conf_state: ?*c_int, output: *Buffer) callconv(.c) u32,
    unwrap: *const fn (minor: *u32, ctx: *Ctx, input: *const Buffer, output: *Buffer, conf_state: ?*c_int, qop_state: ?*u32) callconv(.c) u32,
    wrap_size_limit: *const fn (minor: *u32, ctx: *Ctx, conf_req: c_int, qop: u32, req_output: u32, max_input: *u32) callconv(.c) u32,
    display_status: *const fn (minor: *u32, status: u32, status_type: c_int, mech: ?*const Oid, msg_ctx: *u32, out: *Buffer) callconv(.c) u32,
};

/// The symbol each `Api` field is resolved from, in field order.
// bounded: one entry per Api field, written out here.
const SYMBOLS = [_][:0]const u8{
    "gss_import_name",
    "gss_release_name",
    "gss_acquire_cred",
    "gss_release_cred",
    "gss_inquire_cred",
    "gss_init_sec_context",
    "gss_delete_sec_context",
    "gss_release_buffer",
    "gss_wrap",
    "gss_unwrap",
    "gss_wrap_size_limit",
    "gss_display_status",
};

comptime {
    std.debug.assert(SYMBOLS.len == @typeInfo(Api).@"struct".field_names.len);
}

/// Where the library is looked for, in order.
// bounded: a constant list written out here.
const LIBRARY_PATHS: []const [:0]const u8 = if (builtin.target.os.tag.isDarwin())
    &.{"/System/Library/Frameworks/GSS.framework/GSS"}
else
    &.{ "libgssapi_krb5.so.2", "libgssapi.so.3" };

// ── loading the library, once ────────────────────────────────────────────────

/// Which mechanism `load` hands out. TEST-ONLY seam (`_test_gss_mechanism`):
/// `fake` is the in-process stand-in mechanism below, `fake_no_credentials`
/// the same with no credential cache, `missing` a host without the library.
/// `system` in every real process.
pub const Mechanism = enum(u8) { system = 0, fake = 1, fake_no_credentials = 2, missing = 3 };
pub var test_mechanism: std.atomic.Value(u8) = .init(@backingInt(Mechanism.system));

const LoadState = enum { untried, loaded, failed };
var load_mutex: compat.Mutex = .{};
var load_state: LoadState = .untried;
var system_api: Api = undefined;
// bounded: tls.FAILURE_MAX; the reason is clipped to it when it is written.
var load_failure: [tls.FAILURE_MAX]u8 = undefined;
var load_failure_len: usize = 0;

/// The GSSAPI functions, loaded at the first call. A host without the library
/// is `GssUnavailable`, its reason noted for the connect's message, and is
/// not looked for again.
pub fn load() Error!*const Api {
    switch (@as(Mechanism, @fromBackingInt(test_mechanism.load(.acquire)))) {
        .fake, .fake_no_credentials => return &fake_api,
        .missing => {
            tls.note("no GSSAPI library is loadable on this host (the test withheld it)", .{});
            return error.GssUnavailable;
        },
        .system => {},
    }
    // dlopen may take the loader's lock and read files; the thread lets go of
    // what it holds before it can wait on another loader here.
    const section = blocking.begin();
    defer section.end();
    load_mutex.lock();
    defer load_mutex.unlock();
    switch (load_state) {
        .loaded => return &system_api,
        .failed => {
            tls.note("{s}", .{load_failure[0..load_failure_len]});
            return error.GssUnavailable;
        },
        .untried => {},
    }
    var w: std.Io.Writer = .fixed(&load_failure);
    const handle: *anyopaque = for (LIBRARY_PATHS) |path| {
        if (std.c.dlopen(path.ptr, .{ .NOW = true })) |h| break h;
    } else {
        w.print("GSSAPI authentication was asked for, and no GSSAPI library is loadable on this host (looked for", .{}) catch {};
        for (LIBRARY_PATHS) |path| w.print(" {s}", .{path}) catch {};
        if (std.c.dlerror()) |why| w.print(": {s}", .{std.mem.span(why)}) catch {};
        w.writeAll(")") catch {};
        return failLoad(&w);
    };
    var api: Api = undefined;
    inline for (@typeInfo(Api).@"struct".field_names, 0..) |field_name, i| {
        const sym = std.c.dlsym(handle, SYMBOLS[i]) orelse {
            w.print("the host's GSSAPI library has no {s}", .{SYMBOLS[i]}) catch {};
            return failLoad(&w);
        };
        @field(api, field_name) = @ptrCast(@alignCast(sym));
    }
    system_api = api;
    load_state = .loaded;
    return &system_api;
}

fn failLoad(w: *std.Io.Writer) Error {
    load_failure_len = w.end;
    load_state = .failed;
    tls.note("{s}", .{load_failure[0..load_failure_len]});
    return error.GssUnavailable;
}

// ── a library status, as text ────────────────────────────────────────────────

/// `major`'s and `minor`'s messages from gss_display_status, in `out`.
fn describe(api: *const Api, major: u32, minor: u32, out: []u8) []const u8 {
    var w: std.Io.Writer = .fixed(out);
    appendStatus(api, &w, major, GSS_C_GSS_CODE);
    if (minor != 0) {
        w.writeAll(": ") catch {};
        appendStatus(api, &w, minor, GSS_C_MECH_CODE);
    }
    return out[0..w.end];
}

fn appendStatus(api: *const Api, w: *std.Io.Writer, code: u32, kind: c_int) void {
    var msg_ctx: u32 = 0;
    // bounded: at most eight messages for one status; libraries give one or two.
    var n: u8 = 0;
    while (n < 8) : (n += 1) {
        var text: Buffer = .{};
        var minor: u32 = 0;
        // A minor status is the mechanism's: Heimdal decodes it only when
        // told which mechanism (every context here is Kerberos's).
        const mech: ?*const Oid = if (kind == GSS_C_MECH_CODE) &krb5_mechanism else null;
        if (isError(api.display_status(&minor, code, kind, mech, &msg_ctx, &text))) return;
        if (n > 0) w.writeAll("; ") catch {};
        w.writeAll(text.bytes()) catch {};
        _ = api.release_buffer(&minor, &text);
        if (msg_ctx == 0) return;
    }
}

fn noteStatus(api: *const Api, comptime what: []const u8, major: u32, minor: u32) void {
    // bounded: tls.FAILURE_MAX; `describe` writes through a fixed writer that stops at the end.
    var text: [tls.FAILURE_MAX]u8 = undefined;
    tls.note(what ++ ": {s}", .{describe(api, major, minor, &text)});
}

// ── library calls under the connect's deadline ───────────────────────────────

/// Room for a library thread: Kerberos walks its configuration and talks to
/// the KDC on it.
const WORKER_STACK: usize = 1024 * 1024;

/// Most threads that ever make GSSAPI library calls. They are started on
/// demand (one more only when every one is busy, so a KDC that holds a call
/// costs a thread, not the others' progress) and live for the process: a
/// thread per call was a new thread for every connection under the default
/// `gssencmode=prefer`, and the allocator's per-thread state that each new
/// thread claims showed as C-heap growth across the first several hundred
/// connections (scripts/test_pool_close_frees_its_strings.py). A call that
/// finds every worker busy waits in the queue, still bounded by its caller's
/// deadline.
pub const MAX_WORKERS: usize = 8;

/// The calls waiting for a worker, and the workers.
const Workers = struct {
    mutex: compat.Mutex = .{},
    cond: compat.Condition = .{},
    head: ?*Shared = null,
    tail: ?*Shared = null,
    /// Workers started.
    count: usize = 0,
    /// Workers inside a call (counted out BEFORE the call's caller is told it
    /// is done, so a caller's next call never sees its own worker as busy).
    busy: usize = 0,
    /// Calls in the queue.
    queued: usize = 0,

    /// Take the next queued call; called with `mutex` held.
    fn popLocked(self: *Workers) ?*Shared {
        const s = self.head orelse return null;
        self.head = s.next;
        if (self.head == null) self.tail = null;
        s.next = null;
        self.queued -= 1;
        self.busy += 1;
        return s;
    }

    /// Unlink `s` if it is still queued; called with `mutex` held.
    fn unlinkLocked(self: *Workers, s: *Shared) bool {
        var prev: ?*Shared = null;
        var cur = self.head;
        // bounded: one step per queued call, each a live connect's.
        while (cur) |c| : (cur = c.next) {
            if (c == s) {
                if (prev) |p| p.next = c.next else self.head = c.next;
                if (self.tail == c) self.tail = prev;
                c.next = null;
                self.queued -= 1;
                return true;
            }
            prev = c;
        }
        return false;
    }
};

var workers: Workers = .{};

/// The number of library threads started so far (for the driver's own tests).
pub fn workerCount() usize {
    workers.mutex.lock();
    defer workers.mutex.unlock();
    return workers.count;
}

fn workerMain() void {
    while (true) {
        workers.mutex.lock();
        while (workers.head == null) workers.cond.wait(&workers.mutex);
        const s = workers.popLocked().?;
        workers.mutex.unlock();
        runCall(s);
    }
}

/// One security context being established (or one credential probe), shared
/// by the connecting thread and the worker that makes each library call for
/// it. Whichever lets go last releases the context, the name and the buffers
/// — the connecting thread gives up at its deadline and the call may finish
/// long after.
const Shared = struct {
    mutex: compat.Mutex = .{},
    cond: compat.Condition = .{},
    refs: u8 = 1,
    done: bool = false,
    /// The worker queue's link.
    next: ?*Shared = null,
    api: *const Api,
    kind: enum { acquire, init } = .init,
    name: ?*Name = null,
    ctx: ?*Ctx = null,
    req_flags: u32 = 0,
    /// The call's input token, owned (c_allocator); freed by the call.
    input: []u8 = &.{},
    major: u32 = 0,
    minor: u32 = 0,
    ret_flags: u32 = 0,
    /// The call's output token, copied out of the library's buffer (owned).
    output: []u8 = &.{},
    /// The library produced a token longer than MAX_TOKEN_LEN (not copied).
    output_len_refused: usize = 0,

    fn destroy(self: *Shared) void {
        var minor: u32 = 0;
        freeOwned(&self.input);
        freeOwned(&self.output);
        if (self.ctx != null) _ = self.api.delete_sec_context(&minor, &self.ctx, null);
        if (self.name != null) _ = self.api.release_name(&minor, &self.name);
        std.heap.c_allocator.destroy(self);
    }

    /// Drop one reference; the last frees everything. Called with the mutex
    /// HELD, which it releases.
    fn releaseLocked(self: *Shared) void {
        self.refs -= 1;
        const last = self.refs == 0;
        self.mutex.unlock();
        if (last) self.destroy();
    }
};

fn freeOwned(slot: *[]u8) void {
    if (slot.len > 0) std.heap.c_allocator.free(slot.*);
    slot.* = &.{};
}

/// This worker is out of its call and free for the next.
fn callEnded() void {
    workers.mutex.lock();
    workers.busy -= 1;
    workers.mutex.unlock();
}

/// Make the call `s` is set up for, on a worker, unless its caller has
/// already given up (then only the queue's reference is left: nobody waits
/// for the answer, and the context is released unused).
fn runCall(s: *Shared) void {
    s.mutex.lock();
    if (s.refs == 1) {
        s.releaseLocked();
        callEnded();
        return;
    }
    s.mutex.unlock();
    var minor: u32 = 0;
    switch (s.kind) {
        .acquire => {
            var cred: ?*Cred = null;
            s.major = s.api.acquire_cred(&minor, null, 0, null, GSS_C_INITIATE, &cred, null, null);
            // Heimdal (GSS.framework) hands out a credential for a cache
            // that does not exist and fails only at its first use: the
            // credential counts only if it says it has time left.
            if (!isError(s.major)) {
                var lifetime: u32 = 0;
                var m: u32 = 0;
                const inquired = s.api.inquire_cred(&m, cred, null, &lifetime, null, null);
                if (isError(inquired) or lifetime == 0) s.major = GSS_S_NO_CRED;
            }
            if (cred != null) {
                var m: u32 = 0;
                _ = s.api.release_cred(&m, &cred);
            }
        },
        .init => {
            const in_buf: Buffer = .{ .length = s.input.len, .value = if (s.input.len > 0) s.input.ptr else null };
            var out: Buffer = .{};
            var ret_flags: u32 = 0;
            s.major = s.api.init_sec_context(
                &minor,
                null,
                &s.ctx,
                s.name.?,
                null,
                s.req_flags,
                0,
                null,
                if (s.input.len > 0) &in_buf else null,
                null,
                &out,
                &ret_flags,
                null,
            );
            s.ret_flags = ret_flags;
            freeOwned(&s.input);
            const token = out.bytes();
            if (token.len > MAX_TOKEN_LEN) {
                s.output_len_refused = token.len;
            } else if (token.len > 0) {
                if (std.heap.c_allocator.dupe(u8, token)) |copy| {
                    s.output = copy;
                } else |_| {
                    s.major = GSS_S_FAILURE;
                }
            }
            if (out.value != null) {
                var m: u32 = 0;
                _ = s.api.release_buffer(&m, &out);
            }
        },
    }
    s.minor = minor;
    callEnded();
    s.mutex.lock();
    s.done = true;
    s.cond.signal();
    s.releaseLocked();
}

/// Hand the call `s` is set up for to a worker and wait for it until
/// `deadline_ns`. On `GssTimedOut` the connecting side has let go of `s` (the
/// worker frees it when it ends, or skips it if it never started) and must
/// not touch it again.
fn callWithin(s: *Shared, deadline_ns: i128) Error!void {
    // Begun before either mutex is taken (blocking.zig's rule).
    const section = blocking.begin();
    defer section.end();
    // A call with no budget left is never handed out: queued, a free worker
    // could answer it before the wait below looks at the clock, and a
    // connect past its deadline would go on as though it had time.
    if (deadline_ns <= compat.nanoTimestamp()) {
        s.mutex.lock();
        s.releaseLocked();
        tls.note("the GSSAPI exchange (the Kerberos library and its KDC) did not finish within the connect budget", .{});
        return error.GssTimedOut;
    }
    s.mutex.lock();
    s.refs += 1;
    s.done = false;
    s.mutex.unlock();

    workers.mutex.lock();
    if (workers.tail) |t| t.next = s else workers.head = s;
    workers.tail = s;
    workers.queued += 1;
    // A new worker only when the ones not inside a call cannot take every
    // queued call.
    const start = workers.count - workers.busy < workers.queued and workers.count < MAX_WORKERS;
    if (start) workers.count += 1;
    workers.cond.signal();
    workers.mutex.unlock();
    if (start) {
        if (std.Thread.spawn(.{ .stack_size = WORKER_STACK }, workerMain, .{})) |thread| {
            thread.detach();
        } else |_| {
            workers.mutex.lock();
            workers.count -= 1;
            // With no worker at all nothing would ever take the call: take it
            // back and say so now rather than at the deadline.
            const orphaned = workers.count == 0 and workers.unlinkLocked(s);
            workers.mutex.unlock();
            if (orphaned) {
                s.mutex.lock();
                s.refs -= 1;
                s.mutex.unlock();
                tls.note("no thread could be started for the GSSAPI library call", .{});
                return error.GssHelperThreadFailed;
            }
        }
    }

    s.mutex.lock();
    while (!s.done) {
        const left_ns = deadline_ns - compat.nanoTimestamp();
        if (left_ns <= 0) break;
        // bounded: the deadline is at most a u32 of milliseconds away, so what
        // is left is a non-negative u64 of nanoseconds.
        s.cond.timedWait(&s.mutex, @intCast(left_ns)) catch {};
    }
    if (s.done) {
        s.mutex.unlock();
        return;
    }
    s.releaseLocked();
    tls.note("the GSSAPI exchange (the Kerberos library and its KDC) did not finish within the connect budget", .{});
    return error.GssTimedOut;
}

/// How long a "no credentials" answer is reused for connections that would
/// ask the same question (the same mechanism and `KRB5CCNAME`).
///
/// Measured on macOS: with no ticket, each `gss_acquire_cred` in
/// GSS.framework is a round trip to the credential daemon (about 5 ms), and
/// the framework's XPC channel keeps reconnect records that fill over the
/// first several hundred calls (about 850 × 64 B, live and bounded — 823
/// after 600 calls, 849 after 2400; `heap --diffFrom` of two memgraphs). With
/// the default `gssencmode=prefer` that was every new connection's cost, and
/// enough of that fill to break the C-heap bound of
/// scripts/test_pool_close_frees_its_strings.py. A ticket obtained (`kinit`)
/// within this window is seen by the connections after it; an answer that
/// credentials EXIST is never reused, so a ticket that expires or is
/// destroyed is seen at the next connection.
pub const NO_CREDENTIALS_REUSE_NS: i128 = std.time.ns_per_s;

const NoCredentials = struct {
    mutex: compat.Mutex = .{},
    key: u64 = 0,
    until_ns: i128 = 0,
};
var no_credentials: NoCredentials = .{};

/// What a credential answer depends on that can change in a process: the
/// mechanism (the test seam swaps it) and the credential cache named.
fn credentialKey(api: *const Api) u64 {
    var h = std.hash.Wyhash.init(0);
    h.update(std.mem.asBytes(&@intFromPtr(api)));
    h.update(std.mem.asBytes(&test_mechanism.load(.acquire)));
    if (std.c.getenv("KRB5CCNAME")) |name| h.update(std.mem.span(name)) else h.update("\x00");
    return h.final();
}

/// Whether this process has credentials to start a context with (a credential
/// cache `gss_acquire_cred` finds, which `gss_inquire_cred` says has time left)
/// — libpq's test before it asks for GSS encryption under `prefer`. A "no"
/// is reused for NO_CREDENTIALS_REUSE_NS.
pub fn haveCredentials(api: *const Api, deadline_ns: i128) Error!bool {
    const key = credentialKey(api);
    {
        const section = blocking.begin();
        defer section.end();
        no_credentials.mutex.lock();
        defer no_credentials.mutex.unlock();
        if (no_credentials.key == key and compat.nanoTimestamp() < no_credentials.until_ns) return false;
    }
    const s = std.heap.c_allocator.create(Shared) catch return error.OutOfMemory;
    s.* = .{ .api = api, .kind = .acquire };
    try callWithin(s, deadline_ns);
    const have = !isError(s.major);
    s.mutex.lock();
    s.releaseLocked();
    {
        const section = blocking.begin();
        defer section.end();
        no_credentials.mutex.lock();
        defer no_credentials.mutex.unlock();
        if (have) {
            no_credentials.until_ns = 0;
        } else {
            no_credentials.key = key;
            no_credentials.until_ns = compat.nanoTimestamp() + NO_CREDENTIALS_REUSE_NS;
        }
    }
    return have;
}

/// Forget a reused "no credentials" answer (the driver's own tests).
pub fn forgetNoCredentials() void {
    no_credentials.mutex.lock();
    defer no_credentials.mutex.unlock();
    no_credentials.until_ns = 0;
}

/// One security context being established as the initiator, toward
/// `krbsrvname@host`. `step` until `complete`; `takeContext` for a
/// GSS-encrypted connection, `deinit` always.
pub const Exchange = struct {
    shared: ?*Shared,
    complete: bool = false,
    ret_flags: u32 = 0,

    pub fn start(api: *const Api, srvname: []const u8, host: []const u8, req_flags: u32) Error!Exchange {
        const bare = if (host.len >= 2 and host[0] == '[' and host[host.len - 1] == ']') host[1 .. host.len - 1] else host;
        if (bare.len == 0) {
            tls.note("a host name (or address) is needed to name the server's GSSAPI principal", .{});
            return error.GssHostNameMissing;
        }
        if (srvname.len == 0 or srvname.len > MAX_SRVNAME_LEN or bare.len > MAX_HOST_LEN) {
            tls.note("the GSSAPI principal {s}@{s} is longer than this driver names", .{ srvname, bare });
            return error.GssInitFailed;
        }
        // bounded: MAX_SRVNAME_LEN + '@' + MAX_HOST_LEN, and both lengths are
        // checked against those limits on the line above.
        var principal: [MAX_SRVNAME_LEN + 1 + MAX_HOST_LEN]u8 = undefined;
        @memcpy(principal[0..srvname.len], srvname);
        principal[srvname.len] = '@';
        @memcpy(principal[srvname.len + 1 ..][0..bare.len], bare);
        const text = principal[0 .. srvname.len + 1 + bare.len];
        const name_buf: Buffer = .{ .length = text.len, .value = text.ptr };
        var minor: u32 = 0;
        var name: ?*Name = null;
        const major = api.import_name(&minor, &name_buf, &hostbased_service, &name);
        if (isError(major) or name == null) {
            noteStatus(api, "could not read the GSSAPI target name", major, minor);
            return error.GssInitFailed;
        }
        const s = std.heap.c_allocator.create(Shared) catch {
            _ = api.release_name(&minor, &name);
            return error.OutOfMemory;
        };
        s.* = .{ .api = api, .name = name, .req_flags = req_flags };
        return .{ .shared = s };
    }

    /// One call of gss_init_sec_context with `input` (the server's last
    /// token; empty for the first call). The token to send, valid until the
    /// next `step` or `deinit` — empty when there is none.
    pub fn step(self: *Exchange, input: []const u8, deadline_ns: i128) Error![]const u8 {
        const s = self.shared orelse return error.GssInitFailed;
        if (input.len > MAX_TOKEN_LEN) {
            tls.note("the server sent a GSSAPI token of {d} bytes, more than the {d} the protocol carries", .{ input.len, MAX_TOKEN_LEN });
            return error.GssTokenTooLarge;
        }
        freeOwned(&s.output);
        if (input.len > 0) s.input = std.heap.c_allocator.dupe(u8, input) catch return error.OutOfMemory;
        callWithin(s, deadline_ns) catch |err| {
            if (err == error.GssTimedOut) self.shared = null;
            return err;
        };
        if (s.output_len_refused > 0) {
            tls.note("the GSSAPI library produced a token of {d} bytes, more than the {d} the protocol carries", .{ s.output_len_refused, MAX_TOKEN_LEN });
            return error.GssTokenTooLarge;
        }
        if (isError(s.major)) {
            noteStatus(s.api, "could not initiate the GSSAPI security context", s.major, s.minor);
            return error.GssInitFailed;
        }
        self.complete = s.major & GSS_S_CONTINUE_NEEDED == 0;
        self.ret_flags = s.ret_flags;
        return s.output;
    }

    /// The established context, now the caller's (`Session`).
    pub fn takeContext(self: *Exchange) ?*Ctx {
        const s = self.shared orelse return null;
        const ctx = s.ctx;
        s.ctx = null;
        return ctx;
    }

    pub fn deinit(self: *Exchange) void {
        const s = self.shared orelse return;
        self.shared = null;
        s.mutex.lock();
        s.releaseLocked();
    }
};

// ── the encrypted transport ──────────────────────────────────────────────────

/// One GSS-encrypted connection's context and its packet buffers. Heap-owned
/// by the stream (copies of a `Stream` share it); `deinit` deletes the
/// context.
pub const Session = struct {
    api: *const Api,
    ctx: ?*Ctx,
    /// The most plaintext one packet carries (gss_wrap_size_limit for
    /// MAX_PACKET_PAYLOAD).
    max_input: usize,
    /// A fatal error was seen: nothing more is sent.
    failed: bool = false,
    // bounded: MAX_PACKET_LEN — one packet, its length word and the largest
    // token `wanted` lets a header announce.
    recv: [MAX_PACKET_LEN]u8 = undefined,
    recv_len: usize = 0,
    // bounded: MAX_PACKET_LEN — a packet's plaintext, which `openPacket`
    // refuses past this length before copying.
    plain: [MAX_PACKET_LEN]u8 = undefined,
    plain_start: usize = 0,
    plain_end: usize = 0,
    // bounded: MAX_PACKET_LEN — one outgoing packet; `wrapInto` refuses a
    // token past MAX_PACKET_PAYLOAD before copying.
    send: [MAX_PACKET_LEN]u8 = undefined,

    /// Take `ctx` (deleted on every path) and size the packets.
    pub fn create(allocator: std.mem.Allocator, api: *const Api, ctx: *Ctx) Error!*Session {
        var owned: ?*Ctx = ctx;
        errdefer {
            var m: u32 = 0;
            _ = api.delete_sec_context(&m, &owned, null);
        }
        var minor: u32 = 0;
        var max_input: u32 = 0;
        // checked: MAX_PACKET_PAYLOAD is 16380, inside a u32.
        const major = api.wrap_size_limit(&minor, ctx, 1, GSS_C_QOP_DEFAULT, @intCast(MAX_PACKET_PAYLOAD), &max_input);
        if (isError(major)) {
            noteStatus(api, "GSSAPI size check failed", major, minor);
            return error.GssWrapFailed;
        }
        if (max_input == 0 or max_input > MAX_PACKET_PAYLOAD) {
            tls.note("the GSSAPI library gave {d} bytes as the most one packet carries", .{max_input});
            return error.GssWrapFailed;
        }
        const self = try allocator.create(Session);
        self.* = .{ .api = api, .ctx = ctx, .max_input = max_input };
        owned = null;
        return self;
    }

    pub fn destroy(self: *Session, allocator: std.mem.Allocator) void {
        var minor: u32 = 0;
        if (self.ctx != null) _ = self.api.delete_sec_context(&minor, &self.ctx, null);
        allocator.destroy(self);
    }

    /// Plaintext that has been unwrapped and not yet read.
    pub fn pending(self: *const Session) []const u8 {
        return self.plain[self.plain_start..self.plain_end];
    }

    pub fn consume(self: *Session, n: usize) void {
        self.plain_start += n;
        if (self.plain_start == self.plain_end) {
            self.plain_start = 0;
            self.plain_end = 0;
        }
    }

    /// How many more bytes of the packet being read are needed: the rest of
    /// the length word, then the rest of the token. 0: the packet is whole
    /// (`openPacket`). A length over MAX_PACKET_PAYLOAD is refused by name.
    pub fn wanted(self: *Session) error{GssPacketTooLarge}!usize {
        if (self.recv_len < 4) return 4 - self.recv_len;
        const len: usize = std.mem.readInt(u32, self.recv[0..4], .big);
        if (len > MAX_PACKET_PAYLOAD) {
            self.failed = true;
            tls.note("the server sent a GSSAPI packet of {d} bytes, more than the {d} the protocol allows", .{ len, MAX_PACKET_PAYLOAD });
            return error.GssPacketTooLarge;
        }
        return 4 + len - self.recv_len;
    }

    /// The buffer the next socket read fills: exactly what the packet still
    /// needs, so a read never takes bytes of the packet after it.
    pub fn recvSlot(self: *Session, want: usize) []u8 {
        return self.recv[self.recv_len..][0..want];
    }

    /// Unwrap the whole packet in `recv` into `plain`.
    pub fn openPacket(self: *Session) error{ GssUnwrapFailed, GssNotConfidential, GssPacketTooLarge }!void {
        const token = self.recv[4..self.recv_len];
        self.recv_len = 0;
        const in_buf: Buffer = .{ .length = token.len, .value = token.ptr };
        var out: Buffer = .{};
        var minor: u32 = 0;
        var conf: c_int = 0;
        const major = self.api.unwrap(&minor, self.ctx.?, &in_buf, &out, &conf, null);
        defer if (out.value != null) {
            var m: u32 = 0;
            _ = self.api.release_buffer(&m, &out);
        };
        if (isError(major)) {
            self.failed = true;
            noteStatus(self.api, "GSSAPI unwrap error", major, minor);
            return error.GssUnwrapFailed;
        }
        if (conf == 0) {
            self.failed = true;
            tls.note("incoming GSSAPI message did not use confidentiality", .{});
            return error.GssNotConfidential;
        }
        const plain = out.bytes();
        if (plain.len > self.plain.len) {
            self.failed = true;
            tls.note("a GSSAPI packet unwrapped to {d} bytes, more than a packet carries", .{plain.len});
            return error.GssPacketTooLarge;
        }
        @memcpy(self.plain[0..plain.len], plain);
        self.plain_start = 0;
        self.plain_end = plain.len;
    }

    /// Wrap `chunk` (at most `max_input` bytes) with confidentiality into one
    /// packet in `send`: its length word and token.
    pub fn wrapInto(self: *Session, chunk: []const u8) error{ GssWrapFailed, GssNotConfidential, GssPacketTooLarge }![]const u8 {
        std.debug.assert(chunk.len <= self.max_input);
        const in_buf: Buffer = .{ .length = chunk.len, .value = @constCast(chunk.ptr) };
        var out: Buffer = .{};
        var minor: u32 = 0;
        var conf: c_int = 0;
        const major = self.api.wrap(&minor, self.ctx.?, 1, GSS_C_QOP_DEFAULT, &in_buf, &conf, &out);
        defer if (out.value != null) {
            var m: u32 = 0;
            _ = self.api.release_buffer(&m, &out);
        };
        if (isError(major)) {
            self.failed = true;
            noteStatus(self.api, "GSSAPI wrap error", major, minor);
            return error.GssWrapFailed;
        }
        if (conf == 0) {
            self.failed = true;
            tls.note("outgoing GSSAPI message would not use confidentiality", .{});
            return error.GssNotConfidential;
        }
        const token = out.bytes();
        if (token.len > MAX_PACKET_PAYLOAD) {
            self.failed = true;
            tls.note("client tried to send an oversize GSSAPI packet ({d} > {d})", .{ token.len, MAX_PACKET_PAYLOAD });
            return error.GssPacketTooLarge;
        }
        // checked: token.len is at most MAX_PACKET_PAYLOAD (16380), inside a u32.
        std.mem.writeInt(u32, self.send[0..4], @intCast(token.len), .big);
        @memcpy(self.send[4..][0..token.len], token);
        return self.send[0 .. 4 + token.len];
    }
};

/// The message of an ErrorResponse body (its `M` field), or "" — what a
/// server that refuses inside the GSS exchange says.
pub fn errorMessage(body: []const u8) []const u8 {
    var pos: usize = 0;
    // bounded: one iteration per field of a body the caller holds.
    while (pos < body.len and body[pos] != 0) {
        const code = body[pos];
        const end = std.mem.findScalarPos(u8, body, pos + 1, 0) orelse return "";
        if (code == 'M') return body[pos + 1 .. end];
        pos = end + 1;
    }
    return "";
}

// ── the stand-in mechanism (TEST-ONLY, `_test_gss_mechanism("fake")`) ───────
//
// Speaks just enough of a mechanism for a scripted server to drive the
// driver's exchange and packet framing without a KDC:
//
// * init, first call: the token `FAKE-GSS-INIT name=<srvname@host>
//   flags=<n>`, CONTINUE_NEEDED. A later call with `FAKE-GSS-ACCEPT`: done,
//   no token, the flags asked for granted; with `FAKE-GSS-MORE`: the token
//   `FAKE-GSS-MORE-ACK`, CONTINUE_NEEDED; anything else: DEFECTIVE_TOKEN.
// * wrap: `W` + the plaintext, confidential. unwrap: a token starting `W` is
//   confidential, `P` is not (refused by the driver), anything else is
//   DEFECTIVE_TOKEN.
// * the most one packet carries: the output size asked for less one.

const FakeName = struct { text: []u8 };
const FakeCtx = struct { complete: bool = false };

/// A cred handle the fake hands out; never dereferenced.
var fake_cred_marker: u8 = 0;

fn fakeSetBuffer(out: *Buffer, parts: []const []const u8) u32 {
    var len: usize = 0;
    for (parts) |p| len += p.len;
    const mem = std.heap.c_allocator.alloc(u8, len) catch return GSS_S_FAILURE;
    var pos: usize = 0;
    for (parts) |p| {
        @memcpy(mem[pos..][0..p.len], p);
        pos += p.len;
    }
    out.* = .{ .length = len, .value = mem.ptr };
    return GSS_S_COMPLETE;
}

fn fakeImportName(_: *u32, name: *const Buffer, _: ?*const Oid, out: *?*Name) callconv(.c) u32 {
    const fake = std.heap.c_allocator.create(FakeName) catch return GSS_S_FAILURE;
    fake.text = std.heap.c_allocator.dupe(u8, name.bytes()) catch {
        std.heap.c_allocator.destroy(fake);
        return GSS_S_FAILURE;
    };
    out.* = @ptrCast(fake);
    return GSS_S_COMPLETE;
}

fn fakeReleaseName(_: *u32, name: *?*Name) callconv(.c) u32 {
    const fake: *FakeName = @ptrCast(@alignCast(name.* orelse return GSS_S_COMPLETE));
    std.heap.c_allocator.free(fake.text);
    std.heap.c_allocator.destroy(fake);
    name.* = null;
    return GSS_S_COMPLETE;
}

fn fakeAcquireCred(_: *u32, _: ?*Name, _: u32, _: ?*anyopaque, _: c_int, out: *?*Cred, _: ?*?*anyopaque, _: ?*u32) callconv(.c) u32 {
    if (test_mechanism.load(.acquire) == @backingInt(Mechanism.fake_no_credentials)) return GSS_S_NO_CRED;
    out.* = @ptrCast(&fake_cred_marker);
    return GSS_S_COMPLETE;
}

fn fakeInquireCred(_: *u32, _: ?*Cred, _: ?*?*Name, lifetime: ?*u32, _: ?*c_int, _: ?*?*anyopaque) callconv(.c) u32 {
    if (lifetime) |l| l.* = 3600;
    return GSS_S_COMPLETE;
}

fn fakeReleaseCred(_: *u32, cred: *?*Cred) callconv(.c) u32 {
    cred.* = null;
    return GSS_S_COMPLETE;
}

fn fakeInit(_: *u32, _: ?*Cred, ctx: *?*Ctx, target: *Name, _: ?*const Oid, flags: u32, _: u32, _: ?*anyopaque, input: ?*const Buffer, _: ?*?*Oid, output: *Buffer, ret_flags: ?*u32, _: ?*u32) callconv(.c) u32 {
    output.* = .{};
    if (ctx.* == null) {
        if (test_mechanism.load(.acquire) == @backingInt(Mechanism.fake_no_credentials)) return GSS_S_NO_CRED;
        const c = std.heap.c_allocator.create(FakeCtx) catch return GSS_S_FAILURE;
        c.* = .{};
        ctx.* = @ptrCast(c);
        const name: *FakeName = @ptrCast(@alignCast(target));
        // bounded: a u32 in decimal is at most ten digits.
        var flag_text: [16]u8 = undefined;
        const ft = std.mem.print(&flag_text, "{d}", .{flags}) catch return GSS_S_FAILURE;
        const rc = fakeSetBuffer(output, &.{ "FAKE-GSS-INIT name=", name.text, " flags=", ft });
        return if (rc == GSS_S_COMPLETE) GSS_S_CONTINUE_NEEDED else rc;
    }
    const c: *FakeCtx = @ptrCast(@alignCast(ctx.*.?));
    const token: []const u8 = if (input) |in| in.bytes() else "";
    if (std.mem.eql(u8, token, "FAKE-GSS-ACCEPT")) {
        c.complete = true;
        if (ret_flags) |rf| rf.* = flags;
        return GSS_S_COMPLETE;
    }
    if (std.mem.eql(u8, token, "FAKE-GSS-MORE")) {
        const rc = fakeSetBuffer(output, &.{"FAKE-GSS-MORE-ACK"});
        return if (rc == GSS_S_COMPLETE) GSS_S_CONTINUE_NEEDED else rc;
    }
    return GSS_S_DEFECTIVE_TOKEN;
}

fn fakeDelete(_: *u32, ctx: *?*Ctx, _: ?*Buffer) callconv(.c) u32 {
    const c: *FakeCtx = @ptrCast(@alignCast(ctx.* orelse return GSS_S_COMPLETE));
    std.heap.c_allocator.destroy(c);
    ctx.* = null;
    return GSS_S_COMPLETE;
}

fn fakeReleaseBuffer(_: *u32, buf: *Buffer) callconv(.c) u32 {
    if (buf.value) |v| {
        const p: [*]u8 = @ptrCast(v);
        // bounded: every buffer the stand-in hands out comes from fakeSetBuffer,
        // which allocates exactly `length` bytes at `value`.
        std.heap.c_allocator.free(p[0..buf.length]);
    }
    buf.* = .{};
    return GSS_S_COMPLETE;
}

fn fakeWrap(_: *u32, _: *Ctx, _: c_int, _: u32, input: *const Buffer, conf_state: ?*c_int, output: *Buffer) callconv(.c) u32 {
    if (conf_state) |cs| cs.* = 1;
    return fakeSetBuffer(output, &.{ "W", input.bytes() });
}

fn fakeUnwrap(_: *u32, _: *Ctx, input: *const Buffer, output: *Buffer, conf_state: ?*c_int, _: ?*u32) callconv(.c) u32 {
    output.* = .{};
    const token = input.bytes();
    if (token.len == 0) return GSS_S_DEFECTIVE_TOKEN;
    const conf: c_int = switch (token[0]) {
        'W' => 1,
        'P' => 0,
        else => return GSS_S_DEFECTIVE_TOKEN,
    };
    if (conf_state) |cs| cs.* = conf;
    if (token.len == 1) return GSS_S_COMPLETE;
    return fakeSetBuffer(output, &.{token[1..]});
}

fn fakeWrapSizeLimit(_: *u32, _: *Ctx, _: c_int, _: u32, req_output: u32, max_input: *u32) callconv(.c) u32 {
    max_input.* = if (req_output > 0) req_output - 1 else 0;
    return GSS_S_COMPLETE;
}

fn fakeDisplayStatus(_: *u32, status: u32, status_type: c_int, _: ?*const Oid, msg_ctx: *u32, out: *Buffer) callconv(.c) u32 {
    msg_ctx.* = 0;
    // bounded: the fixed prefix and a u32 in hex.
    var text: [64]u8 = undefined;
    const s = std.mem.print(&text, "fake GSSAPI mechanism {s} status 0x{x}", .{ if (status_type == GSS_C_GSS_CODE) "major" else "minor", status }) catch return GSS_S_FAILURE;
    return fakeSetBuffer(out, &.{s});
}

pub const fake_api: Api = .{
    .import_name = fakeImportName,
    .release_name = fakeReleaseName,
    .acquire_cred = fakeAcquireCred,
    .release_cred = fakeReleaseCred,
    .inquire_cred = fakeInquireCred,
    .init_sec_context = fakeInit,
    .delete_sec_context = fakeDelete,
    .release_buffer = fakeReleaseBuffer,
    .wrap = fakeWrap,
    .unwrap = fakeUnwrap,
    .wrap_size_limit = fakeWrapSizeLimit,
    .display_status = fakeDisplayStatus,
};

// ── tests ────────────────────────────────────────────────────────────────────

const testing = std.testing;

fn farDeadline() i128 {
    return compat.nanoTimestamp() + 10 * std.time.ns_per_s;
}

test "gss: EncMode parses libpq's three spellings and nothing else" {
    try testing.expectEqual(EncMode.disable, EncMode.parse("disable").?);
    try testing.expectEqual(EncMode.prefer, EncMode.parse("prefer").?);
    try testing.expectEqual(EncMode.require, EncMode.parse("require").?);
    try testing.expect(EncMode.parse("allow") == null);
    try testing.expect(EncMode.parse("REQUIRE") == null);
}

test "gss: the hostbased-service OID is 1.2.840.113554.1.2.1.4 and the OID struct has the C layout" {
    try testing.expectEqual(@as(u32, 10), hostbased_service.length);
    if (apple_packed) {
        try testing.expectEqual(@as(usize, 12), @sizeOf(Oid));
        try testing.expectEqual(@as(usize, 4), @offsetOf(Oid, "elements"));
    } else {
        try testing.expectEqual(@as(usize, 8), @offsetOf(Oid, "elements"));
    }
    try testing.expectEqual(@as(usize, 2 * @sizeOf(usize)), @sizeOf(Buffer));
}

test "gss: an exchange names krbsrvname@host and runs to completion on the stand-in mechanism" {
    var ex = try Exchange.start(&fake_api, "postgres", "[db.example]", ENC_FLAGS | GSS_C_DELEG_FLAG);
    defer ex.deinit();
    const first = try ex.step("", farDeadline());
    try testing.expectEqualStrings("FAKE-GSS-INIT name=postgres@db.example flags=63", first);
    try testing.expect(!ex.complete);
    const more = try ex.step("FAKE-GSS-MORE", farDeadline());
    try testing.expectEqualStrings("FAKE-GSS-MORE-ACK", more);
    const last = try ex.step("FAKE-GSS-ACCEPT", farDeadline());
    try testing.expectEqual(@as(usize, 0), last.len);
    try testing.expect(ex.complete);
    try testing.expectEqual(ENC_FLAGS | GSS_C_DELEG_FLAG, ex.ret_flags);
    const ctx = ex.takeContext().?;
    var c: ?*Ctx = ctx;
    var m: u32 = 0;
    _ = fake_api.delete_sec_context(&m, &c, null);
}

test "gss: a defective server token fails the exchange by name, with the library's status noted" {
    tls.clearFailure();
    var ex = try Exchange.start(&fake_api, "postgres", "h", AUTH_FLAGS);
    defer ex.deinit();
    _ = try ex.step("", farDeadline());
    try testing.expectError(error.GssInitFailed, ex.step("garbage", farDeadline()));
    const why = tls.takeFailure().?;
    try testing.expect(std.mem.find(u8, why.text(), "fake GSSAPI mechanism major status 0x90000") != null);
}

test "gss: one byte over MAX_TOKEN_LEN from the server is refused before it is copied" {
    var ex = try Exchange.start(&fake_api, "postgres", "h", AUTH_FLAGS);
    defer ex.deinit();
    _ = try ex.step("", farDeadline());
    const big = try testing.allocator.alloc(u8, MAX_TOKEN_LEN + 1);
    defer testing.allocator.free(big);
    @memset(big, 'x');
    try testing.expectError(error.GssTokenTooLarge, ex.step(big, farDeadline()));
    // At the limit is not refused by the bound (the stand-in calls it defective).
    try testing.expectError(error.GssInitFailed, ex.step(big[0..MAX_TOKEN_LEN], farDeadline()));
}

test "gss: a principal with no host, or past the name limits, is refused by name" {
    try testing.expectError(error.GssHostNameMissing, Exchange.start(&fake_api, "postgres", "", AUTH_FLAGS));
    try testing.expectError(error.GssHostNameMissing, Exchange.start(&fake_api, "postgres", "[]", AUTH_FLAGS));
    // bounded: one over MAX_SRVNAME_LEN, the hostile-length detector.
    var long_srv: [MAX_SRVNAME_LEN + 1]u8 = undefined;
    @memset(&long_srv, 's');
    try testing.expectError(error.GssInitFailed, Exchange.start(&fake_api, &long_srv, "h", AUTH_FLAGS));
    // bounded: one over MAX_HOST_LEN, the hostile-length detector.
    var long_host: [MAX_HOST_LEN + 1]u8 = undefined;
    @memset(&long_host, 'h');
    try testing.expectError(error.GssInitFailed, Exchange.start(&fake_api, "postgres", &long_host, AUTH_FLAGS));
    // At both limits the name is built.
    var ex = try Exchange.start(&fake_api, long_srv[0..MAX_SRVNAME_LEN], long_host[0..MAX_HOST_LEN], AUTH_FLAGS);
    ex.deinit();
}

test "gss: a credential probe answers from the mechanism" {
    try testing.expect(try haveCredentials(&fake_api, farDeadline()));
    test_mechanism.store(@backingInt(Mechanism.fake_no_credentials), .release);
    defer test_mechanism.store(@backingInt(Mechanism.system), .release);
    try testing.expect(!try haveCredentials(&fake_api, farDeadline()));
}

test "gss: a no-credentials answer is reused for its window, a yes never is" {
    test_mechanism.store(@backingInt(Mechanism.fake_no_credentials), .release);
    defer test_mechanism.store(@backingInt(Mechanism.system), .release);
    forgetNoCredentials();
    try testing.expect(!try haveCredentials(&fake_api, farDeadline()));
    // Reused: answered with no library call, so a deadline already past
    // cannot time it out.
    try testing.expect(!try haveCredentials(&fake_api, compat.nanoTimestamp() - 1));
    // Forgotten: the call is made again, and the past deadline ends it.
    forgetNoCredentials();
    try testing.expectError(error.GssTimedOut, haveCredentials(&fake_api, compat.nanoTimestamp() - 1));
    // A different mechanism (credentials present) is a different question;
    // its "yes" is not reused.
    test_mechanism.store(@backingInt(Mechanism.fake), .release);
    try testing.expect(try haveCredentials(&fake_api, farDeadline()));
    try testing.expectError(error.GssTimedOut, haveCredentials(&fake_api, compat.nanoTimestamp() - 1));
}

test "gss: library calls reuse the worker threads instead of starting one per call" {
    _ = try haveCredentials(&fake_api, farDeadline());
    const before = workerCount();
    try testing.expect(before >= 1 and before <= MAX_WORKERS);
    // bounded: two hundred sequential probes, a constant.
    for (0..200) |_| _ = try haveCredentials(&fake_api, farDeadline());
    try testing.expectEqual(before, workerCount());
}

test "gss: an exchange past its deadline is GssTimedOut, and the call frees itself" {
    tls.clearFailure();
    var ex = try Exchange.start(&fake_api, "postgres", "h", AUTH_FLAGS);
    defer ex.deinit();
    try testing.expectError(error.GssTimedOut, ex.step("", compat.nanoTimestamp() - 1));
    try testing.expect(ex.shared == null);
    try testing.expect(std.mem.find(u8, tls.takeFailure().?.text(), "connect budget") != null);
}

test "gss: packets wrap and unwrap through the session, every length checked" {
    var ex = try Exchange.start(&fake_api, "postgres", "h", ENC_FLAGS);
    defer ex.deinit();
    _ = try ex.step("", farDeadline());
    _ = try ex.step("FAKE-GSS-ACCEPT", farDeadline());
    const session = try Session.create(testing.allocator, &fake_api, ex.takeContext().?);
    defer session.destroy(testing.allocator);
    try testing.expectEqual(MAX_PACKET_PAYLOAD - 1, session.max_input);

    const frame = try session.wrapInto("hello");
    try testing.expectEqualSlices(u8, &.{ 0, 0, 0, 6, 'W', 'h', 'e', 'l', 'l', 'o' }, frame);

    // Feed the frame back as a received packet, in two pieces.
    try testing.expectEqual(@as(usize, 4), try session.wanted());
    @memcpy(session.recvSlot(4), frame[0..4]);
    session.recv_len += 4;
    try testing.expectEqual(@as(usize, 6), try session.wanted());
    @memcpy(session.recvSlot(6), frame[4..10]);
    session.recv_len += 6;
    try testing.expectEqual(@as(usize, 0), try session.wanted());
    try session.openPacket();
    try testing.expectEqualStrings("hello", session.pending());
    session.consume(5);
    try testing.expectEqual(@as(usize, 0), session.pending().len);

    // A packet length one over the protocol's limit is refused by name.
    std.mem.writeInt(u32, session.recv[0..4], @intCast(MAX_PACKET_PAYLOAD + 1), .big);
    session.recv_len = 4;
    try testing.expectError(error.GssPacketTooLarge, session.wanted());
    // At the limit it is read.
    session.failed = false;
    std.mem.writeInt(u32, session.recv[0..4], @intCast(MAX_PACKET_PAYLOAD), .big);
    try testing.expectEqual(MAX_PACKET_PAYLOAD, try session.wanted());

    // A packet without confidentiality is refused.
    std.mem.writeInt(u32, session.recv[0..4], 3, .big);
    @memcpy(session.recv[4..7], "Pab");
    session.recv_len = 7;
    try testing.expectError(error.GssNotConfidential, session.openPacket());
    // A defective one too.
    std.mem.writeInt(u32, session.recv[0..4], 1, .big);
    session.recv[4] = 'Z';
    session.recv_len = 5;
    try testing.expectError(error.GssUnwrapFailed, session.openPacket());
}

test "gss: errorMessage reads the M field of an ErrorResponse body" {
    try testing.expectEqualStrings("no pg_hba.conf entry", errorMessage("SFATAL\x00C28000\x00Mno pg_hba.conf entry\x00\x00"));
    try testing.expectEqualStrings("", errorMessage("SFATAL\x00"));
    try testing.expectEqualStrings("", errorMessage("SFATAL"));
    try testing.expectEqualStrings("", errorMessage(""));
}

test "gss: the stand-in loads through the seam, and a withheld library is GssUnavailable by name" {
    test_mechanism.store(@backingInt(Mechanism.fake), .release);
    defer test_mechanism.store(@backingInt(Mechanism.system), .release);
    try testing.expect(try load() == &fake_api);
    test_mechanism.store(@backingInt(Mechanism.missing), .release);
    tls.clearFailure();
    try testing.expectError(error.GssUnavailable, load());
    try testing.expect(std.mem.find(u8, tls.takeFailure().?.text(), "GSSAPI library") != null);
}

test "gss: the host's library loads with every function this driver calls" {
    // Every supported build host has one (GSS.framework on macOS; the CI and
    // development Linux images carry libgssapi_krb5). A host without it would
    // see GssUnavailable here, and that is the path the seam test covers.
    const api = try load();
    var minor: u32 = 0;
    var text: Buffer = .{};
    var msg_ctx: u32 = 0;
    try testing.expect(!isError(api.display_status(&minor, GSS_S_NO_CRED, GSS_C_GSS_CODE, null, &msg_ctx, &text)));
    try testing.expect(text.bytes().len > 0);
    _ = api.release_buffer(&minor, &text);
}
