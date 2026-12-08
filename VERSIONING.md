# GTA6 转译包管理器版本管理

每个已交付的版本以 `versions\vX.Y.Z\` 为单位冻结。源码、测试、打包脚本、变更记录及对应构建产物留在该版本下。共享配置、激活包和备份继续使用 `shared_runtime\`，版本切换时保持原位。

## 从 v1.0.0 升级到 v1.1.0

1. 关闭管理器。在 PowerShell 进入 `E:\GTA6\start`，用以下命令复制现有版本。

   ```powershell
   Copy-Item -LiteralPath '.\versions\v1.0.0' -Destination '.\versions\v1.1.0' -Recurse
   ```

   复制前确认目标版本目录尚不存在。复制完成后，只在新目录内开发。新目录如果带有旧 `dist` 成品或旧 `_sandbox_runtime` 数据，只清理新目录中的副本。

2. 更新新版本 `src\runtime.py` 的 `VERSION` 和 `CHANGELOG.md`。保留 `src`、`tests` 和 `build_tools` 的相对结构和模块命名。单独列出功能、兼容性及验证变化。
3. 通过新版本的 `沙箱测试本版本.bat` 和全量单元测试验证。沙箱使用 `versions\v1.1.0\_sandbox_runtime\`，只接受该目录下 `game\` 内的测试游戏目录，并将独立包复制到沙箱中。验证至少覆盖读取旧配置、切换、覆盖还原、异常重试和启动入口。用测试副本验证真实输入时，也只在隔离目录写入。
4. 在新版本执行 `build_tools\打包为EXE.bat`，确认 `dist` 与 `releases` 中都生成新版本的独立 EXE。用新版本启动脚本再检查一次沙箱和版本号。
5. 关闭管理器。可双击新版本目录内的 `设为当前稳定版.bat`（或根目录 `切换稳定版.bat`）执行锁与状态检查并自动以 UTF-8 无 BOM 更新 `current_version.txt`；也可手动将 `current_version.txt` 改为一行目标版本号（UTF-8 无 BOM）。双击 `启动当前稳定版.bat` 验证。旧版本保持冻结。若要回滚，关闭新版本后运行根目录 `切换稳定版.bat` 选回旧版，或手动改回原版本号重新打开。

## 比较版本

用 VS Code、Beyond Compare 或 Git 比较两个版本的源码目录。以下命令可直接在 PowerShell 运行。

```powershell
git diff --no-index -- '.\versions\v1.0.0\src' '.\versions\v1.1.0\src'
```

即使项目未初始化 Git 仓库也可使用这个命令。返回码 `1` 表示存在差异。需要核对功能或构建变化时，继续比较 `tests`、`build_tools` 和各自的 `CHANGELOG.md`。

## 共享数据兼容要求

- 配置和状态均使用 `schema_version`。缺失字段采用本版本的默认值，未知字段原样保留。新版本应新增可选字段或提供向后兼容表示，保留已有字段的含义、值类型和备份相对路径。验证读取未来兼容字段并原样写回的行为。
- 覆盖部署的 `state.json` 和 `backups` 要配套保留。旧版本需要理解新版本写出的清单，包括 `phase`、`game_dir`、`backup_files`、`added_files`、`created_dirs` 及事务标识。若后续版本确需采用不兼容的部署格式，先使用可识别该格式的版本清除当前包并恢复原文件，再切换版本。
- `phase` 为 `deploying` 或 `clearing` 时，先在能够识别该清单的版本完成恢复。稳定版之间通过文件锁保护共享运行数据，每次使用一个管理器窗口。沙箱使用独立文件锁。
