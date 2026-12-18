#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import json
import locale
import math
import os
import re
import sys
import tempfile
import tomllib
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional, Tuple

import pglast
import psycopg
import requests
import rich.text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Grid, Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import (Button, Checkbox, DataTable, Footer, Header,
                             Input, Label, RadioButton, RadioSet, Select,
                             TextArea)
from textual.widgets.data_table import ColumnKey

APP_NAME = "slowtop"
VERSION = "0.1.0"

CACHE_SIZE = 1024
THRESHOLD_FAST_FORMAT = 1000

# Config file locations
USER_CONFIG_FILE = Path.home() / ".config" / "slowtop.cfg"
SYSTEM_CONFIG_FILE = Path("/etc/slowtop/slowtop.cfg")
CONFIG_EXAMPLE = Path(__file__).parent / "slowtop.cfg.example"
CONFIG_EXAMPLE = (
    CONFIG_EXAMPLE if CONFIG_EXAMPLE.exists() else Path("slowtop.cfg.example")
)


COLUMNS_PLAIN = [
    {"name": "Time", "key": "time", "justify": "left", "type": "text"},
    {"name": "Runtime [ms]", "key": "runtime", "justify": "right", "type": "number"},
    {"name": "PS", "key": "ps", "justify": "left", "type": "text"},
    {"name": "SQL", "key": "sql", "justify": "left", "type": "text"},
    {"name": "QueryId", "key": "query_id", "justify": "left", "type": "text"},
]
COLUMNS_GROUPED = [
    {"name": "Count", "key": "count", "justify": "right", "type": "number"},
    {"name": "Avg [ms]", "key": "avg_runtime", "justify": "right", "type": "number"},
    {"name": "Max [ms]", "key": "max_runtime", "justify": "right", "type": "number"},
    {
        "name": "Total [ms]",
        "key": "total_runtime",
        "justify": "right",
        "type": "number",
    },
    {
        "name": "QueryId",
        "key": "query_id",
        "justify": "left",
        "aggregation": "count",
        "type": "text",
    },
    {
        "name": "SQL",
        "key": "sql",
        "justify": "left",
        "aggregation": "sample",
        "type": "text",
    },
]


class Text(rich.text.Text):
    pass


class Number(rich.text.Text):
    def __init__(
        self,
        value: float | int,
        justify: Literal["default", "left", "center", "right", "full"] | None = "right",
        add_asterisk: bool = False,
        *args,
        **kwargs,
    ) -> None:
        self.value = value
        if not math.isfinite(value):
            value_str = "-"
        elif add_asterisk:
            value_str = f"{round(value):n}*"
        else:
            value_str = f"{round(value):n}"
        super().__init__(value_str, justify=justify, *args, **kwargs)


@dataclass(slots=True, unsafe_hash=True)
class SlowQuery:
    time: str
    runtime_ms: float
    ps: str
    sql: str
    plan: str
    query_id: str
    extra_fields: dict[str, str] = field(default_factory=dict, hash=False)


@dataclass(slots=True, unsafe_hash=True)
class QueryGroup:
    query_id: str
    sql: str
    plan: str
    count: int
    total_runtime_ms: float
    avg_runtime_ms: float
    max_runtime_ms: float
    includes_cancled: bool = False
    extra_fields: dict[str, str] = field(default_factory=dict, hash=False)


class PostgreSQL:
    """Helper class to connect to PostgreSQL"""

    def __init__(self, connection: str | dict, **kwargs):
        # Psycopg accepts either a connection string or key-value-pairs
        if isinstance(connection, str):
            connection = {"conninfo": connection}
        self.PG_CONNINFO = connection
        self.PG_CONNINFO.update(kwargs)

    def check_connection(self) -> bool:
        # Check connection
        try:
            psycopg.connect(**self.PG_CONNINFO).close()
        except psycopg.OperationalError:
            return False
        return True

    def run_explain_analyze(self, sql: str) -> str:
        """Run EXPLAIN (ANALYZE, FORMAT JSON) on the given SQL query and return the plan"""
        explain_sql = f"""\
        EXPLAIN (
            ANALYZE,
            VERBOSE,
            BUFFERS,
            WAL,
            SETTINGS,
            FORMAT JSON
        )
        {sql}
        """
        with psycopg.connect(**self.PG_CONNINFO) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute(explain_sql)
                rows = cur.fetchall()
        return json.dumps(rows[0][0], indent=2)

    def get_pg_stat_statements(self, all_databases: bool = True) -> list[QueryGroup]:
        """Get queries from pg_stat_statements"""
        sql = """
        SELECT query, queryid, calls, total_exec_time, mean_exec_time, max_exec_time
        FROM pg_stat_statements
        """
        if not all_databases:
            sql += "WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())"
        sql += ";"
        with psycopg.connect(**self.PG_CONNINFO) as conn:
            conn.set_read_only(True)
            with conn.cursor() as cur:
                cur.execute(sql)
                rows = cur.fetchall()
        query_groups = []
        for (
            query,
            query_id,
            calls,
            total_exec_time,
            mean_exec_time,
            max_exec_time,
        ) in rows:
            query_groups.append(
                QueryGroup(
                    query_id=query_id,
                    sql=query,
                    plan="",
                    count=calls,
                    total_runtime_ms=total_exec_time,
                    avg_runtime_ms=mean_exec_time,
                    max_runtime_ms=max_exec_time,
                )
            )

        return query_groups


class Analyzer:
    """Helper class to connect to the explain.dalibo.com API"""

    def __init__(self, url: str, password: str):
        self.api_url = url
        self.password = password

    @lru_cache(maxsize=CACHE_SIZE)
    def send_for_analysis(self, query: SlowQuery | QueryGroup) -> Tuple[str, str]:
        r = requests.post(
            self.api_url + "/new.json",
            json={
                "query": format_sql(query.sql),
                "plan": query.plan,
                "password": self.password,
            },
            timeout=5,
        )
        r.raise_for_status()
        delete_key = r.json().get("deleteKey")
        plan_id = r.json().get("id")
        url = self.api_url + "/plan/" + plan_id
        delete_url = url + "/" + delete_key
        return (url, delete_url)


def osc52_copy(text: str, driver=sys.stdout) -> None:
    """Copy text to the clipboard using OSC 52 escape sequence"""
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    driver.write(f"\033]52;c;{encoded}\a")
    driver.flush()


def is_select_statement(query: SlowQuery | QueryGroup) -> bool:
    """Check if the query is an SELECT statement"""
    if isinstance(query, SlowQuery):
        return query.ps == "SELECT"
    elif isinstance(query, QueryGroup):
        tree = pglast.parse_sql(query.sql)
        if len(tree) == 1 and isinstance(tree[0], pglast.node.RawStmt):
            stmt = tree[0].stmt
            return isinstance(stmt, pglast.node.SelectStmt)
        return False


def matches_filter(
    cell_content: Text | Number, filter_str: str, filter_mode: str, inverse: bool
) -> bool:
    """Check whether cell_content matches the given filter criteria.

    Args:
        cell_content: The content of the cell to filter.
        filter_str: The filter expression or comparison value.
        filter_mode: The matching mode (exact, equal, substring,
            regex, smaller, or greater).
        inverse: If True, invert the matching result.

    Returns:
        True if the content of the cell matches the filter criteria (or does not
        match when inverse is True).
    """
    assert isinstance(
        cell_content, (Text, Number)
    ), "cell_content must be Text or Number"

    if isinstance(cell_content, Text):
        value = cell_content.plain
        if filter_mode == "exact":
            matched = value == filter_str
        elif filter_mode == "substring":
            matched = filter_str in value
        elif filter_mode == "regex":
            matched = re.search(filter_str, value) is not None
        else:
            raise ValueError(f"Invalid filter_mode for Text type: {filter_mode}")
    elif isinstance(cell_content, Number):
        try:
            filter_value: float = float(filter_str)
            value: float = float(cell_content.value)
        except ValueError:
            # Fall back to string comparison if filter_str is not a number
            filter_value: str = filter_str
            value: str = cell_content.plain
        assert type(value) is type(filter_value), "Type mismatch"

        if filter_mode == "equal":
            matched = value == filter_value
        elif filter_mode == "smaller":
            matched = value < filter_value
        elif filter_mode == "greater":
            matched = value > filter_value
        else:
            raise ValueError(f"Invalid filter_mode for Number type: {filter_mode}")

    return matched != inverse


def shorten_str(text: str, max_length: int = 80) -> str:
    """Shorten a string to a maximum length, adding ellipsis if necessary"""
    text = text.replace("\n", " ")

    if len(text) <= max_length:
        return text

    if max_length <= 1:
        return "…"
    return text[: max_length - 1] + "…"


@lru_cache(maxsize=CACHE_SIZE)
def format_sql(sql: str, preserve_comments=True) -> str:
    """
    Pretty-print queries using pglast.

    Huge queries can cause pglast or textual to freeze, so we first shorten big
    lists of ids and if that isn't sufficient, truncate the query.
    """
    shortened = False
    tmp = re.sub(r"\([0-9, ]{1000,}\)", '("<...>")', sql)
    if tmp != sql:
        shortened = True
        sql = tmp
    if len(sql) > 100000:
        return "/* WARNING: Query shortened due to extreme length */\n" + sql[:100000]
    try:
        pretty = pglast.prettify(
            sql,
            comma_at_eoln=True,
            semicolon_after_last_statement=True,
            preserve_comments=preserve_comments,
        )
        if shortened:
            return "/* WARNING: Query shortened due to extreme length */\n" + pretty
        else:
            return pretty
    except pglast.Error:
        return sql
    except Exception:
        # If anything goes wrong, we just return the original SQL
        return sql


@lru_cache(maxsize=CACHE_SIZE)
def format_sql_inline(sql: str, max_length: int, fast_mode: bool = True) -> str:
    """
    Format an sql to be displayed in the table.

    If the list of rows isn't too long (fast_mode=False) we use pglast via
    format_sql to properly format the query, otherwise we just remove comments.
    """
    if not fast_mode:
        sql = format_sql(sql, preserve_comments=False)
    sql = " ".join(sql.split())
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL).replace("  ", " ")
    return shorten_str(sql, max_length)


def contains_placeholders(sql: str) -> bool:
    """Check if the SQL query contains placeholders like $1, $2, etc."""
    return bool(re.search(r"\$\d+", sql))


def extract_runtime_ms(message: str) -> float | None:
    """Extract runtime in milliseconds from a PostgreSQL log message"""
    if not message.startswith("duration: "):
        return None

    try:
        duration_part = message.split("ms", 1)[0]
        return float(duration_part.split()[1])
    except (IndexError, ValueError):
        return None


def extract_query(message: str) -> str:
    """Extract SQL query from a PostgreSQL log message"""
    if message == "":
        return ""
    lines = message.splitlines()
    # Option 1: loged by log_min_duration_statement without plan
    # Example:
    # duration: 123.456 ms  statement: SELECT * FROM my_table
    # WHERE id = 1;
    if lines[0].startswith("duration: ") and " statement: " in lines[0]:
        split = re.split(r" statement: ", message, maxsplit=1)
        if len(split) == 2:
            return "\n".join([split[1].strip(), *lines[2:]])
    # Option 2: logged by auto_explain with plan
    # Example:
    # duration: 123.456 ms  plan:
    # Query Text: SELECT * FROM my_table;
    # [plan details...]
    if len(lines) > 1 and lines[1].startswith("Query Text: "):
        sql = lines[1].replace("Query Text: ", "").strip()
        return sql
    return ""


def extract_plan(message: str) -> str:
    """Extract SQL plan from a PostgreSQL log message"""
    lines = message.splitlines()
    if len(lines) < 2 or " plan:" not in lines[0]:
        return ""
    sql = "\n".join(lines[2:]).strip()
    return sql


def extract_regex(regex: re.Pattern, sql: str) -> str:
    """Extract a regex match from a SQL string"""
    match = regex.search(sql)
    if match:
        # Return first capturing group that is not None
        for group in match.groups():
            if group is not None:
                return group
    return "-"


def find_latest_log(log_dir: Path) -> Path:
    """Find the latest PostgreSQL log file in the given directory"""
    files = sorted(
        log_dir.glob("postgresql-*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    if not files:
        raise FileNotFoundError(f"No log files found at {log_dir}")

    return files[0]


def aggregate(set_: set, aggregation_mode: str) -> int | str:
    """Aggregate a set of values (i.e. SlowQuerys) based on the aggregation mode.
    Supported aggregation modes:
    - "count": return the number of elements in the set
    - "sample": return a sample element from the set
    - "list": return a comma-separated list of elements in the set
    """
    if aggregation_mode == "count":
        return len({e for e in set_ if e != "-"})
    elif aggregation_mode == "sample":
        return next(iter(set_), "-")
    elif aggregation_mode == "list":
        return ", ".join(sorted(set_))
    else:
        raise ValueError(f"Unknown aggregation type: {aggregation_mode}")


def group_queries(
    queries: list[SlowQuery],
    group_by: str = "query_id",
    EXTRA_FIELDS: list[dict[str, str]] = [],
) -> list[QueryGroup]:
    """Group queries by a given field (query_id, query, plan…) and aggregate the other fields"""
    groups: dict[str, list[SlowQuery]] = defaultdict(list)

    for query in queries:
        if group_by == "query_id":
            groups[query.query_id].append(query)
        else:
            groups[query.extra_fields[group_by]].append(query)

    result: list[QueryGroup] = []

    for group, items in groups.items():
        runtimes = [q.runtime_ms for q in items]
        finite_runtimes = [r for r in runtimes if r < float("inf")]
        if finite_runtimes:
            avg_runtime = sum(finite_runtimes) / len(finite_runtimes)
            max_runtime = max(finite_runtimes)
            total_runtime = sum(finite_runtimes)
            tainted = len(finite_runtimes) < len(runtimes)
        else:
            avg_runtime = float("inf")
            max_runtime = float("inf")
            total_runtime = float("inf")
            tainted = False

        # Aggregate fields
        extra_fields = {}
        for extra_field in EXTRA_FIELDS:
            if group_by == extra_field["key"]:
                extra_fields[extra_field["key"]] = group
            else:
                aggregation_mode = extra_field.get("aggregation", "count")
                key = extra_field["key"]
                extra_fields[extra_field["key"]] = str(
                    aggregate(
                        {q.extra_fields.get(key, "-") for q in items}, aggregation_mode
                    )
                )

        if group_by == "query_id":
            query_id = group
        else:
            query_id = str(aggregate({q.query_id for q in items}, "count"))

        result.append(
            QueryGroup(
                query_id=query_id,
                sql=items[0].sql,
                plan=items[0].plan,
                count=len(items),
                total_runtime_ms=total_runtime,
                avg_runtime_ms=avg_runtime,
                max_runtime_ms=max_runtime,
                includes_cancled=tainted,
                extra_fields=extra_fields,
            )
        )

    return result


def parse_log_file(path: Path, EXTRA_FIELDS: list[dict[str, str]]) -> list[SlowQuery]:
    """Parse a PostgreSQL log file and return a list of SlowQuery objects"""
    result: list[SlowQuery] = []

    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            message = entry.get("message")
            if not isinstance(message, str):
                continue
            if message.startswith("duration: "):
                # Long running query
                runtime_ms = extract_runtime_ms(message)
                if runtime_ms is None:
                    continue

                sql = extract_query(message)
                plan = extract_plan(message)
            elif message == "canceling statement due to statement timeout":
                # The query was canceled due to a timeout
                runtime_ms = float("inf")
                sql = entry.get("statement")
                plan = ""
            else:
                # Ignore other log messages
                continue

            extra_fields = {
                field["key"]: extract_regex(re.compile(field["regex"]), sql)
                for field in EXTRA_FIELDS
            }

            result.append(
                SlowQuery(
                    time=str(entry.get("timestamp", "")),
                    runtime_ms=runtime_ms,
                    ps=str(entry.get("ps", "")),
                    sql=sql,
                    plan=plan,
                    query_id=str(entry.get("query_id", "-")),
                    extra_fields=extra_fields,
                )
            )

    return result


def parse_log_files(
    paths: list[Path], extra_fields: list[dict[str, str]]
) -> list[SlowQuery]:
    """Parse multiple PostgreSQL log files and return a list of SlowQuery objects"""
    result: list[SlowQuery] = []
    for path in paths:
        result.extend(parse_log_file(path, extra_fields))
    return result


class Confirm(ModalScreen[bool]):
    CSS = """
    Confirm {
        background: $surface 90%;
        align: center middle;
    }
    Vertical {
        width: 50;
        height: 10;
        border: round $accent;
    }
    Horizontal {
        align: center middle;
        content-align: center middle;
    }
    """

    def __init__(self, message: str):
        super().__init__()
        self.message = message

    def compose(self):
        yield Vertical(
            Label(self.message, shrink=True),
            Horizontal(
                Button("Yes", variant="success", id="yes"),
                Button("No", variant="error", id="no"),
            ),
        )

    def on_button_pressed(self, event: Button.Pressed):
        self.dismiss(event.button.id == "yes")


class FilterScreen(Screen):
    """Dialog for selecting a filter."""

    CSS = """
    #dialog {
        width: 60;
        height: 21;
        border: round $accent;
    }
    FilterScreen {
        background: $surface 90%;
        align: center middle;
        content-align: center middle;
    }

    #title {
        text-style: bold;
    }

    RadioSet {
        height: auto;
    }

    Input {
        width: 100%;
    }

    Button {
        width: 100%;
    }
    """
    app: SlowQueryApp

    def __init__(self, column_defs: list[dict[str, str]]):
        super().__init__()
        self.column_typed = {c["key"]: c.get("type", "text") for c in column_defs}
        self.current_type = None

    def get_text_filter_modes(self):
        return [
            RadioButton("substring", value=True),
            RadioButton("exact"),
            RadioButton("regex"),
        ]

    def get_numeric_filter_modes(self):
        return [
            RadioButton("greater", value=True),
            RadioButton("equal"),
            RadioButton("smaller"),
        ]

    async def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "column":
            return

        column = str(event.value)
        if column not in self.column_typed:
            return

        modes = (
            self.get_numeric_filter_modes()
            if self.column_typed[column] == "number"
            else self.get_text_filter_modes()
        )

        old_radio_set = self.query_one("#mode", RadioSet)
        parent = self.query_one("#dialog", Vertical)
        checkbox = self.query_one("#inverse")

        await old_radio_set.remove()
        await parent.mount(RadioSet(*modes, id="mode"), before=checkbox)

    def compose(self) -> ComposeResult:
        yield Vertical(
            Label("Filter Table", id="title"),
            Select.from_values(
                self.column_typed.keys(), id="column", value="sql", allow_blank=False
            ),
            Input(
                placeholder="Type filter text…",
                id="filter",
            ),
            RadioSet(*self.get_text_filter_modes(), id="mode"),
            Checkbox("Inverse", id="inverse"),
            Button("Apply Filter", variant="primary", id="apply"),
            id="dialog",
        )

    def on_mount(self) -> None:
        self.query_one("#filter", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.apply_filter()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.apply_filter()

    def apply_filter(self) -> None:
        column = self.query_one("#column", Select)
        input_widget = self.query_one("#filter", Input)
        mode = self.query_one("#mode", RadioSet)
        inverse = self.query_one("#inverse", Checkbox)
        assert mode.pressed_button is not None

        self.app.filter(
            column=str(column.value),
            filter_str=input_widget.value,
            filter_mode=mode.pressed_button.label.plain,
            inverse=inverse.value,
        )


class SlowQueryApp(App[None]):
    details_height = 15
    CSS = """
    #layout {
        grid-size: 1 2;
        grid-rows: 1fr 15;
    }

    #table {
        row-span: 1;
    }

    #details {
        border: solid $accent;
    }

    FooterKey {
        &.-disabled * {
            text-style: none;
            color: lightgray;
        }
    }
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("a", "explain", "Analyse"),
        ("A", "explain_analyze", "Run and Analyse"),
        ("+", "increase_details", "Increase Detail View"),
        ("-", "decrease_details", "Decrease Detail View"),
        ("g", "toggle_grouping", "Toggle grouping"),
        ("s", "switch_sort_column", "Switch Sort Column"),
        ("r", "toggle_sort_reverse", "Toggle Sort Order"),
        ("c", "copy_query", "Copy Query to Clipboard"),
        ("f", "filter", "Filter"),
    ]

    def __init__(
        self,
        pg: PostgreSQL,
        analyzer: Analyzer,
        columns_plain: list[dict[str, str]],
        columns_grouped: list[dict[str, str]],
        extra_fields: list[dict[str, str]],
        queries: list[SlowQuery],
        grouped_queries: Optional[dict[str, list[QueryGroup]]] = None,
        grouped_by=None,
    ) -> None:
        super().__init__()
        self.pg = pg
        self.analyzer = analyzer
        self.columns_plain = columns_plain + extra_fields
        self.columns_grouped = columns_grouped + extra_fields
        self.extra_fields = extra_fields
        self.extra_field_keys = [field["key"] for field in extra_fields]
        self.queries = queries
        self.grouped_by = grouped_by
        if grouped_queries:
            self.grouped_queries = grouped_queries
        else:
            self.grouped_queries = {}
        # If using pg_stat_statements the queries are always grouped by query_id
        if queries == [] and grouped_by is not None:
            self.available_groupings: list[str | None] = ["query_id"]
            self.sort_column = 3
        else:
            self.available_groupings = [None, "query_id"]
            self.available_groupings += self.extra_field_keys
            self.sort_column = -1
        self.sort_reverse = True
        self.selected_row = 0
        self.filtered = False
        if not pg.check_connection():
            # Show a warning if the connection to the database failed
            self.notify(
                "Could not connect to the database. Some features will not work.",
                severity="warning",
            )
            self.pg = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Grid(id="layout"):
            yield DataTable(id="table")
            yield TextArea.code_editor(
                "",
                id="details",
                read_only=True,
                highlight_cursor_line=False,
                language="sql",
            )
        yield Footer(compact=True)

    def get_selected_query(self) -> SlowQuery | QueryGroup | None:
        table = self.query_one(DataTable)
        if table.cursor_row < 0:
            return None
        try:
            if self.grouped_by:
                return self.grouped_queries[self.grouped_by][self.selected_row]
            return self.queries[self.selected_row]
        except IndexError:
            return None

    def on_data_table_row_highlighted(
        self,
        event: DataTable.RowHighlighted,
    ) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        try:
            self.selected_row = int(event.row_key.value)
        except ValueError:
            raise ValueError("Row key invalid")
        self.update_details()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        if self.sort_column == event.column_index:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = event.column_index
        self.update_sort()

    def update_details(self) -> None:
        query = self.get_selected_query()
        if query is None:
            return
        details = self.query_one("#details", TextArea)
        details.load_text(format_sql(query.sql) + "\n\n" + query.plan)
        self.refresh_bindings()

    def update_sort(self) -> None:
        table = self.query_one(DataTable)
        if self.sort_column >= 0:
            sort_col_key = ColumnKey(self.columns[self.sort_column]["key"])
            sort_col_str = self.columns[self.sort_column]["display_name"]
            for col in self.columns:
                key = ColumnKey(col["key"])
                name = col["display_name"]
                table.columns[key].label = Text(name)
            table.columns[sort_col_key].label = Text(
                sort_col_str + (" ▼" if self.sort_reverse else " ▲")
            )

            def natural_sort(input):
                if isinstance(input, Text):
                    input = input.plain
                if isinstance(input, Number):
                    input = input.value
                return input

            table.sort(sort_col_key, key=natural_sort, reverse=self.sort_reverse)
            table.refresh()
            if table.cursor_row >= 0:
                cell_key = table.coordinate_to_cell_key(table.cursor_coordinate)
                self.selected_row = int(cell_key[0].value or 0)
                self.update_details()

    def action_filter(self) -> None:
        self.push_screen(FilterScreen(self.columns))

    def filter(
        self, column: str, filter_str: str, filter_mode: str, inverse: bool
    ) -> None:
        table = self.query_one(DataTable)
        # If it was already filtered, we first recreate the original
        if self.filtered:
            table.clear(columns=True)
            self.on_mount()
        to_remove = []
        try:
            for row_key, _row in table.rows.items():
                value = table.get_cell(row_key, column)
                if not matches_filter(
                    value,
                    filter_str=filter_str,
                    filter_mode=filter_mode,
                    inverse=inverse,
                ):
                    to_remove.append(row_key)
        except re.error:
            self.notify("Invalid regex pattern", severity="error")
            return
        for row_key in to_remove:
            table.remove_row(row_key)
        self.pop_screen()
        self.filtered = True

    def action_copy_query(self) -> None:
        query = self.get_selected_query()

        if query is None:
            self.notify("No query selected")
            return

        osc52_copy(format_sql(query.sql), driver=self.app._driver)
        self.notify("Query copied to clipboard")

    def action_switch_sort_column(self) -> None:
        self.sort_column = (self.sort_column + 1) % len(self.columns)
        self.update_sort()

    def action_toggle_sort_reverse(self) -> None:
        self.sort_reverse = not self.sort_reverse
        self.update_sort()

    def action_explain(self) -> None:
        query = self.get_selected_query()
        if query is None:
            self.notify("No query selected")
            return
        try:
            result = self.analyzer.send_for_analysis(query)

            self.notify(
                "Successfully sent: " + result[0],
                severity="information",
                timeout=20,
            )
            # open the url in the browser – this sadly doesn't work via ssh
            self.open_url(result[0])
        except Exception as exc:
            self.notify(
                f"Error: {exc}",
                severity="error",
            )

    @work
    async def action_explain_analyze(self) -> None:
        assert isinstance(self.pg, PostgreSQL)
        query = self.get_selected_query()

        if query is None:
            self.notify("No query selected")
            return

        if not is_select_statement(query):
            self.notify(
                "Only SELECT queries can be safely run with EXPLAIN ANALYZE",
                severity="warning",
            )
            return
        if self.queries == [] and contains_placeholders(query.sql):
            if await self.push_screen_wait(
                Confirm(
                    "This query contains placeholders.\n"
                    "Open it in the EDITOR to fill them in before running EXPLAIN ANALYZE?",
                )
            ):
                try:
                    # write to a temporary file and open it in the editor
                    with tempfile.NamedTemporaryFile(mode="w+") as f:
                        f.write(query.sql)
                        f.flush()
                        with self.suspend():
                            os.system(f"{os.environ.get('EDITOR', 'vi')} '{f.name}'")
                        # don't modify the original query
                        query = deepcopy(query)
                        f.seek(0)
                        query.sql = f.read()
                except (OSError, IOError) as e:
                    self.notify(
                        f"Error editing query: {e}",
                        severity="error",
                    )
                    return
            else:
                return
        try:
            query.plan = self.pg.run_explain_analyze(query.sql)
            result = self.analyzer.send_for_analysis(query)

            self.notify(
                "Successfully executed and sent: " + result[0],
                severity="information",
            )

        except Exception as exc:
            self.notify(
                f"Error: {exc}",
                severity="error",
            )

    def action_toggle_grouping(self) -> None:
        self.grouped_by = self.available_groupings[
            (self.available_groupings.index(self.grouped_by) + 1)
            % len(self.available_groupings)
        ]
        self.clear_notifications()
        self.notify(f"Grouped by: {self.grouped_by}")
        table = self.query_one(DataTable)
        table.clear(columns=True)
        self.on_mount()
        self.refresh_bindings()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)

        table.cursor_type = "row"
        table.zebra_stripes = True
        width_sql_column = self.viewport_size[0] - 100 - 20 * len(self.extra_field_keys)
        # Handle small terminals
        if self.viewport_size[1] < 25:
            layout = self.query_one("#layout")
            layout.styles.grid_rows = (
                layout.styles.grid_rows[0],
                5,
            )

        if self.grouped_by:
            if self.grouped_by not in self.grouped_queries:
                self.grouped_queries[self.grouped_by] = group_queries(
                    self.queries, self.grouped_by, self.extra_fields
                )
            self.columns = self.columns_grouped
            for c in self.columns:
                key = c["key"]
                if key != self.grouped_by and c.get("aggregation") == "count":
                    name = "# " + c["name"]
                elif key != self.grouped_by and c.get("aggregation") == "sample":
                    name = "Sample " + c["name"]
                else:
                    name = c["name"]
                c["display_name"] = name
                # Hack: Add two spaces to the end of the name to make sure the
                # column is wide enough for the sort indicator (▼ or ▲)
                name_ = name + "  "
                table.add_column(Text(name_), key=c["key"])
                table.columns[ColumnKey(c["key"])].label = Text(name)

            fast_mode = (
                len(self.grouped_queries[self.grouped_by]) > THRESHOLD_FAST_FORMAT
            )
            for index, group in enumerate(self.grouped_queries[self.grouped_by]):
                table.add_row(
                    Number(group.count),
                    Number(group.avg_runtime_ms, add_asterisk=group.includes_cancled),
                    Number(group.max_runtime_ms, add_asterisk=group.includes_cancled),
                    Number(group.total_runtime_ms, add_asterisk=group.includes_cancled),
                    Text(str(group.query_id)),
                    Text(
                        format_sql_inline(
                            group.sql, fast_mode=fast_mode, max_length=width_sql_column
                        )
                    ),
                    *[
                        Text(str(group.extra_fields.get(field_key, "-")))
                        for field_key in self.extra_field_keys
                    ],
                    key=str(index),
                )

        else:
            self.columns = self.columns_plain
            for c in self.columns:
                c["display_name"] = c["name"]
                # Hack: Add two spaces to the end of the name to make sure the
                # column is wide enough for the sort indicator (▼ or ▲)
                name_ = c["name"] + "  "
                table.add_column(Text(name_), key=c["key"])
                table.columns[ColumnKey(c["key"])].label = Text(c["name"])

            fast_mode = len(self.queries) > THRESHOLD_FAST_FORMAT
            for index, query in enumerate(self.queries):
                table.add_row(
                    Text(query.time),
                    Number(query.runtime_ms),
                    Text(query.ps),
                    Text(
                        format_sql_inline(
                            query.sql, fast_mode=fast_mode, max_length=width_sql_column
                        )
                    ),
                    Text(query.query_id),
                    *[
                        Text(query.extra_fields.get(field_key, "-"))
                        for field_key in self.extra_field_keys
                    ],
                    key=str(index),
                )
        self.update_sort()

    def action_increase_details(self) -> None:
        grid = self.query_one("#layout")
        self.details_height += 1
        grid.styles.grid_rows = "1fr " + str(self.details_height)

    def action_decrease_details(self) -> None:
        grid = self.query_one("#layout")
        self.details_height -= 1
        self.details_height = max(0, self.details_height)
        self.details_height = min(self.viewport_size[1] - 3, self.details_height)
        grid.styles.grid_rows = "1fr " + str(self.details_height)

    def check_action(
        self, action: str, parameters: tuple[object, ...]
    ) -> Optional[bool]:
        """Disable keybindings that won't work anyway."""
        if action in ["explain_analyze", "copy_query"]:
            query = self.get_selected_query()
            if query is None:
                return None
        if action == "explain_analyze":
            if self.pg is None:
                return False
        if action == "explain":
            query = self.get_selected_query()
            if not isinstance(query, SlowQuery) or not query.plan:
                return None
        if action == "toggle_grouping":
            if len(self.available_groupings) <= 1:
                return False
        return True


def main() -> None:
    parser = argparse.ArgumentParser(
        prog=APP_NAME, description="PostgreSQL Slow Query Analyzer"
    )

    parser.add_argument(
        "-c",
        "--config-file",
        type=Path,
        help="Path to slowtop config file"
        + " (default: ~/.config/slowtop.cfg or /etc/slowtop/slowtop.cfg;"
        + f" see {CONFIG_EXAMPLE})",
    )
    parser.add_argument(
        "--db",
        "--database",
        type=str,
        dest="db",
        help="Database name to connect to (overrides value from config file)",
    )
    parser.add_argument(
        "-g",
        "--grouped",
        action="store_true",
        help="Group Queries by query_id",
    )
    parser.add_argument(
        "-s",
        "--stat-statements",
        action="store_true",
        help="Load queries from pg_stat_statements instead of logfiles (current db only)",
    )
    parser.add_argument(
        "-S",
        "--stat-statements-full",
        action="store_true",
        help="Load queries from pg_stat_statements instead of logfiles (all databases)",
    )
    parser.add_argument(
        "logfiles",
        nargs="*",
        type=Path,
        help="Path to PostgreSQL log files to analyse"
        + " (default: latest log file in /var/log/postgresql/)",
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )

    args = parser.parse_args()

    if args.config_file:
        config_file = args.config_file
    elif USER_CONFIG_FILE.exists():
        config_file = USER_CONFIG_FILE
    elif SYSTEM_CONFIG_FILE.exists():
        config_file = SYSTEM_CONFIG_FILE
    else:
        config_file = None

    if config_file:
        try:
            config = tomllib.loads(config_file.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as ex:
            print(f"Invalid config file {config_file} – {ex}", file=sys.stderr)
            print(f"See {CONFIG_EXAMPLE} for an example config file.", file=sys.stderr)
            sys.exit(1)
        except FileNotFoundError:
            print(
                f"Config file {args.config_file} not found – see {CONFIG_EXAMPLE} for an example",
                file=sys.stderr,
            )
            sys.exit(2)
        except PermissionError:
            print(
                f"Permission denied reading config file {args.config_file}",
                file=sys.stderr,
            )
            sys.exit(3)
    else:
        config = {}

    EXTRA_FIELDS = config.get("EXTRA_FIELDS", [])
    LOCALE = config.get("LOCALE", "")
    LOG_DIR = Path(config.get("LOG_DIR", "/var/log/postgresql"))

    if args.db:
        pg = PostgreSQL(config.get("PG_CONNECTION", {}), dbname=args.db)
    else:
        pg = PostgreSQL(config.get("PG_CONNECTION", {}))
    analyzer = Analyzer(
        config.get("API_URL", "https://explain.dalibo.com"),
        config.get("API_PASS", ""),
    )

    locale.setlocale(locale.LC_ALL, LOCALE)

    if (args.stat_statements or args.stat_statements_full) and args.logfiles:
        parser.error("Cannot use --stat_statements and logfiles together")

    if args.stat_statements or args.stat_statements_full:
        if not pg.check_connection():
            print(
                "Could not connect to PostgreSQL – check your PG_CONNECTION settings in the config file",
                file=sys.stderr,
            )
            sys.exit(4)
        try:
            grouped_queries = pg.get_pg_stat_statements(
                all_databases=args.stat_statements_full
            )
        except psycopg.errors.UndefinedTable:
            print(
                "Could not query pg_stat_statements – is the extension loaded?",
                file=sys.stderr,
            )
            sys.exit(5)
        app = SlowQueryApp(
            pg=pg,
            analyzer=analyzer,
            columns_plain=COLUMNS_PLAIN,
            columns_grouped=COLUMNS_GROUPED,
            extra_fields=EXTRA_FIELDS,
            queries=[],
            grouped_queries={"query_id": grouped_queries},
            grouped_by="query_id",
        )
    else:
        logfiles = args.logfiles or [find_latest_log(LOG_DIR)]
        queries = parse_log_files(logfiles, extra_fields=EXTRA_FIELDS)
        group_by = "query_id" if args.grouped else None
        app = SlowQueryApp(
            pg=pg,
            analyzer=analyzer,
            columns_plain=COLUMNS_PLAIN,
            columns_grouped=COLUMNS_GROUPED,
            extra_fields=EXTRA_FIELDS,
            queries=queries,
            grouped_by=group_by,
        )

    app.run()


if __name__ == "__main__":
    main()
