import hashlib

from cryptography.hazmat.primitives.ciphers import algorithms, modes, Cipher

from device.structures import Usage


def get_control_sum(data: bytes, key: bytearray) -> bytes:
    """ Вспомогательная функция получения контрольной суммы """
    hash = hashlib.sha256(data).digest()
    iv = bytes(128 // 8)
    # create encoder
    cipher = Cipher(
        algorithm=algorithms.AES(key), mode=modes.CBC(iv)
    )
    encryptor = cipher.encryptor()
    # encrypt
    sign = encryptor.update(hash) + encryptor.finalize()
    return sign


def get_orientation(value: int):
    if bool(value & 32):
        return "z+"
    if bool(value & 16):
        return "z-"
    if bool(value & 8):
        return "y+"
    if bool(value & 4):
        return "y-"
    if bool(value & 2):
        return "x+"
    if bool(value & 1):
        return "x-"
    return None

def calculate_battery_level(usage: Usage) -> float:
    """ расчёт уровня батареи в процентах """
    q_mas = 504_000 * 0.7 # 140mAh, 0.7 - вычислен из технической документации
    i_adv, i_con, i_data = 0.023, 0.06, 0.6
    t_adv, t_con, t_data = usage.AdvertisingSeconds, usage.ConnectionSeconds, usage.DataSendSeconds
    level = round((q_mas - (i_adv * t_adv + i_con * t_con + i_data * t_data)) / q_mas * 100, 1)
    if level < 5:
        return 5
    return level
