{#- Gold's tables on spec.compute.engine duckdb. dbt takes a built-in materialization only from the
    root project, so this delegates to the OpenLakeForge package's; other engines never call it. -#}
{% materialization table, adapter='duckdb' %}
  {{ return(openlakeforge_dbt.materialization_table_duckdb()) }}
{% endmaterialization %}
