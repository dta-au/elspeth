"""Query construction for RAG retrieval transform.

Three modes, all anchored on query_field:
1. Field only: use field value verbatim
2. Field + template: render Jinja2 template with {{ query }} and {{ row }},
   the row projected to the node's declaration (ADR-051)
3. Field + regex: extract search text via capture group
"""

from __future__ import annotations

import multiprocessing as mp
import re
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Any

from jinja2 import TemplateSyntaxError

from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.regex_worker import run_regex_worker
from elspeth.plugins.infrastructure.row_time_limit import LIVE_ATTEMPT, SourceAttempt
from elspeth.plugins.infrastructure.templates import RowProjection, SandboxedTemplate, TemplateError, TemplateRow


@dataclass(frozen=True)
class QueryResult:
    """Result of query construction."""

    query: str | None = None
    error: TransformErrorReason | None = None
    # Whether ``error`` repeats a failure which replay or verify read from the source row.
    repeated: bool = False


class QueryBuilder:
    """Constructs search queries from row data.

    Supports three modes:
    - Field only: query_field set, no template or pattern
    - Template: query_field + query_template (Jinja2); the template's ``row``
      is ``TemplateRow.project(row, row_projection)``, so a field the node
      does not declare never reaches the render worker (ADR-051)
    - Regex: query_field + query_pattern (re capture group)

    Regex mode uses a ProcessPoolExecutor (max 1 worker) for timeout enforcement.
    Python threads cannot be interrupted while running C extension code (re module),
    so process-level isolation is the only reliable timeout mechanism for ReDoS.
    The pool amortizes process creation cost across all rows in the run.
    """

    def __init__(
        self,
        query_field: str,
        *,
        row_projection: RowProjection,
        query_template: str | None = None,
        query_pattern: str | None = None,
        regex_timeout: float = 5.0,
    ) -> None:
        self._query_field = query_field
        self._row_projection = row_projection
        self._regex_timeout = regex_timeout
        self._compiled_template: SandboxedTemplate | None = None
        self._compiled_pattern: re.Pattern[str] | None = None
        self._regex_pool: ProcessPoolExecutor | None = None

        if query_template is not None:
            try:
                self._compiled_template = SandboxedTemplate(query_template)
            except TemplateSyntaxError as e:
                raise TemplateError(f"Invalid query template syntax: {e}") from e

        if query_pattern is not None:
            self._compiled_pattern = re.compile(query_pattern)
            # Lazily create the process pool on first use. Single worker
            # bounds concurrent process count while amortizing spawn cost.
            self._regex_pool = ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn"))

    def build(self, row: PipelineRow, source: SourceAttempt = LIVE_ATTEMPT) -> QueryResult:
        """Construct a search query from a row. Replay and verify repeat a time limit or a lost worker of ``source``."""
        if self._query_field not in row:
            return QueryResult(
                error=TransformErrorReason(
                    reason="missing_field",
                    field=self._query_field,
                )
            )
        # The plain value, as the row carries it in its data (PipelineRow
        # holds a frozen copy); the value is never converted.
        extracted = deep_thaw(row[self._query_field])

        if extracted is None:
            return QueryResult(
                error=TransformErrorReason(
                    reason="invalid_input",
                    field=self._query_field,
                    cause="null_value",
                )
            )

        if self._compiled_template is not None:
            return self._build_template(extracted, row, source)

        # The ONE type check for the modes that USE the value as the query.
        # Returned rather than raised: it is a fact about this row's data, like
        # the missing and None cases above, so it takes the same exit. Field-only
        # mode needs it because bytes.strip() and bool(b"x") both succeed, so a
        # bytes value would otherwise become QueryResult(query=b"..."); regex
        # mode needs it BEFORE the worker, so that any exception the worker
        # raises is the worker's fault, never the row's.
        if type(extracted) is not str:
            return self._wrong_type(extracted)
        if self._compiled_pattern is not None:
            return self._build_regex(extracted, row, source)
        return self._validate_non_empty(extracted)

    def _wrong_type(self, extracted: Any) -> QueryResult:
        """Reject a non-str query value: the field and the TYPE, never the value.

        The value is Tier-2 row content; the audit reason names what was
        required and what was found so the failure is attributable without
        copying the row into it.
        """
        found = type(extracted).__name__
        return QueryResult(
            error=TransformErrorReason(
                reason="invalid_input",
                error_type="wrong_type",
                field=self._query_field,
                expected="str",
                actual_type=found,
                error=f"must be str, got {found}",
            )
        )

    def _build_template(self, extracted: Any, row: PipelineRow, source: SourceAttempt) -> QueryResult:
        assert self._compiled_template is not None  # guaranteed by build() guard
        # No str check here, deliberately: `{{ query }}` is a template binding
        # like `{{ row.x }}`, and every ELSPETH template surface (LLM prompts
        # included) interpolates a row value of any type. Field-only and regex
        # modes USE the value as the query, so they require a str.
        recorded = source.template_failure()
        try:
            if recorded is not None:
                raise recorded
            query = self._compiled_template.render(query=extracted, row=TemplateRow.project(row, self._row_projection))
        except TemplateError as e:
            # SandboxedTemplate's message is value-free by construction: a
            # template may compute a lookup key from the row, and Jinja's own
            # message would quote it.
            return QueryResult(
                error=TransformErrorReason(
                    reason="template_rendering_failed",
                    error=str(e),
                    field=self._query_field,
                ),
                repeated=recorded is not None,
            )
        return self._validate_non_empty(query)

    def _build_regex(self, extracted: str, row: PipelineRow, source: SourceAttempt) -> QueryResult:
        assert self._compiled_pattern is not None  # guaranteed by build() guard
        assert self._regex_pool is not None  # created when pattern is compiled

        if source.stopped_before_call("regex_timeout"):
            return self._timed_out(self._compiled_pattern, repeated=True)
        timeout = source.time_for(row, self._regex_timeout)
        future = self._regex_pool.submit(run_regex_worker, self._compiled_pattern, extracted)
        try:
            match_result = future.result(timeout=timeout)
        except FuturesTimeoutError:
            future.cancel()
            # future.cancel() only prevents queued tasks from starting — it
            # cannot kill a worker already executing C extension code (re module).
            # shutdown(wait=False) does NOT terminate running workers; the stuck
            # process stays alive as an orphan. We must explicitly kill it.
            #
            # _processes is a private dict[int, Process] — there is no public
            # API to force-kill pool workers in CPython's ProcessPoolExecutor.
            stuck_processes = list(self._regex_pool._processes.values())
            self._regex_pool.shutdown(wait=False, cancel_futures=True)
            for proc in stuck_processes:
                if proc.is_alive():
                    proc.kill()
            self._regex_pool = ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn"))
            return self._timed_out(self._compiled_pattern, repeated=False)
        except Exception as exc:
            # _regex_worker is system-owned code — a crash is a code bug, not a data issue.
            raise RuntimeError(
                f"Regex worker failed while evaluating pattern "
                f"{self._compiled_pattern.pattern!r} against field "
                f"'{self._query_field}': {exc}. This is a bug in the regex "
                f"worker or the Python regex engine — not a data issue."
            ) from exc

        if not match_result.matched:
            return QueryResult(
                error=TransformErrorReason(
                    reason="no_regex_match",
                    field=self._query_field,
                    pattern=self._compiled_pattern.pattern,
                )
            )

        # RAG policy: capture-group patterns use the first group; plain patterns use the full match.
        captured = match_result.groups[0] if self._compiled_pattern.groups else match_result.full_match
        if captured is None:
            return QueryResult(
                error=TransformErrorReason(
                    reason="no_regex_match",
                    field=self._query_field,
                    cause="capture_group_empty",
                )
            )

        return self._validate_non_empty(captured)

    def _timed_out(self, pattern: re.Pattern[str], *, repeated: bool) -> QueryResult:
        return QueryResult(
            error=TransformErrorReason(
                reason="regex_timeout",
                field=self._query_field,
                pattern=pattern.pattern,
                max_seconds=self._regex_timeout,
            ),
            repeated=repeated,
        )

    def _validate_non_empty(self, query: str) -> QueryResult:
        if not query.strip():
            return QueryResult(
                error=TransformErrorReason(
                    reason="invalid_input",
                    field=self._query_field,
                    cause="empty_query",
                )
            )
        return QueryResult(query=query)

    def close(self) -> None:
        """Shut down the regex process pool if one was created."""
        if self._regex_pool is not None:
            self._regex_pool.shutdown(wait=False)
            self._regex_pool = None
