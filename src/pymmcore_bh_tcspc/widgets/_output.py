"""The "Output" box: folder, base name and which files to save.

One instance serves both acquisition tabs of the control panel (image and
point measurement), so the folder, base name and file choices are the same
whichever tab is in front (owner's request, 10-14). A panel used on its own
(Plugins menu dock) builds a private instance inside its own layout; the
control panel hides those and hands both panels its shared one
(``set_output``). The shared box persists its values under the settings key
``output``; a panel with a private box keeps them in its own settings.
"""

from __future__ import annotations

from pathlib import Path

from qtpy.QtWidgets import QCheckBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLineEdit, QToolButton, QWidget

__all__ = ["OutputSettings"]

DEFAULT_FOLDER = Path.home() / "Documents" / "bh_tcspc"


class OutputSettings(QGroupBox):
    """Folder, base name and the .sdt / .npz / .spc check boxes."""

    SETTINGS_KEY = "output"

    def __init__(self, parent: QWidget | None = None, folder: str | Path = DEFAULT_FOLDER, base_name: str = "bh"):
        super().__init__("Output", parent)
        form = QFormLayout(self)
        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit(str(folder))
        dir_row.addWidget(self.dir_edit, 1)
        browse = QToolButton()
        browse.setText("...")
        browse.clicked.connect(self.browse)
        dir_row.addWidget(browse)
        dirw = QWidget()
        dirw.setLayout(dir_row)
        form.addRow("Folder", dirw)
        self.base_edit = QLineEdit(base_name)
        self.base_edit.setToolTip(
            "Files are named <base>_<timestamp>.sdt (all detectors in one file), ..._M<n>.npz / .spc per detector"
        )
        form.addRow("Base name", self.base_edit)
        self.save_sdt = QCheckBox(".sdt (BH format)")
        self.save_sdt.setChecked(True)
        self.save_sdt.setToolTip(
            "Image: SPCM's FIFO-image layout, 16-bit counts per pixel and time bin (clipped at 65535).\n"
            "Point: the decay histogram of every detector as SPCM saves a FIFO measurement (32-bit counts).\n"
            "Zipped like SPCM's files; one file for all detectors."
        )
        form.addRow("Save", self.save_sdt)
        self.save_npz = QCheckBox(".npz (full cube)")
        self.save_npz.setChecked(False)
        self.save_npz.setToolTip(
            "numpy archive per detector. Image: the full (Y, X, T) cube and the acquisition metadata.\n"
            "Point: histogram, intensity trace, park position, FCS curve and metadata."
        )
        form.addRow("", self.save_npz)
        self.save_spc = QCheckBox(".spc (raw FIFO events)")
        self.save_spc.setChecked(False)
        self.save_spc.setToolTip(
            "BH .spc format per detector: one header word (macro-time clock, routing bits, marker flag) "
            "followed by the raw 32-bit FIFO words (photons and markers), written while acquiring. "
            "Readable by SPCM's 'Convert FIFO files' and by SPC_init_phot_stream."
        )
        form.addRow("", self.save_spc)

    # ------------------------------------------------------------------ #
    def browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Output folder", self.dir_edit.text())
        if d:
            self.dir_edit.setText(d)

    @property
    def folder(self) -> Path:
        return Path(self.dir_edit.text())

    def base_name(self, fallback: str = "bh") -> str:
        return self.base_edit.text().strip() or fallback

    @property
    def any_file(self) -> bool:
        return self.save_sdt.isChecked() or self.save_npz.isChecked() or self.save_spc.isChecked()

    def set_running(self, running: bool) -> None:
        """Lock the file choices while a measurement that uses them runs (the folder may change)."""
        for w in (self.save_sdt, self.save_npz, self.save_spc):
            w.setEnabled(not running)

    # ------------------------------------------------------------------ #
    def settings_state(self) -> dict:
        return {
            "folder": self.dir_edit.text(),
            "base_name": self.base_edit.text(),
            "save_sdt": self.save_sdt.isChecked(),
            "save_npz": self.save_npz.isChecked(),
            "save_spc": self.save_spc.isChecked(),
        }

    def apply_settings_state(self, state: dict) -> None:
        if "folder" in state:
            self.dir_edit.setText(str(state["folder"]))
        if "base_name" in state:
            self.base_edit.setText(str(state["base_name"]))
        for key, chk in (("save_sdt", self.save_sdt), ("save_npz", self.save_npz), ("save_spc", self.save_spc)):
            if key in state:
                chk.setChecked(bool(state[key]))
