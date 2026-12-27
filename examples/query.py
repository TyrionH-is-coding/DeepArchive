"""从本机读取检索结果和变化序号。只向本机回环地址发送只读令牌。"""

import argparse
import json
from pathlib import Path

import httpx


def fetch(client, route, **parameters):
    r = client.get("/v1/" + route, params={k: v for k, v in parameters.items() if v is not None})
    if r.status_code == 410:
        raise RuntimeError("游标已失效，请从首屏重新同步")
    r.raise_for_status()
    return r.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?", default="星野 数学")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--term")
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--token-file", type=Path, help="资料目录中的 state/reader.token")
    args = parser.parse_args()
    path = args.token_file
    if not path:
        from deeparchive.storage import location

        path = location() / "state/reader.token"
    if not 1 <= args.port <= 65535:
        parser.error("端口号不合法")
    reader = path.read_text(encoding="ascii").strip()
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}",
        trust_env=False,
        follow_redirects=False,
        headers={"Authorization": "Bearer " + reader},
        timeout=60,
    ) as client:
        page = fetch(client, "search", q=args.query, term=args.term, limit=5)
        print(json.dumps(page, ensure_ascii=False, indent=2))
        if page["items"]:
            ident = page["items"][0]["id"]
            print(json.dumps(fetch(client, "items/" + ident), ensure_ascii=False, indent=2))
            print(
                json.dumps(fetch(client, "items/" + ident + "/relations"), ensure_ascii=False, indent=2)
            )
        summary = fetch(client, "coverage", term=args.term)
        print(
            "已核目录应收",
            summary["denominator"],
            "已核验 PDF",
            summary["verified_pdf"],
            summary["confidence"],
        )
        changes = fetch(client, "changes", after=args.after, limit=20)
        print("本批事件", len(changes["changes"]), "下一次 --after", changes["cursor"])


if __name__ == "__main__":
    main()
