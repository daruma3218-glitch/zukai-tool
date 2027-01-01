"""ロシア解体新書の最初の絵（2027-01-01・DESIGN_ROSHIA_FIRST_PICTURE.md）。

担当者が繰り返し直していた点（時代と場所・本人の顔・平凡な人・配色・大きいゴシック体・言葉だけの箱・グラフの長さ）が、
画像を作る前の設計に必ず入ること。ほかの番組と、ZUKAI_ROSHIA_FIRST=off の時は、前の動きのままであること。
"""
import base64
import inspect
import json
from io import BytesIO
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import candidates
import extractor
import generator
import photo_mark
import prompter
import retype

SCRIPT = ("1922年、スターリンは書記長に就きました。書記長は、全国の人事を一手に握っていたからです。"
          "急いだのには、二つの理由がありました。一つ目は、安全保障です。二つ目は、経済危機です。"
          "一方、サハ共和国では村の家が傾き始めています。党員は20万人から350万人に増えました。")
SCENE = {"when": "1922, early Soviet Union", "where": "a village in Yakutia, Russian Far East", "words": ["人事"],
         "people": [{"name": "スターリン", "look": "Joseph Stalin, 44, thick black moustache, grey tunic"}]}
PICTURE = ("A large hand lifts one carved figure of a village secretary from a wooden desk while two elderly villagers watch, "
           "with a log house and larch forest behind the window.")


def point(index=1, kind="illustration", excerpt="書記長は、全国の人事を一手に握っていたからです。", **more):
    return {"index": index, "type": kind, "excerpt": excerpt, "section": "第1章", "keypoint": "人事を握る",
            "allowed_terms": ["書記長"], **more}


def design(**more):
    return {"type": "illustration", "picture": PICTURE, "style": "papercut", "words": [{"text": "人事", "at": "on the plate"}], **more}


def answer(monkeypatch, *replies):
    """設計の AI の代わり。頼んだ文を記録し、返事を順に返す（最後の返事を繰り返す）。"""
    asked, waiting = [], list(replies)

    def claude_query(client, query, system, **options):
        asked.append(query)
        reply = waiting.pop(0) if len(waiting) > 1 else waiting[0]
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply, ensure_ascii=False)
    monkeypatch.setattr(prompter, "claude_query", claude_query)
    return asked


def made(monkeypatch, ex, one, **options):
    answer(monkeypatch, [{"index": ex["index"], "designs": one if isinstance(one, list) else [one]}])
    return prompter.generate_prompts_batch(None, [ex], "題", options.pop("instructions", ""), "roshia", **options)[0]


# ---- 前の動きのまま ----

@pytest.mark.parametrize("worldview, switch", [("", ""), ("other", ""), ("roshia", "off"), ("roshia", "OFF")])
def test_other_channels_and_the_switch_keep_the_earlier_way(monkeypatch, worldview, switch):
    monkeypatch.setenv("ZUKAI_ROSHIA_FIRST", switch)
    asked = answer(monkeypatch, [{"index": 1, "prompt": "A hand."}])
    got = prompter.generate_prompts_batch(None, [point()], "題", "", worldview, lessons="言葉の箱を絵にした")
    assert got[0]["prompt"] == "A hand." and "【必須ルール】" in asked[0] and "言葉の箱を絵にした" not in asked[0]
    calls = []
    monkeypatch.setattr(extractor, "claude_query", lambda client, query, system, **k: calls.append(query) or json.dumps(
        [point()], ensure_ascii=False))
    found = extractor.extract_visual_points(None, SCRIPT, {"title": "題"}, 1, worldview_preset=worldview, lessons="x")
    assert len(calls) == 1 and "scene" not in found[0]


def test_the_switch_and_the_mark_are_the_same_in_every_module(monkeypatch):
    for value in ("", "on", "off", "0", "False", "no"):
        monkeypatch.setenv("ZUKAI_ROSHIA_FIRST", value)
        for worldview in ("roshia", " roshia ", "", None, "economy"):
            assert extractor.first_picture_on(worldview) is prompter.first_picture_on(worldview)
    assert generator.BRIEF_MARK == prompter.BRIEF_MARK
    # 素材スタジオの写しは、この関数だけを抜き出す。決まりの名前（定数）に頼ると、写した先で動かない
    source = inspect.getsource(generator._build_full_prompt)
    assert f'startswith("{prompter.BRIEF_MARK}")' in source and "BRIEF_MARK)" not in source


def test_earlier_designs_are_drawn_the_earlier_way():
    assert generator._build_full_prompt("A flow.", "diagram", ["党"]).startswith("Style: clean conceptual diagram")
    brief = f"{prompter.BRIEF_MARK}. One picture."
    assert all(generator._build_full_prompt(brief, kind, ["党"], True) == brief for kind in prompter.TYPE_LABELS)


# ---- 場面を決める ----

def settle(monkeypatch, items, *replies):
    asked, waiting = [], list(replies)

    def claude_query(client, query, system, **options):
        asked.append(query)
        reply = waiting.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply, ensure_ascii=False)
    monkeypatch.setattr(extractor, "claude_query", claude_query)
    return asked, extractor.settle_scenes(None, SCRIPT, items)


def test_scene_is_settled_from_the_whole_script_and_checked_by_code(monkeypatch):
    items = [point(1, "realphoto"), point(2, "diagram", "急いだのには、二つの理由がありました。"), point(3, "chart")]
    asked, count = settle(monkeypatch, items, [
        {"index": 1, "type": "realphoto", "when": "1922, Soviet Union under Joseph Stalin", "where": "Moscow", "words": ["人事", "遠い言葉"],
         "people": [{"name": "スターリン", "look": "Joseph Stalin, 44"}, {"name": "プーチン", "look": "Vladimir Putin"}]},
        {"index": "2", "type": "illustration", "words": ["安全保障", "経済危機", "二つの理由"], "flags": ["Finland", 3]},
        {"index": 9, "type": "map"}])
    assert SCRIPT in asked[0] and count == 2
    # 名前のある人を、実際の写真に見える絵にしない。原稿に名前の無い人・原稿に無い言葉は落とす
    assert items[0]["type"] == "illustration" and [p["name"] for p in items[0]["scene"]["people"]] == ["スターリン"]
    assert items[0]["scene"]["words"] == ["人事"] and items[0]["scene"]["when"] == "1922, Soviet Union"
    # 「二つの理由」の中身は、近くの文から借りてよい
    assert items[1]["scene"]["words"] == ["安全保障", "経済危機", "二つの理由"] and items[1]["scene"]["flags"] == ["Finland"]
    assert items[2]["type"] == "chart" and "scene" not in items[2]  # 返らなかった場面は、抽出のまま


@pytest.mark.parametrize("excerpt, drawn", [
    ("東ロシアの人口密度はというと、なんと2.2人。", "illustration"),
    ("2030年までに、ロシア全体で最大1,100万人規模の労働力不足が生じます。", "illustration"),
    ("ロシア連邦全体の３分の２をこの東ロシアが占めています。", "chart"),
    ("モンゴルの、さらに半分です。", "chart"),
    ("1926年の人口は7,000人でしたが、1939年には15万人を超えています。", "chart"),
    ("議会でも賛成184、反対7で承認されました。", "chart")])
def test_chart_needs_numbers_that_give_a_length(monkeypatch, excerpt, drawn):
    for answered in ("chart", None):
        items = [point(1, "chart", excerpt)]
        settle(monkeypatch, items, [{"index": 1, "type": answered}])
        assert items[0]["type"] == drawn


def test_long_answers_are_not_cut_inside_a_word():
    for cut in (extractor._short, prompter._line):
        assert cut("the united triangle of three men", 24) == "the united triangle of"
        assert cut("the united  triangle", 20) == "the united triangle" and cut("あ" * 30, 24) == "あ" * 24 and cut(None, 9) == ""
        assert cut("the united triangle", 10) == "the united"


def test_photo_of_a_named_person_becomes_a_calm_painting(monkeypatch):
    items = [point(1, "realphoto", "スターリンは、その権限の本質を見抜いていました。")]
    settle(monkeypatch, items, [{"index": 1, "type": "realphoto", "people": [{"name": "スターリン", "look": "Joseph Stalin, 44"}]}])
    assert items[0]["type"] == "illustration" and items[0]["scene"]["style"] == "painted"
    assert "semi-realistic hand-drawn" in made(monkeypatch, items[0], design(style="papercut"))["prompt"]


def test_drawn_pictures_are_not_turned_into_photos(monkeypatch):
    items = [point(1, "illustration"), point(2, "realphoto")]
    settle(monkeypatch, items, [{"index": 1, "type": "realphoto"}, {"index": 2, "type": "realphoto"}])
    assert [i["type"] for i in items] == ["illustration", "realphoto"]


@pytest.mark.parametrize("kind", ["diagram", "chart", "map", "realphoto"])
def test_a_drawn_scene_stays_a_drawn_scene(monkeypatch, kind):
    """イメージ画像で始めて採用された341枚のうち、別の種類で終わったのは14枚だけだった。"""
    items = [point(1, "illustration")]
    settle(monkeypatch, items, [{"index": 1, "type": kind, "map_focus": "国境", "where": "Yakutsk"}])
    assert items[0]["type"] == "illustration" and items[0]["scene"]["where"] == "Yakutsk" and "map_focus" not in items[0]


def test_scene_failure_keeps_the_extraction_but_a_cancel_goes_through(monkeypatch):
    items = [point(1, "diagram")]
    assert settle(monkeypatch, items, RuntimeError("busy"))[1] == 0 and items == [point(1, "diagram")]
    with pytest.raises(extractor.RequestCancelled):
        settle(monkeypatch, items, extractor.RequestCancelled("stop"))


def test_map_needs_a_position_to_show(monkeypatch):
    items = [point(1, "diagram"), point(2, "map", map_focus="回廊", map_alt="diagram"), point(3, "diagram")]
    settle(monkeypatch, items, [{"index": 1, "type": "map"}, {"index": 2, "type": "illustration"},
                                {"index": 3, "type": "map", "map_focus": "国境と二つの国"}])
    assert [i["type"] for i in items] == ["diagram", "illustration", "map"]
    assert "map_focus" not in items[1] and items[2]["map_focus"] == "国境と二つの国" and items[2]["map_alt"] == "illustration"


def test_extraction_settles_scenes_only_for_russia_and_passes_the_lessons(monkeypatch):
    calls = []
    replies = iter([[point(1, "chart")], [{"index": 1, "type": "diagram", "where": "Moscow"}]])
    monkeypatch.setattr(extractor, "claude_query", lambda client, query, system, **k: calls.append((query, k)) or json.dumps(
        next(replies), ensure_ascii=False))
    found = extractor.extract_visual_points(None, SCRIPT, {"title": "題"}, 1, "国旗を入れる", worldview_preset="roshia",
                                            lessons="建物を東ロシアの物にした", type_examples=[
                                                {"sentence": "例の文", "given_type": "map", "correct_type": "illustration"}])
    assert found[0]["type"] == "diagram" and found[0]["scene"] == {"where": "Moscow"}
    assert all(text in calls[1][0] for text in ("国旗を入れる", "建物を東ロシアの物にした", "例の文"))
    assert "建物を東ロシアの物にした" not in calls[0][0] and calls[1][1]["workload"] == "diagram_selection"


# ---- 絵の指示 ----

def test_brief_always_carries_what_people_kept_fixing(monkeypatch):
    got = made(monkeypatch, point(scene=SCENE), design(people=["スターリン"], flags=["Russia"]))
    text = got["prompt"]
    assert text.startswith(prompter.BRIEF_MARK) and generator._build_full_prompt(text, "illustration") == text
    for needed in ("1922, early Soviet Union; a village in Yakutia", "This is not Moscow: no Kremlin", "no onion domes",
                   "「スターリン」 is Joseph Stalin, 44", "plain, everyday faces of mixed ages, not models", "no other famous politician",
                       "animals, vehicles, machines and landmarks not described above",
                   "#D9E1E8 (pale blue-grey)", "#A6192E (dark red)", "Low saturation", "「人事」 on the plate", "name plates 「スターリン」",
                   "Bold gothic (sans-serif)", "about one thirteenth of the picture height", "deep navy", "large brackets", "red connecting lines", "decorative gears, arrows.",
                   "all four edges", "paper-cut"):
        assert needed in text, needed
    assert "Soviet Union (red with a small gold hammer" in text  # ソ連の時代に、今のロシアの旗を出さない
    assert got["allowed_terms"] == ["書記長", "人事", "スターリン"] and got["used_labels"] == ["人事", "スターリン"]
    assert got["scene"] == SCENE and len(text) < 2600  # 決まりが長くなって、絵の中身が薄まらない


@pytest.mark.parametrize("flag, when, name", [
    ("Russia", "1937, Soviet Union", "Soviet Union"), ("Russian Federation", "1944", "Soviet Union"),
    ("Russia", "1992–1995, post-Soviet Russia", "Russia"), ("Russia", "today", "Russia"), ("Russia", "1922 and 2026", "Russia"),
    ("USSR", "1961", "Soviet Union"), ("Soviet Union", "1905", "Russian Empire"), ("eu", "1995", "European Union")])
def test_flags_belong_to_the_time_of_the_scene(flag, when, name):
    assert prompter._flag(flag, when).startswith(f"{name} (")


def test_nobody_is_added_to_a_scene_without_people(monkeypatch):
    """二つの管区の図に、頼んでいない見物人4人と石油の機械が描かれた（2027-01-01 の試し描き）。"""
    empty = made(monkeypatch, point(1, "diagram"), design(words=[{"text": "人事", "at": "left"}, {"text": "書記長", "at": "right"}]))["prompt"]
    assert "PEOPLE: nobody, unless PICTURE describes them" in empty and "No onlookers and no other famous politician." in empty
    crowd = made(monkeypatch, point(1, "illustration", scene={"crowd": "Six Sakha villagers in felt coats."}), design())["prompt"]
    assert "PEOPLE: Six Sakha villagers in felt coats. They are local" in crowd and "nobody" not in crowd


def test_a_person_described_by_name_gets_the_likeness_and_the_plate(monkeypatch):
    scene = {"people": [{"name": "スターリン", "look": "Joseph Stalin, 46, thick mustache"}, {"name": "ルイコフ", "look": "Alexei Rykov, 45, long face"}]}
    one = design(people=[], picture="Stalin hands three stamped papers to party secretaries across a wooden desk in a 1925 office.")
    prompt = made(monkeypatch, point(1, "illustration", scene=scene), one)["prompt"]
    assert "1 named person: 「スターリン」 is Joseph Stalin, 46" in prompt and "ルイコフ" not in prompt


def test_moscow_scene_may_show_moscow_and_a_church_may_have_domes(monkeypatch):
    moscow = dict(SCENE, where="Red Square, Moscow")
    got = made(monkeypatch, point(scene=moscow), design(picture=PICTURE + " The Kremlin wall stands behind."))
    assert "This is not Moscow" not in got["prompt"] and "Kremlin wall" in got["prompt"]
    church = made(monkeypatch, point(excerpt="村の教会は壊されました。", scene=dict(SCENE, people=[])), design(words=[]))
    assert "no Kremlin" in church["prompt"] and "onion domes" not in church["prompt"]


def test_colors_follow_the_directions_of_the_job(monkeypatch):
    got = made(monkeypatch, point(), design(), instructions="配色　背景色：#ffeedd、メイン：#1B365D、サブ・比較：#123456")
    assert "background #FFEEDD," in got["prompt"] and "main #1B365D (deep navy)" in got["prompt"]
    assert "comparison #123456," in got["prompt"] and "neutral #E5A91A (ochre)" in got["prompt"]


def test_words_not_in_the_script_and_cautions_are_dropped(monkeypatch):
    got = made(monkeypatch, point(scene=SCENE), design(
        picture=PICTURE + " No text in image. Do not draw a gear. The wall is navy (#1B365D).",
        words=[{"text": "権力の源泉"}, {"text": "人事"}, {"text": "人事"}, {"text": "全国"}, {"text": "一手"}, {"text": "書記長"}]))
    assert got["used_labels"] == ["人事", "全国", "一手", "スターリン"] and "権力の源泉" not in got["prompt"]
    picture = got["prompt"].split("PICTURE: ")[1].split("\n")[0]
    assert "No text" not in picture and "gear" not in picture and "#1B365D" not in picture


def test_no_text_mode_and_real_photo(monkeypatch):
    silent = made(monkeypatch, point(scene=SCENE), design(), no_text_mode=True)
    assert silent["no_text"] is True and silent["used_labels"] == [] and "WORDS: none." in silent["prompt"]
    assert "「人事」" not in silent["prompt"] and "small plate" not in silent["prompt"]
    photo = made(monkeypatch, point(kind="realphoto", scene=SCENE), design())
    assert "photorealistic documentary photograph" in photo["prompt"] and "do not show the face of any real person" in photo["prompt"]
    assert "「人事」" not in photo["prompt"] and "COLORS:" not in photo["prompt"] and photo["used_labels"] == []


# ---- グラフ ----

@pytest.mark.parametrize("text, value", [
    ("1億4,400万人", 144_000_000), ("13万5,000人", 135_000), ("3千万人", 30_000_000), ("７.５％", 7.5), ("6割", 60), ("四割", 40),
    ("３分の２", 200 / 3), ("四分の一", 25), ("20〜25％", 22.5),
    ("3割から4割", 35), ("300万人から400万人", 3_500_000), ("2〜3万人", 25_000), ("中国から34万人", 340_000),
    ("1から2％程度", 1.5), ("3.2％から16.7％へ", None), ("39万人から2020年代には13万人台へ", None), ("1990年の3.2％", 3.2), ("賛成184", 184), ("多数", None), ("", None)])
def test_numbers_are_read_from_the_script(text, value):
    assert prompter._amount(text) == (value if value is None else pytest.approx(value))


def chart(form, *items):
    return prompter._chart_line({"form": form, "items": [{"name": name, "shown": shown} for name, shown in items]})


def test_chart_lengths_are_calculated_not_guessed():
    thin = chart("pie", ("極東", "5％"))
    assert "「極東」「5％」 fills one twentieth of the circle; the remaining nineteen twentieths of the circle" in thin and "leader line" in thin
    both = chart("pie", ("シベリア", "1700万人"), ("極東", "800万人"))
    assert "「1700万人」 fills two thirds of" in both and "「800万人」 fills one third of" in both and "the remaining" not in both
    assert "share one plate inside their slice" in both and "leader line" not in both
    bars = chart("bar", ("1917年", "20万人"), ("1921年", "70万人"), ("1933年", "350万人"))
    assert "「20万人」, one twentieth as tall as" in bars and "「70万人」, one fifth as tall as" in bars and "「350万人」, the tallest bar." in bars
    line = chart("line", ("1926年", "150万人"), ("1991年", "900万人"))
    assert "line chart" in line and "「150万人」, one sixth as high as the highest point; " in line and "「900万人」, the highest point." in line
    assert "「半分」 fills half of the circle" in chart("pie", ("東側", "半分"))
    assert "「11％下落」, the after bar is nine tenths as tall as its before bar" in chart("down", ("実質GDP", "11％下落"))
    up = chart("up", ("兵力", "2割"))
    assert "「2割」, the before bar is five sixths as tall as its after bar" in up and not chart("down", ("a", "120%"))
    assert "almost as tall as the tallest bar" in chart("bar", ("a", "99"), ("b", "100")) and chart("bar", ("a", "0人"), ("b", "5人"))
    assert "「99％」 fills almost all of the circle" in chart("pie", ("a", "99％"))


@pytest.mark.parametrize("form, items", [
    ("bar", (("侵攻直前", "20〜25％"), ("数週間後", "75〜80％"))), ("line", (("1926年", "150万人"), ("1991年", "900万人"))),
    ("pie", (("極東", "5％"),)), ("pie", (("故郷へ引き返した人", "3割から4割"),)), ("down", (("実質GDP", "11％下落"),)),
    ("up", (("兵力", "2割"),))])
def test_no_calculated_number_can_end_up_in_the_picture(form, items):
    """本番の試しで、目安の「29」「100」が棒の上に書かれた。原稿の数字のほかに、数字を1つも渡さない（2027-01-01）。"""
    text = chart(form, *items)
    assert text and not re.search(r"\d", re.sub("「[^」]*」", "", text))
    assert "never written" in text and "the marks 「」 themselves are not drawn" in text


@pytest.mark.parametrize("asked, items, excerpt, form, shown", [
    # 本番の試しで、賛成率の「20〜25％」と「75〜80％」が、増えた割合として描かれた（2027-01-01）
    ("up", (("侵攻直前", "20～25％"), ("数週間のうちに", "75～80％")), "侵攻直前まで20～25％程度だった賛成率は、数週間のうちに75～80％へと急騰します。",
     "bar", ["20～25％", "75～80％"]),
    ("down", (("投資", "45％減少"), ("株式市場", "6割")), "投資は45％減少し、株式市場は6割もの価値を失います。", "down", ["45％減少", "6割減"]),
    ("down", (("支持率", "20％"),), "支持率は20％まで下落しました。", "bar", ["20％"]),
    ("down", (("生産", "３分の２"),), "生産は３分の２に減りました。", "bar", ["３分の２"]),
    ("down", (("軍", "50万人"),), "軍は50万人減りました。", "bar", ["50万人"]),
    ("down", (("成長率", "5％"),), "成長率はマイナス5％でした。", "down", ["5％減"]),
    ("down", (("賃金", "3割以上"),), "賃金は3割以上下がりました。", "down", ["3割以上減"]),
    ("up", (("兵力", "２割"),), "兵力は２割増えました。", "up", ["２割増"]), ("up", (("GDP", "3倍"),), "GDPは3倍に増えました。", "up", ["3倍"]),
    ("down", (("投資", "45％"), ("失業率", "20％")), "投資は45％減少し、失業率は20％になりました。", "down", []),
    ("pie", (("極東", "5％"),), "極東は5％減りました。", "pie", ["5％"])])
def test_a_level_is_not_drawn_as_a_change(asked, items, excerpt, form, shown):
    got = prompter._change_or_level(asked, [{"name": name, "shown": text} for name, text in items], excerpt)
    assert (got[0], [one["shown"] for one in got[1]]) == (form, shown)


def test_level_bars_and_times_reach_the_picture_with_the_right_lengths(monkeypatch):
    ex = point(kind="chart", excerpt="侵攻直前まで20～25％程度だった賛成率は、数週間のうちに75～80％へと急騰します。")
    got = made(monkeypatch, ex, design(words=[], chart={"form": "up", "items": [
        {"name": "侵攻直前", "shown": "20～25％"}, {"name": "数週間のうちに", "shown": "75～80％"}]}))
    assert "「20～25％」, three tenths as tall as the tallest bar; 「数週間のうちに」「75～80％」, the tallest bar" in got["prompt"]
    assert "before bar" not in got["prompt"]
    assert "the before bar is one third as tall as its after bar" in chart("up", ("GDP", "3倍"))
    assert "just over half as tall as" in chart("down", ("投資", "45％減少")) and "just under half as tall as" in chart("down", ("a", "55％減"))


def test_federal_districts_are_described_only_when_the_script_names_them(monkeypatch):
    picture = "A large map of present-day Russia fills the frame, with the two eastern regions raised above the rest in two colors, rivers and lakes."
    two = made(monkeypatch, point(excerpt="シベリア連邦管区と極東連邦管区という二つの行政区域です。"), design(picture=picture, words=[]))["prompt"]
    assert "Chukotka at the northeastern tip" in two and "from Omsk, Novosibirsk" in two and "Ural Federal District" not in two
    assert "Federal District" not in made(monkeypatch, point(excerpt="シベリアは広い土地です。"), design(picture=picture, words=[]))["prompt"]


def test_numbers_that_cannot_be_compared_make_no_chart():
    # 比べる相手の無い数・読めない数・足すと100%を超える割合
    assert not any((chart("bar", ("a", "5人")), chart("bar", ("a", "多数"), ("b", "2")), chart("pie", ("a", "60%"), ("b", "70%")),
                    chart("pie", ("a", "800万人")), chart("bar")))


def test_the_chart_comes_first_and_its_motif_stays_small(monkeypatch):
    excerpt = "ロシア連邦全体の３分の２をこの東ロシアが占めています。"
    one = design(type="chart", words=[], chart={"form": "pie", "items": [{"name": "東ロシア", "shown": "３分の２"}]})
    lines = made(monkeypatch, point(1, "chart", excerpt), one)["prompt"].split("\n")
    assert lines[1].startswith("CHART, the main subject: one pie chart") and "fills two thirds of the circle" in lines[1]
    assert lines[2].startswith("PICTURE: smaller, beside the chart")


def test_single_number_is_not_forced_into_a_chart(monkeypatch):
    ex = point(kind="chart", excerpt="党員は350万人に増えました。")
    got = made(monkeypatch, ex, design(words=[{"text": "350万人"}], chart={"form": "bar", "items": [{"name": "党員", "shown": "350万人"}]}))
    assert got["type"] == "illustration" and "CHART" not in got["prompt"] and "「350万人」" in got["prompt"]
    ex = point(kind="chart", excerpt="党員は20万人から350万人に増えました。")
    got = made(monkeypatch, ex, design(chart={"form": "bar", "items": [{"name": "", "shown": "20万人"}, {"name": "党員", "shown": "350万人"}]}))
    assert got["type"] == "chart" and "「350万人」, the tallest bar" in got["prompt"] and got["used_labels"] == ["20万人", "党員", "350万人"]


# ---- 描く前の点検 ----

@pytest.mark.parametrize("bad, reason", [
    (dict(picture="A hand."), "短すぎる"),
    (dict(picture=PICTURE + " The Kremlin towers rise behind."), "モスクワの建物"),
    (dict(picture=PICTURE + " Vladimir Putin stands beside the desk."), "プーチン"),
    (dict(picture=PICTURE + " An unnamed male silhouette stands in the back."), "影だけ"),
    (dict(picture=PICTURE + " Two blank cards hang on the wall."), "中身の空いた札"),
])
def test_clear_faults_are_redesigned_once_before_any_picture(monkeypatch, bad, reason):
    items = [point(1, scene=SCENE), point(2, scene=SCENE)]
    good = design(picture=PICTURE + " Fixed.")
    asked = answer(monkeypatch, [{"index": 1, "designs": [design()]}, {"index": 2, "designs": [design(**bad)]}],
                   [{"index": 2, "designs": [good]}])
    first, second = prompter.generate_prompts_batch(None, items, "題", "", "roshia")
    assert len(asked) == 2 and reason in asked[1] and '"index": 1,\n  "type"' not in asked[1]  # 外れた場面だけを頼み直す
    assert "Fixed." in second["prompt"] and "Fixed." not in first["prompt"]


def test_second_failure_still_draws_and_is_not_asked_again(monkeypatch):
    bad = [{"index": 1, "designs": [design(picture=PICTURE + " Two blank cards hang on the wall.")]}]
    for reply in (bad, RuntimeError("busy"), []):
        asked = answer(monkeypatch, bad, reply)
        got = prompter.generate_prompts_batch(None, [point(scene=SCENE)], "題", "", "roshia")
        assert len(asked) == 2 and got[0]["prompt"].startswith(prompter.BRIEF_MARK) and not got[0].get("fallback")


def test_people_named_in_the_script_are_not_a_fault(monkeypatch):
    asked = answer(monkeypatch, [{"index": 1, "designs": [design(picture=PICTURE + " Joseph Stalin sits at the desk.")]}])
    prompter.generate_prompts_batch(None, [point(scene=SCENE)], "題", "", "roshia")
    assert len(asked) == 1


def test_missing_design_is_asked_again_by_the_usual_way(monkeypatch):
    asked = answer(monkeypatch, [{"index": 1, "designs": [design()]}], [{"index": 2, "designs": [design()]}])
    got = prompter.generate_all_prompts(None, [point(1), point(2)], "題", worldview_preset="roshia", lessons="旗を入れた")
    assert len(asked) == 2 and all("旗を入れた" in query for query in asked)
    assert [g["index"] for g in got] == [1, 2] and not any(g.get("fallback") for g in got)


# ---- 候補・地図・作り直し ----

def test_pair_mixed_and_map_candidates(monkeypatch):
    pair = made(monkeypatch, point(scene=SCENE), [design(), design(picture="Close view: " + PICTURE)], candidate_mode="pair")
    shown = candidates.expand([pair], "pair", "data")
    assert [e["filename"] for e in shown] == ["diagram_001_a.png", "diagram_001_b.png"]
    assert "Close view" in shown[1]["prompt"] and all(e["scene"] == SCENE and e["prompt"].startswith(prompter.BRIEF_MARK) for e in shown)
    mixed = made(monkeypatch, point(scene=SCENE), [design(), design(type="illustration"), design(type="diagram", words=[
        {"text": "人事"}, {"text": "書記長"}]), design(type="map", map_spec={"focus": ["RUS"]})], candidate_mode="mixed", map_mode="data")
    assert [v["type"] for v in mixed["variants"]] == ["illustration", "diagram"]  # 3案まで・同じ種類は重ねない
    mapped = made(monkeypatch, point(kind="map", map_focus="国境", map_alt="diagram"), {"map_spec": {"focus": ["RUS"]}}, map_mode="data")
    assert mapped["map_spec"] == {"focus": ["RUS"]} and mapped["map_focus"] == "国境" and mapped["map_alt"] == "diagram"
    assert candidates.expand([mapped], "single", "data")[0]["render"] == "map"
    lost = made(monkeypatch, point(kind="map", map_alt="diagram"), design(), map_mode="data")
    assert lost["fallback"] is True and lost["type"] == "diagram"  # 地図の指定が無ければ、返らなかったのと同じ


def test_retype_keeps_the_scene_and_passes_the_lessons(monkeypatch):
    asked = answer(monkeypatch, [{"index": 1, "designs": [design(type="diagram", words=[{"text": "人事"}, {"text": "書記長"}])]}])
    settings = {"user_instructions": "", "worldview_preset": "roshia", "no_text_mode": False, "title": "題"}
    before = f"{prompter.BRIEF_MARK}. x\nPICTURE: Three desks in a row.\nLOOK: y"
    item = dict(point(kind="diagram", scene=SCENE), prompt=before)
    entry = retype.design(item, "diagram", settings, "diagram_001__e1.png", client=object(), lessons="顔を平凡にした")
    assert entry["scene"] == SCENE and "1922, early Soviet Union" in entry["prompt"]
    assert "顔を平凡にした" in asked[0] and "Three desks in a row." in asked[0] and "LOOK: y" not in asked[0]
    assert "Joseph Stalin, 44" in asked[0]


# ---- 16:9 のまま描く ----

def test_brief_is_drawn_in_16_9_without_side_bars_or_the_photo_mark(tmp_path):
    asked = []

    def generate(**options):
        asked.append(options)
        if len(asked) == 2:
            raise ValueError("unsupported size")
        width, height = map(int, options["size"].split("x"))
        with BytesIO() as buffer, Image.new("RGB", (width, height), "navy") as image:
            image.save(buffer, format="PNG")
            return SimpleNamespace(data=[SimpleNamespace(b64_json=base64.b64encode(buffer.getvalue()).decode())])
    gen = generator.ParallelImageGenerator("gpt-image", initialize_ai=False)
    gen.openai_client = SimpleNamespace(images=SimpleNamespace(generate=generate))
    items = [{"index": n, "type": kind, "prompt": f"{prompter.BRIEF_MARK}. {n}"} for n, kind in ((1, "illustration"), (2, "diagram"))]
    for item in items:
        prompt = generator._build_full_prompt(item["prompt"], item["type"])
        assert gen._dispatch_sync_generate(prompt, tmp_path / f"{item['index']}.png") == (True, "")
    assert gen._dispatch_sync_generate("Style: an earlier design", tmp_path / "3.png") == (True, "")
    assert [a["size"] for a in asked] == ["1536x864", "1536x864", "1536x1024", "1536x1024"]  # 断られた時だけ、前の大きさで描く
    with Image.open(tmp_path / "1.png") as image:
        assert image.size == (1536, 864) and image.getcolors() == [(1536 * 864, (0, 0, 128))] and not photo_mark.present(image)


def test_gemini_is_also_asked_for_16_9(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(generator, "_save_as_16_9", lambda *a: None)
    part = SimpleNamespace(inline_data=SimpleNamespace(mime_type="image/png", data=b"x"), text=None)
    client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **k: asked.append(k["config"]) or SimpleNamespace(parts=[part])))
    for prompt in (f"{prompter.BRIEF_MARK}. x", "Style: x"):
        assert generator._sync_generate_image_gemini(client, prompt, tmp_path / "1.png") == (True, "")
    assert asked[0].image_config.aspect_ratio == "16:9" and asked[1].image_config is None


def test_material_studio_can_still_copy_these_files():
    """素材スタジオの写し（scripts/copy_zukai.py）は、この行の回数まで決めて写す。増減すると、写しが止まる。"""
    root = Path(extractor.__file__).resolve().parent
    for name, lines in {
        "extractor.py": ("import type_feedback\n", "from utils import claude_query, parse_json_object, parse_json_array\n",
                         'os.environ.get("EXTRACTOR_MODEL", "")'),
        "prompter.py": ("from utils import claude_query, parse_json_array\n", "from job_control import JobCancelled, check_cancel\n",
                        'os.environ.get("PROMPTER_MODEL", "")'),
        "candidates.py": ("from generator import image_filename\n", "from prompter import TYPE_LABELS\n"),
    }.items():
        text = (root / name).read_text(encoding="utf-8")
        assert all(text.count(line) == 1 for line in lines), name
