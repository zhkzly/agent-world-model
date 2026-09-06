# 场景—目标联合采样：基于现有代码的完整设计

> 2026-09-06；planning。代码审查基线 `ad3d993f30ec588507616216f06fe47fb64371c6`。  
> 本文为当前唯一设计，替代旧版；新增接口/字段是待实现规格。三种扩展、完整验证和 S3 接入仍然保留。

## 0. 改什么、不改什么

将搜索对象从主要是 instruction，改为 `(release_id, reset_start, 公开目标/对象范围)` 这一对起点与目标。起点可以不变，只改变默认世界中选择的对象；也可以选用另一个合法 reset。两种变化分开记录。

不改变业务规则来配合某道题，不假设所有早期起点都更好，不在 S2 直接写原生状态。Task 发布后使用精确 payload，不运行动态场景选择。

重要代码事实：Candidate 已有 `reset_start` 且参与 ID；replay、admission、S3 已消费它。campaign `_run_attempt` 当前未传此参数。`ActorProxy.reset` 已校验非 null 输入与返回 schema；Prepared 内部已有 start schema，但未暴露专门只读访问器。诊断定义含 reset 输入，资格报告的 reset 投影不含原输入。见 research 中的符号级审查。

## 1. 完整链路

```text
核验真实 Release/旧种子输入
→ 提取有限 reset 候选并检查实际起点
→ 如确有初始化缺陷，按 S1 形成新 Release；冻结最终实验输入
→ 固定起点清单、根任务、预算与日程
→ 选择父任务、算子及一个已检查场景
→ 提出完整目标，核对该目标与该起点是否匹配
→ Host 同时冻结 instruction、reset_start 与输出字段要求
→ 新采样会话 fresh 执行，使用现有 TaskDraft/AnswerProjection 终止
→ Host 来源/修改/语义对齐审查、fresh replay
→ 五次 fresh 求解，至少两次通过
→ 两次独立高效求解，记录短解与增量原因
→ 去重、谱系、分档、有限前沿更新
→ 正式 TaskPack，磁盘重载，冻结 corpus
→ 现有 S3 rollout、post-reopen、密封与迁移冷读
→ 未参与筛选的独立评估
```

起点检查不是任务见证。诊断步骤/预检读记录不能接在 Witness 前面充当隐藏 setup，也不能算入 Agent 的工具长度。

## 2. 起点从哪里来

### 2.1 有限来源，禁止任意生成世界

按以下来源收集 `object | null`，精确记录来源和摘要：

1. `null`：保留发布时的默认世界。
2. 已通过旧 reader 的种子 TaskPack 中 `candidate.reset_start`。
3. 已校验 Release 的 actor 项目中 `docs/conformance/scenarios.json` 的每个 `scenario.reset`。
4. 实验配置显式列出的有限合法 reset 输入，须有发布 schema/文档/业务规则依据，再做相同检查。

第三项路径应从 `ValidatedReleaseV3.root / descriptor.actor_project` 解析，不能在未验证目录搜索同名文件。`conformance/evidence/report.json` 的 `reset` 是观察/initial_state，不是可以传回 reset 的参数。原始诊断 ID 和 steps 只供 Host 核对来源，不传给提案器或求解者，不复制为任务或必经路线。

首次盘点提取全部精确候选并报告数量；实际预检受 `max_start_options_per_release` 限制，默认 12，按已声明规则选择且标注未检查项。不能把被预算截断的候选说成不支持。去重按 canonical JSON，保留 null 与 `{}` 的区别；禁止 `value or {}` 归一化。

### 2.2 已有默认世界也能提供不同工作起点

同一个 reset 可以包含待处理、处理中和已完成对象。只选择不同公开对象时，记录 `start_change=entity_selection`，不捏造新 reset。选择不同配置时记录 `start_change=reset_config`；只改 ID/seed 可能只是参数变体。

起点的业务摘要来自 reset observation 或在独立实例中新做的公开查询。所有决定行动的信息必须能被新 policy 自行重新获得。Host 的原生快照用于检查，不为 policy 提供对象 ID 或答案。

### 2.3 小的只读接入

在 `OpenPreparedReleaseV3` 增加防御性复制的 `start_schema`，以及只返回已验证 reset 输入及来源摘要的 Host-only 访问器；可由独立 helper 消费 `ValidatedReleaseV3`，但不让业务脚本访问 `_release` 私有字段或把它整个序列化给模型。

不新增 actor 工具、不开放 protected state、不重写 preparation。读取输入来自真实已验证包；不能改变其 digest 或缓存字节。

## 3. 起点检查：不能只看 schema 和两次一致

每个候选使用新的独立目录。状态检查、公开发现与 Witness 分开，不能让预检把工作提前完成。

### 3.1 四种证据分别保存

| 检查 | 具体行为 | 不足以证明 |
|---|---|---|
| 配置合法 | 非 null 输入按发布 start schema 校验；null 遵循现有默认语义 | 业务配置真的生效 |
| 可重建/持久 | 两个 fresh 实例分别 reset，同 reset observation/受保护初态；关闭重开不 reset 再核对 | 所有业务关系均正确 |
| 场景生效 | 对照声明的业务含义与真实初态/公开事实，按已有规则检查 | 名字叫 hard 就是难 |
| 公开与目标匹配 | 公开可定位目标、必要信息可重新发现、目标尚未完成、前置工作可尝试建立 | 所有 policy 都能解或至少 K 步 |

声明的业务含义必须来自发布 schema/文档、Need-derived Requirement 或经过检查的场景说明，不从 LLM 随意命名推断。如果无法知道某参数应该改变什么，标记 unknown，不把它用于“更早起点”的确定性结论。

可机器比较的字段/关系用现有 schema、JSON pointer 和带实体锚点的公开值核对；检查值相等不等于实体相同。无法机械核对的业务一致性复用一次只读质量审查，要求逐项引用证据；不创建新的通用实体映射/断言解释器，不宣称该审查是形式证明。S1 对相关关系的已有诊断证据可作为环境证据，不作新任务解。

需要公开查询确认时，在预检的独立实例做有预算探索，且每次调用前后用 read_state 确认没有修改。意外改变状态则此次预检不能作为未污染的起点证据。不要仅靠工具名 `list` 判断只读。公开查询参数必须来自该实例的 reset/前序公开结果，而不是诊断 steps 或 protected state。

### 3.2 生效差异与相同状态

保存 `initial_fingerprint = H(release_id, reset_observation, protected_initial_state)`，并保存每个精确配置的 `start_id = H(release_id, reset_start)`。两个配置得到相同投影只说明未观察到初态差异，不证明全部未来行为等价。

配置声明应产生未分派请求，实际仍是已分派：`StartEffectMismatch`。工单未分派但人员/预约关联仍占用且违反已知规则：`StartInvariantViolation`。两个别名配置确实产生同一允许场景：`NoObservedStartChange`，不作为新增难度。不能统一静默改回默认配置。

初态有差异也不够：差异只是无关 ID/时间/元数据时，记录参数变化，不计业务工作量增长。

### 3.3 是否可用是两层判断

场景表只说明 reset 候选受支持且经过检查。目标选择后还要在 fresh 公开实例验证该目标的前置状态和可解性。资源不足既可能需要选择，也可能使目标无解；不能总把资源减少当作变难。

存在一条公开成功路线、fresh replay 与五次准入仍是 Task 发布前置条件。任何 start 检查都不能代替这些。

## 4. 少量数据与身份

不建场景服务/Registry，只增加一个 campaign sidecar 表，建议类型：

```text
StartOption:
  start_id, release_id, reset_start
  source_refs[]                 Host-only，包括原文件/种子身份
  schema_digest
  checks: schema/replay/effect/invariants/public_access
  reset_observation_digest, initial_state_digest
  public_summary                只含由公开观察支持的场景事实
  evidence_refs[], status
```

`status` 为 checked/ambiguous/rejected/unexamined；检查记录要区分不适用和未知，不能空值默认为通过。只对声明的事实和当前目标范围给保证，不能一行 checked 代表验证了整个任意业务世界。

沿用已有拟议 `FrozenIntent`，最少保存：request_id、release_id、精确 reset_start、start_id、instruction、requirements、answer_fields。不要在 Task 中只存场景名或未来动态选择器。

`EvolutionRecord` 增加 parent/child start_id、start_change、retained_goal、changed_object/constraints、起点选择原因和每阶段失败；父子信息不传给子执行会话。`ComplexityAssessment` 保存协议和实际成功路线，不进入 Task 真值。

`reset_start` 已参与 Candidate ID，不为绑定起点再建另一套任务身份。sidecar 的成本、预检时间、worker 数和场景摘要变化不改变已封包任务。same instruction + different exact reset 必须生成新 Candidate 并从头验证；不能只改旧包的配置继续使用旧 expected state/answer。

## 5. 联合选题与三种扩展

### 5.1 程序选择有限候选，LLM 提出语义目标

调度器选择根/父、算子、已检查起点，或向提案器给一个有界的场景选项列表。模型只返回合法 start_id 与完整目标，不返回任意 reset JSON、SQL 或 setup 程序。Host 将 ID 解析成已冻结 payload，不接受额外初始化字段。

对候选对 `(start, target)`，先排除已完成目标、缺公开锚点、声明前置事实不符及不连贯新增工作，再执行见证。选择较早起点不作为无条件偏好；使用父子公开证据、有效工作增量和有限反馈。

固定 request 的 reset_start 与入口显式参数若同时存在，必须 canonical 相等；不相等报 `StartBindingMismatch`，不能任选一个。固定请求绝不能因为调用端漏传而默认为 null。

### 5.2 O1 前置条件扩展

保持完整业务终点，选择需要建立前置条件的合法场景/较早对象，让 Agent 自己完成原来初始化已代做的工作。优先同对象不同起点；换对象时说明混杂。前置条件其实已满足，不能记 O1 增长。禁止先破坏/撤销正常状态再修复来拉长。

### 5.3 O2 对象发现扩展

用公开可唯一解析的业务描述替代内部 ID。尽量固定 reset 和业务终点，避免与 O1 混在一起无法归因。范围/分页不完整时不能用隐藏数据代为判唯一。一个合法搜索足够定位时接受，不限制必须逐级查询。

### 5.4 O3 关联结果扩展

从局部动作补齐同一意图中的关联结果，如取消与符合规则的退款。可保持起点不变，必要时明确重新选择起点并全部重跑。只验证实际场景的条件分支，不声称未执行分支已经验证。需要的新业务能力必须实际存在。

### 5.5 固定题目执行

复用 `sample_task_draft` 的终止格式。实现 coverage 请求与 FrozenIntent 的小 tagged union：共同内在校验相同，原 coverage 形状/focus 规则不硬套给固定题目。

子会话仅见冻结 instruction、fresh reset observation、ToolSpecs、通用 Draft/AnswerProjection 语法和自身 observations。父摘要、start 配置原文、诊断步骤、预检读结果、原生初态、正确 ID、长度目标均不注入；prior_accepted_summaries 为空。必要信息由它自行查询。

采样入口实际调用 `actor.reset(frozen.reset_start)`。Host 在第一次模型请求前核对选中场景的观察/初态与预检记录；漂移则停止，不能执行后再补初始化。之后 evidence/Candidate/replay/filter/probe/S3 的 payload 保持一致。

执行后返回的 instruction 必须与冻结文本一致。沿用有限编码纠错，不能改题、缩目标或额外隐藏执行。独立只读审查逐项对齐 requirement、真实公开证据、修改和答案；不能恒 true，也不能覆盖确定性失败。语义改变作为新 proposal 消耗预算并从头运行。

## 6. 初始化不足时怎样处理 S1

先完成现有包的场景盘点，再决定是否需要修补，避免任务生成中途改变环境。默认不生成新工具或新 Need。

触发仅限有可重现证据的三类：声明的配置未生效；初始化关联状态违反已知规则；Need 已覆盖的工作流缺少任何合法早期起点，且无法通过当前默认世界中的对象或正常公开创建满足。

从可核验原 actor 源创建独立 author workspace，不编辑发布包或 preparation cache。只补 reset、相应数据/schema/测试和诊断场景；原工具目录、业务限制、批量操作及默认 reset 行为应保持，若原默认本就有缺陷必须明确报出不兼容修复。

关系数据由环境自己的 reset 原子建立，例如请求/技术员占用/预约同时一致；reset 内部写 DB 是初始化实现，S2 外部写 DB 才是禁止的 hidden setup。不得让 actor 读取 downstream task_id、Goal 或答案。

使用现有 S1 conformance（包括双实例 replay、逐步 persistence 等）、semantic qualification 和 publication，生成新的 Release ID。修改 start schema 时不能只改文件不重算资格/发布证据。保留原 Release/失败尝试/差异日志。默认 repair_limit=3、每环境最多两次有原因修补，全部成本计入。

原包缺源、凭据或服务不可用是真实外部阻塞；缺整个新业务系统属于范围外能力缺口。不能伪造修补成功或无限自动扩大。所有实验组先绑定相同最终 Release；原版与修补版的效果另列，不把 S1 改善算成纯 S2 算法收益。

## 7. 现有任务验证的必要修复

保留前版限定范围，不在本轮增加通用状态映射。继续校验公开来源、reset、before、after、答案 schema/value、全部真实修改及 2-of-5。

普通发现型 list/inspect 保留在 trace，不默认成为强制 Goal。明确要求的信息结果不可删除。纯结果修改任务可编译为一个小的 `FinalStateGoal`：expected_before 与 expected_after 不同，actual after 等于冻结终态；外部答案/来源/初态校验仍需通过。原 Draft 修改步骤只保留为构造证据，不强制后续复现。

该编译必须在完整 replay 和需求/副作用审查之后；不能把已知错误副作用当 gold。明确的审批、过程中禁止修改等要求，只有现有原生约束/可靠历史或已有过程校验能验收时才发布，不能因为终态一样就忽略过程。

不同合法对象、生成 ID、历史顺序导致精确状态不等时标记表示/验证争议，不强制参考选择、不用大范围 metadata mask 放行。此范围可能限制产量，报告必须包括排除量；不能全部排除后声称解决。

提取一个小的共享来源+Goal 判定 helper 给 S2/probe/S3，受保护结果不得进入 policy。S3 保留 post-reopen、缺陷优先 null。新 source 或 Goal 意义必须有可复核持久证据与版本；不要只在内存加检查而让 cold reader 使用旧含义。

## 8. 工作量控制、短解与保证边界

默认/高效策略复用现有 Host loop 和 route。Host 明确选择实际 system prompt，摘要与 PolicySpec/capture 一致，不删全局校验就放任 driver 自改。每次运行预算记录，SDK 与外层 retry 分开计数、有上限。

每个通过准入的候选追加两次高效求解；任务成功只取决于其公开语义和验证，不看工具数。生产 admission 恰好五次可信会话，不提前/追加到成功。所有额外探测成本保留。

`L_best_all` 为所有已确认合法成功路线的最少调用，`L_best_probe` 只用某个冻结独立协议；无 probe 成功为 null。真实分派调用计数，Host reset/状态读、预检/诊断/replay 内部成本另记。不得把同一 policy 的失败绕路当作任务长度。

加入初态证据：新增前置工作在起点是否真的未完成、由什么公开动作建立、后续怎样消费结果；这个说明由实际事实与审查支持，不用“initial_stage=early”标签直接赋分。

反馈原因：StartEffectMismatch、NoObservedStartChange、前置已满足、公开不可定位、完整目标未完成、合法批量短解、verifier_disputed、环境能力缺口。反馈给提案器和有限队列，不给新 policy；缺陷/unknown 不计成困难。

**本任务没有一般性最少步数认证器。** 不能把 E1/E2、多次失败、schema 一致、工作流步骤数或删一步失败称为认证下界。确需某个有限流程的硬保证时，先独立列出目标必需事实、全体工具/参数效果及合并/自动副作用覆盖，并提供可靠证明；缺覆盖时不标“至少 K 步”。不为得到该标签在本任务中引入全局 BFS/PDDL/LM-cut 工程，也不将其当作已实现能力。

## 9. 去重、有限搜索与恢复

精确实例键考虑 Release、canonical reset、冻结 instruction 与真实任务契约。旧 `_structure_id` 只是重复线索：同目标不同起点或 direct-ID/discovery 不能被它在准入前一律吞掉。语义相似桶内使用小的公开目标/定位/新增工作摘要与必要配对审查；不建万能语义聚类器。

记录 root_id、parent_task_id、start_id 和 start_change；同一目标的起点/seed/ID 变体同家族。不同配置但无观察差异不夸大数量；已知跨根同义合并/隔离记录。日后 train/test 按家族与已识别重复隔离，本次不建新 split 平台。

保留默认 12 根、3 轮、每父每轮 2 提案、每根下一轮 1 后代、72 提案上限。起点检查也有独立有限预算，不能藏在采样之外无限搜索。可行增量、家族覆盖、独立探测工作量及成本用于固定规则选择，不训练调度模型。

每轮先冻结 `(root,parent,operator,start_id,job_id)` 日程，再按现有 Release-level 并发执行；每 worker 独立 prepared/context。完成顺序不决定下一轮。保存每个终态并原子写；模型失败是已完成尝试，resume 不能重试到成功。

已完成的起点检查可按精确 Release/config/检查版本复用，正式 Witness 仍 fresh reset；cache 不是初始 snapshot。中断的半修改实例保留，不当 fresh 复用。配置、策略或验证规则变化开新 campaign。

## 10. 数据闭环与最小代码改动

| 位置 | 必要工作 |
|---|---|
| preparation_v3.py / release_v3 已验证对象 | 小的 Host-only start schema/reset-input 访问器；不暴露 `_release`/protected 全对象 |
| diagnostic_scenarios.py / 已包 actor 场景定义 | 复用 parser 提取精确 reset；不将 steps 转成任务/参考解 |
| 新 task_starts.py（或小 helper） | 有限盘点、检查、生效/差异记录与选择；普通 JSON sidecar，无 Registry |
| task_evolution.py | joint pair 提案、三个算子、固定队列、反馈、谱系 |
| task_proposal.py / task_draft.py | 固定请求、唯一 reset 来源、调用前初态核验、复用 Draft 输出 |
| scripts/run_s2_task_campaign.py / 新薄入口 | 显式传 `reset_start`，子集输入、日程/成本、保留原 coverage 对照 |
| task_candidate.py / task_admission.py | 复用现有 reset 传递，增加 request/evidence 一致性断言；不重复建初始化链 |
| task_goal.py / public_agent.py / S3 | 前述小的终态节点、共享判定与实际效率 prompt 接入 |
| tests / artifacts/readers | 非默认起点全链路、所需语义版本和冷读回归；无全面盲升格式 |

物理 TaskPack 继续携带 reset_start，S3 只消费它，不重新查 scenario menu 或运行场景选择。删除/移动 scene sidecar 不应改变该 Task 的业务起点；审计验证缺依赖可报告，但执行所需声明依赖必须自足。

预检表、谱系、长度和 S1 gap 放 task 外，别塞进 PublicTaskView/TrainingEpisodeView。增加起点选择本身不要求升级这些格式。FinalStateGoal/共享判定等确实改变的语义按影响面做明确版本及 writer/reader 同步，不默默给旧 ID 换解释。

## 11. CLI、预算与公平实验

复用计划中的薄 CLI：

```bash
uv run python scripts/run_s2_task_evolution.py run --config CONFIG.json
uv run python scripts/run_s2_task_evolution.py run --config CONFIG.json --resume
uv run python scripts/run_s2_task_evolution.py verify --campaign-root ROOT --relocation-root NEW_ROOT
uv run python scripts/run_s2_task_evolution.py compare --config COMPARE.json
```

这是待实现命令；run 前置盘点/检查，输出 resolved config，不新增 doctor 服务。除既有 route、输入、预算、roots/rounds/workers 外，增加：

```text
start_policy: default_only | available
start_inputs: default, seed_packs, released_diagnostics, explicit_allowlist
max_start_options_per_release: 12
start_check_read_budget: 8        每候选最多公开查询；不是求解长度
initialization_repair_limit: 3
initialization_repair_attempts: 2
```

来源选择、未检查候选、预检失败与修补成本都保存；密钥不落盘。路径来自实际 manifest，不假设报告写的本机路径一定存在。

在已经冻结的同一 Release 版本、相同工具和判定下，主比较是：

| 组 | 生成方式 | 起点策略 |
|---|---|---|
| C0 | intent_direct | default_only |
| C1 | intent_direct | available |
| C2 | evolution | default_only |
| C3 | evolution | available |

这用现有 mode 加一个起点开关完成，不是四套系统。它分别检验场景选择、任务递进及组合效果。原 direct_coverage 保留作为现有方法参考；evolution_no_feedback 的开关仍实现，用同场景策略的预先限定子实验测反馈，不偷用效率结果选择后代。

所有组共用支持域、准入、最终独立 probe；报告等提案数和完整总成本，不只比较成功任务。场景预检共享成本给出两种口径：完整冷启动成本与清单已可用的摊销成本，不隐去。每组冻结后另跑未用于筛选的探测；增加初始化修补版时独立分组，不能与原版混算。

匹配场景最多 6 组、每组最多 3 个局部干预，预先选样本规则。优先固定 instruction/业务对象/最终要求，仅改变已声明起点；每个配置重新 Witness/replay/admission，参考答案不能跨配置复制。初态必须有目标相关差异；相关资源、其他对象、ID/时间变化记为混杂，不把名称相同就说条件全相同。没有合法匹配对则记录缺口，不通过直接 SQL 造对。

输出阶段漏斗、按 Release/start/root/operator 的产率、真实增量、独立最短已知路线/成功次数、争议、无解及完整成本。更多初态不等于更多独立任务家族。只有真实匹配证据和独立结果支持，才说缓解了简单任务偏好。

## 12. 完整交付边界

保留一个完整 Trellis 任务，不交付未接通半成品。按依赖内部实现和回归不需要用户逐步批准。先查真实包不是另一版本，而是防止以未知初始化能力编造实现要求。

不会把所有原生环境转换为符号规划，不建通用状态映射，不任意改规则，不新增任务专属工具，不无限生成场景。也不能只传一个 start 参数、跑一次成功就宣布全部完成。最终需 R01–R10、真实 TaskPack/S3、场景匹配实验、独立对照及诚实报告。
