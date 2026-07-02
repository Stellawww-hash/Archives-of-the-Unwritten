# dashboard.html 现在是 React 页 + v2/ 资产的架构（/assets/* 等路由由 server.py
# 映射到 v2/），老巨石 dashboard 的内部实现断言已随架构一起消失——那批测试在本仓
# 从 initial commit 起就没有过保护对象。这里只保护新架构里真实会坏的东西：
# 命名、页面引用的本地资产不断链、根级资产必须在 _V2_ROOT_ASSETS 路由白名单里。

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _shell() -> str:
    return (ROOT / "dashboard.html").read_text(encoding="utf-8")


def _local_refs(html: str) -> list[str]:
    # src="./x" / href="./x" 形式的本地引用，去掉 ?v= 缓存参数
    return [m.split("?", 1)[0] for m in re.findall(r'(?:src|href)="\./([^"]+)"', html)]


def test_dashboard_keeps_archive_name():
    html = _shell()

    assert "<title>Archives of the Unwritten</title>" in html
    assert "Ombre Brain" not in html


def test_dashboard_local_asset_refs_all_exist_in_v2():
    refs = _local_refs(_shell())

    assert refs, "页面应引用本地资产（一个都没解析到说明正则或页面结构变了）"
    missing = [ref for ref in refs if not (ROOT / "v2" / ref).is_file()]
    assert missing == [], f"页面引用了 v2/ 里不存在的资产: {missing}"


def test_dashboard_root_level_refs_are_in_route_whitelist():
    # ./xxx.js 相对 /dashboard 解析到根路径，只有 _V2_ROOT_ASSETS 白名单里的
    # 文件有路由；页面新增根级引用而忘了加白名单会直接 404。
    import server

    root_refs = [ref for ref in _local_refs(_shell()) if "/" not in ref]

    assert root_refs, "页面应有根级资产引用（auth-token.js 等）"
    unrouted = [ref for ref in root_refs if ref not in server._V2_ROOT_ASSETS]
    assert unrouted == [], f"根级引用不在 _V2_ROOT_ASSETS 白名单，会 404: {unrouted}"
