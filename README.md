# BatteryTray — 联想笔记本充电模式托盘工具

一个独立的 Windows 托盘小工具：只保留 **养护 / 常规 / 快充** 三种充电模式控制，不注入 `explorer.exe`，不依赖联想电脑管家的界面，常驻内存约 10 MB。

## 背景

联想电脑管家的桌面工具栏（DeskBand）常驻 `explorer.exe` 进程内，曾导致本机 `explorer.exe` 私有内存涨到 4.8 GB、句柄 3500+。分析提取出的 `QuickDeskBand_x64.dll`、`ThinkPowerPlugin.dll`、`WrapPlugin.dll` 后，确认真正下发电池充电模式的是联想插件总线上的一个动作调用，于是把这部分能力剥离成独立进程。

## 适用机型

- **已实测**：ThinkBook 15 G3 ITL（Machine Type `21A5`，11th Gen Intel Core i5-1155G7，BIOS `HRCN11WW V1.08`，联想电脑管家 `5.1.150.11202`），养护 / 常规 / 快充三种模式均可用。
- **同系列**：ThinkBook 15 G3 / 14 G3 等（含 ITL / ABA / ACL 等 Intel、AMD 变体）共用同一套联想电源管理插件与驱动，通常可直接使用；但具体模式取决于该机型的 BIOS 与电源管理驱动支持情况（联想官方说明：若电脑管家电池设置里只有「常规 / 快充」而无「养护」，则该机型不支持养护模式）。
- **其他机型**：电量、健康度、实时电参数、低电量提醒、主题与 CSV 记录等通用功能在任何 Windows 笔记本上都能用；仅「充电模式切换」依赖联想电源管理插件。
- **自测方法**：先看 `C:\Program Files (x86)\Lenovo\PCManager\` 下是否存在 `WrapPlugin.dll`，再看注册表 `HKCU\SOFTWARE\Lenovo\iMController\Contracts\SystemManagement.BatteryMgmt` 是否有 `BatteryChargeMode` 值；两者都在，基本即可切换。

## 功能

- **充电模式**：养护 / 常规 / 快充，右键菜单一键切换，带勾选状态。
- **纯数字托盘图标**：只显示电量百分比数字，颜色按电量分档（>50% 绿、20–50% 蓝、<20% 红）。
  - 底部横条仅在**接通电源**时显示，代表当前模式：养护=白、常规=黄、快充=红；使用电池时不显示。
- **悬停信息**：多行显示电量、供电状态、充电模式、电池电压/电流/功率（静置时显示 `0.00A 0.0W`）、预计剩余续航。
- **设置窗口**：
  - 随系统启动（写入 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`）
  - 电池寿命：设计容量、满充容量、健康度、循环次数（来自 `powercfg /batteryreport`，后台预热并缓存）
  - 实时电参数、今日用电/耗电统计
  - 低电量提醒阈值：20% / 15% / 10% / 关闭；≤10% 额外提醒一次「电量危急」，接通电源或回升后重置
  - 主题：浅色 / 深色 / 随系统自动（自动跟随 `AppsUseLightTheme`，并监听系统主题变更消息）
- **CSV 日志**：`battery_log.csv`（UTF-8-BOM），按电量/电源/模式变化触发 + 5 分钟心跳记录，便于后续统计使用时长与耗电。
- **单实例**：命名互斥体 `Local\BatteryTray_SingleInstance` + 隐藏窗口查找，重复启动静默退出，不弹多余提示。
- **轻量**：进程名固定 `BatteryTray`，不依赖第三方运行库，不联网。

## 目录结构

```text
.
├── BatteryTray_运行版/        # 可直接拷贝运行的成品（exe 不纳入 git）
│   ├── BatteryTray.exe
│   ├── start.bat
│   └── battery_log.csv        # 运行时生成
├── BatteryTray/               # 源码与图标生成脚本
│   ├── BatteryTray.py
│   └── make_icon.py
└── diagnostics/               # explorer DeskBand 注册表备份
```

## 使用

直接双击 `BatteryTray_运行版\BatteryTray.exe`（或 `start.bat`）。右键托盘图标切换模式、打开设置、退出。

需开机自启时在「设置」中勾选「随系统启动」。

## 底层原理

充电模式通过联想插件总线的动作下发（来自 `WrapPlugin.dll` 的导出函数）：

```text
NEWPLUGIN_WRAPPLUGIN_SETBATTERYCHARINGMODE
  参数 "0" -> 常规 Normal
  参数 "1" -> 养护 Storage
  参数 "2" -> 快充 Quick
```

当前模式从注册表读取并回验：

```text
HKCU\SOFTWARE\Lenovo\iMController\Contracts\SystemManagement.BatteryMgmt
  值 BatteryChargeMode = Normal / Storage / Quick
```

因此该工具**仅适用于带联想电源管理插件的联想笔记本**；其他机型可正常显示电量、健康度、电参数与日志，但无法切换充电模式。

### 数据来源与局限

- 电量/供电状态：`root\wmi\BatteryStatus` + `GetSystemPowerStatus`。
- 电压/电流/功率：电池侧 BMS 读数（WMI），**不是外置充电器的真实输出功率**；外置充电器输出需 USB-C PD/UCSI 协商信息或外置功率计实测。
- 电池寿命：`powercfg /batteryreport` 解析。

## 从源码运行 / 重新打包

```bash
# 运行（仅需 Python 3，纯 ctypes 调用 Win32，无需 pywin32）
pythonw BatteryTray\BatteryTray.py

# 自检
python BatteryTray\BatteryTray.py --selftest

# 生成应用图标 BatteryTray.ico（需 Pillow）
python BatteryTray\make_icon.py

# 打包单文件 exe（含应用图标）
python -m PyInstaller --onefile --noconsole --clean --name BatteryTray --icon BatteryTray\BatteryTray.ico BatteryTray\BatteryTray.py
```

## 说明

- 仅读取/写入本机注册表与 CSV 文件，无网络请求、无进程注入、无管理员权限要求。
- 充电模式最终由联想自身电源管理固件/驱动执行，本工具只负责发动作并回验注册表状态；请留意厂商对电池保养策略的说明。
