"""Firmware identity must retain its source commit across tagged builds."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "klippy"))
from scripts import buildcommands


class FirmwareVersionTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        previous = os.getcwd()
        os.chdir(self.workspace.name)
        self.addCleanup(os.chdir, previous)
        self.constants = patch.dict(buildcommands.HandlerConstants.constants,
                                    {}, clear=True)
        self.constants.start()
        self.addCleanup(self.constants.stop)

    def git(self, *args):
        return subprocess.check_output(['git'] + list(args),
                                       stderr=subprocess.PIPE).decode().strip()

    def init_repo(self):
        self.git('init', '-q')
        Path('source.c').write_text('/* firmware */\n')
        self.git('add', 'source.c')
        self.git('-c', 'user.name=Firmware Test',
                 '-c', 'user.email=test@example.invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'initial')
        return self.git('rev-parse', '--short=8', 'HEAD')

    def brand(self):
        buildcommands.HandlerConstants.set_value('FIRMWARE_NAME',
                                                  'RFID-UART-HUB V1.0')

    def test_clean_build_displays_product_revision_and_source_commit(self):
        commit = self.init_repo()
        self.brand()
        self.assertEqual(buildcommands.build_version('', True),
                         'RFID-UART-HUB V1.0-' + commit)

    def test_release_tag_does_not_replace_the_commit_identifier(self):
        commit = self.init_repo()
        self.git('tag', 'v1.0.0')
        self.brand()
        self.assertEqual(buildcommands.build_version('', True),
                         'RFID-UART-HUB V1.0-' + commit)

    def test_modified_source_is_marked_dirty_without_hostname(self):
        commit = self.init_repo()
        Path('source.c').write_text('/* modified */\n')
        self.brand()
        self.assertEqual(buildcommands.build_version('', False),
                         'RFID-UART-HUB V1.0-' + commit + '-dirty')

    def test_archive_uses_recorded_version_or_explicit_unknown(self):
        self.brand()
        self.assertEqual(buildcommands.build_version('', True),
                         'RFID-UART-HUB V1.0-?')
        Path('klippy').mkdir()
        Path('klippy/.version').write_text('1234abcd\n')
        self.assertEqual(buildcommands.build_version('', True),
                         'RFID-UART-HUB V1.0-1234abcd')

    def test_unbranded_build_retains_upstream_version_and_dirty_metadata(self):
        self.init_repo()
        commit = self.git('describe', '--always', '--tags', '--long')
        self.assertEqual(buildcommands.build_version('-extra', True),
                         commit + '-extra')
        Path('source.c').write_text('/* modified */\n')
        with patch.object(buildcommands.time, 'strftime', return_value='DATE'), \
             patch.object(buildcommands.socket, 'gethostname', return_value='HOST'):
            self.assertEqual(buildcommands.build_version('', True),
                             commit + '-dirty-DATE-HOST')

    def test_identify_version_and_generated_comment_match(self):
        commit = self.init_repo()
        self.brand()
        version = buildcommands.HandleVersions()
        with patch.object(buildcommands, 'tool_versions',
                          return_value=(True, 'gcc: test binutils: test')), \
             contextlib.redirect_stdout(io.StringIO()):
            code = version.generate_code(SimpleNamespace(tools='', extra=''))
        data = {}
        version.update_data_dictionary(data)
        self.assertEqual(data['version'], 'RFID-UART-HUB V1.0-' + commit)
        self.assertIn('// version: ' + data['version'], code)
        self.assertEqual(data['build_versions'], 'gcc: test binutils: test')
        self.assertEqual(data['app'], 'Klipper')


if __name__ == '__main__':
    unittest.main()
