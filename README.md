# 云图布点图 (Yuntu Layout Maps)

Create monitoring layout maps in QGIS from CAD drawings, then export JSON layers for upload to the Yuntu platform.

本插件供监测布点图制图人员使用。先在 QGIS 整理图层、填写测点属性并设置样式，再把导出的 JSON 上传到云图平台。插件包支持 QGIS 4.4.x，已在 macOS 的 QGIS 4.4.0 验证。

## 从源码安装

下载并解压源码，或克隆本仓库。在项目根目录用 Python 3.9 或更高版本运行以下命令。Windows 可将 `python3` 换为 `py -3`。

```sh
python3 内网仓库/生成仓库.py --output dist
```

在 QGIS 中打开“插件 → 管理并安装插件 → 从 ZIP 安装”，选择生成的 `dist/budiantu_tools.1.0.2.zip`，安装并启用。在“处理工具箱 → 云图布点图”下可以找到 01～04。

## 制作和上传

| 工具 | 操作 | 核对结果 |
| --- | --- | --- |
| 01 DXF 拆分与字段重组 | 选择已清洗的 DXF 和输出目录，按 CAD 图层名拆分。 | 打开工作图层，核对线路、区块以及各段首末点的 FID 顺序。 |
| 02 图层字段内容填充 | 导出当前属性表到 Excel，按 FID 粘贴需要更新的行和字段，连同表头复制。 | 在所选图层核对环号、位置等字段，保存图层编辑。 |
| 03 图层要素样式配置 | 选中线或面图层，按要素修改颜色和备注；有对应字段时可调整宽度或面填充不透明度。 | 点击“应用样式”，在地图上核对后保存编辑。 |
| 04 成果导出为 JSON | 选择成果图层和输出目录。每层生成一个格式化的 UTF-8 `.json` 文件。 | 在云图平台的“布点图”页上传并保存，分别抽查上、下行同环号测点的位置。 |

输入图纸应使用项目确认的上海城市坐标系。CAD 已转换到目标坐标系时，01 可沿用现有坐标。环号点的 `RingNumber` 和 `Location` 应与平台的测点配置对应；在 Excel 中将环号列设为文本可保留前导零。

## 反馈与许可证

请通过 [GitHub Issues](https://github.com/moyangup/yuntu-layout-maps/issues) 反馈问题，并写明 QGIS 版本、操作系统、工具编号和报错信息。插件维护邮箱为 `rzmjry@gmail.com`。

本项目按 GNU 通用公共许可证第 2 版或任何后续版本发布（SPDX 标识为 `GPL-2.0-or-later`）。[许可证全文](LICENSE)
