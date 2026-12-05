from qgis.core import QgsApplication, QgsProcessingProvider

from .split import SplitPlotDxf
from .fill import FillPlotLayerAttributes
from .style import PlotFeatureStyles
from .export import ExportPlotLayers


class PlotProvider(QgsProcessingProvider):
    def id(self):
        return "budiantu"

    def name(self):
        return "CAD 转 GIS 布点图"

    def loadAlgorithms(self):
        for algorithm in (SplitPlotDxf, FillPlotLayerAttributes, PlotFeatureStyles, ExportPlotLayers):
            self.addAlgorithm(algorithm())


class PlotMapPlugin:
    def __init__(self):
        self.provider = None

    def initProcessing(self):
        if self.provider is None:
            provider = PlotProvider()
            if not QgsApplication.processingRegistry().addProvider(provider):
                raise RuntimeError("无法注册CAD 转 GIS 布点图工具")
            self.provider = provider

    def initGui(self):
        self.initProcessing()

    def unload(self):
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None
