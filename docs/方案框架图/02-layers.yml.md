# 02 · 分层架构

> 整体三层：**接入层 → 核心服务层 → 依赖底座**，依赖自上而下单向流动。外部依赖全部通过适配器封装，上层代码不出现具体实现的 import。

```mermaid
flowchart TB
    subgraph L1["接入层"]
        W["Web 前端<br/>Vue3 + naive-ui"]
        HAWS["HA 事件源<br/>WebSocket 客户端"]
        FS["飞书渠道<br/>长连接 Adapter"]
    end

    subgraph L2["核心服务层"]
        direction LR
        API["API 路由<br/>鉴权/成员/配置/审计…"]
        CH["渠道调度<br/>ChannelManager/Dispatcher"]
        EV["事件管线 + 总线"]
        FP["快路径引擎<br/>FastPathEngine"]
        SL["慢路径<br/>ChatService / Reasoner"]
        GD["安全护栏<br/>ActionGuard"]
        MEM["记忆服务"]
        NT["通知编排"]
        AUD["审计服务"]
    end

    subgraph L3["依赖底座"]
        DBR[("SQLite<br/>aiosqlite")]
        HAR["HA REST 适配"]
        LLM["LLM Provider<br/>Ollama / DeepSeek / MiniMax"]
        NOTIF["通知通道<br/>SSE / 飞书 / HA notify"]
    end

    W --- API
    FS --- CH
    HAWS --- EV
    API --> MEM
    API --> GD
    CH --> SL
    EV --> SL
    SL --> FP
    FP --> GD
    SL --> GD
    MEM --> GD
    GD --> DBR
    GD --> HAR
    SL --> LLM
    MEM --> DBR
    AUD --> DBR
    NT --> NOTIF
    NT --> DBR

    style L1 fill:#eef,stroke:#669
    style L2 fill:#efe,stroke:#484
    style L3 fill:#eee,stroke:#888
```

## 分层职责

| 层 | 职责 | 注意事项 |
| --- | --- | --- |
| **接入层** | 外部世界的入口：Web 管理后台、HA 事件流、飞书消息 | 只做协议的进入与退出，不承载业务 |
| **核心服务层** | 全部业务逻辑：路由、调度、快慢推理、护栏、记忆、审计 | 依赖只能向下，同层协作需经过明确接口 |
| **依赖底座** | HA REST、LLM、SQLite、通知通道 | 全部经适配器封装，可替换实现而不影响上层 |

## 关键接口约定

- 快/慢路径复用**同一个 ActionGuard**，安全规则不因路径不同而放宽。
- 记忆服务既要被慢路径读，也要在下一次对话中被引用，是横切依赖。
- 所有对 HA 的动作最终都收敛到 `ActionGuard` → `HA REST 适配`一条线。

继续阅读：上一张 [01 总览](01-total.yml.md) · 下一张 [03 下行指令链](03-command-flow.yml.md)