import pytest

from services.audio.playback_controller import PlaybackController
import services.audio.playback_controller as playback_module


@pytest.mark.parametrize("shuffle", [False, True])
@pytest.mark.parametrize("repeat", ["none", "one", "all"])
def test_insert_next_plays_selected_track_and_preserves_queue(monkeypatch, shuffle, repeat):
    monkeypatch.setattr(playback_module, "PYGAME_AVAILABLE", False)
    controller = PlaybackController()
    a, b, c = ({"path": name} for name in ("a", "b", "c"))
    controller.original_playlist = [a, b, c]
    controller.current_playlist = [b, a, c] if shuffle else [a, b, c]
    controller.current_track_index = 0 if shuffle else 1
    controller.shuffle_enabled = shuffle
    controller.repeat_mode = repeat
    selected = {"path": "a"}
    played = []
    monkeypatch.setattr(controller, "play", lambda index: played.append(index) or True)

    assert controller.insert_next_and_play(selected)
    assert controller.current_playlist == ([b, selected, a, c] if shuffle else [a, b, selected, c])
    assert controller.original_playlist == [a, b, selected, c]
    assert played == [controller.current_track_index + 1]

    controller.current_track_index = played[0]
    controller.set_shuffle(False)
    assert controller.current_playlist[controller.current_track_index] is selected


def test_insert_next_starts_empty_queue(monkeypatch):
    monkeypatch.setattr(playback_module, "PYGAME_AVAILABLE", False)
    controller = PlaybackController()
    monkeypatch.setattr(controller, "play", lambda index: index == 0)
    track = {"path": "a"}
    assert controller.insert_next_and_play(track)
    assert controller.current_playlist == [track]
    assert controller.original_playlist == [track]
