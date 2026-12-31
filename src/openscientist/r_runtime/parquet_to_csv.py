"""Write a Parquet table as a CSV file R reads back without guessing types.

Debian packages no Parquet reader for R. Prints the column types in readr's
one-letter codes, the factor levels and the text that marks a missing value.
"""

import json
import sys

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
import pyarrow.csv  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]

MISSING = "\\N"
# R has no 64-bit integer, and a double holds every integer only up to here.
LARGEST_EXACT_INTEGER = 2**53


def column_type(column: pa.ChunkedArray) -> str:
    """The readr type code that keeps the column's values."""
    kind = column.type
    if pa.types.is_boolean(kind):
        return "l"
    if pa.types.is_integer(kind):
        bounds = pc.min_max(column).as_py()
        largest = max(abs(bounds["min"] or 0), abs(bounds["max"] or 0))
        return "d" if largest <= LARGEST_EXACT_INTEGER else "c"
    if pa.types.is_floating(kind) or pa.types.is_decimal(kind):
        return "d"
    if pa.types.is_date(kind):
        return "D"
    if pa.types.is_timestamp(kind):
        return "T"
    return "c"


def as_text(column: pa.ChunkedArray) -> pa.ChunkedArray:
    if pa.types.is_nested(column.type):
        values = (None if value is None else json.dumps(value, default=str) for value in column)
        return pa.chunked_array([pa.array(values, pa.string())])
    return column.cast(pa.string())


def main(source: str, target: str) -> None:
    table = pq.read_table(source)
    types: list[str] = []
    levels: dict[str, list[str]] = {}
    columns: list[pa.ChunkedArray] = []
    for name, column in zip(table.column_names, table.columns, strict=True):
        if pa.types.is_dictionary(column.type):
            column = column.unify_dictionaries()
            if column.num_chunks:
                levels[name] = column.chunk(0).dictionary.cast(pa.string()).to_pylist()
            column = column.cast(pa.string())
        types.append(column_type(column))
        columns.append(as_text(column).fill_null(MISSING))
    pyarrow.csv.write_csv(pa.table(columns, names=table.column_names), target)
    json.dump({"types": "".join(types), "levels": levels, "missing": MISSING}, sys.stdout)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
