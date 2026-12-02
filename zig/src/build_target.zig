//! The machine this extension was compiled for, written into the extension.
//!
//! A release wheel must run on every machine its platform tag admits, so the
//! CPU its code was compiled for is a property of the artifact, not of the
//! build log: x86_64 release wheels target x86-64-v3, aarch64 release wheels
//! the architecture's baseline, and a local build the host's own CPU
//! (zig/build.zig states the rule; zig/build_hyperdjango.py passes `-Dcpu`).
//! Neither ELF nor Mach-O records the CPU features code was compiled for, so
//! the build records them itself: `record` is computed at comptime from the
//! root module's resolved target (`builtin.target.cpu`) — the target every Zig
//! module, every C source (H3's ISA kernels are gated on the same features)
//! and the C++ library in the extension is compiled for — and exported so the
//! bytes are in every artifact, whatever the optimize mode or LTO.
//!
//! scripts/check_wheel_vendoring.py reads it out of a wheel's extension (no
//! loader, so a Linux wheel is checked on macOS) and refuses one built for a
//! CPU above its architecture's release level; scripts/test_wheel_vendoring.py
//! and scripts/test_zig_linux_cross_build.py read it out of real builds.
//!
//! Shape (one line of ASCII, NUL-terminated):
//!     hyperdjango-build-target/1 arch=<arch> os=<os> abi=<abi> cpu=<model> cpu_extra=<f1,f2,...>
//! `cpu_extra` is every feature enabled beyond the model's own set (with its
//! dependencies): empty for a `-Dcpu=<model>` build, the host's extras for a
//! native one.

const std = @import("std");
const builtin = @import("builtin");

/// The record's leading tag; the version moves when its shape does.
pub const prefix = "hyperdjango-build-target/1";

/// Comma-separated names of the features `cpu` enables beyond `cpu.model`.
fn extraFeatures(comptime cpu: std.Target.Cpu) []const u8 {
    @setEvalBranchQuota(1_000_000);
    const model = cpu.model.toCpu(cpu.arch);
    var names: []const u8 = "";
    for (cpu.arch.allFeaturesList(), 0..) |feature, i| {
        // bounded: `i` indexes the architecture's feature list, which Zig sizes within
        // `Feature.Set.needed_bit_count` — the range `Feature.Set.Index` spans.
        const index: std.Target.Cpu.Feature.Set.Index = @intCast(i);
        if (cpu.features.isEnabled(index) and !model.features.isEnabled(index)) {
            names = if (names.len == 0) feature.name else names ++ "," ++ feature.name;
        }
    }
    return names;
}

/// The record for this compilation's target.
pub const record: [:0]const u8 = std.fmt.comptimePrint(
    "{s} arch={s} os={s} abi={s} cpu={s} cpu_extra={s}",
    .{
        prefix,
        @tagName(builtin.target.cpu.arch),
        @tagName(builtin.target.os.tag),
        @tagName(builtin.target.abi),
        builtin.target.cpu.model.name,
        extraFeatures(builtin.target.cpu),
    },
);

/// Exported so no optimizer can drop it: the checker finds it by `prefix`.
export const hyperdjango_build_target: [record.len:0]u8 = record[0..record.len].*;

test "the record names this compilation's target" {
    try std.testing.expect(std.mem.startsWith(u8, record, prefix ++ " arch="));
    try std.testing.expect(std.mem.find(u8, record, " cpu=" ++ builtin.target.cpu.model.name ++ " ") != null);
    try std.testing.expectEqual(record.len, std.mem.len(@as([*:0]const u8, &hyperdjango_build_target)));
}
