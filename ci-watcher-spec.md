# ci-watcher 规格说明

## 1. 目标

`ci-watcher` 用于监控 Gitea Actions 中正在运行的 CI job。

当任意 job 连续超过指定时间没有新增日志时，`ci-watcher` 使用 Gitea 官方 API 重新运行该 job 所属的整个 workflow run。

初版只交付代码和文档，暂不部署。

## 2. 运行环境

| 项目 | 规格 |
| --- | --- |
| Gitea 地址 | `http://133.133.135.53:20001` |
| Gitea 版本 | `1.26.1` |
| 操作系统 | Ubuntu `24.04.4 LTS` |
| Python | `/usr/bin/python3` |
| Python 版本 | `3.12.3` |
| 依赖 | 仅使用 Python 标准库 |
| 调度方式 | cron 每分钟执行一次 |
| API 身份 | `rvpt-robot` 的 Personal Access Token |

Token 通过环境变量提供：

```bash
CI_WATCHER_GITEA_TOKEN="..."
```

配置文件和日志中不得写入真实 Token。

## 3. 监控范围

监控当前 Gitea 服务中的全部仓库，不限定组织或仓库。

只处理状态为：

```text
in_progress
```

的 job。

不处理：

- `queued` 或 `waiting` job；
- 已完成 job；
- 离线 runner；
- 长时间排队但尚未被 runner 领取的 workflow。

通过管理员级 API 查询全部运行中 job：

```http
GET /api/v1/admin/actions/jobs?status=in_progress
Authorization: token <PAT>
```

PAT 必须具备调用该 API 的权限。

## 4. 核心流程

```text
cron 每分钟启动 ci-watcher
→ 获取文件锁
→ 查询全部 in_progress job
→ 轻量探测每个 job 的日志长度
→ 更新本地状态
→ 按 workflow run 汇总静默 job
→ 对符合条件的 workflow run 调用官方重跑 API
→ 清理超过 7 天的历史状态
→ 原子写入状态文件
→ 释放文件锁并退出
```

## 5. 日志变化判定

### 5.1 轻量探测

禁止每分钟下载完整 job 日志。

对每个运行中的 job 请求日志文件的第一个字节：

```http
GET /api/v1/repos/{owner}/{repo}/actions/jobs/{job_id}/logs
Range: bytes=0-0
Authorization: token <PAT>
```

当前 Gitea 实例已验证支持：

```http
HTTP/1.1 206 Partial Content
Content-Length: 1
Content-Range: bytes 0-0/21016
```

其中 `21016` 是日志总字节数。

### 5.2 判定规则

| 情况 | 行为 |
| --- | --- |
| 日志长度增加 | 更新 `last_log_growth_at` |
| 日志长度不变 | 保留原有 `last_log_growth_at` |
| 日志长度由 `0` 变为正数 | 更新 `last_log_growth_at` |
| 日志 API 请求失败 | 跳过本轮，记录告警 |
| 未返回 `206` | 跳过本轮，记录告警 |
| 缺少或无法解析 `Content-Range` | 跳过本轮，记录告警 |

API 异常期间：

- 不更新日志长度；
- 不累计静默时间；
- 不触发重跑；
- 不退化为完整日志下载。

## 6. 空日志处理

job 进入 `in_progress` 后，日志可能仍为 `0` 字节。

计时起点：

1. 优先使用 job API 返回的有效 `started_at`；
2. 如果 `started_at` 缺失或异常，例如 `1970-01-01T00:00:00Z`，使用 `ci-watcher` 首次发现该 job 的时间。

只要日志开始增长，就更新最后日志输出时间。

## 7. 静默阈值

默认阈值：

```text
30 分钟
```

配置项：

```json
{
  "silent_minutes": 30
}
```

判定条件：

```text
当前时间 - last_log_growth_at >= silent_minutes
```

初版不提供 workflow 或 job 白名单，也不支持按 job 设置不同阈值。

## 8. Workflow 汇总与重跑

监控粒度是 job，处置粒度是 workflow run。

如果同一 workflow run 中有多个 job 同时静默：

```text
workflow run #791
├── job #1144：静默超过 30 分钟
└── job #1145：静默超过 30 分钟
```

只发送一次 workflow 重跑请求，并记录全部静默 job：

```http
POST /api/v1/repos/{owner}/{repo}/actions/runs/{run_id}/rerun
Authorization: token <PAT>
```

初版只允许使用 Gitea 官方 REST API，不使用网页端内部取消接口。

## 9. 重跑额度

同一原始 workflow 链路最多自动重跑一次。

```text
原始 workflow run
└── 自动重跑生成的新 run
    └── 再次卡住：仅记录告警，不继续重跑
```

规则：

| 情况 | 行为 |
| --- | --- |
| 首次检测到静默 | 调用重跑 API |
| 重跑 API 成功 | 消耗该链路唯一一次额度 |
| 重跑 API 失败 | 不消耗额度，后续 cron 继续尝试 |
| 原 workflow 已不再运行 | 停止重试 |
| 重跑后的新 workflow 再次卡住 | 仅记录告警 |

状态中必须保留原始 workflow 链路标识，避免形成无限重跑循环。

如果 Gitea 已返回 `run_attempt > 1`，即使本地状态文件刚建立，也保守地视为该 workflow 已重跑过，不再自动触发重跑。这样可以避免状态文件重建后形成循环。

## 10. API 失败处理

### 10.1 查询 job 失败

- 记录错误；
- 本轮停止检查；
- 不修改已有 job 的静默时间；
- 进程以非零状态退出。

### 10.2 日志探测失败

- 仅跳过对应 job；
- 保留上一次有效状态；
- 不累计静默时间；
- 继续检查其他 job。

### 10.3 重跑失败

- 记录 workflow、静默 job 和 API 错误；
- 不消耗重跑额度；
- 后续每分钟继续尝试；
- 直到重跑成功，或原 workflow 不再处于 `in_progress`。

## 11. 并发控制

使用 Python 标准库：

```python
fcntl.flock()
```

锁文件默认路径：

```text
/var/lib/ci-watcher/ci-watcher.lock
```

规则：

```text
新进程启动
→ 尝试获取非阻塞排他锁
→ 成功：正常执行
→ 已被占用：记录日志并立即退出
```

文件锁只限制 `ci-watcher` 自身并发，不影响 runner 并行执行 job。

## 12. 状态持久化

默认状态文件：

```text
/var/lib/ci-watcher/state.json
```

要求：

- 使用 JSON 格式；
- 写入临时文件后通过重命名原子替换；
- 状态文件损坏时记录错误并拒绝执行重跑；
- 已结束 job 和 workflow 状态保留 `7` 天；
- 每次执行时自动清理过期记录。

建议结构：

```json
{
  "version": 1,
  "jobs": {
    "1144": {
      "job_id": 1144,
      "run_id": 791,
      "owner": "AI-CI",
      "repo": "1780400772976",
      "name": "Build, Test, and Run",
      "log_size": 21016,
      "first_seen_at": "2026-06-02T12:00:00Z",
      "last_log_growth_at": "2026-06-02T12:04:30Z",
      "last_successful_probe_at": "2026-06-02T12:04:30Z",
      "completed_at": null
    }
  },
  "workflow_chains": {
    "791": {
      "root_run_id": 791,
      "rerun_consumed": false,
      "rerun_succeeded_at": null,
      "last_dry_run_warning_at": null,
      "completed_at": null
    }
  }
}
```

具体字段允许在实现时调整，但必须满足重跑链路识别、静默判定和 7 天清理要求。

## 13. 日志输出

默认日志文件：

```text
/var/log/ci-watcher/ci-watcher.log
```

初版仅输出本地日志，不发送 webhook。

至少记录：

- 进程启动与结束；
- 文件锁冲突；
- 查询到的运行中 job 数量；
- 日志探测失败；
- 静默 job 信息；
- workflow 重跑请求；
- 重跑成功或失败；
- dry-run 模拟重跑；
- 状态清理数量；
- 未处理异常。

日志不得包含 PAT。

## 14. Dry Run

支持：

```bash
/usr/bin/python3 ci_watcher.py --config /etc/ci-watcher/config.json --dry-run
```

`--dry-run` 模式仍然执行：

- API 查询；
- 日志长度探测；
- 状态更新；
- 静默判断；
- 历史清理；
- 本地日志记录。

但不会调用重跑 API，也不会消耗重跑额度。

示例日志：

```text
DRY-RUN: workflow run #791 would be rerun because stalled jobs: #1144, #1145
```

为避免刷屏，同一 workflow 的 dry-run 告警默认每 `30` 分钟最多记录一次。

配置项：

```json
{
  "dry_run_warning_interval_minutes": 30
}
```

## 15. 配置文件

默认路径：

```text
/etc/ci-watcher/config.json
```

示例：

```json
{
  "gitea_url": "http://133.133.135.53:20001",
  "token_env": "CI_WATCHER_GITEA_TOKEN",
  "silent_minutes": 30,
  "retention_days": 7,
  "dry_run_warning_interval_minutes": 30,
  "state_file": "/var/lib/ci-watcher/state.json",
  "lock_file": "/var/lib/ci-watcher/ci-watcher.lock",
  "log_file": "/var/log/ci-watcher/ci-watcher.log",
  "request_timeout_seconds": 15
}
```

## 16. Cron 示例

正式运行：

```cron
* * * * * CI_WATCHER_GITEA_TOKEN='...' /usr/bin/python3 /opt/ci-watcher/ci_watcher.py --config /etc/ci-watcher/config.json
```

观察阶段：

```cron
* * * * * CI_WATCHER_GITEA_TOKEN='...' /usr/bin/python3 /opt/ci-watcher/ci_watcher.py --config /etc/ci-watcher/config.json --dry-run
```

实际部署时应通过权限受限的环境文件提供 Token，而不是直接写入 crontab。

## 17. 交付物

当前仓库中需要交付：

```text
ci-watcher/
├── ci_watcher.py
├── config.example.json
├── README.md
├── cron.example
└── tests/
    └── test_ci_watcher.py
```

暂不执行服务器部署。

## 18. 测试范围

单元测试至少覆盖：

- 配置解析；
- PAT 环境变量读取；
- `Content-Range` 日志长度解析；
- 日志增长时刷新时间；
- 日志静默超过阈值；
- 空日志计时；
- 异常 `started_at` 回退；
- 日志 API 失败时跳过；
- 非 `206` 响应时跳过；
- 同一 workflow 多个静默 job 只重跑一次；
- 重跑失败后保留重试资格；
- 重跑成功后消耗额度；
- 重跑链路最多一次；
- dry-run 不调用重跑 API；
- dry-run 告警限流；
- 文件锁冲突；
- 状态原子写入；
- 7 天历史清理；
- 状态文件损坏时拒绝重跑。

## 19. 验收标准

满足以下条件即可验收：

1. 每次日志探测最多下载 `1` 字节正文。
2. 单个日志 API 故障不会误触发重跑。
3. 任意 job 静默超过阈值后，所属 workflow 最多收到一次重跑请求。
4. 多个并行 job 卡住不会导致重复重跑。
5. 重跑 API 暂时失败后能够在后续 cron 中继续尝试。
6. 自动重跑生成的新 workflow 再次卡住时不会无限重跑。
7. 两个 `ci-watcher` 进程无法同时执行检查。
8. Token 不出现在配置、状态或日志中。
9. 所有测试可使用 `/usr/bin/python3` 和标准库运行。
10. `--dry-run` 可用于部署前观察，不产生任何重跑操作。
