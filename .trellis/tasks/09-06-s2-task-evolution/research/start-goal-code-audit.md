# 初始场景与任务联合设计：源码审查记录

日期：2026-09-06。固定代码：`ad3d993f30ec588507616216f06fe47fb64371c6`，分支 `s3-sft-trajectories`。本记录提供规划依据，不是任务/环境已通过的新实验。

## 1. 已证实事实

| 编号 | 文件/符号 | 静态事实 | 对计划的直接含义 |
|---|---|---|---|
| C01 | scripts/run_s2_task_campaign.py::_run_attempt | 调用sample_task_draft不传reset_start | 批处理沿默认路径；补显式选择/传递，不重建下游 |
| C02 | task_proposal.py::sample_task_draft | 已接收reset_start并调用actor.reset；evidence保存它 | 复用现有参数；固定请求与调用参数必须一致 |
| C03 | task_candidate.py::CandidateTask/to_document/candidate_id | reset_start已在序列化身份内 | 换起点已经应改变task身份，无需另造身份系统 |
| C04 | task_candidate.py::materialize_candidate | 用evidence.reset_start重放，比较reset/initial/after | 保留；新起点必须新见证，不能套旧gold |
| C05 | task_admission.py::_filter_attempt | fresh reset(candidate.reset_start)，核对初态；另有来源检查 | 复用同payload；防与S3来源口径不同 |
| C06 | episode_runtime_v2.py::run_task_episode | 用candidate.reset_start初始化，重开时不reset | 不需新增S3场景选择器；冻结任务自足 |
| C07 | physical_runtime.py::ActorProxy.reset | 非null按start schema；返回按reset schema校验 | null不是{}；格式正确不证明业务参数生效 |
| C08 | preparation_v3.py::OpenPreparedReleaseV3 | 内部_release含schemas；公开只暴露reset_observation_schema等 | 若需读取start schema，加小的Host-only访问器 |
| C09 | release_v3.py::ValidatedReleaseV3/publish_release_v3_internal | 有root/descriptor/start_schema；actor复制进已绑定包 | 用已验证root/actor_project查来源，禁止改发布包 |
| C10 | diagnostic_scenarios.py::DiagnosticScenario | reset字段是初始化输入，steps为环境诊断 | 提取reset不提取任务；步骤不作S2见证 |
| C11 | environment_conformance_v3.py::_qualification_evidence | report.reset只含evidence_ref/reset_observation/initial_state | 不能把投影当reset配置或反向还原输入 |
| C12 | environment_conformance_v3.py::_run_diagnostic_suite | 双实例执行和重放比较；修改后重开检查 | 用环境证据，不重复造新环境运行时 |
| C13 | environment_semantic_qualification.py | 独立语义审查Need/ToolSpecs/Host证据；缺证据不满足 | 复用有引用审查方式，不把schema当完整业务证明 |
| C14 | task_goal.py / public_agent.py | 现有事件匹配与固定默认prompt边界仍在 | 保留小范围路线修复和效率策略接入，不只改起点 |

## 2. 实际未知而非缺陷结论

没有读取用户本机20个原生Release、69个包或552个原始Episode。不能声称每个reset都支持多场景，也不能声称所有默认起点过于接近完成。

不知道现有发布包中的诊断reset有多少互不相同、有多少只是null；这些必须在真实盘点中统计。接口支持object不等于实际作者实现多个regime。

不知道各环境的业务状态机是否存在完备可分析模型。当前ToolSpec的schema/description与有限诊断不构成全动作效果覆盖，因此不能给全环境严格最少步数承诺。

## 3. 本次纠正的设计假设

- 不再说“Task尚未绑定起点”：链路已有，主要是选择端和供给/生效检查问题。
- 不再把两个reset结果一致当成场景正确：忽略配置也可能稳定。
- 不把qualification report.reset当成原初始化参数。
- 不把同世界选不同早期对象当成真正修改reset，避免错误归因。
- 不因配置JSON不同就算新难度；要看到与目标相关的业务差异。
- 不把预检查询带入求解会话，防止发现任务的答案提前已知。
- 不只排除所有不支持起点：证实小范围初始化缺陷时走有限S1修补与新发布；若需新业务系统则明确范围外。
- 不混算原版/修补版环境结果；同一对照必须固定工具与规则版本。
- 不把任何效率探测/单次删步结果称为全局下界；本次仍是受控场景及经验性工作量评估。

## 4. 所有权与改动面

S1 author拥有合法初始化；Framework读取验证过的场景输入并作资格检查；S2选择并冻结起点—目标；S3只按冻结payload执行。reset内部原子写库合法，S2外部写库构造隐形起点非法。

本次只更新现有Trellis任务和导航，不修改产品运行规范、代码、Release、缓存或active-task指针。后续授权实现按PRD完成必要契约同步及真实验收。
