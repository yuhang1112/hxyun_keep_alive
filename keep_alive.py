# -*- coding: utf-8 -*-
"""
云桌面防关机 / 防休眠守护脚本（单文件版）

功能说明：
    1. 全天候（7x24 小时）执行防关机 / 防休眠动作，不再区分时间段。
    2. 防休眠以 Windows API（SetThreadExecutionState）为主，该方式在会话锁定、
       远程桌面断开等场景下依然可靠；同时模拟按下一颗无害按键（F15），并可选
       辅以鼠标微移作为补充手段。
    3. 模拟按键 / 鼠标被系统拦截（如远程桌面锁定、UIPI 权限限制）时，不再当作
       告警，仅记录 INFO 日志——因为真正的防休眠由 SetThreadExecutionState 保证。
    4. 日志同时输出到控制台与同目录 keep_alive.log.txt（按天滚动，默认保留 7 天）。
    5. 全局异常捕获，偶发的系统调用失败不会导致脚本静默崩溃。

适用范围：
    Windows 企业云桌面；可用 PyInstaller 打包为单文件 .exe 后台运行。

打包示例（文件名自动带上版本号与时间戳，详见 build.ps1 与 .github/workflows/build.yml）：
    # 带控制台窗口（方便测试阶段观察日志）：
    pyinstaller -F -c -n keep_alive keep_alive.py

    # 无窗口后台运行（正式部署）：
    pyinstaller -F -w -n keep_alive keep_alive.py
"""

import ctypes
import functools
import logging
import os
import sys
import time
from ctypes import wintypes
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler

# 脚本版本号：打包时 exe 文件名会自动携带该版本号与构建时间戳
__version__ = "1.0.2"

# ============================================================================
# 一、可配置参数（按需修改）
# ============================================================================

# 防休眠动作触发间隔（秒）——测试阶段设为半小时（1800 秒），方便观察日志
ACTION_INTERVAL_SECONDS = 1800

# 主循环轮询节拍（秒）：脚本每隔该时长醒来检查一次是否到了动作时间，
# 越短响应越及时，但会略微增加 CPU 占用
TICK_SECONDS = 30

# 防休眠动作方式："key" 模拟按键 / "mouse" 鼠标微移 / "both" 两者都做
# 说明：按键 / 鼠标只是补充手段，真正的防休眠由 SetThreadExecutionState 保证
WAKE_METHOD = "key"

# 是否调用 SetThreadExecutionState 阻止系统休眠 / 关闭显示器（强烈推荐开启）
USE_EXECUTION_STATE = True

# 日志文件保留天数
LOG_BACKUP_DAYS = 7

# 日志文件名（统一以 .txt 结尾，方便直接双击用记事本打开）
LOG_FILE_NAME = "keep_alive.log.txt"

# ============================================================================
# 二、Windows 原生 API 相关定义（仅依赖 ctypes，避免引入第三方库）
# ============================================================================

# 虚拟键码：F15。绝大多数键盘不存在该实体键，发送它不会影响正常输入，且无害
VK_F15 = 0x7E

# SendInput 事件类型与标志位
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002        # 按键释放
MOUSEEVENTF_MOVE = 0x0001       # 鼠标相对移动

# SetThreadExecutionState 标志位
ES_CONTINUOUS = 0x80000000      # 持续生效，直到下次调用清除
ES_SYSTEM_REQUIRED = 0x00000001  # 阻止系统进入睡眠
ES_DISPLAY_REQUIRED = 0x00000002  # 阻止关闭显示器

# ULONG_PTR：指针大小的无符号整数（keybd_event / mouse_event 的 dwExtraInfo 参数类型）。
# 部分 Python 版本的 ctypes.wintypes 没有 ULONG_PTR 这个名称，这里做兼容兜底。
try:
    ULONG_PTR = wintypes.ULONG_PTR
except AttributeError:
    ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    """SendInput 中的鼠标输入结构。"""
    _fields_ = [
        ("dx", wintypes.LONG),                # 相对移动的 X 偏移
        ("dy", wintypes.LONG),                # 相对移动的 Y 偏移
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class KEYBDINPUT(ctypes.Structure):
    """SendInput 中的键盘输入结构。"""
    _fields_ = [
        ("wVk", wintypes.WORD),               # 虚拟键码
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """SendInput 中的硬件输入结构（为保持联合体大小正确而声明）。"""
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    """INPUT 结构中的联合体。"""
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """SendInput 的顶层输入结构。"""
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


# ============================================================================
# 三、日志初始化
# ============================================================================

logger = logging.getLogger("keep_alive")


def get_app_dir():
    """获取脚本所在目录。

    打包成单文件 .exe 后，__file__ 会指向临时解压目录，
    此时应改用 exe 所在目录，确保日志生成在 exe 旁边。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def setup_logging():
    """配置日志：输出到控制台 + 按天滚动日志文件（保留最近 N 天）。"""
    log_file = os.path.join(get_app_dir(), LOG_FILE_NAME)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 控制台输出（打包为无窗口 exe 时 sys.stdout 可能为 None，需容错）
    if sys.stdout is not None:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    # 文件输出：每天 0 点滚动一次，最多保留 LOG_BACKUP_DAYS 个旧文件
    try:
        file_handler = TimedRotatingFileHandler(
            log_file,
            when="midnight",
            interval=1,
            backupCount=LOG_BACKUP_DAYS,
            encoding="utf-8",
        )
        # 让滚动备份文件名也以 .txt 结尾（默认是 <文件名>.<日期>，改为 <文件名>.<日期>.txt）
        file_handler.suffix = "%Y-%m-%d.txt"
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        root.warning("无法创建日志文件 %s：%s", log_file, exc)


# ============================================================================
# 四、防休眠动作实现
# ============================================================================

@functools.lru_cache(maxsize=1)
def _user32():
    """获取 user32.dll 并声明关键 API 的参数/返回类型。

    显式声明 argtypes / restype 可避免 64 位系统下指针被截断导致 SendInput
    返回 0（仅成功发送 0 个事件）的问题；use_last_error=True 使
    ctypes.get_last_error() 能拿到真实错误码。
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ULONG_PTR]
    user32.keybd_event.restype = None
    user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ULONG_PTR]
    user32.mouse_event.restype = None
    return user32


@functools.lru_cache(maxsize=1)
def _kernel32():
    """获取 kernel32.dll 并声明 SetThreadExecutionState 的返回类型。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.SetThreadExecutionState.restype = wintypes.DWORD
    return kernel32


def press_key(vk=VK_F15):
    """模拟按下并立即释放一颗按键（默认 F15）。

    优先使用 SendInput；若被系统拦截（例如远程桌面会话锁定、UIPI 权限限制），
    则降级使用旧版 keybd_event 再尝试一次。
    """
    user32 = _user32()
    inputs = (INPUT * 2)()

    # 按下
    inputs[0].type = INPUT_KEYBOARD
    inputs[0].union.ki.wVk = vk
    inputs[0].union.ki.dwFlags = 0

    # 释放
    inputs[1].type = INPUT_KEYBOARD
    inputs[1].union.ki.wVk = vk
    inputs[1].union.ki.dwFlags = KEYEVENTF_KEYUP

    sent = user32.SendInput(2, ctypes.byref(inputs), ctypes.sizeof(INPUT))
    if sent != 2:
        err = ctypes.get_last_error()
        # 降级：改用旧版 keybd_event 再发一次
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        raise OSError(f"SendInput 仅成功发送 {sent}/2 个键盘事件（错误码 {err}）")


def move_mouse(pixels=1):
    """让鼠标相对当前位置微移 N 像素再移回，以刷新系统空闲计时。"""
    user32 = _user32()
    inputs = (INPUT * 2)()

    # 向右移动 N 像素
    inputs[0].type = INPUT_MOUSE
    inputs[0].union.mi.dx = pixels
    inputs[0].union.mi.dy = 0
    inputs[0].union.mi.dwFlags = MOUSEEVENTF_MOVE

    # 移回原位
    inputs[1].type = INPUT_MOUSE
    inputs[1].union.mi.dx = -pixels
    inputs[1].union.mi.dy = 0
    inputs[1].union.mi.dwFlags = MOUSEEVENTF_MOVE

    sent = user32.SendInput(2, ctypes.byref(inputs), ctypes.sizeof(INPUT))
    if sent != 2:
        err = ctypes.get_last_error()
        # 降级：改用旧版 mouse_event 再发一次
        user32.mouse_event(MOUSEEVENTF_MOVE, pixels, 0, 0, 0)
        user32.mouse_event(MOUSEEVENTF_MOVE, -pixels, 0, 0, 0)
        raise OSError(f"SendInput 仅成功发送 {sent}/2 个鼠标事件（错误码 {err}）")


def keep_system_awake():
    """调用 Windows API 阻止系统进入睡眠 / 关闭显示器。

    这是防休眠的核心手段：即使会话锁定、远程桌面断开，也依然有效。
    """
    _kernel32().SetThreadExecutionState(
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
    )


def perform_wake_action():
    """执行一次防休眠动作。

    SetThreadExecutionState 是可靠的防休眠手段；按键 / 鼠标仅为补充，
    被系统拦截时仅记录 INFO 而非告警。仅当所有方式都失败时才记录 WARNING。
    """
    any_ok = False

    if USE_EXECUTION_STATE:
        try:
            keep_system_awake()
            any_ok = True
        except Exception as exc:
            logger.warning("SetThreadExecutionState 调用失败：%s", exc)

    if WAKE_METHOD in ("key", "both"):
        try:
            press_key(VK_F15)
            any_ok = True
        except Exception as exc:
            logger.info("模拟按键未生效（不影响防休眠）：%s", exc)

    if WAKE_METHOD in ("mouse", "both"):
        try:
            move_mouse()
            any_ok = True
        except Exception as exc:
            logger.info("鼠标微移未生效（不影响防休眠）：%s", exc)

    if not any_ok:
        logger.warning("所有防休眠动作均未成功，系统可能仍会休眠")


# ============================================================================
# 五、主循环
# ============================================================================

def main():
    setup_logging()

    logger.info("=" * 50)
    logger.info("云桌面防关机守护脚本已启动（版本 v%s）", __version__)
    logger.info("运行模式：全天候 24 小时防关机 / 防休眠")
    logger.info(
        "动作间隔：%s 秒；轮询节拍：%s 秒；防休眠方式：%s；SetThreadExecutionState：%s",
        ACTION_INTERVAL_SECONDS,
        TICK_SECONDS,
        WAKE_METHOD,
        "开启" if USE_EXECUTION_STATE else "关闭",
    )

    last_action_time = 0.0  # 上次触发动作的单调时间戳（初始为 0，启动后立即触发一次）

    while True:
        try:
            now = datetime.now()

            # 达到动作间隔则触发一次唤醒动作
            if time.monotonic() - last_action_time >= ACTION_INTERVAL_SECONDS:
                perform_wake_action()
                last_action_time = time.monotonic()
                logger.info("已触发防休眠动作（%s）", now.strftime("%Y-%m-%d %H:%M:%S"))

            # 短节拍休眠，既能及时响应停止信号，也避免空转占 CPU
            time.sleep(TICK_SECONDS)

        except KeyboardInterrupt:
            logger.info("收到退出信号，脚本已停止")
            break
        except Exception:
            # 偶发异常不应导致脚本崩溃，记录后继续运行
            logger.exception("主循环出现异常，继续运行")
            time.sleep(TICK_SECONDS)


def global_excepthook(exc_type, exc_value, exc_tb):
    """兜底的全局异常处理：记录未捕获异常，避免静默崩溃。"""
    logger.critical(
        "未捕获的全局异常",
        exc_info=(exc_type, exc_value, exc_tb),
    )


sys.excepthook = global_excepthook


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("已手动停止")
    except Exception:
        logging.exception("脚本启动失败")
