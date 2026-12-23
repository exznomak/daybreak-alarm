# Details

For people who want to know how Daybreak works or change it. To just use it, the [README](../README.md) is enough.

## Parts

| File | What it does |
|---|---|
| `app.py` | Web server and pages (aiohttp, port 8765) |
| `sunrise.py`, `curves.py` | The schedule, and the light curve of the sunrise |
| `sound.py` | Rings the alarm: volume, fade-in, snooze, reconnecting, repairs |
| `speaker.py` | Finds, pairs and remembers the Bluetooth speaker |
| `devices.py`, `lamps.py` | Tapo lamps |
| `plugs.py`, `auto_off.py` | Tapo plugs, and switching things off after the alarm |
| `storage.py`, `features.py`, `diagnostics.py` | Safe settings files, history, log |
| `static/` | The two web pages |
| `system/` | systemd services used by the installer |

## Where the installer puts things

| Place | What |
|---|---|
| `/opt/daybreak` | The program and its Python packages |
| `/var/lib/daybreak` | Alarm, speaker, lamps, history and log |
| `/etc/daybreak.env` | Tapo account and optional settings (readable by root and Daybreak only) |
| `daybreak.service` | Runs Daybreak as its own user without admin rights |
| `daybreak-bt-repair.path/.service` | Restarts Bluetooth when Daybreak asks. It accepts only the words `bluealsa` and `bluetooth`. |

On a computer with a desktop, the installer asks first and then switches off the desktop's own Bluetooth sound (two small files in `/etc/wireplumber`), because only one program can use the speaker. The uninstaller removes them.

## How the sound reaches the speaker

`ffmpeg` plays the tune to [BlueALSA](https://github.com/arkq/bluez-alsa), which sends it to the speaker through BlueZ, the Linux Bluetooth system.

- **Volume.** If the speaker allows it, Daybreak sets the speaker's own volume through BlueZ and reads it back. A speaker that never offers its volume gets the sound made quieter or louder in software: 100 % is full, 50 % is -12 dB, 10 % is -40 dB.
- **Silent check.** Ten minutes before the sound is due, 20 seconds of silence are streamed through the same path. If the speaker does not take it, Daybreak repairs the link in steps: reconnect, restart BlueALSA, restart Bluetooth.
- **While ringing.** Daybreak watches how much audio the speaker really takes. If it falls 15 seconds behind, or the link drops, the same repairs run until you press Stop, or for 3 hours.
- **Fade-in.** 90 seconds, from 30 dB below your volume. A retry after a dropout skips the fade, so an alarm on a bad link still gets loud.

"Start playing … before" can never be earlier than the start of the sunrise.

## Optional settings

Edit with `sudo nano /etc/daybreak.env`, then `sudo systemctl restart daybreak`.

| Setting | Meaning |
|---|---|
| `TAPO_USERNAME`, `TAPO_PASSWORD` | Tapo account. Easier to change by running `install.sh` again. |
| `SUNRISE_ALLOWED_HOSTS` | Extra names the page may be opened under, separated by commas, for example `alarm.example.com` behind your own proxy |
| `SUNRISE_BACKEND` | `demo` simulates two lamps. Leave it out for normal use. |
| `SUNRISE_PORT` | Another port than 8765. The installer's own check expects 8765. |
| `TAPO_DISCOVERY_TARGET` | Broadcast address to search for lamps, if the normal search finds nothing, for example `192.168.1.255` |

## Logs

```
journalctl -u daybreak -n 100
```

## Try it without installing

This shows the pages with two simulated lamps. It needs Python 3.11 or newer. The speaker part needs Linux with Bluetooth.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
SUNRISE_BACKEND=demo .venv/bin/python app.py
```

Then open http://localhost:8765.

## Tests

```
.venv/bin/python -m unittest discover -t . -s tests
```

They need Linux and take a few minutes. No speaker, lamp or Tapo account is used.

## Safety of the web page

There is no login. Requests are accepted only under local names and private addresses, changes only from the page itself (this blocks other websites from controlling your alarm through your browser), and nothing on the page can show the Tapo password. That is right for a home network, not for the internet.
