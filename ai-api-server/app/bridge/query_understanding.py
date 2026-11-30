"""
検索語の前処理: 用語集(同義語グループ)による展開と、対象エンティティの推定。

なぜ必要か:
  レガシーの値はコード値・社内用語(Status:キャンセル / Industry:建設業)で入っているが、利用者は
  「取り消された受注」「建築業のお客様」と聞く。擬似埋め込み(閉域の既定)では言い換えが効かず、
  実埋め込みでも社内固有の略語・コード値は外しやすい。これは検索アルゴリズムの問題ではなく
  「データの意味」が欠けている問題なので、導入先ごとの用語集(データ辞書)として宣言で持つ。

  glossary:                         # 同義語グループ。先頭 = データ上の値(正規形)、2 つ目以降 = 利用者の言い方
    - [キャンセル, 取り消し, 取消, 中止]
    - [延滞, 滞納, 支払いが遅れ]

  別名のどれかが質問に含まれたら、正規形だけを検索語に足す。別名同士は足さない(「出荷完了」を
  足すと「完了」が「納品完了」に一致するように、別名の断片が他の値に当たってしまうため)。

  用語集の下書きは scripts/gen_data_dictionary.py がコード値の一覧から作る(人が別名を足す)。

エンティティ推定:
  質問に「請求」「受注」などエンティティの label の語が含まれていれば、そのエンティティの文書を
  優先する。ただし label 以外の語でも一致した文書だけ(「取引先」だけ一致した顧客を上げない)。
  閲覧可否の判定はここでは一切しない(retriever の ACL 前置フィルタの後で順位だけ変える)。
"""
from __future__ import annotations

from dataclasses import dataclass, field


def _norm_groups(raw) -> list[tuple[str, ...]]:
    groups: list[tuple[str, ...]] = []
    for g in raw or []:
        if isinstance(g, dict):  # {terms: [...]} 形式も許す
            g = g.get("terms") or []
        if isinstance(g, str):
            g = g.split()
        terms = tuple(dict.fromkeys(str(t).strip() for t in g if str(t).strip()))
        if len(terms) >= 2:
            groups.append(terms)
    return groups


@dataclass
class QueryPlan:
    original: str
    expanded: str                      # BM25 に渡す(元の質問 + 同義語)
    expansions: list[str] = field(default_factory=list)
    entity_hints: set[str] = field(default_factory=set)
    content_query: str = ""            # label 語を除いた質問(エンティティ優先の条件判定用)


class QueryUnderstanding:
    def __init__(self, glossary=None, entity_labels: dict[str, list[str]] | None = None):
        self.groups = _norm_groups(glossary)
        # label 語 → エンティティ名。長い語から当てる(「請求書」を「請求」より先に)
        self.label_words: list[tuple[str, str]] = sorted(
            ((w, ent) for ent, words in (entity_labels or {}).items() for w in words if w),
            key=lambda x: -len(x[0]))

    def plan(self, query: str) -> QueryPlan:
        q = query or ""
        added: list[str] = []
        for g in self.groups:
            canonical = g[0]
            if canonical not in q and canonical not in added and any(t in q for t in g[1:]):
                added.append(canonical)
        expanded = q if not added else f"{q} {' '.join(added)}"
        hints: set[str] = set()
        # 同義語で足した語(「オーダー」→「受注」)もエンティティ推定に使う
        content = expanded
        for w, ent in self.label_words:
            if w in content:
                hints.add(ent)
                content = content.replace(w, " ")
        return QueryPlan(q, expanded, added, hints, content)

    def describe(self) -> dict:
        return {"glossary_groups": len(self.groups), "label_words": len(self.label_words)}
