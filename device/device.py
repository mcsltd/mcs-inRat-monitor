import asyncio
import logging
import time
import numpy as np

from asyncio import AbstractEventLoop
from concurrent.futures import Future
from threading import Thread
from PySide6.QtCore import QObject, Signal, Qt, QTimer
from PySide6.QtWidgets import QMessageBox, QFrame
from bleak import BLEDevice

from device.constants import Pkt
from device.enums import EnabledChannels, TypeSignal, EventType, InRatEventType
from device.inrat import inRat, FIRMWARE_ACC_EXG
from device.models import DeviceProperty, DeviceConfig, ExgConfig, EventConfig, AccConfig, DeviceUsage, InRatEvent
from device.structures import Event, Usage
from device.ui.config_pane import FrmConfigDevicePane
from device.ui.control_pane import FrmControlDevicePane

# ui
from device.res.frm_device_status import Ui_FrmDeviceStatus
from device.utils import calculate_battery_level
from events import DeviceEvent, DevicePropertyEvent
from utils.copies import copy_packet

logger = logging.getLogger(__name__)


def make_default_config(activated: bool = False) -> DeviceConfig:
    """ конфигурация устройства по умолчанию """
    return DeviceConfig(
        activated=activated,
        signals=[
            ExgConfig(type_signal=TypeSignal.ECG, sample_rate=1000, hpf=0.83, gain=1),
            AccConfig(type_signal=TypeSignal.ACC, sample_rate=100, scale=2)
        ],
        events=EventConfig(type_events=["T",], threshold=2)
    )

class BatteryWidget(QFrame, Ui_FrmDeviceStatus):
    """ Виджет для отображения уровня заряда батареи."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setupUi(self)

        self.progressBarBatteryLevel.setStyleSheet("""
            QProgressBar {
                background-color: #e0e0e0;
                border: 1px solid #888;
                border-radius: 2px;
            }
            QProgressBar::chunk {
                background-color: #4CAF50;
                border-radius: 2px;
                background-image: none;
                border: none;
                margin: 1px;
            }
        """)

    def set_level(self, level: int):
        """Установка уровня батареи (0-100)."""
        level = max(0, min(100, level))
        self.progressBarBatteryLevel.setValue(level)
        self.labelBatteryLevel.setText(f"{level}%")

        if level <= 5:
            self.progressBarBatteryLevel.setStyleSheet("""
                QProgressBar {
                    background-color: #e0e0e0;
                    border: 1px solid #888;
                    border-radius: 2px;
                }
                QProgressBar::chunk {
                    background-color: #F44336;
                    border-radius: 2px;
                    background-image: none;
                    border: none;
                    margin: 1px;
                }
            """)

    def set_device_name(self, name: str) -> None:
        """ установка названия подключенного устройства """
        self.labelDeviceName.setText(name)

class SignalDatablock:
    """
        класс, описывающий структуру передаваемого сигнала
        используется для настройки всех модулей
    """

    def __init__(
            self,
            type_signal: TypeSignal, sample_rate: int, counter_per_sample: int,
            number_channels: int, channel_names: list, units: str,
            device_name: None | str = None,

            physical_max: float = 1.0,
            physical_min: float = -1.0
    ):
        self.type_signal: TypeSignal = type_signal
        self.number_channels: int = number_channels
        self.sample_rate: int = sample_rate
        self.sample_counter: int | None = None
        self.counter_per_sample: int = counter_per_sample
        self.channel_names: list[str] = channel_names
        self.signal: np.ndarray = np.zeros((self.number_channels, self.counter_per_sample), np.float32)
        self.units: str = units

        self.physical_min = physical_min
        self.physical_max = physical_max

        # события
        self.event_markers: list = list()
        self.type_events: list = list()

        self.device_name: str | None = device_name


class inRatDevice(QObject):
    """ класс для работы с inRat """

    event = Signal(object)
    parentevent = Signal(object)

    signal_connected = Signal()
    signal_disconnected = Signal()
    signal_error = Signal(str)

    signal_enable_sig = Signal(bool)
    signal_enable_acc = Signal(bool)
    signal_enable_temp = Signal(bool)

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self._loop: AbstractEventLoop = loop
        self._inrat: inRat | None = None
        self._last_device: BLEDevice | None = None
        self._property: DeviceProperty | None = None
        self._config: DeviceConfig | None = None
        self._usage: DeviceUsage | None = None

        # очередь для передачи всех данных с устройства
        self._receivers_data = []

        self._work_sig: Thread | None = None
        self._exg_datablock = None
        self._receivers_sig = []
        self._sig_queue = asyncio.Queue()

        self._work_acc: Thread | None = None
        self._acc_datablock = None
        self._receivers_acc = []
        self._acc_queue = asyncio.Queue()
        self._receiver_temp = None

        # флаг выполнения рабочего потока
        self._running: bool = False

        # ui control
        self._control_pane = FrmControlDevicePane()
        self._control_pane.pushButtonStart.clicked.connect(self.start)
        self._control_pane.pushButtonStop.clicked.connect(self.stop)

        # ui config
        self._config = make_default_config()
        self._config_pane = FrmConfigDevicePane(self._config)

        self.battery_timer = 0
        self._battery_pane = BatteryWidget()

        self._timer_check_conn = QTimer()
        self._timer_check_conn.setInterval(1000)
        self._timer_check_conn.timeout.connect(self.check_connection)

        self._status_polling_interval_sec = 60.0

    def check_connection(self):
        """ проверка соединения """
        if self._inrat and not self._inrat.is_connected:
            self._timer_check_conn.stop()
            self.stop()
            self.signal_error.emit(f"Потеряно соединение с {self._inrat.name}")
            self.event.emit(DeviceEvent(
                type="ConnectionLost",
                desc=f"Потеряно соединение с {self._inrat.name}",
            ))
            self.process_disconnect()
            self.signal_disconnected.emit()

    def is_running(self) -> bool:
        return self._running

    def is_connected(self) -> bool:
        """ признак активного соединения с устройством """
        return self._inrat is not None and self._inrat.is_connected

    @property
    def name(self) -> str:
        """ имя подключенного устройства """
        return self._inrat.name if self._inrat else ""

    # ui widgets
    @property
    def control_pane(self) -> FrmControlDevicePane | None:
        return self._control_pane
    @property
    def config_pane(self) -> FrmConfigDevicePane | None:
        return self._config_pane
    @property
    def battery_pane(self) -> BatteryWidget | None:
        return self._battery_pane
    @property
    def info(self) -> DeviceProperty | None:
        return self._property
    @property
    def usage(self) -> DeviceUsage | None:
        return self._usage

    def add_receiver_data(self, receiver):
        """ добавление объекта-приёмник всех данных  """
        if self._running:
            receiver.start()
        if receiver not in self._receivers_data:
            self._receivers_data.append(receiver)
            receiver.event.connect(self.receiver_event)
            receiver.parentevent.connect(self.parent_event)
        else:
            logger.warning(f"Попытка дублировать {receiver} в приёмниках данных")
    def remove_receiver_data(self, receiver):
        """ удалить объект приёмника из коллекции """
        if receiver in self._receivers_data:
            self._receivers_data.remove(receiver)
        receiver.stop()

    def add_receiver_exg(self, receiver):
        """ добавить объект приёмника в коллекцию биосигналов """
        if self._running:
            receiver.start()
        if receiver not in self._receivers_sig:
            self._receivers_sig.append(receiver)
            receiver.event.connect(self.receiver_event, Qt.ConnectionType.QueuedConnection)
            receiver.parentevent.connect(self.parent_event, Qt.ConnectionType.QueuedConnection)
        else:
            logger.warning(f"Попытка дублировать {receiver} в приёмниках сигналов ЭКГ/ЭМГ")
        receiver.update_params(params=self._exg_datablock)
    def remove_receiver_sig(self, receiver):
        """ удалить объект приёмника биосигналов из коллекции """
        if receiver in self._receivers_sig:
            self._receivers_sig.remove(receiver)
        receiver.stop()

    def add_receiver_acc(self, receiver):
        """ добавить объект приёмника акселерометра в коллекцию """
        if self._running:
            receiver.start()
        if receiver not in self._receivers_acc:
            self._receivers_acc.append(receiver)
            receiver.event.connect(self.receiver_event, Qt.ConnectionType.QueuedConnection)
            receiver.parentevent.connect(self.parent_event, Qt.ConnectionType.QueuedConnection)
        else:
            logger.warning(f"Попытка дублировать {receiver} в приёмниках акселерометра")
        receiver.update_params(params=self._acc_datablock)
    def remove_receiver_acc(self, receiver):
        """ удалить объект приёмника из коллекции акселерометра """
        if receiver in self._receivers_acc:
            self._receivers_acc.remove(receiver)
        receiver.stop()

    def add_receiver_temp(self, receiver):
        """ добавление приёмника событий температуры """
        if self._receiver_temp:
            logger.warning("Приёмник temp сигналов уже установлен!")
            return
        self._receiver_temp = receiver
        logger.info("Добавлен приёмник событий temp")
    def remove_receiver_temp(self):
        """ добавление приёмника cобытий температуры """
        if not self._receiver_temp:
            logger.info("Приёмник событий температуры уже отсутствует")
        self._receiver_temp = None
        logger.info("Удален приёмник событий temp")

    def process_update(self, config: DeviceConfig):
        """ обновление параметров регистрации inRat """
        if config is None:
            raise ValueError("Не заданы параметры регистрации")
        if self._inrat is None or not self._inrat.is_connected:
            logger.debug(f"{self.__class__}: устройство не подключено, конфигурация сохранена")
            self._config = config
            return
        self._config = config
        if self._config.activated and not self._inrat.is_activated:
            _ = asyncio.run_coroutine_threadsafe(self._inrat.activate(True), self._loop)

        device_name = self._property.name if self._property else None
        enabled_channels = EnabledChannels.NONE
        enabled_sig, enabled_acc = False, False
        self._exg_datablock, self._acc_datablock = None, None
        for cfg in self._config.signals:
            if isinstance(cfg, ExgConfig):
                self._exg_datablock = SignalDatablock(
                    type_signal=cfg.type_signal, sample_rate=cfg.sample_rate,
                    counter_per_sample=Pkt.SamplesCountEcg, number_channels=Pkt.ChannelsCountEcg,
                    channel_names=["ecg"], units="uV", physical_max=6000, physical_min=-6000,
                    device_name=device_name,
                )
                self._inrat.sample_rate = cfg.sample_rate
                self._inrat.hpf = cfg.hpf
                self._inrat.gain = cfg.gain
                enabled_channels |= EnabledChannels.EXG
                enabled_sig = True
            elif isinstance(cfg, AccConfig):
                self._acc_datablock = SignalDatablock(
                    type_signal=TypeSignal.ACC, sample_rate=100, counter_per_sample=Pkt.SamplesCountAcc,
                    number_channels=Pkt.ChannelsCountAcc, channel_names=["acc_x", "acc_y", "acc_z"],
                    units="G", physical_max=16.0, physical_min=-16.0,
                    device_name=device_name,
                )

                self._inrat.full_scale_accelerometer = cfg.scale
                enabled_channels |= (EnabledChannels.ACC_X | EnabledChannels.ACC_Y | EnabledChannels.ACC_Z)
                enabled_acc = True
        self._inrat.enabled_channels = enabled_channels

        enabled_events = EventType.NONE
        events = self._config.events
        if events:
            if "T" in events.type_events:
                enabled_events |= EventType.TEMP
            if self._exg_datablock:
                if "A" in events.type_events:
                    enabled_events |= EventType.ACTIVITY
                    self._exg_datablock.type_events.append("activity")
                if "O" in events.type_events:
                    enabled_events |= EventType.ORIENTATION
                    self._exg_datablock.type_events.append("orientation")
                if "F" in events.type_events:
                    enabled_events |= EventType.FREEFALL
                    self._exg_datablock.type_events.append("freefall")
        self._inrat.enabled_events = enabled_events

        self.signal_enable_sig.emit(enabled_sig)
        self.signal_enable_acc.emit(enabled_acc)
        self.signal_enable_temp.emit(bool(enabled_events & EventType.TEMP))

    def process_connect(self, device: BLEDevice):
        """ обработка соединения с inRat """
        self._last_device = device
        self._inrat = inRat(ble_device=device)
        future = asyncio.run_coroutine_threadsafe(self._inrat.connect(), self._loop)
        future.add_done_callback(self.on_device_connected)
        self.event.emit(DeviceEvent(type="ConnectStart",desc=f"{self._inrat.name} подсоединен"))

    def retry_connect(self):
        """ повторное соединение с последним устройством """
        if self._last_device is not None:
            self.process_connect(self._last_device)

    def on_device_connected(self, future: Future):
        """ обработка результата соединения с устройством """
        try:
            future.result(timeout=10.0)
        except:
            pass

        default_config = make_default_config(activated=self._inrat.is_activated)

        if self._inrat.is_connected:
            self._battery_pane.set_device_name(self._inrat.name)
            self.event.emit(DeviceEvent(type="ConnectStop", desc=f"{self._inrat.name} подсоединен"))

            # get and set battery level
            future = asyncio.run_coroutine_threadsafe(self._inrat.get_status(), self._loop)
            future.add_done_callback(self._on_status_received)

            self._control_pane.set_enabled(True)
            self.signal_connected.emit()

            try:
                self._property = DeviceProperty(
                    name=self._inrat.name,
                    serial=self._inrat.serial,
                    model=self._inrat.model,
                    hardware=self._inrat.hardware,
                    firmware=self._inrat.firmware,
                )
                self.event.emit(DevicePropertyEvent(property=self._property))
                self.parentevent.emit(DevicePropertyEvent(property=self._property))
            except Exception as err:
                logger.error(f"{self.__class__}: ошибка формирования DeviceProperty - {err}")

            if self._inrat.firmware not in FIRMWARE_ACC_EXG:
                title = "Новая версия прошивки"
                msg = f"Обнаружена новая версия прошивки {self._inrat.firmware}!"
                QMessageBox.warning(None, title, msg, QMessageBox.StandardButton.Ok)

            self.process_update(default_config)
            self._config_pane.update_config(self._config)
        else:
            self.signal_disconnected.emit()
            msg = (f"Не удалось соединиться с {self._inrat.name}!\n"
                   f"Повторите попытку")
            self.signal_error.emit(msg)
            self.event.emit(
                DeviceEvent(
                    type="ConnectError",
                    desc=f"Не удалось подключиться к {self._inrat.name}"
                )
            )

    def process_disconnect(self) -> Future | None:
        """ обработка отсоединения от inRat """
        if self._inrat is None:
            return None
        future = asyncio.run_coroutine_threadsafe(self._inrat.disconnect(), self._loop)
        future.add_done_callback(self.on_device_disconnected)
        return future

    def on_device_disconnected(self, future: Future):
        """ обработка результата отсоединения от устройства """
        try:
            future.result(1.0)
        except Exception as exc:
            ...

        self.event.emit(DeviceEvent(type="Disconnected", desc=f"{self._inrat.name} отсоединен!"))
        self.signal_disconnected.emit()

        if not self._inrat.is_connected:
            self._control_pane.set_enabled(False)
            pass

        self.signal_enable_acc.emit(False)
        self.signal_enable_sig.emit(False)
        self.signal_enable_temp.emit(False)

    def start(self):
        """ запуск inRat на получение данных """
        while self._acc_queue and not self._acc_queue.empty():
                self._acc_queue.get_nowait()
        while self._sig_queue and not self._sig_queue.empty():
            self._sig_queue.get_nowait()

        try:
            self.process_start()
        except Exception as exc:
            logger.error(f"Exception: {exc}")
            return

        future = asyncio.run_coroutine_threadsafe(
            self._inrat.start_acquisition(
                exg_event_queue=self._sig_queue,
                acc_queue=self._acc_queue
            ), self._loop
        )
        future.add_done_callback(self.on_device_started)
        logger.debug("Запущена корутина на получение данных с inRat")

    def on_device_started(self, future: Future):
        """ обработка результата запуска устройства """
        try:
            if future.result(timeout=1.5):
                for receiver in self._receivers_sig:
                    receiver.update_params(self._exg_datablock)
                    receiver.start()
                for receiver in self._receivers_acc:
                    receiver.update_params(self._acc_datablock)
                    receiver.start()
                for receiver in self._receivers_data:
                    receiver.update_params(params_acc=self._acc_datablock, params_exg=self._exg_datablock)
                    receiver.start()

                self.event.emit(
                    DeviceEvent(
                        type="AcquisitionStart",
                        desc=f"{self._inrat.name} запущен"
                    )
                )

                if self._receiver_temp:
                    self._receiver_temp.clear_plot()

                if not self._running:
                    self._running = True
                    self._work_sig = Thread(target=self._worker_thread_exg)
                    self._work_acc = Thread(target=self._worker_thread_acc)
                    self._work_sig.start()
                    self._work_acc.start()

                logger.debug("Запущен поток обработки приёма и обработки данных с inRat")
            else:
                raise ValueError("...")
        except Exception as err:
            msg = (f"Возникла ошибка при запуске {self._inrat.name}\n"
                   f"Соединение будет сброшено")
            self.signal_error.emit(msg)
            self.process_disconnect()

    def process_start(self):
        """ обработка запуска устройства """
        for rec in self._receivers_sig:
            rec.update_params(self._exg_datablock)
        for rec in self._receivers_acc:
            rec.update_params(self._acc_datablock)
        for rec in self._receivers_data:
            rec.update_params(params_acc=self._acc_datablock, params_exg=self._exg_datablock)

        # очистка графика температуры при старте
        if self._receiver_temp:
            self._receiver_temp.clear_plot()

        self.battery_timer = 0
        self._control_pane.set_start()
        self._timer_check_conn.start()

    def _worker_thread_exg(self):
        """ Рабочий поток получает данные из входной очереди биосигналов
            и помещает обработанные данные в выходную очередь
            переменная data, содержит:
            1) event: {"sample": int(event.Counter / Pkt.SamplesCountEcg), "counter": event.Counter,
                       "signal": event, "type": "ev"}
            2) signal: {"sample":smpl, "signal":signal, "type": "sig"}
        """
        while self._running:
            try:
                data = self._sig_queue.get_nowait()
            except asyncio.queues.QueueEmpty:
                data = None
            else:
                # logger.debug(f"Получены данные: {signal=}")
                self._sig_queue.task_done()

            if data:

                try:
                    for receiver in self._receivers_sig:
                        receiver._transmit_data(copy_packet(data))
                except Exception as err:
                    logger.error(f"Возникла ошибка передачи данных в receiver_sig: {err}")

                try:
                    for receiver in self._receivers_data:
                        receiver._transmit_data(copy_packet(data))
                except Exception as err:
                    logger.error(f"Возникла ошибка передачи данных в receiver_data: {err}")

                try:
                    if self._exg_datablock and self._receiver_temp and data["type"]== "ev":
                        if data["signal"].Type == EventType.TEMP.bit_length() - 1:
                            ev_temp: Event = data["signal"]
                            t = data["counter"] * (1 / self._exg_datablock.sample_rate)
                            temp = round(ev_temp.Data / 1000, 1)
                            self._receiver_temp.set_temperature(t=t, value=temp)
                except Exception as err:
                    logger.error(f"Возникла ошибка передачи события температуры в receiver_temp: {err}")

            try:
                self.process_output()
            except Exception as err:
                logger.error(f"inRatDevice: {err=}")

            time.sleep(0.001)

    def _worker_thread_acc(self):
        """ Рабочий поток получает данные из входной очереди акселерометра
                    и помещает обработанные данные в выходную очередь """
        while self._running:
            try:
                acc = self._acc_queue.get_nowait()
            except asyncio.queues.QueueEmpty:
                acc = None
            else:
                # logger.debug(f"Получены данные: {signal=}")
                self._acc_queue.task_done()

            if acc:
                for receiver in self._receivers_acc:
                    receiver._transmit_data(copy_packet(acc))

                for receiver in self._receivers_data:
                    receiver._transmit_data(copy_packet(acc))

            try:
                self.process_output()
            except Exception as err:
                logger.error(f"inRatDevice: {err=}")

            time.sleep(0.001)

    def stop(self):
        """ остановка получения данных с inRat """
        future = asyncio.run_coroutine_threadsafe(self._inrat.stop_acquisition(), self._loop)
        self._running = False

        # остановка классов-приёмников данных
        for receiver in self._receivers_acc:
            receiver.stop()
        for receiver in self._receivers_sig:
            receiver.stop()
        for receiver in self._receivers_data:
            receiver.stop()

        if self._work_sig:
            self._work_sig.join(1.5)
            self._work_sig = None

        if self._work_acc:
            self._work_acc.join(1.5)
            self._work_acc = None

        self.process_stop()
        logger.debug("Поток обработки приёма и обработки данных с inRat остановлен")

    def process_stop(self):
        """ обработка остановки устройства """
        self._control_pane.set_pause()
        self._timer_check_conn.stop()
        self.event.emit(DeviceEvent(type="AcquisitionStop", desc=f"{self._inrat.name} остановлен"))

    def on_state_activate_changed(self, state: Qt.CheckState):
        """ обработка активации/деактивации устройства """
        if state is Qt.CheckState.Checked:
            state = True
        else:
            state = False
        _ = asyncio.run_coroutine_threadsafe(self._inrat.activate(state), self._loop)

    def process_output(self):
        """ проверка соединения с inRat и получение данных """
        t = time.time()

        # получение данных о inRat каждые 10 секунд
        if self._battery_pane and t - self.battery_timer > self._status_polling_interval_sec:
            future = asyncio.run_coroutine_threadsafe(self._inrat.get_status(), self._loop)
            future.add_done_callback(self._on_status_received)
            self.battery_timer = time.time()

    def _on_status_received(self, future: Future):
        """ метод для обработки результата выполнения корутины получения данных от inRat """
        try:
            status = future.result()
            usage = status.Usage
            self._usage = DeviceUsage(
                power_on_count=usage.PowerOnCount,
                advertising_sec=usage.AdvertisingSeconds, connection_sec=usage.ConnectionSeconds, data_sec=usage.DataSendSeconds,
            )

            logger.debug(
                f"{self.__class__}:"
                f" t_adv={usage.AdvertisingSeconds};"
                f" t_con={usage.ConnectionSeconds};"
                f" t_data={usage.DataSendSeconds};"
            )

            # отправка событий состояния устройства
            level = calculate_battery_level(usage)

            ev_b = InRatEvent(type=InRatEventType.BATTERY, data=f"B {level}%")
            self.send_event(ev_b)
            logger.debug(f"{self.__class__}: уровень батареи - {ev_b.data}")

            ev_v = InRatEvent(type=InRatEventType.VDDIO, data=f"V {status.Vddio}")
            self.send_event(ev_v)
            logger.debug(f"{self.__class__}: vddio - {ev_v.data}")

            ev_u = InRatEvent(
                type=InRatEventType.USAGE,
                data=(
                    f"PACD {usage.PowerOnCount} {usage.AdvertisingSeconds}"
                    f" {usage.ConnectionSeconds} {usage.DataSendSeconds}"
                ),
            )
            self.send_event(ev_u)
            logger.debug(f"{self.__class__}: usage - {ev_u.data}")

            self._battery_pane.set_level(int(level))
        except Exception as err:
            logger.error(f"{self.__class__}: ошибка получения свойства Status - {err} %")

    def process_event(self, event):
        """ обработка события от приёмников/родителей """
        pass

    def send_event(self, event):
        """ отправить события во все связанные слоты(методы класса) """
        logger.debug(f"Отправка события: {event}")
        self.event.emit(event)
        self.parentevent.emit(event)

    def receiver_event(self, event):
        """ получить события от приёмников (снизу-вверх) """
        self.process_event(event)
        self.event.emit(event)

    def parent_event(self, event):
        """ получить события от приёмников (сверху-вниз) """
        self.process_event(event)
        self.parentevent.emit(event)
