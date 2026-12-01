# Alteryx base tool configuration contracts (Designer 2025.1.2)

Machine-readable companion: [base_tools.json](base_tools.json). Scope: how each tool's <Configuration> XML is **produced** (element/attribute names, stored value domains, defaults, originating UI control) with evidence, so the Python side maps config -> semantics instead of guessing.

The per-key tables record static Designer declarations. `static_only` covers declarations backed by local binary or source evidence. `observed_only` covers observed XML or runtime behavior without supporting static evidence. `proven` requires both static evidence and a native Designer execution. Runtime rules with dual evidence are listed after the static tables.

## 1. Where each contract physically lives (2025.1.2)

| Layer | Artifact (sha256 prefix) | Role |
|---|---|---|
| Managed plugin GUIs | AlteryxBasePluginsGui.dll (a61ada79), AlteryxSpatialPluginsGui.dll (9127380c) | Tool classes + WinForms Configure classes that write most XML via SrcNetXmlUtil / XmlElement.SetAttribute |
| Shared GUI toolkit | AlteryxGuiToolkit.dll (a0ac2d53) | Select (SelectConfigureV2), FormatSpecificOptions grid, JavaScriptPluginGui (JSON->XML for HTML plugins), AppendMapping/CompoundKey dialogs |
| XML helpers / format helpers | SrcUtils_DotNet.dll (f61da1f3) | SrcNetXmlUtil.SaveAsXml conventions, FormatType.FormatForXml/FromXml, FormatSpecificOptionsUtils.Read/WriteOptions, P/Invokes into SrcLib.Dll |
| Native format registry | SrcLib.Dll (f9e2beb4) -> SrcDataWrap2.dll (option schemas) -> AyxData.dll (FileFormat name/int registry) | DWC_GetFFI3, DWC_GetNamedFormatSpecificOptions, DWC_LegacyFormatNumber/DWC_NameOfLegacyFormat, FormatToLegacyInt |
| HTML/JS plugins | D:/Alteryx/bin/HtmlPlugins/{Filter,Formula,CrossTab,Transpose,Unique,Tile,RegEx,RecordID,Sample,TextToColumns,...} + RuntimeData/HtmlAssets/Shared/1/lib/build/designerDesktop.bundle.js(.map) | React/JS GUIs; configuration JSON converted to XML by Newtonsoft in AlteryxGuiToolkit |
| Not used | AlteryxDocument.dll (4dd1548e), Base.Net.dll (bcd23a8c) | Document/runtime model only; contain no tool configuration keys (IL extracted: il_AlteryxDocument.json, il_Base.Net.json) |

Disproved hint: the 'AlteryxBasePluginsGui.<Tool>.Configure.resources' manifests are **empty** (180 bytes) or hold only WinForms designer state/images; no default XML lives in managed resources (contracts_base_work/resources_*.json).

## 2. Cross-cutting serialization rules

### toolkit_bool_element

SrcUtils_DotNet.SrcNetXmlUtil.SaveAsXml(parent, name, bool) serializes as a child element <name value="True|False"/> (seen: Select OrderChanged/CommaDecimal, Union SetOutputOrder, TextInput NumRows, FindReplace NoCase/MatchWholeWord/ReplaceMultipleFound, Tile DontSort/NumTiles, RegEx values).

Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 SrcNetXmlUtil::SaveAsXml token=0x06000363/0x06000365 ldstr 'value'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json)

### toolkit_string_element

SaveAsXml(parent, name, string) serializes as <name>text</name>; values are written verbatim (no trimming).

Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 SrcNetXmlUtil::SaveAsXml; D:\Alteryx\Samples\en sample workflows

### fso_pipeline

FormatSpecificOptions is produced by the AlteryxGuiToolkit.FormatSpecificOptions grid: Init() calls SrcUtils_DotNet.DataWrapC.DWC_GetFFI3 (SrcLib.Dll) to list formats ('~'-separated, '|'-separated fields); UpdateFormatSpecificOptions calls DWC_GetNamedFormatSpecificOptions(...) -> native SrcDataWrap2.dll DataWrap2_API::GetFormatSpecificOptions which returns <FormatSpecificOptions><InputOptions|OutputOptions><Option name= desc= type= defaultValue= LockIn= toolTip=>[<Value name= desc=/>|<Visible .../>]</Option>...</FormatSpecificOptions>; AddFormatSpecificOptions renders one grid row per Option; GetFormatSpecificOptions collects a Hashtable; FormatSpecificOptionsUtils.WriteOptions writes FileFormat/RecordLimit/MaxRecords/Table as attributes and every other option as <Name>value</Name> (OptionValue.WriteXml).

Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::Init 0x06001054, UpdateFormatSpecificOptions 0x06001064, AddFormatSpecificOptions 0x06001068, GetFormatSpecificOptions 0x06001078, SerializeOptions 0x0600107A; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 DataWrapC P/Invokes -> SrcLib.Dll (ImplMap module 'SrcLib.Dll'); FormatSpecificOptionsUtils::WriteOptions 0x060008C3, ReadFormatSpecificOptions 0x060008C2, OptionValue::WriteXml 0x060008C7; SrcLib.Dll (native) sha256=f9e2beb4037d373f7e733300d4cf2051c270919a12bc48cea27b50ce839253a5; SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json)

### fileformat_encoding

File/@FileFormat and FormatSpecificOptions/@FileFormat hold FormatType.FormatForXml(name): the named format when feature toggle TCO-115-NamedFormatsInXML is enabled, otherwise DWC_LegacyFormatNumber(name); readers accept either (int.TryParse -> DWC_NameOfLegacyFormat). 'unknown' is the sentinel when the format cannot be derived from the path.

Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatType::FormatForXml 0x0600009B, FormatFromXml 0x0600009C; SrcLib.Dll (native) sha256=f9e2beb4037d373f7e733300d4cf2051c270919a12bc48cea27b50ce839253a5 DWC_LegacyFormatNumber 0x344b0 -> AyxData.dll!FormatToLegacyInt (registry lookup, not a static table); AyxData.dll (native exports FormatToLegacyInt rva 0x08c7c0, FileFormat::FileFormat(int) rva 0x08c9d0, DataWrapGetFileFormatId rva 0x08e270)

### html_plugin_json_to_xml

HTML/JS plugins (Filter, Formula, CrossTab, Transpose, Unique, Tile, RegEx, RecordID, Sample, TextToColumns, ...) post JSON {Configuration:{...}}; AlteryxGuiToolkit.JavaScriptPluginConfigure.SerializeJson converts it with Newtonsoft JsonConvert.DeserializeXmlNode(json,'Configuration'): object key -> element name, '@key' -> attribute, '#text' -> text, '#cdata-section' -> CDATA (Manager.GetNodeType emits CDATA when a value starts/ends with whitespace), arrays -> repeated elements. Macro (interface) mode writes <Value @name="dataName">text</Value>.

Evidence: AlteryxGuiToolkit.dll JavaScriptPluginGui.JavaScriptPluginConfigure::SerializeJson token=0x060002A4 (Newtonsoft.Json.JsonConvert.DeserializeXmlNode(json, 'Configuration')); D:\Alteryx\bin\HtmlPlugins\HtmlGuiSdk + RuntimeData\HtmlAssets\Shared\1\lib\build\designerDesktop.bundle.js.map source 404 lib/alteryx/gui/Manager.jsx (GetConfiguration/ToJson/FromJson)

### option_schema_not_in_resources

The hint that per-tool default XML lives in managed resources is FALSE for 2025.1.2: AlteryxBasePluginsGui.<Tool>.Configure.resources files are 180-byte empty .resources (WinForms designer state only); tool defaults are code constants and native option schemas.

Evidence: contracts_base_work/resources_AlteryxBasePluginsGui.json (55 .resources; MakeGroup/Union/Arrange/DynamicInput hold only images/form state)

Observed FileFormat codes in D:/Alteryx/Samples/en (225 workflows): {"0": "csv", "1": "mdb", "2": "dbf", "14": "tab", "15": "geo", "19": "yxdb", "21": "flat", "25": "xlsx", "37": "xml", "64": "hyper"}. The number<->name table is runtime data (AyxData.dll registry), so any other code (6, 8, 22, 54, 56, 59 ...) is unproven.

## 3. Per-tool contracts

### DbFileOutput

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxDbFileOutput'
- GUI: AlteryxBasePluginsGui.DbFileOutput.DbFileOutput (+ AlteryxGuiToolkit.FormatSpecificOptions grid; CEF panel NodbcOutputTool for cloud/DCM connectors)
- Anchors: inputs = Input; outputs = *(none)*

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileOutput::GetInputConnections token=0x0600037B ldstr 'Input'; GetOutputConnections token=0x0600037C (no strings); GetEngineEntryPoint token=0x06000378 ldstr 'AlteryxBasePluginsEngine.dll','AlteryxDbFileOutput'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'File' | element | string |  |  | multiFileOutputHelper / DbFileOutput_File::CallBrowse | static_only |
| 'File/@FileFormat' | attribute | string | encoding: named format (e.g. csv, xlsx, xlsx2010, xlsm, yxdb) when feature TCO-115-NamedFormatsInXML is on, else legacy number<br>observed_numbers: 0=csv, 1=mdb, 2=dbf, 14=tab, 15=geo, 19=yxdb, 21=flat, 25=xlsx, 37=xml, 64=hyper | unknown | combobox_FileFormat | static_only |
| 'File/@MaxRecords' | attribute | int |  |  | textbox_MaxRecords ('Max Records Per File') | static_only |
| 'Passwords' | element | string |  |  | combobox_Passwords (Hide (Default) / Encrypt for Machine / Encrypt for User) | static_only |
| 'CachedCosmeticName' | element | string |  |  | DCM connection selector (aka: aliases) | static_only |
| 'Disable' | element | bool | True \| False | False | cb_EnableDisableOutputTool 'Disable Tool' (feature F4401_Enable_Disable_Single_Output_Tool) | static_only |
| 'FormatSpecificOptions' | element | container |  | <FormatSpecificOptions/> | formatSpecificOptions (AlteryxGuiToolkit.FormatSpecificOptions grid) | static_only |
| 'FormatSpecificOptions/@UseDcm' | attribute | bool | true |  | DcmInputOutputSelector | static_only |
| 'FormatSpecificOptions/@Format' | attribute | string |  |  | DCM selector | static_only |
| 'FormatSpecificOptions/@FileFormat' | attribute | string |  |  | combobox_FileFormat | static_only |
| 'FormatSpecificOptions/@RecordLimit' | attribute | int |  |  | textbox_RecordLimit ('Record Limit'; input tools) | static_only |
| 'FormatSpecificOptions/@Table' | attribute | string |  |  | AddTableOrQueryOption ('Table or Query' / 'Table') | static_only |
| 'FormatSpecificOptions/OutputOption' | element | enum | Append: Append To Existing Sheet<br>Overwrite: Overwrite Sheet or Range<br>RemoveFile: Overwrite File (Remove)<br>Create: Create New Sheet | Create (xlsx block @5193110) / RemoveFile (second Excel block @5194390) | combobox_OutputOption (List) | static_only |
| 'FormatSpecificOptions/Delimeter' | element | string |  | , | String cell; tooltip 'Special delimiters: \t \s \0' | static_only |
| 'FormatSpecificOptions/HeaderRow' | element | bool | True \| False | True | Bool cell 'First Row Contains Field Names' | static_only |
| 'FormatSpecificOptions/ForceQuotes' | element | enum | Never: Never<br>False: Auto<br>True: Always | False | List cell 'Quote Output Fields' | static_only |
| 'FormatSpecificOptions/LineEndStyle' | element | enum | CRLF: Windows<br>LF: Unix<br>CR: Mac | CRLF | List cell 'Line Ending Style' | static_only |
| 'FormatSpecificOptions/WriteBOM' | element | bool | True \| False | True | Bool cell 'Write BOM' | static_only |
| 'FormatSpecificOptions/SuppressBlankFile' | element | bool | True \| False | False | Bool cell 'Suppress Output if No Records' | static_only |
| 'FormatSpecificOptions/CodePage' | element | enum | list: 156 <Value name="NNNNN"> entries from @5215648, e.g. 1250 ANSI - Central European, 1252 ANSI - Latin I, 28591 ISO 8859-1 Latin I, 65001 UTF-8 | 28591 | List cell 'Code Page' (ISO 8859-1 Latin I default) | static_only |
| 'FormatSpecificOptions/SkipFieldNames' | element | bool | True \| False | False | Bool cell 'Skip Field Names' (Excel) | static_only |
| 'FormatSpecificOptions/PreserveFormat' | element | bool | True \| False | False | Bool cell 'Preserve Formatting on Overwrite (Range Required)' | static_only |
| 'FormatSpecificOptions/UNCLocal' | element | bool | True \| False | False | Bool cell 'Enable SQL Server FileTable Support' | static_only |
| 'FormatSpecificOptions/MipSensitivity' | element | string |  |  | String cell 'Sensitivity Label ID' (Purview) | static_only |
| 'FormatSpecificOptions/MipTenantId' | element | string |  |  | String cell 'ID of the Purview Tenant' | static_only |
| 'FormatSpecificOptions/AppendMap' | element | xml_fragment |  |  | button_AppendMap -> AppendMapping dialog (mode ByName|Custom; Field Source/Destination/KeyCol) | static_only |
| 'FormatSpecificOptions/NoSpatialIndex' | element | bool | True \| False | False | Bool cell 'No Spatial Index' (yxdb) | static_only |
| 'FormatSpecificOptions/SaveSource' | element | bool | True \| False | True | Bool cell 'Save Source & Description' (yxdb) | static_only |
| 'FormatSpecificOptions/WriteCompatibleVersion' | element | bool | True \| False | False | Bool cell 'AMP Only: Compatible with 18.1 and Earlier' (yxdb) | static_only |

- 'File': **Text = output path; '|||' separates sheet name / range selector for Excel (FormatSpecificOptions.UpdateFormatSpecificOptions regex '^([^:]+):(.+)$' and processInnerFormat)** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'File' SrcNetXmlUtil.GetOrCreateChildNode+SetValue; DbFileOutput_File::SaveFileName token=0x06000383
- 'File/@FileFormat': **AyxData.dll resolves name and number mappings through FormatToLegacyInt at runtime. The sample files confirm XML occurrences only. The initial sample scan lacks codes 6, 8, 22, 54, 56, and 59.** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileOutput_File::SaveFileName token=0x06000383: DWC_GetFileNamedFormat(path) -> 'unknown' guard -> SetAttribute('FileFormat', FormatType.FormatForXml(name)); SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatType::FormatForXml token=0x0600009B: GetFeatureToggle('TCO-115-NamedFormatsInXML') ? name : DWC_LegacyFormatNumber(name); FormatFromXml token=0x0600009C: int.TryParse ? DWC_NameOfLegacyFormat(n) : name; SrcLib.Dll (native) sha256=f9e2beb4037d373f7e733300d4cf2051c270919a12bc48cea27b50ce839253a5 exports DWC_LegacyFormatNumber rva=0x344b0, DWC_NameOfLegacyFormat rva=0x34430 -> AyxData.dll; AyxData.dll (native exports FormatToLegacyInt rva 0x08c7c0, FileFormat::FileFormat(int) rva 0x08c9d0, DataWrapGetFileFormatId rva 0x08e270); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json)
- 'File/@MaxRecords': **Also mirrored as FormatSpecificOptions/@MaxRecords by WriteOptions** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddMaxRecordsOption token=0x06001073 ldstr 'MaxRecords'; ReadOptions token=0x06001055; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::GetConfigurationControl token=0x0600036B ldstr 'MaxRecords'
- 'Passwords': **Obfuscated/encrypted by SrcUtils_DotNet.Passwords; value text is not plaintext** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'Passwords' SaveAsXml(Passwords.m_strEncryptedPasswords); DbFileOutput_File::SaveFileName token=0x06000383; AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::CreateEncryptionComboBox token=0x0600106D
- 'CachedCosmeticName': **Only for DCM/converged-connector connections; cached display name** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'aka:','CachedCosmeticName'
- 'Disable': **Written only while the feature flag is enabled; text is 'True'/'False'** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'F4401_Enable_Disable_Single_Output_Tool','Disable','False','True'
- 'FormatSpecificOptions': **Attributes FileFormat/RecordLimit/MaxRecords/Table (+Format, UseDcm in DCM mode); every other option is a child element <Name>value</Name>** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::SerializeOptions token=0x0600107A ldstr 'FormatSpecificOptions'; UpdateFormatSpecificOptions token=0x06001064 ldstr '<FormatSpecificOptions/>'; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'FormatSpecificOptions'
- 'FormatSpecificOptions/@UseDcm': **Set only when UseDcm** Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::WriteOptions token=0x060008C3 ldstr 'UseDcm','true'
- 'FormatSpecificOptions/@Format': **DCM mode uses Format (named or legacy number) instead of FileFormat** Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::WriteOptions token=0x060008C3 ldstr 'Format' FormatType.FormatForXml; ReadOptions (AlteryxGuiToolkit 0x06001055) ldstr 'Format'; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GcsOutputCefHandler::GetToolSchema token=0x0600034E '<FormatSpecificOptions UseDcm="true" Format="80" RecordLimit="" ConfigOnly="true">'
- 'FormatSpecificOptions/@FileFormat': **Same encoding as File/@FileFormat; '-1' when nothing selected** Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::WriteOptions token=0x060008C3 ldstr 'FileFormat' -> SetAttribute(FormatForXml(value)); AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::GetFormatSpecificOptions token=0x06001078 ldstr 'FileFormat','-1'
- 'FormatSpecificOptions/@RecordLimit': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddRecordLimitOption token=0x06001074 ldstr 'RecordLimit'; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 WriteOptions token=0x060008C3 ldstr 'RecordLimit'
- 'FormatSpecificOptions/@Table': **Excel sheet name / range or DB table** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddTableOrQueryOption token=0x0600106C ldstr 'Table','SQLQuery'; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 WriteOptions token=0x060008C3 ldstr 'Table'
- 'FormatSpecificOptions/OutputOption': **This is the stored key for 'Overwrite sheet' vs 'Create new sheet'. Which Excel variant (xlsx vs xlsm/xlsb) gets the RemoveFile-only block is decided by native code not disassembled; samples only show Create/Overwrite/Append/RemoveFile for xlsx. Also used by database formats (generic OutputOption lists).** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5193110 '<Option name="OutputOption" desc="Output Options" type="List" defaultValue="Create">' + <Value> @5193286/@5193402/@5193524/@5193646; second block @5193846 defaultValue="RemoveFile"; third @5194390; AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::ShowKeyDialog token=0x06001087 ldstr 'OutputOption'
- 'FormatSpecificOptions/Delimeter': **Misspelling 'Delimeter' is the real key** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5212118 '<Option name="Delimeter" desc="Delimiters" type="String" defaultValue="," toolTip="Special delimiters: \t \s \0" LockIn="False" />' (output) and @5209124 (input, LockIn=True)
- 'FormatSpecificOptions/HeaderRow': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5212384 '<Option name="HeaderRow" desc="First Row Contains Field Names" type="Bool" defaultValue="True" LockIn="False" />'
- 'FormatSpecificOptions/ForceQuotes': **Python side already treats 'False' as auto; 'Never' and 'True' are the other stored values** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5212614 '<Option name="ForceQuotes" desc="Quote Output Fields" type="List" defaultValue="False" LockIn="False" >' + <Value> @5212828/@5212904/@5212978
- 'FormatSpecificOptions/LineEndStyle': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5213108 '<Option name="LineEndStyle" desc="Line Ending Style" type="List" defaultValue="CRLF" LockIn="True" >' + <Value> @5213316/@5213394/@5213462
- 'FormatSpecificOptions/WriteBOM': **Declared default True; Python side defaults to False when absent (guess)** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5210916 '<Option name="WriteBOM" desc="Write BOM" type="Bool" defaultValue="True" LockIn="True" />'
- 'FormatSpecificOptions/SuppressBlankFile': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5211100 (csv) and @5192484 (xlsx) '<Option name="SuppressBlankFile" desc="Suppress Output if No Records" type="bool" defaultValue="False"/>'
- 'FormatSpecificOptions/CodePage': **CodePage is an element text (e.g. <CodePage>28591</CodePage>)** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5215648 '<Option name="CodePage" desc="Code Page" type="List" defaultValue="28591" LockIn="True" >' + 156 <Value> entries; AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddFormatSpecificOptions token=0x06001068 ldstr 'CodePage','0','ISO 8859-1 Latin I '
- 'FormatSpecificOptions/SkipFieldNames': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5192052 and @5195264 '<Option name="SkipFieldNames" desc="Skip Field Names" type="bool" defaultValue="False"/>'
- 'FormatSpecificOptions/PreserveFormat': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5191588/@5192234 '<Option name="PreserveFormat" desc="Preserve Formatting on Overwrite (Range Required)" type="bool" defaultValue="False"/>'
- 'FormatSpecificOptions/UNCLocal': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5191836 '<Option name="UNCLocal" desc="Enable SQL Server FileTable Support" type="bool" defaultValue="False"/>'
- 'FormatSpecificOptions/MipSensitivity': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5192736 '<Option name="MipSensitivity" desc="Sensitivity Label ID" type="String" ... defaultValue=""/>'
- 'FormatSpecificOptions/MipTenantId': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5195968 '<Option name="MipTenantId" desc="ID of the Purview Tenant" type="String" ... defaultValue=""/>'
- 'FormatSpecificOptions/AppendMap': **Element text is an inner XML fragment <AppendMapping mode="ByName|Custom"><Field .../></AppendMapping>** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5195460 '<Option name="AppendMap" desc="Append Field Map" type="AppendMap" defaultValue=""/>'; AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddFormatSpecificOptions token=0x06001068 ldstr 'AppendMap','By Field Name','mode','Custom'; AppendMapping::button_OK_Click token=0x06001029 ldstr '<AppendMapping/>','ByName','Custom'; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::ReadFormatSpecificOptions token=0x060008C2 ldstr 'AppendMap','AppendMapping'
- 'FormatSpecificOptions/NoSpatialIndex': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5414536 '<Option name="NoSpatialIndex" desc="No Spatial Index" type="bool" defaultValue="False"/>'
- 'FormatSpecificOptions/SaveSource': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5414718 '<Option name="SaveSource" desc="Save Source &amp; Description" type="bool" defaultValue="True"/>'
- 'FormatSpecificOptions/WriteCompatibleVersion': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5414916 '<Option name="WriteCompatibleVersion" desc="AMP Only: Compatible with 18.1 and Earlier" type="Bool" defaultValue="False" LockIn="True" />'

### DbFileInput

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxDbFileInput'
- GUI: AlteryxBasePluginsGui.DbFileInput.DbFileInput (+ AlteryxGuiToolkit.FormatSpecificOptions grid; CEF panel NodbcInputTool for cloud/DCM connectors)
- Anchors: inputs = *(none)*; outputs = Output

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileInput::GetInputConnections token=0x0600041E (no strings); GetOutputConnections token=0x0600041F ldstr 'Output'; GetEngineEntryPoint token=0x0600041B ldstr 'AlteryxBasePluginsEngine.dll','AlteryxDbFileInput'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'File' | element | string |  |  | DbFileInput_BrowseControl / multiFileInputHelper | static_only |
| 'File/@FileFormat' | attribute | string | encoding: named format (e.g. csv, xlsx, xlsx2010, xlsm, yxdb) when feature TCO-115-NamedFormatsInXML is on, else legacy number<br>observed_numbers: 0=csv, 1=mdb, 2=dbf, 14=tab, 15=geo, 19=yxdb, 21=flat, 25=xlsx, 37=xml, 64=hyper | unknown | combobox_FileFormat | static_only |
| 'File/@MaxRecords' | attribute | int |  |  | textbox_MaxRecords (redirected-IO tools such as Dynamic Input / Run Command) | static_only |
| 'Passwords' | element | string |  |  | combobox_Passwords (Hide (Default) / Encrypt for Machine / Encrypt for User) | static_only |
| 'CachedCosmeticName' | element | string |  |  | DCM connection selector (aka: aliases) | static_only |
| 'FormatSpecificOptions' | element | container |  | <FormatSpecificOptions/> | formatSpecificOptions (AlteryxGuiToolkit.FormatSpecificOptions grid) | static_only |
| 'FormatSpecificOptions/@UseDcm' | attribute | bool | true |  | DcmInputOutputSelector | static_only |
| 'FormatSpecificOptions/@Format' | attribute | string |  |  | DCM selector | static_only |
| 'FormatSpecificOptions/@FileFormat' | attribute | string |  |  | combobox_FileFormat | static_only |
| 'FormatSpecificOptions/@RecordLimit' | attribute | int |  |  | textbox_RecordLimit ('Record Limit'; input tools) | static_only |
| 'FormatSpecificOptions/@Table' | attribute | string |  | Sheet1 (Excel) / '' | AddTableOrQueryOption ('Sheet Name' tooltip 'Sheet1$A1:A3') | static_only |
| 'FormatSpecificOptions/Delimeter' | element | string |  | , | String cell; tooltip 'Special delimiters: \t \s \0' | static_only |
| 'FormatSpecificOptions/HeaderRow' | element | bool | True \| False | True | Bool cell 'First Row Contains Field Names' | static_only |
| 'FormatSpecificOptions/CodePage' | element | enum | list: 156 <Value name="NNNNN"> entries from @5215648 (shared CSV list); JSON format declares CodePage too (@5101438 default 65001) | 28591 | List cell 'Code Page' | static_only |
| 'File/@RecordLimit' | attribute | int |  |  | textbox_RecordLimit ('Record Limit') | static_only |
| 'File/@OutputFileName' | attribute | enum | : No<br>FileName: File Name Only<br>Path: Full Path |  | combobox_OutputFileName (List 'Output File Name as Field') | static_only |
| 'File/@SearchSubDirs' | attribute | bool | True \| False | False | bool cell 'Search SubDirs' | static_only |
| 'FormatSpecificOptions/FieldLen' | element | string |  | 254 | String cell 'Field Length' | static_only |
| 'FormatSpecificOptions/ImportLine' | element | string |  | 1 | String/integer cell 'Start Data Import on Line' | static_only |
| 'FormatSpecificOptions/IgnoreQuotes' | element | enum | DoubleQuotes: Quotes<br>SingleQuotes: Single Quotes<br>True: Auto<br>False: None | DoubleQuotes | List cell 'Ignore Delimiters in Quotes' | static_only |
| 'FormatSpecificOptions/IgnoreErrors' | element | bool | True \| False | False | Bool cell 'Treat Read Errors as Warnings' | static_only |
| 'FormatSpecificOptions/QuoteRecordBreak' | element | bool | True \| False | False | Bool cell 'AMP Only: Allow Newlines in Quoted Fields' | static_only |
| 'FormatSpecificOptions/SingleThreadRead' | element | bool | True \| False | False | Bool cell 'AMP Only: Force Single-threaded Reading' | static_only |
| 'FormatSpecificOptions/DataRange' | element | enum | PickSheetName: Sheet Name<br>PickNamedRange: Named Range<br>ListSheetNames: Import only the list of sheet names | PickSheetName | List cell 'Data Range' (Excel input) | static_only |
| 'FormatSpecificOptions/SelectRange' | element | bool | True \| False | False | Bool cell 'Select Range (Cells, Rows or Columns)' | static_only |
| 'FormatSpecificOptions/RangeFrom' | element | string |  |  | String cell 'From' | static_only |
| 'FormatSpecificOptions/RangeTo' | element | string |  |  | String cell 'To' | static_only |
| 'FormatSpecificOptions/FirstRowData' | element | bool | True \| False | False | Bool cell 'First Row Contains Data' (Excel input) | static_only |

- 'File': **Text = input path; '|||sheet|||range' selector for Excel; wildcards * ? allowed (UpdateFormatSpecificOptions ldstr '*','?')** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileInput.Configure::SaveResultsToXml token=0x060003FD ldstr 'File'; DbFileInput_File::SaveFileName token=0x0600042D
- 'File/@FileFormat': **AyxData.dll resolves name and number mappings through FormatToLegacyInt at runtime. The sample files confirm XML occurrences only. The initial sample scan lacks codes 6, 8, 22, 54, 56, and 59.** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileInput_File::SaveFileName token=0x0600042D SetAttribute('FileFormat', FormatType.FormatForXml(DWC_GetFileNamedFormat(path))); DbFileInput_File::GetFormatNum token=0x0600042C GetAttribute('FileFormat') -> 'unknown' guard -> DWC_NameOfLegacyFormat; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatType::FormatForXml token=0x0600009B / FormatFromXml token=0x0600009C; SrcLib.Dll (native) sha256=f9e2beb4037d373f7e733300d4cf2051c270919a12bc48cea27b50ce839253a5; AyxData.dll (native exports FormatToLegacyInt rva 0x08c7c0, FileFormat::FileFormat(int) rva 0x08c9d0, DataWrapGetFileFormatId rva 0x08e270); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json)
- 'File/@MaxRecords': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddMaxRecordsOption token=0x06001073; UpdateFormatSpecificOptions token=0x06001064: if !m_bInput AddRecordLimitOption / if m_bRedirectedIO AddMaxRecordsOption; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileInput.Configure::UpdateSample token=0x06000406 ldstr 'RecordLimit','FileFormat'
- 'Passwords': **Obfuscated/encrypted by SrcUtils_DotNet.Passwords; value text is not plaintext** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'Passwords' SaveAsXml(Passwords.m_strEncryptedPasswords); DbFileOutput_File::SaveFileName token=0x06000383; AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::CreateEncryptionComboBox token=0x0600106D
- 'CachedCosmeticName': **Only for DCM/converged-connector connections; cached display name** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'aka:','CachedCosmeticName'
- 'FormatSpecificOptions': **Attributes FileFormat/RecordLimit/MaxRecords/Table (+Format, UseDcm in DCM mode); every other option is a child element <Name>value</Name>** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::SerializeOptions token=0x0600107A ldstr 'FormatSpecificOptions'; UpdateFormatSpecificOptions token=0x06001064 ldstr '<FormatSpecificOptions/>'; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Configure::SaveResultsToXml token=0x0600036A ldstr 'FormatSpecificOptions'
- 'FormatSpecificOptions/@UseDcm': **Set only when UseDcm** Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::WriteOptions token=0x060008C3 ldstr 'UseDcm','true'
- 'FormatSpecificOptions/@Format': **DCM mode uses Format (named or legacy number) instead of FileFormat** Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::WriteOptions token=0x060008C3 ldstr 'Format' FormatType.FormatForXml; ReadOptions (AlteryxGuiToolkit 0x06001055) ldstr 'Format'; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GcsOutputCefHandler::GetToolSchema token=0x0600034E '<FormatSpecificOptions UseDcm="true" Format="80" RecordLimit="" ConfigOnly="true">'
- 'FormatSpecificOptions/@FileFormat': **Same encoding as File/@FileFormat; '-1' when nothing selected** Evidence: SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 FormatSpecificOptionsUtils::WriteOptions token=0x060008C3 ldstr 'FileFormat' -> SetAttribute(FormatForXml(value)); AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::GetFormatSpecificOptions token=0x06001078 ldstr 'FileFormat','-1'
- 'FormatSpecificOptions/@RecordLimit': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddRecordLimitOption token=0x06001074 ldstr 'RecordLimit'; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 WriteOptions token=0x060008C3 ldstr 'RecordLimit'
- 'FormatSpecificOptions/@Table': **Written as attribute Table="Sheet1" or Table="Sheet1$A1:C5"; also encoded in File text after '|||'** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5188436 '<Option name="Table" desc="Sheet Name" type="SQLQuery" defaultValue="Sheet1" toolTip="Sheet1$A1:A3"/>' (input) and @5195056 (output); AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddTableOrQueryOption token=0x0600106C ldstr 'Table','SQLQuery'; SrcUtils_DotNet.dll sha256=f61da1f39c2aa062138f60ce0579e67ee1ab6c6168f0ae31f791669187eb96a9 WriteOptions token=0x060008C3 ldstr 'Table'
- 'FormatSpecificOptions/Delimeter': **Input variant is LockIn=True (declared); output variant LockIn=False. Misspelling 'Delimeter' is the real key** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5212118 '<Option name="Delimeter" desc="Delimiters" type="String" defaultValue="," toolTip="Special delimiters: \t \s \0" LockIn="False" />' (output) and @5209124 (input, LockIn=True)
- 'FormatSpecificOptions/HeaderRow': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5212384 '<Option name="HeaderRow" desc="First Row Contains Field Names" type="Bool" defaultValue="True" LockIn="False" />'
- 'FormatSpecificOptions/CodePage': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5215648 (csv) and @5101438 '<Option name="CodePage" desc="Code Page" type="List" defaultValue="65001">' (JSON/other input)
- 'File/@RecordLimit': **Observed as <File OutputFileName="Path" FileFormat="19" SearchSubDirs="False" RecordLimit=""> in RuntimeData\Macros\Supporting_Macros\Caching_Input_*.yxmc** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddRecordLimitOption token=0x06001074 ldstr 'RecordLimit'; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f DbFileInput.Configure::UpdateSample token=0x06000406
- 'File/@OutputFileName': **Adds a FileName column to the output; Python table_files.add_input_filename maps name/path/stem (stem unproven)** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddOutputFileNameOption token=0x0600106A ldstr 'OutputFileName','No','','File Name Only','FileName','Full Path','Path'
- 'File/@SearchSubDirs': **Attribute of <File> per RuntimeData\Macros\Supporting_Macros\Caching_Input_*.yxmc: <File OutputFileName="Path" FileFormat="19" SearchSubDirs="False" RecordLimit="">** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 FormatSpecificOptions::AddSearchSubDirsOption token=0x0600106B ldstr 'SearchSubDirs','bool'
- 'FormatSpecificOptions/FieldLen': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5209616 '<Option name="FieldLen" desc="Field Length" type="String" defaultValue="254" LockIn="True" />' (csv input)
- 'FormatSpecificOptions/ImportLine': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5209808 '<Option name="ImportLine" desc="Start Data Import on Line" type="String" defaultValue="1" LockIn="True" />' (csv input); @5191268 '<Option name="ImportLine" desc="Start Data Import on Line" type="integer" defaultValue="1" LockIn="False" />' (Excel input)
- 'FormatSpecificOptions/IgnoreQuotes': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5210026 '<Option name="IgnoreQuotes" desc="Ignore Delimiters in " type="List" defaultValue="DoubleQuotes" LockIn="True" >' + <Value> @5210258/@5210350/@5210456/@5210528
- 'FormatSpecificOptions/IgnoreErrors': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5210624 '<Option name="IgnoreErrors" desc="Treat Read Errors as Warnings" type="Bool" defaultValue="False" LockIn="True" />'
- 'FormatSpecificOptions/QuoteRecordBreak': **AMP-only option** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5211504 '<Option name="QuoteRecordBreak" desc="AMP Only: Allow Newlines in Quoted Fields" type="Bool" defaultValue="False" LockIn="True" />'
- 'FormatSpecificOptions/SingleThreadRead': **AMP-only option** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5211778 '<Option name="SingleThreadRead" desc="AMP Only: Force Single-threaded Reading" type="Bool" defaultValue="False" LockIn="True" />'
- 'FormatSpecificOptions/DataRange': **PickSheetName reveals Table/SelectRange/RangeFrom/RangeTo; PickNamedRange reveals Table only** Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5188724 '<Option name="DataRange" desc="Data Range" type="List" defaultValue="PickSheetName">' + <Value> @5188900/@5189698/@5189984; Visible children @5189004 Table, @5189158 SelectRange, @5189384 RangeFrom, @5189534 RangeTo
- 'FormatSpecificOptions/SelectRange': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5189158 (Visible) and @5190366 '<Option name="SelectRange" desc="Select Range (Cells, Rows or Columns)" type="Bool" defaultValue="False" conditionalComponent="True" />'
- 'FormatSpecificOptions/RangeFrom': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5189384 and @5190642 '<Option name="RangeFrom" desc="From" type="String" defaultValue="" conditionalComponent="True"/>'
- 'FormatSpecificOptions/RangeTo': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literals @5189534 and @5190840 '<Option name="RangeTo" desc="To" type="String" defaultValue="" conditionalComponent="True" />'
- 'FormatSpecificOptions/FirstRowData': Evidence: SrcDataWrap2.dll (native; UTF-16 option-schema literals, file offsets in contracts_base_srctdw2_option_literals.json) literal @5191076 '<Option name="FirstRowData" desc="First Row Contains Data" type="bool" defaultValue="False"/>'

### Select

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxSelect'
- GUI: AlteryxBasePluginsGui.AlteryxSelect.AlteryxSelect -> AlteryxGuiToolkit.Select.SelectConfigureV2
- Anchors: inputs = Input; outputs = Output

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f AlteryxSelect::GetInputConnections token=0x0600052C ldstr 'Input'; GetOutputConnections token=0x0600052D ldstr 'Output'; GetEngineEntryPoint token=0x06000529 ldstr 'AlteryxBasePluginsEngine.dll','AlteryxSelect'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'OrderChanged' | element_value_attr | bool | True \| False | False | dataGridView1 row drag / toolStrip Up/Down | static_only |
| 'CommaDecimal' | element_value_attr | bool | True \| False | False | cbCommaDecimal 'Use commas as decimal separators (String/Numeric conversions only)' | static_only |
| 'SelectFields/SelectField/@field' | attribute | string |  |  | dataGridView1 Col_FieldName | static_only |
| 'SelectFields/SelectField/@selected' | attribute | bool | True \| False | True | Col_Selected checkbox | static_only |
| 'SelectFields/SelectField/@rename' | attribute | string |  |  | Col_Rename | static_only |
| 'SelectFields/SelectField/@input' | attribute | string |  |  | Col_InputSource (Left_/Right_ prefixes in multi-input mode) | static_only |
| 'SelectFields/SelectField/@type' | attribute | enum | Bool \| Byte \| Int16 \| Int32 \| Int64 \| FixedDecimal \| Float \| Double \| Date \| Time \| DateTime \| Blob \| String \| WString \| V_String \| V_WString \| SpatialObj |  | Col_FieldType combo | static_only |
| 'SelectFields/SelectField/@forced' | attribute | bool | True |  | Type cell 'Forced' suffix | static_only |
| 'SelectFields/SelectField/@size' | attribute | int |  | DW2FieldType.GetDefaultSize(type) | Col_FieldSize | static_only |
| 'SelectFields/SelectField/@description' | attribute | string |  |  | Col_Description | static_only |

- 'OrderChanged': **Serialized as <OrderChanged value="True|False"/> (SrcNetXmlUtil.SaveAsXml bool overload)** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Data::ToXml token=0x060013B7 ldstr 'OrderChanged' SrcNetXmlUtil.SaveAsXml(bool)
- 'CommaDecimal': **Absent in older files; FromXml (0x060013B6) reads it** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Data::ToXml token=0x060013B7 ldstr 'CommaDecimal'; SelectConfigureV2::commaDecimal_CheckedChanged token=0x06001383
- 'SelectFields/SelectField/@field': **Includes pseudo-field '*Unknown' for dynamic/unknown columns** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'field'
- 'SelectFields/SelectField/@selected': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'selected'
- 'SelectFields/SelectField/@rename': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'rename' (written only when non-empty)
- 'SelectFields/SelectField/@input': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'input'; SelectConfigureV2 menu_SelectAllLeft_Click ldstr 'Left_'
- 'SelectFields/SelectField/@type': **Written only when the type differs from the incoming type** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'type'; SelectV2Field::GetValidNewTypes token=0x060013C7
- 'SelectFields/SelectField/@forced': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'forced','True'
- 'SelectFields/SelectField/@size': **Omitted for SpatialObj** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'size'; SrcUtils_DotNet.DW2FieldType::GetDefaultSize
- 'SelectFields/SelectField/@description': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'description'

### Filter

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxFilter'
- GUI: HTML plugin AlteryxBasePluginsGui.Filter.Filter (FilterGUI.html + filter.bundle.js), JSON->XML via HtmlGuiSdk
- Anchors: inputs = Input; outputs = True, False

Anchor evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Filter.Filter\AlteryxBasePluginsGui.Filter.FilterConfig.xml <OutputConnections><Connection Name="True" Label="T"/><Connection Name="False" Label="F"/>; EngineSettings EngineDllEntryPoint="AlteryxFilter"

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'Mode' | element | enum | Simple: Basic filter<br>Custom: Custom filter | Simple | RadioButton basicRadioButton/customRadioButton | static_only |
| 'Expression' | element | string |  |  | ayx ExpressionEditor dataName=Expression | static_only |
| 'Simple/Operator' | element | enum | numerical: = \| != \| < \| <= \| > \| >= \| IsNull \| IsNotNull<br>string: = \| != \| < \| > \| Contains \| NotContains \| IsNull \| IsNotNull \| IsEmpty \| IsNotEmpty<br>boolean: IsTrue \| IsFalse \| IsNull \| IsNotNull<br>date: = \| != \| < \| <= \| > \| >= \| IsNull \| IsNotNull \| DateRange \| PeriodAfter \| PeriodBefore<br>dateTime: = \| != \| < \| <= \| > \| >= \| IsNull \| IsNotNull \| DateRange \| PeriodAfter \| PeriodBefore<br>time: IsNull \| IsNotNull<br>unknown: IsNull \| IsNotNull |  | operatorDropDown (StringSelector 'Operator') | static_only |
| 'Simple/Field' | element | string |  |  | pickField (FieldSelector fieldType 'NoBlob') | static_only |
| 'Simple/Operands/Operand' | element | string |  |  | textForOperand / date / dateTime operand widgets | static_only |
| 'Simple/Operands/IgnoreTimeInDateTime' | element | bool | True \| False | True (first config) | CheckBox ignoreTimeInDateTime | static_only |
| 'Simple/Operands/DateType' | element | enum | fixed: Fixed<br>today: Today (dynamic)<br>tomorrow: Tomorrow (dynamic)<br>yesterday: Yesterday (dynamic) | fixed | DropDown operandDateType | static_only |
| 'Simple/Operands/StartDate' | element | string |  |  | startDateRangeOperand / startDateTimeRangeOperand | static_only |
| 'Simple/Operands/EndDate' | element | string |  |  | endDateRangeOperand / endDateTimeRangeOperand | static_only |
| 'Simple/Operands/PeriodDate' | element | string |  |  | periodBeforeDateOperand / periodAfterDateOperand | static_only |
| 'Simple/Operands/PeriodType' | element | enum | days: Days<br>weeks: Weeks<br>months: Months<br>quarters: Quarters<br>years: Years |  | DropDown periodBefore/AfterPeriodType | static_only |
| 'Simple/Operands/PeriodCount' | element | int |  | 0 | NumericSpinner periodBefore/AfterPeriodCount (min 0) | static_only |

- 'Mode': **Older files store Mode=Simple together with Expression (DE21608: Expression is now deleted when Simple); files without <Simple> and with a non-empty Expression are treated as Custom on load** Evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Filter.Filter\FilterGUI.html lines 216,223,461; filter.bundle.js @190946 'Validate the mode so it is either Simple or Custom' else setMode('Simple')
- 'Expression': **Text node; leading/trailing whitespace makes the SDK emit CDATA (Manager.jsx GetNodeType)** Evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Filter.Filter\FilterGUI.html line 442 and BeforeGetConfiguration lines 758-769 (delete Expression when Mode=='Simple'; delete Simple when Mode=='Custom')
- 'Simple/Operator': **Stored values are the operator tokens, not the labels (e.g. 'Comes before (<)' -> '<')** Evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Filter.Filter\filter.bundle.js offsets 165700-170600: operator option lists keyed by field type (fieldTypeToOperatorList: Bool->boolean, Int16/Int32/Int64/FixedDecimal/Float/Double/Byte->numerical, V_String/V_WString/String/WString->string, Date->date, DateTime->dateTime, Time->time, Unknown->unknown)
- 'Simple/Field': Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html line 464 new AlteryxDataItems.FieldSelector('Field', {manager, fieldType: 'NoBlob'})
- 'Simple/Operands/Operand': Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html lines 467,470-472,475; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Operand></Operand> when the operator takes no operand
- 'Simple/Operands/IgnoreTimeInDateTime': Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html lines 468,568-574 (noIgnoreTimeInDateTimeNode / IsFirstConfig -> true)
- 'Simple/Operands/DateType': Evidence: D:\Alteryx\bin\HtmlPlugins\filter.bundle.js @169175 operandDateTypeOptionList; FilterGUI.html 552-554 default 'fixed'
- 'Simple/Operands/StartDate': **Date or DateTime text per field type; used with DateRange** Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html lines 472,474
- 'Simple/Operands/EndDate': Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html lines 473,476
- 'Simple/Operands/PeriodDate': **Used with PeriodAfter/PeriodBefore** Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html lines 476-477
- 'Simple/Operands/PeriodType': Evidence: D:\Alteryx\bin\HtmlPlugins\filter.bundle.js @169622 periodTypeOptionList; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <PeriodType></PeriodType>
- 'Simple/Operands/PeriodCount': Evidence: D:\Alteryx\bin\HtmlPlugins\FilterGUI.html lines 479-481; filter.bundle.js @182233 setValue(0)

### Formula

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxFormula'
- GUI: HTML plugin AlteryxBasePluginsGui.Formula.Formula (FormulaGui.html + HtmlGuiSdk 'Formula' widget)
- Anchors: inputs = Input; outputs = Output

Anchor evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Formula.Formula\AlteryxBasePluginsGui.Formula.FormulaConfig.xml <InputConnections><Connection Name="Input"/> <OutputConnections><Connection Name="Output"/>

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'FormulaFields' | element | container |  |  | alteryx-pluginwidget type=Formula dataName=FormulaFields | static_only |
| 'FormulaFields/FormulaField/@expression' | attribute | string |  |  | formula expression editor | static_only |
| 'FormulaFields/FormulaField/@field' | attribute | string |  |  | field drop-down (existing or new field) | static_only |
| 'FormulaFields/FormulaField/@size' | attribute | string |  | 1073741823 (new V_WString field) | type/size selector | static_only |
| 'FormulaFields/FormulaField/@type' | attribute | enum | Bool \| Byte \| Int16 \| Int32 \| Int64 \| FixedDecimal \| Float \| Double \| Date \| Time \| DateTime \| Blob \| String \| WString \| V_String \| V_WString \| SpatialObj | V_WString (new field) | type selector | static_only |
| 'FormulaFields/FormulaField/@enabled' | attribute | bool | true |  | formula row enable toggle (feature-flagged) | static_only |

- 'FormulaFields': **Rows with empty field AND empty/null expression are dropped before saving** Evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Formula.Formula\FormulaGui.html line 18; designerDesktop.bundle.js.map source 118 FormulaData.jsx ToJson: DataName 'FormulaFields', DataItem {FormulaField: [...]}; AlteryxGuiToolkit.dll JavaScriptPluginGui.JavaScriptPluginConfigure::SerializeJson token=0x060002A4 (Newtonsoft.Json.JsonConvert.DeserializeXmlNode(json, 'Configuration'))
- 'FormulaFields/FormulaField/@expression': **Attribute value: the CDATA whitespace rule does not apply (attributes are plain text); XML-escaped in the file** Evidence: D:\Alteryx\bin\HtmlPlugins\FormulaData.jsx ToJson: '@expression': val['@expression']; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <FormulaField expression="[First Name]+&quot; &quot;+[Last Name]" field="Full Name" size="35" type="V_WString" />
- 'FormulaFields/FormulaField/@field': Evidence: D:\Alteryx\bin\HtmlPlugins\FormulaData.jsx ToJson '@field'; FromJson re-syncs @type/@size from upstream field info
- 'FormulaFields/FormulaField/@size': **For FixedDecimal the size is 'precision.scale' (FromJson: nSize + '.' + nScale)** Evidence: D:\Alteryx\bin\HtmlPlugins\FormulaData.jsx addFormula '@size': '1073741823', '@type': 'V_WString'
- 'FormulaFields/FormulaField/@type': **Type domain is the SDK FormulaData.DataTypes list (same vocabulary as Select)** Evidence: D:\Alteryx\bin\HtmlPlugins\FormulaData.jsx addFormula; SelectV2Field::GetValidNewTypes (AlteryxGuiToolkit 0x060013C7) lists the same type names
- 'FormulaFields/FormulaField/@enabled': **Present only when a row is explicitly enabled under the toggle; the Python side treats enabled=False as skip** Evidence: D:\Alteryx\bin\HtmlPlugins\FormulaData.jsx addFormula ...(toggleButtonFeatureFlag && {'@enabled':'true'}); ToJson ...(val['@enabled'] && {'@enabled': val['@enabled']})

### Summarize

- Engine: 'AlteryxSpatialPluginsEngine.dll!AlteryxSummarize'
- GUI: AlteryxSpatialPluginsGui.Summarize.Configure
- Anchors: inputs = Input; outputs = Output

Anchor evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Summarize::GetInputConnections token=0x060000A2 ldstr 'Input'; GetOutputConnections token=0x060000A3 ldstr 'Output'; GetEngineEntryPoint token=0x0600009F ldstr 'AlteryxSpatialPluginsEngine.dll','AlteryxSummarize'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'SummarizeFields' | element | container |  |  | dataGridView_Actions | static_only |
| 'SummarizeFields/SummarizeField/@field' | attribute | string |  |  | field selector | static_only |
| 'SummarizeFields/SummarizeField/@action' | attribute | enum | GroupBy: Group By<br>Sum: Sum<br>Count: Count<br>CountNonNull: Count Non Null<br>CountDistinct: Count Distinct<br>CountDistinctNonNull: Count Distinct Non Null<br>CountNull: Count Null<br>Min: Min<br>Max: Max<br>NPV: Net Present Value (NPV)<br>XNPV: Net Present Value w/ Dates (XNPV)<br>IRR: Internal Rate of Return (IRR)<br>XIRR: Internal Rate of Return w/ Dates (XIRR)<br>MIRR: Modified Internal Rate of Return (MIRR)<br>MXIRR: Modified Internal Rate of Return w/ Dates (MXIRR)<br>Avg: Average<br>Prod: Summarize Plugins Mathematical Product<br>Percentile: Percentile<br>Median: Median<br>Mode: Mode<br>StdDev: Standard Deviation<br>Variance: Variance<br>AvgNo0: Average - Ignore 0's<br>PctlNo0: Percentile - Ignore 0's<br>MedianNo0: Median - Ignore 0's<br>ModeNo0: Mode - Ignore 0's<br>StdDevNo0: Standard Deviation - Ignore 0's<br>VarianceNo0: Variance - Ignore 0's<br>First: First<br>Last: Last<br>CountBlank: Count Blank<br>CountNonBlank: Count Non Blank<br>Concat: Concatenate<br>ConcatDistinct: Concatenate Distinct<br>Longest: Longest<br>Shortest: Shortest<br>SpatialObjCombine: Combine<br>SpatialObjIntersect: Create Intersection<br>SpatialObjBR: Create Bounding Rect<br>SpatialObjConvexHull: Create Convex Hull<br>SpatialObjCentroid: Create Centroid<br>RptHorizontal: Combine Horizontal<br>RptVertical: Combine Vertical |  | action combo (Method column) | static_only |
| 'SummarizeFields/SummarizeField/@rename' | attribute | string |  | GetDefaultName: action_field (GroupBy -> field name) | rename cell | static_only |
| 'SummarizeFields/SummarizeField/Concat_Start' | element | string |  |  | Concat properties | static_only |
| 'SummarizeFields/SummarizeField/Separator' | element | string |  | , | Concat/ConcatDistinct separator | static_only |
| 'SummarizeFields/SummarizeField/Concat_End' | element | string |  |  | Concat properties | static_only |
| 'SummarizeFields/SummarizeField/ConcatDistinct_Start' | element | string |  |  | ConcatDistinct properties | static_only |
| 'SummarizeFields/SummarizeField/ConcatDistinct_End' | element | string |  |  | ConcatDistinct properties | static_only |
| 'SummarizeFields/SummarizeField/DiscountRate' | element | number |  |  | NPV/XNPV parameter | static_only |
| 'SummarizeFields/SummarizeField/DateField' | element | string |  |  | XIRR/MXIRR/XNPV date field | static_only |
| 'SummarizeFields/SummarizeField/FinanceRate' | element | number |  |  | MIRR/MXIRR parameter | static_only |
| 'SummarizeFields/SummarizeField/ReinvestRate' | element | number |  |  | MIRR/MXIRR parameter | static_only |
| 'SummarizeFields/SummarizeField/Percentile' | element | number |  |  | Percentile/PctlNo0 parameter | static_only |

- 'SummarizeFields': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SaveResultsToXml token=0x0600008D ldstr 'SummarizeFields'; GetConfigurationControl token=0x0600008C ldstr 'SummarizeFields','SummarizeField'
- 'SummarizeFields/SummarizeField/@field': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SaveResultsToXml token=0x0600008D ldstr 'SummarizeField','field' SetAttribute
- 'SummarizeFields/SummarizeField/@action': **45 stored values; the list is data-driven per field type category (Group By/Numeric/Finance/String/Spatial/Report)** Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::.ctor token=0x06000075 label/value pairs (ldstr 'Group By','GroupBy' ... 'Combine Vertical','RptVertical'); SaveResultsToXml token=0x0600008D ldstr 'action'
- 'SummarizeFields/SummarizeField/@rename': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SaveResultsToXml token=0x0600008D ldstr 'rename'; GetDefaultName token=0x06000088 ldstr 'Count','GroupBy','_'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <SummarizeField field="amt" action="Sum" rename="Sum_amt" />
- 'SummarizeFields/SummarizeField/Concat_Start': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr '<Properties />','Concat','Concat_Start'
- 'SummarizeFields/SummarizeField/Separator': **Samples: <Separator>\n</Separator> and <Separator>&gt;,&lt;</Separator>** Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'Separator'; .ctor ldstr ','; GetConfigurationControl token=0x0600008C ldstr 'Separator'
- 'SummarizeFields/SummarizeField/Concat_End': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'Concat_End'
- 'SummarizeFields/SummarizeField/ConcatDistinct_Start': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'ConcatDistinct','ConcatDistinct_Start'
- 'SummarizeFields/SummarizeField/ConcatDistinct_End': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'ConcatDistinct_End'
- 'SummarizeFields/SummarizeField/DiscountRate': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'NPV','DiscountRate','XNPV'
- 'SummarizeFields/SummarizeField/DateField': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'XIRR','DateField','MXIRR','XNPV'
- 'SummarizeFields/SummarizeField/FinanceRate': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'MIRR','FinanceRate','ReinvestRate'
- 'SummarizeFields/SummarizeField/ReinvestRate': Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'ReinvestRate'
- 'SummarizeFields/SummarizeField/Percentile': **Element holds the percentile value (0-1 vs 0-100 unproven)** Evidence: AlteryxSpatialPluginsGui.dll sha256=9127380c1d13155d98734c20e19f83adc874b81ce0cf3489386f8add67fcef6e Configure::SavePropertiesForLastRow token=0x06000090 ldstr 'Percentile','PctlNo0','Percentile'

### Join

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxJoin'
- GUI: AlteryxBasePluginsGui.Join.Configure (+ AlteryxGuiToolkit.Select.SelectConfigureV2 for the Join output)
- Anchors: inputs = Left, Right; outputs = Left, Join, Right

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Join::GetInputConnections token=0x06000113 ldstr 'Left','Left','Right','Right'; GetOutputConnections token=0x06000114 ldstr 'Left','Left','Join','Join','Right','Right'; GetEngineEntryPoint token=0x06000110 ldstr 'AlteryxBasePluginsEngine.dll','AlteryxJoin'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| '@joinByRecordPos' | attribute | bool | True \| False | False | radio_RecordPos 'Join by Record Position' / radio_SpecificFields 'Join by Specific Fields' | static_only |
| 'JoinInfo' | element | container |  |  | joinGrid1 (Fields) | static_only |
| 'JoinInfo/@connection' | attribute | enum | Left \| Right |  | join grid | static_only |
| 'JoinInfo/Field/@field' | attribute | string |  |  | joinGrid1 key fields | static_only |
| 'SelectConfiguration/Configuration/@outputConnection' | attribute | enum | Join \| Left \| Right \| Output | Join | SelectConfigureV2 (AlteryxGuiToolkit) | static_only |
| 'SelectConfiguration/Configuration/OrderChanged' | element_value_attr | bool | True \| False | False | dataGridView1 row drag / toolStrip Up/Down | static_only |
| 'SelectConfiguration/Configuration/CommaDecimal' | element_value_attr | bool | True \| False | False | cbCommaDecimal 'Use commas as decimal separators (String/Numeric conversions only)' | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@field' | attribute | string |  |  | dataGridView1 Col_FieldName | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@selected' | attribute | bool | True \| False | True | Col_Selected checkbox | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@rename' | attribute | string |  |  | Col_Rename | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@input' | attribute | string |  |  | Col_InputSource (Left_/Right_ prefixes in multi-input mode) | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@type' | attribute | enum | Bool \| Byte \| Int16 \| Int32 \| Int64 \| FixedDecimal \| Float \| Double \| Date \| Time \| DateTime \| Blob \| String \| WString \| V_String \| V_WString \| SpatialObj |  | Col_FieldType combo | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@forced' | attribute | bool | True |  | Type cell 'Forced' suffix | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@size' | attribute | int |  | DW2FieldType.GetDefaultSize(type) | Col_FieldSize | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@description' | attribute | string |  |  | Col_Description | static_only |

- '@joinByRecordPos': **Attribute of <Configuration>** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Join.Configure::SaveResultsToXml token=0x0600010B ldstr 'joinByRecordPos' radio_RecordPos.Checked.ToString() -> SetAttribute; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Configuration joinByRecordPos="False">
- 'JoinInfo': **One <JoinInfo> per input; empty element when joining by record position** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Join.Configure::GetConfigurationControl token=0x0600010A ldstr 'JoinInfo','Left','Right'; SaveResultsToXml token=0x0600010B m_dataMgr.ToXml
- 'JoinInfo/@connection': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Join.Configure::GetConfigurationControl token=0x0600010A ldstr 'Left','Right'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) e.g. 01 Tutorials\03 Blend and Analyze Data\32 Splitting a String Column.yxmd <JoinInfo connection="Left">
- 'JoinInfo/Field/@field': **Stored keys are the original field names; the nested Select renames Right keys with the 'Right_' prefix** Evidence: D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <JoinInfo connection="Left"><Field field="UserID" /></JoinInfo>; AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GetConfigurationControl token=0x0600010A ldstr 'SelectConfiguration','Configuration','Left_','Right_'
- 'SelectConfiguration/Configuration/@outputConnection': **GUI writes exactly one nested Select configuration; Join only exposes the 'Join' output configuration** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Join.Configure::SaveResultsToXml token=0x0600010B ldstr 'outputConnection','Join'; AppendFields.Configure::SaveResultsToXml token=0x06000525 ldstr 'outputConnection','Output'
- 'SelectConfiguration/Configuration/OrderChanged': **Serialized as <OrderChanged value="True|False"/> (SrcNetXmlUtil.SaveAsXml bool overload)** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Data::ToXml token=0x060013B7 ldstr 'OrderChanged' SrcNetXmlUtil.SaveAsXml(bool)
- 'SelectConfiguration/Configuration/CommaDecimal': **Absent in older files; FromXml (0x060013B6) reads it** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Data::ToXml token=0x060013B7 ldstr 'CommaDecimal'; SelectConfigureV2::commaDecimal_CheckedChanged token=0x06001383
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@field': **Includes pseudo-field '*Unknown' for dynamic/unknown columns** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'field'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@selected': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'selected'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@rename': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'rename' (written only when non-empty)
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@input': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'input'; SelectConfigureV2 menu_SelectAllLeft_Click ldstr 'Left_'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@type': **Written only when the type differs from the incoming type** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'type'; SelectV2Field::GetValidNewTypes token=0x060013C7
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@forced': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'forced','True'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@size': **Omitted for SpatialObj** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'size'; SrcUtils_DotNet.DW2FieldType::GetDefaultSize
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@description': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'description'

### Union

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxUnion'
- GUI: AlteryxBasePluginsGui.Union.Configure
- Anchors: inputs = Input (multiple); outputs = Output

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Union::GetInputConnections token=0x06000032 ldstr 'Input'; GetOutputConnections token=0x06000033 ldstr 'Output'; GetEngineEntryPoint token=0x0600002F ldstr 'AlteryxBasePluginsEngine.dll','AlteryxUnion'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'Mode' | element | enum | ByName: Auto Config by Name<br>ByPos: Auto Config by Position<br>Custom: Manually Configure Fields | ByName | comboBox_Mode | static_only |
| 'AutoResetMode' | element | enum | ByName \| ByPos \| Custom \| Manual \| ManualDelayed | ByName | comboBox_Mode + checkBox_Optimized 'Non Blocking - Metainfo Will Not Change' | static_only |
| 'ByName_ErrorMode' | element | enum | Error: Error - Stop Processing Records<br>Warning: Warning - Continue Processing Records<br>Ignore: Ignore - Continue Processing Records | Warning | comboBox_ByName_Error | static_only |
| 'ByName_OutputMode' | element | enum | All: Output All Fields<br>Subset: Output Common Subset of Fields | All | comboBox_ByName_OutputMode | static_only |
| 'SetOutputOrder' | element_value_attr | bool | True \| False | False | checkBox_OutputOrder 'Set a Specific Output Order' | static_only |
| 'OutputOrder' | element | container |  |  | listBox_OutputOrder + button_Up/Down | static_only |
| 'OutputOrder/Connection' | element | string |  |  | listBox_OutputOrder items '#N' | static_only |
| 'MultiMetaInfo' | element | container |  |  | theGrid (manual field mapping) | static_only |

- 'Mode': **Observed stored values: ByName, ByPos, ManualDelayed. The exact index->value mapping (which combo index yields Manual vs ManualDelayed) is inferred from IL order, not decompiled** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Union.Configure::SaveResultsToXml token=0x06000013 ldstr 'ByPos','ByName' ... 'Mode' SaveAsXml; GetConfigurationControl token=0x06000012 ldstr 'Auto Config by Name','Auto Config by Position','Manually Configure Fields','Mode','ByName','Manual','ManualDelayed','ByPos'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) observed <Mode>ByName</Mode>, <Mode>ByPos</Mode>, <Mode>ManualDelayed</Mode>
- 'AutoResetMode': **'Manual' vs 'ManualDelayed' is selected by checkBox_Optimized** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Union.Configure::SaveResultsToXml token=0x06000013 ldstr 'Manual','ManualDelayed','AutoResetMode' m_eAutoResetMode.ToString() -> SaveAsXml; GetConfigurationControl token=0x06000012 ldstr 'AutoResetMode','ByName','ByPos','Custom','Manual','ManualDelayed'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) observed <AutoResetMode>Custom</AutoResetMode> together with <Mode>ManualDelayed</Mode>
- 'ByName_ErrorMode': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Union.Configure::GetConfigurationControl token=0x06000012 ldstr 'Error - Stop Processing Records','Error','Warning - Continue Processing Records','Warning','Ignore - Continue Processing Records','Ignore','ByName_ErrorMode'; SaveResultsToXml token=0x06000013 ldstr 'ByName_ErrorMode'
- 'ByName_OutputMode': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GetConfigurationControl token=0x06000012 ldstr 'Output All Fields','All','Output Common Subset of Fields','Subset','ByName_OutputMode'; SaveResultsToXml token=0x06000013 ldstr 'ByName_OutputMode'
- 'SetOutputOrder': **Serialized as <SetOutputOrder value="True"/>** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000013 ldstr 'SetOutputOrder' checkBox_OutputOrder.Checked -> SaveAsXml(bool)
- 'OutputOrder': **Written only when SetOutputOrder is checked** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000013 ldstr 'OutputOrder','Connection' listBox items -> SetValue; button_Right_Click ldstr 'Col'
- 'OutputOrder/Connection': **Text is '#<input connection number>'** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000013 ldstr 'Connection'; GetConfigurationControl token=0x06000012 ldstr 'OutputOrder','Connection'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <OutputOrder><Connection>#5</Connection><Connection>#1</Connection></OutputOrder>
- 'MultiMetaInfo': **Only in manual (Custom) mode; <MetaInfo name="#1"><RecordInfo><Field ... column="N"/></RecordInfo></MetaInfo>** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000013 ldstr 'MultiMetaInfo','MetaInfo','name','RecordInfo','column' FieldInfoXml.GetOriginalXml -> SetAttribute('column')

### Sort

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxSort'
- GUI: AlteryxBasePluginsGui.Sort.Configure
- Anchors: inputs = Input; outputs = Output

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Sort::GetInputConnections token=0x060001E7 ldstr 'Input'; GetOutputConnections token=0x060001E8 ldstr 'Output'; GetEngineEntryPoint token=0x060001E4 ldstr 'AlteryxBasePluginsEngine.dll','AlteryxSort'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'SortInfo' | element | container |  | <SortInfo locale="0"/> | dataGridView_Fields | static_only |
| 'SortInfo/@locale' | attribute | int |  | 0 | comboBox_Locale 'Sort Locale' (enabled by checkBox_Dictionary 'Use Dictionary Order') | static_only |
| 'SortInfo/Field/@field' | attribute | string |  |  | dataGridView_Fields Column_FieldName | static_only |
| 'SortInfo/Field/@order' | attribute | enum | Ascending: Ascending<br>Descending: Descending | Ascending | Column_Order combo (dictSortOptions) | static_only |

- 'SortInfo': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Sort.Configure::SaveResultsToXml token=0x060001CD ldstr 'SortInfo' GetOrCreateChildNode; GetConfigurationControl token=0x060001CE ldstr 'SortInfo'
- 'SortInfo/@locale': **Windows LCID; 0 when dictionary order is not used** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x060001CD: if checkBox_Dictionary.Visible -> comboBox_Locale.SelectedItem.Value(LocaleInfo).nId.ToString() -> SetAttribute('locale'); GetConfigurationControl token=0x060001CE ldstr 'locale'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) observed locale values: 0 (26 nodes), 1033 (1 node)
- 'SortInfo/Field/@field': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x060001CD ldstr 'Field','field' SetAttribute(m_mapRenamedFields lookup)
- 'SortInfo/Field/@order': **Legacy 'Asc' appears in older sample files but is not produced by this GUI version; engine acceptance of 'Asc' unproven** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x060001CD ldstr 'order' dictSortOptions[display] -> SetAttribute; LoadSortOptionsForCurrentLanguage token=0x060001CA dictSortOptions['Ascending']='Ascending', ['Descending']='Descending'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) observed: Ascending (13), Descending (18), Asc (40, legacy files)

### AppendFields

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxAppendFields'
- GUI: AlteryxBasePluginsGui.AppendFields.Configure (+ AlteryxGuiToolkit.Select for the Output)
- Anchors: inputs = Targets, Source; outputs = Output

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f AppendFields::GetInputConnections token=0x06000520 ldstr 'Targets','Targets' (ints 84='T', 83='S' -> 'Source'); GetOutputConnections token=0x06000521 ldstr 'Output'; GetEngineEntryPoint token=0x0600051D ldstr 'AlteryxBasePluginsEngine.dll','AlteryxAppendFields'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'CartesianMode' | element | enum | Allow: Allow All Appends<br>Warn: Warn on appends of more than 16 Records<br>Error: Error on appends of more than 16 Records | Error | DataItem 'CartesianMode' (radio buttons) | static_only |
| 'SelectConfiguration/Configuration/@outputConnection' | attribute | enum | Join \| Left \| Right \| Output | Join | SelectConfigureV2 (AlteryxGuiToolkit) | static_only |
| 'SelectConfiguration/Configuration/OrderChanged' | element_value_attr | bool | True \| False | False | dataGridView1 row drag / toolStrip Up/Down | static_only |
| 'SelectConfiguration/Configuration/CommaDecimal' | element_value_attr | bool | True \| False | False | cbCommaDecimal 'Use commas as decimal separators (String/Numeric conversions only)' | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@field' | attribute | string |  |  | dataGridView1 Col_FieldName | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@selected' | attribute | bool | True \| False | True | Col_Selected checkbox | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@rename' | attribute | string |  |  | Col_Rename | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@input' | attribute | string |  |  | Col_InputSource (Left_/Right_ prefixes in multi-input mode) | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@type' | attribute | enum | Bool \| Byte \| Int16 \| Int32 \| Int64 \| FixedDecimal \| Float \| Double \| Date \| Time \| DateTime \| Blob \| String \| WString \| V_String \| V_WString \| SpatialObj |  | Col_FieldType combo | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@forced' | attribute | bool | True |  | Type cell 'Forced' suffix | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@size' | attribute | int |  | DW2FieldType.GetDefaultSize(type) | Col_FieldSize | static_only |
| 'SelectConfiguration/Configuration/SelectFields/SelectField/@description' | attribute | string |  |  | Col_Description | static_only |

- 'CartesianMode': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f AppendFields.Configure::GetConfigurationControl token=0x06000524 ldstr 'CartesianMode','Allow All Appends','Allow','Warn on appends of more than 16 Records','Warn','Error on appends of more than 16 Records','Error'; SaveResultsToXml token=0x06000525 DataItem.ToXml; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) all 11 AppendFields nodes <CartesianMode>Error</CartesianMode>
- 'SelectConfiguration/Configuration/@outputConnection': **GUI writes exactly one nested Select configuration; Join only exposes the 'Join' output configuration** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f Join.Configure::SaveResultsToXml token=0x0600010B ldstr 'outputConnection','Join'; AppendFields.Configure::SaveResultsToXml token=0x06000525 ldstr 'outputConnection','Output'
- 'SelectConfiguration/Configuration/OrderChanged': **Serialized as <OrderChanged value="True|False"/> (SrcNetXmlUtil.SaveAsXml bool overload)** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Data::ToXml token=0x060013B7 ldstr 'OrderChanged' SrcNetXmlUtil.SaveAsXml(bool)
- 'SelectConfiguration/Configuration/CommaDecimal': **Absent in older files; FromXml (0x060013B6) reads it** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Data::ToXml token=0x060013B7 ldstr 'CommaDecimal'; SelectConfigureV2::commaDecimal_CheckedChanged token=0x06001383
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@field': **Includes pseudo-field '*Unknown' for dynamic/unknown columns** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'field'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@selected': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'selected'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@rename': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'rename' (written only when non-empty)
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@input': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'input'; SelectConfigureV2 menu_SelectAllLeft_Click ldstr 'Left_'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@type': **Written only when the type differs from the incoming type** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'type'; SelectV2Field::GetValidNewTypes token=0x060013C7
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@forced': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'forced','True'
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@size': **Omitted for SpatialObj** Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'size'; SrcUtils_DotNet.DW2FieldType::GetDefaultSize
- 'SelectConfiguration/Configuration/SelectFields/SelectField/@description': Evidence: AlteryxGuiToolkit.dll sha256=a0ac2d53ef392608c07c17be08a88ee4dac19afff1ace31184dedde1f0aff1d3 SelectV2Field::ToXml token=0x060013D0 ldstr 'description'

### TextInput

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxTextInput'
- GUI: AlteryxBasePluginsGui.TextInput.Configure (grid editor or embedded spreadsheet)
- Anchors: inputs = *(none)*; outputs = Output

Anchor evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f TextInput::GetOutputConnections token=0x06000063 ldstr 'Output' (no GetInputConnections body); GetEngineEntryPoint token=0x0600005F ldstr 'AlteryxBasePluginsEngine.dll','AlteryxTextInput'

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'NumRows' | element_value_attr | int |  |  | grid row count | static_only |
| 'Fields' | element | container |  |  | grid columns | static_only |
| 'Fields/Field/@name' | attribute | string |  |  | grid header row | static_only |
| 'Data' | element | container |  |  | grid cells | static_only |
| 'Data/r' | element | container |  |  | grid row | static_only |
| 'Data/r/c' | element | string |  |  | grid cell | static_only |

- 'NumRows': **Serialized as <NumRows value="N"/>** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f TextInput.Configure::SaveResultsToXml token=0x06000048 ldstr 'NumRows' SaveAsXml(int); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <NumRows value="5448" />
- 'Fields': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000048 ldstr 'Fields' CreateElement
- 'Fields/Field/@name': **Field types/sizes are not stored; they are inferred by the engine** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000048 ldstr 'Field','name' SetAttribute
- 'Data': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000048 ldstr 'Data' CreateElement
- 'Data/r': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000048 ldstr 'r' CreateElement
- 'Data/r/c': **Empty cells are empty elements; null vs empty-string distinction is not stored** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000048 ldstr 'c' CreateElement SetValue; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Data><r><c>2022-01-01</c>...</r></Data>

### FindReplace

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxFindReplace'
- GUI: AlteryxBasePluginsGui.FindReplace.Configure
- Anchors: inputs = Targets, Source; outputs = Output

The Classic proof workflow connects `Targets` and `Source` to FindReplace and captures the `Output` anchor. GUI field selectors are declared by `FindReplace.Configure::GetConfigurationControl` at token `0x06000187`. [Classic fixture](../../tests/fixtures/native_contracts/findreplace_classic_2025_1.json)

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'FieldFind' | element | string |  |  | DataItem 'FieldFind' (field selector) | static_only |
| 'FieldSearch' | element | string |  |  | DataItem 'FieldSearch' (text) | static_only |
| 'ReplaceFoundField' | element | string |  |  | DataItem 'ReplaceFoundField' | static_only |
| 'FindMode' | element | enum | FindAny: Find Any<br>FindBegin: Find Begin<br>FindWhole: Find Whole | FindAny | DataItem 'FindMode' (StringSelector) | static_only |
| 'NoCase' | element_value_attr | bool | True \| False | False | DataItem 'NoCase' (check box) | static_only |
| 'MatchWholeWord' | element_value_attr | bool | True \| False | False | DataItem 'MatchWholeWord' | static_only |
| 'ReplaceMode' | element | enum | Append: Append<br>Replace: Replace | Replace | DataItem 'ReplaceMode' (radio) | static_only |
| 'ReplaceMultipleFound' | element_value_attr | bool | True \| False | True | DataItem 'ReplaceMultipleFound' | static_only |
| 'ReplaceAppendFields' | element | container |  | <ReplaceAppendFields /> | field multi-selector (Append mode) | static_only |
| 'ReplaceAppendFields/Field/@field' | attribute | string |  |  | field multi-selector | static_only |

- 'FieldFind': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f FindReplace.Configure::GetConfigurationControl token=0x06000187 ldstr 'FieldFind'; SaveResultsToXml token=0x06000188 DataItem.ToXml
- 'FieldSearch': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GetConfigurationControl token=0x06000187 ldstr 'FieldSearch'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <FieldSearch>word</FieldSearch>
- 'ReplaceFoundField': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GetConfigurationControl token=0x06000187 ldstr 'ReplaceFoundField'
- 'FindMode': **Only these three values are declared; 'FindEnd'/'FindEntire' accepted by the Python side do not exist** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f GetConfigurationControl token=0x06000187 ldstr 'FindMode','FindAny','FindWhole','FindBegin'; SaveResultsToXml token=0x06000188 ldstr 'FindAny','FindBegin','FindWhole','FindMode'
- 'NoCase': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000188 ldstr 'NoCase' SaveAsXml(bool); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <NoCase value="False" />
- 'MatchWholeWord': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000188 ldstr 'MatchWholeWord'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <MatchWholeWord value="False" />
- 'ReplaceMode': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000188 ldstr 'Append','Replace','ReplaceMode'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <ReplaceMode>Replace</ReplaceMode> / <ReplaceMode>Append</ReplaceMode>
- 'ReplaceMultipleFound': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000188 ldstr 'ReplaceMultipleFound'; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <ReplaceMultipleFound value="True" />
- 'ReplaceAppendFields': **Only written in Append mode; <Field field="..."/> children** Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000188 ldstr 'ReplaceAppendFields','Field','field'
- 'ReplaceAppendFields/Field/@field': Evidence: AlteryxBasePluginsGui.dll sha256=a61ada793a53f243425124d015f30463236153b266c76bdaa36f12c0a4ee2f56 MVID=567e1f31-7aa3-4755-abc8-d47f9ccd6d5f SaveResultsToXml token=0x06000188 ldstr 'Field','field' SetAttribute

### CrossTab

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxCrossTab'
- GUI: HTML plugin AlteryxBasePluginsGui.CrossTab.CrossTab (React app: _buildDist/static/js/8.de8210dc.chunk.js + main.d42e84d4.chunk.js module 367)
- Anchors: inputs = Input; outputs = Output

Anchor evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.CrossTab.CrossTab\AlteryxBasePluginsGui.CrossTab.CrossTabConfig.xml <InputConnections><Connection Name="Input"/> <OutputConnections><Connection Name="Output"/>

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'GroupFields' | element | container |  |  | list box 'group.data' | static_only |
| 'GroupFields/Field/@field' | attribute | string |  |  | group list box | static_only |
| 'HeaderField' | element | string |  | first incoming field name (Get(r,'0.name','')) | list 'new.headers' (Change Column Headers) | static_only |
| 'DataField' | element | string |  | second incoming field name ('1.name') | list 'new.values' (Values for New Columns) | static_only |
| 'Methods' | element | container |  |  | methods multi-list 'method.values' | static_only |
| 'Methods/Method/@method' | repeated_element_attr | enum | string/binary data: Concat \| First \| Last<br>spatial data: First \| Last<br>other (numeric/date/bool): Sum \| Avg \| Count \| CountWithNulls \| CountDistinct \| CountDistinctWithNulls \| XRow \| XCol \| TotCol \| TotRow \| First \| Last | [] | methods multi-list (selected methods) | static_only |
| 'Methods/Separator' | element | string |  | , | text field 'separator' | static_only |
| 'Methods/FieldSize' | element_value_attr | int |  | 2048 | NumericSpinner 'field.size' (min 1) | static_only |
| 'RetainSpecChars' | element_value_attr | bool | True \| False | False (omitted) | check box 'new.retainSpecialCharacter' | static_only |

- 'GroupFields': **Only selected fields are serialized (skipUnselected)** Evidence: D:\Alteryx\bin\HtmlPlugins\_buildDist\static\js\8.de8210dc.chunk.js types: Object(C.h)('group','GroupFields.Field'), C.j.fields({selected:{skipUnselected:!0}}); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <GroupFields><Field field="Product" />...</GroupFields>
- 'GroupFields/Field/@field': Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js 'GroupFields.Field'
- 'HeaderField': **Serialized as attribute: <HeaderField field="X"/>** Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js Object(C.a)('headerField','HeaderField.field') default Get(r,'0.name',''); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <HeaderField field="Name" />
- 'DataField': **Serialized as attribute: <DataField field="X"/>** Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js Object(C.a)('dataField','DataField.field') default Get(r,'1.name',''); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <DataField field="Value" />
- 'Methods': Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js Object(C.g)('Methods',[...]); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Methods><Method method="Sum" /></Methods>
- 'Methods/Method/@method': **Stored names differ from Summarize actions (e.g. CountWithNulls here vs CountNonNull in Summarize)** Evidence: D:\Alteryx\bin\HtmlPlugins\main.d42e84d4.chunk.js module 367: c={First,Last,Sum,Avg,Count,CountDistinct,CountWithNulls,CountDistinctWithNulls,XRow,XCol,TotCol,TotRow,Concat}; b(e): isString/isWString -> [Concat,First,Last]; isSpatial -> [First,Last]; else [Sum,Avg,Count,CountWithNulls,CountDistinct,CountDistinctWithNulls,XRow,XCol,TotCol,TotRow,First,Last]; 8.de8210dc.chunk.js Object(C.h)('methods','Method') shape Object(C.a)('method'); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Method method="Sum"/>, 'First', 'Concat'
- 'Methods/Separator': Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js Object(C.h)('separator','Separator') default ','; beforeDenormalize deletes separator/fieldSize when the data field is not string/binary; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Separator>,</Separator>
- 'Methods/FieldSize': **Serialized as <FieldSize value="2048"/>** Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js Object(C.b)('fieldSize','FieldSize') default 2048, C.j.number; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <FieldSize value="2048" />
- 'RetainSpecChars': **Only present when True** Evidence: D:\Alteryx\bin\HtmlPlugins\8.de8210dc.chunk.js Object(C.b)('retainSpecialCharacter','RetainSpecChars') default e?'True':'False'; beforeDenormalize: if 'False' delete retainSpecialCharacter

### Transpose

- Engine: 'AlteryxBasePluginsEngine.dll!AlteryxTranspose'
- GUI: HTML plugin AlteryxBasePluginsGui.Transpose.Transpose (React app: _buildDist/static/js/9.9b97cee7.chunk.js)
- Anchors: inputs = Input; outputs = Output

Anchor evidence: D:\Alteryx\bin\HtmlPlugins\AlteryxBasePluginsGui.Transpose.Transpose\AlteryxBasePluginsGui.Transpose.TransposeConfig.xml <InputConnections><Connection Name="Input"/> <OutputConnections><Connection Name="Output"/>

| XML key (relative to <Configuration>) | Kind | Type | Stored values / labels | Declared default | UI control | Confidence |
|---|---|---|---|---|---|---|
| 'ErrorWarn' | element | enum | Error: error<br>Warn: warn<br>Ignore: ignore | Warn | RadioGroup 'errorWarn' | static_only |
| 'KeyFields' | element | container |  |  | list box 'keyColumns' | static_only |
| 'KeyFields/Field/@field' | attribute | string |  |  | keyColumns list box | static_only |
| 'KeyFields/Field/@selected' | attribute | bool | True |  | legacy | static_only |
| 'DataFields' | element | container |  |  | list box 'dataColumns' | static_only |
| 'DataFields/Field/@field' | attribute | string |  |  | dataColumns list box | static_only |
| 'DataFields/Field/@selected' | attribute | bool | True \| False | True | dataColumns checkboxes | static_only |

- 'ErrorWarn': **Capitals matter: stored values are Error/Warn/Ignore** Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js v=[{name:'error',value:'Error'},{name:'warn',value:'Warn'},{name:'ignore',value:'Ignore'}]; types Object(C.h)('errorWarn','ErrorWarn') default Object(C.e)('Warn'); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <ErrorWarn>Ignore</ErrorWarn>
- 'KeyFields': Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js Object(C.h)('keyColumns','KeyFields.Field') fields({selected:{skipUnselected:!0}}); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <KeyFields><Field field="Product" />...</KeyFields>
- 'KeyFields/Field/@field': Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js
- 'KeyFields/Field/@selected': **Legacy attribute; the current GUI omits it on KeyFields** Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js beforeNormalize: KeyFields.Field '@selected' forced to 'True'
- 'DataFields': **All incoming fields are listed with @selected; '*Unknown' is added** Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js Object(C.h)('dataColumns','DataFields.Field') fields({addUnknown:!0, unknown:{selected:!0}, useSelected:!0, selected:{likeUnknown:!0, defaultValue:!0}}); D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <DataFields><Field field="January" selected="True" />...<Field field="*Unknown" selected="False" /></DataFields>
- 'DataFields/Field/@field': Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js
- 'DataFields/Field/@selected': Evidence: D:\Alteryx\bin\HtmlPlugins\9.9b97cee7.chunk.js useSelected/selected default True; D:\Alteryx\Samples\en (225 workflows; see contracts_base_work/sample_fileformats_en.json) <Field field="January" selected="True" />

## 4. Historical Python implementation findings

These findings describe the converter at the time of static extraction.

These are the places where alteryx2python currently assumes something the GUI contract does or does not guarantee:

| Item | Status | Detail |
|---|---|---|
| tools/table_files.py FILE_FORMATS maps '6','8','56'->excel, '54'->json, '59'->parquet | unproven | Only 0,1,2,14,15,19,21,25,37,64 are observed in D:\Alteryx\Samples\en (225 workflows); the name<->number table is runtime data in AyxData.dll and was not recovered statically. |
| tools/dbfileoutput.py & dbfileinput.py default delimiter '\t' for .tsv | guess (safe only when <Delimeter> is absent) | Declared CSV default delimiter is ',' (SrcDataWrap2.dll @5209124/@5212118); Designer writes Delimeter whenever the user changes it. |
| dbfileoutput.delimited_output_options treats a missing WriteBOM as False | likely wrong | SrcDataWrap2.dll declares a True GUI default at file offset 5210916. Run a Designer fixture with WriteBOM omitted to establish the engine default. |
| dbfileoutput.excel_output_mode accepts 'overwritefile','overwritesheet','createsheet','' aliases | unproven aliases | Declared OutputOption values are exactly Append, Overwrite, RemoveFile, Create (@5193286-@5193646). '' -> replace_file: the native default is Create for the xlsx block and RemoveFile for another Excel block. |
| tools/findreplace.py accepts find_mode 'FindEnd' and 'FindEntire' | non-existent values | Declared FindMode: FindAny, FindBegin, FindWhole only (FindReplace.Configure 0x06000187/0x06000188). |
| tools/filter.py only evaluates <Expression>; 'mode' is recorded but <Simple> (Operator/Operands) is not translated | gap | Current Designer writes Mode=Simple with <Simple><Operator>..</Operator><Field>..</Field><Operands>..</Operands></Simple> and deletes Expression; such files need the operator->expression mapping (operator tokens proven above; DateRange/PeriodAfter/PeriodBefore semantics need native confirmation). |
| tools/union.py reads mode/by_name_output_mode but not AutoResetMode, ByName_ErrorMode, OutputOrder, MultiMetaInfo | gap | ByName_ErrorMode (Error/Warning/Ignore) and SetOutputOrder/OutputOrder/Connection '#N' are stored controls that change engine behaviour. |
| tools/sort.py _is_ascending(order) | static_only | The current GUI declares Ascending and Descending. The token 'Asc' appears in 40 legacy sample fields and still needs engine verification. |
| tools/crosstab.py method default 'First' and legacy 'method' key | check | Stored key is Methods/Method@method (repeated); the method domain depends on the data field type (string -> Concat/First/Last; spatial -> First/Last; else 12 numeric methods incl. Avg, CountWithNulls, CountDistinct...). Separator default ',' and FieldSize default 2048 are only written for string/binary data fields. |
| tools/table_files.add_input_filename mode 'stem' | unproven | Declared File/@OutputFileName domain is '' (No), 'FileName' (File Name Only), 'Path' (Full Path) (AlteryxGuiToolkit FormatSpecificOptions::AddOutputFileNameOption 0x0600106A). |
| Formula @enabled handling | proven OK | SDK writes '@enabled':'true' only when a row is explicitly enabled under a feature flag; treating absence as enabled matches FromJson. |
| DbFileOutput Excel 'Overwrite sheet' vs 'Create new sheet' | static_only | SrcDataWrap2.dll at offsets 5193110–5193646 declares FormatSpecificOptions/OutputOption values Create, Overwrite, Append, and RemoveFile. Native verification of the defaults remains open. |

## 5. Coverage, limits and what is still unproven

**Covered (14 tools, 170 XML keys):** DbFileOutput, DbFileInput, Select, Filter, Formula, Summarize, Join, Union, Sort, AppendFields, TextInput, FindReplace, CrossTab, Transpose.

**Reachable but not documented here (evidence already extracted, same method):** the other AlteryxBasePluginsGui tools (DynamicInput/DynamicRename/DynamicSelect/DynamicReplace, JoinMultiple, Rank, MultiRowFormula, MultiFieldFormula, GenerateRows, MakeColumns, MakeGroup, the Unique/Tile/RegEx/Sample/RecordID/TextToColumns HTML plugins, Blob*, JSONParse/Build, XMLParse, FuzzyMatch, Test, Message, RunCommand, Arrange, DataCleansePro, DateTime, BasicDataProfile, PearsonCorrelation, APIOutput, Macro Input/Output, Browse) and the spatial tools (Buffer, TradeArea, ...). Their IL traces are in reports/rea_evidence/contracts_base_work/traces/.

**Not reachable from the managed assemblies / not proven in this pass:**

- Legacy FileFormat numbers beyond the sample-observed set (the AyxData.dll registry is built at runtime; FormatToLegacyInt rva 0x08c7c0 reads [entry+0x18] of a registry record, not a static table). A native probe calling SrcLib.Dll!DWC_LegacyFormatNumber(L'xlsx') (the project already calls DWC_GetNamedFormatSpecificOptions this way in parity/schema_formats.py) would close this in seconds.
- Per-format attribution of the Excel OutputOption blocks in SrcDataWrap2.dll (which variant defaults to RemoveFile) and the percentile scale of Summarize 'Percentile'.
- Engine acceptance of legacy values (order='Asc', numeric FileFormat when the toggle is on) and the semantics of options (e.g. what IgnoreQuotes=True 'Auto' does) - these need native runs (lead's run_probe.ps1) and are marked unproven pending native run.
- Filter simple-mode operators DateRange/PeriodAfter/PeriodBefore are expanded into expressions by the engine side of the GUI (callbackTestExpression); the generated expression text is not visible statically.
- RegEx/Tile/Unique HTML plugins store booleans as value-attributes (RegEx chunk 4: CaseInsensitve/CopyUnmatched/ErrorUnmatched/SplitToRows; Tile chunk 6: DontSort/NumTiles) - follows from the SDK 'value' serializer and sample files, not from a C# writer; not tabulated here.
- Union Mode and AutoResetMode mappings and the native OutputOption default for XLSM or XLSB require additional runtime evidence.

## 6. Evidence files

- reports/rea_evidence/contracts_base_work/il_<assembly>.json - per-method ldstr strings, int constants and resolved call/field targets for AlteryxBasePluginsGui, AlteryxSpatialPluginsGui, AlteryxGuiToolkit, SrcUtils_DotNet, AlteryxDocument, Base.Net, PortfolioPluginsGui, AlteryxConnectorGui, AlteryxCASSGui, CalgaryPluginsGui.
- reports/rea_evidence/contracts_base_work/traces/trace_<namespace>__<assembly>.txt - human-readable IL traces per tool namespace.
- reports/rea_evidence/contracts_base_work/resources_<assembly>.json - managed .resources dumps (proves the resources are empty).
- reports/rea_evidence/contracts_base_srctdw2_option_literals.json - all 363 <Option> / 265 <Value> schema literals embedded in SrcDataWrap2.dll with file offsets.
- reports/rea_evidence/contracts_base_work/srctdw2_region.txt - raw UTF-16 string table region of SrcDataWrap2.dll (file offsets 4.9M-5.7M).
- reports/rea_evidence/contracts_base_work/sample_fileformats_en.json - FileFormat codes vs extensions across D:/Alteryx/Samples/en.
- Scripts (all read-only against D:/Alteryx): extract_il.py, native_strings.py, dump_option_strings.py, dump_region.py, sample_shapes.py, sample_pick.py, disasm_exports.py, disasm_at.py, scan_format_inits.py, build_contracts.py, build_contracts_md.py.

## Runtime rules backed by Designer execution

- **DbFileInput `FormatSpecificOptions/Delimeter`, `proven`.** The native CSV configuration declares comma. In the AMP tests with `FileFormat=0`, omitting `Delimeter` used comma for both CSV and TSV input. A tab-separated row therefore remained in one field in the TSV case. [Native fixture provenance](../../tests/test_yxdb_amp/NOTES.md)
- **FindReplace `FindMode` and `ReplaceMode`, `proven`.** The Classic calibration executes every explicitly configured enum member declared by `FindReplace.Configure::SaveResultsToXml` at token `0x06000188`. The scope of this evidence is the tested Classic matrix. [Native truth table](../../tests/fixtures/native_contracts/findreplace_classic_2025_1.json)
