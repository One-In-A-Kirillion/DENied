#ACTUAL AMG SENSOR TESTING FILE
#the thermal virtual environment terminal on rpi may have to be running for this to work
import time
from Archive.amg88xxV1 import AMG88XX

sensor = AMG88XX()
time.sleep(0.1)  # let sensor boot up

print("-- Pixels Test --")

try:
    while True:
        pixels = sensor.read_pixels()
        print("[")
        for r in range(8):
            print(", ".join("{:.2f}".format(v) for v in pixels[r * 8:(r + 1) * 8]))
        print("]")
        print()
        time.sleep(1) #change to 0.1 to print every single reading (10 readings per second)
except KeyboardInterrupt:
    sensor.close()