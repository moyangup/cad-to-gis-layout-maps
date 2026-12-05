"""将项目中的四个 QGIS 脚本打包，并生成供一套布点图插件使用的仓库索引。"""
import argparse
from configparser import ConfigParser
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
PACKAGE = "budiantu_tools"
SOURCES = {
    "split.py": "布点图-DXF拆分与字段重组.py",
    "fill.py": "布点图-图层字段内容填充.py",
    "style.py": "布点图-逐要素样式配置.py",
    "export.py": "布点图-平台图层导出.py",
}


def main():
    metadata_path = HERE / "插件入口" / "metadata.txt"
    config = ConfigParser(interpolation=None)
    config.read_string(metadata_path.read_text(encoding="utf-8"))
    info = config["general"]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=info["version"], help="本次发布版本，默认取自 metadata.txt")
    parser.add_argument("--base-url", help="同事访问本仓库目录的固定 HTTP(S) 地址；省略则生成仅供本机的文件地址")
    parser.add_argument("--output", type=Path, default=HERE / "站点文件", help="布点图专用发布目录")
    args = parser.parse_args()
    if not re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", args.version):
        parser.error("请输入三段数字版本号，例如 1.0.1")
    destination = args.output.resolve()
    if args.base_url:
        url = urlsplit(args.base_url)
        if url.scheme not in ("http", "https") or not url.hostname or url.query or url.fragment or url.username or url.password:
            parser.error("--base-url 应为不含登录信息、查询参数或片段的 HTTP(S) 目录地址")
        base = args.base_url.rstrip("/")
    else:
        base = destination.as_uri()
    destination.mkdir(parents=True, exist_ok=True)
    filename = f"{PACKAGE}.{args.version}.zip"
    index = destination / "plugins.xml"
    if index.exists():
        entries = ET.parse(index).getroot().findall("pyqgis_plugin")
        if len(entries) != 1 or not entries[0].findtext("file_name", "").startswith(PACKAGE + "."):
            parser.error("该目录已有其他仓库索引，请另选布点图专用目录")
        last = entries[0].get("version")
        if tuple(map(int, args.version.split("."))) < tuple(map(int, last.split("."))):
            parser.error("新的发布版本不能低于已有版本")
    metadata = re.sub(r"^version=.*$", f"version={args.version}",
                      metadata_path.read_text(encoding="utf-8"), count=1, flags=re.MULTILINE)
    files = {name: (HERE.parent / path).read_bytes() for name, path in SOURCES.items()}
    for name in ("__init__.py", "provider.py"):
        files[name] = (HERE / "插件入口" / name).read_bytes()
    files["metadata.txt"] = metadata.encode("utf-8")
    files["LICENSE"] = (HERE.parent / "LICENSE").read_bytes()
    root = ET.Element("plugins")
    plugin = ET.SubElement(root, "pyqgis_plugin", name=info["name"], version=args.version)
    for key, value in {
        "description": info["description"], "about": info["about"], "version": args.version,
        "qgis_minimum_version": info["qgisMinimumVersion"], "qgis_maximum_version": info["qgisMaximumVersion"],
        "author_name": info["author"], "homepage": info["homepage"],
        "tracker": info["tracker"], "repository": info["repository"], "file_name": filename,
        "download_url": f"{base}/{filename}", "experimental": "False", "deprecated": "False",
    }.items():
        ET.SubElement(plugin, key).text = value
    with TemporaryDirectory(dir=destination) as temp:
        staging = Path(temp)
        archive = destination / filename
        if archive.exists():
            with ZipFile(archive) as previous:
                contents = {n: previous.read(n) for n in previous.namelist()}
            if contents != {f"{PACKAGE}/{n}": v for n, v in files.items()}:
                parser.error("同一版本的 ZIP 已存在且内容不同，请提高版本号")
        else:
            with ZipFile(staging / filename, "w", ZIP_DEFLATED) as package:
                for name, data in files.items():
                    package.writestr(f"{PACKAGE}/{name}", data)
            (staging / filename).replace(archive)
        ET.ElementTree(root).write(staging / "plugins.xml", encoding="utf-8", xml_declaration=True)
        (staging / "plugins.xml").replace(index)
    print(f"仓库地址：{base}/plugins.xml")
    print(f"发布文件：{archive}、{index}")


if __name__ == "__main__":
    main()
