# Ombre 召回改造 · 实现指南(执行者读这份)

> 历史文档：这是一份旧召回改造 brief，不是当前项目维护指令。
> 当前结构、工具名、字段口径、废弃机制以 `README.md`、`INTERNALS.md` 和实际代码为准。
> 本文里关于年轮/comment、dream、Persona State、旧向量迁移现场等内容可能已经过期，不要直接照做。

> 目标读者:负责改代码的执行者(非本设计讨论参与者)。
> 工作分支:`dashboard-tools`,worktree 路径 `D:\ombre-brain-dashboard`。
> 角色:你实现,另一方验收。第 6 节是验收标准,改完逐条对。

---

## 0. 一句话目标

把 ombre 的记忆召回,从"**双通道(关键词 + 向量)融合**"改成
"**精确召回(关键词 + 共现图)+ 人审关联边**",并**彻底移除向量召回**。

---

## 1. 最高准则(不可违背,所有取舍以此为准)

1. **宁缺毋滥**:抠不出确切的人/事/物 → 召回返回空,**绝不模糊兜底**。闲聊不注入。
2. **不制造噪声**:只在高确定性时注入记忆,不替对话拿主意、不先入为主。
3. **人保主权**:关联边由人审定;系统自动连的边一律**待审**,不直接高权生效。

> 一句话:系统是仆人,把记忆备好递上来就行——不插嘴、不替主人拿主意、不在对话里制造噪音。

---

## 2. 现状摸底(已勘察,照此改,别重复发现)

- **召回入口**:`gateway.py`,`_select_dynamic_buckets`(约 `:447`)→ 候选合并(约 `:1854`):
  `candidate_ids = set(keyword_scores) | set(semantic_scores)`,再按
  `semantic*? + keyword*keyword_weight(0.35)` 融合打分。
  - keyword 候选:`_get_keyword_candidates`(`:1916`)→ `bucket_manager._calc_topic_score`。
  - **semantic 候选:`embedding_engine.search_similar`(向量,cosine)← 要砍的就是这条**。
  - 关联边块:`_build_related_memory_block`(`:1797`)→ `memory_edges.related_edges`。
- **向量**:`embedding_engine.py` → Gemini embedding + SQLite(`embeddings.db`)+ `search_similar` cosine。被 `bucket_manager`、`gateway` import。
- **手动边**:`memory_edges.py` → JSONL 存的显式关系(source/target/relation_type/confidence/reason)。
  有 `add_edge / related_edges(min_confidence=0.55)`。**单层、纯手动,没有"自动 vs 人审"区分。**
- **衰减**:`decay_engine.py` → `Score = importance × activation_count^0.3 × e^(-λ·days) × emotion_weight`,
  `emotion_weight = base + arousal×0.8`(arousal 越高越抗衰减),pinned/protected/permanent=999、feel=50(永驻)。
- **共现图**:❌ **不存在**。需新建。

---

## 3. 要做的(按优先级)

### A. 移除向量召回 〔red line #1〕
- `gateway.py`:召回候选去掉 semantic 通道——`candidate_ids` 只来自 keyword + 共现图;
  删除 semantic_score 融合项及 `search_similar` 调用链(`_get_semantic_candidates` 等)。
- `embedding_engine.py`:**先不删文件**(避免连带 import 崩),但召回路径不得调用它;
  可停止为新 bucket 生成 embedding(省 API)。是否彻底移除,留待验收后定。
- 验收:召回全链路无 `search_similar` / cosine / embedding 调用。

### B. 新建共现图 〔最大新增,参考 paw-memory 的 `memory_graph.py`〕
- 新模块 `cooccurrence_graph.py`:
  - bucket 落库/更新时:抽节点(`name` + `tags` + `content` 的 jieba 显著词),
    同桶节点两两连边(weight = 共现桶数),记 df,建 `节点 → bucket` 倒排。
  - 存储:SQLite `graph.db`,与 buckets 同目录;写入包死异常,绝不影响写路径。
  - 查询:`node_dfs` / `neighbors` / `strong_partners(PMI)` / `buckets_for_nodes`。
- 抠词:jieba `posseg` 只留名词/动名词/英文,过滤停用词 + 数字;
  **df/gf 稀有优先**(gf 用 jieba 通用词频判生僻,稀有词定位力强,通称降权)。
- 召回:query → 抠词 → 命中节点 → PMI 强共现联想 → 倒排捞 bucket。
  这是**替代向量的精确联想主力**。

### C. 双层边 + 人审 〔对应"机器连、人审定"〕
- 扩展 `memory_edges.py`,给 edge 加 `origin` 字段:
  - `auto` = 共现图自动生成,低 confidence,**待审**;
  - `confirmed` = 人确认(升权生效);
  - `manual` = 人手加;
  - `rejected` = 人否决 → 记黑名单,共现图**不再把它推进召回层**。
- **原始层** = 共现图自动边(机器持续生成更新,自己的地盘);
  **召回层** = `memory_edges` store(人审定);`related_edges` 召回**只读召回层**。
- 新自动边先低权进召回层(不漏)、标 `origin=auto` 排队;dashboard 现有边编辑工具
  (提交 `401e280`)升级支持 confirm / reject。
- 验收:人 reject 的边不复活;auto 边不以高权直接生效。

### D. 召回策略(被动为主 + 宁缺毋滥)
- 召回 = 共现图精确召回 + 召回层关联边,**无向量**。
- 抠不出确切词 → 返回空。复用现有"忽略 leading auto prompts"(提交 `7574061`)的思路。

---

## 4. 禁区(不要动,动了破坏设计)

- `decay_engine.py`:衰减 + arousal 抗衰减 + pinned/feel 永驻,**已符合设计,勿改**。
- 年轮:comment → `activation_count`↑ → 抗衰减/上浮,**已实现,勿改**。
- 情感坐标 valence/arousal、feel/whisper、`dream_engine`、reflect/关系天气、pinned/anchor:**保留勿动**。
- Persona State:已在提交 `57aa8c7` 删除,只需清掉 `__pycache__` 里残留的
  `persona_engine.*.pyc` / `test_persona_engine.*.pyc`。

---

## 5. 你需要自己进一步勘察

- `bucket_manager._calc_topic_score`:现有 keyword 匹配实现 —— 评估是用 df/gf/PMI 升级,还是保留现状。
- `bucket_manager` 的 comment / tags 接口:共现图抽节点要用 `tags`。
- jieba 是否已是依赖;通用词频接口(paw 用 `jieba.Tokenizer().FREQ`)。
- `_select_dynamic_buckets` 完整调用链 + 召回配置项(`gateway_cfg`)。

---

## 6. 验收标准(改完逐条对)

1. 召回全链路**零向量**(无 `search_similar` / cosine / embedding)。
2. 闲聊 / 无实体输入 → **零召回**。
3. 有确切实体 → 共现图精确命中 + 关联边召回。
4. `auto` 边不直接高权生效;人 `reject` 的边**不复活**。
5. decay / 情感 / feel / dream / reflect **回归通过,行为未变**。
6. Persona State 残渣已清。

---

*设计依据见另档《我们的记忆-结合体终稿》。本指南只保留可执行规格;有歧义以最高准则(第 1 节)为裁断。*
