"""A settings change saved on another instance applies within seconds (generation probe), not after RELOAD_SECONDS."""
import unittest
from unittest import mock

from controlplane import settings_store


class _SharedStore(settings_store.MemoryStore):
    pass


class GenerationProbeTest(unittest.TestCase):
    def test_probe_triggers_reload_when_generation_changes(self):
        store = _SharedStore()
        st = mock.Mock(spec=[])
        st.store = store
        st._reloading = False
        st._generation = store.generation()
        st._loaded_at = 1000.0
        st._probed_at = 0.0
        st.reload = mock.Mock()
        with mock.patch.object(settings_store.time, "monotonic", return_value=1005.0):
            settings_store.SettingsManager.maybe_reload(st)
            st.reload.assert_not_called()  # unchanged generation: no reload
            store._generation += 1  # another instance saved
            st._probed_at = 0.0
            settings_store.SettingsManager.maybe_reload(st)
            st.reload.assert_called_once()

    def test_probe_is_rate_limited_and_failures_are_harmless(self):
        store = _SharedStore()
        store.generation = mock.Mock(side_effect=RuntimeError("boom"))
        st = mock.Mock(spec=[])
        st.store = store
        st._reloading = False
        st._generation = 0
        st._loaded_at = 1000.0
        st._probed_at = 1004.0
        st.reload = mock.Mock()
        with mock.patch.object(settings_store.time, "monotonic", return_value=1005.0):
            settings_store.SettingsManager.maybe_reload(st)  # within probe interval
            store.generation.assert_not_called()
            st._probed_at = 0.0
            settings_store.SettingsManager.maybe_reload(st)  # probe raises -> no reload, no exception
            st.reload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
