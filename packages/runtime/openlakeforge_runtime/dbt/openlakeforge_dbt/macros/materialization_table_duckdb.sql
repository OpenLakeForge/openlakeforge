{#- spec.compute.engine duckdb: DuckDB runs the model and the duckdb_iceberg plugin commits it to Polaris
    with PyIceberg, as one Iceberg transaction. DuckDB's own Iceberg writer has no CREATE OR REPLACE, so
    dbt-duckdb's table materialization cannot rebuild a Gold table. dbt takes a built-in materialization
    only from the root project, so the Gold project's macros/materialization_table_duckdb.sql calls this. -#}
{% materialization table, adapter='duckdb' %}
  {%- set target_relation = this.incorporate(type='table') -%}
  {{ run_hooks(pre_hooks) }}
  {#- Binds the model first, so an SQL error fails here, before the catalog is touched. -#}
  {% call statement('main') -%}
    describe ({{ sql }})
  {%- endcall %}
  {%- set column_docs = {} if config.persist_column_docs() else none -%}
  {%- if column_docs is not none -%}
    {%- for name, column in model.columns.items() -%}
      {%- do column_docs.update({name: column.description}) -%}
    {%- endfor -%}
  {%- endif -%}
  {%- set description = model.description if config.persist_relation_docs() else none -%}
  {% do adapter.store_relation('duckdb_iceberg', target_relation, [], '', 'iceberg',
       {'sql': sql, 'description': description, 'column_docs': column_docs}) %}
  {{ run_hooks(post_hooks) }}
  {% do adapter.commit() %}
  {{ return({'relations': [target_relation]}) }}
{% endmaterialization %}
