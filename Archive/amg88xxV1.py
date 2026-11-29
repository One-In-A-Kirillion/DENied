#THIS IS THE DRIVER FILE FOR THE AMG SENSOR

import time
from smbus2 import SMBus


class AMG88XX:
    def __init__(self, bus=1, addr=0x69):
        self.bus = SMBus(bus)
        self.addr = addr
        self.bus.write_byte_data(addr, 0x00, 0x00)  # normal power mode
        time.sleep(0.05)
        self.bus.write_byte_data(addr, 0x01, 0x3F)  # software reset
        time.sleep(0.05)
        self.bus.write_byte_data(addr, 0x02, 0x00)  # 10 frames per second
        time.sleep(0.1)

    def read_pixels(self):
        buf = []
        for offset in range(0, 128, 32):
            buf += self.bus.read_i2c_block_data(self.addr, 0x80 + offset, 32)
        pixels = []
        for i in range(64):
            raw = (buf[2 * i] | (buf[2 * i + 1] << 8)) & 0x0FFF
            if raw & 0x800:
                raw -= 0x1000
            pixels.append(raw * 0.25)
        return pixels

    def close(self):
        self.bus.close()