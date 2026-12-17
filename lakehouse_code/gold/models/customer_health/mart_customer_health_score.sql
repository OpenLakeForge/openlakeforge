with accounts as (
    select
        account_id,
        account_name,
        segment,
        account_region as region,
        cast(arr as double) as arr
    from {{ ref('dim_account') }}
),

subscriptions as (
    select
        subscription_id,
        account_id,
        status,
        start_date,
        cast(monthly_recurring_revenue as double) as monthly_recurring_revenue
    from {{ ref('fct_subscriptions') }}
),

-- Silver keys subscriptions by subscription_id, so an account can hold several:
-- roll them up to the account before joining, or the mart fans out.
latest_subscription as (
    select
        account_id,
        status
    from (
        select
            account_id,
            status,
            row_number() over (
                partition by account_id
                order by start_date desc, subscription_id desc
            ) as recency
        from subscriptions
    ) as ranked
    where recency = 1
),

subscription_rollup as (
    select
        account_id,
        cast(
            sum(
                case
                    when status in ('active', 'trialing', 'past_due') then monthly_recurring_revenue
                    else 0
                end
            ) as double
        ) as monthly_recurring_revenue,
        {{ dbt.bool_or("status = 'past_due'") }} as has_past_due
    from subscriptions
    group by account_id
),

tickets as (
    select
        account_id,
        resolution_hours,
        sla_met
    from {{ ref('fct_support_tickets') }}
),

nps as (
    select
        account_id,
        score
    from {{ ref('fct_nps_responses') }}
),

ticket_rollup as (
    select
        account_id,
        cast(count(*) as bigint) as ticket_count,
        cast(avg(resolution_hours) as double) as avg_resolution_hours,
        cast(avg(case when sla_met then 1.0 else 0.0 end) as double) as sla_rate
    from tickets
    group by account_id
),

nps_rollup as (
    select
        account_id,
        cast(avg(score) as double) as avg_nps
    from nps
    group by account_id
)

select
    accounts.account_id,
    accounts.account_name,
    accounts.segment,
    accounts.region,
    accounts.arr,
    latest_subscription.status as subscription_status,
    coalesce(subscription_rollup.monthly_recurring_revenue, 0.0) as monthly_recurring_revenue,
    coalesce(ticket_rollup.ticket_count, 0) as ticket_count,
    coalesce(ticket_rollup.avg_resolution_hours, 0.0) as avg_resolution_hours,
    coalesce(ticket_rollup.sla_rate, 1.0) as sla_rate,
    coalesce(nps_rollup.avg_nps, 7.0) as avg_nps,
    cast(
        50
        + coalesce(nps_rollup.avg_nps, 7.0) * 3
        + coalesce(ticket_rollup.sla_rate, 1.0) * 20
        - coalesce(ticket_rollup.ticket_count, 0) * 2
        - case when coalesce(subscription_rollup.has_past_due, false) then 20 else 0 end
        as double
    ) as health_score
from accounts
left join latest_subscription on accounts.account_id = latest_subscription.account_id
left join subscription_rollup on accounts.account_id = subscription_rollup.account_id
left join ticket_rollup on accounts.account_id = ticket_rollup.account_id
left join nps_rollup on accounts.account_id = nps_rollup.account_id
