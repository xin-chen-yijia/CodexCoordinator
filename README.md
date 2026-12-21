# Codex Coordinator 1.0

让同一台 Windows 电脑上的多个 Codex 会话并行修改 Git 工程。平时直接说需求。两个会话要写同一个文件时，后来的补丁会收到占用提示。需要独立开发时可创建 Worktree，开发结束后可按任务核对待验收文件。

**首次使用请读 [使用手册](docs/使用手册.md)，尤其是第 1 节。注册和信任是两步。**

- [需求与验收](docs/需求与验收.md)
- [验证记录](docs/验证记录.md)

## 安装与更新

在游戏仓库之外选择固定目录，使用已配置 GitHub SSH 的 PowerShell 执行以下命令。

```powershell
git clone git@github.com:xin-chen-yijia/CodexCoordinator.git
Set-Location CodexCoordinator
python -I -B -S .\cc.py install
```

每台电脑分别在 Codex CLI 的 `/hooks` 中审核并信任五项定义。更新前先检查变更，再在工具目录执行 `git pull --ff-only`。各电脑的预约、工作树及验收数据独立保存。

## 快速检查

在本目录打开 PowerShell，使用 Windows 上的 Python 3.12+ 和 Git for Windows。无第三方 Python 依赖。

```powershell
python -I -B -S .\cc.py doctor
python -I -B -S .\cc.py status
```

`doctor` 应列出 5 个定义。信任后在 Git 工程中完成一次真实编辑，再看近期事件。只有配置计数不能证明拦截已启用。

## 设计与边界

- `cc.py` 是命令入口，`hooks.py` 负责注册和收发 Codex 事件，`coord.py` 负责 SQLite 事务、预约和验收，`trees.py` 与 `recycle.ps1` 管理显式隔离的工作树。
- 数据位于 `.local`。不需要常驻服务、额外模型、网络数据库或独立界面。Git 仓库自身的 LFS、过滤器等仍可能需要网络。
- 自动协调仅覆盖启用了相同 Hook 的本机 Codex `apply_patch`。Shell 写入要显式预约，外部编辑器不会被锁住。没有公共包管理，不自动提交、推送、启动 Unity 或触发 Fusion 编织。
- 工具安装在受信任且可写的独立目录。只有你信任的人应能修改这些脚本。不要把 `.local` 放进云盘或纳入 Git。

调试入口为 `python -B -X utf8 test_coordinator.py`。每次在 `.test-runs` 下生成独立样例仓库，结束后可将对应轮次目录移入系统回收站。
