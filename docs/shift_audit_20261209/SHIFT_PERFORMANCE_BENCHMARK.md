# Shift performance benchmark

No performance benchmark was executed. Durations, query counts, memory use, and 100/1,000/5,000/10,000 employee results are intentionally not claimed.

The manager listing change moves authorization into the database query before `COUNT` and pagination. This is a query correctness change; measured scalability remains unknown. Reassignment currently loads affected assignment and roster rows, so large tenant workload measurements are required before release.
