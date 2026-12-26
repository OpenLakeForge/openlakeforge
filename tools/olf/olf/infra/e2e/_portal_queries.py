"""Issue 1996: the Portal's Queries page in a real Chromium on a DuckDB stack. Temporary, never merged."""

from __future__ import annotations

import csv
import re
import secrets
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from olf.common import log
from olf.infra import access
from olf.infra.e2e._duckdb import (
    ANALYST,
    CALL_TIMEOUT,
    PAGED_ROWS,
    SLOW_SQL,
    _gold_name,
    _pod_exists,
    _stage,
    claims,
    diagnosed,
)
from olf.infra.e2e._identity_github import github_stub, stub_host
from olf.infra.e2e._perimeter import PORTAL_REF
from olf.infra.e2e._secret_exposure import secret_values
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, load_provider_contracts_or_raise
from olf.infra.e2e._walkthrough import SCREENSHOT_DIR, Shooter, _desktop_context, _playwright, sign_in

RUN_MS = CALL_TIMEOUT * 1000
LOOK_SECONDS = 20


def walk_queries(
    pw: Any,
    page: Any,
    shooter: Any,
    *,
    enter: Callable[[], None],
    pods: Callable[[], Sequence[str]],
    schema: str,
    count_sql: str,
    paged_sql: str,
    slow_sql: str,
    total: int,
    csv_total: int | None = None,
    look_seconds: float = LOOK_SECONDS,
) -> None:
    expect = pw.expect
    editor = page.locator(".cm-content")
    results = page.get_by_role("region", name="Query results", exact=True)
    opened: list[float] = []
    refused: list[str] = []
    pages: list[str] = []

    def note_request(request: Any) -> None:
        if request.url.split("?")[0].endswith("/queries/pod"):
            opened.append(time.monotonic())

    def note_response(response: Any) -> None:
        if "/api/" in response.url and response.status >= 400:
            path = response.url.split("/api/")[1].split("?")[0]
            refused.append(f"{response.request.method} {path}: {response.status}")
        elif response.request.method == "GET" and re.search(r"/queries/[^/?]+\?.*cursor=", response.url):
            pages.append(response.url)

    page.on("request", note_request)
    page.on("response", note_response)
    page.on("console", lambda m: log.info(f"  browser {m.type}: {m.text[:300]}") if m.type == "error" else None)

    def status(text: str) -> None:
        shown = page.get_by_role("status").filter(has_text=re.compile("COMPLETED|FAILED|CANCELLED"))
        expect(shown).to_be_visible(timeout=RUN_MS)
        if text not in (got := shown.inner_text()):
            alerts = page.get_by_role("alert").all_inner_texts()
            raise E2EError(f"the run shows {got!r}, expected {text}: {alerts}")

    def run(sql: str) -> None:
        editor.fill(sql)
        page.get_by_role("button", name="RUN").click()

    def look() -> None:
        enter()
        expect(page.get_by_role("heading", level=1, name="Queries")).to_be_visible()
        expect(page.locator(".q-engine")).to_contain_text("DuckDB")
        icon = page.locator(".q-engine img")
        expect(icon).to_have_attribute("src", "/logos/duckdb.svg")
        page.wait_for_function("document.querySelector('.q-engine img').naturalWidth > 0")
        if "trino" in page.locator("body").inner_text().lower():
            raise E2EError("the Queries page of a DuckDB stack mentions Trino")
        page.locator(".q-schema").filter(has_text=schema).first.click()
        expect(page.locator(".q-table-row").first).to_be_visible()
        page.wait_for_timeout(look_seconds * 1000)
        if opened or pods():
            raise E2EError(f"looking around made {len(opened)} pod calls and the pods {list(pods())}")
        log.info(f"  looked around for {look_seconds} s: no pod call, no pod")

    def write() -> None:
        editor.click()
        started = time.monotonic()
        page.keyboard.type("select", delay=60)
        while not pods():
            if time.monotonic() - started > 60:
                raise E2EError(f"60 s after the first letter there is no claim ({len(opened)} pod calls: {refused})")
            page.wait_for_timeout(500)
        log.info(f"  first letter to a claim: {time.monotonic() - started:.1f} s; claims {list(pods())}")
        page.keyboard.type(count_sql.removeprefix("select"), delay=30)
        if len(opened) != 1:
            raise E2EError(f"writing one statement made {len(opened)} pod calls, expected 1")

    def answer() -> None:
        started = time.monotonic()
        page.keyboard.press("Control+Enter")
        status("COMPLETED")
        log.info(f"  first row: {results.locator('tbody tr').first.inner_text()!r}")
        log.info(f"  first query answered in {time.monotonic() - started:.1f} s, on {list(pods())}")

    def paged() -> None:
        pages.clear()
        run(paged_sql)
        status("COMPLETED")
        rows = results.locator("tbody tr")
        clicks = 0
        while (more := page.get_by_role("button", name="Load more rows")).count():
            seen = rows.count()
            more.click()
            expect(rows).not_to_have_count(seen, timeout=60_000)
            clicks += 1
        expect(rows).to_have_count(total)
        if not pages:
            raise E2EError("the whole result came in one response, so nothing was paged")
        log.info(f"  {total} rows shown, {len(pages)} pages after the first, {clicks} clicks on Load more rows")

    def export() -> None:
        page.get_by_label("Export format").select_option("csv")
        with page.expect_download(timeout=60_000) as download:
            page.get_by_role("link", name="Download").click()
        with Path(download.value.path()).open(newline="") as file:
            exported = sum(1 for _ in csv.reader(file)) - 1
        if exported != (csv_total or total):
            raise E2EError(f"the CSV holds {exported} rows, expected {csv_total or total}")
        log.info(f"  downloaded {download.value.suggested_filename}: {exported} rows")

    def running() -> None:
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/queries"), timeout=RUN_MS):
            run(slow_sql)
        expect(page.get_by_role("button", name="Cancel")).to_be_visible()
        expect(page.get_by_role("status").filter(has_text="RUNNING")).to_be_visible()

    def cancelled() -> None:
        started = time.monotonic()
        page.get_by_role("button", name="Cancel").click()
        status("CANCELLED")
        log.info(f"  cancelled in {time.monotonic() - started:.1f} s")

    def after() -> None:
        started = time.monotonic()
        run(count_sql)
        status("COMPLETED")
        log.info(f"  the query after the cancel answered in {time.monotonic() - started:.1f} s, on {list(pods())}")

    shooter.shot(page, "1996-1-looking-around", look)
    shooter.shot(page, "1996-2-writing-sql", write)
    shooter.shot(page, "1996-3-first-result", answer)
    shooter.shot(page, "1996-4-paged", paged)
    export()
    shooter.shot(page, "1996-5-running", running)
    shooter.shot(page, "1996-6-cancelled", cancelled)
    shooter.shot(page, "1996-7-after-the-cancel", after)
    if refused:
        raise E2EError(f"the page's API calls were refused: {refused}")


@diagnosed
def check_portal_queries(cfg: E2EConfig) -> None:
    stage = _stage(cfg)
    contracts = load_provider_contracts_or_raise(cfg)
    identity = contracts["shared"]["identity"]
    portal = contracts["shared"]["access"]["routes"][PORTAL_REF]["url"].rstrip("/")
    schema, table = _gold_name(cfg)
    name = f'lake."{schema}"."{table}"'
    login = f"olf-e2e-portal-{secrets.token_hex(3)}"
    pw = _playwright()
    directory = cfg.repo_root / SCREENSHOT_DIR / cfg.namespace
    directory.mkdir(parents=True, exist_ok=True)
    if existing := claims(cfg, stage):
        raise E2EError(f"{len(existing)} claims exist before the browser opens the page")
    log.step("Using the Portal's Queries page in Chromium as an analyst...")

    def pods() -> list[str]:
        return [
            f"{c.name} (pod {'up' if _pod_exists(cfg, stage, c.sandbox) else 'not up'})" for c in claims(cfg, stage)
        ]

    with (
        access.service_route(
            "shared/identity",
            service="dex",
            remote_port=5556,
            namespace=cfg.platform_namespace,
            log_path=f"/tmp/openlakeforge-{cfg.env}-dex-port-forward.log",
            shared_namespace=cfg.platform_namespace,
            kube_context=cfg.kube_context,
            environ=cfg_environ(cfg),
        ) as route,
        github_stub(cfg, {login: identity["role_mapping"][ANALYST]}),
        _desktop_context(pw, cfg, [portal, identity["issuer_url"]], isinstance(route.verify, str)) as context,
    ):
        page = context.new_page()
        page.set_default_timeout(30_000)
        walk_queries(
            pw,
            page,
            Shooter(directory, secret_values(cfg)),
            enter=lambda: sign_in(page, f"{portal}/queries", login, stub_host(cfg), pw.Error),
            pods=pods,
            schema=schema,
            count_sql=f"select count(*) as orders from {name}",
            paged_sql=f"select r.range as n, t.* from {name} t, range({PAGED_ROWS}) r limit {PAGED_ROWS}",
            slow_sql=SLOW_SQL,
            total=PAGED_ROWS,
        )
