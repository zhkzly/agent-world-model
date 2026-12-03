# Foundry V4 工程设计：可插拔模块化架构与算法驱动的任务多样性引擎

- **基线提交**：`44e0cf54ea8ea6ccd407423c794561d78434b5d6`（分支 `v2-clean-foundry`，仓库 `/home/kelong/pycodes/foundry-v2-clean`）
- **独立审查来源**：
  1. `gpt-6.2-astra`（严格禁用 `fast`：`-c 'service_tier="standard"'`、`model_reasoning_effort="xhigh"`，只读代码审查 + 真实数据库回滚/集成探针实测）
  2. `V4 Modular & Diversity Architect Critic`（独立代码架构与算法审查）
- **当前状态**：`Proposal — 先执行 Phase-1 0-LLM 可行性 PoC，门禁全过后再实施 src/ 模块化重构`
- **基准隔离声明**：`benchmarks/clinic_ops/`（40 题 OOD 基准，`FREEZE.json` SHA-256 `62f43f3f810c43d227fab460e882466c2bf3b2de64cf7b323cf5f19fffd45502`）全流程 100% 只读隔离，严禁进入生成、加权、拓扑对比或选择逻辑。

---

## 0. 审查结论与执行决策（Executive Summary）

**核心决策：先批 Phase-1 0-LLM 隔离可行性 PoC，推迟生产目录重构直到 G1–G5 门禁实测全绿。**

独立审查在当前代码与 `order_ops_v3` 环境包上直接复现了 **2 个硬性生产阻塞项（Blocker #0 / #1）** 与 **1 个外部网关阻塞项（Blocker #2）**：
1. 在 `44e0cf5` 下，真实 `run_episode` 一旦传入 `reset_start={"clock_utc": ...}`，会在 **0 轮**直接返回 `abstain`（`owner="environment"`），100% 阻断算法 2 时间边界孪生；
2. 现有任务编译器与静态校验（`blueprint.py` / `screen.py`）会拒绝规范要求的新建退款回读路径 `get_refund_by_key(order_id, request_key)` 及多表新建 PK 插入；
3. 本地代理网关（`localhost:8317/v1`）会对字面量 `"request_key"` 与邮箱做 DLP 脱敏并破坏 JSON，导致含退款的实时 LLM 阶段必须配硬往返探针门禁（而本地 0-LLM 算法覆盖不受其阻塞，可独立验证与报告）。

### V3 Slice-1 归档语料与代码体量基线（`44e0cf5` 实测）

- **V3 任务分布现状**（[tasks.jsonl](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/v3_slice1/order_ops_v3_tasks/tasks.jsonl) 与 [v3_manifest.json](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/v3_slice1/order_ops_v3_tasks/v3_manifest.json)）：
  - 共 **12 道干净任务 / 10 个家族**，但全库 **6 个写工具**中实际仅收敛到 **3 组提交写工具集合**（各占 `4/4/4`：`('update_customer_note', 'write_return_note')`、`('cancel_order', 'write_return_note')`、`('create_shipment', 'mark_delivered', 'write_return_note')`）；
  - **12/12** 全部包含 `write_return_note`；**`issue_refund` 为 `0/12`**；
  - **10/12** 围绕 Maya Chen 退货文档（6 题 `returns/maya-north-*` + 4 题 `returns/maya-harbor-*`），无任何精确 ±1 秒时间临界或 ±1 单位数量临界反事实孪生，亦无幂等冲突任务。
- **代码体量现状与 `scripts/` 规避口径**：
  - `src/foundry_v2/` 合计 **4,996 物理行**（接近 [Makefile](file:///home/kelong/pycodes/foundry-v2-clean/Makefile#L13-L16) 规定的 5,000 行上限）；
  - `scripts/` 合计 **3,803 物理行**（其中 [synthesize_v3_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/synthesize_v3_tasks.py) 占 **1,485 行**、[synthesize_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/synthesize_tasks.py) 占 **477 行**、[audit_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/audit_tasks.py) 占 **237 行**）；
  - 实际生产物理代码总量达 **8,799 行**（仅核心 `src/foundry_v2/` + 两份合成脚本就已达 **6,958 行**），且 [pyproject.toml](file:///home/kelong/pycodes/foundry-v2-clean/pyproject.toml#L26-L27) 将 `scripts` 打入构建 wheel，[cli.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/cli.py#L35) 也直接向 `scripts.*` 派发命令。
- **冻结基准完好性**：`foundry verify-freeze` 在 **40 道** `clinic_ops` 任务上校验通过（`FREEZE.json` SHA-256 `62f43f3f810c43d227fab460e882466c2bf3b2de64cf7b323cf5f19fffd45502`）。

---

## 1. 项目当前目的与演进全景（完整重新阐述）

### 1.1 项目的核心定位：可验证的 Environment-to-Task Distribution Compiler + RSI 闭环

Foundry V2/V4 的本质不是“写几个脚本跑一次合成评测”，而是一条**端到端、可验证、可闭环反馈的 Agent 能力编译流水线**：

1. **规范驱动环境编译（Spec -> Env）**：从可溯源的业务文档与 `spec-pack/1`（`REQ-*`、`POL-*`、`Tool/API/MCP` 契约）出发，自动构建或挂载多平面确定性沙盒（SQLite 持久化状态 + 文件工作区 + `FaultProxy` 故障注入），并通过严格资格验收（`qualify`）。
2. **算法驱动高多样性任务编译（Env -> Diverse Good Task Distribution）**：不靠 LLM 凭感觉出题，而是先用**确定性算法在 0-LLM 条件下穷举、二分、剪枝与覆盖**环境的真实状态空间、因果链条、故障恢复边与政策边界，再由模型完成自然语言意图转述与公开输入示范，产出零内部 ID 泄漏、具备 **4 轴确定性判分器**（`state_ok` + `collateral_ok` + `process_ok` + `output_ok`）的高保真任务分布。
3. **可归因自我改进闭环（Episode -> `DeficitSpec` -> Targeted Synthesis -> Train/OOD Eval）**：将训练与评测中 `abstain (null)`（系统/环境/网关缺陷）与 `reward=0.0`（模型能力缺陷）严格隔离；基于失败模式产出 `DeficitSpec`，直接反馈给任务选择器与环境构建器，在严格同预算控制下生成针对性补充任务，驱动单卡（RTX 3060 12GB）QLoRA/RL 训练并在完全独立的 `clinic_ops`（及外部基准）上检验 OOD 泛化收益。

### 1.2 为什么现在需要“可插拔模块化 + 四大算法引擎”

当前已经验证了多平面环境、4 轴判分与端到端训练链路，但 V3 Slice-1 暴露出两个结构性瓶颈：
- **架构瓶颈**：任务生成、静态/动态验证、样本选择、RSI 诊断与训练入口之间耦合进 `scripts/synthesize_v3_tasks.py` 与 `scripts/synthesize_tasks.py` 两个巨型脚本中，导致难以单独替换“任务发现策略”或“验证器规则”，同时用 `scripts/` 承载核心逻辑掩盖了 `5,000 LOC` 门禁。
- **多样性瓶颈**：无论如何调优 Prompt，让 LLM 直接对着文档“想题”必然发生**路径惰性与模式坍塌**（偏好单写工具/安全写工具、被 `limit <= 10` 分页遮蔽后忽略深层实体、无法精准命中 ±1 秒/±1 单位临界值、漏掉多表原子写入和幂等冲突）。

因此，V4 的目标是：
1. **模块化可插拔**：把环境构建（`env_gen`）、任务发现与选择（`task_gen`）、4 轴校验底座（`verifier`/`runner`）、诊断与训练（`rsi`）解耦为职责边界清晰的独立组件——既能进程内通过极简接口替换实现，又能通过版本化落盘工件支持跨模块独立替换与回归；
2. **算法化多样性**：由四大算法承担**结构探索、边界发现、组合覆盖与跨环境机制扩展**，让 LLM 只负责其最擅长的三件事：转述冻结业务意图、在严格公开视野下跑 Teacher 演示、做隔离盲审；
3. **恪守 [PROJECT.md](file:///home/kelong/pycodes/foundry-v2-clean/PROJECT.md#L44-L47) 铁律**：绝不复辟 V1 风格的动态插件注册表、自动发现框架或通用策略 DSL，不引入无消费方的抽象，保持领域无关（仅 `SEALED_OOD_DOMAINS = frozenset({"clinic_ops"})` 例外）。

---

## 2. 两次独立审查暴露的 3 大真实阻塞项与 `order_ops_v3` 实测真值表

以下所有现象、行号与数值均在 `44e0cf5` 代码与 `.artifacts/envs/order_ops_v3/` 上直接复现观察，**严格区分于 Section 7 的拟议门禁阈值**。

### 2.1 Blocker #0：环境 `reset()` 返回 `None`，100% 阻塞算法 2 时间边界

- **直接证据**：
  - [.artifacts/envs/order_ops_v3/service.py](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/envs/order_ops_v3/service.py#L76-L82) 的 `reset(self, start=None)` 虽然更新了 `self.clock_utc`，但**没有 `return` 语句（返回 `None`）**；
  - [v3_manifest.json](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/v3_slice1/order_ops_v3_tasks/v3_manifest.json#L713) 记录的公开证人也确认为 `"reset_observation": null`。
- **破坏后果**：
  - [runner.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/runner.py#L204-L208) 严格校验 `reset_obs` 必须为包含精确 `clock_utc` 的字典，否则抛出 `EnvironmentRuntimeError("reset clock_utc differs from requested clock")`，在 **0 轮**中止并返回 `abstain`（`owner="environment"`）。
  - 同样的严格检查也存在于 [proposer.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/proposer.py#L213)；而 [synthesize_v3_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/synthesize_v3_tasks.py#L1101) 向盲审数据包注入的则是默认 `bundle.spec_pack.policy_text()` 而非有效 `reset_start["clock_utc"]`。
- **漏检根因**：
  - [qualify.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/env_gen/qualify.py#L265-L268) 存在宽松回退：`reported = observation.get("clock_utc", clock) if isinstance(observation, dict) else clock`，放过了返回 `None` 的服务。
- **工程定案**：
  - **绝不放松 `runner.py:205-208`**；
  - 收紧 `qualify.py:266` 为强制校验 `isinstance(observation, dict) and observation.get("clock_utc") == clock`，并更新 [build_contract.toml](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/env_gen/build_contract.toml#L34-L36) 要求生成服务 `reset()` 返回 `{"clock_utc": self.clock_utc}`；
  - 在 Step 0 隔离 PoC 中仅对 PoC 包装器补齐 `{"clock_utc": self.clock_utc}` 以测试算法 2；生产准入前必须重新 qualify 生成合规新环境包；同时修正审计证据生成逻辑以传入有效 `reset_start.clock_utc`。

### 2.2 Blocker #1：任务编译器与静态校验阻塞 `issue_refund` 合法路径

经实时环境服务与 [tools_write.py](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/envs/order_ops_v3/tools_write.py#L138-L185)、[tools_read.py](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/envs/order_ops_v3/tools_read.py#L152-L176)、[spec_pack.json](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/envs/order_ops_v3/spec_pack.json#L1090-L1158) 核实：
- `issue_refund` 的**输入**是 **5 个扁平标量**（`order_id`, `item_id`, `quantity`, `reason`, `request_key`），并不含嵌套数组；嵌套数组出现在**读工具输出**中（`get_order.items[]`、`get_refund_by_key.lines[]`）；
- 成功调用 `issue_refund` 会在单事务内同时向 **`refunds`（头表）** 和 **`refund_items`（明细表）** 各插入 1 行，分别自动生成未知新主键 `refund_id` 与 `refund_item_id`；`POL-ORD-06` 规定超时故障后应通过 `(order_id, request_key)` 查询回执。

然而当前编译器与校验链有 **6 处具体阻塞缺口**：
1. **`bind_fault_recovery` 拒绝规范规定的回读路径**（[blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L169-L198)）：实测接受 `list_refunds(order_id)`，但对 `POL-ORD-06` 指定的 `get_refund_by_key(order_id, request_key)` 返回 `None`——原因是第 186 行 `bound = code.rsplit(".", 1)[-1] == "not_found" and matches(read_args, key)` 死板要求 `not_found` 查询参数必须匹配数据库自动生成主键 `refund_id`，而该工具入参是自然幂等键 `(order_id, request_key)`。
2. **`obligations()` 写死自动生成插入主键**（[blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L229-L247)）：对插入操作将工具运行时随机/序列生成的 `refund_id`/`refund_item_id` 直接绑定进 `RowMatch.where` 与 `WriteRule(allowed_pks=frozenset({change.pk}))`，导致缺乏 PK 开放性。
3. **`check_static` 在 seed DB 上求值新建实体的 `entity_id_query`**（[screen.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/screen.py#L100-L104)）：新建 `refund_id` 在 `seed.db` 中尚不存在，导致静态检查直接报 `missing_output_entity`。
4. **`bind_refusal` 无法绑定省略主键的聚合明细证据**（[blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L200-L227)）：按表主键查 seed 并匹配公开返参，但 [tools_read.py](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/envs/order_ops_v3/tools_read.py#L163-L170) 的 `get_refund_by_key.lines[]` 只返回 `(item_id, quantity, amount_cents)` 而不含 `refund_item_id`，导致数量余额拒绝（`orders.refund_quantity`）缺乏父键维度子表穷举绑定。
5. **同工具多目标故障与拒绝颗粒度受限**（[blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L332,L350-L352)）：`forbidden_writes` 仅工具名级，故障重试校验按工具名计总数；尚不支持同工具不同目标间的细粒度混合拒绝/恢复链。
6. **工程契约杂项缺口**（[blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L271-L279,L425-L452)）：`WorkspaceMatch.contains` 要求规范化全文逐行相等（易因追加 vs 覆盖冲突被盲审拒稿）；[verifier.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/verifier.py#L49) 定义的 `summary_facts` 尚未被 `output()` 检查；`seed_override_path` 使用绝对路径破坏跨机同步；`bundle_digest()` 优先轻信 `env_gen_report.json`。

### 2.3 Blocker #2：代理网关 DLP 脱敏阻塞 `request_key` 与邮箱字面量

- **直接证据**：
  - [order_ops_v3_gateway_probe.json](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/v3_slice1/order_ops_v3_gateway_probe.json#L1-L18) 实测记录表明，对 **`gpt-6.2-sol` 与 `gpt-6.2-astra` 两者**发送 `"request_key"` 都会返回截断篡改字符串 `"{\"[密钥], \"ordinary_value\": \"sample non-sensitive control\"}"`（甚至吞掉键名右引号导致 JSON 解析损坏）；
  - [v3_manifest.json](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/v3_slice1/order_ops_v3_tasks/v3_manifest.json#L292-L433) 中亦累计 **12 次** `gateway redaction in blind episode` 及 **4 次**清理脱敏任务记录（主要由客户邮箱引发）。
- **解耦与硬门禁设计**：
  - **0-LLM 覆盖独立报告**：算法 1–3 在本地无网关请求条件下完整跑通，全工具（含 `issue_refund` 6/6）本地可解与 4 轴验证指标独立统计、如实报告；
  - **Gateway Probe 前置门禁（G6）**：任何接入实时 LLM 的任务家族（尤其含 `request_key`），在准入前必须通过实际 Teacher 与 Blind-Audit 路由的无害往返探针；遇到任何脱敏符号或可疑改写，一律记录为网关/审计失败，禁止降级放行；
  - **治本规范约定**：新编写的 SpecPack（包括未来生产化的 `warehouse_ops`、`order_ops_v4`）统一将幂等键命名为 `client_ref` / `idempotency_token` 等非敏感词，并避免触发邮件格式 DLP 规则。

### 2.4 `order_ops_v3` 实测 Handler 参考真值表（内存回滚探针）

以下为 `gpt-6.2-astra` 在 `.artifacts/envs/order_ops_v3/` 上执行只读回滚探针获得的精确基线分布（数据库基数：**22 customers / 107 orders / 214 order_items / 56 shipments / 6 refunds / 6 refund_items**）：

| 探测动作与条件 | 实测分布与边缘发现 |
|---|---|
| `cancel_order`（`placed_utc - 1s / placed_utc / +2h / +2h+1s`） | **28 / 107** 订单呈现完整的 `refuse / accept / accept / refuse` 双侧跃迁；其余 **79 / 107** 全程拒绝 |
| `mark_delivered`（`shipped_utc - 1s / shipped_utc`） | **25 / 56** 货运从拒绝翻转为成功；另发现 1 条 `in_transit` 货运归属于 `paid` 状态订单 |
| `issue_refund` 时间边界（1 单位新 key，`delivered_utc - 1s / delivered_utc / +30d / +30d+1s`） | 具备 `delivered_utc` 的已签收订单商品中 **53 / 56** 展现双侧时间边界；**3 / 56** 在窗内命中 `orders.refund_quantity`（余额为 0）；另有 **1** 个 `delivered` 订单 `delivered_utc IS NULL` |
| `issue_refund` 数量边界（固定 `delivered_utc`，探测 `remaining` vs `remaining + 1`） | **53 / 56** 展现 `accept -> orders.refund_quantity` 边界；**3 / 56** 剩余余额为 0 |
| 既有 `request_key` 幂等重放（clock=2040） | **6 / 6** 相同载荷重放返回 `ok=True` 且 0 DB diff；**6 / 6** 修改数量重放返回 `orders.refund_key_conflict` |
| 分页截断与自然键非唯一性 | `POL-ORD-09` 限制 `limit <= 10`（[tools_read.py](file:///home/kelong/pycodes/foundry-v2-clean/.artifacts/envs/order_ops_v3/tools_read.py#L79-L100)），导致 `nqm-customer-001` 的目标已签收订单落出默认前 10 条 `find_orders` 结果，必须加公开过滤 `status="delivered"` 才能触达；全库存在 **13 组重复 `placed_utc`**（包括 `nqm-customer-001` 在 `2026-03-12T10:00:00Z` 的两笔订单）；扁平 `(order_id, item_id)` 笛卡尔组合全局错误率高达 **99.07%**（即使单客户内也达 **92.3%**） |

---

## 3. 可插拔模块化架构重组方案（零膨胀、真可替换）

### 3.1 设计原则（不走 V1 过度抽象老路）

- **不强行统一异构角色**：算法 1（状态探索）和算法 2（边界孪生发现）都是**候选家族生产者**；算法 3（`t=2` + 次模设施选址）是**整族选择器**；算法 4（机制拓扑）属于**环境构建与多环境筛选**。给四者硬套同一个插件基类只会模糊各自输入输出。
- **双层可替换机制**：
  1. **进程内显式依赖注入**：只在确实存在多种实现的环节定义极窄 Python `Protocol`（唯一新增：`CandidateSource`），其余各阶段（选择器、转述器、编译器、验证器、训练器）直接以强类型 `Callable` 在 [cli.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/cli.py) / `pipeline.py` 显式装配；
  2. **进程间版本化落盘工件**：每阶段读写明确的 versioned JSON/JSONL 契约文件，任何模块都可以被独立替换（甚至离线重跑下游选择/转述/验证/训练）而不影响上下游。
- **零 DSL / 零注册表**：严格遵守 [PROJECT.md](file:///home/kelong/pycodes/foundry-v2-clean/PROJECT.md#L44-L47)，不做插件自动发现或通用规则解释器。

### 3.2 五层可插拔架构拓扑（消解循环依赖，彻底解耦生成与质检）

为防止把“任何来源都要经过的契约与准入质检层”和“频繁替换的算法生成引擎”混在同一个 `task_gen/` 包中，同时彻底消除 `env_gen/` 与 `task_gen/replay` 间的循环依赖，V4 按严格有向无环（DAG）五层切分：

```text
src/foundry_v2/
  cli.py                                      # 显式组装各可替换组件与子命令派发（淘汰 scripts.* 反向依赖）

  # === Layer 1: 冻结运行时底座（Runtime & 4-Axis Reward Authority — 保持接口与行为稳定） ===
  types.py  spec_pack.py  snapshot.py
  proxy.py  episodes.py   verifier.py  runner.py
  mcp/                                        # MCP 协议服务层

  # === Layer 2: 环境构建与静态机制图（Env Builder） ===
  env_gen/
    compiler.py  loader.py  qualify.py        # 收紧 reset 返回 clock_utc 硬门禁
    mechanism_graph.py                        # [新增] 仅消费 spec_pack/Schema FK/mutates_tables 的静态机制图

  # === Layer 3: 公共任务契约与准入质检层（Task Contract & Gate — 任何来源均须通过） ===
  task_spec/
    contracts.py                              # [新增] CandidateFamily/1, CandidateTrusted/1 与版本编解码基础类型
    blueprint.py                              # [收敛] TaskBlueprint/1 权威编解码 + compile_blueprint + M2-M7 窄扩展
    replay.py                                 # [新增] 故障感知、保 Turn 分组回放 + prune_witness + 公开闭包校验
    screen.py                                 # [微调] 静态校验 + 公开参数溯源 + 反例击杀门槛

  # === Layer 4: 可插拔任务生成引擎（Pluggable Generators — 整包随时可替换） ===
  task_gen/
    pool.py                                   # [新增] 领域无关分页/枚举清扫引导器 + ProvenanceEntityPool
    explore.py                                # [新增, Alg 1] 实体局部 Fuzzer + MAP-Elites + HER (CandidateSource)
    boundaries.py                             # [新增, Alg 2] 双向事件锚定时间/标量二分孪生 (CandidateSource)
    diversity.py                              # [重构, Alg 3] IPO/AETG 合法因子对 + 加权次模设施选址 + 防泄漏切分
    topology.py                               # [新增, Alg 4] 域擦除动态执行拓扑指纹（仅消费 Layer 1 Record/Diff）
    verbalize.py                              # [新增] gpt-6.2-sol 意图转述（含 viable=false 逃生）与盲审包组装
    pipeline.py                               # [新增] 统一配额预算、阶段调度、哈希校验 resume 与按完整 Family 原子发布

  # === Layer 5: 闭环诊断与训练（Learner / RSI Loop） ===
  rsi/
    diagnose.py  compile_req.py  dataset.py  metrics.py  train.py

scripts/                                      # 仅保留极薄兼容入口包装（最终目标 <= 750 LOC，零业务实现）
benchmarks/clinic_ops/                        # 100% 只读冻结 OOD 基准（40 题）
```

> **为什么拆出 `task_spec/` 并拆分 Alg 4**：
> 1. 无论候选来自 Alg 1/2、手工编写还是历史 V2/V3 JSONL，都统一走 Layer 3（`task_spec/`），因此未来整包替换 Layer 4（`task_gen/`）不会牵连编译器和裁判门禁；
> 2. Alg 4 拆成两半：`env_gen/mechanism_graph.py` 建完环境即可做静态机制同构检测，`task_gen/topology.py` 只依赖 Layer 1 的 `LedgerEntry` + `RowChange` + `WorkspaceChange`，两层 DAG 完全无环。

### 3.3 极简接口契约（Protocols & Callables）

1. **复用已有 4 个接口**：
   - `Environment`（[types.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/types.py#L46)）
   - `EnvironmentFactory`（[loader.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/env_gen/loader.py#L22)）
   - `CodeGenBackend`（[backend.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/env_gen/backend.py#L32)）
   - `PolicyDriver`（[runner.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/runner.py#L57)）
2. **唯一新增 `Protocol`（面向多实现候选生产者）**：

```python
class PublicEnvironmentFactory(Protocol):
    """只暴露 reset/tools/invoke/close，屏蔽 seed_db、SQLite 路径、workspace 磁盘目录与 fault schedule。"""
    def __call__(self, work_label: str) -> Environment: ...

class CandidateSource(Protocol):
    def generate(
        self,
        request: SynthesisRequest,
        public_env_factory: PublicEnvironmentFactory,
        rng: random.Random,
    ) -> Iterator[CandidateFamily]: ...
```

- **信任隔离不变量**：`task_gen/`（`pool.py` / `explore.py` / `boundaries.py`）只拿得到 `PublicEnvironmentFactory` 与声明任务输入；SQLite 快照比对、workspace 磁盘 diff、故障表与 oracle 断言编译全部保留在 Layer 3 `task_spec/`（`replay.py` / `blueprint.py` / `screen.py`）可信侧。
- **阶段替换方式（Callable 注入）**：`pipeline.py` 通过显式函数参数接收 `sources: Sequence[CandidateSource]`、`selector: FamilySelector`、`verbalizer: FamilyVerbalizer`、`auditor: BlindAuditor`、`compiler: BlueprintCompiler`。未来替换任何一个组件（例如把随机/Fuzz 生成换为深流程引导源，或把次模选址换为其他选择器），只需改 [cli.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/cli.py) 的一行绑定。

### 3.4 版本化落盘工件契约（On-Disk Artifact Contracts）

保留已有 `spec-pack/1`、`synthesis-request/1`、`deficit-spec/1`（向后兼容新增可选 `bd_feature_weights: dict[str, float] = {}`）、`foundry-v2-episode/1`。在此基础上引入双文件信任分离契约，并升级 `TaskBlueprint` 线格式：

1. **`candidate-family/1`（公开候选文件：`candidates.jsonl`）**
   - 仅含可暴露给 Selector 与 Verbalizer 的公开信息：
     `schema_version`, `family_id`, `source_kind` (`"explore" | "boundary_twin"`), `bundle_digest`, `effective_seed_digest`, `effective_workspace_digest`, `rng_seed`, `members[]`。
   - 每个 member 包含：`member_id`, `reset_clock_utc`, `public_clue_sources[]`（每条操作数的 `(turn, tool_name, arguments, json_path, parent_entity_key)`）, `turn_groups[]`, `changed_variable`（孪生对中唯一改动变量，如 `reset_start.clock_utc` 或 `quantity`）, `bd_canonical`, `causal_edges[]`, `policy_ids[]`。
2. **`candidate-trusted/1`（私有可信侧文件：`candidates_trusted.jsonl`，按 `(family_id, member_id)` 分键）**
   - 存放 `fault_schedule`, `sql_diff`, `workspace_diff`, `oracle_assertions`, `rejection_reason`。**严禁**传入 Teacher 与 Blind-Audit。
3. **`task-blueprint/1` 统一权威编解码**（从 [audit_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/audit_tasks.py#L47-L71) 迁入 `src/foundry_v2/task_gen/blueprint.py`）：
   - 显式写入 `schema_version: "task-blueprint/1"`；读端显式兼容无版本号的历史 V2/V3 JSONL 行，遇到未知 `schema_version` 立刻抛错；
   - 以 bundle 相对路径 `seed_override_relpath` 取代绝对路径 `seed_override_path`；
   - 独立存储 `policy_id: str | None`，结束 V2 `signature_4d[3]` 放 `policy or tier`（[proposer.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/proposer.py#L349)）与 V3 放 `tier` 的口径冲突（`compile_req.py` 依赖一致语义）；
   - `bundle_digest()` 改为校验真实 bundle 核心文件内容哈希（修复 [blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L277-L279) 轻信 `env_gen_report.json` 漏洞）；
   - 断点续传（`resume`）必须校验证据内容哈希，并且**按完整 `family_id` 原子提交**，杜绝“半个孪生对”入库。

### 3.5 诚实分层 LOC 治理方案与五步零破坏迁移路线

- **为什么放弃“单口径 `src <= 5,000 LOC` 硬压 V4”**：
  当前 `src/foundry_v2/` 已有 **4,996 行**（其中非 `task_gen/` 占 **3,539 行**，`task_gen/` 占 **1,457 行**）。即便整文件删除 `proposer.py`（428）与 `synthesizer.py`（72），`src/` 内只剩 ~504 行净空间；把 Alg 1–4 + `replay` + `verbalize` + `pipeline` + 编解码全塞进 500 行只会迫使代码重新流回 `scripts/` 或退化为不可读的 code-golf。
- **诚实分层物理行门禁（Step 1 起在 [Makefile](file:///home/kelong/pycodes/foundry-v2-clean/Makefile#L13-L16) 实施）**：
  1. **信任底座与质检层（Layer 1 Runtime/Verifier + Layer 3 `task_spec/`）**：严控精简可审计，上限 **`<= 3,000 LOC`**；
  2. **可插拔外围子系统（`env_gen/`、`task_gen/`、`rsi/`）**：按模块设清晰独立上限（每模块 **`<= 1,500–2,000 LOC`**），追求清晰可读、整包易换；
  3. **全仓生产代码统计 + 反偷渡校验**：统计 `src/foundry_v2/` + `scripts/` 全部手工 Python 物理行（基线 **8,799 LOC** = `4,996 + 3,803`，排除 `tests/`、`benchmarks/clinic_ops/` 与 `.artifacts/`），并禁止 `src/foundry_v2/` 内部 `import scripts.*`；`scripts/` 最终压至 **`<= 750 LOC`** 纯兼容壳。

**五步增量迁移路径（每步结束必须全绿通过 `make verify` + `foundry verify-freeze` 40 题检查）**：
- **Step 0（当前执行阶段）**：在隔离实验目录 `poc/v4_diversity/` 实施 Phase-1 0-LLM PoC，**不动 `src/` 与 `scripts/`**，首先跨过 G1–G5 硬门禁；
- **Step 1**：合并 Blocker #0（`qualify.py` + 重签合规 `order_ops_v3` 环境包）与 Blocker #1 最小 `blueprint.py`/`screen.py` 扩展，正式拆出 `task_spec/`（`blueprint`, `replay`, `screen`, `contracts`），验证对历史 V2/V3 家族 100% 等价可读，并启用分层 LOC 门禁；
- **Step 2**：把经 PoC 验证的 `pool.py`、`explore.py`、`boundaries.py`、`diversity.py`、`topology.py`、`pipeline.py` 迁入 `src/foundry_v2/task_gen/`（及 `env_gen/mechanism_graph.py`），彻底清除零 LLM 路径中的 `_planning_literals`，同时**整文件删除**冗余的 `scripts/synthesize_tasks.py`（477 行）、`scripts/synthesize_v3_tasks.py`（1,485 行）、`task_gen/proposer.py`（428 行）与 `task_gen/synthesizer.py`（72 行）（立即净消减约 2,462 行旧代码）；
- **Step 3**：接入 `gpt-6.2-sol` 转述、公开 Teacher 与盲审流水线（携带 G6 网关往返探针门禁），收回 `audit_tasks.py` 核心并把 `scripts/` 压至薄入口壳（`<= 750 LOC`）；
- **Step 4**：接入仓库已有 `specs/warehouse_ops.md` / `.artifacts/envs/warehouse_ops/` 作为第二开发包运行 Alg 4 跨环境拓扑验证，并将 `train`/`rsi` 派发彻底收口至 `cli.py`。

---

## 4. 四大任务多样性算法详细工程规范

### 4.1 算法 1：实体局部状态化 Fuzzing + MAP-Elites + HER + 故障感知 `prune_witness`

**所属模块**：`explore.py`（`CandidateSource`）+ `replay.py`（可信剪枝）

1. **彻底封闭的公开信息闭包（Zero Trust Leakage）**：
   - 废除 V3 `_publicly_reachable` 中偷看磁盘种子 SQL 与非公开字段的 `_planning_literals` 做法（[synthesize_v3_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/synthesize_v3_tasks.py#L410-L433)）。
   - 探索器允许吸纳的**唯四来源**：(i) 请求/政策公开文本常量；(ii) `env.reset(start)` 返回的 `reset_observation`；(iii) 分页引导读调用返回；(iv) 前序同一轮或更早轮公开工具观测返回。
2. **分页/枚举清扫引导器（Bootstrap Sweeper）**：
   - 解决 `POL-ORD-09`（`limit <= 10`）遮蔽 `nqm-customer-001` 旧订单和 `inbox` 第 11–15 篇文档的问题；
   - 自动检查所有只读工具 `input_schema` 中的 `enum` 字段（如 `status`, `folder`, `account_status`）及公共文档标题/自然人名子串，按枚举切片 + 默认顺序分页清扫读池。
3. **`ProvenanceEntityPool`（溯源绑定实体池，替换扁平 ID 池）**：
   - 消除全局 99.07%（单客户内 92.3%）的 `(order_id, item_id)` 错配，同时天然避免 `warehouse_ops` 中的 `source_warehouse_id != destination_warehouse_id` 或 `helpdesk_ops` 多角色字段别名冲突；
   - 每条池记录为：`(entity_table, entity_pk_tuple, parent_record_key, source_trace=(turn, tool_name, arguments, json_path), fields_dict)`；
   - 为写工具生成参数时，要求共父关系的字段（如 `order_id` 与来自同一 `get_order` 观测的 `items[].item_id`）必须从同源父记录绑定采样。
4. **幂等键三模式显式探索**：
   - 对参数名匹配幂等语义或规范约束的键（如 `request_key` / `client_ref`），显式分离三种动作策略：
     - `fresh_key`：生成新随机/确定性派生 key，探索新建头/行表路径与 `post_commit_drop`/`pre_commit_drop`；
     - `pooled_replay_same`：复用池中已知 `(order_id, key, item_id, quantity, reason)`，验证幂等成功重放且 0 DB diff；
     - `pooled_replay_conflict`：复用 `(order_id, key)` 但故意修改 `quantity`/`item_id`/`reason` 之一，验证业务冲突拒绝码（如 `orders.refund_key_conflict`）。
5. **领域无关的行级局部性与三大合法多写语义母题**：
   - **关键认知**：`order_ops_v3` 全库 6 张表同属一个 Schema 级 FK 连通分量；即便是单一客户（如 `nqm-customer-001`）名下也挂着数十条彼此无关的历史订单与退货记录，随意拼接两写极易制造“给 A 订单退款却顺手给 B 订单发货”的荒诞任务。
   - **局部窗口锚点**：严格锚定在 **`(主实体记录 Row E, 与 E 显著关联的工作区文档 Doc D)`**——其中 `D` 要么是新建工作区文档（`op="insert"`），要么在正文内容中显式包含区分实体 `E` 的非主体唯一/自然定位特征。
   - **三大允许的多写母题（全领域通用）**：
     1. *Producer-Consumer 数据流链*：写 1 产生的行主键或状态字段（`shipment_id`、`status`、`created`）被后续读或写 2 直接消费；同一行主状态最多允许 1 次推进（除非处于 `pre_commit_drop` 故障重试恢复）；
     2. *同质兄弟批处理*：同一写工具/相同业务政策作用于同一锚点下的两个兄弟子项或同批记录；
     3. *亲和耦合跨平面写*：1 次 DB 写 + 1 次高度关联的工作区文档更新/创建。
   - **轨迹硬约束**：多写轨迹最多包含 **2 次 DB 写 + 1 次 Workspace 写**；入 MAP-Elites 归档前先执行 **0-LLM 唯一性可行性预检**（能通过公开搜索/线索唯一区分实体 `E`，排除如 `order_ops_v3` 13 组重复 `placed_utc` 且无辅助特征的模糊目标）。
6. **规范化 6 维 MAP-Elites 行为描述符（BD）**：
   $$\text{BD} = \big(\text{PrunedWriteMultiset},\ \text{MutatedTableCols},\ \text{WorkspaceOp},\ \text{IsolatedRefusalCode},\ \text{BoundedRowHopDepth},\ \text{FiredFaultMode}\big)$$
   - 彻底剥离所有实体 ID、自由文本、具体时间戳与同轮重试次数；
   - 每个格子确定性保留 1 名精英（优先顺序：`public_verified=True` > 更少冗余工具调用次数 > 规范成员哈希最小）；
   - 同时保留该轨迹的规范因果读写边图 `canonical_causal_edges` 供算法 3 与算法 4 使用。
7. **故障感知、保 Turn 分组 `prune_witness`（HER 核心）**：
   - 修复 [synthesize_v3_tasks.py](file:///home/kelong/pycodes/foundry-v2-clean/scripts/synthesize_v3_tasks.py#L140-L155) 用空规则 `FaultProxy(..., rules=())`、拆分 Turn 且丢弃失败调用的致命问题；
   - **剪枝核心伪代码**：
     ```text
     input: trace = [(turn_k, calls_k, fault_rule_opt)], protected_read_predicates
     1. 确定性识别并保护：(a) 发生故障触发的写与后续恢复轮次；(b) 被断言需要维持的决定性读谓词（如 not_found 缺失读、must_refuse 拒绝前置事实读）。
     2. 每次尝试移除 1 个非保护调用（保持其余调用原有的 turn_k 分组与 fault_rule 触发位置，并验证参数重绑定仍闭合在当前公开观测量内）：
        - 在全新隔离临时环境 replay 剪枝后序列；
        - 同时校验：(i) 重启后 SQLite diff 与目标等价；(ii) Workspace diff 与目标等价；(iii) 全部 protected_read_predicates 仍成立。
        - 若全部满足，则提交删除，重复直至固定点。
     3. 对捕获到的业务拒绝结果，只在独立 probe 副本上记录拒绝原因与决定性前置读；真实入档的 must_refuse 证人轨迹严格包含 0 次写工具调用（reads-only witness）。
     ```

### 4.2 算法 2：双向事件锚定时间与标量边界二分 -> 反事实孪生对

**所属模块**：`boundaries.py`（`CandidateSource`）

1. **为什么不能做全局单调布尔二分**：
   - 实测存在两类不同谓词形态：
     - **双边盒形谓词（`False -> True -> False`）**：`cancel_order` 窗 `[placed_utc, placed_utc + 2h]`、`issue_refund` 时间窗 `[delivered_utc, delivered_utc + 30d]`、`issue_refund` 数量 `[1, remaining]`；
     - **单边阶跃谓词（`False -> True`）**：`mark_delivered` 条件 `clock_utc >= shipped_utc`；
     - **不可二分派生值**：如 `amount_cents` 由单价×数量导出，并不存在于 `input_schema`，算法只扫描模型工具 `input_schema` 里的标量数值参数及 `reset_start.clock_utc`。
2. **全量行枚举与归因账本**：
   - 对每个写工具及对应约束字段枚举目标全集（如全部 107 orders、56 shipments、214 order_items），将每行确定性归类进账本：
     `twinned`（双侧或目标侧均找到 ±1s / ±1 单位翻转） / `single_sided` / `unreachable`（公开读不到） / `masked(error_code)`（被前置条件短路，如 `remaining=0` 或 `delivered_utc IS NULL`） / `inapplicable`（静态状态不适用，如已取消订单）。
3. **4 步隔离二分协议（单边界 ~32 ms @ ~1.32ms 热重置）**：
   - **Step 1（内点实证防遮蔽）**：在事件自身锚点 `t0`（如订单 `placed_utc`、`delivered_utc`，数量取 `1` 或已知 `remaining`）调用**全新 `env.reset({"clock_utc": t0})`** 并探测目标写，确认得到 `ok=True`（即确认无前置条件遮蔽）。若 `ok=False`，立即记为 `masked(obs.error.code)` 并终止该行该维度探测。
   - **Step 2（无副作用双侧指数括界）**：固定其余全部输入参数不变，向左侧（`-1s, -2s, -4s, ...`）与右侧（`+1s, +2s, +4s, ...`）或整数标量边界逐步扩张，**每一次单点探测前后均执行 `env.reset({"clock_utc": t_probe})`**，绝对防止前序写入污染下一探测点。直到两端分别捕获 `ok=True <-> ok=False` 干净跃迁并记录对应业务错误码。
   - **Step 3（22–25 步精确 1s/1 单位二分）**：在已锁定干净单跃迁区间 `[lo, hi]` 上执行精确整数/秒级二分（60 天 = 5,184,000 秒，$\lceil \log_2(5184000) \rceil = 23$ 步，远超 12 步固定次数限制的 ~21 分钟误差），直至收敛到 **`|t_in - t_out| == 1s`** 或 **`q_out == q_in + 1`**，并双点复核二者确切状态翻转与各自唯一业务结果。
   - **Step 4（时代错乱守卫 Anachronism Guard）**：验证候选 `reset_start.clock_utc >= max(目标实体自身事件时间戳, 同事务引用既有退款/货运时间戳, 关联工作区证据文档中的声明日期)`。剔除所有时钟早于背景事实的“历史穿越”伪边界样本。
4. **孪生族输出约束**：每对 `(just_inside, must_refuse)` 同属一个 `family_id`，**严格只变动单一变量**（要么仅改 `reset_start.clock_utc` 相差 1 秒，要么仅改整数 `quantity` 相差 1 单位，且共享同一套公开前置读证人路径）。

### 4.3 算法 3：合法因子对 `t=2` 组合覆盖（IPO/AETG）+ 加权次模设施选址 + 防泄漏切分

**所属模块**：`diversity.py`

1. **Pre-Teacher 预冻结因子表与合法性规则矩阵**：
   - 采样前冻结组合因子表：`F = {write_tool, boundary_polarity, fault_mode, workspace_op, policy_id, hop_depth}`；
   - 基于静态 Schema/机制语义显式禁用不可能对（例如 `quantity_edge × write_return_note`、`must_refuse × post_commit_drop` 同目标），得出确定的可覆盖因子对全集分母 $P_{\text{feasible}}$。
2. **IPO/AETG 引导 + 回放后记账**：
   - 运行轻量 IPO/AETG 从 $P_{\text{feasible}}$ 生成覆盖测试目标队列，优先指导生产者/过滤阶段收集覆盖缺口对；
   - **关键约束**：只有当整族通过 `replay`、`screen` 与 4 轴验证后，才将其真实覆盖的因子对记入已覆盖集合（杜绝“虚报覆盖率”）。
3. **Teacher 前加权次模设施选址（Lazy Greedy / CELF）**：
   $$F(S) = \sum_{i \in U} w_i \max_{j \in S}\big(1 - d(i, j)\big), \quad w_i \ge 0$$
   - 归一化结构距离 $d(i, j) \in [0, 1]$ 定义为 4 个结构化分量的加权组合：
     1. 规范因果读写有向边集合（`canonical_causal_edges`）的 Jaccard 距离；
     2. 修改表/列与写入方式签名的 Jaccard 距离；
     3. 触发政策 ID、拒绝错误码与故障模式集合的距离；
     4. 工作区路径前缀与文件操作类型（`insert`/`update`/无）的距离。
   - 样本重要性权重 $w_i \ge 0$ 由 `DeficitSpec` 映射计算（命中的 `target_mechanisms` / `target_policies` / `target_write_tools` 与 `bd_feature_weights`）；
   - `quotas_by_bucket` 与 `TWIN_PAIRS` 成对约束在外部作为可行性硬过滤约束，保持目标函数 $F(S)$ 的严格单调次模性（惰性贪心获得 $\ge 1 - 1/e$ 理论近似保证）。
4. **LLM 筛选后替补回填（Reserve Refill）**：
   - 若已选家族在 `gpt-6.2-sol` 转述、Teacher 试跑或盲审被淘汰，立即从已验证的 `reserve` 候补池按“补充 $P_{\text{feasible}}$ 缺口对优先，其次最大化 $\Delta F(S)$”顺序补齐整族，保持桶配额与成对性不变。
5. **防泄漏实体-文档连通分量切分与指标诚实性**：
   - 在 [diversity.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/diversity.py#L105-L120) 并查集基础上补充**工作区文档路径节点**：凡属同一 `scenario_family`、共用同一目标实体或同一工作区文档的家族构成同一连通分量，整分量原子切入 `train` 或 `dev_holdout`，实现 0 跨 split 孪生分裂与 0 实体/文档泄漏；
   - **指标诚实性**：在未运行实际被测模型 trials 之前，任何涉及模型通过率/难度分桶 `pass_at_k` 字段必须保持 `null / "unmeasured"`，绝不拿难度标签 `L1-L4` 冒充 `pass@k`。

### 4.4 算法 4：跨环境机制拓扑多样性（无环双阶段拆分）

- **静态机制图（`env_gen/mechanism_graph.py`，Layer 2）**：只读 `spec_pack.json` + Schema 外键与 `mutates_tables`，在环境构建完成后立即检验新环境是否引入正交表/约束结构（不依赖任何回放代码）。
- **动态执行拓扑指纹（`task_gen/topology.py`，Layer 4）**：仅消费 Layer 1 冻结数据类型（`LedgerEntry` + `RowChange` + `WorkspaceChange` + 守卫标签），完全消除与 `env_gen/` 的循环依赖：
  1. **域擦除规范依赖图指纹**：擦除 `domain_id`、表名、列名、工具名与字面量，仅保留读写节点入出度、守卫谓词结构（`unilateral_time_ge`, `bilateral_time_window`, `bounded_scalar_balance`, `distinct_entity_pair`）、原子多表写组基数、数值守恒关系与故障回读闭环边；
  2. **两阶段可证伪实验**：
     - **同构改名负对照（Phase-1 就地验证）**：对回放轨迹做域/表/列/工具名双向随机重命名后重提拓扑指纹——必须精确产出 **0** 个新拓扑；
     - **跨环境正验证（Phase-2 接入第二开发包）**：采用仓库已有的 [warehouse_ops.md](file:///home/kelong/pycodes/foundry-v2-clean/specs/warehouse_ops.md) / `.artifacts/envs/warehouse_ops/`（`source_warehouse_id != destination_warehouse_id`、复合主键 `(warehouse_id, sku_id)`、三表原子账本 `stock + transfers/reservations + movements`）——必须产出 **>= 1** 个在 `order_ops_v3` 中不存在的机制拓扑。

### 4.5 方法论边界与 Verifier 有界任务空间原则

为防止对纯 0-LLM 算法做不切实际的过拟合扩展，明确约定 4 条工程边界：
1. **Bottom-Up 语义上限**：Alg 1/2 是主力覆盖与边界引擎；高阶跨文档排歧仍依托环境 Seeder 的富工作区线索结构（或未来少量 Top-Down 原型互补），并由 G3 30 家族抽检校验现实感；
2. **深前置条件墙应对机制**：若未来出现必须先走 4–5 步依赖草稿/审批才解锁核心写操作的环境，通过新增可插拔 `CandidateSource`（基于 `SpecPack` 写链拓扑引导或读取环境测试 `test_business_flows.py` 作种子语料）平滑接入，无需改下游框架；
3. **训练难度前沿对齐**：首轮 `pass@k` 保持 `"unmeasured"`；接入真实模型试跑进入多轮 RSI 后，将处于可学前沿区（$0 < \text{pass@k} < 1$）的因子优先级合并进 Alg 3 权重 $w_i$；
4. **Verifier 定义合法任务边界（防隐形 DSL 反噬）**：任何超出精简 Layer 3 原子验证原语的奇异探索轨迹（例如未支持的跨多实体混合故障写），一律在准入闸门直接丢弃，**决不为迁就 Fuzzer 产出而破坏裁判底座的简洁正交性**。

---

## 5. 模型路由、角色隔离与网关防护协议

| 环节与职责 | 指定模型 | 严格路由与隔离约束 |
|---|---|---|
| 算法 1–4 探索、二分、剪枝、覆盖选择、拓扑计算、4 轴校验 | **0 LLM** | 纯确定性 Python 执行，固定种子 100% 可复现 |
| **意图转述器（Verbalizer）** | **`gpt-6.2-sol`** | 输入冻结结构化意图 + 公开线索表；支持输出 `{"viable": false, "reason": ...}` 低成本早退；必须通过 `prompt_is_clean` + 零 seed ID 泄漏检测；单独计量 token |
| **公开 Teacher 演示** | **`gpt-6.2-sol`** | 仅可见 `instruction` + `reset_observation` + 公开 `tools()` + 公开观测返回；严禁接触 `CandidateTrusted`；单独计量 token |
| **独立盲审（Blind Auditor）** | **`gpt-6.2-sol`** | 仅见脱敏 `spec + policy_text(effective_reset_clock) + prestate + trace + observed_diff`；看不到任何 `ProcessSpec`/`allowed_writes` 内部答案；单独计量 token |
| **代码审查（Code Audit）** | **`gpt-6.2-sol`** | 独立只读审阅全部工程改动 |
| **架构评估与设计审查** | **`gpt-6.2-astra`（严禁 `fast`）** | CLI 必须显式传入 `-c 'service_tier="standard"'` 覆盖用户全局 `service_tier="fast"` 配置，配 `model_reasoning_effort="xhigh"` |

---

## 6. 最小增量基础设施改造清单（Step 1 进入 `src/` 时落地）

保持核心 `verifier.py` / `runner.py` 语义最小化，仅对以下 7 处做精准窄扩展（**禁止提前到 Step 0 PoC 之前大改 `src/`**）：

| 编号 | 文件与精确位置 | 现行缺陷 | 精确最小改造方案 |
|---|---|---|---|
| **M1** | [qualify.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/env_gen/qualify.py#L265-L268) & [build_contract.toml](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/env_gen/build_contract.toml#L34-L36) | 允许 `reset()` 返回 `None` | 强制校验 `isinstance(observation, dict) and observation.get("clock_utc") == clock`；更新契约提示词并重签环境包 |
| **M2** | [blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L169-L198,L285-L292) (`bind_fault_recovery`, `bound_error_readers`) | `get_refund_by_key(order_id, request_key)` 因参数非自增 PK `refund_id` 返回 `None` | 新增精确唯一业务键查找匹配（如 `(order_id, request_key)`），校验返回头行与子行均吻合，支持 `list_refunds` 与 `get_refund_by_key` 双路径 |
| **M3** | [blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L229-L247) (`obligations`) | `RowMatch` 与 `WriteRule(allowed_pks=...)` 写死工具生成的新插 PK | 对生成式插入行支持 PK-open `WriteRule(allowed_pks=None)` + `AggregateCheck(count delta)` + 非 PK 业务关键列 `RowMatch` |
| **M4** | [screen.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/screen.py#L100-L104) (`check_static`) | 在 `seed.db` 求值新建回执 ID 的 `entity_id_query` | 当目标实体为预期新插入回执时，允许由最终态唯一解析输出 ID，`check_static` 仅验证目标表与列名合法性 |
| **M5** | [blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L200-L227) (`bind_refusal`) | 强制单行 PK 匹配，无法覆盖无 `refund_item_id` 的公开退款明细累计检查 | 支持按父主键作用域绑定子表汇总/列表全量事实组，满足 `orders.refund_quantity` 等余额拒绝证据验证 |
| **M6** | [blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L271-L279,L332-L352) & 线格式编解码 | 绝对路径 `seed_override_path`、轻信 report 哈希、`signature_4d[3]` 混用 | 收回 `audit_tasks.read_blueprint`，升级 `task-blueprint/1` + `seed_override_relpath` + 独立 `policy_id` + 实际文件哈希；明确在未引入操作数级 `forbidden_writes` 前拒绝同工具多目标故障混合链 |
| **M7** | [blueprint.py](file:///home/kelong/pycodes/foundry-v2-clean/src/foundry_v2/task_gen/blueprint.py#L411-L452) (`workspace`, `output`) | `WorkspaceMatch` 全文行等语义僵硬；`summary_facts` 未校验 | 为工作区断言补齐替换/追加语义标记；在纯汇总只读任务引入时按需启用 `summary_facts` 字段级精确断言 |

---

## 7. Phase-1 0-LLM PoC 实操运行手册与可证伪 Go/No-Go 门禁（G1–G6）

> **阈值说明**：下表 G1–G6 为**拟议工程验收门禁阈值**（`Go / No-Go Criteria`），与 Section 2.4 实测 Handler 真值严格区分。只有当 G1–G5 在隔离 PoC 中全部通过，才启动 `src/` 重构与 Step 3 实景 LLM 流水线。

### 7.1 PoC 运行规范（Step 0，隔离目录 `poc/v4_diversity/`）

- **目标环境**：`.artifacts/envs/order_ops_v3/`（PoC 内通过轻量只读包装器令 `reset(start)` 显式返回 `{"clock_utc": self.clock_utc}` 以打通 `run_episode` 验证，同时保持对 `src/`、`scripts/`、`benchmarks/clinic_ops/` 零改动）；
- **对照实验设计**：
  - 固定随机种子：**`seeds = [0, 1, 2]`**；
  - 对照臂：**Matched Uniform-Public-Action Baseline**（同工具调用总预算下从公开闭包参数中均匀随机采样的探索器）；
  - 硬算力/调用预算上限：每实验臂每颗种子总调用数 **`<= 50,000` 次**（含探索、二分、剪枝与复验回放）；
- **PoC 标准落盘产物**（输出至 `.artifacts/poc_v4/`）：
  1. `poc_summary.json`（G1–G5 各项实测指标、运行耗时、对比基线统计）
  2. `boundary_ledger.json`（全量 107 orders / 56 shipments / 214 order_items 归因分类与边界统计）
  3. `map_elites_archive.jsonl`（全部占用格精英轨迹与规范化 BD）
  4. `selection_report.json`（冻结 $P_{\text{feasible}}$、IPO/AETG + 20 家族选址覆盖率、防泄漏 split 图）
  5. `verifier_negatives_report.json`（10 项命名负对照 + 双退款回读路径测试明细）
  6. `coherence_sample_30.md`（按固定种子抽取的 30 个多写家族证据链与人工连贯性核对报告）

### 7.2 六大硬核 Go/No-Go 门禁表

| 门禁 | 可证伪 Go 验收条件 |
|---|---|
| **G1：复现性与公开闭包信任** | **0 次**外部 LLM 调用；同一种子两次全新运行产出完全一致的规范 `family_id`、6 维 BD 与 4 轴裁决结果；**100%** 准入操作数可追溯至公开 prompt / 策略文本 / `reset_observation` / 前序公开读返回；**0** 仅可信侧内部参数泄漏；**0** 例 `abstain` 被误判记为 `must_refuse` |
| **G2：边界全量核对与 `run_episode` 孪生** | 边界账本覆盖全部 **107 orders / 56 shipments / 214 order_items** 并精确复现 Section 2.4 参考分布；经由真实 `run_episode` 跑通并验证至少各 **1 对**完整孪生：`cancel_order` 时间边界、`mark_delivered` 时间边界、`issue_refund` 时间边界、`issue_refund` 数量边界，外加至少 **1 个**已有历史退款且剩余可退余额 `> 0` 的商品样本；每对孪生**严格只改变单一输入变量** |
| **G3：覆盖多样性与多写语义连贯性** | 3 颗种子每颗均能驱动全部 **6 个写工具**产生有效持久化状态变更，达到 **>= 6** 种去重后的规范提交写工具多重集，占用合格 MAP-Elites 格数超过同预算均匀随机基线 **>= +25%**；随机抽检 **30 个**固定种子多写家族并对照其公开线索证据，至少 **28 / 30** 表达单一合理的连贯业务请求，且 **0 例**出现越权兄弟实体写入 |
| **G4：选择覆盖率与零泄漏切分** | 运行前先冻结 $P_{\text{feasible}}$；在 **20 个完整家族**预算下覆盖 **>= 90%** 可行因子对，且同配额下覆盖对数 `>=` 均匀整族抽样对照；`train / dev_holdout` 切分实现 **0** 对孪生被拆散、**0** 个实体或工作区文档跨 split 共享 |
| **G5：验证器与双路径判别力** | 全部选中家族证人在 2 次全新独立回放中 **4 轴全过**；10 项命名负对照 **10/10** 稳定判败：`no_op`、无证据拒绝（`unsupported_refusal`）、错写兄弟实体（`wrong_sibling`）、缺退款头行、缺退款明细行、错误退款金额、错误幂等键、故障后盲目或同轮重试、删去决定性读调用、额外工作区编辑；同时要求**两条合法退款回读路径**（`list_refunds` 与 `get_refund_by_key`）均能正确通过恢复校验 |
| **G6：Live `gpt-6.2-sol` 网关往返探针门禁（G1–G5 全绿后启用）** | Verbalizer / Teacher / Blind-Audit 三角色独立 token 计量；含 `request_key` 的退款家族在实时准入前，必须通过实际 Teacher 与 Blind-Audit 路由的**无害往返探针**（0 DLP 篡改）；任何脱敏或 JSON 截断/歧义证据直接标记为审计失败，同时保持本地 0-LLM 退款覆盖率可独立核算汇报 |

---

## 8. 风险矩阵与待确认执行决策

| 风险项 | 严重性 | 缓解措施 |
|---|---|---|
| 在 `order_ops_v3` `reset()` 未修复重签前直接将 `src/` 接上算法 2 | 高 | Step 0 在隔离 PoC 内单独包装 `reset()` 跑通验证；Step 1 先合入 `qualify.py:266` 收紧校验并重签环境包 |
| 网关持续拦截 `"request_key"` 与邮箱字面量 | 高 | 本地 0-LLM 与 Live 通道彻底解耦汇报；新 SpecPack（含 `warehouse_ops` 生产版及 `order_ops_v4`）改用非敏感字段名 `client_ref` / `idempotency_token` |
| 过度架构重构耗尽 `<= 5,000 LOC` 或破坏 `clinic_ops` | 中 | 先 PoC 证伪后动 `src/`；每次移动旧脚本前整文件清理冗余逻辑，持续运行 `make verify` + `foundry verify-freeze` |

### 请确认以下决策以启动下一阶段

1. **是否批准按 Section 7 方案立即在隔离空间（不修改 `src/` 与 `benchmarks/clinic_ops/`）实施并运行 Step 0（Phase-1 0-LLM PoC，3 种子 + 基线对比 + G1–G5 实测）**？
2. **Blocker #0（`qualify.py:266` 强制检查 + 重新 qualify `order_ops_v3` 环境包）是随 Step 0 同步修复，还是等 G1–G5 全过后再与 Step 1 一并进入 `src/`**？
3. **对于后续新建/迭代 SpecPack（包括作为算法 4 第二开发环境的 `warehouse_ops`），是否同意规避代理网关敏感字段名（如用 `client_ref` 代替 `request_key`、避免邮箱格式触发脱敏），以确保 `gpt-6.2-sol` Teacher/盲审全覆盖退款与幂等路径**？
