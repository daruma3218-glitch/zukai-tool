"""Publication-gated media retirement. Never remove a project directory.

The daily PC check attests the public video, ownership, card, date and
bindings. The studio independently validates project identity and activity.
Only a verified text snapshot can authorize the exact file list in a journal.
"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import threading
import time
import unicodedata
import zipfile
from datetime import datetime, timezone, timedelta

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PUBLIC = Ed25519PublicKey.from_public_bytes(bytes.fromhex(
    "54ca42f8965c06ba4563f54f33ac2cbc389324e5c3326b324aedf1b58a669cdc"))
PURPOSE = "studio-history-v1"
LINK_ONLY = "studio-link-v1"
JOB = re.compile(r"[0-9]{8}_[0-9]{6}(?:_[a-f0-9]{6})?")
PICTURES = {"images", "material_assets", "thumbs", "images_recovery_originals"}
EXT = {".png", ".jpeg", ".jpg", ".webp"}
LOCK = threading.RLock()
JST = timezone(timedelta(hours=9))


class Hold(ValueError):
    pass


def check(ok, reason="unconfirmed"):
    if not ok:
        raise Hold(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(packet, now, *, allow_links=False):
    check(isinstance(packet, str) and len(packet) <= 1400)
    data = base64.b64decode(packet, validate=True)
    PUBLIC.verify(data[:64], data[64:])
    p = json.loads(data[64:])
    info = allow_links and p["purpose"] == LINK_ONLY
    blocks = p.get("blocks", [])
    check(isinstance(blocks, list) and len(blocks) <= 8 and (not blocks or (p.get("doc") and p["card"]))
          and all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int
                  and 800 <= pair[0] <= 40000 and re.fullmatch("[0-9a-f]{32}", pair[1]) for pair in blocks)
          and len({pair[1] for pair in blocks}) == len(blocks), "publication")
    parts = p.get("parts", [])
    check(isinstance(parts, list) and len(parts) <= 12 and
          all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int and 5 <= pair[0] <= 96
              and re.fullmatch("[0-9a-f]{24}", pair[1]) for pair in parts)
          and len({pair[1] for pair in parts}) == len(parts)
          and (not p.get("doc") or re.fullmatch("[0-9a-f]{64}", p["doc"])), "publication")
    check((info or p["purpose"] == PURPOSE) and p["channel"] in {"otona", "economy", "russia", "success"}
          and ((info and not p["card"] and parts) or re.fullmatch("[a-zA-Z0-9]{8}", p["card"]))
          and re.fullmatch("[a-zA-Z0-9_-]{11}", p["video"])
          and (p["job"] == "" or re.fullmatch(r"[0-9]{8}_[0-9]{6}_[a-f0-9]{6}", p["job"]))
          and (p["diagram"] == "" or JOB.fullmatch(p["diagram"]))
          and (p["script"] == "" or re.fullmatch("[0-9a-f]{64}", p["script"]))
          and type(p["checked"]) is int and type(p["published"]) is int
          and 0 < p["published"] <= p["checked"] - (0 if info else 30 * 86400) and 0 <= now - p["checked"] < 21600,
          "publication")
    return p


def archive_dir(d):
    return d.parent.parent / "studio_history"


def marker(d):
    return archive_dir(d) / (d.name + ".json")


def retired(d):
    return bool(JOB.fullmatch(d.name) and marker(d).exists())


def pinned(d):
    return (archive_dir(d) / (d.name + ".keep")).exists()


def write(path, raw):
    path.parent.mkdir(exist_ok=True)
    check(not path.parent.is_symlink() and not path.is_symlink())
    tmp = path.with_suffix("." + secrets.token_hex(12) + ".tmp")
    with tmp.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read(path, default=None):
    check(not path.is_symlink())
    if not path.exists() and default is not None:
        return default
    check(path.is_file() and path.stat().st_size <= 32_000_000, "metadata")
    return json.loads(path.read_bytes())


def folders(output):
    check(not output.is_symlink())
    for d in sorted(output.iterdir(), reverse=True):
        if JOB.fullmatch(d.name):
            check(not d.is_symlink() and d.is_dir())
            yield d


def manuscript(d):
    path = d / "manuscript.txt"
    check(not path.is_symlink() and path.stat().st_size < 16_000_000)
    return path.read_text(encoding="utf-8-sig")


def normalized(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"^[#\s]*(?:【章】|【見出し】)?\s*(?:第?\s*[\d一二三四五六七八九十]+\s*章)?", "", text)
    return re.sub(r"[\W_]", "", text)


def heading_match(body, parts):
    """Only a reading aid, never authority to retire media. No fuzzy search."""
    if not parts or len(body) > 300000:
        return False
    lines = [normalized(line) for line in body.splitlines() if 5 <= len(line) <= 130]
    keys = [digest(line.encode())[:24] for line in lines if 5 <= len(line) <= 96]
    start = count = chars = 0
    for size, key in parts:
        if key in keys[start:]:
            start = keys.index(key, start) + 1
            chars += size
            count += 1
    return count >= 3 and chars >= 20 and count * 5 >= len(parts) * 3


def link_file(d):
    # Keep observations out of the immutable project and its modification times.
    return archive_dir(d) / (d.name + ".release.json")


def link_info(d):
    row = read(link_file(d), {})
    if not row:
        return {}
    check(re.fullmatch(r"[a-zA-Z0-9_-]{11}", row["video"]))
    return dict(row, day=datetime.fromtimestamp(row["published"], JST).strftime("%Y/%m/%d"))


def observe(d, p, source):
    """Conflicts hold both versions. Stored observations cannot authorize cleanup."""
    check(not archive_dir(d).is_symlink() and not (archive_dir(d) / "stop").exists(), "protected")
    path = link_file(d)
    before = read(path, {})
    row = {k: p[k] for k in ("video", "published", "card", "channel")}
    if before:
        if (any(before[k] != row[k] for k in ("video", "published", "channel")) or
                (before["card"] and row["card"] and before["card"] != row["card"])):
            write(path, json.dumps(dict(before, conflict=True)).encode())
            raise Hold("publication_conflict")
        check(not before.get("conflict"), "publication_conflict")
        if before["source"] == "captions":
            return  # Matched by the spoken words, and it carries the cleanup date staff see (release_cleanup.note).
        if source in ("chapter", "headings") and before["source"] in ("document", "card", "script"):
            return
        if source == "headings" and before["source"] != source:
            return
        row["card"] = row["card"] or before["card"]
    row.update(source=source, checked=p["checked"])
    if before != row:
        write(path, json.dumps(row).encode())


def related_chapters(output, proof, diagram, safe):
    """Find a whole chapter, optionally preceded by a short introduction.

    These observations are independent of resolve(). Multiple chapter versions
    are useful for browsing. None of them is a full project authorization.
    """
    blocks = proof.get("blocks")
    if not blocks or not proof.get("doc") or not proof["card"] or (diagram and proof["channel"] != "russia"):
        return 0
    matches = 0
    for d in folders(output):
        if not (d / "manuscript.txt").exists() or retired(d):
            continue
        if diagram:
            code = read(d / "request.json", {}).get("card")
            if code and code != proof["card"]:
                continue
        else:
            ctx = read(d / "material_context.json", {})
            if ctx:
                if ctx.get("trello_url") or ctx.get("job_id") != d.name or ctx.get("channel_id") != proof["channel"]:
                    continue
            else:
                raw = read(d / "job.json", {}).get("channel_id")
                ch = {"keizai": "economy", "seikou": "success", "roshia": "russia"}.get(raw, raw)
                if ch != proof["channel"]:
                    continue
        body = manuscript(d)
        if len(body) > 300000:
            continue
        plain = re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", body).casefold())
        if any(size <= len(plain) <= size * 4 // 3 and digest(plain[-size:].encode())[:32] == key
               for size, key in blocks):
            check(safe(d), "busy")
            observe(d, proof, "chapter")
            matches += 1
    if matches:
        print(f"[release-chapters] studio={'diagram' if diagram else 'material'} "
              f"video_key={digest(proof['video'].encode())[:12]} matched={matches} mode=link", flush=True)
    return matches


def resolve(output, proof, diagram):
    """The PC authenticates the video. Confirm identity from the studio's own data."""
    expected = proof["diagram" if diagram else "job"]
    found, hints = [], []
    if diagram and proof["channel"] != "russia":
        return None, ""
    for d in folders(output):
        if diagram:
            code = read(d / "request.json", {}).get("card", "")
        else:
            ctx = read(d / "material_context.json", {})
            if not ctx:
                # Pre-studio jobs may lack channel or project provenance. No retirement.
                continue
            if ctx["channel_id"] != proof["channel"] or ctx["job_id"] != d.name:
                continue
            code = ""
            if ctx.get("trello_url"):
                code = ctx["project_id"].removeprefix("trello-")
                if ctx["project_id"] != "trello-" + code or ctx["trello_url"] != "https://trello.com/c/" + code:
                    continue
            elif not re.fullmatch("ms-[a-f0-9]{32}", ctx["project_id"]):
                continue
        if code and proof["card"]:
            if code == proof["card"]:
                found.append((d, "card"))
            continue
        if not ((proof["script"] or proof.get("doc") or proof.get("parts")) and
                (d / "manuscript.txt").is_file()):
            continue
        body = manuscript(d)
        text = re.sub(r"\s+", "", body)
        plain = re.sub(r"(?m)^[ \t]*【章】", "", body)
        plain = re.sub(r"\s+", "", plain)
        if (not code and proof["card"] and len(text) >= 500 and
                digest(text.encode()) == proof["script"]):
            found.append((d, "script"))
        elif (not code and proof["card"] and len(plain) >= 1500 and
              digest(plain.encode()) == proof.get("doc")):
            found.append((d, "document"))
        elif heading_match(body, proof.get("parts")):
            hints.append((d, "headings"))
    if not found and not hints:
        return None, ""
    # Repeated episodes and alternate generations must never pick the first match.
    matches = found or hints
    check(len(matches) == 1 and (not expected or matches[0][0].name == expected), "ambiguous")
    if found and hints:
        raise Hold("ambiguous")
    return matches[0]


def identify(output, proof, diagram):
    d, source = resolve(output, proof, diagram)
    return None if source == "headings" or proof.get("purpose") == LINK_ONLY else d


def eligible(d, diagram):
    check(not pinned(d) and not archive_dir(d).is_symlink() and not (archive_dir(d) / "stop").exists(), "protected")
    check(read(d / "job.json")["status"] == "completed" and manuscript(d).strip(), "in_use")
    protected = set()
    if diagram:
        check(isinstance(read(d / "adoption.json", {"adopted": {}})["adopted"], dict), "adoption")
        check(read(d / "selection.json", {"needs_revision": {}})["needs_revision"] == {}, "revision")
        check(all(e["status"] in {"ok", "failed"} for e in
                  read(d / "edits.json", {"edits": []})["edits"]), "editing")
        check(read(d / "request.json") and read(d / "manifest.json"), "settings")
    else:
        import material_comments
        doc = read(d / "material_library.json")
        check(isinstance(doc["selections"], dict) and isinstance(doc["candidates"], dict)
              and doc["flags"] == {} and material_comments.counts(d)["open"] == 0
              and all(op["status"] in {"completed", "failed"} for op in doc["requests"].values()), "editing")
        ctx = read(d / "material_context.json")
        check(ctx.get("profile") or ctx.get("generation_settings"), "settings")
        for variants in doc["candidates"].values():
            for item in variants:
                if item.get("origin") in {"upload", "reference", "import"} or item.get("label") in {
                        "取り込んだ候補", "取り込んだ元画像"}:
                    protected.add(item["filename"])
        protected.update(doc.get("protected_uploads", []))
    return protected


def stamp(path):
    s = path.lstat()
    check(stat.S_ISREG(s.st_mode), "file_type")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def inventory(d, published, protected, automatic=()):
    text, targets = {}, {}
    total = 0

    def failed(exc):
        raise exc

    for parent, dirs, names in os.walk(d, onerror=failed):
        folder = Path(parent)
        check(not folder.is_symlink() and all(not (folder / n).is_symlink() for n in dirs), "link")
        for name in sorted(names):
            path = folder / name
            rel = path.relative_to(d)
            key = rel.as_posix()
            attrs = stamp(path)
            ext = path.suffix.lower()
            cache = rel.parts[0] == "thumbs" and ext in EXT
            check(not name.startswith(".") and ext != ".tmp", "writing")
            check(cache or key in automatic or attrs[3] <= published * 1_000_000_000, "later_edit")
            if ext in {".json", ".txt", ".md", ".csv", ".jsonl", ".log"}:
                total += attrs[2]
                check(total <= 48_000_000, "large_record")
                raw = path.read_bytes()
                if ext == ".json":
                    json.loads(raw)
                else:
                    raw.decode("utf-8-sig")
                text[key] = digest(raw)
            elif (len(rel.parts) >= 2 and rel.parts[0] in PICTURES and ext in EXT
                  and key not in protected and not any(x.lower().startswith(
                      ("reference", "original_upload", "upload", "character_ref")) for x in rel.parts)):
                targets[key] = attrs
    return text, targets


def snapshot(d, hashes):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name in sorted(hashes):
            raw = (d / name).read_bytes()
            check(digest(raw) == hashes[name], "changed")
            z.writestr(zipfile.ZipInfo(name), raw, compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def verify_snapshot(raw, hashes):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        check(sorted(z.namelist()) == sorted(hashes) and
              all(digest(z.read(k)) == v for k, v in hashes.items()), "readback")


def cleanup(output, packet, diagram, safe, mirror=None, staged=None):
    """Called inside the studio's write barrier. Resume ONLY with fresh proof."""
    p = verify(packet, time.time(), allow_links=True)
    d, source = resolve(output, p, diagram)
    if not d:
        if related_chapters(output, p, diagram, safe):
            return "linked_only"
        return "no_match"
    check(safe(d), "busy")
    old = read(marker(d), {})
    if old and old["state"] == "prepared":
        check(all(old["binding"][key] == p[key] for key in ("video", "published", "channel", "card")), "changed")
    observe(d, p, source)
    print(f"[release-link] studio={'diagram' if diagram else 'material'} source={source} "
          f"video_key={digest(p['video'].encode())[:12]} job_key={digest(d.name.encode())[:12]} "
          f"mode={'link' if p['purpose'] == LINK_ONLY or source == 'headings' else 'review'}", flush=True)
    if source == "headings" or p["purpose"] == LINK_ONLY:
        return "linked_only"
    # The deletion branch accepts only a fresh full 30-day attestation.
    check(verify(packet, time.time()) == p, "publication")
    if old and old["state"] == "done":
        return "already_done"
    check(safe(d), "busy")
    protected = eligible(d, diagram)
    hashes, targets = inventory(d, p["published"], protected)
    binding = {k: p[k] for k in ("card", "channel", "published", "video", "script", "job", "diagram")}
    if source == "document":
        binding["doc"] = p["doc"]
    check("manuscript.txt" in hashes and "job.json" in hashes and
          ("prompts.json" in hashes or "manifest.json" in hashes or "rows_progress.json" in hashes), "incomplete")
    # The same parser used in the staff viewer must succeed before deleting anything.
    check(header(d, diagram) and details(d, diagram), "history")
    path = archive_dir(d) / (d.name + ".zip")
    check(not path.is_symlink())
    if old:
        check(old["state"] == "prepared" and old["binding"] == binding and old["text"] == hashes
              and all(old["files"].get(name) == v for name, v in targets.items()), "changed")
        record = old
    else:
        if not targets:
            return "no_media"
        # A pending staff export can hold hard links to these same images.
        # Index only matching temporary copies, never backups or staff ZIPs.
        copies = staged(d, targets) if staged else {}
        payload = snapshot(d, hashes)
        check(shutil.disk_usage(d).free > len(payload) + 8_000_000, "space")
        write(path, payload)
        verify_snapshot(path.read_bytes(), hashes)
        oid = mirror(payload) if mirror else ""
        record = dict(state="prepared", binding=binding, text=hashes, files=targets, staged=copies,
                      sha=digest(payload), mirror=oid, at=int(time.time()))
    saved = path.read_bytes()
    check(digest(saved) == record["sha"], "readback")
    verify_snapshot(saved, hashes)
    check(verify(packet, time.time()) == p and safe(d) and eligible(d, diagram) == protected
          and inventory(d, p["published"], protected) == (hashes, targets), "changed")
    if not old:
        write(marker(d), json.dumps(record).encode())
    check(read(marker(d)) == record)
    # Never unlink a path supplied by the network or by a saved journal.
    # Re-enumerate after every interruption and refuse changed files.
    if staged:
        staged(d, record["files"], record["staged"])
    for name, attrs in targets.items():
        file = d / name
        check(not pinned(d) and not (archive_dir(d) / "stop").exists()
              and file.resolve(strict=True) == file.absolute()
              and stamp(file) == attrs and time.time() - p["checked"] < 21600, "changed")
        file.unlink()
    record["state"] = "done"
    record["count"] = len(record["files"])
    del record["files"], record["staged"]
    write(marker(d), json.dumps(record).encode())
    print(f"[production-history] retired={digest(d.name.encode())[:10]} files={record['count']}", flush=True)
    return "retired"


def remember_regeneration(d, no, text, route, diagram, target, fields=None):
    """Legacy progress-page edits may replace prompts.json. Keep the prior text too."""
    with LOCK:
        check(not retired(d))
        log = d / "regeneration_history.json"
        rows = read(log, [])
        rows.append(dict(no=no, instruction=text, route=route, diagram=diagram, fields=fields or {},
                         original_prompt=(target or {}).get("prompt", ""),
                         at=datetime.now(JST).isoformat(timespec="seconds")))
        write(log, json.dumps(rows, ensure_ascii=False).encode())


def header(d, diagram):
    context = read(d / ("request.json" if diagram else "material_context.json"), {})
    job = read(d / "job.json", {})
    title = context.get("title") or job.get("title") or read(d / "manifest.json", {}).get("title") or d.name
    channel = "russia" if diagram else context.get("channel_id", job.get("channel_id", ""))
    name = {"otona": "大人の学び直しTV", "economy": "カラクリ経済学", "russia": "ロシア解体新書",
            "china": "中国社会紀行", "success": "成功の法則"}.get(channel, channel)
    return dict(id=d.name, title=title, channel=channel, name=name,
                retired=retired(d), pinned=pinned(d), release=link_info(d))


def details(d, diagram):
    """Display only selected production fields, never auth data or raw provider responses."""
    groups = []

    def add(group, title, text):
        if text is None or text == "" or text == {} or text == []:
            return
        if isinstance(text, (dict, list)):
            text = json.dumps(text, ensure_ascii=False, indent=2)
        groups.append((group, title, str(text)))

    ctx = read(d / ("request.json" if diagram else "material_context.json"), {})
    manifest = read(d / "manifest.json", {})
    settings = {**manifest, **ctx.get("profile", {}), **(ctx if diagram else ctx.get("generation_settings", {}))}
    for key, label in [
        ("extra_instructions", "今回の追加指示"), ("user_instructions", "制作時の指示"),
        ("style_id", "テイスト"), ("style_preset", "スタイル"), ("worldview_preset", "画風"),
        ("worldview_desc", "画風の指定"), ("style_lock", "画風固定"), ("provider", "生成先"),
        ("openai_model", "モデル"), ("openai_image_model", "画像モデル"), ("gemini_model", "Gemini"),
        ("openai_quality", "画質"), ("no_text_mode", "文字なし"), ("map_mode", "地図"),
        ("candidate_mode", "候補の設定"), ("target_count", "目標枚数"), ("route_mode", "素材の種類"),
        ("diagram_options", "図解の設定"), ("max_diagrams", "図解の上限"),
        ("auto_web_photos", "写真の自動取得"), ("web_image_count", "写真の枚数")]:
        add("設定", label, settings.get(key))
    ui = d / "user_instructions.txt"
    if not ui.is_symlink() and ui.is_file() and not settings.get("user_instructions"):
        add("設定", "制作時の指示", ui.read_text(encoding="utf-8"))
    lib = read(d / "material_library.json", {})
    for rid, op in reversed(list(lib.get("requests", {}).items())):
        if op.get("kind") not in ("edit", "photo_edit", "generate"):
            continue
        saved = lib.get("production_instructions", {}).get(rid)
        name = "追加生成" if op["kind"] == "generate" else "手直し"
        title = f"場面 {op.get('no', '')}　{name}　{op.get('started_at', '')}　{op.get('status', '')}"
        add("手直し・追加", title,
            (saved.get("input") or saved.get("effective") or "追加文なし") if saved else "当時の指示文は未記録")
        if saved:
            if saved.get("effective") != saved.get("input") and saved.get("input"):
                add("手直し・追加", "適用した指示", saved.get("effective"))
            add("手直し・追加", "指定内容", {k: saved[k] for k in (
                "preset", "route", "scope", "person", "pose", "source", "provider", "combine")
                if saved.get(k)})
            for prompt in saved.get("prompts", []):
                if prompt != saved.get("effective"):
                    add("手直し・追加", "候補用の生成指示", prompt)
    for item in reversed(read(d / "regeneration_history.json", [])):
        add("手直し・追加", f"場面 {item['no']}　再生成の受付　{item['at']}",
            item["instruction"] or item["route"] or "追加文なし")
        add("手直し・追加", "図解の指定", item.get("fields"))
        add("手直し・追加", "変更前の生成指示", item.get("original_prompt"))
    for edit in reversed(read(d / "edits.json", {}).get("edits", [])):
        label = f"{edit.get('source', '')}　{edit.get('label', '')}　{edit.get('created_at', '')}　{edit.get('status', '')}"
        add("手直し・追加", label, edit.get("instruction") or edit.get("target_type") or edit.get("action"))
    key = "items" if diagram else "rows"
    rows = (read(d / "prompts.json", {}).get(key) or manifest.get(key)
            or read(d / "rows_progress.json", {}).get(key, []))
    for i, row in enumerate(rows, 1):
        label = f"場面 {row.get('no', row.get('index', i))}　{row.get('excerpt') or row.get('sentence', '')}"
        add("場面の生成指示", label, row.get("prompt") or row.get("image_prompt"))
        add("場面の生成指示", "図解設計", row.get("diagram_blueprint"))
    if (d / "manuscript.txt").exists():
        add("原稿", "制作に使った原稿", manuscript(d))
    for key, label in [("selections", "採用"), ("additional_selections", "追加採用"),
                       ("edit_notes", "編集メモ"), ("scene_edit_notes", "場面メモ"), ("flags", "要修正")]:
        add("採用・メモ", label, lib.get(key))
    add("採用・メモ", "図解の採用", read(d / "adoption.json", {}).get("adopted"))
    for item in read(d / "material_comments.json", {}).get("comments", []):
        if not item.get("withdrawn"):
            add("採用・メモ", f"場面 {item.get('no', '')}　コメント", item.get("text") or item.get("body"))
    for item in lib.get("history", []):
        if item.get("action") not in {"operation_started", "operation_completed", "operation_failed", "sync"}:
            add("採用の履歴", item.get("at", ""), {k: item[k] for k in (
                "action", "no", "candidate_id", "selection_revision", "revision") if k in item})
    for no, variants in lib.get("candidates", {}).items():
        for v in variants:
            add("出典", f"場面 {no}　{v.get('label', '')}", " ".join(str(v[k]) for k in
                ("attribution", "web_source_url", "license") if v.get(k)))
    return groups


def install(app, login_required, output_dir, *, diagram):
    from flask import abort, jsonify, redirect, render_template, request, session

    @app.before_request
    def guard_history():
        job = (request.view_args or {}).get("job_id", "")
        if not job or not JOB.fullmatch(job) or not retired(output_dir() / job):
            return
        return on_retired(job)

    @login_required
    def on_retired(job):
        if request.method in ("GET", "HEAD") and request.path.startswith(("/materials/", "/progress/", "/download")):
            return redirect("/production-history/" + job)
        return jsonify(error="公開後の画像整理を開始した案件です。設定・指示の履歴を開いてください。"), 410

    def page(**kw):
        return render_template("production_history.html", diagram=diagram, **kw), 200, {
            "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}

    @app.route("/production-history")
    @login_required
    def history_index():
        entries, skipped = [], 0
        for d in folders(output_dir()):
            try:
                entries.append(header(d, diagram))
            except (TypeError, ValueError, AttributeError, OSError):
                skipped += 1
        return page(entries=entries, skipped=skipped)

    @app.route("/production-history/<record_id>", methods=["GET", "POST"])
    @login_required
    def history_details(record_id):
        d = output_dir() / record_id
        if not JOB.fullmatch(record_id) or output_dir().is_symlink() or d.is_symlink() or not d.is_dir():
            abort(404)
        if request.method == "POST":
            csrf = session.get("history_csrf")
            keep = request.form.get("keep")
            if not csrf or not secrets.compare_digest(csrf.encode(), request.form.get("csrf", "").encode()) or keep not in ("1", "0"):
                abort(403)
            with LOCK:
                if archive_dir(d).is_symlink():
                    abort(409)
                pin = archive_dir(d) / (d.name + ".keep")
                if not retired(d):  # Otherwise it is too late, and the page opened next says so.
                    if keep == "1":
                        write(pin, b"keep")
                    else:
                        pin.unlink(missing_ok=True)
            return redirect(request.path)
        token = session.setdefault("history_csrf", secrets.token_urlsafe(32))
        return page(entry=header(d, diagram), records=details(d, diagram), csrf=token)
