import socket
import struct
import time
import math
from dataclasses import dataclass

import hardware_config as config


PACKET = struct.Struct('>BBqqq')
MAX_FREQUENCY_HZ = 300_000


def decode_position(packet):
    size = config.ESP_POSITION_BYTES
    scale = config.ESP_POSITION_COUNTS_PER_REVOLUTION
    if type(size) is not int or size not in (2, 3, 4):
        raise ValueError('Размер ответа ЭСП должен быть 2, 3 или 4 байта.')
    if config.ESP_POSITION_BYTEORDER not in ('big', 'little'):
        raise ValueError('Не задан порядок байтов ответа ЭСП.')
    if type(scale) is not int or scale <= 0:
        raise ValueError('Некорректный масштаб положения ЭСП.')
    if len(packet) != size:
        raise ValueError(f'Ответ ЭСП: {len(packet)} байт вместо {size}.')
    count = int.from_bytes(packet, config.ESP_POSITION_BYTEORDER, signed=False)
    if count >= scale:
        raise ValueError('Положение ЭСП вне диапазона одного оборота.')
    return count, count / scale * 360.0


def map_azimuth(angle):
    if config.ESP_POSITION_DIRECTION not in (-1, 1):
        raise ValueError('Направление отсчёта ЭСП должно быть +1 или -1.')
    if not math.isfinite(angle):
        raise ValueError('Некорректный угол ЭСП.')
    return (config.ESP_POSITION_DIRECTION * angle) % 360.0


def nominal_speed(frequency):
    steps = config.ESP_STEPS_PER_REVOLUTION
    if type(steps) is not int or steps <= 0:
        raise ValueError('Количество шагов на оборот должно быть положительным целым.')
    return frequency * 360.0 / steps


@dataclass(frozen=True)
class Position:
    count: int
    angle: float
    received_at: float


def encode_command(mode, direction, speed, angle, motor_step=0):
    if any(type(v) is not int for v in (mode, direction, speed, angle, motor_step)):
        raise ValueError('Параметры пакета ЭСП должны быть целыми числами.')
    if mode not in (0, 1) or direction not in (0, 1):
        raise ValueError('Недопустимый режим или направление ЭСП.')
    if not 0 <= speed <= MAX_FREQUENCY_HZ or not 0 <= angle <= 360:
        raise ValueError('Параметры ЭСП вне допустимого диапазона.')
    if motor_step != 0:
        raise ValueError('Поле Step пока не используется и должно быть нулевым.')
    if mode == 1 and (speed == 0 or angle != 0):
        raise ValueError('Для непрерывного вращения задайте частоту и нулевой угол.')
    if mode == 0 and angle > 0 and speed == 0:
        raise ValueError('Для поворота задайте положительную частоту.')
    return PACKET.pack(mode, direction, speed, angle, 0)


@dataclass(frozen=True)
class Motion:
    mode: int
    direction: int
    speed: int
    angle: int
    endpoint: tuple


class ESPController:
    def __init__(self, clock=None):
        self.motion = None
        self.sender = None
        self.stop_failed = False
        self.clock = clock or time.monotonic
        self.position = None
        self.feedback_endpoint = None
        self.feedback_error = ''
        self.poll_error = ''
        self.last_request = 0.0
        self.poll_suspended = False

    @property
    def position_fresh(self):
        return (self.position is not None and not self.feedback_error and
                self.clock() - self.position.received_at <= config.ESP_POSITION_TIMEOUT_S)

    @property
    def active(self):
        return self.motion is not None

    @property
    def can_start(self):
        return not self.active or (self.motion.mode == 0 and not self.stop_failed)

    def transmit(self, packet, endpoint):
        if self.sender is None:
            self.sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sender.setblocking(False)
        if self.sender.sendto(packet, endpoint) != len(packet):
            raise OSError('Пакет ЭСП отправлен не полностью.')

    def start(self, mode, direction, speed, angle):
        if not self.can_start:
            raise ValueError('Сначала отправьте команду остановки ЭСП.')
        packet = encode_command(mode, direction, speed, angle)
        if speed == 0 or (mode == 0 and angle == 0):
            raise ValueError('Для пуска задайте положительные частоту и угол поворота.')
        endpoint = (config.ESP_IP, config.ESP_PORT)
        if self.motion and endpoint != self.motion.endpoint:
            raise ValueError('Перед сменой адреса отправьте стоп на прежний адрес ЭСП.')
        self.transmit(packet, endpoint)
        if self.feedback_endpoint != endpoint:
            self.position = None
            self.feedback_error = ''
        self.feedback_endpoint = endpoint
        self.motion = Motion(mode, direction, speed, angle, endpoint)
        self.stop_failed = False
        self.last_request = self.clock()
        self.poll_error = ''
        self.poll_suspended = False

    def stop(self, direction=1):
        self.poll_suspended = True
        motion = self.motion
        endpoint = motion.endpoint if motion else (config.ESP_IP, config.ESP_PORT)
        packet = encode_command(0, motion.direction if motion else direction, 0, 0)
        try:
            self.transmit(packet, endpoint)
        except OSError:
            self.stop_failed = True
            raise
        self.motion = None
        self.stop_failed = False
        if self.feedback_endpoint != endpoint:
            self.position = None
            self.feedback_error = ''
        self.feedback_endpoint = endpoint
        self.last_request = self.clock()
        self.poll_error = ''

    def service(self):
        changed = False
        if self.sender is None:
            return changed
        for _ in range(64):
            try:
                packet, peer = self.sender.recvfrom(65535)
            except BlockingIOError:
                break
            except OSError as exc:
                self.feedback_error = f'Ошибка приёма ЭСП: {exc}'
                break
            if peer != self.feedback_endpoint:
                continue
            try:
                count, angle = decode_position(packet)
            except ValueError as exc:
                self.feedback_error = str(exc)
                continue
            self.position = Position(count, angle, self.clock())
            self.feedback_error = ''
            changed = True
        motion = self.motion
        now = self.clock()
        if (motion and motion.mode == 1 and config.ESP_REPEAT_CONTINUOUS_COMMAND
                and not self.poll_suspended and not self.stop_failed
                and now - self.last_request >= max(.05, config.ESP_POSITION_POLL_INTERVAL_S)):
            self.last_request = now
            try:
                self.transmit(encode_command(motion.mode, motion.direction,
                                             motion.speed, motion.angle), motion.endpoint)
                self.poll_error = ''
            except OSError as exc:
                self.poll_error = f'Не удалось запросить положение ЭСП: {exc}'
        return changed

    def close(self):
        if self.sender:
            self.sender.close()
            self.sender = None
