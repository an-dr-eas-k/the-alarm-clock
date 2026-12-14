from concurrent.futures import ThreadPoolExecutor
import logging
import threading
from core.infrastructure.event_bus import EventBus
from core.infrastructure.events_infrastructure import (
    ButtonDirection,
    DeviceName,
    HwButtonEvent,
    HwButtonLongPressEvent,
    HwRotaryEvent,
    RotaryDirection,
)

LONG_PRESS_DURATION: float = 1.5  # seconds

logger = logging.getLogger("tac.core.infrastructure.rpi_gpio")

rotary_encoder_press_gpio: int = 5
rotary_encoder_a_gpio: int = 6
rotary_encoder_b_gpio: int = 13
mode_button_gpio: int = 12
invoke_button_gpio: int = 1

# the encoder rests at (A, B) = (1, 1) and runs through a full quadrature cycle per detent
ROTARY_REST_STATE = (1, 1)
ROTARY_MIN_STEPS_PER_DETENT = 2


class GPIODeviceBase:
    """Lazily imports RPi.GPIO (rpi-lgpio backend) in BCM mode; tolerates its absence off-Pi."""

    _gpio_module_cache = None

    @property
    def _gpio_module(self):
        if self._gpio_module_cache is None:
            try:
                from RPi import GPIO  # type: ignore

                GPIO.setmode(GPIO.BCM)
                self._gpio_module_cache = GPIO
            except (ImportError, RuntimeError):
                logger.warning(
                    "RPi.GPIO not available, GPIO features disabled", exc_info=True
                )
        return self._gpio_module_cache


class RPiGPIOManager(GPIODeviceBase):

    executor: ThreadPoolExecutor
    gpio_callbacks = {}

    def __init__(self, executor: ThreadPoolExecutor):
        self.executor = executor
        self.gpio_callbacks = {}
        self.level_callbacks = {}
        self._lgpio_callbacks = []

    def add_callback(self, pin_num, callback):
        self.gpio_callbacks[pin_num] = callback

    def add_level_callback(self, pin_num, callback):
        """callback(pin, level) runs in order on the lgpio thread with the level sampled at the edge, without debounce."""
        self.level_callbacks[pin_num] = callback

    def setup(self):
        gpio = self._gpio_module
        logger.info(f"Configuring gpio pins: {self.gpio_callbacks.keys()}")
        for pin in self.gpio_callbacks.keys():
            logger.info(
                "GPIO%d: input, pull-up, edge detection BOTH, bouncetime 2ms", pin
            )
            gpio.setup(pin, gpio.IN, pull_up_down=gpio.PUD_UP)
            gpio.add_event_detect(
                pin, gpio.BOTH, callback=self.callback_wrapper, bouncetime=2
            )

        if not self.level_callbacks:
            return
        import lgpio  # type: ignore

        for pin, callback in self.level_callbacks.items():
            logger.info("GPIO%d: input, pull-up, level callback, no debounce", pin)
            gpio.setup(pin, gpio.IN, pull_up_down=gpio.PUD_UP)
            gpio.add_event_detect(pin, gpio.BOTH)
            # rpi-lgpio drops the edge level, so register directly on its chip handle
            self._lgpio_callbacks.append(
                lgpio.callback(
                    gpio._chip,
                    pin,
                    lgpio.BOTH_EDGES,
                    lambda _chip, p, level, _tick, cb=callback: self._call_level_callback(
                        cb, p, level
                    ),
                )
            )

    @staticmethod
    def _call_level_callback(callback, pin, level):
        if level not in (0, 1):  # 2 = lgpio watchdog timeout
            return
        try:
            callback(pin, level)
        except Exception:
            logger.exception("level callback for GPIO%s raised an exception", pin)

    def callback_wrapper(self, channel):
        try:
            all_pin_values = self.read_all_pins()
            logger.debug(
                "GPIO edge on GPIO%s (level now %s), all pin values: %s",
                channel,
                all_pin_values.get(channel),
                all_pin_values,
            )
            callback = self.gpio_callbacks.get(channel)
            if callback is None:
                logger.warning("GPIO edge on GPIO%s without registered callback", channel)
                return
            future = self.executor.submit(
                callback,
                bool(all_pin_values[channel]),
                all_pin_values,
            )
            future.add_done_callback(
                lambda f, ch=channel: self._log_callback_failure(ch, f)
            )
        except Exception:
            logger.exception("GPIO event handling failed for GPIO%s", channel)

    @staticmethod
    def _log_callback_failure(channel, future):
        # exceptions raised in executor tasks are otherwise swallowed silently
        exc = future.exception()
        if exc is not None:
            logger.error(
                "callback for GPIO%s raised an exception", channel, exc_info=exc
            )

    def read_all_pins(self):
        pin_values = {}
        for pin in self.gpio_callbacks.keys():
            pin_values[pin] = int(self._gpio_module.input(pin))
        return pin_values

    def cleanup(self):
        logger.info("Cleaning up GPIO")
        self._gpio_module.cleanup()


class GPIOInputManager:
    def __init__(self, gpio_manager: RPiGPIOManager, event_bus: EventBus = None):
        super().__init__()
        self.gpio_manager = gpio_manager
        self.event_bus = event_bus
        self._long_press_timers: dict[DeviceName, threading.Timer] = {}

        self.gpio_manager.add_callback(mode_button_gpio, self._mode_button_callback)
        self.gpio_manager.add_callback(invoke_button_gpio, self._invoke_button_callback)
        self.gpio_manager.add_level_callback(
            rotary_encoder_a_gpio, self._rotary_edge
        )
        self.gpio_manager.add_level_callback(
            rotary_encoder_b_gpio, self._rotary_edge
        )

        self.gpio_manager.setup()

        gpio = self.gpio_manager._gpio_module
        self.rotary_state = (
            int(gpio.input(rotary_encoder_a_gpio)),
            int(gpio.input(rotary_encoder_b_gpio)),
        )
        self._rotary_steps = 0

        logger.info(
            f"gpio initialized for buttons and rotary encoder input. Initial rotary encoder state: {self.rotary_state}"
        )

    def _rotary_edge(self, pin: int, level: int):
        a, b = self.rotary_state
        if pin == rotary_encoder_a_gpio:
            if level == a:
                return
            a = level
            self._rotary_steps += 1 if a != b else -1
        else:
            if level == b:
                return
            b = level
            self._rotary_steps += 1 if a == b else -1
        self.rotary_state = (a, b)

        if self.rotary_state != ROTARY_REST_STATE:
            return
        steps, self._rotary_steps = self._rotary_steps, 0
        if abs(steps) < ROTARY_MIN_STEPS_PER_DETENT:
            return  # bounce around the rest position

        direction = (
            RotaryDirection.CLOCKWISE if steps > 0 else RotaryDirection.COUNTERCLOCKWISE
        )
        logger.debug("Rotary %s detent (%d steps)", direction.name.lower(), steps)
        self.event_bus.emit(HwRotaryEvent(DeviceName.ROTARY_ENCODER, direction, True))

    def _start_long_press_timer(self, device_name: DeviceName):
        self._cancel_long_press_timer(device_name)
        t = threading.Timer(
            LONG_PRESS_DURATION, self._emit_long_press, args=[device_name]
        )
        self._long_press_timers[device_name] = t
        t.start()

    def _cancel_long_press_timer(self, device_name: DeviceName):
        timer = self._long_press_timers.pop(device_name, None)
        if timer:
            timer.cancel()

    def _emit_long_press(self, device_name: DeviceName):
        self._long_press_timers.pop(device_name, None)
        logger.info(f"Long press detected on {device_name}")
        self.event_bus.emit(HwButtonLongPressEvent(device_name=device_name))

    def _mode_button_callback(self, pin_value: bool, _=None):
        direction = ButtonDirection.DOWN if not pin_value else ButtonDirection.UP
        logger.info(
            "mode button %s (pin value: %s)", direction.name, pin_value
        )
        if direction == ButtonDirection.DOWN:
            self._start_long_press_timer(DeviceName.MODE_BUTTON)
        else:
            self._cancel_long_press_timer(DeviceName.MODE_BUTTON)
        self.event_bus.emit(
            HwButtonEvent(device_name=DeviceName.MODE_BUTTON, direction=direction)
        )

    def _invoke_button_callback(self, pin_value: bool, _=None):
        direction = ButtonDirection.DOWN if not pin_value else ButtonDirection.UP
        logger.info(
            "invoke button %s (pin value: %s)", direction.name, pin_value
        )
        if direction == ButtonDirection.DOWN:
            self._start_long_press_timer(DeviceName.INVOKE_BUTTON)
        else:
            self._cancel_long_press_timer(DeviceName.INVOKE_BUTTON)
        self.event_bus.emit(
            HwButtonEvent(device_name=DeviceName.INVOKE_BUTTON, direction=direction)
        )
