import re
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFontDatabase
from PyQt5.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QInputDialog,
                             QLabel, QListWidget, QPlainTextEdit, QPushButton,
                             QSplitter, QTabWidget, QVBoxLayout)

from dd3_protocol import CHANNELS, HEADER, STATUS_NAMES, decode_service_reply


MESSAGE_NAMES = {
    0x01: 'SET_THRESHOLDS', 0x02: 'LOAD_PSP', 0x03: 'SET_VECTOR_SELECT',
    0x04: 'SNAPSHOT', 0x05: 'GET_STATUS', 0x06: 'SET_EXT_TIME',
    0x07: 'SET_AZIMUTH', 0x08: 'SET_FUNC_MODE', 0x09: 'SCAN_CTRL',
    0x0A: 'MEM_RESET', 0x0B: 'MEM_FLUSH', 0x0C: 'CORR_RESET',
    0x0D: 'LOAD_SYNTH', 0x0E: 'GET_ADC_OR', 0x0F: 'LOAD_AD8370',
    0x10: 'MEM_CHUNK_ACK', 0x11: 'GET_LIR', 0x12: 'SET_USER_SW',
    0x13: 'SET_PDMA_MODE', 0x81: 'CMD_ACK', 0x82: 'SNAPSHOT_RSP',
    0x83: 'STATUS_RSP', 0x84: 'MEM_CHUNK', 0x85: 'PSP_PROGRESS',
    0x86: 'SYNTH_RSP', 0x87: 'ADC_OR_RSP', 0x88: 'LIR_RSP',
}
BODY_SIZES = {
    0x01: 32, 0x04: 0, 0x05: 0, 0x06: 4, 0x07: 16, 0x08: 1,
    0x09: 1, 0x0A: 0, 0x0B: 1, 0x0C: 0, 0x0D: 48, 0x0E: 0,
    0x0F: 8, 0x10: 7, 0x11: 0, 0x12: 1, 0x13: 1, 0x81: 0,
    0x82: 32, 0x83: 48, 0x86: 8, 0x87: 32, 0x88: 4,
}
FRAME_LINE = re.compile(r'\b(RX|TX)\s+(\d+)\s+байт\w*\s*(.*)$', re.I)
MAX_LOG_BYTES = 8 * 1024 * 1024


def describe_frame(packet, logged_direction=None):
    if len(packet) < HEADER.size:
        raise ValueError(f'Заголовок неполный: {len(packet)} из {HEADER.size} байт.')
    magic, version, kind, flags, status, seq, length, reserved = HEADER.unpack_from(packet)
    if magic not in (b'RP', b'PR'):
        raise ValueError(f'Неизвестная сигнатура {magic.hex().upper()}.')
    if version != 1:
        raise ValueError(f'Неизвестная версия заголовка: {version}.')
    is_reply = bool(kind & 0x80)
    body = packet[HEADER.size:]
    direction = 'RX' if is_reply else 'TX'
    name = MESSAGE_NAMES.get(kind, 'Неизвестный тип')
    title = f'{direction}  {name}  ·  seq {seq}'
    status_name = STATUS_NAMES.get(status, 'неизвестный код') if status else 'OK'
    lines = [
        f'{name} (0x{kind:02X})', 'Плата → ПК' if is_reply else 'ПК → плата',
        f'Сигнатура {magic.decode("ascii")}   Версия {version}   seq {seq}',
        f'Датаграмма {len(packet)} байт   Тело {len(body)} байт   payload_len {length}',
        f'Флаги 0x{flags:02X}   Статус {status} ({status_name})',
    ]
    errors = []
    if logged_direction and logged_direction != direction:
        errors.append('Направление в журнале не совпадает с типом пакета.')
    if bool(flags & 2) != is_reply or flags & ~3 or reserved:
        errors.append('Ошибка флагов или резервного поля заголовка.')
    if status and not is_reply:
        errors.append('Ненулевой статус в запросе.')
    legacy = magic == b'PR' or (is_reply and length == len(body))
    expected_length = len(body) if legacy or not is_reply else len(packet)
    if length != expected_length:
        errors.append(f'Неверное поле payload_len: ожидалось {expected_length}.')
    if legacy:
        lines.append('Признаки прежнего формата DD3.')
        if is_reply and length == len(body):
            lines.append(f'payload_len содержит только размер тела. В примерах v2 указано {len(packet)}.')
        if kind == 0x83:
            lines.append('Раскладка полей статуса зависит от версии платы.')
    if kind not in MESSAGE_NAMES:
        errors.append('Этот тип сообщения не описан в протоколе.')
    if not legacy and (not status or kind == 0x81):
        size = BODY_SIZES.get(kind)
        if size is not None and len(body) != size:
            errors.append(f'Для {name} требуется тело {size} байт.')
        if kind == 0x02 and not 9 <= len(body) <= 264:
            errors.append('Размер фрагмента ПСП выходит за диапазон протокола.')
        if kind == 0x84 and (not 12 <= len(body) <= 1356 or (len(body) - 12) % 64):
            errors.append('Размер фрагмента памяти не соответствует формату записей.')
    if legacy and not errors and kind == 0x82 and not status:
        if len(body) == CHANNELS.size:
            lines.extend(f'Канал {i}: {v}' for i, v in enumerate(CHANNELS.unpack(body), 1))
        else:
            errors.append(f'Для {name} требуется тело {CHANNELS.size} байт.')
    if not legacy and not errors and kind in (0x81, 0x82, 0x83, 0x87, 0x88):
        try:
            reply = decode_service_reply(packet)
        except ValueError as exc:
            errors.append(str(exc))
        else:
            if reply.status_fields:
                lines.extend(f'{key} = {value}' for key, value in reply.status_fields.items())
            elif reply.azimuth_raw is not None:
                lines.append(f'Отсчёт ЛИР-ДА: {reply.azimuth_raw}')
            if reply.channels:
                lines.extend(f'Канал {i}: {v}' for i, v in enumerate(reply.channels, 1))
            if reply.adc_counts:
                lines.extend(f'АЦП {i}: {v} ({v / 3000000:.4f} %)'
                             for i, v in enumerate(reply.adc_counts, 1))
    if not legacy and not errors and kind == 0x86 and status == 0:
        if any(body[4:]):
            errors.append('Резервные байты SYNTH_RSP содержат ненулевые значения.')
        else:
            lines.append('MUXOUT 1–4: ' + ', '.join(str(v) for v in body[:4]))
    if kind == 0x03 or kind == 0x85:
        lines.append('Не реализовано в прошивке по протоколу v2.')
    elif kind == 0x07:
        lines.append('Устаревшая команда.')
    if errors:
        title += '  ·  ошибка'
        lines.extend(errors)
    elif status:
        title += f'  ·  {status_name}'
    return title, '\n'.join(lines)


def read_hex_frame(data, direction=None, logged_size=None):
    if '…' in data or '...' in data:
        raise ValueError('Журнал содержит только начало датаграммы.')
    try:
        packet = bytes.fromhex(data)
    except ValueError:
        raise ValueError('Ожидались полные шестнадцатеричные байты.') from None
    if not packet:
        raise ValueError('В строке нет байтов датаграммы.')
    if len(packet) > 65507:
        raise ValueError('Превышен максимальный размер UDP-датаграммы IPv4.')
    if logged_size is not None and len(packet) != logged_size:
        raise ValueError(f'В журнале указано {logged_size} байт, доступно {len(packet)}.')
    return describe_frame(packet, direction)


def log_frames(source):
    frames = []
    for line_number, line in enumerate(source.splitlines(), 1):
        match = FRAME_LINE.search(line)
        if not match:
            continue
        try:
            title, detail = read_hex_frame(match[3], match[1].upper(), int(match[2]))
        except ValueError as exc:
            title, detail = 'Ошибка', str(exc)
        frames.append((f'{line_number}. {title}', line[:match.start()].strip() + '\n' + detail))
    return frames


class DD3LogDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Просмотр журнала DD3')
        self.resize(710, 495)
        layout = QVBoxLayout(self)
        actions = QHBoxLayout()
        open_button = QPushButton('Открыть файл…')
        open_button.clicked.connect(self.open_file)
        actions.addWidget(open_button)
        hex_button = QPushButton('Ввести HEX…')
        hex_button.clicked.connect(self.enter_hex)
        actions.addWidget(hex_button)
        actions.addStretch()
        layout.addLayout(actions)
        self.source = QLabel('Выбери журнал или введи байты датаграммы.')
        self.source.setTextFormat(Qt.PlainText)
        self.source.setWordWrap(True)
        layout.addWidget(self.source)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        split = QSplitter(Qt.Horizontal)
        self.frames = QListWidget()
        self.details = self.text_area()
        split.addWidget(self.frames)
        split.addWidget(self.details)
        split.setStretchFactor(1, 1)
        self.tabs.addTab(split, 'Кадры')
        self.original = self.text_area()
        self.tabs.addTab(self.original, 'Исходный текст')
        self.items = []
        self.frames.currentRowChanged.connect(self.show_frame)

    @staticmethod
    def text_area():
        area = QPlainTextEdit()
        area.setReadOnly(True)
        area.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        return area

    def show_frame(self, index):
        self.details.setPlainText(self.items[index][1] if 0 <= index < len(self.items) else '')

    def set_content(self, name, source, items):
        self.frames.clear()
        self.items = items
        self.frames.addItems([title for title, detail in items])
        self.original.setPlainText(source)
        self.source.setText(f'{name} · кадров: {len(items)}')
        self.tabs.setCurrentIndex(0 if items else 1)
        if items:
            self.frames.setCurrentRow(0)

    def open_file(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Открыть журнал DD3', '',
                                               'Журналы (*.txt *.log);;Все файлы (*)')
        if not path:
            return
        try:
            with open(path, 'rb') as stream:
                data = stream.read(MAX_LOG_BYTES + 1)
            if len(data) > MAX_LOG_BYTES:
                raise ValueError('Размер журнала превышает 8 МиБ.')
            source = data.decode('utf-8-sig')
        except (OSError, ValueError) as exc:
            self.source.setText(f'Не удалось открыть журнал: {exc}')
            return
        self.set_content(Path(path).name, source, log_frames(source))

    def enter_hex(self):
        source, accepted = QInputDialog.getMultiLineText(self, 'Кадр DD3', 'Байты UDP в HEX')
        if not accepted:
            return
        try:
            frame = read_hex_frame(source)
        except ValueError as exc:
            frame = ('Ошибка', str(exc))
        self.set_content('Введённый кадр', source, [frame])
