"""Real-photo pigment extraction and face-aware portrait framing helper (Single Source of Truth).

Computes authentic in-gamut RGB hex pigments directly from downsampled real photograph pixels
(matching MindWeave v16's True Apple Music crystal refraction optics) and estimates upper-frame
portrait horizontal salience (`faceZone`: 'left' | 'center' | 'right') so Desktop & iPhone layouts
keep faces unobstructed.
"""

from __future__ import annotations

import colorsys
import math
from dataclasses import dataclass

from PIL import Image

_SAMPLE_SIZE = 48
_UPPER_PORTRAIT_ROWS = 30  # Upper ~62% of frame
_SALIENCE_NOISE_FLOOR = 0.035
_MIN_FOCAL_ENERGY = 2.0


@dataclass(frozen=True, slots=True)
class PhotoChromaProfile:
    """In-gamut real-photo pigments and focal composition hints derived from actual pixels."""

    real_warm: str
    real_cool: str
    real_light: str
    real_vivid: str
    palette: tuple[str, str, str]
    face_zone: str  # "left" | "center" | "right"
    desk_focus: str
    phone_focus: str

    def to_visual_token_dict(self) -> dict[str, str]:
        """Return scalar visualTokens compatible with `PersonRow.visual_tokens`."""
        return {
            "realWarm": self.real_warm,
            "realCool": self.real_cool,
            "realLight": self.real_light,
            "realVivid": self.real_vivid,
            "faceZone": self.face_zone,
            "deskFocus": self.desk_focus,
            "phoneFocus": self.phone_focus,
        }

    def to_card_meta_dict(self) -> dict[str, object]:
        """Return structured framing + palette metadata for photo `RecordRow.card_meta_enc`."""
        return {
            "palette": list(self.palette),
            "faceZone": self.face_zone,
            "deskFocus": self.desk_focus,
            "phoneFocus": self.phone_focus,
        }


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def _detect_focal_composition(
    raw: bytes, *, width: int = _SAMPLE_SIZE, height: int = _SAMPLE_SIZE
) -> tuple[str, str, str]:
    """Skin-tone-agnostic focal composition detector via Sobel edge energy & local contrast.

    Combines 3x3 multi-channel RGB + BT.709 luminance Sobel gradient magnitude with 5x5 local
    surround contrast across the upper-thirds portrait region so subjects of ALL skin tones
    (and non-skin focal subjects) are framed fairly while uniform warm backgrounds default to center.
    """
    n_px = width * height
    r_plane = [0.0] * n_px
    g_plane = [0.0] * n_px
    b_plane = [0.0] * n_px
    l_plane = [0.0] * n_px

    for idx in range(n_px):
        off = idx * 3
        rf = raw[off] / 255.0
        gf = raw[off + 1] / 255.0
        bf = raw[off + 2] / 255.0
        r_plane[idx] = rf
        g_plane[idx] = gf
        b_plane[idx] = bf
        l_plane[idx] = 0.2126 * rf + 0.7152 * gf + 0.0722 * bf

    def _sobel_sq(plane: list[float], x: int, y: int) -> float:
        row_prev = (y - 1) * width
        row_curr = y * width
        row_next = (y + 1) * width
        gx = (
            (-plane[row_prev + x - 1] + plane[row_prev + x + 1])
            + 2.0 * (-plane[row_curr + x - 1] + plane[row_curr + x + 1])
            + (-plane[row_next + x - 1] + plane[row_next + x + 1])
        )
        gy = (-plane[row_prev + x - 1] - 2.0 * plane[row_prev + x] - plane[row_prev + x + 1]) + (
            plane[row_next + x - 1] + 2.0 * plane[row_next + x] + plane[row_next + x + 1]
        )
        return gx * gx + gy * gy

    x_weighted_sum = 0.0
    total_energy = 0.0
    left_energy = 0.0
    center_energy = 0.0
    right_energy = 0.0

    upper_rows = min(_UPPER_PORTRAIT_ROWS, height - 1)
    for y in range(1, upper_rows):
        y_weight = 1.35 if 4 <= y <= 26 else 0.70
        y0 = max(0, y - 2)
        y1 = min(height - 1, y + 2)
        for x in range(1, width - 1):
            idx = y * width + x

            # 1. Multi-channel RGB + luminance Sobel gradient magnitude (hue & polarity invariant)
            rgb_grad = (
                math.sqrt(
                    (_sobel_sq(r_plane, x, y) + _sobel_sq(g_plane, x, y) + _sobel_sq(b_plane, x, y))
                    / 3.0
                )
                / 4.0
            )
            lum_grad = math.sqrt(_sobel_sq(l_plane, x, y)) / 4.0
            edge_energy = 0.65 * rgb_grad + 0.35 * lum_grad

            # 2. 5x5 local neighborhood contrast (captures subject silhouette & internal detail)
            x0 = max(0, x - 2)
            x1 = min(width - 1, x + 2)
            nbr_count = 0
            sum_r = 0.0
            sum_g = 0.0
            sum_b = 0.0
            sum_l = 0.0
            for ny in range(y0, y1 + 1):
                row_off = ny * width
                for nx in range(x0, x1 + 1):
                    nidx = row_off + nx
                    sum_r += r_plane[nidx]
                    sum_g += g_plane[nidx]
                    sum_b += b_plane[nidx]
                    sum_l += l_plane[nidx]
                    nbr_count += 1
            inv_n = 1.0 / nbr_count
            dr = r_plane[idx] - sum_r * inv_n
            dg = g_plane[idx] - sum_g * inv_n
            db = b_plane[idx] - sum_b * inv_n
            local_rgb_diff = math.sqrt((dr * dr + dg * dg + db * db) / 3.0)
            local_lum_diff = abs(l_plane[idx] - sum_l * inv_n)
            local_contrast = 0.60 * local_rgb_diff + 0.40 * local_lum_diff

            salience = 0.65 * edge_energy + 0.35 * local_contrast
            if salience <= _SALIENCE_NOISE_FLOOR:
                continue

            weight = (salience - _SALIENCE_NOISE_FLOOR) * y_weight
            x_norm = x / float(width - 1)
            x_weighted_sum += x_norm * weight
            total_energy += weight
            if x_norm < 0.38:
                left_energy += weight
            elif x_norm > 0.60:
                right_energy += weight
            else:
                center_energy += weight

    if total_energy >= _MIN_FOCAL_ENERGY:
        x_mean = x_weighted_sum / total_energy
        if (
            x_mean >= 0.57
            and right_energy > left_energy * 1.5
            and right_energy >= center_energy * 0.75
        ):
            return "right", "62% 20%", "62% 20%"
        if (
            x_mean <= 0.43
            and left_energy > right_energy * 1.5
            and left_energy >= center_energy * 0.75
        ):
            return "left", "38% 20%", "38% 20%"

    return "center", "50% 22%", "50% 22%"


def extract_photo_chroma_and_framing(img: Image.Image) -> PhotoChromaProfile:
    """Extract 100% real-photo pigments and focal composition framing from a decoded Pillow Image."""
    sample = img.convert("RGB").resize((_SAMPLE_SIZE, _SAMPLE_SIZE), Image.Resampling.BILINEAR)
    raw = sample.tobytes()

    best_warm: tuple[float, tuple[int, int, int]] = (-1.0, (224, 186, 134))
    best_cool: tuple[float, tuple[int, int, int]] = (-1.0, (132, 162, 154))
    best_light: tuple[float, tuple[int, int, int]] = (-1.0, (242, 232, 218))
    best_vivid: tuple[float, tuple[int, int, int]] = (-1.0, (206, 146, 114))

    r_sum = 0
    g_sum = 0
    b_sum = 0
    n_px = _SAMPLE_SIZE * _SAMPLE_SIZE

    for idx in range(n_px):
        off = idx * 3
        r = raw[off]
        g = raw[off + 1]
        b = raw[off + 2]
        r_sum += r
        g_sum += g
        b_sum += b

        h, l_val, s_val = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
        deg = h * 360.0

        # Warm real-photo pigment (amber / peach / ochre / terracotta / rose)
        if 0.22 <= l_val <= 0.84:
            warm_hue_bonus = 1.0 if (deg <= 68.0 or deg >= 325.0) else 0.15
            warm_score = (s_val * 1.4 + 0.2) * warm_hue_bonus * (1.0 - abs(l_val - 0.56))
            if warm_score > best_warm[0]:
                best_warm = (warm_score, (r, g, b))

        # Cool/calm real-photo pigment (foliage green / slate / dusk blue / teal)
        if 0.18 <= l_val <= 0.78:
            cool_hue_bonus = 1.0 if (72.0 <= deg <= 265.0) else 0.15
            cool_score = (s_val * 1.3 + 0.25) * cool_hue_bonus * (1.0 - abs(l_val - 0.46))
            if cool_score > best_cool[0]:
                best_cool = (cool_score, (r, g, b))

        # Luminous highlight pigment (soft ivory / morning sky / warm silk)
        if 0.58 <= l_val <= 0.94:
            light_score = l_val * 0.9 + (0.25 - abs(s_val - 0.25))
            if light_score > best_light[0]:
                best_light = (light_score, (r, g, b))

        # Vivid focal pigment (highest clean chroma in photo)
        if 0.24 <= l_val <= 0.76:
            vivid_score = s_val * 1.6 * (1.0 - abs(l_val - 0.50))
            if vivid_score > best_vivid[0]:
                best_vivid = (vivid_score, (r, g, b))

    avg_rgb = (r_sum // n_px, g_sum // n_px, b_sum // n_px)
    warm_rgb = best_warm[1] if best_warm[0] > 0 else avg_rgb
    cool_rgb = best_cool[1] if best_cool[0] > 0 else avg_rgb
    light_rgb = best_light[1] if best_light[0] > 0 else avg_rgb
    vivid_rgb = best_vivid[1] if best_vivid[0] > 0 else warm_rgb

    warm_hex = _rgb_to_hex(*warm_rgb)
    cool_hex = _rgb_to_hex(*cool_rgb)
    light_hex = _rgb_to_hex(*light_rgb)
    vivid_hex = _rgb_to_hex(*vivid_rgb)

    face_zone, desk_focus, phone_focus = _detect_focal_composition(raw)

    return PhotoChromaProfile(
        real_warm=warm_hex,
        real_cool=cool_hex,
        real_light=light_hex,
        real_vivid=vivid_hex,
        palette=(warm_hex, cool_hex, vivid_hex),
        face_zone=face_zone,
        desk_focus=desk_focus,
        phone_focus=phone_focus,
    )
