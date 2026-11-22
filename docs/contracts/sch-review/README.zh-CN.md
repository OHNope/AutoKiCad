# SCH review contracts

[English](README.md)

本目录保存 `sch review` 的可执行契约；`skills/sch-review/references/report-schema.md` 是同一契约的
说明文，字段以本目录 schema 为准。

- `schemas/sch_review_check_registry.v1.schema.json`: required check 注册表。

## Gate 完整性

`required_checks` 由 `check_registry.json` 拥有，不接受 agent 写入的 `review_inputs.json` 决定；
`gate_result.registry_hash` 记录该注册表 hash。`provider_mode="qualified"` 的 check result 只有在
`coverage_claims` 包含该 check id、`evidence_refs` 指向 staging 内真实存在的 artifact、且
`artifact_hash` 与该文件当前 hash 一致时才计入 coverage。

## 与 pcb generation 的接口

`gate_result.sch2pcb_allowed` 是 PCB 侧唯一认的字段：
`create_pcb_generation_workspace_from_manual_update` 要求 `status="pass"`、`sch2pcb_allowed=true`、
`required_check_coverage=1.0`，且 review 仍对当前 `.kicad_sch` 有效：要么
`gate_result.input_hashes.schematic` 等于当前文件 hash，要么语义审查读取的输入仍然一致，且受影响的确定性检查通过。详见
`../pcb-generation/adapter-contract.md`。

## 原理图投影

发布 review 时，`review_bundle.py` 在 review 目录写入 `schematic_projection.json`
（`schematic_projection.v1`），其 hash 记入 `gate_result.input_hashes.schematic_projection`。投影以 KiCad
导出的 netlist 为准，按层分开：`connectivity`（哪些引脚相连、no-connect、PWR_FLAG，不含网名）、
`net_naming`（每个连通集合的网名与 netclass）、`parts`（以符号 UUID 为键的全部元件字段、库元件和引脚类型）、
`presentation`（符号位姿、导线、标签、junction、no-connect 位置）。netlist 中只剔除记录导出环境的内容
（design 头、库文件路径、格式版本、网络编号、`Sheetfile` 属性），结构内容对所有检查生效，各检查按声明的字段集比较。KiCad 无法导出
netlist 时不写投影，PCB 侧只接受字节相同的原理图。
