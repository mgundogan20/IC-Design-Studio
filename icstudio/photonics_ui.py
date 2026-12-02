"""Photonics Design workspace: project-based photonic place and route.

Create or open a project, write or import its inputs (structural Verilog, Apollo netlist YAML,
placer config, cell library), then run Apollo placement and LiDAR routing for it, step by step.
The engine (ApolloFlow) runs inside WSL (see ``apolloflow.py``); each project keeps its inputs
and results in its own folder (see ``photonics.py``), read directly from disk.
"""
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import (QObject, QProcess, QRunnable, QThreadPool, QTimer, Qt, Signal, QCoreApplication,
                            QStandardPaths, QUrl)
from PySide6.QtGui import QPixmap, QTextCursor, QPainter, QFontDatabase, QDesktopServices
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit, QPushButton,
    QFileDialog, QDoubleSpinBox, QCheckBox, QPlainTextEdit, QTabWidget, QListWidget, QListWidgetItem,
    QAbstractItemView, QTableWidget, QTableWidgetItem, QSplitter, QSlider, QGraphicsView, QGraphicsScene,
    QGroupBox, QMessageBox, QDialog, QDialogButtonBox, QStackedWidget, QScrollArea)

from . import apolloflow as flow
from . import photonics as pj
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


class NewProjectDialog(QDialog):
    def __init__(self, parent, location):
        super().__init__(parent)
        self.setWindowTitle('New photonics project')
        form = QFormLayout(self)
        self.name = QLineEdit(); self.name.setPlaceholderText('e.g. Ring filter bank')
        self.location = QLineEdit(location)
        lefdef, cells = pj.default_library()
        self.lefdef = QLineEdit(lefdef); self.cells = QLineEdit(cells)
        for edit in (self.lefdef, self.cells): edit.setPlaceholderText('optional: import cell files later')
        self.folder = QLabel(); self.folder.setWordWrap(True)
        form.addRow('Project name', self.name)
        form.addRow('Location', path_row(self.location, 'Browse…', lambda: self.pick(self.location, 'Project location')))
        form.addRow('', self.folder)
        form.addRow(note('Cell library: the <cell>.ports.json files (cell sizes and ports, from gds2lefdef.py) '
                         'and the matching <cell>.gds files for the routed layout. You can change these '
                         'or import cell files into the project later.'))
        form.addRow('Cell ports (ports.json)', path_row(self.lefdef, 'Browse…', lambda: self.pick(self.lefdef, 'Folder with <cell>.ports.json')))
        form.addRow('Cell layouts (GDS)', path_row(self.cells, 'Browse…', lambda: self.pick(self.cells, 'Folder with <cell>.gds')))
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText('Create project')
        self.buttons.accepted.connect(self.accept); self.buttons.rejected.connect(self.reject)
        form.addRow(self.buttons)
        self.name.textChanged.connect(self.update_folder); self.location.textChanged.connect(self.update_folder)
        self.update_folder(); self.resize(620, self.sizeHint().height())

    def pick(self, edit, title):
        path = QFileDialog.getExistingDirectory(self, title, edit.text())
        if path: edit.setText(path)

    def update_folder(self):
        try:
            folder = Path(self.location.text().strip())/pj.slug(self.name.text())
            self.folder.setText('Creates '+str(folder)); ok = bool(self.location.text().strip())
        except ValueError:
            self.folder.setText('Enter a name.'); ok = False
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(ok)


class PhotonicsWorkspace(QWidget):
    FIELDS = tuple(SetupDialog.LABELS)
    STEP_TITLES = ('1 · Inputs', '2 · Placement', '3 · Routing')
    MARKS = {DONE: ' ✓', STALE: ' ↻', FAILED: ' ✗'}
    MESSAGES = dict(
        inputs={MISSING: 'Write or import the Verilog netlist, or import an Apollo netlist YAML.',
                READY: 'Verilog ready: generate the Apollo netlist from it.',
                DONE: 'Netlist ready. Continue to placement.',
                STALE: 'The Verilog changed after the netlist was generated: generate it again.'},
        place={MISSING: 'Needs the Apollo netlist and placer config from step 1.',
               READY: 'Ready to place.', DONE: 'Placed. Continue to routing.',
               STALE: 'The netlist or placer config changed after this placement: place again.',
               FAILED: 'Placement failed: see the job log and place/output.log.'},
        route={MISSING: 'Needs a placement from step 2.', READY: 'Ready to route.', DONE: 'Routed.',
               STALE: 'The placement changed after this routing: route again.',
               FAILED: 'Routing did not finish: see the job log and route/route.err.'})
    FILE_FILTERS = dict(verilog='Verilog (*.v *.sv);;All files (*)', netlist='YAML (*.yml *.yaml);;All files (*)',
                        picplace='JSON (*.json);;All files (*)')

    def __init__(self, studio=None):
        super().__init__()
        self.studio = studio
        self.setObjectName('photonicsWorkspace'); self.setAccessibleName('Photonics Design: photonic place and route')
        self.project = None; self.current_file = None; self.dirty = False; self.loading = False
        self.result = None; self.gds_pending = set(); self.after = None
        self.job = FlowJob(self); self.job.output.connect(self.append_log); self.job.finished.connect(self.job_finished)
        layout = QVBoxLayout(self)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.build_projects())
        right = QSplitter(Qt.Vertical)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.build_empty()); self.stack.addWidget(self.build_project())
        right.addWidget(self.stack); right.addWidget(self.build_log())
        right.setStretchFactor(0, 4); right.setStretchFactor(1, 1)
        split.addWidget(right); split.setStretchFactor(0, 0); split.setStretchFactor(1, 1); split.setSizes([240, 1000])
        layout.addWidget(split, 1)
        self.fill_projects()
        last = self.value('photonics/last')
        if last and Path(last, pj.PROJECT_FILE).is_file():
            self.open_project(last, quiet=True)
        self.update_enabled()

    # ------------------------------------------------------------ persistence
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

    def recent(self):
        try:
            paths = json.loads(self.value('photonics/projects', '[]'))
        except (TypeError, ValueError):
            paths = []
        return [str(p) for p in paths if isinstance(p, str)]

    def set_recent(self, paths):
        seen = []
        for p in paths:
            if p not in seen: seen.append(p)
        self.set_value('photonics/projects', json.dumps(seen))

    def default_location(self):
        docs = QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation) or str(Path.home())
        return self.value('photonics/location', str(Path(docs)/'Photonics Projects'))

    # ------------------------------------------------------------ projects panel
    def build_projects(self):
        box = QWidget(); v = QVBoxLayout(box); v.setContentsMargins(0, 0, 0, 0)
        v.addWidget(QLabel('<b>Projects</b>'))
        self.project_list = QListWidget(); self.project_list.setAccessibleName('Photonics projects')
        self.project_list.currentItemChanged.connect(self.project_chosen)
        v.addWidget(self.project_list, 1)
        self.new_button = QPushButton('New project…'); self.new_button.clicked.connect(self.new_project)
        self.open_button = QPushButton('Open project…'); self.open_button.clicked.connect(self.browse_project)
        self.forget_button = QPushButton('Remove from list'); self.forget_button.clicked.connect(self.forget_project)
        self.forget_button.setToolTip('Removes the project from this list. Its folder stays on disk.')
        for b in (self.new_button, self.open_button, self.forget_button): v.addWidget(b)
        v.addSpacing(12)
        setup = QPushButton('Tool setup…'); setup.clicked.connect(self.edit_setup); v.addWidget(setup)
        box.setMinimumWidth(200)
        return box

    def fill_projects(self):
        self.project_list.blockSignals(True); self.project_list.clear()
        current = str(self.project.folder) if self.project else None
        for path in self.recent():
            exists = Path(path, pj.PROJECT_FILE).is_file()
            name = Path(path).name
            if exists:
                try: name = pj.Project.open(path).name
                except ValueError: pass
            item = QListWidgetItem(name if exists else name+' (not found)')
            item.setData(Qt.UserRole, path); item.setToolTip(path)
            if not exists: item.setForeground(Qt.gray)
            self.project_list.addItem(item)
            if path == current: self.project_list.setCurrentItem(item)
        self.project_list.blockSignals(False)

    def project_chosen(self, item, previous=None):
        path = item.data(Qt.UserRole) if item else None
        if not path or (self.project and path == str(self.project.folder)): return
        if not self.open_project(path):
            self.fill_projects()  # restore the selection of the open project

    def new_project(self):
        if not self.maybe_save(): return
        dialog = NewProjectDialog(self, self.default_location())
        if dialog.exec() != QDialog.Accepted: return
        self.create_project(dialog.location.text().strip(), dialog.name.text(), dialog.lefdef.text().strip(),
                            dialog.cells.text().strip())

    def create_project(self, location, name, lefdef='', cells=''):
        try:
            project = pj.Project.create(location, name, lefdef, cells)
        except (ValueError, OSError) as exc:
            self.fail(str(exc)); return None
        self.set_value('photonics/location', str(location))
        self.open_project(project.folder, ask=False)
        self.append_log(f'Created project {project.name} in {project.folder}\n')
        return project

    def browse_project(self):
        if not self.maybe_save(): return
        path, _ = QFileDialog.getOpenFileName(self, 'Open photonics project', self.default_location(),
                                              f'Photonics project ({pj.PROJECT_FILE})')
        if path: self.open_project(Path(path).parent, ask=False)

    def open_project(self, folder, ask=True, quiet=False):
        if self.job.running():
            self.fail('Wait for the running job to finish, or stop it, before switching projects.'); return False
        if ask and not self.maybe_save(): return False
        try:
            project = pj.Project.open(folder)
        except ValueError as exc:
            if not quiet: self.fail(str(exc))
            return False
        self.project = project
        path = str(project.folder)
        self.set_recent([path, *self.recent()]); self.set_value('photonics/last', path)
        self.fill_projects()
        self.load_options()
        self.dirty = False; self.current_file = None
        self.file_list.setCurrentRow(0); self.select_file()
        self.stack.setCurrentIndex(1)
        self.refresh(); self.steps.setCurrentIndex(self.first_open_step())
        return True

    def close_project(self):
        self.project = None; self.current_file = None; self.dirty = False; self.result = None
        self.stack.setCurrentIndex(0); self.set_value('photonics/last', '')
        self.update_enabled()

    def forget_project(self):
        item = self.project_list.currentItem()
        if not item: return
        path = item.data(Qt.UserRole)
        if self.project and path == str(self.project.folder):
            if self.job.running() or not self.maybe_save(): return
            self.close_project()
        self.set_recent([p for p in self.recent() if p != path]); self.fill_projects()

    def first_open_step(self):
        states = self.project.states()
        for index, step in enumerate(pj.STEPS):
            if states[step] != DONE: return index
        return 2

    # ------------------------------------------------------------ project page
    def build_empty(self):
        page = QWidget(); v = QVBoxLayout(page); v.addStretch()
        title = QLabel('<h2>Photonics Design</h2>'); title.setAlignment(Qt.AlignCenter); v.addWidget(title)
        text = note('Place and route a photonic integrated circuit: create a project, write or import its netlist '
                    'and cell library, then run placement (Apollo) and routing (LiDAR).')
        text.setAlignment(Qt.AlignCenter); v.addWidget(text)
        row = QHBoxLayout(); row.addStretch()
        new = QPushButton('New project…'); new.clicked.connect(self.new_project); row.addWidget(new)
        open_ = QPushButton('Open project…'); open_.clicked.connect(self.browse_project); row.addWidget(open_)
        row.addStretch(); v.addLayout(row)
        self.engine_note = note(''); self.engine_note.setAlignment(Qt.AlignCenter); v.addWidget(self.engine_note)
        v.addStretch()
        return page

    def build_project(self):
        page = QWidget(); v = QVBoxLayout(page); v.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        self.title = QLabel(); self.title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        head.addWidget(self.title, 1)
        folder = QPushButton('Open folder'); folder.clicked.connect(self.open_folder); head.addWidget(folder)
        reload_ = QPushButton('Refresh'); reload_.clicked.connect(self.refresh); head.addWidget(reload_)
        v.addLayout(head)
        self.steps = QTabWidget(); self.steps.setAccessibleName('Project steps')
        self.steps.addTab(self.build_inputs(), self.STEP_TITLES[0])
        self.steps.addTab(self.build_place(), self.STEP_TITLES[1])
        self.steps.addTab(self.build_route(), self.STEP_TITLES[2])
        v.addWidget(self.steps, 1)
        return page

    def open_folder(self):
        if self.project: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.project.folder)))

    # ------------------------------------------------------------ step 1: inputs
    def build_inputs(self):
        split = QSplitter(Qt.Horizontal)
        left = QWidget(); lv = QVBoxLayout(left); lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(QLabel('Input files'))
        self.file_list = QListWidget(); self.file_list.setAccessibleName('Project input files')
        for key in ('verilog', 'netlist', 'picplace'):
            item = QListWidgetItem(key); item.setData(Qt.UserRole, key); self.file_list.addItem(item)
        self.file_list.currentItemChanged.connect(self.file_chosen)
        self.file_list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.setFixedHeight(sum(self.file_list.sizeHintForRow(i) for i in range(3))+2*self.file_list.frameWidth()+4)
        lv.addWidget(self.file_list)
        library = QGroupBox('Cell library'); lf = QFormLayout(library)
        self.lefdef = QLineEdit(); self.lefdef.setPlaceholderText('folder with <cell>.ports.json')
        self.lefdef.editingFinished.connect(self.save_options)
        lf.addRow('Cell ports', path_row(self.lefdef, 'Browse…', lambda: self.pick_folder(self.lefdef, 'Folder with <cell>.ports.json')))
        cells = QPushButton('Import cell files…'); cells.clicked.connect(self.import_cells)
        cells.setToolTip('Copy <cell>.ports.json and <cell>.gds files into the project\'s cells/ folder.')
        lf.addRow(cells)
        lv.addWidget(library)
        options = QGroupBox('Netlist generation (verilog2yml)'); of = QFormLayout(options)
        self.halo_auto = QCheckBox('Infer'); self.halo = spin(0, 1000, 1)
        self.halo_auto.toggled.connect(lambda on: (self.halo.setEnabled(not on), self.save_options()))
        halo = QHBoxLayout(); halo.addWidget(self.halo, 1); halo.addWidget(self.halo_auto)
        of.addRow('LEF halo (µm)', halo)
        self.port_halo = spin(0, 1000, 1); self.cell_halo = spin(0, 1000, 1)
        self.util = spin(0.3, 1, 0.01, 3); self.aspect = spin(3, 100, 0.5); self.gap = spin(20, 1000, 1)
        of.addRow('Port halo (µm)', self.port_halo); of.addRow('Cell halo (µm)', self.cell_halo)
        of.addRow('Die utilisation', self.util); of.addRow('Die aspect (w:h)', self.aspect)
        of.addRow('Seed gap (µm)', self.gap)
        for box in (self.halo, self.port_halo, self.cell_halo, self.util, self.aspect, self.gap):
            box.valueChanged.connect(self.save_options)
        lv.addWidget(options)
        self.inputs_state = note(''); lv.addWidget(self.inputs_state)
        self.generate_button = QPushButton('Generate netlist from Verilog'); self.generate_button.clicked.connect(self.generate_netlist)
        lv.addWidget(self.generate_button)
        self.to_place = QPushButton('Continue to placement →'); self.to_place.clicked.connect(lambda: self.steps.setCurrentIndex(1))
        lv.addWidget(self.to_place); lv.addStretch()
        scroll = QScrollArea(); scroll.setWidget(left); scroll.setWidgetResizable(True); scroll.setMinimumWidth(300)
        right = QWidget(); rv = QVBoxLayout(right); rv.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout(); self.file_label = QLabel(); bar.addWidget(self.file_label, 1)
        self.import_button = QPushButton('Import…'); self.import_button.clicked.connect(self.import_input)
        self.import_button.setToolTip('Replace this file with a copy of a file from disk.')
        self.save_button = QPushButton('Save'); self.save_button.clicked.connect(self.save_file)
        self.revert_button = QPushButton('Revert'); self.revert_button.clicked.connect(self.revert_file)
        self.default_button = QPushButton('Restore default'); self.default_button.clicked.connect(self.restore_default)
        for b in (self.import_button, self.save_button, self.revert_button, self.default_button): bar.addWidget(b)
        rv.addLayout(bar)
        self.editor = QPlainTextEdit(); self.editor.setAccessibleName('Input file editor')
        self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.editor.setLineWrapMode(QPlainTextEdit.NoWrap); self.editor.textChanged.connect(self.text_changed)
        rv.addWidget(self.editor, 1)
        self.file_note = note(''); rv.addWidget(self.file_note)
        split.addWidget(scroll); split.addWidget(right); split.setStretchFactor(1, 1); split.setSizes([330, 800])
        return split

    def pick_folder(self, edit, title):
        start = self.project.resolve(edit.text()) if self.project and edit.text() else str(self.project.folder if self.project else '')
        path = QFileDialog.getExistingDirectory(self, title, start)
        if path: edit.setText(self.project.relative(path) if self.project else path); self.save_options()

    def load_options(self):
        o = self.project.options; self.loading = True
        try:
            self.lefdef.setText(o.lefdef); self.cells.setText(o.cells)
            self.halo_auto.setChecked(o.halo is None); self.halo.setEnabled(o.halo is not None)
            self.halo.setValue(o.halo or 0)
            for name in ('port_halo', 'cell_halo', 'util', 'aspect', 'gap', 'bend_radius'):
                getattr(self, name).setValue(float(getattr(o, name)))
            self.place_args.setText(o.place_args); self.route_args.setText(o.route_args)
        finally:
            self.loading = False

    def save_options(self, *args):
        if self.loading or not self.project: return
        o = self.project.options
        o.lefdef = self.lefdef.text().strip(); o.cells = self.cells.text().strip()
        o.halo = None if self.halo_auto.isChecked() else self.halo.value()
        for name in ('port_halo', 'cell_halo', 'util', 'aspect', 'gap', 'bend_radius'):
            setattr(o, name, getattr(self, name).value())
        o.place_args = self.place_args.text().strip(); o.route_args = self.route_args.text().strip()
        try:
            self.project.save()
        except OSError as exc:
            self.fail('Could not save project.json: '+str(exc))

    def file_chosen(self, item, previous=None):
        if self.loading or not item: return
        if item.data(Qt.UserRole) == self.current_file: return
        if not self.maybe_save():
            self.loading = True; self.file_list.setCurrentItem(previous); self.loading = False; return
        self.select_file()

    def select_file(self):
        item = self.file_list.currentItem()
        self.current_file = item.data(Qt.UserRole) if item else None
        self.load_editor()

    def load_editor(self):
        key = self.current_file
        if not self.project or not key: return
        path = self.project.file(key)
        try:
            text = path.read_text(encoding='utf-8') if path.is_file() else ''
        except (OSError, UnicodeDecodeError) as exc:
            text = ''; self.fail(f'Could not read {path.name}: {exc}')
        self.loading = True
        self.editor.setPlainText(text); self.loading = False
        self.dirty = False
        hints = dict(verilog='Structural Verilog: one module, cells from the cell library, named connections. '
                             'Generate the Apollo netlist from it on the left.',
                     netlist='Apollo netlist YAML. Generated from the Verilog, or import one written elsewhere '
                             '(then the Verilog is optional).',
                     picplace='Apollo placer settings. "yaml_input" always points at the project netlist; '
                              'the placer overrides on the Placement step win over this file.')
        self.editor.setPlaceholderText(f'{path.name} does not exist yet. Write it here and Save, or Import a file.')
        self.file_note.setText(hints[key])
        self.default_button.setVisible(key == 'picplace')
        self.update_file_label()

    def update_file_label(self):
        if not self.project or not self.current_file: return
        path = self.project.file(self.current_file)
        self.file_label.setText(('● ' if self.dirty else '')+'<b>'+path.name+'</b>'+('' if path.is_file() else ' (new)'))
        self.save_button.setEnabled(self.dirty); self.revert_button.setEnabled(self.dirty)

    def text_changed(self):
        if self.loading: return
        self.dirty = True; self.update_file_label()

    def save_file(self):
        if not self.project or not self.current_file: return True
        key, text = self.current_file, self.editor.toPlainText()
        if key == 'picplace':
            try:
                if not isinstance(json.loads(text), dict): raise ValueError('expected a JSON object')
            except ValueError as exc:
                self.fail(f'picplace.json is not valid JSON: {exc}'); return False
        path = self.project.file(key)
        try:
            path.write_text(text, encoding='utf-8')
            if key == 'picplace': self.project.read_picplace()
        except (OSError, ValueError) as exc:
            self.fail(f'Could not save {path.name}: {exc}'); return False
        if key == 'picplace': self.load_editor()  # show it as normalised (yaml_input)
        self.dirty = False; self.update_file_label(); self.refresh()
        return True

    def revert_file(self):
        self.load_editor()

    def maybe_save(self):
        """Ask about unsaved editor changes; False cancels the caller's action."""
        if not self.dirty or not self.project: return True
        name = self.project.file(self.current_file).name
        answer = QMessageBox.question(self, 'Photonics Design', f'Save the changes to {name}?',
                                      QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        if answer == QMessageBox.Save: return self.save_file()
        if answer == QMessageBox.Discard:
            self.dirty = False; self.load_editor(); return True
        return False

    def import_input(self):
        if not self.project or not self.current_file: return
        key = self.current_file; target = self.project.file(key)
        path, _ = QFileDialog.getOpenFileName(self, 'Import '+target.name, str(self.project.folder), self.FILE_FILTERS[key])
        if not path: return
        self.import_into(key, path)

    def import_into(self, key, path):
        target = self.project.file(key)
        if (target.is_file() and Path(path).resolve() != target.resolve() and
                QMessageBox.question(self, 'Photonics Design', f'Replace {target.name} with {Path(path).name}?')
                != QMessageBox.Yes):
            return False
        try:
            self.project.import_file(key, path)
        except (OSError, ValueError) as exc:
            self.fail(str(exc)); return False
        self.append_log(f'Imported {path} as {target.name}\n')
        if key == self.current_file: self.load_editor()
        self.refresh(); return True

    def restore_default(self):
        if QMessageBox.question(self, 'Photonics Design', 'Replace picplace.json with the default placer settings?') != QMessageBox.Yes:
            return
        self.project.restore_picplace(); self.load_editor(); self.refresh()

    def import_cells(self):
        if not self.project: return
        paths, _ = QFileDialog.getOpenFileNames(self, 'Import cell files', str(self.project.folder),
                                                'Cell files (*.ports.json *.gds);;All files (*)')
        if not paths: return
        try:
            copied = self.project.import_cells(paths)
        except (OSError, ValueError) as exc:
            self.fail(str(exc)); return
        self.load_options(); self.append_log(f'Imported {len(copied)} cell files into {self.project.cell_folder}\n')

    def generate_netlist(self):
        if not self.prepare(): return
        try: script = self.project.netlist_script(self.settings())
        except ValueError as exc: self.fail(str(exc)); return
        self.launch(script, f'Generate {self.project.netlist.name} from {self.project.verilog.name}', after=self.step_done)

    # ------------------------------------------------------------ step 2: placement
    def build_place(self):
        page = QWidget(); v = QVBoxLayout(page)
        form = QFormLayout()
        self.place_args = QLineEdit(); self.place_args.setPlaceholderText('key=value overrides, e.g. target_density=0.3 basic_spacing=40')
        self.place_args.editingFinished.connect(self.save_options)
        form.addRow('Placer overrides', self.place_args)
        v.addLayout(form)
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
        return page

    def run_placement(self):
        if not self.prepare(): return
        try: script = self.project.place_script(self.settings())
        except ValueError as exc: self.fail(str(exc)); return
        self.launch(script, f'Place {self.project.name}', after=self.step_done)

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
        self.cells.editingFinished.connect(self.save_options)
        form.addRow('Cell layouts (GDS)', path_row(self.cells, 'Browse…', lambda: self.pick_folder(self.cells, 'Folder with <cell>.gds')))
        self.bend_radius = spin(0, 1000, 1, special='from netlist (wg_radius)')
        self.bend_radius.valueChanged.connect(self.save_options)
        form.addRow('Bend radius (µm)', self.bend_radius)
        self.route_args = QLineEdit(); self.route_args.setPlaceholderText('e.g. --set dr.grid_resolution=3 --timeout 1800')
        self.route_args.editingFinished.connect(self.save_options)
        form.addRow('Extra router args', self.route_args)
        v.addLayout(form)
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
        try: script = self.project.route_script(self.settings())
        except ValueError as exc: self.fail(str(exc)); return
        self.launch(script, f'Route {self.project.name}', after=self.step_done)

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
        digest = hashlib.sha256(f'{gds}|{stat.st_mtime_ns}|{stat.st_size}'.encode()).hexdigest()[:20]
        folder = Path(tempfile.gettempdir())/'icstudio-photonics'; folder.mkdir(parents=True, exist_ok=True)
        return folder/(digest+'.png')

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
        if gds in self.gds_pending: return
        self.gds_pending.add(gds)
        task = GdsRender(gds, str(png)); task.signals.ready.connect(self.gds_ready)
        QThreadPool.globalInstance().start(task)

    def gds_ready(self, gds, png, error):
        self.gds_pending.discard(gds)
        if not self.result or self.result['gds'] != gds: return
        if error: self.gds_view.show_text('Could not render the GDS: '+error)
        else: self.gds_view.show_pixmap(QPixmap(png))

    # ------------------------------------------------------------ state
    def refresh(self):
        if not self.project:
            self.update_enabled(); return
        if not self.project.folder.is_dir():
            self.fail(f'The project folder {self.project.folder} no longer exists.'); self.close_project(); return
        p = self.project
        self.title.setText(f'<b>{p.name}</b> &nbsp; <span style="color:gray">{p.folder}</span>')
        self.states = states = p.states()
        for index, step in enumerate(pj.STEPS):
            self.steps.setTabText(index, self.STEP_TITLES[index]+self.MARKS.get(states[step], ''))
        self.inputs_state.setText(self.MESSAGES['inputs'][states['inputs']])
        self.place_state.setText(self.MESSAGES['place'][states['place']])
        self.route_state.setText(self.MESSAGES['route'][states['route']])
        for i in range(self.file_list.count()):
            item = self.file_list.item(i); key = item.data(Qt.UserRole)
            label = dict((k, l) for k, l, _ in p.files())[key]; path = p.file(key)
            item.setText(f'{label} — {path.name}'+('' if path.is_file() else ' (none)'))
        self.update_file_label()
        self.result = p.result()
        self.show_placement(); self.show_routing()
        self.update_enabled()

    def update_enabled(self):
        busy = self.job.running()
        for w in (self.project_list, self.new_button, self.open_button, self.forget_button):
            w.setEnabled(not busy)
        root = Path(self.settings().root)
        self.engine_note.setText('' if (root/'place.sh').is_file() else
                                 f'ApolloFlow was not found at {root}. Set its folder in Tool setup.')
        if not self.project: return
        states = getattr(self, 'states', None) or self.project.states()
        self.generate_button.setEnabled(not busy and self.project.verilog.is_file())
        self.place_button.setEnabled(not busy and states['place'] != MISSING)
        self.route_button.setEnabled(not busy and states['route'] != MISSING)
        self.to_place.setEnabled(states['inputs'] == DONE)
        self.to_route.setEnabled(states['place'] in (DONE, STALE))
        for w in (self.import_button, self.default_button, self.editor):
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
        box = QGroupBox('Job log'); lv = QVBoxLayout(box)
        self.log = QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMaximumBlockCount(20000)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.log.setPlaceholderText('Output of netlist generation, placement and routing appears here.'); lv.addWidget(self.log)
        bar = QHBoxLayout(); self.status = QLabel('Idle.'); bar.addWidget(self.status, 1)
        self.stop_button = QPushButton('Stop'); self.stop_button.setEnabled(False); self.stop_button.clicked.connect(self.job.stop)
        clear = QPushButton('Clear log'); clear.clicked.connect(self.log.clear)
        bar.addWidget(self.stop_button); bar.addWidget(clear); lv.addLayout(bar)
        return box

    def prepare(self):
        """Before a step runs: a project is open and the editor's changes are on disk."""
        if not self.project: return False
        if self.dirty and not self.save_file(): return False
        self.save_options()
        return True

    def step_done(self, code):
        if not self.dirty: self.load_editor()
        self.refresh()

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
        if self.studio is not None and hasattr(self.studio, 'error'): self.studio.error(message)
        else: QMessageBox.warning(self, 'Photonics Design', message)

    def can_close(self):
        """Quit check: a running job and unsaved editor changes."""
        if self.job.running() and QMessageBox.question(
                self, 'Photonics Design', 'A photonics job is still running. Stop it and quit?') != QMessageBox.Yes:
            return False
        return self.maybe_save()


def show(studio):
    studio.app_workspaces.setCurrentIndex(studio.app_workspaces.PHOTONICS)
    return studio.app_workspaces.photonics()


def install(studio):
    studio.action(studio.task_menus['View'], 'Photonics Design', lambda: show(studio))
