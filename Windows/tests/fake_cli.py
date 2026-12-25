"""Invoke only the test double through the current Python, even on Windows."""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

FAKE = str(Path(__file__).with_name('fake_par2j.py'))


class FakeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        original = subprocess.Popen

        def launch(argv, *args, **kwargs):
            if argv[0] != FAKE:
                raise AssertionError(f'Unexpected executable {argv[0]}')
            return original([sys.executable, *argv], *args, **kwargs)

        patches = [patch('subprocess.Popen', launch),
                   patch('shutil.which', lambda exe: FAKE if exe == FAKE else None)]
        for p in patches:
            p.start()
            cls.addClassCleanup(p.stop)
