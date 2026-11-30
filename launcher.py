# -*- coding: utf-8 -*-
"""A股看盘 - 桌面一体化启动器

功能：
1. pywebview 窗口加载本地服务 http://127.0.0.1:8765（服务在本进程内以线程运行）
2. 单实例：启动时检测端口/健康接口，已运行则提示后退出
3. 就绪自检：轮询 /health，成功后才显示窗口，超时进入错误流程
4. 报错不闪退：异常写入 exe 同级 log.txt 并弹窗
5. 固定端口 127.0.0.1（config.ini 可配），不自动换端口
7. 防误关：点 × 隐藏到系统托盘，仅托盘「退出」真正退出
8. 开机自启：首次运行询问，托盘可随时开关（注册表 Run 键）
"""
import ctypes
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime


def _frozen():
    return bool(getattr(sys, "frozen", False))


if _frozen():
    EXE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RESOURCE_DIR = getattr(sys, "_MEIPASS", EXE_DIR)
else:
    EXE_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = EXE_DIR

DATA_DIR = os.path.join(EXE_DIR, "data")
LOG_FILE = os.path.join(EXE_DIR, "log.txt")
CONFIG_FILE = os.path.join(EXE_DIR, "config.ini")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
APP_NAME = "A股看盘"
APP_VERSION = "1.1.0"
AUTOSTART_VALUE = "A股看盘"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

# 无控制台时（打包 --noconsole）把 stdout/stderr 导向 log.txt，避免日志丢失/报错
if sys.stdout is None:
    try:
        os.makedirs(EXE_DIR, exist_ok=True)
        sys.stdout = open(LOG_FILE, "a", encoding="utf-8")
    except Exception:
        pass
if sys.stderr is None:
    try:
        os.makedirs(EXE_DIR, exist_ok=True)
        sys.stderr = open(LOG_FILE, "a", encoding="utf-8")
    except Exception:
        pass

_NODIALOG = os.environ.get("SW_NODIALOG") == "1"


def log(msg):
    try:
        os.makedirs(EXE_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _msgbox(text, title, flags):
    if _NODIALOG:
        log("DIALOG [%s] %s" % (title, text))
        return 1
    return ctypes.windll.user32.MessageBoxW(None, text, title, flags)


def show_error(title, msg):
    log("ERROR %s: %s" % (title, msg))
    _msgbox(msg, title, 0x10)  # MB_ICONERROR


def show_info(title, msg):
    log("INFO %s: %s" % (title, msg))
    _msgbox(msg, title, 0x40)  # MB_ICONINFORMATION


def ask_yes_no(title, msg):
    if _NODIALOG:
        log("ASK [%s] %s -> 默认否" % (title, msg))
        return False
    return ctypes.windll.user32.MessageBoxW(None, msg, title, 0x4) == 6  # IDYES


# ---------------- 配置 ----------------
def ensure_config():
    # 首次运行在 exe 同级目录生成默认 config.ini，便于用户修改端口
    if os.path.exists(CONFIG_FILE):
        return
    try:
        bundled = os.path.join(RESOURCE_DIR, "config.ini")
        if os.path.exists(bundled):
            with open(bundled, encoding="utf-8") as fh:
                content = fh.read()
        else:
            content = ("[server]\n" "host = 127.0.0.1\n" "port = 8765\n")
        with open(CONFIG_FILE, "w", encoding="utf-8") as fh:
            fh.write(content)
        log("已生成默认 config.ini")
    except Exception as e:
        log("生成 config.ini 失败：%s" % e)


def read_config():
    host, port = "127.0.0.1", 8765
    try:
        import configparser
        cfg = configparser.ConfigParser()
        cfg.read(CONFIG_FILE, encoding="utf-8")
        if cfg.has_option("server", "host"):
            h = cfg.get("server", "host").strip()
            if h:
                host = h
        if cfg.has_option("server", "port"):
            port = int(cfg.get("server", "port"))
    except Exception as e:  # noqa
        log("读取 config.ini 失败，使用默认 127.0.0.1:8765：%s" % e)
    return host, port


# ---------------- 单实例检测 ----------------
def _port_in_use(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _health_json(host, port, timeout=2):
    url = "http://%s:%d/health" % (host, port)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            if r.status == 200:
                return json.loads(r.read().decode("utf-8"))
    except Exception:
        pass
    return None


def check_existing_instance(host, port):
    """返回: "ours" 本程序已运行 / "other" 端口被其他程序占用 / "free" 可启动"""
    if not _port_in_use(host, port):
        return "free"
    body = _health_json(host, port)
    if body and body.get("app") == "stock-watcher":
        return "ours"
    return "other"


# ---------------- 服务启动 ----------------
def start_server(host, port):
    """预绑定端口（失败即报错），uvicorn 在守护线程中运行。"""
    import uvicorn
    from server.main import app

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as e:
        sock.close()
        raise RuntimeError("端口 %d 已被占用，无法启动（%s）。请关闭占用程序后重试。" % (port, e))
    sock.listen(2048)

    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)

    def _run():
        try:
            server.run(sockets=[sock])
        except Exception as e:  # noqa
            log("uvicorn 线程异常：%s\n%s" % (e, traceback.format_exc()))

    thread = threading.Thread(target=_run, name="uvicorn", daemon=True)
    thread.start()
    return server, thread, sock


def stop_server(server, sock):
    try:
        if server:
            server.should_exit = True
    except Exception:  # noqa
        pass
    try:
        if sock:
            sock.close()
    except Exception:  # noqa
        pass


def wait_ready(host, port, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = _health_json(host, port, timeout=1)
        if body and body.get("app") == "stock-watcher":
            return True
        time.sleep(0.3)
    return False


# ---------------- 开机自启 ----------------
def _autostart_cmd():
    if _frozen():
        return '"%s"' % sys.executable
    return '"%s" "%s"' % (sys.executable, os.path.abspath(__file__))


def get_autostart():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, AUTOSTART_VALUE)
            return True
    except OSError:
        return False


def set_autostart(enabled):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                        winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, AUTOSTART_VALUE, 0, winreg.REG_SZ,
                              _autostart_cmd())
        else:
            try:
                winreg.DeleteValue(key, AUTOSTART_VALUE)
            except FileNotFoundError:
                pass


def load_settings():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_settings(settings):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, ensure_ascii=False, indent=2)
    except Exception as e:  # noqa
        log("保存 settings.json 失败：%s" % e)


# ---------------- 托盘 / 窗口 ----------------
def _tray_image():
    from PIL import Image
    png = os.path.join(RESOURCE_DIR, "assets", "app.png")
    if os.path.exists(png):
        return Image.open(png)
    ico = os.path.join(RESOURCE_DIR, "assets", "app.ico")
    if os.path.exists(ico):
        return Image.open(ico)
    img = Image.new("RGBA", (64, 64), (43, 109, 232, 255))
    return img


def run_desktop(host, port):
    import webview
    from pystray import Icon, Menu, MenuItem

    url = "http://%s:%d" % (host, port)
    quitting = threading.Event()
    window = webview.create_window(
        APP_NAME, url, width=1360, height=860,
        min_size=(1024, 700), background_color="#10141c",
        confirm_close=False,
    )

    def on_closing():
        # 点 × / Alt+F4：隐藏到托盘，不退出
        if not quitting.is_set():
            log("窗口关闭被拦截，隐藏到托盘")
            window.hide()
            return False
        return None

    window.events.closing += on_closing

    def tray_show():
        window.show()
        window.restore()

    def tray_toggle_autostart():
        try:
            set_autostart(not get_autostart())
            log("开机自启已切换为 %s" % ("开" if get_autostart() else "关"))
        except Exception as e:  # noqa
            show_error(APP_NAME, "切换开机自启失败：%s" % e)

    def tray_quit(icon, item):
        log("托盘退出，正在停止服务…")
        quitting.set()
        try:
            icon.stop()
        except Exception:  # noqa
            pass
        try:
            window.destroy()
        except Exception:  # noqa
            pass

    menu = Menu(
        MenuItem("显示主窗口", lambda icon, item: tray_show(), default=True),
        MenuItem(lambda item: "开机自启：开" if get_autostart() else "开机自启：关",
                 lambda icon, item: tray_toggle_autostart()),
        MenuItem("退出", tray_quit),
    )
    icon = Icon(APP_NAME, _tray_image(), menu=menu)
    icon.run_detached()
    tray_icon = icon

    # 首次运行询问开机自启（后台线程，避免阻塞主窗口）
    settings = load_settings()
    if not settings.get("autostart_asked"):
        def _ask():
            try:
                window.events.shown.wait(timeout=15)
            except Exception:  # noqa
                time.sleep(3)
            time.sleep(0.8)
            if ask_yes_no(APP_NAME, "是否设置开机自动启动？\n\n可在托盘菜单中随时开关。"):
                try:
                    set_autostart(True)
                    log("已设置开机自启")
                except Exception as e:  # noqa
                    show_error(APP_NAME, "设置开机自启失败：%s" % e)
            settings["autostart_asked"] = True
            save_settings(settings)
        threading.Thread(target=_ask, daemon=True).start()

    # 测试钩子：SW_AUTOCLOSE_MS=毫秒 自动退出（自动化验证用）
    auto_ms = os.environ.get("SW_AUTOCLOSE_MS")
    if auto_ms:
        def _auto_close():
            time.sleep(int(auto_ms) / 1000.0)
            log("测试钩子：自动退出")
            quitting.set()
            try:
                window.destroy()
            except Exception:  # noqa
                pass
        threading.Thread(target=_auto_close, daemon=True).start()

    log("服务已就绪，打开窗口 %s" % url)
    webview.start()
    log("窗口已退出，清理服务")
    # 确保托盘线程结束（pystray 线程非守护，需显式 stop 否则进程挂起）
    try:
        icon.stop()
    except Exception:  # noqa
        pass
    return quitting.is_set()


# ---------------- 主流程 ----------------
def main():
    log("=== %s v%s 启动 ===" % (APP_NAME, APP_VERSION))
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception as e:  # noqa
        log("创建数据目录失败：%s" % e)
    ensure_config()
    host, port = read_config()
    log("配置：%s:%d（config.ini 可改）" % (host, port))

    status = check_existing_instance(host, port)
    if status == "ours":
        log("检测到本程序已在运行，直接退出")
        show_info(APP_NAME, "A股看盘已在运行。")
        return 0
    if status == "other":
        raise RuntimeError("端口 %d 已被其他程序占用，无法启动。" % port)

    server = thread = sock = None
    try:
        server, thread, sock = start_server(host, port)
        if not wait_ready(host, port, timeout=10):
            raise RuntimeError("服务启动超时（10 秒未就绪），请查看 log.txt。")
        run_desktop(host, port)
    finally:
        stop_server(server, sock)
    log("=== 正常退出 ===")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:  # noqa
        log("启动失败：%s\n%s" % (e, traceback.format_exc()))
        show_error(APP_NAME + " - 启动失败",
                   "%s\n\n详细信息已写入程序目录下的 log.txt。" % e)
        code = 1
    sys.exit(code)
