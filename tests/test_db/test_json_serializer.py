"""Test native Zig JSON serializer.

Tests that json_dumps_native correctly serializes Python objects to JSON bytes
using SIMD-accelerated string escaping.

Run: uv run hyper-test pytest:db:test_json_serializer
"""

import json

from hyperdjango._hyperdjango_native import json_dumps_native


class TestJsonSerializerCorrectness:
    """Verify native JSON matches Python's json.dumps output."""

    def _check(self, obj):
        native = json_dumps_native(obj)
        expected = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        assert native == expected, (
            f"Mismatch for {obj!r}:\n  native:   {native}\n  expected: {expected}"
        )

    def test_none(self):
        self._check(None)

    def test_bool_true(self):
        self._check(True)

    def test_bool_false(self):
        self._check(False)

    def test_int_zero(self):
        self._check(0)

    def test_int_positive(self):
        self._check(42)

    def test_int_negative(self):
        self._check(-123)

    def test_float(self):
        native = json_dumps_native(3.14)
        parsed = json.loads(native)
        assert abs(parsed - 3.14) < 0.001

    def test_string_simple(self):
        self._check("hello")

    def test_string_empty(self):
        self._check("")

    def test_string_with_quotes(self):
        self._check('say "hello"')

    def test_string_with_backslash(self):
        self._check("path\\to\\file")

    def test_string_with_newline(self):
        self._check("line1\nline2")

    def test_string_with_tab(self):
        self._check("col1\tcol2")

    def test_string_unicode(self):
        self._check("héllo wörld")

    def test_list_empty(self):
        self._check([])

    def test_list_ints(self):
        self._check([1, 2, 3])

    def test_list_mixed(self):
        self._check([1, "hello", True, None])

    def test_dict_empty(self):
        self._check({})

    def test_dict_simple(self):
        self._check({"name": "Alice", "age": 30})

    def test_dict_nested(self):
        self._check({"user": {"name": "Alice", "tags": [1, 2, 3]}})

    def test_dict_with_none(self):
        self._check({"key": None})

    def test_list_of_dicts(self):
        self._check([{"id": 1}, {"id": 2}])

    def test_complex_structure(self):
        obj = {
            "users": [
                {"name": "Alice", "age": 30, "active": True},
                {"name": "Bob", "age": 25, "active": False},
            ],
            "count": 2,
            "meta": None,
        }
        self._check(obj)

    def test_returns_bytes(self):
        result = json_dumps_native({"key": "value"})
        assert isinstance(result, bytes)

    def test_special_chars_in_key(self):
        self._check({"key with spaces": "value"})


class TestJsonSerializerShapes:
    """Request-shaped payloads written exactly as Python's json.dumps writes them."""

    def test_matches_python_json_bytes(self):
        """Native output is byte-identical to Python's compact json.dumps.

        How fast it is belongs to the scaling ledger's ``json_dumps`` row,
        measured against the machine's own control. A wall-clock ratio of two
        loops here read the host's load as much as the serializer: it once
        measured native 6.6 us against Python 4.3 us under a parallel run.
        """
        obj = {"name": "Alice", "age": 30, "email": "alice@example.com"}
        assert (
            json_dumps_native(obj)
            == json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        )

    def test_large_dict_correctness(self):
        """Native should correctly handle large dicts."""
        obj = {f"key_{i}": f"value_{i}" for i in range(100)}
        native = json_dumps_native(obj)
        expected = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        assert json.loads(native) == json.loads(expected)
