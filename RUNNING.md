# running DENied

three machines, all on our tailscale tailnet. the README has the details, this is the short version.

| machine | what runs there | how it runs |
|---|---|---|
| `pi-system` (pi 4) | the alarm: sensors, camera, siren, cards | by hand: `./run.sh` |
| `pi-server` (pi 5) | the dashboard + the clip checks | a service, starts at boot |
| `fedoravon` (laptop) | the optional inference helper (gpu) | by hand: `./run.sh helper` |

```
pi-system (alarm) --state, clips--> pi-server --"check this clip"--> laptop (optional)
                  <--arm/disarm,---           <----verdict-----      5 s timeout, else
                     verdicts                                        pi-server checks it itself
```

the alarm works on its own if pi-server is down, and pi-server works on its own if the laptop is off.

## first time, on every machine

```
git pull
./setup.sh            # makes .venv
```

## the alarm (pi-system)

once: the apt packages, spi/i2c and the bluetooth speaker from the README, and `NTFY_TOPIC` in `/etc/environment`.

```
./run.sh              # runs the alarm. ctrl+c stops it
```

- local dashboard (schedule, cards, photo): http://127.0.0.1:5055 on the pi itself
- it connects to pi-server by itself (`SERVER_URL`, default `http://pi-server:5055`)
- `./run.sh test_alarm.py` runs it with a pretend thermal sensor (Enter = a trip), for trying things

## the server (pi-server)

once:

```
server/install_service.sh     # systemd user service: starts at boot, restarts if it dies
```

then put the settings in `~/.config/denied-server.env` (one `NAME=value` per line) and restart it:

```
NTFY_TOPIC=<same topic as the alarm>
INFERENCE_DEVICES=fedoravon=http://fedoravon:5070
```

```
systemctl --user status denied-server         # is it running
systemctl --user restart denied-server        # after a git pull or a settings change
journalctl --user-unit=denied-server -f       # what it prints
```

- dashboard with arm/disarm: http://pi-server:5055 from anything on the tailnet
- read-only copy for the cloudflare tunnel: http://127.0.0.1:8055 on pi-server (point cloudflared there only)
- by hand instead of the service: `./run.sh server`

## the laptop helper (optional)

once (no sudo, about 7 GB): `helper/setup.sh`. it needs a working nvidia driver for the gpu (`nvidia-smi`),
without one it still runs on the cpu.

```
./run.sh helper       # ctrl+c stops it
```

pi-server notices it within a minute and sends it the checks (bigger model + a one-line description of who's
there in the notification). stop it and the checks go back to pi-server by themselves.

## going back

the version from before all this is tagged `pre-server`: `git switch main` (or `git checkout pre-server`), and
`server/install_service.sh --remove` on pi-server.
