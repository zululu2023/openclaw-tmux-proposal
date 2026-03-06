# OpenClaw + tmux 多智能体调度架构优化提案

文档类型：架构优化提案 (Architecture Improvement Proposal)
状态：Draft v1.0
日期：2026-03-06
提交目的：本文档由社区用户整理，旨在将架构审查结论反馈给原方案作者，供其参考与迭代。不构成强制修改要求，欢迎讨论。

---

## 一、背景与动机

原方案（以下简称"基础方案"）由社区作者提出，核心思路是将 OpenClaw 作为调度员（Dispatcher），通过 tmux 持久化会话在后台并发调用 Claude Code、Gemini、Cursor 等 CLI 工具，以解决长任务超时导致进程被强制终止的问题。

基础方案的工程直觉是正确的：将控制平面（OpenClaw）与数据平面（CLI Agents）分离，确保用户交互界面不被执行任务阻塞。这是一个有价值的过渡态方案。

然而，经过深度架构审查，基础方案存在三个结构性隐患：

1. **调度员认知幻觉**：OpenClaw 对后台执行状态的感知依赖高成本的主动轮询，信息严重滞后，调度员以为自己在掌控全局，实际上是在对着一张过期的地图发号施令。

2. **写入边界缺失**：多个 Agent 并发写入同一代码库，冲突解决完全依赖 Agent 的"自觉"，在长任务场景下极易导致代码库逻辑碎片化。

3. **不确定性隐性化**：调度员在启动任务前不被要求声明认知盲区，导致问题在执行末期才暴露，修复成本高。

本提案在保留基础方案全部已有条件的前提下，提出三项增量改造，将方案从"能用"升级为"可信赖"。无需引入任何新工具，全部改造项均可在原有环境下实现。

---

## 二、核心改造项

### 改造一：Scope Contract（任务边界合约）

**问题根源**：多 Agent 并发执行时，文件写入边界完全隐式，冲突不可预测。

**解决方案**：在每个 Agent 启动前，由 OpenClaw 强制生成一份 Scope Contract，声明该 Agent 的读写权限边界。在 OpenClaw 的调度 Prompt 中加入强制步骤——任务分配前必须先输出 Scope Contract 文件，不允许跳过。

**Scope Contract 示例**：

```json
{
  "agent": "claude-code",
  "session": "tmux-session-1",
  "task": "refactor-auth-module",
  "scope": {
    "write": ["/src/auth/**", "/tests/auth/**"],
    "read":  ["/src/shared/**", "/src/types/**"],
    "forbidden": ["/src/api/**", "/src/ui/**"]
  },
  "conflict_escalation": "dispatcher",
  "created_at": "2026-03-06T12:00:00Z"
}
```

**实现难度**：极低。纯 Prompt 工程，无需新工具。

**核心效果**：将大部分写入冲突消灭在任务启动阶段，而非等到代码库出现问题后再处理。

---

### 改造二：结构化事件流（Event-Driven State Feed）

**问题根源**：OpenClaw 通过主动轮询获取 Agent 状态，轮询频率低则感知滞后，频率高则 Token 消耗不可控。

**解决方案**：将 tmux 会话的输出通过管道重定向为结构化事件流，OpenClaw 订阅关键事件而非全量日志。

**步骤一，启动 Agent 时附加输出管道**：

```bash
tmux new-session -d -s agent-claude \
  "claude-code --task auth-refactor 2>&1 | \
   tee /tmp/agent-logs/claude.raw.log | \
   python3 /scripts/log-parser.py >> /tmp/dispatcher-feed.jsonl"
```

**步骤二，轻量日志解析脚本（由 OpenClaw 自动生成，保存为 log-parser.py）**：

```python
import sys, json, re
from datetime import datetime

PATTERNS = {
    "milestone": r"(completed|done|finished)",
    "error":     r"(error|failed|exception)",
    "conflict":  r"(conflict|collision|overlap)",
    "waiting":   r"(waiting|blocked|pending)",
}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    for level, pattern in PATTERNS.items():
        if re.search(pattern, line, re.IGNORECASE):
            event = {
                "timestamp": datetime.utcnow().isoformat(),
                "agent":     "claude-code",
                "level":     level,
                "message":   line
            }
            print(json.dumps(event), flush=True)
            break
```

**步骤三，OpenClaw 在每次用户发起对话时读取 dispatcher-feed.jsonl 的最新内容作为状态上下文，而非主动轮询。**

**实现难度**：低。约 30 行 Python，OpenClaw 可自动生成，人工介入极少。

**核心效果**：Token 消耗降至可预测范围，调度员状态感知延迟大幅降低。

---

### 改造三：Uncertainty Budget（不确定性预算声明）

**问题根源**：OpenClaw 在启动任务前不被要求暴露认知盲区，导致调度决策建立在隐性假设之上。

**解决方案**：在任务分配 Prompt 中加入强制的不确定性声明模板，要求 OpenClaw 在行动前先暴露自己不知道什么。

**调度 Prompt 追加模板**：

```
在启动任何子任务之前，你必须先完成以下声明：

【不确定性清单】
1. 列出你对本次任务边界不确定的地方，标注风险等级（高/中/低）
2. 标注哪些不确定性必须在启动前解决（阻塞项）
3. 标注哪些不确定性可以在执行中动态解决（非阻塞项）
4. 对于每个高风险不确定性，说明你计划如何获取信息来降低它

未完成此声明前，不得启动任何 Agent 会话。
```

**不确定性声明示例输出**：

```
【不确定性清单 · 任务：重构认证模块】

高风险（阻塞项）：
- 不知道现有 token 刷新逻辑是否有未文档化的边界条件
  解决方案：启动前先让 Agent A 只读扫描 /src/auth/token.js，输出摘要
- 不知道 Agent A（auth）与 Agent B（api）的接口类型是否兼容
  解决方案：先完成 Agent A，再启动 Agent B，不并发

中风险（非阻塞项）：
- 不知道当前测试覆盖率
  接受：执行中动态获取，不影响启动决策

结论：Agent B 暂缓启动，等待 Agent A 完成接口声明后再评估。
```

**实现难度**：极低。纯 Prompt 工程。需注意 OpenClaw 有倾向于表现得比实际更确定，建议在前几次任务中人工追问校准。

**核心效果**：将调度员的认知盲区从隐性变为显性，大部分任务失败可在启动前被预判。

---

## 三、可选增强：git branch 物理隔离（第二阶段）

上述三项改造均为软性约束。如需进一步强化，可引入 git branch 隔离：

```bash
git checkout -b agent/claude-auth
git checkout -b agent/gemini-api
git checkout -b agent/cursor-ui
git merge --no-ff agent/claude-auth
```

建议作为第二阶段迭代引入，不在初次部署时加入。

---

## 四、改造项汇总

| 改造项             | 难度   | 是否需要新工具       | 建议阶段  |
|--------------------|--------|----------------------|-----------|
| Scope Contract     | 极低   | 否                   | 第一阶段  |
| 结构化事件流       | 低     | 否（bash/Python）    | 第一阶段  |
| Uncertainty Budget | 极低   | 否                   | 第一阶段  |
| git branch 隔离    | 中等   | 否（git）            | 第二阶段  |

**整体重构难度**：低
第一阶段三项改造可在一个工作下午内完成部署。

---

## 五、预期效果

**会显著改善的**：
- 多 Agent 写入冲突频率大幅降低
- 调度员状态感知延迟降低，Token 消耗变得可预测
- 任务失败的可预判性提升，修复成本前移
- 执行过程从黑盒变为灰盒，关键节点可追溯

**不会改变的**：
- OpenClaw 的认知幻觉问题不会被完全消除，只会被显性化
- 单个 Agent 的代码生成能力不受架构影响
- tmux 的基础超时规避逻辑保持不变

---

## 六、核心理念

不改变调度员是谁，只改变调度员对自己认知边界的透明度。

一个知道自己地图在哪里是空白的指挥官，比一个拿着自以为完整的地图的指挥官，要可靠得多。

本提案全部改造项均在原有工具条件下可实现，无需引入新的依赖。欢迎原作者及社区成员讨论与迭代。

本提案由社区用户基于架构审查整理，所有改造项均经过实操可行性评估。
