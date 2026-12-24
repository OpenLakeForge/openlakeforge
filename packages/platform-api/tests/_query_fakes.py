"""A stand-in for Trino behind the statement client, for the query tests."""

from __future__ import annotations

import json
from typing import Any

import requests

TRINO = "https://trino.example.com/v1/statement"
KEY = "k" * 40
COLUMNS = [{"name": "n", "type": "bigint"}, {"name": "label", "type": "varchar"}]
QUERY_STARTS = ("SELECT", "WITH", "VALUES", "TABLE")


def _error(name: str, kind: str, message: str) -> dict[str, Any]:
    return {"message": message, "errorName": name, "errorType": kind, "failureInfo": {"message": message}}


class FakeTrino:
    """Stands in for Trino: queries are classified by their first word, as Trino's grammar would, and a query's
    result is `pages`, one per continuation URI."""

    def __init__(self) -> None:
        self.pages: list[dict[str, Any]] = [{"columns": COLUMNS, "data": [[1, "a"], [2, "b"]]}]
        self.fail: Exception | None = None
        self.sent: list[dict[str, Any]] = []
        self.cancelled = False
        self.runs = 0
        self.redirect_to: str | None = None

    def _reply(self, body: dict[str, Any]) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        return response

    def _validate(self, text: str) -> dict[str, Any]:
        inner = text.removeprefix("SELECT * FROM (\n").removesuffix("\n)")
        wrapped = text.startswith("SELECT * FROM (")
        word = inner.split()[0].upper() if inner.split() else ""
        if wrapped and word not in QUERY_STARTS:
            return {"error": _error("SYNTAX_ERROR", "USER_ERROR", "line 1:15: mismatched input")}
        if word not in (*QUERY_STARTS, "INSERT", "DROP", "CREATE", "DELETE", "SHOW"):
            return {"error": _error("SYNTAX_ERROR", "USER_ERROR", "line 1:1: mismatched input 'SELEC'")}
        return {"columns": [{"name": "Valid", "type": "boolean"}], "data": [[True]]}

    def _page(self, index: int) -> dict[str, Any]:
        body = dict(self.pages[index])
        body["id"] = "q1"
        if index + 1 < len(self.pages):
            body["nextUri"] = f"https://trino.example.com/v1/statement/executing/q1/slug/{index + 1}"
        return body

    def __call__(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        if self.fail:
            raise self.fail
        sql = (kwargs.get("data") or b"").decode()
        self.sent.append({"method": method, "url": url, "headers": kwargs["headers"], "sql": sql})
        if method == "DELETE":
            self.cancelled = True
            return self._reply({})
        if method == "POST":
            if sql.startswith("EXPLAIN (TYPE VALIDATE) "):
                return self._reply(self._validate(sql.removeprefix("EXPLAIN (TYPE VALIDATE) ")))
            self.runs += 1
            if "DENIED" in sql:
                return self._reply({"error": _error("PERMISSION_DENIED", "USER_ERROR", "Access Denied: Cannot select")})
            if "BOOM" in sql:
                return self._reply({"error": _error("GENERIC_INTERNAL_ERROR", "INTERNAL_ERROR", "secret detail")})
            if "BADTABLE" in sql:
                return self._reply({"error": _error("TABLE_NOT_FOUND", "USER_ERROR", "Table 'dev.s.t' does not exist")})
            return self._reply(self._page(0))
        if self.cancelled:
            return self._reply({"error": _error("USER_CANCELED", "USER_ERROR", "Query was canceled")})
        return self._reply(self._page(int(url.rsplit("/", 1)[1])))
