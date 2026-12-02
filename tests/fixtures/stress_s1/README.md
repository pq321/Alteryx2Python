# Session 1 I/O fixtures

The settlement case keeps three volume rows and three hand-picked trades. It
includes a BOM, a blank physical record, a multiline note, escaped quotes,
trailing spaces, leading-zero IDs and two reference file delimiters.

The monthly close case uses two CSV and two XLSX submissions, a PNG attachment
and a styled two-sheet workbook. The XLSM seed was built from scratch with
XlsxWriter and contains its example VBA project. Tests inspect the workbook
archive and compare the project bytes. The BSD notice is in
[LICENSE-XLSXWRITER.txt](LICENSE-XLSXWRITER.txt). [XlsxWriter macro example](https://github.com/jmcnamara/XlsxWriter/tree/main/examples)

The expected values are stated in the tests. Designer parity requires a fresh
run and its native output and Browse Everywhere receipts.
