from datetime import datetime

from PyQt5.QtCore import QRegExp, QTimer, Qt
from PyQt5.QtGui import QFontDatabase, QRegExpValidator
from PyQt5.QtWidgets import (QAbstractItemView, QCheckBox, QDialog, QFileDialog,
                             QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                             QPlainTextEdit, QPushButton, QTableWidget,
                             QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

import hardware_config as config
from dd3_protocol import (COMMAND_NAMES, DD3Client, GET_ADC_OR, GET_LIR,
                          GET_STATUS, SET_EXT_TIME, SNAPSHOT)


STATUS_LABELS = (
    ('link_up', 'Линия 10G'),
    ('scan_busy', 'Сканирование'),
    ('mem_count', 'Записей в активном банке'),
    ('dump_active', 'Выгрузка памяти'),
    ('psp_busy', 'Загрузка ПСП'),
    ('func_mode', 'Режим сканирования'),
    ('lf_busy', 'Программирование усилителей'),
    ('azimuth', 'Отсчёт ЛИР-ДА'),
    ('time_ms', 'Метка платы, мс'),
    ('mem_count0', 'Записей в банке 0'),
    ('mem_count1', 'Записей в банке 1'),
    ('mem_full', 'Полные банки'),
    ('wr_bank', 'Банк записи'),
    ('pdma_mode', 'Режим выхода PDMA'),
    ('user_sw', 'Выходы USER_SW [7:0]'),
    ('dump_bank', 'Банк последней / текущей выгрузки'),
)


def status_value(field, value):
    if field == 'mem_full':
        banks = [str(i) for i in range(2) if value & (1 << i)]
        return ', '.join(banks) if banks else 'нет'
    if field == 'user_sw':
        return f'{value:08b}  (0x{value:02X})'
    if field == 'pdma_mode':
        return {0: '0 · 75 МГц', 1: '1 · ПСП 75 Мбит/с',
                2: '2 · ПСП 150 Мбит/с'}.get(value, str(value))
    if field == 'link_up':
        return 'есть' if value else 'нет'
    if field in ('scan_busy', 'dump_active', 'psp_busy', 'lf_busy'):
        return 'работает' if value else 'ожидание'
    return str(value)


class DD3Dialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Плата DD3')
        self.resize(610, 490)
        self.client = None
        self.command = None
        self.last_sample = None
        self.last_offset = None
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(40)
        self.poll_timer.timeout.connect(self.receive)
        self.next_read = QTimer(self)
        self.next_read.setSingleShot(True)
        self.next_read.timeout.connect(lambda: self.request(GET_LIR))
        self.fresh_timer = QTimer(self)
        self.fresh_timer.setSingleShot(True)
        self.fresh_timer.timeout.connect(self.show_last_sample)

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.make_angle_page()
        self.make_status_page()
        self.make_channels_page()
        self.make_log_page()
        self.state = QLabel('Опрос выключен.')
        self.state.setWordWrap(True)
        layout.addWidget(self.state)

        self.angle_button.clicked.connect(lambda: self.request(GET_LIR))
        self.auto.toggled.connect(self.toggle_auto)
        self.status_button.clicked.connect(lambda: self.request(GET_STATUS))
        self.snapshot.clicked.connect(lambda: self.request(SNAPSHOT))
        self.adc_button.clicked.connect(lambda: self.request(GET_ADC_OR))
        self.offset_button.clicked.connect(self.send_offset)
        self.offset_edit.textChanged.connect(self.update_controls)
        self.save.clicked.connect(self.save_log)
        self.open_log_button.clicked.connect(self.open_log)
        self.tabs.currentChanged.connect(self.tab_changed)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.update_controls()

    def page(self, name):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        self.tabs.addTab(widget, name)
        return layout

    def make_angle_page(self):
        layout = self.page('Угол')
        layout.addWidget(QLabel('Угол датчика ЛИР-ДА'))
        self.angle = QLabel('—')
        self.angle.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.angle.setStyleSheet('font-size: 32px; font-weight: bold;')
        layout.addWidget(self.angle)
        self.raw_count = QLabel('Отсчёт: —')
        self.raw_count.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.raw_count)
        self.scale = getattr(config, 'DD3_COUNTS_PER_REVOLUTION', None)
        if type(self.scale) is int and 1 <= self.scale <= 2 ** 32:
            scale_text = f'{self.scale:,}'.replace(',', ' ')
            scale_label = QLabel(f'Расчётная шкала: {scale_text} отсч./оборот')
        else:
            self.scale = None
            scale_label = QLabel('Расчётная шкала: ошибка настройки')
        scale_label.setWordWrap(True)
        layout.addWidget(scale_label)
        self.sample_time = QLabel('Показаний пока нет.')
        self.sample_time.setWordWrap(True)
        layout.addWidget(self.sample_time)
        actions = QHBoxLayout()
        self.angle_button = QPushButton('Прочитать угол')
        self.auto = QCheckBox('Обновлять раз в секунду')
        actions.addWidget(self.angle_button)
        actions.addWidget(self.auto)
        actions.addStretch()
        layout.addLayout(actions)
        layout.addStretch()

    def make_status_page(self):
        layout = self.page('Состояние')
        self.status_button = QPushButton('Прочитать состояние')
        layout.addWidget(self.status_button, 0, Qt.AlignLeft)
        self.status_table = self.table([label for _, label in STATUS_LABELS],
                                       ['Параметр', 'Значение'])
        layout.addWidget(self.status_table, 1)
        self.status_time = QLabel('Состояние ещё не прочитано.')
        self.status_time.setWordWrap(True)
        layout.addWidget(self.status_time)
        offset_label = QLabel('Смещение метки времени платы, мс')
        offset_label.setWordWrap(True)
        layout.addWidget(offset_label)
        offset_row = QHBoxLayout()
        self.offset_edit = QLineEdit()
        self.offset_edit.setPlaceholderText('0–4294967295')
        self.offset_edit.setToolTip('Целое число от 0 до 4294967295 мс')
        self.offset_edit.setValidator(QRegExpValidator(QRegExp('[0-9]*'), self.offset_edit))
        self.offset_button = QPushButton('Записать смещение')
        offset_row.addWidget(self.offset_edit)
        offset_row.addWidget(self.offset_button)
        layout.addLayout(offset_row)

    def make_channels_page(self):
        layout = self.page('Каналы')
        actions = QHBoxLayout()
        self.snapshot = QPushButton('Снимок каналов')
        self.adc_button = QPushButton('Перегрузки АЦП')
        actions.addWidget(self.snapshot)
        actions.addWidget(self.adc_button)
        actions.addStretch()
        layout.addLayout(actions)
        self.channels_table = self.table([str(i) for i in range(1, 9)],
                                         ['Канал', 'Сумма', 'Такты OR', 'Доля OR, %'])
        layout.addWidget(self.channels_table, 1)
        self.snapshot_time = QLabel('Снимок ещё не получен.')
        self.snapshot_time.setWordWrap(True)
        self.adc_time = QLabel('Перегрузки за последнюю секунду ещё не прочитаны.')
        self.adc_time.setWordWrap(True)
        layout.addWidget(self.snapshot_time)
        layout.addWidget(self.adc_time)

    @staticmethod
    def table(labels, columns):
        widget = QTableWidget(len(labels), len(columns))
        widget.setHorizontalHeaderLabels(columns)
        widget.verticalHeader().hide()
        widget.setEditTriggers(QAbstractItemView.NoEditTriggers)
        widget.setSelectionBehavior(QAbstractItemView.SelectRows)
        widget.setAlternatingRowColors(True)
        widget.setWordWrap(False)
        for row, label in enumerate(labels):
            for col in range(len(columns)):
                widget.setItem(row, col, QTableWidgetItem(label if col == 0 else '—'))
        widget.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        widget.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        widget.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        return widget

    def make_log_page(self):
        layout = self.page('Журнал')
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        layout.addWidget(self.log, 1)
        bottom = QHBoxLayout()
        self.open_log_button = QPushButton('Открыть журнал…')
        self.save = QPushButton('Сохранить журнал…')
        self.save.setEnabled(False)
        bottom.addWidget(self.open_log_button)
        bottom.addStretch()
        bottom.addWidget(self.save)
        layout.addLayout(bottom)

    def tab_changed(self, index):
        if index != 0 and self.auto.isChecked():
            self.auto.setChecked(False)

    def update_controls(self):
        idle = self.command is None and not self.auto.isChecked()
        for button in (self.angle_button, self.status_button, self.snapshot, self.adc_button):
            button.setEnabled(idle)
        self.auto.setEnabled(self.auto.isChecked() or idle)
        self.offset_edit.setEnabled(idle)
        value = self.offset_edit.text()
        valid_offset = (self.offset_edit.hasAcceptableInput() and 1 <= len(value) <= 10
                        and int(value) <= 0xffffffff)
        self.offset_button.setEnabled(idle and valid_offset)

    def record(self, message):
        stamp = datetime.now().isoformat(' ', timespec='milliseconds')
        self.log.appendPlainText(stamp + '  ' + message)
        self.save.setEnabled(True)

    def record_packet(self, direction, packet):
        data = ' '.join(f'{octet:02X}' for octet in packet)
        self.record(f'{direction} {len(packet)} байт  {data}')

    def toggle_auto(self, enabled):
        if enabled:
            self.request(GET_LIR)
        else:
            self.stop_reading('Автоопрос остановлен.')

    def stop_reading(self, message):
        self.next_read.stop()
        self.poll_timer.stop()
        if self.client is not None:
            self.client.close()
        self.command = None
        self.auto.blockSignals(True)
        self.auto.setChecked(False)
        self.auto.blockSignals(False)
        self.show_last_sample()
        self.state.setText(message)
        self.update_controls()

    def send_offset(self):
        if self.offset_button.isEnabled():
            self.request(SET_EXT_TIME, int(self.offset_edit.text()))

    def request(self, command, value=None):
        if self.command is not None:
            return
        try:
            if self.client is None:
                self.client = DD3Client(board_ip=config.DD3_IP, board_port=config.DD3_PORT,
                                        local_port=config.DD3_LOCAL_PORT, magic=config.DD3_MAGIC)
            seq = self.client.request(command, value)
        except (OSError, ValueError, RuntimeError) as exc:
            self.record(str(exc))
            self.stop_reading(str(exc))
            return
        self.command = command
        self.last_offset = value if command == SET_EXT_TIME else None
        name = COMMAND_NAMES[command]
        self.record(f'ПК → {config.DD3_IP}:{config.DD3_PORT}  {name}  seq={seq}')
        self.record_packet('TX', self.client.last_request)
        self.state.setText(f'Ожидается ответ на {name} (seq={seq}).')
        self.update_controls()
        self.poll_timer.start()

    def receive(self):
        if self.command is None:
            return
        try:
            reply = self.client.poll()
        except (OSError, ValueError, RuntimeError) as exc:
            self.record(str(exc))
            self.stop_reading(str(exc))
            return
        if reply is None:
            return
        command = self.command
        self.command = None
        self.poll_timer.stop()
        self.record(reply.message)
        if reply.raw:
            self.record_packet('RX', reply.raw)
        if not reply.ok:
            self.stop_reading(reply.message)
            return
        stamp = datetime.now().isoformat(' ', timespec='milliseconds')
        message = 'Ответ получен.'
        if command in (GET_LIR, GET_STATUS):
            self.show_angle(reply.azimuth_raw, stamp)
        if command == GET_STATUS:
            for row, (field, _) in enumerate(STATUS_LABELS):
                self.status_table.item(row, 1).setText(status_value(field, reply.status_fields[field]))
            self.status_time.setText('Состояние получено ' + stamp)
        elif command == SNAPSHOT:
            for row, val in enumerate(reply.channels):
                self.channels_table.item(row, 1).setText(str(val))
            self.snapshot_time.setText('Снимок получен ' + stamp)
        elif command == GET_ADC_OR:
            for row, count in enumerate(reply.adc_counts):
                percent = count * 100 / 300_000_000
                self.channels_table.item(row, 2).setText(str(count))
                self.channels_table.item(row, 3).setText(f'{percent:.9g}'.replace('.', ','))
            self.adc_time.setText('Перегрузки за последнюю секунду получены ' + stamp)
        elif command == SET_EXT_TIME:
            message = f'Плата подтвердила смещение {self.last_offset} мс.'
        self.state.setText(message)
        self.update_controls()
        if self.auto.isChecked():
            self.next_read.start(1000)

    def show_angle(self, count, stamp):
        self.raw_count.setText(f'Отсчёт: {count:,}'.replace(',', ' '))
        if self.scale is None:
            self.angle.setText('—')
        else:
            ticks = count % self.scale
            millis = ((ticks * 360000 + self.scale // 2) // self.scale) % 360000
            whole, fraction = divmod(millis, 1000)
            degrees = f'{whole},{fraction:03d}'.rstrip('0').rstrip(',')
            self.angle.setText(degrees + '°')
        self.last_sample = stamp
        self.sample_time.setText('Получено ' + stamp)
        self.fresh_timer.start(3000)

    def show_last_sample(self):
        self.fresh_timer.stop()
        if self.last_sample is not None:
            self.sample_time.setText('Последнее показание от ' + self.last_sample + ' · обновлений нет')

    def save_log(self):
        default = datetime.now().strftime('DD3-%Y%m%d-%H%M%S.txt')
        path, _ = QFileDialog.getSaveFileName(self, 'Сохранить журнал', default,
                                              'Текстовый журнал (*.txt)')
        if not path:
            return
        try:
            with open(path, 'w', encoding='utf-8') as output:
                output.write(self.log.toPlainText() + '\n')
        except OSError as exc:
            self.record(f'Не удалось сохранить журнал: {exc}')

    def open_log(self):
        from dd3_log_view import DD3LogDialog
        DD3LogDialog(self).exec_()

    def hideEvent(self, event):
        self.stop_reading('Опрос выключен.')
        super().hideEvent(event)
