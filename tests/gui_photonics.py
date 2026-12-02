"""Photonics Design tab: photonic circuits are drawn in the Design schematic with a linked photonic PDK;
this tab places and routes them (edits, undo, save, switch, results, Design-side views)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QPointF, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QDockWidget, QLabel, QMessageBox, QPushButton, QWidget
from icstudio import photonics as pj
from icstudio.gui import Studio
from icstudio.interchange import pin_positions
from icstudio.model import digest, example, load_project, save_project
from icstudio.photonics_ui import show as photonics
from icstudio.student_hub_ui import show as student
from tests.test_apolloflow import write_placement, write_routing
from tests.test_cornerstone import linked_project


def wait_for(condition, timeout_ms=10000):
    for _ in range(timeout_ms//20):
        if condition(): return True
        QTest.qWait(20)
    return bool(condition())


def screen(canvas, x, y):
    return (QPointF(x, y)*canvas.scale+canvas.offset).toPoint()


class PhotonicsTab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(); self.base = Path(self.folder.name)
        self.settings = QSettings(str(self.base/'settings.ini'), QSettings.IniFormat); self.settings.setFallbacksEnabled(False)
        self.settings.setValue('onboarding/show', False); self.settings.setValue('digital/jobs_dir', str(self.base/'runs'))
        with patch('icstudio.gui.QSettings', return_value=self.settings), patch(
                'icstudio.gui.QStandardPaths.writableLocation', return_value=str(self.base/'data')):
            self.w = Studio(recover=False)
        self.errors = []; self.w.error = self.errors.append
        self.w.show(); QTest.qWait(50)

    def tearDown(self):
        page = getattr(self.w, '_photonics', None)
        if page: page.job.shutdown()
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Discard):
            self.w.saved_hash = digest(self.w.project)
            self.w.close()
        self.app.processEvents(); self.w.finish_recovery()
        self.folder.cleanup()

    def docks(self):
        return {d.objectName(): d.isVisible() for d in self.w.findChildren(QDockWidget)}

    @staticmethod
    def children(item):
        return [item.child(i).text(0) for i in range(item.childCount())]

    @staticmethod
    def find(item, prefix):
        return next(item.child(i) for i in range(item.childCount()) if item.child(i).text(0).startswith(prefix))

    def record(self, page):
        return pj.cell_record(self.w.project, pj.find_cell(self.w.project, page.cid))

    # ------------------------------------------------------------ drawing in the Design schematic
    def link_photonic_pdk(self):
        project, _ = linked_project(self.base/'pdk')
        self.w.set_project(project)
        return project['top']

    def place(self, key, x, y, mirror=False):
        """Place a device from the Design tab's Devices list, as a double-click and a canvas click do."""
        w = self.w
        item = next(w.library_list.item(i) for i in range(w.library_list.count())
                    if w.library_list.item(i).data(Qt.UserRole) == key)
        w.library_list.itemDoubleClicked.emit(item)
        self.assertEqual(w.schematic.tool, 'place')
        if mirror: w.capture_mirror()
        w.place_device_at(x, y)
        return w.cell['devices'][-1]

    def wire(self, a, pa, b, pb):
        """Click two pins with the wire tool."""
        w, c = self.w, self.w.schematic
        devices = {d['name']: d for d in w.cell['devices']}
        w.set_tool(1)
        QTest.mouseClick(c, Qt.LeftButton, pos=screen(c, *pin_positions(devices[a])[pa])); self.assertTrue(c.pending_pin)
        QTest.mouseClick(c, Qt.LeftButton, pos=screen(c, *pin_positions(devices[b])[pb]))
        QTest.keyClick(c, Qt.Key_Escape)

    def draw_splitter(self):
        """gc -> mmi1x2 -> two gc, drawn and wired in the Design schematic."""
        w = self.w
        top = self.link_photonic_pdk()
        w.show_design_workspace(); w.cid = top; w.refresh(True)
        gc_in = self.place('gc', 0, 0, mirror=True)
        split = self.place('mmi1x2', 200, 0)
        gc_a = self.place('gc', 400, -100)
        gc_b = self.place('gc', 400, 100)
        self.assertEqual([d['name'] for d in w.cell['devices']], ['PDK1', 'PDK2', 'PDK3', 'PDK4'])
        w.resize(1400, 900); w.fit_active(); QTest.qWait(30)
        self.wire('PDK1', 'o1', 'PDK2', 'o1'); self.wire('PDK2', 'o2', 'PDK3', 'o1'); self.wire('PDK2', 'o3', 'PDK4', 'o1')
        return top, (gc_in, split, gc_a, gc_b)

    def test_tabs_and_round_trip(self):
        tabs = self.w.app_workspaces
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())], ['Design', 'Student Hub', 'Photonics Design'])
        before, toolbar = self.docks(), self.w.toolbar.isVisible()
        page = photonics(self.w)
        self.assertEqual(tabs.currentIndex(), 2); self.assertTrue(page.isVisible())
        self.assertEqual(page.stack.currentIndex(), 0)  # this project has no photonic cell
        self.assertIn('Link a photonic PDK', page.empty_text.text())
        self.assertFalse(any(self.docks().values())); self.assertFalse(self.w.toolbar.isVisible())
        student(self.w)
        self.assertFalse(any(self.docks().values()))
        tabs.setCurrentIndex(2); tabs.setCurrentIndex(0)
        self.assertEqual({k: v for k, v in self.docks().items() if k in before}, before); self.assertEqual(self.w.toolbar.isVisible(), toolbar)
        self.assertIs(photonics(self.w), page)
        self.assertEqual(self.errors, [])

    def test_schematic_drives_the_photonic_flow(self):
        studio = self.w
        top, devices = self.draw_splitter()
        cell = studio.cell
        nets = {(d['name'], pin): net for d in cell['devices'] for pin, net in d['nets'].items()}
        self.assertEqual(nets[('PDK1', 'o1')], nets[('PDK2', 'o1')]); self.assertEqual(nets[('PDK2', 'o2')], nets[('PDK3', 'o1')])
        self.assertNotEqual(nets[('PDK1', 'o2')], nets[('PDK2', 'o1')])
        # Placement attributes are ordinary PDK parameters in the inspector.
        studio.select([cell['devices'][0]['id']])
        field = studio.form_fields['modelparam:orient']
        self.assertIn('Choices: N, W, S, E, FN, FW, FS, FE, auto', field.toolTip())
        field.setText('FN'); studio.form_fields['modelparam:fixed'].setText('yes')
        studio.form_fields['modelparam:y'].setText('50'); self.assertTrue(studio.apply_inspector(True), studio.property_error.text())
        self.assertLessEqual(dict(orient='FN', fixed='yes', y='50').items(), studio.cell['devices'][0]['model_params'].items())
        # Its symbol is the resistor-sized default square, its own editable copy.
        symbol = studio.cell['devices'][1]['symbol']
        self.assertEqual(symbol['primitives'][0], {'kind': 'rect', 'points': [[-40, -40], [40, 40]]})
        self.assertEqual(symbol['pins'], {'o1': [-50, 0], 'o2': [50, -10], 'o3': [50, 10]})
        # Photonics Design lists the schematic cell and shows the Verilog generated from it.
        page = photonics(studio)
        self.assertEqual((page.stack.currentIndex(), page.cid), (1, top))
        root = page.tree.topLevelItem(0)
        self.assertTrue(self.children(root)[0].startswith('PDK · CORNERSTONE · si220'))
        item = self.find(root, studio.cell['name']+'  · top'); self.assertIn('· photonic', item.text(0))
        self.assertEqual([t.split(' — ')[0] for t in self.children(self.find(item, 'Sources'))],
                         ['Schematic', 'Verilog netlist', 'Apollo netlist (YAML)', 'Placer config'])
        self.assertEqual(page.current_file, 'verilog'); self.assertTrue(page.editor.isReadOnly())
        text = page.editor.toPlainText()
        self.assertIn('(* fixed = "0,50,FN" *)\n  gc PDK1 (', text); self.assertIn('mmi1x2 PDK2 (', text)
        self.assertEqual(text.count('  wire '), 3); self.assertIn('  wire wg_PDK2_o2;', text)   # readable names
        self.assertFalse(page.save_button.isVisibleTo(page))
        self.assertEqual(page.states['inputs'], 'ready'); self.assertTrue(page.generate_button.isEnabled())
        self.assertNotIn('photonic', pj.find_cell(studio.project, top))      # no record before an edit or a run
        # Generate the netlist: the job reads the generated Verilog and the linked PDK's ports.json folder.
        launched = []
        with patch.object(page, 'launch', lambda script, label, after=None: launched.append((script, after))):
            page.generate_netlist()
        script, after = launched[0]
        lefdef = Path(studio.project['pdk']['package_root'])/'cspdk_lefdef/tests/gds_ref_si220'
        self.assertIn('--lefdef', script); self.assertIn(str(lefdef).replace('\\', '/').split(':', 1)[1], script)
        self.assertEqual((page.work()/'inputs'/'top.v').read_text(encoding='utf-8'), text)
        (page.work()/'inputs'/'top.yml').write_text('instances: {}\n', encoding='utf-8'); after(0)
        self.assertEqual(self.record(page)['sources']['netlist'], 'instances: {}\n')
        self.assertEqual(page.states['inputs'], 'done'); self.assertTrue(page.place_button.isEnabled())
        # A schematic edit makes the netlist stale; undo makes it current again.
        studio.show_design_workspace(); studio.select([studio.cell['devices'][2]['id']])
        studio.form_fields['modelparam:loss'].setText('0.5'); self.assertTrue(studio.apply_inspector(True))
        page = photonics(studio); self.assertEqual(page.states['inputs'], 'stale')
        self.assertIn('(* loss = 0.5 *)', page.editor.toPlainText())
        studio.undo(); self.assertEqual(page.states['inputs'], 'done')
        # A net with three optical ports is reported by name, and the step cannot run.
        studio.show_design_workspace(); studio.resize(1400, 900); studio.fit_active(); QTest.qWait(30)
        self.wire('PDK3', 'o1', 'PDK4', 'o1')
        page = photonics(studio)
        self.assertEqual(page.states['inputs'], 'stale')                       # the netlist on record is older
        self.assertIn('optical ports', page.editor.toPlainText())
        with patch.object(page, 'launch') as launch:
            page.generate_netlist()
        launch.assert_not_called(); self.assertIn('a waveguide joins exactly two', self.errors[-1])
        studio.undo(); self.errors.clear()
        # "Open schematic" goes back to the Design tab's schematic of this cell.
        page.schematic_button.click()
        self.assertEqual((studio.app_workspaces.currentIndex(), studio.cid, studio.mode_combo.currentIndex()), (0, top, 0))
        # The record, netlist and schematic are saved with the project.
        path = self.base/'pic.icproj'; save_project(studio.project, path)
        studio.set_project(example('empty')); page = photonics(studio)
        self.assertEqual(page.stack.currentIndex(), 0)
        studio.set_project(load_project(path), path)
        self.assertEqual((page.cid, page.states['inputs']), (top, 'done'))
        self.assertEqual(self.errors, [])

    def test_switch_design_source(self):
        studio = self.w
        top, _ = self.draw_splitter()
        page = photonics(studio)
        self.assertEqual((page.cid, page.source_combo.currentData()), (top, 'schematic'))
        drawn = page.editor.toPlainText(); self.assertTrue(page.editor.isReadOnly())
        # Use the Verilog: it starts as a copy of the schematic's netlist and is editable.
        page.source_combo.setCurrentIndex(page.source_combo.findData('verilog'))
        rec = self.record(page)
        self.assertEqual(rec['source'], 'verilog'); self.assertFalse(page.editor.isReadOnly())
        self.assertIn('Started from the schematic of', page.editor.toPlainText())
        self.assertIn('mmi1x2 PDK2 (', page.editor.toPlainText())
        sources = self.children(self.find(self.find(page.tree.topLevelItem(0), studio.cell['name']+'  · top'), 'Sources'))
        self.assertTrue(sources[0].endswith('(not used)'), sources)
        self.assertIn('photonic cell from its Verilog', page.title.text())
        page.editor.setPlainText('module top (); /* written */ endmodule\n'); self.assertTrue(page.save_file())
        # Back to the schematic, with uncommitted text: Cancel keeps the Verilog in use.
        page.editor.setPlainText('module top (); /* unsaved */ endmodule\n')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel):
            page.source_combo.setCurrentIndex(page.source_combo.findData('schematic'))
        self.assertEqual((self.record(page)['source'], page.source_combo.currentData()), ('verilog', 'verilog'))
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Discard):
            page.source_combo.setCurrentIndex(page.source_combo.findData('schematic'))
        self.assertEqual(self.record(page)['source'], 'schematic')
        self.assertEqual(page.editor.toPlainText(), drawn); self.assertTrue(page.editor.isReadOnly())
        self.assertIn('written', self.record(page)['sources']['verilog'])      # kept for a later switch
        studio.undo(); self.assertEqual(page.source_combo.currentData(), 'verilog')
        self.assertIn('written', page.editor.toPlainText())
        studio.redo(); self.assertEqual(page.source_combo.currentData(), 'schematic')
        # The Design tab's inspector offers the same choice.
        studio.show_design_workspace(); studio.cid = top; studio.selection = []; studio.net = ''; studio.refresh(True)
        combo = studio.findChild(QWidget, 'photonicInspector').findChild(QComboBox)
        self.assertEqual(combo.currentData(), 'schematic')
        combo.setCurrentIndex(combo.findData('verilog')); QTest.qWait(30)
        self.assertEqual(pj.find_cell(studio.project, top)['photonic']['source'], 'verilog')
        self.assertEqual(self.errors, [])

    def test_verilog_cell_sources_and_runs(self):
        page = photonics(self.w); studio = self.w
        old = self.base/'Old_PIC'; old.mkdir()
        (old/'project.json').write_text(json.dumps(dict(format=1, name='ring_bank', design='ring_bank')))
        (old/'ring_bank.v').write_text('module ring_bank (); endmodule\n')
        (old/'picplace.json').write_text(json.dumps(pj.DEFAULT_PICPLACE))
        cid = page.import_folder(old)
        self.assertNotEqual(studio.saved_hash, digest(studio.project))          # an unsaved project edit
        self.assertEqual((page.stack.currentIndex(), page.cid), (1, cid))
        item = self.find(page.tree.topLevelItem(0), 'ring_bank'); self.assertIn('· photonic', item.text(0))
        self.assertEqual(self.children(item), ['Sources', 'Run outputs'])
        self.assertEqual([t.split(' — ')[0] for t in self.children(self.find(item, 'Sources'))],
                         ['Verilog netlist', 'Apollo netlist (YAML)', 'Placer config'])
        self.assertTrue(page.schematic_button.isEnabled())                     # to draw one and switch to it
        self.assertEqual(page.source_combo.currentData(), 'verilog')
        page.open_file('verilog'); self.assertFalse(page.editor.isReadOnly())
        # Saving the editor is an undoable project edit.
        page.editor.setPlainText('module ring_bank (); /* v2 */ endmodule\n'); self.assertTrue(page.dirty)
        self.assertTrue(page.save_file()); self.assertFalse(page.dirty)
        self.assertIn('v2', self.record(page)['sources']['verilog'])
        studio.undo(); self.assertNotIn('v2', page.editor.toPlainText())
        studio.redo(); self.assertIn('v2', page.editor.toPlainText())
        # Switching sources asks about uncommitted text.
        page.file_list.setCurrentRow(1); self.assertEqual(page.current_file, 'netlist')
        page.editor.setPlainText('instances: {}\n')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel):
            page.file_list.setCurrentRow(2)
        self.assertEqual(page.current_file, 'netlist'); self.assertTrue(page.dirty)
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Save):
            page.file_list.setCurrentRow(2)
        self.assertEqual(self.record(page)['sources']['netlist'], 'instances: {}\n')
        self.assertEqual(page.states['inputs'], 'done'); self.assertTrue(page.place_button.isEnabled())
        self.assertTrue(page.steps.tabText(0).endswith('✓'))
        page.editor.setPlainText('{oops'); self.assertFalse(page.save_file())
        self.assertIn('not valid JSON', self.errors[-1]); page.revert_file(); self.errors.clear()
        # Option fields become one project edit each.
        page.place_args.setText('target_density=0.25'); page.place_args.editingFinished.emit()
        page.bend_radius.setValue(10); self.assertTrue(page.option_timer.isActive()); page.commit_options()
        page.die_area.setText('0,0,400,200'); page.die_area.editingFinished.emit()
        o = pj.options(self.record(page))
        self.assertEqual((o['place_args'], o['bend_radius'], o['die_area']), ('target_density=0.25', 10.0, '0,0,400,200'))
        page.die_area.setText('nonsense'); page.die_area.editingFinished.emit()
        self.assertIn('Die area', self.errors[-1]); self.errors.clear()
        page.load_options(); self.assertEqual(page.die_area.text(), '0,0,400,200')
        self.assertTrue(page.auto_orient.isChecked())                     # Apollo never orients cells itself
        page.auto_orient.setChecked(False); page.commit_options()
        self.assertFalse(pj.options(self.record(page))['auto_orient'])
        # Studio's unsaved-changes check covers the editor.
        page.file_list.setCurrentRow(0); page.editor.setPlainText('module ring_bank (); /* new */ endmodule\n')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Cancel):
            self.assertFalse(studio.maybe_save())
        page.revert_file()
        # Results are bound to the cell as views when a run finishes.
        work = page.work(); write_placement(work, 'ring_bank')
        page.place_done(0, folder=work, rec=json.loads(json.dumps(self.record(page))), project_id=studio.project['id'], cid=cid)
        cell = pj.find_cell(studio.project, cid)
        self.assertEqual(cell['photonic_views']['Placement']['metrics']['cr'], 0)
        self.assertEqual(page.states['place'], 'done'); self.assertTrue(page.route_button.isEnabled())
        self.assertIn('Est. crossings 0', page.place_summary.text()); self.assertEqual(page.iter_slider.maximum(), 2)
        write_routing(work)
        page.route_done(0, folder=work, rec=json.loads(json.dumps(self.record(page))), project_id=studio.project['id'], cid=cid)
        self.assertEqual(page.states['route'], 'done'); self.assertEqual(page.nets.rowCount(), 3)
        self.assertIn('routed 2/3', page.route_summary.text())
        # Run outputs appear in the tree and open read-only.
        outputs = self.find(self.find(page.tree.topLevelItem(0), 'ring_bank'), 'Run outputs')
        self.assertEqual(self.children(outputs), ['place', 'route'])
        place = outputs.child(0); place.setExpanded(True)
        page.steps.setCurrentIndex(2); page.tree_clicked(self.find(place, 'output.log'))
        self.assertEqual((page.current_file, page.steps.currentIndex()), ('run:place/output.log', 0))
        self.assertTrue(page.editor.isReadOnly()); self.assertIn('Estimated crossing number', page.editor.toPlainText())
        self.assertFalse(page.import_button.isVisibleTo(page))
        # Changing an input makes placement stale.
        page.place_args.setText(''); page.commit_options()
        self.assertEqual((page.states['place'], page.states['route']), ('stale', 'done'))
        # The cell, its sources and views are saved with the project and come back on reopen.
        path = self.base/'mixed.icproj'; save_project(studio.project, path)
        studio.set_project(example('empty'))
        self.assertEqual(page.stack.currentIndex(), 0); self.assertIsNone(page.cid)
        studio.set_project(load_project(path), path)
        self.assertEqual(page.cid, cid); self.assertEqual(page.place_args.text(), '')
        self.assertEqual(page.states['place'], 'stale'); self.assertEqual(page.nets.rowCount(), 3)
        self.assertEqual(self.errors, [])

    def test_other_cells_open_in_design(self):
        studio = self.w
        top, _ = self.draw_splitter()
        def add_cell(p): p['cells'].append(dict(id='other1', name='bias', ports=[], devices=[], shapes=[]))
        studio.commit(add_cell, 'cell')
        page = photonics(studio)
        item = self.find(page.tree.topLevelItem(0), 'bias')
        self.assertNotIn('photonic', item.text(0))
        page.tree_clicked(item)
        self.assertEqual(studio.app_workspaces.currentIndex(), 0); self.assertEqual(studio.cid, 'other1')
        page = photonics(studio)
        schematic = self.find(self.find(self.find(page.tree.topLevelItem(0), studio.project['cells'][0]['name']),
                                        'Sources'), 'Schematic')
        page.tree_clicked(schematic)
        self.assertEqual((studio.app_workspaces.currentIndex(), studio.cid), (0, top))

    def test_views_on_the_design_side(self):
        studio = self.w
        cid, _ = self.draw_splitter()
        page = photonics(studio)
        work = page.work()
        def edit(p):
            rec = pj.record(p, cid); rec['sources']['netlist'] = 'instances: {}\n'
            rec['netlist_from'] = pj.text_hash(pj.schematic_verilog(p, pj.find_cell(p, cid)))
        studio.commit(edit, 'netlist')
        write_placement(work, 'top')
        page.place_done(0, folder=work, rec=json.loads(json.dumps(self.record(page))), project_id=studio.project['id'], cid=cid)
        # Design tree: the photonic cell's views sit next to Schematic / Layout / Symbol.
        studio.show_design_workspace(); studio.selection = []; studio.refresh(True)
        name = pj.find_cell(studio.project, cid)['name']
        def design_cell():
            tree = studio.tree
            return next(tree.topLevelItem(i) for i in range(tree.topLevelItemCount())
                        if tree.topLevelItem(i).text(0).startswith(name+' ') or tree.topLevelItem(i).text(0) == name)
        item = design_cell(); self.assertIn('· photonic', item.text(0))
        self.assertEqual(self.children(item), ['Schematic', 'Layout', 'Symbol', 'Photonic netlist · Current',
                                               'Photonic placement · Current', 'Photonic routing · Absent'])
        self.assertIn('generated from the schematic', item.child(3).toolTip(0))
        studio.refresh(); self.assertEqual(len(self.children(design_cell())), 6)   # not duplicated
        # Clicking a photonic view opens that step in Photonics Design.
        page.steps.setCurrentIndex(0)
        studio.tree_clicked(design_cell().child(4), 0)
        self.assertEqual(studio.app_workspaces.currentIndex(), 2)
        self.assertEqual((page.cid, page.steps.currentIndex()), (cid, 1))
        # With nothing selected, the inspector lists the cell's photonic views.
        studio.show_design_workspace(); studio.tree_clicked(design_cell(), 0)
        from icstudio.workspace import Section as InspectorSection
        section = next(s for s in studio.findChildren(InspectorSection) if s.objectName() == 'photonicInspector')
        texts = [w.text() for w in section.findChildren(QLabel)]
        self.assertIn('Current\n0 est. crossings · IL max 0.345 dB · 26 s', texts)
        self.assertTrue(any('This schematic is a photonic circuit' in t for t in texts))
        button = next(b for b in section.findChildren(QPushButton) if b.text() == 'Open in Photonics Design')
        page.steps.setCurrentIndex(0); button.click()
        self.assertEqual((studio.app_workspaces.currentIndex(), page.cid, page.steps.currentIndex()), (2, cid, 2))
        self.assertEqual(self.errors, [])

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
        self.assertFalse(page.import_project_button.isEnabled())
        self.assertFalse(self.w.set_project(example('empty')))   # no project switch during a job
        page.job.stop()
        self.assertTrue(wait_for(lambda: done, 10000)); self.assertEqual(done, [-1])
        self.assertIn('stopped', page.status.text()); self.assertTrue(page.import_project_button.isEnabled())


if __name__ == '__main__':
    unittest.main()
