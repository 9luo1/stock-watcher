# -*- coding: utf-8 -*-
"""路径适配：区分开发模式与 PyInstaller 打包模式。

- 只读资源（web 前端静态文件）：打包后位于 sys._MEIPASS/web
- 用户数据（data/、log.txt）：必须位于 exe 同级目录，保证重启不丢、可写
"""
import os
import sys


def _frozen():
    return bool(getattr(sys, "frozen", False))


def resource_dir():
    """只读资源根目录（web/ 所在处）。"""
    if _frozen():
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return PROJECT_ROOT


def exe_dir():
    """可执行文件/项目根目录（数据与日志写这里）。"""
    if _frozen():
        return os.path.dirname(sys.executable)
    return PROJECT_ROOT


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(resource_dir(), "web")
DATA_DIR = os.path.join(exe_dir(), "data")
LOG_FILE = os.path.join(exe_dir(), "log.txt")
CONFIG_FILE = os.path.join(exe_dir(), "config.ini")
ICON_FILE = os.path.join(resource_dir(), "assets", "app.ico")
