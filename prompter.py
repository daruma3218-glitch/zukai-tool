#!/usr/bin/env python3
"""Phase 2: 視覚化ポイント → 英文画像プロンプト

抽出した視覚化ポイント（excerpt + type + section）を画像生成モデル向けの
英文プロンプトに変換する。並列バッチ処理で高速化する。
"""

import json
import math
import os
import re
import unicodedata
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


# ---- ロシア解体新書の最初の絵（2027-01-01） ----
# 担当者が何度も直していた点（時代と場所・本人の顔・平凡な人・配色・大きいゴシック体・言葉だけの箱・グラフの長さ）を、
# 最初の絵から入れる。設計の AI には場面を項目ごとに返させ、画像AIへの指示はコードが組み立てる。
# 決まりを長い文で並べると薄まるため、毎回同じ決まりはコードが持ち、AI には絵の中身だけを決めさせる。
BRIEF_MARK = "FINAL PICTURE BRIEF"  # この印で始まる指示は完成形。generator は決まりの文を足さず、16:9 のまま描く

ROSHIA_COLORS = (  # 追加指示に「背景色：#……」のような配色があれば、そちらを使う
    ("背景色", "background", "#D9E1E8", "pale blue-grey"),
    ("サブ背景色", "second background", "#A8B9C4", "grey-blue"),
    ("メイン", "main", "#1B365D", "deep navy"),
    ("サブ・比較", "comparison", "#2C4C3B", "dark green"),
    ("中立色", "neutral", "#E5A91A", "ochre"),
    ("警告色", "warning", "#A6192E", "dark red"),
    ("注目色", "highlight", "#B7950B", "dark gold"),
)
ROSHIA_STYLES = {
    "watercolor": "soft, light watercolor illustration with clean thin outlines on pale textured paper",
    "papercut": "layered paper-cut illustration in pale, airy tones with crisp edges and soft shadows between the layers",
    "painted": "calm, semi-realistic hand-drawn illustration with thin outlines and light watercolor shading",
}
ROSHIA_LOOKS = {
    "diagram": ("clean, flat illustrated infographic with thin outlines, not a photo and not a 3D render. Every element is a drawn "
                "person, object, country shape, flag or icon, with its word plate touching it. A few large elements with calm, "
                "plain space around them"),
    "chart": ("clean, flat data chart filling about two thirds of the picture, with one drawn motif of the topic beside it, "
              "not a photo and not a 3D render"),
    "realphoto": ("photorealistic documentary photograph: natural light, realistic texture, muted true-to-life colors. "
                  "A real photograph, not an illustration"),
    "map": "clean flat relief map with accurate coastlines and borders",
}
# 管区を塗り分ける絵で、チュコトカが極東から外れ、オムスクやノボシビルスクがシベリアから外れた（2027-01-01 の本番の試し）
ROSHIA_DISTRICTS = {
    "ウラル": "The Ural Federal District runs from Chelyabinsk and Yekaterinburg north through Tyumen to the Yamal Peninsula",
    "シベリア": "The Siberian Federal District runs from Omsk, Novosibirsk, Tomsk and the Altai in the southwest to Irkutsk on the west shore of "
              "Lake Baikal, and north through all of Krasnoyarsk Krai to the Taymyr Peninsula on the Arctic coast",
    "極東": "The Far Eastern Federal District is everything east of that, one single color up to the Bering Strait: Buryatia and Zabaykalsky "
          "Krai east of Lake Baikal, Yakutia, Khabarovsk, Primorye, Sakhalin, Magadan, Kamchatka and Chukotka at the northeastern tip",
}
ROSHIA_FLAGS = {
    "soviet union": "red with a small gold hammer, sickle and star in the upper left",
    "russia": "three equal horizontal bands, white, blue, red from the top",
    "russian federation": "three equal horizontal bands, white, blue, red from the top",
    "russian empire": "three equal horizontal bands, white, blue, red from the top",
    "ukraine": "two equal horizontal bands, blue over yellow",
    "finland": "white with a blue Nordic cross",
    "sweden": "blue with a yellow Nordic cross",
    "norway": "red with a blue Nordic cross edged in white",
    "denmark": "red with a white Nordic cross",
    "iceland": "blue with a red Nordic cross edged in white",
    "estonia": "three equal horizontal bands, blue, black, white from the top",
    "latvia": "dark red with a narrow white horizontal band across the middle",
    "lithuania": "three equal horizontal bands, yellow, green, red from the top",
    "poland": "two equal horizontal bands, white over red",
    "turkey": "red with a white crescent and star",
    "kazakhstan": "sky blue with a gold sun and a soaring eagle",
    "nato": "dark blue with a white four-pointed compass star",
    "european union": "blue with a circle of twelve gold stars",
    "mongolia": "three vertical bands, red, blue, red, with a gold soyombo on the left band",
    "china": "red with one large and four small gold stars in the upper left",
    "japan": "white with a red disc in the center",
}
# 名前の無い場面に、有名な政治家を勝手に立てない。原稿か場面の決まりに名前がある時だけ描く
ROSHIA_LEADERS = (("Putin", "プーチン"), ("Lenin", "レーニン"), ("Stalin", "スターリン"), ("Khrushchev", "フルシチョフ"),
                  ("Brezhnev", "ブレジネフ"), ("Gorbachev", "ゴルバチョフ"), ("Yeltsin", "エリツィン"),
                  ("Trotsky", "トロツキー"), ("Zelensk", "ゼレンスキー"), ("Medvedev", "メドベージェフ"), ("Trump", "トランプ"))
_MOSCOW_SIGHTS = re.compile(r"Kremlin|Red Square|St\.? Basil|Saint Basil|onion[- ]dome", re.I)
_VAGUE_PEOPLE = re.compile(r"(unnamed|faceless|anonymous) \w+|silhouette[sd]?( of)?( an?| the)?( \w+)? "
                           r"(man|men|woman|women|person|people|figures?|leaders?|officials?|officers?|soldiers?)"
                           r"|(human|male|female) silhouettes?", re.I)
_EMPTY_THINGS = re.compile(r"(blank|empty|unlabell?ed) (\w+ )?(box|card|panel|plate|frame|label|sign)|placeholder"
                           r"|(speech|thought) (bubble|balloon)|\b(braces?|brackets?)\b|(phase|step) (box|\d)", re.I)
_MAP_SHAPE = re.compile(r"\b(globe|maps?|outlines?|country shapes?|territor(y|ies)|landmass|silhouettes?|coastlines?)\b", re.I)
_NUMERALS = {c: i for i, c in enumerate("〇一二三四五六七八九十")}

ROSHIA_DESIGN = """【この番組で、直しのいらなかった絵】
- 文の意味が、人・物・土地の形・旗・アイコンで伝わる。主役は1つで大きい。言葉は少ない札だけ
- 抽象的な文は、目に見える出来事にする。「人事を握る」→ 札の付いた駒をつかむ手／「手段は二つに分かれます」→ 二股の道に立つ人／
  「永久凍土が解ければ」→ 地面の断面と傾いた家／「シベリアと極東の二つの管区」→ ロシア東部の実際の形を2色に塗り分ける／
  「圧力をかけすぎると NATO へ傾く」→ ロシアの旗に押されて、NATO の旗の側へ傾くフィンランドの旗
- diagram も、言葉だけの箱を矢印でつなぐ図にしない。人物・物・土地・旗を並べ、それぞれに名前の札を付ける
- 名前のない人は、その土地とその時代のふつうの人。「影だけの人物」や、中身の空いた札でごまかさない
- 抜粋の中身から外れた物を足さない。ほかの場面の人・地名・数字を混ぜない

【場面ごとに返す項目】
- type: 入力のまま
- picture: 絵の内容を英語で40〜80語。主役1つと、意味を伝える物を2〜4つ。していること、どこに何を置くか、まわりの様子。
  小物を細かく並べない。服・建物・乗り物・看板・窓の外・壁の絵は、
  scene の when と where に合う物を具体的に書く。描かない物の注意・画風・塗り分けの色・文字の書き方は書かない（プログラムが足す）
- style: illustration の時に "watercolor"（水彩画風）"papercut"（切り絵風）"painted"（落ち着いた写実寄り）から選ぶ。場面ごとに散らす
- people: scene.people のうち、絵に出す人の name
- words: 絵に入れる日本語と置き場所 [{"text": "人事", "at": "on the plate under the lifted piece"}]。scene.words と抜粋にある語だけ。
  illustration は3つまで、diagram は2〜5つ、realphoto は空。people の名前はプログラムが札にするので入れない
- flags: 絵に出す旗（英語の国名・組織名）。無ければ []
- backdrop: diagram と chart の背景に薄く敷く、題材の景色（英語で短く。例 "pale taiga and a wide river"）。絵の要素が多い時は ""
- arrows: 抜粋に「AからBへ」「AがBになる」「AがBを攻める」がある時だけ [{"from": "...", "to": "...", "means": "..."}]
  （from と to は絵の中の物の名前、means は意味。どれも英語で5語まで）。無ければ []
- chart: type が chart の時だけ {"form": "pie", "items": [{"name": "極東", "shown": "5％"}]}。全体に占める割合は pie、比べる数は bar、
  年ごとの変化は line、減った率は down（「45％減少」）、増えた率は up。「75％へ急騰」「2割に低下」のように、その時の高さを言う数は bar か line。
  name と shown は抜粋の表記のまま、5つまで。
  picture には、グラフの横に小さく添える題材の絵を1つだけ書く。グラフの形・長さ・角度と、絵の置き場所は書かない（プログラムが足す）
追加指示の中の、絵の中身・画風・文字の注文は、picture・style・words に反映する。
金額の記号は抜粋の通貨に合わせる（ルーブル=₽、円=¥、ドル=$。通貨の書かれていない金額は ₽）。

【例】「書記長は、全国の地方党書記や重要ポストの人事を一手に握っていた」
{"type": "illustration", "picture": "A large hand in a plain grey tunic sleeve reaches over a wooden desk and lifts one of many small carved figures of provincial party secretaries standing in rows. The lifted figure stands on a thick plate in the center of the picture. Behind the desk hang a red party banner and shelves of personnel card files in a 1920s party office, lit by one green-shaded lamp.", "style": "painted", "people": [], "words": [{"text": "人事", "at": "on the plate under the lifted figure"}], "flags": [], "backdrop": "", "arrows": [], "chart": null}
"""


def first_picture_on(worldview_preset: str) -> bool:
    """ロシアの新しい最初の絵を使うか。ZUKAI_ROSHIA_FIRST=off で、2026年12月までの動きに戻る（extractor にも同じ関数がある）。"""
    return ((worldview_preset or "").strip() == "roshia"
            and os.environ.get("ZUKAI_ROSHIA_FIRST", "").strip().lower() not in ("off", "0", "false", "no"))


def _line(value, limit: int = 200) -> str:
    """1行にそろえ、長い時は英単語の途中で切らない。"""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if len(text) <= limit else re.sub(r" \S*$", "", text[:limit + 1])[:limit]


def _dicts(value) -> list:
    return [one for one in value if isinstance(one, dict)] if isinstance(value, list) else []


def _plain(text) -> str:
    """表記の違い（全角の数字・桁の区切り・空白）をそろえた、照らし合わせ用の文。"""
    return re.sub(r"[,\s]", "", unicodedata.normalize("NFKC", str(text or "")))


def _amount(text):
    """「1億4,400万人」「7.5％」「6割」「３分の２」「半分」「3割から4割」を数にする（グラフの長さの計算用）。読めなければ None。"""
    text = re.sub(r"\d{4}年", "", _plain(text))
    ends = re.split("から|[〜~–-]", text, maxsplit=1)
    if len(ends) == 2 and all(re.search(r"\d|[一二三四五六七八九十]割", end) for end in ends):  # 幅で言う数は、真ん中の値
        if re.search("[へに]", ends[1]):  # 「3.2％から16.7％へ」は変化。2つの数に分けて返させる（描く前の点検で頼み直す）
            return None
        unit = re.search("割|%|兆|億|千万|百万|万|千", ends[1])
        low, high = _amount(ends[0] if not unit or re.search("割|%|兆|億|万|千", ends[0]) else ends[0] + unit[0]), _amount(ends[1])
        return None if low is None or high is None else (low + high) / 2
    if re.search("半分|半数", text):
        return 50.0
    number = r"(\d+(?:\.\d+)?|[一二三四五六七八九十])"

    def value(part):
        return float(_NUMERALS.get(part, part))
    share = re.search(number + "分の" + number, text)
    if share:
        return 100 * value(share[2]) / value(share[1]) if value(share[1]) else None
    tenths = re.search(number + "割", text)
    if tenths:
        return 10 * value(tenths[1])
    units = {"兆": 1e12, "億": 1e8, "千万": 1e7, "百万": 1e6, "万": 1e4, "千": 1e3, "": 1}
    parts = re.findall(r"(\d+(?:\.\d+)?)(兆|億|千万|百万|万|千)?", text)
    return sum(float(digits) * units[unit] for digits, unit in parts) if parts else None


def _colors(user_instructions: str) -> str:
    """毎回同じ配色。追加指示に色の指定があれば、その色に替える。"""
    said = {}
    for name, code in re.findall(r"([ぁ-んァ-ヶ一-龠・]+)\s*[：:]\s*(#[0-9A-Fa-f]{6})", user_instructions or ""):
        said[name] = code.upper()
    return ", ".join(f"{role} {said[name]}" if said.get(name, code) != code else f"{role} {code} ({look})"
                     for name, role, code, look in ROSHIA_COLORS)


# 長さと角度は、数字を使わず英語の言葉で渡す。「29」「100」と数字で渡した時は、「書かない」と断っても、
# 本番の画像AIがその数字と「」の印を棒の上に書いた（2027-01-01 の本番の試し）。eleven twentieths は 64% に描かれたので、半分の前後はふつうの言い方にする
_SHARES = tuple((top / bottom, words) for top, bottom, words in (
    (1, 100, "one hundredth"), (1, 50, "one fiftieth"), (1, 30, "one thirtieth"), (1, 20, "one twentieth"), (1, 15, "one fifteenth"),
    (1, 12, "one twelfth"), (1, 10, "one tenth"), (1, 8, "one eighth"), (3, 20, "three twentieths"), (1, 6, "one sixth"), (1, 5, "one fifth"),
    (1, 4, "one quarter"), (3, 10, "three tenths"), (1, 3, "one third"), (3, 8, "three eighths"), (2, 5, "two fifths"),
    (9, 20, "just under half"), (1, 2, "half"), (11, 20, "just over half"), (3, 5, "three fifths"), (5, 8, "five eighths"),
    (2, 3, "two thirds"), (7, 10, "seven tenths"), (3, 4, "three quarters"), (4, 5, "four fifths"), (5, 6, "five sixths"),
    (7, 8, "seven eighths"), (9, 10, "nine tenths"), (19, 20, "nineteen twentieths")))
_DRAW_ONLY = (". Draw these proportions exactly; they are never written. The only numbers in the picture are the ones inside 「」, "
              "and the marks 「」 themselves are not drawn")


def _share(value: float, full: str = "almost") -> str:
    """0.29 → three tenths。いちばん近い、言葉で言える割合。"""
    return full if value > 0.975 else min(_SHARES, key=lambda one: abs(math.log(max(value, 0.001) / one[0])))[1]


# 数字のすぐ後ろ（前）が増減の言葉なら「変わった割合」。「75〜80％へと急騰」「20％程度だった」は「その時の高さ」
_MOVED = ("減|増|失(?!業|敗)|縮|削|落|伸び|拡大|下落|低下|上昇|急落|急騰|急伸|暴落|暴騰|下が|上が|下げ|上げ|引き下|引き上|値下|値上|目減"
          "|安く|高く|少な|多く|消え|アップ|ダウン|プラス|マイナス|カット|オフ")
_MOVED_AFTER = re.compile(rf"安|高|(?:程度|前後|近く|以上|ほど|も|の|ずつ|価値|を|が(?=失|消|減[りっ少]))*(?:{_MOVED})")
_MOVED_BEFORE = re.compile("(?:マイナス|プラス|(?:減少|下落|低下|増加|上昇|伸び)率は?)(?:約|およそ|実に|最大)?$")
_SHARE_END = re.compile("[%割]|分の[0-9一二三四五六七八九十]+|半分|半数")


def _moved(shown: str, excerpt: str) -> bool:
    """抜粋の中で、この割合が「変わった割合」として使われているか。"""
    shown, excerpt = _plain(shown), _plain(excerpt)
    ends = [hit.end() for hit in _SHARE_END.finditer(shown)]
    if not ends:
        return False
    head, tail = re.split("[0-9一二三四五六七八九十半]", shown)[0], shown[ends[-1]:]
    return bool(_MOVED_AFTER.match(tail)) or any(
        _MOVED_AFTER.match(tail + excerpt[hit.end():]) or _MOVED_BEFORE.search(excerpt[:hit.start()] + head)
        for hit in re.finditer(re.escape(shown), excerpt))


def _change_or_level(form: str, items: list, excerpt: str) -> tuple:
    """前と後の2本の棒（down・up）は、増減の割合にだけ使う。その時の高さを言う数を増減として描くと、20〜25％の棒が
    画面の半分を超えた（2027-01-01 の本番の試し）。高さの数はふつうの棒に直し、両方が混ざる時はグラフにしない。"""
    if form not in ("down", "up") or not items:
        return form, items
    moved = [form == "up" and "倍" in one["shown"] or _moved(one["shown"], excerpt) for one in items]
    if not any(moved):
        return "bar", items
    if not all(moved):
        return form, []
    word = "減" if form == "down" else "増"  # 「株式市場 6割」だけだと、6割が残ったようにも読める
    return form, [{**one, "shown": one["shown"] + word} if re.search("(?:[%％割]|以上|近く|程度)$", one["shown"])
                  and not re.search(f"倍|{_MOVED}", one["shown"]) else one for one in items]


def _chart_line(chart: dict) -> str:
    """グラフの長さ・角度を、AI に任せず計算して渡す。計算できなければ空。"""
    items = [(one, _amount(one["shown"])) for one in chart["items"]]
    if not items or any(value is None or value < 0 for _, value in items):
        return ""
    label = "; ".join
    if chart["form"] in ("down", "up"):
        after = [(one, 1 - value / 100 if chart["form"] == "down" else value if "倍" in one["shown"] else 1 + value / 100)
                 for one, value in items]
        if min(value for _, value in after) < 0:
            return ""
        return ("for each item two bars side by side on one zero baseline, before (pale grey-blue) then after (navy), all the before bars "
                "equally tall: " + label(f"「{one['name']}」「{one['shown']}」, " + (
                    f"the after bar is {_share(value)} as tall as its before bar" if value <= 1
                    else f"the before bar is {_share(1 / value)} as tall as its after bar") for one, value in after) + _DRAW_ONLY)
    if chart["form"] == "pie":
        shares = all(re.search("[%％割]|分の|半分|半数", one["shown"]) for one, _ in items)
        whole = 100 if shares else sum(value for _, value in items)
        if not whole or sum(value for _, value in items) > whole * 1.01 or (len(items) == 1 and not shares):
            return ""
        rest = 1 - sum(value for _, value in items) / whole
        thin = min(value for _, value in items) < whole * 0.12
        return ("one pie chart, clockwise from the top: "
                + label(f"「{one['name']}」「{one['shown']}」 fills {_share(value / whole, 'almost all')} of the circle" for one, value in items)
                + (f"; the remaining {_share(rest, 'almost all')} of the circle is one plain grey-blue slice without words" if rest > 0.005 else "")
                + _DRAW_ONLY + ". Each name and its number share one plate inside their slice"  # 外と中の両方に同じ札が出ないよう、置き場所を1つに決める
                + (", or outside a thin slice with a short leader line" if thin else ""))
    top = max(value for _, value in items)
    if len(items) < 2 or not top:
        return ""
    line = chart["form"] == "line"
    what = "one line chart, points left to right in this order" if line else "bars side by side from one zero baseline"
    return f"{what}: " + label(f"「{one['name']}」「{one['shown']}」, " + (
        ("the highest point" if line else "the tallest bar") if value == top
        else f"{_share(value / top)} as {'high as the highest point' if line else 'tall as the tallest bar'}")
        for one, value in items) + _DRAW_ONLY


def _flag(name: str, when: str) -> str:
    """旗の名前と見た目。ソ連の時代の場面に、今のロシアの旗を出さない。"""
    name = {"ussr": "Soviet Union", "eu": "European Union", "people's republic of china": "China"}.get(name.lower(), name)
    years = [int(year) for year in re.findall(r"(?<!\d)(?:1[5-9]|20)\d\d(?!\d)", when)]
    if years and name.lower() in ("russia", "russian federation") and 1922 <= min(years) and max(years) <= 1990:
        name = "Soviet Union"
    elif years and name == "Soviet Union" and max(years) < 1917:
        name = "Russian Empire"
    return f"{name} ({ROSHIA_FLAGS.get(name.lower(), 'its correct flag of that time')})"


def _moscow(ex: dict) -> bool:
    scene = ex.get("scene") or {}
    return bool(re.search("moscow", scene.get("where", ""), re.I)
                or re.search("モスクワ|クレムリン|赤の広場", ex.get("excerpt") or ""))


def _surname(person: dict) -> str:
    """「Joseph Stalin, 46, thick dark mustache」の Stalin。"""
    return person.get("look", "").split(",")[0].split(" ")[-1] or "-"


def _tidy(raw: dict, ex: dict, kind: str, no_text: bool, user_instructions: str) -> dict:
    """返ってきた1案を、決めた形にそろえる。原稿に無い語・人は、ここで落とす。"""
    scene = ex.get("scene") or {}
    names = [one["name"] for one in scene.get("people") or []]
    source = _plain(" ".join([ex.get("excerpt") or "", *scene.get("words", []), *names, user_instructions or ""]))
    # 「no text」「do not draw …」のような注意の文は落とす。描く物の名前だけが画像AIに残ると、かえって描かれる
    picture = " ".join(part for part in re.split(r"(?<=[.!?])\s+", _line(raw.get("picture"), 1200))
                       if not re.match(r"(No|Do not|Don't|Avoid|Never|Without)\b", part))
    picture = re.sub(r"\s*\(?#[0-9A-Fa-f]{6}\)?", "", picture)
    limit = {"illustration": 3, "chart": 3, "diagram": 5, "map": 4}.get(kind, 0)
    words = []
    for one in _dicts(raw.get("words")):
        text = _line(one.get("text"), 24)
        if text and _plain(text) in source and text not in names and text not in [w["text"] for w in words]:
            words.append({"text": text, "at": _line(one.get("at"), 90)})
    said = raw.get("people")
    people = [one for one in scene.get("people") or [] if not isinstance(said, list) or one["name"] in said
              or _surname(one) in picture.split()]  # people に入れ忘れても、絵の説明に出てくる本人には顔の特徴と名札を付ける
    chart = raw.get("chart") if isinstance(raw.get("chart"), dict) else {}
    items = [{"name": _line(one.get("name"), 20), "shown": _line(one.get("shown"), 20)} for one in _dicts(chart.get("items"))]
    items = [one for one in items if one["shown"] and _plain(one["shown"]) in source and _plain(one["name"]) in source][:5]
    form, items = _change_or_level(chart.get("form") if chart.get("form") in ("pie", "bar", "line", "down", "up") else "bar", items,
                                   ex.get("excerpt") or "")
    return {
        "type": kind, "picture": picture, "people": people[:7],
        "style": next((style for style in (scene.get("style"), raw.get("style")) if style in ROSHIA_STYLES), "painted"),
        "words": [] if no_text else words[:limit],
        "flags": [_line(flag, 30) for flag in raw.get("flags") or [] if _line(flag, 30)][:6] if isinstance(raw.get("flags"), list) else [],
        "backdrop": _line(raw.get("backdrop"), 120) if kind in ("diagram", "chart") else "",
        "arrows": [one for one in ({key: _line(a.get(key), 60) for key in ("from", "to", "means")} for a in _dicts(raw.get("arrows")))
                   if one["from"] and one["to"]][:4],
        "chart": {"form": form, "items": items},
    }


def _faults(design: dict, ex: dict, no_text: bool, user_instructions: str) -> list:
    """画像を作る前に分かる外れ。画像代をかけずに、設計だけを1回頼み直す。"""
    scene, found = ex.get("scene") or {}, []
    drawn = f"{design['picture']} {design['backdrop']}"
    given = " ".join([ex.get("excerpt") or "", user_instructions or "", scene.get("where", ""),
                      *(f"{one['name']} {one.get('look', '')}" for one in scene.get("people") or [])])
    if len(design["picture"].split()) < 12:
        found.append("picture が短すぎる。主役・していること・まわりの様子を具体的に書く")
    if _MOSCOW_SIGHTS.search(drawn) and not _moscow(ex):
        found.append(f"モスクワの建物が入っている。この場面の場所は {scene.get('where') or '抜粋の土地'}。その土地の建物と景色にする")
    for english, japanese in ROSHIA_LEADERS:
        if english in drawn and english not in given and japanese not in given:
            found.append(f"原稿のこの場面に名前の無い {japanese} を描いている。場面の人に替える")
    if _VAGUE_PEOPLE.search(drawn):
        found.append("影だけ・名無しの人物がいる。scene の人か、その土地のふつうの人として、顔と服を描く")
    if _EMPTY_THINGS.search(drawn):
        found.append("中身の空いた札・吹き出し・括弧・段階の箱がある。その中身を表す絵に替える")
    if design["type"] == "diagram" and not no_text and len(design["words"]) + len(design["people"]) < 2:
        found.append("diagram なのに名前の付いた要素が2つ無い。抜粋と scene の語から、要素ごとに札を付ける")
    if design["type"] == "chart" and not _chart_line(design["chart"]):
        found.append("chart の数字が読めない。shown は抜粋の数字の表記のまま、割合は form を pie にして、比べる数は2つ以上にする。"
                     "増減の割合と、その時の高さを言う数は、1つのグラフに混ぜない")
    return found


def _brief(design: dict, ex: dict, colors: str, no_text: bool) -> str:
    """画像AIへの完成した指示。毎回同じ決まりは、ここで必ず入る。"""
    scene, kind = ex.get("scene") or {}, design["type"]
    photo, chart = kind == "realphoto", _chart_line(design["chart"]) if kind == "chart" else ""
    look = ROSHIA_LOOKS.get(kind) or ROSHIA_STYLES[design["style"]]
    lines = [f"{BRIEF_MARK}. One finished 16:9 picture for a Japanese YouTube channel on Russian history and geopolitics.",
             *([f"CHART, the main subject: {chart}."] if chart else []),
             f"PICTURE: {'smaller, beside the chart, the same color for the same thing: ' if chart else ''}{design['picture']}",
             f"LOOK: {look}. One clear subject, large, at least half the height of the picture."]
    if kind in ("diagram", "chart"):
        lines.append("BACKGROUND: the flat background color" + (
            f", with only a faint, washed-out drawing of this on it: {design['backdrop'].rstrip('.')}. Every word stays easy to read."
            if design["backdrop"] else ", plain."))
    when = "the present day (2020s)" if scene.get("when", "").lower() == "today" else scene.get("when", "")
    if when or scene.get("where"):
        lines.append("TIME AND PLACE: " + "; ".join(v for v in (when, scene.get("where")) if v)
                     + ". Clothes, hair, buildings, vehicles, signs, the view through windows and pictures on walls all belong to "
                       "this time and place.")
    if not _moscow(ex):
        domes = "" if re.search("教会|聖堂|修道院|正教|寺院", ex.get("excerpt") or "") else ", no onion domes"
        lines.append(f"This is not Moscow: no Kremlin, no Red Square, no St. Basil's Cathedral{domes}.")
    people, others = design["people"], scene.get("crowd", "")
    if photo and people:
        lines.append("PEOPLE: do not show the face of any real person; show the place, the objects, or people from behind.")
    elif people:
        plates = "" if no_text else " Put each name on a small plate beside that person."
        lines.append(f"PEOPLE: {len(people)} named " + ("person" if len(people) == 1 else "people") + ": "
                     + "; ".join(f"「{one['name']}」 is {one.get('look') or 'the real person of that name'}" for one in people)
                     + f". Each is recognizable as that person at that age.{plates}")
    # 人のいらない図に見物人が立たないように、場面に人がいない時は「描かない」と書く
    plain = "local to that place and time, with plain, everyday faces of mixed ages, not models"
    lines.append(("EVERYONE ELSE: " if people else "PEOPLE: ")
                 + (f"{others.rstrip('.')}. They are {plain}. No other people" if others
                    else f"nobody, unless PICTURE describes them (then {plain}). No onlookers") + " and no other famous politician.")
    flags = list(dict.fromkeys(_flag(flag, scene.get("when", "")) for flag in design["flags"]))
    if flags:
        lines.append("FLAGS: " + "; ".join(flags) + ".")
    if _MAP_SHAPE.search(design["picture"]):
        lines.append("LAND SHAPES: true outlines, north up, west on the left and east on the right; on a globe Russia faces the viewer."
                     + (" Crimea belongs to Ukraine." if re.search("ウクライナ|クリミア", ex.get("excerpt") or "") else "")
                     + "".join(f" {land}." for name, land in ROSHIA_DISTRICTS.items() if f"{name}連邦管区" in (ex.get("excerpt") or "")))
    arrows = design["arrows"]
    if arrows:
        lines.append(f"ARROWS: exactly {len(arrows)}, thick and navy: " + "; ".join(
            f"from {a['from']} to {a['to']}" + (f" ({a['means']})" if a["means"] else "") for a in arrows) + ".")
    words = [f"「{w['text']}」" + (f" {w['at']}" if w["at"] else "") for w in design["words"] if kind != "chart"]
    named = [] if photo or no_text else [one["name"] for one in people]
    if no_text:
        lines.append("WORDS: none. No readable text, numbers or signs of any kind in any language.")
    elif photo:
        lines.append("WORDS: no added words. Signs that naturally exist in the scene are in the local language.")
    elif words or named or chart:
        every = [*words, *([f"the name plates {''.join(f'「{name}」' for name in named)}"] if named else []),
                 *(["the chart words above"] if chart else [])]
        # 採用された絵の文字は、画面の高さの5〜8%。画像AIは言われた大きさより少し大きく描く
        size = "one thirteenth" if len(words) + len(named) <= 3 and not chart else "one sixteenth"
        lines.append("WORDS: only these Japanese words, each once, exactly as written but without the 「」 marks: " + "; ".join(every)
                     + f". Bold gothic (sans-serif) letters about {size} of the picture height, deep navy on a pale rounded plate or "
                       "white on a navy plate. No title and no other text in any language.")
    else:
        lines.append("WORDS: none. No text, numbers or readable signs in any language.")
    if not photo:
        lines.append(f"COLORS: {colors}. Emphasize with the main and comparison colors; the warning color only marks danger or loss. "
                     "Low saturation everywhere; skin, sky and nature stay natural and muted. "
                     "The color codes are instructions and never appear in the picture.")
    lines.append("LEAVE OUT: people, animals, vehicles, machines and landmarks not described above, large brackets, outer frame lines, "
                 "side bars, speech or thought bubbles, empty plates, boxes that hold only words, step or phase boxes, red connecting lines, "
                 f"decorative gears, {'any other arrows' if arrows else 'arrows'}.")
    lines.append("FRAME: the picture fills the whole 16:9 frame to all four edges, without margins. Faces and words stay inside the central 90%.")
    return "\n".join(lines)


def _roshia_batch(client, items: list, title: str, user_instructions: str, no_text: bool, candidate_mode: str, map_mode: str,
                  cancel_check, lessons: str) -> list:
    """1束の場面を設計し、確かめて、画像AIへの完成した指示にする。外れた場面だけ、設計を1回頼み直す。"""
    colors = _colors(user_instructions)
    data_map = map_mode == "data"
    several = {"pair": "designs は2案。同じ type のまま、構図と見せ方をはっきり変える（全体とアップ、たとえの違いなど）。",
               "mixed": "designs は2〜3案。1案目は入力の type、ほかは文に合う別の type にする（map は位置関係が要点の文だけ、"
                        "chart は比べる数か割合がある文だけ）。"}.get(candidate_mode, "designs は1案。")
    maps = MAP_SPEC_BLOCK if data_map and (candidate_mode == "mixed" or any(ex.get("type") == "map" for ex in items)) else ""
    system = ("You design single pictures for a Japanese YouTube channel on Russian history and geopolitics. For each scene you return a "
              "small structured design, and a program turns it into the final image prompt. Each design shows only its own excerpt, "
              "in the time and place and with the people given in its scene. Return only a JSON array.")

    def ask(batch, notes):
        scenes = []
        for ex in batch:
            one = {key: ex[key] for key in ("index", "type", "excerpt", "keypoint", "map_focus", "scene") if ex.get(key)}
            earlier = [_gist(text) for text in ex.get("previous_diagram_prompts") or [] if isinstance(text, str)]
            if earlier:
                one["previous_diagram_prompts"] = earlier
            if notes.get(ex.get("index")):
                one["直す所"] = notes[ex["index"]]
            scenes.append(one)
        query = f"""動画「{title}」の{len(batch)}場面の絵を設計してください。できた絵は、編集者がそのまま動画に使います。

【場面（scene は、原稿の全体から決めた時・場所・人。無い場面は抜粋から決める）】
{json.dumps(scenes, ensure_ascii=False, indent=1)}
{_build_user_block(user_instructions)}{_lessons_block(lessons)}
{ROSHIA_DESIGN}{maps}
{several}{'画像の中の文字は禁止なので、words は空にする。' if no_text else ''}{'「直す所」がある場面は、そこを直した設計にする。' if notes else ''}
【返す形】JSON配列だけ。必ず{len(batch)}場面
[{{"index": 1, "designs": [{{"type": "...", "picture": "...", "style": "...", "people": [], "words": [], "flags": [], "backdrop": "", "arrows": [], "chart": null}}]}}]"""
        answer = claude_query(client, query, system, max_tokens=12000, model=CLAUDE_MODEL, cancel_check=cancel_check)
        made = {}
        for one in parse_json_array(answer):
            ex = next((ex for ex in batch if isinstance(one, dict) and ex.get("index") == _number(one.get("index"))), None)
            if ex is not None:
                made[ex["index"]] = _designs(one, ex)
        return made

    def _designs(one, ex):
        ready, seen = [], set()
        for raw in (_dicts(one.get("designs")) or [one])[:{"pair": 2, "mixed": 3}.get(candidate_mode, 1)]:
            kind = raw.get("type") if ready and candidate_mode == "mixed" else ex.get("type")
            if kind not in TYPE_LABELS or (candidate_mode == "mixed" and kind in seen):
                continue
            if kind == "map" and data_map:
                spec = raw.get("map_spec") or one.get("map_spec")
                if isinstance(spec, dict) and spec:
                    ready.append({"type": "map", "map_spec": spec})
                    seen.add(kind)
                continue
            design = _tidy(raw, ex, kind, no_text, user_instructions)
            if design["picture"]:
                ready.append(design)
                seen.add(kind)
        return ready

    def wrong(ready, ex):
        return [fault for design in ready if "map_spec" not in design for fault in _faults(design, ex, no_text, user_instructions)]

    made = ask(items, {})
    notes = {ex["index"]: wrong(made[ex["index"]], ex) for ex in items if made.get(ex.get("index"))}
    notes = {index: faults for index, faults in notes.items() if faults}
    if notes:
        try:
            again = ask([ex for ex in items if ex.get("index") in notes], notes)
        except JobCancelled:
            raise
        except Exception:  # 頼み直しが届かなくても、最初の設計で描ける
            check_cancel(cancel_check)
            again = {}
        for ex in items:
            better = again.get(ex.get("index"))
            if better and len(wrong(better, ex)) < len(notes[ex["index"]]):
                made[ex["index"]] = better

    merged = []
    for ex in items:
        ready = made.get(ex.get("index"))
        if not ready:
            merged.append(_simple_design(ex, no_text))
            continue
        variants = []
        for letter, design in zip("abc", ready):
            if "map_spec" in design:
                variants.append({"variant": letter, "type": "map", "map_spec": design["map_spec"], "labels": []})
                continue
            if design["type"] == "chart" and not _chart_line(design["chart"]):  # 長さを計算できない数字は、グラフにしない
                numbers = [] if no_text else [{"text": one["shown"], "at": ""} for one in design["chart"]["items"]]
                design = dict(design, type="illustration", words=(design["words"] or numbers)[:3])
            if design["type"] == "chart":
                labels = [text for one in design["chart"]["items"] for text in (one["name"], one["shown"]) if text]
            else:
                labels = [w["text"] for w in design["words"]]
            labels += [] if design["type"] == "realphoto" else [one["name"] for one in design["people"]]
            variants.append({"variant": letter, "type": design["type"], "prompt": _brief(design, ex, colors, no_text),
                             "labels": [] if no_text else labels})
        main, terms = variants[0], [t for t in ex.get("allowed_terms") or [] if isinstance(t, str)]
        entry = {"index": ex.get("index"), "prompt": main.get("prompt", ""), "section": ex.get("section", ""),
                 "excerpt": ex.get("excerpt", ""), "type": main["type"], "keypoint": ex.get("keypoint", ""),
                 "allowed_terms": list(dict.fromkeys([*terms, *main["labels"]])), "used_labels": main["labels"],
                 **{key: ex[key] for key in ("map_focus", "map_alt", "map_limited", "scene") if ex.get(key)}}
        if "map_spec" in main:
            entry["map_spec"] = main["map_spec"]
        if candidate_mode != "single":
            entry["variants"] = [{key: v[key] for key in ("variant", "type", "prompt", "map_spec") if key in v} for v in variants]
        if no_text:
            entry["no_text"] = True
        merged.append(entry)
    return merged


def _gist(prompt: str) -> str:
    """前の構図と比べるための、絵の中身だけ。"""
    found = re.search(r"^PICTURE: (.+)$", prompt, re.M) if prompt.startswith(BRIEF_MARK) else None
    return found[1] if found else prompt[:800]


def _lessons_block(lessons: str) -> str:
    return f"\n【この番組で最近人が直した点（同じ直しが要らないように設計する）】\n{lessons.strip()}\n" if (lessons or "").strip() else ""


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
    lessons: str = "",
) -> list:
    """1 バッチ（10 件程度）の視覚化ポイントを英文プロンプト化

    lessons は「この番組で最近人が直した点」の文（任意）。ロシアの新しい最初の絵（first_picture_on）の時だけ使う。
    """
    if first_picture_on(worldview_preset):
        return _roshia_batch(client, excerpts_batch, title, user_instructions, no_text_mode, candidate_mode, map_mode,
                             cancel_check, lessons)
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
    lessons: str = "",
) -> list:
    """全視覚化ポイントを並列バッチで英文プロンプト化（lessons は generate_prompts_batch と同じ）"""
    log = log or (lambda *a, **kw: None)
    candidate_mode = candidate_mode if candidate_mode in CANDIDATE_MODES else "single"
    map_mode = map_mode if map_mode in MAP_MODES else "ai"
    if candidate_mode != "single":
        log("prompter", {"pair": "候補: 同じ種類で構図違いの2案", "mixed": "候補: 型違いで2〜3案"}[candidate_mode])
    if map_mode == "data":
        log("prompter", "地図: 画像AIを使わず、実際の地図データで描く")

    log("prompter", f"{len(excerpts)} 件を {-(-len(excerpts) // BATCH_SIZE)} バッチに分割（同時 {max_workers} 並列 / モデル {CLAUDE_MODEL}）")
    if first_picture_on(worldview_preset):
        log("prompter", "ロシアの最初の絵: 場面の時代・場所・人物に合わせ、配色・文字・グラフの長さをそろえて設計します")
    elif (worldview_preset or "").strip() in WORLDVIEW_PRESETS:
        log("prompter", f"世界観プリセット適用: {worldview_preset}（人物・背景・通貨を強制指定）")
    else:
        log("prompter", "世界観プリセット: なし（画面に選択欄が無い場合はページを再読み込み）")
    if no_text_mode:
        log("prompter", "文字なし版（テロップ用）: ON — 画像内テキストを全面禁止")

    extra = {"lessons": lessons} if (lessons or "").strip() else {}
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
                                candidate_mode, map_mode, cancel_check, **extra): number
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
