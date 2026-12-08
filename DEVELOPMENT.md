# Write 开发文档

本文是 Write 唯一持续维护的开发主文档，覆盖架构、改动入口、本地调试、验证和交付。面向用户的入口在 [README.md](README.md)，模型执行规则在 [SKILL.md](skills/gxp-lowcode-edit/SKILL.md)。历史报告与测量附件通过 [docs/README.md](docs/README.md) 查阅，不另起平行的开发指南。

## 架构与代码入口

服务处理已有未发布 ActionDesign 草稿：注册对话 → 建立独占会话及不可变备份 → 定位与读取 → 固定需求并规划 → 原生生成及结果绑定 → 业务复核 → 人工 SQL 审批 → 保存核对及释放。Look 是可选的只读证据来源；不需要先完成诊断或导出交接包。

`0.1.62` 同包新增独立表单配置服务：15 个工具、独立状态及签名、本机平台登录、原生属性目录转换、组件修改与逆向备份恢复、实际 HTTP 人工审批和保存回读。启动器共享固定包及解释器租约，默认编排入口保留。表单适配器不访问业务数据库。开发设计器观察证据仅确认部分读写协议，服务端并发与完整关联回读未核实时保持禁写；协议字段和当前限制见[原生协议依据](skills/gxp-form-config-edit/references/native-protocol.md)。

| 改动内容 | 主要入口 |
| --- | --- |
| MCP 工具、参数及默认值 | [mcp/server.py](mcp/server.py) |
| 表单配置实验源码（当前不随 Codex 包安装） | [mcp/form_server.py](mcp/form_server.py)、`mcp/gxp_form_editor/`、`skills/gxp-form-config-edit/` |
| 工作流与编排 | [service.py](mcp/gxp_editor/service.py)、[workflow_guidance.py](mcp/gxp_editor/workflow_guidance.py) |
| 会话、基线及并发 | [state.py](mcp/gxp_editor/state.py)、[backup.py](mcp/gxp_editor/backup.py)、[repository.py](mcp/gxp_editor/repository.py) |
| 诊断比较、恢复归因和队列交接 | [baseline_comparison.py](mcp/gxp_editor/baseline_comparison.py)、[execution_evidence.py](mcp/gxp_editor/execution_evidence.py)、[queue_protocol.py](mcp/gxp_editor/queue_protocol.py) |
| 运行快照、进程租约和对话窗口 | [runtime_package.py](mcp/gxp_editor/runtime_package.py)、[ui_launch.py](mcp/gxp_editor/ui_launch.py)、[ui_lifecycle.py](mcp/gxp_editor/ui_lifecycle.py) |
| 节点发现、上下文、值传输与守卫 | [node_discovery.py](mcp/gxp_editor/node_discovery.py)、[edit_context.py](mcp/gxp_editor/edit_context.py)、[value_transport.py](mcp/gxp_editor/value_transport.py)、[edit_guards.py](mcp/gxp_editor/edit_guards.py) |
| 操作校验及原生生成 | [operation_preflight.py](mcp/gxp_editor/operation_preflight.py)、[compiler.py](mcp/gxp_editor/compiler.py)、[native_compiler/](mcp/gxp_editor/native_compiler/bridge_core.js) |
| 场景、断言及业务复核 | [logic_review.py](mcp/gxp_editor/logic_review.py)、[logic_scenarios.py](mcp/gxp_editor/logic_scenarios.py)、[canvas_assertions.py](mcp/gxp_editor/canvas_assertions.py)、[review_response.py](mcp/gxp_editor/review_response.py) |
| C# 完整编译 | [runtime_validation.py](mcp/gxp_editor/runtime_validation.py)、[runtime_workspace.py](mcp/gxp_editor/runtime_workspace.py) |
| 审批、执行、保存后核对与恢复 | [approval.py](mcp/gxp_editor/approval.py)、[writer.py](mcp/gxp_editor/writer.py)、[post_write.py](mcp/gxp_editor/post_write.py)、[recovery.py](mcp/gxp_editor/recovery.py) |
| 技能及客户端声明 | `skills/`、`.claude/skills/`、[插件 manifest](.codex-plugin/plugin.json)、[MCP 配置](.mcp.json) |

## 修改时必须保留的契约

`0.1.88` 修正批准后刷新和单个保存入口残留的界面阻塞。显示状态由后台真实复核结果更新，批准完成、有效期刷新及批量保存按钮提示不在界面线程重复推导完整报告；单个保存准备和写前校验也在后台执行，人工确认及最终写入契约保留。异常出口复核按分组建立一次节点索引，不再为每个目标递归投影整组参数。相同 980 条规则工件的完整复核由实测 3.762 秒降至 0.813 秒，并与原已签报告逐项一致。

`0.1.89` 要求新业务规则在聊天中确认后再生成候选；审批窗口对冻结批次的业务规则只提供一个总确认框，逐条签名仍绑定每项变更，SQL 审批和未验证风险知悉保持分开。确认范围外的候选不得进入保存审批。

`0.1.87` 改善大量业务规则的人工审批：默认不选，可按动作或本次冻结批次一次确认，逐条签名仍绑定原规则与候选；禁止项不能放行，未验证风险继续独立确认。规则详情按当前选择加载，勾选仅更新按钮和计数，不重新构建整份审批内容。批量准备、复验与签名在后台执行并提供进度；最终保存仍需另行人工确认。每次确认或验证规则签名时只读取一次本机密钥，不跨操作缓存，签名格式不变。

本机使用保留的 1,198 条规则只读快照，在独立 offscreen 控件中测得首次显示 0.328 秒、整批选择 0.047 秒、末项详情切换 0.047 秒；始终只保留一页详情和两个值文本控件。这是界面读选耗时，不包含业务复核、签名或草稿保存。单条 checkbox 按内容宽度左对齐，避免默认中心点击落在文字命中区域外。

`0.1.86` 为四种原生插入操作增加 `generated_node_aliases`，按本次实际生成的唯一 `elementKey` 给 Catch、Finally、EndTry 等节点命名，保留旧 `node_alias` 仍指向首节点的语义。`insert_in_block` 可定位已有或本批生成的 Catch／Finally／Else／ElseIf 分支，在下一同层分支或匹配结束前插入；嵌套归属、别名有效期、预检和业务复核目标使用同一实际绑定。新建 Try、错误记录和 Finally 可在一个候选内完成，不能通过先保存空块取得标识。使用见[生成节点别名](skills/gxp-lowcode-edit/references/patch-schema.md#referencing-newly-generated-nodes-in-one-batch)。既有事务优先原位保留；没有精确失败证据时，不将自动事务拆分增设为整批编辑前提。

`0.1.85` 增加独立的业务规则变更确认。规划从不可变基线与真实候选生成 `business_rule_review`，默认摘要返回待确认数量，`read_plan_review(section="business_rules")` 分页读取完整前后值；需求文本、`critical` 标记和离线场景通过都不能代替同意规则。业务确认、未验证风险接受、SQL 批准分开，复用同一审批窗口，规则默认未勾选。确认绑定当前候选、规则清单和事务，在 SQL 签名及最终执行前复验；候选变化或过期后须重新确认。待确认不阻止打开审批窗口，已证实禁止的变更阻断候选。旧的未执行写入计划缺少此证据时须重新规划，已完成回执及专用恢复契约保留。

流程结束作用域及子动作中的新增或迁入抛错由原生完成判断和实际调用关系识别；不能从分组名、`async` 声明推断。末节点是否异步属于外部流程部署证据，ActionDesign 本身不能证明的上下文仍需核对；规则确认不能被描述为自动判断业务规则正确。模型在编排前的说明和确认要求见[业务复核](skills/gxp-lowcode-edit/references/business-review.md)。矩阵实例的规则清单、生产只读取证与补偿依赖记录在并列 Look 仓库的 `docs/matrix-postflow-repair-20261205.md`。

`0.1.79` 新增 `rollback_last_write(identifier, conversation_id="", transaction_id?)`，编排 MCP 共 32 个工具。按本环境精确业务动作编号或 RefId 查找最后一次已验证 Write 保存；仅已结束、非队列来源可用，跨对话来源在窗口/执行锁与 owner revision 核验后自动接手。不可变备份必须完整，当前草稿及完整关联必须匹配保存回执。独立审批窗口只需一次人工“确认并回滚草稿”，每条 SQL 仍各自 HMAC 签名、单行 CAS，并沿用写入器的提交后核验及释放。重复调用返回已有回滚状态，不重复创建事务或执行。普通编辑及 `prepare_restore` 的审批步骤保持原义。回滚仅更新草稿，不接入平台保存/发布接口；实际运行副本仍由人工发布更新。详细流程见[最后一次草稿回滚](skills/gxp-lowcode-edit/references/session-workflows.md#last-save-draft-rollback)。

`onData` 的消费方源码能证明其期望数组，不能证明外部 SDK 已将回调结果转换成直接数组；当前原生动作默认返回 `outputParams`。新增或修改该回调时，返回包装与调用方解包契约尚未核实就阻断候选，不把聊天中的自认或编译成功当成 SDK 运行证据。检查范围和证据见[事件契约](skills/gxp-lowcode-edit/references/frontend-compiler-contract.md#event-contracts-and-verification-limits)。

`0.1.78` 修正表单动作入口把业务模块 `cpm_app_id` 与平台应用标识混用的校验。表单归属按精确页面的 `inbiz_page.AppId` 核对，缺失或跨应用仍拒绝；业务模块字段保持原值。编辑指引区分 `await` 等待和后台立即返回，不把用户未提出、现有流程也不依赖的业务事务要求增设为编辑前提。此修复只涉及插件程序与指引。

`0.1.77` 的会话入口和画布规划接受 Look 的 `expected_binding`，校验项目、应用、页面及提供的动作副本指纹，并把选定项目绑定到执行工件。节点发现以 16 KiB 有界响应提供签名续页，会话状态可在本地查询。关键业务检查已证实失败则阻断，证据未决则在原审批窗口逐项确认，确认随事务和 SQL 审批签名复验。原生提交钩子和内嵌 C# 查询检查使用当前本地编译器、平台源码或程序集元数据。

`0.1.76` 支持按节点选择编辑参数，并为摘要和聚焦上下文提供绑定会话及草稿的 16 KiB 分页。明显超出范围的标量参数修改在原生编译前报告。C# 查询参数检查仅在本地源码能证明原生查询使用 `ToString()` 且表达式形状明确时阻断数组参数。审批可以先返回窗口正在启动，实际窗口回执和人工审批仍按原流程获取。可选发布回执用于与当前草稿和发布副本核对，运行场景另行验证。

`0.1.75` 扩展确定性原生参数复核：新增/改变的查询字段不可为空，排序字段不可重复且方向来自原生选项；直接静态原生枚举导出可选值并按变化范围复核；已有子动作调用按声明身份和顺序绑定参数。未修改的历史配置不扩修，元数据、真实接口/SDK 和业务场景仍需单独验证，`unverified` 不被描述为业务通过。

`0.1.74` 为模型/数据集原生条件增加源码绑定的运算符契约：目录与节点上下文返回字段类型及原生选项，规划生成前和候选复核时阻断新增/变更条件中的 `In`、`NotIn` 等不支持值，不自动替换，不检查 SQL 文本或其他条件方言，也不扩修未改的历史条件。编译桥构建回执绑定 Write 端实现；本地桥实现变化会触发现有自动重建，旧计划须重新规划。

`0.1.73` 修复可读性检查中的 UTF-8 传输和原生字符串参数误判：只对经当前前端源码指纹确认的原生生成参数按字符串字面量检查，未映射表达式仍按表达式检查，源码契约变化或检查器响应异常继续阻断。参数分类器源码纳入审批绑定。JS 与 Roslyn 检查按执行作用域区分延迟回调、集合回调和立即调用函数；中文诊断不会再受控制台代码页影响。

`0.1.72` 将已审核的子窗体按钮事件改为按事件声明、转发位置、实际参数和返回处理进行结构化源码核对。每次读取事件契约或生成绑定都会自动核对当前源码；其他组件目录、选中状态及无关 UI 改动不再因整文件哈希变化而阻断。事件真实结构变化仍须重新审核，不自动改验收指纹。原生编译桥过期继续自动重建；事件核对与原生编译器来源均参与计划及审批绑定。

`0.1.71` 对已有编排采用最小必要原则：优先原位局部修改，保留未涉及节点、分支、调用顺序和子动作；本次需求必要的关联及上下游调整应完成并说明原因，不擅自整理未请求部分，不设数量或比例限额。保留原有严格范围、原值守卫和固定需求，配置断言按需使用，增删改移足迹仅作说明。JS Babel 与 C# SDK Roslyn 检查本次变化的执行参数，长集合链、嵌套集合操作、业务分支混合聚合及大块 lambda/IIFE 阻断审批；未改历史表达式不扩修。简单 LINQ 和长文本不按长度误判。保存、状态与队列结果统一提供实际待发布动作清单。旧计划缺少当前可读性检查证据时只可查看，需重新规划后审批；源码交付与客户端安装分开。

`rename_group_input_parameter` 支持按原生参数 Key 和精确旧名称重命名已有 JS 子动作输入参数，只修改声明 `title`，保留类型、标识、次序和扩展配置；不会自动替换节点引用。`rowData ` 尾空格可在同一受控计划修复，仍需原生生成、签名/词法校验和人工审批。操作格式见[子动作输入参数改名](skills/gxp-lowcode-edit/references/patch-schema.md#rename-an-existing-child-action-input-parameter)，定向回归为 `tests.test_group_parameter_rename`。

| 主题 | 规则与详细规范 |
| --- | --- |
| 授权与范围 | 首次业务编辑显式启用，同一已授权对话和草稿继续复用；设置入口不授予编辑权限。见[技能入口](skills/gxp-lowcode-edit/SKILL.md)及[安全契约](skills/gxp-lowcode-edit/references/safety-contract.md)。 |
| 定位与旧值 | 目标来自会话备份；`guard_ref` 与完整旧值二选一，签名只代表不可变基线，批次中间值仍用完整格式。见[目标读取](skills/gxp-lowcode-edit/references/targeting-and-source.md)和[操作契约](skills/gxp-lowcode-edit/references/patch-schema.md)。 |
| 响应体积 | MCP 默认摘要，显式完整模式保留；显式 `include_context` 优先按旧语义。值分片偏移为 Unicode 码点，预算为 UTF-8 字节，默认 16 KiB、上限 64 KiB。 |
| 生成与编译 | 默认全量生成，与响应摘要独立；原生结果绑定及完整候选 C# 编译保留。见[生成模式](docs/incremental-generation.md)和[编译器契约](skills/gxp-lowcode-edit/references/frontend-compiler-contract.md)。 |
| 业务准确性 | 先从原始需求固定期望，不从候选反推或放宽。`passed` 需要完整唯一断言与观察值核对，`failed` 和 `unverified` 分开。见[业务复核及报告读取](skills/gxp-lowcode-edit/references/business-review.md)。 |
| 审批与恢复 | 普通编辑逐实际 SQL 审批；最后一次草稿回滚使用一次人工总确认，每 SQL 独立签名。验证并释放才完成保存，不代表发布或运行通过。见[会话流程](skills/gxp-lowcode-edit/references/session-workflows.md)。 |
| 证据与图谱 | 先复用有效证据，缺口按需补查。写后图谱修改需单独同意，完整案例及 CAS 合并；草稿不证明发布。见[证据复用](skills/gxp-lowcode-edit/references/evidence-and-performance.md)和[写后图谱复核](skills/gxp-lowcode-edit/references/post-write-graph-review.md)。 |

精确工具签名以当前 MCP schema 为准；修改外部参数时同步检查服务、验证器、技能参考及调用方，不能只改说明。

2026-10-29 起，规划不设操作、需求、断言或场景步骤的条数门槛；共享体积预算由 `planning_limits.py` 维护并通过入口返回。`append_to_plan_id` 合并最新计划和新增操作后，从不可变基线生成完整候选，最后只审批一次。`review_targets.py` 统一路径及新建目标的别名解析，原始要求和真实目标同时绑定在复核报告中。

规划完成原生生成及必要的 C# 编译后，同次生成的原始输出通过内存对象及内容指纹复用，不再重复生成。开启审批时按计划摘要和实际源文件指纹复用结果；引用内容变化才重新编译。最终保存比对编译器输入字节，不再启动 Git / Node 加载元件目录。Git 分支、提交及无关文档变化不使新计划失效，实际生成器和依赖变化仍阻断。修复与离线验证范围见[规划和保存修复记录](docs/planning-workflow-repair-2026-10-29.md)。

生成时的可维护性要求见[原生步骤与子动作](skills/gxp-lowcode-edit/references/readability.md)：优先使用原生条件、调用、查询和赋值；保留短路、锁和写入顺序。新增或实质改变的执行参数在同一个业务复核中检查，明确的结构复杂度违规、隐藏写入、条件搬运以及缺失或不合法的原生注释阻断审批；单纯字符长度不阻断。用户要求的 `CustomExt` 位置用 `review_spec.comment_blocks` 绑定；报告随原候选签名，不新增审批轮次。

`0.1.66` 支持 `CallAction.actionName.value` 使用同批已声明的 `@group_alias`，按 `paramName` 将实参绑定至生成的声明 key，并按声明顺序传递位置参数；创建、接线、原段替换可组成同一候选，未知别名、重名或缺少输入直接失败。仅解析原生调用选择器，不替换任意表达式；已有真实 key 调用不变。C# 失败摘要优先显示实际错误，保留完整原始诊断；第 100 项之后的错误操作索引也保持可定位。

`0.1.67` 为 `inspect_edit_context(response_detail="full", parameter_paths=...)` 增加 focused full 返回：只包含选定值、对应字段契约、父级摘要和守卫；无路径 full 保持兼容。技能要求目标、写入点、条件、调用契约和保留行为明确后进入最小候选，只为具体缺口补证；跨对话事务仍受归属保护，当前草稿内容和保存回执分开描述。验证覆盖 payload 缩减、旧 full 兼容和计划守卫解析。本轮仅交付源码和离线验证，不自动安装。

多动作审批的下拉列表允许选择所有状态的记录：待审批项进入现有审批流程，已保存或待提交项查看本地快照及状态，查看不生成审批或执行保存。选中身份使用会话 ID，同名动作显示编号及短会话标识；列表无变化或下拉展开时不清空重建。选中的计划之后生成审批内容时，仅切换到该计划对应的审批。相关离线鼠标交互和候选隔离回归见 `test_qt_approval_queue`、`test_queue_candidate_safety`。

多动作先生成后审批使用 `prepare_write_batch(queue_id, plan_ids)`：所有计划必须属于当前对话的同一队列，逐项保留完整编译与复核门禁，全部准备完成后只启动一个队列窗口。部分失败返回各计划状态，重试复用同一计划的待审批事务。UI 的批量审批固定勾选事务及其内容指纹，集中展示全部 SQL、参数和目标后由用户明确批准，每条语句仍单独签名；后到动作不会自动选中或获批。批量保存需要另一次确认，后台逐个调用原写入器，失败或未验证/未释放立即停止。相关回归覆盖准备顺序、失败重试、审批取消、签名隔离和批量保存中断。

逐条审批由明确的“批准”按钮直接签名，删除重复的审批确认弹窗；按钮吞掉鼠标双击的第二次按下，避免自动切到下一条后连续误批。保存的共享账户提示合并到最终保存确认，只弹一次。审批前的内容、归属和状态校验以及保存确认后的再次校验保留，相关回归为 `test_qt_approval` 及队列按钮交互测试。

公开工具经 `@traced_tool` 包装后会附加列表型 `timings` 和数值型 `total_elapsed_ms`，失败响应还含布尔、字典及列表。字典响应的公开返回注解使用 `dict[str, Any]`，内部仅含字符串的返回类型可以保留。回归须通过 `mcp.call_tool` 验证成功和失败响应的实际输出转换；只验证启动或工具列表无法发现返回校验错误。

`0.1.68` 修复接手与多动作队列冲突：`attach_edit_session` 可传当前对话的 `queue_id`，在源/目标队列窗口锁和同一状态事务内校验队列、归属版本、旧事务并更新成员，保留已有草稿、计划、审批和执行结果。审批窗口打开时不能迁移成员；旧版本和旧队列不能继续执行。省略队列保持单会话行为。`finish_edit_session` 可原子结束无任何计划、事务或需求检查点的空会话，返回 `completion_kind=empty_session` 和 `verified=false`，不需要取消确认、不声称保存；并发首次规划和非空工作仍受保护。其它对话占用返回明确接手提示，不再引导无权取消检查。生成规则适用于所有本次新建或修改的表达式：组合业务分支与集合筛选/聚合时先展示原生分支，各分支内保留单一用途的计算，不机械展开 LINQ 或为局部修改新增子动作；共享动作的时机修改先核对相关直接调用条件。技能入口、参考和规划工具说明同步。本轮只交付源码、技能镜像和定向验证，不自动安装或处理现有业务会话。

## 本地运行与客户端入口

仓库提供 Windows 启动脚本。在仓库根目录执行：

```powershell
.\scripts\setup.ps1
.\scripts\start_mcp.ps1
```

`setup.ps1` 在 `%LOCALAPPDATA%/GxpLowcodeEditor/.venv` 创建环境并安装 [requirements.txt](requirements.txt)；启动器用该环境运行 stdio 服务。后面的 Python 命令应使用已具备依赖的环境。编译相关开发还需要 Node、真实前端 compiler bridge，以及用于非空 C# 候选的 .NET SDK 和只读引用；就绪约束以编译器契约为准，不猜测或修改外部仓库。

[.mcp.json](.mcp.json) 声明本地启动器，[.codex-plugin/plugin.json](.codex-plugin/plugin.json) 声明 Codex 插件。仓库没有一键 Codex / Claude 安装器；准备运行环境、同步技能与更新客户端安装是三个不同步骤。源码改动不会自动更新 Codex 缓存或重启客户端。

表单配置适配器源码仍位于 `mcp/gxp_form_editor/`，但当前 Codex 包不注册表单 MCP，也不包含表单技能。只有补齐平台草稿读回、服务端并发和关联保存协议证据并经验证后，才可重新打包提供表单能力。源码中的 `runtime_package.py start --server form` 入口和 `tests.test_form_runtime` 仅服务后续实现验证。

数据库设置仅按用户明确要求通过 [database_settings.py](scripts/database_settings.py) 或本机工具处理；具体见[统一设置](skills/gxp-lowcode-edit/references/database-settings.md)。普通开发和离线验证不读取凭据、不访问业务库、不保存或发布草稿。

### 客户端安装与加载核对

2026-12-07 已按本轮卡顿回归更新并启用 `0.1.88+codex.local-20261207-review-refresh`，缓存为 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.88+codex.local-20261207-review-refresh`。最终动作包运行清单通过，新缓存实际 PowerShell 入口的 `initialize`、`ping`、32 个唯一工具注册通过，显示状态复用、单个保存后台化及分组索引修复均已安装。真实 14,796,445 字节、980 条规则的内存回放在“批准完成→刷新”用时 0.172 秒；该回放禁止 UI 调用完整业务复核、候选哈希和验签。单个保存心跳、过期、取消及实际执行入口/回滚入口的离线回归通过。旧市场包备份为 `bianpanMcpAndSkill/backups/gxp-lowcode-editor-before-0.1.88+codex.local-20261207-review-refresh-20261207-084852`。新线程及新审批窗口加载本版。

2026-12-08 按“业务规则确认与审批简化”实施计划，Codex 更新并启用 `0.1.89+codex.local-20261208-rule-consent`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.89+codex.local-20261208-rule-consent`。更新前市场包完整保存在 `bianpanMcpAndSkill/backups/gxp-lowcode-editor-before-0.1.89+codex.local-20261208-rule-consent`。源目录及安装缓存的 481 项运行清单通过；安装缓存上的单/批审批、签名、过期、历史只读、阻断和技能契约相关回归通过。业务规则审批现为冻结批次一个总勾选，确认回执仍绑定每项规则；新规则先在聊天确认，再规划候选。现有聊天连接不会热替换，新会话加载此版本。

2026-12-07 按用户确认，Codex 已更新并启用 `0.1.87+codex.local-20261207-bulk-review`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.87+codex.local-20261207-bulk-review`。最终动作包运行清单通过；从新缓存实际 PowerShell 入口完成 `initialize`、`ping`、32 个工具注册检查。安装版控件验证按动作确认 600 项、整批确认 1,200 项及切换详情后只保留 1 页、2 个值文本控件。后台审批与保存准备的 4 项定向回归通过，包含界面心跳和候选漂移阻断。更新前市场包备份为 `bianpanMcpAndSkill/backups/gxp-lowcode-editor-before-0.1.87+codex.local-20261207-bulk-review-20261207-083306`。新开 Codex 线程并重新打开审批窗口后使用新版；已有计划和审批工件继续走原复验流程。

2026-12-03 按本次重新安装要求，Codex 已更新为 `0.1.78+codex.local-20261203-accuracy`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.78+codex.local-20261203-accuracy`。最终安装包通过完整运行清单校验，包含项目窗口所需的 `text_widgets.py`；从新缓存的实际启动器分别完成编排服务 31 个工具、表单服务 15 个工具的 `initialize`、`ping` 和 `tools/list`。4 项顺序边界回归直接加载新缓存的 `critical_review.py` 后全部通过，确认互斥分支及结构结束标记不再被误判为同分支顺序通过。原市场包备份位于 `bianpanMcpAndSkill/backups/gxp-lowcode-editor-before-0.1.78+codex.local-20261203-accuracy`。新开 Codex 会话后加载新版。

2026-12-04 按用户重新安装要求，Codex 已更新为 `0.1.84+codex.local-20261204-action-only`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.84+codex.local-20261204-action-only`。新包只含 `gxp-lowcode-editor` MCP 和 `$gxp-lowcode-edit` 技能；表单 MCP、表单技能、表单启动器及旧输出/Claude副本不在新缓存中，表单源码和旧版本缓存保留。Codex 市场包更新前的完整备份位于 `output/installation-backups/gxp-lowcode-editor-action-only-20261204-161128/marketplace-plugin`。安装后从新缓存完成 `initialize`、`ping`、`tools/list`，列出 32 个动作工具；没有调用业务工具。现有 Codex 对话不会热替换，需新开对话加载动作专用版本。

2026-12-05 按本轮重新安装要求，Codex 更新到 `0.1.86+codex.local-20261205-branch-targets`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.86+codex.local-20261205-branch-targets`。动作专用包运行清单通过；从新缓存入口完成 `initialize`、`ping`、32 个唯一工具注册检查，`plan_canvas_patch` schema 含 `generated_node_aliases`。缓存版原生 Try/Catch 失败路径、Finally 与后续继续验证通过；同批 Catch 接入、嵌套分支和旧 C# 表达式保留回归通过。业务规则人工确认、签名及审批界面回归 89/89 通过。更新前备份位于 `bianpanMcpAndSkill/backups/gxp-lowcode-editor-before-0.1.86+codex.local-20261205-branch-targets-20261205-164753`。新开 Codex 线程加载新版。

2026-12-05 按用户重新安装要求，Codex 更新到 `0.1.85+codex.local-20261205-rule-consent`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.85+codex.local-20261205-rule-consent`。动作专用包通过最终运行清单校验，包含业务差异检测、同窗人工确认与签名模块，不包含表单配置能力。更新前完整备份位于 `bianpanMcpAndSkill/backups/gxp-lowcode-editor-before-0.1.85+codex.local-20261205-rule-consent-20261205-135255`。从新缓存实际启动入口完成 `initialize`、`ping` 和 32 个唯一工具注册检查，确认 `read_plan_review` 的 `business_rules` 分页及两个新增模块可用；从安装版模块通过 6 项确认门禁回归，且实际审批界面默认未勾选、确认前 SQL/保存按钮禁用。既有 Codex 对话需新开线程加载新版。

2026-11-26 按本轮修复并使用要求，Codex 已更新并启用 `0.1.75`，缓存位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.75`。完整运行清单通过；使用隔离缓存从安装版验证空查询字段、重复/非法排序、非法/缺失提示类型及提示框参数拼写被拒，合法原生参数可生成并复核，JS/C# 子动作输入按声明顺序生成，独立候选顺序篡改被拒。87 项相关回归通过，另 11 项技能契约通过；两组旧集成测试改为接受显式前端目录，以兼容受管编译缓存。未创建业务编辑会话或写入草稿。旧安装包备份及活动快照保留，已有聊天连接须在新会话加载新版。

客户端安装或更新仅在用户明确要求时执行。先完成源码、技能镜像和运行包校验，再更新指定客户端；已有依赖可用时不重复运行 `setup.ps1`。保留活动实例依赖的旧版本目录，不停止现有进程或关闭审批窗口。

2026-12-04 用户重新授权将动作专用包更新到 Codex；之后其他源码变动仍不自动授权再次安装。

Codex 使用本机已注册的 `bianpan-local` 市场，其目录为 `C:/Users/yuanchuan/Desktop/git/bianpanMcpAndSkill`。将 Git 跟踪的完整插件包同步到该市场的 `plugins/gxp-lowcode-editor`，保留原包备份，在最终包字节上校验 runtime manifest，再执行官方 CLI：

```powershell
codex plugin add gxp-lowcode-editor@bianpan-local --json
```

Claude 当前采用用户级 MCP 加技能 Junction。`%USERPROFILE%/.claude/skills/gxp-lowcode-edit` 指向本仓库 `skills/gxp-lowcode-edit`；`%USERPROFILE%/.claude.json` 的 `mcpServers.gxp-lowcode-editor` 指向本仓库启动器。沿用这一种注册方式，避免另装同名 marketplace 插件造成重复工具。需要重新注册时先备份配置，再在 PowerShell 中使用 `claude.cmd`，避免 `claude.ps1` 转发时丢失 `--`、将 `-NoProfile` 误交给 Claude 解析：

```powershell
& "$env:APPDATA/npm/claude.cmd" mcp add --scope user --transport stdio gxp-lowcode-editor -- powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:/Users/yuanchuan/Desktop/git/low_code/write/scripts/start_mcp.ps1
```

安装后分别从 Codex 新缓存及 Claude 注册的入口启动全新 stdio 客户端，核对 `initialize`、`ping`、`tools/list` 和新版工具说明。握手只证明新进程加载正常，不能代替实际工具响应转换回归或业务验证；现有聊天连接不会因此热替换，需要新开会话加载新版。

2026-10-28 经用户授权，两个客户端均已更新到 `0.1.53+codex.local-20261028-workflow-ux`：Codex 新包位于 `%USERPROFILE%/.codex/plugins/cache/bianpan-local/gxp-lowcode-editor/0.1.53+codex.local-20261028-workflow-ux`，旧 `0.1.52` 缓存保留；Claude 继续使用上述仓库入口和有效 Junction，其他 MCP 注册项保持不变。两端新进程均完成握手并列出 29 个工具，`prepare_restore` 说明包含 `completed verified save`。此次安装未重装依赖、停止活动进程或调用业务工具，也未热重载原聊天连接。具体交付证据见[操作衔接修复记录](docs/workflow-usability-repair-2026-10-28.md)。

### 运行资源与窗口生命周期

源码发布前，在所有运行文件及插件版本确定后执行 `python scripts/build_runtime_manifest.py`。manifest 按实际文件字节构建；打包或 checkout 若转换换行，必须在最终打包字节上重建。`start_mcp.ps1` 验证完整包后，将其原子复制到 `%LOCALAPPDATA%/GxpLowcodeEditor/runtime/packages/<manifest_sha256>/`，再从固定快照运行。MCP、UI 各持身份租约；不会自动删除快照。运行快照保护成功启动的实例，无法保护启动前已被删除的插件入口。

`setup.ps1` 修改共享 `.venv` 前持共同协调锁，活动租约、旧版使用该环境的进程或无法核实的使用者都会阻断原地更新。需要并行升级时应另建版本环境，不能替换仍在使用的解释器。编译器继续在实际 Node 调用前后校验来源；manifest 不替代原有来源、完整编译或人工审批。

编辑流程在当前对话内完成：规划和复核后由 `prepare_write` 直接打开审批窗口，用户审批并确认保存，工具核对结果并释放会话。取消、恢复和队列沿用各自既有入口，不要求外部终端、独立服务或常驻观察进程。MCP 内的后台线程只监测本次窗口，窗口退出后结束监测。保留完整运行包和解释器预检、真实 UI claim、窗口去重及队列 generation 守卫。工具通信异常结束时窗口可能随进程树退出；未知执行仍先核对。详见[窗口生命周期](docs/ui-lifecycle-contract.md)。

基线比较继续使用原内容、关系、SQL 及审批签名算法，诊断摘要不加入签名。重开前定向读取草稿和完整关系，显式使用 REPEATABLE READ 一致快照；缺证据返回 unknown。队列锁顺序为队列终身锁探测 → 按稳定顺序获取窗口/执行锁 → 短 SQLite 控制事务，控制事务不跨业务查询或等待。启动保留 generation/token 与 revision，子窗口取得锁后再次校验，执行 claim 仍检查成员归属和当前事务。结果匹配与事务提交归因分别持久化；`state=saved` 不能单独推出 `executed=true`。完整实现及验证范围见[故障修复交付记录](docs/editor-incident-repair-delivery-2026-10-27.md)。

### Write 动作编译器

在 Write 根目录运行以下命令。首次使用或前端生成规则有变更时执行 `build`。

```powershell
.\scripts\gxp-compiler.cmd build
.\scripts\gxp-compiler.cmd registry
.\scripts\gxp-compiler.cmd validate canvas.json
.\scripts\gxp-compiler.cmd check canvas.json --timings
.\scripts\gxp-compiler.cmd compile canvas.json -o compiled.json
.\scripts\gxp-compiler.cmd patch canvas.json operations.json -o candidate.json
```

画布 JSON 包含 `actionData` 和 `globalVariables`；包含 C# 动作组时还需要有效的 `code`。操作文件是 [Write 结构化操作](skills/gxp-lowcode-edit/references/patch-schema.md)的 JSON 数组。需要指定其他前端目录时，在子命令前加 `--frontend <目录>`。也可以用 `python scripts/gxp_compiler.py` 调用同一入口。

`compile` 输出 `js_code`、`csharp_code`、`relation_data` 和校验结果；`patch` 同时输出候选画布与差异。结果默认写到标准输出，`-o` 仅创建新文件。CLI 不运行生成的业务代码，也不保存或发布草稿。

`check` 校验画布，有后端动作时用与 Write 相同的 .NET 流程编译生成的 C#。默认读取 Write 已配置的引用 DLL，也可以用 `--references <DLL 目录>` 和 `--target-framework <目标框架>` 指定。报错含错误号、生成源码的行列和消息；`--emit-csharp <新文件.cs>` 会保留那份源码，便于定位。退出码 `0` 表示通过或没有 C#，`1` 表示 C# 编译错误，`2` 表示输入错误或检查未完成（如缺少 SDK 或引用）。

纯前端画布只校验画布，不生成源码或启动 .NET；有 C# 时，相同 SDK 和引用可复用已还原的工作区，每份候选仍会实际编译。`--timings` 显示各阶段耗时；`runtime.workspace` 的 `cache_hit: true` 表示复用了工作区。

构建需要 Node.js、已安装 npm 依赖的 GXP 前端 Git 仓库，以及装有 Write Python 依赖的解释器。构建脚本先生成单文件编译包并检查原生元件目录，再把它放到 Write 的本地缓存；每个前端仓库使用独立缓存。构建不写前端仓库、不访问业务数据库。

Write 的 `compiler_bridge: "auto"` 会优先使用本地编译包；尚未构建时读取旧的前端 `dist/action-design-compiler/bridge.js`。旧配置中的默认相对路径也按此规则处理。选择 `"managed"` 可要求只使用 Write 的编译包；自定义路径仍必须在配置的前端 Git 根目录内。使用新编译包时重新规划，已有审批仍绑定原编译输入。运行时仍需前端源码做指纹校验，并使用前端的 Babel 依赖检查生成的 JS。

### 无前后端源码的便携分发

目标电脑不需要 GXP 前端或后端仓库。源码构建电脑在两仓库和已发布的 DLL 参考目录上生成便携编译包，再把它装入不含技能文件的 Write MCP 分发包：

```powershell
python scripts/build_portable_compiler.py G:\hoyi\updateComponents\gxp2.components G:\hoyi\updateWeb\gxp2.web --references G:\hoyi\updateWeb\gxp2.web\GxP2.Web\bin\Release\net6.0\publish --reference-source-mode deployment_snapshot --target-framework net6.0 --output output\compiler-package
python scripts/build_portable_distribution.py output\compiler-package --output output\gxp-lowcode-portable-distribution.zip
```

分发包提供 Write MCP 运行文件和编译包，但没有 `SKILL.md`、前端/后端源码仓库或其源码 checkout。Look 的 `gxp-lowcode-debug` 与 `cpm-platform` 不复制进分发包；目标电脑从 Look Git 仓库直接安装。Codex 的 Look 安装器安装 `gxp-lowcode-debug`；`cpm-platform` 可用本机 skill-installer 从 `yuanchuangith/look_lowcode` 的 `vendor/cpm-cli/skills/cpm-platform` 安装。目标电脑需要 Python、Node.js 18+ 和 .NET 6 SDK/ASP.NET Core 6 targeting pack；安装 Write MCP 后，在 `configure_connection.ps1` 指定解压的 `compiler-package` 路径。

便携编译器在无源码目录时通过原生目录和画布校验。C# 候选示例可在打包参考上编译，但当前参考有程序集版本冲突，`production_compatible` 保持 false；须换成无冲突的已发布参考快照后，才可声称生产兼容。编译包与其内嵌运行实现会交付给使用者，虽不含源码仓库，仍可能被分析。

## 开发与验证流程

`0.1.64` 新增 `revise_canvas_plan`（编排工具 31 个）：以当前计划 ID 修订，按哈希整条替换操作，按 ID 更新需求/断言。完整候选证据承诺纳入计划哈希；同基线、同操作、同模式且源码/引用内容一致时复用候选，始终重跑当前验收与场景。旧计划无承诺走常规生成，漂移/篡改阻断，审批不继承。支持 `read_plan_review(section="operations")` 读取精确索引、操作哈希及有界完整记录。回归见 `test_plan_revision*`、`test_planning_reuse` 及真实原生 `test_planning_workflow`；本轮只交付源码和本地验证，不自动安装。

`0.1.63` 根据指定真实对话减少重复上下文：摘要可读取有界完整参数及可见变量，操作输入按实际分支校验以限制错误体量，旧值引用采用兼容的紧凑签名。原生生成、并发检查、完整业务复核和人工审批不变，模型及全局推理设置不变。实测统计、合成体量对照及边界见[本轮性能复核](docs/thread-performance-2026-11-06.md)；`scripts/profile_codex_thread.py` 只读取显式指定的 JSONL 并输出脱敏元数据，不从上下文体积直接推算端到端提速。

1. 先查看工作区及相关契约，明确改动涉及工具、服务、技能还是测量。保留已有用户修改。
2. 修改实际行为及其必要说明；以固定期望、来源漂移、失败阻断等可观察结果验证，避免只匹配实现或措辞的测试。
3. 只运行受影响的定向回归；失败或新证据才扩大范围。文档改动校验链接及必要的技能契约即可，不触发完整编译或业务流程。
4. 若改变工具契约或可安装行为，同步 manifest 版本、技能参考和测量限制；历史报告及原始附件保持冻结。
5. 审阅差异后本地提交。客户端安装更新按具体请求执行，和源码交付分别记录。

源码开发默认交付仓库源码、技能镜像和离线验证，不自动更新客户端安装、重启 MCP 或操作现有业务草稿。用户另行要求安装后，单独记录安装入口、版本和加载验证；不能把源码验证写成客户端已经生效。2026-10-28 后续授权安装状态见上文“客户端安装与加载核对”。

本轮操作衔接修复继续采用上述对话业务流程：新建空操作会话仅在原子确认没有任何计划或事务时释放，已有工作保留；已完成保存的备份恢复先核对当前草稿及完整关系与保存回执，再原子检查占用和后续保存记录，创建新的人工审批。窗口只在明确释放后报告结束，耗时处理不阻塞界面心跳。队列仅隔离可证明未执行的失效候选，身份或执行不明仍阻断。工具指引携带实际入口及对话参数，失败信封统一，报告完整行也遵守显式字节预算。Git、Node 和 dotnet 探测子进程隐藏控制台，来源及编译检查保留。实现及验证范围见[操作衔接修复记录](docs/workflow-usability-repair-2026-10-28.md)。

保存时黑窗闪烁的回归来自 `1031850` 新增的保存前 `CompilerBridge(config).compiler_binding()` 复核：点击保存增加了 Git / Node 调用，却遗漏隐藏控制台参数。本轮提交 `0e8c6a2` 为这些后台调用及 SDK 探测补齐 `CREATE_NO_WINDOW`，保留来源漂移拒绝和完整编译检查；不能通过删除复核来消除闪烁。

文档或技能改动的最小检查：

```powershell
python scripts/sync_skills.py --check
python -m unittest discover -s tests -p test_skill_contract.py -v
git diff --check
```

代码改动按以下范围选择测试模块，以 `python -m unittest tests.<模块名> -v` 运行；需要原生环境的测试按自身前置条件执行，跳过不等于通过。

| 修改范围 | 相关测试模块 |
| --- | --- |
| 上下文、签名与响应分片 | `test_payload_reduction`、`test_context_service`、`test_operation_preflight` |
| 节点发现与完整性 | `test_node_discovery`、`test_edit_context` |
| 需求、场景与报告 | `test_business_review_service`、`test_business_accuracy_corpus`、`test_scenario_oracle`、`test_review_response` |
| 生成、绑定与就绪复用 | `test_codegen_consistency`、`test_generation_modes`、`test_service_optimization`、`test_service_readiness` |
| 执行与恢复 | `test_writer`、`test_transaction`、`test_session_release`、`test_recovery_service` |
| 空操作收尾、旧会话窗口与队列隔离 | `test_workflow_session_completion`、`test_abort_session_responsiveness`、`test_queue_candidate_safety` |

## 技能镜像维护

### 来源绑定与有限补查

新编译器实例先取得本请求的 Git 来源和 Node 身份，再完整读取来源字节后消费 registry 缓存；有效热命中只扫描一次，真实 Node 调用仍保留调用前后校验。来源信息只在 registry 接纳成功后提交，已有实例不能重新绑定；不使用跨请求的新鲜度缓存。Git root/HEAD/branch 合并为一次调用，status/diff 原始字节和工作区绑定哈希不变。

`evidence_gaps`、`fallback` 仅添加到公开传输响应，不写入业务复核工件、签名或审批绑定。失败/未验证摘要给出精确报告读取建议，`failed` 仍阻断，`unverified` 仍保留现有人工复核路径。跨工具补查由技能执行同问题累计3次/30秒的固定只读退路，不能放松完整旧值、来源、编译或审批检查；详见[有限补查](skills/gxp-lowcode-edit/references/diagnostic-fallback.md)。

只编辑 `skills/`；`.claude/skills/` 是受跟踪镜像。编辑后执行：

```powershell
python scripts/sync_skills.py
python scripts/sync_skills.py --check
```

同步器只处理 Git 跟踪的源文件。新增源文件先暂存，再同步并暂存对应镜像后检查。联接或硬链接已指向源文件时不重写；不会删除文件或覆盖冲突的未跟踪用户文件。删除源文件时，单独核对并移除过期镜像。检查模式比较受跟踪文件集合及逐字节内容。

## 离线测量与准确性评估

下列命令使用本地或合成输入，不执行业务 SQL、草稿保存或发布；输出写入忽略跟踪的 `output/`。保存工件和基线可能含完整设计证据，不粘贴到性能日志或模型响应。

```powershell
python scripts/benchmark_payload_reduction.py --output output/payload.json
python scripts/profile_generation.py --before before.json --after after.json --output output/profile.json
python scripts/profile_generation.py --artifact saved-approval.json --baseline baseline.json --output output/profile.json
```

`profile_generation.py` 接收原始 `{actionData, globalVariables}` 或含 `data` / `data_json` 的设计。含 `js_code` / `csharp_code` 时比较代码对齐。工件模式可用 `--state-db path/to/editor.sqlite3` 只读查基线，Windows 默认现有 `%LOCALAPPDATA%/GxpLowcodeEditor/state/editor.sqlite3`；不初始化或迁移该库。为复现方便，优先显式提供脱敏基线文件。

显式 `--frontend path/to/frontend` 才启用真实原生编译；`--bridge` 默认该仓库下的 `dist/action-design-compiler/bridge.js`，原始画布还需 `--action-code`。原生探针在内存做同参数修改，需含参数化的 SelectData、QueryData、SetVariable 或 SetVariableValue 节点；每个 Node 进程超时 25 秒。`--repeats` 为 1–3 次模型执行，默认 3 次，包含独立分析采样；不执行生成的业务代码。

```powershell
python scripts/benchmark_edit_pipeline.py --frontend path/to/frontend --output output/pipeline.json
python scripts/evaluate_business_accuracy.py --frontend path/to/frontend --native --output output/accuracy.json
python scripts/benchmark_service_pairs.py --baseline path/to/baseline-worktree --frontend path/to/frontend --rounds 5 --sizes 6 1000 --output output/service-pairs.json
```

`benchmark_edit_pipeline.py` 使用六组合成画布，覆盖冷 / 热生成、独立复验及错批修复；可选 `--csharp` 只用 net9.0 合成类和零应用引用，不代表生产兼容或审批证据。真实服务中独立 Node 和 C# 校验仍串行；实验门槛未全部满足时不合入并行。

测量须固定基线、同机交替、每场景至少五轮，冷 / 热分开，核对完整候选及审批绑定哈希。报告中位数和范围；误绿、误阻与未验证分别统计。`timings` 的嵌套阶段不可直接相加，字节减少不能推出模型端到端提速。日志、缓存和计时边界见[批次修复与性能](skills/gxp-lowcode-edit/references/batch-repair-and-performance.md)。

既有结果见[优化交付报告](docs/look-write-optimization-delivery-2026-10-26.md)及其冻结附件；2026-10-28 的检索完整性、异常入口、结构化输入、解析复用和执行覆盖修复见[本轮记录](docs/speed-accuracy-repairs-2026-10-28.md)。报告列出的未测范围和回退样本必须随结论保留。

## 文档维护约定

- 开发架构、命令、验证和交付流程只在本文维护；`README.md` 保留产品入口，`scripts/README.md` 仅导航到本文。
- 技能的授权、操作和证据规范维护在 `SKILL.md` 与 `references/`，本文只保留必要摘要和链接，避免出现两套规则。
- `docs/README.md` 负责专题及历史资料导航。历史评估、计划和 JSON 附件保留原路径，不用新结论覆盖旧测量，也不继续作为主开发流程更新。
