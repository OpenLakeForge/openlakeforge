"""`olf glossary`, `olf metric` and `olf product context`: the platform API's governed context, shown, not derived.

The API owns every definition and state (#922): this module renders what it answers. Each answer has a `declared`
section (Git, from the stage's activated revision), a `published` one (OpenMetadata) and an `observed` one (runtime),
each with its own state. A state that is not `ok` prints as itself with its reason, so a section the API could not read
is never mistaken for an empty one. The command exits 1 when `declared` cannot be read, since there is then nothing
to answer from; `published` and `observed` are reported and do not change the exit code.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

import typer

from olf.platform.output import table
from olf.platform.reads import JSON_OPTION, PROFILE_OPTION, STAGE_OPTION, _read, stage_path

glossary_app = typer.Typer(
    help="Business glossary terms of a stage, read through the platform API.", no_args_is_help=True
)
metric_app = typer.Typer(help="Governed metrics of a stage, read through the platform API.", no_args_is_help=True)

_LIMIT = typer.Option(20, "--limit", min=1, max=100, help="At most this many results.")
_OFFSET = typer.Option(0, "--offset", min=0, help="Skip this many results, to read the next page.")
_PRODUCT = typer.Option("", "--product", help="Only this data product's metrics.")


def _pairs(rows: Sequence[tuple[str, str]]) -> str:
    return table(["field", "value"], [[name, value] for name, value in rows])


def _text(value: object) -> str:
    return "-" if value in (None, "", []) else str(value)


def _joined(values: Sequence[object]) -> str:
    return ", ".join(str(value) for value in values) or "-"


def _sections(body: dict[str, Any]) -> str:
    declared, published, observed = body["declared"], body["published"], body["observed"]
    rows = [
        [name, section["state"], section["reason"] or "-"]
        for name, section in (("declared", declared), ("published", published), ("observed", observed))
    ]
    provenance = f"project revision {_text(declared.get('project_revision'))}"
    return table(["section", "state", "reason"], rows) + provenance + "\n"


def _owner(owner: dict[str, Any]) -> str:
    return f"{owner['type']}:{owner['ref']}"


def _published_block(published: dict[str, Any], rows: Sequence[tuple[str, str]]) -> str:
    """What OpenMetadata holds, under a heading that says when it last changed; nothing when it holds none."""
    if published["state"] != "ok":
        return ""
    return f"\npublished in OpenMetadata (changed {_text(published['as_of'])})\n" + _pairs(rows)


def _finish(body: dict[str, Any], as_json: bool, text: str) -> None:
    typer.echo(json.dumps(body, indent=2) if as_json else text, nl=as_json)
    if body["declared"]["state"] != "ok":
        # The JSON already says why; the human output has just printed the reason in its section table.
        raise typer.Exit(code=1)


def _paging(declared: dict[str, Any], shown: int) -> str:
    page = declared.get("page")
    if not page or page["total"] <= page["offset"] + shown:
        return ""
    return f"Showing {shown} of {page['total']}; read on with --offset {page['offset'] + shown}.\n"


def glossary_search(
    query: str = typer.Argument("", help="Text in a term's name, synonym or description; every term when empty."),
    stage: str = STAGE_OPTION,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
    as_json: bool = JSON_OPTION,
    profile_file: str = PROFILE_OPTION,
) -> None:
    """Search the glossary, best match first."""
    body = _read(profile_file, stage_path(stage, "glossary"), {"q": query, "limit": limit, "offset": offset})
    declared = body["declared"]
    terms = declared["terms"]
    text = table(
        ["term", "status", "definition"],
        [[term["fqn"], _text(term["status"]), _text(term["description"]).splitlines()[0]] for term in terms],
    )
    _finish(body, as_json, text + _paging(declared, len(terms)) + _sections(body))


def glossary_show(
    term: str = typer.Argument(..., help="The term as `<glossary>.<Term>`, such as sales.NetRevenue."),
    stage: str = STAGE_OPTION,
    as_json: bool = JSON_OPTION,
    profile_file: str = PROFILE_OPTION,
) -> None:
    """Show a term's definition, owner and where it is used: products, columns and metrics."""
    body = _read(profile_file, stage_path(stage, f"glossary/terms/{quote(term, safe='')}"))
    detail = body["declared"].get("term")
    if detail is None:
        _finish(body, as_json, _sections(body))
        return
    rows = [
        ("term", detail["fqn"]),
        ("display name", detail["display_name"]),
        ("status", _text(detail["status"])),
        ("definition", detail["description"]),
        ("synonyms", _joined(detail["synonyms"])),
        ("related terms", _joined(detail["related_terms"])),
        ("parent", _text(detail["parent"])),
        ("owner", _text(detail["owner"] and f"{detail['owner']['type']}:{detail['owner']['ref']}")),
        ("products", _joined(detail["products"])),
        ("domains", _joined(detail["domains"])),
        ("columns", _joined([f"{c['product']}.{c['model']}.{c['column']}" for c in detail["columns"]])),
        ("metrics", _joined(detail["metrics"])),
        ("declared in", detail["file"]),
    ]
    published = body["published"]
    block = _published_block(
        published,
        [
            ("term", _text(published["fqn"])),
            ("definition", _text(published["description"])),
            ("status", _text(published["status"])),
            ("synonyms", _joined(published["synonyms"])),
            ("owners", _joined([_owner(o) for o in published["owners"]])),
            ("reviewers", _joined([_owner(o) for o in published["reviewers"]])),
            ("related terms", _joined(published["related_terms"])),
        ],
    )
    _finish(body, as_json, _pairs(rows) + block + _sections(body))


def metric_list(
    product: str = _PRODUCT,
    stage: str = STAGE_OPTION,
    limit: int = typer.Option(50, "--limit", min=1, max=100, help="At most this many metrics."),
    offset: int = _OFFSET,
    as_json: bool = JSON_OPTION,
    profile_file: str = PROFILE_OPTION,
) -> None:
    """List a stage's metrics by product, then name."""
    params: dict[str, Any] = {"limit": limit, "offset": offset, **({"product": product} if product else {})}
    body = _read(profile_file, stage_path(stage, "semantic/metrics"), params)
    declared = body["declared"]
    metrics = declared["metrics"]
    text = table(
        ["metric", "product", "type", "description"],
        [[m["name"], m["product"], m["metric_type"], _text(m["description"]).splitlines()[0]] for m in metrics],
    )
    _finish(body, as_json, text + _paging(declared, len(metrics)) + _sections(body))


def metric_show(
    name: str = typer.Argument(..., help="The metric, as `olf metric list` prints it."),
    product: str = _PRODUCT,
    stage: str = STAGE_OPTION,
    as_json: bool = JSON_OPTION,
    profile_file: str = PROFILE_OPTION,
) -> None:
    """Show a metric's expression and filter, guidance for agents, source table and glossary terms."""
    params = {"product": product} if product else None
    body = _read(profile_file, stage_path(stage, f"semantic/metrics/{quote(name, safe='')}"), params)
    metric = body["declared"].get("metric")
    if metric is None:
        _finish(body, as_json, _sections(body))
        return
    context = metric["ai_context"]
    rows = [
        ("metric", metric["name"]),
        ("product", f"{metric['product']} ({metric['domain']})"),
        ("type", metric["metric_type"]),
        ("description", _text(metric["description"])),
        ("expression", metric["expression"]),
        ("source dataset", _text(metric["source_dataset"])),
        ("source table", _text(metric["source_table"])),
        ("reads", _joined(metric["references"])),
        ("glossary terms", _joined(metric["glossary_terms"]) + _because(metric["glossary_terms_reason"])),
        ("ai instructions", _text(context and context["instructions"])),
        ("ai synonyms", _joined(context["synonyms"] if context else [])),
        ("ai examples", _joined(context["examples"] if context else [])),
        ("ossie version", metric["ossie_version"]),
        ("declared in", f"{metric['file']} (content {metric['content_hash'][:12]})"),
    ]
    published = body["published"]
    in_sync = {True: "yes", False: "no: Git has changed since the last deploy", None: "unknown"}[published["in_sync"]]
    block = _published_block(
        published,
        [
            ("metric", _text(published["fqn"])),
            ("type", _text(published["metric_type"])),
            ("expression", _text(published["expression"])),
            ("glossary terms", _joined(published["glossary_terms"])),
            ("owners", _joined([_owner(o) for o in published["owners"]])),
            ("domains", _joined(published["domains"])),
            ("data products", _joined(published["data_products"])),
            ("ossie version", _text(published["ossie_version"])),
            ("declared in", _text(published["source_file"])),
            ("matches Git", in_sync),
        ],
    )
    _finish(body, as_json, _pairs(rows) + block + _sections(body))


def _because(reason: str) -> str:
    return f" ({reason})" if reason else ""


def _sla(sla: dict[str, Any] | None) -> str:
    if sla is None:
        return "-"
    parts = [
        ("tier", sla["tier"]),
        ("max age", sla["maximum_age"]),
        ("ready by", sla["ready_by"]),
        ("timezone", sla["timezone"]),
        ("schedule", sla["schedule"]),
        ("grace", sla["grace_period"]),
        ("min quality", sla["minimum_quality_score"]),
    ]
    return ", ".join(f"{name} {value}" for name, value in parts if value is not None)


def _published_product(published: dict[str, Any]) -> str:
    """The data product and the Gold tables as OpenMetadata holds them. The tables are shown even when the data
    product is not published yet, since the Trino crawl produces them on its own."""
    product = published["data_product"]
    text = ""
    if product is not None:
        text += _published_block(
            published,
            [
                ("data product", product["fqn"]),
                ("domains", _joined(product["domains"])),
                ("owners", _joined([_owner(o) for o in product["owners"]])),
            ],
        )
    if published["tables"]:
        text += "\npublished tables (constraints and column descriptions in OpenMetadata)\n" + table(
            ["table", "constraints", "columns described"],
            [
                [
                    t["name"],
                    _joined([f"{c['type']} ({', '.join(c['columns'])})" for c in t["constraints"]]),
                    f"{sum(1 for c in t['columns'] if c['description'])} of {len(t['columns'])}",
                ]
                for t in published["tables"]
            ],
        )
    if published["tables_reason"]:
        text += f"published tables: {published['tables_reason']}\n"
    return text


def _number(value: object) -> str:
    if value is None:
        return "-"
    return f"{value:.6g}" if isinstance(value, float) else str(value)


def _percent(proportion: float | None) -> str:
    return "-" if proportion is None else f"{proportion * 100:.1f}%"


def _hours(seconds: int | None) -> str:
    return "-" if seconds is None else f"{seconds / 3600:.1f} h"


def _observed_product(observed: dict[str, Any]) -> str:
    """What the runtime measured of a product: the SLA verdict and the profiler's statistics, each under its own state.

    A profile older than the refresh says so next to its numbers, and a part that could not be read prints its reason
    in place of numbers.
    """
    sla = observed["sla"]
    profiles = observed["profiles"]
    # The roll-up in the section table says only that something could be read; each part's own state is what counts.
    text = f"\nobserved: profiles {profiles['state']}, sla {sla['state']} (read each part's state, not the roll-up)\n"
    if sla["state"] == "ok" and sla["sla"]:
        status = sla["sla"]
        text += f"\nobserved SLA (evaluated {status['evaluated_at']})\n" + _pairs(
            [
                ("state", f"{status['state']} ({status['cause']})"),
                ("data as of", _text(status["data_as_of"])),
                ("limited by", _text(status["limited_by"])),
                ("age", f"{_hours(status['age_seconds'])} of at most {_hours(status['maximum_age_seconds'])}"),
                (
                    "quality score",
                    f"{_text(status['quality_score'])} (minimum {_text(status['minimum_quality_score'])})",
                ),
            ]
        )
    elif sla["state"] != "ok":
        text += f"observed SLA: {sla['state']}: {sla['reason']}\n"
    else:
        text += f"observed SLA: {sla['reason']}\n"
    if profiles["state"] != "ok":
        return text + f"profile statistics: {profiles['state']}: {profiles['reason']}\n"
    text += f"\nprofile statistics (from OpenMetadata's profiler, latest {_text(profiles['as_of'])})\n"
    for profiled in profiles["tables"]:
        flag = "  STALE: older than the daily refresh, report it as old" if profiled["stale"] else ""
        text += (
            f"\n{profiled['name']}: {_number(profiled['row_count'])} rows, "
            f"profiled {_text(profiled['profiled_at'])}{flag}\n"
            + table(
                ["column", "null rate", "distinct", "min", "max", "mean"],
                [
                    [
                        c["name"],
                        _percent(c["null_proportion"]),
                        _number(c["distinct_count"]),
                        _number(c["minimum"]),
                        _number(c["maximum"]),
                        _number(c["mean"]),
                    ]
                    for c in profiled["columns"]
                    if c["profiled_at"] is not None
                ],
            )
        )
    if profiles["tables_reason"]:
        text += f"profile statistics: {profiles['tables_reason']}\n"
    return text


def product_context(
    product: str = typer.Argument(..., help="The data product, as `olf product list` prints it."),
    stage: str = STAGE_OPTION,
    as_json: bool = JSON_OPTION,
    profile_file: str = PROFILE_OPTION,
) -> None:
    """Show a product's tables with column descriptions and keys, its join paths, metrics and owners."""
    body = _read(profile_file, stage_path(stage, f"products/{quote(product, safe='')}/context"))
    declared = body["declared"]
    if declared["state"] != "ok":
        _finish(body, as_json, _sections(body))
        return
    owner = declared["owner"]
    header = [
        ("product", f"{declared['name']} ({declared['domain']})"),
        ("description", _text(declared["description"])),
        ("owner", _text(owner and f"{owner['type']}:{owner['ref']}")),
        ("tier", _text(declared["tier"])),
        ("classification", _text(declared["classification"])),
        ("consumes from", _joined([f"{d['producer']} ({', '.join(d['models'])})" for d in declared["consumes_from"]])),
        ("glossary terms", _joined(declared["glossary_terms"])),
        ("sla (declared)", _sla(declared["sla"])),
    ]
    parts = [_pairs(header)]
    for dataset in declared["datasets"]:
        keys = [f"primary key ({', '.join(dataset['primary_key'])})"] if dataset["primary_key"] else []
        keys += [f"unique ({', '.join(key)})" for key in dataset["unique_keys"]]
        parts.append(
            f"\n{dataset['name']} [{_text(dataset['role'])}] {_text(dataset['table'])}\n"
            f"  keys: {_joined(keys)}\n"
            + table(
                ["column", "description", "terms", "tests"],
                [
                    [
                        c["name"],
                        _text(c["description"]).splitlines()[0],
                        _joined(c["glossary_terms"]),
                        _joined([t for t, on in (("unique", c["unique"]), ("not_null", c["not_null"])) if on]),
                    ]
                    for c in dataset["columns"]
                ],
            )
            + ("  (columns truncated)\n" if dataset["columns_truncated"] else "")
        )
    parts.append("\njoin paths (many rows to one; each proved by a dbt relationships test)\n")
    parts.append(
        table(
            ["from", "to"],
            [
                [
                    f"{j['from_dataset']}.{', '.join(j['from_columns'])}",
                    f"{j['to_dataset']}.{', '.join(j['to_columns'])}",
                ]
                for j in declared["join_paths"]
            ],
        )
    )
    parts.append("\nmetrics\n")
    parts.append(table(["metric", "type"], [[m["name"], m["metric_type"]] for m in declared["metrics"]]))
    if declared["datasets_truncated"]:
        parts.append("Datasets truncated: the product has more tables than the API returns.\n")
    for line in declared["semantic_diagnostics"]:
        parts.append(f"semantic model problem: {line}\n")
    parts.append(_published_product(body["published"]))
    parts.append(_observed_product(body["observed"]))
    _finish(body, as_json, "".join(parts) + "\n" + _sections(body))
