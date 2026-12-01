# AMP YXDB probe notes (2026-12-01, Designer 2025.1.2, AMP engine)

All files produced on this machine through scheduled-task launch + Ctrl+R (run_probes.ps1 in
E:\tmp\amp_probe\yx), workflow property <RunWithE2 value="True" />, Db File Output FileFormat="19".
SHA-256 prefixes (first 16 hex digits) recorded right after the runs:

| file | bytes | LastWriteTime (local) | sha256[:16] | workflow |
|------|-------|-----------------------|-------------|----------|
| amp_out.yxdb   | 680    | 11:46:48 | (lead's run) | E:\tmp\amp_probe\make_amp.yxmd  <- src.csv |
| delta_out.yxdb | 541    | 11:56:30 | (lead's run) | E:\tmp\amp_probe\delta.yxmd    <- delta.csv |
| types_out.yxdb | 1753   | 12:33:27 | 7DCCA7902F359B1A | types.yxmd (TextInput -> Select -> DbFileOutput) |
| bulk_out.yxdb  | 98662  | 12:34:05 | 15375AAD01BFB79C | bulk.yxmd (3000 rows; big strings truncated to 254 by the Select, so no indirect values here) |
| blob_out.yxdb  | 487    | 12:34:46 | 927A11FE6CF9CDE4 | blob.yxmd (TextInput -> BlobConvert Hex->Blob) |
| delim_csv_out.yxdb | 490 | 12:35:22 | 1F5687ED64BF8DC7 | delim.yxmd (DbFileInput FileFormat="0", no Delimeter, .csv) |
| delim_tsv_out.yxdb | 289 | 12:35:22 | A16728F1408B0138 | delim.yxmd (same, .tsv) |
| big_out.yxdb   | 9451053 | 12:41:46 | 4BBACA668701EB15 | big.yxmd (36 000 rows; 3 packets; 5 indirect values) - not committed, lives in E:\tmp\amp_probe\yx |

Generator scripts: gen_workflows.py (types/bulk/blob + *_expected.json), gen_big.py (big + big_expected.json).
The expected-value tables in test_yxdb_amp.py were checked against the *_expected.json plaintext; engine-side
conversion effects (NULL for failed conversions, '?' for non-ANSI characters in V_String, truncation of sub-second
Time to whole seconds) are asserted as observed.

`fixed-and-long-text.yxdb` is the 4,013-byte AMP Designer output of
`reports/rea_evidence/m2_browse_everywhere/long-text-targeted/node2-anchor1.yxdb`.
Its SHA-256 is `ec233c246494fc90b5972c096490e8147388c197a49c9b11b5b577b89abb5261`.
The targeted probe records the actual output of Formula 2, including fixed
String and WString, a 40,000-character V_WString, and a null row. The original
workflow, Designer receipt, and exact comparison are in the M2 evidence folder.
