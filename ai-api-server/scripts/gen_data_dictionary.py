"""データ辞書・用語集の下書きを作る(FDE 現地作業用。読み取り専用)。

    cd ai-api-server
    .venv/bin/python scripts/gen_data_dictionary.py \\
        --profile ../demo-legacy-system/aisb_profile/bridge.yaml \\
        --source-dir /path/to/legacy/src \\        # 任意: 旧ソース(COBOL/VB/SQL...)の出現箇所
        --out ./dd                                 # dd/data_dictionary.md, .json, glossary_draft.yaml

    --llm を付けると、環境変数の AI プロバイダ(AISB_AI_PROVIDER / AISB_LLM_* 等)に
    **コード値の一覧だけ**を送り、別名の候補を出させる。行データ・個人名は送らない。

索引・同期カーソル・監査ログには一切書き込まない(store は一時ファイル)。
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import yaml  # noqa: E402

from app.bridge.data_dictionary import build_dictionary, glossary_yaml, to_markdown  # noqa: E402
from app.bridge.runtime import BridgeRuntime  # noqa: E402
from app.services.ai_client import MockProvider  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", required=True)
    ap.add_argument("--source-dir")
    ap.add_argument("--out", default="./data_dictionary")
    ap.add_argument("--llm", action="store_true", help="コード値の別名候補を LLM に出させる")
    args = ap.parse_args()

    with open(args.profile, encoding="utf-8") as f:
        profile = yaml.safe_load(f) or {}
    tmp = tempfile.mkdtemp(prefix="aisb_dd_")
    profile["store"] = {"path": os.path.join(tmp, "dd.db")}   # 本番の索引は触らない
    profile.pop("a2a", None)
    rt = BridgeRuntime(profile, embed=MockProvider().embed, embedder_id="ngram-hash-64",
                       default_store_path=profile["store"]["path"], profile_path=args.profile)
    complete = None
    if args.llm:
        from app.config import Settings
        from app.services.ai_client import build_ai_provider
        p = build_ai_provider(Settings())
        if p.name == "mock":
            print("AISB_AI_PROVIDER が mock のため --llm は無視します", file=sys.stderr)
        else:
            complete = p.complete
    d = asyncio.run(build_dictionary(rt, source_dir=args.source_dir, complete=complete))

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "data_dictionary.json"), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2, default=str)
    with open(os.path.join(args.out, "data_dictionary.md"), "w", encoding="utf-8") as f:
        f.write(to_markdown(d))
    with open(os.path.join(args.out, "glossary_draft.yaml"), "w", encoding="utf-8") as f:
        f.write(glossary_yaml(d["glossary_draft"]))
    errs = [e for e in d["entities"] if e["error"]]
    print(f"entities={len(d['entities'])} errors={len(errs)} code_values={len(d['glossary_draft'])} "
          f"llm={'on' if d['llm_used'] else 'off'} -> {args.out}")
    for e in errs:
        print(f"  ! {e['source']}/{e['entity']}: {e['error']}")
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(main())
