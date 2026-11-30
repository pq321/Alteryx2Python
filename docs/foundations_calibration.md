# 表达式、文件 I/O 与通配符迁移

表达式运行时、审计与 Python 生成器共享 lexer、parser 和函数注册表。Phase 2 通过 SourceLinker 打包实际使用的标量函数，并为常见字符串、类型检查和成员测试生成 Pandas 代码。

| 分类 | 支持范围 |
| --- | --- |
| 语法 | 行注释、块注释、`NOT`、`IN`、`NOT IN`、`<>`、`^`、`%`、`#日期#`、`#日期 时间#`、科学计数法 |
| 检查与类型 | IsNull、IsEmpty、IsNumber、IsInteger、IsString |
| 字符串 | Length、Left、Right、Substring、FindString、Contains、StartsWith、EndsWith、Trim、TrimLeft、TrimRight、StripQuotes、Uppercase、Lowercase、TitleCase、Replace、ReplaceChar、ReplaceFirst、ReverseString、PadLeft、PadRight、CountWords、GetWord、CharFromInt、CharToInt、REGEX_Match、REGEX_Replace、REGEX_CountMatches、EscapeXMLMetacharacters、MD5_ASCII、MD5_UTF8、MD5_UNICODE、UuidCreate |
| 转换 | ToNumber、ToString、ToDate、ToDateTime、BinToInt、IntToBin、HexToNumber、NumberToHex |
| 日期时间 | DateTimeNow、DateTimeToday、DateTimeStart、DateTimeAdd、DateTimeDiff、DateTimeFormat、DateTimeParse、DateTimeTrim、DateTimeYear、DateTimeMonth、DateTimeDay、DateTimeHour、DateTimeMinutes、DateTimeSeconds、DateTimeFirstOfMonth、DateTimeLastOfMonth、DateTimeToLocal、DateTimeToUTC |
| 数学 | Abs、Ceil、Floor、Round、Mod、Pow、Sqrt、Exp、Log、Log10、Sign、Pi、Rand、RandInt、Min、Max、MinIDX、MaxIDX、Average、Bound |
| 条件与系统 | IIF、Switch、Null、GetEnvironmentVariable、FileAddPaths、FileExists、FileGetDir、FileGetExt、FileGetFileName、FileGetFileNameWithExt |
| 金融 | FinancePMT、FinanceFV、FinancePV、FinanceNPER、FinanceRate、FinanceIRR、FinanceMIRR、FinanceNPV、FinanceXNPV、FinanceXIRR |

原生校准以 Designer 2025.1.2.165 为基线。源码兼容语法 `<>`、`^`、`%` 和 `#日期#` 有 Python 回归用例，Designer 画布使用 `!=`、`Pow`、`Mod` 和日期函数。Designer 2025.1 对 `FileGetFileNameWithExt` 的探针返回了未知函数。金融对拍使用三笔现金流验证 `FinanceIRR`，该版本拒绝过两笔现金流的探针。时间、环境和随机函数的结果依赖运行条件。

## 文件格式

| 方向 | 格式 |
| --- | --- |
| 输入 | CSV、TSV、TXT、XLSX、XLSM、XLS、YXDB、JSON、Parquet |
| 输出 | CSV、TSV、TXT、XLSX、XLSM、JSON、Parquet |
| 可选依赖 | 旧版 XLS 使用 `xlrd`，Parquet 使用 `pyarrow`，部分金融公式使用 `numpy-financial` |

Excel 写出支持替换工作簿、覆盖工作表或 A1 范围、追加、新建工作表、零行抑制和表头设置。覆盖与追加沿用底表快照，Designer、Phase 1 和 Phase 2 各自写入。XLSM 写入保留现有 `xl/vbaProject.bin`，工作簿对拍比较工作表结构和单元格。Designer 2025.1 覆写绝对工作表关系会产生重复的 `xl/` ZIP 路径，校准夹具使用 Excel 常见的相对关系。

通配符按文件名及路径排序，支持 `SearchSubDirs`。迁移先解析 `%User.*%`，再冻结匹配文件及其哈希，保留相对子目录，并把相对模式写入交付配置。`OutputFileName="FileName"` 的 Designer 样本返回文件名主体。

## 复跑

```powershell
.venv/Scripts/python.exe -m scripts.calibrate_foundations --out reports/foundations-run --designer D:/Alteryx/bin/AlteryxGui.exe
.venv/Scripts/python.exe -m pytest -q
```

校准脚本生成三张表达式画布和两张文件迁移画布。查看 `comparison.json` 的 Designer 回执与双阶段比较，文件场景另有节点级比较和独立包输出。真实 Designer 匹配覆盖两类通配输入、XLSM 覆写、表达式类型和 NULL 行为、日期边界、字符串操作以及金融样本。全表按实现覆盖列出，逐函数的边界校准仍可用画布扩展。

[Alteryx 日期时间函数](https://help.alteryx.com/designer/current/en/functions/datetime-functions.html) · [Alteryx 金融函数](https://help.alteryx.com/designer/current/en/functions/finance-functions.html)
