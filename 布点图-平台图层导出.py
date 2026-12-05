import json
import math
import re
import unicodedata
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
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import QDialog, QDialogButtonBox
from qgis.utils import iface


class ExportPlotLayers(QgsProcessingAlgorithm):
    GEOMETRIES = {"Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon"}
    OPTIONAL_STYLE = ("Color", "LineType", "LineWidth", "BorderColor", "BorderWidth", "Opacity")

    def name(self):
        return "export_plot_platform_layers"

    def displayName(self):
        return "04 布点图：成果导出为JSON"

    def group(self):
        return "布点图制作"

    def groupId(self):
        return "budiantu"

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

    def createCustomParametersWidget(self, parent=None):
        return ExportDialog(self, parent=parent)

    @staticmethod
    def output_name(layer):
        name = re.sub(r"\.(?:geojson|json)$", "", layer.name().strip(), flags=re.IGNORECASE)
        if not name or name in (".", "..") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
            raise ValueError(f"图层名「{layer.name()}」无法用作文件名，请先在 QGIS 中重命名。")
        return name

    def write_layer(self, layer, path, feedback):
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
            if crs.isValid() and crs.type() == Qgis.CrsType.Projected:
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
                props = feature.get("properties") or {}
                if is_ring and any(props.get(k) is None or not str(props[k]).strip()
                                   for k in ("RingNumber", "Location")):
                    unmatched += 1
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
            reference = None
            for layer in layers:
                if not isinstance(layer, QgsVectorLayer) or not layer.isValid():
                    raise ValueError("请选择有效的矢量图层。")
                crs = layer.crs()
                if not crs.isValid():
                    continue
                if reference is None:
                    reference = layer
                elif crs != reference.crs():
                    first = reference.crs().authid() or reference.crs().description()
                    other = crs.authid() or crs.description()
                    raise ValueError(f"图层 {reference.name()}（{first}）与 {layer.name()}（{other}）坐标系不同。"
                                     "请核对并统一坐标后再导出。")
            destination.mkdir(parents=True, exist_ok=True)
            names = set()
            total_unmatched = 0
            with TemporaryDirectory(prefix=".布点图导出-", dir=destination) as staging:
                stage = Path(staging) / "结果"
                stage.mkdir()
                for index, layer in enumerate(layers):
                    if feedback.isCanceled():
                        return {}
                    name = self.output_name(layer)
                    key = unicodedata.normalize("NFC", name).casefold()
                    if key in names:
                        raise ValueError(f"多个图层将导出为 {name}.json，请区分图层名。")
                    names.add(key)
                    path = stage / f"{name}.json"
                    count, unmatched = self.write_layer(layer, path, feedback)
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
        return {"RESULT": str(result), "IMPORT_FOLDER": str(result), "UNMATCHED": total_unmatched}


class ExportDialog(AlgorithmWidget):
    def __init__(self, algorithm, parent=None):
        super().__init__(algorithm, parent=parent)
        self.buttonBox().button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.mainWidget().showPanel.connect(self.translate_panel_buttons)
        self.hideShortHelp()
        self.runAsBatchButton.hide()
        self.algorithmFinished.connect(self.report_result)

    @staticmethod
    def translate_panel_buttons(panel):
        for box in panel.findChildren(QDialogButtonBox):
            button = box.button(QDialogButtonBox.StandardButton.Ok)
            if button is not None:
                button.setText("确定")

    def report_result(self, success, result):
        if not self.feedback.isCanceled():
            bar = iface.messageBar() if iface is not None else self.messageBar()
            missing = result.get("UNMATCHED", 0) if success else 0
            message = "导出成功，平台请上传 .json 文件" if success else "导出失败"
            if missing:
                message = f"导出成功，{missing} 个点缺少环号或位置，请核对后上传"
            level = Qgis.MessageLevel.Success if success and not missing else Qgis.MessageLevel.Warning
            bar.pushMessage("", message, level=level, duration=8 if missing else 5)

    def fit_window(self):
        win = self.window()
        if isinstance(win, QDialog) and not win.isMaximized() and not win.isFullScreen():
            bounds = win.screen().availableGeometry()
            win.resize(min(660, bounds.width() - 24), min(win.minimumSizeHint().height() + 80, bounds.height() - 48))
            frame = win.frameGeometry()
            frame.moveCenter(bounds.center())
            win.move(frame.topLeft())

    def exec(self):
        QTimer.singleShot(0, self.fit_window)
        super().exec()

    def showWidget(self):
        super().showWidget()
        QTimer.singleShot(0, self.fit_window)
