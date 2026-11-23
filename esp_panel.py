from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import (QComboBox, QDialog, QSpinBox, QFormLayout,
                             QHBoxLayout, QLabel, QPushButton, QTabWidget,
                             QVBoxLayout, QWidget)

import hardware_config as config
from drive_panel import DrivePanel
from esp_protocol import MAX_FREQUENCY_HZ, nominal_speed


class ESPControlDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.parent_window = parent
        self.controller = parent.esp_controller
        self.setWindowTitle('Управление ЭСП')
        self.setMinimumWidth(520)
        self.setStyleSheet('''
            QDialog { background: #15232f; }
            QTabWidget::pane { border: 1px solid #304553; border-radius: 4px; }
            QTabBar::tab { background: #1b2e3d; color: #91a7b7; padding: 10px 18px; }
            QTabBar::tab:selected { background: #294758; color: #edf6fb; }
            QLabel { color: #e3edf4; }
            QPushButton { background: #253e50; color: #edf6fb; border: 1px solid #39566a;
                          border-radius: 4px; padding: 9px; min-width: 70px; }
            QPushButton:hover { background: #325269; }
            QPushButton:disabled { color: #71838e; background: #1b2e3d; }
            QPushButton#startBtn { background: #2d5a3d; color: #a8e6b8; }
            QPushButton#stopBtn { background: #5a2d2d; color: #e6a8a8; }
            QComboBox, QSpinBox { background: #10202c; color: #e3edf4;
                border: 1px solid #395061; padding: 6px; border-radius: 3px; }
        ''')
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.inputs = []
        self.statuses = []
        self.starts = []
        self.directions = []
        for mode in (1, 0):
            page = QWidget()
            column = QVBoxLayout(page)
            column.setSpacing(12)
            form = QFormLayout()
            form.setSpacing(12)
            direction = QComboBox()
            direction.addItem('По часовой стрелке', 1)
            direction.addItem('Против часовой стрелки', 0)
            self.directions.append(direction)
            if mode == 1:
                self.mode_label = QLabel()
                form.addRow('Режим радара:', self.mode_label)
                self.prog_speed = self.frequency_input()
                form.addRow('Частота импульсов:', self.prog_speed)
                self.inputs.append(self.prog_speed)
            else:
                self.manual_angle = QSpinBox()
                self.manual_angle.setRange(1, 360)
                self.manual_angle.setValue(10)
                self.manual_angle.setSuffix(' °')
                form.addRow('Угол поворота антенны:', self.manual_angle)
                self.manual_speed = self.frequency_input()
                form.addRow('Частота импульсов:', self.manual_speed)
                self.inputs.extend((self.manual_angle, self.manual_speed))
            speed_field = self.prog_speed if mode == 1 else self.manual_speed
            nominal = QLabel()
            nominal.setWordWrap(True)
            form.addRow('Скорость по частоте:', nominal)
            speed_field.valueChanged.connect(
                lambda frequency, label=nominal: self.show_nominal_speed(label, frequency))
            self.show_nominal_speed(nominal, speed_field.value())
            form.addRow('Направление:', direction)
            self.inputs.append(direction)
            column.addLayout(form)
            row = QHBoxLayout()
            start = QPushButton('Старт')
            start.setObjectName('startBtn')
            start.setAutoDefault(False)
            start.clicked.connect(self.on_start)
            self.starts.append(start)
            stop = QPushButton('■ Стоп')
            stop.setObjectName('stopBtn')
            stop.setAutoDefault(False)
            stop.clicked.connect(self.on_stop)
            row.addWidget(start)
            row.addWidget(stop)
            column.addLayout(row)
            status = QLabel('Готов к работе.')
            status.setWordWrap(True)
            status.setMinimumHeight(42)
            self.statuses.append(status)
            column.addWidget(status)
            column.addStretch()
            self.tabs.addTab(page, 'Автоматическое' if mode else 'Ручное')
        self.drive_panel = DrivePanel(parent)
        self.tabs.addTab(self.drive_panel, 'Актуатор')
        self.feedback_label = QLabel()
        self.feedback_label.setWordWrap(True)
        self.feedback_label.setMinimumHeight(42)
        layout.addWidget(self.feedback_label)
        self.previous_tab = 0
        self.tabs.currentChanged.connect(self.on_tab_changed)
        self.update_radar_mode()
        self.update_feedback()
        self.adjustSize()

    @staticmethod
    def show_nominal_speed(label, frequency):
        try:
            speed = nominal_speed(frequency)
            label.setText(f'{speed:.2f} °/с · {360 / speed:.2f} с/оборот')
        except ValueError as exc:
            label.setText(str(exc))

    def update_feedback(self):
        position = self.controller.position
        if position is None:
            text = 'Положение ЭСП: ожидается ответ.'
        else:
            state = 'получено' if self.controller.position_fresh else 'данные устарели'
            text = (f'Положение ЭСП: {position.angle:.2f}° · '
                    f'азимут на карте: {self.parent_window.canvas.azimuth:.2f}° · {state}.')
        error = self.controller.feedback_error or self.controller.poll_error
        if error:
            text += '\n' + error
        if self.controller.motion and self.controller.motion.mode == 0:
            text += '\nРучной поворот: положение обновляется только при ответах ЭСП.'
        self.feedback_label.setText(text)

    def frequency_input(self):
        field = QSpinBox()
        field.setRange(1, MAX_FREQUENCY_HZ)
        field.setValue(config.ESP_DEFAULT_FREQUENCY_HZ)
        field.setSuffix(' Гц')
        return field

    def set_status(self, text):
        for label in self.statuses:
            label.setText(text)

    def update_radar_mode(self):
        if self.controller.active and self.controller.motion.mode == 1:
            if not self.stop_active():
                return
        range_m = self.parent_window.radar_range
        self.mode_label.setText(f'{range_m // 1000} км')
        self.update_controls()

    def update_controls(self):
        can_start = self.controller.can_start
        for widget in self.inputs:
            widget.setEnabled(can_start)
        for start in self.starts:
            start.setEnabled(can_start)

    def on_start(self):
        index = self.tabs.currentIndex()
        if index not in (0, 1):
            return
        speed = self.prog_speed.value() if index == 0 else self.manual_speed.value()
        angle = 0 if index == 0 else self.manual_angle.value()
        try:
            self.controller.start(1 if index == 0 else 0, self.directions[index].currentData(),
                                  speed, angle)
        except (OSError, ValueError) as exc:
            self.set_status(str(exc))
            return
        self.update_controls()
        self.parent_window.update_esp_feedback()
        motion = self.controller.motion
        action = 'Непрерывное вращение' if motion.mode == 1 else f'Поворот на {motion.angle}°'
        self.set_status(f'Команда отправлена: {action.lower()}, {motion.speed} Гц.')

    def on_stop(self):
        return self.stop_active(force=True)

    def stop_active(self, force=False):
        if not self.controller.active and not force:
            return True
        index = min(self.tabs.currentIndex(), 1)
        try:
            self.controller.stop(self.directions[index].currentData())
        except (OSError, ValueError) as exc:
            self.set_status(f'Стоп не отправлен: {exc}')
            self.update_controls()
            return False
        self.update_controls()
        self.parent_window.update_esp_feedback()
        self.set_status('Команда «Стоп» отправлена.')
        return True

    def stop_all(self):
        esp_stopped = self.stop_active()
        self.drive_panel.stop_if_active()
        return esp_stopped and self.drive_panel.active_endpoint is None

    def on_tab_changed(self, index):
        if not self.stop_all():
            self.tabs.blockSignals(True)
            self.tabs.setCurrentIndex(self.previous_tab)
            self.tabs.blockSignals(False)
            return
        self.previous_tab = index

    def changeEvent(self, event):
        if event.type() == QEvent.ActivationChange and not self.isActiveWindow() and hasattr(self, 'drive_panel'):
            self.drive_panel.stop_if_active()
        super().changeEvent(event)

    def closeEvent(self, event):
        if self.stop_all():
            event.accept()
        else:
            event.ignore()

    def done(self, result):
        if self.stop_all():
            super().done(result)

    def hideEvent(self, event):
        self.stop_all()
        super().hideEvent(event)
