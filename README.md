# CAD 转 GIS 布点图

这套 QGIS 插件面向准备和维护监测布点图的人员。它把 DXF 中的环号点、轨道线、基坑范围等拆成可编辑的 GIS 图层，再用 Excel 补齐测点属性、在地图上调整样式，最后按图层导出平台需要的 JSON 文件。

| 准备什么 | 在 QGIS 中得到什么 | 上传什么 |
| --- | --- | --- |
| 按业务分层、清理过的 DXF，以及需回填的 Excel 测点清单 | 可编辑的 `.geojson` 工作图层，可供后续核对和修改 | 云图平台「布点图」使用的 `.json` 文件，每个图层一个 |

例如，一张图里有上、下行环号点、轨道线和基坑范围。拆层后给环号点填上环号及位置，为轨道线和基坑配置样式，最后导出 `RingNumber.json`、`Rails.json` 和 `Pit.json`。平台可按**环号和位置**把测点关联到图上，上、下行的同号点也能区分。

## 安装和打开

本仓库源码打包的版本适用于 **QGIS 4.4.x**。在 QGIS 中打开「插件 → 管理并安装插件」，搜索 `CAD to GIS Layout Maps`，即可安装插件管理器提供的兼容版本。也可下载对应的 ZIP，选择「从 ZIP 安装」。[QGIS 官方插件页面](https://plugins.qgis.org/plugins/cad_to_gis_layout_maps/) · [GitHub Releases](https://github.com/moyangup/cad-to-gis-layout-maps/releases)

安装并启用后，在「处理工具箱 → CAD 转 GIS 布点图」打开 01～04 四个工具。旧插件包 `budiantu_tools` 用户可先在插件管理器中卸载旧包，再安装 `cad_to_gis_layout_maps`。如有 QGIS 模型引用手动添加的旧脚本，请保留对应脚本文件。

## 从 DXF 到平台布点图

| 步骤 | 做什么 | 核对什么 |
| --- | --- | --- |
| **01 DXF 拆分与字段重组** | 读取 DXF 或 QGIS 中已加载的点、线、面图层，按 CAD 图层名生成工作图层。 | 图层名称、几何类型和环号点的分段编号。 |
| **02 图层字段内容填充** | 可先导出属性表到 Excel，再把表头和待填内容粘回工具，按 `FID` 等编号匹配要素。 | 环号、上行或下行等位置属性，核对后保存图层编辑。 |
| **03 图层要素样式配置** | 在地图上定位要素，逐条设置线或区块的颜色和备注。有对应字段时可调整线宽或面填充不透明度。 | 应用样式后在地图查看效果，核对后保存图层编辑。 |
| **04 成果导出为 JSON** | 选中需要发布的图层，逐层导出 JSON，在云图平台「布点图」页上传。 | 工具会检查图层坐标系及同环号、同位置的坐标冲突。上传后抽查点位和施工范围。 |

- **坐标系。** 导出前让图层和 QGIS 工程使用项目确认、平台接受的同一米制平面坐标系。工具 01 的「源坐标系」为原坐标写入定义，坐标转换应在拆层前完成。
- **测点匹配。** `RingNumber` 和 `Location` 分别填写与平台一致的环号和位置。Excel 的环号列用文本格式保留 `0018` 之类的前导零。按连续 `FID` 批量粘贴前，先核对每段的首末点和编号方向。

## 从源码打包

在仓库根目录运行以下命令。生成的 `dist/cad_to_gis_layout_maps.<版本>.zip` 可通过 QGIS 的「从 ZIP 安装」加载。版本及兼容范围见 [插件元数据](packaging/plugin/metadata.txt)。

```sh
python3 packaging/build_plugin.py
```

发布新版时，先更新插件元数据中的版本号和变更记录，验证安装包后上传到 QGIS 插件仓库。[QGIS 插件审核流程](https://plugins.qgis.org/docs/approval)

## 反馈与许可证

反馈问题时请附上 QGIS 版本、操作系统、工具编号和完整报错。维护邮箱为 `rzmjry@gmail.com`。[GitHub Issues](https://github.com/moyangup/cad-to-gis-layout-maps/issues)

本项目采用 GPL-2.0-or-later 许可证。[许可证全文](LICENSE)

## English summary

**CAD to GIS Layout Maps** is a QGIS plugin for preparing rail construction monitoring maps for the Yuntu platform. It splits DXF drawings into editable GeoJSON layers, fills attributes from Excel, styles individual features, and exports one upload-ready JSON file per layer. After installation, open **Processing Toolbox → CAD 转 GIS 布点图** to use the four tools.
