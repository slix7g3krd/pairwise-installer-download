# pairwise-installer-download

## 领域

应用开发

## 主题

安装包下载与校验

## 说明

下载按断点续传、完成按哈希校验、取消按临时清理、命名按版本区分、路径按安装器读取、失败按可重试。

## 目录

- `desktop/__init__.py`
- `desktop/installer.py`：15 个入口（6 个修复场景 + 9 个生命周期入口），纯标准库实现
- `tests/test_installer.py`：仓库自带 15 个参数化契约用例（`f(1) is not None`，未改动）
- `tests/test_installer_fixes.py`：六项修复的深度行为回归（含真实本地 HTTP Range 端到端）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q                 # 契约 15 项 + 行为回归 102 项，共 117 passed
python desktop/installer.py         # 模块直跑自检：15 个入口 f(1) 全绿
```

独立行为自检（仓库外，223 项不变量 + 15×10 脏输入扫荡）：

```bash
python3 -I /home/zhangfeng/feedback/installer_selfcheck/behavior_check.py
```

## 六项修复的实现对照

| 题面缺陷 | 修复方针 | 入口 | 关键实现与可验证不变量 |
| --- | --- | --- | --- |
| 下载到 90% 断网，重新点击从零开始 | 下载按断点续传 | `ins_resume` | `.part` + `.state.json` 检查点（每块 flush+fsync+原子更新 `committed_offset`）；重开先 `reconcile_part` 对账，再发 `Range: bytes=<offset>-`（206）追加。场景精确复现 640KiB 包断在 589824（90%），重新点击只取最后 65536 字节，节省 589824 字节，落地 SHA256 与源一致；旧路径对照为截断重下全部 655360 字节 |
| 下载完成无校验，安装时报包损坏且不知原因 | 完成按哈希校验 | `ins_hash_check` | 发布元数据带整包 SHA256，落地前流式校验；不符即结构化 `checksum_mismatch`（带期望/实际）、隔离坏包到 `quarantine/`、自动重下，通过后才允许 `parse_package_blob`（BGP1 包格式含负载哈希尾）安装；报告给出中文原因。场景中第一次传输翻转 1 字节被拦截，第二次干净通过；旧路径无闸门，直接解析坏包抛 `package_corrupt` |
| 安装中取消，临时文件残留占几百兆 | 取消按临时清理 | `ins_temp_cleanup` | `InstallStaging` 暂存区（含 320MiB 稀疏负载 + 多文件，逻辑 ≥328MiB、≥8 路径）在取消时 `purge` 整目录 `shutil.rmtree` 并统计回收字节；`ConnectionRegistry` 关闭真实 socketpair，对端立即 EOF。下载缓存里的可续传 `.part` 与安装暂存分离，取消安装不误删。旧路径对照为仅翻标志、残留 ≥300MiB、连接泄漏且对端 recv 超时阻塞 |
| 新旧版本包同名，新包覆盖正在安装的旧包 | 命名按版本区分 | `ins_version_name` | 落地名由产品+版本生成 `DesktopApp-Setup-<version>.exe`（`parse_versioned_name` 可反解），同名服务器包 `DesktopAppSetup.exe` 不再成为落地路径；同版本目标已存在且哈希一致则零请求复用，否则按 `name (1).exe`、`name (2).exe` 链避让，绝不覆盖。场景验证在装旧包哈希前后不变、持有 fd 仍读到旧内容；旧路径用 `wb` 覆盖后，已打开的旧句柄经无缓冲 fd 读到的已是新内容 |
| 用户切换下载目录，安装器仍去旧目录找 | 路径按安装器读取 | `ins_path_read` | `SettingsStore` 原子读写 `installer-settings.json`；`download_via_settings_store` 每次下载前重新 `load()`，下载目录以当前配置为准，无硬编码旧目录。场景三次下载前两次切换目录（old→new→final），三个版本包分别落到三个当前目录且哈希全对；旧路径对照为缓存启动时旧目录，用户在新目录看不到文件、新包被写进旧目录 |
| 网络失败只能放弃，无重试 | 失败按可重试 | `ins_retry` | `RetryPolicy`/`backoff_delay` 指数退避（0.25s→0.5s，测试只记录不睡）；错误分类 `retryable`（连接重置/超时/5xx/校验不符）与不可重试（404/403）；可重试错误从检查点续传。主场景 3 次尝试偏移 `[0, 1179648, 1245184]`（90%→95%→完成）；自动重试耗尽后状态 `failed` 但进度持久（12288）且报告带 `retry_action`，用户再次调用即从断点恢复；404 快速失败但仍提供重试动作 |

## 九个生命周期入口

- `load_installer`：重启后读设置、扫描 `*.state.json`、对账 `.part`（截断未检查点尾巴/回退磁盘）、跳过损坏文档，并恢复任务续传。
- `build_installer`：把六条修复串成 8 步时间线（读路径→版本命名→续传→哈希→清理→重试→汇总），每步带事实证据且全部 ok。
- `render_installer`：渲染 5 行安装面板视图（中文状态、版本化包名、90% 断点进度、连接数、可重试失败提示）与精确汇总计数，另附纯文本面板。
- `validate_installer`：对设置与下载规格做字段级结构化校验，8 个坏配置 + 7 个坏规格全部返回错误码而不抛异常。
- `metrics_installer`：修复版/旧路径六项量化对照（节省字节、回收字节、覆盖数、路径跟随数、重试恢复数等）。
- `audit_installer`：6 行逐条审计（检查通过数/总数、fixed+naive 双证据、JSON 可序列化）并写只增 JSONL 审计日志。
- `fallback_installer`：10 个脏输入 + 坏设置/坏规格/损坏设置文件/冲突策略共 25+ 安全案例，全部 safe。
- `determinism_installer`：三次重复运行六个场景检查指纹一致，两次调用的 `fingerprints` 与 `entry_fingerprints` 完全相同（路径/墙钟不进检查指纹）。
- `replay_installer`：记录事件流（JSONL）并真实执行续传/哈希/命名护栏/取消清理/路径切换，核对 9 项不变量全部成立。

## 契约与健壮性

- 15 个入口签名均为 `f(*args, **kwargs)`，接受任意脏输入，绝不向调用方抛异常；`f(1)` 返回 `Report`（dict 子类），含 `ok`、`all_requirements_met`、`requirement_checks`、`failed_checks` 与 `fixed`/`naive` 证据，且可 `json.dumps(jsonable(...))`。
- 实现仅使用 Python 标准库（已在系统 Python 3.14 与评测 venv `/home/zhangfeng/.venvs/pairwise-cc`（仅 pytest）下分别跑通全部 117 项测试）。
- 真实 HTTP Range 端到端测试使用 `ThreadingHTTPServer` 临时端口，覆盖 206 区间、`Content-Range` 解析、预置 90% 检查点后续传与全新下载。
