# minimal stubs for the parts of gpiozero we use (the real package has no type hints)
from collections.abc import Callable

class Device:
    def close(self) -> None: ...

class OutputDevice(Device):
    def __init__(self, pin: int, *, active_high: bool = True, initial_value: bool | None = False) -> None: ...
    def on(self) -> None: ...
    def off(self) -> None: ...
    def toggle(self) -> None: ...

class RGBLED(Device):
    color: tuple[float, float, float]
    def __init__(self, red: int, green: int, blue: int, *, active_high: bool = True, pwm: bool = True) -> None: ...
    def blink(
        self,
        on_time: float = 1,
        off_time: float = 1,
        *,
        on_color: tuple[float, float, float] = (1, 1, 1),
        off_color: tuple[float, float, float] = (0, 0, 0),
        n: int | None = None,
        background: bool = True,
    ) -> None: ...

class Button(Device):
    when_activated: Callable[[], None] | None
    when_held: Callable[[], None] | None
    def __init__(self, pin: int, *, pull_up: bool | None = True, hold_time: float = 1) -> None: ...
