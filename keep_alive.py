# -*- coding: utf-8 -*-
"""
云桌面防关机 / 防休眠守护脚本（单文件版）

功能说明：
    1. 仅在指定的「防休眠时间段」内执行防休眠动作。
    2. 防休眠动作优先模拟按下一颗无害按键（F15），失败时自动降级为鼠标微移，
       同时可选调用 Windows API（SetThreadExecutionState）阻止系统休眠。
    3. 非防休眠时段脚本挂起，每隔一段时间醒来检查一次时间，避免无谓占用 CPU。
    4. 日志同时输出到控制台与同目录 keep_alive.log（按天滚动，默认保留 7 天）。
    5. 全局异常捕获，偶发的系统调用失败不会导致脚本静默崩溃。

适用范围：
    Windows 企业云桌面；可用 PyInstaller 打包为单文件 .exe 后台运行。

打包示例：
    # 带控制台窗口（方便测试阶段观察日志）：
    pyinstaller -F -n keep_alive keep_alive.py

    # 无窗口后台运行（正式部署）：
    pyinstaller -F -w -n keep_alive keep_alive.py
"""

import ctypes
import logging
import os
import sys
import time
from ctypes import wintypes
from datetime import datetime, time as dtime
from logging.handlers import TimedRotatingFileHandler

# ============================================================================
# 一、可配置参数（按需修改）
# ============================================================================

# 防休眠时间段（24 小时制，可跨天：起始时间 > 结束时间即表示跨天）
# 例：("18:00", "09:00") 表示 18:00 ~ 次日 09:00
ACTIVE_PERIODS = [
    ("18:00", "09:00"),   # 晚上下班后 ~ 次日早上
    ("11:30", "14:00"),   # 中午午休
]

# 防休眠动作触发间隔（秒）——测试阶段设为半小时（1800 秒），方便观察日志
ACTION_INTERVAL_SECONDS = 1800

# 非防休眠时段（白天工作时段）的挂起检查间隔（秒）
IDLE_CHECK_INTERVAL_SECONDS = 1800

# 处于防休眠时段时，循环检测时间的节拍（秒），越短越能及时感知时段切换
ACTIVE_TICK_SECONDS = 30

# 防休眠动作方式："key" 模拟按键 / "mouse" 鼠标微移 / "both" 两者都做
WAKE_METHOD = "key"

# 是否额外调用 SetThreadExecutionState 阻止系统休眠（推荐开启）
USE_EXECUTION_STATE = True

# 日志文件保留天数
LOG_BACKUP_DAYS = 7

# 日志文件名
LOG_FILE_NAME = "keep_alive.log"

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
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except OSError as exc:
        root.warning("无法创建日志文件 %s：%s", log_file, exc)


# ============================================================================
# 四、时间判断
# ============================================================================

def _parse_hhmm(text):
    """把 "HH:MM" 字符串解析为 datetime.time 对象。"""
    hour, minute = text.strip().split(":")
    return dtime(int(hour), int(minute))


def is_in_active_period(now_time):
    """判断给定时间是否处于任一防休眠时间段内。"""
    for start_str, end_str in ACTIVE_PERIODS:
        start = _parse_hhmm(start_str)
        end = _parse_hhmm(end_str)
        if start <= end:
            # 不跨天：start <= now < end
            if start <= now_time < end:
                return True
        else:
            # 跨天：now >= start 或 now < end
            if now_time >= start or now_time < end:
                return True
    return False


# ============================================================================
# 五、防休眠动作实现
# ============================================================================

def press_key(vk=VK_F15):
    """模拟按下并立即释放一颗按键（默认 F15）。"""
    user32 = ctypes.windll.user32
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
        raise OSError(f"SendInput 仅成功发送 {sent}/2 个键盘事件")


def move_mouse(pixels=1):
    """让鼠标相对当前位置微移 N 像素再移回，以刷新系统空闲计时。"""
    user32 = ctypes.windll.user32
    inputs = (INPUT * 2)()

    # 向右移动 1 像素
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
        raise OSError(f"SendInput 仅成功发送 {sent}/2 个鼠标事件")


def keep_system_awake():
    """调用 Windows API 阻止系统进入睡眠 / 关闭显示器。"""
    ctypes.windll.kernel32.SetThreadExecutionState(
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
    )


def clear_system_awake():
    """清除保持唤醒标志，恢复正常电源管理策略。"""
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)


def perform_wake_action():
    """执行一次防休眠动作；单一方式失败时降级，并记录警告而不中断。"""
    if WAKE_METHOD in ("key", "both"):
        try:
            press_key(VK_F15)
        except OSError as exc:
            logger.warning("模拟按键失败：%s", exc)

    if WAKE_METHOD in ("mouse", "both"):
        try:
            move_mouse()
        except OSError as exc:
            logger.warning("鼠标微移失败：%s", exc)

    if USE_EXECUTION_STATE:
        try:
            keep_system_awake()
        except OSError as exc:
            logger.warning("SetThreadExecutionState 调用失败：%s", exc)


# ============================================================================
# 六、主循环
# ============================================================================

def main():
    setup_logging()

    logger.info("=" * 50)
    logger.info("云桌面防休眠脚本已启动")
    logger.info("防休眠时间段：%s", ACTIVE_PERIODS)
    logger.info(
        "动作间隔：%s 秒；挂起检查间隔：%s 秒；防休眠方式：%s",
        ACTION_INTERVAL_SECONDS,
        IDLE_CHECK_INTERVAL_SECONDS,
        WAKE_METHOD,
    )

    in_active = False          # 是否正处于防休眠时段
    last_action_time = 0.0     # 上次触发动作的单调时间戳（初始为 0，进入时段后立即触发一次）

    while True:
        try:
            now = datetime.now()
            active = is_in_active_period(now.time())

            if active:
                # 刚进入防休眠时段时记录日志
                if not in_active:
                    in_active = True
                    logger.info("进入防休眠时段（当前时间 %s）", now.strftime("%H:%M:%S"))

                # 达到动作间隔则触发一次唤醒动作
                if time.monotonic() - last_action_time >= ACTION_INTERVAL_SECONDS:
                    perform_wake_action()
                    last_action_time = time.monotonic()
                    logger.info("已触发防休眠动作（%s）", now.strftime("%Y-%m-%d %H:%M:%S"))

                # 短节拍休眠，以便及时感知时段切换
                time.sleep(ACTIVE_TICK_SECONDS)
            else:
                # 刚退出防休眠时段时记录日志，并清除唤醒标志
                if in_active:
                    in_active = False
                    clear_system_awake()
                    logger.info("已退出防休眠时段（当前时间 %s）", now.strftime("%H:%M:%S"))

                # 非工作时段的挂起休眠，降低 CPU 占用
                time.sleep(IDLE_CHECK_INTERVAL_SECONDS)

        except KeyboardInterrupt:
            logger.info("收到退出信号，脚本已停止")
            break
        except Exception:
            # 偶发异常不应导致脚本崩溃，记录后继续运行
            logger.exception("主循环出现异常，继续运行")
            time.sleep(IDLE_CHECK_INTERVAL_SECONDS)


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
