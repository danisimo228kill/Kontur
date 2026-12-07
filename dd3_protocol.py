import ipaddress
import math
import secrets
import socket
import struct
import time
from dataclasses import dataclass, field
from typing import Optional

import hardware_config as config

SNAPSHOT = 0x04
GET_STATUS = 0x05
SET_EXT_TIME = 0x06
GET_ADC_OR = 0x0E
GET_LIR = 0x11
CMD_ACK = 0x81
SNAPSHOT_RSP = 0x82
STATUS_RSP = 0x83
ADC_OR_RSP = 0x87
LIR_RSP = 0x88
MAGIC = b'RP'
HEADER = struct.Struct('<2sBBBBHII')
CHANNELS = struct.Struct('<8i')
ADC_COUNTS = struct.Struct('<8I')
UINT32 = struct.Struct('<I')
STATUS = struct.Struct('<BBHBBBBIIHHBBBBB23s')
STATUS_FIELDS = (
    'link_up', 'scan_busy', 'mem_count', 'dump_active', 'psp_busy', 'func_mode',
    'lf_busy', 'azimuth', 'time_ms', 'mem_count0', 'mem_count1', 'mem_full',
    'wr_bank', 'pdma_mode', 'user_sw', 'dump_bank',
)
COMMAND_NAMES = {
    SNAPSHOT: 'SNAPSHOT', GET_STATUS: 'GET_STATUS', SET_EXT_TIME: 'SET_EXT_TIME',
    GET_ADC_OR: 'GET_ADC_OR', GET_LIR: 'GET_LIR',
}
RESPONSE_TYPES = {
    SNAPSHOT: SNAPSHOT_RSP, GET_STATUS: STATUS_RSP, SET_EXT_TIME: CMD_ACK,
    GET_ADC_OR: ADC_OR_RSP, GET_LIR: LIR_RSP,
}
RESPONSE_FORMATS = {SNAPSHOT_RSP: CHANNELS, STATUS_RSP: STATUS, ADC_OR_RSP: ADC_COUNTS, LIR_RSP: UINT32}
STATUS_NAMES = {
    1: 'BAD_MAGIC', 2: 'BAD_LENGTH', 3: 'BAD_PARAM',
    4: 'BUSY', 5: 'NOT_READY', 6: 'TIMEOUT_PEER', 7: 'OVERFLOW',
}


@dataclass(frozen=True)
class Reply:
    ok: bool
    message: str
    raw: bytes = b''
    payload: bytes = b''
    channels: tuple = ()
    azimuth_raw: Optional[int] = None
    status_fields: dict = field(default_factory=dict)
    adc_counts: tuple = ()


def decode_service_reply(packet):
    if len(packet) < HEADER.size:
        raise ValueError('Датаграмма платы короче заголовка.')
    magic, version, kind, flags, status, _, length, reserved = HEADER.unpack_from(packet)
    if magic != MAGIC:
        raise ValueError(f'Некорректная сигнатура ответа {magic.hex()}.')
    if version != 1:
        raise ValueError(f'Получена неподдерживаемая версия {version}.')
    if reserved or flags & ~3 or not flags & 2:
        raise ValueError('Некорректные флаги или резервное поле заголовка ответа.')
    if length != len(packet):
        raise ValueError(f'В заголовке ответа указано {length} байт, длина датаграммы {len(packet)}.')
    if kind != CMD_ACK and kind not in RESPONSE_FORMATS:
        raise ValueError(f'Неизвестный тип сервисного ответа 0x{kind:02X}.')

    payload = packet[HEADER.size:]
    if kind == CMD_ACK and payload:
        raise ValueError('Ответ CMD_ACK должен содержать только заголовок.')
    if status:
        name = STATUS_NAMES.get(status, 'неизвестный код')
        return Reply(False, f'Плата вернула ошибку {status} ({name}).', packet, payload)
    if kind == CMD_ACK:
        return Reply(True, 'CMD_ACK. Команда принята.', packet)
    body = RESPONSE_FORMATS[kind]
    if len(payload) != body.size:
        raise ValueError(f'В теле ответа {len(payload)} байт вместо {body.size}.')
    values = body.unpack(payload)
    if kind == SNAPSHOT_RSP:
        text = ', '.join(str(value) for value in values)
        return Reply(True, f'SNAPSHOT_RSP. Каналы 1–8: {text}.', packet, payload, channels=values)
    if kind == ADC_OR_RSP:
        text = ', '.join(str(value) for value in values)
        return Reply(True, f'ADC_OR_RSP. Счётчики 1–8: {text}.', packet, payload, adc_counts=values)
    if kind == LIR_RSP:
        azimuth, = values
        fields = {}
        name = 'LIR_RSP'
    else:
        if any(values[-1]):
            raise ValueError('Ненулевые резервные байты STATUS_RSP.')
        fields = dict(zip(STATUS_FIELDS, values[:-1]))
        azimuth = fields['azimuth']
        name = 'STATUS_RSP'
    if azimuth >= 1 << 17:
        raise ValueError(f'Код угла {azimuth} выходит за пределы 17 бит.')
    return Reply(True, f'{name}. Отсчёт LIR-DA: {azimuth}.', packet, payload,
                 azimuth_raw=azimuth, status_fields=fields)


class DD3Client:
    def __init__(self, board_ip=config.DD3_IP, board_port=config.DD3_PORT,
                 local_port=config.DD3_LOCAL_PORT, magic=config.DD3_MAGIC, timeout=1.5):
        try:
            address = ipaddress.IPv4Address(board_ip)
        except ipaddress.AddressValueError:
            raise ValueError('Некорректный IPv4-адрес платы.') from None
        if address.is_multicast or address.is_unspecified or str(address) == '255.255.255.255':
            raise ValueError('Требуется индивидуальный IPv4-адрес платы.')
        if type(board_port) is not int or not 1 <= board_port <= 65535:
            raise ValueError('UDP-порт платы должен быть в диапазоне 1–65535.')
        if type(local_port) is not int or not 0 <= local_port <= 65535:
            raise ValueError('Некорректный локальный UDP-порт.')
        if magic != MAGIC:
            raise ValueError('Сигнатура DD3 должна быть 52 50 (RP).')
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Время ожидания должно быть положительным числом.')
        self._endpoint = (str(address), board_port)
        self._local_port = local_port
        self._magic = magic
        self._timeout = timeout
        self._socket = None
        self._command = None
        self._sequence = secrets.randbelow(65536)
        self._deadline = 0.0
        self._observation = None
        self.last_request = b''

    @property
    def pending(self):
        return self._command is not None

    def request(self, command, value=None):
        if type(command) is not int or command not in RESPONSE_TYPES:
            raise ValueError('Неизвестная сервисная команда DD3.')
        if self.pending:
            raise RuntimeError('Предыдущий запрос ещё выполняется.')
        payload = b''
        if command == SET_EXT_TIME:
            if type(value) is not int or not 0 <= value <= 0xFFFFFFFF:
                raise ValueError('Внешняя метка должна быть целым числом от 0 до 4294967295 мс.')
            payload = UINT32.pack(value)
        elif value is not None:
            raise ValueError(f'Команда {COMMAND_NAMES[command]} должна быть без параметра.')
        if self._socket is None:
            try:
                self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self._socket.setblocking(False)
                self._socket.bind(('0.0.0.0', self._local_port))
            except OSError as exc:
                self.close()
                raise OSError(f'Не удалось открыть локальный UDP-порт {self._local_port}: {exc}') from exc
        self._sequence = (self._sequence + 1) & 0xFFFF
        packet = HEADER.pack(self._magic, 1, command, 1, 0, self._sequence, len(payload), 0) + payload
        try:
            if self._socket.sendto(packet, self._endpoint) != len(packet):
                raise OSError('датаграмма отправлена не полностью')
        except OSError as exc:
            self.close()
            raise OSError(f'Ошибка отправки запроса DD3: {exc}') from exc
        self._command = command
        self.last_request = packet
        self._deadline = time.monotonic() + self._timeout
        self._observation = None
        return self._sequence

    def _inspect(self, packet):
        if len(packet) < HEADER.size:
            self._observation = Reply(False, 'Датаграмма платы короче заголовка.', packet)
            return None
        _, _, kind, _, _, seq, _, _ = HEADER.unpack_from(packet)
        if seq != self._sequence or kind not in (CMD_ACK, RESPONSE_TYPES[self._command]):
            return None
        try:
            reply = decode_service_reply(packet)
        except ValueError as exc:
            self._observation = Reply(False, str(exc), packet, packet[HEADER.size:])
            return None
        if reply.ok and kind == CMD_ACK and self._command != SET_EXT_TIME:
            self._observation = Reply(False, 'Получен CMD_ACK, ожидается ответ с данными.', packet)
            return None
        return reply

    def poll(self):
        if not self.pending:
            return None
        try:
            for _ in range(32):
                packet, peer = self._socket.recvfrom(65535)
                if peer == self._endpoint:
                    reply = self._inspect(packet)
                    if reply is not None:
                        self._command = None
                        return reply
        except BlockingIOError:
            pass
        except OSError as exc:
            self.close()
            return Reply(False, f'Ошибка приёма UDP: {exc}')
        if time.monotonic() < self._deadline:
            return None
        self._command = None
        message = f'Истекло время ожидания ответа DD3 ({self._timeout:g} с).'
        if self._observation is not None:
            info = self._observation
            return Reply(False, f'{message} {info.message}', info.raw, info.payload)
        return Reply(False, message)

    def close(self):
        self._command = None
        self._observation = None
        if self._socket is not None:
            self._socket.close()
            self._socket = None
