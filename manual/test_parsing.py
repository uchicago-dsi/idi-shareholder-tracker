"""Unit tests for the sheet-parsing helpers in `main.py`.

Run from the repository root (needs pandas and numpy, no pytest required):

    python manual/test_parsing.py

or, with pytest installed:

    python -m pytest manual/test_parsing.py -q

The cases below include the inputs that misparsed in the first version of the
2026 workbook parser (`0,125 %` read as 125; `2026-02-01 00:00:00` read as
2 January), so a regression in either helper fails loudly here rather than
on the website.
"""

# Standard library imports
import math
import sys
from pathlib import Path

# Make `main.py` importable whether this runs from the repo root or manual/
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Third-party imports
import pandas as pd  # noqa: E402

# Local imports
from main import (  # noqa: E402
    ISIN_PATTERN,
    _canonical_multiplier,
    _parse_number,
    _parse_report_date,
)


def _is_nan(value: float) -> bool:
    return isinstance(value, float) and math.isnan(value)


def test_parse_number_grouping_and_decimals() -> None:
    cases = {
        "1 146 640": 1_146_640.0,  # space-grouped (AP2 amounts, AP4 shares)
        "44 885713": 44_885_713.0,  # stray internal space (Sampension)
        "1,146,640": 1_146_640.0,  # US thousands
        "6.111.849,14": 6_111_849.14,  # European thousands + decimal
        "1.234,56": 1_234.56,
        "0,04": 0.04,  # comma decimal, no grouping
        "1,5": 1.5,
        "0.0474": 0.0474,
        "12345": 12345.0,
        "-7,25": -7.25,
    }
    for raw, expected in cases.items():
        assert abs(_parse_number(raw) - expected) < 1e-9, (raw, _parse_number(raw))


def test_parse_number_percent_cells_treat_comma_as_decimal() -> None:
    cases = {
        "0,04 %": 0.04,  # PKA format
        "0,125 %": 0.125,  # three decimals must NOT become 125
        "6,15 %": 6.15,
        "12.5%": 12.5,
        "1.43%": 1.43,  # nbim.no format
        "1,234.5%": 1234.5,
    }
    for raw, expected in cases.items():
        assert abs(_parse_number(raw) - expected) < 1e-9, (raw, _parse_number(raw))


def test_parse_number_passthrough_and_nan() -> None:
    assert _parse_number(42) == 42.0
    assert _parse_number(4.2) == 4.2
    assert _is_nan(_parse_number(None))
    assert _is_nan(_parse_number(float("nan")))
    assert _is_nan(_parse_number("abc"))
    assert _is_nan(_parse_number(""))


def test_parse_report_date_iso_forms() -> None:
    assert _parse_report_date("2025-12-31") == "2025-12-31"
    assert _parse_report_date("2026-02-01 00:00:00") == "2026-02-01"  # not Jan 2
    assert _parse_report_date("2026-02-01T00:00:00") == "2026-02-01"
    assert _parse_report_date(pd.Timestamp("2025-09-30")) == "2025-09-30"


def test_parse_report_date_day_first_fallback_only_for_non_iso() -> None:
    assert _parse_report_date("31-12-2025") == "2025-12-31"  # Danica
    assert _parse_report_date("01-02-2026") == "2026-02-01"  # day first


def test_parse_report_date_rejects_invalid() -> None:
    for raw in ("2025-13-01", "2026-02-30", "garbage"):
        try:
            _parse_report_date(raw)
        except ValueError:
            continue
        raise AssertionError(f"{raw!r} should have raised")
    assert _parse_report_date(None) == ""
    assert _parse_report_date("") == ""


def test_canonical_multiplier() -> None:
    assert _canonical_multiplier("x1_00", "x1") == "x100"  # bpfBOUW typo
    assert _canonical_multiplier("x100", "x1") == "x100"
    assert _canonical_multiplier("x1_000", "x1") == "x1_000"
    assert _canonical_multiplier("X1000", "x1") == "x1_000"
    assert _canonical_multiplier("x1_000_000", "x1") == "x1_000_000"
    assert _canonical_multiplier(None, "x1_000") == "x1_000"  # fund default
    assert _canonical_multiplier("", "x1") == "x1"
    try:
        _canonical_multiplier("x10", "x1")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown multiplier should raise")


def test_isin_pattern() -> None:
    import re

    assert re.match(ISIN_PATTERN, "US67066G1040")
    assert re.match(ISIN_PATTERN, "SE0000108656")
    assert not re.match(ISIN_PATTERN, "CONTRA")  # LACERA name fragment
    assert not re.match(ISIN_PATTERN, "US00724F 1012")  # embedded space
    assert not re.match(ISIN_PATTERN, "CH0011075394NOVARTIS")  # glued text


if __name__ == "__main__":
    tests = [obj for name, obj in globals().items() if name.startswith("test_")]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"{len(tests)} tests passed")
