import os
import shutil
import sys
import unittest
from unittest import mock

from tests import HOME  # noqa: F401
from evault import paths, toolenv


@unittest.skipIf(paths.IS_WINDOWS, 'the venv only changes Python version on Linux')
class PythonUpgrade(unittest.TestCase):
    def setUp(self):
        paths.ensure()
        self.cur = 'python%d.%d' % sys.version_info[:2]
        for d in ('bin', 'lib/python3.1/site-packages/legendary'):
            os.makedirs(os.path.join(toolenv.VENV, d))
        self.addCleanup(shutil.rmtree, toolenv.VENV)
        p = mock.patch.object(sys, 'prefix', toolenv.VENV)
        p.start()
        self.addCleanup(p.stop)

    def _install(self):
        os.makedirs(os.path.join(toolenv.VENV, 'lib', self.cur, 'site-packages', 'legendary'))
        return True

    def test_repair(self):
        self.assertTrue(toolenv.needed())
        with mock.patch.object(toolenv, '_run', return_value=True), \
             mock.patch.object(toolenv, '_pip', side_effect=lambda *a: 'legendary' not in a[0] or self._install()):
            self.assertTrue(toolenv.repair())
        self.assertFalse(toolenv.needed())
        self.assertEqual(os.listdir(os.path.join(toolenv.VENV, 'lib')), [self.cur])

    def test_failure_keeps_everything(self):
        with mock.patch.object(toolenv, '_run', return_value=False):
            self.assertFalse(toolenv.repair())
        self.assertTrue(os.path.isdir(os.path.join(toolenv.VENV, 'lib', 'python3.1')))


class NotOurVenv(unittest.TestCase):
    def test_other_python_is_left_alone(self):
        self.assertFalse(toolenv.needed())


if __name__ == '__main__':
    unittest.main()
