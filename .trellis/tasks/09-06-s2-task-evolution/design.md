# 技术设计：场景—目标搜索、完成进度审计与多步语料选择

> 基线 e3610af；本文件为待实现规格，以下新类型/接口不是声称仓库已经存在。
> 产品正确性仍由既有公开执行、真实状态和任务契约负责。复杂度侧不得增加 S1 发布门槛或改变 S3 reward。

## 1. 主流程与四类结果

```text
真实输入/基线清单
→ 可用场景检查；按证据进行有界 S1 修补（必要时，独立于采样）
→ 冻结 Release、场景菜单、根组、策略、预算和实验协议
→ 提案器选择已检查起点并提出完整目标/三个扩展之一
→ Host 冻结完整 instruction 与精确 reset_start
→ fresh Sampling Agent 执行，沿用 TaskDraft + AnswerProjection
→ 需求/公开来源/全部修改核对，完整 reference replay
→ 冻结 Candidate，五次独立准入，至少两次通过
→ 正式封包并从磁盘重新加载
→ 两次独立高效求解、成功路线审计重放、TaskAssessment
→ 基础/多步/证据不足/验证争议分流；更新有界队列
→ 冻结 Corpus，现有 S3 rollout、post-reopen 和 paired cold read
→ 未参与选择的探测、盲审导出/读取和同预算报告
```

Task 的有效性与 assessment/corpus 身份分离。审计发现真实缺陷时以 exclusion manifest 隔离用途，不原地改包；仅长度不够时 Task 仍有效。每轮日程先冻结，所有候选结束或明确 blocked 后再选下一轮，避免线程到达次序改变选择。

## 2. 新代码尽量只有三个职责模块

- `task_starts.py`：读取现有初始化能力、有限检查、精确起点解析。
- `task_evolution.py`：固定请求/提案、三个模式、谱系、队列与 campaign。
- `task_complexity.py`：真实 probe、审计重放、指标、语料选择和报告数据。

来源与 Goal 的共享组合判定可提取一个小 `task_validation.py`，仅为消除 S2/S3 分叉及循环 import，不建新 verifier 服务。CLI 是薄封装；记录复用 canonical JSON/原子文件工具。不按每个数据类新建一个包。

## 3. 数据契约（不是任意 dict）

所有新类型使用项目现有 JSON value/dataclass 风格，防御性复制、拒绝未知字段、规范化摘要、写后重读。新增候选产生字段与受保护证据不能装在一个对象后直接喂模型。

### 3.1 StartOption：Host 侧场景记录

```text
start_id = H(release_id, exact reset_start)
release_id; reset_start: object|null; source_refs; schema_digest
checks: schema / reconstruction / effect / invariants / public_access
initial_observation_digest; initial_state_digest
public_summary; evidence_refs
status: usable | ambiguous | rejected | unexamined
```

usable 仅指已声明事实和适用范围有证据，不代表证明了整个业务世界。null 与 {} 不同；禁止 `reset_start or {}`。配置别名/seed/无关 ID 差异不计新难度。

来源仅为默认 null、已验证旧 Task 的 reset、已验证 Release 的 actor 项目 `docs/conformance/scenarios.json` 中 `scenario.reset`、配置允许列表。Qualification report 的 reset_observation/initial_state 不是 reset 输入。诊断 steps/答案不转换为任务解。

给 `OpenPreparedReleaseV3` 加小的 Host-only 防御性只读 schema/场景输入访问器，或 helper 使用 ValidatedReleaseV3；不在业务脚本到处访问 `_release`。不向 Acting 暴露 schema 对应的全部原生对象/受保护状态。

### 3.2 FrozenIntent：固定采样请求

```text
kind = fixed_intent
request_id = H(canonical request without request_id)
release_id; start_id; reset_start
instruction_exact
requirements: [{text_span, role: outcome|condition|process|answer}]
answer_field_requests: [{key, public_meaning}]
```

requirements 必须与 instruction 对齐，只用于覆盖审查，不是新 DSL。无 expected answer/原生终态/参考步骤/最少调用数字。父任务和 delta 不在 FrozenIntent 的 Acting 投影中。

使用 `SamplingRequest = SamplingTarget | FrozenIntent`。为两者提供统一 `request_id_of`；保留旧字段名 `sampling_target_id` 时明确它绑定规范请求摘要，不伪造 focus tool/shape。

### 3.3 EvolutionRecord：一次提案的过程

保存 job/root/parent/round/operator、父子 start_id、start_change（none/entity_selection/reset_config）、完整请求、保持/新增的工作、每阶段产物引用、terminal/reason、成本。纯数据，不放生成 Python 或任意 setup。

### 3.4 TaskAssessment：独立于 Task 真值

```text
assessment_id; task_pack_id; protocol_id; verifier_id; evidence_refs
known_success_lengths; efficient_run_outcomes; L_best_all; L_best_probe
progress_audits[]; dependencies[]; task_kind
semantic_review; novelty_review; known_short_route; verifier_dispute
selection: basic | multistep_empirical | undetermined | quarantined
selection_reasons; cost; updated_from
```

`task_kind` 为 workflow/information_dependency/constraint_decision/mixed/unknown，多标签可用但不把类别数量当分数。同 Task 的 assessment 更新不改 Task ID/reward；CorpusManifest 绑定所用 assessment 和 selection policy 版本。

## 4. 场景检查与目标选择

每 Release 默认最多预检 12 个精确 reset，每次最多 8 个公开读取；报告总数、已检查、预算未覆盖，不能把未检查称不支持。

检查顺序：输入 schema → 两个新实例 reset 一致 → 同实例 reopen 不 reset 后一致 → 声明业务事实是否实际生效 → 已知关联不变量及公开可发现性。格式正确和两次相同不能代替业务生效检查。

公开探索只在丢弃实例进行，逐次 protected read 判断实际未修改，不凭 list/get 名字认只读。出现修改则这次预检不能充当未污染起点；不把探索带入 Witness。

机械可核对事实用现有 schema/pointer/实体锚点核对；同值不是同实体。业务含义不明确时用一次只读有证据审查或标 ambiguous，不猜测自动映射。Need 不要求的人工阶段不能作为场景要求。

默认世界中选早期对象可直接利用，不必换 reset；需标 entity_selection。优先构造同对象同终点的不同合法起点对，其他资源/ID/时点一起变化须记录混杂。

调度器给提案器有限的公开场景摘要和 start_id。模型只能选择现有 ID，Host 解析成 payload，不接受任意 JSON/SQL/快照。选中起点与拟定目标还必须重新通过公开执行证明可解；资源少不自动代表更难。

## 5. 固定意图执行与三个算子

### 5.1 复用采样内核

修改 `sample_task_draft` 接收 SamplingRequest，拆开：共同 Draft/schema/来源校验，以及只对 SamplingTarget 执行的 coverage 校验。fixed 请求没有强制 focus/shape，不允许构造一个假 SamplingTarget 来绕过断言。

建议入口使用未提供 reset 的 sentinel，而非 None：coverage 未给时默认 null；fixed 请求默认取其 reset_start；若同时显式传参，必须 canonical 相等，冲突报 StartBindingMismatch。后续 evidence/Candidate/replay/admission/probe/S3 必须相同。

首个模型请求之前检查实际 fresh reset observation/initial state 与所选场景证据；漂移立即停止，不补隐藏 setup。保护当前既有 Host locator 比较规则，不为了场景一致随意删字段。

Acting 输入只有 instruction、fresh reset observation、ToolSpecs、通用 Draft/AnswerProjection 语法及自身 observations。父摘要、预检结果、reset 配置全文、诊断 steps、参考答案、长度阈值不进入；`prior_accepted_summaries=()`。业务 brief/父公开题目留在提案侧。

沿用现有 status=draft/unsupported、goal_json/answer_json 的终止协议，不另造 Witness done 或独立 Extractor。返回 instruction 必须逐字相同；只容许既有限额内的格式纠错，不得缩题或重复已完成动作。

### 5.2 O1/O2/O3 是一个提案器的三种模式

| 模式 | 改变什么 | 必须留下的证据 | 无效扩展 |
|---|---|---|---|
| prerequisite | 选择尚未建立必要前置工作的合法起点，保持完整终点 | 初态相关事实、实际建立动作与后续消费 | 前置早已满足；先破坏再修复 |
| discovery | 用唯一可公开解析的业务描述替代已给 ID，尽量固定起点 | 范围/唯一性、执行者重新获得目标 | 仅改名；分页不完整；继承父 ID |
| outcome_extension | 补齐同一需求的关联结果 | 新增结果与原意图/真实规则的关系及完成证据 | 拼接无关查询；要求不存在的功能 |

LLM 提出语义候选，不自授 complexity 分数。完整场景的实际分支需独立验证；不把 If 中未走到的分支称为已验证。

### 5.3 需求—证据审查

Host 保留所有真实修改、公开参数来源、答案 pointer/schema 和 replay。独立新上下文只读审查逐项输出：条款、相应公开证据/状态差异引用、已满足/缺失/不明确、无关副作用、额外答案字段与可能的多解。

引用由 Host 分配并校验存在；审查不能执行新工具补证据、改任务或覆盖确定性失败。该审查不是正式 S3 reward，不声称消除了所有语义错误。正式实验还需独立盲审（见评估协议）。

改 instruction、目标约束或 reset 是新提案，计预算并全量重跑。部分成功不可改写成更小的“成功扩展”。

## 6. 最小验证修复与统一判定

### 6.1 保持支持域明确

继续使用唯一公开对象、可公开复制/组装参数与答案、可稳定比较的完整原生终态。当前行为精确比较 before/after/answer，改一个节点并不解决任意多解、生成 ID 或历史顺序差异。

合法替代解遇到不同语义等价表示时标 verifier_disputed/representation_unsupported，隔离相关任务用途，不强制参考 ID、不忽略全部 metadata。该限制的排除量必须报告，不能全部过滤后宣称通用有效。

### 6.2 FinalStateGoal 是有限叶节点，不是万能 verifier

仅对通过完整需求/修改审查的纯结果状态修改任务，由 Host 在真实 replay 后将构造目标编译为 FinalStateGoal；require expected_before != expected_after 且 actual after == frozen expected_after。外层 reset/before/answer schema/value/source 检查全部保留。

Draft 仍引用原来实际完成的修改，未解释修改仍拒绝；编译后保留 Draft/replay 作为构造证据，但不要求后续复现参考读写工具。该节点无新 entity selector、动态查询、任意 Python 或领域 if/else。

必要审批/过程规则不能靠终态一样绕过；只有已有原生执行约束/可靠历史或当前可验证过程足以落实时才发布，否则明确不支持。普通辅助取证读不作为强制 Goal；明确要求的信息结果不能删除。旧 query/refusal/If/ForEach 行为保留回归，不全部改成终态任务。

### 6.3 一个共享组合判定

抽取 `evaluate_public_completion(candidate, capture_or_trace, reset, before, after)`，内部复用来源解析和 evaluate_goal，返回 evaluation、origins/source status、typed defect/violation。S2、probe、S3 和对应 cold readers 用同一语义；不要只复用 evaluate_goal，其他检查各写一遍。

健康执行但目标未满足为 policy failure；环境/证据/基础设施不可信为 typed defect。S3 保持 close/reopen，不 reset；verification defect 优先 null。已知 verifier 缺陷不能稳定写成模型负样本。

源自公开 schema 的常量或派生计算是否支持，以现有实际契约为准；本次不偷偷扩展成任意推导语言。同值匹配只能是来源候选，不能直接记为因果边。

### 6.4 格式改动必须先做影响表

FinalStateGoal 影响 GoalTruth 解析；fixed 请求影响 sampling evidence 的身份来源；S3 补来源判定可能影响 trusted Episode 证据。实现前列清新增字段/语义、身份预映像、writer、reader、filter/S3/source/batch 消费者及测试。

改变契约就升级相应格式并原子适配所有消费者，生产只读当前 clean-break 格式；未变的公共 view/envelope 不为了名字整齐盲升。旧包用固定旧 checkout 验证，旧公开种子做一次性显式快照后重准入，不建长期双版本平台。assessment 不混入 TaskPack 真值或 TrainingEpisodeView。

## 7. 高效求解：实际生效且不泄漏

给 ResponsesPolicyDriver.from_route、capture_public_episode、_capture、_public_input 增加同一个 Host 选定的默认/efficient system prompt 参数；在 PolicySpec、实际请求 instructions、PublicEpisodeInput 与 capture 中绑定同一摘要。保留 default 文本与原行为；不简单删除全局 digest 判断。

复用现有 Host loop、route 和 provider-turn 预算，每个会话新建 driver。efficient 只要求正确、公开取参、减少冗余，允许合理批量/直接入口，不包含已知路径或最低调用数。

每个正式准入任务追加恰好两次高效 probe；它们不是第六、第七次准入，不改变 2-of-5。全部失败则 probe 不充分，不称“很难”。基础设施 retry 与正常求解次数分开，保留 SDK/外层实际重试及费用；不要无边界叠加。

新模式原先已有的 provider-turn 上限必须真实执行。新增其他预算字段只有实现相应 Host 执行检查后才可出现在配置中，不能把未支持 token/tool 上限写成已生效。实测总 token 阈值仅能事后观察时报告最后请求超额。

## 8. 完成进度：识别八次调用中真正的工作，不制造前缀成功样本

### 8.1 用通用审计重放取得逐步状态

从已确认成功的公开 trace，在独立 fresh 实例按原 reset 和公开来源重新解析参数、真实调用、逐步 read_state。复用/提取 materialize_candidate 的重放组件，不每环境写分析脚本，也不在正式 policy prompt 注入状态。

审计运行的观察和最终状态必须与其所审查路线匹配；有漂移/错误则 audit unknown/defect，不篡改原 Episode 的 reward。参考轨迹能在原 replay 内顺便记录状态；probe 则离线重放。默认每 Task 至多审计两条最短的高效成功路线，另复用参考 replay；未审计路线明确标注。

这增加的是 Host 侧取证成本，不是模型工具长度。完整存储证据，不要求把逐步 state 加进每个公开 Episode。审计辅助目录/时间/回读次数不能改变任务或策略身份。

### 8.2 指标精确定义

- `L_total`：该次 policy 的实际 dispatched 公共调用数，业务拒绝也算，协议错误未分派另计。
- `L_best_all`：reference/admission/probe/S3 中已知、公开有效的成功路线总调用最小值；无该集合成功时 null。
- `L_best_probe`：只对指定冻结 probe 协议的成功运行取最小值，不能混不同模型/预算。
- `k_state_first`：已审计路线首次达到冻结业务终态的调用位置；纯查询/不可用时 null。
- `k_state_stable`：从该位置到成功路线结尾持续满足该终态的最早位置；与 first 分别记录，防止达到后破坏再恢复。
- `k_answer_supported`：全部请求答案字段已具有正确实体/字段/时点的公开来源证据的最早位置；不能只搜索 expected value 子串。无法确定时 null。
- `k_completion_candidate`：仅在上述证据和全部要求可核对时，给出可考虑结束的最早前缀位置；过程条件无法检查则 null。它是分析结论，不是模型已实际在此提交成功答案。
- `post_completion_tail`：有完整前缀证据时的尾部调用；否则 null，不能把所有终态之后的读取都叫冗余。

已有 AnswerProjection 的 seq 引用只能用于它绑定的原 trace。不能把参考 seq 套到其他 probe；新 trace 必须建立自己的字段/实体/时点证据。探测输出的答案是 policy 自己提交的，不向早期前缀塞 reference answer 调 evaluate_goal 来制造成功。

只因 state 第2步相同、答案第6步才可获得，不能裁到第2步；答案字符串提前出现但用户要求的审批/修改尚未完成，也不是完成。瞬时命中、旧版本证据、错误对象同值都要反例测试。

本次不自动裁剪/重写 SFT 轨迹。确认早完成的路线可使任务降档，最终 S3 原始交互仍完整保留。需要一条真实短解作证时应让新 policy 自行完成，不能由 Host 代答。

### 8.3 依赖证据不是 LLM 报的整数

以真实动作节点及来源/状态引用保存局部链：source event+pointer → consumer event+argument，或有文档依据的状态建立 → 后续使用。机械检查先后、值、类型/实体锚点与证据存在；语义用途另由审查引用说明。

相同常量、独立重复操作、字段数量不自动成为依赖深度。workflow_depth 用经核对的节点链长度，三节点是两条边。只在一条参考解上成立时标 observed，不宣称所有方案必需。代表性局部删步/匹配起点可加强证据，但不作为每题/每环境 Release 门槛。

## 9. 确定的语料选择规则

定义纯函数 `select_task(assessment, selection_policy)`，不在函数里调用模型、工具或修环境；只消费已保存的事实/审查结果。同输入输出相同，并记录所有 reason codes。

默认经验多步策略：min_calls=5，minimum_efficient_successes=1（共2次），minimum_verified_chain_nodes=3（2条边）。参数是本实验的选择目标，不是通用“好任务”定义；改参数需新 policy/Corpus 版本。

按优先级判断：

| 条件 | 结果 |
|---|---|
| 存在已知真实环境/任务语义/验证争议 | quarantined；不当负样本、不可进前沿 |
| 未通过 Good Task 准入 | 不进有效池，保留原失败/blocked |
| 任一已确认正确路线 < min_calls | basic，并记 known_short_route；原成功 reward 不变 |
| 已可靠确认的完成前缀 < min_calls | basic，并记 early_completion；不自动生成短 SFT 行 |
| 无高效成功、进度/关键依赖/语义证据不充分 | undetermined；不是困难证明，也不是 release 失败 |
| 非重复、语义合格、上述探测完整、审计完成前缀及真实链满足配置 | multistep_empirical |
| 其余已知不满足目标要求的有效任务 | basic，记录具体不足 |

状态修改型候选须有可检查的业务进度证据；纯信息型候选须有可检查的答案证据，不为了统一分数强行产生 state change。流程/信息/决策类别分开报告，短任务仍可用于其他语料用途。

新增正确短解会更新 assessment/Corpus，不改旧 Task 真值。生产选择证据与最终评估证据不同；不能用选题的两次 probe 再宣称无偏测试。所有模式共用此函数和阈值，不能只让基线保留原来的粗筛选。

## 10. 队列、反馈、去重与恢复

三个算子轮转，默认12根、3轮、每父每轮2提案、每根下一轮最多1后代、总计至多72提案/模式。有界来源检查/配对判断/审计也在配置中。以 root/start/operator/job 固定日程；基础设施失败不增加语义提案名额来凑成功。

正常方案只让有效、非重复且新增业务要求有证据的后代进入前沿；排序为目标相关依赖增量、根/环境覆盖、选择档位缺口、真实成本，最后稳定 job_id。不能按总 tool calls 越高越优先。无增长不是 policy failure。

| 反馈代码 | 程序/下一提案动作 |
|---|---|
| prerequisite_already_satisfied / early_completion | 重新选择已有合法起点或扩展未完成业务结果 |
| direct_or_bulk_shortcut | 接受高效解；不删入口，换目标/方向 |
| discovery_co_covered | 本次发现扩展无预期增量，不要求重复查询 |
| incomplete_intent | 保留失败，新提案计新预算，不能缩题后复用 |
| unsupported_representation / verifier_disputed | 隔离；不增加难度权重，不自动调用 Builder |
| missing_start / confirmed_need_defect | 记录 gap；仅另行冻结修补清单才进 S1 |
| no_successful_probe | unknown，不因失败优先选成“困难任务” |

反馈只包含公开可解释原因/行为摘要，不给 Acting 泄漏父轨迹或答案。no_feedback 模式的前沿/提案看不到 probe/进度/选择分数；它仍在终局接受同一外部筛选，以公平分离搜索与筛选收益。

去重：精确实例考虑 canonical reset/题目/契约；旧 structure_id 只作比较桶，不直接淘汰 discovery/不同初始工作量。桶内有界比较公开目标/定位/增量；改写、ID/seed/start 变体归根家族，不冒充独立样本。跨根已识别重复建立 leakage_group；不建全局语义聚类服务。

所有父子同组。调参集与最终评估根组先冻结，评估结果不能回流改 Prompt 后继续报同一 heldout。默认12根只够工程/探索性证据，不意味着论文统计充分。

复用现有 Release-level 并发、每 worker 独立 prepared/state_events、原子写入。已完成job恢复跳过；正常模型失败不重新求解。中断未完成实例保留后从新实例重建，限制 infrastructure attempts；不恢复半修改世界成 fresh。配置/模型/验证变更需新 campaign。

## 11. S1 可行性：修反馈和受控入口，不加发布挑战

### 11.1 改现有诊断错误的信息，不改通过标准

`_validate_diagnostic_step` 的 mismatch 需要携带可复现证据：scenario/reset 引用、失败前公开调用前缀、工具/参数、expected、实际完整 observation/error、before/after diff 或完整日志路径、actor digest。stdout/stderr/异常链脱敏保留；不能只返回 expected_ok/actual_ok。

preflight → CommandResult → _feedback 不丢这些详情。Builder 有权限读取修环境证据；这些数据不进 S2/S3 policy。Provider/transport/Host exception 与候选代码失败不同，不能全部要求 Builder 改业务逻辑。

### 11.2 修补已有工程必须有真实接口

当前 prepare_builder_workspace 要求空目录。保留此保护，提取 run_builder 中已准备工作区的同一迭代内核。新增受控入口：`repair_released_actor(validated_release, repair_request, new_author_root, config)`。

入口验证源 Release，复制可核验 actor 源到新的非symlink author根，原包/cache不变；保留/重新绑定同一 Need-derived projection 与 contract摘要，列允许修改的reset/已证实规则/相应测试。共用 CandidateBuild、run_candidate_checks、acceptance_check，不复制第二套 Builder循环。

不把 TaskGoal/答案写入actor；不通过取消 readonly、修改 frozen Need、关测试解决失败。修补输出重新 conformance/semantic qualification/publication/cold prepare，身份变化即新 Release。默认最多3环境×2修补请求，每次仍使用有限 Builder轮数；不引入无限循环。

若 acceptance_check 抛异常：保留stage和真实类型。只把确定属于候选实现的失败转换成可修反馈，provider/infra/Host异常单独终止或按有限基础设施预算重试，不吞所有异常返回业务失败。builder_stalled 不以修改无关文件绕过。

所修内容不足以支持复杂任务时，报告环境上限；不能临时增工具、审批步骤或生成一个新业务世界。S1本身无任务复杂度、语料数量或独立短解的发布条件。

## 12. 正式消费、CLI 与输出

每个 Good Task 用现有 seal/load 产生正式包；assessment阶段可以在封包之后运行，包不因此自动进入目标 Corpus。S3只读冻结Corpus和自足reset，不查可变scene menu。probe/admission记录不冒充独立S3训练轨迹。

新增脚本入口（待实现）：

```bash
uv run python scripts/run_s2_task_evolution.py run --config CONFIG.json
uv run python scripts/run_s2_task_evolution.py run --config CONFIG.json --resume
uv run python scripts/run_s2_task_evolution.py verify --campaign-root ROOT --relocation-root NEW_ROOT
uv run python scripts/run_s2_task_evolution.py compare --config COMPARE.json
uv run python scripts/run_s2_task_evolution.py audit-export --campaign-root ROOT --output AUDIT_ROOT
```

run先校验实际manifest/IDs/route/预算/输出目录；失败不得回退mock或另生成环境。compare运行或消费配置声明的完整比较任务，不能把不同版本旧报告拼表；resume同协议复用已完成job。

输出保留：resolved-config、inputs、run-contract/format-impact、starts、frozen schedule、每job请求/trace/replay/filter/review/terminal、正式TaskPack、assessment、lineage、selected与all-valid corpus、S3 paired artifacts、audit pack、comparison/report。只用文件，不加数据库。

成本按preflight/proposal/witness/review/replay/admission/probe/S3/repair分列。公开工具长度、provider tokens、请求次数、墙钟、Host执行与人工介入不是一个指标。价格不可用时用token/请求，未知费用不能填0。

原根与新根验证均使用正式reader，声明依赖完整复制；检查篡改、缺依赖和公共投影。cold read是完整性/重算验证，不等于重做模型语义审查或新训练。

完整对照、盲审、统计和主张限制按 research/evaluation-protocol.md；具体工序与测试按 implement.md，不能实现API后留用户自行接线。
