# Alteryx2Python 契约驱动重构与单主干多平台编译器执行文档

> **目标读者**：负责落地实施的 AI Coding Agent（GPT / Codex）与项目维护者。  
> **适用基线**：Alteryx Designer `2025.1.2.165`，仓库基线 `e790fd7` 及当前工作区未提交成果（`yxdb_amp.py`、`browse_everywhere.py`、`installed_inventory.py`、`schema_sources.py`、`schema_formats.py`、`docs/contracts/`）。

---

## 1. 架构定位与核心决策（执行前必读）

### 1.1 Alteryx 内部三类组件的真实职责

| 组件 | 真实角色 | 对本项目的意义 |
| :--- | :--- | :--- |
| **Designer GUI 层**<br>(`*PluginsGui.dll`, `HtmlPlugins`, `AlteryxGuiToolkit.dll`, `SrcDataWrap2.dll`) | **配置 Schema 写入端** | 决定 `<Configuration>` XML 的所有键名、枚举域、类型和默认值。用于提取**离线静态配置契约**。 |
| **Classic (`AlteryxEngine.dll`) 与 AMP (`AlteryxE2.dll`)** | **真正的工作流编译核心 + 运行时引擎**（两代并存，单条流二选一） | 负责工作流加载与构图前端（`ParseWfAndProps` → `ApplyActions` → `ReplaceConsts` → `BuildNodes`/`BuildMacro` → `BuildConnections`），并驱动三大执行后端：**工具插件**（`AlteryxBasePluginsEngine.dll` / AMP 内置插件）、**表达式编译器**（`Formula2`）、**文件格式与数据交换层**（`SrcLib`/`SrcDataWrap2`/`AyxData`）。这是我们编译器前端与 IR 必须精确复现的核心语义。 |
| **Browse Everywhere**<br>(`.yxbe` / `.yxbe2`, `STATUS_BrowseEverywhereFileName` 70/71) | **运行时观测/录像旁路（非编译核心）** | 不参与任何配置解析或业务计算，仅在 Designer GUI 执行时把每个锚点流过的数据录进缓存文件。它在本项目中**仅作为校验真值源（Oracle）**，用于取代全图 `DbFileOutput` 探针注入与二次导出。 |

### 1.2 核心架构转型：废除“Phase 1 / Phase 2 双引擎并立”，统一为单主干多平台编译器

旧架构同时维护两套完全独立的执行实现——**Phase 1（`alteryx2python/tools/` 解释器）**和 **Phase 2（`alteryx2python/generator/` 原生代码生成器）**——导致双倍开发维护税、两层不一致以及多余的 `Designer ↔ Phase 1 ↔ Phase 2` 中间比对。

既然已转向**基于 REA 逆向契约的全量精确解析**，新架构正式切换为工业标准的 **单主干多平台编译器（LLVM 模式）**：

```text
Alteryx (.yxmd / .yxwz / .yxmc)
  │
  ▼  Stage 1: Front-End（契约驱动解析 · Action/常量/Macro 展开 · Contract Audit）
  ▼  Stage 2: Canonical Typed IR（唯一核心中间表示：~15 个强类型算子 + 未降级 Formula2 AST）
  │
  ├── [-O0 调试/对账编译模式] 关闭跨节点融合 + 注入可选轻量 trace(node_id, anchor, df)
  │     └── 直接与 Designer (BrowseEverywhere / 最终输出) 逐锚点一步到位对账
  │
  └── [-O2 交付/优化编译模式] IR 死分支剪枝 · 系统 Macro 折叠 · 常量传播 · 算子融合
        ├── Backend A: Native Python（transforms.py 纯计算 + 可插拔 IOAdapter）
        │              └─ 换 Adapter 即可无缝运行在 Local FS / Fabric Python Notebook / Databricks Python
        ├── Backend B: PySpark + Delta（一套核心覆盖 Microsoft Fabric Spark & Databricks）
        └── Backend C: Power BI / Reporting 切分器（上游出 Gold 表 + 下游出 Semantic Model 骨架）
```

**关于旧 Phase 1 的退场政策（只退不进，零风险平滑过渡）**：
1. **立刻冻结旧 Phase 1（`alteryx2python/tools/`、`native_runner.py` 等）**：从本计划启动起，**所有新提取的契约、新表达式函数、新文件格式、新工具配置分支，严禁再写双份**，全部直接落到 **`Front-End → Canonical Typed IR → Target Backend`** 单一主干。
2. **用 `-O0` 调试模式 + 黄金夹具取代 Phase 1 的全部职责**：
   - 逐节点定位差异：用 Target Backend 的 `-O0` 模式直接对账 Designer `BrowseEverywhere`（从 `Designer ↔ Phase 1 ↔ Phase 2` 简化为 **`Designer ↔ Target Backend`**）；
   - 跨平台语义校验基准：统一使用 `tests/fixtures/native_contracts/*.json`（Designer 实跑记录的输入与黄金真值），Python / Fabric / Databricks 所有后端共用同一套黄金基准；
   - 动态路径（`DynamicInput` / 通配符）：由 Target Backend 在运行时原生执行，不再靠跑一遍 Phase 1 收集 `runtime_facts`。
3. **保留只读兼容直至 M4 收口**：在 Top 35 核心工具全部迁完并在主干通过 Designer 验收前，不盲目删除老 `tools/` 目录以免击穿历史测试；待 M4 收口验证后，将旧 Phase 1 标记退役或归档移除。

### 1.3 不可违反的工程铁律

1. **离线取证与运行时彻底解耦**：REA、`ilspycmd`、Designer GUI、`SrcLib.dll`、`SrcUtils_DotNet.dll` **只能用于本机契约提取与对账验证**；产出的契约 JSON（`docs/contracts/*.json`、`docs/coverage/schemas/*.json`）、编译器与生成的目标包必须保持 **100% 纯 Python、零私有 DLL / 逆向工具依赖**，确保公司内网及云端环境可直接运行。
2. **双证纪律（Evidence Discipline）**：契约中的每条规则必须标注 `confidence`：
   - `proven`：静态证据（REA/IL/DLL 注册表）+ Designer 实跑样本双证确认；
   - `static_only`：仅来自静态分析，尚未经样本实跑验证；
   - `observed_only`：仅在样例 XML 中观察到，尚未确认合法全集。
3. **禁止静默假绿（No False Greens）**：`BrowseEverywhere` 发生行数截断（`DataLimitExceeded`）、磁盘空间不足跳过缓存（>= 25% 剩余空间阈值）、字段截断或遇到未验证字段类型时，**必须显式返回 `incomplete`**，绝不允许静默判 `match`。
4. **禁止按工具/Macro 名称写死特判**：所有 Macro 化简、配置解析与算子优化必须基于通用规则与契约驱动。
5. **禁止继续往冻结的 Phase 1 叠加双份实现**：新契约能力统一沉淀在 `Front-End + Canonical Typed IR + Target Backends`。
6. **严禁触碰用户未追踪本地文件**：不要修改或提交 `examples/Input/`、`examples/ubs_trading_benchmarks/01_equities_fx_recon/desk_pnl_daily_report.html`、`trade_recon_pack.xlsx*`。

---

## 2. 当前逆向与解析完成度盘点（现状基线，禁止误判已完成）

### 2.1 各子系统真实完成度

| 子系统 / 目标二进制 | 当前完成度 | 已完成内容（直接复用） | **尚未完成（必须在后续里程碑补齐）** |
| :--- | :---: | :--- | :--- |
| **1. 工具 GUI 写入端**<br>(`*PluginsGui.dll`, `AlteryxGuiToolkit.dll`, `HtmlPlugins`) | **~15% 精抽**<br>（其余仅粗扫） | - 粗扫盘点全量 **194** 个已安装工具（`installed-contracts.json`）；<br>- REA 抽了 3 个 GUI DLL 共 58 个 `Configure` 类原始 CIL；<br>- 仅 **14 个工具**沉淀为精确契约（[base_tools.json](contracts/base_tools.json)）。 | **191 / 194 个工具仍存在 1,736 条 `unresolved_configuration_paths`**；大量高频工具（`RegEx`, `DateTime`, `MultiRowFormula`, `MultiFieldFormula`, `Dynamic*`, `RecordID`, `Sample`, `Unique`, `TextToColumns`, `GenerateRows`, `Tile`, `Rank`, `ControlContainer` 等）尚未进入精确契约。 |
| **2. 工具引擎执行端**<br>(`AlteryxBasePluginsEngine.dll` + `AlteryxE2.dll` 工具插件) | **< 5%** | 仅对极个别点做了指令级逆向 + 实跑：`AppendFields` `CartesianMode` 16 行阈值（`0x180036f95`）、`FindReplace` Classic 真值表、`RegEx` Tokenize、`MultiRowFormula` 边界。 | **绝大多数工具的引擎读取端与算法分支尚未逆向**：Classic `Alteryx*` 入口与 AMP 对应实现如何读取 XML、缺省值兜底、边界报错、Classic vs AMP 语义差异几乎均为空白。 |
| **3. Classic 引擎本体**<br>(`AlteryxEngine.dll`) | **未完成**<br>（仅摸到入口） | 确认导出入口 `AlteryxRunModule*`/`AlteryxRunWizard*`，及 BrowseEverywhere 3 个 XML 键（`TestBE`/`AnchorLimit`/`BEFilePath`）。 | **工作流编译前端完全未解析**：XML 加载 → Action 执行 → 常量展开 → Macro 递归实例化 → 容器禁用/控制 → 节点构图顺序尚未通过 REA 反编译证实。 |
| **4. AMP 引擎本体**<br>(`AlteryxE2.dll`, `e2Cdf.dll`) | **局部完成**<br>（仅通 YXDB） | - **AMP `.yxdb` 磁盘格式**已完整逆向并落地 [yxdb_amp.py](../alteryx2python/yxdb_amp.py) + 接入 `runner.py`（已消灭二次导出）；<br>- 仅通过导出表定位了编译前端符号名（`ParseWfAndProps`, `ApplyActions`, `ReplaceConsts`, `BuildNodes`, `BuildConnections`, `BuildMacro`, `RunCdf`）。 | **仅看到符号名，未反编译内部实现**：前端各步骤的精确先后与交互、AMP vs Classic 工具语义差异、`ControlContainer` 虚拟上下文调度、以及 `e2Cdf.dll` 触发条件均未完成解析。 |
| **5. 表达式编译器 `Formula2`**<br>(`SrcLib.dll`, `AlteryxE2.dll`, `SALib`) | **~15%** | 已提取字符串表；完成 30 条聚焦边界校准（[formula_2025_1.json](../tests/fixtures/native_contracts/formula_2025_1.json)）；已准备 `E:\tmp\semantics_probe\p01`–`p05`。 | **语法规则、完整内置函数注册表、Null 传播、类型提升与舍入规则尚未完成系统逆向与实跑**，`expression_semantics.json` 仍空白。 |
| **6. 文件格式与数据交换层**<br>(`SrcLib.dll`, `SrcDataWrap2.dll`, `AyxData.dll`) | **~50%** | 已通 [schema_formats.py](../alteryx2python/parity/schema_formats.py)（`DWC_GetNamedFormatSpecificOptions`）读取 7 种格式 FSO；已抽 `SrcDataWrap2.dll` 363 条 `Option` 字面量。 | `AyxData.dll` 完整 `FileFormat` 编号↔名称注册表尚未完整导出证实（此前样例仅观察到 10 个编号，`56=xlsm`/`54=json` 等仍待注册表级实证）。 |
| **7. Browse Everywhere**<br>(`.yxbe` / `.yxbe2`, `AlteryxGuiToolkit.dll`) | **~30%**<br>（v0 原型） | [browse_everywhere.py](../alteryx2python/parity/browse_everywhere.py) + [read_browse_everywhere.ps1](../scripts/read_browse_everywhere.ps1) 已跑通 3 节点 Classic/AMP 原型、14,000 行上限检测与 RegEx Tokenize；`runner.py` 已有 `probe_targets`。 | 仅支持 `Bool`/`Int`/`String` 3 类；手动指定缓存路径；长字符串是否磁盘截断、Macro/ControlContainer 寻址、`.yxwz` 行为均未实证；尚未接入主采集架构，且目前仍对比旧 Phase 1 而非 Target Backend。 |

### 2.2 REA 逆向边界策略（什么必须全量逆向，什么分层推进）

使用本机 `E:/Automation/rea`（配合 `ilspycmd` / Capstone / Ghidra）时，严格遵守**“4 大引擎基座全量逆向 + 194 工具分层逆向”**策略，避免无差别反编译冷门插件导致算力耗尽：

1. **必须用 REA 全量解析的 4 个核心基座**：
   - **Classic 引擎编译前端**（`AlteryxEngine.dll`）
   - **AMP 引擎编译前端与调度器**（`AlteryxE2.dll` + `e2Cdf.dll` 入口判定）
   - **表达式编译器 `Formula2`**（`SrcLib.dll` + `AlteryxE2.dll` + `SALib`）
   - **文件格式与数据交换层**（`AyxData.dll` + `SrcLib.dll` + `SrcDataWrap2.dll`）
2. **194 个工具插件采用分层推进**：
   - **GUI 配置写入端**：对托管 GUI DLL 与 `HtmlPlugins` 做自动化批量提取（成本低，覆盖广）；
   - **Engine 读取与计算端**（`AlteryxBasePluginsEngine.dll` + `AlteryxE2.dll` 内置插件）：**先对 Top 35 生产高频工具做“GUI 写入端 + Classic/AMP Engine 读取端”双端 REA 精析 + 实跑校准**；其余 150+ 冷门工具（Calgary / CASS / Demographic / Spatial / In-DB / Predictive 等）仅保留盘点与 GUI Schema 索引，按实际业务命中按需逐个深挖。
3. **证据落盘规范**：所有 REA 反编译摘要、地址/符号表、调用图和常量提取统一落盘到 `reports/rea_evidence/<milestone>/`，并在 `docs/contracts/*.md` 中引用具体二进制 SHA-256、函数地址/符号与实跑样本路径。

---

## 3. 目标系统分层设计（单主干 + 多平台后端）

```text
Layer 1: 离线契约真相源 (docs/contracts/ + docs/coverage/schemas/, 版本化纯 JSON)
  ├── config_resolution_order.json   (工作流编译前端顺序: XML -> Action -> Const -> Macro -> Graph)
  ├── base_tools.json (+ 扩展工具)    (工具 <Configuration> XML 路径 / 枚举域 / 默认值 / 锚点 / 双引擎差异)
  ├── file_formats.json              (FileFormat 编号↔名 / FormatSpecificOptions 选项与默认值)
  ├── expression_semantics.json      (Formula2 语法 / 函数全集 / Null / 类型提升 / 舍入规则)
  └── binary_formats                 (Classic .yxdb / AMP .yxdb / .yxbe / .yxbe2 规格)

Layer 2: 统一编译主干 (alteryx2python/parser/ -> ir/ -> optimizer/ -> backends/)
  ├── Front-End + Contract Audit     对照 Layer 1 精确解析、展开工作流并做零漏报前置体检
  ├── Canonical Typed IR             ~15 个平台无关强类型算子 + 精确列 Schema + 未降级 Formula2 AST
  ├── IR Optimizer (-O0 / -O2)       -O0 保留 1:1 节点边界供 trace 对账；-O2 做剪枝/折叠/融合
  └── Target Backends:
        ├── python/                  [M3-M4] transforms.py (纯计算) + pipeline.py + config.yaml + IOAdapter
        │                            (local_fs.py | fabric_onelake.py | databricks.py)
        ├── pyspark/                 [M5]    一套 PySpark + Delta 核心覆盖 Fabric Spark & Databricks
        └── powerbi/                 [M5]    上游数据流与下游 Reporting 自动切分，导出 Semantic Model 骨架

Layer 3: 可插拔真值采集与验证层 (alteryx2python/parity/capture_providers.py)
  ├── OutputsOnlyCapture             [默认生产快跑] 仅沙箱重定向最终输出, 0 探针
  ├── BrowseEverywhereCapture        [零注入逐锚点] 读取 .yxbe/.yxbe2 + 强校验 HitLimit 与全类型
  ├── TargetedProbeCapture           [大表/.yxwz兜底] 仅对指定/截断锚点挂探针 + yxdb_amp.py 直读
  └── Parity Runner                  直接执行 Designer ↔ Target Backend (-O0 / -O2) 一步到位比对
```

**Python 目标后端（Backend A）的标准产物布局（计算与平台彻底解耦）**：

```text
<output_package>/
├── transforms.py        # 纯计算函数（只收/返 DataFrame，零硬编码路径、零平台耦合）
├── pipeline.py          # 编排入口（接收 RuntimeConfig + IOAdapter，支持可选 trace_hook）
├── config.yaml          # 运行参数、表/文件逻辑名、目标环境 Profile
└── adapters/
    ├── base.py          # 抽象 IOAdapter 接口（read_table / write_table / list_files / read_blob）
    ├── local_fs.py      # 本地 Windows / 共享盘实现（CSV/TSV/XLSX/XLSM/YXDB/JSON/XML）
    └── fabric_onelake.py# Microsoft Fabric Pure-Python Notebook 适配（M4 提供契约与骨架，M5 完善）
```

> **核心收益**：对占企业运营流 70%+ 的中小数据量 Alteryx 流程，仅替换 `IOAdapter` 与 `config.yaml` 即可从本地 Python 无缝切到 **Microsoft Fabric Pure-Python Notebook** 或 **Databricks 单节点 Python Job**；对大数据 ETL 与 Reporting 流，则直接从同一份优化后的 **Canonical Typed IR** 走 PySpark 或 Power BI 切分后端。

---

## 4. 分阶段执行计划（Milestone M0 – M5）

严格按顺序执行，每个里程碑必须通过对应的 **验收 Gate** 并完成独立提交后再进入下一阶段。M0–M4 为当前核心收口阶段，M5 为 M4 稳定后的多平台扩展阶段。

---

### Milestone M0：清理并固化当前工作区基线

**目标**：把当前工作区中 100+ 项未提交改动收口为干净、可回溯的提交历史，避免在脏树上继续叠大重构。

**具体任务**：
1. 运行全量测试套件（`.venv/Scripts/python.exe -m pytest`），定位并修复任何失败用例。
2. 审查当前工作区改动，排除未追踪的用户样例文件后，按模块拆分为 3–4 个原子提交：
   - Commit 1：`yxdb_amp.py` 纯 Python AMP YXDB 解码器、`yxdb_amp_format.md`、`runner.py` 集成与 `tests/test_yxdb_amp/`；
   - Commit 2：`installed_inventory.py`、`installed_contracts.py`、`schema_sources.py`、`schema_formats.py`、`docs/contracts/base_tools.*` 与 schema 刷新；
   - Commit 3：`browse_everywhere.py`、`scripts/read_browse_everywhere.ps1`、`docs/contracts/browse_everywhere.md` 与 `probe_targets`；
   - Commit 4：本次已完成的工具/表达式校准修复（Formula / FindReplace / AppendFields / RegEx / MultiRowFormula 等）与 `docs/contracts/continuation.md`。

**验收 Gate**：
- 全量 `pytest` 100% 通过；
- `git status -s` 中无已跟踪文件脏改动。

---

### Milestone M1：工作流编译前端契约（Classic vs AMP 配置解析顺序）

**目标**：使用 REA 彻底解析 Classic (`AlteryxEngine.dll`) 与 AMP (`AlteryxE2.dll`) 两个引擎的“工作流编译前端”内部实现，补齐架构图中待补实证的两块空白（Classic 构图顺序、AMP CDF 触发条件），让编译前端（`Parser + App/Action/Const/Macro Resolution`）与双引擎严格对齐。

**REA 二进制逆向清单（`E:/Automation/rea` → `reports/rea_evidence/m1_frontend/`）**：
- **目标 1 — AMP 编译前端 (`D:/Alteryx/bin/AlteryxE2.dll`)**：反编译并梳理 `KernelImpl::ParseWfAndProps`、`WorkflowContext::BuildNodes`、`BuildConnections`、`BuildMacro`、以及 `ApplyActions` / `ReplaceConsts` / `VirtualWorkflowContext`（ControlContainer）调用链与内部顺序；
- **目标 2 — Classic 编译前端 (`D:/Alteryx/bin/AlteryxEngine.dll`)**：从导出入口 `AlteryxRunModule3` / `AlteryxRunWizard3` 往下追踪等价的 XML 解析、Question/Action 改写、常量替换、容器裁剪与 Macro 展开顺序；
- **目标 3 — AMP CDF 边界 (`AlteryxE2.dll` + `e2Cdf.dll`)**：定位 `KernelImpl::RunCdf` / `RunCdfInternal` 的所有调用点，确认普通本地 `.yxmd`/`.yxwz` 何时会进入 CDF 路径（若仅云端/特定场景触发，记录证据后明确标为 out-of-scope）。

**具体任务**：
1. **Classic vs AMP 编译前端取证（REA + 实跑双证）**：
   - 基于上述 REA 反编译结果，确认双引擎在以下 5 个关键点的精确顺序与差异：
     1. Analytic App / Macro 的 `Question` 默认值与输入答案注入时机；
     2. `Action` 执行顺序（含条件 `Condition`、多 Action 作用同一 XML 节点时的先后覆盖、`UpdateRawXml` / `UpdateValue` / `UpdateValueFormula` / `UpdateSelect`）；
     3. 常量替换（`%Engine.*`、`%User.*`、`%Question.*`）发生在 `ApplyActions` 之前还是之后，未定义常量的行为；
     4. 禁用 `ToolContainer` 与动态 `ControlContainer` 对节点构图与 Macro 展开的影响；
     5. 嵌套 Macro（Standard / Batch / Iterative）内部常量与父工作流常量的作用域边界。
2. **产出契约文档与原生校准用例**：
   - 新增 `docs/contracts/config_resolution_order.md` 与机器可读的 `docs/contracts/config_resolution_order.json`（含二进制地址/符号引用）；
   - 在 `tests/fixtures/native_contracts/` 新增对应的原生校准测试（同时覆盖 Classic 与 AMP 实跑结果）。
3. **对齐前端代码实现**：
   - 检查并修复 `alteryx2python/parser/`、`alteryx2python/runtime/app_config.py`、`alteryx2python/generator/macro_sources.py` 中与实证顺序不一致的地方。

**验收 Gate**：
- `reports/rea_evidence/m1_frontend/` 保留 Classic 与 AMP 编译前端调用链与 CDF 判定证据；
- `docs/contracts/config_resolution_order.md` 与 `.json` 中所有关键顺序规则均为 `proven`；
- Classic 与 AMP 实跑校准测试、全量 `pytest` 全部通过。

---

### Milestone M2：补齐 `BrowseEverywhere` 并重构统一采集层（直连 Target Backend 对账）

**目标**：把 `BrowseEverywhere` 升级为**生产级零注入采集后端**，封装 `AnchorCaptureProvider` 三档采集抽象，并打通 **`Designer (BrowseEverywhere / Outputs) ↔ Target Backend (-O0 trace / -O2 outputs)`** 一步到位对账链路（不再绑定旧 Phase 1）。

**REA 二进制逆向清单（`E:/Automation/rea` → `reports/rea_evidence/m2_browse_everywhere/`）**：
- **目标 1 — 字段写入与截断检查 (`AlteryxE2.dll` + `AlteryxEngine.dll` + `AlteryxGuiToolkit.dll`)**：反编译 `BrowseEverywhereIncomingInterface`、`e2BrowseEverywhereMemoryMappedFileWriter`、`BrowseEverywhereMemoryMappedFileWriter` 及 `DataWrapC` 各 `GetFieldAs*` 方法，确认磁盘是否对长字符串/Blob 截断以及 `FixedDecimal` / `Date` / `Time` / `DateTime` / `Blob` 的精确无损读法；
- **目标 2 — Macro 与 ControlContainer 寻址 (`AlteryxE2.dll` + `AlteryxGuiToolkit.dll`)**：反编译 `BrowseEverywhereUtility::GetParentMacrosToolIdAndOutputName` 与 `STATUS_BrowseEverywhereFileNameEx` (71) 发射点，明确嵌套 Macro 与 ControlContainer 的精确缓存文件与锚点键格式；
- **目标 3 — 容器结构评估**：检查 `.yxbe` / `.yxbe2` 头部与块布局，评估是否可复用 `yxdb_amp.py` / `yxdb_file.py` 做纯 Python 直读。

**具体任务**：
1. **补齐 `BrowseEverywhere` 全字段类型提取与长文本实证**：
   - 在 [read_browse_everywhere.ps1](../scripts/read_browse_everywhere.ps1)（及 [browse_everywhere.py](../alteryx2python/parity/browse_everywhere.py)）中补齐所有 Alteryx 标量/二进制类型：`Bool`、`Byte`、`Int16`、`Int32`、`Int64`、`Float`、`Double`、`FixedDecimal`（必须保持精确十进制文本/Decimal，禁止经 IEEE-754 float 丢精度）、`String`、`WString`、`V_String`、`V_WString`、`Date`、`Time`、`DateTime`、`Blob`（Base64/hex）、`SpatialObj`（保留原始字节或明确标注未解码）。
   - **长字符串截断实证**：构造含 500 字符、40,000 字符长字符串和 `Blob` 的测试工作流，分别在 Classic (`.yxbe`) 和 AMP (`.yxbe2`) 跑一次，对比 `DataWrapC.GetFieldAsString()` 与原始输入：若磁盘未截断，移除误伤长文本的 `>= 254 && EndsWith("...")` 启发式拒绝；若磁盘截断，固化精确阈值与规则。
   - **类型全集实跑测试**：全类型 + `Null` + 极值（`Int64` min/max、`FixedDecimal` 负号与高小数位、午夜/跨世纪日期时间）在 Classic 与 AMP 实跑验证 100% 精确匹配。
2. **自动缓存归属（Automatic Cache Attribution）与特殊结构支持**：
   - 在 Designer 自动化运行流程（`scripts/designer_click_run.ps1` / `alteryx2python/parity/designer_evidence.py`）中自动捕获本次运行的 `.yxbe` / `.yxbe2`（含 Control Container 的 `STATUS_BrowseEverywhereFileNameEx`），在 Designer 清理临时目录前拷贝并绑定到 `case/native/`，升级 `cache_attribution` 为带时间戳与哈希校验的 `designer_captured`。
   - 实测嵌套 Macro 输出锚点寻址，以及 Analytic App (`.yxwz`) 行为（若 `RunWizard` 不产出 `.yxbe`/`.yxbe2`，支持两种可控策略：① 对 `.yxwz` 默认走 `OutputsOnlyCapture` + `TargetedProbeCapture`；② 展开答案生成静态 Debug `.yxmd` 走 `BrowseEverywhereCapture`）。
3. **重构统一采集接口 `AnchorCaptureProvider` + `-O0` Target Backend Trace 接入**：
   - 新增 `alteryx2python/parity/capture_providers.py`，统一提供三个采集后端：
     1. `OutputsOnlyCapture`：默认快路径，零探针注入，只比对最终输出文件；
     2. `BrowseEverywhereCapture`：默认逐锚点调试/校准路径，零探针注入、零二次导出，显式检出 `DataLimitExceeded` / 25% 磁盘空间跳过并返回 `incomplete`；
     3. `TargetedProbeCapture`：大表截断/`.yxwz` 兜底路径，复用 `runner.py` 的 `probe_targets` 仅对少数目标节点挂探针，直接通过 `yxdb_amp.py` / `yxdb_file.py` 纯 Python 读取（**零二次导出**）。
   - 为 Native Python Backend 新增编译期 `-O0` 调试追踪模式（关闭跨节点融合，允许注入可选 `trace_hook(node_id, anchor, df)`），让 `compare-browse` 与主对比流程**直接对比 `Designer ↔ Target Python Backend`**（同时暂时保留对历史 Phase 1 测试的兼容开关）。

**验收 Gate**：
- 原始未改动的 `.yxmd` 在 Classic 与 AMP 各跑一次。缓存完整的输出锚点零注入、零二次导出，与 Target Python Backend (`-O0`) 精确匹配。分别验证标量、空值、长文本、二进制字段、AMP ControlContainer 和嵌套 Macro 的采集边界。
- 缓存被截断、被跳过或字段读取无法保证无损时，列出 `incomplete` 锚点。仅为这些锚点定向补采 YXDB，经纯 Python 读取后仍须精确匹配。嵌套 Macro 的内部锚点若未发布到缓存，记录原生产物的可见边界。
- 超过每锚点上限（>1 MB）的大表用例准确检出 `DataLimitExceeded` → 报告 `incomplete` → 通过 `TargetedProbeCapture` + `yxdb_amp.py` 补全并通过验证；
- 全量 `pytest` 通过，更新 `docs/contracts/browse_everywhere.md` 与 `docs/contracts/continuation.md`。

---

### Milestone M3：按 ROI 补齐三大核心离线契约到 `proven`（只落单主干，不再双写 Phase 1）

> **范围与架构铁律**：集中精力把覆盖 **95% 真实业务工作流** 的三大基座彻底打穿到 `proven`；**所有新增实现统一落在 `Front-End + Canonical Typed IR + Target Python Backend`**，不再往冻结的旧 `tools/` Phase 1 中写第二遍代码，且全部黄金校准样例沉淀为跨平台复用的 `tests/fixtures/native_contracts/*.json`。

#### M3.1 表达式引擎全量契约（`Formula2`）

**目标**：用 REA 完整解析 `Formula2` 表达式编译器并结合实跑矩阵，彻底根治 `Formula` / `Filter` / `MultiRowFormula` / `MultiFieldFormula` / `GenerateRows` 的逐个修补问题，并确保 IR 保留未降级的 `Formula2` AST 以便未来编译到 PySpark / SQL。

**REA 二进制逆向清单（`E:/Automation/rea` → `reports/rea_evidence/m3_formula2/`）**：
- **目标二进制**：`D:/Alteryx/bin/SrcLib.dll`（Classic `Formula2_Base::DoCompile` 与函数表）、`D:/Alteryx/bin/AlteryxE2.dll`（AMP `FormulaFunctions` 与 `Formula2_Base`）、`SALib` 字符串与函数表；
- **必须回答的问题**：① 完整词法/关键字与运算符优先级表（含 `IN`/`NOT IN`/`NOT`/`//`/`/* */`）；② 全部注册内置函数名与参数签名全集；③ Null 传播、整数除法、`FixedDecimal` 舍入、字符串大小写比较与日期解析的精确规则，以及 Classic vs AMP 是否有任何 `Formula2` 差异。

**具体任务**：
1. 基于上述 REA 提取结果，结合已准备的 `E:\tmp\semantics_probe\` (`p01_core`–`p05_misc`) 与 `reports/formula-calibration/`，用 M2 的 `BrowseEverywhereCapture` 在 Designer（Classic + AMP）上跑完完整校准矩阵。
2. 产出 `docs/contracts/expression_semantics.md`、`docs/contracts/expression_semantics.json`（均为 `proven`）及跨平台黄金夹具 `tests/fixtures/native_contracts/formula_full_2025_1.json`，覆盖词法/语法、类型与 Null 传播规则、以及全套高频 String / Math / Test / Conversion / DateTime / Conditional 函数。
3. 一次性对齐 `alteryx2python/expressions/`（AST / 解析器）与 Target Python Backend 的表达式编译（`vectorized_lowering.py` / `readable.py`）。

**验收 Gate**：
- `reports/rea_evidence/m3_formula2/` 保留完整函数表与 Classic/AMP 差异分析；
- `expression_semantics.json` 的确定性用例在 Target Python Backend (`-O0` & `-O2`) 逐值匹配 Designer 黄金夹具，全量 `pytest` 通过。
- M3.1 按已批准的例外结项。20 条表达式保留原始对拍结果，并在契约记录 16 条运行时异常边界、1 条次正规数格式化边界和 3 条未实现用例。
- 对未设种子的 `RAND()` 和 `RANDINT(n)` 单独验收。原生复跑和两种目标包均验证返回类型、值域及固定边界。统计摘要保留原始抽样差异，并独立标记随机行为验收结果。 [双引擎复跑](../reports/rea_evidence/m3_formula2/rng-replay/same-engine-diff.json)

#### M3.2 通用文件格式与 I/O 契约（`FileFormat` + `FormatSpecificOptions`）

- 将 M2 标量样本发现的 `DbFileOutput FileFormat=19` 目标端限制纳入 YXDB 写出契约。

**目标**：用 REA 完整提取 `AyxData.dll` / `SrcLib.dll` / `SrcDataWrap2.dll` 的格式注册表与选项读取规则，一次性解决 CSV / TSV / TXT / XLSX / XLSM / XLS / YXDB / JSON / XML 的读写选项、默认值、编码与通配符路径问题，并抽象为清晰的 `IOAdapter` 契约。

**REA 二进制逆向清单（`E:/Automation/rea` → `reports/rea_evidence/m3_file_formats/`）**：
- **目标二进制**：`D:/Alteryx/bin/AyxData.dll`（`FormatToLegacyInt`, `FileFormat::FileFormat(int)`, `DataWrapGetFileFormatId`）、`SrcLib.dll`（`DWC_GetFFI3`, `DWC_LegacyFormatNumber`, `DWC_NameOfLegacyFormat`, `DWC_GetNamedFormatSpecificOptions`）、`SrcDataWrap2.dll`；
- **必须回答的问题**：① 完整 `FileFormat` 整数编号 ↔ 名称注册表（证明 `0, 14, 19, 21, 25, 37, 54, 56, 64` 等全部本地格式）；② 每种格式的 Input/Output `FormatSpecificOptions` 默认值与 Classic vs AMP 差异；③ 通配符路径匹配、排序与子目录遍历逻辑。

**具体任务**：
1. 结合 [schema_formats.py](../alteryx2python/parity/schema_formats.py) 与上述 REA 提取结果，导出完整 `docs/contracts/file_formats.json` 与 `docs/contracts/file_formats.md`（均为 `proven`）。
2. 在 IR 的 `Scan` / `Write` 算子及 Target Python Backend 的 `native_io.py` / `adapters/local_fs.py` 中统一实现常见格式读写、通配符路径（如 `%User.FilePath%Inputs\daily_*.csv`、`SearchSubDirs`、`OutputFileNameAsField`）以及 Excel 写入模式（`Create` / `Overwrite` / `Append` / `RemoveFile` / `PreserveFormat` / `SkipFieldNames` / `.xlsm` 宏保留）。

**验收 Gate**：
- 常见格式（CSV/TSV/TXT/XLSX/XLSM/YXDB/JSON/XML）的输入输出矩阵在 Designer（Classic + AMP）与 Target Python Backend (`-O0` & `-O2`) 完全一致；
- `docs/contracts/file_formats.json` 所有核心条目均为 `proven`。

#### M3.3 高频 Top 35 工具双端逆向与行为契约（GUI 写入端 + Classic/AMP 引擎读取端）

**目标**：把 [base_tools.json](contracts/base_tools.json) 从 14 个工具扩展覆盖至生产高频 Top 35 工具，将它们的 `unresolved_paths` 清零，并补齐每个工具在 **Classic 与 AMP 引擎读取端** 的配置解析与边界行为契约，全部在 **Canonical Typed IR → Target Python Backend** 单主干上打通。

**优先工具清单（35 个）**：
- **I/O & 生成**：`DbFileInput`, `DbFileOutput`, `TextInput`, `DynamicInput`, `Directory`, `BlobInput`, `BlobOutput`, `RunCommand`
- **Preparation**：`Select`, `Formula`, `Filter`, `Sort`, `Sample`, `Unique`, `RecordID`, `MultiRowFormula`, `MultiFieldFormula`, `AutoField`, `GenerateRows`, `Tile`, `Rank`, `SelectRecords`, `DataCleansing` / `DataCleansePro`, `Imputation`
- **Join & Combine**：`Join`, `JoinMultiple`, `Union`, `AppendFields`, `FindReplace`
- **Parse & Transform**：`Summarize`, `CrossTab`, `Transpose`, `RegEx`, `TextToColumns`, `DateTime`, `JSONParse`, `XMLParse`, `RunningTotal`
- **Developer / Control**：`DynamicRename`, `DynamicSelect`, `ControlContainer`, `Detour`, `DetourEnd`, `BlockUntilDone`, `FieldInfo`, `Message`, `Error`

**REA 二进制逆向清单（`E:/Automation/rea` → `reports/rea_evidence/m3_tools/`）**：
- **写入端（GUI）**：针对尚未进入 `base_tools.json` 的剩余 21 个高频工具，从 `AlteryxBasePluginsGui.dll` / `AlteryxGuiToolkit.dll` / `HtmlPlugins` 用 REA 抽全 `<Configuration>` 键、合法值域与默认值；
- **读取与计算端（Classic + AMP 双端）**：对照 `reports/rea_evidence/plugin_engine_map.tsv`，用 REA 检查这 35 个工具在 `AlteryxBasePluginsEngine.dll`（Classic `Alteryx*` 入口）与 `AlteryxE2.dll`（AMP 对应插件类）中的配置读取、缺省值兜底、硬阈值（如 `AppendFields` 16 行）以及 Classic vs AMP 行为差异（排序稳定性、空输入锚点、Null 分组、报错是否继续写文件）。

**具体任务**：
1. 完成上述 35 个工具的双端 REA 取证，将每个工具的 `unresolved_paths` 降至 0，沉淀进 `docs/contracts/base_tools.json` / `base_tools.md`（或按类拆分的 `docs/contracts/tools/*.json`）。
2. 利用 M2 的 `BrowseEverywhereCapture` 批量运行 `verify-tool` 契约校准矩阵，将配置分支与 Classic/AMP 差异升级为 `proven`，全部直接通过 Target Python Backend 验收并刷新 `docs/coverage/tool_configuration_matrix.csv` 与 `tool_coverage_summary_95.csv`。

**验收 Gate**：
- Top 35 工具在 `installed-contracts.json` 中无未解析的核心配置路径，且均有写入端 + 读取端证据；
- Top 35 工具的 `verify-tool` 矩阵在 Target Python Backend (`-O0` & `-O2`) 上 100% 通过并记入跨平台黄金夹具，全量 `pytest` 绿灯。

---

### Milestone M4：单主干收口、`transforms / IOAdapter` 解耦、契约 Audit 与 Phase 1 退场

**目标**：正式把整个转换器收口为“**Front-End → Canonical Typed IR → -O0/-O2 Target Backend**”单主干架构，实现计算逻辑与平台 I/O 解耦，让 `workflow_audit.py` 完全契约化，并完成旧 Phase 1 的正式退场。

**具体任务**：
1. **固化平台无关 Canonical Typed IR**：
   - 将 IR 收敛为约 15 个强类型规范算子（`Scan`, `Write`, `Project/Cast`, `Filter`, `Derive(FormulaAST)`, `Join`, `Union`, `Aggregate`, `Pivot/Unpivot`, `Sort`, `Window/MultiRow`, `Regex/Split`, `ControlBarrier`, `MacroCall`, `ReportSpec`），保留精确列类型与未降级 `Formula2` AST，彻底剥离 pandas 专属假设，为 M5 多平台后端打好唯一底座。
2. **Python 后端实现计算与平台 I/O 彻底解耦**：
   - 生成包按第 3 节标准布局拆分为 `transforms.py`（纯计算）、`pipeline.py`（编排 + 可选 `-O0` `trace_hook`）、`config.yaml` 与 `adapters/base.py`、`adapters/local_fs.py`；
   - 预置 `adapters/fabric_onelake.py` 接口实现骨架与参数配置约定，确保中小表工作流换配置/Adapter 即可直接跑在 Microsoft Fabric Pure-Python Notebook。
3. **升级 [workflow_audit.py](../alteryx2python/workflow_audit.py) 为契约驱动前置体检**：
   - 加载 `docs/contracts/` 与 `docs/coverage/schemas/` 的版本化 JSON；
   - 自动校验：① 未支持的 XML 路径/枚举值；② 未实现的 `FileFormat` / `FormatSpecificOptions`；③ 未实现的 `Formula2` AST 语法/函数；④ Classic vs AMP 敏感差异点；
   - 建立 Contract Conformance 单测，消除 Parser 与后端里的硬编码猜测默认值。
4. **验证链路切换与旧 Phase 1 退场**：
   - 将 `demo compare`、`demo deliver` 和 `comparison-summary.md` 切换为 **`Designer ↔ Target Backend (-O0 / -O2)`** 一步到位对账（不再要求先跑 Phase 1、不再生成冗长的 `Phase 1 / Phase 2` 双重比对表）；
   - 将仍依赖旧 Phase 1 的历史测试迁移至 Target Backend 或标记隔离，把已无引用的旧 Phase 1 运行时与 `phase-one-vs-phase-two` 胶水归档/退役。
5. **端到端业务回归**：
   - 用已有真实基准工作流（含 Macro 的 `.yxwz`、含复杂 Formula / `.xlsm` / 通配符输入的 `.yxmd`）完整验证 `demo inspect → demo designer → demo compare → demo deliver`，确认公司内网纯 Python 零私有 DLL 依赖运行无误。

**验收 Gate**：
- 契约一致性单测 + 端到端回归 + 全量 `pytest` 全部通过；
- 生成的 Python 包满足 `transforms.py` 零硬编码路径、零框架依赖、`-O0` 与 `-O2` 输出一致；
- `docs/architecture.md`、`docs/ir.md`、`docs/cli.md`、`docs/contracts/continuation.md` 同步更新为单主干架构。

---

### Milestone M5：多平台目标后端扩展路线图（M4 验收后再启动）

> 本阶段完全基于 M4 固化的 **Canonical Typed IR** 与跨平台黄金夹具 `tests/fixtures/native_contracts/*.json` 扩展，**不回头修改编译前端**。

1. **M5.1 — Microsoft Fabric Pure-Python Notebook 完整交付模板**：
   - 完善 `adapters/fabric_onelake.py`（OneLake Files / Lakehouse Table / SharePoint / 参数化 Notebook 单元格模板），支持 `--target fabric-python` 一键导出可直接导入 Fabric 的 `.ipynb` + `transforms.py`。
2. **M5.2 — PySpark + Delta 统一后端（覆盖 Fabric Spark & Databricks）**：
   - 基于 Optimized Typed IR 新增 `alteryx2python/backends/pyspark/`，将 ~15 个标准算子与 `Formula2` AST 直接编译为地道 PySpark DataFrame / Spark SQL；
   - 通过 Platform Profile 切换 `--target fabric-spark`（OneLake / Fabric Lakehouse）与 `--target databricks`（Unity Catalog / Volumes / Delta）；
   - 直接用 `tests/fixtures/native_contracts/*.json` 在本地 PySpark 上批量自证语义等价。
3. **M5.3 — Power BI / Reporting 自动切分器**：
   - 在 IR 层自动识别 `ReportSpec`（`Table`, `Chart`, `Layout`, `Render` 等 Reporting 工具）边界，将工作流一分为二：
     - 上游数据准备与汇总算子 → 编译为 Backend A 或 B，产出干净的 **Lakehouse Gold 表**；
     - 下游 Reporting 节点 → 导出 **Power BI Semantic Model / TMDL 骨架**（表关系、列数据类型、基础聚合指标与报表说明），不再硬译 Alteryx HTML 排版。

---

## 5. 给执行 Agent 的汇报与停机规范

1. **按里程碑分批交付**：每完成一个 Milestone（`M0 → M1 → M2 → M3.1 → M3.2 → M3.3 → M4`，M5 待确认后启动）输出一份简短交付摘要，包含：
   - 修改/新增文件清单与 commit hash；
   - 新增的 `proven` 契约数量、REA 证据路径与剩余 `static_only` / `unresolved` 缺口；
   - 实跑验证命令、产物路径与全量 `pytest` 结果。
2. **遇到 Gate 阻塞立即停机汇报**：例如某二进制行为静态分析与实跑结果冲突、`.yxbe2` 某字段类型存在不可恢复精度损失、或某核心工具 Classic 与 AMP 语义互斥时，记录最小复现证据并暂停请求架构决策，禁止绕过 Gate、禁止降低校验标准、禁止重新引入 Phase 1 双写实现。
