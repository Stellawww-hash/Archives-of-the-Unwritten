// ombre-bridge.js — 把 v2 mock 数据形态接到真实 Ombre-Brain API
// 在 babel 脚本之前加载,提供全局 helper

(function () {
  // bridge 读端注入到 item.tags 显示用的伪 tag — 写端要把它们剥离, 否则会污染 bucket.tags
  var PSEUDO_TAGS = { '亲手写': 1, 'AI 写入': 1, '导入': 1, 'Settled': 1, '保护': 1, '重要': 1, '高亮': 1, 'feel(柔软)': 1 };
  function stripPseudoTags(tags) {
    if (!Array.isArray(tags)) return tags;
    return tags.filter(function (t) { return !PSEUDO_TAGS[String(t)]; });
  }

  // ISO → 本地 date/time
  //   带 Z / 时区偏移: 按 UTC 解析转本地 (created)
  //   无时区: 按本地解析 (event_time, LLM 从原文文本推断, 无时区)
  function isoToLocal(s) {
    if (!s) return { date: '', time: '' };
    var iso = String(s);
    var d = new Date(iso);
    if (isNaN(d.getTime())) {
      var raw = String(s);
      return {
        date: raw.length >= 10 ? raw.slice(0, 10) : '',
        time: raw.length >= 16 ? raw.slice(11, 16) : '',
      };
    }
    var pad = function (n) { return String(n).padStart(2, '0'); };
    return {
      date: d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()),
      time: pad(d.getHours()) + ':' + pad(d.getMinutes()),
    };
  }
  function localToUtcIso(date, time) {
    if (!date) return '';
    var t = time || '00:00';
    var d = new Date(date + 'T' + t + ':00');
    if (isNaN(d.getTime())) return '';
    return d.toISOString();
  }
  window.__obIsoToLocal = isoToLocal;
  window.__obLocalToUtcIso = localToUtcIso;

  // 真实 bucket(/api/buckets list 项) → v2 mock 形态
  window.__obRealToMock = function (b) {
    var evt = b.event_time || '';
    var created = b.created || '';
    var hasEvent = !!evt;
    var fallback = created || '2026-01-01';
    var src = hasEvent ? evt : fallback;
    var local = isoToLocal(src);
    var date = local.date || '2026-01-01';
    var time = local.time || '00:00';

    var tags = (b.tags || []).slice();
    // 来源伪标签 — 三态 user/ai/import (真值在 metadata.created_by; 这里只是显示用)
    if (b.created_by === 'user') tags.push('亲手写');
    else if (b.created_by === 'import') tags.push('导入');
    else tags.push('AI 写入');
    var settled = !!(b.settled || b.resolved || b.internalized || b.digested);
    if (settled) tags.push('Settled');
    if (b.protected || b.pinned) tags.push('保护');
    if (b.highlight || b.anchor) tags.push('高亮');
    if (b.type === 'feel') tags.push('feel(柔软)');
    // 注: 不再注入 '重要' tag — importance 是 1-10 数字, 直接看数字, 派生 tag 多余

    return {
      id: b.id,
      date: date,
      time: time,
      title: b.name || b.id,
      summary: b.summary || '',           // 用户没填就空,前端按"无摘要不显示"渲染
      preview: b.content_preview || '',  // 始终是 content 自动截断,给"显示原文"的视图当兜底用
      body: '',  // 列表 endpoint 不返回 content;打开详情时再 lazy-load
      importance: b.importance || 5,
      score: typeof b.score === 'number' ? b.score : 0,   // decay 分数
      noise: !!(settled && (b.importance || 5) === 1),
      settled: settled,
      resolved: settled,
      tags: tags,
      // 注: 不要再 OR b.pinned — API 的 b.pinned = is_protected OR is_highlighted, 二次 OR 会假性耦合
      protected: !!(b.protected || b.pinned),
      feel: b.type === 'feel',
      highlight: !!(b.highlight || b.anchor),
      internalized: settled,
      archived: b.type === 'archived',  // 衰减到底/被归档的坟场桶, 单独成档展示
      created_by: b.created_by || b.source || '',  // 来源 user/ai/import (空 = 历史默认 ai)
      domain: Array.isArray(b.domain) ? b.domain.filter(Boolean) : [],
      artifacts: [],
      _hasEventTime: hasEvent,
    };
  };

  // 拉全部桶并 transform。app 在 useEffect 里调
  window.__obFetchBuckets = async function () {
    var r = await fetch('/api/buckets', { credentials: 'same-origin' });
    if (!r.ok) throw new Error('GET /api/buckets ' + r.status);
    var rows = await r.json();
    return rows.map(window.__obRealToMock);
  };

  // 拉单条桶详情(打开 modal 时用,补 body)
  window.__obFetchBucketDetail = async function (id) {
    var r = await fetch('/api/bucket/' + encodeURIComponent(id), { credentials: 'same-origin' });
    if (!r.ok) throw new Error('GET /api/bucket/' + id + ' ' + r.status);
    return r.json();
  };

  // 全字段搜索(标题 / 摘要 / 标签 / 域 / 完整正文) —— 调 /api/search 拿后端 fuzz 命中
  // 只返回真的"含 query"的桶,避免 title/summary/body 都不含 query 的内容混进结果
  // 注: include_vector 参数后端 /api/search 当前不认(向量只活在 seek/recall 的二梯队兜底);
  //     传了也只是无害的死参数,vector_hits 恒为 []
  // 返回 { keyword_hits: [{id, name, matched_in: [...], ...}], vector_hits: [] }
  window.__obSearch = async function (query, opts) {
    opts = opts || {};
    var q = (query || '').trim();
    if (!q) return { query: '', keyword_hits: [], vector_hits: [] };
    var params = new URLSearchParams({ q: q, limit: String(opts.limit || 50) });
    if (opts.includeVector) params.set('include_vector', 'true');
    var r = await fetch('/api/search?' + params.toString(), { credentials: 'same-origin' });
    if (!r.ok) throw new Error('GET /api/search ' + r.status);
    return r.json();
  };

  // 新建桶 — WriteDrawer.onSave 走这里
  window.__obCreateBucket = async function (entry) {
    var eventTime = null;
    if (entry.date && entry.time) eventTime = entry.date + 'T' + entry.time + ':00';
    else if (entry.date) eventTime = entry.date;
    var content = (entry.body && entry.body.trim()) || entry.summary || entry.title;
    var body = {
      name: entry.title,
      content: content,
      importance: entry.importance,
      tags: stripPseudoTags(entry.tags || []),
      protected: !!entry.protected,
      highlight: !!entry.highlight,
      settled: !!(entry.settled || entry.internalized),
      event_time: eventTime,
    };
    if (entry.summary) body.summary = entry.summary;  // 后端 /api/bucket/create 读 summary
    if (entry.feel) {
      body.type = 'feel';     // 关键: 让后端 metadata.type='feel', 否则 isFeel() 永远 false
      body.valence = 0.6;
      body.arousal = 0.55;
    }
    var r = await fetch('/api/bucket/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error(await r.text());
    return r.json();
  };

  // 全库相似 — modal "可能关联"区用
  // 注: 后端是 keyword scorer 顶替实现(server.py api_bucket_similar), 不是向量;
  //     别再被这行注释骗去以为 embedding 基础设施在这儿(2026-07-03 已有人中招)
  window.__obFetchSimilar = async function (id, n) {
    var r = await fetch('/api/bucket/' + encodeURIComponent(id) + '/similar?n=' + (n || 5));
    if (!r.ok) throw new Error('GET /similar ' + r.status);
    var d = await r.json();
    return d.similar || [];
  };

  // 更新桶 — ItemModal save / 快速 toggle 走这里
  window.__obUpdateBucket = async function (id, patch) {
    var body = {};
    if (patch.title != null) body.name = patch.title;
    if (patch.body != null) body.content = patch.body;
    if (patch.summary != null) body.summary = patch.summary;
    if (patch.raw_source != null) body.raw_source = patch.raw_source;  // 原文片段(用户手动补全)
    if (patch.created_by != null) body.created_by = patch.created_by;  // 来源 user/ai/import
    if (patch.importance != null) body.importance = patch.importance;
    if (patch.tags != null) body.tags = stripPseudoTags(patch.tags);
    if (patch.protected != null) body.protected = !!patch.protected;
    if (patch.highlight != null) body.highlight = !!patch.highlight;
    if (patch.settled != null) body.settled = !!patch.settled;
    else if (patch.internalized != null) body.settled = !!patch.internalized;
    if (patch.noise != null) {
      if (patch.noise) {
        body.settled = true;   // 标噪声 = 沉底 + 重要度锁 1
        body.importance = 1;
      } else if (body.settled == null) {
        body.settled = false;  // 单独取消噪声 = 复活; 有显式 settled/internalized 信号时以显式为准
      }
    }
    // event_time:patch 里的 date/time(本地)组装成 UTC ISO,空 → 后端清掉
    if (patch.event_time != null) {
      body.event_time = patch.event_time;
    } else if (patch.date != null || patch.time != null) {
      var d = patch.date || '';
      var t = patch.time || '';
      body.event_time = d ? localToUtcIso(d, t) : '';
    }
    // feel 在 ombre-brain 是 type 字段(feel / dynamic),update 端点已暴露 type 切换
    // (commit 089e440 加进了 allowed) — 跟 console bridge 同步处理
    if (patch.type != null) body.type = patch.type;            // feel ↔ dynamic 直传
    if (patch.feel != null) body.type = patch.feel ? 'feel' : 'dynamic';  // 兼容 ItemModal 的 boolean toggle
    var r = await fetch('/api/bucket/' + encodeURIComponent(id) + '/update', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error(await r.text());
    return r.json();
  };

  window.__obGenerateSummary = async function (id, content) {
    var body = {};
    if (content && String(content).trim()) body.content = String(content);
    var r = await fetch('/api/bucket/' + encodeURIComponent(id) + '/summary', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error(await r.text());
    return r.json();
  };
})();
