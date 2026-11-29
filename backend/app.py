"""
Media Player Backend
Main Flask application for media player control
"""

from flask import Flask, jsonify, request, send_from_directory, make_response, send_file, Response, stream_with_context
from werkzeug.utils import secure_filename
import os
import sys
import json
import logging
import time
from pathlib import Path
from io import BytesIO
import re
import queue
import threading
import asyncio


def _configure_logging() -> None:
    """Configure root logging once for console and rotating file output.

    Without this, Python may default to a WARNING-level "last resort" handler,
    causing INFO logs from module loggers to never show up in the console.

    In addition to the console, logs are written to ``logs.txt`` inside the
    application data directory. A size-based rotating handler keeps the file
    from growing unbounded (automatic cleanup of old log data).
    """
    from logging.handlers import RotatingFileHandler

    root_logger = logging.getLogger()
    if root_logger.handlers:
        return

    level_name = os.getenv('LOG_LEVEL', 'INFO').upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s')

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]

    try:
        from services.general.database_manager import get_app_data_dir

        log_path = os.path.join(get_app_data_dir(), 'logs.txt')
        # Max size per file and number of rotated backups are configurable via
        # environment variables; defaults keep total log data to ~5 MB.
        max_bytes = int(os.getenv('LOG_MAX_BYTES', str(1 * 1024 * 1024)))
        backup_count = int(os.getenv('LOG_BACKUP_COUNT', '5'))
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding='utf-8',
        )
        handlers.append(file_handler)
    except Exception as exc:  # pragma: no cover - logging must never break startup
        print(f'Failed to configure file logging: {exc}', file=sys.stderr)

    for handler in handlers:
        handler.setFormatter(formatter)

    logging.basicConfig(level=level, handlers=handlers)

# Import modules
from services.general.library_manager import LibraryManager
from services.audio.playback_controller import PlaybackController
from services.audio.sound_effects_manager import SoundEffectsManager
from services.audio.music_manager import MusicManager
from services.audio.audio_metadata import display_title, read_audio_metadata
from services.video.video_playback_controller import VideoPlaybackController
from services.video.video_manager import VideoManager
from services.video.video_metadata import find_nfo_file
from services.video.clip_manager import ClipManager
from services.video.video_metadata import (
    update_nfo_user_rating_and_tags,
    update_mp4_user_rating_and_tags,
    update_nfo_user_metadata,
    update_mp4_user_metadata,
)
from services.general.database_manager import DatabaseManager
from services.general.user_manager import UserManager, require_admin, require_auth
from services.general.stats_manager import StatsManager
from services.general.promotion_score import calculate_promotion_score

# Configure Flask to serve static files from the static folder
# Disable automatic static file serving to prevent Flask's catch-all route
# from interfering with React Router's client-side routing.
# We manually serve assets under /assets/* and use 404 handler for HTML.
static_folder = os.path.abspath(os.path.join(os.path.dirname(__file__), 'static'))
app = Flask(__name__, static_folder=None)

_configure_logging()

logger = logging.getLogger(__name__)

# SSE (Server-Sent Events) broadcast queues
# Each connected client gets its own queue for receiving status updates
audio_status_queues = []
video_status_queues = []
queues_lock = threading.Lock()

PREFERRED_LANGUAGE_OPTIONS = ('deu', 'eng')


def _apply_video_playback_user_context_from_session() -> None:
    session_id = request.cookies.get('session_id')
    user = user_manager.get_user_from_session(session_id) if session_id else None
    if not user:
        video_playback_controller.current_username = None
        video_playback_controller.current_user_id = None
        video_playback_controller.set_current_user_preferred_language(None)
        return
    video_playback_controller.current_username = user.get('username')
    video_playback_controller.current_user_id = user.get('id')
    video_playback_controller.set_current_user_preferred_language(user.get('preferred_language'))

# Validate static folder exists
if not os.path.exists(static_folder):
    print(f"Warning: Static folder not found at {static_folder}")
    print("Run 'cd ../frontend && npm run build' to build the frontend")



# Initialize managers
library_manager = LibraryManager()
sound_effects_manager = SoundEffectsManager()
music_manager = MusicManager(use_cache=True)
video_manager = VideoManager(use_cache=True)

# Initialize unified database
db = DatabaseManager()

# Initialize user manager
user_manager = UserManager(db)

# Legacy config file support (for migration)
CONFIG_FILE = 'config.json'

def migrate_config_to_db():
    """Migrate existing config.json to database if it exists"""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                old_config = json.load(f)
            
            # Migrate each config section
            for key, value in old_config.items():
                db.set_config(key, value)
            
            # Rename the old config file as backup
            backup_file = f"{CONFIG_FILE}.migrated"
            if not os.path.exists(backup_file):
                os.rename(CONFIG_FILE, backup_file)
                print(f"Migrated config.json to database. Old file backed up as {backup_file}")
        except Exception as e:
            print(f"Warning: Failed to migrate config.json: {e}")

def load_config():
    """Load configuration from database"""
    config = db.get_all_config()
    
    # Provide defaults if not set
    if not config.get('network_storages'):
        config['network_storages'] = []
    if not config.get('libraries'):
        config['libraries'] = []
    if not config.get('crossfade'):
        config['crossfade'] = {
            'enabled': True,
            'duration_ms': 3000,
            'fade_out_start_before_end_ms': 5000
        }
    if not config.get('video'):
        config['video'] = {
            'fullscreen': True,
            'preferred_screen': None
        }
    
    return config

def save_config(config):
    """Save configuration to database"""
    for key, value in config.items():
        db.set_config(key, value)

# Migrate old config if needed
migrate_config_to_db()

# Load configuration and initialize playback controller with crossfade settings
config = load_config()
crossfade_config = config.get('crossfade', {
    'enabled': True,
    'duration_ms': 3000,
    'fade_out_start_before_end_ms': 5000
})

# Initialize stats manager with configured stats folder
# Default to the executable directory when frozen (Windows EXE), otherwise use backend source directory
stats_folder = config.get('stats_folder', '')
if not stats_folder:
    if getattr(sys, 'frozen', False) and getattr(sys, 'executable', None):
        stats_folder = os.path.dirname(os.path.abspath(sys.executable))
    else:
        # Use the directory where app.py is located as default
        stats_folder = os.path.dirname(os.path.abspath(__file__))
stats_manager = StatsManager(stats_folder)

# Define SSE broadcast functions
def broadcast_audio_status():
    """Broadcast audio playback status to all connected SSE clients"""
    try:
        status = playback_controller.get_status()
        with queues_lock:
            for q in audio_status_queues[:]:
                try:
                    q.put_nowait(status)
                except queue.Full:
                    pass  # Skip if queue is full
    except Exception as e:
        logger.error(f"Error broadcasting audio status: {e}")

def broadcast_video_status():
    """Broadcast video playback status to all connected SSE clients"""
    try:
        status = video_playback_controller.get_status()
        with queues_lock:
            for q in video_status_queues[:]:
                try:
                    q.put_nowait(status)
                except queue.Full:
                    pass  # Skip if queue is full
    except Exception as e:
        logger.error(f"Error broadcasting video status: {e}")

# Initialize playback controllers with stats manager and SSE broadcast callbacks
playback_controller = PlaybackController(
    crossfade_config=crossfade_config, 
    stats_manager=stats_manager,
    status_callback=broadcast_audio_status
)

# Initialize video playback controller with video settings
video_config = config.get('video', {
    'fullscreen': True,
    'preferred_screen': None
})
video_playback_controller = VideoPlaybackController(
    video_config=video_config, 
    stats_manager=stats_manager, 
    db_manager=db,
    status_callback=broadcast_video_status
)

# Initialize clip manager
clip_manager = ClipManager(database_manager=db)


_MEDIA_ID_RE = re.compile(r'^[0-9a-fA-F]{64}$')


def _require_media_id(value):
    """Validate and return a media_id string, else return (None, error_response)."""
    if not value or not isinstance(value, str):
        return None, (jsonify({'error': 'media_id is required'}), 400)
    if not _MEDIA_ID_RE.match(value):
        return None, (jsonify({'error': 'Invalid media_id'}), 400)
    return value, None


def _resolve_video_path_from_media_id(media_id: str):
    """Resolve a media_id to an on-disk video file path."""
    video_path = db.get_video_file_path_by_media_id(media_id)
    if not video_path:
        return None
    return video_path

# Authentication APIs
@app.route('/api/auth/login', methods=['POST'])
async def login():
    """Authenticate a user and create a session"""
    data = request.json
    username = data.get('username')
    password = data.get('password', '')
    
    # Run authentication in thread pool to avoid blocking
    user = await asyncio.to_thread(user_manager.authenticate, username, password)
    
    if not user:
        return jsonify({'error': 'Invalid username or password'}), 401
    
    # Create session
    session_id = await asyncio.to_thread(user_manager.create_session, user['id'])
    
    # Return user info and set session cookie
    response = make_response(jsonify({
        'id': user['id'],
        'username': user['username'],
        'role': user['role']
    }))
    
    # Set session cookie (httponly and secure for security)
    # secure=True will only work over HTTPS, for development use secure=False or test with HTTPS
    response.set_cookie(
        'session_id', 
        session_id, 
        httponly=True, 
        secure=request.is_secure,  # Automatically set secure flag based on connection
        max_age=30*24*60*60, 
        samesite='Lax'
    )
    
    return response

@app.route('/api/auth/logout', methods=['POST'])
async def logout():
    """Logout a user by deleting their session"""
    session_id = request.cookies.get('session_id')
    await asyncio.to_thread(user_manager.logout, session_id)
    
    response = make_response(jsonify({'message': 'Logged out successfully'}))
    response.set_cookie(
        'session_id', 
        '', 
        expires=0,
        httponly=True,
        secure=request.is_secure
    )
    
    return response

@app.route('/api/auth/current-user', methods=['GET'])
async def get_current_user():
    """Get the current authenticated user"""
    session_id = request.cookies.get('session_id')
    user = await asyncio.to_thread(user_manager.get_user_from_session, session_id)
    
    if not user:
        return jsonify({'error': 'Not authenticated'}), 401
    
    return jsonify({
        'id': user['id'],
        'username': user['username'],
        'role': user['role']
    })


@app.route('/api/user/preferences', methods=['GET'])
@require_auth(user_manager)
async def get_user_preferences():
    """Get the current user's preferences."""
    user = getattr(request, 'current_user', None) or {}
    preferred_language = user.get('preferred_language') or 'eng'
    return jsonify({'preferred_language': preferred_language})


@app.route('/api/user/preferences', methods=['PUT'])
@require_auth(user_manager)
async def update_user_preferences():
    """Update the current user's preferences."""
    try:
        user = getattr(request, 'current_user', None)
        if not user:
            return jsonify({'error': 'Authentication required'}), 401

        data = request.json or {}
        preferred_language = data.get('preferred_language')

        if not isinstance(preferred_language, str) or preferred_language not in PREFERRED_LANGUAGE_OPTIONS:
            return jsonify({'error': f"preferred_language must be one of: {', '.join(PREFERRED_LANGUAGE_OPTIONS)}"}), 400

        await asyncio.to_thread(db.update_user_preferred_language, user['id'], preferred_language)
        return jsonify({'preferred_language': preferred_language})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/user/audio-dashboard', methods=['GET'])
@require_auth(user_manager)
async def get_user_audio_dashboard():
    """Get the current user's audio dashboard configuration."""
    modules = await asyncio.to_thread(db.get_user_audio_dashboard, request.current_user['id'])
    return jsonify({'modules': modules})


@app.route('/api/user/audio-dashboard', methods=['PUT'])
@require_auth(user_manager)
async def update_user_audio_dashboard():
    """Save the current user's audio dashboard configuration."""
    if request.content_length and request.content_length > 1_000_000:
        return jsonify({'error': 'Dashboard configuration is too large'}), 413
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'Expected a JSON object'}), 400
    modules = data.get('modules')
    valid_types = {'playback', 'volume', 'playlist', 'effect', 'track'}
    if not isinstance(modules, list) or len(modules) > 100:
        return jsonify({'error': 'modules must be a list of at most 100 items'}), 400
    for module in modules:
        if (
            not isinstance(module, dict)
            or not isinstance(module.get('id'), str)
            or not module['id']
            or len(module['id']) > 200
            or not isinstance(module.get('type'), str)
            or module['type'] not in valid_types
            or not isinstance(module.get('label'), str)
            or len(module['label']) > 500
            or ('value' in module and (
                not isinstance(module['value'], str) or len(module['value']) > 4096
            ))
        ):
            return jsonify({'error': 'Invalid dashboard module'}), 400

    await asyncio.to_thread(db.save_user_audio_dashboard, request.current_user['id'], modules)
    return jsonify({'modules': modules})

# Public endpoint for login page
@app.route('/api/auth/available-users', methods=['GET'])
async def get_available_users():
    """Get list of available users for login (public endpoint)"""
    # Return only username and role, no sensitive info
    users = await asyncio.to_thread(user_manager.get_all_users)
    return jsonify([{
        'id': u['id'],
        'username': u['username'],
        'role': u['role']
    } for u in users])

# User Management APIs (admin only)
@app.route('/api/users', methods=['GET'])
@require_admin(user_manager)
async def get_users():
    """Get all users (admin only)"""
    users = await asyncio.to_thread(user_manager.get_all_users)
    return jsonify(users)

@app.route('/api/users', methods=['POST'])
@require_admin(user_manager)
async def create_user():
    """Create a new user (admin only)"""
    data = request.json
    username = data.get('username')
    password = data.get('password', '')
    role = data.get('role', 'custom')
    
    # Validate role
    if role not in ['admin', 'default', 'custom']:
        return jsonify({'error': 'Invalid role'}), 400
    
    # Don't allow creating additional admin or default users
    if role in ['admin', 'default']:
        return jsonify({'error': 'Cannot create additional admin or default users'}), 400
    
    user_id = await asyncio.to_thread(user_manager.create_user, username, password if password else None, role)
    
    if user_id is None:
        return jsonify({'error': 'Username already exists'}), 409
    
    return jsonify({'id': user_id, 'username': username, 'role': role}), 201

@app.route('/api/users/<int:user_id>', methods=['DELETE'])
@require_admin(user_manager)
async def delete_user(user_id):
    """Delete a user (admin only)"""
    # Get user to check if it's a system user
    user = await asyncio.to_thread(db.get_user_by_id, user_id)
    
    if not user:
        return jsonify({'error': 'User not found'}), 404
    
    # Don't allow deleting admin or default users
    if user['role'] in ['admin', 'default']:
        return jsonify({'error': 'Cannot delete system users'}), 400
    
    await asyncio.to_thread(user_manager.delete_user, user_id)
    return '', 204

@app.route('/api/users/<int:user_id>/password', methods=['PUT'])
@require_admin(user_manager)
async def update_user_password(user_id):
    """Update a user's password (admin only)"""
    data = request.json
    new_password = data.get('password', '')
    
    # Get user to check if it exists
    user = await asyncio.to_thread(db.get_user_by_id, user_id)
    
    if not user:
        return jsonify({'error': 'User not found'}), 404
    
    # Only allow setting password for admin user
    if user['role'] != 'admin':
        return jsonify({'error': 'Can only set password for admin user'}), 400
    
    await asyncio.to_thread(user_manager.update_password, user_id, new_password if new_password else None)
    return jsonify({'message': 'Password updated successfully'})

# Network Storage Management APIs
@app.route('/api/audio/storage', methods=['GET'])
@require_auth(user_manager)
async def get_storages():
    """Get all configured network storages"""
    config = await asyncio.to_thread(load_config)
    return jsonify(config.get('network_storages', []))

@app.route('/api/audio/storage', methods=['POST'])
@require_admin(user_manager)
async def add_storage():
    """Add a new network storage"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    
    storage = {
        'id': len(config.get('network_storages', [])) + 1,
        'name': data.get('name'),
        'type': data.get('type', 'smb'),  # smb, nfs, etc.
        'host': data.get('host'),
        'share': data.get('share'),
        'username': data.get('username'),
        'password': data.get('password'),
        'mount_point': data.get('mount_point', f"/mnt/media_{len(config.get('network_storages', []))+1}")
    }
    
    if 'network_storages' not in config:
        config['network_storages'] = []
    config['network_storages'].append(storage)
    await asyncio.to_thread(save_config, config)
    
    return jsonify(storage), 201

@app.route('/api/audio/storage/<int:storage_id>', methods=['DELETE'])
@require_admin(user_manager)
async def delete_storage(storage_id):
    """Delete a network storage"""
    config = await asyncio.to_thread(load_config)
    config['network_storages'] = [s for s in config.get('network_storages', []) if s['id'] != storage_id]
    await asyncio.to_thread(save_config, config)
    return '', 204

# Playlist Management APIs
@app.route('/api/audio/playlists', methods=['GET'])
@require_auth(user_manager)
async def get_playlists():
    """Get all configured playlist folders"""
    config = await asyncio.to_thread(load_config)
    return jsonify(config.get('playlists', config.get('libraries', [])))

@app.route('/api/audio/playlists', methods=['POST'])
@require_auth(user_manager)
async def add_playlist():
    """Add a new playlist folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    
    # Support both 'playlists' and 'libraries' keys for backward compatibility
    if 'playlists' not in config:
        config['playlists'] = config.get('libraries', [])
        if 'libraries' in config:
            del config['libraries']
    
    playlist_folder = {
        'id': len(config.get('playlists', [])) + 1,
        'name': data.get('name'),
        'type': data.get('type', 'playlist'),
        'path': data.get('path'),
        'storage_id': data.get('storage_id')
    }
    
    config['playlists'].append(playlist_folder)
    await asyncio.to_thread(save_config, config)
    
    return jsonify(playlist_folder), 201

@app.route('/api/audio/playlists/<int:playlist_id>', methods=['PUT'])
@require_auth(user_manager)
async def rename_playlist(playlist_id):
    """Rename a playlist folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    playlists = config.get('playlists', config.get('libraries', []))
    
    for playlist in playlists:
        if playlist['id'] == playlist_id:
            playlist['name'] = data.get('name', playlist['name'])
            config['playlists'] = playlists
            if 'libraries' in config:
                del config['libraries']
            await asyncio.to_thread(save_config, config)
            return jsonify(playlist)
    
    return jsonify({'error': 'Playlist folder not found'}), 404

@app.route('/api/audio/playlists/<int:playlist_id>', methods=['DELETE'])
@require_auth(user_manager)
async def delete_playlist(playlist_id):
    """Delete a playlist folder"""
    config = await asyncio.to_thread(load_config)
    playlists = config.get('playlists', config.get('libraries', []))
    config['playlists'] = [p for p in playlists if p['id'] != playlist_id]
    if 'libraries' in config:
        del config['libraries']
    await asyncio.to_thread(save_config, config)
    return '', 204

@app.route('/api/audio/playlists/<int:playlist_id>/files', methods=['GET'])
async def get_playlist_files(playlist_id):
    """Get all playlist files in a folder"""
    config = await asyncio.to_thread(load_config)
    playlists = config.get('playlists', config.get('libraries', []))
    playlist_folder = next((pf for pf in playlists if pf['id'] == playlist_id), None)
    
    if not playlist_folder:
        return jsonify({'error': 'Playlist folder not found'}), 404
    
    playlist_files = await asyncio.to_thread(library_manager.get_playlists, playlist_folder['path'])
    return jsonify(playlist_files)

# Keep old endpoints for backward compatibility
@app.route('/api/audio/libraries', methods=['GET'])
async def get_libraries():
    """Get all configured libraries (deprecated, use /api/playlists)"""
    return await get_playlists()

@app.route('/api/audio/libraries', methods=['POST'])
async def add_library():
    """Add a new library (deprecated, use /api/playlists)"""
    return await add_playlist()

@app.route('/api/audio/libraries/<int:library_id>/playlists', methods=['GET'])
async def get_playlists_old(library_id):
    """Get all playlists in a library (deprecated, use /api/playlists/<id>/files)"""
    return await get_playlist_files(library_id)

@app.route('/api/audio/playlists/<int:playlist_id>/tracks', methods=['GET'])
async def get_playlist_tracks(playlist_id):
    """Get all tracks in a playlist"""
    # This is a simplified implementation
    # In production, you'd need to map playlist_id to actual file
    config = await asyncio.to_thread(load_config)
    # For now, return empty list
    return jsonify([])

# Sound Effects Management APIs
@app.route('/api/audio/soundeffects', methods=['GET'])
@require_auth(user_manager)
async def get_sound_effects_folders():
    """Get all configured sound effects folders"""
    config = await asyncio.to_thread(load_config)
    return jsonify(config.get('sound_effects', []))

@app.route('/api/audio/soundeffects', methods=['POST'])
@require_admin(user_manager)
async def add_sound_effects_folder():
    """Add a new sound effects folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    
    if 'sound_effects' not in config:
        config['sound_effects'] = []
    
    # Generate ID based on max existing ID + 1, or 1 if no folders exist
    existing_ids = [f['id'] for f in config['sound_effects']]
    new_id = max(existing_ids) + 1 if existing_ids else 1
    
    sound_effects_folder = {
        'id': new_id,
        'name': data.get('name'),
        'path': data.get('path'),
        'storage_id': data.get('storage_id')
    }
    
    config['sound_effects'].append(sound_effects_folder)
    await asyncio.to_thread(save_config, config)
    
    return jsonify(sound_effects_folder), 201

@app.route('/api/audio/soundeffects/<int:folder_id>', methods=['PUT'])
@require_admin(user_manager)
async def rename_sound_effects_folder(folder_id):
    """Rename a sound effects folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    sound_effects = config.get('sound_effects', [])
    
    for folder in sound_effects:
        if folder['id'] == folder_id:
            folder['name'] = data.get('name', folder['name'])
            config['sound_effects'] = sound_effects
            await asyncio.to_thread(save_config, config)
            return jsonify(folder)
    
    return jsonify({'error': 'Sound effects folder not found'}), 404

@app.route('/api/audio/soundeffects/<int:folder_id>', methods=['DELETE'])
@require_admin(user_manager)
async def delete_sound_effects_folder(folder_id):
    """Delete a sound effects folder"""
    config = await asyncio.to_thread(load_config)
    sound_effects = config.get('sound_effects', [])
    config['sound_effects'] = [f for f in sound_effects if f['id'] != folder_id]
    await asyncio.to_thread(save_config, config)
    return '', 204

@app.route('/api/audio/soundeffects/<int:folder_id>/files', methods=['GET'])
async def get_sound_effects_files(folder_id):
    """Get all audio files in a sound effects folder"""
    config = await asyncio.to_thread(load_config)
    sound_effects = config.get('sound_effects', [])
    folder = next((f for f in sound_effects if f['id'] == folder_id), None)
    
    if not folder:
        return jsonify({'error': 'Sound effects folder not found'}), 404
    
    audio_files = await asyncio.to_thread(sound_effects_manager.get_audio_files, folder['path'])
    return jsonify(audio_files)

@app.route('/api/audio/soundeffects/play', methods=['POST'])
async def play_sound_effect():
    """Play a sound effect in parallel with music"""
    data = request.json
    sound_path = data.get('sound_path')
    
    if not sound_path:
        return jsonify({'error': 'sound_path is required'}), 400
    
    result = await asyncio.to_thread(playback_controller.play_sound_effect, sound_path)
    if result:
        return jsonify({'status': 'playing', 'sound_path': sound_path})
    else:
        return jsonify({'error': 'Failed to play sound effect'}), 500

# Music Management APIs
@app.route('/api/audio/music', methods=['GET'])
@require_auth(user_manager)
async def get_music_folders():
    """Get all configured music folders"""
    config = await asyncio.to_thread(load_config)
    return jsonify(config.get('music_folders', []))

@app.route('/api/audio/music', methods=['POST'])
@require_admin(user_manager)
async def add_music_folder():
    """Add a new music folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    
    if 'music_folders' not in config:
        config['music_folders'] = []
    
    # Generate ID based on max existing ID + 1, or 1 if no folders exist
    existing_ids = [f['id'] for f in config['music_folders']]
    new_id = max(existing_ids) + 1 if existing_ids else 1
    
    music_folder = {
        'id': new_id,
        'name': data.get('name'),
        'path': data.get('path'),
        'recursive': data.get('recursive', False),
        'storage_id': data.get('storage_id')
    }
    
    config['music_folders'].append(music_folder)
    await asyncio.to_thread(save_config, config)
    
    return jsonify(music_folder), 201

@app.route('/api/audio/music/<int:folder_id>', methods=['PUT'])
@require_admin(user_manager)
async def update_music_folder(folder_id):
    """Update a music folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    music_folders = config.get('music_folders', [])
    
    for folder in music_folders:
        if folder['id'] == folder_id:
            folder['name'] = data.get('name', folder['name'])
            folder['path'] = data.get('path', folder['path'])
            folder['recursive'] = data.get('recursive', folder.get('recursive', False))
            config['music_folders'] = music_folders
            await asyncio.to_thread(save_config, config)
            return jsonify(folder)
    
    return jsonify({'error': 'Music folder not found'}), 404

@app.route('/api/audio/music/<int:folder_id>', methods=['DELETE'])
@require_admin(user_manager)
async def delete_music_folder(folder_id):
    """Delete a music folder"""
    config = await asyncio.to_thread(load_config)
    music_folders = config.get('music_folders', [])
    config['music_folders'] = [f for f in music_folders if f['id'] != folder_id]
    await asyncio.to_thread(save_config, config)
    return '', 204

@app.route('/api/audio/music/<int:folder_id>/tracks', methods=['GET'])
async def get_music_tracks(folder_id):
    """Get all tracks in a music folder with metadata"""
    config = await asyncio.to_thread(load_config)
    music_folders = config.get('music_folders', [])
    folder = next((f for f in music_folders if f['id'] == folder_id), None)
    
    if not folder:
        return jsonify({'error': 'Music folder not found'}), 404
    
    # Check if force refresh is requested
    force_refresh = request.args.get('refresh', 'false').lower() == 'true'
    
    tracks = await asyncio.to_thread(
        music_manager.get_audio_files,
        folder['path'], 
        folder.get('recursive', False),
        folder_id=folder_id,
        force_refresh=force_refresh,
        include_duration=False
    )
    return jsonify(tracks)

@app.route('/api/audio/music/<int:folder_id>/refresh', methods=['POST'])
async def refresh_music_folder(folder_id):
    """Refresh a music folder and update cache.

    Performs a soft refresh: existing cached tracks are kept as-is and only
    newly-discovered files are added, avoiding a full re-scan.
    """
    config = await asyncio.to_thread(load_config)
    music_folders = config.get('music_folders', [])
    folder = next((f for f in music_folders if f['id'] == folder_id), None)
    
    if not folder:
        return jsonify({'error': 'Music folder not found'}), 404
    
    # Soft refresh - keep existing cache and only add newly-found files.
    tracks = await asyncio.to_thread(
        music_manager.get_audio_files,
        folder['path'],
        folder.get('recursive', False),
        folder_id=folder_id,
        soft_refresh=True,
        include_duration=False
    )
    
    return jsonify({
        'success': True,
        'folder_id': folder_id,
        'track_count': len(tracks)
    })

@app.route('/api/audio/music/search', methods=['POST'])
async def search_music_tracks():
    """Search tracks across all music folders by various criteria"""
    data = request.json
    
    # Get search criteria
    artist = data.get('artist')
    duration_min = data.get('duration_min')
    duration_max = data.get('duration_max')
    tags = data.get('tags')  # List of tags
    title = data.get('title')
    folder_id = data.get('folder_id')  # Optional: search in specific folder
    
    # Get all tracks from music folders
    config = await asyncio.to_thread(load_config)
    music_folders = config.get('music_folders', [])
    
    if folder_id:
        music_folders = [f for f in music_folders if f['id'] == folder_id]
    
    all_tracks = []
    for folder in music_folders:
        tracks = await asyncio.to_thread(
            music_manager.get_audio_files,
            folder['path'], 
            folder.get('recursive', False),
            folder_id=folder['id']  # Pass folder_id to enable caching
        )
        all_tracks.extend(tracks)
    
    # Apply search filters
    filtered_tracks = await asyncio.to_thread(
        music_manager.search_tracks,
        all_tracks,
        artist=artist,
        duration_min=duration_min,
        duration_max=duration_max,
        tags=tags,
        title=title
    )
    
    return jsonify(filtered_tracks)

@app.route('/api/audio/music/playlists-folder', methods=['GET'])
async def get_playlists_folder():
    """Get the configured playlist folder path"""
    config = await asyncio.to_thread(load_config)
    return jsonify({'path': config.get('playlist_folder_path', '')})

@app.route('/api/audio/music/playlists-folder', methods=['PUT'])
@require_admin(user_manager)
async def set_playlists_folder():
    """Set the playlist folder path"""
    data = request.json
    path = data.get('path')
    
    if not path:
        return jsonify({'error': 'path is required'}), 400
    
    config = await asyncio.to_thread(load_config)
    config['playlist_folder_path'] = path
    await asyncio.to_thread(save_config, config)
    
    return jsonify({'path': path})

@app.route('/api/audio/music/playlists/create', methods=['POST'])
@require_auth(user_manager)
async def create_music_playlist():
    """Create a new M3U playlist from selected tracks"""
    data = request.json
    
    playlist_name = data.get('playlist_name')
    media_ids = data.get('media_ids', [])
    
    if not playlist_name:
        return jsonify({'error': 'playlist_name is required'}), 400
    
    if not media_ids or not isinstance(media_ids, list):
        return jsonify({'error': 'media_ids list cannot be empty'}), 400
    
    # Get playlist folder from config
    config = await asyncio.to_thread(load_config)
    playlist_folder = config.get('playlist_folder_path')
    
    if not playlist_folder:
        return jsonify({'error': 'Playlist folder not configured'}), 400
    
    # Create playlist file path
    playlist_filename = f"{playlist_name}.m3u"
    playlist_path = os.path.join(playlist_folder, playlist_filename)
    
    # Check if playlist already exists
    if await asyncio.to_thread(os.path.exists, playlist_path):
        return jsonify({'error': 'Playlist already exists'}), 400

    # Resolve media_ids to track info via cache
    info_by_id = await asyncio.to_thread(db.get_music_tracks_by_media_ids, media_ids)
    missing = [mid for mid in media_ids if isinstance(mid, str) and mid and mid not in info_by_id]
    if missing:
        return jsonify({'error': 'One or more media_ids were not found', 'missing_media_ids': missing}), 404

    tracks = []
    for mid in media_ids:
        info = info_by_id.get(mid)
        if not info or not info.get('path'):
            continue
        tracks.append({
            'path': info.get('path'),
            'name': info.get('name'),
            'artist': info.get('artist'),
            'title': info.get('title') or info.get('name'),
            'album': info.get('album'),
            'duration': info.get('duration') or 0,
            'tags': info.get('tags') or [],
            'media_id': mid,
        })
    
    # Create the playlist with relative paths
    success = await asyncio.to_thread(
        music_manager.create_playlist,
        playlist_path, 
        tracks, 
        base_path=playlist_folder
    )
    
    if success:
        return jsonify({
            'success': True,
            'playlist_path': playlist_path,
            'playlist_name': playlist_name
        }), 201
    else:
        return jsonify({'error': 'Failed to create playlist'}), 500

@app.route('/api/audio/music/playlists/<path:playlist_name>/add-track', methods=['POST'])
@require_auth(user_manager)
async def add_track_to_music_playlist(playlist_name):
    """Add a track to an existing playlist"""
    data = request.json
    media_id = data.get('media_id')
    if not media_id or not isinstance(media_id, str):
        return jsonify({'error': 'media_id is required'}), 400
    
    # Get playlist folder from config
    config = await asyncio.to_thread(load_config)
    playlist_folder = config.get('playlist_folder_path')
    
    if not playlist_folder:
        return jsonify({'error': 'Playlist folder not configured'}), 400
    
    # Build playlist path
    playlist_path = os.path.join(playlist_folder, f"{playlist_name}.m3u")
    
    if not await asyncio.to_thread(os.path.exists, playlist_path):
        return jsonify({'error': 'Playlist not found'}), 404

    info = (await asyncio.to_thread(db.get_music_tracks_by_media_ids, [media_id])).get(media_id)
    if not info or not info.get('path'):
        return jsonify({'error': 'media_id not found'}), 404

    track = {
        'path': info.get('path'),
        'name': info.get('name'),
        'artist': info.get('artist'),
        'title': info.get('title') or info.get('name'),
        'album': info.get('album'),
        'duration': info.get('duration') or 0,
        'tags': info.get('tags') or [],
        'media_id': media_id,
    }
    
    # Add track to playlist
    success = await asyncio.to_thread(
        music_manager.add_track_to_playlist,
        playlist_path,
        track,
        base_path=playlist_folder
    )
    
    if success:
        return jsonify({'success': True})
    else:
        return jsonify({'error': 'Track already exists in playlist or failed to add'}), 400

@app.route('/api/audio/playback/add-tracks', methods=['POST'])
async def add_tracks_to_current_playlist():
    """Add tracks to the current playing playlist"""
    data = request.json
    media_ids = data.get('media_ids', [])

    if not media_ids or not isinstance(media_ids, list):
        return jsonify({'error': 'media_ids is required'}), 400

    info_by_id = await asyncio.to_thread(db.get_music_tracks_by_media_ids, media_ids)
    missing = [mid for mid in media_ids if isinstance(mid, str) and mid and mid not in info_by_id]
    if missing:
        return jsonify({'error': 'One or more media_ids were not found', 'missing_media_ids': missing}), 404

    track_paths = [info_by_id[mid]['path'] for mid in media_ids if mid in info_by_id and info_by_id[mid].get('path')]
    if not track_paths:
        return jsonify({'error': 'No valid tracks resolved from media_ids'}), 400
    
    # Validate that all track files exist and enrich with metadata (same tooling as Music tab)
    valid_tracks = []
    for track_path in track_paths:
        if not await asyncio.to_thread(os.path.exists, track_path):
            print(f"Warning: Skipping non-existent track: {track_path}")
            continue

        track_obj = {'path': track_path}
        try:
            metadata = await asyncio.to_thread(
                read_audio_metadata,
                track_path,
                include_duration=True,
                include_times=True,
                include_tags=False,
            )
            if isinstance(metadata, dict):
                track_obj.update(metadata)
        except Exception:
            # Best-effort: metadata is optional for playback.
            pass

        # Always apply the shared display-title fallback.
        track_obj['title'] = display_title(track_obj)
        valid_tracks.append(track_obj)
    
    if not valid_tracks:
        return jsonify({'error': 'No valid tracks found'}), 400
    
    # Add tracks to current playlist
    current_tracks = await asyncio.to_thread(playback_controller.get_playlist_tracks)
    
    # Get existing track paths to avoid duplicates
    existing_paths = {track['path'] for track in current_tracks}
    
    # Add only new tracks
    tracks_added = 0
    for track in valid_tracks:
        if track['path'] not in existing_paths:
            playback_controller.current_playlist.append(track)
            tracks_added += 1
    
    # If shuffle is enabled, update shuffled playlist
    if playback_controller.shuffle_enabled:
        await asyncio.to_thread(playback_controller._apply_shuffle, preserve_current=True)
    
    return jsonify({
        'success': True,
        'tracks_added': tracks_added,
        'total_tracks': len(playback_controller.current_playlist)
    })

# Playback Control APIs
@app.route('/api/audio/playback/insert-next', methods=['POST'])
async def insert_next_track():
    """Insert a library track after the current track and play it."""
    data = request.get_json(silent=True) or {}
    media_id = data.get('media_id')
    if not isinstance(media_id, str) or not media_id:
        return jsonify({'error': 'media_id is required'}), 400

    tracks = await asyncio.to_thread(db.get_music_tracks_by_media_ids, [media_id])
    path = tracks.get(media_id, {}).get('path')
    if not path or not await asyncio.to_thread(os.path.isfile, path):
        return jsonify({'error': 'Track not found'}), 404

    track = {'path': path}
    try:
        metadata = await asyncio.to_thread(
            read_audio_metadata, path, include_duration=True, include_times=True, include_tags=False,
        )
        if isinstance(metadata, dict):
            track.update(metadata)
    except Exception:
        pass
    track['title'] = display_title(track)
    user = await asyncio.to_thread(user_manager.get_user_from_session, request.cookies.get('session_id'))
    if user:
        playback_controller.current_username = user['username']
    if not await asyncio.to_thread(playback_controller.insert_next_and_play, track):
        return jsonify({'error': 'Unable to play track'}), 500
    return jsonify({'status': 'playing'})


@app.route('/api/audio/playback/play', methods=['POST'])
async def play():
    """Start or resume playback"""
    data = request.json
    playlist_path = data.get('playlist_path')
    track_index = data.get('track_index', 0)
    
    # Get current user from session (if available)
    session_id = request.cookies.get('session_id')
    user = await asyncio.to_thread(user_manager.get_user_from_session, session_id)
    if user:
        playback_controller.current_username = user['username']
    
    if playlist_path:
        result = await asyncio.to_thread(playback_controller.load_playlist, playlist_path)
        if result:
            # Best-effort: ensure duration is present for the selected track.
            # This runs on both Windows and Unix (mutagen only) and can also
            # backfill the SQLite cache when the track exists there.
            try:
                if 0 <= track_index < len(playback_controller.current_playlist):
                    track = playback_controller.current_playlist[track_index]
                    duration_val = track.get('duration')

                    has_duration = False
                    if isinstance(duration_val, (int, float)):
                        has_duration = True
                    elif isinstance(duration_val, str):
                        try:
                            float(duration_val)
                            has_duration = True
                        except ValueError:
                            has_duration = False

                    if not has_duration and track.get('path'):
                        computed = await asyncio.to_thread(music_manager.compute_duration_seconds, track['path'])
                        if computed is not None:
                            track['duration'] = computed
                            await asyncio.to_thread(music_manager.backfill_cached_duration, track['path'], computed)
            except Exception:
                pass

            await asyncio.to_thread(playback_controller.play, track_index)
            return jsonify({'status': 'playing', 'track_index': track_index})
    else:
        await asyncio.to_thread(playback_controller.resume)
        return jsonify({'status': 'playing'})
    
    return jsonify({'error': 'Invalid request'}), 400

@app.route('/api/audio/playback/pause', methods=['POST'])
async def pause():
    """Pause playback"""
    await asyncio.to_thread(playback_controller.pause)
    return jsonify({'status': 'paused'})

@app.route('/api/audio/playback/stop', methods=['POST'])
async def stop():
    """Stop playback"""
    await asyncio.to_thread(playback_controller.stop_and_clear_playlist)
    return jsonify({'status': 'stopped'})

@app.route('/api/audio/playback/next', methods=['POST'])
async def next_track():
    """Skip to next track"""
    await asyncio.to_thread(playback_controller.next)
    return jsonify({'status': 'playing'})

@app.route('/api/audio/playback/previous', methods=['POST'])
async def previous_track():
    """Go to previous track"""
    await asyncio.to_thread(playback_controller.previous)
    return jsonify({'status': 'playing'})

@app.route('/api/audio/playback/volume', methods=['POST'])
async def set_volume():
    """Set playback volume"""
    data = request.json
    volume = data.get('volume', 50)
    await asyncio.to_thread(playback_controller.set_volume, volume)
    return jsonify({'volume': volume})

@app.route('/api/audio/playback/shuffle', methods=['POST'])
async def set_shuffle():
    """Toggle shuffle mode"""
    data = request.json
    enabled = data.get('enabled', False)
    result = await asyncio.to_thread(playback_controller.set_shuffle, enabled)
    return jsonify({'shuffle': enabled, 'success': result})

@app.route('/api/audio/playback/repeat', methods=['POST'])
async def set_repeat():
    """Set repeat mode"""
    data = request.json
    mode = data.get('mode', 'none')
    result = await asyncio.to_thread(playback_controller.set_repeat_mode, mode)
    if result:
        return jsonify({'repeat_mode': mode, 'success': True})
    else:
        return jsonify({'error': 'Invalid repeat mode'}), 400

@app.route('/api/audio/playback/seek', methods=['POST'])
async def seek():
    """Seek to a position in the current track"""
    data = request.json
    position = data.get('position', 0)
    result = await asyncio.to_thread(playback_controller.seek, position)
    if result:
        return jsonify({'success': True, 'position': position})
    else:
        return jsonify({'error': 'Seek failed'}), 400

@app.route('/api/audio/playback/status', methods=['GET'])
async def get_status():
    """Get current playback status"""
    status = await asyncio.to_thread(playback_controller.get_status)
    return jsonify(status)

@app.route('/api/audio/playback/events')
def audio_status_stream():
    """SSE endpoint for real-time audio playback status updates"""
    def generate():
        # Create queue for this client
        client_queue = queue.Queue(maxsize=10)
        with queues_lock:
            audio_status_queues.append(client_queue)
        
        try:
            # Send initial status immediately
            status = playback_controller.get_status()
            yield f"data: {json.dumps(status)}\n\n"
            
            # Stream updates as they arrive
            while True:
                try:
                    # Wait up to 30 seconds for status update
                    status = client_queue.get(timeout=30)
                    yield f"data: {json.dumps(status)}\n\n"
                except queue.Empty:
                    # Send keepalive comment to prevent timeout
                    yield ": keepalive\n\n"
        finally:
            # Cleanup when client disconnects
            with queues_lock:
                if client_queue in audio_status_queues:
                    audio_status_queues.remove(client_queue)
    
    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',  # Disable nginx buffering if behind proxy
            'Connection': 'keep-alive',
        }
    )

@app.route('/api/audio/playback/tracks', methods=['GET'])
async def get_tracks():
    """Get all tracks in the current playlist"""
    tracks = await asyncio.to_thread(playback_controller.get_playlist_tracks)
    return jsonify({'tracks': tracks})

@app.route('/api/audio/playback/tracks/<int:track_index>/times', methods=['PUT'])
async def set_track_times(track_index):
    """Set custom start and end times for a specific track"""
    try:
        data = request.json
        start_time = data.get('start_time')
        end_time = data.get('end_time')
        
        # Validate input
        if start_time is not None and (not isinstance(start_time, (int, float)) or start_time < 0):
            return jsonify({'error': 'start_time must be a non-negative number'}), 400
        
        if end_time is not None and (not isinstance(end_time, (int, float)) or end_time < 0):
            return jsonify({'error': 'end_time must be a non-negative number'}), 400
        
        if start_time is not None and end_time is not None and start_time >= end_time:
            return jsonify({'error': 'start_time must be less than end_time'}), 400
        
        result = await asyncio.to_thread(playback_controller.set_track_times, track_index, start_time, end_time)
        
        if result:
            return jsonify({'success': True, 'track_index': track_index})
        else:
            return jsonify({'error': 'Invalid track index or playlist not loaded'}), 400
            
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# Crossfade Configuration APIs
@app.route('/api/audio/crossfade/config', methods=['GET'])
async def get_crossfade_config():
    """Get current crossfade configuration"""
    return jsonify(await asyncio.to_thread(playback_controller.get_crossfade_config))

@app.route('/api/audio/crossfade/config', methods=['PUT'])
async def update_crossfade_config():
    """Update crossfade configuration"""
    try:
        data = request.json
        
        # Validate input
        if 'enabled' in data and not isinstance(data['enabled'], bool):
            return jsonify({'error': 'enabled must be a boolean'}), 400
        
        if 'duration_ms' in data:
            if not isinstance(data['duration_ms'], (int, float)) or data['duration_ms'] < 0:
                return jsonify({'error': 'duration_ms must be a positive number'}), 400
        
        if 'fade_out_start_before_end_ms' in data:
            if not isinstance(data['fade_out_start_before_end_ms'], (int, float)) or data['fade_out_start_before_end_ms'] < 0:
                return jsonify({'error': 'fade_out_start_before_end_ms must be a positive number'}), 400
        
        # Update playback controller config
        await asyncio.to_thread(playback_controller.update_crossfade_config, data)
        
        # Update and save config file
        config = await asyncio.to_thread(load_config)
        if 'crossfade' not in config:
            config['crossfade'] = {}
        config['crossfade'].update(data)
        await asyncio.to_thread(save_config, config)
        
        return jsonify(await asyncio.to_thread(playback_controller.get_crossfade_config))
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ============================================
# General Settings APIs
# ============================================

@app.route('/api/settings', methods=['GET'])
async def get_settings():
    """Get all application settings"""
    try:
        config = await asyncio.to_thread(load_config)
        
        # Provide defaults for all settings
        settings = {
            'crossfade': config.get('crossfade', {
                'enabled': True,
                'duration_ms': 3000,
                'fade_out_start_before_end_ms': 5000
            }),
            'video': config.get('video', {
                'fullscreen': True,
                'preferred_screen': None
            }),
            'stats_folder': config.get('stats_folder', '')
        }
        
        return jsonify(settings)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/settings', methods=['PUT'])
@require_admin(user_manager)
async def update_settings():
    """Update application settings"""
    try:
        data = request.json
        config = await asyncio.to_thread(load_config)
        
        # Update crossfade settings if provided
        if 'crossfade' in data:
            crossfade_data = data['crossfade']
            
            # Validate crossfade input
            if 'enabled' in crossfade_data and not isinstance(crossfade_data['enabled'], bool):
                return jsonify({'error': 'crossfade.enabled must be a boolean'}), 400
            
            if 'duration_ms' in crossfade_data:
                if not isinstance(crossfade_data['duration_ms'], (int, float)) or crossfade_data['duration_ms'] < 0:
                    return jsonify({'error': 'crossfade.duration_ms must be a positive number'}), 400
            
            if 'fade_out_start_before_end_ms' in crossfade_data:
                if not isinstance(crossfade_data['fade_out_start_before_end_ms'], (int, float)) or crossfade_data['fade_out_start_before_end_ms'] < 0:
                    return jsonify({'error': 'crossfade.fade_out_start_before_end_ms must be a positive number'}), 400
            
            # Update playback controller config
            await asyncio.to_thread(playback_controller.update_crossfade_config, crossfade_data)
            
            # Update config
            if 'crossfade' not in config:
                config['crossfade'] = {}
            config['crossfade'].update(crossfade_data)
        
        # Update video settings if provided
        if 'video' in data:
            video_data = data['video']
            
            # Validate video input
            if 'fullscreen' in video_data and not isinstance(video_data['fullscreen'], bool):
                return jsonify({'error': 'video.fullscreen must be a boolean'}), 400
            
            if 'preferred_screen' in video_data:
                if video_data['preferred_screen'] is not None and not isinstance(video_data['preferred_screen'], (int, str)):
                    return jsonify({'error': 'video.preferred_screen must be null, a number, or a string'}), 400
            
            # Update config
            if 'video' not in config:
                config['video'] = {}
            config['video'].update(video_data)
            
            # Apply video settings to video playback controller
            await asyncio.to_thread(video_playback_controller.update_video_config, video_data)
        
        # Update stats folder if provided
        if 'stats_folder' in data:
            stats_folder = data['stats_folder']
            
            # Validate stats_folder input
            if not isinstance(stats_folder, str):
                return jsonify({'error': 'stats_folder must be a string'}), 400
            
            # Update config
            config['stats_folder'] = stats_folder
            
            # Update stats manager with new folder
            await asyncio.to_thread(stats_manager.set_stats_folder, stats_folder if stats_folder else None)
        
        # Save config
        await asyncio.to_thread(save_config, config)
        
        # Return updated settings
        settings = {
            'crossfade': config.get('crossfade', {}),
            'video': config.get('video', {}),
            'stats_folder': config.get('stats_folder', '')
        }
        
        return jsonify(settings)
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ============================================
# Video Management APIs
# ============================================

# Video Library Management
@app.route('/api/video/libraries', methods=['GET'])
@require_auth(user_manager)
async def get_video_libraries():
    """Get all configured video libraries"""
    config = await asyncio.to_thread(load_config)
    return jsonify(config.get('video_libraries', []))

@app.route('/api/video/libraries', methods=['POST'])
@require_admin(user_manager)
async def add_video_library():
    """Add a new video library folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    
    if 'video_libraries' not in config:
        config['video_libraries'] = []
    
    # Generate ID
    existing_ids = [f['id'] for f in config['video_libraries']]
    new_id = max(existing_ids) + 1 if existing_ids else 1
    
    library = {
        'id': new_id,
        'name': data.get('name'),
        'path': data.get('path'),
        'recursive': data.get('recursive', False)
    }
    
    config['video_libraries'].append(library)
    await asyncio.to_thread(save_config, config)
    
    return jsonify(library), 201

@app.route('/api/video/libraries/<int:library_id>', methods=['PUT'])
@require_admin(user_manager)
async def update_video_library(library_id):
    """Update a video library"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    libraries = config.get('video_libraries', [])
    
    for lib in libraries:
        if lib['id'] == library_id:
            lib['name'] = data.get('name', lib['name'])
            config['video_libraries'] = libraries
            await asyncio.to_thread(save_config, config)
            return jsonify(lib)
    
    return jsonify({'error': 'Video library not found'}), 404

@app.route('/api/video/libraries/<int:library_id>', methods=['DELETE'])
@require_admin(user_manager)
async def delete_video_library(library_id):
    """Delete a video library"""
    config = await asyncio.to_thread(load_config)
    libraries = config.get('video_libraries', [])
    config['video_libraries'] = [lib for lib in libraries if lib['id'] != library_id]
    await asyncio.to_thread(save_config, config)
    
    # Invalidate cache for this library
    await asyncio.to_thread(video_manager.invalidate_cache, library_id)
    
    return '', 204


@app.route('/api/video/libraries/<int:library_id>/refresh', methods=['POST'])
@require_auth(user_manager)
async def refresh_video_library(library_id):
    """Refresh/rescan a video library and update cache.

    This endpoint backs the Video Library UI "Refresh" action. It performs a
    soft refresh: existing cache entries are kept as-is and only newly-discovered
    files are added, which avoids re-scraping the whole library.
    """
    t0 = time.perf_counter()
    config = await asyncio.to_thread(load_config)
    libraries = config.get('video_libraries', [])
    library = next((lib for lib in libraries if lib['id'] == library_id), None)

    if not library:
        return jsonify({'error': 'Video library not found'}), 404

    # Soft refresh - keep existing cache and only add newly-found files.
    t_scan0 = time.perf_counter()
    videos = await asyncio.to_thread(
        video_manager.get_video_files,
        library['path'],
        library.get('recursive', False),
        folder_id=library_id,
        soft_refresh=True,
    )

    logger.info(
        "Video library refresh timing library_id=%s recursive=%s videos=%s scan=%.3fs total=%.3fs",
        library_id,
        bool(library.get('recursive', False)),
        len(videos) if isinstance(videos, list) else -1,
        time.perf_counter() - t_scan0,
        time.perf_counter() - t0,
    )

    return jsonify({
        'success': True,
        'library_id': library_id,
        'video_count': len(videos),
    })

@app.route('/api/video/libraries/<int:library_id>/videos', methods=['GET'])
async def get_library_videos(library_id):
    """Get all videos in a library"""
    t0 = time.perf_counter()
    config = await asyncio.to_thread(load_config)
    libraries = config.get('video_libraries', [])
    library = next((lib for lib in libraries if lib['id'] == library_id), None)
    
    if not library:
        return jsonify({'error': 'Video library not found'}), 404
    
    # Check if force refresh is requested
    force_refresh = request.args.get('refresh', '').lower() == 'true'

    logger.info(
        "Library videos request library_id=%s refresh=%s recursive=%s path=%s",
        library_id,
        bool(force_refresh),
        bool(library.get('recursive', False)),
        library.get('path'),
    )

    t_scan0 = time.perf_counter()
    videos = await asyncio.to_thread(
        video_manager.get_video_files,
        library['path'],
        library.get('recursive', False),
        folder_id=library_id,
        force_refresh=force_refresh
    )
    t_scan = time.perf_counter() - t_scan0

    # Enrich each video with playback stats.
    # Fields:
    # - playcount: number of plays recorded in media-player-stats DB
    # - last_played: latest play timestamp (unix epoch seconds)
    try:
        t_stats0 = time.perf_counter()
        video_paths = [v.get('path') for v in videos if isinstance(v, dict)]
        video_media_ids = [v.get('media_id') for v in videos if isinstance(v, dict) and isinstance(v.get('media_id'), str)]

        session_id = request.cookies.get('session_id')
        user = await asyncio.to_thread(user_manager.get_user_from_session, session_id) if session_id else None
        username = user.get('username') if isinstance(user, dict) else None

        play_stats_by_media_id = (
            await asyncio.to_thread(stats_manager.get_media_play_stats_by_media_id, video_media_ids, username=username)
            if stats_manager
            else {}
        )
        play_stats_by_path = (
            await asyncio.to_thread(stats_manager.get_media_play_stats, video_paths, username=username)
            if stats_manager
            else {}
        )
        for video in videos:
            if not isinstance(video, dict):
                continue
            stats = None
            mid = video.get('media_id')
            if isinstance(mid, str) and mid:
                stats = play_stats_by_media_id.get(mid)
            if stats is None:
                stats = play_stats_by_path.get(video.get('path'))
            video['playcount'] = stats.get('playcount', 0) if stats else 0
            video['last_played'] = stats.get('last_played') if stats else None
        t_stats = time.perf_counter() - t_stats0
    except Exception:
        # Stats are optional; avoid breaking video listings if stats DB is unavailable.
        t_stats = None
        for video in videos:
            if isinstance(video, dict):
                video.setdefault('playcount', 0)
                video.setdefault('last_played', None)

    # Add a promotion score for ranking/recommendations.
    t_score0 = time.perf_counter()
    for video in videos:
        if not isinstance(video, dict):
            continue
        file_path = video.get('path') or video.get('name') or ''
        try:
            video['promotion_score'] = calculate_promotion_score(
                file_path=file_path,
                playcount=video.get('playcount'),
                last_played=video.get('last_played'),
                user_rating=video.get('user_rating'),
            )
        except Exception:
            video['promotion_score'] = 0.0
    t_score = time.perf_counter() - t_score0

    logger.info(
        "Library videos timing library_id=%s videos=%s scan=%.3fs stats=%s score=%.3fs total=%.3fs",
        library_id,
        len(videos) if isinstance(videos, list) else -1,
        t_scan,
        (f"{t_stats:.3f}s" if isinstance(t_stats, float) else "err" if t_stats is None else "n/a"),
        t_score,
        time.perf_counter() - t0,
    )
    return jsonify(videos)


@app.route('/api/video/libraries/<int:library_id>/series', methods=['GET'])
async def get_library_series(library_id):
    """Get hierarchical series data for a library.

    Intended for recursive libraries. Series/Season are inferred from folder structure:
    - Series: top-level folder inside the library root
    - Season: second-level folder inside a series folder
    """
    logger.info("Library series request library_id=%s", library_id)
    config = await asyncio.to_thread(load_config)
    libraries = config.get('video_libraries', [])
    library = next((lib for lib in libraries if lib['id'] == library_id), None)

    if not library:
        return jsonify({'error': 'Video library not found'}), 404

    if not library.get('recursive', False):
        # Series/season inference only applies to recursive scans.
        return jsonify([])

    force_refresh = request.args.get('refresh', '').lower() == 'true'

    series = None

    # Prefer the DB-backed series cache when available.
    if not force_refresh and getattr(video_manager, 'cache', None) is not None:
        try:
            logger.info("Attempting to load series tree from cache for library_id=%s", library_id)
            series = video_manager.cache.get_cached_series_tree(library_id)
        except Exception as ex:
            logger.warning("Failed to load series tree from cache for library_id=%s: %s", library_id, ex)
            series = None

    if series is None:
        # Cache miss/invalid (or refresh requested): build from scan/cached videos.
        logger.info("Building series tree from scan for library_id=%s force_refresh=%s", library_id, bool(force_refresh))
        series = await asyncio.to_thread(
            video_manager.build_series_tree,
            library['path'],
            folder_id=library_id,
            force_refresh=force_refresh,
        )

        # If we didn't refresh, we may have built from cached videos; backfill
        # Series/Season tables without rewriting videos.
        if not force_refresh and getattr(video_manager, 'cache', None) is not None:
            try:
                logger.info("Caching series tree for library_id=%s", library_id)
                video_manager.cache.cache_series_tree(library_id, series)
            except Exception:
                pass

    # Optionally enrich nested videos with play stats.
    try:
        logger.info("Enriching series videos with play stats for library_id=%s", library_id)
        all_video_paths: list[str] = []
        all_media_ids: list[str] = []
        for s in series:
            if not isinstance(s, dict):
                continue
            for v in (s.get('videos') or []):
                if isinstance(v, dict) and isinstance(v.get('path'), str):
                    all_video_paths.append(v['path'])
                if isinstance(v, dict) and isinstance(v.get('media_id'), str):
                    all_media_ids.append(v['media_id'])
            for season in (s.get('seasons') or []):
                if not isinstance(season, dict):
                    continue
                for v in (season.get('videos') or []):
                    if isinstance(v, dict) and isinstance(v.get('path'), str):
                        all_video_paths.append(v['path'])
                    if isinstance(v, dict) and isinstance(v.get('media_id'), str):
                        all_media_ids.append(v['media_id'])

        session_id = request.cookies.get('session_id')
        user = user_manager.get_user_from_session(session_id) if session_id else None
        username = user.get('username') if isinstance(user, dict) else None

        play_stats_by_media_id = (
            await asyncio.to_thread(stats_manager.get_media_play_stats_by_media_id, all_media_ids, username=username)
            if stats_manager
            else {}
        )
        play_stats_by_path = (
            await asyncio.to_thread(stats_manager.get_media_play_stats, all_video_paths, username=username)
            if stats_manager
            else {}
        )

        def _apply_stats(video: dict):
            stats = None
            mid = video.get('media_id')
            if isinstance(mid, str) and mid:
                stats = play_stats_by_media_id.get(mid)
            if stats is None and isinstance(video.get('path'), str):
                stats = play_stats_by_path.get(video.get('path'))
            video['playcount'] = stats.get('playcount', 0) if stats else 0
            video['last_played'] = stats.get('last_played') if stats else None

        for s in series:
            if not isinstance(s, dict):
                continue
            for v in (s.get('videos') or []):
                if isinstance(v, dict):
                    _apply_stats(v)
            for season in (s.get('seasons') or []):
                if not isinstance(season, dict):
                    continue
                for v in (season.get('videos') or []):
                    if isinstance(v, dict):
                        _apply_stats(v)
    except Exception:
        pass

    # Add a promotion score for ranking/recommendations (matching /videos endpoint).
    try:
        logger.info("Calculating promotion scores for series videos for library_id=%s", library_id)
        for s in series:
            if not isinstance(s, dict):
                continue
            for v in (s.get('videos') or []):
                if not isinstance(v, dict):
                    continue
                file_path = v.get('path') or v.get('name') or ''
                try:
                    v['promotion_score'] = calculate_promotion_score(
                        file_path=file_path,
                        playcount=v.get('playcount'),
                        last_played=v.get('last_played'),
                        user_rating=v.get('user_rating'),
                    )
                except Exception:
                    v['promotion_score'] = 0.0
            for season in (s.get('seasons') or []):
                if not isinstance(season, dict):
                    continue
                for v in (season.get('videos') or []):
                    if not isinstance(v, dict):
                        continue
                    file_path = v.get('path') or v.get('name') or ''
                    try:
                        v['promotion_score'] = calculate_promotion_score(
                            file_path=file_path,
                            playcount=v.get('playcount'),
                            last_played=v.get('last_played'),
                            user_rating=v.get('user_rating'),
                        )
                    except Exception:
                        v['promotion_score'] = 0.0
    except Exception:
        # Promotion scores are optional; avoid breaking the series listing.
        pass

    return jsonify(series)


@app.route('/api/video/metadata/user', methods=['POST'])
@require_auth(user_manager)
async def update_video_user_metadata():
    """Update user-editable metadata for a video.

    Supports:
    - `user_rating` (0–10)
    - `tags` (string list)
    - `start_time_in_ms` / `end_time_in_ms` (custom trim points in milliseconds)

    Persists to the file metadata store (prefer .nfo when present) and updates the cached DB row.
    """
    data = request.json or {}
    media_id = data.get('media_id')
    if not isinstance(media_id, str) or not media_id.strip():
        return jsonify({'error': 'media_id is required'}), 400
    media_id = media_id.strip()

    user_rating = data.get('user_rating', None) if 'user_rating' in data else None
    tags = data.get('tags', None) if 'tags' in data else None
    start_time_in_ms = data.get('start_time_in_ms', None) if 'start_time_in_ms' in data else None
    end_time_in_ms = data.get('end_time_in_ms', None) if 'end_time_in_ms' in data else None

    # Resolve file path
    file_path = await asyncio.to_thread(db.get_video_file_path_by_media_id, media_id)
    if not file_path:
        return jsonify({'error': 'Video not found'}), 404

    # Validate custom times when explicitly provided.
    def _coerce_int_ms_field(value):
        if value is None or value == '':
            return None
        if isinstance(value, bool):
            return None
        try:
            # Accept floats/strings but store as int milliseconds.
            as_int = int(float(value))
        except Exception:
            return 'invalid'
        if as_int < 0:
            return 'invalid'
        return as_int

    if 'start_time_in_ms' in data:
        start_time_in_ms = _coerce_int_ms_field(start_time_in_ms)
        if start_time_in_ms == 'invalid':
            return jsonify({'error': 'start_time_in_ms must be a non-negative integer milliseconds value'}), 400

    if 'end_time_in_ms' in data:
        end_time_in_ms = _coerce_int_ms_field(end_time_in_ms)
        if end_time_in_ms == 'invalid':
            return jsonify({'error': 'end_time_in_ms must be a non-negative integer milliseconds value'}), 400

    if (
        'start_time_in_ms' in data
        and 'end_time_in_ms' in data
        and start_time_in_ms is not None
        and end_time_in_ms is not None
        and int(start_time_in_ms) >= int(end_time_in_ms)
    ):
        return jsonify({'error': 'start_time_in_ms must be less than end_time_in_ms'}), 400

    # If caller omitted one of the fields, preserve existing DB values.
    existing = None
    if (
        tags is None
        or ('user_rating' not in data)
        or ('start_time_in_ms' not in data)
        or ('end_time_in_ms' not in data)
    ):
        try:
            existing = await asyncio.to_thread(db.get_video_user_metadata_by_media_id, media_id)
        except Exception:
            existing = None

    if tags is None:
        if not isinstance(existing, dict):
            return jsonify({'error': 'Failed to resolve existing tags'}), 500
        tags = existing.get('tags', [])

    if 'user_rating' not in data:
        if not isinstance(existing, dict):
            return jsonify({'error': 'Failed to resolve existing rating'}), 500
        user_rating = existing.get('user_rating', None)

    if 'start_time_in_ms' not in data:
        if not isinstance(existing, dict):
            return jsonify({'error': 'Failed to resolve existing start_time_in_ms'}), 500
        start_time_in_ms = existing.get('start_time_in_ms', None)

    if 'end_time_in_ms' not in data:
        if not isinstance(existing, dict):
            return jsonify({'error': 'Failed to resolve existing end_time_in_ms'}), 500
        end_time_in_ms = existing.get('end_time_in_ms', None)

    # Persist to file metadata store
    nfo_path = None
    try:
        nfo_path = await asyncio.to_thread(find_nfo_file, file_path)
    except Exception:
        nfo_path = None

    file_ok = False
    if nfo_path:
        file_ok = await asyncio.to_thread(update_nfo_user_metadata,
            nfo_path,
            user_rating=user_rating,
            tags=tags,
            start_time_in_ms=start_time_in_ms,
            end_time_in_ms=end_time_in_ms,
        )
        if not file_ok:
            return jsonify({'error': 'Failed to update .nfo metadata'}), 500
    else:
        # Fallback to MP4/M4V embedded tags
        file_ok = await asyncio.to_thread(update_mp4_user_metadata,
            file_path,
            user_rating=user_rating,
            tags=tags,
            start_time_in_ms=start_time_in_ms,
            end_time_in_ms=end_time_in_ms,
        )
        if not file_ok:
            return jsonify({'error': 'No writable metadata store for this file (no .nfo, non-MP4)'}), 400

    # Update cache DB
    updated = await asyncio.to_thread(db.update_video_user_metadata_by_media_id,
        media_id,
        user_rating=user_rating,
        tags=tags,
        start_time_in_ms=start_time_in_ms,
        end_time_in_ms=end_time_in_ms,
    )
    if not updated:
        return jsonify({'error': 'Failed to update cached metadata'}), 500

    return jsonify(
        {
            'media_id': media_id,
            'user_rating': user_rating,
            'tags': tags,
            'start_time_in_ms': start_time_in_ms,
            'end_time_in_ms': end_time_in_ms,
        }
    )

# Video Playlist Management
@app.route('/api/video/playlists', methods=['GET'])
async def get_video_playlists():
    """Get all configured video playlist folders"""
    config = await asyncio.to_thread(load_config)
    return jsonify(config.get('video_playlists', []))

@app.route('/api/video/playlists', methods=['POST'])
@require_admin(user_manager)
async def add_video_playlist_folder():
    """Add a new video playlist folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    
    if 'video_playlists' not in config:
        config['video_playlists'] = []
    
    existing_ids = [f['id'] for f in config['video_playlists']]
    new_id = max(existing_ids) + 1 if existing_ids else 1
    
    playlist_folder = {
        'id': new_id,
        'name': data.get('name'),
        'path': data.get('path'),
        'type': data.get('type', 'playlist')
    }
    
    config['video_playlists'].append(playlist_folder)
    await asyncio.to_thread(save_config, config)
    
    return jsonify(playlist_folder), 201

@app.route('/api/video/playlists/<int:folder_id>', methods=['PUT'])
@require_admin(user_manager)
async def update_video_playlist_folder(folder_id):
    """Update a video playlist folder"""
    data = request.json
    config = await asyncio.to_thread(load_config)
    folders = config.get('video_playlists', [])
    
    for folder in folders:
        if folder['id'] == folder_id:
            folder['name'] = data.get('name', folder['name'])
            config['video_playlists'] = folders
            await asyncio.to_thread(save_config, config)
            return jsonify(folder)
    
    return jsonify({'error': 'Video playlist folder not found'}), 404

@app.route('/api/video/playlists/<int:folder_id>', methods=['DELETE'])
@require_admin(user_manager)
async def delete_video_playlist_folder(folder_id):
    """Delete a video playlist folder"""
    config = await asyncio.to_thread(load_config)
    folders = config.get('video_playlists', [])
    config['video_playlists'] = [f for f in folders if f['id'] != folder_id]
    await asyncio.to_thread(save_config, config)
    return '', 204

@app.route('/api/video/playlists/<int:folder_id>/files', methods=['GET'])
async def get_video_playlist_files(folder_id):
    """Get all playlists in a folder"""
    config = await asyncio.to_thread(load_config)
    folders = config.get('video_playlists', [])
    folder = next((f for f in folders if f['id'] == folder_id), None)
    
    if not folder:
        return jsonify({'error': 'Video playlist folder not found'}), 404
    
    playlists = await asyncio.to_thread(library_manager.get_playlists, folder['path'])
    return jsonify(playlists)

@app.route('/api/video/playlists-folder', methods=['GET'])
async def get_video_playlists_folder():
    """Get the configured video playlist folder path"""
    config = await asyncio.to_thread(load_config)
    return jsonify({'path': config.get('video_playlist_folder_path', '')})

@app.route('/api/video/playlists-folder', methods=['PUT'])
@require_admin(user_manager)
async def set_video_playlists_folder():
    """Set the video playlist folder path"""
    data = request.json
    path = data.get('path')
    
    if not path:
        return jsonify({'error': 'path is required'}), 400
    
    config = await asyncio.to_thread(load_config)
    config['video_playlist_folder_path'] = path
    await asyncio.to_thread(save_config, config)
    
    return jsonify({'path': path})


@app.route('/api/video/playlists-folder/files', methods=['GET'])
@require_auth(user_manager)
async def get_video_playlists_folder_files():
    """List playlist files in the configured video playlist folder.

    This is intentionally *not* a generic filesystem browser; it only returns
    playlists found under the configured `video_playlist_folder_path`.
    """
    config = await asyncio.to_thread(load_config)
    playlist_folder = config.get('video_playlist_folder_path')
    if not playlist_folder:
        return jsonify({'error': 'Video playlist folder not configured'}), 400

    playlists = await asyncio.to_thread(library_manager.get_playlists, playlist_folder)
    return jsonify(playlists)

@app.route('/api/video/playlists/create', methods=['POST'])
@require_auth(user_manager)
async def create_video_playlist():
    """Create a new M3U playlist from selected videos"""
    data = request.json
    
    playlist_name = data.get('playlist_name')
    media_ids = data.get('media_ids', [])
    
    if not playlist_name:
        return jsonify({'error': 'playlist_name is required'}), 400

    # Prevent path traversal / nested paths. Playlist name is a display name.
    if any(sep in playlist_name for sep in ['/', '\\']):
        return jsonify({'error': 'Invalid playlist_name'}), 400

    # Allow users to include the extension; normalize to a base name.
    if playlist_name.lower().endswith('.m3u'):
        playlist_name = playlist_name[:-4]
    elif playlist_name.lower().endswith('.m3u8'):
        playlist_name = playlist_name[:-5]
    
    if not media_ids or not isinstance(media_ids, list):
        return jsonify({'error': 'media_ids list cannot be empty'}), 400
    
    config = await asyncio.to_thread(load_config)
    playlist_folder = config.get('video_playlist_folder_path')
    
    if not playlist_folder:
        return jsonify({'error': 'Video playlist folder not configured'}), 400
    
    playlist_filename = f"{playlist_name}.m3u"
    playlist_path = os.path.join(playlist_folder, playlist_filename)
    
    if await asyncio.to_thread(os.path.exists, playlist_path):
        return jsonify({'error': 'Playlist already exists'}), 400

    # Resolve media_ids to paths/titles using the cached video DB.
    info_by_id = db.get_videos_by_media_ids(media_ids)
    missing = [mid for mid in media_ids if isinstance(mid, str) and mid and mid not in info_by_id]
    if missing:
        return jsonify({'error': 'One or more media_ids were not found', 'missing_media_ids': missing}), 404

    videos = []
    for mid in media_ids:
        info = info_by_id.get(mid)
        if not info:
            continue
        videos.append({
            'path': info.get('path'),
            'title': info.get('title') or os.path.splitext(info.get('name') or '')[0] or mid,
            'media_id': mid,
        })

    success = await asyncio.to_thread(video_manager.create_playlist, playlist_path, videos, base_path=playlist_folder)
    
    if success:
        return jsonify({'message': 'Playlist created successfully', 'path': playlist_path})
    else:
        return jsonify({'error': 'Failed to create playlist'}), 500

@app.route('/api/video/playlists/<playlist_name>/add-video', methods=['POST'])
@require_auth(user_manager)
async def add_video_to_playlist(playlist_name):
    """Add a video to an existing playlist"""
    data = request.json
    media_id, err = _require_media_id(data.get('media_id'))
    if err:
        return err
    
    config = await asyncio.to_thread(load_config)
    playlist_folder = config.get('video_playlist_folder_path')
    
    if not playlist_folder:
        return jsonify({'error': 'Video playlist folder not configured'}), 400
    
    # Normalize and validate playlist name.
    if not playlist_name or any(sep in playlist_name for sep in ['/', '\\']):
        return jsonify({'error': 'Invalid playlist name'}), 400

    # Accept either a stem (e.g. "My List") or a filename ("My List.m3u").
    candidate_paths = []
    lower = playlist_name.lower()
    if lower.endswith('.m3u') or lower.endswith('.m3u8'):
        candidate_paths.append(os.path.join(playlist_folder, playlist_name))
    else:
        candidate_paths.append(os.path.join(playlist_folder, f"{playlist_name}.m3u"))
        candidate_paths.append(os.path.join(playlist_folder, f"{playlist_name}.m3u8"))

    playlist_path = next((p for p in candidate_paths if await asyncio.to_thread(os.path.exists, p)), None)
    if not playlist_path:
        return jsonify({'error': 'Playlist not found'}), 404

    # Extra safety: ensure the resolved path stays within the configured folder.
    folder_abs = os.path.abspath(playlist_folder)
    playlist_abs = os.path.abspath(playlist_path)
    if not (playlist_abs == folder_abs or playlist_abs.startswith(folder_abs + os.sep)):
        return jsonify({'error': 'Invalid playlist path'}), 400
    
    try:
        info = db.get_videos_by_media_ids([media_id]).get(media_id)
        if not info or not info.get('path'):
            return jsonify({'error': 'media_id not found'}), 404

        # Append video to playlist
        with open(playlist_path, 'a', encoding='utf-8') as f:
            title = info.get('title') or os.path.splitext(info.get('name') or '')[0] or media_id
            f.write(f'#EXTINF:-1,{title}\n')
            f.write(f"{info.get('path')}\n")
        
        return jsonify({'message': 'Video added to playlist successfully'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# Video Playback Control APIs
@app.route('/api/video/playback/play', methods=['POST'])
async def video_play():
    """Start or resume video playback"""
    data = request.json
    
    # Get current user from session (if available)
    _apply_video_playback_user_context_from_session()
    
    playlist_path = data.get('playlist_path')
    track_index = data.get('track_index', 0)
    
    if playlist_path:
        success = await asyncio.to_thread(video_playback_controller.load_playlist, playlist_path, track_index)
        if not success:
            return jsonify({'error': 'Failed to load playlist'}), 400
    
    await asyncio.to_thread(video_playback_controller.play)
    return jsonify({'status': 'playing'})

@app.route('/api/video/playback/pause', methods=['POST'])
async def video_pause():
    """Pause video playback"""
    await asyncio.to_thread(video_playback_controller.pause)
    return jsonify({'status': 'paused'})

@app.route('/api/video/playback/stop', methods=['POST'])
async def video_stop():
    """Stop video playback"""
    await asyncio.to_thread(video_playback_controller.stop_and_clear_playlist)
    return jsonify({'status': 'stopped'})

@app.route('/api/video/playback/next', methods=['POST'])
async def video_next():
    """Skip to next video"""
    await asyncio.to_thread(video_playback_controller.next_track)
    return jsonify({'status': 'ok'})

@app.route('/api/video/playback/previous', methods=['POST'])
async def video_previous():
    """Skip to previous video"""
    await asyncio.to_thread(video_playback_controller.previous_track)
    return jsonify({'status': 'ok'})

@app.route('/api/video/playback/volume', methods=['POST'])
async def video_volume():
    """Set video volume"""
    data = request.json
    volume = data.get('volume', 50)
    await asyncio.to_thread(video_playback_controller.set_volume, volume)
    return jsonify({'volume': volume})

@app.route('/api/video/playback/shuffle', methods=['POST'])
async def video_shuffle():
    """Toggle shuffle mode"""
    data = request.json
    enabled = data.get('enabled', False)
    await asyncio.to_thread(video_playback_controller.set_shuffle, enabled)
    return jsonify({'shuffle': enabled})

@app.route('/api/video/playback/repeat', methods=['POST'])
async def video_repeat():
    """Set repeat mode"""
    data = request.json
    mode = data.get('mode', 'none')
    await asyncio.to_thread(video_playback_controller.set_repeat_mode, mode)
    return jsonify({'repeat_mode': mode})


@app.route('/api/video/playback/audio-track', methods=['POST'])
async def video_audio_track():
    """Select active audio track (MPV aid)"""
    data = request.get_json(silent=True) or {}
    track_id = data.get('track_id')
    if track_id is None:
        return jsonify({'error': 'track_id is required'}), 400

    if not await asyncio.to_thread(video_playback_controller.set_audio_track, track_id):
        return jsonify({'error': 'Invalid track_id'}), 400

    return jsonify({'success': True, 'track_id': int(track_id)})


@app.route('/api/video/playback/subtitle-track', methods=['POST'])
async def video_subtitle_track():
    """Select active subtitle track (MPV sid), or disable with -1"""
    data = request.get_json(silent=True) or {}
    track_id = data.get('track_id')
    if track_id is None:
        return jsonify({'error': 'track_id is required'}), 400

    if not await asyncio.to_thread(video_playback_controller.set_subtitle_track, track_id):
        return jsonify({'error': 'Invalid track_id'}), 400

    return jsonify({'success': True, 'track_id': int(track_id)})


@app.route('/api/video/playback/save-default-channels', methods=['POST'])
@require_auth(user_manager)
async def video_save_default_channels():
    """Persist current audio/subtitle selection as defaults for this user.

    Saves up to three scopes (when resolvable):
      - video: current track media_id
      - season: season_id derived from media_id
      - series: series_id derived from media_id
    """
    user = getattr(request, 'current_user', None) or {}
    user_id = user.get('id')
    if not isinstance(user_id, int):
        return jsonify({'error': 'Invalid user'}), 400

    status = await asyncio.to_thread(video_playback_controller.get_status) or {}
    current_track = status.get('current_track') or {}
    media_id = current_track.get('media_id')
    if not isinstance(media_id, str) or not media_id.strip():
        return jsonify({'error': 'No active video to save preferences for'}), 400

    audio_id = status.get('current_audio_track_id')
    subtitle_id = status.get('current_subtitle_track_id')

    if not isinstance(audio_id, int) or audio_id < 0:
        return jsonify({'error': 'No valid current audio track'}), 400

    subtitle_value = None
    if isinstance(subtitle_id, int) and subtitle_id >= 0:
        subtitle_value = int(subtitle_id)
    elif isinstance(subtitle_id, int) and subtitle_id < 0:
        subtitle_value = None

    # Always save video scope.
    db.upsert_prefered_channel(user_id=user_id, scope_type='video', scope_key=media_id, channel=int(audio_id))
    db.upsert_prefered_subtitle(user_id=user_id, scope_type='video', scope_key=media_id, subtitle=subtitle_value)

    series_id, season_id = db.get_video_series_season_ids_by_media_id(media_id)

    if isinstance(season_id, int):
        db.upsert_prefered_channel(user_id=user_id, scope_type='season', scope_key=str(season_id), channel=int(audio_id))
        db.upsert_prefered_subtitle(user_id=user_id, scope_type='season', scope_key=str(season_id), subtitle=subtitle_value)

    if isinstance(series_id, int):
        db.upsert_prefered_channel(user_id=user_id, scope_type='series', scope_key=str(series_id), channel=int(audio_id))
        db.upsert_prefered_subtitle(user_id=user_id, scope_type='series', scope_key=str(series_id), subtitle=subtitle_value)

    # Ensure controller reflects user context for subsequent auto-select.
    video_playback_controller.current_user_id = user_id
    video_playback_controller.current_username = user.get('username')

    return jsonify(
        {
            'success': True,
            'media_id': media_id,
            'saved': {
                'audio_track_id': int(audio_id),
                'subtitle_track_id': int(subtitle_id) if isinstance(subtitle_id, int) else None,
            },
            'scopes_saved': {
                'video': True,
                'season': bool(isinstance(season_id, int)),
                'series': bool(isinstance(series_id, int)),
            },
        }
    )

@app.route('/api/video/playback/seek', methods=['POST'])
async def video_seek():
    """Seek to position in video"""
    data = request.json
    position = data.get('position', 0)
    await asyncio.to_thread(video_playback_controller.seek, position)
    return jsonify({'position': position})

@app.route('/api/video/playback/status', methods=['GET'])
async def video_status():
    """Get video playback status"""
    return jsonify(await asyncio.to_thread(video_playback_controller.get_status))

@app.route('/api/video/playback/events')
def video_status_stream():
    """SSE endpoint for real-time video playback status updates"""
    def generate():
        # Create queue for this client
        client_queue = queue.Queue(maxsize=10)
        with queues_lock:
            video_status_queues.append(client_queue)
        
        try:
            # Send initial status immediately
            status = video_playback_controller.get_status()
            yield f"data: {json.dumps(status)}\n\n"
            
            # Stream updates as they arrive
            while True:
                try:
                    # Wait up to 30 seconds for status update
                    status = client_queue.get(timeout=30)
                    yield f"data: {json.dumps(status)}\n\n"
                except queue.Empty:
                    # Send keepalive comment to prevent timeout
                    yield ": keepalive\n\n"
        finally:
            # Cleanup when client disconnects
            with queues_lock:
                if client_queue in video_status_queues:
                    video_status_queues.remove(client_queue)
    
    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',  # Disable nginx buffering if behind proxy
            'Connection': 'keep-alive',
        }
    )

@app.route('/api/video/playback/tracks', methods=['GET'])
async def video_tracks():
    """Get current video playlist"""
    return jsonify(await asyncio.to_thread(video_playback_controller.get_playlist))

@app.route('/api/video/playback/tracks/<int:track_index>/times', methods=['PUT'])
async def update_video_track_times(track_index):
    """Update custom start/end times for a video"""
    data = request.json
    start_time = data.get('start_time')
    end_time = data.get('end_time')
    
    success = video_playback_controller.update_track_times(track_index, start_time, end_time)
    
    if success:
        return jsonify({'status': 'ok'})
    else:
        return jsonify({'error': 'Invalid track index'}), 400

@app.route('/api/video/playback/add-videos', methods=['POST'])
async def add_video_tracks():
    """Add videos to current playback playlist"""
    _apply_video_playback_user_context_from_session()
    data = request.json
    media_ids = data.get('media_ids', [])

    if not media_ids or not isinstance(media_ids, list):
        return jsonify({'error': 'media_ids is required'}), 400

    info_by_id = db.get_videos_by_media_ids(media_ids)
    missing = [mid for mid in media_ids if isinstance(mid, str) and mid and mid not in info_by_id]
    if missing:
        return jsonify({'error': 'One or more media_ids were not found', 'missing_media_ids': missing}), 404

    video_paths = [info_by_id[mid]['path'] for mid in media_ids if mid in info_by_id and info_by_id[mid].get('path')]
    if not video_paths:
        return jsonify({'error': 'No valid videos resolved from media_ids'}), 400

    video_playback_controller.add_tracks(video_paths)
    
    return jsonify({
        'message': f'Added {len(video_paths)} video(s) to playlist',
        'playlist_length': len(video_playback_controller.get_playlist())
    })


@app.route('/api/video/playback/play-video', methods=['POST'])
async def play_single_video():
    """Replace the current playlist with a single video and start playback.

    Expects JSON: { "media_id": "<sha256>" }
    """
    data = request.get_json(silent=True) or {}
    _apply_video_playback_user_context_from_session()
    media_id, err = _require_media_id(data.get('media_id'))
    if err:
        return err

    video_path = await asyncio.to_thread(_resolve_video_path_from_media_id, media_id)
    if not video_path:
        return jsonify({'error': 'media_id not found'}), 404

    if not await asyncio.to_thread(video_playback_controller.play_single_video, video_path):
        return jsonify({'error': 'Video not found or failed to start playback'}), 404

    return jsonify({'status': 'playing'})

@app.route('/api/video/stream/by-id/<string:media_id>')
async def stream_video_by_id(media_id):
    """Stream a video file by media_id."""
    media_id, err = _require_media_id(media_id)
    if err:
        return err

    video_path = await asyncio.to_thread(_resolve_video_path_from_media_id, media_id)
    if not video_path or not await asyncio.to_thread(os.path.exists, video_path):
        return jsonify({'error': 'Video not found'}), 404

    directory = os.path.dirname(video_path)
    filename = os.path.basename(video_path)
    return send_from_directory(directory, filename)


@app.route('/api/video/stream/<path:video_path>')
async def stream_video(video_path):
    """Legacy route; now only accepts media_id (not file paths)."""
    # Reject path-like values explicitly.
    if any(sep in video_path for sep in ('/', '\\', ':')):
        return jsonify({'error': 'This endpoint no longer accepts file paths. Use /api/video/stream/by-id/<media_id>.'}), 400
    return await stream_video_by_id(video_path)

@app.route('/api/video/thumbnail/<path:video_path>')
async def get_video_thumbnail(video_path):
    """Legacy route; now only accepts media_id (not file paths)."""
    if any(sep in video_path for sep in ('/', '\\', ':')):
        return jsonify({'error': 'This endpoint no longer accepts file paths. Use /api/video/thumbnail/by-id/<media_id>.'}), 400

    media_id, err = _require_media_id(video_path)
    if err:
        return err

    thumbnail_data, mime_type = db.get_video_thumbnail_by_media_id(media_id)
    
    if thumbnail_data is None:
        return jsonify({'error': 'Thumbnail not found'}), 404
    
    # Return the image data
    return send_file(
        BytesIO(thumbnail_data),
        mimetype=mime_type or 'image/jpeg',
        as_attachment=False
    )


@app.route('/api/video/thumbnail', methods=['POST'])
@require_auth(user_manager)
async def get_video_thumbnail_from_body():
    """Get thumbnail for a video by media_id.

    Expects JSON: { "media_id": "<sha256>" }
    Returns: image bytes with an image/* mimetype.
    """
    data = request.get_json(silent=True) or {}
    media_id, err = _require_media_id(data.get('media_id'))
    if err:
        return err

    thumbnail_data, mime_type = db.get_video_thumbnail_by_media_id(media_id)

    if thumbnail_data is None:
        return jsonify({'error': 'Thumbnail not found'}), 404

    return send_file(
        BytesIO(thumbnail_data),
        mimetype=mime_type or 'image/jpeg',
        as_attachment=False
    )


@app.route('/api/video/thumbnail/by-id/<string:media_id>', methods=['GET'])
@require_auth(user_manager)
async def get_video_thumbnail_by_id(media_id: str):
    """Get thumbnail for a video file by its stable cache identifier."""
    thumbnail_data, mime_type = await asyncio.to_thread(db.get_video_thumbnail_by_media_id, media_id)

    if thumbnail_data is None:
        return jsonify({'error': 'Thumbnail not found'}), 404

    return send_file(
        BytesIO(thumbnail_data),
        mimetype=mime_type or 'image/jpeg',
        as_attachment=False
    )


@app.route('/api/video/thumbnail/by-art-id/<string:art_id>', methods=['GET'])
@require_auth(user_manager)
async def get_video_artwork_thumbnail_by_id(art_id: str):
    """Get thumbnail for a Series/Season poster by its stable art_id."""
    thumbnail_data, mime_type = await asyncio.to_thread(db.get_video_artwork_thumbnail, art_id)

    if thumbnail_data is None:
        return jsonify({'error': 'Thumbnail not found'}), 404

    return send_file(
        BytesIO(thumbnail_data),
        mimetype=mime_type or 'image/jpeg',
        as_attachment=False
    )


# Clip Management APIs
@app.route('/api/video/clips/create', methods=['POST'])
@require_auth(user_manager)
async def create_clip():
    """Create a 60-second clip from the current playback position"""
    _apply_video_playback_user_context_from_session()
    
    data = request.json or {}
    
    # Get current playback status
    status = video_playback_controller.get_status()
    
    # Add detailed logging for debugging
    logger.info(f"Clip creation request - Status: {status is not None}")
    if status:
        logger.info(f"Status keys: {list(status.keys())}")
        logger.info(f"Current track: {status.get('current_track')}")
        logger.info(f"Is playing: {status.get('is_playing')}")
    
    if not status:
        logger.error("Clip creation failed: status is None")
        return jsonify({'error': 'Playback status unavailable'}), 400
    
    if not status.get('current_track'):
        logger.error("Clip creation failed: current_track is None")
        return jsonify({'error': 'No video currently playing'}), 400
    
    current_track = status['current_track']
    current_position = status.get('current_position', 0)
    
    logger.info(f"Current track keys: {list(current_track.keys())}")
    logger.info(f"Current position: {current_position}")
    
    # Get source video info
    source_media_id = current_track.get('media_id')
    source_file_path = current_track.get('path') or current_track.get('file_path')
    
    logger.info(f"Source media_id: {source_media_id}")
    logger.info(f"Source file_path: {source_file_path}")
    
    if not source_file_path:
        logger.error("Clip creation failed: source_file_path is None")
        return jsonify({'error': 'Video file path not available'}), 400
    
    if not os.path.exists(source_file_path):
        logger.error(f"Clip creation failed: file does not exist: {source_file_path}")
        return jsonify({'error': 'Source video file not found on disk'}), 404
    
    # Get series name if part of series
    source_series_name = None
    if source_media_id:
        video_info = await asyncio.to_thread(db.get_video_by_media_id, source_media_id)
        series_id, season_id = await asyncio.to_thread(db.get_video_series_season_ids_by_media_id, source_media_id)
        if series_id:
            series_info = await asyncio.to_thread(db.get_series_by_id, series_id)
            source_series_name = series_info.get('title')
    
    # Get current audio and subtitle track IDs
    audio_track_id = status.get('current_audio_track_id')
    audio_tracks = status.get('audio_tracks', [])
    audio_track_index = None
    for idx, track in enumerate(audio_tracks):
        if track.get('id') == audio_track_id:
            audio_track_index = idx
            break

    subtitle_track_id = status.get('current_subtitle_track_id')
    subtitle_tracks = status.get('subtitle_tracks', [])
    subtitle_track_index = None
    for idx, track in enumerate(subtitle_tracks):
        if track.get('id') == subtitle_track_id:
            subtitle_track_index = idx
            break

    
    # Get user ID
    user_id = video_playback_controller.current_user_id
    
    logger.info(f"Creating clip from {source_file_path} at position {current_position}")
    
    # Create clip asynchronously
    clip_info = await asyncio.to_thread(
        clip_manager.create_clip,
        source_file_path,
        current_position,
        60.0,  # 60 second duration
        source_media_id,
        source_series_name,
        user_id,
        audio_track_index,
        subtitle_track_index
    )
    
    if not clip_info:
        logger.error("Clip creation failed: clip_manager.create_clip returned None")
        return jsonify({'error': 'Failed to create clip'}), 500
    
    logger.info(f"Clip created successfully: {clip_info.get('clip_file_name')}")
    return jsonify(clip_info), 201


@app.route('/api/video/clips', methods=['GET'])
@require_auth(user_manager)
async def list_clips():
    """List all clips"""
    _apply_video_playback_user_context_from_session()
    
    # Get user_id from query param, or use current user
    user_id_param = request.args.get('user_id')
    
    if user_id_param:
        try:
            user_id = int(user_id_param)
        except ValueError:
            return jsonify({'error': 'Invalid user_id'}), 400
    else:
        user_id = video_playback_controller.current_user_id
    
    clips = await asyncio.to_thread(clip_manager.list_clips, user_id)
    
    return jsonify({'clips': clips}), 200


@app.route('/api/video/clips/<string:clip_media_id>', methods=['GET'])
@require_auth(user_manager)
async def get_clip(clip_media_id: str):
    """Get clip metadata by media ID"""
    clip = await asyncio.to_thread(clip_manager.get_clip, clip_media_id)
    
    if not clip:
        return jsonify({'error': 'Clip not found'}), 404
    
    return jsonify(clip), 200


@app.route('/api/video/clips/<string:clip_media_id>', methods=['DELETE'])
@require_auth(user_manager)
async def delete_clip(clip_media_id: str):
    """Delete a clip"""
    success = await asyncio.to_thread(clip_manager.delete_clip, clip_media_id)
    
    if not success:
        return jsonify({'error': 'Failed to delete clip or clip not found'}), 404
    
    return jsonify({'success': True}), 200


@app.route('/api/video/clips/folder', methods=['GET'])
@require_auth(user_manager)
async def get_clips_folder():
    """Get clips folder path"""
    folder = await asyncio.to_thread(clip_manager.get_clips_folder)
    return jsonify({'folder': folder}), 200


@app.route('/api/video/clips/folder', methods=['PUT'])
@require_admin(user_manager)
async def set_clips_folder():
    """Set clips folder path"""
    data = request.json
    folder_path = data.get('folder')
    
    if not folder_path:
        return jsonify({'error': 'folder path is required'}), 400
    
    success = await asyncio.to_thread(clip_manager.set_clips_folder, folder_path)
    
    if not success:
        return jsonify({'error': 'Failed to set clips folder'}), 500
    
    return jsonify({'success': True, 'folder': folder_path}), 200


@app.route('/api/video/clips/stream/<string:clip_media_id>')
@require_auth(user_manager)
async def stream_clip(clip_media_id: str):
    """Stream a clip by media ID"""
    clip = await asyncio.to_thread(clip_manager.get_clip, clip_media_id)
    
    if not clip:
        return jsonify({'error': 'Clip not found'}), 404
    
    clip_path = clip.get('clip_file_path')
    
    if not clip_path or not os.path.exists(clip_path):
        return jsonify({'error': 'Clip file not found'}), 404
    
    # Stream the clip file
    return send_file(clip_path, mimetype='video/mp4')


def _normalize_media_path_from_url(video_path: str) -> str:
    """Normalize a media path coming from a Flask <path:...> URL segment.

    This backend historically prefixed '/' to rebuild absolute POSIX paths.
    On Windows, paths are typically drive-letter based (e.g. 'C:/...'), and
    prefixing '/' breaks os.path.exists(). This helper supports:
    - POSIX absolute paths without leading slash in the route (linux/mac)
    - Windows drive paths like 'C:/Users/...'
    - MSYS-style paths like 'C/Users/...'
    """
    candidate = video_path

    # Windows drive path already (C:/..., C:\...)
    if re.match(r'^[A-Za-z]:[\\/]', candidate):
        return os.path.normpath(candidate)

    # Only apply MSYS-style conversions on Windows.
    if os.name == 'nt':
        # MSYS-style drive path (C/Users/...) -> C:/Users/...
        m = re.match(r'^([A-Za-z])/(.+)$', candidate)
        if m:
            return os.path.normpath(f"{m.group(1).upper()}:/{m.group(2)}")

        # MSYS-style absolute drive path (/C/Users/...) -> C:/Users/...
        m2 = re.match(r'^/([A-Za-z])/(.+)$', candidate)
        if m2:
            return os.path.normpath(f"{m2.group(1).upper()}:/{m2.group(2)}")

    # POSIX absolute path segments lose the leading '/', add it back.
    if not candidate.startswith('/'):
        candidate = '/' + candidate

    return os.path.normpath(candidate)

# Browse filesystem
@app.route('/api/browse', methods=['POST'])
@require_admin(user_manager)
async def browse_path():
    """Browse filesystem path"""
    data = request.json
    path = data.get('path', '/')
    
    try:
        path_obj = Path(path)
        if not path_obj.exists():
            return jsonify({'error': 'Path does not exist'}), 404
        
        items = []
        for item in path_obj.iterdir():
            if not item.name.startswith('.'):
                items.append({
                    'name': item.name,
                    'path': str(item),
                    'is_directory': item.is_dir(),
                    'is_playlist': item.suffix.lower() == '.m3u' if item.is_file() else False
                })
        
        items.sort(key=lambda x: (not x['is_directory'], x['name'].lower()))
        return jsonify({'items': items, 'current_path': str(path_obj)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# Health check endpoint
@app.route('/api/health')
async def health_check():
    """Health check endpoint to verify server is running and SSE status"""
    return jsonify({
        'status': 'ok',
        'sse_available': True,
        'audio_clients': len(audio_status_queues),
        'video_clients': len(video_status_queues)
    })

# Serve React frontend
@app.route('/')
async def serve_index():
    """Serve index.html for root path"""
    return send_from_directory(static_folder, 'index.html')

# Serve static assets (JS, CSS, images)
@app.route('/assets/<path:filename>')
async def serve_assets(filename):
    """Serve static assets"""
    return send_from_directory(os.path.join(static_folder, 'assets'), filename)

@app.route('/favicon.svg')
async def serve_favicon():
    """Serve favicon"""
    return send_from_directory(static_folder, 'favicon.svg')

@app.errorhandler(404)
async def handle_404(e):
    """Handle 404 errors by serving React app or returning JSON for API routes"""
    # Get the request path
    path = request.path
    
    # If it's an API route, return JSON 404
    if path.startswith('/api/'):
        return jsonify({'error': 'API endpoint not found'}), 404
    
    # For all other paths, serve the React app (for client-side routing)
    index_path = os.path.join(static_folder, 'index.html')
    if os.path.exists(index_path):
        return send_from_directory(static_folder, 'index.html')
    else:
        return jsonify({
            'error': 'Frontend not built',
            'message': 'Run "cd frontend && npm run build" to build the frontend'
        }), 404

@app.errorhandler(400)
async def handle_400(e):
    """Handle 400 Bad Request errors"""
    logger.warning(f"HTTP 400 Bad Request: {e}")
    return jsonify({
        'error': 'Bad Request',
        'message': 'Invalid request'
    }), 400

if __name__ == '__main__':
    # Development server configuration
    # WARNING: For production use, deploy with a WSGI server like Gunicorn
    # and disable debug mode. See docs/DEPLOYMENT.md for details.
    import os
    debug_mode = os.getenv('FLASK_DEBUG', 'False').lower() == 'true'
    host = os.getenv('FLASK_HOST', '0.0.0.0')
    port = int(os.getenv('FLASK_PORT', '5000'))
    
    logger.info(f"Starting Media Player server with SSE support on {host}:{port}")
    logger.info(f"Audio SSE endpoint: /api/audio/playback/events")
    logger.info(f"Video SSE endpoint: /api/video/playback/events")
    app.run(host=host, port=port, debug=debug_mode, threaded=True)
