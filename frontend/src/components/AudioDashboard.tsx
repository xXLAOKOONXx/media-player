import { useEffect, useState } from 'react';
import './AudioDashboard.css';

type ModuleType = 'playback' | 'volume' | 'playlist' | 'effect' | 'track';
type Module = { id: string; type: ModuleType; label: string; value?: string };
type Folder = { id: number; name: string };
type Item = { name: string; path: string; media_id?: string; title?: string; artist?: string };

const types: Record<ModuleType, string> = {
  playback: 'Play / Pause',
  volume: 'Volume',
  playlist: 'Playlist',
  effect: 'Sound effect',
  track: 'Play track next',
};

const defaultModules: Module[] = [
  { id: 'playback', type: 'playback', label: types.playback },
  { id: 'volume', type: 'volume', label: types.volume },
];

function parseModules(value: unknown): Module[] | null {
  if (!Array.isArray(value)) return null;
  return value.filter((module): module is Module =>
    module && typeof module.id === 'string' && typeof module.label === 'string' &&
    Object.hasOwn(types, module.type) &&
    (module.value === undefined || typeof module.value === 'string'));
}

function AudioDashboard({ userId, status }: { userId: number; status: { volume?: number; is_playing?: boolean; is_paused?: boolean } | null }) {
  const storageKey = `audio.dashboard.${userId}`;
  const [modules, setModules] = useState<Module[]>(defaultModules);
  const [dashboardLoaded, setDashboardLoaded] = useState(false);
  const [editing, setEditing] = useState(false);
  const [type, setType] = useState<ModuleType>('playback');
  const [folders, setFolders] = useState<Folder[]>([]);
  const [folder, setFolder] = useState('');
  const [items, setItems] = useState<Item[]>([]);
  const [selected, setSelected] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [volume, setVolume] = useState<number>(status?.volume ?? 50);

  useEffect(() => {
    let active = true;
    const loadDashboard = async () => {
      try {
        const response = await fetch('/api/user/audio-dashboard', { credentials: 'include' });
        if (!response.ok) throw new Error();
        const data = await response.json();
        const saved = parseModules(data.modules);
        if (saved) {
          if (active) setModules(saved);
          return;
        }

        try {
          const legacy = localStorage.getItem(storageKey);
          const migrated = legacy === null ? null : parseModules(JSON.parse(legacy));
          if (migrated && active) {
            setModules(migrated);
            const saveResponse = await fetch('/api/user/audio-dashboard', {
              method: 'PUT',
              credentials: 'include',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ modules: migrated }),
            });
            if (!saveResponse.ok) throw new Error();
          }
        } catch {
          if (active) setError('Could not migrate dashboard settings from this browser.');
        }
      } catch {
        if (active) setError('Could not load dashboard settings.');
      } finally {
        if (active) setDashboardLoaded(true);
      }
    };
    void loadDashboard();
    return () => { active = false; };
  }, [storageKey]);

  useEffect(() => {
    if (typeof status?.volume === 'number') setVolume(status.volume);
  }, [status?.volume]);

  useEffect(() => {
    if (!editing || type === 'playback' || type === 'volume') return;
    let active = true;
    const resource = type === 'playlist' ? 'playlists' : type === 'effect' ? 'soundeffects' : 'music';
    setLoading(true);
    fetch(`/api/audio/${resource}`)
      .then(res => { if (!res.ok) throw new Error(); return res.json(); })
      .then(data => { if (active) setFolders(data); })
      .catch(() => { if (active) setError('Could not load folders.'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [editing, type]);

  useEffect(() => {
    if (!editing || !folder || type === 'playback' || type === 'volume') return;
    let active = true;
    const resource = type === 'playlist' ? 'playlists' : type === 'effect' ? 'soundeffects' : 'music';
    const suffix = type === 'track' ? 'tracks' : 'files';
    setLoading(true);
    fetch(`/api/audio/${resource}/${folder}/${suffix}`)
      .then(res => { if (!res.ok) throw new Error(); return res.json(); })
      .then(data => { if (active) setItems(data); })
      .catch(() => { if (active) setError('Could not load items.'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [editing, type, folder]);

  const save = (next: Module[]) => {
    setModules(next);
    setError('');
    void fetch('/api/user/audio-dashboard', {
      method: 'PUT',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ modules: next }),
    }).then(response => {
      if (!response.ok) throw new Error();
    }).catch(() => setError('Could not save dashboard settings.'));
  };

  const post = async (path: string, body?: object) => {
    setError('');
    try {
      const response = await fetch(path, {
        method: 'POST',
        ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
      });
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.error || 'Request failed');
      }
    } catch (err) {
      setError(`Audio action failed: ${err instanceof Error ? err.message : 'Request failed'}`);
    }
  };

  const addModule = () => {
    const item = items.find(i => (type === 'track' ? i.media_id : i.path) === selected);
    if (type !== 'playback' && type !== 'volume' && !item) return;
    const label = item ? (type === 'track' ? [item.artist, item.title || item.name].filter(Boolean).join(' - ') : item.name) : types[type];
    save([...modules, { id: `${Date.now()}-${Math.random()}`, type, label, ...(item ? { value: selected } : {}) }]);
    setSelected('');
  };

  const move = (index: number, direction: number) => {
    const next = [...modules];
    const target = index + direction;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    save(next);
  };

  const run = (module: Module) => {
    if (module.type === 'playback') {
      const playing = status?.is_playing && !status?.is_paused;
      void post(`/api/audio/playback/${playing ? 'pause' : 'play'}`, playing ? undefined : {});
    } else if (module.type === 'playlist') {
      void post('/api/audio/playback/play', { playlist_path: module.value, track_index: 0 });
    } else if (module.type === 'effect') {
      void post('/api/audio/soundeffects/play', { sound_path: module.value });
    } else if (module.type === 'track') {
      void post('/api/audio/playback/insert-next', { media_id: module.value });
    }
  };

  return (
    <div className="audio-dashboard">
      <div className="dashboard-heading">
        <h2>Audio Dashboard</h2>
        <button className="btn btn-secondary" disabled={!dashboardLoaded} onClick={() => { setEditing(!editing); setLoading(false); setError(''); }}>
          {editing ? 'Done' : 'Configure'}
        </button>
      </div>
      {error && <p className="dashboard-error" role="alert">{error}</p>}
      {editing && (
        <div className="card dashboard-config">
          <h3>Add module</h3>
          <label>Module
            <select value={type} onChange={e => {
              setType(e.target.value as ModuleType); setFolder(''); setSelected(''); setFolders([]); setItems([]); setLoading(false); setError('');
            }}>
              {Object.entries(types).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
          </label>
          {type !== 'playback' && type !== 'volume' && (
            <>
              <label>Folder
                <select value={folder} onChange={e => { setFolder(e.target.value); setSelected(''); setItems([]); setLoading(false); setError(''); }}>
                  <option value="">Select a folder</option>
                  {folders.map(f => <option key={f.id} value={f.id}>{f.name}</option>)}
                </select>
              </label>
              <label>{types[type]}
                <select value={selected} onChange={e => setSelected(e.target.value)}>
                  <option value="">Select an item</option>
                  {items.filter(i => type !== 'track' || i.media_id).map(i => {
                    const value = type === 'track' ? i.media_id! : i.path;
                    return <option key={value} value={value}>{type === 'track' ? [i.artist, i.title || i.name].filter(Boolean).join(' - ') : i.name}</option>;
                  })}
                </select>
              </label>
            </>
          )}
          <button className="btn btn-primary" onClick={addModule} disabled={loading || (type !== 'playback' && type !== 'volume' && !selected)}>Add module</button>
          {loading && <span>Loading…</span>}
        </div>
      )}
      {modules.length === 0 && <p>No modules yet. Choose Configure to add some.</p>}
      <div className="dashboard-modules">
        {modules.map((module, index) => (
          <div className="card dashboard-module" key={module.id}>
            {editing && <div className="dashboard-module-actions">
              <button onClick={() => move(index, -1)} disabled={index === 0} title={`Move ${module.label} up`} aria-label={`Move ${module.label} up`}><span className="material-icons">arrow_upward</span></button>
              <button onClick={() => move(index, 1)} disabled={index === modules.length - 1} title={`Move ${module.label} down`} aria-label={`Move ${module.label} down`}><span className="material-icons">arrow_downward</span></button>
              <button onClick={() => save(modules.filter((_, i) => i !== index))} title={`Remove ${module.label}`} aria-label={`Remove ${module.label}`}><span className="material-icons">delete</span></button>
            </div>}
            {module.type === 'volume' ? (
              <label className="dashboard-volume">Volume: {volume}%
                <input type="range" min="0" max="100" value={volume} onChange={e => {
                  const value = Number(e.target.value); setVolume(value); void post('/api/audio/playback/volume', { volume: value });
                }} />
              </label>
            ) : (
              <button className="btn btn-primary dashboard-action" onClick={() => run(module)}>
                <span className="material-icons">{module.type === 'playback' ? (status?.is_playing && !status?.is_paused ? 'pause' : 'play_arrow') : module.type === 'playlist' ? 'queue_music' : module.type === 'effect' ? 'volume_up' : 'skip_next'}</span>
                {module.type === 'playback' ? (status?.is_playing && !status?.is_paused ? 'Pause' : 'Play') : module.label}
              </button>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

export default AudioDashboard;
