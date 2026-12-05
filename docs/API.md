# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 档期领片动作

| 动作 | 作用 |
| --- | --- |
| `register-slot` | 在档期下登记节目档及该片名的检索/使用条件 |
| `plan-slots` | 为档期内未领片的档做全局分配：先最大化授权档数，再比总相关度，同片不重复 |
| `claim-slot` | 按 `expected_plan` 确认领片；属于可重放动作，重试与同一 Idempotency-Key 不重复发凭证 |
| `release-slot` | 退片，节目档回到 open，占用的片名释放给下一次计划 |
| `read-booking` | 回读各档推荐、命中片名、候选以及 held/suspended 领片状态（实时复核授权） |

`claim-slot` 在推荐已被重排刷新时返回 409 `recommendation_changed`；两个节目档并发抢同一部片时，
后提交者收到 409 `state_conflict`。
