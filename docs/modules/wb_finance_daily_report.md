# WB Finance daily management report and weekly SPP

## Source and isolation

`Отчёты → Финотчёт ВБ` has independent `weekly` and `daily` report periods. Both
use the official `POST /api/finance/v1/sales-reports/detailed` endpoint through
the shared seller-account rate gate. Daily acquisition requests one closed
Moscow date with `period=daily`; terminal HTTP 204 is required after all pages.
An initial 204 without rows is unknown, not a zero report. The operator read
endpoint never calls Wildberries.

Daily raw snapshots are immutable and keyed by seller, date and batch. An
authoritative daily pointer selects one fully fetched batch. Operational sync
and aggregate rows carry its batch identity, source digest and row count. A
failure after raw commit can be resumed from that batch; a mismatched or
unprojected batch is not published. Daily rows do not enter weekly raw/current
views, weekly sync, Partner or Proxy consumers. `reportId` and `rrdId` remain
strings at the JSON/browser boundary, including values beyond JavaScript's
safe integer range.

The initial daily history is the 14 closed Moscow days before the first schema
initialization. This lower bound is persisted, so a delayed day cannot fall
out of a moving window. The background worker processes a bounded number of
due days per run, then follows new closed dates and retains retry state. The
`bootstrap` CLI processes up to 14 due days in one bounded invocation; it and
the timer take the same process lock, while the shared Finance API gate keeps
seller requests serialized. The canonical HTTP startup creates the daily
schema before the first GET.
Each active daily `tick`/`bootstrap` also runs the separate weekly block's
bounded latest-ten SPP refresh from acknowledged raw evidence. This does not
call Wildberries or rebuild weekly COGS; the weekly timer remains disabled.
The screen and read admission cover the latest 14 days; older stored history is
retained but is not presented as freshly checked. The latest days remain
preliminary until a second unchanged fetch. No synthetic daily report is made
by slicing a weekly report or using operational sales.

## Dated management tax

WebCore maintains the shared schedule under `Настройки → Расчёты → Налоги`.
The opening rate is 6% from 2025-12-29, followed by 8% from 2026-12-01.
An operator can add a future rate or supersede one before its start date.
A revision check, an immutable operation identity and a transaction keep
retries and simultaneous edits from creating a second change. The latest
effective rate continues until the next scheduled date.

Finance resolves the rate by operation date on signed sales less returns.
The projection checks gross sales, refunds and the resulting net separately.
A quantity-free monetary adjustment requires a full daily revenue breakdown
independent of unit-cost coverage. Only old v3 weekly aggregates lacking
daily rows can use a single rate across the entire interval. Missing evidence
leaves the affected result blank. The Partner report keeps its covered revenue
basis. Both V3 and V4 use the same calendar at the date being calculated.

Daily HTTP and weekly report reads expose `management_tax`, `profit_after_tax`,
`margin_after_tax_pct` and the rate breakdown. `profit_after_cogs` and
`final_margin_pct` retain their pre-tax meaning. Raw reports, stored cost,
the WB payout and the cycle's original daily proof stay unchanged. Older
images without a calendar keep their original projections. Reopening
a report uses the schedule without a new request to Wildberries.

## Calculation and presentation

Daily and weekly periods share the Finance row classifier, monetary formulas,
canonical channel-aware COGS resolver and operator table definitions. Daily
capitalization applies exact, capped supply-layer allocations over daily raw
history only; the weekly allocator continues over weekly raw history only.
Its dependency hash covers every authoritative daily pointer, the supply
layers and effective SKU alias mappings, including a later report containing
earlier operations. A separate cost-source fingerprint tracks the exact
operation date/SKU used by an active shared-cost snapshot. Legacy WB/FBS cost
rows and unrelated catalogue timestamps do not invalidate days calculated
from that shared source; a change to the applicable shared cost or alias does.
The economic `cost_state_hash` remains stored with each projection. Each tick
repairs all stale days in the bounded 14-day display from stored raw before
fetching new reports and again after acquisition. This repair continues across
individual corrupt days and reports an error if any remain. Read HTTP checks
dependencies without recalculating COGS.
The daily screen uses the same row order, expenses, margins, coverage meanings
and colors as the weekly screen. Missing source or cost remains missing.

The two new weekly disclosure rows are `СПП FBO, %` and `СПП FBS, %`, each the
quantity-weighted mean of valid `spp` percentages on positive gross sale rows
in Russia (`docTypeName` and `sellerOperName` both `Продажа`). A valid zero
participates in the denominator. Returns, service rows, missing/invalid SPP,
non-Russian rows and unknown/conflicting channels do not. Explicit
`deliveryMethod` FBO/FBW/FBS is used when unambiguous and DBS is excluded;
the only accepted office aliases are `Склад WB` and `Склад поставщика - везу на
склад WB`. Unknown channels remain unknown. Coverage publishes candidate,
classified, unknown and valid row/quantity counts. The projection is bounded
to the latest ten stored weeks and depends on the acknowledged weekly raw
content hash; it never triggers a weekly COGS rebuild. Older or unsupported
weeks display unavailable, not zero. SPP is informational and does not change
Finance revenue, commission, profit or COGS formulas.

Daily raw tables belong to the canonical `finance_raw` SQLite store. Normal
split-store snapshots and restores copy that complete database. The older
monolith-to-split migration handles weekly raw only and explicitly rejects a
monolith with nonempty daily raw, rather than misrouting or dropping it.
