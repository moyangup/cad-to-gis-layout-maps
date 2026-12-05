import heapq
import json
import math
import re
from collections import defaultdict
from datetime import datetime
from itertools import chain, combinations
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from osgeo import gdal, ogr
from qgis.core import (
    QgsProject,
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsFieldConstraints,
    QgsGeometry,
    QgsPointXY,
    QgsProperty,
    QgsRectangle,
    QgsSpatialIndex,
    QgsSingleSymbolRenderer,
    QgsMarkerSymbol,
    QgsLineSymbol,
    QgsFillSymbol,
    QgsSymbolLayer,
    QgsWkbTypes,
    QgsJsonExporter,
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingOutputFolder,
    QgsProcessingOutputMultipleLayers,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterCrs,
    QgsProcessingParameterFile,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterString,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterNumber,
    QgsProcessingUtils,
    QgsVariantUtils,
    QgsVectorLayer,
)


if Qgis.QGIS_VERSION_INT >= 40400:
    from qgis.gui import QgsProcessingParametersWidget as ParametersPanel
else:
    from processing.gui.ParametersPanel import ParametersPanel

from qgis.utils import iface
from processing.gui.algorithm_widget import AlgorithmWidget
from qgis.PyQt.QtCore import QTimer, Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout, QScrollArea, QWidget


class SplitPlotDxf(QgsProcessingAlgorithm):
    """Split CAD work layers and prepare the platform's business fields."""

    LAYER_FIELDS = {
        "RingNumber": ("环号点", "Point", ("RingNumber", "Location")),
        "Annotation": ("标注点", "Point", ("Remark",)),
        "Pit": ("基坑面", "Polygon", ("Remark", "Color")),
        "Buildings": ("建筑面", "Polygon", ("Color", "Remark")),
        "Roads": ("道路线", "LineString", ("Color",)),
        "Station": ("车站面", "Polygon", ("Color", "Remark")),
        "Rails": ("轨道线", "LineString", ("Color",)),
        "River": ("水域面", "Polygon", ("Color", "Remark")),
        "Guide": ("引导线", "LineString", ("Color",)),
        "BuildingOutline": ("建筑轮廓线", "LineString", ("Color",)),
        "StationOutline": ("车站轮廓线", "LineString", ("Color",)),
    }

    DISPLAY_COLORS = {
        "RingNumber": "#B44935", "Annotation": "#674C7A",
        "Rails": "#254E76", "Roads": "#83909A", "Guide": "#488477",
        "BuildingOutline": "#717A83", "StationOutline": "#557868",
        "Pit": "#F6C693", "Station": "#BDDBCA", "Buildings": "#D6D9DB", "River": "#B9DDEB",
    }
    COMMON_FIELDS = ("Color", "Remark")
    PIT_COLORS = (
        "#F6C693", "#80B5D5", "#BAA0CB", "#90BD9A", "#E59791",
        "#85C8C0", "#D9B668", "#97A3C6", "#C6CA87", "#D4A1BA",
        "#A0CFE5", "#B29B86",
    )
    ID_FIELD = "FID"
    CAD_KEYS = ("EntityHandle", "EntityHand", "CADHandle", "FeatureKey", "PointID", "点位编号", "PointCode")

    def name(self):
        return "plot_geojson_layers"

    def displayName(self):
        return "01 布点图：DXF 拆分与字段重组"

    def group(self):
        return "布点图制作"

    def groupId(self):
        return "budiantu"

    @classmethod
    def business_fields(cls, layer_type):
        return tuple(dict.fromkeys((*cls.LAYER_FIELDS[layer_type][2], *cls.COMMON_FIELDS)))

    def shortHelpString(self):
        return (
            "选择 DXF 或 GeoJSON 文件，也可使用已加载的点、线、面图层。"
            "按 CAD 图层名生成独立 GeoJSON。新点默认按区段从一端到另一端编号，可用参考线指定方向。"
            "输入坐标应已采用项目确认的上海城市坐标系。"
        )

    def createInstance(self):
        return SplitPlotDxf()

    def createCustomParametersWidget(self, parent=None):
        dialog = SplitDialog(self, parent=parent)
        dialog.hideShortHelp()
        dialog.fit_window()
        return dialog

    def flags(self):
        return super().flags() | Qgis.ProcessingAlgorithmFlag.NoThreading

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterMultipleLayers(
            "LAYERS", "已加载图层（可多选）", optional=True
        ))
        source = QgsProcessingParameterFile(
            "SOURCE",
            "源文件（DXF 或 GeoJSON）",
            fileFilter="CAD DXF 或 GeoJSON (*.dxf *.geojson)",
            optional=True,
        )
        self.addParameter(source)
        ordering = QgsProcessingParameterBoolean(
            "ORDER_POINTS", "用参考线指定编号方向", defaultValue=False,
        )
        ordering.setFlags(ordering.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(ordering)
        legacy = QgsProcessingParameterBoolean("KEY_ONLY", "跳过沿线排序", defaultValue=False)
        legacy.setFlags(legacy.flags() | Qgis.ProcessingParameterFlag.Hidden)
        self.addParameter(legacy)
        crs = QgsProcessingParameterCrs("CRS", "源坐标系（上海城市坐标系）", optional=True)
        crs.setFlags(crs.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(crs)
        route = QgsProcessingParameterFeatureSource(
            "ROUTE", "参考线（环号点：起点 → 终点）", [Qgis.ProcessingSourceType.VectorLine], optional=True
        )
        route.setFlags(route.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(route)
        self.addParameter(QgsProcessingParameterFile(
            "DIRECTORY", "输出文件夹", Qgis.ProcessingFileParameterBehavior.Folder
        ))
        offset = QgsProcessingParameterNumber(
            "MAX_OFFSET", "最大点线距离（米）", Qgis.ProcessingNumberParameterType.Double,
            defaultValue=1.0, minValue=0,
        )
        offset.setFlags(offset.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(offset)
        point_name = QgsProcessingParameterString(
            "ORDER_LAYER", "需沿线排列的 CAD 点层名", defaultValue="RingNumber",
        )
        point_name.setFlags(point_name.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(point_name)
        route_order = QgsProcessingParameterField(
            "ROUTE_ORDER", "区段顺序字段", parentLayerParameterName="ROUTE", optional=True,
        )
        route_order.setFlags(route_order.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(route_order)
        width = QgsProcessingParameterBoolean("LINE_WIDTH", "创建线宽字段（LineWidth）", defaultValue=False)
        width.setFlags(width.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(width)
        style = QgsProcessingParameterBoolean("STYLE_FIELDS", "创建面不透明度字段（Opacity）", defaultValue=False)
        style.setFlags(style.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(style)
        cad_key = QgsProcessingParameterBoolean(
            "KEEP_CAD_KEY", "保留旧清单匹配编号（如 EntityHandle）", defaultValue=False
        )
        cad_key.setFlags(cad_key.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(cad_key)
        keep_key = QgsProcessingParameterBoolean(
            "KEEP_POINT_KEY", "保留匹配编号 FID（提交平台前可取消）", defaultValue=True
        )
        keep_key.setFlags(keep_key.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(keep_key)
        start_fid = QgsProcessingParameterNumber(
            "START_FID", "起始 FID", Qgis.ProcessingNumberParameterType.Integer,
            defaultValue=1, minValue=1, maxValue=2_147_483_647,
        )
        start_fid.setFlags(start_fid.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(start_fid)
        self.addOutput(QgsProcessingOutputFolder("RESULT", "本次拆层结果"))
        self.addOutput(QgsProcessingOutputMultipleLayers("GEOJSONS", "拆出的 GeoJSON 图层"))

    def processAlgorithm(self, parameters, context, feedback):
        try:
            if parameters.get("PASTE") or parameters.get("INPUT") or parameters.get("MODE") in (1, "1"):
                raise QgsProcessingException("填写属性请运行“02 布点图：图层字段内容填充”。")
            return self.split_layers(parameters, context, feedback)
        except InterruptedError:
            return {}
        except ValueError as error:
            raise QgsProcessingException(str(error)) from error

    def split_layers(self, parameters, context, feedback):
        selected = self.parameterAsLayerList(parameters, "LAYERS", context)
        filename = self.parameterAsFile(parameters, "SOURCE", context)
        if bool(selected) == bool(filename):
            raise QgsProcessingException("请选择一组 DXF 子图层或一个源文件。")
        source = Path(filename) if filename else None
        directory = self.parameterAsFile(parameters, "DIRECTORY", context)
        destination = Path(directory)
        if source and (not source.is_file() or source.suffix.lower() not in {".dxf", ".geojson"}):
            raise QgsProcessingException("请选择已有的 DXF 或 GeoJSON 文件。")
        if not directory or not destination.is_dir():
            raise QgsProcessingException("请选择已有的拆层结果文件夹。")
        crs = self.input_crs(parameters, selected, context, feedback)
        keep_point_key = self.parameterAsBool(parameters, "KEEP_POINT_KEY", context)
        start_fid = self.parameterAsInt(parameters, "START_FID", context)
        add_style = self.parameterAsBool(parameters, "STYLE_FIELDS", context)
        add_width = self.parameterAsBool(parameters, "LINE_WIDTH", context)
        order_points = (
            self.parameterAsBool(parameters, "ORDER_POINTS", context)
            if "ORDER_POINTS" in parameters else bool(parameters.get("ROUTE"))
        )
        order_layer = self.parameterAsString(parameters, "ORDER_LAYER", context).strip()
        keep_cad_key = self.parameterAsBool(parameters, "KEEP_CAD_KEY", context)

        try:
            route_source = None
            if order_points:
                if self.parameterAsBool(parameters, "KEY_ONLY", context):
                    raise ValueError("请取消跳过沿线排序后再启用沿线编号。")
                route_source = self.parameterAsSource(parameters, "ROUTE", context)
                if route_source is None:
                    raise ValueError("已开启沿线编号，请选起点到终点的参考线。")
                if not keep_point_key:
                    raise ValueError("沿线编号需要保留 FID，以便后续按顺序粘贴。")
            with TemporaryDirectory(prefix=".布点图-", dir=destination) as staging:
                stage = Path(staging)
                result = stage / "结果"
                result.mkdir()
                total_path = result / "总图.geojson"
                if selected:
                    data = {"type": "FeatureCollection", "name": "总图",
                            "features": self.read_selected(selected, feedback)}
                else:
                    if source.suffix.lower() == ".dxf":
                        self.convert_dxf(source, total_path, feedback)
                    else:
                        total_path.write_bytes(source.read_bytes())
                    data = json.loads(total_path.read_text(encoding="utf-8-sig"))

                layers = self.group_features(data, feedback)
                ranges_by_layer = {}
                auto_number = keep_point_key and not self.parameterAsBool(parameters, "KEY_ONLY", context)
                if order_points:
                    if order_layer not in layers:
                        raise ValueError(f"找不到要排序的 CAD 点层 {order_layer}，请核对高级参数中的层名。")
                    order_field = self.parameterAsString(parameters, "ROUTE_ORDER", context)
                    offset = self.parameterAsDouble(parameters, "MAX_OFFSET", context)
                    layers[order_layer], ranges_by_layer[order_layer] = self.order_points(
                        layers[order_layer], route_source, order_field, offset, crs, start_fid, feedback
                    )
                if crs.isValid():
                    authority = crs.authid()
                    crs_name = authority if authority and not authority.startswith("USER:") else crs.toWkt()
                    data["crs"] = {"type": "name", "properties": {"name": crs_name}}
                output = result / "按图层拆分"
                output.mkdir()
                metadata = {
                    key: data[key]
                    for key in ("crs", "xy_coordinate_resolution", "z_coordinate_resolution")
                    if key in data
                }
                for layer, features in sorted(layers.items()):
                    if feedback.isCanceled():
                        return {}
                    if (auto_number and layer not in ranges_by_layer
                            and all(f["geometry"]["type"] == "Point" for f in features)
                            and all(f["properties"].get(self.ID_FIELD) in (None, "") for f in features)):
                        routes = self.cad_rail_routes(layers.get("Rails", [])) if layer == "RingNumber" else []
                        features, ranges_by_layer[layer] = self.automatic_point_order(
                            layer, features, routes, start_fid, feedback)
                    cleaned = self.clean_fields(layer, features, keep_point_key, start_fid, add_style, feedback,
                                                add_width=add_width)
                    if layer == "Pit":
                        self.color_pit_blocks(cleaned)
                    if keep_cad_key and layer in self.LAYER_FIELDS:
                        key = self.split_key(features)
                        if key:
                            for record, original in zip(cleaned, features):
                                record["properties"][key] = original["properties"][key]
                        else:
                            feedback.pushWarning(f"{layer} 没有可用于旧清单匹配的唯一编号。")
                    content = {
                        "type": "FeatureCollection",
                        "name": layer,
                        **metadata,
                        "features": cleaned,
                    }
                    if layer in ranges_by_layer or layer == order_layer:
                        content["budiantu_fid_ranges"] = ranges_by_layer.get(layer, [])
                    with (output / f"{layer}.geojson").open("w", encoding="utf-8") as file:
                        json.dump(content, file, ensure_ascii=False, allow_nan=False)
                    feedback.pushInfo(f"{layer}.geojson：{len(features)} 个要素")
                # Retain the original total file for legacy inputs. With a
                # project CRS selection, keep coordinate metadata consistent.
                if selected or crs.isValid():
                    with total_path.open("w", encoding="utf-8") as file:
                        json.dump(data, file, ensure_ascii=False, allow_nan=False)

                date = datetime.now().strftime("%Y%m%d_%H%M%S")
                final_path = destination / f"布点图_{date}_{uuid4().hex[:8]}"
                if feedback.isCanceled():
                    return {}
                result.rename(final_path)
        except InterruptedError:
            return {}
        except (OSError, ValueError, RuntimeError) as failure:
            raise QgsProcessingException(f"拆层失败。{failure}") from failure

        files = [final_path / "按图层拆分" / f"{name}.geojson" for name in sorted(layers)]
        self.load_results(files, final_path.name, crs, "crs" in metadata, context, feedback)
        feedback.pushInfo(f"已生成总图与 {len(layers)} 个独立图层。结果目录为 {final_path}")
        return {"RESULT": str(final_path), "GEOJSONS": [str(file) for file in files]}

    @staticmethod
    def cad_rail_routes(features):
        lines = []
        for feature in features:
            shape = feature["geometry"]
            if shape["type"] not in ("LineString", "MultiLineString"):
                continue
            parts = [shape["coordinates"]] if shape["type"] == "LineString" else shape["coordinates"]
            for part in parts:
                if len(part) >= 2:
                    lines.append([QgsPointXY(p[0], p[1]) for p in part])
        if not lines:
            return []
        merged = QgsGeometry.fromMultiPolylineXY(lines).mergeLines()
        routes = merged.asGeometryCollection() if merged.isMultipart() else [merged]
        return [g for g in routes if not g.isEmpty() and not g.constGet().isClosed() and g.isSimple()]

    @staticmethod
    def paths_on_rails(points, routes, feedback):
        # Use CAD topology only when every position has one unambiguous match.
        groups = defaultdict(list)
        for i, (x, y) in enumerate(points):
            if feedback.isCanceled():
                raise InterruptedError()
            point = QgsGeometry.fromPointXY(QgsPointXY(x, y))
            matches = [j for j, route in enumerate(routes) if 0 <= route.distance(point) <= 1e-6]
            if len(matches) != 1:
                return []
            j = matches[0]
            groups[j].append((routes[j].lineLocatePoint(point), i))
        return [[i for _, i in sorted(group)] for group in groups.values()]

    @staticmethod
    def paths_from_points(points, feedback):
        """Trace smooth runs through neighboring positions before assigning any FIDs."""
        if len(points) <= 2:
            return [list(range(len(points)))]
        index = QgsSpatialIndex()
        for i, (x, y) in enumerate(points):
            index.addFeature(i, QgsRectangle(x, y, x, y))
        directions = []
        same_heading = math.cos(math.radians(10))
        max_bend = 1 - math.cos(math.radians(35))
        max_spacing_change = math.log(2.35)
        for i, (x, y) in enumerate(points):
            if feedback.isCanceled():
                raise InterruptedError()
            neighbors = index.nearestNeighbor(QgsPointXY(x, y), 24)
            steps = {}
            for j in sorted(neighbors, key=lambda j: (math.dist(points[i], points[j]), j)):
                if i == j:
                    continue
                dx, dy = points[j][0] - x, points[j][1] - y
                distance = math.hypot(dx, dy)
                dx, dy = dx / distance, dy / distance
                # The closest point in each direction prevents skipping intervening points.
                if not any(dx * ux + dy * uy > same_heading for ux, uy, _ in steps.values()):
                    steps[j] = (dx, dy, distance)
            directions.append(steps)

        # If all points lie on a family of parallel straight tracks, partition
        # them before tracing. Different longitudinal spacings then cannot cause
        # a jump between tracks. Require three supporting points on every track.
        parallel = None
        x0, y0 = points[0]
        for dx, dy, _ in directions[0].values():
            offsets = sorted(((x - x0) * dy - (y - y0) * dx, i)
                             for i, (x, y) in enumerate(points))
            rows = []
            origin = -math.inf
            for offset, i in offsets:
                if offset - origin > 1e-6:
                    if rows and len(rows[-1]) < 3:
                        break
                    rows.append([])
                    origin = offset
                rows[-1].append(i)
            else:
                if len(rows) >= 2 and len(rows[-1]) >= 3 and (parallel is None or len(rows) < len(parallel)):
                    parallel = rows
        if parallel:
            paths = []
            for row in parallel:
                row.sort()
                runs = SplitPlotDxf.paths_from_points([points[i] for i in row], feedback)
                paths.extend([[row[i] for i in run] for run in runs])
            return paths

        continuations = {}
        edges = set()
        for i, steps in enumerate(directions):
            neighbors = [j for j in steps if i in directions[j]]
            edges.update((i, j) for j in neighbors if i < j)
            candidates = []
            for left, right in combinations(neighbors, 2):
                dx, dy, length = steps[left]
                ux, uy, other_length = steps[right]
                bend = 1 + dx * ux + dy * uy
                spacing = abs(math.log(length / other_length))
                if bend < max_bend and spacing < max_spacing_change:
                    candidates.append((bend + 0.08 * spacing ** 2, left, right))
            for _, left, right in sorted(candidates):
                if (i, left) not in continuations and (i, right) not in continuations:
                    continuations[i, left] = right
                    continuations[i, right] = left

        def trace(previous, current):
            run = [current]
            while (current, previous) in continuations:
                nxt = continuations[current, previous]
                edge = tuple(sorted((current, nxt)))
                if edge not in edges:
                    break
                edges.remove(edge)
                run.append(nxt)
                previous, current = current, nxt
            return run

        queue = []

        def enqueue(run):
            if len(run) >= 2:
                if run[0] > run[-1]:
                    run = run[::-1]
                length = sum(math.dist(points[a], points[b]) for a, b in zip(run, run[1:]))
                heapq.heappush(queue, (-len(run), length, tuple(run)))

        # An isolated chain of equally spaced neighbors can also turn a sharp corner.
        shortest = [min(step[2] for step in neighbors.values()) for neighbors in directions]
        close = [[] for _ in points]
        for a, b in edges:
            if directions[a][b][2] <= 1.35 * min(shortest[a], shortest[b]):
                close[a].append(b)
                close[b].append(a)
        for tip, adjacent in enumerate(close):
            if len(adjacent) != 1:
                continue
            run = [tip, adjacent[0]]
            while len(close[run[-1]]) == 2:
                a, b = close[run[-1]]
                run.append(b if a == run[-2] else a)
            if len(close[run[-1]]) == 1 and tip < run[-1]:
                enqueue(run)

        for a, b in sorted(edges):
            if (a, b) in edges:
                edges.remove((a, b))
                run = trace(b, a)[::-1] + trace(a, b)
                if len(set(run)) == len(run):
                    enqueue(run)
        # A long continuous row takes precedence over short links between parallel rows.
        used = set()
        paths = []
        while queue:
            if feedback.isCanceled():
                raise InterruptedError()
            _, _, run = heapq.heappop(queue)
            if used.isdisjoint(run):
                paths.append(list(run))
                used.update(run)
                continue
            remainder = []
            for i in run:
                if i in used:
                    enqueue(remainder)
                    remainder = []
                else:
                    remainder.append(i)
            enqueue(remainder)

        # A shorter final interval is common at a survey endpoint.
        for i in sorted(set(range(len(points))) - used):
            matches = []
            for path in paths:
                for end, inside in ((0, 1), (-1, -2)):
                    tip, previous = path[end], path[inside]
                    if i not in directions[tip]:
                        continue
                    dx, dy, distance = directions[tip][i]
                    vx = points[tip][0] - points[previous][0]
                    vy = points[tip][1] - points[previous][1]
                    step = math.hypot(vx, vy)
                    if distance <= step and dx * vx + dy * vy > step * math.cos(math.radians(25)):
                        matches.append((path, end))
            if len(matches) == 1:
                path, end = matches[0]
                path.insert(0 if end == 0 else len(path), i)
                used.add(i)
        return paths + [[i] for i in range(len(points)) if i not in used]

    def automatic_point_order(self, name, features, routes, start, feedback):
        locations = defaultdict(lambda: defaultdict(list))
        for feature in features:
            coords = feature["geometry"]["coordinates"]
            if len(coords) < 2 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in coords[:2]):
                raise ValueError(f"{name} 存在无效点坐标，无法确定编号顺序。")
            location = self.field_value(feature["properties"], "Location", name)
            locations[str(location or "").strip()][tuple(coords[:2])].append(feature)

        ordered, ranges = [], []
        for location in sorted(locations):
            records = locations[location]
            points = sorted(records)
            paths = self.paths_on_rails(points, routes, feedback) if routes else []
            inferred = not paths
            if inferred:
                paths = self.paths_from_points(points, feedback)
            # The lower X endpoint starts each run, with Y breaking ties on vertical runs.
            paths = sorted(run if run[0] <= run[-1] else run[::-1] for run in paths)
            for run in paths:
                first = start + len(ordered)
                for i in run:
                    coincident = records[points[i]]
                    if len(coincident) > 1:
                        coincident = sorted(coincident, key=lambda f: json.dumps(f, sort_keys=True))
                    ordered.extend(coincident)
                ranges.append({"section": len(ranges) + 1, "first": first, "last": start + len(ordered) - 1,
                               "needs_review": inferred or any(len(records[points[i]]) > 1 for i in run)})
        pending = sum(r["needs_review"] for r in ranges)
        if pending:
            feedback.pushWarning(f"{name} 有 {pending} 个自动推断区段待核，顺序粘贴前请核对点序。")
        feedback.pushInfo(f"{name} 自动编号：{len(ordered)} 个点，{len(ranges)} 个区段。"
                          "请在图上核对首末点；需要指定方向或分支时，可使用参考线。")
        return ordered, ranges

    def order_points(self, features, source, order_field, offset, crs, start, feedback):
        if not crs.isValid() or crs.mapUnits() != Qgis.DistanceUnit.Meters or crs != source.sourceCrs():
            raise ValueError("点层与参考线须使用同一项目确认的米制上海城市坐标系。")
        lines = list(source.getFeatures())
        if not lines:
            raise ValueError("参考线图层为空。")
        if len(lines) > 1 and not order_field:
            raise ValueError("有多条参考线，请在高级参数中指定区段顺序字段，或仅选择其中一条参考线。")
        routes = {}
        for line in lines:
            order = 1
            if order_field:
                val = str(line[order_field]).strip()
                if not re.fullmatch(r"[1-9][0-9]*", val):
                    raise ValueError("参考线区段顺序须为不重复的正整数。")
                order = int(val)
            route = line.geometry()
            if route.isMultipart():
                parts = route.asGeometryCollection()
                if len(parts) != 1:
                    raise ValueError(f"区段 {order} 须使用一条连续单线。")
                route = parts[0]
            if (order in routes or route.isEmpty() or QgsWkbTypes.flatType(route.wkbType()) != Qgis.WkbType.LineString
                    or route.length() <= 0 or not route.isSimple() or route.constGet().isClosed()):
                raise ValueError(f"请核对区段 {order} 的顺序值唯一，且参考线开口、连续、不自交。")
            routes[order] = route
        groups = defaultdict(list)
        for index, feature in enumerate(features, 1):
            if feedback.isCanceled():
                raise InterruptedError()
            geometry = feature["geometry"]
            if geometry["type"] != "Point":
                raise ValueError("沿线排序的 CAD 图层须为单点图层。")
            x, y = geometry["coordinates"][:2]
            point = QgsGeometry.fromPointXY(QgsPointXY(x, y))
            candidates = []
            for order, route in routes.items():
                distance = route.distance(point)
                if 0 <= distance <= offset:
                    candidates.append(order)
            if len(candidates) != 1:
                raise ValueError(f"第 {index} 个点 ({x:g}, {y:g}) 落在 {len(candidates)} 条参考线的范围内。"
                                 "请核对参考线、区段和最大距离后重试。")
            order = candidates[0]
            chainage = routes[order].lineLocatePoint(point)
            if chainage < 0:
                raise ValueError(f"区段 {order} 的第 {index} 个点无法计算沿线位置。")
            groups[order].append((chainage, feature))
        ordered = []
        ranges = []
        for order in sorted(routes):
            group = sorted(groups[order], key=lambda record: record[0])
            if not group:
                raise ValueError(f"区段 {order} 范围内没有点，请核对参考线。")
            first = start + len(ordered)
            previous = None
            for chainage, feature in group:
                if previous is not None and chainage - previous < 0.000001:
                    raise ValueError(f"区段 {order} 有多个点投影到同一沿线位置，请核对重复点或分支。")
                previous = chainage
                properties = {**feature["properties"], self.ID_FIELD: start + len(ordered)}
                ordered.append({**feature, "properties": properties})
            last = start + len(ordered) - 1
            ranges.append({"section": order, "first": first, "last": last, "needs_review": False})
            feedback.pushInfo(f"区段 {order} 共 {len(group)} 个点，沿线 FID 为 {first} 至 {last}。")
        return ordered, ranges

    def input_crs(self, parameters, layers, context, feedback):
        projected = {layer.crs().toWkt() for layer in layers if layer.crs().isValid() and not layer.crs().isGeographic()}
        if len(projected) > 1:
            raise QgsProcessingException("所选图层的平面坐标系不一致。请先核对源坐标及项目坐标系。")
        crs = self.parameterAsCrs(parameters, "CRS", context)
        if crs.isValid():
            if crs.isGeographic():
                raise QgsProcessingException("请选择项目确认的上海城市平面坐标系。")
            return crs
        if not layers:
            return QgsCoordinateReferenceSystem()
        candidate = layers[0].crs()
        if candidate.isValid() and not candidate.isGeographic() and all(layer.crs() == candidate for layer in layers):
            return candidate
        feedback.pushWarning("请按项目资料确认上海城市坐标系。此次保留原坐标值。")
        return QgsCoordinateReferenceSystem()

    @staticmethod
    def read_selected(selected, feedback):
        features = []
        with ogr.ExceptionMgr():
            for layer in selected:
                if not isinstance(layer, QgsVectorLayer) or layer.fields().indexFromName("Layer") < 0:
                    raise ValueError(f"图层 {layer.name()} 缺少 CAD 的 Layer 字段，请选已导入的 DXF 图层。")
                exporter = QgsJsonExporter(layer)
                exporter.setIncludeGeometry(False)
                for feature in layer.getFeatures():
                    if feedback.isCanceled():
                        raise InterruptedError()
                    geometry = feature.geometry()
                    record = json.loads(exporter.exportFeature(feature))
                    record["geometry"] = None
                    if not geometry.isEmpty():
                        shape = ogr.CreateGeometryFromWkb(bytes(geometry.asWkb()))
                        record["geometry"] = json.loads(shape.ExportToJson(["SIGNIFICANT_FIGURES=17"]))
                    features.append(record)
        return features

    @classmethod
    def clean_fields(cls, name, features, keep_point_key, start_fid, add_style, feedback, *, add_width=False):
        schema = cls.LAYER_FIELDS.get(name)
        if schema is None:
            suggested = next((key for key in cls.LAYER_FIELDS if key.casefold() == name.casefold()), None)
            if suggested:
                raise ValueError(f"图层 {name} 的大小写应改为 {suggested}。")
            feedback.pushInfo(f"自定义图层 {name} 保留原字段并配置 Color 和 Remark。")
            return cls.prepare_custom_fields(name, features, keep_point_key, start_fid)
        _, expected, _ = schema
        fields = cls.business_fields(name)
        include_opacity = expected == "Polygon" and (
            add_style or any(key.casefold() == "opacity" for feature in features for key in feature["properties"])
        )
        style_field = "Opacity" if include_opacity else None
        if expected == "LineString" and add_width:
            style_field = "LineWidth"
        identifiers = cls.numbered_fids(
            (feature["properties"].get(cls.ID_FIELD) for feature in features), start_fid
        ) if keep_point_key else None
        cleaned = []
        for index, feature in enumerate(features, 1):
            if feedback.isCanceled():
                raise InterruptedError()
            kind = feature["geometry"]["type"]
            if (kind != expected and expected == "Point") or kind.removeprefix("Multi") != expected:
                raise ValueError(f"图层 {name} 的第 {index} 个要素应使用 {expected} 几何，请在 CAD 中核对。")
            original = feature["properties"]
            label = f"图层 {name} 的第 {index} 个要素"
            properties = {cls.ID_FIELD: next(identifiers)} if identifiers is not None else {}
            for field in fields:
                value = cls.field_value(original, field, label)
                if name == "Annotation" and field == "Remark" and not str(value or "").strip():
                    text = cls.field_value(original, "Text", label)
                    if text is not None and str(text).strip():
                        value = text
                properties[field] = cls.text_field(value, field, label)
            if style_field:
                value = cls.field_value(original, style_field, label)
                properties[style_field] = cls.numeric_field(value, style_field, label)
            record = {key: value for key, value in feature.items() if key != "id"}
            record["properties"] = properties
            cleaned.append(record)

        return cleaned

    @classmethod
    def color_pit_blocks(cls, features):
        existing = [(feature["properties"]["Color"] or "").strip().upper() for feature in features]
        reserved = {color for color in existing if re.fullmatch(r"#[0-9A-F]{6}", color)}
        used = set()
        # Spread additional hues around the color wheel before varying lightness.
        extra = (QColor.fromHsl(hue * 137 % 360, saturation, lightness).name().upper()
                 for saturation in range(95, 171, 10) for lightness in range(180, 126, -5)
                 for hue in range(360))
        available = (color for color in chain(cls.PIT_COLORS, extra) if color not in reserved and color not in used)
        for feature, color in zip(features, existing):
            if color not in reserved or color in used:
                color = next(available, None)
                if color is None:
                    raise ValueError("基坑区块数量超出可分配的不同颜色数。")
                feature["properties"]["Color"] = color
            used.add(color)

    @classmethod
    def prepare_custom_fields(cls, name, features, keep_point_key, start_fid):
        identifiers = cls.numbered_fids(
            (feature["properties"].get(cls.ID_FIELD) for feature in features), start_fid
        ) if keep_point_key else None
        canonical_fields = {field.casefold() for field in (*cls.COMMON_FIELDS, cls.ID_FIELD)}
        records = []
        for index, feature in enumerate(features, 1):
            original = feature["properties"]
            properties = {field: value for field, value in original.items() if field.casefold() not in canonical_fields}
            label = f"图层 {name} 的第 {index} 个要素"
            for field in cls.COMMON_FIELDS:
                value = cls.field_value(original, field, label)
                properties[field] = cls.text_field(value, field, label)
            if identifiers is not None:
                properties[cls.ID_FIELD] = next(identifiers)
            records.append({**feature, "properties": properties})
        return records

    @staticmethod
    def text_field(value, field, label):
        if value is None:
            return None
        if isinstance(value, (dict, list)) or len(str(value)) > 50:
            raise ValueError(f"{label}的 {field} 应为长度不超过 50 的文本。")
        return str(value)

    @staticmethod
    def numbered_fids(values, start):
        identifiers = []
        existing = set()
        for raw in values:
            text = "" if QgsVariantUtils.isNull(raw) else str(raw).strip()
            identifier = int(text) if re.fullmatch(r"[0-9]{1,19}", text) else None
            if identifier is not None:
                if identifier in existing:
                    raise ValueError(f"图层中已有重复 FID {identifier}，请核对后再运行。")
                existing.add(identifier)
            identifiers.append(identifier)
        next_id = max(start, max(existing, default=0) + 1)
        for identifier in identifiers:
            if identifier is None:
                identifier = next_id
                next_id += 1
            if identifier > 9_223_372_036_854_775_807:
                raise ValueError("图层的 FID 超出 64 位整数范围。")
            yield identifier

    @classmethod
    def split_key(cls, features):
        available = {key for feature in features for key in feature["properties"]}
        return next(
            (key for key in cls.CAD_KEYS if key in available and cls.unique_point_key(features, key)), None
        )

    @staticmethod
    def field_value(properties, field, label):
        matches = [key for key in properties if key.casefold() == field.casefold()]
        if len(matches) > 1:
            raise ValueError(f"{label}有多个与 {field} 同名的字段。")
        return properties[matches[0]] if matches else None

    @staticmethod
    def numeric_field(value, field, label):
        if value is None or isinstance(value, str) and not value.strip():
            return None
        try:
            number = float(value)
        except (TypeError, ValueError) as error:
            raise ValueError(f"{label}的 {field} 应填写数字。") from error
        if not math.isfinite(number):
            raise ValueError(f"{label}的 {field} 应填写有限数字。")
        return number

    @staticmethod
    def unique_point_key(features, key):
        ids = set()
        for feature in features:
            raw = feature["properties"].get(key)
            value = "" if raw is None else str(raw).strip()
            if not value or value in ids:
                return False
            ids.add(value)
        return True

    @classmethod
    def apply_display_style(cls, layer, name):
        geometry = layer.geometryType()
        defaults = {
            Qgis.GeometryType.Point: (QgsMarkerSymbol, "#805872"),
            Qgis.GeometryType.Line: (QgsLineSymbol, "#637E93"),
            Qgis.GeometryType.Polygon: (QgsFillSymbol, "#D4DBD8"),
        }
        if geometry not in defaults:
            return
        symbol_type, fallback_color = defaults[geometry]
        color = QColor(cls.DISPLAY_COLORS.get(name, fallback_color))
        symbol = symbol_type.createSimple({})
        symbol.setColor(color)
        part = symbol.symbolLayer(0)
        if geometry == Qgis.GeometryType.Point:
            symbol.setSize(1.8)
            part.setStrokeColor(QColor("#FAF8F4"))
            part.setStrokeWidth(0.15)
        elif geometry == Qgis.GeometryType.Line:
            symbol.setWidth(0.45 if name == "Rails" else 0.25)
        else:
            part.setStrokeColor(color.darker(135))
            part.setStrokeWidth(0.18)
        if layer.fields().indexFromName("Color") >= 0:
            prop = QgsSymbolLayer.Property.StrokeColor if geometry == Qgis.GeometryType.Line else QgsSymbolLayer.Property.FillColor
            part.setDataDefinedProperty(prop, QgsProperty.fromExpression(
                """if(regexp_match(trim("Color"), '^#[0-9A-Fa-f]{6}$'), trim("Color"), @symbol_color)"""
            ))
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))

    @classmethod
    def load_results(cls, files, group_name, crs, has_crs, context, feedback):
        project = context.project()
        if project is None:
            return
        for path in files:
            layer = QgsVectorLayer(str(path), path.stem, "ogr")
            if not layer.isValid():
                feedback.reportError(f"文件已保存，但 QGIS 无法加载 {path.name}。")
                continue
            if crs.isValid() or not has_crs:
                layer.setCrs(crs)
            cls.apply_display_style(layer, path.stem)
            text_fields = cls.business_fields(path.stem) if path.stem in cls.LAYER_FIELDS else cls.COMMON_FIELDS
            for field in text_fields:
                index = layer.fields().indexFromName(field)
                if index < 0:
                    feedback.reportError(f"{path.name} 缺少字段 {field}，请核对输出文件。")
                    continue
                layer.setConstraintExpression(index, f'coalesce(length("{field}"), 0) <= 50', "文本最多 50 个字符")
                layer.setFieldConstraint(index, QgsFieldConstraints.Constraint.ConstraintExpression)
            context.temporaryLayerStore().addMapLayer(layer)
            details = QgsProcessingContext.LayerDetails(path.stem, project, "", QgsProcessingUtils.LayerHint.Vector)
            details.groupName = group_name
            context.addLayerToLoadOnCompletion(layer.id(), details)

    @classmethod
    def convert_dxf(cls, source, target, feedback):
        handles, encoding = cls.monitor_block_handles(source, feedback)
        with gdal.ExceptionMgr():
            monitor_points = []
            if handles or handles is None:
                monitor_points = cls.read_monitor_points(source, handles, encoding, feedback)
            if handles and not monitor_points:
                raise ValueError("DXF 中的 MONITOR_POINT 块无法读取，请核对测点块的定义和插入位置。")
            dataset = gdal.OpenEx(str(source), gdal.OF_VECTOR | gdal.OF_READONLY)
            layer = dataset.GetLayerByName("entities") if dataset is not None else None
            if layer is None:
                raise ValueError("GDAL 无法读取 DXF 的 CAD 要素。")
            features = []
            for entity in layer:
                if feedback.isCanceled():
                    raise InterruptedError()
                if handles and (entity.GetField("EntityHandle") or "").upper() in handles:
                    continue
                features.append(json.loads(entity.ExportToJson()))
            features.extend(monitor_points)
        with target.open("w", encoding="utf-8") as file:
            json.dump(
                {"type": "FeatureCollection", "name": source.stem, "features": features},
                file,
                ensure_ascii=False,
                allow_nan=False,
            )

    @staticmethod
    def monitor_block_handles(source, feedback):
        # OGR inlines linked ATTRIBs with their own handles. Collect the handles
        # from each INSERT sequence so those labels stay out of the split layers.
        handles = set()
        encoding = None
        section = record = name = handle = variable = b""
        in_monitor_block = False
        with source.open("rb") as stream:
            if stream.peek(32).startswith(b"AutoCAD Binary DXF"):
                return None, encoding
            for code, value in zip(stream, stream):
                code = code.strip()
                value = value.strip()
                if code == b"0":
                    if feedback.isCanceled():
                        raise InterruptedError()
                    if record == b"INSERT":
                        in_monitor_block = name.upper() == b"MONITOR_POINT"
                        if in_monitor_block and section == b"BLOCKS":
                            raise ValueError("请将 MONITOR_POINT 块直接插入模型空间。发现了嵌套测点块。")
                        in_monitor_block = in_monitor_block and section == b"ENTITIES"
                        if in_monitor_block and not handle:
                            raise ValueError("MONITOR_POINT 块缺少 CAD 句柄，请在项目图中重新插入该块。")
                    elif record != b"ATTRIB":
                        in_monitor_block = False
                    if in_monitor_block and handle:
                        handles.add(handle.decode("ascii").upper())
                    if value == b"ENDSEC" and section == b"ENTITIES":
                        break
                    record = value
                    name = handle = b""
                elif record == b"SECTION" and code == b"2":
                    section = value
                elif section == b"HEADER":
                    if code == b"9":
                        variable = value
                    elif variable == b"$ACADVER" and code == b"1" and value >= b"AC1021":
                        encoding = "UTF-8"
                elif record == b"INSERT" and code == b"2":
                    name = value
                elif record in (b"INSERT", b"ATTRIB") and code == b"5":
                    handle = value
        return handles, encoding

    @staticmethod
    def read_monitor_points(source, handles, encoding, feedback):
        options = ["INLINE_BLOCKS=NO"]
        if encoding:
            options.append(f"ENCODING={encoding}")
        dataset = gdal.OpenEx(str(source), gdal.OF_VECTOR | gdal.OF_READONLY, open_options=options)
        layer = dataset.GetLayerByName("entities") if dataset is not None else None
        if layer is None:
            raise ValueError("GDAL 无法读取 DXF 的测点块。")

        points = []
        field_mapping = {"RING_NUMBER": "RingNumber", "LOCATION": "Location", "POINT_CODE": "PointCode"}
        for entity in layer:
            if feedback.isCanceled():
                raise InterruptedError()
            if (entity.GetField("BlockName") or "").upper() != "MONITOR_POINT":
                continue
            if handles is None:
                raise ValueError("检测到 MONITOR_POINT。请把项目图另存为 ASCII DXF 后重新转换。")
            handle = entity.GetField("EntityHandle") or ""
            label = f"测点块 MONITOR_POINT（CAD 句柄 {handle}）"
            if handle.upper() not in handles or entity.GetField("PaperSpace") == 1 or entity.GetField("Layer") != "RingNumber":
                raise ValueError(f"{label}应直接插入模型空间的 RingNumber 层。")
            point = json.loads(entity.ExportToJson())
            properties = {"Layer": "RingNumber", "EntityHandle": handle}
            for entry in entity.GetField("BlockAttributes") or []:
                tag, _, value = entry.partition(" ")
                field = field_mapping.get(tag.upper())
                if field:
                    properties[field] = value
            for tag, field in field_mapping.items():
                value = properties.get(field, "")
                if (not value.strip() and field != "PointCode") or len(value) > 50:
                    raise ValueError(f"{label}的 {tag} 应填写 1 至 50 个字符。")
            point["properties"] = properties
            points.append(point)
        return points

    @staticmethod
    def group_features(data, feedback):
        if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
            raise ValueError("输入文件应为 GeoJSON FeatureCollection。")
        features = data.get("features")
        if not isinstance(features, list) or not features:
            raise ValueError("文件中没有可拆分的要素。")

        layers = defaultdict(list)
        geometry_types = {}
        names = {}
        for index, feature in enumerate(features, 1):
            if feedback.isCanceled():
                raise InterruptedError()
            if not isinstance(feature, dict) or feature.get("type") != "Feature":
                raise ValueError(f"第 {index} 条记录不是有效的要素。")
            properties = feature.get("properties") or {}
            name = properties.get("Layer") if isinstance(properties, dict) else None
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) or name.endswith("."):
                raise ValueError(f"第 {index} 个要素的 Layer 为空或无法用作文件名，请在 CAD 中核对。")
            if name.casefold() == "station":
                name = "Station"
            canonical_name = names.setdefault(name.casefold(), name)
            if canonical_name != name:
                raise ValueError(f"图层 {canonical_name} 和 {name} 仅大小写不同，请统一命名。")
            shape = feature.get("geometry")
            shape_type = shape.get("type") if isinstance(shape, dict) else None
            kind = shape_type.removeprefix("Multi") if isinstance(shape_type, str) else ""
            if kind not in {"Point", "LineString", "Polygon"}:
                raise ValueError(f"图层 {name} 的第 {index} 个要素缺少有效的点、线或面几何。")
            if geometry_types.setdefault(name, kind) != kind:
                raise ValueError(f"图层 {name} 包含不同类型的几何，请先在 CAD 清洗时拆层。")
            layers[name].append(feature)
        return layers


class SplitPanel(ParametersPanel):
    def __init__(self, parent, algorithm):
        if Qgis.QGIS_VERSION_INT >= 40400:
            super().__init__(algorithm, False, None, parent.messageBar(), parent)
            self.registerProcessingContextGenerator(parent)
            self.processing_context = self.processingContext()
            if self.processing_context.project() is None:
                self.processing_context.setProject(QgsProject.instance())
            self.initWidgets()
            self.parameter_wrappers = {w.parameterDefinition().name(): w for w in self.wrappers()}
        else:
            super().__init__(parent, algorithm)
            self.parameter_wrappers = self.wrappers
        layers = self.parameter_wrappers["LAYERS"]
        source = self.parameter_wrappers["SOURCE"]
        container = layers.wrappedWidget().parentWidget()
        layout = container.layout()
        row = QWidget(container)
        header = QHBoxLayout(row)
        header.setContentsMargins(0, 0, 0, 0)
        for wrapper in (source, layers):
            label = wrapper.wrappedLabel()
            label.setText(wrapper.parameterDefinition().description())
            label.setWordWrap(False)
            layout.removeWidget(label)
            header.addWidget(label)
        header.addStretch()
        self.use_loaded_layers = QCheckBox("使用已加载图层", row)
        header.addWidget(self.use_loaded_layers)
        layout.insertWidget(layout.indexOf(layers.wrappedWidget()), row)
        QWidget.setTabOrder(self.use_loaded_layers, layers.wrappedWidget())
        QWidget.setTabOrder(self.use_loaded_layers, source.wrappedWidget())

        self.prefilled_crs = False
        for name in ("CRS", "ROUTE"):
            wrapper = self.parameter_wrappers[name]
            wrapper.wrappedLabel().setText(wrapper.parameterDefinition().description())

        self.use_loaded_layers.toggled.connect(self.update_choices)
        self.parameter_wrappers["ORDER_POINTS"].widgetValueHasChanged.connect(self.update_choices)
        self.parameter_wrappers["KEEP_POINT_KEY"].widgetValueHasChanged.connect(self.update_choices)

        native_group = self.parameter_wrappers["MAX_OFFSET"].wrappedWidget().parentWidget()
        container = native_group.parentWidget()
        layout = container.layout()
        advanced = QGroupBox("高级参数", container)
        form = QFormLayout(advanced)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.insertWidget(layout.indexOf(native_group), advanced)
        for name in (
            "ORDER_POINTS", "CRS", "ROUTE", "ROUTE_ORDER", "MAX_OFFSET", "ORDER_LAYER", "START_FID",
            "KEEP_CAD_KEY", "KEEP_POINT_KEY", "LINE_WIDTH", "STYLE_FIELDS",
        ):
            wrapper = self.parameter_wrappers[name]
            widget, label = wrapper.wrappedWidget(), wrapper.wrappedLabel()
            native_group.layout().removeWidget(widget)
            if label is None:
                form.addRow(widget)
            else:
                native_group.layout().removeWidget(label)
                form.addRow(label, widget)
        native_group.hide()
        self.update_choices()

    def update_choices(self):
        use_layers = self.use_loaded_layers.isChecked()
        ordered = self.parameter_wrappers["ORDER_POINTS"].parameterValue()
        for name, visible in (
            ("LAYERS", use_layers), ("SOURCE", not use_layers), ("ROUTE", ordered),
            ("CRS", ordered or self.prefilled_crs),
            ("MAX_OFFSET", ordered), ("ROUTE_ORDER", ordered), ("ORDER_LAYER", ordered),
            ("START_FID", bool(self.parameter_wrappers["KEEP_POINT_KEY"].parameterValue())),
        ):
            wrapper = self.parameter_wrappers[name]
            wrapper.wrappedWidget().setVisible(visible)
            if wrapper.wrappedLabel() is not None:
                wrapper.wrappedLabel().setVisible(visible)

    def setParameters(self, parameters):
        if "CRS" in parameters:
            self.prefilled_crs = bool(parameters["CRS"])
        if parameters.get("SOURCE"):
            self.use_loaded_layers.setChecked(False)
        elif parameters.get("LAYERS"):
            self.use_loaded_layers.setChecked(True)
        if "ORDER_POINTS" not in parameters and ("ROUTE" in parameters or parameters.get("KEY_ONLY")):
            parameters = {**parameters, "ORDER_POINTS": bool(parameters.get("ROUTE")) and not parameters.get("KEY_ONLY")}
        super().setParameters(parameters)
        self.update_choices()

    def createProcessingParameters(self, *args, **kwargs):
        return self.panel_parameters(super().createProcessingParameters(*args, **kwargs))

    def createAndValidateParameters(self, flags):
        values, errors = super().createAndValidateParameters(flags)
        return self.panel_parameters(values), errors

    def panel_parameters(self, values):
        if not hasattr(self, "use_loaded_layers"):
            return values
        values.pop("SOURCE" if self.use_loaded_layers.isChecked() else "LAYERS", None)
        values.pop("KEY_ONLY", None)
        if not self.parameter_wrappers["ORDER_POINTS"].parameterValue():
            values.pop("ROUTE", None)
            values.pop("ROUTE_ORDER", None)
            if not self.prefilled_crs:
                values.pop("CRS", None)
        return values


class SplitDialog(AlgorithmWidget):
    def __init__(self, algorithm, parent=None):
        super().__init__(algorithm, parent=parent)
        self.buttonBox().button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.mainWidget().showPanel.connect(self.translate_panel_buttons)
        self.host = parent
        self.algorithmFinished.connect(self.report_result)

    @staticmethod
    def translate_panel_buttons(panel):
        for box in panel.findChildren(QDialogButtonBox):
            button = box.button(QDialogButtonBox.StandardButton.Ok)
            if button is not None:
                button.setText("确定")

    def report_result(self, successful, result):
        if self.feedback.isCanceled():
            return
        bar = iface.messageBar() if iface is not None else self.messageBar()
        text = "拆层成功" if successful else "拆层失败"
        level = Qgis.MessageLevel.Success if successful else Qgis.MessageLevel.Warning
        bar.pushMessage("", text, level=level, duration=5)

    def createParametersPanel(self, inPlaceMode, activeLayer, messageBar):
        return self.getParametersPanel(self.algorithm(), self)

    def getParametersPanel(self, algorithm, parent):
        panel = SplitPanel(parent, algorithm)
        panel.use_loaded_layers.toggled.connect(self.schedule_fit)
        panel.parameter_wrappers["ORDER_POINTS"].widgetValueHasChanged.connect(self.schedule_fit)
        panel.parameter_wrappers["KEEP_POINT_KEY"].widgetValueHasChanged.connect(self.schedule_fit)
        return panel

    def schedule_fit(self):
        if self.isVisible():
            QTimer.singleShot(0, self.fit_window)

    def exec(self):
        QTimer.singleShot(0, self.fit_window)
        super().exec()

    def showWidget(self):
        super().showWidget()
        QTimer.singleShot(0, self.fit_window)

    def fit_window(self):
        window = self.window()
        if not isinstance(window, QDialog) or window.isMaximized() or window.isFullScreen():
            return
        owner = self.host or window
        available = owner.screen().availableGeometry()
        scroll = self.mainWidget().findChild(QScrollArea, "scrollArea")
        height = window.sizeHint().height()
        if scroll and window.isVisible():
            content = scroll.widget()
            content.layout().activate()
            height = window.height() - scroll.viewport().height() + content.sizeHint().height()
        window.resize(
            min(max(window.width(), 720), available.width() - 24),
            min(height, available.height() - 48),
        )
        if window.isVisible():
            frame = window.frameGeometry()
            frame.moveCenter(available.center())
            window.move(frame.topLeft())
