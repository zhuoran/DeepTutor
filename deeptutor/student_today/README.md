# student_today —— 学生「学习任务」入口

本模块将离线学习台账（study_ledger）的当前学生任务接入 DeepTutor。只读列表之外，工程样板支持打开、提交一道数值题并回看。当前所有任务均来自 `engineering_simulation` 模拟台账，`release_ready` 恒为 `false`，页面明确标注"内部模拟记录"。

## 环境变量（三个，全部必配）

| 变量 | 指向 | 说明 |
| --- | --- | --- |
| `STUDENT_TODAY_LEDGER_DB` | study_ledger 的 sqlite 路径 | 只读打开（`mode=ro`）；缺失/损坏/校验失败 → 503 |
| `STUDENT_TODAY_BINDING_CONFIG` | 绑定配置 JSON 路径 | 平台 user_id ↔ 台账 student_id；严格校验 |
| `STUDENT_TODAY_REGISTRY` | 内容注册表 JSON 路径 | assignment_ref+task_digest → 包位置与 manifest SHA |

缺配置的 503 为 **fail-closed 且按需触发**：仅当某份配置真正进入读取阶段才返回 503；绑定合法但确实不含当前账号时返回 `unbound`（不是 503）。

## 绑定配置最小格式（双向唯一；工程ID示例）

```json
{"schema_version": 1, "bindings": [{"user_id": "u_eng001", "student_id": "stu_sim_A"}]}
```

重复 user_id / 重复 student_id / 重复 JSON 键 / 未知字段 / 空值 → 一律 503，不回退 unbound。

## 注册表最小格式

```json
{"schema_version": 1, "entries": [{"assignment_ref": "asg__1", "task_digest": "<64位hex>", "package_root": "/abs/path/pkg", "package_manifest_sha256": "<64位hex>"}]}
```

注意：台账事件里的 `definition.source_digest` 是**源草案报告 SHA**，与包 `manifest.json` 的 SHA 是两个字段，不可混用；绑定只认 task_digest ↔ package_manifest_sha256。

## 权限与可见性

- 路由 `GET /api/student-today/tasks` 走平台真实认证（manifest `auth: learning`，映射到 **chat 面**）。身份唯一来源是 JWT → CurrentUser；**请求参数里的 student_id/account_id 一律无效**。
- 认证未启用（开发模式 local-admin）→ 403；已认证但绑定表无此账号 → `state: unbound`。
- 每次请求重读绑定/注册表/manifest；撤回或版本漂移即时生效（不缓存批准结论）。

## 学习任务列表

- 非终态任务：`issued / in_progress / awaiting_check / needs_support / paused`；**draft 不显示**；`paused` 可见但标注"暂不可开始"。
- 每条带：**任务序号**（学生视角展示序号，不展示台账任务ID或版本号）、状态、**作答次数与教练跟进次数**（尚无 AI 求助入口）、逐条 `content_state`。**不含**题干、答案、教师字段、文件路径、其他学生数据。
- 内容门：注册表未登记 / manifest SHA 不符 / content_check 有 errors或gaps / learning_content_refs 任一未获批 `learning` 用途 → 该条显示**"待备课"**。当前真实备审包全部未批准，属预期正确行为。
- 符合工程作答条件的行提供开始；已有记录的行提供回看。学习任务页注明**暂未按日期筛选**（台账现无调度日期字段）。

## 工程样板作答

- 内容注册项需显式配置 `engineering_fixture: true`。一个活动任务仅关联一道小数题，题面和标准答案均来自已校验的同一包快照。教师字段不下发。
- `POST /api/student-today/items` 返回最小题面与内容摘要。提交用同一任务、题版本和内容摘要，作答字段是最多32字符的十进制数字文本。
- `POST /api/student-today/submit` 用 `Decimal` 判分，在同一个 SQLite 事务写状态、事件和原始作答。相同任务中复用提交编号及完全相同的作答返回原记录，编号相同而内容不同返回409。隔离附件中的历史记录可读取；没有原答的旧记录返回空值。
- `GET /api/student-today/review` 按同一个登录学生读取作答。隔离部署把 `STUDENT_TODAY_LEDGER_DB` 指向专用可写台账，进程用户需能写其父目录，以创建 SQLite 日志。绑定和内容挂载只读。旧容器的只读台账可以继续供列表使用。

## 工程模拟与边界

- 台账 `mode=engineering_simulation`；工程夹具包（测试批准链）仅存在于测试临时目录，不入教学数据。
- 内容检查与读取共用**同一份按清单哈希锁定的临时快照**：每次请求将包复制为临时快照，manifest 校验（含 files 哈希）与 content_check 均在该快照上进行——读取期间原包被替换/撤回不会导致"校验过了但读到的已是新内容"。现阶段为**每次复制小包**的做法；大包/生产容量**未验证**，规模化前需改为共享快照或按哈希缓存。
- 台账读取为单库全量重放（见 ledger_core 注释）；记录量增大后再加持久投影。
- 真实学生启用前提 = P01–P06 全过（见 00_项目管理/2026-11-21_生产上线准备验收标准_v1.md），当前均 pending。
