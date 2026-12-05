import hashlib
import json
import math
import re

from processing.gui.algorithm_widget import AlgorithmWidget
from qgis.core import (
    QgsProject,
    Qgis, QgsFeatureRequest, QgsField, QgsFillSymbol, QgsLineSymbol, QgsProcessingAlgorithm,
    QgsProcessingException, QgsProcessingParameterString, QgsProcessingParameterVectorLayer,
    QgsProperty, QgsSimpleLineSymbolLayer, QgsSingleSymbolRenderer, QgsSymbolLayer, QgsVariantUtils,
)
from qgis.gui import QgsColorDialog
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QMetaType, QSignalBlocker, QTimer, Qt
from qgis.PyQt.QtGui import QColor, QIcon, QPixmap, QUndoCommand
from qgis.PyQt.QtWidgets import (
    QDialog, QDialogButtonBox, QDoubleSpinBox, QHeaderView, QLabel, QStyledItemDelegate,
    QComboBox, QGridLayout, QHBoxLayout, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QStyle, QStyleOptionViewItem, QToolButton, QVBoxLayout,
)
if Qgis.QGIS_VERSION_INT >= 40400:
    from qgis.gui import QgsProcessingParametersWidget as ParametersPanel
else:
    from processing.gui.ParametersPanel import ParametersPanel

from qgis.utils import iface


def attr(feature, key):
    value = feature[key] if key in feature.fields().names() else None
    if QgsVariantUtils.isNull(value):
        return None
    return value.name() if isinstance(value, QColor) else value


def read_rgb(value):
    # Web CSS uses RRGGBBAA. Qt uses AARRGGBB for eight-digit colors.
    text = str(value).strip()
    if re.fullmatch(r"#[0-9a-fA-F]{8}", text):
        text = "#" + text[-2:] + text[1:7]
    color = QColor(text)
    if not color.isValid():
        raise ValueError(f"无法识别颜色 {value}。请使用 #RRGGBB 色号。")
    return color


def number(value, minimum, maximum, label):
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{label}需要填写数值。") from None
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f"{label}超出可用范围。")
    return result


def optional_style_fields(layer):
    names = layer.fields().names()
    width = next((name for name in ("LineWidth", "BorderWidth") if name in names), None)
    # On the platform Opacity controls polygon fill; line alpha belongs to its stroke color.
    fill_opacity = layer.geometryType() == Qgis.GeometryType.Polygon and "Opacity" in names
    return width, fill_opacity


def layer_rows(layer):
    polygon = layer.geometryType() == Qgis.GeometryType.Polygon
    width_field, fill_opacity = optional_style_fields(layer)
    renderer = layer.renderer()
    fallback = renderer.symbol().color().name() if isinstance(renderer, QgsSingleSymbolRenderer) else (
        "#EEEEEE" if polygon else "#333333")
    rows = []
    signature = hashlib.sha256(json.dumps(layer.fields().names()).encode())
    request = QgsFeatureRequest().setFlags(Qgis.FeatureRequestFlag.NoGeometry)
    request.setSubsetOfAttributes(["FID", "Remark", "Color", "Opacity", "LineWidth", "BorderWidth", "BorderColor"],
                                  layer.fields())
    for f in layer.getFeatures(request):
        fid = f.id()
        fill, stroke, width, border_width, opacity = (attr(f, k) for k in
                                                     ("Color", "BorderColor", "LineWidth", "BorderWidth", "Opacity"))
        signature.update(json.dumps([fid, attr(f, "FID"), fill, stroke, width, border_width, opacity, attr(f, "Remark")],
                                    default=str).encode())
        try:
            color = read_rgb((stroke if not polygon else None) or fill or fallback)
            if polygon and stroke:
                read_rgb(stroke)
            if fill_opacity:
                opacity = 100 * number(opacity if opacity is not None else 0.9, 0, 1, "面不透明度")
            else:
                opacity = None
        except ValueError as error:
            raise QgsProcessingException(f"要素 {fid}：{error}") from error
        width = width if width is not None else border_width
        if width_field:
            try:
                width = number(width if width is not None else 1, 0, 1e9, "宽度")
            except ValueError:
                # Keep the source value visible until the user explicitly corrects it.
                width = str(width)
        code = attr(f, "FID")
        rows.append((fid, code if code is not None else fid, str(attr(f, "Remark") or ""),
                     color.name().upper(), width, opacity))
    return rows, signature.hexdigest()


def platform_renderer(layer, polygon):
    # The platform's Leaflet stroke is 90% opaque, independently of polygon fill.
    symbol = QgsFillSymbol.createSimple({}) if polygon else QgsLineSymbol.createSimple({})
    symbol.setOutputUnit(Qgis.RenderUnit.Pixels)
    part = symbol.symbolLayer(0)
    prop = QgsSymbolLayer.Property
    width_field, fill_opacity = optional_style_fields(layer)
    border = """nullif(trim(attribute(@feature, 'BorderColor')), '')"""
    default_stroke = "'#333333'" if polygon else '"Color"'
    stroke = f"coalesce({border}, {default_stroke})"
    qt_color = "if(regexp_match(@css, '^#[0-9A-Fa-f]{8}$'), '#' || right(@css,2) || substr(@css,2,6), @css)"
    stroke_expr = (f"with_variable('css', {stroke}, with_variable('c', {qt_color}, "
                   "set_color_part(@c, 'alpha', round(color_part(@c,'alpha') * 0.9))))")
    if polygon:
        opacity = """coalesce(to_real("Opacity"), 0.9)""" if fill_opacity else "0.9"
        part.setDataDefinedProperty(prop.FillColor, QgsProperty.fromExpression(
            f"""set_color_part("Color", 'alpha', round(255 * {opacity}))"""))
        part.setStrokeStyle(Qt.PenStyle.NoPen)
        part = QgsSimpleLineSymbolLayer()
        symbol.appendSymbolLayer(part)
    part.setOutputUnit(Qgis.RenderUnit.Pixels)
    part.setPenJoinStyle(Qt.PenJoinStyle.RoundJoin)
    part.setPenCapStyle(Qt.PenCapStyle.RoundCap)
    part.setDataDefinedProperty(prop.StrokeColor, QgsProperty.fromExpression(stroke_expr))
    part.setWidth(1)
    enabled = "true"
    if width_field:
        widths = [f'to_real("{name}")' for name in ("LineWidth", "BorderWidth") if name in layer.fields().names()]
        width = f"coalesce({', '.join(widths)}, 1)"
        part.setDataDefinedProperty(prop.StrokeWidth, QgsProperty.fromExpression(width))
        enabled = f"{width} > 0"
    if "LineType" in layer.fields().names():
        has_type = """coalesce(trim(to_string("LineType")), '') <> ''"""
        dashed = part.clone()
        dashed.setUseCustomDashPattern(True)
        dashed.setCustomDashVector([5.0, 3.0])
        dashed.setCustomDashPatternUnit(Qgis.RenderUnit.Pixels)
        dashed.setDataDefinedProperty(prop.LayerEnabled, QgsProperty.fromExpression(f"{enabled} AND ({has_type})"))
        symbol.appendSymbolLayer(dashed)
        enabled += f" AND NOT ({has_type})"
    part.setDataDefinedProperty(prop.LayerEnabled, QgsProperty.fromExpression(enabled))
    return QgsSingleSymbolRenderer(symbol)


class ApplyRenderer(QUndoCommand):
    def __init__(self, layer, renderer):
        super().__init__("应用布点图显示样式")
        self.layer = layer
        self.before = layer.renderer().clone()
        self.before_opacity = layer.opacity()
        self.after = renderer

    def redo(self):
        self.layer.setRenderer(self.after.clone())
        self.layer.setOpacity(1)
        self.layer.triggerRepaint()

    def undo(self):
        self.layer.setRenderer(self.before.clone())
        self.layer.setOpacity(self.before_opacity)
        self.layer.triggerRepaint()


class PlotFeatureStyles(QgsProcessingAlgorithm):
    def name(self):
        return "configure_plot_feature_styles"

    def displayName(self):
        return "03 布点图：图层要素样式配置"

    def createInstance(self):
        return PlotFeatureStyles()

    def flags(self):
        return super().flags() | Qgis.ProcessingAlgorithmFlag.NoThreading

    def createCustomParametersWidget(self, parent=None):
        dialog = StyleDialog(self, parent=parent)
        if __package__:
            from .ui import prepare_parameter_panel

            prepare_parameter_panel(dialog.mainWidget())
        return dialog

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterVectorLayer("INPUT", "图层", [
            Qgis.ProcessingSourceType.VectorLine, Qgis.ProcessingSourceType.VectorPolygon]))
        styles = QgsProcessingParameterString("STYLES", "图层要素样式", optional=True)
        styles.setFlags(styles.flags() | Qgis.ProcessingParameterFlag.Hidden)
        self.addParameter(styles)

    def processAlgorithm(self, parameters, context, feedback):
        layer = self.parameterAsVectorLayer(parameters, "INPUT", context)
        if layer is None or context.project() is None or context.project().mapLayer(layer.id()) is None:
            raise QgsProcessingException("请选择当前工程中的线或面图层。")
        polygon = layer.geometryType() == Qgis.GeometryType.Polygon
        if not polygon and layer.geometryType() != Qgis.GeometryType.Line:
            raise QgsProcessingException("请选择线或面图层。")
        rows, revision = layer_rows(layer)
        if not rows:
            raise QgsProcessingException("图层中没有可配置的要素。")
        try:
            payload = json.loads(self.parameterAsString(parameters, "STYLES", context) or "{}")
            if not isinstance(payload, dict) or payload.get("revision") != revision or payload.get("layer") != layer.id():
                raise ValueError("图层或属性已变化，请重新打开 03 核对样式。")
            changes = {int(k): v for k, v in payload["changes"].items()}
            remarks = {int(k): v for k, v in payload.get("remarks", {}).items()}
            if (changes.keys() | remarks.keys()) - {r[0] for r in rows}:
                raise ValueError("有要素已移除，请重新打开 03。")
            remark_field = layer.fields().indexFromName("Remark")
            length = layer.fields().at(remark_field).length() if remark_field >= 0 else 0
            limit = min(length, 50) if length > 0 else 50
            if any(not isinstance(v, str) or len(v) > limit for v in remarks.values()):
                raise ValueError(f"每条备注最多可填写 {limit} 个字符。")
            apply_styles = bool(changes) or not remarks
            values = {}
            width_field, fill_opacity = optional_style_fields(layer)
            has_stroke = not polygon and "BorderColor" in layer.fields().names()
            for fid, code, _, color, width, opacity in rows:
                if not apply_styles:
                    continue
                color, width, opacity = changes.get(fid, (color, width, opacity))
                rgb = read_rgb(color)
                if rgb.alpha() != 255:
                    raise ValueError("请在不透明度列设置百分比。")
                record = {"Color": rgb.name().upper()}
                if width_field:
                    record[width_field] = number(width, 0, 1e9, f"编号 {code} 的宽度")
                if fill_opacity:
                    record["Opacity"] = number(opacity, 0, 100, "填充不透明度") / 100
                if has_stroke:
                    record["BorderColor"] = record["Color"]
                values[fid] = record
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise QgsProcessingException(str(error)) from error
        fields = layer.fields()
        names = list(next(iter(values.values()), {}))
        if remarks:
            names.append("Remark")
            for fid, remark in remarks.items():
                values.setdefault(fid, {})["Remark"] = remark or None
        for name in names:
            i = fields.indexFromName(name)
            if i < 0:
                continue
            field = fields.at(i)
            compatible = (field.type() == QMetaType.Type.QString if name in ("Color", "BorderColor", "Remark")
                          else field.isNumeric() or field.type() == QMetaType.Type.QString)
            if not compatible or fields.fieldOrigin(i) not in (Qgis.FieldOrigin.Provider, Qgis.FieldOrigin.Edit):
                raise QgsProcessingException(f"字段 {name} 的类型或来源不支持写入。")
        if layer.isEditCommandActive():
            raise QgsProcessingException("请先结束当前图层编辑操作。")
        editing = layer.isEditable()
        if not editing and not layer.startEditing():
            raise QgsProcessingException("该图层无法开启编辑。")
        layer.beginEditCommand("布点图图层要素样式配置")
        try:
            for name in names:
                if fields.indexFromName(name) < 0:
                    kind = QMetaType.Type.QString if name in ("Color", "BorderColor", "Remark") else QMetaType.Type.Double
                    if not layer.addAttribute(QgsField(name, kind)):
                        raise QgsProcessingException(f"无法创建字段 {name}。")
            current = layer.fields()
            request = QgsFeatureRequest().setFlags(Qgis.FeatureRequestFlag.NoGeometry)
            request.setSubsetOfAttributes(names, current)
            request.setFilterFids(list(values))
            for feature in layer.getFeatures(request):
                if feedback.isCanceled():
                    raise InterruptedError()
                updates = {}
                for name, value in values[feature.id()].items():
                    i = current.indexFromName(name)
                    field = current.at(i)
                    if not polygon and name in ("Color", "BorderColor"):
                        original = attr(feature, name)
                        if name == "BorderColor" and not original:
                            continue
                        if re.fullmatch(r"#[0-9a-fA-F]{8}", str(original).strip()):
                            value += original.strip()[-2:]
                    if field.isNumeric() and field.type() not in (QMetaType.Type.Double, QMetaType.Type.Float) and value != int(value):
                        raise QgsProcessingException(f"字段 {name} 是整数类型，无法保存小数 {value}。")
                    if field.type() == QMetaType.Type.QString and value is not None:
                        value = str(value)
                    if attr(feature, name) != value:
                        updates[i] = value
                if updates and not layer.changeAttributeValues(feature.id(), updates, skipDefaultValues=True):
                    raise QgsProcessingException(f"无法写入要素 {feature.id()} 的样式。")
            if apply_styles:
                # Qt owns the C++ command. Its Python wrapper must also survive for undo/redo.
                if not hasattr(layer, "_plot_renderer_commands"):
                    layer._plot_renderer_commands = []
                    layer.editingStopped.connect(layer._plot_renderer_commands.clear)
                command = ApplyRenderer(layer, platform_renderer(layer, polygon))
                layer._plot_renderer_commands.append(command)
                layer.undoStack().push(command)
            layer.endEditCommand()
        except Exception as error:
            layer.destroyEditCommand()
            if not editing:
                layer.rollBack()
            if isinstance(error, InterruptedError):
                return {}
            raise
        context.project().setDirty(True)
        if apply_styles:
            feedback.pushInfo(f"已应用 {len(rows)} 个要素的样式。")
        if remarks:
            feedback.pushInfo(f"已更新 {len(remarks)} 条备注。")
        feedback.pushInfo("核对后请保存图层编辑和工程。")
        return {}


class StyleNumbers(QStyledItemDelegate):
    def createEditor(self, parent, option, index):
        editor = QDoubleSpinBox(parent)
        editor.setDecimals(3)
        editor.setRange(0, 100 if index.column() == 4 else 1e9)
        editor.setSingleStep(5 if index.column() == 4 else 0.25)
        editor.setFrame(False)
        return editor

    def setEditorData(self, editor, index):
        try:
            editor.setValue(float(index.data(Qt.ItemDataRole.EditRole)))
        except (ValueError, TypeError):
            editor.setValue(0)

    def setModelData(self, editor, model, index):
        editor.interpretText()
        model.setData(index, editor.value(), Qt.ItemDataRole.EditRole)


class ColorCellDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        # Keep the swatch visible while its cell has keyboard focus or is selected.
        cell = QStyleOptionViewItem(option)
        cell.state &= ~QStyle.StateFlag.State_Selected
        super().paint(painter, cell, index)


class FeaturePalette(QDialog):
    FILL = ("#F6C693", "#80B5D5", "#BAA0CB", "#90BD9A", "#E59791", "#85C8C0",
            "#D9B668", "#97A3C6", "#C6CA87", "#D4A1BA", "#A0CFE5", "#B29B86")
    LINE = ("#254E76", "#B44935", "#488477", "#674C7A", "#986423", "#505B66",
            "#287DB1", "#A6476C", "#477339", "#856747", "#485C9A", "#252525")

    def __init__(self, parent, current, polygon, layer_colors):
        super().__init__(parent, Qt.WindowType.Popup)
        self.chosen = None
        self.more_colors = False
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("推荐色"))
        grid = QGridLayout()
        layout.addLayout(grid)
        palette = self.FILL if polygon else self.LINE
        for i, code in enumerate(palette):
            button = QToolButton()
            button.setFixedSize(32, 27)
            button.setToolTip(code)
            button.setAccessibleName(code)
            ink = "black" if QColor(code).lightnessF() > 0.55 else "white"
            button.setStyleSheet(f"QToolButton {{background: {code}; color: {ink}; border: 1px solid #888; "
                                 "border-radius: 3px;} QToolButton:focus {border: 2px solid palette(highlight);}")
            if code == current:
                button.setText("✓")
            button.clicked.connect(lambda checked=False, value=code: self.choose(value))
            grid.addWidget(button, i // 6, i % 6)
        extra = sorted(set(layer_colors) - set(palette))
        if extra:
            colors = QComboBox()
            colors.addItem("图层其他用色")
            for code in extra:
                swatch = QPixmap(20, 16)
                swatch.fill(QColor(code))
                colors.addItem(QIcon(swatch), code)
            colors.activated.connect(lambda i: self.choose(colors.itemText(i)) if i else None)
            layout.addWidget(colors)
        row = QHBoxLayout()
        entry = QLineEdit(current)
        entry.setAccessibleName("自定义色号")
        entry.setPlaceholderText("#RRGGBB")
        use = QPushButton("使用")
        def validate():
            use.setEnabled(bool(re.fullmatch(r"#?[0-9a-fA-F]{6}", entry.text().strip())))
        def use_hex():
            if use.isEnabled():
                self.choose("#" + entry.text().strip().lstrip("#").upper())
        entry.textChanged.connect(validate)
        entry.returnPressed.connect(use_hex)
        use.clicked.connect(use_hex)
        row.addWidget(entry)
        row.addWidget(use)
        layout.addLayout(row)
        more = QPushButton("更多颜色…")
        more.setAutoDefault(False)
        more.clicked.connect(self.open_more)
        layout.addWidget(more)

    def choose(self, code):
        self.chosen = QColor(code)
        self.accept()

    def open_more(self):
        self.more_colors = True
        self.accept()


class StylePanel(ParametersPanel):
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
        self.table = QTableWidget(0, 5)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setAlternatingRowColors(True)
        self.table.setItemDelegateForColumn(2, ColorCellDelegate(self.table))
        self.table.setMinimumHeight(145)
        numbers = StyleNumbers(self.table)
        for column in (3, 4):
            self.table.setItemDelegateForColumn(column, numbers)
        self.table.setHorizontalHeaderLabels(["编号", "备注", "颜色", "宽度 (px)", "不透明度 (%)"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.note = QLabel()
        self.note.setWordWrap(True)
        field = self.parameter_wrappers["INPUT"].wrappedWidget()
        layout = field.parentWidget().layout()
        pos = layout.indexOf(field)
        layout.insertWidget(pos + 1, self.table, 1)
        layout.insertWidget(pos + 2, self.note)
        self.drafts = {}
        self.watched_layer = None
        self.refresh_timer = QTimer(self)
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(self.load_layer)
        self.layer_id = None
        self.rows = []
        self.revision = ""
        self.table.cellClicked.connect(self.pick_color)
        self.table.itemChanged.connect(self.mark_invalid_width)
        self.parameter_wrappers["INPUT"].widgetValueHasChanged.connect(self.load_layer)
        self.processing_context.project().layersAdded.connect(self.schedule_refresh)
        self.load_layer()

    def setParameters(self, parameters):
        super().setParameters(parameters)
        if hasattr(self, "refresh_timer"):
            self.load_layer()

    def changes(self):
        changes = {}
        for i, row in enumerate(self.rows):
            style = [None if self.table.isColumnHidden(col) else self.table.item(i, col).data(Qt.ItemDataRole.EditRole)
                     for col in (2, 3, 4)]
            if style != list(row[3:]):
                changes[str(row[0])] = style
        return changes

    def remark_changes(self):
        return {str(row[0]): self.table.item(i, 1).text() for i, row in enumerate(self.rows)
                if self.table.item(i, 1).text() != row[2]}

    def watch_layer(self, layer):
        if self.watched_layer is layer:
            return
        signals = ("attributeValueChanged", "featureAdded", "featureDeleted", "updatedFields",
                   "afterRollBack", "afterCommitChanges", "rendererChanged")
        if self.watched_layer is not None and not sip.isdeleted(self.watched_layer):
            for name in signals:
                getattr(self.watched_layer, name).disconnect(self.schedule_refresh)
        self.watched_layer = layer
        if layer is not None:
            for name in signals:
                getattr(layer, name).connect(self.schedule_refresh)

    def schedule_refresh(self, *args):
        self.refresh_timer.start(0)

    def load_layer(self):
        self.refresh_timer.stop()
        if self.layer_id:
            # Reapply pending cells only when their own source value is still current.
            draft = {}
            for i, row in enumerate(self.rows):
                for col in (1, 2, 3, 4):
                    if self.table.isColumnHidden(col):
                        continue
                    current = self.table.item(i, col).data(Qt.ItemDataRole.EditRole)
                    if current != row[col + 1]:
                        draft[row[0], col] = (row[col + 1], current)
            self.drafts[self.layer_id] = draft
        value = self.parameter_wrappers["INPUT"].parameterValue()
        layer = self.algorithm().parameterAsVectorLayer({"INPUT": value}, "INPUT", self.processing_context)
        if not layer or layer.geometryType() not in (Qgis.GeometryType.Line, Qgis.GeometryType.Polygon):
            self.watch_layer(None)
            self.layer_id, self.rows, self.revision = None, [], ""
            self.table.setRowCount(0)
            self.table.setColumnHidden(3, True)
            self.table.setColumnHidden(4, True)
            self.note.setText("选择一个线或面图层。")
            return
        self.watch_layer(layer)
        polygon = layer.geometryType() == Qgis.GeometryType.Polygon
        width_field, fill_opacity = optional_style_fields(layer)
        self.table.setColumnHidden(3, width_field is None)
        self.table.setColumnHidden(4, not fill_opacity)
        try:
            rows, revision = layer_rows(layer)
        except QgsProcessingException as error:
            self.layer_id, self.rows, self.revision = None, [], ""
            self.table.setRowCount(0)
            self.note.setText(str(error))
            return
        same_rows = self.layer_id == layer.id() and [r[0] for r in self.rows] == [r[0] for r in rows]
        if not same_rows:
            self.table.setRowCount(0)
        self.layer_id, self.rows, self.revision = layer.id(), rows, revision
        draft = self.drafts.get(layer.id(), {})
        self.table.horizontalHeaderItem(3).setText("边线宽度 (px)" if polygon else "线宽 (px)")
        self.table.horizontalHeaderItem(3).setToolTip(width_field or "")
        self.table.horizontalHeaderItem(4).setText("填充不透明度 (%)")
        self.table.horizontalHeaderItem(4).setToolTip("Opacity")
        self.table.setMinimumHeight(min(325, 36 + 28 * min(10, max(4, len(rows)))))
        self.table.setRowCount(len(rows))
        for i, (fid, code, remark, color, width, opacity) in enumerate(rows):
            for col, value in enumerate((str(code), remark, color, width, opacity)):
                original, pending = draft.get((fid, col), (value, value))
                if original == value:
                    value = pending
                item = self.table.item(i, col)
                if item is None:
                    item = QTableWidgetItem()
                    if col in (0, 2):
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.table.setItem(i, col, item)
                if item.data(Qt.ItemDataRole.EditRole) != value:
                    if col == 2:
                        self.show_color(item, QColor(value))
                    else:
                        item.setData(Qt.ItemDataRole.EditRole, value)
        editable = "备注或数值" if width_field or fill_opacity else "备注"
        message = f"点击编号可在地图上闪示要素，点击色块选色，双击{editable}修改。"
        if any(isinstance(row[4], str) for row in rows):
            message += "标红的宽度需双击修正后再应用样式。"
        self.note.setText(message if rows else "图层中没有要素。")

    @staticmethod
    def mark_invalid_width(item):
        if item.column() != 3:
            return
        invalid = isinstance(item.data(Qt.ItemDataRole.EditRole), str)
        with QSignalBlocker(item.tableWidget()):
            item.setData(Qt.ItemDataRole.BackgroundRole, QColor("#FFDDDE") if invalid else None)
            item.setData(Qt.ItemDataRole.ForegroundRole, QColor("#82171B") if invalid else None)
            item.setToolTip("原线宽无效，双击输入非负数值。" if invalid else "")

    @staticmethod
    def show_color(item, color):
        item.setText(color.name().upper())
        item.setBackground(color)
        item.setForeground(QColor("black" if color.lightnessF() > 0.55 else "white"))

    def pick_color(self, row, column):
        if column == 0 and iface is not None and self.layer_id:
            layer = self.processing_context.project().mapLayer(self.layer_id)
            if layer:
                iface.mapCanvas().flashFeatureIds(layer, [self.rows[row][0]])
        if column == 2:
            item = self.table.item(row, column)
            current = item.text()
            colors = (self.table.item(i, 2).text() for i in range(self.table.rowCount()))
            polygon = self.watched_layer.geometryType() == Qgis.GeometryType.Polygon
            palette = FeaturePalette(self, current, polygon, colors)
            cell = self.table.visualItemRect(item)
            anchor = self.table.viewport().mapToGlobal(cell.bottomLeft())
            bounds = self.table.screen().availableGeometry()
            size = palette.sizeHint()
            x = min(anchor.x(), bounds.right() - size.width() + 1)
            y = anchor.y() if anchor.y() + size.height() <= bounds.bottom() else anchor.y() - cell.height() - size.height()
            palette.move(max(bounds.left(), x), max(bounds.top(), y))
            palette.exec()
            color = palette.chosen
            if palette.more_colors:
                picker = QgsColorDialog(self, color=QColor(current))
                picker.setWindowTitle("选择要素颜色")
                picker.setAllowOpacity(False)
                box = picker.findChild(QDialogButtonBox)
                standard = QDialogButtonBox.StandardButton
                for role, label in ((standard.Ok, "确定"), (standard.Cancel, "取消"), (standard.Help, "帮助")):
                    button = box.button(role)
                    if button is not None:
                        button.setText(label)
                if picker.exec() == QDialog.DialogCode.Accepted:
                    color = picker.color()
                picker.deleteLater()
            palette.deleteLater()
            if color is not None and color.isValid() and self.table.item(row, column) is item:
                self.show_color(item, color)

    def createProcessingParameters(self, *args, **kwargs):
        return self.panel_parameters(super().createProcessingParameters(*args, **kwargs))

    def createAndValidateParameters(self, flags):
        values, errors = super().createAndValidateParameters(flags)
        return self.panel_parameters(values), errors

    def panel_parameters(self, params):
        if hasattr(self, "table"):
            params["STYLES"] = json.dumps({"layer": self.layer_id, "revision": self.revision,
                                          "changes": self.changes(), "remarks": self.remark_changes()}, ensure_ascii=False)
        return params


class StyleDialog(AlgorithmWidget):
    def __init__(self, algorithm, parent=None):
        super().__init__(algorithm, parent=parent)
        self.buttonBox().button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        self.hideShortHelp()
        self.runAsBatchButton.hide()
        self.buttonBox().button(QDialogButtonBox.StandardButton.Ok).setText("应用样式")
        self.algorithmFinished.connect(self.finished_styles)

    def createParametersPanel(self, inPlaceMode, activeLayer, messageBar):
        return self.getParametersPanel(self.algorithm(), self)

    def getParametersPanel(self, algorithm, parent):
        return StylePanel(parent, algorithm)

    def finished_styles(self, success, result):
        if self.feedback.isCanceled():
            return
        if success:
            self.mainWidget().load_layer()
        bar = iface.messageBar() if iface is not None else self.messageBar()
        bar.pushMessage("", "样式配置成功" if success else "样式配置失败",
                        level=Qgis.MessageLevel.Success if success else Qgis.MessageLevel.Warning, duration=5)

    def fit_window(self):
        win = self.window()
        if isinstance(win, QDialog) and not win.isMaximized() and not win.isFullScreen():
            bounds = win.screen().availableGeometry()
            win.resize(min(740, bounds.width() - 24), min(570, bounds.height() - 48))
            frame = win.frameGeometry()
            frame.moveCenter(bounds.center())
            win.move(frame.topLeft())

    def exec(self):
        QTimer.singleShot(0, self.fit_window)
        super().exec()

    def showWidget(self):
        super().showWidget()
        QTimer.singleShot(0, self.fit_window)
