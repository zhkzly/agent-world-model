# 场景—目标联合采样：实施、测试与验收

> 一个完整交付，非第一版/第二版。当前为 planning；准备材料不启动实现。

## 1. 启动与完整上下文

获得用户实现指令后，在确认的工作目录验证/启动已有任务：

```bash
TASK=.trellis/tasks/09-06-s2-task-evolution
python3 .trellis/scripts/task.py validate "$TASK"
python3 .trellis/scripts/task.py start "$TASK"
python3 .trellis/scripts/task.py current --source
```

按 `implement.jsonl → prd.md → design.md → implement.md` 加载，读取 research 审查。遵循 AGENTS、PROJECT、DECISIONS 与当前 workflow 的 channel implement/check；主会话负责集成，worker done 不是总任务完成。当前 CLI 如有差异先读实际 --help，不宣称运行了不存在的命令。

确认 `s3-sft-trajectories` HEAD、dirty paths 与 `ad3d993` 差异。用户路径 `/home/kelong/pycodes/foundry-s3-sft-trajectories` 必须本机存在，不能以本工具容器代替。保护旧代码/产物，不 reset --hard/clean，不在已发布包或缓存中 patch。

## 2. 源码核对与真实输入清单

先核对以下已知链路，不重复实现：

```text
_run_attempt 当前缺少 reset_start 参数
sample_task_draft → actor.reset(reset_start)
TaskSamplingEvidence → Candidate.reset_start（已参与身份）
materialize_candidate → actor.reset(evidence.reset_start)
_filter_attempt → actor.reset(candidate.reset_start)
run_task_episode → actor.reset(candidate.reset_start)
post-reopen → 同一实例，不调用 reset
```

读取实际 S1/S2 manifest、Release/TaskPack，形成旧基线 S3/冷读日志。报告路径只作线索；缺文件/凭据/服务是外部阻塞，不新造相似环境或换模型掩盖。

在改 reader 前保留经过原 reader 核验的公开根任务与 Host reset payload、Release 引用。旧 hidden Goal/答案/轨迹不进入提案/执行者。只读旧基线用于原数据验证，不另造长期兼容平台。

## 3. 内部执行顺序

### A. 场景能力盘点与检查

从已验证 Release 获取 start schema；从其 descriptor.actor_project 下的真实 `docs/conformance/scenarios.json` 提取 reset 输入。不能从 qualification report 的 reset observation 反构初始化参数。

收集 null、旧种子 reset、诊断 reset 与有限 allowlist；保留 null/{} 区别。每 Release 记录全部候选数、预算内检查数、原世界不同阶段对象的公开证据，以及不适用/未知原因。

完成两个 fresh reset + reopen 的观察/受保护初态检查，再核对配置是否产生预期业务事实。schema、确定性、生效、业务一致性与公开可发现性分列。公开预检读发生于丢弃实例，每步确认没有状态修改，不把预检结果注入正式 policy。

对证实的初始化缺陷/缺早期情境按 PRD 的有限修补预算进入原 S1 author/conformance/qualification/publication；保留旧包和版本差异。冻结最终实验 Release 后再大批采样，禁止实验中途改变规则。

### B. 固定起点与完整任务接入

实现 StartOption sidecar 与 fixed-intent 请求。Host 解析 start_id 到精确 reset_start，并在调用 sample_task_draft 时显式传递。请求与参数不一致必须拒绝；不能丢参回退 null。

首次模型请求前核对 fresh 实例初态与被选场景证据，后续 evidence/Candidate/replay/admission/probe/S3 全链路同 payload。沿用 TaskDraft/AnswerProjection 返回方式，执行者不看父摘要、预检读取、diagnostic steps、reset 配置全文、隐藏答案或长度。

提案和审查可以复用当前模型新会话；三个算子是同一个提案器的模式，不建多个长期子系统。任何改题/改起点都重新产生候选，禁止复用旧 expected answer/after。

### C. 必要验证、效率策略、完整搜索

实现最小 FinalStateGoal 及必要读/写路线修复，不取消完整状态/答案/source 检查。明确过程要求必须由原生规则/已有可验证过程支持，不能在纯终态节点中被忽略；语义歧义或合法终态差异明确隔离。

抽取共享 source+Goal 判定供 S2/probe/S3，保持 S3 post-reopen 和缺陷优先 null。Host 支持默认/高效实际提示并核对 digest，不删校验。按真正变更的契约完成版本、writer/reader/身份适配，不全部盲升。

完整实现 O1/O2/O3、场景与目标共同选择、短解原因反馈、去重谱系、有限轮次前沿、原子记账、Release-level 并发和恢复。恢复不能重新跑正常语义失败，也不能复用半修改实例。

### D. 正式消费和独立实验

正式封包→磁盘重载→既有 S3 rollout→关闭重开→paired 冷读，并在独立新根检查声明依赖。生成场景清单不可访问时，密封任务应仍有完整 reset payload 可执行。

运行 design 的起点策略×生成方式比较、反馈子实验与代表匹配起点分析。所有组都用相同版本、同支持范围/验证、固定预算和独立最终 probe。不可通过不同配置复制旧标签制造 paired 数据。

自身代码/契约错误修复后继续全部验收，不在一个 canary、单元测试或内部提交后结束。超出范围的业务系统缺口和外部阻塞如实列出，不能无限扩大。

## 4. 行为测试矩阵（当前唯一清单）

保留已有回归；以下每项映射到真实测试函数，可合并文件。fixture 仅作测试，不作算法实测成果。

| ID | 必测行为 |
|---|---|
| T01 | 固定题目传入实际会话；改题、缩目标、增隐藏字段拒绝；coverage 模式回归 |
| T02 | policy 输入无父摘要、预检 trace、reset 全配置、诊断步骤、hidden ID/answer/长度目标 |
| T03 | 沿用 Draft 终止及公开 AnswerProjection；schema 无 expected 常量 |
| T04 | 不完整目标、未解释修改、无关副作用不能因 trace 非空/LLM 同意而通过 |
| T05 | 公开来源保护及同值不同实体、未支持计算的正确归因 |
| T06 | list/inspect 等价发现后同终态均通过；无需参考辅助读 |
| T07 | FinalStateGoal 拒绝不变/错状态/错答案，接受支持范围内公开替代写路径 |
| T08 | 不能从混入无关修改的 Draft 编译终态目标；合法不同 ID/历史表示要记录争议 |
| T09 | 必要过程绕过反例失败，无法验收的过程候选不发布 |
| T10 | 同健康 capture 的 S2/probe/S3 source+Goal 一致；post-reopen 故障 reward=null |
| T11 | 默认/效率 prompt 真实生效并绑定摘要；摘要不匹配和 driver 复用失败 |
| T12 | 五次有效准入/2-of-5 边界，无第六次凑数、无把基础设施失败计模型错 |
| T13 | O1 可行前置、已完成前置、缺合法起点、先破坏再修复分别归因 |
| T14 | O2 唯一公开定位、未完整分页、只改名字、父知识泄漏正反例 |
| T15 | O3 相关结果与无关拼接区分；单场景不谎称另一分支已验证 |
| T16 | 参考10、高效4按4分档；无独立 probe 成功为null，不保证下界 |
| T17 | 不同协议不能混算；预检/reset/Host/replay成本不计 policy length |
| T18 | 短解原因改变下一提案，不进入新policy；无增长不当成长任务 |
| T19 | 同目标不同reset、direct-ID/discovery不被粗结构键全部合并 |
| T20 | reset/seed/ID/改写变体不新增独立根；已识别跨根重复记录/隔离 |
| T21 | 前沿/轮数/提案及起点检查预算有上限；任务通过条件无长度阈值 |
| T22 | 固定日程不受worker完成顺序影响；prepared/state_events不跨worker混用 |
| T23 | 完成job恢复跳过、正常失败不重跑；中断新实例重建、保留旧证据 |
| T24 | 改Release/配置/策略/验证版本开新campaign；原子写和汇总重建 |
| T25 | no-feedback子实验不偷用效率结果选后代；独立评估不复用选题结果 |
| T26 | 正式TaskPack磁盘重载进入S3，admission/probe不冒充SFT轨迹 |
| T27 | 真正变更格式的严格读写/身份/消费者回归；旧包不原地重标 |
| T28 | 本地/迁移cold read一致，篡改/缺依赖可检测；报告来源可追溯 |
| T29 | 删步不得回填仅被删读才提供的ID；局部失败不宣称全局必要 |
| T30 | 缺原产物/服务/凭据不使用mock替代，真实失败仍完整记账 |
| T31 | 场景源来自已验证actor路径；report.reset不是reset payload，诊断steps不能进入任务 |
| T32 | null与{}不合并；禁止truthiness归一化；无效schema拒绝且不回退默认 |
| T33 | schema有效但reset忽略配置被生效检查发现；稳定错误不算checked |
| T34 | 配置别名无观察差异不算新增场景难度；无关ID差异不算前置增长 |
| T35 | 初态工单/占用/预约不一致有反例检测，未知语义不凭字段名判通过 |
| T36 | 两次reset一致、reopen不reset；预检读有副作用则证据作废，正式实例fresh |
| T37 | selected reset在request/argument/evidence/Candidate/replay/filter/probe/S3相等，mismatch拒绝 |
| T38 | 改起点后task ID/证据重建，不复用旧gold；相同名字但不同Release不能alias |
| T39 | 起点漂移在首次模型请求前停止；未知start_id不触发任意初始化 |
| T40 | 场景菜单删除后已密封Task用自身reset执行，不按名字动态重新选起点 |
| T41 | 同默认世界换对象与换reset分开统计；匹配实验检测目标/对象/规则混杂 |
| T42 | readonly start accessor防御性复制，无private release/protected schema全量泄漏 |
| T43 | 有限S1修补仅独立作者目录，新Release资格/发布完整；原包/cache不变 |
| T44 | 起点修补保留默认与工具规则回归，原版/新版不混进同一S2效果对照 |
| T45 | 四组起点×生成对照共享相同模型/工具/verifier/预算，预检成本不隐藏 |
| T46 | 无合法匹配起点不直接SQL造对；报告unknown/差距而非伪阳性 |
| T47 | 强下界标签无完整证据不得输出，参考/诊断长度和E1/E2不能冒充证书 |
| T48 | REPORT逐项映射R01–R10，成本/失败/未检查数可从原记录重算 |

## 5. 实际命令与报告

按实际 pyproject 执行并记录，不升级锁定依赖来避错：

```bash
uv sync --frozen --group dev
uv run ruff check src tests scripts
uv run mypy src
uv run pytest
python3 .trellis/scripts/task.py validate .trellis/tasks/09-06-s2-task-evolution
```

既有问题与新回归分开；不能改测试只为绿色。新CLI实现后使用确实存在的输入/输出替换 design 中 CONFIG/ROOT 占位符，保留完整命令和退出/测试结果。本次规划者没有在用户机器执行上述命令。

REPORT.md 与机器可读报告至少包含：

```text
implementation_commit, input_release/task/corpus/episode IDs
actual_commands, tests, changed_contracts, R01..R10 traceability
start_options_total/checked/ambiguous/rejected/unexamined
per-start declared/observed facts, identity and source evidence
start_change: none/entity_selection/reset_config
stage_counts, policy_failures, infrastructure/representation/start issues
root/operator/round counts, independent probe success and lengths
matched-start cases and confounders, shortcut diagnoses
preflight/generation/review/admission/probe/S3 costs
initialization repairs, new release qualifications, version-separated results
local_and_relocated_read_evidence
implementation_complete, live_integration_passed, evaluation_completed
effect_status, unresolved_defects, external_blockers
```

## 6. 独立审查与完成

检查者重点检查实际 reset 来源/生效/传递，防止只新增字段没接到 actor；检查配置和目标不会泄漏预先答案；检查原先已有 S3 重开和冷读被复用而非旁路；核对比较实验是否把环境版本/对象变化混算。

同时防止两端退化：不能恢复通用状态映射/全局规划/全套格式迁移，也不能只改Prompt、忽略配置有效性、删状态检查或省略算法算子/真实实验。

内部多个commit/worker可用，主会话完成集成后按Trellis归档。未满足真实验收时明确差距，不能用“未来可以”或一条成功演示代替。完整实现也不预设效果改善或严格最少步数保证。
