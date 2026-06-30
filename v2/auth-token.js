// ============================================================
// Archives of the Unwritten —— 全局鉴权 token 注入 (所有 v2 页面在 <head> 最前加载)
// ------------------------------------------------------------
// 本仓库的后端使用 dashboard 登录 cookie;旧版 v2 页还保留 X-Admin-Token 兼容。
// 这里同时包 window.fetch 和 XMLHttpRequest:
//   · 有 localStorage['ombre-admin-token'] 时继续兼容旧 token 注入;
//   · fetch 拿到 401 时按后端 setup_needed 决定走 /auth/setup 或 /auth/login。
// ⚠ 必须两者都包: 主站点走 fetch, 但工作台(console)等页面用 XMLHttpRequest —— 只包 fetch
//   会让 XHR 请求漏带 token → 401 (历史 bug)。
// 必须在任何业务请求之前执行 —— 所以用普通 <script> 放在 <head> 最前。
// ============================================================
(function () {
  if (window.__obAuthPatched) return;
  window.__obAuthPatched = true;

  var KEY = 'ombre-admin-token';

  function getToken() {
    try { return localStorage.getItem(KEY); } catch (e) { return null; }
  }

  // 把旧 token 同步到 cookie。用途: 工作台(console)等页面用 Web Worker 拉数据,
  // worker 既不经主线程的 fetch/XHR patch、也读不到 localStorage —— 但浏览器对
  // 同源请求(含 worker fetch/XHR)会自动带上 cookie。服务端 AuthGate 同时接受
  // X-Admin-Token header 或此 cookie。SameSite=Strict + 服务端 CORS 收紧 → 挡 CSRF。
  function syncCookie(token) {
    try {
      if (!token) return;
      var secure = (location.protocol === 'https:') ? '; Secure' : '';
      document.cookie = 'ombre_admin_token=' + token + '; path=/; SameSite=Strict' + secure;
    } catch (e) {}
  }
  syncCookie(getToken());  // 进页面时若已有 token, 立刻同步进 cookie

  // 同源需要鉴权的请求: /api/* 或 /mcp。兼容相对/绝对 URL、有无前导斜杠。
  // (^|/) 边界防误伤 "therapi/" 之类把 api 当子串。
  function needsToken(url) {
    if (!url || typeof url !== 'string') return false;
    return /(^|\/)(api|mcp)(\/|$|\?|#)/.test(url);
  }

  function urlOf(input) {
    try {
      if (typeof input === 'string') return input;
      if (input && typeof input.url === 'string') return input.url;
    } catch (e) {}
    return '';
  }

  // --- 1) 包 window.fetch ---
  var _fetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    var url = urlOf(input);
    var need = needsToken(url);

    if (need) {
      var token = getToken();
      if (token) {
        init = init || {};
        var h = new Headers(init.headers || {});
        if (!h.has('X-Admin-Token')) h.set('X-Admin-Token', token);
        init.headers = h;
      }
    }

    return _fetch(input, init).then(function (res) {
      if (res && res.status === 401 && need && !window.__obAuthPrompting) {
        window.__obAuthPrompting = true;
        res.clone().json().catch(function () { return {}; }).then(function (body) {
          var setupNeeded = !!(body && body.setup_needed);
          var entered = window.prompt(
            setupNeeded ? '首次使用，请设置 dashboard 密码（至少 6 位）:' : '请输入 dashboard 密码:',
            ''
          );
          if (!entered || !entered.trim()) return;
          _fetch(setupNeeded ? '/auth/setup' : '/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password: entered })
          }).then(function (authRes) {
            if (authRes.ok) location.reload();
            else window.alert(setupNeeded ? '设置失败：密码至少 6 位' : '登录失败');
          }).catch(function () {
            window.alert(setupNeeded ? '设置失败' : '登录失败');
          });
        }).finally(function () {
          window.__obAuthPrompting = false;
        });
      }
      return res;
    });
  };

  // --- 2) 包 XMLHttpRequest (工作台等用 XHR 的页面也要带 token) ---
  try {
    var XHR = window.XMLHttpRequest;
    if (XHR && XHR.prototype && XHR.prototype.open && XHR.prototype.send) {
      var _open = XHR.prototype.open;
      var _send = XHR.prototype.send;
      XHR.prototype.open = function (method, url) {
        try { this.__obUrl = url; } catch (e) {}
        return _open.apply(this, arguments);
      };
      XHR.prototype.send = function () {
        try {
          if (needsToken(this.__obUrl)) {
            var t = getToken();
            if (t) {
              try { this.setRequestHeader('X-Admin-Token', t); } catch (e) {}
            }
          }
        } catch (e) {}
        return _send.apply(this, arguments);
      };
    }
  } catch (e) {}

  // --- 3) v2 旧接口 → 当前后端 API 兼容层 ---
  var _authedFetch = window.fetch.bind(window);

  function jsonResponse(payload, status) {
    return Promise.resolve(new Response(JSON.stringify(payload), {
      status: status || 200,
      headers: { 'Content-Type': 'application/json;charset=utf-8' }
    }));
  }

  function urlParts(input) {
    var raw = urlOf(input);
    try { return new URL(raw, window.location.origin); }
    catch (e) { return new URL('/', window.location.origin); }
  }

  function methodOf(input, init) {
    return String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
  }

  function jsonInit(init, method, body) {
    init = init || {};
    var headers = new Headers(init.headers || {});
    headers.set('Content-Type', 'application/json');
    return {
      method: method,
      headers: headers,
      credentials: init.credentials || 'same-origin',
      body: JSON.stringify(body || {})
    };
  }

  function readBody(init) {
    if (!init || init.body == null) return {};
    if (typeof init.body === 'string') {
      try { return JSON.parse(init.body); } catch (e) { return {}; }
    }
    return {};
  }

  function cleanTags(tags) {
    if (!Array.isArray(tags)) return undefined;
    var pseudo = {
      '亲手写': 1, 'AI 写入': 1, '导入': 1, 'Settled': 1,
      '保护': 1, '重要': 1, '高亮': 1, 'feel(柔软)': 1
    };
    return tags.filter(function (t) { return !pseudo[String(t)]; });
  }

  function toMemoryCreate(raw) {
    raw = raw || {};
    var title = raw.title || raw.name || '未命名';
    var content = raw.content || raw.body || raw.summary || title;
    var body = {
      title: title,
      name: title,
      content: content,
      importance: raw.importance == null ? 5 : raw.importance,
      tags: cleanTags(raw.tags) || [],
      type: raw.type || (raw.feel ? 'feel' : 'dynamic'),
      source: raw.source || raw.created_by || raw.createdBy || 'dashboard',
      pinned: raw.pinned != null ? !!raw.pinned : !!raw.protected,
      protected: !!raw.protected,
      anchor: !!raw.anchor,
      settled: !!(raw.settled || raw.resolved || raw.internalized || raw.digested),
      valence: raw.valence == null ? 0.5 : raw.valence,
      arousal: raw.arousal == null ? 0.5 : raw.arousal,
      confidence: raw.confidence == null ? 0.5 : raw.confidence
    };
    if (Array.isArray(raw.domain)) body.domain = raw.domain;
    if (raw.created) body.created = raw.created;
    if (raw.event_time) body.created = raw.event_time;
    return body;
  }

  function toBucketPatch(raw) {
    raw = raw || {};
    var body = {};
    if (raw.content != null) body.content = raw.content;
    if (raw.body != null) body.content = raw.body;
    if (raw.tags != null) body.tags = cleanTags(raw.tags) || [];
    if (raw.settled != null) body.settled = !!raw.settled;
    else if (raw.resolved != null) body.settled = !!raw.resolved;
    else if (raw.internalized != null) body.settled = !!raw.internalized;
    else if (raw.digested != null) body.settled = !!raw.digested;
    if (raw.noise != null) body.settled = !!raw.noise;
    if (raw.pinned != null) body.pinned = !!raw.pinned;
    if (raw.protected != null) body.pinned = !!raw.protected;
    if (raw.anchor != null) body.anchor = !!raw.anchor;
    return body;
  }

  function normalizeSearchRow(row) {
    row = row || {};
    var meta = row.metadata || {};
    var settled = !!(row.settled || row.resolved || row.internalized || row.digested || meta.settled || meta.resolved || meta.internalized || meta.digested);
    return {
      id: row.id,
      name: row.name || meta.name || row.id,
      type: row.type || meta.type || 'dynamic',
      score: typeof row.score === 'number' ? row.score : 0,
      domain: row.domain || meta.domain || [],
      tags: row.tags || meta.tags || [],
      valence: row.valence == null ? meta.valence : row.valence,
      arousal: row.arousal == null ? meta.arousal : row.arousal,
      settled: settled,
      resolved: settled,
      pinned: !!(row.pinned || meta.pinned),
      anchor: !!(row.anchor || meta.anchor),
      created: row.created || meta.created || '',
      last_active: row.last_active || meta.last_active || '',
      content_preview: row.content_preview || row.content || '',
      matched_in: row.matched_in || ['title', 'tags', 'content']
    };
  }

  async function similarFromNetwork(id, n) {
    try {
      var r = await _authedFetch('/api/network', { credentials: 'same-origin' });
      if (!r.ok) return { similar: [] };
      var d = await r.json();
      var nodes = {};
      (d.nodes || []).forEach(function (node) { nodes[node.id] = node; });
      var rows = [];
      (d.edges || []).forEach(function (edge) {
        var other = null;
        if (edge.source === id) other = edge.target;
        else if (edge.target === id) other = edge.source;
        if (other && nodes[other]) {
          rows.push({
            id: other,
            name: nodes[other].name || other,
            score: edge.similarity || edge.confidence || 0,
            relation_type: edge.relation_type || edge.kind || 'relates_to',
            reason: edge.reason || ''
          });
        }
      });
      rows.sort(function (a, b) { return (b.score || 0) - (a.score || 0); });
      return { similar: rows.slice(0, n || 5) };
    } catch (e) {
      return { similar: [] };
    }
  }

  async function strategyShape() {
    var r = await _authedFetch('/api/config', { credentials: 'same-origin' });
    if (!r.ok) return { merge_threshold: 75, max_recall: 5 };
    var cfg = await r.json();
    return {
      merge_threshold: cfg.merge_threshold == null ? 75 : cfg.merge_threshold,
      max_recall: cfg.recall && cfg.recall.limit ? cfg.recall.limit : 5
    };
  }

  window.fetch = async function (input, init) {
    var u = urlParts(input);
    var path = u.pathname;
    var method = methodOf(input, init);

    if (path === '/api/bucket/create' && method === 'POST') {
      return _authedFetch('/api/memories', jsonInit(init, 'POST', toMemoryCreate(readBody(init))));
    }

    var updateMatch = path.match(/^\/api\/bucket\/([^/]+)\/update$/);
    if (updateMatch && method === 'POST') {
      var patch = toBucketPatch(readBody(init));
      if (Object.keys(patch).length === 0) {
        return jsonResponse({ ok: true, status: 'noop', id: decodeURIComponent(updateMatch[1]) });
      }
      return _authedFetch('/api/bucket/' + updateMatch[1], jsonInit(init, 'PATCH', patch));
    }

    var similarMatch = path.match(/^\/api\/bucket\/([^/]+)\/similar$/);
    if (similarMatch && method === 'GET') {
      return jsonResponse(await similarFromNetwork(decodeURIComponent(similarMatch[1]), Number(u.searchParams.get('n') || 5)));
    }

    if (path === '/api/search' && method === 'GET') {
      var searchRes = await _authedFetch(input, init);
      if (!searchRes.ok) return searchRes;
      var searchData = await searchRes.clone().json().catch(function () { return null; });
      if (Array.isArray(searchData)) {
        var hits = searchData.map(normalizeSearchRow);
        return jsonResponse({ query: u.searchParams.get('q') || '', keyword_hits: hits, vector_hits: [] });
      }
      return searchRes;
    }

    if (/^\/api\/config\/api(?:\/|$)/.test(path)) {
      return _authedFetch(input, init);
    }
    if (path === '/api/config/strategy' && method === 'GET') {
      return _authedFetch(input, init);
    }
    if (path === '/api/config/strategy' && method === 'POST') {
      return _authedFetch(input, init);
    }

    if (path === '/api/decay-config' || path === '/api/scoring-config') {
      return _authedFetch(input, init);
    }
    if (path === '/api/decay-config/reset' || path === '/api/scoring-config/reset') {
      return _authedFetch(input, init);
    }
    if (path === '/api/prompts-config') {
      return _authedFetch(input, init);
    }
    if (path === '/api/prompts-config/reset' || path === '/api/prompts-config/align-upstream') {
      return _authedFetch(input, init);
    }

    if (/^\/api\/import(?:\/|$)/.test(path)) {
      return _authedFetch(input, init);
    }

    if (/^\/api\/trash(?:\/|$)/.test(path)) {
      return _authedFetch(input, init);
    }

    if (/^\/api\/bucket\/[^/]+\/(delete|restore|purge|redehydrate|redehydrate-commit|merge-preview|merge-commit)$/.test(path)) {
      return _authedFetch(input, init);
    }

    if (path === '/api/mood-evoke') {
      return jsonResponse({ text: '', narrative: '', sources: [] });
    }
    if (path === '/api/hit-stats') {
      return _authedFetch(input, init);
    }
    if (path === '/api/recent-searches') {
      return _authedFetch(input, init);
    }

    return _authedFetch(input, init);
  };
})();
