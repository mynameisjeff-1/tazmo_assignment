# Pack A answer key

`pack-A.answer.json` is the labelled truth for Pack A. Use it to build your `eval/`.

How the Pack A metric values were computed:

- **months_covered**: calendar months with statement data (Jun to Nov 2026).
- **gross_inflow_total_pkr**: sum of every credit on the statement.
- **organic_inflow_total_pkr** (Pack A): all credits, minus deposits of cheques that were later returned unpaid.
- **avg_monthly_organic_inflow_pkr**: organic total / months_covered. Compare your `avg_monthly_inflow_pkr` to this.
- **avg_monthly_net_cash_flow_pkr**: (all credits - all debits) / months_covered.
- **inflow_volatility_cv**: population standard deviation of monthly organic inflow / its mean.
- **returned_items_count**: cheques returned unpaid.
- **top_customer_concentration**: largest single customer's share of organic inflow.

Pack A is the easy case. Matching it perfectly does not mean your system is right on the others.
