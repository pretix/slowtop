import json
import re
from pathlib import Path

import pytest
import slowtop

# ---------------------------------------------------------------------------
# Number
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "asterisk", "expected"),
    [
        (123.4, False, "123"),
        (123.5, False, "124"),
        (1234, False, "1234"),
        (123.4, True, "123*"),
        (-12.6, False, "-13"),
    ],
)
def test_number(value, asterisk, expected):
    assert slowtop.Number(value, add_asterisk=asterisk).plain == expected


# ---------------------------------------------------------------------------
# OSC 52 clipboard
# ---------------------------------------------------------------------------


def test_osc52_copy():
    class Driver:
        def __init__(self):
            self.output = ""
            self.flushed = False

        def write(self, text):
            self.output += text

        def flush(self):
            self.flushed = True

    driver = Driver()
    slowtop.osc52_copy("SELECT 1;", driver)

    import base64

    encoded = base64.b64encode(b"SELECT 1;").decode("ascii")
    assert driver.output == f"\033]52;c;{encoded}\a"
    assert driver.flushed


def test_osc52_copy_unicode():
    class Driver:
        def __init__(self):
            self.output = ""

        def write(self, text):
            self.output += text

        def flush(self):
            pass

    driver = Driver()
    slowtop.osc52_copy("Grüße", driver)

    import base64

    expected = base64.b64encode("Grüße".encode()).decode()
    assert expected in driver.output


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "filter_str", "mode", "inverse", "expected"),
    [
        # Text: exact
        (slowtop.Text("SELECT 1"), "SELECT 1", "exact", False, True),
        (slowtop.Text("SELECT 1"), "SELECT", "exact", False, False),
        (slowtop.Text("SELECT 1"), "SELECT", "exact", True, True),
        # Text: substring
        (slowtop.Text("SELECT 1"), "SELECT", "substring", False, True),
        (slowtop.Text("SELECT 1"), "FROM", "substring", False, False),
        (slowtop.Text("SELECT 1"), "FROM", "substring", True, True),
        (slowtop.Text("SELECT 1"), "", "substring", False, True),
        # Text: regex
        (slowtop.Text("SELECT 123"), r"\d+", "regex", False, True),
        (slowtop.Text("SELECT 123"), r"FROM", "regex", False, False),
        (slowtop.Text("SELECT 123"), r"FROM", "regex", True, True),
        (slowtop.Text("SELECT 123"), r"^SELECT", "regex", False, True),
        (slowtop.Text("SELECT 123"), r"select", "regex", False, False),
        # Number: equal
        (slowtop.Number(123), "123", "equal", False, True),
        (slowtop.Number(123), "123.0", "equal", False, True),
        (slowtop.Number(123), "124", "equal", False, False),
        (slowtop.Number(123), "124", "equal", True, True),
        # Number: smaller
        (slowtop.Number(123), "124", "smaller", False, True),
        (slowtop.Number(123), "123", "smaller", False, False),
        (slowtop.Number(123), "122", "smaller", False, False),
        # Number: greater
        (slowtop.Number(123), "122", "greater", False, True),
        (slowtop.Number(123), "123", "greater", False, False),
        (slowtop.Number(123), "124", "greater", False, False),
        # Number: inverse
        (slowtop.Number(123), "120", "greater", True, False),
        (slowtop.Number(123), "125", "greater", True, True),
        # Number: string fallback
        (slowtop.Number(123), "123a", "equal", False, False),
        (slowtop.Number(123), "123a", "greater", False, False),
    ],
)
def test_matches_filter(content, filter_str, mode, inverse, expected):
    assert slowtop.matches_filter(content, filter_str, mode, inverse) is expected


def test_matches_filter_invalid_text_mode():
    with pytest.raises(ValueError, match="Invalid filter_mode for Text type"):
        slowtop.matches_filter(slowtop.Text("abc"), "abc", "equal", False)


def test_matches_filter_invalid_number_mode():
    with pytest.raises(ValueError, match="Invalid filter_mode for Number type"):
        slowtop.matches_filter(slowtop.Number(123), "123", "exact", False)


def test_matches_filter_invalid_regex():
    with pytest.raises(re.error):
        slowtop.matches_filter(slowtop.Text("abc"), "[", "regex", False)


@pytest.mark.parametrize("value", ["abc", 123, None, object()])
def test_matches_filter_invalid_cell_content(value):
    with pytest.raises(AssertionError, match="cell_content must be Text or Number"):
        slowtop.matches_filter(value, "abc", "exact", False)


def test_matches_filter_inf_number():
    number = slowtop.Number(float("inf"))

    assert slowtop.matches_filter(number, "100", "greater", False)
    assert slowtop.matches_filter(number, "100", "smaller", True)


# ---------------------------------------------------------------------------
# String formatting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "max_length", "expected"),
    [
        ("short", 80, "short"),
        ("12345", 5, "12345"),
        ("123456", 5, "1234…"),
        ("123456", 1, "…"),
        ("123456", 0, "…"),
        ("first\nsecond", 80, "first second"),
    ],
)
def test_shorten_str(value, max_length, expected):
    assert slowtop.shorten_str(value, max_length) == expected


# ---------------------------------------------------------------------------
# SQL formatting
# ---------------------------------------------------------------------------


def test_format_sql():
    result = slowtop.format_sql("select * from users where id=1")
    assert "SELECT" in result
    assert "users" in result


def test_format_sql_invalid_sql():
    sql = "SELECT FROM WHERE"
    assert slowtop.format_sql(sql) == sql


def test_format_sql_too_long():
    sql = "x" * 100001
    assert sql[:100000] in slowtop.format_sql(sql)
    assert "WARNING" in slowtop.format_sql(sql)


def test_format_sql_preserves_comments():
    sql = "SELECT 1; -- important"
    assert "-- important" in slowtop.format_sql(sql)


def test_format_sql_inline():
    query = "select * from users where id=1"
    result = slowtop.format_sql_inline(query, max_length=20)
    assert "\n" not in result
    result = slowtop.format_sql_inline(query, max_length=20, fast_mode=True)
    assert "\n" not in result


# ---------------------------------------------------------------------------
# Runtime extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("duration: 123.456 ms", 123.456),
        ("duration: 0 ms", 0.0),
        ("duration: -1 ms", -1.0),
        ("duration: 123 ms  statement: SELECT 1", 123.0),
        ("duration: 123 ms\nstatement: SELECT 1", 123.0),
        ("LOG: duration: 123 ms", None),
        ("duration: invalid ms", None),
        ("duration:", None),
        ("", None),
    ],
)
def test_extract_runtime_ms(message, expected):
    assert slowtop.extract_runtime_ms(message) == expected


# ---------------------------------------------------------------------------
# Query extraction
# ---------------------------------------------------------------------------


def test_extract_query_statement():
    message = "duration: 123 ms  statement: SELECT * FROM\nusers\nWHERE id = 1;"
    assert slowtop.extract_query(message) == ("SELECT * FROM\nusers\nWHERE id = 1;")


def test_extract_query_auto_explain():
    message = (
        "duration: 123 ms  plan:\n"
        "Query Text: SELECT * FROM users;\n"
        "Seq Scan on users"
    )
    assert slowtop.extract_query(message) == "SELECT * FROM users;"


@pytest.mark.parametrize(
    "message",
    [
        "",
        "some unrelated log message",
        "duration: invalid",
        "duration: 123 ms  plan:",
    ],
)
def test_extract_query_no_query(message):
    assert slowtop.extract_query(message) == ""


# ---------------------------------------------------------------------------
# Plan extraction
# ---------------------------------------------------------------------------


def test_extract_plan():
    message = (
        "duration: 123 ms  plan:\n"
        "Query Text: SELECT * FROM users;\n"
        "Seq Scan on users"
    )
    assert slowtop.extract_plan(message) == "Seq Scan on users"


@pytest.mark.parametrize(
    "message",
    [
        "",
        "single line",
        "duration: 123 ms  statement: SELECT 1\nSELECT 1",
    ],
)
def test_extract_plan_empty(message):
    assert slowtop.extract_plan(message) == ""


# ---------------------------------------------------------------------------
# Regex extraction
# ---------------------------------------------------------------------------


def test_extract_regex():
    regex = re.compile(r"FROM\s+(\w+)")
    assert slowtop.extract_regex(regex, "SELECT * FROM users") == "users"


def test_extract_regex_multiple_groups():
    regex = re.compile(r"(SELECT)?\s*(FROM)\s+(\w+)")
    assert slowtop.extract_regex(regex, "FROM users") == "FROM"


def test_extract_regex_no_match():
    assert slowtop.extract_regex(re.compile(r"FROM (\w+)"), "SELECT 1") == "-"


def test_extract_regex_no_capture_group():
    assert slowtop.extract_regex(re.compile(r"SELECT"), "SELECT 1") == "-"


# ---------------------------------------------------------------------------
# Latest log file
# ---------------------------------------------------------------------------


def test_find_latest_log(tmp_path):
    old = tmp_path / "postgresql-old.json"
    new = tmp_path / "postgresql-new.json"
    unrelated = tmp_path / "other.json"

    old.touch()
    new.touch()
    unrelated.touch()

    import os

    os.utime(old, (100, 100))
    os.utime(new, (200, 200))

    assert slowtop.find_latest_log(tmp_path) == new


def test_find_latest_log_empty(tmp_path):
    with pytest.raises(FileNotFoundError):
        slowtop.find_latest_log(tmp_path)


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def test_aggregate_count():
    assert slowtop.aggregate({"a", "b", "c"}, "count") == 3


def test_aggregate_count_ignores_missing():
    assert slowtop.aggregate({"a", "-", "b"}, "count") == 2


def test_aggregate_sample():
    assert slowtop.aggregate({"a"}, "sample") == "a"


def test_aggregate_sample_empty():
    assert slowtop.aggregate(set(), "sample") == "-"


def test_aggregate_list():
    assert slowtop.aggregate({"c", "a", "b"}, "list") == "a, b, c"


def test_aggregate_invalid():
    with pytest.raises(ValueError, match="Unknown aggregation"):
        slowtop.aggregate(set(), "invalid")


# ---------------------------------------------------------------------------
# Query grouping
# ---------------------------------------------------------------------------


def make_query(
    query_id="1",
    sql="SELECT 1",
    runtime=100.0,
    plan="",
    extra_fields=None,
):
    return slowtop.SlowQuery(
        time="2026-01-01",
        runtime_ms=runtime,
        ps="SELECT",
        sql=sql,
        plan=plan,
        query_id=query_id,
        extra_fields=extra_fields or {},
    )


def test_group_queries_by_query_id():
    queries = [
        make_query(runtime=100),
        make_query(runtime=200),
        make_query(query_id="2", runtime=300),
    ]

    groups = slowtop.group_queries(queries)

    assert len(groups) == 2

    first = next(g for g in groups if g.query_id == "1")
    assert first.count == 2
    assert first.total_runtime_ms == 300
    assert first.avg_runtime_ms == 150
    assert first.max_runtime_ms == 200
    assert not first.includes_cancled


def test_group_queries_with_cancelled_query():
    queries = [
        make_query(runtime=100),
        make_query(runtime=float("inf")),
    ]

    group = slowtop.group_queries(queries)[0]

    assert group.count == 2
    assert group.total_runtime_ms == 100
    assert group.avg_runtime_ms == 100
    assert group.max_runtime_ms == 100
    assert group.includes_cancled


def test_group_queries_all_cancelled():
    queries = [
        make_query(runtime=float("inf")),
        make_query(runtime=float("inf")),
    ]

    group = slowtop.group_queries(queries)[0]

    assert group.count == 2
    assert group.total_runtime_ms == float("inf")
    assert group.avg_runtime_ms == float("inf")
    assert group.max_runtime_ms == float("inf")
    assert not group.includes_cancled


def test_group_queries_by_extra_field():
    queries = [
        make_query(query_id="1", runtime=100, extra_fields={"table": "users"}),
        make_query(query_id="2", runtime=200, extra_fields={"table": "users"}),
        make_query(query_id="3", runtime=300, extra_fields={"table": "orders"}),
    ]

    groups = slowtop.group_queries(
        queries,
        group_by="table",
        EXTRA_FIELDS=[{"key": "table", "aggregation": "count"}],
    )

    assert len(groups) == 2

    users = next(g for g in groups if g.extra_fields["table"] == "users")
    assert users.count == 2
    assert users.query_id == "2"
    assert users.total_runtime_ms == 300


def test_group_queries_extra_field_aggregation():
    queries = [
        make_query(extra_fields={"table": "users", "schema": "public"}),
        make_query(extra_fields={"table": "users", "schema": "private"}),
    ]

    groups = slowtop.group_queries(
        queries,
        EXTRA_FIELDS=[
            {"key": "table", "aggregation": "sample"},
            {"key": "schema", "aggregation": "list"},
        ],
    )

    assert groups[0].extra_fields["schema"] == "private, public"


def test_group_queries_empty():
    assert slowtop.group_queries([]) == []


# ---------------------------------------------------------------------------
# PostgreSQL log parsing
# ---------------------------------------------------------------------------


def write_jsonl(path: Path, entries):
    path.write_text(
        "\n".join(json.dumps(entry) for entry in entries),
        encoding="utf-8",
    )


def test_parse_log_file(tmp_path):
    path = tmp_path / "postgresql.json"

    write_jsonl(
        path,
        [
            {
                "timestamp": "2026-01-01",
                "ps": "SELECT",
                "query_id": 123,
                "message": ("duration: 123.456 ms  statement: " "SELECT * FROM users;"),
            }
        ],
    )

    queries = slowtop.parse_log_file(path, [])

    assert len(queries) == 1
    assert queries[0].time == "2026-01-01"
    assert queries[0].ps == "SELECT"
    assert queries[0].runtime_ms == 123.456
    assert queries[0].sql == "SELECT * FROM users;"
    assert queries[0].query_id == "123"


def test_parse_log_file_cancelled_query(tmp_path):
    path = tmp_path / "postgresql.json"

    write_jsonl(
        path,
        [
            {
                "timestamp": "2026-01-01",
                "statement": "SELECT pg_sleep(10)",
                "message": "canceling statement due to statement timeout",
            }
        ],
    )

    queries = slowtop.parse_log_file(path, [])

    assert len(queries) == 1
    assert queries[0].runtime_ms == float("inf")
    assert queries[0].sql == "SELECT pg_sleep(10)"
    assert queries[0].plan == ""


def test_parse_log_file_extra_fields(tmp_path):
    path = tmp_path / "postgresql.json"

    write_jsonl(
        path,
        [
            {
                "message": ("duration: 10 ms  statement: " "SELECT * FROM users;"),
            }
        ],
    )

    queries = slowtop.parse_log_file(
        path,
        [
            {
                "key": "table",
                "regex": r"FROM\s+(\w+)",
            }
        ],
    )

    assert queries[0].extra_fields == {"table": "users"}


def test_parse_log_file_ignores_invalid_lines(tmp_path):
    path = tmp_path / "postgresql.json"
    path.write_text(
        "\n".join(
            [
                "not json",
                json.dumps({"message": "unrelated log"}),
                json.dumps({"message": 123}),
                json.dumps({"message": "duration: invalid ms"}),
            ]
        ),
        encoding="utf-8",
    )

    assert slowtop.parse_log_file(path, []) == []


def test_parse_log_file_ignores_unrelated_messages(tmp_path):
    path = tmp_path / "postgresql.json"

    write_jsonl(
        path,
        [
            {"message": "LOG: database started"},
            {"message": "checkpoint complete"},
        ],
    )

    assert slowtop.parse_log_file(path, []) == []


def test_parse_log_files(tmp_path):
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"

    write_jsonl(
        first,
        [{"message": "duration: 10 ms  statement: SELECT 1"}],
    )
    write_jsonl(
        second,
        [{"message": "duration: 20 ms  statement: SELECT 2"}],
    )

    queries = slowtop.parse_log_files([first, second], [])

    assert len(queries) == 2
    assert [q.runtime_ms for q in queries] == [10, 20]
