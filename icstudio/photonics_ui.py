"""Photonics Design workspace: placement and routing for the photonic cells of the open project.

A photonic circuit is drawn in a cell's schematic, in the Design tab, with devices from a linked
photonic PDK (CORNERSTONE). This page turns the schematic into the netlist ApolloFlow reads, and
runs Apollo placement and LiDAR routing for the cell inside WSL (see ``apolloflow.py``). The
netlist, placer config and options are stored in the project (see ``photonics.py``), so they are
saved, undone and recovered with the rest of the design; run outputs live in the Studio's run
folder and are bound back to the cell as its Placement and Routing views.
"""
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import (QObject, QProcess, QRunnable, QThreadPool, QTimer, Qt, Signal, QCoreApplication,
                            QUrl, QFileInfo)
from PySide6.QtGui import QPixmap, QTextCursor, QPainter, QFontDatabase, QDesktopServices
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit, QPushButton,
    QFileDialog, QDoubleSpinBox, QCheckBox, QPlainTextEdit, QTabWidget, QListWidget, QListWidgetItem,
    QAbstractItemView, QTableWidget, QTableWidgetItem, QSplitter, QSlider, QGraphicsView, QGraphicsScene,
    QMessageBox, QDialog, QDialogButtonBox, QStackedWidget, QScrollArea, QTreeWidget, QTreeWidgetItem,
    QToolButton, QFileIconProvider, QFrame, QAbstractScrollArea, QSizePolicy, QComboBox)

from . import apolloflow as flow
from . import photonics as pj
from .model import digest
from .photonics import MISSING, READY, DONE, STALE, FAILED


class FlowJob(QObject):
    """One WSL bash script at a time, with merged output and a stop that reaches the WSL processes."""
    output = Signal(str)
    finished = Signal(int, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read)
        self.process.finished.connect(self.done)
        self.process.errorOccurred.connect(self.error)
        self.settings = None; self.pgid = None; self.label = ''; self.stopping = False; self.buffer = ''
        app = QCoreApplication.instance()
        if app: app.aboutToQuit.connect(self.shutdown)

    def running(self):
        return self.process.state() != QProcess.NotRunning

    def start(self, settings, script, label):
        if self.running():
            raise ValueError('A photonics job is already running. Stop it or wait for it to finish.')
        self.settings = settings; self.label = label; self.pgid = None; self.stopping = False; self.buffer = ''
        # Report the process group so Stop can end Apollo/LiDAR inside WSL, not only wsl.exe.
        script = 'echo "APOLLOFLOW_PGID=$(ps -o pgid= -p $$ | tr -d \' \')"\n'+script
        argv = flow.shell_command(settings, script)
        self.output.emit(f'$ {label}\n')
        self.process.start(argv[0], argv[1:])

    def read(self):
        text = bytes(self.process.readAllStandardOutput()).decode('utf-8', errors='replace')
        if self.pgid is None:
            self.buffer += text
            match = re.search(r'APOLLOFLOW_PGID=(\d+)\s*\n', self.buffer)
            if not match:
                if len(self.buffer) < 4096: return
                text, self.buffer = self.buffer, ''
            else:
                self.pgid = int(match.group(1))
                text = self.buffer[:match.start()]+self.buffer[match.end():]; self.buffer = ''
        if text: self.output.emit(text)

    def stop(self):
        if not self.running(): return
        self.stopping = True
        self.output.emit('\nStopping…\n')
        if self.pgid:
            argv = flow.shell_command(self.settings, f'kill -TERM -- -{self.pgid} 2>/dev/null; sleep 2; kill -KILL -- -{self.pgid} 2>/dev/null; true')
            QProcess.startDetached(argv[0], argv[1:])
        self.process.terminate()
        QTimer.singleShot(4000, lambda: self.running() and self.process.kill())

    def error(self, error):
        if error == QProcess.FailedToStart:
            self.output.emit('Could not start: '+self.process.errorString()+'\n')
            self.finished.emit(-1, self.label)

    def done(self, code, status):
        self.read()
        if self.buffer: self.output.emit(self.buffer); self.buffer = ''
        if self.stopping: self.output.emit('Stopped.\n'); code = -1
        elif status != QProcess.NormalExit: code = code or -1
        self.output.emit(f'[{self.label}: exit {code}]\n')
        self.finished.emit(code, self.label)

    def shutdown(self):
        if self.running():
            self.stop(); self.process.waitForFinished(3000)


class GdsRender(QRunnable):
    class Signals(QObject):
        ready = Signal(str, str, str)  # gds, png, error

    def __init__(self, gds, png):
        super().__init__(); self.gds = gds; self.png = png; self.signals = self.Signals()

    def run(self):
        try:
            flow.render_gds(self.gds, self.png); self.signals.ready.emit(self.gds, self.png, '')
        except Exception as exc:
            self.signals.ready.emit(self.gds, '', str(exc))


class ImageView(QGraphicsView):
    """Pixmap viewer: wheel zooms, drag pans, double-click fits."""
    def __init__(self, placeholder=''):
        super().__init__()
        self.setScene(QGraphicsScene(self)); self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setRenderHint(QPainter.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.item = None; self.auto_fit = True; self.show_text(placeholder)

    def show_text(self, text):
        self.scene().clear(); self.item = None
        if text: self.scene().addText(text)

    def show_pixmap(self, pixmap, keep_zoom=False):
        transform = self.transform()
        self.scene().clear(); self.item = self.scene().addPixmap(pixmap)
        self.scene().setSceneRect(self.item.boundingRect())
        if keep_zoom and not self.auto_fit: self.setTransform(transform)
        else: self.fit()

    def fit(self):
        self.auto_fit = True
        if self.item: self.fitInView(self.item, Qt.KeepAspectRatio)

    def resizeEvent(self, event):
        # Views are filled while their tab is hidden; keep fitting until the user zooms.
        super().resizeEvent(event)
        if self.auto_fit: self.fit()

    def wheelEvent(self, event):
        factor = 1.25 if event.angleDelta().y() > 0 else 0.8
        self.auto_fit = False; self.scale(factor, factor)

    def mouseDoubleClickEvent(self, event):
        self.fit()


# colors of Apollo's placement plots (dreamplace/ops/draw_place); halos are bands around the cell
PLACEMENT_KEY = (('movable cell', '#8080ff'), ('fixed cell', '#ff8080'),
                 ('halo on a port side', '#f28e2b'), ('halo on a side without port', '#59a14f'),
                 ('Apollo auto port halo', '#b07aa1'), ('filler (density model)', '#9a9aa2'))


def note(text):
    label = QLabel(text); label.setWordWrap(True); return label


def path_row(edit, button_text, pick):
    row = QHBoxLayout(); row.setContentsMargins(0, 0, 0, 0); row.addWidget(edit, 1)
    button = QPushButton(button_text); button.clicked.connect(pick); row.addWidget(button)
    holder = QWidget(); holder.setLayout(row); return holder


def numeric_item(value):
    item = QTableWidgetItem()
    if isinstance(value, (int, float)):
        item.setData(Qt.DisplayRole, value)
    else:
        item.setText('-' if value is None else str(value))
    return item


def spin(value, top, step, decimals=2, special=''):
    box = QDoubleSpinBox(); box.setRange(0, top); box.setDecimals(decimals); box.setSingleStep(step); box.setValue(value)
    if special: box.setSpecialValueText(special)
    return box


def fmt(value, pattern):
    return pattern % value if value is not None else '-'


class Section(QWidget):
    """A titled panel whose body collapses when its header is clicked; the state is remembered."""
    toggled = Signal(bool)

    def __init__(self, title, body, workspace=None, key=None):
        super().__init__()
        self.workspace = workspace; self.key = key; self.body = body
        layout = QVBoxLayout(self); layout.setContentsMargins(0, 2, 0, 2); layout.setSpacing(2)
        self.header = QToolButton(); self.header.setText(title); self.header.setCheckable(True)
        self.header.setToolButtonStyle(Qt.ToolButtonTextBesideIcon); self.header.setAutoRaise(True)
        self.header.setStyleSheet('QToolButton { border: none; font-weight: bold; padding: 2px 0px; }')
        self.header.setAccessibleName(title+' section'); self.header.setToolTip('Show or hide '+title)
        line = QFrame(); line.setFrameShape(QFrame.HLine); line.setFrameShadow(QFrame.Sunken)
        head = QHBoxLayout(); head.setContentsMargins(0, 0, 0, 0); head.addWidget(self.header); head.addWidget(line, 1)
        layout.addLayout(head); layout.addWidget(body, 1)
        expanded = True
        if workspace is not None and key:
            expanded = str(workspace.value('photonics/collapsed/'+key, 'false')).lower() not in ('true', '1')
        self.header.toggled.connect(self.set_expanded)
        self.header.setChecked(expanded); self.set_expanded(expanded)

    def expanded(self):
        return self.header.isChecked()

    def set_expanded(self, on):
        if self.header.isChecked() != on: self.header.setChecked(on); return
        self.header.setArrowType(Qt.DownArrow if on else Qt.RightArrow)
        self.body.setVisible(on)
        if self.workspace is not None and self.key:
            self.workspace.set_value('photonics/collapsed/'+self.key, not on)
        self.toggled.emit(on)


class SetupDialog(QDialog):
    """Where the ApolloFlow engine lives inside WSL (shared by all projects)."""
    LABELS = dict(root='ApolloFlow folder', distro='WSL distribution', conda='Conda root (in WSL)',
                  apollo_env='Apollo conda env', lidar_env='LiDAR conda env')

    def __init__(self, parent, settings):
        super().__init__(parent)
        self.setWindowTitle('Photonics tool setup'); self.check_requested = False
        form = QFormLayout(self)
        form.addRow(note('Placement (Apollo) and routing (LiDAR) run inside WSL through ApolloFlow. '
                         'These settings apply to every project.'))
        self.edits = {}
        for key, label in self.LABELS.items():
            edit = QLineEdit(getattr(settings, key)); self.edits[key] = edit
            if key == 'distro': edit.setPlaceholderText('default distribution')
            form.addRow(label, path_row(edit, 'Browse…', self.pick_root) if key == 'root' else edit)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        check = buttons.addButton('Save and check WSL', QDialogButtonBox.ApplyRole)
        check.clicked.connect(self.save_and_check)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.resize(560, self.sizeHint().height())

    def pick_root(self):
        path = QFileDialog.getExistingDirectory(self, 'ApolloFlow folder', self.edits['root'].text())
        if path: self.edits['root'].setText(path)

    def save_and_check(self):
        self.check_requested = True; self.accept()

    def settings(self):
        return flow.Settings.from_dict({k: e.text().strip() for k, e in self.edits.items()})


class PhotonicsWorkspace(QWidget):
    """Photonic cells of the Studio's open project: sources, placement and routing."""
    FIELDS = tuple(SetupDialog.LABELS)
    STEP_TITLES = ('1 · Inputs', '2 · Placement', '3 · Routing')
    MARKS = {DONE: ' ✓', STALE: ' ↻', FAILED: ' ✗'}
    MESSAGES = dict(
        inputs={MISSING: 'Draw the photonic circuit in the schematic, or import an Apollo netlist YAML.',
                READY: 'Ready: generate the Apollo netlist.',
                DONE: 'Netlist ready. Continue to placement.',
                STALE: 'The circuit changed after the netlist was generated: generate it again.'},
        place={MISSING: 'Needs the Apollo netlist and placer config from step 1.',
               READY: 'Ready to place.', DONE: 'Placed. Continue to routing.',
               STALE: 'The netlist, placer config or overrides changed after this placement: place again.',
               FAILED: 'Placement failed: see the job log and place/output.log.'},
        route={MISSING: 'Needs a placement from step 2.', READY: 'Ready to route.', DONE: 'Routed.',
               STALE: 'The placement or router options changed after this routing: route again.',
               FAILED: 'Routing did not finish: see the job log and route/route.err.'})
    FILE_FILTERS = dict(verilog='Verilog (*.v *.sv);;All files (*)', netlist='YAML (*.yml *.yaml);;All files (*)',
                        picplace='JSON (*.json);;All files (*)')
    HINTS = dict(verilog='Structural Verilog: one module, cells from the cell library, named connections. '
                         'Generate the Apollo netlist from it on the left.',
                 netlist='Apollo netlist YAML. Generated from the Verilog, or import one written elsewhere '
                         '(then the Verilog is optional).',
                 picplace='Apollo placer settings. "yaml_input" is pointed at this cell\'s netlist for each run; '
                          'the placer overrides on the Placement step win over this file.')
    IMAGE_TYPES = ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.svg')
    LAYOUT_TYPES = ('.gds', '.gds2', '.gdsii', '.oas')
    TEXT_LIMIT = 5*1024*1024
    KIND = Qt.UserRole+1
    TREE_LIMIT = 500
    NUMBERS = ('port_halo', 'cell_halo', 'util', 'aspect', 'gap', 'bend_radius', 'wg_radius')

    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.setObjectName('photonicsWorkspace'); self.setAccessibleName('Photonics Design: photonic cells, placement and routing')
        self.project_id = None; self.cid = None; self.sync_key = None; self.needs_sync = True
        self.current_file = None; self.dirty = False; self.loading = False; self.read_only = False
        self.result = None; self.states = None; self.gds_pending = set(); self.after = None
        self.expanded_dirs = set(); self.icons = QFileIconProvider(); self.sections = {}
        self.option_timer = QTimer(self); self.option_timer.setSingleShot(True); self.option_timer.setInterval(600)
        self.option_timer.timeout.connect(self.commit_options)
        self.job = FlowJob(self); self.job.output.connect(self.append_log); self.job.finished.connect(self.job_finished)
        layout = QVBoxLayout(self)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.build_cells())
        right = QSplitter(Qt.Vertical)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.build_empty()); self.stack.addWidget(self.build_cell_page())
        right.addWidget(self.stack); right.addWidget(self.build_log())
        right.setStretchFactor(0, 4); right.setStretchFactor(1, 1); right.setCollapsible(0, False)
        self.right_split = right
        if not self.sections['log'].expanded():
            QTimer.singleShot(0, lambda: self.log_toggled(False))
        split.addWidget(right); split.setStretchFactor(0, 0); split.setStretchFactor(1, 1); split.setSizes([260, 1000])
        layout.addWidget(split, 1)
        self.sync(force=True)

    # ------------------------------------------------------------ project access
    def store(self):
        return getattr(self.studio, 'settings', None)

    def value(self, key, default=None):
        store = self.store()
        value = store.value(key) if store is not None else None
        return default if value in (None, '') else value

    def set_value(self, key, value):
        store = self.store()
        if store is not None: store.setValue(key, value)

    def settings(self):
        return flow.Settings.from_dict({k: self.value('apolloflow/'+k) for k in self.FIELDS})

    @property
    def project(self):
        return self.studio.project

    def cell(self):
        return pj.find_cell(self.project, self.cid) if self.cid else None

    def record(self):
        """The cell's flow record (defaults for a schematic that has not run yet)."""
        cell = self.cell()
        return pj.cell_record(self.project, cell) if cell else None

    def schematic(self):
        cell = self.cell()
        return bool(cell) and pj.is_schematic(self.project, cell)

    def work(self, cid=None):
        return pj.workdir(self.studio.jobs_dir, self.project['id'], cid or self.cid)

    def base(self):
        path = getattr(self.studio, 'path', None)
        return Path(path).parent if path else None

    def commit(self, fn, label):
        """A project edit through the Studio, so it is undoable and marks the project modified."""
        try:
            self.studio.commit(fn, label); return True
        except (ValueError, OSError) as exc:
            self.fail(str(exc)); return False

    # ------------------------------------------------------------ Studio hooks
    def studio_refreshed(self):
        if self.isVisible(): self.sync()
        else: self.needs_sync = True

    def showEvent(self, event):
        super().showEvent(event)
        if self.needs_sync: self.sync()

    def before_project_switch(self):
        if self.job.running():
            self.fail('A photonics job is running. Stop it or wait for it to finish before opening another project.')
            return False
        return self.maybe_save()

    def project_switched(self):
        self.dirty = False; self.sync(force=True)

    def can_close(self):
        if self.job.running() and QMessageBox.question(
                self, 'Photonics Design', 'A photonics job is still running. Stop it and quit?') != QMessageBox.Yes:
            return False
        return self.maybe_save()

    def sync(self, force=False):
        """Bring the page in line with the Studio's project (after edits, undo, redo or a project switch)."""
        self.needs_sync = False
        p = self.project
        if p['id'] != self.project_id:
            self.project_id = p['id']; self.cid = None; self.current_file = None; self.dirty = False
            self.expanded_dirs = set(); self.option_timer.stop()
        cells = pj.photonic_cells(p)
        if self.cid not in {c['id'] for c in cells}:
            self.cid = cells[0]['id'] if cells else None; self.current_file = None; self.dirty = False
        cell = self.cell()
        # The generated Verilog follows the schematic and the linked PDK revision.
        key = (p['id'], p['name'], tuple((c['id'], c['name'], self.kind(c)) for c in p['cells']), self.cid,
               p['pdk'].get('revision'),
               digest({k: cell.get(k) for k in ('photonic', 'photonic_views', 'devices')}) if cell else None)
        if not force and key == self.sync_key: return
        self.sync_key = key
        self.fill_tree()
        if cell is None:
            self.stack.setCurrentIndex(0); self.update_enabled(); return
        self.stack.setCurrentIndex(1)
        if not self.option_timer.isActive(): self.load_options()
        if self.current_file is None:
            self.current_file = 'verilog'
            self.sync_file_list(); self.load_editor()
        elif not self.dirty:
            self.load_editor(keep_view=True)
        self.refresh_steps()

    def kind(self, cell):
        if 'photonic' in cell or pj.is_schematic(self.project, cell): return 'photonic'
        from .digital_design import config
        if config(self.project, cell['id']): return 'RTL'
        if cell.get('devices'): return 'schematic'
        if cell.get('shapes') or cell.get('layout_instances'): return 'layout'
        return 'empty'

    # ------------------------------------------------------------ cells panel
    def build_cells(self):
        box = QWidget(); v = QVBoxLayout(box); v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(QLabel('<b>Project</b>'))
        self.tree = QTreeWidget(); self.tree.setAccessibleName('Project cells and photonic files')
        self.tree.setHeaderHidden(True); self.tree.setUniformRowHeights(True)
        self.tree.setToolTip('Click a photonic cell to place and route it, a file to show it in the editor, '
                             'and another cell to open it in the Design tab.')
        self.tree.itemClicked.connect(self.tree_clicked); self.tree.itemActivated.connect(self.tree_clicked)
        self.tree.itemExpanded.connect(self.tree_expanded); self.tree.itemCollapsed.connect(self.tree_collapsed)
        v.addWidget(self.tree, 1)
        self.schematic_button = QPushButton('Open schematic'); self.schematic_button.clicked.connect(lambda: self.open_in_design(self.cid))
        self.schematic_button.setToolTip('Edit this cell\'s photonic circuit in the Design tab.')
        self.import_project_button = QPushButton('Import photonics project…')
        self.import_project_button.setToolTip('Add a project folder made by the earlier standalone Photonics Design tab as a photonic cell.')
        self.import_project_button.clicked.connect(self.import_project)
        for b in (self.schematic_button, self.import_project_button): v.addWidget(b)
        v.addSpacing(12)
        setup = QPushButton('Tool setup…'); setup.clicked.connect(self.edit_setup); v.addWidget(setup)
        box.setMinimumWidth(220)
        return box

    def item(self, parent, text, kind, data=None, tip=None):
        item = QTreeWidgetItem([text]); item.setData(0, self.KIND, kind)
        if data is not None: item.setData(0, Qt.UserRole, data)
        if tip: item.setToolTip(0, tip)
        (parent.addChild if isinstance(parent, QTreeWidgetItem) else parent.addTopLevelItem)(item)
        return item

    def fill_tree(self):
        tree = self.tree; scroll = tree.verticalScrollBar().value()
        tree.blockSignals(True); tree.clear()
        p = self.project
        root = self.item(tree, p['name'], 'project', tip=str(getattr(self.studio, 'path', '') or 'Unsaved project'))
        font = root.font(0); font.setBold(True); root.setFont(0, font)
        photonic_pdk = 'photonic' in p['pdk']
        node = self.item(root, 'PDK · '+p['pdk'].get('name', ''), 'pdk',
                         tip=('Linked photonic PDK. Its devices are in the Design tab\'s device list.' if photonic_pdk else
                              'Link a photonic PDK (CORNERSTONE) in Project settings → Switch project PDK to draw '
                              'photonic circuits in the schematic.'))
        if not photonic_pdk: node.setForeground(0, Qt.gray)
        selected = None
        for c in p['cells']:
            kind = self.kind(c)
            label = c['name']+('  · top' if c['id'] == p['top'] else '')+'  · '+kind
            item = self.item(root, label, 'cell', c['id'],
                             'Photonic cell' if kind == 'photonic' else 'Open this '+kind+' cell in the Design tab')
            if kind != 'photonic': item.setForeground(0, Qt.gray)
            if c['id'] == self.cid:
                font = item.font(0); font.setBold(True); item.setFont(0, font)
                rec = pj.cell_record(p, c)
                sources = self.item(item, 'Sources', 'group')
                used = pj.design_source(p, c, rec)
                devices = len(pj.schematic_devices(p, c))
                if devices or used == 'schematic':
                    entry = self.item(sources, f'Schematic — {devices} photonic devices'
                                      + (' (in use)' if used == 'schematic' else ' (not used)'),
                                      'schematic', c['id'], 'Open the schematic in the Design tab')
                    entry.setIcon(0, self.icons.icon(QFileIconProvider.Desktop))
                    if used != 'schematic': entry.setForeground(0, Qt.gray)
                for key, path in self.source_names(rec).items():
                    entry = self.item(sources, self.source_label(key, rec, c), 'source', key)
                    entry.setIcon(0, self.icons.icon(QFileIconProvider.File))
                    if key == self.current_file: selected = entry
                outputs = self.item(item, 'Run outputs', 'group', tip=str(self.work()))
                folder = self.work()
                for step in ('place', 'route'):
                    if (folder/step).is_dir(): self.add_children(outputs, folder/step, top=True)
                if not outputs.childCount():
                    none = self.item(outputs, 'none yet', 'placeholder'); none.setDisabled(True)
                for group in (sources, outputs): group.setExpanded(True)
                item.setExpanded(True)
        root.setExpanded(True)
        if self.current_file and self.current_file.startswith('run:'):
            selected = self.find_item(str(self.file_path(self.current_file)))
        if selected: tree.setCurrentItem(selected)
        tree.blockSignals(False); tree.verticalScrollBar().setValue(scroll)

    def source_names(self, rec):
        return dict(verilog=rec['design']+'.v', netlist=rec['design']+'.yml', picplace='picplace.json')

    def source_label(self, key, rec, cell=None):
        cell = cell or self.cell()
        path = self.source_names(rec)[key]
        if key == 'verilog' and pj.is_schematic(self.project, cell):
            return f'{pj.SOURCE_LABELS[key]} — {path} (from the schematic)'
        return f'{pj.SOURCE_LABELS[key]} — {path}'+('' if rec['sources'][key] else ' (none)')

    def add_children(self, parent, folder, top=False):
        entries = [folder] if top else None
        if entries is None:
            try: entries = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError: return
        for entry in entries[:self.TREE_LIMIT]:
            is_dir = entry.is_dir()
            item = self.item(parent, entry.name, 'dir' if is_dir else 'file', str(entry), str(entry))
            item.setIcon(0, self.icons.icon(QFileInfo(str(entry))))
            if is_dir:
                if str(entry) in self.expanded_dirs:
                    self.add_children(item, entry); item.setExpanded(True)
                elif any(True for _ in entry.iterdir()):
                    self.item(item, '…', 'placeholder')  # filled on demand
        if len(entries) > self.TREE_LIMIT:
            more = self.item(parent, f'… {len(entries)-self.TREE_LIMIT} more', 'placeholder'); more.setDisabled(True)

    def find_item(self, path):
        if not path: return None
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item.data(0, self.KIND) in ('dir', 'file') and item.data(0, Qt.UserRole) == path: return item
            stack.extend(item.child(i) for i in range(item.childCount()))
        return None

    def tree_expanded(self, item):
        if item.data(0, self.KIND) != 'dir': return
        self.expanded_dirs.add(item.data(0, Qt.UserRole))
        if item.childCount() == 1 and item.child(0).data(0, self.KIND) == 'placeholder':
            self.tree.blockSignals(True)
            item.takeChild(0); self.add_children(item, Path(item.data(0, Qt.UserRole)))
            self.tree.blockSignals(False)

    def tree_collapsed(self, item):
        self.expanded_dirs.discard(item.data(0, Qt.UserRole))

    def tree_clicked(self, item, column=0):
        kind, data = item.data(0, self.KIND), item.data(0, Qt.UserRole)
        if kind == 'pdk':
            return
        if kind == 'schematic':
            self.open_in_design(data); return
        if kind == 'cell':
            cell = pj.find_cell(self.project, data)
            if cell and self.kind(cell) == 'photonic': self.select_cell(data)
            elif cell: self.open_in_design(data)
        elif kind == 'dir':
            item.setExpanded(not item.isExpanded())
        elif kind == 'source':
            self.open_file(data)
        elif kind == 'file':
            try: rel = Path(data).relative_to(self.work()).as_posix()
            except ValueError: return
            self.open_file('run:'+rel)

    def select_cell(self, cid):
        if cid == self.cid: return True
        if self.job.running():
            self.fail('Wait for the running job to finish, or stop it, before switching cells.'); self.fill_tree(); return False
        if not self.maybe_save(): self.fill_tree(); return False
        self.option_timer.stop(); self.cid = cid; self.current_file = None; self.expanded_dirs = set()
        self.sync(force=True); self.steps.setCurrentIndex(self.first_open_step())
        return True

    def open_in_design(self, cid):
        if not cid or not self.maybe_save(): return
        s = self.studio
        if hasattr(s, 'store_view'): s.store_view()
        s.cid = cid; s.selection = []; s.net = ''
        combo = getattr(s, 'mode_combo', None)
        if combo is not None: combo.setCurrentIndex(0)  # Schematic
        s.show_design_workspace(); s.refresh(True)

    def import_project(self):
        if not self.maybe_save(): return
        folder = QFileDialog.getExistingDirectory(self, 'Photonics project folder (with project.json)')
        if folder: self.import_folder(folder)

    def import_folder(self, folder):
        created = []
        if not self.commit(lambda p: created.append(pj.import_folder_project(p, folder, self.studio.jobs_dir)),
                           'Import photonics project'):
            return None
        self.append_log(f'Imported {folder} as photonic cell {pj.find_cell(self.project, created[0])["name"]}\n')
        # The commit's refresh may already have selected the new cell; open the step it needs either way.
        self.select_cell(created[0]); self.steps.setCurrentIndex(self.first_open_step())
        return created[0]

    def first_open_step(self):
        if not self.cell(): return 0
        states = pj.states(self.project, self.cell(), self.work())
        for index, step in enumerate(pj.STEPS):
            if states[step] != DONE: return index
        return 2

    # ------------------------------------------------------------ pages
    def build_empty(self):
        page = QWidget(); v = QVBoxLayout(page); v.addStretch()
        title = QLabel('<h2>Photonics Design</h2>'); title.setAlignment(Qt.AlignCenter); v.addWidget(title)
        self.empty_text = note(''); self.empty_text.setAlignment(Qt.AlignCenter); v.addWidget(self.empty_text)
        row = QHBoxLayout(); row.addStretch()
        design = QPushButton('Open the Design tab'); design.clicked.connect(lambda: self.open_in_design(self.studio.cid))
        row.addWidget(design)
        imp = QPushButton('Import photonics project…'); imp.clicked.connect(self.import_project); row.addWidget(imp)
        row.addStretch(); v.addLayout(row)
        self.engine_note = note(''); self.engine_note.setAlignment(Qt.AlignCenter); v.addWidget(self.engine_note)
        v.addStretch()
        return page

    def build_cell_page(self):
        page = QWidget(); v = QVBoxLayout(page); v.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        self.title = QLabel(); self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        head.addWidget(self.title, 1)
        folder = QPushButton('Open run folder'); folder.clicked.connect(self.open_folder); head.addWidget(folder)
        reload_ = QPushButton('Refresh'); reload_.clicked.connect(lambda: self.sync(force=True)); head.addWidget(reload_)
        v.addLayout(head)
        self.steps = QTabWidget(); self.steps.setAccessibleName('Photonic cell steps')
        self.steps.addTab(self.build_inputs(), self.STEP_TITLES[0])
        self.steps.addTab(self.build_place(), self.STEP_TITLES[1])
        self.steps.addTab(self.build_route(), self.STEP_TITLES[2])
        v.addWidget(self.steps, 1)
        return page

    def open_folder(self):
        if self.cid:
            folder = self.work(); folder.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # ------------------------------------------------------------ step 1: inputs
    def build_inputs(self):
        split = QSplitter(Qt.Horizontal)
        left = QWidget(); lv = QVBoxLayout(left); lv.setContentsMargins(0, 0, 0, 0)
        source_row = QHBoxLayout(); source_row.setContentsMargins(0, 0, 0, 0)
        source_row.addWidget(QLabel('Design source'))
        self.source_combo = QComboBox(); self.source_combo.setAccessibleName('Photonic design source')
        for key in pj.DESIGN_SOURCES: self.source_combo.addItem(pj.DESIGN_SOURCE_LABELS[key], key)
        self.source_combo.setToolTip('Which design the netlist, placement and routing are made from. The cell keeps '
                                     'both its schematic and its own Verilog; switching does not change either.')
        self.source_combo.currentIndexChanged.connect(self.source_chosen)
        source_row.addWidget(self.source_combo, 1); lv.addLayout(source_row)
        self.file_list = QListWidget(); self.file_list.setAccessibleName('Photonic sources')
        for key in pj.SOURCES:
            item = QListWidgetItem(key); item.setData(Qt.UserRole, key); self.file_list.addItem(item)
        self.file_list.currentItemChanged.connect(self.file_chosen)
        self.file_list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
        self.file_list.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.sections['inputs'] = Section('Sources', self.file_list, self, 'inputs')
        lv.addWidget(self.sections['inputs'])
        library = QWidget(); lf = QFormLayout(library); lf.setContentsMargins(8, 0, 0, 0)
        self.library_note = note(''); lf.addRow(self.library_note)
        self.lefdef = QLineEdit(); self.lefdef.setPlaceholderText('folder with <cell>.ports.json')
        self.lefdef.editingFinished.connect(self.commit_options)
        lf.addRow('Cell ports', path_row(self.lefdef, 'Browse…', lambda: self.pick_folder(self.lefdef, 'Folder with <cell>.ports.json')))
        self.sections['library'] = Section('Cell library', library, self, 'library')
        lv.addWidget(self.sections['library'])
        options = QWidget(); of = QFormLayout(options); of.setContentsMargins(8, 0, 0, 0)
        self.halo_auto = QCheckBox('Infer'); self.halo = spin(0, 1000, 1)
        self.halo_auto.toggled.connect(lambda on: (self.halo.setEnabled(not on), self.options_changed()))
        halo = QHBoxLayout(); halo.addWidget(self.halo, 1); halo.addWidget(self.halo_auto)
        of.addRow('LEF halo (µm)', halo)
        self.port_halo = spin(0, 1000, 1); self.cell_halo = spin(0, 1000, 1)
        self.util = spin(0.3, 1, 0.01, 3); self.aspect = spin(3, 100, 0.5); self.gap = spin(20, 1000, 1)
        of.addRow('Port halo (µm)', self.port_halo); of.addRow('Cell halo (µm)', self.cell_halo)
        of.addRow('Die utilisation', self.util); of.addRow('Die aspect (w:h)', self.aspect)
        of.addRow('Seed gap (µm)', self.gap)
        self.wg_radius = spin(5, 1000, 1); of.addRow('Waveguide bend radius (µm)', self.wg_radius)
        self.die_area = QLineEdit(); self.die_area.setPlaceholderText('auto-sized; or xl,yl,xh,yh in µm')
        self.die_area.editingFinished.connect(self.commit_options); of.addRow('Die area', self.die_area)
        self.auto_orient = QCheckBox('Orient cells automatically')
        self.auto_orient.setToolTip('Apollo never rotates or mirrors a cell. When checked, each movable device whose '
                                    'orient parameter is "auto" is turned so its optical ports face the cells it '
                                    'connects to before placement. Explicit orientations and fixed cells are kept.')
        self.auto_orient.toggled.connect(self.options_changed); of.addRow('', self.auto_orient)
        for box in (self.halo, self.port_halo, self.cell_halo, self.util, self.aspect, self.gap, self.wg_radius):
            box.valueChanged.connect(self.options_changed)
        self.sections['netlist'] = Section('Netlist generation (verilog2yml)', options, self, 'netlist')
        lv.addWidget(self.sections['netlist'])
        self.inputs_state = note(''); lv.addWidget(self.inputs_state)
        self.generate_button = QPushButton('Generate netlist'); self.generate_button.clicked.connect(self.generate_netlist)
        self.generate_button.setToolTip('Run verilog2yml on the Verilog (generated from the schematic for a schematic cell).')
        lv.addWidget(self.generate_button)
        self.to_place = QPushButton('Continue to placement →'); self.to_place.clicked.connect(lambda: self.steps.setCurrentIndex(1))
        lv.addWidget(self.to_place); lv.addStretch()
        scroll = QScrollArea(); scroll.setWidget(left); scroll.setWidgetResizable(True); scroll.setMinimumWidth(300)
        right = QWidget(); rv = QVBoxLayout(right); rv.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout(); self.file_label = QLabel(); bar.addWidget(self.file_label, 1)
        self.import_button = QPushButton('Import…'); self.import_button.clicked.connect(self.import_input)
        self.import_button.setToolTip('Replace this source with the contents of a file from disk.')
        self.save_button = QPushButton('Save'); self.save_button.clicked.connect(self.save_file)
        self.save_button.setToolTip('Store the text in the project (undoable). Save the project to write it to disk.')
        self.revert_button = QPushButton('Revert'); self.revert_button.clicked.connect(self.revert_file)
        self.default_button = QPushButton('Restore default'); self.default_button.clicked.connect(self.restore_default)
        for b in (self.import_button, self.save_button, self.revert_button, self.default_button): bar.addWidget(b)
        rv.addLayout(bar)
        self.editor = QPlainTextEdit(); self.editor.setAccessibleName('Photonic source editor')
        self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.editor.setLineWrapMode(QPlainTextEdit.NoWrap); self.editor.textChanged.connect(self.text_changed)
        self.preview = ImageView(''); self.preview.setAccessibleName('Run file preview'); self.preview_gds = ''
        self.editor_stack = QStackedWidget(); self.editor_stack.addWidget(self.editor); self.editor_stack.addWidget(self.preview)
        rv.addWidget(self.editor_stack, 1)
        self.file_note = note(''); rv.addWidget(self.file_note)
        split.addWidget(scroll); split.addWidget(right); split.setStretchFactor(1, 1); split.setSizes([330, 800])
        return split

    def pick_folder(self, edit, title):
        path = QFileDialog.getExistingDirectory(self, title, edit.text())
        if path: edit.setText(path); self.commit_options()

    def load_options(self):
        rec = self.record()
        if not rec: return
        o = pj.options(rec); self.loading = True
        try:
            self.source_combo.setCurrentIndex(self.source_combo.findData(pj.design_source(self.project, self.cell(), rec)))
            self.lefdef.setText(o['lefdef']); self.cells.setText(o['cells'])
            self.halo_auto.setChecked(o['halo'] is None); self.halo.setEnabled(o['halo'] is not None)
            self.halo.setValue(o['halo'] or 0)
            for name in self.NUMBERS: getattr(self, name).setValue(float(o[name]))
            self.place_args.setText(o['place_args']); self.route_args.setText(o['route_args'])
            self.die_area.setText(o['die_area']); self.auto_orient.setChecked(bool(o['auto_orient']))
            tech = self.project['pdk']; photonic = tech.get('photonic', {})
            self.lefdef.setPlaceholderText(f'empty: the linked PDK ({tech["name"]})' if photonic else 'folder with <cell>.ports.json')
            self.cells.setPlaceholderText("empty: the linked PDK's cell layouts" if photonic.get('gds') else
                                          "folder with <cell>.gds (empty: LiDAR's own gdsfactory cells)")
            self.library_note.setText(
                f'Cells come from the linked PDK, {tech["name"]}. Choose a folder only to use another library.'
                if photonic else 'No photonic PDK is linked: link CORNERSTONE in Project settings → Switch project '
                'PDK, or choose a cell library folder.')
        finally:
            self.loading = False

    def widget_options(self):
        o = dict(lefdef=self.lefdef.text().strip(), cells=self.cells.text().strip(),
                 halo=None if self.halo_auto.isChecked() else self.halo.value(),
                 place_args=self.place_args.text().strip(), route_args=self.route_args.text().strip(),
                 die_area=self.die_area.text().strip(), auto_orient=self.auto_orient.isChecked())
        o.update({name: getattr(self, name).value() for name in self.NUMBERS})
        return o

    def source_chosen(self, index):
        source = self.source_combo.itemData(index)
        rec = self.record()
        if self.loading or not rec or source == pj.design_source(self.project, self.cell(), rec): return
        if self.job.running():
            self.fail('Wait for the running job to finish, or stop it, before switching the design source.')
        elif self.maybe_save():
            cid = self.cid
            if self.commit(lambda p: pj.set_source(p, cid, source),
                           'Use the '+pj.DESIGN_SOURCE_LABELS[source].lower()+' for the photonic flow'):
                self.append_log(f'{self.cell()["name"]}: the netlist, placement and routing now use the '
                                f'{pj.DESIGN_SOURCE_LABELS[source].lower()}.\n')
                self.dirty = False; self.load_editor(); self.refresh_steps()
                return
        self.load_options()   # cancelled or failed: show the source in use again

    def options_changed(self, *args):
        if not self.loading and self.cid: self.option_timer.start()

    def commit_options(self):
        """Fold the option fields into one project edit (spin boxes are debounced)."""
        self.option_timer.stop()
        rec = self.record()
        if self.loading or not rec: return True
        values = self.widget_options()
        if values == pj.options(rec): return True
        cid = self.cid
        return self.commit(lambda p: pj.record(p, cid)['options'].update(values), 'Edit photonic options')

    def file_chosen(self, item, previous=None):
        if self.loading or not item: return
        if item.data(Qt.UserRole) == self.current_file: return
        self.open_file(item.data(Qt.UserRole))

    def open_file(self, key):
        if not self.cid: return False
        if key != self.current_file and not self.maybe_save():
            self.sync_file_list(); self.fill_tree(); return False
        self.current_file = key
        self.sync_file_list(); self.steps.setCurrentIndex(0); self.load_editor()
        found = self.find_item(str(self.file_path(key))) if key.startswith('run:') else None
        if found:
            self.tree.blockSignals(True); self.tree.setCurrentItem(found); self.tree.blockSignals(False)
        return True

    def sync_file_list(self):
        self.loading = True
        try:
            for i in range(self.file_list.count()):
                if self.file_list.item(i).data(Qt.UserRole) == self.current_file:
                    self.file_list.setCurrentRow(i); break
            else:
                self.file_list.setCurrentItem(None); self.file_list.clearSelection()
        finally:
            self.loading = False

    def file_path(self, key):
        return self.work()/key[4:] if key.startswith('run:') else None

    def load_editor(self, keep_view=False):
        key, rec = self.current_file, self.record()
        if not rec or not key: return
        self.preview_gds = ''
        generated = key == 'verilog' and self.schematic()
        for b in (self.save_button, self.revert_button): b.setVisible(not generated)
        if key in pj.SOURCES:
            if generated:
                text, error = pj.verilog_source(self.project, self.cell(), rec)
                if error: text = '// The schematic is not a photonic netlist yet:\n// '+error+'\n'
            else:
                text = rec['sources'][key]
            self.read_only = generated
            if not (keep_view and self.editor.toPlainText() == text):
                self.loading = True; self.editor.setPlainText(text); self.loading = False
            self.editor_stack.setCurrentIndex(0); self.dirty = False
            self.editor.setPlaceholderText(f'No {pj.SOURCE_LABELS[key].lower()} yet. Write it here and Save, or Import a file.')
            note_text = ('Generated from the schematic: place and wire the photonic devices in the Design tab. '
                         'Placement attributes (orient, fixed, x, y, loss) are each device\'s PDK parameters.'
                         if generated else self.HINTS[key])
        else:
            path = self.file_path(key); suffix = path.suffix.lower(); self.read_only = True; self.dirty = False
            note_text = 'Written by the flow: read-only, and replaced the next time this step runs.'
            if suffix in self.IMAGE_TYPES and path.is_file():
                self.editor_stack.setCurrentIndex(1)
                pixmap = QPixmap(str(path))
                if pixmap.isNull(): self.preview.show_text(f'Could not load {path.name} as an image.')
                else: self.preview.show_pixmap(pixmap)
            elif suffix in self.LAYOUT_TYPES and path.is_file():
                self.editor_stack.setCurrentIndex(1); self.preview_layout(str(path))
            else:
                self.editor_stack.setCurrentIndex(0)
                text = ''
                try:
                    if not path.is_file(): text = f'{key[4:]} no longer exists; the step that wrote it ran again.'
                    elif path.stat().st_size > self.TEXT_LIMIT:
                        text = f'{path.name} is larger than {self.TEXT_LIMIT//(1024*1024)} MB; open it from the run folder.'
                    else:
                        data = path.read_bytes()
                        text = (f'{path.name} is a binary file and cannot be shown as text.' if b'\0' in data[:8192]
                                else data.decode('utf-8', errors='replace'))
                except OSError as exc:
                    text = f'Could not read {path.name}: {exc}'
                if not (keep_view and self.editor.toPlainText() == text):
                    self.loading = True; self.editor.setPlainText(text); self.loading = False
        self.editor.setReadOnly(self.read_only)
        self.file_note.setText(note_text); self.file_note.setVisible(True)
        self.import_button.setVisible(key in pj.SOURCES and not self.read_only)
        self.default_button.setVisible(key == 'picplace')
        self.update_file_label()

    def preview_layout(self, gds):
        try: png = self.cache_png(gds)
        except OSError as exc: self.preview.show_text(str(exc)); return
        self.preview_gds = gds
        if png.is_file(): self.preview.show_pixmap(QPixmap(str(png))); return
        self.preview.show_text(f'Rendering {Path(gds).name}…')
        self.render_gds(gds, png)

    def update_file_label(self):
        rec, key = self.record(), self.current_file
        if not rec or not key: return
        if key in pj.SOURCES:
            shown = f'{pj.SOURCE_LABELS[key]} · {self.source_names(rec)[key]}'
        else:
            shown = key[4:]
        self.file_label.setText(('● ' if self.dirty else '')+'<b>'+shown+'</b>'+(' · read-only' if self.read_only else ''))
        self.save_button.setEnabled(self.dirty); self.revert_button.setEnabled(self.dirty)

    def text_changed(self):
        if self.loading or self.read_only: return
        self.dirty = True; self.update_file_label()

    def save_file(self):
        """Commit the editor's text into the project (undoable)."""
        key = self.current_file
        if not self.dirty or not self.record() or key not in pj.SOURCES or self.read_only: return True
        text = self.editor.toPlainText()
        if key == 'picplace' and text.strip():
            try: pj.parse_picplace(text)
            except ValueError as exc: self.fail(str(exc)); return False
        cid = self.cid; self.dirty = False
        def edit(p): pj.record(p, cid)['sources'][key] = text
        if not self.commit(edit, 'Edit photonic '+pj.SOURCE_LABELS[key].lower()):
            self.dirty = True; self.update_file_label(); return False
        self.update_file_label()
        return True

    def revert_file(self):
        self.dirty = False; self.load_editor()

    def maybe_save(self):
        """Ask about the editor's uncommitted text; False cancels the caller's action."""
        self.commit_options()
        if not self.dirty or not self.record(): return True
        answer = QMessageBox.question(self, 'Photonics Design',
                                      f'Keep the changes to the {pj.SOURCE_LABELS[self.current_file].lower()}?',
                                      QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        if answer == QMessageBox.Save: return self.save_file()
        if answer == QMessageBox.Discard:
            self.dirty = False; self.load_editor(); return True
        return False

    def import_input(self):
        key = self.current_file
        if not self.record() or key not in pj.SOURCES: return
        path, _ = QFileDialog.getOpenFileName(self, 'Import '+pj.SOURCE_LABELS[key].lower(), '', self.FILE_FILTERS[key])
        if path: self.import_into(key, path)

    def import_into(self, key, path):
        try:
            text = Path(path).read_text(encoding='utf-8')
            if key == 'picplace': pj.parse_picplace(text)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            self.fail(f'Could not import {path}: {exc}'); return False
        rec = self.record()
        if (rec['sources'][key].strip() and rec['sources'][key] != text and
                QMessageBox.question(self, 'Photonics Design', f'Replace the {pj.SOURCE_LABELS[key].lower()} with {Path(path).name}?')
                != QMessageBox.Yes):
            return False
        cid = self.cid
        def edit(p): pj.record(p, cid)['sources'][key] = text
        if not self.commit(edit, 'Import photonic '+pj.SOURCE_LABELS[key].lower()): return False
        self.append_log(f'Imported {path} as the {pj.SOURCE_LABELS[key].lower()}\n')
        self.dirty = False
        if key == self.current_file: self.load_editor()
        return True

    def restore_default(self):
        if QMessageBox.question(self, 'Photonics Design', 'Replace the placer config with the default settings?') != QMessageBox.Yes:
            return
        cid = self.cid
        def edit(p): pj.record(p, cid)['sources']['picplace'] = pj.default_picplace_text()
        if self.commit(edit, 'Restore default placer config'):
            self.dirty = False; self.load_editor()

    def generate_netlist(self):
        if not self.prepare(): return
        rec = self.record(); folder = self.work()
        try: script, verilog = pj.netlist_script(self.settings(), self.project, self.cell(), folder, self.base())
        except (ValueError, OSError) as exc: self.fail(str(exc)); return
        source = pj.text_hash(verilog)
        self.launch(script, f'Generate {rec["design"]}.yml for {self.cell()["name"]}',
                    after=self.bind(self.netlist_done, folder=folder, source=source, design=rec['design']))

    def bind(self, fn, **context):
        """A job callback that only applies to the project and cell it was started for."""
        context.update(project_id=self.project['id'], cid=self.cid)
        return lambda code: fn(code, **context)

    def current(self, project_id, cid):
        return self.project['id'] == project_id and pj.find_cell(self.project, cid) is not None

    def netlist_done(self, code, folder, source, design, project_id, cid):
        out = Path(folder)/'inputs'/(design+'.yml')
        if code == 0 and self.current(project_id, cid) and out.is_file():
            text = out.read_text(encoding='utf-8')
            def edit(p):
                rec = pj.record(p, cid); rec['sources']['netlist'] = text; rec['netlist_from'] = source
            self.commit(edit, 'Generate photonic netlist')
        self.sync(force=True)

    # ------------------------------------------------------------ step 2: placement
    def build_place(self):
        page = QWidget(); v = QVBoxLayout(page)
        form = QFormLayout()
        self.place_args = QLineEdit(); self.place_args.setPlaceholderText('key=value overrides, e.g. target_density=0.3 basic_spacing=40')
        self.place_args.editingFinished.connect(self.commit_options)
        form.addRow('Placer overrides', self.place_args)
        holder = QWidget(); holder.setLayout(form); form.setContentsMargins(8, 0, 0, 0)
        self.sections['place'] = Section('Placement settings', holder, self, 'place')
        v.addWidget(self.sections['place'])
        row = QHBoxLayout()
        self.place_button = QPushButton('Run placement'); self.place_button.clicked.connect(self.run_placement)
        row.addWidget(self.place_button); self.place_state = QLabel(); self.place_state.setWordWrap(True)
        row.addWidget(self.place_state, 1)
        self.to_route = QPushButton('Continue to routing →'); self.to_route.clicked.connect(lambda: self.steps.setCurrentIndex(2))
        row.addWidget(self.to_route); v.addLayout(row)
        self.place_summary = QLabel(); v.addWidget(self.place_summary)
        self.iter_label = QLabel('Placement'); v.addWidget(self.iter_label)
        self.iter_view = ImageView('No placement yet.'); v.addWidget(self.iter_view, 1)
        self.iter_slider = QSlider(Qt.Horizontal); self.iter_slider.valueChanged.connect(self.show_iteration)
        self.iter_slider.setAccessibleName('Placement iteration')
        v.addWidget(self.iter_slider)
        v.addWidget(note('Drag the slider to step through Apollo\'s iterations. Wheel to zoom, drag to pan, double-click to fit.'))
        key = QLabel(' &nbsp; '.join(f'<span style="color:{c}">■</span> {t}' for t, c in PLACEMENT_KEY))
        key.setTextFormat(Qt.RichText); key.setWordWrap(True)
        key.setAccessibleName('Placement colors: ' + ', '.join(t for t, _ in PLACEMENT_KEY))
        v.addWidget(key)
        return page

    def run_placement(self):
        if not self.prepare(): return
        rec = json.loads(json.dumps(self.record()))  # the inputs this run used
        folder = self.work()
        try: script = pj.place_script(self.settings(), rec, folder)
        except (ValueError, OSError) as exc: self.fail(str(exc)); return
        self.launch(script, f'Place {self.cell()["name"]}', after=self.bind(self.place_done, folder=folder, rec=rec))

    def place_done(self, code, folder, rec, project_id, cid):
        if code == 0 and self.current(project_id, cid) and pj.gp_file(folder) is not None:
            view = pj.placement_view(rec, folder)
            def edit(p):
                pj.record(p, cid); cell = pj.find_cell(p, cid); views = cell.setdefault('photonic_views', {})
                views['Placement'] = view; views.pop('Routing', None)  # the old routing belongs to the old placement
            self.commit(edit, 'Bind photonic placement')
        self.sync(force=True)

    def show_placement(self):
        data = self.result
        pm = data['place'] if data else {}
        self.place_summary.setText(
            f'Est. crossings {fmt(pm.get("cr"), "%d")} · est. IL max {fmt(pm.get("il"), "%.3f")} dB · '
            f'HPWL {fmt(pm.get("hpwl"), "%.4g")} · {fmt(pm.get("t"), "%.0f")} s' if pm else '')
        images = data['images'] if data else []
        self.iter_slider.blockSignals(True)
        self.iter_slider.setRange(0, max(0, len(images)-1)); self.iter_slider.setValue(max(0, len(images)-1))
        self.iter_slider.setEnabled(len(images) > 1); self.iter_slider.blockSignals(False)
        self.show_iteration(self.iter_slider.value(), fit=True)

    def show_iteration(self, index, fit=False):
        images = self.result['images'] if self.result else []
        if not images:
            self.iter_label.setText('Placement'); self.iter_view.show_text('No placement plots yet.'); return
        path = images[min(index, len(images)-1)]
        self.iter_label.setText(f'Placement · {Path(path).stem} ({index+1}/{len(images)})')
        self.iter_view.show_pixmap(QPixmap(path), keep_zoom=not fit and self.iter_view.item is not None)

    # ------------------------------------------------------------ step 3: routing
    def build_route(self):
        page = QWidget(); v = QVBoxLayout(page)
        form = QFormLayout()
        self.cells = QLineEdit(); self.cells.setPlaceholderText('folder with <cell>.gds (empty: LiDAR\'s own gdsfactory cells)')
        self.cells.editingFinished.connect(self.commit_options)
        form.addRow('Cell layouts (GDS)', path_row(self.cells, 'Browse…', lambda: self.pick_folder(self.cells, 'Folder with <cell>.gds')))
        self.bend_radius = spin(0, 1000, 1, special='from netlist (wg_radius)')
        self.bend_radius.valueChanged.connect(self.options_changed)
        form.addRow('Bend radius (µm)', self.bend_radius)
        self.route_args = QLineEdit(); self.route_args.setPlaceholderText('e.g. --set dr.grid_resolution=3 --timeout 1800')
        self.route_args.editingFinished.connect(self.commit_options)
        form.addRow('Extra router args', self.route_args)
        holder = QWidget(); holder.setLayout(form); form.setContentsMargins(8, 0, 0, 0)
        self.sections['route'] = Section('Routing settings', holder, self, 'route')
        v.addWidget(self.sections['route'])
        row = QHBoxLayout()
        self.route_button = QPushButton('Run routing'); self.route_button.clicked.connect(self.run_routing)
        row.addWidget(self.route_button); self.route_state = QLabel(); self.route_state.setWordWrap(True)
        row.addWidget(self.route_state, 1); v.addLayout(row)
        self.route_summary = QLabel(); self.route_summary.setWordWrap(True); v.addWidget(self.route_summary)
        split = QSplitter(Qt.Horizontal)
        left = QWidget(); lv = QVBoxLayout(left); lv.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout(); self.gds_label = QLabel('Routed layout'); bar.addWidget(self.gds_label, 1)
        self.gds_reload = QPushButton('Re-render'); self.gds_reload.clicked.connect(lambda: self.show_gds(force=True))
        bar.addWidget(self.gds_reload); lv.addLayout(bar)
        self.gds_view = ImageView('No routed layout yet.'); lv.addWidget(self.gds_view, 1)
        right = QWidget(); rv = QVBoxLayout(right); rv.setContentsMargins(0, 0, 0, 0)
        self.net_label = QLabel('Nets'); rv.addWidget(self.net_label)
        self.nets = QTableWidget(0, len(flow.NET_COLUMNS)); self.nets.setHorizontalHeaderLabels(flow.NET_COLUMNS)
        self.nets.setEditTriggers(QAbstractItemView.NoEditTriggers); self.nets.setSortingEnabled(True)
        self.nets.verticalHeader().hide(); self.nets.horizontalHeader().setStretchLastSection(True)
        rv.addWidget(self.nets, 1)
        split.addWidget(left); split.addWidget(right); split.setStretchFactor(0, 3); split.setStretchFactor(1, 2)
        v.addWidget(split, 1)
        return page

    def run_routing(self):
        if not self.prepare(): return
        rec = json.loads(json.dumps(self.record())); folder = self.work()
        try: script = pj.route_script(self.settings(), self.project, rec, folder, self.base())
        except (ValueError, OSError) as exc: self.fail(str(exc)); return
        self.launch(script, f'Route {self.cell()["name"]}', after=self.bind(self.route_done, folder=folder, rec=rec))

    def route_done(self, code, folder, rec, project_id, cid):
        if code == 0 and self.current(project_id, cid) and (Path(folder)/'route'/'route.json').is_file():
            view = pj.routing_view(self.project, rec, folder)
            def edit(p):
                pj.record(p, cid); pj.find_cell(p, cid).setdefault('photonic_views', {})['Routing'] = view
            self.commit(edit, 'Bind photonic routing')
        self.sync(force=True)

    def show_routing(self):
        data = self.result
        r = (data or {}).get('route') or {}
        if r and 'num_nets' in r:
            cp = r.get('critical_path') or {}
            text = (f'Status {r.get("status", "-")} · routed {r.get("num_routed", 0)}/{r["num_nets"]} nets '
                    f'({fmt(100*r["routability"] if r.get("routability") is not None else None, "%.1f")} %) · '
                    f'abandoned {fmt(r.get("abandoned"), "%d")} · tight bends {fmt(r.get("tight_bends"), "%d")} · '
                    f'{fmt(r.get("runtime_route_s"), "%.0f")} s')
            if cp: text += f' · critical path {len(cp.get("nets", []))} nets, IL max {cp.get("il_max_db", "-")} dB'
        else:
            text = f'Status {r["status"]}' if r.get('status') else ''
        self.route_summary.setText(text)
        rows = flow.net_rows(data) if data else []
        self.nets.setSortingEnabled(False); self.nets.setRowCount(0)
        for values in rows:
            row = self.nets.rowCount(); self.nets.insertRow(row)
            for col, value in enumerate(values):
                self.nets.setItem(row, col, numeric_item(value))
        self.nets.setSortingEnabled(True); self.nets.resizeColumnsToContents()
        self.net_label.setText(f'Nets ({len(rows)})' if rows else 'Nets')
        self.show_gds()

    def cache_png(self, gds):
        stat = os.stat(gds)
        key = hashlib.sha256(f'{gds}|{stat.st_mtime_ns}|{stat.st_size}'.encode()).hexdigest()[:20]
        folder = Path(tempfile.gettempdir())/'icstudio-photonics'; folder.mkdir(parents=True, exist_ok=True)
        return folder/(key+'.png')

    def show_gds(self, force=False):
        gds = self.result['gds'] if self.result else ''
        self.gds_reload.setEnabled(bool(gds))
        if not gds:
            self.gds_label.setText('Routed layout'); self.gds_view.show_text('No routed layout yet.'); return
        self.gds_label.setText('Routed layout · route/routed.gds')
        try: png = self.cache_png(gds)
        except OSError as exc: self.gds_view.show_text(str(exc)); return
        if png.is_file() and not force:
            self.gds_view.show_pixmap(QPixmap(str(png))); return
        self.gds_view.show_text('Rendering routed.gds…')
        self.render_gds(gds, png, force)

    def render_gds(self, gds, png, force=False):
        """Render in the background; gds_ready updates every view that shows this GDS."""
        if gds in self.gds_pending: return
        if force and png.is_file():
            try: png.unlink()
            except OSError: pass
        self.gds_pending.add(gds)
        task = GdsRender(gds, str(png)); task.signals.ready.connect(self.gds_ready)
        QThreadPool.globalInstance().start(task)

    def gds_ready(self, gds, png, error):
        self.gds_pending.discard(gds)
        views = [v for v, shown in ((self.gds_view, self.result['gds'] if self.result else ''),
                                    (self.preview, self.preview_gds)) if shown == gds]
        for view in views:
            if error: view.show_text('Could not render the GDS: '+error)
            else: view.show_pixmap(QPixmap(png))

    # ------------------------------------------------------------ state
    def refresh_steps(self):
        cell, rec = self.cell(), self.record()
        if not rec: self.update_enabled(); return
        folder = self.work()
        origin = 'schematic' if self.schematic() else 'Verilog'
        self.title.setText(f'<b>{cell["name"]}</b> &nbsp; <span style="color:gray">photonic cell from its {origin} · design '
                           f'{rec["design"]} · {self.project["name"]}</span>')
        self.states = states = pj.states(self.project, cell, folder)
        if states['inputs'] == MISSING and self.schematic():
            _, error = pj.verilog_source(self.project, cell, rec)
            self.inputs_state.setText(error or self.MESSAGES['inputs'][MISSING])
        for index, step in enumerate(pj.STEPS):
            self.steps.setTabText(index, self.STEP_TITLES[index]+self.MARKS.get(states[step], ''))
        if not (states['inputs'] == MISSING and self.schematic()):
            self.inputs_state.setText(self.MESSAGES['inputs'][states['inputs']])
        self.place_state.setText(self.MESSAGES['place'][states['place']])
        self.route_state.setText(self.MESSAGES['route'][states['route']])
        for i in range(self.file_list.count()):
            item = self.file_list.item(i); item.setText(self.source_label(item.data(Qt.UserRole), rec, cell))
        self.update_file_label()
        self.result = flow.load_result(folder)
        self.show_placement(); self.show_routing()
        self.update_enabled()

    def update_enabled(self):
        busy = self.job.running()
        self.import_project_button.setEnabled(not busy)
        self.schematic_button.setEnabled(bool(self.cell()))
        self.source_combo.setEnabled(not busy)
        tech = self.project['pdk']
        self.empty_text.setText(
            'Draw a photonic circuit in a cell\'s schematic with the devices of the linked '+tech['name']+' PDK; '
            'the cell then appears here for placement (Apollo) and routing (LiDAR).' if 'photonic' in tech else
            'Link a photonic PDK to draw photonic circuits: register CORNERSTONE in the Project Hub or PDK manager, '
            'then choose it in Project settings → Switch project PDK. Place and wire its devices in a cell\'s '
            'schematic; the cell then appears here for placement (Apollo) and routing (LiDAR).')
        root = Path(self.settings().root)
        self.engine_note.setText('' if (root/'place.sh').is_file() else
                                 f'ApolloFlow was not found at {root}. Set its folder in Tool setup.')
        rec = self.record()
        if not rec: return
        states = self.states or {}
        self.generate_button.setEnabled(not busy and states.get('inputs') != MISSING)
        self.place_button.setEnabled(not busy and states.get('place') != MISSING)
        self.route_button.setEnabled(not busy and states.get('route') != MISSING)
        self.to_place.setEnabled(states.get('inputs') == DONE)
        self.to_route.setEnabled(states.get('place') in (DONE, STALE))
        for w in (self.import_button, self.default_button):
            w.setEnabled(not busy)

    # ------------------------------------------------------------ setup
    def edit_setup(self):
        dialog = SetupDialog(self, self.settings())
        if dialog.exec() != QDialog.Accepted: return
        for key, value in dialog.settings().as_dict().items(): self.set_value('apolloflow/'+key, value)
        self.update_enabled()
        if dialog.check_requested: self.check_setup()

    def check_setup(self):
        self.launch(flow.check_script(self.settings()), 'Check WSL setup')

    # ------------------------------------------------------------ jobs
    def build_log(self):
        box = QWidget(); lv = QVBoxLayout(box); lv.setContentsMargins(0, 0, 0, 0)
        self.log = QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMaximumBlockCount(20000)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.log.setPlaceholderText('Output of netlist generation, placement and routing appears here.')
        self.sections['log'] = Section('Job log', self.log, self, 'log')
        self.sections['log'].toggled.connect(self.log_toggled)
        lv.addWidget(self.sections['log'], 1)
        bar = QHBoxLayout(); self.status = QLabel('Idle.'); bar.addWidget(self.status, 1)
        self.stop_button = QPushButton('Stop'); self.stop_button.setEnabled(False); self.stop_button.clicked.connect(self.job.stop)
        clear = QPushButton('Clear log'); clear.clicked.connect(self.log.clear)
        bar.addWidget(self.stop_button); bar.addWidget(clear); lv.addLayout(bar)
        self.log_box = box
        return box

    def log_toggled(self, on):
        """Give the log's space to the cell page while it is collapsed, and take it back."""
        split = getattr(self, 'right_split', None)
        if split is None: return
        sizes = split.sizes(); total = sum(sizes)
        if on:
            self.log_box.setMaximumHeight(16777215)  # QWIDGETSIZE_MAX
            log = max(getattr(self, 'log_height', 0), 160)
        else:
            # Header and status bar only (the box's own size hint is stale right after hiding the log).
            spacing = max(self.log_box.layout().spacing(), 0)
            collapsed = (self.sections['log'].header.sizeHint().height()+self.stop_button.sizeHint().height()
                         +3*spacing+8)
            if sizes[1] > collapsed: self.log_height = sizes[1]
            self.log_box.setMaximumHeight(collapsed); log = collapsed
        split.setSizes([max(total-log, 0), log])

    def prepare(self):
        """Before a step runs: a cell is selected and its edits are in the project."""
        if not self.record(): return False
        if self.dirty and not self.save_file(): return False
        return self.commit_options()

    def launch(self, script, label, after=None):
        try:
            self.job.start(self.settings(), script, label)
        except ValueError as exc:
            self.fail(str(exc)); return
        self.after = after; self.started = time.monotonic()
        self.status.setText('Running: '+label); self.stop_button.setEnabled(True); self.update_enabled()

    def job_finished(self, code, label):
        self.stop_button.setEnabled(False)
        elapsed = time.monotonic()-getattr(self, 'started', time.monotonic())
        self.status.setText(f'{label}: {"done" if code == 0 else "failed" if code > 0 else "stopped"} after {elapsed:.0f} s')
        after, self.after = self.after, None
        if after: after(code)
        self.update_enabled()

    def append_log(self, text):
        self.log.moveCursor(QTextCursor.End); self.log.insertPlainText(text); self.log.moveCursor(QTextCursor.End)

    def fail(self, message):
        self.status.setText(message)
        if hasattr(self.studio, 'error'): self.studio.error(message)
        else: QMessageBox.warning(self, 'Photonics Design', message)


def show(studio):
    studio.app_workspaces.setCurrentIndex(studio.app_workspaces.PHOTONICS)
    return studio.app_workspaces.photonics()


def open_cell(studio, cid, step=None):
    """Show a photonic cell in the Photonics Design tab (from the Design side)."""
    page = show(studio)
    if page.select_cell(cid) and step is not None: page.steps.setCurrentIndex(step)
    return page


# ---------------------------------------------------------------- Design tab: photonic cell views

STEP_OF_VIEW = dict(Netlist=0, Placement=1, Routing=2)


def view_rows(studio, cell):
    return pj.view_rows(studio.project, cell, pj.workdir(studio.jobs_dir, studio.project['id'], cell['id']))


def decorate_design_tree(studio):
    """Add each photonic cell's views next to its Schematic / Layout / Symbol views in the Design tree.

    The Design tree lists cells at the top level with ('cell', id) data and their views as
    children; photonic views carry ('photonic', id, step) and open that step in Photonics Design.
    """
    tree = getattr(studio, 'tree', None)
    if tree is None: return
    tree.setMinimumHeight(0)  # set below only while photonic views are shown
    cells = {c['id']: c for c in pj.photonic_cells(studio.project)}
    if not cells: return
    try:
        from .workspace import icon, palette
        mark = icon('cell', palette(getattr(studio, 'dark', True))['muted'])
    except Exception:
        mark = None
    shown = 0
    for i in range(tree.topLevelItemCount()):
        item = tree.topLevelItem(i); data = item.data(0, Qt.UserRole)
        cell = cells.get(data[1]) if isinstance(data, tuple) and len(data) > 1 and data[0] == 'cell' else None
        if cell is None or any((item.child(j).data(0, Qt.UserRole) or ('',))[0] == 'photonic' for j in range(item.childCount())):
            continue
        if '· photonic' not in item.text(0): item.setText(0, item.text(0)+'  · photonic')
        try: rows = view_rows(studio, cell)
        except (OSError, ValueError, KeyError): continue
        for name, state, detail in rows:
            child = QTreeWidgetItem(item, [f'Photonic {name.lower()} · {state}'])
            child.setData(0, Qt.UserRole, ('photonic', cell['id'], STEP_OF_VIEW[name]))
            child.setToolTip(0, (detail+'\n' if detail else '')+'Open in Photonics Design')
            if mark is not None: child.setIcon(0, mark)
        if item.isExpanded(): shown += len(rows)
    if shown:
        # The Design tree sizes itself for its own rows; make room for the views added here.
        visible = sum(1+(tree.topLevelItem(i).childCount() if tree.topLevelItem(i).isExpanded() else 0)
                      for i in range(tree.topLevelItemCount()))
        row = max(tree.sizeHintForRow(0) if tree.topLevelItemCount() else 0, 24)
        height = min((visible+1)*row+2*tree.frameWidth(), 420)
        tree.setMaximumHeight(max(tree.maximumHeight(), height)); tree.setMinimumHeight(min(height, 300))


def design_tree_clicked(studio, item):
    """True when the Design tree click was on a photonic view (handled here)."""
    data = item.data(0, Qt.UserRole) if item is not None else None
    if not (isinstance(data, tuple) and data and data[0] == 'photonic'): return False
    open_cell(studio, data[1], data[2])
    return True


def inspector_section(studio):
    """With a photonic cell open in Design and nothing selected, show its views in the inspector."""
    form = getattr(studio, 'form', None)
    if form is None or getattr(studio, 'selection', None) or getattr(studio, 'net', ''): return
    try: cell = studio.cell
    except StopIteration: return
    if not ('photonic' in cell or pj.is_schematic(studio.project, cell)): return
    from .workspace import Section as InspectorSection
    sections = getattr(studio, '_sections', {})
    section = InspectorSection('Photonic design', sections.get('Photonic design', True),
                               lambda on: sections.update({'Photonic design': on}))
    section.setObjectName('photonicInspector')
    rec = pj.cell_record(studio.project, cell)
    section.form.addRow('Design', QLabel(rec['design']))
    used = pj.design_source(studio.project, cell, rec)
    combo = QComboBox(); combo.setAccessibleName('Photonic design source')
    for key in pj.DESIGN_SOURCES: combo.addItem(pj.DESIGN_SOURCE_LABELS[key], key)
    combo.setCurrentIndex(combo.findData(used))
    combo.setToolTip('Which design the photonic netlist, placement and routing are made from. Both are kept.')
    cid = cell['id']
    def choose(index):
        source = combo.itemData(index)
        if source == used: return
        page = getattr(studio, '_photonics', None)   # only if Photonics Design was opened
        if page is not None and page.job.running():
            studio.error('Wait for the running photonics job to finish before switching the design source.')
            studio.refresh(); return
        if page is not None and page.cid == cid and not page.maybe_save():
            studio.refresh(); return
        try:
            studio.commit(lambda p: pj.set_source(p, cid, source),
                          'Use the '+pj.DESIGN_SOURCE_LABELS[source].lower()+' for the photonic flow')
        except (ValueError, OSError) as exc:
            studio.error(str(exc)); studio.refresh()
    combo.currentIndexChanged.connect(lambda i: QTimer.singleShot(0, lambda: choose(i)))
    section.form.addRow('Design source', combo)
    try: rows = view_rows(studio, cell)
    except (OSError, ValueError, KeyError) as exc: rows = [('Views', 'Unavailable', str(exc))]
    for name, state, detail in rows:
        text = QLabel(state+('\n'+detail if detail else '')); text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextSelectableByMouse); text.setAccessibleName(f'Photonic {name.lower()} view')
        section.form.addRow(name, text)
    explain = QLabel('This schematic is a photonic circuit: its optical nets are the waveguides Apollo places and '
                     'LiDAR routes. Run placement and routing in Photonics Design.' if used == 'schematic'
                     else 'The photonic flow uses this cell\'s own Verilog netlist, not its schematic. Edit the Verilog '
                     'and run placement and routing in Photonics Design, or switch the design source above.')
    explain.setWordWrap(True); section.form.addRow(explain)
    step = next((STEP_OF_VIEW[n] for n, s, _ in rows if s not in ('Current',)), 2)
    button = QPushButton('Open in Photonics Design'); button.setAccessibleName('Open this cell in Photonics Design')
    button.clicked.connect(lambda: open_cell(studio, cid, step))
    section.form.addRow(button)
    # Above a trailing stretch, when the inspector ends with one.
    last = form.itemAt(form.count()-1) if form.count() else None
    index = form.count()-1 if last is not None and last.spacerItem() is not None else form.count()
    if hasattr(form, 'insertWidget'): form.insertWidget(max(0, index), section)
    else: form.addRow(section)


def install(studio):
    studio.action(studio.task_menus['View'], 'Photonics Design', lambda: show(studio))
