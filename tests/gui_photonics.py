"""Photonics Design tab: switching keeps the Design workspace intact, the project workflow, jobs stream and stop."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDockWidget, QMessageBox
from icstudio.gui import Studio
from icstudio.model import digest
from icstudio.photonics_ui import show as photonics
from icstudio.student_hub_ui import show as student
from tests.test_apolloflow import write_placement, write_routing


def wait_for(condition, timeout_ms=10000):
    for _ in range(timeout_ms//20):
        if condition(): return True
        QTest.qWait(20)
    return bool(condition())


class PhotonicsTab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.base = Path(self.folder.name)
        self.settings = QSettings(str(self.base/'settings.ini'), QSettings.IniFormat); self.settings.setFallbacksEnabled(False)
        self.settings.setValue('onboarding/show', False)
        self.start()

    def start(self):
        with patch('icstudio.gui.QSettings', return_value=self.settings), patch(
                'icstudio.gui.QStandardPaths.writableLocation', return_value=str(self.base/'data')):
            self.w = Studio(recover=False)
        self.errors = []; self.w.error = self.errors.append
        self.w.show(); QTest.qWait(50)

    def close(self):
        page = getattr(self.w, '_photonics', None)
        if page: page.job.shutdown()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Discard):
            self.w.saved_hash = digest(self.w.project)
            self.w.close()
        self.app.processEvents(); self.w.finish_recovery()

    def tearDown(self):
        self.close(); self.folder.cleanup()

    def docks(self):
        return {d.objectName(): d.isVisible() for d in self.w.findChildren(QDockWidget)}

    def test_tabs_and_round_trip(self):
        tabs = self.w.app_workspaces
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())], ['Design', 'Student Hub', 'Photonics Design'])
        before, toolbar = self.docks(), self.w.toolbar.isVisible()
        page = photonics(self.w)
        self.assertEqual(tabs.currentIndex(), 2); self.assertTrue(page.isVisible())
        self.assertEqual(page.stack.currentIndex(), 0)  # no project yet: the start page
        self.assertFalse(any(self.docks().values())); self.assertFalse(self.w.toolbar.isVisible())
        student(self.w)          # non-Design to non-Design keeps the saved Design arrangement
        self.assertFalse(any(self.docks().values()))
        tabs.setCurrentIndex(2); tabs.setCurrentIndex(0)
        self.assertEqual({k: v for k, v in self.docks().items() if k in before}, before); self.assertEqual(self.w.toolbar.isVisible(), toolbar)
        self.assertIs(photonics(self.w), page)  # created once
        self.assertEqual(self.errors, [])

    def test_project_workflow(self):
        page = photonics(self.w)
        project = page.create_project(self.base/'projects', 'Ring bank', lefdef='', cells='')
        self.assertIsNotNone(project); self.assertEqual(page.stack.currentIndex(), 1)
        self.assertEqual(page.project_list.count(), 1); self.assertEqual(page.project_list.item(0).text(), 'Ring bank')
        self.assertEqual(page.steps.currentIndex(), 0)
        self.assertEqual(page.current_file, 'verilog'); self.assertIn('module Ring_bank', page.editor.toPlainText())
        self.assertTrue(page.generate_button.isEnabled()); self.assertFalse(page.place_button.isEnabled())
        # Generating needs a cell library.
        page.generate_netlist(); self.assertIn('cell library', self.errors[-1])
        # Write the netlist YAML in the editor; switching files asks to save.
        page.file_list.setCurrentRow(1)
        self.assertEqual(page.current_file, 'netlist'); self.assertEqual(page.editor.toPlainText(), '')
        page.editor.setPlainText('instances: {}\n'); self.assertTrue(page.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel):
            page.file_list.setCurrentRow(2)
        self.assertEqual(page.current_file, 'netlist'); self.assertTrue(page.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Save):
            page.file_list.setCurrentRow(2)
        self.assertEqual(page.current_file, 'picplace'); self.assertEqual(project.netlist.read_text(), 'instances: {}\n')
        self.assertEqual(page.states['inputs'], 'done'); self.assertTrue(page.place_button.isEnabled())
        self.assertTrue(page.steps.tabText(0).endswith('✓'))
        # Invalid JSON is not saved.
        page.editor.setPlainText('{oops'); page.save_file()
        self.assertIn('not valid JSON', self.errors[-1]); self.assertTrue(page.dirty)
        page.revert_file(); self.assertFalse(page.dirty)
        # Options persist in project.json.
        page.place_args.setText('target_density=0.25'); page.place_args.editingFinished.emit()
        page.bend_radius.setValue(10)
        data = json.loads((project.folder/'project.json').read_text())
        self.assertEqual((data['place_args'], data['bend_radius']), ('target_density=0.25', 10.0))
        # Results appear once placement and routing exist.
        write_placement(project.folder, 'Ring_bank'); page.refresh()
        self.assertEqual(page.states['place'], 'done'); self.assertTrue(page.route_button.isEnabled())
        self.assertIn('Est. crossings 0', page.place_summary.text()); self.assertEqual(page.iter_slider.maximum(), 2)
        write_routing(project.folder); page.refresh()
        self.assertEqual(page.nets.rowCount(), 3); self.assertIn('routed 2/3', page.route_summary.text())
        self.assertIn('critical path 1 nets', page.route_summary.text())
        # The project reopens on the next start.
        self.close(); self.start()
        page = photonics(self.w)
        self.assertEqual(str(page.project.folder), str(project.folder)); self.assertEqual(page.steps.currentIndex(), 2)
        self.assertEqual(page.place_args.text(), 'target_density=0.25')
        page.project_list.setCurrentRow(0); page.forget_project()
        self.assertIsNone(page.project); self.assertEqual(page.project_list.count(), 0)
        self.assertTrue(project.folder.is_dir())

    def test_job_streams_and_stops(self):
        if sys.platform == 'win32': self.skipTest('needs bash on the host')
        page = photonics(self.w)
        done = []
        page.launch('echo hello-photonics; exit 3', 'probe', after=done.append)
        self.assertTrue(wait_for(lambda: done, 10000))
        self.assertEqual(done, [3]); self.assertIn('hello-photonics', page.log.toPlainText())
        self.assertNotIn('APOLLOFLOW_PGID', page.log.toPlainText())
        done.clear(); page.launch('sleep 60', 'long', after=done.append)
        self.assertTrue(wait_for(lambda: page.job.pgid is not None, 10000))
        self.assertFalse(page.new_button.isEnabled())
        page.job.stop()
        self.assertTrue(wait_for(lambda: done, 10000)); self.assertEqual(done, [-1])
        self.assertIn('stopped', page.status.text()); self.assertTrue(page.new_button.isEnabled())


if __name__ == '__main__':
    unittest.main()
