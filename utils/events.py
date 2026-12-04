from device.structures import Usage


def usage_to_str(usage: Usage) -> str:
    t_poc = f"t_poc={usage.PowerOnCount}; "
    t_adv = f"t_adv={usage.AdvertisingSeconds}; "
    t_con = f"t_con={usage.ConnectionSeconds}; "
    t_data = f"t_data={usage.DataSendSeconds}; "
    t_mess = t_poc + t_adv + t_con + t_data
    return t_mess


def get_battery_level(usage: Usage) -> int:
    """ расчёт уровня батареи в процентах """
    q_mas = 504_000 * 0.7 # 140mAh, 0.7 - вычислен из технической документации
    i_adv, i_con, i_data = 0.023, 0.06, 0.6
    t_adv, t_con, t_data = usage.AdvertisingSeconds, usage.ConnectionSeconds, usage.DataSendSeconds
    level = round((q_mas - (i_adv * t_adv + i_con * t_con + i_data * t_data)) / q_mas * 100, 1)
    if level < 5:
        return 5
    return level