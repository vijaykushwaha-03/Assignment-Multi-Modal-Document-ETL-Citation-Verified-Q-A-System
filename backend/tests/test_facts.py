"""Units, periods and numbers. These rules decide whether a figure is right or a thousand times wrong."""

from datetime import date
from decimal import Decimal

import pytest
from app.ingest.metrics import metric_key
from app.ingest.structure import parse_number, period_of, unit_and_scale

APPLE = "(In millions, except number of shares which are reflected in thousands and per share amounts)"
AMD = "(In millions, except per share amounts)"


@pytest.mark.parametrize("raw, value, percent", [
    ("$26,251", "26251", False), ("(1,511)", "-1511", False), ("$(3)", "-3", False), ("—", "0", False), ("$—", "0", False),
    ("36.3%", "36.3", True), ("(2.5)%", "-2.5", True), ("— %", "0", True), ("$6.11", "6.11", False), (".5", "0.5", False), ("-12", "-12", False),
])
def test_numbers(raw, value, percent):
    assert parse_number(raw) == (Decimal(value), percent)


@pytest.mark.parametrize("raw", ["NM", "3 years", "4re4", "", "1.2.3", "Note 5"])
def test_text_is_not_a_number(raw):
    assert parse_number(raw) is None


@pytest.mark.parametrize("path, head, note, raw, expected", [
    (["Research and development"], ["2022"], APPLE, "26,251", ("USD", 10**6)),
    (["Research and development"], ["2022", AMD], AMD, "5,005", ("USD", 10**6)),
    (["Earnings per share:", "Diluted"], ["2022"], APPLE, "$6.11", ("USD/share", 1)),
    (["Shares used in computing earnings per share:", "Diluted"], ["2022"], APPLE, "16,325,819", ("shares", 1000)),
    (["Shares used in per share calculation", "Basic"], ["2022", AMD], AMD, "1,561", ("shares", 10**6)),
    (["Weighted-average shares outstanding"], ["2022"], APPLE, "16,325,819", ("shares", 1000)),
    (["Percentage of total net sales"], ["2022"], "(dollars in millions)", "7%", ("percent", 1)),
    (["Balance"], ["Number of RSUs (in thousands)"], None, "326,068", ("shares", 1000)),
    (["Employees"], ["2022"], None, "164,000", ("number", 1)),
])
def test_units(path, head, note, raw, expected):
    assert unit_and_scale(path, head, note, raw, "$" in raw) == (expected[0], Decimal(expected[1]))


def test_periods():
    assert period_of(["Years ended", "September 24,", "2022"], None) == ("September 24, 2022", 2022, date(2022, 9, 24), "year")
    assert period_of(["Three Months Ended", "2021"], None)[3] == "quarter"
    assert period_of(["Amount"], "December 31, 2022")[1] == 2022  # one date in the title
    assert period_of(["Amount"], "2022 and 2021 results") is None  # two years: never guess
    assert period_of(["2022 vs. 2021 % Change"], None) is None
    assert period_of(["Change"], "Results for 2022") is None


def test_metric_names():
    assert metric_key(["Operating expenses:", "Research & development (1)"], "USD") == "r_and_d"
    assert metric_key(["Research and development"], "percent") is None  # a share of sales is not the amount
    assert metric_key(["Earnings per share:", "Diluted"], "USD/share") == "eps_diluted"
    assert metric_key(["Continuing operations", "Diluted earnings per share"], "USD/share") is None
    assert metric_key(["Research and development, net of grants"], "USD") is None