# 方案框架图

> 整套「主动式家庭管家」的框架图体系，按**总览 → 分层架构 → 两条核心数据流 → 横切设施**分层组织，每张图只讲一个层次，避免单图过大。
>
> 图中模块名对应 `backend/app/` 下的源码目录，可点链接直接看实现。

## 目录

| 图 | 说明 | 层级 |
| --- | --- | --- |
| [01 总览](01-total.yml.md) | 外部接入 → 双路径核心 → 部署底座，一眼看清全貌 | 总览 |
| [02 分层架构](02-layers.yml.md) | 接入层 / 核心服务层 / 依赖底座三层，依赖向下单向流动 | 架构分层 |
| [03 下行指令链](03-command-flow.yml.md) | 飞书/前端消息 → 快慢双路径 → 动作护栏 → HA | 数据流 |
| [04 主动事件链](04-event-flow.yml.md) | HA 事件 → 管线过滤 → 总线 → 主动推理 → 提案审批 → 通知 | 数据流 |
| [05 统一动作护栏](05-action-guard.yml.md) | 所有路径动作的唯一出口：ActionGuard 准入 → 风险分级 → 审批 | 横切 |
| [06 横切基础设施](06-infra.yml.md) | 记忆 / 通知 / SSE / 定时执行 / LLM 适配 / 安全白名单 | 横切 |

## 图与源码对照

| 图内模块 | 源码位置 |
| --- | --- |
| 渠道层（ChannelManager / Dispatcher） | [`backend/app/channels/`](../backend/app/channels/) |
| 事件管线 | [`backend/app/events/pipeline.py`](../backend/app/events/pipeline.py) |
| 事件总线 | [`backend/app/events/bus.py`](../backend/app/events/bus.py) |
| 快路径 FastPathEngine | [`backend/app/fastpath/engine.py`](../backend/app/fastpath/engine.py) |
| 慢路径 ChatService / Reasoner | [`backend/app/chat/service.py`](../backend/app/chat/service.py) · [`backend/app/agent/reasoner.py`](../backend/app/agent/reasoner.py) |
| 提案服务 | [`backend/app/agent/proposals.py`](../backend/app/agent/proposals.py) |
| 自动放行策略 | [`backend/app/agent/auto_policy.py`](../backend/app/agent/auto_policy.py) |
| 动作护栏 ActionGuard | [`backend/app/safety/guard.py`](../backend/app/safety/guard.py) |
| HA 适配 | [`backend/app/ha/`](../backend/app/ha/) |
| 记忆服务 | [`backend/app/memory/service.py`](../backend/app/memory/service.py) |
| 通知器 / SSE | [`backend/app/notify/`](../backend/app/notify/) |
| REST 路由 | [`backend/app/api/routers/`](../backend/app/api/routers/) |

## 快速阅读顺序

1. 先看 [01 总览](01-total.yml.md) 建立整体印象。
2. 再到 [02 分层架构](02-layers.yml.md) 弄清三层边界与依赖方向。
3. 顺着 [03 下行指令链](03-command-flow.yml.md) → [04 主动事件链](04-event-flow.yml.md) 走一遍两条核心数据流。
4. 最后补 [05 统一动作护栏](05-action-guard.yml.md) 与 [06 横切基础设施](06-infra.yml.md) 两个横切面。

图中所有动作的最终去向都是 05 的 ActionGuard，安全规则不因路径不同而放宽。

## 后端启动编排（对照 Fig 01）

```text
lifespan 启动顺序
  ConfigService.load → bootstrap
  HAAdapter.start（WS 事件流）
  EventPipeline → EventBus → EventLogSink
  FastPathEngine.reload（词库/规则预热）
  ChatService + ChillLog → 挂渠道
  ChannelManager.start（飞书长连接）
  Reasoner.start（订阅智能事件队列）
  ProposalService.sweeper + ScheduleRunner
```

> 后端必须**单进程**运行（`--workers 1`）：会话、SSE 推送、快路径缓存、限流计数均保存在进程内。