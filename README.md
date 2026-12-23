# Daybreak: a sunrise alarm clock with your Tapo lamps

Wake up to light instead of a sudden noise. Daybreak turns TP-Link Tapo color lamps into a sunrise: they start deep red, slowly grow warmer and brighter, and reach full light at your wake-up time. Then a tune plays on your Bluetooth speaker.

It runs on a Raspberry Pi or any small Linux computer, and you set it from your phone.

<p>
<img src="docs/alarm.png" width="340" alt="The alarm page on a phone: wake-up time, days, sunrise, speaker and sound">
<img src="docs/sunrise.png" width="340" alt="The sunrise page: styles, a preview of the light, length and brightness">
</p>

- **A real sunrise in your bedroom.** Choose from seven styles, or draw your own curve of brightness and color. Set how long it takes and how bright it gets, and preview it in 30 seconds.
- **Uses the lamps you have.** Several Tapo bulbs and light strips rise together. If a lamp loses its connection, Daybreak brings it back into the sunrise.
- **A wake-up tune on any normal Bluetooth speaker.** It fades in, and Snooze and Stop are on your phone. Daybreak checks the speaker silently 10 minutes before, and keeps reconnecting if it drops out.
- **Switches on Tapo plugs**, for example a coffee maker 5 minutes before you wake up. Lamps and plugs can switch off by themselves later.

You can use the sunrise without a speaker, or the sound without lamps.

It runs in your home. There is no Daybreak account, no app to install and no subscription.

> **Keep a second alarm for important mornings.** A power cut, or a Wi-Fi or Bluetooth problem, can stop any alarm like this one.

## What you need

| | |
|---|---|
| **A small computer that stays on** | A Raspberry Pi 3, 4, 5 or Zero 2 W is a good choice. A PC with Debian 12 or newer, or Ubuntu 24.04 or newer, works too if it has Bluetooth. |
| **Tapo color lamps** | L530, L535 or L630 bulbs, or the L930 light strip. One is enough; two or more light the room better. |
| **A Bluetooth speaker**, for sound | It must play music over normal Bluetooth, as nearly all do. Keep it plugged in at night. |
| **Home Wi-Fi or a network cable** | Your phone and the small computer must be on the same home network. |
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

It takes a few minutes. It asks whether you have Tapo lamps or plugs. Type `y`, then the email and password of your Tapo account. They are saved only on this computer, in a file that other users of it cannot read. (No lamps? Press Enter to use only the sound.)

At the end it shows an address, such as `http://192.168.1.50:8765`.

## Step 4: Set up your sunrise

First, in the Tapo app: check that your lamps work there, and switch on **Third-Party Compatibility** (under *Me*, then *Third-Party Services*). Without it Daybreak cannot reach them.

1. Open the address from step 3 in your phone's browser. The phone must be on your home Wi-Fi.
2. If the page says the alarm uses a different time zone from your phone, tap the button to fix it.
3. Tap **Sunrise**. Under **Lamps**, tap **Scan network**, then tap the lamps you want.
4. Tap **30 s** to watch a quick sunrise.
5. Pick the style you like at the top. **Length** is how long before your wake-up time the light starts, and **Maximum brightness** is how bright it ends.

**Plugs and switching off:** under **Before & after**, tap **Find plugs**, choose the ones to switch on, and set how many minutes before you wake up. There you can also have everything switch off some time after the alarm.

> **Plugs:** only use Daybreak for devices that are safe to start with nobody in the room. Do not use it for heaters.

Pressed Enter at the Tapo question? Run `cd ~/daybreak-alarm && sudo ./install.sh` again and answer `y`.

## Step 5: Connect your speaker

1. Go back to the alarm page and open **Speaker**.
2. Put the speaker in **pairing mode**: usually you hold its Bluetooth button until a light blinks. Keep it near the Pi.
3. Tap **Find speakers**, wait about 15 seconds, and tap your speaker.
4. Open **Sound** and tap **Test**. You should hear the tune. Set the volume you want to wake up to.

**Now check two things on the speaker itself:**

- **Automatic switch-off.** Many speakers turn off when nothing plays for a while, and a speaker that is off cannot ring. Switch this off in the speaker's own app or settings.
- **Power.** Leave it on its charger.

## Step 6: Set the alarm

1. Tap the big time, choose when to wake up, and tap **Done**.
2. Tap the days it should repeat on.
3. Switch the alarm on at the top right. It says **Today**, **Tomorrow** or a date for the next alarm.

**Try it before you rely on it:** set the alarm a few minutes ahead and let it run. The sunrise then starts part of the way through. Then set your real time. If you sleep near the speaker, also try it once from its place in the bedroom.

**Tip:** add the page to your home screen so it opens like an app. On iPhone use Share, then *Add to Home Screen*. On Android use the browser menu, then *Add to Home screen*.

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
| **The alarm rang at the wrong hour** | Check the time zone under **Sunrise**, then **System**. |

Still stuck? Open an [issue](https://github.com/exznomak/daybreak-alarm/issues) and say which computer and speaker you use. You can download a log under **Sunrise**, then **System**. It never contains your Tapo password, but it does show lamp names and home network addresses, so look through it before you share it.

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
