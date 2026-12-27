# Order Data Cleaning & Forensic Report

- **Source file:** `FDE data pack/fde-data-pack/orders.csv`
- **Physical file lines:** **186** (1 header line + **185** CSV data rows)
- **Unique composite keys `(tenant, order_id)`:** **184**
- **Loaded order rows (excl. rejected, exact dups, conflicting keys):** **183**
- **Cross-tenant `order_id` collisions:** **61** (`ORD-1000`..`ORD-1059` in all 3 brands + `ORD-2001` in `aurora` & `bytekart`)

## Classification Breakdown (CSV data rows)
| Classification | Rows |
|---|---:|
| `clean` | 20 |
| `duplicate_exact` | 1 |
| `fixed` | 136 |
| `rejected` | 1 |
| `undecided_quarantine` | 27 |

## Format Normalizations Applied (raw values preserved)
- **Phone formats normalized to E.164 lookup attribute (`+8801XXXXXXXXX`):** {'+880...': 51, '017XX-XXXXXX': 48, '017XXXXXXXX': 51, '880...': 35}
- **Date formats parsed day-first to ISO `YYYY-MM-DD`:** {'D Mon YYYY': 46, 'DD/MM/YYYY': 61, 'YYYY-MM-DD': 77, 'invalid:31/11/2026': 1}
- **Identity note:** Normalized phone numbers are stored strictly as unverified lookup attributes. No customers were silently merged based on phone numbers during ingestion.

## Exact Duplicate Composite Keys (flagged, provenance retained)
- `aurora/ORD-1010` — physical lines `[12, 182]`, CSV data rows `[11, 181]`: All raw fields match identically; kept 1 canonical record with full line provenance.

## Conflicting Composite Keys (quarantined, no winner chosen)
- None

## Rejected Rows (not loaded into active `orders`)
- `bytekart/ORD-1010` (physical line `72`, CSV data row `71`): `['invalid_calendar_date:31/11/2026']` — raw date `31/11/2026`

## Undecided / Quarantined Rows (loaded with explicit quality flag; auto-mutations blocked)
- **Blank status:** **26** unique orders (**27** raw CSV rows incl. duplicate `aurora/ORD-1010`).
- **Non-positive totals:**
  - `aurora/ORD-1005` (physical line `7`, CSV data row `6`): `['non_positive_total_bdt:-13600']`

## Potential Near-Duplicates (retained separately, flagged for ops review)
- `bytekart` orders `['ORD-1014', 'ORD-1015']` (physical lines `[76, 77]`, CSV data rows `[75, 76]`): +8801763241552 — 3x 27-inch monitor = BDT 73500 on 2026-12-05 (statuses: ['<blank>', '<blank>'])
- `bytekart` orders `['ORD-1050', 'ORD-1056']` (physical lines `[112, 118]`, CSV data rows `[111, 117]`): +8801768202938 — 2x Wireless earbuds = BDT 4700 on 2026-12-17 (statuses: ['delivered', 'delivered'])

## Unit Price Consistency Check
- `aurora:Cotton kurti`: {'1450': 18}
- `aurora:Denim jacket`: {'2900': 22}
- `aurora:Jamdani saree`: {'6800': 21}
- `bytekart:27-inch monitor`: {'24500': 23}
- `bytekart:Power bank`: {'1600': 21}
- `bytekart:Wireless earbuds`: {'2350': 17}
- `greenleaf:Chinigura rice 5kg`: {'820': 23}
- `greenleaf:Honey 500g`: {'650': 18}
- `greenleaf:Mustard oil 1L`: {'340': 20}
