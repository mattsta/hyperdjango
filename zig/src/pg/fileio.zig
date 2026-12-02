//! The few files a connection reads before it connects: a certificate path
//! checked for existence, a private key's permissions, a password file and a
//! connection-service file read whole. libc only (no `Io`), like the socket
//! code beside it, and every read bounded.
const std = @import("std");
const builtin = @import("builtin");

/// What `stat` says about an open file, on every platform this builds for.
pub const FileInfo = struct {
    mode: u32,
    uid: u32,
    size: u64,

    const S_IFMT: u32 = 0o170000;
    const S_IFREG: u32 = 0o100000;
    const S_IFDIR: u32 = 0o040000;

    pub fn isRegular(self: FileInfo) bool {
        return self.mode & S_IFMT == S_IFREG;
    }

    pub fn isDirectory(self: FileInfo) bool {
        return self.mode & S_IFMT == S_IFDIR;
    }

    /// Group or world may read, write or execute it.
    pub fn groupOrWorldAccess(self: FileInfo) bool {
        return self.mode & 0o077 != 0;
    }
};

pub const ReadError = error{ FileNotFound, FileUnreadable, FileTooLarge, NotARegularFile, OutOfMemory };

/// A whole small file and what `stat` said about it, from ONE open so the two
/// describe the same file.
pub const Contents = struct {
    data: []u8,
    info: FileInfo,
};

fn fdInfo(fd: c_int) ?FileInfo {
    if (builtin.target.os.tag == .linux) {
        const linux = std.os.linux;
        var st: linux.Statx = undefined;
        const rc = linux.statx(fd, "", linux.AT.EMPTY_PATH, .{ .TYPE = true, .MODE = true, .UID = true, .SIZE = true }, &st);
        if (linux.errno(rc) != .SUCCESS) return null;
        return .{ .mode = st.mode, .uid = st.uid, .size = st.size };
    }
    var st: std.c.Stat = undefined;
    if (std.c.fstat(fd, &st) != 0) return null;
    // checked: st_mode is a 16-bit mode_t on Darwin, st_uid a 32-bit uid_t,
    // and a regular file's size is non-negative.
    return .{ .mode = @intCast(st.mode), .uid = @intCast(st.uid), .size = @intCast(@max(st.size, 0)) };
}

const O_NONBLOCK: c_int = @bitCast(std.c.O{ .NONBLOCK = true });

fn errnoNow() c_int {
    return std.c._errno().*;
}

/// `path` opened read-only WITHOUT waiting: a plain `open(O_RDONLY)` of a FIFO
/// blocks until some process opens it for writing, outside every connect
/// deadline, before `fstat` could say it is not a file. Every path here is
/// named by a connection parameter or found in `$HOME`, so it may be anything.
fn openNoWait(path: [:0]const u8) c_int {
    return std.c.open(path.ptr, .{ .ACCMODE = .RDONLY, .CLOEXEC = true, .NONBLOCK = true });
}

/// What `stat` says about `path`, or null when it does not exist or cannot be
/// opened. Never waits on what `path` is (a FIFO is described, not opened for
/// reading); a caller that hands the path on to be read checks `isRegular`.
pub fn info(path: [:0]const u8) ?FileInfo {
    const fd = openNoWait(path);
    if (fd < 0) return null;
    defer _ = std.c.close(fd);
    return fdInfo(fd);
}

/// Read all of `path` into `allocator`, refusing a file past `max_len` bytes
/// unread past it (a password or service file is kilobytes; anything past the
/// bound is a mistake, and reading it to refuse it is the exhaustion).
pub fn readSmall(allocator: std.mem.Allocator, path: [:0]const u8, max_len: usize) ReadError!Contents {
    const fd = openNoWait(path);
    if (fd < 0) {
        const e = errnoNow();
        return if (e == 2 or e == 20) error.FileNotFound else error.FileUnreadable; // ENOENT / ENOTDIR
    }
    defer _ = std.c.close(fd);
    const st = fdInfo(fd) orelse return error.FileUnreadable;
    if (!st.isRegular()) return error.NotARegularFile;
    // A regular file: reads block as reads of a file do (the flag was only
    // there so the open could not wait on a FIFO).
    const flags = std.c.fcntl(fd, std.c.F.GETFL);
    if (flags < 0 or std.c.fcntl(fd, std.c.F.SETFL, flags & ~O_NONBLOCK) < 0) return error.FileUnreadable;
    if (st.size > max_len) return error.FileTooLarge;
    // checked: st.size is at most max_len, a usize, by the line above.
    const want: usize = @intCast(st.size);
    const buf = try allocator.alloc(u8, want);
    errdefer allocator.free(buf);
    var got: usize = 0;
    // bounded: one read per chunk the kernel returns, into a buffer exactly as
    // long as the size stat reported; a file that grew since is read only up to
    // that size, one that shrank ends the loop at its end.
    while (got < want) {
        const n = std.c.read(fd, buf[got..].ptr, want - got);
        if (n < 0) {
            if (errnoNow() == 4) continue; // EINTR
            return error.FileUnreadable;
        }
        if (n == 0) break;
        // checked: n is positive here and no larger than want - got.
        got += @intCast(n);
    }
    return .{ .data = buf[0..got], .info = st };
}

/// `$HOME`, or null when it is not set (libpq falls back to the password
/// database; a process with no HOME has no per-user files to find).
pub fn homeDir() ?[]const u8 {
    const h = std.c.getenv("HOME") orelse return null;
    const s = std.mem.span(h);
    return if (s.len == 0) null else s;
}

/// `name` from the environment, or null when unset or empty.
pub fn env(name: [*:0]const u8) ?[]const u8 {
    const v = std.c.getenv(name) orelse return null;
    const s = std.mem.span(v);
    return if (s.len == 0) null else s;
}

/// `parts` joined into one NUL-terminated path in `allocator`.
pub fn joinZ(allocator: std.mem.Allocator, parts: []const []const u8) ![:0]u8 {
    var len: usize = 0;
    for (parts) |p| len += p.len;
    const out = try allocator.allocSentinel(u8, len, 0);
    var at: usize = 0;
    for (parts) |p| {
        @memcpy(out[at .. at + p.len], p);
        at += p.len;
    }
    return out;
}

extern "c" fn mkfifo(path: [*:0]const u8, mode: std.c.mode_t) c_int;

test "fileio: a FIFO is described and refused at once, never waited on for a writer" {
    // In the working directory, named for this process: nothing else opens it,
    // so an open that waits for a writer would wait for ever.
    // bounded: the name is a fixed prefix and a pid, well inside 64 bytes.
    var name_buf: [64]u8 = undefined;
    const path = try std.mem.printSentinel(&name_buf, "hd-fileio-fifo-{d}", .{std.c.getpid()}, 0);
    _ = std.c.unlink(path.ptr);
    try std.testing.expectEqual(@as(c_int, 0), mkfifo(path.ptr, 0o600));
    defer _ = std.c.unlink(path.ptr);
    const st = info(path) orelse return error.TestUnexpectedResult;
    try std.testing.expect(!st.isRegular());
    try std.testing.expectError(error.NotARegularFile, readSmall(std.testing.allocator, path, 1024));
}

test "fileio: a regular file is read whole, and its reads are blocking reads again" {
    // bounded: as above.
    var name_buf: [64]u8 = undefined;
    const path = try std.mem.printSentinel(&name_buf, "hd-fileio-file-{d}", .{std.c.getpid()}, 0);
    const fd = std.c.open(path.ptr, .{ .ACCMODE = .WRONLY, .CREAT = true, .TRUNC = true, .CLOEXEC = true }, @as(std.c.mode_t, 0o600));
    try std.testing.expect(fd >= 0);
    defer _ = std.c.unlink(path.ptr);
    try std.testing.expectEqual(@as(isize, 5), std.c.write(fd, "hello", 5));
    _ = std.c.close(fd);
    const got = try readSmall(std.testing.allocator, path, 1024);
    defer std.testing.allocator.free(got.data);
    try std.testing.expectEqualStrings("hello", got.data);
    try std.testing.expect(got.info.isRegular());
}
