import tempfile
import threading
import time
import unittest
from pathlib import Path

import lua_api
from manager import validate_profiles


class ManagerTests(unittest.TestCase):
    def test_profiles_cannot_share_game_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'gta_sa.exe').touch()
            (root / 'moonloader').mkdir()
            (root / 'moonloader' / 'az_miner.lua').touch()
            profile = {'name': 'one', 'exe': str(root / 'gta_sa.exe'), 'args': []}
            validate_profiles([profile])
            with self.assertRaises(ValueError):
                validate_profiles([profile, dict(profile, name='two')])

    def test_command_is_acknowledged_and_other_profile_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / 'one'
            second = Path(temporary) / 'two'
            first.mkdir()
            second.mkdir()
            def fake_lua():
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    path = first / 'ai_queue.log'
                    if path.exists() and path.read_text().endswith('\n'):
                        command_id, command = path.read_text().strip().split(' ', 1)
                        self.assertEqual(command, 'pause')
                        lua_api.write_ack(first, command_id, True, 'paused')
                        return
                    time.sleep(.01)
            worker = threading.Thread(target=fake_lua)
            worker.start()
            result = lua_api.send_command(first, 'pause', timeout=2, retries=0, legacy_fallback=False)
            worker.join()
            self.assertTrue(result['ok'])
            self.assertTrue(result['acked'])
            self.assertEqual(list(second.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
