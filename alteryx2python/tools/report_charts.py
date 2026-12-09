"""Bounded legacy Designer chart rendering as portable PNG report fragments."""
from __future__ import annotations

import base64
import io
import json
import math
import re

import pandas as pd


def _chart_flag(value):
    flag = str(value or "").casefold()
    if flag not in {"", "true", "false", "1", "0"}:
        raise ValueError(f"Invalid Legacy Chart Boolean: {value!r}")
    return flag in {"true", "1"}


def _chart_color(value):
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise ValueError(f"Invalid Legacy Chart color: {value!r}")
    return value


def chart_options(config):
    kind = str(config.get("chart_type", "")).casefold().replace(" ", "")
    kind = {"stackedcolumn": "stacked", "stackedbar": "stackedbar"}.get(kind, kind)
    if kind not in {"pie", "column", "bar", "line", "stacked", "stackedbar", "area"}:
        raise NotImplementedError(f"Unsupported Legacy Chart type: {config.get('chart_type')!r}")
    raw = config.get("series") or []
    if (str(config.get("series_count")) != str(len(raw)) or any(not item["y"] for item in raw)
            or [item["index"] for item in raw] != list(range(1, len(raw) + 1))):
        raise ValueError("Legacy Chart requires a consistent numbered SeriesList with Y field selections")
    active = [item for item in raw if item["y"] and item["y"] != "[None]"]
    if not active or len(active) > 12 or kind == "pie" and len(active) != 1:
        raise NotImplementedError("Legacy Chart requires one to twelve supported series (one for Pie)")
    if config.get("allow_multiple") and len(active) > 1 and not _chart_flag(config["allow_multiple"]):
        raise NotImplementedError("Legacy Chart has multiple active series with AllowMultiple disabled")
    general = config.get("general_styles") or {}
    style = config.get("chart_type_styles") or {}
    plot = config.get("chart_styles") or {}
    y_axis = config.get("y_axis") or {}
    x_axis = config.get("x_axis") or {}
    if (_chart_flag(config.get("combination_chart")) or _chart_flag(general.get("ThreeDInterior"))
            or _chart_flag(style.get("ShowDataPointText"))
            or any(_chart_flag(plot.get(key)) for key in ("UseChartBorder", "UseAreaBorder"))
            or any(_chart_flag(y_axis.get(key)) for key in
                   ("YAxisOverrideIncrement", "YAxisOverrideBaseline", "YAxisOverrideTopline", "UseYAxisHiliteline"))
            or y_axis.get("YPrefix") or y_axis.get("YPostfix")):
        raise NotImplementedError("Unsupported Legacy Chart combination, custom axis, or special styling")
    transpose = style.get("TransposeData", "Record")
    if transpose not in {"Record", "Field"} or transpose == "Field" and kind == "pie":
        raise NotImplementedError(f"Unsupported Legacy Chart transpose mode: {transpose!r}")
    palette = [_chart_color(color.strip()) for color in (style.get("SeriesPalette") or
               "#00488c,#b30023,#1e6c0b,#d84000,#7e4dc0,#656565").split(",")]
    series = []
    labels = set()
    if label := config.get("label_field"):
        if label != "[None]":
            labels.add(label)
    role_names = {"pie": {"pievalue", "pieslicevalue"}, "column": {"columnvalue"}, "bar": {"barvalue"},
                  "stacked": {"columnvalue", "stackedvalue", "stackedcolumnvalue"},
                  "stackedbar": {"barvalue", "stackedbarvalue"},
                  "line": {"linevalue"}, "area": {"areavalue"}}
    for index, item in enumerate(active):
        styles = item["styles"]
        if (item["role"] not in {"", "[None]"}
                or item["value_role"] and item["value_role"].casefold() not in role_names[kind]
                or item["type"] and item["type"].casefold().replace(" ", "") != kind
                or (set(item["fields"]) - {"X_ValueField", "Y_ValueField", "LabelField", "RoleField", "ChartType"})
                or str(item["formulas"]) != "0" or styles.get("SeriesStyleMode", "Standard") != "Standard"
                or _chart_flag(styles.get("ShowDataPointText")) or _chart_flag(styles.get("PlotOnOpposedAxis"))):
            raise NotImplementedError("Unsupported Legacy Chart series roles, formulas, or style")
        labels.update(item[key] for key in ("x", "label") if item[key] and item[key] != "[None]")
        series.append((item["y"], _chart_color(styles.get("SeriesColor") or palette[index % len(palette)])))
    if len(labels) > 1:
        raise NotImplementedError("Legacy Chart requires a shared category field")
    groups = config.get("grouping_fields") or []
    if any(not name or name in {"Chart", "Legend"} for name in groups) or len(set(groups)) != len(groups):
        raise ValueError("Invalid Legacy Chart grouping fields")
    watermark = config.get("watermark_styles") or {}
    mode = watermark.get("UseWatermark", "None")
    if mode not in {"None", "Text"}:
        raise NotImplementedError(f"Unsupported Legacy Chart watermark mode: {mode!r}")
    try:
        width = float(config.get("chart_width") or 540)
        height = float(config.get("chart_height") or 360)
        opacity = int(watermark.get("WatermarkOpacity", 60)) if mode == "Text" else 0
        watermark_size = int(watermark.get("WatermarkTextSize", 14)) if mode == "Text" else 14
    except (TypeError, ValueError):
        raise ValueError("Invalid Legacy Chart size or watermark opacity") from None
    if not (120 <= width <= 1600 and 120 <= height <= 1200 and 0 <= opacity <= 100 and 6 <= watermark_size <= 64):
        raise ValueError("Legacy Chart dimensions or watermark settings are out of bounds")
    separate = _chart_flag(style.get("LegendSeparateImage"))
    show_legend = _chart_flag(style.get("ShowChartLegend")) or separate
    position = style.get("LegendPosition", "Top")
    if show_legend and (position not in {"Top", "Bottom", "Left", "Right"}
                        or _chart_flag(style.get("UseLegendBorder"))
                        or style.get("LegendAlignment", "Center") not in {"Left", "Center", "Right"}):
        raise NotImplementedError("Unsupported Legacy Chart legend style")
    watermark_color = _chart_color(watermark.get("WatermarkTextColor") or "#000000") if mode == "Text" else "#000000"
    return dict(kind=kind, series=series, label=next(iter(labels), None), groups=groups, transpose=transpose,
                width=width, height=height, palette=palette, separate=separate, legend=show_legend,
                legend_position=position, legend_alignment=style.get("LegendAlignment", "Center"),
                title=config.get("chart_title", ""), subtitle=general.get("ChartSubTitle", ""),
                x_title=x_axis.get("XAxisTitle", ""), y_title=y_axis.get("YAxisTitle", ""),
                background=_chart_color(plot.get("ChartBGColor") or "#ffffff"),
                area=_chart_color(plot.get("ChartInteriorBGColor") or "#ffffff"),
                grid=_chart_flag(y_axis.get("YAxisShowGrid", "true")),
                watermark=watermark.get("WatermarkText", "") if mode == "Text" else "",
                watermark_color=watermark_color, opacity=opacity, watermark_size=watermark_size)


def _chart_png(image, width, height, alt):
    data = io.BytesIO()
    image.save(data, format="PNG")
    block = {"kind": "image", "mime": "image/png", "data_b64": base64.b64encode(data.getvalue()).decode("ascii"),
             "width_pt": width, "height_pt": height, "alt": alt}
    return json.dumps({"report_blocks": [block]})


def _draw_chart(frame, options):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as error:
        raise ImportError("Legacy Chart requires Pillow (install Pillow or the local extra)") from error
    kind = options["kind"]
    names, colors = map(list, zip(*options["series"]))
    if len(frame) > 200:
        raise ValueError("Legacy Chart supports at most 200 records per chart")
    labels = ([str(value) if not pd.isna(value) else "" for value in frame[options["label"]]]
              if options["label"] else [str(index + 1) for index in range(len(frame))])
    series = []
    for name in names:
        numeric = pd.to_numeric(frame[name], errors="raise")
        values = [0.0 if pd.isna(value) else float(value) for value in numeric]
        if any(not math.isfinite(value) or abs(value) > 1e100 for value in values):
            raise ValueError("Legacy Chart requires finite numeric values")
        series.append(values)
    if options["transpose"] == "Field" and labels:
        labels, names, series = names, labels, list(map(list, zip(*series)))
        if len(series) > 12:
            raise ValueError("Transposed Legacy Chart supports at most 12 series")
        colors = [options["palette"][i % len(options["palette"])] for i in range(len(series))]
    if kind == "pie" and (len(labels) > 24 or any(value < 0 for value in series[0])):
        raise ValueError("Legacy Pie requires up to 24 nonnegative slices")

    width, height = int(options["width"]), int(options["height"])
    image = Image.new("RGB", (width, height), options["background"])
    draw = ImageDraw.Draw(image, "RGBA")
    font = ImageFont.load_default(size=11)

    def text(canvas, position, value, *, size=11, anchor=None, color="#252525"):
        canvas.text(position, str(value)[:80], font=font if size == 11 else ImageFont.load_default(size=size),
                    anchor=anchor, fill=color)

    title = options["title"] or kind.capitalize()
    if options["title"]:
        text(draw, (width / 2, 12), options["title"], size=16, anchor="mt")
    if options["subtitle"]:
        text(draw, (width / 2, 33 if options["title"] else 12), options["subtitle"], anchor="mt")
    left, top, right, bottom = 55, 18 + 24 * bool(options["title"]) + 16 * bool(options["subtitle"]), width - 18, height - 48
    plot_labels = labels if kind == "pie" else names
    plot_colors = ([options["palette"][i % len(options["palette"])] for i in range(len(labels))]
                   if kind == "pie" else colors)

    def draw_legend(canvas, x, y, available, columns):
        stride = available / columns
        for index, (label, color) in enumerate(zip(plot_labels, plot_colors)):
            a, b = x + (index % columns) * stride, y + (index // columns) * 16
            canvas.rectangle((a, b, a + 10, b + 10), fill=color)
            text(canvas, (a + 14, b), label[:max(1, int((stride - 17) / 7))], anchor="lt")

    legend = None
    if options["legend"] and plot_labels:
        position = options["legend_position"]
        vertical = position in {"Left", "Right"} and not options["separate"]
        columns = 1 if vertical else max(1, width // 135)
        legend_height = 16 * math.ceil(len(plot_labels) / columns) + 4
        if options["separate"]:
            legend = Image.new("RGB", (width, legend_height + 12), options["background"])
            draw_legend(ImageDraw.Draw(legend), 8, 8, width - 16, columns)
        elif vertical:
            reserve = min(132, width // 3)
            draw_legend(draw, 4 if position == "Left" else width - reserve, top, reserve - 4, columns)
            if position == "Left":
                left += reserve
            else:
                right -= reserve
        else:
            used_width = min(width - 16, max(1, min(columns, len(plot_labels))) * 135)
            align = options["legend_alignment"]
            x = 8 if align == "Left" else width - used_width - 8 if align == "Right" else (width - used_width) / 2
            draw_legend(draw, x, top if position == "Top" else height - legend_height, used_width,
                        min(columns, len(plot_labels)))
            if position == "Top":
                top += legend_height
            else:
                bottom -= legend_height
    if right - left < 24 or bottom - top < 24:
        raise ValueError("Legacy Chart is too small for its axes and legend")
    if not labels:
        text(draw, (width / 2, height / 2), "No records", anchor="mm")
    elif kind == "pie":
        total = sum(series[0])
        diameter = min(right - left, bottom - top)
        x, y = (left + right - diameter) / 2, (top + bottom - diameter) / 2
        angle = -90.0
        for value, color in zip(series[0], plot_colors):
            if value:
                end = angle + 360 * value / total
                draw.pieslice((x, y, x + diameter, y + diameter), angle, end, fill=color)
                angle = end
        if not total:
            text(draw, (width / 2, height / 2), "No positive values", anchor="mm")
    else:
        _draw_chart_axes(draw, text, (left, top, right, bottom), labels, series, colors, options)
    if options["watermark"]:
        overlay = Image.new("RGBA", image.size)
        opacity = round(255 * options["opacity"] / 100)
        color = options["watermark_color"]
        rgba = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5)) + (opacity,)
        text(ImageDraw.Draw(overlay), (width / 2, height / 2), options["watermark"],
             size=options["watermark_size"], anchor="mm", color=rgba)
        image.paste(overlay, mask=overlay.getchannel("A"))
    return (_chart_png(image, options["width"], options["height"], title),
            _chart_png(legend, legend.width, legend.height, f"Legend for {title}") if legend else None)


def _draw_chart_axes(draw, text, bounds, labels, series, colors, options):
    left, top, right, bottom = bounds
    kind = options["kind"]
    horizontal = kind in {"bar", "stackedbar"}
    stacked = kind in {"stacked", "stackedbar"}
    stacks = list(zip(*series))
    if stacked:
        minimum = min(sum(min(0, value) for value in stack) for stack in stacks)
        maximum = max(sum(max(0, value) for value in stack) for stack in stacks)
    else:
        minimum = min(0, min(map(min, series)))
        maximum = max(0, max(map(max, series)))
    span = maximum - minimum or 1
    step = ((bottom - top) if horizontal else (right - left)) / len(labels)

    def point(index, value):
        ratio = (value - minimum) / span
        return (left + ratio * (right - left), top + (index + .5) * step) if horizontal else (
            left + (index + .5) * step, bottom - ratio * (bottom - top))

    draw.rectangle(bounds, fill=options["area"])
    for tick in range(5):
        value = minimum + span * tick / 4
        x, y = point(0, value)
        if horizontal:
            if options["grid"]:
                draw.line((x, top, x, bottom), fill="#dddddd")
            text(draw, (x, bottom + 3), f"{value:.3g}", anchor="mt")
        else:
            if options["grid"]:
                draw.line((left, y, right, y), fill="#dddddd")
            text(draw, (left - 4, y), f"{value:.3g}", anchor="rm")
    axis_length = bottom - top if horizontal else right - left
    stride = max(1, math.ceil(len(labels) / max(1, int(axis_length / 48))))
    for index in range(0, len(labels), stride):
        x, y = point(index, 0)
        if horizontal:
            text(draw, (left - 4, y), labels[index][:7], anchor="rm")
        else:
            text(draw, (x, bottom + 5), labels[index][:10], anchor="mt")
    if options["x_title"]:
        text(draw, ((left + right) / 2, bottom + 22), options["x_title"], anchor="mt")
    if options["y_title"]:
        text(draw, (left, max(2, top - 14)), options["y_title"], anchor="lt")
    positive, negative = [0] * len(labels), [0] * len(labels)
    band = step * .76 / (1 if stacked else len(series))
    lines = []
    for j, (values, color) in enumerate(zip(series, colors)):
        points = [point(i, value) for i, value in enumerate(values)]
        if kind in {"line", "area"}:
            if kind == "area" and len(points) > 1:
                baseline = point(0, 0)[1]
                fill = tuple(int(color[offset:offset + 2], 16) for offset in (1, 3, 5)) + (110,)
                draw.polygon([(points[0][0], baseline), *points, (points[-1][0], baseline)], fill=fill)
            lines.append((points, color))
            continue
        for i, value in enumerate(values):
            if not value:
                continue
            track = positive if value >= 0 else negative
            start = track[i] if stacked else 0
            a, b = point(i, start)
            c, d = point(i, start + value)
            offset = -step * .38 + (0 if stacked else j * band)
            rect = (min(a, c), b + offset, max(a, c), b + offset + band) if horizontal else (
                a + offset, min(b, d), a + offset + band, max(b, d))
            draw.rectangle(rect, fill=color)
            track[i] += value
    for points, color in lines:
        draw.line(points, fill=color, width=2)
        for x, y in points:
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=color)
    draw.rectangle(bounds, outline="#333333")


def report_chart(frame, options):
    groups = options["groups"]
    required = set(groups) | {field for field, _ in options["series"]}
    if options["label"]:
        required.add(options["label"])
    if missing := required.difference(frame.columns):
        raise ValueError(f"Legacy Chart fields are missing: {sorted(missing)!r}")
    partitions = frame.groupby(groups, sort=True, dropna=False, observed=True) if groups else [((), frame)]
    columns = [*groups, "Chart", *(["Legend"] if options["separate"] else [])]
    rows = []
    for keys, partition in partitions:
        keys = keys if isinstance(keys, tuple) else (keys,)
        chart, legend = _draw_chart(partition, options)
        row = {**dict(zip(groups, keys)), "Chart": chart}
        if options["separate"]:
            row["Legend"] = legend or '{"report_blocks":[]}'
        rows.append(row)
    return pd.DataFrame(rows, columns=columns)
