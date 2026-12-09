# Conversion Pipeline 与 Scan Analysis 修复执行计划（Astra 6.2 High 审定版）

- **代码基线**：`fbb33c985b452cf973025f33bcd4f2047f8ab401`（`codex/conversion-compatibility` / `github/main`，工作目录 `C:\Users\windows10\.codex\worktrees\conversion-compatibility\Alteryx2Python`）
- **审核模型**：`gpt-6.2-astra`（`high`，`read-only`，线程 `01a2566b-b607-7453-9a84-ae92dbe6012d`）
- **执行模型**：`gpt-6.2-sol`（`high`，`workspace-write`）
- **范围约束**：仅聚焦直接提升 **conversion pipeline**（解析 → 调度/优化 → Phase 1/Phase 2 独立包编译与执行）与 **scan analysis**（`scan-portfolio` 与单流 `inspect` 静态审计、诊断准确度与可读性）的修复，不搞冗余全局门禁回归测试，仅做对应能力的精准定向验证。

---

## 1. 审定后的修复清单与精确规范

### P0.1 · 多层 Barrier 与 `CReWParallelBlockUntilDone` DAG 调度构图修复

- **涉及文件**：`alteryx2python/runtime/scheduling.py`（核心）、`alteryx2python/tools/crew_macros.py`（核对保持原路由与有序释放语义）
- **根因（已在 `fbb33c9` 内存复现 `BOT1` 拓扑）**：
  - `BOT1`：`#319` (`CReWParallelBlockUntilDone`) `Output1 -> #322` (`CReWLabelledBlockUntilDone`), `Output2 -> #321` (`CReWLabelledBlockUntilDone`)；`#322 Output1` 与 `#321 Output1` 合流于 `Union #275 -> 294 -> 310 -> 269`；`#322 Output2 -> 266 -> 265`。
  - 现有 `scheduling_dependencies()` 为 `#322` 生成了错误边 `269 -> 266`（`266` 需在 `#319 Output2` 之前完成，而 `269` 必须等 `#319 Output2` 喂给 `275` 才能完成），从而产生纯推断假环 `321 -> 274 -> 271 -> 275 -> 294 -> 310 -> 269 -> 266 -> 265 -> 321`。
  - 注意：`CReWParallelBlockUntilDone` 保持双输入路由与有序输出发射语义；同时不能采用粗糙的“全局减掉 `ancestor_unreleased(B)`”（若 `B.Output1` 尾部 `x` 与 `B.Output2` 消费者 `y` 都依赖 `A.Output2`，永久减去 `x` 会丢失 `A.Output2` 释放后本可满足的 `x -> y` 顺序），也不能遗漏经 `ControlContainer.Control` 触发进入子节点的路径。
- **审定算法（全 DataFrame 执行模型下的精确图论规则）**：
  1. **构建带源锚点感知的硬前置图**：包含所有保存边与控制前提；每次激活保留**源输出锚点**（含 trigger → child 激活）；明确区分 `ControlContainer` 的**激活**（trigger → children）与**完成**（children → container），避免从 container 节点前向遍历时漏掉其 children。严格保持原始保存数据环（`saved` cycle）与推断调度冲突（`SchedulingConflictError`）的区分。
  2. **按有序 Barrier 生成带标签的初始义务边**：对每个有序 barrier `B`（`BlockUntilDone`、`BARRIER_TYPES`、`ordered_macro_outputs`）及每个已连接输出锚点 `k` 之前的切口，在锚点感知图上计算 `P = descendants(outputs < k) - descendants(outputs >= k)`（覆盖所有 `< k` 的较早输出，不仅 `k-1`，确保 Output1/Output2 合流结果在 Output3 之前完成）。对输出 `k` 的每个入口节点 `t` 与每个 `p ∈ P`，生成带标签义务 `p -> t`（此时暂不提前裁剪到 frontier）。
  3. **嵌套义务的 Witness 豁免规则**：一条嵌套义务 `p -> t`（所属 barrier 为 `B`）**仅在存在该对节点的明确 witness 时方可豁免**：即保留的前提边能证明存在路径 `t -> ... -> p`，且该路径穿过某个**严格外层 barrier `A`**（`B` 严格位于 `A` 某切口 `j` 的较早专属前缀内）从其较早前缀指向较晚输出的排序约束；witness 路径不得使用当前拟豁免的义务或其他已豁免边（但允许经过 join、control prerequisite 或保留的同级 barrier 顺序边；仅发现 `p` 位于某同级 barrier 较晚分支上不构成 witness）。
  4. **在循环强连通分量（SCC）上求解而非按节点遍历顺序贪心**：
     - 普通无环图直接通过，无需搜索；
     - 仅对存在环路的 SCC：固定所有硬前置边与非嵌套强制义务，求该分量带标签义务的一个无环子集，使得**每一条被豁免的义务均具备上述有效 witness**；
     - 若分量无解，或存在多个合法解但在真实工具节点上推导出冲突的先后顺序，则显式拒绝并抛出 `SchedulingConflictError`（绝不“逢环就跳过”或任意择一）；
     - 冲突消解完成后再做冗余边化简（同时保留原因以便报错）；最后执行 `_infer_same_file_dependencies()`。
  - **验收断言**：在 `BOT1` 上满足 `upper_formula < 266`、`265 < 321`、`269 < lower_count` 且无 `269 -> 266`（断言先后关系而非冗余直接边）；保留既有三输出合流用例与同级矛盾 barrier `c -> a -> b -> c` 的 `SchedulingConflictError`。

---

### P0.2 · Python Tool (`JupyterCode`) `Alteryx.read` / `readMetadata` 签名与源码级诊断

- **涉及文件**：`alteryx2python/generator/python_tool.py`、`alteryx2python/parser/xml_parser.py`、`alteryx2python/diagnostics.py`、`alteryx2python/workflow_audit.py`
- **审定规范（基于本机真实 `ayx` 包与 Alteryx 文档核对）**：
  1. **严格限定 `Alteryx.read` / `Alteryx.readMetadata` 支持签名**：
     - 仅接受**单个字符串连接名**，支持位置参数 `Alteryx.read("#1")` 或显式关键字 `Alteryx.read(incoming_connection_name="#1")`，支持先序、无歧义、未重绑定/未分支赋值/未被遮蔽的模块级字符串字面量别名（如 `conn = "#1"; Alteryx.read(conn)`）；
     - **禁止将整型 `1` 自动映射为 `"#1"`**（原生 `CachedData` 明确要求字符串）；
     - 显式拒绝重复参数、星号解包及未证实无害的可选参数（如 `mode`、`chunksize`、跨版本语义不一致的第二位置参数 `batch_size` 等，不得静默忽略）；
     - 通过 `_logical_inputs` 统一解析，保留保存边名、冲突检测与边身份。
  2. **修复 `Alteryx.readMetadata` 的字面量别名与 DataFrame 重载冲突**：
     - 当前 `conn = "#1"; Alteryx.readMetadata(conn)` 会被误编译成 `dataframe_metadata(conn)` 导致运行期崩溃而非静态正确解析/拦截；
     - 必须先解析已证实的字符串常量别名；对无法静态区分 DataFrame 还是动态字符串的表达式，要么在运行期安全分派（区分 DataFrame 与未知字符串并显式报不支持），要么静态显式拒绝歧义，绝不将字符串送入 `dataframe_metadata`；
     - 未使用的 `from ayx import Package` 继续无害通过，实际 `Package.installPackages(...)` 保持 `package_setup` 显式诊断；所有路径统一走 `lower_python_script`。
  3. **捕获原始源码片段与精确行列（禁止仅靠 `ast.unparse`）**：
     - 在重写 AST 之前，用 `ast.get_source_segment` 提取原始调用片段以及起止行/列（`script_line` / `script_end_line` / `script_col` / `script_end_col`），随后做凭据脱敏与长度截断；
     - 修正 `xml_parser.py` 通用文本规范化剥离 `productionModeScript` 前导空行导致行号偏移的问题，并区分 notebook 单元格行号与拼接脚本行号；
     - 将源码片段与位置透传至 `compiler_blocker`、blocker 去重键（同一行两个坏调用必须可区分）、本地 `local-details.json` 与 `blocker-details.md`，同时严禁进入脱敏聚合报告 `shareable-summary.json`。

---

### P0.3 · Report Rendering 管线补齐（RTF 前景色、Layout、PDF Render、Legacy Charts）

- **涉及文件**：
  - 新增：`alteryx2python/tools/report_charts.py`、`alteryx2python/tools/report_pdf.py`
  - 修改：`alteryx2python/tools/report_fragments.py`、`alteryx2python/tools/delivery.py`、`alteryx2python/tools/reporting.py`、`alteryx2python/parser/tool_parsers/legacyreporting_parser.py`、`alteryx2python/parser/tool_parsers/reporting_parser.py`、`alteryx2python/generator/config_extractor.py`、`alteryx2python/generator/package_compiler.py`、`alteryx2python/generator/package_templates.py`、`alteryx2python/generator/readable.py`、`alteryx2python/workflow_audit.py`、`pyproject.toml`、`uv.lock`
- **审定规范**：
  1. **RTF 前景色与 Layout 模式（`report_fragments.py`）**：
     - 将 `\colortbl` 作为作用域化 RTF destination 解析，保留槽位 0（自动/空槽位），校验颜色索引与 RGB 分量范围；
     - `\cfN` 设置前景色，`}` 退出分组与 `\plain` 恢复前景色，**`\pard` 不重置前景色**；
     - 在 `rich_text_block()` 返回中除 `text` / `html` 外，同步保留**结构化样式 runs**，供 PDF 渲染器直接消费（避免反解析 CSS）；
     - `PortfolioComposerLayout` 支持 `PerRun`（按全表作为一个分区合并布局），明确区分零输入行但带声明列的 `PerGroup`（保留分组列与 `Layout` 列）、零列 DataFrame、缺失字段和 `PerGroup` 无分组键四种情形，不混为一谈地静默返回空表。
  2. **Legacy Report Chart（`AlteryxReportChartGui`）（基于本机真实 Designer 样本 XML 校准）**：
     - `legacyreporting_parser.py` 必须按真实 Designer XML 规范解析（参考 `Samples/en/05 Advanced/06 Create_a_report_with_a_chart_and_a_table.yxmd`）：
       - `SeriesList/@numSeries`、编号 `SeriesN/Y_ValueField`（及 X/Label/Role 字段）、`StylesSeriesN`、`ChartTypeStyles`（含图例开关/分离与转置属性）、`WatermarkStyles/@UseWatermark` 与水印文案、`AllowMultiple`、`CombinationChart`、分组字段、`GeneralStyles`；
       - **字段名尾部空格保护**：真实样本中存在带尾随空格的字段名（如 `"Total "`），不可在解析字段文本边界将其 `.strip()` 掉；忽略非激活的 `"[None]"` 占位系列；当 `UseWatermark="None"` 时即便存在水印文本也不得绘制水印；
       - 保留系列顺序、每系列角色/类型、转置模式与分组语义；若配置为独立图例输出，图例必须作为下游可独立选取的字段/片段而非硬画进 `Chart` 图片；
     - `report_charts.py` 使用轻量确定性渲染（`Pillow`）生成 PNG 片段并封装为统一 JSON 可序列化 image block（`{"kind": "image", "mime": "image/png", "data_b64": ..., "width_pt": ..., "height_pt": ..., "alt": ...}`）：
       - 支持有界单系列饼图（`Pie`）及已校验的 Column / Bar / Line / Stacked / Area 多系列与图例/水印组合；
       - 对尚未验证 XML 形态的组合/特殊配置继续在 `report_operation` 与 `workflow_audit.py` 中显式报错，绝不仅凭 `ChartType` 字符串放行。
  3. **PDF Render 与多消费者片段分发（`report_pdf.py` + `delivery.py` + `reporting_parser.py`）**：
     - `reporting_parser.py` 按真实 XML 解析 `PaperType/@Width,Height,Left,Right,Top,Bottom`、`PortraitMode/@value` 与 `DefaultStyles/Style[@Name="TextStyle"]`（参考 `docs/coverage/schemas/PortfolioComposerRender.json`）；
     - `delivery.py` 将 `pdf` 同步接入 `render_options`、`_render_targets`（后缀校验、重名检测、`ReplacePath`/`ReplaceFile`/`Append`/`Prepend` 与返回值映射）与 `render_report`；
     - `report_pdf.py` 校验可打印区域，方向只应用一次，支持多页表格与超大图片分页/缩放；对页眉页脚与分节符要么实现要么显式报错；Unicode 文本需使用具备字形的字体或显式诊断缺字，不静默产出方块/乱码；
     - 显式规范片段跨格式消费：HTML/Email 消费 `table`/`text`/`image`/`literal`（image 转为 `<img src="data:image/png;base64,...">`)；XLSX 继续只接受 `table`，遇到图表等非表格片段显式拒绝；PDF 消费 `table`/`text`（结构化 runs）/`image`，遇到未支持的 `literal` 原始 HTML 显式拒绝。
  4. **端到端编译与独立包接线**：
     - `config_extractor.py`、`package_compiler.py`、`package_templates.py`、`readable.py` 在动态文件名重绑定 allowlist、生成 I/O 分发及宏输出路径中完整传递 PDF 页面设置；
     - Phase 1（`reporting.py`）、双生成器与 `workflow_audit.py`（`_node_findings`）统一经 `report_operation` 校验与分发图表，使用可链接 helper（禁止在模板中残留延迟 `alteryx2python.*` 导入）；
     - 在 `pyproject.toml` / `uv.lock` 补齐 `reportlab`（`Pillow` 与 `pypdf` 已存在于 `local` extra，注意 `pypdf` 仅作测试校验而非渲染依赖），并在独立生成包对缺少 `reportlab` / `Pillow` 的运行环境给出针对 PDF/Chart 格式的清晰依赖提示，不影响非 PDF 工作流运行。

---

### P1.1 · `CrossTab` 新增 `CountWithNulls`

- **涉及文件**：`alteryx2python/tools/crosstab.py`
- **审定规范**：
  - 在 `NATIVE_METHODS` 中新增 `CountWithNulls`（按原生方法顺序与准确前缀/类型输出），**不得改动**供旧单方法 `Count` 共用的 `_cross_aggregate("count")` 返回类型语义；
  - 区分“该组合桶不存在”、“桶存在但值全为 null”与“表头列本身为 null（`_Null_`）”三种情形；
  - 保持 `TotRow` 对原始值重新聚合、`TotCol` 对数值源值求和（而非把计数当数值相加）的既有契约。

---

### P1.2 · `In-DB StreamOut` (`LockInStreamOut`) 排序解析与显式校验

- **涉及文件**：`alteryx2python/tools/indb.py`、`alteryx2python/generator/package_compiler.py`、`alteryx2python/generator/readable.py`、`alteryx2python/workflow_audit.py`
- **审定规范**：
  - 为 `LockInStreamOut` 编写专用配置规范化逻辑（不要塞进所有 In-DB 工具共用的 `_parse_common`），共享给 Phase 1、双生成器与静态审计；
  - 清晰区分三态：① 排序禁用/未配置（直接透传，即使 XML 中残留过期排序字段也**绝不排序**）；② 排序启用且含明确排序字段与方向（下推确定性排序）；③ 排序启用但配置无效或依赖未声明的数据库隐式排序（显式拒绝）；
  - 不静默丢弃活跃的 Pre/Post SQL，不虚称与任意数据库排序规则等价。

---

### P1.3 · 同包绝对路径宏副本消歧与相对路径护栏

- **涉及文件**：`alteryx2python/generator/macro_sources.py`
- **审定规范**：
  - 修正 `_package_definition_key()`：仅当宏内**所有**文件/路径/命令工作目录绑定都被证明完全独立于 `path.parent` 时，才省去 `str(path.parent)` 盐值；
  - 严格判断完全限定路径：`C:foo`（盘符相对路径）与 `\foo`（当前盘根相对路径）均**不是**完全限定 Windows 路径，必须保留 `path.parent` 盐值；
  - 仅对文件类绑定剥离 `|||` 选择器，同时检查嵌套与属性形态（如 `Attachment/Value`、`cmd_WorkingDir`、未解析变量 token、动态绑定），不得因另一处绝对 `<File>` 而放过相对工作目录；
  - 保留字节哈希、递归子宏身份、包拥有者边界与未解析/递归子宏的歧义保护，不放宽全局 basename 查找。

---

### P1.4 · 无连线惰性元数据占位节点识别（仅限 `ToolContainer` 内合法惰性叶节点）

- **涉及文件**：`alteryx2python/parser/xml_parser.py`
- **审定规范**：
  - 允许无入边/无出边、未被任何 Action/Question/Event/Destination 引用的明确惰性空叶节点在 **`ToolContainer`** 内（**禁止在 `ControlContainer` 内放行**，因为 `ControlContainer` 即使无直接连线也会对子节点施加控制依赖）标记为 `saved_metadata_placeholder`；
  - 检查 `./Properties/EngineSettings` 与 `./EngineSettings` **两处**均为空；
  - 严格匹配空/纯惰性配置形态，绝不吞掉活跃的 `<Value name="ControlParams">factor=factor</Value>` 等真实控制参数配置。

---

### P1.5 · `source_linker.py` 两项基础编译器修复

- **涉及文件**：`alteryx2python/generator/source_linker.py`、`alteryx2python/generator/package_templates.py`（核对模板拼接）
- **审定规范**：
  1. **`from __future__` 排序**：`SourceLinker.render()` 确保所有 `from __future__ import ...` 位于可选模块 docstring 之后、所有普通 import 之前，并核对 `package_templates.py:1282` 中移除单条精确 future import 前缀的逻辑不会破坏多条或已排序的 future imports。
  2. **`RemoveTracing` 改写 `context.record_warning` 回调引用**：
     - 除独立调用语句 `context.record_warning(msg)` 外，将适配器参数 `context` 上加载的 `context.record_warning`（含位置回调参数与关键字参数如 `on_warning=context.record_warning`、`warn=context.record_warning`）改写为使用已有全局 `warnings` 绑定的单参数 `RuntimeWarning` 回调（例如 `lambda _msg: warnings.warn(_msg, RuntimeWarning)`），确保 `after-warning` 事件仍可观察到警告而不静默丢弃；
     - 严格限定仅作用于外层适配器参数 `context`（不被局部遮蔽时），不放行任何其他 `context.*` 属性逃逸。

---

### P1.6 · Scan Analysis、`inspect` 诊断对齐、Email/Event 校验与 Checkpoint 契约

- **涉及文件**：`alteryx2python/portfolio.py`、`alteryx2python/cli.py`、`alteryx2python/workflow_audit.py`、`alteryx2python/diagnostics.py`、`alteryx2python/generator/config_extractor.py`、`alteryx2python/tools/delivery.py`
- **审定规范**：
  1. **Checkpoint 契约升级（`portfolio.py:46`）**：`ANALYSIS_CONTRACT_VERSION` 从 `3` 升至 `4`；说明真实契约行为——不兼容旧 checkpoint 下 `--resume` 会显式报错，使用 `--rescan` 或新输出目录会按新契约重算。
  2. **Email / Event 静态 SMTP Endpoint 校验补齐**：
     - 抽取纯函数 SMTP `host` + `port` 校验器（保留方括号 IPv6 与运行期环境变量优先级，扫描阶段不发起任何网络连接），同时被 `smtp_send`、`validate_delivery_config`、`validate_event_email` 与 `_event_checks` 复用；
     - 修复 `validate_event_email` 与 audit 事件投影当前漏传 `host` 导致无法静态发现 `host:25` 与 `Port=587` 冲突的盲区；
     - 保持 After-Error 事件与无条件 Email 工具的区分，保持 draft 编译探测不等于发送授权。
  3. **单流 `inspect --summary` / `demo inspect` 诊断对齐与可读性提升**：
     - 复用 `scan-portfolio` 的 blocker 投影、去重、`--macro-root` 上下文与 XML 摘录归因（不仅对齐 `ModularPackageGenerator`），并输出人类可读的 `blocker-details.md`；
     - 若传入 `--answers` 走 `specialized` 模式，在报告与摘要中显式标注 answer-specialized 视角，避免与默认 dynamic 扫描口径混淆；
     - 终端摘要中显示 `tool_type`，并严格区分“真实编译/转换 blocker”、“运行期校验项”、“交付策略选择（如 Email profile）”与“非阻断契约/保存态观察（如 `unverified_configuration_path`）”，避免把 `audit_workflow.status` 的任意 active issue 误显示为阻断数。
  4. **畸形 Filter 表达式**：保持 `expressions/lexer.py` 现有空白/`//`/`/*...*/` 处理，确保残缺或纯注释 Filter 表达式保留精确节点、原始表达式与脱敏 XML 阻断诊断，绝不自动修复或默认改写为 `True`。

---

## 2. 定向验证（轻量化、高信号）

围绕每个修复项补充最小化、直接命中核心转换管线与扫描分析逻辑的定向测试即可，不追求全局覆盖率门禁：
1. `BOT1` 嵌套 barrier（`CReWParallelBlockUntilDone` + 双 `CReWLabelledBlockUntilDone` + `Union` 合流）+ 双分支同依赖 `A.Output2` 保序 + `ControlContainer` 触发边界 + 既有三输出与同级矛盾 barrier 冲突用例。
2. `Alteryx.read` / `readMetadata`（位置/关键字/单绑定常量别名/拒绝整型 `1` 与未验证参数/保留 `readMetadata(df)`/同行双错区分与原源码片段脱敏）。
3. RTF `\colortbl`/`\cfN`/`\plain` vs `\pard`、Layout `PerRun`/空分组、Legacy Chart 真实 XML 字段尾随空格/`[None]`/`UseWatermark="None"`/独立图例/多系列图、PDF 分页与片段跨格式显式拒绝。
4. `CrossTab` `CountWithNulls`（含空桶/全 null 桶/null 表头/`TotRow`/`TotCol`）、`LockInStreamOut`（禁用陈旧字段不排序/启用排序/无效隐式排序拒绝）。
5. 宏绝对 vs `C:foo`/`\foo`/工作目录相对路径判定、`ToolContainer` vs `ControlContainer` 与活跃 `ControlParams` 占位边界、`source_linker` `__future__` 排序与 `context.record_warning` 回调改写、Email Event `host:port` 冲突静态检出、`ANALYSIS_CONTRACT_VERSION=4` 与 `inspect` 分类摘要 + `blocker-details.md`。
