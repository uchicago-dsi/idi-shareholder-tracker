"""Checks a pipeline release CSV, per source, before it is loaded into prod.

Read-only dry-run helper for PENSION_FUND_REFRESH.md § 4.5 and § 5c step 5.
Reads a `data/output/shareholder_tracker_release_*.csv` (pipe-delimited,
`NULL` for nulls, quoted fields may contain `|`) with DuckDB and prints one
row per `source` with the numbers the runbook asks a human to check against
§ 6c and § 5a, followed by warnings. Nothing is written and no database is
touched.

Usage:

    python manual/validate_release.py data/output/shareholder_tracker_release_YYYYMMDD.csv
    python manual/validate_release.py data/output/shareholder_tracker_release_YYYYMMDD.csv \
        --targets manual/validation_targets_2026-11.csv

Per source the table shows: row count; distinct `investor_name` count (and
the names when there are 2-5 of them); min/max `document_report_date`;
SUM(`security_market_value_amount_usd`) in billions; null-USD, null/blank-ISIN,
null-url and null-`issuer_country_code` counts; populated
`stock_percent_ownership` count; distinct `investor_abbreviation`,
`security_market_value_currency_code` and `security_market_value_multiplier`
values. A value of `(blank)` in a distinct-values cell means NULL or ''.

`--targets` takes a CSV with columns
`group,source,expected_rows,expected_usd_bn,expected_currency,expected_report_date`
(see `manual/validation_targets_2026-11.csv`, populated from § 6c and § 5a;
build a new `validation_targets_<YYYY-MM>.csv` for each refresh). `group` is
`nbim` or `pension` and says which load the target belongs to. The table gains
`exp_rows`, `exp_usd_bn`, `usd_diff` and `flag` columns: PASS when the USD
total is within the tolerance (default ±6 %, `--tolerance` to change) of
`expected_usd_bn`, WARN otherwise, `n/a` when the target has no USD figure
(AMF, AP4, KPA). Row counts are shown for comparison only; the merge
legitimately collapses duplicate securities, so they are not flagged.

Warnings, printed after the table (any warning → exit 1):
- the file has no data rows;
- a blank `source`; a non-SEC source with more than one `investor_name`;
- any `P2` abbreviation; a multiplier outside x1/x100/x1_000/x1_000_000;
- rows with a blank `issuer_name`; USD values that do not parse as numbers;
- `stock_percent_ownership` / `stock_percent_voting_power` values outside
  0-100 (a /100 or x100 formatting error in a sheet);
and, when `--targets` is given:
- a USD total outside the tolerance; a source whose currencies or report date
  differ from the target's (blank currency is allowed where the target has
  one, for rows without a value);
- a non-SEC source in the file that has no target (a renamed or unexpected
  source — exactly what turns into duplicate rows under a per-source load);
- a target whose `group` is present in the file but whose source is missing
  (a fund that silently dropped out of the load). Targets from a group that
  is entirely absent are only noted, because the NBIM and workbook loads are
  run and checked separately.
Exits 0 when there are no warnings, 1 when there is at least one, 2 on bad
input.
"""

# Standard library imports
import argparse
import csv
import sys
import time
from pathlib import Path

# Third-party imports
import duckdb

# DuckDB read_csv options: the release files only parse with these (the
# sniffer misses the quote character, and issuer names contain `|`)
READ_CSV_OPTIONS = (
    "delim='|', quote='\"', escape='\"', header=true, nullstr='NULL', "
    "all_varchar=true, strict_mode=false"
)

# Columns the checks read; the file may hold more
REQUIRED_COLUMNS = [
    "source",
    "document_report_date",
    "investor_name",
    "investor_abbreviation",
    "issuer_name",
    "issuer_country_code",
    "security_market_value_currency_code",
    "security_market_value_multiplier",
    "security_market_value_amount_usd",
    "security_isin",
    "stock_percent_ownership",
    "stock_percent_voting_power",
    "url",
]

TARGET_COLUMNS = [
    "group",
    "source",
    "expected_rows",
    "expected_usd_bn",
    "expected_currency",
    "expected_report_date",
]
VALID_MULTIPLIERS = {"x1", "x100", "x1_000", "x1_000_000"}
DEFAULT_TOLERANCE_PCT = 6.0
BLANK = "(blank)"
MAX_NAMES_SHOWN = 5

# One pass over the file; every number below comes out of this query.
# `nullif(x, '')` treats '' like NULL, so "null" counts cover both.
SUMMARY_QUERY = f"""
SELECT
    coalesce(nullif(source, ''), '{BLANK}') AS source,
    COUNT(*) AS n_rows,
    list_sort(list(DISTINCT coalesce(nullif(investor_name, ''), '{BLANK}')))
        AS investor_names,
    MIN(nullif(document_report_date, '')) AS min_report_date,
    MAX(nullif(document_report_date, '')) AS max_report_date,
    SUM(TRY_CAST(security_market_value_amount_usd AS DOUBLE)) / 1e9 AS usd_bn,
    COUNT(*) FILTER (WHERE nullif(security_market_value_amount_usd, '') IS NULL)
        AS null_usd,
    COUNT(*) FILTER (
        WHERE nullif(security_market_value_amount_usd, '') IS NOT NULL
          AND TRY_CAST(security_market_value_amount_usd AS DOUBLE) IS NULL
    ) AS unparseable_usd,
    COUNT(*) FILTER (WHERE nullif(trim(security_isin), '') IS NULL) AS null_isin,
    COUNT(*) FILTER (WHERE nullif(stock_percent_ownership, '') IS NOT NULL)
        AS pct_ownership,
    COUNT(*) FILTER (
        WHERE TRY_CAST(stock_percent_ownership AS DOUBLE) NOT BETWEEN 0 AND 100
           OR TRY_CAST(stock_percent_voting_power AS DOUBLE) NOT BETWEEN 0 AND 100
    ) AS pct_out_of_range,
    list_sort(list(DISTINCT coalesce(nullif(investor_abbreviation, ''), '{BLANK}')))
        AS abbreviations,
    list_sort(list(DISTINCT coalesce(
        nullif(security_market_value_currency_code, ''), '{BLANK}')))
        AS currencies,
    list_sort(list(DISTINCT coalesce(
        nullif(security_market_value_multiplier, ''), '{BLANK}')))
        AS multipliers,
    COUNT(*) FILTER (WHERE nullif(url, '') IS NULL) AS null_url,
    COUNT(*) FILTER (WHERE nullif(issuer_country_code, '') IS NULL)
        AS null_issuer_country_code,
    COUNT(*) FILTER (WHERE nullif(trim(issuer_name), '') IS NULL) AS blank_issuer
FROM release
GROUP BY 1
ORDER BY n_rows DESC
"""


def _read_targets(fpath: Path) -> dict[str, dict]:
    """Reads the optional targets CSV.

    Args:
        fpath: The path to a CSV with the `TARGET_COLUMNS` header. Every
            expected value may be blank; `group` and `source` may not.

    Returns:
        A dict of source string to a dict with keys `group`, `rows`, `usd_bn`,
            `currency`, `report_date` (blank expectations are `None`).
    """
    targets: dict[str, dict] = {}
    with open(fpath, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != TARGET_COLUMNS:
            raise ValueError(
                f"Targets header must be {','.join(TARGET_COLUMNS)}; "
                f"found {reader.fieldnames}."
            )
        for lineno, row in enumerate(reader, start=2):
            source = (row["source"] or "").strip()
            if not source:
                raise ValueError(f"{fpath}:{lineno}: blank source.")
            if source in targets:
                raise ValueError(f"{fpath}:{lineno}: duplicate source {source!r}.")
            group = (row["group"] or "").strip().lower()
            if not group:
                raise ValueError(f"{fpath}:{lineno}: blank group for {source!r}.")
            rows_str = (row["expected_rows"] or "").strip().replace(",", "")
            usd_str = (row["expected_usd_bn"] or "").strip().replace(",", "")
            currency = (row["expected_currency"] or "").strip().upper()
            report_date = (row["expected_report_date"] or "").strip()
            targets[source] = {
                "group": group,
                "rows": int(rows_str) if rows_str else None,
                "usd_bn": float(usd_str) if usd_str else None,
                "currency": currency or None,
                "report_date": report_date or None,
            }
    return targets


def _summarize(csv_fpath: Path) -> list[dict]:
    """Runs the per-source summary query over the release CSV.

    Args:
        csv_fpath: The path to the release CSV.

    Returns:
        One dict per source, keyed by the summary query's column names.
    """
    con = duckdb.connect()
    con.execute(
        f"CREATE VIEW release AS SELECT * FROM read_csv("
        f"'{csv_fpath.as_posix()}', {READ_CSV_OPTIONS})"
    )
    columns = [row[0] for row in con.execute("DESCRIBE release").fetchall()]
    missing = [col for col in REQUIRED_COLUMNS if col not in columns]
    if missing:
        raise ValueError(
            f"CSV is missing release column(s) {missing}; found {columns}."
        )
    result = con.execute(SUMMARY_QUERY)
    names = [desc[0] for desc in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


def _fmt_list(values: list[str]) -> str:
    """Joins distinct values for a table cell."""
    return ", ".join(values)


def _fmt_names(names: list[str]) -> str:
    """Shows the investor-name count, plus the names when there are a few."""
    if 2 <= len(names) <= MAX_NAMES_SHOWN:
        return f"{len(names)}: {'; '.join(names)}"
    return f"{len(names):,}"


def _fmt_dates(min_date: str | None, max_date: str | None) -> str:
    """Shows one date when min and max agree, otherwise a range."""
    if min_date is None and max_date is None:
        return BLANK
    if min_date == max_date:
        return str(min_date)
    return f"{min_date}..{max_date}"


def _fmt_usd(usd_bn: float | None) -> str:
    """Formats a USD total in billions."""
    return "-" if usd_bn is None else f"{usd_bn:,.1f}"


def _print_table(header: list[str], rows: list[list[str]], numeric: set[str]) -> None:
    """Prints a fixed-width text table.

    Args:
        header: The column labels.

        rows: One list of cell strings per row.

        numeric: The labels of right-aligned columns.

    Returns:
        `None`
    """
    widths = [
        max(len(header[i]), *(len(row[i]) for row in rows)) if rows else len(header[i])
        for i in range(len(header))
    ]

    def fmt(cells: list[str]) -> str:
        return "  ".join(
            cell.rjust(widths[i]) if header[i] in numeric else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        ).rstrip()

    print(fmt(header))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print(fmt(row))


def main() -> int:
    """Summarizes a release CSV per source and reports warnings.

    Args:
        `None`

    Returns:
        The process exit code: 0 clean, 1 if any warning, 2 on bad input.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Prints per-source dry-run numbers for a release CSV (rows, USD "
            "total, null counts, distinct abbreviations/currencies/"
            "multipliers) and warns on the conditions listed in "
            "PENSION_FUND_REFRESH.md § 4.5. Exits 1 if any warning."
        )
    )
    parser.add_argument(
        "csv", type=Path, help="Pipe-delimited release CSV written by main.py."
    )
    parser.add_argument(
        "--targets",
        type=Path,
        help=(
            "CSV with columns " + ",".join(TARGET_COLUMNS) + "; adds expected "
            "columns, a PASS/WARN flag on USD, and currency/report-date/"
            "missing-source checks."
        ),
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=DEFAULT_TOLERANCE_PCT,
        metavar="PCT",
        help=(
            "Allowed deviation of a source's USD total from its target, in "
            f"percent (default {DEFAULT_TOLERANCE_PCT:g})."
        ),
    )
    args = parser.parse_args()
    tolerance = args.tolerance

    if not args.csv.is_file():
        parser.error(f"{args.csv} is not a file.")
    try:
        targets = _read_targets(args.targets) if args.targets else {}
        started = time.monotonic()
        summary = _summarize(args.csv)
    except (ValueError, OSError, duckdb.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    total_rows = sum(row["n_rows"] for row in summary)
    print(
        f"{args.csv}: {total_rows:,} rows, {len(summary)} sources "
        f"({time.monotonic() - started:.0f}s)"
    )
    print()

    warnings: list[str] = []
    if total_rows == 0:
        warnings.append("The file has no data rows.")

    # Build the table
    header = [
        "source", "rows", "inv_names", "report_date", "usd_bn", "null_usd",
        "null_isin", "pct_own", "abbrev", "ccy", "mult", "null_url", "null_cc",
    ]
    numeric = {
        "rows", "usd_bn", "null_usd", "null_isin", "pct_own", "null_url",
        "null_cc", "exp_rows", "exp_usd_bn", "usd_diff",
    }
    if targets:
        header += ["exp_rows", "exp_usd_bn", "usd_diff", "flag"]

    table: list[list[str]] = []
    for row in summary:
        source = row["source"]
        is_sec = source.startswith("U.S.")
        cells = [
            source,
            f"{row['n_rows']:,}",
            _fmt_names(row["investor_names"]),
            _fmt_dates(row["min_report_date"], row["max_report_date"]),
            _fmt_usd(row["usd_bn"]),
            f"{row['null_usd']:,}",
            f"{row['null_isin']:,}",
            f"{row['pct_ownership']:,}",
            _fmt_list(row["abbreviations"]),
            _fmt_list(row["currencies"]),
            _fmt_list(row["multipliers"]),
            f"{row['null_url']:,}",
            f"{row['null_issuer_country_code']:,}",
        ]

        # Warnings that do not need targets
        if source == BLANK:
            warnings.append(f"{row['n_rows']:,} rows have a blank source.")
        if not is_sec and len(row["investor_names"]) > 1:
            warnings.append(
                f"{source}: {len(row['investor_names'])} investor_name spellings: "
                f"{'; '.join(row['investor_names'])}."
            )
        if "P2" in row["abbreviations"]:
            warnings.append(
                f"{source}: abbreviation P2 present "
                f"(abbreviations: {_fmt_list(row['abbreviations'])})."
            )
        bad_multipliers = [m for m in row["multipliers"] if m not in VALID_MULTIPLIERS]
        if bad_multipliers:
            warnings.append(
                f"{source}: multiplier not in "
                f"{'/'.join(sorted(VALID_MULTIPLIERS))}: {_fmt_list(bad_multipliers)}."
            )
        if row["blank_issuer"]:
            warnings.append(f"{source}: {row['blank_issuer']:,} rows have a blank issuer_name.")
        if row["unparseable_usd"]:
            warnings.append(
                f"{source}: {row['unparseable_usd']:,} security_market_value_amount_usd "
                f"values are not numeric (excluded from usd_bn)."
            )
        if row["pct_out_of_range"]:
            warnings.append(
                f"{source}: {row['pct_out_of_range']:,} rows have a percent "
                f"ownership/voting value outside 0-100."
            )

        # Target comparison
        if targets:
            target = targets.get(source)
            if target is None:
                cells += ["", "", "", "WARN" if not is_sec else ""]
                if not is_sec and source != BLANK:
                    warnings.append(
                        f"{source}: not in the targets file (renamed, new, or "
                        f"unexpected source)."
                    )
            else:
                expected_rows = target["rows"]
                expected_usd_bn = target["usd_bn"]
                exp_rows = "" if expected_rows is None else f"{expected_rows:,}"
                flag = "PASS"
                if expected_usd_bn is None:
                    cells += [exp_rows, "-", "", "n/a"]
                    flag = "n/a"
                elif row["usd_bn"] is None or row["usd_bn"] == 0:
                    cells += [exp_rows, _fmt_usd(expected_usd_bn), "", "WARN"]
                    warnings.append(
                        f"{source}: no USD values, expected "
                        f"{expected_usd_bn:,.1f} bn."
                    )
                    flag = "WARN"
                else:
                    diff_pct = (row["usd_bn"] - expected_usd_bn) / expected_usd_bn * 100
                    flag = "PASS" if abs(diff_pct) <= tolerance else "WARN"
                    cells += [exp_rows, _fmt_usd(expected_usd_bn), f"{diff_pct:+.1f}%", flag]
                    if flag == "WARN":
                        warnings.append(
                            f"{source}: USD total {row['usd_bn']:,.1f} bn is "
                            f"{diff_pct:+.1f}% from the target "
                            f"{expected_usd_bn:,.1f} bn (tolerance ±{tolerance:g}%)."
                        )
                # Currency: every non-blank currency must equal the target's
                if target["currency"]:
                    found = [c for c in row["currencies"] if c != BLANK]
                    if found != [target["currency"]]:
                        warnings.append(
                            f"{source}: currency {_fmt_list(row['currencies'])} "
                            f"differs from the expected {target['currency']}."
                        )
                # Report date: one date per source, equal to the target's
                if target["report_date"]:
                    dates = {row["min_report_date"], row["max_report_date"]}
                    if dates != {target["report_date"]}:
                        warnings.append(
                            f"{source}: report date "
                            f"{_fmt_dates(row['min_report_date'], row['max_report_date'])} "
                            f"differs from the expected {target['report_date']}."
                        )
        table.append(cells)

    _print_table(header, table, numeric)

    # Targets for sources that are not in this file. A missing source whose
    # group (nbim/pension) *is* in the file means a fund dropped out of the
    # load: warn. A whole group being absent is expected, because the NBIM
    # and workbook loads are run and checked separately: note only.
    if targets:
        in_file = {row["source"] for row in summary}
        groups_in_file = {
            targets[source]["group"] for source in in_file if source in targets
        }
        absent = [source for source in targets if source not in in_file]
        missing = [s for s in absent if targets[s]["group"] in groups_in_file]
        noted = [s for s in absent if targets[s]["group"] not in groups_in_file]
        for source in missing:
            warnings.append(
                f"{source}: expected in this file (group "
                f"{targets[source]['group']!r}) but absent."
            )
        if noted:
            print()
            print(
                f"Note: {len(noted)} target source(s) from other load groups "
                f"not in this file: {'; '.join(noted)}."
            )

    print()
    if warnings:
        print(f"{len(warnings)} WARNING(S):")
        for warning in warnings:
            print(f"  WARN  {warning}")
        return 1
    print("No warnings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
