// pgvector support — decodes vector binary format and serializes to JSON.
// Binary format: int16 dim, int16 unused, float32[dim] values (big-endian).
// SIMD-accelerated: uses @Vector for batch float32 endian conversion.

const std = @import("std");
const render = @import("render.zig");

pub const Vector = struct {
    // pgvector's type OID is assigned by the database it is installed in, so
    // it is not a constant here: each pool learns its own (see
    // `types.ExtensionOids`), and a result carries its pool's.

    dim: u16,
    values: []const f32,
    // Raw data pointer — values are decoded on demand via SIMD
    raw: []const u8,

    /// The binary header: a big-endian u16 dimension and two unused bytes.
    pub const header_bytes: usize = 4;

    /// Read a vector's binary form, or null for a payload that is not one.
    ///
    /// pgvector's send function writes exactly the header plus four bytes per
    /// dimension, and it has no vector of zero dimensions (its input functions
    /// refuse one). A payload shorter than the header, a dimension of zero, or
    /// a length that is not exactly what its dimension says is therefore a
    /// value the driver was not given whole — it is refused here rather than
    /// read as an empty vector, which every renderer would then answer as `[]`,
    /// a value the server never sent.
    pub fn decode(data: []const u8) ?Vector {
        if (data.len < header_bytes) return null;
        const dim = std.mem.readInt(u16, data[0..2], .big);
        // skip unused (bytes 2-3)
        if (dim == 0) return null;
        // bounded: dim is a u16, so the expected length is at most 4 + 65535 * 4 and
        // cannot overflow; the payload must equal it exactly.
        if (data.len != header_bytes + @as(usize, dim) * 4) return null;
        return .{
            .dim = dim,
            .values = &.{}, // lazy — use toFloats() or writeJson()
            .raw = data,
        };
    }

    /// Decode all float32 values using SIMD batch conversion.
    /// Caller must free the returned slice.
    pub fn toFloats(self: Vector, alloc: std.mem.Allocator) ![]f32 {
        const dim = self.dim;
        if (dim == 0) return &.{};
        const float_data = self.raw[4..]; // skip dim + unused
        const result = try alloc.alloc(f32, dim);

        // SIMD path: process 4 floats at a time using @Vector
        const simd_width = 4;
        const simd_batches = dim / simd_width;

        var i: usize = 0;
        while (i < simd_batches) : (i += 1) {
            const base = i * simd_width * 4;
            // Load 4 big-endian i32s and reinterpret as f32
            var ints: @Vector(simd_width, i32) = undefined;
            inline for (0..simd_width) |j| {
                const offset = base + j * 4;
                ints[j] = std.mem.readInt(i32, float_data[offset..][0..4], .big);
            }
            // Bitcast i32 vector to f32 vector
            const floats: @Vector(simd_width, f32) = @bitCast(ints);
            inline for (0..simd_width) |j| {
                result[i * simd_width + j] = floats[j];
            }
        }

        // Scalar remainder
        var k: usize = simd_batches * simd_width;
        while (k < dim) : (k += 1) {
            const offset = k * 4;
            const n = std.mem.readInt(i32, float_data[offset..][0..4], .big);
            result[k] = @bitCast(n);
        }

        return result;
    }

    /// Write the vector as a JSON array of its elements, each rendered by
    /// `render.floatJsonText` at f32 width — the text a float4 column renders
    /// as, and the one the object path's float (`render.float4AsDouble`) reads
    /// back to — so every JSON path spells an element one way.
    /// Returns 0 when `buf` is too small to hold the full array (so callers can
    /// grow and retry): a vector from `decode` has at least one dimension, so
    /// its rendering is never empty.
    pub fn writeJson(self: Vector, buf: []u8) usize {
        const float_data = self.raw[header_bytes..];
        var pos: usize = 0;
        if (buf.len < 1) return 0;
        buf[pos] = '[';
        pos += 1;
        var k: usize = 0;
        while (k < self.dim) : (k += 1) {
            if (k > 0) {
                if (buf.len - pos < 1) return 0;
                buf[pos] = ',';
                pos += 1;
            }
            const v: f32 = @bitCast(std.mem.readInt(u32, float_data[k * 4 ..][0..4], .big));
            // bounded: FLOAT_TEXT_MAX covers every floatJsonText output.
            var tbuf: [render.FLOAT_TEXT_MAX]u8 = undefined;
            const text = render.floatJsonText(f32, v, &tbuf) orelse return 0;
            if (buf.len - pos < text.len) return 0;
            @memcpy(buf[pos..][0..text.len], text);
            pos += text.len;
        }
        if (buf.len - pos < 1) return 0;
        buf[pos] = ']';
        pos += 1;
        return pos;
    }

    /// Compute L2 distance between two vectors using SIMD.
    pub fn l2Distance(self: Vector, other: Vector, alloc: std.mem.Allocator) !f32 {
        if (self.dim != other.dim) return error.DimensionMismatch;
        const a = try self.toFloats(alloc);
        defer alloc.free(a);
        const b = try other.toFloats(alloc);
        defer alloc.free(b);

        const dim = self.dim;
        const simd_width = 4;
        const simd_batches = dim / simd_width;
        var sum: @Vector(simd_width, f32) = @splat(0);

        var i: usize = 0;
        while (i < simd_batches) : (i += 1) {
            var va: @Vector(simd_width, f32) = undefined;
            var vb: @Vector(simd_width, f32) = undefined;
            inline for (0..simd_width) |j| {
                va[j] = a[i * simd_width + j];
                vb[j] = b[i * simd_width + j];
            }
            const diff = va - vb;
            sum += diff * diff;
        }

        var total: f32 = @reduce(.Add, sum);

        // Scalar remainder
        var k: usize = simd_batches * simd_width;
        while (k < dim) : (k += 1) {
            const diff = a[k] - b[k];
            total += diff * diff;
        }

        return @sqrt(total);
    }

    /// Compute cosine similarity between two vectors using SIMD.
    pub fn cosineSimilarity(self: Vector, other: Vector, alloc: std.mem.Allocator) !f32 {
        if (self.dim != other.dim) return error.DimensionMismatch;
        const a = try self.toFloats(alloc);
        defer alloc.free(a);
        const b = try other.toFloats(alloc);
        defer alloc.free(b);

        const dim = self.dim;
        const simd_width = 4;
        const simd_batches = dim / simd_width;
        var dot_sum: @Vector(simd_width, f32) = @splat(0);
        var a_sq_sum: @Vector(simd_width, f32) = @splat(0);
        var b_sq_sum: @Vector(simd_width, f32) = @splat(0);

        var i: usize = 0;
        while (i < simd_batches) : (i += 1) {
            var va: @Vector(simd_width, f32) = undefined;
            var vb: @Vector(simd_width, f32) = undefined;
            inline for (0..simd_width) |j| {
                va[j] = a[i * simd_width + j];
                vb[j] = b[i * simd_width + j];
            }
            dot_sum += va * vb;
            a_sq_sum += va * va;
            b_sq_sum += vb * vb;
        }

        var dot: f32 = @reduce(.Add, dot_sum);
        var a_sq: f32 = @reduce(.Add, a_sq_sum);
        var b_sq: f32 = @reduce(.Add, b_sq_sum);

        // Scalar remainder
        var k: usize = simd_batches * simd_width;
        while (k < dim) : (k += 1) {
            dot += a[k] * b[k];
            a_sq += a[k] * a[k];
            b_sq += b[k] * b[k];
        }

        const denom = @sqrt(a_sq) * @sqrt(b_sq);
        if (denom == 0) return 0;
        return dot / denom;
    }
};

test "Vector.decode refuses every payload that is not a vector" {
    // Header claims 3 dims (needs 4 + 3*4 = 16 bytes) but only 8 bytes present.
    try std.testing.expectEqual(null, Vector.decode(&[_]u8{ 0, 3, 0, 0, 1, 2, 3, 4 }));
    // Dimension 0: pgvector has no such vector.
    try std.testing.expectEqual(null, Vector.decode(&[_]u8{ 0, 0, 0, 0 }));
    // Shorter than the header.
    try std.testing.expectEqual(null, Vector.decode(&[_]u8{ 0, 1 }));
    // One byte longer than its dimension says.
    try std.testing.expectEqual(null, Vector.decode(&[_]u8{ 0, 1, 0, 0, 0x3f, 0x80, 0x00, 0x00, 7 }));

    // Exact-fit buffer is accepted.
    const ok = [_]u8{ 0, 1, 0, 0, 0x3f, 0x80, 0x00, 0x00 }; // dim=1, value=1.0
    const v2 = Vector.decode(&ok).?;
    try std.testing.expectEqual(@as(u16, 1), v2.dim);
}

test "Vector.writeJson returns 0 on small buffer" {
    const data = [_]u8{ 0, 1, 0, 0, 0x3f, 0x80, 0x00, 0x00 }; // dim=1, value=1.0
    const v = Vector.decode(&data).?;
    var tiny: [2]u8 = undefined;
    try std.testing.expectEqual(@as(usize, 0), v.writeJson(&tiny));

    var big: [64]u8 = undefined;
    const n = v.writeJson(&big);
    try std.testing.expect(n > 0);
    try std.testing.expectEqualStrings("[1.0]", big[0..n]);

    // Non-finite elements are the bare tokens; a float4 0.1 is 0.1, not its widened double.
    const odd = [_]u8{ 0, 3, 0, 0, 0x7f, 0xc0, 0x00, 0x00, 0xff, 0x80, 0x00, 0x00, 0x3d, 0xcc, 0xcc, 0xcd };
    const v3 = Vector.decode(&odd).?;
    const m = v3.writeJson(&big);
    try std.testing.expectEqualStrings("[NaN,-Infinity,0.1]", big[0..m]);
}
