#!/usr/bin/env python3
"""Phase 2: 視覚化ポイント → 英文画像プロンプト

抽出した視覚化ポイント（excerpt + type + section）を画像生成モデル向けの
英文プロンプトに変換する。並列バッチ処理で高速化する。
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Optional

import anthropic

from utils import claude_query, parse_json_array
from job_control import JobCancelled, check_cancel
from subscription_runtime import SubscriptionUnavailable


# プロンプト・図解設計はASTRA（センテンスつくーると同方針）。
# 環境変数 PROMPTER_MODEL で変更可（例: claude-sonnet-4-6 で従来に戻す）。
CLAUDE_MODEL = os.environ.get("PROMPTER_MODEL", "").strip() or "gpt-6-astra"
BATCH_SIZE = 10  # 1 リクエストあたりのプロンプト数（並列バッチ）

# 世界観プリセット（①）: さゆみさんの手直し実績で最多だった
# 「人物が日本人風・背景が日本・¥表記」への対策。UIのプリセット選択で適用する。
WORLDVIEW_PRESETS = {
    "roshia": """
【ロシア解体新書 世界観（既定スタイル・全プロンプトに適用）】
※これは「画風・舞台のスタイル指定」であり情報の追加ではない。下の【必須ルール】9
（excerpt外の情報禁止）の**例外**として全プロンプトに適用する。
※ただし優先順位は **excerpt の明示 > この既定**。excerpt に国籍・舞台・通貨が
書かれている場合は必ず excerpt に従う（例: カダフィやリビアの側近はアラブ系の外見で
描く。「日本円にして◯◯円」とあればその金額だけ ¥ で描く）。
- 人物: excerpt から国籍・出身が読み取れる人物は**その民族的外見**で描く。
  読み取れない場合の既定はロシア/東欧系（"Russian / Eastern European (slavic) features" を明記）。
  無条件に日本人風の顔立ち・日本の学生服・日本のサラリーマンにするのは禁止
- 背景・街並み・室内: excerpt に舞台（国・都市）が明示されていれば**その土地の景観**。
  明示が無い場合の既定はロシア・旧ソ連圏（"Russian setting", "Soviet-era architecture",
  "Moscow cityscape" 等を明記）。無条件に日本の街並み・東京にするのは禁止
- 通貨・金額表現: excerpt に通貨が明示されていれば**その通貨の記号**を使う
  （ルーブル=₽、円=¥、ドル=$）。**1枚に複数の通貨が出る場合は、それぞれの金額に
  正しい記号を対応させる**（ルーブルと円の換算なら ₽ と ¥ を並べる。両方 ¥ や
  両方 ₽ にしない）。通貨の明示が無い金額の既定はルーブル ₽（その場合 ¥ は禁止）
【タイプ別の適用範囲（重要）】
- illustration / realphoto / map: 上記を適用。舞台がロシア（既定含む）のプロンプトは
  末尾に "Russian setting." を含む1文で書き切る。excerpt が別の国を明示する場合は
  その国の設定を末尾に書く（例: "Libyan setting."）
- diagram / chart: **背景は無地**（"plain solid light background" を明記）。
  ロシアの景観・街並みを図解の背景に入れることは**禁止**（読みやすさ優先）。
  適用するのは上記の通貨ルールと、人物アイコンを描く場合の外見のみ。
  末尾の1文は "Clean plain background, no scenery." にする
""",
}


NO_TEXT_BLOCK = """
【文字なし版（テロップ用・強制適用）】
このジョブは動画側でテロップを載せるため、**画像内の文字を全て禁止**する。
- ルール2・3の allowed_terms 例外は**無効**（allowed_terms に語があっても画像内に入れない）
- 全プロンプトに "No text in image. Purely visual, no labels, no numbers, no captions,
  no readable signage." を必ず含める
- 実写風でも、看板・標識の文字が読めない構図・ぼかしにする（"incidental signage must be illegible"）
"""


# 候補の出し方（2026-09-24）。single は従来どおり1案。
CANDIDATE_MODES = ("single", "pair", "mixed")
MAP_MODES = ("data", "ai")
TYPE_LABELS = {"diagram": "図解", "illustration": "イメージ画像", "realphoto": "実写風",
               "map": "地図", "chart": "グラフ"}

CANDIDATE_BLOCKS = {
    "pair": """
【候補を2案（同じ種類で構図違い）】
各項目について、同じ type のまま、構図・視点・見せ方がはっきり違う2案を作ること。
出力の各項目に "variants": [{"variant": "a", "prompt": "..."}, {"variant": "b", "prompt": "..."}] を入れ、
"prompt" には a と同じものを入れる。言い換えではなく、ディレクターが見比べて選べるほど見た目を変える
（例: 全体図とアップ、並べ方の違い、比喩の違い）。2案とも【必須ルール】をすべて守ること。
""",
    "mixed": """
【候補を型違いで2〜3案】
各項目について、その文に合う見せ方を種類違いで2〜3案作ること。種類は diagram（図解）/ illustration（イメージ画像）/
realphoto（実写風）/ map（地図）/ chart（グラフ）から選ぶ。1案目（a）は元の type にする。
- map は、位置関係（どこにあるか・どこと接するか・どこからどこへ）そのものが文の要点の項目だけ。
  国名・都市名が出てくるだけの項目（人物・会談・像・出来事が主役の文）では map を作らない。
  chart は、数値の比較・推移が文にある項目だけ。
- 出力の各項目に "variants": [{"variant": "a", "type": "diagram", "prompt": "..."},
  {"variant": "b", "type": "illustration", "prompt": "..."}] を入れる。"prompt" には a と同じものを入れる。
- どの案も【必須ルール】をすべて守ること。
""",
}

MAP_SPEC_BLOCK = """
【地図は実際の地図データで描く（type が map の項目・案）】
地図は画像AIで描かず、国境データから描く。map の項目・案では英文プロンプトの代わりに "map_spec" を出す。
国の形や位置は書かない（データから描くので不要）。
"map_spec": {
  "focus": ["RUS", "JPN"],
  "highlight": [{"a3": "RUS", "tone": "main"}, {"a3": "JPN", "tone": "warn"}],
  "labels": true,
  "label_overrides": {"CHN": "清"},
  "pins": [{"name": "旅順", "country": "CHN", "lon": 121.26, "lat": 38.81}],
  "arrows": [{"from": "RUS", "to": "旅順", "tone": "main"}]
}
- 項目に map_focus（地図で見せる位置関係）がある時は、その位置関係が一目で分かる範囲・強調・ピン・矢印にする。
- focus: 画面に収める国（ISO 3166-1 alpha-3、1〜8か国）。highlight: 強調する国と色
  （tone は main / compare / neutral / warn / attention）。
- 話の舞台が大国の一部（極東、黒海沿岸など）の時は、その大国を focus に入れず highlight だけにし、
  舞台の地点を pins で示す（画面は pins と周辺の国に合わせて決まる）。
- label_overrides: 国名を抜粋にある呼び方（例: 清、ソ連）に置き換える時だけ。抜粋に実在する語のみ。
- pins: 都市・地点（最大6）。name は抜粋に実在する語のみ。座標に確信がない地点は入れない。
- arrows: 国コードか pins の name を結ぶ（最大4）。
- excerpt に出てこない国・地名は入れない。国境は現代のもので、日本政府の立場で描く
  （北方領土・竹島・尖閣は日本、クリミアはウクライナ）。
- 南樺太（北緯50度以南）と千島列島（得撫島〜占守島）は帰属未定のため、どの国の色も塗られない
  （RUS を強調してもここは塗られない）。その地域そのものを示す時だけ highlight に入れる：
  南樺太は "XSS"、千島列島は "XKR"（別々に指定できる。日露戦争で割譲されたのは南樺太だけ）。
- 国名が抜粋に無く、海・海峡・半島・航路だけが出てくる時（例: 黒海から地中海へ）は、focus と highlight を
  空にし、pins にその海・海峡の名前（抜粋にある語）と代表地点の座標を入れ、arrows で pins を結ぶ。
- 強調する国と同じ名前のピン（例: ロシア）は作らない。国から出る矢印は、from / to に国コードを書く。
"""


def _build_user_block(user_instructions: str) -> str:
    if not user_instructions.strip():
        return ""
    return f"""
【ユーザーからの画像指示（最優先で従うこと）】
{user_instructions.strip()}
"""


def generate_prompts_batch(
    client: anthropic.Anthropic,
    excerpts_batch: list,
    title: str,
    user_instructions: str = "",
    worldview_preset: str = "",
    no_text_mode: bool = False,
    candidate_mode: str = "single",
    map_mode: str = "ai",
    cancel_check=None,
) -> list:
    """1 バッチ（10 件程度）の視覚化ポイントを英文プロンプト化"""
    user_block = _build_user_block(user_instructions)
    worldview_block = WORLDVIEW_PRESETS.get((worldview_preset or "").strip(), "")
    if no_text_mode:
        worldview_block = worldview_block + NO_TEXT_BLOCK
    candidate_block = CANDIDATE_BLOCKS.get(candidate_mode, "")
    use_map_spec = map_mode == "data" and (candidate_mode == "mixed"
                                           or any(ex.get("type") == "map" for ex in excerpts_batch))
    extra_block = candidate_block + (MAP_SPEC_BLOCK if use_map_spec else "")
    extra_fields = ""
    if candidate_block:
        extra_fields += '\n    "variants": [（上の【候補】の指示どおり。案ごとに variant・（型違いは type）・prompt または map_spec）],'
    if use_map_spec:
        extra_fields += '\n    "map_spec": {（type が map の項目だけ。上の【地図】の形式）},'
    excerpts_json = json.dumps(excerpts_batch, ensure_ascii=False, indent=2)

    system = (
        "You are a visual director who converts Japanese manuscript excerpts "
        "into precise English image prompts for an image generation AI. "
        "Each prompt MUST faithfully represent its source excerpt, and ONLY that excerpt — "
        "never mix content from the other items in the batch. "
        "If a standing worldview style block is provided, it is a MANDATORY style layer for "
        "EVERY prompt (character appearance, setting, currency style): apply it even though "
        "those style terms do not appear in the excerpt — style is not 'extra information' "
        "and never conflicts with source fidelity. "
        "Return only a JSON array. No markdown, no commentary."
    )

    query = f"""以下は動画原稿「{title}」から抽出した{len(excerpts_batch)}個の視覚化ポイントです。
各項目に**厳密に対応する**英文画像プロンプトを作成してください。

視覚化ポイント:
{excerpts_json}
{user_block}{worldview_block}{extra_block}

【必須ルール】
1. プロンプトは英語で記述（画像生成モデル向け）
2. **画像内テキストの厳格制約**: もし画像内に日本語テキストを入れる場合、**allowed_terms に登場する語句のみ**使うこと。それ以外の地名・人名・数値・補足ラベルは**絶対に追加しない**。
3. allowed_terms が**空の場合でも**、excerpt 内に実在する固有名詞・数値・年代があれば、
   その中から**1〜3語を画像内ラベルとして必ず使う**（excerpt に無い語は絶対禁止）。
   使った語は出力 JSON の "used_labels" に原文ママで列挙すること。
   excerpt にも適切な語が無い場合のみ、画像内テキストなし（"no text in image" と明記）
4. 画像にタイトル文字は不要（"no title text", "no heading" を明記）
5. **16:9 横長**（"16:9 aspect ratio, landscape orientation"）
6. **シンプルでわかりやすい**仕上がり（情報過多にしない）
7. 内容に応じてイラストのタッチを変える:
   - illustration: 水彩風 / フラット / 線画 / 切り絵 / 3D風 / コミック風 / ミニマルから最適なものを選ぶ
   - realphoto: **実写風の写真**（photorealistic photograph, documentary quality）。都市・建物・施設・
     インフラ・事件・戦争・人々の生活など物理的シーンをリアルな写真として描く。イラストにしないこと
   - map: 航空写真風（aerial / satellite imagery style）。**地名ラベルは allowed_terms にあるもののみ**、なければラベルなし
   - diagram: 概念図・フロー図（矢印とボックス、3〜5要素まで）
   - chart: 棒グラフ・円グラフ・推移グラフ（要素は3〜5個まで、数値は **allowed_terms にあるもののみ**）
8. カラフル可（パステル・ビビッド・モノトーンなど自由）
9. **excerpt と allowed_terms に登場しない情報は絶対にプロンプトに含めない**（推測・補完・常識補足はすべて禁止）。
   ただし【世界観】ブロックがある場合、その**スタイル指定（人物の外見・舞台・通貨表現）だけは例外**で、
   全プロンプトに必ず適用する（スタイルは「情報」ではない）
10. 各プロンプトは互いに**異なるビジュアル**にする（同じ構図の連発禁止）
11. **シーン混入の禁止**: 各プロンプトは**その項目（index）の excerpt だけ**から作る。
    バッチ内の他の項目は「別のシーン」であり文脈ではない。他項目の人物・地名・数値・
    キーワードを混ぜたら不合格
12. **フロー・矢印の順序を明示**（diagram / フローを含む画像すべて）:
    - excerpt に書かれた因果・時系列の順序どおりに要素を並べ、**矢印の始点と終点を
      英語で書き切る**こと（例: "left-to-right flow: A → B → C", "arrow FROM the factory
      TO the store"）。「AがBになる」なら矢印は必ず A→B（逆向きは不合格）
    - 順序が excerpt から読み取れない場合は、矢印を使わない構図（並置・対比）にする

【画像内テキストの記述例】
- allowed_terms = ["東京", "100億円"] の場合:
  "The only Japanese text allowed in this image is exactly: 東京, 100億円. Do NOT add any other text, labels, numbers, or annotations."
- allowed_terms = [] の場合:
  "No text in image. Purely visual, no labels, no numbers, no captions."

【出力JSON形式】
JSON配列のみで返すこと（マークダウン禁止）:
[
  {{
    "index": (元のindexをそのまま使う),
    "prompt": "英語プロンプト（上記テキスト制約を必ず含めること）",
    "section": "セクション名",
    "excerpt": "元の抜粋（そのまま）",
    "type": "元のtype（そのまま）",
    "keypoint": "元のkeypoint（そのまま）",
    "allowed_terms": (元のallowed_termsをそのまま),{extra_fields}
    "used_labels": ["画像内ラベルに使った語（excerpt内の原文ママのみ・無ければ空配列）"]
  }}
]

必ず{len(excerpts_batch)}個出力すること（順序は入力と同じ）。"""

    result = claude_query(client, query, system, max_tokens=8000, model=CLAUDE_MODEL, cancel_check=cancel_check)
    prompts = parse_json_array(result)

    # 入力の excerpt 情報をマージ（プロンプト生成側で抜けても保持）
    types = {ex.get("index"): ex.get("type") for ex in excerpts_batch}
    prompts_by_index = {_number(p.get("index")): p for p in prompts
                        if isinstance(p, dict) and _drawable(p, types.get(_number(p.get("index"))), map_mode)}
    merged = []
    for ex in excerpts_batch:
        idx = ex.get("index")
        if idx in prompts_by_index:
            p = prompts_by_index[idx]
            p["index"] = idx
            # 入力フィールドで補完（allowed_terms は入力側を必ず優先 = ハルシネーション排除）
            p.setdefault("section", ex.get("section", ""))
            p.setdefault("excerpt", ex.get("excerpt", ""))
            p.setdefault("type", ex.get("type", "illustration"))
            p.setdefault("keypoint", ex.get("keypoint", ""))
            for key in ("map_focus", "map_alt", "map_limited"):  # 抽出段の判断を画面と作り直しへ引き継ぐ
                if ex.get(key):
                    p[key] = ex[key]
            ex_terms = ex.get("allowed_terms", [])
            if not ex_terms:
                # 安全網: 抽出段で allowed_terms が欠けても（大量件数時の出力切り詰め等）、
                # プロンプト側が excerpt から選んだラベルを機械検証して採用する。
                # excerpt の部分文字列であることを検証するのでハルシネーションは混入しない。
                exc = ex.get("excerpt", "") or ""
                ex_terms = [s for s in (p.get("used_labels") or [])
                            if isinstance(s, str) and s.strip() and s in exc][:3]
            p["allowed_terms"] = ex_terms  # 元データ優先 + 検証済みラベルで補完
            if no_text_mode:
                p["no_text"] = True  # generator 側の最終テキスト方針にも波及させる
            merged.append(p)
        else:
            merged.append(_simple_design(ex, no_text_mode))
    return merged


def _number(value):
    """項目の番号。AI が "1" のように文字で返しても、番号として読む（読めなければ None）。"""
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _drawable(design: dict, kind, map_mode: str) -> bool:
    """返ってきた設計に、描ける指示が入っているか。指示が空の物は、返っていないのと同じに扱って頼み直す。
    地図データで描く地図の項目・案だけは、英文ではなく map_spec が要る。"""
    variants = design.get("variants")
    for one in [design, *(variants if isinstance(variants, list) else [])]:
        if not isinstance(one, dict):
            continue
        if map_mode == "data" and (one.get("type") or design.get("type") or kind) == "map":
            ready = one.get("map_spec")
        else:
            ready = isinstance(one.get("prompt"), str) and one["prompt"].strip()
        if ready:
            return True
    return False


def _simple_design(ex: dict, no_text_mode: bool) -> dict:
    """設計が返らなかった1件の、抜粋だけの簡単な指示（テキストなし安全モード）。"""
    t = ex.get("type", "illustration")
    if t == "map":  # どの国・どの地点かの指定が無いので、地図は描けない。代わりの種類で描く
        t = ex.get("map_alt") or "illustration"
    return {
        "index": ex.get("index"),
        "prompt": (
            f"A {t} representing: {(ex.get('excerpt') or '')[:100]}. "
            "Simple, clear visual style. "
            "No text in image. Purely visual, no labels, no numbers. "
            "No title text. 16:9 landscape orientation."
        ),
        "section": ex.get("section", ""),
        "excerpt": ex.get("excerpt", ""),
        "type": t,
        "keypoint": ex.get("keypoint", ""),
        "allowed_terms": ex.get("allowed_terms", []),
        "fallback": True,  # ASTRA の設計が返らなかった印（1枚の作り直しはこの印で止める・画面にも断り書きを出す）
        **({"no_text": True} if no_text_mode else {}),
    }


def generate_all_prompts(
    client: anthropic.Anthropic,
    excerpts: list,
    title: str,
    user_instructions: str = "",
    worldview_preset: str = "",
    no_text_mode: bool = False,
    max_workers: int = 5,
    log: Optional[Callable] = None,
    candidate_mode: str = "single",
    map_mode: str = "ai",
    cancel_check=None,
) -> list:
    """全視覚化ポイントを並列バッチで英文プロンプト化"""
    log = log or (lambda *a, **kw: None)
    candidate_mode = candidate_mode if candidate_mode in CANDIDATE_MODES else "single"
    map_mode = map_mode if map_mode in MAP_MODES else "ai"
    if candidate_mode != "single":
        log("prompter", {"pair": "候補: 同じ種類で構図違いの2案", "mixed": "候補: 型違いで2〜3案"}[candidate_mode])
    if map_mode == "data":
        log("prompter", "地図: 画像AIを使わず、実際の地図データで描く")

    log("prompter", f"{len(excerpts)} 件を {-(-len(excerpts) // BATCH_SIZE)} バッチに分割（同時 {max_workers} 並列 / モデル {CLAUDE_MODEL}）")
    if (worldview_preset or "").strip() in WORLDVIEW_PRESETS:
        log("prompter", f"世界観プリセット適用: {worldview_preset}（人物・背景・通貨を強制指定）")
    else:
        log("prompter", "世界観プリセット: なし（画面に選択欄が無い場合はページを再読み込み）")
    if no_text_mode:
        log("prompter", "文字なし版（テロップ用）: ON — 画像内テキストを全面禁止")

    answers = {}      # 番号 → 返ってきた設計
    unavailable = []  # AI が使えなかった時の例外

    def ask(items):
        """items を10件ずつの束で頼み、返った設計を answers に入れる。"""
        batches = [items[i:i + BATCH_SIZE] for i in range(0, len(items), BATCH_SIZE)]
        completed = 0
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(generate_prompts_batch, client, batch, title,
                                user_instructions, worldview_preset, no_text_mode,
                                candidate_mode, map_mode, cancel_check): number
                for number, batch in enumerate(batches, 1)
            }
            for future in as_completed(futures):
                if future.cancelled():
                    continue
                try:
                    check_cancel(cancel_check)
                    results = future.result()
                    answers.update({r.get("index"): r for r in results if not r.get("fallback")})
                    completed += 1
                    log("prompter", f"バッチ {completed}/{len(batches)} 完了（{len(results)} 件）")
                except JobCancelled:
                    for pending in futures:
                        pending.cancel()
                    raise
                except Exception as e:
                    log("error", f"バッチ {futures[future]} 失敗: {str(e)[:100]}")
                    if isinstance(e, SubscriptionUnavailable):
                        unavailable.append(e)
                        if not completed:  # 1つも返らないうちに使えないと分かったら、残りの束は待たせない
                            for pending in futures:
                                pending.cancel()

    ask(excerpts)
    missing = [ex for ex in excerpts if ex.get("index") not in answers]
    if missing and (answers or not unavailable):
        log("prompter", f"設計が返らなかった {len(missing)} 件を、もう1回だけ頼みます")
        ask(missing)
        missing = [ex for ex in excerpts if ex.get("index") not in answers]
    check_cancel(cancel_check)
    # 以前は、設計が全部返らなくても簡単な指示に置き換えて画像AIへ頼み、「完了」になっていた（2026-12-24）
    if len(missing) * 2 > len(excerpts):
        if unavailable:
            raise unavailable[-1]
        raise RuntimeError(f"AIの設計が返らなかったため、画像を作る前に止めました（{len(excerpts)}件のうち{len(missing)}件）。"
                           "画像の料金はかかっていません。少し待って「設定を直して作り直す」からもう一度お試しください。")
    if missing:
        log("warn", f"設計が返らなかった {len(missing)} 件は、抜粋だけの簡単な指示で描きます",
            "番号 " + "・".join(str(ex.get("index")) for ex in missing[:30]))
    return [answers.get(ex.get("index")) or _simple_design(ex, no_text_mode) for ex in excerpts]
