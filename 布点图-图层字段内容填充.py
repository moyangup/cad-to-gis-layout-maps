import csv
import json
import math
import re
from bisect import bisect_right
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    QgsProject,
    Qgis,
    QgsExpression,
    QgsFeature,
    QgsFeatureRequest,
    QgsFeatureSink,
    QgsFields,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingParameters,
    QgsProcessingException,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber,
    QgsProcessingParameterString,
    QgsVariantUtils,
    QgsVectorFileWriter,
    QgsWkbTypes,
)


if Qgis.QGIS_VERSION_INT >= 40400:
    from qgis.gui import QgsProcessingParametersWidget as ParametersPanel
else:
    from processing.gui.ParametersPanel import ParametersPanel

from qgis.utils import iface
from processing.gui.algorithm_widget import AlgorithmWidget
from qgis.PyQt.QtCore import QSignalBlocker, QTimer, Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QPushButton, QScrollArea, QWidget,
)


class FillPlotLayerAttributes(QgsProcessingAlgorithm):
    KEY_NAMES = ("FID", "EntityHandle", "EntityHand", "CADHandle", "FeatureKey", "PointID", "点位编号", "PointCode")
    KEY_LABELS = ("编号", "要素编号", "匹配编号")
    LABELS = {
        "颜色": "Color", "备注": "Remark", "标注": "Remark", "名称": "Remark",
        "环号": "RingNumber", "位置": "Location", "线宽": "LineWidth", "不透明度": "Opacity",
    }
    TEXT_FIELDS = {"Color", "Remark", "RingNumber", "Location"}
    SECTION_RANGES = "budiantu_fid_ranges"
    UNORDERED_LAYER = "图层缺少可核对的编号区段。请按已有编号匹配，或用工具 01 重新按线路编号。"

    def name(self):
        return "fill_plot_layer_attributes"

    def displayName(self):
        return "02 布点图：图层字段内容填充"

    def createInstance(self):
        return FillPlotLayerAttributes()

    def createCustomParametersWidget(self, parent=None):
        dialog = FillDialog(self, parent=parent)
        if __package__:
            from .ui import prepare_parameter_panel

            prepare_parameter_panel(dialog.mainWidget())
        dialog.hideShortHelp()
        dialog.fit_window()
        return dialog

    def flags(self):
        return super().flags() | Qgis.ProcessingAlgorithmFlag.NoThreading

    def shortHelpString(self):
        return (
            "选择目标图层，可先导出已有属性到 Excel，补充后复制表头和数据。首列为 FID 或原图层的唯一编号，后面是要填的字段。"
            "可只填部分要素或部分列。空白单元格保留原值。默认更新所选图层，核对后保存编辑。"
            "已有环号清单支持按“编号、环号、位置”三列无表头粘贴。"
            "按线路顺序粘贴时，首行为业务字段名。图层有多个区段时，先选区段，再粘贴该段全部数据。"
        )

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterFeatureSource(
            "INPUT", "要填写的图层", [Qgis.ProcessingSourceType.VectorAnyGeometry]
        ))
        edit = QgsProcessingParameterBoolean("EDIT_INPUT", "更新所选图层", defaultValue=False)
        edit.setFlags(edit.flags() | Qgis.ProcessingParameterFlag.Hidden)
        self.addParameter(edit)
        self.addParameter(QgsProcessingParameterBoolean(
            "ORDERED", "按连续 FID 粘贴", defaultValue=False
        ))
        self.addParameter(QgsProcessingParameterNumber(
            "FIRST_FID", "起始 FID（留空填全层）", Qgis.ProcessingNumberParameterType.Integer,
            optional=True, minValue=1,
        ))
        section = QgsProcessingParameterNumber(
            "SECTION", "区段", Qgis.ProcessingNumberParameterType.Integer, optional=True, minValue=1,
        )
        section.setFlags(section.flags() | Qgis.ProcessingParameterFlag.Hidden)
        self.addParameter(section)
        review = QgsProcessingParameterBoolean("REVIEWED", "已核对本区段点序", defaultValue=False)
        review.setFlags(review.flags() | Qgis.ProcessingParameterFlag.Hidden)
        self.addParameter(review)
        self.addParameter(QgsProcessingParameterString(
            "PASTE", "Excel 表头和数据", multiLine=True
        ))
        key = QgsProcessingParameterField(
            "KEY", "匹配编号字段（默认按表头或 FID 识别）", parentLayerParameterName="INPUT", optional=True
        )
        key.setFlags(key.flags() | Qgis.ProcessingParameterFlag.Advanced)
        self.addParameter(key)
        self.addParameter(QgsProcessingParameterFeatureSink(
            "OUTPUT", "填充结果", defaultValue=QgsProcessing.TEMPORARY_OUTPUT
        ))

    @staticmethod
    def key_value(raw):
        return "" if QgsVariantUtils.isNull(raw) else str(raw).strip()

    @classmethod
    def section_ranges(cls, layer):
        if layer is None:
            return None
        ranges = layer.customProperty(cls.SECTION_RANGES)
        path = Path(layer.source().split("|", 1)[0])
        if ranges is None and path.suffix.lower() == ".geojson" and path.is_file():
            try:
                with path.open(encoding="utf-8-sig") as file:
                    ranges = json.load(file).get(cls.SECTION_RANGES)
            except (OSError, UnicodeError, ValueError, AttributeError) as error:
                raise QgsProcessingException("无法读取图层的区段信息，请核对 GeoJSON。") from error
        if ranges is None:
            return None
        valid = isinstance(ranges, list) and all(
            isinstance(item, dict)
            and all(type(item.get(key)) is int and item[key] > 0 for key in ("section", "first", "last"))
            and item["first"] <= item["last"]
            for item in ranges
        )
        if valid:
            ordered = sorted(ranges, key=lambda item: item["first"])
            if len({item["section"] for item in ordered}) == len(ordered) and all(
                left["last"] < right["first"] for left, right in zip(ordered, ordered[1:])
            ):
                return ordered
        raise QgsProcessingException("图层的区段编号或 FID 范围无效，请核对拆层结果。")

    @staticmethod
    def section_start(ranges, count, first, section):
        if section is not None:
            target = next((item for item in ranges if item["section"] == section), None)
            if target is None:
                raise QgsProcessingException(f"图层中找不到区段 {section}。")
            expected = target["last"] - target["first"] + 1
            if count != expected:
                raise QgsProcessingException(f"区段 {section} 有 {expected} 个点，Excel 有 {count} 行数据。")
            return target["first"]
        if len(ranges) > 1 and first is None:
            raise QgsProcessingException("图层有多个区段，请先选区段，再粘贴该段数据。")
        if first is not None and ranges and not any(
            item["first"] <= first and first + count - 1 <= item["last"] for item in ranges
        ):
            raise QgsProcessingException("粘贴范围未落在同一个区段内，请按区段填写。")
        return first

    def read_table(self, text, fields, selected_key, layer_name, ordered):
        available = {name.casefold(): name for name in fields.names()}
        try:
            reader = csv.reader(StringIO(text.lstrip("\ufeff")), delimiter="\t", strict=True)
            rows = [(reader.line_num, row) for row in reader]
            while rows and not any(cell.strip() for cell in rows[-1][1]):
                rows.pop()
            if ordered and any(not any(cell.strip() for cell in row) for _, row in rows):
                raise QgsProcessingException("有序清单中存在空行，请核对点序后重新复制。")
            rows = [(line, row) for line, row in rows if any(cell.strip() for cell in row)]
        except csv.Error as error:
            raise QgsProcessingException(f"无法读取粘贴内容，请重新从 Excel 复制。{error}") from error
        if not rows:
            raise QgsProcessingException("请从 Excel 复制匹配编号和要填写的字段。")

        first = rows[0][1]
        title = first[0].strip().casefold()
        known_keys = {name.casefold() for name in (*self.KEY_NAMES, *self.KEY_LABELS)}
        has_header = title in available or title in known_keys
        key = None
        if ordered:
            if selected_key or title in known_keys:
                raise QgsProcessingException("按 FID 顺序填写时，请只粘贴业务字段并清空匹配编号选项。")
            headers = first
            rows = rows[1:]
        elif has_header:
            key = selected_key or available.get(title)
            if not key and title in ("entityhandle", "entityhand"):
                key = available.get("entityhandle") or available.get("entityhand")
            if not key and title not in self.KEY_LABELS:
                raise QgsProcessingException(f"图层缺少表头指定的匹配字段 {first[0]}。请使用此图层的编号。")
            headers = first[1:]
            rows = rows[1:]
        elif len(first) == 3 and {"RingNumber", "Location"}.issubset(fields.names()):
            headers = ["RingNumber", "Location"]
        elif len(first) == 3 and layer_name.casefold() == "pit":
            headers = ["Remark", "Color"]
        elif len(first) == 3 and layer_name.casefold() in ("station", "river", "buildings"):
            headers = ["Color", "Remark"]
        elif len(first) == 2 and layer_name.casefold() == "annotation":
            headers = ["Remark"]
        elif len(first) == 2 and layer_name.casefold() in ("rails", "roads", "guide", "buildingoutline", "stationoutline"):
            headers = ["Color"]
        else:
            raise QgsProcessingException("请复制 Excel 表头，首列为匹配编号，后面为图层中要填写的字段。")

        key = key or selected_key
        columns = []
        for header in headers:
            label = header.strip()
            name = available.get(label.casefold()) or available.get(self.LABELS.get(label, "").casefold())
            if not name:
                raise QgsProcessingException(f"图层缺少字段「{label}」，请核对表头或先在拆分工具中重组字段。")
            if name == key or name.casefold() == "fid" or name in columns:
                raise QgsProcessingException(f"填写列重复或包含匹配编号字段 {name}。")
            columns.append(name)
        if not rows or not columns:
            raise QgsProcessingException("请同时复制编号、至少一列要填写的字段和数据行。")
        return key, columns, rows

    def output_fields(self, source_fields, originals, columns):
        fields = QgsFields()
        for index, field in enumerate(source_fields):
            # GeoJSON may expose entirely null numeric properties as text.
            if (field.name() in ("LineWidth", "Opacity") and field.name() in columns
                    and field.type() == QMetaType.Type.QString
                    and all(QgsVariantUtils.isNull(f[index]) for f in originals)):
                field.setType(QMetaType.Type.Double)
                field.setTypeName("double")
            if (field.name() in self.TEXT_FIELDS and field.type() == QMetaType.Type.QString and not field.length()
                    and all(QgsVariantUtils.isNull(f[index]) or len(str(f[index])) <= 50 for f in originals)):
                field.setLength(50)
            fields.append(field)
        return fields

    def parse_value(self, cell, field, line):
        name = field.name()
        try:
            if name in ("Opacity", "LineWidth"):
                number = float(cell)
                if name == "LineWidth" and not 0 <= number <= 1e9:
                    raise QgsProcessingException(f"第 {line} 行的线宽应为 0 至 1000000000 之间的数值。")
                if not math.isfinite(number) or name == "Opacity" and not 0 <= number <= 1:
                    raise ValueError()
            if name in self.TEXT_FIELDS and len(cell) > 50:
                raise QgsProcessingException(f"第 {line} 行的 {name} 超过 50 个字符。")
            return field.convertCompatible(cell)
        except (ValueError, OverflowError) as error:
            rule = "应填写 0 至 1 之间的数值" if name == "Opacity" else "与字段类型或长度不符"
            raise QgsProcessingException(f"第 {line} 行的 {name} {rule}。") from error

    def match_ids(self, originals, names, key, rows):
        identifiers = [row[0].strip() for _, row in rows]
        if any(not item for item in identifiers) or len(set(identifiers)) != len(identifiers):
            raise QgsProcessingException("清单匹配编号有空值或重复值。")
        candidates = [key] if key else [name for name in self.KEY_NAMES if name in names]
        matches = None
        for candidate in candidates:
            if candidate not in names:
                continue
            by_id = {}
            for index, feature in enumerate(originals):
                value = self.key_value(feature[candidate])
                if not value or value in by_id:
                    break
                by_id[value] = index
            else:
                if all(identifier in by_id for identifier in identifiers):
                    indices = [by_id[identifier] for identifier in identifiers]
                    if matches is not None and matches != indices:
                        raise QgsProcessingException("清单可匹配多个编号字段，请在表头或高级参数中指定字段。")
                    matches = indices
        if matches is None:
            raise QgsProcessingException("在所选图层中找不到唯一的对应编号，请核对匹配字段、空值和重复值。")
        return matches

    def ordered_indices(self, originals, fields, count, first):
        if "FID" not in fields.names():
            raise QgsProcessingException("顺序粘贴需要拆分工具已排好的 FID。")
        by_number = {}
        for index, feature in enumerate(originals):
            text = self.key_value(feature["FID"])
            if not text.isascii() or not text.isdigit() or int(text) in by_number:
                raise QgsProcessingException("顺序粘贴需要唯一的非负整数 FID，请核对图层。")
            by_number[int(text)] = index
        if first is None:
            if count != len(by_number):
                raise QgsProcessingException(f"图层有 {len(by_number)} 个要素，清单有 {count} 行。"
                                             "如只填一个连续区段，请指定起始 FID。")
            first = min(by_number)
        ids = range(first, first + count)
        missing = next((number for number in ids if number not in by_number), None)
        if missing is not None:
            raise QgsProcessingException(f"图层中缺少连续 FID {missing}，请核对区段和行数。")
        return [by_number[number] for number in ids]

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, "INPUT", context)
        if source is None:
            raise QgsProcessingException("请选择要填写的图层。")
        source_fields = source.fields()
        ordered = self.parameterAsBool(parameters, "ORDERED", context)
        input_layer = self.parameterAsVectorLayer(parameters, "INPUT", context)
        edit_input = self.parameterAsBool(parameters, "EDIT_INPUT", context)
        if edit_input and (input_layer is None or context.project() is None
                           or context.project().mapLayer(input_layer.id()) is None):
            raise QgsProcessingException("请选择工程中已加载的图层，或勾选「另存为新图层」。")
        ranges = self.section_ranges(input_layer)
        if ordered and not ranges:
            raise QgsProcessingException(self.UNORDERED_LAYER)
        key, columns, rows = self.read_table(
            self.parameterAsString(parameters, "PASTE", context), source_fields,
            self.parameterAsString(parameters, "KEY", context), Path(source.sourceName()).stem, ordered,
        )
        originals = []
        for feature in source.getFeatures():
            if feedback.isCanceled():
                return {}
            originals.append(feature)
        has_first = parameters.get("FIRST_FID") is not None and str(parameters["FIRST_FID"]).strip() != ""
        if ordered:
            first = self.parameterAsInt(parameters, "FIRST_FID", context) if has_first else None
            section = self.parameterAsInt(parameters, "SECTION", context) if parameters.get("SECTION") else None
            first = self.section_start(ranges or [], len(rows), first, section)
            matched = self.ordered_indices(originals, source_fields, len(rows), first)
            begin = int(originals[matched[0]]["FID"])
            end = begin + len(matched) - 1
            target = next((r for r in ranges if r["first"] <= begin and end <= r["last"]), None)
            if target is None:
                raise QgsProcessingException("粘贴范围超出已记录的区段，请核对 FID。")
            if target.get("needs_review") is not False and not self.parameterAsBool(parameters, "REVIEWED", context):
                raise QgsProcessingException("该区段点序待核。请核对地图上的首末点和走向，再勾选「已核对本区段点序」。")
        else:
            if has_first:
                raise QgsProcessingException("指定起始 FID 时，请勾选“按连续 FID 粘贴”。")
            matched = self.match_ids(originals, source_fields.names(), key, rows)
        fields = self.output_fields(source_fields, originals, columns)
        indices = [fields.indexFromName(name) for name in columns]
        updates = {}
        color_idx = fields.indexFromName("Color")
        border_idx = fields.indexFromName("BorderColor")
        sync_stroke = QgsWkbTypes.geometryType(source.wkbType()) == Qgis.GeometryType.Line
        for (line, row), index in zip(rows, matched):
            if feedback.isCanceled():
                return {}
            cells = row if ordered else row[1:]
            if len(cells) != len(columns):
                raise QgsProcessingException(f"第 {line} 行列数与表头不符。")
            changes = {column: self.parse_value(cell, fields.at(column), line)
                       for column, cell in zip(indices, cells) if cell.strip()}
            if sync_stroke and color_idx in changes and border_idx >= 0 and border_idx not in changes:
                previous = self.key_value(originals[index][border_idx])
                if previous:
                    stroke = str(changes[color_idx]).strip()
                    if re.fullmatch(r"#[0-9A-Fa-f]{8}", previous):
                        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", stroke):
                            raise QgsProcessingException(f"第 {line} 行请用 #RRGGBB 色号，以保留线条透明度。")
                        stroke += previous[-2:]
                    changes[border_idx] = stroke
            if changes:
                updates[index] = changes
        if not updates:
            raise QgsProcessingException("粘贴的数据中没有要填写的值。")

        if edit_input:
            for column in {column for changes in updates.values() for column in changes}:
                if source_fields.fieldOrigin(column) not in (Qgis.FieldOrigin.Provider, Qgis.FieldOrigin.Edit):
                    raise QgsProcessingException(f"字段 {source_fields.at(column).name()} 无法在本图层直接编辑。")
                if source_fields.at(column).type() != fields.at(column).type():
                    raise QgsProcessingException(
                        f"{fields.at(column).name()} 在原图层中是文本字段，请勾选「另存为新图层」以保存数值。"
                    )
            if input_layer.isEditCommandActive():
                raise QgsProcessingException("请先结束图层当前的编辑操作，再运行填充。")
            already_editing = input_layer.isEditable()
            if not already_editing and not input_layer.startEditing():
                raise QgsProcessingException("图层无法开启编辑，可勾选「另存为新图层」。")
            input_layer.beginEditCommand("布点图字段填充")
            try:
                for index, changes in updates.items():
                    if feedback.isCanceled():
                        raise InterruptedError()
                    if not input_layer.changeAttributeValues(originals[index].id(), changes, skipDefaultValues=True):
                        raise QgsProcessingException(f"更新要素 {originals[index].id()} 失败。")
                input_layer.endEditCommand()
            except Exception as error:
                input_layer.destroyEditCommand()
                if not already_editing:
                    input_layer.rollBack()
                if isinstance(error, InterruptedError):
                    return {}
                raise
            input_layer.triggerRepaint()
            feedback.pushInfo(f"已填写 {len(updates)} 个要素。核对后请保存图层编辑。")
            return {"OUTPUT": input_layer.id()}

        if ordered:
            for row_index in sorted({0, len(rows) // 2, len(rows) - 1}):
                feature = originals[matched[row_index]]
                number = feature["FID"] if "FID" in fields.names() else feature.id()
                line, values = rows[row_index]
                description = "，".join(f"{field}={value}" for field, value in zip(columns, values) if value.strip())
                feedback.pushInfo(f"沿线第 {row_index + 1} 点：要素编号 {number}，清单第 {line} 行，{description}")

        destination = QgsProcessingParameters.parameterAsOutputLayer(
            self.parameterDefinition("OUTPUT"), parameters.get("OUTPUT"), context, testOnly=True
        )
        path = Path(destination.split("|", 1)[0])
        if input_layer and path.is_file() and path.resolve() == Path(input_layer.source().split("|", 1)[0]).resolve():
            raise QgsProcessingException("请给填充结果选择另一个文件名，以保留当前打开的输入图层。")
        layer_options = {}
        if path.suffix.lower() == ".gpkg" and "FID" in fields.names():
            layer_options["FID"] = "FID" if fields.field("FID").isNumeric() else "ogr_fid"
        if ranges is not None and path.suffix.lower() == ".geojson":
            layer_options["NATIVE_DATA"] = json.dumps({self.SECTION_RANGES: ranges}, separators=(",", ":"))
            layer_options["NATIVE_MEDIA_TYPE"] = "application/geo+json"
        sink, output = self.parameterAsSink(
            parameters, "OUTPUT", context, fields, source.wkbType(), source.sourceCrs(),
            layerOptions=[f"{name}={value}" for name, value in layer_options.items()],
        )
        if sink is None:
            raise QgsProcessingException("无法创建填充结果。")
        features = []
        for index, original in enumerate(originals):
            feature = QgsFeature(fields)
            feature.setGeometry(original.geometry())
            attributes = original.attributes()
            for column, value in updates.get(index, {}).items():
                attributes[column] = value
            feature.setAttributes(attributes)
            features.append(feature)
        if not sink.addFeatures(features, QgsFeatureSink.Flag.RollBackOnErrors):
            raise QgsProcessingException(f"写入图层失败。{sink.lastError()}")
        sink.finalize()
        if sink.lastError():
            raise QgsProcessingException(f"保存图层失败。{sink.lastError()}")
        if ranges is not None and (result_layer := context.temporaryLayerStore().mapLayer(output)) is not None:
            result_layer.setCustomProperty(self.SECTION_RANGES, ranges)
        if ranges and len(ranges) > 1 and path.suffix and path.suffix.lower() != ".geojson":
            feedback.pushWarning("如需重新打开文件继续按区段填充，请将结果保存为 GeoJSON。")
        method = "已排好的 FID 顺序" if ordered else "唯一编号"
        feedback.pushInfo(f"已按{method}填写 {len(updates)} 个要素。结果共 {len(originals)} 个要素。")
        return {"OUTPUT": output}


class FillPanel(ParametersPanel):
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
        first = self.parameter_wrappers["FIRST_FID"]
        label, field = first.wrappedLabel(), first.wrappedWidget()
        label.setText(first.parameterDefinition().description())
        label.setWordWrap(False)
        container = field.parentWidget()
        layout = container.layout()
        self.first_fid_row = QWidget(container)
        row = QHBoxLayout(self.first_fid_row)
        row.setContentsMargins(0, 0, 0, 0)
        layout.insertWidget(layout.indexOf(label), self.first_fid_row)
        for widget in (label, field):
            layout.removeWidget(widget)
            row.addWidget(widget)
        row.addStretch()

        self.section_row = QWidget(container)
        row = QHBoxLayout(self.section_row)
        row.setContentsMargins(0, 0, 0, 0)
        self.sections = QComboBox(self.section_row)
        self.sections.setAccessibleName("区段")
        self.sections.setToolTip("选中区段后，起点闪绿色，终点闪橙色。")
        row.addWidget(QLabel("区段", self.section_row))
        row.addWidget(self.sections)
        row.addStretch()
        layout.insertWidget(layout.indexOf(self.first_fid_row), self.section_row)
        self.reviewed = QCheckBox("已核对本区段点序", container)
        layout.insertWidget(layout.indexOf(self.section_row) + 1, self.reviewed)
        self.section_error = ""

        output = self.parameter_wrappers["OUTPUT"]
        output_field = output.wrappedWidget()
        output_label = output.wrappedLabel()
        output_layout = output_field.parentWidget().layout()
        self.save_copy = QCheckBox("另存为新图层", output_field.parentWidget())
        output_layout.insertWidget(output_layout.indexOf(output_label), self.save_copy)
        for widget in (output_label, output_field):
            self.save_copy.toggled.connect(widget.setVisible)
            widget.hide()

        key = self.parameter_wrappers["KEY"]
        field, label = key.wrappedWidget(), key.wrappedLabel()
        native_group = field.parentWidget()
        advanced_layout = native_group.parentWidget().layout()
        self.advanced = QGroupBox("高级参数", native_group.parentWidget())
        advanced_layout.insertWidget(advanced_layout.indexOf(native_group), self.advanced)
        form = QFormLayout(self.advanced)
        label.setText("匹配编号字段（可选）")
        for widget in (label, field):
            native_group.layout().removeWidget(widget)
        form.addRow(label, field)
        native_group.hide()

        paste = self.parameter_wrappers["PASTE"]
        self.editor = paste.wrappedWidget()
        heading = paste.wrappedLabel()
        row = QHBoxLayout()
        layout.insertLayout(layout.indexOf(heading), row)
        layout.removeWidget(heading)
        row.addWidget(heading)
        row.addStretch()
        self.export_button = QPushButton("导出属性表到 Excel")
        self.export_button.setAutoDefault(False)
        self.export_button.setToolTip("导出当前输入范围的已有属性，可在 Excel 补充后按编号回填。")
        row.addWidget(self.export_button)
        self.message_bar = parent.messageBar()
        self.export_button.clicked.connect(self.export_attributes)
        self.editor.setAccessibleName("Excel 表头和数据")
        self.editor.setTabChangesFocus(True)
        self.editor.setTabStopDistance(self.editor.fontMetrics().horizontalAdvance("RingNumber") + 18)
        line_height = self.editor.fontMetrics().lineSpacing()
        self.editor.setMinimumHeight(line_height * 4 + 8)
        self.editor.setMaximumHeight(line_height * 7 + 8)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.insertWidget(layout.indexOf(self.editor) + 1, self.status)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(120)
        self.timer.timeout.connect(self.update_status)
        self.editor.textChanged.connect(self.timer.start)
        self.parameter_wrappers["ORDERED"].widgetValueHasChanged.connect(self.update_mode)
        self.parameter_wrappers["FIRST_FID"].widgetValueHasChanged.connect(self.update_status)
        self.parameter_wrappers["INPUT"].widgetValueHasChanged.connect(self.update_mode)
        self.parameter_wrappers["KEY"].widgetValueHasChanged.connect(self.update_example)
        self.sections.currentIndexChanged.connect(self.select_section)
        self.update_mode()

    def export_attributes(self):
        alg = self.algorithm()
        context = self.processing_context
        params = {"INPUT": self.parameter_wrappers["INPUT"].parameterValue()}
        source = alg.parameterAsSource(params, "INPUT", context)
        if source is None:
            self.message_bar.pushWarning("", "请先选择要导出属性的图层。")
            return
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", source.sourceName()).strip() or "图层"
        directory = Path(context.project().homePath() or Path.home())
        picker = QFileDialog(self, "导出属性表到 Excel", str(directory), "Excel 工作簿 (*.xlsx)")
        picker.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        picker.setDefaultSuffix("xlsx")
        picker.selectFile(f"{name}_属性表.xlsx")
        if not picker.exec():
            return
        path = Path(picker.selectedFiles()[0])
        try:
            if path.suffix.lower() != ".xlsx":
                raise ValueError("请使用 .xlsx 文件名。")
            if any(Path(layer.source().split("|", 1)[0]).resolve() == path.resolve()
                   for layer in context.project().mapLayers().values() if layer.providerType() == "ogr"):
                raise ValueError("该文件已作为工程图层打开，请选择其他文件名。")
            names = source.fields().names()
            if not names:
                raise ValueError("图层没有可导出的属性字段。")
            key = self.parameter_wrappers["KEY"].parameterValue() if not self.parameter_wrappers["ORDERED"].parameterValue() else None
            if key not in names:
                key = next((k for k in alg.KEY_NAMES if k in names), None)
            request = QgsFeatureRequest().setFlags(Qgis.FeatureRequestFlag.NoGeometry)
            columns = list(range(len(names)))
            if key:
                request.addOrderBy(QgsExpression.quotedColumnRef(key))
                index = names.index(key)
                columns.remove(index)
                columns.insert(0, index)
            table = source.materialize(request)
            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = "XLSX"
            options.layerName = "属性表"
            options.overrideGeometryType = Qgis.WkbType.NoGeometry
            options.attributes = columns
            with TemporaryDirectory(dir=path.parent) as staging:
                staged = Path(staging) / "属性表.xlsx"
                error, details, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(
                    table, str(staged), context.transformContext(), options)
                if error != QgsVectorFileWriter.WriterError.NoError:
                    raise ValueError(details or "无法写入 Excel 工作簿。")
                staged.replace(path)
        except (OSError, RuntimeError, ValueError) as error:
            self.message_bar.pushWarning("", f"属性表导出失败。{error}")
            return
        self.message_bar.pushSuccess("", f"已导出 {table.featureCount()} 行到 {path.name}")

    def update_mode(self):
        ordered = self.parameter_wrappers["ORDERED"].parameterValue()
        ranges = []
        self.section_error = ""
        self.section_layer = None
        self.section_ends = {}
        self.single_section = None
        if ordered:
            value = self.parameter_wrappers["INPUT"].parameterValue()
            layer = self.algorithm().parameterAsVectorLayer({"INPUT": value}, "INPUT", self.processing_context)
            try:
                metadata = FillPlotLayerAttributes.section_ranges(layer)
            except QgsProcessingException as error:
                self.section_error = str(error)
            else:
                if not metadata:
                    self.section_error = FillPlotLayerAttributes.UNORDERED_LAYER
                ranges = metadata or []
                self.section_layer = layer
        multiple = len(ranges) > 1
        names = {item["section"]: set() for item in ranges}
        if ranges and "FID" in layer.fields().names():
            starts = [item["first"] for item in ranges]
            req = QgsFeatureRequest().setFlags(Qgis.FeatureRequestFlag.NoGeometry)
            req.setSubsetOfAttributes(["FID", "Location"], layer.fields())
            has_location = "Location" in layer.fields().names()
            for feature in layer.getFeatures(req):
                raw = FillPlotLayerAttributes.key_value(feature["FID"])
                if not raw.isascii() or not raw.isdigit():
                    continue
                fid = int(raw)
                i = bisect_right(starts, fid) - 1
                if i < 0 or fid > ranges[i]["last"]:
                    continue
                item = ranges[i]
                if fid in (item["first"], item["last"]):
                    self.section_ends.setdefault(item["section"], {})[fid] = feature.id()
                location = FillPlotLayerAttributes.key_value(feature["Location"]) if has_location else ""
                if location:
                    names[item["section"]].add(location)
        with QSignalBlocker(self.sections):
            self.sections.clear()
            if multiple:
                self.sections.addItem("请选择区段")
            for item in ranges:
                number, first, last = item["section"], item["first"], item["last"]
                locations = names[number]
                label = next(iter(locations)) if len(locations) == 1 else "多个位置" if locations else ""
                pending = " · 待核" if item.get("needs_review") is not False else ""
                self.sections.addItem(f"{number} {label}（{last - first + 1} 个点，FID {first}–{last}）{pending}", item)
        self.single_section = ranges[0] if len(ranges) == 1 else None
        self.section_row.setVisible(bool(ranges))
        self.select_section()
        self.first_fid_row.setVisible(ordered and not multiple and not self.section_error)
        self.advanced.setVisible(not ordered)
        self.update_example()
        self.update_status()

    def select_section(self):
        item = self.sections.currentData()
        self.reviewed.setChecked(False)
        self.reviewed.setVisible(bool(item and item.get("needs_review") is not False))
        if item and iface is not None and self.section_layer is not None:
            ends = self.section_ends.get(item["section"], {})
            colors = {item["last"]: "#D55E00", item["first"]: "#00865B"}
            for fid, color in colors.items():
                if fid in ends:
                    fade = QColor(color)
                    fade.setAlpha(0)
                    iface.mapCanvas().flashFeatureIds(self.section_layer, [ends[fid]], QColor(color), fade)
        self.update_status()

    def update_example(self):
        ordered = self.parameter_wrappers["ORDERED"].parameterValue()
        input_value = self.parameter_wrappers["INPUT"].parameterValue()
        layer = self.algorithm().parameterAsSource({"INPUT": input_value}, "INPUT", self.processing_context)
        self.export_button.setEnabled(layer is not None)
        names = layer.fields().names() if layer else []
        key = self.parameter_wrappers["KEY"].parameterValue() or next(
            (name for name in FillPlotLayerAttributes.KEY_NAMES if name in names), "FID"
        )
        if "RingNumber" in names or not names:
            examples = [("RingNumber", "0018"), ("Location", "上行")]
        else:
            examples = [("Remark", "施工一区"), ("Color", "#F6A54C")]
        pairs = [(name, value) for name, value in examples if (not names or name in names) and name != key]
        if not ordered:
            pairs.insert(0, (key, "4E67" if key in ("EntityHandle", "EntityHand") else "1"))
        hint = "粘贴表头和业务数据" if ordered else "粘贴表头和数据，首列为匹配编号"
        if any(name != key for name, _ in pairs):
            hint += "\n" + "\t".join(name for name, _ in pairs) + "\n" + "\t".join(value for _, value in pairs)
        self.editor.setPlaceholderText(hint)

    def update_status(self):
        if self.section_error:
            self.status.setText(self.section_error)
            self.status.show()
            return
        raw = self.editor.toPlainText().strip("\r\n")
        if not raw:
            self.status.hide()
            return
        ordered = self.parameter_wrappers["ORDERED"].parameterValue()
        try:
            reader = csv.reader(StringIO(raw), delimiter="\t", strict=True)
            next(reader)
            count = sum(1 for row in reader if any(cell.strip() for cell in row))
        except (csv.Error, StopIteration):
            self.status.setText("请核对 Excel 的表头和列。")
            self.status.show()
            return
        if not ordered:
            # Legacy lists can be pasted without a header; count all nonempty rows.
            self.status.setText(f"已粘贴 {count + 1} 行")
        elif self.sections.count() and self.single_section is None:
            section = self.sections.currentData()
            if section is None:
                self.status.setText("请选择本次要填的区段。")
            else:
                number, first, last = section["section"], section["first"], section["last"]
                try:
                    FillPlotLayerAttributes.section_start([section], count, None, number)
                except QgsProcessingException as error:
                    self.status.setText(str(error))
                else:
                    self.status.setText(f"{count} 行数据，预计填写区段 {number} 的 FID {first} 至 {last}")
        else:
            first = self.parameter_wrappers["FIRST_FID"].parameterValue()
            if first is not None and count:
                self.status.setText(f"{count} 行数据，预计填写 FID {int(first)} 至 {int(first) + count - 1}")
            else:
                self.status.setText(f"{count} 行数据，按全层 FID 顺序填写")
        self.status.show()

    def setParameters(self, parameters):
        super().setParameters(parameters)
        if "EDIT_INPUT" in parameters:
            self.save_copy.setChecked(not self.algorithm().parameterAsBool(parameters, "EDIT_INPUT", self.processing_context))
        elif parameters.get("OUTPUT"):
            self.save_copy.setChecked(True)
        section = str(parameters.get("SECTION", ""))
        if section:
            for index in range(1, self.sections.count()):
                if str(self.sections.itemData(index)["section"]) == section:
                    self.sections.setCurrentIndex(index)
                    break

    def createProcessingParameters(self, *args, **kwargs):
        return self.panel_parameters(super().createProcessingParameters(*args, **kwargs))

    def createAndValidateParameters(self, flags):
        values, errors = super().createAndValidateParameters(flags)
        return self.panel_parameters(values), errors

    def panel_parameters(self, values):
        if hasattr(self, "save_copy"):
            values["EDIT_INPUT"] = not self.save_copy.isChecked()
            if values["EDIT_INPUT"]:
                values.pop("OUTPUT", None)
        if "ORDERED" not in self.parameter_wrappers:
            return values
        if self.parameter_wrappers["ORDERED"].parameterValue():
            values.pop("KEY", None)
            if hasattr(self, "reviewed"):
                values["REVIEWED"] = self.reviewed.isChecked()
            if hasattr(self, "sections") and self.sections.count() and self.single_section is None:
                values.pop("FIRST_FID", None)
                selected = self.sections.currentData()
                if selected is None:
                    values.pop("SECTION", None)
                else:
                    values["SECTION"] = selected["section"]
        else:
            values.pop("FIRST_FID", None)
            values.pop("SECTION", None)
        return values


class FillDialog(AlgorithmWidget):
    def __init__(self, algorithm, parent=None):
        super().__init__(algorithm, parent=parent)
        self.buttonBox().button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.host = parent
        self.algorithmFinished.connect(self.report_result)

    def report_result(self, successful, result):
        if self.feedback.isCanceled():
            return
        bar = iface.messageBar() if iface is not None else self.messageBar()
        text = "填充成功" if successful else "填充失败"
        level = Qgis.MessageLevel.Success if successful else Qgis.MessageLevel.Warning
        bar.pushMessage("", text, level=level, duration=5)

    def createParametersPanel(self, inPlaceMode, activeLayer, messageBar):
        return self.getParametersPanel(self.algorithm(), self)

    def getParametersPanel(self, algorithm, parent):
        return FillPanel(parent, algorithm)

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
        extra_height = scroll.verticalScrollBar().maximum() if scroll and window.isVisible() else 0
        window.resize(
            min(max(window.width(), 720), available.width() - 24),
            min(max(window.height() + extra_height, 680), available.height() - 48),
        )
        if window.isVisible():
            frame = window.frameGeometry()
            frame.moveCenter(available.center())
            window.move(frame.topLeft())
