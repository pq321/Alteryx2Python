from __future__ import annotations

from typing import Any

from alteryx2python.parser.tool_parsers.common import ToolParserResult, as_list, attributes, child, text


def parse_alteryx_report_chart_config(raw_config: dict[str, Any]) -> ToolParserResult:
    general_styles = attributes(child(raw_config, "GeneralStyles"))
    series_list = child(raw_config, "SeriesList")
    count = attributes(series_list).get("numSeries")
    numbered = sorted((int(name[6:]), name) for name in series_list
                      if name.startswith("Series") and name[6:].isdigit())
    series = []
    for index, name in numbered:
        definition = child(series_list, name)
        style = child(raw_config, f"StylesSeries{index}")
        series.append({
            "index": index, "y": text(child(definition, "Y_ValueField")),
            "x": text(child(definition, "X_ValueField")),
            "label": text(child(definition, "LabelField")),
            "role": text(child(definition, "RoleField")),
            "type": text(child(definition, "ChartType")) or attributes(definition).get("ChartType", ""),
            "value_role": attributes(child(definition, "Y_ValueField")).get("yValueName", ""),
            "fields": sorted(key for key in definition if key not in {"attributes", "text"}),
            "styles": attributes(style),
            "formulas": attributes(child(style, "SeriesFormulas")).get("NumFormulas", "0"),
        })
    return ToolParserResult(
        normalized_config={
            "chart_type": text(child(raw_config, "ChartType"), ""),
            "label_field": text(child(raw_config, "LabelField"), ""),
            "chart_title": str(general_styles.get("ChartTitle", "")),
            "chart_width": str(general_styles.get("ChartSizeW", "")),
            "chart_height": str(general_styles.get("ChartSizeH", "")),
            "series_count": count,
            "series": series,
            "general_styles": general_styles,
            "chart_styles": attributes(child(raw_config, "Styles")),
            "chart_type_styles": attributes(child(raw_config, "ChartTypeStyles")),
            "title_styles": attributes(child(raw_config, "TitleStyles")),
            "x_axis": attributes(child(raw_config, "XAxis")),
            "y_axis": attributes(child(raw_config, "YAxis")),
            "watermark_styles": attributes(child(raw_config, "WatermarkStyles")),
            "allow_multiple": attributes(child(raw_config, "AllowMultiple")).get("value", ""),
            "combination_chart": attributes(child(raw_config, "CombinationChart")).get("value", ""),
            "grouping_fields": [attributes(field).get("name", "") for field in
                                as_list(child(child(raw_config, "GroupingFields"), "Field") or None)],
        }
    )


def parse_visual_layout_config(raw_config: dict[str, Any]) -> ToolParserResult:
    layout_fields = child(raw_config, "LayoutFields")
    document = child(layout_fields, "Document")
    return ToolParserResult(
        normalized_config={
            "temp_file_type": text(child(document, "TempFileType"), ""),
            "render_type": text(child(document, "RenderType"), ""),
            "num_incoming_connections": text(child(layout_fields, "NumIncomingConnections"), ""),
            "allow_resizing": text(child(layout_fields, "AllowResizing"), ""),
            "can_join": text(child(layout_fields, "CanJoin"), ""),
        }
    )


def parse_overlay_config(raw_config: dict[str, Any]) -> ToolParserResult:
    return ToolParserResult(
        normalized_config={
            "field_base": text(child(raw_config, "Field_Base"), ""),
            "field_tl": text(child(raw_config, "Field_TL"), ""),
            "field_tc": text(child(raw_config, "Field_TC"), ""),
            "field_tr": text(child(raw_config, "Field_TR"), ""),
            "field_ml": text(child(raw_config, "Field_ML"), ""),
            "field_mc": text(child(raw_config, "Field_MC"), ""),
            "field_mr": text(child(raw_config, "Field_MR"), ""),
            "field_ll": text(child(raw_config, "Field_LL"), ""),
            "field_lc": text(child(raw_config, "Field_LC"), ""),
            "field_lr": text(child(raw_config, "Field_LR"), ""),
            "padding": attributes(child(raw_config, "Padding")),
            "preserve_source_fields": str(
                attributes(child(raw_config, "PreserveSourceFields")).get("value", "False")
            ).lower()
            == "true",
        }
    )
