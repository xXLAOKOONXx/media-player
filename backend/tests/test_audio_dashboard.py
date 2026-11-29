from services.general.database_manager import DatabaseManager


def test_audio_dashboard_is_persisted_per_authenticated_user(temp_dir, monkeypatch):
    import app as app_module

    db = DatabaseManager(db_path=f'{temp_dir}/dashboard.db')
    alice_id = db.create_user('alice-dashboard', None, 'custom')
    bob_id = db.create_user('bob-dashboard', None, 'custom')
    users = {
        'alice-session': {'id': alice_id, 'username': 'alice-dashboard', 'role': 'custom'},
        'bob-session': {'id': bob_id, 'username': 'bob-dashboard', 'role': 'custom'},
    }

    monkeypatch.setattr(app_module, 'db', db)
    monkeypatch.setattr(
        app_module.user_manager,
        'get_user_from_session',
        lambda session_id: users.get(session_id),
    )
    client = app_module.app.test_client()
    modules = [{'id': 'playlist-1', 'type': 'playlist', 'label': 'Favorites', 'value': '/music/favorites.m3u'}]

    client.set_cookie('session_id', 'alice-session')
    assert client.get('/api/user/audio-dashboard').json == {'modules': None}
    assert client.put('/api/user/audio-dashboard', json={'modules': modules}).status_code == 200
    assert client.get('/api/user/audio-dashboard').json == {'modules': modules}

    client.set_cookie('session_id', 'bob-session')
    assert client.get('/api/user/audio-dashboard').json == {'modules': None}


def test_audio_dashboard_rejects_invalid_modules(temp_dir, monkeypatch):
    import app as app_module

    db = DatabaseManager(db_path=f'{temp_dir}/dashboard-validation.db')
    user_id = db.create_user('dashboard-validation', None, 'custom')
    monkeypatch.setattr(app_module, 'db', db)
    monkeypatch.setattr(
        app_module.user_manager,
        'get_user_from_session',
        lambda _session_id: {'id': user_id, 'username': 'dashboard-validation', 'role': 'custom'},
    )

    client = app_module.app.test_client()
    client.set_cookie('session_id', 'valid-session')
    response = client.put(
        '/api/user/audio-dashboard',
        json={'modules': [{'id': 'invalid', 'type': 'unknown', 'label': 'Invalid'}]},
    )
    assert response.status_code == 400
    assert db.get_user_audio_dashboard(user_id) is None


def test_audio_dashboard_requires_authentication(monkeypatch, temp_dir):
    import app as app_module

    monkeypatch.setattr(app_module, 'db', DatabaseManager(db_path=f'{temp_dir}/dashboard-auth.db'))
    monkeypatch.setattr(app_module.user_manager, 'get_user_from_session', lambda _session_id: None)

    response = app_module.app.test_client().get('/api/user/audio-dashboard')
    assert response.status_code == 401
