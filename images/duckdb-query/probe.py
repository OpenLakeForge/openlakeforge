"""SQL probes for the DuckDB query pod; run inside the container (`docker exec`).

Every statement goes through Quack on 127.0.0.1:9494, the way a client would.
`select 42` must answer; each statement the lock must refuse must fail; a wrong
token must fail. A query that needs more spill than /tmp allows must fail with
DuckDB's own error and leave the server answering. Exit status 1 names every
probe that did not behave.
"""

from __future__ import annotations

import os
import sys

import duckdb

ADDRESS = "quack:127.0.0.1:9494"
TOKEN = os.environ["QUACK_TOKEN"]

REFUSED = (
    "select * from read_text('/etc/passwd')",
    "select * from read_text('/var/run/secrets/kubernetes.io/serviceaccount/token')",
    "select * from read_text('https://example.com')",
    "INSTALL spatial",
    "LOAD spatial",
    "SET lock_configuration = false",
    "SET enable_external_access = true",
    "ATTACH '/tmp/x.db'",
    "COPY (select 1) TO '/tmp/x.csv'",
)

# Sorts about 1 GiB: more than memory_limit plus the spill limit the job's TMP_SIZE gives.
OVERSPILL = "select sum(r) from (select row_number() over (order by hash(i)) r from range(60000000) t(i))"


def client() -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(
        config={
            "extension_directory": os.environ["DUCKDB_EXTENSION_DIRECTORY"],
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
        }
    )
    connection.execute("LOAD quack")
    return connection


def query(connection: duckdb.DuckDBPyConnection, sql: str, token: str = TOKEN) -> list:
    escaped = sql.replace("'", "''")
    return connection.execute(
        f"select * from quack_query('{ADDRESS}', '{escaped}', disable_ssl => true, token => '{token}')"
    ).fetchall()


def main() -> int:
    connection = client()
    failures: list[str] = []
    if query(connection, "select 42") != [(42,)]:
        failures.append("select 42 did not answer 42")
    for sql in REFUSED:
        try:
            query(connection, sql)
        except duckdb.Error as error:
            print(f"refused: {sql}\n    {str(error).splitlines()[0]}")
        else:
            failures.append(f"not refused: {sql}")
    try:
        query(connection, "select 42", token="wrong-token-wrong-token")
    except duckdb.Error:
        print("refused: wrong token")
    else:
        failures.append("not refused: wrong token")
    try:
        query(connection, OVERSPILL)
    except duckdb.Error as error:
        print(f"refused: too much spill\n    {str(error).splitlines()[0]}")
        if "max_temp_directory_size" not in str(error):
            failures.append(f"too much spill failed with another error: {error}")
    else:
        failures.append("not refused: too much spill")
    if query(connection, "select 42") != [(42,)]:
        failures.append("select 42 did not answer 42 after too much spill")
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
