from qgis.core import Qgis, QgsMessageLog


class _UnsupportedVersion:
    def __init__(self, iface, message):
        self.iface = iface
        self.message = message

    def initGui(self):
        if self.iface is None:
            QgsMessageLog.logMessage(self.message, "CAD 转 GIS 布点图")
        else:
            self.iface.messageBar().pushWarning("CAD 转 GIS 布点图", self.message)

    initProcessing = initGui

    def unload(self):
        pass


def classFactory(iface):
    version = Qgis.QGIS_VERSION_INT
    if version < 40400:
        return _UnsupportedVersion(
            iface, f"当前 QGIS 版本过低（{Qgis.QGIS_VERSION}）。请升级到 QGIS 4.4.x 后使用布点图工具。"
        )
    if version >= 40500:
        return _UnsupportedVersion(
            iface, f"当前 QGIS 版本为 {Qgis.QGIS_VERSION}。此插件适用于 QGIS 4.4.x。"
        )

    from .provider import PlotMapPlugin

    return PlotMapPlugin()
