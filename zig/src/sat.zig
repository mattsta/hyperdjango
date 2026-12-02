// SAT — the vendored CaDiCaL solver (priv/cadical/VENDORED.md) behind one call.
//
//   _sat_solve(clauses, assumptions, conflict_limit) -> (status, literals)
//
//   clauses        list[list[int]]  CNF: each clause a list of non-zero
//                                   literals, v or -v for variable v ≥ 1
//   assumptions    list[int]        literals assumed true for this solve
//   conflict_limit int              the most conflicts the search may spend
//                                   (1 .. 2^31-1) — deterministic, unlike a
//                                   wall-clock limit: one input, one answer
//
//   status 10 (SAT)     literals = the model, one literal per variable 1..n
//   status 20 (UNSAT)   literals = the assumptions the proof used (the core:
//                                  CaDiCaL's failed assumptions); empty when
//                                  the clauses alone are unsatisfiable
//   status 0  (UNKNOWN) literals = [] — the conflict limit was reached
//
// Bounds (bounds.zig: refused, never truncated): at most MAX_VARS variables,
// MAX_CLAUSES clauses, MAX_LITERALS literals in all, MAX_CLAUSE_LEN in one
// clause, MAX_ASSUMPTIONS assumptions. A literal of 0, a variable past the
// bound, a non-int, or a container that is not a list is a ValueError /
// TypeError naming it — never a clause the caller did not write.
//
// The input is read under the GIL into one flat buffer (each clause ended by
// its 0, CaDiCaL's own form); the solve runs with the GIL released; the
// answer is built under it again. A fresh solver per call — nothing shared
// between calls or threads.

const std = @import("std");
const py = @import("py.zig");
const bounds = @import("bounds.zig");
const c = py.c;

pub const MAX_VARS: usize = 1 << 22;
pub const MAX_CLAUSES: usize = 1 << 22;
pub const MAX_LITERALS: usize = 1 << 25;
pub const MAX_CLAUSE_LEN: usize = 1 << 16;
pub const MAX_ASSUMPTIONS: usize = 1 << 16;

pub const SAT: c_int = 10;
pub const UNSAT: c_int = 20;
pub const UNKNOWN: c_int = 0;

const CCaDiCaL = opaque {};
extern fn ccadical_init() ?*CCaDiCaL;
extern fn ccadical_release(solver: *CCaDiCaL) void;
extern fn ccadical_add(solver: *CCaDiCaL, lit: c_int) void;
extern fn ccadical_assume(solver: *CCaDiCaL, lit: c_int) void;
extern fn ccadical_solve(solver: *CCaDiCaL) c_int;
extern fn ccadical_val(solver: *CCaDiCaL, lit: c_int) c_int;
extern fn ccadical_failed(solver: *CCaDiCaL, lit: c_int) c_int;
extern fn ccadical_limit(solver: *CCaDiCaL, name: [*:0]const u8, limit: c_int) void;

/// What a solve answered, before it is a Python value.
pub const Answer = struct {
    status: c_int,
    /// SAT: the model (one literal per variable); UNSAT: the failed assumptions.
    literals: std.ArrayList(c_int),

    pub fn deinit(self: *Answer, allocator: std.mem.Allocator) void {
        self.literals.deinit(allocator);
    }
};

pub const SolveError = error{ OutOfMemory, SolverInit };

/// Solve `flat` (clauses, each ended by 0) under `assumptions`, spending at
/// most `conflict_limit` conflicts, with `max_var` the highest variable named.
/// Pure native: no Python object is touched, so a caller may run it with the
/// GIL released.
pub fn solve(
    allocator: std.mem.Allocator,
    flat: []const c_int,
    assumptions: []const c_int,
    max_var: usize,
    conflict_limit: c_int,
) SolveError!Answer {
    const solver = ccadical_init() orelse return SolveError.SolverInit;
    defer ccadical_release(solver);
    for (flat) |lit| ccadical_add(solver, lit);
    for (assumptions) |lit| ccadical_assume(solver, lit);
    ccadical_limit(solver, "conflicts", conflict_limit);
    const status = ccadical_solve(solver);
    var literals: std.ArrayList(c_int) = .empty;
    errdefer literals.deinit(allocator);
    if (status == SAT) {
        try literals.ensureTotalCapacityPrecise(allocator, max_var);
        var v: usize = 1;
        while (v <= max_var) : (v += 1) {
            // bounded: max_var ≤ MAX_VARS (2^22), checked where it was read.
            const variable: c_int = @intCast(v);
            literals.appendAssumeCapacity(if (ccadical_val(solver, variable) > 0) variable else -variable);
        }
    } else if (status == UNSAT) {
        for (assumptions) |lit| {
            if (ccadical_failed(solver, lit) != 0) try literals.append(allocator, lit);
        }
    }
    return .{ .status = if (status == SAT or status == UNSAT) status else UNKNOWN, .literals = literals };
}

/// One literal from a Python int: non-zero, its variable within MAX_VARS.
/// Sets the Python error and answers null when it is not.
fn readLiteral(obj: *c.PyObject, where: []const u8, index: usize, max_var: *usize) ?c_int {
    if (c.PyLong_Check(obj) == 0 or c.PyBool_Check(obj) != 0) {
        py.setTypeError("{s} {d}: a literal is an int", .{ where, index });
        return null;
    }
    var overflow: c_int = 0;
    const value = c.PyLong_AsLongAndOverflow(obj, &overflow);
    if (value == -1 and c.PyErr_Occurred() != null) return null;
    if (overflow != 0) {
        py.setValueError("{s} {d}: a literal's variable is at most {d}", .{ where, index, MAX_VARS });
        return null;
    }
    if (value == 0) {
        py.setValueError("{s} {d}: a literal is never 0 (0 ends a clause in DIMACS, not here)", .{ where, index });
        return null;
    }
    const variable: u64 = @abs(value);
    if (variable > MAX_VARS) {
        py.setValueError("{s} {d}: variable {d} is past the most a solve takes ({d})", .{ where, index, variable, MAX_VARS });
        return null;
    }
    // bounded: variable ≤ MAX_VARS (2^22), so it and its negation fit a c_int.
    const variable_usize: usize = @intCast(variable);
    if (variable_usize > max_var.*) max_var.* = variable_usize;
    // bounded: |value| = variable ≤ MAX_VARS (2^22), checked above — a c_int.
    return @intCast(value);
}

fn listLength(obj: *c.PyObject, what: []const u8, ceiling: usize) ?usize {
    if (c.PyList_Check(obj) == 0) {
        py.setTypeError("{s} is a list", .{what});
        return null;
    }
    const size = c.PyList_Size(obj);
    if (size < 0) return null;
    const length = bounds.castSize(usize, size) catch {
        py.setValueError("{s}: a length past the address space", .{what});
        return null;
    };
    _ = bounds.withinCeiling(length, ceiling) catch {
        py.setValueError("{s}: {d} items, past the most a solve takes ({d})", .{ what, length, ceiling });
        return null;
    };
    return length;
}

/// `_sat_solve(clauses, assumptions, conflict_limit)` — see the file header.
pub fn sat_solve(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var clauses_obj: ?*c.PyObject = null;
    var assumptions_obj: ?*c.PyObject = null;
    var conflict_limit: c_long = 0;
    if (c.PyArg_ParseTuple(args, "OOl", &clauses_obj, &assumptions_obj, &conflict_limit) == 0) return null;
    if (conflict_limit < 1 or conflict_limit > std.math.maxInt(c_int)) {
        py.setValueError("conflict_limit is 1 to {d}, got {d}", .{ std.math.maxInt(c_int), conflict_limit });
        return null;
    }
    const allocator = std.heap.c_allocator;
    const clauses = clauses_obj orelse return null;
    const assumed = assumptions_obj orelse return null;
    const clause_count = listLength(clauses, "clauses", MAX_CLAUSES) orelse return null;
    const assumption_count = listLength(assumed, "assumptions", MAX_ASSUMPTIONS) orelse return null;

    var flat: std.ArrayList(c_int) = .empty;
    defer flat.deinit(allocator);
    var assumptions: std.ArrayList(c_int) = .empty;
    defer assumptions.deinit(allocator);
    var max_var: usize = 0;
    var literal_count: usize = 0;

    var i: usize = 0;
    while (i < clause_count) : (i += 1) {
        // bounded: i < clause_count ≤ MAX_CLAUSES (2^22), within Py_ssize_t.
        const clause = py.listGetRef(clauses, @intCast(i)) catch return null;
        defer c.Py_DecRef(clause);
        const length = listLength(clause, "a clause", MAX_CLAUSE_LEN) orelse return null;
        literal_count += length;
        _ = bounds.withinCeiling(literal_count, MAX_LITERALS) catch {
            py.setValueError("clauses: more than {d} literals in all", .{MAX_LITERALS});
            return null;
        };
        flat.ensureUnusedCapacity(allocator, length + 1) catch {
            _ = c.PyErr_NoMemory();
            return null;
        };
        var j: usize = 0;
        while (j < length) : (j += 1) {
            // bounded: j < length ≤ MAX_CLAUSE_LEN (2^16).
            const item = py.listGetRef(clause, @intCast(j)) catch return null;
            defer c.Py_DecRef(item);
            const lit = readLiteral(item, "clause", i, &max_var) orelse return null;
            flat.appendAssumeCapacity(lit);
        }
        flat.appendAssumeCapacity(0);
    }
    assumptions.ensureTotalCapacityPrecise(allocator, assumption_count) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    var k: usize = 0;
    while (k < assumption_count) : (k += 1) {
        // bounded: k < assumption_count ≤ MAX_ASSUMPTIONS (2^16).
        const item = py.listGetRef(assumed, @intCast(k)) catch return null;
        defer c.Py_DecRef(item);
        const lit = readLiteral(item, "assumption", k, &max_var) orelse return null;
        assumptions.appendAssumeCapacity(lit);
    }

    // bounded: conflict_limit was checked to be 1 .. maxInt(c_int) above.
    const limit: c_int = @intCast(conflict_limit);
    const saved = c.PyEval_SaveThread();
    const solved = solve(allocator, flat.items, assumptions.items, max_var, limit);
    c.PyEval_RestoreThread(saved);
    var answer = solved catch |err| {
        switch (err) {
            SolveError.OutOfMemory => _ = c.PyErr_NoMemory(),
            SolveError.SolverInit => py.setError("the SAT solver could not be created", .{}),
        }
        return null;
    };
    defer answer.deinit(allocator);

    const list = py.newList(answer.literals.items.len) orelse return null;
    for (answer.literals.items, 0..) |lit, index| {
        const value = c.PyLong_FromLong(lit) orelse {
            c.Py_DecRef(list);
            return null;
        };
        // PyList_SetItem steals the new reference into the fresh list.
        // bounded: index < the list's own length.
        _ = c.PyList_SetItem(list, @intCast(index), value);
    }
    const status = c.PyLong_FromLong(answer.status) orelse {
        c.Py_DecRef(list);
        return null;
    };
    // PyTuple_Pack takes its own references; ours are released after.
    const result = c.PyTuple_Pack(2, status, list);
    c.Py_DecRef(status);
    c.Py_DecRef(list);
    return result;
}

test "a satisfiable formula answers a model that satisfies it" {
    const allocator = std.testing.allocator;
    // (x1 ∨ x2) ∧ (¬x1) — so x2.
    const flat = [_]c_int{ 1, 2, 0, -1, 0 };
    var answer = try solve(allocator, &flat, &.{}, 2, 1000);
    defer answer.deinit(allocator);
    try std.testing.expectEqual(SAT, answer.status);
    try std.testing.expectEqualSlices(c_int, &.{ -1, 2 }, answer.literals.items);
}

test "an unsatisfiable formula under assumptions answers the assumptions it used" {
    const allocator = std.testing.allocator;
    // (¬x1 ∨ ¬x2): assuming x1, x2 and x3, only x1 and x2 are in the core.
    const flat = [_]c_int{ -1, -2, 0 };
    var answer = try solve(allocator, &flat, &.{ 1, 2, 3 }, 3, 1000);
    defer answer.deinit(allocator);
    try std.testing.expectEqual(UNSAT, answer.status);
    try std.testing.expectEqualSlices(c_int, &.{ 1, 2 }, answer.literals.items);
}

test "an empty clause is unsatisfiable with an empty core" {
    const allocator = std.testing.allocator;
    const flat = [_]c_int{0};
    var answer = try solve(allocator, &flat, &.{}, 0, 1000);
    defer answer.deinit(allocator);
    try std.testing.expectEqual(UNSAT, answer.status);
    try std.testing.expectEqual(@as(usize, 0), answer.literals.items.len);
}
