# Audio Dashboard Requirements

URL: `/audio/dashboard`

Source component: `frontend/src/components/AudioDashboard.tsx`

The Dashboard provides individually configurable audio modules. The initial dashboard contains Play / Pause and Volume. Choose **Configure** to add modules, move them up or down, or remove them; **Done** closes configuration. Module order and selections are saved on the server for the logged-in user and follow that account across browsers and devices. Existing browser-local settings are migrated to the server when no server configuration exists. An empty dashboard can be configured again.

Available modules:
- **Play / Pause** toggles the current playback state.
- **Volume** controls audio playback volume from 0 to 100.
- **Playlist** starts one selected playlist from a configured playlist folder.
- **Sound effect** plays one selected effect from a configured sound effects folder.
- **Play track next** selects a track from a music folder, inserts it immediately after the current track, and jumps to it. It also starts a track when the queue is empty, and works independently of repeat and shuffle settings. The remaining queue is retained.

Each playlist, effect, or track is its own module. Folder and item selectors load existing entries from the corresponding audio APIs. Only library tracks with a media ID can be selected. Action or loading errors are displayed on the dashboard; unavailable saved items can be removed in configuration.

The dashboard uses the same live playback status as the Player view. Its layout adapts to narrow screens.
