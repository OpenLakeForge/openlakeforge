import datetime
import uuid
from pathlib import Path
from typing import Any

import pytest

dlt = pytest.importorskip("dlt")

from openlakeforge_runtime.bronze_dlt import MAX_NESTED_LISTS, bronze_pipeline, load_dlt_source  # noqa: E402

_STAGE = {"OPENLAKEFORGE_STAGE": "prod", "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET": "lakehouse-prod-bronze"}


def test_the_pipeline_is_named_for_stage_and_source_so_stages_never_share_state() -> None:
    dev = bronze_pipeline("orders", environ={**_STAGE, "OPENLAKEFORGE_STAGE": "dev"})
    prod = bronze_pipeline("orders", environ=_STAGE)

    assert (dev.pipeline_name, prod.pipeline_name) == ("dev__orders", "prod__orders")
    assert prod.dataset_name == "orders"
    assert dev.pipelines_dir != prod.pipelines_dir


def test_the_destination_is_the_stage_bronze_bucket() -> None:
    pipeline = bronze_pipeline("orders", environ=_STAGE)

    assert pipeline.destination.destination_name == "filesystem"
    assert pipeline.destination.config_params["bucket_url"] == "s3://lakehouse-prod-bronze"


def test_bucket_url_replaces_the_bucket_but_not_the_stage_in_the_pipeline_name(tmp_path) -> None:
    pipeline = bronze_pipeline("orders", environ=_STAGE, bucket_url=tmp_path.as_uri())

    assert pipeline.pipeline_name == "prod__orders"
    assert pipeline.destination.config_params["bucket_url"] == tmp_path.as_uri()


@pytest.mark.parametrize("missing", ["OPENLAKEFORGE_STAGE", "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET"])
def test_a_stage_that_does_not_set_its_bindings_fails_naming_them(missing: str) -> None:
    environ = {key: value for key, value in _STAGE.items() if key != missing}

    with pytest.raises(RuntimeError, match=missing):
        bronze_pipeline("orders", environ=environ)


def test_whitespace_only_bindings_count_as_unset() -> None:
    with pytest.raises(RuntimeError, match="OPENLAKEFORGE_STAGE"):
        bronze_pipeline("orders", environ={**_STAGE, "OPENLAKEFORGE_STAGE": "  "})


def test_dlt_does_not_intercept_signals_so_a_terminated_run_reaches_dagster() -> None:
    pipeline = bronze_pipeline("orders", environ=_STAGE)
    other = bronze_pipeline("customers", environ=_STAGE)

    assert pipeline.runtime_config.intercept_signals is False
    assert other.runtime_config.intercept_signals is False


def _nested(lists: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(lists - 1):
        value = [value]
    return value


def _load(tmp_path: Path, row: dict[str, Any]) -> int:
    root = tmp_path / "lakehouse_code"
    (root / "bronze" / "shop").mkdir(parents=True)
    (root / "bronze" / "shop" / "source.yaml").write_text(
        "apiVersion: openlakeforge.io/v1beta1\nkind: Source\nname: shop\ndisplayName: Shop\n"
        "description: A test source.\nstatus: planned\nresources:\n  - name: items\n",
        encoding="utf-8",
    )

    @dlt.source(name="shop")
    def shop() -> Any:
        return dlt.resource([[row]], name="items")

    bucket = (tmp_path / "bronze").as_uri()
    return load_dlt_source("shop", shop(), ("items",), environ=_STAGE, bucket_url=bucket, lakehouse_root=root)[
        "items"
    ].rows


@pytest.mark.parametrize(
    "value",
    [
        _nested(MAX_NESTED_LISTS),
        {"a": [{"b": _nested(MAX_NESTED_LISTS)}]},
        float("nan"),
        uuid.UUID(int=1),
        {datetime.date(2026, 1, 2): 1},
    ],
    ids=["lists at the limit", "an object resets the count", "nan", "uuid", "date key"],
)
def test_a_row_dlt_can_write_safely_still_loads(tmp_path: Path, value: Any) -> None:
    assert _load(tmp_path, {"id": 1, "value": value}) == 1


@pytest.mark.parametrize("value", [_nested(MAX_NESTED_LISTS + 1), {"a": [{"b": _nested(MAX_NESTED_LISTS + 1)}]}])
def test_a_row_nested_deeper_than_orjson_writes_safely_fails_the_load(tmp_path: Path, value: Any) -> None:
    with pytest.raises(Exception, match=f"more than {MAX_NESTED_LISTS} lists"):
        _load(tmp_path, {"id": 1, "value": value})
