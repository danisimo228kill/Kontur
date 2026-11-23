import socket

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (QHBoxLayout, QLabel,
                             QPushButton, QVBoxLayout, QWidget)


import hardware_config as config


class DrivePanel(QWidget):
    def __init__(self, window):
        super().__init__()
        self.active_endpoint = None
        self.active_command = None
        self.sender = None

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        middle = QHBoxLayout()
        frame = QWidget()
        frame.setObjectName('actuatorControls')
        frame.setFixedWidth(120)
        frame.setStyleSheet("""
            QWidget#actuatorControls { border: 1px solid #304553; border-radius: 4px; }
            QPushButton { background: #253e50; color: #59dbdf; border: 1px solid #39566a;
                          border-radius: 4px; font-size: 22px; padding: 0; min-width: 0; }
            QPushButton:hover { background: #325269; }
            QPushButton:pressed { background: #1a2a38; }
        """)
        arrows = QVBoxLayout(frame)
        arrows.setContentsMargins(12, 8, 20, 8)
        arrows.setSpacing(8)
        self.up = QPushButton('▲')
        self.down = QPushButton('▼')
        for button, name in ((self.up, 'Вверх'), (self.down, 'Вниз')):
            button.setAccessibleName(name)
            button.setToolTip(f'{name} — удерживайте для движения, отпустите для остановки')
            button.setAutoDefault(False)
            button.setFixedSize(70, 50)
            arrows.addWidget(button)
        middle.addWidget(frame)
        middle.addSpacing(8)

        controls = QVBoxLayout()
        hint = QLabel('Удерживайте стрелку для движения.\nОтпустите для остановки.')
        hint.setWordWrap(True)
        controls.addWidget(hint)
        self.stop = QPushButton('■ Стоп')
        self.stop.setObjectName('stopBtn')
        self.stop.setAutoDefault(False)
        controls.addWidget(self.stop)
        middle.addLayout(controls, 1)
        layout.addLayout(middle)
        self.status = QLabel('Готов к работе.')
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setStyleSheet('padding: 6px; color: #91a7b7; font-size: 12px;')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch()

        self.up.pressed.connect(lambda: self.start(1))
        self.down.pressed.connect(lambda: self.start(2))
        self.up.released.connect(lambda: self.release(1))
        self.down.released.connect(lambda: self.release(2))
        self.stop.pressed.connect(self.send_stop)

    def endpoint(self):
        return config.ACTUATOR_IP, config.ACTUATOR_PORT

    def transmit(self, command, endpoint):
        try:
            if self.sender is None:
                self.sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.sender.setblocking(False)
            if self.sender.sendto(bytes([command]), endpoint) != 1:
                raise OSError('Команда отправлена не полностью.')
        except OSError as exc:
            self.status.setText(f'Ошибка отправки: {exc}')
            return False
        action = {0: 'стоп', 1: 'вверх', 2: 'вниз'}[command]
        self.status.setText(f'Команда «{action}» отправлена.')
        return True

    def start(self, command):
        if self.active_endpoint:
            return
        endpoint = self.endpoint()
        if endpoint and self.transmit(command, endpoint):
            self.active_endpoint = endpoint
            self.active_command = command

    def send_stop(self):
        endpoint = self.active_endpoint or self.endpoint()
        if endpoint and self.transmit(0, endpoint):
            self.active_endpoint = self.active_command = None
            self.sender.close()
            self.sender = None

    def release(self, command):
        if self.active_command == command:
            self.send_stop()

    def stop_if_active(self):
        if self.active_endpoint:
            self.send_stop()

    def hideEvent(self, event):
        self.stop_if_active()
        super().hideEvent(event)
