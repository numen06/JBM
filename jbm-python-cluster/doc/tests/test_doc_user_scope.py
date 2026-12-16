"""Resource ownership remains mandatory even when a user has a Doc menu/action."""
from fastapi.testclient import TestClient
from test_doc_compat import doc_config
from jbm_cluster_py.platform.doc.main import create_app
from jbm_cluster_py.common.auth import UserInfoAuthClient
from jbm_cluster_py.common.api_access import authorize_api


def test_file_ownership_is_bound_to_authenticated_tenant_and_user(tmp_path, monkeypatch):
    config = doc_config(tmp_path)
    config.raw['jbm']['api-access']['enabled'] = True
    app = create_app(config)
    identities = {
        'alice': {'userId': 7, 'tenantId': 10},
        'bob': {'userId': 8, 'tenantId': 20},
        'alice-moved': {'userId': 7, 'tenantId': 20},
        'root': {'userId': 1, 'tenantId': 0, 'admin': True},
    }

    async def fixture_identity(self, request, service):
        identity = {**identities[request.headers.get('X-Test-Account', 'root')],
                    'permissions': ['MENU_doc_files', 'ACTION_doc_files_add', 'ACTION_doc_files_edit', 'ACTION_doc_files_delete']}
        authorize_api(service, request.method, request.url.path, identity)
        return identity
    monkeypatch.setattr(UserInfoAuthClient, 'authenticate_request', fixture_identity)

    with TestClient(app) as client:
        alice = {'X-Test-Account': 'alice'}
        path = client.post('/upload?group=fixture', files={'file': ('private.txt', b'private-fixture', 'text/plain')}, headers=alice).json()['result']
        for prefix in ['/get/', '/download/']:
            assert client.get(prefix + path, headers=alice).content == b'private-fixture'
            for other in ['bob', 'alice-moved']:
                denied = client.get(prefix + path, headers={'X-Test-Account': other})
                assert denied.status_code == 403 and b'private-fixture' not in denied.content
        assert client.get('/remove/' + path, headers={'X-Test-Account': 'bob'}).status_code == 403
        assert client.get('/get/' + path, headers=alice).content == b'private-fixture'
        for route in ['/baseDoc/pageList', '/baseDoc/model', '/baseDoc/save', '/baseDoc/deleteByPaths', '/baseDocGroup/createTempGroup', '/baseDocGroup/pageList', '/baseDocToken/model']:
            assert client.post(route, json={'paths': [path]}, headers=alice).status_code == 403
        assert client.get('/baseDoc/storageStatus', headers=alice).status_code == 403
        assert client.get('/getViewUrl', params={'fileUrl': path}, headers=alice).status_code == 403
        assert client.post('/baseDoc/pageList', json={}).status_code == 200
        assert client.get('/remove/' + path, headers=alice).status_code == 200


def test_avatar_is_account_scoped_without_document_grants(tmp_path, monkeypatch):
    import io
    from PIL import Image

    config = doc_config(tmp_path)
    config.raw['jbm']['api-access']['enabled'] = True
    app = create_app(config)

    async def member(self, request, service):
        identity = {'userId': int(request.headers.get('X-Test-User', '7')),
                    'tenantId': int(request.headers.get('X-Test-Tenant', '1'))}
        if identity['userId'] == 0:
            identity['admin'] = True
        authorize_api(service, request.method, request.url.path, identity)
        return identity

    monkeypatch.setattr(UserInfoAuthClient, 'authenticate_request', member)
    photo = io.BytesIO()
    Image.new('RGB', (800, 600), 'green').save(photo, 'JPEG')
    files = {'file': ('original.jpg', photo.getvalue(), 'image/jpeg')}
    with TestClient(app) as client:
        assert client.post('/upload?group=avatars', files=files).status_code == 403
        for bad in (b'not a png', b'x' * (2 * 1024 * 1024 + 1)):
            assert client.post('/profile-avatar', files={'file': ('a.png', bad, 'image/png')}).status_code == 400
        path = client.post('/profile-avatar?group=unrelated&userId=8', files=files).json()['result']
        assert path.startswith('avatars/upload/') and path.endswith('.png')
        read = client.get('/get/' + path, headers={'X-Test-Tenant': '2'})
        assert read.status_code == 200
        with Image.open(io.BytesIO(read.content)) as image:
            assert image.format == 'PNG' and image.size == (512, 512)
        assert client.get('/get/' + path, headers={'X-Test-User': '8'}).status_code == 403
        assert client.get('/remove/' + path).status_code == 403
        assert client.get('/get/fixture/avatar.png').status_code == 403

        root = {'X-Test-User': '0'}
        saved = client.post('/profile-avatar', files=files, headers=root)
        assert saved.status_code == 200
        root_path = saved.json()['result']
        assert client.get('/get/' + root_path, headers=root).status_code == 200
        assert client.get('/get/' + root_path, headers={'X-Test-User': '7'}).status_code == 403
