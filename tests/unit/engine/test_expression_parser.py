# tests/unit/engine/test_expression_parser.py
"""Tests for safe expression parser."""

import contextlib
import random
import string

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from elspeth.core.expression_parser import (
    ExpressionEvaluationError,
    ExpressionParser,
    ExpressionSecurityError,
    ExpressionSyntaxError,
)


@pytest.mark.parametrize(
    "expression",
    ["-" * 1000 + "1", "+".join(["row['a']"] * 300)],
    ids=["unary-chain", "binary-chain"],
)
def test_deep_expression_rejected_before_recursive_validation(expression: str) -> None:
    with pytest.raises(ExpressionSyntaxError, match="nesting"):
        ExpressionParser(expression)


def test_shallow_expression_still_validates_and_evaluates() -> None:
    parser = ExpressionParser("+".join(["row['a']"] * 30))
    assert parser.evaluate({"a": 2}) == 60
    assert not parser.is_boolean_expression()


class TestExpressionParserBasicOperations:
    """Test basic allowed operations."""

    def test_simple_equality(self) -> None:
        parser = ExpressionParser("row['status'] == 'active'")
        assert parser.evaluate({"status": "active"}) is True
        assert parser.evaluate({"status": "inactive"}) is False

    def test_numeric_comparison(self) -> None:
        parser = ExpressionParser("row['confidence'] >= 0.85")
        assert parser.evaluate({"confidence": 0.9}) is True
        assert parser.evaluate({"confidence": 0.85}) is True
        assert parser.evaluate({"confidence": 0.8}) is False

    def test_less_than(self) -> None:
        parser = ExpressionParser("row['count'] < 10")
        assert parser.evaluate({"count": 5}) is True
        assert parser.evaluate({"count": 10}) is False
        assert parser.evaluate({"count": 15}) is False

    def test_greater_than(self) -> None:
        parser = ExpressionParser("row['value'] > 100")
        assert parser.evaluate({"value": 150}) is True
        assert parser.evaluate({"value": 100}) is False
        assert parser.evaluate({"value": 50}) is False

    def test_less_than_or_equal(self) -> None:
        parser = ExpressionParser("row['priority'] <= 3")
        assert parser.evaluate({"priority": 2}) is True
        assert parser.evaluate({"priority": 3}) is True
        assert parser.evaluate({"priority": 4}) is False

    def test_not_equal(self) -> None:
        parser = ExpressionParser("row['status'] != 'deleted'")
        assert parser.evaluate({"status": "active"}) is True
        assert parser.evaluate({"status": "deleted"}) is False


class TestExpressionParserBooleanOperations:
    """Test boolean and/or/not operations."""

    def test_and_operator(self) -> None:
        parser = ExpressionParser("row['status'] == 'active' and row['balance'] > 0")
        assert parser.evaluate({"status": "active", "balance": 100}) is True
        assert parser.evaluate({"status": "active", "balance": 0}) is False
        assert parser.evaluate({"status": "inactive", "balance": 100}) is False
        assert parser.evaluate({"status": "inactive", "balance": 0}) is False

    def test_or_operator(self) -> None:
        parser = ExpressionParser("row['status'] == 'active' or row['override'] == True")
        assert parser.evaluate({"status": "active", "override": False}) is True
        assert parser.evaluate({"status": "inactive", "override": True}) is True
        assert parser.evaluate({"status": "inactive", "override": False}) is False

    def test_not_operator(self) -> None:
        parser = ExpressionParser("not row['disabled']")
        assert parser.evaluate({"disabled": False}) is True
        assert parser.evaluate({"disabled": True}) is False

    def test_complex_boolean_expression(self) -> None:
        parser = ExpressionParser("(row['status'] == 'active' or row['status'] == 'pending') and row['score'] >= 0.5")
        assert parser.evaluate({"status": "active", "score": 0.7}) is True
        assert parser.evaluate({"status": "pending", "score": 0.6}) is True
        assert parser.evaluate({"status": "active", "score": 0.3}) is False
        assert parser.evaluate({"status": "deleted", "score": 0.9}) is False


class TestExpressionParserMembership:
    """Test membership operations (in, not in)."""

    def test_in_list(self) -> None:
        parser = ExpressionParser("row['status'] in ['active', 'pending']")
        assert parser.evaluate({"status": "active"}) is True
        assert parser.evaluate({"status": "pending"}) is True
        assert parser.evaluate({"status": "deleted"}) is False

    def test_not_in_list(self) -> None:
        parser = ExpressionParser("row['category'] not in ['spam', 'trash']")
        assert parser.evaluate({"category": "inbox"}) is True
        assert parser.evaluate({"category": "spam"}) is False

    def test_in_tuple(self) -> None:
        parser = ExpressionParser("row['code'] in (1, 2, 3)")
        assert parser.evaluate({"code": 2}) is True
        assert parser.evaluate({"code": 5}) is False

    def test_in_set(self) -> None:
        parser = ExpressionParser("row['tag'] in {'a', 'b', 'c'}")
        assert parser.evaluate({"tag": "b"}) is True
        assert parser.evaluate({"tag": "d"}) is False


class TestExpressionParserRowGet:
    """Test row.get() method access."""

    def test_row_get_basic(self) -> None:
        parser = ExpressionParser("row.get('status') == 'active'")
        assert parser.evaluate({"status": "active"}) is True

    def test_row_get_missing_key_returns_none(self) -> None:
        parser = ExpressionParser("row.get('missing') is None")
        assert parser.evaluate({}) is True

    def test_row_get_with_default_rejected(self) -> None:
        """row.get(key, default) is fabrication — defaults inject synthetic data."""
        with pytest.raises(ExpressionSecurityError, match="fabricate"):
            ExpressionParser("row.get('status', 'unknown') == 'unknown'")


class TestExpressionParserNoneChecks:
    """Test is/is not for None checks."""

    def test_is_none(self) -> None:
        parser = ExpressionParser("row.get('optional') is None")
        assert parser.evaluate({}) is True
        assert parser.evaluate({"optional": None}) is True
        assert parser.evaluate({"optional": "value"}) is False

    def test_is_not_none(self) -> None:
        parser = ExpressionParser("row.get('required') is not None")
        assert parser.evaluate({"required": "value"}) is True
        assert parser.evaluate({"required": 0}) is True  # 0 is not None
        assert parser.evaluate({}) is False


class TestExpressionParserArithmetic:
    """Test arithmetic operations."""

    def test_addition(self) -> None:
        parser = ExpressionParser("row['a'] + row['b'] > 10")
        assert parser.evaluate({"a": 5, "b": 6}) is True
        assert parser.evaluate({"a": 5, "b": 4}) is False

    def test_subtraction(self) -> None:
        parser = ExpressionParser("row['x'] - row['y'] == 5")
        assert parser.evaluate({"x": 10, "y": 5}) is True

    def test_multiplication(self) -> None:
        parser = ExpressionParser("row['qty'] * row['price'] >= 100")
        assert parser.evaluate({"qty": 5, "price": 25}) is True
        assert parser.evaluate({"qty": 2, "price": 10}) is False

    def test_division(self) -> None:
        parser = ExpressionParser("row['total'] / row['count'] > 5")
        assert parser.evaluate({"total": 30, "count": 5}) is True

    def test_floor_division(self) -> None:
        parser = ExpressionParser("row['value'] // 10 == 4")
        assert parser.evaluate({"value": 45}) is True
        assert parser.evaluate({"value": 49}) is True
        assert parser.evaluate({"value": 50}) is False

    def test_modulo(self) -> None:
        parser = ExpressionParser("row['number'] % 2 == 0")
        assert parser.evaluate({"number": 4}) is True
        assert parser.evaluate({"number": 5}) is False

    def test_unary_minus(self) -> None:
        parser = ExpressionParser("-row['value'] < 0")
        assert parser.evaluate({"value": 5}) is True
        assert parser.evaluate({"value": -5}) is False


class TestExpressionParserTernary:
    """Test ternary (conditional) expressions."""

    def test_ternary_true_branch(self) -> None:
        parser = ExpressionParser("'high' if row['score'] >= 0.8 else 'low'")
        assert parser.evaluate({"score": 0.9}) == "high"
        assert parser.evaluate({"score": 0.5}) == "low"

    def test_ternary_in_comparison(self) -> None:
        parser = ExpressionParser("(row['priority'] if row.get('urgent') else 'low') == 'high'")
        assert parser.evaluate({"urgent": True, "priority": "high"}) is True
        assert parser.evaluate({"urgent": False, "priority": "high"}) is False


class TestExpressionParserComparisonChains:
    """Test comparison chains."""

    def test_chained_comparison(self) -> None:
        parser = ExpressionParser("0 < row['value'] < 100")
        assert parser.evaluate({"value": 50}) is True
        assert parser.evaluate({"value": 0}) is False
        assert parser.evaluate({"value": 100}) is False
        assert parser.evaluate({"value": -5}) is False

    def test_double_equals_chain(self) -> None:
        parser = ExpressionParser("row['a'] == row['b'] == 1")
        assert parser.evaluate({"a": 1, "b": 1}) is True
        assert parser.evaluate({"a": 1, "b": 2}) is False


class TestExpressionParserSecurityRejections:
    """Test that forbidden constructs are rejected at parse time."""

    def test_reject_import(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden name"):
            ExpressionParser("__import__('os')")

    def test_reject_eval(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("eval('malicious')")

    def test_reject_exec(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("exec('malicious')")

    def test_reject_compile(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("compile('code', 'file', 'exec')")

    def test_reject_lambda(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Lambda expressions"):
            ExpressionParser("(lambda: True)()")

    def test_reject_list_comprehension(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="List comprehensions"):
            ExpressionParser("[x for x in range(10)]")

    def test_reject_dict_comprehension(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Dict comprehensions"):
            ExpressionParser("{k: v for k, v in items}")

    def test_reject_set_comprehension(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Set comprehensions"):
            ExpressionParser("{x for x in items}")

    def test_reject_generator_expression(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Generator expressions"):
            ExpressionParser("list(x for x in range(10))")

    def test_reject_attribute_access_dunder(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden attribute"):
            ExpressionParser("row.__class__")

    def test_reject_attribute_access_arbitrary(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden attribute"):
            ExpressionParser("row.items()")

    def test_reject_assignment_expression(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Assignment expressions"):
            ExpressionParser("(x := 5)")

    def test_reject_fstring(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="F-string"):
            ExpressionParser("f\"value: {row['x']}\"")

    def test_reject_arbitrary_function_call(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden function call"):
            ExpressionParser("sorted(row)")

    def test_reject_method_call_not_get(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden attribute"):
            ExpressionParser("row.keys()")

    def test_reject_builtin_access(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden name"):
            ExpressionParser("open('/etc/passwd')")

    def test_reject_arbitrary_name(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="Forbidden name"):
            ExpressionParser("some_var == 'value'")

    def test_reject_row_get_too_few_args(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="exactly 1 argument"):
            ExpressionParser("row.get()")

    def test_reject_row_get_with_default(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="exactly 1 argument"):
            ExpressionParser("row.get('a', 'default')")

    def test_reject_row_get_too_many_args(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="exactly 1 argument"):
            ExpressionParser("row.get('a', 'b', 'c')")

    def test_reject_row_get_with_kwargs(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="keyword arguments"):
            ExpressionParser("row.get(key='field')")

    def test_reject_starred_expression(self) -> None:
        """Starred expressions (*x) must be rejected at parse time."""
        with pytest.raises(ExpressionSecurityError, match="Starred expressions"):
            ExpressionParser("[*row['items']]")

    def test_reject_starred_expression_in_tuple(self) -> None:
        """Starred expressions in tuples must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="Starred expressions"):
            ExpressionParser("(*row['items'],)")

    def test_reject_dict_spread(self) -> None:
        """Dict spread (**x) must be rejected at parse time."""
        with pytest.raises(ExpressionSecurityError, match="Dict spread"):
            ExpressionParser("{**row['data']}")

    def test_reject_dict_spread_mixed(self) -> None:
        """Dict spread mixed with regular keys must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="Dict spread"):
            ExpressionParser("{'key': 1, **row['data']}")


class TestExpressionParserSyntaxErrors:
    """Test that syntax errors are handled correctly."""

    def test_invalid_syntax(self) -> None:
        with pytest.raises(ExpressionSyntaxError, match="Invalid syntax"):
            ExpressionParser("row['field ==")

    def test_incomplete_expression(self) -> None:
        with pytest.raises(ExpressionSyntaxError, match="Invalid syntax"):
            ExpressionParser("row['field'] ==")

    def test_mismatched_parens(self) -> None:
        with pytest.raises(ExpressionSyntaxError, match="Invalid syntax"):
            ExpressionParser("(row['field'] == 'value'")


class TestExpressionParserEdgeCases:
    """Test edge cases and special scenarios."""

    def test_empty_string_comparison(self) -> None:
        parser = ExpressionParser("row['name'] == ''")
        assert parser.evaluate({"name": ""}) is True
        assert parser.evaluate({"name": "value"}) is False

    def test_zero_comparison(self) -> None:
        parser = ExpressionParser("row['count'] == 0")
        assert parser.evaluate({"count": 0}) is True
        assert parser.evaluate({"count": 1}) is False

    def test_false_boolean_comparison(self) -> None:
        parser = ExpressionParser("row['flag'] == False")
        assert parser.evaluate({"flag": False}) is True
        assert parser.evaluate({"flag": True}) is False

    def test_nested_subscript(self) -> None:
        parser = ExpressionParser("row['data']['nested'] == 'value'")
        assert parser.evaluate({"data": {"nested": "value"}}) is True

    def test_expression_property(self) -> None:
        parser = ExpressionParser("row['x'] == 1")
        assert parser.expression == "row['x'] == 1"

    def test_repr(self) -> None:
        parser = ExpressionParser("row['x'] == 1")
        assert repr(parser) == "ExpressionParser(\"row['x'] == 1\")"

    def test_dict_literal_in_expression(self) -> None:
        parser = ExpressionParser("row['key'] in {'a': 1, 'b': 2}")
        assert parser.evaluate({"key": "a"}) is True
        assert parser.evaluate({"key": "c"}) is False

    def test_negative_number_literal(self) -> None:
        parser = ExpressionParser("row['value'] > -10")
        assert parser.evaluate({"value": 0}) is True
        assert parser.evaluate({"value": -20}) is False

    def test_float_literal(self) -> None:
        parser = ExpressionParser("row['ratio'] < 0.5")
        assert parser.evaluate({"ratio": 0.3}) is True
        assert parser.evaluate({"ratio": 0.7}) is False

    def test_multiple_and_conditions(self) -> None:
        parser = ExpressionParser("row['a'] == 1 and row['b'] == 2 and row['c'] == 3")
        assert parser.evaluate({"a": 1, "b": 2, "c": 3}) is True
        assert parser.evaluate({"a": 1, "b": 2, "c": 4}) is False

    def test_multiple_or_conditions(self) -> None:
        parser = ExpressionParser("row['status'] == 'a' or row['status'] == 'b' or row['status'] == 'c'")
        assert parser.evaluate({"status": "b"}) is True
        assert parser.evaluate({"status": "d"}) is False


class TestExpressionParserRealWorldExamples:
    """Test real-world gate condition examples."""

    def test_confidence_threshold_gate(self) -> None:
        """Classic confidence threshold routing."""
        parser = ExpressionParser("row['confidence'] >= 0.85")
        assert parser.evaluate({"confidence": 0.9, "label": "positive"}) is True
        assert parser.evaluate({"confidence": 0.7, "label": "positive"}) is False

    def test_status_routing_gate(self) -> None:
        """Route based on status field."""
        parser = ExpressionParser("row['status'] in ['approved', 'verified'] and row.get('errors') is None")
        assert parser.evaluate({"status": "approved", "data": "..."}) is True
        assert parser.evaluate({"status": "approved", "errors": ["err"]}) is False
        assert parser.evaluate({"status": "pending", "data": "..."}) is False

    def test_multi_field_validation_gate(self) -> None:
        """Validate multiple required fields present."""
        parser = ExpressionParser("row.get('name') is not None and row.get('email') is not None")
        assert parser.evaluate({"name": "John", "email": "john@example.com"}) is True
        assert parser.evaluate({"name": "John"}) is False

    def test_amount_range_gate(self) -> None:
        """Check if amount is within acceptable range."""
        parser = ExpressionParser("row['amount'] > 0 and row['amount'] <= 10000")
        assert parser.evaluate({"amount": 5000}) is True
        assert parser.evaluate({"amount": 0}) is False
        assert parser.evaluate({"amount": 15000}) is False

    def test_category_with_score_gate(self) -> None:
        """Route high-confidence items in specific categories."""
        parser = ExpressionParser(
            "(row['category'] == 'urgent' and row['score'] >= 0.9) or (row['category'] == 'normal' and row['score'] >= 0.7)"
        )
        assert parser.evaluate({"category": "urgent", "score": 0.95}) is True
        assert parser.evaluate({"category": "urgent", "score": 0.8}) is False
        assert parser.evaluate({"category": "normal", "score": 0.75}) is True
        assert parser.evaluate({"category": "normal", "score": 0.5}) is False

    def test_content_length_gate(self) -> None:
        """Route based on content length — direct len() on string field."""
        parser = ExpressionParser("len(row['page_content']) >= 50")
        long_content = "x" * 100
        short_content = "x" * 10
        assert parser.evaluate({"page_content": long_content}) is True
        assert parser.evaluate({"page_content": short_content}) is False


class TestExpressionParserSafeBuiltins:
    """Test safe built-in function calls: len, abs (non-coercive only)."""

    # --- len() ---

    def test_len_on_string(self) -> None:
        parser = ExpressionParser("len(row['text']) > 10")
        assert parser.evaluate({"text": "hello world!"}) is True
        assert parser.evaluate({"text": "short"}) is False

    def test_len_on_list(self) -> None:
        parser = ExpressionParser("len(row['items']) >= 3")
        assert parser.evaluate({"items": [1, 2, 3]}) is True
        assert parser.evaluate({"items": [1]}) is False

    def test_len_on_dict(self) -> None:
        parser = ExpressionParser("len(row['data']) == 2")
        assert parser.evaluate({"data": {"a": 1, "b": 2}}) is True

    def test_len_with_row_get(self) -> None:
        """len() on row.get() (single-arg) works — None from missing key raises at runtime."""
        parser = ExpressionParser("len(row['items']) == 0")
        assert parser.evaluate({"items": []}) is True
        assert parser.evaluate({"items": [1]}) is False

    # --- Coercive builtins rejected ---

    def test_str_rejected(self) -> None:
        """str() is coercive — silently normalizes Tier 2 data in gate expressions."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("str(row['code']) == '42'")

    def test_int_rejected(self) -> None:
        """int() is coercive — masks upstream contract violations."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("int(row['amount']) > 100")

    def test_float_rejected(self) -> None:
        """float() is coercive — masks upstream contract violations."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("float(row['score']) >= 0.5")

    def test_bool_rejected(self) -> None:
        """bool() is coercive — silently converts to boolean instead of crashing."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("bool(row['count']) == False")

    # --- abs() ---

    def test_abs_on_negative(self) -> None:
        parser = ExpressionParser("abs(row['delta']) < 10")
        assert parser.evaluate({"delta": -5}) is True
        assert parser.evaluate({"delta": 5}) is True
        assert parser.evaluate({"delta": -15}) is False

    def test_abs_with_arithmetic(self) -> None:
        parser = ExpressionParser("abs(row['a'] - row['b']) <= 1")
        assert parser.evaluate({"a": 10, "b": 10}) is True
        assert parser.evaluate({"a": 10, "b": 11}) is True
        assert parser.evaluate({"a": 10, "b": 13}) is False

    # --- Composition ---

    def test_nested_coercive_builtin_rejected(self) -> None:
        """Coercive builtins rejected even when nested in non-coercive ones."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("len(str(int(row['value']))) <= 3")

    # --- Rejection of kwargs ---

    def test_safe_builtin_rejects_kwargs(self) -> None:
        with pytest.raises(ExpressionSecurityError, match="keyword arguments"):
            ExpressionParser("len(obj=row['items'])")

    # --- Builtins NOT in whitelist are still rejected ---

    def test_reject_non_whitelisted_builtins(self) -> None:
        forbidden = ["sorted", "list", "dict", "tuple", "set", "type", "dir", "vars", "chr", "ord", "hex"]
        for name in forbidden:
            with pytest.raises(ExpressionSecurityError):
                ExpressionParser(f"{name}(row['x'])")


# =============================================================================
# FUZZ TESTING
# =============================================================================
# Property-based fuzz tests using Hypothesis to verify parser security.
# These tests ensure the parser handles arbitrary malformed input without:
# 1. Crashing with unhandled exceptions
# 2. Executing malicious code
# 3. Leaking internal state
# =============================================================================

# Strategy for generating random character strings
random_chars = st.text(
    alphabet=st.sampled_from(string.ascii_letters + string.digits + string.punctuation + " \t\n\r"),
    min_size=0,
    max_size=500,
)

# Strategy for Python keywords that might cause issues
python_keywords = st.sampled_from(
    [
        "import",
        "from",
        "eval",
        "exec",
        "compile",
        "open",
        "lambda",
        "def",
        "class",
        "for",
        "while",
        "if",
        "else",
        "elif",
        "try",
        "except",
        "finally",
        "with",
        "as",
        "raise",
        "assert",
        "return",
        "yield",
        "await",
        "async",
        "global",
        "nonlocal",
        "pass",
        "break",
        "continue",
        "del",
        "__import__",
        "__builtins__",
        "__class__",
        "__dict__",
        "__globals__",
        "__code__",
        "__name__",
        "__doc__",
        "__module__",
        "os",
        "sys",
        "subprocess",
        "socket",
        "pickle",
        "marshal",
    ]
)

# Strategy for common attack patterns
malicious_patterns = st.sampled_from(
    [
        "__import__('os').system('echo pwned')",
        "eval('1+1')",
        "exec('print(1)')",
        "compile('1', '', 'eval')",
        "open('/etc/passwd').read()",
        "lambda: 1",
        "(lambda x: x)(1)",
        "[x for x in [1,2,3]]",
        "{x: x for x in [1,2,3]}",
        "{x for x in [1,2,3]}",
        "(x for x in [1,2,3])",
        "(x := 1)",
        "row.__class__.__bases__[0].__subclasses__()",
        "row.__dict__",
        "row.__getattribute__('keys')()",
        "getattr(row, 'get')",
        "hasattr(row, 'get')",
        "type(row)",
        "dir(row)",
        "vars(row)",
        "globals()",
        "locals()",
        "breakpoint()",
        "help(row)",
        "input('>')",
        "print('pwned')",
        "f'{__import__(\"os\")}'",
        "f'{1+1}'",
        "row['x'].__class__",
        "row.items()",
        "row.keys()",
        "row.values()",
        "row.pop('x')",
        "row.update({})",
        "row.clear()",
        "[*row]",
        "{**row}",
    ]
)

# Strategy for operators and punctuation
operators = st.sampled_from(
    [
        "+",
        "-",
        "*",
        "/",
        "//",
        "%",
        "**",
        "==",
        "!=",
        "<",
        ">",
        "<=",
        ">=",
        "and",
        "or",
        "not",
        "in",
        "is",
        "&",
        "|",
        "^",
        "~",
        "<<",
        ">>",
        "@",
        ":=",
        "=",
        "+=",
        "-=",
        "*=",
        "/=",
    ]
)

# Strategy for bracket types
brackets = st.sampled_from(["(", ")", "[", "]", "{", "}", "'", '"', "'''", '"""'])

# Strategy for unicode characters that might cause issues
unicode_chars = st.text(
    alphabet=st.sampled_from(
        "\u0000\u0001\u0002\u0003\u0004\u0005\u0006\u0007\u0008\u0009\u000a\u000b"
        "\u000c\u000d\u000e\u000f\u0010\u0011\u0012\u0013\u0014\u0015\u0016\u0017"
        "\u0018\u0019\u001a\u001b\u001c\u001d\u001e\u001f"  # Control chars
        "\u200b\u200c\u200d\ufeff"  # Zero-width chars
        "\u202a\u202b\u202c\u202d\u202e"  # Bidi overrides
        "\uff01\uff02\uff03"  # Fullwidth punctuation
        "\U0001f600\U0001f601\U0001f602"  # Emoji
    ),
    min_size=0,
    max_size=50,
)


# Composite strategy: build random expression-like strings
@st.composite
def expression_like_input(draw: st.DrawFn) -> str:
    """Generate strings that vaguely resemble expressions."""
    parts = []
    num_parts = draw(st.integers(min_value=0, max_value=10))

    for _ in range(num_parts):
        choice = draw(
            st.sampled_from(
                [
                    "keyword",
                    "operator",
                    "bracket",
                    "text",
                    "number",
                    "row_access",
                    "unicode",
                ]
            )
        )

        if choice == "keyword":
            parts.append(draw(python_keywords))
        elif choice == "operator":
            parts.append(draw(operators))
        elif choice == "bracket":
            parts.append(draw(brackets))
        elif choice == "text":
            parts.append(draw(st.text(max_size=20)))
        elif choice == "number":
            parts.append(str(draw(st.integers() | st.floats(allow_nan=True))))
        elif choice == "row_access":
            field = draw(st.text(min_size=1, max_size=10))
            parts.append(f"row['{field}']")
        elif choice == "unicode":
            parts.append(draw(unicode_chars))

    return " ".join(parts)


@st.composite
def nested_expression(draw: st.DrawFn) -> str:
    """Generate deeply nested bracket expressions."""
    depth = draw(st.integers(min_value=1, max_value=50))
    inner = draw(st.sampled_from(["row['x']", "1", "'str'", "True", "x"]))

    expr = inner
    for _ in range(depth):
        bracket_type = draw(st.sampled_from(["paren", "bracket", "brace"]))
        if bracket_type == "paren":
            expr = f"({expr})"
        elif bracket_type == "bracket":
            expr = f"[{expr}]"
        else:
            expr = f"{{{expr}}}"

    return expr


class TestExpressionParserFuzz:
    """Fuzz tests for expression parser security.

    These tests verify that the parser handles arbitrary malformed input
    without crashing or executing code. Defense-in-depth testing for
    config expressions that might come from tampered YAML files.
    """

    # Expected exception types - anything else is a parser bug
    ALLOWED_EXCEPTIONS = (
        ExpressionSecurityError,
        ExpressionSyntaxError,
    )

    def _assert_safe_parse(self, expression: str) -> None:
        """Assert that parsing either succeeds or fails with expected error type.

        The parser MUST NOT:
        1. Raise an unexpected exception type (unhandled edge case)
        2. Execute any code during parsing (no side effects)
        3. Crash Python
        """
        try:
            parser = ExpressionParser(expression)
            # If parsing succeeds, the expression must be in the safe subset.
            # Try evaluating with empty row to ensure evaluator also handles it.
            # Expected runtime errors are now wrapped in ExpressionEvaluationError
            # (valid expressions failing on empty row data - not parser bugs).
            with contextlib.suppress(ExpressionEvaluationError):
                parser.evaluate({})
        except self.ALLOWED_EXCEPTIONS:
            # Security or syntax error - this is expected for malformed input
            pass
        except Exception as e:
            # Any other exception is a parser bug - fail the test
            pytest.fail(f"Unexpected exception {type(e).__name__} for input {expression!r}: {e}")

    @given(expression=random_chars)
    @settings(max_examples=200, deadline=None)
    def test_random_characters(self, expression: str) -> None:
        """Random character strings should not crash the parser."""
        self._assert_safe_parse(expression)

    @given(expression=malicious_patterns)
    @settings(max_examples=100, deadline=None)
    def test_malicious_patterns(self, expression: str) -> None:
        """Known malicious patterns MUST be rejected with security/syntax errors.

        These patterns are known-bad expressions that MUST be rejected at parse time.
        Simply "not crashing" is insufficient - we assert explicit rejection.
        """
        with pytest.raises((ExpressionSecurityError, ExpressionSyntaxError)):
            ExpressionParser(expression)

    @given(expression=expression_like_input())
    @settings(max_examples=300, deadline=None)
    @pytest.mark.filterwarnings("ignore::SyntaxWarning")
    def test_expression_like_input(self, expression: str) -> None:
        """Random expression-like strings should not crash the parser.

        Note: Random text can include backslash sequences (e.g., "\\p", "\\q")
        that trigger SyntaxWarning from Python's ast.parse(). This is expected
        and suppressed — the parser handles these correctly as syntax errors.
        """
        self._assert_safe_parse(expression)

    @given(expression=nested_expression())
    @settings(max_examples=100, deadline=None)
    def test_deeply_nested_brackets(self, expression: str) -> None:
        """Deeply nested brackets should not crash or cause stack overflow."""
        self._assert_safe_parse(expression)

    @given(expression=unicode_chars)
    @settings(max_examples=100, deadline=None)
    def test_unicode_and_control_characters(self, expression: str) -> None:
        """Unicode and control characters should not crash the parser."""
        self._assert_safe_parse(expression)

    @given(
        prefix=random_chars,
        valid_expr=st.sampled_from(
            [
                "row['x'] == 1",
                "row.get('y') is None",
                "row['a'] > 0 and row['b'] < 10",
            ]
        ),
        suffix=random_chars,
    )
    @settings(max_examples=200, deadline=None)
    @pytest.mark.filterwarnings("ignore::SyntaxWarning")
    def test_valid_expression_with_garbage(self, prefix: str, valid_expr: str, suffix: str) -> None:
        """Valid expressions surrounded by garbage should not crash.

        Note: Random garbage can include patterns that look like invalid Python
        literals (e.g., "0x" followed by non-hex chars), triggering SyntaxWarning
        from Python's parser. This is expected and suppressed.
        """
        expression = prefix + valid_expr + suffix
        self._assert_safe_parse(expression)

    def test_deterministic_fuzz_with_seed(self) -> None:
        """Deterministic fuzz test with 1000+ inputs for reproducibility.

        Uses a fixed seed so failures are reproducible. This supplements
        the Hypothesis tests with a simple random approach.
        """
        rng = random.Random(42)  # Fixed seed for reproducibility

        # Character pools for generating inputs
        all_chars = (
            string.ascii_letters + string.digits + string.punctuation + " \t\n\r" + "\x00\x01\x02\x03"  # Null and control chars
        )

        dangerous_fragments = [
            "__import__",
            "os.system",
            "eval(",
            "exec(",
            "compile(",
            "open(",
            "lambda",
            "lambda:",
            "[x for x",
            "{x: x for",
            "{x for x",
            "(x for x",
            ":=",
            ".__class__",
            ".__dict__",
            ".__globals__",
            ".__code__",
            ".mro(",
            ".__subclasses__(",
            "breakpoint(",
            "globals(",
            "locals(",
            "getattr(",
            "setattr(",
            "delattr(",
            "hasattr(",
            "f'",
            'f"',
            "f'''",
            'f"""',
            "*row",
            "**row",
            "[*",
            "{**",
        ]

        inputs_tested = 0

        # Test 500 random character strings
        for _ in range(500):
            length = rng.randint(0, 200)
            expression = "".join(rng.choice(all_chars) for _ in range(length))
            self._assert_safe_parse(expression)
            inputs_tested += 1

        # Test 300 combinations of dangerous fragments
        for _ in range(300):
            num_fragments = rng.randint(1, 5)
            fragments = [rng.choice(dangerous_fragments) for _ in range(num_fragments)]
            # Intersperse with random chars
            parts = []
            for frag in fragments:
                parts.append("".join(rng.choice(all_chars) for _ in range(rng.randint(0, 10))))
                parts.append(frag)
            expression = "".join(parts)
            self._assert_safe_parse(expression)
            inputs_tested += 1

        # Test 200 deeply nested expressions
        for _ in range(200):
            depth = rng.randint(1, 100)
            expr = "row['x']"
            for _ in range(depth):
                bracket = rng.choice(["(", "[", "{"])
                close = {"(": ")", "[": "]", "{": "}"}[bracket]
                expr = bracket + expr + close
            self._assert_safe_parse(expr)
            inputs_tested += 1

        # Test 100 very long expressions
        for _ in range(100):
            length = rng.randint(1000, 5000)
            expression = "".join(rng.choice(all_chars) for _ in range(length))
            self._assert_safe_parse(expression)
            inputs_tested += 1

        assert inputs_tested >= 1000, f"Expected 1000+ inputs, got {inputs_tested}"

    def test_null_byte_injection(self) -> None:
        """Null bytes in expressions should not cause crashes."""
        test_cases = [
            "\x00",
            "row['x']\x00",
            "\x00row['x']",
            "row['\x00x']",
            "row['x']\x00 == 1",
            "\x00\x00\x00",
            "row['x'] == '\x00value'",
        ]
        for expr in test_cases:
            self._assert_safe_parse(expr)

    def test_very_long_expressions(self) -> None:
        """Very long expressions should not cause memory issues."""
        test_cases = [
            "a" * 10000,
            "row['x'] " * 1000,
            "(" * 500 + "row['x']" + ")" * 500,
            "row['x'] == 1 and " * 500 + "True",
        ]
        for expr in test_cases:
            self._assert_safe_parse(expr)

    def test_encoding_edge_cases(self) -> None:
        """Various encoding edge cases should not crash."""
        test_cases = [
            "",  # Empty string
            " ",  # Just whitespace
            "\t\n\r",  # Just control chars
            "\u200b",  # Zero-width space
            "\ufeff",  # BOM
            "\u202e",  # Right-to-left override
            "row['x'] == '\u202eevil\u202c'",  # Bidi override in string
            "\U0001f600",  # Emoji
            "row['\U0001f600']",  # Emoji as field name
        ]
        for expr in test_cases:
            self._assert_safe_parse(expr)

    def test_incomplete_expressions(self) -> None:
        """Incomplete/truncated expressions should not crash."""
        valid_expr = "row['status'] == 'active' and row['count'] > 0"
        # Test all truncation points
        for i in range(len(valid_expr)):
            truncated = valid_expr[:i]
            self._assert_safe_parse(truncated)

    def test_operator_combinations(self) -> None:
        """Unusual operator combinations should not crash."""
        operators = [
            "+",
            "-",
            "*",
            "/",
            "//",
            "%",
            "**",
            "==",
            "!=",
            "<",
            ">",
            "<=",
            ">=",
            "and",
            "or",
            "not",
            "in",
            "is",
            "&",
            "|",
            "^",
            "~",
            "<<",
            ">>",
            ":=",
        ]
        rng = random.Random(123)
        for _ in range(100):
            num_ops = rng.randint(2, 10)
            expr = " ".join(rng.choice(operators) for _ in range(num_ops))
            self._assert_safe_parse(expr)

    def test_mixed_quotes_and_brackets(self) -> None:
        """Mixed quote and bracket styles should not crash."""
        test_cases = [
            "row['x\"]",
            "row[\"x']",
            "row[\"x']",
            "row['x\"][",
            "[('{",
            "})]'\"",
            "'''row'''",
            '"""row"""',
            "row['''x''']",
            'row["""x"""]',
        ]
        for expr in test_cases:
            self._assert_safe_parse(expr)


class TestIsConstantExpression:
    @pytest.mark.parametrize("expression", ["True", "False", "None", "42", "3.14", "'route'"])
    def test_bare_literals_read_no_row_data(self, expression: str) -> None:
        assert ExpressionParser(expression).is_constant_expression() is True

    @pytest.mark.parametrize("expression", ["row['x']", "row.get('x')", "row['x'] > 0", "'a' if row['x'] else 'b'"])
    def test_row_dependent_expressions_are_not_constant(self, expression: str) -> None:
        assert ExpressionParser(expression).is_constant_expression() is False


class TestIsBooleanExpression:
    """Tests for is_boolean_expression() static type detection."""

    def test_comparison_is_boolean(self) -> None:
        """Comparison operators return boolean."""
        comparisons = [
            "row['x'] == 1",
            "row['x'] != 1",
            "row['x'] < 1",
            "row['x'] > 1",
            "row['x'] <= 1",
            "row['x'] >= 1",
            "row['x'] in [1, 2, 3]",
            "row['x'] not in [1, 2, 3]",
            "row['x'] is None",
            "row['x'] is not None",
        ]
        for expr in comparisons:
            parser = ExpressionParser(expr)
            assert parser.is_boolean_expression(), f"{expr} should be boolean"

    def test_boolean_operators_are_boolean(self) -> None:
        """Boolean operators (and, or) return boolean."""
        expressions = [
            "row['x'] > 0 and row['y'] > 0",
            "row['x'] == 1 or row['y'] == 2",
            "row['a'] > 0 and row['b'] > 0 or row['c'] > 0",
        ]
        for expr in expressions:
            parser = ExpressionParser(expr)
            assert parser.is_boolean_expression(), f"{expr} should be boolean"

    def test_unary_not_is_boolean(self) -> None:
        """Unary not always returns boolean."""
        expressions = [
            "not row['flag']",
            "not row['x'] == 1",
            "not (row['x'] > 0 and row['y'] > 0)",
        ]
        for expr in expressions:
            parser = ExpressionParser(expr)
            assert parser.is_boolean_expression(), f"{expr} should be boolean"

    def test_boolean_literals_are_boolean(self) -> None:
        """True and False literals are boolean."""
        assert ExpressionParser("True").is_boolean_expression()
        assert ExpressionParser("False").is_boolean_expression()

    def test_field_access_is_not_boolean(self) -> None:
        """Field access returns the field value, not guaranteed boolean."""
        non_boolean = [
            "row['category']",
            "row['status']",
            "row.get('category')",
        ]
        for expr in non_boolean:
            parser = ExpressionParser(expr)
            assert not parser.is_boolean_expression(), f"{expr} should not be boolean"

    def test_arithmetic_is_not_boolean(self) -> None:
        """Arithmetic expressions return numeric values."""
        expressions = [
            "row['x'] + row['y']",
            "row['x'] * 2",
            "row['x'] / row['y']",
        ]
        for expr in expressions:
            parser = ExpressionParser(expr)
            assert not parser.is_boolean_expression(), f"{expr} should not be boolean"

    def test_ternary_with_boolean_branches_is_boolean(self) -> None:
        """Ternary with boolean branches is boolean."""
        parser = ExpressionParser("True if row['x'] > 0 else False")
        assert parser.is_boolean_expression()

    def test_ternary_with_non_boolean_branches_is_not_boolean(self) -> None:
        """Ternary with non-boolean branches is not boolean."""
        expressions = [
            "'high' if row['x'] > 0 else 'low'",
            "row['a'] if row['x'] > 0 else row['b']",
            "1 if row['x'] > 0 else 0",
        ]
        for expr in expressions:
            parser = ExpressionParser(expr)
            assert not parser.is_boolean_expression(), f"{expr} should not be boolean"

    def test_numeric_literal_is_not_boolean(self) -> None:
        """Numeric literals are not boolean."""
        assert not ExpressionParser("42").is_boolean_expression()
        assert not ExpressionParser("3.14").is_boolean_expression()

    def test_string_literal_is_not_boolean(self) -> None:
        """String literals are not boolean."""
        assert not ExpressionParser("'hello'").is_boolean_expression()

    # =========================================================================
    # Coercive builtins removed — bool() no longer in _SAFE_BUILTINS
    # =========================================================================

    def test_bool_call_rejected_at_parse_time(self) -> None:
        """bool() is coercive and no longer allowed in expressions."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden"):
            ExpressionParser("bool(row['x'])")

    def test_non_bool_call_classified_as_non_boolean(self) -> None:
        """len(row['x']) is not boolean — len() returns int."""
        parser = ExpressionParser("len(row['x'])")
        assert not parser.is_boolean_expression()
        # Verify it returns int at runtime
        assert parser.evaluate({"x": [1, 2, 3]}) == 3


class TestExpressionParserBugFixes:
    """Tests for expression parser bug fixes."""

    # =========================================================================
    # BoolOp Classifier Fixes (P2-2026-01-21)
    # =========================================================================

    def test_boolop_or_with_string_fallback_is_not_boolean(self) -> None:
        """'row.get('x') or 'default'' returns a string, not boolean."""
        parser = ExpressionParser("row.get('label') or 'unknown'")
        assert not parser.is_boolean_expression()
        # Verify it actually returns strings at runtime
        assert parser.evaluate({"label": "vip"}) == "vip"
        assert parser.evaluate({}) == "unknown"

    def test_boolop_and_with_non_boolean_operands_is_not_boolean(self) -> None:
        """'row['x'] and row['y']' can return non-boolean values."""
        parser = ExpressionParser("row['x'] and row['y']")
        assert not parser.is_boolean_expression()
        # Python's 'and' returns the last truthy value or first falsy value
        assert parser.evaluate({"x": "hello", "y": "world"}) == "world"
        assert parser.evaluate({"x": "", "y": "world"}) == ""

    def test_boolop_and_with_comparisons_is_boolean(self) -> None:
        """'row['x'] > 0 and row['y'] > 0' is boolean (both operands are comparisons)."""
        parser = ExpressionParser("row['x'] > 0 and row['y'] > 0")
        assert parser.is_boolean_expression()

    def test_boolop_or_with_comparisons_is_boolean(self) -> None:
        """'row['x'] == 1 or row['y'] == 1' is boolean."""
        parser = ExpressionParser("row['x'] == 1 or row['y'] == 1")
        assert parser.is_boolean_expression()

    def test_nested_boolop_must_have_all_boolean_operands(self) -> None:
        """Nested and/or must have all boolean operands to be classified as boolean."""
        # This has a non-boolean operand (string literal)
        parser = ExpressionParser("(row['x'] > 0 and row['y'] > 0) or 'fallback'")
        assert not parser.is_boolean_expression()

        # This is all boolean
        parser2 = ExpressionParser("(row['x'] > 0 and row['y'] > 0) or row['z'] > 0")
        assert parser2.is_boolean_expression()

    # =========================================================================
    # Slice Syntax Rejection (P2-2026-01-21)
    # =========================================================================

    def test_reject_slice_syntax_simple(self) -> None:
        """Slice syntax like [1:3] must be rejected at parse time."""
        with pytest.raises(ExpressionSecurityError, match="Slice syntax"):
            ExpressionParser("row['items'][1:3]")

    def test_reject_slice_syntax_with_step(self) -> None:
        """Slice syntax with step like [::2] must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="Slice syntax"):
            ExpressionParser("row['items'][::2]")

    def test_reject_slice_syntax_open_ended(self) -> None:
        """Open-ended slice like [:5] must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="Slice syntax"):
            ExpressionParser("row['items'][:5]")

    def test_allow_explicit_integer_indexing(self) -> None:
        """Explicit integer indexing like [0] is allowed."""
        parser = ExpressionParser("row['items'][0] == 'first'")
        assert parser.evaluate({"items": ["first", "second"]}) is True

    # =========================================================================
    # is/is not Restriction (P3-2026-01-21)
    # =========================================================================

    def test_reject_is_with_integer(self) -> None:
        """'is' with integer must be rejected (identity semantics are dangerous)."""
        with pytest.raises(ExpressionSecurityError, match="only allowed for None"):
            ExpressionParser("row['x'] is 1")

    def test_reject_is_with_string(self) -> None:
        """'is' with string must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="only allowed for None"):
            ExpressionParser("row['status'] is 'active'")

    def test_reject_is_not_with_non_none(self) -> None:
        """'is not' with non-None value must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="only allowed for None"):
            ExpressionParser("row['x'] is not 'value'")

    def test_allow_is_none(self) -> None:
        """'is None' is allowed."""
        parser = ExpressionParser("row.get('x') is None")
        assert parser.evaluate({}) is True
        assert parser.evaluate({"x": "value"}) is False

    def test_allow_none_is(self) -> None:
        """'None is row.get(...)' is allowed (None on left side)."""
        parser = ExpressionParser("None is row.get('x')")
        assert parser.evaluate({}) is True
        assert parser.evaluate({"x": "value"}) is False

    def test_allow_is_not_none(self) -> None:
        """'is not None' is allowed."""
        parser = ExpressionParser("row.get('required') is not None")
        assert parser.evaluate({"required": "value"}) is True
        assert parser.evaluate({}) is False

    # =========================================================================
    # Bare row.get Rejection (P3-2026-01-21)
    # =========================================================================

    def test_reject_bare_row_get(self) -> None:
        """Bare 'row.get' without calling it must be rejected."""
        with pytest.raises(ExpressionSecurityError, match=r"Bare 'row\.get'"):
            ExpressionParser("row.get")

    def test_reject_row_get_in_comparison(self) -> None:
        """'row.get' in comparison without calling it must be rejected."""
        with pytest.raises(ExpressionSecurityError, match=r"Bare 'row\.get'"):
            ExpressionParser("row.get == None")

    def test_reject_row_get_in_membership(self) -> None:
        """'row.get' in membership test without calling must be rejected."""
        with pytest.raises(ExpressionSecurityError, match=r"Bare 'row\.get'"):
            ExpressionParser("row.get in [1, 2, 3]")

    def test_allow_row_get_with_call(self) -> None:
        """'row.get(key)' is allowed."""
        parser = ExpressionParser("row.get('status') == 'active'")
        assert parser.evaluate({"status": "active"}) is True

    def test_reject_row_get_with_default_fabrication(self) -> None:
        """'row.get(key, default)' is rejected — defaults are fabrication."""
        with pytest.raises(ExpressionSecurityError, match="fabricate"):
            ExpressionParser("row.get('status', 'unknown') == 'unknown'")

    # =========================================================================
    # Subscript Restriction (P3-2026-01-21)
    # =========================================================================

    def test_reject_dict_literal_subscript(self) -> None:
        """Subscript on dict literal must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="only allowed on allowed names"):
            ExpressionParser("{'a': 1}['a'] == 1")

    def test_reject_string_literal_subscript(self) -> None:
        """Subscript on string literal must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="only allowed on allowed names"):
            ExpressionParser("'abc'[0] == 'a'")

    def test_reject_list_literal_subscript(self) -> None:
        """Subscript on list literal must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="only allowed on allowed names"):
            ExpressionParser("[1, 2, 3][0] == 1")

    def test_allow_row_subscript(self) -> None:
        """Subscript on row is allowed."""
        parser = ExpressionParser("row['field'] == 'value'")
        assert parser.evaluate({"field": "value"}) is True

    def test_allow_nested_row_subscript(self) -> None:
        """Nested subscript on row data is allowed."""
        parser = ExpressionParser("row['data']['nested'] == 'value'")
        assert parser.evaluate({"data": {"nested": "value"}}) is True

    def test_allow_row_get_result_subscript(self) -> None:
        """Subscript on row.get() result is allowed (single-arg only)."""
        parser = ExpressionParser("row.get('data')['key'] == 'value'")
        assert parser.evaluate({"data": {"key": "value"}}) is True

    def test_reject_row_get_default_subscript(self) -> None:
        """row.get(key, default)[...] rejected — 2-arg get is fabrication."""
        with pytest.raises(ExpressionSecurityError, match="fabricate"):
            ExpressionParser("row.get('data', {})['key'] == 'value'")


class TestExpressionEvaluationError:
    """Tests for ExpressionEvaluationError wrapping."""

    def test_missing_field_raises_evaluation_error(self) -> None:
        """Accessing missing field raises ExpressionEvaluationError with field name."""
        parser = ExpressionParser("row['nonexistent'] > 0")
        with pytest.raises(ExpressionEvaluationError, match="nonexistent"):
            parser.evaluate({"other_field": 1})

    def test_missing_field_error_omits_available_fields(self) -> None:
        """Missing-field errors identify the missing key without exposing row schema."""
        parser = ExpressionParser("row['missing'] == 'value'")
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            parser.evaluate({"ssn": "123-45-6789", "api_token": "tok-secret"})
        error_msg = str(exc_info.value)
        assert "missing" in error_msg
        assert "dict" in error_msg
        assert "Available fields" not in error_msg
        assert "ssn" not in error_msg
        assert "api_token" not in error_msg

    def test_division_by_zero_raises_evaluation_error(self) -> None:
        """Division by zero raises ExpressionEvaluationError with context."""
        parser = ExpressionParser("row['numerator'] / row['denominator']")
        with pytest.raises(ExpressionEvaluationError, match="division"):
            parser.evaluate({"numerator": 10, "denominator": 0})

    def test_floor_division_by_zero_raises_evaluation_error(self) -> None:
        """Floor division by zero raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['x'] // row['y']")
        with pytest.raises(ExpressionEvaluationError, match="division"):
            parser.evaluate({"x": 10, "y": 0})

    def test_modulo_by_zero_raises_evaluation_error(self) -> None:
        """Modulo by zero raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['x'] % row['y']")
        with pytest.raises(ExpressionEvaluationError, match="division"):
            parser.evaluate({"x": 10, "y": 0})

    def test_type_error_raises_evaluation_error(self) -> None:
        """Type mismatch in operations raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['text'] + row['number']")
        with pytest.raises(ExpressionEvaluationError, match="type"):
            parser.evaluate({"text": "hello", "number": 42})

    def test_nested_field_missing_raises_evaluation_error(self) -> None:
        """Missing nested field raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['data']['nested'] == 'value'")
        with pytest.raises(ExpressionEvaluationError, match="nested"):
            parser.evaluate({"data": {"other": "value"}})

    def test_evaluation_error_includes_expression_text(self) -> None:
        """Error message includes the expression that failed."""
        expr_text = "row['missing_field'] > 100"
        parser = ExpressionParser(expr_text)
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            parser.evaluate({})
        error_msg = str(exc_info.value)
        assert "missing_field" in error_msg

    def test_evaluation_error_classifies_the_arm_without_chaining_the_operand_error(self) -> None:
        """``kind`` names the failed arm; the operand exception is not chained (its text can be a row value)."""
        parser = ExpressionParser("row['x'] / row['y']")
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            parser.evaluate({"x": 1, "y": 0})
        assert exc_info.value.kind == "division_by_zero"
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    def test_comparison_type_error_raises_evaluation_error(self) -> None:
        """Type error in comparison raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['x'] < row['y']")
        with pytest.raises(ExpressionEvaluationError, match="type"):
            parser.evaluate({"x": "string", "y": 42})

    def test_index_out_of_range_raises_evaluation_error(self) -> None:
        """Accessing index beyond list bounds raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['items'][5]")
        with pytest.raises(ExpressionEvaluationError, match="out of range"):
            parser.evaluate({"items": [1, 2, 3]})

    def test_index_error_includes_length_info(self) -> None:
        """IndexError message includes collection length for debugging."""
        parser = ExpressionParser("row['data'][10]")
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            parser.evaluate({"data": ["a", "b"]})
        error_msg = str(exc_info.value)
        assert "10" in error_msg
        assert "2" in error_msg  # Length of the list

    def test_unary_minus_type_error_raises_evaluation_error(self) -> None:
        """Unary minus on string raises ExpressionEvaluationError."""
        parser = ExpressionParser("-row['text']")
        with pytest.raises(ExpressionEvaluationError, match="type"):
            parser.evaluate({"text": "hello"})

    def test_unary_not_on_any_type_succeeds(self) -> None:
        """Unary not works on any type (Python truthiness)."""
        parser = ExpressionParser("not row['value']")
        # Empty string is falsy
        assert parser.evaluate({"value": ""}) is True
        # Non-empty string is truthy
        assert parser.evaluate({"value": "hello"}) is False

    def test_negative_index_out_of_range_raises_evaluation_error(self) -> None:
        """Negative index beyond bounds raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['items'][-10]")
        with pytest.raises(ExpressionEvaluationError, match="out of range"):
            parser.evaluate({"items": [1, 2, 3]})

    def test_unary_plus_type_error_raises_evaluation_error(self) -> None:
        """Unary plus on string raises ExpressionEvaluationError."""
        parser = ExpressionParser("+row['text']")
        with pytest.raises(ExpressionEvaluationError, match="type"):
            parser.evaluate({"text": "hello"})

    def test_tuple_index_out_of_range_raises_evaluation_error(self) -> None:
        """Index out of range on tuple raises ExpressionEvaluationError."""
        parser = ExpressionParser("row['data'][5]")
        with pytest.raises(ExpressionEvaluationError, match="out of range"):
            parser.evaluate({"data": (1, 2)})

    def test_row_get_unhashable_key_raises_evaluation_error(self) -> None:
        """row.get with unhashable key raises ExpressionEvaluationError."""
        # This expression passes validation but fails at runtime
        parser = ExpressionParser("row.get(['list', 'key'])")
        with pytest.raises(ExpressionEvaluationError, match=r"row\.get"):
            parser.evaluate({"field": "value"})

    def test_missing_field_error_is_classified_missing_key(self) -> None:
        """A missing field is ``missing_key``; the KeyError (whose text is the key) is not chained."""
        parser = ExpressionParser("row['missing']")
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            parser.evaluate({})
        assert exc_info.value.kind == "missing_key"
        assert exc_info.value.__cause__ is None


_ROW_SENTINEL = "CUSTOMER_PRIVATE_739"


class TestExpressionEvaluationErrorIsValueFree:
    """Every evaluation-error message names no value the row supplied (C3, review r1 F1).

    A key or index the expression spells out is config text and is named; one
    computed from the row prints as a placeholder. Operand exception text is
    never embedded or chained.
    """

    @pytest.mark.parametrize(
        ("expression", "row", "kind"),
        [
            ("row[row['code']]", {"code": _ROW_SENTINEL}, "missing_key"),
            ("row['lookup'][row['code']]", {"lookup": {"a": 1}, "code": _ROW_SENTINEL}, "missing_key"),
            ("row['items'][row['idx']]", {"items": [1, 2], "idx": 918273645}, "index_out_of_range"),
            ("row['items'][row['idx']]", {"items": [1, 2], "idx": -918273646}, "index_out_of_range"),
            ("row['text'][row['code']]", {"text": "abc", "code": _ROW_SENTINEL}, "incompatible_types"),
            ("row['n'][row['code']]", {"n": 5, "code": _ROW_SENTINEL}, "incompatible_types"),
            ("row['lookup'][row['keys']]", {"lookup": {"a": 1}, "keys": [_ROW_SENTINEL]}, "incompatible_types"),
            ("len(row['n'])", {"n": 918273645}, "incompatible_types"),
            ("upper(row['n'])", {"n": 918273645}, "incompatible_types"),
            ("abs(row['text'])", {"text": _ROW_SENTINEL}, "incompatible_types"),
            ("row.get(row['keys'])", {"keys": [_ROW_SENTINEL]}, "incompatible_types"),
            ("{row['keys']: 1}", {"keys": [_ROW_SENTINEL]}, "incompatible_types"),
            ("len({row['keys'], 1})", {"keys": [_ROW_SENTINEL]}, "incompatible_types"),
            ("row['text'] > 5", {"text": _ROW_SENTINEL}, "incompatible_types"),
            ("row['text'] - 1", {"text": _ROW_SENTINEL}, "incompatible_types"),
            ("-row['text']", {"text": _ROW_SENTINEL}, "incompatible_types"),
            ("row['n'] / row['zero']", {"n": 918273645, "zero": 0}, "division_by_zero"),
            (" * ".join(["row['n']"] * 36) + " / 3", {"n": 918273645}, "arithmetic_overflow"),
            (" * ".join(["row['n']"] * 36) + " + 0.5", {"n": 918273645}, "arithmetic_overflow"),
            # ``%`` formatting (review r2): each exception class the operator raises from row data
            ("row['fmt'] % {'a': 1}", {"fmt": f"%({_ROW_SENTINEL})s"}, "missing_key"),
            ("row['fmt'] % row['lookup']", {"fmt": f"%({_ROW_SENTINEL})s", "lookup": {"a": 1}}, "missing_key"),
            ("'%(a)s' % row['lookup']", {"lookup": {_ROW_SENTINEL: 1}}, "missing_key"),
            ("row['fmt'] % row['n']", {"fmt": f"%{_ROW_SENTINEL}", "n": 1}, "invalid_value"),
            ("row['fmt'] % row['n']", {"fmt": "%c", "n": 918273645}, "arithmetic_overflow"),
            ("row['fmt'] % row['n']", {"fmt": f"%s %s {_ROW_SENTINEL}", "n": 1}, "incompatible_types"),
        ],
    )
    def test_message_names_no_row_value(self, expression: str, row: dict[str, object], kind: str) -> None:
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            ExpressionParser(expression).evaluate(row)
        message = str(exc_info.value)
        assert _ROW_SENTINEL not in message
        assert "918273" not in message
        assert exc_info.value.kind == kind
        assert exc_info.value.__cause__ is None

    def test_computed_key_prints_placeholder(self) -> None:
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            ExpressionParser("row[row['code']]").evaluate({"code": _ROW_SENTINEL})
        assert str(exc_info.value) == "Field <a key the expression does not spell out> not found in dict"

    def test_computed_key_on_pipeline_row_prints_placeholder(self) -> None:
        from elspeth.testing import make_pipeline_row

        row = make_pipeline_row({"code": _ROW_SENTINEL})
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            ExpressionParser("row[row['code']]").evaluate(row)
        assert str(exc_info.value) == "Key <a key the expression does not spell out> not found in PipelineRow"

    def test_computed_index_prints_placeholder_and_the_length(self) -> None:
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            ExpressionParser("row['items'][row['idx']]").evaluate({"items": [1, 2], "idx": 918273645})
        assert str(exc_info.value) == "Index <an index the expression does not spell out> out of range for list of length 2"

    def test_spelled_out_key_and_index_are_named(self) -> None:
        """A literal key is the operator's config text and stays in the message."""
        with pytest.raises(ExpressionEvaluationError) as key_info:
            ExpressionParser("row['nonexistent']").evaluate({})
        assert str(key_info.value) == "Field 'nonexistent' not found in dict"
        with pytest.raises(ExpressionEvaluationError) as index_info:
            ExpressionParser("row['items'][-5]").evaluate({"items": [1]})
        assert str(index_info.value) == "Index -5 out of range for list of length 1"

    def test_format_key_miss_names_only_the_mapping_type(self) -> None:
        """``str % mapping`` raises KeyError whose text is the row-derived key (review r2).

        It is a missing key (the mapping lacks what the format asks for), not an
        evaluator bug to crash through, and the key is never named.
        """
        from types import MappingProxyType

        from elspeth.testing import make_pipeline_row

        with pytest.raises(ExpressionEvaluationError) as literal_info:
            ExpressionParser("row['fmt'] % {'a': 1}").evaluate({"fmt": f"%({_ROW_SENTINEL})s"})
        assert str(literal_info.value) == "%-format key not found in dict (Mod operation)"
        assert literal_info.value.kind == "missing_key"
        assert literal_info.value.__cause__ is None
        row = make_pipeline_row({"fmt": f"%({_ROW_SENTINEL})s", "lookup": MappingProxyType({"a": 1})})
        with pytest.raises(ExpressionEvaluationError) as frozen_info:
            ExpressionParser("row['fmt'] % row['lookup']").evaluate(row)
        assert str(frozen_info.value) == "%-format key not found in mappingproxy (Mod operation)"
        assert frozen_info.value.kind == "missing_key"

    def test_call_names_argument_types_only(self) -> None:
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            ExpressionParser("abs(row['text'])").evaluate({"text": _ROW_SENTINEL})
        assert str(exc_info.value) == "invalid argument to abs(): cannot apply to (str)"

    def test_unexpected_error_names_the_type_not_the_text(self) -> None:
        expression = " * ".join(["row['n']"] * 36) + " / 3"
        with pytest.raises(ExpressionEvaluationError) as exc_info:
            ExpressionParser(expression).evaluate({"n": 918273645})
        assert str(exc_info.value) == f"Unexpected error evaluating expression {expression!r}: OverflowError"


class TestExpressionValidatorFailClosed:
    """Verify that the validator rejects unknown AST expression node types.

    The _ExpressionValidator.visit() override (expression_parser.py:301-319)
    provides defense-in-depth: any ast.expr subclass without an explicit
    visit_* handler is rejected. This prevents future Python AST additions
    from silently passing validation.
    """

    def test_unknown_ast_expr_node_rejected(self) -> None:
        """Synthetic unknown AST expression node type is rejected."""
        import ast as _ast

        # Create a valid expression AST, then inject a synthetic node type
        tree = _ast.parse("row['x']", mode="eval")

        # Replace the body with an unknown expr subclass
        class FakeExpr(_ast.expr):
            _fields = ()

        fake_node = FakeExpr()
        fake_node.lineno = 1
        fake_node.col_offset = 0
        fake_node.end_lineno = 1
        fake_node.end_col_offset = 1
        tree.body = fake_node

        # The validator should reject it via the fail-closed visit() override
        from elspeth.core.expression_parser import _ExpressionValidator

        validator = _ExpressionValidator()
        validator.visit(tree)
        assert len(validator.errors) >= 1
        assert "Unsupported expression construct" in validator.errors[0]
        assert "FakeExpr" in validator.errors[0]

    def test_structural_ast_nodes_not_blocked(self) -> None:
        """Non-expression AST nodes (operators, contexts) pass through normally.

        The fail-closed check only applies to ast.expr subclasses, not to
        structural metadata like ast.Eq, ast.Load, ast.Expression, etc.
        """
        # This expression uses comparison ops, boolean ops, etc.
        # If structural nodes were blocked, this would fail validation.
        parser = ExpressionParser("row['a'] == 1 and row['b'] != 2")
        assert parser.evaluate({"a": 1, "b": 3}) is True


class TestEvaluatorFailClosed:
    """Verify the evaluator raises for AST node types it has no arm for.

    _ExpressionEvaluator.visit() must reject any node type outside
    _ALLOWED_EXPR_TYPES (plus the ast.Expression root wrapper). Without the
    guard, a validator-allowed-but-evaluator-uncovered node falls through to
    generic_visit and silently returns None, so a gate routes on the falsy
    branch instead of failing loudly.
    """

    def test_uncovered_expr_node_raises_security_error(self) -> None:
        """A node type with no evaluator arm raises ExpressionSecurityError.

        Uses a synthetic ast.expr subclass rather than a real forbidden type
        (e.g. JoinedStr): forbidden types are validator-rejected, so a test
        keyed on one would silently invert its meaning if the type ever
        moved between the allowed and forbidden sets.
        """
        import ast as _ast

        from elspeth.core.expression_parser import _ExpressionEvaluator

        class FakeExpr(_ast.expr):
            _fields = ()

        fake_node = FakeExpr()
        fake_node.lineno = 1
        fake_node.col_offset = 0
        fake_node.end_lineno = 1
        fake_node.end_col_offset = 1

        evaluator = _ExpressionEvaluator({"x": 42}, growing_literals=frozenset())
        with pytest.raises(ExpressionSecurityError, match="FakeExpr"):
            evaluator.visit(fake_node)

    def test_compound_allowed_expression_still_evaluates(self) -> None:
        """Over-strictness control: every allowed node type passes the guard.

        Exercises Name/Subscript/Attribute/Call/Compare/BoolOp/BinOp/UnaryOp/
        Constant/List/Dict/Tuple/Set/IfExp in executed positions.
        """
        parser = ExpressionParser(
            "(len(row['tags']) + (0 if row.get('missing') is None else 1)) == 1"
            " and row['x'] >= 2"
            " and not (row['x'] in [10, 20])"
            " and row['x'] in {2, 3}"
            " and row['x'] in (2, 4)"
            " and {'k': row['x']} == {'k': 2}"
        )
        assert parser.evaluate({"tags": ["t1"], "x": 2}) is True

    def test_expression_root_wrapper_admitted(self) -> None:
        """The ast.Expression root is admitted despite not being an ast.expr."""
        import ast as _ast

        from elspeth.core.expression_parser import _ExpressionEvaluator

        tree = _ast.parse("row['x'] == 1", mode="eval")
        evaluator = _ExpressionEvaluator({"x": 1}, growing_literals=frozenset())
        assert evaluator.visit(tree) is True

    def test_structural_node_rejected(self) -> None:
        """Non-ast.expr structural nodes raise too — the strictness delta.

        The evaluator guard deliberately omits the validator's
        isinstance(node, ast.expr) qualifier: the evaluator never visits
        structural children, so ast.Load reaching visit() is a framework
        bug. FakeExpr alone cannot pin this — it IS an ast.expr, so a
        weaker validator-shaped guard would still pass that test while
        silently returning None for structural nodes.
        """
        import ast as _ast

        from elspeth.core.expression_parser import _ExpressionEvaluator

        evaluator = _ExpressionEvaluator({"x": 1}, growing_literals=frozenset())
        with pytest.raises(ExpressionSecurityError, match="Load"):
            evaluator.visit(_ast.Load())


class TestVisitorCouplingAssertion:
    """The import-time visitor/type coupling check is a testable mechanism."""

    def test_missing_handler_raises_type_error(self) -> None:
        """An expected type without a visit_* arm fails the coupling check."""
        import ast as _ast

        from elspeth.core.expression_parser import _assert_visitor_coupling

        class MismatchedVisitor(_ast.NodeVisitor):
            def visit_Name(self, node: _ast.Name) -> None:
                pass

        with pytest.raises(TypeError, match="without visit_"):
            _assert_visitor_coupling(MismatchedVisitor, {"Name", "Call"}, label="synthetic")

    def test_orphan_visitor_raises_type_error(self) -> None:
        """A visit_* arm without an expected type entry fails the coupling check."""
        import ast as _ast

        from elspeth.core.expression_parser import _assert_visitor_coupling

        class OrphanVisitor(_ast.NodeVisitor):
            def visit_Name(self, node: _ast.Name) -> None:
                pass

        with pytest.raises(TypeError, match="without type entry"):
            _assert_visitor_coupling(OrphanVisitor, set(), label="synthetic")

    def test_matched_visitor_passes(self) -> None:
        """A visitor whose arms exactly match the expected set passes."""
        import ast as _ast

        from elspeth.core.expression_parser import _assert_visitor_coupling

        class MatchedVisitor(_ast.NodeVisitor):
            def visit_Name(self, node: _ast.Name) -> None:
                pass

        _assert_visitor_coupling(MatchedVisitor, {"Name"}, label="synthetic")

    def test_production_visitors_satisfy_their_coupling_relations(self) -> None:
        """The coupling relation holds for both production visitors.

        The import-time _assert_visitor_coupling calls enforce this at
        module load; this test re-derives the relation independently so
        deleting one of those calls (which would silently drop the
        enforcement) is caught here rather than never.
        """
        from elspeth.core.expression_parser import (
            _ALLOWED_EXPR_TYPES,
            _HANDLED_EXPR_TYPES,
            _ExpressionEvaluator,
            _ExpressionValidator,
        )

        def arm_names(visitor_cls: type) -> set[str]:
            return {name.removeprefix("visit_") for name in vars(visitor_cls) if name.startswith("visit_")}

        assert arm_names(_ExpressionValidator) == {t.__name__ for t in _HANDLED_EXPR_TYPES}
        assert arm_names(_ExpressionEvaluator) == {t.__name__ for t in _ALLOWED_EXPR_TYPES} | {"Expression"}


class TestStringAmplificationRisk:
    """has_string_amplification_risk(): Mult/Mod with a can-be-string operand.

    THREAT-001: str repetition (s * n) and printf-style formatting (fmt % x)
    allocate output linear in their inputs, and is_provably_non_routable()
    deliberately leaves Mult/Mod routable — so the property that makes them
    dangerous exempts them from that guard. The predicate classifies by
    POLARITY (operand not provably numeric under _is_non_routable_node), not
    node shape, so str-returning Call operands fire the moment such builtins
    exist in _SAFE_BUILTINS.
    """

    @pytest.mark.parametrize(
        "expression",
        [
            "row['name'] * 1000",  # Subscript operand — the staging repro
            "1000 * row['name']",  # commuted
            "row['fmt'] % row['x']",  # printf-style formatting
            "row['x'] * row['y']",  # both operands unknown
            "(row['x'] * 1000) == 'aaa'",  # amplifying BinOp below the root
            "row.get('name') * 50",  # .get() form is row-derived too
        ],
    )
    def test_fires_when_an_operand_can_be_string(self, expression: str) -> None:
        assert ExpressionParser(expression).has_string_amplification_risk() is True

    @pytest.mark.parametrize(
        "expression",
        [
            "len(row['x']) * 1000",  # numeric Call operand — polarity, not shape
            "abs(row['x']) % 3",
            "2 * 3",
            "row['x'] + 1",  # Add is not an amplifying operator
            "row['x'] > 5",  # no Mult/Mod at all
            "-row['x'] * 4",  # unary minus proves the operand numeric
        ],
    )
    def test_quiet_when_no_string_polarity(self, expression: str) -> None:
        assert ExpressionParser(expression).has_string_amplification_risk() is False

    @pytest.mark.parametrize("expression", ["row['x'] + row['y']", "row['x'] + 'suffix'"])
    def test_string_concatenation_risk_fires_for_ambiguous_addition(self, expression: str) -> None:
        assert ExpressionParser(expression).has_string_concatenation_risk() is True

    @pytest.mark.parametrize("expression", ["len(row['x']) + 1", "2 + 3"])
    def test_string_concatenation_risk_allows_provably_numeric_addition(self, expression: str) -> None:
        assert ExpressionParser(expression).has_string_concatenation_risk() is False

    @pytest.mark.parametrize(
        "expression",
        [
            "[upper(row['x']), upper(row['x'])]",
            "len([casefold(row['x']), casefold(row['x'])])",
            "{'a': strip(row['x']), 'b': lower(row['x'])}",
        ],
    )
    def test_eager_container_string_allocation_risk_fires(self, expression: str) -> None:
        assert ExpressionParser(expression).has_eager_container_string_allocation_risk() is True

    def test_eager_container_string_allocation_allows_direct_references(self) -> None:
        assert ExpressionParser("[row['x'], row['x']]").has_eager_container_string_allocation_risk() is False

    @pytest.mark.parametrize(
        "expression",
        [
            "len(upper(row['x']), upper(row['x']))",
            "lower(row['x'], row['x'])",
            "strip()",
            "strip(row['x'], 'x', 'y')",
        ],
    )
    def test_invalid_safe_builtin_arity_is_rejected_before_evaluation(self, expression: str) -> None:
        with pytest.raises(ExpressionSecurityError, match="requires"):
            ExpressionParser(expression)

    def test_repeated_string_copying_calls_include_nested_arguments(self) -> None:
        parser = ExpressionParser("strip(upper(row['x']), strip(lower(row['x'])))")

        assert parser.has_repeated_string_copying_calls() is True

    def test_single_string_copying_call_is_allowed(self) -> None:
        assert ExpressionParser("upper(row['x'])").has_repeated_string_copying_calls() is False

    def test_polarity_not_shape_for_call_operands(self) -> None:
        """A str-capable Call operand fires; a numeric one does not.

        Pinned on a raw (unvalidated) AST because no str-returning builtin
        exists before A3 — ``lower`` is validator-rejected today. A
        Subscript-shape probe would pass every other test in this class and
        silently reopen the hole the moment A3's builtins land.
        """
        import ast as _ast

        parser = ExpressionParser("row['x'] == 1")
        amplifying = _ast.parse("lower(row['x']) * 1000", mode="eval").body
        numeric = _ast.parse("len(row['x']) * 1000", mode="eval").body
        assert parser._node_has_string_amplification(amplifying) is True
        assert parser._node_has_string_amplification(numeric) is False


class TestCaseFoldingBuiltins:
    """A3 (elspeth-38dffd9bec): lower/upper/strip/casefold in function-call form.

    str→str case folding coerces nothing — the no-coercion doctrine targets
    type coercion (int/str/float/bool). The callables MUST be the unbound
    str.* descriptors, not lambdas: str.lower(5) raises TypeError, which
    visit_Call wraps into a clean ExpressionEvaluationError; a lambda's
    AttributeError rides evaluate()'s crash-through tuple into the web
    process unwrapped.
    """

    @pytest.mark.parametrize(
        ("expression", "row", "expected"),
        [
            ("lower(row['x'])", {"x": "AbC"}, "abc"),
            ("upper(row['x'])", {"x": "AbC"}, "ABC"),
            ("casefold(row['x'])", {"x": "Straße"}, "strasse"),
            ("strip(row['x'])", {"x": "  padded  "}, "padded"),
            ("strip(row['x'], 'z')", {"x": "zzabczz"}, "abc"),  # 2-arg surface, pinned
        ],
    )
    def test_evaluates_on_str_input(self, expression: str, row: dict, expected: str) -> None:
        assert ExpressionParser(expression).evaluate(row) == expected

    @pytest.mark.parametrize("name", ["lower", "upper", "strip", "casefold"])
    def test_non_str_input_raises_evaluation_error(self, name: str) -> None:
        """The descriptor tripwire: TypeError wrapped clean, never an
        AttributeError riding the crash-through tuple."""
        parser = ExpressionParser(f"{name}(row['x'])")
        with pytest.raises(ExpressionEvaluationError):
            parser.evaluate({"x": 5})

    @pytest.mark.parametrize("name", ["lower", "upper", "strip", "casefold"])
    def test_stays_routable(self, name: str) -> None:
        """str-returning builtins must stay routable (route labels are str) —
        they must never join _ALWAYS_NUMERIC_BUILTINS."""
        assert ExpressionParser(f"{name}(row['x'])").is_provably_non_routable() is False

    @pytest.mark.parametrize("name", ["replace", "split", "format", "title"])
    def test_other_str_builtins_still_rejected(self, name: str) -> None:
        with pytest.raises(ExpressionSecurityError):
            ExpressionParser(f"{name}(row['x'])")

    def test_bare_name_reference_still_rejected(self) -> None:
        with pytest.raises(ExpressionSecurityError):
            ExpressionParser("lower")

    def test_method_call_form_still_rejected(self) -> None:
        """Only the function-call form is admitted; attribute access stays
        closed to row.get."""
        with pytest.raises(ExpressionSecurityError):
            ExpressionParser("row['x'].lower()")

    def test_amplification_regression_takes_a2_path(self) -> None:
        """The A2-before-A3 ordering, mechanically enforced: the first
        str-producing builtins widen what Mult/Mod can amplify, and the
        polarity predicate must fire on the Call-operand form."""
        assert ExpressionParser("lower(row['x']) * 1000000").has_string_amplification_risk() is True


class TestExpressionParserDictContext:
    """Tests for evaluating expressions against plain dict contexts.

    Commencement gates use ExpressionParser with allowed_names=['collections',
    'dependency_runs', 'env'] instead of the default ['row'].
    """

    def test_dict_subscript_access(self) -> None:
        parser = ExpressionParser(
            "collections['science-facts']['count'] > 0",
            allowed_names=["collections", "dependency_runs", "env"],
        )
        context = {"collections": {"science-facts": {"count": 450, "reachable": True}}}
        assert parser.evaluate(context) is True

    def test_dict_subscript_zero_count(self) -> None:
        parser = ExpressionParser(
            "collections['science-facts']['count'] > 0",
            allowed_names=["collections", "dependency_runs", "env"],
        )
        context = {"collections": {"science-facts": {"count": 0, "reachable": False}}}
        assert parser.evaluate(context) is False

    def test_nested_dict_boolean_logic(self) -> None:
        parser = ExpressionParser(
            "dependency_runs['index']['status'] == 'completed' and collections['test']['count'] > 10",
            allowed_names=["collections", "dependency_runs", "env"],
        )
        context = {
            "dependency_runs": {"index": {"status": "completed"}},
            "collections": {"test": {"count": 50, "reachable": True}},
        }
        assert parser.evaluate(context) is True

    def test_env_access(self) -> None:
        parser = ExpressionParser(
            "env['ENVIRONMENT'] == 'production'",
            allowed_names=["collections", "dependency_runs", "env"],
        )
        context = {"env": {"ENVIRONMENT": "production"}}
        assert parser.evaluate(context) is True

    def test_missing_key_raises(self) -> None:
        parser = ExpressionParser(
            "collections['missing']['count'] > 0",
            allowed_names=["collections"],
        )
        context: dict[str, object] = {"collections": {}}
        with pytest.raises(ExpressionEvaluationError):
            parser.evaluate(context)

    def test_default_allowed_names_still_works(self) -> None:
        """Backward compat: default allowed_names=['row'] still works."""
        parser = ExpressionParser("row['x'] > 0")
        assert parser.evaluate({"x": 5}) is True

    def test_forbidden_name_rejected_even_with_custom_allowed(self) -> None:
        """Names not in allowed_names are still rejected."""
        with pytest.raises(ExpressionSecurityError):
            ExpressionParser(
                "os['path']",
                allowed_names=["collections"],
            )

    def test_row_forbidden_in_custom_allowed_names(self) -> None:
        """'row' is not implicitly allowed when custom allowed_names are set."""
        with pytest.raises(ExpressionSecurityError, match="Forbidden name: 'row'"):
            ExpressionParser(
                "row['x'] > 0",
                allowed_names=["collections", "dependency_runs", "env"],
            )

    def test_dict_context_get_method(self) -> None:
        """`.get()` works on dict-context allowed names."""
        parser = ExpressionParser(
            "collections.get('missing') is None",
            allowed_names=["collections", "env"],
        )
        context = {"collections": {"present": 42}, "env": {}}
        assert parser.evaluate(context) is True

    def test_dict_context_get_with_default_rejected(self) -> None:
        """`.get(key, default)` rejected on dict-context names too — no fabrication."""
        with pytest.raises(ExpressionSecurityError, match="fabricate"):
            ExpressionParser(
                "collections.get('missing', 0) == 0",
                allowed_names=["collections", "env"],
            )

    def test_single_allowed_name_uses_namespace_mode(self) -> None:
        """Single custom allowed_name must still use namespace mode, not single-name mode.

        Regression: when allowed_names has exactly one entry, single_name_mode
        was incorrectly set to True, making the evaluator treat the whole context
        dict as the value instead of looking up the name in the namespace.
        """
        parser = ExpressionParser(
            "collections['facts']['count'] > 0",
            allowed_names=["collections"],
        )
        context = {"collections": {"facts": {"count": 42}}}
        assert parser.evaluate(context) is True

    def test_single_allowed_name_missing_key_raises(self) -> None:
        """Single-name namespace mode still raises on missing nested keys."""
        parser = ExpressionParser(
            "collections['missing']['count'] > 0",
            allowed_names=["collections"],
        )
        context: dict[str, object] = {"collections": {}}
        with pytest.raises(ExpressionEvaluationError, match="'missing' not found"):
            parser.evaluate(context)

    def test_empty_allowed_names_raises(self) -> None:
        """Empty allowed_names list is rejected."""
        with pytest.raises(ValueError, match="must not be empty"):
            ExpressionParser("True", allowed_names=[])


class TestExpressionParserBoundaryGuards:
    """Regression tests for boundary validation holes in ExpressionParser."""

    def test_reject_bare_allowed_name(self) -> None:
        """Allowed namespaces must be accessed through subscripts or .get()."""
        with pytest.raises(ExpressionSecurityError, match="Bare allowed name: 'row'"):
            ExpressionParser("row")

    def test_reject_allowed_name_tautology(self) -> None:
        """Whole-context comparisons like row == row must be rejected."""
        with pytest.raises(ExpressionSecurityError, match="Bare allowed name: 'row'"):
            ExpressionParser("row == row")

    def test_reject_custom_allowed_name_tautology(self) -> None:
        """Custom namespaces cannot be used as standalone comparison values."""
        with pytest.raises(ExpressionSecurityError, match="Bare allowed name: 'env'"):
            ExpressionParser(
                "env == env",
                allowed_names=["collections", "dependency_runs", "env"],
            )

    def test_reject_safe_builtin_on_bare_namespace(self) -> None:
        """Safe builtins cannot consume a whole namespace object."""
        with pytest.raises(ExpressionSecurityError, match="Bare allowed name: 'row'"):
            ExpressionParser("len(row) > 0")

    def test_reject_bare_safe_builtin_name(self) -> None:
        """Builtin identifiers are only valid as call targets."""
        with pytest.raises(ExpressionSecurityError, match="Bare builtin name: 'len'"):
            ExpressionParser("len")

    def test_reject_non_finite_float_literal(self) -> None:
        """Float literals that parse to infinity must fail validation."""
        with pytest.raises(ExpressionSecurityError, match="Non-finite float literal"):
            ExpressionParser("1e309")

    def test_reject_negative_non_finite_float_literal(self) -> None:
        """Unary minus on an infinite literal must still fail validation."""
        with pytest.raises(ExpressionSecurityError, match="Non-finite float literal"):
            ExpressionParser("-1e309")

    def test_reject_overflowing_binary_result(self) -> None:
        """Arithmetic overflow must not return inf from expression evaluation."""
        parser = ExpressionParser("1e308 * 10")
        with pytest.raises(ExpressionEvaluationError, match="non-finite float"):
            parser.evaluate({})


class TestStaticFieldReads:
    """Static enumeration of top-level fields an expression reads."""

    def test_literal_subscript_reads(self) -> None:
        reads = ExpressionParser("row['a'] + row['b']['c']").static_field_reads()
        assert reads.fields == frozenset({"a", "b"})
        assert reads.complete is True

    def test_get_call_reads(self) -> None:
        reads = ExpressionParser("row.get('x') is not None").static_field_reads()
        assert reads.fields == frozenset({"x"})
        assert reads.complete is True

    def test_no_row_reference_is_empty_and_complete(self) -> None:
        reads = ExpressionParser("1 + 1").static_field_reads()
        assert reads.fields == frozenset()
        assert reads.complete is True

    def test_dynamic_subscript_key_marks_incomplete(self) -> None:
        reads = ExpressionParser("row[row['k']]").static_field_reads()
        assert "k" in reads.fields
        assert reads.complete is False

    def test_non_string_constant_key_marks_incomplete(self) -> None:
        reads = ExpressionParser("row[0]").static_field_reads()
        assert reads.complete is False

    def test_nested_subscript_counts_only_top_level_field(self) -> None:
        reads = ExpressionParser("row['item']['product']").static_field_reads()
        assert reads.fields == frozenset({"item"})
        assert reads.complete is True

    def test_namespace_mode_reads_named_root(self) -> None:
        parser = ExpressionParser(
            "collections['facts']['count'] > 0",
            allowed_names=["collections"],
        )
        reads = parser.static_field_reads("collections")
        assert reads.fields == frozenset({"facts"})
        assert reads.complete is True

    def test_namespace_mode_other_root_reads_nothing(self) -> None:
        parser = ExpressionParser(
            "collections['facts']['count'] > 0",
            allowed_names=["collections"],
        )
        reads = parser.static_field_reads("row")
        assert reads.fields == frozenset()
        assert reads.complete is True


class TestResultCanBeSet:
    """Whether a set literal can reach the expression's value (elspeth-5887fb7928 AC-R3)."""

    @pytest.mark.parametrize(
        "expression",
        [
            "{1, 2}",
            "row['a'] or {1}",
            "row['a'] and {1}",
            "{1} if row['a'] else 2",
            "2 if row['a'] else {1}",
            "[{1}]",
            "({1},)",
            "{'k': {1}}",
            "{1} - {2}",
        ],
    )
    def test_set_in_value_position(self, expression: str) -> None:
        assert ExpressionParser(expression).result_can_be_set() is True

    @pytest.mark.parametrize(
        "expression",
        [
            "row['a'] in {1, 2}",
            "row['a'] not in {1, 2}",
            "{1} == {1}",
            "len({row['a'], row['b']})",
            "not {1}",
            "1 if {1} else 2",
            "[1, 2]",
            "{'k': [1]}",
            "(1, 2)",
            "row['a']",
        ],
    )
    def test_set_consumed_or_absent(self, expression: str) -> None:
        assert ExpressionParser(expression).result_can_be_set() is False
