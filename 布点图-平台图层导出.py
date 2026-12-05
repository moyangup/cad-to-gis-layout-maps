import json
import math
import re
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from osgeo import ogr
from processing.gui.algorithm_widget import AlgorithmWidget
from qgis.core import (
    Qgis, QgsJsonExporter, QgsProcessingAlgorithm, QgsProcessingException,
    QgsProcessingOutputFolder, QgsProcessingOutputNumber, QgsProcessingParameterFile,
    QgsProcessingParameterMultipleLayers, QgsVectorLayer,
)
from qgis.PyQt.QtCore import QTimer, Qt
from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox, QScrollArea, QVBoxLayout
from qgis.utils import iface


class ExportPlotLayers(QgsProcessingAlgorithm):
    GEOMETRIES = {"Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon"}
    OPTIONAL_STYLE = ("Color", "LineType", "LineWidth", "BorderColor", "BorderWidth", "Opacity")
    CAD_FIELDS = {
        "layer", "entityhandle", "entityhand", "cadhandle", "paperspace", "subclasses",
        "blockname", "blockattributes", "blockangle", "blockscale", "rawcodevalues",
        "extendedentity",
    }
    NONLOCAL_MERCATOR = {"EPSG:3857", "EPSG:3395"}

    def name(self):
        return "export_plot_platform_layers"

    def displayName(self):
        return "04 布点图：成果导出为JSON"

    def createInstance(self):
        return ExportPlotLayers()

    def flags(self):
        return super().flags() | Qgis.ProcessingAlgorithmFlag.NoThreading

    def shortHelpString(self):
        return "每个图层导出一个带缩进的 UTF-8 .json 文件，保留当前坐标和属性，可直接上传平台。"

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterMultipleLayers(
            "LAYERS", "导出图层（可多选）", Qgis.ProcessingSourceType.VectorAnyGeometry))
        self.addParameter(QgsProcessingParameterFile(
            "DIRECTORY", "输出文件夹", Qgis.ProcessingFileParameterBehavior.Folder))
        self.addOutput(QgsProcessingOutputFolder("RESULT", "导出目录"))
        self.addOutput(QgsProcessingOutputFolder("IMPORT_FOLDER", "平台导入目录"))
        self.addOutput(QgsProcessingOutputNumber("UNMATCHED", "环号或位置待核点数"))
        self.addOutput(QgsProcessingOutputNumber("CRS_UNVERIFIED", "坐标系需要核对"))

    def createCustomParametersWidget(self, parent=None):
        dialog = ExportDialog(self, parent=parent)
        if __package__:
            from .ui import prepare_parameter_panel

            prepare_parameter_panel(dialog.mainWidget())
        return dialog

    @staticmethod
    def output_name(layer):
        name = re.sub(r"\.(?:geojson|json)$", "", layer.name().strip(), flags=re.IGNORECASE)
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) or name.endswith("."):
            raise ValueError(f"图层名「{layer.name()}」不符合平台要求。请使用英文字母、数字、下划线、连字符或点，且不能以点结尾。")
        return name

    @staticmethod
    def horizontal_crs(crs):
        return crs.horizontalCrs() if crs.type() == Qgis.CrsType.Compound else crs

    @classmethod
    def is_metric_projection(cls, crs):
        crs = cls.horizontal_crs(crs)
        return (crs.isValid() and crs.type() == Qgis.CrsType.Projected
                and crs.mapUnits() == Qgis.DistanceUnit.Meters
                and crs.authid() not in cls.NONLOCAL_MERCATOR)

    @classmethod
    def check_coordinates(cls, layers, context, feedback):
        project = context.project()
        project_crs = project.crs() if project is not None else None
        if project_crs is not None and not cls.is_metric_projection(project_crs):
            project_crs = None
        reference = None
        unassigned = []
        for layer in layers:
            if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                raise ValueError("请选择有效的矢量图层。")
            crs = layer.crs()
            if not crs.isValid():
                unassigned.append(layer.name())
                continue
            label = crs.authid() or crs.description()
            if not cls.is_metric_projection(crs):
                raise ValueError(f"图层 {layer.name()}（{label}）不符合上海城市平面坐标要求。"
                                 "请按项目资料核对源坐标定义，确认图层采用上海城市坐标系后再导出。")
            if reference is None:
                reference = layer
            elif crs != reference.crs():
                first = reference.crs().authid() or reference.crs().description()
                raise ValueError(f"图层 {reference.name()}（{first}）与 {layer.name()}（{label}）坐标系不同。"
                                 "请核对并统一坐标后再导出。")
        if (project_crs is not None and reference is not None
                and cls.horizontal_crs(reference.crs()) != cls.horizontal_crs(project_crs)):
            raise ValueError(f"图层 {reference.name()} 与 QGIS 工程的平面坐标系不同。"
                             "请按项目资料核对上海城市坐标系后再导出。")
        if unassigned:
            feedback.pushWarning(f"以下图层缺少坐标系定义：{'、'.join(unassigned)}。已保留原坐标值，"
                                 "请上传前确认采用本项目的上海城市坐标系。")
        if project_crs is None and reference is not None:
            feedback.pushWarning("QGIS 工程未设置可核对的平面坐标系。请上传前确认图层采用本项目的上海城市坐标系。")
        return bool(unassigned or (project_crs is None and reference is not None))

    @classmethod
    def platform_properties(cls, properties):
        has_cad_fields = any(key.casefold() in {"paperspace", "subclasses"} for key in properties)
        output = {
            key: value for key, value in properties.items()
            if key.casefold() not in cls.CAD_FIELDS and key != "Linetype"
            and not (has_cad_fields and key == "Text")
        }
        cad_text = properties.get("Text")
        if has_cad_fields and isinstance(cad_text, str) and cad_text.strip() and not str(output.get("Remark") or "").strip():
            output["Remark"] = cad_text
        return output

    @staticmethod
    def check_ring_point(properties, coordinates, label, seen):
        values = (properties.get("RingNumber"), properties.get("Location"))
        key = tuple("" if value is None else str(value).strip() for value in values)
        if not all(key):
            return 1
        position = tuple(coordinates)
        if key not in seen:
            seen[key] = (position, label)
        elif seen[key][0] != position:
            raise ValueError(f"环号 {key[0]}、位置 {key[1]} 指向不同坐标：{seen[key][1]} 与 {label}。"
                             "请核对图上点位后再导出。")
        return 0

    def write_layer(self, layer, path, feedback, seen_ring_points):
        name = path.stem
        is_ring = "ringnumber" in name.casefold()
        if is_ring:
            missing = {"RingNumber", "Location"} - set(layer.fields().names())
            if missing:
                raise ValueError(f"{name} 缺少平台环号匹配字段 {', '.join(sorted(missing))}。")

        exporter = QgsJsonExporter(layer, 17)
        exporter.setIncludeGeometry(False)
        exporter.setUseFieldFormatters(False)
        count = 0
        unmatched = 0
        with path.open("w", encoding="utf-8", newline="\n") as out:
            out.write('{\n  "type": "FeatureCollection",\n  "name": ')
            json.dump(name, out, ensure_ascii=False)
            crs = layer.crs()
            if self.is_metric_projection(crs):
                auth = crs.authid()
                crs_name = auth if auth and not auth.startswith("USER:") else crs.toWkt()
                metadata = {"type": "name", "properties": {"name": crs_name}}
                out.write(',\n  "crs": ' + json.dumps(metadata, ensure_ascii=False, indent=2).replace("\n", "\n  "))
            out.write(',\n  "features": [\n')
            for f in layer.getFeatures():
                if feedback.isCanceled():
                    raise InterruptedError()
                geom = f.geometry()
                label = f"{name} 的要素 {f.id()}"
                if geom.isEmpty():
                    raise ValueError(f"{label} 几何为空，平台会忽略该要素。")
                has_z = geom.constGet().is3D()
                for v in geom.vertices():
                    if not (math.isfinite(v.x()) and math.isfinite(v.y()) and (not has_z or math.isfinite(v.z()))):
                        raise ValueError(f"{label} 含有无效坐标。")
                feature = json.loads(exporter.exportFeature(f))
                # Serialize native coordinates at double round-trip precision.
                with ogr.ExceptionMgr():
                    native = ogr.CreateGeometryFromWkb(bytes(geom.asWkb()))
                    shape = json.loads(native.ExportToJson(["SIGNIFICANT_FIGURES=17"]))
                feature["geometry"] = shape
                if shape.get("type") not in self.GEOMETRIES or not shape.get("coordinates"):
                    raise ValueError(f"{label} 的几何类型无法导入平台。")
                if is_ring and shape["type"] != "Point":
                    raise ValueError(f"{label} 应为单个环号点。")
                feature.pop("id", None)  # The platform reads the business FID from properties.
                props = self.platform_properties(feature.get("properties") or {})
                if is_ring:
                    unmatched += self.check_ring_point(props, shape["coordinates"], label, seen_ring_points)
                # The platform uses key presence for style overrides, including zero.
                for key in self.OPTIONAL_STYLE:
                    value = props.get(key)
                    if value is None or isinstance(value, str) and not value.strip():
                        props.pop(key, None)
                feature["properties"] = props
                if count:
                    out.write(",\n")
                formatted = json.dumps(feature, ensure_ascii=False, allow_nan=False, indent=2)
                out.write("    " + formatted.replace("\n", "\n    "))
                count += 1
            if not count:
                raise ValueError(f"{name} 为空图层，平台无法导入。")
            out.write("\n  ]\n}\n")
        if unmatched:
            feedback.pushWarning(f"{name} 有 {unmatched} 个点的环号或位置为空，请核对平台测点关联。")
        return count, unmatched

    def processAlgorithm(self, parameters, context, feedback):
        layers = self.parameterAsLayerList(parameters, "LAYERS", context)
        folder = self.parameterAsFile(parameters, "DIRECTORY", context)
        if not layers or not folder:
            raise QgsProcessingException("请选择要导出的图层和输出文件夹。")
        destination = Path(folder)
        try:
            crs_unverified = self.check_coordinates(layers, context, feedback)
            destination.mkdir(parents=True, exist_ok=True)
            names = set()
            seen_ring_points = {}
            total_unmatched = 0
            with TemporaryDirectory(prefix=".布点图导出-", dir=destination) as staging:
                stage = Path(staging) / "结果"
                stage.mkdir()
                for index, layer in enumerate(layers):
                    if feedback.isCanceled():
                        return {}
                    name = self.output_name(layer)
                    key = name.casefold()
                    if key in names:
                        raise ValueError(f"多个图层将导出为 {name}.json，请区分图层名。")
                    names.add(key)
                    path = stage / f"{name}.json"
                    count, unmatched = self.write_layer(layer, path, feedback, seen_ring_points)
                    total_unmatched += unmatched
                    feedback.pushInfo(f"{path.name}，{count} 个要素")
                    feedback.setProgress((index + 1) * 100 / len(layers))
                if feedback.isCanceled():
                    return {}
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                result = destination / f"布点图导出_{stamp}_{uuid4().hex[:8]}"
                stage.rename(result)
        except InterruptedError:
            return {}
        except (OSError, RuntimeError, ValueError) as error:
            raise QgsProcessingException(f"导出失败。{error}") from error
        feedback.pushInfo(f"导出成功。请从以下目录选择 .json 文件上传平台：{result}")
        return {"RESULT": str(result), "IMPORT_FOLDER": str(result), "UNMATCHED": total_unmatched,
                "CRS_UNVERIFIED": int(crs_unverified)}


class ExportDialog(AlgorithmWidget):
    def __init__(self, algorithm, parent=None):
        super().__init__(algorithm, parent=parent)
        self.buttonBox().button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.mainWidget().showPanel.connect(self.prepare_layer_picker)
        self.hideShortHelp()
        self.runAsBatchButton.hide()
        self.algorithmFinished.connect(self.report_result)

    def prepare_layer_picker(self, panel):
        for box in panel.findChildren(QDialogButtonBox):
            button = box.button(QDialogButtonBox.StandardButton.Ok)
            if button is None:
                continue
            button.setText("确定")
            column = box.layout()
            if isinstance(column, QVBoxLayout):
                # Move the native expandable gap below the actions.
                for index in range(column.count() - 1):
                    item = column.itemAt(index)
                    if item.spacerItem() and item.expandingDirections() & Qt.Orientation.Vertical:
                        column.addItem(column.takeAt(index))
                        break
        QTimer.singleShot(0, self.fit_layer_picker)

    def fit_layer_picker(self):
        scroll = next((area for area in self.findChildren(QScrollArea) if area.isVisible()), None)
        if scroll is not None:
            content_height = max(300, scroll.widget().sizeHint().height())
            extra_height = self.window().height() - scroll.viewport().height()
            self.fit_window(extra_height + content_height)

    def report_result(self, success, result):
        if not self.feedback.isCanceled():
            bar = iface.messageBar() if iface is not None else self.messageBar()
            warnings = []
            if success and (missing := result.get("UNMATCHED", 0)):
                warnings.append(f"{missing} 个点缺少环号或位置")
            if success and result.get("CRS_UNVERIFIED", 0):
                warnings.append("请确认上海城市坐标系")
            message = "导出成功，平台请上传 .json 文件" if success else "导出失败"
            if warnings:
                message = "导出成功。请核对后上传。" + "。".join(warnings)
            level = Qgis.MessageLevel.Success if success and not warnings else Qgis.MessageLevel.Warning
            bar.pushMessage("", message, level=level, duration=8 if warnings else 5)

    def fit_window(self, picker_height=None):
        win = self.window()
        if not isinstance(win, QDialog) or win.isMaximized() or win.isFullScreen():
            return
        bounds = win.screen().availableGeometry()
        width = 660
        height = win.minimumSizeHint().height() + 80
        if picker_height is not None:
            width = win.width()
            height = max(win.height(), picker_height)
        win.resize(min(width, bounds.width() - 24), min(height, bounds.height() - 48))
        frame = win.frameGeometry()
        frame.moveCenter(bounds.center())
        win.move(frame.topLeft())

    def exec(self):
        QTimer.singleShot(0, self.fit_window)
        super().exec()

    def showWidget(self):
        super().showWidget()
        QTimer.singleShot(0, self.fit_window)
