# DENied

basically a home alert system. think adt, but student-made
and not stealing all ur money

(heads up: this readme, along with some of the code, was written with the help of AI)

it watches a room with a thermal sensor, double checks with a camera so a warm
wall or a pet doesn't set it off, and if it really is a person it sets off a
siren, blinks an led, and sends a photo to your phone. you arm/disarm it with an
rfid card, a weekly schedule, or the web dashboard.

## how it works

```
 inputs                         alarm.py                        outputs
 ------                      ----------------                   -------
 rfid reader  --\            one event queue +                  siren (bluetooth speaker)
 thermal      ---\           a state machine     ---------->    rgb led (alert + scans)
 camera       ----> Event -> DISARMED > ARMED                   phone notification
 schedule     ---/           > VERIFYING > ALERT                dashboard log
 dashboard    --/              > COOLDOWN
```

every input just drops an event in the queue and `AlarmSystem.run()` reads it.
(there's a bigger explanation at the top of `src/alarm.py`)

| state | what's going on | how it ends |
|---|---|---|
| DISARMED | nothing is watching | card / schedule / dashboard arms it |
| ARMED | thermal sensor is on (10 s after you arm it, so you can walk away) | a trip goes to VERIFYING. card / schedule / dashboard disarms |
| VERIFYING | camera looks for a person (12 s: 8 s of looking + a few to open the webcam) | person goes to ALERT, otherwise (or if the camera fails) back to armed/disarmed |
| ALERT | siren + led on, phone notified with a photo (30 s) | goes to COOLDOWN. card / dashboard disarms |
| COOLDOWN | stays quiet so one intruder doesn't spam you (30 s) | back to armed/disarmed. card / dashboard disarms |

the timings (`EXIT_DELAY`, `TIME_FOR_VERIFY`, `ALERT_DURATION`, `COOLDOWN_DURATION`) are at the top of `src/alarm.py`.
`TIME_FOR_VERIFY` is built from the camera's `CHECK_DURATION`, so change the camera's number and it follows.

## hardware: raspberry pi 4 (or 5? idk)

| part | connection |
|---|---|
| RC522 rfid reader | SDA GPIO8 (CE0), SCK GPIO11, MOSI GPIO10, MISO GPIO9, IRQ GPIO22, RST GPIO25, 3.3V, GND |
| AMG8833 thermal sensor | I2C bus 1: SDA pin 3, SCL pin 5, Vin pin 1 (3.3V), GND pin 6 |
| rgb led (common cathode) | red GPIO18, green GPIO23, blue GPIO24, long leg to GND. one resistor (220-330 ohm) per color |
| camera | pi camera module on the ribbon connector (picamera2), or a usb webcam if there is no pi camera. index 0 |
| bluetooth speaker | plays `media/intruder.mp3` with `mpg123`, on the pi's default audio output |

- the RC522 is 3.3V only. don't give it 5V
- the one rgb led does everything: blinking red = alert, 1 s of green = card ok, 1 s of solid red = card rejected
  (a scan during an alert shows for that second, then the blinking comes back). common anode led? set
  `COMMON_ANODE = True` in `output.py`
- pins live as constants at the top of `mfrc522.py`, `output.py`, `thermal.py` and `camera.py`

## setup

same steps on the laptop and the pi. python 3.10 to 3.14 (the pi uses 3.13; onnxruntime
has no build for 3.15 yet).

```
git pull
./setup.sh           # makes .venv and installs everything from requirements.txt
./setup.sh --fresh   # deletes .venv and rebuilds it, if it ever gets messed up
./run.sh             # runs the alarm
```

don't commit `.venv` (it's specific to your machine). it's in `.gitignore`.

the camera runs the yolo11n person detector through onnxruntime. the model is `camera_detection/yolo11n.onnx`
and it's in git. it's a plain export of ultralytics' `yolo11n.pt` at 320px. torch isn't used at all, so there's no
gpu stack to install.

if you add a package, put it in `requirements.txt` with its version so everyone else gets it too.

on the pi, first:

```
sudo raspi-config                                    # turn on spi and i2c
sudo apt install mpg123 python3-venv python3-dev build-essential python3-lgpio python3-picamera2
```

then pair the bluetooth speaker (as the same user that runs the alarm, not with sudo) and make it the default output:

```
bluetoothctl                                         # then: scan on, pair <MAC>, trust <MAC>, connect <MAC>
wpctl status                                         # find the speaker's number under Sinks
wpctl set-default <number>
mpg123 media/intruder.mp3                            # should come out of the speaker
```

`trust` makes it reconnect by itself. the alarm can't tell whether the speaker is connected: if it's off or asleep
the siren is silent or plays somewhere else, so pick one without auto power-off (or turn that off).

`spidev` and `RPi.GPIO` are built from source on the pi, which is why it needs the compiler packages above. they're
skipped on other machines.

on the pi 4 (trixie) gpio goes through `lgpio` (from apt, `python3-lgpio`), because `RPi.GPIO`'s edge detection
fails there. `setup.sh` gives the venv access to system packages when `lgpio` or `picamera2` is installed, and `run.sh` sets
`GPIOZERO_PIN_FACTORY=lgpio` automatically. the camera uses 4 cpu threads (set in `camera.py` as `THREADS`).

the pi camera goes through `picamera2` (apt only, `python3-picamera2`), because OpenCV's `VideoCapture` can't read
it on current pi os. `picam.py` hides the difference: it uses the pi camera if libcamera sees one, otherwise a
normal webcam, and both hand `camera.py` the same BGR frames. if `.venv` was made before you installed
`python3-picamera2`, rebuild it with `./setup.sh --fresh` so it can see it.

phone notifications go through [ntfy](https://ntfy.sh). install the app, subscribe
to a long random topic, and set it before running (without `NTFY_TOPIC` nothing gets sent to your phone):

| environment variable | what it does |
|---|---|
| `NTFY_TOPIC` | topic name. keep it secret, anyone who knows it can read your alerts |
| `NTFY_SERVER` | optional, defaults to `https://ntfy.sh` |
| `NTFY_TOKEN` | optional, if your server needs a login |
| `DASHBOARD_URL` | optional, link opened when you tap a notification |
| `DASHBOARD_PASSWORD` | optional, makes the dashboard ask for a login. set it if you ever make the dashboard reachable from other machines |

## running it

```
./run.sh
```

the dashboard comes up at http://127.0.0.1:5055. ctrl+c shuts everything down
cleanly (rfid reader, thermal sensor, camera and alert all get closed).

only `main.py` and the `test_*.py` files are runnable. the other files are components that just get
imported. to try a part on its own, from `src`:

| command | what it does |
|---|---|
| `python3 test_card_reader.py [--button-pin N]` | the rfid reader + card list, with a button (or Enter) to add/remove cards |
| `python3 test_thermal.py [--delay N]` | live thermal readings, shows why it does or does not trip |
| `python3 test_camera.py` | one camera check, saves `detection.jpg` if it sees a person |
| `python3 test_notif.py` | sends test notifications to your phone |
| `python3 test_dashboard.py` | the dashboard against a fake alarm (no pi needed) |
| `python3 test_link.py [--slow N] [--no-push]` | the link to the dashboard server, with a fake alarm (see below) |

## dashboard server (pi-server)

the pi 5 (`pi-server`) runs a second dashboard that's always on, reachable from our own
devices over tailscale, and (read-only) from the internet through a cloudflare tunnel.
it shows the alarm's state and can arm/disarm it. the alarm (`pi-system`) still works
without it, and still has its own local dashboard (schedule, cards, photo) like before.

```
 your phone/laptop                  pi-server                          pi-system
 (on tailscale)        --->   control  :5055 (tailscale)   <--->   link :5056 (tailscale)
 the internet  --> cloudflared --> public :8055 (127.0.0.1)          (the alarm)
```

- `http://pi-server:5055` the full page with the arm/disarm button. only reachable over tailscale
- `http://127.0.0.1:8055` the read-only copy, on the pi itself. **point cloudflared here and nowhere
  else.** it has no routes that change anything, and it leaves out the log (it has card ids)
- the alarm pushes its state to the server whenever it changes, and the server also asks for it every
  60 s, so a lost push or a reboot can't leave the page wrong for long. arm/disarm from the page gets
  sent to the alarm right away, and if the alarm is down, again when it's back (a newer press replaces
  an older one, and they're dropped after 10 min)
- there's no login: anyone on our tailnet can arm and disarm. the control side refuses requests a web
  page could fake (other sites, non-json posts, unknown host names), so a random website you visit
  can't disarm it through your browser

install it on pi-server (no sudo needed). it starts at boot and restarts itself if it dies:

```
server/install_service.sh                     # install (or update) and start
systemctl --user status denied-server         # is it running
journalctl --user-unit=denied-server -f       # what it prints
systemctl --user restart denied-server        # after a git pull
server/install_service.sh --remove            # take it out again
```

or run it by hand with `./run.sh server`. settings are environment variables, all optional, in
`~/.config/denied-server.env` for the service (restart it after changing them):

| environment variable | what it does |
|---|---|
| `SYSTEM_URL` | where the alarm's link is. default `http://pi-system:5056` |
| `SYNC_INTERVAL` | seconds between the server's own checks on the alarm. default 60 |
| `CONTROL_PORT` / `PUBLIC_PORT` | default 5055 / 8055 |
| `CONTROL_HOST` | address(es) for the control side, comma separated. default: the pi's tailscale ones |
| `SERVER_DATA` | the file it saves the last state + commands to. default `server/server.json` (gitignored) |

the page is just `server/page/` (html, css, js). it's read on every request, so edit it however you
like, no restart, just reload. the server only cares about the api, which the page gets everything from:

| route | what it does |
|---|---|
| `GET /api/v1/state` | `alarm` (state, version, time, and on the control side the `log`), `reachable`, `last_seen`, `control` (false on the public side) and, control side only, `commands` |
| `POST /api/v1/commands` | `{"action": "arm"}` or `"disarm"`. control side only, answers 202 straight away |

the alarm isn't connected to the server yet (that's next). to try the server now, run the fake alarm
on pi-system: `./run.sh test_link.py`, then use the page. Enter (or `kill -USR1`) flips it like a card.
the alarm's side of the connection is `src/link.py`, which the real alarm will use.

to go back to how things were before the server: `git switch main` (or the `pre-server` tag), and
`server/install_service.sh --remove` on pi-server.

## rfid cards

the card logic (`src/rfid.py`) keeps the list of allowed cards in `src/cards.json`, as
hex strings like `["deadbeef"]`. that file is in `.gitignore`, so your card ids
stay off github. the file gets created/updated automatically.

- known card: arms the alarm if it's disarmed, disarms it otherwise (green flash)
- unknown card: nothing happens except a red flash (and it shows in the dashboard log with its id)
- add or remove a card: press Add / remove card on the dashboard, then scan the card within
  10 seconds. unknown cards get added, known ones get removed
- every scan, add and remove is logged on the dashboard with the card's id

if you ever get locked out, just edit or delete `src/cards.json` and restart. if the file can't be read, it's
moved to `src/cards.json.bad` and the list starts empty.

## files

| file | what it does |
|---|---|
| `src/main.py` | starts everything and handles ctrl+c |
| `src/test_*.py` | stand-alone runners for one part at a time (see above) |
| `src/alarm.py` | the event queue + state machine |
| `src/states.py` | the `State` and `Event` enums |
| `src/rfid.py` | the card side: allowed list, scan loop, accept/reject/add/remove |
| `src/mfrc522.py` | low level rc522 driver (spi registers, reading a card's uid) |
| `src/thermal.py` | amg8833 thermal sensor, reports a trip when something warm moves |
| `src/camera.py` | yolo person detection (onnxruntime), reports confirm/clear |
| `src/picam.py` | opens the pi camera (picamera2) or a webcam (opencv), same interface for both |
| `src/clock.py` | weekly arming schedule (saved in `schedule.json`). sleeps until the next window start/end and gets woken when the schedule is edited |
| `src/output.py` | siren, and the rgb led (alert blinking, scan flashes) |
| `src/notif.py` | ntfy phone notifications + the dashboard's notification log |
| `src/dashboard.py` | the web dashboard |
| `src/link.py` | the alarm's side of the connection to the dashboard server |
| `src/tailnet.py` | serving on the tailscale address (waits for it at boot), and refusing requests a web page could fake |
| `server/server.py` | the dashboard server for pi-server (starts the rest) |
| `server/store.py` | what it remembers: the alarm's newest state and the arm/disarm commands (saved to `server/server.json`) |
| `server/sync.py` | its one thread that talks to the alarm: pushes commands, checks the state every minute |
| `server/web.py` | the public (read-only) and control apps |
| `server/page/` | the server's page. edit it while it runs |
| `server/install_service.sh` | installs the server as a systemd user service |
| `camera_detection/` | the yolo11n.onnx model used by the camera |
| `media/` | the siren sound |
| `tests/` | regression tests with fake hardware |

## testing without the pi

from the repo root, after `./setup.sh` (no hardware needed, nothing gets sent):

```
.venv/bin/python -m unittest discover tests
```

`RFID` takes an optional `reader=` argument, which can be any object with `scan_once()` and
`close()` methods, so the card logic (accept, reject, add/remove, cooldown, `cards.json`) can be
tested on a laptop with a fake reader. `mfrc522.py` (and `spidev`) only gets imported when no
reader is passed in.

## typing (please keep it up)

everything in `src/` has type annotations, so hovering anything in vs code shows a real type (never `Unknown`)
and mistakes get caught while you type. when you add or change code:

- annotate every function: parameters and the return type (`-> None` too). callbacks get a `Callable`,
  like `Callable[[bytes], None]` for "takes a card uid, returns nothing"
- annotate attributes that start empty, like `self.thread: threading.Thread | None = None`
- libraries with no type hints (gpiozero, spidev) have small stubs in `typings/`. if you use a new function
  from one of them, add it to the stub. that's the only way to keep it from showing `Unknown`
- `pyrightconfig.json` turns on strict checking. the problems panel in vs code (pylance) should stay empty.
  you can also run `pip install basedpyright` then `basedpyright` in the repo root

## when things go wrong

- **camera can't verify** (webcam won't open, no frames, a crash): no alert goes out. it's written to the
  dashboard log as "Camera could not verify: ..." (the same problem at most once a minute)
- **thermal sensor can't be read, or the room never holds still for a minute**: also written to the dashboard
  log, once per problem
- the thermal motion settings (`MOTION_THRESHOLD_C`, `MIN_PIXELS_CHANGED` in `thermal.py`) were tuned on the real sensor

## status

- the rfid reader (both `mfrc522.py` and `rfid.py`), the new events and the cleanup code are written but have not been tested on the pi yet
- add/remove card events are logged but don't flash the led yet
- the thermal and camera timing/thresholds are tested against fake sensors only. the real numbers (jitter, how fast yolo runs, how long the webcam takes to open) need checking on the pi
