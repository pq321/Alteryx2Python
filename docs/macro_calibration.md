# 系统 Macro 编译校准

三个 Tier 共覆盖七个官方 Macro 文件和 21 个配置。样本使用确定性的合成数据，覆盖空表、空值、重复键、字段选择、批处理控制值和多个输出锚点。

| Tier | 样本 | 配置 |
| --- | --- | --- |
| 1 | CountRecords、WeightedAvg | 混合输入、空表、分组与加权 |
| 2 | RandomRecords、SelectRecords、MultiFieldBinning | 固定种子与无种子、记录范围、等频与等宽分箱 |
| 3 | Cleanse、Imputation | 字符串修剪、空行列、默认组合、均值、中位数、固定替换 |

## 复跑

从仓库目录执行。Designer 参数使用本机实际安装路径。环境变量 ALTERYX_INSTALL_DIR 接受安装根目录或 bin 目录。

```powershell
$env:PYTHONPATH = (Get-Location).Path
$py = '.venv/Scripts/python.exe'
$designer = 'D:/Alteryx/bin/AlteryxGui.exe'

& $py scripts/macro_calibration.py scripts/macro_calibration_cases_count.json scripts/macro_calibration_cases_weighted.json --out reports/calibration-run/tier1 --designer $designer --probes
& $py scripts/macro_calibration.py scripts/macro_calibration_cases_tier2.json --out reports/calibration-run/tier2 --designer $designer --probes
& $py scripts/macro_calibration.py scripts/macro_calibration_cases_cleanse.json scripts/macro_calibration_cases_imputation.json --out reports/calibration-run/tier3 --designer $designer --probes
```

校准脚本递归复制并重命名官方宏，让副本进入通用 Macro 解析路径。Phase 1 保存节点图和按调用层级记录的流数据。Phase 2 从同一工作流编译，并在隔离的 Python 进程运行生成的 transform 函数。每个 Tier 的 SUMMARY.md 链接对应的 package、输出和差异。Designer 副本与运行证据保存在 reports 目录。

内部探针使用独立的 Designer 画布。校验该画布与基准画布的最终输出一致后，脚本才比较内部锚点。Action 和 Interface 控件通过配置绑定与执行分支验证。探针目前覆盖单次 Batch 调用，多次调用的逐批取证需要独立导出。报告分别记录值比较与物理 schema 的验证状态。

## 已验证的通用规则

- 已绑定的 Action 可确定 Detour 方向。剪除依赖不活动锚点的分支后，优化器在相同容器作用域内把单入口的 Detour 和 DetourEnd 收敛为直通边。
- 每条 Batch 控制记录绑定多个 ControlParam。生成模块保留多个输出锚点，并按模块调用嵌套宏。直接字段列表更新与直通分支组成的子图可以变为字段选择和 Pandas 变换。
- 私有的有序 Count、字面量零、Union 与 First(1) 子图可以收敛成一次行数计算。固定而可求值的 DynamicReplace 规则表可以直接编译为表达式。

## 化简边界

- Cleanse 默认组合把同一批次的多个控制值转换为字段列表、选择列表和类型转换配置。这一结构需要通用的类型化字段契约，生成代码才能省去 XML 接线。Trim 和删除空行列已独立验证最终输出。
- Imputation 的嵌套动态元数据仍缺少部分字段类型与名称绑定。Phase 2 当前会报告结构化 Action 限制。
- 无种子的 RandomRecords 需要跨运行的抽样验收契约。固定种子当前能逐行比较，现有 Python 实现的种子解释和抽样算法有兼容性差异。
- MultiFieldBinning 的现有 Python 实现使用不同的分箱列契约。报告保留了两侧输出及差异。
