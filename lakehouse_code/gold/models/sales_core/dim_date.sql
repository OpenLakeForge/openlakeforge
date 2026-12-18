-- The company calendar: one row per day of fiscal years FY2024 to FY2030. The fiscal year starts on
-- 1 February and is named after the calendar year it starts in (FY2026 runs 2026-02-01 to 2027-01-31).
with days as (
    select cast({{ dbt.dateadd('day', 'cast(generated_number as integer) - 1', "date '2024-02-01'") }} as date) as calendar_day
    from ({{ dbt.generate_series(2557) }}) as numbers
),

fiscal as (
    select
        calendar_day,
        cast(case when month(calendar_day) >= 2 then year(calendar_day) else year(calendar_day) - 1 end as integer) as fiscal_year,
        -- floor(): DuckDB divides integers to a fraction and its cast rounds it; Trino divides to an integer.
        cast(floor(((month(calendar_day) + 10) % 12) / 3) + 1 as integer) as fiscal_quarter
    from days
)

select
    calendar_day as date_day,
    cast(year(calendar_day) as integer) as calendar_year,
    cast(month(calendar_day) as integer) as calendar_month,
    fiscal_year,
    fiscal_quarter,
    'FY' || cast(fiscal_year as {{ dbt.type_string() }}) || '-Q' || cast(fiscal_quarter as {{ dbt.type_string() }}) as fiscal_quarter_label,
    fiscal_year * 4 + fiscal_quarter as fiscal_quarter_seq
from fiscal
