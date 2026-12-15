# math_channels_window.py
"""Window for creating and managing math channel operations."""

import ast
import functools
import sys
import types
import warnings
from PyQt5.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QComboBox,
                             QPushButton, QListWidget, QLabel, QGroupBox, QColorDialog, QListWidgetItem, QCheckBox,
                             QDialog, QLineEdit, QTextEdit, QDialogButtonBox, QMessageBox, QDoubleSpinBox, QSpinBox)
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPixmap, QIcon
import numpy as np
from scipy import signal, interpolate


# --- Custom operation expressions ---
# Custom expressions come from the user, but also from setup files, which get shared. Python's eval
# can't be truly sandboxed, so this only narrows what an expression can reach: no builtins beyond
# a few harmless ones, no dunder or private names, and a copy of numpy's public functions without
# its submodules (several of those, e.g. np.f2py, np.ma.core, np.ctypeslib, lead on to os,
# subprocess or ctypes) and without the functions that read or write files.
_NUMPY_EXCLUDED = {'load', 'save', 'savez', 'savez_compressed', 'savetxt', 'loadtxt', 'genfromtxt',
                   'fromfile', 'fromregex', 'memmap', 'test'}
# ndarray methods that write files
_BLOCKED_ATTRIBUTES = {'tofile', 'dump'}
_SAFE_BUILTINS = {'abs': abs, 'min': min, 'max': max, 'len': len, 'round': round, 'sum': sum,
                  'pow': pow, 'float': float, 'int': int, 'range': range}


def _public_namespace(module, exclude=()):
    """Copy a module's public non-module attributes into a plain namespace object."""
    return types.SimpleNamespace(**{
        name: value for name, value in vars(module).items()
        if not name.startswith('_') and name not in exclude and not isinstance(value, types.ModuleType)})


_expression_numpy = None


def _get_expression_numpy():
    """The numpy stand-in that custom expressions see as np (built on first use)."""
    global _expression_numpy
    if _expression_numpy is None:
        ns = _public_namespace(np, _NUMPY_EXCLUDED)
        ns.fft = _public_namespace(np.fft)
        ns.linalg = _public_namespace(np.linalg)
        ns.random = _public_namespace(np.random)
        _expression_numpy = ns
    return _expression_numpy


@functools.lru_cache(maxsize=64)
def compile_custom_expression(expression):
    """Check a custom operation expression and compile it.

    Raises ValueError with a message for the user if the expression is malformed or uses
    names it may not use.
    """
    if '__' in expression:
        raise ValueError("double-underscore names are not allowed")
    try:
        tree = ast.parse(expression.strip(), mode='eval')
    except SyntaxError as e:
        raise ValueError(f"syntax error: {e.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and (node.attr.startswith('_') or node.attr in _BLOCKED_ATTRIBUTES):
            raise ValueError(f"'.{node.attr}' is not allowed")
    return compile(tree, '<custom operation>', 'eval')


def evaluate_custom_expression(code, A, B=None):
    """Evaluate a compiled custom expression with only numpy and the channel data in scope."""
    namespace = {'__builtins__': _SAFE_BUILTINS, 'np': _get_expression_numpy(), 'A': A}
    namespace['numpy'] = namespace['np']
    if B is not None:
        namespace['B'] = B
    # A warning raised inside the expression (e.g. numpy's "invalid value in sqrt") is attributed
    # to the expression's frame, and displaying it fails with KeyError '__import__' because those
    # builtins are stripped. NaN and inf results are expected here anyway (drawn as gaps).
    with np.errstate(all='ignore'), warnings.catch_warnings():
        warnings.simplefilter('ignore')
        return eval(code, namespace)


def custom_result_to_samples(result, num_samples):
    """Turn a custom expression's result into one float per sample, or raise ValueError.

    The result has to line up with the time axis, or the plot, resampling and FFT code fail on it.
    """
    y = np.asarray(result)
    if y.dtype.kind == 'c':
        raise ValueError("result is complex; wrap the expression in np.abs() or np.real()")
    if y.dtype.kind not in 'biuf':
        raise ValueError(f"result is not numeric (got {type(result).__name__})")
    if y.size == 1:
        # A single value, like the RMS example in the dialog, is drawn as a flat line
        return np.full(num_samples, float(y.reshape(-1)[0]))
    if y.shape != (num_samples,):
        raise ValueError(f"result has shape {y.shape}; it must be a single value or "
                         f"{num_samples} samples, like A")
    return y.astype(float, copy=False)


class RefreshingComboBox(QComboBox):
    """A QComboBox that refreshes its contents before showing the popup."""

    def __init__(self, refresh_callback=None, parent=None):
        super().__init__(parent)
        self.refresh_callback = refresh_callback

    def showPopup(self):
        """Override to refresh contents before showing popup."""
        if self.refresh_callback:
            self.refresh_callback()
        super().showPopup()


class FilterConfigDialog(QDialog):
    """Dialog for configuring digital filter parameters."""

    def __init__(self, filter_type, parent=None, existing_config=None):
        """
        Args:
            filter_type: Type of filter ('Low-pass', 'High-pass', 'Band-pass', 'Band-stop')
            parent: Parent widget
            existing_config: Dictionary with existing filter config (for editing)
        """
        super().__init__(parent)
        self.filter_type = filter_type
        self.existing_config = existing_config
        self.setWindowTitle(f"Configure {filter_type} Filter")
        self.setModal(True)
        self.setup_ui()

    def setup_ui(self):
        """Setup the UI layout."""
        layout = QVBoxLayout()

        # Filter design type (Butterworth, Chebyshev)
        design_layout = QHBoxLayout()
        design_layout.addWidget(QLabel("Filter Design:"))
        self.design_combo = QComboBox()
        self.design_combo.addItems(['Butterworth', 'Chebyshev Type I'])
        design_layout.addWidget(self.design_combo)
        layout.addLayout(design_layout)

        # Filter order
        order_layout = QHBoxLayout()
        order_layout.addWidget(QLabel("Filter Order:"))
        self.order_spinbox = QSpinBox()
        self.order_spinbox.setRange(1, 10)
        self.order_spinbox.setValue(4)
        self.order_spinbox.setToolTip("Higher order = sharper cutoff, but more computation")
        order_layout.addWidget(self.order_spinbox)
        layout.addLayout(order_layout)

        # Frequency units selection
        units_layout = QHBoxLayout()
        units_layout.addWidget(QLabel("Frequency Units:"))
        self.units_combo = QComboBox()
        self.units_combo.addItems(['Hz', 'kHz', 'MHz', 'GHz'])
        self.units_combo.setCurrentText('MHz')  # Default to MHz
        self.units_combo.currentTextChanged.connect(self._update_frequency_labels)
        units_layout.addWidget(self.units_combo)
        layout.addLayout(units_layout)

        # Cutoff frequency (or frequencies for band-pass/stop)
        if self.filter_type in ['Band-pass', 'Band-stop']:
            # Two cutoff frequencies needed
            freq_layout1 = QHBoxLayout()
            self.freq_label1 = QLabel("Lower Cutoff (MHz):")
            freq_layout1.addWidget(self.freq_label1)
            self.cutoff_spinbox1 = QDoubleSpinBox()
            self.cutoff_spinbox1.setRange(0.001, 10000)
            self.cutoff_spinbox1.setValue(10.0)
            self.cutoff_spinbox1.setDecimals(3)
            self.cutoff_spinbox1.setSingleStep(1.0)
            freq_layout1.addWidget(self.cutoff_spinbox1)
            layout.addLayout(freq_layout1)

            freq_layout2 = QHBoxLayout()
            self.freq_label2 = QLabel("Upper Cutoff (MHz):")
            freq_layout2.addWidget(self.freq_label2)
            self.cutoff_spinbox2 = QDoubleSpinBox()
            self.cutoff_spinbox2.setRange(0.001, 10000)
            self.cutoff_spinbox2.setValue(100.0)
            self.cutoff_spinbox2.setDecimals(3)
            self.cutoff_spinbox2.setSingleStep(1.0)
            freq_layout2.addWidget(self.cutoff_spinbox2)
            layout.addLayout(freq_layout2)
        else:
            # Single cutoff frequency
            freq_layout = QHBoxLayout()
            self.freq_label1 = QLabel("Cutoff Frequency (MHz):")
            freq_layout.addWidget(self.freq_label1)
            self.cutoff_spinbox1 = QDoubleSpinBox()
            self.cutoff_spinbox1.setRange(0.001, 10000)
            self.cutoff_spinbox1.setValue(50.0)
            self.cutoff_spinbox1.setDecimals(3)
            self.cutoff_spinbox1.setSingleStep(1.0)
            freq_layout.addWidget(self.cutoff_spinbox1)
            layout.addLayout(freq_layout)

        # Chebyshev ripple (only shown for Chebyshev)
        ripple_layout = QHBoxLayout()
        self.ripple_label = QLabel("Passband Ripple (dB):")
        ripple_layout.addWidget(self.ripple_label)
        self.ripple_spinbox = QDoubleSpinBox()
        self.ripple_spinbox.setRange(0.01, 10.0)
        self.ripple_spinbox.setValue(0.5)
        self.ripple_spinbox.setDecimals(2)
        self.ripple_spinbox.setSingleStep(0.1)
        self.ripple_spinbox.setToolTip("Smaller values = flatter passband, but slower rolloff")
        ripple_layout.addWidget(self.ripple_spinbox)
        layout.addLayout(ripple_layout)

        # Show/hide ripple based on design type
        self.design_combo.currentTextChanged.connect(self._update_ripple_visibility)
        self._update_ripple_visibility()

        # Help text
        help_text = QLabel(
            f"{self.filter_type} filter will be applied to the signal.\n"
            "Cutoff frequency should be less than half the sample rate (Nyquist)."
        )
        help_text.setWordWrap(True)
        help_text.setStyleSheet("color: gray; font-size: 9pt;")
        layout.addWidget(help_text)

        # Buttons
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(self.validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

        self.setLayout(layout)

        # Load existing config if provided
        if self.existing_config:
            self._load_existing_config()

    def _update_ripple_visibility(self):
        """Show/hide ripple controls based on filter design type."""
        is_chebyshev = 'Chebyshev' in self.design_combo.currentText()
        self.ripple_label.setVisible(is_chebyshev)
        self.ripple_spinbox.setVisible(is_chebyshev)

    def _update_frequency_labels(self):
        """Update frequency labels when unit changes."""
        unit = self.units_combo.currentText()
        if self.filter_type in ['Band-pass', 'Band-stop']:
            self.freq_label1.setText(f"Lower Cutoff ({unit}):")
            self.freq_label2.setText(f"Upper Cutoff ({unit}):")
        else:
            self.freq_label1.setText(f"Cutoff Frequency ({unit}):")

    def _load_existing_config(self):
        """Load existing filter configuration into dialog."""
        if 'filter_design' in self.existing_config:
            index = self.design_combo.findText(self.existing_config['filter_design'])
            if index >= 0:
                self.design_combo.setCurrentIndex(index)

        if 'filter_order' in self.existing_config:
            self.order_spinbox.setValue(self.existing_config['filter_order'])

        # Load frequency unit if stored, otherwise default to MHz
        freq_unit = self.existing_config.get('freq_unit', 'MHz')
        unit_index = self.units_combo.findText(freq_unit)
        if unit_index >= 0:
            self.units_combo.setCurrentIndex(unit_index)

        # Load cutoff frequencies (stored in Hz, need to convert to display units)
        if 'cutoff_freq_hz' in self.existing_config:
            # Convert from Hz to display units
            unit_multipliers = {'Hz': 1, 'kHz': 1e3, 'MHz': 1e6, 'GHz': 1e9}
            multiplier = unit_multipliers.get(freq_unit, 1e6)

            if isinstance(self.existing_config['cutoff_freq_hz'], (list, tuple)):
                self.cutoff_spinbox1.setValue(self.existing_config['cutoff_freq_hz'][0] / multiplier)
                if hasattr(self, 'cutoff_spinbox2'):
                    self.cutoff_spinbox2.setValue(self.existing_config['cutoff_freq_hz'][1] / multiplier)
            else:
                self.cutoff_spinbox1.setValue(self.existing_config['cutoff_freq_hz'] / multiplier)
        elif 'cutoff_freq' in self.existing_config:
            # Legacy: cutoff_freq was in MHz
            if isinstance(self.existing_config['cutoff_freq'], (list, tuple)):
                self.cutoff_spinbox1.setValue(self.existing_config['cutoff_freq'][0])
                if hasattr(self, 'cutoff_spinbox2'):
                    self.cutoff_spinbox2.setValue(self.existing_config['cutoff_freq'][1])
            else:
                self.cutoff_spinbox1.setValue(self.existing_config['cutoff_freq'])

        if 'ripple_db' in self.existing_config:
            self.ripple_spinbox.setValue(self.existing_config['ripple_db'])

    def validate_and_accept(self):
        """Validate inputs before accepting."""
        # For band-pass/stop, ensure lower < upper
        if self.filter_type in ['Band-pass', 'Band-stop']:
            lower = self.cutoff_spinbox1.value()
            upper = self.cutoff_spinbox2.value()
            if lower >= upper:
                QMessageBox.warning(self, "Invalid Frequencies",
                                  "Lower cutoff must be less than upper cutoff.")
                return

        self.accept()

    def get_filter_config(self):
        """Get the filter configuration entered by the user.
        Frequencies are converted to Hz for internal use."""
        config = {
            'filter_design': self.design_combo.currentText(),
            'filter_order': self.order_spinbox.value(),
        }

        # Get frequency unit and convert to Hz
        freq_unit = self.units_combo.currentText()
        unit_multipliers = {'Hz': 1, 'kHz': 1e3, 'MHz': 1e6, 'GHz': 1e9}
        multiplier = unit_multipliers.get(freq_unit, 1e6)

        # Store the display unit for future editing
        config['freq_unit'] = freq_unit

        # Get cutoff frequency(s) and convert to Hz
        if self.filter_type in ['Band-pass', 'Band-stop']:
            freq1_hz = self.cutoff_spinbox1.value() * multiplier
            freq2_hz = self.cutoff_spinbox2.value() * multiplier
            config['cutoff_freq_hz'] = [freq1_hz, freq2_hz]
        else:
            freq_hz = self.cutoff_spinbox1.value() * multiplier
            config['cutoff_freq_hz'] = freq_hz

        # Get ripple for Chebyshev
        if 'Chebyshev' in self.design_combo.currentText():
            config['ripple_db'] = self.ripple_spinbox.value()

        return config


class TimeShiftConfigDialog(QDialog):
    """Dialog for configuring time shift parameters."""

    def __init__(self, parent=None, existing_config=None):
        """
        Args:
            parent: Parent widget
            existing_config: Dictionary with existing time shift config (for editing)
        """
        super().__init__(parent)
        self.existing_config = existing_config
        self.setWindowTitle("Configure Time Shift")
        self.setModal(True)
        self.setup_ui()

    def setup_ui(self):
        """Setup the UI layout."""
        layout = QVBoxLayout()

        # Shift unit selector (Samples or Nanoseconds)
        unit_layout = QHBoxLayout()
        unit_layout.addWidget(QLabel("Shift Unit:"))
        self.unit_combo = QComboBox()
        self.unit_combo.addItems(['Samples', 'Nanoseconds'])
        self.unit_combo.currentTextChanged.connect(self._update_unit_label)
        unit_layout.addWidget(self.unit_combo)
        layout.addLayout(unit_layout)

        # Shift amount
        shift_layout = QHBoxLayout()
        self.shift_label = QLabel("Shift Amount:")
        shift_layout.addWidget(self.shift_label)
        self.shift_spinbox = QDoubleSpinBox()
        self.shift_spinbox.setRange(-1000000, 1000000)
        self.shift_spinbox.setValue(0)
        self.shift_spinbox.setDecimals(3)
        self.shift_spinbox.setSingleStep(1.0)
        self.shift_spinbox.setToolTip("Positive = shift right (delay), Negative = shift left (advance)")
        shift_layout.addWidget(self.shift_spinbox)
        self.unit_label = QLabel("samples")
        shift_layout.addWidget(self.unit_label)
        layout.addLayout(shift_layout)

        # Interpolation checkbox
        interp_layout = QHBoxLayout()
        self.interpolate_checkbox = QCheckBox("Interpolate between samples")
        self.interpolate_checkbox.setChecked(True)
        self.interpolate_checkbox.setToolTip(
            "When checked, uses interpolation for sub-sample accurate shifts.\n"
            "When unchecked, rounds to nearest sample (faster but less accurate)."
        )
        interp_layout.addWidget(self.interpolate_checkbox)
        interp_layout.addStretch()
        layout.addLayout(interp_layout)

        # Help text
        help_text = QLabel(
            "Time shift moves the waveform in time:\n"
            "• Positive values: shift right (delay signal)\n"
            "• Negative values: shift left (advance signal)\n"
            "• Interpolation enables sub-sample accurate shifts\n"
            "• Shifted portions wrap around (circular shift)"
        )
        help_text.setWordWrap(True)
        help_text.setStyleSheet("color: gray; font-size: 9pt;")
        layout.addWidget(help_text)

        # Buttons
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

        self.setLayout(layout)

        # Load existing config if provided
        if self.existing_config:
            self._load_existing_config()

    def _update_unit_label(self):
        """Update the unit label based on selected unit type."""
        if self.unit_combo.currentText() == 'Samples':
            self.unit_label.setText("samples")
            self.shift_spinbox.setDecimals(0)
            self.shift_spinbox.setSingleStep(1.0)
        else:  # Nanoseconds
            self.unit_label.setText("ns")
            self.shift_spinbox.setDecimals(6)  # Allow very precise values like 0.0023 ns
            self.shift_spinbox.setSingleStep(0.001)

    def _load_existing_config(self):
        """Load existing time shift configuration into dialog."""
        if 'shift_unit' in self.existing_config:
            index = self.unit_combo.findText(self.existing_config['shift_unit'])
            if index >= 0:
                self.unit_combo.setCurrentIndex(index)

        if 'shift_amount' in self.existing_config:
            self.shift_spinbox.setValue(self.existing_config['shift_amount'])

        if 'interpolate' in self.existing_config:
            self.interpolate_checkbox.setChecked(self.existing_config['interpolate'])

    def get_shift_config(self):
        """Get the time shift configuration entered by the user."""
        return {
            'shift_unit': self.unit_combo.currentText(),
            'shift_amount': self.shift_spinbox.value(),
            'interpolate': self.interpolate_checkbox.isChecked()
        }


class CustomOperationDialog(QDialog):
    """Dialog for creating custom math operations."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add Custom Operation")
        self.setModal(True)
        self.setup_ui()

    def setup_ui(self):
        """Setup the UI layout."""
        layout = QVBoxLayout()

        # Name input
        name_layout = QHBoxLayout()
        name_layout.addWidget(QLabel("Operation Name:"))
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("e.g., RMS, Average, etc.")
        name_layout.addWidget(self.name_input)
        layout.addLayout(name_layout)

        # Expression input
        layout.addWidget(QLabel("Expression (use A for channel A, B for channel B):"))
        self.expression_input = QTextEdit()
        self.expression_input.setPlaceholderText(
            "Examples:\n"
            "- Single channel: np.sqrt(np.mean(A**2))\n"
            "- Two channel: (A + B) / 2\n"
            "- Complex: np.where(A > 0, A, 0)"
        )
        self.expression_input.setMaximumHeight(100)
        layout.addWidget(self.expression_input)

        # Help text
        help_text = QLabel(
            "Available functions: np (NumPy functions, plus np.fft, np.linalg and np.random)\n"
            "For single-channel ops, only use 'A'\n"
            "For two-channel ops, use both 'A' and 'B'\n"
            "The result must have one value per sample of A, or be a single value (drawn as a flat line)"
        )
        help_text.setWordWrap(True)
        help_text.setStyleSheet("color: gray; font-size: 9pt;")
        layout.addWidget(help_text)

        # Buttons
        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.accepted.connect(self.validate_and_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

        self.setLayout(layout)

    def validate_and_accept(self):
        """Validate inputs before accepting."""
        name = self.name_input.text().strip()
        expression = self.expression_input.toPlainText().strip()

        if not name:
            QMessageBox.warning(self, "Invalid Input", "Please enter an operation name.")
            return

        if not expression:
            QMessageBox.warning(self, "Invalid Input", "Please enter an expression.")
            return

        # Check if expression contains 'A'
        if 'A' not in expression:
            QMessageBox.warning(self, "Invalid Input", "Expression must contain 'A' for channel A.")
            return

        # Try the expression on test waveforms now, so a mistake shows up here rather than as a
        # flat channel and a console message once acquisition is running
        num_samples = 1000
        t = np.linspace(0, 20, num_samples)
        test_b = np.cos(t) if 'B' in expression else None
        try:
            code = compile_custom_expression(expression)
            result = evaluate_custom_expression(code, np.sin(t), test_b)
            custom_result_to_samples(result, num_samples)
        except Exception as e:
            QMessageBox.warning(self, "Invalid Expression", f"The expression can't be used:\n\n{e}")
            return

        self.accept()

    def get_operation_data(self):
        """Get the operation data entered by the user."""
        name = self.name_input.text().strip()
        expression = self.expression_input.toPlainText().strip()
        # Determine if it's a two-channel operation based on presence of 'B'
        is_two_channel = 'B' in expression
        return {
            'name': name,
            'expression': expression,
            'is_two_channel': is_two_channel
        }


class MathChannelsWindow(QWidget):
    """Window for creating mathematical operations between channels."""

    # Signal emitted when math channels are updated
    math_channels_changed = pyqtSignal()

    # Default colors for math channels (cycle through these)
    DEFAULT_COLORS = ['#00FFFF', '#FF00FF', '#FFFF00', '#00FF00', '#FF8000', '#FF0080']

    def __init__(self, main_window):
        super().__init__()
        self.main_window = main_window
        self.state = main_window.state

        # Storage for math channel definitions
        # Each entry: {'name': 'Math1', 'ch1': 0, 'ch2': 1, 'operation': '-', 'color': '#00FFFF'}
        self.math_channels = []
        self.next_color_index = 0  # Track which color to use next

        # Storage for custom operations
        # Each entry: {'name': 'RMS', 'expression': 'np.sqrt(np.mean(A**2))', 'is_two_channel': False}
        self.custom_operations = []

        # Storage for running min/max tracking
        # Dictionary: {math_channel_name: {'min': array, 'max': array}}
        self.running_minmax = {}

        # Last error reported for each math channel, so a failing channel prints once rather than
        # on every frame: {math_channel_name: message}
        self.math_errors = {}

        self.setWindowTitle("Math Channels")
        self.setGeometry(100, 100, 400, 500)

        self.setup_ui()

    @staticmethod
    def create_color_icon(color_string):
        """Create a colored square icon for the list item.

        Args:
            color_string: Hex color string like '#00FFFF'

        Returns:
            QIcon with a colored square
        """
        pixmap = QPixmap(16, 16)
        pixmap.fill(QColor(color_string))
        return QIcon(pixmap)

    def setup_ui(self):
        """Setup the UI layout."""
        layout = QVBoxLayout()

        # --- Channel Selection Group ---
        selection_group = QGroupBox("Create Math Channel")
        selection_layout = QVBoxLayout()

        # Channel A selector
        ch_a_layout = QHBoxLayout()
        ch_a_layout.addWidget(QLabel("Channel A:"))
        self.channel_a_combo = RefreshingComboBox(refresh_callback=self.update_channel_list)
        ch_a_layout.addWidget(self.channel_a_combo)
        selection_layout.addLayout(ch_a_layout)

        # Operation selector
        op_layout = QHBoxLayout()
        op_layout.addWidget(QLabel("Operation:"))
        self.operation_combo = QComboBox()
        self.populate_operations()  # This now sets max visible items dynamically
        op_layout.addWidget(self.operation_combo)
        selection_layout.addLayout(op_layout)

        # Custom operation buttons
        custom_op_layout = QHBoxLayout()
        self.add_custom_op_button = QPushButton("Add Custom Operation")
        self.add_custom_op_button.clicked.connect(self.add_custom_operation)
        custom_op_layout.addWidget(self.add_custom_op_button)

        self.remove_custom_op_button = QPushButton("Remove Custom Operation")
        self.remove_custom_op_button.clicked.connect(self.remove_custom_operation)
        self.remove_custom_op_button.setEnabled(False)  # Initially disabled
        custom_op_layout.addWidget(self.remove_custom_op_button)
        selection_layout.addLayout(custom_op_layout)

        # Channel B selector
        ch_b_layout = QHBoxLayout()
        self.channel_b_label = QLabel("Channel B:")
        ch_b_layout.addWidget(self.channel_b_label)
        self.channel_b_combo = RefreshingComboBox(refresh_callback=self.update_channel_list)
        ch_b_layout.addWidget(self.channel_b_combo)
        selection_layout.addLayout(ch_b_layout)

        # Result preview label
        self.preview_label = QLabel("Result: CH? - CH?")
        self.preview_label.setAlignment(Qt.AlignCenter)
        selection_layout.addWidget(self.preview_label)

        # Add and Replace buttons
        add_replace_layout = QHBoxLayout()
        self.add_button = QPushButton("Add Math Channel")
        self.add_button.clicked.connect(self.add_math_channel)
        add_replace_layout.addWidget(self.add_button)

        self.replace_button = QPushButton("Replace Selected")
        self.replace_button.clicked.connect(self.replace_math_channel)
        self.replace_button.setEnabled(False)  # Initially disabled
        add_replace_layout.addWidget(self.replace_button)
        selection_layout.addLayout(add_replace_layout)

        selection_group.setLayout(selection_layout)
        layout.addWidget(selection_group)

        # --- Active Math Channels List ---
        list_group = QGroupBox("Active Math Channels")
        list_layout = QVBoxLayout()

        self.math_list = QListWidget()
        list_layout.addWidget(self.math_list)

        # Buttons layout - Row 1
        buttons_layout_1 = QHBoxLayout()
        self.remove_button = QPushButton("Remove Selected")
        self.remove_button.clicked.connect(self.remove_math_channel)
        self.remove_button.setEnabled(False)  # Initially disabled
        buttons_layout_1.addWidget(self.remove_button)

        self.remove_all_button = QPushButton("Remove All")
        self.remove_all_button.clicked.connect(self.remove_all_math_channels)
        buttons_layout_1.addWidget(self.remove_all_button)

        self.color_button = QPushButton("Change Color")
        self.color_button.clicked.connect(self.change_color)
        self.color_button.setEnabled(False)  # Initially disabled
        buttons_layout_1.addWidget(self.color_button)
        list_layout.addLayout(buttons_layout_1)

        # Buttons layout - Row 2
        buttons_layout_2 = QHBoxLayout()
        self.displayed_button = QCheckBox("Displayed")
        self.displayed_button.setChecked(True)
        self.displayed_button.clicked.connect(self.toggle_displayed)
        self.displayed_button.setEnabled(False)  # Initially disabled until a math channel is selected
        buttons_layout_2.addWidget(self.displayed_button)

        self.measure_button = QCheckBox("Use for Measurements Menu")
        self.measure_button.setChecked(False)
        self.measure_button.clicked.connect(self.toggle_use_for_measurements)
        self.measure_button.setEnabled(False)  # Initially disabled until a math channel is selected
        buttons_layout_2.addWidget(self.measure_button)
        list_layout.addLayout(buttons_layout_2)

        # Buttons layout - Row 3
        buttons_layout_3 = QHBoxLayout()
        self.fft_button = QCheckBox("Use for FFT")
        self.fft_button.setChecked(False)
        self.fft_button.clicked.connect(self.toggle_use_for_fft)
        self.fft_button.setEnabled(False)  # Initially disabled until a math channel is selected
        buttons_layout_3.addWidget(self.fft_button)
        list_layout.addLayout(buttons_layout_3)

        # Buttons layout - Row 4 (Reference waveforms)
        buttons_layout_4 = QHBoxLayout()
        self.take_reference_button = QPushButton("Take Reference Waveform")
        self.take_reference_button.clicked.connect(self.take_reference_waveform)
        self.take_reference_button.setEnabled(False)  # Initially disabled until a math channel is selected
        buttons_layout_4.addWidget(self.take_reference_button)

        self.show_reference_button = QCheckBox("Show Reference Waveform")
        self.show_reference_button.setChecked(False)
        self.show_reference_button.clicked.connect(self.toggle_reference_visibility)
        self.show_reference_button.setEnabled(False)  # Initially disabled until a math channel is selected
        buttons_layout_4.addWidget(self.show_reference_button)
        list_layout.addLayout(buttons_layout_4)

        list_group.setLayout(list_layout)
        layout.addWidget(list_group)

        # Close button at the bottom
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        layout.addWidget(self.close_button)

        self.setLayout(layout)

        # Connect signals for preview update
        self.channel_a_combo.currentIndexChanged.connect(self.update_preview)
        self.channel_b_combo.currentIndexChanged.connect(self.update_preview)
        self.operation_combo.currentIndexChanged.connect(self.on_operation_changed)

        # Connect list selection change to enable/disable buttons
        self.math_list.itemSelectionChanged.connect(self.update_button_states)

    def update_channel_list(self):
        """Update the available channels in the combo boxes."""
        # Save current selections
        current_a_data = self.channel_a_combo.currentData()
        current_b_data = self.channel_b_combo.currentData()

        self.channel_a_combo.clear()
        self.channel_b_combo.clear()

        num_channels = self.state.num_board * self.state.num_chan_per_board

        # Add regular channels and track available (non-disabled) indices
        available_channels = []
        for i in range(num_channels):
            board = i // self.state.num_chan_per_board
            chan = i % self.state.num_chan_per_board
            channel_name = f"Board {board} Channel {chan}"

            # Check if this channel should be disabled
            is_disabled = chan == 1 and not self.state.dotwochannel[board]

            # Only add non-disabled channels
            if not is_disabled:
                self.channel_a_combo.addItem(channel_name, i)
                self.channel_b_combo.addItem(channel_name, i)
                available_channels.append(i)

        # Add reference channels if they exist
        if len(self.main_window.reference_data) > 0:
            separator_pos = self.channel_a_combo.count()
            self.channel_a_combo.insertSeparator(separator_pos)
            self.channel_b_combo.insertSeparator(separator_pos)

            for ref_idx in sorted(self.main_window.reference_data.keys()):
                board = ref_idx // self.state.num_chan_per_board
                chan = ref_idx % self.state.num_chan_per_board
                ref_identifier = f"Ref{ref_idx}"  # Use string identifier like "Ref0", "Ref1"
                ref_display_name = f"📌 Ref Board {board} Channel {chan}"
                self.channel_a_combo.addItem(ref_display_name, ref_identifier)
                self.channel_b_combo.addItem(ref_display_name, ref_identifier)

        # Add separator if there are math channels
        if len(self.math_channels) > 0:
            separator_pos = self.channel_a_combo.count()
            self.channel_a_combo.insertSeparator(separator_pos)
            self.channel_b_combo.insertSeparator(separator_pos)

            # Add math channels (use string identifier to distinguish from regular channels)
            for math_def in self.math_channels:
                math_name = math_def['name']
                self.channel_a_combo.addItem(f"🔢 {math_name}", math_name)  # Use string as data
                self.channel_b_combo.addItem(f"🔢 {math_name}", math_name)

        # Restore previous selections if they still exist and are not disabled
        restored_a = False
        restored_b = False

        if current_a_data is not None:
            # Check if the previous selection was a disabled channel
            if not self.uses_disabled_channel(current_a_data):
                index_a = self.channel_a_combo.findData(current_a_data)
                if index_a >= 0:
                    self.channel_a_combo.setCurrentIndex(index_a)
                    restored_a = True

        if current_b_data is not None:
            # Check if the previous selection was a disabled channel
            if not self.uses_disabled_channel(current_b_data):
                index_b = self.channel_b_combo.findData(current_b_data)
                if index_b >= 0:
                    self.channel_b_combo.setCurrentIndex(index_b)
                    restored_b = True

        # Set defaults to first and next available channels if not restored
        if not restored_a and len(available_channels) > 0:
            # Channel A defaults to first available
            index_a = self.channel_a_combo.findData(available_channels[0])
            if index_a >= 0:
                self.channel_a_combo.setCurrentIndex(index_a)

        if not restored_b and len(available_channels) > 1:
            # Channel B defaults to second available
            index_b = self.channel_b_combo.findData(available_channels[1])
            if index_b >= 0:
                self.channel_b_combo.setCurrentIndex(index_b)

        self.update_preview()

    def populate_operations(self):
        """Populate the operations combo box with built-in and custom operations."""
        self.operation_combo.clear()

        # Two-channel operations
        self.operation_combo.addItems(['A-B', 'A+B', 'A*B', 'A/B', 'min(A,B)', 'max(A,B)'])

        # Add separator
        self.operation_combo.insertSeparator(6)
        self.operation_combo.addItem('--- Single Channel ---')
        self.operation_combo.model().item(7).setEnabled(False)  # Make it non-selectable

        # Single-channel operations
        self.operation_combo.addItems(['Invert', 'Abs', 'Square', 'Sqrt', 'Log', 'Exp',
                                       'Integrate', 'Differentiate', 'Envelope', 'Smooth', 'Minimum', 'Maximum',
                                       'AC Coupling'])

        # Add separator for filters
        filter_separator_idx = self.operation_combo.count()
        self.operation_combo.insertSeparator(filter_separator_idx)
        self.operation_combo.addItem('--- Digital Filters ---')
        self.operation_combo.model().item(filter_separator_idx + 1).setEnabled(False)  # Make it non-selectable

        # Filter operations
        self.operation_combo.addItems(['Low-pass', 'High-pass', 'Band-pass', 'Band-stop', 'Time Shift'])

        # Add custom operations if any
        if self.custom_operations:
            separator_idx = self.operation_combo.count()
            self.operation_combo.insertSeparator(separator_idx)
            self.operation_combo.addItem('--- Custom Operations ---')
            self.operation_combo.model().item(separator_idx + 1).setEnabled(False)  # Make it non-selectable

            for custom_op in self.custom_operations:
                self.operation_combo.addItem(custom_op['name'])

        # Set max visible items to show all operations without scrolling
        self.operation_combo.setMaxVisibleItems(self.operation_combo.count())

    def is_two_channel_operation(self, operation):
        """Check if an operation requires two channels.

        Args:
            operation: The operation string

        Returns:
            True if operation requires two channels, False otherwise
        """
        two_channel_ops = ['A-B', 'A+B', 'A*B', 'A/B', 'min(A,B)', 'max(A,B)',
                          '-', '+', '*', '/']  # Include old format for backward compatibility

        # Filter operations are single-channel
        filter_ops = ['Low-pass', 'High-pass', 'Band-pass', 'Band-stop']
        if operation in filter_ops:
            return False

        # Check built-in operations
        if operation in two_channel_ops:
            return True

        # Check custom operations
        for custom_op in self.custom_operations:
            if custom_op['name'] == operation:
                return custom_op['is_two_channel']

        return False

    def on_operation_changed(self):
        """Called when operation selection changes."""
        op = self.operation_combo.currentText()
        needs_two = self.is_two_channel_operation(op)

        # Enable/disable channel B based on operation
        self.channel_b_label.setEnabled(needs_two)
        self.channel_b_combo.setEnabled(needs_two)

        # Enable/disable remove custom operation button
        is_custom = any(custom_op['name'] == op for custom_op in self.custom_operations)
        self.remove_custom_op_button.setEnabled(is_custom)

        # Update preview
        self.update_preview()

    def add_custom_operation(self):
        """Open dialog to add a custom operation."""
        dialog = CustomOperationDialog(self)
        # Set dialog width to match math window width
        dialog.resize(self.width(), dialog.height())

        if dialog.exec_() == QDialog.Accepted:
            op_data = dialog.get_operation_data()

            # Check if name already exists
            if any(custom_op['name'] == op_data['name'] for custom_op in self.custom_operations):
                QMessageBox.warning(self, "Duplicate Name",
                                  f"A custom operation named '{op_data['name']}' already exists.")
                return

            # Add to custom operations list
            self.custom_operations.append(op_data)

            # Repopulate the operations combo box
            self.populate_operations()

            # Select the newly added custom operation
            index = self.operation_combo.findText(op_data['name'])
            if index >= 0:
                self.operation_combo.setCurrentIndex(index)

    def remove_custom_operation(self):
        """Remove the selected custom operation."""
        current_op = self.operation_combo.currentText()

        # Find and remove the custom operation
        for i, custom_op in enumerate(self.custom_operations):
            if custom_op['name'] == current_op:
                # Check if this operation is being used by any math channel
                using_channels = []
                for math_def in self.math_channels:
                    if math_def['operation'] == current_op:
                        using_channels.append(math_def['name'])

                if using_channels:
                    QMessageBox.warning(self, "Operation In Use",
                                      f"Cannot remove '{current_op}' because it's used by: {', '.join(using_channels)}\n\n"
                                      "Please remove or update those math channels first.")
                    return

                # Remove the custom operation
                self.custom_operations.pop(i)

                # Repopulate the operations combo box
                self.populate_operations()

                # Select the first operation
                if self.operation_combo.count() > 0:
                    self.operation_combo.setCurrentIndex(0)

                break

    def get_channel_display_name(self, ch_data):
        """Get display name for a channel (regular, reference, or math).

        Args:
            ch_data: Either an integer (regular channel) or string (reference/math channel name)

        Returns:
            Display name string
        """
        if isinstance(ch_data, str):
            # Check if it's a reference channel
            if ch_data.startswith("Ref"):
                # Extract the channel index from "Ref0", "Ref1", etc.
                ref_idx = int(ch_data[3:])
                board = ref_idx // self.state.num_chan_per_board
                chan = ref_idx % self.state.num_chan_per_board
                return f"Ref Board {board} Channel {chan}"
            else:
                # Math channel
                return ch_data
        else:
            # Regular channel
            board = ch_data // self.state.num_chan_per_board
            chan = ch_data % self.state.num_chan_per_board
            return f"Board {board} Channel {chan}"

    def create_math_channel_display_text(self, math_def):
        """Create formatted display text for a math channel.

        Args:
            math_def: Dictionary containing math channel definition

        Returns:
            Formatted display text string
        """
        math_name = math_def['name']
        op = math_def['operation']
        ch_a = math_def['ch1']
        ch_b = math_def.get('ch2')
        operation_config = math_def.get('operation_config')

        ch_a_text = self.get_channel_display_name(ch_a)

        if self.is_two_channel_operation(op):
            ch_b_text = self.get_channel_display_name(ch_b)
            op_display = op.replace('B', " "+ch_b_text).replace('A', ch_a_text+" ")
            return f"{math_name}: {op_display}"
        elif self.is_filter_operation(op) and operation_config:
            # For filters, show the cutoff frequency with units
            freq_unit = operation_config.get('freq_unit', 'MHz')
            unit_multipliers = {'Hz': 1, 'kHz': 1e3, 'MHz': 1e6, 'GHz': 1e9}
            multiplier = unit_multipliers.get(freq_unit, 1e6)

            # Handle both new (cutoff_freq_hz) and legacy (cutoff_freq) formats
            if 'cutoff_freq_hz' in operation_config:
                cutoff_hz = operation_config['cutoff_freq_hz']
                if isinstance(cutoff_hz, (list, tuple)):
                    cutoff_display = [f / multiplier for f in cutoff_hz]
                    return f"{math_name}: {op}({ch_a_text}, {cutoff_display[0]:.3g}-{cutoff_display[1]:.3g} {freq_unit})"
                else:
                    cutoff_display = cutoff_hz / multiplier
                    return f"{math_name}: {op}({ch_a_text}, {cutoff_display:.3g} {freq_unit})"
            else:
                # Legacy format
                cutoff = operation_config.get('cutoff_freq', 0)
                if isinstance(cutoff, (list, tuple)):
                    return f"{math_name}: {op}({ch_a_text}, {cutoff[0]}-{cutoff[1]} MHz)"
                else:
                    return f"{math_name}: {op}({ch_a_text}, {cutoff} MHz)"
        elif op == 'Time Shift' and operation_config:
            # For time shift, show the shift amount and unit
            shift_amount = operation_config['shift_amount']
            shift_unit = operation_config['shift_unit']
            unit_abbr = 'smp' if shift_unit == 'Samples' else 'ns'
            interp_str = " (interp)" if operation_config.get('interpolate', False) else ""
            return f"{math_name}: {op}({ch_a_text}, {shift_amount:+.3g} {unit_abbr}{interp_str})"
        else:
            return f"{math_name}: {op}({ch_a_text})"

    def update_preview(self):
        """Update the preview label showing what the math channel will be."""
        ch_a = self.channel_a_combo.currentData()
        op = self.operation_combo.currentText()

        if ch_a is not None:
            ch_a_text = self.get_channel_display_name(ch_a)

            if self.is_two_channel_operation(op):
                ch_b = self.channel_b_combo.currentData()
                if ch_b is not None:
                    ch_b_text = self.get_channel_display_name(ch_b)
                    # Replace A and B in the operation string with actual channel names
                    op_display = op.replace('B', " "+ch_b_text).replace('A', ch_a_text+" ")
                    self.preview_label.setText(f"Result: {op_display}")
                else:
                    # Replace A with channel name, keep B as placeholder
                    op_display = op.replace('B', ' CH?').replace('A', ch_a_text+" ")
                    self.preview_label.setText(f"Result: {op_display}")
            else:
                self.preview_label.setText(f"Result: {op}({ch_a_text})")

    def update_button_states(self):
        """Enable or disable buttons based on whether a math channel is selected."""
        has_selection = self.math_list.currentRow() >= 0
        self.remove_button.setEnabled(has_selection)
        self.color_button.setEnabled(has_selection)
        self.measure_button.setEnabled(has_selection)
        self.fft_button.setEnabled(has_selection)
        self.take_reference_button.setEnabled(has_selection)
        self.show_reference_button.setEnabled(has_selection)
        # Replace button is always enabled/disabled based on selection (now in top section)
        self.replace_button.setEnabled(has_selection)

        # Update displayed button state to match selected math channel
        if has_selection:
            current_row = self.math_list.currentRow()
            if 0 <= current_row < len(self.math_channels):
                math_def = self.math_channels[current_row]
                math_name = math_def['name']

                # Check if this math channel uses disabled channels
                uses_disabled = self.uses_disabled_channel(math_def['ch1']) or \
                               (math_def['ch2'] is not None and self.uses_disabled_channel(math_def['ch2']))

                # Disable the displayed button if using disabled channels
                self.displayed_button.setEnabled(has_selection and not uses_disabled)

                self.displayed_button.blockSignals(True)
                self.displayed_button.setChecked(math_def.get('displayed', True))
                self.displayed_button.blockSignals(False)

                # Update FFT button state
                self.fft_button.blockSignals(True)
                self.fft_button.setChecked(math_def.get('fft_enabled', False))
                self.fft_button.blockSignals(False)

                # Update reference button state
                self.show_reference_button.blockSignals(True)
                self.show_reference_button.setChecked(self.main_window.math_reference_visible.get(math_name, False))
                self.show_reference_button.blockSignals(False)
        else:
            self.displayed_button.setEnabled(False)

        # If the measure button is checked and a math channel is selected, update the measurement channel
        if self.measure_button.isChecked() and has_selection:
            current_row = self.math_list.currentRow()
            if 0 <= current_row < len(self.math_channels):
                math_channel_name = self.math_channels[current_row]['name']
                # Check if we need to update (avoid unnecessary updates)
                if self.main_window.measurements.selected_math_channel != math_channel_name:
                    self.main_window.measurements.select_math_channel_for_measurement(math_channel_name)

    def uses_disabled_channel(self, ch_data):
        """Check if a channel is disabled (channel 1 on boards not in two-channel mode).

        Args:
            ch_data: Either an integer (regular channel) or string (reference/math channel)

        Returns:
            True if the channel is disabled, False otherwise
        """
        # Only regular channels can be disabled
        if not isinstance(ch_data, int):
            return False

        # Check if this is channel 1 on a board (odd channel index per board)
        num_chan_per_board = self.state.num_chan_per_board
        board = ch_data // num_chan_per_board
        chan = ch_data % num_chan_per_board

        # Channel 1 is the second channel (index 1) on each board
        if chan == 1:
            # Check if board is NOT in two-channel mode
            return not self.state.dotwochannel[board]

        return False

    def check_circular_dependency(self, math_name, ch1, ch2, exclude_name=None):
        """Check if using ch1 and ch2 would create a circular dependency.

        Args:
            math_name: Name of the math channel being created/updated
            ch1: First channel (int or string)
            ch2: Second channel (int or string) or None
            exclude_name: Name to exclude from dependency check (for replace operation)

        Returns:
            True if circular dependency detected, False otherwise
        """
        def get_dependencies(ch):
            """Get all dependencies for a channel recursively."""
            if not isinstance(ch, str):  # Regular channel, no dependencies
                return set()

            if ch.startswith("Ref"):  # Reference channel, no dependencies
                return set()

            thedeps = {ch}
            # Find the math channel definition
            for math_def in self.math_channels:
                if math_def['name'] == ch:
                    if math_def['name'] == exclude_name:
                        # Skip this one during replace operation
                        continue
                    # Add dependencies of ch1
                    if isinstance(math_def['ch1'], str) and not math_def['ch1'].startswith("Ref"):
                        thedeps.update(get_dependencies(math_def['ch1']))
                    # Add dependencies of ch2
                    if math_def['ch2'] is not None and isinstance(math_def['ch2'], str) and not math_def['ch2'].startswith("Ref"):
                        thedeps.update(get_dependencies(math_def['ch2']))
                    break
            return thedeps

        # Check if using ch1 or ch2 creates a circular dependency
        deps = set()
        if isinstance(ch1, str):
            deps.update(get_dependencies(ch1))
        if ch2 is not None and isinstance(ch2, str):
            deps.update(get_dependencies(ch2))

        return math_name in deps

    def is_filter_operation(self, operation):
        """Check if an operation is a digital filter.

        Args:
            operation: The operation string

        Returns:
            True if operation is a filter, False otherwise
        """
        return operation in ['Low-pass', 'High-pass', 'Band-pass', 'Band-stop']

    def is_configurable_operation(self, operation):
        """Check if an operation requires a configuration dialog.

        Args:
            operation: The operation string

        Returns:
            True if operation needs configuration, False otherwise
        """
        return operation in ['Low-pass', 'High-pass', 'Band-pass', 'Band-stop', 'Time Shift']

    def _apply_digital_filter(self, y_data, x_data, filter_type, filter_config):
        """Apply a digital filter to the signal.

        Args:
            y_data: Signal data to filter
            x_data: Time axis data
            filter_type: Type of filter ('Low-pass', 'High-pass', 'Band-pass', 'Band-stop')
            filter_config: Dictionary containing filter parameters

        Returns:
            Filtered signal data
        """
        try:
            # Calculate sample rate from x_data (assume uniform spacing)
            if len(x_data) < 2:
                return y_data.copy()

            # Sample rate in Hz (x_data is in current time units, need to convert)
            dt = x_data[1] - x_data[0]  # Time step in current units (ns, us, ms, etc.)
            # Convert to seconds based on state.nsunits
            dt_seconds = dt * self.state.nsunits / 1e9  # Convert from current units to seconds
            sample_rate_hz = 1.0 / dt_seconds

            # Get filter parameters
            filter_order = filter_config['filter_order']
            filter_design = filter_config['filter_design']

            # Get cutoff frequency in Hz (handle both new and legacy formats)
            if 'cutoff_freq_hz' in filter_config:
                # New format: frequencies stored in Hz
                cutoff_freq_hz = filter_config['cutoff_freq_hz']
            elif 'cutoff_freq' in filter_config:
                # Legacy format: frequencies were in MHz
                cutoff_freq_mhz = filter_config['cutoff_freq']
                if isinstance(cutoff_freq_mhz, (list, tuple)):
                    cutoff_freq_hz = [f * 1e6 for f in cutoff_freq_mhz]
                else:
                    cutoff_freq_hz = cutoff_freq_mhz * 1e6
            else:
                print("Error: No cutoff frequency specified in filter config")
                return y_data.copy()

            # Normalize cutoff frequency to Nyquist frequency
            nyquist_freq = sample_rate_hz / 2.0
            if isinstance(cutoff_freq_hz, (list, tuple)):
                wn = [f / nyquist_freq for f in cutoff_freq_hz]
                # Check if frequencies are valid
                if any(w <= 0 or w >= 1 for w in wn):
                    print(f"Warning: Filter cutoff frequencies {[f/1e6 for f in cutoff_freq_hz]} MHz are outside valid range (0 to {nyquist_freq/1e6:.3f} MHz)")
                    return y_data.copy()
            else:
                wn = cutoff_freq_hz / nyquist_freq
                # Check if frequency is valid
                if wn <= 0 or wn >= 1:
                    print(f"Warning: Filter cutoff frequency {cutoff_freq_hz/1e6:.3f} MHz is outside valid range (0 to {nyquist_freq/1e6:.3f} MHz)")
                    return y_data.copy()

            # Map filter type to scipy btype
            btype_map = {
                'Low-pass': 'lowpass',
                'High-pass': 'highpass',
                'Band-pass': 'bandpass',
                'Band-stop': 'bandstop'
            }
            btype = btype_map[filter_type]

            # Design the filter based on filter design type, as second-order sections: with cutoffs far below
            # the sample rate (e.g. 1 MHz at 3.2 GS/s) the (b, a) form is numerically unstable
            if 'Chebyshev' in filter_design:
                ripple_db = filter_config.get('ripple_db', 0.5)
                sos = signal.cheby1(filter_order, ripple_db, wn, btype=btype, output='sos')
            else:
                # Butterworth (also the default)
                sos = signal.butter(filter_order, wn, btype=btype, output='sos')

            # Apply the filter forwards and backwards for zero-phase filtering. Pad the ends as much as
            # sosfiltfilt does by default (and filtfilt did), but no more than a short trace allows.
            ntaps = 2 * len(sos) + 1 - min((sos[:, 2] == 0).sum(), (sos[:, 5] == 0).sum())
            padlen = min(3 * ntaps, len(y_data) - 1)
            return signal.sosfiltfilt(sos, y_data, padlen=padlen)

        except Exception as e:
            print(f"Error applying {filter_type} filter: {e}")
            return y_data.copy()

    def _apply_time_shift(self, y_data, x_data, shift_config):
        """Apply a time shift to the signal.

        Args:
            y_data: Signal data to shift
            x_data: Time axis data
            shift_config: Dictionary containing shift parameters

        Returns:
            Time-shifted signal data
        """
        try:
            shift_unit = shift_config['shift_unit']
            shift_amount = shift_config['shift_amount']
            use_interpolation = shift_config.get('interpolate', False)

            if len(x_data) < 2:
                return y_data.copy()

            dt = x_data[1] - x_data[0]  # Time step in current units

            # Calculate the exact shift in samples (may be fractional)
            if shift_unit == 'Samples':
                shift_samples = shift_amount
            else:  # Nanoseconds
                # Convert shift from nanoseconds to current time units
                shift_in_current_units = shift_amount / self.state.nsunits
                # Calculate number of samples (keep fractional part)
                shift_samples = shift_in_current_units / dt

            # Check if we have a fractional shift and interpolation is enabled
            fractional_part = abs(shift_samples - round(shift_samples))
            has_fractional_shift = fractional_part > 1e-9  # Tolerance for floating point comparison

            if use_interpolation and has_fractional_shift:
                # Use interpolation for sub-sample accurate shifting
                # Create interpolation function (linear interpolation)
                # Use 'extrapolate' to handle edge cases
                interp_func = interpolate.interp1d(
                    x_data, y_data, kind='linear',
                    bounds_error=False, fill_value='extrapolate'
                )

                # Calculate shifted time points
                # Positive shift = delay (shift right), so subtract from time
                # Negative shift = advance (shift left), so add to time
                x_shifted = x_data - (shift_samples * dt)

                # Interpolate at the shifted time points
                y_shifted = interp_func(x_shifted)

                return y_shifted
            else:
                # Use integer sample shift with circular wrapping
                # Positive shift = delay (shift right), Negative shift = advance (shift left)
                shift_samples_int = int(round(shift_samples))
                y_shifted = np.roll(y_data, shift_samples_int)

                return y_shifted

        except Exception as e:
            print(f"Error applying time shift: {e}")
            return y_data.copy()

    def add_math_channel(self):
        """Add a new math channel to the list."""
        ch_a = self.channel_a_combo.currentData()
        op = self.operation_combo.currentText()

        if ch_a is None:
            return

        # For two-channel operations, check that ch_b is also selected
        if self.is_two_channel_operation(op):
            ch_b = self.channel_b_combo.currentData()
            if ch_b is None:
                return
        else:
            ch_b = None  # Single-channel operation

        # If it's a configurable operation, open appropriate configuration dialog
        operation_config = None
        if self.is_configurable_operation(op):
            if self.is_filter_operation(op):
                dialog = FilterConfigDialog(op, self)
                if dialog.exec_() != QDialog.Accepted:
                    return  # User cancelled
                operation_config = dialog.get_filter_config()
            elif op == 'Time Shift':
                dialog = TimeShiftConfigDialog(self)
                if dialog.exec_() != QDialog.Accepted:
                    return  # User cancelled
                operation_config = dialog.get_shift_config()

        # Create a unique name for this math channel
        math_name = f"Math{len(self.math_channels) + 1}"

        # Check for circular dependencies
        if self.check_circular_dependency(math_name, ch_a, ch_b):
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Circular Dependency",
                              f"Cannot create {math_name}: would create a circular dependency!")
            return

        # Assign a unique color from the default palette
        color = self.DEFAULT_COLORS[self.next_color_index % len(self.DEFAULT_COLORS)]
        self.next_color_index += 1

        # Check if using disabled channels (channel 1 on boards not in two-channel mode)
        uses_disabled_channel = self.uses_disabled_channel(ch_a) or (ch_b is not None and self.uses_disabled_channel(ch_b))

        # Get the current line width from the main window
        line_width = self.main_window.ui.linewidthBox.value()

        # Create the math channel definition
        math_def = {
            'name': math_name,
            'ch1': ch_a,
            'ch2': ch_b,  # Will be None for single-channel operations
            'operation': op,
            'color': color,
            'displayed': not uses_disabled_channel,  # False if using disabled channel, True otherwise
            'width': line_width,  # Store the line width that was active when math channel was created
            'fft_enabled': False,  # Track FFT state for this math channel
            'operation_config': operation_config  # Store operation configuration (for filters, time shift, etc.)
        }

        self.math_channels.append(math_def)

        # Initialize running min/max tracking for this channel (will be set on first calculation)
        self.running_minmax[math_name] = None

        # Update the list display
        ch_a_text = self.get_channel_display_name(ch_a)
        if self.is_two_channel_operation(op):
            ch_b_text = self.get_channel_display_name(ch_b)
            # Replace A and B in the operation string with actual channel names
            op_display = op.replace('B', " "+ch_b_text).replace('A', ch_a_text+" ")
            display_text = f"{math_name}: {op_display}"
        elif self.is_filter_operation(op) and operation_config:
            # For filters, show the cutoff frequency with units
            freq_unit = operation_config.get('freq_unit', 'MHz')
            unit_multipliers = {'Hz': 1, 'kHz': 1e3, 'MHz': 1e6, 'GHz': 1e9}
            multiplier = unit_multipliers.get(freq_unit, 1e6)

            # Handle both new (cutoff_freq_hz) and legacy (cutoff_freq) formats
            if 'cutoff_freq_hz' in operation_config:
                cutoff_hz = operation_config['cutoff_freq_hz']
                if isinstance(cutoff_hz, (list, tuple)):
                    cutoff_display = [f / multiplier for f in cutoff_hz]
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff_display[0]:.3g}-{cutoff_display[1]:.3g} {freq_unit})"
                else:
                    cutoff_display = cutoff_hz / multiplier
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff_display:.3g} {freq_unit})"
            else:
                # Legacy format
                cutoff = operation_config.get('cutoff_freq', 0)
                if isinstance(cutoff, (list, tuple)):
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff[0]}-{cutoff[1]} MHz)"
                else:
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff} MHz)"
        elif op == 'Time Shift' and operation_config:
            # For time shift, show the shift amount and unit
            shift_amount = operation_config['shift_amount']
            shift_unit = operation_config['shift_unit']
            unit_abbr = 'smp' if shift_unit == 'Samples' else 'ns'
            display_text = f"{math_name}: {op}({ch_a_text}, {shift_amount:+.0f} {unit_abbr})"
        else:
            display_text = f"{math_name}: {op}({ch_a_text})"

        # Create list item with colored icon
        item = QListWidgetItem(self.create_color_icon(color), display_text)
        self.math_list.addItem(item)

        # Update channel lists to include new math channel
        self.update_channel_list()

        # Emit signal to update plots
        self.math_channels_changed.emit()

    def replace_math_channel(self):
        """Replace the selected math channel with current settings."""
        current_row = self.math_list.currentRow()
        if current_row < 0 or current_row >= len(self.math_channels):
            return

        ch_a = self.channel_a_combo.currentData()
        op = self.operation_combo.currentText()

        if ch_a is None:
            return

        # For two-channel operations, check that ch_b is also selected
        if self.is_two_channel_operation(op):
            ch_b = self.channel_b_combo.currentData()
            if ch_b is None:
                return
        else:
            ch_b = None  # Single-channel operation

        # If it's a configurable operation, open appropriate configuration dialog with existing config if available
        operation_config = None
        if self.is_configurable_operation(op):
            # Get existing config if this was already the same operation
            existing_config = self.math_channels[current_row].get('operation_config') if self.math_channels[current_row]['operation'] == op else None

            if self.is_filter_operation(op):
                dialog = FilterConfigDialog(op, self, existing_config)
                if dialog.exec_() != QDialog.Accepted:
                    return  # User cancelled
                operation_config = dialog.get_filter_config()
            elif op == 'Time Shift':
                dialog = TimeShiftConfigDialog(self, existing_config)
                if dialog.exec_() != QDialog.Accepted:
                    return  # User cancelled
                operation_config = dialog.get_shift_config()

        # Get the math channel name
        math_name = self.math_channels[current_row]['name']

        # Check for circular dependencies (exclude current channel from check)
        if self.check_circular_dependency(math_name, ch_a, ch_b, exclude_name=math_name):
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(self, "Circular Dependency",
                              f"Cannot update {math_name}: would create a circular dependency!")
            return

        # Check if using disabled channels
        uses_disabled_channel = self.uses_disabled_channel(ch_a) or (ch_b is not None and self.uses_disabled_channel(ch_b))

        # Update the math channel definition
        self.math_channels[current_row]['ch1'] = ch_a
        self.math_channels[current_row]['ch2'] = ch_b
        self.math_channels[current_row]['operation'] = op
        self.math_channels[current_row]['operation_config'] = operation_config
        # Update displayed state if using disabled channel
        if uses_disabled_channel:
            self.math_channels[current_row]['displayed'] = False

        # Reset running min/max tracking for this channel
        self.running_minmax[math_name] = None

        # The new definition gets a fresh chance to report its own errors
        self._clear_math_error(math_name)

        # Update the list display
        ch_a_text = self.get_channel_display_name(ch_a)
        if self.is_two_channel_operation(op):
            ch_b_text = self.get_channel_display_name(ch_b)
            # Replace A and B in the operation string with actual channel names
            op_display = op.replace('B', " "+ch_b_text).replace('A', ch_a_text+" ")
            display_text = f"{math_name}: {op_display}"
        elif self.is_filter_operation(op) and operation_config:
            # For filters, show the cutoff frequency with units
            freq_unit = operation_config.get('freq_unit', 'MHz')
            unit_multipliers = {'Hz': 1, 'kHz': 1e3, 'MHz': 1e6, 'GHz': 1e9}
            multiplier = unit_multipliers.get(freq_unit, 1e6)

            # Handle both new (cutoff_freq_hz) and legacy (cutoff_freq) formats
            if 'cutoff_freq_hz' in operation_config:
                cutoff_hz = operation_config['cutoff_freq_hz']
                if isinstance(cutoff_hz, (list, tuple)):
                    cutoff_display = [f / multiplier for f in cutoff_hz]
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff_display[0]:.3g}-{cutoff_display[1]:.3g} {freq_unit})"
                else:
                    cutoff_display = cutoff_hz / multiplier
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff_display:.3g} {freq_unit})"
            else:
                # Legacy format
                cutoff = operation_config.get('cutoff_freq', 0)
                if isinstance(cutoff, (list, tuple)):
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff[0]}-{cutoff[1]} MHz)"
                else:
                    display_text = f"{math_name}: {op}({ch_a_text}, {cutoff} MHz)"
        elif op == 'Time Shift' and operation_config:
            # For time shift, show the shift amount and unit
            shift_amount = operation_config['shift_amount']
            shift_unit = operation_config['shift_unit']
            unit_abbr = 'smp' if shift_unit == 'Samples' else 'ns'
            display_text = f"{math_name}: {op}({ch_a_text}, {shift_amount:+.0f} {unit_abbr})"
        else:
            display_text = f"{math_name}: {op}({ch_a_text})"

        # Update the item in the list
        item = self.math_list.item(current_row)
        item.setText(display_text)

        # Update button states to reflect new displayed state
        self.update_button_states()

        # Emit signal to update plots
        self.math_channels_changed.emit()

    def remove_math_channel(self):
        """Remove the selected math channel from the list."""
        current_row = self.math_list.currentRow()
        if 0 <= current_row < len(self.math_channels):
            removed_channel_name = self.math_channels[current_row]['name']

            # Refuse to remove a channel that other math channels are built on: they'd be left
            # pointing at a name that the renumbering below gives to a different channel (or to
            # themselves), like removing a custom operation that is in use
            dependents = [m['name'] for m in self.math_channels
                          if removed_channel_name in (m['ch1'], m.get('ch2'))]
            if dependents:
                QMessageBox.warning(self, "Math Channel In Use",
                                    f"Cannot remove {removed_channel_name} because it's used by: {', '.join(dependents)}\n\n"
                                    "Please remove or update those math channels first.")
                return

            # Channel names change below, so forget errors reported under the old names
            self.math_errors.clear()

            # Check if the removed channel is being used for measurements or FFT
            was_used_for_measurements = (self.main_window.measurements.selected_math_channel == removed_channel_name)
            was_used_for_fft = self.math_channels[current_row].get('fft_enabled', False)

            # Remove from FFT state tracking
            if removed_channel_name in self.state.fft_enabled:
                del self.state.fft_enabled[removed_channel_name]

            self.math_list.takeItem(current_row)
            del self.math_channels[current_row]

            # Rebuild running_minmax with renumbered names and update references
            old_minmax = self.running_minmax.copy()
            self.running_minmax = {}
            name_mapping = {}  # Map old names to new names

            # Renumber remaining math channels and update running_minmax and FFT state
            for i, math_def in enumerate(self.math_channels):
                old_name = math_def['name']
                new_name = f"Math{i + 1}"
                math_def['name'] = new_name
                name_mapping[old_name] = new_name

                # Preserve running min/max data if it exists
                if old_name in old_minmax:
                    self.running_minmax[new_name] = old_minmax[old_name]
                else:
                    self.running_minmax[new_name] = None

                # Update FFT state tracking with new name
                if old_name in self.state.fft_enabled:
                    self.state.fft_enabled[new_name] = self.state.fft_enabled[old_name]
                    del self.state.fft_enabled[old_name]

            # Update references in all math channels
            for math_def in self.math_channels:
                if isinstance(math_def['ch1'], str) and math_def['ch1'] in name_mapping:
                    math_def['ch1'] = name_mapping[math_def['ch1']]
                if math_def['ch2'] is not None and isinstance(math_def['ch2'], str) and math_def['ch2'] in name_mapping:
                    math_def['ch2'] = name_mapping[math_def['ch2']]

            # If the removed channel was being used for measurements, switch to active channel
            if was_used_for_measurements:
                self.main_window.measurements.select_math_channel_for_measurement(None)
                self.measure_button.setChecked(False)
            # If a different channel was being used for measurements and it was renamed, update the reference
            elif self.main_window.measurements.selected_math_channel in name_mapping:
                old_selected = self.main_window.measurements.selected_math_channel
                new_selected = name_mapping[old_selected]
                self.main_window.measurements.selected_math_channel = new_selected
                self.main_window.measurements.update_measurement_header()

            # Update display
            self.math_list.clear()
            for math_def in self.math_channels:
                ch_a_text = self.get_channel_display_name(math_def['ch1'])

                if self.is_two_channel_operation(math_def['operation']):
                    ch_b_text = self.get_channel_display_name(math_def['ch2'])
                    # Replace A and B in the operation string with actual channel names
                    op_display = math_def['operation'].replace('B', " "+ch_b_text).replace('A', ch_a_text+" ")
                    display_text = f"{math_def['name']}: {op_display}"
                else:
                    display_text = f"{math_def['name']}: {math_def['operation']}({ch_a_text})"

                # Create list item with colored icon
                item = QListWidgetItem(self.create_color_icon(math_def['color']), display_text)
                self.math_list.addItem(item)

            # Update channel lists since math channels changed
            self.update_channel_list()

            # If the removed channel was used for FFT, update FFT window visibility
            if was_used_for_fft and self.main_window.fftui is not None:
                should_show = any(self.state.fft_enabled.values())
                if should_show:
                    self.main_window.fftui.show()
                else:
                    self.main_window.fftui.hide()

            # Emit signal to update plots
            self.math_channels_changed.emit()

    def remove_all_math_channels(self):
        """Remove all math channels from the list."""
        if len(self.math_channels) == 0:
            return

        # Check if any channel was being used for measurements or FFT
        was_used_for_measurements = (self.main_window.measurements.selected_math_channel is not None)
        had_fft_enabled = any(math_def.get('fft_enabled', False) for math_def in self.math_channels)

        # Remove all math channels from FFT state tracking
        for math_def in self.math_channels:
            math_name = math_def['name']
            if math_name in self.state.fft_enabled:
                del self.state.fft_enabled[math_name]

        # Clear all data
        self.math_channels.clear()
        self.running_minmax.clear()
        self.math_errors.clear()
        self.math_list.clear()

        # If a math channel was being used for measurements, switch back to active channel
        if was_used_for_measurements:
            self.main_window.measurements.select_math_channel_for_measurement(None)
            self.measure_button.setChecked(False)

        # If any math channel had FFT enabled, update FFT window visibility
        if had_fft_enabled and self.main_window.fftui is not None:
            should_show = any(self.state.fft_enabled.values())
            if should_show:
                self.main_window.fftui.show()
            else:
                self.main_window.fftui.hide()

        # Update button states
        self.update_button_states()

        # Emit signal to update plots
        self.math_channels_changed.emit()

    def change_color(self):
        """Change the color of the selected math channel."""
        current_row = self.math_list.currentRow()
        if 0 <= current_row < len(self.math_channels):
            # Get the current color
            current_color = QColor(self.math_channels[current_row]['color'])

            # Open color dialog
            options = QColorDialog.ColorDialogOptions()
            if sys.platform.startswith('linux'):
                options |= QColorDialog.DontUseNativeDialog
            color = QColorDialog.getColor(current_color, self, "Select Math Channel Color", options=options)

            if color.isValid():
                # Update the math channel definition
                self.math_channels[current_row]['color'] = color.name()

                # Update the icon for this list item
                item = self.math_list.item(current_row)
                item.setIcon(self.create_color_icon(color.name()))

                # Emit signal to update plots
                self.math_channels_changed.emit()

    def toggle_displayed(self, checked):
        """Toggle the displayed state of the selected math channel.

        Args:
            checked: True if channel should be displayed, False otherwise
        """
        current_row = self.math_list.currentRow()
        if 0 <= current_row < len(self.math_channels):
            self.math_channels[current_row]['displayed'] = checked
            # Emit signal to update plots
            self.math_channels_changed.emit()

    def toggle_use_for_measurements(self, checked):
        """Toggle between using selected math channel or active channel for measurements.

        Args:
            checked: True if button is checked (use math channel), False otherwise (use active channel)
        """
        if checked:
            # Use the selected math channel
            current_row = self.math_list.currentRow()
            if 0 <= current_row < len(self.math_channels):
                math_channel_name = self.math_channels[current_row]['name']
                self.main_window.measurements.select_math_channel_for_measurement(math_channel_name)
        else:
            # Use the active channel
            self.main_window.measurements.select_math_channel_for_measurement(None)

    def toggle_use_for_fft(self, checked):
        """Toggle FFT for the selected math channel.

        Args:
            checked: True if FFT should be enabled for this math channel, False otherwise
        """
        current_row = self.math_list.currentRow()
        if 0 <= current_row < len(self.math_channels):
            # Update the math channel's FFT state
            math_channel_name = self.math_channels[current_row]['name']
            self.math_channels[current_row]['fft_enabled'] = checked

            # Track this math channel in the state.fft_enabled dictionary
            self.state.fft_enabled[math_channel_name] = checked

            # Create FFT window if it doesn't exist
            if self.main_window.fftui is None:
                from FFTWindow import FFTWindow
                self.main_window.fftui = FFTWindow(self.main_window)
                # Connect the window_closed signal to our handler
                self.main_window.fftui.window_closed.connect(self.main_window.on_fft_window_closed)

            # Show or hide FFT window based on whether any channel has FFT enabled
            should_show = any(self.state.fft_enabled.values())
            if should_show:
                self.main_window.fftui.show()
            else:
                self.main_window.fftui.hide()

    def sync_measure_button_state(self):
        """Synchronize the measure button state with the current measurement channel selection."""
        selected_math_channel = self.main_window.measurements.selected_math_channel

        if selected_math_channel is not None:
            # A math channel is selected for measurements
            self.measure_button.setChecked(True)
            # Select it in the list if it's not already selected
            for i, math_def in enumerate(self.math_channels):
                if math_def['name'] == selected_math_channel:
                    if self.math_list.currentRow() != i:
                        self.math_list.setCurrentRow(i)
                    break
        else:
            # Active channel is selected for measurements
            self.measure_button.setChecked(False)

    def select_math_channel_in_list(self, math_channel_name):
        """Select a specific math channel in the list by name.

        Args:
            math_channel_name: Name of the math channel to select (e.g., 'Math1')
        """
        # Find the index of the math channel with this name
        for i, math_def in enumerate(self.math_channels):
            if math_def['name'] == math_channel_name:
                self.math_list.setCurrentRow(i)
                return

    def _topological_sort(self):
        """Sort math channels by dependencies using topological sort.

        Returns:
            List of math channel definitions sorted so dependencies come first
        """
        if not self.math_channels:
            return []

        # Build adjacency list (math_name -> list of math channels that depend on it)
        # and in-degree count (math_name -> number of dependencies)
        graph = {math_def['name']: [] for math_def in self.math_channels}
        in_degree = {math_def['name']: 0 for math_def in self.math_channels}

        # Build the dependency graph
        for math_def in self.math_channels:
            math_name = math_def['name']
            dependencies = []

            # Check if ch1 is a math channel (but not a reference channel)
            if isinstance(math_def['ch1'], str) and not math_def['ch1'].startswith("Ref"):
                dependencies.append(math_def['ch1'])

            # Check if ch2 is a math channel (but not a reference channel)
            if math_def['ch2'] is not None and isinstance(math_def['ch2'], str) and not math_def['ch2'].startswith("Ref"):
                dependencies.append(math_def['ch2'])

            # For each dependency, add an edge and increment in-degree
            for dep in dependencies:
                if dep in graph:  # Only if the dependency is a math channel we know about
                    graph[dep].append(math_name)
                    in_degree[math_name] += 1

        # Kahn's algorithm for topological sort
        queue = [math_def['name'] for math_def in self.math_channels if in_degree[math_def['name']] == 0]
        sorted_names = []

        while queue:
            # Remove a node with no incoming edges
            current = queue.pop(0)
            sorted_names.append(current)

            # For each node that depends on current
            for dependent in graph[current]:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)

        # Convert sorted names back to math definitions
        name_to_def = {math_def['name']: math_def for math_def in self.math_channels}
        return [name_to_def[name] for name in sorted_names]

    def _flag_math_list_item(self, math_name, message):
        """Mark a math channel's list entry red with the error as its tooltip (message None unmarks it)."""
        row = next((i for i, m in enumerate(self.math_channels) if m['name'] == math_name), -1)
        item = self.math_list.item(row) if row >= 0 else None
        if item is None or item.toolTip() == (message or ""):
            return
        item.setToolTip(message or "")
        if message:
            item.setForeground(QColor('red'))
        else:
            item.setData(Qt.ForegroundRole, None)

    def _report_math_error(self, math_name, message):
        """Report a math channel's error once rather than on every frame."""
        if self.math_errors.get(math_name) != message:
            self.math_errors[math_name] = message
            print(f"Math channel {math_name}: {message}")
        # The list may have been rebuilt (e.g. by loading a setup) since the error was first seen
        self._flag_math_list_item(math_name, message)

    def _clear_math_error(self, math_name):
        """Forget a math channel's error once it computes cleanly again."""
        if self.math_errors.pop(math_name, None) is not None:
            self._flag_math_list_item(math_name, None)

    def _evaluate_custom_operation(self, math_name, custom_op, y1, y2=None):
        """Evaluate a custom operation and return one value per sample of y1.

        Returns (y, ok). On failure the error is reported and the channel reads zero.
        """
        try:
            code = compile_custom_expression(custom_op['expression'])
            result = evaluate_custom_expression(code, y1, y2)
            return custom_result_to_samples(result, len(y1)), True
        except Exception as e:
            self._report_math_error(math_name, f"custom operation '{custom_op['name']}' failed: {e}")
            return np.zeros_like(y1), False

    def calculate_math_channels(self, xy_data_array):
        """Calculate all math channels based on current data.

        Args:
            xy_data_array: The stabilized xydata array (list of tuples) or raw xydata array containing channel data

        Returns:
            Dictionary mapping math channel names to (x_data, y_data) tuples
        """
        results = {}

        # Sort math channels by dependencies (topological sort)
        sorted_channels = self._topological_sort()

        for math_def in sorted_channels:
            ch1_idx = math_def['ch1']
            operation = math_def['operation']

            # Get the data for channel 1 - check if it's a math channel, reference channel, or regular channel
            if isinstance(ch1_idx, str):
                if ch1_idx.startswith("Ref"):
                    # It's a reference channel - get from reference_data
                    ref_idx = int(ch1_idx[3:])
                    if ref_idx in self.main_window.reference_data:
                        ref_data = self.main_window.reference_data[ref_idx]
                        # Convert x from ns to current time units
                        x1 = ref_data['x_ns'] / self.state.nsunits
                        y1 = ref_data['y']
                    else:
                        # Reference doesn't exist, use zeros
                        # Check if data is available
                        if xy_data_array[0] is not None:
                            x1, y1 = xy_data_array[0]  # Get array shape from first channel
                            y1 = np.zeros_like(y1)
                        else:
                            # No data available yet, return empty results
                            return results
                elif ch1_idx in results:
                    # It's a math channel - get from results
                    x1, y1 = results[ch1_idx]
                else:
                    # The source math channel has no result this frame (e.g. its own input went
                    # away when interleaving was turned on), so neither does this one
                    continue
            else:
                # It's a regular channel
                # Check if data is available
                if ch1_idx < len(xy_data_array) and xy_data_array[ch1_idx] is not None:
                    x1, y1 = xy_data_array[ch1_idx]
                else:
                    # No data available yet, return empty results
                    return results

            # Perform the operation
            ok = True  # cleared by a custom operation that failed and reported it
            try:
                if self.is_two_channel_operation(operation):
                    # Two-channel operations
                    ch2_idx = math_def['ch2']

                    # Get the data for channel 2 - check if it's a math channel, reference channel, or regular channel
                    if isinstance(ch2_idx, str):
                        if ch2_idx.startswith("Ref"):
                            # It's a reference channel - get from reference_data
                            ref_idx = int(ch2_idx[3:])
                            if ref_idx in self.main_window.reference_data:
                                ref_data = self.main_window.reference_data[ref_idx]
                                # Convert x from ns to current time units
                                x2 = ref_data['x_ns'] / self.state.nsunits
                                y2 = ref_data['y']
                            else:
                                # Reference doesn't exist, use zeros
                                # Check if data is available
                                if xy_data_array[0] is not None:
                                    x2, y2 = xy_data_array[0]  # Get array shape from first channel
                                    y2 = np.zeros_like(y2)
                                else:
                                    # No data available yet, skip this math channel
                                    continue
                        elif ch2_idx in results:
                            # It's a math channel - get from results
                            x2, y2 = results[ch2_idx]
                        else:
                            # The source math channel has no result this frame, so skip this one
                            continue
                    else:
                        # It's a regular channel
                        # Check if data is available
                        if ch2_idx < len(xy_data_array) and xy_data_array[ch2_idx] is not None:
                            x2, y2 = xy_data_array[ch2_idx]
                        else:
                            # No data available yet, skip this math channel
                            continue

                    # Ensure arrays have matching lengths (handle two-channel mode differences)
                    if len(y1) != len(y2):
                        # Upsample the shorter array to match the longer one
                        if len(y1) < len(y2):
                            # Interpolate y1 to match y2's length
                            y1 = np.interp(x2, x1, y1)
                            x1 = x2.copy()
                        else:
                            # Interpolate y2 to match y1's length
                            y2 = np.interp(x1, x2, y2)
                            x2 = x1.copy()

                    # Use x1 as the x-axis for the result (both are now the same length)
                    x_result = x1.copy()

                    if operation == '-' or operation == 'A-B':
                        y_result = y1 - y2
                    elif operation == '+' or operation == 'A+B':
                        y_result = y1 + y2
                    elif operation == '*' or operation == 'A*B':
                        y_result = y1 * y2
                    elif operation == '/' or operation == 'A/B':
                        # Avoid division by zero
                        with np.errstate(divide='ignore', invalid='ignore'):
                            y_result = np.where(y2 != 0, y1 / y2, 0)
                    elif operation == 'min(A,B)':
                        y_result = np.minimum(y1, y2)
                    elif operation == 'max(A,B)':
                        y_result = np.maximum(y1, y2)
                    else:
                        # Check if it's a custom two-channel operation
                        custom_op = next((op for op in self.custom_operations if op['name'] == operation), None)
                        if custom_op and custom_op['is_two_channel']:
                            # Evaluate custom expression with A=y1, B=y2
                            y_result, ok = self._evaluate_custom_operation(math_def['name'], custom_op, y1, y2)
                        else:
                            y_result = np.zeros_like(y1)
                else:
                    # Single-channel operations
                    # Use x1 as the x-axis for the result
                    x_result = x1.copy()

                    if operation == 'Invert':
                        y_result = -y1
                    elif operation == 'Abs':
                        y_result = np.abs(y1)
                    elif operation == 'Square':
                        y_result = y1 * y1
                    elif operation == 'Sqrt':
                        y_result = np.sqrt(np.abs(y1))
                    elif operation == 'Log':
                        with np.errstate(divide='ignore', invalid='ignore'):
                            y_result = np.where(y1 > 0, np.log10(y1), 0)
                    elif operation == 'Exp':
                        with np.errstate(over='ignore'):
                            y_result = np.exp(y1)
                            # Clip to reasonable values to avoid overflow display issues
                            y_result = np.clip(y_result, -1e10, 1e10)
                    elif operation == 'Integrate':
                        # Numerical integration using cumulative trapezoidal rule
                        # dx = time step (assume uniform spacing)
                        if len(x1) > 1:
                            dx = x1[1] - x1[0]
                            y_result = np.cumsum(y1) * dx
                        else:
                            y_result = y1.copy()
                    elif operation == 'Differentiate':
                        # Numerical differentiation
                        if len(x1) > 1:
                            dx = x1[1] - x1[0]
                            y_result = np.gradient(y1, dx)
                        else:
                            y_result = np.zeros_like(y1)
                    elif operation == 'Envelope':
                        # Simple envelope detection using max of absolute value in sliding window
                        window_size = max(10, len(y1) // 100)  # 1% of data or min 10 points
                        y_abs = np.abs(y1)
                        y_result = np.zeros_like(y1)
                        for i in range(len(y1)):
                            start = max(0, i - window_size // 2)
                            end = min(len(y1), i + window_size // 2 + 1)
                            y_result[i] = np.max(y_abs[start:end])
                    elif operation == 'Smooth':
                        # Moving average smoothing
                        window_size = 10  # this is how many samples we average
                        # Use the first input channel's resamp if it's a regular channel, otherwise use active channel
                        resamp_factor = self.state.doresamp[ch1_idx] if isinstance(ch1_idx, int) else self.state.doresamp[self.state.activexychannel]
                        if resamp_factor: window_size *= resamp_factor
                        y_result = np.zeros_like(y1)
                        for i in range(len(y1)):
                            start = max(0, i - window_size // 2)
                            end = min(len(y1), i + window_size // 2 + 1)
                            y_result[i] = np.mean(y1[start:end])
                    elif operation == 'Minimum':
                        # Running minimum - track minimum value seen at each time point
                        math_name = math_def['name']
                        # Check if we need to reset (first time, or array size changed due to doresamp)
                        # (.get: channels restored from a setup file have no entry yet)
                        if (self.running_minmax.get(math_name) is None or
                            len(self.running_minmax[math_name]['min']) != len(y1)):
                            # Initialize/reinitialize with current data
                            self.running_minmax[math_name] = {'min': y1.copy(), 'max': y1.copy()}
                            y_result = y1.copy()
                        else:
                            # Update running minimum
                            self.running_minmax[math_name]['min'] = np.minimum(
                                self.running_minmax[math_name]['min'], y1
                            )
                            y_result = self.running_minmax[math_name]['min'].copy()
                    elif operation == 'Maximum':
                        # Running maximum - track maximum value seen at each time point
                        math_name = math_def['name']
                        # Check if we need to reset (first time, or array size changed due to doresamp)
                        if (self.running_minmax.get(math_name) is None or
                            len(self.running_minmax[math_name]['max']) != len(y1)):
                            # Initialize/reinitialize with current data
                            self.running_minmax[math_name] = {'min': y1.copy(), 'max': y1.copy()}
                            y_result = y1.copy()
                        else:
                            # Update running maximum
                            self.running_minmax[math_name]['max'] = np.maximum(
                                self.running_minmax[math_name]['max'], y1
                            )
                            y_result = self.running_minmax[math_name]['max'].copy()
                    elif operation == 'AC Coupling':
                        # Remove DC offset (AC coupling)
                        y_result = y1 - np.mean(y1)
                    elif operation == 'Time Shift':
                        # Time shift operation
                        shift_config = math_def.get('operation_config')
                        if shift_config:
                            y_result = self._apply_time_shift(y1, x1, shift_config)
                        else:
                            # No shift config, just pass through
                            y_result = y1.copy()
                    elif self.is_filter_operation(operation):
                        # Digital filter operations
                        filter_config = math_def.get('operation_config')
                        if filter_config:
                            y_result = self._apply_digital_filter(y1, x1, operation, filter_config)
                        else:
                            # No filter config, just pass through
                            y_result = y1.copy()
                    else:
                        # Check if it's a custom single-channel operation
                        custom_op = next((op for op in self.custom_operations if op['name'] == operation), None)
                        if custom_op and not custom_op['is_two_channel']:
                            # Evaluate custom expression with A=y1
                            y_result, ok = self._evaluate_custom_operation(math_def['name'], custom_op, y1)
                        else:
                            y_result = np.zeros_like(y1)

                results[math_def['name']] = (x_result, y_result)
                if ok:
                    self._clear_math_error(math_def['name'])
            except Exception as e:
                self._report_math_error(math_def['name'], f"error calculating: {e}")
                results[math_def['name']] = (x1.copy(), np.zeros_like(y1))

        return results

    def take_reference_waveform(self):
        """Take a reference waveform of the currently selected math channel.
        Uses non-resampled data to ensure correct FFT and math operations."""
        current_row = self.math_list.currentRow()
        if current_row < 0 or current_row >= len(self.math_channels):
            return

        math_def = self.math_channels[current_row]
        math_name = math_def['name']

        # Get the non-resampled math channel data (important for math channels and FFT)
        # Check if we have the non-resampled version in main_window
        if hasattr(self.main_window, 'math_results_noresamp') and math_name in self.main_window.math_results_noresamp:
            x_data, y_data = self.main_window.math_results_noresamp[math_name]

            # Convert the x-axis data to nanoseconds for storage
            x_data_in_ns = x_data * self.state.nsunits
            y_data = np.copy(y_data)  # Make a copy

            # Determine doresamp for this math channel based on its source
            ch1_idx = math_def['ch1']
            if isinstance(ch1_idx, str):
                # Source is a reference or another math channel
                if ch1_idx.startswith("Ref"):
                    # Get doresamp from the reference
                    ref_idx = int(ch1_idx[3:])
                    if ref_idx in self.main_window.reference_data:
                        doresamp_for_ref = self.main_window.reference_data[ref_idx].get('doresamp', 1)
                    else:
                        doresamp_for_ref = 1
                else:
                    # Source is another math channel - get its doresamp from its reference
                    if ch1_idx in self.main_window.math_reference_data:
                        doresamp_for_ref = self.main_window.math_reference_data[ch1_idx].get('doresamp', 1)
                    else:
                        doresamp_for_ref = 1
            else:
                # Source is a regular channel
                doresamp_for_ref = self.state.doresamp[ch1_idx]

            # Get current line width for this math channel
            line_width = math_def.get('width', 2)

            # Store the reference data with doresamp and width info
            self.main_window.math_reference_data[math_name] = {
                'x_ns': x_data_in_ns,
                'y': y_data,
                'doresamp': doresamp_for_ref,
                'width': line_width
            }

            # Set the reference visibility to True for this math channel
            self.main_window.math_reference_visible[math_name] = True

            # Update the checkbox to reflect the new visibility state
            self.update_button_states()

            # Update the Clear all menu state in main window
            self.main_window.update_clear_all_reference_state()

            # Trigger a redraw to show the new reference immediately
            self.main_window.time_changed()

    def toggle_reference_visibility(self):
        """Toggle visibility of the reference waveform for the currently selected math channel."""
        current_row = self.math_list.currentRow()
        if current_row < 0 or current_row >= len(self.math_channels):
            return

        math_def = self.math_channels[current_row]
        math_name = math_def['name']

        # Toggle the visibility state
        is_checked = self.show_reference_button.isChecked()
        self.main_window.math_reference_visible[math_name] = is_checked

        # Trigger a redraw to apply the visibility change
        self.main_window.time_changed()

    def showEvent(self, event):
        """Called when window is shown."""
        super().showEvent(event)
        self.update_channel_list()
        self.sync_measure_button_state()

        # Position the window to the right of the main window
        main_geometry = self.main_window.geometry()

        # Calculate position: 10 pixels to the right of main window's right edge
        x = main_geometry.x() + main_geometry.width() + 10

        # Align bottom edges
        y = main_geometry.y() + main_geometry.height() - self.height() - 32

        self.move(x, y)
