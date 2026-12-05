# Leave frontend changes

Checkout: `C:/Users/Dell/OneDrive/Desktop/medical/aurix-ai-for` (repository currently named `aurix-ai-for`). L01/L02/L12: `src/services/leavesApi.ts:21` now reads the `APIResponse` returned by the common client once, rejects malformed payloads and keeps pagination metadata. L24: `src/features/leaves/components/ApplyLeaveDialog.tsx:218` uses only allocated leave types, shows missing policy and error states and avoids a fake zero. `src/features/leaves/mappers.ts:130` preserves pending and available days. `src/features/leaves/components/BalanceCards.tsx:92` displays available days and pending reservations. L25: `src/features/leaves/pages/LeavesPage.tsx:49` disables Super Admin leave queries and operational controls.

Targeted Vitest result: 43 passed, 0 failed. Whole-project TypeScript check fails on numerous unrelated modules; this remains a release gate. See [automated results](LEAVE_AUTOMATED_TEST_RESULTS.md).
