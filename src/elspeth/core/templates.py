"""Template field extraction utilities for development assistance.

This module helps developers discover which fields their templates reference.
The extracted fields should be EXPLICITLY declared in plugin config - this
utility does NOT automatically populate config at runtime.

Usage:
    from elspeth.core.templates import extract_jinja2_fields

    template = "Hello {{ row.name }}, your balance is {{ row.balance }}"
    fields = extract_jinja2_fields(template)
    # Returns: frozenset({"name", "balance"})
    # Developer then adds to config: required_input_fields: [name, balance]

This is a DEVELOPMENT HELPER for discovering template dependencies:
- Run this when writing/modifying templates to see what fields are used
- Use the output to populate required_input_fields in your plugin config
- Do NOT rely on runtime auto-extraction (auditability requires explicitness)

Limitations (documented so developers know when to override):
- Cannot analyze conditional access (extracts all branches)
- Cannot resolve dynamic keys (row[variable]) to concrete field names; use
  extract_jinja2_field_usage() when callers must fail closed on dynamic access
- Cannot analyze macro internals from imports
- May include fields only used in optional branches
- Bracket syntax (row["Original Name"]) returns names verbatim, which may be
  non-identifier original headers. Use extract_jinja2_fields_with_names() for
  contract-aware resolution of original → normalized names.

For templates with conditional logic, developers should review extracted
fields and declare only the truly required subset in required_input_fields.
"""

from __future__ import annotations

import copy
import functools
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast

from jinja2 import Environment, meta
from jinja2.compiler import find_undeclared
from jinja2.defaults import DEFAULT_NAMESPACE
from jinja2.nodes import (
    Add,
    And,
    Assign,
    AssignBlock,
    Call,
    CallBlock,
    Compare,
    Concat,
    CondExpr,
    Const,
    Div,
    Filter,
    FloorDiv,
    For,
    FromImport,
    Getattr,
    Getitem,
    Import,
    List,
    Macro,
    Mod,
    Mul,
    Name,
    Neg,
    Node,
    Not,
    NSRef,
    Or,
    Pair,
    Pos,
    Pow,
    Sub,
    Template,
    Tuple,
    With,
)
from jinja2.nodes import (
    Dict as DictNode,
)
from jinja2.visitor import NodeTransformer

from elspeth.contracts.trust_boundary import trust_boundary

if TYPE_CHECKING:
    from elspeth.contracts.schema_contract import SchemaContract

__all__ = [
    "DYNAMIC_ROW_FIELD",
    "RETIRED_ROW_API_NAMES",
    "ROW_API_MISUSE_KINDS",
    "TEMPLATE_ROW_METHODS",
    "Jinja2FieldExtraction",
    "describe_dynamic_row_access",
    "describe_row_api_misuse",
    "extract_jinja2_field_usage",
    "extract_jinja2_fields",
    "extract_jinja2_fields_with_details",
    "extract_jinja2_fields_with_names",
    "template_loads_name",
    "template_uses_whole_row",
]

DYNAMIC_ROW_FIELD = "<dynamic-row-field>"
ATTR_FILTER_DYNAMIC_ACCESS = "attr"
MAP_ATTRIBUTE_FILTER_DYNAMIC_ACCESS = "map(attribute)"
ROW_API_DYNAMIC_ACCESS = "row-api"
ROW_FIELD_CALL_ACCESS = "row-call"
UNCALLED_GET_ACCESS = "get-uncalled"
CARRIER_LIMIT_DYNAMIC_ACCESS = "carrier-limit"

# The one template row API (ADR-051): attribute and item syntax on a template's
# ``row`` always read a field, and ``get`` is the row's only method. Whole-row
# operations are filters and builtins over the projected view (``row | list``,
# ``row | items``, ``row | dictsort``, ``dict(row)``). The retired PipelineRow
# API names stay reserved in attribute form, so text written against the old
# row object is refused rather than silently reading a column of that name; a
# column so named is read as ``row['contract']``. The sandbox
# (``plugins.infrastructure.templates``) reads these same constants.
TEMPLATE_ROW_METHODS: frozenset[str] = frozenset({"get"})
RETIRED_ROW_API_NAMES: frozenset[str] = frozenset({"contract", "to_dict", "to_checkpoint_format"})

# The access kinds that misuse the row as an object. Configuration refuses them
# under every declaration, ``[]`` included: none names a field a declaration
# could cover, and each fails or garbles every row whatever the row holds. The
# other kinds are computed keys, which the ``[]`` opt-out admits because the
# whole row can answer them.
ROW_API_MISUSE_KINDS: frozenset[str] = frozenset({ROW_API_DYNAMIC_ACCESS, ROW_FIELD_CALL_ACCESS, UNCALLED_GET_ACCESS})

# The alias analysis is a fixpoint over what each template name may hold. Every
# write only ever joins (an API alias bound to two kinds is ROW_API_DYNAMIC_ACCESS,
# carrier paths and macro names accumulate), so the analysis cannot oscillate.
# It is flow-insensitive, so a carrier that holds itself ({% set a = {'k': a} %},
# a recursive macro handing on its own kwargs) would grow its paths without end:
# no alias records more than this many paths, and a template whose analysis
# reaches the cap reports CARRIER_LIMIT_DYNAMIC_ACCESS instead of being trusted.
_MAX_CARRIER_PATHS_PER_ALIAS = 256

# How a configuration refusal names each dynamic-access kind to the author.
# One table for every template surface that refuses dynamic row access (the
# LLM prompt and the RAG query template), so a kind added to the analysis
# cannot be described on one surface and a KeyError on the other.
_DYNAMIC_ACCESS_EXAMPLES: dict[str, str] = {
    ATTR_FILTER_DYNAMIC_ACCESS: "row|attr(expr)",
    CARRIER_LIMIT_DYNAMIC_ACCESS: "a variable or macro argument that holds itself, too deep to follow",
    "get": "row.get(expr)",
    "item": "row[expr]",
    MAP_ATTRIBUTE_FILTER_DYNAMIC_ACCESS: "map(attribute=expr)",
}

# How a configuration refusal names each row-API misuse. The spelling is the
# kind's shape, never the template's own text, so a message stays one line.
_ROW_API_MISUSE_EXAMPLES: dict[str, str] = {
    ROW_API_DYNAMIC_ACCESS: "row.contract, row.to_dict, row.to_checkpoint_format or a name starting with '_'",
    ROW_FIELD_CALL_ACCESS: (
        "a call on a row field or on part of its value, such as row.keys(), row.items(), row['keys'](), row.name(), "
        "row.get('name')() or row.name[0]()"
    ),
    UNCALLED_GET_ACCESS: "row.get without a call",
}


def describe_dynamic_row_access(dynamic_accesses: Iterable[str]) -> str:
    """``"<kinds> via <examples>"`` for a template's computed-key row accesses, sorted and deduplicated.

    Pass ``Jinja2FieldExtraction.computed_key_accesses``: a row-API misuse kind
    has its own refusal (``describe_row_api_misuse``) and raises ``KeyError`` here.
    """
    kinds = sorted(set(dynamic_accesses))
    return f"{', '.join(kinds)} via {', '.join(_DYNAMIC_ACCESS_EXAMPLES[kind] for kind in kinds)}"


def describe_row_api_misuse(misuses: Iterable[str]) -> str:
    """The refusal text for a template that uses its ``row`` as an object (every template surface shares it).

    It names the replacement for each whole-row operation and never suggests
    ``required_input_fields: []``: no declaration makes these forms work.
    """
    kinds = sorted(set(misuses))
    return (
        f"uses its row as an object ({'; '.join(_ROW_API_MISUSE_EXAMPLES[kind] for kind in kinds)}). A template's "
        "row holds fields and one method, get: row.name, row['name'] and row.get('name', default) read a field, "
        "so row.keys() calls the value of a field named 'keys', and row.contract, row.to_dict and "
        "row.to_checkpoint_format are reserved names, not fields. For the field names use 'row | list', for "
        "name and value pairs 'row | items | list' or 'row | dictsort', for a mapping 'dict(row)'; read a column whose "
        "name is reserved or matches a method as row['contract'] or row['keys']."
    )


def template_loads_name(template_string: str, name: str) -> bool:
    """Whether the template reads the context variable ``name`` anywhere, in any form.

    ``row.x``, ``row | dictsort``, ``[row]``, ``m(row)`` and a macro body's
    ``row.a`` all read the context's ``row``; a template that never does
    cannot see a single row field, whatever its node declares. A ``row`` the
    template binds itself (``{% set row = ... %}``, ``{% for row in ... %}``,
    a macro parameter, ``{% with row = ... %}``) is a local variable, so a
    read of it is not a read of the context; Jinja's own scope analysis
    (``meta.find_undeclared_variables``) says which reads resolve from the
    context. Raises ``TemplateSyntaxError`` for text that does not parse or
    compile.
    """
    validate_jinja_source(template_string)
    ast = _create_field_extraction_environment().parse(template_string)
    return name in meta.find_undeclared_variables(ast)


def template_uses_whole_row(template_string: str, *, row_attribute: str | None = None) -> bool:
    """Whether the template uses ``row`` in any way other than reading one field by its written name.

    ``row.x``, ``row['x']`` and ``row.get('x')`` name the field they read, so
    ``extract_jinja2_field_usage`` lists it. Every other use (``row | tojson``,
    ``dict(row)``, ``row[key]``, ``{% set r = row %}``) can hand on fields the
    text does not name. The answer is by form alone, so it errs towards
    ``True``. With ``row_attribute`` the row nested there counts as well as
    ``row`` itself, which holds it. Raises ``TemplateSyntaxError`` for text
    that does not parse.
    """
    validate_jinja_source(template_string)
    return _cached_template_uses_whole_row(template_string, row_attribute)


_ATTRIBUTE_KEYWORD_FILTERS: frozenset[str] = frozenset({"map", "join", "sort", "unique", "sum", "min", "max"})
_ATTRIBUTE_POSITIONAL_FILTERS: frozenset[str] = frozenset({"selectattr", "rejectattr", "groupby"})
# Largest template the parser is given, in UTF-8 bytes. The node, depth and
# expression bounds are checked only after the whole text is parsed, so this
# sets how long a refusal can take: about 3.2 ms per KB, 0.2 s at this value
# (measured 2026-11-21 in the template-bound sizing study, against 0.05 s at the
# old 16 KiB). An ordinary prompt of this size costs about 5 ms to compile and
# 7 ms per row to render; about 16,000 tokens. The memory the four analysis
# caches below keep does not grow with this value: they share one byte budget.
# What grows with it is the time to refuse. One constant for every template the engine
# parses: LLM transform prompts and query templates, RAG query templates
# (plugins/transforms/rag), LLM-source prompts (plugins/sources/llm) and the
# Azure blob sink's path templates (plugins/sinks/azure_blob_sink.py).
MAX_JINJA_TEMPLATE_BYTES = 64 * 1024
# Entry bound of the four template-analysis caches below. Validation walks a
# graph's templates in the same order every time, and an LRU smaller than that
# walk misses on every call: at 128 a 400-template walk scored 0 hits on its
# second pass (measured 2026-11-20). The bound covers one walk of the largest
# plausible graph, 50 LLM steps x 64 queries plus their prompts (~3,250 texts),
# each analysed with and without ``row_attribute`` (~6,500 keys). It applies to
# each cache; the memory all four keep is bounded by the byte budget below.
_TEMPLATE_ANALYSIS_CACHE_ENTRIES = 8192
# The one byte budget the four caches share, in PROCESS bytes as
# ``sys.getsizeof`` reports them, not UTF-8 bytes: a template holding one
# character outside the BMP is stored at 4 bytes per character, so a 64 KiB
# UTF-8 template can occupy 256 KiB (262,192 bytes measured). Counted: each
# entry's bookkeeping, its value (the field set and every name in it; a wide
# template's set can be ~8x its own text, 513 KB for a 64 KB template naming
# 5,508 fields, measured), and each key object ONCE, however many entries in
# however many caches hold it. The four caches key on the caller's own
# ``str``, so one text analysed by all four, with and without
# ``row_attribute``, is counted once. Not counted: memory the caller would hold
# anyway. Over-counted, which only makes the bound conservative: interned or
# shared names inside values, and key objects such as ``"row"`` that outlive
# the cache. The entry count alone stopped bounding memory once one template
# may be 64 KiB: 8,192 such entries hold over 512 MiB of text per cache.
# Sizing: one pipeline's template text is at most its inline file text
# (``BLOB_INLINE_AGGREGATE_BYTE_CAP``, going to 4 MiB) plus its inline YAML
# (``MAX_IN_MEMORY_PIPELINE_YAML_BYTES``, 2 MiB), ~6 MiB of UTF-8, at most
# ~24 MiB in memory at 4 bytes per character and counted once. Bookkeeping and
# ordinary values add at most ~4 x 8,192 entries x ~0.75 KiB (measured), ~24 MiB.
# So one worst-case walk costs ~48 MiB, and 128 MiB holds two of them (several
# sessions or prompt versions) with the second pass still hitting. 128 MiB is
# also the most the four caches together retain, by this estimate; per-cache
# budgets would count shared text up to four times and allow 4 x the budget.
# A pipeline of maximally wide templates (values ~8x text) cannot be held
# whole: its walk misses and re-analyses, but memory stays bounded.
_TEMPLATE_ANALYSIS_BUDGET_BYTES = 128 * 1024 * 1024
# Bookkeeping per entry beyond its value and key objects: its slots in its
# cache's order and in the shared order, the (value, entry) pair, the entry
# record and the key tuple. Measured on CPython 3.14 and rounded up.
_TEMPLATE_ANALYSIS_ENTRY_OVERHEAD_BYTES = 512
# Bookkeeping per distinct key object in the shared ledger: the record and its
# dict slot. Measured on CPython 3.14 and rounded up.
_TEMPLATE_ANALYSIS_HELD_OBJECT_OVERHEAD_BYTES = 192


class TemplateAnalysisCacheInfo(NamedTuple):
    """``functools`` ``cache_info()`` fields, plus the shared byte budget and the bytes it currently holds."""

    hits: int
    misses: int
    maxsize: int
    currsize: int
    maxbytes: int
    currbytes: int


class _EntryOwner(Protocol):
    """The cache an entry lives in, as the shared budget sees it: only able to drop a key."""

    def __delitem__(self, key: tuple[object, ...], /) -> None: ...


@dataclass(frozen=True, slots=True, eq=False)
class _AnalysisEntry:
    """One retained analysis. Hashed by identity, so the shared recency order can hold it."""

    owner: _EntryOwner
    key: tuple[object, ...]
    cost: int


@dataclass(slots=True)
class _HeldObject:
    """A key object the budget counts once, and how many entries hold it."""

    key_object: object
    size: int
    users: int


class _TemplateAnalysisBudget:
    """The byte budget the four template-analysis caches share, and the one lock that guards it and them.

    ``order`` holds every entry of every cache, least recently used first;
    over budget, the oldest entry anywhere is evicted. ``held`` counts each
    key object once by identity: an equal but distinct string is separate
    memory and is counted separately. Every method runs with ``lock`` held.
    """

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.order: OrderedDict[_AnalysisEntry, None] = OrderedDict()
        self.held: dict[int, _HeldObject] = {}
        self.retained_bytes = 0

    def admit(self, entry: _AnalysisEntry) -> None:
        """Count an entry its cache has just stored, then evict the oldest entries until the budget holds."""
        self.order[entry] = None
        self.retained_bytes += entry.cost
        for key_object in entry.key:
            if id(key_object) in self.held:
                self.held[id(key_object)].users += 1
            else:
                size = sys.getsizeof(key_object) + _TEMPLATE_ANALYSIS_HELD_OBJECT_OVERHEAD_BYTES
                self.held[id(key_object)] = _HeldObject(key_object, size, 1)
                self.retained_bytes += size
        while self.retained_bytes > self.max_bytes:
            self.forget(next(iter(self.order)))

    def forget(self, entry: _AnalysisEntry) -> None:
        """Drop an entry from its cache and the order, releasing each key object no other entry holds."""
        del self.order[entry]
        del entry.owner[entry.key]
        self.retained_bytes -= entry.cost
        for key_object in entry.key:
            record = self.held[id(key_object)]
            record.users -= 1
            if record.users == 0:
                del self.held[id(key_object)]
                self.retained_bytes -= record.size


_TEMPLATE_ANALYSIS_BUDGET = _TemplateAnalysisBudget(_TEMPLATE_ANALYSIS_BUDGET_BYTES)


class _TemplateAnalysisCache[*Ts, R](Protocol):
    """The ``functools.lru_cache`` surface the analysis caches keep: call, ``cache_info()``, ``cache_clear()``, ``__wrapped__``."""

    __wrapped__: Callable[[*Ts], R]
    cache_info: Callable[[], TemplateAnalysisCacheInfo]
    cache_clear: Callable[[], None]

    def __call__(self, *args: *Ts) -> R: ...


def _template_analysis_cache[*Ts, R](
    value_bytes: Callable[[R], int],
    *,
    budget: _TemplateAnalysisBudget = _TEMPLATE_ANALYSIS_BUDGET,
    max_entries: int = _TEMPLATE_ANALYSIS_CACHE_ENTRIES,
) -> Callable[[Callable[[*Ts], R]], _TemplateAnalysisCache[*Ts, R]]:
    """A least-recently-used memo of one pure analysis, bounded by ``max_entries`` and by the shared ``budget``.

    As with ``functools.lru_cache``: an exception is never cached, the
    analysis runs outside the lock, and concurrent misses on one key may both
    compute (the first stored result is kept). An entry that alone exceeds
    the budget is computed and returned but never retained, so one oversize
    text cannot empty the caches for nothing. ``value_bytes`` estimates what
    a value keeps alive; it runs once, when the entry is stored.
    """

    def decorate(function: Callable[[*Ts], R]) -> _TemplateAnalysisCache[*Ts, R]:
        lock = budget.lock
        order = budget.order
        entries: OrderedDict[tuple[object, ...], tuple[R, _AnalysisEntry]] = OrderedDict()
        hits = 0
        misses = 0

        def cached(*args: *Ts) -> R:
            nonlocal hits, misses
            with lock:
                if args in entries:
                    entries.move_to_end(args)
                    value, entry = entries[args]
                    order.move_to_end(entry)
                    hits += 1
                    return value
                misses += 1
            value = function(*args)
            cost = _TEMPLATE_ANALYSIS_ENTRY_OVERHEAD_BYTES + value_bytes(value)
            if cost + sum(sys.getsizeof(arg) + _TEMPLATE_ANALYSIS_HELD_OBJECT_OVERHEAD_BYTES for arg in args) > budget.max_bytes:
                return value
            with lock:
                if args not in entries:
                    entry = _AnalysisEntry(entries, args, cost)
                    entries[args] = (value, entry)
                    budget.admit(entry)
                    if len(entries) > max_entries:
                        budget.forget(next(iter(entries.values()))[1])
            return value

        def cache_info() -> TemplateAnalysisCacheInfo:
            with lock:
                return TemplateAnalysisCacheInfo(hits, misses, max_entries, len(entries), budget.max_bytes, budget.retained_bytes)

        def cache_clear() -> None:
            nonlocal hits, misses
            with lock:
                for _value, entry in list(entries.values()):
                    budget.forget(entry)
                hits = 0
                misses = 0

        functools.update_wrapper(cached, function)
        cache = cast("_TemplateAnalysisCache[*Ts, R]", cached)
        cache.cache_info = cache_info
        cache.cache_clear = cache_clear
        return cache

    return decorate


def _no_value_bytes(_value: None) -> int:
    return 0


def _flag_bytes(_value: bool) -> int:
    return 0


def _name_set_bytes(names: frozenset[str]) -> int:
    """The set and every name in it: the parser makes the names, so the entry is their only holder."""
    return sys.getsizeof(names) + sum(map(sys.getsizeof, names))


def _field_usage_bytes(usage: Jinja2FieldExtraction) -> int:
    """The record, its field set and its kinds tuple; the kind strings are module constants and are not counted."""
    return sys.getsizeof(usage) + _name_set_bytes(usage.fields) + sys.getsizeof(usage.dynamic_accesses)


class TemplateSourceRefusedError(ValueError):
    """Template text refused before or during analysis: over a source bound, or nested too deeply to analyse.

    A ``ValueError``, so every caller that handled these refusals as
    ``ValueError`` still does; a caller that must not catch every
    ``ValueError`` (the advisor summary) catches this type.
    """


class TemplateSourceTooLargeError(TemplateSourceRefusedError):
    """A template's source is over ``MAX_JINJA_TEMPLATE_BYTES``; carries both figures.

    A ``ValueError``, so every caller that already handles the size refusal
    still does; a caller that knows the template's position names it with
    :func:`template_size_refusal`.
    """

    def __init__(self, size_bytes: int, limit_bytes: int) -> None:
        self.size_bytes = size_bytes
        self.limit_bytes = limit_bytes
        super().__init__(f"Template exceeds {limit_bytes} UTF-8 bytes")


class PromptTemplateRefusal(ValueError):
    """A template refused for its size or nesting, in a sentence that names its position and quotes no template text.

    The plugin validators raise it, so pydantic reports it as a validation
    error; authoring validation shows it as written, where it shows other
    plugin option errors only in a generic sentence.
    """


def template_nesting_refusal(position: str) -> str:
    """The refusal for a template whose loops or blocks nest deeper than Python's compiler allows."""
    return f"{position} is too deeply nested to compile: its loops or blocks nest deeper than Python allows. Flatten the nesting."


def template_number_literal_refusal(position: str) -> str:
    """The refusal for a template holding an integer literal longer than Python will read."""
    return f"{position} contains a number literal too long to read. Shorten the number or quote it as text."


def template_size_refusal(position: str, size_bytes: int, limit_bytes: int) -> str:
    """The refusal for one prompt template over the bound, naming where it sits."""
    return (
        f"{position} is {size_bytes} bytes; the limit for one prompt template is {limit_bytes} bytes. "
        "Shorten it, or move reference text into a file_inject step and read it from the row."
    )


def validate_jinja_source(source: str) -> None:
    """Bound parser input before Jinja sees a web or YAML authored template."""
    if len(source) > MAX_JINJA_TEMPLATE_BYTES or len(source.encode("utf-8")) > MAX_JINJA_TEMPLATE_BYTES:
        raise TemplateSourceTooLargeError(len(source.encode("utf-8")), MAX_JINJA_TEMPLATE_BYTES)
    _validate_bounded_jinja_source(source)


@_template_analysis_cache(_no_value_bytes)
def _validate_bounded_jinja_source(source: str) -> None:
    """Reuse pure checks of exact bounded text; size admission runs first."""
    if source.count("{%") > 64 or source.count("{{") > 256:
        raise TemplateSourceRefusedError("Template has too many Jinja expressions or blocks")
    depth = 0
    for character in source:
        if character in "([":
            depth += 1
            if depth > 64:
                raise TemplateSourceRefusedError("Template expression nesting exceeds 64")
        elif character in ")]":
            depth = max(0, depth - 1)


# None retains a computed dictionary write key without inventing its value.
# API and macro carriers currently produce concrete paths; row carriers may
# contain unknown segments, which must match both literal and computed reads.
_CarrierPath = tuple[str | int | None, ...]
_CarrierPathPattern = tuple[str | int | None, ...]
_MacroAliases = dict[str, frozenset[str]]
_MacroContainerAliases = dict[str, dict[_CarrierPath, frozenset[str]]]


@dataclass(frozen=True, slots=True)
class Jinja2FieldExtraction:
    """Concrete and dynamic row-field references found in a Jinja2 template."""

    fields: frozenset[str]
    dynamic_accesses: tuple[str, ...] = ()

    @property
    def has_dynamic_access(self) -> bool:
        """Return whether the template has row[expr] or row.get(expr)."""
        return bool(self.dynamic_accesses)

    @property
    def row_api_misuses(self) -> tuple[str, ...]:
        """The kinds that use the row as an object (``ROW_API_MISUSE_KINDS``), refused under every declaration."""
        return tuple(kind for kind in self.dynamic_accesses if kind in ROW_API_MISUSE_KINDS)

    @property
    def computed_key_accesses(self) -> tuple[str, ...]:
        """The computed-key kinds (``row[k]``, ``row.get(k)``, ``carrier-limit`` ...), which ``[]`` admits."""
        return tuple(kind for kind in self.dynamic_accesses if kind not in ROW_API_MISUSE_KINDS)


# The deepest template tree admitted, counted from the root's children at 1.
# The sandbox refuses deeper trees before compiling
# (``plugins/infrastructure/templates.py`` ``_check_template_ast`` imports this
# number) and the field analysis below refuses the same depth, so the analysis
# never refuses a template the sandbox compiles.
MAX_TEMPLATE_AST_DEPTH = 64


class TemplateTooDeeplyNestedError(TemplateSourceRefusedError):
    """A template nests deeper than the analysis walks; the analysis recurses, so it refuses first."""

    def __init__(self) -> None:
        super().__init__(f"Template is too deeply nested to analyse (more than {MAX_TEMPLATE_AST_DEPTH} levels)")


def int_literal_too_long_to_render(value: int) -> bool:
    """Whether Python refuses to write ``value`` as decimal text, decided without converting it.

    Python refuses an int with more decimal digits than
    ``sys.get_int_max_str_digits()`` (4300 by default; the sign is not counted:
    measured, ``repr(-(10**4300 - 1))`` renders and ``repr(10**4300)`` refuses).
    A value has more than D digits exactly when ``abs(value) >= 10**D``. Since
    ``2**(3*D) = 8**D < 10**D``, a value of at most ``3*D`` bits is under the
    limit; only a longer one is compared with ``10**D``, integer arithmetic on a
    number of about ``3.33*D`` bits. A limit of 0 disables Python's check, so
    nothing is refused.
    """
    limit = sys.get_int_max_str_digits()
    if limit == 0 or value.bit_length() <= 3 * limit:
        return False
    smallest_too_long: int = 10**limit  # int ** int is typed Any (a negative exponent gives a float); limit > 0 here
    return abs(value) >= smallest_too_long


class TemplateNumberLiteralTooLongError(TemplateSourceRefusedError):
    """An integer literal Python will not convert between text and int (``sys.get_int_max_str_digits()`` digits).

    A decimal literal over the limit fails in Jinja's lexer (``int()``); a hex,
    octal or binary one is read, but its value cannot be written back as
    decimal text, which Jinja's code generator does for every constant.
    """

    def __init__(self) -> None:
        super().__init__("Template contains a number literal too long to read")


class _FieldExtractionEnvironment(Environment):
    """Plain parse for analysis, with the depth bound the sandbox applies before compiling.

    The analysis visitors and Jinja's own scope analysis recurse over the
    tree, and the parser recurses over the text, so a deep chain could raise
    ``RecursionError`` here. Both become :class:`TemplateTooDeeplyNestedError`,
    a ``ValueError`` like the size refusal, which callers already handle. The
    depth is measured without recursion. The sandbox refuses the same depth
    (``plugins/infrastructure/templates.py`` ``_check_template_ast``), so no
    template that compiles is refused here.
    """

    def parse(self, source: str, name: str | None = None, filename: str | None = None) -> Template:
        try:
            ast = super().parse(source, name=name, filename=filename)
        except RecursionError as exc:
            raise TemplateTooDeeplyNestedError() from exc
        except ValueError as exc:
            # Jinja's lexer reads an integer literal with ``int()``, which refuses
            # more than 4300 digits with a bare ValueError. Its string unescape is
            # already wrapped as TemplateSyntaxError, so a bare ValueError from
            # this call is that literal. A subclass (an owned refusal, a Unicode
            # error) is not this cause and is re-raised unchanged.
            if type(exc) is not ValueError:
                raise
            raise TemplateNumberLiteralTooLongError() from exc
        pending = [(child, 1) for child in ast.iter_child_nodes()]
        while pending:
            node, depth = pending.pop()
            if depth > MAX_TEMPLATE_AST_DEPTH:
                raise TemplateTooDeeplyNestedError()
            if type(node) is Const and type(node.value) is int and int_literal_too_long_to_render(node.value):
                # jinja2.meta runs the code generator, which writes repr() of every constant.
                raise TemplateNumberLiteralTooLongError()
            pending.extend((child, depth + 1) for child in node.iter_child_nodes())
        return ast


def _create_field_extraction_environment() -> Environment:
    return _FieldExtractionEnvironment(autoescape=True)


def extract_jinja2_field_usage(
    template_string: str,
    namespace: str = "row",
    *,
    row_attribute: str | None = None,
) -> Jinja2FieldExtraction:
    """Extract concrete fields and flag dynamic row-field access.

    Dynamic accesses such as ``row[key]`` and ``row.get(key)`` cannot be
    resolved to a concrete field name at parse time. They are therefore
    reported separately so security-sensitive callers can fail closed instead
    of treating an empty concrete-field set as "no row fields referenced."
    A template whose aliases hold themselves too deeply to follow (see
    ``_MAX_CARRIER_PATHS_PER_ALIAS``) reports ``carrier-limit``: nothing read
    through them can be named.

    This analysis is configuration's early error, not a confidentiality
    control: what a template can read at render is the node's declaration,
    enforced by projecting the row (ADR-051). A whole row used as a value
    (``row|items``, ``dict(row)``) therefore holds only the declared fields
    and is not reported here.

    ``row_attribute`` names where the row lives when ``namespace`` is not the
    row itself: multi-query binds ``row`` to the query's variables and the row
    to ``row.source_row``, so ``row_attribute="source_row"`` analyses
    ``row.source_row`` / ``row['source_row']`` as the row.
    """
    validate_jinja_source(template_string)
    return _cached_jinja2_field_usage(template_string, namespace, row_attribute)


@_template_analysis_cache(_field_usage_bytes)
def _cached_jinja2_field_usage(template_string: str, namespace: str, row_attribute: str | None) -> Jinja2FieldExtraction:
    """Reuse immutable analysis of exact text and parameters."""
    env = _create_field_extraction_environment()
    ast = env.parse(template_string)
    if row_attribute is not None:
        root = _nested_row_root(namespace, row_attribute)
        ast = _NestedRowRoot(namespace, row_attribute, root).visit(ast)
        namespace = root
    return _field_usage(ast, namespace)


def extract_jinja2_context_fields(template_string: str, namespace: str = "row", *, row_attribute: str) -> frozenset[str]:
    """The names a template reads on its context ``namespace`` itself, the row nested at ``namespace.row_attribute`` excluded.

    Multi-query binds ``row`` to the query's variables and the row to
    ``row.source_row``. A read through the nested row is a column read
    (``extract_jinja2_field_usage(..., row_attribute=...)`` owns it), never a
    context name: ``row.source_row.get('meta', '').upper()`` reads the
    column ``meta`` and calls a method on its value, so the context names it
    reads are none. Analysing the context with the nested row still in place
    walks into that chain and reports ``upper`` as a variable the query
    never binds. The nested row is rewritten to its own root first, exactly
    as the column analysis does, so the two analyses split one template
    between them.
    """
    validate_jinja_source(template_string)
    return _cached_jinja2_context_fields(template_string, namespace, row_attribute)


@_template_analysis_cache(_name_set_bytes)
def _cached_jinja2_context_fields(template_string: str, namespace: str, row_attribute: str) -> frozenset[str]:
    """Keep row and context analyses distinct after source admission."""
    ast = _create_field_extraction_environment().parse(template_string)
    ast = _NestedRowRoot(namespace, row_attribute, _nested_row_root(namespace, row_attribute)).visit(ast)
    return _field_usage(ast, namespace).fields


@_template_analysis_cache(_flag_bytes)
def _cached_template_uses_whole_row(template_string: str, row_attribute: str | None) -> bool:
    """Reuse the answer for exact text; source admission runs first."""
    ast: Node = _create_field_extraction_environment().parse(template_string)
    roots = {"row"}
    if row_attribute is not None:
        root = _nested_row_root("row", row_attribute)
        ast = _NestedRowRoot("row", row_attribute, root).visit(ast)
        roots.add(root)

    def names_a_field(argument: Node) -> bool:
        return isinstance(argument, Const) and isinstance(argument.value, str) and argument.value != row_attribute

    field_reads = [node.node for node in ast.find_all(Getattr) if node.attr not in TEMPLATE_ROW_METHODS]
    field_reads += [node.node for node in ast.find_all(Getitem) if names_a_field(node.arg)]
    field_reads += [
        node.node.node
        for node in ast.find_all(Call)
        if isinstance(node.node, Getattr) and node.node.attr in TEMPLATE_ROW_METHODS and node.args and names_a_field(node.args[0])
    ]
    by_name = {id(node) for node in field_reads}
    return any(node.name in roots and node.ctx == "load" and id(node) not in by_name for node in ast.find_all(Name))


def _nested_row_root(namespace: str, row_attribute: str) -> str:
    """The root name a nested row is rewritten to: a dotted name no template can spell or shadow."""
    return f"{namespace}.{row_attribute}"


def _field_usage(ast: Template, namespace: str) -> Jinja2FieldExtraction:
    """The concrete fields and dynamic accesses of ``namespace`` in a parsed template."""
    (
        namespaces,
        api_aliases,
        row_api_container_aliases,
        row_value_aliases,
        row_collection_aliases,
        row_container_aliases,
        carrier_limit_reached,
        row_receivers,
    ) = _field_extraction_context(ast, namespace)
    fields: set[str] = set()
    dynamic_accesses: list[str] = []
    _walk_ast(
        ast,
        namespaces,
        api_aliases,
        row_api_container_aliases,
        row_value_aliases,
        row_collection_aliases,
        row_container_aliases,
        fields,
        dynamic_accesses,
        _called_nodes(ast),
        row_receivers,
    )
    for kind in _shifted_varargs_splat_kinds(
        ast, namespaces, api_aliases, row_api_container_aliases, row_collection_aliases, row_container_aliases
    ):
        _append_dynamic_access(dynamic_accesses, kind)
    if carrier_limit_reached:
        _append_dynamic_access(dynamic_accesses, CARRIER_LIMIT_DYNAMIC_ACCESS)
    return Jinja2FieldExtraction(fields=frozenset(fields), dynamic_accesses=tuple(dynamic_accesses))


class _NestedRowRoot(NodeTransformer):
    """Rewrite ``<namespace>.<attribute>`` and ``<namespace>['<attribute>']`` to one root name."""

    def __init__(self, namespace: str, attribute: str, root: str) -> None:
        self._namespace = namespace
        self._attribute = attribute
        self._root = root

    def visit_Getattr(self, node: Getattr) -> Node:
        if isinstance(node.node, Name) and node.node.name == self._namespace and node.attr == self._attribute:
            return Name(self._root, "load", lineno=node.lineno)
        return self.generic_visit(node)

    def visit_Getitem(self, node: Getitem) -> Node:
        if (
            isinstance(node.node, Name)
            and node.node.name == self._namespace
            and isinstance(node.arg, Const)
            and node.arg.value == self._attribute
        ):
            return Name(self._root, "load", lineno=node.lineno)
        return self.generic_visit(node)


def extract_jinja2_fields(
    template_string: str,
    namespace: str = "row",
) -> frozenset[str]:
    """Extract field names accessed via namespace.field or namespace["field"].

    NOTE: This is a development helper for discovering template dependencies.
    Results should be reviewed and explicitly declared in config as
    `required_input_fields` - do NOT use this for automatic runtime population.

    Args:
        template_string: Jinja2 template to parse
        namespace: Variable name to search for (default: "row")

    Returns:
        Frozenset of field names found (may include conditionally-used fields)

    Raises:
        jinja2.TemplateSyntaxError: If template is malformed

    Examples:
        >>> extract_jinja2_fields("{{ row.name }}")
        frozenset({'name'})

        >>> extract_jinja2_fields("{{ row.a }} and {{ row.b }}")
        frozenset({'a', 'b'})

        >>> extract_jinja2_fields('{{ row["field-with-dashes"] }}')
        frozenset({'field-with-dashes'})

        >>> extract_jinja2_fields("{% if row.active %}{{ row.value }}{% endif %}")
        frozenset({'active', 'value'})  # Extracts all, even conditional

        >>> extract_jinja2_fields("{{ lookup.data }}")  # Different namespace
        frozenset()
    """
    validate_jinja_source(template_string)
    env = _create_field_extraction_environment()
    ast = env.parse(template_string)
    (
        namespaces,
        api_aliases,
        row_api_container_aliases,
        row_value_aliases,
        row_collection_aliases,
        row_container_aliases,
        _,
        row_receivers,
    ) = _field_extraction_context(ast, namespace)
    fields: set[str] = set()
    dynamic_accesses: list[str] = []
    _walk_ast(
        ast,
        namespaces,
        api_aliases,
        row_api_container_aliases,
        row_value_aliases,
        row_collection_aliases,
        row_container_aliases,
        fields,
        dynamic_accesses,
        _called_nodes(ast),
        row_receivers,
    )
    return frozenset(fields)


# Row names excluded from field extraction: the one method (TEMPLATE_ROW_METHODS,
# read as a Call pattern, row.get("field")) and the retired PipelineRow API
# (RETIRED_ROW_API_NAMES). At render a TemplateRow refuses a retired name in
# attribute form (``row.contract``, ``row | attr('contract')``) whatever the
# declaration, and configuration refuses the same text first, so a template
# still spelling the old API never reads a column of that name; the column is
# read as row['contract']. "keys", "items" and "values" are NOT excluded: they
# are column names in user data (e.g. row.items in a for loop), and attribute
# syntax on a template row reads a field.
_PIPELINE_ROW_API_NAMES: frozenset[str] = TEMPLATE_ROW_METHODS | RETIRED_ROW_API_NAMES

# Literal expression nodes: their value is never callable.
_LITERAL_NODES: tuple[type[Node], ...] = (Const, List, Tuple, DictNode)

# The builtin filters whose result can be their operand's own element: over a
# collection that may hold the row they may return the row object itself
# (``([row] | first).keys()``). Every other builtin filter builds a new value
# from its operand (``row | list`` a list of names, ``row | tojson`` a string,
# ``row | safe`` markup), so a method on its result is that value's method.
_ELEMENT_RETURNING_FILTERS: frozenset[str] = frozenset({"first", "last", "random", "min", "max"})

# The builtin filters whose result is made of their operand's own elements, one
# element or a collection of them (reordered, filtered, grouped into chunks or
# paired with their keys): over row data every element is still row data, and
# over the row object or a dict built from it every element is a field name or
# a name and value pair. ``groupby`` is not one: its grouper is an attribute of
# each element, which may be a method. ``map`` is judged by the filter it maps
# (``_is_row_field_call``).
_ELEMENT_FILTERS: frozenset[str] = _ELEMENT_RETURNING_FILTERS | frozenset(
    {"batch", "dictsort", "items", "list", "reject", "rejectattr", "reverse", "select", "selectattr", "slice", "sort", "unique"}
)

# The builtin filters that build a new string, number or markup value from
# their operand, whatever it holds: their result is never callable. (``int`` and
# ``float`` can return their default argument and ``sum`` its start argument,
# so, like every filter here, they count only when each argument is a literal
# or row data.)
_VALUE_BUILDING_FILTERS: frozenset[str] = frozenset(
    {
        "abs",
        "capitalize",
        "center",
        "count",
        "e",
        "escape",
        "filesizeformat",
        "float",
        "forceescape",
        "format",
        "indent",
        "int",
        "join",
        "length",
        "lower",
        "pprint",
        "replace",
        "round",
        "safe",
        "string",
        "striptags",
        "sum",
        "title",
        "tojson",
        "trim",
        "truncate",
        "upper",
        "urlencode",
        "urlize",
        "wordcount",
        "wordwrap",
        "xmlattr",
    }
)

# The filters whose result over row data is row data, alone or mapped over its elements.
_MAPPABLE_ROW_DATA_FILTERS: frozenset[str] = _ELEMENT_FILTERS | _VALUE_BUILDING_FILTERS

# The builtin filters that can return their operand (or their default argument)
# unchanged: ``(row | default({})).keys()`` still calls on the row object.
_OPERAND_RETURNING_FILTERS: frozenset[str] = frozenset({"default", "d"})

# A dict's own attributes. Attribute syntax on a dict finds one of these first
# (``dict(row).items`` is the method) and reads a key for any other name
# (``dict(row).note`` is the field).
_DICT_ATTRIBUTE_NAMES: frozenset[str] = frozenset(name for name in dir(dict) if not name.startswith("_"))


@dataclass(frozen=True, slots=True)
class _RowReceiverNames:
    """The names a call's receiver can be judged by: each a subset of the names that may carry the row's fields.

    ``objects`` may hold the row object itself, on which attribute and item
    syntax always read a field. ``mappings`` may hold a dict built from the
    row (``{% set d = dict(row) %}``), on which a dict attribute is the dict's
    own and any other name reads a field. ``data`` holds row data at every
    binding (``{% set m = row.meta %}``, ``{% for c in row.meta %}``,
    ``_row_data_names``): calling one calls a field's value or part of it.
    """

    objects: frozenset[str]
    mappings: frozenset[str]
    data: frozenset[str]


def _membership_fields(
    node: Compare, receivers: _RowReceiverNames, collections: frozenset[str], containers: dict[str, frozenset[_CarrierPath]]
) -> Iterable[str]:
    left = node.expr
    for operand in node.ops:
        if (
            operand.op in ("in", "notin")
            and isinstance(left, Const)
            and isinstance(left.value, str)
            and _node_may_be_the_row(operand.expr, receivers.objects, collections, containers)
        ):
            yield left.value
        left = operand.expr


def _walk_ast(
    node: Node,
    namespaces: frozenset[str],
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    row_value_aliases: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
    fields: set[str],
    dynamic_accesses: list[str],
    called: frozenset[int],
    row_receivers: _RowReceiverNames,
) -> None:
    """Recursively walk AST to find namespace attribute/item accesses.

    Args:
        node: Current AST node
        namespaces: Variable names to search for, including direct aliases
        fields: Set to accumulate found field names (mutated)
        dynamic_accesses: List to accumulate dynamic access kinds (mutated)
        called: ``id`` of every node the template calls (``_called_nodes``)
        row_receivers: names that may hold the row object or a dict built from it (``_RowReceiverNames``)
    """
    if isinstance(node, Compare):
        fields.update(_membership_fields(node, row_receivers, row_collection_aliases, row_container_aliases))

    if isinstance(node, Call):
        alias_kind = _row_api_alias_expression_kind(node.node, api_aliases, row_api_container_aliases)
        if alias_kind is not None:
            _append_dynamic_access(dynamic_accesses, alias_kind)
        if _is_row_field_call(node.node, namespaces, row_receivers, row_collection_aliases, row_container_aliases):
            _append_dynamic_access(dynamic_accesses, ROW_FIELD_CALL_ACCESS)

    if (
        isinstance(node, Getattr)
        and node.attr in TEMPLATE_ROW_METHODS
        and id(node) not in called
        and _node_is_row_object_expression(node.node, namespaces, row_collection_aliases, row_container_aliases)
    ):
        # ``{{ row.get }}`` renders a bound method, and ``{% set g = row.get %}``
        # hands the method on: the one method is called where it is named.
        _append_dynamic_access(dynamic_accesses, UNCALLED_GET_ACCESS)

    if (
        isinstance(node, Call)
        and isinstance(node.node, Getattr)
        and _node_may_be_row_receiver(node.node.node, namespaces, row_collection_aliases, row_container_aliases)
        and node.node.attr == "get"
    ):
        # Handle row.get("field") syntax and fail-visible dynamic keys.
        key_arg = _call_positional_or_keyword_value(node, 0, "key")
        if isinstance(key_arg, Const) and isinstance(key_arg.value, str):
            fields.add(key_arg.value)
        elif (
            key_arg is not None
            or _has_unknown_star_values(node.dyn_args)
            or _has_unknown_kwarg_values(node.dyn_kwargs)
            or _node_references_tracked_row(node.dyn_args, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
            or _node_references_tracked_row(node.dyn_kwargs, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
        ):
            _append_dynamic_access(dynamic_accesses, "get")

    if (
        isinstance(node, Call)
        and isinstance(node.node, Getattr)
        and _node_may_be_row_receiver(node.node.node, namespaces, row_collection_aliases, row_container_aliases)
        and node.node.attr in _PIPELINE_ROW_API_NAMES
        and node.node.attr != "get"
    ):
        _append_dynamic_access(dynamic_accesses, ROW_API_DYNAMIC_ACCESS)

    # Handle row.field_name syntax (Getattr node)
    # Exclude PipelineRow API names (get, keys, contract, etc.) — these are
    # object methods/properties, not row data fields.
    if (
        isinstance(node, Getattr)
        and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
        and _is_blocked_row_attribute_name(node.attr)
    ):
        _append_dynamic_access(dynamic_accesses, ROW_API_DYNAMIC_ACCESS)

    if (
        isinstance(node, Getattr)
        and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
        and not _is_blocked_attr_filter_name(node.attr)
    ):
        fields.add(node.attr)

    # Handle row["field_name"] syntax and fail-visible dynamic keys.
    if isinstance(node, Getitem) and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
        if isinstance(node.arg, Const) and isinstance(node.arg.value, str):
            fields.add(node.arg.value)
        else:
            _append_dynamic_access(dynamic_accesses, "item")

    if isinstance(node, Filter):
        _record_dynamic_attribute_filter_access(
            node, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases, fields, dynamic_accesses
        )

    # Recurse into child nodes
    for child in node.iter_child_nodes():
        _walk_ast(
            child,
            namespaces,
            api_aliases,
            row_api_container_aliases,
            row_value_aliases,
            row_collection_aliases,
            row_container_aliases,
            fields,
            dynamic_accesses,
            called,
            row_receivers,
        )


def _called_nodes(ast: Node) -> frozenset[int]:
    """The ``id`` of every expression a template calls (the callee of each ``Call``)."""
    return frozenset(id(call.node) for call in ast.find_all(Call))


@trust_boundary(
    tier=3,
    source="the callee expression of one Call node in a parsed operator-authored Jinja template",
    source_param="callee",
    suppresses=("R5",),
    invariant=(
        "classifies the callee by AST node type only: True for an attribute or attr-filter lookup that reads a "
        "field (any name but the row's one method or a reserved name on the row object; a name that is not a "
        "dict attribute on a dict built from the row), an item lookup or element filter on anything carrying the "
        "row's fields or on row data by this same test, a value-building builtin filter over either, a map of one "
        "of those filters, a name every binding of which is row data, a method call on row data (a value's own get "
        "included), a list or tuple literal of row data and literals, a concatenation, "
        "arithmetic, comparison, negation, conditional or boolean expression over row data and literals, or a "
        "row.get(...) or default filter whose fallback is absent, a literal or itself row data by this same "
        "test, each filter or method counting only when every argument is a literal or row data; every other "
        "shape returns False, the explicit no-match result; nothing is evaluated or coerced"
    ),
    non_raising=True,
)
def _is_row_field_call(
    callee: Node,
    namespaces: frozenset[str],
    row_receivers: _RowReceiverNames,
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether a call's callee reads a row field: ``row.keys()``, ``row['keys']()``, ``(row | attr('x'))()``, ``row.get('x')()``.

    A field value is plain data (a string, number, boolean, None, list or
    mapping), so calling it fails every row. ``row.get(...)`` is the row's one
    method; a retired name (``row.to_dict()``) is reported as the row API
    instead.

    Which attribute reads a field depends on the receiver. On the row object
    itself (``_node_may_be_the_row``) every attribute does. On a dict built
    from the row (``_node_may_be_a_row_mapping``: ``dict(row)``) a dict
    attribute is the dict's own method (``dict(row).items()``) and any other
    name reads a field (``dict(row).note()``). On any other value, a field's
    (``row.note.upper()``, ``(row.a ~ row.b).upper()``) or a filter's over the
    whole row (``(row | list).count(x)``, ``(row | tojson).upper()``), the
    attribute is that value's own and not a row call.

    An item of anything that carries the row's fields
    (``_node_is_row_object_expression``) is data, a field value, a field name
    or a character, so calling one is a row call whatever the receiver; so is
    an element one of ``first``, ``last``, ``random``, ``min`` or ``max``
    takes from it (``(row | first)()`` calls a field name). This predicate is
    also the test for ROW DATA: an expression whose value is a field's value
    or is built only from row data and literals. Row data is never callable,
    because a row holds plain data. It is:

    - an item of row data, or an element an ``_ELEMENT_FILTERS`` filter takes
      from row data, from the row object or from a dict built from it
      (``row.tags[0]``, ``(row.tags | select | first)``, ``(row | items | list)``);
    - the result of a ``_VALUE_BUILDING_FILTERS`` filter over anything that
      carries the row's fields (``row.note | upper``, ``row | tojson``), or of
      ``map`` of one of those filters or of an element filter over row data;
    - a name every binding of which is row data (``_RowReceiverNames.data``:
      ``{% set m = row.tags %}``, ``{% for c in row.tags %}``);
    - what a method on row data returns (``row.note.upper()``,
      ``row.note.split(',')``, a mapping value's own ``row.meta.get('x')``);
    - a list or tuple written only of row data and literals
      (``[row.note, 'x']``), so an item or element of it and a name a loop
      over it binds (``{% for c in [row.note] %}``) are row data too;
    - a concatenation with row data (``row.note ~ 'x'``, always a string), a
      comparison or ``not`` of it (a boolean), and arithmetic, a negation, a
      conditional or ``and``/``or`` whose operands are row data or literals.

    A filter or a method counts only when every argument is a literal or row
    data: ``int(default)``, ``sum(start)``, ``batch(n, fill_with)`` and
    ``dict.get(key, default)`` can return an argument, which may be callable.
    What this test does NOT take for row data, so a call on it is admitted:
    an attribute of row data, which configuration cannot resolve without the
    value's type — on a string it is the value's own method
    (``row.tags[0].upper()`` and ``(row.note | attr('upper'))()`` work), on
    a mapping Jinja reads the item (``row.meta.x()``, and an element of
    ``map(attribute=...)``, calls row data and fails the row at render); an
    element of ``groupby`` (its grouper is an attribute); a name bound
    anywhere to anything else; and a name this flow-insensitive test does
    not follow into a binding: a macro parameter, whatever its call sites
    pass (``{{ f(row.note) }}``), and an attribute of a ``namespace()``. A
    call the test admits that does call row data fails that row at render,
    routed with a value-free reason like any render failure.
    So is calling what ``get`` returns, a field value, when ``get`` cannot
    return its default or the default is a literal or is itself row data by
    this same test (``row.get('x', row.y)()``): any other default
    (``row.get('x', range)``) may be callable. ``default`` over row data with
    such a fallback is row data too (``(row.x | default('y'))()``).
    """
    if isinstance(callee, Getattr):
        return not _is_blocked_row_attribute_name(callee.attr) and _receiver_reads_field(
            callee.node, callee.attr, row_receivers, namespaces, row_collection_aliases, row_container_aliases
        )
    if isinstance(callee, Filter) and callee.name == "attr":
        name = _filter_positional_or_keyword_value(callee, 0, "name")
        if isinstance(name, Const) and isinstance(name.value, str):
            if name.value in _PIPELINE_ROW_API_NAMES or _is_blocked_row_attribute_name(name.value):
                # ``attr('get')`` / ``attr('to_dict')`` are reported as the uncalled method / the row API.
                return False
            literal_name: str | None = name.value
        else:
            literal_name = None
        # A filter's operand is None only inside a {% filter %} block, where no call can take it.
        return callee.node is not None and _receiver_reads_field(
            callee.node, literal_name, row_receivers, namespaces, row_collection_aliases, row_container_aliases
        )
    if isinstance(callee, Getitem):
        return _node_is_row_object_expression(callee.node, namespaces, row_collection_aliases, row_container_aliases) or _is_row_field_call(
            callee.node, namespaces, row_receivers, row_collection_aliases, row_container_aliases
        )
    if isinstance(callee, Filter) and callee.name in _ELEMENT_RETURNING_FILTERS:
        return callee.node is not None and (
            _node_is_row_object_expression(callee.node, namespaces, row_collection_aliases, row_container_aliases)
            or _is_row_field_call(callee.node, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
        )
    if isinstance(callee, Filter) and callee.name in _MAPPABLE_ROW_DATA_FILTERS | {"map"}:
        return _is_row_data_filter(callee, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
    if isinstance(callee, Filter) and callee.name in _OPERAND_RETURNING_FILTERS:
        if _has_unknown_star_values(callee.dyn_args) or _has_unknown_kwarg_values(callee.dyn_kwargs):
            return False
        fallback = _filter_positional_or_keyword_value(callee, 0, "default_value")
        return (
            callee.node is not None
            and _is_row_field_call(callee.node, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
            and (
                fallback is None
                or isinstance(fallback, _LITERAL_NODES)
                or _is_row_field_call(fallback, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
            )
        )
    if (
        isinstance(callee, Call)
        and isinstance(callee.node, Getattr)
        and callee.node.attr in TEMPLATE_ROW_METHODS
        and _node_is_row_object_expression(callee.node.node, namespaces, row_collection_aliases, row_container_aliases)
    ):
        # The row's own ``get``; a ``get`` on a field's value is a method on row data (below).
        if _has_unknown_star_values(callee.dyn_args) or _has_unknown_kwarg_values(callee.dyn_kwargs):
            return False
        default = _call_positional_or_keyword_value(callee, 1, "default")
        return (
            default is None
            or isinstance(default, _LITERAL_NODES)
            or _is_row_field_call(default, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
        )
    return _is_row_data_expression(callee, namespaces, row_receivers, row_collection_aliases, row_container_aliases)


def _is_row_data_filter(
    node: Filter,
    namespaces: frozenset[str],
    row_receivers: _RowReceiverNames,
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether a builtin filter's result is row data (``_is_row_field_call``): judged by its operand and arguments."""
    if node.node is None or not _arguments_are_row_data_or_literals(
        node, namespaces, row_receivers, row_collection_aliases, row_container_aliases
    ):
        # A filter's operand is None only inside a {% filter %} block, where no call can take it.
        return False
    name = node.name
    if name == "map":
        mapped = _filter_positional_or_keyword_value(node, 0, "name")
        if _filter_keyword_value(node, "attribute") is not None or not (
            isinstance(mapped, Const) and isinstance(mapped.value, str) and mapped.value in _MAPPABLE_ROW_DATA_FILTERS
        ):
            return False
        name = "list"
    if name in _VALUE_BUILDING_FILTERS:
        # A new string, number or markup: row data whenever the row went into it.
        return _node_is_row_object_expression(node.node, namespaces, row_collection_aliases, row_container_aliases) or _is_row_field_call(
            node.node, namespaces, row_receivers, row_collection_aliases, row_container_aliases
        )
    return (
        _is_row_field_call(node.node, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
        or _node_may_be_the_row(node.node, row_receivers.objects, row_collection_aliases, row_container_aliases)
        or _node_may_be_a_row_mapping(node.node, row_receivers.mappings, namespaces, row_collection_aliases, row_container_aliases)
    )


def _arguments_are_row_data_or_literals(
    node: Filter | Call,
    namespaces: frozenset[str],
    row_receivers: _RowReceiverNames,
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether every argument of a filter or call is a constant or row data, with no splat: none of them can be callable."""
    if node.dyn_args is not None or node.dyn_kwargs is not None:
        return False
    return all(
        isinstance(argument, Const)
        or _is_row_field_call(argument, namespaces, row_receivers, row_collection_aliases, row_container_aliases)
        for argument in (*node.args, *(keyword.value for keyword in node.kwargs))
    )


def _is_row_data_expression(
    node: Node,
    namespaces: frozenset[str],
    row_receivers: _RowReceiverNames,
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """The row-data arms of ``_is_row_field_call`` that are not lookups or filters: names, method results and operators."""

    def is_data(operand: Node) -> bool:
        return _is_row_field_call(operand, namespaces, row_receivers, row_collection_aliases, row_container_aliases)

    def is_data_or_literal(operand: Node | None) -> bool:
        return operand is None or isinstance(operand, Const) or is_data(operand)

    if isinstance(node, Name):
        return node.name in row_receivers.data
    if isinstance(node, Call) and isinstance(node.node, Getattr):
        # A method on row data returns plain data, unless an argument it may return is not.
        return is_data(node.node.node) and _arguments_are_row_data_or_literals(
            node, namespaces, row_receivers, row_collection_aliases, row_container_aliases
        )
    if isinstance(node, (List, Tuple)):
        # A list or tuple written only of row data and literals holds plain data.
        return any(is_data(item) for item in node.items) and all(is_data_or_literal(item) for item in node.items)
    if isinstance(node, Concat):
        # ``~`` always builds a string.
        return any(
            is_data(operand) or _node_is_row_object_expression(operand, namespaces, row_collection_aliases, row_container_aliases)
            for operand in node.nodes
        )
    if isinstance(node, Compare):
        # A comparison is always a boolean.
        return any(is_data(operand) for operand in (node.expr, *(operand.expr for operand in node.ops)))
    if isinstance(node, Not):
        return is_data(node.node)
    if isinstance(node, (Neg, Pos)):
        return is_data(node.node)
    if isinstance(node, (Add, Sub, Mul, Div, FloorDiv, Mod, Pow, And, Or)):
        return is_data_or_literal(node.left) and is_data_or_literal(node.right) and (is_data(node.left) or is_data(node.right))
    if isinstance(node, CondExpr):
        return (
            is_data_or_literal(node.expr1)
            and is_data_or_literal(node.expr2)
            and (is_data(node.expr1) or (node.expr2 is not None and is_data(node.expr2)))
        )
    return False


def _receiver_reads_field(
    receiver: Node,
    name: str | None,
    row_receivers: _RowReceiverNames,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether attribute ``name`` (``None``: computed) on ``receiver`` reads a row field rather than a method.

    On the row object every name but ``get`` reads a field; on a dict built
    from the row a literal name that is not a dict attribute does (a computed
    one may name a method).
    """
    if _node_may_be_the_row(receiver, row_receivers.objects, row_collection_aliases, row_container_aliases):
        return name not in TEMPLATE_ROW_METHODS
    return (
        name is not None
        and name not in _DICT_ATTRIBUTE_NAMES
        and _node_may_be_a_row_mapping(receiver, row_receivers.mappings, namespaces, row_collection_aliases, row_container_aliases)
    )


@trust_boundary(
    tier=3,
    source=(
        "one Filter node of a parsed developer-authored Jinja template — externally authored content "
        "whose argument expressions are arbitrary"
    ),
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "a literal string 'attr' argument is recorded as a field or blocked name; any non-literal or "
        "unknown-shape argument records ATTR_FILTER_DYNAMIC_ACCESS instead of being coerced or dropped; "
        "never raises on malformed input"
    ),
    non_raising=True,
)
def _record_dynamic_attribute_filter_access(
    node: Filter,
    namespaces: frozenset[str],
    row_value_aliases: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
    fields: set[str],
    dynamic_accesses: list[str],
) -> None:
    """Record attribute-resolving filters that can hide dynamic row-field reads."""
    if node.name == "attr":
        if not _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
            return
        attr_arg = _filter_positional_or_keyword_value(node, 0, "name")
        if attr_arg is not None and isinstance(attr_arg, Const) and isinstance(attr_arg.value, str):
            if attr_arg.value in TEMPLATE_ROW_METHODS:
                _append_dynamic_access(dynamic_accesses, UNCALLED_GET_ACCESS)
                return
            if _is_blocked_attr_filter_name(attr_arg.value):
                _append_dynamic_access(dynamic_accesses, ROW_API_DYNAMIC_ACCESS)
                return
            if _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
                fields.add(attr_arg.value)
            return
        if (
            attr_arg is not None
            or _has_unknown_star_values(node.dyn_args)
            or _has_unknown_kwarg_values(node.dyn_kwargs)
            or _node_references_tracked_row(node.dyn_args, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
            or _node_references_tracked_row(node.dyn_kwargs, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
        ):
            _append_dynamic_access(dynamic_accesses, ATTR_FILTER_DYNAMIC_ACCESS)
        return

    attribute_arg = _attribute_resolving_filter_argument(node)
    dynamic_splat = (
        _has_unknown_star_values(node.dyn_args)
        or _has_unknown_kwarg_values(node.dyn_kwargs)
        or _node_references_tracked_row(node.dyn_args, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
        or _node_references_tracked_row(node.dyn_kwargs, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
    )
    maps_row_objects = _iter_may_yield_row_object(node.node, namespaces, row_collection_aliases, row_container_aliases)
    if attribute_arg is None:
        if dynamic_splat and (
            maps_row_objects or _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
        ):
            _append_dynamic_access(dynamic_accesses, MAP_ATTRIBUTE_FILTER_DYNAMIC_ACCESS)
        return

    if maps_row_objects and isinstance(attribute_arg, Const) and isinstance(attribute_arg.value, str):
        if _is_blocked_attr_filter_name(attribute_arg.value):
            _append_dynamic_access(dynamic_accesses, ROW_API_DYNAMIC_ACCESS)
        else:
            fields.add(attribute_arg.value)
        return
    if dynamic_splat or (
        attribute_arg is not None
        and not (isinstance(attribute_arg, Const) and isinstance(attribute_arg.value, str))
        and (
            maps_row_objects
            or _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
            or _node_references_namespace(attribute_arg, namespaces)
            or _node_references_row_value_alias(attribute_arg, row_value_aliases)
        )
    ):
        _append_dynamic_access(dynamic_accesses, MAP_ATTRIBUTE_FILTER_DYNAMIC_ACCESS)


@trust_boundary(
    tier=3,
    source="filter argument expressions in a parsed user-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "returns the requested explicit keyword or literal mapping value; absent or opaque splats "
        "return None without fabricating a value; callers classify opaque splats with _has_unknown_kwarg_values"
    ),
    non_raising=True,
)
def _filter_keyword_value(node: Filter, key: str) -> Node | None:
    for keyword in node.kwargs:
        if keyword.key == key:
            return keyword.value
    if isinstance(node.dyn_kwargs, DictNode):
        return _literal_kwarg_values(node.dyn_kwargs).get(key)
    return None


def _filter_positional_or_keyword_value(node: Filter, position: int, key: str) -> Node | None:
    if len(node.args) > position:
        return node.args[position]
    star_values = _literal_star_values(node.dyn_args)
    if len(star_values) > position:
        return star_values[position]
    return _filter_keyword_value(node, key)


def _call_keyword_value(node: Call, key: str) -> Node | None:
    for keyword in node.kwargs:
        if keyword.key == key:
            return keyword.value
    if isinstance(node.dyn_kwargs, DictNode):
        return _literal_kwarg_values(node.dyn_kwargs).get(key)
    return None


def _call_positional_or_keyword_value(node: Call, position: int, key: str) -> Node | None:
    if len(node.args) > position:
        return node.args[position]
    star_values = _literal_star_values(node.dyn_args)
    if len(star_values) > position:
        return star_values[position]
    return _call_keyword_value(node, key)


def _attribute_resolving_filter_argument(node: Filter) -> Node | None:
    if node.name == "map":
        if len(node.args) > 1 and isinstance(node.args[0], Const) and node.args[0].value == "attr":
            return node.args[1]
        return _filter_keyword_value(node, "attribute")
    if node.name == "join":
        return _filter_positional_or_keyword_value(node, 1, "attribute")
    if node.name in _ATTRIBUTE_KEYWORD_FILTERS:
        return _filter_keyword_value(node, "attribute")
    if node.name in _ATTRIBUTE_POSITIONAL_FILTERS:
        return _filter_positional_or_keyword_value(node, 0, "attribute")
    return None


def _append_dynamic_access(dynamic_accesses: list[str], kind: str) -> None:
    if kind not in dynamic_accesses:
        dynamic_accesses.append(kind)


def _join_api_kind(recorded: str | None, kind: str) -> str:
    """The API alias kind a name holds once it is also bound to ``kind``."""
    return kind if recorded is None or recorded == kind else ROW_API_DYNAMIC_ACCESS


def _join_api_alias(api_aliases: dict[str, str], name: str, kind: str) -> bool:
    """Join ``kind`` into what ``name`` may be; report whether that widened it."""
    recorded = api_aliases[name] if name in api_aliases else None
    joined = _join_api_kind(recorded, kind)
    if joined == recorded:
        return False
    api_aliases[name] = joined
    return True


def _join_api_entries(recorded: dict[_CarrierPath, str], entries: dict[_CarrierPath, str]) -> bool:
    """Join carrier-path API kinds into ``recorded``; report whether that widened it."""
    widened = False
    for path, kind in entries.items():
        if path not in recorded and len(recorded) >= _MAX_CARRIER_PATHS_PER_ALIAS:
            continue
        joined = _join_api_kind(recorded[path] if path in recorded else None, kind)
        if path not in recorded or recorded[path] != joined:
            recorded[path] = joined
            widened = True
    return widened


def _join_carrier_paths(recorded: set[_CarrierPath], paths: Iterable[_CarrierPath]) -> bool:
    """Add row carrier paths to ``recorded`` up to the cap; report whether any was added."""
    widened = False
    for path in paths:
        if path in recorded or len(recorded) >= _MAX_CARRIER_PATHS_PER_ALIAS:
            continue
        recorded.add(path)
        widened = True
    return widened


def _join_macro_entries(recorded: dict[_CarrierPath, frozenset[str]], entries: dict[_CarrierPath, frozenset[str]]) -> bool:
    """Join carrier-path macro names into ``recorded``; report whether that widened it."""
    widened = False
    for path, names in entries.items():
        if path in recorded:
            if names <= recorded[path]:
                continue
            recorded[path] = recorded[path] | names
        elif len(recorded) >= _MAX_CARRIER_PATHS_PER_ALIAS:
            continue
        else:
            recorded[path] = names
        widened = True
    return widened


def _shifted_varargs_splat_kinds(
    ast: Node,
    namespaces: frozenset[str],
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> list[str]:
    """Dynamic-access kinds for row API handed to ``varargs`` at an offset the analysis cannot place.

    A splat that carries the row's API reports that API's kind. A row carried
    there is not reported: its field reads are not named, and at render the
    row holds only the declared fields (ADR-051).
    """
    macros = {macro.name: macro for macro in ast.find_all(Macro)}
    macro_aliases, macro_container_aliases = _macro_alias_context(ast, macros)
    kinds: list[str] = []
    for splat in _shifted_varargs_splats(ast, macros, macro_aliases, macro_container_aliases):
        api_entries = _row_api_container_entries(
            splat, api_aliases, row_api_container_aliases, namespaces, row_collection_aliases, row_container_aliases
        )
        api_kind = _merge_row_api_kinds(api_entries.values())
        if api_kind is not None:
            kinds.append(api_kind)
    return kinds


def _field_extraction_context(
    ast: Template,
    namespace: str,
) -> tuple[
    frozenset[str],
    dict[str, str],
    dict[str, dict[_CarrierPath, str]],
    frozenset[str],
    frozenset[str],
    dict[str, frozenset[_CarrierPath]],
    bool,
    _RowReceiverNames,
]:
    """What every name may hold, to a fixpoint.

    The seventh element is whether any alias reached the path cap; the last
    is the names that may hold the row object itself or a dict built from it
    (``_RowReceiverNames``), each a subset of the first, the names that may
    carry the row's fields.
    """
    namespaces = {namespace}
    api_aliases: dict[str, str] = {}
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]] = {}
    row_value_aliases: set[str] = set()
    row_collection_aliases: set[str] = set()
    row_container_aliases: dict[str, set[_CarrierPath]] = {}
    macros = {node.name: node for node in ast.find_all(Macro)}
    macro_aliases, macro_container_aliases = _macro_alias_context(ast, macros)
    changed = True
    while changed:
        changed = False
        current_api_aliases = dict(api_aliases)
        current_row_api_container_aliases = {name: dict(entries) for name, entries in row_api_container_aliases.items()}
        current_namespaces = frozenset(namespaces)
        current_row_value_aliases = frozenset(row_value_aliases)
        current_row_collection_aliases = frozenset(row_collection_aliases)
        current_row_container_aliases = {name: frozenset(paths) for name, paths in row_container_aliases.items()}
        for target, value in _assignment_pairs(ast):
            if _record_context_binding(
                target,
                value,
                namespaces,
                api_aliases,
                row_api_container_aliases,
                row_value_aliases,
                row_collection_aliases,
                row_container_aliases,
                current_api_aliases,
                current_row_api_container_aliases,
                current_namespaces,
                current_row_value_aliases,
                current_row_collection_aliases,
                current_row_container_aliases,
            ):
                changed = True
        for target_name in _for_row_alias_targets(ast, current_namespaces, current_row_collection_aliases, current_row_container_aliases):
            if target_name not in namespaces:
                namespaces.add(target_name)
                changed = True
        for target_name, alias_kind in _for_api_alias_targets(ast, current_api_aliases, current_row_api_container_aliases):
            if _join_api_alias(api_aliases, target_name, alias_kind):
                changed = True
        for target, value in _macro_argument_bindings(ast, macros, macro_aliases, macro_container_aliases):
            if _record_context_binding(
                target,
                value,
                namespaces,
                api_aliases,
                row_api_container_aliases,
                row_value_aliases,
                row_collection_aliases,
                row_container_aliases,
                current_api_aliases,
                current_row_api_container_aliases,
                current_namespaces,
                current_row_value_aliases,
                current_row_collection_aliases,
                current_row_container_aliases,
            ):
                changed = True
        for target_name in _macro_row_splat_targets(
            ast, macros, macro_aliases, macro_container_aliases, current_row_collection_aliases, current_row_container_aliases
        ):
            if target_name not in namespaces:
                namespaces.add(target_name)
                changed = True
        for target_name, alias_kind in _macro_api_splat_targets(
            ast,
            macros,
            macro_aliases,
            macro_container_aliases,
            current_api_aliases,
            current_row_api_container_aliases,
            current_namespaces,
            current_row_collection_aliases,
            current_row_container_aliases,
        ):
            if _join_api_alias(api_aliases, target_name, alias_kind):
                changed = True
        for target, value in _callblock_argument_bindings(ast, macros, macro_aliases, macro_container_aliases):
            if _record_context_binding(
                target,
                value,
                namespaces,
                api_aliases,
                row_api_container_aliases,
                row_value_aliases,
                row_collection_aliases,
                row_container_aliases,
                current_api_aliases,
                current_row_api_container_aliases,
                current_namespaces,
                current_row_value_aliases,
                current_row_collection_aliases,
                current_row_container_aliases,
            ):
                changed = True
        for target_name in _callblock_row_splat_targets(
            ast, macros, macro_aliases, macro_container_aliases, current_row_collection_aliases, current_row_container_aliases
        ):
            if target_name not in namespaces:
                namespaces.add(target_name)
                changed = True
        for target_name, alias_kind in _callblock_api_splat_targets(
            ast,
            macros,
            macro_aliases,
            macro_container_aliases,
            current_api_aliases,
            current_row_api_container_aliases,
            current_namespaces,
            current_row_collection_aliases,
            current_row_container_aliases,
        ):
            if _join_api_alias(api_aliases, target_name, alias_kind):
                changed = True
    carrier_limit_reached = any(
        len(recorded) >= _MAX_CARRIER_PATHS_PER_ALIAS
        for recorded in (*row_container_aliases.values(), *row_api_container_aliases.values(), *macro_container_aliases.values())
    )
    final_row_collection_aliases = frozenset(row_collection_aliases)
    final_row_container_aliases = {name: frozenset(paths) for name, paths in row_container_aliases.items()}
    bindings: list[tuple[Node, Node]] = [
        *_assignment_pairs(ast),
        *_macro_argument_bindings(ast, macros, macro_aliases, macro_container_aliases),
        *_callblock_argument_bindings(ast, macros, macro_aliases, macro_container_aliases),
    ]
    loops = list(ast.find_all(For))
    frozen_namespaces = frozenset(namespaces)
    row_object_names = _bound_names(
        (
            namespace,
            *_macro_row_splat_targets(
                ast, macros, macro_aliases, macro_container_aliases, final_row_collection_aliases, final_row_container_aliases
            ),
            *_callblock_row_splat_targets(
                ast, macros, macro_aliases, macro_container_aliases, final_row_collection_aliases, final_row_container_aliases
            ),
        ),
        bindings,
        loops,
        lambda value, names: _node_may_be_the_row(value, names, final_row_collection_aliases, final_row_container_aliases),
        lambda iterable, names: _iter_may_yield_the_row(iterable, names, final_row_collection_aliases, final_row_container_aliases),
    )
    row_mapping_names = _bound_names(
        (),
        bindings,
        loops,
        lambda value, names: _node_may_be_a_row_mapping(
            value, names, frozen_namespaces, final_row_collection_aliases, final_row_container_aliases
        ),
        lambda iterable, names: _iter_may_yield_a_row_mapping(
            iterable, names, frozen_namespaces, final_row_collection_aliases, final_row_container_aliases
        ),
    )
    row_data_names = _row_data_names(
        ast,
        frozen_namespaces | row_object_names | row_mapping_names | final_row_collection_aliases | frozenset(final_row_container_aliases),
        _RowReceiverNames(objects=row_object_names, mappings=row_mapping_names, data=frozenset()),
        frozen_namespaces,
        final_row_collection_aliases,
        final_row_container_aliases,
    )
    return (
        frozenset(namespaces),
        api_aliases,
        row_api_container_aliases,
        frozenset(row_value_aliases),
        final_row_collection_aliases,
        final_row_container_aliases,
        carrier_limit_reached,
        _RowReceiverNames(objects=row_object_names, mappings=row_mapping_names, data=row_data_names),
    )


def _row_data_names(
    ast: Template,
    carriers: frozenset[str],
    row_receivers: _RowReceiverNames,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> frozenset[str]:
    """The names that hold row data at EVERY binding (``_RowReceiverNames.data``), to a greatest fixpoint.

    A name counts only when each ``set``/``with`` binding of it is row data by
    ``_is_row_field_call`` and each loop that binds it iterates row data, the
    row object or a dict built from it (its elements are row data, field
    names or name and value pairs). A name bound any other way (a macro or
    call-block parameter, a ``{% set %}`` block, an import) or one that may
    carry the row itself (``carriers``) never counts, so a name that holds a
    callable on any path is never taken for data: the analysis is
    flow-insensitive, and refusing a call on it must never refuse a template
    that works. For the same reason a name some read may resolve before (or
    without) any binding never counts: a context read
    (``meta.find_undeclared_variables``: ``{{ f(1) }}{% set f = row.x %}``)
    or a Jinja global (``range``, ``dict``, ``cycler`` ...: a ``set`` in a
    branch not taken leaves the global in place). Jinja answers the first
    question by compiling, which folds constants into the tree it is given,
    so it compiles a copy: every later check reads the tree as parsed.
    """
    bindings = _assignment_pairs(ast)
    loops = list(ast.find_all(For))
    excluded = set(carriers) | meta.find_undeclared_variables(copy.deepcopy(ast)) | set(DEFAULT_NAMESPACE)
    for macro in ast.find_all(Macro):
        excluded.update(argument.name for argument in macro.args)
    for call_block in ast.find_all(CallBlock):
        excluded.update(argument.name for argument in call_block.args)
    excluded.update(name for block in ast.find_all(AssignBlock) for name in _target_names(block.target))
    excluded.update(node.target for node in ast.find_all(Import))
    for node in ast.find_all(FromImport):
        excluded.update(name if isinstance(name, str) else name[1] for name in node.names)
    names = {name for target, _ in bindings for name in _target_names(target)}
    names.update(name for loop in loops for name in _target_names(loop.target))
    names -= excluded
    while True:
        receivers = _RowReceiverNames(objects=row_receivers.objects, mappings=row_receivers.mappings, data=frozenset(names))
        current = frozenset(names)
        for target, value in bindings:
            if not _is_row_field_call(value, namespaces, receivers, row_collection_aliases, row_container_aliases):
                names.difference_update(_target_names(target))
        for loop in loops:
            if not (
                _is_row_field_call(loop.iter, namespaces, receivers, row_collection_aliases, row_container_aliases)
                or _node_may_be_the_row(loop.iter, row_receivers.objects, row_collection_aliases, row_container_aliases)
                or _node_may_be_a_row_mapping(loop.iter, row_receivers.mappings, namespaces, row_collection_aliases, row_container_aliases)
            ):
                names.difference_update(_target_names(loop.target))
        if names == current:
            return current


def _record_context_binding(
    target: Node,
    value: Node,
    namespaces: set[str],
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    row_value_aliases: set[str],
    row_collection_aliases: set[str],
    row_container_aliases: dict[str, set[_CarrierPath]],
    current_api_aliases: dict[str, str],
    current_row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    current_namespaces: frozenset[str],
    current_row_value_aliases: frozenset[str],
    current_row_collection_aliases: frozenset[str],
    current_row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if isinstance(target, NSRef):
        return _record_namespace_ref_context_binding(
            target,
            value,
            namespaces,
            api_aliases,
            row_api_container_aliases,
            row_value_aliases,
            row_collection_aliases,
            row_container_aliases,
            current_api_aliases,
            current_row_api_container_aliases,
            current_namespaces,
            current_row_value_aliases,
            current_row_collection_aliases,
            current_row_container_aliases,
        )
    if not isinstance(target, Name):
        return False
    api_container_entries = _row_api_container_entries(
        value,
        current_api_aliases,
        current_row_api_container_aliases,
        current_namespaces,
        current_row_collection_aliases,
        current_row_container_aliases,
    )
    if api_container_entries and _join_api_entries(row_api_container_aliases.setdefault(target.name, {}), api_container_entries):
        return True
    if _node_is_row_collection_expression(value, current_namespaces, current_row_collection_aliases, current_row_container_aliases):
        if target.name not in row_collection_aliases:
            row_collection_aliases.add(target.name)
            return True
        return False
    row_container_entries = _row_object_container_paths(
        value, current_namespaces, current_row_collection_aliases, current_row_container_aliases
    )
    if row_container_entries:
        return _join_carrier_paths(row_container_aliases.setdefault(target.name, set()), row_container_entries)
    if _node_is_row_object_expression(value, current_namespaces, current_row_collection_aliases, current_row_container_aliases):
        if target.name not in namespaces:
            namespaces.add(target.name)
            return True
        return False
    alias_kind: str | None = None
    if isinstance(value, Name):
        alias_kind = current_api_aliases.get(value.name)
    if alias_kind is None:
        alias_kind = _row_api_alias_expression_kind(value, current_api_aliases, current_row_api_container_aliases)
    if alias_kind is None:
        alias_kind = _row_api_dynamic_access_kind(value, current_namespaces, current_row_collection_aliases, current_row_container_aliases)
    if alias_kind is not None and _join_api_alias(api_aliases, target.name, alias_kind):
        return True
    if (
        target.name not in namespaces
        and target.name not in api_aliases
        and target.name not in row_value_aliases
        and (
            (isinstance(value, Name) and value.name in current_row_value_aliases)
            or _node_references_namespace(value, current_namespaces)
            or _node_references_row_value_alias(value, current_row_value_aliases)
        )
    ):
        row_value_aliases.add(target.name)
        return True
    return False


def _record_namespace_ref_context_binding(
    target: NSRef,
    value: Node,
    namespaces: set[str],
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    row_value_aliases: set[str],
    row_collection_aliases: set[str],
    row_container_aliases: dict[str, set[_CarrierPath]],
    current_api_aliases: dict[str, str],
    current_row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    current_namespaces: frozenset[str],
    current_row_value_aliases: frozenset[str],
    current_row_collection_aliases: frozenset[str],
    current_row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    changed = False
    container_entries = _row_api_container_entries(
        value,
        current_api_aliases,
        current_row_api_container_aliases,
        current_namespaces,
        current_row_collection_aliases,
        current_row_container_aliases,
    )
    alias_kind = _row_api_alias_expression_kind(value, current_api_aliases, current_row_api_container_aliases)
    if alias_kind is None:
        alias_kind = _row_api_dynamic_access_kind(value, current_namespaces, current_row_collection_aliases, current_row_container_aliases)
    if alias_kind is not None:
        container_entries[()] = alias_kind
    prefixed_entries = {((target.attr, *path) if path else (target.attr,)): kind for path, kind in container_entries.items()}
    if prefixed_entries and _join_api_entries(row_api_container_aliases.setdefault(target.name, {}), prefixed_entries):
        changed = True
    row_container_entries = _row_object_container_paths(
        value, current_namespaces, current_row_collection_aliases, current_row_container_aliases
    )
    if _node_is_row_object_expression(value, current_namespaces, current_row_collection_aliases, current_row_container_aliases):
        row_container_entries.add(())
    if row_container_entries:
        prefixed_paths = {((target.attr, *path) if path else (target.attr,)) for path in row_container_entries}
        if _join_carrier_paths(row_container_aliases.setdefault(target.name, set()), prefixed_paths):
            changed = True
    return changed


def _assignment_pairs(ast: Node) -> list[tuple[Node, Node]]:
    pairs: list[tuple[Node, Node]] = []
    for assign_node in ast.find_all(Assign):
        pairs.extend(_binding_pairs(assign_node.target, assign_node.node))
    for with_node in ast.find_all(With):
        for target, value in zip(with_node.targets, with_node.values, strict=False):
            pairs.extend(_binding_pairs(target, value))
    return pairs


def _binding_pairs(target: Node, value: Node) -> list[tuple[Node, Node]]:
    if isinstance(target, Tuple) and isinstance(value, (Tuple, List)):
        pairs: list[tuple[Node, Node]] = []
        for target_item, value_item in zip(target.items, value.items, strict=False):
            pairs.extend(_binding_pairs(target_item, value_item))
        return pairs
    return [(target, value)]


def _for_row_alias_targets(
    ast: Node,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> list[str]:
    targets: list[str] = []
    for node in ast.find_all(For):
        if _iter_may_yield_row_object(node.iter, namespaces, row_collection_aliases, row_container_aliases):
            targets.extend(_target_names(node.target))
    return targets


def _for_api_alias_targets(
    ast: Node,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for node in ast.find_all(For):
        alias_kind = _iter_may_yield_row_api_kind(node.iter, api_aliases, row_api_container_aliases)
        if alias_kind is not None:
            targets.extend((target_name, alias_kind) for target_name in _target_names(node.target))
    return targets


def _iter_may_yield_row_api_kind(
    node: Node | None,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
) -> str | None:
    if node is None:
        return None
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        entries = row_api_container_aliases.get(base_name)
        if entries:
            return _merge_row_api_kinds(_carrier_child_kinds(entries, path))
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        entries = row_api_container_aliases.get(base_name)
        if entries:
            return _merge_row_api_kinds(_carrier_pattern_child_kinds(entries, path_pattern))
    if isinstance(node, (List, Tuple)):
        kinds: list[str] = []
        for item in node.items:
            kind = _row_api_alias_expression_kind(item, api_aliases, row_api_container_aliases)
            if kind is not None:
                kinds.append(kind)
        return _merge_row_api_kinds(kinds)
    if isinstance(node, Filter) and node.name not in {"map", "first", "last", "random"}:
        return _iter_may_yield_row_api_kind(node.node, api_aliases, row_api_container_aliases)
    return None


def _iter_may_yield_row_object(
    node: Node | None,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if node is None:
        return False
    if isinstance(node, Name):
        if node.name in row_collection_aliases:
            return True
        paths = row_container_aliases.get(node.name)
        return bool(paths and _carrier_has_child_path(paths, ()))
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        paths = row_container_aliases.get(base_name)
        if paths and _carrier_has_child_path(paths, path):
            return True
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        paths = row_container_aliases.get(base_name)
        if paths and _carrier_pattern_has_child_path(paths, path_pattern):
            return True
    if isinstance(node, (List, Tuple)):
        return any(_node_is_row_object_expression(item, namespaces, row_collection_aliases, row_container_aliases) for item in node.items)
    if isinstance(node, Filter) and node.name not in {"map", "first", "last", "random"}:
        return _iter_may_yield_row_object(node.node, namespaces, row_collection_aliases, row_container_aliases)
    return False


def _target_names(node: Node) -> list[str]:
    if isinstance(node, Name):
        return [node.name]
    return [child.name for child in node.find_all(Name)]


def _macro_alias_context(ast: Node, macros: dict[str, Macro]) -> tuple[_MacroAliases, _MacroContainerAliases]:
    aliases: dict[str, set[str]] = {}
    containers: dict[str, dict[_CarrierPath, frozenset[str]]] = {}
    changed = True
    while changed:
        changed = False
        current_aliases = {name: frozenset(macro_names) for name, macro_names in aliases.items()}
        current_containers = {name: dict(entries) for name, entries in containers.items()}
        for target, value in _assignment_pairs(ast):
            if _record_macro_binding(target, value, aliases, containers, macros, current_aliases, current_containers):
                changed = True
        for target, value in _macro_argument_bindings(ast, macros, current_aliases, current_containers):
            if _record_macro_binding(target, value, aliases, containers, macros, current_aliases, current_containers):
                changed = True
        for target, value in _callblock_argument_bindings(ast, macros, current_aliases, current_containers):
            if _record_macro_binding(target, value, aliases, containers, macros, current_aliases, current_containers):
                changed = True
    return {name: frozenset(macro_names) for name, macro_names in aliases.items()}, containers


def _record_macro_binding(
    target: Node,
    value: Node,
    aliases: dict[str, set[str]],
    containers: _MacroContainerAliases,
    macros: dict[str, Macro],
    current_aliases: _MacroAliases,
    current_containers: _MacroContainerAliases,
) -> bool:
    changed = False
    value_names = _macro_expression_names(value, macros, current_aliases, current_containers)
    container_entries = _macro_container_entries(value, macros, current_aliases, current_containers)
    if isinstance(target, Name):
        if value_names:
            existing = aliases.setdefault(target.name, set())
            if not value_names <= existing:
                existing.update(value_names)
                changed = True
        if container_entries and _join_macro_entries(containers.setdefault(target.name, {}), container_entries):
            changed = True
        return changed
    if isinstance(target, NSRef):
        if value_names:
            container_entries = dict(container_entries)
            container_entries[()] = value_names
        prefixed_entries = {((target.attr, *path) if path else (target.attr,)): names for path, names in container_entries.items()}
        if prefixed_entries and _join_macro_entries(containers.setdefault(target.name, {}), prefixed_entries):
            changed = True
    return changed


def _macro_expression_names(
    node: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> frozenset[str]:
    if isinstance(node, Name):
        if node.name in macros:
            return frozenset({node.name})
        return macro_aliases.get(node.name, frozenset())
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        entries = macro_container_aliases.get(base_name)
        if not entries:
            return frozenset()
        if path:
            return entries.get(path, frozenset())
        return _merge_macro_names(entries.values())
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        entries = macro_container_aliases.get(base_name)
        if entries:
            return _merge_macro_names(_carrier_pattern_value_macro_names(entries, path_pattern))
    return frozenset()


def _macro_container_entries(
    node: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> dict[_CarrierPath, frozenset[str]]:
    if isinstance(node, Name):
        return dict(macro_container_aliases.get(node.name, {}))
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        base_entries = macro_container_aliases.get(base_name)
        if base_entries:
            return _carrier_relative_macro_entries(base_entries, path)
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        base_entries = macro_container_aliases.get(base_name)
        if base_entries:
            return _carrier_pattern_relative_macro_entries(base_entries, path_pattern)
    if isinstance(node, DictNode):
        entries: dict[_CarrierPath, frozenset[str]] = {}
        for pair in node.items:
            if not (isinstance(pair.key, Const) and isinstance(pair.key.value, str)):
                continue
            dict_key_path: _CarrierPath = (pair.key.value,)
            for child_path, child_names in _macro_container_entries(pair.value, macros, macro_aliases, macro_container_aliases).items():
                entries[dict_key_path + child_path] = child_names
            names = _macro_expression_names(pair.value, macros, macro_aliases, macro_container_aliases)
            if names:
                entries[dict_key_path] = names
        return entries
    if isinstance(node, (List, Tuple)):
        entries = {}
        for index, item in enumerate(node.items):
            list_key_path: _CarrierPath = (index,)
            for child_path, child_names in _macro_container_entries(item, macros, macro_aliases, macro_container_aliases).items():
                entries[list_key_path + child_path] = child_names
            names = _macro_expression_names(item, macros, macro_aliases, macro_container_aliases)
            if names:
                entries[list_key_path] = names
        return entries
    if isinstance(node, Call) and isinstance(node.node, Name) and node.node.name == "namespace":
        entries = {}
        for keyword in node.kwargs:
            namespace_key_path: _CarrierPath = (keyword.key,)
            for child_path, child_names in _macro_container_entries(keyword.value, macros, macro_aliases, macro_container_aliases).items():
                entries[namespace_key_path + child_path] = child_names
            names = _macro_expression_names(keyword.value, macros, macro_aliases, macro_container_aliases)
            if names:
                entries[namespace_key_path] = names
        return entries
    return {}


def _macro_names_for_callee(
    node: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> frozenset[str]:
    return _macro_expression_names(node, macros, macro_aliases, macro_container_aliases)


def _macro_argument_bindings(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> list[tuple[Name, Node]]:
    bindings: list[tuple[Name, Node]] = []
    for macro, call in _macro_calls(ast, macros, macro_aliases, macro_container_aliases):
        bindings.extend(_call_argument_bindings(macro, call))
    return bindings


def _macro_calls(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> list[tuple[Macro, Call]]:
    """Every call of a macro the callee may name, with the macro it binds."""
    return [
        (macros[macro_name], node)
        for node in ast.find_all(Call)
        for macro_name in _macro_names_for_callee(node.node, macros, macro_aliases, macro_container_aliases)
    ]


def _caller_calls(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> list[tuple[CallBlock, Call]]:
    """Every ``caller(...)`` in a macro a ``{% call %}`` block invokes, with that block."""
    return [
        (node, caller_call)
        for node in ast.find_all(CallBlock)
        for macro_name in _macro_names_for_callee(node.call.node, macros, macro_aliases, macro_container_aliases)
        for caller_call in macros[macro_name].find_all(Call)
        if isinstance(caller_call.node, Name) and caller_call.node.name == "caller"
    ]


def _call_argument_bindings(scope: Macro | CallBlock, call: Call) -> list[tuple[Name, Node]]:
    """What each parameter of a macro or call block may hold after ``call``, as Jinja binds it.

    Positional arguments (explicit, then a literal ``*`` list) fill the declared
    parameters in order, keywords (explicit, then a literal ``**`` dict) fill
    them by name, and defaults fill the rest. A body that names ``varargs`` or
    ``kwargs`` (``find_undeclared``, the rule Jinja compiles the body by) also
    receives what is left over: the extra positionals as the tuple ``varargs``,
    the unmatched keywords as the dict ``kwargs``. An opaque ``**`` splat may
    supply any keyword, so ``kwargs`` is bound to it whole. An opaque ``*``
    splat is bound to ``varargs`` whole, which places its items exactly only
    when it starts at ``varargs[0]``; ``_shifted_varargs_splat_kinds`` fails
    closed on row API carried by the others.

    The analysis keys aliases by name, not scope, so every macro's ``varargs``
    is one name: a row that reaches one macro's ``varargs`` is assumed to reach
    them all, which can only over-report.
    """
    bindings: list[tuple[Name, Node]] = []
    keywords: dict[str, Node] = {keyword.key: keyword.value for keyword in call.kwargs}
    if isinstance(call.dyn_kwargs, DictNode):
        keywords.update(_literal_kwarg_values(call.dyn_kwargs))
    positionals = [*call.args, *_literal_star_values(call.dyn_args)]
    default_offset = len(scope.args) - len(scope.defaults)
    for index, target in enumerate(scope.args):
        if index < len(positionals):
            bindings.append((target, positionals[index]))
        elif target.name in keywords:
            bindings.append((target, keywords[target.name]))
        elif index >= default_offset:
            bindings.append((target, scope.defaults[index - default_offset]))
    implicit = find_undeclared(scope.body, ("varargs", "kwargs"))
    if "varargs" in implicit:
        varargs = Name("varargs", "param")
        extra_positionals = positionals[len(scope.args) :]
        if extra_positionals:
            bindings.append((varargs, Tuple(extra_positionals, "load")))
        if call.dyn_args is not None and _has_unknown_star_values(call.dyn_args):
            bindings.append((varargs, call.dyn_args))
    if "kwargs" in implicit:
        kwargs = Name("kwargs", "param")
        declared = {target.name for target in scope.args}
        unmatched = [Pair(Const(key), value) for key, value in keywords.items() if key not in declared]
        if unmatched:
            bindings.append((kwargs, DictNode(unmatched)))
        if call.dyn_kwargs is not None and _has_unknown_kwarg_values(call.dyn_kwargs):
            bindings.append((kwargs, call.dyn_kwargs))
    return bindings


def _shifted_varargs_splats(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> list[Node]:
    """Opaque ``*`` splats whose items land in ``varargs`` at an offset the analysis cannot place.

    ``m(1, *c)`` into ``m()`` puts ``c[0]`` at ``varargs[1]``; ``m(*c)`` into
    ``m(a)`` puts it in ``a`` and ``c[1]`` at ``varargs[0]``. The whole-splat
    binding in ``_call_argument_bindings`` records ``c``'s items at their own
    indexes, so a read of ``varargs[i]`` may miss them.
    """
    scoped_calls: list[tuple[Macro | CallBlock, Call]] = [
        *_macro_calls(ast, macros, macro_aliases, macro_container_aliases),
        *_caller_calls(ast, macros, macro_aliases, macro_container_aliases),
    ]
    return [
        call.dyn_args
        for scope, call in scoped_calls
        if call.dyn_args is not None
        and _has_unknown_star_values(call.dyn_args)
        and len(call.args) != len(scope.args)
        and "varargs" in find_undeclared(scope.body, ("varargs",))
    ]


def _macro_row_splat_targets(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> list[str]:
    targets: list[str] = []
    for node in ast.find_all(Call):
        for macro_name in _macro_names_for_callee(node.node, macros, macro_aliases, macro_container_aliases):
            macro = macros[macro_name]
            # Macro.args is jinja2's declared List[Name] (parser grammar): no
            # isinstance filter — a non-Name element is parse-tree corruption
            # and must crash via .name, never be silently dropped (dropping
            # loses exactly the dynamic-access report this scan exists for).
            if _iter_may_yield_row_object(node.dyn_args, frozenset(), row_collection_aliases, row_container_aliases):
                targets.extend(target.name for target in macro.args[len(node.args) :])
            if _node_references_name(node.dyn_kwargs, frozenset(row_container_aliases)):
                targets.extend(target.name for target in macro.args)
    return targets


def _macro_api_splat_targets(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for node in ast.find_all(Call):
        for macro_name in _macro_names_for_callee(node.node, macros, macro_aliases, macro_container_aliases):
            macro = macros[macro_name]
            star_kind = _iter_may_yield_row_api_kind(node.dyn_args, api_aliases, row_api_container_aliases)
            if star_kind is not None:
                # Macro.args is jinja2's declared List[Name]: no isinstance
                # filter — corruption crashes via .name rather than silently
                # losing a row-API splat report.
                targets.extend((target.name, star_kind) for target in macro.args[len(node.args) :])
            for target in macro.args:
                keyword_kind = _row_api_mapping_key_kind(
                    node.dyn_kwargs,
                    target.name,
                    api_aliases,
                    row_api_container_aliases,
                    namespaces,
                    row_collection_aliases,
                    row_container_aliases,
                )
                if keyword_kind is not None:
                    targets.append((target.name, keyword_kind))
    return targets


def _callblock_argument_bindings(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
) -> list[tuple[Name, Node]]:
    # CallBlock.args is jinja2's declared List[Name] (parser grammar): a
    # non-Name element is parse-tree corruption that must crash via .name,
    # never be silently unbound (an unbound target loses the security binding
    # this analysis exists to trace).
    bindings: list[tuple[Name, Node]] = []
    for call_block, caller_call in _caller_calls(ast, macros, macro_aliases, macro_container_aliases):
        bindings.extend(_call_argument_bindings(call_block, caller_call))
    return bindings


def _row_api_mapping_key_kind(
    node: Node | None,
    key: str,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> str | None:
    if node is None:
        return None
    if isinstance(node, DictNode):
        value = _literal_kwarg_values(node).get(key)
        if value is not None:
            kind = _row_api_alias_expression_kind(value, api_aliases, row_api_container_aliases)
            if kind is None:
                kind = _row_api_dynamic_access_kind(value, namespaces, row_collection_aliases, row_container_aliases)
            return kind
        dynamic_key_kinds: list[str] = []
        for pair in node.items:
            if isinstance(pair.key, Const) and isinstance(pair.key.value, str):
                continue
            kind = _row_api_alias_expression_kind(pair.value, api_aliases, row_api_container_aliases)
            if kind is None:
                kind = _row_api_dynamic_access_kind(pair.value, namespaces, row_collection_aliases, row_container_aliases)
            if kind is not None:
                dynamic_key_kinds.append(kind)
        return _merge_row_api_kinds(dynamic_key_kinds)
    access_path = _row_api_container_access_path(node)
    if access_path is None:
        dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
        if dynamic_access_pattern is None:
            return None
        base_name, path_pattern = dynamic_access_pattern
        entries = row_api_container_aliases.get(base_name)
        if not entries:
            return None
        return _merge_row_api_kinds(_carrier_pattern_value_kinds(entries, (*path_pattern, key)))
    base_name, path = access_path
    entries = row_api_container_aliases.get(base_name)
    if not entries:
        return None
    return entries.get((*path, key))


def _callblock_row_splat_targets(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> list[str]:
    targets: list[str] = []
    for node in ast.find_all(CallBlock):
        for macro_name in _macro_names_for_callee(node.call.node, macros, macro_aliases, macro_container_aliases):
            macro = macros[macro_name]
            for caller_call in macro.find_all(Call):
                if not isinstance(caller_call.node, Name) or caller_call.node.name != "caller":
                    continue
                # CallBlock.args is jinja2's declared List[Name] (parser
                # grammar): no isinstance filter — corruption crashes via
                # .name rather than silently losing a row splat report.
                if _iter_may_yield_row_object(caller_call.dyn_args, frozenset(), row_collection_aliases, row_container_aliases):
                    explicit_count = len(caller_call.args)
                    targets.extend(target.name for target in node.args[explicit_count:])
                if _node_references_name(caller_call.dyn_kwargs, frozenset(row_container_aliases)):
                    targets.extend(target.name for target in node.args)
    return targets


def _callblock_api_splat_targets(
    ast: Node,
    macros: dict[str, Macro],
    macro_aliases: _MacroAliases,
    macro_container_aliases: _MacroContainerAliases,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for node in ast.find_all(CallBlock):
        for macro_name in _macro_names_for_callee(node.call.node, macros, macro_aliases, macro_container_aliases):
            macro = macros[macro_name]
            for caller_call in macro.find_all(Call):
                if not isinstance(caller_call.node, Name) or caller_call.node.name != "caller":
                    continue
                star_kind = _iter_may_yield_row_api_kind(caller_call.dyn_args, api_aliases, row_api_container_aliases)
                if star_kind is not None:
                    explicit_count = len(caller_call.args)
                    # CallBlock.args is jinja2's declared List[Name]: no
                    # isinstance filter — corruption crashes via .name rather
                    # than silently losing a row-API splat report.
                    targets.extend((target.name, star_kind) for target in node.args[explicit_count:])
                for target in node.args:
                    keyword_kind = _row_api_mapping_key_kind(
                        caller_call.dyn_kwargs,
                        target.name,
                        api_aliases,
                        row_api_container_aliases,
                        namespaces,
                        row_collection_aliases,
                        row_container_aliases,
                    )
                    if keyword_kind is not None:
                        targets.append((target.name, keyword_kind))
    return targets


@trust_boundary(
    tier=3,
    source="positional splat expression in a parsed user-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "returns items only for literal List or Tuple nodes; absent or opaque splats return an empty "
        "inspectable subset; _has_unknown_star_values separately identifies opaque non-None splats"
    ),
    non_raising=True,
)
def _literal_star_values(node: Node | None) -> list[Node]:
    if isinstance(node, (List, Tuple)):
        return list(node.items)
    return []


def _has_unknown_star_values(node: Node | None) -> bool:
    return node is not None and not isinstance(node, (List, Tuple))


@trust_boundary(
    tier=3,
    source="keyword splat expression and arbitrary mapping keys in a parsed user-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "returns True for opaque splats or any mapping key that is not a string literal Const; "
        "returns False only for no splat or mappings whose keys are all statically inspectable strings"
    ),
    non_raising=True,
)
def _has_unknown_kwarg_values(node: Node | None) -> bool:
    if node is None:
        return False
    if not isinstance(node, DictNode):
        return True
    return any(not (isinstance(pair.key, Const) and isinstance(pair.key.value, str)) for pair in node.items)


@trust_boundary(
    tier=3,
    source=(
        "the dyn_kwargs Dict node of a parsed developer-authored Jinja template — externally authored "
        "content whose dict keys are arbitrary expressions"
    ),
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "returns only the pairs whose key is a literal string Const — the statically traceable subset; "
        "non-literal keys are omitted from the result; never raises on malformed input"
    ),
    non_raising=True,
)
def _literal_kwarg_values(node: DictNode) -> dict[str, Node]:
    values: dict[str, Node] = {}
    for pair in node.items:
        if isinstance(pair.key, Const) and isinstance(pair.key.value, str):
            values[pair.key.value] = pair.value
    return values


@trust_boundary(
    tier=3,
    source="attribute expression in a parsed user-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "classifies tracked row API attribute references as get or row-api; other syntactic forms "
        "return None, the explicit no-match result; no expression is evaluated or coerced"
    ),
    non_raising=True,
)
def _row_api_dynamic_access_kind(
    node: Node,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> str | None:
    if (
        isinstance(node, Getattr)
        and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
        and node.attr in _PIPELINE_ROW_API_NAMES
    ):
        return "get" if node.attr == "get" else ROW_API_DYNAMIC_ACCESS
    return None


@trust_boundary(
    tier=3,
    source=(
        "one expression node of a parsed developer-authored Jinja template — externally authored "
        "content whose container literals may hold arbitrary key and value expressions"
    ),
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "returns carrier-path entries only for statically recognizable container shapes (Name, access "
        "paths, Dict/List/Tuple literals with literal string keys); unrecognized shapes contribute no "
        "entries; never raises on malformed input"
    ),
    non_raising=True,
)
def _row_api_container_entries(
    node: Node,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> dict[_CarrierPath, str]:
    if isinstance(node, Name):
        return dict(row_api_container_aliases.get(node.name, {}))
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        base_entries = row_api_container_aliases.get(base_name)
        if base_entries:
            return _carrier_relative_entries(base_entries, path)
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        base_entries = row_api_container_aliases.get(base_name)
        if base_entries:
            return _carrier_pattern_relative_entries(base_entries, path_pattern)
    if isinstance(node, DictNode):
        entries: dict[_CarrierPath, str] = {}
        for pair in node.items:
            if not (isinstance(pair.key, Const) and isinstance(pair.key.value, str)):
                continue
            dict_key_path: _CarrierPath = (pair.key.value,)
            for child_path, child_kind in _row_api_container_entries(
                pair.value, api_aliases, row_api_container_aliases, namespaces, row_collection_aliases, row_container_aliases
            ).items():
                entries[dict_key_path + child_path] = child_kind
            kind = _row_api_alias_expression_kind(pair.value, api_aliases, row_api_container_aliases)
            if kind is None:
                kind = _row_api_dynamic_access_kind(pair.value, namespaces, row_collection_aliases, row_container_aliases)
            if kind is not None:
                entries[dict_key_path] = kind
        return entries
    if isinstance(node, (List, Tuple)):
        list_entries: dict[_CarrierPath, str] = {}
        for index, item in enumerate(node.items):
            list_key_path: _CarrierPath = (index,)
            for child_path, child_kind in _row_api_container_entries(
                item, api_aliases, row_api_container_aliases, namespaces, row_collection_aliases, row_container_aliases
            ).items():
                list_entries[list_key_path + child_path] = child_kind
            kind = _row_api_alias_expression_kind(item, api_aliases, row_api_container_aliases)
            if kind is None:
                kind = _row_api_dynamic_access_kind(item, namespaces, row_collection_aliases, row_container_aliases)
            if kind is not None:
                list_entries[list_key_path] = kind
        return list_entries
    if isinstance(node, Call) and isinstance(node.node, Name) and node.node.name == "namespace":
        namespace_entries: dict[_CarrierPath, str] = {}
        for keyword in node.kwargs:
            namespace_key_path: _CarrierPath = (keyword.key,)
            for child_path, child_kind in _row_api_container_entries(
                keyword.value, api_aliases, row_api_container_aliases, namespaces, row_collection_aliases, row_container_aliases
            ).items():
                namespace_entries[namespace_key_path + child_path] = child_kind
            kind = _row_api_alias_expression_kind(keyword.value, api_aliases, row_api_container_aliases)
            if kind is None:
                kind = _row_api_dynamic_access_kind(keyword.value, namespaces, row_collection_aliases, row_container_aliases)
            if kind is not None:
                namespace_entries[namespace_key_path] = kind
        return namespace_entries
    return {}


def _row_api_alias_expression_kind(
    node: Node,
    api_aliases: dict[str, str],
    row_api_container_aliases: dict[str, dict[_CarrierPath, str]],
) -> str | None:
    if isinstance(node, Name):
        return api_aliases.get(node.name)
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        entries = row_api_container_aliases.get(base_name)
        if not entries:
            return None
        if path:
            return entries.get(path)
        return _merge_row_api_kinds(entries.values())
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        entries = row_api_container_aliases.get(base_name)
        if entries:
            return _merge_row_api_kinds(_carrier_pattern_value_kinds(entries, path_pattern))
    return None


def _row_api_container_access_path(node: Node) -> tuple[str, _CarrierPath] | None:
    if isinstance(node, Name):
        return node.name, ()
    if isinstance(node, Getattr):
        parent_path = _row_api_container_access_path(node.node)
        if parent_path is None:
            return None
        base_name, path = parent_path
        return base_name, (*path, node.attr)
    if isinstance(node, Getitem) and isinstance(node.arg, Const) and isinstance(node.arg.value, (str, int)):
        parent_path = _row_api_container_access_path(node.node)
        if parent_path is None:
            return None
        base_name, path = parent_path
        return base_name, (*path, node.arg.value)
    return None


def _row_api_container_access_pattern(node: Node) -> tuple[str, _CarrierPathPattern] | None:
    if isinstance(node, Name):
        return node.name, ()
    if isinstance(node, Getattr):
        parent_path = _row_api_container_access_pattern(node.node)
        if parent_path is None:
            return None
        base_name, path = parent_path
        return base_name, (*path, node.attr)
    if isinstance(node, Getitem):
        parent_path = _row_api_container_access_pattern(node.node)
        if parent_path is None:
            return None
        base_name, path = parent_path
        if isinstance(node.arg, Const) and isinstance(node.arg.value, (str, int)):
            return base_name, (*path, node.arg.value)
        return base_name, (*path, None)
    return None


def _row_api_dynamic_container_access_pattern(node: Node) -> tuple[str, _CarrierPathPattern] | None:
    access_pattern = _row_api_container_access_pattern(node)
    if access_pattern is None:
        return None
    base_name, path_pattern = access_pattern
    if None not in path_pattern:
        return None
    return base_name, path_pattern


def _carrier_pattern_value_kinds(entries: dict[_CarrierPath, str], path_pattern: _CarrierPathPattern) -> list[str]:
    return [kind for entry_path, kind in entries.items() if _carrier_path_matches_pattern(entry_path, path_pattern)]


def _carrier_pattern_value_macro_names(
    entries: dict[_CarrierPath, frozenset[str]], path_pattern: _CarrierPathPattern
) -> list[frozenset[str]]:
    return [names for entry_path, names in entries.items() if _carrier_path_matches_pattern(entry_path, path_pattern)]


def _carrier_pattern_child_kinds(entries: dict[_CarrierPath, str], path_pattern: _CarrierPathPattern) -> list[str]:
    return [kind for entry_path, kind in entries.items() if _carrier_path_has_pattern_child(entry_path, path_pattern)]


def _carrier_pattern_relative_entries(entries: dict[_CarrierPath, str], path_pattern: _CarrierPathPattern) -> dict[_CarrierPath, str]:
    return {
        entry_path[len(path_pattern) :]: kind
        for entry_path, kind in entries.items()
        if _carrier_path_matches_pattern_prefix(entry_path, path_pattern)
    }


def _carrier_path_matches_pattern(entry_path: _CarrierPath, path_pattern: _CarrierPathPattern) -> bool:
    return len(entry_path) == len(path_pattern) and _carrier_path_matches_pattern_prefix(entry_path, path_pattern)


def _carrier_path_matches_pattern_prefix(entry_path: _CarrierPath, path_pattern: _CarrierPathPattern) -> bool:
    if len(entry_path) < len(path_pattern):
        return False
    return all(
        entry_segment is None or pattern_segment is None or pattern_segment == entry_segment
        for entry_segment, pattern_segment in zip(entry_path, path_pattern, strict=False)
    )


def _carrier_child_kinds(entries: dict[_CarrierPath, str], path: _CarrierPath) -> list[str]:
    return [kind for entry_path, kind in entries.items() if _carrier_path_has_child(entry_path, path)]


def _carrier_relative_entries(entries: dict[_CarrierPath, str], path: _CarrierPath) -> dict[_CarrierPath, str]:
    return {entry_path[len(path) :]: kind for entry_path, kind in entries.items() if entry_path[: len(path)] == path}


def _carrier_relative_macro_entries(entries: dict[_CarrierPath, frozenset[str]], path: _CarrierPath) -> dict[_CarrierPath, frozenset[str]]:
    return {entry_path[len(path) :]: names for entry_path, names in entries.items() if entry_path[: len(path)] == path}


def _carrier_pattern_relative_macro_entries(
    entries: dict[_CarrierPath, frozenset[str]], path_pattern: _CarrierPathPattern
) -> dict[_CarrierPath, frozenset[str]]:
    return {
        entry_path[len(path_pattern) :]: names
        for entry_path, names in entries.items()
        if _carrier_path_matches_pattern_prefix(entry_path, path_pattern)
    }


def _carrier_has_child_path(paths: frozenset[_CarrierPath], path: _CarrierPath) -> bool:
    return any(_carrier_path_has_child(entry_path, path) for entry_path in paths)


def _carrier_pattern_has_child_path(paths: frozenset[_CarrierPath], path_pattern: _CarrierPathPattern) -> bool:
    return any(_carrier_path_has_pattern_child(entry_path, path_pattern) for entry_path in paths)


def _carrier_path_has_child(entry_path: _CarrierPath, path: _CarrierPath) -> bool:
    return _carrier_path_has_pattern_child(entry_path, path)


def _carrier_path_has_pattern_child(entry_path: _CarrierPath, path_pattern: _CarrierPathPattern) -> bool:
    return (
        len(entry_path) > len(path_pattern)
        and _carrier_path_matches_pattern_prefix(entry_path, path_pattern)
        and isinstance(entry_path[len(path_pattern)], int)
    )


def _merge_row_api_kinds(kinds: Iterable[str]) -> str | None:
    unique_kinds = set(kinds)
    if not unique_kinds:
        return None
    if len(unique_kinds) == 1:
        return next(iter(unique_kinds))
    return ROW_API_DYNAMIC_ACCESS


def _merge_macro_names(name_sets: Iterable[frozenset[str]]) -> frozenset[str]:
    names: set[str] = set()
    for name_set in name_sets:
        names.update(name_set)
    return frozenset(names)


@trust_boundary(
    tier=3,
    source="container expression and arbitrary mapping keys in a parsed user-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "tracks contained row objects using literal string keys or None wildcard keys; unknown "
        "mapping keys retain their row values; unrecognized expressions contribute no container paths, "
        "and direct row expressions are classified separately by _node_is_row_object_expression"
    ),
    non_raising=True,
)
def _row_object_container_paths(
    node: Node,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> set[_CarrierPath]:
    if isinstance(node, Name):
        if node.name in row_collection_aliases:
            return {(0,)}
        return set(row_container_aliases.get(node.name, ()))
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        entries = row_container_aliases.get(base_name)
        if entries:
            return {
                entry_path[len(path) :]
                for entry_path in entries
                if len(entry_path) > len(path) and _carrier_path_matches_pattern_prefix(entry_path, path)
            }
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is not None:
        base_name, path_pattern = dynamic_access_pattern
        entries = row_container_aliases.get(base_name)
        if entries:
            return {
                entry_path[len(path_pattern) :]
                for entry_path in entries
                if len(entry_path) > len(path_pattern) and _carrier_path_matches_pattern_prefix(entry_path, path_pattern)
            }
    if isinstance(node, DictNode):
        paths: set[_CarrierPath] = set()
        for pair in node.items:
            if isinstance(pair.key, Const) and isinstance(pair.key.value, str):
                dict_key_path: _CarrierPath = (pair.key.value,)
            else:
                dict_key_path = (None,)
            if _node_is_row_object_expression(pair.value, namespaces, row_collection_aliases, row_container_aliases):
                paths.add(dict_key_path)
            paths.update(
                dict_key_path + child_path
                for child_path in _row_object_container_paths(pair.value, namespaces, row_collection_aliases, row_container_aliases)
            )
        return paths
    if isinstance(node, (List, Tuple)):
        list_paths: set[_CarrierPath] = set()
        for index, item in enumerate(node.items):
            list_key_path: _CarrierPath = (index,)
            if _node_is_row_object_expression(item, namespaces, row_collection_aliases, row_container_aliases):
                list_paths.add(list_key_path)
            list_paths.update(
                list_key_path + child_path
                for child_path in _row_object_container_paths(item, namespaces, row_collection_aliases, row_container_aliases)
            )
        return list_paths
    if isinstance(node, Call) and isinstance(node.node, Name) and node.node.name == "namespace":
        namespace_paths: set[_CarrierPath] = set()
        for keyword in node.kwargs:
            namespace_key_path: _CarrierPath = (keyword.key,)
            if _node_is_row_object_expression(keyword.value, namespaces, row_collection_aliases, row_container_aliases):
                namespace_paths.add(namespace_key_path)
            namespace_paths.update(
                namespace_key_path + child_path
                for child_path in _row_object_container_paths(keyword.value, namespaces, row_collection_aliases, row_container_aliases)
            )
        return namespace_paths
    return set()


def _row_object_container_access_matches(
    node: Node,
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    access_path = _row_api_container_access_path(node)
    if access_path is not None:
        base_name, path = access_path
        if not path:
            return False
        return any(_carrier_path_matches_pattern(entry_path, path) for entry_path in row_container_aliases.get(base_name, frozenset()))
    dynamic_access_pattern = _row_api_dynamic_container_access_pattern(node)
    if dynamic_access_pattern is None:
        return False
    base_name, path_pattern = dynamic_access_pattern
    if not path_pattern:
        return False
    return any(_carrier_path_matches_pattern(entry_path, path_pattern) for entry_path in row_container_aliases.get(base_name, frozenset()))


def _node_may_be_row_receiver(
    node: Node | None,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if node is None:
        return False
    if isinstance(node, Name):
        return node.name in namespaces
    if isinstance(node, Getitem) and _iter_may_yield_row_object(node.node, namespaces, row_collection_aliases, row_container_aliases):
        return True
    if isinstance(node, (Getattr, Getitem)):
        return _row_object_container_access_matches(node, row_container_aliases)
    if (
        isinstance(node, Call)
        and isinstance(node.node, Getattr)
        and _node_may_be_row_receiver(node.node.node, namespaces, row_collection_aliases, row_container_aliases)
    ):
        return False
    if isinstance(node, Filter):
        if node.name == "attr" and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
            return False
        if node.name in {"first", "last", "random"} and _iter_may_yield_row_object(
            node.node, namespaces, row_collection_aliases, row_container_aliases
        ):
            return True
    return (
        _node_references_namespace(node, namespaces)
        or _node_references_name(node, row_collection_aliases)
        or _node_references_name(node, frozenset(row_container_aliases))
    )


def _node_is_row_object_expression(
    node: Node,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if isinstance(node, DictNode):
        return False
    if isinstance(node, (List, Tuple)):
        return False
    if isinstance(node, Call) and isinstance(node.node, Name) and node.node.name == "namespace":
        return False
    if isinstance(node, Name):
        return node.name in namespaces
    if isinstance(node, Getitem) and _iter_may_yield_row_object(node.node, namespaces, row_collection_aliases, row_container_aliases):
        return True
    if isinstance(node, (Getattr, Getitem)):
        return _row_object_container_access_matches(node, row_container_aliases)
    if (
        isinstance(node, Call)
        and isinstance(node.node, Getattr)
        and _node_may_be_row_receiver(node.node.node, namespaces, row_collection_aliases, row_container_aliases)
    ):
        return False
    if isinstance(node, Filter):
        if node.name == "attr" and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
            return False
        if node.name in {"first", "last", "random"} and _iter_may_yield_row_object(
            node.node, namespaces, row_collection_aliases, row_container_aliases
        ):
            return True
    return any(
        _node_is_row_object_expression(child, namespaces, row_collection_aliases, row_container_aliases)
        for child in node.iter_child_nodes()
    )


@trust_boundary(
    tier=3,
    source="one expression node of a parsed operator-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "classifies the expression by AST node type only: True when evaluating it can yield the row object "
        "itself (a name bound to the row, a collection element or container entry that may be the row, a "
        "conditional or boolean operand that may be, an element- or operand-returning filter over one, or a "
        "call on a non-name callee whose arguments may be); every other shape returns False, the explicit "
        "no-match result; nothing is evaluated or coerced"
    ),
    non_raising=True,
)
def _node_may_be_the_row(
    node: Node,
    row_object_names: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether evaluating ``node`` can yield the row object itself, not merely a value built from it.

    ``_node_is_row_object_expression`` answers a wider question, whether an
    expression may carry the row's fields: it admits ``dict(row)`` and
    ``row | list`` because a field read through them still names a row field.
    A method call has a receiver, and only the row object reads a field for
    every attribute; a builtin or a filter over the row builds a new value
    whose methods are its own (``dict(row).items()``, ``(row | list).count(x)``).
    """
    if isinstance(node, Name):
        return node.name in row_object_names
    if isinstance(node, Getitem) and _iter_may_yield_the_row(node.node, row_object_names, row_collection_aliases, row_container_aliases):
        return True
    if isinstance(node, (Getattr, Getitem)):
        return _row_object_container_access_matches(node, row_container_aliases)
    if isinstance(node, CondExpr):
        return _node_may_be_the_row(node.expr1, row_object_names, row_collection_aliases, row_container_aliases) or (
            node.expr2 is not None and _node_may_be_the_row(node.expr2, row_object_names, row_collection_aliases, row_container_aliases)
        )
    if isinstance(node, (And, Or)):
        return _node_may_be_the_row(node.left, row_object_names, row_collection_aliases, row_container_aliases) or _node_may_be_the_row(
            node.right, row_object_names, row_collection_aliases, row_container_aliases
        )
    if isinstance(node, Filter):
        if node.name in _ELEMENT_RETURNING_FILTERS:
            return _iter_may_yield_the_row(node.node, row_object_names, row_collection_aliases, row_container_aliases)
        if node.name in _OPERAND_RETURNING_FILTERS:
            default_value = _filter_positional_or_keyword_value(node, 0, "default_value")
            return (
                node.node is not None and _node_may_be_the_row(node.node, row_object_names, row_collection_aliases, row_container_aliases)
            ) or (
                default_value is not None
                and _node_may_be_the_row(default_value, row_object_names, row_collection_aliases, row_container_aliases)
            )
        return False
    if isinstance(node, Call):
        if isinstance(node.node, Name):
            # A global (dict, range, namespace, cycler, ...) or a macro returns a value of its own.
            return False
        if isinstance(node.node, Getattr) and _node_may_be_the_row(
            node.node.node, row_object_names, row_collection_aliases, row_container_aliases
        ):
            # ``row.get(...)`` returns a field value (every other method on the row is a row call).
            return False
        # A method on another value may hand back an argument (``loop.cycle(row, x)``).
        return any(
            _node_may_be_the_row(child, row_object_names, row_collection_aliases, row_container_aliases)
            for child in node.iter_child_nodes()
        )
    return False


@trust_boundary(
    tier=3,
    source="the iterable expression of a parsed operator-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "classifies the iterable by AST node type only: True when an element of it can be the row object itself "
        "(a row collection or container alias, a literal list or tuple holding an expression that may be the row, "
        "or a collection filter over one); every other shape returns False, the explicit no-match result; "
        "nothing is evaluated or coerced"
    ),
    non_raising=True,
)
def _iter_may_yield_the_row(
    node: Node | None,
    row_object_names: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """``_iter_may_yield_row_object`` with a literal list's elements judged by ``_node_may_be_the_row``."""
    if isinstance(node, (List, Tuple)):
        return any(_node_may_be_the_row(item, row_object_names, row_collection_aliases, row_container_aliases) for item in node.items)
    if isinstance(node, Filter) and node.name not in {"map", "first", "last", "random"}:
        return _iter_may_yield_the_row(node.node, row_object_names, row_collection_aliases, row_container_aliases)
    return _iter_may_yield_row_object(node, row_object_names, row_collection_aliases, row_container_aliases)


@trust_boundary(
    tier=3,
    source="one expression node of a parsed operator-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "classifies the expression by AST node type only: True when evaluating it can yield a dict built from the "
        "row's fields (a dict() call over one expression carrying them, a name bound to one, or a conditional, "
        "boolean, default filter, element filter or literal-list item that may be one); every other shape "
        "returns False, the explicit no-match result; nothing is evaluated or coerced"
    ),
    non_raising=True,
)
def _node_may_be_a_row_mapping(
    node: Node,
    row_mapping_names: frozenset[str],
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether evaluating ``node`` can yield a dict whose keys are the row's fields: ``dict(row)``, ``dict(row | items)``.

    Only a ``dict()`` call with one positional argument that carries the
    row's fields counts: a keyword or splat adds keys that are not fields.
    """
    if isinstance(node, Name):
        return node.name in row_mapping_names
    if isinstance(node, Call) and isinstance(node.node, Name) and node.node.name == "dict":
        return (
            len(node.args) == 1
            and not node.kwargs
            and node.dyn_args is None
            and node.dyn_kwargs is None
            and _node_is_row_object_expression(node.args[0], namespaces, row_collection_aliases, row_container_aliases)
        )
    if isinstance(node, CondExpr):
        return _node_may_be_a_row_mapping(node.expr1, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases) or (
            node.expr2 is not None
            and _node_may_be_a_row_mapping(node.expr2, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
        )
    if isinstance(node, (And, Or)):
        return _node_may_be_a_row_mapping(
            node.left, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases
        ) or _node_may_be_a_row_mapping(node.right, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
    if isinstance(node, Filter) and node.name in _OPERAND_RETURNING_FILTERS:
        default_value = _filter_positional_or_keyword_value(node, 0, "default_value")
        return (
            node.node is not None
            and _node_may_be_a_row_mapping(node.node, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
        ) or (
            default_value is not None
            and _node_may_be_a_row_mapping(default_value, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
        )
    if isinstance(node, Filter) and node.name in _ELEMENT_RETURNING_FILTERS:
        return _iter_may_yield_a_row_mapping(node.node, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
    if isinstance(node, Getitem):
        return _iter_may_yield_a_row_mapping(node.node, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
    return False


@trust_boundary(
    tier=3,
    source="the iterable expression of a parsed operator-authored Jinja template",
    source_param="node",
    suppresses=("R5",),
    invariant=(
        "classifies the iterable by AST node type only: True when it is a literal list or tuple holding an "
        "expression that may be a dict built from the row; every other shape returns False, the explicit "
        "no-match result; nothing is evaluated or coerced"
    ),
    non_raising=True,
)
def _iter_may_yield_a_row_mapping(
    node: Node | None,
    row_mapping_names: frozenset[str],
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    """Whether an element of a literal list or tuple may be a dict built from the row (``[dict(row)][0]``)."""
    return isinstance(node, (List, Tuple)) and any(
        _node_may_be_a_row_mapping(item, row_mapping_names, namespaces, row_collection_aliases, row_container_aliases)
        for item in node.items
    )


@trust_boundary(
    tier=3,
    source="the bindings and loops of a parsed operator-authored Jinja template",
    source_param="bindings",
    suppresses=("R5",),
    invariant=(
        "a fixpoint over the template's own bindings: a name joins only when a binding or loop can hand it a "
        "value the caller's predicate accepts; a non-name target binds nothing here; nothing is evaluated or coerced"
    ),
    non_raising=True,
)
def _bound_names(
    seed: Iterable[str],
    bindings: list[tuple[Node, Node]],
    loops: list[For],
    binds: Callable[[Node, frozenset[str]], bool],
    yields: Callable[[Node, frozenset[str]], bool],
) -> frozenset[str]:
    """The names that may hold one kind of value, to a fixpoint over the template's bindings and loops.

    ``binds(value, names)`` says whether a bound value may be of that kind
    given the names found so far; ``yields(iterable, names)`` whether a loop's
    iterable may yield one. ``_field_extraction_context`` runs it twice beside
    its own fixpoint (``_RowReceiverNames``).
    """
    names = set(seed)
    changed = True
    while changed:
        current = frozenset(names)
        for target, value in bindings:
            if isinstance(target, Name) and binds(value, current):
                names.add(target.name)
        for loop in loops:
            if yields(loop.iter, current):
                names.update(_target_names(loop.target))
        changed = names != current
    return frozenset(names)


def _node_is_row_collection_expression(
    node: Node,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if isinstance(node, Name):
        return node.name in row_collection_aliases
    if isinstance(node, (List, Tuple)):
        return any(_node_is_row_object_expression(item, namespaces, row_collection_aliases, row_container_aliases) for item in node.items)
    if isinstance(node, Filter) and node.name not in {"map", "first", "last", "random"}:
        return _iter_may_yield_row_object(node.node, namespaces, row_collection_aliases, row_container_aliases)
    return False


def _node_is_row_container_expression(
    node: Node,
    namespaces: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if isinstance(node, DictNode):
        return bool(_row_object_container_paths(node, namespaces, row_collection_aliases, row_container_aliases))
    if isinstance(node, Call) and isinstance(node.node, Name) and node.node.name == "namespace":
        return bool(_row_object_container_paths(node, namespaces, row_collection_aliases, row_container_aliases))
    if isinstance(node, Name):
        return node.name in row_container_aliases
    return False


def _node_references_namespace(node: Node | None, namespaces: frozenset[str]) -> bool:
    if node is None:
        return False
    if isinstance(node, Name):
        return node.name in namespaces
    return any(_node_references_namespace(child, namespaces) for child in node.iter_child_nodes())


def _node_references_row_value_alias(node: Node | None, row_value_aliases: frozenset[str]) -> bool:
    if node is None:
        return False
    if isinstance(node, Name):
        return node.name in row_value_aliases
    return any(_node_references_row_value_alias(child, row_value_aliases) for child in node.iter_child_nodes())


def _node_references_tracked_row(
    node: Node | None,
    namespaces: frozenset[str],
    row_value_aliases: frozenset[str],
    row_collection_aliases: frozenset[str],
    row_container_aliases: dict[str, frozenset[_CarrierPath]],
) -> bool:
    if node is None:
        return False
    return (
        _node_references_namespace(node, namespaces)
        or _node_references_row_value_alias(node, row_value_aliases)
        or _node_references_name(node, row_collection_aliases)
        or _node_references_name(node, frozenset(row_container_aliases))
        or _node_is_row_object_expression(node, namespaces, row_collection_aliases, row_container_aliases)
        or _node_is_row_collection_expression(node, namespaces, row_collection_aliases, row_container_aliases)
        or _node_is_row_container_expression(node, namespaces, row_collection_aliases, row_container_aliases)
    )


def _node_references_name(node: Node | None, names: frozenset[str]) -> bool:
    if node is None:
        return False
    if isinstance(node, Name):
        return node.name in names
    return any(_node_references_name(child, names) for child in node.iter_child_nodes())


def _is_blocked_attr_filter_name(value: str) -> bool:
    return value.startswith("_") or value in _PIPELINE_ROW_API_NAMES


def _is_blocked_row_attribute_name(value: str) -> bool:
    return value.startswith("_") or value in RETIRED_ROW_API_NAMES


def extract_jinja2_fields_with_details(
    template_string: str,
    namespace: str = "row",
) -> dict[str, list[str]]:
    """Extract field names with access type information.

    Like extract_jinja2_fields but returns a dict showing how each field
    is accessed, useful for debugging complex templates.

    Args:
        template_string: Jinja2 template to parse
        namespace: Variable name to search for (default: "row")

    Returns:
        Dict mapping field names to list of access types ("attr" or "item")

    Examples:
        >>> extract_jinja2_fields_with_details('{{ row.a }} {{ row["a"] }}')
        {'a': ['attr', 'item']}
    """
    validate_jinja_source(template_string)
    env = _create_field_extraction_environment()
    ast = env.parse(template_string)
    namespaces, api_aliases, row_api_container_aliases, row_value_aliases, row_collection_aliases, row_container_aliases, _, receivers = (
        _field_extraction_context(ast, namespace)
    )
    fields: dict[str, list[str]] = {}

    def append_access(field_name: str, access_type: str) -> None:
        if field_name in fields:
            fields[field_name].append(access_type)
            return
        fields[field_name] = [access_type]

    def append_dynamic_access(access_type: str) -> None:
        if access_type not in fields.get(DYNAMIC_ROW_FIELD, []):
            append_access(DYNAMIC_ROW_FIELD, access_type)

    def walk(node: Node) -> None:
        if isinstance(node, Compare):
            for field in _membership_fields(node, receivers, row_collection_aliases, row_container_aliases):
                append_access(field, "item")
        if isinstance(node, Call):
            alias_kind = _row_api_alias_expression_kind(node.node, api_aliases, row_api_container_aliases)
            if alias_kind is not None:
                append_dynamic_access(f"{alias_kind}_dynamic")

        if (
            isinstance(node, Call)
            and isinstance(node.node, Getattr)
            and _node_may_be_row_receiver(node.node.node, namespaces, row_collection_aliases, row_container_aliases)
            and node.node.attr == "get"
        ):
            key_arg = _call_positional_or_keyword_value(node, 0, "key")
            if isinstance(key_arg, Const) and isinstance(key_arg.value, str):
                append_access(key_arg.value, "item")
            elif (
                key_arg is not None
                or _has_unknown_star_values(node.dyn_args)
                or _has_unknown_kwarg_values(node.dyn_kwargs)
                or _node_references_tracked_row(node.dyn_args, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
                or _node_references_tracked_row(
                    node.dyn_kwargs, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases
                )
            ):
                append_dynamic_access("get_dynamic")

        if (
            isinstance(node, Call)
            and isinstance(node.node, Getattr)
            and _node_may_be_row_receiver(node.node.node, namespaces, row_collection_aliases, row_container_aliases)
            and node.node.attr in _PIPELINE_ROW_API_NAMES
            and node.node.attr != "get"
        ):
            append_dynamic_access("row_api_dynamic")

        if (
            isinstance(node, Getattr)
            and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
            and _is_blocked_row_attribute_name(node.attr)
        ):
            append_dynamic_access("row_api_dynamic")

        if (
            isinstance(node, Getattr)
            and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
            and not _is_blocked_attr_filter_name(node.attr)
        ):
            append_access(node.attr, "attr")

        if isinstance(node, Getitem) and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
            if isinstance(node.arg, Const) and isinstance(node.arg.value, str):
                append_access(node.arg.value, "item")
            else:
                append_dynamic_access("item_dynamic")

        if (
            isinstance(node, Filter)
            and node.name == "attr"
            and _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
        ):
            attr_arg = _filter_positional_or_keyword_value(node, 0, "name")
            if attr_arg is not None and isinstance(attr_arg, Const) and isinstance(attr_arg.value, str):
                if _is_blocked_attr_filter_name(attr_arg.value):
                    append_dynamic_access("attr_dynamic")
                elif _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases):
                    append_access(attr_arg.value, "attr")
            elif (
                attr_arg is not None
                or _has_unknown_star_values(node.dyn_args)
                or _has_unknown_kwarg_values(node.dyn_kwargs)
                or _node_references_tracked_row(node.dyn_args, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
                or _node_references_tracked_row(
                    node.dyn_kwargs, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases
                )
            ):
                append_dynamic_access("attr_dynamic")
        if isinstance(node, Filter):
            attribute_arg = _attribute_resolving_filter_argument(node)
            dynamic_splat = (
                _has_unknown_star_values(node.dyn_args)
                or _has_unknown_kwarg_values(node.dyn_kwargs)
                or _node_references_tracked_row(node.dyn_args, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases)
                or _node_references_tracked_row(
                    node.dyn_kwargs, namespaces, row_value_aliases, row_collection_aliases, row_container_aliases
                )
            )
            maps_row_objects = _iter_may_yield_row_object(node.node, namespaces, row_collection_aliases, row_container_aliases)
            if attribute_arg is None:
                if dynamic_splat and (
                    maps_row_objects or _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
                ):
                    append_dynamic_access("map_attribute_dynamic")
            else:
                if maps_row_objects and isinstance(attribute_arg, Const) and isinstance(attribute_arg.value, str):
                    if _is_blocked_attr_filter_name(attribute_arg.value):
                        append_dynamic_access("row_api_dynamic")
                    else:
                        append_access(attribute_arg.value, "attr")
                    return
                if dynamic_splat or (
                    not (isinstance(attribute_arg, Const) and isinstance(attribute_arg.value, str))
                    and (
                        maps_row_objects
                        or _node_may_be_row_receiver(node.node, namespaces, row_collection_aliases, row_container_aliases)
                        or _node_references_namespace(attribute_arg, namespaces)
                        or _node_references_row_value_alias(attribute_arg, row_value_aliases)
                    )
                ):
                    append_dynamic_access("map_attribute_dynamic")

        for child in node.iter_child_nodes():
            walk(child)

    walk(ast)
    return fields


def extract_jinja2_fields_with_names(
    template_string: str,
    contract: SchemaContract | None = None,
    namespace: str = "row",
) -> dict[str, dict[str, str | bool]]:
    """Extract field names with original/normalized name resolution.

    Enhanced version of extract_jinja2_fields that:
    - Reports both original and normalized names when contract provided
    - Resolves original names to their normalized form
    - Indicates whether resolution was successful

    This helps developers understand which fields their templates need
    and see both name forms for documentation/debugging.

    Args:
        template_string: Jinja2 template to parse
        contract: Optional SchemaContract for name resolution
        namespace: Variable name to search for (default: "row")

    Returns:
        Dict mapping normalized_name -> {
            "normalized": str,  # Normalized name (key)
            "original": str,    # Original name (or same as normalized if unknown)
            "resolved": bool,   # True if found in contract
        }

    Examples:
        >>> # Without contract
        >>> extract_jinja2_fields_with_names("{{ row.field }}")
        {'field': {'normalized': 'field', 'original': 'field', 'resolved': False}}

        >>> # With contract (has "'Amount USD'" -> "amount_usd")
        >>> extract_jinja2_fields_with_names(
        ...     "{{ row[\"'Amount USD'\"] }}",
        ...     contract=contract,
        ... )
        {'amount_usd': {'normalized': 'amount_usd', 'original': "'Amount USD'", 'resolved': True}}
    """
    # First, extract all field references as-written
    raw_fields = extract_jinja2_fields(template_string, namespace)

    result: dict[str, dict[str, str | bool]] = {}

    for field_as_written in raw_fields:
        if contract is not None:
            normalized = contract.find_name(field_as_written)
            if normalized is None:
                # Not in contract - report as-is
                result[field_as_written] = {
                    "normalized": field_as_written,
                    "original": field_as_written,
                    "resolved": False,
                }
                continue

            fc = contract.get_field(normalized)
            result[normalized] = {
                "normalized": normalized,
                "original": fc.original_name,
                "resolved": True,
            }
        else:
            # No contract - report as-is
            result[field_as_written] = {
                "normalized": field_as_written,
                "original": field_as_written,
                "resolved": False,
            }

    return result
