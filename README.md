# GTA6 转译包管理器 (`v1.3.0`)

面向 Windows（Python 3.12+ / Tkinter 标准库，无第三方运行依赖）的 GTA6 转译包桌面管理工具。支持独立运行与游戏目录覆盖两种部署模式的事务式安全切换、跨转译包存档同步与时光机快照、Darner 画质预设管理，以及 Darner 运行日志中文体检。

> 成品免安装单文件 EXE 请前往本仓库 **[Releases](releases)** 下载 `GTA6转译包管理器_v1.3.0.exe`。

## 核心功能

- **多模式安全部署与一键还原**
  - 自动识别独立转译 ZIP、独立转译文件夹（支持直接挂载或复制到激活目录）、单文件 EXE 启动器及游戏目录覆盖补丁。
  - 覆盖部署前自动校验并备份原文件（含 SHA-256 摘要与 NTFS 附加流校验），清除时原子回滚；内置残留进程扫描与清理。
- **跨转译包存档同步与时光机快照（`v1.2.0`+）**
  - 按 Title ID 自动探测 Darner、Leila、Leonida (mandy)、旧版 VIctory、中央存档库及自定义存档目录。
  - 基于共同基线识别单向更新与双边冲突，支持启动前询问、退出后安全归档、差异预览与最近 20 份历史快照一键恢复。
- **Darner F1 画质预设管理（`v1.3.0`）**
  - 原字节保真保存/重命名/删除/切换 `darner-settings.txt`，应用前展示逐键差异并自动保留最近 10 份备份。
- **Darner 日志中文体检（`v1.3.0`）**
  - 独立子进程流式解析大型 `darner-play-*.log`，汇总帧率、插帧标记、显存占用与预算、着色器编译及告警摘录。
- **隔离沙箱与版本管理**
  - 支持 `--sandbox` 沙箱测试隔离宿主机配置与存档；每个交付版本冻结在 `versions\vX.Y.Z\` 下，支持一键切换/回滚稳定版。

## 快速开始

### 方式一：直接运行成品 EXE
前往本仓库 **Releases** 下载 `GTA6转译包管理器_v1.3.0.exe`（SHA-256：`C315633014F27491D790EEEED8EACC543A014DBFEF2A55EC4975E5CD28939CB2`），放到任意可写目录双击即可使用（首次运行会在同级创建 `shared_runtime`）。

### 方式二：从源码运行 / 打包
- 环境要求：Windows 10/11 + 带 Tkinter 的 **Python 3.12+**。
- 启动稳定版：双击根目录 `启动当前稳定版.bat`（或 `versions\v1.3.0\启动本版本.bat`）。
- 沙箱测试：双击 `versions\v1.3.0\沙箱测试本版本.bat`。
- 自动化测试：
  ```powershell
  python -B -m unittest discover -s "versions/v1.3.0/tests" -v
  ```
- 打包为单文件 EXE：双击 `versions\v1.3.0\build_tools\打包为EXE.bat`。

## 项目文档

- [使用说明.md](使用说明.md) — 启动、部署模式、沙箱测试与打包说明
- [VERSIONING.md](VERSIONING.md) — 版本冻结、升级、回滚与共享数据兼容规范
- [versions/v1.3.0/CHANGELOG.md](versions/v1.3.0/CHANGELOG.md) — `v1.3.0` 完整变更与验证记录
- [versions/v1.3.0/AUDIT_REPORT.md](versions/v1.3.0/AUDIT_REPORT.md) — 安全与数据一致性审计报告

## 声明

本仓库仅包含开源管理工具源码与文档，**不包含任何游戏本体文件、游戏资源或第三方转译器二进制文件**。
