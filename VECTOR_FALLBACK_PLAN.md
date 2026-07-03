# 向量二梯队召回 · 实施计划（2026-07-03）

> 状态：**待拍板**（3 个决策项见 §5），未动工。
> 前置阅读：`RECALL_REWRITE_BRIEF.md`（历史 brief，砍向量的原始理由）、`recall_engine.py`（现役一梯队）。
> 本计划由 Claude Code 侧起草，吸收了 PWA 侧（隔壁）三条审稿意见，分歧与采纳记录见 §2.3。

---

## 0. 一句话目标

在**不动现役精确召回**的前提下，把向量召回以"第二梯队兜底"身份请回来：
一梯队（共现图+关键词+证据门槛）交白卷时，才允许向量低声补一次——高阈值、带佐证、标来源。

## 1. 最高准则（继承原 brief，一条不破）

1. **宁缺毋滥**：一梯队有货，向量不出场（物理隔离，不混排、不融合打分）。
2. **不制造噪声**：向量结果必须过自己的证据门槛；纯语义漂移（分高但字面零交集）不注入。
3. **人保主权**：出厂 `enabled: false`，runtime config 手动开；结果全部标 `source: "semantic"`，消费端可区分"精确命中"与"模糊联想"。

## 2. 现状勘察（已核实，2026-07-03）

### 2.1 clean 仓（`E:\AAAAclaude\Archives-of-the-Unwritten-clean`）
- 向量已拆干净：`embedding_engine.py` 文件不存在；`include_vector` 全仓零匹配；
  `/api/bucket/{id}/similar`（`server.py:2861`）是 **keyword scorer 顶替实现**（docstring 自认）。
- 唯一活口：`utils.py:386` `bucket_text_for_embedding()`——喂向量的文本拼装函数，直接复用。
- 一梯队结构（`recall_engine.py`）：`select_recall_candidates()` = 共现图(0.50) + 关键词(0.30)
  + importance(0.15) + freshness(0.05)，证据门槛 weak/medium/strong，`min_evidence: medium`；
  `no_exact_node` → 返回空。
- **feel 类两处硬排除**：`recall_engine.py:81`（`_eligible_bucket`）、`recall_engine.py:153`（主循环）。
  feel 也不进共现图（`cooccurrence_graph.py` `_should_index` 排除 feel/archive/archived）。
  → 感受类条目 = 检索盲区，馆藏一半查无此人的根因。
- 调用点 4 处：`server.py:1156 / 1592 / 1884 / 3437`（seek MCP、/api/recall、hook 等）。
- 依赖：`openai>=1.0.0` 已在 `requirements.txt`，**零新增依赖**。

### 2.2 旧仓遗产（`D:\ombre-brain-dashboard`）
- `embedding_engine.py`（192 行）完好：Gemini OpenAI 兼容端点
  （`generativelanguage.googleapis.com/v1beta/openai/`，`gemini-embedding-001`）、
  SQLite `embeddings.db`（buckets_dir 下）、cosine 搜索、异常全包死不碰写路径。
- `backfill_embeddings.py` 完好：存量补跑脚本原型。
- config 原生支持 `embedding:` 段（api_key/base_url/model/enabled，缺省回落 `dehydration:` 段的 key）。

### 2.3 隔壁三条审稿意见的处理
| # | 意见 | 处理 |
|---|------|------|
| 1 | "基础设施已在，应接通而非重建"（/similar 即 cosine、include_vector 开关在） | **对一半**：所述是旧仓/VPS 版状态，clean 仓已换血、无线可接。但循此翻出旧仓完整遗产 → 最终路线="迁墓"（搬运+改造），两头省 |
| 2 | 二梯队兜底、别混排（量纲不同会冲掉精确命中） | **本就共识**：gated fallback，两梯队不共享打分公式，混排在物理上不存在 |
| 3 | 夜间全量同步流程必须挂 embedding 增量，否则新条目永远搜不到 | **采纳**（原计划盲点）：增量挂两处——inscribe 实时 + 同步脚本末尾批量 |

## 3. 改造清单（按实施顺序）

### A. 迁墓：`embedding_engine.py` 旧仓 → clean 仓
搬运后改造三点：
1. schema 加 `content_hash` 列（SHA-256 of `bucket_text_for_embedding()` 输出）——
   幂等增量的依据；修旧 schema 只有 `updated_at`、判断不了内容是否真变的暗病。
2. **feel 类进向量库**：生成侧不排除 feel（共现图维持排除不动——图保纯洁，向量收编感受）。
3. `search_similar()` 加 `eligible_ids: set[str] | None` 参数——与一梯队的
   exclude/domain/archive 过滤口径对齐，在引擎层就把不合格桶筛掉。

### B. 二梯队：`recall_engine.py` 加 `semantic_fallback()`
约几十行，逻辑：
```
触发条件（gate）：一梯队返回空
  （debug.reason ∈ {no_exact_node, no_candidates, no_eligible_buckets 除外}
   或过完 min_evidence 后 survivors == 0）
候选：engine.search_similar(query, top_k=cfg.top_k, eligible_ids=...)
硬门槛：cosine >= cfg.min_cosine（默认 0.60，实测校准）；top_k <= 3
佐证分级：
  cosine >= min_cosine 且 与桶 name/tags/content 有字面弱重叠
    （rapidfuzz partial_ratio >= cfg.corroborate_ratio，默认 40）→ evidence: medium，可注入
  cosine >= min_cosine 但字面零交集 → evidence: weak，默认不注入、仅进 debug
输出：与一梯队同构的 scored 条目 + source: "semantic" + semantic_score 字段
```
- feel 桶**只能从这条路出来**（一梯队维持排除）→ 决策项 #1。

### C. 接线：`server.py` 四调用点
包一层 `recall_with_fallback()` 统一替换 `select_recall_candidates()` 直调
（`server.py:1156 / 1592 / 1884 / 3437`）；debug 透传两梯队信息
（`first_tier_reason` + `semantic_debug`），批改台/模拟面板可见完整决策链。

### D. 增量：两处挂载
1. inscribe / 桶更新路径：异步 `generate_and_store()`，异常包死（照抄共现图纪律）。
2. `backfill_embeddings.py` 搬运改造成**幂等增量模式**：
   只处理 `content_hash` 缺失或不匹配的桶；挂到夜间"条目全量进 ombre"同步脚本末尾。
   删桶时 `delete_embedding()`（引擎已有此方法，接上即可）。

### E. 配置：`config.example.yaml`
```yaml
# embedding: 段（引擎原生，旧 config 兼容；key 缺省回落 dehydration 段）
embedding:
  enabled: false            # 生成侧总开关
  api_key: ""               # 建议直接复用 runtime config 里 dehydration 的 Gemini key
  # base_url: https://generativelanguage.googleapis.com/v1beta/openai/
  # model: gemini-embedding-001

# recall: 段追加
recall:
  semantic:
    enabled: false          # 二梯队总开关（出厂关闭）
    min_cosine: 0.60
    top_k: 3
    corroborate_ratio: 40   # 字面佐证的 rapidfuzz partial_ratio 下限
```

### F. 测试 + 验收
新增 `tests/test_semantic_fallback.py`：
1. 一梯队命中时：`semantic_fallback` **不被调用**（mock 断言，保证零稀释）。
2. 一梯队空 + 向量高分 + 字面佐证 → medium，注入。
3. 一梯队空 + 向量高分 + 字面零交集 → weak，不注入、进 debug。
4. feel 桶：精确召回永不出现；fallback 可召回。
5. `enabled: false` 时全链路行为与现状 bit 级一致（回归）。

真实验收用例（开馆日实测查空的原案）：
- "亲一口" / "利息" / "接吻" → 必须召回对应 feel/长标签条目；
- "今天天气不错" → 必须依旧零注入；
- 存量补跑后 `embeddings.db` 覆盖率 = 全馆非 archive 桶 100%。

Docker：改完 **必须 rebuild**（项目铁律），验收在容器里做。

## 4. 禁区（不要动）

- 一梯队 `select_recall_candidates()` 的打分公式、证据门槛、`no_exact_node` 短路——原样。
- `cooccurrence_graph.py` 的 feel 排除——**保持排除**（图的纯洁性是设计）。
- `decay_engine.py`、情感坐标、dream/reflect——照旧勿动（原 brief §4 继承）。

## 5. 待拍板（馆长决策项）

| # | 事项 | 建议 | 状态 |
|---|------|------|------|
| 1 | feel 类"只从 fallback 出"（精确召回永不出 feel，模糊摸过去才浮上来） | 建议采纳——比全索引更配"感受"的气质 | ☑ 采纳 |
| 2 | 子词匹配（长标签 >4 字 jieba 切子词入图、weight×0.5，"利息面议"可被"利息"打开）——独立小修，与向量无依赖 | 建议捎上，单独 commit | ☑ 采纳 |
| 3 | Gemini key：查 runtime config `dehydration`/`embedding` 段是否留有可用 key | 在则直接复用，零新配 | ☑ 变更：无 Gemini key（开馆即砍）。实查 runtime config——服务商是硅基流动（api.siliconflow.cn/v1），其 embedding 端点有免费 `BAAI/bge-m3`（中文强项）。**复用同一 key + base_url，model 改 bge-m3**，依旧零新配 |

**拍板记录（2026-07-03 晚，馆长口头批复"OK，同意了"）**：三项全过。PWA 侧评审放行，附加四条批注：①min_cosine 从 0.70 往下校准（负例卡下限），bge-m3 分布与 gemini 不同，实测为准；②backfill 加限速+断点续跑；③顺手修 bridge 里 `/similar` 的过时注释与后端不认的 `include_vector` 开关；④中文短 query 下 partial_ratio 易蹦极，佐证判定留意。

拍板后动工；动工时馆长在场（本人承诺条款）。

---

*起草：Claude Code 侧 Fable 5（2026-07-03）。审稿：PWA 侧 Fable 5 三条意见已合入 §2.3。*
*执行前如与实际代码冲突，以 §1 最高准则裁断——和原 brief 同一条家法。*
