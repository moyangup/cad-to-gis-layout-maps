# CAD 转 GIS 布点图 (CAD to GIS Layout Maps)

Convert CAD (DXF) drawings into editable GIS layers, style features, and export monitoring layout maps as JSON for upload to the Yuntu platform.

将 CAD（DXF）图纸拆分为可编辑的 GIS 图层，在 QGIS 中填写测点属性、设置线和区块的样式，再将每个图层导出为云图平台所需的 JSON。

## 安装和更新

插件在 QGIS 官方插件仓库发布后，打开「插件 → 管理并安装插件 → 全部」，搜索 `CAD to GIS Layout Maps` 并安装。打开「处理工具箱 → CAD 转 GIS 布点图」即可使用 01～04。后续在插件管理器的「可升级」中更新。

官方插件包标识为 `cad_to_gis_layout_maps`。已通过 ZIP 或旧内网仓库安装 `budiantu_tools` 的用户，请在 QGIS 插件管理器中卸载旧包，再安装官方版本。通过「添加脚本到工具箱」安装的旧脚本可独立使用，已有模型引用旧脚本时请保留对应文件。

当前插件包适用于 QGIS 4.4.x。可在插件管理器中选择「从 ZIP 安装」。如果当前 QGIS 版本低于 4.4，请先升级再安装。

## 制作和上传

| 工具 | 操作 | 核对结果 |
| --- | --- | --- |
| 01 DXF 拆分与字段重组 | 选择已清洗的 DXF 和输出目录，按 CAD 图层名拆分。空白线颜色按图层填入。 | 打开工作图层，核对线路、区块以及各段首末点的 FID 顺序。 |
| 02 图层字段内容填充 | 导出当前属性表到 Excel，按 FID 粘贴需要更新的行和字段，连同表头复制。 | 在所选图层核对环号、位置等字段，保存图层编辑。 |
| 03 图层要素样式配置 | 选中线或面图层，按要素修改颜色和备注；有对应字段时可调整宽度或面填充不透明度。 | 点击“应用样式”，在地图上核对后保存编辑。 |
| 04 成果导出为 JSON | 选择成果图层和输出目录。每层生成一个格式化的 UTF-8 `.json` 文件。 | 在云图平台的“布点图”页上传并保存，分别抽查上、下行同环号测点的位置。 |

01 的「源坐标系（可选）」可为本次输出统一写入源数据的平面坐标系，保留原坐标值。导出前，图层和 QGIS 工程应使用项目确认、符合接收平台要求的米制平面坐标系。环号点的 `RingNumber` 和 `Location` 应与平台的测点配置对应；在 Excel 中将环号列设为文本可保留前导零。

## 维护和发布

在源码中完成修改和测试，更新 `packaging/plugin/metadata.txt` 的版本号和更新记录，在项目根目录运行：

```sh
python3 packaging/build_plugin.py
```

生成的 ZIP 位于 `dist/`，可通过 QGIS 的「从 ZIP 安装」进行发布前验证。首次发布时登录 QGIS 官方插件仓库提交 ZIP，后续在同一插件下上传新版。通过审核后，用户即可从插件管理器安装或升级。[官方审核说明](https://plugins.qgis.org/docs/approval)

## 反馈与许可证

请通过 [GitHub Issues](https://github.com/moyangup/cad-to-gis-layout-maps/issues) 反馈问题，并写明 QGIS 版本、操作系统、工具编号和报错信息。插件维护邮箱为 `rzmjry@gmail.com`。

本项目按 GNU 通用公共许可证第 2 版或任何后续版本发布（SPDX 标识为 `GPL-2.0-or-later`）。[许可证全文](LICENSE)
