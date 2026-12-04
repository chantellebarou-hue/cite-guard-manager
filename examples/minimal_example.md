# Minimal Runnable Walkthrough (`[ILLUSTRATIVE EXAMPLE — NOT A FORMAL TEST CASE]`)

> **Notice**: All input files, commands, and outputs below are **minimal illustrative examples** demonstrating the `cite-guard-manager` v2.0 2-command fast path (`prepare` -> `apply`). They do NOT represent formal competition test cases or pre-computed answers.

---

## 1. Illustrative Input Directory (`/input/`)

### `/input/case.json`
```json
{
  "case_id": "example_mixed_cn_en_v2",
  "target_style": "gbt7714_numeric",
  "output_contract": {
    "required_fields": [
      "case_id", "status", "deliverables", "citation_source_map",
      "dedup_decisions", "change_records", "formatted_references", "uncertainty"
    ]
  }
}
```

### `/input/draft.md` (Excerpt showing fullwidth `［2］`, preprint cite, uncited claim, and dangling cite)
```markdown
# 分子表征学习综述（示例底稿）

## 1 引言

Transformer 架构在 WMT14 英德翻译任务上达到了 28.4 BLEU［2］。
近年来，基于注意力机制的分子性质预测方法显著降低了预测误差[1]。
图神经网络在分子图基准数据集上展现了优异的泛化性能。
旧稿件遗留了一条缺失文献引用[99]。

## 参考文献

[1] 张三, 李四. 基于注意力机制的分子性质预测[J]. 计算机学报, 2023, 46(3): 512-524. DOI: 10.11897/SP.J.1016.2023.00512.
[2] Vaswani A, Shazeer N, Parmar N, et al. Attention is all you need[EB/OL]. arXiv:1706.03762, 2017.
```

### `/input/refs.bib` + `/input/cnki_en.ris`
- `refs.bib` provides the published NeurIPS version of `vaswani2017attention` (`eprint={1706.03762}`) and `gilmer2017mpnn`.
- `cnki_en.ris` provides the English RIS export of Chinese paper `[1]` sharing DOI `10.11897/SP.J.1016.2023.00512`.

---

## 2. Fast 2-Command Invocation (v2.0)

### Step 1: One-Shot Preparation
```bash
CLI="/skills/weekly-skill/scripts/citeguard.py"
python3 -B "$CLI" prepare --input /input --work /app/work --output /app/output --online auto
```
This immediately writes an early checkpoint to `/app/output/result.json`, ingests all files, merges the preprint & CN/EN bilingual duplicates, runs placement diagnostics & source verification, and emits `/app/work/agent_review_brief.md`.

### Step 2: Unified Semantic Decision (`/app/work/agent_decisions.json`)
```json
{
  "target_style": "gbt7714_numeric",
  "edit_plan": {
    "placements": [
      {
        "sentence_id": "S0005",
        "ref_uids": ["REF_0002"],
        "reason": "Insert verified citation for molecular graph benchmark generalization claim."
      }
    ]
  },
  "claim_judgments": [
    {
      "occurrence_id": "CIT_0001",
      "ref_uid": "REF_0001",
      "verdict": "supported",
      "evidence_locator": "library_abstract:RAW_0001",
      "verbatim_evidence_quote": "The Transformer achieves 28.4 BLEU on the WMT 2014 English-to-German translation task.",
      "rationale": "Exact numeric and task match verified in source abstract."
    }
  ]
}
```

### Step 3: One-Shot Atomic Apply, Verification & Assembly
```bash
python3 -B "$CLI" apply --work /app/work --output /app/output --decisions /app/work/agent_decisions.json
```

---

## 3. Illustrative Outputs (`[EXAMPLE OUTPUT]`)

- `/app/output/draft_synced.md`: Fullwidth `［2］` normalized and renumbered to `[1]`, `[1]` renumbered to `[2]`, uncited GNN claim anchored with `[3]`, dangling `[99]` honestly isolated as `[UNRESOLVED_CITE:99]`, bibliography synchronized in GB/T 7714—2015.
- `/app/output/citation_traceability_matrix.md`: Single-glance reviewer table linking every occurrence from raw library IDs -> dedup rationale -> source status -> verbatim quote.
- `/app/output/verification_report.md` & `/app/output/result.json`: `status: "complete"`, `verification_gate: 14/14 PASS`, all `output_contract` fields populated, explicit 3-way boundary disclosure (`材料缺失` / `无法判断` / `运行异常`).
