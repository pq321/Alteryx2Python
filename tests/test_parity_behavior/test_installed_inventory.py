from pathlib import Path
from subprocess import CompletedProcess

from alteryx2python.parity import installed_inventory as inventory


def test_inventory_reports_registration_and_palette_evidence(tmp_path, monkeypatch):
    def write(relative, content):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    write("Settings/InstallInfo.ini", "[Settings]\nInstallerName=Designer_2025\nPatchVersion=25.1_3\n")
    write("bin/RuntimeData/DefaultSettings.xml", """
        <AlteryxSettings>
          <ToolBox>
            <NodesV5>
              <Node MergeId="Acme.Plugin" Description="Acme"><Group>Transform</Group></Node>
              <Node MergeId="OnlyInPalette" Description="Declared"><Group>Join</Group></Node>
            </NodesV5>
            <DeprecatedNodes>
              <Node MergeId="Acme.Plugin" IsDeprecated="True" IsSuppressed="False" />
            </DeprecatedNodes>
          </ToolBox>
        </AlteryxSettings>
    """)
    write("bin/HtmlPlugins/WebTool/WebTool.xml", """
        <AlteryxJavaScriptPlugin Feature="Flag">
          <Properties><MetaInfo><Name>Web</Name><CategoryName>Parse</CategoryName></MetaInfo></Properties>
          <!-- <EngineSettings EngineDll="Wrong" EngineDllEntryPoint="Wrong" /> -->
          <EngineSettings EngineDll="Web.dll" EngineDllEntryPoint="Entry" />
        </AlteryxJavaScriptPlugin>
    """)
    write("bin/HtmlPlugins/NotATool/meta.xml", "<OtherRoot />")
    macro = """
        <AlteryxDocument>
          <Properties><MetaInfo><Name>Local</Name><CategoryName>Join</CategoryName></MetaInfo></Properties>
        </AlteryxDocument>
    """
    write("bin/RuntimeData/Macros/Custom/Local.yxmc", macro)
    write("bin/RuntimeData/Macros/Supporting_Macros/Dependency.yxmc", macro)
    assembly = write("bin/Plugins/Acme.dll", "assembly")
    monkeypatch.setattr(inventory, "_managed_registrations", lambda *_: [
        ("Acme.Plugin", assembly, "managed", [("Acme.dll", "Entry")]),
    ])

    report = inventory.installed_inventory(tmp_path / "bin")
    rows = {row["plugin_id"]: row for row in report["tools"]}
    assert set(rows) == {"Acme.Plugin", "OnlyInPalette", "WebTool", r"Custom\Local.yxmc"}
    assert report["installed_plugin_ids"] == report["installed_tool_types"] == 3
    assert report["patch_version"] == "25.1_3"
    assert rows["OnlyInPalette"]["registration"] == "unconfirmed"
    assert rows[r"Custom\Local.yxmc"]["tool_type"] == "Macro_Local"
    assert rows["WebTool"]["feature"] == "Flag"
    assert rows["WebTool"]["engine_bindings"] == [{"engine_dll": "Web.dll", "entry_point": "Entry"}]
    assert rows["Acme.Plugin"]["name"] == "Acme"
    assert rows["Acme.Plugin"]["category"] == "Transform"
    assert rows["Acme.Plugin"]["deprecated"] is True
    assert rows["Acme.Plugin"]["suppressed"] is False
    assert {source["path"] for source in rows["Acme.Plugin"]["sources"]} == {
        "bin/Plugins/Acme.dll", "bin/RuntimeData/DefaultSettings.xml",
    }
    assert all(len(source["sha256"]) == 64 for source in rows["Acme.Plugin"]["sources"])


def test_managed_inventory_follows_inheritance_without_registering_configuration_classes(
    tmp_path, monkeypatch,
):
    bin_dir = tmp_path / "bin"
    plugins = bin_dir / "Plugins"
    plugins.mkdir(parents=True)
    assembly = plugins / "Acme.dll"
    assembly.touch()
    toolkit = bin_dir / "AlteryxGuiToolkit.dll"
    toolkit.touch()
    sources = {
        assembly: """namespace Acme
{
\tpublic abstract class BaseTool : IPlugin
\t{
\t\tpublic EntryPoint GetEngineEntryPoint()
\t\t{
\t\t\treturn new EntryPoint("Engine.dll", "RealTool");
\t\t}
\t}
\tinternal class RealTool : BaseTool
\t{
\t}
\tpublic class Configure : IPluginConfiguration
\t{
\t}
}
""",
        toolkit: """namespace AlteryxGuiToolkit.CheckBox;
public class CheckBox : IPlugin, IPlugin_AnalyticApp
{
}
internal class GenericTool : IPlugin
{
}
""",
    }
    monkeypatch.setattr(inventory, "_is_managed_dll", lambda _: True)
    monkeypatch.setattr(inventory.shutil, "which", lambda _: "ilspycmd")
    monkeypatch.setattr(inventory.subprocess, "run", lambda args, **_: CompletedProcess(
        args, 0, sources[Path(args[-1])], "",
    ))

    issues = []
    rows = {
        plugin_id: (kind, bindings)
        for plugin_id, _, kind, bindings in inventory._managed_registrations(bin_dir, issues)
    }
    assert not issues
    assert rows == {
        "Acme.RealTool": ("managed", [("Engine.dll", "RealTool")]),
        "AlteryxGuiToolkit.CheckBox.CheckBox": ("builtin", []),
    }
