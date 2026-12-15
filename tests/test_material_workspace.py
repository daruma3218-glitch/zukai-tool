"""The two studio entry points open the same original, revisions and selection."""
import io
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as service
from test_hub_card import client
from test_director_tools import job_with_images
from utils import load_json, save_json

BASE = '/materials/diagram'


def test_list_searches_beyond_latest_thirty_without_disclosing_prompts(client, tmp_path):
    for n in range(34):
        entry = tmp_path / f"20261214_1200{n:02d}"
        entry.mkdir()
        save_json(entry / 'job.json', {'title': '過去の制作' + str(n), 'status': 'completed'})
        save_json(entry / 'request.json', {'card': 'Ab3dE6gH', 'user_instructions': 'private-text'})
    assert '20261214_120000' not in client.get('/').text
    page = client.get(BASE + '/history')
    assert page.status_code == 200
    assert page.text.count('data-history-job') == 34
    assert BASE + '/jobs/20261214_120000' in page.text
    assert 'Ab3dE6gH' in page.text and 'private-text' not in page.text and 'id="uploadForm"' not in page.text
    assert "frame-ancestors 'self' https://sozai.apprendre.jp" == page.headers['Content-Security-Policy']
    assert 'no-store' in page.headers['Cache-Control']
    assert client.get(BASE + '/jobs/unknown').status_code == 404
    with client.session_transaction() as session:
        session.clear()
    for view in ('', '/history', '/jobs/20261214_120000'):
        assert client.get(BASE + view).status_code == 302


@pytest.mark.parametrize('mode', ['single', 'pair', 'mixed'])
def test_create_uses_original_generation_queue_and_trello(client, tmp_path, monkeypatch, mode):
    monkeypatch.setattr(service.map_renderer, 'enabled', lambda: True)
    form = client.get(BASE + '?card=Ab3dE6gH')
    assert 'name="card" id="hubCard" value="Ab3dE6gH"' in form.text
    assert 'name="studio_mode" value="diagram"' in form.text
    assert not list(tmp_path.iterdir())
    response = client.post('/start', data={'manuscript_text': '実際には生成しない原稿。' * 20, 'provider':'gpt-image',
                                             'card':'Ab3dE6gH', 'target_count':'50', 'studio_mode':'diagram',
                                             'candidate_mode':mode, 'map_mode':'data'})
    assert response.status_code == 200
    jid = response.json['job_id']
    assert service._active_jobs == {jid}
    config = load_json(tmp_path / jid / 'request.json')
    assert (config['candidate_mode'], config['map_mode'], config['target_count'], config['card']) == (
        mode, 'data', 50, 'Ab3dE6gH')


def test_no_silent_upgrade_to_billable_map(client, tmp_path, monkeypatch):
    monkeypatch.setattr(service.map_renderer, 'enabled', lambda: False)
    result = client.post('/start', data={'manuscript_text': 'テスト' * 40, 'provider':'gpt-image',
                                          'studio_mode':'diagram', 'map_mode':'data'})
    assert result.status_code == 409 and not list(tmp_path.iterdir())


def test_old_job_round_trip_without_copy_or_regeneration(client, tmp_path):
    name = 'diagram_001.png'
    root = job_with_images(tmp_path, name)
    original = (root / 'images' / name).read_bytes()
    save_json(root / 'manifest.json', {'items':[{'index':1, 'group':1, 'type':'diagram', 'status':'ok',
                                                'filename':name, 'section':'第1章', 'keypoint':'元画像'}]})
    job = root.name
    assert client.get(BASE + '/jobs/' + job).status_code == 200
    changed = client.post('/api/edit/' + job, json={'source':name, 'action':'flip'}).json['edit']['output']
    assert client.post('/api/adopt/' + job, json={'filename':changed, 'group':1, 'adopted':True}).status_code == 200
    mark = client.post('/api/selection/' + job, json={'filename':name, 'needed':True},
                       headers={'X-CSRF-Token':'fixture-csrf'})
    assert mark.status_code == 200
    for path in ('/progress/', BASE + '/jobs/'):
        assert client.get(path + job).status_code == 200
        saved = client.get('/api/items/' + job).json
        assert saved['adopted'] == [changed] and saved['needs_revision'] == [name]
        assert saved['available_images'] == 2
    download = client.get('/download-adopted/' + job + '?start=105')
    with zipfile.ZipFile(io.BytesIO(download.data)) as archive:
        image = next(n for n in archive.namelist() if n.endswith('.png'))
        assert image.startswith('105_')
        assert archive.read(image) == (root / 'images' / changed).read_bytes()
    download.close()
    assert (root / 'images' / name).read_bytes() == original and list(tmp_path.iterdir()) == [root]
