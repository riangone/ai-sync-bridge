#!/usr/bin/env python3
"""landing/ を配備プロファイルの公開パスに合わせて書き出す。

標準構成では landing/ をそのまま配信する(ルート直下・ERP は /erp)。
同一ドメインに複数版を並べる配備(例: A2A 版を /a2a/、その ERP を /a2a-erp)では、
landing の絶対リンク・canonical・sitemap をそのパスに付け替えたコピーを landing/_site/ に作り、
Caddy はそちらを配信する。原本は書き換えない(以前は本番の作業ツリーを直接編集していた)。

書き換えるのは次だけ(他サービスの /crm/ /logistics/ 等には触れない):
  - landing/ に実在するファイル・ルート("/")を指すリンク → <prefix>/...
  - /erp/... → <erp_path>/...
  - 上記を指す <origin>/... の絶対 URL
"""
from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEXT_SUFFIXES = {".html", ".xml", ".txt", ".js", ".json", ".css", ".webmanifest"}


def parse_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        k, _, v = line.partition("=")
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        env[k.strip()] = v
    return env


def build_rewriter(src: Path, origin: str, prefix: str, erp_path: str):
    top = sorted({p.name for p in src.iterdir() if not p.name.startswith((".", "_"))}, key=len, reverse=True)
    names = "|".join(re.escape(n) for n in top)
    o = re.escape(origin.rstrip("/"))
    # 絶対 URL: <origin>/erp/... / <origin>/ / <origin>/<landing 内のファイル>
    abs_erp = re.compile(rf"{o}/erp(?=[/\"'<?#\s])")
    abs_landing = re.compile(rf"{o}/(?=(?:{names})(?![\w.-])|[\"'<\s])")
    # 相対(ルート起点)リンク: href="/erp/..." / href="/" / href="/<landing 内のファイル>"
    rel_erp = re.compile(r"""(\b(?:href|src|action)=["'])/erp(?=[/"'?#])""")
    rel_landing = re.compile(rf"""(\b(?:href|src|action)=["'])/(?=(?:{names})(?![\w.-])|["'?#])""")

    def rewrite(text: str) -> str:
        if erp_path != "/erp":
            text = abs_erp.sub(origin.rstrip("/") + erp_path, text)
            text = rel_erp.sub(lambda m: m.group(1) + erp_path, text)
        if prefix:
            text = abs_landing.sub(origin.rstrip("/") + prefix + "/", text)
            text = rel_landing.sub(lambda m: m.group(1) + prefix + "/", text)
        return text

    return rewrite


def render(src: Path, dst: Path, origin: str, prefix: str, erp_path: str) -> int:
    rewrite = build_rewriter(src, origin, prefix, erp_path)
    tmp = dst.with_name(dst.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    changed = 0
    for f in sorted(src.rglob("*")):
        rel = f.relative_to(src)
        if rel.parts[0].startswith("_") or any(p.startswith(".") for p in rel.parts):
            continue
        out = tmp / rel
        if f.is_dir():
            out.mkdir(parents=True, exist_ok=True)
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        if f.suffix.lower() in TEXT_SUFFIXES:
            text = f.read_text(encoding="utf-8")
            new = rewrite(text)
            changed += new != text
            out.write_text(new, encoding="utf-8")
        else:
            shutil.copy2(f, out)
    # 配信中のディレクトリを途中状態にしないよう、作り終えてから入れ替える
    if dst.exists():
        old = dst.with_name(dst.name + ".old")
        if old.exists():
            shutil.rmtree(old)
        dst.rename(old)
        tmp.rename(dst)
        shutil.rmtree(old)
    else:
        tmp.rename(dst)
    return changed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", help="ops/deploy/<profile>.env から値を読む")
    ap.add_argument("--origin")
    ap.add_argument("--prefix", help="landing の公開パス(例: /a2a)。ルート直下なら空")
    ap.add_argument("--erp-path", help="ERP 画面の公開パス(既定 /erp)")
    ap.add_argument("--src", default=str(ROOT / "landing"))
    ap.add_argument("--out", default=str(ROOT / "landing" / "_site"))
    a = ap.parse_args(argv)

    env = parse_env(ROOT / "ops" / "deploy" / f"{a.profile}.env") if a.profile else {}
    origin = a.origin or env.get("AISB_PUBLIC_ORIGIN") or "https://aisync.0101.click"
    prefix = (a.prefix if a.prefix is not None else env.get("AISB_LANDING_PREFIX", "")).rstrip("/")
    erp_path = (a.erp_path or env.get("AISB_ERP_UI_PATH") or "/erp").rstrip("/")
    for label, v in (("prefix", prefix), ("erp-path", erp_path)):
        if v and not re.fullmatch(r"/[A-Za-z0-9/_-]+", v):
            print(f"invalid {label}: {v}", file=sys.stderr)
            return 2

    n = render(Path(a.src), Path(a.out), origin, prefix, erp_path)
    print(f"rendered {a.src} -> {a.out} (prefix={prefix or '/'}, erp={erp_path}, files changed={n})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
