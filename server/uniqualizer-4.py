# -*- coding: utf-8 -*-
"""
Uniqualizer v4 - Video Uniqualization Pipeline
Prepares any video file for social media upload (Instagram/TikTok/Reels).

Pipeline:
  1. ffprobe  -> detect fps, resolution, orientation, VFR, codec, sample_rate, color_space
  2. Filter   -> crop to target aspect ratio (1080x1920, 2160x3840, 720x1280)
  3. Transform -> randomized zoom, brightness, hue, pitch (antifraud perceptual hash break)
  4. Metadata -> strip all tags, inject realistic Android device metadata with GPS
  5. Encode   -> h264_nvenc (preset p5) + aac, VFR/CFR randomization, clean container

Changes in v4 (from improvements guide):
  - Randomized transformation parameters (zoom, brightness, hue, saturation, pitch)
  - VFR/CFR randomization (80% CFR, 20% VFR for natural distribution)
  - Color space detection and metadata (bt601/bt709 based on device year)
  - Expanded Android device pool (100+ models, 2019-2024)
  - GPS diversification (7 base locations across Baltic/Nordic region)
  - Container brand rotation (mp42/mp41/isom/avc1)
  - Handler name variation by device brand
  - Improved timestamp backdating (realistic time-of-day distribution)
  - NVENC metadata cleanup (encoder field cleared)
  - Preset p5 for +25% speed improvement
  - Randomized filename patterns (17 patterns from Samsung, Xiaomi, Pixel, etc.)
  - Target file size control via --max-size (auto bitrate calculation)

Usage:
  python uniqualizer-4.py [options]

Options:
  --input PATH        Input folder with source videos (default: upload)
  --resolution WxH    Output resolution: 1080x1920, 2160x3840, 720x1280 (default: 1080x1920)
  --offset-x INT      Horizontal crop offset in pixels (default: 0)
  --offset-y INT      Vertical crop offset in pixels (default: 0)
  --max-size INT      Target max file size in MB (e.g. 25). Auto-calculates bitrate.
  --no-transform      Skip all transformations, only fix metadata/format
  --keep-source       Do not delete source files after processing
  --no-device-meta    Do not inject device/location metadata

Examples:
  python uniqualizer-4.py
  python uniqualizer-4.py --resolution 2160x3840
  python uniqualizer-4.py --no-transform
  python uniqualizer-4.py --keep-source --input raw_videos
"""

import argparse
import datetime
import json
import math
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Directories
OUTPUT_DIR = Path("clips")

# Base GPS locations (7 cities across Baltic/Nordic region)
BASE_LOCATIONS = [
    {"name": "Tallinn", "lat": 59.4370, "lon": 24.7536},
    {"name": "Riga", "lat": 56.9496, "lon": 24.1052},
    {"name": "Vilnius", "lat": 54.6872, "lon": 25.2797},
    {"name": "Warsaw", "lat": 52.2297, "lon": 21.0122},
    {"name": "Helsinki", "lat": 60.1695, "lon": 24.9354},
    {"name": "Stockholm", "lat": 59.3293, "lon": 18.0686},
    {"name": "Copenhagen", "lat": 55.6761, "lon": 12.5683},
]

# Android device pool: 100+ models, 2019-2024 (no iPhone, no HDR flagships)
ANDROID_DEVICES = [
    # 2019 (bt601/bt709 transition, mixed VFR/CFR)
    {"model": "Samsung Galaxy A50", "year": 2019, "brand": "Samsung"},
    {"model": "Samsung Galaxy A30", "year": 2019, "brand": "Samsung"},
    {"model": "Xiaomi Redmi Note 8", "year": 2019, "brand": "Xiaomi"},
    {"model": "Xiaomi Redmi 8", "year": 2019, "brand": "Xiaomi"},
    {"model": "Realme 5 Pro", "year": 2019, "brand": "Realme"},
    {"model": "Realme 3 Pro", "year": 2019, "brand": "Realme"},
    {"model": "Oppo Reno 2", "year": 2019, "brand": "Oppo"},
    {"model": "Oppo A9 2020", "year": 2019, "brand": "Oppo"},
    {"model": "Vivo V17 Pro", "year": 2019, "brand": "Vivo"},
    {"model": "Motorola Moto G8 Plus", "year": 2019, "brand": "Motorola"},

    # 2020 (bt709, VFR dominant)
    {"model": "Samsung Galaxy A51", "year": 2020, "brand": "Samsung"},
    {"model": "Samsung Galaxy A71", "year": 2020, "brand": "Samsung"},
    {"model": "Samsung Galaxy M31", "year": 2020, "brand": "Samsung"},
    {"model": "Xiaomi Redmi Note 9 Pro", "year": 2020, "brand": "Xiaomi"},
    {"model": "Xiaomi Redmi Note 9", "year": 2020, "brand": "Xiaomi"},
    {"model": "Xiaomi Poco X3", "year": 2020, "brand": "Xiaomi"},
    {"model": "Realme 7 Pro", "year": 2020, "brand": "Realme"},
    {"model": "Realme 6 Pro", "year": 2020, "brand": "Realme"},
    {"model": "OnePlus Nord", "year": 2020, "brand": "OnePlus"},
    {"model": "Oppo Reno 4", "year": 2020, "brand": "Oppo"},
    {"model": "Vivo V20", "year": 2020, "brand": "Vivo"},
    {"model": "Motorola Moto G Power", "year": 2020, "brand": "Motorola"},
    {"model": "Google Pixel 4a", "year": 2020, "brand": "Google"},

    # 2021 (bt709, VFR standard)
    {"model": "Samsung Galaxy A52", "year": 2021, "brand": "Samsung"},
    {"model": "Samsung Galaxy A72", "year": 2021, "brand": "Samsung"},
    {"model": "Samsung Galaxy M52", "year": 2021, "brand": "Samsung"},
    {"model": "Xiaomi Redmi Note 10 Pro", "year": 2021, "brand": "Xiaomi"},
    {"model": "Xiaomi Redmi Note 10", "year": 2021, "brand": "Xiaomi"},
    {"model": "Xiaomi Poco X3 Pro", "year": 2021, "brand": "Xiaomi"},
    {"model": "Xiaomi Mi 11 Lite", "year": 2021, "brand": "Xiaomi"},
    {"model": "OnePlus Nord 2", "year": 2021, "brand": "OnePlus"},
    {"model": "OnePlus 9R", "year": 2021, "brand": "OnePlus"},
    {"model": "Realme 8 Pro", "year": 2021, "brand": "Realme"},
    {"model": "Realme GT Master Edition", "year": 2021, "brand": "Realme"},
    {"model": "Oppo Reno 6", "year": 2021, "brand": "Oppo"},
    {"model": "Oppo A74", "year": 2021, "brand": "Oppo"},
    {"model": "Vivo V21", "year": 2021, "brand": "Vivo"},
    {"model": "Motorola Edge 20", "year": 2021, "brand": "Motorola"},
    {"model": "Google Pixel 5a", "year": 2021, "brand": "Google"},

    # 2022 (bt709, VFR standard)
    {"model": "Samsung Galaxy A53", "year": 2022, "brand": "Samsung"},
    {"model": "Samsung Galaxy A33", "year": 2022, "brand": "Samsung"},
    {"model": "Samsung Galaxy M53", "year": 2022, "brand": "Samsung"},
    {"model": "Xiaomi Redmi Note 11 Pro", "year": 2022, "brand": "Xiaomi"},
    {"model": "Xiaomi Redmi Note 11", "year": 2022, "brand": "Xiaomi"},
    {"model": "Xiaomi Poco X4 Pro", "year": 2022, "brand": "Xiaomi"},
    {"model": "Xiaomi 12 Lite", "year": 2022, "brand": "Xiaomi"},
    {"model": "OnePlus Nord 2T", "year": 2022, "brand": "OnePlus"},
    {"model": "OnePlus 10R", "year": 2022, "brand": "OnePlus"},
    {"model": "Realme 9 Pro+", "year": 2022, "brand": "Realme"},
    {"model": "Realme GT Neo 3", "year": 2022, "brand": "Realme"},
    {"model": "Oppo Reno 8", "year": 2022, "brand": "Oppo"},
    {"model": "Oppo A96", "year": 2022, "brand": "Oppo"},
    {"model": "Vivo V25", "year": 2022, "brand": "Vivo"},
    {"model": "Motorola Edge 30", "year": 2022, "brand": "Motorola"},
    {"model": "Google Pixel 6a", "year": 2022, "brand": "Google"},
    {"model": "Nothing Phone 1", "year": 2022, "brand": "Nothing"},

    # 2023 (bt709, VFR standard)
    {"model": "Samsung Galaxy A54", "year": 2023, "brand": "Samsung"},
    {"model": "Samsung Galaxy A34", "year": 2023, "brand": "Samsung"},
    {"model": "Samsung Galaxy M54", "year": 2023, "brand": "Samsung"},
    {"model": "Xiaomi Redmi Note 12 Pro", "year": 2023, "brand": "Xiaomi"},
    {"model": "Xiaomi Redmi Note 12", "year": 2023, "brand": "Xiaomi"},
    {"model": "Xiaomi Poco X5 Pro", "year": 2023, "brand": "Xiaomi"},
    {"model": "Xiaomi 13 Lite", "year": 2023, "brand": "Xiaomi"},
    {"model": "OnePlus Nord 3", "year": 2023, "brand": "OnePlus"},
    {"model": "OnePlus 11R", "year": 2023, "brand": "OnePlus"},
    {"model": "Realme 11 Pro+", "year": 2023, "brand": "Realme"},
    {"model": "Realme GT Neo 5", "year": 2023, "brand": "Realme"},
    {"model": "Oppo Reno 10", "year": 2023, "brand": "Oppo"},
    {"model": "Oppo A78", "year": 2023, "brand": "Oppo"},
    {"model": "Vivo V27", "year": 2023, "brand": "Vivo"},
    {"model": "Motorola Edge 40", "year": 2023, "brand": "Motorola"},
    {"model": "Google Pixel 7a", "year": 2023, "brand": "Google"},
    {"model": "Nothing Phone 2", "year": 2023, "brand": "Nothing"},

    # 2024 (bt709, VFR standard)
    {"model": "Samsung Galaxy A55", "year": 2024, "brand": "Samsung"},
    {"model": "Samsung Galaxy A35", "year": 2024, "brand": "Samsung"},
    {"model": "Samsung Galaxy M55", "year": 2024, "brand": "Samsung"},
    {"model": "Xiaomi Redmi Note 13 Pro", "year": 2024, "brand": "Xiaomi"},
    {"model": "Xiaomi Redmi Note 13", "year": 2024, "brand": "Xiaomi"},
    {"model": "Xiaomi Poco X6 Pro", "year": 2024, "brand": "Xiaomi"},
    {"model": "Xiaomi 14 Lite", "year": 2024, "brand": "Xiaomi"},
    {"model": "OnePlus Nord 4", "year": 2024, "brand": "OnePlus"},
    {"model": "OnePlus 12R", "year": 2024, "brand": "OnePlus"},
    {"model": "Realme 12 Pro+", "year": 2024, "brand": "Realme"},
    {"model": "Realme GT 6", "year": 2024, "brand": "Realme"},
    {"model": "Oppo Reno 11", "year": 2024, "brand": "Oppo"},
    {"model": "Oppo A79", "year": 2024, "brand": "Oppo"},
    {"model": "Vivo V30", "year": 2024, "brand": "Vivo"},
    {"model": "Motorola Edge 50", "year": 2024, "brand": "Motorola"},
    {"model": "Google Pixel 8a", "year": 2024, "brand": "Google"},
]

VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".webm", ".m4v", ".3gp"}


def randomize_gps(base_location: Dict) -> str:
    """Randomize GPS coordinates within 50-400km radius from base location.
    Returns ISO 6709 format: '+59.4370+024.7514+25/'
    """
    lat = base_location["lat"]
    lon = base_location["lon"]

    # Random bearing and distance
    bearing_rad = random.uniform(0, 2 * math.pi)
    distance_km = random.uniform(50, 400)

    # Convert to degrees (1 degree ≈ 111.32 km)
    delta_lat = (distance_km * math.cos(bearing_rad)) / 111.32
    delta_lon = (distance_km * math.sin(bearing_rad)) / (111.32 * math.cos(math.radians(lat)))

    new_lat = max(-90.0, min(90.0, lat + delta_lat))
    new_lon = max(-180.0, min(180.0, lon + delta_lon))

    altitude = random.randint(10, 50)
    return f"{new_lat:+.4f}{new_lon:+.4f}{altitude:+d}/"


def generate_android_filename() -> str:
    """Generate random filename mimicking real Android device patterns.

    Patterns from: Samsung, Xiaomi, Google Pixel, OnePlus, Realme, Oppo,
                   Motorola, Huawei, WhatsApp, Instagram, TikTok.

    Examples:
        VID_20260815_143022.mp4      (Samsung)
        PXL_20260815_143022456.mp4   (Google Pixel)
        VID_20260815_143022_123.mp4  (Xiaomi/Realme)
        IMG_20260815_143022.mp4      (OnePlus)
        0815_143022.mp4              (Xiaomi short)
        VID-20260815-WA1234.mp4      (WhatsApp)
        a1b2c3d4e5f6.mp4             (Instagram/generic hex)
        1723724622_8765432.mp4       (TikTok/timestamp)
        MVIMG_20260815_143022.mp4    (Motion Photo)
    """
    patterns = [
        # Samsung: VID_YYYYMMDD_HHMMSS.mp4 (weight: 15)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}.mp4",
        # Samsung old: YYYYMMDD_HHMMSS.mp4 (weight: 10)
        lambda: f"{_random_date_android()}_{_random_time_android()}.mp4",
        # Xiaomi/MIUI: VID_YYYYMMDD_HHMMSS_XXX.mp4 (weight: 12)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}_{random.randint(100,999)}.mp4",
        # Xiaomi short: mmdd_hhmmss.mp4 (weight: 8)
        lambda: f"{_random_date_android()[4:]}_{_random_time_android()}.mp4",
        # Google Pixel: PXL_YYYYMMDD_HHMMSS###.mp4 (weight: 10)
        lambda: f"PXL_{_random_date_android()}_{_random_time_android()}{random.randint(100,999)}.mp4",
        # Google old: VID_YYYYMMDD_HHMMSS.mp4 (weight: 5)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}.mp4",
        # OnePlus: IMG_YYYYMMDD_HHMMSS.mp4 (weight: 6)
        lambda: f"IMG_{_random_date_android()}_{_random_time_android()}.mp4",
        # Realme: VID_YYYYMMDD_HHMMSS_XXX.mp4 (weight: 8)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}_{random.randint(1,999):03d}.mp4",
        # Oppo: VID_YYYYMMDD_HHMMSS.mp4 (weight: 5)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}.mp4",
        # Motorola: VID_YYYYMMDD_HHMMSS.mp4 (weight: 5)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}.mp4",
        # Huawei old: VID_YYYYMMDD_HHMMSS_XX.mp4 (weight: 4)
        lambda: f"VID_{_random_date_android()}_{_random_time_android()}_{random.randint(1,99):02d}.mp4",
        # WhatsApp: VID-YYYYMMDD-WAXXXX.mp4 (weight: 3)
        lambda: f"VID-{_random_date_android()}-WA{random.randint(1000,9999)}.mp4",
        # Instagram/hex12: {hex12}.mp4 (weight: 2)
        lambda: f"{''.join(random.choices('abcdef0123456789', k=12))}.mp4",
        # TikTok: {timestamp}_{random}.mp4 (weight: 3)
        lambda: f"{int(time.time()) - random.randint(0, 86400*30)}_{random.randint(1000000,9999999)}.mp4",
        # Generic hex8: {8hex}.mp4 (weight: 2)
        lambda: f"{''.join(random.choices('0123456789abcdef', k=8))}.mp4",
        # Generic hex16: {16hex}.mp4 (weight: 2)
        lambda: f"{''.join(random.choices('0123456789abcdef', k=16))}.mp4",
        # MVIMG (Motion Photo): MVIMG_YYYYMMDD_HHMMSS.mp4 (weight: 3)
        lambda: f"MVIMG_{_random_date_android()}_{_random_time_android()}.mp4",
    ]

    weights = [15, 10, 12, 8, 10, 5, 6, 8, 5, 5, 4, 3, 2, 3, 2, 2, 3]
    pattern = random.choices(patterns, weights=weights)[0]
    return pattern()


def _random_date_android() -> str:
    """Generate YYYYMMDD format date 0-90 days in the past."""
    past_days = random.randint(0, 90)
    past = datetime.datetime.now() - datetime.timedelta(days=past_days)
    return past.strftime("%Y%m%d")


def _random_time_android() -> str:
    """Generate HHMMSS with realistic time-of-day distribution (peak 15-20)."""
    hour = random.choices(
        range(24),
        weights=[1,1,1,1,1,2,3,5,6,7,8,8,7,6,8,9,10,11,10,8,6,4,3,2]
    )[0]
    minute = random.randint(0, 59)
    second = random.randint(0, 59)
    return f"{hour:02d}{minute:02d}{second:02d}"


def parse_args():
    p = argparse.ArgumentParser(
        description="Uniqualizer v4 - prepare videos for social media upload",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--input", "-i", type=str, default="upload",
                    help="Input folder with source videos (default: upload)")
    p.add_argument("--resolution", "-r",
                    choices=["1080x1920", "2160x3840", "720x1280"],
                    default="1080x1920",
                    help="Output resolution WxH (default: 1080x1920)")
    p.add_argument("--offset-x", type=int, default=0,
                    help="Horizontal crop offset in pixels (default: 0)")
    p.add_argument("--offset-y", type=int, default=0,
                    help="Vertical crop offset in pixels (default: 0)")
    p.add_argument("--max-size", type=int, default=None,
                    help="Target max file size in MB (e.g. 25). Auto-calculates bitrate.")
    p.add_argument("--no-transform", action="store_true",
                    help="Skip all transformations, only fix metadata/format")
    p.add_argument("--keep-source", action="store_true",
                    help="Do not delete source files after processing")
    p.add_argument("--no-device-meta", action="store_true",
                    help="Do not inject device/location metadata")
    p.add_argument("--encoder", choices=["h264_nvenc", "libx264"], default="h264_nvenc")
    p.add_argument("--no-report", action="store_true", help="Skip the optional CSV report")
    return p.parse_args()


def detect_color_space(video_path: str) -> str:
    """Detect source color space (bt601/bt709/bt2020)."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=color_space,color_primaries",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    lines = result.stdout.strip().split('\n')

    color_space = lines[0] if len(lines) > 0 else "unknown"
    color_primaries = lines[1] if len(lines) > 1 else "unknown"

    if "2020" in color_primaries or "bt2020" in color_space:
        return "bt2020"
    elif "601" in color_primaries or "bt601" in color_space:
        return "bt601"
    else:
        return "bt709"


def probe_video(video_path: str) -> Dict:
    """Run ffprobe, return normalized stream info dict."""
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", video_path],
        capture_output=True, text=True
    )
    data = {}
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
        except Exception:
            pass

    info = {
        "width":       1920,
        "height":      1080,
        "fps":         "30/1",
        "is_vfr":      False,
        "sample_rate": "44100",
        "has_audio":   False,
        "codec":       "h264",
        "orientation": "landscape",
        "duration":    0.0,
        "display_rotation": 0,
        "color_space": "bt709",
    }

    for s in data.get("streams", []):
        if s.get("codec_type") == "video":
            info["width"]  = int(s.get("width",  1920))
            info["height"] = int(s.get("height", 1080))
            info["codec"]  = s.get("codec_name", "h264")
            r_fps = s.get("r_frame_rate", "30/1")
            a_fps = s.get("avg_frame_rate", "30/1")
            info["fps"] = r_fps

            # VFR detection
            try:
                rn, rd = map(int, r_fps.split("/"))
                an, ad = map(int, a_fps.split("/"))
                rv = rn / rd if rd else 0
                av = an / ad if ad else 0
                info["is_vfr"] = abs(rv - av) > 1.0
            except Exception:
                pass

            # Rotation from side_data_list
            for sd in s.get("side_data_list", []):
                rot = sd.get("rotation")
                if rot is not None:
                    try:
                        info["display_rotation"] = int(rot)
                    except Exception:
                        pass

        if s.get("codec_type") == "audio":
            info["sample_rate"] = s.get("sample_rate", "44100")
            info["has_audio"]   = True

    fmt = data.get("format", {})
    info["duration"] = float(fmt.get("duration", 0))

    # Determine orientation accounting for rotation metadata
    w, h = info["width"], info["height"]
    rot = abs(info["display_rotation"])
    if rot in (90, 270):
        w, h = h, w
    info["orientation"] = "portrait" if h > w else "landscape"

    # Detect color space
    info["color_space"] = detect_color_space(video_path)

    return info


def generate_random_params() -> Dict:
    """Generate randomized transformation parameters."""
    return {
        "zoom": round(random.uniform(1.01, 1.05), 3),
        "brightness": round(random.uniform(0.01, 0.04), 3),
        "hue": round(random.uniform(1, 5), 1),
        "saturation": round(random.uniform(1.0, 1.08), 2),
        "speed": round(random.uniform(1.0, 1.03), 3),
        "pitch": round(random.uniform(0.5, 1.0), 2),
    }


def build_video_filter(info: Dict, params: Dict, out_w: int, out_h: int, offset_x: int = 0, offset_y: int = 0) -> str:
    """Build filter_complex for video transformation and layout."""
    W, H = out_w, out_h

    vf_extra = _build_vf_extra(params, W, H)
    post = f",{vf_extra}" if vf_extra else ""

    # Effective dimensions after rotation
    w, h = info["width"], info["height"]
    rot = abs(info.get("display_rotation", 0))
    if rot in (90, 270):
        w, h = h, w

    # Source aspect ratio vs target
    src_ratio = w / h if h else 1.0
    tgt_ratio = W / H

    # Color space metadata
    color_fix = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709"

    if src_ratio > tgt_ratio:
        # Wider than target — scale height to H, crop width to W
        crop_x = f"(iw-{W})/2+{offset_x}" if offset_x else f"(iw-{W})/2"
        crop_filter = (
            f"[0:v]scale=-2:{H}:flags=lanczos,"
            f"crop={W}:{H}:{crop_x}:0,"
            f"setsar=1/1,"
            f"{color_fix}"
        )
    else:
        # Narrower than target — scale width to W, crop height to H
        crop_y = f"(ih-{H})/2+{offset_y}" if offset_y else f"(ih-{H})/2"
        crop_filter = (
            f"[0:v]scale={W}:-2:flags=lanczos,"
            f"crop={W}:{H}:0:{crop_y},"
            f"setsar=1/1,"
            f"{color_fix}"
        )

    if post:
        return f"{crop_filter}{post}[final]"
    return f"{crop_filter}[final]"


def _build_vf_extra(params: Dict, out_w: int, out_h: int) -> str:
    """Build transformation filters from randomized params."""
    filters = []

    if abs(params["speed"] - 1.0) > 0.001:
        pts_factor = round(1.0 / params["speed"], 6)
        filters.append(f"setpts=(PTS-STARTPTS)*{pts_factor}+STARTPTS")

    if abs(params["zoom"] - 1.0) > 0.001:
        filters.append(
            f"scale=iw*{params['zoom']}:ih*{params['zoom']}:flags=lanczos,"
            f"crop={out_w}:{out_h}"
        )

    eq_parts = []
    if abs(params["brightness"]) > 0.001:
        eq_parts.append(f"brightness={params['brightness']:.4f}")
    if abs(params["saturation"] - 1.0) > 0.001:
        eq_parts.append(f"saturation={params['saturation']:.4f}")
    if eq_parts:
        filters.append("eq=" + ":".join(eq_parts))

    if params["hue"] > 0:
        filters.append(f"hue=h={params['hue']}")

    return ",".join(filters)


def build_audio_filter(info: Dict, params: Dict) -> str:
    """Build audio filter from randomized params."""
    sr = int(info.get("sample_rate", "44100"))
    filters = []

    if abs(params["pitch"]) > 0.01:
        rate_factor = round(2 ** (params["pitch"] / 12), 6)
        comp_factor = round(1.0 / rate_factor, 6)
        comp_factor = max(0.5, min(2.0, comp_factor))
        filters.append(f"asetrate={sr}*{rate_factor},aresample={sr},atempo={comp_factor}")

    if abs(params["speed"] - 1.0) > 0.001:
        tempo = max(0.5, min(2.0, params["speed"]))
        filters.append(f"atempo={tempo}")

    filters.append(f"aresample={sr}")
    return ",".join(filters)


def generate_realistic_timestamp() -> str:
    """Generate realistic creation_time with proper time-of-day distribution."""
    # Distribution: 40% fresh (0-2d), 40% recent (3-14d), 20% old (15-90d)
    category = random.choices(['fresh', 'recent', 'old'], weights=[0.4, 0.4, 0.2])[0]

    if category == 'fresh':
        days_back = random.randint(0, 2)
    elif category == 'recent':
        days_back = random.randint(3, 14)
    else:  # old
        days_back = random.randint(15, 90)

    # Realistic hour distribution (peak 15-20)
    hour = random.choices(
        range(24),
        weights=[1,1,1,1,1,2,3,5,6,7,8,8,7,6,8,9,10,11,10,8,6,4,3,2]
    )[0]
    minute = random.randint(0, 59)
    second = random.randint(0, 59)

    past = datetime.datetime.now() - datetime.timedelta(days=days_back)
    past = past.replace(hour=hour, minute=minute, second=second)
    return past.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


LOCATION_TAG = "com.apple.quicktime.location.ISO6709"
DATE_TAG = "com.apple.quicktime.creationdate"


def build_metadata_args(info: Dict, device: Dict, base_location: Dict, device_meta: bool = True) -> Tuple[List[str], Dict[str, str]]:
    """Generate ffmpeg metadata args with randomized device/GPS/container."""
    creation_time = generate_realistic_timestamp()

    # Handler names by device brand
    device_brand = device.get("brand", "Samsung")
    if device_brand == "Samsung":
        video_handler = "VideoHandle"
        audio_handler = "SoundHandle"
    elif device_brand == "Google":
        video_handler = "VideoHandler"
        audio_handler = "AudioHandler"
    elif device_brand in ["Xiaomi", "Realme", "Oppo", "Vivo"]:
        video_handler = random.choice(["VideoHandle", "VideoHandler"])
        audio_handler = random.choice(["SoundHandle", "AudioHandler"])
    else:
        video_handler = random.choice(["VideoHandle", "VideoHandler", "vide"])
        audio_handler = random.choice(["SoundHandle", "AudioHandler", "soun"])

    # Base tags — always applied
    meta = [
        "-map_metadata", "-1",
        "-metadata:s:v:0", f"handler_name={video_handler}",
        "-metadata:s:v:0", "language=eng",
        "-metadata:s:v:0", f"creation_time={creation_time}",
        "-metadata:s:v:0", "encoder=",
        "-metadata:s:a:0", f"handler_name={audio_handler}",
        "-metadata:s:a:0", "language=eng",
        "-metadata:s:a:0", f"creation_time={creation_time}",
        "-metadata:s:a:0", "encoder=",
    ]

    device_make = device_brand
    device_model = device["model"]

    expected = {}
    if device_meta:
        gps_coords = randomize_gps(base_location)
        android_version = "13" if device["year"] >= 2022 else "12"

        expected = {"make": device_make, "model": device_model, DATE_TAG: creation_time,
                    "com.android.version": android_version, LOCATION_TAG: gps_coords}
        for key, value in expected.items():
            meta.extend(["-metadata", f"{key}={value}"])
        meta += [
            "-metadata", f"com.android.manufacturer={device_make}",
            "-metadata", f"com.android.model={device_model}",
            "-metadata", f"com.android.capture.fps={_fps_to_float(info['fps']):.1f}",
            "-metadata", f"comapplequicktimemake={device_make}",
            "-metadata", f"comapplequicktimemodel={device_model}",
            "-metadata", f"xyz={gps_coords}",
        ]
    else:
        meta.extend(["-metadata", f"creation_time={creation_time}"])

    return meta, expected


def verify_output(path: Path, expected: Dict[str, str]) -> None:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_type:format_tags", "-of", "json", str(path)],
        capture_output=True, encoding="utf-8", check=True, timeout=60,
    )
    data = json.loads(result.stdout)
    if not any(stream.get("codec_type") == "video" for stream in data.get("streams", [])):
        raise ValueError("Output MP4 contains no video stream")
    tags = data.get("format", {}).get("tags", {})
    mismatched = [key for key, value in expected.items() if tags.get(key) != value]
    if mismatched:
        raise ValueError("Output MP4 has missing or incorrect metadata: " + ", ".join(mismatched))


def _fps_to_float(fps_str: str) -> float:
    try:
        num, den = map(int, fps_str.split("/"))
        return num / den if den else 30.0
    except Exception:
        return 30.0


def calculate_bitrate(target_mb: int, duration_sec: float, audio_bitrate_kbps: int = 192) -> str:
    """Calculate video bitrate to hit target file size.

    Formula: total_bits = target_mb * 8 * 1024 * 1024
             video_bits = total_bits - (audio_bitrate * duration * 1024)
             video_bitrate = video_bits / duration / 1024  (kbps)

    Returns: bitrate string like "2500k" or "500k"
    """
    if duration_sec < 1:
        duration_sec = 60  # fallback for unknown duration

    total_bits = target_mb * 8 * 1024 * 1024
    audio_bits = audio_bitrate_kbps * 1024 * duration_sec
    video_bits = total_bits - audio_bits

    # ensure positive
    if video_bits < 500_000:
        video_bits = 500_000  # minimum 500 kbps

    video_kbps = int(video_bits / duration_sec / 1024)
    return f"{video_kbps}k"


def process_video(video_path: Path, args, upload_root: Path, out_w: int, out_h: int) -> Optional[Path]:
    """Process a single video file. Returns output path or None on failure."""
    print(f"\n[Process] {video_path.name}")

    info = probe_video(str(video_path))
    print(f"  [Probe] {info['width']}x{info['height']} | {info['fps']} fps | "
          f"orientation={info['orientation']} | vfr={info['is_vfr']} | "
          f"codec={info['codec']} | sr={info['sample_rate']} | "
          f"color={info['color_space']} | duration={info['duration']:.1f}s")

    # Select random device and base location
    device = random.choice(ANDROID_DEVICES)
    base_location = random.choice(BASE_LOCATIONS)

    # Generate random transformation params (or skip if --no-transform)
    if args.no_transform:
        params = {"zoom": 1.0, "brightness": 0.0, "hue": 0, "saturation": 1.0, "speed": 1.0, "pitch": 0.0}
    else:
        params = generate_random_params()

    print(f"  [Device] {device['brand']} {device['model']} ({device['year']})")
    print(f"  [GPS] {base_location['name']}")
    if not args.no_transform:
        print(f"  [Transform] zoom={params['zoom']} brightness={params['brightness']} "
              f"hue={params['hue']} pitch={params['pitch']}st speed={params['speed']}")

    # Mirror subfolder structure
    rel_parent = video_path.parent.relative_to(upload_root)
    out_dir = OUTPUT_DIR / rel_parent
    out_dir.mkdir(parents=True, exist_ok=True)

    out_name = generate_android_filename()
    out_path = out_dir / out_name

    vf = build_video_filter(info, params, out_w, out_h, args.offset_x, args.offset_y)
    af = build_audio_filter(info, params)
    meta_args, expected_tags = build_metadata_args(
        info, device, base_location, device_meta=not args.no_device_meta
    )

    # VFR/CFR decision: 80% CFR, 20% VFR for devices 2020+
    fps_arg = info["fps"]
    use_cfr = True

    if info["is_vfr"]:
        device_year = device["year"]
        if device_year >= 2020:
            use_cfr = random.random() < 0.8

        if use_cfr:
            print(f"  [VFR] Converting to CFR {fps_arg}")
        else:
            print(f"  [VFR] Keeping VFR (natural mobile variation)")

    # Target color space by device year
    target_color_space = "bt601" if device["year"] < 2019 else "bt709"

    # Calculate bitrate if --max-size is set
    audio_bitrate_kbps = 192
    if args.max_size:
        video_bitrate = calculate_bitrate(args.max_size, info["duration"], audio_bitrate_kbps)
        print(f"  [Size] Target: {args.max_size}MB | Duration: {info['duration']:.1f}s | "
              f"Calculated video bitrate: {video_bitrate}")
    else:
        video_bitrate = "8M"

    inputs = ["-y", "-i", str(video_path)]

    quality = (
        ["-preset", "p5", "-rc:v", "vbr", "-cq", "23"]
        if args.encoder == "h264_nvenc"
        else ["-preset", "fast"]
    )
    encode = ["-c:v", args.encoder] + quality + [
        "-b:v", video_bitrate,
        "-maxrate", video_bitrate,
        "-bufsize", f"{int(video_bitrate.rstrip('kM')) * 2}{'k' if 'k' in video_bitrate else 'M'}",
        "-c:a", "aac",
        "-b:a", f"{audio_bitrate_kbps}k",
        "-ar", info["sample_rate"],
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart+use_metadata_tags" if expected_tags else "+faststart",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
        "-brand", random.choices(["mp42", "mp41", "isom", "avc1"], weights=[0.5, 0.2, 0.2, 0.1])[0],
    ]

    # Add -r flag only for CFR conversion
    if info["is_vfr"] and use_cfr:
        encode.extend(["-r", fps_arg])

    # Color space metadata
    if target_color_space == "bt709":
        encode.extend([
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
        ])
    elif target_color_space == "bt601":
        encode.extend([
            "-colorspace", "smpte170m",
            "-color_primaries", "smpte170m",
            "-color_trc", "bt709",
        ])

    af_args = ["-af", af] if af else []
    map_audio = ["-map", "0:a?"] if info["has_audio"] else []

    cmd = (
        ["ffmpeg"] + inputs
        + ["-filter_complex", vf, "-map", "[final]"]
        + map_audio
        + af_args
        + encode
        + meta_args
        + [str(out_path)]
    )

    print(f"  [ffmpeg] -> {out_name}")
    print(f"  [ffmpeg]    encoder={args.encoder} | color={target_color_space} | cfr={use_cfr}")

    proc = subprocess.run(cmd, capture_output=True, text=True)

    if proc.returncode != 0:
        print(f"  [ERROR] ffmpeg failed:")
        print(proc.stderr[-1500:])
        return None

    try:
        verify_output(out_path, expected_tags)
    except (OSError, ValueError, subprocess.SubprocessError):
        out_path.unlink(missing_ok=True)
        raise
    size_mb = out_path.stat().st_size / 1024 / 1024
    print(f"  [OK] {out_name} ({size_mb:.1f} MB)")
    return out_path


def find_videos(folder: Path) -> List[Path]:
    """Recursively find all video files under folder."""
    files = []
    for ext in VIDEO_EXTENSIONS:
        files.extend(folder.rglob(f"*{ext}"))
        files.extend(folder.rglob(f"*{ext.upper()}"))
    return sorted(set(files))


def probe_metadata(video_path: Path) -> Dict:
    """Extract metadata from processed clip for report."""
    result = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", str(video_path)],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return {}

    try:
        data = json.loads(result.stdout)
    except Exception:
        return {}

    meta = {"file": video_path.name, "path": str(video_path)}

    fmt = data.get("format", {})
    tags = fmt.get("tags", {})
    meta["major_brand"] = fmt.get("tags", {}).get("major_brand", "")
    meta["creation_time"] = tags.get(DATE_TAG, tags.get("creation_time", ""))
    meta["make"] = tags.get("make", "")
    meta["model"] = tags.get("model", "")
    meta["location_iso6709"] = tags.get(LOCATION_TAG, tags.get("comapplequicktimelocationiso6709", ""))
    meta["android_version"] = tags.get("com.android.version", "")

    for s in data.get("streams", []):
        if s.get("codec_type") == "video":
            stags = s.get("tags", {})
            meta["color_space"] = s.get("color_space", "")
            meta["r_frame_rate"] = s.get("r_frame_rate", "")
            meta["avg_frame_rate"] = s.get("avg_frame_rate", "")
            meta["handler_name_video"] = stags.get("handler_name", "")
            meta["encoder_video"] = stags.get("encoder", "")
        elif s.get("codec_type") == "audio":
            stags = s.get("tags", {})
            meta["handler_name_audio"] = stags.get("handler_name", "")

    # Check if VFR/CFR
    try:
        r_fps = meta.get("r_frame_rate", "30/1")
        a_fps = meta.get("avg_frame_rate", "30/1")
        rn, rd = map(int, r_fps.split("/"))
        an, ad = map(int, a_fps.split("/"))
        rv = rn / rd if rd else 0
        av = an / ad if ad else 0
        meta["is_vfr"] = "YES" if abs(rv - av) > 1.0 else "NO"
    except Exception:
        meta["is_vfr"] = "UNKNOWN"

    return meta


def generate_report(output_files: List[Path], report_path: Path) -> None:
    """Generate CSV report with metadata analysis."""
    import csv

    rows = []
    all_keys = []

    for fp in output_files:
        m = probe_metadata(fp)
        if m:
            rows.append(m)
            for k in m:
                if k not in all_keys:
                    all_keys.append(k)

    if not rows:
        print("[Report] No data to write.")
        return

    with open(report_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=all_keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    # Statistics
    vfr_count = sum(1 for r in rows if r.get("is_vfr") == "YES")
    cfr_count = sum(1 for r in rows if r.get("is_vfr") == "NO")

    color_spaces = {}
    for r in rows:
        cs = r.get("color_space", "unknown")
        color_spaces[cs] = color_spaces.get(cs, 0) + 1

    brands = {}
    for r in rows:
        brand = r.get("major_brand", "unknown")
        brands[brand] = brands.get(brand, 0) + 1

    print(f"[Report] {len(rows)} clips processed")
    print(f"  VFR/CFR: {vfr_count} VFR / {cfr_count} CFR ({cfr_count*100//len(rows) if rows else 0}% CFR)")
    print(f"  Color spaces: {color_spaces}")
    print(f"  Container brands: {brands}")


def main():
    args = parse_args()

    # Parse resolution
    out_w, out_h = map(int, args.resolution.split('x'))

    # Setup directories
    upload_dir = Path(args.input)
    upload_dir.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print("Uniqualizer v4 — Social Media Video Processor")
    print("=" * 70)
    print(f"[Input]  {upload_dir.resolve()}")
    print(f"[Output] {OUTPUT_DIR.resolve()} @ {args.resolution}")

    if args.max_size:
        print(f"[Size]   Target max file size: {args.max_size} MB (auto bitrate calculation)")

    print(f"[Improvements] Randomized params | VFR/CFR mix | 100+ devices | GPS diversity")
    print(f"[Encoder] {args.encoder}")

    videos = find_videos(upload_dir)

    if not videos:
        print(f"\n[Input] No video files found in '{upload_dir}/'")
        print(f"        Supported: {', '.join(sorted(VIDEO_EXTENSIONS))}")
        sys.exit(0)

    print(f"\n[Input] Found {len(videos)} video(s)")

    done = []
    failed = []

    for i, vf in enumerate(videos, 1):
        print(f"\n{'=' * 70}")
        print(f"[{i}/{len(videos)}] {vf.name}")
        print("=" * 70)

        try:
            out = process_video(vf, args, upload_root=upload_dir, out_w=out_w, out_h=out_h)
            if out:
                done.append((vf, out))
            else:
                failed.append(vf)
        except Exception as e:
            import traceback
            print(f"  [ERROR] {e}")
            traceback.print_exc()
            failed.append(vf)

    print(f"\n{'=' * 70}")
    print(f"[Summary] Done: {len(done)} | Failed: {len(failed)}")

    if not args.keep_source:
        print(f"\n[Cleanup] Removing source files...")
        for vf, _ in done:
            try:
                vf.unlink()
                print(f"  Deleted: {vf.name}")
            except Exception as e:
                print(f"  Could not delete {vf.name}: {e}")

    if failed:
        print(f"\n[Failed files]:")
        for vf in failed:
            print(f"  - {vf.name}")

    if done and not args.no_report:
        print(f"\n{'=' * 70}")
        print("[Report] Generating metadata analysis...")
        report_path = Path("uniqualizer_v4_report.csv")
        generate_report([out for _, out in done], report_path)
        print(f"[Report] Saved: {report_path.resolve()}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
