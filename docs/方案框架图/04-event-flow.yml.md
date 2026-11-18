# 04 · 主动事件链

> 设备状态发生变化时，管家**主动**判断要不要响应：事件先经过管线层层过滤，再进主动推理，置信的动作直接自动放行，拿不准的生成提案推送审批。参考说明书「主动事件流」数据流示意。

```mermaid
flowchart TB
    HAWS[("HA 设备状态变更<br/>WebSocket 事件流")]

    subgraph PIPE["事件管线 EventPipeline"]
        W1["白名单过滤"]
        W2["有效性检查"]
        W3["去重"]
        W4["防抖"]
        W5["风暴限流"]
        W6["标准化"]
    end

    BUS["事件总线<br/>asyncio 扇出"]

    subgraph RZ["主动推理 Reasoner"]
        CTX["上下文召回<br/>ContextBuilder"]
        LLM1["LLM 判断<br/>结构化校验"]
        RISK["风险分级<br/>代码映射 ∪ LLM 建议"]
    end

    GD["ActionGuard"]
    PR["提案 ProposalService<br/>pending → 推送"]
    AP["自动放行策略<br/>AutoPolicy"]
    NT["通知器<br/>SSE 推送 + HA notify"]
    FB["反馈记忆回写"]

    HAWS --> W1 --> W2 --> W3 --> W4 --> W5 --> W6 --> BUS
    BUS --> RZ
    BUS --- LOG["事件留存<br/>EventLogSink + 审计"]

    RZ --> CTX --> LLM1 --> RISK
    RISK -->|"拿不准 / 高风险"| PR
    PR --> NT
    NT --> U1["后台 SSE"]
    NT --> U2["飞书推送 / HA notify"]
    PR -->|"成员同意"| GD
    PR -->|"拒绝 / 超时"| FB
    RISK -->|"置信且低风险"| AP
    AP -->|"自动放行"| GD
    GD -->|"CAS 置 executing → 调用 HA"| HA_CALL[("Home Assistant")]
    HA_CALL --> RC["executed / failed 回执"]
    RC --> FB

    style PIPE fill:#eef,stroke:#669
    style RZ fill:#ffe,stroke:#963
    style GD fill:#fdd,stroke:#a66
    style PR fill:#fea,stroke:#a83
```

## 事件管线每一级的职责

| 级 | 作用 |
| --- | --- |
| 白名单过滤 | 不在 entity allow 的设备事件直接丢弃，不入总线 |
| 有效性检查 | 剔除无效/瞬时状态（`on` → `off` 抖动等） |
| 去重 | 同一 event_id 只进一次 |
| 防抖 | 按 domain 配置滑动窗口合并密集变化（默认 3s） |
| 风暴限流 | 单实体/单域每分钟上限，超限聚合为 storm 事件 |
| 标准化 | 缓存实体注册表，打事件类型标签 |

## 提案状态机（简化）

`pending` → 推送审批 → `同意`（ActionGuard 二次校验 → 执行）/ `拒绝` / `超时` → 反馈记忆回写。`AutoPolicy` 对精确签名、低风险的常见动作走自动放行，不打断用户体验。

继续阅读：上一张 [03 下行指令链](03-command-flow.yml.md) · 下一张 [05 统一动作护栏](05-action-guard.yml.md)