"""Unit tests for ``src/elspeth/web/composer/source_inspection.py``.

Covers:

  * Source-kind detection from MIME / filename / content shape.
  * CSV inspection — headers, sample rows, type inference, URL hints,
    headerless detection.
  * JSON inspection — array, single object, wrapped data_key, JSONL
    auto-detection from .json content shape.
  * JSONL inspection — multi-line objects, partial parse failures.
  * Text inspection — single URL → HTTP-fetch hint, multi-line text,
    URL detection.
  * Bounded reads (8 KiB / 100 rows).
  * Redacted identity surfacing without leaking raw content / full hash.
  * derive_extra_column_risk vs declared fixed-schema fields.
  * Frozen-dataclass deep immutability.
"""

from __future__ import annotations

import csv
import io
import json
from uuid import uuid4

import pytest

from elspeth.contracts.schema import FieldDefinition
from elspeth.plugins.sources.field_normalization import FieldMappingCollisionError
from elspeth.plugins.sources.json_source import JSONSourceConfig
from elspeth.web.composer.invariants import InvariantError
from elspeth.web.composer.source_inspection import (
    SourceInspectionFacts,
    SourceInspectionWire,
    derive_extra_column_risk,
    derive_required_header_mismatch_risk,
    facts_from_dict,
    facts_to_dict,
    inspect_blob_content,
    inspect_csv_source_content,
    inspect_json_source_content,
)

# --------------------------------------------------------------------------
# Source-kind detection
# --------------------------------------------------------------------------


class TestSourceKindDetection:
    def test_csv_by_mime(self) -> None:
        f = inspect_blob_content(content=b"a,b\n1,2\n", filename="x", mime_type="text/csv")
        assert f.source_kind == "csv"

    def test_csv_by_filename(self) -> None:
        f = inspect_blob_content(content=b"a,b\n1,2\n", filename="data.csv", mime_type="application/octet-stream")
        assert f.source_kind == "csv"

    def test_tsv_filename_treated_as_csv(self) -> None:
        f = inspect_blob_content(content=b"a\tb\n1\t2\n", filename="data.tsv", mime_type="application/octet-stream")
        assert f.source_kind == "csv"

    def test_json_array_by_mime(self) -> None:
        f = inspect_blob_content(content=b'[{"a": 1}]', filename="x.json", mime_type="application/json")
        assert f.source_kind == "json"

    def test_jsonl_text_mime_without_jsonl_extension(self) -> None:
        content = b'{"id":1,"item":"a"}\n{"id":2,"item":"b"}\n'
        facts = inspect_blob_content(content=content, filename="orders.txt", mime_type="text/jsonl")
        assert facts.source_kind == "jsonl"
        assert facts.sample_row_count == 2
        assert facts.observed_headers == ("id", "item")

        plain = inspect_blob_content(content=content, filename="orders.txt", mime_type="text/plain")
        assert plain.source_kind == "text"
        assert plain.observed_headers is None

    def test_jsonl_by_extension(self) -> None:
        f = inspect_blob_content(
            content=b'{"a": 1}\n{"a": 2}\n',
            filename="x.jsonl",
            mime_type="application/octet-stream",
        )
        assert f.source_kind == "jsonl"

    def test_json_extension_with_jsonl_content_detected_as_jsonl(self) -> None:
        """A .json file whose content is `{...}\n{...}\n` is JSONL."""
        f = inspect_blob_content(content=b'{"a": 1}\n{"a": 2}\n', filename="x.json", mime_type="application/json")
        assert f.source_kind == "jsonl"

    @pytest.mark.parametrize(
        ("content", "kind"),
        [
            pytest.param(b'{"rows":[\n{"id":1},\n{"id":2}\n]}', "json", id="wrapped-one-record-per-line"),
            pytest.param(b'{"rows":[\r\n{"id":1},\r\n{"id":2}\r\n]}\r\n', "json", id="wrapped-windows-line-ends"),
            pytest.param(b'{\n"first":\n{"id":1},\n"second":\n{"id":2}\n}', "json", id="object-values-on-their-own-line"),
            pytest.param(b'[\n{"id":1},\n{"id":2}\n]', "json", id="list-one-record-per-line"),
            pytest.param(b'{"id":1}\n{"id":2}\n', "jsonl", id="lines"),
            pytest.param(b'\n\n{"id":1}\r\n\r\n{"id":2}\r\n', "jsonl", id="lines-with-blank-ones"),
            pytest.param(b'{"id":1}\r{"id":2}\r', "jsonl", id="lines-ended-by-carriage-return"),
            pytest.param(b'{"id":1}\n  {"id":2}\n', "jsonl", id="lines-indented"),
            pytest.param(b'{"id":NaN}\n{"id":2}\n', "jsonl", id="lines-first-value-refused"),
            pytest.param(b'{"id":0},\n{"id":1}\n{"id":2}\n', "jsonl", id="lines-first-with-a-comma"),
            pytest.param(b'{"id":0\n{"id":1}\n{"id":2}\n', "jsonl", id="lines-first-damaged"),
            pytest.param(b'{"id":1}\xc2\xa0\n{"id":2}\n', "jsonl", id="lines-with-a-nonbreaking-space"),
        ],
    )
    def test_json_lines_are_told_from_a_wrapped_document(self, content: bytes, kind: str) -> None:
        for total_size_bytes in (len(content), 1_000_000):
            facts = inspect_blob_content(
                content=content, filename="x.json", mime_type="application/json", total_size_bytes=total_size_bytes
            )
            assert facts.source_kind == kind

    @pytest.mark.parametrize("content", [b'{"id":1}', b'{"id":1}\n', b'{"id":1}\n\n \n'])
    def test_one_object_alone_is_a_json_document(self, content: bytes) -> None:
        facts = inspect_blob_content(content=content, filename="x.json", mime_type="application/json")
        assert facts.source_kind == "json"

    @pytest.mark.parametrize("line", [b'{"id":1}', b'{"rows":[{"id":1},{"id":2}]}'])
    def test_white_space_up_to_the_cut_leaves_json_undecided(self, line: bytes) -> None:
        facts = inspect_blob_content(content=line + b" \n" * 5_000, filename="x.json", mime_type="application/json")
        assert facts.source_kind == "unknown"

    @pytest.mark.parametrize(
        ("content", "kind"),
        [(b'{"id":1}\n{"id":2}\n', "jsonl"), (b'{"rows":[\n{"id":1},\n{"id":2}\n]}', "json"), (b'[{"id":1},{"id":2}]', "json")],
    )
    def test_a_byte_order_mark_changes_neither_kind_nor_records(self, content: bytes, kind: str) -> None:
        plain, marked = (
            inspect_blob_content(content=mark + content, filename="x.json", mime_type="application/json") for mark in (b"", b"\xef\xbb\xbf")
        )
        assert (marked.source_kind, marked.sample_row_count, marked.observed_headers) == (kind, 2, ("id",))
        assert marked.warnings == plain.warnings

    @pytest.mark.parametrize("wrapped", [True, False])
    def test_a_first_line_longer_than_the_sample_leaves_json_undecided(self, wrapped: bool) -> None:
        records = [json.dumps({"id": number, "text": "x" * 9_000}) for number in (1, 2)]
        content = (f'{{"rows": [{", ".join(records)}]}}' if wrapped else "\n".join(records)).encode()
        facts = inspect_blob_content(content=content, filename="x.json", mime_type="application/json")
        assert facts.source_kind == "unknown"
        assert facts.warnings == (
            "json_or_jsonl_undecided: the 8192 bytes inspected show no second line, so this is either one JSON document "
            "(format json) or one JSON object per line (format jsonl); read on with get_blob_content or, if it refuses the file, ask the user",
        )

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
    @pytest.mark.parametrize(
        ("file_format", "content", "complete"),
        [("jsonl", '{"id":1}\n{"id":2}\n', True), ("json", '[{"id":1},{"id":2}]', True), ("json", '[{"id":1},{"id":2}]', False)],
    )
    def test_a_configured_source_reads_past_a_byte_order_mark(self, file_format: str, content: str, encoding: str, complete: bool) -> None:
        options = {
            "path": "x.json",
            "format": file_format,
            "schema": {"mode": "observed"},
            "on_validation_failure": "discard",
            "encoding": encoding,
        }
        config = JSONSourceConfig.from_dict(options, plugin_name="json")
        marked = ("\ufeff" + content).encode(encoding)
        inspection = inspect_json_source_content(
            content=marked if complete else ("\ufeff" + content[:-1]).encode(encoding),
            filename="x.json",
            mime_type="application/json",
            config=config,
            total_size_bytes=len(marked),
        )
        assert (inspection.row_fields, inspection.all_rows_inspected, inspection.facts.warnings) == ((("id",), ("id",)), complete, ())

    @pytest.mark.parametrize("destination", ["discard", "rejected"])
    def test_json_type_drift_does_not_publish_new_names(self, destination: str) -> None:
        config = JSONSourceConfig.from_dict(
            {
                "path": "items.jsonl",
                "schema": {"mode": "observed"},
                "on_validation_failure": destination,
                "field_mapping": {"code": "id"},
            }
        )
        content = b'{"n":1}\n{"n":"wrong","code":2,"extra":3}\n{"n":2,"id":4}\n'
        inspection = inspect_json_source_content(
            content=content, filename="items.jsonl", mime_type="application/jsonl", config=config, total_size_bytes=len(content)
        )
        assert inspection.facts.observed_headers == ("n", "id")
        assert inspection.facts.sample_row_count == 2
        assert inspection.row_fields == (("n",), ("n", "id", "extra"), ("n", "id"))

    @pytest.mark.parametrize(
        ("filename", "encoding", "prefix", "cut"), [("x.json", "utf-8", '[{"x":"', 1), ("x.jsonl", "utf-16-le", '{"x":1}\n{"x":"', 2)]
    )
    def test_configured_json_defers_a_cut_character(self, filename: str, encoding: str, prefix: str, cut: int) -> None:
        config = JSONSourceConfig.from_dict(
            {"path": filename, "encoding": encoding, "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
        )
        content = prefix.encode(encoding) + "😀".encode(encoding)[:cut]
        inspection = inspect_json_source_content(
            content=content, filename=filename, mime_type="application/json", config=config, total_size_bytes=len(content) + 10
        )
        assert not inspection.all_rows_inspected
        assert not any("configured_json_decode_failed" in warning for warning in inspection.facts.warnings)
        if filename.endswith(".jsonl"):
            assert inspection.row_fields == (("x",),)

    @pytest.mark.parametrize(
        ("filename", "warning"),
        [("x.json", "configured_json_document_parse_failed"), ("x.jsonl", "configured_json_record_parse_failed")],
    )
    def test_a_repeated_key_is_no_sound_record(self, filename: str, warning: str) -> None:
        config = JSONSourceConfig.from_dict({"path": filename, "schema": {"mode": "observed"}, "on_validation_failure": "discard"})
        content = b'{"amount":100,"amount":5}'
        if filename == "x.json":
            content = b"[" + content + b"]"
        inspection = inspect_json_source_content(
            content=content, filename=filename, mime_type="application/json", config=config, total_size_bytes=len(content)
        )
        assert not any(inspection.row_fields)
        assert any(warning in found for found in inspection.facts.warnings)

    def test_cut_before_the_first_character_cannot_establish_the_array(self) -> None:
        config = JSONSourceConfig.from_dict(
            {"path": "x.json", "encoding": "utf-16-le", "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
        )
        body = '[{"id":1}]'.encode("utf-16-le")
        inspection = inspect_json_source_content(
            content=body[:1], filename="x.json", mime_type="application/json", config=config, total_size_bytes=len(body)
        )
        assert not inspection.all_rows_inspected and not inspection.row_fields
        assert inspection.facts.warnings == ("configured_json_document_parse_failed: bounded sample cannot establish the selected array",)

    def test_an_admitted_json_record_keeps_its_mapped_name(self) -> None:
        config = JSONSourceConfig.from_dict(
            {"path": "x.json", "schema": {"mode": "observed"}, "field_mapping": {"code": "id"}, "on_validation_failure": "discard"}
        )
        content = b'[{"code":1},{"id":2}]'
        with pytest.raises(FieldMappingCollisionError):
            inspect_json_source_content(
                content=content, filename="x.json", mime_type="application/json", config=config, total_size_bytes=len(content)
            )

    def test_text_by_mime(self) -> None:
        f = inspect_blob_content(content=b"line1\nline2\n", filename="x", mime_type="text/plain")
        assert f.source_kind == "text"

    def test_unknown_mime_and_filename(self) -> None:
        f = inspect_blob_content(content=b"\x00\x01\x02", filename="x.bin", mime_type="application/octet-stream")
        assert f.source_kind == "unknown"
        assert any("unrecognised mime_type" in w for w in f.warnings)


# --------------------------------------------------------------------------
# CSV inspection
# --------------------------------------------------------------------------


class TestCsvInspection:
    def test_headers_extracted(self) -> None:
        f = inspect_blob_content(
            content=b"id,name,price\n1,Alice,9.99\n2,Bob,19.95\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert f.observed_headers == ("id", "name", "price")
        assert f.sample_row_count == 2

    def test_tsv_parses_with_tab_delimiter(self) -> None:
        # `.tsv` files dispatch to `_inspect_csv` (kind="csv"), but their
        # content is tab-separated. Without a tab-delimiter override, the
        # whole row collapses into a single column and observed_headers /
        # inferred_types / sample_row_count are derived from malformed
        # row structure. Regression for Codex P2 finding.
        f = inspect_blob_content(
            content=b"id\tname\tprice\n1\tAlice\t9.99\n2\tBob\t19.95\n",
            filename="data.tsv",
            mime_type="application/octet-stream",
        )
        assert f.observed_headers == ("id", "name", "price")
        assert f.sample_row_count == 2
        assert f.inferred_types == {"id": "int", "name": "str", "price": "float"}
        # Non-default delimiter must surface in the audit-visible warnings
        # so the operator/composer LLM sees how the blob was actually parsed.
        assert any("csv_non_default_delimiter" in w and "tab" in w for w in f.warnings), f.warnings

    def test_inferred_types(self) -> None:
        f = inspect_blob_content(
            content=b"id,name,price,active\n1,Alice,9.99,true\n2,Bob,19.95,false\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert f.inferred_types == {
            "id": "int",
            "name": "str",
            "price": "float",
            "active": "bool",
        }

    def test_lexical_types_advisory_when_numeric_types_inferred(self) -> None:
        """int/float/bool inferences carry the runtime framing: CSV delivers str
        unless the SOURCE schema declares the type (elspeth-e6e552ce34 —
        planners transcribed the lexical hint into a downstream declared type)."""
        f = inspect_blob_content(
            content=b"id,name,price,active\n1,Alice,9.99,true\n2,Bob,19.95,false\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        advisories = [w for w in f.warnings if w.startswith("csv_lexical_types_advisory:")]
        assert len(advisories) == 1, f.warnings
        assert "3 column(s)" in advisories[0]
        assert "arrives as str" in advisories[0]
        # Column names are withheld — headerless CSV can make data look like
        # headers, and warnings mirror into model-visible diagnostics.
        assert "[" not in advisories[0] and "'price'" not in advisories[0]

    def test_no_lexical_types_advisory_for_all_str_columns(self) -> None:
        f = inspect_blob_content(
            content=b"name,city\nAlice,Sydney\nBob,Perth\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert not any(w.startswith("csv_lexical_types_advisory:") for w in f.warnings), f.warnings

    def test_int_then_float_promotes_to_float(self) -> None:
        f = inspect_blob_content(
            content=b"v\n1\n2\n3.5\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert f.inferred_types is not None
        assert f.inferred_types["v"] == "float"

    def test_all_null_column(self) -> None:
        f = inspect_blob_content(
            content=b"id,note\n1,\n2,\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert f.inferred_types is not None
        assert f.inferred_types["note"] == "null"

    def test_url_candidates_found_in_data_cells(self) -> None:
        f = inspect_blob_content(
            content=b"name,site\nA,https://example.com\nB,https://example.org\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert f.url_candidates == ("https://example.com", "https://example.org")

    def test_url_candidates_redact_query_values(self) -> None:
        f = inspect_blob_content(
            content=b"name,site\nA,https://example.com/download?sig=SECRET_TOKEN&x=1\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        serialized = facts_to_dict(f)

        assert serialized["url_candidates"] == ["https://example.com"]
        assert "SECRET_TOKEN" not in repr(serialized)

    def test_url_candidates_drop_userinfo_and_path(self) -> None:
        """Userinfo (embedded credentials) and path segments (reset tokens,
        emails, other PII) must NOT survive redaction — only scheme + host
        (+ port). Regression for the credential/PII egress where
        ``_redact_url_candidate`` rebuilt the URL with raw ``netloc`` + ``path``
        and so leaked ``user:pass@`` and ``/reset/<token>`` into the
        tool-result / proof-diagnostic / sessions-DB surfaces.
        """
        f = inspect_blob_content(
            content=(
                b"name,site\n"
                b"A,https://user:s3cr3t@host.example/reset-password/TOK123?sig=Z#frag\n"
                b"B,https://api.example:8443/v1/users/alice@corp.example\n"
            ),
            filename="x.csv",
            mime_type="text/csv",
        )
        serialized = facts_to_dict(f)

        # Host preserved (routing hint); port preserved; everything else gone.
        assert serialized["url_candidates"] == [
            "https://host.example",
            "https://api.example:8443",
        ]
        blob = repr(serialized)
        assert "s3cr3t" not in blob  # userinfo credential
        assert "TOK123" not in blob  # path-embedded token
        assert "reset-password" not in blob  # path segment
        assert "alice@corp.example" not in blob  # PII in path

    @pytest.mark.parametrize("url", ["https://[broken.example/private", "https://host\uff0fprivate.example/secret"])
    def test_url_candidates_malformed_authority_retains_redaction_marker(self, url: str) -> None:
        facts = inspect_blob_content(content=f"url\n{url}\n".encode(), filename="links.csv", mime_type="text/csv")
        assert facts.sample_row_count == 1
        assert facts.observed_headers == ("url",)
        assert facts.url_candidates == ("<redacted>",)

    def test_url_candidates_malformed_port_does_not_raise(self) -> None:
        """A malformed/out-of-range port must not break the never-raise contract.

        ``urlsplit(...).port`` raises ``ValueError`` for ``h:99999`` / ``h:abc``
        and ``_URL_PATTERN`` matches those. Inspection runs over arbitrary blob
        bytes, so the candidate must degrade gracefully (host kept, bad port
        dropped) rather than propagate a ValueError up through
        ``compute_proof_diagnostics``.
        """
        f = inspect_blob_content(
            content=(b"name,site\nA,http://host.example:99999/p\nB,http://other.example:abc/q\n"),
            filename="x.csv",
            mime_type="text/csv",
        )
        serialized = facts_to_dict(f)
        # No crash; out-of-range / non-numeric ports dropped, hosts kept, paths gone.
        assert serialized["url_candidates"] == ["http://host.example", "http://other.example"]

    def test_headerless_warning(self) -> None:
        f = inspect_blob_content(
            content=b"1,2,3\n4,5,6\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        assert any("first row looks like data" in w for w in f.warnings)

    def test_empty_csv(self) -> None:
        f = inspect_blob_content(content=b"", filename="x.csv", mime_type="text/csv")
        assert f.source_kind == "csv"
        assert f.sample_row_count == 0
        assert any("empty" in w for w in f.warnings)

    def test_row_count_capped(self) -> None:
        """200 rows in input → at most 100 sampled (excluding header)."""
        body = b"a\n" + b"\n".join(str(i).encode() for i in range(200)) + b"\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert f.sample_row_count <= 100

    def test_duplicate_headers_warning_exposes_only_structural_facts(self) -> None:
        """Duplicate values may be row content, so warnings must redact them."""
        sentinel = "ELSPETH_DUPLICATE_HEADER_SENTINEL_7F3A"
        body = f"id,{sentinel},{sentinel},city\n1,Alice,Smith,NYC\n".encode()
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        msgs = [w for w in f.warnings if "csv_duplicate_headers" in w]
        assert msgs, f.warnings
        durable_warnings = json.dumps(facts_to_dict(f)["warnings"])
        assert sentinel not in durable_warnings
        assert "1 duplicate header value class(es)" in durable_warnings
        assert "2 column position(s) [2, 3] of 4" in durable_warnings
        assert "header values redacted" in durable_warnings
        assert "field_mapping" not in durable_warnings
        assert "quarantine" not in durable_warnings
        assert "correct" in durable_warnings
        assert "re-upload" in durable_warnings
        assert "headerless" in durable_warnings
        assert "explicit unique columns" in durable_warnings

    def test_jagged_rows_emits_warning(self) -> None:
        """Rows with cell counts that don't match the header length must
        surface — the inspector silently fabricates ''/drops cells, which
        is operator-observable evidence."""
        body = b"a,b,c\n1,2\n3,4,5,6\n7,8,9\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        msgs = [w for w in f.warnings if "csv_jagged_rows" in w]
        assert msgs, f.warnings
        # Two rows are jagged (one short, one long); the third is clean.
        assert any("2 row" in w for w in msgs), msgs

    def test_clean_csv_no_jagged_warning(self) -> None:
        body = b"a,b,c\n1,2,3\n4,5,6\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert not any("csv_jagged_rows" in w for w in f.warnings), f.warnings

    def test_csv_source_content_with_columns_treats_first_record_as_data(self) -> None:
        # Two distinct hosts so the multi-URL detection is still exercised after
        # path-dropping redaction collapses same-host candidates. The per-path
        # segment (``/a``, ``/b``) is intentionally dropped — only scheme + host
        # survives (see test_url_candidates_drop_userinfo_and_path).
        body = b"https://example.com/a\nhttps://example.org/b\n"
        f = inspect_csv_source_content(
            content=body,
            filename="urls.txt",
            mime_type="text/plain",
            delimiter=",",
            skip_rows=0,
            columns=("url",),
        )
        assert f.source_kind == "csv"
        assert f.observed_headers == ("url",)
        assert f.sample_row_count == 2
        assert f.url_candidates == ("https://example.com", "https://example.org")

    def test_replacement_chars_in_csv_emit_warning(self) -> None:
        """Non-UTF-8 bytes get replaced with U+FFFD on decode; surface the
        count so the operator/LLM can declare encoding or treat as binary."""
        # Latin-1 'é' (0xE9) is invalid UTF-8 outside multi-byte sequences.
        body = b"name,city\nM\xe9lanie,Paris\nBob,NYC\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert any("binary_or_non_utf8_content" in w for w in f.warnings), f.warnings

    def test_utf16le_bom_csv_decodes_and_warns_encoding(self) -> None:
        """A UTF-16 LE BOM CSV is accepted as text/csv by the upload sniffer
        (sniff._BOM_CODECS), so inspection must decode it with the matching
        codec — not the BOM-blind UTF-8 path that corrupts the headers into
        ``\\ufffd\\ufffdn\\x00a\\x00...`` garbage. It must ALSO warn that the
        csv source plugin defaults to encoding=utf-8 and will not bind these
        bytes, so the readable headers don't certify a run that fails."""
        content = b"\xff\xfe" + "name,age,city\nAlice,30,London\n".encode("utf-16-le")
        f = inspect_blob_content(content=content, filename="data.csv", mime_type="text/csv")
        # Headers are readable, not BOM-corrupted garbage.
        assert f.observed_headers == ("name", "age", "city"), f.observed_headers
        # An encoding warning names the detected BOM encoding.
        assert any("utf-16-le" in w and ("encoding" in w or "bom" in w.lower()) for w in f.warnings), f.warnings

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
    def test_only_the_leading_mark_is_consumed(self, encoding: str) -> None:
        """A second U+FEFF is data, for the inspection as for the source that reads the file."""
        content = "\ufeff\ufeff\nx\n".encode(encoding)
        f = inspect_blob_content(content=content, filename="notes.txt", mime_type="text/plain")
        assert f.sample_row_count == 2

    def test_utf8_bom_csv_strips_bom_and_warns(self) -> None:
        """A UTF-8 BOM CSV must have its BOM stripped from the first header
        (not retained as ``\\ufeffname``) and must warn that the default
        utf-8 csv source retains the U+FEFF prefix unless encoding=utf-8-sig."""
        content = b"\xef\xbb\xbf" + b"name,age,city\nAlice,30,London\n"
        f = inspect_blob_content(content=content, filename="data.csv", mime_type="text/csv")
        assert f.observed_headers is not None
        assert f.observed_headers[0] == "name", f.observed_headers
        assert any(("encoding" in w or "bom" in w.lower()) for w in f.warnings), f.warnings

    def test_utf32le_bom_csv_decodes_and_warns_encoding(self) -> None:
        """UTF-32 LE BOM (``\\xff\\xfe\\x00\\x00``) shares its first two bytes
        with the UTF-16 LE BOM (``\\xff\\xfe``); the 4-byte marker MUST be
        matched first or the bytes misdecode as UTF-16 garbage. This locks the
        longest-BOM-first ordering of the decode table."""
        content = b"\xff\xfe\x00\x00" + "name,age,city\nAlice,30,London\n".encode("utf-32-le")
        f = inspect_blob_content(content=content, filename="data.csv", mime_type="text/csv")
        assert f.observed_headers == ("name", "age", "city"), f.observed_headers
        assert any("utf-32-le" in w and ("encoding" in w or "bom" in w.lower()) for w in f.warnings), f.warnings


# --------------------------------------------------------------------------
# CSV sample record boundaries
# --------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_missing_byte_order_mark_raises_during_configured_csv_inspection(encoding: str) -> None:
    with pytest.raises(UnicodeError):
        inspect_csv_source_content(
            content=b"id,name\n1,Sam\n", filename="a.csv", mime_type="text/csv", delimiter=",", skip_rows=0, encoding=encoding
        )


class TestCsvSampleRecordBoundaries:
    def test_valid_multiline_csv_cut_at_byte_limit_is_not_jagged(self) -> None:
        body = b'first,second,third\nalpha,beta,gamma\ndelta,"' + b"ordinary multiline field\n" * 400 + b'",epsilon\nzeta,eta,theta\n'
        assert len(body) > 8192
        assert [len(row) for row in csv.reader(io.StringIO(body.decode(), newline=""), strict=True)] == [3, 3, 3, 3]

        facts = inspect_blob_content(content=body, filename="synthetic.csv", mime_type="text/csv")

        assert facts.byte_range_inspected == (0, 8192)
        assert facts.runtime_headers == ("first", "second", "third")
        assert facts.sample_row_count == 1
        assert any(warning.startswith("csv_sample_record_truncated:") for warning in facts.warnings)
        assert not any("csv_jagged_rows" in warning for warning in facts.warnings)

    def test_complete_jagged_record_before_cut_still_counts(self) -> None:
        body = b'first,second,third\nalpha,beta\ndelta,"' + b"ordinary multiline field\n" * 400 + b'",epsilon\nzeta,eta,theta\n'
        assert [len(row) for row in csv.reader(io.StringIO(body.decode(), newline=""), strict=True)] == [3, 2, 3, 3]

        facts = inspect_blob_content(content=body, filename="synthetic.csv", mime_type="text/csv")

        assert facts.sample_row_count == 1
        jagged = [warning for warning in facts.warnings if warning.startswith("csv_jagged_rows:")]
        assert len(jagged) == 1
        assert "1 row(s)" in jagged[0]
        assert any(warning.startswith("csv_sample_record_truncated:") for warning in facts.warnings)

    @pytest.mark.parametrize(
        "tail",
        [
            pytest.param(b"4,5", id="unquoted-tail"),
            pytest.param(b'4,"unfinished\n', id="newline-inside-open-quote"),
            pytest.param(b'4,"unfinished\r', id="cr-inside-open-quote"),
            pytest.param(b'4,"closed"', id="closed-quote-without-record-end"),
            pytest.param(b'4,"relaxed"suffix,"unfinished\n', id="relaxed-quote-before-open-quote"),
            pytest.param(b"4,https://tail.example.test/path", id="partial-url"),
        ],
    )
    def test_uncertain_tail_does_not_contribute_to_sample_facts(self, tail: bytes) -> None:
        body = b"first,second,third\n1,2,3\n" + tail
        facts = inspect_csv_source_content(
            content=body,
            total_size_bytes=len(body) + 100,
            filename="synthetic.csv",
            mime_type="text/csv",
            delimiter=",",
            skip_rows=0,
        )

        assert facts.sample_row_count == 1
        assert facts.inferred_types == {"first": "int", "second": "int", "third": "int"}
        assert facts.url_candidates == ()
        assert any(warning.startswith("csv_sample_record_truncated:") for warning in facts.warnings)
        assert not any("csv_jagged_rows" in warning for warning in facts.warnings)
        assert "unfinished" not in json.dumps(facts.warnings)
        assert "tail.example.test" not in json.dumps(facts.warnings)

    @pytest.mark.parametrize(
        "tail",
        [
            pytest.param(b"4,5,6\n", id="lf-boundary"),
            pytest.param(b"4,5,6\r", id="split-crlf-boundary"),
            pytest.param(b"4,5,6\r\n", id="crlf-boundary"),
            pytest.param(b'4,"5"suffix,6\n', id="complete-relaxed-quote-suffix"),
            pytest.param(b'4,"multi\nline",6\n', id="complete-multiline-record"),
            pytest.param(b'4,"escaped""quote",6\n', id="complete-escaped-quote"),
        ],
    )
    def test_complete_record_at_prefix_boundary_is_retained(self, tail: bytes) -> None:
        body = b"first,second,third\n1,2,3\n" + tail
        facts = inspect_csv_source_content(
            content=body,
            total_size_bytes=len(body) + 100,
            filename="synthetic.csv",
            mime_type="text/csv",
            delimiter=",",
            skip_rows=0,
        )

        assert facts.sample_row_count == 2
        assert not any("csv_sample_record_truncated" in warning for warning in facts.warnings)
        assert not any("csv_jagged_rows" in warning for warning in facts.warnings)

    def test_complete_record_ending_exactly_at_byte_limit_is_retained(self) -> None:
        header = b"first,second,third\n"
        record = b"a," + b"x" * (8192 - len(header) - len(b"a,,c\n")) + b",c\n"
        assert len(header + record) == 8192
        facts = inspect_blob_content(content=header + record + b"d,e,f\n", filename="synthetic.csv", mime_type="text/csv")

        assert facts.sample_row_count == 1
        assert not any("csv_sample_record_truncated" in warning for warning in facts.warnings)
        assert not any("csv_jagged_rows" in warning for warning in facts.warnings)

    @pytest.mark.parametrize("tail", [b"4,5,6", b'4,"5"suffix,6\n'])
    def test_real_eof_retains_current_relaxed_record_semantics(self, tail: bytes) -> None:
        facts = inspect_blob_content(content=b"first,second,third\n" + tail, filename="synthetic.csv", mime_type="text/csv")

        assert facts.sample_row_count == 1
        assert not any("csv_sample_record_truncated" in warning for warning in facts.warnings)

    def test_row_limit_before_byte_boundary_does_not_drop_complete_record(self) -> None:
        body = b"first,second,third\n" + b"1,2,3\n" * 105 + b'4,"' + b"x" * 9000 + b'",6\n'
        facts = inspect_blob_content(content=body, filename="synthetic.csv", mime_type="text/csv")

        assert facts.sample_row_count == 99
        assert not any("csv_sample_record_truncated" in warning for warning in facts.warnings)

    def test_tab_delimited_explicit_columns_skip_preamble_and_incomplete_tail(self) -> None:
        body = b'preamble\n1\t2\t3\n4\t"unfinished\n'
        facts = inspect_csv_source_content(
            content=body,
            total_size_bytes=len(body) + 100,
            filename="synthetic.tsv",
            mime_type="text/tab-separated-values",
            delimiter="\t",
            skip_rows=1,
            columns=("first", "second", "third"),
        )

        assert facts.sample_row_count == 1
        assert facts.inferred_types == {"first": "int", "second": "int", "third": "int"}
        assert any(warning.startswith("csv_sample_record_truncated:") for warning in facts.warnings)
        assert not any("csv_jagged_rows" in warning for warning in facts.warnings)


# --------------------------------------------------------------------------
# JSON / JSONL inspection
# --------------------------------------------------------------------------


class TestJsonInspection:
    @pytest.mark.parametrize("prefix", [b"", b'{\n"rows":', b'{"rows":'])
    def test_no_cut_of_a_sound_document_is_called_malformed(self, prefix: bytes) -> None:
        records = (
            r'[{"id":1},{"s":"text \" \\ \/ \b \f \n \r \t \u1234 \ud83d\ude00 😀",'
            r'"v":[true,false,null,-12,0.12,-3.75e-19,1E+5,{"nested":[{},[]]}]}]'
        ).encode()
        document = prefix + records + (',"note":"café 😀"}'.encode() if prefix else b"")
        parsed = json.loads(document)
        assert len(parsed["rows"] if prefix else parsed) == 2
        for cut in range(len(document)):
            facts = inspect_blob_content(
                content=document[:cut], total_size_bytes=len(document), filename="x.json", mime_type="application/json"
            )
            if not prefix or facts.source_kind != "unknown" or facts.sample_row_count:
                assert "Only the beginning of the file was inspected." in facts.warnings
            else:
                assert any(w.startswith("json_or_jsonl_undecided") for w in facts.warnings)
            assert not any("The JSON is malformed." in warning for warning in facts.warnings), (cut, document[:cut])
            assert not any("malformed before" in warning for warning in facts.warnings)
            assert facts.sample_row_count == int(cut >= len(prefix + b'[{"id":1}')) + int(cut >= len(prefix + records) - 1)

    @pytest.mark.parametrize(
        ("tail", "reason"),
        [
            (b"!abcd", "The sample may be cut off or malformed."),
            ("!abc😀".encode(), "The sample may be cut off or malformed."),
            (b"!abcde", "The JSON is malformed."),
            (b"NaN", "The JSON is malformed."),
            (b'{"x":NaN},{"y":"NaN', "The JSON is malformed."),
            (b'{"x":1,"x":2},{"y":1', "The JSON is malformed."),
        ],
    )
    def test_error_distance_from_cut_is_measured_in_characters(self, tail: bytes, reason: str) -> None:
        sample = b'[{"id":1},' + tail
        facts = inspect_blob_content(content=sample, total_size_bytes=len(sample) + 1, filename="x.json", mime_type="application/json")
        assert facts.warnings[-1] == f"The text after record 1 could not be read. {reason}"

    @pytest.mark.parametrize("start", [b"[!", b"[NaN", b'[{"a":NaN'])
    def test_five_character_margin_before_the_first_record(self, start: bytes) -> None:
        position = start.index(b"!" if b"!" in start else b"N")
        for remaining in (5, 6):
            sample = start.ljust(position + remaining)
            facts = inspect_blob_content(content=sample, total_size_bytes=len(sample) + 1, filename="x.json", mime_type="application/json")
            certain = remaining > 5 or b"N" in start  # sound JSON holds no NaN, wherever the sample ends
            assert ("The JSON is malformed before the first record." in facts.warnings) is certain

    def test_json_array_of_objects(self) -> None:
        body = json.dumps([{"id": 1, "name": "Alice"}, {"id": 2, "name": "Bob"}]).encode()
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        assert f.source_kind == "json"
        assert f.observed_headers == ("id", "name")
        assert f.inferred_types == {"id": "int", "name": "str"}
        assert f.sample_row_count == 2

    def test_wrapped_object_warning(self) -> None:
        body = json.dumps({"results": [{"id": 1}, {"id": 2}]}).encode()
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        assert any("data_key" in w for w in f.warnings)
        assert f.observed_headers == ("id",)

    def test_jsonl_per_line(self) -> None:
        body = b'{"id": 1, "tag": "x"}\n{"id": 2, "tag": "y"}\n'
        f = inspect_blob_content(content=body, filename="x.jsonl", mime_type="application/x-jsonlines")
        assert f.source_kind == "jsonl"
        assert f.observed_headers == ("id", "tag")
        assert f.sample_row_count == 2

    def test_jsonl_partial_parse_failure_warning(self) -> None:
        body = b'{"id": 1}\nnot-json\n{"id": 2}\n'
        f = inspect_blob_content(content=body, filename="x.jsonl", mime_type="application/jsonl")
        assert any("failed to parse" in w for w in f.warnings)
        # Successful rows still surface
        assert f.sample_row_count == 2

    def test_json_rejects_non_finite_constants_without_inferred_float(self) -> None:
        body = b'[{"score": NaN}, {"score": Infinity}]'
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")

        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "json"
        assert any("non-finite" in w for w in f.warnings), f.warnings
        assert f.inferred_types is None or f.inferred_types.get("score") != "float"

    def test_jsonl_rejects_non_finite_lines_without_inferred_float(self) -> None:
        body = b'{"score": NaN}\n{"score": Infinity}\n{"name": "safe"}\n'
        f = inspect_blob_content(content=body, filename="x.jsonl", mime_type="application/jsonl")

        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "jsonl"
        assert any("failed to parse" in w for w in f.warnings), f.warnings
        assert f.sample_row_count == 1
        assert f.inferred_types is not None
        assert "score" not in f.inferred_types

    def test_nested_structures_warning(self) -> None:
        body = json.dumps([{"id": 1, "tags": ["a", "b"]}]).encode()
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        assert any("nested structures" in w for w in f.warnings)

    def test_observed_headers_union_preserves_first_seen_order(self) -> None:
        """``observed_headers`` is the first-seen-order union of keys across all
        sampled objects, including keys that only appear in a later object.

        Heterogeneous JSON rows (sparse / superset keys) are valid Tier-3 input.
        The first object fixes the leading order; a key introduced only by a
        later object is appended at the position it is first seen, never
        reordered or dropped. This pins the ordered-dedup union semantics so a
        future refactor of the accumulation idiom cannot silently regress
        ordering or de-duplication.
        """
        body = json.dumps(
            [
                {"id": 1, "name": "Alice"},
                {"id": 2, "name": "Bob", "city": "NYC"},
                {"name": "Carol", "id": 3, "country": "AU"},
            ]
        ).encode()
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        # id, name from row 1; city first seen in row 2; country first seen in
        # row 3. Repeated keys (id/name in later rows) are de-duplicated and do
        # not perturb the first-seen order.
        assert f.observed_headers == ("id", "name", "city", "country")
        assert f.sample_row_count == 3

    def test_top_level_dict_without_list_value_emits_disambiguation_warning(self) -> None:
        """Wrapped-object detection probed and rejected — operator must see
        that the inspector treated the object as a single row rather than
        finding a wrapped row collection."""
        body = json.dumps({"name": "Alice", "city": "NYC"}).encode()
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        assert any("json_top_level_dict_treated_as_single_row" in w for w in f.warnings), f.warnings
        # Behaviour preserved: still treats as single row of one.
        assert f.sample_row_count == 1

    def test_full_content_parse_failure_does_not_claim_truncation(self) -> None:
        """When the blob is small enough to fit in the sample window,
        a parse failure means the document is genuinely malformed — the
        warning must not falsely suggest the sample was truncated."""
        body = b'{"name": "incomplete'  # malformed but small
        assert len(body) < 8 * 1024  # well within the sample window
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        msgs = [w for w in f.warnings if "json parse error" in w]
        assert msgs, f.warnings
        # Must NOT claim "truncated" when the sample held the whole body.
        assert not any("truncated" in w for w in msgs), msgs
        assert any("malformed" in w for w in msgs), msgs

    def test_truncated_sample_reports_its_limit_even_without_objects(self) -> None:
        """The same unfinished array is only known to be malformed at EOF."""
        body = ("[" + ("1," * 5000) + '"end"').encode("utf-8")
        assert len(body) > 8 * 1024
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        assert f.sample_row_count == 0
        assert f.warnings == ("Only the beginning of the file was inspected.", "No sampled entries are objects.")
        complete = inspect_blob_content(content=body[:8192], filename="x.json", mime_type="application/json")
        assert complete.sample_row_count == 0
        assert complete.warnings == (
            "json parse error (full content sampled, document is malformed): Expecting ',' delimiter: line 1 column 8193 (char 8192)",
        )


# --------------------------------------------------------------------------
# Text inspection
# --------------------------------------------------------------------------


class TestTextInspection:
    def test_single_url_emits_capability_neutral_http_fetch_hint(self) -> None:
        f = inspect_blob_content(content=b"https://example.com\n", filename="input.txt", mime_type="text/plain")
        assert f.url_candidates == ("https://example.com",)
        assert any("compatible HTTP fetch transform" in w for w in f.warnings)
        assert all("web_scrape" not in w for w in f.warnings)
        # A link can be plain data: the hint depends on what was asked for.
        assert all("must" not in w for w in f.warnings)

    def test_multi_line_text_with_urls(self) -> None:
        f = inspect_blob_content(
            content=b"first line\nhttps://a.example\nthird line\n",
            filename="x.txt",
            mime_type="text/plain",
        )
        assert f.url_candidates == ("https://a.example",)
        assert any("URL(s)" in w for w in f.warnings)

    def test_plain_text_no_url_no_warning(self) -> None:
        f = inspect_blob_content(content=b"line one\nline two\n", filename="x.txt", mime_type="text/plain")
        assert f.url_candidates == ()
        assert f.warnings == ()

    def test_blank_lines_dropped_emits_warning_with_count(self) -> None:
        # Mixed blank/non-blank input: 3 non-blank lines, 3 blank lines.
        # Body splitlines() yields ["a", "", "b", "", "", "c"] → 3 blanks dropped.
        f = inspect_blob_content(
            content=b"a\n\nb\n\n\nc\n",
            filename="x.txt",
            mime_type="text/plain",
        )
        assert f.sample_row_count == 3
        blank_warnings = [w for w in f.warnings if w.startswith("text_blank_lines_dropped:")]
        assert len(blank_warnings) == 1, f.warnings
        assert "3 blank line(s)" in blank_warnings[0], blank_warnings[0]

    def test_no_blank_lines_no_blank_warning(self) -> None:
        f = inspect_blob_content(
            content=b"alpha\nbeta\ngamma\n",
            filename="x.txt",
            mime_type="text/plain",
        )
        assert f.sample_row_count == 3
        assert not any(w.startswith("text_blank_lines_dropped:") for w in f.warnings), f.warnings


# --------------------------------------------------------------------------
# Redacted identity
# --------------------------------------------------------------------------


class TestRedactedIdentity:
    def test_filename_mime_byte_size_present(self) -> None:
        f = inspect_blob_content(content=b"a,b\n1,2\n", filename="orders.csv", mime_type="text/csv")
        assert f.redacted_identity["filename"] == "orders.csv"
        assert f.redacted_identity["mime_type"] == "text/csv"
        assert f.redacted_identity["byte_size"] == "8"

    def test_blob_id_surfaced_when_provided(self) -> None:
        bid = uuid4()
        f = inspect_blob_content(content=b"a\n1\n", filename="x.csv", mime_type="text/csv", blob_id=bid)
        assert f.redacted_identity["blob_id"] == str(bid)

    def test_content_hash_only_prefix(self) -> None:
        f = inspect_blob_content(
            content=b"a\n1\n",
            filename="x.csv",
            mime_type="text/csv",
            content_hash="sha256:0123456789abcdef" + "0" * 48,
        )
        prefix = f.redacted_identity["content_hash_prefix"]
        assert len(prefix) == 8
        assert prefix == "sha256:0"


# --------------------------------------------------------------------------
# Bounded reads
# --------------------------------------------------------------------------


class TestBoundedReads:
    @pytest.mark.parametrize(
        ("filename", "start", "encoding"),
        [
            ("x.csv", "id,name\n1,", "utf-8"),
            ("x.csv", "id,name\n1,", "utf-16"),
            ("x.csv", "id,name\n1,", "utf-32"),
            ("x.json", '[{"id":"', "utf-8"),
            ("x.jsonl", '{"id":1}\n{"id":"', "utf-8"),
        ],
    )
    def test_a_partial_character_is_invalid_only_at_eof(self, filename: str, start: str, encoding: str) -> None:
        prefix = (start + "🌱").encode(encoding)[:-1]

        def binary_warning(content: bytes, remaining: int) -> bool:
            facts = inspect_blob_content(
                content=content, filename=filename, mime_type="application/octet-stream", total_size_bytes=len(content) + remaining
            )
            return any(w.startswith("binary_or_non_utf8_content:") for w in facts.warnings)

        assert binary_warning(prefix, 0)
        assert not binary_warning(prefix, 10)
        if encoding == "utf-8":
            assert binary_warning(start.encode() + b"\xff" + prefix, 10)

    def test_oversized_blob_truncated_to_8_kib(self) -> None:
        # 16 KiB of CSV — only the first 8 KiB should be inspected.
        big = b"a,b\n" + b"1,2\n" * 4096
        f = inspect_blob_content(content=big, filename="x.csv", mime_type="text/csv")
        assert f.byte_range_inspected[1] <= 8 * 1024
        # byte_size in identity reflects the *real* size, not the truncated one.
        assert int(f.redacted_identity["byte_size"]) == len(big)


# --------------------------------------------------------------------------
# Frozen / deep immutability
# --------------------------------------------------------------------------


class TestFrozenInvariants:
    def test_redacted_identity_is_read_only(self) -> None:
        f = inspect_blob_content(content=b"a\n1\n", filename="x.csv", mime_type="text/csv")
        with pytest.raises(TypeError):
            f.redacted_identity["filename"] = "leak"  # type: ignore[index]

    def test_inferred_types_is_read_only(self) -> None:
        f = inspect_blob_content(content=b"a\n1\n", filename="x.csv", mime_type="text/csv")
        assert f.inferred_types is not None
        with pytest.raises(TypeError):
            f.inferred_types["a"] = "str"  # type: ignore[index]

    def test_observed_headers_tuple(self) -> None:
        f = inspect_blob_content(content=b"a,b\n1,2\n", filename="x.csv", mime_type="text/csv")
        assert isinstance(f.observed_headers, tuple)

    # --- Numeric invariants enforced in __post_init__ -----------------------
    #
    # ``byte_range_inspected`` is a ``(start, end)`` pair where the inspected
    # window is the half-open slice ``content[start:end]``. The semantic
    # contract is ``0 <= start <= end``; equality (``(0, 0)`` for an empty
    # blob) is valid. ``sample_row_count`` records how many rows were actually
    # parsed from the inspected window — never negative. Both invariants land
    # in the audit trail via ``facts_to_dict`` / ``preview_pipeline``'s proof
    # step, so a malformed value would corrupt the audit record. The asserts
    # in ``__post_init__`` make construction fail fast rather than letting the
    # malformed facts propagate.

    def test_byte_range_zero_zero_is_valid_empty_window(self) -> None:
        # Empty blob — both endpoints are zero, half-open slice is empty.
        f = SourceInspectionFacts(
            source_kind="unknown",
            redacted_identity={"filename": "empty", "mime_type": "text/plain", "byte_size": "0"},
            byte_range_inspected=(0, 0),
            sample_row_count=0,
            observed_headers=None,
            inferred_types=None,
            url_candidates=(),
            warnings=(),
        )
        assert f.byte_range_inspected == (0, 0)
        assert f.sample_row_count == 0

    def test_byte_range_normal_window_is_valid(self) -> None:
        f = SourceInspectionFacts(
            source_kind="text",
            redacted_identity={"filename": "x.txt", "mime_type": "text/plain", "byte_size": "100"},
            byte_range_inspected=(0, 100),
            sample_row_count=10,
            observed_headers=None,
            inferred_types=None,
            url_candidates=(),
            warnings=(),
        )
        assert f.byte_range_inspected == (0, 100)
        assert f.sample_row_count == 10

    def test_byte_range_negative_start_raises(self) -> None:
        with pytest.raises(ValueError, match=r"byte_range_inspected must satisfy 0 <= start <= end"):
            SourceInspectionFacts(
                source_kind="unknown",
                redacted_identity={"filename": "x", "mime_type": "text/plain", "byte_size": "0"},
                byte_range_inspected=(-1, 100),
                sample_row_count=0,
                observed_headers=None,
                inferred_types=None,
                url_candidates=(),
                warnings=(),
            )

    def test_byte_range_inverted_pair_raises(self) -> None:
        with pytest.raises(ValueError, match=r"byte_range_inspected must satisfy 0 <= start <= end"):
            SourceInspectionFacts(
                source_kind="unknown",
                redacted_identity={"filename": "x", "mime_type": "text/plain", "byte_size": "0"},
                byte_range_inspected=(50, 10),
                sample_row_count=0,
                observed_headers=None,
                inferred_types=None,
                url_candidates=(),
                warnings=(),
            )

    def test_sample_row_count_negative_raises(self) -> None:
        with pytest.raises(ValueError, match=r"sample_row_count must be non-negative"):
            SourceInspectionFacts(
                source_kind="unknown",
                redacted_identity={"filename": "x", "mime_type": "text/plain", "byte_size": "0"},
                byte_range_inspected=(0, 0),
                sample_row_count=-1,
                observed_headers=None,
                inferred_types=None,
                url_candidates=(),
                warnings=(),
            )


# --------------------------------------------------------------------------
# derive_extra_column_risk
# --------------------------------------------------------------------------


def _fields(*specs: str) -> tuple[FieldDefinition, ...]:
    return tuple(FieldDefinition.parse(spec) for spec in specs)


class TestDeriveExtraColumnRisk:
    def _facts_with_headers(self, headers: tuple[str, ...]) -> SourceInspectionFacts:
        body = (",".join(headers) + "\n" + ",".join("1" for _ in headers) + "\n").encode()
        return inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")

    def test_no_declared_fields_no_risk(self) -> None:
        f = self._facts_with_headers(("id", "name", "price"))
        assert derive_extra_column_risk(f, None) == ()

    def test_all_declared_no_risk(self) -> None:
        f = self._facts_with_headers(("id", "name", "price"))
        declared = _fields("id: int", "name: str", "price: float")
        assert derive_extra_column_risk(f, declared) == ()

    def test_missing_column_returned(self) -> None:
        f = self._facts_with_headers(("id", "name", "price", "extra"))
        declared = _fields("id: int", "name: str", "price: float")
        assert derive_extra_column_risk(f, declared) == ("extra",)

    def test_normalized_headers_match_declared_names_exactly(self) -> None:
        # "ID"/"Name" resolve through source-boundary normalization to
        # "id"/"name" and then match the declared names EXACTLY. The match
        # comes from resolution, not case-insensitive comparison — the
        # runtime never folds case (elspeth-3664e213c4).
        f = self._facts_with_headers(("ID", "Name"))
        declared = _fields("id: int", "name: str")
        assert derive_extra_column_risk(f, declared) == ()

    def test_no_observed_headers_no_risk(self) -> None:
        f = inspect_blob_content(content=b"plain text\n", filename="x.txt", mime_type="text/plain")
        # text source has no observed_headers
        assert derive_extra_column_risk(f, _fields("text: str")) == ()


class TestDeriveRequiredHeaderMismatchRisk:
    def test_required_declared_fields_with_no_header_overlap_returned(self) -> None:
        f = inspect_csv_source_content(
            content=b"https://example.com/a\nhttps://example.com/b\n",
            filename="urls.txt",
            mime_type="text/plain",
            delimiter=",",
            skip_rows=0,
        )
        assert derive_required_header_mismatch_risk(f, _fields("url: str")) == ("url",)

    def test_header_overlap_suppresses_risk(self) -> None:
        f = inspect_blob_content(content=b"URL\nhttps://example.com/a\n", filename="x.csv", mime_type="text/csv")
        assert derive_required_header_mismatch_risk(f, _fields("url: str")) == ()

    def test_normalized_header_overlap_suppresses_risk(self) -> None:
        f = inspect_blob_content(content=b"Customer ID\n123\n", filename="x.csv", mime_type="text/csv")
        assert derive_required_header_mismatch_risk(f, _fields("customer_id: str")) == ()

    def test_field_mapping_overlap_suppresses_risk(self) -> None:
        f = inspect_blob_content(content=b"External ID\n123\n", filename="x.csv", mime_type="text/csv")
        assert (
            derive_required_header_mismatch_risk(
                f,
                _fields("customer_id: str"),
                field_mapping={"external_id": "customer_id"},
            )
            == ()
        )

    def test_optional_declared_fields_do_not_require_header_overlap(self) -> None:
        f = inspect_csv_source_content(
            content=b"https://example.com/a\nhttps://example.com/b\n",
            filename="urls.txt",
            mime_type="text/plain",
            delimiter=",",
            skip_rows=0,
        )
        assert derive_required_header_mismatch_risk(f, _fields("url: str?")) == ()


# --------------------------------------------------------------------------
# facts_to_dict
# --------------------------------------------------------------------------


class TestFactsToDict:
    @pytest.mark.parametrize(
        "facts,expected",
        [
            (
                SourceInspectionFacts(
                    "text", {"filename": "a.txt", "mime_type": "text/plain", "byte_size": "1"}, (0, 1), 0, None, None, (), ()
                ),
                '{"source_kind": "text", "redacted_identity": {"filename": "a.txt", "mime_type": "text/plain", "byte_size": "1"}, "byte_range_inspected": [0, 1], '
                '"sample_row_count": 0, "observed_headers": null, "inferred_types": null, "url_candidates": [], '
                '"warnings": [], "runtime_headers": null, "field_name_mapping": null}',
            ),
            (
                SourceInspectionFacts(
                    source_kind="csv",
                    redacted_identity={"filename": "a.csv", "mime_type": "text/csv", "byte_size": "5"},
                    byte_range_inspected=(0, 5),
                    sample_row_count=1,
                    observed_headers=("ID",),
                    inferred_types={"ID": "int"},
                    url_candidates=("https://example.org",),
                    warnings=("truncated",),
                    runtime_headers=("id",),
                    field_name_mapping={"ID": "id"},
                ),
                '{"source_kind": "csv", "redacted_identity": {"filename": "a.csv", "mime_type": "text/csv", "byte_size": "5"}, "byte_range_inspected": [0, 5], '
                '"sample_row_count": 1, "observed_headers": ["ID"], "inferred_types": {"ID": "int"}, '
                '"url_candidates": ["https://example.org"], "warnings": ["truncated"], "runtime_headers": ["id"], '
                '"field_name_mapping": {"ID": "id"}}',
            ),
        ],
    )
    def test_inspection_wire_order_and_fresh_containers(self, facts: SourceInspectionFacts, expected: str) -> None:
        first, second = facts_to_dict(facts), facts_to_dict(facts)
        assert first is not second
        for wire in (first, second):
            assert list(wire) == list(SourceInspectionWire.__annotations__)
            assert json.dumps(wire) == expected
            assert wire == json.loads(expected)
        for left, right in zip(first.values(), second.values(), strict=True):
            if isinstance(left, (list, dict)):
                assert left is not right

    def test_csv_runtime_names_skip_leading_blank_records(self) -> None:
        facts = inspect_blob_content(content=b"\n\nCase Study_\nexample\n", filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers == ("case_study",)
        assert facts.field_name_mapping == {"Case Study_": "case_study"}

    def test_csv_runtime_mapping_retains_original_label_whitespace(self) -> None:
        facts = inspect_blob_content(content=b" Case Study_ \nexample\n", filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers == ("case_study",)
        assert facts.field_name_mapping == {" Case Study_ ": "case_study"}

    def test_csv_invalid_quoted_header_has_no_runtime_projection(self) -> None:
        facts = inspect_blob_content(content=b'"Case Study_\nexample\n', filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers is None
        assert facts.field_name_mapping is None
        assert any("csv_header_parse_failed" in warning for warning in facts.warnings)

    def test_csv_truncated_quoted_data_preserves_complete_runtime_header(self) -> None:
        facts = inspect_blob_content(content=b'Case Study_\n"' + b"x" * 9000 + b'"\n', filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers == ("case_study",)
        assert facts.field_name_mapping == {"Case Study_": "case_study"}
        assert not any("csv_header_parse_failed" in warning for warning in facts.warnings)

    def test_csv_truncated_unquoted_header_does_not_claim_a_runtime_name(self) -> None:
        facts = inspect_blob_content(content=b"Case Study_" + b"x" * 9000 + b"\nexample\n", filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers is None
        assert facts.field_name_mapping is None
        assert any("csv_header_sample_truncated" in warning for warning in facts.warnings)

    def test_csv_complete_header_at_artifact_eof_is_still_projected(self) -> None:
        facts = inspect_blob_content(content=b"Case Study_", filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers == ("case_study",)

    def test_csv_undecodable_header_does_not_claim_a_runtime_name(self) -> None:
        facts = inspect_blob_content(content=b"\xffCase Study_\nexample\n", filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers is None
        assert facts.field_name_mapping is None
        assert any("csv_header_decode_failed" in warning for warning in facts.warnings)

    @pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
    def test_csv_bom_projection_waits_for_an_explicit_runtime_encoding(self, encoding: str) -> None:
        facts = inspect_blob_content(content="Case Study_\nexample\n".encode(encoding), filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers is None
        assert facts.field_name_mapping is None
        assert any("csv_encoding_bom_detected" in warning for warning in facts.warnings)

    @pytest.mark.parametrize("newline", [b"\r", b"\r\n"])
    def test_csv_runtime_projection_uses_csv_universal_newlines(self, newline: bytes) -> None:
        facts = inspect_blob_content(content=newline.join((b"Case Study_", b"example", b"")), filename="cases.csv", mime_type="text/csv")
        assert facts.runtime_headers == ("case_study",)

    def test_csv_prefix_inspection_knows_full_artifact_is_larger(self) -> None:
        facts = inspect_blob_content(
            content=b"Case Study_" + b"x" * 100,
            filename="cases.csv",
            mime_type="text/csv",
            total_size_bytes=10000,
        )
        assert facts.runtime_headers is None
        assert any("csv_header_sample_truncated" in warning for warning in facts.warnings)

    def test_csv_skip_rows_does_not_promote_a_truncated_header(self) -> None:
        facts = inspect_csv_source_content(
            content=b"preamble\nCase Study_" + b"x" * 9000 + b"\nexample\n",
            filename="cases.csv",
            mime_type="text/csv",
            delimiter=",",
            skip_rows=1,
        )
        assert facts.runtime_headers is None
        assert any("csv_header_sample_truncated" in warning for warning in facts.warnings)

    def test_csv_truncated_skipped_record_has_no_runtime_projection(self) -> None:
        facts = inspect_csv_source_content(
            content=b"preamble" + b"x" * 9000 + b"\nCase Study_\nexample\n",
            filename="cases.csv",
            mime_type="text/csv",
            delimiter=",",
            skip_rows=1,
        )
        assert facts.runtime_headers is None

    def test_csv_exposes_runtime_names_without_replacing_original_labels(self) -> None:
        facts = inspect_blob_content(
            content=b"Case Study_,User ID\nSynthetic case,1\n",
            filename="cases.csv",
            mime_type="text/csv",
        )
        payload = facts_to_dict(facts)
        assert payload["observed_headers"] == ["Case Study_", "User ID"]
        assert payload["runtime_headers"] == ["case_study", "user_id"]
        assert payload["field_name_mapping"] == {"Case Study_": "case_study", "User ID": "user_id"}
        assert "Synthetic case" not in str(payload)

    def test_csv_explicit_columns_remain_as_written(self) -> None:
        facts = inspect_csv_source_content(
            content=b"Synthetic case,1\n",
            filename="cases.csv",
            mime_type="text/csv",
            delimiter=",",
            skip_rows=0,
            columns=("Case_", "ID"),
        )
        payload = facts_to_dict(facts)
        assert payload["runtime_headers"] == ["Case_", "ID"]
        assert payload["field_name_mapping"] == {"Case_": "Case_", "ID": "ID"}

    @pytest.mark.parametrize("header", [b"Case Study,case_study", b"id,id", b",id", b"!!!,id"])
    def test_csv_unresolvable_headers_do_not_fabricate_runtime_names(self, header: bytes) -> None:
        facts = inspect_blob_content(content=header + b"\n1,2\n", filename="cases.csv", mime_type="text/csv")
        payload = facts_to_dict(facts)
        assert payload["runtime_headers"] is None
        assert payload["field_name_mapping"] is None
        assert any("csv_field_normalization_failed" in warning for warning in facts.warnings)

    def test_text_has_no_tabular_runtime_names(self) -> None:
        facts = inspect_blob_content(content=b"Synthetic instructions", filename="context.md", mime_type="text/markdown")
        payload = facts_to_dict(facts)
        assert payload["runtime_headers"] is None
        assert payload["field_name_mapping"] is None

    def test_round_trip_shape(self) -> None:
        f = inspect_blob_content(
            content=b"id,name\n1,Alice\n",
            filename="x.csv",
            mime_type="text/csv",
        )
        d = facts_to_dict(f)
        assert d["source_kind"] == "csv"
        assert d["observed_headers"] == ["id", "name"]
        assert d["inferred_types"] == {"id": "int", "name": "str"}
        assert isinstance(d["redacted_identity"], dict)
        assert d["byte_range_inspected"] == [0, len(b"id,name\n1,Alice\n")]

    def test_text_source_dict(self) -> None:
        f = inspect_blob_content(content=b"hello\n", filename="x.txt", mime_type="text/plain")
        d = facts_to_dict(f)
        assert d["observed_headers"] is None
        assert d["inferred_types"] is None
        assert d["url_candidates"] == []


# --------------------------------------------------------------------------
# Tier-3 hostile-input coverage.
# ``inspect_blob_content`` is the Tier-3 boundary at which raw operator-
# uploaded bytes enter the proof step. Per the function's contract,
# partial inspection must always succeed — any unhandled exception
# crashes ``preview_pipeline`` end-to-end. These tests pin that contract
# against a deliberate set of pathological inputs (depth bombs, oversize
# fields, control bytes, mid-codepoint truncation) and a Hypothesis
# property that drives random binary garbage through the entry point.
# --------------------------------------------------------------------------


class TestInspectBlobContentHostileInputs:
    """Pin ``inspect_blob_content``'s "always returns facts" contract."""

    @pytest.mark.parametrize("mime_type", ["text/csv", "application/json", "application/jsonl", "application/octet-stream"])
    def test_empty_bytes_returns_facts(self, mime_type: str) -> None:
        f = inspect_blob_content(content=b"", filename="x", mime_type=mime_type)
        assert isinstance(f, SourceInspectionFacts)
        assert f.byte_range_inspected[1] == 0

    def test_json_deeply_nested_array_does_not_crash(self) -> None:
        """JSON nesting depth bomb (within the 8 KiB peek)."""
        depth = 2000
        payload = ("[" * depth) + "1" + ("]" * depth)
        f = inspect_blob_content(
            content=payload.encode("utf-8"),
            filename="x.json",
            mime_type="application/json",
        )
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "json"

    def test_json_deeply_nested_object_does_not_crash(self) -> None:
        """JSON depth bomb via nested objects, whole within the sample."""
        depth = 1300
        opens = '{"a":' * depth
        closes = "}" * depth
        payload = opens + "1" + closes
        f = inspect_blob_content(
            content=payload.encode("utf-8"),
            filename="x.json",
            mime_type="application/json",
        )
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "json"
        assert any("full content sampled" in warning for warning in f.warnings)

    def test_a_cut_deeply_nested_object_does_not_crash(self) -> None:
        payload = '{"a":' * 1_500 + "1" + "}" * 1_500
        f = inspect_blob_content(content=payload.encode(), filename="x.json", mime_type="application/json")
        assert f.source_kind == "unknown"

    def test_json_deeply_nested_first_line_does_not_crash(self) -> None:
        depth = 1300
        first = '{"a":' * depth + "1" + "}" * depth
        f = inspect_blob_content(content=f'{first}\n{{"a":1}}\n'.encode(), filename="x.json", mime_type="application/json")
        assert f.source_kind == "jsonl"

    def test_csv_single_oversize_quoted_field_does_not_crash(self) -> None:
        """CSV with an 8-KiB single quoted field with embedded newlines."""
        big_value = "x" * 7000 + "\n" + "y" * 1000
        body = b'col_a,col_b\n"' + big_value.encode("utf-8") + b'",2\n'
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "csv"

    def test_csv_more_cells_than_headers_does_not_crash(self) -> None:
        """Row has more cells than the header row — must surface as facts.

        Already partially covered in TestCsvInspection but pinned here
        too as part of the hostile-input contract.
        """
        body = b"a,b\n1,2,3,4,5\n6,7,8,9,10\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "csv"
        assert f.observed_headers == ("a", "b")

    def test_csv_fewer_cells_than_headers_does_not_crash(self) -> None:
        """Row has fewer cells than the header row — observed_headers
        unaffected, missing values treated as empty.
        """
        body = b"a,b,c,d\n1\n2,3\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert isinstance(f, SourceInspectionFacts)
        assert f.observed_headers == ("a", "b", "c", "d")

    def test_csv_null_bytes_in_headers_does_not_crash(self) -> None:
        """Null bytes / control characters embedded in header bytes."""
        body = b"a\x00b,c\x01d,e\x02f\n1,2,3\n"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "csv"

    def test_csv_truncated_mid_utf8_codepoint_does_not_crash(self) -> None:
        """Bytes truncated mid-UTF-8 — common at the 8 KiB sample boundary."""
        # ``\xe2\x9c`` is a partial 3-byte UTF-8 sequence (CHECK MARK ✓
        # is U+2713 = e2 9c 93 — drop the last byte).
        body = b"name,marker\nAlice,\xe2\x9c"
        f = inspect_blob_content(content=body, filename="x.csv", mime_type="text/csv")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "csv"

    def test_jsonl_garbage_lines_does_not_crash(self) -> None:
        """JSONL with a mix of garbage lines, non-objects, and valid rows."""
        body = b'{"a": 1}\nnot json\n[1, 2, 3]\n{"b": 2}\n\n\n{"c": 3}\n'
        f = inspect_blob_content(content=body, filename="x.jsonl", mime_type="application/jsonl")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "jsonl"
        assert any("failed to parse" in w for w in f.warnings)

    def test_non_utf8_binary_garbage_does_not_crash(self) -> None:
        """High-bit binary garbage with no MIME / extension hint."""
        body = bytes(range(256))
        f = inspect_blob_content(content=body, filename="data.bin", mime_type="application/octet-stream")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "unknown"

    def test_long_key_payload_object_does_not_crash(self) -> None:
        """JSON with a single long key — checks the inferred-type loop
        does not blow up on the large header.
        """
        long_key = "k" * 4000
        body = b'{"' + long_key.encode() + b'": 1}'
        f = inspect_blob_content(content=body, filename="x.json", mime_type="application/json")
        assert isinstance(f, SourceInspectionFacts)
        assert f.source_kind == "json"


class TestInspectBlobContentHypothesis:
    """Hypothesis-driven property test: random binary garbage at all four
    kind hints must always return ``SourceInspectionFacts`` and never raise.
    """

    def test_random_bytes_never_crash(self) -> None:
        from hypothesis import HealthCheck, given, settings
        from hypothesis import strategies as st

        @given(
            payload=st.binary(max_size=16384),
            mime=st.sampled_from(["text/csv", "application/json", "application/jsonl", "application/octet-stream", "text/plain"]),
            filename=st.sampled_from(["x", "data.csv", "data.json", "data.jsonl", "data.txt", "data.bin"]),
        )
        @settings(deadline=None, max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
        def _prop(payload: bytes, mime: str, filename: str) -> None:
            facts = inspect_blob_content(content=payload, filename=filename, mime_type=mime)
            assert isinstance(facts, SourceInspectionFacts)

        _prop()


class TestObservedColumnsFromContent:
    """``observed_columns_from_content`` — derive column names from inline source
    content, used to backfill observed_columns when a chat-resolved source left
    them empty (the data is the authority, not the LLM's claim)."""

    def test_json_url_array_yields_url_column(self) -> None:
        from elspeth.web.composer.source_inspection import observed_columns_from_content

        content = b'[{"url": "https://example/a"}, {"url": "https://example/b"}]'
        cols = observed_columns_from_content(content=content, filename="urls.json", mime_type="application/json")
        assert cols == ("url",)

    def test_csv_header_yields_columns(self) -> None:
        from elspeth.web.composer.source_inspection import observed_columns_from_content

        content = b"name,score\nada,42\n"
        cols = observed_columns_from_content(content=content, filename="data.csv", mime_type="text/csv")
        assert cols == ("name", "score")

    def test_no_detectable_columns_yields_empty_tuple(self) -> None:
        from elspeth.web.composer.source_inspection import observed_columns_from_content

        content = b"just some prose with no columns or headers"
        cols = observed_columns_from_content(content=content, filename="note.txt", mime_type="text/plain")
        assert cols == ()


class TestRiskChecksCompareInRuntimeNameSpace:
    """The preview hazard gates must compare in the SAME name space the runtime
    uses (elspeth-3664e213c4): resolved observed headers against declared names,
    exactly. The runtime never case-folds — a declared 'TicketID' can never
    match a row keyed 'ticketid' — so a case-folding preview comparison is
    blind to the one hazard these gates exist to flag.
    """

    def _mixed_case_facts(self) -> SourceInspectionFacts:
        body = b"TicketID,CustomerName,Priority,Summary\nT-1,Alice,high,Broken\n"
        return inspect_blob_content(content=body, filename="tickets.csv", mime_type="text/csv")

    def test_required_mismatch_flags_mixed_case_declared_fields(self) -> None:
        facts = self._mixed_case_facts()
        declared = _fields("TicketID: str", "CustomerName: str", "Priority: str", "Summary: str")

        assert derive_required_header_mismatch_risk(facts, declared) == (
            "TicketID",
            "CustomerName",
            "Priority",
            "Summary",
        )

    def test_extra_column_flags_headers_unmatched_by_mixed_case_declared_fields(self) -> None:
        facts = self._mixed_case_facts()
        declared = _fields("TicketID: str", "CustomerName: str", "Priority: str", "Summary: str")

        assert derive_extra_column_risk(facts, declared) == (
            "ticketid",
            "customername",
            "priority",
            "summary",
        )

    def _mixed_case_json_facts(self) -> SourceInspectionFacts:
        body = b'[{"TicketID": "T-1", "CustomerName": "Alice"}]'
        return inspect_blob_content(content=body, filename="tickets.json", mime_type="application/json")

    def test_json_extra_column_resolves_keys_like_the_runtime(self) -> None:
        """JSON object keys are normalized at the source boundary exactly like
        CSV headers, so declared normalized names must match — comparing the
        RAW keys against declared names would falsely flag a pipeline the
        runtime accepts (json source resolves TicketID -> ticketid)."""
        facts = self._mixed_case_json_facts()
        assert facts.source_kind == "json"
        declared = _fields("ticketid: str", "customername: str")

        assert derive_extra_column_risk(facts, declared) == ()

    def test_json_extra_column_flags_undeclared_key_in_resolved_form(self) -> None:
        facts = self._mixed_case_json_facts()
        declared = _fields("ticketid: str")

        assert derive_extra_column_risk(facts, declared) == ("customername",)

    def test_json_required_mismatch_resolves_keys_like_the_runtime(self) -> None:
        facts = self._mixed_case_json_facts()
        declared = _fields("ticketid: str", "customername: str")

        assert derive_required_header_mismatch_risk(facts, declared) == ()


@pytest.mark.parametrize("kind", ["csv", "jsonl", "json", "text", "unknown"])
def test_reconstructs_each_persisted_kind_and_inferred_type(kind: str) -> None:
    raw = facts_to_dict(inspect_blob_content(content=b"header\nvalue\n", filename="data.csv", mime_type="text/csv"))
    inferred = {"count": "int", "amount": "float", "active": "bool", "name": "str", "missing": "null"}
    restored = facts_from_dict({**raw, "source_kind": kind, "inferred_types": inferred})
    assert restored.source_kind == kind
    assert restored.inferred_types == inferred


@pytest.mark.parametrize("bad", [{"source_kind": "unlisted"}, {"inferred_types": {"header": "unlisted"}}])
def test_refuses_unlisted_kind_or_inferred_type(bad) -> None:
    raw = facts_to_dict(inspect_blob_content(content=b"header\nvalue\n", filename="data.csv", mime_type="text/csv"))
    with pytest.raises(InvariantError, match="malformed record"):
        facts_from_dict({**raw, **bad})
