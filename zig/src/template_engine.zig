// template_engine.zig — Native Zig template engine for hyperdjango
//
// Compiles Jinja2-compatible template strings into a Zig node tree at load time,
// then renders by walking the tree and writing directly to a contiguous output buffer.
// No Python string concatenation, no Node.render() dispatch, no list allocation.
//
// Supported syntax:
//   {{ var }}                    — variable substitution
//   {{ var.attr.key }}           — dot-access chain (dict key lookup)
//   {{ var|filter }}             — filter pipe (native or Python fallback)
//   {{ var|filter(arg) }}        — filter with argument
//   {{ x + 1 }}, {{ a * b }}    — math operators (+, -, *, /, //, %, **)
//   {{ "hello" ~ name }}         — string concatenation
//   {{ x if cond else y }}       — ternary inline expression
//   {{ (a + b) * c }}            — parenthesized grouping
//   {% if condition %}...{% elif %}...{% else %}...{% endif %}
//   {% for item in items %}...{% empty %}...{% endfor %}
//   {% for k, v in dict.items() %} — tuple unpacking
//   {% include "partial.html" %} — static includes (resolved at compile time)
//   {% block name %}...{% endblock %}
//   {% extends "base.html" %}    — static inheritance (pre-resolved at compile time)
//   {# comment #}                — stripped at compile time
//
// Native filters (compiled inline):
//   escape, safe, lower, upper, title, capitalize, trim, strip,
//   length, default, join, first, last, int, float, string,
//   replace, truncate, wordcount, urlencode, striptags
//
// Python fallback filters:
//   Any filter not in native list → calls registered PyObject* callable

const std = @import("std");
pub const py = @import("py.zig");
/// THE bounds rule and the writer that keeps it — see `bounds.zig`.
const bounds = py.bounds;
const c = py.c;
const string_ops = @import("string_ops.zig");
/// Pinning a process-lifetime Python object so the render path stops counting
/// references to it — see `roundDescriptor`.
const lifetime = @import("lifetime.zig");
const pynames = @import("names.zig");
/// The one Python-object → JSON writer this extension owns. The `tojson`
/// filter renders through it rather than through the `json` module — see
/// `FILTER_TOJSON`.
const json_writer = @import("json_writer.zig");
const csprng = @import("csprng.zig");
/// The once-a-second local time `strftime_now` writes from.
const time_ops = @import("time_ops.zig");

// Counting wrapper around the real allocator.
//
// Hot paths should not allocate. That is only enforceable if allocations are
// COUNTED, so `_template_alloc_stats()` exposes the tally to benchmarks and
// tests and `bench_render_ops.py` reports allocations-per-render alongside
// nanoseconds. Counters are threadlocal: two threads rendering concurrently
// each measure their own work, and no atomic is added to the hot path.
threadlocal var alloc_count: u64 = 0;
threadlocal var free_count: u64 = 0;
threadlocal var alloc_bytes: u64 = 0;
threadlocal var free_bytes: u64 = 0;
/// Bytes live right now, and the HIGH-WATER mark since the last reset.
///
/// Peak-live is the number that answers "does memory balloon while this runs".
/// Cumulative churn cannot: an operation that allocates and frees 4 KB a
/// thousand times has huge churn and a flat 4 KB peak, while one that holds
/// everything until the end has the same churn and a 4 MB peak. Only the peak
/// distinguishes them, and only the peak bounds what a concurrent server has
/// to have available per in-flight operation.
threadlocal var live_bytes: u64 = 0;
threadlocal var peak_live_bytes: u64 = 0;

/// TEST-ONLY allocation failure (`_test_template_fail_allocs_after`): how many
/// more allocations on this thread succeed before every later one fails, or
/// -1 (the default) for none failing. It is how a test proves that an
/// allocation failure anywhere in a render ends it with a MemoryError instead
/// of output with a piece missing. Threadlocal, so it fails only the calling
/// thread's work.
threadlocal var fail_allocs_after: i64 = -1;

/// Whether this allocation is one the test hook above says must fail.
inline fn injectedAllocFailure() bool {
    if (fail_allocs_after < 0) return false;
    if (fail_allocs_after == 0) return true;
    fail_allocs_after -= 1;
    return false;
}

const counting_vtable = std.mem.Allocator.VTable{
    .alloc = countingAlloc,
    .resize = countingResize,
    .remap = countingRemap,
    .free = countingFree,
};

/// The arena the compile on this thread is filling, or null outside a compile.
///
/// Parsing a template makes hundreds of small allocations that all die at the
/// same moment — when the template is destroyed. Handing each one to malloc
/// and then handing each one back is pure overhead for an ownership pattern
/// this uniform. While this is set, every allocation is a bump in the arena
/// and every free is a no-op; the whole template is released in one step.
///
/// Threadlocal because a compile never spans threads. The arena is not
/// thread-affine, though: a template compiled on one thread can be destroyed
/// on another, and its arena returns to whichever thread's pool released it.
threadlocal var active_arena: ?*std.heap.ArenaAllocator = null;

/// Counting allocator that never redirects into the arena.
///
/// The arena needs a backing allocator, and pointing it at the redirecting one
/// would make it call itself. This one also keeps the memory accounting
/// honest: what gets counted is the arena's actual chunk allocations — the
/// real memory — rather than each bump inside a chunk, which costs nothing.
const raw_counting_vtable = std.mem.Allocator.VTable{
    .alloc = rawCountingAlloc,
    .resize = rawCountingResize,
    .remap = rawCountingRemap,
    .free = rawCountingFree,
};

const raw_allocator = std.mem.Allocator{
    .ptr = std.heap.c_allocator.ptr,
    .vtable = &raw_counting_vtable,
};

fn rawCountingAlloc(ctx: *anyopaque, len: usize, alignment: std.mem.Alignment, ra: usize) ?[*]u8 {
    alloc_count += 1;
    alloc_bytes += len;
    live_bytes += len;
    if (live_bytes > peak_live_bytes) peak_live_bytes = live_bytes;
    return std.heap.c_allocator.vtable.alloc(ctx, len, alignment, ra);
}

fn rawCountingResize(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, new_len: usize, ra: usize) bool {
    const ok = std.heap.c_allocator.vtable.resize(ctx, buf, alignment, new_len, ra);
    if (ok) trackGrowth(buf.len, new_len);
    return ok;
}

fn rawCountingRemap(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, new_len: usize, ra: usize) ?[*]u8 {
    const moved = std.heap.c_allocator.vtable.remap(ctx, buf, alignment, new_len, ra);
    if (moved != null) trackGrowth(buf.len, new_len);
    return moved;
}

fn rawCountingFree(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, ra: usize) void {
    free_count += 1;
    free_bytes += buf.len;
    live_bytes -|= buf.len;
    std.heap.c_allocator.vtable.free(ctx, buf, alignment, ra);
}

fn countingAlloc(ctx: *anyopaque, len: usize, alignment: std.mem.Alignment, ra: usize) ?[*]u8 {
    if (injectedAllocFailure()) return null;
    if (active_arena) |arena| {
        // Counted by the arena's backing allocator when it takes a new chunk.
        // Counting here too would report the same bytes twice.
        return arena.allocator().rawAlloc(len, alignment, ra);
    }
    alloc_count += 1;
    alloc_bytes += len;
    live_bytes += len;
    if (live_bytes > peak_live_bytes) peak_live_bytes = live_bytes;
    return std.heap.c_allocator.vtable.alloc(ctx, len, alignment, ra);
}

// resize and remap CHANGE the live total without being an alloc or a free.
// Leaving them untracked made a growing buffer look like a leak: the growth
// went uncounted, then the eventual free subtracted the grown length, so live
// bytes drifted and a clean render appeared to retain ~117 bytes each time.
// A counter that is wrong in this direction manufactures bugs that do not
// exist, which is worse than not having it.

fn countingResize(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, new_len: usize, ra: usize) bool {
    if (new_len > buf.len and injectedAllocFailure()) return false;
    if (active_arena) |arena| {
        return arena.allocator().rawResize(buf, alignment, new_len, ra);
    }
    const ok = std.heap.c_allocator.vtable.resize(ctx, buf, alignment, new_len, ra);
    if (ok) trackGrowth(buf.len, new_len);
    return ok;
}

fn countingRemap(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, new_len: usize, ra: usize) ?[*]u8 {
    if (new_len > buf.len and injectedAllocFailure()) return null;
    if (active_arena) |arena| {
        return arena.allocator().rawRemap(buf, alignment, new_len, ra);
    }
    const moved = std.heap.c_allocator.vtable.remap(ctx, buf, alignment, new_len, ra);
    if (moved != null) trackGrowth(buf.len, new_len);
    return moved;
}

fn trackGrowth(old_len: usize, new_len: usize) void {
    if (new_len >= old_len) {
        const delta = new_len - old_len;
        alloc_bytes += delta;
        live_bytes += delta;
        if (live_bytes > peak_live_bytes) peak_live_bytes = live_bytes;
    } else {
        const delta = old_len - new_len;
        free_bytes += delta;
        live_bytes -|= delta;
    }
}

fn countingFree(ctx: *anyopaque, buf: []u8, alignment: std.mem.Alignment, ra: usize) void {
    if (active_arena) |_| {
        // Nothing to do: the arena owns it and releases it wholesale. Every
        // pointer freed during a compile was allocated during that same
        // compile, so there is no case where this drops a heap allocation on
        // the floor.
        return;
    }
    free_count += 1;
    free_bytes += buf.len;
    // Saturating: a reset mid-operation can leave frees outnumbering the
    // allocations this counter has seen, and a wrapped u64 would read as an
    // absurd live figure.
    live_bytes -|= buf.len;
    std.heap.c_allocator.vtable.free(ctx, buf, alignment, ra);
}

const allocator = std.mem.Allocator{
    .ptr = std.heap.c_allocator.ptr,
    .vtable = &counting_vtable,
};

// ── Arena pool ───────────────────────────────────────────────────────────────
//
// A destroyed template's arena keeps its memory and goes back on a free list
// instead of returning chunks to malloc, so a steady-state process that
// compiles and drops templates stops calling the allocator at all: the next
// compile bump-allocates into memory the last one already had.
//
// Threadlocal, so taking and returning an arena needs no lock — the pool is
// on the hot path of every compile, and a mutex there would serialise the one
// operation this is meant to make cheap.

/// Arenas kept per thread. Past this, a returned arena is really freed.
const ARENA_POOL_SLOTS = 8;

/// Bytes an arena may keep when it goes back to the pool. A template that
/// needed far more than typical releases the excess rather than pinning it for
/// the life of the process.
const ARENA_RETAIN_LIMIT = 256 * 1024;

threadlocal var arena_pool: [ARENA_POOL_SLOTS]?*std.heap.ArenaAllocator =
    @splat(null);
threadlocal var arena_pool_len: usize = 0;

/// An arena to compile into, reusing a pooled one when available.
fn arenaTake() ?*std.heap.ArenaAllocator {
    if (arena_pool_len > 0) {
        arena_pool_len -= 1;
        const reused = arena_pool[arena_pool_len];
        arena_pool[arena_pool_len] = null;
        return reused;
    }
    const fresh = raw_allocator.create(std.heap.ArenaAllocator) catch return null;
    fresh.* = std.heap.ArenaAllocator.init(raw_allocator);
    return fresh;
}

/// Release a template's arena: reset and pool it, or free it if the pool is
/// full.
fn arenaGive(arena: *std.heap.ArenaAllocator) void {
    if (arena_pool_len < ARENA_POOL_SLOTS and
        arena.reset(.{ .retain_with_limit = ARENA_RETAIN_LIMIT }))
    {
        arena_pool[arena_pool_len] = arena;
        arena_pool_len += 1;
        return;
    }
    arena.deinit();
    raw_allocator.destroy(arena);
}

// ── Token types ──────────────────────────────────────────────────────────────

const TokenType = enum {
    text, // raw text between tags
    var_expr, // {{ ... }}
    tag, // {% ... %}
    comment, // {# ... #}
};

const Token = struct {
    type: TokenType,
    content: []const u8, // for text: raw text; for var/tag: content between delimiters (trimmed)
    trim_left: bool = false, // {%- or {{- — strip whitespace from preceding text
    trim_right: bool = false, // -%} or -}} — strip whitespace from following text
    /// Where the tag's opening delimiter sits in the template source, so a
    /// refusal of the whole tag can say where it is.
    offset: usize = 0,
};

// ── Compiled node types ──────────────────────────────────────────────────────

const NodeType = enum {
    text, // static text → memcpy to buffer
    variable, // {{ expr }} → lookup + optional filters + write
    if_block, // {% if %} with branches
    for_block, // {% for %} with body + empty
    include, // {% include %} (pre-resolved at compile time)
    dynamic_include, // {% include var %} (resolved at render time)
    block_def, // {% block name %} (for inheritance)
    set_var, // {% set x = expr %}
    macro_def, // {% macro name(args) %}body{% endmacro %}
    macro_call, // {{ macro_name(args) }} — call a macro
    call_block, // {% call macro_name() %}body{% endcall %}
    with_block, // {% with x=1, y=2 %}body{% endwith %} — scoped variables
    super_call, // {{ super() }} — render parent block content
    break_stmt, // {% break %} — exit innermost for loop
    continue_stmt, // {% continue %} — skip to next iteration
    autoescape_block, // {% autoescape true/false %}...{% endautoescape %}
    do_stmt, // {% do expr %} — evaluate expression, discard result (side-effects)
    debug_stmt, // {% debug %} — dump context variables for debugging
    trans_block, // {% trans %}...{% endtrans %} — i18n translation
    // APPEND-ONLY below this line: variants serialize as ordinals, so inserting
    // one renumbers every later variant and stale .hztc caches deserialize as
    // the wrong node type. Adding here still requires a CACHE_FORMAT_VERSION
    // bump, but at least does not shift the existing set.
    set_block, // {% set name %}body{% endset %} — capture rendered output
    // `{% filter chain %}body{% endfilter %}` — the rendered body passed
    // through a filter chain. `children` is the body; `expr` is a
    // `literal_tuple` whose elements are the chain's filters in the order they
    // apply, each a `filter_expr` whose input is a `block_input` leaf.
    filter_block,
    // `{% include "x" %}` of a template that is already being compiled on the
    // way here — the template itself, or one of a cycle A -> B -> A. Inlining
    // it would expand without end, so it is left as a reference: `block_name`
    // is the path, and the renderer finds that template's nodes on its stack
    // of enclosing includes and renders them, one level deeper each time,
    // bounded by `SafetyLimits.max_include_depth`. `children` stays empty.
    recursive_include,
};

// Control flow signal from renderNodes back to for-loop iteration
const LoopControl = enum {
    normal, // continue rendering
    break_loop, // {% break %} — exit the for loop
    continue_loop, // {% continue %} — skip to next iteration
};

/// A Python exception raised during this render, waiting to be propagated.
///
/// Chat templates guard their contract with `raise_exception`, a global that
/// throws. Every unresolved name in a template is also "an error" in the C
/// sense, and the render path treats those as undefined and carries on — which
/// is right, and which is why a genuine exception used to be cleared along with
/// them. The template's guard then produced no output and no error, so an input
/// the template explicitly rejects rendered as if it were fine: 119 of 1,512
/// corpus pairs, every one of them silent.
///
/// This flag separates the two. A call that raises sets it and LEAVES the
/// Python error pending; rendering unwinds without clearing it, and the entry
/// point returns null so the caller sees the exception the template raised.
/// The exception itself, held OUT of the interpreter until the render ends.
///
/// Leaving it pending is not enough. Unwinding a render runs teardown that
/// calls into CPython — deleting loop fields, advancing an iterator, releasing
/// dictionaries — and the render path clears errors freely because an
/// unresolved name is an error it is right to ignore. Any one of those clears
/// discards the template's rejection, which is what made a guard inside a
/// `{% for %}` render empty and successful while the same guard outside one
/// raised correctly.
///
/// Taking custody of the exception makes that impossible: nothing downstream
/// can clear what the interpreter no longer holds, and `render` puts it back
/// on the way out.
/// Take custody of the exception that must end this render.
///
/// The exception is taken out of the interpreter UNCONDITIONALLY, even when a
/// refusal is already recorded. Returning early on the second one left it
/// pending, and the next CPython call then failed with
/// `SystemError: <class> returned a result with an exception set` — a report
/// about the wrong thing entirely, from a call that had nothing to do with the
/// failure. Only the FIRST refusal is kept, because that is the one the
/// template meant; the rest are consequences of continuing past it.
fn abortRender() void {
    const raised = c.PyErr_GetRaisedException();
    if (render_state.aborted) {
        if (raised) |exc| c.Py_DecRef(exc);
        return;
    }
    render_state.aborted = true;
    render_state.abort_exc = raised;
}

/// An arithmetic or concatenation result, where null means the operation
/// RAISED rather than that a name was missing.
///
/// `'<|im_start|>' + message.content` is a TypeError in Python when the content
/// is a list, and templates that only accept string content rely on exactly
/// that to reject multimodal input. The render path treats a null as undefined
/// and carries on, so the pending TypeError was cleared by whatever ran next
/// and the template produced a well-formed prompt with the offending turn
/// silently missing — 35 corpus pairs, every one of them a rejection that
/// looked like a success.
fn arith(result: ?*c.PyObject) ?*c.PyObject {
    if (result == null) abortRender();
    return result;
}

/// True when `left * right` is safe to hand to `PyNumber_Multiply`.
///
/// A sequence repeat is the one arithmetic operator whose OUTPUT is sized by an
/// operand's value rather than by the operands themselves: `s * n` is n copies
/// of s, and in a template both s and n came from the render context. Every
/// other multiply produces a number roughly the size of its operands. So this
/// answers one question — would the repeat produce more than `MAX_RENDER_WIDTH`
/// items — and raises rather than letting the allocator be asked for it.
fn repeatWithinCeiling(left: *c.PyObject, right: *c.PyObject) bool {
    const left_is_int = c.PyLong_Check(left) != 0;
    const right_is_int = c.PyLong_Check(right) != 0;
    const seq: *c.PyObject = if (right_is_int and !left_is_int)
        left
    else if (left_is_int and !right_is_int)
        right
    else
        return true;
    const count_obj: *c.PyObject = if (right_is_int) right else left;
    // Only a sequence repeats. A custom `__mul__` on a non-sequence produces
    // whatever it produces and is not this ceiling's business.
    if (c.PySequence_Check(seq) == 0) return true;

    const count = c.PyLong_AsSsize_t(count_obj);
    if (c.PyErr_Occurred() != null) {
        // An integer too large for Py_ssize_t. It is past the ceiling by many
        // orders of magnitude, so say so rather than letting the overflow be
        // the error the template sees.
        c.PyErr_Clear();
        py.setError(
            "ValueError: repeat count exceeds the maximum render width of {d}",
            .{MAX_RENDER_WIDTH},
        );
        return false;
    }
    // A negative count is an empty result in Python, not a large one.
    if (count <= 0) return true;
    const size = c.PySequence_Size(seq);
    if (size < 0) {
        c.PyErr_Clear();
        return true;
    }
    // checked: both factors were confirmed non-negative Py_ssize_t values
    // above, and u128 holds the product of two 64-bit values exactly, so the
    // comparison below is the real output length and not a wrapped one.
    const total: u128 = @as(u128, @intCast(count)) * @as(u128, @intCast(size));
    if (total > MAX_RENDER_WIDTH) {
        py.setError(
            "ValueError: repeat produces {d} items, over the maximum render width of {d}",
            .{ total, MAX_RENDER_WIDTH },
        );
        return false;
    }
    return true;
}

/// Is this serialised filter argument a true boolean?
///
/// Falsy spellings are enumerated rather than truthy ones because the argument
/// reaches here as text by several routes — the literal `true`, the serialised
/// `1`, a name that resolved — and anything not recognisably false is the
/// caller having asked for the flag.
fn isTruthyArgText(text: []const u8) bool {
    if (text.len == 0) return false;
    const falsy = [_][]const u8{ "false", "False", "0", "none", "None", "''", "\"\"" };
    for (falsy) |word| {
        if (std.mem.eql(u8, text, word)) return false;
    }
    return true;
}

/// Arithmetic on something UNDEFINED, which Jinja treats as an error.
///
/// `'Tool: ' + tool.description` where the tool has no description raises
/// there, and templates lean on it: it is how a tool definition missing a
/// required field gets rejected instead of rendering a prompt with a blank in
/// it. Printing an undefined value on its own stays silent, which is also
/// Jinja — only using one in an operation is the error.
fn undefinedOperand() ?*c.PyObject {
    py.setError("UndefinedError: operand is undefined", .{});
    abortRender();
    return null;
}

/// Put the exception back, if this render was refused. Returns true when the
/// caller should report failure rather than output.
fn restoreAbort() bool {
    if (!render_state.aborted) return false;
    render_state.aborted = false;
    if (render_state.abort_exc) |exc| {
        render_state.abort_exc = null;
        c.PyErr_SetRaisedException(exc);
    }
    return true;
}

const FilterSpec = struct {
    name: []const u8,
    arg: ?[]const u8, // filter argument (string literal or null)
    // Was the argument QUOTED in the source?
    //
    // The quotes are stripped at parse time, which makes the literal `d` and
    // the name `d` the same text by the time anything can resolve them — so
    // `default` had to guess, resolving as a name first and falling back to
    // the text. The guess is wrong in both directions: `default(missing)`
    // renders the word "missing", and a literal that happens to contain a
    // parenthesis — `default('(c) 2026')` — is taken for an expression.
    // Recording one bit at parse time is all it takes to stop guessing.
    arg_quoted: bool = false,
    native_id: i32, // >=0 for native filter, -1 for a Python filter looked up by name
};

/// What a path part looks like, worked out once at parse time.
///
/// `resolveVar` used to scan every part of every path on every render, looking
/// for `(` to spot a macro call and `[` to spot a subscript. Profiling
/// `{% if n %}` put 346 of 4565 samples in those two `std.mem.find` calls —
/// 7.6% of a render spent re-reading a name for a character that cannot change
/// after the template is compiled.
///
/// Offsets are stored as position-plus-one so that zero means "absent" and the
/// render path gets the location for free instead of scanning again to find it.
const PartShape = struct {
    call_at: u32 = 0,
    bracket_at: u32 = 0,

    fn of(part: []const u8) PartShape {
        // The offset is cast down to the u32 these fields hold, and a part long
        // enough not to fit one answers 0 — the same value "no such character"
        // already means — rather than a truncated offset that would name a
        // different position in the path.
        return .{
            .call_at = if (std.mem.findScalar(u8, part, '(')) |i| (std.math.cast(u32, i + 1) orelse 0) else 0,
            .bracket_at = if (std.mem.findScalar(u8, part, '[')) |i| (std.math.cast(u32, i + 1) orelse 0) else 0,
        };
    }
};

/// Precompute the shape of every part. Called by every site that builds a
/// path, so the render path can rely on `shapes.len == parts.len`.
fn shapesFor(parts: []const [:0]const u8) []PartShape {
    const shapes = allocator.alloc(PartShape, parts.len) catch return &.{};
    for (parts, 0..) |part, i| shapes[i] = PartShape.of(part);
    return shapes;
}

/// The interned Python strings one path part can yield.
const PartKeys = struct {
    /// The part itself, when it is a plain name — `role` of `user.role`.
    name: ?*c.PyObject = null,
    /// The key of a part whose ONLY subscript is a quoted literal — the
    /// `role` of `d['role']`.
    sub: ?*c.PyObject = null,
    /// The base name of a part that carries a subscript — the `d` of
    /// `d['role']`.
    base: ?*c.PyObject = null,
};

/// Everything derivable about ONE part, in one place.
///
/// A dictionary lookup by C string makes Python build a string first, and
/// `PyUnicode_FromString` starts by calling `strlen` on a name whose length we
/// have known since parse time. Profiling `{% if n %}` put 362 of 1528
/// resolveVar samples in that string construction, 215 of them in `strlen`
/// alone — for text that cannot change once the template is compiled.
///
/// A path is built two ways: whole, by `VarPath.init`, and one part at a time
/// by `setPart`, which is how the expression parser folds a subscript in. Each
/// deriving its own keys meant the second derived only some of them, so
/// `{{ d['role'] }}` — compiled by folding — carried no subscript key and no
/// base key, and re-found the bracket, re-stripped the quotes and re-tried an
/// integer parse on every render. Both callers ask this.
///
/// Interning takes a process-wide lock. That is fine once per template and
/// ruinous per render, and paths are built at BOTH times — the compiler builds
/// them, and so does the renderer for macro arguments. Profiling eight threads
/// on a real template caught it: 14,149 samples in `_PyUnicode_InternImmortal`
/// and 16,549 in `_PyMutex_LockTimed`, all of it threads queuing for the
/// intern table. An active arena means a compile is in flight, which is
/// exactly when interning is worth it; a path built during a render gets no
/// keys and looks up by C string instead.
///
/// The references are deliberately never released. An interned string is
/// canonical and lives as long as the interpreter, and the template arena has
/// no Python-aware teardown — the same trade the interned filter method names
/// make.
fn partKeys(part: [:0]const u8, shape: PartShape) PartKeys {
    if (active_arena == null) return .{};
    const open = shape.bracket_at;
    if (open == 0) {
        // A part carrying a call is decomposed at render time and never
        // looked up whole.
        if (shape.call_at != 0) return .{};
        return .{ .name = c.PyUnicode_InternFromString(part.ptr) };
    }

    var keys: PartKeys = .{};
    if (shape.call_at == 0) {
        var buf: NameBuf = .{};
        if (buf.terminate(part[0 .. open - 1])) |base_z| {
            keys.base = c.PyUnicode_InternFromString(base_z.ptr);
        }
    }

    // Only the single quoted-literal subscript is worth a slot; chained or
    // computed subscripts have to be scanned at render time anyway.
    const close = std.mem.findScalarPos(u8, part, open, ']') orelse return keys;
    if (close != part.len - 1) return keys;
    var inner = part[open..close];
    if (inner.len < 2) return keys;
    if (inner[0] != '\'' and inner[0] != '"') return keys;
    if (inner[inner.len - 1] != inner[0]) return keys;
    inner = inner[1 .. inner.len - 1];
    var buf: NameBuf = .{};
    const inner_z = buf.terminate(inner) orelse return keys;
    keys.sub = c.PyUnicode_InternFromString(inner_z.ptr);
    return keys;
}

/// The three key arrays for a whole path, parallel to `parts`.
const DerivedKeys = struct {
    names: []?*c.PyObject = &.{},
    subs: []?*c.PyObject = &.{},
    bases: []?*c.PyObject = &.{},
};

/// Derive all three arrays for a whole path, in one pass.
///
/// Done at parse time for two reasons. The obvious one is that it happens once
/// instead of once per render. The other is that a compiled template is SHARED
/// by every thread and must stay read-only while rendering: filling these
/// lazily would put a write to shared memory on the render path, which is the
/// contention this engine spent a long time removing.
fn derivedKeysFor(parts: []const [:0]const u8, shapes: []const PartShape) DerivedKeys {
    if (active_arena == null) return .{};
    const names = allocator.alloc(?*c.PyObject, parts.len) catch return .{};
    const subs = allocator.alloc(?*c.PyObject, parts.len) catch {
        allocator.free(names);
        return .{};
    };
    const bases = allocator.alloc(?*c.PyObject, parts.len) catch {
        allocator.free(names);
        allocator.free(subs);
        return .{};
    };
    for (parts, 0..) |part, i| {
        const keys = partKeys(part, shapes[i]);
        names[i] = keys.name;
        subs[i] = keys.sub;
        bases[i] = keys.base;
    }
    return .{ .names = names, .subs = subs, .bases = bases };
}

const VarPath = struct {
    // "user.name.first" → ["user", "name", "first"]. Each slice is
    // null-terminated (`[:0]const u8`) so render-time C API calls
    // (PyMapping_GetItemString, PyObject_GetAttr, etc.) can use
    // `part.ptr` directly without the per-access `allocator.dupeZ` +
    // `allocator.free` round-trip that was a measured hot path in
    // template-heavy endpoints.
    parts: [][:0]const u8,
    /// Parallel to `parts`. Empty only for an empty path, so the render path
    /// indexes it directly rather than testing for its presence.
    shapes: []PartShape = &.{},
    /// Parallel to `parts`. Null for a part that is not a plain name.
    keys: []?*c.PyObject = &.{},
    /// Parallel to `parts`. The interned BASE name of a part that carries a
    /// subscript — the `d` of `d['role']`. The plain path resolves its name
    /// from `keys`; without this the bracket path re-derived the same name
    /// through the per-thread cache on every render.
    base_keys: []?*c.PyObject = &.{},
    /// Parallel to `parts`. The interned key for a part whose ONLY subscript
    /// is a quoted literal — `message['content']` — and null for anything
    /// else.
    ///
    /// `{{ d.role }}` and `{{ d['role'] }}` are the same dictionary lookup
    /// with the same compile-time key, and the second cost 41 ns more per
    /// occurrence: the bracket path re-found the closing bracket, re-stripped
    /// the quotes, re-tried an integer parse and then probed the per-thread
    /// name cache, all for a key that cannot change after the template is
    /// parsed. Chat templates subscript far more than they attribute.
    sub_keys: []?*c.PyObject = &.{},

    /// The only way to build one, so no site can forget the shapes and send
    /// the render path back to scanning.
    fn init(parts: [][:0]const u8) VarPath {
        const shapes = shapesFor(parts);
        const derived = derivedKeysFor(parts, shapes);
        return .{
            .parts = parts,
            .shapes = shapes,
            .keys = derived.names,
            .sub_keys = derived.subs,
            .base_keys = derived.bases,
        };
    }

    /// Rebuild from a new parts array, releasing what the old one derived.
    ///
    /// `shapes` and `keys` are derived from `parts`, so replacing `parts`
    /// invalidates both. Three places grow a path — folding a subscript or an
    /// attribute into it — and each assigned a fresh `VarPath` over the old
    /// one, dropping the derived arrays on the floor. Harmless while
    /// compiling, where the arena owns everything; a per-render leak once a
    /// path is parsed during a render, which `messages[:ns.last+1]` does on
    /// every render of every template that splits a conversation.
    ///
    /// Derived data replaced from three places will be replaced wrongly from
    /// one of them, so there is one place.
    fn replaceParts(self: *VarPath, new_parts: [][:0]const u8) void {
        if (self.shapes.len > 0) allocator.free(self.shapes);
        if (self.keys.len > 0) allocator.free(self.keys);
        if (self.sub_keys.len > 0) allocator.free(self.sub_keys);
        if (self.base_keys.len > 0) allocator.free(self.base_keys);
        self.* = VarPath.init(new_parts);
    }

    /// Replace one part, keeping its shape in step.
    ///
    /// The parser rewrites the last part in place when it folds a subscript
    /// into a path — `items` becomes `items[0]`. Writing `parts[i]` directly
    /// left the shape describing the OLD text, so the render path was told the
    /// part had no subscript and returned nothing. Derived data that can be
    /// updated from two places will be, so there is one place.
    fn setPart(self: *VarPath, index: usize, part: [:0]const u8) void {
        self.parts[index] = part;
        const shape = PartShape.of(part);
        if (index < self.shapes.len) self.shapes[index] = shape;
        // EVERY derived array, not just the one this site happened to need.
        const keys = partKeys(part, shape);
        if (index < self.keys.len) self.keys[index] = keys.name;
        if (index < self.sub_keys.len) self.sub_keys[index] = keys.sub;
        if (index < self.base_keys.len) self.base_keys[index] = keys.base;
    }
};

const IfBranch = struct {
    condition_expr: ?*Expr, // null = else branch (always true)
    body: []CompiledNode,
    /// The branch's own source text — `if tools`, `elif message.role == 'x'`,
    /// `else`. Carried so branch coverage can SAY which arm went unreached
    /// instead of only counting it.
    ///
    /// The alternative was scanning the template with a regular expression and
    /// lining its matches up with the engine's branch list by index. That
    /// aligned on 10 of 210 corpus templates: mirroring a parser with a regex
    /// only works until a condition contains a `%`, or a tag sits inside a
    /// comment, or a `{% raw %}` block holds something that looks like one.
    /// The engine already knows; asking it is exact and cannot drift.
    label: []const u8 = "",
    /// The shape this branch asks about, recognised once at parse time.
    quick: BranchTest = .general,

    /// The branch's answer when its recognised shape applies, and null when
    /// the general evaluator has to decide — because the shape was not one of
    /// these, or because the runtime value turned out not to be what the shape
    /// assumed. Falling back is not a failure: the general path is the single
    /// definition of what a condition means, and this only skips reaching it.
    fn quickTruth(self: *const IfBranch, context: *c.PyObject) ?bool {
        switch (self.quick) {
            .general => return null,
            .truth => |t| {
                if (!py.isAnyDict(context)) return null;
                // A strong reference: the context can be the caller's own
                // dict, and `__bool__` below is Python that runs while the
                // value is in hand.
                const value = dictGetOwned(context, t.key) orelse return null;
                defer c.Py_DecRef(value);
                // The undefined value answers this itself — its type is ours
                // and its truth slot reports false.
                const truth = c.PyObject_IsTrue(value);
                if (truth < 0) {
                    c.PyErr_Clear();
                    return null;
                }
                return (truth == 1) != t.negate;
            },
            .int_cmp => |t| {
                if (!py.isAnyDict(context)) return null;
                const value = dictGetOwned(context, t.key) orelse return null;
                defer c.Py_DecRef(value);
                // EXACT only: a bool is an int to Python but not a number
                // here, and an int too big for i64 keeps its real digits by
                // going the long way round.
                if (c.PyLong_CheckExact(value) == 0) return null;
                const n = c.PyLong_AsLongLong(value);
                if (n == -1 and c.PyErr_Occurred() != null) {
                    c.PyErr_Clear();
                    return null;
                }
                return switch (t.op) {
                    .eq => n == t.rhs,
                    .ne => n != t.rhs,
                    .lt => n < t.rhs,
                    .gt => n > t.rhs,
                    .le => n <= t.rhs,
                    .ge => n >= t.rhs,
                    .none => null,
                };
            },
        }
    }
};

/// What a branch asks, decided at parse time rather than on every render.
///
/// Template conditions are overwhelmingly one of a few shapes: a name, a
/// negated name, or a name compared with a number. Naming those shapes turns
/// the render-time question into a dictionary lookup and a comparison with no
/// expression dispatch between them, and leaves everything else exactly where
/// it was.
const BranchTest = union(enum) {
    general,
    /// `x`, `not x`
    truth: struct { key: *c.PyObject, negate: bool },
    /// `x <op> <int literal>`
    int_cmp: struct { key: *c.PyObject, op: CompareOp, rhs: i64 },
};

const CompareOp = enum {
    none, // simple truthiness
    eq, // ==
    ne, // !=
    lt, // <
    gt, // >
    le, // <=
    ge, // >=
};

const MacroParam = struct {
    name: []const u8,
    default_val: ?[]const u8, // null = required, string = default value
};

/// Can this kind of filter argument be written back out as source text and
/// resolved again from it?
///
/// A `FilterSpec` stores its argument as TEXT, so an argument is only allowed
/// to become one if the render side can recover the same value from that text.
/// A literal can; so can a name, a dotted path and a subscript, which
/// `resolveArgValue` re-parses. Anything computed cannot — and the failure is
/// silent, because a filter missing an optional argument is a legal call.
fn argSurvivesTextForm(t: ExprType) bool {
    return switch (t) {
        .literal_str, .literal_int, .literal_var, .getattr_expr, .subscript_expr => true,
        else => false,
    };
}

const CompiledNode = struct {
    type: NodeType,
    // Fields used depend on type:
    text: []const u8, // text: static content
    var_path: VarPath, // variable: lookup path
    filters: []FilterSpec, // variable: filter chain
    if_branches: []IfBranch, // if_block: condition → body pairs
    for_var: []const u8, // for_block: loop variable name (comma-separated for unpacking)
    for_iter: VarPath, // for_block: iterable path
    for_iter_filters: []FilterSpec, // for_block: filters on iterable
    for_body: []CompiledNode, // for_block: body nodes
    for_empty: []CompiledNode, // for_block: empty clause nodes
    children: []CompiledNode, // block_def/include/macro_def: child nodes
    super_children: ?[]CompiledNode = null, // block_def: parent's content for {{ super() }}
    block_name: []const u8, // block_def/macro_def: name
    set_name: []const u8, // set_var: variable name
    macro_params: []MacroParam, // macro_def: parameter list
    macro_args: [][]const u8, // macro_call: argument expressions
    expr: ?*Expr, // variable: evaluated expression (for math/ternary/concat)
    ignore_missing: bool = false, // dynamic_include: silently skip if template not found
    /// for_block: the `if` clause of `{% for x in xs if cond %}`.
    ///
    /// Jinja filters the sequence BEFORE building the loop object, so
    /// `loop.length`, `loop.last` and `loop.index` all count only the items
    /// that passed. Applying this as a skip inside the loop body would give
    /// the right output but the wrong loop metadata, so the renderer
    /// pre-filters into a new sequence instead.
    for_filter: ?*Expr = null,
    /// for_block: which parts of the `loop` object the body actually uses.
    ///
    /// Materialising `loop` costs a dict plus six writes and two PyLongs per
    /// iteration. Most loop bodies never mention `loop` at all, and the ones
    /// that do usually want a single field, so this is computed once at parse
    /// time and the renderer builds only what is asked for. Conservative by
    /// construction: anything the scan cannot see through (a macro call, an
    /// include) sets every bit.
    loop_uses: u8 = LOOP_USES_ALL,
    /// macro_def: which of the reference's special names the body reads —
    /// `caller`, `varargs`, `kwargs` — each of which changes what a call may
    /// pass. Worked out from the body when the macro is compiled or read back
    /// from a cache, never stored. Defaults to all three, the reading under
    /// which no call is refused for an argument the macro might have taken.
    macro_specials: u8 = MACRO_USES_ALL,
};

pub const CompiledTemplate = struct {
    nodes: []CompiledNode,
    // Block registry for inheritance — maps block name → node pointer (supports nested blocks)
    blocks: std.StringHashMapUnmanaged(*CompiledNode),
    // Macro registry — maps macro name → node index
    macros: std.StringHashMapUnmanaged(usize),
    // Source path for error messages
    source_path: []const u8,
    /// The Python filter registry this template renders against, or null
    /// when nothing has registered one. Set once, before the template is
    /// shared, by `_template_bind_filters` (or by the first
    /// `_template_register_filter` naming the template), and never changed
    /// after: a registration publishes a new snapshot INSIDE the registry and
    /// touches nothing in the template. Read atomically because the one-time
    /// set is a compare-and-swap that may race a render of an unbound
    /// template. The template holds one reference on the registry.
    filter_registry: ?*FilterRegistry = null,
    // Template loader callback for imports/includes (Python callable, or null)
    loader: ?*c.PyObject = null,
    // Dynamic extends — expression evaluated at render time to get parent path
    dynamic_extends_expr: ?*Expr = null,
    // Dynamic extends — child nodes preserved for render-time block merging
    dynamic_extends_child_nodes: ?[]CompiledNode = null,
    /// Does rendering this template assign into the context it is handed?
    ///
    /// `{% set %}` writes into the dict the renderer gives it. Most scopes
    /// give it one of their own — a loop builds a per-iteration dict, `with`
    /// and macros build theirs — so those assignments are invisible outside.
    /// An assignment at the OUTERMOST scope has nowhere else to go, and used
    /// to land in the caller's own dictionary: the template edited the data it
    /// was rendered with, and every later render sharing that dict saw a value
    /// nobody supplied. `render` gives such a template a private copy instead,
    /// which is what the reference implementation's per-render context does.
    ///
    /// Computed once here so the copy is charged only to templates that need
    /// it; the ones that never assign at the top level render against the
    /// caller's dict directly and pay nothing.
    ///
    /// Defaults to TRUE so that a construction path which forgets to compute
    /// it is merely slower, never wrong.
    writes_root_scope: bool = true,
    /// The arena holding every byte of this template, or null when the
    /// template's memory belongs to an enclosing compile.
    ///
    /// `{% extends %}` and `{% import %}` compile other templates inside the
    /// outer one and splice pieces of the result in. Those inner templates
    /// share the outer arena and must not release it, so only the compile
    /// that created the arena records it here.
    arena: ?*std.heap.ArenaAllocator = null,

    pub fn deinit(self: *CompiledTemplate) void {
        // The only Python references a template owns: the loader, and its
        // reference on the filter registry. The registry owns the filter
        // callables and releases them when its last holder goes; nothing in
        // the node tree points at a callable.
        if (self.loader) |l| c.Py_DecRef(l);
        if (self.filter_registry) |reg| registryRelease(reg);
        // Every node, string, hash map and expression came out of the arena.
        // One reset returns all of it — there is no tree to walk, and no way
        // to forget a field, which is how five separate leaks lived here.
        if (self.arena) |arena| arenaGive(arena);
    }
};

/// Deep clone a node array — duplicates ALL allocations so the clone is independently owned.
/// Used by {% extends %} to preserve parent block content in super_children,
/// and by dynamic extends to preserve child nodes for render-time block merging.
///
/// SAFETY: Every owned allocation must be cloned. Sharing any allocation between
/// the original and clone causes double-free when both are freed via freeNodes().
fn deepCloneNodes(nodes: []const CompiledNode) []CompiledNode {
    if (nodes.len == 0) return &.{};
    const cloned = allocator.alloc(CompiledNode, nodes.len) catch return &.{};
    for (nodes, 0..) |*node, i| {
        // Copy non-pointer scalar fields (type, ignore_missing, etc.)
        cloned[i] = node.*;
        // SAFETY: Immediately zero ALL owned pointer fields to prevent
        // shared-pointer aliasing if any deep-clone allocation fails.
        // Each field is then overwritten by its deep-clone below.
        cloned[i].text = "";
        cloned[i].block_name = "";
        cloned[i].set_name = "";
        cloned[i].for_var = "";
        cloned[i].children = &.{};
        cloned[i].super_children = null;
        cloned[i].for_body = &.{};
        cloned[i].for_empty = &.{};
        cloned[i].if_branches = &.{};
        cloned[i].var_path = .{ .parts = &.{} };
        cloned[i].for_iter = .{ .parts = &.{} };
        cloned[i].filters = &.{};
        cloned[i].for_iter_filters = &.{};
        cloned[i].macro_params = &.{};
        cloned[i].macro_args = &.{};
        cloned[i].expr = null;
        // for_filter is an owned Expr like `expr`; leaving the copied pointer
        // in place would ALIAS it between original and clone.
        cloned[i].for_filter = null;

        // ── Clone all owned string slices ──
        cloned[i].text = if (node.text.len > 0) (allocator.dupe(u8, node.text) catch "") else "";
        cloned[i].block_name = if (node.block_name.len > 0) (allocator.dupe(u8, node.block_name) catch "") else "";
        cloned[i].set_name = if (node.set_name.len > 0) (allocator.dupe(u8, node.set_name) catch "") else "";
        cloned[i].for_var = if (node.for_var.len > 0) (allocator.dupe(u8, node.for_var) catch "") else "";

        // ── Clone child node arrays (recursive) ──
        cloned[i].children = deepCloneNodes(node.children);
        if (node.super_children) |sc| {
            cloned[i].super_children = deepCloneNodes(sc);
        }
        cloned[i].for_body = deepCloneNodes(node.for_body);
        cloned[i].for_empty = deepCloneNodes(node.for_empty);

        // ── Clone if_branches (condition exprs + body nodes) ──
        if (node.if_branches.len > 0) {
            const branches = allocator.alloc(IfBranch, node.if_branches.len) catch continue;
            for (node.if_branches, 0..) |*branch, bi| {
                branches[bi] = .{
                    .condition_expr = deepCloneExpr(branch.condition_expr),
                    .body = deepCloneNodes(branch.body),
                    .label = branch.label,
                };
                branches[bi].quick = branchTestFor(branches[bi].condition_expr);
            }
            cloned[i].if_branches = branches;
        }

        // ── Clone var_path (owned parts array with owned strings) ──
        cloned[i].var_path = deepCloneVarPath(&node.var_path);

        // ── Clone for_iter VarPath ──
        cloned[i].for_iter = deepCloneVarPath(&node.for_iter);

        // ── Clone filter chains ──
        cloned[i].filters = deepCloneFilters(node.filters);
        cloned[i].for_iter_filters = deepCloneFilters(node.for_iter_filters);

        // ── Clone macro params ──
        cloned[i].macro_params = deepCloneMacroParams(node.macro_params);

        // ── Clone macro args ──
        cloned[i].macro_args = deepCloneMacroArgs(node.macro_args);

        // ── Clone expression tree ──
        cloned[i].expr = deepCloneExpr(node.expr);
        cloned[i].for_filter = deepCloneExpr(node.for_filter);
    }
    return cloned;
}

/// Deep clone a VarPath — duplicates the parts array and each part string.
fn deepCloneVarPath(vp: *const VarPath) VarPath {
    if (vp.parts.len == 0) return .{ .parts = &.{} };
    const parts = allocator.alloc([:0]const u8, vp.parts.len) catch return .{ .parts = &.{} };
    for (vp.parts, 0..) |p, pi| {
        parts[pi] = allocator.dupeSentinel(u8, p, 0) catch "";
    }
    return VarPath.init(parts);
}

/// Deep clone a filter chain — duplicates the FilterSpec array, each name and arg.
fn deepCloneFilters(filters: []const FilterSpec) []FilterSpec {
    if (filters.len == 0) return &.{};
    const cloned = allocator.alloc(FilterSpec, filters.len) catch return &.{};
    for (filters, 0..) |*f, fi| {
        cloned[fi] = f.*;
        cloned[fi].name = allocator.dupe(u8, f.name) catch "";
        // bounded: a clone that cannot allocate leaves the filter argument absent rather than
        // pointing at the ORIGINAL template's arena, which is the one thing a deep clone must
        // never do - the arenas are pooled and the original may be released while the clone is
        // still rendering.
        cloned[fi].arg = if (f.arg) |a| (allocator.dupe(u8, a) catch null) else null;
    }
    return cloned;
}

/// Deep clone an Expr tree (recursive). Returns null if input is null.
fn deepCloneExpr(expr: ?*const Expr) ?*Expr {
    const e = expr orelse return null;
    const cloned = allocator.create(Expr) catch return null;
    cloned.* = e.*;
    // Clone owned string
    cloned.str_val = if (e.str_val.len > 0 and e.type != .literal_var)
        (allocator.dupe(u8, e.str_val) catch "")
    else
        e.str_val; // literal_var str_val is "" or alias into var_path — safe as empty
    // Clone var_path
    cloned.var_path = deepCloneVarPath(&e.var_path);
    // Recursively clone sub-expressions
    cloned.left = deepCloneExpr(e.left);
    cloned.right = deepCloneExpr(e.right);
    cloned.ternary_false = deepCloneExpr(e.ternary_false);
    // Clone call_args
    if (e.call_args) |args| {
        // bounded: a call whose argument list cannot be cloned is left with no arguments rather
        // than with the original template's; the branch below only fills the clone when the
        // allocation succeeded.
        const cloned_args = allocator.alloc(*Expr, args.len) catch null;
        if (cloned_args) |ca| {
            for (args, 0..) |a, ai| {
                ca[ai] = deepCloneExpr(a) orelse continue;
            }
            cloned.call_args = ca;
        }
    }
    return cloned;
}

/// Deep clone a MacroParam array — duplicates names and default values.
fn deepCloneMacroParams(params: []const MacroParam) []MacroParam {
    if (params.len == 0) return &.{};
    var cloned = allocator.alloc(MacroParam, params.len) catch return &.{};
    for (params, 0..) |*p, pi| {
        cloned[pi].name = allocator.dupe(u8, p.name) catch "";
        // bounded: a default value that cannot be cloned is absent rather than pointing into
        // the original template's arena.
        cloned[pi].default_val = if (p.default_val) |d| (allocator.dupe(u8, d) catch null) else null;
    }
    return cloned;
}

/// Deep clone a macro args array — duplicates each string.
fn deepCloneMacroArgs(args: []const []const u8) [][]const u8 {
    if (args.len == 0) return &.{};
    var cloned = allocator.alloc([]const u8, args.len) catch return &.{};
    for (args, 0..) |a, ai| {
        cloned[ai] = allocator.dupe(u8, a) catch "";
    }
    return cloned;
}

fn freeVarPath(vp: *VarPath) void {
    for (vp.parts) |p| allocator.free(p);
    allocator.free(vp.parts);
    // `shapes` and `keys` are derived arrays `VarPath.init` allocates
    // alongside `parts`. A path built while COMPILING is arena-owned and this
    // never runs for it, which is why they were missed here — but a path built
    // during a RENDER (a macro argument, a re-parsed filter argument) comes from
    // the ordinary allocator and must give all three back. Freeing one of
    // three leaked the other two on every render that parsed a path.
    if (vp.shapes.len > 0) allocator.free(vp.shapes);
    if (vp.keys.len > 0) allocator.free(vp.keys);
    if (vp.sub_keys.len > 0) allocator.free(vp.sub_keys);
    if (vp.base_keys.len > 0) allocator.free(vp.base_keys);
}

fn freeFilters(filters: []FilterSpec) void {
    for (filters) |*f| {
        allocator.free(f.name);
        if (f.arg) |a| allocator.free(a);
    }
    allocator.free(filters);
}

// ── Lexer ────────────────────────────────────────────────────────────────────

/// True when nothing but whitespace has been emitted since the last line
/// break — the condition Jinja's `lstrip_blocks` actually tests.
///
/// It cannot be recovered by inspecting the previous text token alone: with
/// `trim_blocks` on, the newline that started the line was consumed by the
/// preceding tag and never appears in any token. Tracking it as the tokenizer
/// walks is the only way to see both cases.
fn updateLinePristine(pristine: bool, text: []const u8) bool {
    if (std.mem.findScalarLast(u8, text, '\n')) |nl| {
        // A newline resets the line; only what follows it matters.
        return isAllBlank(text[nl + 1 ..]);
    }
    return pristine and isAllBlank(text);
}

fn isAllBlank(text: []const u8) bool {
    for (text) |ch| {
        if (ch != ' ' and ch != '\t' and ch != '\r') return false;
    }
    return true;
}

fn tokenize(source: []const u8) !std.ArrayList(Token) {
    var tokens: std.ArrayList(Token) = .empty;
    var pos: usize = 0;
    var line_pristine = true;
    // Source offset just past the most recent text token. A tag can only
    // trim text that reaches it.
    var text_ends_at: usize = std.math.maxInt(usize);

    const d = custom_delimiters orelse DEFAULT_DELIMS;

    while (pos < source.len) {
        // Look for next tag opener using configured delimiters
        var next_tag: ?usize = null;
        var tag_type: TokenType = .text;
        var open_len: usize = 2;

        var scan = pos;
        while (scan < source.len) : (scan += 1) {
            // Check variable start (e.g., "{{")
            if (scan + d.var_start.len <= source.len and std.mem.eql(u8, source[scan..][0..d.var_start.len], d.var_start)) {
                next_tag = scan;
                tag_type = .var_expr;
                open_len = d.var_start.len;
                break;
            }
            // Check block start (e.g., "{%")
            if (scan + d.block_start.len <= source.len and std.mem.eql(u8, source[scan..][0..d.block_start.len], d.block_start)) {
                next_tag = scan;
                tag_type = .tag;
                open_len = d.block_start.len;
                break;
            }
            // Check comment start (e.g., "{#")
            if (scan + d.comment_start.len <= source.len and std.mem.eql(u8, source[scan..][0..d.comment_start.len], d.comment_start)) {
                next_tag = scan;
                tag_type = .comment;
                open_len = d.comment_start.len;
                break;
            }
        }

        if (next_tag) |tag_start| {
            // Emit text before this tag
            if (tag_start > pos) {
                const raw_text = source[pos..tag_start];
                line_pristine = updateLinePristine(line_pristine, raw_text);
                try tokens.append(allocator, .{
                    .type = .text,
                    .content = try allocator.dupe(u8, raw_text),
                });
                // Where that text ENDS in the source. A `-` strips the
                // whitespace physically adjacent to its tag, so only a text
                // run that reaches this tag is a candidate.
                text_ends_at = tag_start;
            }

            // Find closing delimiter
            const close_delim: []const u8 = switch (tag_type) {
                .var_expr => d.var_end,
                .tag => d.block_end,
                .comment => d.comment_end,
                // unreachable: this switch runs inside the branch that has already matched a
                // tag opener, so tag_type is one of the three tag kinds; the .text case is
                // handled before it, by the code that emits the literal run.
                .text => unreachable,
            };
            var content_start = tag_start + open_len;

            // Check for trim-left marker: {{- or {%- or {#-
            var trim_left = false;
            if (content_start < source.len and source[content_start] == '-') {
                trim_left = true;
                content_start += 1;
            }

            // An UNTERMINATED tag is a broken template, not text.
            //
            // Emitting the rest as literal output meant a template with a typo
            // rendered — `{% if x %}` with no `{% endif %}` produced a prompt
            // that simply stopped, and `{{ name` put the tag's own source into
            // it. The reference refuses to compile either, and refusing is the
            // only answer that cannot be mistaken for a result: a truncated
            // prompt nothing reports is the failure this engine most needs to
            // not have.
            const close_pos = findCloseDelimiter(source[content_start..], close_delim, tag_type) orelse {
                py.setError(
                    "TemplateSyntaxError: unexpected end of template, expected '{s}'",
                    .{close_delim},
                );
                return error.TokenizeError;
            };
            var content_end = content_start + close_pos;

            // Check for trim-right marker: -}} or -%} or -#}
            var trim_right = false;
            if (content_end > content_start and source[content_end - 1] == '-') {
                trim_right = true;
                content_end -= 1;
            }

            const content = std.mem.trim(u8, source[content_start..content_end], " \t\n\r");

            // Handle {% raw %} blocks — pass content through as literal text
            if (tag_type == .tag and std.mem.eql(u8, content, "raw")) {
                // Build endraw pattern: e.g., "{% endraw %}" with configured delimiters
                // checked: the next two lines compute the pattern's length from the configured
                // delimiters and only build it when it fits this buffer - otherwise the raw
                // block is left unterminated rather than matched against a shortened pattern.
                var endraw_buf: [64]u8 = undefined;
                const endraw_len = d.block_start.len + " endraw ".len + d.block_end.len;
                if (endraw_len <= endraw_buf.len) {
                    var ep: usize = 0;
                    @memcpy(endraw_buf[ep..][0..d.block_start.len], d.block_start);
                    ep += d.block_start.len;
                    @memcpy(endraw_buf[ep..][0..8], " endraw ");
                    ep += 8;
                    @memcpy(endraw_buf[ep..][0..d.block_end.len], d.block_end);
                    ep += d.block_end.len;
                    const endraw_pattern = endraw_buf[0..ep];
                    const raw_end = std.mem.find(u8, source[content_start + close_pos + close_delim.len ..], endraw_pattern);
                    if (raw_end) |re| {
                        const raw_start = content_start + close_pos + close_delim.len;
                        try tokens.append(allocator, .{
                            .type = .text,
                            .content = try allocator.dupe(u8, source[raw_start .. raw_start + re]),
                        });
                        pos = raw_start + re + endraw_pattern.len;
                        continue;
                    }
                }
            }

            // Whitespace control applies to COMMENTS too. `{#- ... #}` trims
            // the text before it exactly like `{%- ... %}`, and Jinja counts a
            // comment as a block tag for lstrip_blocks. Keeping this inside
            // the `!= .comment` branch below meant a trimming comment left the
            // preceding newline in place, so templates that use `{#- ... #}`
            // as a section separator emitted a stray blank line between every
            // section.
            {
                // lstrip_blocks: drop inline whitespace between a line start
                // and a BLOCK tag, so an indented `{% if %}` does not emit its
                // indentation. Applies to block tags only -- Jinja leaves
                // `{{ }}` alone, which is what lets a template indent its
                // control flow without indenting its output.
                //
                // An explicit `{%-` already did this and takes precedence, so
                // the two never fight: trim_left strips ALL preceding
                // whitespace including newlines, this strips only back to the
                // line start.
                if (lstrip_blocks_enabled and (tag_type == .tag or tag_type == .comment) and !trim_left and
                    tokens.items.len > 0)
                {
                    const last = &tokens.items[tokens.items.len - 1];
                    if (last.type == .text) {
                        var cut = last.content.len;
                        while (cut > 0 and (last.content[cut - 1] == ' ' or last.content[cut - 1] == '\t')) {
                            cut -= 1;
                        }
                        // Only strip when nothing but whitespace separates the
                        // tag from the LINE START; text earlier on the same
                        // line means the whitespace is content.
                        //
                        // `cut == 0` (the whole text run is blanks) only means
                        // line-start if nothing has been emitted on this line
                        // yet — which `line_pristine` tracks, because the
                        // preceding newline may have been swallowed by
                        // trim_blocks and so is not visible in this token.
                        // Treating cut == 0 as line-start unconditionally ate
                        // the space in `{{ x }} {% endfor %}`, which Jinja
                        // keeps; requiring a literal '\n' missed the
                        // trim_blocks case and left indentation behind.
                        const at_line_start = if (cut > 0)
                            last.content[cut - 1] == '\n'
                        else
                            line_pristine;
                        if (cut < last.content.len and at_line_start) {
                            const old = last.content;
                            last.content = allocator.dupe(u8, old[0..cut]) catch old;
                            if (last.content.ptr != old.ptr) allocator.free(old);
                        }
                    }
                }

                // `{%-` strips the whitespace between this tag and whatever
                // precedes it IN THE SOURCE. A comment produces no token, so
                // trimming "the last text token" reached back THROUGH one to
                // text the comment had separated: a template opening with a
                // line of prose, a comment, and a `{%- set %}` lost the
                // newline after the prose, and every one of its 93 rendered
                // prompts started on the wrong line. Adjacency is the test.
                if (trim_left and text_ends_at == tag_start and tokens.items.len > 0) {
                    const last = &tokens.items[tokens.items.len - 1];
                    if (last.type == .text) {
                        const trimmed = std.mem.trimEnd(u8, last.content, " \t\n\r");
                        if (trimmed.len < last.content.len) {
                            const old = last.content;
                            last.content = allocator.dupe(u8, trimmed) catch last.content;
                            allocator.free(old);
                        }
                    }
                }

                // A comment produces no node — only its whitespace effects,
                // which were applied above.
                if (tag_type != .comment) {
                    try tokens.append(allocator, .{
                        .type = tag_type,
                        .content = try allocator.dupe(u8, content),
                        .trim_left = trim_left,
                        .trim_right = trim_right,
                        .offset = tag_start,
                    });
                }
            }

            // Move past the closing delimiter
            pos = content_start + close_pos + close_delim.len;

            // A TAG is content on its line too. `lstrip_blocks` asks whether
            // the whitespace before a block tag is at a LINE START, and the
            // reference asks that of the SOURCE — so `{{ x }} {% endfor %}`
            // keeps its space, because what precedes the space is `}}` and not
            // a newline. Tracking only emitted TEXT left the line looking
            // pristine after a tag, and a one-line template that separates its
            // output with spaces lost every one of them.
            //
            // Set before the two branches below, each of which says explicitly
            // when it has consumed a newline and so genuinely started a line.
            line_pristine = false;

            // If trim_right, strip leading whitespace from next text
            // (handled at emit time: next text token gets trimmed when appended)
            if (trim_right and pos < source.len) {
                // Skip whitespace after closing delimiter
                const skip_from = pos;
                while (pos < source.len and (source[pos] == ' ' or source[pos] == '\t' or source[pos] == '\n' or source[pos] == '\r')) {
                    pos += 1;
                }
                // `-%}` may have eaten one or more newlines; the next run then
                // begins a line even though the break is gone from the tokens.
                if (std.mem.findScalar(u8, source[skip_from..pos], '\n') != null) {
                    line_pristine = true;
                }
            } else if (trim_blocks_enabled and
                (tag_type == .tag or tag_type == .comment) and pos < source.len)
            {
                // A COMMENT ends a line the same way a block tag does, and
                // Jinja trims the newline after both — `X{# c #}\nY` is `XY`.
                // Excluding comments left a blank line wherever a template put
                // a note between two tags, which real templates do constantly:
                // it is how they explain their own branching. The lstrip side
                // has always treated the two alike; only this half disagreed.
                // The newline swallowed below still ENDS the line, so the next
                // text run starts fresh even though no '\n' will appear in it.
                if (source[pos] == '\n' or
                    (source[pos] == '\r' and pos + 1 < source.len and source[pos + 1] == '\n'))
                {
                    line_pristine = true;
                }
                // trim_blocks: swallow the single newline immediately after a
                // block tag, so `{% if x %}\n` does not emit a blank line.
                // Exactly ONE newline (with an optional preceding \r) --
                // unlike `-%}`, which eats all following whitespace.
                if (source[pos] == '\n') {
                    pos += 1;
                } else if (source[pos] == '\r' and pos + 1 < source.len and source[pos + 1] == '\n') {
                    pos += 2;
                }
            }
        } else {
            // No more tags — rest is text
            if (pos < source.len) {
                try tokens.append(allocator, .{
                    .type = .text,
                    .content = try allocator.dupe(u8, source[pos..]),
                });
            }
            break;
        }
    }

    return tokens;
}

// ── Parser ───────────────────────────────────────────────────────────────────

fn parseVarExpr(expr: []const u8) ParseError!struct { path: VarPath, filters: []FilterSpec } {
    // Split on | for filters: "user.name|lower|default('anon')"
    var parts_list: std.ArrayList([]const u8) = .empty;
    defer parts_list.deinit(allocator);

    // Simple pipe split (doesn't handle pipes inside quotes)
    var start: usize = 0;
    var in_quotes = false;
    for (expr, 0..) |ch, i| {
        if (ch == '\'' or ch == '"') in_quotes = !in_quotes;
        if (ch == '|' and !in_quotes) {
            try parts_list.append(allocator, std.mem.trim(u8, expr[start..i], " "));
            start = i + 1;
        }
    }
    try parts_list.append(allocator, std.mem.trim(u8, expr[start..], " "));

    // First part is the variable path
    const var_str = parts_list.items[0];
    const path = try parseVarPath(var_str);

    // Remaining parts are filters
    var filters: std.ArrayList(FilterSpec) = .empty;
    for (parts_list.items[1..]) |filter_str| {
        try filters.append(allocator, try parseFilter(filter_str));
    }

    return .{
        .path = path,
        .filters = try filters.toOwnedSlice(allocator),
    };
}

// ── Expression Tokenizer ─────────────────────────────────────────────────────
// Proper tokenizer for expression content. Handles all spacing variations,
// multi-char operators, string literals, and numbers as first-class tokens.

const ExprTokenType = enum {
    name, // identifier: x, user, items
    integer_lit, // 42, 100
    float_lit, // 3.14, 1.0
    string_lit, // "hello", 'world' (includes quotes in value)
    plus, // +
    minus, // -
    star, // *
    double_star, // **
    slash, // /
    double_slash, // //
    percent, // %
    tilde, // ~
    lparen, // (
    rparen, // )
    lbracket, // [
    rbracket, // ]
    lbrace, // {
    rbrace, // }
    colon, // :
    assign, // = (single equals — for keyword args)
    dot, // .
    pipe, // |
    comma, // ,
    eq, // ==
    ne, // !=
    lt, // <
    gt, // >
    le, // <=
    ge, // >=
    kw_and,
    kw_or,
    kw_not,
    kw_in,
    kw_is,
    kw_if,
    kw_else,
    kw_true,
    kw_false,
    kw_none,
    eof,
};

const ExprToken = struct {
    type: ExprTokenType,
    value: []const u8, // slice into original source — zero allocation

    /// Where in the expression this token starts.
    ///
    /// Every token records it, because every token can be the one a refusal
    /// names: a token left over after a complete expression, a token where
    /// a closing bracket was required, a digit run too wide for any integer.
    /// The tokenizer runs once per compile, so this is never render work.
    source_offset: usize = 0,
};

/// What a refusal calls a token.
///
/// Never the token's text when that text is the template's own — a name or a
/// literal is whatever length the source says and a message buffer is not —
/// only its kind, or the operator/keyword spelling, which is at most a few
/// bytes and fixed by the lexer.
fn describeToken(tok: ExprToken) []const u8 {
    return switch (tok.type) {
        .name => "a name",
        .integer_lit => "an integer",
        .float_lit => "a float",
        .string_lit => "a string",
        .eof => "the end of the expression",
        else => tok.value,
    };
}

/// The spelling of a token kind the parser can require by name.
fn tokenSpelling(t: ExprTokenType) []const u8 {
    return switch (t) {
        .rparen => "')'",
        .rbracket => "']'",
        .rbrace => "'}'",
        .colon => "':'",
        .comma => "','",
        .name => "a name",
        else => "a token",
    };
}

/// The deepest an expression may nest before the parser refuses it.
///
/// `exprParseTernary` → `Or` → `And` → `Not` → `Compare` → … → `Primary` is a
/// recursive descent, and `Primary` recurses back to the top for a
/// parenthesised sub-expression, a unary `not`/`-`, a filter argument or a
/// subscript. So the nesting depth of the SOURCE is the depth of the native
/// stack, and the source is a string: `{{ ((((…1…)))) }}` with five thousand
/// parentheses takes the process down. A hundred and twenty-eight is beyond
/// any expression a person writes and a long way short of the stack.
const MAX_EXPR_DEPTH: usize = 128;

const ExprParser = struct {
    tokens: []const ExprToken,
    pos: usize,
    /// The length of the expression text, which is where the end-of-input
    /// token stands when a refusal has to name it.
    end_offset: usize = 0,
    /// Recursion currently open in this parse. On the parser rather than a
    /// thread-local because a parser IS one expression's parse, and nesting it
    /// would nest the counter with it.
    depth: usize = 0,

    /// Where the current token starts, for a refusal that names it.
    fn currentOffset(self: *const ExprParser) usize {
        if (self.pos < self.tokens.len) return self.tokens[self.pos].source_offset;
        return self.end_offset;
    }

    /// Refuse the current token: the grammar needed `want` here.
    fn refuseHere(self: *const ExprParser, want: []const u8) ParseError {
        const tok = self.current();
        switch (tok.type) {
            .name, .integer_lit, .float_lit, .string_lit, .eof => py.setError(
                "TemplateSyntaxError: expected {s} at offset {d} of the expression, got {s}",
                .{ want, self.currentOffset(), describeToken(tok) },
            ),
            // An operator or keyword: its spelling is a few bytes the lexer
            // fixed, so it is quoted as written.
            else => py.setError(
                "TemplateSyntaxError: expected {s} at offset {d} of the expression, got '{s}'",
                .{ want, self.currentOffset(), describeToken(tok) },
            ),
        }
        return error.UnexpectedToken;
    }

    /// Refuse anything left after a complete expression.
    ///
    /// The descent stops at the first token no rule wants and returns what it
    /// has; without this the rest of the text was simply dropped, so
    /// `{{ 1 foo }}` rendered `1` and `{{ 0x10 }}` (before the lexer knew the
    /// prefix) rendered `0`. The reference refuses both. Every entry point that
    /// parses a WHOLE expression calls this after it.
    fn expectEnd(self: *const ExprParser) ParseError!void {
        if (self.pos >= self.tokens.len) return;
        return self.refuseHere("the end of the expression");
    }

    /// Enter one level of recursive descent, or refuse.
    fn enter(self: *ExprParser) ParseError!void {
        if (self.depth >= MAX_EXPR_DEPTH) return ParseError.TooDeeplyNested;
        self.depth += 1;
    }

    fn leave(self: *ExprParser) void {
        self.depth -= 1;
    }

    fn current(self: *const ExprParser) ExprToken {
        if (self.pos < self.tokens.len) return self.tokens[self.pos];
        return .{ .type = .eof, .value = "" };
    }

    fn advance(self: *ExprParser) ExprToken {
        const tok = self.current();
        if (self.pos < self.tokens.len) self.pos += 1;
        return tok;
    }

    fn check(self: *const ExprParser, t: ExprTokenType) bool {
        return self.current().type == t;
    }

    fn match(self: *ExprParser, t: ExprTokenType) bool {
        if (self.check(t)) {
            _ = self.advance();
            return true;
        }
        return false;
    }

    fn expect(self: *ExprParser, t: ExprTokenType) ParseError!ExprToken {
        if (self.check(t)) return self.advance();
        return self.refuseHere(tokenSpelling(t));
    }

    fn checkAny(self: *const ExprParser, types: []const ExprTokenType) bool {
        const cur = self.current().type;
        for (types) |t| {
            if (cur == t) return true;
        }
        return false;
    }
};

/// A byte that may start a name.
///
/// Every byte of a multi-byte UTF-8 sequence counts, because the reference
/// takes any identifier Python does (`{{ café }}`). ASCII-only, `café` lexed as
/// the name `caf` and two bytes the lexer skipped, and rendered whatever `caf`
/// was. The source reaches the lexer as UTF-8 from a Python `str`, so a run of
/// these bytes is a run of whole characters.
fn isNameStart(ch: u8) bool {
    return (ch >= 'a' and ch <= 'z') or (ch >= 'A' and ch <= 'Z') or ch == '_' or ch >= 0x80;
}

fn isNameChar(ch: u8) bool {
    return isNameStart(ch) or (ch >= '0' and ch <= '9');
}

fn classifyKeyword(word: []const u8) ExprTokenType {
    if (std.mem.eql(u8, word, "and")) return .kw_and;
    if (std.mem.eql(u8, word, "or")) return .kw_or;
    if (std.mem.eql(u8, word, "not")) return .kw_not;
    if (std.mem.eql(u8, word, "in")) return .kw_in;
    if (std.mem.eql(u8, word, "is")) return .kw_is;
    if (std.mem.eql(u8, word, "if")) return .kw_if;
    if (std.mem.eql(u8, word, "else")) return .kw_else;
    if (std.mem.eql(u8, word, "True") or std.mem.eql(u8, word, "true")) return .kw_true;
    if (std.mem.eql(u8, word, "False") or std.mem.eql(u8, word, "false")) return .kw_false;
    if (std.mem.eql(u8, word, "None") or std.mem.eql(u8, word, "none")) return .kw_none;
    return .name;
}

/// Consume one decimal digit run starting at `from` (which is a digit):
/// `\d+(_\d+)*`, and return where it ends.
///
/// A `_` is a separator only BETWEEN two digits. One that is not — the last
/// character of the run, doubled, or followed by anything but a digit — is
/// refused here with the offsets of the literal and of the `_`, rather than
/// ending the number and leaving the rest to lex as a name.
fn scanDigitRun(input: []const u8, literal_start: usize, from: usize) ParseError!usize {
    var pos = from;
    while (pos < input.len and input[pos] >= '0' and input[pos] <= '9') pos += 1;
    while (pos < input.len and input[pos] == '_') {
        if (pos + 1 < input.len and input[pos + 1] >= '0' and input[pos + 1] <= '9') {
            pos += 1;
            while (pos < input.len and input[pos] >= '0' and input[pos] <= '9') pos += 1;
            continue;
        }
        py.setError(
            "TemplateSyntaxError: the numeric literal at offset {d} of the expression has a misplaced digit separator at offset {d} (an underscore must stand between two digits)",
            .{ literal_start, pos },
        );
        return error.BadSyntax;
    }
    return pos;
}

/// A numeric token's digits with the `_` separators taken out.
///
/// The lexer leaves the separators in the token because a token is a slice of
/// the template source and owns nothing — `tokens.deinit` frees the list and
/// never a value. So the digits without them are made HERE, at the two parse
/// sites that read a number, and only when the token has a separator at all:
/// the common literal is handed back as the token itself. A short one is
/// copied into the caller's stack buffer, a long one into an allocation that
/// `deinit` returns.
const NumberDigits = struct {
    text: []const u8,
    heap: ?[]u8 = null,

    fn deinit(self: *const NumberDigits) void {
        if (self.heap) |h| allocator.free(h);
    }
};

fn numberDigits(value: []const u8, buf: []u8) error{OutOfMemory}!NumberDigits {
    const separators = std.mem.count(u8, value, "_");
    if (separators == 0) return .{ .text = value };
    const len = value.len - separators;
    var heap: ?[]u8 = null;
    // bounded: the stack buffer is used only when the stripped digits fit in it (the test on
    // this line); anything longer goes into an allocation sized from the digits themselves.
    const out: []u8 = if (len <= buf.len) buf[0..len] else blk: {
        heap = try allocator.alloc(u8, len);
        break :blk heap.?;
    };
    var i: usize = 0;
    for (value) |d| {
        if (d == '_') continue;
        out[i] = d;
        i += 1;
    }
    return .{ .text = out, .heap = heap };
}

/// Whether `ch` is a digit of `radix` (2, 8 or 16), either case for hex.
fn isRadixDigit(ch: u8, radix: u8) bool {
    return switch (radix) {
        2 => ch == '0' or ch == '1',
        8 => ch >= '0' and ch <= '7',
        else => (ch >= '0' and ch <= '9') or (ch >= 'a' and ch <= 'f') or (ch >= 'A' and ch <= 'F'),
    };
}

fn tokenizeExpr(input: []const u8) ParseError!std.ArrayList(ExprToken) {
    var tokens: std.ArrayList(ExprToken) = .empty;
    errdefer tokens.deinit(allocator);
    var pos: usize = 0;

    while (pos < input.len) {
        const ch = input[pos];

        // 1. Skip whitespace — the reference's `\s`, so a vertical tab or a form
        // feed separates tokens rather than being an unknown character.
        if (ch == ' ' or ch == '\t' or ch == '\n' or ch == '\r' or ch == 0x0b or ch == 0x0c) {
            pos += 1;
            continue;
        }

        // 2. String literals
        if (ch == '\'' or ch == '"') {
            const start = pos;
            pos += 1;
            while (pos < input.len and input[pos] != ch) {
                if (input[pos] == '\\' and pos + 1 < input.len) pos += 1;
                pos += 1;
            }
            if (pos >= input.len) {
                // No closing quote. The token used to end at the end of the
                // expression anyway, and the parser took its last character
                // for the quote — `{{ 'abc }}` rendered `ab`, and a lone `'`
                // sliced past its own start.
                py.setError(
                    "TemplateSyntaxError: the string literal at offset {d} of the expression is never closed",
                    .{start},
                );
                return error.BadSyntax;
            }
            pos += 1; // closing quote
            try tokens.append(allocator, .{ .type = .string_lit, .value = input[start..pos], .source_offset = start });
            continue;
        }

        // 3. Numbers: digits, an optional fraction, an optional exponent.
        //
        // The exponent is the form the reference implementation writes a very
        // large or very small number in, and without it `{{ 1e300 }}` was not
        // a large number, it was a template that would not compile — the digit
        // run lexed as an integer and `e300` after it as a name, which is a
        // syntax error the caller reads as "the template is broken" rather
        // than "this spelling is not supported". A literal with an exponent is
        // a float, the way `1e5` is a float and not the integer 100000 in the
        // reference: the marker is what decides it, not the value.
        //
        // Every digit run — the integer part, the fraction, the exponent — may
        // carry `_` BETWEEN two digits (`1_000`, `0.000_1`, `1e1_0`), as in the
        // reference and in Python. Without that `{{ 1_000 }}` was the literal
        // `1` followed by the name `_000`, and rendered `1`: a wrong number,
        // not an error. A `_` anywhere else next to a digit run — trailing,
        // doubled, or in front of a fraction — is refused with its offset,
        // because the reference refuses it and the alternative is that same
        // silent truncation. The separators stay in the token; the two parse
        // sites read the digits without them.
        // A `0x`/`0o`/`0b` prefix (either case) reads a hexadecimal, octal or
        // binary integer, `_` allowed before any digit including the first, as
        // in the reference: `0x_ff`, `0b1_0`. Without this `{{ 0x10 }}` was the
        // integer 0 and the name `x10`, and rendered `0`. The prefix counts
        // only when a digit of its base follows it (after at most one `_`) —
        // otherwise it is the reference's reading too: the integer 0 and a
        // name, which the end-of-expression check then refuses.
        if (ch == '0' and pos + 1 < input.len) prefixed: {
            const radix: u8 = switch (input[pos + 1]) {
                'x', 'X' => 16,
                'o', 'O' => 8,
                'b', 'B' => 2,
                else => break :prefixed,
            };
            const start = pos;
            var scan = pos + 2;
            var digit_count: usize = 0;
            while (true) {
                var at = scan;
                if (at < input.len and input[at] == '_') at += 1;
                if (at < input.len and isRadixDigit(input[at], radix)) {
                    scan = at + 1;
                    digit_count += 1;
                    continue;
                }
                break;
            }
            if (digit_count == 0) break :prefixed;
            if (scan < input.len and input[scan] == '_') {
                py.setError(
                    "TemplateSyntaxError: the numeric literal at offset {d} of the expression has a misplaced digit separator at offset {d} (an underscore must stand between two digits)",
                    .{ start, scan },
                );
                return error.BadSyntax;
            }
            try tokens.append(allocator, .{
                .type = .integer_lit,
                .value = input[start..scan],
                .source_offset = start,
            });
            pos = scan;
            continue;
        }
        if (ch >= '0' and ch <= '9') {
            const start = pos;
            var is_float = false;
            pos = try scanDigitRun(input, start, pos);
            if (pos < input.len and input[pos] == '.' and pos + 1 < input.len and input[pos + 1] >= '0' and input[pos + 1] <= '9') {
                is_float = true;
                pos = try scanDigitRun(input, start, pos + 1);
            }
            if (pos < input.len and (input[pos] == 'e' or input[pos] == 'E')) {
                var scan = pos + 1;
                if (scan < input.len and (input[scan] == '+' or input[scan] == '-')) scan += 1;
                if (scan < input.len and input[scan] >= '0' and input[scan] <= '9') {
                    pos = try scanDigitRun(input, start, scan);
                    is_float = true;
                } else {
                    // `1e`, `1e+`, `1e-`: a number that does not finish. Left
                    // to fall through, the marker would lex as a name and the
                    // failure would be reported about that name, somewhere
                    // else in the expression. Say where it is instead. Only
                    // the offsets go into the message — the literal itself is
                    // whatever length the template says, and a message buffer
                    // is not.
                    py.setError(
                        "TemplateSyntaxError: the numeric literal at offset {d} of the expression has an exponent with no digits (expected a digit at offset {d})",
                        .{ start, scan },
                    );
                    return error.BadSyntax;
                }
            }
            // A leading zero on an INTEGER is refused, as in the reference and
            // in Python 3: `007` is not seven there, it is an error, and
            // reading it as seven here made the same template mean different
            // things in the two engines. Zero itself however it is spelled
            // (`0`, `00`, `0_0`) is still zero, and a fraction or an exponent
            // makes the digit run decimal again (`007.5`, `007e1`).
            if (!is_float and input[start] == '0') {
                for (input[start..pos], 0..) |d, i| {
                    if (d != '0' and d != '_') {
                        py.setError(
                            "TemplateSyntaxError: the integer literal at offset {d} of the expression has a leading zero (a non-zero digit at offset {d}); only zero itself, a fraction or an exponent may start with 0",
                            .{ start, start + i },
                        );
                        return error.BadSyntax;
                    }
                }
            }
            try tokens.append(allocator, .{
                .type = if (is_float) .float_lit else .integer_lit,
                .value = input[start..pos],
                .source_offset = start,
            });
            continue;
        }

        // 4. Multi-char operators (longest match first)
        if (pos + 1 < input.len) {
            const two = input[pos .. pos + 2];
            const tt: ?ExprTokenType = if (std.mem.eql(u8, two, "**")) .double_star else if (std.mem.eql(u8, two, "//")) .double_slash else if (std.mem.eql(u8, two, "==")) .eq else if (std.mem.eql(u8, two, "!=")) .ne else if (std.mem.eql(u8, two, "<=")) .le else if (std.mem.eql(u8, two, ">=")) .ge else null;
            if (tt) |t| {
                try tokens.append(allocator, .{ .type = t, .value = two, .source_offset = pos });
                pos += 2;
                continue;
            }
        }

        // 5. Single-char operators
        const single_type: ?ExprTokenType = switch (ch) {
            '+' => .plus,
            '-' => .minus,
            '*' => .star,
            '/' => .slash,
            '%' => .percent,
            '~' => .tilde,
            '(' => .lparen,
            ')' => .rparen,
            '[' => .lbracket,
            ']' => .rbracket,
            '{' => .lbrace,
            '}' => .rbrace,
            '.' => .dot,
            '|' => .pipe,
            ',' => .comma,
            ':' => .colon,
            '=' => .assign,
            '<' => .lt,
            '>' => .gt,
            else => null,
        };
        if (single_type) |st| {
            try tokens.append(allocator, .{ .type = st, .value = input[pos .. pos + 1], .source_offset = pos });
            pos += 1;
            continue;
        }

        // 6. Names / keywords
        if (isNameStart(ch)) {
            const start = pos;
            while (pos < input.len and isNameChar(input[pos])) pos += 1;
            const word = input[start..pos];
            try tokens.append(allocator, .{ .type = classifyKeyword(word), .value = word, .source_offset = start });
            continue;
        }

        // A character no rule reads — `$`, `@`, `;`, a lone `!`. It used to be
        // skipped, so `{{ x $ }}` rendered `x` and `{{ 1 @ 2 }}` was `1` and a
        // dropped `2`. The reference refuses it, with its position.
        py.setError(
            "TemplateSyntaxError: unexpected character at offset {d} of the expression",
            .{pos},
        );
        return error.BadSyntax;
    }

    return tokens;
}

// ── Unified expression entry point ──────────────────────────────────────────

/// Parse an expression string into an Expr tree with optional filter chain.
/// Used for {{ expr }}, {% if expr %}, {% set x = expr %}.
fn parseExpressionFull(content: []const u8) ParseError!struct { expr: *Expr, filters: []FilterSpec } {
    var tokens = try tokenizeExpr(content);
    defer tokens.deinit(allocator);

    var p = ExprParser{ .tokens = tokens.items, .pos = 0, .end_offset = content.len };
    const expr = try exprParseTopLevel(&p);
    try p.expectEnd();
    // Every constant in the tree, evaluated once, here — after the whole tree
    // exists rather than at each of the dozen places that create a literal,
    // so a new one cannot be added without it.
    foldConstantsIn(expr);

    // Extract trailing filter chain: expr|filter1|filter2(arg)
    // Filters are stored as postfix nodes — peel them off
    var filters: std.ArrayList(FilterSpec) = .empty;
    var current_expr = expr;
    // Walk down left spine of filter_expr nodes to extract filter chain
    // We need to reverse since the outermost filter_expr is the last applied
    var filter_stack: std.ArrayList(FilterSpec) = .empty;
    defer filter_stack.deinit(allocator);
    while (current_expr.type == .filter_expr) {
        // If this filter has multi-args (call_args), stop extraction — leave in expr tree
        // so evalExpr can handle it with properly tokenized arguments
        if (current_expr.call_args != null) break;

        // Same for an argument the text form cannot carry. Flattening turns
        // the argument back into SOURCE, and only some expressions survive
        // that trip: a literal, a name, a dotted path, a subscript. An
        // argument that is computed — `join(sep * 2)`, `round(1 + 1)`,
        // `format(cost / 10000)` — does not, and it did not fail loudly: the
        // serialiser produced text nothing could resolve, so the filter ran as
        // if it had been given NO argument. `join` dropped its separator and
        // `round` its precision, silently, because those arguments are
        // optional. `format` is where it finally raised, since `%d` with a
        // missing argument is a TypeError, and that reached users as a 500.
        //
        // Leaving the node in the tree is what the multi-argument case above
        // already does, and evalExpr evaluates it properly there.
        // All of it: `xs[m()]` is a subscript, whose outermost node has a
        // text form, around a call, which has none.
        if (current_expr.right) |arg_expr| {
            if (!argSurvivesTextForm(arg_expr.type) or !argHasTextForm(arg_expr)) break;
            // A filter this engine does not implement is a Python callable,
            // which takes VALUES: its argument stays in the tree, where the
            // dispatcher evaluates it, rather than becoming text that would
            // have to be parsed back into one.
            if (getNativeFilterId(current_expr.str_val) < 0) break;
        }

        try filter_stack.append(allocator, .{
            .name = try allocator.dupe(u8, current_expr.str_val),
            .arg = if (current_expr.right) |arg_expr| blk: {
                // Literals keep their BARE text, because native filters
                // consume `arg` as a raw string — `join(',')` must see `,`
                // and not `','`.
                if (arg_expr.type == .literal_str) {
                    break :blk try allocator.dupe(u8, arg_expr.str_val);
                } else if (arg_expr.type == .literal_int) {
                    // bounded: the decimal form of an i64 is at most twenty digits and a sign,
                    // and bufPrint refuses rather than writing a partial number.
                    var buf: [24]u8 = undefined;
                    // bounded: the decimal form of an i64 is at most twenty digits and a sign,
                    // and bufPrint refuses rather than writing a partial number.
                    const s = std.mem.print(&buf, "{d}", .{arg_expr.int_val}) catch break :blk null;
                    break :blk try allocator.dupe(u8, s);
                }
                // Anything else — a NAME, a dotted path, a nested filter --
                // used to become null, which silently dropped the argument:
                // `x | default(other)` had no fallback at all and rendered
                // empty. Serialize it back to source text so the render side
                // can resolve it against the context (resolveArgValue treats
                // an unquoted token as a name, which is exactly this case).
                var argbuf: std.ArrayList(u8) = .empty;
                serializeExprToArgString(arg_expr, &argbuf) catch {
                    argbuf.deinit(allocator);
                    break :blk null;
                };
                break :blk try argbuf.toOwnedSlice(allocator);
            } else null,
            // A serialised STRING literal comes back without its quotes, so
            // the flag has to carry what the text no longer says.
            .arg_quoted = if (current_expr.right) |ae| ae.type == .literal_str else false,
            .native_id = getNativeFilterId(current_expr.str_val),
        });
        const inner = current_expr.left.?;
        if (current_expr.str_val.len > 0) allocator.free(current_expr.str_val);
        if (current_expr.right) |r| {
            r.deinit();
            allocator.destroy(r);
        }
        current_expr.left = null;
        current_expr.right = null;
        allocator.destroy(current_expr);
        current_expr = inner;
    }
    // Reverse the filter stack (outermost → innermost becomes left-to-right)
    var fi: usize = filter_stack.items.len;
    while (fi > 0) {
        fi -= 1;
        try filters.append(allocator, filter_stack.items[fi]);
    }

    return .{
        .expr = current_expr,
        .filters = try filters.toOwnedSlice(allocator),
    };
}

/// Decode backslash escapes in the INNER text of a string literal (quotes
/// already removed by the caller).
///
/// Jinja resolves `'a\nb'` to a real newline; the engine used to emit the two
/// characters `\` and `n`. Every AI chat template writes its control tokens as
/// literals ending in `\n`, so an unprocessed escape corrupts every line
/// boundary of every rendered prompt — silently, since the output still looks
/// plausible.
///
/// Decoding happens ONCE at parse time, never per render: the returned buffer
/// is stored in the compiled node, so the render path stays the same zero-copy
/// slice it was before. The common literal has no backslash at all, and that
/// case returns a plain dupe without scanning twice.
///
/// An unrecognised escape is preserved verbatim (backslash included), matching
/// Python's behaviour for unknown escapes rather than silently eating the
/// backslash.
fn unescapeLiteral(inner: []const u8) ParseError![]u8 {
    if (std.mem.findScalar(u8, inner, '\\') == null) {
        return allocator.dupe(u8, inner);
    }

    var out: std.ArrayList(u8) = .empty;
    errdefer out.deinit(allocator);
    // Escapes only ever shrink the text, so one reservation avoids regrowth.
    try out.ensureTotalCapacity(allocator, inner.len);

    var i: usize = 0;
    while (i < inner.len) {
        if (inner[i] != '\\' or i + 1 >= inner.len) {
            try out.append(allocator, inner[i]);
            i += 1;
            continue;
        }
        const esc = inner[i + 1];
        i += 2;
        switch (esc) {
            'n' => try out.append(allocator, '\n'),
            't' => try out.append(allocator, '\t'),
            'r' => try out.append(allocator, '\r'),
            '\\' => try out.append(allocator, '\\'),
            '\'' => try out.append(allocator, '\''),
            '"' => try out.append(allocator, '"'),
            '0' => try out.append(allocator, 0),
            'a' => try out.append(allocator, 0x07),
            'b' => try out.append(allocator, 0x08),
            'f' => try out.append(allocator, 0x0C),
            'v' => try out.append(allocator, 0x0B),
            'x', 'u', 'U' => {
                // \xNN, \uNNNN, \UNNNNNNNN -> UTF-8. A malformed or truncated
                // sequence is emitted verbatim rather than guessed at.
                const width: usize = switch (esc) {
                    'x' => 2,
                    'u' => 4,
                    else => 8,
                };
                if (i + width > inner.len) {
                    try out.append(allocator, '\\');
                    try out.append(allocator, esc);
                    continue;
                }
                const digits = inner[i .. i + width];
                const code = std.fmt.parseInt(u21, digits, 16) catch {
                    try out.append(allocator, '\\');
                    try out.append(allocator, esc);
                    continue;
                };
                if (esc == 'x') {
                    // \xNN is a BYTE in Python's str escapes only up to 0x7F
                    // being ASCII; above that it is a code point. Encode as
                    // UTF-8 either way so the result is always valid text —
                    // the render path hands these bytes to PyUnicode.
                    // bounded: four bytes is the longest a UTF-8 encoding of any code point can
                    // be, and utf8Encode returns how many of them it wrote.
                    var buf: [4]u8 = undefined;
                    const n = std.unicode.utf8Encode(code, &buf) catch {
                        try out.append(allocator, '\\');
                        try out.append(allocator, esc);
                        continue;
                    };
                    // checked: n is what utf8Encode reported, at most the four bytes of the
                    // buffer above.
                    try out.appendSlice(allocator, buf[0..n]);
                } else {
                    // bounded: four bytes is the longest a UTF-8 encoding of any code point can
                    // be, and utf8Encode returns how many of them it wrote.
                    var buf: [4]u8 = undefined;
                    const n = std.unicode.utf8Encode(code, &buf) catch {
                        try out.append(allocator, '\\');
                        try out.append(allocator, esc);
                        continue;
                    };
                    // checked: n is what utf8Encode reported, at most the four bytes of the
                    // buffer above.
                    try out.appendSlice(allocator, buf[0..n]);
                }
                i += width;
            },
            else => {
                // Unknown escape: keep both characters, as Python does.
                try out.append(allocator, '\\');
                try out.append(allocator, esc);
            },
        }
    }
    return out.toOwnedSlice(allocator);
}

/// Re-wrap a decoded literal in its original quote character.
///
/// `VarPath` uses the surrounding quotes as the marker that says "this part is
/// a literal, not a name" (see `resolveVar`). Keeping that marker while
/// decoding the inside means the render path needs no change at all: it still
/// slices `[1..len-1]` and now gets already-decoded bytes.
///
/// The decoded text may itself contain the quote character (from `\'`), which
/// is harmless because nothing rescans for a closing quote after this point —
/// only the first and last bytes are ever stripped.
fn dupeLiteralDecoded(quoted: []const u8) ParseError![:0]const u8 {
    const quote = quoted[0];
    const decoded = try unescapeLiteral(quoted[1 .. quoted.len - 1]);
    defer allocator.free(decoded);

    const buf = try allocator.allocSentinel(u8, decoded.len + 2, 0);
    buf[0] = quote;
    @memcpy(buf[1 .. decoded.len + 1], decoded);
    buf[decoded.len + 1] = quote;
    return buf;
}

fn parseVarPath(var_str: []const u8) ParseError!VarPath {
    // Handle string literals
    if (var_str.len >= 2 and (var_str[0] == '\'' or var_str[0] == '"') and var_str[var_str.len - 1] == var_str[0]) {
        // String literal — store as single-part path with quote marker, with
        // escapes already decoded so the render path stays a plain slice.
        var parts = try allocator.alloc([:0]const u8, 1);
        parts[0] = try dupeLiteralDecoded(var_str);
        return VarPath.init(parts);
    }

    // Handle numeric literals (int or float) — don't split on '.'
    if (var_str.len > 0 and (var_str[0] >= '0' and var_str[0] <= '9' or var_str[0] == '-')) {
        if (std.fmt.parseFloat(f64, var_str)) |_| {
            var parts = try allocator.alloc([:0]const u8, 1);
            parts[0] = try allocator.dupeSentinel(u8, var_str, 0);
            return VarPath.init(parts);
        } else |_| {}
    }

    var parts: std.ArrayList([:0]const u8) = .empty;
    var it = std.mem.splitScalar(u8, var_str, '.');
    while (it.next()) |part| {
        if (part.len > 0) {
            try parts.append(allocator, try allocator.dupeSentinel(u8, part, 0));
        }
    }
    return VarPath.init(try parts.toOwnedSlice(allocator));
}

fn parseFilter(filter_str: []const u8) ParseError!FilterSpec {
    // "default('fallback')" → name="default", arg="fallback"
    const paren = std.mem.find(u8, filter_str, "(");
    const name = if (paren) |p| filter_str[0..p] else filter_str;

    var arg: ?[]const u8 = null;
    var quoted = false;
    if (paren) |p| {
        const close = std.mem.findLast(u8, filter_str, ")") orelse filter_str.len;
        var raw_arg = filter_str[p + 1 .. close];
        // Strip quotes from single argument, but preserve raw for multi-arg filters
        if (raw_arg.len >= 2 and (raw_arg[0] == '\'' or raw_arg[0] == '"')) {
            // Check if this is a single arg (no unquoted comma)
            const quote = raw_arg[0];
            const end_quote = std.mem.findPos(u8, raw_arg, 1, &.{quote});
            if (end_quote) |eq| {
                // Check if there's more after the closing quote (multi-arg)
                const after = std.mem.trim(u8, raw_arg[eq + 1 ..], " ");
                if (after.len == 0) {
                    // Single quoted arg — strip quotes, and REMEMBER that it
                    // was one.
                    raw_arg = raw_arg[1..eq];
                    quoted = true;
                }
                // else: multi-arg like 'a', 'b' — keep raw for handler to parse
            } else {
                raw_arg = raw_arg[1 .. raw_arg.len - 1];
                quoted = true;
            }
        }
        arg = try allocator.dupe(u8, raw_arg);
    }

    return .{
        .name = try allocator.dupe(u8, name),
        .arg = arg,
        .arg_quoted = quoted,
        .native_id = getNativeFilterId(name),
    };
}

// ── Native filter registry ───────────────────────────────────────────────────

/// The ceiling on any width, count or repeat a template hands to a filter or an
/// operator that then produces that much output.
///
/// A filter argument is template text and an operator's operands come from the
/// render context, so neither has a length this process chooses. `center`,
/// `indent`, `slice` and a sequence repeat turn that number into work directly:
/// `center(2147483647)` allocates two gigabytes of spaces around an
/// eleven-character string, `slice(2147483647)` builds that many Python lists.
/// The number is an allocation request written by whoever wrote the template or
/// filled the context. A million characters is already far wider than any
/// layout, and above it the honest answer is that the render is refused —
/// the alternative is a request that returns in eight seconds having taken the
/// machine's memory with it.
///
/// `wordwrap` and `truncate` take a width too and are deliberately NOT bounded
/// by it: neither allocates from the width, they only compare positions in the
/// input against it, so their output is bounded by the input they were given.
const MAX_RENDER_WIDTH: usize = 1_000_000;

/// A width the caller may act on, or `null` after raising — so a width beyond
/// the ceiling reaches the template as an error instead of as an allocation.
fn renderWidth(width: usize, comptime what: []const u8) ?usize {
    if (width > MAX_RENDER_WIDTH) {
        py.setError(
            "ValueError: " ++ what ++ " width {d} exceeds the maximum render width of {d}",
            .{ width, MAX_RENDER_WIDTH },
        );
        return null;
    }
    return width;
}

const FILTER_ESCAPE: i32 = 0;
const FILTER_SAFE: i32 = 1;
const FILTER_LOWER: i32 = 2;
const FILTER_UPPER: i32 = 3;
const FILTER_TITLE: i32 = 4;
const FILTER_CAPITALIZE: i32 = 5;
const FILTER_TRIM: i32 = 6;
const FILTER_LENGTH: i32 = 7;
const FILTER_DEFAULT: i32 = 8;
const FILTER_JOIN: i32 = 9;
const FILTER_FIRST: i32 = 10;
const FILTER_LAST: i32 = 11;
const FILTER_INT: i32 = 12;
const FILTER_FLOAT: i32 = 13;
const FILTER_STRING: i32 = 14;
const FILTER_REPLACE: i32 = 15;
const FILTER_TRUNCATE: i32 = 16;
const FILTER_WORDCOUNT: i32 = 17;
const FILTER_URLENCODE: i32 = 18;
const FILTER_STRIPTAGS: i32 = 19;
const FILTER_ABS: i32 = 20;
const FILTER_ROUND: i32 = 21;
const FILTER_SORT: i32 = 22;
const FILTER_REVERSE: i32 = 23;
const FILTER_UNIQUE: i32 = 24;
const FILTER_TOJSON: i32 = 25;
const FILTER_LIST: i32 = 26;
const FILTER_BOOL: i32 = 27;
const FILTER_BATCH: i32 = 28;
const FILTER_SUM: i32 = 29;
const FILTER_MIN: i32 = 30;
const FILTER_MAX: i32 = 31;
const FILTER_MAP: i32 = 32;
const FILTER_INDENT: i32 = 33;
const FILTER_CENTER: i32 = 34;
const FILTER_DICTSORT: i32 = 35;
const FILTER_ITEMS: i32 = 36;
const FILTER_COUNT: i32 = 37;
const FILTER_GROUPBY: i32 = 38;
const FILTER_FILESIZEFORMAT: i32 = 39;
const FILTER_WORDWRAP: i32 = 40;
const FILTER_FORMAT: i32 = 41;
const FILTER_URLIZE: i32 = 42;
const FILTER_SELECT: i32 = 43;
const FILTER_REJECT: i32 = 44;
const FILTER_ATTR: i32 = 45;
const FILTER_XMLATTR: i32 = 46;
const FILTER_SELECTATTR: i32 = 47;
const FILTER_REJECTATTR: i32 = 48;
const FILTER_PPRINT: i32 = 49;
const FILTER_SLICE: i32 = 50;
/// `forceescape`: escape the value's text even when it is already markup.
const FILTER_FORCEESCAPE: i32 = 51;
/// `random`: one item of the sequence, chosen uniformly.
const FILTER_RANDOM: i32 = 52;

fn getNativeFilterId(name: []const u8) i32 {
    const map = .{
        .{ "escape", FILTER_ESCAPE },         .{ "e", FILTER_ESCAPE },
        .{ "safe", FILTER_SAFE },             .{ "lower", FILTER_LOWER },
        .{ "upper", FILTER_UPPER },           .{ "title", FILTER_TITLE },
        .{ "capitalize", FILTER_CAPITALIZE }, .{ "trim", FILTER_TRIM },
        .{ "strip", FILTER_TRIM },            .{ "length", FILTER_LENGTH },
        .{ "default", FILTER_DEFAULT },       .{ "join", FILTER_JOIN },
        .{ "first", FILTER_FIRST },           .{ "last", FILTER_LAST },
        .{ "int", FILTER_INT },               .{ "float", FILTER_FLOAT },
        .{ "string", FILTER_STRING },         .{ "replace", FILTER_REPLACE },
        .{ "truncate", FILTER_TRUNCATE },     .{ "wordcount", FILTER_WORDCOUNT },
        .{ "urlencode", FILTER_URLENCODE },   .{ "striptags", FILTER_STRIPTAGS },
        .{ "abs", FILTER_ABS },               .{ "round", FILTER_ROUND },
        .{ "sort", FILTER_SORT },             .{ "reverse", FILTER_REVERSE },
        .{ "unique", FILTER_UNIQUE },         .{ "tojson", FILTER_TOJSON },
        .{ "list", FILTER_LIST },             .{ "bool", FILTER_BOOL },
        .{ "batch", FILTER_BATCH },           .{ "sum", FILTER_SUM },
        .{ "min", FILTER_MIN },               .{ "max", FILTER_MAX },
        .{ "map", FILTER_MAP },               .{ "indent", FILTER_INDENT },
        .{ "center", FILTER_CENTER },         .{ "dictsort", FILTER_DICTSORT },
        .{ "items", FILTER_ITEMS },           .{ "count", FILTER_COUNT },
        .{ "groupby", FILTER_GROUPBY },       .{ "filesizeformat", FILTER_FILESIZEFORMAT },
        .{ "wordwrap", FILTER_WORDWRAP },     .{ "format", FILTER_FORMAT },
        .{ "urlize", FILTER_URLIZE },         .{ "select", FILTER_SELECT },
        .{ "reject", FILTER_REJECT },         .{ "attr", FILTER_ATTR },
        .{ "pprint", FILTER_PPRINT },         .{ "slice", FILTER_SLICE },
        .{ "xmlattr", FILTER_XMLATTR },       .{ "selectattr", FILTER_SELECTATTR },
        .{ "rejectattr", FILTER_REJECTATTR }, .{ "forceescape", FILTER_FORCEESCAPE },
        .{ "random", FILTER_RANDOM },
    };
    inline for (map) |entry| {
        if (std.mem.eql(u8, name, entry[0])) return entry[1];
    }
    return -1; // Python fallback
}

// ── Node parsing (recursive descent) ─────────────────────────────────────────

const ParseError = error{
    OutOfMemory,
    BadForSyntax,
    BadSetSyntax,
    BadSyntax,
    UnexpectedToken,
    /// A block tag opened and the template ended before its closing tag.
    UnclosedBlock,
    /// Block tags nested deeper than the parser will follow. `parseNodes`
    /// recurses once per open block, on the native stack, so the nesting depth
    /// of the SOURCE decides how deep that stack goes — and the source is a
    /// string, which means its nesting is whatever the string says. Five
    /// hundred unclosed `{% for %}` tags take the process down outright in a
    /// Debug build, and are only further away in ReleaseFast because the frames
    /// are smaller there, not because anything stops them.
    TooDeeplyNested,
    /// A template the compile loads — through `{% include %}`, `{% extends %}`
    /// or `{% import %}` — would re-enter the chain through an extends or an
    /// import, nest past `MAX_COMPILE_NESTING`, or bring the compile past
    /// `SafetyLimits.max_include_expansion`, or a static include could not be
    /// loaded or does not compile. The Python error is already set and names
    /// the template and why. Distinct from the other errors because it is
    /// passed up through every enclosing include unchanged: the innermost
    /// refusal is the one that names the template at fault.
    IncludeRefused,
};

/// The deepest nesting of block tags the parser will follow.
///
/// Templates people write are nested three or four deep; a table inside a
/// conditional inside a loop inside a block inside an extends chain is five.
/// Sixty-four is an order of magnitude past anything anyone writes and far
/// short of what the stack can take, which makes a template past it a template
/// nobody meant — answered with a syntax error naming the depth rather than
/// with the process.
const MAX_PARSE_DEPTH: usize = 64;

/// Block-tag nesting currently open on this thread's parse. Thread-local
/// because the parser is: two threads compiling two templates at once do not
/// share a depth.
threadlocal var parse_depth: usize = 0;

// ── Compile-time directive storage (set during parseNodes, read in compile()) ──

const ImportDirective = struct {
    path: []const u8, // "macros.html"
    alias: []const u8, // "m" (for {% import "macros.html" as m %})
};

const FromImportDirective = struct {
    path: []const u8, // "macros.html"
    name: []const u8, // "input_field" (specific macro name)
};

const IncludeDirective = struct {
    path: []const u8, // "partial.html"
    node_index: usize, // index into the nodes array for replacement
};

// Thread-local storage for extends/import directives found during parsing.
// These are set by parseNodes and consumed by compile().
threadlocal var extends_parent_path: ?[]const u8 = null;
threadlocal var extends_dynamic_expr: ?*Expr = null; // {% extends variable %} — resolved at render time
threadlocal var import_directives: std.ArrayList(ImportDirective) = .empty;
threadlocal var from_import_directives: std.ArrayList(FromImportDirective) = .empty;
threadlocal var include_directives: std.ArrayList(IncludeDirective) = .empty;
// Thread-local loader callback — set by Python before compile
threadlocal var template_loader: ?*c.PyObject = null;

/// Why a template is being compiled: as a whole template (the one asked for,
/// or the target of an `{% include %}`), as the parent an `{% extends %}`
/// names, or as the macro source an `{% import %}` names.
///
/// Only the first kind can be the target of a recursive include: its compiled
/// nodes ARE the template, so rendering them again renders the template again.
/// A parent is merged with its child's blocks and an import contributes only
/// its macros, so neither leaves a node list that renders as itself.
const CompileKind = enum { template, extends_parent, import };

/// One template being compiled on this thread, in a chain from the innermost
/// out. Lives on the native stack of the `compile` call that pushed it.
const CompileFrame = struct {
    path: []const u8,
    kind: CompileKind,
    /// 0 for the outermost compile, one more for each nested one.
    nesting: usize,
    parent: ?*const CompileFrame,
};

/// The deepest chain of templates one compile will load through static
/// `{% include %}`, `{% extends %}` and `{% import %}` tags.
///
/// A cycle is caught by name before this matters; this stops the chain that is
/// not a cycle by spelling — `"a.html"` including `"./a.html"` including
/// `"././a.html"` — and every chain of distinct templates longer than any site
/// has. Each level is a nested compile on the native stack, so the bound is
/// what keeps that stack finite.
const MAX_COMPILE_NESTING: usize = 32;

/// The template compile in flight on this thread, innermost first; null when
/// none is. Thread-local because compiling is: two threads compiling at once
/// have two chains.
threadlocal var compile_top: ?*const CompileFrame = null;

/// Template source bytes the outermost compile in flight on this thread has
/// loaded through `{% include %}`, `{% extends %}` and `{% import %}` so far,
/// held against `SafetyLimits.max_include_expansion`.
threadlocal var compile_expanded: usize = 0;

/// The nearest template on this thread's compile chain loaded from `path`.
fn compileFrameFor(path: []const u8) ?*const CompileFrame {
    var frame = compile_top;
    while (frame) |f| : (frame = f.parent) {
        if (std.mem.eql(u8, f.path, path)) return f;
    }
    return null;
}

/// Refuse to load `path` through a `tag` that would re-enter a template the
/// chain is already compiling as an extends parent or an import.
fn refuseCompileCycle(comptime tag: []const u8, path: []const u8) ParseError {
    py.setError(
        "TemplateSyntaxError: the '" ++ tag ++ "' of \"{s}\" re-enters a template already being compiled on the way here; " ++
            "a template may include itself, but may not reach itself through an extends or an import",
        .{quotablePrefix(path, REFUSED_NAME_MAX)},
    );
    return error.IncludeRefused;
}

fn parseNodes(tokens: []const Token, start: *usize, end_tags: []const []const u8) ParseError![]CompiledNode {
    // One frame per open block tag, and the source chooses how many. Refuse
    // before the native stack runs out rather than after.
    if (parse_depth >= MAX_PARSE_DEPTH) return ParseError.TooDeeplyNested;
    parse_depth += 1;
    defer parse_depth -= 1;

    var nodes: std.ArrayList(CompiledNode) = .empty;

    while (start.* < tokens.len) {
        const tok = tokens[start.*];

        switch (tok.type) {
            .text => {
                try nodes.append(allocator, .{
                    .type = .text,
                    .text = try allocator.dupe(u8, tok.content),
                    .var_path = .{ .parts = &.{} },
                    .filters = &.{},
                    .if_branches = &.{},
                    .for_var = "",
                    .for_iter = .{ .parts = &.{} },
                    .for_iter_filters = &.{},
                    .for_body = &.{},
                    .for_empty = &.{},
                    .children = &.{},
                    .block_name = "",
                    .set_name = "",
                    .macro_params = &.{},
                    .macro_args = &.{},
                    .expr = null,
                });
                start.* += 1;
            },
            .var_expr => {
                // Check for {{ super() }} — emit super_call node directly
                const trimmed = std.mem.trim(u8, tok.content, " ");
                if (std.mem.eql(u8, trimmed, "super()")) {
                    try nodes.append(allocator, .{
                        .type = .super_call,
                        .text = "",
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = &.{},
                        .block_name = "",
                        .set_name = "",
                        .macro_params = &.{},
                        .macro_args = &.{},
                        .expr = null,
                    });
                    start.* += 1;
                    continue;
                }

                // Unified path: all expressions go through tokenizer + parser
                const parsed = try parseExpressionFull(tok.content);
                // For simple literal_var, use resolveVar path (no expr needed)
                // This avoids double-ownership of var_path
                if (parsed.expr.type == .literal_var and parsed.filters.len == 0) {
                    // Simple variable with no filters from expression parser
                    // But check if parseExpressionFull extracted filters
                }
                const is_simple_var = parsed.expr.type == .literal_var;
                try nodes.append(allocator, .{
                    .type = .variable,
                    .text = "",
                    .var_path = if (is_simple_var) parsed.expr.var_path else VarPath{ .parts = &.{} },
                    .filters = parsed.filters,
                    .if_branches = &.{},
                    .for_var = "",
                    .for_iter = .{ .parts = &.{} },
                    .for_iter_filters = &.{},
                    .for_body = &.{},
                    .for_empty = &.{},
                    .children = &.{},
                    .block_name = "",
                    .set_name = "",
                    .macro_params = &.{},
                    .macro_args = &.{},
                    .expr = if (is_simple_var) null else parsed.expr,
                });
                // If simple var, free the Expr shell but NOT the var_path (now owned by node)
                if (is_simple_var) {
                    parsed.expr.var_path = .{ .parts = &.{} }; // clear so deinit doesn't free
                    parsed.expr.deinit();
                    allocator.destroy(parsed.expr);
                }
                start.* += 1;
            },
            .tag => {
                // Check for end tags (prefix match for elif which has conditions)
                for (end_tags) |et| {
                    if (std.mem.eql(u8, tok.content, et)) return nodes.toOwnedSlice(allocator);
                    if (std.mem.startsWith(u8, tok.content, et) and
                        tok.content.len > et.len and tok.content[et.len] == ' ')
                    {
                        // Only `elif` carries something (its condition) and
                        // only `endblock` may repeat something (the block's
                        // name, checked where the block is built). Anything
                        // after `endfor`, `else`, `endif`… was ignored, so
                        // `{% else foo %}` was an `else` and the `foo` was
                        // never read. The reference refuses it.
                        if (std.mem.eql(u8, et, "elif") or std.mem.eql(u8, et, "endblock")) {
                            return nodes.toOwnedSlice(allocator);
                        }
                        py.setError(
                            "TemplateSyntaxError: the '{s}' tag takes nothing after its name (unexpected text at offset {d} of the tag)",
                            .{ et, et.len + 1 },
                        );
                        return error.BadSyntax;
                    }
                }

                if (std.mem.startsWith(u8, tok.content, "if ") or std.mem.eql(u8, tok.content, "if")) {
                    const if_node = try parseIfBlock(tokens, start);
                    try nodes.append(allocator, if_node);
                } else if (std.mem.startsWith(u8, tok.content, "for ")) {
                    const for_node = try parseForBlock(tokens, start);
                    try nodes.append(allocator, for_node);
                } else if (std.mem.startsWith(u8, tok.content, "block ")) {
                    const block_node = try parseBlockDef(tokens, start);
                    try nodes.append(allocator, block_node);
                } else if (std.mem.startsWith(u8, tok.content, "set ")) {
                    // `{% set x = expr %}` assigns an expression; `{% set x %}
                    // ... {% endset %}` captures rendered output. They are
                    // told apart by a top-level `=`, since the block form has
                    // no assignment at all.
                    if (hasTopLevelAssign(tok.content[4..])) {
                        try nodes.append(allocator, try parseSetVar(tok.content));
                        start.* += 1;
                    } else {
                        try nodes.append(allocator, try parseSetBlock(tokens, start));
                    }
                } else if (std.mem.startsWith(u8, tok.content, "macro ")) {
                    const macro_node = try parseMacroDef(tokens, start);
                    try nodes.append(allocator, macro_node);
                } else if (std.mem.startsWith(u8, tok.content, "call ") or std.mem.startsWith(u8, tok.content, "call(")) {
                    const call_node = try parseCallBlock(tokens, start);
                    try nodes.append(allocator, call_node);
                } else if (std.mem.startsWith(u8, tok.content, "with ") or std.mem.eql(u8, tok.content, "with")) {
                    const with_node = try parseWithBlock(tokens, start);
                    try nodes.append(allocator, with_node);
                } else if (std.mem.startsWith(u8, tok.content, "static ") or
                    std.mem.startsWith(u8, tok.content, "url ") or
                    std.mem.eql(u8, tok.content, "csrf_token"))
                {
                    // Django output tags: {% static 'path' %}, {% url 'name' %}, {% csrf_token %}
                    // Parse as a variable node with a filter applied
                    const tag_node = try parseDjangoOutputTag(tok.content);
                    try nodes.append(allocator, tag_node);
                    start.* += 1;
                } else if (std.mem.startsWith(u8, tok.content, "extends ")) {
                    // {% extends "base.html" %} — static: compile-time resolution
                    // {% extends layout_var %} — dynamic: render-time resolution
                    const path_raw = std.mem.trim(u8, tok.content[8..], " ");
                    if (isSingleStringLiteral(path_raw)) {
                        // Static: ONE string literal and nothing after it. The
                        // path used to be the text between the first and LAST
                        // characters whatever came between, so
                        // `{% extends "a.html" foo %}` looked for a template
                        // called `a.html" fo`.
                        extends_parent_path = try allocator.dupe(u8, path_raw[1 .. path_raw.len - 1]);
                    } else if (path_raw.len > 0) {
                        // Anything else is an expression — a name, or a string
                        // with more after it (`"layouts/" ~ kind`) — parsed
                        // whole, and resolved at render.
                        extends_dynamic_expr = try parseExpr(path_raw);
                    }
                    start.* += 1;
                } else if (std.mem.startsWith(u8, tok.content, "import ")) {
                    // {% import "macros.html" as m %} — store import for compile-time resolution.
                    // Only this form is read; anything else used to be
                    // dropped without a word, leaving `m` undefined at render.
                    const import_content = std.mem.trim(u8, tok.content[7..], " ");
                    const eq = closingQuote(import_content) orelse
                        return refuseTag("import", "takes a string template name and `as name`", tok.content, import_content);
                    const path = import_content[1..eq];
                    const rest = stripContextSuffix(std.mem.trim(u8, import_content[eq + 1 ..], " "));
                    if (!std.mem.startsWith(u8, rest, "as ")) {
                        return refuseTag("import", "takes a string template name and `as name`", tok.content, rest);
                    }
                    const alias = std.mem.trim(u8, rest[3..], " ");
                    if (!isTemplateName(alias)) return refuseTag("import", "binds one name after `as`", tok.content, alias);
                    try import_directives.append(allocator, .{
                        .path = try allocator.dupe(u8, path),
                        .alias = try allocator.dupe(u8, alias),
                    });
                    start.* += 1;
                } else if (std.mem.startsWith(u8, tok.content, "from ")) {
                    // {% from "macros.html" import input_field, form_row %}
                    const from_content = std.mem.trim(u8, tok.content[5..], " ");
                    const eq = closingQuote(from_content) orelse
                        return refuseTag("from", "takes a string template name and `import names`", tok.content, from_content);
                    const path = from_content[1..eq];
                    const rest = stripContextSuffix(std.mem.trim(u8, from_content[eq + 1 ..], " "));
                    if (!std.mem.startsWith(u8, rest, "import ")) {
                        return refuseTag("from", "takes a string template name and `import names`", tok.content, rest);
                    }
                    const names_str = std.mem.trim(u8, rest[7..], " ");
                    var name_iter = std.mem.splitScalar(u8, names_str, ',');
                    var name_index: usize = 0;
                    while (name_iter.next()) |name_raw| : (name_index += 1) {
                        const name = std.mem.trim(u8, name_raw, " ");
                        // A trailing comma is legal; any other piece is one
                        // macro name. `a as b` is not supported here and used
                        // to import a macro literally called `a as b`.
                        if (name.len == 0 and name_iter.peek() == null and name_index > 0) continue;
                        if (!isTemplateName(name)) return refuseTag("from", "imports names only (`as` is not supported)", tok.content, name_raw);
                        try from_import_directives.append(allocator, .{
                            .path = try allocator.dupe(u8, path),
                            .name = try allocator.dupe(u8, name),
                        });
                    }
                    start.* += 1;
                } else if (std.mem.startsWith(u8, tok.content, "include ")) {
                    // {% include "partial.html" %} — static, resolved at compile-time
                    // {% include partial_var %} — dynamic, resolved at render-time
                    // {% include ["a.html", "b.html"] ignore missing %} — fallback list
                    // {% include "partial.html" with x=expr, y=expr %} — variable bindings
                    var include_raw = std.mem.trim(u8, tok.content[8..], " ");

                    // Check for "ignore missing" suffix
                    const has_ignore_missing = std.mem.endsWith(u8, include_raw, "ignore missing");
                    if (has_ignore_missing)
                        include_raw = std.mem.trim(u8, include_raw[0 .. include_raw.len - 14], " ");

                    // Check for "with context" / "without context" suffix
                    // Also parse "with x=expr, y=expr" variable bindings
                    var without_context = false;
                    var include_bindings: []MacroParam = &.{};
                    if (std.mem.endsWith(u8, include_raw, "without context")) {
                        without_context = true;
                        include_raw = std.mem.trim(u8, include_raw[0 .. include_raw.len - 15], " ");
                    } else if (std.mem.endsWith(u8, include_raw, "with context")) {
                        // Explicit "with context" — same as default behavior
                        include_raw = std.mem.trim(u8, include_raw[0 .. include_raw.len - 12], " ");
                    } else {
                        // Check for "with key=expr, ..." variable bindings
                        // Find " with " after the template path (not inside quotes)
                        include_bindings = try parseIncludeBindings(&include_raw);
                    }

                    const include_content = include_raw;

                    // set_name="without" signals render to use empty context
                    const ctx_mode: []const u8 = if (without_context) "without" else "";

                    if (isSingleStringLiteral(include_content)) {
                        // Static: ONE string literal and nothing after it.
                        // Anything after the closing quote used to be dropped,
                        // so `{% include ".icons/" ~ icon ~ ".svg" %}` included
                        // the directory name `.icons/` and `{% include "x"
                        // foo %}` never read `foo`; both now take the
                        // expression path below, which parses the whole text.
                        {
                            const eq = include_content.len - 1;
                            const include_path = try allocator.dupe(u8, include_content[1..eq]);
                            const node = CompiledNode{
                                .type = .include,
                                .text = "",
                                .block_name = include_path,
                                .children = &.{},
                                .filters = &.{},
                                .if_branches = &.{},
                                .for_body = &.{},
                                .for_empty = &.{},
                                .for_var = "",
                                .for_iter = .{ .parts = &.{} },
                                .for_iter_filters = &.{},
                                .var_path = .{ .parts = &.{} },
                                .set_name = ctx_mode,
                                .macro_params = include_bindings,
                                .macro_args = &.{},
                                .expr = null,
                                .ignore_missing = has_ignore_missing,
                            };
                            try nodes.append(allocator, node);
                        }
                    } else if (include_content.len >= 2 and include_content[0] == '[') {
                        // Fallback list: {% include ["a.html", "b.html"] %}
                        // Store comma-separated paths in block_name for render-time iteration
                        const end_bracket = std.mem.find(u8, include_content, "]");
                        if (end_bracket) |eb_at| {
                            if (eb_at + 1 != include_content.len) {
                                return refuseTag("include", "takes nothing after its fallback list", tok.content, include_content[eb_at + 1 ..]);
                            }
                        }
                        if (end_bracket) |eb| {
                            const list_content = include_content[1..eb];
                            // Build comma-separated path list (strip quotes from each entry)
                            // bounded: every append goes through the Builder,
                            // which refuses at 2048 rather than writing a
                            // prefix. A shortened list is not a shorter
                            // fallback chain — it is a chain whose last entry
                            // names a template that does not exist, and the
                            // render would then fail on a path the author never
                            // wrote. A list this long is a syntax error instead.
                            var paths_buf: [2048]u8 = undefined;
                            var pb = bounds.Builder.init(&paths_buf);
                            var iter = std.mem.splitScalar(u8, list_content, ',');
                            var first = true;
                            while (iter.next()) |entry_raw| {
                                const entry = std.mem.trim(u8, entry_raw, " ");
                                // A fallback list holds template names. An
                                // entry that is not a string literal (a
                                // variable, a stray word) was skipped, so the
                                // chain silently lost a link.
                                if (entry.len == 0) continue; // a trailing comma
                                if (closingQuote(entry)) |close| {
                                    if (close + 1 != entry.len) {
                                        return refuseTag("include", "fallback list holds only string literals", tok.content, entry);
                                    }
                                } else {
                                    return refuseTag("include", "fallback list holds only string literals", tok.content, entry);
                                }
                                if (entry.len >= 2 and (entry[0] == '\'' or entry[0] == '"')) {
                                    const path_str = entry[1 .. entry.len - 1];
                                    if (!first) {
                                        pb.appendByte(',') catch return ParseError.BadSyntax;
                                    }
                                    pb.append(path_str) catch return ParseError.BadSyntax;
                                    first = false;
                                }
                            }
                            const paths_str = try allocator.dupe(u8, pb.written());
                            try nodes.append(allocator, CompiledNode{
                                .type = .dynamic_include,
                                .text = "",
                                .block_name = paths_str, // comma-separated fallback paths
                                .children = &.{},
                                .filters = &.{},
                                .if_branches = &.{},
                                .for_body = &.{},
                                .for_empty = &.{},
                                .for_var = "",
                                .for_iter = .{ .parts = &.{} },
                                .for_iter_filters = &.{},
                                .var_path = .{ .parts = &.{} },
                                .set_name = ctx_mode,
                                .macro_params = include_bindings,
                                .macro_args = &.{},
                                .expr = null,
                                // A list none of whose entries exists is
                                // refused like a single missing name, unless
                                // the tag says `ignore missing`.
                                .ignore_missing = has_ignore_missing,
                            });
                        }
                    } else if (include_content.len > 0) {
                        // Dynamic variable path — resolved at render time
                        const dyn_expr = try parseExpr(include_content);
                        try nodes.append(allocator, CompiledNode{
                            .type = .dynamic_include,
                            .text = "",
                            .block_name = "",
                            .children = &.{},
                            .filters = &.{},
                            .if_branches = &.{},
                            .for_body = &.{},
                            .for_empty = &.{},
                            .for_var = "",
                            .for_iter = .{ .parts = &.{} },
                            .for_iter_filters = &.{},
                            .var_path = .{ .parts = &.{} },
                            .set_name = ctx_mode,
                            .macro_params = include_bindings,
                            .macro_args = &.{},
                            .expr = dyn_expr,
                            .ignore_missing = has_ignore_missing,
                        });
                    }
                    start.* += 1;
                } else if (std.mem.startsWith(u8, tok.content, "autoescape ")) {
                    // {% autoescape true/false %}...{% endautoescape %}
                    const val = std.mem.trim(u8, tok.content[11..], " ");
                    // text="false" disables escaping, text="true" enables it
                    const ae_text = if (std.mem.eql(u8, val, "false") or std.mem.eql(u8, val, "off"))
                        "false"
                    else
                        "true";
                    start.* += 1;
                    const body = try parseNodes(tokens, start, &.{"endautoescape"});
                    if (start.* < tokens.len) start.* += 1; // skip endautoescape
                    try nodes.append(allocator, CompiledNode{
                        .type = .autoescape_block,
                        .text = ae_text,
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = body,
                        .block_name = "",
                        .set_name = "",
                        .macro_params = &.{},
                        .macro_args = &.{},
                        .expr = null,
                    });
                } else if (std.mem.eql(u8, tok.content, "load") or std.mem.startsWith(u8, tok.content, "load ")) {
                    // {% load %} — Django compatibility, silently skip
                    start.* += 1;
                } else if (std.mem.eql(u8, tok.content, "break")) {
                    try nodes.append(allocator, CompiledNode{
                        .type = .break_stmt,
                        .text = "",
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = &.{},
                        .block_name = "",
                        .set_name = "",
                        .macro_params = &.{},
                        .macro_args = &.{},
                        .expr = null,
                    });
                    start.* += 1;
                } else if (std.mem.eql(u8, tok.content, "continue")) {
                    try nodes.append(allocator, CompiledNode{
                        .type = .continue_stmt,
                        .text = "",
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = &.{},
                        .block_name = "",
                        .set_name = "",
                        .macro_params = &.{},
                        .macro_args = &.{},
                        .expr = null,
                    });
                    start.* += 1;
                } else if (std.mem.startsWith(u8, tok.content, "do ")) {
                    // {% do expr %} — evaluate expression at compile time, discard result at render
                    const expr_str = std.mem.trim(u8, tok.content[3..], " ");
                    const do_expr = try parseExpr(expr_str);
                    try nodes.append(allocator, CompiledNode{
                        .type = .do_stmt,
                        .text = "",
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = &.{},
                        .block_name = "",
                        .set_name = "",
                        .macro_params = &.{},
                        .macro_args = &.{},
                        .expr = do_expr,
                    });
                    start.* += 1;
                } else if (std.mem.eql(u8, tok.content, "debug")) {
                    // {% debug %} — dump context variables at render time
                    try nodes.append(allocator, CompiledNode{
                        .type = .debug_stmt,
                        .text = "",
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = &.{},
                        .block_name = "",
                        .set_name = "",
                        .macro_params = &.{},
                        .macro_args = &.{},
                        .expr = null,
                    });
                    start.* += 1;
                } else if (std.mem.eql(u8, tok.content, "trans") or std.mem.startsWith(u8, tok.content, "trans ")) {
                    // {% trans %}...{% endtrans %} — i18n translation block
                    // Optional: {% trans name=expr %} for variable bindings
                    var trans_bindings_str: []const u8 = "";
                    if (tok.content.len > 5) {
                        trans_bindings_str = std.mem.trim(u8, tok.content[5..], " ");
                    }
                    start.* += 1;
                    const body = try parseNodes(tokens, start, &.{"endtrans"});
                    if (start.* < tokens.len) start.* += 1; // skip endtrans

                    // Parse optional variable bindings (name=expr, ...)
                    var trans_params: []MacroParam = &.{};
                    if (trans_bindings_str.len > 0) {
                        trans_params = try parseTransBindings(tok.content, trans_bindings_str);
                    }

                    try nodes.append(allocator, CompiledNode{
                        .type = .trans_block,
                        .text = "",
                        .var_path = .{ .parts = &.{} },
                        .filters = &.{},
                        .if_branches = &.{},
                        .for_var = "",
                        .for_iter = .{ .parts = &.{} },
                        .for_iter_filters = &.{},
                        .for_body = &.{},
                        .for_empty = &.{},
                        .children = body,
                        .block_name = "",
                        .set_name = "",
                        .macro_params = trans_params,
                        .macro_args = &.{},
                        .expr = null,
                    });
                } else if (isTagNamed(tok.content, "filter")) {
                    try nodes.append(allocator, try parseFilterBlock(tokens, start));
                } else {
                    // A tag nothing above reads. It used to be skipped, so
                    // `{% filter upper %}x{% endfilter %}` rendered `x` — the
                    // body with the filter silently not applied — and a typo
                    // (`{% endfro %}`), a stray end tag, or a tag another
                    // engine defines rendered as if it were not there. The
                    // reference refuses every one of them by name.
                    return refuseUnknownTag(tok, end_tags);
                }
            },
            .comment => {
                start.* += 1;
            },
        }
    }

    // Ran out of template while still inside a block. `end_tags` is what this
    // call was told to stop at, so a non-empty one here means the tag that
    // opened the block was never closed — `{% if x %}` with no `{% endif %}`.
    //
    // That rendered as everything up to the end of the file and then silence,
    // which is indistinguishable from a condition being false: the prompt
    // simply stopped, and nothing said the template was broken. The reference
    // refuses to compile it, and so does this now.
    if (end_tags.len > 0) {
        py.setError(
            "TemplateSyntaxError: unexpected end of template, expected one of '{s}'",
            .{end_tags[0]},
        );
        return error.UnclosedBlock;
    }

    return nodes.toOwnedSlice(allocator);
}

fn parseIfBlock(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    var branches: std.ArrayList(IfBranch) = .empty;

    // Parse initial {% if condition %}
    const if_tag_pos = pos.*;
    const first_cond = tokens[pos.*].content[3..]; // skip "if "
    pos.* += 1;

    const parsed = try parseCondition(std.mem.trim(u8, first_cond, " "));
    const if_body = try parseNodes(tokens, pos, &.{ "elif", "else", "endif" });

    try branches.append(allocator, .{
        .condition_expr = parsed.expr,
        .body = if_body,
        .label = try allocator.dupe(u8, std.mem.trim(u8, tokens[if_tag_pos].content, " ")),
        .quick = branchTestFor(parsed.expr),
    });

    // Parse elif/else branches
    while (pos.* < tokens.len) {
        const tok = tokens[pos.*];
        if (tok.type != .tag) break;

        if (std.mem.startsWith(u8, tok.content, "elif ")) {
            const elif_parsed = try parseCondition(std.mem.trim(u8, tok.content[5..], " "));
            pos.* += 1;
            const elif_body = try parseNodes(tokens, pos, &.{ "elif", "else", "endif" });
            try branches.append(allocator, .{
                .condition_expr = elif_parsed.expr,
                .body = elif_body,
                .label = try allocator.dupe(u8, std.mem.trim(u8, tok.content, " ")),
                .quick = branchTestFor(elif_parsed.expr),
            });
        } else if (std.mem.eql(u8, tok.content, "else")) {
            pos.* += 1;
            const else_body = try parseNodes(tokens, pos, &.{"endif"});
            try branches.append(allocator, .{
                .condition_expr = null,
                .body = else_body,
                .label = "else",
            });
        } else if (std.mem.eql(u8, tok.content, "endif")) {
            pos.* += 1;
            break;
        } else break;
    }

    return .{
        .type = .if_block,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = try branches.toOwnedSlice(allocator),
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = &.{},
        .block_name = "",
        .set_name = "",
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = null,
    };
}

// ── Expression system ────────────────────────────────────────────────────────
// Proper tokenizer + recursive descent parser with operator precedence.
// Handles all spacing variations (a+b, a + b, a  +  b), multi-char operators
// (**,//,==,!=,<=,>=), string literals, and parenthesized grouping.

/// Test types for `is` expressions — resolved at parse time, dispatched via switch at eval time.
const TestType = enum(i64) {
    unknown = 0,
    defined = 1,
    undefined = 2,
    none = 3,
    true_ = 4,
    false_ = 5,
    string = 6,
    number = 7,
    integer = 8,
    float_ = 9,
    boolean = 10,
    callable = 11,
    iterable = 12,
    mapping = 13,
    sequence = 14,
    odd = 15,
    even = 16,
    upper = 17,
    lower = 18,
    divisibleby = 19,
    sameas = 20,
    eq = 21,
    ne = 22,
    gt = 23,
    ge = 24,
    lt = 25,
    le = 26,
    /// `x is in seq` — takes a CONTAINER as its argument, which a template
    /// names rather than spells out: `keys | reject("in", handled_keys)`.
    in_ = 27,

    fn fromName(name: []const u8) TestType {
        // Use first byte + length for fast pre-screening before full comparison
        if (name.len == 0) return .unknown;
        return switch (name[0]) {
            'b' => if (std.mem.eql(u8, name, "boolean")) .boolean else .unknown,
            'c' => if (std.mem.eql(u8, name, "callable")) .callable else .unknown,
            'd' => if (std.mem.eql(u8, name, "defined")) .defined else if (std.mem.eql(u8, name, "divisibleby")) .divisibleby else .unknown,
            'e' => if (std.mem.eql(u8, name, "even")) .even else if (std.mem.eql(u8, name, "eq")) .eq else if (std.mem.eql(u8, name, "equalto")) .eq else .unknown,
            'f' => if (std.mem.eql(u8, name, "false")) .false_ else if (std.mem.eql(u8, name, "float")) .float_ else .unknown,
            'g' => if (std.mem.eql(u8, name, "gt")) .gt else if (std.mem.eql(u8, name, "ge")) .ge else if (std.mem.eql(u8, name, "greaterthan")) .gt else .unknown,
            'i' => if (std.mem.eql(u8, name, "integer")) .integer else if (std.mem.eql(u8, name, "iterable")) .iterable else if (std.mem.eql(u8, name, "in")) .in_ else .unknown,
            'l' => if (std.mem.eql(u8, name, "lower")) .lower else if (std.mem.eql(u8, name, "lt")) .lt else if (std.mem.eql(u8, name, "le")) .le else if (std.mem.eql(u8, name, "lessthan")) .lt else .unknown,
            'm' => if (std.mem.eql(u8, name, "mapping")) .mapping else .unknown,
            'n' => if (std.mem.eql(u8, name, "none")) .none else if (std.mem.eql(u8, name, "number")) .number else if (std.mem.eql(u8, name, "ne")) .ne else .unknown,
            'o' => if (std.mem.eql(u8, name, "odd")) .odd else .unknown,
            's' => if (std.mem.eql(u8, name, "string")) .string else if (std.mem.eql(u8, name, "sequence")) .sequence else if (std.mem.eql(u8, name, "sameas")) .sameas else .unknown,
            't' => if (std.mem.eql(u8, name, "true")) .true_ else .unknown,
            'u' => if (std.mem.eql(u8, name, "undefined")) .undefined else if (std.mem.eql(u8, name, "upper")) .upper else .unknown,
            else => .unknown,
        };
    }
};

const ExprType = enum {
    literal_var, // variable path lookup
    literal_str, // string constant
    literal_int, // integer constant
    literal_float, // float constant
    literal_none, // the `none` / `None` keyword — a real Python None, NOT ""
    binary_and, // left and right
    binary_or, // left or right
    unary_not, // not operand
    unary_neg, // -operand (unary minus)
    comparison, // left op right
    test_expr, // value is test_name
    in_expr, // value in container
    ternary, // true_val if condition else false_val
    math_add, // left + right
    math_sub, // left - right
    math_mul, // left * right
    math_div, // left / right
    math_floordiv, // left // right
    math_mod, // left % right
    math_pow, // left ** right
    string_concat, // left ~ right
    filter_expr, // left|filter(right) — left=input, str_val=name, right=arg
    func_call, // left(args) — left=callee, call_args=[*Expr]
    getattr_expr, // left.attr — left=object, str_val=attr name
    subscript_expr, // left[right] — left=object, right=index
    literal_list, // [a, b, c] — call_args = elements
    literal_dict, // {k: v, ...} — call_args = [k1, v1, k2, v2, ...]
    literal_tuple, // (a, b, c) — call_args = elements
    // `true` / `false`. A real Python bool, NOT the integers 1 and 0: Jinja
    // renders `{{ true }}` as "True", and `x | default(true)` supplies True.
    // Compiling them to `literal_int` made both render as digits. APPENDED, so
    // no existing variant's ordinal moves and a cache written by an older
    // build still deserializes into the same types.
    literal_bool,
    // An integer written wider than the native type holds. Python integers
    // have no width, so the literal keeps its DIGITS in `str_val` and the
    // value is built from them; `int_val` means nothing here. Clamping such a
    // literal to zero was the alternative, and it was a wrong ANSWER rather
    // than a refusal. APPENDED for the same reason `literal_bool` was.
    literal_bigint,
    // The value a `{% filter %}` block's current step filters: the rendered
    // body for the first step, the previous step's result for every later
    // one. Read from `RenderState.block_input`, which only the filter block
    // sets. APPENDED for the same reason as the two above.
    block_input,
    // A filter's keyword argument, `name=value`: `str_val` is the name and
    // `left` the value's expression. It used to be a `literal_str` spelling
    // `name=<value as text>`, which made it indistinguishable from a string
    // literal containing `=` and lost a value with no text form to `''`.
    // Only a filter call's argument list holds one. APPENDED, as above.
    filter_kwarg,
    // `left[start:stop:step]` — `left` the sliced expression, `call_args`
    // exactly the three bounds `[start, stop, step]`, an omitted bound a
    // `literal_none` (Python reads `x[None:3]` as `x[:3]`, and so does Jinja).
    // A slice used to be TEXT appended to a variable path's last part and
    // re-parsed on every render, which left a literal, a call or a grouped
    // expression nowhere to carry one. APPENDED, as above.
    slice_expr,
};

const Expr = struct {
    type: ExprType,
    // Fields depend on type:
    var_path: VarPath, // literal_var
    str_val: []const u8, // literal_str, literal_bigint (its digits), test name
    int_val: i64, // literal_int
    float_val: f64, // literal_float
    cmp_op: CompareOp, // comparison
    negate: bool, // unary_not, test_expr (is not)
    left: ?*Expr, // binary ops, comparison, in, math ops
    right: ?*Expr, // binary ops, comparison, in, math ops, ternary (condition)
    ternary_false: ?*Expr, // ternary false branch
    call_args: ?[]*Expr, // func_call: argument expressions; slice_expr: [start, stop, step]

    /// The Python object for a CONSTANT leaf — a string, number, bool or none
    /// written literally in the template — built once when the template is
    /// compiled.
    ///
    /// This is the difference between the two engines on a literal-heavy
    /// template. Jinja evaluates a constant when it COMPILES, and its render
    /// only assembles the result; this engine walked the expression tree on
    /// every render, and every leaf went through the per-thread name cache to
    /// hash and compare its own text — text that was fixed when the template
    /// was parsed. A translation template opening with a 77-entry table of
    /// language pairs did about 460 of those lookups per render, and was the
    /// first corpus template to render slower than the reference.
    ///
    /// Only IMMUTABLE leaves. Sharing one is safe because nothing can change
    /// it; a container is rebuilt per render instead, because a template may
    /// write into one and neither engine lets that survive into the next
    /// render.
    ///
    /// Null outside a compile: an expression parsed during a render belongs to
    /// that render, and pinning objects onto it would be a leak rather than a
    /// cache.
    const_obj: ?*c.PyObject = null,

    /// Release an expression tree.
    ///
    /// NOT used for expressions belonging to a compiled template — those live
    /// in the compile arena and go away with it. This exists for expressions
    /// built and discarded at RENDER time (dynamic includes, argument parsing),
    /// where the arena is not active and the memory is really owned.
    fn deinit(self: *Expr) void {
        freeVarPath(&self.var_path);
        if (self.str_val.len > 0 and self.type != .literal_var) allocator.free(self.str_val);
        if (self.left) |l| {
            l.deinit();
            allocator.destroy(l);
        }
        if (self.right) |r| {
            r.deinit();
            allocator.destroy(r);
        }
        if (self.ternary_false) |tf| {
            tf.deinit();
            allocator.destroy(tf);
        }
        if (self.call_args) |args| {
            for (args) |a| {
                a.deinit();
                allocator.destroy(a);
            }
            allocator.free(args);
        }
    }
};

fn makeExpr() Expr {
    return .{
        .type = .literal_var,
        .var_path = .{ .parts = &.{} },
        .str_val = "",
        .int_val = 0,
        .float_val = 0.0,
        .cmp_op = .none,
        .negate = false,
        .left = null,
        .right = null,
        .ternary_false = null,
        .call_args = null,
    };
}

/// The Python integer a run of decimal digits names, or null.
///
/// `PyLong_FromString` takes a C string, so the digits are copied once with a
/// terminator — on the stack at the widths a person writes by hand, on the
/// heap past that. Python is the one that decides whether a digit run is an
/// integer at all: it refuses one longer than `sys.get_int_max_str_digits()`
/// (4300 by default), and the caller turns that refusal into a template that
/// does not compile rather than a literal that renders as nothing.
fn bigIntFromDigits(digits: []const u8) ?*c.PyObject {
    // bounded: the stack path is taken only when the digits and their terminator fit inside
    // this buffer (the test is on the next line); anything longer is copied into an allocation
    // sized from the digits themselves.
    var buf: [128]u8 = undefined;
    if (digits.len < buf.len) {
        @memcpy(buf[0..digits.len], digits);
        buf[digits.len] = 0;
        return c.PyLong_FromString(&buf, null, 10);
    }
    const heap = allocator.alloc(u8, digits.len + 1) catch return null;
    defer allocator.free(heap);
    @memcpy(heap[0..digits.len], digits);
    heap[digits.len] = 0;
    return c.PyLong_FromString(heap.ptr, null, 10);
}

/// Build the Python object for a constant leaf, once, at compile time.
///
/// Called from ONE place — `finishExpr`, which every parse and every bytecode
/// read passes through — so a new site that creates a literal cannot forget
/// it and quietly fall back to per-render evaluation.
///
/// The object is pinned with deferred reference counting where the interpreter
/// allows it. A compiled template is shared by every thread, and a shared
/// reference count on the render path is the one cost this engine cannot
/// afford: eleven attribute reads off one shared object measured 16x SLOWER in
/// aggregate on eight threads than on one. Pinning is what makes sharing a
/// constant faster than rebuilding it rather than far slower.
fn foldConstant(expr: *Expr) void {
    // Outside a compile the expression is per-render and owns nothing that
    // should outlive it.
    if (active_arena == null) return;
    const folded: ?*c.PyObject = switch (expr.type) {
        // INTERNED, not merely created. A folded constant is one shared
        // PyObject that every render on every thread increfs and decrefs, and
        // deferred refcounting does not cover explicit C-API Py_IncRef — a
        // profile of eight render threads put 81.7% of all Py_IncRef samples
        // in evalExpr returning these very constants, with the matching
        // decrefs surfacing as _Py_DecRefShared under renderNodes. Interned
        // strings are IMMORTAL on this interpreter: both operations no-op, so
        // the contended cache line disappears. CPython owns the interned
        // table, and a recompile re-interns to the SAME object, so repeated
        // compile/free cycles do not grow anything. Template constants are
        // overwhelmingly strings (roles, separators, control tokens), which
        // is why the string case is the one that matters. Interning takes a
        // lock — the compile pays it once; renders never do.
        //
        // Built length-based and interned in place: `str_val` is a plain
        // slice with no sentinel, so an InternFromString on its pointer would
        // read past the end.
        .literal_str => blk: {
            var s: [*c]c.PyObject = py.newString(expr.str_val) orelse break :blk null;
            c.PyUnicode_InternInPlace(&s);
            break :blk s;
        },
        .literal_int => py.newInt(expr.int_val),
        // Its digits were read once when it parsed, which is how the parser
        // knew it was one of these; this is the object the render path takes.
        .literal_bigint => bigIntFromDigits(expr.str_val),
        .literal_float => c.PyFloat_FromDouble(expr.float_val),
        .literal_bool => if (expr.int_val != 0) py.pyTrue() else py.pyFalse(),
        .literal_none => py.pyNone(),
        else => null,
    };
    const obj = folded orelse {
        c.PyErr_Clear();
        return;
    };
    _ = c.PyUnstable_Object_EnableDeferredRefcount(obj);
    expr.const_obj = obj;
}

/// Fold every constant in a finished expression tree.
fn foldConstantsIn(expr: *Expr) void {
    foldConstant(expr);
    if (expr.left) |l| foldConstantsIn(l);
    if (expr.right) |r| foldConstantsIn(r);
    if (expr.ternary_false) |tf| foldConstantsIn(tf);
    if (expr.call_args) |args| {
        for (args) |arg| foldConstantsIn(arg);
    }
}

/// The variable path of a parsed expression, for the callers that want only
/// that.
///
/// `{% for i in items %}` and `{% set q = n %}` keep the VarPath of a
/// `literal_var` expression and store `.expr = null`. Before the arena, that
/// orphaned the `*Expr` the parser allocated — a 96-byte leak per loop and per
/// assignment, invisible because the rendered output was identical either way.
/// The arena makes the question moot; this stays a named function so the two
/// call sites keep reading as "take the path" rather than as an unexplained
/// field access.
fn takeVarPath(expr: *Expr) VarPath {
    // The expression shell is not released: everything a compile allocates
    // belongs to the arena and goes away with the template. See the arena
    // notes above `active_arena`.
    return expr.var_path;
}

// ── Expression parser (token-based recursive descent) ────────────────────────
// All functions take *ExprParser (token stream), not raw strings.
// Left-associative operators use while loops. Right-associative use recursion.
//
// Precedence (lowest to highest):
//   ternary:    val if cond else val
//   or:         a or b
//   and:        a and b
//   not:        not a
//   comparison: ==, !=, <, >, <=, >=, is, is not, in, not in
//   add/sub:    a + b, a - b
//   concat:     a ~ b
//   mul/div:    a * b, a / b, a // b, a % b
//   power:      a ** b
//   unary:      -a, +a
//   postfix:    a.b, a[i], a(args), a|filter
//   primary:    name, int, float, string, True/False/None, (group)

// Legacy entry point for parseCondition (takes string, tokenizes internally)
fn parseExpr(s: []const u8) ParseError!*Expr {
    var tokens = try tokenizeExpr(s);
    defer tokens.deinit(allocator);
    var p = ExprParser{ .tokens = tokens.items, .pos = 0, .end_offset = s.len };
    const expr = try exprParseTopLevel(&p);
    try p.expectEnd();
    return expr;
}

/// A whole expression as a statement reads one: a conditional, or several
/// separated by commas, which is a tuple without its parentheses.
///
/// The reference reads `{{ 1, 2 }}`, `{% set x = 1, 2 %}` and
/// `{% for x in 1, 2 %}` as tuples. Stopping at the comma — what the descent
/// does when it is asked for one conditional — rendered `1` and bound `x` to
/// `1`, silently; with the end-of-expression check after it that would have
/// become a refusal of a spelling the reference accepts. A trailing comma
/// makes a one-element tuple, as in Python.
fn exprParseTopLevel(p: *ExprParser) ParseError!*Expr {
    const first = try exprParseTernary(p);
    if (!p.check(.comma)) return first;
    var items: std.ArrayList(*Expr) = .empty;
    try items.append(allocator, first);
    while (p.match(.comma)) {
        if (p.pos >= p.tokens.len) break; // trailing comma
        try items.append(allocator, try exprParseTernary(p));
    }
    const expr = try allocator.create(Expr);
    expr.* = makeExpr();
    expr.type = .literal_tuple;
    expr.call_args = try items.toOwnedSlice(allocator);
    return expr;
}

// ── Token-based recursive descent functions ─────────────────────────────────

fn exprParseTernary(p: *ExprParser) ParseError!*Expr {
    // The single entry to the descent: every path back to the top — a
    // parenthesised sub-expression, a unary operator, a filter argument, a
    // subscript — comes through here, so counting here counts them all.
    try p.enter();
    defer p.leave();
    const left = try exprParseOr(p);
    if (p.check(.kw_if)) {
        _ = p.advance();
        const cond = try exprParseOr(p);

        // `else` is OPTIONAL in Jinja: `{{ ',' if not loop.last }}` yields
        // undefined — which renders as "" — when the condition is false.
        // Requiring it made that a hard compile error, and it is the standard
        // way chat templates place separators between tool-call entries.
        const false_val = if (p.check(.kw_else)) blk: {
            _ = p.advance();
            // A full conditional, not just an `or` expression: the else branch
            // may be another conditional, and in Python and Jinja alike the
            // form is RIGHT-associative — `a if c1 else b if c2 else c` means
            // `a if c1 else (b if c2 else c)`. Parsing only an `or` here
            // consumed `b` and silently discarded `if c2 else c`, so a chained
            // fallback always returned its FIRST alternative. Templates write
            // these to pick a default three ways:
            //   `x|tojson if x is string else x|string if x is defined else 'None'`
            break :blk try exprParseTernary(p);
        } else blk: {
            const empty = try allocator.create(Expr);
            empty.* = makeExpr();
            empty.type = .literal_str;
            empty.str_val = try allocator.dupe(u8, "");
            break :blk empty;
        };

        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .ternary;
        expr.left = left; // true value
        expr.right = cond; // condition
        expr.ternary_false = false_val;
        return expr;
    }
    return left;
}

fn exprParseOr(p: *ExprParser) ParseError!*Expr {
    var left = try exprParseAnd(p);
    while (p.check(.kw_or)) {
        _ = p.advance();
        const right = try exprParseAnd(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .binary_or;
        expr.left = left;
        expr.right = right;
        left = expr;
    }
    return left;
}

fn exprParseAnd(p: *ExprParser) ParseError!*Expr {
    var left = try exprParseNot(p);
    while (p.check(.kw_and)) {
        _ = p.advance();
        const right = try exprParseNot(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .binary_and;
        expr.left = left;
        expr.right = right;
        left = expr;
    }
    return left;
}

fn exprParseNot(p: *ExprParser) ParseError!*Expr {
    if (p.check(.kw_not)) {
        _ = p.advance();
        const inner = try exprParseCompare(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .unary_not;
        expr.left = inner;
        expr.negate = true;
        return expr;
    }
    return exprParseCompare(p);
}

fn exprParseCompare(p: *ExprParser) ParseError!*Expr {
    const left = try exprParseAddSub(p);

    // Comparison operators
    // bounded: the six comparison token kinds, written out in full at compile time.
    const cmp_ops = [_]ExprTokenType{ .eq, .ne, .lt, .gt, .le, .ge };
    if (p.checkAny(&cmp_ops)) {
        const op = p.advance();
        const right = try exprParseAddSub(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .comparison;
        expr.cmp_op = switch (op.type) {
            .eq => .eq,
            .ne => .ne,
            .lt => .lt,
            .gt => .gt,
            .le => .le,
            .ge => .ge,
            else => .none,
        };
        expr.left = left;
        expr.right = right;
        return expr;
    }

    // "not in" / "in"
    if (p.check(.kw_not) and p.pos + 1 < p.tokens.len and p.tokens[p.pos + 1].type == .kw_in) {
        _ = p.advance(); // not
        _ = p.advance(); // in
        const right = try exprParseAddSub(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .in_expr;
        expr.left = left;
        expr.right = right;
        expr.negate = true;
        return expr;
    }
    if (p.check(.kw_in)) {
        _ = p.advance();
        const right = try exprParseAddSub(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .in_expr;
        expr.left = left;
        expr.right = right;
        expr.negate = false;
        return expr;
    }

    return left;
}

/// Parse one filter argument, accepting Jinja's `name=value` keyword form.
///
/// `tojson(ensure_ascii=False)` used to be a hard compile error: the name
/// parsed as a variable, the `=` matched no operator, and the closing-paren
/// check failed. GLM-5.3 and Hy4 both use it, so those templates could not
/// compile at all.
///
/// A keyword argument is a `filter_kwarg` node holding the name and the
/// value's EXPRESSION. It used to be a `literal_str` spelling `name=<value as
/// text>`: a value with no text form — `indent=n + 1`, `k=m()` — was written as
/// `''` and the filter received an empty string for it, and a string literal
/// that happened to contain `=` (`replace('x == y', ...)`) was then read back
/// as a keyword argument. The value is written as text, where a native filter
/// needs text, when the call is made — see `FilterArgText`.
fn exprParseFilterArg(p: *ExprParser) ParseError!*Expr {
    // `NAME =` (not `==`, a separate token) starts a keyword argument.
    if (p.pos + 1 < p.tokens.len and
        p.tokens[p.pos].type == .name and
        p.tokens[p.pos + 1].type == .assign)
    {
        const name_tok = p.advance();
        _ = p.advance(); // '='
        const value_expr = try exprParseTernary(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .filter_kwarg;
        expr.str_val = try allocator.dupe(u8, name_tok.value);
        expr.left = value_expr;
        return expr;
    }
    return exprParseTernary(p);
}

/// Parse the next argument of a call or filter and add it to `args`, refusing
/// the two argument lists the reference refuses at parse time.
///
/// A keyword given twice — `f(a=1, a=2)` — reached the call as a dict whose
/// second write replaced the first, so the call ran with a value the template
/// never meant for it and no word about the other. A positional argument after
/// a keyword — `f(a=1, 2)` — was counted into the positional tuple ahead of
/// nothing, so `2` became the FIRST positional argument: an argument moved to
/// a different parameter than the one it was written for.
fn appendCallArg(p: *ExprParser, args: *std.ArrayList(*Expr)) ParseError!void {
    const at = p.currentOffset();
    const arg = try exprParseFilterArg(p);
    const refusal: ?[]const u8 = blk: {
        if (arg.type == .filter_kwarg) {
            for (args.items) |prev| {
                if (prev.type == .filter_kwarg and std.mem.eql(u8, prev.str_val, arg.str_val)) {
                    break :blk "repeated";
                }
            }
            break :blk null;
        }
        for (args.items) |prev| {
            if (prev.type == .filter_kwarg) break :blk "positional";
        }
        break :blk null;
    };
    if (refusal) |kind| {
        if (kind[0] == 'r') {
            py.setError(
                "TemplateSyntaxError: keyword argument '{s}' repeated at offset {d} of the expression",
                .{ quotablePrefix(arg.str_val, REFUSED_NAME_MAX), at },
            );
        } else {
            py.setError(
                "TemplateSyntaxError: positional argument follows keyword argument at offset {d} of the expression",
                .{at},
            );
        }
        arg.deinit();
        allocator.destroy(arg);
        return error.UnexpectedToken;
    }
    try args.append(allocator, arg);
}

/// The filters applied to an already-parsed operand: `value|filter(arg)`.
///
/// A filter binds TIGHTER than every binary operator, which is where the
/// reference applies it — in `parse_unary`, after the postfix subscripts and
/// calls and before any operator sees the result. So:
///
///   `messages|length - 1`   is  `(messages|length) - 1`
///   `'\n\n' ~ text | trim`  is  `'\n\n' ~ (text | trim)`
///   `-5 | abs`              is  `(-5) | abs`
///
/// The last two are why this is a suffix applied by `exprParseUnary` rather
/// than a precedence level of its own. As a level between `+` and `~` it read
/// the concat as its operand, so a template building an instruction block with
/// `'\n\n' ~ text | trim` had the separator it had just written trimmed
/// straight back off and the section ran into the one before it.
fn exprParseFilterSuffix(p: *ExprParser, input: *Expr) ParseError!*Expr {
    var left = input;

    while (true) {
        // A TEST binds exactly where a filter does — the reference reads both
        // in one loop — so `1 + 1 is odd` is `1 + (1 is odd)`, which is 2, and
        // not `(1 + 1) is odd`, which is False. Parsing `is` down at the
        // comparison level made every arithmetic operand to its left part of
        // the test instead.
        if (p.check(.kw_is)) {
            left = try exprParseTest(p, left);
            continue;
        }
        if (!p.check(.pipe)) break;
        _ = p.advance();
        // A filter is named by a name. Taking whatever came next made
        // `{{ x | }}` a filter called "" and `{{ x | 1 }}` one called "1".
        if (!isNameLike(p.current().type)) return p.refuseHere("a filter name");
        const filter_name_tok = p.advance();
        var filter_arg: ?*Expr = null;
        var filter_call_args: ?[]*Expr = null;
        if (p.pos < p.tokens.len and p.tokens[p.pos].type == .lparen) {
            _ = p.advance();
            if (!p.check(.rparen)) {
                var args: std.ArrayList(*Expr) = .empty;
                try appendCallArg(p, &args);
                while (p.match(.comma)) {
                    if (p.check(.rparen)) break;
                    try appendCallArg(p, &args);
                }
                if (args.items.len == 1) {
                    filter_arg = args.items[0];
                    args.deinit(allocator);
                } else {
                    // DOUBLE-FREE GUARD: `args.items[0]` must not also be
                    // stored in `right`. `Expr.deinit` frees `right` AND every
                    // entry of `call_args`, so sharing the first argument
                    // between them freed it twice and corrupted the heap —
                    // surfacing later as a wild pointer in freeVarPath.
                    //
                    // It stayed hidden because TemplateEngine holds compiled
                    // templates in an LRU and effectively never frees them;
                    // only code that drops a compiled template (the per-stage
                    // benchmark, a pre-compiler) reaches the destructor.
                    //
                    // Nothing reads `right` for a multi-argument filter: both
                    // the evaluator and the filter-chain extractor branch on
                    // `call_args` first.
                    filter_arg = null;
                    filter_call_args = try args.toOwnedSlice(allocator);
                }
            }
            _ = try p.expect(.rparen);
        }
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .filter_expr;
        expr.left = left;
        expr.str_val = try allocator.dupe(u8, filter_name_tok.value);
        expr.right = filter_arg;
        expr.call_args = filter_call_args;
        left = expr;
    }
    return left;
}

/// A token the reference lexes as a NAME: a plain name, or one of the words
/// this lexer gives its own kind. Filter, test and attribute names are names.
fn isNameLike(t: ExprTokenType) bool {
    return switch (t) {
        .name, .kw_and, .kw_or, .kw_not, .kw_in, .kw_is, .kw_if, .kw_else, .kw_true, .kw_false, .kw_none => true,
        else => false,
    };
}

/// Whether a token can start the unparenthesised argument of a test —
/// the reference's set: a name that is not `else`/`or`/`and`, a literal, or an
/// opening bracket. `(` is handled before this.
fn startsBareTestArgument(t: ExprTokenType) bool {
    return switch (t) {
        .name, .string_lit, .integer_lit, .float_lit, .lbracket, .lbrace, .kw_true, .kw_false, .kw_none => true,
        else => false,
    };
}

/// `x is odd`, `x is not none`, `x is divisibleby(3)` — applied to an operand
/// already parsed, at the same precedence as a filter.
fn exprParseTest(p: *ExprParser, left: *Expr) ParseError!*Expr {
    _ = p.advance(); // `is`
    var negate = false;
    if (p.check(.kw_not)) {
        _ = p.advance();
        negate = true;
    }
    // A test is named by a name (`none`, `true` and `false` are names in the
    // reference). `{{ x is }}` used to take the end of the expression as the
    // test's name.
    if (!isNameLike(p.current().type)) return p.refuseHere("a test name");
    const test_tok = p.advance(); // test name
    const test_type = TestType.fromName(test_tok.value);
    const expr = try allocator.create(Expr);
    expr.* = makeExpr();
    expr.type = .test_expr;
    expr.left = left;
    expr.int_val = @backingInt(test_type); // tokenized test type — O(1) dispatch
    expr.str_val = if (test_type == .unknown) try allocator.dupe(u8, test_tok.value) else "";
    expr.negate = negate;
    // An optional argument: `divisibleby(3)`, `sameas(other)`. The closing
    // parenthesis is required — `divisibleby(3` was accepted — and so is its
    // being the ONLY argument: `divisibleby(3, 4)` dropped the 4.
    if (p.pos < p.tokens.len and p.tokens[p.pos].type == .lparen) {
        _ = p.advance(); // (
        expr.right = try exprParseOr(p);
        _ = try p.expect(.rparen);
    } else if (startsBareTestArgument(p.current().type)) {
        // The reference also takes ONE argument without parentheses:
        // `x is divisibleby 3`, `x is sameas false`. It was left over, so the
        // test ran with no argument and `3 is divisibleby 3` was False.
        expr.right = try exprParsePostfix(p);
    }
    return expr;
}

/// Addition and subtraction. Its operands reach the filter level below, so a
/// filtered term is an arithmetic term: `messages|length - 1`.
fn exprParseAddSub(p: *ExprParser) ParseError!*Expr {
    var left = try exprParseConcat(p);
    while (p.check(.plus) or p.check(.minus)) {
        const op = p.advance();
        const right = try exprParseConcat(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = if (op.type == .plus) .math_add else .math_sub;
        expr.left = left;
        expr.right = right;
        left = expr;
    }
    return left;
}

fn exprParseConcat(p: *ExprParser) ParseError!*Expr {
    var left = try exprParseMulDiv(p);
    while (p.check(.tilde)) {
        _ = p.advance();
        const right = try exprParseMulDiv(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .string_concat;
        expr.left = left;
        expr.right = right;
        left = expr;
    }
    return left;
}

fn exprParseMulDiv(p: *ExprParser) ParseError!*Expr {
    var left = try exprParsePow(p);
    // bounded: the four multiplicative token kinds, written out in full at compile time.
    const mul_ops = [_]ExprTokenType{ .star, .slash, .double_slash, .percent };
    while (p.checkAny(&mul_ops)) {
        const op = p.advance();
        const right = try exprParsePow(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = switch (op.type) {
            .star => .math_mul,
            .slash => .math_div,
            .double_slash => .math_floordiv,
            .percent => .math_mod,
            else => .math_mul,
        };
        expr.left = left;
        expr.right = right;
        left = expr;
    }
    return left;
}

fn exprParsePow(p: *ExprParser) ParseError!*Expr {
    const left = try exprParseUnary(p);
    if (p.check(.double_star)) {
        _ = p.advance();
        const right = try exprParsePow(p); // right-associative
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .math_pow;
        expr.left = left;
        expr.right = right;
        return expr;
    }
    return left;
}

fn exprParseUnary(p: *ExprParser) ParseError!*Expr {
    // Filters bind here: tighter than every binary operator, looser than the
    // subscripts and calls `exprParsePostfix` reads, and OUTSIDE a unary
    // minus.
    return exprParseFilterSuffix(p, try exprParseUnaryOperand(p));
}

/// A unary expression without its filters.
///
/// The reference parses the operand of a unary minus with filters disabled and
/// applies them to the NEGATED value, so `-5 | abs` is `(-5) | abs` = 5 and not
/// `-(5 | abs)` = -5.
fn exprParseUnaryOperand(p: *ExprParser) ParseError!*Expr {
    // This one recurses into ITSELF for a repeated sign, without passing back
    // through exprParseTernary, so it has to count for itself: five thousand
    // minus signs is five thousand frames.
    try p.enter();
    defer p.leave();
    if (p.check(.minus)) {
        _ = p.advance();
        const inner = try exprParseUnaryOperand(p);
        const expr = try allocator.create(Expr);
        expr.* = makeExpr();
        expr.type = .unary_neg;
        expr.left = inner;
        return expr;
    }
    if (p.check(.plus)) {
        _ = p.advance();
        return exprParseUnaryOperand(p); // +x is a no-op
    }
    return exprParsePostfix(p);
}

/// Write a filter argument back out as the source text a native filter parses.
///
/// Only an argument `argHasTextForm` accepts has such text; anything else —
/// a call, arithmetic, a comparison — is refused with `error.NoTextForm`
/// rather than written as something else. It used to be written as `''`, and
/// the filter then received an empty string where the template passed a
/// value: `{{ 'IN'|replace('IN', m()) }}` rendered nothing. Such an argument
/// is evaluated when the filter is applied instead (`FilterArgText`).
fn serializeExprToArgString(arg: *const Expr, buf: *std.ArrayList(u8)) (error{NoTextForm} || std.mem.Allocator.Error)!void {
    switch (arg.type) {
        .literal_str => {
            // Always a string literal: a keyword argument is its own node
            // kind now, so a literal holding `=` is a literal.
            //
            // ESCAPED, or the round trip is not one. A literal containing
            // a quote — `replace("'", "\\'")` — came back as `'''`, which
            // the argument splitter then read as a different number of
            // arguments than were written.
            try appendQuotedArgText(arg.str_val, buf);
        },
        .filter_kwarg => {
            try buf.appendSlice(allocator, arg.str_val);
            try buf.append(allocator, '=');
            try serializeExprToArgString(arg.left orelse return error.NoTextForm, buf);
        },
        .literal_none => {
            // Round-trips through the expression lexer back to `.kw_none`.
            try buf.appendSlice(allocator, "none");
        },
        .literal_tuple, .literal_list => {
            // `tojson(separators=(',', ':'))` -- without this the tuple serialized to
            // nothing, the keyword argument arrived empty, and the request for
            // compact JSON was silently ignored.
            const open: u8 = if (arg.type == .literal_tuple) '(' else '[';
            const close: u8 = if (arg.type == .literal_tuple) ')' else ']';
            try buf.append(allocator, open);
            if (arg.call_args) |items| {
                for (items, 0..) |item, idx| {
                    if (idx > 0) try buf.appendSlice(allocator, ", ");
                    try serializeExprToArgString(item, buf);
                }
                // `(x)` reads back as `x` grouped, not a one-element tuple.
                if (arg.type == .literal_tuple and items.len == 1) try buf.append(allocator, ',');
            }
            try buf.append(allocator, close);
        },
        .unary_neg => {
            // `namespace(idx=-1)` serialized to `idx=` with the value lost,
            // which then failed to parse as an int, fell through to a context
            // lookup of the EMPTY string, and left a pending Python error that
            // poisoned the rest of the render — so the whole namespace came
            // back unusable, not just that one field.
            try buf.append(allocator, '-');
            if (arg.left) |inner| try serializeExprToArgString(inner, buf);
        },
        .literal_bool => {
            // Round-trips through the expression lexer back to `.kw_true` /
            // `.kw_false`, so a serialised argument stays a boolean rather
            // than arriving as the digits 1 and 0.
            try buf.appendSlice(allocator, if (arg.int_val != 0) "true" else "false");
        },
        .literal_int => {
            // bounded: the decimal form of an i64 is at most twenty digits and a sign, and
            // bufPrint refuses rather than writing a partial number.
            var nbuf: [24]u8 = undefined;
            // bounded: the decimal form of an i64 is at most twenty digits and a sign, and
            // bufPrint refuses rather than writing a partial number.
            const ns = std.mem.print(&nbuf, "{d}", .{arg.int_val}) catch "0";
            try buf.appendSlice(allocator, ns);
        },
        .literal_bigint => {
            // No width to print it through — the digits ARE the text form, and
            // they are the ones the template wrote.
            try buf.appendSlice(allocator, arg.str_val);
        },
        .literal_float => try appendFloatArgText(arg.float_val, buf),
        .literal_var => {
            for (arg.var_path.parts, 0..) |part, pi| {
                if (pi > 0) try buf.append(allocator, '.');
                try buf.appendSlice(allocator, part);
            }
        },
        // `xs[i]` and `d.args[k]`, where the index is a NAME rather than a
        // literal. The parser keeps those as real nodes instead of folding
        // them into a path, and without a case here they fell to the `''`
        // below — so `xs | join(seps[j])` joined with the two-character string
        // `''`, and `'%s' | format(d.args[k])` formatted an empty string.
        // Silently, because `''` is a perfectly good argument.
        .subscript_expr => {
            if (arg.left) |base| try serializeExprToArgString(base, buf);
            try buf.append(allocator, '[');
            if (arg.right) |index| try serializeExprToArgString(index, buf);
            try buf.append(allocator, ']');
        },
        .getattr_expr => {
            if (arg.left) |base| try serializeExprToArgString(base, buf);
            try buf.append(allocator, '.');
            try buf.appendSlice(allocator, arg.str_val);
        },
        else => return error.NoTextForm,
    }
}

/// `text` as a single-quoted argument literal, escaped so the argument
/// splitter reads it back as exactly one argument holding exactly `text`.
fn appendQuotedArgText(text: []const u8, buf: *std.ArrayList(u8)) std.mem.Allocator.Error!void {
    try buf.append(allocator, '\'');
    for (text) |ch| {
        if (ch == '\\' or ch == '\'') try buf.append(allocator, '\\');
        try buf.append(allocator, ch);
    }
    try buf.append(allocator, '\'');
}

/// Is this argument a literal — its value fixed in the source, whole? A
/// literal's source text IS its value, so it is written as it stands; every
/// other argument is evaluated when the filter is applied.
fn argIsLiteral(arg: *const Expr) bool {
    return switch (arg.type) {
        .literal_str, .literal_none, .literal_bool, .literal_int, .literal_bigint, .literal_float => true,
        .literal_tuple, .literal_list => blk: {
            const items = arg.call_args orelse break :blk true;
            for (items) |item| {
                if (!argIsLiteral(item)) break :blk false;
            }
            break :blk true;
        },
        .unary_neg => if (arg.left) |inner| argIsLiteral(inner) else false,
        else => false,
    };
}

/// Does `serializeExprToArgString` have faithful text for this argument —
/// the whole of it, not just its outermost node? `xs[m()]` is a subscript,
/// which has a text form, around a call, which does not; asking only about
/// the subscript wrote its index as `''`.
fn argHasTextForm(arg: *const Expr) bool {
    return switch (arg.type) {
        .literal_str, .literal_none, .literal_bool, .literal_int, .literal_bigint, .literal_float, .literal_var => true,
        .literal_tuple, .literal_list => blk: {
            const items = arg.call_args orelse break :blk true;
            for (items) |item| {
                if (!argHasTextForm(item)) break :blk false;
            }
            break :blk true;
        },
        .unary_neg, .filter_kwarg => if (arg.left) |inner| argHasTextForm(inner) else false,
        .getattr_expr => if (arg.left) |base| argHasTextForm(base) else false,
        .subscript_expr => blk: {
            const base = arg.left orelse break :blk false;
            const index = arg.right orelse break :blk false;
            break :blk argHasTextForm(base) and argHasTextForm(index);
        },
        else => false,
    };
}

/// The widest decimal text of an argument index, for the name an argument
/// value is bound under.
const FILTER_ARG_NAME_MAX: usize = 48;

/// A filter call's arguments, as the text a native filter parses, built at
/// the moment the filter is applied.
///
/// A literal is written as its source. Anything else — a name, a path, a
/// call, arithmetic, a conditional — is EVALUATED here, and the value written
/// as the literal the template would have written for it when it has one: a
/// string, an integer, a float, a boolean or none. Every native filter parses
/// those exactly as it parses the same literal in the source, because it is
/// the same text. A NAME is evaluated too, not written as itself: the filters
/// that read a number (`slice`, `truncate`, `indent`, `center`, `round`)
/// parse their text as one and never resolve a name, so `slice(n)` refused
/// and `truncate(n)` fell back to its default length. A value with no literal (a list, a mapping, an
/// object, the undefined) is bound in a scope opened for this one call, under
/// a name of its own, and the name is written: every argument parser resolves
/// a name against the context it is given, and `context` hands it the scope.
///
/// This is what replaced the `''` the serialiser used to write for such an
/// argument, which reached the filter as an empty string where the template
/// passed a value.
const FilterArgText = struct {
    buf: std.ArrayList(u8) = .empty,
    scope: ?Scope = null,
    bound: usize = 0,

    fn deinit(self: *FilterArgText) void {
        self.buf.deinit(allocator);
        if (self.scope) |s| s.close();
    }

    /// The context a filter resolves this call's argument names against.
    fn context(self: *const FilterArgText, outer: *c.PyObject) *c.PyObject {
        return if (self.scope) |s| s.dict else outer;
    }

    /// Append a whole argument list, comma separated. False when the render
    /// was aborted.
    fn appendAll(self: *FilterArgText, args: []const *Expr, outer: *c.PyObject) bool {
        for (args, 0..) |arg, i| {
            if (i > 0) self.buf.appendSlice(allocator, ", ") catch return refusedArg();
            if (!self.append(arg, outer)) return false;
        }
        return true;
    }

    /// Append one argument, positional or keyword.
    fn append(self: *FilterArgText, arg: *const Expr, outer: *c.PyObject) bool {
        if (arg.type == .filter_kwarg) {
            self.buf.appendSlice(allocator, arg.str_val) catch return refusedArg();
            self.buf.append(allocator, '=') catch return refusedArg();
            const value_expr = arg.left orelse return refusedArg();
            return self.append(value_expr, outer);
        }
        if (argIsLiteral(arg)) {
            serializeExprToArgString(arg, &self.buf) catch return refusedArg();
            return true;
        }
        const value = evalExpr(arg, outer) orelse blk: {
            if (render_state.aborted) return false;
            if (c.PyErr_Occurred() != null) return refusedArg();
            break :blk undefinedMarker() orelse return refusedArg();
        };
        defer c.Py_DecRef(value);
        return self.appendValue(value, outer);
    }

    fn appendValue(self: *FilterArgText, value: *c.PyObject, outer: *c.PyObject) bool {
        if (c.PyUnicode_Check(value) != 0) {
            var len: c.Py_ssize_t = 0;
            const ptr = c.PyUnicode_AsUTF8AndSize(value, &len) orelse return refusedArg();
            // checked: len is what PyUnicode_AsUTF8AndSize reported for this string, a
            // non-negative length of memory CPython holds.
            appendQuotedArgText(ptr[0..@intCast(len)], &self.buf) catch return refusedArg();
            return true;
        }
        if (py.isNone(value)) {
            self.buf.appendSlice(allocator, "none") catch return refusedArg();
            return true;
        }
        if (c.PyBool_Check(value) != 0) {
            self.buf.appendSlice(allocator, if (value == py.pyTrue()) "true" else "false") catch return refusedArg();
            return true;
        }
        if (c.PyLong_CheckExact(value) != 0) {
            // Any width: the digits Python writes are the literal.
            const digits = c.PyObject_Str(value) orelse return refusedArg();
            defer c.Py_DecRef(digits);
            var len: c.Py_ssize_t = 0;
            const ptr = c.PyUnicode_AsUTF8AndSize(digits, &len) orelse return refusedArg();
            self.buf.appendSlice(allocator, ptr[0..@intCast(len)]) catch return refusedArg();
            return true;
        }
        if (c.PyFloat_CheckExact(value) != 0 and !std.math.isNan(c.PyFloat_AsDouble(value))) {
            appendFloatArgText(c.PyFloat_AsDouble(value), &self.buf) catch return refusedArg();
            return true;
        }
        // No literal spells this value: bind it and write its name.
        if (self.scope == null) {
            self.scope = Scope.open(outer) orelse return refusedArg();
        }
        // bounded: FILTER_ARG_NAME_MAX holds the fixed prefix and the decimal
        // form of a usize, and bufPrint refuses rather than writing a prefix.
        var name_buf: [FILTER_ARG_NAME_MAX]u8 = undefined;
        // bounded: FILTER_ARG_NAME_MAX holds the fixed prefix and any usize in decimal, and
        // bufPrint refuses rather than writing a prefix.
        const name = std.mem.print(&name_buf, "_hz_filter_arg_{d}", .{self.bound}) catch return refusedArg();
        self.bound += 1;
        const key = py.newString(name) orelse return refusedArg();
        defer c.Py_DecRef(key);
        if (c.PyDict_SetItem(self.scope.?.dict, key, value) != 0) return refusedArg();
        self.buf.appendSlice(allocator, name) catch return refusedArg();
        return true;
    }
};

/// An argument that could not be built: the render stops, with whatever
/// error Python holds, or an out-of-memory one when it holds none.
fn refusedArg() bool {
    if (c.PyErr_Occurred() == null) _ = c.PyErr_NoMemory();
    abortRender();
    return false;
}

fn exprParsePostfix(p: *ExprParser) ParseError!*Expr {
    var left = try exprParsePrimary(p);
    while (true) {
        if (p.check(.dot)) {
            _ = p.advance();
            // An attribute is a name or an integer (`items.0`). `{{ x. }}`
            // used to take the end of the expression as the attribute's name.
            if (!isNameLike(p.current().type) and !p.check(.integer_lit)) {
                return p.refuseHere("an attribute name or number");
            }
            const attr_tok = p.advance();
            // Check for method call: .method() or .method(arg1, arg2)
            if (p.check(.lparen)) {
                _ = p.advance();
                // Parse arguments (may be empty) — supports keyword args
                var args = std.ArrayList(*Expr).empty;
                if (!p.check(.rparen)) {
                    try appendCallArg(p, &args);
                    while (p.check(.comma)) {
                        _ = p.advance();
                        if (p.check(.rparen)) break; // trailing comma
                        try appendCallArg(p, &args);
                    }
                }
                _ = try p.expect(.rparen);

                if (args.items.len == 0 and left.type == .literal_var) {
                    // No-arg method on a variable: merge as "method()" into
                    // the var_path, which the resolver already understands.
                    const method_name = try allocator.printSentinel("{s}()", .{attr_tok.value}, 0);
                    const old = left.var_path.parts;
                    const new_parts = try allocator.alloc([:0]const u8, old.len + 1);
                    @memcpy(new_parts[0..old.len], old);
                    new_parts[old.len] = method_name;
                    if (old.len > 0) allocator.free(old);
                    left.var_path.replaceParts(new_parts);
                    args.deinit(allocator);
                } else if (args.items.len == 0) {
                    // No-arg method on anything ELSE — a string literal, a
                    // subscript, a call result. There is no var_path to merge
                    // into, and the old code simply dropped the call:
                    // `'  x '.strip()` evaluated to the untouched literal,
                    // which reads as a method that did nothing rather than one
                    // never invoked. Build the same func_call node the
                    // with-arguments branch builds.
                    const attr_expr = try allocator.create(Expr);
                    attr_expr.* = makeExpr();
                    attr_expr.type = .getattr_expr;
                    attr_expr.left = left;
                    attr_expr.str_val = try allocator.dupe(u8, attr_tok.value);

                    const call_expr = try allocator.create(Expr);
                    call_expr.* = makeExpr();
                    call_expr.type = .func_call;
                    call_expr.left = attr_expr;
                    call_expr.call_args = try allocator.alloc(*Expr, 0);
                    args.deinit(allocator);
                    left = call_expr;
                } else {
                    // Method with args: create func_call node
                    // First, build the callable: getattr(left, method_name)
                    const attr_expr = try allocator.create(Expr);
                    attr_expr.* = makeExpr();
                    attr_expr.type = .getattr_expr;
                    attr_expr.left = left;
                    attr_expr.str_val = try allocator.dupe(u8, attr_tok.value);

                    const call_expr = try allocator.create(Expr);
                    call_expr.* = makeExpr();
                    call_expr.type = .func_call;
                    call_expr.left = attr_expr;
                    call_expr.call_args = try allocator.dupe(*Expr, args.items);
                    args.deinit(allocator);
                    left = call_expr;
                }
            } else {
                // Simple attribute access — extend var_path
                if (left.type == .literal_var) {
                    const old = left.var_path.parts;
                    const new_parts = try allocator.alloc([:0]const u8, old.len + 1);
                    @memcpy(new_parts[0..old.len], old);
                    new_parts[old.len] = try allocator.dupeSentinel(u8, attr_tok.value, 0);
                    if (old.len > 0) allocator.free(old);
                    left.var_path.replaceParts(new_parts);
                } else {
                    // Non-var expr: create getattr
                    const expr = try allocator.create(Expr);
                    expr.* = makeExpr();
                    expr.type = .getattr_expr;
                    expr.left = left;
                    expr.str_val = try allocator.dupe(u8, attr_tok.value);
                    left = expr;
                }
            }
        } else if (p.check(.lbracket)) {
            _ = p.advance();

            // Slice subscript: `[1:]`, `[:3]`, `[::-1]`, `[1:5:2]`. A slice
            // may START with its colon, so that is looked for before the
            // first bound; otherwise the first expression is read and a colon
            // after it is what makes the subscript a slice. Every bound is a
            // whole expression in the tree — `[:n + 1]`, `[:xs[0]]`,
            // `[a if b else c:]` — and the slice is its own node, so a
            // literal, a call or a grouped expression slices exactly as a
            // variable does: `'abc'[1:]` is `bc`.
            if (p.check(.colon)) {
                left = try parseSliceRest(p, left, null);
                continue;
            }
            const index_expr = try exprParseTernary(p);
            if (p.check(.colon)) {
                left = try parseSliceRest(p, left, index_expr);
                continue;
            }

            // Subscript: build subscript string for var_path compatibility
            _ = try p.expect(.rbracket);

            // A COMPUTED index cannot be folded into the text-based var_path,
            // and the old fallback silently substituted "[0]" — so
            // `messages[loop.index0 - 1]` always read the FIRST message. Every
            // look-back comparison against the previous turn was therefore
            // answered about message 0, which is usually the system message,
            // and the surrounding branch went the wrong way on every
            // iteration with no error. Non-literal indices now build a real
            // subscript node instead.
            const foldable_index = index_expr.type == .literal_int or
                index_expr.type == .literal_str or
                (index_expr.type == .unary_neg and index_expr.left != null and
                    index_expr.left.?.type == .literal_int);

            if (left.type == .literal_var and foldable_index) {
                // Build subscript notation: "items[0]" → append "[0]" to last part
                var sub_str: []const u8 = "";
                if (index_expr.type == .literal_int) {
                    sub_str = try allocator.print("[{d}]", .{index_expr.int_val});
                } else if (index_expr.type == .unary_neg) {
                    // Negative index: -1 → [-1]
                    sub_str = try allocator.print("[{d}]", .{-index_expr.left.?.int_val});
                } else {
                    sub_str = try allocator.print("['{s}']", .{index_expr.str_val});
                }
                // Append to last part of var_path (sentinel-terminated)
                if (left.var_path.parts.len > 0) {
                    const old_last = left.var_path.parts[left.var_path.parts.len - 1];
                    const new_last = try allocator.printSentinel("{s}{s}", .{ old_last, sub_str }, 0);
                    allocator.free(old_last);
                    allocator.free(sub_str);
                    left.var_path.setPart(left.var_path.parts.len - 1, new_last);
                }
                index_expr.deinit();
                allocator.destroy(index_expr);
            } else {
                const expr = try allocator.create(Expr);
                expr.* = makeExpr();
                expr.type = .subscript_expr;
                expr.left = left;
                expr.right = index_expr;
                left = expr;
            }
        } else if (p.check(.lparen)) {
            _ = p.advance();
            // Function/macro call — supports positional and keyword args (name=value)
            var args: std.ArrayList(*Expr) = .empty;

            if (!p.check(.rparen)) {
                try appendCallArg(p, &args);
                while (p.match(.comma)) {
                    if (p.check(.rparen)) break; // trailing comma
                    try appendCallArg(p, &args);
                }
            }
            _ = try p.expect(.rparen);

            {
                // Always create func_call node for all calls.
                // Renderer dispatches: macros first (by name), then PyObject_CallObject.
                const expr = try allocator.create(Expr);
                expr.* = makeExpr();
                expr.type = .func_call;
                expr.left = left;
                expr.call_args = try args.toOwnedSlice(allocator);
                left = expr;
            }
        } else break;
        // Note: the pipe operator is handled by exprParseFilterSuffix, at the
        // unary level where the reference binds it.
    }
    return left;
}

/// The leaf for a `0x`/`0o`/`0b` literal the lexer has already checked.
///
/// A value that fits i64 is a native `literal_int`. A wider one becomes the
/// same `literal_bigint` a wide decimal literal does, and that kind holds
/// DECIMAL digits — every reader of it (the constant folder, a render-time
/// re-parse, the text form a macro argument travels in, the bytecode cache)
/// reads base ten — so the value is built once here in its own base and
/// written out in decimal. Python writes a power-of-two base without limit
/// but refuses a decimal form past `sys.get_int_max_str_digits()`; a literal
/// that wide is refused with its offset rather than carried in a form nothing
/// downstream can read.
fn prefixedIntegerLiteral(tok: ExprToken, radix: u8) ParseError!*Expr {
    // bounded: the digits are copied into this buffer only when they fit (numberDigits
    // tests the length); a longer literal is stripped into an allocation it sizes.
    var digit_buf: [128]u8 = undefined;
    const digits = try numberDigits(tok.value[2..], &digit_buf);
    defer digits.deinit();
    const expr = try allocator.create(Expr);
    expr.* = makeExpr();
    // bounded: the catch is the TEST — parseInt refuses a digit run that does not fit an i64
    // rather than wrapping it, and the wide path below is written for exactly that.
    if (std.fmt.parseInt(i64, digits.text, radix) catch null) |value| {
        expr.type = .literal_int;
        expr.int_val = value;
        return expr;
    }
    const wide = bigIntFromDigitsRadix(digits.text, radix) orelse {
        c.PyErr_Clear();
        py.setError(
            "TemplateSyntaxError: the integer literal at offset {d} of the expression cannot be read in base {d}",
            .{ tok.source_offset, radix },
        );
        return error.BadSyntax;
    };
    defer c.Py_DecRef(wide);
    const decimal = c.PyObject_Str(wide) orelse {
        c.PyErr_Clear();
        py.setError(
            "TemplateSyntaxError: the integer literal at offset {d} of the expression is past what Python writes in decimal (sys.get_int_max_str_digits())",
            .{tok.source_offset},
        );
        return error.BadSyntax;
    };
    defer c.Py_DecRef(decimal);
    var size: c.Py_ssize_t = 0;
    const text = c.PyUnicode_AsUTF8AndSize(decimal, &size) orelse {
        c.PyErr_Clear();
        return error.OutOfMemory;
    };
    expr.type = .literal_bigint;
    // bounded: size is the length CPython just reported for this string, never negative.
    expr.str_val = try allocator.dupe(u8, text[0..@intCast(size)]);
    return expr;
}

/// `bigIntFromDigits` in another base: digits only, no prefix, no separators.
fn bigIntFromDigitsRadix(digits: []const u8, radix: u8) ?*c.PyObject {
    const z = allocator.dupeSentinel(u8, digits, 0) catch return null;
    defer allocator.free(z);
    return c.PyLong_FromString(z.ptr, null, radix);
}

fn exprParsePrimary(p: *ExprParser) ParseError!*Expr {
    const tok = p.current();
    switch (tok.type) {
        .name => {
            _ = p.advance();
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_var;
            // Create single-part var path (sentinel-terminated — see VarPath comment)
            var parts = try allocator.alloc([:0]const u8, 1);
            parts[0] = try allocator.dupeSentinel(u8, tok.value, 0);
            expr.var_path = VarPath.init(parts);
            return expr;
        },
        .integer_lit => {
            _ = p.advance();
            if (tok.value.len > 2 and tok.value[0] == '0') {
                const radix: ?u8 = switch (tok.value[1]) {
                    'x', 'X' => 16,
                    'o', 'O' => 8,
                    'b', 'B' => 2,
                    else => null,
                };
                if (radix) |base| return prefixedIntegerLiteral(tok, base);
            }
            // A literal that fits the native width stays native. One that does
            // not keeps its DIGITS and becomes a Python integer, which has no
            // width: `{{ 9223372036854775808 }}` is that number and not the
            // zero the clamped parse used to substitute for it. The zero was
            // not confined to the literal either — it was the operand every
            // sum, product, remainder and comparison built on it was given,
            // so a template doing arithmetic with a snowflake id or a 2**64
            // constant got an answer that was wrong all the way down and said
            // nothing about it.
            // bounded: the digits are copied into this buffer only when they fit (numberDigits
            // tests the length); a longer literal is stripped into an allocation it sizes.
            var digit_buf: [128]u8 = undefined;
            const digits = try numberDigits(tok.value, &digit_buf);
            defer digits.deinit();
            // bounded: the catch is the TEST — parseInt refuses a digit run that does not fit
            // an i64 rather than wrapping it, and null is the answer the branch below is
            // written for. Nothing is read or written from the failed parse.
            const native: ?i64 = std.fmt.parseInt(i64, digits.text, 10) catch null;
            if (native == null) {
                // Asked HERE, where the offset is still known and before any
                // node exists to leak: Python refuses a digit run past
                // `sys.get_int_max_str_digits()`, and a literal Python will
                // not read is one the template cannot carry. Refusing says so;
                // the alternative is a leaf that evaluates to nothing on every
                // render, which is the silence this whole change is about.
                const probe = bigIntFromDigits(digits.text) orelse {
                    c.PyErr_Clear();
                    py.setError(
                        "TemplateSyntaxError: the integer literal at offset {d} of the expression is {d} digits long — past what a 64-bit integer holds, and past what Python reads as an integer (sys.get_int_max_str_digits())",
                        .{ tok.source_offset, digits.text.len },
                    );
                    return error.BadSyntax;
                };
                c.Py_DecRef(probe);
            }
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            if (native) |value| {
                expr.type = .literal_int;
                expr.int_val = value;
            } else {
                expr.type = .literal_bigint;
                expr.str_val = try allocator.dupe(u8, digits.text);
            }
            return expr;
        },
        .float_lit => {
            _ = p.advance();
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_float;
            // bounded: the digits are copied into this buffer only when they fit (numberDigits
            // tests the length); a longer literal is stripped into an allocation it sizes.
            var digit_buf: [128]u8 = undefined;
            const digits = try numberDigits(tok.value, &digit_buf);
            defer digits.deinit();
            expr.float_val = std.fmt.parseFloat(f64, digits.text) catch 0.0;
            return expr;
        },
        .string_lit => {
            _ = p.advance();
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_str;
            // Strip quotes and decode escapes once, here at parse time — see
            // unescapeLiteral. The lexer already skipped backslash pairs when
            // finding the closing quote, so tok.value is correctly delimited
            // and only its contents need decoding.
            expr.str_val = try unescapeLiteral(tok.value[1 .. tok.value.len - 1]);

            // Implicit concatenation of ADJACENT literals, as in Python:
            // `"a" "b"` is `"ab"`. Templates use it to wrap a long
            // raise_exception message across several source lines, and
            // without it the parser stops after the first literal and the
            // whole tag fails to compile.
            if (p.check(.string_lit)) {
                var joined: std.ArrayList(u8) = .empty;
                errdefer joined.deinit(allocator);
                try joined.appendSlice(allocator, expr.str_val);
                while (p.check(.string_lit)) {
                    const next_tok = p.advance();
                    const decoded = try unescapeLiteral(
                        next_tok.value[1 .. next_tok.value.len - 1],
                    );
                    defer allocator.free(decoded);
                    try joined.appendSlice(allocator, decoded);
                }
                allocator.free(expr.str_val);
                expr.str_val = try joined.toOwnedSlice(allocator);
            }
            return expr;
        },
        .kw_true => {
            _ = p.advance();
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_bool;
            expr.int_val = 1;
            expr.str_val = try allocator.dupe(u8, "True");
            return expr;
        },
        .kw_false => {
            _ = p.advance();
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_bool;
            expr.int_val = 0;
            expr.str_val = try allocator.dupe(u8, "False");
            return expr;
        },
        .kw_none => {
            _ = p.advance();
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            // `none` is Python's None, not the empty string. Compiling it to
            // "" made `x is none` false for a genuinely absent value and true
            // for an empty one — backwards for the `content is none` checks
            // chat templates use to tell an absent turn from an empty one.
            // Both still render as "" when output directly, which is why the
            // old encoding looked correct.
            expr.type = .literal_none;
            return expr;
        },
        .lbracket => {
            // List literal: [a, b, c]
            _ = p.advance();
            var items: std.ArrayList(*Expr) = .empty;
            if (!p.check(.rbracket)) {
                try items.append(allocator, try exprParseTernary(p));
                while (p.match(.comma)) {
                    if (p.check(.rbracket)) break; // trailing comma
                    try items.append(allocator, try exprParseTernary(p));
                }
            }
            _ = try p.expect(.rbracket);
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_list;
            expr.call_args = try items.toOwnedSlice(allocator);
            return expr;
        },
        .lbrace => {
            // Dict literal: {k: v, k2: v2}
            _ = p.advance();
            var items: std.ArrayList(*Expr) = .empty;
            if (!p.check(.rbrace)) {
                // key: value pair
                try items.append(allocator, try exprParseTernary(p));
                _ = try p.expect(.colon);
                try items.append(allocator, try exprParseTernary(p));
                while (p.match(.comma)) {
                    if (p.check(.rbrace)) break;
                    try items.append(allocator, try exprParseTernary(p));
                    _ = try p.expect(.colon);
                    try items.append(allocator, try exprParseTernary(p));
                }
            }
            _ = try p.expect(.rbrace);
            const expr = try allocator.create(Expr);
            expr.* = makeExpr();
            expr.type = .literal_dict;
            expr.call_args = try items.toOwnedSlice(allocator);
            return expr;
        },
        .lparen => {
            _ = p.advance();
            // `()` is the empty tuple. Read as a grouped expression it reached
            // the fallback below and rendered as the empty string.
            if (p.match(.rparen)) {
                const empty = try allocator.create(Expr);
                empty.* = makeExpr();
                empty.type = .literal_tuple;
                empty.call_args = try allocator.alloc(*Expr, 0);
                return empty;
            }
            const first = try exprParseTernary(p);
            // Check if this is a tuple: (a, b, c) vs grouped expr (a)
            if (p.check(.comma)) {
                // It's a tuple
                var items: std.ArrayList(*Expr) = .empty;
                try items.append(allocator, first);
                while (p.match(.comma)) {
                    if (p.check(.rparen)) break; // trailing comma
                    try items.append(allocator, try exprParseTernary(p));
                }
                _ = try p.expect(.rparen);
                const expr = try allocator.create(Expr);
                expr.* = makeExpr();
                expr.type = .literal_tuple;
                expr.call_args = try items.toOwnedSlice(allocator);
                return expr;
            }
            _ = try p.expect(.rparen);
            return first; // grouped expression
        },
        else => {
            // No expression starts here: `{{ }}`, `{{ 1 + }}`, `{{ x if y
            // else }}`, `{{ ) }}`. This used to invent an empty string without
            // consuming anything, so a missing operand became `''` — `1 + ''`
            // failed at render as a type error and the others rendered as if
            // the template said something it did not. The reference refuses
            // them at compile time.
            return p.refuseHere("an expression");
        },
    }
}

// ── Expression evaluation ────────────────────────────────────────────────────

fn evalExpr(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    // A constant was evaluated when the template was compiled. Taking it here
    // is a load and a reference, with no dispatch below and no cache lookup —
    // the object cannot have changed since, because nothing that reaches this
    // point can change it.
    if (expr.const_obj) |folded| {
        c.Py_IncRef(folded);
        return folded;
    }
    switch (expr.type) {
        .literal_var => {
            return resolveVar(&expr.var_path, context);
        },
        .literal_str => {
            // A literal is compile-time text, so its Python object comes from
            // the same per-thread cache the names use rather than being built
            // for the evaluation. `{% if message['role'] == 'user' %}` inside a
            // loop over eight messages constructed `'user'` eight times per
            // render, and real chat templates compare against literals
            // constantly.
            //
            // Per-thread rather than one object on the template: a literal
            // shared between threads would be a contended reference count on
            // the hot path, which is the one cost this engine cannot afford.
            if (cachedName(expr.str_val)) |obj| {
                c.Py_IncRef(obj);
                return obj;
            }
            return py.newString(expr.str_val);
        },
        .literal_none => {
            return py.pyNone();
        },
        .literal_int => {
            return py.newInt(expr.int_val);
        },
        .literal_bigint => {
            // Reached only for an expression parsed during a RENDER — a
            // dynamic include's arguments, a re-parsed filter argument. A
            // compiled one took the folded object at the top of this function.
            return bigIntFromDigits(expr.str_val);
        },
        .literal_bool => {
            return if (expr.int_val != 0) py.pyTrue() else py.pyFalse();
        },
        .block_input => {
            const input = render_state.block_input orelse return null;
            c.Py_IncRef(input);
            return input;
        },
        // A keyword argument is not a value: only a filter call reads one,
        // by name. Reaching it here means a filter was handed a keyword it
        // takes positionally, and binding the value by position instead
        // would be a guess.
        .filter_kwarg => {
            py.setError(
                "TypeError: the filter does not take the keyword argument '{s}'",
                .{quotablePrefix(expr.str_val, REFUSED_NAME_MAX)},
            );
            abortRender();
            return null;
        },
        // `and` and `or` yield an OPERAND, never a boolean — that is what makes
        // `{{ x or 'default' }}` work — and an operand that is undefined is
        // still that operand. Substituting False printed the word "False"
        // where the reference prints nothing, and made the result wrongly
        // truthy once assigned.
        .binary_and => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            const truth = c.PyObject_IsTrue(left);
            if (truth < 0) {
                // A strict undefined refuses its truth, as the reference's does.
                c.Py_DecRef(left);
                abortRender();
                return null;
            }
            if (truth == 0) return left; // Short-circuit: falsy left → return left
            c.Py_DecRef(left);
            return operandOrUndefined(expr.right.?, context);
        },
        .binary_or => {
            // An UNRESOLVED left operand is the undefined, which is falsy, so
            // `or` yields the right operand — `{{ (missing or '') | string }}`
            // is '' in Jinja — unless it refuses its truth (strict).
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            const truth = c.PyObject_IsTrue(left);
            if (truth < 0) {
                c.Py_DecRef(left);
                abortRender();
                return null;
            }
            if (truth == 1) return left; // short-circuit: truthy left wins
            c.Py_DecRef(left);
            return operandOrUndefined(expr.right.?, context);
        },
        .unary_not => {
            const val = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(val);
            const truth = c.PyObject_IsTrue(val);
            if (truth < 0) {
                abortRender();
                return null;
            }
            return if (truth == 0) py.pyTrue() else py.pyFalse();
        },
        .comparison => {
            // An UNRESOLVED operand is Jinja's Undefined, which compares equal
            // to nothing and unequal to everything. Returning false for both
            // directions (the old behaviour) made `ns.never_set != 'tool'`
            // false, and templates gate the trailing generation prompt on
            // exactly that comparison — so the final `<|turn>model` silently
            // vanished from every rendered prompt.
            //
            // An unresolved operand becomes THE undefined VALUE and is then
            // compared like any other. Its type answers `==` and `!=` — equal
            // only to itself — and refuses ordering, which is the reference's
            // split exactly. One substitution replaces a three-case table that
            // had to enumerate the answers and got ordering wrong.
            const left = evalExpr(expr.left.?, context) orelse
                (undefinedMarker() orelse return py.pyFalse());
            defer c.Py_DecRef(left);
            const right = evalExpr(expr.right.?, context) orelse
                (undefinedMarker() orelse return py.pyFalse());
            defer c.Py_DecRef(right);

            const cmp_op: c_int = switch (expr.cmp_op) {
                .eq => c.Py_EQ,
                .ne => c.Py_NE,
                .lt => c.Py_LT,
                .gt => c.Py_GT,
                .le => c.Py_LE,
                .ge => c.Py_GE,
                .none => return if (c.PyObject_IsTrue(left) == 1) py.pyTrue() else py.pyFalse(),
            };
            const cmp = c.PyObject_RichCompareBool(left, right, cmp_op);
            if (cmp < 0) {
                // A comparison that REFUSED — ordering against an undefined,
                // or two types Python will not order. Reporting false left the
                // exception pending for whatever ran next to trip over.
                abortRender();
                return null;
            }
            return if (cmp == 1) py.pyTrue() else py.pyFalse();
        },
        .test_expr => {
            return evalTest(expr, context);
        },
        .in_expr => {
            // The two sides are NOT symmetric when undefined.
            //
            // An undefined HAYSTACK contains nothing, so `not in` over it is
            // true: `param_name not in json_spec.required`, for a schema
            // carrying no `required` key, reports every field optional.
            //
            // An undefined NEEDLE is COMPARED rather than short-circuited. It
            // equals another undefined and nothing else, so
            // `tool_msg.tool_call_id not in sep_ns.rendered_ids` is false over
            // messages that carry no id — the list holds the same missing
            // value — while `block['type'] not in ['image', 'image_url']` is
            // true and the template reaches its guard. No constant satisfies
            // both; the comparison does.
            const needle = evalExpr(expr.left.?, context) orelse
                (undefinedMarker() orelse py.pyNone());
            defer c.Py_DecRef(needle);
            // An undefined haystack is asked like any other: the silent and
            // debug undefineds are empty, and a strict one refuses.
            const haystack = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(haystack);
            const result = c.PySequence_Contains(haystack, needle);
            if (result < 0) {
                // `'</think>' in message.content` where the content is null is
                // a TypeError in Python and in Jinja. Reporting it as `false`
                // took the wrong branch silently, and merely leaving the error
                // pending was not enough either: inside a `{% for %}` the
                // loop's own teardown clears it, so the failure reached
                // neither the output nor the caller.
                abortRender();
                return null;
            }
            var truth = result == 1;
            if (expr.negate) truth = !truth;
            return if (truth) py.pyTrue() else py.pyFalse();
        },
        .literal_float => {
            return c.PyFloat_FromDouble(expr.float_val);
        },
        .ternary => {
            // true_val if condition else false_val.
            //
            // The condition is a CONDITION, so it goes through the evaluator
            // that answers in C. Building a Python object for it only to ask
            // whether it was true, and dropping it again, was most of what a
            // ternary cost over the value it selects.
            if (evalTruth(expr.right.?, context)) {
                return evalExpr(expr.left.?, context);
            } else if (expr.ternary_false) |tf| {
                return evalExpr(tf, context);
            }
            return py.pyNone();
        },
        // Arithmetic on an undefined RAISES, and it raises because the value's
        // number slots refuse — not because each arm remembers to. Handing the
        // value over is all any of them do about it.
        .unary_neg => {
            const val = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(val);
            return arith(c.PyNumber_Negative(val));
        },
        .math_add => {
            const left = evalExpr(expr.left.?, context);
            defer if (left) |l| c.Py_DecRef(l);
            const right = evalExpr(expr.right.?, context);
            defer if (right) |r| c.Py_DecRef(r);
            return addOperands(left, right);
        },
        .math_sub => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(left);
            const right = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(right);
            return arith(c.PyNumber_Subtract(left, right));
        },
        .math_mul => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(left);
            const right = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(right);
            if (!repeatWithinCeiling(left, right)) {
                abortRender();
                return null;
            }
            return arith(c.PyNumber_Multiply(left, right));
        },
        .math_div => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(left);
            const right = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(right);
            return arith(c.PyNumber_TrueDivide(left, right));
        },
        .math_floordiv => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(left);
            const right = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(right);
            return arith(c.PyNumber_FloorDivide(left, right));
        },
        .math_mod => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(left);
            const right = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(right);
            return arith(c.PyNumber_Remainder(left, right));
        },
        .math_pow => {
            const left = operandOrUndefined(expr.left.?, context) orelse return null;
            defer c.Py_DecRef(left);
            const right = operandOrUndefined(expr.right.?, context) orelse return null;
            defer c.Py_DecRef(right);
            // PyNumber_Power(base, exp, Py_None) — Py_None means no modulus
            const none = py.pyNone();
            defer c.Py_DecRef(none);
            return arith(c.PyNumber_Power(left, right, none));
        },
        .string_concat => {
            const left = evalOrReported(expr.left.?, context);
            defer if (left) |l| c.Py_DecRef(l);
            const right = evalOrReported(expr.right.?, context);
            defer if (right) |r| c.Py_DecRef(r);
            return concatOperands(left, right);
        },
        .filter_expr => {
            const filter_id = getNativeFilterId(expr.str_val);

            // `default` is the ONE filter whose whole purpose is to handle an
            // input that does not resolve, so it must run even then. Bailing
            // out on a null input meant `{{ missing | default('d') }}`
            // rendered "" — the filter never executed at all.
            //
            // The fallback is evaluated as an expression, so
            // `a | default(b | default(false))` chains correctly and a boolean
            // stays a boolean instead of becoming the truthy string 'False'.
            const input_opt = evalExpr(expr.left.?, context);
            if (input_opt == null) {
                if (filter_id == FILTER_DEFAULT) {
                    // The fallback lives in `right` for the one-argument form
                    // and in `call_args[0]` for `default(x, true)` — `right`
                    // is deliberately null for multi-arg filters so the
                    // destructor cannot free the same argument twice.
                    const fallback: ?*Expr = expr.right orelse blk: {
                        const args = expr.call_args orelse break :blk null;
                        break :blk if (args.len > 0) args[0] else null;
                    };
                    if (fallback) |arg_expr| {
                        return evalExpr(arg_expr, context) orelse py.newString("");
                    }
                    return py.newString("");
                }
                // A filter APPLIED to an undefined value still produces a
                // value. Jinja hands its Undefined to the filter, and the
                // string-ish ones convert it: `'doc ' + doc.missing | string`
                // is `'doc '` there, because `string` runs first and yields
                // "". Returning null here made the whole expression undefined,
                // and the concatenation around it then raised — a template
                // printing an optional document id failed on every document
                // that did not carry one.
                //
                // The empty string is the stand-in: it is what Jinja's
                // Undefined converts to, and it carries the filters that
                // matter here — `string`, `trim`, `upper`, `join`, and
                // `length`, which becomes 0 exactly as it does there.
                if (filter_id == FILTER_TOJSON) {
                    // `tojson` of an undefined value is a TypeError in Jinja
                    // — "Object of type Undefined is not JSON serializable" —
                    // because there is no JSON for "absent". Rendering empty
                    // instead produced a tool schema with a hole in it.
                    py.setError(
                        "TypeError: Object of type Undefined is not JSON serializable",
                        .{},
                    );
                    abortRender();
                    return null;
                }
                // A registered Python filter is handed the undefined, as the
                // reference hands its filters `Undefined`, and so is a native
                // filter that takes its arguments as values; a name that is no
                // filter at all is refused here as anywhere else.
                if (filter_id < 0 or takesValueArgs(filter_id)) {
                    if (render_state.aborted) return null;
                    const undefined_input = undefinedMarker() orelse return null;
                    defer c.Py_DecRef(undefined_input);
                    return applyTreeFilter(expr, undefined_input, context);
                }
                if (undefinedFilterInput(filter_id)) |stand_in| {
                    // WITH its arguments. Passing null dropped them, so an
                    // undefined input reached `center` with no width, `join`
                    // with no separator, and `replace` with neither of the two
                    // it requires — which it then refused, returning null with
                    // the exception already taken into custody, and the render
                    // ended as "NULL without setting an exception".
                    //
                    // Built the same way the defined path builds them, so the
                    // two agree about what the arguments are.
                    defer c.Py_DecRef(stand_in);
                    var arg_text: FilterArgText = .{};
                    defer arg_text.deinit();
                    const built = if (expr.call_args) |args|
                        arg_text.appendAll(args, context)
                    else if (expr.right) |single|
                        arg_text.append(single, context)
                    else
                        true;
                    if (!built) return null;
                    return applyNativeFilter(
                        filter_id,
                        stand_in,
                        if (arg_text.buf.items.len > 0) arg_text.buf.items else null,
                        false,
                        arg_text.context(context),
                    );
                }
                return null;
            }
            const input_val = input_opt.?;
            defer c.Py_DecRef(input_val);
            return applyTreeFilter(expr, input_val, context);
        },
        .func_call => {
            // A macro call, in either the plain or the namespace-qualified
            // form. Its output is TEXT, so it is rendered rather than
            // evaluated; here it has to become a value because a filter or a
            // comparison may go on to use it, so it renders into a temporary
            // and that temporary becomes a string. `renderVariable` takes the
            // same macro to the real output buffer and skips the string
            // entirely, which is the commoner case by far.
            //
            // Under autoescape that string is markup, as the reference's
            // macro return value is: the body escaped its own variables as it
            // rendered, so `{% set y = m() %}{{ y }}` and `m() ~ x` must not
            // escape it again.
            if (macroForCall(expr)) |macro_node| {
                var sub_out = OutputBuffer.init();
                defer sub_out.deinit();
                renderMacroInto(macro_node, expr, context, &sub_out);
                return renderedText(sub_out.result(), sub_out.state.autoescape);
            }

            // Priority 1.5: `obj.method(a, b)` in one step.
            //
            // The general path below evaluates the callee first, and for a
            // method that means an attribute lookup that BUILDS a bound method
            // object, which is then called once and thrown away. The profile
            // put 9,703 samples in that lookup with the mutex beneath it —
            // more than any other single site left on the render path.
            //
            // `PyObject_VectorcallMethod` is the C form of what the
            // interpreter's LOAD_METHOD does: resolve and call without
            // materialising the binding. Positional arguments only, and a
            // small fixed arity; anything else falls through unchanged.
            if (methodCallFast(expr, context)) |result| return result;

            // Priority 2: Python callable — evaluate callee, call with args/kwargs
            const callee = evalExpr(expr.left.?, context) orelse {
                // CALLING something that does not exist is an error, which is
                // not the same as merely naming it. `{{ x.get }}` on a string
                // is undefined and renders empty; `{{ x.get('k') }}` raises
                // `'str object' has no attribute 'get'` in Jinja. Returning
                // undefined here let a template take a branch on the result of
                // a call that could never have happened.
                //
                // Whether the callee is an ATTRIBUTE or a bare NAME does not
                // change that: `{{ nope() }}` raises in the reference too. The
                // rule was written for the attribute form because that is the
                // one a corpus template hit first.
                py.setError(
                    "UndefinedError: '{s}' is undefined",
                    .{if (expr.left.?.type == .getattr_expr)
                        expr.left.?.str_val
                    else if (expr.left.?.var_path.parts.len > 0)
                        expr.left.?.var_path.parts[0]
                    else
                        "value"},
                );
                abortRender();
                return null;
            };
            defer c.Py_DecRef(callee);
            // If callee is a dict with __call__ (e.g., recursive loop dict), extract the callable
            var actual_callee = callee;
            var owns_actual = false;
            if (py.isAnyDict(callee)) {
                if (dictGetOwned(callee, pynames.get(.__call__))) |call_fn| {
                    actual_callee = call_fn;
                    owns_actual = true;
                }
            }
            defer if (owns_actual) c.Py_DecRef(actual_callee);

            if (c.PyCallable_Check(actual_callee) != 0) {
                if (expr.call_args) |args| {
                    // The positional arguments go straight into a tuple sized
                    // from this call's own count, and the keywords into a
                    // dict. They went through a growable list whose append
                    // failure was ignored, so an argument the list could not
                    // take was left out of the call without a word.
                    var positional_count: usize = 0;
                    for (args) |arg| {
                        if (arg.type != .filter_kwarg) positional_count += 1;
                    }
                    // bounded: positional_count counts argument nodes the
                    // parser produced for this one call, so the template
                    // source bounds it.
                    const py_args = c.PyTuple_New(@intCast(positional_count)) orelse {
                        abortRender();
                        return null;
                    };
                    defer c.Py_DecRef(py_args);
                    var kwargs_dict: ?*c.PyObject = null;
                    defer if (kwargs_dict) |kd| c.Py_DecRef(kd);

                    var slot: usize = 0;
                    for (args) |arg| {
                        if (arg.type == .filter_kwarg) {
                            if (kwargs_dict == null) kwargs_dict = c.PyDict_New();
                            const kd = kwargs_dict orelse {
                                abortRender();
                                return null;
                            };
                            // A value that does not resolve is the UNDEFINED,
                            // not none. The two print the same and behave
                            // differently: `namespace(value=m.content if ...)`
                            // over a message with no content holds an
                            // undefined in the reference, and the template's
                            // own `value is not string` guard then sends it to
                            // `tojson`, which refuses it. Storing none made
                            // `tojson` emit `null` and the render continue.
                            const value_expr = arg.left orelse continue;
                            //
                            // Neither the value nor its key is replaced by
                            // something else when it cannot be made: a marker
                            // or key that failed to allocate ends the render,
                            // rather than passing none or leaving the keyword
                            // out of the call.
                            const evaluated = operandOrUndefined(value_expr, context) orelse {
                                abortRender();
                                return null;
                            };
                            defer c.Py_DecRef(evaluated);
                            const key = cachedName(arg.str_val) orelse {
                                abortRender();
                                return null;
                            };
                            if (c.PyDict_SetItem(kd, key, evaluated) != 0) {
                                abortRender();
                                return null;
                            }
                            continue;
                        }
                        // A positional value that does not resolve is the
                        // undefined too, for the reason above: none is a
                        // value the template never wrote.
                        const val = operandOrUndefined(arg, context) orelse {
                            abortRender();
                            return null;
                        };
                        // bounded: slot runs below positional_count, the size
                        // the tuple was made with; SetItem steals the reference.
                        _ = c.PyTuple_SetItem(py_args, @intCast(slot), val);
                        slot += 1;
                    }

                    const result = if (kwargs_dict) |kd|
                        c.PyObject_Call(actual_callee, py_args, kd)
                    else
                        c.PyObject_CallObject(actual_callee, py_args);
                    // A callable that raises is the template rejecting its
                    // input, not a name that failed to resolve. Keep the error
                    // and stop, rather than clearing it and rendering on.
                    if (result == null) abortRender();
                    return result;
                }
                const bare = c.PyObject_CallNoArgs(actual_callee);
                if (bare == null) abortRender();
                return bare;
            }
            return null;
        },
        .getattr_expr => {
            // Sandbox: block dangerous attribute access
            if (isSandboxBlocked(expr.str_val)) {
                py.setError("SecurityError: access to '{s}' is blocked in sandbox mode", .{expr.str_val});
                return null;
            }
            // Reading off an undefined raises, in every mode: `items[1:][9].x`
            // is an error in the reference, and an undefined here used to be
            // passed along as another one and render as nothing.
            const obj = evalExpr(expr.left.?, context) orelse return undefinedReceiver(expr.left.?, expr.str_val);
            defer c.Py_DecRef(obj);
            // The reference RAISES on this rather than yielding an undefined,
            // so the render stops here too — an undefined would be rendered as
            // nothing and the template would carry on with a hole in it.
            if (sandboxBlocksMutation(obj, expr.str_val)) {
                py.setError(
                    "SecurityError: access to attribute '{s}' of '{s}' object is unsafe.",
                    .{ expr.str_val, std.mem.span(c.Py_TYPE(obj).*.tp_name) },
                );
                abortRender();
                return null;
            }
            // The one lookup rule (`lookupAttr`): a miss is an undefined, any
            // other error the lookup raises is the render's.
            const found = lookupAttr(obj, expr.str_val);
            if (found == null and c.PyErr_Occurred() != null) abortRender();
            return found;
        },
        .subscript_expr => {
            const obj = evalExpr(expr.left.?, context) orelse return undefinedReceiver(expr.left.?, "an item");
            defer c.Py_DecRef(obj);
            // An undefined INDEX is a key nothing is stored under: `xs[nope]`
            // is an undefined, as `xs[Undefined]` is in the reference.
            const idx = evalExpr(expr.right.?, context) orelse {
                if (render_state.aborted or c.PyErr_Occurred() != null) {
                    abortRender();
                    return null;
                }
                const marker = undefinedMarker() orelse return null;
                defer c.Py_DecRef(marker);
                noteUndefined(obj, .{ .object = marker });
                return null;
            };
            defer c.Py_DecRef(idx);
            const found = lookupItem(obj, idx);
            if (found == null and c.PyErr_Occurred() != null) abortRender();
            return found;
        },
        .slice_expr => return evalSlice(expr, context),
        .literal_list => {
            const args = expr.call_args orelse return c.PyList_New(0);
            const list = py.newList(args.len) orelse return null;
            for (args, 0..) |item_expr, i| {
                // An element that does not resolve stays UNDEFINED inside the
                // container. None was a different value with different
                // answers: `{'k': missing} | tojson` serialised `null` where
                // the reference refuses the whole render, and a template
                // shipped a tool schema with a hole in it.
                const val = evalExpr(item_expr, context) orelse
                    (undefinedMarker() orelse py.pyNone());
                _ = c.PyList_SetItem(list, @intCast(i), val); // bounded: i indexes the list just sized from this same run (SetItem steals the ref)
            }
            return list;
        },
        .literal_tuple => {
            const args = expr.call_args orelse return c.PyTuple_New(0);
            // bounded: args.len is the element count the template parser produced for
            // this literal, exact in a Py_ssize_t for any length that fits in memory.
            const tuple = c.PyTuple_New(@intCast(args.len)) orelse return null;
            for (args, 0..) |item_expr, i| {
                // An element that does not resolve stays UNDEFINED inside the
                // container. None was a different value with different
                // answers: `{'k': missing} | tojson` serialised `null` where
                // the reference refuses the whole render, and a template
                // shipped a tool schema with a hole in it.
                const val = evalExpr(item_expr, context) orelse
                    (undefinedMarker() orelse py.pyNone());
                _ = c.PyTuple_SetItem(tuple, @intCast(i), val); // bounded: i indexes the tuple just sized from this same run (SetItem steals the ref)
            }
            return tuple;
        },
        .literal_dict => {
            // call_args stored as [k1, v1, k2, v2, ...]
            const args = expr.call_args orelse return c.PyDict_New();
            // Sized for what it is about to hold. A dictionary literal's size
            // is known at parse time, and growing into it rehashes every entry
            // already inserted — five times over for a large one. A
            // translation template opens with a 77-entry table of language
            // pairs, rebuilt on every render because a literal is not shared
            // in either engine, and that table was the whole reason it was the
            // first corpus template to render slower than the reference.
            // bounded: args.len is the parser-produced [k, v, ...] run for this literal,
            // so half of it is the pair count — exact in a Py_ssize_t.
            const dict = py._PyDict_NewPresized(@intCast(args.len / 2)) orelse return null;
            var di: usize = 0;
            while (di + 1 < args.len) : (di += 2) {
                const key = evalExpr(args[di], context) orelse continue;
                const val = evalExpr(args[di + 1], context) orelse
                    (undefinedMarker() orelse py.pyNone());
                _ = c.PyDict_SetItem(dict, key, val);
                c.Py_DecRef(key);
                c.Py_DecRef(val);
            }
            return dict;
        },
    }
}

fn evalTest(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    // `raw` keeps the ABSENCE, because three tests are questions about it:
    // `defined`, `undefined` and `none` ask whether the name resolved, not
    // what it resolved to. Every other test asks about the VALUE, and for
    // those an unresolved name presents the undefined value below.
    const raw = if (expr.left) |l| evalExpr(l, context) else null;
    defer if (raw) |v| c.Py_DecRef(v);

    // checked: `int_val` came from a bytecode cache file as well as from the
    // parser; a value that names no test is the unknown test, the same path a
    // name the parser did not recognise takes.
    const test_type: TestType = std.enums.fromInt(TestType, expr.int_val) orelse .unknown;

    // The ARITHMETIC tests refuse an undefined, because Jinja implements them
    // with arithmetic and arithmetic refuses one. Stated here, once, as the
    // policy it is — rather than as a branch inside each arm, which is how the
    // engine came to answer `false` to seven questions the reference declines
    // to answer at all.
    if (raw == null) switch (test_type) {
        .odd, .even, .divisibleby, .lt, .gt, .le, .ge => {
            return undefinedOperand();
        },
        else => {},
    };

    const substitute: ?*c.PyObject = if (raw == null) undefinedMarker() else null;
    defer if (substitute) |s| c.Py_DecRef(s);
    const val = raw orelse substitute;
    var result: bool = switch (test_type) {
        // `x is in seq` as a standalone test. The `select`/`reject` filters
        // carry their container differently, so this arm exists to keep the
        // switch exhaustive and to answer the direct form.
        .in_ => blk: {
            const v = val orelse break :blk false;
            const container = if (expr.right) |r| evalExpr(r, context) else null;
            defer if (container) |ctr| c.Py_DecRef(ctr);
            const ctr = container orelse break :blk false;
            const found = c.PySequence_Contains(ctr, v);
            if (found < 0) {
                // An undefined that refuses even `==` (strict) ends the
                // render; any other refusal is no.
                if (isUndefinedValue(v)) {
                    abortRender();
                    return null;
                }
                c.PyErr_Clear();
                break :blk false;
            }
            break :blk found == 1;
        },
        // These three read `raw`: they are questions about whether the name
        // resolved at all, which the substitute above deliberately hides.
        .defined => raw != null and !isUndefinedValue(raw.?),
        .undefined => raw == null or isUndefinedValue(raw.?),
        .none => raw != null and raw.? == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct)),
        // IDENTITY, not truthiness. Jinja asks `value is True` — so `0 is
        // false` is False there and `'' is false` is False, because neither is
        // the boolean. Testing truthiness answered yes to both, and to an
        // undefined as well.
        .true_ => val != null and val.? == @as(*c.PyObject, @ptrCast(&c._Py_TrueStruct)),
        .false_ => val != null and val.? == @as(*c.PyObject, @ptrCast(&c._Py_FalseStruct)),
        .string => val != null and c.PyUnicode_Check(val.?) != 0,
        .number, .integer => val != null and c.PyLong_Check(val.?) != 0,
        .float_ => val != null and c.PyFloat_Check(val.?) != 0,
        .boolean => val != null and c.PyBool_Check(val.?) != 0,
        .callable => val != null and c.PyCallable_Check(val.?) != 0,
        // An undefined value answers TRUE to both `sequence` and `iterable`:
        // it iterates, yielding nothing. `json_spec.type is iterable` guards
        // the union arm of a schema renderer, and answering false there sent
        // a `oneOf` parameter down the `Any` fallback instead.
        // Jinja asks only whether `len()` and `__getitem__` both work, which
        // makes a DICT a sequence. `PySequence_Check` says no for a dict, so
        // `content is sequence` skipped the parts loop for a message whose
        // content is a mapping — where the reference iterates its keys and
        // then raises on the first `key.get(...)`.
        .sequence => if (val) |v| blk: {
            // `len()` must work too: a strict undefined has the slots but
            // refuses its length, and the reference's `except Exception`
            // answers no.
            if (c.PyObject_Length(v) < 0) {
                c.PyErr_Clear();
                break :blk false;
            }
            break :blk c.PySequence_Check(v) != 0 or c.PyMapping_Check(v) != 0;
        } else true,
        .mapping => val != null and isMappingValue(val.?),
        .iterable => blk: {
            if (val) |v| {
                const it = c.PyObject_GetIter(v);
                if (it) |i| {
                    c.Py_DecRef(i);
                    break :blk true;
                }
                // Only a TypeError means "not iterable"; a strict undefined's
                // refusal is the render's error, as in the reference.
                if (isUndefinedValue(v)) {
                    abortRender();
                    return null;
                }
                c.PyErr_Clear();
                break :blk false;
            }
            break :blk true;
        },
        .odd => if (val) |v| (c.PyLong_Check(v) != 0 and @mod(c.PyLong_AsLong(v), 2) != 0) else false,
        .even => if (val) |v| (c.PyLong_Check(v) != 0 and @mod(c.PyLong_AsLong(v), 2) == 0) else false,
        // `str(value).isupper()`, as the reference asks it: a value is cased
        // by its text, a debug undefined by its description, and a strict
        // undefined refuses to be text.
        .upper => blk: {
            const raw_v = val orelse break :blk false;
            const v = softStr(raw_v) orelse {
                abortRender();
                return null;
            };
            defer c.Py_DecRef(v);
            const m = c.PyObject_CallMethodNoArgs(v, pynames.get(.isupper));
            const ok = m != null and c.PyObject_IsTrue(m) == 1;
            if (m) |mm| c.Py_DecRef(mm) else c.PyErr_Clear();
            break :blk ok;
        },
        .lower => blk: {
            const raw_v = val orelse break :blk false;
            const v = softStr(raw_v) orelse {
                abortRender();
                return null;
            };
            defer c.Py_DecRef(v);
            const m = c.PyObject_CallMethodNoArgs(v, pynames.get(.islower));
            const ok = m != null and c.PyObject_IsTrue(m) == 1;
            if (m) |mm| c.Py_DecRef(mm) else c.PyErr_Clear();
            break :blk ok;
        },
        .divisibleby => blk: {
            if (val) |v| {
                if (c.PyLong_Check(v) != 0) {
                    const num = c.PyLong_AsLong(v);
                    if (expr.right) |arg_expr| {
                        const arg = evalExpr(arg_expr, context);
                        if (arg) |a| {
                            defer c.Py_DecRef(a);
                            if (c.PyLong_Check(a) != 0) {
                                const divisor = c.PyLong_AsLong(a);
                                if (divisor != 0) break :blk @mod(num, divisor) == 0;
                            }
                        }
                    }
                }
            }
            break :blk false;
        },
        .sameas => blk: {
            if (expr.right) |arg_expr| {
                const arg = evalExpr(arg_expr, context);
                if (arg) |a| {
                    defer c.Py_DecRef(a);
                    if (val) |v| break :blk v == a;
                }
            }
            break :blk false;
        },
        .eq => evalTestComparison(val, expr.right, context, c.Py_EQ),
        .ne => evalTestComparison(val, expr.right, context, c.Py_NE),
        .gt => evalTestComparison(val, expr.right, context, c.Py_GT),
        .ge => evalTestComparison(val, expr.right, context, c.Py_GE),
        .lt => evalTestComparison(val, expr.right, context, c.Py_LT),
        .le => evalTestComparison(val, expr.right, context, c.Py_LE),
        .unknown => false,
    };

    if (expr.negate) result = !result;
    return if (result) py.pyTrue() else py.pyFalse();
}

/// Shared evaluator for comparison tests (eq, ne, gt, ge, lt, le).
/// Evaluates the test argument expression and applies PyObject_RichCompareBool.
fn evalTestComparison(val: ?*c.PyObject, arg_expr_opt: ?*Expr, context: *c.PyObject, op: c_int) bool {
    if (arg_expr_opt) |arg_expr| {
        const arg = evalExpr(arg_expr, context);
        if (arg) |a| {
            defer c.Py_DecRef(a);
            if (val) |v| return c.PyObject_RichCompareBool(v, a, op) == 1;
        }
    }
    return false;
}

// Legacy compat — IfBranch still uses condition VarPath + compare_op
// but we now parse conditions as expressions for and/or/not/is/in support

const ParsedCondition = struct {
    expr: ?*Expr,
};

fn parseCondition(cond_str: []const u8) ParseError!ParsedCondition {
    if (cond_str.len == 0) return .{ .expr = null };
    return .{ .expr = try parseExpr(cond_str) };
}

fn parseForBlock(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    // {% for item in items %} or {% for item in items|sort|reverse %}
    // Also: {% for x in [1,2,3] %}, {% for k,v in dict.items() %}
    // Also: {% for item in items recursive %}
    const content = tokens[pos.*].content;
    const in_pos = std.mem.find(u8, content, " in ") orelse return error.BadForSyntax;
    const var_name = try checkTargetList("for", content, content[4..in_pos], false); // skip "for "
    var iter_expr_str = std.mem.trim(u8, content[in_pos + 4 ..], " ");

    // Check for "recursive" keyword suffix
    var is_recursive = false;
    if (std.mem.endsWith(u8, iter_expr_str, " recursive")) {
        is_recursive = true;
        iter_expr_str = std.mem.trim(u8, iter_expr_str[0 .. iter_expr_str.len - 10], " ");
    }

    // Loop filter: `{% for k in d if k not in handled %}`. Split on the first
    // TOP-LEVEL " if " so an `if` inside a nested expression (a ternary in the
    // iterable, a dict literal) is not mistaken for the clause.
    var for_filter: ?*Expr = null;
    if (findTopLevelKeyword(iter_expr_str, " if ")) |if_pos| {
        const cond_str = std.mem.trim(u8, iter_expr_str[if_pos + 4 ..], " ");
        iter_expr_str = std.mem.trim(u8, iter_expr_str[0..if_pos], " ");
        if (cond_str.len > 0) {
            for_filter = try parseExpr(cond_str);
        }
    }

    // Parse iterable via expression parser (supports list literals, method calls, filters)
    const parsed = try parseExpressionFull(iter_expr_str);
    const is_simple = parsed.expr.type == .literal_var;
    // Take ownership of the path and drop the shell in the same step; leaving
    // it implicit leaked one Expr per compiled loop.
    const iter_path: VarPath =
        if (is_simple) takeVarPath(parsed.expr) else .{ .parts = &.{} };
    pos.* += 1;

    const for_body = try parseNodes(tokens, pos, &.{ "empty", "else", "endfor" });

    var for_empty: []CompiledNode = &.{};
    if (pos.* < tokens.len and tokens[pos.*].type == .tag and
        (std.mem.eql(u8, tokens[pos.*].content, "empty") or std.mem.eql(u8, tokens[pos.*].content, "else")))
    {
        pos.* += 1;
        for_empty = try parseNodes(tokens, pos, &.{"endfor"});
    }
    if (pos.* < tokens.len and tokens[pos.*].type == .tag and std.mem.eql(u8, tokens[pos.*].content, "endfor")) {
        pos.* += 1;
    }

    return .{
        .type = .for_block,
        .text = if (is_recursive) "recursive" else "",
        .var_path = .{ .parts = &.{} },
        .filters = parsed.filters,
        .if_branches = &.{},
        .for_var = try allocator.dupe(u8, var_name),
        .for_iter = iter_path,
        .for_iter_filters = &.{},
        .for_body = for_body,
        .for_empty = for_empty,
        .children = &.{},
        .block_name = "",
        .set_name = "",
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = if (is_simple) null else parsed.expr,
        .for_filter = for_filter,
        .loop_uses = scanLoopUsage(for_body, 0),
    };
}

fn parseBlockDef(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    const content = tokens[pos.*].content;
    var name = std.mem.trim(u8, content[6..], " "); // skip "block "
    // Check for "required" or "scoped" suffixes
    var is_required = false;
    var is_scoped = false;
    if (std.mem.endsWith(u8, name, " required")) {
        is_required = true;
        name = std.mem.trim(u8, name[0 .. name.len - 9], " ");
    }
    if (std.mem.endsWith(u8, name, " scoped")) {
        is_scoped = true;
        name = std.mem.trim(u8, name[0 .. name.len - 7], " ");
    }
    // Also check combined: "block name scoped required"
    if (std.mem.endsWith(u8, name, " required")) {
        is_required = true;
        name = std.mem.trim(u8, name[0 .. name.len - 9], " ");
    }
    if (std.mem.endsWith(u8, name, " scoped")) {
        is_scoped = true;
        name = std.mem.trim(u8, name[0 .. name.len - 7], " ");
    }
    // One name. `{% block a b %}` defined a block called `a b`, which no child
    // could override and no `{% endblock a %}` could close by name.
    if (!isTemplateName(name)) return refuseTag("block", "takes one name, then optionally `scoped` and `required`", content, name);
    pos.* += 1;
    const children = try parseNodes(tokens, pos, &.{"endblock"});
    if (pos.* < tokens.len) {
        // `{% endblock name %}` may repeat the block's name, and only its name.
        const end = tokens[pos.*].content;
        if (end.len > "endblock".len) {
            const end_name = std.mem.trim(u8, end["endblock".len..], " ");
            if (!std.mem.eql(u8, end_name, name)) {
                return refuseTag("endblock", "may repeat only the name of the block it closes", end, end_name);
            }
        }
        pos.* += 1; // skip endblock
    }

    // text="required" marks this block as required (must be overridden by child)
    // for_var="scoped" marks this block as scoped (captures surrounding context)
    return .{
        .type = .block_def,
        .text = if (is_required) "required" else "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = if (is_scoped) "scoped" else "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = children,
        .block_name = try allocator.dupe(u8, name),
        .set_name = "",
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = null,
    };
}

/// Parse Django output tags: {% static 'path' %}, {% url 'name' arg %}, {% csrf_token %}
/// These produce output like {{ expr|filter }} — treated as variable nodes.
fn parseDjangoOutputTag(content: []const u8) ParseError!CompiledNode {
    if (std.mem.eql(u8, content, "csrf_token")) {
        // {% csrf_token %} → looks up 'csrf_token' from context
        // When Django's context processor sets csrf_token, this renders it
        const parsed = try parseExpressionFull("csrf_token");
        return .{
            .type = .variable,
            .text = "",
            .var_path = if (parsed.expr.type == .literal_var) parsed.expr.var_path else .{ .parts = &.{} },
            .filters = &.{},
            .if_branches = &.{},
            .for_var = "",
            .for_iter = .{ .parts = &.{} },
            .for_iter_filters = &.{},
            .for_body = &.{},
            .for_empty = &.{},
            .children = &.{},
            .block_name = "",
            .set_name = "",
            .macro_params = &.{},
            .macro_args = &.{},
            .expr = if (parsed.expr.type == .literal_var) null else parsed.expr,
        };
    }

    // {% static 'path' %} or {% url 'name' arg1 arg2 %}
    const space_pos = std.mem.find(u8, content, " ") orelse return error.BadSetSyntax;
    const tag_name = content[0..space_pos];
    const arg_str = std.mem.trim(u8, content[space_pos + 1 ..], " ");

    // Build expression: arg_str|filter_name
    // e.g., {% static 'css/style.css' %} → 'css/style.css'|static
    // checked: the next line falls back to the argument text alone when the combined expression
    // does not fit, rather than parsing a shortened one - which would be a different
    // expression.
    var expr_buf: [512]u8 = undefined;
    // checked: bufPrint refuses rather than writing a prefix, and the catch on this line falls
    // back to the argument alone.
    const expr_str = std.mem.print(&expr_buf, "{s}|{s}", .{ arg_str, tag_name }) catch arg_str;

    const parsed = try parseExpressionFull(expr_str);
    const is_simple = parsed.expr.type == .literal_var;
    return .{
        .type = .variable,
        .text = "",
        .var_path = if (is_simple) parsed.expr.var_path else .{ .parts = &.{} },
        .filters = parsed.filters,
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = &.{},
        .block_name = "",
        .set_name = "",
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = if (is_simple) null else parsed.expr,
    };
}

fn parseSetVar(content: []const u8) ParseError!CompiledNode {
    // {% set name = expr %} — supports full expressions (math, concat, etc.)
    // Find '=' but skip '==' comparison
    var eq_pos: ?usize = null;
    var i: usize = 4; // skip "set "
    while (i < content.len) : (i += 1) {
        if (content[i] == '=' and (i + 1 >= content.len or content[i + 1] != '=') and (i == 0 or content[i - 1] != '!')) {
            eq_pos = i;
            break;
        }
    }
    const eqp = eq_pos orelse return error.BadSetSyntax;
    const name = try checkTargetList("set", content, content[4..eqp], true);
    const raw_value = std.mem.trim(u8, content[eqp + 1 ..], " ");

    // `{% set a, b = x, y %}` — several names take several values, and the
    // right-hand side is a TUPLE. Parenthesised so the expression parser reads
    // it as one; without that it parses `x`, stops at the comma, and `b` takes
    // the second CHARACTER of `x` rather than `y`.
    //
    // A single target never gets this treatment, so `{% set a = b %}` is
    // parsed exactly as before, and `{% set a, b = pair %}` is unchanged too:
    // wrapping a comma-free expression in brackets leaves it alone.
    const unpacking = std.mem.findScalar(u8, name, ',') != null;
    var paren_buf: ?[]u8 = null;
    defer if (paren_buf) |b| allocator.free(b);
    const expr_str = if (unpacking and std.mem.findScalar(u8, raw_value, ',') != null) blk: {
        const wrapped = try allocator.print("({s})", .{raw_value});
        paren_buf = wrapped;
        break :blk @as([]const u8, wrapped);
    } else raw_value;

    // Parse via expression parser (supports math, concat, etc.)
    const parsed = try parseExpressionFull(expr_str);
    const is_simple = parsed.expr.type == .literal_var;
    // Same ownership transfer as the for-loop iterable: keep the path, release
    // the Expr that carried it.
    const value_path: VarPath =
        if (is_simple) takeVarPath(parsed.expr) else .{ .parts = &.{} };
    return .{
        .type = .set_var,
        .text = "",
        .var_path = value_path,
        .filters = parsed.filters,
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = &.{},
        .block_name = "",
        .set_name = try allocator.dupe(u8, name),
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = if (is_simple) null else parsed.expr,
    };
}

// ── Statement-tag structure ──────────────────────────────────────────────────
//
// The statement tags are split on their keywords by text, and the pieces were
// read only as far as each tag needed: whatever followed was dropped. So
// `{% macro m(a) foo %}`, `{% call m() foo %}`, `{% include "x" foo %}` and
// `{% with y %}` compiled, and a binding whose value had a stray token in it
// (`{% with y = 1 2 %}`) was parsed only at RENDER, where the failure was
// swallowed and the name silently left unbound. The helpers below make every
// piece of a tag either a whole, checked unit or a refusal at compile time.
// Their messages name the tag kind and an offset into the tag, never the
// template's own text, which is any length.

/// The index of the quote that closes the string literal `text` starts with,
/// or null when `text` does not start with a quote or the string never closes.
fn closingQuote(text: []const u8) ?usize {
    if (text.len == 0 or (text[0] != '\'' and text[0] != '"')) return null;
    const quote = text[0];
    var i: usize = 1;
    while (i < text.len) : (i += 1) {
        if (text[i] == '\\') {
            i += 1;
            continue;
        }
        if (text[i] == quote) return i;
    }
    return null;
}

/// `with context` / `without context` at the end of an import: the
/// reference's context switch for the imported macros. This engine has no
/// such switch; the words are accepted as the reference spells them and read
/// no further, where they used to become part of the alias.
fn stripContextSuffix(rest: []const u8) []const u8 {
    for ([_][]const u8{ " without context", " with context" }) |suffix| {
        if (std.mem.endsWith(u8, rest, suffix)) return std.mem.trim(u8, rest[0 .. rest.len - suffix.len], " ");
    }
    return rest;
}

/// The index of the `)` that closes the `(` at `open`, outside strings.
fn matchingParen(text: []const u8, open: usize) ?usize {
    var depth: usize = 0;
    var quote: u8 = 0;
    var i = open;
    while (i < text.len) : (i += 1) {
        const ch = text[i];
        if (quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        switch (ch) {
            '\'', '"' => quote = ch,
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => {
                depth -|= 1;
                if (depth == 0) return if (ch == ')') i else null;
            },
            else => {},
        }
    }
    return null;
}

/// Whether `text` is exactly one string literal, closed at its last byte.
fn isSingleStringLiteral(text: []const u8) bool {
    const close = closingQuote(text) orelse return false;
    return close + 1 == text.len;
}

/// Where `sub` starts inside `whole` — `sub` is always a slice of it.
fn offsetIn(whole: []const u8, sub: []const u8) usize {
    return @intFromPtr(sub.ptr) - @intFromPtr(whole.ptr);
}

/// A name a tag can bind or define: the lexer's name rule, whole.
fn isTemplateName(s: []const u8) bool {
    if (s.len == 0 or !isNameStart(s[0])) return false;
    for (s[1..]) |ch| {
        if (!isNameChar(ch)) return false;
    }
    return true;
}

/// The name a statement tag starts with: its text up to the first space,
/// tab, line break or parenthesis.
fn tagNameOf(content: []const u8) []const u8 {
    const end = std.mem.findAny(u8, content, " \t\r\n(") orelse content.len;
    return content[0..end];
}

/// Is this tag's name exactly `name`? `filter` must not match `filterx`.
fn isTagNamed(content: []const u8, comptime name: []const u8) bool {
    return std.mem.eql(u8, tagNameOf(content), name);
}

/// The widest tag name a refusal quotes. A name is template text of any
/// length, and the message is formatted into a fixed buffer that refuses what
/// does not fit — so a long one is quoted by its first bytes rather than
/// turning the refusal into "internal error".
const REFUSED_NAME_MAX: usize = 64;

/// `text` cut to at most `max` bytes without splitting a UTF-8 sequence, so
/// the message stays valid UTF-8 for CPython to decode.
fn quotablePrefix(text: []const u8, max: usize) []const u8 {
    if (text.len <= max) return text;
    var cut = max;
    while (cut > 0 and (text[cut] & 0xC0) == 0x80) cut -= 1;
    return text[0..cut];
}

/// The statement tags this engine reads, by name. A tag that carries one of
/// these names but reached the refusal was written in a form no branch of
/// `parseNodes` accepts (`{% block %}` with no name, `{% for %}` alone).
const KNOWN_TAG_NAMES = [_][]const u8{
    "if",   "for",     "block",      "set", "macro", "call",   "with", "extends", "import",
    "from", "include", "autoescape", "do",  "trans", "static", "url",  "raw",     "filter",
};

/// Tags the reference defines that this engine does not implement. Refused
/// by name so the message says "not supported" rather than "unknown".
const UNSUPPORTED_TAG_NAMES = [_][]const u8{ "print", "pluralize" };

/// Refuse a statement tag no branch of `parseNodes` reads, naming it and
/// where it sits in the template.
fn refuseUnknownTag(tok: Token, end_tags: []const []const u8) ParseError {
    const name = tagNameOf(tok.content);
    const quoted = quotablePrefix(if (name.len > 0) name else tok.content, REFUSED_NAME_MAX);
    for (UNSUPPORTED_TAG_NAMES) |unsupported| {
        if (std.mem.eql(u8, name, unsupported)) {
            py.setError(
                "TemplateSyntaxError: the '{s}' tag is not supported by this engine (at offset {d} of the template)",
                .{ quoted, tok.offset },
            );
            return error.BadSyntax;
        }
    }
    if (std.mem.eql(u8, name, "raw")) {
        // The tokenizer turns `{% raw %}...{% endraw %}` into text before the
        // parser runs; a `raw` that arrives here had no `{% endraw %}` it
        // could find.
        py.setError(
            "TemplateSyntaxError: the 'raw' tag at offset {d} of the template has no matching '{{% endraw %}}'",
            .{tok.offset},
        );
        return error.BadSyntax;
    }
    for (KNOWN_TAG_NAMES) |known| {
        if (std.mem.eql(u8, name, known)) {
            py.setError(
                "TemplateSyntaxError: the '{s}' tag at offset {d} of the template is incomplete",
                .{ quoted, tok.offset },
            );
            return error.BadSyntax;
        }
    }
    if (end_tags.len > 0) {
        py.setError(
            "TemplateSyntaxError: Encountered unknown tag '{s}' at offset {d} of the template (the innermost open block expects '{s}')",
            .{ quoted, tok.offset, end_tags[end_tags.len - 1] },
        );
    } else {
        py.setError(
            "TemplateSyntaxError: Encountered unknown tag '{s}' at offset {d} of the template",
            .{ quoted, tok.offset },
        );
    }
    return error.BadSyntax;
}

/// Refuse a piece of a tag the grammar does not allow there.
fn refuseTag(comptime tag: []const u8, comptime what: []const u8, content: []const u8, at: []const u8) ParseError {
    py.setError(
        "TemplateSyntaxError: the '" ++ tag ++ "' tag " ++ what ++ " (at offset {d} of the tag)",
        .{offsetIn(content, at)},
    );
    return error.BadSyntax;
}

/// Parse `text` as one whole expression and discard the tree: the check for
/// a piece of a tag that is kept as TEXT and parsed again where it is used.
fn checkExpressionText(text: []const u8) ParseError!void {
    const parsed = try parseExpressionFull(text);
    parsed.expr.deinit();
    allocator.destroy(parsed.expr);
    freeFilters(parsed.filters);
}

/// Split `text` at its commas that are outside brackets and string literals.
fn splitTopLevelCommas(text: []const u8) ParseError![][]const u8 {
    var pieces: std.ArrayList([]const u8) = .empty;
    errdefer pieces.deinit(allocator);
    var depth: usize = 0;
    var quote: u8 = 0;
    var piece_start: usize = 0;
    var i: usize = 0;
    while (i < text.len) : (i += 1) {
        const ch = text[i];
        if (quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        switch (ch) {
            '\'', '"' => quote = ch,
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => depth -|= 1,
            ',' => if (depth == 0) {
                try pieces.append(allocator, text[piece_start..i]);
                piece_start = i + 1;
            },
            else => {},
        }
    }
    try pieces.append(allocator, text[piece_start..]);
    return pieces.toOwnedSlice(allocator);
}

/// The `=` of a `name = value` piece: the first one outside brackets and
/// strings that is not part of `==`, `!=`, `<=` or `>=`.
fn findBindingAssign(piece: []const u8) ?usize {
    var depth: usize = 0;
    var quote: u8 = 0;
    var i: usize = 0;
    while (i < piece.len) : (i += 1) {
        const ch = piece[i];
        if (quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        switch (ch) {
            '\'', '"' => quote = ch,
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => depth -|= 1,
            '=' => {
                if (depth != 0) continue;
                const next_is_eq = i + 1 < piece.len and piece[i + 1] == '=';
                const prev = if (i > 0) piece[i - 1] else 0;
                if (!next_is_eq and prev != '=' and prev != '!' and prev != '<' and prev != '>') return i;
                if (next_is_eq) i += 1;
            },
            else => {},
        }
    }
    return null;
}

/// `name = expr, name = expr` — the bindings of `with`, `include … with` and
/// `trans`. Every piece must be a name, an `=` and a whole expression; a piece
/// with no `=` was skipped, and a value was only parsed at render, where a
/// failure left the name unbound without a word.
fn parseBindingList(comptime tag: []const u8, content: []const u8, text: []const u8) ParseError![]MacroParam {
    var params: std.ArrayList(MacroParam) = .empty;
    if (std.mem.trim(u8, text, " ").len == 0) return &.{};
    const pieces = try splitTopLevelCommas(text);
    defer allocator.free(pieces);
    for (pieces) |raw| {
        const binding = std.mem.trim(u8, raw, " ");
        if (binding.len == 0) return refuseTag(tag, "has an empty binding", content, raw);
        const eqp = findBindingAssign(binding) orelse
            return refuseTag(tag, "binding needs `name = value`", content, binding);
        const name = std.mem.trim(u8, binding[0..eqp], " ");
        if (!isTemplateName(name)) return refuseTag(tag, "can only bind a name", content, binding);
        const val = std.mem.trim(u8, binding[eqp + 1 ..], " ");
        if (val.len == 0) return refuseTag(tag, "binding has no value", content, binding);
        try checkExpressionText(val);
        try params.append(allocator, .{
            .name = try allocator.dupe(u8, name),
            .default_val = try allocator.dupe(u8, val),
        });
    }
    return try params.toOwnedSlice(allocator);
}

/// The names a `for` or `set` binds: `a`, `a, b`, `(a, b)`, and for `set`
/// a namespace attribute `ns.x`. Returns the list without its parentheses.
fn checkTargetList(comptime tag: []const u8, content: []const u8, raw: []const u8, allow_attr: bool) ParseError![]const u8 {
    var targets = std.mem.trim(u8, raw, " ");
    if (targets.len >= 2 and targets[0] == '(' and targets[targets.len - 1] == ')') {
        targets = std.mem.trim(u8, targets[1 .. targets.len - 1], " ");
    }
    if (targets.len == 0) return refuseTag(tag, "needs a name to bind", content, raw);
    var it = std.mem.splitScalar(u8, targets, ',');
    var index: usize = 0;
    while (it.next()) |part_raw| : (index += 1) {
        const part = std.mem.trim(u8, part_raw, " ");
        if (part.len == 0) return refuseTag(tag, "has an empty name in its target list", content, part_raw);
        if (isTemplateName(part)) continue;
        if (allow_attr) {
            if (std.mem.findScalar(u8, part, '.')) |dot| {
                if (isTemplateName(part[0..dot]) and isTemplateName(part[dot + 1 ..])) continue;
            }
        }
        return refuseTag(tag, "can only bind names", content, part);
    }
    return targets;
}

/// Parse {% macro name(param1, param2='default') %}body{% endmacro %}
fn parseMacroDef(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    const content = tokens[pos.*].content; // "macro name(param1, param2='default')"
    const macro_start = 6; // skip "macro "
    const paren_pos = std.mem.find(u8, content[macro_start..], "(") orelse {
        // No parens — just name
        const bare = std.mem.trim(u8, content[macro_start..], " ");
        if (!isTemplateName(bare)) return refuseTag("macro", "takes a name and a parameter list", content, bare);
        pos.* += 1;
        const body = try parseNodes(tokens, pos, &.{"endmacro"});
        if (pos.* < tokens.len) pos.* += 1;
        var bare_node = makeNode(.macro_def, try allocator.dupe(u8, bare), body, &.{});
        bare_node.macro_specials = macroSpecialsOf(body, 0);
        return bare_node;
    };
    const after = content[macro_start..];
    const name = std.mem.trim(u8, after[0..paren_pos], " ");
    if (!isTemplateName(name)) return refuseTag("macro", "takes a name and a parameter list", content, after[0..paren_pos]);
    // The list ends at ITS closing parenthesis, not the first one: a default
    // may be a call (`a=f(1)`), and a list, a dict or a string may hold a
    // comma, so both the end and the separators are found outside brackets
    // and strings. Splitting on every comma made `a=[1, 2]` a default of `[1`
    // and a parameter called `2]`.
    const close = matchingParen(after, paren_pos) orelse
        return refuseTag("macro", "parameter list is never closed", content, after[paren_pos..]);
    const trailing = std.mem.trim(u8, after[close + 1 ..], " ");
    if (trailing.len > 0) return refuseTag("macro", "takes nothing after its parameter list", content, trailing);
    const params_str = after[paren_pos + 1 .. close];

    var params: std.ArrayList(MacroParam) = .empty;
    if (std.mem.trim(u8, params_str, " ").len > 0) {
        const pieces = try splitTopLevelCommas(params_str);
        defer allocator.free(pieces);
        for (pieces, 0..) |raw_param, index| {
            const trimmed = std.mem.trim(u8, raw_param, " ");
            if (trimmed.len == 0) {
                if (index + 1 == pieces.len and index > 0) continue; // a trailing comma
                return refuseTag("macro", "has an empty parameter", content, raw_param);
            }
            if (findBindingAssign(trimmed)) |eq| {
                const pname = std.mem.trim(u8, trimmed[0..eq], " ");
                const default = std.mem.trim(u8, trimmed[eq + 1 ..], " ");
                if (!isTemplateName(pname)) return refuseTag("macro", "parameter must be a name", content, trimmed);
                if (default.len == 0) return refuseTag("macro", "parameter default is empty", content, trimmed);
                // Checked whole now; kept as text (quotes intact) for
                // resolveArgValue, which reads it where the macro is called.
                try checkExpressionText(default);
                try params.append(allocator, .{
                    .name = try allocator.dupe(u8, pname),
                    .default_val = try allocator.dupe(u8, default),
                });
            } else {
                if (!isTemplateName(trimmed)) return refuseTag("macro", "parameter must be a name", content, trimmed);
                try params.append(allocator, .{
                    .name = try allocator.dupe(u8, trimmed),
                    .default_val = null,
                });
            }
        }
    }

    pos.* += 1;
    const body = try parseNodes(tokens, pos, &.{"endmacro"});
    if (pos.* < tokens.len) pos.* += 1; // skip endmacro

    return .{
        .type = .macro_def,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = body,
        .block_name = try allocator.dupe(u8, name),
        .set_name = "",
        .macro_params = try params.toOwnedSlice(allocator),
        .macro_args = &.{},
        .expr = null,
        .macro_specials = macroSpecialsOf(body, 0),
    };
}

/// Parse {% call(item) macro_name(args) %}body{% endcall %}
fn parseCallBlock(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    // For now, parse as simplified: {% call macro_name(args) %}body{% endcall %}
    const content = tokens[pos.*].content;
    const call_start: usize = if (std.mem.startsWith(u8, content, "call ")) 5 else 4;
    const call_expr = std.mem.trim(u8, content[call_start..], " ");

    // `{% call(params) m() %}` — parameters for `caller(...)` — is not
    // supported: it used to become a call of a macro with an empty name, which
    // rendered nothing.
    if (call_expr.len > 0 and call_expr[0] == '(') {
        return refuseTag("call", "does not support caller parameters", content, call_expr);
    }
    const paren = std.mem.find(u8, call_expr, "(") orelse
        return refuseTag("call", "needs a macro call `name(arguments)`", content, call_expr);
    const name = std.mem.trim(u8, call_expr[0..paren], " ");
    var name_parts = std.mem.splitScalar(u8, name, '.');
    while (name_parts.next()) |part| {
        if (!isTemplateName(part)) return refuseTag("call", "needs a macro call `name(arguments)`", content, call_expr[0..paren]);
    }
    // The call ends at ITS closing parenthesis; what followed the LAST `)` in
    // the tag used to be dropped (`{% call m() foo %}`), and the arguments
    // were split on every comma, inside brackets and strings too.
    const close = matchingParen(call_expr, paren) orelse
        return refuseTag("call", "argument list is never closed", content, call_expr[paren..]);
    const trailing = std.mem.trim(u8, call_expr[close + 1 ..], " ");
    if (trailing.len > 0) return refuseTag("call", "takes nothing after its macro call", content, trailing);

    var args_list: std.ArrayList([]const u8) = .empty;
    const args_str = call_expr[paren + 1 .. close];
    if (std.mem.trim(u8, args_str, " ").len > 0) {
        const pieces = try splitTopLevelCommas(args_str);
        defer allocator.free(pieces);
        for (pieces, 0..) |a, index| {
            const trimmed = std.mem.trim(u8, a, " ");
            if (trimmed.len == 0) {
                if (index + 1 == pieces.len and index > 0) continue; // a trailing comma
                return refuseTag("call", "has an empty argument", content, a);
            }
            if (findBindingAssign(trimmed)) |eq| {
                const kw = std.mem.trim(u8, trimmed[0..eq], " ");
                if (!isTemplateName(kw)) return refuseTag("call", "keyword argument must be a name", content, trimmed);
                try checkExpressionText(std.mem.trim(u8, trimmed[eq + 1 ..], " "));
            } else {
                try checkExpressionText(trimmed);
            }
            try args_list.append(allocator, try allocator.dupe(u8, trimmed));
        }
    }

    pos.* += 1;
    const body = try parseNodes(tokens, pos, &.{"endcall"});
    if (pos.* < tokens.len) pos.* += 1;

    return .{
        .type = .call_block,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = body,
        .block_name = try allocator.dupe(u8, name),
        .set_name = "",
        .macro_params = &.{},
        .macro_args = try args_list.toOwnedSlice(allocator),
        .expr = null,
    };
}

/// Parse "with key=expr, key2=expr2" bindings from an include tag.
/// Finds " with " after the template path (respecting quotes), extracts bindings,
/// and modifies include_raw to contain only the template path portion.
/// Returns empty slice if no bindings found.
fn parseIncludeBindings(include_raw: *[]const u8) ParseError![]MacroParam {
    const raw = include_raw.*;
    // Find " with " that's outside quotes, after the template path
    var in_quote: u8 = 0;
    var bracket_depth: i32 = 0;
    var with_pos: ?usize = null;
    var i: usize = 0;
    while (i < raw.len) : (i += 1) {
        const ch = raw[i];
        if (in_quote != 0) {
            if (ch == in_quote) in_quote = 0;
            continue;
        }
        if (ch == '\'' or ch == '"') {
            in_quote = ch;
            continue;
        }
        if (ch == '(' or ch == '[' or ch == '{') {
            bracket_depth += 1;
            continue;
        }
        if (ch == ')' or ch == ']' or ch == '}') {
            bracket_depth -= 1;
            continue;
        }
        // Look for " with " at top level
        if (ch == ' ' and bracket_depth == 0 and i + 6 <= raw.len) {
            if (std.mem.eql(u8, raw[i .. i + 6], " with ")) {
                // Check if what follows contains '=' (bindings) vs just "context"
                const after_with = std.mem.trim(u8, raw[i + 6 ..], " ");
                if (std.mem.eql(u8, after_with, "context")) {
                    // "with context" — not bindings, handled by caller
                    return &.{};
                }
                with_pos = i;
                break;
            }
        }
    }

    const wp = with_pos orelse return &.{};
    const bindings_str = std.mem.trim(u8, raw[wp + 6 ..], " ");
    include_raw.* = std.mem.trim(u8, raw[0..wp], " ");

    return parseBindingList("include", raw, bindings_str);
}

/// Parse comma-separated name=value bindings for {% trans name=expr, ... %}.
/// Same logic as the binding portion of parseWithBlock.
fn parseTransBindings(content: []const u8, bindings_str: []const u8) ParseError![]MacroParam {
    return parseBindingList("trans", content, bindings_str);
}

/// Parse {% with x=expr, y=expr %}body{% endwith %}
/// Stores variable bindings as macro_params (name=default_val pairs)
/// and body as children.
fn parseWithBlock(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    const content = tokens[pos.*].content;
    // Extract bindings: "with x=1, y='hello'"
    const bindings_str = if (content.len > 5) content[5..] else ""; // skip "with "
    pos.* += 1;

    const params = try parseBindingList("with", content, bindings_str);

    const body = try parseNodes(tokens, pos, &.{"endwith"});
    if (pos.* < tokens.len) pos.* += 1; // skip endwith

    return .{
        .type = .with_block,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = body,
        .block_name = "",
        .set_name = "",
        .macro_params = params,
        .macro_args = &.{},
        .expr = null,
    };
}

fn makeNode(t: NodeType, name: []const u8, children: []CompiledNode, params: []MacroParam) CompiledNode {
    return .{
        .type = t,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = children,
        .block_name = name,
        .set_name = "",
        .macro_params = params,
        .macro_args = &.{},
        .expr = null,
    };
}

// ── Compilation entry point ──────────────────────────────────────────────────

/// Recursively walk node tree and index all block_def nodes by name → pointer.
/// This finds blocks nested inside for-loops, if-blocks, with-blocks, etc.
fn indexBlocksRecursive(nodes: []CompiledNode, blocks: *std.StringHashMapUnmanaged(*CompiledNode)) !void {
    for (nodes) |*node| {
        if (node.type == .block_def and node.block_name.len > 0) {
            try blocks.put(allocator, node.block_name, node);
        }
        // Recurse into child structures
        if (node.children.len > 0) try indexBlocksRecursive(node.children, blocks);
        if (node.for_body.len > 0) try indexBlocksRecursive(node.for_body, blocks);
        if (node.for_empty.len > 0) try indexBlocksRecursive(node.for_empty, blocks);
        for (node.if_branches) |*branch| {
            if (branch.body.len > 0) try indexBlocksRecursive(branch.body, blocks);
        }
    }
}

/// Drop the ONE trailing newline a text file ends with, as Jinja does.
///
/// `keep_trailing_newline` defaults to false in the reference, and the strip
/// happens to the SOURCE before lexing — exactly one newline, not all of them,
/// so a template deliberately ending in a blank line keeps the blank line and
/// loses only the file's own terminator.
///
/// Every template stored in a file has that terminator, so without this every
/// one of them rendered a newline the reference does not. It stayed invisible
/// while the corpus happened to end its templates with block tags, whose
/// newline `trim_blocks` already swallows; a template ending with `{{ ... }}`
/// or with plain text has no such luck.
fn stripTrailingNewline(source: []const u8) []const u8 {
    if (source.len == 0 or source[source.len - 1] != '\n') return source;
    const without_lf = source[0 .. source.len - 1];
    if (without_lf.len > 0 and without_lf[without_lf.len - 1] == '\r') {
        return without_lf[0 .. without_lf.len - 1];
    }
    return without_lf;
}

pub fn compile(source: []const u8, path: []const u8) (ParseError || error{TokenizeError})!*CompiledTemplate {
    return compileAs(source, path, .template);
}

fn compileAs(source: []const u8, path: []const u8, kind: CompileKind) (ParseError || error{TokenizeError})!*CompiledTemplate {
    // Join this thread's compile chain. The outermost compile starts the
    // expansion count; every nested one — a template loaded by an include,
    // an extends or an import — is held to the nesting and size bounds
    // BEFORE it is tokenized, so a chain that would run away is refused at
    // the first template past the bound rather than after it has been built.
    const outer = compile_top;
    if (outer) |o| {
        if (o.nesting + 1 > MAX_COMPILE_NESTING) {
            py.setError(
                "TemplateSyntaxError: loading \"{s}\" nests static include/extends/import tags more than {d} templates deep",
                .{ quotablePrefix(path, REFUSED_NAME_MAX), MAX_COMPILE_NESTING },
            );
            return error.IncludeRefused;
        }
        const ceiling = render_state.limits.max_include_expansion;
        if (source.len > ceiling or compile_expanded > ceiling - source.len) {
            py.setError(
                "TemplateSyntaxError: loading \"{s}\" brings more than TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES ({d}) of included template source into one compile",
                .{ quotablePrefix(path, REFUSED_NAME_MAX), ceiling },
            );
            return error.IncludeRefused;
        }
        compile_expanded += source.len;
    } else {
        compile_expanded = 0;
    }
    const frame = CompileFrame{
        .path = path,
        .kind = kind,
        .nesting = if (outer) |o| o.nesting + 1 else 0,
        .parent = outer,
    };
    compile_top = &frame;
    defer compile_top = outer;

    // Take an arena for this compile, unless one is already active — an
    // enclosing compile is mid-flight (extends, import, include) and its
    // arena is the one everything belongs to. Only the outermost call owns
    // the arena and hands it to the template it returns.
    const owns_arena = active_arena == null;
    if (owns_arena) {
        active_arena = arenaTake() orelse return error.OutOfMemory;
    }
    const my_arena = active_arena;
    errdefer if (owns_arena) {
        active_arena = null;
        if (my_arena) |a| arenaGive(a);
    };
    defer if (owns_arena) {
        active_arena = null;
    };

    // Save thread-local directive state (for recursive compile calls via extends/import)
    const saved_extends = extends_parent_path;
    const saved_dynamic_extends = extends_dynamic_expr;
    const saved_imports = import_directives;
    const saved_from_imports = from_import_directives;

    // Reset for this compilation
    extends_parent_path = null;
    extends_dynamic_expr = null;
    import_directives = .empty;
    from_import_directives = .empty;

    // Restore on exit (needed if we return early due to extends)
    defer {
        extends_parent_path = saved_extends;
        extends_dynamic_expr = saved_dynamic_extends;
        import_directives = saved_imports;
        from_import_directives = saved_from_imports;
    }

    var tokens = try tokenize(stripTrailingNewline(source));
    defer {
        for (tokens.items) |*t| allocator.free(t.content);
        tokens.deinit(allocator);
    }

    var pos: usize = 0;
    var nodes = try parseNodes(tokens.items, &pos, &.{});

    // ── Handle {% extends "parent.html" %} ──────────────────────────
    // If child extends a parent, load parent via Python loader, compile it,
    // and merge: use parent's node tree with child's blocks overriding parent's.
    if (extends_parent_path) |parent_path| {
        defer {
            allocator.free(parent_path);
            extends_parent_path = null;
        }

        const loader = template_loader orelse {
            py.setError("Template uses {s} extends \"{s}{s} but no template loader is configured", .{ "%", parent_path, "%" });
            return error.BadSyntax;
        };
        // A parent already on the way here is an extends cycle — `a` extends
        // `b` extends `a`, or a template that extends itself. Refused before
        // loading: there is no parent at the end of that chain to merge into.
        if (compileFrameFor(parent_path) != null) return refuseCompileCycle("extends", parent_path);
        // The child's blocks are what this compile contributes, and the child
        // never reaches the include pass below — it returns the merged parent
        // from inside this branch. Without resolving them here, a static
        // `{% include %}` in an overriding block moved into the parent with no
        // children and rendered nothing. Resolved while this template is still
        // the innermost on the compile chain, so an include of the child
        // itself from one of its blocks is recognised as recursive. Only the
        // top-level blocks: everything else in a child is never rendered.
        for (nodes) |*cnode| {
            if (cnode.type == .block_def) try resolveIncludes(cnode.children, loader);
        }
        {
            // Call Python loader: loader(parent_path) → source string
            const py_path = py.newString(parent_path) orelse return error.OutOfMemory;
            defer c.Py_DecRef(py_path);
            const py_args = c.PyTuple_Pack(1, py_path) orelse return error.OutOfMemory;
            defer c.Py_DecRef(py_args);
            // A parent that cannot be brought in is refused by name. It was
            // once cleared and the child compiled as a template of its own:
            // the page rendered as its blocks' bare text with no layout
            // around it, and nothing said why.
            const parent_source_obj = c.PyObject_CallObject(loader, py_args) orelse
                return refuseLoad("extends", parent_path, "could not be loaded", null);
            {
                defer c.Py_DecRef(parent_source_obj);

                if (c.PyUnicode_Check(parent_source_obj) == 0) return refuseLoadedNotStr("extends", parent_path, parent_source_obj);
                {
                    const parent_src = c.PyUnicode_AsUTF8(parent_source_obj) orelse
                        return refuseLoad("extends", parent_path, "is not encodable as UTF-8", null);
                    {
                        const parent_source = std.mem.span(parent_src);

                        // Compile parent template (recursive — handles nested extends)
                        const parent_tmpl = compileAs(parent_source, parent_path, .extends_parent) catch |err| {
                            if (err == error.IncludeRefused) return error.IncludeRefused;
                            return refuseLoad("extends", parent_path, "does not compile", err);
                        };

                        // Collect child's block definitions
                        var child_blocks: std.StringHashMapUnmanaged(usize) = .{};
                        for (nodes, 0..) |node, i| {
                            if (node.type == .block_def and node.block_name.len > 0) {
                                try child_blocks.put(allocator, node.block_name, i);
                            }
                        }

                        // Override parent blocks with child blocks, preserving parent content for super()
                        var iter = child_blocks.iterator();
                        while (iter.next()) |entry| {
                            const block_name = entry.key_ptr.*;
                            const child_idx = entry.value_ptr.*;

                            if (parent_tmpl.blocks.get(block_name)) |parent_node| {
                                const child_node = &nodes[child_idx];

                                // Clone parent's current children into super_children
                                parent_node.super_children = deepCloneNodes(parent_node.children);

                                // Transfer child's children to parent block
                                parent_node.children = child_node.children;
                            }
                        }
                        // The blocks the child's overrides define inside
                        // themselves now live in the merged tree, so they are
                        // indexed there. The merged template is what a template
                        // extending THIS one merges into, and a block it
                        // overrides that this one introduced (a middle layout's
                        // `{% block inner %}` inside its `{% block body %}`)
                        // was otherwise found nowhere and silently dropped.
                        // Done after every transfer, so each name points at
                        // the node that renders.
                        var reindex = child_blocks.iterator();
                        while (reindex.next()) |entry| {
                            if (parent_tmpl.blocks.get(entry.key_ptr.*)) |merged| {
                                try indexBlocksRecursive(merged.children, &parent_tmpl.blocks);
                            }
                        }

                        // Validate required blocks — iterate parent block registry
                        var block_iter = parent_tmpl.blocks.iterator();
                        while (block_iter.next()) |bentry| {
                            const pnode = bentry.value_ptr.*;
                            if (std.mem.eql(u8, pnode.text, "required")) {
                                if (!child_blocks.contains(bentry.key_ptr.*)) {
                                    py.setError("Required block '{s}' not overridden in child template", .{bentry.key_ptr.*});
                                    return error.BadSyntax;
                                }
                            }
                        }

                        // Also copy child macros into parent
                        for (nodes) |node| {
                            if (node.type == .macro_def and node.block_name.len > 0) {
                                try parent_tmpl.macros.put(allocator, node.block_name, parent_tmpl.nodes.len); // TODO: proper index
                            }
                        }

                        // Free child nodes that were NOT transferred to parent.
                        // Block_def children were moved to parent — null them to prevent double-free.
                        for (nodes) |*cnode| {
                            if (cnode.type == .block_def) {
                                // Children transferred to parent — don't free them here
                                cnode.children = &.{};
                            }
                        }
                        // The child's own node array is not freed here: it came
                        // out of this compile's arena and goes away with it.

                        // The parent template IS the result (with overridden
                        // blocks). It was compiled by a nested call, so it
                        // holds no arena; if this call owns one, ownership
                        // moves to the template being returned.
                        if (owns_arena) parent_tmpl.arena = my_arena;
                        // The merged template renders as THIS one, so it
                        // carries this one's path: a recursive include of the
                        // child, reached from inside the parent's layout,
                        // finds the render of this template by that name.
                        const own_path = try allocator.dupe(u8, path);
                        allocator.free(parent_tmpl.source_path);
                        parent_tmpl.source_path = own_path;
                        return parent_tmpl;
                    }
                }
            }
        }
    }

    // ── Handle dynamic {% extends variable %} ──────────────────────────
    // Expression stored for render-time resolution. The child's nodes (including
    // block definitions) are preserved on the CompiledTemplate for block merging
    // at render time when the parent path is known.
    const dyn_ext_expr = extends_dynamic_expr;
    extends_dynamic_expr = null;

    // ── Handle {% import %} and {% from %} ──────────────────────────
    // Track extra macros added from imports (stored after initial build)
    var extra_macros: std.StringHashMapUnmanaged(usize) = .{};

    // An import that cannot be brought in is refused by name (`loadImport`);
    // it was once skipped, and every call to a macro it should have provided
    // rendered as nothing.
    {
        for (import_directives.items) |directive| {
            {
                {
                    {
                        const imported = try loadImport(directive.path);
                        defer {
                            // Fully free imported template — we deep-clone what we need
                            imported.deinit();
                            allocator.destroy(imported);
                        }
                        // Deep-clone imported macros with alias prefix: "m.macro_name"
                        var macro_iter = imported.macros.iterator();
                        while (macro_iter.next()) |entry| {
                            const prefixed = allocator.print("{s}.{s}", .{ directive.alias, entry.key_ptr.* }) catch continue;
                            const macro_idx = entry.value_ptr.*;
                            if (macro_idx < imported.nodes.len) {
                                // Deep-clone the macro node so we fully own it
                                const cloned_slice = deepCloneNodes(imported.nodes[macro_idx .. macro_idx + 1]);
                                if (cloned_slice.len == 0) continue;
                                defer allocator.free(cloned_slice); // free the wrapper slice, node is appended below
                                // Set block_name to prefixed name so bytecode deserialization
                                // can rebuild the macro index correctly
                                cloned_slice[0].block_name = prefixed;
                                var node_list = std.ArrayList(CompiledNode).fromOwnedSlice(nodes);
                                const new_idx = node_list.items.len;
                                node_list.append(allocator, cloned_slice[0]) catch continue;
                                nodes = node_list.toOwnedSlice(allocator) catch nodes;
                                // Register with prefixed name
                                extra_macros.put(allocator, prefixed, new_idx) catch {};
                            }
                        }
                    }
                }
            }
        }

        for (from_import_directives.items) |directive| {
            const imported = try loadImport(directive.path);
            defer {
                imported.deinit();
                allocator.destroy(imported);
            }
            // Deep-clone specific macro by name into our template. A name the
            // template does not define is refused: every call to it would
            // otherwise render as nothing.
            const macro_idx = imported.macros.get(directive.name) orelse {
                py.setError(
                    "TemplateSyntaxError: \"{s}\" imports \"{s}\" from \"{s}\", which defines no macro by that name",
                    .{ includingTemplateName(), directive.name, directive.path },
                );
                return error.IncludeRefused;
            };
            if (macro_idx < imported.nodes.len) {
                const cloned_slice = deepCloneNodes(imported.nodes[macro_idx .. macro_idx + 1]);
                if (cloned_slice.len > 0) {
                    defer allocator.free(cloned_slice);
                    var node_list = std.ArrayList(CompiledNode).fromOwnedSlice(nodes);
                    node_list.append(allocator, cloned_slice[0]) catch {};
                    nodes = node_list.toOwnedSlice(allocator) catch nodes;
                }
            }
        }
    }

    // ── Handle {% include "partial.html" %} ──────────────────────────
    // Walk nodes and replace .include nodes with compiled content from the included file.
    // Always walked, loader or not: a static include with no loader to
    // bring it in is refused by name rather than compiled as nothing.
    try resolveIncludes(nodes, template_loader);

    // Hoist macros defined inside if/for bodies up to the top level.
    //
    // The macro index maps a name to an index into `tmpl.nodes`, so a macro
    // nested in an `{% if %}` body simply had no index and every call to it
    // resolved to nothing — templates guard their tool-rendering helpers with
    // `{% if tools %}`, so the entire tools block rendered empty with no
    // error. Blocks already avoid this by indexing recursively into pointers;
    // macros cannot, so a CLONE is appended to the top level instead.
    //
    // Cloning rather than aliasing keeps ownership single: the original stays
    // in the if-body (where `macro_def` renders as a no-op) and the clone is
    // owned by `nodes` like any other top-level entry.
    nodes = try hoistNestedMacros(nodes);

    // Note: directive storage cleanup is handled by defer at function start

    const duped_path = try allocator.dupe(u8, path);
    // Outside the arena on purpose: this struct owns the arena and has to
    // still be readable while the arena is being released.
    const tmpl = try raw_allocator.create(CompiledTemplate);
    tmpl.* = CompiledTemplate{
        .nodes = nodes,
        .blocks = .{},
        .macros = .{},
        .source_path = duped_path,
        .dynamic_extends_expr = dyn_ext_expr,
        .dynamic_extends_child_nodes = if (dyn_ext_expr != null) deepCloneNodes(nodes) else null,
        // Null for a nested compile: an enclosing compile owns this memory.
        .arena = if (owns_arena) my_arena else null,
        // Decided once, here, so `render` can skip the context copy for the
        // templates that provably cannot reach the caller's dict.
        .writes_root_scope = writesRootScope(nodes),
    };

    // Build block + macro indices (recursive — finds blocks inside for-loops, if-blocks, etc.)
    try indexBlocksRecursive(tmpl.nodes, &tmpl.blocks);
    for (nodes, 0..) |node, i| {
        if (node.type == .macro_def and node.block_name.len > 0) {
            try tmpl.macros.put(allocator, node.block_name, i);
        }
    }

    // Add imported macros (from {% import "x" as m %} and {% from "x" import y %})
    var extra_iter = extra_macros.iterator();
    while (extra_iter.next()) |entry| {
        try tmpl.macros.put(allocator, entry.key_ptr.*, entry.value_ptr.*);
    }
    extra_macros.deinit(allocator);

    return tmpl;
}

// ── Include resolution ───────────────────────────────────────────────────────

/// Walk nodes and resolve {% include "path" %} by loading and compiling the included template.
/// The include node's children are set to the compiled nodes from the included file.
///
/// Every container a static include can sit in is walked — the switch names
/// each node type, so a container added later is a compile error here until
/// it says whether it holds nodes. Macro, `{% call %}` and `{% set %}` bodies
/// were once missed by an `else`, and an include inside a macro rendered as
/// nothing.
///
/// An include of a template already on this thread's compile chain as a whole
/// template — itself, or one of a cycle A -> B -> A — is NOT loaded: inlining
/// it would inline it again inside itself without end. It becomes a
/// `recursive_include` that renders the enclosing render of that template,
/// so the recursion is as deep as the data makes it and no deeper. Reaching
/// the chain through an extends parent or an import is refused by name.
///
/// An include the compile cannot bring in is refused by name — the including
/// template, the included one, and why — never compiled as an include that
/// renders nothing. `ignore missing` covers exactly one of those reasons: the
/// loader could not find the template. A template that was found and does not
/// compile is a broken template whether or not its absence would have been
/// tolerated.
fn resolveIncludes(nodes: []CompiledNode, loader: ?*c.PyObject) ParseError!void {
    for (nodes) |*node| {
        switch (node.type) {
            .include => try resolveInclude(node, loader),
            .if_block => {
                for (node.if_branches) |*branch| {
                    try resolveIncludes(branch.body, loader);
                }
            },
            .for_block => {
                try resolveIncludes(node.for_body, loader);
                try resolveIncludes(node.for_empty, loader);
            },
            .block_def, .with_block, .autoescape_block, .trans_block, .filter_block, .macro_def, .call_block, .set_block => {
                try resolveIncludes(node.children, loader);
            },
            // Resolved at render time, not compile time.
            .dynamic_include, .recursive_include => {},
            .text, .variable, .set_var, .macro_call, .super_call, .break_stmt, .continue_stmt, .do_stmt, .debug_stmt => {},
        }
    }
}

/// Load and compile the template one static `{% include %}` names into its
/// node's children, or refuse by name.
fn resolveInclude(node: *CompiledNode, loader_opt: ?*c.PyObject) ParseError!void {
    if (node.block_name.len == 0) return refuseLoad("includes", node.block_name, "has an empty name", null);
    if (compileFrameFor(node.block_name)) |on_chain| {
        if (on_chain.kind != .template) return refuseCompileCycle("include", node.block_name);
        node.type = .recursive_include;
        return;
    }
    const loader = loader_opt orelse return refuseLoad("includes", node.block_name, "cannot be loaded: no template loader is configured", null);
    const py_path = py.newString(node.block_name) orelse return error.OutOfMemory;
    defer c.Py_DecRef(py_path);
    const py_args = c.PyTuple_Pack(1, py_path) orelse return error.OutOfMemory;
    defer c.Py_DecRef(py_args);
    const src_obj = c.PyObject_CallObject(loader, py_args) orelse {
        // The loader raising is the one failure `ignore missing` tolerates.
        if (node.ignore_missing) {
            c.PyErr_Clear();
            return;
        }
        return refuseLoad("includes", node.block_name, "could not be loaded", null);
    };
    defer c.Py_DecRef(src_obj);
    if (c.PyUnicode_Check(src_obj) == 0) return refuseLoadedNotStr("includes", node.block_name, src_obj);
    const src = c.PyUnicode_AsUTF8(src_obj) orelse return refuseLoad("includes", node.block_name, "is not encodable as UTF-8", null);
    const included_tmpl = compile(std.mem.span(src), node.block_name) catch |err| {
        // A refusal from the nested compile already names the template it
        // is about; wrapping it again would bury that name.
        if (err == error.IncludeRefused) return error.IncludeRefused;
        return refuseLoad("includes", node.block_name, "does not compile", err);
    };
    // Take ownership of the compiled nodes
    node.children = included_tmpl.nodes;
    // Free the template shell WITHOUT freeing the nodes we just took
    included_tmpl.blocks.deinit(allocator);
    included_tmpl.macros.deinit(allocator);
    if (included_tmpl.loader) |l| c.Py_DecRef(l);
    allocator.free(included_tmpl.source_path);
    // The shell came from raw_allocator (compile creates it outside the
    // arena); the arena-mode allocator's free is a no-op here, so only
    // raw_allocator returns it.
    raw_allocator.destroy(included_tmpl);
}

/// The template the compile in flight on this thread is reading — the one
/// whose include, extends or import is being resolved.
fn includingTemplateName() []const u8 {
    return if (compile_top) |f| f.path else "<template>";
}

/// Load and compile the macro source an `{% import %}` or `{% from %}` names,
/// or refuse by name. The caller owns the returned template.
fn loadImport(path: []const u8) ParseError!*CompiledTemplate {
    if (compileFrameFor(path) != null) return refuseCompileCycle("import", path);
    const loader = template_loader orelse return refuseLoad("imports", path, "cannot be loaded: no template loader is configured", null);
    const py_path = py.newString(path) orelse return error.OutOfMemory;
    defer c.Py_DecRef(py_path);
    const py_args = c.PyTuple_Pack(1, py_path) orelse return error.OutOfMemory;
    defer c.Py_DecRef(py_args);
    const src_obj = c.PyObject_CallObject(loader, py_args) orelse return refuseLoad("imports", path, "could not be loaded", null);
    defer c.Py_DecRef(src_obj);
    if (c.PyUnicode_Check(src_obj) == 0) return refuseLoadedNotStr("imports", path, src_obj);
    const src = c.PyUnicode_AsUTF8(src_obj) orelse return refuseLoad("imports", path, "is not encodable as UTF-8", null);
    return compileAs(std.mem.span(src), path, .import) catch |err| {
        if (err == error.IncludeRefused) return error.IncludeRefused;
        return refuseLoad("imports", path, "does not compile", err);
    };
}

/// Refuse, at compile time, a template the one being compiled `verb`s
/// ("includes", "extends", "imports") and could not bring in (see
/// `setLoadRefusal`).
fn refuseLoad(comptime verb: []const u8, target: []const u8, comptime why: []const u8, compile_err: ?anyerror) ParseError {
    setLoadRefusal(includingTemplateName(), verb, target, why, compile_err);
    return error.IncludeRefused;
}

/// Refuse a loader answer that is not a `str`, naming its type.
fn refuseLoadedNotStr(comptime verb: []const u8, target: []const u8, loaded: *c.PyObject) ParseError {
    py.setError(
        "TemplateSyntaxError: \"{s}\" " ++ verb ++ " \"{s}\", which the template loader returned as {s} rather than str",
        .{ includingTemplateName(), target, py.typeShortName(loaded) },
    );
    return error.IncludeRefused;
}

/// Set the error for a template that could not be brought in, naming the
/// template that asked for it, the one it named, `why`, and the reason under
/// it: the exception pending from the loader or the nested compile, or else
/// the compile error's own name. The pending exception is consumed into the
/// message, so none is left behind for an unrelated call to trip over.
fn setLoadRefusal(includer: []const u8, comptime verb: []const u8, included: []const u8, comptime why: []const u8, compile_err: ?anyerror) void {
    const raised = c.PyErr_GetRaisedException();
    defer if (raised) |r| c.Py_DecRef(r);
    var reason_obj: ?*c.PyObject = null;
    defer if (reason_obj) |r| c.Py_DecRef(r);
    var kind: []const u8 = "";
    var reason: []const u8 = "";
    if (raised) |r| {
        // This engine raises its own refusals as RuntimeError with the kind
        // spelled in the text; naming the class again says nothing.
        const type_name = py.typeShortName(r);
        kind = if (std.mem.eql(u8, type_name, "RuntimeError")) "" else type_name;
        reason_obj = c.PyObject_Str(r);
        if (reason_obj) |text| {
            var len: c.Py_ssize_t = 0;
            if (c.PyUnicode_AsUTF8AndSize(text, &len)) |ptr| {
                // checked: len is what PyUnicode_AsUTF8AndSize reported for
                // this string; a Py_ssize_t length it returns is non-negative.
                reason = ptr[0..@intCast(len)];
            } else c.PyErr_Clear();
        } else c.PyErr_Clear();
    } else if (compile_err) |err| {
        reason = @errorName(err);
    }
    if (kind.len > 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " \"{s}\", which " ++ why ++ ": {s}: {s}",
            .{ includer, included, kind, reason },
        );
    } else if (reason.len > 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " \"{s}\", which " ++ why ++ ": {s}",
            .{ includer, included, reason },
        );
    } else {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " \"{s}\", which " ++ why,
            .{ includer, included },
        );
    }
}

// ── Renderer ─────────────────────────────────────────────────────────────────

/// Stack buffer for NUL-terminating a short name.
///
/// The CPython string APIs want `const char *`, and the render path was
/// calling `allocator.dupeZ` + `free` at every binding site purely to obtain
/// the terminator — a malloc/free pair per `{% set %}`, per macro parameter,
/// per `{% with %}` binding.
///
/// `terminate` returns null when the name does not fit, and each caller falls
/// back to allocating. Correctness therefore never depends on the size guess;
/// only the allocation count does. 128 bytes covers every identifier in the
/// 84-template corpus several times over.
const NameBuf = struct {
    // checked: terminate() refuses a name that does not fit rather than NUL-terminating a
    // prefix - a shortened identifier is a DIFFERENT identifier, and this buffer feeds C-API
    // lookups by name.
    bytes: [128]u8 = undefined,

    /// Returns a Zig sentinel slice, NOT a `[*c]` pointer.
    ///
    /// `?[*c]const u8` looks equivalent and is not: `[*c]` is Zig's C-pointer
    /// type and is already nullable, so wrapping it in an optional makes two
    /// notions of null and `orelse` picked the wrong one. Every caller took the
    /// heap fallback on EVERY call — including for one-character names, which
    /// cannot possibly overflow a 128-byte buffer — so this scratch buffer,
    /// whose entire purpose is to avoid an allocation, was allocating every
    /// time. It cost one malloc/free per subscript, per `{% set %}`, and per
    /// namespace write.
    fn terminate(self: *NameBuf, name: []const u8) ?[:0]const u8 {
        if (name.len >= self.bytes.len) return null;
        @memcpy(self.bytes[0..name.len], name);
        self.bytes[name.len] = 0;
        return self.bytes[0..name.len :0];
    }
};

/// A `{% call %}` block's arguments, as the source text the tag was parsed
/// from: `name=value` is a keyword, anything else positional.
///
/// A VIEW over the parser's own list, never a copy of it. The copy had room
/// for sixteen of each kind inline and one heap block past that, and when the
/// heap block could not be had, every argument past the sixteenth was skipped
/// without a word. A view has no capacity to run out of.
const MacroCallArgs = struct {
    args: []const []const u8,

    fn len(self: MacroCallArgs) usize {
        return self.args.len;
    }

    /// The keyword's name, or null for a positional argument. The same test
    /// the call tag's parser applied when it accepted the argument, so the two
    /// cannot disagree — `m(x == 1)` is one positional comparison, not a
    /// keyword `x`.
    fn keywordName(self: MacroCallArgs, index: usize) ?[]const u8 {
        const arg = self.args[index];
        const eq = findBindingAssign(arg) orelse return null;
        return std.mem.trim(u8, arg[0..eq], " ");
    }

    /// The argument's value, owned, or null when it does not resolve.
    fn value(self: MacroCallArgs, index: usize, context: *c.PyObject) ?*c.PyObject {
        const arg = self.args[index];
        const text = if (findBindingAssign(arg)) |eq| std.mem.trim(u8, arg[eq + 1 ..], " ") else arg;
        return resolveArgValue(text, context);
    }
};

/// Refuse a macro call the reference refuses, with the reference's message.
fn refuseMacroCall(comptime fmt: []const u8, args: anytype) bool {
    py.setError(fmt, args);
    abortRender();
    return false;
}

/// Bind one call's arguments into a macro's fresh scope, the reference's way,
/// or refuse the call.
///
/// Positional arguments fill the parameters in order; keywords fill the
/// parameters the positional ones did not reach. A keyword naming a
/// parameter a positional argument already filled is left over, as is one
/// naming no parameter, and a positional argument past the last parameter.
/// What is left over goes to `varargs` and `kwargs` when the body reads them
/// and is otherwise refused with the reference's TypeError — never dropped.
/// `caller`, the `{% call %}` block's body, is a keyword passed last: bound to
/// a parameter of that name, or to `caller` when the body reads it, and
/// otherwise the reference's "two values for the special caller argument".
///
/// Every argument is taken from the parser's own list, so a call of any width
/// reaches its macro whole. The arguments passed and the parameters declared
/// both come from the template source, which bounds the keyword scan.
///
/// Returns false when the call was refused; the error is set and the render
/// aborted.
fn bindMacroArguments(
    comptime Args: type,
    call: Args,
    caller_fn: ?*c.PyObject,
    macro_node: *const CompiledNode,
    context: *c.PyObject,
    macro_ctx: *c.PyObject,
) bool {
    const params = macro_node.macro_params;
    var has_caller_param = false;
    var has_varargs_param = false;
    var has_kwargs_param = false;
    for (params) |*p| {
        if (std.mem.eql(u8, p.name, "caller")) has_caller_param = true;
        if (std.mem.eql(u8, p.name, "varargs")) has_varargs_param = true;
        if (std.mem.eql(u8, p.name, "kwargs")) has_kwargs_param = true;
    }
    const specials = macro_node.macro_specials;
    const takes_caller = specials & MACRO_USES_CALLER != 0 and !has_caller_param;
    const takes_varargs = specials & MACRO_USES_VARARGS != 0 and !has_varargs_param;
    const takes_kwargs = specials & MACRO_USES_KWARGS != 0 and !has_kwargs_param;

    var positional_count: usize = 0;
    var i: usize = 0;
    while (i < call.len()) : (i += 1) {
        if (call.keywordName(i) == null) positional_count += 1;
    }
    // The parameters the positional arguments fill; a keyword binds only
    // past these.
    const filled = @min(positional_count, params.len);

    // bounded: sized from this call's own positional count, which the parser
    // produced from the template source.
    const varargs: ?*c.PyObject = if (takes_varargs)
        (c.PyTuple_New(@intCast(positional_count - filled)) orelse return refuseMacroCall("MemoryError: macro arguments", .{}))
    else
        null;
    defer if (varargs) |v| c.Py_DecRef(v);
    const kwargs: ?*c.PyObject = if (takes_kwargs)
        (c.PyDict_New() orelse return refuseMacroCall("MemoryError: macro arguments", .{}))
    else
        null;
    defer if (kwargs) |k| c.Py_DecRef(k);

    var caller_bound = false;
    var stray_caller = false;
    var stray_keyword: ?[]const u8 = null;
    var pos_index: usize = 0;
    // The call's arguments in the order written, then the block's body as the
    // keyword `caller`, the order the reference evaluates and passes them.
    const total = call.len() + @intFromBool(caller_fn != null);
    i = 0;
    while (i < total) : (i += 1) {
        const from_call = i < call.len();
        const kw_name: ?[]const u8 = if (from_call) call.keywordName(i) else "caller";
        if (kw_name) |name| {
            const param_name: ?[]const u8 = for (params[filled..]) |*p| {
                if (std.mem.eql(u8, p.name, name)) break p.name;
            } else null;
            const is_caller = std.mem.eql(u8, name, "caller");
            const target: ?[]const u8 = if (param_name) |pn| pn else if (is_caller and takes_caller and !caller_bound) "caller" else null;
            if (target == null and kwargs == null) {
                // Left over, and nothing takes it: refused below, once every
                // argument has been seen, as the reference refuses it.
                if (is_caller) stray_caller = true else if (stray_keyword == null) stray_keyword = name;
                continue;
            }
            const v = (if (from_call) call.value(i, context) else py.incref(caller_fn.?)) orelse
                (undefinedMarker() orelse return false);
            defer c.Py_DecRef(v);
            if (target) |t| {
                dictSetName(macro_ctx, t, v);
                if (param_name == null) caller_bound = true;
            } else {
                dictSetName(kwargs.?, name, v);
            }
            continue;
        }
        const slot = pos_index;
        pos_index += 1;
        if (slot >= params.len and varargs == null) continue; // refused below
        const v = call.value(i, context) orelse (undefinedMarker() orelse return false);
        if (slot < params.len) {
            dictSetName(macro_ctx, params[slot].name, v);
            c.Py_DecRef(v);
        } else {
            // bounded: slot - params.len is below positional_count - filled,
            // the size the tuple was made with; SetItem steals the reference.
            _ = c.PyTuple_SetItem(varargs.?, @intCast(slot - params.len), v);
        }
    }

    const name = quotablePrefix(macro_node.block_name, REFUSED_NAME_MAX);
    if (stray_caller) {
        return refuseMacroCall(
            "TypeError: macro '{s}' was invoked with two values for the special caller argument. This is most likely a bug.",
            .{name},
        );
    }
    if (stray_keyword) |kw| {
        return refuseMacroCall("TypeError: macro '{s}' takes no keyword argument '{s}'", .{ name, quotablePrefix(kw, REFUSED_NAME_MAX) });
    }
    if (positional_count > params.len and varargs == null) {
        return refuseMacroCall("TypeError: macro '{s}' takes not more than {d} argument(s)", .{ name, params.len });
    }

    // EVERY declared parameter is bound, because a macro parameter is a local
    // name whether or not the call fills it: its default, or the undefined
    // marker, so the body sees an undefined rather than the caller's variable
    // of the same name. Binding None instead put the four characters `None`
    // in the output where the reference renders nothing.
    for (params[filled..]) |*p| {
        const key = cachedName(p.name) orelse return false;
        if (c.PyDict_Contains(macro_ctx, key) == 1) continue;
        const bound: ?*c.PyObject = if (p.default_val) |def| resolveArgValue(def, context) else null;
        const v = bound orelse (undefinedHinted("parameter '{s}' was not provided", .{quotablePrefix(p.name, REFUSED_NAME_MAX)}) orelse continue);
        dictSetName(macro_ctx, p.name, v);
        c.Py_DecRef(v);
    }
    if (takes_caller and !caller_bound) {
        if (undefinedHinted("No caller defined", .{})) |marker| {
            dictSetName(macro_ctx, "caller", marker);
            c.Py_DecRef(marker);
        }
    }
    if (varargs) |v| dictSetName(macro_ctx, "varargs", v);
    if (kwargs) |k| dictSetName(macro_ctx, "kwargs", k);
    return true;
}

/// Growable output buffer — each instance owns its own memory.
/// Starts with a small heap allocation, grows dynamically. No shared static buffers.
/// Safe for nested/recursive use (macros inside macros, nested for loops, etc.)
const OutputBuffer = struct {
    buf: []u8,
    pos: usize,
    /// This thread's render state, fetched once when the buffer is made.
    ///
    /// Reaching a thread-local on macOS is a CALL — `tlv_get_addr` — not a
    /// register offset, and a native profile of a real template put 35% of all
    /// samples there, with `renderNodes` the single largest caller at 28% of
    /// them. `renderNodes` already fetched the state only once per call; the
    /// cost is that it is called once per branch body, per block and per loop
    /// iteration, so "once per call" is still hundreds of times per render.
    ///
    /// The buffer is already handed to every function on that path, so it can
    /// carry the pointer: one fetch when the buffer is created, and a field
    /// read everywhere after. Safe because a buffer is a stack local of the
    /// render that made it and never crosses a thread.
    state: *RenderState,

    /// Take a buffer, reusing a pooled one when possible.
    ///
    /// Every render allocated a fresh 4 KB buffer and freed it on the way
    /// out -- one malloc/free pair per render, on the hottest path there is.
    /// Buffers are now recycled through a small per-thread pool, so a warm
    /// server allocates none.
    fn init() OutputBuffer {
        return initWithCapacity(4096);
    }

    /// Create with specific initial capacity (for small nested renders like macros).
    fn initWithCapacity(cap: usize) OutputBuffer {
        // The one thread-local fetch this buffer will need, taken here so that
        // every `renderNodes` call it is passed to reads a field instead.
        const state = &render_state;
        if (buffer_pool.take(cap)) |reused| {
            return .{ .buf = reused, .pos = 0, .state = state };
        }
        const buf = allocator.alloc(u8, cap) catch {
            return .{ .buf = &.{}, .pos = 0, .state = state };
        };
        return .{ .buf = buf, .pos = 0, .state = state };
    }

    fn write(self: *OutputBuffer, data: []const u8) void {
        if (data.len == 0) return;
        if (!self.ensureCapacity(data.len)) return;
        @memcpy(self.buf[self.pos..][0..data.len], data);
        self.pos += data.len;
    }

    fn writeByte(self: *OutputBuffer, byte: u8) void {
        if (!self.ensureCapacity(1)) return;
        self.buf[self.pos] = byte;
        self.pos += 1;
    }

    /// Room for `needed` more bytes, or false when it could not be allocated
    /// — and then the render is refused with a MemoryError. A write that is
    /// simply dropped left the page with a fragment missing and the render
    /// reporting success, which reads as what the template said.
    fn ensureCapacity(self: *OutputBuffer, needed: usize) bool {
        const want = std.math.add(usize, self.pos, needed) catch return self.outOfMemory();
        if (want <= self.buf.len) return true;
        const new_size = @max(self.buf.len *| 2, want +| 1024);
        const new_buf = allocator.alloc(u8, new_size) catch return self.outOfMemory();
        if (self.pos > 0) @memcpy(new_buf[0..self.pos], self.buf[0..self.pos]);
        if (self.buf.len > 0) allocator.free(self.buf);
        self.buf = new_buf;
        return true;
    }

    fn outOfMemory(self: *OutputBuffer) bool {
        // Once the render is refused, the first refusal's exception is the
        // one it reports; later writes are dropped with nothing to add.
        if (!self.state.aborted) {
            _ = c.PyErr_NoMemory();
            abortRender();
        }
        return false;
    }

    fn result(self: *const OutputBuffer) []const u8 {
        return self.buf[0..self.pos];
    }

    fn deinit(self: *OutputBuffer) void {
        if (self.buf.len == 0) return;
        // Hand the buffer back for the next render rather than freeing it.
        // The pool frees anything the pool will not keep, so ownership
        // is released exactly once either way.
        buffer_pool.give(self.buf);
        self.buf = &.{};
        self.pos = 0;
    }
};

/// Do these nodes assign into the context they are handed?
///
/// The nodes reached with the CALLER's dict are the ones that matter, so this
/// descends through every construct that passes its context straight through
/// and stops at the ones that introduce a scope of their own.
///
/// Conservative in the same way `loop_uses` is: a construct whose body is not
/// available until render time — a dynamic include, whose source is loaded and
/// compiled then — counts as writing, because the alternative is to guess.
fn writesRootScope(nodes: []const CompiledNode) bool {
    for (nodes) |node| {
        switch (node.type) {
            .set_var, .set_block => return true,
            // Loaded and compiled at render time, so there is nothing here to
            // scan, and it renders with the enclosing context.
            .dynamic_include => return true,
            .if_block => {
                for (node.if_branches) |branch| {
                    if (writesRootScope(branch.body)) return true;
                }
            },
            .block_def => {
                if (writesRootScope(node.children)) return true;
                if (node.super_children) |sc| {
                    if (writesRootScope(sc)) return true;
                }
            },
            // A plain `{% include %}` renders its children with the enclosing
            // context; the `without context` and `with key=` forms build a
            // scope, and scanning them anyway only over-copies.
            .include, .autoescape_block, .trans_block => {
                if (writesRootScope(node.children)) return true;
            },
            // A loop body gets a per-iteration dict. The empty clause does
            // not — it renders with the enclosing context.
            .for_block => {
                if (writesRootScope(node.for_empty)) return true;
            },
            // Scopes of their own: `with` builds a dict, a macro binds its
            // parameters into one, and a macro body is not rendered where it
            // is defined. `super()` renders a block's `super_children`, which
            // `block_def` above already scans.
            .with_block, .macro_def, .macro_call, .call_block, .filter_block => {},
            .text, .variable, .super_call, .break_stmt, .continue_stmt, .do_stmt, .debug_stmt => {},
            // Renders the nodes of a template this one is already inside, in
            // the context that reached it. For that context to be the root one,
            // every step from the root down to here kept it — so the enclosing
            // template's nodes were reached with it too and are being scanned
            // in this same walk. There is nothing it can write that is not
            // already counted.
            .recursive_include => {},
        }
    }
    return false;
}

/// Render a template against a context the template cannot corrupt.
///
/// A template that assigns at its outermost scope renders against an EMPTY
/// OVERLAY whose name lookups fall back to the caller's mapping — the same
/// scope-chain mechanism every macro call already uses. `{% set x = 1 %}`
/// lands in the overlay, visible for the rest of THIS render and invisible to
/// the caller and to every later render. Without isolation a template edits
/// the dictionary it was rendered with, which is data loss for a caller
/// reusing a context and cross-request contamination for a server.
///
/// An overlay rather than a copy, and the difference is a profile, not a
/// taste: `PyDict_Copy` increfs every value in the context and frees the
/// clone per render, and under eight threads those counts include objects
/// every thread shares — `clone_combined_dict_keys` 12.9%, `dict_dealloc`
/// 6.7% and `_Py_DecRefShared` 8.4% of all samples on a cheap root-writing
/// template, capping its thread scaling at 3.3x while non-writing shapes
/// reached 5-6x. The overlay allocates one empty dict and touches no value
/// it does not bind.
///
/// Isolation stays shallow either way, which is the depth the reference
/// isolates at: rebinding a name is private, mutating an object reached
/// through one is not, and the sandbox is what refuses the latter.
pub fn render(tmpl: *const CompiledTemplate, context: *c.PyObject) ?*c.PyObject {
    // A template with no outermost-scope assignment cannot reach the caller's
    // dict, so it renders against it directly and pays nothing. Dynamic
    // `extends` resolves its parent at render time and renders the parent's
    // nodes with this same context, so it is treated as writing.
    if (!tmpl.writes_root_scope and tmpl.dynamic_extends_expr == null) {
        return renderIsolated(tmpl, context);
    }
    // A frozendict context takes the same overlay a dict does: the template's
    // assignments land in the fresh scope and its reads fall through to the
    // frozendict, which nothing writes. It is never copied into a dict.
    if (!py.isAnyDict(context)) return renderIsolated(tmpl, context);
    if (scopeEnter(context)) |overlay| {
        defer {
            scopeExit();
            c.Py_DecRef(overlay);
        }
        return renderIsolated(tmpl, overlay);
    }
    // Scope stack full — a render nested absurdly deep. The copy is the
    // fallback that is always available, and correctness does not depend on
    // which path was taken. (A frozendict is read into a new dict here, the
    // one place the overlay is unavailable.)
    const private = py.dictFromAnyDict(context) orelse return null;
    defer c.Py_DecRef(private);
    return renderIsolated(tmpl, private);
}

fn renderIsolated(tmpl: *const CompiledTemplate, context: *c.PyObject) ?*c.PyObject {
    var out = OutputBuffer.init();
    defer out.deinit();

    // Set current template for macro resolution
    const prev = render_state.template;
    render_state.template = tmpl;
    defer render_state.template = prev;

    // This render's include frames start at this template. A render nested
    // inside another one (a callable in the context rendering a template of
    // its own) must not resolve a recursive include against the outer
    // render's templates, which may come from a different engine that has a
    // template of the same name — so the outer chain is set aside, not
    // extended, and put back afterwards. A template with a dynamic extends
    // renders its parent's nodes, not its own, so it names no frame of its
    // own; the parent's render below names one.
    const prev_frame = render_state.include_frame;
    const prev_include_depth = render_state.include_depth;
    const root_frame = IncludeFrame{ .path = tmpl.source_path, .nodes = tmpl.nodes, .parent = null };
    render_state.include_frame = if (tmpl.dynamic_extends_expr == null) &root_frame else null;
    render_state.include_depth = 0;
    defer {
        render_state.include_frame = prev_frame;
        render_state.include_depth = prev_include_depth;
    }

    if (tmpl.dynamic_extends_expr) |dyn_expr| {
        return renderDynamicExtends(tmpl, dyn_expr, context, &out);
    }

    _ = renderNodes(tmpl.nodes, context, &out, 0, null);

    // A template that refused its input reports that refusal, not the partial
    // output it had produced before reaching the guard.
    if (restoreAbort()) return null;

    // If a Python exception was set (e.g., StrictUndefined), propagate it
    if (c.PyErr_Occurred() != null) return null;

    return py.newBytes(out.result());
}

/// Render a template whose `{% extends %}` names its parent by an expression,
/// resolved at render time.
///
/// Every way the parent can fail to be had is refused by name — the child and
/// what it asked for: a name that is undefined or None, the empty string, a
/// value that is not a name at all, no loader, a parent the loader cannot find
/// or returns as something other than text, a parent that does not compile, a
/// required block the child does not fill. Before, most of these fell through
/// to rendering the child's own nodes — its blocks, with no parent around
/// them — so a context key the view forgot to set produced a page missing its
/// whole layout that still rendered successfully. The reference raises for an
/// undefined parent name; a template with no parent is never what an
/// `extends` asked for.
fn renderDynamicExtends(tmpl: *const CompiledTemplate, dyn_expr: *const Expr, context: *c.PyObject, out: *OutputBuffer) ?*c.PyObject {
    const child: []const u8 = if (tmpl.source_path.len > 0) tmpl.source_path else "<template>";
    const path_obj = evalExpr(dyn_expr, context) orelse {
        // The expression itself refused (a strict undefined, a sandbox
        // denial): its error stands.
        if (restoreAbort()) return null;
        // Otherwise nothing by that name is in scope; a lookup error left
        // pending by the miss is what the refusal replaces.
        c.PyErr_Clear();
        setUndefinedNameError(child, "extends", dyn_expr);
        return null;
    };
    defer c.Py_DecRef(path_obj);
    if (isUndefinedValue(path_obj) or py.isNone(path_obj)) {
        setUndefinedNameError(child, "extends", dyn_expr);
        return null;
    }
    if (c.PyUnicode_Check(path_obj) == 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" extends a template named by a {s}, which names no template",
            .{ child, py.typeShortName(path_obj) },
        );
        return null;
    }
    var path_len: c.Py_ssize_t = 0;
    const path_ptr = c.PyUnicode_AsUTF8AndSize(path_obj, &path_len) orelse return null;
    // checked: path_len is what PyUnicode_AsUTF8AndSize reported for this
    // string; a Py_ssize_t length it returns is non-negative.
    const parent_path = path_ptr[0..@intCast(path_len)];
    if (parent_path.len == 0) {
        setEmptyNameError(child, "extends", dyn_expr);
        return null;
    }
    const loader = template_loader orelse {
        py.setError(
            "TemplateSyntaxError: \"{s}\" extends \"{s}\", which cannot be loaded: no template loader is configured",
            .{ child, parent_path },
        );
        return null;
    };
    const py_path = py.newString(parent_path) orelse return null;
    defer c.Py_DecRef(py_path);
    const src_obj = c.PyObject_CallOneArg(loader, py_path) orelse {
        setLoadRefusal(child, "extends", parent_path, "could not be loaded", null);
        return null;
    };
    defer c.Py_DecRef(src_obj);
    if (c.PyUnicode_Check(src_obj) == 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" extends \"{s}\", which the template loader returned as {s} rather than str",
            .{ child, parent_path, py.typeShortName(src_obj) },
        );
        return null;
    }
    const src = c.PyUnicode_AsUTF8(src_obj) orelse {
        setLoadRefusal(child, "extends", parent_path, "is not encodable as UTF-8", null);
        return null;
    };
    const parent_tmpl = compile(std.mem.span(src), parent_path) catch |err| {
        // A parent that does not compile is the render's answer, named —
        // never the child's text returned over a pending compile error.
        if (err != error.IncludeRefused and c.PyErr_Occurred() == null) {
            py.setError(
                "TemplateSyntaxError: \"{s}\" extends \"{s}\", which does not compile: {s}",
                .{ child, parent_path, @errorName(err) },
            );
        }
        return null;
    };

    // Merge child blocks into parent (same algorithm as static extends)
    var child_block_names: std.StringHashMapUnmanaged(void) = .{};
    if (tmpl.dynamic_extends_child_nodes) |child_nodes| {
        for (child_nodes) |cnode| {
            if (cnode.type == .block_def and cnode.block_name.len > 0) {
                child_block_names.put(allocator, cnode.block_name, {}) catch {};
                if (parent_tmpl.blocks.get(cnode.block_name)) |parent_node| {
                    parent_node.super_children = deepCloneNodes(parent_node.children);
                    parent_node.children = cnode.children;
                }
            }
        }
    }

    // Validate required blocks at render time
    var req_iter = parent_tmpl.blocks.iterator();
    while (req_iter.next()) |bentry| {
        const pnode = bentry.value_ptr.*;
        if (std.mem.eql(u8, pnode.text, "required")) {
            if (!child_block_names.contains(bentry.key_ptr.*)) {
                py.setError("Required block '{s}' not overridden", .{bentry.key_ptr.*});
                // The merge loop above pointed each overridden
                // parent block's `children` at child-owned nodes
                // (parent_node.children = cnode.children). Restore them
                // to empty BEFORE parent_tmpl.deinit(), exactly as the
                // success path does — otherwise deinit frees nodes still
                // owned by tmpl.dynamic_extends_child_nodes, and the child
                // template frees them again later (double-free / UAF).
                if (tmpl.dynamic_extends_child_nodes) |cnodes| {
                    for (cnodes) |cn| {
                        if (cn.type == .block_def and cn.block_name.len > 0) {
                            if (parent_tmpl.blocks.get(cn.block_name)) |pn| {
                                pn.children = &.{};
                            }
                        }
                    }
                }
                parent_tmpl.deinit();
                allocator.destroy(parent_tmpl);
                child_block_names.deinit(allocator);
                return null;
            }
        }
    }
    child_block_names.deinit(allocator);

    // Render the merged parent
    const prev2 = render_state.template;
    render_state.template = parent_tmpl;
    const parent_frame = IncludeFrame{ .path = parent_path, .nodes = parent_tmpl.nodes, .parent = null };
    render_state.include_frame = &parent_frame;
    _ = renderNodes(parent_tmpl.nodes, context, out, 0, null);
    render_state.include_frame = null;
    render_state.template = prev2;

    // Free parent template — first null out aliased child block
    // children (they're owned by tmpl.dynamic_extends_child_nodes)
    if (tmpl.dynamic_extends_child_nodes) |child_nodes| {
        for (child_nodes) |cnode| {
            if (cnode.type == .block_def and cnode.block_name.len > 0) {
                if (parent_tmpl.blocks.get(cnode.block_name)) |parent_node| {
                    // Restore parent block children to empty — child data not owned by parent
                    parent_node.children = &.{};
                }
            }
        }
    }
    parent_tmpl.deinit();
    allocator.destroy(parent_tmpl);

    // A refusal inside the parent's render is
    // the render's answer, as it is below for a
    // template without a dynamic extends.
    if (restoreAbort()) return null;
    return py.newBytes(out.result());
}

// Thread-local template pointer for macro resolution during render.
// F13(d): MUST be `threadlocal` (like every neighbor below). As a plain global
// under free-threaded 3.14t, concurrent renders on different threads stomp each
// other's template pointer — cross-thread macro/block corruption and UAF.

/// Engine globals for the render in flight, consulted when the context does
/// not define a root name. Borrowed for the duration of the render; the caller
/// owns the dictionary.

// ── Scope chain ──────────────────────────────────────────────────────────────
//
// A macro call, a `{% with %}`, a `{% call %}` and a loop body each introduce a
// scope. The engine used to build one by COPYING the whole context dictionary,
// which is O(context) per scope entry — a chat template that calls a macro
// inside a loop over eight messages copies its entire context nine times per
// render.
//
// It is also where concurrency went. `PyDict_Copy` clones the source's keys
// object, and every worker's context descends from the same globals dictionary,
// so those copies contend on one shared keys structure: `copy_lock_held` and
// `clone_combined_dict_keys` under `_Py_MergeZeroLocalRefcount` in an 8-thread
// profile. It explains the shape of the whole problem — the heavier the
// template, the more scopes it opens, and the worse it scaled.
//
// A scope is now a small dictionary holding only its OWN bindings, with the
// enclosing context reachable by fallback. Entering one costs an empty dict
// instead of a copy, and nothing shared is touched.
//
// Semantics are unchanged, and were already scope-local: writing `{% set %}`
// inside a macro or a `{% with %}` used to write into that scope's private
// copy, which is exactly what writing into the scope dictionary does.

const SCOPE_STACK_MAX = 32;

/// Everything one render needs to know, in ONE container.
///
/// Thread-local storage is not isolation: it is a global with a per-thread
/// copy, invisible in a signature and impossible to hand to a helper. It is
/// also the engine's largest single cost — `scripts/profile_native.py` puts
/// 25.7% of a real template's render samples in `tlv_get_addr`, and a function
/// touching three separate thread-locals pays that call three times, because
/// the compiler can hoist a repeated access to ONE variable and not a first
/// access to three.
///
/// Gathering the state here makes that one call per function, and makes the
/// state something a future change can pass by parameter — which is where this
/// is going. The fields divide into two kinds:
///
///   per RENDER   `aborted`, `abort_exc`, `call_depth`, `template`, `globals`,
///                the scope stack — reset or restored around each render
///   per ENGINE   `autoescape`, `undefined_mode`, `sandbox`, `limits`, `i18n`
///                — configured once by the `_template_set_*` entry points and
///                read by every render after
///
/// They share a container because they share a lifetime bound to the thread;
/// the comments on each say which is which so a reset does not sweep away
/// configuration.
const RenderState = struct {
    // ── per render ──────────────────────────────────────────────────────
    /// The template REFUSED its input. Every path unwinds on this.
    aborted: bool = false,
    /// The exception that refusal took custody of, put back by `restoreAbort`.
    abort_exc: ?*c.PyObject = null,
    /// Total renderNodes recursion, accumulated across macro / include /
    /// extends boundaries where the per-call `depth` resets to 0. Caps the
    /// native recursion a per-tree guard cannot see.
    call_depth: usize = 0,
    /// The template being rendered, for macro lookup.
    template: ?*const CompiledTemplate = null,
    /// The engine globals, consulted for a root name the context lacks.
    globals: ?*c.PyObject = null,
    /// Enclosing scopes, innermost last. A null entry is a BARRIER: everything
    /// outside it is deliberately invisible.
    scopes: [SCOPE_STACK_MAX]?*c.PyObject = @splat(null),
    scope_depth: usize = 0,
    /// The `{% for ... recursive %}` frame, and the context its `loop()` call
    /// re-enters with.
    recursive_for: ?RecursiveForState = null,
    recursive_parent: ?*c.PyObject = null,
    /// The templates this render is inside, innermost first: the one being
    /// rendered and each static `{% include %}` on the way down. A
    /// `recursive_include` renders the nearest one with its path.
    include_frame: ?*const IncludeFrame = null,
    /// How many `recursive_include` levels this render is inside, held
    /// against `limits.max_include_depth`.
    include_depth: u32 = 0,
    /// The input of the `{% filter %}` step being evaluated — what a
    /// `block_input` leaf evaluates to. Borrowed from the filter block, which
    /// sets it around each step and puts the previous value back, so a filter
    /// block reached from inside a filter's argument (a macro call) nests.
    block_input: ?*c.PyObject = null,
    /// The Python filter snapshot this render uses, read ONCE from the
    /// template's registry when `_template_render` starts and used for every
    /// filter application until it returns. A registration during the render
    /// publishes a newer snapshot; this render never sees it, so one render
    /// never mixes an old callable with a new one. A parent resolved at
    /// render time and a template included or compiled inside the render
    /// carry no registry of their own and use this one.
    filters: ?*const FilterSnapshot = null,
    /// What the most recent undefined of a lookup WAS, in the two modes that
    /// say so: `strict` raises Jinja2's message for it and `debug` prints it.
    /// Silent mode never records one, so a miss on the hot path costs nothing.
    undef_hint: UndefinedHint = .{},
    /// An output whose expression is all constants is being evaluated the way
    /// Jinja2 FOLDS it at compile time: a slice of a constant that fails is an
    /// undefined there, not the subscript's error. Set only by `renderOutput`.
    folding: bool = false,

    // ── per engine, configured before renders ───────────────────────────
    autoescape: bool = true,
    undefined_mode: UndefinedMode = .silent,
    sandbox: bool = false,
    i18n: ?*c.PyObject = null,
    limits: SafetyLimits = .{},
};

threadlocal var render_state: RenderState = .{};

// A pool of scope and loop dictionaries was tried here and MEASURED SLOWER, so
// there is not one. The reasoning was that a loop creates two dictionaries and
// a macro call a third, that each release is an atomic read-modify-write on the
// object's shared reference count, and that 1,510 samples of an 8-thread
// profile sat in `_Py_MergeZeroLocalRefcount` doing exactly that.
//
// Recycling them instead measured 260,369 renders/second against 270,369 for
// creating them fresh, with single-thread throughput identical. Two reasons,
// both of which say the premise was wrong rather than the implementation:
// mimalloc's per-thread free list is already about as fast as taking an entry
// out of an array, and clearing a dictionary for reuse walks and releases its
// entries — the same work the deallocation would have done, plus bookkeeping.
//
// Written down because "allocation is slow, so pool it" is a reasonable thing
// to try twice.

/// A fresh scope whose parent is reachable by fallback, or null when nesting
/// is deeper than the stack — the caller then copies, as it always did.
fn scopeEnter(parent: *c.PyObject) ?*c.PyObject {
    if (render_state.scope_depth >= SCOPE_STACK_MAX) return null;
    const scope = c.PyDict_New() orelse return null;
    render_state.scopes[render_state.scope_depth] = parent;
    render_state.scope_depth += 1;
    return scope;
}

/// A scope that inherits NOTHING — `{% include "x" without context %}`.
///
/// Pushes a barrier rather than a parent. Without one, an isolated include
/// nested inside a macro or a loop would still resolve names through the
/// enclosing scopes, which is the opposite of what it asked for; the copying
/// implementation got this right by construction because it simply started
/// from an empty dictionary.
fn scopeEnterIsolated() ?*c.PyObject {
    if (render_state.scope_depth >= SCOPE_STACK_MAX) return null;
    const scope = c.PyDict_New() orelse return null;
    render_state.scopes[render_state.scope_depth] = null;
    render_state.scope_depth += 1;
    return scope;
}

fn scopeExit() void {
    if (render_state.scope_depth > 0) {
        render_state.scope_depth -= 1;
        render_state.scopes[render_state.scope_depth] = null;
    }
}

/// One lexical scope: a dictionary for its own bindings plus whatever the
/// chain needs to unwind.
///
/// Every construct that introduces a scope wants the same three things — a
/// fresh dictionary, the parent reachable, and both released on the way out —
/// so they say it once here rather than each repeating the entry, the fallback
/// and the two-part cleanup.
///
/// `open` falls back to copying when nesting exceeds the scope stack, which
/// keeps behaviour identical at any depth; `close` then does the right thing
/// either way.
const Scope = struct {
    dict: *c.PyObject,
    chained: bool,

    fn open(parent: *c.PyObject) ?Scope {
        if (scopeEnter(parent)) |dict| return .{ .dict = dict, .chained = true };
        const copied = py.dictFromAnyDict(parent) orelse return null;
        return .{ .dict = copied, .chained = false };
    }

    fn close(self: Scope) void {
        if (self.chained) scopeExit();
        c.Py_DecRef(self.dict);
    }
};

/// A macro call's arguments written in an expression, as the parser's own list
/// of argument nodes: a `filter_kwarg` node is a keyword, anything else
/// positional.
///
/// A VIEW, never a copy. The copy held twelve of each kind on the stack and,
/// at the thirteenth, set an `overflowed` flag that nothing read and stopped:
/// a macro called with thirteen arguments or more rendered with the rest of
/// its parameters undefined. The view allocates nothing and has no capacity
/// to run out of.
const ExprCallArgs = struct {
    args: []const *Expr,

    fn len(self: ExprCallArgs) usize {
        return self.args.len;
    }

    /// The keyword's name, or null for a positional argument. A keyword is
    /// the parser's own node, never a string literal that happens to hold `=`.
    fn keywordName(self: ExprCallArgs, index: usize) ?[]const u8 {
        const arg = self.args[index];
        return if (arg.type == .filter_kwarg) arg.str_val else null;
    }

    /// The argument's value, owned, or null when it does not resolve.
    fn value(self: ExprCallArgs, index: usize, context: *c.PyObject) ?*c.PyObject {
        const arg = self.args[index];
        const expr = if (arg.type == .filter_kwarg) (arg.left orelse return null) else arg;
        return evalExpr(expr, context);
    }
};

/// Vectorcall's flag saying `args[0]` is the callable's `self` slot and the
/// caller left room before it. Defined here because the C macro does not
/// survive translation.
const PY_VECTORCALL_ARGUMENTS_OFFSET: usize = @as(usize, 1) << (@bitSizeOf(usize) - 1);

/// Arguments a method call can pass through the fast path. Template method
/// calls are `.strip()`, `.get(k)`, `.replace(a, b)` — never wide.
const METHOD_CALL_MAX_ARGS = 6;

/// `obj.method(a, b)` without building the bound method.
///
/// Returns null when this is not a plain positional method call, in which case
/// the caller's general path runs exactly as before. A keyword argument, too
/// many arguments, or a callee that is not an attribute access all decline.
fn methodCallFast(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    const callee = expr.left orelse return null;
    if (callee.type != .getattr_expr) return null;
    const args = expr.call_args orelse &[_]*Expr{};
    if (args.len > METHOD_CALL_MAX_ARGS) return null;
    // A keyword argument is its own node kind; the general path binds it by
    // name and this one does not.
    for (args) |arg| {
        if (arg.type == .filter_kwarg) return null;
    }

    const self_obj = evalExpr(callee.left orelse return null, context) orelse return null;
    defer c.Py_DecRef(self_obj);

    // This path reaches a method WITHOUT going through the attribute
    // evaluator, so it carries the attribute rules itself — a fast path that
    // skips a check is a hole in it.
    //
    // Null here otherwise means "declined, use the general path", and the
    // general path refuses this identically; what makes the refusal final
    // either way is the abort flag, which every enclosing render checks.
    if (sandboxBlocksMutation(self_obj, callee.str_val)) {
        py.setError(
            "SecurityError: access to attribute '{s}' of '{s}' object is unsafe.",
            .{ callee.str_val, std.mem.span(c.Py_TYPE(self_obj).*.tp_name) },
        );
        abortRender();
        return null;
    }

    // `content.startswith('<tool>')` and its sibling are byte comparisons, and
    // chat templates gate whole branches on them. Resolving the method costs a
    // lock — `_PyObject_GetMethod` was the largest remaining contention on the
    // render path — for work that is a memcmp.
    // `message.get('content')` is the same story and commoner still: resolving
    // `get` on the dictionary type was 23,972 samples of an 8-thread profile
    // while the lookup it guards was 38 — 98.6% of the call spent finding the
    // method rather than running it. Doing the lookup directly skips
    // `_PyObject_GetMethod` entirely.
    if (args.len >= 1 and args.len <= 2 and
        py.isAnyDictExact(self_obj) and
        std.mem.eql(u8, callee.str_val, "get"))
    {
        if (dictGetFast(self_obj, args, context)) |answer| return answer;
    }

    if (args.len == 1) {
        const affix = affixTest(callee.str_val) orelse return methodCallSlow(callee, self_obj, args, context);
        if (stringAffix(self_obj, args[0], context, affix)) |answer| return answer;
    }
    return methodCallSlow(callee, self_obj, args, context);
}

/// `d.get(key)` / `d.get(key, default)` on an exact dictionary.
///
/// Declines — leaving the general path to run and to raise whatever Python
/// would — when the key is unhashable, which `dict.get` reports as a TypeError
/// rather than as a miss. `PyDict_GetItemRef` distinguishes the two, which the
/// older `PyDict_GetItem` cannot: it swallows the error and reports a miss, so
/// the default would be returned where Python raises.
fn dictGetFast(self_obj: *c.PyObject, args: []const *Expr, context: *c.PyObject) ?*c.PyObject {
    const key = evalExpr(args[0], context) orelse return null;
    defer c.Py_DecRef(key);

    var found: ?*c.PyObject = null;
    const status = c.PyDict_GetItemRef(self_obj, key, &found);
    if (status < 0) {
        c.PyErr_Clear();
        return null;
    }
    if (status == 1) return found;

    // A miss yields the caller's default, or None when there is none — the
    // same answer `dict.get` gives.
    if (args.len == 2) return evalExpr(args[1], context) orelse py.pyNone();
    return py.pyNone();
}

const AffixKind = enum { starts, ends };

fn affixTest(name: []const u8) ?AffixKind {
    if (std.mem.eql(u8, name, "startswith")) return .starts;
    if (std.mem.eql(u8, name, "endswith")) return .ends;
    return null;
}

/// `s.startswith(p)` / `s.endswith(p)` for two exact strings.
///
/// Declines for anything else — a tuple of prefixes, a start/end offset, a
/// non-string receiver — all of which Python supports and this does not.
fn stringAffix(
    self_obj: *c.PyObject,
    arg_expr: *const Expr,
    context: *c.PyObject,
    kind: AffixKind,
) ?*c.PyObject {
    if (c.PyUnicode_CheckExact(self_obj) == 0) return null;
    const arg = evalExpr(arg_expr, context) orelse return null;
    defer c.Py_DecRef(arg);
    if (c.PyUnicode_CheckExact(arg) == 0) return null;

    var self_len: c.Py_ssize_t = 0;
    const self_ptr = c.PyUnicode_AsUTF8AndSize(self_obj, &self_len) orelse {
        c.PyErr_Clear();
        return null;
    };
    var affix_len: c.Py_ssize_t = 0;
    const affix_ptr = c.PyUnicode_AsUTF8AndSize(arg, &affix_len) orelse {
        c.PyErr_Clear();
        return null;
    };
    const haystack = self_ptr[0..@intCast(self_len)];
    const needle = affix_ptr[0..@intCast(affix_len)];
    // UTF-8 comparison is byte-exact for this: two strings are equal on a
    // prefix if and only if their encodings are, since UTF-8 is
    // self-synchronising and a code point boundary cannot fall mid-sequence.
    const matches = switch (kind) {
        .starts => std.mem.startsWith(u8, haystack, needle),
        .ends => std.mem.endsWith(u8, haystack, needle),
    };
    return if (matches) py.pyTrue() else py.pyFalse();
}

/// The general method call: resolve and invoke in one step, no bound method.
fn methodCallSlow(
    callee: *const Expr,
    self_obj: *c.PyObject,
    args: []const *Expr,
    context: *c.PyObject,
) ?*c.PyObject {
    const name = cachedName(callee.str_val) orelse return null;

    // args[0] is the receiver; the rest follow.
    var slots: [METHOD_CALL_MAX_ARGS + 1]?*c.PyObject = @splat(null);
    slots[0] = self_obj;
    var filled: usize = 1;
    defer {
        var i: usize = 1;
        while (i < filled) : (i += 1) {
            if (slots[i]) |v| c.Py_DecRef(v);
        }
    }
    for (args) |arg| {
        const value = evalExpr(arg, context) orelse return null;
        slots[filled] = value;
        filled += 1;
    }

    const result = c.PyObject_VectorcallMethod(
        name,
        @ptrCast(&slots[0]),
        filled | PY_VECTORCALL_ARGUMENTS_OFFSET,
        null,
    );
    if (result == null) {
        // A method call on NONE is an error, not a miss. `content.strip()`
        // where the content is null raises in Jinja — `'None' has no attribute
        // 'strip'` — and rendering nothing instead drops the turn from the
        // prompt without saying so. Nothing further down can resolve it
        // either, so there is no general path left to try.
        if (py.isNone(self_obj)) {
            abortRender();
            return null;
        }
        // Otherwise: not a method, or it raised. Clearing and returning null
        // lets the general path try, which keeps every existing behaviour
        // reachable.
        c.PyErr_Clear();
        return null;
    }
    return result;
}

/// The attribute names an exact `dict` actually has.
///
/// When a key is missing from a dictionary the resolver falls back to
/// `getattr`, which on a dict can only ever find one of these — and that
/// fallback is not free: it reaches `PyObject_GenericGetAttr`, which takes a
/// lock, and it runs for every optional variable a template mentions.
/// Templates mention plenty (`tools`, `add_generation_prompt`, fields only some
/// message shapes carry), so at eight threads it was 10,491 samples with the
/// mutex directly beneath it.
///
/// Comparing against this list is a few string compares with no Python call and
/// no lock, and it keeps `{{ d.items }}` — a bare method reference — working.
fn isDictMethodName(name: []const u8) bool {
    const names = [_][]const u8{
        "items",    "keys",  "values", "get",    "pop",
        "popitem",  "clear", "copy",   "update", "setdefault",
        "fromkeys",
    };
    for (names) |candidate| {
        if (std.mem.eql(u8, name, candidate)) return true;
    }
    return false;
}

/// Resolve a ROOT name the way a render does: this scope, then the enclosing
/// scopes, then engine globals. Any code that reaches into the context
/// directly for a top-level name must use this, or it will miss everything the
/// scope inherits rather than owns.
// ── Undefined ───────────────────────────────────────────────────────────────
//
// A VALUE, not an absence. Six rules describe what an undefined does, and a
// value is what can carry them through an operation:
//
//   - reading anything off it RAISES — subscript, slice, call, arithmetic,
//     ordering comparisons, the numeric tests and filters
//   - it is falsy and prints empty, so `and` / `or` yield IT and not a boolean
//   - it is an empty sequence to the collection filters: `count` 0, `list` []
//   - it stringifies to "" as a filter argument
//   - inside a container it stays undefined, and `tojson` refuses it
//   - `is callable` is true, `is ne(x)` is true
//
// A real Python type carries them, so CPython enforces most for free: `-x`,
// `x * 2`, `x[0]`, `x()` and `x.y` raise because the slots raise; `json.dumps`
// refuses a type it does not know; `bool()` is false and `str()` is empty;
// `len()` is 0 and iteration yields nothing, which is what the collection
// filters need. What remains is to HAND this value to an operation rather than
// a null — a short list of boundaries, not a rule per operator.
//
// `scripts/test_undefined_matrix.py` checks all six across every operation.
//
// One instance for the process. Identity is how the name-lookup funnels
// recognise it, so there must never be a second.

fn undefinedRaise() ?*c.PyObject {
    py.setError("UndefinedError: value is undefined", .{});
    return null;
}

fn undefRepr(_: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // What `pprint` prints, and what a container holding one shows.
    return py.newString("Undefined");
}

fn undefStr(_: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return py.newString("");
}

fn undefBool(_: ?*c.PyObject) callconv(.c) c_int {
    return 0;
}

fn undefLen(_: ?*c.PyObject) callconv(.c) c.Py_ssize_t {
    return 0;
}

/// Defining `tp_richcompare` without this leaves `tp_hash` NULL, which makes
/// the type UNHASHABLE — and a template using an undefined as a dict key then
/// fails with "unhashable type" where the reference simply builds the dict.
/// One instance, so one constant hash is the whole answer.
fn undefHash(_: ?*c.PyObject) callconv(.c) c.Py_hash_t {
    return 1;
}

fn undefIter(_: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const empty = c.PyTuple_New(0) orelse return null;
    defer c.Py_DecRef(empty);
    return c.PyObject_GetIter(empty);
}

fn undefSubscript(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return undefinedRaise();
}

fn undefCall(_: ?*c.PyObject, _: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return undefinedRaise();
}

fn undefGetAttr(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return undefinedRaise();
}

fn undefUnary(_: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return undefinedRaise();
}

fn undefBinary(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return undefinedRaise();
}

fn undefRichCompare(self: ?*c.PyObject, other: ?*c.PyObject, op: c_int) callconv(.c) ?*c.PyObject {
    // Equality answers; ORDERING raises. `{{ nope == 'x' }}` is false and
    // `{{ nope < 1 }}` is an error, which is the reference's split too.
    if (op == c.Py_EQ or op == c.Py_NE) {
        const same = self != null and other != null and self.? == other.?;
        const truth = if (op == c.Py_EQ) same else !same;
        return if (truth) py.pyTrue() else py.pyFalse();
    }
    return undefinedRaise();
}

var undefined_slots = [_]c.PyType_Slot{
    .{ .slot = c.Py_tp_repr, .pfunc = @ptrCast(@constCast(&undefRepr)) },
    .{ .slot = c.Py_tp_str, .pfunc = @ptrCast(@constCast(&undefStr)) },
    .{ .slot = c.Py_nb_bool, .pfunc = @ptrCast(@constCast(&undefBool)) },
    .{ .slot = c.Py_mp_length, .pfunc = @ptrCast(@constCast(&undefLen)) },
    .{ .slot = c.Py_tp_iter, .pfunc = @ptrCast(@constCast(&undefIter)) },
    .{ .slot = c.Py_mp_subscript, .pfunc = @ptrCast(@constCast(&undefSubscript)) },
    .{ .slot = c.Py_tp_call, .pfunc = @ptrCast(@constCast(&undefCall)) },
    .{ .slot = c.Py_tp_getattro, .pfunc = @ptrCast(@constCast(&undefGetAttr)) },
    .{ .slot = c.Py_tp_richcompare, .pfunc = @ptrCast(@constCast(&undefRichCompare)) },
    .{ .slot = c.Py_tp_hash, .pfunc = @ptrCast(@constCast(&undefHash)) },
    .{ .slot = c.Py_nb_negative, .pfunc = @ptrCast(@constCast(&undefUnary)) },
    .{ .slot = c.Py_nb_positive, .pfunc = @ptrCast(@constCast(&undefUnary)) },
    .{ .slot = c.Py_nb_absolute, .pfunc = @ptrCast(@constCast(&undefUnary)) },
    // Coercion refuses too, and refuses with OUR error rather than a
    // TypeError — which is what lets `int` and `float` tell "not a number"
    // apart from "not a value" and default for only the first.
    .{ .slot = c.Py_nb_int, .pfunc = @ptrCast(@constCast(&undefUnary)) },
    .{ .slot = c.Py_nb_float, .pfunc = @ptrCast(@constCast(&undefUnary)) },
    .{ .slot = c.Py_nb_index, .pfunc = @ptrCast(@constCast(&undefUnary)) },
    .{ .slot = c.Py_nb_add, .pfunc = @ptrCast(@constCast(&undefBinary)) },
    .{ .slot = c.Py_nb_subtract, .pfunc = @ptrCast(@constCast(&undefBinary)) },
    .{ .slot = c.Py_nb_multiply, .pfunc = @ptrCast(@constCast(&undefBinary)) },
    .{ .slot = c.Py_nb_true_divide, .pfunc = @ptrCast(@constCast(&undefBinary)) },
    .{ .slot = c.Py_nb_floor_divide, .pfunc = @ptrCast(@constCast(&undefBinary)) },
    .{ .slot = c.Py_nb_remainder, .pfunc = @ptrCast(@constCast(&undefBinary)) },
    .{ .slot = 0, .pfunc = null },
};

var undefined_spec = c.PyType_Spec{
    .name = "hyperdjango.Undefined",
    .basicsize = @sizeOf(c.PyObject),
    .itemsize = 0,
    .flags = c.Py_TPFLAGS_DEFAULT,
    .slots = &undefined_slots,
};

/// A unique object meaning "this name is undefined HERE", used to SHADOW an
/// outer binding of the same name.
///
/// A macro parameter is a local name in Jinja whether or not the call supplies
/// a value: `{{ f(m.content) }}` over a message with no content binds the
/// parameter to an undefined, and the body sees that — not the caller's
/// variable of the same name. Leaving it unbound instead let an enclosing
/// binding through, and a recursive schema renderer whose parameter shadowed
/// its own outer value recursed until the output was thousands of `List[`.
/// Binding None instead put the four characters `None` in the prompt.
///
/// One object for the process, created once and never released.
var undefined_marker: ?*c.PyObject = null;

/// An operand, or THE undefined value. Owned either way.
///
/// The OPERATION decides what an undefined operand means, not the call site.
/// That is what keeps one answer per operation rather than one per caller.
/// A filter that REFUSED its input.
///
/// A filter's exception PROPAGATES: the reference stops the render, and so
/// must this. Clearing the error and handing the input back instead turns
/// "int(x) failed" into "x", which renders as a plausible value and is not
/// one. Every filter that cannot produce a result ends here.
/// A filter's STRING argument, resolved.
///
/// Quoted means the literal text. Bare means a NAME, looked up in the context —
/// and a name that is not there contributes the empty string, which is what an
/// undefined stringifies to everywhere else.
/// The value as a STRING, the way the reference's string filters take it —
/// `soft_str`.
///
/// For the filters that coerce. Which ones those are is not a matter of taste:
/// `upper`, `trim`, `center`, `replace` and `wordcount` call `soft_str` in the
/// reference and so take anything; `indent` and `wordwrap` operate on the
/// value directly and so refuse a non-string. Reading UTF-8 off the input
/// without coercing conflates the two.
fn softStr(value: *c.PyObject) ?*c.PyObject {
    if (c.PyUnicode_Check(value) != 0) return py.incref(value);
    return c.PyObject_Str(value);
}

/// A filter argument as the VALUE it spells: a quoted part is that text
/// (unescaped), a bare one is a literal or an expression over the context
/// (`1`, `true`, `none`, `user_id`, `ids[0]`). Null with no exception when a
/// bare name does not resolve — callers decide what an absent argument means —
/// and null with the exception set when resolving it raised.
fn filterArgValue(arg: ?[]const u8, quoted: bool, context: ?*c.PyObject) ?*c.PyObject {
    const text = arg orelse return py.newString("");
    if (quoted) return filterArgString(arg, true, context);
    const ctx = context orelse return py.newString(text);
    return resolveArgValue(text, ctx);
}

fn filterArgString(arg: ?[]const u8, quoted: bool, context: ?*c.PyObject) ?*c.PyObject {
    const text = arg orelse return py.newString("");
    if (quoted) {
        // UNESCAPE what the serializer escaped. The splitter borrows its parts
        // from the raw text and so cannot rewrite them; the Python string is
        // built here anyway, which is the place that can.
        if (std.mem.findScalar(u8, text, '\\') == null) return py.newString(text);
        var unescaped: std.ArrayList(u8) = .empty;
        defer unescaped.deinit(allocator);
        var i: usize = 0;
        while (i < text.len) : (i += 1) {
            if (text[i] == '\\' and i + 1 < text.len and
                (text[i + 1] == '\\' or text[i + 1] == '\''))
            {
                i += 1;
            }
            unescaped.append(allocator, text[i]) catch return py.newString(text);
        }
        return py.newString(unescaped.items);
    }
    const ctx = context orelse return py.newString(text);
    const resolved = resolveArgValue(text, ctx) orelse {
        if (render_state.undefined_mode == .silent) return py.newString("");
        if (render_state.aborted or c.PyErr_Occurred() != null) return null;
        // Strict refuses to be text; debug is its description.
        const undef = undefinedMarker() orelse return null;
        defer c.Py_DecRef(undef);
        return c.PyObject_Str(undef);
    };
    if (c.PyUnicode_Check(resolved) != 0) return resolved;
    defer c.Py_DecRef(resolved);
    return c.PyObject_Str(resolved);
}

/// A uniformly chosen index below `n` (n > 0) from this thread's generator,
/// or null when the operating system would not seed it. A draw at or past the
/// largest multiple of `n` is drawn again, so no index is favoured.
fn randomIndexBelow(n: usize) ?usize {
    const max = std.math.maxInt(u64);
    const limit = max - (max % @as(u64, n));
    while (true) {
        // bounded: @sizeOf(u64) — one draw, filled and read as exactly one u64;
        // no length from the template or the caller reaches this buffer.
        var bytes: [8]u8 = undefined;
        if (!csprng.fill(&bytes)) return null;
        const draw = std.mem.readInt(u64, &bytes, .little);
        // bounded: the remainder is below n, a usize.
        if (draw < limit) return @intCast(draw % @as(u64, n));
    }
}

fn filterRefused() ?*c.PyObject {
    abortRender();
    return null;
}

/// A filter whose output could not be allocated: the render fails with a
/// MemoryError. Never a fragment left out and the rest rendered — output with
/// a piece missing reads as what the template said.
fn filterNoMemory() ?*c.PyObject {
    _ = c.PyErr_NoMemory();
    abortRender();
    return null;
}

/// The documented default for a numeric coercion, but only for the failures
/// that default is FOR — a value that is not a number. An undefined refuses
/// differently and that refusal travels, which is what stops "there is no such
/// value" from being rendered as the number 0.
fn numericFallback(fallback: ?*c.PyObject) ?*c.PyObject {
    const numeric = c.PyErr_ExceptionMatches(c.PyExc_TypeError) != 0 or
        c.PyErr_ExceptionMatches(c.PyExc_ValueError) != 0;
    if (!numeric) return filterRefused();
    c.PyErr_Clear();
    return fallback;
}

fn operandOrUndefined(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    return evalExpr(expr, context) orelse undefinedMarker();
}

/// `evalExpr`, with a miss turned into the strict or debug undefined right
/// where it missed, so what it raises or prints names THIS miss. Silent mode,
/// and an evaluation that raised, keep the null.
fn evalOrReported(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    if (evalExpr(expr, context)) |value| return value;
    if (render_state.undefined_mode == .silent) return null;
    if (render_state.aborted or c.PyErr_Occurred() != null) return null;
    return undefinedMarker();
}

/// THE undefined of the render's mode, a NEW reference: the silent singleton,
/// or — in strict and debug mode — a value carrying what the last lookup
/// missed (`undef_hint`), so what it raises or prints names that miss.
fn undefinedMarker() ?*c.PyObject {
    const mode = render_state.undefined_mode;
    if (mode == .silent) return silentUndefined();
    return reportingUndefinedFromHint(mode);
}

/// THE undefined of the render's mode for an answer that does not exist,
/// with Jinja2's hint for it — `No first item, sequence was empty.`,
/// `parameter 'a' was not provided`: what a strict one raises and a debug
/// one prints (`{{ undefined value printed: <hint> }}`). A NEW reference.
fn undefinedHinted(comptime fmt: []const u8, args: anytype) ?*c.PyObject {
    const mode = render_state.undefined_mode;
    if (mode == .silent) return silentUndefined();
    const tp_obj = reportingType(mode) orelse return null;
    // bounded: REFUSED_NAME_MAX — the one runtime piece a hint carries is a
    // name clipped by quotablePrefix; the rest is the literal format.
    var buf: [256 + REFUSED_NAME_MAX]u8 = undefined;
    // bounded: bufPrint refuses rather than writing past buf, and the refusal
    // is raised; the hint's one runtime piece is clipped to REFUSED_NAME_MAX.
    const text = std.mem.print(&buf, fmt, args) catch {
        py.setError("UndefinedError: undefined hint too long", .{});
        return null;
    };
    const message = py.newString(text) orelse return null;
    var display: ?*c.PyObject = null;
    if (mode == .debug) {
        display = c.PyUnicode_FromFormat("{{ undefined value printed: %U }}", message) orelse {
            c.Py_DecRef(message);
            return null;
        };
    }
    const tp: *c.PyTypeObject = @ptrCast(@alignCast(tp_obj));
    const obj = c.PyType_GenericAlloc(tp, 0) orelse {
        c.Py_DecRef(message);
        if (display) |d| c.Py_DecRef(d);
        return null;
    };
    const view = reportingView(obj);
    view.message = message;
    view.display = display;
    return obj;
}

/// The silent undefined. Returns a NEW reference; the process keeps one of
/// its own forever.
fn silentUndefined() ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, &undefined_marker, .acquire)) |m| return py.incref(m);
    // The type is created once and the singleton with it. A second instance
    // would still behave correctly for every operation — the slots do not
    // care — but the lookup funnels recognise this value by IDENTITY, so
    // there must not be one.
    const undef_type = c.PyType_FromSpec(&undefined_spec) orelse return null;
    defer c.Py_DecRef(undef_type);
    const fresh = c.PyObject_CallNoArgs(undef_type) orelse return null;
    if (@cmpxchgStrong(?*c.PyObject, &undefined_marker, null, fresh, .acq_rel, .acquire)) |existing| {
        c.Py_DecRef(fresh);
        return py.incref(existing.?);
    }
    return py.incref(fresh);
}

/// Is this the silent singleton — the SHADOW marker a scope binds for "this
/// name is undefined here"? A plain pointer comparison against a static.
inline fn isUndefinedMarker(obj: *c.PyObject) bool {
    return @atomicLoad(?*c.PyObject, &undefined_marker, .monotonic) == obj;
}

/// Is this an undefined of ANY mode — the silent singleton, a strict one or
/// a debug one? What `is defined`, `default` and the other questions about
/// definedness ask.
inline fn isUndefinedValue(obj: *c.PyObject) bool {
    if (isUndefinedMarker(obj)) return true;
    const tp: ?*c.PyObject = @ptrCast(c.Py_TYPE(obj));
    if (tp == null) return false;
    return tp == @atomicLoad(?*c.PyObject, &strict_undefined_type, .monotonic) or
        tp == @atomicLoad(?*c.PyObject, &debug_undefined_type, .monotonic);
}

// ── The reporting undefineds: strict and debug ──────────────────────────────
//
// Jinja2's StrictUndefined and DebugUndefined answer differently from the
// silent Undefined. Strict RAISES on every use the silent one answers —
// printing, truth, iteration, length, equality, membership, hashing — and
// debug PRINTS a description of what missed (`{{ nope }}`, `{{ no such
// element: list object[9] }}`) while answering everything else as the silent
// one does. Either way the answer depends on WHICH lookup missed, so in those
// modes a miss is its own value, carrying its text from the lookup that
// produced it through `~`, `or`, `{% set %}`, a macro argument or a filter;
// CPython's protocols then give each operation the reference's answer, as
// they give Jinja2's. The silent mode keeps its one singleton.

const ReportingUndefinedObject = extern struct {
    ob_base: c.PyObject,
    /// StrictUndefined's message — what a use raises. A strong reference.
    message: ?*c.PyObject,
    /// DebugUndefined's text — what printing a debug undefined shows. A
    /// strong reference; null on a strict one.
    display: ?*c.PyObject,
};

/// The two types, created once each and kept for the process. Identity is
/// how `isUndefinedValue` recognises their instances.
var strict_undefined_type: ?*c.PyObject = null;
var debug_undefined_type: ?*c.PyObject = null;

fn reportingView(self: ?*c.PyObject) *ReportingUndefinedObject {
    return @ptrCast(@alignCast(self.?));
}

/// Raise UndefinedError with this undefined's message.
fn reportingRaise(self: ?*c.PyObject) void {
    if (reportingView(self).message) |message| {
        _ = c.PyErr_Format(c.PyExc_RuntimeError, "UndefinedError: %U", message);
        return;
    }
    py.setError("UndefinedError: value is undefined", .{});
}

fn reportingDealloc(self: ?*c.PyObject) callconv(.c) void {
    const view = reportingView(self);
    if (view.message) |m| c.Py_DecRef(m);
    if (view.display) |d| c.Py_DecRef(d);
    const tp: *c.PyObject = @ptrCast(c.Py_TYPE(self.?));
    c.PyObject_Free(self);
    c.Py_DecRef(tp);
}

fn reportingRaiseObject(self: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    reportingRaise(self);
    return null;
}

fn reportingRaiseInt(self: ?*c.PyObject) callconv(.c) c_int {
    reportingRaise(self);
    return -1;
}

fn reportingRaiseSize(self: ?*c.PyObject) callconv(.c) c.Py_ssize_t {
    reportingRaise(self);
    return -1;
}

fn reportingRaiseHash(self: ?*c.PyObject) callconv(.c) c.Py_hash_t {
    reportingRaise(self);
    return -1;
}

fn reportingRaiseContains(self: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) c_int {
    reportingRaise(self);
    return -1;
}

fn reportingRaiseBinary(left: ?*c.PyObject, right: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // A number slot is called for either operand; the undefined is the one
    // whose type this is.
    const strict = @atomicLoad(?*c.PyObject, &strict_undefined_type, .monotonic);
    const debug = @atomicLoad(?*c.PyObject, &debug_undefined_type, .monotonic);
    const left_tp: ?*c.PyObject = if (left) |l| @ptrCast(c.Py_TYPE(l)) else null;
    const self = if (left_tp != null and (left_tp == strict or left_tp == debug)) left else right;
    reportingRaise(self);
    return null;
}

fn reportingRaiseCall(self: ?*c.PyObject, _: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    reportingRaise(self);
    return null;
}

/// `Undefined.__getattr__`: a dunder is looked up as usual (so `__class__`
/// answers and `__html__` is an AttributeError a probe reads as "no"),
/// anything else raises UndefinedError.
fn reportingGetAttr(self: ?*c.PyObject, name: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    if (name) |n| {
        if (c.PyUnicode_Check(n) != 0 and c.PyUnicode_GetLength(n) >= 2 and
            c.PyUnicode_ReadChar(n, 0) == '_' and c.PyUnicode_ReadChar(n, 1) == '_')
        {
            return c.PyObject_GenericGetAttr(self, n);
        }
    }
    reportingRaise(self);
    return null;
}

fn strictRichCompare(self: ?*c.PyObject, _: ?*c.PyObject, _: c_int) callconv(.c) ?*c.PyObject {
    // StrictUndefined's `__eq__` and `__ne__` fail as its ordering does.
    reportingRaise(self);
    return null;
}

fn debugStr(self: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    if (reportingView(self).display) |d| return py.incref(d);
    return py.newString("{{ undefined }}");
}

fn debugRichCompare(self: ?*c.PyObject, other: ?*c.PyObject, op: c_int) callconv(.c) ?*c.PyObject {
    // `Undefined.__eq__` is `type(self) is type(other)`: two debug
    // undefineds are equal, an undefined and a value are not. Ordering fails.
    if (op == c.Py_EQ or op == c.Py_NE) {
        const same = self != null and other != null and c.Py_TYPE(self.?) == c.Py_TYPE(other.?);
        const truth = if (op == c.Py_EQ) same else !same;
        return if (truth) py.pyTrue() else py.pyFalse();
    }
    reportingRaise(self);
    return null;
}

fn debugHash(_: ?*c.PyObject) callconv(.c) c.Py_hash_t {
    // Equal instances hash alike: every debug undefined equals every other.
    return 2;
}

/// The number slots both reporting types fail, as `Undefined` fails them.
// bounded: twelve slot entries written out in full at compile time; nothing
// at run time sizes or indexes this table.
const reporting_number_slots = [_]c.PyType_Slot{
    .{ .slot = c.Py_nb_negative, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_positive, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_absolute, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_int, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_float, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_index, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_add, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_nb_subtract, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_nb_multiply, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_nb_true_divide, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_nb_floor_divide, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_nb_remainder, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
};

var strict_undefined_slots = [_]c.PyType_Slot{
    .{ .slot = c.Py_tp_dealloc, .pfunc = @ptrCast(@constCast(&reportingDealloc)) },
    .{ .slot = c.Py_tp_repr, .pfunc = @ptrCast(@constCast(&undefRepr)) },
    .{ .slot = c.Py_tp_str, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_nb_bool, .pfunc = @ptrCast(@constCast(&reportingRaiseInt)) },
    .{ .slot = c.Py_mp_length, .pfunc = @ptrCast(@constCast(&reportingRaiseSize)) },
    .{ .slot = c.Py_tp_iter, .pfunc = @ptrCast(@constCast(&reportingRaiseObject)) },
    .{ .slot = c.Py_sq_contains, .pfunc = @ptrCast(@constCast(&reportingRaiseContains)) },
    .{ .slot = c.Py_mp_subscript, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_tp_call, .pfunc = @ptrCast(@constCast(&reportingRaiseCall)) },
    .{ .slot = c.Py_tp_getattro, .pfunc = @ptrCast(@constCast(&reportingGetAttr)) },
    .{ .slot = c.Py_tp_richcompare, .pfunc = @ptrCast(@constCast(&strictRichCompare)) },
    .{ .slot = c.Py_tp_hash, .pfunc = @ptrCast(@constCast(&reportingRaiseHash)) },
} ++ reporting_number_slots ++ [_]c.PyType_Slot{.{ .slot = 0, .pfunc = null }};

var debug_undefined_slots = [_]c.PyType_Slot{
    .{ .slot = c.Py_tp_dealloc, .pfunc = @ptrCast(@constCast(&reportingDealloc)) },
    .{ .slot = c.Py_tp_repr, .pfunc = @ptrCast(@constCast(&undefRepr)) },
    .{ .slot = c.Py_tp_str, .pfunc = @ptrCast(@constCast(&debugStr)) },
    .{ .slot = c.Py_nb_bool, .pfunc = @ptrCast(@constCast(&undefBool)) },
    .{ .slot = c.Py_mp_length, .pfunc = @ptrCast(@constCast(&undefLen)) },
    .{ .slot = c.Py_tp_iter, .pfunc = @ptrCast(@constCast(&undefIter)) },
    .{ .slot = c.Py_mp_subscript, .pfunc = @ptrCast(@constCast(&reportingRaiseBinary)) },
    .{ .slot = c.Py_tp_call, .pfunc = @ptrCast(@constCast(&reportingRaiseCall)) },
    .{ .slot = c.Py_tp_getattro, .pfunc = @ptrCast(@constCast(&reportingGetAttr)) },
    .{ .slot = c.Py_tp_richcompare, .pfunc = @ptrCast(@constCast(&debugRichCompare)) },
    .{ .slot = c.Py_tp_hash, .pfunc = @ptrCast(@constCast(&debugHash)) },
} ++ reporting_number_slots ++ [_]c.PyType_Slot{.{ .slot = 0, .pfunc = null }};

var strict_undefined_spec = c.PyType_Spec{
    .name = "hyperdjango.StrictUndefined",
    .basicsize = @sizeOf(ReportingUndefinedObject),
    .itemsize = 0,
    .flags = c.Py_TPFLAGS_DEFAULT,
    .slots = &strict_undefined_slots,
};

var debug_undefined_spec = c.PyType_Spec{
    .name = "hyperdjango.DebugUndefined",
    .basicsize = @sizeOf(ReportingUndefinedObject),
    .itemsize = 0,
    .flags = c.Py_TPFLAGS_DEFAULT,
    .slots = &debug_undefined_slots,
};

/// The mode's type, created on first use and kept for the process. Borrowed.
fn reportingType(mode: UndefinedMode) ?*c.PyObject {
    const slot = if (mode == .strict) &strict_undefined_type else &debug_undefined_type;
    if (@atomicLoad(?*c.PyObject, slot, .acquire)) |t| return t;
    const spec = if (mode == .strict) &strict_undefined_spec else &debug_undefined_spec;
    const fresh = c.PyType_FromSpec(spec) orelse return null;
    if (@cmpxchgStrong(?*c.PyObject, slot, null, fresh, .acq_rel, .acquire)) |existing| {
        c.Py_DecRef(fresh);
        return existing.?;
    }
    return fresh;
}

/// A strict or debug undefined for `key` missing off a receiver whose
/// Jinja2 type repr is `type_repr` (null: the root name `key`). A NEW
/// reference.
fn reportingUndefinedFor(mode: UndefinedMode, type_repr: ?*c.PyObject, key: *c.PyObject) ?*c.PyObject {
    const tp_obj = reportingType(mode) orelse return null;
    const message = undefinedMessageFor(type_repr, key) orelse return null;
    var display: ?*c.PyObject = null;
    if (mode == .debug) {
        display = if (type_repr) |t|
            c.PyUnicode_FromFormat("{{ no such element: %U[%R] }}", t, key)
        else
            c.PyUnicode_FromFormat("{{ %S }}", key);
        if (display == null) {
            c.Py_DecRef(message);
            return null;
        }
    }
    const tp: *c.PyTypeObject = @ptrCast(@alignCast(tp_obj));
    const obj = c.PyType_GenericAlloc(tp, 0) orelse {
        c.Py_DecRef(message);
        if (display) |d| c.Py_DecRef(d);
        return null;
    };
    const view = reportingView(obj);
    view.message = message;
    view.display = display;
    return obj;
}

/// A strict or debug undefined for the miss `undef_hint` records, or one
/// that names nothing when no miss is recorded. A NEW reference.
fn reportingUndefinedFromHint(mode: UndefinedMode) ?*c.PyObject {
    const hint = render_state.undef_hint;
    if (hint.key) |key| return reportingUndefinedFor(mode, hint.type_repr, key);
    const tp_obj = reportingType(mode) orelse return null;
    const tp: *c.PyTypeObject = @ptrCast(@alignCast(tp_obj));
    return c.PyType_GenericAlloc(tp, 0);
}

// ── Lookups: one rule for `a.b`, `a[k]` and `a[i:j]` ────────────────────────
//
// Jinja2's `environment.getattr` / `getitem` and its `Undefined`, which this
// engine follows in every undefined mode:
//
//   - a lookup on a DEFINED value that fails — `getattr` raising
//     AttributeError and the subscript fallback raising TypeError, a
//     LookupError or AttributeError, or the other way round for `a[k]` — is an
//     UNDEFINED, which prints empty (`silent`), raises when printed
//     (`strict`) or prints a description of itself (`debug`);
//   - any OTHER error the lookup raises (a property that raises ValueError) is
//     the render's error;
//   - a lookup ON an undefined raises UndefinedError, in every mode:
//     `Undefined.__getattr__` and `__getitem__` fail for all three classes.
//
// Undefined here is an absence (a null), so what Jinja2's object would say
// about itself is recorded beside it, in the modes that say it.

/// Who the last undefined of a lookup is: `key` read off a value of
/// `type_repr`, or — `type_repr` null — the root name `key`.
const UndefinedHint = struct {
    /// Jinja2's `object_type_repr` of the receiver, a new reference.
    type_repr: ?*c.PyObject = null,
    /// The name or key that was not there, a new reference.
    key: ?*c.PyObject = null,
};

/// What a lookup missed: a name or key written in the template, an integer
/// index, or a key object in hand.
const MissKey = union(enum) {
    text: []const u8,
    index: c.Py_ssize_t,
    object: *c.PyObject,

    /// The key as a Python object, a new reference.
    fn toObject(self: MissKey) ?*c.PyObject {
        return switch (self) {
            .text => |t| py.newString(t),
            .index => |i| c.PyLong_FromSsize_t(i),
            .object => |o| py.incref(o),
        };
    }
};

fn clearUndefinedHint() void {
    const hint = &render_state.undef_hint;
    if (hint.type_repr) |t| c.Py_DecRef(t);
    if (hint.key) |k| c.Py_DecRef(k);
    hint.* = .{};
}

/// Jinja2's `object_type_repr`: `None`, `Ellipsis`, `list object` for a
/// builtin, `module.Name object` for anything else. A new reference.
fn objectTypeRepr(obj: *c.PyObject) ?*c.PyObject {
    if (py.isNone(obj)) return py.newString("None");
    if (obj == @as(*c.PyObject, @ptrCast(&c._Py_EllipsisObject))) return py.newString("Ellipsis");
    const cls = c.Py_TYPE(obj);
    const name = c.PyType_GetName(cls) orelse return null;
    defer c.Py_DecRef(name);
    const module = c.PyType_GetModuleName(cls) orelse return null;
    defer c.Py_DecRef(module);
    if (c.PyUnicode_Check(module) != 0 and c.PyUnicode_EqualToUTF8(module, "builtins") != 0) {
        return c.PyUnicode_FromFormat("%U object", name);
    }
    return c.PyUnicode_FromFormat("%S.%U object", module, name);
}

/// Record the undefined a lookup produced: `key` read off `receiver`, or the
/// root name `key` when there is no receiver. Only in the modes that report
/// one; a failure to describe it leaves no hint and nothing pending.
fn noteUndefined(receiver: ?*c.PyObject, key: MissKey) void {
    if (render_state.undefined_mode == .silent) return;
    clearUndefinedHint();
    const key_obj = key.toObject() orelse {
        c.PyErr_Clear();
        return;
    };
    const type_repr = if (receiver) |r| (objectTypeRepr(r) orelse {
        c.PyErr_Clear();
        c.Py_DecRef(key_obj);
        return;
    }) else null;
    render_state.undef_hint = .{ .type_repr = type_repr, .key = key_obj };
}

/// Jinja2's `Undefined._undefined_message` for `key` off `type_repr`:
/// `'x' is undefined`, `list object has no element 9`,
/// `'dict object' has no attribute 'k'`. A new reference.
fn undefinedMessageFor(type_repr: ?*c.PyObject, key: *c.PyObject) ?*c.PyObject {
    const t = type_repr orelse return c.PyUnicode_FromFormat("%R is undefined", key);
    if (c.PyUnicode_Check(key) == 0) return c.PyUnicode_FromFormat("%U has no element %R", t, key);
    return c.PyUnicode_FromFormat("%R has no attribute %R", t, key);
}

/// Raise UndefinedError with Jinja2's message for a lookup that missed: what
/// a later read off that undefined raises. Always returns null.
fn raiseUndefinedLookup(receiver: ?*c.PyObject, key: MissKey) ?*c.PyObject {
    const key_obj = key.toObject() orelse return null;
    defer c.Py_DecRef(key_obj);
    const type_repr = if (receiver) |r| (objectTypeRepr(r) orelse return null) else null;
    defer if (type_repr) |t| c.Py_DecRef(t);
    const message = undefinedMessageFor(type_repr, key_obj) orelse return null;
    defer c.Py_DecRef(message);
    _ = c.PyErr_Format(c.PyExc_RuntimeError, "UndefinedError: %U", message);
    return null;
}

/// Raise UndefinedError for an undefined being USED (printed in strict mode,
/// read from): the recorded hint's message when there is one, `fallback`
/// otherwise.
fn raiseUndefinedUse(comptime fallback: []const u8, args: anytype) void {
    const hint = render_state.undef_hint;
    if (hint.key) |key| {
        if (undefinedMessageFor(hint.type_repr, key)) |message| {
            defer c.Py_DecRef(message);
            _ = c.PyErr_Format(c.PyExc_RuntimeError, "UndefinedError: %U", message);
            return;
        }
        c.PyErr_Clear();
    }
    py.setError("UndefinedError: " ++ fallback, args);
}

/// What `DebugUndefined.__str__` prints between its braces: the name, or
/// `no such element: list object[9]`. A new reference, or null with nothing
/// pending when there is no hint.
fn debugUndefinedText() ?*c.PyObject {
    const hint = render_state.undef_hint;
    const key = hint.key orelse return null;
    const text = if (hint.type_repr) |t|
        c.PyUnicode_FromFormat("{{ no such element: %U[%R] }}", t, key)
    else
        c.PyUnicode_FromFormat("{{ %S }}", key);
    if (text == null) c.PyErr_Clear();
    return text;
}

/// Is the pending exception one a lookup MISS raises — TypeError, a
/// LookupError (KeyError, IndexError) or AttributeError? Then it is cleared
/// and the lookup is an undefined. Anything else stays pending: it is the
/// render's error.
fn clearLookupMiss() bool {
    if (c.PyErr_Occurred() == null) return true;
    if (c.PyErr_ExceptionMatches(c.PyExc_TypeError) != 0 or
        c.PyErr_ExceptionMatches(c.PyExc_LookupError) != 0 or
        c.PyErr_ExceptionMatches(c.PyExc_AttributeError) != 0)
    {
        c.PyErr_Clear();
        return true;
    }
    return false;
}

/// The receiver of `a.b`, `a[k]` or `a[i:j]` evaluated to an undefined.
/// Reading anything off one raises in every mode; an error already raised or
/// recorded stands. Always returns null.
fn undefinedReceiver(receiver: *const Expr, what: []const u8) ?*c.PyObject {
    if (!render_state.aborted and c.PyErr_Occurred() == null) {
        if (render_state.undef_hint.key == null and receiver.type == .literal_var and receiver.var_path.parts.len > 0) {
            const parts = receiver.var_path.parts;
            py.setError("UndefinedError: '{s}' is undefined", .{quotablePrefix(parts[parts.len - 1], REFUSED_NAME_MAX)});
        } else {
            raiseUndefinedUse("cannot read {s} of an undefined value", .{quotablePrefix(what, REFUSED_NAME_MAX)});
        }
    }
    abortRender();
    return null;
}

/// `getattr(obj, name)` then `obj[name]`, as Jinja2's `environment.getattr`.
/// A new reference; null with nothing pending is the undefined (recorded),
/// null with an exception pending is the render's error.
fn lookupAttr(obj: *c.PyObject, name: []const u8) ?*c.PyObject {
    // A dict answers by key before anything else (a loop dict, a context): it
    // has no attributes to shadow a key but its own methods.
    if (py.isAnyDict(obj)) {
        if (dictGetName(obj, name)) |item| return item;
        // An exact dict without the key has nothing but its methods to offer,
        // so do not ask — the shortcut the path resolver takes.
        if (py.isAnyDictExact(obj) and !isDictMethodName(name)) {
            noteUndefined(obj, .{ .text = name });
            return null;
        }
    }
    const attr_name = cachedName(name) orelse return null;
    var result: ?*c.PyObject = null;
    if (c.PyObject_GetOptionalAttr(obj, attr_name, &result) < 0) return null;
    if (result) |found| return found;
    // Then SUBSCRIPT, Jinja's second attempt for `a.b`: `dict.from_keys` is
    // not a method, so the getattr fails and `dict['from_keys']` succeeds as
    // a generic alias whose call invokes `dict(...)`.
    if (c.PyObject_GetItem(obj, attr_name)) |via_item| return via_item;
    if (!clearLookupMiss()) return null;
    noteUndefined(obj, .{ .text = name });
    return null;
}

/// `obj[key]` then, for a string key, `getattr(obj, key)`, as Jinja2's
/// `environment.getitem`. Same result contract as `lookupAttr`.
fn lookupItem(obj: *c.PyObject, key: *c.PyObject) ?*c.PyObject {
    // An undefined KEY is one nothing is stored under. Handing it to the
    // subscript would raise its own UndefinedError from `__index__`, where the
    // reference's Undefined has no `__index__` and the lookup simply misses.
    if (isUndefinedValue(key)) {
        noteUndefined(obj, .{ .object = key });
        return null;
    }
    if (py.isAnyDictExact(obj)) {
        var found: ?*c.PyObject = null;
        const status = c.PyDict_GetItemRef(obj, key, &found);
        if (status > 0) return found;
        if (status < 0 and !clearLookupMiss()) return null;
    } else if (c.PyObject_GetItem(obj, key)) |item| {
        return item;
    } else if (!clearLookupMiss()) {
        return null;
    }
    if (c.PyUnicode_Check(key) != 0) {
        var len: c.Py_ssize_t = 0;
        const ptr = c.PyUnicode_AsUTF8AndSize(key, &len) orelse {
            if (!clearLookupMiss()) return null;
            noteUndefined(obj, .{ .object = key });
            return null;
        };
        // checked: a str's UTF-8 length is a non-negative Py_ssize_t.
        const text = ptr[0..@intCast(len)];
        // The sandbox refuses the attribute half of `x['__class__']` as it
        // refuses `x.__class__`: an undefined, never the attribute.
        const exact_dict_key = py.isAnyDictExact(obj) and !isDictMethodName(text);
        if (!exact_dict_key and !isSandboxBlocked(text)) {
            var attr: ?*c.PyObject = null;
            if (c.PyObject_GetOptionalAttr(obj, key, &attr) < 0) return null;
            if (attr) |found| return found;
        }
    }
    noteUndefined(obj, .{ .object = key });
    return null;
}

// ── Markup: text that is already HTML ───────────────────────────────────────
//
// `|e`, `|escape`, `|forceescape` and `|safe` produce MARKUP in the reference:
// a `str` subclass whose text is HTML, which autoescape writes as it stands,
// which `escape` leaves alone, and which escapes whatever plain text is joined
// to it. The engine had no such value, so `escape` was a no-op that relied on
// the ambient autoescape to do its work later — and with autoescape off,
// `{{ x|e }}` wrote `<script>` verbatim. A value that is markup has to SAY so,
// because it travels: through `{% set %}`, a concatenation, a filter argument,
// a macro parameter. `SafeText` is that value. It carries `__html__`, so every
// consumer of the protocol (Django's `conditional_escape`, markupsafe, this
// engine's own `writeValue`) treats it as markup, and it is a `str`, so
// everything else treats it as text.

fn safeTextHtml(self: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return py.incref(self orelse return null);
}

// bounded: `__html__`, markupsafe's overridden str methods and the
// terminator, written out in full at compile time.
var safe_text_methods = [_]c.PyMethodDef{
    .{
        .ml_name = "__html__",
        .ml_meth = @ptrCast(&safeTextHtml),
        .ml_flags = c.METH_NOARGS,
        .ml_doc = "The markup itself: this text is already HTML.",
    },
    markupMethodDef("capitalize", .text),
    markupMethodDef("title", .text),
    markupMethodDef("lower", .text),
    markupMethodDef("upper", .text),
    markupMethodDef("replace", .text_escape_second),
    markupMethodDef("ljust", .text_escape_second),
    markupMethodDef("rjust", .text_escape_second),
    markupMethodDef("lstrip", .text),
    markupMethodDef("rstrip", .text),
    markupMethodDef("center", .text_escape_second),
    markupMethodDef("strip", .text),
    markupMethodDef("translate", .text),
    markupMethodDef("expandtabs", .text),
    markupMethodDef("swapcase", .text),
    markupMethodDef("zfill", .text),
    markupMethodDef("casefold", .text),
    markupMethodDef("removeprefix", .text),
    markupMethodDef("removesuffix", .text),
    markupMethodDef("partition", .tuple),
    markupMethodDef("rpartition", .tuple),
    markupMethodDef("join", .join),
    markupMethodDef("split", .list),
    markupMethodDef("rsplit", .list),
    markupMethodDef("splitlines", .list),
    markupMethodDef("format", .format),
    markupMethodDef("format_map", .format),
    .{ .ml_name = null, .ml_meth = null, .ml_flags = 0, .ml_doc = null },
};

/// `markup + text` and `text + markup` escape the plain side, as markupsafe's
/// `Markup.__add__` / `__radd__` do: joining plain text to markup must not
/// smuggle the plain text in as HTML. Anything that is neither text nor markup
/// is not ours to add.
fn safeTextAdd(a: ?*c.PyObject, b: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const left = a orelse return null;
    const right = b orelse return null;
    const other = if (isSafeText(left)) right else left;
    if (c.PyUnicode_Check(other) == 0 and !hasHtml(other)) {
        return py.incref(@ptrCast(&c._Py_NotImplementedStruct));
    }
    const left_text = markupText(left) orelse return null;
    defer c.Py_DecRef(left_text);
    const right_text = markupText(right) orelse return null;
    defer c.Py_DecRef(right_text);
    const joined = c.PyUnicode_Concat(left_text, right_text) orelse return null;
    defer c.Py_DecRef(joined);
    return newSafeText(joined);
}

// ── Markup's str methods return markup ──────────────────────────────────────
//
// markupsafe's `Markup` overrides the `str` methods whose result is still the
// same text — case, whitespace, padding, replacement, splitting, joining,
// formatting, indexing — to return `Markup`, escaping whatever plain text
// they bring in. Without the same overrides `m().strip()` of a macro's output
// was a plain `str` and was escaped a second time. Exactly markupsafe's set is
// overridden, and nothing else: `count`, `find`, `startswith`, `encode` and
// the rest answer as `str` does.

/// What an overridden method does with its arguments and its result.
const MarkupShape = enum {
    /// The result is markup.
    text,
    /// The result is markup; positional argument 1 — `replace`'s new text,
    /// `center`/`ljust`/`rjust`'s fill character — is escaped first.
    text_escape_second,
    /// `join`: every element of the iterable is escaped first.
    join,
    /// A list of markup: `split`, `rsplit`, `splitlines`.
    list,
    /// A tuple of markup: `partition`, `rpartition`.
    tuple,
    /// `format` / `format_map`: every value formatted in is escaped.
    format,
};

/// The most arguments an overridden `str` method takes — `replace(old, new,
/// count)` — with one to spare; more is refused before a buffer is touched.
const MARKUP_METHOD_ARGS_MAX: usize = 4;

/// `str.<name>`, the method descriptor, resolved once for the process and
/// pinned. Calling it with the SafeText as its first argument runs `str`'s own
/// method, never the override.
fn strMethodDescriptor(comptime name: [:0]const u8) ?*c.PyObject {
    // One cache per method: the struct names `name`, so each instantiation is
    // its own type (one that captured nothing would be shared by all).
    const Cache = struct {
        const method_name = name;
        var descriptor: ?*c.PyObject = null;
    };
    if (@atomicLoad(?*c.PyObject, &Cache.descriptor, .acquire)) |d| return d;
    const key = cachedName(name) orelse return null;
    const fresh = c.PyObject_GetAttr(@ptrCast(&c.PyUnicode_Type), key) orelse return null;
    lifetime.pin(fresh);
    if (@cmpxchgStrong(?*c.PyObject, &Cache.descriptor, null, fresh, .acq_rel, .acquire)) |existing| {
        return existing.?;
    }
    return fresh;
}

/// `result` as markup when it is text. Consumes `result`.
fn markupResult(result: *c.PyObject) ?*c.PyObject {
    if (c.PyUnicode_Check(result) == 0 or isSafeText(result)) return result;
    defer c.Py_DecRef(result);
    return newSafeText(result);
}

/// Every element of the list `str.split` just returned, as markup. Consumes
/// `list` and returns it.
fn markupList(list: *c.PyObject) ?*c.PyObject {
    const count = c.PyList_Size(list);
    var i: c.Py_ssize_t = 0;
    while (i < count) : (i += 1) {
        // local: `list` is the list the str method returned to this call alone.
        const item = c.PyList_GetItem(list, i) orelse {
            c.Py_DecRef(list);
            return null;
        };
        const wrapped = newSafeText(item) orelse {
            c.Py_DecRef(list);
            return null;
        };
        _ = c.PyList_SetItem(list, i, wrapped); // SetItem steals `wrapped`
    }
    return list;
}

/// The tuple `str.partition` just returned, its parts as markup. Consumes
/// `tuple`.
fn markupTuple(tuple: *c.PyObject) ?*c.PyObject {
    defer c.Py_DecRef(tuple);
    const count = c.PyTuple_Size(tuple);
    const out = c.PyTuple_New(count) orelse return null;
    var i: c.Py_ssize_t = 0;
    while (i < count) : (i += 1) {
        // local: `tuple` is the tuple the str method returned to this call alone.
        const item = c.PyTuple_GetItem(tuple, i) orelse {
            c.Py_DecRef(out);
            return null;
        };
        const wrapped = newSafeText(item) orelse {
            c.Py_DecRef(out);
            return null;
        };
        _ = c.PyTuple_SetItem(out, i, wrapped); // SetItem steals `wrapped`
    }
    return out;
}

/// `map(Markup.escape, iterable)` as a list, for `join`.
fn escapedList(iterable: *c.PyObject) ?*c.PyObject {
    const iterator = c.PyObject_GetIter(iterable) orelse return null;
    defer c.Py_DecRef(iterator);
    const out = c.PyList_New(0) orelse return null;
    while (c.PyIter_Next(iterator)) |item| {
        defer c.Py_DecRef(item);
        const escaped = markupText(item) orelse {
            c.Py_DecRef(out);
            return null;
        };
        defer c.Py_DecRef(escaped);
        if (c.PyList_Append(out, escaped) != 0) {
            c.Py_DecRef(out);
            return null;
        }
    }
    if (c.PyErr_Occurred() != null) {
        c.Py_DecRef(out);
        return null;
    }
    return out;
}

const MarkupMethodFn = *const fn (?*c.PyObject, [*c]const ?*c.PyObject, c.Py_ssize_t, ?*c.PyObject) callconv(.c) ?*c.PyObject;

/// SafeText's override of `str.<name>`, shaped as markupsafe's.
fn markupMethod(comptime name: [:0]const u8, comptime shape: MarkupShape) MarkupMethodFn {
    return &struct {
        fn call(self_obj: ?*c.PyObject, args: [*c]const ?*c.PyObject, nargs: c.Py_ssize_t, kwnames: ?*c.PyObject) callconv(.c) ?*c.PyObject {
            const self = self_obj orelse return null;
            const method = strMethodDescriptor(name) orelse return null;
            // checked: CPython passes a non-negative positional count and a
            // keyword-name tuple, whose size is non-negative.
            const positional: usize = @intCast(nargs);
            const keywords: usize = if (kwnames) |k| @intCast(c.PyTuple_Size(k)) else 0;
            const total = positional + keywords;
            if (total > MARKUP_METHOD_ARGS_MAX) {
                // checked: `total` is at most two CPython counts summed, each a Py_ssize_t.
                _ = c.PyErr_Format(c.PyExc_TypeError, "%s() takes at most %d arguments (%zd given)", name.ptr, @as(c_int, MARKUP_METHOD_ARGS_MAX), @as(c.Py_ssize_t, @intCast(total)));
                return null;
            }
            // bounded: total <= MARKUP_METHOD_ARGS_MAX (refused above), plus one slot for self.
            var argv: [MARKUP_METHOD_ARGS_MAX + 1]?*c.PyObject = @splat(null);
            var owned: [MARKUP_METHOD_ARGS_MAX + 1]?*c.PyObject = @splat(null);
            defer for (owned) |maybe| {
                if (maybe) |v| c.Py_DecRef(v);
            };
            argv[0] = self;
            for (0..total) |i| argv[i + 1] = args[i];
            switch (shape) {
                .text_escape_second => if (positional >= 2) {
                    const escaped = markupText(args[1].?) orelse return null;
                    owned[2] = escaped;
                    argv[2] = escaped;
                },
                .join => if (positional >= 1) {
                    const escaped = escapedList(args[0].?) orelse return null;
                    owned[1] = escaped;
                    argv[1] = escaped;
                },
                .format => for (0..total) |i| {
                    const wrapped = escapeFormatArg(args[i].?) orelse return null;
                    owned[i + 1] = wrapped;
                    argv[i + 1] = wrapped;
                },
                .text, .list, .tuple => {},
            }
            const result = c.PyObject_Vectorcall(method, &argv, positional + 1, kwnames) orelse return null;
            return switch (shape) {
                .list => markupList(result),
                .tuple => markupTuple(result),
                .text, .text_escape_second, .join, .format => markupResult(result),
            };
        }
    }.call;
}

fn markupMethodDef(comptime name: [:0]const u8, comptime shape: MarkupShape) c.PyMethodDef {
    return .{
        .ml_name = name.ptr,
        .ml_meth = @ptrCast(@constCast(markupMethod(name, shape))),
        .ml_flags = c.METH_FASTCALL | c.METH_KEYWORDS,
        .ml_doc = "As str's, returning markup (markupsafe's Markup does the same).",
    };
}

/// `markup[i]` and `markup[i:j]` are markup, as `Markup.__getitem__` makes
/// them: `m()[1:]` of a macro's output is not escaped a second time.
fn safeTextSubscript(self_obj: ?*c.PyObject, key_obj: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const self = self_obj orelse return null;
    const key = key_obj orelse return null;
    const subscript = c.PyUnicode_Type.tp_as_mapping.*.mp_subscript.?;
    return markupResult(subscript(self, key) orelse return null);
}

/// The sequence-protocol form of the same, which `PySequence_GetItem` uses.
fn safeTextItem(self_obj: ?*c.PyObject, index: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    const self = self_obj orelse return null;
    const item = c.PyUnicode_Type.tp_as_sequence.*.sq_item.?;
    return markupResult(item(self, index) orelse return null);
}

// ── A value formatted into markup is escaped ────────────────────────────────
//
// `Markup.format` runs an EscapeFormatter: each field's value is formatted
// and then escaped, and a value with `__html__` is taken as it is. `str.format`
// has no hook for that, so each argument goes in wrapped: a tuple subclass
// holding the value as its one item, whose `__format__` escapes and whose
// attribute and item reads wrap what they read, so `{0.name}` and `{0[k]}`
// are escaped too. `str()` and `repr()` of one (the `!s` / `!r` conversions)
// are the escaped text.

/// The value a format argument wraps, borrowed.
fn formatArgValue(self: *c.PyObject) ?*c.PyObject {
    // local: a format argument is a one-item tuple built by `escapeFormatArg`.
    return c.PyTuple_GetItem(self, 0);
}

/// `EscapeFormatter.format_field`: `__html_format__` when the value has one,
/// the markup itself for `__html__` (which takes no format spec), and
/// otherwise `format(value, spec)` escaped.
fn formatArgFormat(self_obj: ?*c.PyObject, spec_obj: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const self = self_obj orelse return null;
    const spec = spec_obj orelse return null;
    const value = formatArgValue(self) orelse return null;
    const html_format_name = cachedName("__html_format__") orelse return null;
    var html_format: ?*c.PyObject = null;
    if (c.PyObject_GetOptionalAttr(value, html_format_name, &html_format) < 0) return null;
    const rendered = if (html_format) |method| blk: {
        defer c.Py_DecRef(method);
        break :blk c.PyObject_CallOneArg(method, spec) orelse return null;
    } else if (isMarkupValue(value)) blk: {
        if (c.PyUnicode_Check(spec) != 0 and c.PyUnicode_GetLength(spec) > 0) {
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "Format specifier %R given, but %R does not define __html_format__. A class that defines __html__ must define __html_format__ to work with format specifiers.",
                spec,
                @as(*c.PyObject, @ptrCast(c.Py_TYPE(value))),
            );
            return null;
        }
        break :blk markupText(value) orelse return null;
    } else (c.PyObject_Format(value, spec) orelse return null);
    defer c.Py_DecRef(rendered);
    return markupText(rendered);
}

/// `{0.name}`: the attribute, wrapped in turn.
fn formatArgGetAttr(self_obj: ?*c.PyObject, name: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const value = formatArgValue(self_obj orelse return null) orelse return null;
    const attr = c.PyObject_GetAttr(value, name) orelse return null;
    defer c.Py_DecRef(attr);
    return escapeFormatArg(attr);
}

/// `{0[key]}`: the item, wrapped in turn.
fn formatArgSubscript(self_obj: ?*c.PyObject, key: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const value = formatArgValue(self_obj orelse return null) orelse return null;
    const item = c.PyObject_GetItem(value, key) orelse return null;
    defer c.Py_DecRef(item);
    return escapeFormatArg(item);
}

/// `{0[1]}` reaches the item by the sequence protocol, which would otherwise
/// answer with the tuple's own item — the raw value, unescaped.
fn formatArgItem(self_obj: ?*c.PyObject, index: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    const value = formatArgValue(self_obj orelse return null) orelse return null;
    const item = c.PySequence_GetItem(value, index) orelse return null;
    defer c.Py_DecRef(item);
    return escapeFormatArg(item);
}

/// `{0!s}`: the value's `str()`, escaped.
fn formatArgStr(self_obj: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const value = formatArgValue(self_obj orelse return null) orelse return null;
    const text = c.PyObject_Str(value) orelse return null;
    defer c.Py_DecRef(text);
    return markupText(text);
}

/// `{0!r}`: the value's `repr()`, escaped.
fn formatArgRepr(self_obj: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const value = formatArgValue(self_obj orelse return null) orelse return null;
    const text = c.PyObject_Repr(value) orelse return null;
    defer c.Py_DecRef(text);
    return markupText(text);
}

// bounded: the one method and its terminator, written out in full at compile time.
var format_arg_methods = [_]c.PyMethodDef{
    .{
        .ml_name = "__format__",
        .ml_meth = @ptrCast(&formatArgFormat),
        .ml_flags = c.METH_O,
        .ml_doc = "The value formatted, then escaped.",
    },
    .{ .ml_name = null, .ml_meth = null, .ml_flags = 0, .ml_doc = null },
};

// bounded: the six slots and their terminator, written out in full at compile time.
var format_arg_slots = [_]c.PyType_Slot{
    .{ .slot = c.Py_tp_methods, .pfunc = @ptrCast(&format_arg_methods) },
    .{ .slot = c.Py_tp_getattro, .pfunc = @ptrCast(@constCast(&formatArgGetAttr)) },
    .{ .slot = c.Py_mp_subscript, .pfunc = @ptrCast(@constCast(&formatArgSubscript)) },
    .{ .slot = c.Py_sq_item, .pfunc = @ptrCast(@constCast(&formatArgItem)) },
    .{ .slot = c.Py_tp_str, .pfunc = @ptrCast(@constCast(&formatArgStr)) },
    .{ .slot = c.Py_tp_repr, .pfunc = @ptrCast(@constCast(&formatArgRepr)) },
    .{ .slot = 0, .pfunc = null },
};

var format_arg_spec = c.PyType_Spec{
    .name = "hyperdjango._MarkupFormatArg",
    // Zero inherits `tuple`'s layout: the value is the tuple's one item.
    .basicsize = 0,
    .itemsize = 0,
    .flags = c.Py_TPFLAGS_DEFAULT | c.Py_TPFLAGS_IMMUTABLETYPE,
    .slots = &format_arg_slots,
};

var format_arg_type: ?*c.PyObject = null;

fn formatArgType() ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, &format_arg_type, .acquire)) |t| return t;
    const bases = c.PyTuple_Pack(1, @as(*c.PyObject, @ptrCast(&c.PyTuple_Type))) orelse return null;
    defer c.Py_DecRef(bases);
    const fresh = c.PyType_FromSpecWithBases(&format_arg_spec, bases) orelse return null;
    lifetime.pin(fresh);
    if (@cmpxchgStrong(?*c.PyObject, &format_arg_type, null, fresh, .acq_rel, .acquire)) |existing| {
        return existing.?;
    }
    return fresh;
}

/// `value` wrapped for `Markup.format`. A new reference.
fn escapeFormatArg(value: *c.PyObject) ?*c.PyObject {
    const t = formatArgType() orelse return null;
    const items = c.PyTuple_Pack(1, value) orelse return null;
    defer c.Py_DecRef(items);
    return c.PyObject_CallOneArg(t, items);
}

// bounded: the slots and their terminator, written out in full at compile time.
var safe_text_slots = [_]c.PyType_Slot{
    .{ .slot = c.Py_tp_methods, .pfunc = @ptrCast(&safe_text_methods) },
    .{ .slot = c.Py_nb_add, .pfunc = @ptrCast(@constCast(&safeTextAdd)) },
    .{ .slot = c.Py_mp_subscript, .pfunc = @ptrCast(@constCast(&safeTextSubscript)) },
    .{ .slot = c.Py_sq_item, .pfunc = @ptrCast(@constCast(&safeTextItem)) },
    .{ .slot = 0, .pfunc = null },
};

var safe_text_spec = c.PyType_Spec{
    .name = "hyperdjango.SafeText",
    // Zero inherits `str`'s layout: a SafeText IS a str, with no field of its own.
    .basicsize = 0,
    .itemsize = 0,
    .flags = c.Py_TPFLAGS_DEFAULT | c.Py_TPFLAGS_IMMUTABLETYPE,
    .slots = &safe_text_slots,
};

/// The markup type, created once for the process and pinned: every SafeText
/// instance references its type, and on the free-threaded build a type that
/// every render thread counts is one cache line shared by all of them.
var safe_text_type: ?*c.PyObject = null;

fn safeTextType() ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, &safe_text_type, .acquire)) |t| return t;
    const bases = c.PyTuple_Pack(1, @as(*c.PyObject, @ptrCast(&c.PyUnicode_Type))) orelse return null;
    defer c.Py_DecRef(bases);
    const fresh = c.PyType_FromSpecWithBases(&safe_text_spec, bases) orelse return null;
    lifetime.pin(fresh);
    if (@cmpxchgStrong(?*c.PyObject, &safe_text_type, null, fresh, .acq_rel, .acquire)) |existing| {
        // Another thread created it first. Ours is pinned and simply unused.
        return existing.?;
    }
    return fresh;
}

/// Is this a SafeText? One pointer comparison; false before the type exists,
/// which is right — nothing can be one yet.
inline fn isSafeText(obj: *c.PyObject) bool {
    const t = @atomicLoad(?*c.PyObject, &safe_text_type, .monotonic) orelse return false;
    return @as(*c.PyObject, @ptrCast(c.Py_TYPE(obj))) == t;
}

/// A new SafeText holding `text`'s characters.
fn newSafeText(text: *c.PyObject) ?*c.PyObject {
    const t = safeTextType() orelse return null;
    return c.PyObject_CallOneArg(t, text);
}

/// Does `obj` speak the `__html__` protocol? A lookup that raises is a no.
fn hasHtml(obj: *c.PyObject) bool {
    if (isUndefinedValue(obj)) return false;
    const name = cachedName("__html__") orelse {
        c.PyErr_Clear();
        return false;
    };
    var attr: ?*c.PyObject = null;
    const rc = c.PyObject_GetOptionalAttr(obj, name, &attr);
    if (attr) |a| c.Py_DecRef(a);
    if (rc < 0) c.PyErr_Clear();
    return rc > 0;
}

/// Is this value markup — text that is already HTML? An exact `str` never
/// is, and is answered without a lookup; a SafeText always is.
fn isMarkupValue(obj: *c.PyObject) bool {
    if (c.PyUnicode_CheckExact(obj) != 0) return false;
    if (isSafeText(obj)) return true;
    return hasHtml(obj);
}

/// The value's text, HTML-escaped, as an exact `str`: what `escape` does to
/// plain text, and what `forceescape` does to markup as well.
fn escapedStr(value: *c.PyObject) ?*c.PyObject {
    const text = if (c.PyUnicode_Check(value) != 0) py.incref(value) else (c.PyObject_Str(value) orelse return null);
    defer c.Py_DecRef(text);
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(text, &len) orelse return null;
    const data = ptr[0..@intCast(len)];
    if (std.mem.findAny(u8, data, "&<>\"'") == null) {
        if (c.PyUnicode_CheckExact(text) != 0) return py.incref(text);
        return py.newString(data);
    }
    var buf: std.ArrayList(u8) = .empty;
    defer buf.deinit(allocator);
    buf.ensureTotalCapacity(allocator, data.len + data.len / 4 + 16) catch return c.PyErr_NoMemory();
    htmlEscapeAppend(&buf, data) catch return c.PyErr_NoMemory();
    return py.newString(buf.items);
}

/// The HTML a value contributes when it is joined to markup: markup's own
/// text, anything else's text escaped. A new reference to a `str`.
fn markupText(value: *c.PyObject) ?*c.PyObject {
    if (isSafeText(value)) return py.incref(value);
    if (c.PyUnicode_CheckExact(value) == 0 and hasHtml(value)) {
        return c.PyObject_CallMethodNoArgs(value, pynames.get(.__html__));
    }
    return escapedStr(value);
}

/// Text a template body rendered, as a value: markup when it rendered under
/// autoescape — its variables are already escaped, so it is HTML — and plain
/// text otherwise. What a `{% set %}` capture, `caller()` and a macro called
/// as a value hand back, as the reference's `Markup(concat(...))` does.
fn renderedText(text: []const u8, autoescape: bool) ?*c.PyObject {
    const plain = py.newString(text) orelse return null;
    if (!autoescape) return plain;
    defer c.Py_DecRef(plain);
    return newSafeText(plain);
}

/// `escape`: markup is returned as it is — escaping it again would show the
/// reader `&amp;lt;` — and anything else becomes markup of its escaped text.
fn markupEscape(value: *c.PyObject) ?*c.PyObject {
    if (isMarkupValue(value)) return py.incref(value);
    const escaped = escapedStr(value) orelse return filterRefused();
    defer c.Py_DecRef(escaped);
    return newSafeText(escaped) orelse filterRefused();
}

/// `forceescape`: the value's text escaped even when it is already markup.
fn markupForceEscape(value: *c.PyObject) ?*c.PyObject {
    const escaped = escapedStr(value) orelse return filterRefused();
    defer c.Py_DecRef(escaped);
    return newSafeText(escaped) orelse filterRefused();
}

/// `safe`: the value's text, declared markup, unescaped.
fn markupSafe(value: *c.PyObject) ?*c.PyObject {
    if (isMarkupValue(value)) return py.incref(value);
    const text = if (c.PyUnicode_Check(value) != 0) py.incref(value) else (c.PyObject_Str(value) orelse return filterRefused());
    defer c.Py_DecRef(text);
    return newSafeText(text) orelse filterRefused();
}

/// Is a filter's result markup, given whether its input was?
///
/// The reference's answer, filter by filter: `escape`, `forceescape` and
/// `safe` always produce markup; `tojson`, `xmlattr` and `urlize` escape their
/// own output and hand it back as markup when autoescape is on; the filters
/// that run a string method on their input (`upper`, `lower`, `capitalize`,
/// `trim`, `center`, `truncate`, `indent`, `string`, `default`, `format`, and
/// `replace` under autoescape) keep markup markup, because `Markup`'s methods
/// return `Markup`. Every other filter returns plain text — `title`,
/// `striptags`, `wordwrap`, a registered Python filter's `str` — and plain
/// text is escaped on output like any other, which is what the reference does
/// with it.
fn markupAfter(filter_id: i32, input_markup: bool, result: *c.PyObject) bool {
    if (isSafeText(result)) return true;
    if (c.PyUnicode_Check(result) == 0) return false;
    const autoescape = render_state.autoescape;
    return switch (filter_id) {
        FILTER_ESCAPE, FILTER_FORCEESCAPE, FILTER_SAFE => true,
        FILTER_TOJSON, FILTER_XMLATTR, FILTER_URLIZE => autoescape,
        FILTER_UPPER, FILTER_LOWER, FILTER_CAPITALIZE, FILTER_TRIM, FILTER_CENTER, FILTER_TRUNCATE, FILTER_INDENT, FILTER_STRING, FILTER_DEFAULT, FILTER_FORMAT => input_markup,
        FILTER_REPLACE => input_markup and autoescape,
        else => false,
    };
}

/// `result` as markup when `markup` says it is: an exact `str` becomes a
/// SafeText, anything else is returned as it is. Consumes `result`.
fn asMarkupIf(result: *c.PyObject, markup: bool) ?*c.PyObject {
    if (!markup or c.PyUnicode_CheckExact(result) == 0) return result;
    defer c.Py_DecRef(result);
    return newSafeText(result) orelse filterRefused();
}

/// Is this concatenation operand markup? Asked of every `~` operand, so an
/// exact `str` — nearly every operand — is answered by one check, and only a
/// `str` subclass pays the `__html__` lookup.
fn isMarkupOperand(maybe: ?*c.PyObject) bool {
    const value = maybe orelse return false;
    if (c.PyUnicode_CheckExact(value) != 0) return false;
    if (isSafeText(value)) return true;
    return c.PyUnicode_Check(value) != 0 and hasHtml(value);
}

/// Does any item of `items` (a list this render built) carry markup? Null
/// with an exception set when an item could not be read.
fn anyMarkupItem(items: *c.PyObject) ?bool {
    const n = c.PyList_Size(items);
    var i: c.Py_ssize_t = 0;
    while (i < n) : (i += 1) {
        const item = py.listGetRef(items, i) catch return null;
        defer c.Py_DecRef(item);
        if (isMarkupValue(item)) return true;
    }
    return false;
}

/// `sep.join(items)` as markup: each item's HTML (`markupText` — markup's
/// own text, anything else escaped) joined by the separator's. A SafeText.
fn markupJoin(sep: *c.PyObject, items: *c.PyObject) ?*c.PyObject {
    const sep_text = markupText(sep) orelse return filterRefused();
    defer c.Py_DecRef(sep_text);
    const n = c.PyList_Size(items);
    const texts = c.PyList_New(n) orelse return filterRefused();
    defer c.Py_DecRef(texts);
    var i: c.Py_ssize_t = 0;
    while (i < n) : (i += 1) {
        const item = py.listGetRef(items, i) catch return filterRefused();
        defer c.Py_DecRef(item);
        const text = markupText(item) orelse return filterRefused();
        // SetItem steals the reference to `text`.
        if (c.PyList_SetItem(texts, i, text) != 0) return filterRefused();
    }
    const joined = c.PyUnicode_Join(sep_text, texts) orelse return filterRefused();
    defer c.Py_DecRef(joined);
    return newSafeText(joined) orelse filterRefused();
}

/// `a ~ b` with autoescape on and markup on either side: the reference's
/// `markup_join`, which escapes the plain operand and yields markup, so the
/// markup side is written once and the plain side cannot inject HTML.
fn markupConcat(left: ?*c.PyObject, right: ?*c.PyObject) ?*c.PyObject {
    const empty = py.newString("") orelse return null;
    defer c.Py_DecRef(empty);
    const left_text = markupText(left orelse empty) orelse return null;
    defer c.Py_DecRef(left_text);
    const right_text = markupText(right orelse empty) orelse return null;
    defer c.Py_DecRef(right_text);
    const joined = c.PyUnicode_Concat(left_text, right_text) orelse return null;
    defer c.Py_DecRef(joined);
    return newSafeText(joined);
}

/// What a ROOT name resolved to.
///
/// `shadowed` is not `missing`: a macro parameter with no argument binds the
/// name to the undefined marker, and the search must STOP there rather than
/// finding an enclosing binding of the same name. Callers that can express a
/// richer undefined tell the two apart; the rest treat both as "no value".
const RootLookup = union(enum) {
    /// A NEW reference to the value.
    found: *c.PyObject,
    shadowed,
    missing,
};

/// Resolve a ROOT name: this context, then the enclosing scopes, then the
/// engine globals, in that order.
///
/// One function because there were four — the plain-name path, the subscript
/// base, the macro-argument path and `resolveVar`'s own root case each walked
/// their own version, and they had already diverged once: only some consulted
/// the scope chain, so `messages[0]` inside a `{% for %}` body was undefined
/// while a bare `messages` was not. Twenty corpus templates rendered a system
/// prompt the model never asked for because of it.
///
/// `key` is the interned dictionary key when the caller has one, which every
/// compiled path does. Passing it skips building a string and rehashing it;
/// passing null falls back to the per-thread name cache.
fn resolveRoot(context: *c.PyObject, key: ?*c.PyObject, name: []const u8) RootLookup {
    const in_context = if (key) |k| mappingGetKey(context, k) else mappingGetName(context, name);
    if (in_context) |found| {
        if (isUndefinedMarker(found)) {
            c.Py_DecRef(found);
            return .shadowed;
        }
        return .{ .found = found };
    }
    if (scopeLookup(name)) |found| return .{ .found = found };
    // Engine globals are a SECOND dictionary rather than merged into the
    // context. Merging meant `dict(self._globals)` on every render, which
    // allocates a dictionary and increments the reference count of every
    // value in it — all objects shared by every thread. That one line
    // measured 0.66x aggregate throughput on 4 threads by itself.
    if (render_state.globals) |globals| {
        const global_key = key orelse (cachedName(name) orelse return .missing);
        // A new reference rather than an `// immutable:` borrowed read: the
        // engine replaces its globals copy-on-write, but `_template_render`
        // is a public entry and takes whatever dict its caller passes, and
        // the strong read costs what the borrowed read + incref did.
        if (dictGetOwned(globals, global_key)) |found| return .{ .found = found };
    }
    // What missed, for the strict message or the debug text of the undefined
    // this miss becomes. Nothing is recorded in silent mode.
    if (render_state.undefined_mode != .silent) noteUndefined(null, .{ .text = name });
    return .missing;
}

/// A root lookup for callers with nothing to say about the difference between
/// a shadowed name and an absent one.
fn contextLookupRootKeyed(context: *c.PyObject, key: *c.PyObject, name: []const u8) ?*c.PyObject {
    return switch (resolveRoot(context, key, name)) {
        .found => |obj| obj,
        .shadowed, .missing => null,
    };
}

fn contextLookupRoot(context: *c.PyObject, name: []const u8) ?*c.PyObject {
    return switch (resolveRoot(context, null, name)) {
        .found => |obj| obj,
        .shadowed, .missing => null,
    };
}

/// Look a ROOT name up through the enclosing scopes, innermost first.
/// Returns a new reference, or null when no scope defines it.
fn scopeLookup(name: []const u8) ?*c.PyObject {
    if (render_state.scope_depth == 0) return null;
    const key = cachedName(name) orelse return null;
    var i = render_state.scope_depth;
    while (i > 0) {
        i -= 1;
        // A null entry is a barrier, not a gap: everything outside it is
        // deliberately invisible, so the walk stops rather than skipping past.
        const parent = render_state.scopes[i] orelse return null;
        if (py.isAnyDict(parent)) {
            if (dictGetOwned(parent, key)) |found| {
                // Shadowed by a macro parameter: stop, do not look further out.
                if (isUndefinedMarker(found)) {
                    c.Py_DecRef(found);
                    return null;
                }
                return found;
            }
        }
    }
    return null;
}

/// The fields of the `loop` object, by their pinned interned names
/// (`names.zig`).
///
/// Six of these are written on EVERY iteration of every loop, and
/// `PyDict_SetItemString` built a Python string from the C literal each time,
/// and interned it under the interpreter's one intern lock. A chat template
/// looping over eight messages did 48 string constructions for names that are
/// compile-time constants. Profiling a real corpus template put 55% of the
/// render inside the loop machinery, and this is the part of it that was pure
/// overhead. The names were a per-thread table each thread interned lazily;
/// they are entries of the one registry, interned at module exec, and the
/// loop helpers (`loop.cycle`, `loop.changed`, `previtem`) read them back by
/// the same objects.
const LoopKey = enum {
    index0,
    index,
    revindex,
    revindex0,
    first,
    last,
    length,
    nextitem,
    previtem,
    depth,
    depth0,
    prev,
    cycle,
    changed,
    loop,
    changed_prev,
    call,
};

fn loopKey(which: LoopKey) ?*c.PyObject {
    return pynames.get(switch (which) {
        .index0 => .index0,
        .index => .index,
        .revindex => .revindex,
        .revindex0 => .revindex0,
        .first => .first,
        .last => .last,
        .length => .length,
        .nextitem => .nextitem,
        .previtem => .previtem,
        .depth => .depth,
        .depth0 => .depth0,
        .prev => ._prev,
        .cycle => .cycle,
        .changed => .changed,
        .loop => .loop,
        .changed_prev => ._changed_prev,
        .call => .__call__,
    });
}

/// Interned name for a compile-time string, cached per thread by its address.
///
/// Every `*String` variant of the CPython setters — `PyDict_SetItemString`,
/// `PyMapping_SetItemString`, `PyObject_SetAttrString` — interns its key, and
/// interning takes a process-wide lock. On the render path that turns
/// `{% set %}`, namespace assignment and macro binding into serialisation
/// points. Measured on a template that uses them heavily, at 8 threads:
/// 29,170 samples in `_PyMutex_LockTimed`, 26,398 in `_PyUnicode_InternImmortal`.
/// The same workload in 8 PROCESSES scaled 6.65x while 8 threads managed 0.96x.
///
/// The names are compile-time constants living in the template arena, so their
/// ADDRESSES are stable for the life of the template and make a free cache key
/// — no hashing of contents, no comparison. A direct-mapped table keyed on the
/// address costs one load and one compare; a collision just re-interns, which
/// is correct because interning is idempotent and returns the canonical object.
///
/// Threadlocal, so the table itself is never contended. The references are
/// deliberately never released: an interned string lives as long as the
/// interpreter.
const NAME_CACHE_SLOTS = 2048;

/// Slot for a name, from its BYTES — not its pointer.
///
/// The pointer-derived slot made the same text land in a different slot for
/// every template that contains it, so an eight-template rotation filled the
/// cache with duplicates and collided constantly. Each collision re-created
/// and re-interned the name, and interning takes a GLOBAL lock: the rotation
/// profile showed 72% of all eight-thread samples queueing on it. Hashing the
/// text keys equal names to one slot whatever template they came from — a
/// name can no longer collide with itself, and `matches` already compares by
/// text, so this is the keying that function always assumed.
fn nameSlot(name: []const u8) usize {
    var hash: u64 = 0xcbf29ce484222325;
    for (name) |ch| {
        hash = (hash ^ ch) *% 0x100000001b3;
    }
    return @intCast(hash % NAME_CACHE_SLOTS);
}

/// Two-way cache lookup with promotion: the pair-collision killer.
///
/// One slot per hash has a failure mode no size fixes: TWO hot names sharing
/// a slot evict each other on every alternation, and each eviction re-creates
/// and re-interns the name — under the global intern lock, from every thread.
/// The profile showed exactly that surviving a 4x size bump. Two ways per
/// hash mean a colliding pair simply occupies both; a miss stores into way 1
/// after promoting way 1 into way 0, so the most recent pair of names for a
/// hash always survives.
fn cachedNameIn(cache: []NameCacheEntry, name: []const u8) ?*c.PyObject {
    const base = nameSlot(name) & ~@as(usize, 1);
    const e0 = &cache[base];
    if (e0.matches(name)) return e0.obj;
    const e1 = &cache[base + 1];
    if (e1.matches(name)) {
        // Promote: swap ways so the next lookup of this name hits way 0 and a
        // future miss evicts the OTHER name.
        const kept = e0.*;
        e0.* = e1.*;
        e1.* = kept;
        return e0.obj;
    }
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes.
    var obj: [*c]c.PyObject = c.PyUnicode_FromStringAndSize(name.ptr, @intCast(name.len)) orelse return null;
    // Interned so the free-threaded interpreter's lock-free method and
    // attribute lookups apply — un-interned names take a locked dict read on
    // EVERY use. The intern lock is paid here, on a genuine miss, which the
    // two ways make rare instead of per-alternation.
    c.PyUnicode_InternInPlace(&obj);
    e1.* = e0.*;
    e0.store(name, obj);
    return obj;
}

/// An entry keeps its own copy of names up to this length, which covers every
/// identifier and nearly every string literal a template compares against.
const NAME_CACHE_INLINE = 32;

const NameCacheEntry = struct {
    /// The name's bytes, for entries short enough to hold them. Copied rather
    /// than pointed at: template arenas are pooled, so a pointer into one may
    /// dangle after release or — worse, because it fails silently — still be
    /// readable while holding a different template's text.
    // checked: the copy into this field is guarded by name.len <= NAME_CACHE_INLINE and a
    // longer name simply is not cached - the cache holds a COPY rather than a pointer precisely
    // because template arenas are pooled and a pointer into one may outlive it.
    text: [NAME_CACHE_INLINE]u8 = @splat(0),
    len: usize = 0,
    obj: ?*c.PyObject = null,

    /// Does the cached object hold exactly this text?
    ///
    /// The length is checked first, which rejects almost every miss outright.
    /// Short entries then compare against their own copy, which is where the
    /// hot path lives — a handful of bytes, no call. Longer ones compare
    /// against the cached OBJECT's bytes, which is equally safe (the cache owns
    /// that object for as long as it owns the entry) and simply rarer.
    fn matches(self: *const NameCacheEntry, name: []const u8) bool {
        const obj = self.obj orelse return false;
        if (self.len != name.len) return false;
        if (self.len <= NAME_CACHE_INLINE) {
            return std.mem.eql(u8, self.text[0..self.len], name);
        }
        var size: c.Py_ssize_t = 0;
        const data = c.PyUnicode_AsUTF8AndSize(obj, &size) orelse {
            c.PyErr_Clear();
            return false;
        };
        // checked: a Zig slice's length is bounded by the address space, so it is inside
        // Py_ssize_t.
        if (size != @as(c.Py_ssize_t, @intCast(name.len))) return false;
        return std.mem.eql(u8, data[0..name.len], name);
    }

    fn store(self: *NameCacheEntry, name: []const u8, obj: *c.PyObject) void {
        if (name.len <= NAME_CACHE_INLINE) @memcpy(self.text[0..name.len], name);
        self.len = name.len;
        self.obj = obj;
    }
};

// bounded: NAME_CACHE_SLOTS entries, indexed only through the slot function, which takes its
// hash modulo that same constant.
threadlocal var name_cache: [NAME_CACHE_SLOTS]NameCacheEntry =
    @splat(NameCacheEntry{});

/// The key object for a compile-time name, created once per thread.
///
/// Deliberately does NOT intern. Interning is what takes the lock, and nothing
/// here needs a canonical object — a dictionary compares keys by value when the
/// pointers differ, so a per-thread key works exactly as well and contends with
/// nothing.
///
/// The address picks the slot, but the CONTENTS decide the hit.
///
/// Address alone is not enough, twice over. `{% set ns.v %}` splits one string
/// into two names that share a starting address, so the length has to match
/// too. And template arenas are pooled: when one is recycled a new template's
/// text can land at the address an old template's name used to occupy, at the
/// same length, and an address-only check would then hand back the PREVIOUS
/// template's name object — a silently wrong lookup, which is how
/// `{{ items[0]|upper }}` began resolving to nothing.
///
/// Comparing the bytes makes a hit mean what it says: same content, same key
/// object, whatever memory it happens to live in. For names of a few characters
/// that is a handful of nanoseconds against the Python string construction and
/// hashing it avoids.
/// A NEGATIVE result, recorded so it is not tried again: replacing the slot
/// computation with Fibonacci mixing of the pointer measured SLOWER. The
/// reasoning was that a template's literals are consecutive arena allocations,
/// so their low address bits are correlated and a whole template lands in a
/// handful of slots. Mixing them properly cost more than the collisions it
/// avoided — 17.8 μs to 18.8 μs on the corpus template with the largest
/// literal table, with `PyUnicode_DecodeUTF8Stateful` still in the profile
/// afterwards, which says the misses were not where the strings were coming
/// from. The remaining cost is the CALL itself: ~230 lookups per render of
/// that template, each hashing and comparing bytes to answer a question fixed
/// at parse time. Caching the object on the literal's own `Expr` is the fix
/// that profile points to, and it is a different change from this one.
fn cachedName(name: []const u8) ?*c.PyObject {
    // Interned name objects, two-way cached: see `cachedNameIn` for why both
    // halves of that sentence are load-bearing under eight threads. Entries
    // are never released — one object per distinct name per thread, bounded
    // by the names a thread renders; an eviction leaks the interned object to
    // the interpreter's intern table, which owned it anyway.
    return cachedNameIn(&name_cache, name);
}

/// `dict[key]` as a NEW reference, or null when absent — with a failed lookup
/// (an unhashable key, a key whose `__eq__` raised) reading as absent and
/// nothing left pending, which is what the borrowed `PyDict_GetItem` this
/// replaces answered.
///
/// A NEW reference because the dict may be shared: a context the caller
/// still holds, a cached model's attribute dict, a value another render is
/// writing a key into. A borrowed read followed by `Py_IncRef` leaves the gap
/// between the two calls in which another thread can replace the entry and
/// free the value; `PyDict_GetItemRef` takes the reference under the dict's
/// lock, and is one call where the old shape was two.
fn dictGetOwned(dict: *c.PyObject, key: *c.PyObject) ?*c.PyObject {
    return py.dictGetRef(dict, key) catch {
        c.PyErr_Clear();
        return null;
    };
}

/// `key in dict`, for a site that only asks whether the key is there: no
/// pointer comes back, so there is nothing to hold. A failed lookup reads as
/// absent with nothing left pending, as the `PyDict_GetItem(...) != null` it
/// replaces did.
fn dictHas(dict: *c.PyObject, key: *c.PyObject) bool {
    const found = c.PyDict_Contains(dict, key);
    if (found < 0) c.PyErr_Clear();
    return found == 1;
}

/// `dict[name]` as a NEW reference, keyed by this thread's cached name object
/// for the text. Null when the dict has no such key, or when no key can be
/// made from the text (it is not UTF-8), with nothing left pending — what
/// `PyDict_GetItemString` answered, without building, hashing and freeing a
/// new string on every call.
fn dictGetName(dict: *c.PyObject, name: []const u8) ?*c.PyObject {
    const key = cachedName(name) orelse {
        c.PyErr_Clear();
        return null;
    };
    return dictGetOwned(dict, key);
}

/// `dict[name] = value` without interning the key.
fn dictSetName(dict: *c.PyObject, name: []const u8, value: *c.PyObject) void {
    const key = cachedName(name) orelse return;
    _ = c.PyDict_SetItem(dict, key, value);
}

/// `obj[name] = value` for any mapping.
fn mappingSetName(obj: *c.PyObject, name: []const u8, value: *c.PyObject) void {
    const key = cachedName(name) orelse return;
    if (c.PyDict_Check(obj) != 0) {
        _ = c.PyDict_SetItem(obj, key, value);
        return;
    }
    if (py.isFrozenDict(obj)) return refuseFrozenDictWrite(name);
    _ = c.PyObject_SetItem(obj, key, value);
}

/// An assignment aimed at a frozendict — `{% set ns.field = ... %}` where `ns`
/// is one, or a binding into a frozendict scope. A frozendict is read like a
/// dict everywhere in a render, but it cannot take a write, and neither a
/// silent copy (the assignment would vanish with it) nor a skipped write (the
/// template would read the old value next) is what the template said. The
/// render ends with a TypeError naming the target instead.
///
/// A frozendict passed as the WHOLE context never gets here: a template that
/// assigns at its top level renders into a fresh scope over its context, as it
/// does over a dict (`render`).
fn refuseFrozenDictWrite(name: []const u8) void {
    py.setTypeError(
        "a frozendict cannot take {{% set %}}: '{s}' was not assigned (frozendict is read-only)",
        .{name},
    );
    abortRender();
}

// bounded: NAME_CACHE_SLOTS entries, indexed only through the slot function, which takes its
// hash modulo that same constant.
threadlocal var attr_cache: [NAME_CACHE_SLOTS]NameCacheEntry =
    @splat(NameCacheEntry{});

/// Like `cachedName`, but the object IS interned — once, when the cache fills.
///
/// Attribute assignment is the one place interning is unavoidable: storing a
/// new key into an instance dictionary makes CPython intern the name for its
/// shared-keys layout. Handing it a key that is already interned skips that,
/// so the lock is taken once per name per thread instead of on every
/// `{% set ns.field = ... %}`.
fn cachedAttrName(name: []const u8) ?*c.PyObject {
    return cachedNameIn(&attr_cache, name);
}

/// `obj.name = value`.
///
/// A mapping takes the dictionary path. `{% set ns.field = ... %}` is the
/// common case by a wide margin, and a namespace is dict-backed precisely so
/// this write does not go through the attribute protocol: that route is a
/// slot-wrapper call into `PyObject_GenericSetAttr`, which takes the object's
/// lock and was the largest remaining contention point at eight threads.
/// Genuine objects still get real attribute assignment.
fn objectSetName(obj: *c.PyObject, name: []const u8, value: *c.PyObject) void {
    if (c.PyDict_Check(obj) != 0) {
        const key = cachedName(name) orelse return;
        if (c.PyDict_SetItem(obj, key, value) < 0) abortRender();
        return;
    }
    if (py.isFrozenDict(obj)) return refuseFrozenDictWrite(name);
    const key = cachedAttrName(name) orelse return;
    // A refused store (a `__setattr__` that raises, a read-only attribute)
    // ends the render with that exception. Ignored, the exception stayed
    // pending into the next C-API call while the render carried on.
    if (c.PyObject_SetAttr(obj, key, value) < 0) abortRender();
}

/// `obj[name]`, returning a new reference, or null when absent.
/// The same lookup with the key already in hand.
fn mappingGetKey(obj: *c.PyObject, key: *c.PyObject) ?*c.PyObject {
    if (py.isAnyDict(obj)) return dictGetOwned(obj, key);
    const item = c.PyObject_GetItem(obj, key);
    if (item == null) c.PyErr_Clear();
    return item;
}

fn mappingGetName(obj: *c.PyObject, name: []const u8) ?*c.PyObject {
    const key = cachedName(name) orelse return null;
    if (py.isAnyDict(obj)) return dictGetOwned(obj, key);
    const item = c.PyObject_GetItem(obj, key);
    if (item == null) c.PyErr_Clear();
    return item;
}

/// Set a `loop` field, taking ownership of the value.
fn loopSet(dict: *c.PyObject, which: LoopKey, val: ?*c.PyObject) void {
    const v = val orelse return;
    defer c.Py_DecRef(v);
    const key = loopKey(which) orelse return;
    _ = c.PyDict_SetItem(dict, key, v);
}

/// Set a `loop` field WITHOUT taking ownership — for values the caller keeps.
fn loopSetBorrowed(dict: *c.PyObject, which: LoopKey, val: *c.PyObject) void {
    const key = loopKey(which) orelse return;
    _ = c.PyDict_SetItem(dict, key, val);
}

/// Remove a `loop` field, for the ones that are undefined on some iterations.
fn loopDelete(dict: *c.PyObject, which: LoopKey) void {
    const key = loopKey(which) orelse return;
    // Check before deleting. Deleting a key that is not there RAISES, and
    // CPython formats the KeyError message before we throw it away — 579
    // samples of an 8-thread profile spent building exceptions nobody reads.
    // `loop.nextitem` is absent on most iterations by design, so this is the
    // common case rather than the exceptional one.
    if (!dictHas(dict, key)) return;
    if (c.PyDict_DelItem(dict, key) != 0) c.PyErr_Clear();
}

/// The `loop` fields that are bound to the loop dictionary itself.
///
/// `loop.cycle`, `loop.changed` and `loop()` are built as methods whose self is
/// the loop dictionary, and are then stored INSIDE it. The dictionary refers to
/// the function and the function refers back, so neither can be freed by
/// reference counting: the pair survives as cyclic garbage until the cyclic
/// collector runs.
// bounded: the three loop keys that hold a reference back to the loop, written out in full at
// compile time.
const LOOP_SELF_BOUND: [3]LoopKey = .{ .cycle, .changed, .call };

/// Release the loop dictionary, breaking its reference cycle first.
///
/// The cycle costs far more than the memory it holds. The free-threaded
/// collector schedules itself on growth in live tracked objects, and cyclic
/// garbage counts as live until collected — so every loop brings the next
/// collection nearer, and on this build a collection stops every thread at
/// once. Measured: a corpus template creating two loops per render produced
/// exactly six cycle members each time, one collection per ~20,000 renders,
/// and an 8-thread profile spent 18% of all worker time parked in
/// `_PyThreadState_Attach` waiting for those pauses.
///
/// Removing the self-bound entries drops those functions to zero references,
/// which releases their hold on the dictionary, which then dies by refcount
/// like everything else on the render path — no collector involvement at all.
///
/// Only done when nothing outside holds the dictionary. `{% set outer = loop %}`
/// keeps it alive past the loop, and there the entries must survive; the
/// expected count is one reference for the caller plus one for each self-bound
/// function, so anything above that means someone else has a say.
fn loopRelease(loop_dict: *c.PyObject) void {
    var self_bound: isize = 0;
    for (LOOP_SELF_BOUND) |which| {
        const key = loopKey(which) orelse continue;
        if (dictHas(loop_dict, key)) self_bound += 1;
    }
    if (self_bound > 0 and c.Py_REFCNT(loop_dict) == self_bound + 1) {
        for (LOOP_SELF_BOUND) |which| loopDelete(loop_dict, which);
    }
    c.Py_DecRef(loop_dict);
}

/// Undefined variable behavior: silent (default), strict (raise error), debug (show name)
const UndefinedMode = enum(u8) { silent = 0, strict = 1, debug = 2 };

/// Sandbox mode — restricts access to dangerous attributes
/// Check if an attribute name is blocked in sandbox mode
fn isSandboxBlocked(attr: []const u8) bool {
    if (!render_state.sandbox) return false;
    // Block all dunder attributes except safe ones
    if (attr.len >= 4 and attr[0] == '_' and attr[1] == '_') {
        // Allow safe dunders
        if (std.mem.eql(u8, attr, "__len__")) return false;
        if (std.mem.eql(u8, attr, "__iter__")) return false;
        if (std.mem.eql(u8, attr, "__getitem__")) return false;
        if (std.mem.eql(u8, attr, "__contains__")) return false;
        if (std.mem.eql(u8, attr, "__str__")) return false;
        if (std.mem.eql(u8, attr, "__repr__")) return false;
        if (std.mem.eql(u8, attr, "__bool__")) return false;
        if (std.mem.eql(u8, attr, "__int__")) return false;
        if (std.mem.eql(u8, attr, "__float__")) return false;
        // Block everything else: __class__, __subclasses__, __globals__, __builtins__,
        // __mro__, __bases__, __init__, __dict__, __module__, __import__, etc.
        return true;
    }
    // Frame / generator / coroutine / async-gen / traceback / code internals reach
    // builtins and globals WITHOUT any dunder — e.g. a coroutine or generator in
    // the context escapes via `.cr_frame.f_builtins` / `.gi_frame.f_back...`. These
    // prefixes are exclusively Python-internal namespaces, so blocking the whole
    // prefix is safe and catches f_back/tb_next/cr_frame/ag_frame/co_names/… too.
    if (std.mem.startsWith(u8, attr, "gi_")) return true; // generator
    if (std.mem.startsWith(u8, attr, "cr_")) return true; // coroutine
    if (std.mem.startsWith(u8, attr, "ag_")) return true; // async generator
    if (std.mem.startsWith(u8, attr, "tb_")) return true; // traceback
    if (std.mem.startsWith(u8, attr, "co_")) return true; // code object
    if (std.mem.startsWith(u8, attr, "func_")) return true; // py2-style function attrs
    // Frame object accessors (f_globals/f_locals already blocked by name below).
    if (std.mem.eql(u8, attr, "f_builtins")) return true;
    if (std.mem.eql(u8, attr, "f_back")) return true;
    if (std.mem.eql(u8, attr, "f_code")) return true;
    if (std.mem.eql(u8, attr, "f_trace")) return true;
    if (std.mem.eql(u8, attr, "f_locals")) return true;
    if (std.mem.eql(u8, attr, "f_globals")) return true;
    return false;
}

/// Mutating methods the reference's sandbox refuses on a BUILTIN container.
///
/// Chat templates render in `ImmutableSandboxedEnvironment`, which refuses
/// `update`, `append`, `sort` and their siblings on a dict, list or set: a
/// template that tries to mutate its own input raises instead of rendering.
/// Refusing by NAME alone would also refuse a user object's `update()`, which
/// the reference allows — the receiver's type is what decides, so the check
/// needs the object and not just the attribute.
///
/// The three sets are the reference's own, member for member. `clear` and
/// `pop` are absent from the list set there and absent here: matching a
/// security boundary means matching it exactly, in both directions.
fn sandboxBlocksMutation(obj: *c.PyObject, attr: []const u8) bool {
    if (!render_state.sandbox) return false;
    if (c.PyDict_Check(obj) != 0) {
        return isOneOf(attr, &.{ "clear", "pop", "popitem", "setdefault", "update" });
    }
    if (c.PyList_Check(obj) != 0) {
        return isOneOf(attr, &.{ "append", "reverse", "insert", "sort", "extend", "remove" });
    }
    if (c.PySet_Check(obj)) {
        return isOneOf(attr, &.{
            "add", "clear",  "difference_update",           "discard",
            "pop", "remove", "symmetric_difference_update", "update",
        });
    }
    return false;
}

fn isOneOf(needle: []const u8, haystack: []const []const u8) bool {
    for (haystack) |candidate| {
        if (std.mem.eql(u8, needle, candidate)) return true;
    }
    return false;
}

/// Configurable template delimiters (defaults match Jinja2)
const Delimiters = struct {
    block_start: []const u8, // {%
    block_end: []const u8, // %}
    var_start: []const u8, // {{
    var_end: []const u8, // }}
    comment_start: []const u8, // {#
    comment_end: []const u8, // #}
};
const DEFAULT_DELIMS = Delimiters{
    .block_start = "{%",
    .block_end = "%}",
    .var_start = "{{",
    .var_end = "}}",
    .comment_start = "{#",
    .comment_end = "#}",
};
threadlocal var custom_delimiters: ?Delimiters = null;

/// Jinja's `trim_blocks` / `lstrip_blocks` environment options.
///
/// Both default OFF. HuggingFace renders every chat template with both ON, so
/// matching its output requires them — but turning them on by default would
/// silently change the whitespace of every existing HyperDjango template, so
/// they are opt-in per engine instance via `_template_set_block_trimming`.
///
/// Threadlocal to match `custom_delimiters`: compilation reads them, and a
/// process may run engines with different settings on different threads.
threadlocal var trim_blocks_enabled: bool = false;
threadlocal var lstrip_blocks_enabled: bool = false;

// Recursive for-loop state — stored in threadlocals for the loop() callable
const RecursiveForState = struct {
    for_body: []const CompiledNode,
    for_var: []const u8,
    is_unpacking: bool,
    out: *OutputBuffer,
    depth: usize,
    rec_depth: usize, // current recursion depth (1-based for loop.depth)
    // A recursive loop re-enters with the same body, so it needs the same
    // loop-usage flags -- and always at least BASIC, since loop.depth and the
    // loop() callable only exist in the recursive form.
    loop_uses: u8,
};

/// Total renderNodes recursion depth for THIS render, accumulated across macro /
/// include / extends boundaries (where the per-call `depth` is reset to 0). Caps
/// unbounded native recursion (recursive macros / recursive includes) that the
/// per-tree depth guard cannot see. Reset to 0 at the top of each public render.
fn renderNodes(nodes: []const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize, current_super: ?[]const CompiledNode) LoopControl {
    // There is no separate per-tree nesting stop. One used to return here
    // past 64 nested blocks, and the part of the page below it vanished with
    // no error; the total guard below bounds every renderNodes frame, the
    // per-tree ones included, and refuses by name.

    // Total render-call guard: `depth` is RESET to 0 across macro / dynamic-include
    // / extends-parent boundaries (renderNodes(..., 0, ...)), so it does NOT bound
    // recursion that crosses those boundaries — e.g. a self-recursive macro
    // `{% macro f() %}{{ f() }}{% endmacro %}` recurses renderNodes→evalExpr→
    // renderNodes forever, overflowing the native stack (worker crash / DoS). This
    // thread-local counter accumulates across every boundary and caps the total
    // native recursion. Sequential calls (loop iterations) don't accumulate — only
    // genuine nesting does — so legitimate deep templates are unaffected.
    // ADDRESSES taken once, not values read repeatedly. A thread-local access
    // on macOS is a call to `tlv_get_addr`, and these two were read four times
    // per node between them — the guard below runs for every node of every
    // render. Profiling `{{ d['role'] }}` put 11% of all samples in that
    // function, with `renderNodes` its largest caller.
    // NO thread-local access at all. Reaching one on macOS is a call into
    // `tlv_get_addr`, and this function runs for every node of every render —
    // which made it the largest single caller of that function, 28% of the
    // 35% of samples it accounted for. The buffer carries the pointer, fetched
    // once when it was created, so this is a field read.
    const thread_state = out.state;
    const call_depth = &thread_state.call_depth;
    if (call_depth.* >= MAX_RENDER_CALL_DEPTH) {
        // Stopping here and carrying on would render a page with its deepest
        // part silently missing — a recursive macro's output cut off, a tree
        // with its leaves gone. The render is refused by name instead.
        refuseRenderTooDeep(thread_state);
        return .normal;
    }
    call_depth.* += 1;
    defer call_depth.* -= 1;

    const aborted = &thread_state.aborted;
    for (nodes) |*node| {
        // A template that rejected its input stops here. Checked per node
        // rather than per construct so every path unwinds, including the ones
        // that discard a null value and would otherwise carry on rendering.
        if (aborted.*) return .normal;
        switch (node.type) {
            .text => out.write(node.text),
            .variable => renderOutput(node, context, out),
            .if_block => {
                const ctl = renderIf(node, context, out, depth);
                if (ctl != .normal) return ctl;
            },
            .for_block => renderFor(node, context, out, depth),
            .block_def => _ = renderNodes(node.children, context, out, depth + 1, node.super_children),
            .set_var => renderSetVar(node, context),
            .set_block => renderSetBlock(node, context, depth),
            .include => {
                const inc_scope = prepareIncludeScope(node, context);
                defer if (inc_scope) |s| s.close();
                const inc_ctx = if (inc_scope) |s| s.dict else context;
                // Named for the render, so a recursive include of this
                // template from inside it finds these nodes.
                const frame = IncludeFrame{ .path = node.block_name, .nodes = node.children, .parent = thread_state.include_frame };
                thread_state.include_frame = &frame;
                defer thread_state.include_frame = frame.parent;
                _ = renderNodes(node.children, inc_ctx, out, depth + 1, null);
            },
            .dynamic_include => renderDynamicInclude(node, context, out, depth),
            .recursive_include => renderRecursiveInclude(node, context, out),
            .macro_def => {},
            .macro_call => renderMacroCall(node, context, out, depth),
            .call_block => renderCallBlock(node, context, out, depth),
            .with_block => renderWithBlock(node, context, out, depth),
            .super_call => {
                // Render parent block content
                if (current_super) |sc| {
                    _ = renderNodes(sc, context, out, depth + 1, null);
                }
            },
            .autoescape_block => {
                const prev_ae = thread_state.autoescape;
                thread_state.autoescape = !std.mem.eql(u8, node.text, "false");
                _ = renderNodes(node.children, context, out, depth + 1, null);
                thread_state.autoescape = prev_ae;
            },
            .break_stmt => return .break_loop,
            .continue_stmt => return .continue_loop,
            .do_stmt => {
                // Evaluate expression for side effects, discard result
                if (node.expr) |expr| {
                    const val = evalExpr(expr, context);
                    if (val) |v| c.Py_DecRef(v);
                }
            },
            .debug_stmt => renderDebug(context, out),
            .trans_block => renderTrans(node, context, out, depth),
            .filter_block => renderFilterBlock(node, context, out, depth),
        }
    }
    return .normal;
}

/// The render-call nesting past which `renderNodes` stops descending. It is
/// what keeps the native stack finite however a template recurses — through
/// macros, includes or `loop()` — and it counts every nested call, not only
/// the recursive ones.
const MAX_RENDER_CALL_DEPTH: usize = 250;

/// One template this render is inside. Lives on the native stack of the
/// render step that pushed it; `parent` is the enclosing one.
const IncludeFrame = struct {
    path: []const u8,
    nodes: []const CompiledNode,
    parent: ?*const IncludeFrame,
};

/// Render a `recursive_include`: the template it names is one this render is
/// already inside, so its nodes are found on the render's include frames and
/// rendered again, one level deeper.
///
/// The recursion ends on the data — `{% for child in comment.children %}` of a
/// leaf iterates nothing — and data comes from outside, so it is bounded twice
/// and refused BY NAME at either bound: `TEMPLATE_MAX_INCLUDE_DEPTH` levels of
/// recursion, and the engine's render nesting limit, whichever the template
/// reaches first. A render cut short there would be a page with part of a
/// tree silently missing.
fn renderRecursiveInclude(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer) void {
    const state = out.state;
    const target: []const CompiledNode = blk: {
        var frame = state.include_frame;
        while (frame) |f| : (frame = f.parent) {
            if (std.mem.eql(u8, f.path, node.block_name)) break :blk f.nodes;
        }
        py.setError(
            "TemplateRuntimeError: recursive include of \"{s}\" is not inside a render of that template",
            .{quotablePrefix(node.block_name, REFUSED_NAME_MAX)},
        );
        abortRender();
        return;
    };
    if (state.include_depth >= state.limits.max_include_depth) {
        py.setError(
            "TemplateRuntimeError: recursive include of \"{s}\" nested deeper than TEMPLATE_MAX_INCLUDE_DEPTH ({d})",
            .{ quotablePrefix(node.block_name, REFUSED_NAME_MAX), state.limits.max_include_depth },
        );
        abortRender();
        return;
    }
    const inc_scope = prepareIncludeScope(node, context);
    defer if (inc_scope) |s| s.close();
    const inc_ctx = if (inc_scope) |s| s.dict else context;
    state.include_depth += 1;
    defer state.include_depth -= 1;
    // The per-tree `depth` starts over, as it does across every template
    // boundary: each level is a template of its own, bounded above.
    _ = renderNodes(target, inc_ctx, out, 0, null);
}

/// The render nesting limit was reached. It is a stack guard, not a policy —
/// the native stack is what it protects — so it is a fixed constant, and the
/// message names it. Inside a recursive include the message also names
/// `TEMPLATE_MAX_INCLUDE_DEPTH`, because a level that nests deeply of its own
/// (loops in conditions in blocks) reaches this first, and the message says
/// which of the two to look at. Only ever called once the limit is hit, so
/// the render path pays nothing for it.
fn refuseRenderTooDeep(state: *RenderState) void {
    if (state.aborted) return;
    if (state.include_depth > 0) {
        py.setError(
            "TemplateRuntimeError: a recursive include reached the engine's render nesting limit ({d} nested calls) at include depth {d}; TEMPLATE_MAX_INCLUDE_DEPTH is {d}",
            .{ MAX_RENDER_CALL_DEPTH, state.include_depth, state.limits.max_include_depth },
        );
    } else {
        py.setError(
            "TemplateRuntimeError: the render nested past the engine's render nesting limit ({d} nested calls) — a macro, a recursive loop or an include chain that recurses without end, or blocks nested deeper than the limit",
            .{MAX_RENDER_CALL_DEPTH},
        );
    }
    abortRender();
}

/// What one attempt to bring a template in at render time came to.
const IncludeLoad = enum {
    /// Found, compiled and rendered.
    rendered,
    /// The loader raised: no template by that name. Its exception is still
    /// pending — the caller either tolerates it (`ignore missing`, a later
    /// entry of a fallback list) or names it in the refusal.
    missing,
    /// Brought in but unusable, or no loader at all: the error is set and the
    /// render is aborted. Never tolerated — `ignore missing` covers an absent
    /// template, not a broken one.
    refused,
};

/// The template a render-time refusal names as the one that asked.
fn renderingTemplateName(state: *const RenderState) []const u8 {
    if (state.include_frame) |f| return f.path;
    if (state.template) |t| {
        if (t.source_path.len > 0) return t.source_path;
    }
    return "<template>";
}

/// Load, compile and render the template `path` names.
fn loadAndRenderInclude(path: []const u8, ctx: *c.PyObject, output: *OutputBuffer, depth: usize) IncludeLoad {
    const includer = renderingTemplateName(output.state);
    const loader = template_loader orelse {
        py.setError(
            "TemplateSyntaxError: \"{s}\" includes \"{s}\", which cannot be loaded: no template loader is configured",
            .{ includer, path },
        );
        abortRender();
        return .refused;
    };
    const py_path = py.newString(path) orelse {
        abortRender();
        return .refused;
    };
    defer c.Py_DecRef(py_path);
    const src_obj = c.PyObject_CallOneArg(loader, py_path) orelse return .missing;
    defer c.Py_DecRef(src_obj);
    if (c.PyUnicode_Check(src_obj) == 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" includes \"{s}\", which the template loader returned as {s} rather than str",
            .{ includer, path, py.typeShortName(src_obj) },
        );
        abortRender();
        return .refused;
    }
    const src = c.PyUnicode_AsUTF8(src_obj) orelse {
        setLoadRefusal(includer, "includes", path, "is not encodable as UTF-8", null);
        abortRender();
        return .refused;
    };
    const included = compile(std.mem.span(src), path) catch |err| {
        // A template that was FOUND and does not compile ends the render by
        // name. A refusal from the include bound already names its template;
        // anything else is named here, consuming the compile's pending error
        // rather than returning over it.
        if (err != error.IncludeRefused) {
            setLoadRefusal(includer, "includes", path, "does not compile", err);
        }
        abortRender();
        return .refused;
    };
    // The compiled template is this render's alone: freed once rendered.
    defer {
        included.deinit();
        allocator.destroy(included);
    }
    const frame = IncludeFrame{ .path = path, .nodes = included.nodes, .parent = output.state.include_frame };
    output.state.include_frame = &frame;
    defer output.state.include_frame = frame.parent;
    _ = renderNodes(included.nodes, ctx, output, depth + 1, null);
    return .rendered;
}

/// Render a dynamic include — the path from an expression, or a fallback
/// list, resolved at render time.
///
/// A template that cannot be found is refused by name, exactly as a static
/// `{% include "x.html" %}` of one is refused at compile time: the including
/// template, the name it asked for, and the loader's reason. `ignore missing`
/// is the one thing that tolerates it — for a single name, a list, or the
/// empty string — and renders nothing. A fallback list renders
/// the first entry that exists; when none does, the refusal names the list.
/// Before, every one of these rendered nothing without a word, so a typo in
/// a template name or a context key the view forgot to set produced a page
/// with a hole where the partial should be, while the same typo in a static
/// include was a clear error.
///
/// A name that does not resolve — undefined, or None — and a value that is
/// not a name at all — a number, a mapping — are refused whether or not
/// `ignore missing` is written: that is a template bug, not an absent
/// template, and the reference refuses both too.
fn renderDynamicInclude(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    // No nesting stop of its own: the included template renders through
    // renderNodes, whose total guard refuses by name.

    // The PATH is an expression of the enclosing scope, so it is evaluated
    // before the include scope opens — `without context` pushes a barrier,
    // and `{% include tpl without context %}` evaluated `tpl` after that
    // barrier, which resolved to nothing the moment root isolation put the
    // caller's names one fallback level up. The included body then rendered
    // as empty, with no error anywhere.
    const path_obj: ?*c.PyObject = if (node.expr) |expr| evalExpr(expr, context) else null;
    defer if (path_obj) |p| c.Py_DecRef(p);
    // The expression itself refused (a strict undefined, a sandbox denial):
    // its error stands.
    if (out.state.aborted) return;

    // Prepare scope: handle "without context" and "with key=expr" bindings
    const inc_scope = prepareIncludeScope(node, context);
    defer if (inc_scope) |s| s.close();
    const render_ctx = if (inc_scope) |s| s.dict else context;

    const includer = renderingTemplateName(out.state);

    if (node.expr) |expr| {
        const pobj = path_obj orelse {
            // Nothing by that name in scope. Refused even under `ignore
            // missing`: an unresolved NAME is a template bug, not an absent
            // template, and the reference raises for it too.
            refuseUndefinedIncludeName(includer, expr);
            return;
        };

        if (c.PyUnicode_Check(pobj) != 0) {
            var len: c.Py_ssize_t = 0;
            const path_ptr = c.PyUnicode_AsUTF8AndSize(pobj, &len) orelse {
                abortRender();
                return;
            };
            // checked: len is what PyUnicode_AsUTF8AndSize reported for this
            // string; a Py_ssize_t length it returns is non-negative.
            const path = path_ptr[0..@intCast(len)];
            if (path.len == 0) {
                if (node.ignore_missing) return;
                py.setError(
                    "TemplateSyntaxError: \"{s}\" includes a template named by an expression that is the empty string",
                    .{includer},
                );
                abortRender();
                return;
            }
            switch (loadAndRenderInclude(path, render_ctx, out, depth)) {
                .rendered, .refused => {},
                .missing => {
                    if (node.ignore_missing) {
                        c.PyErr_Clear();
                        return;
                    }
                    setLoadRefusal(includer, "includes", path, "could not be loaded", null);
                    abortRender();
                },
            }
            return;
        }

        if (c.PyList_Check(pobj) != 0 or c.PyTuple_Check(pobj) != 0) {
            // A sequence of names: the first that exists is rendered.
            const seq_len = c.PySequence_Size(pobj);
            var li: c.Py_ssize_t = 0;
            while (li < seq_len) : (li += 1) {
                const item = c.PySequence_GetItem(pobj, li) orelse {
                    abortRender();
                    return;
                };
                defer c.Py_DecRef(item);
                if (c.PyUnicode_Check(item) == 0) {
                    py.setError(
                        "TemplateSyntaxError: \"{s}\" includes from a list holding a {s}, which names no template",
                        .{ includer, py.typeShortName(item) },
                    );
                    abortRender();
                    return;
                }
                var len: c.Py_ssize_t = 0;
                const path_ptr = c.PyUnicode_AsUTF8AndSize(item, &len) orelse {
                    abortRender();
                    return;
                };
                // checked: len is what PyUnicode_AsUTF8AndSize reported.
                switch (loadAndRenderInclude(path_ptr[0..@intCast(len)], render_ctx, out, depth)) {
                    .rendered, .refused => return,
                    .missing => c.PyErr_Clear(),
                }
            }
            if (node.ignore_missing) return;
            refuseNoneFound(includer, pobj);
            return;
        }

        if (isUndefinedValue(pobj) or py.isNone(pobj)) {
            refuseUndefinedIncludeName(includer, expr);
            return;
        }

        py.setError(
            "TemplateSyntaxError: \"{s}\" includes a template named by a {s}, which names no template",
            .{ includer, py.typeShortName(pobj) },
        );
        abortRender();
        return;
    }

    if (node.block_name.len > 0) {
        // Fallback list from {% include ["a.html", "b.html"] %} — comma-separated in block_name
        var iter = std.mem.splitScalar(u8, node.block_name, ',');
        while (iter.next()) |path| {
            if (path.len == 0) continue;
            switch (loadAndRenderInclude(path, render_ctx, out, depth)) {
                .rendered, .refused => return,
                .missing => c.PyErr_Clear(),
            }
        }
        if (node.ignore_missing) return;
        py.setError(
            "TemplateSyntaxError: \"{s}\" includes the first of [{s}], none of which could be loaded",
            .{ includer, node.block_name },
        );
        abortRender();
    }
}

/// A list of names none of which could be loaded: the refusal names the list.
fn refuseNoneFound(includer: []const u8, names: *c.PyObject) void {
    const shown = c.PyObject_Repr(names) orelse {
        abortRender();
        return;
    };
    defer c.Py_DecRef(shown);
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(shown, &len) orelse {
        abortRender();
        return;
    };
    // checked: len is what PyUnicode_AsUTF8AndSize reported.
    py.setError(
        "TemplateSyntaxError: \"{s}\" includes the first of {s}, none of which could be loaded",
        .{ includer, ptr[0..@intCast(len)] },
    );
    abortRender();
}

/// The include's name expression is undefined: the refusal says which name.
fn refuseUndefinedIncludeName(includer: []const u8, expr: *const Expr) void {
    setUndefinedNameError(includer, "includes", expr);
    abortRender();
}

/// A template names another by an expression that is undefined: the error
/// says which template asked, how (`includes`, `extends`), and which name.
fn setUndefinedNameError(owner: []const u8, comptime verb: []const u8, expr: *const Expr) void {
    if (expr.type == .literal_var and expr.var_path.parts.len > 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " the template named by '{s}', which is undefined",
            .{ owner, expr.var_path.parts[0] },
        );
    } else {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " a template named by an expression that is undefined",
            .{owner},
        );
    }
}

/// A template names another by an expression that is the empty string.
fn setEmptyNameError(owner: []const u8, comptime verb: []const u8, expr: *const Expr) void {
    if (expr.type == .literal_var and expr.var_path.parts.len > 0) {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " the template named by '{s}', which is the empty string",
            .{ owner, expr.var_path.parts[0] },
        );
    } else {
        py.setError(
            "TemplateSyntaxError: \"{s}\" " ++ verb ++ " a template named by an expression that is the empty string",
            .{owner},
        );
    }
}

/// A namespace-qualified macro name, joined on the stack. Longer than this and
/// the lookup declines, which reads as "not a macro" and takes the general path.
const MACRO_NAME_MAX = 160;

/// The macro a call expression names, or null when it names none.
///
/// Two forms reach here: a plain name (`greet(x)`) and a namespace-qualified
/// one (`m.field(x)`), which the compiler registers under the joined name.
///
/// Dispatching a call and deciding whether to escape its result ask exactly
/// this question, and they used to answer it with separate copies of the logic
/// — three copies in all, one of them carrying a comment warning that they must
/// not diverge. A single answer is the only way to keep that promise. Joining
/// the namespace name on the stack also drops a heap allocation that ran twice
/// per call, once for each copy.
///
/// A plain Python callable is NOT a macro, and the distinction is a security
/// boundary as much as a dispatch one: a macro body is pre-rendered markup and
/// must not be escaped again, while `{{ f(x) }}` returning user data must be,
/// or it is an injection sink.
fn macroForCall(expr: *const Expr) ?*const CompiledNode {
    const tmpl = render_state.template orelse return null;
    const callee = expr.left orelse return null;
    // Lives until the function returns, which is after the lookup that reads it.
    // checked: the only write into this is the bufPrint below, which returns null for a
    // namespaced macro name that does not fit rather than looking one up under a shortened
    // name.
    var joined: [MACRO_NAME_MAX]u8 = undefined;
    const name: []const u8 = switch (callee.type) {
        .literal_var => blk: {
            if (callee.var_path.parts.len != 1) return null;
            break :blk callee.var_path.parts[0];
        },
        .getattr_expr => blk: {
            const ns_expr = callee.left orelse return null;
            if (ns_expr.type != .literal_var or ns_expr.var_path.parts.len != 1) return null;
            break :blk std.mem.print(
                &joined,
                "{s}.{s}",
                .{ ns_expr.var_path.parts[0], callee.str_val },
            ) catch return null;
        },
        else => return null,
    };
    const macro_idx = tmpl.macros.get(name) orelse return null;
    if (macro_idx >= tmpl.nodes.len) return null;
    return &tmpl.nodes[macro_idx];
}

/// Bind a call's arguments into a fresh scope and render the macro body.
///
/// The output goes wherever the caller asks, which is the point. `{{ greet(u) }}`
/// passes the real output buffer, so the macro's text is written once and
/// directly. The expression evaluator passes a temporary and wraps the result,
/// because there the output is a value that a filter or a comparison will go on
/// to use — but that case is the rarer one, and it used to be the only one.
fn renderMacroInto(
    macro_node: *const CompiledNode,
    expr: *const Expr,
    context: *c.PyObject,
    out: *OutputBuffer,
) void {
    // Bindings only; the caller's context is reached through the scope chain
    // rather than copied into this one.
    const scope = Scope.open(context) orelse return;
    defer scope.close();
    const macro_ctx = scope.dict;

    // A view over the parser's argument list: no allocation, and a chat
    // template calls a macro per message.
    const call: ExprCallArgs = .{ .args = expr.call_args orelse &.{} };
    if (!bindMacroArguments(ExprCallArgs, call, null, macro_node, context, macro_ctx)) return;
    _ = renderNodes(macro_node.children, macro_ctx, out, 0, null);
}

/// `left + right`, both already evaluated and borrowed. An operand that did
/// not resolve is the undefined, whose number slots refuse the addition — the
/// reference raises on arithmetic with an undefined.
fn addOperands(left: ?*c.PyObject, right: ?*c.PyObject) ?*c.PyObject {
    const l = if (left) |v| py.incref(v) else (undefinedMarker() orelse return null);
    defer c.Py_DecRef(l);
    const r = if (right) |v| py.incref(v) else (undefinedMarker() orelse return null);
    defer c.Py_DecRef(r);
    return arith(c.PyNumber_Add(l, r));
}

/// `left ~ right`, both already evaluated and borrowed.
///
/// An operand that does not resolve contributes the EMPTY STRING, not an
/// empty RESULT. `~` stringifies each side, and an undefined stringifies to
/// nothing, so `'x' ~ missing ~ 'y'` is "xy". Returning "" for the whole
/// expression dropped everything to the LEFT of the undefined, because the
/// chain is left-leaning: `('x' ~ missing)` collapsed to "" and then
/// concatenated 'y'. A template building a file-embedding token out of four
/// pieces emitted only its closing tag.
fn concatOperands(left: ?*c.PyObject, right: ?*c.PyObject) ?*c.PyObject {
    // Markup on either side, with autoescape on: the plain side is escaped and
    // the result is markup, so `(x|e) ~ y` writes x's escaped text once and
    // escapes y. Joining the texts as plain strings escaped x a second time on
    // output.
    if (render_state.autoescape and (isMarkupOperand(left) or isMarkupOperand(right))) {
        return markupConcat(left, right);
    }
    const left_str = concatOperandStr(left) orelse return null;
    defer c.Py_DecRef(left_str);
    const right_str = concatOperandStr(right) orelse return null;
    defer c.Py_DecRef(right_str);
    return c.PyUnicode_Concat(left_str, right_str);
}

/// How many segments of a concatenation chain are handled without allocating.
/// Longer chains fall back to the general path rather than growing a buffer on
/// the render path.
const CONCAT_INLINE_MAX = 24;

/// Flatten a left-leaning `+` / `~` chain into `out_parts`, in source order.
/// Returns false if the chain is longer than the inline capacity.
/// `d[7]` where `d` is a mapping: a lookup by the integer KEY.
fn dictItemByIndex(obj: *c.PyObject, idx: c.Py_ssize_t) ?*c.PyObject {
    // bounded: idx is already a Py_ssize_t — the cast widens it into the
    // long long this API takes, which holds every value of that type.
    const key = c.PyLong_FromLongLong(@intCast(idx)) orelse return null;
    defer c.Py_DecRef(key);
    return dictGetOwned(obj, key);
}

/// One side of a `~`, as a string. An unresolved operand is the empty string.
fn concatOperandStr(obj: ?*c.PyObject) ?*c.PyObject {
    const value = obj orelse return py.newString("");
    if (c.PyUnicode_Check(value) != 0) return py.incref(value);
    return c.PyObject_Str(value);
}

fn flattenConcat(expr: *const Expr, parts: *[CONCAT_INLINE_MAX]*const Expr, count: *usize) bool {
    if (expr.type == .math_add or expr.type == .string_concat) {
        const left = expr.left orelse return false;
        const right = expr.right orelse return false;
        if (!flattenConcat(left, parts, count)) return false;
        if (!flattenConcat(right, parts, count)) return false;
        return true;
    }
    if (count.* >= CONCAT_INLINE_MAX) return false;
    parts[count.*] = expr;
    count.* += 1;
    return true;
}

/// What `writeConcatChain` did with an expression.
const ConcatOutcome = union(enum) {
    /// Not a concatenation it handles; nothing was evaluated.
    not_chain,
    /// Every segment was a string and all of them are in the output.
    written,
    /// Some segment was not a string, so the chain is arithmetic or mixed:
    /// its value, combined from the segments already evaluated (null when it
    /// has none, as `evalExpr` would answer).
    value: ?*c.PyObject,
};

/// Write a concatenation directly to the output when every segment is a
/// string. When a segment is not a string — `+` on numbers is addition, and
/// only Python should decide what `1 + 2` means — the chain's VALUE is built
/// from the segments already evaluated and handed back.
///
/// It used to hand back only "not handled", and the caller evaluated the
/// whole expression again: every segment ran twice, so `{{ ns.f() + 1 }}`
/// called `f` twice, a macro in the chain rendered twice, and a filter that
/// raised did so twice.
fn writeConcatChain(expr: *const Expr, context: *c.PyObject, out: *OutputBuffer, escape: bool) ConcatOutcome {
    if (expr.type != .math_add and expr.type != .string_concat) return .not_chain;

    var parts: [CONCAT_INLINE_MAX]*const Expr = undefined;
    var count: usize = 0;
    if (!flattenConcat(expr, &parts, &count)) return .not_chain;
    if (count < 2) return .not_chain;

    // Evaluate every segment before writing anything: a later segment that is
    // not a string means the whole expression is arithmetic, and half of it
    // must not already be in the output buffer.
    var values: [CONCAT_INLINE_MAX]?*c.PyObject = @splat(null);
    defer for (values[0..count]) |maybe| {
        if (maybe) |v| c.Py_DecRef(v);
    };

    var all_strings = true;
    for (parts[0..count], 0..) |part, i| {
        values[i] = evalOrReported(part, context);
        // Exact strings only. A str subclass may carry `__html__`, and the
        // escaping path in `writeValue` is what honours it.
        const value = values[i] orelse {
            all_strings = false;
            continue;
        };
        if (c.PyUnicode_CheckExact(value) == 0) {
            all_strings = false;
        } else if (c.PyUnicode_AsUTF8AndSize(value, null) == null) {
            // A string with no UTF-8 form (a lone surrogate) is written the
            // way any other value is, by the general output path.
            c.PyErr_Clear();
            all_strings = false;
        }
    }

    if (all_strings) {
        for (values[0..count]) |maybe| {
            const value = maybe.?;
            var len: c.Py_ssize_t = 0;
            // Encoded above, so this reads the string's cached UTF-8.
            const ptr = c.PyUnicode_AsUTF8AndSize(value, &len) orelse return .written;
            // checked: len is what PyUnicode_AsUTF8AndSize reported for this string, a
            // non-negative length of memory CPython holds.
            const data = ptr[0..@intCast(len)];
            if (escape) htmlEscapeWrite(data, out) else out.write(data);
        }
        return .written;
    }

    var next: usize = 0;
    return .{ .value = foldConcat(expr, values[0..count], &next) };
}

/// The value of a flattened chain, combined from its segments' values in the
/// order `flattenConcat` visited them, each pair by the operator `evalExpr`
/// applies to it.
fn foldConcat(expr: *const Expr, values: []const ?*c.PyObject, next: *usize) ?*c.PyObject {
    if (expr.type == .math_add or expr.type == .string_concat) {
        const left = foldConcat(expr.left.?, values, next);
        defer if (left) |l| c.Py_DecRef(l);
        const right = foldConcat(expr.right.?, values, next);
        defer if (right) |r| c.Py_DecRef(r);
        return if (expr.type == .math_add) addOperands(left, right) else concatOperands(left, right);
    }
    const index = next.*;
    next.* += 1;
    const value = values[index] orelse return null;
    return py.incref(value);
}

/// `{{ … }}`, with Jinja2's compile-time folding of an all-constant output.
///
/// The reference folds an output whose expression is made only of constants,
/// and folding evaluates a subscript through the lenient `environment.getitem`
/// — so `{{ 3[1:] }}` renders empty there (its undefined, printed), while
/// `{{ x[1:] }}` with `x = 3` is a plain subscript at run time and raises
/// TypeError. When the fold itself fails — the undefined is printed by
/// StrictUndefined, negated, added to — the reference keeps the node for run
/// time, where the subscript's error is what the render raises.
///
/// So the output runs as it always has; only when it RAISED and is all
/// constants does it run again folded, and the folded result stands only if
/// that run succeeds. A constant expression has nothing to call and no state
/// to change, so running it twice is not observable; what the first run wrote
/// is taken back first.
fn renderOutput(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer) void {
    const state = &render_state;
    const start = out.pos;
    renderVariable(node, context, out);
    if (!state.aborted or state.folding) return;
    const expr = node.expr orelse return;
    if (!exprIsConstant(expr) or !filtersAreConstant(node.filters)) return;
    const runtime_exc = state.abort_exc;
    state.aborted = false;
    state.abort_exc = null;
    out.pos = start;
    state.folding = true;
    renderVariable(node, context, out);
    state.folding = false;
    // Strict mode raises a printed undefined without aborting: pending.
    if (!state.aborted and c.PyErr_Occurred() == null) {
        if (runtime_exc) |exc| c.Py_DecRef(exc);
        return;
    }
    // The fold failed too: the run-time error stands.
    if (c.PyErr_Occurred() != null) c.PyErr_Clear();
    if (state.abort_exc) |exc| c.Py_DecRef(exc);
    state.abort_exc = runtime_exc;
    state.aborted = true;
    out.pos = start;
}

/// Is this expression made only of constants — what Jinja2's `as_const` can
/// evaluate at compile time? No name, no call, no block input.
fn exprIsConstant(expr: *const Expr) bool {
    return switch (expr.type) {
        .literal_str, .literal_int, .literal_float, .literal_none, .literal_bool, .literal_bigint => true,
        .literal_var, .func_call, .block_input => false,
        .literal_list, .literal_tuple, .literal_dict => blk: {
            const items = expr.call_args orelse break :blk true;
            for (items) |item| {
                if (!exprIsConstant(item)) break :blk false;
            }
            break :blk true;
        },
        .slice_expr => blk: {
            const target = expr.left orelse break :blk false;
            const slice_bounds = expr.call_args orelse break :blk false;
            if (!exprIsConstant(target)) break :blk false;
            for (slice_bounds) |bound| {
                if (!exprIsConstant(bound)) break :blk false;
            }
            break :blk true;
        },
        .unary_not, .unary_neg, .filter_kwarg, .getattr_expr => if (expr.left) |inner| exprIsConstant(inner) else false,
        .test_expr, .filter_expr => blk: {
            const left = expr.left orelse break :blk false;
            if (!exprIsConstant(left)) break :blk false;
            if (expr.right) |arg| {
                if (!exprIsConstant(arg)) break :blk false;
            }
            if (expr.call_args) |args| {
                for (args) |arg| {
                    if (!exprIsConstant(arg)) break :blk false;
                }
            }
            break :blk true;
        },
        .ternary => blk: {
            for ([_]?*Expr{ expr.left, expr.right, expr.ternary_false }) |maybe| {
                if (maybe) |part| {
                    if (!exprIsConstant(part)) break :blk false;
                }
            }
            break :blk true;
        },
        .binary_and, .binary_or, .comparison, .in_expr, .math_add, .math_sub, .math_mul, .math_div, .math_floordiv, .math_mod, .math_pow, .string_concat, .subscript_expr => blk: {
            const left = expr.left orelse break :blk false;
            const right = expr.right orelse break :blk false;
            break :blk exprIsConstant(left) and exprIsConstant(right);
        },
    };
}

/// Does an output's filter chain take only literal arguments? A quoted
/// argument is a string, an unquoted one a constant only when it is a number.
fn filtersAreConstant(filters: []const FilterSpec) bool {
    for (filters) |filter| {
        const arg = filter.arg orelse continue;
        if (filter.arg_quoted) continue;
        _ = std.fmt.parseFloat(f64, arg) catch return false;
    }
    return true;
}

fn renderVariable(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer) void {
    // ONE thread-local access for the whole call, for the reason renderNodes
    // gives.
    const thread_state = &render_state;
    // What an undefined printed here says about itself is THIS output's
    // lookups', never a statement's before it.
    if (thread_state.undefined_mode != .silent) clearUndefinedHint();
    // Use expression evaluator if this is a math/ternary/concat expression
    // `{{ 'a' + content + '\n' + suffix }}` — chat templates assemble prompts
    // this way constantly. Folding it pairwise builds an intermediate Python
    // string per `+`, each copying everything accumulated so far, so an
    // n-segment chain copies O(n^2) bytes and allocates n objects. Profiling a
    // real corpus template found this recursion five levels deep, 578 of 5234
    // samples. Writing the pieces straight to the output buffer costs one pass
    // and no intermediates.
    // No `is_safe` test here: that flag marks macro output, and a macro call is
    // never a concatenation, so this path cannot be reached with pre-rendered
    // markup. Escaping follows the ambient setting exactly as `writeValue`
    // would apply it.
    var concat_value: ?*c.PyObject = null;
    var concat_evaluated = false;
    if (node.filters.len == 0) {
        if (node.expr) |expr| {
            switch (writeConcatChain(expr, context, out, thread_state.autoescape)) {
                .written => return,
                .value => |chained| {
                    concat_value = chained;
                    concat_evaluated = true;
                },
                .not_chain => {},
            }
            // `{{ greet(user) }}` writes the macro's text straight out. It used
            // to render into a temporary, copy the whole thing into a Python
            // string, copy that into the output and free it — per call, and a
            // chat template calls a macro per message. The string was the
            // largest cost of the heaviest templates in the corpus.
            //
            // Not escaped, which is what happened before: a macro body is
            // pre-rendered markup and `is_safe` already suppressed escaping on
            // this path. Only reached with no filters, so `{{ m(x)|upper }}`
            // still evaluates to a value and filters it.
            if (expr.type == .func_call) {
                if (macroForCall(expr)) |macro_node| {
                    renderMacroInto(macro_node, expr, context, out);
                    return;
                }
            }
        }
    }

    const maybe_value = if (concat_evaluated)
        concat_value
    else if (node.expr) |expr|
        evalExpr(expr, context)
    else
        resolveVar(&node.var_path, context);
    if (maybe_value == null) {
        // A null because the template REJECTED its input, not because a name
        // was missing. The undefined machinery below would treat the two the
        // same and carry on, which is how a guard could fire and still leave
        // the render looking successful.
        if (thread_state.aborted) return;
        // Variable missing — check if any filter provides a default
        for (node.filters, 0..) |*filter, default_idx| {
            if (filter.native_id == FILTER_DEFAULT) {
                if (filter.arg) |a| {
                    // No guessing. The spec records whether the argument was
                    // QUOTED, so a literal is a literal — including one that
                    // contains a parenthesis, which the resolve-first guess
                    // mistook for an expression — and a bare name is a name,
                    // whose absence is an undefined rather than its own
                    // spelling. `x | default(missing)` used to render the word
                    // "missing".
                    const default_val = (if (filter.arg_quoted)
                        py.newString(a)
                    else
                        resolveArgValue(a, context) orelse undefinedMarker()) orelse return;
                    // Filters AFTER the default still apply:
                    // `{{ missing | default('ab') | upper }}` is 'AB'.
                    // Writing the default and returning here skipped them, so
                    // the fallback silently bypassed the rest of the chain.
                    const chained = applyOutputChain(node.filters[default_idx + 1 ..], default_val, false, context) orelse return;
                    // The AMBIENT setting, not an unconditional escape. Hard-
                    // coding true here escaped a fallback value in a template
                    // rendered with autoescape off, so `{{ nope | default(d) }}`
                    // emitted `&#x27;` where every other value on the same
                    // page emitted a quote.
                    writeValue(chained.value, out, !chained.markup and thread_state.autoescape);
                    c.Py_DecRef(chained.value);
                    return;
                }
            }
        }
        // A filter applied to an undefined value still produces a value, the
        // same rule the expression evaluator follows: `{{ nope | length }}` is
        // 0 in Jinja, not empty, because the filter receives its Undefined and
        // converts it. Only the string-ish filters have an answer; the rest
        // fall through to the undefined handling below as before.
        if (node.filters.len > 0) {
            if (node.filters[0].native_id == FILTER_TOJSON) {
                // No JSON for "absent": Jinja raises `Object of type Undefined
                // is not JSON serializable`, and rendering empty instead put a
                // hole in a tool schema.
                py.setError(
                    "TypeError: Object of type Undefined is not JSON serializable",
                    .{},
                );
                abortRender();
                return;
            }
            // The stand-in goes through the same chain as a defined value, so
            // `escape` escapes it and every later filter sees the result of
            // the one before. The loop this replaces handed each later filter
            // the FIRST filter's result — released by then — rather than the
            // latest one. A registered Python filter is handed the undefined,
            // as the reference hands its filters `Undefined`, and a name that
            // is no filter is refused here as anywhere else.
            if (undefinedFilterInput(node.filters[0].native_id)) |stand_in| {
                const chained = applyOutputChain(node.filters, stand_in, false, context) orelse return;
                writeValue(chained.value, out, !chained.markup and thread_state.autoescape);
                c.Py_DecRef(chained.value);
                return;
            }
        }

        // Handle undefined mode
        switch (thread_state.undefined_mode) {
            .strict => {
                // StrictUndefined's message for the lookup that missed —
                // `list object has no element 9`, `'missing' is undefined` —
                // recorded where it missed.
                if (node.var_path.parts.len > 0) {
                    raiseUndefinedUse("'{s}' is undefined", .{quotablePrefix(node.var_path.parts[0], REFUSED_NAME_MAX)});
                } else {
                    raiseUndefinedUse("variable is undefined", .{});
                }
                // Ended here, not left pending: inside a `{% for %}` the
                // loop's teardown clears a pending error, and the print
                // rendered empty.
                abortRender();
            },
            .debug => {
                // DebugUndefined's text: `{{ name }}` for a name nothing
                // defines, `{{ no such element: dict object['k'] }}` for a
                // lookup that missed on a value.
                if (debugUndefinedText()) |text| {
                    defer c.Py_DecRef(text);
                    writeValue(text, out, thread_state.autoescape);
                    return;
                }
                out.write("{{ ");
                if (node.var_path.parts.len > 0) {
                    for (node.var_path.parts, 0..) |part, pi| {
                        if (pi > 0) out.write(".");
                        out.write(part);
                    }
                } else {
                    out.write("undefined");
                }
                out.write(" }}");
            },
            .silent => {},
        }
        return;
    }
    // maybe_value is an OWNED new ref from evalExpr/resolveVar (sibling renderIf
    // decrefs the same evalExpr result); the chain consumes it.
    const value = maybe_value.?;

    // Macro calls return pre-rendered HTML — don't double-escape. But ONLY a genuine
    // macro invocation is trusted: a plain global / simple_tag / func call returning
    // user data must still be escaped (otherwise `{{ f(x) }}` is an XSS sink). Values
    // that are legitimately safe (mark_safe / SafeString / Markup) are honored via the
    // __html__ protocol in writeValue, not via this heuristic. Macro output is markup
    // only where the reference makes it so — under autoescape; without it a macro
    // returns plain text, and `escape` applied to it escapes.
    var from_macro = false;
    // Expression-based func_call — safe only if it resolves to a macro (simple
    // `greet(...)` or namespace `m.input_field(...)`), never a plain callable.
    if (node.expr) |expr| {
        if (expr.type == .func_call and macroForCall(expr) != null) from_macro = true;
    }
    if (node.filters.len == 0) {
        defer c.Py_DecRef(value);
        writeValue(value, out, !from_macro and thread_state.autoescape);
        return;
    }
    const chained = applyOutputChain(node.filters, value, from_macro and thread_state.autoescape, context) orelse return;
    defer c.Py_DecRef(chained.value);
    // NOTE: `list` does not make its result markup — a list repr contains the
    // unescaped str() of its elements and must be HTML-escaped like any value.
    writeValue(chained.value, out, !chained.markup and thread_state.autoescape);
}

/// A `{{ }}` tag's value after its trailing filters, and whether that value's
/// text is markup.
const ChainResult = struct {
    value: *c.PyObject,
    markup: bool,
};

/// Apply a `{{ }}` tag's trailing filters, tracking markup by POSITION.
///
/// `escape` at a position where the value is not yet markup escapes it there
/// and then — with autoescape off as much as on, which is the reference's
/// `escape` — and from then on the text is markup: a second `escape` is a
/// no-op, `safe` then `escape` does not escape, and output does not escape it
/// again. `safe` declares the text markup without touching it; `forceescape`
/// escapes whatever it is given. Every other filter keeps or drops the markup
/// status as `markupAfter` says the reference's filter does.
///
/// Position rather than a markup VALUE because this is the render path of
/// every `{{ x|safe }}` on every page: a flag costs nothing, where a value
/// would copy the whole string into a new object to say what the flag says.
/// The result is the same one the value route gives — `applyFilter` — for the
/// same chain.
///
/// Consumes `start`. Null when the render was aborted; a filter that merely
/// produced nothing leaves the value as it was.
fn applyOutputChain(filters: []const FilterSpec, start: *c.PyObject, start_markup: bool, context: *c.PyObject) ?ChainResult {
    var value = start;
    var markup = start_markup or isSafeText(start);
    for (filters) |*filter| {
        switch (filter.native_id) {
            FILTER_SAFE => {
                if (!markup and c.PyUnicode_Check(value) == 0) {
                    const text = c.PyObject_Str(value) orelse {
                        c.Py_DecRef(value);
                        abortRender();
                        return null;
                    };
                    c.Py_DecRef(value);
                    value = text;
                }
                markup = true;
                continue;
            },
            FILTER_ESCAPE, FILTER_FORCEESCAPE => {
                // Markup that is not a `str` is written through its
                // `__html__`, which is the text a flag cannot carry for it.
                const already = filter.native_id == FILTER_ESCAPE and (markup or isMarkupValue(value));
                const next = if (already)
                    (if (c.PyUnicode_Check(value) != 0) null else markupText(value))
                else
                    escapedStr(value);
                if (next) |text| {
                    c.Py_DecRef(value);
                    value = text;
                } else if (!already or c.PyErr_Occurred() != null) {
                    c.Py_DecRef(value);
                    abortRender();
                    return null;
                }
                markup = true;
                continue;
            },
            else => {},
        }
        const next = applyFilterSpec(filter, value, context, markup) orelse {
            if (render_state.aborted) {
                c.Py_DecRef(value);
                return null;
            }
            continue;
        };
        markup = markupAfter(filter.native_id, markup, next);
        c.Py_DecRef(value);
        value = next;
    }
    return .{ .value = value, .markup = markup };
}

fn resolveVar(path: *const VarPath, context: *c.PyObject) ?*c.PyObject {
    if (path.parts.len == 0) return null;

    // Check for string literal
    const first = path.parts[0];
    if (first.len >= 2 and (first[0] == '\'' or first[0] == '"') and first[first.len - 1] == first[0]) {
        // Only a BARE literal terminates here. `'  x '.strip()` parses to
        // parts ["'  x '", "strip()"], and returning at part 0 silently
        // discarded the method call — the literal came back untouched, which
        // looks like a method that did nothing rather than one never called.
        // A literal receiver with ARGUMENTS takes the expression path instead,
        // which is why `'xxaxx'.strip('x')` already worked and this did not.
        if (path.parts.len == 1) {
            return py.newString(first[1 .. first.len - 1]);
        }
        // Fall through with the decoded literal as the base object so the
        // remaining parts (attributes, method calls, subscripts) apply.
    }

    // Check for numeric literal
    if (first.len > 0 and (first[0] >= '0' and first[0] <= '9')) {
        const val = std.fmt.parseInt(i64, first, 10) catch {
            // Try float
            const f = std.fmt.parseFloat(f64, first) catch return null;
            return c.PyFloat_FromDouble(f);
        };
        return c.PyLong_FromLongLong(val);
    }

    // Check for True/False/None
    if (std.mem.eql(u8, first, "True")) return py.pyTrue();
    if (std.mem.eql(u8, first, "False")) return py.pyFalse();
    if (std.mem.eql(u8, first, "None")) return py.pyNone();

    // Dict/attr/subscript/method lookup chain
    var obj: *c.PyObject = context;

    // A string-literal receiver (`'  x '.strip()`) seeds the chain with the
    // literal instead of the context, and part 0 is then already consumed.
    // Ownership lines up with the rest of the loop: from index 1 onward the
    // body treats `obj` as owned and decrefs it, which is exactly right for
    // the reference created here.
    const literal_receiver = path.parts.len > 1 and
        first.len >= 2 and
        (first[0] == '\'' or first[0] == '"') and
        first[first.len - 1] == first[0];
    if (literal_receiver) {
        obj = py.newString(first[1 .. first.len - 1]) orelse return null;
    }

    for (path.parts, 0..) |part, i| {
        if (i == 0 and literal_receiver) continue;
        // Shapes are computed once at parse time; `call_at` and `bracket_at`
        // are position-plus-one, zero meaning absent. Scanning the name here
        // instead was 7.6% of a render.
        const shape = path.shapes[i];
        // A macro call is never a path part. The expression parser reads
        // `name(args)` as a `func_call` node whose arguments it has already
        // parsed whole, at compile time, splitting only on top-level commas;
        // no part built by any compile path starts with `name(`. A branch here
        // that re-read a part's text as a macro call and split its arguments
        // on EVERY comma (`m('a, b')` became two arguments) is gone rather
        // than kept as a second, wrong parser for the same syntax.
        // Check for method call: "upper()" or "count(x)"
        if (std.mem.endsWith(u8, part, "()")) {
            const method_name = part[0 .. part.len - 2];
            // Sandbox check on the method name (not the full "name()" string)
            if (i > 0 and isSandboxBlocked(method_name)) {
                if (i > 0) c.Py_DecRef(obj);
                return null;
            }
            if (sandboxBlocksMutation(obj, method_name)) {
                py.setError(
                    "SecurityError: access to attribute '{s}' of '{s}' object is unsafe.",
                    .{ method_name, std.mem.span(c.Py_TYPE(obj).*.tp_name) },
                );
                if (i > 0) c.Py_DecRef(obj);
                abortRender();
                return null;
            }
            // `.items()`, `.get(...)`, `.strip()` — called by the interned
            // name `cachedName` keeps, never by a C string: a name built per
            // call misses the type attribute cache, and `CallMethodNoArgs`
            // also skips materialising the bound method.
            const method_obj = cachedName(method_name) orelse {
                if (i > 0) c.Py_DecRef(obj);
                return null;
            };
            const result = c.PyObject_CallMethodNoArgs(obj, method_obj);
            if (i > 0) c.Py_DecRef(obj);
            if (result == null) {
                // A method that is not there is an error, whatever the receiver.
                // Jinja resolves the attribute to an undefined and CALLING an
                // undefined raises, so `content.strip()` raises for a null
                // content and equally for a list one. Raising only for None
                // let a system turn whose content is a list of parts render as
                // nothing at all, silently dropping it from the prompt.
                abortRender();
                return null;
            }
            obj = result;
            continue;
        }

        // Check for subscript: "items[0]", "dict['key']", or chained "matrix[0][1]"
        if (shape.bracket_at != 0) {
            const first_bracket = shape.bracket_at - 1;
            // First resolve the base name (needs null termination for C API)
            const base_name = part[0..first_bracket];
            if (base_name.len > 0) {
                // `messages[0]`, `d['role']` — every subscripted lookup in
                // every chat template comes through here, so the NUL
                // terminator comes off the stack. Long names still allocate.
                // At the ROOT, the name may live in an enclosing scope or in
                // the engine globals rather than in this context — exactly as
                // for a plain name, which has consulted both all along.
                // Looking only at the context made `messages[0]` undefined
                // from inside `{% for m in messages %}`, because a loop body's
                // scope holds its own bindings and reaches the rest by
                // fallback. Every Qwen2-style template opens with
                // `loop.first and messages[0]['role'] != 'system'`, so an
                // undefined base made that true and emitted a default system
                // prompt the model never asked for: 20 mismatches across the
                // corpus, all of them silent.
                //
                // Further along a path the name is a member of the object to
                // its left, where a scope has no say.
                // The base name was interned at parse time, so neither branch
                // has to build a key for it.
                const base_key = if (i < path.base_keys.len) path.base_keys[i] else null;
                const base = (if (i == 0)
                    (if (base_key) |bk| contextLookupRootKeyed(obj, bk, base_name) else contextLookupRoot(obj, base_name))
                else
                    (if (base_key) |bk| mappingGetKey(obj, bk) else mappingGetName(obj, base_name))) orelse {
                    // A subscript FOLLOWS this name, and subscripting an
                    // undefined is an error rather than another undefined —
                    // `messages[0]` against a context with no `messages`
                    // raises in the reference, where returning quietly
                    // rendered the surrounding text with a hole in it.
                    const missed = subscriptUndefined(path, i, part, first_bracket, if (i > 0) obj else null, .{ .text = base_name });
                    if (i > 0) c.Py_DecRef(obj);
                    return missed;
                };
                if (i > 0) c.Py_DecRef(obj);
                obj = base;
            }

            // `d['key']` — ONE literal subscript, decided at parse time. The
            // general loop below re-finds the closing bracket, re-strips the
            // quotes and re-tries an integer parse on every render, for a part
            // whose meaning was fixed when the template was parsed. That is
            // the whole difference between this form and `d.key`, which chat
            // templates use far less often.
            if ((if (i < path.sub_keys.len) path.sub_keys[i] else null)) |sub_key| {
                const item = if (py.isAnyDict(obj))
                    dictGetOwned(obj, sub_key)
                else
                    c.PyObject_GetItem(obj, sub_key);
                if (item) |it| {
                    c.Py_DecRef(obj);
                    obj = it;
                    continue;
                }
                // A miss falls through to the general path, which knows the
                // getattr fallback and the undefined rules. Any other error
                // the subscript raised is the render's (`lookupItem`).
                if (!clearLookupMiss()) {
                    c.Py_DecRef(obj);
                    abortRender();
                    return null;
                }
            }

            // Apply all subscripts in sequence: [0], [1], ['key'], etc.
            var scan_pos: usize = first_bracket;
            while (scan_pos < part.len and part[scan_pos] == '[') {
                const close = std.mem.findPos(u8, part, scan_pos, "]") orelse break;
                var index_str = part[scan_pos + 1 .. close];
                // Strip quotes from string subscripts
                if (index_str.len >= 2 and (index_str[0] == '\'' or index_str[0] == '"')) {
                    index_str = index_str[1 .. index_str.len - 1];
                }

                // Try integer index first
                if (std.fmt.parseInt(c.Py_ssize_t, index_str, 10)) |idx| {
                    // A MAPPING is subscripted by KEY, not by position. A
                    // lookup table whose keys are integers —
                    // `budget_reflections[16384]` — is a dict access, and
                    // `PySequence_GetItem` answers TypeError for it, so the
                    // template rendered "every  tokens" with the number gone.
                    const item = if (py.isAnyDict(obj))
                        dictItemByIndex(obj, idx)
                    else
                        c.PySequence_GetItem(obj, idx);
                    if (item == null) {
                        if (!clearLookupMiss()) {
                            c.Py_DecRef(obj);
                            abortRender();
                            return null;
                        }
                        // Out of range is undefined, and traversing INTO it is
                        // an error — `messages[0]['role']` against an empty
                        // conversation raises in Jinja rather than rendering
                        // nothing. Whether more follows is the same question
                        // `undefinedMember` asks between path components; here
                        // it is asked between subscripts of one component.
                        const missed = subscriptUndefined(path, i, part, close + 1, obj, .{ .index = idx });
                        c.Py_DecRef(obj);
                        return missed;
                    }
                    c.Py_DecRef(obj);
                    obj = item;
                } else |_| {
                    // The key is compile-time text, so it comes from the
                    // per-thread cache rather than being built per render —
                    // `{{ message['content'] }}` runs on every message of
                    // every render. A dictionary is read directly; anything
                    // else goes through the mapping protocol.
                    // The key was interned at parse time when this part has a
                    // single literal subscript, which is the shape almost
                    // every template uses.
                    const key = (if (i < path.sub_keys.len) path.sub_keys[i] else null) orelse
                        (cachedName(index_str) orelse {
                            c.Py_DecRef(obj);
                            return null;
                        });
                    const item = if (py.isAnyDict(obj))
                        dictGetOwned(obj, key)
                    else
                        c.PyObject_GetItem(obj, key);
                    if (item == null) {
                        if (!clearLookupMiss()) {
                            c.Py_DecRef(obj);
                            abortRender();
                            return null;
                        }
                        // A subscript falls back to ATTRIBUTE access, which is
                        // what Jinja does and has a consequence worth stating:
                        // `spec['items']` on a mapping with no `items` key
                        // resolves to the dict.items METHOD, and a schema
                        // renderer that recurses on it goes on to describe a
                        // method rather than raising. Refusing here instead
                        // disagreed with the reference on exactly that. The
                        // sandbox refuses the attribute half of
                        // `x['__class__']` as it refuses `x.__class__`.
                        var attr: ?*c.PyObject = null;
                        const got = if (isSandboxBlocked(index_str)) 0 else c.PyObject_GetOptionalAttr(obj, key, &attr);
                        if (got < 0) {
                            c.Py_DecRef(obj);
                            abortRender();
                            return null;
                        }
                        if (attr) |found_attr| {
                            c.Py_DecRef(obj);
                            obj = found_attr;
                            scan_pos = close + 1;
                            continue;
                        }
                        // Same rule as the integer index above, which had it
                        // and this did not: a missing KEY is undefined, and
                        // traversing into it — `tool['function']['name']` over a
                        // tool that carries no `function` — is an error.
                        const missed = subscriptUndefined(path, i, part, close + 1, obj, .{ .object = key });
                        c.Py_DecRef(obj);
                        return missed;
                    }
                    c.Py_DecRef(obj);
                    obj = item;
                }

                scan_pos = close + 1;
            }
            continue;
        }

        // Standard dict/attr lookup. Fast-path: for dict contexts (the
        // common root case AND any intermediate dict), a dict read that does
        // NOT set an exception on miss — saves the PyErr_Clear() + fall
        // through when keys are truly attributes on a Model instance.
        var next: ?*c.PyObject = null;
        if (i == 0) {
            // A ROOT name reaches beyond this context — the enclosing scopes
            // and the engine globals answer for it too — and that order is
            // `resolveRoot`'s to define, not this loop's. Walking it here as
            // well is how the two came to disagree about whether a subscript
            // base could see a scope.
            //
            // `obj` is the context and is borrowed at this depth, so nothing
            // is released on either exit.
            switch (resolveRoot(obj, if (i < path.keys.len) path.keys[i] else null, part)) {
                .found => |value| next = value,
                .shadowed => return undefinedMember(path, i, null, .{ .text = part }),
                .missing => {},
            }
        } else if (py.isAnyDict(obj)) {
            // A MEMBER: the receiver answers or nothing does. Look up with the
            // interned key when there is one — no string is built, no `strlen`
            // runs, and the hash is already cached on the object — and with
            // this thread's cached name object when there is not.
            // `PyDict_GetItemString` did all three on every access.
            const owned = if (i < path.keys.len and path.keys[i] != null)
                dictGetOwned(obj, path.keys[i].?)
            else
                dictGetName(obj, part);
            if (owned) |b| {
                if (isUndefinedMarker(b)) {
                    c.Py_DecRef(b);
                    const missed = undefinedMember(path, i, obj, .{ .text = part });
                    c.Py_DecRef(obj);
                    return missed;
                }
                next = b;
            }
        } else {
            // Same discipline for a non-dict receiver: the key comes from the
            // per-thread cache rather than being built from the C string on
            // every access, which reaches the allocator's thread-local heap.
            next = mappingGetName(obj, part);
        }
        if (next == null) {
            // An exact dict that does not have the key has nothing else to
            // offer unless the name is one of its methods, so skip a getattr
            // that would take a lock only to fail.
            if (py.isAnyDictExact(obj) and !isDictMethodName(part)) {
                const missed = undefinedMember(path, i, if (i > 0) obj else null, .{ .text = part });
                if (i > 0) c.Py_DecRef(obj);
                return missed;
            }
            // Sandbox: block dangerous attribute access before getattr
            if (i > 0 and isSandboxBlocked(part)) {
                if (i > 0) c.Py_DecRef(obj);
                return null;
            }
            // Try getattr as fallback (handles Model attributes).
            //
            // The interned key is reused when the path has one, which is the
            // common case: this runs for every name the context does not
            // define, and templates reference optional variables constantly —
            // `tools`, `add_generation_prompt`, a field only some message
            // shapes carry. Building a fresh string to look up a name that is
            // about to fail was 10,249 samples of an 8-thread profile. Falling
            // back to a built string keeps paths made during a render (macro
            // arguments) working, since those carry no interned keys.
            var owned_name: ?*c.PyObject = null;
            defer if (owned_name) |n| c.Py_DecRef(n);
            const attr_name = if (i < path.keys.len and path.keys[i] != null)
                path.keys[i].?
            else blk: {
                // checked: the part is a slice of the template source this process loaded, whose length is
                // a usize that converts exactly to the Py_ssize_t this call takes.
                const built = c.PyUnicode_FromStringAndSize(part.ptr, @intCast(part.len)) orelse return null;
                owned_name = built;
                break :blk built;
            };
            // `GetOptionalAttr` reports a missing attribute by returning 0
            // WITHOUT raising. `PyObject_GetAttr` raises, and CPython builds
            // the "'dict' object has no attribute 'x'" message before we throw
            // it away — 124 of 378 samples in this subtree were formatting
            // exceptions nobody reads. A name the context does not define is
            // the normal case in a template, not an error.
            var attr_val: ?*c.PyObject = null;
            const found = c.PyObject_GetOptionalAttr(obj, attr_name, &attr_val);
            if (found < 0) {
                // A real error from a property or __getattr__, not a miss:
                // the render's error, as `environment.getattr` lets it be.
                if (i > 0) c.Py_DecRef(obj);
                abortRender();
                return null;
            }
            if (attr_val == null) {
                // Jinja's attribute access falls back to SUBSCRIPT: it tries
                // `getattr(obj, name)` and then `obj[name]` before concluding
                // undefined. That is not a curiosity — `dict.from_keys` is a
                // generic alias `dict['from_keys']` whose call invokes
                // `dict(...)`, which is how a corpus template builds its
                // lookup table. Stopping at the failed getattr left the table
                // undefined and every later read of it undefined in turn.
                var subscripted: ?*c.PyObject = null;
                // A NUMERIC component is an integer index: `m.content.0.output`
                // is how a template reaches the first entry of a list, and
                // Jinja resolves it as `content[0]`. Looking it up with the
                // STRING key "0" finds nothing in a list, so the component
                // came back undefined and the `.output` after it raised.
                if (isAllDigits(part)) {
                    const idx = std.fmt.parseInt(c.Py_ssize_t, part, 10) catch -1;
                    if (idx >= 0) {
                        if (c.PySequence_GetItem(obj, idx)) |via_index| {
                            subscripted = via_index;
                        } else if (!clearLookupMiss()) {
                            if (i > 0) c.Py_DecRef(obj);
                            abortRender();
                            return null;
                        }
                    }
                }
                if (subscripted == null) {
                    if (c.PyObject_GetItem(obj, attr_name)) |via_item| {
                        subscripted = via_item;
                    } else if (!clearLookupMiss()) {
                        if (i > 0) c.Py_DecRef(obj);
                        abortRender();
                        return null;
                    }
                }
                if (subscripted) |via_item| {
                    if (i > 0) c.Py_DecRef(obj);
                    obj = via_item;
                    continue;
                }
                const missed = undefinedMember(path, i, if (i > 0) obj else null, .{ .text = part });
                if (i > 0) c.Py_DecRef(obj);
                return missed;
            }
            if (i > 0) c.Py_DecRef(obj);
            obj = attr_val.?;
        } else {
            if (i > 0) c.Py_DecRef(obj);
            obj = next.?;
        }
    }

    return obj;
}

/// A path component did not resolve.
///
/// Undefined renders as empty — but only when it is the LAST component.
/// Traversing INTO an undefined value is an error in Jinja: `{{ a.b }}` with
/// no `b` renders nothing, while `{{ a.b.c }}` raises `UndefinedError`, and
/// `messages[0]['role']` against an empty conversation raises rather than
/// quietly producing nothing.
///
/// The distinction matters for a chat template specifically. A template that
/// indexes an empty message list is asking a question with no answer, and 100
/// corpus templates rely on being told so — rendering a prompt with the answer
/// silently missing is the worst of the three possible outcomes.
/// What an UNDEFINED value presents to a filter: the undefined itself.
///
/// This was a short list — the empty string for eight string filters, nothing
/// for the rest — which meant every other filter had to be added by hand the
/// first time a template used it on a missing value, and twenty-five of them
/// never were. Handing over the real value instead lets each filter answer for
/// itself, and the answers come out right without the engine enumerating them:
/// `count` and `length` read a length of 0, `list` and `sort` iterate nothing,
/// `string` and `upper` stringify to "", `int` and `round` refuse a value with
/// no number in it, and `tojson` refuses a type json does not know.
///
/// `default` is handled before this and must not reach it: its entire purpose
/// is to replace the undefined rather than act on it.
fn undefinedFilterInput(filter_id: i32) ?*c.PyObject {
    if (filter_id == FILTER_DEFAULT) return null;
    return undefinedMarker();
}

/// Is every byte a digit? A path component that is purely numeric is an index.
fn isAllDigits(text: []const u8) bool {
    if (text.len == 0) return false;
    for (text) |ch| {
        if (ch < '0' or ch > '9') return false;
    }
    return true;
}

/// Path component `i` did not resolve: `key` is not on `receiver` (null for a
/// ROOT name, whose receiver is the context).
///
/// The last component is an undefined. Anything after it reads off that
/// undefined and raises, in every undefined mode — `Undefined.__getattr__`
/// fails for Jinja2's Undefined, StrictUndefined and DebugUndefined alike —
/// with the message Jinja2's undefined gives for itself. `debug` mode used to
/// render `{{ user.name }}` as its own text instead; the reference raises.
/// Borrows `receiver`; the caller releases it after.
fn undefinedMember(path: *const VarPath, i: usize, receiver: ?*c.PyObject, key: MissKey) ?*c.PyObject {
    if (i + 1 < path.parts.len) {
        _ = raiseUndefinedLookup(receiver, key);
        abortRender();
        return null;
    }
    noteUndefined(receiver, key);
    return null;
}

/// The same rule between SUBSCRIPTS of one path component.
///
/// `messages[0]['role']` is a single component with two subscripts, so the
/// question "is anything still to come?" is asked twice: another subscript
/// after `next_pos`, or another component after `i`.
fn subscriptUndefined(path: *const VarPath, i: usize, part: []const u8, next_pos: usize, receiver: ?*c.PyObject, key: MissKey) ?*c.PyObject {
    const more_subscripts = next_pos < part.len and part[next_pos] == '[';
    if (more_subscripts or i + 1 < path.parts.len) {
        _ = raiseUndefinedLookup(receiver, key);
        abortRender();
        return null;
    }
    noteUndefined(receiver, key);
    return null;
}

/// The widest text `floatRepr` writes: a sign, seventeen significant digits,
/// a point, three leading fraction zeros (`0.000ddd…`, the last fixed form
/// before the exponent takes over) — or a sign, seventeen digits, a point and
/// `e-324`. Thirty-two covers both with room.
const FLOAT_REPR_MAX = 32;

/// A float as Python's `str()`/`repr()` writes it — the text the reference
/// renders: the shortest digits that read back as the same double, a `.0` on
/// a whole value, an exponent (`1e+16`, `1e-05`) once the point would stand
/// more than sixteen digits right or four places left of the first digit,
/// `-0.0`, `inf`, `-inf`, `nan`. That is `PyOS_double_to_string(v, 'r', 0,
/// Py_DTSF_ADD_DOT_0, NULL)`, which `float.__repr__` calls.
///
/// Zig's `{d}` agreed on the digits and on nothing else: `3.0` rendered `3`,
/// `1e16` seventeen digits, `1e-05` `0.00001` and `-0.0` `-0` — a float the
/// template computed (`10 / 2`, `x|round`) read as an integer, and a template
/// written against the reference printed different text here.
///
/// The layout is done here rather than by calling CPython's function because
/// that function writes its exponent with `PyOS_snprintf`, and on macOS every
/// libc printf takes the process-wide locale lock whatever it formats — the
/// render path stays off it. The digits are Zig's shortest round-trip digits
/// (the same shortest-and-nearest digits CPython's dtoa mode 0 produces); only
/// their placement is Python's rule, and there is no allocation.
///
/// Null only if a bound below were wrong — every buffer is sized by the proof
/// beside it — and then the caller writes the value through `str()` instead
/// of guessing at text.
fn floatRepr(v: f64, buf: *[FLOAT_REPR_MAX]u8) ?[]const u8 {
    if (std.math.isNan(v)) return "nan";
    if (std.math.isInf(v)) return if (v > 0) "inf" else "-inf";
    // The shortest round-trip digits as an integer and a power of ten: Zig's
    // own Ryu step, called directly rather than through a format string, which
    // measured about twenty nanoseconds a float of formatter machinery.
    const decimal = std.fmt.float.binaryToDecimal(
        u64,
        @as(u64, @bitCast(v)),
        std.math.floatMantissaBits(f64),
        std.math.floatExponentBits(f64),
        false,
        &std.fmt.float.Backend64_TablesFull,
    );
    // bounded: seventeen significant digits is the most a shortest f64 form has, and a u64
    // has at most twenty; the loop below refuses (null) rather than writing past the store.
    var digit_store: [24]u8 = undefined;
    var n: usize = 0;
    var rest = decimal.mantissa;
    while (true) {
        if (n == digit_store.len) return null;
        digit_store[digit_store.len - 1 - n] = '0' + @as(u8, @intCast(rest % 10));
        n += 1;
        rest /= 10;
        if (rest == 0) break;
    }
    // bounded: n counts the digits just written at the end of digit_store.
    const all_digits = digit_store[digit_store.len - n ..];
    // Where the decimal point falls, counted from the first digit.
    const decpt: i32 = @as(i32, @intCast(n)) + decimal.exponent;
    const exp10: i32 = decpt - 1;
    while (n > 1 and all_digits[n - 1] == '0') n -= 1;
    const digits = all_digits[0..n];

    // Every append below goes through the Builder, which refuses at FLOAT_REPR_MAX rather
    // than writing past it; a refusal returns null.
    var b = bounds.Builder.init(buf);
    if (std.math.signbit(v)) b.appendByte('-') catch return null;
    if (decpt > -4 and decpt <= 16) {
        if (decpt <= 0) {
            b.append("0.") catch return null;
            // bounded: decpt is above -4 on this branch, so at most three zeros.
            var z: i32 = decpt;
            while (z < 0) : (z += 1) b.appendByte('0') catch return null;
            b.append(digits) catch return null;
        } else {
            // bounded: decpt is 1..16 on this branch.
            const point: usize = @intCast(decpt);
            if (point >= n) {
                b.append(digits) catch return null;
                var z: usize = n;
                while (z < point) : (z += 1) b.appendByte('0') catch return null;
                b.append(".0") catch return null;
            } else {
                b.append(digits[0..point]) catch return null;
                b.appendByte('.') catch return null;
                b.append(digits[point..]) catch return null;
            }
        }
    } else {
        b.appendByte(digits[0]) catch return null;
        if (n > 1) {
            b.appendByte('.') catch return null;
            b.append(digits[1..]) catch return null;
        }
        b.appendByte('e') catch return null;
        b.appendByte(if (exp10 < 0) '-' else '+') catch return null;
        // bounded: an f64 exponent is at most three digits.
        const mag: u32 = @abs(exp10);
        if (mag < 10) b.appendByte('0') catch return null;
        // bounded: three digits of a u32 below 400.
        var ebuf: [4]u8 = undefined;
        // bounded: ebuf holds the three digits of an f64 exponent; a refusal returns null.
        const etext = std.mem.print(&ebuf, "{d}", .{mag}) catch return null;
        b.append(etext) catch return null;
    }
    return b.written();
}

/// Append a float literal's text for an argument that travels as TEXT and is
/// read back by `resolveArgValue`: the `str()` form, so `3.0` stays a float
/// (`{d}` wrote `3`, which read back as an integer), and `1e999` for an
/// infinite literal, whose `str()` form `inf` would read back as a name.
fn appendFloatArgText(v: f64, buf: *std.ArrayList(u8)) !void {
    if (std.math.isInf(v)) {
        try buf.appendSlice(allocator, if (v > 0) "1e999" else "-1e999");
        return;
    }
    // bounded: FLOAT_REPR_MAX — the widest text floatRepr writes, stated beside it.
    var repr_buf: [FLOAT_REPR_MAX]u8 = undefined;
    // bounded: floatRepr writes into repr_buf through a Builder that refuses at its size.
    const text = floatRepr(v, &repr_buf) orelse return error.OutOfMemory;
    // bounded: `buf` is a growable list; `text` is a slice of repr_buf, read, not written.
    try buf.appendSlice(allocator, text);
}

fn writeValue(value: *c.PyObject, out: *OutputBuffer, auto_escape: bool) void {
    // An exact `str` first, because that is what most templates render and it
    // used to be found LAST — after None, bool, int and float checks it can
    // never satisfy, and after the `__html__` probe, which an exact str never
    // carries. Exactness is what makes the reordering safe: a `str` subclass
    // may define `__html__`, so only `CheckExact` may jump the queue, and
    // subclasses fall through to the original order below.
    if (c.PyUnicode_CheckExact(value) != 0) {
        var exact_len: c.Py_ssize_t = 0;
        if (c.PyUnicode_AsUTF8AndSize(value, &exact_len)) |sp| {
            const data = sp[0..@intCast(exact_len)];
            if (auto_escape) htmlEscapeWrite(data, out) else out.write(data);
        }
        return;
    }
    // The engine's own markup: its text is the HTML, written as it stands
    // whatever the escaping setting, and known without an `__html__` lookup.
    if (isSafeText(value)) {
        var safe_len: c.Py_ssize_t = 0;
        if (c.PyUnicode_AsUTF8AndSize(value, &safe_len)) |sp| {
            out.write(sp[0..@intCast(safe_len)]);
        } else c.PyErr_Clear();
        return;
    }

    // None renders as "None", which is what Jinja does — `{{ none }}` is the
    // text None, not nothing. Empty is what an UNDEFINED value renders as, and
    // the two are distinct: an undefined name never reaches here at all,
    // because it resolves to null well before this point. Collapsing None to
    // empty made a template that prints an explicitly-null field silently drop
    // it instead of showing what the caller actually sent.
    if (value == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct))) {
        out.write("None");
        return;
    }

    // Bool
    if (c.PyBool_Check(value) != 0) {
        if (value == py.pyTrue()) out.write("True") else out.write("False");
        return;
    }

    // Int. Python integers are arbitrary precision; a C long is not. Values
    // outside its range (snowflake ids, hashes, 2**64 counters) must render
    // their real digits, so overflow falls through to PyObject_Str below
    // rather than writing a truncated -1. The error PyLong_AsLong set on
    // overflow MUST be cleared here: leaving it pending makes the next
    // unrelated CPython call fail, which surfaced as an OverflowError
    // escaping the renderer entirely — every value >= 2**63 crashed the
    // render, filter or not.
    if (c.PyLong_Check(value) != 0) {
        const val = c.PyLong_AsLong(value);
        if (val != -1 or c.PyErr_Occurred() == null) {
            // bounded: the decimal form of an i64 is at most twenty digits and a sign, and
            // bufPrint refuses rather than writing a partial number.
            var num_buf: [24]u8 = undefined;
            // bounded: the decimal form of an i64 is at most twenty digits and a sign, and
            // bufPrint refuses rather than writing a partial number.
            const s = std.mem.print(&num_buf, "{d}", .{val}) catch return;
            out.write(s);
            return;
        }
        c.PyErr_Clear();
    }

    // Float: what `str()` writes, which is what the reference renders.
    // Exact floats only — a subclass may define its own `__str__`, and falls
    // through to the `str()` call below like any other object.
    if (c.PyFloat_CheckExact(value) != 0) {
        // bounded: FLOAT_REPR_MAX — the widest text floatRepr writes, stated beside it.
        var repr_buf: [FLOAT_REPR_MAX]u8 = undefined;
        // bounded: floatRepr writes into repr_buf through a Builder that refuses at its size;
        // a refusal falls through to the `str()` path below.
        if (floatRepr(c.PyFloat_AsDouble(value), &repr_buf)) |text| {
            out.write(text);
            return;
        }
    }

    // Honor the __html__ protocol (Django SafeString / mark_safe, markupsafe.Markup):
    // such values are already-safe HTML and must NOT be re-escaped. This is only
    // consulted on the escaping path, and exact `str` is fast-pathed away (a plain
    // str never carries __html__), so only str *subclasses* and non-str objects pay
    // the attribute probe. When auto_escape is false the raw str() form is written
    // anyway, so __html__ (whose result equals str() for SafeString/Markup) is moot.
    if (auto_escape and c.PyUnicode_CheckExact(value) == 0) {
        var html_attr: ?*c.PyObject = null;
        const html_rc = c.PyObject_GetOptionalAttr(value, pynames.get(.__html__), &html_attr);
        if (html_rc < 0) c.PyErr_Clear();
        if (html_attr) |ha| c.Py_DecRef(ha);
        if (html_rc > 0) {
            if (c.PyObject_CallMethodNoArgs(value, pynames.get(.__html__))) |html| {
                defer c.Py_DecRef(html);
                var html_len: c.Py_ssize_t = 0;
                if (c.PyUnicode_AsUTF8AndSize(html, &html_len)) |hp| {
                    out.write(hp[0..@intCast(html_len)]);
                    return;
                }
            }
            c.PyErr_Clear();
        }
    }

    // String
    var str_len: c.Py_ssize_t = 0;
    const str_ptr = if (c.PyUnicode_Check(value) != 0)
        c.PyUnicode_AsUTF8AndSize(value, &str_len)
    else blk: {
        // Convert to string. A value that refuses — a strict undefined among
        // them — ends the render: what it raised is the render's error.
        const str_obj = c.PyObject_Str(value) orelse {
            abortRender();
            return;
        };
        defer c.Py_DecRef(str_obj);
        break :blk c.PyUnicode_AsUTF8AndSize(str_obj, &str_len);
    };

    if (str_ptr) |sp| {
        const data = sp[0..@intCast(str_len)];
        if (auto_escape) {
            // HTML escape using SIMD
            htmlEscapeWrite(data, out);
        } else {
            out.write(data);
        }
    }
}

fn htmlEscapeWrite(data: []const u8, out: *OutputBuffer) void {
    var start: usize = 0;
    for (data, 0..) |ch, i| {
        const replacement: ?[]const u8 = switch (ch) {
            '&' => "&amp;",
            '<' => "&lt;",
            '>' => "&gt;",
            '"' => "&quot;",
            '\'' => "&#x27;",
            else => null,
        };
        if (replacement) |r| {
            if (i > start) out.write(data[start..i]);
            out.write(r);
            start = i + 1;
        }
    }
    if (start < data.len) out.write(data[start..]);
}

/// Append `data` to an ArrayList, HTML-escaping & < > " ' so it is safe both in
/// element text and inside a double-/single-quoted attribute value. An
/// allocation failure is returned, never a character silently left out.
fn htmlEscapeAppend(buf: *std.ArrayList(u8), data: []const u8) error{OutOfMemory}!void {
    for (data) |ch| {
        switch (ch) {
            '&' => try buf.appendSlice(allocator, "&amp;"),
            '<' => try buf.appendSlice(allocator, "&lt;"),
            '>' => try buf.appendSlice(allocator, "&gt;"),
            '"' => try buf.appendSlice(allocator, "&quot;"),
            '\'' => try buf.appendSlice(allocator, "&#x27;"),
            else => try buf.append(allocator, ch),
        }
    }
}

/// Recognise a condition's shape. Derived rather than serialised, so the
/// bytecode cache needs no new field and cannot carry a stale one.
fn branchTestFor(expr: ?*const Expr) BranchTest {
    var e = expr orelse return .general;
    var negate = false;
    if (e.type == .unary_not) {
        e = (e.left orelse e.right) orelse return .general;
        negate = true;
    }
    if (e.type == .comparison and !negate) {
        const left = e.left orelse return .general;
        const right = e.right orelse return .general;
        if (right.type != .literal_int) return .general;
        if (e.cmp_op == .none) return .general;
        const key = bareNameKey(left) orelse return .general;
        return .{ .int_cmp = .{ .key = key, .op = e.cmp_op, .rhs = right.int_val } };
    }
    const key = bareNameKey(e) orelse return .general;
    return .{ .truth = .{ .key = key, .negate = negate } };
}

/// The interned dictionary key for an expression that is a single plain name,
/// and null for every other shape — including a name whose key was never
/// interned, which only happens outside a compile.
fn bareNameKey(expr: *const Expr) ?*c.PyObject {
    if (expr.type != .literal_var) return null;
    if (expr.var_path.parts.len != 1) return null;
    if (expr.var_path.keys.len != 1) return null;
    return expr.var_path.keys[0];
}

fn renderIf(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) LoopControl {
    for (node.if_branches) |*branch| {
        if (branch.condition_expr) |expr| {
            if (branch.quickTruth(context)) |taken| {
                if (!taken) continue;
                coverageRecord(branch);
                return renderNodes(branch.body, context, out, depth + 1, null);
            }
            // Answers in C. Building a Python bool here only to test it was
            // most of what an untaken branch cost.
            if (evalTruth(expr, context)) {
                coverageRecord(branch);
                return renderNodes(branch.body, context, out, depth + 1, null);
            }
        } else {
            // else branch — always true
            coverageRecord(branch);
            return renderNodes(branch.body, context, out, depth + 1, null);
        }
    }
    return .normal;
}

// ── Branch coverage ─────────────────────────────────────────────────────
//
// Which branches of a template did a set of inputs actually reach?
//
// A chat template is mostly branching: a `raise_exception` guard no
// well-formed input reaches, a reasoning block that only appears with thinking
// enabled, a tool-response arm that needs a previous tool call. Rendering it
// once and comparing the bytes says nothing about the arms that input did not
// visit, and those are exactly where an engine bug hides — every divergence
// found in this corpus so far lived in a branch the earlier fixtures missed.
//
// A branch is identified by the ADDRESS of its `IfBranch`, which is stable for
// the life of the compiled template because the whole tree is arena-owned.
// That needs no new field on the node and so no matching bytecode-serializer
// change, which is the sort of omission that silently drops a feature on every
// cache hit.
//
// COMPTIME, not a runtime flag. The recorder sits inside `renderIf`, on the
// hot path, and a `threadlocal` read there costs a call to `__tlv_get_addr` on
// macOS — precisely what the render path was optimised to stop doing, and it
// would be paid on every branch of every render forever to serve a measurement
// taken occasionally. With the option off, `coverageRecord` has a
// comptime-false first statement, so the body and the call both fold away and
// `renderIf` compiles to exactly what it did before this existed.
//
//     uv run hyper-build --template-coverage
//
// builds the instrumented variant; `scripts/template_coverage.py` reports it.

const COVERAGE_BUILD = @import("build_options").template_coverage;
// Zero when the feature is compiled out, so the per-thread buffer costs no
// thread-local storage either — 8192 entries is 64 KB per thread, which is not
// something a disabled feature should reserve on every worker.
const COVERAGE_MAX = if (COVERAGE_BUILD) 8192 else 0;

threadlocal var coverage_enabled: bool = false;
// bounded: COVERAGE_MAX entries, which is zero unless this is a coverage build; every write
// into it is guarded against that same length.
threadlocal var coverage_seen: [COVERAGE_MAX]usize = @splat(0);
threadlocal var coverage_len: usize = 0;

/// Note that a branch was taken. Distinct entries only, so the result is a set.
fn coverageRecord(branch: *const IfBranch) void {
    if (comptime !COVERAGE_BUILD) return;
    if (!coverage_enabled) return;
    const id = @intFromPtr(branch);
    for (coverage_seen[0..coverage_len]) |seen| {
        if (seen == id) return;
    }
    if (coverage_len < COVERAGE_MAX) {
        coverage_seen[coverage_len] = id;
        coverage_len += 1;
    }
}

/// Every branch in a compiled template, in source order.
///
/// Depth-first with each branch's body visited immediately after the branch
/// itself, which is the order the branches appear in the template text — so a
/// caller can line the ids up against the `{% if %}` / `{% elif %}` /
/// `{% else %}` tags it finds in the source and name an uncovered one.
fn collectBranchIds(nodes: []const CompiledNode, out: *std.ArrayList(usize)) void {
    for (nodes) |*node| {
        for (node.if_branches) |*branch| {
            out.append(allocator, @intFromPtr(branch)) catch return;
            collectBranchIds(branch.body, out);
        }
        collectBranchIds(node.children, out);
    }
}

/// The same walk, collecting each branch's source text instead of its id.
/// Kept in step with `collectBranchIds` by being the same traversal — index N
/// here is index N there.
fn collectBranchLabels(nodes: []const CompiledNode, out: *std.ArrayList([]const u8)) void {
    for (nodes) |*node| {
        for (node.if_branches) |*branch| {
            out.append(allocator, branch.label) catch return;
            collectBranchLabels(branch.body, out);
        }
        collectBranchLabels(node.children, out);
    }
}

/// The FIRST condition of each branch's if-chain, index-aligned with
/// `collectBranchLabels`.
///
/// An `else` arm labels itself `else`, which says nothing about what it is the
/// else OF — and `else` was the single largest group of unreached arms in the
/// corpus, 85 of them, all indistinguishable. The chain head names the
/// condition that has to be false to reach it, which is the whole question.
///
/// Emitted as a parallel list rather than folded into the label so the two stay
/// aligned with the branch ids by construction, and so no string is built here.
fn collectBranchChains(nodes: []const CompiledNode, out: *std.ArrayList([]const u8)) void {
    for (nodes) |*node| {
        const head: []const u8 = if (node.if_branches.len > 0)
            node.if_branches[0].label
        else
            "";
        for (node.if_branches) |*branch| {
            out.append(allocator, head) catch return;
            collectBranchChains(branch.body, out);
        }
        collectBranchChains(node.children, out);
    }
}

// ── loop.cycle() and loop.changed() C function implementations ──────────────

/// loop.cycle(*args) — returns args[index0 % len(args)]
/// self is the loop_dict, args is the Python *args tuple
fn loopCycleImpl(self_obj: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const loop_dict = self_obj orelse return py.pyNone();
    // local: the loop dictionary is built by this render for this loop and is
    // written only by its own iterations; the int is read before anything else
    // runs.
    const idx_obj = c.PyDict_GetItem(loop_dict, pynames.get(.index0)) orelse return py.pyNone();
    const idx = c.PyLong_AsLong(idx_obj);
    if (idx < 0) return py.pyNone();

    const arg_tuple = args orelse return py.pyNone();
    const nargs = c.PyTuple_Size(arg_tuple);
    if (nargs <= 0) return py.pyNone();

    const pick = @mod(idx, nargs);
    const result = c.PyTuple_GetItem(arg_tuple, pick) orelse return py.pyNone();
    c.Py_IncRef(result);
    return result;
}

/// loop.changed(val) — returns True if val != previous val for this slot
fn loopChangedImpl(self_obj: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const loop_dict = self_obj orelse return py.pyTrue();
    const arg_tuple = args orelse return py.pyTrue();
    if (c.PyTuple_Size(arg_tuple) < 1) return py.pyTrue();

    const val = c.PyTuple_GetItem(arg_tuple, 0) orelse return py.pyTrue();
    // Strong: the comparison below runs the values' own `__eq__`, Python that
    // could write this very slot before the comparison is done with it.
    const prev = dictGetOwned(loop_dict, pynames.get(._changed_prev));
    defer if (prev) |p| c.Py_DecRef(p);

    const changed = if (prev) |p|
        c.PyObject_RichCompareBool(val, p, c.Py_EQ) != 1
    else
        true;

    loopSetBorrowed(loop_dict, .changed_prev, val);
    return if (changed) py.pyTrue() else py.pyFalse();
}

/// `caller()` inside a macro invoked by `{% call %}` — returns the block's
/// body, which was rendered before the macro ran. Its `self` IS that text.
fn callerImpl(self_obj: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const text = self_obj orelse return py.newString("");
    c.Py_IncRef(text);
    return text;
}

var caller_method_def = c.PyMethodDef{
    .ml_name = "caller",
    .ml_meth = @ptrCast(&callerImpl),
    .ml_flags = c.METH_VARARGS,
    .ml_doc = "caller() — the body of the {% call %} block that invoked this macro",
};

var cycle_method_def = c.PyMethodDef{
    .ml_name = "cycle",
    .ml_meth = @ptrCast(&loopCycleImpl),
    .ml_flags = c.METH_VARARGS,
    .ml_doc = "cycle(*args) — cycle through values by loop index",
};

var changed_method_def = c.PyMethodDef{
    .ml_name = "changed",
    .ml_meth = @ptrCast(&loopChangedImpl),
    .ml_flags = c.METH_VARARGS,
    .ml_doc = "changed(val) — True if val changed since last call",
};

/// loop(iterable) — recursive for-loop re-entry. Called from templates as {{ loop(item.children) }}.
/// Renders the for-body with the given iterable, incrementing loop.depth.
fn loopRecurseImpl(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const arg_tuple = args orelse return py.newString("");
    if (c.PyTuple_Size(arg_tuple) < 1) return py.newString("");
    const new_iterable = c.PyTuple_GetItem(arg_tuple, 0) orelse return py.newString("");

    const state = render_state.recursive_for orelse return py.newString("");

    // Save and increment recursion depth
    const prev_state = render_state.recursive_for;
    var new_state = state;
    new_state.rec_depth = state.rec_depth + 1;
    render_state.recursive_for = new_state;
    defer render_state.recursive_for = prev_state;

    // Run the for-loop iteration on the new iterable. No lazy filter: a
    // recursive loop always exposes `loop`, so its filter was applied to the
    // sequence before the first iteration.
    _ = renderForIterable(new_iterable, state.for_body, state.for_var, state.is_unpacking, state.out, state.depth, new_state.rec_depth, state.loop_uses, null);

    return py.newString("");
}

var recurse_method_def = c.PyMethodDef{
    .ml_name = "loop_recurse",
    .ml_meth = @ptrCast(&loopRecurseImpl),
    .ml_flags = c.METH_VARARGS,
    .ml_doc = "loop(iterable) — recursively render for-loop body",
};

fn renderFor(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    // Resolve the iterable.
    //
    // An undefined one becomes the undefined VALUE rather than an early exit,
    // because the FILTERS below still have to run on it: `{% for x in missing
    // | slice(2) %}` iterates twice over empty slices in the reference, and
    // returning here skipped the filter and iterated nothing. With no filters
    // the value iterates to nothing anyway, which reaches the same `{% else %}`
    // by the ordinary route.
    var iterable = if (node.expr) |expr|
        (evalExpr(expr, context) orelse (undefinedMarker() orelse {
            _ = renderNodes(node.for_empty, context, out, depth + 1, null);
            return;
        }))
    else
        (resolveVar(&node.for_iter, context) orelse (undefinedMarker() orelse {
            _ = renderNodes(node.for_empty, context, out, depth + 1, null);
            return;
        }));
    defer c.Py_DecRef(iterable);

    // Apply filters to iterable
    for (node.filters) |*filter| {
        const new_val = applyFilter(filter, iterable, context);
        if (new_val) |nv| {
            c.Py_DecRef(iterable);
            iterable = nv;
        }
    }

    const is_unpacking = std.mem.find(u8, node.for_var, ",") != null;

    // Loop filter (`{% for k in d if cond %}`) is applied BEFORE the loop
    // object exists, so `loop.length` / `loop.last` / `loop.index` count only
    // items that passed — matching Jinja, which filters the sequence up front.
    // Skipping inside the body would give the right text but wrong metadata,
    // and `loop.last` drives the comma placement in half these templates.
    // A body that reads nothing off `loop` can have its filter applied item by
    // item during the render instead, which skips building the filtered
    // sequence entirely. The condition is required: `loop.length`, `loop.last`
    // and `loop.revindex` all count only items that PASSED, so a body using
    // them needs the filtered sequence to exist before the first iteration —
    // and `loop.last` is what drives comma placement in half these templates.
    const lazy_filter: ?*const Expr =
        if (node.for_filter != null and node.loop_uses == LOOP_USES_NONE)
            node.for_filter
        else
            null;
    if (lazy_filter == null) {
        if (node.for_filter) |cond| {
            if (filterIterable(iterable, cond, context, node.for_var, is_unpacking)) |kept| {
                c.Py_DecRef(iterable);
                iterable = kept;
            }
        }
    }

    const length = c.PyObject_Length(iterable);
    if (length < 0) {
        // NO LENGTH AT ALL, which is not the same as a length of zero. An
        // empty list iterates zero times and owes its `{% else %}`; `None` is
        // not iterable and Jinja raises `'NoneType' object is not iterable`.
        // Treating them alike rendered an assistant turn carrying null content
        // as nothing at all, and the `PyErr_Clear()` at the end of this
        // function meant the failure reached neither the output nor the caller.
        //
        // A generator has no length either and must still iterate, so this is
        // only fatal when the object also refuses an iterator.
        c.PyErr_Clear();
        if (c.PyObject_GetIter(iterable)) |probe| {
            c.Py_DecRef(probe);
        } else {
            abortRender();
            return;
        }
    } else if (length == 0) {
        _ = renderNodes(node.for_empty, context, out, depth + 1, null);
        return;
    }

    const is_recursive = std.mem.eql(u8, node.text, "recursive");

    // Set parent context for scoped loop body
    const prev_parent_ctx = render_state.recursive_parent;
    render_state.recursive_parent = context;
    defer render_state.recursive_parent = prev_parent_ctx;

    // For recursive loops: set up threadlocal state for loop() callable
    if (is_recursive) {
        const prev_state = render_state.recursive_for;
        render_state.recursive_for = .{
            .for_body = node.for_body,
            .for_var = node.for_var,
            .is_unpacking = is_unpacking,
            .out = out,
            .depth = depth,
            .rec_depth = 1,
            // Recursive loops always expose loop.depth and the loop() callable.
            .loop_uses = node.loop_uses | LOOP_USES_BASIC,
        };
        defer render_state.recursive_for = prev_state;
        // A recursive loop always exposes `loop`, so it never takes the lazy
        // path and its filter was already applied above.
        _ = renderForIterable(iterable, node.for_body, node.for_var, is_unpacking, out, depth, 1, node.loop_uses | LOOP_USES_BASIC, null);
    } else {
        const rendered = renderForIterable(iterable, node.for_body, node.for_var, is_unpacking, out, depth, 0, node.loop_uses, lazy_filter);
        // With a lazy filter the emptiness test above saw the UNFILTERED
        // sequence, so a loop whose items all fail the condition has rendered
        // nothing and still owes its `{% else %}` clause.
        if (rendered == 0 and lazy_filter != null) {
            _ = renderNodes(node.for_empty, context, out, depth + 1, null);
        }
    }
    c.PyErr_Clear();
}

/// Core for-loop iteration — shared between renderFor and recursive loop() calls.
/// rec_depth: 0 = non-recursive, 1+ = recursive depth level
fn renderForIterable(
    iterable: *c.PyObject,
    for_body: []const CompiledNode,
    for_var: []const u8,
    is_unpacking: bool,
    out: *OutputBuffer,
    depth: usize,
    rec_depth: usize,
    /// Which parts of `loop` the body reads, from scanLoopUsage at parse time.
    loop_uses: u8,
    /// The `if` clause of `{% for x in xs if cond %}`, evaluated per item
    /// INSTEAD of pre-filtering the sequence — but only when the body reads
    /// nothing off `loop`. See `renderFor` for why that condition is required.
    lazy_filter: ?*const Expr,
) usize {
    const length = c.PyObject_Length(iterable);
    if (length < 0) {
        // NO LENGTH AT ALL, which is different from a length of zero. An empty
        // list iterates zero times; `None` is not iterable and Jinja raises
        // `'NoneType' object is not iterable`. Treating the two the same
        // rendered an assistant turn carrying null content as nothing, and
        // `renderFor` clears the pending error on its way out, so the failure
        // reached neither the output nor the caller.
        //
        // A generator has no length either and must still iterate, so the
        // error is only fatal when the object also refuses an iterator.
        c.PyErr_Clear();
        const probe = c.PyObject_GetIter(iterable) orelse {
            abortRender();
            return 0;
        };
        c.Py_DecRef(probe);
    } else if (length == 0) {
        return 0;
    }

    // Parse unpack var names if needed
    var unpack_names: std.ArrayList([]const u8) = .empty;
    defer unpack_names.deinit(allocator);
    if (is_unpacking) {
        var it = std.mem.splitScalar(u8, for_var, ',');
        while (it.next()) |part| {
            const name = std.mem.trim(u8, part, " ");
            if (name.len > 0) unpack_names.append(allocator, name) catch {};
        }
    }

    const loop_dict = c.PyDict_New() orelse return 0;
    defer loopRelease(loop_dict);

    // Scoped context for loop body
    // For recursive re-entry, we still need a scoped context to prevent set leakage
    // Use a fresh dict based on the iterable's parent context
    // The loop body's scope. This used to be a fresh dict UPDATED with the
    // whole parent context — a full copy per loop, which for a chat template
    // looping over messages is the single largest copy in a render, and the
    // one that made copies contend across threads.
    //
    // The parent is now reached by fallback instead. `renderForIterable` is
    // called both from `renderFor`, which has the context, and from
    // `loopRecurseImpl`, which does not, so the parent comes from the same
    // threadlocal that already existed for that reason.
    // True only in the deep-nesting fallback, where `loop_ctx` HOLDS the
    // parent's bindings instead of reaching them by fallback — and so must
    // never be cleared between iterations.
    var holds_parent_copy = false;
    // Fetched once for the whole loop. The abort check below runs on EVERY
    // iteration, so reading it through the thread-local there made a long loop
    // pay `tlv_get_addr` per item — this function was the second-largest
    // caller of it after `renderNodes`.
    const thread_state = out.state;
    const loop_ctx = if (thread_state.recursive_parent) |parent|
        (scopeEnter(parent) orelse blk: {
            // Nesting deeper than the scope stack: fall back to copying, which
            // is what this always did.
            const copied = c.PyDict_New() orelse return 0;
            _ = c.PyDict_Update(copied, parent);
            holds_parent_copy = true;
            break :blk copied;
        })
    else
        (c.PyDict_New() orelse return 0);
    const scoped = thread_state.recursive_parent != null and thread_state.scope_depth > 0;
    defer {
        if (scoped) scopeExit();
        c.Py_DecRef(loop_ctx);
    }

    // ── Loop-invariant setup, hoisted out of the iteration ──────────────
    //
    // These were rebuilt on EVERY iteration: two PyCFunction allocations, a
    // PyLong for a constant length, and a mapping write that rebound a dict
    // whose identity never changed. On an 8-element loop that is 16 wasted
    // object allocations and 32 wasted dict writes, which is why the marginal
    // cost of a for-loop measured far above the rest of the render path.
    // A body that never mentions `loop` pays nothing for it. `loop_uses` is
    // computed at parse time and errs toward "needed" (see scanLoopUsage), so
    // skipping here can only skip work the body provably cannot observe.
    const wants_loop = loop_uses != LOOP_USES_NONE;
    if (wants_loop) {
        loopSet(loop_dict, .length, py.newInt(length));

        // Built only for a body that names them. Everything else in `loop` is
        // a value; these two are objects that have to be constructed, and a
        // profile found them being made for loops that never call them.
        if (loop_uses & LOOP_USES_CYCLE != 0) {
            const cycle_func = c.PyCFunction_New(&cycle_method_def, loop_dict);
            if (cycle_func) |cf| {
                loopSetBorrowed(loop_dict, .cycle, cf);
                c.Py_DecRef(cf);
            }
        }
        if (loop_uses & LOOP_USES_CHANGED != 0) {
            const changed_func = c.PyCFunction_New(&changed_method_def, loop_dict);
            if (changed_func) |chf| {
                loopSetBorrowed(loop_dict, .changed, chf);
                c.Py_DecRef(chf);
            }
        }
        // The body reads `loop` out of the context; the dict is mutated in
        // place, so one binding covers every iteration.
        loopSetBorrowed(loop_ctx, .loop, loop_dict);
    }

    // ── Loop-variable keys, built once ──────────────────────────────────
    //
    // Binding the loop variable used to cost a heap allocation and free per
    // iteration (dupeZ of the name, only to obtain a NUL terminator) plus a
    // PyMapping_SetItemString, which rebuilds the key string and goes through
    // the generic mapping protocol on every call. The names are fixed for the
    // whole loop, so the key objects are created once here and reused; the
    // context is a real dict, so PyDict_SetItem is the direct path.
    //
    // Keys are interned so the dict can take its pointer-equality fast path
    // on every subsequent lookup of the same name from the body.
    // Inline storage: a loop binds one name, or a handful when unpacking, so
    // the common case must not touch the allocator. Anything wider than this
    // falls back to the heap rather than being truncated.
    var bind_keys_inline: [8]*c.PyObject = undefined;
    var bind_keys_heap: ?[]*c.PyObject = null;
    var bind_keys_len: usize = 0;
    defer {
        var bi: usize = 0;
        while (bi < bind_keys_len) : (bi += 1) {
            c.Py_DecRef(if (bind_keys_heap) |h| h[bi] else bind_keys_inline[bi]);
        }
        if (bind_keys_heap) |h| allocator.free(h);
    }
    const bind_count = if (is_unpacking) unpack_names.items.len else 1;
    if (bind_count > bind_keys_inline.len) {
        bind_keys_heap = allocator.alloc(*c.PyObject, bind_count) catch return 0;
    }
    {
        var ki: usize = 0;
        while (ki < bind_count) : (ki += 1) {
            const name = if (is_unpacking) unpack_names.items[ki] else for_var;
            // cimport types the intern parameter as [*c][*c]PyObject, so the
            // pointer is taken through a c_ptr-compatible local.
            var key_c: [*c]c.PyObject = py.newString(name) orelse return 0;
            c.PyUnicode_InternInPlace(&key_c);
            if (bind_keys_heap) |h| h[ki] = key_c else bind_keys_inline[ki] = key_c;
            bind_keys_len += 1;
        }
    }

    // Iterating something that is not iterable is an ERROR, and taking custody
    // of it is what makes that stick. Leaving it pending happened to work at
    // the top level, where `render` checks for a pending exception on the way
    // out — but inside another loop or a macro, whatever ran next cleared it,
    // and `{% for item in content %}` over a null content rendered nothing at
    // all. A template that drops a turn from a prompt without saying so is the
    // failure this engine most needs to not have.
    const iter = c.PyObject_GetIter(iterable) orelse {
        abortRender();
        return 0;
    };
    defer c.Py_DecRef(iter);

    // What this loop itself binds into the scope: the loop variable, or each
    // name when unpacking, plus `loop` when the body reads it. A size above
    // this means the BODY bound something.
    const invariant_keys: c.Py_ssize_t =
        @intCast(bind_keys_len + @as(usize, @intFromBool(wants_loop)));

    var index: c.Py_ssize_t = 0;
    while (c.PyIter_Next(iter)) |item| {
        defer c.Py_DecRef(item);

        // Stop the loop as well as the body. Left running, the next
        // `PyIter_Next` sees the exception the template raised, reports the
        // iterator as exhausted and clears it — turning a rejected input back
        // into a successful, empty render.
        if (thread_state.aborted) break;

        // An assignment inside a for body is scoped to the ITERATION: at the
        // top of each pass, a name is what it was before the loop. Carrying
        // one forward is the difference between Jinja's answer and a
        // reasonable-looking wrong one — a template that writes
        // `{% set first = false %}` on its first user turn expects EVERY turn
        // to be treated as the first, because that is what the reference does,
        // and one that guards a prefix on it emitted the prefix once instead
        // of always.
        //
        // Clearing is safe because the scope's contents are only ever what
        // this loop and its body put there; the enclosing context is reached
        // through the scope chain, not through this dictionary. The one
        // exception is the fallback that copies the parent in.
        //
        // Only when the body actually BOUND something, which the scope's own
        // size answers in one call: everything this loop puts there is counted
        // in `invariant_keys`, so anything above that came from the body. Most
        // loop bodies assign nothing, and clearing a dictionary that is
        // already exactly right cost the commonest loop in a chat template
        // more than the scoping is worth.
        if (index > 0 and !holds_parent_copy and
            c.PyDict_Size(loop_ctx) > invariant_keys)
        {
            c.PyDict_Clear(loop_ctx);
            if (wants_loop) loopSetBorrowed(loop_ctx, .loop, loop_dict);
        }

        if (is_unpacking) {
            var ui: usize = 0;
            while (ui < bind_keys_len) : (ui += 1) {
                const key = if (bind_keys_heap) |h| h[ui] else bind_keys_inline[ui];
                const sub_item = c.PySequence_GetItem(item, @intCast(ui));
                if (sub_item) |si| {
                    _ = c.PyDict_SetItem(loop_ctx, key, si);
                    c.Py_DecRef(si);
                } else {
                    c.PyErr_Clear();
                }
            }
        } else {
            _ = c.PyDict_SetItem(loop_ctx, if (bind_keys_heap) |h| h[0] else bind_keys_inline[0], item);
        }

        // Set loop dict — F13(c): each value is a NEW reference; dictSetSteal
        // inserts then drops our ref so these no longer leak per iteration.
        if (!wants_loop) {
            // `{% for x in xs if cond %}` with a body that never reads `loop`:
            // test the item here rather than building a filtered sequence
            // first. The loop variable is already bound, so the condition sees
            // exactly what the body would, and a rejected item costs one
            // expression evaluation instead of an append plus a second pass.
            if (lazy_filter) |cond| {
                if (!evalTruth(cond, loop_ctx)) continue;
            }
            const ctl_fast = renderNodes(for_body, loop_ctx, out, depth + 1, null);
            if (ctl_fast == .break_loop) break;
            index += 1;
            continue;
        }
        loopSet(loop_dict, .index0, py.newInt(index));
        loopSet(loop_dict, .index, py.newInt(index + 1));
        loopSet(loop_dict, .revindex, py.newInt(length - index));
        loopSet(loop_dict, .revindex0, py.newInt(length - index - 1));
        loopSet(loop_dict, .first, if (index == 0) py.pyTrue() else py.pyFalse());
        loopSet(loop_dict, .last, if (index == length - 1) py.pyTrue() else py.pyFalse());
        // `length` is loop-invariant and is set once before the loop.

        // `loop.nextitem` — one-item lookahead. Templates decide whether a
        // tool-response block emits its terminator with
        // `if not loop.last and loop.nextitem.role != "tool"`, so without it
        // an <|im_end|> goes missing mid-conversation. Undefined on the last
        // iteration, matching Jinja; the stale value from the previous pass
        // must therefore be REMOVED, since loop_dict is reused across
        // iterations and would otherwise report the second-to-last item.
        if (loop_uses & LOOP_USES_NEXTITEM == 0) {
            // Body never reads loop.nextitem: skip the sequence lookahead.
        } else if (index + 1 < length) {
            if (c.PySequence_GetItem(iterable, index + 1)) |next_item| {
                loopSetBorrowed(loop_dict, .nextitem, next_item);
                c.Py_DecRef(next_item);
            } else {
                c.PyErr_Clear();
                loopDelete(loop_dict, .nextitem);
            }
        } else {
            loopDelete(loop_dict, .nextitem);
        }

        // Recursive depth tracking
        if (rec_depth > 0) {
            loopSet(loop_dict, .depth, py.newInt(@intCast(rec_depth)));
            loopSet(loop_dict, .depth0, py.newInt(@intCast(rec_depth - 1)));
            // Add loop() callable for recursive re-entry
            const recurse_func = c.PyCFunction_New(&recurse_method_def, loop_dict);
            if (recurse_func) |rf| {
                loopSetBorrowed(loop_dict, .call, rf);
                c.Py_DecRef(rf);
            }
            // Also make loop itself callable (Jinja2: {{ loop(items) }})
            // We achieve this by setting loop as a special callable in the context
        }

        // `cycle` and `changed` are bound to loop_dict, which keeps its
        // identity for the whole loop — they are installed once before it.

        if (loop_uses & LOOP_USES_PREVITEM != 0) {
            if (index > 0) {
                // local: this render's own loop dictionary; the value goes
                // straight back into it, the dict taking its own reference.
                if (c.PyDict_GetItem(loop_dict, pynames.get(._prev))) |prev| {
                    loopSetBorrowed(loop_dict, .previtem, prev);
                }
            }
            loopSetBorrowed(loop_dict, .prev, item);
        }

        // `loop` is bound into loop_ctx once before the loop; the dict is
        // mutated in place, so rebinding it every iteration was a mapping
        // write that could never change anything.

        const ctl = renderNodes(for_body, loop_ctx, out, depth + 1, null);
        if (ctl == .break_loop) break;
        index += 1;
    }
    return @intCast(index);
}

/// A value moving through expression evaluation.
///
/// The evaluator used to speak only in `*PyObject`, so every intermediate was
/// boxed even when nothing was going to look at it as a Python value: a length
/// became a PyLong on its way to being printed as text, a comparison boxed both
/// operands and returned a PyBool that a C `if` immediately unwrapped, `not x`
/// allocated a bool to answer a question the caller had asked in C. Six of the
/// constructs Jinja2 still beat us on were the same missing abstraction rather
/// than six separate problems.
///
/// A Value can hold the result natively OR hold a Python object, and only
/// crosses into Python when something genuinely needs an object. Ownership: the
/// `object` case is OWNED and must be released with `deinit`; every other case
/// owns nothing.
const Value = union(enum) {
    /// The expression did not resolve. Jinja's Undefined: equal to nothing,
    /// unequal to everything, falsy.
    missing,
    none,
    boolean: bool,
    int: i64,
    float: f64,
    object: *c.PyObject,

    fn deinit(self: Value) void {
        switch (self) {
            .object => |obj| c.Py_DecRef(obj),
            else => {},
        }
    }

    fn truthy(self: Value) bool {
        return switch (self) {
            .missing, .none => false,
            .boolean => |b| b,
            .int => |i| i != 0,
            .float => |f| f != 0.0,
            .object => |obj| objectTruth(obj),
        };
    }

    /// This value as a number, when it is one. Used by the arithmetic and
    /// comparison fast paths to stay out of Python entirely.
    fn asFloat(self: Value) ?f64 {
        return switch (self) {
            .int => |i| @floatFromInt(i),
            .float => |f| f,
            // A bool is deliberately NOT a number here. Python says
            // `True == 1`, but treating it as one would also make
            // `True < 2` succeed by numeric comparison, and the object path
            // gets all of that right already.
            else => null,
        };
    }

    /// Take ownership of a Python object, unwrapping the scalar kinds into
    /// native form.
    ///
    /// Without this the type is half a design: a comparison like `{% if n > 1 %}`
    /// has one literal operand, which is already native, and one variable
    /// operand, which arrives from the context as a PyObject — so the numeric
    /// path never fires and both sides get boxed anyway. Narrowing on the way
    /// IN is what lets the rest stay out of Python.
    ///
    /// EXACT type checks only. A `bool` is an `int` and an `IntEnum` is an
    /// `int`, but they print differently and compare differently, so only the
    /// precise builtin types are unwrapped; subclasses stay objects and keep
    /// every behaviour they had.
    fn adopt(obj: *c.PyObject) Value {
        if (obj == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct))) {
            c.Py_DecRef(obj);
            return .none;
        }
        if (c.PyBool_Check(obj) != 0) {
            const is_true = obj == py.pyTrue();
            c.Py_DecRef(obj);
            return .{ .boolean = is_true };
        }
        if (c.PyLong_CheckExact(obj) != 0) {
            const value = c.PyLong_AsLongLong(obj);
            if (value != -1 or c.PyErr_Occurred() == null) {
                c.Py_DecRef(obj);
                return .{ .int = value };
            }
            // Outside i64 — a snowflake id, a hash, 2**64. Clear the overflow
            // and keep it as an object so its real digits survive.
            c.PyErr_Clear();
            return .{ .object = obj };
        }
        if (c.PyFloat_CheckExact(obj) != 0) {
            const value = c.PyFloat_AsDouble(obj);
            c.Py_DecRef(obj);
            return .{ .float = value };
        }
        return .{ .object = obj };
    }

    /// A Python object for this value, owned by the caller. Only call this
    /// when an object is actually required — building one is the cost the
    /// type exists to avoid.
    fn materialize(self: Value) ?*c.PyObject {
        return switch (self) {
            .missing => null,
            .none => py.pyNone(),
            .boolean => |b| if (b) py.pyTrue() else py.pyFalse(),
            .int => |i| py.newInt(i),
            .float => |f| c.PyFloat_FromDouble(f),
            .object => |obj| blk: {
                c.Py_IncRef(obj);
                break :blk obj;
            },
        };
    }
};

/// Evaluate an expression, keeping the result out of Python where possible.
///
/// Handles the shapes that appear in conditions and arithmetic natively and
/// delegates everything else to `evalExpr`, so no expression type loses
/// coverage and the two cannot disagree about semantics.
fn evalValue(expr: *const Expr, context: *c.PyObject) Value {
    switch (expr.type) {
        .literal_var => {
            // A plain name found in this context skips the general path's
            // resolution; `adopt` copies a scalar out and drops the reference
            // the lookup took. Conditions and comparisons are mostly built
            // from such names.
            if (ownedName(expr, context)) |obj| return Value.adopt(obj);
        },
        .literal_int => return .{ .int = expr.int_val },
        .literal_bool => return .{ .boolean = expr.int_val != 0 },
        .literal_float => return .{ .float = expr.float_val },
        .literal_none => return .none,
        .unary_not => {
            const operand = expr.left orelse expr.right orelse return .{ .boolean = true };
            const inner = evalValue(operand, context);
            defer inner.deinit();
            return .{ .boolean = !inner.truthy() };
        },
        .binary_and => {
            const left = expr.left orelse return .{ .boolean = false };
            const right = expr.right orelse return .{ .boolean = false };
            const lv = evalValue(left, context);
            defer lv.deinit();
            if (!lv.truthy()) return .{ .boolean = false };
            const rv = evalValue(right, context);
            defer rv.deinit();
            return .{ .boolean = rv.truthy() };
        },
        .binary_or => {
            const left = expr.left orelse return .{ .boolean = false };
            const right = expr.right orelse return .{ .boolean = false };
            const lv = evalValue(left, context);
            defer lv.deinit();
            if (lv.truthy()) return .{ .boolean = true };
            const rv = evalValue(right, context);
            defer rv.deinit();
            return .{ .boolean = rv.truthy() };
        },
        .comparison => {
            const left = expr.left orelse return .{ .boolean = false };
            const right = expr.right orelse return .{ .boolean = false };
            const lv = evalValue(left, context);
            defer lv.deinit();
            const rv = evalValue(right, context);
            defer rv.deinit();

            // Undefined compares equal to nothing and unequal to everything.
            // Ordering against it is false rather than the exception Jinja
            // raises: a render that keeps going is worth more here than an
            // error nobody catches.
            if (lv == .missing or rv == .missing) {
                const both = lv == .missing and rv == .missing;
                return switch (expr.cmp_op) {
                    .eq => .{ .boolean = both },
                    .ne => .{ .boolean = !both },
                    else => .{ .boolean = false },
                };
            }

            // Both numeric: compare without boxing either side.
            if (lv.asFloat()) |a| {
                if (rv.asFloat()) |b| {
                    return .{ .boolean = switch (expr.cmp_op) {
                        .eq => a == b,
                        .ne => a != b,
                        .lt => a < b,
                        .gt => a > b,
                        .le => a <= b,
                        .ge => a >= b,
                        .none => false,
                    } };
                }
            }

            // Anything else is Python's to decide.
            const lo = lv.materialize() orelse return .{ .boolean = false };
            defer c.Py_DecRef(lo);
            const ro = rv.materialize() orelse return .{ .boolean = false };
            defer c.Py_DecRef(ro);
            const op: c_int = switch (expr.cmp_op) {
                .eq => c.Py_EQ,
                .ne => c.Py_NE,
                .lt => c.Py_LT,
                .gt => c.Py_GT,
                .le => c.Py_LE,
                .ge => c.Py_GE,
                .none => return .{ .boolean = false },
            };
            const result = c.PyObject_RichCompareBool(lo, ro, op);
            if (result < 0) {
                // A strict undefined refuses even equality: that ends the
                // render. Any other refusal is false.
                if (isUndefinedValue(lo) or isUndefinedValue(ro)) abortRender() else c.PyErr_Clear();
                return .{ .boolean = false };
            }
            return .{ .boolean = result == 1 };
        },
        else => {},
    }
    const obj = evalExpr(expr, context) orelse {
        // A strict undefined used as a condition refuses, as
        // StrictUndefined's `__bool__` does; the silent and debug ones are
        // false.
        if (render_state.undefined_mode == .strict and !render_state.aborted and c.PyErr_Occurred() == null) {
            raiseUndefinedUse("value is undefined", .{});
            abortRender();
            return .missing;
        }
        c.PyErr_Clear();
        return .missing;
    };
    return Value.adopt(obj);
}

/// A condition's object, as true or false. A value whose `__bool__` raises is
/// false, so the render keeps going — except an undefined, whose refusal is
/// strict mode's answer and ends the render.
fn objectTruth(obj: *c.PyObject) bool {
    const truth = c.PyObject_IsTrue(obj);
    if (truth < 0) {
        if (isUndefinedValue(obj)) abortRender() else c.PyErr_Clear();
        return false;
    }
    return truth == 1;
}

/// Truthiness of a condition, without building the Python object that answer
/// would otherwise travel in.
///
/// `{% if not x %}` used to evaluate the whole expression into a Python bool
/// and then ask that bool whether it was true — materialising a value purely to
/// convert it straight back to a C bool. The shapes that appear in conditions
/// are known, so they can answer in C directly:
///
///   - `not e`      recurses and inverts, with no bool object either side
///   - `a and b`    stops at the first falsy operand
///   - `a or b`     stops at the first truthy one
///
/// Anything else falls back to the general evaluator. A failed evaluation is
/// false rather than an error: an item whose condition raises is skipped, which
/// is what the previous pre-filtering did.
fn evalTruth(cond: *const Expr, context: *c.PyObject) bool {
    // `{% if x %}` and `{% if not x %}` are the commonest conditions there are,
    // and one dictionary lookup plus the truth slot answers them without the
    // general path. The lookup's reference is held across `__bool__`, which
    // is Python and may run while another thread writes the context.
    switch (cond.type) {
        .literal_var => {
            if (ownedName(cond, context)) |obj| {
                defer c.Py_DecRef(obj);
                return objectTruth(obj);
            }
        },
        .unary_not => {
            if (cond.left orelse cond.right) |operand| {
                return !evalTruth(operand, context);
            }
        },
        else => {},
    }
    const value = evalValue(cond, context);
    defer value.deinit();
    return value.truthy();
}

/// A NEW reference to a plain single-name variable, or null when the
/// expression is not one or the name is not in this context.
///
/// Null does not mean undefined — the caller falls through to the general
/// path, which also consults the scope chain and globals. This only skips the
/// general path's resolution in the case that dominates.
///
/// It returned a BORROWED reference, to skip the reference count, and that
/// was the hazard: on the `render_string` path the context is the CALLER's
/// dict, so another thread writing that key could free the value while a
/// `__bool__` or a comparison was still reading it. `PyDict_GetItemRef` takes
/// the reference under the dict's lock, in the one call the read already was.
fn ownedName(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    if (expr.var_path.parts.len != 1) return null;
    if (expr.var_path.keys.len != 1) return null;
    // checked: the two lines above return unless the path has exactly one part and exactly one
    // key. (The scanner reads the subscript as a fixed-size array declaration; it is an index
    // into a slice, bounded by that test.)
    const key = expr.var_path.keys[0] orelse return null;
    if (!py.isAnyDict(context)) return null;
    return dictGetOwned(context, key);
}

fn renderSetVar(node: *const CompiledNode, context: *c.PyObject) void {
    // Use expression evaluator if this is a computed expression
    var value = if (node.expr) |expr|
        evalExpr(expr, context)
    else
        resolveVar(&node.var_path, context);

    // An UNRESOLVED name still has to reach the filter chain: the entire point
    // of `{% set x = missing | default('d') %}` is that the base is undefined.
    // Bailing out here meant `default` never ran and `x` stayed unset, which
    // silently emptied every branch downstream of it.
    // Strict and debug: the miss is a VALUE the target carries — `ns.v` or a
    // name — as the reference stores its Undefined, so what it raises or
    // prints later names this miss.
    const store_undefined = render_state.undefined_mode != .silent;
    if (value == null and node.filters.len == 0 and store_undefined and
        !render_state.aborted and c.PyErr_Occurred() == null)
    {
        value = undefinedMarker() orelse return;
    }
    if (value == null) {
        if (node.filters.len == 0) {
            // Assigning something undefined UNBINDS the target rather than
            // leaving whatever was there. Returning early kept the previous
            // value, so `{% set ns.name = call[-1].name %}` left a namespace
            // holding its initial `none` when the attribute did not exist —
            // and the template's own `{% if ns.name is none %}` guard then
            // rejected input it should have accepted. Jinja stores its
            // Undefined there, which is neither the old value nor none.
            unbindSetTarget(node, context);
            return;
        }
        if (filtersRefuseUndefined(node.filters)) return;
        // An undefined base still has to reach `default`, which is the whole
        // point of `{% set x = missing | default('d') %}`. Resolving the
        // default HERE rather than passing None down keeps the two apart:
        // `none | default('d')` is none in Jinja, because none is defined.
        value = defaultForUndefined(node.filters, context);
        if (value == null) {
            // No `default`, so the chain RUNS on the undefined itself — the
            // same rule the printing path follows, and the two have to agree:
            // `{% set x = missing | trim %}` binds "" exactly as
            // `{{ missing | trim }}` prints it. Leaving the target undefined
            // instead put an undefined where the template expected a string,
            // and the next `+` on it refused.
            value = undefinedFilterInput(node.filters[0].native_id);
        }
        if (value == null) {
            if (!store_undefined or render_state.aborted or c.PyErr_Occurred() != null) {
                unbindSetTarget(node, context);
                return;
            }
            value = undefinedMarker() orelse return;
        }
    }

    // Apply the filter chain. `{% set %}` parsed its filters but never ran
    // them, so the assignment stored the raw value.
    for (node.filters) |*filter| {
        if (applyFilter(filter, value.?, context)) |filtered| {
            c.Py_DecRef(value.?);
            value = filtered;
        }
    }
    defer c.Py_DecRef(value.?);

    // Check for dot-path assignment: {% set ns.counter = expr %}
    if (std.mem.find(u8, node.set_name, ".")) |dot_pos| {
        // Split on first dot: "ns" + "counter"
        const obj_name = node.set_name[0..dot_pos];
        const attr_name = node.set_name[dot_pos + 1 ..];
        // `{% set ns.field = ... %}` is how every namespace accumulator in a
        // chat template advances, so it runs constantly. Terminating both
        // halves on the stack removes two allocations from each one.
        // Cached key objects rather than the `*String` APIs. Those intern
        // their key, interning takes a process-wide lock, and `{% set %}` runs
        // constantly — which is what stopped a real template from scaling past
        // three threads. The stack-buffer dance that used to be here existed
        // only to produce the NUL-terminated string those APIs wanted, and
        // goes away with them; there is no length limit to fall back from now.
        // Scope-aware: `{% set ns.field = ... %}` inside a loop or macro has to
        // find the namespace its ENCLOSING scope created. That worked when a
        // scope was a copy of the parent — the copy carried `ns`, and mutating
        // the object it pointed at was visible outside. A scope holding only
        // its own bindings does not, so the root name is resolved through the
        // chain the way every other read is.
        if (contextLookupRoot(context, obj_name)) |o| {
            defer c.Py_DecRef(o);
            objectSetName(o, attr_name, value.?);
        }
    } else if (std.mem.findScalar(u8, node.set_name, ',') != null) {
        unpackSetTargets(node.set_name, value.?, context);
    } else {
        mappingSetName(context, node.set_name, value.?);
    }
}

/// `{% set a, b = x, y %}` — one assignment binding several names.
///
/// The value is a sequence and each name takes the element at its position.
/// Without this the whole left-hand side was one name — a variable literally
/// called `a, b` — so both names stayed undefined and every later test on them
/// took the wrong arm. A template that initialises two flags on one line, then
/// gates its tool-call ids on one of them, emitted no ids at all.
///
/// A name with no element, or a value that is not a sequence, is left UNBOUND
/// rather than bound to something invented: the reference raises there, and an
/// undefined is the nearest thing to that which still renders.
fn unpackSetTargets(names: []const u8, value: *c.PyObject, context: *c.PyObject) void {
    var index: c.Py_ssize_t = 0;
    var it = std.mem.splitScalar(u8, names, ',');
    while (it.next()) |raw| {
        const name = std.mem.trim(u8, raw, " \t");
        if (name.len == 0) continue;
        const element = c.PySequence_GetItem(value, index);
        index += 1;
        if (element) |el| {
            defer c.Py_DecRef(el);
            mappingSetName(context, name, el);
        } else {
            c.PyErr_Clear();
        }
    }
}

/// The value a `| default(...)` in this chain supplies for an undefined base,
/// or null when the chain has no default to offer.
///
/// The fallback may be a NAME (`missing | default(other)`) as easily as a
/// literal, and the parser has already stripped the quotes from a single
/// argument, so the two are indistinguishable here: resolve against the
/// context first and treat it as literal text only when nothing matches.
/// Does this filter chain REFUSE an undefined input?
///
/// `{{ x | tojson }}` and `{% set y = x | tojson %}` are the same question and
/// have to give the same answer. The printing path already raised; the set path
/// only ever looked for a `default` and, finding none, quietly unbound the
/// target — so `{% set c = m['content'] if ... %}{% set c = c | tojson %}` over
/// a message with no content key assigned nothing and rendered on, where the
/// reference refuses the whole template.
///
/// Returns true when it has raised and aborted.
fn filtersRefuseUndefined(filters: []const FilterSpec) bool {
    for (filters) |*filter| {
        if (filter.native_id == FILTER_DEFAULT) return false;
        if (filter.native_id == FILTER_TOJSON) {
            py.setError(
                "TypeError: Object of type Undefined is not JSON serializable",
                .{},
            );
            abortRender();
            return true;
        }
    }
    return false;
}

fn defaultForUndefined(filters: []const FilterSpec, context: *c.PyObject) ?*c.PyObject {
    for (filters) |*filter| {
        if (filter.native_id != FILTER_DEFAULT) continue;
        const a = filter.arg orelse continue;
        // Same rule as the render path: a quoted argument is a literal, a
        // bare one is a name, and the spec remembers which.
        if (filter.arg_quoted) return py.newString(a);
        return resolveArgValue(a, context) orelse undefinedMarker();
    }
    return null;
}

/// Remove whatever `{% set %}` was about to write over.
///
/// Assigning an undefined value makes the target undefined, which for this
/// engine means simply absent — a later read then finds nothing and behaves as
/// Jinja's Undefined does: not equal to none, not defined, empty when printed.
/// The alternative, leaving the previous value in place, is the one thing it
/// cannot mean.
fn unbindSetTarget(node: *const CompiledNode, context: *c.PyObject) void {
    if (std.mem.find(u8, node.set_name, ".")) |dot_pos| {
        const obj_name = node.set_name[0..dot_pos];
        const attr_name = node.set_name[dot_pos + 1 ..];
        if (contextLookupRoot(context, obj_name)) |target| {
            defer c.Py_DecRef(target);
            const key = cachedName(attr_name) orelse return;
            // A namespace is dict-backed, which is what makes the accumulator
            // pattern cheap; anything else goes through the attribute protocol.
            if (c.PyDict_Check(target) != 0) {
                if (dictHas(target, key)) {
                    if (c.PyDict_DelItem(target, key) != 0) c.PyErr_Clear();
                }
                return;
            }
            // Unbinding is a write as much as binding is.
            if (py.isFrozenDict(target)) return refuseFrozenDictWrite(attr_name);
            if (c.PyObject_DelAttr(target, key) != 0) c.PyErr_Clear();
        }
        return;
    }
    const key = cachedName(node.set_name) orelse return;
    if (c.PyDict_Check(context) != 0) {
        // SHADOW, do not delete. Deleting removes the name from THIS scope and
        // uncovers whatever an enclosing one calls it: inside a loop over
        // messages, `{% set c = m['content'] ... %}` over a message with no
        // content key left the PREVIOUS message's content visible, and the
        // template went on to render it again instead of refusing the input.
        //
        // The marker is the same object a macro parameter gets, and the three
        // name-lookup funnels read it as "undefined here, stop looking".
        if (undefinedMarker()) |marker| {
            defer c.Py_DecRef(marker);
            if (c.PyDict_SetItem(context, key, marker) == 0) return;
            c.PyErr_Clear();
        }
        if (dictHas(context, key)) {
            if (c.PyDict_DelItem(context, key) != 0) c.PyErr_Clear();
        }
        return;
    }
    if (py.isFrozenDict(context)) return refuseFrozenDictWrite(node.set_name);
    if (c.PyObject_DelItem(context, key) != 0) c.PyErr_Clear();
}

/// The scope an include renders in: handles "without context" and
/// "with key=expr" bindings.
///
/// Returns null when the include just uses the parent context, in which case
/// there is nothing to open and nothing to close.
fn prepareIncludeScope(node: *const CompiledNode, context: *c.PyObject) ?Scope {
    const is_without = std.mem.eql(u8, node.set_name, "without");
    const has_bindings = node.macro_params.len > 0;

    if (!is_without and !has_bindings) return null;

    // Binding EXPRESSIONS evaluate before the scope opens. They belong to the
    // enclosing scope, and `without context` opens a BARRIER — an expression
    // evaluated after the barrier cannot see any name the caller's context
    // reaches by fallback. That was latent while render() passed the caller's
    // dict itself (a direct dict hit needs no fallback) and became real the
    // moment root isolation put the caller's names one scope level up:
    // `{% include "x" without context with n=name %}` bound nothing.
    // bounded: sixteen `with name=expr` bindings on one `{% include %}`, which
    // is the whole vocabulary of that tag and far past anything a template
    // writes. The count comes from the template SOURCE, not from a request, so
    // the seventeenth is a template nobody meant; it is dropped rather than
    // refused because dropping an extra BINDING renders the include with one
    // name unbound, which the undefined mode already has an answer for, while
    // failing the whole render would take a page down over a tag.
    const MAX_BINDINGS = 16;
    var bound_vals: [MAX_BINDINGS]?*c.PyObject = @splat(null);
    const n_bindings = @min(node.macro_params.len, MAX_BINDINGS);
    for (node.macro_params[0..n_bindings], 0..) |*param, bi| {
        if (param.default_val) |val_str| {
            const parsed = parseExpressionFull(val_str) catch {
                c.PyErr_Clear();
                continue;
            };
            var val = evalExpr(parsed.expr, context);
            parsed.expr.deinit();
            allocator.destroy(parsed.expr);
            if (val) |v| {
                var current_val = v;
                for (parsed.filters) |*f| {
                    if (applyFilter(f, current_val, context)) |filtered| {
                        c.Py_DecRef(current_val);
                        current_val = filtered;
                    }
                }
                val = current_val;
            }
            for (parsed.filters) |*f| {
                allocator.free(f.name);
                if (f.arg) |a| allocator.free(a);
            }
            if (parsed.filters.len > 0) allocator.free(parsed.filters);
            bound_vals[bi] = val;
        }
    }

    // `without context` inherits nothing, so it opens a barrier scope; with
    // bindings it chains to the parent instead of copying it. The scope is
    // RETURNED, because it has to stay open while the included body renders
    // and the caller is what knows when that finishes.
    const scope: Scope = if (is_without)
        .{ .dict = scopeEnterIsolated() orelse {
            for (bound_vals[0..n_bindings]) |bv| {
                if (bv) |v| c.Py_DecRef(v);
            }
            return null;
        }, .chained = true }
    else
        (Scope.open(context) orelse {
            for (bound_vals[0..n_bindings]) |bv| {
                if (bv) |v| c.Py_DecRef(v);
            }
            return null;
        });
    const ctx = scope.dict;

    // Store the pre-evaluated bindings into the fresh scope.
    for (node.macro_params[0..n_bindings], 0..) |*param, bi| {
        if (bound_vals[bi]) |v| {
            defer c.Py_DecRef(v);
            mappingSetName(ctx, param.name, v);
        }
    }
    return scope;
}

fn renderWithBlock(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    // Scoped context: the block's own bindings, parent by fallback.
    const scope = Scope.open(context) orelse return;
    defer scope.close();
    const scoped_ctx = scope.dict;

    // Set variable bindings
    for (node.macro_params) |*param| {
        if (param.default_val) |val_str| {
            // Parse value expression and evaluate
            const parsed = parseExpressionFull(val_str) catch {
                c.PyErr_Clear();
                continue;
            };
            var val = evalExpr(parsed.expr, context);
            // Free parsed expr
            parsed.expr.deinit();
            allocator.destroy(parsed.expr);

            // Apply extracted filters (e.g. x|upper → "upper" extracted by parseExpressionFull)
            if (val) |v| {
                var current_val = v;
                for (parsed.filters) |*f| {
                    if (applyFilter(f, current_val, context)) |filtered| {
                        c.Py_DecRef(current_val);
                        current_val = filtered;
                    }
                }
                val = current_val;
            }
            for (parsed.filters) |*f| {
                allocator.free(f.name);
                if (f.arg) |a| allocator.free(a);
            }
            if (parsed.filters.len > 0) allocator.free(parsed.filters);

            if (val) |v| {
                defer c.Py_DecRef(v);
                mappingSetName(scoped_ctx, param.name, v);
            }
        }
    }

    _ = renderNodes(node.children, scoped_ctx, out, depth + 1, null);
}

/// Render {% debug %} — dump context variables as formatted text.
/// Outputs context dict repr to the output buffer.
fn renderDebug(context: *c.PyObject, out: *OutputBuffer) void {
    // Call repr(context) to get a formatted dump
    const repr_obj = c.PyObject_Repr(context) orelse return;
    defer c.Py_DecRef(repr_obj);
    var size: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(repr_obj, &size);
    if (ptr) |p| {
        const str = p[0..@intCast(size)];
        out.write(str);
    }
}

/// Render {% trans %}...{% endtrans %} — i18n translation block.
/// Renders body to get the translation key string, then looks up translation
/// via the registered i18n callback. Variable bindings in macro_params are
/// evaluated and substituted into the translated string.
fn renderTrans(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    // Render body nodes to get the raw translation key
    var key_buf = OutputBuffer.init();
    // F13(b): OutputBuffer.init() allocates a ≥4KB backing buffer; without this
    // deinit every {% trans %} render leaked it. key_str is a view into key_buf,
    // used until this function returns, so deinit at scope end is safe.
    defer key_buf.deinit();
    _ = renderNodes(node.children, context, &key_buf, depth + 1, null);
    const key_str = key_buf.result();

    // Look up translation via Python callback (render_state.i18n threadlocal)
    const translated = blk: {
        if (render_state.i18n) |cb| {
            const py_key = py.newString(key_str) orelse break :blk key_str;
            defer c.Py_DecRef(py_key);
            const py_args = c.PyTuple_Pack(1, py_key) orelse break :blk key_str;
            defer c.Py_DecRef(py_args);
            const result = c.PyObject_CallObject(cb, py_args) orelse break :blk key_str;
            defer c.Py_DecRef(result);
            var size: c.Py_ssize_t = 0;
            const ptr = c.PyUnicode_AsUTF8AndSize(result, &size);
            if (ptr) |p| {
                const translated_str = allocator.dupe(u8, p[0..@intCast(size)]) catch break :blk key_str;
                break :blk translated_str;
            }
        }
        break :blk key_str;
    };
    const owns_translated = translated.ptr != key_str.ptr;

    // Apply variable bindings via simple string replacement: %(name)s → value
    if (node.macro_params.len > 0) {
        var result_str = translated;
        for (node.macro_params) |*param| {
            if (param.default_val) |val_str| {
                const parsed = parseExpressionFull(val_str) catch {
                    c.PyErr_Clear();
                    continue;
                };
                var val = evalExpr(parsed.expr, context);
                parsed.expr.deinit();
                allocator.destroy(parsed.expr);
                if (val) |v| {
                    var current_val = v;
                    for (parsed.filters) |*f| {
                        if (applyFilter(f, current_val, context)) |filtered| {
                            c.Py_DecRef(current_val);
                            current_val = filtered;
                        }
                    }
                    val = current_val;
                }
                for (parsed.filters) |*f| {
                    allocator.free(f.name);
                    if (f.arg) |a| allocator.free(a);
                }
                if (parsed.filters.len > 0) allocator.free(parsed.filters);

                if (val) |v| {
                    // Get string repr of the value
                    const str_obj = c.PyObject_Str(v) orelse {
                        c.Py_DecRef(v);
                        continue;
                    };
                    c.Py_DecRef(v);
                    var val_size: c.Py_ssize_t = 0;
                    const val_ptr = c.PyUnicode_AsUTF8AndSize(str_obj, &val_size);
                    if (val_ptr) |vp| {
                        const val_str_slice = vp[0..@intCast(val_size)];
                        // Build placeholder: %(name)s
                        // checked: the next line SKIPS a parameter whose placeholder does not
                        // fit rather than substituting on a shortened one, which would match
                        // the wrong text.
                        var placeholder_buf: [256]u8 = undefined;
                        // checked: bufPrint refuses rather than writing a prefix, and the catch
                        // on this line skips the parameter.
                        const placeholder = std.mem.print(&placeholder_buf, "%({s})s", .{param.name}) catch continue;
                        // Replace in result_str
                        const replaced = strReplace(result_str, placeholder, val_str_slice);
                        if (replaced.ptr != result_str.ptr) {
                            if (result_str.ptr != translated.ptr and result_str.ptr != key_str.ptr) {
                                allocator.free(result_str);
                            }
                            result_str = replaced;
                        }
                    }
                    c.Py_DecRef(str_obj);
                }
            }
        }
        out.write(result_str);
        if (result_str.ptr != translated.ptr and result_str.ptr != key_str.ptr) {
            allocator.free(result_str);
        }
    } else {
        out.write(translated);
    }

    if (owns_translated) allocator.free(translated);
}

/// Simple string replace helper for trans variable substitution.
fn strReplace(haystack: []const u8, needle: []const u8, replacement: []const u8) []const u8 {
    const pos = std.mem.find(u8, haystack, needle) orelse return haystack;
    const result_len = haystack.len - needle.len + replacement.len;
    const result = allocator.alloc(u8, result_len) catch return haystack;
    @memcpy(result[0..pos], haystack[0..pos]);
    @memcpy(result[pos..][0..replacement.len], replacement);
    @memcpy(result[pos + replacement.len ..], haystack[pos + needle.len ..]);
    return result;
}

// ── Filter application ───────────────────────────────────────────────────────

/// Render a macro call: look up macro in template registry, bind args, render body
/// Resolve a macro argument value from its string representation.
/// Handles: 'string literal', "string literal", variable reference, integer
/// Is this text a single variable name, rather than an expression?
///
/// The distinction decides whether an argument can be answered by a context
/// lookup or has to go through the expression evaluator, and getting it wrong
/// in the permissive direction is silent: a lookup of a name nobody defined
/// yields undefined, not an error.
fn isBareIdentifier(s: []const u8) bool {
    if (s.len == 0) return false;
    if (!std.ascii.isAlphabetic(s[0]) and s[0] != '_') return false;
    for (s) |ch| {
        if (!std.ascii.isAlphanumeric(ch) and ch != '_') return false;
    }
    return true;
}

fn resolveArgValue(arg_str: []const u8, context: *c.PyObject) ?*c.PyObject {
    if (arg_str.len == 0) return py.newString("");

    // String literal (single or double quoted)
    if (arg_str.len >= 2 and (arg_str[0] == '\'' or arg_str[0] == '"')) {
        return py.newString(arg_str[1 .. arg_str.len - 1]);
    }

    // Numeric literal. A float is not a rarer kind of integer here: it takes
    // this branch on its first digit, so parsing it as an integer and falling
    // back to the raw TEXT handed `"%.4f" | format(1.5)` the string "1.5",
    // and `%` formatting refuses a string for a numeric specifier — the
    // template does not render slightly wrong, it raises.
    // A leading digit is not enough to make this a number: `round(1 + 1)` and
    // `format(2 * n)` start with one too, and taking this branch on the first
    // character alone consumed them here — parsing failed, the raw TEXT was
    // returned, and the filter received the string "1 + 1" as its precision.
    // Only a token that is numeric THROUGHOUT is a literal; anything else is
    // an expression and is parsed as one below.
    if (arg_str[0] >= '0' and arg_str[0] <= '9') {
        if (std.mem.findAny(u8, arg_str, ".eE") == null) {
            // bounded: a filter argument that looks numeric but does not parse as an i64 - too
            // many digits, say - falls through to being treated as an expression below, which
            // is the right answer for text this function cannot read as a number.
            if (std.fmt.parseInt(i64, arg_str, 10) catch null) |val| {
                // checked: the value was just parsed as an i64 on the line above, which is what newInt
                // takes.
                return py.newInt(@intCast(val));
            }
            // bounded: the same: an argument that does not parse as a float falls through to the
            // expression path rather than becoming a wrong number.
        } else if (std.fmt.parseFloat(f64, arg_str) catch null) |val| {
            return c.PyFloat_FromDouble(val);
        }
    }

    // Boolean/None
    if (std.mem.eql(u8, arg_str, "True") or std.mem.eql(u8, arg_str, "true")) return py.pyTrue();
    if (std.mem.eql(u8, arg_str, "False") or std.mem.eql(u8, arg_str, "false")) return py.pyFalse();
    if (std.mem.eql(u8, arg_str, "None") or std.mem.eql(u8, arg_str, "none")) return py.pyNone();

    // Variable reference.
    //
    // A PLAIN name is by far the common case (`{{ m(user) }}`), and building a
    // VarPath for it allocated twice — the parts array and a duplicate of the
    // name — only to free both immediately. Anything with a dot, a subscript
    // or a call still needs the full parse.
    //
    // The test is "is this a NAME", not "does it lack a dot, a subscript or a
    // call". Those three are not the only things that make an argument an
    // expression: `format(n * 3)` and `format(n - 1)` contain none of them,
    // took this path, and were looked up as variables literally called
    // "n * 3" — which no context defines, so an arithmetic argument silently
    // became undefined.
    if (isBareIdentifier(arg_str)) {
        // `contextLookupRoot` rather than a `*String` lookup: the key comes
        // from the per-thread cache instead of being built for the call, which
        // on this platform was reaching the allocator's thread-local heap and
        // showed up as the largest engine contributor to `tlv_get_addr` in an
        // 8-thread profile. It also consults the enclosing scopes and the
        // globals, which a lookup against the context dictionary alone misses.
        // NULL, not the undefined value. Callers distinguish the two: the
        // `default` filter resolves its fallback through here and falls back
        // to `newString(arg)` for a bare word meant as a string, so returning
        // an undefined instead pre-empted that and made `x | default(d)`
        // render nothing at all.
        return contextLookupRoot(context, arg_str);
    }

    // Anything with a dot, a subscript or a call is a real EXPRESSION, and is
    // evaluated as one. A variable path cannot represent all of them: its
    // subscripts are text, so `tool_call.arguments[param]` looked up the
    // literal key "param" instead of the loop variable's value, and a template
    // building a tool-call argument list emitted `location=` with nothing
    // after it. The expression evaluator is the engine's own answer to what an
    // expression means; parsing a second, weaker grammar beside it could only
    // ever agree by coincidence.
    const parsed = parseExpressionFull(arg_str) catch {
        c.PyErr_Clear();
        return py.newString(arg_str);
    };
    defer {
        parsed.expr.deinit();
        allocator.destroy(parsed.expr);
        freeFilters(parsed.filters);
    }
    // NULL when it does not resolve, like the bare-name path above, because
    // callers distinguish. `default` strips the quotes from its argument at
    // parse time, so a literal `(c) 2026` arrives here indistinguishable from
    // an expression and takes this path; returning an undefined value instead
    // of null pre-empted the caller's "treat it as a literal string" fallback
    // and rendered nothing where the template asked for a copyright line.
    var val = evalExpr(parsed.expr, context) orelse return null;
    for (parsed.filters) |*filter| {
        if (applyFilter(filter, val, context)) |filtered| {
            c.Py_DecRef(val);
            val = filtered;
        }
    }
    return val;
}

fn renderMacroCall(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    const tmpl = render_state.template orelse return;
    const macro_idx = tmpl.macros.get(node.block_name) orelse return;
    if (macro_idx >= tmpl.nodes.len) return;
    const macro_node = &tmpl.nodes[macro_idx];

    // A scope holding only the bound parameters; the caller's context is
    // reached by fallback rather than copied.
    const scope = Scope.open(context) orelse return;
    defer scope.close();
    const macro_ctx = scope.dict;

    const call: MacroCallArgs = .{ .args = node.macro_args };
    if (!bindMacroArguments(MacroCallArgs, call, null, macro_node, context, macro_ctx)) return;
    _ = renderNodes(macro_node.children, macro_ctx, out, depth + 1, null);
}

/// Render {% call macro_name(args) %}body{% endcall %}
fn renderCallBlock(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    const tmpl = render_state.template orelse return;
    const macro_idx = tmpl.macros.get(node.block_name) orelse return;
    if (macro_idx >= tmpl.nodes.len) return;
    const macro_node = &tmpl.nodes[macro_idx];

    // Render the caller's body first and store as "caller" variable
    var caller_out = OutputBuffer.init();
    defer caller_out.deinit();
    _ = renderNodes(node.children, context, &caller_out, depth + 1, null);

    // Same scope treatment as a plain macro call.
    const scope = Scope.open(context) orelse return;
    defer scope.close();
    const call_ctx = scope.dict;

    // `caller` is CALLABLE, because `{{ caller() }}` is how Jinja invokes it
    // and that is what every template writes. Binding the rendered text
    // directly made the call a call on a `str`, which fails and renders
    // nothing — so a `{% call %}` block's entire body silently vanished, and
    // with it every tool description in the templates that use one to build
    // them.
    //
    // The body is already rendered, so the callable simply hands it back —
    // as markup under autoescape, because the body's own variables were
    // escaped as it rendered, and the reference's `caller()` returns markup
    // there. Handed back as plain text it was escaped again wherever the
    // macro wrote it.
    const caller_str = renderedText(caller_out.result(), caller_out.state.autoescape) orelse return;
    defer c.Py_DecRef(caller_str);
    const caller_fn = c.PyCFunction_New(&caller_method_def, caller_str) orelse return;
    defer c.Py_DecRef(caller_fn);

    // Bound exactly as a plain macro call binds, with the body passed as the
    // keyword `caller`: a macro whose body never reads `caller` refuses the
    // block, as the reference does, rather than rendering with the block
    // thrown away. Every value is resolved by `resolveArgValue`, which hands
    // back a reference the binding owns — resolving a positional argument as
    // a variable path once released a BORROWED context reference per render.
    const call: MacroCallArgs = .{ .args = node.macro_args };
    if (!bindMacroArguments(MacroCallArgs, call, caller_fn, macro_node, context, call_ctx)) return;

    _ = renderNodes(macro_node.children, call_ctx, out, depth + 1, null);
}

/// Apply one filter of an expression tree to its input, which the caller has
/// already evaluated and still owns.
///
/// The one dispatcher for a filter written in an expression — `(x|f) ~ y`, a
/// filter with more than one argument, a filter block's step: the native
/// table first, then the Python filters registered with the engine, called
/// with the value and the call's evaluated arguments and keyword arguments,
/// and otherwise the reference's refusal, "No filter named". Before, a name
/// the native table did not know was handed back its input unchanged with one
/// argument and dispatched as a METHOD of the value with several — so
/// `(x|shout) ~ y` did nothing, `x|shout(n)` never passed `n`, and
/// `s|truncate(9, true)`, a native filter, looked for `str.truncate`, found
/// nothing, and rendered empty.
fn applyTreeFilter(expr: *const Expr, input_val: *c.PyObject, context: *c.PyObject) ?*c.PyObject {
    const filter_id = getNativeFilterId(expr.str_val);
    if (filter_id < 0) return callPythonFilter(expr, input_val, context);
    if (takesValueArgs(filter_id)) return applyValueFilterInTree(filter_id, expr, input_val, context);

    // Markup in, markup out, for the filters that keep it — and `replace`
    // (under autoescape) and `format` on markup escape the arguments
    // `Markup`'s own methods escape.
    const input_markup = isSafeText(input_val);
    if (input_markup and ((filter_id == FILTER_REPLACE and render_state.autoescape) or filter_id == FILTER_FORMAT)) {
        const via_markup = callMarkupMethod(expr, input_val, filter_id == FILTER_FORMAT, context) orelse return null;
        return asMarkupIf(via_markup, true);
    }

    if (expr.call_args) |args| {
        // `format` takes its arguments as EXPRESSIONS, not as text. The
        // text route cannot carry everything: `d.args[k]` came back as a
        // path whose subscript is the literal key "k", so a tool-call
        // argument list rendered `location=` with nothing after it.
        if (filter_id == FILTER_FORMAT) return applyFormatFilter(input_val, args, context);
        var arg_text: FilterArgText = .{};
        defer arg_text.deinit();
        if (!arg_text.appendAll(args, context)) return null;
        const multi_out = applyNativeFilter(filter_id, input_val, arg_text.buf.items, false, arg_text.context(context)) orelse return null;
        return asMarkupIf(multi_out, markupAfter(filter_id, input_markup, multi_out));
    }

    // `default` with a NON-LITERAL argument: a DEFINED value wins even when
    // it is falsy; only an undefined one is replaced, and that case is
    // handled where the input evaluates to null. The string-only path below
    // would both drop the value and, for a boolean, produce the truthy
    // string 'False'.
    if (filter_id == FILTER_DEFAULT) {
        if (expr.right) |arg_expr| {
            if (arg_expr.type != .literal_str and arg_expr.type != .literal_int) {
                return py.incref(input_val);
            }
        }
    }

    // `format` with ONE argument still takes it as an expression. The text
    // extraction below only carries a literal, so a subscript or a path
    // arrived as nothing at all — `'%s' | format(args[k])` formatted an empty
    // tuple.
    if (filter_id == FILTER_FORMAT) {
        if (expr.right) |arg_expr| {
            const one = [_]*Expr{arg_expr};
            return applyFormatFilter(input_val, &one, context);
        }
    }

    // Single-arg filter. The argument is an EXPRESSION — a filter is parsed
    // with the full grammar, so `join(sep * 2)`, `round(1 + 1)` and
    // `indent(width + 2)` are all ordinary arguments.
    //
    // Only a literal used to survive: anything else left `arg_str` null, and
    // the filter then ran as though it had been given no argument at all.
    // `join` dropped its separator, `round` its precision — silently, because
    // a filter with a missing optional argument is a legal call. `format` is
    // where it stopped being silent, since `%d` against a missing argument
    // raises.
    //
    // Non-literals are evaluated and their VALUE rendered as the argument
    // text, which is the form every native filter parses.
    // bounded: the decimal form of an i64 is at most twenty digits and a sign, and
    // bufPrint refuses rather than writing a partial number.
    var nbuf: [24]u8 = undefined;
    var arg_str: ?[]const u8 = null;
    // Held until after the filter runs: `arg_str` can point into this
    // string's buffer.
    var arg_text: ?*c.PyObject = null;
    defer if (arg_text) |t| c.Py_DecRef(t);
    // A keyword argument reaches the filter as `name=<value>`, the value
    // built the way every other argument text is.
    var kwarg_text: FilterArgText = .{};
    defer kwarg_text.deinit();
    if (expr.right) |arg_expr| {
        if (arg_expr.type == .filter_kwarg) {
            if (!kwarg_text.append(arg_expr, context)) return null;
            arg_str = kwarg_text.buf.items;
        } else if (arg_expr.type == .literal_str) {
            arg_str = arg_expr.str_val;
        } else if (arg_expr.type == .literal_int) {
            // bounded: the decimal form of an i64 is at most twenty digits and a sign,
            // and bufPrint refuses rather than writing a partial number. A number that
            // will not fit leaves the filter argument absent, which the filter answers
            // for itself.
            arg_str = std.mem.print(&nbuf, "{d}", .{arg_expr.int_val}) catch null;
        } else if (evalExpr(arg_expr, context)) |val| {
            defer c.Py_DecRef(val);
            if (c.PyObject_Str(val)) |text| {
                arg_text = text;
                if (c.PyUnicode_AsUTF8(text)) |cstr| arg_str = std.mem.span(cstr);
            } else {
                // An object with no string form is not the template's error
                // to raise here; the filter sees no argument, which is what
                // it saw before this branch existed.
                c.PyErr_Clear();
            }
        }
    }
    // Quoted: whatever arrived is a VALUE, literal or computed, and must not
    // be resolved again as if it named a variable.
    const single_out = applyNativeFilter(filter_id, input_val, arg_str, true, kwarg_text.context(context)) orelse return null;
    return asMarkupIf(single_out, markupAfter(filter_id, input_markup, single_out));
}

/// The registered Python filter of this name in the snapshot this render
/// started with, or null. The callable is borrowed from the snapshot, which
/// holds a strong reference to it for as long as the registry lives — longer
/// than any render that can reach the snapshot.
fn lookupPyFilter(name: []const u8) ?*c.PyObject {
    const snapshot = render_state.filters orelse return null;
    return snapshot.map.get(name);
}

/// A filter the engine does not implement natively: the registered Python
/// filter of that name, called as `f(value, *args, **kwargs)` with every
/// argument evaluated as an expression. An argument that does not resolve is
/// passed as the undefined, as the reference passes `Undefined`. A name that is
/// no filter is refused, as the reference refuses it.
fn callPythonFilter(step: *const Expr, value: *c.PyObject, context: *c.PyObject) ?*c.PyObject {
    const func = lookupPyFilter(step.str_val) orelse return refuseFilterName(step.str_val);
    const one: [1]*Expr = if (step.right) |r| .{r} else undefined;
    const args: []const *Expr = if (step.call_args) |list| list else if (step.right != null) one[0..1] else &.{};
    var positional: usize = 0;
    for (args) |arg_expr| {
        if (arg_expr.type != .filter_kwarg) positional += 1;
    }
    // bounded: `positional` counts arguments the template parser produced for
    // this one filter call, so it is bounded by the template source.
    const py_args = c.PyTuple_New(@intCast(positional + 1)) orelse return filterRefused();
    defer c.Py_DecRef(py_args);
    _ = c.PyTuple_SetItem(py_args, 0, py.incref(value)); // steals
    var kwargs: ?*c.PyObject = null;
    defer if (kwargs) |kw| c.Py_DecRef(kw);
    var slot: usize = 1;
    for (args) |arg_expr| {
        const is_keyword = arg_expr.type == .filter_kwarg;
        const value_expr = if (is_keyword) (arg_expr.left orelse return filterRefused()) else arg_expr;
        const arg = evalExpr(value_expr, context) orelse blk: {
            if (render_state.aborted) return null;
            break :blk undefinedMarker() orelse return filterRefused();
        };
        if (is_keyword) {
            defer c.Py_DecRef(arg);
            if (kwargs == null) kwargs = c.PyDict_New() orelse return filterRefused();
            dictSetName(kwargs.?, arg_expr.str_val, arg);
        } else {
            // bounded: `slot` runs below positional + 1, the size the tuple was made with.
            _ = c.PyTuple_SetItem(py_args, @intCast(slot), arg); // steals
            slot += 1;
        }
    }
    return c.PyObject_Call(func, py_args, kwargs) orelse filterRefused();
}

// ── Filters whose arguments are values ───────────────────────────────────────

/// The native filters whose arguments reach them as VALUES, bound to the
/// reference's signature, rather than as argument text.
///
/// Text carried one argument well and the rest badly: `truncate`, `indent`,
/// `center` and `wordwrap` parsed their text as a single integer and ignored
/// everything after it, so `truncate(9, true)`, `indent(2, first=true)` and
/// `wordwrap(5, wrapstring='<br>')` ran as though only the width were given;
/// `batch` did nothing at all; `map` read a filter's name as an attribute. A
/// value keeps its type — a string width is not a count, a boolean is not the
/// digit 1 — and the reference's keyword names bind by name.
fn takesValueArgs(filter_id: i32) bool {
    return switch (filter_id) {
        FILTER_TRUNCATE, FILTER_INDENT, FILTER_CENTER, FILTER_WORDWRAP, FILTER_BATCH, FILTER_MAP, FILTER_XMLATTR, FILTER_URLIZE, FILTER_FILESIZEFORMAT => true,
        else => false,
    };
}

/// The widest call a value-argument filter is handed. The widest signature
/// among them takes five; `map` passes what follows the filter's name on to
/// that filter, and eight covers every filter the engine has.
const FILTER_CALL_MAX_ARGS: usize = 8;

/// One filter call's arguments as values: positional in order, keyword by
/// name. Owns a reference to each value.
const FilterCall = struct {
    // bounded: FILTER_CALL_MAX_ARGS; addPositional refuses one more with a TypeError.
    positional: [FILTER_CALL_MAX_ARGS]*c.PyObject = undefined,
    positional_len: usize = 0,
    /// The first positional argument this call hands its filter. `map` names
    /// the filter it applies with its first argument and passes the rest on,
    /// which is this call with `first` moved past the name.
    first: usize = 0,
    // bounded: FILTER_CALL_MAX_ARGS; addKeyword refuses one more with a TypeError.
    kw_names: [FILTER_CALL_MAX_ARGS][]const u8 = undefined,
    // bounded: one value per name above, the same count.
    kw_values: [FILTER_CALL_MAX_ARGS]*c.PyObject = undefined,
    kw_len: usize = 0,

    fn deinit(self: *FilterCall) void {
        for (self.positional[0..self.positional_len]) |v| c.Py_DecRef(v);
        for (self.kw_values[0..self.kw_len]) |v| c.Py_DecRef(v);
        self.positional_len = 0;
        self.kw_len = 0;
    }

    /// Takes `value`.
    fn addPositional(self: *FilterCall, filter: []const u8, value: *c.PyObject) bool {
        if (self.positional_len == FILTER_CALL_MAX_ARGS) {
            c.Py_DecRef(value);
            py.setError("TypeError: {s}() takes at most {d} arguments", .{ quotablePrefix(filter, REFUSED_NAME_MAX), FILTER_CALL_MAX_ARGS });
            return refusedArg();
        }
        self.positional[self.positional_len] = value;
        self.positional_len += 1;
        return true;
    }

    /// Takes `value`. `name` borrows from the compiled template, which
    /// outlives the call.
    fn addKeyword(self: *FilterCall, filter: []const u8, name: []const u8, value: *c.PyObject) bool {
        if (self.kw_len == FILTER_CALL_MAX_ARGS) {
            c.Py_DecRef(value);
            py.setError("TypeError: {s}() takes at most {d} keyword arguments", .{ quotablePrefix(filter, REFUSED_NAME_MAX), FILTER_CALL_MAX_ARGS });
            return refusedArg();
        }
        self.kw_names[self.kw_len] = name;
        self.kw_values[self.kw_len] = value;
        self.kw_len += 1;
        return true;
    }

    /// The arguments of a filter in an expression, every one evaluated. An
    /// argument that does not resolve is the undefined, as the reference
    /// passes `Undefined`.
    fn fromTree(self: *FilterCall, step: *const Expr, context: *c.PyObject) bool {
        const one: [1]*Expr = if (step.right) |r| .{r} else undefined;
        const args: []const *Expr = if (step.call_args) |list| list else if (step.right != null) one[0..1] else &.{};
        for (args) |arg_expr| {
            const is_keyword = arg_expr.type == .filter_kwarg;
            const value_expr = if (is_keyword) (arg_expr.left orelse return refusedArg()) else arg_expr;
            const value = evalExpr(value_expr, context) orelse blk: {
                if (render_state.aborted) return false;
                break :blk undefinedMarker() orelse return refusedArg();
            };
            const added = if (is_keyword)
                self.addKeyword(step.str_val, arg_expr.str_val, value)
            else
                self.addPositional(step.str_val, value);
            if (!added) return false;
        }
        return true;
    }

    /// The one argument of a trailing `{{ }}` filter: a quoted literal is the
    /// string, anything else — a number, a name, a path — its value.
    fn fromSpec(self: *FilterCall, filter: *const FilterSpec, context: *c.PyObject) bool {
        const raw = filter.arg orelse return true;
        const value = (if (filter.arg_quoted) py.newString(raw) else resolveArgValue(raw, context)) orelse blk: {
            if (render_state.aborted) return false;
            c.PyErr_Clear();
            break :blk undefinedMarker() orelse return refusedArg();
        };
        return self.addPositional(filter.name, value);
    }

    fn keyword(self: *const FilterCall, name: []const u8) ?*c.PyObject {
        for (self.kw_names[0..self.kw_len], 0..) |candidate, i| {
            if (std.mem.eql(u8, candidate, name)) return self.kw_values[i];
        }
        return null;
    }

    /// Bind to `params` the way Python binds a call: positional arguments
    /// first, then keywords by name. Too many positional arguments, an
    /// unknown keyword, or a parameter given twice is the TypeError Python
    /// raises. The values are borrowed from this call.
    fn bind(self: *const FilterCall, comptime filter: []const u8, comptime params: []const []const u8) ?[params.len]?*c.PyObject {
        var bound: [params.len]?*c.PyObject = @splat(null);
        const given = self.positional_len - self.first;
        if (given > params.len) {
            py.setError("TypeError: " ++ filter ++ "() takes at most {d} arguments ({d} given)", .{ params.len, given });
            _ = refusedArg();
            return null;
        }
        for (0..given) |i| bound[i] = self.positional[self.first + i];
        for (self.kw_names[0..self.kw_len], 0..) |name, k| {
            const slot = for (params, 0..) |param, idx| {
                if (std.mem.eql(u8, param, name)) break idx;
            } else {
                py.setError("TypeError: " ++ filter ++ "() got an unexpected keyword argument '{s}'", .{quotablePrefix(name, REFUSED_NAME_MAX)});
                _ = refusedArg();
                return null;
            };
            if (bound[slot] != null) {
                py.setError("TypeError: " ++ filter ++ "() got multiple values for argument '{s}'", .{quotablePrefix(name, REFUSED_NAME_MAX)});
                _ = refusedArg();
                return null;
            }
            bound[slot] = self.kw_values[k];
        }
        return bound;
    }

    /// This call's arguments as the text the other native filters parse.
    fn appendText(self: *const FilterCall, text: *FilterArgText, outer: *c.PyObject) bool {
        var written: usize = 0;
        for (self.positional[self.first..self.positional_len]) |value| {
            // bounded: text.buf is a growable list; the allocator's failure is refused.
            if (written > 0) text.buf.appendSlice(allocator, ", ") catch return refusedArg();
            if (!text.appendValue(value, outer)) return false;
            written += 1;
        }
        for (self.kw_names[0..self.kw_len], 0..) |name, k| {
            // bounded: text.buf is a growable list; the allocator's failure is refused.
            if (written > 0) text.buf.appendSlice(allocator, ", ") catch return refusedArg();
            // bounded: text.buf is a growable list; the allocator's failure is refused.
            text.buf.appendSlice(allocator, name) catch return refusedArg();
            text.buf.append(allocator, '=') catch return refusedArg();
            if (!text.appendValue(self.kw_values[k], outer)) return false;
            written += 1;
        }
        return true;
    }

    /// `func(value, *args, **kwargs)` for a registered Python filter.
    fn callPython(self: *const FilterCall, func: *c.PyObject, value: *c.PyObject) ?*c.PyObject {
        const count = self.positional_len - self.first;
        // bounded: count is at most FILTER_CALL_MAX_ARGS.
        const py_args = c.PyTuple_New(@intCast(count + 1)) orelse return filterRefused();
        defer c.Py_DecRef(py_args);
        _ = c.PyTuple_SetItem(py_args, 0, py.incref(value)); // steals
        for (self.positional[self.first..self.positional_len], 1..) |arg, slot| {
            // bounded: slot runs below count + 1, the size the tuple was made with.
            _ = c.PyTuple_SetItem(py_args, @intCast(slot), py.incref(arg)); // steals
        }
        var kwargs: ?*c.PyObject = null;
        defer if (kwargs) |kw| c.Py_DecRef(kw);
        if (self.kw_len > 0) {
            kwargs = c.PyDict_New() orelse return filterRefused();
            for (self.kw_names[0..self.kw_len], 0..) |name, k| dictSetName(kwargs.?, name, self.kw_values[k]);
        }
        return c.PyObject_Call(func, py_args, kwargs) orelse filterRefused();
    }
};

/// An integer argument, or `default` when it was not given.
fn intArg(given: ?*c.PyObject, default: i64, comptime filter: []const u8, comptime param: []const u8) ?i64 {
    const value = given orelse return default;
    if (c.PyLong_Check(value) == 0) {
        py.setError("TypeError: " ++ filter ++ "() argument '" ++ param ++ "' must be an integer", .{});
        _ = refusedArg();
        return null;
    }
    var overflow: c_int = 0;
    const n = c.PyLong_AsLongLongAndOverflow(value, &overflow);
    if (overflow != 0 or (n == -1 and c.PyErr_Occurred() != null)) {
        c.PyErr_Clear();
        py.setError("OverflowError: " ++ filter ++ "() argument '" ++ param ++ "' is out of range", .{});
        _ = refusedArg();
        return null;
    }
    return n;
}

/// A boolean argument by its truth, or `default` when it was not given.
fn truthArg(given: ?*c.PyObject, default: bool) ?bool {
    const value = given orelse return default;
    const truth = c.PyObject_IsTrue(value);
    if (truth < 0) {
        _ = refusedArg();
        return null;
    }
    return truth == 1;
}

/// Was this optional argument left out, or given as none?
fn absentOrNone(given: ?*c.PyObject) bool {
    const value = given orelse return true;
    return py.isNone(value);
}

/// A string argument's UTF-8, or the refusal the reference's filter would
/// raise for a value that is not one.
fn strArg(value: *c.PyObject, comptime filter: []const u8, comptime param: []const u8) ?[]const u8 {
    if (c.PyUnicode_Check(value) == 0) {
        py.setError("TypeError: " ++ filter ++ "() argument '" ++ param ++ "' must be a string", .{});
        _ = refusedArg();
        return null;
    }
    return utf8Of(value);
}

/// A string's UTF-8, borrowed from the string. Null with the encoding error
/// set, and the render stopped, for one that has none (a lone surrogate).
/// The UTF-8 of an xmlattr key or value, or null when the str has no UTF-8
/// form (a lone surrogate) — the pending UnicodeEncodeError is cleared so the
/// caller skips that pair and the render goes on. Any other failure aborts
/// the render, as `utf8Of` does.
fn xmlattrUtf8(text: *c.PyObject) error{Abort}!?[]const u8 {
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(text, &len) orelse {
        if (c.PyErr_ExceptionMatches(c.PyExc_UnicodeEncodeError) != 0) {
            c.PyErr_Clear();
            return null;
        }
        _ = refusedArg();
        return error.Abort;
    };
    // checked: len is what PyUnicode_AsUTF8AndSize reported for this string, a
    // non-negative length of memory CPython holds.
    return ptr[0..@intCast(len)];
}

fn utf8Of(text: *c.PyObject) ?[]const u8 {
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(text, &len) orelse {
        _ = refusedArg();
        return null;
    };
    // checked: len is what PyUnicode_AsUTF8AndSize reported for this string, a
    // non-negative length of memory CPython holds.
    return ptr[0..@intCast(len)];
}

/// Apply a value-argument filter to `value`. `input_markup` says whether
/// the value's text is already markup — `truncate` then escapes its end
/// marker and `urlize` does not escape the text again, as `Markup`'s own
/// methods do in the reference.
fn applyValueFilter(filter_id: i32, value: *c.PyObject, call: *const FilterCall, input_markup: bool, context: *c.PyObject) ?*c.PyObject {
    return switch (filter_id) {
        FILTER_TRUNCATE => truncateFilter(value, call, input_markup),
        FILTER_INDENT => indentFilter(value, call),
        FILTER_CENTER => centerFilter(value, call),
        FILTER_WORDWRAP => wordwrapFilter(value, call),
        FILTER_BATCH => batchFilter(value, call),
        FILTER_MAP => mapFilter(value, call, context),
        FILTER_XMLATTR => xmlattrFilter(value, call),
        FILTER_URLIZE => urlizeFilter(value, call, input_markup),
        FILTER_FILESIZEFORMAT => filesizeformatFilter(value, call),
        else => blk: {
            py.setError("SystemError: native filter {d} takes no value arguments", .{filter_id});
            break :blk filterRefused();
        },
    };
}

/// A value-argument filter written in an expression, its arguments evaluated.
fn applyValueFilterInTree(filter_id: i32, step: *const Expr, value: *c.PyObject, context: *c.PyObject) ?*c.PyObject {
    var call: FilterCall = .{};
    defer call.deinit();
    if (!call.fromTree(step, context)) return null;
    const input_markup = isSafeText(value);
    const result = applyValueFilter(filter_id, value, &call, input_markup, context) orelse return null;
    return asMarkupIf(result, markupAfter(filter_id, input_markup, result));
}

/// The number of characters `truncate` lets a string exceed its length by
/// before cutting it — the reference's `truncate.leeway` policy default.
const TRUNCATE_LEEWAY: i64 = 5;

/// `truncate(length=255, killwords=False, end='...', leeway=None)`, counted
/// in characters as the reference counts them.
///
/// A string no longer than `length + leeway` is returned whole. Otherwise it
/// is cut to `length - len(end)` characters, back to the last space unless
/// `killwords`, and `end` appended. It used to count BYTES, so a multi-byte
/// character cut a string early and could be split in half, and to trim every
/// trailing space where the reference drops the last word at one space.
fn truncateFilter(value: *c.PyObject, call: *const FilterCall, input_markup: bool) ?*c.PyObject {
    const a = call.bind("truncate", &.{ "length", "killwords", "end", "leeway" }) orelse return null;
    const length = intArg(a[0], 255, "truncate", "length") orelse return null;
    const killwords = truthArg(a[1], false) orelse return null;
    const end_obj = a[2];
    const end_text: []const u8 = if (end_obj) |e| (strArg(e, "truncate", "end") orelse return null) else "...";
    const end_chars: i64 = if (end_obj) |e| c.PyUnicode_GetLength(e) else 3;
    const leeway = if (absentOrNone(a[3])) TRUNCATE_LEEWAY else (intArg(a[3], TRUNCATE_LEEWAY, "truncate", "leeway") orelse return null);
    if (length < end_chars) {
        py.setError("AssertionError: expected length >= {d}, got {d}", .{ end_chars, length });
        return filterRefused();
    }
    if (leeway < 0) {
        py.setError("AssertionError: expected leeway >= 0, got {d}", .{leeway});
        return filterRefused();
    }
    // The undefined has no length and prints as nothing; the reference's
    // `len(Undefined)` is 0, so it is returned as it is.
    if (isUndefinedValue(value)) {
        if (c.PyObject_Length(value) < 0) return filterRefused();
        return py.incref(value);
    }
    if (c.PyUnicode_Check(value) == 0) {
        py.setError("TypeError: truncate expects a string", .{});
        return filterRefused();
    }
    const chars: i64 = c.PyUnicode_GetLength(value);
    const limit = std.math.add(i64, length, leeway) catch std.math.maxInt(i64);
    if (chars <= limit) return py.incref(value);

    // checked: length >= end_chars was asserted above and chars > length, so
    // keep is in [0, chars), a character offset into this string.
    const keep: c.Py_ssize_t = @intCast(length - end_chars);
    const head = c.PyUnicode_Substring(value, 0, keep) orelse return filterRefused();
    defer c.Py_DecRef(head);
    const head_bytes = utf8Of(head) orelse return null;
    // `rsplit(" ", 1)[0]`: everything before the last space, or all of it.
    const cut = if (killwords) head_bytes.len else (std.mem.findScalarLast(u8, head_bytes, ' ') orelse head_bytes.len);

    // On markup the end marker is joined as `Markup.__add__` joins it:
    // escaped.
    var end_owned: ?*c.PyObject = null;
    defer if (end_owned) |e| c.Py_DecRef(e);
    var end_bytes = end_text;
    if (input_markup) {
        const plain = end_obj orelse (py.newString("...") orelse return filterRefused());
        defer if (end_obj == null) c.Py_DecRef(plain);
        end_owned = escapedStr(plain) orelse return filterRefused();
        end_bytes = utf8Of(end_owned.?) orelse return null;
    }

    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(allocator);
    out.ensureTotalCapacity(allocator, cut + end_bytes.len) catch return filterRefused();
    out.appendSliceAssumeCapacity(head_bytes[0..cut]);
    out.appendSliceAssumeCapacity(end_bytes);
    return py.newString(out.items);
}

/// `indent(width=4, first=False, blank=False)`: every line after the first
/// indented, the first too when `first`, blank lines too when `blank`. A
/// string `width` is the indentation itself.
///
/// It used to indent every line including the first, skip nothing blank, and
/// read only the width.
fn indentFilter(value: *c.PyObject, call: *const FilterCall) ?*c.PyObject {
    const a = call.bind("indent", &.{ "width", "first", "blank" }) orelse return null;
    var spaces: ?[]u8 = null;
    defer if (spaces) |sp| allocator.free(sp);
    const indention: []const u8 = blk: {
        // bounded: `a` has one slot per parameter of the three-parameter
        // signature bound above, and index 0 is the first.
        const width = a[0] orelse break :blk "    ";
        if (c.PyUnicode_Check(width) != 0) break :blk (utf8Of(width) orelse return null);
        const count = intArg(width, 4, "indent", "width") orelse return null;
        // `" " * n` is empty for a negative n.
        // checked: the value is clamped at zero on this line, so the cast is of a
        // non-negative i64; renderWidth then caps it.
        const n = renderWidth(@intCast(@max(count, 0)), "indent") orelse return filterRefused();
        const sp = allocator.alloc(u8, n) catch return filterRefused();
        @memset(sp, ' ');
        spaces = sp;
        break :blk sp;
    };
    const first = truthArg(a[1], false) orelse return null;
    const blank = truthArg(a[2], false) orelse return null;

    // NO coercion: the reference does `s += newline` on the value itself, so
    // a non-string refuses — an undefined with its own error, anything else
    // with a TypeError.
    if (c.PyUnicode_Check(value) == 0) {
        py.setError("TypeError: indent expects a string", .{});
        return filterRefused();
    }
    // `(s + "\n").splitlines()`, Python's own line splitting — every line
    // boundary it knows, not just `\n`.
    const newline = py.newString("\n") orelse return filterRefused();
    defer c.Py_DecRef(newline);
    const terminated = c.PyUnicode_Concat(value, newline) orelse return filterRefused();
    defer c.Py_DecRef(terminated);
    const lines = c.PyUnicode_Splitlines(terminated, 0) orelse return filterRefused();
    defer c.Py_DecRef(lines);

    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(allocator);
    if (first) out.appendSlice(allocator, indention) catch return filterRefused();
    const count = c.PyList_Size(lines);
    var i: c.Py_ssize_t = 0;
    while (i < count) : (i += 1) {
        // local: `lines` is the list Splitlines just built for this call; nothing
        // else holds it.
        const line = utf8Of(c.PyList_GetItem(lines, i) orelse return filterRefused()) orelse return null;
        if (i > 0) {
            out.append(allocator, '\n') catch return filterRefused();
            if (blank or line.len > 0) out.appendSlice(allocator, indention) catch return filterRefused();
        }
        out.appendSlice(allocator, line) catch return filterRefused();
    }
    return py.newString(out.items);
}

/// `center(width=80)`: `str.center`, which pads by characters and puts the
/// odd space where Python puts it.
fn centerFilter(value: *c.PyObject, call: *const FilterCall) ?*c.PyObject {
    const a = call.bind("center", &.{"width"}) orelse return null;
    const width = intArg(a[0], 80, "center", "width") orelse return null;
    // The value's STRING form, whatever it is: an undefined centres the empty
    // string, as the reference's `soft_str` makes it.
    const text = softStr(value) orelse return filterRefused();
    defer c.Py_DecRef(text);
    const chars: i64 = c.PyUnicode_GetLength(text);
    if (width <= chars) return py.incref(text);
    // checked: width > chars >= 0 on this path, so the cast is of a positive
    // i64; renderWidth caps it.
    const w = renderWidth(@intCast(width), "center") orelse return filterRefused();
    // checked: chars < width <= MAX_RENDER_WIDTH here.
    const marg: usize = w - @as(usize, @intCast(chars));
    const left = marg / 2 + (marg & w & 1);
    const right = marg - left;
    const bytes = utf8Of(text) orelse return null;
    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(allocator);
    out.ensureTotalCapacity(allocator, left + bytes.len + right) catch return filterRefused();
    out.appendNTimesAssumeCapacity(' ', left);
    out.appendSliceAssumeCapacity(bytes);
    out.appendNTimesAssumeCapacity(' ', right);
    return py.newString(out.items);
}

/// A process-lifetime attribute of a Python module, resolved once
/// and pinned: `textwrap.wrap`, `html.unescape`, `hyperdjango.humanize.filesizeformat`.
fn pinnedModuleAttr(slot: *?*c.PyObject, module_name: [*:0]const u8, attr: [*:0]const u8) ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, slot, .acquire)) |found| return found;
    const module = c.PyImport_ImportModule(module_name) orelse return null;
    defer c.Py_DecRef(module);
    // attr-name: once: resolved a single time per slot, pinned and published.
    const found = c.PyObject_GetAttrString(module, attr) orelse return null;
    lifetime.pin(found);
    // Another thread may have published first; both are pinned, and either
    // is the same function.
    _ = @cmpxchgStrong(?*c.PyObject, slot, null, found, .acq_rel, .acquire);
    return found;
}

var textwrap_wrap: ?*c.PyObject = null;
var html_unescape: ?*c.PyObject = null;

/// `wordwrap(width=79, break_long_words=True, wrapstring=None,
/// break_on_hyphens=True)`: each line wrapped by `textwrap.wrap` with the
/// reference's own settings, and the pieces joined by `wrapstring` (a
/// newline when none).
///
/// `textwrap` is the reference's definition of where a line may break —
/// hyphens, long words, runs of spaces — so it is called rather than
/// imitated. The byte loop it replaces broke at the first space past the
/// width, kept a word longer than the width whole, and read no argument but
/// the width.
fn wordwrapFilter(value: *c.PyObject, call: *const FilterCall) ?*c.PyObject {
    const a = call.bind("wordwrap", &.{ "width", "break_long_words", "wrapstring", "break_on_hyphens" }) orelse return null;
    const wrapstring = if (absentOrNone(a[2]))
        (py.newString("\n") orelse return filterRefused())
    else blk: {
        _ = strArg(a[2].?, "wordwrap", "wrapstring") orelse return null;
        break :blk py.incref(a[2].?);
    };
    defer c.Py_DecRef(wrapstring);
    // Like `indent`, the reference reads `s.splitlines()` off the value with
    // no coercion, so a non-string refuses.
    if (c.PyUnicode_Check(value) == 0) {
        py.setError("TypeError: wordwrap expects a string", .{});
        return filterRefused();
    }
    const wrap = pinnedModuleAttr(&textwrap_wrap, "textwrap", "wrap") orelse return filterRefused();

    const kwargs = c.PyDict_New() orelse return filterRefused();
    defer c.Py_DecRef(kwargs);
    const width = if (a[0]) |w| py.incref(w) else (py.newInt(79) orelse return filterRefused());
    defer c.Py_DecRef(width);
    dictSetName(kwargs, "width", width);
    // dictSetName borrows its value: the singletons go in borrowed.
    dictSetName(kwargs, "expand_tabs", py.borrowedFalse());
    dictSetName(kwargs, "replace_whitespace", py.borrowedFalse());
    dictSetName(kwargs, "break_long_words", a[1] orelse py.borrowedTrue());
    dictSetName(kwargs, "break_on_hyphens", a[3] orelse py.borrowedTrue());

    const lines = c.PyUnicode_Splitlines(value, 0) orelse return filterRefused();
    defer c.Py_DecRef(lines);
    const count = c.PyList_Size(lines);
    const paragraphs = c.PyList_New(count) orelse return filterRefused();
    defer c.Py_DecRef(paragraphs);
    var i: c.Py_ssize_t = 0;
    while (i < count) : (i += 1) {
        // local: `lines` is the list Splitlines just built for this call; the wrap
        // call below cannot reach it.
        const line = c.PyList_GetItem(lines, i) orelse return filterRefused();
        const args = c.PyTuple_Pack(1, line) orelse return filterRefused();
        defer c.Py_DecRef(args);
        const wrapped = c.PyObject_Call(wrap, args, kwargs) orelse return filterRefused();
        defer c.Py_DecRef(wrapped);
        const joined = c.PyUnicode_Join(wrapstring, wrapped) orelse return filterRefused();
        _ = c.PyList_SetItem(paragraphs, i, joined); // steals
    }
    return c.PyUnicode_Join(wrapstring, paragraphs) orelse filterRefused();
}

var humanize_filesizeformat: ?*c.PyObject = null;

/// `filesizeformat(binary=False)`: a byte count for a person, by the
/// platform's one byte-size formatter, `hyperdjango.humanize.filesizeformat`
/// (`hyperdjango.units.format_byte_size` underneath): SI prefixes decimal
/// (`10.0 MB` is ten million bytes), IEC binary with `binary=True`
/// (`10.0 MiB`), one fraction digit, `1 byte` / `N bytes` below a kilobyte,
/// a value that is not a number rendered as itself, a non-finite one and an
/// integer past `REQUEST_MAX_RENDER_DIGITS` refused.
///
/// Called rather than imitated, like `wordwrap`'s `textwrap`. This filter
/// divided by 1024 and printed `kB`/`MB`, so ten million bytes read `9.5 MB`
/// in a template and `10.0 MB` everywhere else, and it ignored `binary`.
fn filesizeformatFilter(value: *c.PyObject, call: *const FilterCall) ?*c.PyObject {
    const a = call.bind("filesizeformat", &.{"binary"}) orelse return null;
    const binary = truthArg(a[0], false) orelse return null;
    const format = pinnedModuleAttr(&humanize_filesizeformat, "hyperdjango.humanize", "filesizeformat") orelse
        return filterRefused();
    // An undefined is its text (empty, or the strict refusal), which is not
    // a number and so renders as itself.
    const subject = if (isUndefinedValue(value))
        (softStr(value) orelse return filterRefused())
    else
        py.incref(value);
    defer c.Py_DecRef(subject);
    const args = c.PyTuple_Pack(1, subject) orelse return filterRefused();
    defer c.Py_DecRef(args);
    const kwargs = c.PyDict_New() orelse return filterRefused();
    defer c.Py_DecRef(kwargs);
    // dictSetName borrows its value: the singletons go in borrowed.
    dictSetName(kwargs, "binary", if (binary) py.borrowedTrue() else py.borrowedFalse());
    return c.PyObject_Call(format, args, kwargs) orelse filterRefused();
}

/// `batch(linecount, fill_with=None)`: the items in lists of `linecount`,
/// the last one padded with `fill_with` when it is given.
///
/// It returned its input unchanged, so a template laying items out in rows
/// iterated the items themselves.
fn batchFilter(value: *c.PyObject, call: *const FilterCall) ?*c.PyObject {
    const a = call.bind("batch", &.{ "linecount", "fill_with" }) orelse return null;
    // bounded: `a` has one slot per parameter of the two-parameter signature
    // bound above, and index 0 is the first.
    const count_obj = a[0] orelse {
        py.setError("TypeError: batch() missing 1 required positional argument: 'linecount'", .{});
        return filterRefused();
    };
    const linecount = intArg(count_obj, 0, "batch", "linecount") orelse return null;
    const fill = if (absentOrNone(a[1])) null else a[1];

    const iterator = c.PyObject_GetIter(value) orelse return filterRefused();
    defer c.Py_DecRef(iterator);
    const batches = c.PyList_New(0) orelse return filterRefused();
    var tmp = c.PyList_New(0) orelse {
        c.Py_DecRef(batches);
        return filterRefused();
    };
    defer c.Py_DecRef(tmp);
    while (c.PyIter_Next(iterator)) |item| {
        defer c.Py_DecRef(item);
        if (c.PyList_Size(tmp) == linecount) {
            if (c.PyList_Append(batches, tmp) != 0) {
                c.Py_DecRef(batches);
                return filterRefused();
            }
            const fresh = c.PyList_New(0) orelse {
                c.Py_DecRef(batches);
                return filterRefused();
            };
            c.Py_DecRef(tmp);
            tmp = fresh;
        }
        if (c.PyList_Append(tmp, item) != 0) {
            c.Py_DecRef(batches);
            return filterRefused();
        }
    }
    if (c.PyErr_Occurred() != null) {
        c.Py_DecRef(batches);
        return filterRefused();
    }
    const last: i64 = c.PyList_Size(tmp);
    if (last > 0) {
        if (fill) |f| {
            if (last < linecount) {
                // The padding is allocated from the template's number, so it
                // is held to the render-width ceiling.
                // checked: last < linecount, so the difference is positive.
                const missing = renderWidth(@intCast(linecount - last), "batch") orelse {
                    c.Py_DecRef(batches);
                    return filterRefused();
                };
                for (0..missing) |_| {
                    if (c.PyList_Append(tmp, f) != 0) {
                        c.Py_DecRef(batches);
                        return filterRefused();
                    }
                }
            }
        }
        if (c.PyList_Append(batches, tmp) != 0) {
            c.Py_DecRef(batches);
            return filterRefused();
        }
    }
    return lazyFilterResult(batches);
}

/// `map(name, *args, **kwargs)` applies the FILTER `name` to every item;
/// `map(attribute='a.b', default=None)` reads an attribute path. The reference
/// reads a positional first argument as a filter's name, and only the
/// `attribute` keyword as an attribute — `map('upper')` upper-cases every
/// item. This engine read the positional form as an attribute, so
/// `map('upper')` gave a list of bound methods and `map('name')` worked by
/// accident where the reference refuses it.
fn mapFilter(value: *c.PyObject, call: *const FilterCall, context: *c.PyObject) ?*c.PyObject {
    // `if value:` — a falsy input maps to nothing, without asking for a
    // filter.
    const truth = c.PyObject_IsTrue(value);
    if (truth < 0) return filterRefused();
    if (truth == 0) return lazyFilterResult(c.PyList_New(0) orelse return filterRefused());

    const by_attribute = call.positional_len == call.first and call.keyword("attribute") != null;
    var attribute: ?*c.PyObject = null;
    var default: ?*c.PyObject = null;
    var sub = call.*;
    var filter_name: []const u8 = "";
    if (by_attribute) {
        for (call.kw_names[0..call.kw_len], 0..) |name, k| {
            if (std.mem.eql(u8, name, "attribute")) {
                attribute = call.kw_values[k];
            } else if (std.mem.eql(u8, name, "default")) {
                if (!py.isNone(call.kw_values[k])) default = call.kw_values[k];
            } else {
                py.setError("FilterArgumentError: Unexpected keyword argument '{s}'", .{quotablePrefix(name, REFUSED_NAME_MAX)});
                return filterRefused();
            }
        }
    } else {
        if (call.positional_len == call.first) {
            py.setError("FilterArgumentError: map requires a filter argument", .{});
            return filterRefused();
        }
        const name_obj = call.positional[call.first];
        if (c.PyUnicode_Check(name_obj) == 0) {
            py.setError("TemplateRuntimeError: map requires a filter name, not a value", .{});
            return filterRefused();
        }
        filter_name = utf8Of(name_obj) orelse return null;
        sub.first = call.first + 1;
    }

    const iterator = c.PyObject_GetIter(value) orelse return filterRefused();
    defer c.Py_DecRef(iterator);
    const result = c.PyList_New(0) orelse return filterRefused();
    while (c.PyIter_Next(iterator)) |item| {
        defer c.Py_DecRef(item);
        const mapped = (if (attribute) |attr|
            mapAttributeOf(item, attr, default)
        else
            applyFilterByName(filter_name, item, &sub, context)) orelse {
            c.Py_DecRef(result);
            return null;
        };
        defer c.Py_DecRef(mapped);
        if (c.PyList_Append(result, mapped) != 0) {
            c.Py_DecRef(result);
            return filterRefused();
        }
    }
    if (c.PyErr_Occurred() != null) {
        c.Py_DecRef(result);
        return filterRefused();
    }
    return lazyFilterResult(result);
}

/// The reference's `make_attrgetter`: a dotted path, each part an integer
/// index when it is all digits, each looked up as the environment's
/// `getitem` does — subscript first, then attribute — and the undefined for
/// a part that is not there, replaced by `default` when one is given. The
/// replacement is made after EVERY part, as the reference makes it, so
/// `attribute='address.city', default='?'` on an item with no address is
/// `'?'`, not a lookup through the undefined.
fn mapAttributeOf(item: *c.PyObject, attribute: *c.PyObject, default: ?*c.PyObject) ?*c.PyObject {
    var current = py.incref(item);
    if (c.PyUnicode_Check(attribute) == 0) {
        const found = getItemOrAttr(current, attribute, null);
        c.Py_DecRef(current);
        current = mapDefault(found orelse return null, default);
    } else {
        const path = utf8Of(attribute) orelse {
            c.Py_DecRef(current);
            return null;
        };
        var parts = std.mem.splitScalar(u8, path, '.');
        while (parts.next()) |part| {
            const key = (if (isAllDigits(part)) pyIntFromDigits(part) else py.newString(part)) orelse {
                c.Py_DecRef(current);
                return filterRefused();
            };
            defer c.Py_DecRef(key);
            const found = getItemOrAttr(current, key, if (isAllDigits(part)) null else part);
            c.Py_DecRef(current);
            current = mapDefault(found orelse return null, default);
        }
    }
    return current;
}

/// `value`, or `default` in its place when `value` is the undefined and a
/// default is given. Consumes `value`.
fn mapDefault(value: *c.PyObject, default: ?*c.PyObject) *c.PyObject {
    const d = default orelse return value;
    if (!isUndefinedValue(value)) return value;
    c.Py_DecRef(value);
    return py.incref(d);
}

/// `obj[key]`, then `getattr(obj, name)` for a string key, then the
/// undefined — the reference environment's `getitem`. Reading through an
/// undefined raises, as the reference's `Undefined` does.
fn getItemOrAttr(obj: *c.PyObject, key: *c.PyObject, name: ?[]const u8) ?*c.PyObject {
    if (isUndefinedValue(obj)) {
        py.setError("UndefinedError: the value has no attribute '{s}'", .{quotablePrefix(name orelse "?", REFUSED_NAME_MAX)});
        return filterRefused();
    }
    if (c.PyObject_GetItem(obj, key)) |found| return found;
    if (c.PyErr_ExceptionMatches(c.PyExc_LookupError) == 0 and
        c.PyErr_ExceptionMatches(c.PyExc_TypeError) == 0 and
        c.PyErr_ExceptionMatches(c.PyExc_AttributeError) == 0)
    {
        return filterRefused();
    }
    c.PyErr_Clear();
    if (name) |attr| {
        if (isSandboxBlocked(attr)) {
            py.setError("SecurityError: access to '{s}' is blocked in sandbox mode", .{quotablePrefix(attr, REFUSED_NAME_MAX)});
            return filterRefused();
        }
        if (c.PyObject_GetAttr(obj, key)) |found| return found;
        if (c.PyErr_ExceptionMatches(c.PyExc_AttributeError) == 0) return filterRefused();
        c.PyErr_Clear();
    }
    return undefinedMarker() orelse filterRefused();
}

/// The Python integer a run of decimal digits spells.
fn pyIntFromDigits(digits: []const u8) ?*c.PyObject {
    const text = py.newString(digits) orelse return null;
    defer c.Py_DecRef(text);
    return c.PyLong_FromUnicodeObject(text, 10);
}

/// Apply the filter called `name` to `value` with the arguments of `call` —
/// what `map` does per item. The native table first, then the registered
/// Python filters, otherwise the reference's refusal.
fn applyFilterByName(name: []const u8, value: *c.PyObject, call: *const FilterCall, context: *c.PyObject) ?*c.PyObject {
    const filter_id = getNativeFilterId(name);
    if (filter_id < 0) {
        const func = lookupPyFilter(name) orelse return refuseFilterName(name);
        return call.callPython(func, value);
    }
    const input_markup = isSafeText(value);
    const result = if (takesValueArgs(filter_id))
        applyValueFilter(filter_id, value, call, input_markup, context) orelse return null
    else blk: {
        var text: FilterArgText = .{};
        defer text.deinit();
        if (!call.appendText(&text, context)) return null;
        const arg: ?[]const u8 = if (text.buf.items.len > 0) text.buf.items else null;
        break :blk applyNativeFilter(filter_id, value, arg, false, text.context(context)) orelse {
            if (render_state.aborted) return null;
            break :blk undefinedMarker() orelse return filterRefused();
        };
    };
    return asMarkupIf(result, markupAfter(filter_id, input_markup, result));
}

/// `xmlattr(autospace=True)`: `key="value"` for every item whose value is
/// neither none nor undefined, joined by spaces, with a leading space when
/// there is anything and `autospace` holds.
///
/// The reference escapes the key and refuses one holding whitespace, `/`,
/// `>` or `=` with a ValueError. This engine dropped such a key silently —
/// the attribute simply vanished — also dropped keys the reference accepts
/// (a quote is escaped there, not refused), wrote no leading space, and
/// escaped a value that was already markup a second time.
fn xmlattrFilter(value: *c.PyObject, call: *const FilterCall) ?*c.PyObject {
    const a = call.bind("xmlattr", &.{"autospace"}) orelse return null;
    const autospace = truthArg(a[0], true) orelse return null;
    if (!py.isAnyDict(value)) {
        py.setError("TypeError: xmlattr expects a mapping", .{});
        return filterRefused();
    }
    var buf: std.ArrayList(u8) = .empty;
    defer buf.deinit(allocator);
    var written: usize = 0;
    // The mapping is the template's input, which can be a dict another thread
    // writes, and the body runs Python (a value's `__str__` / `__html__`)
    // between steps: walked under the dict's critical section with each key
    // and value held, so the key's UTF-8 slice below outlives that Python
    // even if it deleted the entry. Chosen over a `PyDict_Items` snapshot,
    // which allocates a list and a tuple per pair on every application.
    var items = py.DictItems.init(value);
    items.begin();
    defer items.end();
    while (items.next()) |item| {
        const k_obj = item.key;
        const v_obj = item.value;
        if (py.isNone(v_obj) or isUndefinedValue(v_obj)) continue;
        if (c.PyUnicode_Check(k_obj) == 0) {
            py.setError("TypeError: xmlattr keys must be strings", .{});
            return filterRefused();
        }
        // A str with no UTF-8 form (a lone surrogate) cannot be written: that
        // pair is skipped and the encode error cleared, the filter's contract.
        const k = (xmlattrUtf8(k_obj) catch return null) orelse continue;
        // The reference's `[\s/>=]` with `re.ASCII`.
        if (std.mem.findAny(u8, k, " \t\n\r\x0b\x0c/>=") != null) {
            py.setError("ValueError: Invalid character in attribute name: '{s}'", .{quotablePrefix(k, REFUSED_NAME_MAX)});
            return filterRefused();
        }
        // A str value with no UTF-8 form is skipped here, before escaping reads
        // it; CPython caches the UTF-8 on the str, so the read below is free.
        if (c.PyUnicode_Check(v_obj) != 0) {
            _ = (xmlattrUtf8(v_obj) catch return null) orelse continue;
        }
        // Held for the loop body: the value's text is borrowed from it.
        const text = (if (isMarkupValue(v_obj)) markupText(v_obj) else escapedStr(v_obj)) orelse return filterRefused();
        defer c.Py_DecRef(text);
        const v = (xmlattrUtf8(text) catch return null) orelse continue;
        if (written > 0 or autospace) buf.append(allocator, ' ') catch return filterNoMemory();
        htmlEscapeAppend(&buf, k) catch return filterNoMemory();
        buf.appendSlice(allocator, "=\"") catch return filterNoMemory();
        buf.appendSlice(allocator, v) catch return filterNoMemory();
        buf.append(allocator, '"') catch return filterNoMemory();
        written += 1;
    }
    return py.newString(buf.items);
}

// ── urlize: the reference's word and link rules ─────────────────────────────
//
// The reference splits the escaped text on runs of `\s`, peels leading `(`,
// `<` and `&lt;` and trailing `)`, `>`, `.`, `,` and `&gt;` off each word,
// gives a closing bracket back to the link when the link opened one, and only
// then asks whether what is left is a link. Its patterns are Unicode-aware
// and case-insensitive, so the character classes below answer as Python's
// `re` answers: `\s` is `str.isspace`, `\w` is `str.isalnum` or `_`, `\d` a
// decimal digit, and `[a-z]` under IGNORECASE also takes the four code points
// that fold to an ASCII letter.

/// One code point of UTF-8 text and its length in bytes. A byte that does
/// not start a valid sequence stands for itself.
const UrlizeCp = struct { cp: u21, len: usize };

fn urlizeCpAt(text: []const u8, i: usize) UrlizeCp {
    const lead = text[i];
    if (lead < 0x80) return .{ .cp = lead, .len = 1 };
    const decoded = json_writer.decodeUtf8Prefix(text[i..]) catch return .{ .cp = lead, .len = 1 };
    return .{ .cp = decoded.cp, .len = decoded.len };
}

/// Python's `\s`: `str.isspace`.
fn urlizeIsSpace(cp: u21) bool {
    if (cp < 0x80) return (cp >= 0x09 and cp <= 0x0d) or (cp >= 0x1c and cp <= 0x20);
    return c._PyUnicode_IsWhitespace(cp) != 0;
}

/// Python's `\w`: `str.isalnum` or `_`.
fn urlizeIsWord(cp: u21) bool {
    // bounded: the test on this line holds cp below 0x80, which a u8 holds.
    if (cp < 0x80) return std.ascii.isAlphanumeric(@intCast(cp)) or cp == '_';
    return c._PyUnicode_IsAlpha(cp) != 0 or c._PyUnicode_IsDecimalDigit(cp) != 0 or
        c._PyUnicode_IsDigit(cp) != 0 or c._PyUnicode_IsNumeric(cp) != 0;
}

/// Python's `\d`: a decimal digit.
fn urlizeIsDigit(cp: u21) bool {
    if (cp < 0x80) return cp >= '0' and cp <= '9';
    return c._PyUnicode_IsDecimalDigit(cp) != 0;
}

/// The ASCII letter a code point matches under IGNORECASE, or null.
fn urlizeFoldLetter(cp: u21) ?u8 {
    // bounded: the test on this line holds cp to 'a'..'z', which a u8 holds.
    if (cp >= 'a' and cp <= 'z') return @intCast(cp);
    // bounded: the test on this line holds cp to 'A'..'Z', and 'Z' + 32 is 'z'.
    if (cp >= 'A' and cp <= 'Z') return @intCast(cp + 32);
    return switch (cp) {
        0x130, 0x131 => 'i',
        0x17f => 's',
        0x212a => 'k',
        else => null,
    };
}

/// `lit` matched case-insensitively at `text[i..]`; the end of the match.
fn urlizeMatchFold(text: []const u8, i: usize, lit: []const u8) ?usize {
    var at = i;
    for (lit) |want| {
        if (at >= text.len) return null;
        const got = urlizeCpAt(text, at);
        if (std.ascii.isAlphabetic(want)) {
            if (urlizeFoldLetter(got.cp) != want) return null;
        } else if (got.cp != want) {
            return null;
        }
        at += got.len;
    }
    return at;
}

/// `[\w%-]` — and `.` too, when `dot`.
fn urlizeIsHostCp(cp: u21, dot: bool) bool {
    return urlizeIsWord(cp) or cp == '%' or cp == '-' or (dot and cp == '.');
}

/// The end of the run of `[\w%.-]` starting at `i`.
fn urlizeHostEnd(text: []const u8, i: usize) usize {
    var at = i;
    while (at < text.len) {
        const got = urlizeCpAt(text, at);
        if (!urlizeIsHostCp(got.cp, true)) break;
        at += got.len;
    }
    return at;
}

fn urlizeCpCount(text: []const u8) usize {
    var n: usize = 0;
    var i: usize = 0;
    while (i < text.len) : (n += 1) i += urlizeCpAt(text, i).len;
    return n;
}

/// `(?::\d{1,5})?(?:[/?#]\S*)?$` from `i`. A word holds no whitespace, so
/// the path is the rest of it.
fn urlizeTailOk(text: []const u8, i: usize) bool {
    var at = i;
    if (at < text.len and text[at] == ':') {
        var digits: usize = 0;
        at += 1;
        while (at < text.len) {
            const got = urlizeCpAt(text, at);
            if (!urlizeIsDigit(got.cp)) break;
            digits += 1;
            at += got.len;
        }
        if (digits == 0 or digits > 5) return false;
    }
    if (at == text.len) return true;
    return text[at] == '/' or text[at] == '?' or text[at] == '#';
}

/// `(([\w%-]+\.)+)?([a-z]{2,63}|xn--[\w%]{2,59})` then the tail, from `i`.
fn urlizeNamedHost(text: []const u8, i: usize) bool {
    const end = urlizeHostEnd(text, i);
    const host = text[i..end];
    const tld_start = if (std.mem.findScalarLast(u8, host, '.')) |dot| dot + 1 else 0;
    if (tld_start > 0) {
        var labels = std.mem.splitScalar(u8, host[0 .. tld_start - 1], '.');
        while (labels.next()) |label| {
            if (label.len == 0) return false;
        }
    }
    const tld = host[tld_start..];
    const letters = blk: {
        var at: usize = 0;
        var n: usize = 0;
        while (at < tld.len) : (n += 1) {
            const got = urlizeCpAt(tld, at);
            if (urlizeFoldLetter(got.cp) == null) break :blk false;
            at += got.len;
        }
        break :blk n >= 2 and n <= 63;
    };
    const idna = blk: {
        const after = urlizeMatchFold(tld, 0, "xn--") orelse break :blk false;
        var at = after;
        var n: usize = 0;
        while (at < tld.len) : (n += 1) {
            const got = urlizeCpAt(tld, at);
            if (!urlizeIsWord(got.cp) and got.cp != '%') break :blk false;
            at += got.len;
        }
        break :blk n >= 2 and n <= 59;
    };
    if (!letters and !idna) return false;
    return urlizeTailOk(text, end);
}

/// `([\w%-]{2,63}\.)+(com|net|int|edu|gov|org|info|mil)` then the tail.
fn urlizeBareHost(text: []const u8) bool {
    const end = urlizeHostEnd(text, 0);
    const host = text[0..end];
    const dot = std.mem.findScalarLast(u8, host, '.') orelse return false;
    var labels = std.mem.splitScalar(u8, host[0..dot], '.');
    while (labels.next()) |label| {
        const n = urlizeCpCount(label);
        if (n < 2 or n > 63) return false;
    }
    const tld = host[dot + 1 ..];
    const known = for ([_][]const u8{ "com", "net", "int", "edu", "gov", "org", "info", "mil" }) |name| {
        if (urlizeMatchFold(tld, 0, name)) |e| {
            if (e == tld.len) break true;
        }
    } else false;
    if (!known) return false;
    return urlizeTailOk(text, end);
}

/// An IPv4 or bracketed IPv6 address then the tail, from `i`.
fn urlizeAddressHost(text: []const u8, i: usize) bool {
    if (i < text.len and text[i] == '[') {
        const close = std.mem.findScalarPos(u8, text, i + 1, ']') orelse return false;
        const inner = text[i + 1 .. close];
        // `([\da-f]{0,4}:){2}([\da-f]{0,4}:?){1,6}`: two groups of up to four
        // hex digits each closed by `:`, then at most six items of up to four
        // digits, each optionally closed by `:`.
        var groups = std.mem.splitScalar(u8, inner, ':');
        var index: usize = 0;
        var items: usize = 0;
        var colons: usize = std.mem.count(u8, inner, ":");
        if (colons < 2) return false;
        while (groups.next()) |group| : (index += 1) {
            var n: usize = 0;
            var at: usize = 0;
            while (at < group.len) : (n += 1) {
                const got = urlizeCpAt(group, at);
                const hex = urlizeIsDigit(got.cp) or (if (urlizeFoldLetter(got.cp)) |l| l <= 'f' else false);
                if (!hex) return false;
                at += got.len;
            }
            if (index < 2) {
                if (n > 4) return false;
                colons -= 1;
                continue;
            }
            const closed = colons > 0;
            if (closed) colons -= 1;
            items += if (closed) @max(1, (n + 3) / 4) else (n + 3) / 4;
        }
        if (items > 6) return false;
        return urlizeTailOk(text, close + 1);
    }
    var at = i;
    var group: usize = 0;
    while (group < 4) : (group += 1) {
        if (group > 0) {
            if (at >= text.len or text[at] != '.') return false;
            at += 1;
        }
        var n: usize = 0;
        while (at < text.len and n < 3) {
            const got = urlizeCpAt(text, at);
            if (!urlizeIsDigit(got.cp)) break;
            n += 1;
            at += got.len;
        }
        if (n == 0) return false;
    }
    return urlizeTailOk(text, at);
}

/// The reference's `_http_re`, whole-word.
fn urlizeIsHttp(word: []const u8) bool {
    const scheme_end = urlizeMatchFold(word, 0, "https://") orelse urlizeMatchFold(word, 0, "http://");
    if (scheme_end) |e| {
        if (urlizeNamedHost(word, e) or urlizeAddressHost(word, e)) return true;
    }
    if (urlizeMatchFold(word, 0, "www.")) |e| {
        if (urlizeNamedHost(word, e)) return true;
    }
    return urlizeBareHost(word);
}

/// The reference's `_email_re`, `^\S+@\w[\w.-]*\.\w+$`: something before
/// the last `@`, and after it a domain that starts with a word character and
/// ends in a dot and word characters.
fn urlizeIsEmail(word: []const u8) bool {
    const at_sign = std.mem.findScalarLast(u8, word, '@') orelse return false;
    if (at_sign == 0) return false;
    const domain = word[at_sign + 1 ..];
    if (domain.len == 0) return false;
    if (!urlizeIsWord(urlizeCpAt(domain, 0).cp)) return false;
    var at: usize = 0;
    while (at < domain.len) {
        const got = urlizeCpAt(domain, at);
        if (!urlizeIsWord(got.cp) and got.cp != '.' and got.cp != '-') return false;
        at += got.len;
    }
    const dot = std.mem.findScalarLast(u8, domain, '.') orelse return false;
    if (dot == 0 or dot + 1 == domain.len) return false;
    return std.mem.findScalar(u8, domain[dot + 1 ..], '-') == null;
}

/// One whitespace-free word of the escaped text, linked the reference's way.
fn urlizeWord(buf: *std.ArrayList(u8), word: []const u8, attrs: []const u8, trim: ?usize) error{OutOfMemory}!void {
    // Leading `(`, `<` and `&lt;` are the sentence's.
    var start: usize = 0;
    while (start < word.len) {
        if (word[start] == '(' or word[start] == '<') {
            start += 1;
        } else if (std.mem.startsWith(u8, word[start..], "&lt;")) {
            start += 4;
        } else break;
    }
    // Trailing `)`, `>`, `.`, `,` and `&gt;` are the sentence's too.
    var end = word.len;
    while (end > start) {
        switch (word[end - 1]) {
            ')', '>', '.', ',' => end -= 1,
            else => {
                if (end - start >= 4 and std.mem.eql(u8, word[end - 4 .. end], "&gt;")) {
                    end -= 4;
                } else break;
            },
        }
    }
    // Unless the link opened a bracket the peel took the closing one of: as
    // many closers as the link has unmatched openers move back into it, with
    // anything before them.
    for ([_][2][]const u8{ .{ "(", ")" }, .{ "<", ">" }, .{ "&lt;", "&gt;" } }) |pair| {
        const middle = word[start..end];
        const opens = std.mem.count(u8, middle, pair[0]);
        if (opens <= std.mem.count(u8, middle, pair[1])) continue;
        var moves = @min(opens, std.mem.count(u8, word[end..], pair[1]));
        while (moves > 0) : (moves -= 1) {
            const idx = std.mem.find(u8, word[end..], pair[1]) orelse break;
            end += idx + pair[1].len;
        }
    }

    const middle = word[start..end];
    try buf.appendSlice(allocator, word[0..start]);
    if (urlizeIsHttp(middle)) {
        const has_scheme = std.mem.startsWith(u8, middle, "https://") or std.mem.startsWith(u8, middle, "http://");
        try urlizeLink(buf, if (has_scheme) "" else "https://", middle, middle, attrs, trim);
    } else if (std.mem.startsWith(u8, middle, "mailto:") and urlizeIsEmail(middle[7..])) {
        try buf.appendSlice(allocator, "<a href=\"");
        try buf.appendSlice(allocator, middle);
        try buf.appendSlice(allocator, "\">");
        try buf.appendSlice(allocator, middle[7..]);
        try buf.appendSlice(allocator, "</a>");
    } else if (std.mem.findScalar(u8, middle, '@') != null and
        !std.mem.startsWith(u8, middle, "www.") and
        !std.mem.startsWith(u8, middle, "@") and
        std.mem.findScalar(u8, middle, ':') == null and
        urlizeIsEmail(middle))
    {
        try buf.appendSlice(allocator, "<a href=\"mailto:");
        try buf.appendSlice(allocator, middle);
        try buf.appendSlice(allocator, "\">");
        try buf.appendSlice(allocator, middle);
        try buf.appendSlice(allocator, "</a>");
    } else {
        try buf.appendSlice(allocator, middle);
    }
    try buf.appendSlice(allocator, word[end..]);
}

/// The byte length of the first `limit` characters of UTF-8 `text`.
fn utf8PrefixLen(text: []const u8, limit: usize) usize {
    var chars: usize = 0;
    for (text, 0..) |ch, i| {
        if (ch & 0xC0 != 0x80) {
            if (chars == limit) return i;
            chars += 1;
        }
    }
    return text.len;
}

/// One link's anchor. `href` and `shown` are HTML already.
fn urlizeLink(buf: *std.ArrayList(u8), href_prefix: []const u8, href: []const u8, shown: []const u8, attrs: []const u8, trim: ?usize) error{OutOfMemory}!void {
    try buf.appendSlice(allocator, "<a href=\"");
    try buf.appendSlice(allocator, href_prefix);
    try buf.appendSlice(allocator, href);
    try buf.append(allocator, '"');
    try buf.appendSlice(allocator, attrs);
    try buf.append(allocator, '>');
    if (trim) |limit| {
        const cut = utf8PrefixLen(shown, limit);
        try buf.appendSlice(allocator, shown[0..cut]);
        if (cut < shown.len) try buf.appendSlice(allocator, "...");
    } else {
        try buf.appendSlice(allocator, shown);
    }
    try buf.appendSlice(allocator, "</a>");
}

/// `urlize(trim_url_limit=None, nofollow=False, target=None, rel=None,
/// extra_schemes=None)`: links for `http(s)://`, `www.` and email addresses.
///
/// The text is HTML before a link is looked for, as the reference escapes it
/// first: plain text is escaped, and markup — `x|e|urlize` — is used as it
/// stands. Escaping it again, as this filter did byte by byte, turned the
/// markup's `&lt;` into `&amp;lt;` on the page. `rel` is the reference's set
/// — the given words, `nofollow` when asked, and `noopener` — sorted; a
/// `www.` link is given `https://`.
fn urlizeFilter(value: *c.PyObject, call: *const FilterCall, input_markup: bool) ?*c.PyObject {
    const a = call.bind("urlize", &.{ "trim_url_limit", "nofollow", "target", "rel", "extra_schemes" }) orelse return null;
    const trim: ?usize = if (absentOrNone(a[0])) null else blk: {
        const n = intArg(a[0], 0, "urlize", "trim_url_limit") orelse return null;
        // checked: clamped at zero on this line, so a non-negative i64, which a
        // usize holds.
        break :blk @intCast(@max(n, 0));
    };
    const nofollow = truthArg(a[1], false) orelse return null;
    if (!absentOrNone(a[4])) {
        py.setError("FilterArgumentError: urlize() does not support extra_schemes", .{});
        return filterRefused();
    }

    // rel: the given words, nofollow, noopener — unique and sorted.
    // bounded: rel words beyond sixteen are refused below rather than dropped.
    var rel_words: [16][]const u8 = undefined;
    var rel_count: usize = 0;
    rel_words[0] = "noopener";
    rel_count = 1;
    if (nofollow) {
        rel_words[rel_count] = "nofollow";
        rel_count += 1;
    }
    if (!absentOrNone(a[3])) {
        const rel_text = strArg(a[3].?, "urlize", "rel") orelse return null;
        var words = std.mem.tokenizeAny(u8, rel_text, " \t\n\r\x0b\x0c");
        while (words.next()) |word| {
            const seen = for (rel_words[0..rel_count]) |w| {
                if (std.mem.eql(u8, w, word)) break true;
            } else false;
            if (seen) continue;
            if (rel_count == rel_words.len) {
                py.setError("ValueError: urlize() rel names more than {d} words", .{rel_words.len});
                return filterRefused();
            }
            rel_words[rel_count] = word;
            rel_count += 1;
        }
    }
    std.mem.sort([]const u8, rel_words[0..rel_count], {}, struct {
        fn less(_: void, x: []const u8, y: []const u8) bool {
            return std.mem.order(u8, x, y) == .lt;
        }
    }.less);
    var attrs: std.ArrayList(u8) = .empty;
    defer attrs.deinit(allocator);
    attrs.appendSlice(allocator, " rel=\"") catch return filterNoMemory();
    for (rel_words[0..rel_count], 0..) |word, i| {
        if (i > 0) attrs.append(allocator, ' ') catch return filterNoMemory();
        htmlEscapeAppend(&attrs, word) catch return filterNoMemory();
    }
    attrs.append(allocator, '"') catch return filterNoMemory();
    if (!absentOrNone(a[2])) {
        const target_text = c.PyObject_Str(a[2].?) orelse return filterRefused();
        defer c.Py_DecRef(target_text);
        const t = utf8Of(target_text) orelse return null;
        if (t.len > 0) {
            attrs.appendSlice(allocator, " target=\"") catch return filterNoMemory();
            htmlEscapeAppend(&attrs, t) catch return filterNoMemory();
            attrs.append(allocator, '"') catch return filterNoMemory();
        }
    }

    // The text as HTML: markup as it stands, anything else escaped. In a
    // `{{ }}` chain markup is tracked by position, so a plain `str` that the
    // chain says is markup is taken as it is.
    const html = (if (input_markup and c.PyUnicode_Check(value) != 0)
        py.incref(value)
    else if (isMarkupValue(value))
        markupText(value)
    else
        escapedStr(value)) orelse return filterRefused();
    defer c.Py_DecRef(html);
    const text = utf8Of(html) orelse return null;

    var buf: std.ArrayList(u8) = .empty;
    defer buf.deinit(allocator);
    // The reference's `re.split(r"(\s+)", text)`: whitespace is copied as it
    // stands, and each word between is linked on its own.
    var pos: usize = 0;
    while (pos < text.len) {
        const here = urlizeCpAt(text, pos);
        if (urlizeIsSpace(here.cp)) {
            buf.appendSlice(allocator, text[pos .. pos + here.len]) catch return filterNoMemory();
            pos += here.len;
            continue;
        }
        var end = pos;
        while (end < text.len) {
            const got = urlizeCpAt(text, end);
            if (urlizeIsSpace(got.cp)) break;
            end += got.len;
        }
        urlizeWord(&buf, text[pos..end], attrs.items, trim) catch return filterNoMemory();
        pos = end;
    }
    return py.newString(buf.items);
}

/// Apply one trailing filter to a value that goes on being a VALUE — a loop's
/// iterable, a `{% set %}`, an argument — so its markup status has to travel
/// with it: markup in stays markup out where the reference's filter keeps it,
/// and `escape`/`safe` hand back SafeText.
fn applyFilter(filter: *const FilterSpec, value: *c.PyObject, context: *c.PyObject) ?*c.PyObject {
    const input_markup = isSafeText(value);
    const result = applyFilterSpec(filter, value, context, input_markup) orelse return null;
    return asMarkupIf(result, markupAfter(filter.native_id, input_markup, result));
}

/// One trailing filter, told whether its input's text is markup.
///
/// Markup changes what two filters do. `replace` on markup, under autoescape,
/// escapes the REPLACEMENT (the text searched for is matched as written), and
/// `format` on markup escapes its string arguments — `Markup`'s own methods,
/// which the reference's filters reach. Without that, `{{ x|e|replace('&',
/// '<') }}` put a raw `<` into text that is written unescaped.
fn applyFilterSpec(filter: *const FilterSpec, value: *c.PyObject, context: *c.PyObject, input_markup: bool) ?*c.PyObject {
    if (takesValueArgs(filter.native_id)) {
        var call: FilterCall = .{};
        defer call.deinit();
        if (!call.fromSpec(filter, context)) return null;
        return applyValueFilter(filter.native_id, value, &call, input_markup, context);
    }
    if (filter.native_id >= 0) {
        if (input_markup and filter.native_id == FILTER_REPLACE and render_state.autoescape) {
            return markupReplaceText(value, filter.arg, context);
        }
        if (input_markup and filter.native_id == FILTER_FORMAT) {
            return markupFormatText(value, filter.arg, filter.arg_quoted, context);
        }
        // A bare NAME (or path) argument is passed as its VALUE's text, the
        // way the same call reaches the filter from an expression. Handed
        // the name instead, the filters that read a number parsed the name
        // as one, failed, and fell back to a default — `truncate(n)` cut at
        // 255, `indent(width)` indented by 4, `slice(n)` refused. `default`,
        // `format` and `join` resolve their argument to an OBJECT themselves —
        // `join`'s separator may be markup, which its text alone forgets.
        if (filter.arg) |raw| {
            const resolves_itself = filter.native_id == FILTER_DEFAULT or filter.native_id == FILTER_FORMAT or
                filter.native_id == FILTER_JOIN;
            if (!filter.arg_quoted and !resolves_itself and !isAllDigits(raw)) {
                const resolved = resolveArgValue(raw, context) orelse blk: {
                    if (render_state.aborted) return null;
                    c.PyErr_Clear();
                    // Silent: no argument at all. Strict and debug: the
                    // mode's undefined, as text — refused, or described.
                    if (render_state.undefined_mode == .silent) {
                        return applyNativeFilter(filter.native_id, value, null, true, context);
                    }
                    break :blk undefinedMarker() orelse return filterRefused();
                };
                defer c.Py_DecRef(resolved);
                const text = softStr(resolved) orelse return filterRefused();
                defer c.Py_DecRef(text);
                var len: c.Py_ssize_t = 0;
                const ptr = c.PyUnicode_AsUTF8AndSize(text, &len) orelse return filterRefused();
                // checked: len is what PyUnicode_AsUTF8AndSize reported for this string, a
                // non-negative length of memory CPython holds.
                return applyNativeFilter(filter.native_id, value, ptr[0..@intCast(len)], true, context);
            }
        }
        return applyNativeFilter(filter.native_id, value, filter.arg, filter.arg_quoted, context);
    }

    // A registered Python filter, found by name in the registry snapshot this
    // render started with. A name that is no filter is refused, as the
    // reference refuses it — handing the value back unchanged made a misspelt
    // or unregistered filter render as if it were not there. An exception the
    // filter raises propagates, as it does from the reference's filter call.
    const func = lookupPyFilter(filter.name) orelse return refuseFilterName(filter.name);
    const args = if (filter.arg) |raw| blk: {
        const item = (if (filter.arg_quoted) py.newString(raw) else resolveArgValue(raw, context)) orelse
            (undefinedMarker() orelse return filterRefused());
        defer c.Py_DecRef(item);
        break :blk c.PyTuple_Pack(2, value, item);
    } else c.PyTuple_Pack(1, value);
    const call_tuple = args orelse return filterRefused();
    defer c.Py_DecRef(call_tuple);
    return c.PyObject_CallObject(func, call_tuple) orelse filterRefused();
}

/// Shared implementation for select/reject filters.
/// `invert=false` → select (keep passing items), `invert=true` → reject (keep failing items)
/// A test that takes an ARGUMENT, applied to `value` as Jinja applies it.
/// The comparisons compare VALUES: `selectattr('id', 'equalto', 1)` keeps
/// the rows whose id is the integer 1, where comparing against the text
/// "1" kept none of them. `in` asks the argument whether it holds the
/// value, `sameas` is identity, `divisibleby` is an integer remainder.
/// Null with the exception set when the comparison raises (`gt` across
/// types) or when the test takes no argument.
fn argumentTestPasses(test_type: TestType, test_name: []const u8, value: *c.PyObject, arg_value: *c.PyObject) ?bool {
    const op: c_int = switch (test_type) {
        .eq => c.Py_EQ,
        .ne => c.Py_NE,
        .gt => c.Py_GT,
        .ge => c.Py_GE,
        .lt => c.Py_LT,
        .le => c.Py_LE,
        .in_ => {
            const found = c.PySequence_Contains(arg_value, value);
            return if (found < 0) null else found == 1;
        },
        .sameas => return value == arg_value,
        .divisibleby => {
            const rem = c.PyNumber_Remainder(value, arg_value) orelse return null;
            defer c.Py_DecRef(rem);
            const truth = c.PyObject_IsTrue(rem);
            return if (truth < 0) null else truth == 0;
        },
        else => {
            py.setTypeError("the test '{s}' takes no argument", .{test_name});
            return null;
        },
    };
    const cmp = c.PyObject_RichCompareBool(value, arg_value, op);
    return if (cmp < 0) null else cmp == 1;
}

fn applySelectReject(value: *c.PyObject, arg: ?[]const u8, invert: bool, context: ?*c.PyObject) ?*c.PyObject {
    // A test may take an ARGUMENT: `reject('equalto', 'code_interpreter')` is
    // how a template drops one entry from a list of builtin tools. Splitting
    // it out here is what makes the two-argument form work at all — treated as
    // one name it matched no test, every item failed, and the filter returned
    // an empty list where the reference returned the list minus one item.
    var raw = arg orelse "true"; // default: select truthy items
    var compare_to: ?[]const u8 = null;
    var compare_quoted = false;
    if (std.mem.findScalar(u8, raw, ',') != null) {
        var parts: [2][]const u8 = undefined;
        // bounded: one flag per part of the two-element parts array beside it, and
        // splitFilterArgsQuoted fills at most that many.
        var quoted: [2]bool = .{ false, false };
        if (splitFilterArgsQuoted(raw, &parts, &quoted) >= 2) {
            raw = parts[0];
            compare_to = parts[1];
            compare_quoted = quoted[1];
        }
    } else {
        raw = std.mem.trim(u8, raw, " '\"");
    }
    const test_name = raw;
    const test_type = TestType.fromName(test_name);

    // The argument, resolved ONCE to the value it spells. `in` keeps its own
    // reading below: a container the context does not hold has nothing in it.
    var arg_value: ?*c.PyObject = null;
    defer if (arg_value) |av| c.Py_DecRef(av);
    if (compare_to != null and test_type != .in_) {
        arg_value = filterArgValue(compare_to, compare_quoted, context);
        if (arg_value == null and c.PyErr_Occurred() != null) return filterRefused();
    }

    // `in` compares against a CONTAINER the template names rather than spells
    // out — `param_fields.keys() | reject("in", handled_keys)`. Resolving it
    // needs the context, which is why this filter takes one at all.
    var container: ?*c.PyObject = null;
    defer if (container) |ctr| c.Py_DecRef(ctr);
    if (test_type == .in_) {
        const wanted = compare_to orelse "";
        if (context) |ctx| container = resolveArgValue(wanted, ctx);
        if (container == null) {
            // No container to test against: nothing is in it, so `select`
            // keeps nothing and `reject` keeps everything.
            if (!invert) return c.PyList_New(0);
            c.Py_IncRef(value);
            return value;
        }
    }

    // ANY iterable, not only a list or a tuple. `param_fields.keys()` is a
    // `dict_keys` view, and returning it unchanged meant a template filtering
    // the keys it had already handled emitted every one of them a second time.
    // Materialising once is also what Jinja does — its `select`/`reject`
    // consume an iterator.
    var owned_seq: ?*c.PyObject = null;
    defer if (owned_seq) |seq| c.Py_DecRef(seq);
    const sequence = if (c.PyList_Check(value) != 0 or c.PyTuple_Check(value) != 0)
        value
    else blk: {
        const materialised = c.PySequence_List(value) orelse {
            return filterRefused();
        };
        owned_seq = materialised;
        break :blk materialised;
    };

    const result = c.PyList_New(0) orelse return null;
    const seq_len = c.PyObject_Length(sequence);
    var i: c.Py_ssize_t = 0;
    while (i < seq_len) : (i += 1) {
        const item = c.PySequence_GetItem(sequence, i) orelse continue;

        // Evaluate the test against this item
        var passes: bool = switch (test_type) {
            .defined => !isUndefinedValue(item),
            .undefined => isUndefinedValue(item),
            .none => item == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct)),
            .true_ => c.PyObject_IsTrue(item) == 1,
            .false_ => c.PyObject_IsTrue(item) == 0,
            .string => c.PyUnicode_Check(item) != 0,
            .number, .integer => c.PyLong_Check(item) != 0,
            .float_ => c.PyFloat_Check(item) != 0,
            .boolean => c.PyBool_Check(item) != 0,
            .callable => c.PyCallable_Check(item) != 0,
            .mapping => isMappingValue(item),
            .sequence => c.PySequence_Check(item) != 0,
            .odd => c.PyLong_Check(item) != 0 and @mod(c.PyLong_AsLong(item), 2) != 0,
            .even => c.PyLong_Check(item) != 0 and @mod(c.PyLong_AsLong(item), 2) == 0,
            .iterable => blk: {
                const it = c.PyObject_GetIter(item);
                const ok = it != null;
                if (it) |iter| c.Py_DecRef(iter);
                c.PyErr_Clear();
                break :blk ok;
            },
            .upper => blk: {
                const m = c.PyObject_CallMethodNoArgs(item, pynames.get(.isupper));
                const ok = m != null and c.PyObject_IsTrue(m) == 1;
                if (m) |mm| c.Py_DecRef(mm);
                break :blk ok;
            },
            .lower => blk: {
                const m = c.PyObject_CallMethodNoArgs(item, pynames.get(.islower));
                const ok = m != null and c.PyObject_IsTrue(m) == 1;
                if (m) |mm| c.Py_DecRef(mm);
                break :blk ok;
            },
            .in_ => blk: {
                const ctr = container orelse break :blk false;
                const found = c.PySequence_Contains(ctr, item);
                if (found < 0) {
                    c.PyErr_Clear();
                    break :blk false;
                }
                break :blk found == 1;
            },
            .eq, .ne, .gt, .ge, .lt, .le, .sameas, .divisibleby => blk: {
                // An argument the context does not hold compares as None.
                const wanted = arg_value orelse py.pyNone();
                break :blk argumentTestPasses(test_type, test_name, item, wanted) orelse {
                    c.Py_DecRef(item);
                    c.Py_DecRef(result);
                    return filterRefused();
                };
            },
            else => c.PyObject_IsTrue(item) == 1, // fallback: truthiness
        };

        if (invert) passes = !passes;

        if (passes) {
            _ = c.PyList_Append(result, item);
        }
        c.Py_DecRef(item);
    }
    return lazyFilterResult(result);
}

/// Hand a filtered sequence back the way the reference does: as something you
/// ITERATE, not something you index.
///
/// `select`, `reject`, `selectattr`, `rejectattr` and `map` all return
/// generators in Jinja, and a generator is TRUE whether or not it will yield
/// anything. So `{% if messages | selectattr('role', 'equalto', 'tool') %}` —
/// "are there any tool messages" — is true in the reference even when there
/// are none, and returning a list made it false: the template took the other
/// branch, and nothing about the output said why.
///
/// An iterator over the finished list reproduces every observable: always
/// truthy, iterable once, no length (`| length` raises there too), and `first`
/// and `list` work on it unchanged. It costs one small object per filter call.
///
/// What it deliberately does NOT reproduce is the repr. Printing the result
/// gives `<list_iterator object at 0x...>` here and `<generator object ...>`
/// there — both carry an address, so a template that prints one is not
/// byte-comparable against the reference in the first place, not even against
/// itself on a second run.
fn lazyFilterResult(list: *c.PyObject) ?*c.PyObject {
    const iterator = c.PyObject_GetIter(list);
    c.Py_DecRef(list);
    if (iterator == null) c.PyErr_Clear();
    return iterator;
}

/// The string methods the string filters call. Each is called by its interned,
/// pinned name from the one registry (`names.zig`) through
/// `PyObject_CallMethodNoArgs`: no per-render string, no bound method, and —
/// interned at module exec — no per-thread table to fill on first use.
const MethodName = enum { lower, upper, strip, title, capitalize };

fn methodName(which: MethodName) *c.PyObject {
    return switch (which) {
        .lower => pynames.get(.lower),
        .upper => pynames.get(.upper),
        .strip => pynames.get(.strip),
        .title => pynames.get(.title),
        .capitalize => pynames.get(.capitalize),
    };
}

/// `str.strip()` for an all-ASCII string, without resolving a method.
///
/// `| trim` is one of the most used filters in chat templates — six times in a
/// single corpus template — and every call resolved `strip` on the str type,
/// which takes a lock: `_PyObject_GetMethod` was 10,941 samples of an 8-thread
/// profile with the mutex beneath it.
///
/// Only for ASCII. Python strips Unicode whitespace, which for an all-ASCII
/// string is exactly ASCII whitespace, so the result is identical; anything
/// with a byte above 0x7F returns null and the real method runs. Whitespace
/// here is Python's `str.strip()` set: space, tab, newline, carriage return,
/// vertical tab, form feed.
fn stripAscii(value: *c.PyObject) ?*c.PyObject {
    if (c.PyUnicode_CheckExact(value) == 0) return null;
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(value, &len) orelse {
        c.PyErr_Clear();
        return null;
    };
    const bytes = ptr[0..@intCast(len)];
    var start: usize = 0;
    var end: usize = bytes.len;
    for (bytes) |ch| {
        if (ch >= 0x80) return null; // not ASCII: Python's rules differ
    }
    while (start < end and isAsciiSpace(bytes[start])) start += 1;
    while (end > start and isAsciiSpace(bytes[end - 1])) end -= 1;
    if (start == 0 and end == bytes.len) {
        // Nothing to strip: hand back the same object rather than a copy.
        c.Py_IncRef(value);
        return value;
    }
    return py.newString(bytes[start..end]);
}

/// `str.upper()` / `str.lower()` for an all-ASCII string, no method resolution.
///
/// Same reasoning and the same limit as `stripAscii`: ASCII case mapping is
/// one-to-one and matches Python exactly, while non-ASCII case folding does
/// not (a single character can change length, and locale-independent Unicode
/// rules apply), so anything above 0x7F declines and the real method runs.
fn recaseAscii(value: *c.PyObject, upper: bool) ?*c.PyObject {
    if (c.PyUnicode_CheckExact(value) == 0) return null;
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(value, &len) orelse {
        c.PyErr_Clear();
        return null;
    };
    const bytes = ptr[0..@intCast(len)];
    for (bytes) |ch| {
        if (ch >= 0x80) return null;
    }
    // Short strings dominate; a stack buffer keeps this allocation-free.
    // checked: the next two lines use this buffer only when bytes.len is at most its length,
    // and take a heap allocation sized from the input otherwise.
    var stack_buf: [256]u8 = undefined;
    const out = if (bytes.len <= stack_buf.len)
        stack_buf[0..bytes.len]
    else
        (allocator.alloc(u8, bytes.len) catch return null);
    defer if (bytes.len > stack_buf.len) allocator.free(out);
    for (bytes, 0..) |ch, i| {
        out[i] = if (upper) std.ascii.toUpper(ch) else std.ascii.toLower(ch);
    }
    return py.newString(out);
}

fn isAsciiSpace(ch: u8) bool {
    return ch == ' ' or ch == '\t' or ch == '\n' or ch == '\r' or
        ch == 0x0b or ch == 0x0c;
}

/// Call a no-argument string method, returning the value unchanged if the
/// object does not have it (a number reaching `| upper`, say).
fn callStringMethod(value: *c.PyObject, which: MethodName) ?*c.PyObject {
    const name = methodName(which);
    // COERCE FIRST, as Jinja's string filters do through `soft_str`.
    // `['a','B'] | upper` is `"['A', 'B']"` there — the repr, uppercased — not
    // the list handed back untouched. Returning the input unchanged made a
    // template printing a union type render `['string', 'number']` where the
    // reference rendered `['STRING', 'NUMBER']`, and the same silent
    // pass-through applies to every filter routed through here.
    const target = if (c.PyUnicode_Check(value) != 0) blk: {
        c.Py_IncRef(value);
        break :blk value;
    } else c.PyObject_Str(value) orelse {
        return filterRefused();
    };
    defer c.Py_DecRef(target);

    const result = c.PyObject_CallMethodNoArgs(target, name) orelse {
        return filterRefused();
    };
    return result;
}

/// `float.__round__`, resolved once for the process and pinned.
///
/// The round filter used to call `PyObject_CallMethod(value, "__round__", …)`
/// on every render. That builds a Python string from the C name, looks the
/// attribute up on the float type and materialises a bound method, and the
/// lookup is what made `{{ x|round(2) }}` the one construct in the engine's
/// scaling matrix that gets SLOWER as threads are added: 0.89x on eight
/// threads and 0.88x on twenty-four, against a machine control of 6.0x and a
/// bare loop at 6.2x. Eight threads sampled put 2,981 of 3,618 render samples
/// in `swtch_pri`, under `PyObject_GetAttrString` →
/// `PyObject_GenericGetAttr` → `_Py_brc_queue_object` → `_PyMutex_LockTimed`.
/// That is biased reference counting: the descriptor belongs to the thread
/// that created the interpreter, so every worker's decref of it is queued onto
/// that thread's queue behind one mutex, and the eight of them take turns.
///
/// Pinning the descriptor removes the reference counting entirely — an
/// immortal object is never counted — and holding it here removes the lookup
/// and the temporary string with it. The arithmetic is unchanged: this is the
/// same `float.__round__` CPython would have found, called with the same
/// argument, so `_Py_dg_dtoa`'s correctly-rounded decimal result and its
/// round-half-to-even tie-breaking are still what the filter returns.
///
/// A global rather than a `threadlocal`, because there is nothing per-thread
/// left to hold once the object is immortal: every thread reads the same
/// pointer out of the same read-only cache line. Two threads racing to resolve
/// it both get the canonical descriptor from the type — the compare-exchange
/// only decides which one publishes — and neither needs to release anything.
var round_float_descr: ?*c.PyObject = null;

fn roundDescriptor() ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, &round_float_descr, .acquire)) |d| return d;
    const float_type: *c.PyObject = @ptrCast(&c.PyFloat_Type);
    // attr-name: once: the descriptor is resolved a single time, pinned and published.
    const descr = c.PyObject_GetAttrString(float_type, "__round__") orelse {
        // A build whose float type has no `__round__` is not one this can
        // assert about; the caller falls back to the method call and the
        // filter behaves exactly as it did before.
        c.PyErr_Clear();
        return null;
    };
    lifetime.pin(descr);
    _ = @cmpxchgStrong(?*c.PyObject, &round_float_descr, null, descr, .acq_rel, .acquire);
    return descr;
}

/// The largest fraction-digit count this rounds without asking CPython.
///
/// Not a capacity — nothing here is sized from it. It is where the answer
/// stops being obviously the same one `float.__round__` gives: CPython stops
/// rounding at all somewhere above three hundred digits and returns the input,
/// and negative counts round to tens and hundreds and can overflow, so both
/// ends are left to it. A template asking for more than a hundred decimal
/// places of an f64 is asking for digits that do not exist.
const ROUND_NATIVE_MAX_DIGITS: c_long = 100;

/// `round(x, ndigits)` for a float, without the lock inside libc's printf.
///
/// Rounding a double to a decimal place is done by converting it to a decimal
/// string that is correctly rounded and converting that string back, because
/// no arithmetic on doubles can do it — and CPython's `float.__round__` does
/// exactly that. What makes it a scaling problem is how it reassembles the
/// string: `double_round` calls `PyOS_snprintf` with `"%s0%se%d"`, a format
/// with no floating-point conversion in it at all, and on macOS every libc
/// printf calls `localeconv_l`, which takes one process-wide
/// `os_unfair_lock`. Eight threads rendering `{{ x|round(2) }}` spent 1,768 of
/// 3,996 samples parked in `__ulock_wait2` underneath it, which is why the
/// filter still did not scale after its attribute lookup was removed.
///
/// So the two conversions are asked for directly. `PyOS_double_to_string` with
/// format code `f` runs the SAME `_Py_dg_dtoa` in the same mode 3 with the
/// same digit count, and lays the digits out positionally by hand — its only
/// `snprintf` is for an exponent, which this format code never emits.
/// `PyOS_string_to_double` is the correctly-rounded ASCII-only parse, the same
/// `_Py_dg_strtod`. The intermediate strings differ in spelling — `0.13`
/// against `013e-2` — and denote the same exact decimal number, so a
/// correctly-rounded parse of either yields the same double. The result is
/// therefore not an approximation of what CPython returns; it is the same
/// value computed by the same two routines with the locale lock left out.
///
/// Returns null when this cannot answer, and the caller asks CPython.
fn roundFloatNoLocale(x: f64, ndigits: c_long) ?*c.PyObject {
    if (ndigits < 0 or ndigits > ROUND_NATIVE_MAX_DIGITS) return null;
    // Infinities and NaNs round to themselves, and `PyOS_double_to_string`
    // spells them as words that would not parse back.
    if (!std.math.isFinite(x)) return c.PyFloat_FromDouble(x);
    // bounded: ROUND_NATIVE_MAX_DIGITS — the line above returns for anything
    // outside 0..100, so the c_long never exceeds what a c_int holds.
    const digits: c_int = @intCast(ndigits);
    const text = c.PyOS_double_to_string(x, 'f', digits, 0, null) orelse {
        return null;
    };
    defer c.PyMem_Free(text);
    const rounded = c.PyOS_string_to_double(text, null, null);
    if (rounded == -1.0 and c.PyErr_Occurred() != null) return null;
    return c.PyFloat_FromDouble(rounded);
}

/// A byte buffer being compacted in place: the text is `buf[0..w]` followed
/// by `buf[r..]`, and `w <= r` always, so bytes move only backwards.
const Compacting = struct {
    buf: []u8,
    w: usize,
    r: usize,

    fn len(self: *const Compacting) usize {
        return self.w + (self.buf.len - self.r);
    }

    fn at(self: *const Compacting, index: usize) u8 {
        return if (index < self.w) self.buf[index] else self.buf[self.r + (index - self.w)];
    }

    fn matchesAt(self: *const Compacting, index: usize, needle: []const u8) bool {
        if (index + needle.len > self.len()) return false;
        for (needle, 0..) |ch, i| {
            if (self.at(index + i) != ch) return false;
        }
        return true;
    }

    /// The first `needle` at or after `from`.
    fn find(self: *const Compacting, from: usize, needle: []const u8) ?usize {
        // The few starts that straddle the join between the two halves.
        var i = from;
        while (i < self.w) : (i += 1) {
            if (self.matchesAt(i, needle)) return i;
        }
        const tail_from = self.r + (i - self.w);
        const found = std.mem.findPos(u8, self.buf, tail_from, needle) orelse return null;
        return self.w + (found - self.r);
    }

    /// Remove text `[start, end)`, `start` at most `end`.
    fn remove(self: *Compacting, start: usize, end: usize) void {
        if (start < self.w) {
            // The removed span begins in the written half: that half ends
            // at `start`, and reading resumes past `end`.
            const end_phys = if (end <= self.w) end else self.r + (end - self.w);
            if (end_phys <= self.w) {
                // Entirely inside the written half.
                const moved = self.w - end_phys;
                std.mem.copyForwards(u8, self.buf[start..][0..moved], self.buf[end_phys..self.w]);
                self.w = start + moved;
            } else {
                self.w = start;
                self.r = end_phys;
            }
            return;
        }
        // Begins in the unread half: move the bytes before it down, then
        // skip it.
        const start_phys = self.r + (start - self.w);
        const moved = start_phys - self.r;
        std.mem.copyForwards(u8, self.buf[self.w..][0..moved], self.buf[self.r..start_phys]);
        self.w += moved;
        self.r = self.r + (end - start) + moved;
    }

    /// The whole text, compacted to the front of the buffer.
    fn finish(self: *Compacting) []u8 {
        const tail = self.buf.len - self.r;
        std.mem.copyForwards(u8, self.buf[self.w..][0..tail], self.buf[self.r..]);
        return self.buf[0 .. self.w + tail];
    }
};

/// `striptags`: the reference's `Markup(str(value)).striptags()`. Comments
/// are removed first — the leftmost `<!--` through the first `-->` after it,
/// again from where it was, until none is left whole — then tags, each `<`
/// through the next `>`; whitespace runs become one space and the ends are
/// trimmed; and entities are unescaped, so `&amp;` reads `&`.
///
/// It used to drop everything between a `<` and a `>` byte by byte, keep
/// every run of whitespace a tag had separated, and leave entities escaped,
/// so `<p>a &amp; b</p>\n<p>c</p>` read `a &amp; b\nc` where the reference
/// reads `a & b c`. A `<` with no `>` after it swallowed the rest of the text.
///
/// Linear in the text: a removal joins what is left on either side, and the
/// only new match that can make is one that straddles the join, which is
/// where the next search starts.
fn stripTags(value: *c.PyObject) ?*c.PyObject {
    const text = softStr(value) orelse return filterRefused();
    defer c.Py_DecRef(text);
    const source = utf8Of(text) orelse return null;
    const work = allocator.dupe(u8, source) catch return filterRefused();
    defer allocator.free(work);

    var doc = Compacting{ .buf = work, .w = 0, .r = 0 };
    var from: usize = 0;
    while (doc.find(from, "<!--")) |start| {
        const close = doc.find(start, "-->") orelse break;
        doc.remove(start, close + 3);
        from = start -| 3;
    }
    from = 0;
    while (doc.find(from, "<")) |start| {
        const close = doc.find(start, ">") orelse break;
        doc.remove(start, close + 1);
        from = start;
    }
    const stripped = doc.finish();

    // `" ".join(value.split())` — Python's own whitespace, which is more than
    // ASCII's.
    const plain = py.newString(stripped) orelse return filterRefused();
    defer c.Py_DecRef(plain);
    const words = c.PyUnicode_Split(plain, null, -1) orelse return filterRefused();
    defer c.Py_DecRef(words);
    const space = py.newString(" ") orelse return filterRefused();
    defer c.Py_DecRef(space);
    const collapsed = c.PyUnicode_Join(space, words) orelse return filterRefused();
    if (std.mem.findScalar(u8, stripped, '&') == null) return collapsed;
    defer c.Py_DecRef(collapsed);
    const unescape = pinnedModuleAttr(&html_unescape, "html", "unescape") orelse return filterRefused();
    return c.PyObject_CallOneArg(unescape, collapsed) orelse filterRefused();
}

/// The reference's `title` word boundary, `[-\s({\[<]+`, for ASCII: a
/// word starts after any of these.
fn isTitleBoundary(ch: u8) bool {
    return switch (ch) {
        '-', '(', '{', '[', '<', ' ', '\t', '\n', '\r', 0x0b, 0x0c, 0x1c, 0x1d, 0x1e, 0x1f => true,
        else => false,
    };
}

var title_split: ?*c.PyObject = null;

/// `title`: the reference splits on `([-\s({\[<]+)` and makes each piece's
/// first character upper case and the rest lower case. That is not
/// `str.title`, which this used: `str.title` starts a word after ANY
/// non-letter, so `they're` became `They'Re` and `hello2world` became
/// `Hello2World`, where the reference gives `They're` and `Hello2world`.
///
/// ASCII text is done here; anything else goes through the reference's own
/// pattern and Python's case mapping, which a byte loop cannot reproduce.
fn titleCase(value: *c.PyObject) ?*c.PyObject {
    const text = softStr(value) orelse return filterRefused();
    defer c.Py_DecRef(text);
    const bytes = utf8Of(text) orelse return null;
    const ascii = for (bytes) |ch| {
        if (ch >= 0x80) break false;
    } else true;
    if (ascii) {
        const out = allocator.alloc(u8, bytes.len) catch return filterRefused();
        defer allocator.free(out);
        var word_start = true;
        for (bytes, 0..) |ch, i| {
            if (isTitleBoundary(ch)) {
                out[i] = ch;
                word_start = true;
            } else {
                out[i] = if (word_start) std.ascii.toUpper(ch) else std.ascii.toLower(ch);
                word_start = false;
            }
        }
        return py.newString(out);
    }

    const split = blk: {
        if (@atomicLoad(?*c.PyObject, &title_split, .acquire)) |found| break :blk found;
        const re_compile_fn = pinnedModuleAttr(&re_compile, "re", "compile") orelse return filterRefused();
        const pattern_text = py.newString("([-\\s({\\[<]+)") orelse return filterRefused();
        defer c.Py_DecRef(pattern_text);
        const pattern = c.PyObject_CallOneArg(re_compile_fn, pattern_text) orelse return filterRefused();
        defer c.Py_DecRef(pattern);
        // attr-name: once: the bound split is resolved a single time, pinned and published.
        const method = c.PyObject_GetAttrString(pattern, "split") orelse return filterRefused();
        lifetime.pin(method);
        _ = @cmpxchgStrong(?*c.PyObject, &title_split, null, method, .acq_rel, .acquire);
        break :blk method;
    };
    const pieces = c.PyObject_CallOneArg(split, text) orelse return filterRefused();
    defer c.Py_DecRef(pieces);
    const count = c.PyList_Size(pieces);
    const cased = c.PyList_New(0) orelse return filterRefused();
    defer c.Py_DecRef(cased);
    var i: c.Py_ssize_t = 0;
    while (i < count) : (i += 1) {
        // local: `pieces` is the list the split call returned to this call alone.
        const piece = c.PyList_GetItem(pieces, i) orelse return filterRefused();
        const piece_len = c.PyUnicode_GetLength(piece);
        if (piece_len <= 0) continue;
        const head = c.PyUnicode_Substring(piece, 0, 1) orelse return filterRefused();
        defer c.Py_DecRef(head);
        const tail = c.PyUnicode_Substring(piece, 1, piece_len) orelse return filterRefused();
        defer c.Py_DecRef(tail);
        const upper = callStringMethod(head, .upper) orelse return null;
        defer c.Py_DecRef(upper);
        const lower = callStringMethod(tail, .lower) orelse return null;
        defer c.Py_DecRef(lower);
        const joined = c.PyUnicode_Concat(upper, lower) orelse return filterRefused();
        defer c.Py_DecRef(joined);
        if (c.PyList_Append(cased, joined) != 0) return filterRefused();
    }
    const empty = py.newString("") orelse return filterRefused();
    defer c.Py_DecRef(empty);
    return c.PyUnicode_Join(empty, cased) orelse filterRefused();
}

var re_compile: ?*c.PyObject = null;

fn applyNativeFilter(filter_id: i32, value: *c.PyObject, arg: ?[]const u8, arg_quoted: bool, context: ?*c.PyObject) ?*c.PyObject {
    switch (filter_id) {
        // Markup, as a VALUE. These used to hand their input back unchanged
        // and leave the work to the output's autoescape, which does nothing
        // when autoescape is off — so `{{ x|e }}` wrote `<script>` as it was.
        // A `{{ }}` tag's trailing chain tracks markup by position instead and
        // does not reach these; everything else — a filter inside an
        // expression, a `{% set %}`, a loop's iterable — gets a value that says
        // it is markup and carries that wherever it goes.
        FILTER_ESCAPE => return markupEscape(value),
        FILTER_FORCEESCAPE => return markupForceEscape(value),
        FILTER_SAFE => return markupSafe(value),
        FILTER_LOWER => {
            if (recaseAscii(value, false)) |recased| return recased;
            return callStringMethod(value, .lower);
        },
        FILTER_UPPER => {
            if (recaseAscii(value, true)) |recased| return recased;
            return callStringMethod(value, .upper);
        },
        FILTER_TITLE => return titleCase(value),
        FILTER_CAPITALIZE => return callStringMethod(value, .capitalize),
        FILTER_TRIM => {
            // Jinja's `trim` coerces first (soft_str), so `[...] | trim` is
            // the repr with its edges stripped, not a failure. Returning the
            // input unchanged for a non-string nulled the surrounding
            // concatenation, which silently dropped the entire message —
            // multimodal turns carry a LIST as their content and hit this on
            // every render.
            const target = if (c.PyUnicode_Check(value) != 0) blk: {
                c.Py_IncRef(value);
                break :blk value;
            } else c.PyObject_Str(value) orelse {
                return filterRefused();
            };
            defer c.Py_DecRef(target);
            if (stripAscii(target)) |stripped| return stripped;
            return callStringMethod(target, .strip);
        },
        FILTER_LENGTH => {
            const len = c.PyObject_Length(value);
            if (len >= 0) return py.newInt(len);
            // Something with no length. Jinja lets Python's TypeError through
            // — `none | length` raises `object of type 'NoneType' has no
            // len()` — and answering 0 instead is worse than either raising or
            // refusing: a template branching on `x | length > 0` takes the
            // empty path for a value that has no length at all, and renders a
            // prompt missing whatever that branch was guarding.
            abortRender();
            return null;
        },
        FILTER_DEFAULT => {
            // The one filter that asks whether its input is UNDEFINED, so the
            // one filter that has to recognise the undefined value. Everything
            // else can treat it as an ordinary object; this cannot, and while
            // undefined meant "a null that never got here" the question never
            // came up.
            if (isUndefinedValue(value)) {
                const raw = arg orelse return py.newString("");
                return defaultFallback(raw, arg_quoted, context orelse value);
            }
            // A DEFINED value wins even when it is falsy. `false | default(true)`
            // is false in Jinja and `0 | default(9)` is 0 — `default` fills in
            // for something UNDEFINED, which is handled before a value ever
            // reaches this filter. Substituting for anything falsy flipped a
            // template's `enable_thinking` back to true the moment a caller
            // set it to false, and then rendered the whole conversation with
            // reasoning that the caller had switched off.
            //
            // The second argument is the opt-in: `default(x, true)` asks for
            // falsy values to be substituted too, which is what it means.
            const substitute_falsy = blk: {
                const raw = arg orelse break :blk false;
                // A quoted argument is ONE string, commas and all.
                if (arg_quoted) break :blk false;
                if (std.mem.findScalar(u8, raw, ',') == null) break :blk false;
                var flag_parts: [2][]const u8 = undefined;
                if (splitFilterArgs(raw, &flag_parts) < 2) break :blk false;
                // The flag arrives as TEXT, and by more than one spelling: the
                // expression path serialises the argument back to a string on
                // its way here, so a literal `true` becomes "1". Testing for
                // the word alone silently ignored the flag on that route, which
                // is the one `{{ x | default('d', true) }}` actually takes.
                break :blk isTruthyArgText(std.mem.trim(u8, flag_parts[1], " "));
            };
            if (substitute_falsy and c.PyObject_IsTrue(value) != 1) {
                if (arg) |raw| {
                    const ctx = context orelse return py.newString(raw);
                    return defaultFallback(raw, arg_quoted, ctx);
                }
            }
            c.Py_IncRef(value);
            return value;
        },
        // A filter with NOTHING TO RETURN yields the undefined, which prints as
        // nothing — not None, which prints as the four characters "None". One
        // rule, and `first`, `last`, `min` and `max` all obey it: an empty
        // sequence has no first element and there is no other honest answer.
        // `random` is the reference's `random.choice(seq)`: an item at a
        // uniformly chosen index. A sequence with no items — the undefined
        // among them, which is iterable and empty — has nothing to choose, and
        // the reference answers with an undefined, which prints as nothing.
        // A value with no length (a number) is refused, as `choice` raises.
        FILTER_RANDOM => {
            const len = c.PyObject_Length(value);
            if (len < 0) return filterRefused();
            if (len == 0) return undefinedHinted("No random item, sequence was empty.", .{});
            // bounded: len is a positive Py_ssize_t, so it fits usize.
            const index = randomIndexBelow(@intCast(len)) orelse {
                py.setError("random: the operating system would not seed this thread", .{});
                return filterRefused();
            };
            // bounded: index is below len, a Py_ssize_t.
            return c.PySequence_GetItem(value, @intCast(index)) orelse filterRefused();
        },
        FILTER_FIRST => {
            // An undefined is ITERATED, as `next(iter(seq))` iterates it: a
            // strict one refuses, the others are empty.
            if (isUndefinedValue(value)) {
                const it = c.PyObject_GetIter(value) orelse return filterRefused();
                c.Py_DecRef(it);
                return undefinedHinted("No first item, sequence was empty.", .{});
            }
            const item = c.PySequence_GetItem(value, 0);
            if (item) |it| return it;
            c.PyErr_Clear();
            return undefinedHinted("No first item, sequence was empty.", .{});
        },
        FILTER_LAST => {
            const len = c.PyObject_Length(value);
            if (len < 0 and isUndefinedValue(value)) return filterRefused();
            if (len > 0) {
                const item = c.PySequence_GetItem(value, len - 1);
                if (item) |it| return it;
                c.PyErr_Clear();
            } else c.PyErr_Clear();
            return undefinedHinted("No last item, sequence was empty.", .{});
        },
        FILTER_JOIN => {
            // A QUOTED separator is the literal; a bare one is a NAME, and a
            // name that is not there contributes nothing. `xs | join(sep)`
            // with no `sep` in the context joined with the three characters
            // "sep", because the argument text was used as the separator
            // whatever it was meant to be.
            // Null only with an exception set (a strict undefined refusing to
            // be text): never handed to PyUnicode_Join, which reads a null
            // separator as a space.
            const sep = filterArgString(arg, arg_quoted, context) orelse return filterRefused();
            defer c.Py_DecRef(sep);
            // Materialised ONCE. `map(...)`/`select(...)` hand back an
            // iterator, and the direct join consumes it before it refuses a
            // non-string item: the fallback below then joined the EMPTY
            // remainder, so `rows | map(attribute='id') | join(',')` over
            // integer ids rendered nothing.
            const items = c.PySequence_List(value) orelse return filterRefused();
            defer c.Py_DecRef(items);
            // Under autoescape, markup on either side makes the join markup —
            // the reference's `do_join`: plain items and a plain separator are
            // escaped, markup is written as it stands. Joined as plain text
            // instead, the markup was escaped a second time on output.
            if (render_state.autoescape) {
                const markup_join = isMarkupValue(sep) or (anyMarkupItem(items) orelse return filterRefused());
                if (markup_join) return markupJoin(sep, items);
            }
            // Try direct join first (works for list of strings)
            const direct = c.PyUnicode_Join(sep, items);
            if (direct) |d| return d;
            c.PyErr_Clear();
            // Fallback: convert each item to string, then join
            const str_list = c.PyList_New(0) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(str_list);
            const iter = c.PyObject_GetIter(items) orelse return filterRefused();
            defer c.Py_DecRef(iter);
            while (c.PyIter_Next(iter)) |item| {
                const s = c.PyObject_Str(item) orelse item;
                _ = c.PyList_Append(str_list, s);
                if (s != item) c.Py_DecRef(s);
                c.Py_DecRef(item);
            }
            return c.PyUnicode_Join(sep, str_list) orelse {
                c.Py_IncRef(value);
                return value;
            };
        },
        // `int` and `float` absorb the failures Jinja absorbs and NO OTHERS.
        // `'abc' | int` is 0 there because a string that is not a number is a
        // ValueError and the filter has a documented default for it; an
        // undefined is a different refusal and travels. Clearing every error
        // alike turned "there is no such value" into the number 0, which then
        // looked like a real reading in a rendered prompt.
        FILTER_INT => {
            const result = c.PyNumber_Long(value);
            if (result) |r| return r;
            return numericFallback(py.newInt(0));
        },
        FILTER_FLOAT => {
            const result = c.PyNumber_Float(value);
            if (result) |r| return r;
            return numericFallback(c.PyFloat_FromDouble(0.0));
        },
        FILTER_STRING => {
            return c.PyObject_Str(value);
        },
        FILTER_REPLACE => {
            // `replace('old', 'new')`, and either argument may be a NAME
            // rather than a literal. The old hand-written scanner demanded a
            // quote as the first character and gave up otherwise, so
            // `s | replace('a', sep)` did nothing at all — silently, by
            // returning its input.
            const raw = arg orelse return filterRefused();
            var parts: [2][]const u8 = undefined;
            // bounded: one flag per part of the two-element parts array beside it, and
            // splitFilterArgsQuoted fills at most that many.
            var quoted: [2]bool = .{ false, false };
            if (splitFilterArgsQuoted(raw, &parts, &quoted) < 2) {
                return filterRefused();
            }
            const py_old = filterArgString(parts[0], quoted[0], context) orelse
                return filterRefused();
            defer c.Py_DecRef(py_old);
            const py_new = filterArgString(parts[1], quoted[1], context) orelse
                return filterRefused();
            defer c.Py_DecRef(py_new);
            const py_args = c.PyTuple_Pack(2, py_old, py_new) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(py_args);
            // COERCE, as Jinja's `replace` does through `soft_str`: it
            // replaces within the value's STRING form, so an undefined gives
            // "" and a number gives its digits. Reading `replace` off the
            // value itself refused anything that was not already a string.
            // Markup is replaced AS markup only under autoescape, where the
            // reference calls `Markup.replace` (escaping the replacement);
            // without it the reference replaces in `str(value)`, plain text.
            const as_markup = render_state.autoescape and c.PyUnicode_Check(value) != 0;
            const target = if (c.PyUnicode_CheckExact(value) != 0 or as_markup)
                py.incref(value)
            else
                (c.PyObject_Str(value) orelse return filterRefused());
            defer c.Py_DecRef(target);
            const method = c.PyObject_GetAttr(target, pynames.get(.replace)) orelse
                return filterRefused();
            defer c.Py_DecRef(method);
            const result = c.PyObject_CallObject(method, py_args);
            if (result == null) {
                return filterRefused();
            }
            return result;
        },
        FILTER_WORDCOUNT => {
            // The reference counts the runs of `\w` in `soft_str(value)`
            // (`len(_word_re.findall(...))`): `a-b` is two words and `--` is
            // none, which counting whitespace-separated tokens got wrong; a
            // debug undefined's description has one, and a strict one refuses
            // to be text.
            const text = softStr(value) orelse return filterRefused();
            defer c.Py_DecRef(text);
            var slen: c.Py_ssize_t = 0;
            const sptr = c.PyUnicode_AsUTF8AndSize(text, &slen) orelse return filterRefused();
            // checked: slen is what PyUnicode_AsUTF8AndSize reported for this string, a
            // non-negative length of memory CPython holds.
            const data = sptr[0..@intCast(slen)];
            var count: i64 = 0;
            var in_word = false;
            var i: usize = 0;
            while (i < data.len) {
                const at = urlizeCpAt(data, i);
                const word = urlizeIsWord(at.cp);
                if (word and !in_word) count += 1;
                in_word = word;
                i += at.len;
            }
            return py.newInt(count);
        },
        FILTER_ABS => {
            const result = c.PyNumber_Absolute(value);
            if (result) |r| return r;
            return filterRefused();
        },
        FILTER_ROUND => {
            // round(precision) — default 0
            const precision: c_long = if (arg) |a| std.fmt.parseInt(c_long, a, 10) catch 0 else 0;
            // An exact int is already rounded at any non-negative precision.
            // CPython's `int.__round__` returns the object itself in that
            // case, so `{{ n|round }}` needs no call and no argument object.
            // A negative precision rounds to tens or hundreds and a bool is a
            // subclass whose round yields a plain int, so neither takes this.
            if (precision >= 0 and c.PyLong_CheckExact(value) != 0) {
                return py.incref(value);
            }
            if (c.PyFloat_CheckExact(value) != 0) {
                if (roundFloatNoLocale(c.PyFloat_AS_DOUBLE(value), precision)) |r| {
                    return r;
                }
                c.PyErr_Clear();
            }
            const py_prec = c.PyLong_FromLong(precision);
            defer if (py_prec) |p| c.Py_DecRef(p);
            if (c.PyFloat_CheckExact(value) != 0) {
                if (roundDescriptor()) |descr| {
                    const argv = [_]?*c.PyObject{ value, py_prec };
                    if (py.PyObject_Vectorcall(descr, &argv, argv.len, null)) |r| {
                        return r;
                    }
                    return filterRefused();
                }
            }
            const prec_obj = py_prec orelse return filterRefused();
            const result = c.PyObject_CallMethodOneArg(value, pynames.get(.__round__), prec_obj);
            if (result) |r| return r;
            return filterRefused();
        },
        FILTER_SORT => {
            return applySort(value, arg);
        },
        FILTER_REVERSE => {
            const list_copy = c.PySequence_List(value) orelse {
                return filterRefused();
            };
            _ = c.PyList_Reverse(list_copy);
            return list_copy;
        },
        FILTER_UNIQUE => {
            const result = c.PyList_New(0) orelse {
                // On OOM return the input unchanged — but as a NEW ref, matching
                // every other error path in this filter (the caller owns the result).
                c.Py_IncRef(value);
                return value;
            };
            const seen = c.PySet_New(null) orelse {
                c.Py_DecRef(result);
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(seen);
            const iter = c.PyObject_GetIter(value) orelse {
                c.Py_DecRef(result);
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(iter);
            while (c.PyIter_Next(iter)) |item| {
                if (c.PySet_Contains(seen, item) == 0) {
                    _ = c.PySet_Add(seen, item);
                    _ = c.PyList_Append(result, item);
                }
                c.Py_DecRef(item);
            }
            return result;
        },
        FILTER_TOJSON => {
            // Keyword arguments: `tojson(indent=2)`, `tojson(ensure_ascii=False)`,
            // `tojson(sort_keys=True)`. Templates pass these to control the exact
            // bytes of an embedded tool schema, so ignoring them silently
            // produced valid-but-different JSON.
            const kwargs = buildTojsonKwargs(arg);
            defer if (kwargs) |kw| c.Py_DecRef(kw);

            {
                // bounded: the first 4 KB of the document; the writer grows to a heap
                // buffer sized from the value when the value is larger, which is what
                // heap_buf holds and freeGrown releases.
                var stack_buf: [4096]u8 = undefined;
                var heap_buf: ?[]u8 = null;
                defer if (heap_buf) |hb| json_writer.freeGrown(hb);
                var jbuf: []u8 = &stack_buf;
                var jpos: usize = 0;
                const written = json_writer.serializeForTemplate(value, &jbuf, &jpos, &heap_buf);
                // With no keyword arguments the writer's bytes are the answer; with
                // them, `json.dumps` formats a value the writer has accepted.
                if (written and kwargs == null) return tojsonText(jbuf[0..jpos]) orelse filterRefused();
                // A refusal the writer names — a non-str key, which would reach the
                // script as its text, bytes that are not UTF-8, a value with no
                // JSON form — stops the render. `json.dumps` would coerce the key
                // and write the bytes, and the kwargs path formats through it, so
                // the writer runs first on every call and its refusal is final.
                // (A UnicodeError is a ValueError, and it is the surrogate case below.)
                if (c.PyErr_ExceptionMatches(c.PyExc_UnicodeError) == 0 and
                    (c.PyErr_ExceptionMatches(c.PyExc_TypeError) != 0 or c.PyErr_ExceptionMatches(c.PyExc_ValueError) != 0))
                {
                    return filterRefused();
                }
                // Anything else the writer stopped on — a lone surrogate no UTF-8
                // encoder will take (json.dumps escapes it, which reads back
                // exactly), a structure deeper than it walks — goes to `json.dumps`,
                // the call this filter used to make.
                c.PyErr_Clear();
            }

            const dumps = json_writer.jsonDumpsCallable() orelse {
                c.Py_IncRef(value);
                return value;
            };
            // The tuple could not be made (a MemoryError): the render fails,
            // rather than writing the value unserialised where JSON belongs.
            const args_tuple = c.PyTuple_Pack(1, value) orelse return filterRefused();
            defer c.Py_DecRef(args_tuple);
            const dumped = (if (kwargs) |kw|
                c.PyObject_Call(dumps, args_tuple, kw)
            else
                c.PyObject_CallObject(dumps, args_tuple)) orelse {
                return filterRefused();
            };
            defer c.Py_DecRef(dumped);
            if (!render_state.autoescape) {
                c.Py_IncRef(dumped);
                return dumped;
            }
            // Under autoescape the JSON is escaped or the render fails: the
            // text `json.dumps` returned, handed on UNescaped because its
            // UTF-8 or the escaped copy could not be made, would put a raw
            // `</script>` into a page that asked for protection from it.
            var json_len: c.Py_ssize_t = 0;
            const json_ptr = c.PyUnicode_AsUTF8AndSize(dumped, &json_len) orelse return filterRefused();
            return tojsonText(json_ptr[0..@intCast(json_len)]) orelse filterRefused();
        },
        FILTER_LIST => {
            return c.PySequence_List(value) orelse {
                return filterRefused();
            };
        },
        FILTER_BOOL => {
            return if (c.PyObject_IsTrue(value) == 1) py.pyTrue() else py.pyFalse();
        },
        FILTER_SUM => {
            const builtin = c.PyEval_GetBuiltins() orelse {
                c.Py_IncRef(value);
                return value;
            };
            // Strong: the builtins dict is shared by every thread and can be
            // rebound (`builtins.sum = ...`) while the call below runs.
            const sum_fn = dictGetOwned(builtin, pynames.get(.sum)) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(sum_fn);
            const args_tuple = c.PyTuple_Pack(1, value) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(args_tuple);
            return c.PyObject_CallObject(sum_fn, args_tuple) orelse {
                if (isUndefinedValue(value)) return filterRefused();
                c.PyErr_Clear();
                return py.newInt(0);
            };
        },
        FILTER_MIN => {
            const builtin = c.PyEval_GetBuiltins() orelse {
                c.Py_IncRef(value);
                return value;
            };
            // Strong, as for `sum`: the builtins dict is shared and rebindable.
            const fn_obj = dictGetOwned(builtin, pynames.get(.min)) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(fn_obj);
            const at = c.PyTuple_Pack(1, value) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(at);
            return c.PyObject_CallObject(fn_obj, at) orelse {
                // An EMPTY sequence has no minimum, and the same rule as
                // `first` applies: the answer is the undefined, not an
                // exception. Anything else the builtin refuses still
                // propagates.
                if (c.PyErr_ExceptionMatches(c.PyExc_ValueError) != 0) {
                    c.PyErr_Clear();
                    return undefinedHinted("No aggregated item, sequence was empty.", .{});
                }
                return filterRefused();
            };
        },
        FILTER_MAX => {
            const builtin = c.PyEval_GetBuiltins() orelse {
                c.Py_IncRef(value);
                return value;
            };
            // Strong, as for `sum`: the builtins dict is shared and rebindable.
            const fn_obj = dictGetOwned(builtin, pynames.get(.max)) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(fn_obj);
            const at = c.PyTuple_Pack(1, value) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(at);
            return c.PyObject_CallObject(fn_obj, at) orelse {
                // An EMPTY sequence has no minimum, and the same rule as
                // `first` applies: the answer is the undefined, not an
                // exception. Anything else the builtin refuses still
                // propagates.
                if (c.PyErr_ExceptionMatches(c.PyExc_ValueError) != 0) {
                    c.PyErr_Clear();
                    return undefinedHinted("No aggregated item, sequence was empty.", .{});
                }
                return filterRefused();
            };
        },
        FILTER_DICTSORT => {
            // sorted(dict.items())
            const items_method = c.PyObject_GetAttr(value, pynames.get(.items)) orelse {
                return filterRefused();
            };
            defer c.Py_DecRef(items_method);
            const items = c.PyObject_CallNoArgs(items_method) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(items);
            const sorted_list = c.PySequence_List(items) orelse {
                c.Py_IncRef(value);
                return value;
            };
            _ = c.PyList_Sort(sorted_list);
            return sorted_list;
        },
        FILTER_ITEMS => {
            // An UNDEFINED yields nothing, and does not raise. The reference
            // returns early from its generator for an undefined and refuses
            // only a value that is present and not a mapping — so
            // `json_spec.properties | items` over a schema that has no
            // `properties` renders an empty parameter list, which is what a
            // tool declared with `input_schema` instead of `parameters` has.
            if (isUndefinedValue(value)) return c.PyList_New(0);
            // `items` REFUSES a non-mapping. Handing the input back unchanged
            // instead let `{% for k, v in tool_call.arguments | items %}`
            // iterate the CHARACTERS of an arguments string, where the
            // reference raises `Can only get item pairs from a mapping` — a
            // template that rejects the string form of tool arguments looked
            // like it accepted them, and rendered a prompt out of letters.
            if (!isMappingValue(value)) {
                py.setError("TypeError: Can only get item pairs from a mapping.", .{});
                abortRender();
                return null;
            }
            const items_method = c.PyObject_GetAttr(value, pynames.get(.items)) orelse {
                c.PyErr_Clear();
                py.setError("TypeError: Can only get item pairs from a mapping.", .{});
                abortRender();
                return null;
            };
            defer c.Py_DecRef(items_method);
            const result = c.PyObject_CallNoArgs(items_method) orelse {
                c.PyErr_Clear();
                py.setError("TypeError: Can only get item pairs from a mapping.", .{});
                abortRender();
                return null;
            };
            // Convert to list for iteration
            const list_result = c.PySequence_List(result) orelse {
                return result;
            };
            c.Py_DecRef(result);
            return list_result;
        },
        FILTER_COUNT => {
            // Alias for length
            const len = c.PyObject_Length(value);
            return py.newInt(if (len >= 0) len else 0);
        },
        FILTER_STRIPTAGS => return stripTags(value),
        FILTER_URLENCODE => {
            // The reference joins an iterable's pairs: an undefined is an
            // empty one (a strict one refuses to iterate).
            if (isUndefinedValue(value)) {
                const it = c.PyObject_GetIter(value) orelse return filterRefused();
                c.Py_DecRef(it);
                return py.newString("");
            }
            // SIMD-accelerated URL encoding
            if (c.PyUnicode_Check(value) == 0) {
                c.Py_IncRef(value);
                return value;
            }
            const stext = softStr(value) orelse return filterRefused();
            defer c.Py_DecRef(stext);
            var slen: c.Py_ssize_t = 0;
            const sptr = c.PyUnicode_AsUTF8AndSize(stext, &slen) orelse
                return filterRefused();
            const data = sptr[0..@intCast(slen)];

            // Use native SIMD url_encode from string_ops if available
            var buf: std.ArrayList(u8) = .empty;
            defer buf.deinit(allocator);
            // Three bytes out per byte in at most, reserved once: past this
            // the loop writes into capacity it already holds. A reservation
            // that cannot be made fails the render — never an encoding with
            // characters left out.
            const out_len = std.math.mul(usize, data.len, 3) catch return filterNoMemory();
            buf.ensureTotalCapacity(allocator, out_len) catch return filterNoMemory();

            const hex = "0123456789ABCDEF";
            for (data) |ch| {
                if ((ch >= 'A' and ch <= 'Z') or (ch >= 'a' and ch <= 'z') or
                    (ch >= '0' and ch <= '9') or ch == '-' or ch == '_' or ch == '.' or ch == '~')
                {
                    buf.appendAssumeCapacity(ch);
                } else {
                    buf.appendSliceAssumeCapacity(&.{ '%', hex[ch >> 4], hex[ch & 0x0F] });
                }
            }
            return py.newString(buf.items);
        },
        FILTER_GROUPBY => {
            // {{ users|groupby('role') }} → list of (grouper, list) Namespace objects
            const attr_name = arg orelse {
                c.Py_IncRef(value);
                return value;
            };
            // Anything else is MATERIALISED first rather than handed back: an
            // undefined groups into no groups, which is an empty list, and
            // returning the input meant the filter silently did nothing.
            const seq = if (c.PyList_Check(value) != 0 or c.PyTuple_Check(value) != 0)
                py.incref(value)
            else
                (c.PySequence_List(value) orelse return filterRefused());
            defer c.Py_DecRef(seq);
            // Build groups: dict[key] → list of items, in the order the keys
            // were first seen. A plain dict, not `collections.OrderedDict`:
            // a dict has preserved insertion order since 3.7, which is the
            // only property this filter ever wanted from the ordered one, and
            // it is built by a C call that touches nothing shared.
            const groups = c.PyDict_New() orelse {
                return filterRefused();
            };
            defer c.Py_DecRef(groups);

            const attr_z = allocator.dupeSentinel(u8, attr_name, 0) catch {
                c.Py_IncRef(value);
                return value;
            };
            defer allocator.free(attr_z);

            // groupby('attr') resolves `attr` on each item via getattr — in sandbox
            // mode block dangerous names (e.g. `|groupby('__globals__')`) so this
            // filter can't be used to escape the untrusted-template sandbox.
            if (isSandboxBlocked(attr_name)) {
                c.Py_IncRef(value);
                return value;
            }

            // Walk the MATERIALISED sequence, not the original. A mapping is
            // not indexable, so `PySequence_GetItem` failed on every item of
            // one — and failed silently, because the loop moved on without
            // clearing. The filter then returned a value with an exception
            // still set and CPython reported `SystemError: <built-in method
            // items> returned a result with an error set`, which names the
            // wrong function entirely and comes from a template doing nothing
            // stranger than grouping a dictionary.
            const seq_len = c.PyObject_Length(seq);
            var si: c.Py_ssize_t = 0;
            while (si < seq_len) : (si += 1) {
                const item = c.PySequence_GetItem(seq, si) orelse {
                    c.PyErr_Clear();
                    continue;
                };
                // Get attribute value (try dict key first, then attr)
                var key_val: ?*c.PyObject = null;
                if (py.isAnyDict(item)) {
                    key_val = dictGetName(item, attr_z);
                }
                if (key_val == null) {
                    key_val = if (cachedName(attr_z)) |nm| c.PyObject_GetAttr(item, nm) else null;
                    if (key_val == null) c.PyErr_Clear();
                }
                const kv = key_val orelse py.pyNone();
                const kv_owned = key_val != null;
                defer if (kv_owned) c.Py_DecRef(kv);

                // Get or create list for this key. `PyDict_GetItemWithError`
                // borrows, so nothing is released here on the hit path; the
                // miss path owns the list it creates until the dict takes it.
                // local: `groups` is the dict this filter application created; the hit is
                // appended to before anything else runs.
                var group_list: ?*c.PyObject = c.PyDict_GetItemWithError(groups, kv);
                var owns_list = false;
                if (group_list == null) {
                    // A key the dict cannot hash reports an error; a key that
                    // is simply absent does not. Either way the answer is a
                    // new group, and the SetItem below refuses the unhashable
                    // one the same way the mapping protocol did.
                    if (c.PyErr_Occurred() != null) c.PyErr_Clear();
                    group_list = c.PyList_New(0);
                    owns_list = true;
                    if (group_list) |gl| {
                        if (c.PyDict_SetItem(groups, kv, gl) != 0) c.PyErr_Clear();
                    }
                }
                if (group_list) |gl| {
                    _ = c.PyList_Append(gl, item);
                    if (owns_list) c.Py_DecRef(gl);
                }
                c.Py_DecRef(item);
            }

            // Convert to list of Namespace-like objects with .grouper and .list
            const result_list = c.PyList_New(0) orelse {
                c.Py_IncRef(value);
                return value;
            };
            // Walked with `PyDict_Next` rather than through `items()`. The
            // method call resolved the descriptor on the type per application
            // and built a view object and an iterator to throw both away; the
            // walk reads the dict's own storage in insertion order, which is
            // the order the groups were created in and the order the filter
            // promises.
            var gpos: c.Py_ssize_t = 0;
            var grouper: ?*c.PyObject = null;
            var group_items: ?*c.PyObject = null;
            // local: `groups` is this application's own dict, and the body runs no
            // Python (fixed-key sets into a fresh dict, a list append).
            while (c.PyDict_Next(groups, &gpos, &grouper, &group_items) != 0) {
                // Create a dict with grouper and list keys (Jinja2 returns namedtuple-like)
                const group_obj = c.PyDict_New() orelse continue;
                dictSetName(group_obj, "grouper", grouper.?);
                dictSetName(group_obj, "list", group_items.?);
                _ = c.PyList_Append(result_list, group_obj);
                c.Py_DecRef(group_obj);
            }
            return result_list;
        },
        FILTER_SELECT => {
            // {{ items|select('defined') }} → keep items that pass the test
            return applySelectReject(value, arg, false, context);
        },
        FILTER_REJECT => {
            // {{ items|reject('none') }} → keep items that FAIL the test
            return applySelectReject(value, arg, true, context);
        },
        FILTER_SELECTATTR => {
            return applySelectRejectAttr(value, arg, false, context);
        },
        FILTER_REJECTATTR => {
            return applySelectRejectAttr(value, arg, true, context);
        },
        FILTER_FORMAT => {
            // `"%s" | format(a, b)` is Python's `%` operator, nothing more.
            // Passing the value through left the literal `%s` in the output —
            // a template building a tool-call argument list rendered
            // `get_current_weather(location=%s, unit=%s)` into the prompt.
            const raw = arg orelse {
                c.Py_IncRef(value);
                return value;
            };
            // A single QUOTED argument is one string, whatever is inside it.
            // The quotes are stripped at parse time and `arg_quoted` is what
            // remembers they were there, so re-deriving quotedness from the
            // stripped text cannot recover it: `format("hello world")` arrived
            // as the bare words `hello world`, which then split on nothing,
            // resolved as a variable of that name, and rendered as empty.
            if (arg_quoted) {
                const one = c.PyTuple_New(1) orelse {
                    c.Py_IncRef(value);
                    return value;
                };
                defer c.Py_DecRef(one);
                const item = py.newString(raw) orelse {
                    c.Py_IncRef(value);
                    return value;
                };
                _ = c.PyTuple_SetItem(one, 0, item); // steals
                return c.PyUnicode_Format(value, one) orelse filterRefused();
            }
            var parts: [8][]const u8 = undefined;
            // The splitter strips the quotes off each part, and
            // `resolveArgValue` uses quotes to tell a string from a name, so
            // the flags have to be carried across rather than re-derived.
            // bounded: one flag per part of the eight-element parts array above, and
            // splitFilterArgsQuoted fills at most that many.
            var quoted: [8]bool = @splat(false);
            const n = splitFilterArgsQuoted(raw, &parts, &quoted);
            if (n == 0) {
                c.Py_IncRef(value);
                return value;
            }
            const ctx = context orelse {
                c.Py_IncRef(value);
                return value;
            };
            // checked: n is what splitFilterArgsQuoted reported, at most the eight parts the
            // array above holds.
            const tuple = c.PyTuple_New(@intCast(n)) orelse {
                c.Py_IncRef(value);
                return value;
            };
            defer c.Py_DecRef(tuple);
            var i: usize = 0;
            while (i < n) : (i += 1) {
                // Each argument is an expression in its own right; a bare
                // literal, a name, or a path. `resolveArgValue` is the same
                // resolver every other argument site uses.
                // An argument that does not resolve is the UNDEFINED, which `%s`
                // formats as nothing. None formats as the four characters
                // "None", which reads like real content.
                const item = (if (quoted[i])
                    py.newString(parts[i])
                else
                    resolveArgValue(parts[i], ctx)) orelse
                    (undefinedMarker() orelse py.pyNone());
                // checked: i runs below n, which is the size the tuple was just created with.
                _ = c.PyTuple_SetItem(tuple, @intCast(i), item); // bounded: i indexes the tuple sized from this same args slice (steals)
            }
            const formatted = c.PyUnicode_Format(value, tuple) orelse {
                // A mismatched specifier is the template's error, not ours;
                // clearing keeps it out of the next unrelated C-API call.
                return filterRefused();
            };
            return formatted;
        },
        FILTER_SLICE => {
            // `items | slice(n)` splits a sequence into N slices, for laying a
            // list out in columns. The first `length % n` slices take one
            // extra item, and an empty sequence still yields n empty slices —
            // a template renders one block per slice and expects n of them.
            // A second argument fills the short slices.
            const raw = arg orelse return filterRefused();
            var parts: [2][]const u8 = undefined;
            // bounded: one flag per part of the two-element parts array above.
            var quoted: [2]bool = .{ false, false };
            const argc = splitFilterArgsQuoted(raw, &parts, &quoted);
            if (argc == 0) return filterRefused();
            const slices = std.fmt.parseInt(usize, std.mem.trim(u8, parts[0], " \t"), 10) catch
                return filterRefused();
            if (slices == 0) return filterRefused();
            _ = renderWidth(slices, "slice") orelse return filterRefused();

            const seq = c.PySequence_List(value) orelse return filterRefused();
            defer c.Py_DecRef(seq);
            // checked: seq came from PySequence_List on the line above, which either produced a
            // list or returned null - and a list's size is non-negative.
            const length: usize = @intCast(c.PyList_Size(seq));
            const per_slice = length / slices;
            const with_extra = length % slices;

            const fill: ?*c.PyObject = if (argc > 1)
                (filterArgString(parts[1], quoted[1], context) orelse return filterRefused())
            else
                null;
            defer if (fill) |f| c.Py_DecRef(f);

            const out_list = c.PyList_New(0) orelse return filterRefused();
            var offset: usize = 0;
            var n: usize = 0;
            while (n < slices) : (n += 1) {
                const start = offset + n * per_slice;
                if (n < with_extra) offset += 1;
                const end = offset + (n + 1) * per_slice;
                const chunk = c.PyList_GetSlice(seq, @intCast(start), @intCast(@min(end, length))) orelse {
                    c.Py_DecRef(out_list);
                    return filterRefused();
                };
                if (fill) |f| {
                    if (n >= with_extra) _ = c.PyList_Append(chunk, f);
                }
                _ = c.PyList_Append(out_list, chunk);
                c.Py_DecRef(chunk);
            }
            return out_list;
        },
        FILTER_ATTR => {
            // `attr('name')` reads an attribute and has exactly two outcomes:
            // the attribute, or an undefined when there is none. It never
            // yields its input.
            const name = arg orelse return filterRefused();
            // By the interned name `cachedName` keeps: a name built from a C
            // string per call misses the type attribute cache.
            const name_obj = cachedName(name) orelse return filterRefused();
            if (c.PyObject_GetAttr(value, name_obj)) |attr_val| return attr_val;
            // A MISSING attribute is an undefined, not a refusal — that is the
            // documented difference between `foo|attr("bar")` and `foo.bar`.
            // Anything else the lookup raises still travels, which is why this
            // still refuses for an undefined receiver: its attribute access
            // raises something that is not an AttributeError.
            if (c.PyErr_ExceptionMatches(c.PyExc_AttributeError) != 0) {
                c.PyErr_Clear();
                return undefinedMarker();
            }
            return filterRefused();
        },
        FILTER_PPRINT => {
            // The REPR, which is the whole point of pprint — a value's str()
            // is what plain interpolation already gives.
            return c.PyObject_Repr(value) orelse filterRefused();
        },
        else => {
            c.Py_IncRef(value);
            return value;
        },
    }
}

// ── Python C API entry points ────────────────────────────────────────────────

/// _template_compile(source_str, path_str) → PyCapsule(CompiledTemplate*)
/// _template_set_undefined_mode(mode_int) — set undefined variable behavior
/// 0 = silent (default), 1 = strict (raise error), 2 = debug (show name)
/// Module cleanup — release all threadlocal Python object references.
/// Called from m_free at interpreter shutdown to prevent dangling pointer access.
pub fn module_cleanup() void {
    if (template_loader) |loader| {
        c.Py_DecRef(loader);
        template_loader = null;
    }
}

/// _template_set_safety_limits(max_string_len, max_array_count, max_expr_depth,
///                             max_include_depth, max_include_expansion)
/// Pass 0 (or a negative number) for any value to reset it to its default.
pub fn py_template_set_safety_limits(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var max_str: c_int = 0;
    var max_arr: c_int = 0;
    var max_dep: c_int = 0;
    var max_inc_depth: c_int = 0;
    var max_inc_bytes: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "iiiin", &max_str, &max_arr, &max_dep, &max_inc_depth, &max_inc_bytes) == 0) return null;
    const defaults: SafetyLimits = .{};
    render_state.limits = .{
        .max_string_len = if (max_str > 0) @intCast(max_str) else defaults.max_string_len,
        .max_array_count = if (max_arr > 0) @intCast(max_arr) else defaults.max_array_count,
        .max_expr_depth = if (max_dep > 0) @intCast(max_dep) else defaults.max_expr_depth,
        .max_include_depth = if (max_inc_depth > 0) @intCast(max_inc_depth) else defaults.max_include_depth,
        .max_include_expansion = if (max_inc_bytes > 0) @intCast(max_inc_bytes) else defaults.max_include_expansion,
    };
    return py.pyNone();
}

/// _template_set_sandbox(enabled) — enable/disable sandbox mode
pub fn py_template_set_sandbox(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var enabled: c_int = 0;
    if (c.PyArg_ParseTuple(args, "i", &enabled) == 0) return null;
    render_state.sandbox = enabled != 0;
    return py.pyNone();
}

/// _template_set_block_trimming(trim_blocks, lstrip_blocks) — Jinja's
/// whitespace-control environment options, for the CURRENT THREAD.
///
/// trim_blocks   swallow the single newline right after a block tag
/// lstrip_blocks strip inline whitespace from a line start up to a block tag
///
/// Both default off. HuggingFace renders chat templates with both on, so
/// matching its byte output requires them; enabling them by default would
/// change the whitespace of every existing template, hence opt-in.
///
/// These affect COMPILATION, so a template already in the compiled cache keeps
/// whatever setting it was compiled under — call this before rendering.
pub fn py_template_set_block_trimming(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var trim: c_int = 0;
    var lstrip: c_int = 0;
    if (c.PyArg_ParseTuple(args, "ii", &trim, &lstrip) == 0) return null;
    trim_blocks_enabled = trim != 0;
    lstrip_blocks_enabled = lstrip != 0;
    return py.pyNone();
}

/// _template_set_autoescape(enabled) — set the engine-level autoescape default.
///
/// Sets the base autoescape state for the CURRENT THREAD (like the other
/// per-thread render-config setters). Inline {% autoescape true/false %}
/// blocks still override this within their scope and restore this base value
/// afterward, so a `TemplateEngine(autoescape=False)` default is honored while
/// per-block overrides keep working. Pass 1 to escape by default, 0 to disable.
pub fn py_template_set_autoescape(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var enabled: c_int = 0;
    if (c.PyArg_ParseTuple(args, "i", &enabled) == 0) return null;
    render_state.autoescape = enabled != 0;
    return py.pyNone();
}

/// _template_set_i18n_callback(callback_or_none)
/// Set the translation function for {% trans %} blocks.
/// Pass None to disable translation (renders raw key).
pub fn py_template_set_i18n_callback(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var callback: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &callback) == 0) return null;
    // Release previous callback
    if (render_state.i18n) |prev| c.Py_DecRef(prev);
    // Set new callback (or clear if None)
    if (callback) |cb| {
        if (py.isNone(cb)) {
            render_state.i18n = null;
        } else {
            c.Py_IncRef(cb);
            render_state.i18n = cb;
        }
    } else {
        render_state.i18n = null;
    }
    return py.pyNone();
}

/// _template_set_delimiters(block_start, block_end, var_start, var_end, comment_start, comment_end)
/// Pass empty string to reset to defaults.
pub fn py_template_set_delimiters(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var bs_ptr: [*c]const u8 = null;
    var bs_len: c.Py_ssize_t = 0;
    var be_ptr: [*c]const u8 = null;
    var be_len: c.Py_ssize_t = 0;
    var vs_ptr: [*c]const u8 = null;
    var vs_len: c.Py_ssize_t = 0;
    var ve_ptr: [*c]const u8 = null;
    var ve_len: c.Py_ssize_t = 0;
    var cs_ptr: [*c]const u8 = null;
    var cs_len: c.Py_ssize_t = 0;
    var ce_ptr: [*c]const u8 = null;
    var ce_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#s#s#s#s#s#", &bs_ptr, &bs_len, &be_ptr, &be_len, &vs_ptr, &vs_len, &ve_ptr, &ve_len, &cs_ptr, &cs_len, &ce_ptr, &ce_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative.
    const bs = bs_ptr[0..@intCast(bs_len)];
    if (bs.len == 0) {
        custom_delimiters = null; // reset to defaults
    } else {
        custom_delimiters = .{
            .block_start = allocator.dupe(u8, bs) catch return py.pyNone(),
            // checked: the pointer and the length came together out of one PyArg_ParseTuple
            // conversion, which fails the call rather than returning a pointer that does not
            // cover its length; a Py_ssize_t length is non-negative.
            .block_end = allocator.dupe(u8, be_ptr[0..@intCast(be_len)]) catch return py.pyNone(),
            // checked: the pointer and the length came together out of one PyArg_ParseTuple
            // conversion, which fails the call rather than returning a pointer that does not
            // cover its length; a Py_ssize_t length is non-negative.
            .var_start = allocator.dupe(u8, vs_ptr[0..@intCast(vs_len)]) catch return py.pyNone(),
            // checked: the pointer and the length came together out of one PyArg_ParseTuple
            // conversion, which fails the call rather than returning a pointer that does not
            // cover its length; a Py_ssize_t length is non-negative.
            .var_end = allocator.dupe(u8, ve_ptr[0..@intCast(ve_len)]) catch return py.pyNone(),
            // checked: the pointer and the length came together out of one PyArg_ParseTuple
            // conversion, which fails the call rather than returning a pointer that does not
            // cover its length; a Py_ssize_t length is non-negative.
            .comment_start = allocator.dupe(u8, cs_ptr[0..@intCast(cs_len)]) catch return py.pyNone(),
            // checked: the pointer and the length came together out of one PyArg_ParseTuple
            // conversion, which fails the call rather than returning a pointer that does not
            // cover its length; a Py_ssize_t length is non-negative.
            .comment_end = allocator.dupe(u8, ce_ptr[0..@intCast(ce_len)]) catch return py.pyNone(),
        };
    }
    return py.pyNone();
}

pub fn py_template_set_undefined_mode(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var mode_val: c_int = 0;
    if (c.PyArg_ParseTuple(args, "i", &mode_val) == 0) return null;
    render_state.undefined_mode = switch (mode_val) {
        1 => .strict,
        2 => .debug,
        else => .silent,
    };
    return py.pyNone();
}

pub fn py_template_compile(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var source_ptr: [*c]const u8 = null;
    var source_len: c.Py_ssize_t = 0;
    var path_ptr: [*c]const u8 = null;
    var path_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#s#", &source_ptr, &source_len, &path_ptr, &path_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative.
    const source = source_ptr[0..@intCast(source_len)];
    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative.
    const path = path_ptr[0..@intCast(path_len)];

    const tmpl = compile(source, path) catch |err| {
        // A refusal that set its own message keeps it. Otherwise the error
        // is named — "failed to compile" alone told the author nothing about
        // which limit or which part of the template.
        if (c.PyErr_Occurred() == null) {
            switch (err) {
                error.TooDeeplyNested => py.setError(
                    "TemplateSyntaxError: \"{s}\" nests block tags deeper than {d} or an expression deeper than {d}",
                    .{ path, MAX_PARSE_DEPTH, MAX_EXPR_DEPTH },
                ),
                else => py.setError("TemplateSyntaxError: \"{s}\" does not compile: {s}", .{ path, @errorName(err) }),
            }
        }
        return null;
    };

    return newTemplateCapsule(tmpl);
}

/// Wrap a compiled template in a capsule threads can share without contending.
///
/// One function rather than three call sites so compile, extends and the
/// bytecode-cache path cannot drift apart in how they publish a template.
///
/// The deferred-refcount call is the difference between a template scaling and
/// not. A server compiles once and renders from every thread, so the capsule
/// is one object whose refcount every render touches — a single cache line
/// bounced between cores. The cost is per CALL, so it disappears behind a
/// large render and dominates a small one. Measured on 8 threads, aggregate
/// throughput against a single thread:
///
///     output bytes   shared capsule   private capsule per thread
///                8            0.16x                        4.81x
///              512            0.21x                        5.01x
///             4096            0.34x                        5.69x
///            65536            5.09x                        5.81x
///
/// A private copy per thread is not an option — it defeats compiling once —
/// so the refcount has to stop being contended instead. Deferred refcounting
/// is exactly that: the interpreter stops emitting atomic refcount operations
/// for this object and lets the garbage collector account for it. Ownership,
/// lifetime and the destructor are unchanged.
fn newTemplateCapsule(tmpl: *CompiledTemplate) ?*c.PyObject {
    return c.PyCapsule_New(tmpl, "hyperdjango.compiled_template", templateCapsuleDestructor);
}

/// _template_alias(capsule) -> capsule — a second handle to the SAME template.
///
/// Diagnostic, for separating two things that always moved together. A shared
/// template differs from a per-thread one in two ways at once: the handle
/// object is shared, and the compiled memory is shared. Pinning addressed the
/// handle and recovered part of the loss, which leaves it unclear whether the
/// rest is the memory or something still on the handle.
///
/// An alias splits them: a distinct capsule object per thread, all pointing at
/// one CompiledTemplate. If renders through aliases scale, sharing the memory
/// is free and the handle is the whole story. If they do not, the compiled
/// memory itself is implicated — which would mean something writes to it, and
/// that is a bug rather than a tuning problem.
///
/// An alias holds a reference to the capsule it aliases, so the template
/// cannot be destroyed while any alias survives. That makes aliases safe
/// without the cache having to track them: an evicted template stays alive
/// exactly as long as some thread still holds a handle to it, and is released
/// when the last one goes. The alternative — a borrowing alias plus eviction
/// bookkeeping — is a use-after-free waiting for the first cache eviction
/// under load.
pub fn py_template_alias(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &capsule) == 0) return null;
    const owner = capsule orelse return null;
    const ptr = c.PyCapsule_GetPointer(owner, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const alias = c.PyCapsule_New(ptr, "hyperdjango.compiled_template", templateAliasDestructor) orelse return null;
    if (c.PyCapsule_SetContext(alias, owner) != 0) {
        c.Py_DecRef(alias);
        py.setError("Failed to bind alias to its template", .{});
        return null;
    }
    c.Py_IncRef(owner);
    return alias;
}

/// Releases only the reference an alias holds on the owning capsule. The
/// template itself belongs to that owner and is freed by ITS destructor.
fn templateAliasDestructor(capsule: ?*c.PyObject) callconv(.c) void {
    if (c.Py_IsFinalizing() != 0) return;
    const cap = capsule orelse return;
    const ctx = c.PyCapsule_GetContext(cap) orelse return;
    const owner: *c.PyObject = @ptrCast(@alignCast(ctx));
    c.Py_DecRef(owner);
}

/// _pin_object(obj) -> bool — stop reference counting a long-lived shared object.
///
/// Reading an attribute off an object shared by every thread increments the
/// reference count of the value it returns, and that single cache line is the
/// most expensive thing on a concurrent hot path. Measured with eleven
/// attribute reads off one shared object, aggregate operations per second:
///
///     1 thread   4,943,896
///     8 threads    304,226      — sixteen times SLOWER in aggregate
///
/// For comparison, every other primitive measured the same way (a native call,
/// math.sqrt, a 2 KB allocation, pure arithmetic) scales about 4.2x on the
/// same eight threads. Shared reference counts are in a class of their own.
///
/// Deferred reference counting removes it: the interpreter stops emitting
/// atomic refcount operations for the object and lets the garbage collector
/// account for it. Only for objects that live as long as the process — the
/// trade is that destruction waits for a GC cycle.
///
/// Returns whether the interpreter accepted it; it declines for object kinds
/// it cannot defer.
pub fn py_pin_object(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &obj) == 0) return null;
    const target = obj orelse return py.pyFalse();
    const ok = c.PyUnstable_Object_EnableDeferredRefcount(target) == 1;
    return if (ok) py.pyTrue() else py.pyFalse();
}

fn templateCapsuleDestructor(capsule: ?*c.PyObject) callconv(.c) void {
    // During interpreter finalization, Python objects may already be destroyed.
    // Skip cleanup to avoid Py_DecRef on finalized objects (segfault).
    if (c.Py_IsFinalizing() != 0) return;
    if (capsule) |cap| {
        const ptr = c.PyCapsule_GetPointer(cap, "hyperdjango.compiled_template") orelse return;
        const tmpl: *CompiledTemplate = @ptrCast(@alignCast(ptr));
        tmpl.deinit();
        // Deliberately NOT arena memory: the struct has to outlive the arena
        // it points at, since releasing the arena is the last thing it does.
        raw_allocator.destroy(tmpl);
    }
}

/// _template_render(capsule, context_dict) → bytes
/// _template_render(capsule, context, globals=None) -> bytes
///
/// `globals` is optional and consulted only for root names the context does
/// not define. It exists so callers never have to merge engine globals into
/// the context, which cost a dictionary allocation and a reference-count touch
/// per global on every render — on objects shared by every thread.
pub fn py_template_render(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    var context: ?*c.PyObject = null;
    var globals: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OO|O", &capsule, &context, &globals) == 0) return null;

    const ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const tmpl: *const CompiledTemplate = @ptrCast(@alignCast(ptr));

    const prev_globals = render_state.globals;
    render_state.globals = if (globals) |g| (if (py.isNone(g) or !py.isAnyDict(g)) null else g) else null;
    defer render_state.globals = prev_globals;

    // The filter snapshot, read ONCE, here, and used for the whole render. A
    // template bound to no registry — a bare compile rendered from inside
    // another render — keeps the enclosing render's snapshot.
    const prev_filters = render_state.filters;
    if (@atomicLoad(?*FilterRegistry, &tmpl.filter_registry, .acquire)) |reg| {
        render_state.filters = registryCurrent(reg);
    }
    defer render_state.filters = prev_filters;

    // Each render starts clean. An abort belongs to the render that raised it,
    // and leaving the flag set would stop every later render on this thread
    // from producing anything.
    render_state.aborted = false;
    if (render_state.abort_exc) |stale| {
        render_state.abort_exc = null;
        c.Py_DecRef(stale);
    }
    return render(tmpl, context.?);
}

/// _template_writes_root_scope(capsule) → bool
///
/// Whether rendering this template assigns into the context it is handed, and
/// so whether `render` gives it a private copy.
///
/// Introspection rather than control: the answer is not observable from the
/// outside precisely BECAUSE the copy exists — a template that would have
/// written to the caller's dict now cannot, so watching the dict cannot count
/// the templates that pay for the copy. Anything measuring that cost, or
/// testing the scan that decides it, has to ask.
pub fn py_template_writes_root_scope(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &capsule) == 0) return null;
    const ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const tmpl: *const CompiledTemplate = @ptrCast(@alignCast(ptr));
    // Dynamic `extends` renders its parent with this same context and resolves
    // it at render time, so `render` treats it as writing; reporting that here
    // keeps the two answers the same one.
    const writes = tmpl.writes_root_scope or tmpl.dynamic_extends_expr != null;
    return if (writes) py.pyTrue() else py.pyFalse();
}

/// _template_branch_ids(capsule) → tuple of branch ids, in source order.
///
/// The denominator for branch coverage: every `{% if %}`, `{% elif %}` and
/// `{% else %}` arm the template contains, whether or not anything reaches it.
pub fn py_template_branch_ids(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &capsule) == 0) return null;
    const ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const tmpl: *const CompiledTemplate = @ptrCast(@alignCast(ptr));

    var ids: std.ArrayList(usize) = .empty;
    defer ids.deinit(allocator);
    collectBranchIds(tmpl.nodes, &ids);
    return idTuple(ids.items);
}

/// _template_branch_labels(capsule) → tuple of branch source texts.
///
/// Same order as `_template_branch_ids`, so an uncovered index names an arm.
pub fn py_template_branch_labels(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &capsule) == 0) return null;
    const ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const tmpl: *const CompiledTemplate = @ptrCast(@alignCast(ptr));

    var labels: std.ArrayList([]const u8) = .empty;
    defer labels.deinit(allocator);
    collectBranchLabels(tmpl.nodes, &labels);

    const tuple = c.PyTuple_New(@intCast(labels.items.len)) orelse return null;
    for (labels.items, 0..) |label, i| {
        const item = py.newString(label) orelse {
            c.Py_DecRef(tuple);
            return null;
        };
        _ = c.PyTuple_SetItem(tuple, @intCast(i), item); // steals
    }
    return tuple;
}

/// _template_branch_chains(capsule) → the governing condition of each branch's
/// chain, index-aligned with `_template_branch_labels`.
pub fn py_template_branch_chains(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &capsule) == 0) return null;
    const ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const tmpl: *const CompiledTemplate = @ptrCast(@alignCast(ptr));

    var chains: std.ArrayList([]const u8) = .empty;
    defer chains.deinit(allocator);
    collectBranchChains(tmpl.nodes, &chains);

    const tuple = c.PyTuple_New(@intCast(chains.items.len)) orelse return null;
    for (chains.items, 0..) |head, i| {
        const item = py.newString(head) orelse {
            c.Py_DecRef(tuple);
            return null;
        };
        _ = c.PyTuple_SetItem(tuple, @intCast(i), item); // steals
    }
    return tuple;
}

/// _template_coverage(enable) → previous setting.
///
/// Recording is off by default; when off the render path pays one branch.
pub fn py_template_coverage(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var flag: c_int = 0;
    if (c.PyArg_ParseTuple(args, "p", &flag) == 0) return null;
    if (comptime !COVERAGE_BUILD) {
        // Refuse rather than record nothing. A caller that asked for coverage
        // and silently received an empty set would read it as "no branches
        // taken" and conclude the fixtures reach nothing at all.
        py.setError(
            "template branch coverage is not compiled in; " ++
                "rebuild with: uv run hyper-build --template-coverage",
            .{},
        );
        return null;
    }
    const was = coverage_enabled;
    coverage_enabled = flag != 0;
    if (!was and coverage_enabled) coverage_len = 0;
    return if (was) py.pyTrue() else py.pyFalse();
}

/// _template_coverage_reset() — forget every branch recorded so far.
pub fn py_template_coverage_reset(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    coverage_len = 0;
    return py.pyNone();
}

/// _template_coverage_ids() → tuple of the branch ids taken since the reset.
pub fn py_template_coverage_ids(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return idTuple(coverage_seen[0..coverage_len]);
}

fn idTuple(ids: []const usize) ?*c.PyObject {
    // bounded: the only caller passes coverage_seen[0..coverage_len], a slice of
    // a fixed compile-time array, so the length is that array's size.
    const tuple = c.PyTuple_New(@intCast(ids.len)) orelse return null;
    for (ids, 0..) |id, i| {
        // checked: the ids are branch identifiers this process assigned, counted up from zero.
        const item = c.PyLong_FromUnsignedLongLong(@intCast(id)) orelse {
            c.Py_DecRef(tuple);
            return null;
        };
        // checked: the loop index is below the slice length, which is bounded by the fixed
        // coverage array the only caller slices.
        _ = c.PyTuple_SetItem(tuple, @intCast(i), item); // steals
    }
    return tuple;
}

// ── Python filter registry ──────────────────────────────────────────────────
//
// The filters an engine registers live in an IMMUTABLE snapshot. A
// registration copies the current snapshot, adds or replaces one entry, and
// publishes the copy with one compare-and-swap on the registry's pointer; a
// render reads that pointer once when it starts (`py_template_render`) and
// resolves every Python filter through the snapshot it read. Nothing a render
// reads is ever written after it is published, and a compiled template holds
// nothing a registration changes — only its one registry pointer, set before
// the template is shared.
//
// A replaced snapshot is RETAINED, linked from its successor, until the
// registry itself is released. A render borrows its snapshot without telling
// anyone, so a snapshot cannot be freed while any render might still hold it;
// the registry is released only when the engine and every template bound to it
// have gone, and a render holds its template for the whole call, so at that
// point no render can hold any snapshot of it. Reclaiming earlier would take a
// reader protocol on every render (an announce and a retire, `ReaderEpoch`'s
// shape) to serve an operation that happens at application setup; retaining
// costs nothing on the render path and is bounded by `MAX_FILTER_SNAPSHOTS`.
//
// Callable ownership: every snapshot holds its own strong reference to each
// callable in it, so a callable replaced in the newest snapshot stays alive in
// every retained snapshot that names it, and is released when the registry is.

/// Registrations one registry accepts. Registration is application setup —
/// a library's filters, an app's own — and the retained snapshots together
/// hold at most MAX(MAX+1)/2 entries (about 525K entries, ~30 MB, if every
/// registration named a new filter); a registration past this is refused
/// rather than letting a loop that re-registers per request grow memory for
/// the life of the process.
pub const MAX_FILTER_SNAPSHOTS: u32 = 1024;

const FILTER_REGISTRY_CAPSULE = "hyperdjango.filter_registry";

pub const FilterSnapshot = struct {
    /// Name → callable. Keys live in `arena`; each value is a strong reference.
    map: std.StringHashMapUnmanaged(*c.PyObject) = .{},
    arena: std.heap.ArenaAllocator,
    /// The snapshot this one replaced, retained for the registry's life.
    prev: ?*FilterSnapshot,
    /// 1 for the first registration; the count of snapshots in the chain.
    generation: u32,
};

pub const FilterRegistry = struct {
    /// The newest snapshot, or null before the first registration. Read and
    /// written only atomically.
    current: ?*FilterSnapshot = null,
    /// Holders: the Python capsule (engine), and one per bound template.
    refs: usize = 1,
};

fn registryCurrent(reg: *const FilterRegistry) ?*const FilterSnapshot {
    return @atomicLoad(?*FilterSnapshot, &reg.current, .acquire);
}

fn registryNew() ?*FilterRegistry {
    const reg = raw_allocator.create(FilterRegistry) catch return null;
    reg.* = .{};
    return reg;
}

fn registryRetain(reg: *FilterRegistry) void {
    _ = @atomicRmw(usize, &reg.refs, .Add, 1, .monotonic);
}

/// Drop one holder; the last one frees every snapshot in the chain and
/// releases every callable reference they hold. Runs with the interpreter
/// attached (a capsule destructor or a template's `deinit`).
fn registryRelease(reg: *FilterRegistry) void {
    if (@atomicRmw(usize, &reg.refs, .Sub, 1, .acq_rel) != 1) return;
    var next = @atomicLoad(?*FilterSnapshot, &reg.current, .acquire);
    while (next) |snap| {
        next = snap.prev;
        snapshotDestroy(snap);
    }
    raw_allocator.destroy(reg);
}

fn snapshotDestroy(snap: *FilterSnapshot) void {
    var it = snap.map.valueIterator();
    while (it.next()) |func| c.Py_DecRef(func.*);
    snap.arena.deinit();
    raw_allocator.destroy(snap);
}

const PublishError = error{ OutOfMemory, TooManyRegistrations };

/// Publish a snapshot that is `base` with `name` bound to `func`.
fn snapshotBuild(base: ?*FilterSnapshot, name: []const u8, func: *c.PyObject) PublishError!*FilterSnapshot {
    const generation: u32 = if (base) |b| b.generation + 1 else 1;
    if (generation > MAX_FILTER_SNAPSHOTS) return error.TooManyRegistrations;
    const snap = try raw_allocator.create(FilterSnapshot);
    snap.* = .{ .arena = std.heap.ArenaAllocator.init(raw_allocator), .prev = base, .generation = generation };
    // Values go in with their reference taken, so destroying a half-built
    // snapshot releases exactly what it took.
    errdefer snapshotDestroy(snap);
    const a = snap.arena.allocator();
    const base_count: u32 = if (base) |b| b.map.count() else 0;
    try snap.map.ensureTotalCapacity(a, base_count + 1);
    if (base) |b| {
        var it = b.map.iterator();
        while (it.next()) |entry| {
            if (std.mem.eql(u8, entry.key_ptr.*, name)) continue;
            const key = try a.dupe(u8, entry.key_ptr.*);
            snap.map.putAssumeCapacity(key, py.incref(entry.value_ptr.*));
        }
    }
    const key = try a.dupe(u8, name);
    snap.map.putAssumeCapacity(key, py.incref(func));
    return snap;
}

/// Bind `name` to `func` in `reg`: build the next snapshot from the current
/// one and publish it with one compare-and-swap. Two registrations racing
/// each other both land — the loser rebuilds from the winner's snapshot.
fn registryPublish(reg: *FilterRegistry, name: []const u8, func: *c.PyObject) PublishError!void {
    while (true) {
        const cur = @atomicLoad(?*FilterSnapshot, &reg.current, .acquire);
        const next = try snapshotBuild(cur, name, func);
        if (@cmpxchgStrong(?*FilterSnapshot, &reg.current, cur, next, .acq_rel, .acquire) == null) return;
        snapshotDestroy(next);
    }
}

fn registryCapsuleDestructor(capsule: ?*c.PyObject) callconv(.c) void {
    if (c.Py_IsFinalizing() != 0) return;
    const cap = capsule orelse return;
    const ptr = c.PyCapsule_GetPointer(cap, FILTER_REGISTRY_CAPSULE) orelse return;
    registryRelease(@ptrCast(@alignCast(ptr)));
}

fn templateFromCapsule(obj: *c.PyObject) ?*CompiledTemplate {
    const ptr = c.PyCapsule_GetPointer(obj, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    return @ptrCast(@alignCast(ptr));
}

/// Bind `tmpl` to `reg` if it has no registry yet. Returns the registry the
/// template renders against afterwards: `reg` when this call bound it, or the
/// one it was already bound to.
fn templateBindRegistry(tmpl: *CompiledTemplate, reg: *FilterRegistry) *FilterRegistry {
    registryRetain(reg);
    if (@cmpxchgStrong(?*FilterRegistry, &tmpl.filter_registry, null, reg, .acq_rel, .acquire)) |existing| {
        registryRelease(reg);
        return existing.?;
    }
    return reg;
}

/// _template_filter_registry() -> capsule — a new, empty filter registry.
pub fn py_template_filter_registry(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const reg = registryNew() orelse return c.PyErr_NoMemory();
    return c.PyCapsule_New(reg, FILTER_REGISTRY_CAPSULE, registryCapsuleDestructor) orelse {
        registryRelease(reg);
        return null;
    };
}

/// _template_bind_filters(template, registry) — make `template` render against
/// `registry`. Called once, before the template is published to other threads.
/// Binding a template to the registry it already has is a no-op; binding it to
/// a different one is refused, since a template shared between two registries
/// would render with whichever bound first.
pub fn py_template_bind_filters(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    var reg_capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OO", &capsule, &reg_capsule) == 0) return null;
    const tmpl = templateFromCapsule(capsule.?) orelse return null;
    const reg_ptr = c.PyCapsule_GetPointer(reg_capsule.?, FILTER_REGISTRY_CAPSULE) orelse {
        py.setInvalidCapsule("filter registry");
        return null;
    };
    const reg: *FilterRegistry = @ptrCast(@alignCast(reg_ptr));
    if (templateBindRegistry(tmpl, reg) != reg) {
        py.setError("Template is already bound to a different filter registry", .{});
        return null;
    }
    return py.pyNone();
}

/// _template_register_filter(target, name, callable) — bind a Python filter.
///
/// `target` is a filter registry, or a compiled template: a template with no
/// registry gets one of its own, bound on first registration. Either way the
/// registration publishes a new snapshot and changes nothing a render already
/// running can see. The name is copied into the snapshot; the callable is held
/// by a strong reference in every snapshot that names it.
pub fn py_template_register_filter(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var target: ?*c.PyObject = null;
    var name_ptr: [*c]const u8 = null;
    var func: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OsO", &target, &name_ptr, &func) == 0) return null;

    const reg: *FilterRegistry = if (c.PyCapsule_IsValid(target.?, FILTER_REGISTRY_CAPSULE) != 0) blk: {
        const ptr = c.PyCapsule_GetPointer(target.?, FILTER_REGISTRY_CAPSULE) orelse return null;
        break :blk @ptrCast(@alignCast(ptr));
    } else blk: {
        const tmpl = templateFromCapsule(target.?) orelse return null;
        if (@atomicLoad(?*FilterRegistry, &tmpl.filter_registry, .acquire)) |existing| break :blk existing;
        const fresh = registryNew() orelse return c.PyErr_NoMemory();
        // The template takes the fresh registry's one reference; losing the
        // race to another binder hands it back.
        if (@cmpxchgStrong(?*FilterRegistry, &tmpl.filter_registry, null, fresh, .acq_rel, .acquire)) |existing| {
            registryRelease(fresh);
            break :blk existing.?;
        }
        break :blk fresh;
    };

    registryPublish(reg, std.mem.span(name_ptr), func.?) catch |err| switch (err) {
        error.OutOfMemory => return c.PyErr_NoMemory(),
        error.TooManyRegistrations => {
            py.setError("Filter registry is full: {d} registrations is the most one engine accepts", .{MAX_FILTER_SNAPSHOTS});
            return null;
        },
    };
    return py.pyNone();
}

/// _template_filter_registry_info(target) -> (snapshots, max_snapshots)
///
/// How many snapshots a registry (or a template's registry) retains, and the
/// bound. Introspection for the retention bound's detector.
pub fn py_template_filter_registry_info(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var target: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &target) == 0) return null;
    const reg: ?*FilterRegistry = if (c.PyCapsule_IsValid(target.?, FILTER_REGISTRY_CAPSULE) != 0) blk: {
        const ptr = c.PyCapsule_GetPointer(target.?, FILTER_REGISTRY_CAPSULE) orelse return null;
        break :blk @ptrCast(@alignCast(ptr));
    } else blk: {
        const tmpl = templateFromCapsule(target.?) orelse return null;
        break :blk @atomicLoad(?*FilterRegistry, &tmpl.filter_registry, .acquire);
    };
    var retained: u32 = 0;
    if (reg) |r| {
        if (registryCurrent(r)) |snap| retained = snap.generation;
    }
    return c.Py_BuildValue("(II)", retained, MAX_FILTER_SNAPSHOTS);
}

/// _template_set_loader(callable) — set the template loader for extends/import resolution
/// The callable receives a template path string and returns the source string.
pub fn py_template_set_loader(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var loader: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &loader) == 0) return null;
    if (loader) |l| {
        if (template_loader) |old| c.Py_DecRef(old);
        c.Py_IncRef(l);
        template_loader = l;
    }
    return py.pyNone();
}

// ── Template bytecode serialization / deserialization ─────────────────────────
// Binary format for persisting compiled template node trees to disk.
// Eliminates re-parsing on cold starts. Uses FNV-1a source hash + format
// version for cache invalidation.

// bounded: the four-byte file magic, a compile-time constant.
const CACHE_MAGIC = [4]u8{ 'H', 'Z', 'T', 'C' }; // HyperZig Template Cache

/// BUMP THIS whenever the serialized shape changes — including when a variant
/// is added ANYWHERE BUT THE END of `ExprType` or `NodeType`.
///
/// Enum variants are written as ordinals, so inserting one mid-list renumbers
/// every variant after it. A cache written by the previous build then
/// deserializes into the wrong node types, and the failure is silent and
/// bizarre: templates that parse fine render empty, because a node that used
/// to be one thing is now read as another.
///
/// v2: added `ExprType.literal_none` after `literal_float`.
/// v3: added `NodeType.set_block` (block-capture set).
/// v4: serialize `CompiledNode.for_filter` (the `{% for ... if cond %}` clause,
///     previously dropped on every cache hit) and `loop_flags`.
/// v5: added `ExprType.literal_bool` at the end of the enum. Appending cannot
///     shift an existing ordinal, but a cache written by v4 encodes `true` as
///     `literal_int`, which would keep rendering it as `1`.
/// v6: serialize `IfBranch.label`, the branch.s own source text, so branch
///     coverage can name an unreached arm from a cached template too.
/// v8: a computed filter argument stays an expression instead of being
///     flattened to text. The LAYOUT did not change, which is the point: an
///     artifact written by v7 deserializes cleanly and renders differently,
///     because the argument it stored as text is one this engine no longer
///     expects to resolve that way. A bump is needed whenever the meaning of
///     the bytes changes, not only their shape.
/// v9: added `ExprType.literal_bigint` at the end of the enum. Appending moves
///     no existing ordinal, but a cache written by v8 holds an integer wider
///     than i64 as a `literal_int` whose value it clamped to zero — reading it
///     back would go on rendering the zero the parser no longer produces.
/// v10: a numeric literal may carry `_` separators and an integer may not have
///     a leading zero. The layout did not change; the meaning did — a cache
///     written by v9 holds `{{ 1_000 }}` as the literal 1 and `{{ 007 }}` as 7,
///     and would go on rendering both after this build refuses or corrects them.
/// v11: a float argument carried as text is written the way Python writes it.
///     The layout did not change; a cache written by v10 holds a macro argument
///     `3.0` as the text `3`, which reads back as an integer.
/// v12: `0x`/`0o`/`0b` literals are integers. The layout did not change; a
///     cache written by v11 holds `{{ 0x10 }}` as the literal 0 with the rest
///     of the expression dropped.
/// v13: an expression is consumed whole and the statement tags are read whole.
///     The layout did not change; a cache written by v12 holds `{{ 1 foo }}`
///     as `1`, `{{ 1, 2 }}` as `1`, and a string-led `{% include %}` as the
///     static path of its first string.
/// v14: added `NodeType.filter_block` and `ExprType.block_input` at the ends of
///     their enums, and an unknown statement tag is refused. A cache written by
///     v13 holds a `{% filter %}` block as its bare, unfiltered body.
/// v15: `forceescape` is a native filter (id 51). A cache written by v14 holds
///     it as an unresolved Python filter.
/// v16: added `ExprType.filter_kwarg` at the end of its enum. A cache written
///     by v15 holds a filter's keyword argument as a `literal_str` spelling
///     `name=<text>`, with `''` for a value that had no text form.
/// v17: a call's keyword argument — to a macro, a global, a method — is a
///     `filter_kwarg` node, as a filter's is. The layout did not change; a
///     cache written by v16 holds `m(a=1)` as the string literal `a=1`, which
///     this build reads as the positional string it is.
/// v18: added `NodeType.recursive_include` at the end of its enum. A cache
///     written by v17 holds a template that includes itself as its include
///     expanded in place thousands of levels deep (megabytes of nodes) with
///     the deepest level silently empty; this build compiles it to one
///     reference and renders the recursion from the data.
/// v19: a literal fallback list `{% include ["a", "b"] %}` records
///     `ignore_missing` only when the tag says so. A cache written by v18
///     marks every such list as ignoring a miss, and would render nothing
///     where this build refuses the include by name.
/// v20: added `ExprType.slice_expr` at the end of its enum. A cache written by
///     v19 holds `items[1:3]` as slice TEXT on a variable path's last part,
///     which this build no longer reads (it would look up the key `1:3`).
const CACHE_FORMAT_VERSION: u16 = 20;
const NULL_SENTINEL: u32 = 0xFFFFFFFF;

// Safety limits for deserialization — configurable via _template_set_safety_limits()
// Defaults are conservative; apps can raise them for trusted content or lower for sandboxed use.
const SafetyLimits = struct {
    max_string_len: u32 = 10_000_000, // 10MB max string
    max_array_count: u32 = 100_000, // 100K max nodes/filters/etc
    max_expr_depth: u32 = 500, // max recursive Expr nesting
    /// How many levels deep a recursive `{% include %}` may render. The
    /// recursion follows the DATA (a comment tree, a menu), and data is
    /// whatever the caller was handed, so a tree deeper than this is refused
    /// by name rather than followed until the native stack gives out.
    /// Mirrors the `TEMPLATE_MAX_INCLUDE_DEPTH` setting.
    max_include_depth: u32 = 100,
    /// How many bytes of template source `{% include %}`, `{% extends %}` and
    /// `{% import %}` may bring into ONE compile, summed over every template
    /// they load. A static include is inlined, so a template that includes a
    /// partial twice, whose partial includes another twice, grows by a factor
    /// of two per level; past this the compile is refused by name instead of
    /// producing a template nobody meant. Mirrors the
    /// `TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES` setting.
    max_include_expansion: usize = 8 * 1024 * 1024,
};

// ── ByteWriter: append-only buffer for serialization ──

const ByteWriter = struct {
    buf: std.ArrayList(u8) = .empty,
    // Set by the first write that could not be allocated. The serialisation
    // goes on writing nothing and `serializeTemplate` refuses the result, so
    // a cache entry with a field left out — which the loader would read with
    // every later field shifted — is never produced. Sticky rather than an
    // error on every write, so the writer's hundred call sites stay plain.
    oom: bool = false,

    fn put(self: *ByteWriter, bytes: []const u8) void {
        if (self.oom) return;
        // bounded: the destination is a growable list; a write it cannot take
        // marks the whole serialisation refused (`oom`) rather than skipped.
        self.buf.appendSlice(allocator, bytes) catch {
            self.oom = true;
        };
    }

    fn writeU8(self: *ByteWriter, v: u8) void {
        self.put(&.{v});
    }
    fn writeU16(self: *ByteWriter, v: u16) void {
        self.put(&std.mem.toBytes(v));
    }
    fn writeU32(self: *ByteWriter, v: u32) void {
        self.put(&std.mem.toBytes(v));
    }
    fn writeI64(self: *ByteWriter, v: i64) void {
        self.put(&std.mem.toBytes(v));
    }
    fn writeF64(self: *ByteWriter, v: f64) void {
        self.put(&std.mem.toBytes(v));
    }
    fn writeString(self: *ByteWriter, s: []const u8) void {
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU32(@intCast(s.len));
        self.put(s);
    }
    fn writeOptString(self: *ByteWriter, s: ?[]const u8) void {
        if (s) |v| {
            self.writeString(v);
        } else {
            self.writeU32(NULL_SENTINEL);
        }
    }
    fn writeBool(self: *ByteWriter, v: bool) void {
        self.writeU8(if (v) 1 else 0);
    }

    fn writeVarPath(self: *ByteWriter, vp: *const VarPath) void {
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU16(@intCast(vp.parts.len));
        for (vp.parts) |part| self.writeString(part);
    }
    fn writeFilterSpec(self: *ByteWriter, f: *const FilterSpec) void {
        self.writeString(f.name);
        self.writeOptString(f.arg);
        self.writeBool(f.arg_quoted);
        self.writeU32(@bitCast(f.native_id));
    }
    fn writeExpr(self: *ByteWriter, maybe_expr: ?*const Expr) void {
        if (maybe_expr) |e| {
            self.writeU8(1); // present
            self.writeU8(@backingInt(e.type));
            self.writeU8(@backingInt(e.cmp_op));
            self.writeBool(e.negate);
            self.writeI64(e.int_val);
            self.writeF64(e.float_val);
            // For literal_var, str_val is empty (aliased into var_path)
            if (e.type == .literal_var) {
                self.writeString("");
            } else {
                self.writeString(e.str_val);
            }
            self.writeVarPath(&e.var_path);
            self.writeExpr(e.left);
            self.writeExpr(e.right);
            self.writeExpr(e.ternary_false);
            if (e.call_args) |args| {
                // checked: the length being written is a count of call arguments this process's own parser
                // produced, which the parser's own limits bound far below the field's width; a template
                // that would exceed it could not have been parsed.
                self.writeU16(@intCast(args.len));
                for (args) |arg| self.writeExpr(arg);
            } else {
                self.writeU16(0xFFFF); // null sentinel
            }
        } else {
            self.writeU8(0); // null
        }
    }
    fn writeNode(self: *ByteWriter, node: *const CompiledNode) void {
        self.writeU8(@backingInt(node.type));
        self.writeBool(node.ignore_missing);
        self.writeString(node.text);
        self.writeString(node.block_name);
        self.writeString(node.set_name);
        self.writeString(node.for_var);
        self.writeVarPath(&node.var_path);
        self.writeVarPath(&node.for_iter);
        // Filters
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU16(@intCast(node.filters.len));
        for (node.filters) |*f| self.writeFilterSpec(f);
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU16(@intCast(node.for_iter_filters.len));
        for (node.for_iter_filters) |*f| self.writeFilterSpec(f);
        // If branches
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU16(@intCast(node.if_branches.len));
        for (node.if_branches) |*branch| {
            self.writeExpr(branch.condition_expr);
            // The branch label, so a cached template can still say which arm
            // went unreached. A field added without a matching read is
            // silently dropped on every cache hit, which is the failure this
            // format guards against by version.
            self.writeString(branch.label);
            // checked: the length being written is a count of nodes this process's own parser produced,
            // which the parser's depth and size limits already bound far below the field's width.
            self.writeU32(@intCast(branch.body.len));
            for (branch.body) |*child| self.writeNode(child);
        }
        // Child node arrays
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU32(@intCast(node.for_body.len));
        for (node.for_body) |*child| self.writeNode(child);
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU32(@intCast(node.for_empty.len));
        for (node.for_empty) |*child| self.writeNode(child);
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU32(@intCast(node.children.len));
        for (node.children) |*child| self.writeNode(child);
        // Super children
        if (node.super_children) |sc| {
            self.writeU8(1);
            // checked: the length being written is a count of nodes this process's own parser produced,
            // which the parser's depth and size limits already bound far below the field's width.
            self.writeU32(@intCast(sc.len));
            for (sc) |*child| self.writeNode(child);
        } else {
            self.writeU8(0);
        }
        // Macro params
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU16(@intCast(node.macro_params.len));
        for (node.macro_params) |*p| {
            self.writeString(p.name);
            self.writeOptString(p.default_val);
        }
        // Macro args
        // checked: the length being written is a count of nodes, filters or parameters that
        // this process's own parser produced and is holding in memory, which the parser's depth
        // and size limits already bound far below the field's width; a template that would
        // exceed it could not have been parsed.
        self.writeU16(@intCast(node.macro_args.len));
        for (node.macro_args) |a| self.writeString(a);
        // Expression
        self.writeExpr(node.expr);
        // Loop filter — the `if` clause of `{% for x in xs if cond %}`.
        // Omitting it silently DROPPED the clause on every cache hit, so a
        // cached template rendered every element regardless of the filter.
        self.writeExpr(node.for_filter);
        self.writeU8(node.loop_uses);
    }

    fn deinit(self: *ByteWriter) void {
        self.buf.deinit(allocator);
    }
};

// ── ByteReader: position-tracked reader for deserialization ──

const ByteReader = struct {
    data: []const u8,
    pos: usize = 0,
    expr_depth: u32 = 0, // tracks recursive Expr nesting to prevent stack overflow
    limit_exceeded: bool = false, // set when a safety limit rejects data
    malformed: bool = false, // set when a node's shape is one no parse produces

    fn readU8(self: *ByteReader) ?u8 {
        if (self.pos >= self.data.len) return null;
        const v = self.data[self.pos];
        self.pos += 1;
        return v;
    }
    fn readU16(self: *ByteReader) ?u16 {
        if (self.data.len - self.pos < 2) return null;
        const v = std.mem.readInt(u16, self.data[self.pos..][0..2], .little);
        self.pos += 2;
        return v;
    }
    fn readU32(self: *ByteReader) ?u32 {
        if (self.data.len - self.pos < 4) return null;
        const v = std.mem.readInt(u32, self.data[self.pos..][0..4], .little);
        self.pos += 4;
        return v;
    }
    fn readI64(self: *ByteReader) ?i64 {
        if (self.data.len - self.pos < 8) return null;
        const v = std.mem.readInt(i64, self.data[self.pos..][0..8], .little);
        self.pos += 8;
        return v;
    }
    fn readF64(self: *ByteReader) ?f64 {
        if (self.data.len - self.pos < 8) return null;
        const v: f64 = @bitCast(std.mem.readInt(u64, self.data[self.pos..][0..8], .little));
        self.pos += 8;
        return v;
    }
    fn readString(self: *ByteReader) ?[]const u8 {
        const len = self.readU32() orelse return null;
        if (len == NULL_SENTINEL) return null;
        if (len > render_state.limits.max_string_len) {
            self.limit_exceeded = true;
            return null;
        }
        if (len > self.data.len - self.pos) return null;
        const s = allocator.dupe(u8, self.data[self.pos..][0..len]) catch return null;
        self.pos += len;
        return s;
    }
    fn readOptString(self: *ByteReader) struct { is_null: bool, val: ?[]const u8 } {
        const len = self.readU32() orelse return .{ .is_null = true, .val = null };
        if (len == NULL_SENTINEL) return .{ .is_null = true, .val = null };
        if (len > render_state.limits.max_string_len) {
            self.limit_exceeded = true;
            return .{ .is_null = true, .val = null };
        }
        if (len > self.data.len - self.pos) return .{ .is_null = true, .val = null };
        const s = allocator.dupe(u8, self.data[self.pos..][0..len]) catch return .{ .is_null = true, .val = null };
        self.pos += len;
        return .{ .is_null = false, .val = s };
    }
    fn readBool(self: *ByteReader) ?bool {
        const v = self.readU8() orelse return null;
        return v != 0;
    }

    fn readVarPath(self: *ByteReader) ?VarPath {
        const count = self.readU16() orelse return null;
        if (count == 0) return VarPath{ .parts = &.{} };
        const parts = allocator.alloc([:0]const u8, count) catch return null;
        for (parts, 0..) |*part, i| {
            // VarPath parts are null-terminated for zero-alloc render
            // lookups. Read raw bytes + allocate a sentinel-terminated
            // copy (readString returns a plain []const u8).
            const raw = self.readString() orelse {
                // cleanup partial
                for (parts[0..i]) |p| allocator.free(p);
                allocator.free(parts);
                return null;
            };
            defer allocator.free(raw);
            part.* = allocator.dupeSentinel(u8, raw, 0) catch {
                for (parts[0..i]) |p| allocator.free(p);
                allocator.free(parts);
                return null;
            };
        }
        return VarPath.init(parts);
    }
    fn readFilterSpec(self: *ByteReader) ?FilterSpec {
        const name = self.readString() orelse return null;
        const opt = self.readOptString();
        const quoted = self.readBool() orelse return null;
        const native_id_raw = self.readU32() orelse return null;
        return FilterSpec{
            .name = name,
            .arg = opt.val,
            .arg_quoted = quoted,
            .native_id = @bitCast(native_id_raw),
        };
    }
    fn readExpr(self: *ByteReader) ?*Expr {
        const presence = self.readU8() orelse return null;
        if (presence == 0) return null;

        if (self.expr_depth >= render_state.limits.max_expr_depth) {
            self.limit_exceeded = true;
            return null;
        }
        self.expr_depth += 1;
        defer self.expr_depth -= 1;

        const e = allocator.create(Expr) catch return null;
        e.* = makeExpr();

        // Validate enum values before @fromBackingInt to prevent undefined behavior
        const type_byte = self.readU8() orelse {
            allocator.destroy(e);
            return null;
        };
        // Same stale-bound hazard as NodeType: pinned to a NAMED variant, this
        // silently rejected every `literal_none` once that was added. Derive
        // it from the enum so appending a variant cannot break the cache.
        const max_expr_type = @typeInfo(ExprType).@"enum".field_names.len - 1;
        if (type_byte > max_expr_type) {
            // The whole template, not only this expression: a null here reads
            // as an ABSENT expression, which loaded the entry with the node
            // silently emptied.
            self.malformed = true;
            allocator.destroy(e);
            return null;
        }
        // checked: refused above unless it is an ExprType tag.
        e.type = std.enums.fromInt(ExprType, type_byte) orelse {
            allocator.destroy(e);
            return null;
        };

        const cmp_byte = self.readU8() orelse {
            allocator.destroy(e);
            return null;
        };
        if (cmp_byte > @backingInt(CompareOp.ge)) {
            allocator.destroy(e);
            return null;
        }
        // checked: refused above unless it is a CompareOp tag.
        e.cmp_op = std.enums.fromInt(CompareOp, cmp_byte) orelse {
            allocator.destroy(e);
            return null;
        };

        e.negate = self.readBool() orelse false;
        e.int_val = self.readI64() orelse 0;
        e.float_val = self.readF64() orelse 0.0;

        // Handle str_val ownership: literal_var nodes don't own str_val
        const str = self.readString() orelse "";
        if (e.type == .literal_var) {
            // literal_var doesn't own str_val — free any read string and set to empty
            if (str.len > 0) allocator.free(str);
            e.str_val = "";
        } else {
            e.str_val = str;
        }

        e.var_path = self.readVarPath() orelse VarPath{ .parts = &.{} };
        e.left = self.readExpr();
        e.right = self.readExpr();
        e.ternary_false = self.readExpr();

        read_args: {
            const args_count = self.readU16() orelse 0xFFFF;
            if (args_count == 0xFFFF) {
                e.call_args = null;
            } else if (args_count > render_state.limits.max_array_count) {
                e.call_args = null;
            } else if (args_count > 0) {
                const args = allocator.alloc(*Expr, args_count) catch {
                    e.call_args = null;
                    break :read_args;
                };
                for (args, 0..) |*arg, i| {
                    arg.* = self.readExpr() orelse {
                        e.call_args = args[0..i];
                        break :read_args;
                    };
                }
                e.call_args = args;
            } else {
                e.call_args = null;
            }
        }
        // A slice is evaluated as exactly its target and three bounds. An
        // entry holding any other shape is refused whole rather than read
        // into a node the render would index past.
        if (e.type == .slice_expr) {
            const three_bounds = if (e.call_args) |args| args.len == 3 else false;
            if (e.left == null or !three_bounds) self.malformed = true;
        }
        // DERIVED, not serialised — so a template loaded from the bytecode
        // cache is the same object a freshly parsed one is, and the cache
        // format needs no new field it could carry stale.
        foldConstant(e);
        return e;
    }
    fn readNode(self: *ByteReader) ?CompiledNode {
        const type_byte = self.readU8() orelse return null;
        // Validate NodeType enum.
        //
        // Derived from the enum itself, NOT from a named member: this was
        // pinned to `trans_block`, which stopped being the last variant the
        // moment `set_block` was appended. Every node of the new type was
        // then REJECTED on load, so a cached template silently lost its
        // capture blocks while rendering fine uncached. Any future variant is
        // covered automatically.
        const max_node_type = @typeInfo(NodeType).@"enum".field_names.len - 1;
        if (type_byte > max_node_type) return null;
        // checked: refused above unless it is a NodeType tag.
        const node_type = std.enums.fromInt(NodeType, type_byte) orelse return null;
        var node = CompiledNode{
            .type = node_type,
            .ignore_missing = self.readBool() orelse false,
            .text = self.readString() orelse "",
            .block_name = self.readString() orelse "",
            .set_name = self.readString() orelse "",
            .for_var = self.readString() orelse "",
            .var_path = self.readVarPath() orelse VarPath{ .parts = &.{} },
            .for_iter = self.readVarPath() orelse VarPath{ .parts = &.{} },
            .filters = &.{},
            .for_iter_filters = &.{},
            .if_branches = &.{},
            .for_body = &.{},
            .for_empty = &.{},
            .children = &.{},
            .macro_params = &.{},
            .macro_args = &.{},
            .expr = null,
        };
        // Filters
        const filter_count = self.readU16() orelse 0;
        if (filter_count > 0) {
            if (allocator.alloc(FilterSpec, filter_count)) |filters| {
                for (filters, 0..) |*f, i| {
                    f.* = self.readFilterSpec() orelse {
                        node.filters = filters[0..i];
                        return node;
                    };
                }
                node.filters = filters;
            } else |_| {}
        }
        const fif_count = self.readU16() orelse 0;
        if (fif_count > 0) {
            if (allocator.alloc(FilterSpec, fif_count)) |fifs| {
                for (fifs, 0..) |*f, i| {
                    f.* = self.readFilterSpec() orelse {
                        node.for_iter_filters = fifs[0..i];
                        return node;
                    };
                }
                node.for_iter_filters = fifs;
            } else |_| {}
        }
        // If branches
        const branch_count = self.readU16() orelse 0;
        if (branch_count > 0) {
            const branches = allocator.alloc(IfBranch, branch_count) catch return node;
            for (branches, 0..) |*branch, i| {
                branch.condition_expr = self.readExpr();
                branch.quick = branchTestFor(branch.condition_expr);
                branch.label = self.readString() orelse "";
                const body_count = self.readU32() orelse 0;
                branch.body = self.readNodeArray(body_count) orelse {
                    node.if_branches = branches[0..i];
                    return node;
                };
            }
            node.if_branches = branches;
        }
        // Child arrays
        const fb_count = self.readU32() orelse 0;
        node.for_body = self.readNodeArray(fb_count) orelse &.{};
        const fe_count = self.readU32() orelse 0;
        node.for_empty = self.readNodeArray(fe_count) orelse &.{};
        const ch_count = self.readU32() orelse 0;
        node.children = self.readNodeArray(ch_count) orelse &.{};
        // Super children
        const has_super = self.readU8() orelse 0;
        if (has_super != 0) {
            const sc_count = self.readU32() orelse 0;
            node.super_children = self.readNodeArray(sc_count);
        }
        // Macro params
        const mp_count = self.readU16() orelse 0;
        if (mp_count > 0) {
            const params = allocator.alloc(MacroParam, mp_count) catch return node;
            for (params) |*p| {
                p.name = self.readString() orelse "";
                const opt = self.readOptString();
                p.default_val = opt.val;
            }
            node.macro_params = params;
        }
        // Macro args
        const ma_count = self.readU16() orelse 0;
        if (ma_count > 0) {
            const margs = allocator.alloc([]const u8, ma_count) catch return node;
            for (margs) |*a| a.* = self.readString() orelse "";
            node.macro_args = margs;
        }
        // Expression
        node.expr = self.readExpr();
        // Loop filter — must be read back or a cached template loses its
        // `{% for x in xs if cond %}` clause and renders every element.
        node.for_filter = self.readExpr();
        // Default to ALL when absent rather than NONE: a missing value must
        // never silently disable the loop object.
        node.loop_uses = self.readU8() orelse LOOP_USES_ALL;
        // Derived from the body, which is what the cache holds, so a cache
        // written before this was worked out reads back the same answer.
        if (node.type == .macro_def) node.macro_specials = macroSpecialsOf(node.children, 0);
        return node;
    }
    fn readNodeArray(self: *ByteReader, count: u32) ?[]CompiledNode {
        if (count == 0) return &.{};
        if (count > render_state.limits.max_array_count) {
            self.limit_exceeded = true;
            return null;
        }
        const nodes = allocator.alloc(CompiledNode, count) catch return null;
        for (nodes, 0..) |*n, i| {
            n.* = self.readNode() orelse {
                return nodes[0..i];
            };
        }
        return nodes;
    }
};

/// Serialize a compiled template to bytes. Returns owned byte slice.
pub fn serializeTemplate(tmpl: *const CompiledTemplate, source: []const u8) ?[]u8 {
    var w = ByteWriter{};
    // Empty after a successful toOwnedSlice; everything written otherwise.
    defer w.buf.deinit(allocator);

    // Header
    w.put(&CACHE_MAGIC);
    w.writeU16(CACHE_FORMAT_VERSION);
    w.writeU16(0); // reserved
    // Source hash (FNV-1a 64-bit)
    const hash = std.hash.Fnv1a_64.hash(source);
    w.put(&std.mem.toBytes(hash));
    // Placeholder for total size (filled at end)
    const size_offset = w.buf.items.len;
    w.writeU32(0);
    // Node count
    // bounded: the node count of a template this process just PARSED, so it is
    // bounded by the template source the parser accepted, far inside a u32.
    w.writeU32(@intCast(tmpl.nodes.len));
    // Source path
    w.writeString(tmpl.source_path);
    // Root nodes
    for (tmpl.nodes) |*node| w.writeNode(node);
    // Dynamic extends
    w.writeExpr(tmpl.dynamic_extends_expr);
    if (tmpl.dynamic_extends_child_nodes) |cn| {
        w.writeU8(1);
        // checked: the length being written is a count of nodes this process's own parser produced,
        // which the parser's depth and size limits already bound far below the field's width.
        w.writeU32(@intCast(cn.len));
        for (cn) |*node| w.writeNode(node);
    } else {
        w.writeU8(0);
    }

    // A write that could not be allocated left a field out (the size
    // placeholder among them, possibly): no cache entry is written from it.
    if (w.oom) return null;

    // Fill in total size
    const total: u32 = @intCast(w.buf.items.len);
    @memcpy(w.buf.items[size_offset..][0..4], &std.mem.toBytes(total));

    // bounded: a serialisation this process cannot finish is answered with null, and the caller
    // skips writing a cache file rather than writing a partial one - which the loader would
    // then have to decide whether to trust.
    return w.buf.toOwnedSlice(allocator) catch null;
}

/// Deserialize a compiled template from bytes. Returns null on version/hash mismatch.
pub fn deserializeTemplate(data: []const u8, expected_hash: u64) ?*CompiledTemplate {
    if (data.len < 20) return null; // minimum header size

    // A template rebuilt from the bytecode cache is allocated exactly like a
    // freshly parsed one, so it gets an arena on the same terms — otherwise
    // every cache hit would produce a template whose destroy path frees
    // nothing.
    const owns_arena = active_arena == null;
    if (owns_arena) {
        active_arena = arenaTake() orelse return null;
    }
    const my_arena = active_arena;
    var handed_off = false;
    defer if (owns_arena) {
        active_arena = null;
        // Every early return here is a rejected template — malformed bytes, a
        // hash mismatch, a limit tripped. Whatever was read so far goes back
        // with the arena instead of leaking a partial parse.
        if (!handed_off) {
            if (my_arena) |a| arenaGive(a);
        }
    };

    var r = ByteReader{ .data = data };

    // Validate magic
    const m0 = r.readU8() orelse return null;
    const m1 = r.readU8() orelse return null;
    const m2 = r.readU8() orelse return null;
    const m3 = r.readU8() orelse return null;
    if (m0 != 'H' or m1 != 'Z' or m2 != 'T' or m3 != 'C') return null;

    // Validate version
    const version = r.readU16() orelse return null;
    if (version != CACHE_FORMAT_VERSION) return null;

    _ = r.readU16(); // reserved

    // Validate source hash
    const stored_hash = r.readI64() orelse return null;
    if (@as(u64, @bitCast(stored_hash)) != expected_hash) return null;

    _ = r.readU32(); // total size (could validate)
    const node_count = r.readU32() orelse return null;
    const source_path = r.readString() orelse return null;

    // Read root nodes
    const nodes = r.readNodeArray(node_count) orelse return null;

    // Dynamic extends
    const dyn_expr = r.readExpr();
    var dyn_child_nodes: ?[]CompiledNode = null;
    const has_dcn = r.readU8() orelse 0;
    if (has_dcn != 0) {
        const dcn_count = r.readU32() orelse 0;
        dyn_child_nodes = r.readNodeArray(dcn_count);
    }

    // If any safety limit was exceeded during reading, or a node has a shape
    // no parse produces, reject the entire template
    if (r.limit_exceeded or r.malformed) return null;

    // Build template
    const tmpl = raw_allocator.create(CompiledTemplate) catch return null;
    tmpl.* = .{
        .nodes = nodes,
        .blocks = .{},
        .macros = .{},
        .source_path = source_path,
        .dynamic_extends_expr = dyn_expr,
        .dynamic_extends_child_nodes = dyn_child_nodes,
        .arena = if (owns_arena) my_arena else null,
        // Recomputed from the loaded nodes rather than stored in the cache
        // file: it is derived from them, so deriving it again is free of the
        // format change — and of a stale cache carrying a stale answer.
        .writes_root_scope = writesRootScope(nodes),
    };
    handed_off = true;

    // Rebuild block + macro indices from node tree
    indexBlocksRecursive(tmpl.nodes, &tmpl.blocks) catch {};
    for (nodes, 0..) |node, i| {
        if (node.type == .macro_def and node.block_name.len > 0) {
            tmpl.macros.put(allocator, node.block_name, i) catch {};
        }
    }

    return tmpl;
}

/// C API: _template_serialize(capsule) → bytes
pub fn py_template_serialize(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capsule: ?*c.PyObject = null;
    var source_ptr: [*c]const u8 = null;
    var source_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Os#", &capsule, &source_ptr, &source_len) == 0) return null;

    const ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_template") orelse {
        py.setInvalidCapsule("template");
        return null;
    };
    const tmpl: *const CompiledTemplate = @ptrCast(@alignCast(ptr));
    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative.
    const source = source_ptr[0..@intCast(source_len)];

    const bytes = serializeTemplate(tmpl, source) orelse {
        py.setError("Failed to serialize template", .{});
        return null;
    };
    const result = c.PyBytes_FromStringAndSize(@ptrCast(bytes.ptr), @intCast(bytes.len));
    allocator.free(bytes);
    return result;
}

/// C API: _template_deserialize(bytes, source_hash_int) → capsule or None
pub fn py_template_deserialize(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var bytes_ptr: [*c]const u8 = null;
    var bytes_len: c.Py_ssize_t = 0;
    var hash_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "y#O", &bytes_ptr, &bytes_len, &hash_obj) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple conversion,
    // which fails the call rather than returning a pointer that does not cover its length; a
    // Py_ssize_t length is non-negative.
    const data = bytes_ptr[0..@intCast(bytes_len)];
    // Extract u64 hash from Python int (may be > ssize_t max)
    const expected_hash: u64 = @bitCast(c.PyLong_AsUnsignedLongLong(hash_obj.?));
    if (expected_hash == @as(u64, @bitCast(@as(i64, -1))) and c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        return py.pyNone();
    }

    const tmpl = deserializeTemplate(data, expected_hash) orelse return py.pyNone();

    return newTemplateCapsule(tmpl);
}

/// Jinja's `mapping` test: true for dicts and dict-like objects, false for
/// lists, tuples and strings.
///
/// `PyMapping_Check` is NOT that test — it answers true for anything with
/// `__getitem__`, which includes every list. So `content is mapping` was true
/// for a content-as-list message, and such messages took the mapping branch
/// and emitted `content.text` instead of looping over the parts. Jinja checks
/// `isinstance(value, abc.Mapping)`; the C-level equivalent is a concrete
/// dict, or an object exposing `keys` — the duck-type every Mapping
/// implements and no sequence does.
fn isMappingValue(obj: *c.PyObject) bool {
    if (py.isAnyDict(obj)) return true;
    if (c.PyUnicode_Check(obj) != 0) return false;
    if (c.PyList_Check(obj) != 0 or c.PyTuple_Check(obj) != 0) return false;
    if (c.PyMapping_Check(obj) == 0) return false;
    // The OPTIONAL form, which reports a miss without raising. The old
    // `HasAttrString` swallows any exception the lookup raises, and CPython
    // 3.14 prints a warning every time it does — so once an undefined value
    // existed whose attribute access RAISES, every mapping test emitted one.
    // A harness reading that stderr through a pipe filled its buffer and the
    // child blocked forever, which looked exactly like a hang in the engine.
    var found: ?*c.PyObject = null;
    if (c.PyObject_GetOptionalAttr(obj, pynames.get(.keys), &found) < 0) {
        c.PyErr_Clear();
        return false;
    }
    if (found) |f| {
        c.Py_DecRef(f);
        return true;
    }
    return false;
}

/// Split a raw filter argument list on top-level commas, stripping quotes and
/// surrounding whitespace from each part.
///
/// Multi-argument filters keep their argument text raw (see parseFilter) so a
/// comma inside a quoted string is not mistaken for a separator; this does the
/// deferred split, honouring quotes for that reason. Returned slices borrow
/// from `raw`.
/// `quoted_out`, when given, records for each part whether the quotes this
/// strips were THERE — the difference between the literal `d` and the name
/// `d`, which the stripped text can no longer express.
fn splitFilterArgs(raw: []const u8, out: [][]const u8) usize {
    return splitFilterArgsQuoted(raw, out, null);
}

fn splitFilterArgsQuoted(raw: []const u8, out: [][]const u8, quoted_out: ?[]bool) usize {
    var count: usize = 0;
    var depth: usize = 0;
    var quote: u8 = 0;
    var start: usize = 0;
    var i: usize = 0;
    while (i <= raw.len) : (i += 1) {
        const at_end = i == raw.len;
        const ch: u8 = if (at_end) ',' else raw[i];
        if (!at_end and quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        switch (ch) {
            '\'', '"' => quote = ch,
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => if (depth > 0) {
                depth -= 1;
            },
            ',' => if (depth == 0) {
                if (count == out.len) return count;
                var part = std.mem.trim(u8, raw[start..i], " \t");
                var was_quoted = false;
                if (part.len >= 2 and (part[0] == '\'' or part[0] == '"') and part[part.len - 1] == part[0]) {
                    part = part[1 .. part.len - 1];
                    was_quoted = true;
                }
                out[count] = part;
                if (quoted_out) |q| if (count < q.len) {
                    q[count] = was_quoted;
                };
                count += 1;
                start = i + 1;
            },
            else => {},
        }
    }
    return count;
}

/// `selectattr` / `rejectattr`: filter a sequence by a test applied to one
/// ATTRIBUTE of each item rather than to the item itself.
///
///     messages | selectattr('role', 'equalto', 'user')
///     messages | rejectattr('role', 'equalto', 'user')
///     messages | selectattr('tool_calls')          -- truthiness of the attr
///
/// Previously unimplemented, so both fell through to the pass-through branch
/// and returned the input unchanged — read as an empty result once the caller
/// looped it, i.e. a silently empty loop body rather than an error.
///
/// Attribute lookup tries dict subscript before getattr, because the items are
/// almost always dicts (`{'role': 'user'}`) rather than objects.
fn applySelectRejectAttr(value: *c.PyObject, arg: ?[]const u8, invert: bool, context: ?*c.PyObject) ?*c.PyObject {
    const raw = arg orelse {
        c.Py_IncRef(value);
        return value;
    };

    var parts: [3][]const u8 = undefined;
    // bounded: one flag per part of the three-element parts array beside it, and
    // splitFilterArgsQuoted fills at most that many.
    var quoted: [3]bool = .{ false, false, false };
    const n = splitFilterArgsQuoted(raw, &parts, &quoted);
    if (n == 0) {
        c.Py_IncRef(value);
        return value;
    }
    // checked: parts is a three-element array and this reads index 1 only when the splitter
    // reported at least two parts.
    const test_name: []const u8 = if (n >= 2) parts[1] else "true";
    // checked: parts is a three-element array and this reads index 2 only when the splitter
    // reported at least three parts.
    const test_type = TestType.fromName(test_name);
    // The third argument, resolved ONCE to the value it spells (a literal or
    // a name in the context); an absent name compares as None.
    var expected: ?*c.PyObject = null;
    defer if (expected) |e| c.Py_DecRef(e);
    if (n >= 3) {
        // checked: parts and quoted are three-element arrays and n >= 3 here.
        expected = filterArgValue(parts[2], quoted[2], context) orelse blk: {
            if (c.PyErr_Occurred() != null) return filterRefused();
            break :blk py.pyNone();
        };
    }

    const attr_z = allocator.dupeSentinel(u8, parts[0], 0) catch {
        c.Py_IncRef(value);
        return value;
    };
    defer allocator.free(attr_z);

    // A FALSY input yields nothing, and does not raise. The reference guards
    // its generator with a plain `if seq:` before iterating, so `none`, `[]`
    // and `''` all come back empty — which is why a vision template asking
    // `content | selectattr('type','equalto','image')` of a message whose
    // content is null renders an empty turn rather than failing.
    const input_truth = c.PyObject_IsTrue(value);
    if (input_truth < 0 and isUndefinedValue(value)) return filterRefused();
    if (input_truth != 1) {
        c.PyErr_Clear();
        return c.PyList_New(0);
    }

    // ANY iterable, not just a list or tuple. Restricting it meant a value of
    // another shape was returned UNCHANGED — and a caller's `{% for %}` then
    // iterated the unfiltered thing. For a string that is its characters: the
    // same vision template, given content that is plain text, emitted one
    // `<image>` per CHARACTER where the reference selects none because a
    // character has no `type`. Iterating is also what makes a dict yield its
    // keys, as the reference's does.
    const iterator = c.PyObject_GetIter(value) orelse {
        c.PyErr_Clear();
        c.Py_IncRef(value);
        return value;
    };
    defer c.Py_DecRef(iterator);

    const result = c.PyList_New(0) orelse return null;
    while (c.PyIter_Next(iterator)) |item| {
        defer c.Py_DecRef(item);

        var attr_val: ?*c.PyObject = null;
        if (py.isAnyDict(item)) {
            attr_val = dictGetName(item, attr_z);
        } else {
            attr_val = if (cachedName(attr_z)) |nm| c.PyObject_GetAttr(item, nm) else null;
            if (attr_val == null) c.PyErr_Clear();
        }

        var passes = false;
        if (attr_val) |av| {
            defer c.Py_DecRef(av);
            if (expected) |want| {
                passes = argumentTestPasses(test_type, test_name, av, want) orelse {
                    c.Py_DecRef(result);
                    return filterRefused();
                };
            } else {
                passes = switch (test_type) {
                    .defined => !isUndefinedValue(av),
                    .undefined => isUndefinedValue(av),
                    .none => av == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct)),
                    .false_ => c.PyObject_IsTrue(av) == 0,
                    .string => c.PyUnicode_Check(av) != 0,
                    .number, .integer => c.PyLong_Check(av) != 0,
                    .mapping => isMappingValue(av),
                    else => c.PyObject_IsTrue(av) == 1,
                };
            }
        } else {
            // Missing attribute: only `undefined` passes.
            passes = test_type == .undefined;
        }

        if (invert) passes = !passes;
        if (passes) _ = c.PyList_Append(result, item);
    }
    return lazyFilterResult(result);
}

/// One item's sort key, honouring `attribute=` and Jinja's case folding.
///
/// A missing attribute yields None rather than the item itself. Jinja projects
/// it to an undefined, and two undefineds compare equal, so items that all lack
/// the attribute keep their original order — which is what a stable sort of
/// equal keys does here.
fn sortKeyFor(item: *c.PyObject, attr_z: ?[:0]const u8, case_sensitive: bool) *c.PyObject {
    var key: *c.PyObject = blk: {
        const a = attr_z orelse {
            c.Py_IncRef(item);
            break :blk item;
        };
        if (py.isAnyDict(item)) {
            if (dictGetName(item, a)) |b| break :blk b;
            break :blk py.pyNone();
        }
        if (cachedName(a)) |nm| {
            if (c.PyObject_GetAttr(item, nm)) |v| break :blk v;
        }
        c.PyErr_Clear();
        break :blk py.pyNone();
    };
    // Jinja's `sort` defaults to case_sensitive=False, so `['b', 'A']` sorts to
    // `['A', 'b']` and not `['A', 'b']` by codepoint. Only strings fold.
    if (!case_sensitive and c.PyUnicode_Check(key) != 0) {
        if (c.PyObject_CallMethodNoArgs(key, pynames.get(.lower))) |lowered| {
            c.Py_DecRef(key);
            key = lowered;
        } else c.PyErr_Clear();
    }
    return key;
}

/// `sort`, with the arguments Jinja actually passes it.
///
/// The old implementation was a bare `PyList_Sort` that ignored every argument.
/// `content | sort(attribute='type')` over a mapping therefore sorted the
/// mapping's KEYS alphabetically, where the reference leaves them in insertion
/// order because the projected attribute is undefined for all of them — and a
/// schema renderer downstream took a different branch for each ordering.
fn applySort(value: *c.PyObject, arg: ?[]const u8) ?*c.PyObject {
    const raw = std.mem.trim(u8, arg orelse "", " \t");

    var reverse = false;
    var case_sensitive = false;
    var attr_spec: ?[]const u8 = null;

    // The argument text is a flat `k=v, k=v` list; `sort(true)` is the one
    // positional form, and it means reverse.
    if (std.mem.eql(u8, raw, "true") or std.mem.eql(u8, raw, "True")) reverse = true;
    if (std.mem.find(u8, raw, "reverse")) |i| {
        const rest = raw[i + "reverse".len ..];
        reverse = std.mem.find(u8, rest, "rue") != null or std.mem.find(u8, rest, "1") != null;
    }
    if (std.mem.find(u8, raw, "case_sensitive")) |i| {
        const rest = raw[i + "case_sensitive".len ..];
        case_sensitive = std.mem.find(u8, rest, "rue") != null or std.mem.find(u8, rest, "1") != null;
    }
    if (std.mem.find(u8, raw, "attribute")) |i| {
        var spec = raw[i + "attribute".len ..];
        if (std.mem.findScalar(u8, spec, '=')) |eq| {
            spec = std.mem.trim(u8, spec[eq + 1 ..], " \t");
            if (std.mem.findScalar(u8, spec, ',')) |comma| spec = std.mem.trim(u8, spec[0..comma], " \t");
            if (spec.len >= 2 and (spec[0] == '\'' or spec[0] == '"') and spec[spec.len - 1] == spec[0]) {
                spec = spec[1 .. spec.len - 1];
            }
            if (spec.len > 0) attr_spec = spec;
        }
    }

    const list_copy = c.PySequence_List(value) orelse {
        return filterRefused();
    };

    if (attr_spec == null and case_sensitive) {
        if (c.PyList_Sort(list_copy) < 0) c.PyErr_Clear();
        if (reverse) _ = c.PyList_Reverse(list_copy);
        return list_copy;
    }

    const attr_z: ?[:0]const u8 = if (attr_spec) |s|
        // bounded: an attribute name that cannot be duplicated leaves attr_z null, and the sort
        // below then compares the items themselves rather than an attribute of them - which is
        // what a sort with no attribute means.
        (allocator.dupeSentinel(u8, s, 0) catch null)
    else
        null;
    defer if (attr_z) |z| allocator.free(z);

    const n = c.PyList_Size(list_copy);
    const decorated = c.PyList_New(0) orelse return list_copy;
    defer c.Py_DecRef(decorated);

    var i: c.Py_ssize_t = 0;
    while (i < n) : (i += 1) {
        // Borrowed, and the list outlives the decoration, so no incref here.
        // local: `list_copy` is the PySequence_List copy this call made and has not
        // returned yet.
        const item = c.PyList_GetItem(list_copy, i) orelse continue;
        const key = sortKeyFor(item, attr_z, case_sensitive);
        defer c.Py_DecRef(key);
        // Ties break on the ORIGINAL index so the sort is stable, and on the
        // index counted backwards when the caller asked for a reverse, so that
        // the reversal below restores the original order among equals — which
        // is what Python's `sorted(reverse=True)` does.
        const tie = if (reverse) n - 1 - i else i;
        const idx = c.PyLong_FromSsize_t(tie) orelse continue;
        defer c.Py_DecRef(idx);
        const tup = c.PyTuple_Pack(3, key, idx, item) orelse continue;
        defer c.Py_DecRef(tup);
        _ = c.PyList_Append(decorated, tup);
    }

    if (c.PyList_Size(decorated) != n or c.PyList_Sort(decorated) < 0) {
        // A key that cannot be ordered against its neighbours (a None beside a
        // string, say) leaves the input order rather than an exception: this
        // filter runs mid-render, where there is nothing useful to raise into.
        c.PyErr_Clear();
        if (reverse) _ = c.PyList_Reverse(list_copy);
        return list_copy;
    }

    const sorted = c.PyList_New(n) orelse return list_copy;
    i = 0;
    while (i < n) : (i += 1) {
        // local: `decorated` is the list this call built and sorted.
        const tup = c.PyList_GetItem(decorated, i) orelse continue;
        const item = c.PyTuple_GetItem(tup, 2) orelse continue;
        c.Py_IncRef(item);
        _ = c.PyList_SetItem(sorted, i, item);
    }
    c.Py_DecRef(list_copy);
    if (reverse) _ = c.PyList_Reverse(sorted);
    return sorted;
}

/// The rest of a slice subscript, from its first `:` through its `]`, built
/// into a `slice_expr` over `target`. `start` is the bound already read before
/// the colon, or null when the slice opens with one (`[:3]`).
///
/// start:stop:step, each optional, each a whole expression: the reference
/// reads the bounds with its expression parser, and so does this. An omitted
/// bound is a `literal_none`, which is what Python hands `slice()` for it. A
/// fourth part is refused at its colon — it used to reach the render as a
/// slice nothing could build.
fn parseSliceRest(p: *ExprParser, target: *Expr, start: ?*Expr) ParseError!*Expr {
    // bounded: a slice has exactly three parts, start:stop:step; a fourth is refused below.
    var parts = [3]?*Expr{ start, null, null };
    errdefer for (parts) |maybe| {
        if (maybe) |bound| {
            bound.deinit();
            allocator.destroy(bound);
        }
    };
    _ = try p.expect(.colon);
    if (!p.check(.colon) and !p.check(.rbracket)) parts[1] = try exprParseTernary(p);
    if (p.match(.colon)) {
        if (!p.check(.colon) and !p.check(.rbracket)) parts[2] = try exprParseTernary(p);
    }
    if (p.check(.colon)) return p.refuseHere("']' (a slice has at most three parts)");
    _ = try p.expect(.rbracket);

    for (&parts) |*bound| {
        if (bound.* != null) continue;
        const none = try allocator.create(Expr);
        none.* = makeExpr();
        none.type = .literal_none;
        bound.* = none;
    }
    const args = try allocator.alloc(*Expr, 3);
    errdefer allocator.free(args);
    for (parts, 0..) |bound, i| args[i] = bound.?;
    const expr = try allocator.create(Expr);
    expr.* = makeExpr();
    expr.type = .slice_expr;
    expr.left = target;
    expr.call_args = args;
    return expr;
}

/// Evaluate `target[start:stop:step]`.
///
/// Built as a real `PySlice` handed to `PyObject_GetItem` rather than
/// `PySequence_GetSlice`, because only the former honours a step — and a
/// NEGATIVE step is the case that matters: chat templates walk a
/// conversation backwards with `messages[::-1]`.
///
/// What the subscript raises is the render's error. The reference compiles a
/// slice to a plain Python subscript, bypassing the item lookup's fallbacks,
/// so `message.content[:15]` against a mapping raises KeyError there, and
/// slicing an UNDEFINED raises UndefinedError in every undefined mode —
/// rendering nothing would let the template continue past a value it cannot
/// handle. The one exception is the reference's own: an output made only of
/// constants is folded through the lenient item lookup (`renderOutput`).
///
/// A bound that is undefined is the interpreter's TypeError for a slice index
/// with no `__index__`, which is what the reference's `slice()` of its
/// Undefined raises.
fn evalSlice(expr: *const Expr, context: *c.PyObject) ?*c.PyObject {
    const target_expr = expr.left.?;
    // Slicing an undefined raises in every mode, as reading anything off one
    // does (`undefinedReceiver`).
    const target = evalExpr(target_expr, context) orelse return undefinedReceiver(target_expr, "a slice");
    defer c.Py_DecRef(target);

    // bounded: a slice_expr carries exactly three bounds — the parser builds
    // three and the bytecode reader refuses a slice with any other count.
    var values = [3]?*c.PyObject{ null, null, null };
    defer for (values) |maybe| {
        if (maybe) |v| c.Py_DecRef(v);
    };
    for (expr.call_args.?, 0..) |bound_expr, i| {
        const value = evalExpr(bound_expr, context) orelse {
            // Raised, or the template already refused: that error stands.
            if (!render_state.aborted and c.PyErr_Occurred() == null) raiseSliceIndexRefusal();
            abortRender();
            return null;
        };
        values[i] = value;
        if (isUndefinedValue(value)) {
            raiseSliceIndexRefusal();
            abortRender();
            return null;
        }
    }

    const slice = c.PySlice_New(values[0], values[1], values[2]) orelse {
        abortRender();
        return null;
    };
    defer c.Py_DecRef(slice);
    // A slice of markup is markup: SafeText's `__getitem__` wraps, as
    // `Markup.__getitem__` does, so `m()[1:]` is not escaped a second time.
    return c.PyObject_GetItem(target, slice) orelse {
        // Folded, a constant slice goes through the reference's lenient
        // `environment.getitem`, where a miss is an undefined: `{{ 3[1:] }}`
        // renders empty there. At run time it is a plain subscript and its
        // error stands (`renderOutput` decides which this is).
        if (render_state.folding and clearLookupMiss()) {
            noteUndefined(target, .{ .object = slice });
            return null;
        }
        abortRender();
        return null;
    };
}

/// The interpreter's own TypeError for a slice bound with no `__index__`:
/// unpacking a slice whose start is Ellipsis (which has none) raises it. The
/// message is the running interpreter's (3.15 reworded it), never a copy of
/// one version's.
fn raiseSliceIndexRefusal() void {
    const slice = c.PySlice_New(&c._Py_EllipsisObject, null, null) orelse return;
    defer c.Py_DecRef(slice);
    var start: c.Py_ssize_t = 0;
    var stop: c.Py_ssize_t = 0;
    var step: c.Py_ssize_t = 0;
    _ = c.PySlice_Unpack(slice, &start, &stop, &step);
}

/// Find `needle` in `haystack` at bracket/paren depth zero and outside string
/// literals.
///
/// Used to split the loop filter off `{% for k in d if k not in handled %}`.
/// A naive `indexOf(" if ")` would also match inside a ternary in the iterable
/// expression (`{% for x in (a if b else c) %}`) or inside a quoted string,
/// and would silently truncate the iterable.
fn findTopLevelKeyword(haystack: []const u8, needle: []const u8) ?usize {
    var depth: usize = 0;
    var quote: u8 = 0;
    var i: usize = 0;
    while (i < haystack.len) : (i += 1) {
        const ch = haystack[i];
        if (quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        switch (ch) {
            '\'', '"' => quote = ch,
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => if (depth > 0) {
                depth -= 1;
            },
            else => {},
        }
        if (depth == 0 and quote == 0 and
            i + needle.len <= haystack.len and
            std.mem.eql(u8, haystack[i..][0..needle.len], needle))
        {
            return i;
        }
    }
    return null;
}

/// Build a new list containing only the items of `iterable` for which `cond`
/// is true, with the loop variable bound so the condition can reference it.
///
/// Implements the `if` clause of `{% for x in xs if cond %}`. Returns null if
/// the sequence cannot be walked, in which case the caller keeps the original
/// (an unfilterable iterable is better rendered unfiltered than dropped).
///
/// The loop variable is bound into a COPY of the context, so a name that also
/// exists outside the loop is not clobbered for the rest of the render.
fn filterIterable(
    iterable: *c.PyObject,
    cond: *Expr,
    context: *c.PyObject,
    for_var: []const u8,
    is_unpacking: bool,
) ?*c.PyObject {
    // Unpacking (`for k, v in d.items() if ...`) needs the tuple split across
    // the names before the condition can see them. Returning null here left
    // the sequence UNTOUCHED, which is not the safe answer it reads as: an
    // unfiltered sequence renders every item, so
    // `for k, v in val.items() if v is not none` emitted the null-valued keys
    // it exists to drop, and a tool call carried `<revision></revision>` for
    // an argument the caller left unset.
    //
    // The names are split the same way the main loop splits them; the two must
    // agree about what `k, v` binds or the condition sees something the body
    // does not.
    if (is_unpacking) {
        const scope = Scope.open(context) orelse return null;
        defer scope.close();
        const scratch = scope.dict;

        const iter = c.PyObject_GetIter(iterable) orelse {
            c.PyErr_Clear();
            return null;
        };
        defer c.Py_DecRef(iter);

        const result = c.PyList_New(0) orelse return null;
        while (c.PyIter_Next(iter)) |item| {
            defer c.Py_DecRef(item);
            var names = std.mem.splitScalar(u8, for_var, ',');
            var slot: c.Py_ssize_t = 0;
            while (names.next()) |raw| {
                const name = std.mem.trim(u8, raw, " \t");
                if (name.len == 0) continue;
                if (c.PySequence_GetItem(item, slot)) |sub| {
                    defer c.Py_DecRef(sub);
                    dictSetName(scratch, name, sub);
                } else {
                    c.PyErr_Clear();
                }
                slot += 1;
            }
            var keep = false;
            if (evalExpr(cond, scratch)) |v| {
                keep = c.PyObject_IsTrue(v) == 1;
                c.Py_DecRef(v);
            }
            if (keep) _ = c.PyList_Append(result, item);
        }
        return result;
    }

    // Iterate, do not index. `{% for k in some_dict if ... %}` walks a DICT,
    // which yields keys but has no integer indexing — the previous
    // PySequence_GetItem loop failed on every element and filtered the whole
    // thing away to nothing. The main loop already uses an iterator; this path
    // has to match it or it silently disagrees about what "iterable" means.

    // The loop variable is bound here so the filter expression can see it. A
    // scope carrying just that binding is enough; copying the context to hold
    // one name was the expensive way to say it.
    const scope = Scope.open(context) orelse return null;
    defer scope.close();
    const scratch = scope.dict;

    const iter = c.PyObject_GetIter(iterable) orelse {
        c.PyErr_Clear();
        return null;
    };
    defer c.Py_DecRef(iter);

    const result = c.PyList_New(0) orelse return null;
    while (c.PyIter_Next(iter)) |item| {
        defer c.Py_DecRef(item);
        dictSetName(scratch, for_var, item);
        var keep = false;
        if (evalExpr(cond, scratch)) |v| {
            keep = c.PyObject_IsTrue(v) == 1;
            c.Py_DecRef(v);
        }
        if (keep) _ = c.PyList_Append(result, item);
    }
    return result;
}

/// Does this `set` tag body contain a top-level `=` (assignment), as opposed
/// to being a bare name introducing a capture block?
///
/// `==`, `!=`, `<=`, `>=` are comparisons, not assignment, and an `=` inside a
/// filter argument (`{% set x = y|d(a=1) %}`) is nested — so only a bare `=`
/// at depth zero counts.
fn hasTopLevelAssign(body: []const u8) bool {
    var depth: usize = 0;
    var quote: u8 = 0;
    var i: usize = 0;
    while (i < body.len) : (i += 1) {
        const ch = body[i];
        if (quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        switch (ch) {
            '\'', '"' => quote = ch,
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => if (depth > 0) {
                depth -= 1;
            },
            '=' => {
                if (depth != 0) continue;
                const next_is_eq = i + 1 < body.len and body[i + 1] == '=';
                const prev = if (i > 0) body[i - 1] else 0;
                const prev_makes_cmp = prev == '=' or prev == '!' or prev == '<' or prev == '>';
                if (!next_is_eq and !prev_makes_cmp) return true;
            },
            else => {},
        }
    }
    return false;
}

/// `{% set name %}...{% endset %}` — assign the RENDERED body to `name`.
///
/// Templates use it to build a chunk of text once and reuse it (a default
/// system prompt, a tool-definition block), which is otherwise impossible
/// without repeating the markup.
fn parseSetBlock(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    const content = tokens[pos.*].content;
    const name = std.mem.trim(u8, content[4..], " \t");
    // One name, nothing after it. `{% set x | upper %}` (a filtered capture)
    // is not supported, and it used to bind the whole text `x | upper` as a
    // name nothing could read, leaving `x` whatever it was.
    if (!isTemplateName(name)) return refuseTag("set", "captures into one name and takes nothing after it", content, name);
    pos.* += 1;
    const body = try parseNodes(tokens, pos, &.{"endset"});
    if (pos.* < tokens.len and tokens[pos.*].type == .tag and
        std.mem.eql(u8, tokens[pos.*].content, "endset"))
    {
        pos.* += 1;
    }
    return .{
        .type = .set_block,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = body,
        .block_name = "",
        .set_name = try allocator.dupe(u8, name),
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = null,
    };
}

/// Render a capture block's body into a string and bind it to the name.
///
/// Rendered into its own OutputBuffer rather than the caller's, so the body
/// text never reaches the page — the whole point is that it is captured. The
/// body was rendered under the ambient autoescape, so under autoescape the
/// captured text is already HTML and is bound as markup: `{{ x }}` writes it
/// as it stands, as the reference does. Bound as plain text it was escaped a
/// second time on output, and the page showed its own tags as `&lt;b&gt;`.
fn renderSetBlock(node: *const CompiledNode, context: *c.PyObject, depth: usize) void {
    var captured = OutputBuffer.initWithCapacity(512);
    defer captured.deinit();
    _ = renderNodes(node.children, context, &captured, depth + 1, null);

    const value = renderedText(captured.buf[0..captured.pos], captured.state.autoescape) orelse return;
    defer c.Py_DecRef(value);
    mappingSetName(context, node.set_name, value);
}

/// `{% filter upper|replace("a", "b") %}...{% endfilter %}` — render the body,
/// then pass the text through the filter chain.
///
/// The chain is parsed as ONE expression, `_|<chain>`, by the same parser a
/// `{{ }}` uses, so filter names, arguments, nested calls and strings holding
/// `|` or `,` are read exactly as they are anywhere else. What comes back must
/// be filters all the way down to that leading `_`: anything else in the
/// chain (`upper ~ 'x'`, `upper if x`, `upper is defined`) is refused, as the
/// reference refuses it. The chain is then cut into its steps, innermost
/// first, and each step's input becomes a `block_input` leaf — so the render
/// applies one filter at a time and can treat `escape` and `safe` by position,
/// which the autoescape rules need.
fn parseFilterBlock(tokens: []const Token, pos: *usize) ParseError!CompiledNode {
    const content = tokens[pos.*].content;
    const chain_text = std.mem.trim(u8, content["filter".len..], " \t\r\n");
    if (chain_text.len == 0) {
        return refuseTag("filter", "takes a filter chain after its name", content, content[content.len..]);
    }
    const source = try allocator.print("_|{s}", .{chain_text});
    defer allocator.free(source);
    const tree = try parseExpr(source);

    var steps: std.ArrayList(*Expr) = .empty;
    errdefer steps.deinit(allocator);
    var cursor = tree;
    while (cursor.type == .filter_expr) {
        try steps.append(allocator, cursor);
        cursor = cursor.left orelse break;
    }
    const leaf_is_input = cursor.type == .literal_var and cursor.var_path.parts.len == 1 and
        std.mem.eql(u8, cursor.var_path.parts[0], "_");
    if (steps.items.len == 0 or !leaf_is_input) {
        tree.deinit();
        allocator.destroy(tree);
        return refuseTag("filter", "takes only filters joined by `|`", content, chain_text);
    }
    // Innermost first: the order the filters apply.
    std.mem.reverse(*Expr, steps.items);
    cursor.deinit();
    allocator.destroy(cursor);
    for (steps.items) |step| {
        const input = try allocator.create(Expr);
        input.* = makeExpr();
        input.type = .block_input;
        step.left = input;
    }
    const chain = try allocator.create(Expr);
    chain.* = makeExpr();
    chain.type = .literal_tuple;
    chain.call_args = try steps.toOwnedSlice(allocator);

    pos.* += 1;
    const body = try parseNodes(tokens, pos, &.{"endfilter"});
    if (pos.* < tokens.len) pos.* += 1; // skip endfilter

    return .{
        .type = .filter_block,
        .text = "",
        .var_path = .{ .parts = &.{} },
        .filters = &.{},
        .if_branches = &.{},
        .for_var = "",
        .for_iter = .{ .parts = &.{} },
        .for_iter_filters = &.{},
        .for_body = &.{},
        .for_empty = &.{},
        .children = body,
        .block_name = "",
        .set_name = "",
        .macro_params = &.{},
        .macro_args = &.{},
        .expr = chain,
    };
}

/// Render a `{% filter %}` block the way the reference does.
///
/// The body renders in a scope of its own (a `{% set %}` inside it does not
/// leak out) and under the ambient autoescape setting, so a variable in it is
/// escaped exactly as it would be outside. Under autoescape the body is
/// therefore already markup: `escape` leaves it alone, where with autoescape
/// off `escape` escapes whatever reached it at that point of the chain. The
/// chain's result is written as it stands — the reference yields a filter
/// block's value without escaping it again.
///
/// A filter this engine does not implement natively is looked up among the
/// template's registered Python filters and called with the value and its
/// evaluated arguments; one found nowhere is refused by name, as the reference
/// refuses it, instead of passing the body through untouched.
fn renderFilterBlock(node: *const CompiledNode, context: *c.PyObject, out: *OutputBuffer, depth: usize) void {
    const thread_state = out.state;
    const chain = node.expr orelse return;
    const steps = chain.call_args orelse return;

    const scope = Scope.open(context) orelse {
        abortRender();
        return;
    };
    defer scope.close();

    var captured = OutputBuffer.initWithCapacity(512);
    defer captured.deinit();
    _ = renderNodes(node.children, scope.dict, &captured, depth + 1, null);
    if (thread_state.aborted) return;

    var value = py.newString(captured.buf[0..captured.pos]) orelse {
        abortRender();
        return;
    };
    var safe = thread_state.autoescape;
    for (steps) |step| {
        const filter_id = getNativeFilterId(step.str_val);
        if (filter_id == FILTER_SAFE) {
            safe = true;
            continue;
        }
        // `escape` escapes text that is not yet markup; `forceescape`
        // escapes whatever it is given. Either way the text is markup after.
        if (filter_id == FILTER_FORCEESCAPE or (filter_id == FILTER_ESCAPE and !safe and !isMarkupValue(value))) {
            const escaped = escapedStr(value) orelse {
                c.Py_DecRef(value);
                abortRender();
                return;
            };
            c.Py_DecRef(value);
            value = escaped;
            safe = true;
            continue;
        }
        if (filter_id == FILTER_ESCAPE) {
            safe = true;
            continue;
        }
        // Markup's own methods escape string arguments before using them, and
        // the reference's `replace` (under autoescape) and `format` (on
        // markup) reach them: `{% filter replace('a', '<') %}` is `&lt;` with
        // autoescape on. `Markup.replace` escapes only the REPLACEMENT — the
        // text searched for is matched as written — and `Markup % args`
        // escapes every argument. The engine has no Markup type, so the two
        // filters that route through it do that escaping here.
        const markup_method = (filter_id == FILTER_REPLACE and thread_state.autoescape and safe) or
            (filter_id == FILTER_FORMAT and safe);
        const next = if (markup_method)
            callMarkupMethod(step, value, filter_id == FILTER_FORMAT, scope.dict)
        else blk: {
            // Native or registered Python filter alike: the step is an
            // expression whose input leaf reads `block_input`, evaluated by
            // the same dispatcher every filter in an expression goes through.
            const previous = thread_state.block_input;
            thread_state.block_input = value;
            defer thread_state.block_input = previous;
            break :blk evalExpr(step, scope.dict);
        };
        c.Py_DecRef(value);
        value = next orelse {
            // A filter that raised has already taken the render down; one
            // that merely produced nothing leaves nothing to write, as the
            // same filter does in a `{{ }}`. A pending error with no abort is
            // taken into custody so it cannot surface on an unrelated call.
            if (!thread_state.aborted and c.PyErr_Occurred() != null) abortRender();
            return;
        };
        // Whether the text is still markup is the filter's to say: `upper`
        // keeps it, `title` and `striptags` return plain text.
        safe = markupAfter(filter_id, safe, value);
    }
    defer c.Py_DecRef(value);
    writeValue(value, out, false);
}

/// `default`'s fallback, from its argument text.
///
/// A quoted fallback is the string it spells; a bare one is a NAME — or a
/// path, or a number — resolved against the context
/// (`preserve_thinking | default(keep_past_thinking)`), and undefined when it
/// resolves to nothing, as the reference's is. Whether it was quoted is read
/// from the argument, never guessed: the splitter that read `'d', true` as the
/// name `d` resolved a variable called `d` in place of the literal the
/// template wrote, and a filter argument evaluated at render time arrives as
/// exactly such a literal. Falling back to the bare TEXT, as it used to, now
/// only ever meant writing a name where its value was undefined.
fn defaultFallback(raw: []const u8, arg_quoted: bool, context: *c.PyObject) ?*c.PyObject {
    // The one argument, its quotes removed when the template was parsed.
    if (arg_quoted) return py.newString(raw);
    var parts: [2][]const u8 = undefined;
    // bounded: one flag per part of the two-element parts array beside it, and
    // splitFilterArgsQuoted fills at most that many.
    var quoted: [2]bool = .{ false, false };
    const count = splitFilterArgsQuoted(raw, &parts, &quoted);
    if (count == 0) return py.newString(raw);
    if (quoted[0]) return filterArgString(parts[0], true, context);
    return resolveArgValue(parts[0], context) orelse undefinedMarker();
}

/// `replace(old, new)` on markup text, from a trailing filter's argument text:
/// the replacement is escaped unless it is markup itself, as `Markup.replace`
/// does; the text searched for is matched as written.
fn markupReplaceText(value: *c.PyObject, arg: ?[]const u8, context: *c.PyObject) ?*c.PyObject {
    const raw = arg orelse return filterRefused();
    var parts: [2][]const u8 = undefined;
    // bounded: one flag per part of the two-element parts array beside it, and
    // splitFilterArgsQuoted fills at most that many.
    var quoted: [2]bool = .{ false, false };
    if (splitFilterArgsQuoted(raw, &parts, &quoted) < 2) return filterRefused();
    const old = filterArgString(parts[0], quoted[0], context) orelse return filterRefused();
    defer c.Py_DecRef(old);
    const new = filterArgString(parts[1], quoted[1], context) orelse return filterRefused();
    defer c.Py_DecRef(new);
    const escaped_new = markupText(new) orelse return filterRefused();
    defer c.Py_DecRef(escaped_new);
    const text = softStr(value) orelse return filterRefused();
    defer c.Py_DecRef(text);
    return c.PyUnicode_Replace(text, old, escaped_new, -1) orelse filterRefused();
}

/// `format(arg)` on markup text, from a trailing filter's argument text: a
/// string argument is escaped unless it is markup, as `Markup % arg` does.
fn markupFormatText(value: *c.PyObject, arg: ?[]const u8, quoted: bool, context: *c.PyObject) ?*c.PyObject {
    const raw = arg orelse return py.incref(value);
    const item = (if (quoted) py.newString(raw) else resolveArgValue(raw, context)) orelse
        (undefinedMarker() orelse return filterRefused());
    defer c.Py_DecRef(item);
    const escaped = if (c.PyUnicode_Check(item) != 0) (markupText(item) orelse return filterRefused()) else py.incref(item);
    const one = c.PyTuple_New(1) orelse {
        c.Py_DecRef(escaped);
        return filterRefused();
    };
    defer c.Py_DecRef(one);
    _ = c.PyTuple_SetItem(one, 0, escaped); // steals
    return c.PyUnicode_Format(value, one) orelse filterRefused();
}

/// `replace` or `%`-format on a value that is markup, escaping the string
/// arguments Markup's methods escape: every one for `%`, only the replacement
/// (the second) for `replace` — which SafeText's own `replace` does, so the
/// value is called as SafeText with its arguments as they are.
fn callMarkupMethod(step: *const Expr, value: *c.PyObject, is_format: bool, context: *c.PyObject) ?*c.PyObject {
    const count: usize = if (step.call_args) |args| args.len else if (step.right != null) 1 else 0;
    // bounded: `count` is the argument count the template parser produced
    // for this one filter call, so it is bounded by the template source.
    const py_args = c.PyTuple_New(@intCast(count)) orelse return filterRefused();
    defer c.Py_DecRef(py_args);
    var i: usize = 0;
    while (i < count) : (i += 1) {
        const arg_expr = if (step.call_args) |args| args[i] else step.right.?;
        const raw = evalExpr(arg_expr, context) orelse (undefinedMarker() orelse return filterRefused());
        const arg = if (is_format and c.PyUnicode_Check(raw) != 0) blk: {
            var escaped_out = OutputBuffer.initWithCapacity(64);
            defer escaped_out.deinit();
            writeValue(raw, &escaped_out, true);
            c.Py_DecRef(raw);
            break :blk py.newString(escaped_out.buf[0..escaped_out.pos]) orelse return filterRefused();
        } else raw;
        // bounded: i indexes the tuple sized from this same argument count
        _ = c.PyTuple_SetItem(py_args, @intCast(i), arg); // steals
    }
    if (is_format) return c.PyUnicode_Format(value, py_args) orelse filterRefused();
    // A value the filter block marked markup by position is plain text here.
    const receiver = if (isSafeText(value)) py.incref(value) else (newSafeText(value) orelse return filterRefused());
    defer c.Py_DecRef(receiver);
    const method = c.PyObject_GetAttr(receiver, pynames.get(.replace)) orelse return filterRefused();
    defer c.Py_DecRef(method);
    return c.PyObject_CallObject(method, py_args) orelse filterRefused();
}

/// A filter that exists nowhere: not native, not registered. The reference's
/// refusal, in its words.
fn refuseFilterName(name: []const u8) ?*c.PyObject {
    py.setError(
        "TemplateAssertionError: No filter named '{s}'.",
        .{quotablePrefix(name, REFUSED_NAME_MAX)},
    );
    return filterRefused();
}

/// `"%s %s" | format(a, b)` — Python's `%` operator, with the arguments
/// evaluated as expressions rather than recovered from text.
fn applyFormatFilter(value: *c.PyObject, args: []const *Expr, context: *c.PyObject) ?*c.PyObject {
    // `'%(name)s'|format(name=x)` formats against a MAPPING, as the
    // reference's `format` does with keyword arguments — and, like it, refuses
    // a call that mixes the two, since `%` takes one or the other. A keyword
    // argument used to arrive as the string `name=<value>`, formatted as if it
    // were a positional one.
    var keywords: usize = 0;
    for (args) |arg_expr| {
        if (arg_expr.type == .filter_kwarg) keywords += 1;
    }
    if (keywords > 0) {
        if (keywords != args.len) {
            py.setError("FilterArgumentError: can't handle positional and keyword arguments at the same time", .{});
            return filterRefused();
        }
        const mapping = c.PyDict_New() orelse return filterRefused();
        defer c.Py_DecRef(mapping);
        for (args) |arg_expr| {
            const item = evalExpr(arg_expr.left.?, context) orelse blk: {
                if (render_state.aborted) return null;
                break :blk undefinedMarker() orelse return filterRefused();
            };
            defer c.Py_DecRef(item);
            dictSetName(mapping, arg_expr.str_val, item);
        }
        return c.PyUnicode_Format(value, mapping) orelse filterRefused();
    }
    // checked: args is the parsed argument list this process is holding in memory, so its
    // length is a non-negative usize far inside Py_ssize_t.
    const tuple = c.PyTuple_New(@intCast(args.len)) orelse {
        c.Py_IncRef(value);
        return value;
    };
    defer c.Py_DecRef(tuple);
    for (args, 0..) |arg_expr, i| {
        // An argument that does not resolve is the UNDEFINED, which formats as
        // nothing. None formats as the four characters "None", which is a
        // different and wrong answer — and one that reads like real content.
        const item = evalExpr(arg_expr, context) orelse
            (undefinedMarker() orelse py.pyNone());
        // bounded: i indexes the tuple sized from this same args slice (steals)
        _ = c.PyTuple_SetItem(tuple, @intCast(i), item);
    }
    const formatted = c.PyUnicode_Format(value, tuple) orelse {
        // A specifier the arguments do not satisfy is the template's error;
        // clearing keeps it out of the next unrelated C-API call.
        return filterRefused();
    };
    return formatted;
}

/// The `tojson` filter's result, built from the JSON text it produced.
///
/// HTML-safe JSON, but only where the output is going into HTML.
///
/// Jinja's own `tojson` escapes `< > & '` into \uXXXX form so that
/// `{{ x|tojson }}` inside a <script> block cannot be terminated by a
/// "</script>" payload. The escapes stay valid JSON, unlike HTML entities,
/// which would corrupt the string value.
///
/// HuggingFace REPLACES that filter with a plain `json.dumps`, and a chat
/// template renders into a prompt rather than a page: with the escaping on,
/// the apostrophe in "What's the weather" reached the model as its
/// six-character escape, inside the tool schema the model was trained to
/// read. Autoescape is exactly the setting that says where the output is
/// going, so it decides this too — a web template keeps the protection, a
/// prompt gets its bytes.
///
/// This sits between the serializer and the result because BOTH serializers
/// feed it: the native writer for the plain `|tojson`, and `json.dumps` for a
/// call carrying keyword arguments or a value the writer would not name. One
/// escaping pass, applied to whichever text arrived, is what keeps the two
/// from drifting apart.
fn tojsonText(text: []const u8) ?*c.PyObject {
    if (!render_state.autoescape) return py.newString(text);
    var jbuf = std.ArrayList(u8).empty;
    defer jbuf.deinit(allocator);
    // The destination is a growable list, not a fixed buffer, so nothing is
    // written out of bounds; an allocation that fails is a MemoryError, never
    // JSON with a character left out.
    tojsonEscape(&jbuf, text) catch return c.PyErr_NoMemory();
    return py.newString(jbuf.items);
}

fn tojsonEscape(jbuf: *std.ArrayList(u8), text: []const u8) error{OutOfMemory}!void {
    for (text) |ch| {
        switch (ch) {
            '<' => try jbuf.appendSlice(allocator, "\\u003c"),
            '>' => try jbuf.appendSlice(allocator, "\\u003e"),
            '&' => try jbuf.appendSlice(allocator, "\\u0026"),
            '\'' => try jbuf.appendSlice(allocator, "\\u0027"),
            else => try jbuf.append(allocator, ch),
        }
    }
}

/// The keyword arguments a `tojson(...)` call is made with.
///
/// Accepts `indent=N`, `ensure_ascii=`, `sort_keys=` and `separators=`, in any
/// order, comma separated. Returns null when there is nothing to pass, so the
/// common no-argument `|tojson` keeps its plain positional call. Unrecognised
/// keys are ignored rather than raising: a template that passes an option this
/// does not model should still render, just without that option.
///
/// No DEFAULTS are added here. The reference this engine matches is the filter
/// HuggingFace installs, which REPLACES Jinja's built-in — no HTML escaping,
/// `ensure_ascii=False`, `sort_keys=False`. Jinja's own filter sorts keys, so
/// anything compared against a stock `jinja2.Environment` will disagree about
/// the key order of every tool schema; that is a difference between two
/// references, not a defect in either.
fn buildTojsonKwargs(arg: ?[]const u8) ?*c.PyObject {
    const raw = arg orelse return null;
    if (std.mem.findScalar(u8, raw, '=') == null) return null;

    var parts: [4][]const u8 = undefined;
    // splitFilterArgs strips quotes, which is right for string arguments and
    // harmless here since these values are ints and booleans.
    const n = splitFilterArgs(raw, &parts);
    if (n == 0) return null;

    var dict: ?*c.PyObject = null;
    var i: usize = 0;
    while (i < n) : (i += 1) {
        const eq = std.mem.findScalar(u8, parts[i], '=') orelse continue;
        const key = std.mem.trim(u8, parts[i][0..eq], " \t");
        const val = std.mem.trim(u8, parts[i][eq + 1 ..], " \t");

        const value_obj: ?*c.PyObject = blk: {
            // `separators=(',', ':')` — a two-element tuple of strings, which
            // templates use to emit COMPACT json with no spaces after the
            // separators. Ignoring it produced valid JSON with different
            // bytes, which fails an exact-output comparison.
            if (val.len >= 2 and val[0] == '(' and val[val.len - 1] == ')') {
                var sep_parts: [2][]const u8 = undefined;
                const sep_n = splitFilterArgs(val[1 .. val.len - 1], &sep_parts);
                if (sep_n != 2) break :blk null;
                const tup = c.PyTuple_New(2) orelse break :blk null;
                const item0 = py.newString(sep_parts[0]) orelse {
                    c.Py_DecRef(tup);
                    break :blk null;
                };
                const item1 = py.newString(sep_parts[1]) orelse {
                    c.Py_DecRef(item0);
                    c.Py_DecRef(tup);
                    break :blk null;
                };
                // PyTuple_SetItem steals both references.
                _ = c.PyTuple_SetItem(tup, 0, item0);
                _ = c.PyTuple_SetItem(tup, 1, item1);
                break :blk tup;
            }
            if (std.mem.eql(u8, val, "True") or std.mem.eql(u8, val, "true")) {
                break :blk py.pyTrue();
            }
            if (std.mem.eql(u8, val, "False") or std.mem.eql(u8, val, "false")) {
                break :blk py.pyFalse();
            }
            if (std.mem.eql(u8, val, "None") or std.mem.eql(u8, val, "none")) {
                break :blk py.pyNone();
            }
            const num = std.fmt.parseInt(c_long, val, 10) catch break :blk null;
            break :blk c.PyLong_FromLong(num);
        };
        const v = value_obj orelse continue;
        defer c.Py_DecRef(v);

        if (!std.mem.eql(u8, key, "indent") and
            !std.mem.eql(u8, key, "ensure_ascii") and
            !std.mem.eql(u8, key, "sort_keys") and
            !std.mem.eql(u8, key, "separators"))
        {
            continue;
        }
        if (dict == null) dict = c.PyDict_New();
        const d = dict orelse return null;
        dictSetName(d, key, v);
    }
    return dict;
}

/// Find a tag's closing delimiter, ignoring occurrences inside STRING LITERALS.
///
/// A plain `indexOf` ends the tag at the first `}}` it sees, including one
/// written inside a quoted string. Templates that document their own output
/// format do exactly that:
///
///     {{- '<TOOLCALL>[{{"name": "tool_name1"}}]</TOOLCALL>' -}}
///
/// The tag was cut in the middle of the literal, so the rest of the string
/// leaked into the page as template source (`' -}}` and friends) and the
/// documented format came out mangled.
///
/// Comments have no expression grammar — `{# ... #}` may legitimately contain
/// an apostrophe — so quote tracking is applied only to `{{ }}` and `{% %}`.
fn findCloseDelimiter(haystack: []const u8, close_delim: []const u8, tag_type: TokenType) ?usize {
    if (tag_type == .comment) {
        return std.mem.find(u8, haystack, close_delim);
    }
    var quote: u8 = 0;
    // Open brackets, as the reference's lexer balances them: a closing
    // delimiter counts only outside every `(`, `[` and `{`, so the `}}` that
    // ends `{{ {'a': {'b': 1}} }}`'s inner dict is two braces, not the tag's
    // end.
    var depth: usize = 0;
    var i: usize = 0;
    while (i < haystack.len) : (i += 1) {
        const ch = haystack[i];
        if (quote != 0) {
            if (ch == '\\') {
                i += 1;
            } else if (ch == quote) {
                quote = 0;
            }
            continue;
        }
        if (ch == '\'' or ch == '"') {
            quote = ch;
            continue;
        }
        if (depth == 0 and i + close_delim.len <= haystack.len and
            std.mem.eql(u8, haystack[i..][0..close_delim.len], close_delim))
        {
            return i;
        }
        switch (ch) {
            '(', '[', '{' => depth += 1,
            ')', ']', '}' => depth -|= 1,
            else => {},
        }
    }
    // Unterminated quote or bracket: fall back to the naive scan rather than
    // declaring the whole rest of the file to be one tag.
    return std.mem.find(u8, haystack, close_delim);
}

/// Collect macro definitions nested inside control-flow bodies.
///
/// Recurses through the containers a macro can legally hide in. Only the
/// NAMES matter to the caller, which appends a clone of each to the top-level
/// node list so the macro index can address it.
fn collectNestedMacros(
    nodes: []const CompiledNode,
    out: *std.ArrayList(CompiledNode),
    depth: usize,
    /// True for the template's own top-level list. A macro found there is
    /// ALREADY indexable and must not be cloned — doing so appended a second
    /// copy of every ordinary macro, doubling the work and leaving the index
    /// pointing at the duplicate rather than the original.
    top_level: bool,
) void {
    // The parser refuses nesting past MAX_PARSE_DEPTH, and this walk does not
    // enter includes, so a tree it is handed is never deeper than that. The
    // stop used to be 32: a macro defined 33 to 64 blocks deep was never
    // hoisted, and every call to it rendered nothing.
    if (depth > MAX_PARSE_DEPTH) return;
    for (nodes) |node| {
        switch (node.type) {
            .if_block => {
                for (node.if_branches) |branch| {
                    collectNestedMacros(branch.body, out, depth + 1, false);
                }
            },
            .for_block => {
                collectNestedMacros(node.for_body, out, depth + 1, false);
                collectNestedMacros(node.for_empty, out, depth + 1, false);
            },
            .block_def, .with_block, .autoescape_block, .trans_block, .set_block, .filter_block => {
                collectNestedMacros(node.children, out, depth + 1, false);
            },
            .macro_def => {
                if (!top_level and node.block_name.len > 0) {
                    const cloned = deepCloneNodes(&.{node});
                    if (cloned.len == 1) out.append(allocator, cloned[0]) catch {};
                    if (cloned.len > 0) allocator.free(cloned);
                }
                // A macro body may itself define macros; those are nested no
                // matter where the enclosing macro lives.
                collectNestedMacros(node.children, out, depth + 1, false);
            },
            else => {},
        }
    }
}

/// Append clones of every nested macro definition to the top-level node list.
///
/// Returns the original slice untouched when there are none, so the common
/// template pays only one tree walk and no reallocation.
fn hoistNestedMacros(nodes: []CompiledNode) ![]CompiledNode {
    var found: std.ArrayList(CompiledNode) = .empty;
    defer found.deinit(allocator);
    collectNestedMacros(nodes, &found, 0, true);
    if (found.items.len == 0) return nodes;

    var combined: std.ArrayList(CompiledNode) = .empty;
    try combined.appendSlice(allocator, nodes);
    try combined.appendSlice(allocator, found.items);
    allocator.free(nodes);
    return combined.toOwnedSlice(allocator);
}

// ── Which parts of `loop` a for-body actually needs ─────────────────────────
//
// Building the loop object is the single most expensive thing a for-loop does
// per iteration: a dict, six writes, two PyLong allocations, plus a sequence
// lookahead for `nextitem`. Bodies that never mention `loop` — the majority —
// should pay none of it.

const LOOP_USES_NONE: u8 = 0;
const LOOP_USES_BASIC: u8 = 1; // index/first/last/length/revindex
const LOOP_USES_NEXTITEM: u8 = 2;
const LOOP_USES_PREVITEM: u8 = 4;
// `cycle` and `changed` are separate because they are the only fields that
// must be CONSTRUCTED — a PyCFunction each, per loop. Folding them into BASIC
// meant every `{% for %}` whose body says `loop.index` also built two
// callables it would never call.
const LOOP_USES_CYCLE: u8 = 8;
const LOOP_USES_CHANGED: u8 = 16;
const LOOP_USES_ALL: u8 = LOOP_USES_BASIC | LOOP_USES_NEXTITEM | LOOP_USES_PREVITEM |
    LOOP_USES_CYCLE | LOOP_USES_CHANGED;

/// Does this variable path read the loop object, and which field?
fn loopUsageOfPath(path: *const VarPath) u8 {
    if (path.parts.len == 0) return LOOP_USES_NONE;
    const first = path.parts[0];
    // The parser folds subscripts and no-arg calls into the part text, so a
    // prefix match catches `loop`, `loop()` and `loop[0]` alike.
    if (!std.mem.startsWith(u8, first, "loop")) return LOOP_USES_NONE;
    if (first.len > 4 and first[4] != '(' and first[4] != '[') return LOOP_USES_NONE;

    var flags: u8 = LOOP_USES_BASIC;
    if (path.parts.len > 1) {
        const field = path.parts[1];
        if (std.mem.startsWith(u8, field, "nextitem")) flags |= LOOP_USES_NEXTITEM;
        if (std.mem.startsWith(u8, field, "previtem")) flags |= LOOP_USES_PREVITEM;
        // `cycle` and `changed` are callables that have to be BUILT — two
        // PyCFunction objects per loop, which a profile found being created
        // for loops that never mention them. They get their own bits so the
        // common `loop.index` / `loop.last` body stops paying for them.
        if (std.mem.startsWith(u8, field, "cycle")) flags |= LOOP_USES_CYCLE;
        if (std.mem.startsWith(u8, field, "changed")) flags |= LOOP_USES_CHANGED;
    } else {
        // A bare `loop` could be handed anywhere; assume everything.
        flags = LOOP_USES_ALL;
    }
    return flags;
}

fn loopUsageOfExpr(expr: ?*const Expr, depth: usize) u8 {
    const e = expr orelse return LOOP_USES_NONE;
    if (depth > 32) return LOOP_USES_ALL; // too deep to reason about: be safe
    var flags = loopUsageOfPath(&e.var_path);
    // A call may pass `loop` on to something this scan cannot follow.
    if (e.type == .func_call) flags = LOOP_USES_ALL;
    flags |= loopUsageOfExpr(e.left, depth + 1);
    flags |= loopUsageOfExpr(e.right, depth + 1);
    flags |= loopUsageOfExpr(e.ternary_false, depth + 1);
    if (e.call_args) |args| {
        for (args) |a| flags |= loopUsageOfExpr(a, depth + 1);
    }
    return flags;
}

/// Scan a for-body for references to `loop`.
///
/// Errs toward LOOP_USES_ALL whenever the body hands control somewhere the
/// scan cannot follow — a macro call, an include — because those see the same
/// context and could read `loop` from it. A false "needed" only costs the work
/// that was already being done; a false "not needed" would be a correctness
/// bug.
fn scanLoopUsage(nodes: []const CompiledNode, depth: usize) u8 {
    if (depth > 32) return LOOP_USES_ALL;
    var flags: u8 = LOOP_USES_NONE;
    for (nodes) |node| {
        switch (node.type) {
            .macro_call, .include, .dynamic_include, .recursive_include, .call_block, .super_call => {
                return LOOP_USES_ALL;
            },
            else => {},
        }
        flags |= loopUsageOfPath(&node.var_path);
        flags |= loopUsageOfPath(&node.for_iter);
        flags |= loopUsageOfExpr(node.expr, 0);
        flags |= loopUsageOfExpr(node.for_filter, 0);
        for (node.if_branches) |branch| {
            flags |= loopUsageOfExpr(branch.condition_expr, 0);
            flags |= scanLoopUsage(branch.body, depth + 1);
        }
        flags |= scanLoopUsage(node.for_body, depth + 1);
        flags |= scanLoopUsage(node.for_empty, depth + 1);
        flags |= scanLoopUsage(node.children, depth + 1);
        if (flags == LOOP_USES_ALL) return flags; // nothing more to learn
    }
    return flags;
}

// ── Which special names a macro body reads ──────────────────────────────────
//
// The reference gives a macro three names it never declared, and only when its
// body reads them: `caller` (the body of the `{% call %}` block that invoked
// it), `varargs` (the positional arguments past its parameters) and `kwargs`
// (the keyword arguments that name none of them). A macro that reads none of
// them refuses a call that passes such an argument — `{% call m() %}` to a
// macro that never calls `caller()` is the reference's TypeError, not a render
// with the block silently thrown away.
//
// Errs toward "reads it": a false "reads it" only accepts a call the reference
// refuses, as every call was accepted before; a false "does not" would refuse
// a call the reference renders.

const MACRO_USES_CALLER: u8 = 1;
const MACRO_USES_VARARGS: u8 = 2;
const MACRO_USES_KWARGS: u8 = 4;
const MACRO_USES_ALL: u8 = MACRO_USES_CALLER | MACRO_USES_VARARGS | MACRO_USES_KWARGS;

fn isNameByte(ch: u8) bool {
    return std.ascii.isAlphanumeric(ch) or ch == '_' or ch >= 0x80;
}

/// The special names read as NAMES in source text: every identifier not
/// preceded by `.` (an attribute is never a name). A string literal that
/// spells one counts too — the conservative direction.
fn macroSpecialsInText(text: []const u8) u8 {
    var flags: u8 = 0;
    var i: usize = 0;
    while (i < text.len) {
        if (!isNameByte(text[i])) {
            i += 1;
            continue;
        }
        const start = i;
        while (i < text.len and isNameByte(text[i])) i += 1;
        if (start > 0 and text[start - 1] == '.') continue;
        const word = text[start..i];
        if (std.mem.eql(u8, word, "caller")) flags |= MACRO_USES_CALLER;
        if (std.mem.eql(u8, word, "varargs")) flags |= MACRO_USES_VARARGS;
        if (std.mem.eql(u8, word, "kwargs")) flags |= MACRO_USES_KWARGS;
    }
    return flags;
}

fn macroSpecialsInPath(path: *const VarPath) u8 {
    var flags: u8 = 0;
    for (path.parts, 0..) |part, i| {
        // The first part is a name; a later one is an attribute, except for
        // the subscripts and calls folded into its text.
        if (i == 0) {
            flags |= macroSpecialsInText(part);
        } else if (std.mem.findAny(u8, part, "[(")) |open| {
            flags |= macroSpecialsInText(part[open..]);
        }
    }
    return flags;
}

fn macroSpecialsInFilters(filters: []const FilterSpec) u8 {
    var flags: u8 = 0;
    for (filters) |*f| {
        if (f.arg) |arg| {
            if (!f.arg_quoted) flags |= macroSpecialsInText(arg);
        }
    }
    return flags;
}

fn macroSpecialsInExpr(expr: ?*const Expr, depth: usize) u8 {
    const e = expr orelse return 0;
    if (depth > 64) return MACRO_USES_ALL;
    var flags: u8 = 0;
    // `str_val` holds a string literal's text, an attribute, filter, test or
    // keyword NAME, or a big integer's digits — never a name that is read.
    if (e.type == .literal_var) flags |= macroSpecialsInPath(&e.var_path);
    flags |= macroSpecialsInExpr(e.left, depth + 1);
    flags |= macroSpecialsInExpr(e.right, depth + 1);
    flags |= macroSpecialsInExpr(e.ternary_false, depth + 1);
    if (e.call_args) |args| {
        for (args) |a| flags |= macroSpecialsInExpr(a, depth + 1);
    }
    return flags;
}

/// The special names a macro body reads, anywhere in it: the reference's
/// scan descends into nested calls and macros as well.
fn macroSpecialsOf(nodes: []const CompiledNode, depth: usize) u8 {
    if (depth > 64) return MACRO_USES_ALL;
    var flags: u8 = 0;
    for (nodes) |*node| {
        // A text node's text is output, never read as a name; every other
        // node that carries text carries source.
        if (node.type != .text) flags |= macroSpecialsInText(node.text);
        // The macro a `{% call %}` names is read as a name.
        if (node.type == .call_block) flags |= macroSpecialsInText(node.block_name);
        flags |= macroSpecialsInPath(&node.var_path);
        flags |= macroSpecialsInPath(&node.for_iter);
        flags |= macroSpecialsInFilters(node.filters);
        flags |= macroSpecialsInFilters(node.for_iter_filters);
        for (node.macro_params) |*p| {
            if (p.default_val) |d| flags |= macroSpecialsInText(d);
        }
        for (node.macro_args) |a| flags |= macroSpecialsInText(a);
        flags |= macroSpecialsInExpr(node.expr, 0);
        flags |= macroSpecialsInExpr(node.for_filter, 0);
        for (node.if_branches) |*branch| {
            flags |= macroSpecialsInExpr(branch.condition_expr, 0);
            flags |= macroSpecialsOf(branch.body, depth + 1);
        }
        flags |= macroSpecialsOf(node.for_body, depth + 1);
        flags |= macroSpecialsOf(node.for_empty, depth + 1);
        flags |= macroSpecialsOf(node.children, depth + 1);
        if (node.super_children) |sc| flags |= macroSpecialsOf(sc, depth + 1);
        if (flags == MACRO_USES_ALL) return flags;
    }
    return flags;
}

/// _template_alloc_stats() -> (allocs, frees, bytes) for THIS thread.
///
/// Exists so "no allocations on the hot path" is a measured property rather
/// than an aspiration: benchmarks report allocations-per-render next to
/// nanoseconds, and a regression test can assert a render allocates nothing.
pub fn py_template_alloc_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.Py_BuildValue(
        "KKKKKK",
        alloc_count,
        free_count,
        alloc_bytes,
        free_bytes,
        live_bytes,
        peak_live_bytes,
    );
}

/// _template_alloc_reset() — zero this thread's allocation counters.
pub fn py_template_alloc_reset(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    alloc_count = 0;
    free_count = 0;
    alloc_bytes = 0;
    free_bytes = 0;
    // live_bytes is NOT zeroed: it describes memory that is still held, and
    // pretending otherwise would make the next peak reading meaningless.
    // The peak restarts from the current live level.
    peak_live_bytes = live_bytes;
    return py.pyNone();
}

/// TEST-ONLY: _test_template_fail_allocs_after(n) -> previous. From now on,
/// on this thread, the template engine's next `n` allocations succeed and
/// every later one fails; -1 turns the failure off. Returns the setting it
/// replaced, so a test can put it back.
pub fn py_test_template_fail_allocs_after(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var n: c_longlong = -1;
    if (c.PyArg_ParseTuple(args, "L", &n) == 0) return null;
    if (n < -1) {
        py.setValueError("_test_template_fail_allocs_after: n must be -1 or a count, got {d}", .{n});
        return null;
    }
    const previous = fail_allocs_after;
    fail_allocs_after = n;
    return c.PyLong_FromLongLong(previous);
}

// ── Output-buffer pool ──────────────────────────────────────────────────────
//
// Rendering is the operation a server repeats thousands of times a second, and
// it used to begin with a 4 KB malloc and end with a free. The buffers are
// interchangeable and short-lived, which is exactly the shape a pool suits.
//
// Per-thread, so there is no lock and no contention under free-threading. The
// slot count covers nesting (a macro or an include renders into its own
// buffer while the outer one is live); beyond that depth the extra buffers are
// simply freed, which is the old behaviour rather than a failure.
//
// Oversized buffers are NOT kept: a single huge render would otherwise pin its
// peak for the life of the thread. Anything above the cap is returned to the
// allocator, so memory tracks recent demand instead of the worst case ever
// seen.

/// Recycled output buffers, one pool per thread.
///
/// The slots and the count live INSIDE the pool rather than beside each other
/// as two thread-local globals. A thread-local access on macOS is a call into
/// `tlv_get_addr`, and the scan below touched both variables on every
/// iteration; reaching the pool once and working through that pointer is one
/// call for the whole operation. Profiling a render put 4% of all native
/// samples in exactly this.
const BufferPool = struct {
    const SLOTS = 8;
    /// 1 MB — keep a buffer up to this size, give anything larger back.
    const MAX_BYTES = 1 << 20;

    slots: [SLOTS][]u8 = @splat(&.{}),
    len: usize = 0,

    /// A pooled buffer of at least `cap` bytes, or null to allocate fresh.
    ///
    /// Takes the LARGEST buffer that fits, not the first found. Taking the
    /// first meant a render whose output had previously grown a buffer to
    /// 32 KB could be handed a 4 KB one instead, grow it again, and hand back
    /// two — re-growing on EVERY render and leaving the allocation count
    /// stubbornly at one per render. Preferring the largest keeps a grown
    /// buffer matched to the workload that grew it.
    fn take(self: *BufferPool, cap: usize) ?[]u8 {
        var best: ?usize = null;
        var i: usize = 0;
        while (i < self.len) : (i += 1) {
            if (self.slots[i].len < cap) continue;
            if (best == null or self.slots[i].len > self.slots[best.?].len) best = i;
        }
        const idx = best orelse return null;
        const found = self.slots[idx];
        self.slots[idx] = self.slots[self.len - 1];
        self.len -= 1;
        return found;
    }

    /// Take a buffer back, or free it when the pool cannot keep it.
    fn give(self: *BufferPool, buf: []u8) void {
        if (self.len < SLOTS and buf.len <= MAX_BYTES) {
            self.slots[self.len] = buf;
            self.len += 1;
            return;
        }
        allocator.free(buf);
    }

    /// Release every pooled buffer, so a teardown that runs it does not report
    /// the pool as a leak.
    fn drain(self: *BufferPool) void {
        var i: usize = 0;
        while (i < self.len) : (i += 1) {
            allocator.free(self.slots[i]);
            self.slots[i] = &.{};
        }
        self.len = 0;
    }
};

threadlocal var buffer_pool: BufferPool = .{};

pub fn bufferPoolDrain() void {
    buffer_pool.drain();
}

// ── strftime_now ────────────────────────────────────────────────────────────
//
// Chat templates put the date in the system prompt, so `strftime_now` runs on
// the render path — and routed through Python it is expensive out of all
// proportion to what it does. Profiling one corpus template put 891 of 4841
// samples in `date_strftime` and below: a Python call, `datetime.now()`,
// `wcsftime_l`, and then `tzset` on EVERY call, which reads the `TZ`
// environment variable under a process-wide lock and polls the timezone
// notification service. Locks, on the render path, in a free-threaded build.
//
// The broken-down local time is computed at most once a second and reused. DST
// and the zone still come from libc, so the answer is the one `localtime` would
// give; what goes away is doing that work per call.
//
// Directives outside the set below return null, and the caller falls back to
// Python — a wrong date is far worse than a slow one.

const MONTH_ABBR = [_][]const u8{
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
};
const MONTH_FULL = [_][]const u8{
    "January", "February", "March",     "April",   "May",      "June",
    "July",    "August",   "September", "October", "November", "December",
};
const DAY_ABBR = [_][]const u8{ "Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat" };
const DAY_FULL = [_][]const u8{
    "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
};

/// Local time for now, from libc, recomputed when the second changes — the
/// once-a-second clock `time_ops` keeps per thread, shared with
/// `_time_local_today`.
const localNow = time_ops.localNow;

fn appendTwoDigits(buf: *std.ArrayList(u8), value: c_int) error{OutOfMemory}!void {
    const v: u32 = @intCast(@max(0, value));
    try buf.appendSlice(allocator, &.{ '0' + @as(u8, @intCast((v / 10) % 10)), '0' + @as(u8, @intCast(v % 10)) });
}

/// `strftime(fmt)` over the current local time, or null for a directive this
/// does not implement.
fn strftimeNow(fmt: []const u8, out: *std.ArrayList(u8)) bool {
    const tm = localNow() orelse return false;
    var i: usize = 0;
    while (i < fmt.len) : (i += 1) {
        if (fmt[i] != '%') {
            out.append(allocator, fmt[i]) catch return false;
            continue;
        }
        i += 1;
        if (i >= fmt.len) return false; // trailing '%' — let Python decide
        switch (fmt[i]) {
            '%' => out.append(allocator, '%') catch return false,
            'Y' => {
                // bounded: a four-digit year; bufPrint refuses rather than writing a partial
                // one, and the catch abandons the format.
                var nbuf: [16]u8 = undefined;
                // bounded: the decimal form of an i64 is at most twenty digits and a sign, and
                // bufPrint refuses rather than writing a partial number.
                const s = std.mem.print(&nbuf, "{d}", .{tm.tm_year + 1900}) catch return false;
                out.appendSlice(allocator, s) catch return false;
            },
            'y' => appendTwoDigits(out, @mod(tm.tm_year, 100)) catch return false,
            'm' => appendTwoDigits(out, tm.tm_mon + 1) catch return false,
            'd' => appendTwoDigits(out, tm.tm_mday) catch return false,
            'H' => appendTwoDigits(out, tm.tm_hour) catch return false,
            'M' => appendTwoDigits(out, tm.tm_min) catch return false,
            'S' => appendTwoDigits(out, tm.tm_sec) catch return false,
            'I' => appendTwoDigits(out, blk: {
                const h = @mod(tm.tm_hour, 12);
                break :blk if (h == 0) 12 else h;
            }) catch return false,
            'p' => out.appendSlice(allocator, if (tm.tm_hour < 12) "AM" else "PM") catch return false,
            'b' => {
                if (tm.tm_mon < 0 or tm.tm_mon > 11) return false;
                out.appendSlice(allocator, MONTH_ABBR[@intCast(tm.tm_mon)]) catch return false;
            },
            'B' => {
                if (tm.tm_mon < 0 or tm.tm_mon > 11) return false;
                out.appendSlice(allocator, MONTH_FULL[@intCast(tm.tm_mon)]) catch return false;
            },
            'a' => {
                if (tm.tm_wday < 0 or tm.tm_wday > 6) return false;
                out.appendSlice(allocator, DAY_ABBR[@intCast(tm.tm_wday)]) catch return false;
            },
            'A' => {
                if (tm.tm_wday < 0 or tm.tm_wday > 6) return false;
                out.appendSlice(allocator, DAY_FULL[@intCast(tm.tm_wday)]) catch return false;
            },
            'j' => {
                const doy: u32 = @intCast(@max(0, tm.tm_yday) + 1);
                // bounded: a three-digit day of year; bufPrint refuses rather than writing a
                // partial one.
                var nbuf: [8]u8 = undefined;
                // bounded: three digits, and bufPrint refuses rather than overruns.
                const s = std.mem.print(&nbuf, "{d:0>3}", .{doy}) catch return false;
                out.appendSlice(allocator, s) catch return false;
            },
            // Anything else — %Z, %z, %c, %x, locale-dependent forms, the
            // platform's `%-d` extensions — is Python's to answer.
            else => return false,
        }
    }
    return true;
}

/// _template_strftime_now(fmt) → str, or None when the format needs Python.
pub fn py_template_strftime_now(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var fmt_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &fmt_obj) == 0) return null;
    const obj = fmt_obj orelse return py.pyNone();
    if (c.PyUnicode_Check(obj) == 0) return py.pyNone();
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(obj, &len) orelse return null;

    var buf: std.ArrayList(u8) = .empty;
    defer buf.deinit(allocator);
    if (!strftimeNow(ptr[0..@intCast(len)], &buf)) return py.pyNone();
    return py.newString(buf.items);
}
