"""从已校验的运行库、锁定依赖和本版 wheel 组装全新的 Windows x64 便携目录。"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

DESKTOP = Path(__file__).resolve().parent
ROOT = DESKTOP.parent
PACKAGE = json.loads((DESKTOP / "package.json").read_text("utf-8"))
VERSION = PACKAGE["version"]
PYTHON = "009d6bf7e3b2ddca3d784fa09f90fe54336d5b60f0e0f305c37f400bf83cfd3b"
PIP = "9655943313a94722b7774661c21049070f6bbb0a1516bf02f7c8d5d9201514cd"


def verify(path: Path, expected: str) -> None:
    with path.open("rb") as data:
        if hashlib.file_digest(data, "sha256").hexdigest() != expected:
            raise ValueError(f"校验失败：{path.name}")


def runtime(target: Path, assets: Path, wheel: Path) -> None:
    python = assets / "python-3.11.9-embed-amd64.zip"
    pip = assets / "pip-25.3-py3-none-any.whl"
    verify(python, PYTHON)
    verify(pip, PIP)
    with ZipFile(python) as archive:
        archive.extractall(target)
    # 包内解释器和所有 -I 辅助进程必须使用同一套依赖，完全不依赖开发机 PATH。
    (target / "python311._pth").write_text("python311.zip\n.\nLib/site-packages\nimport site\n", "ascii")
    with TemporaryDirectory() as temp:
        deps = Path(temp) / "deps"
        command = [
            sys.executable, "-I", "-m", "pip", "--disable-pip-version-check", "install",
            "--no-index", "--no-deps", "--no-compile", "--only-binary=:all:", "--target", str(deps),
        ]
        subprocess.run([*command, "--require-hashes", "--find-links", str(assets / "wheels"),
                        "-r", str(ROOT / "requirements-runtime-win311.lock")], check=True)
        subprocess.run([*command, "--find-links", str(wheel.parent), "--find-links", str(assets),
                        f"ruocun=={VERSION}", "pip==25.3"], check=True)
        # pip 生成的命令行包装程序内嵌构建机的绝对路径。便携入口统一通过 python -m 启动。
        site = target / "Lib" / "site-packages"
        shutil.copytree(deps, site, ignore=lambda p, names: {"bin", "Scripts"} if Path(p) == deps else set())
    with ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.startswith("ruocun/") and not name.endswith("/") and (site / name).read_bytes() != archive.read(name):
                raise ValueError(f"安装文件与 wheel 不同：{name}")
    subprocess.run([target / "python.exe", "-I", "-B", "-m", "pip", "--disable-pip-version-check", "check"],
                   check=True)


def desktop(target: Path, assets: Path) -> None:
    modules = DESKTOP / "node_modules"
    name = f"electron-v{PACKAGE['devDependencies']['electron']}-win32-x64.zip"
    checksums = json.loads((modules / "electron" / "checksums.json").read_text("utf-8"))
    verify(assets / name, checksums[name])
    with ZipFile(assets / name) as archive:
        for entry in archive.infolist():
            if entry.filename == "resources/default_app.asar":
                continue
            if entry.filename == "LICENSE":
                entry.filename = "LICENSE.electron.txt"
            archive.extract(entry, target)
    electron = target / "electron.exe"
    subprocess.run(["node", DESKTOP / "brand.mjs", electron, target / "若存.exe"], check=True)
    electron.unlink()
    app = target / "resources" / "app"
    (app / "assets").mkdir(parents=True)
    for filename in ("desktop.cjs", "preload.cjs", "engine.cjs", "entry.py", "index.html", "assets/ruocun.ico"):
        shutil.copyfile(DESKTOP / filename, app / filename)
    metadata = {key: PACKAGE[key] for key in ("name", "main", "version")}
    (app / "package.json").write_text(json.dumps(metadata), "utf-8")
    for package in ("react", "react-dom", "scheduler", "lucide-react"):
        shutil.copyfile(modules / package / "LICENSE", app / f"LICENSE.{package}.txt")
    for filename in ("LICENSE", "NOTICE.md", "THIRD-PARTY-LICENSES.txt"):
        shutil.copyfile(ROOT / filename, target / filename)
    for filename in ("首次配置.cmd", "若存终端.cmd", "portable.py", "先读我.txt"):
        shutil.copyfile(DESKTOP / "portable" / filename, target / filename)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    assets = args.assets.resolve(strict=True)
    dist = args.dist.resolve(strict=True)
    wheel = (dist / f"ruocun-{VERSION}-py311-none-win_amd64.whl").resolve(strict=True)
    target = args.output.resolve() / f"RuoCun-{VERSION}"
    target.mkdir(parents=True)
    runtime(target / "runtime", assets, wheel)
    desktop(target, assets)
    with ZipFile(dist / f"RuoCun-Desktop-v{VERSION}-win-x64.zip", "x", ZIP_DEFLATED, compresslevel=6) as archive:
        for file in sorted(target.rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts:
                archive.write(file, file.relative_to(target.parent))


if __name__ == "__main__":
    main()
