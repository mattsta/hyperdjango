const std = @import("std");
const lib = @import("lib.zig");
const Buffer = @import("buffer").Buffer;

const proto = lib.proto;
const Conn = lib.Conn;
const Reader = lib.Reader;
const NotificationResponse = lib.proto.NotificationResponse;

const Stream = lib.Stream;
const Allocator = std.mem.Allocator;

const ListenError = union(enum) {
    err: anyerror,
    pg: lib.proto.Error,
};

pub const Listener = struct {
    err: ?ListenError = null,
    closed: bool = false,

    _stream: Stream,

    // A buffer used for writing to PG. This can grow dynamically as needed.
    _buf: Buffer,

    // Used to read data from PG. Has its own buffer which can grow dynamically
    _reader: Reader,

    // If we get a PG error, we'll return a LIstenError.pg, and we'll own its
    // memory.
    _err_data: ?[]const u8 = null,

    _allocator: Allocator,

    /// A LISTEN connection on the transport of an authenticated `conn` (one
    /// `Conn.connect` chose: its host, its TLS session). `conn` is consumed.
    pub fn adopt(conn: *Conn) Listener {
        const allocator = conn._allocator;
        const transport = conn.intoTransport();
        return .{
            ._buf = transport.buf,
            ._stream = transport.stream,
            ._reader = transport.reader,
            ._allocator = allocator,
        };
    }

    /// Connect to `opts`'s target and authenticate, by the connect budget
    /// `opts.connect_timeout_ms` (or the driver default) — name lookup, TLS
    /// and the startup exchange all inside it.
    pub fn openAndAuth(allocator: Allocator, opts: Conn.Opts, ao: Conn.AuthOpts, tls_source: ?*lib.tls.Source) !Listener {
        const budget = if (opts.connect_timeout_ms > 0) opts.connect_timeout_ms else lib.conn.DEFAULT_CONNECT_BUDGET_MS;
        const deadline = @import("pg.zig").nanoTimestamp() + @as(i128, budget) * std.time.ns_per_ms;
        var conn = try Conn.connect(allocator, opts, ao, tls_source, deadline, null);
        return adopt(&conn);
    }

    pub fn deinit(self: *Listener) void {
        if (self._err_data) |err_data| {
            self._allocator.free(err_data);
        }
        self._buf.deinit();
        self._reader.deinit();

        self.stop();
    }

    /// Close the connection. Over TLS only the thread that reads the listener
    /// may call it: an SSL session is one thread's at a time. (Clear text, a
    /// second thread may, to wake a reader parked in `next`.)
    pub fn stop(self: *Listener) void {
        if (@atomicRmw(bool, &self.closed, .Xchg, true, .monotonic) == true) {
            return;
        }

        // try to send a Terminate to the DB
        self._stream.sendTerminate();
        self._stream.closeWith(self._allocator);
    }

    const ListenOpts = struct {
        timeout: u32 = 0,
    };
    // Build + write a `LISTEN "channel"` or `UNLISTEN "channel"` simple-query
    // message. Neither takes parameters, so the identifier is quoted by hand
    // (every `"` doubled). This does NOT read the response — callers either
    // read C/Z synchronously (`listen`) or consume it generically from the
    // read loop (`sendListen`/`sendUnlisten`, used by the multiplexed
    // listener).
    //
    // The buffer is sized from the name it is handed, not from the 63 bytes
    // PostgreSQL keeps of one: a longer name gets the statement it asked for
    // (the server truncates it), never a write past a capacity reserved for
    // a shorter one.
    fn writeChannelCommand(self: *Listener, comptime verb: []const u8, channel: []const u8) !void {
        const buf = &self._buf;
        buf.reset();

        // The message: 'Q', the u32 length field, then the statement — the
        // verb, ` "`, the name with every quote doubled, `"`, NUL.
        const doubled = std.mem.count(u8, channel, "\"");
        const statement_len = verb.len + 2 + channel.len + doubled + 2;
        try buf.ensureTotalCapacity(1 + 4 + statement_len);
        buf.writeByteAssumeCapacity('Q');

        var len_view = try buf.skip(4);

        buf.writeAssumeCapacity(verb ++ " \"");
        for (channel) |c| {
            if (c == '"') {
                buf.writeAssumeCapacity("\"\"");
            } else {
                buf.writeByteAssumeCapacity(c);
            }
        }
        buf.writeByteAssumeCapacity('"');
        buf.writeByteAssumeCapacity(0);

        // The length field counts itself and the statement. A name too long
        // for a u32 is refused, never wrapped into a length describing a
        // different message.
        len_view.writeIntBig(u32, try lib.types.wireLenU32(4 + statement_len));

        try self._stream.writeAll(buf.string());
    }

    fn writeListen(self: *Listener, channel: []const u8) !void {
        return self.writeChannelCommand("LISTEN", channel);
    }

    pub fn listen(self: *Listener, channel: []const u8, opts: ListenOpts) !void {
        try self.writeListen(channel);

        {
            // we expect a command complete ('C')
            const msg = try self.read();
            switch (msg.type) {
                'C' => {},
                else => return error.UnexpectedDBMessage,
            }
        }

        {
            // followed by a ReadyForQuery ('Z')
            const msg = try self.read();
            switch (msg.type) {
                'Z' => {},
                else => return error.UnexpectedDBMessage,
            }
        }

        try self._reader.startFlow(null, opts.timeout);
    }

    // ── Multiplexed-listener API ─────────────────────────────────────────
    //
    // A single Listener can LISTEN on many channels and demultiplex the
    // notifications by name (PostgreSQL tags every NotificationResponse with
    // its channel). db.zig uses this to run ONE connection+thread per database
    // instead of one per channel. The read loop consumes ALL message types, so
    // a LISTEN's C/Z acknowledgement is issued fire-and-forget and swallowed
    // generically — no synchronous request/response pairing to race against
    // asynchronous notifications.

    /// Arm a read timeout so the demux loop wakes periodically to add new
    /// channels and observe shutdown even when no notification arrives.
    pub fn setReadTimeout(self: *Listener, timeout_ms: u32) !void {
        try self._reader.startFlow(null, timeout_ms);
    }

    /// Issue `LISTEN "channel"` without reading its response (the demux loop
    /// consumes the C/Z generically). Safe to interleave with notifications.
    pub fn sendListen(self: *Listener, channel: []const u8) !void {
        try self.writeListen(channel);
    }

    /// Issue `UNLISTEN "channel"` without reading its response, as
    /// `sendListen` does. A notification the server queued for the channel
    /// before it read the UNLISTEN can still arrive after it; the caller of
    /// `nextDemux` drops such a notification by name.
    pub fn sendUnlisten(self: *Listener, channel: []const u8) !void {
        try self.writeChannelCommand("UNLISTEN", channel);
    }

    pub const DemuxResult = union(enum) {
        notification: NotificationResponse, // 'A' — demux by .channel
        // 'Z' — the server has finished one statement this connection sent
        // (a LISTEN or UNLISTEN, succeeded or refused), in the order sent.
        // The ReadyForQuery that ends authentication is consumed by `auth`.
        ready_for_query,
        other, // C/N/S/K — command tags / notices / status; ignore
        pg_error: []const u8, // 'E' — server error payload
        timed_out, // read timeout elapsed (SO_RCVTIMEO) — benign, retry
        closed, // connection dropped / fatal read error — caller reconnects
    };

    /// Read + classify the next protocol message for the multiplexed loop,
    /// distinguishing a benign read timeout from a dead connection. Buffered
    /// messages are returned before the socket is touched (so back-to-back
    /// notifications drain without blocking); a socket read then blocks up to
    /// the configured timeout.
    pub fn nextDemux(self: *Listener) DemuxResult {
        const msg = self._reader.next() catch |err| switch (err) {
            // The SO_RCVTIMEO wakeup this loop arms for, or a signal that
            // landed before any byte moved. Neither says anything about the
            // connection, so go round again.
            error.SocketTimedOut, error.Interrupted => return .timed_out,
            else => return .closed,
        };
        return switch (msg.type) {
            'A' => .{ .notification = NotificationResponse.parse(msg.data) catch return .other },
            'Z' => .ready_for_query,
            'E' => .{ .pg_error = msg.data },
            else => .other,
        };
    }

    pub fn next(self: *Listener) ?NotificationResponse {
        const msg = self.read() catch |err| {
            self.err = .{ .err = err };
            return null;
        };

        switch (msg.type) {
            'A' => return NotificationResponse.parse(msg.data) catch |err| {
                self.err = .{ .err = err };
                return null;
            },
            else => {
                self.err = .{ .err = error.UnexpectedDBMessage };
                return null;
            },
        }
    }

    fn read(self: *Listener) !lib.Message {
        var reader = &self._reader;
        while (true) {
            const msg = try reader.next();
            switch (msg.type) {
                'N' => {}, // NoticeResponse: warnings/info — informational, no action needed
                'E' => return self.setErr(msg.data),
                else => return msg,
            }
        }
    }

    fn setErr(self: *Listener, data: []const u8) error{ PG, OutOfMemory } {
        const allocator = self._allocator;

        // The proto.Error that we're about to create is going to reference data.
        // But data is owned by our Reader and its lifetime doesn't necessarily match
        // what we want here. So we're going to dupe it and make the connection own
        // the data so it can tie its lifecycle to the error.

        // That means clearing out any previous duped error data we had
        if (self._err_data) |err_data| {
            allocator.free(err_data);
        }

        const owned = try allocator.dupe(u8, data);
        self._err_data = owned;
        self.err = .{ .pg = proto.Error.parse(owned) };
        return error.PG;
    }
};

const t = lib.testing;
test "Listener" {
    var l = try Listener.openAndAuth(t.allocator, .{ .host = "localhost" }, t.authOpts(.{}), null);
    defer l.deinit();
    try testListener(&l);
}

test "Listener: from Pool" {
    var pool = try lib.Pool.init(t.allocator, .{
        .size = 1,
        .auth = t.authOpts(.{}),
    });
    defer pool.deinit();

    var l = try pool.newListener();
    defer l.deinit();

    try testListener(&l);
}

fn testListener(l: *Listener) !void {
    // std.Thread.{ResetEvent,Semaphore} were removed in Zig 0.16; a shared
    // atomic bool the shutdown thread spins on gives the same "block until
    // signalled once" behavior for this test.
    var reset = std.atomic.Value(bool).init(false);
    var tt = try std.Thread.spawn(.{}, struct {
        fn shutdown(ll: *Listener, r: *std.atomic.Value(bool)) void {
            while (!r.load(.acquire)) std.atomic.spinLoopHint();
            ll.stop();
        }
    }.shutdown, .{ l, &reset });
    tt.detach();

    try l.listen("chan-1", .{});
    try l.listen("chan_2", .{});

    const thrd = try std.Thread.spawn(.{}, testNotifier, .{});
    {
        const notification = l.next().?;
        try t.expectString("chan-1", notification.channel);
        try t.expectString("pl-1", notification.payload);
    }

    {
        const notification = l.next().?;
        try t.expectString("chan_2", notification.channel);
        try t.expectString("pl-2", notification.payload);
    }

    {
        const notification = l.next().?;
        try t.expectString("chan-1", notification.channel);
        try t.expectString("", notification.payload);
    }

    reset.store(true, .release);
    try t.expectEqual(null, l.next());
    thrd.join();
}

fn testNotifier() void {
    var c = t.connect(.{});
    defer c.deinit();
    // unreachable: test scaffolding against a fixture this file just created. Nothing outside
    // the process reaches it, and stopping on a broken fixture is what a test harness is for.
    _ = c.exec("select pg_notify($1, $2)", .{ "chan_x", "pl-x" }) catch unreachable;
    // unreachable: test scaffolding against a fixture this file just created. Nothing outside
    // the process reaches it, and stopping on a broken fixture is what a test harness is for.
    _ = c.exec("select pg_notify($1, $2)", .{ "chan-1", "pl-1" }) catch unreachable;
    // unreachable: test scaffolding against a fixture this file just created. Nothing outside
    // the process reaches it, and stopping on a broken fixture is what a test harness is for.
    _ = c.exec("select pg_notify($1, $2)", .{ "chan_2", "pl-2" }) catch unreachable;
    // unreachable: test scaffolding against a fixture this file just created. Nothing outside
    // the process reaches it, and stopping on a broken fixture is what a test harness is for.
    _ = c.exec("select pg_notify($1, null)", .{"chan-1"}) catch unreachable;
}
