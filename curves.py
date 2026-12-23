"""Sunrise curves.

A sunrise is two small curves over the run (position 0 = start, 1 = wake-up):

* brightness: how bright the light *looks*, 0–100 (CIE lightness, so equal steps look equal);
* kelvin: the colour temperature, from deep red (600 K) up to white (6500 K).

Lamp commands are derived from those. Below 2500 K the bulbs cannot make white, so the
colour comes from colour mode along a tuned red-to-peach path; from 2500 K, or as soon as colour
mode cannot give enough light, the lamp switches to white mode. Colour mode is much dimmer
than white mode, so its percentage is scaled by the model's colour output; that keeps the
light level continuous across the switch without any per-curve tuning.
"""
import copy
import math
from bisect import bisect_left

KELVIN_MIN, KELVIN_MAX = 600, 6500
WHITE_MIN = 2500  # warmest white the supported lamps make
# Colour mode at 100 % compared with white mode at 100 %, per lamp model. Seeded from the
# tuning the old curve used (colour 100 % matched white 40 % at 2500 K), not from a light meter;
# each lamp also has an optional brightness trim on the Lamps tab.
COLOR_OUTPUT = {"L535": 0.40, "L930": 0.40}
DEFAULT_COLOR_OUTPUT = 0.40
MAX_POINTS = 8

PRESETS = [
    {"id": "classic", "label": "Classic 30 min", "duration": 30, "curve": {
        "brightness": [[0, 4], [0.125, 20], [0.25, 38], [0.5, 69], [0.6, 74], [0.75, 87], [1, 100]],
        "kelvin": [[0, 600], [0.25, 1500], [0.5, 2500], [0.6, 2650], [0.75, 3250], [1, 4000]]}},
    {"id": "gentle", "label": "Gentle 45 min", "duration": 45, "curve": {
        "brightness": [[0, 3], [0.3, 15], [0.6, 45], [0.85, 80], [1, 100]],
        "kelvin": [[0, 600], [0.4, 1500], [0.7, 2500], [1, 3500]]}},
    {"id": "quick", "label": "Quick 15 min", "duration": 15, "curve": {
        "brightness": [[0, 4], [0.5, 60], [1, 100]],
        "kelvin": [[0, 800], [0.45, 2500], [1, 4000]]}},
    # Shaped like measured commercial sunrise clocks (Lumie Bodyclock, Philips SmartSleep, Beurer WL75; pillow
    # measurements, optimizeyourbiology.com, 2026-12): deep red start, ~1500 K at half time, ~2700 K at the end;
    # light stays very low for the first half (light output about 1 % at 1/4, 2.5 % at 1/2, 20 % at 3/4) and
    # most of it comes in the last few minutes. 2500 K is reached near where white mode takes over (~0.83).
    {"id": "natural", "label": "Natural 30 min", "duration": 30, "curve": {
        "brightness": [[0, 4], [0.25, 9], [0.5, 18], [0.75, 52], [0.875, 79], [1, 100]],
        "kelvin": [[0, 600], [0.25, 900], [0.5, 1500], [0.8, 2500], [1, 2700]]}},
    # Presets shaped like well-known sunrise clocks. Colour points are the measured start / half / end values
    # (optimizeyourbiology.com pillow tests); brightness shapes follow the written descriptions, not read
    # from their charts, so they are approximations. Brightness numbers are CIE L* (1 % output = L* 9,
    # 5 % = 27, 20 % = 52, 50 % = 76). Not made or endorsed by those brands.
    # Philips SmartSleep (HF3650 / Somneo; HF3520 similar): 800 K -> 1550 K -> 2750 K; dim for most of it,
    # brightening near the end.
    {"id": "philips", "label": "SmartSleep style 30 min", "duration": 30, "curve": {
        "brightness": [[0, 4], [0.25, 9], [0.5, 27], [0.75, 57], [1, 100]],
        "kelvin": [[0, 800], [0.5, 1550], [0.8, 2450], [1, 2750]]}},
    # Lumie Bodyclock (Shine 300 / Glow 150 / Spark 100): deep red (~624 nm) -> 1550 K -> 2600 K; under 0.2 %
    # through half of it, under 10 % until minute 20-23, most of the light in the last 5 minutes.
    {"id": "lumie", "label": "Bodyclock style 30 min", "duration": 30, "curve": {
        "brightness": [[0, 2], [0.5, 4], [0.7, 25], [0.83, 52], [1, 100]],
        "kelvin": [[0, 600], [0.5, 1550], [0.85, 2500], [1, 2600]]}},
    # Beurer WL75: deep red (~622 nm) -> 1450 K -> ~2800 K; 1-3 % for the first 15 minutes, then white comes in
    # and climbs in a straight line, past half output by minute 22.
    {"id": "beurer", "label": "WL75 style 30 min", "duration": 30, "curve": {
        "brightness": [[0, 4], [0.5, 20], [0.6, 55], [0.73, 76], [1, 100]],
        "kelvin": [[0, 600], [0.5, 1450], [0.6, 2500], [1, 2800]]}},
]


def preset(preset_id):
    for row in PRESETS:
        if row["id"] == preset_id:
            return copy.deepcopy(row)
    raise ValueError("Unknown preset")


class CubicCurve:
    """Monotone cubic interpolation: smooth, and never overshoots its points."""

    def __init__(self, positions, values):
        self.positions, self.values = tuple(positions), tuple(values)
        widths = self.widths = [b - a for a, b in zip(positions, positions[1:])]
        slopes = [(b - a) / h for a, b, h in zip(values, values[1:], widths)]
        if len(values) == 2:
            self.derivatives = [slopes[0], slopes[0]]
        else:
            def end(h0, h1, m0, m1):
                value = ((2 * h0 + h1) * m0 - h0 * m1) / (h0 + h1)
                if value * m0 <= 0:
                    return 0
                if m0 * m1 <= 0 and abs(value) > abs(3 * m0):
                    return 3 * m0
                return value
            derivatives = [end(widths[0], widths[1], slopes[0], slopes[1])]
            for i in range(1, len(values) - 1):
                before, after = slopes[i - 1], slopes[i]
                if before * after <= 0:
                    derivatives.append(0)
                else:
                    w1, w2 = 2 * widths[i] + widths[i - 1], widths[i] + 2 * widths[i - 1]
                    derivatives.append((w1 + w2) / (w1 / before + w2 / after))
            derivatives.append(end(widths[-1], widths[-2], slopes[-1], slopes[-2]))
            self.derivatives = derivatives

    def at(self, progress):
        i = max(0, min(len(self.widths) - 1, bisect_left(self.positions, progress) - 1))
        t = (progress - self.positions[i]) / self.widths[i]
        t2, t3 = t * t, t * t * t
        values, widths, derivatives = self.values, self.widths, self.derivatives
        value = ((2*t3 - 3*t2 + 1) * values[i] + (t3 - 2*t2 + t) * widths[i] * derivatives[i]
                 + (-2*t3 + 3*t2) * values[i + 1] + (t3 - t2) * widths[i] * derivatives[i + 1])
        return max(min(values[i], values[i + 1]), min(max(values[i], values[i + 1]), value))


def light_from_perceived(level):
    """CIE lightness L* (0–100) to relative light output (0–1)."""
    if level <= 0:
        return 0.0
    return ((level + 16) / 116) ** 3 if level > 8 else level / 903.3


def perceived_from_light(light):
    if light <= 0:
        return 0.0
    return 116 * light ** (1 / 3) - 16 if light > 216 / 24389 else light * 903.3


def kelvin_rgb(kelvin):
    """Black-body colour (Tanner Helland's fit), extended down to deep red."""
    t = kelvin / 100
    r = 255 if t <= 66 else 329.698727446 * (t - 60) ** -.1332047592
    g = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * (t - 60) ** -.0755148492
    b = 255 if t >= 66 else 0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    return [round(max(0, min(255, n))) for n in (r, g, b)]


# Colour-mode colours below 2500 K: deep red to the pale peach that matches the bulbs' own 2500 K
# white. These are the tuned colours of the old 60-step curve. Textbook black-body colours stay a
# saturated orange up to 2500 K, which makes the switch to white look like a jump.
WARM_PATH = ["#ff1400", "#ff3000", "#ff6000", "#ff8c16", "#ffb14b", "#ffca83", "#ffdda8"]
_WARM = [[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in WARM_PATH]


def color_rgb(kelvin):
    """Colour-mode RGB for a colour temperature below 2500 K."""
    f = max(0.0, min(1.0, (kelvin - KELVIN_MIN) / (WHITE_MIN - KELVIN_MIN))) * (len(_WARM) - 1)
    i = min(len(_WARM) - 2, int(f))
    mix = f - i
    return [round(a + (b - a) * mix) for a, b in zip(_WARM[i], _WARM[i + 1])]


def validate_curve(curve):
    if not isinstance(curve, dict) or set(curve) != {"brightness", "kelvin"}:
        raise ValueError("The sunrise curve is incomplete.")
    result = {}
    for name, low, high in (("brightness", 0, 100), ("kelvin", KELVIN_MIN, KELVIN_MAX)):
        points = curve[name]
        if not isinstance(points, list) or not 2 <= len(points) <= MAX_POINTS:
            raise ValueError(f"Use 2–{MAX_POINTS} points for each curve.")
        previous, clean = -1, []
        for point in points:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise ValueError("A curve point is incomplete.")
            position, value = point
            for number in point:
                if type(number) not in (int, float) or not math.isfinite(number):
                    raise ValueError("Curve points must be numbers.")
            if not previous < position <= 1:
                raise ValueError("Curve points must run from the start to the wake-up time in order.")
            if not low <= value <= high:
                raise ValueError("Brightness must be 0–100." if name == "brightness" else f"Colour must be {KELVIN_MIN}–{KELVIN_MAX} K.")
            previous = position
            clean.append([position, value])
        if clean[0][0] != 0 or clean[-1][0] != 1:
            raise ValueError("Each curve must start at the sunrise start and end at wake-up.")
        result[name] = clean
    return result


class Sunrise:
    """A compiled curve: sample(progress) gives the command for one moment."""

    def __init__(self, curve, max_brightness=100, warmth=0):
        curve = validate_curve(curve)
        self.curve = curve
        self.level = CubicCurve(*zip(*curve["brightness"]))
        self.temperature = CubicCurve(*zip(*curve["kelvin"]))
        self.scale = max_brightness / 100
        self.warmth = warmth / 100

    def kelvin_at(self, progress):
        kelvin = self.temperature.at(progress)
        # Warmth lowers the whole colour path by up to 30 %.
        return max(KELVIN_MIN, kelvin * (1 - .3 * self.warmth))

    def light_at(self, progress):
        return light_from_perceived(self.level.at(progress) * self.scale)

    def sample(self, progress, color_output=DEFAULT_COLOR_OUTPUT, trim=100):
        p = max(0, min(1, progress))
        light = self.light_at(p) * trim / 100
        kelvin = self.kelvin_at(p)
        if kelvin < WHITE_MIN and light <= color_output:
            return {"brightness": max(1, min(100, round(100 * light / color_output))), "kind": "color",
                    "rgb": color_rgb(kelvin), "kelvin": round(kelvin)}
        white = max(WHITE_MIN, min(KELVIN_MAX, round(kelvin)))
        return {"brightness": max(1, min(100, round(100 * light))), "kind": "white",
                "rgb": kelvin_rgb(white), "kelvin": white}


def from_legacy(stages, adjustments):
    """Turn an old stage list into the Classic shape with the same end point.

    The old format stored 30–60 lamp commands; only its final brightness and colour
    are kept. Its warmth carries over; colour-only and white-handoff tuning do not.
    """
    final = stages[-1]
    dimming = adjustments.get("dimming", 0) / 100
    if final["kind"] == "white":
        light = final["brightness"] * (1 - dimming) / 100
        kelvin = final["kelvin"]
    else:
        light = final["brightness"] * (1 - dimming) / 100 * DEFAULT_COLOR_OUTPUT
        kelvin = WHITE_MIN
    curve = preset("classic")["curve"]
    end = max(WHITE_MIN, min(KELVIN_MAX, kelvin))
    curve["kelvin"] = [[p, min(v, end)] for p, v in curve["kelvin"][:-1]] + [[1, end]]
    return {"curve": curve,
            "max_brightness": max(10, min(100, round(perceived_from_light(light)))),
            "warmth": max(0, min(100, adjustments.get("warmth", 0)))}
