# 01 · 总览

> 整套系统一眼看全：人从**飞书 / 管理后台**进来，设备状态从 **Home Assistant** 进来；快慢双路径承接指令，安全护栏拦截所有动作，主动推理负责「设备想找我们」。部署上 `8233` 单端口由 nginx 反代后端。

```mermaid
flowchart LR
    subgraph EXT["外部接入"]
        FS["飞书聊天<br/>文本 / 语音 / 图文"]
        UI["管理后台<br/>Vue3 前端"]
        HA[("Home Assistant<br/>WS 事件流 + REST")]
    end

    subgraph CORE["Home Agent 核心（FastAPI 单进程）"]
        CH["渠道层"]
        FP["快路径<br/>本地规则 · 秒回"]
        SL["慢路径<br/>大模型推理"]
        EV["事件管线 + 总线"]
        RZ["主动推理 Reasoner"]
        GD["ActionGuard<br/>动作护栏"]
    end

    subgraph BASE["依赖底座"]
        DB[("SQLite")]
        LLM["LLM Provider<br/>Ollama / DeepSeek / MiniMax"]
        NT["通知通道<br/>SSE / 飞书 / HA"]
    end

    FS --> CH
    UI --> CH
    CH --> FP
    FP -->|拿不准| SL
    FP --> GD
    SL --> GD
    HA --> EV
    EV --> RZ
    RZ -->|置信动作| GD
    RZ -->|拿不准| NT
    GD --> HA
    FP <--> DB
    SL <--> DB
    RZ <--> DB
    SL <--> LLM
    RZ <--> LLM
    NT -.-> FS
    NT -.-> UI
    NT -.-> HA

    style EXT fill:#eef,stroke:#669
    style BASE fill:#eee,stroke:#888
    style GD fill:#fdd,stroke:#a66
```

## 这张图告诉你的

- **快/慢双路径**只出现在「下行指令」上，负责把「人点设备」变快、变省。
- **事件管线 + 主动推理**是另一条完全独立的来路：设备自己发生变化，管家主动判断要不要动。
- **ActionGuard 是两条路的汇合点**：无论动作来自哪条路径，出口只有一个。
- 后端单进程承载会话、SSE、快路径缓存、限流计数，因此必须 `--workers 1`。

## 图内「层级」指什么

| 层级 | 图 |
| --- | --- |
| 架构分层（三层边界与依赖方向） | [02 分层架构](02-layers.yml.md) |
| 下行指令链（快慢双路径全流程） | [03 下行指令链](03-command-flow.yml.md) |
| 主动事件链（管线→推理→提案→通知） | [04 主动事件链](04-event-flow.yml.md) |
| 动作护栏（唯一出口的准入逻辑） | [05 统一动作护栏](05-action-guard.yml.md) |
| 横切设施（记忆 / 通知 / 定时 / LLM） | [06 横切基础设施](06-infra.yml.md) |

继续阅读：[01 总览](01-total.yml.md) ← 上一张 · 下一张 [02 分层架构](02-layers.yml.md)