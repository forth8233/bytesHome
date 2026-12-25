# 05 · 统一动作护栏

> 任何动作只要想落到 Home Assistant，都必须经过唯一的 **ActionGuard**。V1.2 把风控从「提案流」收敛为唯一入口，堵住了对话流绕过通道的历史漏洞。

```mermaid
flowchart TB
    SRC["动作来源 source<br/>chat（对话） / proposal（提案） / manual_retry"]
    ACT["HAServiceAction<br/>回调 target / service / params"]

    subgraph GD["ActionGuard.check(action, member, source)"]
        G1["1. 服务硬禁止表 deny_services<br/>+ 语音调试防护"]
        G2["2. 实体白名单<br/>allow / deny glob"]
        G3["3. 服务白名单 allow glob"]
        G4["4. 参数取值范围规则"]
        G5["5. 成员设备权限"]
        G6["6. 风险等级判定 → 高风险标记需确认"]
    end

    DENY["DENY<br/>拒绝 + 审计记录"]
    PASS["GuardResult<br/>passed ≈ 申请通过"]

    SRC --> ACT
    ACT --> G1
    G1 -- 命中 --> DENY
    G1 -- 通过 --> G2
    G2 -- 命中 deny / 未 in allow --> DENY
    G2 -- 通过 --> G3
    G3 -- 不匹配 allow --> DENY
    G3 -- 匹配 --> G4
    G4 -- 参数越界 --> DENY
    G4 -- 合法 --> G5
    G5 -- 成员无权 --> DENY
    G5 -- 有权 --> G6
    G6 -->|"低风险 直接执行"| PASS_LOW["执行动作 → HA"]
    G6 -->|"high 需确认"| CONFIRM["转提案确认 → 用户同意后执行"]
    PASS --> PASS_LOW

    style GD fill:#fdd,stroke:#a66
    style DENY fill:#fbb,stroke:#a55
```

## 校验链说明

- **顺序敏感**：任一环节 DENY 即终止，附 `reason`。
- `source` 取值 `proposal` / `chat` / `manual_retry`，仅用于审计记录，**不改变校验规则**——安全规则不因路径不同而放宽。
- 通过后产出 `GuardResult(passed, requires_confirm, risk_level, reason, normalized_action)`，其中 `requires_confirm` 由风险分级决定。

## 风险分级（与 04 提案链共用）

风险等级 = `代码映射 ∪ LLM 建议`，**就高不就低**。涉及锁、门、高危参数的动作为 high，必须有成员确认；低风险的常规灯光、温控动作可直行（或走自动放行策略）。

## 在这个系统里的位置

- 快路径（03）的「动作明确」分支 → `ActionGuard`
- 慢路径（03）的「控制设备」工具 → `ActionGuard`
- 主动推理（04）置信自动放行分支出动作 → `ActionGuard`
- 提案审批通过后执行 → `ActionGuard` **二次校验**（防止审批期间白名单变化）

继续阅读：上一张 [04 主动事件链](04-event-flow.yml.md) · 下一张 [06 横切基础设施](06-infra.yml.md)