# ci-watcher 部署说明

部署日期：2026-06-14  
执行者：Codex  
目标服务器：`133.133.135.53`

## 部署位置

`ci-watcher` 已部署在目标服务器：

```text
/opt/ci-watcher
```

主要文件：

```text
/opt/ci-watcher/ci_watcher.py
/opt/ci-watcher/README.md
/opt/ci-watcher/ci-watcher-spec.md
/opt/ci-watcher/config.example.json
/opt/ci-watcher/cron.example
/opt/ci-watcher/tests/test_ci_watcher.py
```

运行配置：

```text
/etc/ci-watcher/config.json
```

Token 环境文件：

```text
/etc/ci-watcher/ci-watcher.env
```

该文件权限为 `0600`，归属 `mask:mask`，包含 `CI_WATCHER_GITEA_TOKEN`。不要把真实 token 写入文档、日志或提交记录。

文件内容使用 `export` 形式，确保 cron 启动的 Python 进程可以读取环境变量：

```bash
export CI_WATCHER_GITEA_TOKEN="..."
```

状态与日志：

```text
/var/lib/ci-watcher/state.json
/var/lib/ci-watcher/ci-watcher.lock
/var/log/ci-watcher/ci-watcher.log
```

## 当前启动方式

已安装到 `mask` 用户 crontab，每分钟执行一次，非 dry-run 模式：

```cron
* * * * * . /etc/ci-watcher/ci-watcher.env && /usr/bin/python3 /opt/ci-watcher/ci_watcher.py --config /etc/ci-watcher/config.json
```

查看 crontab：

```bash
crontab -l
```

## 手动运行

在服务器上手动执行一次正式检查：

```bash
set -a
. /etc/ci-watcher/ci-watcher.env
set +a
/usr/bin/python3 /opt/ci-watcher/ci_watcher.py --config /etc/ci-watcher/config.json
```

注意：当前部署按用户要求直接启用正式模式，不使用 `--dry-run`。

## 查看日志

查看最近日志：

```bash
tail -n 100 /var/log/ci-watcher/ci-watcher.log
```

持续观察：

```bash
tail -f /var/log/ci-watcher/ci-watcher.log
```

典型正常日志：

```text
INFO ci-watcher started
INFO found 0 in_progress jobs
INFO ci-watcher finished
```

如果发现卡住 job，日志中会记录静默 job、workflow run，以及重跑请求结果。

## 查看状态

状态文件：

```bash
cat /var/lib/ci-watcher/state.json
```

格式化查看：

```bash
python3 -m json.tool /var/lib/ci-watcher/state.json
```

当前状态文件用于记录 job 日志长度、静默计时、workflow 重跑额度和清理信息。

## 验证命令

运行单元测试：

```bash
cd /opt/ci-watcher
python3 -m unittest discover -s tests -v
```

语法编译检查：

```bash
cd /opt/ci-watcher
PYTHONPYCACHEPREFIX=/tmp/ci-watcher-pycache python3 -m py_compile ci_watcher.py tests/test_ci_watcher.py
rm -rf /tmp/ci-watcher-pycache
```

`/opt/ci-watcher` 归 root 管理，普通用户不能在该目录写 `__pycache__`，因此编译检查使用临时 pycache 目录。

## 停止或恢复

临时停止：

```bash
crontab -l | grep -v '/opt/ci-watcher/ci_watcher.py' | crontab -
```

恢复：

```bash
(crontab -l 2>/dev/null | grep -v '/opt/ci-watcher/ci_watcher.py' || true; echo '* * * * * . /etc/ci-watcher/ci-watcher.env && /usr/bin/python3 /opt/ci-watcher/ci_watcher.py --config /etc/ci-watcher/config.json') | crontab -
```

## 本次部署验证结果

已完成：

- 服务器 Python：`Python 3.12.3`
- 单元测试：20 项通过
- 语法编译：通过
- Gitea API Token：认证通过
- 管理员 Actions jobs API：返回 `200`
- cron：已安装到 `mask` 用户
- 手动正式运行：退出码 `0`
- cron 自动触发：已在 `2026-06-14 21:48:01 +08:00` 写入日志
- 当前运行中 job 数：`0`
- 状态文件已生成
- 日志文件已生成

手动运行日志摘要：

```text
INFO ci-watcher started
INFO found 0 in_progress jobs
INFO ci-watcher finished
```
