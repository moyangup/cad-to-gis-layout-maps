"""Build the ZIP submitted to the QGIS plugin repository."""
import argparse
from configparser import ConfigParser
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
ENTRY = ROOT / "packaging" / "plugin"
PACKAGE = "cad_to_gis_layout_maps"
SCRIPTS = {
    "split.py": "布点图-DXF拆分与字段重组.py",
    "fill.py": "布点图-图层字段内容填充.py",
    "style.py": "布点图-逐要素样式配置.py",
    "export.py": "布点图-平台图层导出.py",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    destination = parser.parse_args().output.resolve()
    metadata = ConfigParser(interpolation=None)
    metadata.read(ENTRY / "metadata.txt", encoding="utf-8")
    version = metadata["general"]["version"]
    filename = f"{PACKAGE}.{version}.zip"
    files = {name: ROOT / source for name, source in SCRIPTS.items()}
    files.update({name: ENTRY / name for name in ("metadata.txt", "__init__.py", "provider.py", "ui.py")})
    files["LICENSE"] = ROOT / "LICENSE"
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination) as temp:
        staged = Path(temp) / filename
        with ZipFile(staged, "w", ZIP_DEFLATED) as package:
            for name, source in files.items():
                package.write(source, f"{PACKAGE}/{name}")
        staged.replace(destination / filename)
    print(destination / filename)


if __name__ == "__main__":
    main()
