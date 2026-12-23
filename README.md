# Daybreak: a Bluetooth alarm clock with an optional sunrise

Turn a Raspberry Pi (or any small Linux computer) into an alarm clock that you set from your phone.

<img src="docs/alarm.png" width="360" alt="The alarm page on a phone: wake-up time, days, speaker and sound">

- **Plays a wake-up tune on your own Bluetooth speaker.** Snooze and Stop are on your phone.
- **Checks the speaker before you need it.** Ten minutes before the sound it connects and tests the speaker silently, and tries to fix the connection if something is wrong. If the speaker drops out while ringing, it keeps reconnecting until you press Stop.
- **Can light the room like a sunrise**, if you have TP-Link Tapo color lamps. This part is optional.
- **Can switch on Tapo plugs**, for example a coffee maker 5 minutes before you wake up. Also optional.

It runs in your home. There is no Daybreak account, no app to install and no subscription.

> **Keep a second alarm for important mornings.** A power cut, an empty speaker battery or a Bluetooth problem can silence any alarm like this one.

## What you need

| | |
|---|---|
| **A small computer that stays on** | A Raspberry Pi 3, 4, 5 or Zero 2 W is a good choice. A PC with Debian 12 or newer, or Ubuntu 24.04 or newer, works too if it has Bluetooth. |
| **A Bluetooth speaker** | It must play music over normal Bluetooth, as nearly all do. Keep it plugged in at night. |
| **Home Wi-Fi or a network cable** | Your phone and the small computer must be on the same home network. |
| *Optional:* **Tapo lamps** | L530, L535 or L630 bulbs, or the L930 light strip. |
| *Optional:* **Tapo plugs** | P100, P105, P110, P115, P125 or P125M. Not power strips. |

You type a few commands, but you can copy and paste them all. Plan about 30 minutes.

## Step 1: Prepare the Raspberry Pi

*Already have a Pi or Linux computer running? Go to step 2.*

1. On your normal computer, install **Raspberry Pi Imager** from [raspberrypi.com/software](https://www.raspberrypi.com/software/) and put a microSD card in the computer.
2. In Imager, choose your Pi model. As the operating system choose **Raspberry Pi OS (other)**, then **Raspberry Pi OS Lite (64-bit)**. Then choose your card.
3. When Imager offers settings, fill them in:
   - **Hostname:** `daybreak`
   - **Username and password:** choose your own and write them down
   - **Wi-Fi:** your home network's name and password
   - **Time zone:** yours
   - **SSH:** switch it on, with password login
4. Write the card, put it in the Pi and plug the Pi in. Give it about 3 minutes for the first start.

## Step 2: Open a terminal on it

On your normal computer, open **Terminal** (Mac) or **PowerShell** (Windows: press Start and type `powershell`).

Type this, with the username you chose in place of `yourname`:

```
ssh yourname@daybreak.local
```

Answer `yes` if it asks about the connection, then type your password. Nothing shows while you type a password. That is normal.

*Not found?* Wait two more minutes and try again. If it still fails, look up the Pi's address in your router's device list and use that, for example `ssh yourname@192.168.1.50`.

## Step 3: Install Daybreak

Paste these lines one at a time:

```
sudo apt update && sudo apt install -y git
```

```
git clone https://github.com/exznomak/daybreak-alarm.git
```

```
cd daybreak-alarm && sudo ./install.sh
```

It takes a few minutes. It asks whether you have Tapo lamps or plugs:

- **No lamps:** press Enter.
- **Yes:** type `y`, then the email and password of your Tapo account. They are saved only on this computer, in a file that other users of it cannot read.

At the end it shows an address, such as `http://192.168.1.50:8765`.

## Step 4: Connect your speaker

1. Open that address in your phone's browser. The phone must be on your home Wi-Fi.
2. If the page says the alarm uses a different time zone from your phone, tap the button to fix it.
3. Put the speaker in **pairing mode**: usually you hold its Bluetooth button until a light blinks. Keep it near the Pi.
4. Tap **Find speakers**, wait about 15 seconds, and tap your speaker.
5. Open **Sound** and tap **Test**. You should hear the tune. Set the volume you want to wake up to.

**Now check two things on the speaker itself:**

- **Automatic switch-off.** Many speakers turn off when nothing plays for a while, and a speaker that is off cannot ring. Switch this off in the speaker's own app or settings.
- **Power.** Leave it on its charger.

## Step 5: Set the alarm

1. Tap the big time, choose when to wake up, and tap **Done**.
2. Tap the days it should repeat on.
3. Switch the alarm on at the top right. It says **Today**, **Tomorrow** or a date for the next alarm.

**Try it before you rely on it:** set the alarm a few minutes ahead and let it ring. Then set your real time. If you sleep near the speaker, also try it once from its place in the bedroom.

**Tip:** add the page to your home screen so it opens like an app. On iPhone use Share, then *Add to Home Screen*. On Android use the browser menu, then *Add to Home screen*.

## Step 6 (optional): Lamps and plugs

Set the lamps up in the Tapo app first. In that app, also switch on **Third-Party Compatibility** (under *Me*, then *Third-Party Services*). Without it Daybreak cannot reach them.

1. On the alarm page, tap **Lamps, plugs and sunrise** at the bottom.
2. Under **Lamps**, tap **Scan network**, then tap the lamps you want.
3. Tap **30 s** to see a quick sunrise. Pick another style at the top if you like.
4. Under **Before & after**, tap **Find plugs** and choose the ones to switch on, and how many minutes before you wake up. You can also have everything switch off some time after the alarm.

Said no to Tapo during the install? Run `cd ~/daybreak-alarm && sudo ./install.sh` again and answer `y`.

> **Plugs:** only use Daybreak for devices that are safe to start with nobody in the room. Do not use it for heaters.

## If something does not work

| Problem | Try this |
|---|---|
| **The page does not open** | Use `http`, not `https`, and include `:8765`. Check that the phone is on home Wi-Fi, not mobile data or a guest network. |
| **No speakers found** | The speaker must be in pairing mode while it searches. Many leave it after a minute or two, so start pairing mode and tap Find speakers right away. |
| **It pairs but does not connect** | Your phone may be holding the speaker. Turn off Bluetooth on the phone, then try again. |
| **Test sound failed** | Switch the speaker off and on. If that does not help, tap **Forget this speaker** and pair it again. |
| **The test is too quiet** | Some speakers do not let a computer change their volume. Turn the speaker up with its own buttons first, then use the slider. |
| **It cuts out** | Move the speaker and the Pi closer together, and the Pi away from the Wi-Fi router. A Pi's built-in Bluetooth is weak; a USB Bluetooth adapter often helps. |
| **Lamps not found** | Check that they work in the Tapo app, that Third-Party Compatibility is on, and that they are on the same network as the Pi. |
| **The alarm rang at the wrong hour** | Check the time zone under **Lamps, plugs and sunrise**, then **System**. |

Still stuck? Open an [issue](https://github.com/exznomak/daybreak-alarm/issues) and say which computer and speaker you use. You can download a log under **System**. It never contains your Tapo password, but it does show lamp names and home network addresses, so look through it before you share it.

## Update or remove

Update, keeping your alarm, speaker and lamps:

```
cd ~/daybreak-alarm && git pull && sudo ./install.sh
```

Remove:

```
cd ~/daybreak-alarm && sudo ./uninstall.sh
```

## Good to know

- **The page has no password.** Anyone on your home Wi-Fi can open it and change the alarm. Give visitors your guest network, and never open port 8765 to the internet.
- **It rings for up to 3 hours** if nobody presses Stop.
- **What has been tried.** The alarm, lamps and plugs grew out of my own daily setup, with Tapo L535 bulbs, L930 strips and P125M plugs. This public version was installed on a fresh Debian 13 and tested with a simulated Bluetooth speaker: pairing, volume, a real alarm and a dropout. It has not been tried yet on a Raspberry Pi, on Ubuntu, on a computer with a desktop, or with other Tapo models. Please report how it goes.

How it works, the settings file and running the tests: [docs/DETAILS.md](docs/DETAILS.md).

Not connected to TP-Link or Raspberry Pi. Free to use under the [MIT license](LICENSE).
