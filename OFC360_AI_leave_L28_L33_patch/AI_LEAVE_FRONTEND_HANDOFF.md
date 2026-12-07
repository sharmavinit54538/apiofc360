# Frontend handoff

- Detail request for an out-of-scope employee now returns 404; manager views receive `reason: "Restricted to HR and the employee."` and `rejection_reason: null`.
- Pending queue entries have `recommendation: MANUAL_REVIEW_REQUIRED`, `confidence_score: null`, `analysis_source: DETERMINISTIC_ONLY`, and `final_approval_required: true`.
- `/ai/leave/analyze` uses `RECOMMEND_APPROVAL`, `RECOMMEND_REJECTION`, `MANUAL_REVIEW_REQUIRED`, or `ANALYSIS_UNAVAILABLE`. Provider failure is a successful transport response with `analysis_source: UNAVAILABLE`; the UI must label it unavailable, never approved.
- Forecast fields distinguish confirmed absences, pending requests, and predicted additional employee-day equivalents. `status` is `FORECAST_AVAILABLE`, `OBSERVED_ONLY`, or `INSUFFICIENT_DATA`. Workforce and shortage fields remain null where the available schedule data cannot support them. Date queries accept `days_ahead`, or `start_date` and `end_date`; `group_by` accepts daily, weekly, monthly.
- Availability adds `target_date`, scheduled capacity, fractional available capacity, approved full/half day counts, pending impact and projected percentage. Null percentage means no scheduled capacity. Trends default to approved requests and accept date, employee, leave type, status, location, reporting manager, and grouping filters.
