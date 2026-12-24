# -*- coding: utf-8 -*-
"""
BatteryTray - 独立电池状态 / 充电模式托盘小工具
零第三方依赖，不注入 explorer，不常驻联想界面，不联网。
状态: kernel32.GetSystemPowerStatus + 注册表状态值
切换: 调用联想 PCManager 插件总线 pcm_plugin_action 下发到 EnergyDrv/EC（与官方界面同一通道）
"""
import ctypes
import glob
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32
gdi32 = ctypes.windll.gdi32

# ---------- 电池状态 ----------
class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ('ACLineStatus', ctypes.c_ubyte),
        ('BatteryFlag', ctypes.c_ubyte),
        ('BatteryLifePercent', ctypes.c_ubyte),
        ('SystemStatusFlag', ctypes.c_ubyte),
        ('BatteryLifeTime', ctypes.c_uint32),
        ('BatteryFullLifeTime', ctypes.c_uint32),
    ]

def get_battery():
    s = SYSTEM_POWER_STATUS()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return None
    pct = s.BatteryLifePercent if s.BatteryLifePercent <= 100 else 0xFF
    ac = s.ACLineStatus          # 0=电池, 1=交流, 255=未知
    charging = bool(s.BatteryFlag & 0x08)
    secs = None if s.BatteryLifeTime == 0xFFFFFFFF else s.BatteryLifeTime
    return {
        'pct': pct,
        'ac': ac,
        'charging': charging,
        'flag': s.BatteryFlag,
        'secs': secs,
        'unknown': pct == 0xFF,
    }

# ---------- 电压 / 电流 / 功率：WMI root\wmi\BatteryStatus（纯 COM，无子进程） ----------
class GUID(ctypes.Structure):
    _fields_ = [('Data1', wintypes.DWORD), ('Data2', wintypes.WORD),
                ('Data3', wintypes.WORD), ('Data4', ctypes.c_ubyte * 8)]

class VARIANT(ctypes.Structure):
    _fields_ = [('vt', ctypes.c_ushort), ('r1', ctypes.c_ushort),
                ('r2', ctypes.c_ushort), ('r3', ctypes.c_ushort),
                ('u', ctypes.c_byte * 16)]

ole32 = ctypes.windll.ole32
oleaut32 = ctypes.windll.oleaut32
oleaut32.SysAllocString.argtypes = [wintypes.LPCWSTR]
oleaut32.SysAllocString.restype = ctypes.c_void_p
oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = wintypes.LONG
ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
ole32.CoCreateInstance.restype = wintypes.LONG
ole32.CoInitializeSecurity.argtypes = [
    ctypes.c_void_p, wintypes.LONG, ctypes.c_void_p, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
ole32.CoInitializeSecurity.restype = wintypes.LONG
ole32.CoUninitialize.argtypes = []

def _guid(s):
    import uuid as _uuid
    u = _uuid.UUID(s)
    return GUID(u.fields[0], u.fields[1], u.fields[2],
                (ctypes.c_ubyte * 8)(*u.bytes_le[8:]))

_CLSID_WBEM_LOCATOR = _guid('4590f811-1d3a-11d0-891f-00aa004b2e24')
_IID_IWBEM_LOCATOR = _guid('dc12a687-737f-11cf-884d-00aa004b2e24')
_BATTERY_PATH = r'\\.\ROOT\WMI:BatteryStatus.InstanceName="ACPI\\PNP0C0A\\0_0"'

def _vcall(ptr, index, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fnaddr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fnaddr)

def _com_release(ptr):
    if ptr:
        try:
            _vcall(ptr, 2, wintypes.ULONG)(ptr)
        except Exception:
            pass

def get_battery_detail():
    """读取电压(mV)、充电/放电功率(mW)；失败返回 None，不影响主功能"""
    loc, svc, obj = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    hr = ole32.CoInitializeEx(None, 0)
    if hr < 0 and hr != -2147417851:  # RPC_E_CHANGED_MODE: 已由宿主初始化
        return None
    initialized = hr >= 0
    try:
        ole32.CoInitializeSecurity(None, -1, None, None, 6, 3, None, 0, None)
        if ole32.CoCreateInstance(ctypes.byref(_CLSID_WBEM_LOCATOR), None, 1,
                                  ctypes.byref(_IID_IWBEM_LOCATOR), ctypes.byref(loc)) < 0:
            return None
        ns = oleaut32.SysAllocString('ROOT\\WMI')
        try:
            hr = _vcall(loc, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long,
                        ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_void_p))(
                loc, ns, None, None, None, 0, None, None, ctypes.byref(svc))
        finally:
            oleaut32.SysFreeString(ns)
        if hr < 0 or not svc.value:
            return None
        path = oleaut32.SysAllocString(_BATTERY_PATH)
        try:
            hr = _vcall(svc, 6, ctypes.c_long, ctypes.c_void_p, ctypes.c_long,
                        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                        ctypes.c_void_p)(svc, path, 0, None, ctypes.byref(obj), None)
        finally:
            oleaut32.SysFreeString(path)
        if hr < 0 or not obj.value:
            return None
        def prop(name):
            bstr = oleaut32.SysAllocString(name)
            v = VARIANT()
            try:
                h = _vcall(obj, 4, ctypes.c_long, ctypes.c_void_p, ctypes.c_long,
                           ctypes.POINTER(VARIANT), ctypes.c_void_p, ctypes.c_void_p)(
                    obj, bstr, 0, ctypes.byref(v), None, None)
                if h == 0 and v.vt in (3, 19):
                    return ctypes.cast(ctypes.addressof(v) + 8,
                                       ctypes.POINTER(ctypes.c_int32))[0]
            finally:
                oleaut32.SysFreeString(bstr)
            return None
        return {'voltage_mV': prop('Voltage'), 'charge_mW': prop('ChargeRate'),
                'discharge_mW': prop('DischargeRate'),
                'remaining_mWh': prop('RemainingCapacity')}
    except Exception:
        return None
    finally:
        _com_release(obj)
        _com_release(svc)
        _com_release(loc)
        if initialized:
            ole32.CoUninitialize()

# ---------- 电池充电模式：养护 / 常规 / 快充 ----------
REG_KEY = r'SOFTWARE\Lenovo\iMController\Contracts\SystemManagement.BatteryMgmt'
CHARGE_MODES = [
    ('1', '养护', 'Storage'),
    ('0', '常规', 'Normal'),
    ('2', '快充', 'Quick'),
]
ACTION_SET_CHARGE = b'NEWPLUGIN_WRAPPLUGIN_SETBATTERYCHARINGMODE'
_wrap_fn = None

def get_charge_mode():
    """读取当前充电模式注册表状态值（Normal/Storage/Quick）"""
    k = wintypes.HKEY()
    rc = ctypes.windll.advapi32.RegOpenKeyExW(0x80000001, REG_KEY, 0, 0x20019, ctypes.byref(k))
    if rc != 0:
        return None
    buf = ctypes.create_unicode_buffer(128)
    size = wintypes.DWORD(256)
    rc = ctypes.windll.advapi32.RegQueryValueExW(k, 'BatteryChargeMode', None, None,
                                                 buf, ctypes.byref(size))
    ctypes.windll.advapi32.RegCloseKey(k)
    return buf.value if rc == 0 else None

def charge_mode_name():
    v = (get_charge_mode() or '').lower()
    for code, name, reg in CHARGE_MODES:
        if reg.lower() == v:
            return name
    return '未知' + ('(' + v + ')' if v else '')

def _get_wrap_action():
    global _wrap_fn
    if _wrap_fn is not None:
        return _wrap_fn
    patterns = [
        r'C:\Program Files (x86)\Lenovo\PCManager\*\runtime\WrapPlugin.dll',
        r'C:\Program Files\Lenovo\PCManager\*\runtime\WrapPlugin.dll',
    ]
    for pat in patterns:
        for p in sorted(glob.glob(pat), reverse=True):
            try:
                dll = ctypes.WinDLL(p)
                fn = dll.pcm_plugin_action
                fn.restype = ctypes.c_int
                fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
                _wrap_fn = fn
                return fn
            except Exception:
                continue
    return None

def set_charge_mode(code):
    """经联想插件总线下发充电模式，返回 (是否成功, 说明)"""
    fn = _get_wrap_action()
    if fn is None:
        return False, '未找到联想插件总线'
    try:
        rc = fn(ACTION_SET_CHARGE, code.encode('ascii'))
    except Exception as e:
        return False, str(e)
    if rc != 0:
        return False, '插件返回 %d' % rc
    time.sleep(0.4)
    expected = next((reg for c, _, reg in CHARGE_MODES if c == code), None)
    actual = (get_charge_mode() or '').lower()
    if expected and actual == expected.lower():
        return True, ''
    return False, '模式未同步（当前 %s）' % (actual or '未知')

# ---------- 随系统启动（HKCU Run，无需管理员权限） ----------
RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
RUN_NAME = 'BatteryTray'
advapi32 = ctypes.windll.advapi32
advapi32.RegSetValueExW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR, wintypes.DWORD,
                                    wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
advapi32.RegDeleteValueW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR]
advapi32.RegOpenKeyExW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR, wintypes.DWORD,
                                   wintypes.DWORD, ctypes.POINTER(wintypes.HKEY)]
advapi32.RegCreateKeyExW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR, wintypes.DWORD,
                                     wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.c_void_p, ctypes.POINTER(wintypes.HKEY),
                                     ctypes.POINTER(wintypes.DWORD)]
advapi32.RegQueryValueExW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR, ctypes.c_void_p,
                                      ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
                                      ctypes.POINTER(wintypes.DWORD)]
advapi32.RegCloseKey.argtypes = [wintypes.HKEY]

def _app_dir():
    """程序所在目录：打包后为 exe 目录，源码运行时为脚本目录"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

def _autostart_cmd():
    """统一锁定 BatteryTray.exe 进程名：优先启动打包 exe，缺失时才回退 pythonw"""
    exe = os.path.join(_app_dir(), 'BatteryTray.exe')
    if os.path.isfile(exe):
        return '"%s"' % exe
    if getattr(sys, 'frozen', False):
        return '"%s"' % os.path.abspath(sys.executable)
    pyw = sys.executable or ''
    if os.path.basename(pyw).lower() != 'pythonw.exe':
        cand = os.path.join(os.path.dirname(pyw), 'pythonw.exe')
        pyw = cand if os.path.isfile(cand) else (
            r'C:\Users\aaa\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe')
    return '"%s" "%s"' % (pyw, os.path.abspath(__file__))

def is_autostart():
    k = wintypes.HKEY()
    if advapi32.RegOpenKeyExW(0x80000001, RUN_KEY, 0, 0x20019, ctypes.byref(k)) != 0:
        return False
    buf = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD(2048)
    rc = advapi32.RegQueryValueExW(k, RUN_NAME, None, None, buf, ctypes.byref(size))
    advapi32.RegCloseKey(k)
    return rc == 0

def set_autostart(enable):
    k = wintypes.HKEY()
    rc = advapi32.RegOpenKeyExW(0x80000001, RUN_KEY, 0, 0x20006, ctypes.byref(k))
    if rc != 0:
        return False, '无法打开启动项（%d）' % rc
    try:
        if enable:
            cmd = _autostart_cmd()
            rc = advapi32.RegSetValueExW(k, RUN_NAME, 0, 1,
                                         cmd.encode('utf-16-le'), len(cmd) * 2)
            if rc != 0:
                return False, '写入失败（%d）' % rc
        else:
            rc = advapi32.RegDeleteValueW(k, RUN_NAME)
            if rc not in (0, 2):  # 2 = 不存在，视为已关闭
                return False, '删除失败（%d）' % rc
        return True, ''
    finally:
        advapi32.RegCloseKey(k)

# ---------- 设置窗口主题：浅色 / 深色 / 随系统自动 ----------
THEME_KEY = r'Software\BatteryTray'
THEME_NAME = 'Theme'
PERSONALIZE_KEY = r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'
THEME_PREFS = ('light', 'dark', 'auto')
THEME_LABELS = ('浅色', '深色', '自动')

def _reg_read_str(key, name):
    k = wintypes.HKEY()
    if advapi32.RegOpenKeyExW(0x80000001, key, 0, 0x20019, ctypes.byref(k)) != 0:
        return None
    try:
        buf = ctypes.create_unicode_buffer(256)
        size = wintypes.DWORD(512)
        rc = advapi32.RegQueryValueExW(k, name, None, None, buf, ctypes.byref(size))
        return buf.value if rc == 0 else None
    finally:
        advapi32.RegCloseKey(k)

def get_theme_pref():
    v = (_reg_read_str(THEME_KEY, THEME_NAME) or 'auto').lower()
    return v if v in THEME_PREFS else 'auto'

def set_theme_pref(v):
    if v not in THEME_PREFS:
        return False, '无效主题'
    k = wintypes.HKEY()
    rc = advapi32.RegCreateKeyExW(0x80000001, THEME_KEY, 0, None, 0, 0x20006,
                                  None, ctypes.byref(k), None)
    if rc != 0:
        return False, '无法写入主题设置（%d）' % rc
    try:
        data = v.encode('utf-16-le')
        rc = advapi32.RegSetValueExW(k, THEME_NAME, 0, 1, data, len(data))
        return (True, '') if rc == 0 else (False, '写入失败（%d）' % rc)
    finally:
        advapi32.RegCloseKey(k)

def system_is_light():
    k = wintypes.HKEY()
    if advapi32.RegOpenKeyExW(0x80000001, PERSONALIZE_KEY, 0, 0x20019, ctypes.byref(k)) != 0:
        return True
    try:
        v = wintypes.DWORD()
        typ = wintypes.DWORD()
        size = wintypes.DWORD(4)
        rc = advapi32.RegQueryValueExW(k, 'AppsUseLightTheme', None,
                                       ctypes.byref(typ), ctypes.byref(v),
                                       ctypes.byref(size))
        return (v.value != 0) if rc == 0 else True
    finally:
        advapi32.RegCloseKey(k)

def effective_theme():
    pref = get_theme_pref()
    if pref == 'auto':
        return 'light' if system_is_light() else 'dark'
    return pref

# ---------- 低电量提醒阈值（0=关闭） ----------
LOW_ALERT_OPTIONS = (20, 15, 10, 0)
LOW_ALERT_KEY = 'LowAlertPct'

def get_low_alert_pct():
    k = wintypes.HKEY()
    if advapi32.RegOpenKeyExW(0x80000001, THEME_KEY, 0, 0x20019, ctypes.byref(k)) != 0:
        return 20
    try:
        v = wintypes.DWORD()
        typ = wintypes.DWORD()
        size = wintypes.DWORD(4)
        rc = advapi32.RegQueryValueExW(k, LOW_ALERT_KEY, None,
                                       ctypes.byref(typ), ctypes.byref(v),
                                       ctypes.byref(size))
        return int(v.value) if rc == 0 else 20
    finally:
        advapi32.RegCloseKey(k)

def set_low_alert_pct(pct):
    if pct not in LOW_ALERT_OPTIONS:
        return False, '无效阈值'
    k = wintypes.HKEY()
    rc = advapi32.RegCreateKeyExW(0x80000001, THEME_KEY, 0, None, 0, 0x20006,
                                  None, ctypes.byref(k), None)
    if rc != 0:
        return False, '无法写入提醒设置（%d）' % rc
    try:
        v = wintypes.DWORD(pct)
        rc = advapi32.RegSetValueExW(k, LOW_ALERT_KEY, 0, 4,
                                     ctypes.byref(v), 4)
        return (True, '') if rc == 0 else (False, '写入失败（%d）' % rc)
    finally:
        advapi32.RegCloseKey(k)

def _rgb(r, g, b):
    return (b << 16) | (g << 8) | r  # COLORREF = 0x00BBGGRR

THEME_COLORS = {
    'light': {
        'bg': _rgb(250, 250, 252), 'fg': _rgb(30, 32, 38),
        'muted': _rgb(110, 116, 128), 'accent': _rgb(0, 120, 215),
        'track': _rgb(226, 230, 236), 'btn_bg': _rgb(240, 242, 246),
        'btn_border': _rgb(198, 204, 212), 'btn_fg': _rgb(30, 32, 38),
        'check_fg': _rgb(255, 255, 255),
    },
    'dark': {
        'bg': _rgb(32, 34, 39), 'fg': _rgb(235, 238, 244),
        'muted': _rgb(148, 154, 166), 'accent': _rgb(76, 165, 255),
        'track': _rgb(58, 62, 70), 'btn_bg': _rgb(48, 51, 58),
        'btn_border': _rgb(78, 83, 94), 'btn_fg': _rgb(235, 238, 244),
        'check_fg': _rgb(18, 20, 24),
    },
}

# ---------- 电量 / 充放电日志 ----------
LOG_PATH = os.path.join(_app_dir(), 'battery_log.csv')
LOG_HEARTBEAT = 300  # 无变化时 5 分钟记一次心跳
LOG_HEADER = 'ts,time,pct,ac,charging,mode,voltage_mV,charge_mW,discharge_mW,remaining_mWh\n'

def _clean_rate(v):
    return v if (v is not None and 0 <= v < 0xFFFFFFFF) else 0

def today_usage():
    """从 CSV 统计今日放电时长(秒)与耗电量(mWh)，休眠/关机断档不计入"""
    try:
        with open(LOG_PATH, 'r', encoding='utf-8-sig') as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        if not lines or not lines[0].startswith('ts,'):
            return None
        today = time.strftime('%Y-%m-%d')
        data = []
        for ln in lines[1:]:
            r = ln.split(',')
            if len(r) < 10 or not r[1].startswith(today):
                continue
            data.append((int(r[0]), int(r[3]), _clean_rate(int(r[8]))))
        secs, mwh = 0, 0.0
        for i in range(1, len(data)):
            dt = data[i][0] - data[i - 1][0]
            if dt <= 0 or dt > 600 or data[i - 1][1] != 0:
                continue
            secs += dt
            mwh += data[i - 1][2] * dt / 3600.0
        return secs, mwh
    except Exception:
        return None

# ---------- 电池寿命（设计/满充容量、循环次数），仅启动时读一次 ----------
_HEALTH = None
_HEALTH_TRIED = False
_HEALTH_DONE = False
_HEALTH_LOCK = threading.Lock()

_ZH_LABELS = {
    'NAME': '名称', 'MANUFACTURER': '制造商', 'DESIGN CAPACITY': '设计容量',
    'FULL CHARGE CAPACITY': '完全充电容量', 'CYCLE COUNT': '循环次数',
}

def read_battery_health():
    """通过 powercfg /batteryreport 读取一次并缓存；返回电池健康信息 dict"""
    global _HEALTH, _HEALTH_TRIED, _HEALTH_DONE
    if _HEALTH_TRIED:
        return _HEALTH
    with _HEALTH_LOCK:
        if _HEALTH_TRIED:
            return _HEALTH
        _HEALTH_TRIED = True
    path = os.path.join(tempfile.gettempdir(), 'batterytray_report.html')
    try:
        subprocess.run(['powercfg', '/batteryreport', '/output', path],
                       creationflags=0x08000000,  # CREATE_NO_WINDOW
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15, check=False)
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            html = f.read()
        def grab(label, pattern, cast):
            for name in (label, _ZH_LABELS.get(label)):
                m = re.search(r'<span class="label">' + name + r'</span></td><td>\s*' + pattern, html)
                if m:
                    return cast(m.group(1))
            return None
        num = lambda s: int(s.replace(',', ''))
        design = grab('DESIGN CAPACITY', r'([\d,]+)', num)
        full = grab('FULL CHARGE CAPACITY', r'([\d,]+)', num)
        if design and full:
            _HEALTH = {
                'name': grab('NAME', r'([^<]+?)\s*</td>', str.strip),
                'manufacturer': grab('MANUFACTURER', r'([^<]+?)\s*</td>', str.strip),
                'design': design,
                'full': full,
                'cycles': grab('CYCLE COUNT', r'(\d+)', int),
                'health': full * 100.0 / design,
            }
    except Exception:
        pass
    finally:
        _HEALTH_DONE = True
        try:
            os.remove(path)
        except OSError:
            pass
    return _HEALTH

# ---------- 生成 32x32 纯数字电量图标 (5x7 点阵放大 2 倍，缩放到 16x16 时锐利) ----------
# 底部横条：仅在接通电源时显示（含养护停充），颜色表示充电模式（白=养护，黄=常规，红=快充）
# (x, y, w, h, BGR)
MODE_MARKS = {
    'Storage': [(9, 26, 14, 2, (255, 255, 255))],  # 白
    'Normal':  [(9, 26, 14, 2, (0, 210, 255))],    # 黄
    'Quick':   [(9, 26, 14, 2, (60, 60, 239))],    # 红
}

DIGITS = {
    '0': ('01110', '10001', '10011', '10101', '11001', '10001', '01110'),
    '1': ('00100', '01100', '00100', '00100', '00100', '00100', '01110'),
    '2': ('01110', '10001', '00001', '00010', '00100', '01000', '11111'),
    '3': ('11110', '00001', '00001', '01110', '00001', '00001', '11110'),
    '4': ('00010', '00110', '01010', '10010', '11111', '00010', '00010'),
    '5': ('11111', '10000', '11110', '00001', '00001', '10001', '01110'),
    '6': ('00110', '01000', '10000', '11110', '10001', '10001', '01110'),
    '7': ('11111', '00001', '00010', '00100', '01000', '01000', '01000'),
    '8': ('01110', '10001', '10001', '01110', '10001', '10001', '01110'),
    '9': ('01110', '10001', '10001', '01111', '00001', '00010', '01100'),
    '-': ('00000', '00000', '00000', '11111', '00000', '00000', '00000'),
}

def make_battery_icon(pct, plugged=False, unknown=False, mode=None):
    """纯电量数字图标：无电池外形、无闪电；底部横条仅在接通电源时显示，颜色表示充电模式"""
    W = H = 32
    text = '--' if (unknown or pct == 0xFF) else ('%d' % pct).zfill(2)[-2:]
    # 前景色 (BGR)，按电量分档
    if unknown or pct == 0xFF:
        fill = (205, 205, 205)
    elif pct > 50:
        fill = (94, 197, 34)
    elif pct >= 20:
        fill = (11, 158, 245)
    else:
        fill = (60, 60, 239)
    outline = (35, 35, 35)  # 1px 深色描边，明暗主题均清晰
    gw, gap, scale = 5 * 2, 2, 2
    total_w = len(text) * gw + (len(text) - 1) * gap
    x0 = (W - total_w) // 2
    y0 = 8  # 略微上移，给底部模式标记留出空间
    mask = set()
    for ci, ch in enumerate(text):
        rows = DIGITS.get(ch, DIGITS['-'])
        cx = x0 + ci * (gw + gap)
        for ry, row in enumerate(rows):
            for rx, bit in enumerate(row):
                if bit == '1':
                    for dy in range(scale):
                        for dx in range(scale):
                            mask.add((cx + rx * scale + dx, y0 + ry * scale + dy))
    px = bytearray(W * H * 4)
    def put(x, y, color):
        if 0 <= x < W and 0 <= y < H:
            off = ((H - 1 - y) * W + x) * 4
            px[off:off+4] = bytes(color) + b'\xff'
    for x, y in mask:
        for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            if (x + dx, y + dy) not in mask:
                put(x + dx, y + dy, outline)
    for x, y in mask:
        put(x, y, fill)
    # 底部横条：仅在接通电源时显示（含养护停充），颜色表示充电模式；先统一描边再填色
    marks = []
    if plugged and not (unknown or pct == 0xFF):
        marks = MODE_MARKS.get((mode or '').capitalize(), [])
    for mx, my, mw, mh, _ in marks:
        for yy in range(my - 1, my + mh + 1):
            for xx in range(mx - 1, mx + mw + 1):
                put(xx, yy, outline)
    for mx, my, mw, mh, color in marks:
        for yy in range(my, my + mh):
            for xx in range(mx, mx + mw):
                put(xx, yy, color)
    # ICO 数据: ICONDIR(6) + ICONDIRENTRY(16) + BITMAPINFOHEADER(40) + XOR + AND
    xor_size = W * H * 4
    and_size = W * 4  # 1bpp, 每行 4 字节对齐
    header = struct_pack('<HHH', 0, 1, 1)
    entry = struct_pack('<BBBBHHII', W, H, 0, 0, 1, 32, 40 + xor_size + and_size, 22)
    bih = struct_pack('<IiiHHIIiiII', 40, W, H * 2, 1, 32, 0, xor_size + and_size, 0, 0, 0, 0)
    data = header + entry + bih + bytes(px) + bytes(and_size)
    return data

def struct_pack(fmt, *args):
    import struct
    return struct.pack(fmt, *args)

def icon_from_ico(data):
    user32.CreateIconFromResourceEx.restype = wintypes.HICON
    user32.CreateIconFromResourceEx.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
        wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    # CreateIconFromResourceEx 只接受 DIB 部分（跳过 22 字节 ICO 头）
    dib = data[22:]
    buf = ctypes.create_string_buffer(dib)
    return user32.CreateIconFromResourceEx(buf, len(dib), True, 0x00030000, 32, 32, 0)

# ---------- Win32 托盘与消息循环 ----------
WM_USER = 0x0400
WM_TRAY = WM_USER + 1
WM_ACTIVATE_INSTANCE = user32.RegisterWindowMessageW('BatteryTrayActivateInstance')
WM_TIMER = 0x0113
WM_COMMAND = 0x0111
WM_CLOSE = 0x0010
WM_SETTEXT = 0x000C
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_SHARED = 0x8000
WM_DESTROY = 0x0002
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04
NIF_INFO = 0x10
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
MF_CHECKED = 0x0008
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0008
TPM_RETURNCMD = 0x0100
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_CAPTION_SYSMENU = 0x00C80000
SW_RESTORE = 9
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_SETTINGCHANGE = 0x001A
WM_THEMECHANGED = 0x031A
WM_LBUTTONDOWN = 0x0201
WM_SETFONT = 0x0030
DT_CENTER = 0x0001
DT_SINGLELINE = 0x0020
DT_VCENTER = 0x0004
DT_RIGHT = 0x0002
DT_NOPREFIX = 0x0800
COLOR_WINDOWTEXT = 8
COLOR_HIGHLIGHT = 13
COLOR_BTNFACE = 15
COLOR_GRAYTEXT = 17

class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD),
        ('hWnd', wintypes.HWND),
        ('uID', wintypes.UINT),
        ('uFlags', wintypes.UINT),
        ('uCallbackMessage', wintypes.UINT),
        ('hIcon', wintypes.HICON),
        ('szTip', wintypes.WCHAR * 128),
        ('dwState', wintypes.DWORD),
        ('dwStateMask', wintypes.DWORD),
        ('szInfo', wintypes.WCHAR * 256),
        ('uTimeout', wintypes.UINT),
        ('szInfoTitle', wintypes.WCHAR * 64),
        ('dwInfoFlags', wintypes.DWORD),
        ('guidItem', GUID),
        ('hBalloonIcon', wintypes.HICON),
    ]

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)

class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ('style', wintypes.UINT),
        ('lpfnWndProc', WNDPROC),
        ('cbClsExtra', ctypes.c_int),
        ('cbWndExtra', ctypes.c_int),
        ('hInstance', wintypes.HINSTANCE),
        ('hIcon', wintypes.HICON),
        ('hCursor', wintypes.HANDLE),
        ('hbrBackground', wintypes.HANDLE),
        ('lpszMenuName', wintypes.LPCWSTR),
        ('lpszClassName', wintypes.LPCWSTR),
    ]

class POINT(ctypes.Structure):
    _fields_ = [('x', wintypes.LONG), ('y', wintypes.LONG)]

class RECT(ctypes.Structure):
    _fields_ = [('left', wintypes.LONG), ('top', wintypes.LONG),
                ('right', wintypes.LONG), ('bottom', wintypes.LONG)]

class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [('hdc', wintypes.HDC), ('fErase', wintypes.BOOL),
                ('rcPaint', RECT), ('fRestore', wintypes.BOOL),
                ('fIncUpdate', wintypes.BOOL), ('rgbReserved', ctypes.c_ubyte * 32)]

class MSG(ctypes.Structure):
    _fields_ = [('hwnd', wintypes.HWND), ('message', wintypes.UINT),
                ('wParam', wintypes.WPARAM), ('lParam', wintypes.LPARAM),
                ('time', wintypes.DWORD), ('pt', POINT)]

def setup_prototypes():
    """64 位下必须显式声明句柄类型，否则句柄会被截断为 32 位"""
    H = wintypes.HANDLE
    U = wintypes.UINT
    user32.CreateIconFromResourceEx.argtypes = [ctypes.c_void_p, U, wintypes.BOOL, U, ctypes.c_int, ctypes.c_int, U]
    user32.CreateIconFromResourceEx.restype = wintypes.HICON
    user32.LoadImageW.argtypes = [H, ctypes.c_void_p, U, ctypes.c_int, ctypes.c_int, U]
    user32.LoadImageW.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = U
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = U
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        H, H, H, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, U, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, U, U]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostMessageW.argtypes = [wintypes.HWND, U, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, U, ctypes.c_void_p]
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = H
    user32.AppendMenuW.argtypes = [H, U, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.TrackPopupMenu.argtypes = [H, U, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
    user32.TrackPopupMenu.restype = ctypes.c_int
    user32.DestroyMenu.argtypes = [H]
    user32.SendMessageW.argtypes = [wintypes.HWND, U, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetSysColorBrush.argtypes = [ctypes.c_int]
    user32.GetSysColorBrush.restype = H
    user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.BeginPaint.restype = wintypes.HDC
    user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(RECT), H]
    user32.FrameRect.argtypes = [wintypes.HDC, ctypes.POINTER(RECT), H]
    user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int,
                                 ctypes.POINTER(RECT), U]
    user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT), wintypes.BOOL]
    user32.GetSysColor.argtypes = [ctypes.c_int]
    user32.GetSysColor.restype = wintypes.DWORD
    gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wintypes.DWORD] * 8 + [wintypes.LPCWSTR]
    gdi32.CreateFontW.restype = H
    gdi32.SelectObject.argtypes = [wintypes.HDC, H]
    gdi32.SelectObject.restype = H
    gdi32.DeleteObject.argtypes = [H]
    gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.DWORD]
    gdi32.SetTextColor.restype = wintypes.DWORD
    gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.CreateSolidBrush.argtypes = [wintypes.DWORD]
    gdi32.CreateSolidBrush.restype = H
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = H
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

setup_prototypes()

def load_app_icon(hinst):
    """加载应用图标：打包后取 EXE 内嵌资源(ID=1)，源码运行时取同目录 BatteryTray.ico"""
    try:
        h = user32.LoadImageW(hinst, ctypes.c_void_p(1), IMAGE_ICON, 0, 0, LR_SHARED)
        if h:
            return h
    except Exception:
        pass
    path = os.path.join(_app_dir(), 'BatteryTray.ico')
    if os.path.isfile(path):
        try:
            return user32.LoadImageW(None, path, IMAGE_ICON, 32, 32,
                                     LR_LOADFROMFILE | LR_SHARED)
        except Exception:
            pass
    return None

class App:
    def __init__(self):
        self.hwnd = None
        self.hicon = None
        self.app_icon = None
        self.icon_key = None  # 图标状态缓存，未变化时不重建 HICON
        self.menu_map = {}
        self.taskbar_restart_msg = user32.RegisterWindowMessageW('TaskbarCreated')
        self.low_alerted = False
        self.critical_alerted = False
        self.last_theme = effective_theme()
        self.settings_hwnd = None
        # Win32 窗口类会长期持有 lpfnWndProc 指针，回调对象必须全程保活，
        # 不能在每次打开窗口时重建替换（旧回调被 GC 后调用即崩溃）。
        self.wndproc_ref = WNDPROC(self.wndproc)
        self.settings_proc_ref = WNDPROC(self.settings_wndproc)
        self.ui_fonts = []
        self.last_log_ts = 0
        self.last_log_pct = None
        self.last_log_state = None
        self.power_samples = []  # (ts, discharge_mW, remaining_mWh)，最近 10 分钟
        self.last_battery = None  # 供设置窗口读取的最近一次采样
        self.last_detail = None

    def status_text(self, b, d=None):
        if b is None:
            return '电池状态读取失败'
        pct = '未知' if b['unknown'] else '%d%%' % b['pct']
        if b['ac'] == 1:
            power = '已接通电源' + ('（充电中）' if b['charging'] else '')
        elif b['ac'] == 0:
            power = '使用电池'
        else:
            power = '电源状态未知'
        extra = ''
        if b['secs'] is not None and b['ac'] == 0:
            h, m = divmod(b['secs'] // 60, 60)
            extra = ' · 剩余 %d:%02d' % (h, m)
        elec = ''
        if d is None:
            d = get_battery_detail()
        if d and d.get('voltage_mV'):
            v = d['voltage_mV']
            rate = d.get('charge_mW') or d.get('discharge_mW') or 0
            if rate >= 0 and rate != 0xFFFFFFFF:
                elec = '%.2fV %.2fA %.1fW' % (v / 1000.0, rate / v, rate / 1000.0)
            else:
                elec = '%.2fV' % (v / 1000.0)
        lines = ['电量 %s · %s%s' % (pct, power, extra),
                 '充电：%s' % charge_mode_name()]
        if elec:
            lines.append(elec)
        return '\n'.join(lines)

    def notify(self, msg, info=None, title='BatteryTray'):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self.hicon
        nid.szTip = msg[:127]
        if info:
            nid.uFlags |= NIF_INFO
            nid.szInfo = info[:255]
            nid.szInfoTitle = title[:63]
            nid.uTimeout = 5000
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def refresh(self, info=None, title='BatteryTray'):
        b = get_battery()
        d = get_battery_detail()
        self.last_battery, self.last_detail = b, d
        self.record_sample(b, d)
        # 接通电源即显示模式横条（养护模式到上限停充时也算接入充电）
        plugged = bool(b and b['ac'] == 1)
        key = (b['pct'] if b else 0, plugged,
               b['unknown'] if b else True, get_charge_mode())
        if key != self.icon_key:
            if self.hicon:
                user32.DestroyIcon(self.hicon)
            self.hicon = icon_from_ico(make_battery_icon(*key))
            self.icon_key = key
        # 自动主题：系统深浅色变化时及时同步设置窗口
        theme = effective_theme()
        if theme != self.last_theme:
            self.last_theme = theme
            if self.settings_hwnd:
                self._apply_theme(self.settings_hwnd)
                user32.InvalidateRect(self.settings_hwnd, None, True)
        tip = self.status_text(b, d)
        self.notify(tip, info=info, title=title)
        self._check_low_battery(b)

    def _check_low_battery(self, b):
        """低电量提醒：每次离开电源跌破阈值提醒一次，<=10% 再单独提醒一次"""
        threshold = get_low_alert_pct()
        if not threshold or not b or b['unknown'] or b['ac'] != 0:
            self.low_alerted = False
            self.critical_alerted = False
            return
        pct = b['pct']
        if pct > threshold + 5:
            self.low_alerted = False
            self.critical_alerted = False
        elif pct <= threshold and not self.low_alerted:
            self.low_alerted = True
            if pct > 10:
                self.notify(self.status_text(b),
                            info='电量仅剩 %d%%，请及时充电。' % pct,
                            title='低电量提醒')
        if pct <= 10 and not self.critical_alerted:
            self.critical_alerted = True
            self.notify(self.status_text(b),
                        info='电量严重不足（%d%%），请尽快接通电源。' % pct,
                        title='电量危急')
        elif pct > 15:
            self.critical_alerted = False

    def record_sample(self, b, d):
        """更新滑动功率窗口，并按变化触发 + 5 分钟心跳写入 CSV"""
        if not b or b['unknown'] or not d or d.get('voltage_mV') is None:
            return
        now = time.time()
        dis = _clean_rate(d.get('discharge_mW'))
        rem = d.get('remaining_mWh')
        self.power_samples.append((now, dis, rem))
        self.power_samples = [s for s in self.power_samples if now - s[0] <= 600]
        mode = charge_mode_name()
        state = (b['ac'], b['charging'], mode)
        changed = (b['pct'] != self.last_log_pct or state != self.last_log_state
                   or now - self.last_log_ts >= LOG_HEARTBEAT)
        if not changed:
            return
        self.last_log_pct, self.last_log_state, self.last_log_ts = b['pct'], state, now
        row = (int(now), time.strftime('%Y-%m-%d %H:%M:%S'), b['pct'], b['ac'],
               1 if b['charging'] else 0, mode, d.get('voltage_mV'),
               _clean_rate(d.get('charge_mW')), dis, rem or 0)
        try:
            new = not os.path.exists(LOG_PATH)
            with open(LOG_PATH, 'a', encoding='utf-8-sig' if new else 'utf-8', newline='') as f:
                if new:
                    f.write(LOG_HEADER)
                f.write(','.join(str(x) for x in row) + '\n')
        except Exception:
            pass

    def estimate_remaining(self):
        """用最近 10 分钟平均放电功率估算剩余续航"""
        b = get_battery()
        if not b or b['ac'] != 0:
            return '当前未使用电池'
        now = time.time()
        samples = [s for s in self.power_samples if now - s[0] <= 600 and s[1] > 0]
        if len(samples) < 2:
            return '数据积累中'
        avg_mw = sum(s[1] for s in samples) / len(samples)
        rem_mwh = samples[-1][2]
        if not rem_mwh:
            h = read_battery_health()
            rem_mwh = b['pct'] * (h['design'] if h else 60000) / 100.0
        if avg_mw <= 0 or rem_mwh <= 0:
            return '数据积累中'
        mins = rem_mwh * 60.0 / avg_mw
        hh, mm = divmod(int(mins), 60)
        return '约 %d 小时 %02d 分' % (hh, mm)

    def live_info(self):
        """从最近一次采样缓存拼出设置窗口的实时状态，绘制时不调用 COM"""
        b, d = self.last_battery, self.last_detail
        if not b:
            return ('未知', '—', '—', '—', '—', '—', '—')
        pct = '未知' if b['unknown'] else '%d%%' % b['pct']
        if b['ac'] == 1:
            supply = '已接通电源' + ('（充电中）' if b['charging'] else '')
        elif b['ac'] == 0:
            supply = '使用电池'
        else:
            supply = '电源状态未知'
        volt = amp = watt = rem = '—'
        if d and d.get('voltage_mV'):
            v = d['voltage_mV']
            rate = _clean_rate(d.get('charge_mW')) or _clean_rate(d.get('discharge_mW'))
            volt = '%.2f V' % (v / 1000.0)
            amp = '%.2f A' % (rate / v)
            watt = '%.1f W' % (rate / 1000.0)
            if d.get('remaining_mWh'):
                rem = '%d mWh' % d['remaining_mWh']
        return (pct, supply, charge_mode_name(), volt, amp, watt, rem)

    @staticmethod
    def usage_text():
        u = today_usage()
        if not u:
            return '今日用电：暂无记录'
        secs, mwh = u
        hh, mm = divmod(int(secs) // 60, 60)
        return '今日用电：%d 小时 %02d 分 · %d mWh' % (hh, mm, int(mwh))

    def wndproc(self, hwnd, msg, wparam, lparam):
        try:
            return self._wndproc_impl(hwnd, msg, wparam, lparam)
        except Exception:
            # 绝不让 Python 异常穿出 Win32 回调，否则 pythonw 下可能触发 0xc000041d
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _wndproc_impl(self, hwnd, msg, wparam, lparam):
        if msg == WM_ACTIVATE_INSTANCE:
            self.refresh()  # 静默刷新，不弹「已在运行」提示
            return 0
        if msg == WM_SETTINGCHANGE or msg == WM_THEMECHANGED:
            self.last_theme = effective_theme()
            if self.settings_hwnd:
                self._apply_theme(self.settings_hwnd)
                user32.InvalidateRect(self.settings_hwnd, None, True)
            return 0
        if msg == WM_TRAY:
            ev = lparam & 0xFFFF
            if ev in (WM_LBUTTONUP, WM_RBUTTONUP):
                self.show_menu()
            return 0
        if msg == self.taskbar_restart_msg:
            self.notify(self.status_text(get_battery()))
            return 0
        if msg == WM_TIMER:
            if wparam == 1:
                self.refresh()
            return 0
        if msg == WM_COMMAND:
            cmd = wparam & 0xFFFF
            action = self.menu_map.get(cmd)
            if action == 'exit':
                user32.PostMessageW(hwnd, WM_DESTROY, 0, 0)
            elif action and action.startswith('charge:'):
                code = action[7:]
                ok, err = set_charge_mode(code)
                name = next((n for c, n, _ in CHARGE_MODES if c == code), code)
                if ok:
                    self.refresh(info='已切换到「%s」' % name, title='充电模式')
                else:
                    self.refresh(info='切换失败：%s' % err, title='充电模式')
            elif action == 'settings':
                self.show_settings()
            return 0
        if msg == WM_DESTROY:
            if self.settings_hwnd:
                user32.PostMessageW(self.settings_hwnd, WM_CLOSE, 0, 0)
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            if self.hicon:
                user32.DestroyIcon(self.hicon)
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def show_menu(self):
        cur = (get_charge_mode() or '').lower()
        hmenu = user32.CreatePopupMenu()
        self.menu_map = {}
        idx = 100
        for code, name, reg in CHARGE_MODES:
            flags = MF_STRING | (MF_CHECKED if reg.lower() == cur else 0)
            user32.AppendMenuW(hmenu, flags, idx, name)
            self.menu_map[idx] = 'charge:' + code
            idx += 1
        user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(hmenu, MF_STRING, idx, '设置')
        self.menu_map[idx] = 'settings'
        idx += 1
        user32.AppendMenuW(hmenu, MF_STRING, idx, '退出')
        self.menu_map[idx] = 'exit'
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self.hwnd)
        cmd = user32.TrackPopupMenu(hmenu, TPM_RETURNCMD | TPM_LEFTALIGN | TPM_BOTTOMALIGN,
                                    pt.x, pt.y, 0, self.hwnd, None)
        user32.DestroyMenu(hmenu)
        if cmd:
            user32.PostMessageW(self.hwnd, WM_COMMAND, cmd, 0)

    @staticmethod
    def _ui_font(px, bold=False):
        return gdi32.CreateFontW(-px, 0, 0, 0, 700 if bold else 400,
                                 0, 0, 0, 1, 4, 0, 5, 0, 'Microsoft YaHei UI') & 0xFFFFFFFF

    def _apply_theme(self, hwnd):
        """让窗口标题栏也跟随深色/浅色主题"""
        if not hwnd:
            return
        try:
            dark = 1 if effective_theme() == 'dark' else 0
            dwmapi = ctypes.windll.dwmapi
            for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE / 旧版兼容
                v = ctypes.c_int(dark)
                dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), 4)
        except Exception:
            pass

    def _paint_settings(self, hwnd):
        if len(self.ui_fonts) < 4:
            return
        pal = THEME_COLORS[effective_theme()]
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        brushes = {}
        try:
            for key in ('bg', 'track', 'accent', 'muted', 'btn_bg', 'btn_border'):
                brushes[key] = gdi32.CreateSolidBrush(pal[key])
            fg, muted, accent = pal['fg'], pal['muted'], pal['accent']
            tb, ab, cb = brushes['track'], brushes['accent'], brushes['muted']
            def text(s, x, y, w, h, font, color, align=0):
                old = gdi32.SelectObject(hdc, font)
                gdi32.SetTextColor(hdc, color)
                gdi32.SetBkMode(hdc, 1)
                r = RECT(x, y, x + w, y + h)
                user32.DrawTextW(hdc, s, -1, ctypes.byref(r),
                                 align | DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX)
                gdi32.SelectObject(hdc, old)
            def line(y):
                r = RECT(20, y, 380, y + 1)
                user32.FillRect(hdc, ctypes.byref(r), tb)
            def button(label, x, y, w, h, fill, border, color):
                r = RECT(x, y, x + w, y + h)
                user32.FillRect(hdc, ctypes.byref(r), fill)
                user32.FrameRect(hdc, ctypes.byref(r), border)
                text(label, x, y, w, h, self.ui_fonts[2], color, DT_CENTER)
            f_title, f_big, f_body, f_small = self.ui_fonts
            r = RECT(0, 0, 400, 660)
            user32.FillRect(hdc, ctypes.byref(r), brushes['bg'])
            text('电池信息', 20, 14, 360, 26, f_title, fg)
            # 绘制阶段只读内存缓存，绝不在这里跑 powercfg 子进程阻塞 UI
            h = _HEALTH
            if h:
                user32.KillTimer(hwnd, 2)
                hpct = h['health'] + 1e-9
                text('%.1f%%' % hpct, 20, 44, 130, 42, f_big, accent)
                text('电池寿命', 152, 56, 200, 24, f_body, muted)
                r = RECT(20, 92, 380, 100)
                user32.FillRect(hdc, ctypes.byref(r), tb)
                fw = 20 + int(360 * max(0, min(100, hpct)) / 100.0)
                r2 = RECT(20, 92, fw, 100)
                user32.FillRect(hdc, ctypes.byref(r2), ab)
                model = h.get('name') or ''
                if h.get('manufacturer'):
                    model += ' · ' + h['manufacturer']
                if model:
                    text(model, 20, 110, 360, 22, f_body, muted)
                text('设计容量 %d mWh  ·  满充容量 %d mWh' % (h['design'], h['full']),
                     20, 134, 360, 22, f_small, muted)
                text('循环次数 %s 次' % (h['cycles'] if h['cycles'] is not None else '未知'),
                     20, 156, 360, 22, f_small, muted)
            elif not _HEALTH_DONE:
                text('正在读取电池信息…', 20, 60, 360, 24, f_body, muted)
                user32.SetTimer(hwnd, 2, 300, None)
            else:
                text('电池寿命信息暂不可用', 20, 60, 360, 24, f_body, muted)
            line(184)
            text('实时状态', 20, 196, 360, 26, f_title, fg)
            pct, supply, mode, volt, amp, watt, rem = self.live_info()
            text('电量', 20, 228, 160, 24, f_body, fg)
            text('%s · %s' % (pct, supply), 180, 228, 200, 24, f_body, fg, DT_RIGHT)
            text('充电模式', 20, 254, 160, 24, f_body, fg)
            text(mode, 180, 254, 200, 24, f_body, accent, DT_RIGHT)
            text('电压 ' + volt, 20, 284, 115, 26, f_small, fg)
            text('电流 ' + amp, 142, 284, 115, 26, f_small, fg)
            text('功率 ' + watt, 265, 284, 115, 26, f_small, fg)
            text('剩余容量', 20, 312, 160, 24, f_body, fg)
            text(rem, 180, 312, 200, 24, f_body, fg, DT_RIGHT)
            line(342)
            text('使用统计', 20, 354, 360, 26, f_title, fg)
            text('预计剩余续航', 20, 386, 180, 24, f_body, fg)
            text(self.estimate_remaining(), 200, 386, 180, 24, f_body, accent, DT_RIGHT)
            u = today_usage()
            if u:
                hh, mm = divmod(int(u[0]) // 60, 60)
                usage_s, watt_s = '%d 小时 %02d 分' % (hh, mm), '%d mWh' % int(u[1])
            else:
                usage_s, watt_s = '暂无记录', '—'
            text('今日用电', 20, 412, 180, 24, f_body, fg)
            text(usage_s, 200, 412, 180, 24, f_body, fg, DT_RIGHT)
            text('今日耗电', 20, 438, 180, 24, f_body, fg)
            text(watt_s, 200, 438, 180, 24, f_body, fg, DT_RIGHT)
            line(468)
            box = RECT(20, 480, 38, 498)
            if is_autostart():
                user32.FillRect(hdc, ctypes.byref(box), ab)
                old = gdi32.SelectObject(hdc, f_body)
                gdi32.SetTextColor(hdc, pal['check_fg'])
                gdi32.SetBkMode(hdc, 1)
                user32.DrawTextW(hdc, '✓', -1, ctypes.byref(box),
                                 DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
                gdi32.SelectObject(hdc, old)
            else:
                user32.FrameRect(hdc, ctypes.byref(box), cb)
            text('随系统启动', 48, 476, 200, 26, f_body, fg)
            text('主题', 20, 506, 60, 28, f_body, fg)
            pref = get_theme_pref()
            for i, (key, label) in enumerate(zip(THEME_PREFS, THEME_LABELS)):
                sel = (pref == key)
                button(label, 90 + 90 * i, 506, 84, 28,
                       ab if sel else brushes['btn_bg'],
                       ab if sel else brushes['btn_border'],
                       pal['check_fg'] if sel else fg)
            low_pct = get_low_alert_pct()
            text('低电量提醒', 20, 538, 160, 28, f_body, fg)
            button(('%d%%' % low_pct) if low_pct else '关闭', 250, 538, 104, 28,
                   brushes['btn_bg'], brushes['btn_border'],
                   accent if low_pct else muted)
            button('打开记录', 20, 578, 160, 30,
                   brushes['btn_bg'], brushes['btn_border'], pal['btn_fg'])
            button('关闭', 220, 578, 160, 30,
                   brushes['btn_bg'], brushes['btn_border'], pal['btn_fg'])
        finally:
            for b in brushes.values():
                gdi32.DeleteObject(b)
            user32.EndPaint(hwnd, ctypes.byref(ps))

    def settings_wndproc(self, hwnd, msg, wparam, lparam):
        try:
            return self._settings_wndproc_impl(hwnd, msg, wparam, lparam)
        except Exception:
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _settings_wndproc_impl(self, hwnd, msg, wparam, lparam):
        if msg == WM_TIMER:
            if wparam == 2:
                if _HEALTH:
                    user32.KillTimer(hwnd, 2)
                user32.InvalidateRect(hwnd, None, True)
            elif wparam == 3:  # 实时电参数定时刷新
                self.refresh()
                user32.InvalidateRect(hwnd, None, True)
            return 0
        if msg == WM_ERASEBKGND:
            b = gdi32.CreateSolidBrush(THEME_COLORS[effective_theme()]['bg'])
            try:
                r = RECT(0, 0, 400, 660)
                user32.FillRect(wparam, ctypes.byref(r), b)
            finally:
                gdi32.DeleteObject(b)
            return 1
        if msg == WM_SETTINGCHANGE or msg == WM_THEMECHANGED:
            self._apply_theme(hwnd)
            user32.InvalidateRect(hwnd, None, True)
            return 0
        if msg == WM_PAINT:
            self._paint_settings(hwnd)
            return 0
        if msg == WM_LBUTTONDOWN:
            x, y = lparam & 0xFFFF, (lparam >> 16) & 0xFFFF
            if 16 <= x <= 240 and 472 <= y <= 506:  # 随系统启动
                enable = not is_autostart()
                ok, err = set_autostart(enable)
                if not ok:
                    self.refresh(info='设置失败：%s' % err, title='设置')
                user32.InvalidateRect(hwnd, None, True)
            elif 90 <= x <= 354 and 506 <= y <= 534:  # 主题三选一
                idx = max(0, min(2, (x - 90) // 90))
                ok, err = set_theme_pref(THEME_PREFS[idx])
                if ok:
                    self._apply_theme(hwnd)
                else:
                    self.refresh(info='设置失败：%s' % err, title='设置')
                user32.InvalidateRect(hwnd, None, True)
            elif 250 <= x <= 354 and 538 <= y <= 566:  # 低电量阈值循环切换
                cur = get_low_alert_pct()
                nxt = LOW_ALERT_OPTIONS[(LOW_ALERT_OPTIONS.index(cur) + 1)
                                        % len(LOW_ALERT_OPTIONS)]
                ok, err = set_low_alert_pct(nxt)
                if not ok:
                    self.refresh(info='设置失败：%s' % err, title='设置')
                self.low_alerted = False
                self.critical_alerted = False
                user32.InvalidateRect(hwnd, None, True)
            elif 20 <= x <= 180 and 578 <= y <= 608:  # 打开记录
                try:
                    if not os.path.exists(LOG_PATH):
                        with open(LOG_PATH, 'w', encoding='utf-8-sig') as f:
                            f.write(LOG_HEADER)
                    os.startfile(LOG_PATH)
                except Exception:
                    self.refresh(info='无法打开记录文件', title='设置')
            elif 220 <= x <= 380 and 578 <= y <= 608:  # 关闭
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            return 0
        if msg == WM_COMMAND:
            cid = wparam & 0xFFFF
            if cid == 3:  # 关闭按钮
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            elif cid == 4:  # 打开记录
                try:
                    if not os.path.exists(LOG_PATH):
                        with open(LOG_PATH, 'w', encoding='utf-8-sig') as f:
                            f.write(LOG_HEADER)
                    os.startfile(LOG_PATH)
                except Exception:
                    self.refresh(info='无法打开记录文件', title='设置')
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.KillTimer(hwnd, 2)
            user32.KillTimer(hwnd, 3)
            self.settings_hwnd = None
            for f in self.ui_fonts:
                if f:
                    gdi32.DeleteObject(f)
            self.ui_fonts = []
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def show_settings(self):
        if self.settings_hwnd:
            user32.InvalidateRect(self.settings_hwnd, None, True)
            user32.ShowWindow(self.settings_hwnd, SW_RESTORE)
            user32.SetForegroundWindow(self.settings_hwnd)
            return
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self.settings_proc_ref
        wc.hInstance = hinst
        wc.hIcon = self.app_icon
        wc.hbrBackground = None  # 由 WM_ERASEBKGND 按当前主题填充
        wc.lpszClassName = 'BatteryTraySettingsClass'
        if not user32.RegisterClassW(ctypes.byref(wc)) and kernel32.GetLastError() != 1410:
            return
        self.ui_fonts = [self._ui_font(18, True), self._ui_font(32, True),
                         self._ui_font(14), self._ui_font(13)]
        x = (user32.GetSystemMetrics(0) - 400) // 2
        y = (user32.GetSystemMetrics(1) - 680) // 2
        self.settings_hwnd = user32.CreateWindowExW(
            0, 'BatteryTraySettingsClass', '设置',
            WS_CAPTION_SYSMENU | WS_VISIBLE, x, y, 400, 680,
            None, None, hinst, None)
        if not self.settings_hwnd:
            return
        if self.app_icon:
            user32.SendMessageW(self.settings_hwnd, WM_SETICON, ICON_BIG, self.app_icon)
            user32.SendMessageW(self.settings_hwnd, WM_SETICON, ICON_SMALL, self.app_icon)
        self._apply_theme(self.settings_hwnd)
        # 首次打开即同步一次实时数据，随后每 2 秒在窗口内刷新
        self.refresh()
        user32.SetTimer(self.settings_hwnd, 3, 2000, None)
        # 强制同步完成首帧绘制，避免窗口先弹出空白再等 WM_PAINT
        user32.InvalidateRect(self.settings_hwnd, None, True)
        user32.UpdateWindow(self.settings_hwnd)
        user32.SetForegroundWindow(self.settings_hwnd)

    def run(self):
        hinst = kernel32.GetModuleHandleW(None)
        self.app_icon = load_app_icon(hinst)
        wc = WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = self.wndproc_ref
        wc.hInstance = hinst
        wc.hIcon = self.app_icon
        wc.lpszClassName = 'BatteryTrayClass'
        if not user32.RegisterClassW(ctypes.byref(wc)):
            err = kernel32.GetLastError()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise ctypes.WinError(err)
        self.hwnd = user32.CreateWindowExW(0, 'BatteryTrayClass', 'BatteryTray',
                                           0, 0, 0, 0, 0, None, None, hinst, None)
        if not self.hwnd:
            raise ctypes.WinError()
        if self.app_icon:
            user32.SendMessageW(self.hwnd, WM_SETICON, ICON_BIG, self.app_icon)
            user32.SendMessageW(self.hwnd, WM_SETICON, ICON_SMALL, self.app_icon)
        # 后台预热电池健康报告（约 1 秒），避免首次打开设置窗口时卡顿
        threading.Thread(target=read_battery_health, daemon=True).start()
        self.refresh()
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self.hicon
        nid.szTip = self.status_text(get_battery())[:127]
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        user32.SetTimer(self.hwnd, 1, 5000, None)
        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        return 0

# ---------- 单实例防重入 ----------
_MUTEX_NAME = r'Local\BatteryTray_SingleInstance'
_SINGLE_INSTANCE_MUTEX = None  # 进程生命周期内保活，进程退出由系统自动释放

def _find_existing_window():
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    return user32.FindWindowW('BatteryTrayClass', 'BatteryTray')

def acquire_single_instance():
    """返回 (是否首个实例, 已有实例窗口句柄)；非首个实例直接退出，不重复建托盘图标"""
    global _SINGLE_INSTANCE_MUTEX
    existing = _find_existing_window()
    if existing:
        return False, existing
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    h = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if not h:
        return True, None
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(h)
        return False, _find_existing_window()
    _SINGLE_INSTANCE_MUTEX = h
    return True, None

def main():
    owned, existing = acquire_single_instance()
    if not owned:
        if existing:
            user32.PostMessageW(existing, WM_ACTIVATE_INSTANCE, 0, 0)
        return 0
    return App().run()

def selftest():
    b = get_battery()
    print('Battery:', b)
    print('ChargeMode:', get_charge_mode(), charge_mode_name())
    print('AutoStart:', is_autostart(), _autostart_cmd())
    print('Theme:', get_theme_pref(), '->', effective_theme(),
          '(system light=%s)' % system_is_light())
    print('LowAlert:', get_low_alert_pct())
    print('Health:', read_battery_health())
    print('Log:', LOG_PATH, '|', App().usage_text())
    print('WrapPlugin:', bool(_get_wrap_action()))
    print('Detail:', get_battery_detail())
    print('Tooltip:', App().status_text(b))
    for m in ('Normal', 'Storage', 'Quick'):
        data = make_battery_icon(59, True, False, m)
        h = icon_from_ico(data)
        print('ICO %-8s bytes=%d hIcon=%s' % (m, len(data), h))
        if h:
            user32.DestroyIcon(h)
    return 0

if __name__ == '__main__':
    if '--selftest' in sys.argv:
        sys.exit(selftest())
    sys.exit(main())
