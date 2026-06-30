"""手动同步导入：把记忆包导进一个 ombre 实例。

支持两种输入：
1. dashboard「导出记忆包」下载的 JSON（ombre-export/1）：
   按原 id 幂等导入（已存在则更新），并同步记忆边。
2. 简易 --- 分条文本（每晚记忆条目用）：
   ---
   tags: relationship_event
   importance: 6
   ---
   2026-06-10, 正文……

   每条以单独一行 --- 开头。开头的 key: value 行（tags/importance/
   name/type/valence/arousal/domain）当 header，遇到第一行不像
   header 的内容就自动当正文开始；header 和正文之间的 --- 可写可不写。
   注意：正文里不要出现单独成行的 ---，正文第一行也别恰好写成
   "tags: ..." 这种 header 样式。

用法：
   python scripts/import_entries.py 记忆包.json
   python scripts/import_entries.py 今晚的条目.txt --url http://127.0.0.1:18001
密码顺序：--password > 环境变量 OMBRE_DASHBOARD_PASSWORD > 交互输入。
只用标准库，不需要装依赖。
"""
import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

HEADER_KEYS = {"name", "title", "tags", "importance", "type", "valence", "arousal", "domain"}


def build_opener():
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def post_json(opener, url, payload, method="POST"):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "ignore") or "{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8", "ignore") or "{}")
        except Exception:
            body = {}
        return e.code, body


def login(opener, base, password):
    status, body = post_json(opener, base + "/auth/login", {"password": password})
    if status != 200:
        sys.exit("登录失败（HTTP %s）：%s" % (status, body.get("error", "")))


def parse_simple_text(text):
    """解析 --- 分条格式，返回 entry dict 列表。"""
    entries = []
    lines = text.splitlines()
    n = len(lines)
    i = 0
    while i < n:
        if lines[i].strip() != "---":
            i += 1
            continue
        i += 1
        header = {}
        content_lines = []
        in_header = True
        while i < n and lines[i].strip() != "---":
            line = lines[i]
            stripped = line.strip()
            if in_header:
                if not stripped:
                    i += 1
                    continue
                key, sep, value = stripped.partition(":")
                if sep and key.strip().lower() in HEADER_KEYS:
                    header[key.strip().lower()] = value.strip()
                    i += 1
                    continue
                in_header = False
            content_lines.append(line)
            i += 1
        if in_header and i < n and lines[i].strip() == "---":
            # header 结束符，跳过后继续收正文
            i += 1
            while i < n and lines[i].strip() != "---":
                content_lines.append(lines[i])
                i += 1
        content = "\n".join(content_lines).strip()
        if content:
            entries.append({"header": header, "content": content})
    return entries


def entry_to_body(entry):
    header = entry["header"]
    content = entry["content"]
    title = header.get("name") or header.get("title") or content.replace("\n", " ")[:24]
    body = {"title": title, "content": content, "source": "import"}
    if header.get("tags"):
        body["tags"] = [t.strip() for t in header["tags"].replace("，", ",").split(",") if t.strip()]
    if header.get("domain"):
        body["domain"] = [d.strip() for d in header["domain"].replace("，", ",").split(",") if d.strip()]
    if header.get("type") in {"dynamic", "permanent", "feel"}:
        body["type"] = header["type"]
    for key in ("importance",):
        if header.get(key):
            try:
                body[key] = int(header[key])
            except ValueError:
                pass
    for key in ("valence", "arousal"):
        if header.get(key):
            try:
                body[key] = float(header[key])
            except ValueError:
                pass
    return body


def bucket_to_body(item):
    meta = item.get("metadata") or {}
    body = {
        "id": item.get("id"),
        "title": meta.get("name") or str(item.get("id")),
        "content": item.get("content") or "",
        "source": meta.get("source") or "import",
    }
    direct = ("tags", "domain", "importance", "valence", "arousal", "confidence",
              "pinned", "anchor", "resolved",
              "created", "last_active", "updated_at")
    for key in direct:
        if meta.get(key) is not None:
            body[key] = meta[key]
    if meta.get("type") in {"dynamic", "permanent", "feel"}:
        body["type"] = meta["type"]
    return body


def main():
    parser = argparse.ArgumentParser(description="导入记忆包到 ombre 实例")
    parser.add_argument("file", help="JSON 记忆包或 --- 分条文本")
    parser.add_argument("--url", default="http://127.0.0.1:18001", help="目标实例地址")
    parser.add_argument("--password", default="", help="dashboard 密码")
    args = parser.parse_args()

    base = args.url.rstrip("/")
    password = args.password or os.environ.get("OMBRE_DASHBOARD_PASSWORD") or getpass.getpass("dashboard 密码：")
    with open(args.file, encoding="utf-8") as f:
        raw = f.read()

    bodies = []
    edges = []
    try:
        pack = json.loads(raw)
    except json.JSONDecodeError:
        pack = None
    if isinstance(pack, dict) and str(pack.get("format", "")).startswith("ombre-export/"):
        bodies = [bucket_to_body(item) for item in pack.get("buckets") or []]
        edges = pack.get("edges") or []
    else:
        bodies = [entry_to_body(e) for e in parse_simple_text(raw)]

    if not bodies and not edges:
        sys.exit("没解析出任何条目——检查文件格式。")

    opener = build_opener()
    login(opener, base, password)

    ok = fail = 0
    for body in bodies:
        if not (body.get("content") or "").strip():
            continue
        status, resp = post_json(opener, base + "/api/memories", body)
        if status == 200:
            ok += 1
            print("[%s] %s" % (resp.get("status", "ok"), resp.get("id", body.get("title", ""))))
        else:
            fail += 1
            print("[失败 %s] %s：%s" % (status, body.get("title", ""), resp.get("error", "")), file=sys.stderr)

    edge_ok = edge_fail = 0
    for edge in edges:
        status, resp = post_json(opener, base + "/api/edges", edge)
        if status == 200:
            edge_ok += 1
        else:
            edge_fail += 1
            print("[边失败 %s] %s→%s：%s" % (
                status, edge.get("source", ""), edge.get("target", ""),
                resp.get("error", "")), file=sys.stderr)

    print("\n完成：记忆 %d 成功 / %d 失败；边 %d 成功 / %d 失败"
          % (ok, fail, edge_ok, edge_fail))
    if fail or edge_fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
