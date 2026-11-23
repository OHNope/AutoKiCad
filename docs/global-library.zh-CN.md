# 全局器件库设计

[English](global-library.md)

全局器件库是五条流程共享的器件知识与资源存储，位于 `~/.kicad-auto/library`（可由
`KICAD_AUTO_GLOBAL_LIBRARY_ROOT` 覆盖根目录；`KICAD_AUTO_GLOBAL_LIBRARY_CONFIG` 指向另一份配置，缺省用
`kicad_auto_mcp` 包内的 `resources/global-library.json`）。实现是 `kicad_auto_mcp.sch.global_library`。
它同时承担两件事：保存不可变的原始资料和派生资源，以及积累可跨项目复用的器件语义。

## 归属边界

全局库拥有资源实体，项目只拥有引用。

- 原始 PDF、per-page text/PNG、embedded image、结构化 extraction、symbol/footprint 快照、
  binding、evidence artifact、component fact store 都存放在全局库。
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
  这是兼容出口，不是正常路径。component fact store 没有这个出口：跨项目复用是它唯一的存在理由，
  项目本地的 fact store 没有意义，全局库不可用时直接失败。

## 存储布局

```
~/.kicad-auto/library/
  manifest.json          # 全库索引：sources / extractions / pdf_assets / symbols /
                         # footprints / bindings / semantic_profiles / component_facts / artifacts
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
| component fact store | `records/component_facts/` | `publish_component_facts` |
| 厂商贴片修正（JLCPCB 等） | `records/assembly_placement/` | `publish_assembly_placement`（由 `fit_jlcpcb_placement` 写入） |
| 元器件偏好表（全局层） | `records/component_preferences/global.json` | `publish_component_preferences`（由 `record_component_preferences` 写入） |

`component_semantic_profile.v1` 是派生索引，不是权威内容：它汇总某个 exact MPN 有哪些 source、
extraction、symbol、footprint、binding 和 fact store，供解析器一次拿到全部入口。它不保存设计意图；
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
本身就是证据，所以 binding 从不删除，只退役。对应 fact store 的 `revoke_fact`：一次只退役一条，必须带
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

## component fact store

### 解决的问题

结构化 extraction 是「这份 datasheet 说了什么」，粒度是整份文件：`extraction_version` 落后于
`EXTRACTION_VERSION` 时整份作废，score 低于 `MIN_SCORE` 时整份不可用。这个模型对一次性抽取是对的，
但它不能承载逐步积累——每次 schema 扩展都会把之前攒下的全部推倒。

fact store 回答另一个问题：**「这次设计这样用这颗芯片，我们已经知道什么，还缺什么」**。它的记录单位
不是 `MPN → fact`，而是 `MPN → (条件集合, fact)`。GPIO 是否要用、是否必须有周边电路，不是芯片的
属性，而是「芯片 × 本次用法」的属性；没有条件维度的增量库会很快自相矛盾，同一个 GPIO 一次记
`must`、一次记 `unused`。

### 条件作用域

一条 fact 只在它的 `conditions` 是调用方声明条件集合的**子集**时才适用。无条件 fact（`conditions: []`）
总是适用。声明多余条件不影响匹配。

同一 subject + predicate 上有多条适用 fact 时，条件更具体（条件数更多）的胜出，其余进入
`overridden`。**同样具体但 `object` 不一致时不做自动裁决**：两条都进入 `needs_confirmation`，
并产生一条 `conflicts` 记录，由 confirmation queue 处理。库自相矛盾是这类增量存储最常见的死法，
静默选一个是把矛盾变成污染。

查询结果中的 `unlocked_by_conditions` 列出「库里有、但当前条件没解锁」的条件名，让调用方知道
知识存在但作用域不匹配。

### 记什么，不记什么

fact 的记录单位是**引脚级约束**，不是网表。

| 内容 | 谓词 | 状态 |
| --- | --- | --- |
| 解耦电容值/数量/每脚 + 回流网络 | `decoupling` | 记 |
| 上下拉方向/阻值 + **拉到哪条 rail** | `pull` | 记 |
| 其他必需外围元件 | `requires_external` | 记 |
| strapping 电平、采样时刻、禁止状态 | `strap_state` | 记 |
| 未使用引脚处置 | `unused_disposition` | 记 |
| 反馈分压、晶振负载、USB 终端等多端结构 | `network` | 记结构，见下 |
| **switch / 按键 / 连接器** | — | **不记** |

`pull.net` 和 `decoupling.return_net` 是必填项。连接的另一端不能靠约定隐含：一颗芯片有多个供电域时
「上拉」是有歧义的，而默认回流到 GND 是一个没人记录过的假设。

switch 不记，是因为**它不是 datasheet 对芯片的要求**。datasheet 说的是「IO0 在复位时采样、SPI boot
需为高」，它没说这里要放一个按键。按键是设计决策，属于 `conditions`（`manual_boot_control`）和
functional-block 契约，不属于芯片知识。把它写进芯片 fact，下次做没有按键的板子时这条 fact 就是错的。

### `network`:多端结构

多端结构用 `network`，object 是一张小子图：`nodes` + `edges` + `formula`。

**具体数值要记。** 绝大多数元件值没有人真的去算：USB-C CC 脚的 Rd = 5.1k 来自 Type-C 规范，
每个电源脚 100nF 来自 datasheet，晶振负载电容来自晶振规格书。这些照抄就是对的，直接存数值。

不能存的只有一种：**只在某一个工作点成立、却不带条件的数值**。TPS61023 的 1M/845k 分压对 5V 输出
正确、对 3.3V 输出是错的，无条件记下去等于给下一个设计一个直接错误的值。

这是**对错问题，不是精度问题**——业余板子和量产板子一样会被它坑。区分轴不是「业余 vs 商业」，而是
「这个值取决于什么」。

| `value_source` | 含义 | `value` |
| --- | --- | --- |
| `datasheet_fixed` | 由器件或规范固定，不取决于任何东西 | 必须有 |
| `design_calculated` | 取决于目标工作点 | **声明了 `conditions` 就可以存**；否则省略并给 `formula` |

三种正常写法：

1. **通用值** — `datasheet_fixed`，存数值，不需要条件。
2. **datasheet 给了某工作点的实例值** — `datasheet_fixed`，存数值，`conditions: ["vout_5v0"]`。
   你是在抄 datasheet 表格里对应目标电压的那一行，不是在计算。
3. **datasheet 只给公式** — `design_calculated` 带 `formula` 不带值；或者算完之后带值并标注按哪个
   工作点算的，下次同工作点的设计可以直接复用。

因为 conditions 是 fact 身份的一部分，同一个分压在 5V 和 3.3V 下是两条并存的 fact，不会互相覆盖。

这也是 [functional-blocks.md](../skills/sch-generation/references/functional-blocks.md) 那句
"not chip-specific circuit templates" 的具体化：不是「不许记数值」，而是**记清楚这个数值在什么条件下
成立**。无条件的工作点数值才是模板。

### 与 `application_circuit` 的归属

extraction schema 的 `application_circuit` 能表达其中一部分同样的内容
（`decoupling_cap`、`feedback_resistor_top_ohm`、`vout_formula` 等）。权威映射是
`component_facts.py` 里的 `APPLICATION_CIRCUIT_OVERLAP`，`component_facts.py schema` 可打印。

规则：**fact 优先，`application_circuit` 是没有适用 fact 时的回退。**

两层不是冗余：`application_circuit` 是整份 datasheet 的无条件推荐值，整文件粒度，随
`EXTRACTION_VERSION` 整体作废；fact 按用法作用域、逐条溯源到页码和原文、可单独复核撤销。从
`application_circuit` 取到值这件事本身，就是「该为当前用法记一条 fact」的信号——增量库靠这个填充，
不需要单独的迁移过程。

### 逐 predicate freshness

`PREDICATE_VERSIONS` 为每个 predicate 的 `object` 载荷单独记录 schema 版本。bump 其中一项只作废
使用该 predicate 的 fact，其余保持新鲜。这是 fact store 和 extraction cache 最本质的区别，也是它
能持续积累的前提。**不要一次 bump 全部 predicate 来强制整库刷新**——那等于退回整文件作废。

### 版本安全

每条 `datasheet_fact` 必须带可定位的 provenance：`source_hash`（`sha256:<64 hex>`）加 `evidence`
原文，缺任何一项都不允许入库。无法复核的断言正是共享库静默污染所有下游板子的路径。

查询时传入当前项目实际使用的 `current_source_hash`。当它与 fact 记录的 hash 不一致时，fact
**降级为 `needs_confirmation` 而不是丢弃**：器件没变、文档变了，旧 fact 仍是最好的起点，只是不再
自我证明。这条规则保证缓存复用不会从旁路绕过 fail-closed gate。

### 撤销粒度

`revoke_fact` 一次只退役一条 fact，记录 reason 和 actor 后移入 `history`。修正一次错误抽取不需要
丢弃该器件其余全部知识。被 supersede 的旧记录同样进 `history`，`MAX_HISTORY_ENTRIES` 封顶。

### page hints

`page_hints` 按 `source_hash` 分桶，记录「哪几页曾经回答过哪个 topic」。它是纯加速：不带
`guidance_strength`，不带 provenance，永远不进入证据链。datasheet 改版后 hash 变化，hints 自然
失效，读取回退到 datasheets skill 的 `field-extraction-guide.md` 中的选页方法。hint 错了最多多读几页，不可能污染库。

### 默认信任，安全性由 miss 时的复核提供

`query_facts` 返回的 `evidence_eligible` **默认为 `true`**，由
`global-library.json` 的 `component_facts.evidence_eligible` 控制。干净命中时不需要重新读原始 PDF
和页面图片。

这里刻意不用「默认不信」当安全机制。一个永远不被信任的库是纯开销：照样读完整 datasheet，只是多了
一套写入成本。而且「先跑几个项目再决定是否开启」是人工判断，没有任何机制会触发它，实际等于永不开启。

真正的安全机制是 **miss 时的顺带复核**（`verify_facts`）。缓存未命中会把 reader 送回 datasheet，
而它打开的那些页上通常本来就有早先记录的 fact——复核它们零额外成本，因为页面已经打开了。**库因此
按自己的失败频率成比例地自我审计**：查得越不全，被复核得越多。

- `confirmed`：观察到仍然成立的 fact，`verification.count` 加一并盖时间戳和 source_hash。
- `contradicted`：`{fact_id, reason, evidence}`，立即撤销。当前 reader 手里有文档，比早先那次判断
  更有依据。被撤销记录连同矛盾证据进 `history`，可追溯可回滚，调用方随后记录修正后的 fact。

### 这个回路够不到的地方

复核只在 miss 时发生，所以**一条既错误又总是命中的 fact 永远不会被复核**——风险最集中的位置恰好是
审计覆盖不到的位置。

因此每条 fact 记 `verification.count` 和 `last_verified_at`。`count == 0` 表示写入后从未被独立复核
过。它不因此变得不可信，但它在查询结果的 `unverified` 里可见，并且 `reverification_targets` 按
「审计次数升序、最久未复核优先」给出待复核清单，附带 `pdf_page`。reader 因为 gap 回去读 PDF 时，
清单里落在它要打开的那几页上的 fact 是免费可复核的。

这是让默认信任站得住的完整条件：**持续运行的机械审计 + 对审计盲区的显式可见性**，而不是人工的
「先观察一段时间」。

### 信任的边界

默认信任不等于无条件信任。以下情况 `evidence_eligible` 强制为 `false`，前三种都是**库自己报告
不知道**，与「不信任库」是两回事：

1. `conflicts` — 同样具体的 fact 互相矛盾。
2. `source_hash_mismatch` — fact 记录时依据的文档版本与本次不同，降级为 `needs_confirmation`。
3. `stale` — predicate schema 已升级，该 fact 必须重抽。
4. **调用方没有声明 `current_source_hash`** — 没说清自己手里是哪一版文档，就无法被告知 fact 与该
   文档一致。fact 仍然返回（作为该读哪几页的提示），但不作为证据。否则「不传 hash」会成为绕开版本
   检查的最省事路径，而默认信任下这条路径的代价最大。

### 存储自有字段

`fact_id`、`conditions`、`verification`、`revoked`、`revoked_reason`、`superseded_by` 由存储层拥有，
record 时一律重算，调用方提供的值被丢弃。这几个字段如果被采信，都会让一条 fact 显得比实际更可靠：
伪造的 id 让一条 fact 覆盖另一条无关的；伪造的 `verification.count` 把一条从未复核的 fact 沉到复核
清单最底部——**恰好让最该查的那条永远排在最后**；伪造的 `revoked` 会在 active 列表里留下一条谁也
不服务、谁也不复核的僵尸记录。

### 为什么不引入向量检索

复用命中路径是 `(mpn, conditions)` 精确键查表加集合运算，不是相似度问题。近似检索在这里是降级，
理由有三条：

1. **向量检索没有「未命中」状态。** 而 fact store 的运转机制正是「明确的没有 → 触发去读 PDF →
   抽取 → 写回库」。那个明确的「没有」就是引擎。top-k 近似匹配永远返回结果，永远无法区分「库里真有
   这条 fact」和「库里有条长得像的 fact」，库会停止增长因为它从不报告缺失。
2. **无法 fail-closed。** 仓库所有 gate 都是 fail-closed 的，近似检索的输出在原理上没有可判定边界
   供 gate 使用。
3. **溯源粒度不匹配。** gate 需要逐条 fact 绑定 `source_hash + pdf_page + section + evidence`，
   而不是 chunk 相似度分数。

唯一可能引入向量的位置是没有 TOC、章节命名不规范的 datasheet 的选页：目前退化为在已缓存的
per-page text 里按关键词命中排序。用已缓存的 per-page text 做 embedding 排序可以提升命中率，且只影响
读哪几页，排错了只是浪费 token。这是可选增强项，不是当前依赖。

规模判断：当前全局库约 30 个 component，任何向量方案都是净负收益。真正需要重新评估的触发条件是
跨 MPN 类比（「我处理过的 LDO 里 EN 脚都怎么接」）成为真实需求，且即便那时它也应是探索工具，
不是喂给生成器的证据源。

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
- **同层同具体度、parts 不一致时报 `conflict`，不自动二选一。** 与 fact store 同一纪律：静默选一个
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
  `seed_version` 保证删掉的种子不被写回。fact store 需要这些是因为 fact 是要复核、要追溯证据的芯片
  知识，偏好表是用户意愿，没有复核回路。代价是全局表的删除不留审计痕迹；全局写入本来就要用户确认，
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

### 与 fact store 的关系

fact store 是芯片知识：「这颗芯片这样用时需要什么」，按 `MPN × 条件` 记录，来源是 datasheet 证据。
偏好表是用户意愿：「这类需求我想用哪颗」，按 `category × match × tags` 记录，来源是用户。两者互不替代：
偏好表选中一颗器件之后，它的外围电路仍由 fact store 和 datasheet 证据决定；fact store 也永远不能
推出「用户想要哪颗」。匹配纪律相同（条件子集、更具体者胜、同具体度冲突不裁决），但偏好表的 category
是受控词表，被动件属性有注册表和比较方向，而 fact 的条件词表仍是自由字符串。

字段级契约、受控词表、属性注册表与 tool 用法见
[../skills/sch-generation/references/component-preferences.md](../skills/sch-generation/references/component-preferences.md)。

## 公开入口

`skills/datasheets/scripts/component_facts.py`：

```bash
python3 component_facts.py schema
python3 component_facts.py query --mpn <MPN> [--condition C]... [--predicate P]... [--source-hash sha256:...]
python3 component_facts.py record --mpn <MPN> --facts facts.json --actor <who>
python3 component_facts.py verify --mpn <MPN> --source-hash sha256:... [--confirmed fact.xxx]... [--contradicted c.json]
python3 component_facts.py revoke --mpn <MPN> --fact-id fact.xxx --reason "..." --actor <who>
python3 component_facts.py hints --mpn <MPN> --source-hash sha256:... --hints hints.json
python3 component_facts.py list --mpn <MPN>
```

`skills/sch-generation/scripts/global_library.py`（`kicad_auto_mcp.sch.global_library` 的命令行入口）：

```bash
python3 global_library.py import <path>... [--apply]
python3 global_library.py find-sources --mpn <MPN> [--kind datasheet]
python3 global_library.py find-component-facts --mpn <MPN>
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

字段级 schema 见 [../skills/datasheets/references/component-fact-store.md](../skills/datasheets/references/component-fact-store.md)。

## 待决策与待实验问题

1. 条件词表目前是自由字符串，只靠 `condition_vocabulary` 汇总暴露。是否需要受控词表、按器件类别
   约束条件命名，取决于前几个真实项目里条件名的实际发散程度。先观察，不提前建表。
2. 复核回路的实际覆盖率未知。需要在真实 run 中观察：miss 时 reader 是否真的顺带复核了落在同一页的
   fact、`unverified` 比例是否随时间下降、以及是否出现「高频命中且从未复核」的 fact 堆积。如果堆积
   明显，再考虑补基于年龄的强制复核（extraction cache 已有 `DEFAULT_MAX_AGE_DAYS` 可参照），
   但不提前构建。
3. 谁负责写入 fact 尚未收口。当前 `datasheets` skill 拥有 schema 和入口，但 `sch-generation` 在
   stage-3/stage-4 才真正确定本次用法和条件集合。顺路记录的落点应在真实 run 中确认，不提前在多处埋
   写入点。
4. fact 与 `functional-blocks.md` 契约的关系必须保持单向：fact 是证据缓存，不是芯片电路模板。
   `contracts prevent omissions; they are not chip-specific circuit templates` 这条原则不因 fact
   store 存在而放宽；fact 提供 pin 级约束，具体 pin/value/part 仍由本次 evidence 解析。

## 厂商贴片修正

`records/assembly_placement/` 保存「厂商贴片时用的封装」相对 KiCad 封装的旋转和原点偏移，按
`vendor|vendor_part|pad_fingerprint` 寻址：修正属于「这个焊盘图形 × 这颗厂商料号」，与板子无关，
下一块板用到同一组合就直接复用。`pad_fingerprint` 只哈希封装局部坐标系下的铜焊盘几何，所以项目私有库
或板文件内嵌的封装拷贝也能命中。

记录带 `verification`：`fit`（自动拟合）或 `visual_confirmed`（用户在厂商 viewer 里确认过）。每次拟合
都重算并与记录比对：一致保留；`fit` 记录不一致时替换并把旧值写入 `history`；`visual_confirmed` 记录与
新拟合不一致时保留并使用确认值，同时报告分歧。`vendors/` 下的检索和封装下载只是缓存，不进 manifest，
删除只会导致重新下载。
