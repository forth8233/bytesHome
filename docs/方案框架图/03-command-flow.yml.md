# 03 · 下行指令链

> 人（飞书 / 管理后台）对家里下达的每一条指令，都从**快慢路由**进，最终由 **ActionGuard** 统一把守动作出口。原则是「能确定就快，不能确定就慢，绝不猜」。

```mermaid
flowchart TB
    IN["指令入口<br/>飞书消息 / 管理后台聊天"]
    ROUTE["快慢路由<br/>归一化 · 房间/设备别名 · 意图规则匹配"]

    subgraph FP["快路径 FastPathEngine（本地规则 · 不调模型）"]
        VX["语音词库匹配"]
        EM["情感感受映射"]
        SC["场景 Scene 命中"]
        EN["实体名称基础匹配"]
    end

    subgraph SL["慢路径（大模型推理）"]
        CS["会话服务 ChatService<br/>加载最近 10 条历史"]
        LL["LLM 工具调用循环<br/>最多 4 轮"]
        T1["工具：查询状态<br/>→ StateCache 只读"]
        T2["工具：控制设备"]
        T3["工具：生成自动化<br/>→ YAML 草稿 + confirm"]
    end

    GD["ActionGuard<br/>统一动作护栏"]
    HA[("Home Assistant<br/>REST 调用")]

    IN --> ROUTE
    ROUTE -->|"唯一命中"| VX
    ROUTE -->|"唯一命中"| EM
    ROUTE -->|"唯一命中"| SC
    ROUTE -->|"唯一命中"| EN
    ROUTE -->|"命中多个候选"| CLARIFY["返回澄清选项<br/>不执行任何动作"]
    ROUTE -->|"未命中"| CS
    VX & EM & SC & EN -->|"动作明确"| GD
    VX & EM & SC & EN -->|"拿不准"| CS
    CS --> LL
    LL --> T1
    LL --> T2
    LL --> T3
    T1 --> R1["模板回复"]
    T2 --> GD
    T3 --> CF["候选自动化<br/>用户预览确认后才写入"]

    GD -->|"低风险直行 / 高风险转提案"| HA
    HA --> RC["执行回执 → 通知 + 反馈记忆"]

    style FP fill:#dfd,stroke:#483
    style SL fill:#ffe,stroke:#963
    style GD fill:#fdd,stroke:#a66
```

## 关键分支

| 路由结果 | 去向 | 说明 |
| --- | --- | --- |
| **唯一命中** | 快路径执行 | 指令明确、可枚举，本地确定性动作，秒回不调模型 |
| **命中多个候选** | 澄清 | 返回候选让用户选，**绝不猜**，本分支不执行任何动作 |
| **未命中** | 慢路径 | 交给大模型带工具深度推理，最多 4 轮工具循环 |

## 快路径内部

语音词库（`voice_lexicon`）提供自然说法 → 设备功能映射；情感感受（「有点冷/太热/好闷」）按季节与设备类型确定性映射；场景与实体名称为兜底。快路径的规则、别名与安全边界见方案说明书「快慢双思维决策架构」章节。

## 慢路径工具

查询状态走 `StateCache` 只读且受实体可见性过滤；控制设备必须过 `ActionGuard`；生成自动化只产出草稿，用户预览确认后才写入 HA。

继续阅读：上一张 [02 分层架构](02-layers.yml.md) · 下一张 [04 主动事件链](04-event-flow.yml.md)