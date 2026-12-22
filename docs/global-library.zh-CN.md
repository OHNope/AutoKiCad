# 全局器件库设计

[English](global-library.md)

全局器件库是五条流程共享的器件知识与资源存储，位于 `~/.kicad-auto/library`（可由
`KICAD_AUTO_GLOBAL_LIBRARY_ROOT` 覆盖根目录；`KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` 指向另一份配置，缺省用
`kicad_auto_mcp` 包内的 `resources/global-library.json`）。实现是 `kicad_auto_mcp.sch.global_library`。
它同时承担两件事：保存不可变的原始资料和派生资源，以及积累可跨项目复用的器件语义。

## 归属边界

全局库拥有资源实体，项目只拥有引用。

- 原始 PDF、per-page text/PNG、embedded image、结构化 extraction、symbol/footprint 快照、
  binding、evidence artifact 都存放在全局库。
- `.kicad-auto/` 是本机状态，永不提交（`create_git_checkpoint` 会把 `.kicad-auto/` 写进仓库的
  `info/exclude`）。其中 `.kicad-auto/sources/`、`.kicad-auto/library_refs/` 只保留 manifest、
  轻量 metadata 和指向全局不可变资源的软链接，不持有第二份 payload；例外是明确标记
  `visibility=project_private` 的用户提供资料，它们以真实文件留在 `.kicad-auto/sources/private/`，
  不得进入全局库，也不会被提交或导出。
- 项目对外公开的只有 `sources/`：平铺一层的真实文件（不得是软链接），每个带公开下载 URL
  （`original_url` 为 http/https）的 source 一份。由 `export_project_sources` 单向导出，
  物化 source 时也会自动导出该条；手动放进 `sources/` 的文件只报告为 `unmanaged`，不会被导入、
  覆盖或删除。用户上传（`local_ingest`、`project_private`）没有公开 URL，永不导出。
  旧的 `datasheets/` 软链接视图已废弃且不再自动迁移；仍带该目录的项目需手动删除它，并把
  `datasheets/extracted/` 移到 `.kicad-auto/datasheets/extracted/`。
- 全局库是本机唯一的 symbol/footprint 全局存储。不改 KiCad 自己的全局 `fp-lib-table`/`sym-lib-table`
  （那是用户的 KiCad 配置），库表只在项目里改；也不在别处另存原件（如 `~/Documents/<name>/`），
  全局库里按内容寻址的快照就是那份拷贝，用户提供的文件以 `ingest-private` 记录作为可追溯原件。
  发布没有项目库表引用的外部库时，用一个只含库表的临时目录作 `project_path` 调用
  `resolve_footprints_batch`，发布完即删。做法见
  [sources-footprints.md](../skills/sch-generation/references/sources-footprints.md)。
- 只有在 `sch-generation` 未安装的独立部署下，`datasheet_extract_cache` 才退化为项目本地写入；
  这是兼容出口，不是正常路径。

## 存储布局

```
~/.kicad-auto/library/
  manifest.json          # 全库索引：sources / extractions / pdf_assets / symbols /
                         # footprints / bindings / semantic_profiles / artifacts
                         # / component_preferences（单个摘要）
  blobs/sha256/<ab>/<sha256><ext>    # 内容寻址的不可变 payload
  assets/pdf/<sha256>/               # per-page text、page PNG、embedded image、pdfinfo
  records/<collection>/<id>.json     # 每类资源的结构化记录
  records/component_preferences/global.json   # 全局元器件偏好表（单文档，不按 id 分文件）
  components/<MPN>/                  # 按 exact MPN 的可浏览视图（硬链接，非副本）
    sources/ datasheet-extractions/ kicad/ evidence/ semantics/
  imports/<generation_id>/           # 按 generation 分组的 artifact 直达视图
  vendors/                           # 厂商缓存：jlcpcb 零件检索（24 h）、easyeda 封装（永久）；非证据
```

`components/<MPN>/` 是给人和 agent 直接浏览用的视图，由 `_build_component_directory` 从 manifest
重建，内容全部是硬链接。不要向它直接写入。

## 资源类别

| 类别 | 记录位置 | 写入入口 |
| --- | --- | --- |
| source（datasheet/app note/reference design） | `records/sources/` | `publish_source_directory` |
| PDF 派生资产 | `records/pdf_assets/` + `assets/pdf/` | `cache_pdf_assets` |
| 结构化 extraction | manifest `extractions` | `publish_extraction_data` / `publish_extraction` |
| symbol / footprint 快照 | `records/symbols/`、`records/footprints/` | `publish_kicad_resource` |
| symbol-footprint binding | `records/bindings/` | `publish_kicad_binding`；退役 `retire_kicad_binding` |
| evidence artifact | manifest `artifacts` | `publish_artifact` |
| semantic profile | `records/semantic_profiles/` | 由上述写入自动重建 |
| 厂商贴片修正（JLCPCB 等） | `records/assembly_placement/` | `publish_assembly_placement`（由 `fit_jlcpcb_placement` 写入） |
| 元器件偏好表（全局层） | `records/component_preferences/global.json` | `publish_component_preferences`（由 `record_component_preferences` 写入） |

`component_semantic_profile.v1` 是派生索引，不是权威内容：它汇总某个 exact MPN 有哪些 source、
extraction、symbol、footprint 和 binding，供解析器一次拿到全部入口。它不保存设计意图；
`preferred_in` 只是反向索引，列出当前选中该 MPN 的全局偏好 id，意图本身在偏好表里。

## source cache 与器件 binding 身份

每条 `records/sources/*.json` 和 manifest source record 都必须显式带：

- `cache_key`：由 exact MPN、source kind 和 revision 生成的稳定 lookup key；内容 hash 保存在同一条记录的 `sha256`，不混入 lookup key。
- `cache_status`：`hit`、`miss`、`stale`、`invalid` 或 `unknown`。全局 blob 存在且重新计算的 hash 与记录一致时才是 `hit`；缺 blob、hash 不一致或身份字段缺失都不能当作干净命中。
- `mpn`、`kind`、`local_path` 和 `sha256`：这些字段构成 source registry 可直接消费的最小闭包。

`source_acquisition_preflight`、source materialization 和 review packet 必须传播同一组字段。agent 不需要根据
source ID 再去全局库搜索；`cache_status` 为 `stale`/`invalid` 时必须重新获取或阻断。

symbol/footprint 语义证据不再以三个独立数组表达“可能相关的资源”。每个 exact 器件 binding 都必须同时记录
`exact_mpn`、`symbol_lib_id`、`footprint_lib_id`、`binding_key` 和两份资源 hash。`binding_key` 是这组三元组的
确定性身份；MPN、symbol 或 footprint 任一变化都会生成不同 binding 或使旧 receipt/resource fingerprint 失效。
component semantic profile 和项目 reference 只汇总这类原子 binding evidence，不能把旧的独立 symbol/footprint
记录重新拼成新的器件证据。binding 记录只有一种形状：`exact_mpn`、`binding_key`、`component_binding`、两份资源
hash、`status` 和 `history` 都是必填字段，读取方不做缺字段回退；不存在旧的 `mpn` 字段。

全局库只收真实制造商料号。测试焊盘、SolderJumper、安装孔、Fiducial、NetTie 这类板上特征没有 MPN，
`generic-*` 之类占位名也不是 MPN：它们以 `exact_mpn=null` 绑定 footprint，`publish_kicad_resource` /
`publish_kicad_binding` 和 receipt 创建对它们一律报 `not_an_exact_mpn`。写入原理图时 receipt 的 `exact_mpn`
必须与写入请求的 `exact_mpn` 或 MPN 字段完全相等，Value 永远不被当作 MPN。

## binding 退役与取代

binding 一旦发布就可能已被项目 receipt、`footprint_assignment.json` 或 review bundle 引用，而且「它为什么错」
本身就是证据，所以 binding 从不删除，只退役：一次只退役一条，必须带
reason 和 actor，记录保留可追溯，可显式撤回。

- **退役**：binding id 从 component 的 `bindings`（活动列表）移到 `retired_bindings`。记录本身保留全部内容，
  增加存储自有字段 `status=retired`、`retired_at`、`retired_by`、`retired_reason`、`superseded_by`，事件
  追加到记录内的 `history`。所有读活动列表的路径因此自动排除它，包括 `global_hit`、trusted binding fast path、
  semantic profile、`components/<MPN>/` 视图和项目 reference，不需要每个读取方各自认识「退役」。
- **取代**：`superseded_by` 必须指向同一 exact MPN 的另一条活动 binding。它只是审计链接，不自动改写任何
  项目；解析器在诊断里报告后继的 footprint lib_id，供调用方用 `candidate_lib_ids` 重新解析。
- **资源退役**：`--retire-footprint` / `--retire-symbol` 额外把该 lib_id 对**这个 exact MPN** 整体禁用（任何
  搭配都不行），记入 component 的 `retired_resources`，资源从该 MPN 的活动列表摘除。作用域按 MPN 而不是
  按文件：同一个 footprint 对另一颗器件可能是对的。镜像引脚编号这类「资源本身对这颗器件是错的」应使用
  资源退役；只退 binding 时，同一 footprint 换一个 symbol 仍会被解析器接受。仍有其他活动 binding 使用该
  lib_id 时拒绝执行。
- **不复活**：binding id 由 (MPN, symbol lib_id, footprint lib_id) 确定，普通的重新发布会覆盖记录。因此
  `publish_kicad_binding` 和 `publish_kicad_resource` 遇到已退役的 binding 或资源时抛
  `global_binding_retired`；索引扫描把退役 footprint 作为硬过滤（`rejected_by.retired_global_binding`，
  诊断中带 `retired_global_bindings`）；对退役三元组创建 receipt 失败，退役前签发的 receipt 在消费时以
  `binding_retired` 拒绝。
- **撤回**：`reinstate` 恢复 binding 及随它一起退役的资源，并在 `history` 追加 `reinstated` 事件。资源若是被
  另一条 binding 一并退役的，必须先撤回那一条。

`components/<MPN>/kicad/retired/` 保存退役 binding 记录和退役资源快照，与活动的 `kicad/bindings/`、
`kicad/footprints/` 分开；semantic profile 的 `retired_bindings` / `retired_resources` 汇总同样内容。

## 来源追溯与按来源排除

每条 symbol/footprint 资源记录 `origin_path`（最近一次发布它的文件），extraction 记录发布它的项目
extraction cache 目录，source 记录 `origin_metadata_path`（经 `.incoming` 临时目录发布的 source 不指向任何
项目，报告为未知）。`list-resources --mpn` 把一个 exact MPN 的全部资源连同 `origin_path`、
`origin_exists`、`published_at`/`updated_at` 和 active/retired 状态列出来；被放弃的 run 留下的资源表现为
`origin_exists=false` 的 active 条目。

这类资源不一定错，所以不默认退役。单次 run 用 `resolve_footprints_batch` 行的
`intent.exclude_global_origin_prefixes` 排除某些目录发布的资源：symbol 或 footprint 资源的 `origin_path`
落在其下（按完整路径分量比较，`/a/SP4Cam` 不匹配 `/a/SP4Cam-old`）的 binding 不作为 `global_hit`，
该行转入索引扫描。全机生效的排除写在 global-library 配置的 `exclude_origin_prefixes`。两者都只影响查找，
不改动 manifest；资源本身错误时才走下面的退役。

## datasheet 资源回退链

`resolve_datasheet_resources` 返回固定顺序的回退链，消费方按序降级，不跳级：

1. `structured_extraction` — `datasheets` skill 抽取的结构化 JSON
2. `cached_page_text` — `assets/pdf/<sha>/pages/text/page-NNNN.txt`
3. `cached_page_image` — `assets/pdf/<sha>/pages/images/page-NNNN.png`
4. `original_pdf` — 原始 PDF

结构化 JSON 缺失或过期不代表资料缺失。原始 PDF 和 per-page 派生资产永久保留，因此 extraction schema
升级导致的整份作废只会让读取变慢，不会让证据消失。

## 设计规则在仓库里

一颗芯片或一种接口周边需要什么，不存在全局库里，而是作为规则文件随 kicad-auto 发布
（`kicad_auto_mcp/resources/rules/*.json`）：规则和读它的程序必须同时换版本，历史由 Git 保存。规则用
`sha256`、页码和原文引用文档，PDF 和逐页文本仍在全局库。格式和命令见
[design-rule-files.md](../skills/datasheets/references/design-rule-files.md)。

## 元器件偏好表

### 解决的问题

选型时有两类输入长期没有落盘：用户在 prompt 里说的「LDO 用 TLV75533」「别用 AMS1117」，以及组织层面
的默认（JLCPCB 基础库的 0402 被动件）。`project_spec.locks` 和 `footprint_policy.v1` 的
`user_locked` / `organization_locked` 早就定义了这两级优先级，但没有任何存储支撑它们：前者只活在一次
generation 的 staging 里，后者曾是 JLCPCB 下单工具里写死的一张被动件表。偏好表给这两级补上
持久化存储，两级同一 schema（`component_preferences.v1`）。

| 层 | 位置 | 内容 |
| --- | --- | --- |
| 项目 | `<project>/component-preferences.json`，项目根目录，随仓库提交 | 本项目 prompt 里的偏好（`user_request`）与过程中用户确认的选择（`user_confirmed`） |
| 全局 | `records/component_preferences/global.json` | 对本机所有项目生效的偏好，含 `organization_default` 种子 |

优先级：当次 prompt（落盘后即项目表里 `source=user_request` 的项）> 项目表 > 全局表 > AI 自由选择。
层级先于一切：项目表的 `prefer` 压过全局表的 `must`，被压的全局项在结果的 `overrides` 里列出。

### 设计取舍

- **项目表放根目录、随仓库提交，不放 `.kicad-auto/`。** 偏好是这块板子设计决策的一部分，和
  `pcb-assembly-order.json` 同级同款；`.kicad-auto/` 是本机状态，永不提交，放那里换台机器就丢了。
- **AI 自己的选型结果不进表。** 表只收 `user_request`（必须引用用户原话）、`user_confirmed` 和
  `organization_default`。AI 的选择留在 generation bundle；否则表会用 AI 的猜测自我强化，下一次选型
  把上一次的猜测当成用户意愿。
- **全局写入必须 `user_confirmed=true`。** 全局偏好影响本机所有项目，一次误写会悄悄污染之后每个设计；
  从项目表提升到全局（`promote`）永远是另一次显式询问。`id` 由内容派生，提升后两张表里同一条偏好的
  `id` 相同，来源链不需要另存字段。
- **同层同具体度、parts 不一致时报 `conflict`，不自动二选一。** 静默选一个
  就是把矛盾变成污染。record 时若新的 `must`/`prefer` 与同表同 category 的另一条 `must`/`prefer` 的
  match+tags 完全相同，必须显式 `replace`，从源头减少冲突。`avoid` 不参与这条：同一作用域的多条 avoid
  只是累加。
- **avoid 约束本层及更低层。** 项目表 prefer 的器件不会被全局 avoid 过滤，被压的 avoid 进 `overrides`；
  同层的 avoid 与 prefer 指向同一器件时 avoid 胜。
- **被动件的额定值不声明即不满足。** need 要求 `voltage_min_v` / `tolerance_max_pct` 而 entry 没声明，
  就不命中：未证明的额定值不能当作满足。电阻带电压要求时因此不命中种子。
- **格式只记意愿本身，不记账。** 一条 entry 只有 `id`、`level`（must/prefer/avoid）、`category`、
  `match`、`tags`、`parts`、`source`、`statement`、可选 `reason`，空字段不落盘。不设 status、退役、
  history、使用计数、actor/时间戳：项目表随 git 提交，git log 就是历史，删除就是真删；全局表靠
  `seed_version` 保证删掉的种子不被写回。偏好表是用户意愿，没有复核回路。代价是全局表的删除不留审计痕迹；全局写入本来就要用户确认，
  可以接受。
- **`id` 由存储层派生。** 由 level、category、match、tags 与 parts 身份计算，调用方给的值丢弃；加载时
  `id` 与内容不符即 fail-closed（`invalid_preference_table`），不做修复。
- **写入用被替换文件的快照守卫。** `expected_snapshot_ref` 接受完整 `sha256:` 摘要或 MCP 响应里的短
  `snapshot_ref`（`snapshot:<hex>`，前缀匹配）；首次创建传 null；不一致返回 `stale_snapshot`。

`must`/`prefer` 条目引用的每个 MPN 通过 `_link_component(..., "preferred_in", id)` 挂到 component
记录上，条目删除后链接随下一次发布摘除；manifest 的 `component_preferences` 只放摘要（entry 数、
在用 category、`seed_version`、`published_at`、`record_path`、`sha256`）。

### 种子

全局表首次被 `resolve_component_preferences` 或 `plan_jlcpcb_order` 读取时，若表不存在或没有
`seed_version`，写入 `organization_default` 种子：7 条 JLCPCB 基础库被动件
（100nF/1nF/1uF 0402、10uF 0603、10k/2.2k/100k 0402），每条只带 `vendor_parts.jlcpcb`，不臆造 MPN。
写入幂等：已存在的种子 id 跳过，用户已有同 match+tags 的 must/prefer 也跳过（用户的优先），然后记
`seed_version`。用户删掉的种子不会被重新写回。JLCPCB 下单规划的被动件只经偏好表解析，没有写死的
运行时真相：`plan_jlcpcb_order` 中这类行的 `source` 是 `preference:project` 或 `preference:global`。

### 与设计规则的关系

设计规则是芯片知识：「这颗芯片需要什么」，来源是 datasheet 证据。偏好表是用户意愿：「这类需求我想用
哪颗」。两者互不替代：偏好表选中一颗器件之后，它的外围电路仍由设计规则和 datasheet 证据决定。

字段级契约、受控词表、属性注册表与 tool 用法见
[../skills/sch-generation/references/component-preferences.md](../skills/sch-generation/references/component-preferences.md)。

## 公开入口

`skills/sch-generation/scripts/global_library.py`（`kicad_auto_mcp.sch.global_library` 的命令行入口）：

```bash
python3 global_library.py import <path>... [--apply]
python3 global_library.py find-sources --mpn <MPN> [--kind datasheet]
python3 global_library.py find-component-preferences
python3 global_library.py materialize-source --source-id <id> --project-root <root>
python3 global_library.py materialize-component --mpn <MPN> --project-root <root>
python3 global_library.py install-component --mpn <MPN> --project-root <root> [--binding-id <id>] [--apply]
python3 global_library.py list-bindings --mpn <MPN>
python3 global_library.py list-resources --mpn <MPN>
python3 global_library.py retire-binding (--binding-id <id> | --mpn <MPN> --footprint-lib-id <lib:fp> [--symbol-lib-id <lib:sym>]) \
    --reason "..." --actor <who> [--superseded-by <binding-id>] [--retire-footprint] [--retire-symbol] [--apply]
python3 global_library.py reinstate-binding --binding-id <id> --reason "..." --actor <who> [--apply]
python3 global_library.py retire-resource --mpn <MPN> --resource-id <id> --reason "..." --actor <who> [--apply]
python3 global_library.py reinstate-resource --mpn <MPN> --resource-id <id> --reason "..." --actor <who> [--apply]
```

Writing commands are dry runs unless `--apply` is given. `retire-resource` retires one content
(`resource_id`); a project-table library is never published to the global library.

## 厂商贴片修正

`records/assembly_placement/` 保存「厂商贴片时用的封装」相对 KiCad 封装的旋转和原点偏移，按
`vendor|vendor_part|pad_fingerprint` 寻址：修正属于「这个焊盘图形 × 这颗厂商料号」，与板子无关，
下一块板用到同一组合就直接复用。`pad_fingerprint` 只哈希封装局部坐标系下的铜焊盘几何，所以项目私有库
或板文件内嵌的封装拷贝也能命中。

记录带 `verification`：`fit`（自动拟合）或 `visual_confirmed`（用户在厂商 viewer 里确认过）。每次拟合
都重算并与记录比对：一致保留；`fit` 记录不一致时替换并把旧值写入 `history`；`visual_confirmed` 记录与
新拟合不一致时保留并使用确认值，同时报告分歧。`vendors/` 下的检索和封装下载只是缓存，不进 manifest，
删除只会导致重新下载。
