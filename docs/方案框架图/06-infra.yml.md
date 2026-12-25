# 06 · 横切基础设施

> 快慢双路径、事件管线共用的横切设施：记忆 / 通知 / SSE / 定时执行 / LLM 适配 / 安全白名单。它们不独占某条数据流，而是被各路径按需引用。

```mermaid
flowchart LR
    subgraph CANCER["横切设施"]
        direction TB
        MEM["记忆服务<br/>偏好记忆 · 反馈记忆<br/>LLM 自动记忆通道"]
        NT["通知器 Notifier<br/>SSE Hub + 飞书推送 + HA notify"]
        SCH["定时执行器 ScheduleRunner<br/>语音/对话设置的定时指令"]
        LL["LLM 适配层<br/>Ollama / DeepSeek / MiniMax<br/>主→备自动切换 + DSML 解析"]
        WL["安全白名单<br/>实体/服务/参数 allow + deny"]
        ASR["语音转写 ASR<br/>飞书语音消息 → 文本"]
    end

    SB["被引用方"]
    FP["快路径"]
    SL["慢路径"]
    EV["事件链"]
    CH["渠道层"]
    GD["ActionGuard"]

    FP --> WL
    SL --> WL
    SL --> MEM
    SL --> LL
    RZ["Reasoner"] --> MEM
    RZ --> LL
    CH --> ASR
    CH --> NT
    EV --> NT
    RZ --> NT
    SCH --> GD
    MEM --> DB[("SQLite")]
    NT --> DB
    SCH --> DB
    WL --> GD

    style CANCER fill:#eef,stroke:#669
```

## 各设施说明

| 设施 | 作用 | 谁在用 |
| --- | --- | --- |
| **记忆服务** | 偏好按成员/键值存储（含值类型、置信度、作用域）；反馈记忆记录成员对动作的决定，连续拒绝进入冷却 | 快路径、慢路径、提案链共同读写 |
| **通知器** | 统一出站：SSE 推后台、飞书卡片/文本、HA notify | 提案、警报、定时回执、指令回复 |
| **定时执行器** | 语音/对话设置的定时指令统一进调度，提前取消、留痕执行回执 | 快路径定时分支、后台「定时任务」页 |
| **LLM 适配层** | 多 provider、主备模型自动切换、DSML 工具调用标记解析、结构化 JSON 校验 | 慢路径、主动推理 |
| **安全白名单** | 实体/服务/参数的 allow + deny 集合，进 `ActionGuard` 逐级比对 | 全部路径的动作出口 |
| **语音转写 ASR** | 渠道层收到语音消息先转文本，再走同一条指令链 | 飞书语音消息 |

## 配置存储

全局设置（防抖窗口、风暴限流、白名单、通知偏好）经 `ConfigService` 加载 + 后台页面可改，改后热重载进内存缓存。词库、规则、场景经 `FastPathEngine.reload` 重载。

继续阅读：上一张 [05 统一动作护栏](05-action-guard.yml.md) · 返回 [README](README.md)