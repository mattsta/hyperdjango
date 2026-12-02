const std = @import("std");
const lib = @import("lib.zig");
const Buffer = @import("buffer").Buffer;

const proto = lib.proto;
const Reader = lib.Reader;
const Stream = lib.Stream;
const gss = lib.gss;
const compat = @import("pg.zig");

const Allocator = std.mem.Allocator;

const Opts = lib.Conn.AuthOpts;

// Declared directly (not via std.c) so the symbol resolves on every libc we
// target; std.c compiles it out for glibc < 2.28-era version floors.
extern "c" fn getentropy(buf: [*]u8, len: usize) c_int;

// Weird return (but Zig has no error payloads, so..)
// null on success
// a []const on a PG error
//   - can be be passed to  proto.Error.parse(owned)
//   - is only valid until the next call to reader.read()
//     (we expect our caller to clone the value)
// a normal zig error on any other error
pub fn auth(stream: *Stream, buf: *Buffer, reader: *Reader, opts: Opts) !?[]const u8 {
    try reader.startFlow(null, opts.timeout);

    // ignore errors on endFlow, because it's troublesome to handle, and only
    // something really bad (like OOM) can happen, and that'll surface again
    // as soon as the app tries to use the connection.
    defer reader.endFlow() catch {};

    {
        // write our startup message
        const startup_message = proto.StartupMessage{
            .username = opts.username,
            .application_name = opts.application_name,
            .database = opts.database orelse opts.username,
            .params = opts.startup_parameters,
        };

        buf.resetRetainingCapacity();
        try startup_message.write(buf);
        try stream.writeAll(buf.string());
    }

    // read the server's response
    {
        const msg = try reader.next();
        switch (msg.type) {
            'R' => {},
            'E' => return msg.data,
            else => return error.UnexpectedDBMessage,
        }

        const request = try proto.AuthenticationRequest.parse(msg.data);
        // channel_binding=require: only a SCRAM exchange bound to the TLS
        // session authenticates the server; anything else is refused before a
        // password is sent (libpq's rule).
        if (opts.channel_binding == .require) switch (request) {
            .sasl => |sasl| if (!sasl.scram_sha_256_plus or !stream.isTls()) {
                lib.tls.note("channel binding is required, but the server did not offer SCRAM-SHA-256-PLUS on a TLS connection", .{});
                return error.ChannelBindingRequired;
            },
            else => {
                lib.tls.note("channel binding is required, but the server authenticated without SCRAM", .{});
                return error.ChannelBindingRequired;
            },
        };
        switch (request) {
            .ok => return null,
            .sasl => |sasl| if (try saslAuth(sasl, stream, buf, reader, opts)) |raw_pg_err| {
                return raw_pg_err;
            },
            .md5 => |salt| try md5PasswordAuth(salt, stream, buf, opts),
            .password => try passwordAuth(opts.password orelse "", stream, buf),
            // GSSAPI reads the server's AuthenticationOk itself: it is what
            // ends the token exchange.
            .gss, .sspi => return gssAuth(stream, buf, reader, opts),
            .gss_continue => return error.UnexpectedDBMessage,
        }
    }

    {
        // if we're here, it's because we sent more data to the server (e.g. a password)
        // and we're now waiting for a reply, server should send a final auth ok message
        const msg = try reader.next();
        switch (msg.type) {
            'R' => {},
            'E' => return msg.data,
            else => return error.UnexpectedDBMessage,
        }

        switch (try proto.AuthenticationRequest.parse(msg.data)) {
            .ok => return null,
            else => return error.UnexpectedDBMessage,
        }
    }
}

/// The SCRAM GS2 channel-binding flag (RFC 5802 §7): `p` binds the exchange
/// to the TLS session (SCRAM-SHA-256-PLUS); `y` says the client could bind
/// but the server did not offer it (so a stripped offer is detected); `n` says
/// the client does not bind (no TLS, or channel_binding=disable).
const Gs2 = enum {
    n,
    y,
    p,

    fn header(self: Gs2) []const u8 {
        return switch (self) {
            .n => "n,,",
            .y => "y,,",
            .p => "p=tls-server-end-point,,",
        };
    }

    /// libpq's choice (pg_SASL_init, build_client_first_message): bind
    /// whenever the session is TLS, binding is not disabled and the server
    /// offered SCRAM-SHA-256-PLUS. Whether the certificate yields end-point
    /// data is NOT part of the choice: a certificate that yields none fails
    /// the bound exchange rather than turning it into an unbound one, which
    /// is what an attacker presenting an Ed25519 certificate would want.
    fn choose(tls: bool, binding: lib.tls.ChannelBinding, plus_offered: bool) Gs2 {
        if (!tls or binding == .disable) return .n;
        return if (plus_offered) .p else .y;
    }
};

fn saslAuth(req: proto.AuthenticationRequest.SASL, stream: *Stream, buf: *Buffer, reader: *Reader, opts: Opts) !?[]const u8 {
    const gs2 = Gs2.choose(stream.isTls(), opts.channel_binding, req.scram_sha_256_plus);
    // `auth` refused require without a bound offer; said again where the
    // mechanism is chosen, so no path here sends an unbound exchange under it.
    if (opts.channel_binding == .require and gs2 != .p) {
        lib.tls.note("channel binding is required, but the exchange would not be bound to a TLS session", .{});
        return error.ChannelBindingRequired;
    }
    if (gs2 != .p and !req.scram_sha_256) {
        return error.UnexpectedDBMessage;
    }
    // bounded: EVP_MAX_MD_SIZE, the largest digest tls-server-end-point uses.
    var end_point_buf: [64]u8 = undefined;
    const end_point: []const u8 = if (gs2 == .p) stream.serverEndPoint(&end_point_buf) orelse {
        lib.tls.note("the server offered SCRAM-SHA-256-PLUS, but its certificate's signature names no digest for tls-server-end-point channel binding (an Ed25519 or Ed448 certificate); nothing was sent. libpq refuses this too; channel_binding=disable authenticates without binding", .{});
        return if (opts.channel_binding == .require) error.ChannelBindingRequired else error.ChannelBindingUnavailable;
    } else "";
    // bounded: this backs a FixedBufferAllocator, so it is not written into directly - every
    // allocation from it that would not fit returns OutOfMemory, which travels out of saslAuth
    // as an error. A server that answers the SCRAM exchange with an oversized nonce or salt
    // therefore fails the handshake instead of overflowing anything.
    var sasl_buf: [1024]u8 = undefined;
    var fba = std.heap.FixedBufferAllocator.init(&sasl_buf);
    var sasl = try SASL.init(fba.allocator(), gs2.header());

    {
        // send the client initial response
        const msg = proto.SASLInitialResponse{
            .response = sasl.client_first_message,
            .mechanism = if (gs2 == .p) "SCRAM-SHA-256-PLUS" else "SCRAM-SHA-256",
        };
        buf.resetRetainingCapacity();
        try msg.write(buf);
        try stream.writeAll(buf.string());
    }

    {
        // read the server continue response
        const msg = try reader.next();
        switch (msg.type) {
            'R' => {},
            'E' => return msg.data,
            else => return error.InvalidSASLFlow,
        }
        const c = try proto.AuthenticationSASLContinue.parse(msg.data);
        try sasl.serverResponse(c.data);
    }

    {
        // send the client final response
        const msg = proto.SASLResponse{
            .data = try sasl.clientFinalMessage(opts.password orelse "", end_point),
        };
        buf.resetRetainingCapacity();
        try msg.write(buf);
        try stream.writeAll(buf.string());
    }

    {
        // read the server final response
        const msg = try reader.next();
        switch (msg.type) {
            'R' => {},
            'E' => return msg.data,
            else => return error.InvalidSASLFlow,
        }
        const final = try proto.AuthenticationSASLFinal.parse(msg.data);
        try sasl.verifyServerFinal(final.data);
    }
    return null;
}

/// GSSAPI authentication, libpq's pg_GSS_startup / pg_GSS_continue: a
/// context toward `krbsrvname@host` with mutual authentication (and
/// delegation under `gssdelegation=1`); each token the library produces goes
/// to the server as a GSSResponse, each AuthenticationGSSContinue's token
/// back into the library, until the server says AuthenticationOk — which is
/// refused if it comes before the context has authenticated the server.
/// Every library call is bounded by the connect's deadline (`gss.zig`).
fn gssAuth(stream: *Stream, buf: *Buffer, reader: *Reader, opts: Opts) !?[]const u8 {
    const api = try gss.load();
    const deadline_ns = if (opts.deadline_ns != 0)
        opts.deadline_ns
    else
        compat.nanoTimestamp() + @as(i128, opts.timeout) * std.time.ns_per_ms;
    var flags = gss.AUTH_FLAGS;
    if (opts.gss.delegation) flags |= gss.GSS_C_DELEG_FLAG;
    var exchange = try gss.Exchange.start(api, opts.gss.srvname, opts.gss_host, flags);
    defer exchange.deinit();
    // The server's last token, read from the reader's buffer: `step` copies
    // it before the next read can overwrite it.
    var input: []const u8 = &.{};
    while (true) {
        const out = try exchange.step(input, deadline_ns);
        if (out.len > 0) {
            const response = proto.SASLResponse{ .data = out };
            buf.resetRetainingCapacity();
            try response.write(buf);
            try stream.writeAll(buf.string());
        }
        const msg = try reader.next();
        switch (msg.type) {
            'R' => {},
            'E' => return msg.data,
            else => return error.UnexpectedDBMessage,
        }
        switch (try proto.AuthenticationRequest.parse(msg.data)) {
            .ok => {
                if (!exchange.complete) {
                    lib.tls.note("the server accepted the session before the GSSAPI exchange had authenticated it (mutual authentication incomplete)", .{});
                    return error.GssMutualAuthIncomplete;
                }
                return null;
            },
            .gss_continue => |token| {
                if (exchange.complete) {
                    lib.tls.note("the server sent a GSSAPI token after the exchange was complete", .{});
                    return error.UnexpectedDBMessage;
                }
                if (token.len > gss.MAX_TOKEN_LEN) {
                    lib.tls.note("the server sent a GSSAPI token of {d} bytes, more than the {d} the protocol carries", .{ token.len, gss.MAX_TOKEN_LEN });
                    return error.GssTokenTooLarge;
                }
                input = token;
            },
            else => return error.UnexpectedDBMessage,
        }
    }
}

fn md5PasswordAuth(salt: []const u8, stream: *Stream, buf: *Buffer, opts: Opts) !void {
    // bounded: exactly the 16 bytes an MD5 digest occupies.
    var hash: [16]u8 = undefined;
    {
        var hasher = std.crypto.hash.Md5.init(.{});
        hasher.update(opts.password orelse "");
        hasher.update(opts.username);
        hasher.final(&hash);
    }

    {
        const hex_hash = std.fmt.bytesToHex(&hash, .lower);
        var hasher = std.crypto.hash.Md5.init(.{});
        hasher.update(&hex_hash);
        hasher.update(salt);
        hasher.final(&hash);
    }
    // bounded: the literal "md5" and the 32 hex characters of a 16-byte digest - exactly 35,
    // with no length from outside involved.
    var hashed_password: [35]u8 = undefined;
    // bounded: "md5" plus bytesToHex of a [16]u8 is exactly 35 characters, the size of the
    // destination.
    const password = try std.mem.print(&hashed_password, "md5{s}", .{&std.fmt.bytesToHex(&hash, .lower)});
    try passwordAuth(password, stream, buf);
}

fn passwordAuth(password: []const u8, stream: *Stream, buf: *Buffer) !void {
    buf.resetRetainingCapacity();
    const pw = proto.PasswordMessage{ .password = password };
    try pw.write(buf);
    try stream.writeAll(buf.string());
}

const SASL = struct {
    allocator: Allocator,
    client_first_message: []u8,
    /// Bytes of the GS2 header at the front of `client_first_message`.
    gs2_header_len: usize,
    auth_message: ?[]const u8 = null,
    salted_password: ?[32]u8 = null,
    server_response: ?ServerResponse = null,

    const Base64Encoder = std.base64.standard.Encoder;
    const Base64Decoder = std.base64.standard.Decoder;

    pub fn init(allocator: Allocator, gs2_header: []const u8) !SASL {
        // bounded: 18 random bytes, the client nonce this implementation generates; the length
        // is this code's own choice, not an input's.
        var nonce: [18]u8 = undefined;
        // libc getentropy, not arc4random_buf: arc4random_buf only exists in
        // glibc >= 2.36, so referencing it breaks builds targeting older
        // Linux. getentropy is everywhere we build (macOS 10.12+, glibc
        // 2.25+, musl) and cannot short-read below its 256-byte cap.
        if (getentropy(&nonce, nonce.len) != 0) return error.EntropyUnavailable;

        // gs2 header, then the bare message "n=,r=<nonce>" (24 base64 chars).
        const bare_len = 5 + 24;
        var client_first_message = try allocator.alloc(u8, gs2_header.len + bare_len);
        @memcpy(client_first_message[0..gs2_header.len], gs2_header);
        @memcpy(client_first_message[gs2_header.len..][0..5], "n=,r=");
        _ = Base64Encoder.encode(client_first_message[gs2_header.len + 5 ..], &nonce);

        return .{
            .allocator = allocator,
            .client_first_message = client_first_message,
            .gs2_header_len = gs2_header.len,
        };
    }

    pub fn serverResponse(self: *SASL, data: []const u8) !void {
        if (data.len < 8) {
            return error.InvalidLength;
        }

        // Specification states the attribute positions are fixed, so we expect r=X,s=Y,i=Z
        if (data[0] != 'r' or data[1] != '=') {
            return error.InvalidNoncePrefix;
        }

        const owned = try self.allocator.dupe(u8, data);

        var res = ServerResponse{
            .raw = owned,
            .nonce = undefined,
            .base64_salt = undefined,
            .iterations = undefined,
        };

        var pos: usize = 2;
        {
            const sep = std.mem.findScalarPos(u8, owned, pos, ',') orelse return error.MissingSalt;
            res.nonce = owned[2..sep];
            pos = sep + 1;
        }

        {
            const value_start = pos + 2;
            if (owned.len < value_start or owned[pos] != 's' or owned[pos + 1] != '=') {
                return error.InvalidSaltPrefix;
            }
            pos = value_start;

            const sep = std.mem.findScalarPos(u8, owned, pos, ',') orelse return error.MissingIterations;
            res.base64_salt = owned[pos..sep];
            pos = sep + 1;
        }

        {
            const value_start = pos + 2;
            if (owned.len < value_start or owned[pos] != 'i' or owned[pos + 1] != '=') {
                return error.InvalidIterationPrefix;
            }
            pos = value_start;
            const sep = std.mem.findScalarPos(u8, owned, pos, ',') orelse owned.len;
            res.iterations = std.fmt.parseInt(u32, owned[pos..sep], 10) catch return error.InvalidIteration;
        }

        self.server_response = res;
    }

    /// `cbind_data`: the channel-binding data when the GS2 header is `p`,
    /// empty otherwise. The final message's `c=` is base64(GS2 header ++ it).
    pub fn clientFinalMessage(self: *SASL, password: []const u8, cbind_data: []const u8) ![]const u8 {
        const sr = self.server_response orelse return error.MissingServerResponse;
        const allocator = self.allocator;

        const salt = blk: {
            const s = try allocator.alloc(u8, try Base64Decoder.calcSizeForSlice(sr.base64_salt));
            try Base64Decoder.decode(s, sr.base64_salt);
            break :blk s;
        };

        const gs2_header = self.client_first_message[0..self.gs2_header_len];
        const cbind_input = try allocator.alloc(u8, gs2_header.len + cbind_data.len);
        @memcpy(cbind_input[0..gs2_header.len], gs2_header);
        @memcpy(cbind_input[gs2_header.len..], cbind_data);
        const cbind = try allocator.alloc(u8, Base64Encoder.calcSize(cbind_input.len));
        _ = Base64Encoder.encode(cbind, cbind_input);
        const unproved = try allocator.print("c={s},r={s}", .{ cbind, sr.nonce });
        const auth_message = try allocator.print("{s},{s},{s}", .{ self.client_first_message[self.gs2_header_len..], sr.raw, unproved });
        const salted_password = blk: {
            // bounded: exactly the 32 bytes pbkdf2 is asked to derive, which it fills by this
            // array's own length.
            var buf: [32]u8 = undefined;
            try std.crypto.pwhash.pbkdf2(&buf, password, salt, sr.iterations, std.crypto.auth.hmac.sha2.HmacSha256);
            break :blk buf;
        };

        const proof = blk: {
            // bounded: exactly the 32 bytes an HMAC-SHA-256 or SHA-256 digest occupies, written
            // by a std.crypto call that takes this array by its own length.
            var client_key: [32]u8 = undefined;
            std.crypto.auth.hmac.sha2.HmacSha256.create(&client_key, "Client Key", &salted_password);

            // bounded: exactly the 32 bytes an HMAC-SHA-256 or SHA-256 digest occupies, written
            // by a std.crypto call that takes this array by its own length.
            var stored_key: [32]u8 = undefined;
            std.crypto.hash.sha2.Sha256.hash(&client_key, &stored_key, .{});

            // bounded: exactly the 32 bytes an HMAC-SHA-256 or SHA-256 digest occupies, written
            // by a std.crypto call that takes this array by its own length.
            var client_signature: [32]u8 = undefined;
            std.crypto.auth.hmac.sha2.HmacSha256.create(&client_signature, auth_message, &stored_key);

            // bounded: the XOR of two 32-byte keys, iterated by those arrays' own lengths.
            var proof: [32]u8 = undefined;
            for (client_key, client_signature, 0..) |ck, cs, i| {
                proof[i] = ck ^ cs;
            }

            // bounded: base64 of 32 bytes is exactly 44 characters, and the encoder is given
            // this array by its own length.
            var encoded_proof: [44]u8 = undefined;
            _ = Base64Encoder.encode(&encoded_proof, &proof);
            break :blk encoded_proof;
        };

        self.auth_message = auth_message;
        self.salted_password = salted_password;
        return allocator.print("{s},p={s}", .{ unproved, proof });
    }

    pub fn verifyServerFinal(self: *SASL, data: []const u8) !void {
        if (data.len < 46) {
            return error.InvalidLength;
        }
        const auth_message = self.auth_message orelse return error.MissingAutMessage;
        const salted_password = if (self.salted_password) |*sp| sp else return error.MissingSaltedPassword;

        const computed_signature = blk: {
            // bounded: exactly the 32 bytes an HMAC-SHA-256 or SHA-256 digest occupies, written
            // by a std.crypto call that takes this array by its own length.
            var server_key: [32]u8 = undefined;
            std.crypto.auth.hmac.sha2.HmacSha256.create(&server_key, "Server Key", salted_password);

            // bounded: exactly the 32 bytes an HMAC-SHA-256 or SHA-256 digest occupies, written
            // by a std.crypto call that takes this array by its own length.
            var server_signature: [32]u8 = undefined;
            std.crypto.auth.hmac.sha2.HmacSha256.create(&server_signature, auth_message, &server_key);

            // bounded: base64 of 32 bytes is exactly 44 characters, and the encoder is given
            // this array by its own length.
            var encoded_signature: [44]u8 = undefined;
            _ = Base64Encoder.encode(&encoded_signature, &server_signature);
            break :blk encoded_signature;
        };

        // don't tell me about timing leaks unless there's also something in std to deal with it
        if (std.mem.eql(u8, &computed_signature, data[2..]) == false) {
            return error.InvalidServerSignature;
        }
    }
};

pub const ServerResponse = struct {
    raw: []const u8,
    nonce: []const u8,
    base64_salt: []const u8,
    iterations: u32,
};

const t = @import("lib.zig").testing;
test "SASL: init" {
    defer t.reset();
    var sasl1 = try SASL.init(t.arena.allocator(), "n,,");

    try t.expectString("n,,n=,r=", sasl1.client_first_message[0..8]);

    var sasl2 = try SASL.init(t.arena.allocator(), "n,,");
    try t.expectString("n,,n=,r=", sasl2.client_first_message[0..8]);

    var sasl3 = try SASL.init(t.arena.allocator(), "n,,");
    try t.expectString("n,,n=,r=", sasl3.client_first_message[0..8]);

    var sasl4 = try SASL.init(t.arena.allocator(), "n,,");
    try t.expectString("n,,n=,r=", sasl4.client_first_message[0..8]);

    // The nonce should be random. It's unlikely that if we generate 4, we'd get
    // the same value at a given byte.
    const nonce1 = sasl1.client_first_message[8..];
    const nonce2 = sasl2.client_first_message[8..];
    const nonce3 = sasl3.client_first_message[8..];
    const nonce4 = sasl4.client_first_message[8..];
    for (0..18) |i| {
        try t.expectEqual(true, nonce1[i] != nonce2[i] or
            nonce2[i] != nonce3[i] or
            nonce1[i] != nonce3[i] or
            nonce3[i] != nonce4[i] or
            nonce1[i] != nonce4[i] or
            nonce2[i] != nonce4[i]);
    }
}

test "SASL: serverResponse invalid" {
    //invalid response
    const InvalidTest = struct {
        input: []const u8,
        expected: anyerror,
    };

    const test_cases = [_]InvalidTest{
        .{ .input = "", .expected = error.InvalidLength },
        .{ .input = "r", .expected = error.InvalidLength },
        .{ .input = "r=", .expected = error.InvalidLength },
        .{ .input = "s=abc,r=123,i=32", .expected = error.InvalidNoncePrefix },
        .{ .input = "r=abc123,i=32,s=aaa", .expected = error.InvalidSaltPrefix },
        .{ .input = "r=abc123,s=aaa,x=32", .expected = error.InvalidIterationPrefix },
        .{ .input = "r=abc123", .expected = error.MissingSalt },
        .{ .input = "r=abc123,s=aaaa", .expected = error.MissingIterations },
        .{ .input = "r=abc123,s=aaaa,i=123a", .expected = error.InvalidIteration },
    };

    defer t.reset();
    var sasl = try SASL.init(t.arena.allocator(), "n,,");

    for (test_cases) |tc| {
        try t.expectError(tc.expected, sasl.serverResponse(tc.input));
        try t.expectEqual(null, sasl.server_response);
    }
}

test "SASL: serverResponse" {
    defer t.reset();
    var sasl = try SASL.init(t.arena.allocator(), "n,,");

    try sasl.serverResponse("r=abc123,s=aaaaxa,i=4096");
    try t.expectString("abc123", sasl.server_response.?.nonce);
    try t.expectString("aaaaxa", sasl.server_response.?.base64_salt);
    try t.expectEqual(4096, sasl.server_response.?.iterations);
}

test "SASL: a channel-bound first message carries the p= GS2 header, and the final message binds its data" {
    defer t.reset();
    var sasl = try SASL.init(t.arena.allocator(), "p=tls-server-end-point,,");
    try t.expectString("p=tls-server-end-point,,n=,r=", sasl.client_first_message[0..29]);
    try sasl.serverResponse("r=abc123,s=YWFhYQ==,i=16");
    const final = try sasl.clientFinalMessage("pw", "\x01\x02");
    // c= is base64("p=tls-server-end-point,," ++ "\x01\x02")
    var expected_buf: [64]u8 = undefined;
    const expected = std.base64.standard.Encoder.encode(&expected_buf, "p=tls-server-end-point,,\x01\x02");
    try std.testing.expect(std.mem.startsWith(u8, final, "c="));
    try t.expectString(expected, final[2 .. 2 + expected.len]);
    // The auth message is over the BARE first message (no GS2 header).
    try std.testing.expect(std.mem.startsWith(u8, sasl.auth_message.?, "n=,r="));
}

test "SASL: the GS2 flag follows TLS, channel_binding and the offer, never whether the certificate yields end-point data" {
    // Over TLS with PLUS offered the exchange is bound (`p`) under prefer and
    // require alike; a certificate that then yields no end point fails the
    // exchange (saslAuth), it does not choose `n`.
    try std.testing.expectEqual(Gs2.p, Gs2.choose(true, .prefer, true));
    try std.testing.expectEqual(Gs2.p, Gs2.choose(true, .require, true));
    // TLS, binding wanted, no PLUS offer: `y`, so a stripped offer is detected.
    try std.testing.expectEqual(Gs2.y, Gs2.choose(true, .prefer, false));
    // No TLS, or binding disabled: `n`.
    try std.testing.expectEqual(Gs2.n, Gs2.choose(false, .prefer, true));
    try std.testing.expectEqual(Gs2.n, Gs2.choose(true, .disable, true));
}
