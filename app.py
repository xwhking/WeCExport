"""软件入口：在本目录下执行 python app.py，然后打开 http://127.0.0.1:17860/"""
from __future__ import annotations

import importlib.util
import os
import socket
import sys
import threading
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PORT = 17860


def check_dependencies() -> list[str]:
    missing = []
    for mod, pkg in (("zstandard", "zstandard"), ("Crypto", "pycryptodome"), ("pysilk", "pysilk-mod"),
                     ("imageio_ffmpeg", "imageio-ffmpeg")):
        if importlib.util.find_spec(mod) is None:
            missing.append(pkg)
    return missing


def install_dependencies(missing: list[str]) -> bool:
    import subprocess

    print(f"首次运行，正在安装依赖：{' '.join(missing)}")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-i",
                        "https://pypi.tuna.tsinghua.edu.cn/simple", *missing], cwd=HERE)
    return r.returncode == 0


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) != 0


def main() -> None:
    missing = check_dependencies()
    if missing and not install_dependencies(missing):
        print("依赖安装失败，请检查网络后重试。")
        input("按回车键退出…")
        sys.exit(1)

    # 已经在运行：直接打开浏览器，不再启动第二个
    if not port_free(PORT):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=1) as r:
                if b"ok" in r.read():
                    import webbrowser

                    webbrowser.open(f"http://127.0.0.1:{PORT}/")
                    print("软件已经在运行，已在浏览器中打开。")
                    return
        except OSError:
            pass

    from wechat_viewer.server import serve

    threading.excepthook = lambda a: print(f"[线程异常] {a.exc_info[1]}")  # noqa: ARG005
    serve(PORT)


if __name__ == "__main__":
    try:
        main()
    except OSError as e:
        # 端口被占用时换一个随机端口
        if getattr(e, "winerror", None) == 10048 or getattr(e, "errno", None) in (48, 98, 10048):
            from wechat_viewer.server import serve

            serve(0)
        else:
            raise
