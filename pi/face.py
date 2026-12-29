"""Sense HAT 8x8 RGB LED matrix robot face controller."""

from __future__ import annotations

import colorsys
import logging
import random
import threading
import time
from typing import Sequence

log = logging.getLogger("bipbop.face")

RGB = tuple[int, int, int]

# Soft, kid-friendly colors
OFF: RGB = (0, 0, 0)
CYAN: RGB = (0, 175, 220)
BLUE: RGB = (40, 110, 235)
GREEN: RGB = (40, 210, 110)
PINK: RGB = (235, 70, 145)
RED: RGB = (225, 45, 55)
YELLOW: RGB = (240, 200, 35)
ORANGE: RGB = (240, 130, 30)
PURPLE: RGB = (160, 70, 230)
WHITE: RGB = (195, 205, 220)


def _blank() -> list[RGB]:
    return [OFF] * 64


def _set(grid: list[RGB], x: int, y: int, color: RGB) -> None:
    if 0 <= x < 8 and 0 <= y < 8:
        grid[y * 8 + x] = color


def _draw_pattern(rows: Sequence[str], palette: dict[str, RGB]) -> list[RGB]:
    grid = _blank()
    for y, row in enumerate(rows[:8]):
        for x, ch in enumerate(row[:8]):
            if ch in palette:
                _set(grid, x, y, palette[ch])
    return grid


class FaceController:
    """Animated 8x8 robot face running at 15 FPS in a background thread."""

    FPS = 15

    def __init__(self, rotation: int = 0) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._state = "sleeping"
        self._expression = "happy"
        self._expression_until = 0.0
        self._talk_envelope: list[float] = []
        self._talk_start = 0.0
        self._talk_fps = 15.0
        self._talk_after_expr: str | None = None
        self._ready_until = 0.0
        self._wake_start = 0.0
        self._wake_until = 0.0

        self._next_blink = time.monotonic() + random.uniform(2.5, 4.5)
        self._blink_until = 0.0
        self._glance_dir = 0
        self._next_glance = time.monotonic() + random.uniform(3.5, 6.0)
        self._glance_until = 0.0

        self._hat = None
        try:
            from sense_hat import SenseHat

            hat = SenseHat()
            hat.set_rotation(rotation)
            hat.low_light = True
            hat.clear()
            self._hat = hat
            log.info("Sense HAT initialized (rotation=%s, low_light=True)", rotation)
        except Exception as exc:
            log.warning("Sense HAT not available, running in headless mode: %s", exc)

        self._thread = threading.Thread(target=self._run, name="sense-face", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if self._hat is not None:
            try:
                self._hat.clear()
            except Exception:
                pass

    def set_sleeping(self) -> None:
        with self._lock:
            self._state = "sleeping"

    def set_booting(self) -> None:
        self.set_sleeping()

    def set_idle(self) -> None:
        with self._lock:
            self._state = "idle"
            self._talk_envelope = []

    def show_waking(self, duration: float = 2.0) -> None:
        with self._lock:
            now = time.monotonic()
            self._state = "waking"
            self._wake_start = now
            self._wake_until = now + max(0.8, duration)

    def show_ready(self, duration: float = 1.6) -> None:
        with self._lock:
            self._state = "ready"
            self._ready_until = time.monotonic() + duration

    def show_expression(self, name: str, duration: float = 4.0) -> None:
        valid = {"happy", "heart", "star", "surprised", "sleepy", "party"}
        expr = name if name in valid else "happy"
        with self._lock:
            if self._state != "talking":
                self._state = "expression"
                self._expression = expr
                self._expression_until = time.monotonic() + duration
            else:
                self._talk_after_expr = expr

    def start_talking(self, envelope: list[float], fps: float = 15.0, after_expression: str | None = None) -> None:
        with self._lock:
            self._state = "talking"
            self._talk_envelope = envelope
            self._talk_start = time.monotonic()
            self._talk_fps = max(1.0, fps)
            self._talk_after_expr = after_expression

    def stop_talking(self) -> None:
        with self._lock:
            after = self._talk_after_expr
            self._talk_after_expr = None
            self._talk_envelope = []
            if after:
                self._state = "expression"
                self._expression = after
                self._expression_until = time.monotonic() + 3.0
            elif self._state == "talking":
                self._state = "idle"

    def _run(self) -> None:
        frame_dt = 1.0 / self.FPS
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            frame = self._render(t0)
            if self._hat is not None:
                try:
                    self._hat.set_pixels(frame)
                except Exception as exc:
                    log.debug("Sense HAT render error: %s", exc)
            elapsed = time.monotonic() - t0
            sleep_s = frame_dt - elapsed
            if sleep_s > 0:
                self._stop_event.wait(sleep_s)

    def _render(self, now: float) -> list[RGB]:
        with self._lock:
            state = self._state
            expr = self._expression
            expr_until = self._expression_until
            ready_until = self._ready_until
            env = self._talk_envelope
            talk_start = self._talk_start
            talk_fps = self._talk_fps

            if state == "ready" and now >= ready_until:
                self._state = "idle"
                state = "idle"
            elif state == "waking" and now >= self._wake_until:
                self._state = "idle"
                state = "idle"
            elif state == "expression" and now >= expr_until:
                self._state = "idle"
                state = "idle"

        if state in ("sleeping", "booting"):
            return self._render_sleeping(now)
        if state == "waking":
            return self._render_waking(now, self._wake_start, self._wake_until)
        if state == "ready":
            return self._render_ready()
        if state == "talking":
            level = 0.0
            if env:
                idx = int((now - talk_start) * talk_fps)
                if 0 <= idx < len(env):
                    level = env[idx]
            return self._render_talking(now, level)
        if state == "expression":
            return self._render_expression(expr, now)
        return self._render_idle(now)

    def _render_sleeping(self, now: float) -> list[RGB]:
        grid = _blank()
        # Gentle breathing intensity (~2.5s cycle)
        breath = 0.65 + 0.35 * (0.5 + 0.5 * __import__("math").sin(now * 2.5))
        eye = (int(BLUE[0] * breath), int(BLUE[1] * breath), int(BLUE[2] * breath))
        mouth = (int(PURPLE[0] * breath), int(PURPLE[1] * breath), int(PURPLE[2] * breath))

        # Peaceful closed eyes
        for x in (1, 2, 5, 6):
            _set(grid, x, 3, eye)
        # Small breathing mouth
        if breath > 0.80:
            _set(grid, 3, 5, mouth)
            _set(grid, 4, 5, mouth)
            _set(grid, 3, 6, mouth)
            _set(grid, 4, 6, mouth)
        else:
            _set(grid, 3, 5, mouth)
            _set(grid, 4, 5, mouth)

        # Floating Z dots drifting up in top-right corner
        z_phase = int(now * 1.6) % 4
        if z_phase == 0:
            _set(grid, 5, 2, YELLOW)
        elif z_phase == 1:
            _set(grid, 6, 1, YELLOW)
            _set(grid, 5, 2, (120, 100, 20))
        elif z_phase == 2:
            _set(grid, 7, 0, WHITE)
            _set(grid, 6, 1, YELLOW)
        else:
            _set(grid, 7, 0, (120, 125, 140))
        return grid

    def _render_waking(self, now: float, start: float, end: float) -> list[RGB]:
        grid = _blank()
        elapsed = max(0.0, now - start)
        total = max(0.8, end - start)
        p = elapsed / total

        if p < 0.22:
            # Closed eyes beginning to stir
            for x in (1, 2, 5, 6):
                _set(grid, x, 3, CYAN)
            _set(grid, 3, 5, PURPLE)
            _set(grid, 4, 5, PURPLE)
        elif p < 0.48:
            # Half-open sleepy eyes
            for x in (1, 2, 5, 6):
                _set(grid, x, 2, BLUE)
                _set(grid, x, 3, CYAN)
            _set(grid, 3, 5, GREEN)
            _set(grid, 4, 5, GREEN)
        elif p < 0.75:
            # Wide-open bright eyes with white sparkle!
            for x in (1, 2, 5, 6):
                _set(grid, x, 1, CYAN)
                _set(grid, x, 2, CYAN)
                _set(grid, x, 3, CYAN)
            _set(grid, 1, 1, WHITE)
            _set(grid, 5, 1, WHITE)
            # Growing smile
            _set(grid, 2, 5, GREEN)
            _set(grid, 3, 6, GREEN)
            _set(grid, 4, 6, GREEN)
            _set(grid, 5, 5, GREEN)
        else:
            # Happy blink then cheerful smile
            if p < 0.85:
                for x in (1, 2, 5, 6):
                    _set(grid, x, 2, CYAN)
            else:
                for x in (1, 2, 5, 6):
                    _set(grid, x, 1, CYAN)
                    _set(grid, x, 2, CYAN)
                _set(grid, 1, 1, WHITE)
                _set(grid, 5, 1, WHITE)
            _set(grid, 1, 5, GREEN)
            _set(grid, 2, 5, GREEN)
            _set(grid, 3, 6, YELLOW)
            _set(grid, 4, 6, YELLOW)
            _set(grid, 5, 5, GREEN)
            _set(grid, 6, 5, GREEN)
        return grid

    def _render_booting(self, now: float) -> list[RGB]:
        ring = [
            (2, 1), (3, 1), (4, 1), (5, 1),
            (6, 2), (6, 3), (6, 4), (6, 5),
            (5, 6), (4, 6), (3, 6), (2, 6),
            (1, 5), (1, 4), (1, 3), (1, 2),
        ]
        grid = _blank()
        head = int(now * 10) % len(ring)
        for offset in range(6):
            idx = (head - offset) % len(ring)
            x, y = ring[idx]
            fade = 1.0 - offset / 6.0
            hue = (now * 0.25 + offset * 0.05) % 1.0
            r, g, b = colorsys.hsv_to_rgb(hue, 0.85, 0.85 * fade)
            _set(grid, x, y, (int(r * 255), int(g * 255), int(b * 255)))
        return grid

    def _render_ready(self) -> list[RGB]:
        return _draw_pattern(
            [
                "........",
                ".......G",
                "......GG",
                ".....GG.",
                "G...GG..",
                "GG.GG...",
                ".GGG....",
                "..G.....",
            ],
            {"G": GREEN},
        )

    def _render_idle(self, now: float) -> list[RGB]:
        if now >= self._next_blink:
            self._blink_until = now + 0.16
            self._next_blink = now + random.uniform(2.8, 5.2)
        if now >= self._next_glance:
            self._glance_dir = random.choice([-1, 0, 1])
            self._glance_until = now + 1.0
            self._next_glance = now + random.uniform(4.0, 7.0)
        if now >= self._glance_until:
            self._glance_dir = 0

        grid = _blank()
        blinking = now < self._blink_until
        gx = self._glance_dir

        if blinking:
            for x in (1, 2, 5, 6):
                _set(grid, x, 2, CYAN)
        else:
            for x in (1, 2, 5, 6):
                _set(grid, x, 1, CYAN)
                _set(grid, x, 2, CYAN)
            if gx == -1:
                _set(grid, 1, 2, WHITE)
                _set(grid, 5, 2, WHITE)
            elif gx == 1:
                _set(grid, 2, 2, WHITE)
                _set(grid, 6, 2, WHITE)

        # Soft green smile
        _set(grid, 2, 5, GREEN)
        _set(grid, 3, 6, GREEN)
        _set(grid, 4, 6, GREEN)
        _set(grid, 5, 5, GREEN)
        return grid

    def _render_talking(self, now: float, level: float) -> list[RGB]:
        grid = _blank()
        eye_color = CYAN
        # Subtle sparkle on eyes while talking
        for x in (1, 2, 5, 6):
            _set(grid, x, 1, eye_color)
            _set(grid, x, 2, eye_color)
        if int(now * 6) % 2 == 0:
            _set(grid, 1, 1, WHITE)
            _set(grid, 5, 1, WHITE)
        else:
            _set(grid, 2, 1, WHITE)
            _set(grid, 6, 1, WHITE)

        # 4 mouth openness levels driven by RMS amplitude
        if level < 0.12:
            # Closed line
            for x in (2, 3, 4, 5):
                _set(grid, x, 5, GREEN)
        elif level < 0.35:
            # Slightly open
            for x in (2, 3, 4, 5):
                _set(grid, x, 5, YELLOW)
            _set(grid, 3, 6, GREEN)
            _set(grid, 4, 6, GREEN)
        elif level < 0.65:
            # Medium open oval
            for x in (2, 3, 4, 5):
                _set(grid, x, 4, ORANGE)
                _set(grid, x, 6, ORANGE)
            _set(grid, 2, 5, ORANGE)
            _set(grid, 5, 5, ORANGE)
        else:
            # Wide joyful open mouth
            for x in (2, 3, 4, 5):
                _set(grid, x, 4, YELLOW)
                _set(grid, x, 7, YELLOW)
            for y in (5, 6):
                _set(grid, 1, y, ORANGE)
                _set(grid, 6, y, ORANGE)
            for x in (2, 3, 4, 5):
                _set(grid, x, 5, PINK)
                _set(grid, x, 6, RED)
        return grid

    def _render_expression(self, expr: str, now: float) -> list[RGB]:
        if expr == "happy":
            bounce = 0 if int(now * 4) % 2 == 0 else 1
            grid = _blank()
            # Smiling ^ ^ eyes
            _set(grid, 1, 2, CYAN)
            _set(grid, 2, 1, CYAN)
            _set(grid, 5, 1, CYAN)
            _set(grid, 6, 2, CYAN)
            # Rosy cheeks
            _set(grid, 0, 4, PINK)
            _set(grid, 7, 4, PINK)
            # Big happy smile
            for x in (1, 6):
                _set(grid, x, 4 + bounce if bounce == 0 else 5, GREEN)
            for x in (2, 5):
                _set(grid, x, 5 + bounce if bounce == 0 else 6, GREEN)
            for x in (3, 4):
                _set(grid, x, 6 + bounce if bounce == 0 else 6, YELLOW)
            return grid

        if expr == "heart":
            pulse = 0.72 + 0.28 * abs((now * 2.2) % 2.0 - 1.0)
            c = (int(RED[0] * pulse), int(RED[1] * pulse), int(RED[2] * pulse))
            p = (int(PINK[0] * pulse), int(PINK[1] * pulse), int(PINK[2] * pulse))
            return _draw_pattern(
                [
                    "........",
                    ".RR..RR.",
                    "RPRRRPPR",
                    "RRRRRRRR",
                    ".RRRRRR.",
                    "..RRRR..",
                    "...RR...",
                    "........",
                ],
                {"R": c, "P": p},
            )

        if expr == "star":
            bright = YELLOW if int(now * 5) % 2 == 0 else ORANGE
            alt = WHITE if int(now * 5) % 2 == 0 else YELLOW
            return _draw_pattern(
                [
                    ".Y....Y.",
                    "YAY..YAY",
                    ".Y....Y.",
                    "........",
                    ".G....G.",
                    "..GGGG..",
                    "...GG...",
                    "........",
                ],
                {"Y": bright, "A": alt, "G": GREEN},
            )

        if expr == "surprised":
            return _draw_pattern(
                [
                    ".CC..CC.",
                    "CWWCCWWC",
                    "CWWCCWWC",
                    ".CC..CC.",
                    "..YYYY..",
                    "..Y..Y..",
                    "..YYYY..",
                    "........",
                ],
                {"C": CYAN, "W": WHITE, "Y": YELLOW},
            )

        if expr == "sleepy":
            z_phase = int(now * 2) % 3
            grid = _draw_pattern(
                [
                    "........",
                    "........",
                    ".BB..BB.",
                    "........",
                    "...PP...",
                    "...PP...",
                    "........",
                    "........",
                ],
                {"B": BLUE, "P": PURPLE},
            )
            if z_phase >= 0:
                _set(grid, 6, 1, YELLOW)
            if z_phase >= 1:
                _set(grid, 7, 0, WHITE)
            return grid

        # party rainbow wave
        grid = _blank()
        for y in range(8):
            for x in range(8):
                hue = (x * 0.10 + y * 0.08 + now * 1.1) % 1.0
                r, g, b = colorsys.hsv_to_rgb(hue, 0.95, 0.9)
                _set(grid, x, y, (int(r * 255), int(g * 255), int(b * 255)))
        # Keep subtle eyes visible in party mode
        if int(now * 4) % 2 == 0:
            for pos in ((1, 2), (2, 2), (5, 2), (6, 2)):
                _set(grid, pos[0], pos[1], OFF)
        return grid
