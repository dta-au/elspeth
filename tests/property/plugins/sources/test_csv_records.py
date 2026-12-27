"""Differential coverage for the sources' strict, double-quoted CSV dialect."""

import csv
import io

import pytest
from hypothesis import given
from hypothesis import strategies as st

from elspeth.plugins.sources._csv_records import CSVRecordReader


@given(
    text=st.text('a,b|"\r\n\t é', max_size=200),
    delimiter=st.sampled_from([",", "|", "\t"]),
    piece_size=st.integers(min_value=1, max_value=9),
)
def test_strict_records_match_stdlib(text: str, delimiter: str, piece_size: int) -> None:
    stream = io.StringIO(text, newline="")
    reference = csv.reader(stream, delimiter=delimiter, strict=True)
    pieces = (text[start : start + piece_size] for start in range(0, len(text), piece_size))
    reader = CSVRecordReader(pieces, delimiter=delimiter)
    while True:
        try:
            expected = next(reference, None)
        except csv.Error:
            with pytest.raises(csv.Error):
                next(reader)
            assert reader.line_num == reference.line_num
            return
        assert next(reader, None) == expected
        assert reader.line_num == reference.line_num
        if expected is None:
            return
