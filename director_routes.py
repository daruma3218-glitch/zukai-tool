#!/usr/bin/env python3
"""ディレクター向けの追加API（手直し・採用・採用分ZIP）。app.py から register() で登録する。

app.py への変更を小さく保ち、既存の生成・ダウンロードの動きには触れない。
"""

import re
import secrets
from pathlib import Path

from flask import jsonify, request, send_file, session

import image_edit
import image_errors
import photo_frame
from utils import load_json, saved_title
from safe_paths import job_directory

JOB_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def register(app, login_required, output_dir_getter, items_getter):
    """output_dir_getter は現在の出力先を返す関数（テストで差し替えられるよう毎回呼ぶ）。
    items_getter(job_dir) は画面と同じ画像一覧（_image_snapshot の items）を返す関数。"""

    def job_dir_for(job_id: str) -> Path:
        path = job_directory(output_dir_getter(), job_id)
        if path is None or not path.is_dir():
            raise FileNotFoundError(job_id)
        return path

    def fail(exc):
        if isinstance(exc, FileNotFoundError):
            return jsonify({"error": "ジョブが見つかりません"}), 404
        if isinstance(exc, TimeoutError):
            return jsonify({"error": str(exc)}), 503
        return jsonify({"error": str(exc)}), 400

    def versions(job_dir, adoption=None):
        """画面が版を選ぶのに使う一覧。採用と手直しは、いつも一緒に返す（2026-12-24）。

        採用だけを返していた時は、ほかの人が直して採用した版を画面が知らないまま、逆の意味の「新しい版あり」が出た。
        採用を先に読むので、採用された版の手直しの記録は必ず一緒に入る。
        """
        adoption = image_edit.load_adoption(job_dir) if adoption is None else adoption
        return {**image_edit.adoption_view(adoption),
                "edits": [image_errors.shown(entry) for entry in image_edit.load_edits(job_dir)]}

    @app.route("/api/edit/<job_id>", methods=["POST"], endpoint="director_edit")
    @login_required
    def director_edit(job_id):
        body = request.get_json(silent=True) or {}
        target = body.get("target_type", "")
        try:
            entry = image_edit.request_edit(job_dir_for(job_id), body.get("source", ""),
                                            body.get("action", ""), body.get("instruction", ""),
                                            target_type=target if isinstance(target, str) else "")
        except (image_edit.EditError, FileNotFoundError, TimeoutError) as exc:
            return fail(exc)
        return jsonify({"edit": image_errors.shown(entry), **versions(job_dir_for(job_id))})

    @app.route("/api/edits/<job_id>", endpoint="director_edits")
    @login_required
    def director_edits(job_id):
        try:
            job_dir = job_dir_for(job_id)
        except (image_edit.EditError, FileNotFoundError) as exc:
            return fail(exc)
        return jsonify(versions(job_dir))

    @app.route("/api/adopt/<job_id>", methods=["POST"], endpoint="director_adopt")
    @login_required
    def director_adopt(job_id):
        body = request.get_json(silent=True) or {}
        try:
            job_dir = job_dir_for(job_id)
            table = image_edit.set_adopted(job_dir, body.get("filename", ""),
                                           bool(body.get("adopted", True)), body.get("group"))
        except (image_edit.EditError, FileNotFoundError, TimeoutError) as exc:
            return fail(exc)
        return jsonify(versions(job_dir, table))

    @app.route("/api/selection/<job_id>", methods=["POST"], endpoint="director_selection")
    @login_required
    def director_selection(job_id):
        expected = session.get("cancel_csrf", "")
        actual = request.headers.get("X-CSRF-Token", "")
        if not expected or not secrets.compare_digest(expected, actual):
            return jsonify({"error": "画面を開き直してから、もう一度お試しください。"}), 403
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("needed"), bool):
            return jsonify({"error": "要修正の指定が不正です"}), 400
        try:
            table = image_edit.set_revision_needed(job_dir_for(job_id), body.get("filename"), body["needed"])
        except (image_edit.EditError, FileNotFoundError, TimeoutError) as exc:
            return fail(exc)
        return jsonify({"needs_revision": sorted(table)})

    @app.route("/download-adopted/<job_id>", endpoint="director_download_adopted")
    @login_required
    def director_download_adopted(job_id):
        try:
            job_dir = job_dir_for(job_id)
        except (image_edit.EditError, FileNotFoundError):
            return "結果が見つかりません", 404
        manifest = load_json(job_dir / "manifest.json", {})
        title = saved_title(job_dir, manifest, load_json(job_dir / "job.json", {})) or job_id
        try:
            start = min(max(int(request.args.get("start", "1")), 1), 99999)
        except ValueError:
            start = 1
        photos = photo_frame.legacy_photos(manifest) if request.args.get("photo") == "full" else set()
        archive, count = image_edit.adopted_zip(job_dir, items_getter(job_dir), title, start=start, photos=photos)
        if not count:
            archive.close()
            return "採用した画像がまだありません。画像の「採用」を押してから取り出してください。", 409
        safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()[:50] or job_id
        size = archive.seek(0, 2)
        archive.seek(0)
        suffix = "_実写風16x9" if photos else ""
        response = send_file(archive, mimetype="application/zip", as_attachment=True,
                             download_name=f"{safe_title}_{job_id}_採用{count}枚{suffix}.zip")
        response.content_length = size
        response.headers["Cache-Control"] = "no-store"
        response.call_on_close(archive.close)
        return response
