"""Zenn 用 Markdown (docs/zenn-a2a-*.md) から公開 HTML (landing/*.html) の本文を再生成する。

既存 HTML の <head>・ナビ・投票ボックス・スクリプトはそのまま残し、<main> 直後〜投票ボックス直前だけを差し替える。
使い方: python ops/build_zenn_html.py   （要: pip install markdown）
"""
import html
import re
import sys
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parent.parent
PAGES = [
    "zenn-a2a-tech-experiments",
    "zenn-a2a-idea-retrospective",
    "zenn-a2a-scrap-log",
    # "zenn-a2a-pets-town",  # 非公開保留中
]


def split_front_matter(text: str) -> tuple[dict, str]:
    meta: dict = {}
    if text.startswith("---\n"):
        head, _, body = text[4:].partition("\n---\n")
        for line in head.splitlines():
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip().strip('"')
        return meta, body
    return meta, text


def md_to_html(body: str) -> str:
    blocks: list[str] = []

    def stash(fragment: str) -> str:
        blocks.append(fragment)
        return f"\n\nZENNBLOCK{len(blocks) - 1}END\n\n"

    # mermaid は描画用 div に退避
    body = re.sub(
        r"```mermaid\n(.*?)```",
        lambda m: stash(f'<div class="mermaid">\n{html.escape(m.group(1), quote=False)}</div>'),
        body, flags=re.S,
    )
    # :::message ブロックは中身も Markdown として描画
    body = re.sub(
        r"^:::message\n(.*?)^:::\s*$",
        lambda m: stash(f'<div class="msg-box">\n{render(m.group(1))}\n</div>'),
        body, flags=re.S | re.M,
    )
    out = render(body)
    for i, frag in enumerate(blocks):
        out = out.replace(f"<p>ZENNBLOCK{i}END</p>", frag)
    return out


LIST_RE = re.compile(r"^(\s*)([-*]|\d+\.)\s")


def normalize_lists(text: str) -> str:
    """Zenn(CommonMark) 流の書き方を Python-Markdown 向けに寄せる。

    - 段落の直後に始まるリストの前に空行を入れる
    - 2 スペースのネストを 4 スペースに広げる
    """
    lines, out, in_code = text.split("\n"), [], False
    for line in lines:
        if line.startswith("```"):
            in_code = not in_code
        if not in_code:
            m = LIST_RE.match(line)
            if m:
                indent = len(m.group(1))
                line = " " * (indent * 2) + line.lstrip(" ")
                prev = out[-1] if out else ""
                if prev.strip() and not LIST_RE.match(prev) and not prev.startswith(" "):
                    out.append("")
        out.append(line)
    return "\n".join(out)


def render(text: str) -> str:
    out = markdown.markdown(normalize_lists(text), extensions=["tables", "fenced_code", "sane_lists"])
    out = out.replace("<li>[ ] ", "<li>☐ ").replace("<li>[x] ", "<li>☑ ")
    # Zenn と同様に裸の URL も自動リンク化
    out = re.sub(r"(?<=[\s（(])(https?://[^\s<）)]+)", r'<a href="\1">\1</a>', out)
    # 外部リンクは新しいタブで開く
    out = re.sub(r'<a href="(https?://[^"]+)">', r'<a href="\1" target="_blank" rel="noopener">', out)
    return out


def build(name: str) -> None:
    md_path = ROOT / "docs" / f"{name}.md"
    html_path = ROOT / "landing" / f"{name}.html"
    meta, body = split_front_matter(md_path.read_text(encoding="utf-8"))
    page = html_path.read_text(encoding="utf-8")
    start = page.index("<main>\n") + len("<main>\n")
    end = page.index('<section class="vote-box">')
    title = meta.get("title")
    if not title:
        m = re.match(r"^\s*#\s+(.+?)\s*\n+", body)
        if m:
            title = m.group(1).strip()
            body = body[m.end():]
        else:
            title = name
    content = f"<h1>{html.escape(title)}</h1>\n{md_to_html(body).strip()}\n"
    page = page[:start] + content + page[end:]
    page = re.sub(r"<title>.*?</title>", f"<title>{html.escape(title)}</title>", page, count=1, flags=re.S)
    html_path.write_text(page, encoding="utf-8")
    print(f"built {html_path.relative_to(ROOT)}")


if __name__ == "__main__":
    for n in sys.argv[1:] or PAGES:
        build(n)
