# Batch macro Group By Designer captures

Alteryx Designer 2025.1.2.165 generated the CSVs from the saved caller and macro.
Define `Control=Desk` and `Trades=Region` in the caller to send only matching
trade rows to each invocation. The test uses the same caller and applies the
input changes listed below.

| CSV | Caller variation |
| --- | --- |
| `designer-grouped.csv` | Saved caller and macro |
| `designer-ungrouped.csv` | No Group By binding. The identical macro body uses the `.yxmcbatch` filename. |
| `designer-repeated.csv` | Control rows are West, East, West. |
| `designer-null.csv` | Control rows are East, null, West. The second trade has a null Region. |
| `designer-empty.csv` | Control has its declared field and zero rows. |

The comparison covers CSV field values and row order. Designer quotes the
empty Formula result in the null-key capture. The generated package uses
different CSV quoting for that empty field.
