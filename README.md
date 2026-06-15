# ci-watcher

`ci-watcher` 监控当前 Gitea 服务中全部正在运行的 Actions job。当任意 job 的日志持续静默超过阈值时，脚本通过 Gitea 官方 API 重跑该 job 所属的整个 workflow run。

完整需求与边界见 [ci-watcher-spec.md](./ci-watcher-spec.md)。

## 运行环境

- 目标服务器：Ubuntu `24.04.4 LTS`
- Python：`/usr/bin/python3`
- 已确认版本：Python `3.12.3`
- 依赖：仅 Python 标准库
- 调度方式：cron 每分钟启动一次

## 工作方式

脚本调用管理员级 API 获取全部 `in_progress` job：

```http
GET /api/v1/admin/actions/jobs?status=in_progress
```

日志变化通过轻量请求判定：

```http
GET /api/v1/repos/{owner}/{repo}/actions/jobs/{job_id}/logs
Range: bytes=0-0
```

服务端应返回：

```http
HTTP/1.1 206 Partial Content
Content-Range: bytes 0-0/21016
```

脚本只传输日志正文的第一个字节，并从 `Content-Range` 读取完整日志长度。日志接口失败或不返回 `206` 时，本轮跳过对应 job，不累计静默时间，也不会退化为全量下载。

## 配置

复制示例配置：

```bash
sudo install -d -m 0755 /etc/ci-watcher
sudo install -m 0644 config.example.json /etc/ci-watcher/config.json
```

创建状态与日志目录：

```bash
sudo install -d -m 0750 /var/lib/ci-watcher /var/log/ci-watcher
```

创建权限受限的 Token 环境文件：

```bash
sudo sh -c 'umask 077 && printf "%s\n" "CI_WATCHER_GITEA_TOKEN=\"替换为 rvpt-robot 的 PAT\"" > /etc/ci-watcher/ci-watcher.env'
```

PAT 必须能够调用管理员级 Actions API。配置文件和日志中不要写入真实 Token。

默认配置：

| 配置项 | 默认值 | 含义 |
| --- | --- | --- |
| `silent_minutes` | `30` | 日志静默阈值 |
| `retention_days` | `7` | 已结束状态保留天数 |
| `dry_run_warning_interval_minutes` | `30` | 同一 workflow 的 dry-run 告警间隔 |
| `request_timeout_seconds` | `15` | 单次 HTTP 请求超时 |

## 手工运行

部署前先使用 dry-run 观察：

```bash
set -a
. /etc/ci-watcher/ci-watcher.env
set +a
/usr/bin/python3 /opt/ci-watcher/ci_watcher.py \
  --config /etc/ci-watcher/config.json \
  --dry-run
```

确认检测行为符合预期后，再执行正式模式：

```bash
set -a
. /etc/ci-watcher/ci-watcher.env
set +a
/usr/bin/python3 /opt/ci-watcher/ci_watcher.py \
  --config /etc/ci-watcher/config.json
```

## Cron

[cron.example](./cron.example) 提供 dry-run 和正式模式示例。初次部署时只启用 dry-run 条目。

脚本使用 `fcntl.flock()` 获取非阻塞文件锁。如果上一次 cron 执行尚未结束，新进程会记录日志并直接退出，避免重复写入状态或重复触发重跑。

## 状态与日志

默认路径：

```text
状态文件：/var/lib/ci-watcher/state.json
锁文件：  /var/lib/ci-watcher/ci-watcher.lock
日志文件：/var/log/ci-watcher/ci-watcher.log
```

状态文件使用临时文件和原子替换写入。状态文件损坏时，脚本拒绝继续执行重跑。

## 测试

在项目目录运行：

```bash
/usr/bin/python3 -m unittest discover -s tests -v
/usr/bin/python3 -m py_compile ci_watcher.py tests/test_ci_watcher.py
```

Windows 本地开发环境也可运行单元测试，但正式执行依赖 Ubuntu 提供的 `fcntl.flock()`。

## 当前限制

- 只监控 `in_progress` job，不处理排队任务。
- 只使用 Gitea 官方 REST API，不调用网页端内部取消接口。
- 初版仅写本地日志，不发送通知。
- 同一 workflow run 的自动重跑额度最多为一次。
- 如果 Gitea 已返回 `run_attempt > 1`，脚本会保守地视为该 workflow 已重跑过，避免状态文件重建后形成循环。
