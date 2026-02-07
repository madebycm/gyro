#!/usr/bin/env python3
"""
Gyro Preset Generator
=====================
Generates full instrument presets for the 10K Gyro synth plugin using
intelligent sample selection powered by the Sononym analysis database.

Usage:
    python3 generate.py              # Generate 10 instrument presets
    python3 generate.py --count 5    # Generate 5 instrument presets
    python3 generate.py --reset      # Clear used-sample tracking and regenerate
    python3 generate.py --dry-run    # Preview selections without writing files
    python3 generate.py --list-used  # Show all previously used samples
    python3 generate.py --clear      # Delete all CM presets and imported samples

Requires: duckdb CLI (brew install duckdb)
"""

import argparse
import atexit
import hashlib
import json
import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
from pathlib import Path

# ═══════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════════

SONONYM_SETTINGS = Path.home() / "Library/Application Support/Sononym/1.6.4/settings.json"
GYRO_DIR = Path.home() / "Documents/10K/Gyro"
GYRO_SAMPLES = GYRO_DIR / "samples"
GYRO_PRESETS = GYRO_DIR / "presets"
STATE_FILE = Path(__file__).parent / "state.json"
DUCKDB_BIN = "duckdb"

# Set at runtime via library selection
SAMPLES_LIB = None
SONONYM_DB = None


# ═══════════════════════════════════════════════════════════════════════════
# LIBRARY SELECTION
# ═══════════════════════════════════════════════════════════════════════════

def get_sononym_libraries():
    """Read library locations from Sononym settings.json."""
    if not SONONYM_SETTINGS.exists():
        return []
    with open(SONONYM_SETTINGS) as f:
        settings = json.load(f)
    return settings.get("libraryLocations", [])


def select_library(libraries):
    """Interactive arrow-key library selector. Returns selected library dict."""
    import termios, tty

    if len(libraries) == 1:
        print(f"  Library: {libraries[0]['name']}")
        return libraries[0]

    selected = len(libraries) - 1  # default to last
    menu_lines = len(libraries) + 2  # items + blank + hint

    def draw(first=False):
        if not first:
            sys.stdout.write(f"\033[{menu_lines}A")
        buf = []
        for i, lib in enumerate(libraries):
            name = lib["name"]
            path = lib["path"]
            if i == selected:
                buf.append(f"  \033[1m▸ {name}\033[0m  \033[2m{path}\033[0m\033[K")
            else:
                buf.append(f"    {name}  \033[2m{path}\033[0m\033[K")
        buf.append("\033[K")
        buf.append("  ↑/↓ select · Enter confirm\033[K")
        sys.stdout.write("\r\n".join(buf) + "\r\n")
        sys.stdout.flush()

    sys.stdout.write("Select Sononym library:\r\n\r\n")
    sys.stdout.flush()

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        draw(first=True)
        while True:
            ch = sys.stdin.read(1)
            if ch in ("\r", "\n"):
                break
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch == "\x1b":
                if sys.stdin.read(1) == "[":
                    a = sys.stdin.read(1)
                    if a == "A":
                        selected = (selected - 1) % len(libraries)
                    elif a == "B":
                        selected = (selected + 1) % len(libraries)
                    draw()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    # Clean up menu, show final pick
    up = menu_lines + 2
    sys.stdout.write(f"\033[{up}A\033[J")
    lib = libraries[selected]
    print(f"  Library: {lib['name']}")
    return lib

# All known Sononym categories grouped by family
ALL_TONE = [
    "Tone Pads & Textures", "Tone Leads & MidHiKeys", "Tone Bass & LowKeys",
    "Tone Blips & HighKeys", "Tone Triangles & Bells", "Tone Stabs & Orch. Hits",
    "Tone Voice & Acapella",
]
ALL_PERC = [
    "Perc Metal Hits", "Perc Toms", "Perc Wood Hits", "Perc Bongos & Congas",
    "Perc Kicks", "Perc Snares", "Perc Claps", "Perc Hats & Shakers",
    "Perc Cymbal Crashes", "Perc Cymbal Rides", "Perc Snips & Snaps",
    "Perc Vibraslap & Guiro", "Perc Vinyl Scratches", "Perc Zaps & Blips",
]
ALL_FX = [
    "XFX Sweeps & Lasers", "XFX Noise & Distortion", "XFX Nature & Athmospheric",
    "XFX Whooshes & Whips", "XFX Breaks & Smashes", "XFX Cracks & Rustle",
    "XFX Explosions & Shots",
]

# Sononym category → Gyro template mapping
# "sononym" = preferred categories, "broad" = fallback family
CATEGORY_MAP = {
    "Pad": {
        "sononym": ["Tone Pads & Textures"],
        "broad": ALL_TONE,
        "min_length": 2.0,
        "prefer_harmonic": True,
    },
    "Keys": {
        "sononym": ["Tone Leads & MidHiKeys"],
        "broad": ALL_TONE,
        "min_length": 0.5,
        "max_brightness": 0.6,
        "prefer_harmonic": True,
    },
    "Lead": {
        "sononym": ["Tone Leads & MidHiKeys", "Tone Blips & HighKeys"],
        "broad": ALL_TONE,
        "min_length": 0.5,
        "min_brightness": 0.3,
        "prefer_harmonic": True,
    },
    "Bass": {
        "sononym": ["Tone Bass & LowKeys"],
        "broad": ALL_TONE,
        "min_length": 0.3,
        "prefer_harmonic": True,
    },
    "Pluck": {
        "sononym": ["Tone Triangles & Bells", "Tone Leads & MidHiKeys"],
        "broad": ALL_TONE,
        "min_length": 0.3,
        "max_length": 6.0,
        "prefer_harmonic": True,
    },
    "Synth": {
        "sononym": ["Tone Leads & MidHiKeys", "Tone Stabs & Orch. Hits"],
        "broad": ALL_TONE,
        "min_length": 0.5,
        "prefer_harmonic": True,
    },
    "Vocal": {
        "sononym": ["Tone Voice & Acapella"],
        "broad": ALL_TONE,
        "min_length": 1.0,
    },
    "Percussion": {
        "sononym": [
            "Perc Metal Hits", "Perc Toms", "Perc Wood Hits",
            "Perc Bongos & Congas",
        ],
        "broad": ALL_PERC,
        "min_length": 0.2,
        "max_length": 4.0,
    },
    "FX": {
        "sononym": [
            "XFX Sweeps & Lasers", "XFX Noise & Distortion",
            "XFX Nature & Athmospheric", "XFX Whooshes & Whips",
        ],
        "broad": ALL_FX,
        "min_length": 0.5,
    },
}

# ── Deterministic name generation ─────────────────────────────────────

_ADJECTIVES = [
    "seldom", "hollow", "quiet", "distant", "broken", "gentle", "fading",
    "hidden", "frozen", "velvet", "liquid", "shallow", "bitter", "golden",
    "floating", "sunken", "phantom", "ancient", "foreign", "fragile",
    "absent", "tender", "dusty", "pale", "silent", "neon", "deep",
    "slow", "still", "warm", "cold", "thin", "raw", "soft", "blind",
    "lone", "wild", "vast", "bare", "dim", "rare", "lost", "lucid",
    "minor", "vivid", "lunar", "feral", "muted", "ashen", "ivory",
    "chrome", "iron", "copper", "mossy", "woven", "stark", "burnt",
    "late", "brief", "steep", "blunt", "vague", "final", "stray",
]

_NOUNS = [
    "music", "signal", "tide", "wire", "moth", "haze", "field",
    "shore", "bloom", "drift", "engine", "pulse", "phase", "orbit",
    "static", "grain", "silk", "dust", "smoke", "stone", "bone",
    "reed", "wave", "foam", "thread", "mirror", "shade", "echo",
    "wind", "rain", "flame", "star", "root", "veil", "path",
    "gate", "void", "loop", "node", "arc", "harbor", "garden",
    "vessel", "current", "vapor", "circuit", "hymn", "psalm",
    "murmur", "fossil", "glacier", "pollen", "lantern", "temple",
    "cipher", "cradle", "feather", "compass", "anchor", "ravine",
    "tundra", "canopy", "rumble", "prism",
]


def generate_preset_name(seed_index, used_names):
    """Generate a deterministic two-word preset name like 'seldom_music'.

    Uses MD5 hash of the seed index for pseudo-random but repeatable selection.
    Retries with incrementing salt on collision.
    """
    attempt = 0
    while attempt < 500:
        h = hashlib.md5(f"gyro_{seed_index}_{attempt}".encode()).hexdigest()
        adj_idx = int(h[:8], 16) % len(_ADJECTIVES)
        noun_idx = int(h[8:16], 16) % len(_NOUNS)
        name = f"{_ADJECTIVES[adj_idx]}_{_NOUNS[noun_idx]}"
        if name not in used_names:
            return name
        attempt += 1
    # Fallback (should never hit with 64*66 = 4224 combos)
    return f"preset_{seed_index}"


# Preset output folder (all generated presets land here)
CM_FOLDER = "CM"

# 10 instrument recipes: [slot1_type, slot2_type, slot3_type, slot4_type]
# Each recipe defines what kind of sample goes in each of the 4 sound slots.
# Names are generated deterministically at runtime.
RECIPES = [
    ["Pad", "Pad", "Keys", "Vocal"],
    ["Bass", "Synth", "Pad", "FX"],
    ["Keys", "Pluck", "Keys", "Pad"],
    ["Lead", "Synth", "Bass", "FX"],
    ["Vocal", "Pad", "Pluck", "Percussion"],
    ["Synth", "Bass", "Lead", "Percussion"],
    ["FX", "Pad", "Lead", "FX"],
    ["Pad", "Keys", "Vocal", "Pluck"],
    ["Bass", "Lead", "Synth", "Percussion"],
    ["Pluck", "Pluck", "Pad", "Keys"],
]

# Chord progressions (7 chords × 6 notes = 42 entries)
CHORD_BANKS = [
    # Am - C - F - Em - Dm - G - Am
    {"1":45,"2":57,"3":64,"4":69,"5":72,"6":76,"7":48,"8":60,"9":64,"10":67,"11":72,"12":76,"13":41,"14":53,"15":65,"16":69,"17":72,"18":77,"19":40,"20":52,"21":64,"22":67,"23":71,"24":76,"25":38,"26":50,"27":62,"28":65,"29":69,"30":74,"31":43,"32":55,"33":62,"34":67,"35":71,"36":74,"37":45,"38":57,"39":64,"40":69,"41":72,"42":76},
    # Cm - Ab - Eb - Bb - Fm - G - Cm
    {"1":48,"2":60,"3":63,"4":67,"5":72,"6":75,"7":44,"8":56,"9":63,"10":68,"11":72,"12":75,"13":39,"14":51,"15":63,"16":67,"17":70,"18":75,"19":46,"20":58,"21":65,"22":70,"23":74,"24":77,"25":41,"26":53,"27":60,"28":65,"29":68,"30":72,"31":43,"32":55,"33":62,"34":67,"35":71,"36":74,"37":48,"38":60,"39":63,"40":67,"41":72,"42":75},
    # Em - Am - D - G - C - B - Em
    {"1":40,"2":52,"3":59,"4":64,"5":67,"6":71,"7":45,"8":57,"9":60,"10":64,"11":69,"12":72,"13":38,"14":50,"15":57,"16":62,"17":66,"18":69,"19":43,"20":55,"21":59,"22":62,"23":67,"24":71,"25":48,"26":60,"27":64,"28":67,"29":72,"30":76,"31":47,"32":59,"33":63,"34":66,"35":71,"36":75,"37":40,"38":52,"39":59,"40":64,"41":67,"42":71},
    # Fm - Db - Ab - Eb - Bbm - C - Fm
    {"1":41,"2":53,"3":60,"4":65,"5":68,"6":72,"7":49,"8":61,"9":65,"10":68,"11":73,"12":77,"13":44,"14":56,"15":63,"16":68,"17":72,"18":75,"19":39,"20":51,"21":63,"22":67,"23":70,"24":75,"25":46,"26":58,"27":65,"28":70,"29":73,"30":77,"31":48,"32":60,"33":64,"34":67,"35":72,"36":76,"37":41,"38":53,"39":60,"40":65,"41":68,"42":72},
    # Dm - Bb - F - C - Gm - A - Dm
    {"1":38,"2":50,"3":57,"4":62,"5":65,"6":69,"7":46,"8":58,"9":62,"10":65,"11":70,"12":74,"13":41,"14":53,"15":60,"16":65,"17":69,"18":72,"19":48,"20":60,"21":64,"22":67,"23":72,"24":76,"25":43,"26":55,"27":62,"28":67,"29":70,"30":74,"31":45,"32":57,"33":61,"34":64,"35":69,"36":73,"37":38,"38":50,"39":57,"40":62,"41":65,"42":69},
]


# ═══════════════════════════════════════════════════════════════════════════
# SONONYM QUERIES
# ═══════════════════════════════════════════════════════════════════════════

_DB_TEMPFILE = None

def _get_db_copy():
    """Return path to a temp copy of the Sononym DB (avoids lock conflicts)."""
    global _DB_TEMPFILE
    if _DB_TEMPFILE and Path(_DB_TEMPFILE).exists():
        return _DB_TEMPFILE
    fd, path = tempfile.mkstemp(suffix=".db", prefix="sononym_")
    os.close(fd)
    shutil.copy2(str(SONONYM_DB), path)
    _DB_TEMPFILE = path
    atexit.register(lambda: os.unlink(path) if os.path.exists(path) else None)
    return path


def query_sononym(sql):
    """Execute a read-only DuckDB query on a temp copy of the DB."""
    try:
        db_path = _get_db_copy()
        result = subprocess.run(
            [DUCKDB_BIN, db_path, "-readonly", "-json", sql],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            print(f"  DuckDB error: {result.stderr.strip()}", file=sys.stderr)
            return []
        output = result.stdout.strip()
        if not output:
            return []
        return json.loads(output)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError) as e:
        print(f"  Sononym query failed: {e}", file=sys.stderr)
        return []


def _build_query(categories, used_files, min_len, max_len, harmonic_bonus,
                  brightness_filter, count):
    """Build a sample search SQL query."""
    cat_conditions = " OR ".join(
        f"categories_VS[1] = '{cat}'" for cat in categories
    )
    exclude_clause = ""
    if used_files:
        escaped = [f.replace("'", "''") for f in used_files]
        batch = escaped[:2000]
        in_list = ",".join(f"'{f}'" for f in batch)
        exclude_clause = f"AND filename NOT IN ({in_list})"

    return f"""
        SELECT
            filename,
            base_note_R as base_note,
            base_note_confidence_R as pitch_conf,
            brightness_R as brightness,
            harmonicity_R as harmonicity,
            noisiness_R as noisiness,
            file_length_R as length,
            file_channel_count_R as channels,
            categories_VS as categories,
            category_strengths_VR[1] as cat_strength,
            ({harmonic_bonus} + base_note_confidence_R + category_strengths_VR[1]
             - noisiness_R * 0.5) as score
        FROM assets
        WHERE status = 'succeeded'
          AND file_length_R BETWEEN {min_len} AND {max_len}
          AND len(categories_VS) > 0
          AND ({cat_conditions})
          {brightness_filter}
          {exclude_clause}
        ORDER BY score DESC
        LIMIT {count * 3};
    """


def _dedupe_results(rows, count):
    """Pick top candidates, avoiding multiple from the same directory."""
    seen_dirs = set()
    selected = []
    for row in rows:
        parent = str(Path(row["filename"]).parent)
        if parent in seen_dirs:
            continue
        seen_dirs.add(parent)
        selected.append(row)
        if len(selected) >= count:
            break
    return selected


def find_samples_for_slot(slot_type, used_files, count=5):
    """Query Sononym to find candidate samples for a given Gyro slot type.

    Cascading search: preferred categories → broad family → anything.
    Never returns empty if the library has samples.
    """
    cfg = CATEGORY_MAP[slot_type]
    min_len = cfg.get("min_length", 0.5)
    max_len = cfg.get("max_length", 10.0)
    harmonic_bonus = "harmonicity_R * 2" if cfg.get("prefer_harmonic") else "0"

    brightness_filter = ""
    if "min_brightness" in cfg:
        brightness_filter += f"AND brightness_R >= {cfg['min_brightness']} "
    if "max_brightness" in cfg:
        brightness_filter += f"AND brightness_R <= {cfg['max_brightness']} "

    # Pass 1: preferred categories with all filters
    sql = _build_query(cfg["sononym"], used_files, min_len, max_len,
                       harmonic_bonus, brightness_filter, count)
    rows = query_sononym(sql)
    result = _dedupe_results(rows, count) if rows else []
    if result:
        return result

    # Pass 2: broad family, drop brightness filter
    sql = _build_query(cfg["broad"], used_files, min_len, max_len,
                       harmonic_bonus, "", count)
    rows = query_sononym(sql)
    result = _dedupe_results(rows, count) if rows else []
    if result:
        return result

    # Pass 3: broad family, drop length constraints too
    sql = _build_query(cfg["broad"], used_files, 0.1, 30.0,
                       harmonic_bonus, "", count)
    rows = query_sononym(sql)
    result = _dedupe_results(rows, count) if rows else []
    if result:
        return result

    # Pass 4: anything in the library
    all_cats = ALL_TONE + ALL_PERC + ALL_FX
    sql = _build_query(all_cats, used_files, 0.1, 30.0, "0", "", count)
    rows = query_sononym(sql)
    return _dedupe_results(rows, count) if rows else []


# ═══════════════════════════════════════════════════════════════════════════
# STATE MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════════

def load_state():
    """Load the persistent state tracking used samples."""
    if STATE_FILE.exists():
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"used_files": [], "presets_created": []}


def save_state(state):
    """Save state to disk."""
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ═══════════════════════════════════════════════════════════════════════════
# GYRO FILE GENERATION
# ═══════════════════════════════════════════════════════════════════════════

def gen_id(length=11):
    return "".join(random.choices(string.ascii_letters + string.digits, k=length))


def import_sample(src_path, display_name, root_key):
    """Copy WAV and create sample metadata JSON in Gyro's samples dir.
    Returns the JSON filename (used as the mapping reference)."""
    uid = gen_id()
    safe = display_name.replace("/", "-").replace(":", "-")
    wav_name = f"{safe}_{uid}.wav"
    json_name = f"{safe}_{uid}.json"

    # Copy WAV
    shutil.copy2(str(src_path), str(GYRO_SAMPLES / wav_name))

    # Write metadata
    meta = {
        "name": display_name,
        "user": True,
        "user_sample": str(src_path),
        "fixup": {"algorithm": 1, "value": 0},
        "playback": {"tune": 0, "volume": 1, "pan": 0},
        "layers": [],
        "zones": [{
            "sample": wav_name,
            "range": {
                "layer": 0, "lowKey": 0, "highKey": 128,
                "lowVelocity": 0, "highVelocity": 128,
                "lowKeyFade": 0, "highKeyFade": 0,
                "lowVelocityFade": 0, "highVelocityFade": 0,
            },
            "playback": {
                "rootKey": root_key, "tune": 0, "volume": 1, "pan": 0,
                "pitch": True, "reverse": False, "gate": True, "retrig": True,
                "start": 0, "end": 0, "startModRange": 0,
                "fadeIn": 0, "fadeOut": 0, "outputPort": 0,
            },
            "loop": {
                "on": False, "alternate": False, "release": False,
                "start": 0, "length": 0, "tune": 0, "xfade": 0,
            },
        }],
    }
    with open(GYRO_SAMPLES / json_name, "w") as f:
        json.dump(meta, f, indent=2)

    return json_name


# ── Sound slot parameter templates ─────────────────────────────────────

SLOT_TEMPLATES = {
    "Pad": {
        "attack": 0.18, "decay": 0.4, "sustain": 1, "release": 0.75,
        "chorus_on": True, "compressor_on": False, "eq_on": True,
        "cutoff": 125, "drive": 0.28, "reso": 0, "cutoff_mod": 0,
        "octave": 0, "drift": 0.12, "vibrato": 0,
        "level": 0.55, "pan": 0, "send1": 0.6, "send2": 0.45,
        "voices": 10, "vel_amount": 0, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0.5, "wt_lfo_speed": 0.4,
    },
    "Keys": {
        "attack": 0.005, "decay": 0.45, "sustain": 0.5, "release": 0.4,
        "chorus_on": True, "compressor_on": False, "eq_on": True,
        "cutoff": 130, "drive": 0.2, "reso": 0, "cutoff_mod": 0,
        "octave": 0, "drift": 0.05, "vibrato": 0,
        "level": 0.6, "pan": 0, "send1": 0.35, "send2": 0.25,
        "voices": 10, "vel_amount": 0.4, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0.3, "wt_lfo_speed": 0.5,
    },
    "Lead": {
        "attack": 0.01, "decay": 0.3, "sustain": 0.8, "release": 0.4,
        "chorus_on": True, "compressor_on": True, "eq_on": True,
        "cutoff": 98, "drive": 0.6, "reso": 0.15, "cutoff_mod": -10,
        "octave": 0, "drift": 0.08, "vibrato": 0,
        "level": 0.6, "pan": 0, "send1": 0.35, "send2": 0.2,
        "voices": 6, "vel_amount": 0.4, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0.15, "wt_mod": 0.3, "wt_lfo_speed": 0.5,
    },
    "Bass": {
        "attack": 0, "decay": 0.28, "sustain": 0.6, "release": 0.25,
        "chorus_on": False, "compressor_on": True, "eq_on": True,
        "cutoff": 82, "drive": 0.65, "reso": 0.1, "cutoff_mod": -6,
        "octave": -12, "drift": 0, "vibrato": 0,
        "level": 0.72, "pan": 0, "send1": 0.18, "send2": 0.1,
        "voices": 4, "vel_amount": 0.3, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0, "wt_lfo_speed": 0.5,
    },
    "Pluck": {
        "attack": 0, "decay": 0.32, "sustain": 0.12, "release": 0.3,
        "chorus_on": False, "compressor_on": False, "eq_on": True,
        "cutoff": 112, "drive": 0.38, "reso": 0.08, "cutoff_mod": -5,
        "octave": 0, "drift": 0.05, "vibrato": 0,
        "level": 0.6, "pan": 0, "send1": 0.3, "send2": 0.2,
        "voices": 10, "vel_amount": 0.5, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0.2, "wt_lfo_speed": 0.5,
    },
    "Synth": {
        "attack": 0.02, "decay": 0.35, "sustain": 0.7, "release": 0.5,
        "chorus_on": True, "compressor_on": True, "eq_on": True,
        "cutoff": 105, "drive": 0.5, "reso": 0.1, "cutoff_mod": -8,
        "octave": 0, "drift": 0.1, "vibrato": 0,
        "level": 0.55, "pan": 0, "send1": 0.4, "send2": 0.3,
        "voices": 8, "vel_amount": 0.3, "grs_amount": 0, "start": 0,
        "wt_mod_type": 2, "wt_pos": 0.2, "wt_mod": 0.4, "wt_lfo_speed": 0.6,
    },
    "Vocal": {
        "attack": 0.05, "decay": 0.3, "sustain": 0.8, "release": 0.55,
        "chorus_on": True, "compressor_on": False, "eq_on": True,
        "cutoff": 118, "drive": 0.2, "reso": 0, "cutoff_mod": 0,
        "octave": 0, "drift": 0.05, "vibrato": 0,
        "level": 0.6, "pan": 0, "send1": 0.55, "send2": 0.4,
        "voices": 6, "vel_amount": 0.3, "grs_amount": 0.3, "start": 0.15,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0.4, "wt_lfo_speed": 0.5,
    },
    "Percussion": {
        "attack": 0, "decay": 0.22, "sustain": 0, "release": 0.15,
        "chorus_on": False, "compressor_on": True, "eq_on": True,
        "cutoff": 120, "drive": 0.3, "reso": 0, "cutoff_mod": 0,
        "octave": 0, "drift": 0, "vibrato": 0,
        "level": 0.65, "pan": 0, "send1": 0.25, "send2": 0.15,
        "voices": 8, "vel_amount": 0.6, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0, "wt_lfo_speed": 0.5,
    },
    "FX": {
        "attack": 0, "decay": 0.5, "sustain": 0.3, "release": 0.6,
        "chorus_on": False, "compressor_on": False, "eq_on": False,
        "cutoff": 136, "drive": 0, "reso": 0, "cutoff_mod": 0,
        "octave": 0, "drift": 0, "vibrato": 0,
        "level": 0.45, "pan": 0, "send1": 0.65, "send2": 0.5,
        "voices": 4, "vel_amount": 0, "grs_amount": 0, "start": 0,
        "wt_mod_type": 0, "wt_pos": 0, "wt_mod": 0, "wt_lfo_speed": 0.5,
    },
}


def build_sound_slot(mapping_json, src_path, slot_type):
    """Build a complete sound slot group for an instrument preset."""
    t = SLOT_TEMPLATES[slot_type]
    return {
        "parameters": {
            "_preset": "", "_preset_info": "",
            "chorus_on": t["chorus_on"], "compressor_on": t["compressor_on"],
            "eq_on": t["eq_on"], "macro1": 0, "macro1_label": "Sharp",
            "mapping": f"user:{mapping_json}",
            "user_sample_imported_filepath": str(src_path),
        },
        "groups": {
            "chorus": {"parameters": {"_preset": "", "_preset_info": "",
                "delay_time": 0.008, "dry_wet": 0.85, "lfo_depth": 0.0014,
                "speed": 0.95, "stereo": 0.36, "voices": 3}},
            "compressor": {"parameters": {"_preset": "", "_preset_info": "",
                "attack": 0.17, "knee": 0, "ratio": 0.4,
                "release": 0.25, "threshold": -20, "type": 1}},
            "env": {"parameters": {"attack": t["attack"], "attack_bend": 0,
                "decay": t["decay"], "decay_bend": -6,
                "release": t["release"], "release_bend": 0,
                "sustain": t["sustain"]}},
            "env2": {"parameters": {"attack": 0, "attack_bend": 0,
                "decay": 0.3, "decay_bend": -6,
                "release": 0.3, "release_bend": 0, "sustain": 0.15}},
            "eq": {"parameters": {"_preset": "", "_preset_info": "",
                "boost1": -1.5, "boost2": -2, "frequency1": 50,
                "frequency2": 95, "q1": 1.5, "q2": 1.2}},
            "fader": {"parameters": {"level": t["level"], "pan": t["pan"]}},
            "fader_send1": {"parameters": {"level": t["send1"], "pan": 0}},
            "fader_send2": {"parameters": {"level": t["send2"], "pan": 0}},
            "filters": {"parameters": {"cutoff": t["cutoff"],
                "cutoff_mod": t["cutoff_mod"], "cutoff_mod_lfo": 0,
                "drive": t["drive"], "resonance": t["reso"], "type": 0}},
            "gate_random_sh": {},
            "gate_random_sh_pan_vol": {},
            "pitch_controls": {"parameters": {"drift": t["drift"], "fine": 0,
                "octave": t["octave"], "semi": 0, "vibrato": t["vibrato"]}},
            "random": {"parameters": {
                "_preset": "", "_preset_info": "",
                "arrange_clusters": 2, "arrange_repetition": 0.5,
                "arrange_row_base": 1, "arrange_row_vary": 0,
                "arrange_vary": 0, "arrange_x_offset": 0,
                "macro1": 0, "macro2": 0, "macro3": 0,
                "phrase_chords": 0.25, "phrase_density": 0.75,
                "phrase_duration": 0.125, "phrase_duration_vary": 0,
                "phrase_height": 3, "phrase_mode": 0,
                "phrase_on_beat": False, "phrase_overlap": 0,
                "phrase_quantize": 1, "phrase_start": 0,
                "phrase_trim": True, "phrase_triplet": False,
                "phrase_width": 1, "random_algorithm": 0, "riff_vary": 1}},
            "sampler": {"parameters": {"layer": 0, "start": t["start"]}},
            "velocity_pan_fader": {"parameters": {
                "gate_random_sh_amount": t["grs_amount"],
                "level": 1.0, "pan": 0, "type": 0,
                "velocity_amount": t["vel_amount"]}},
            "voice_control": {"parameters": {"max_voices": t["voices"],
                "return_mode": 0, "steal_method": 0, "steal_mode": 0}},
            "wavetable_osc_mod": {
                "parameters": {"modulation_type": t["wt_mod_type"]},
                "groups": {"multiwave_lfo": {"parameters": {
                    "speed": t["wt_lfo_speed"], "speed_sync": 0.5,
                    "start_phase": 0, "sync": False}}}},
            "wt": {"parameters": {
                "position": t["wt_pos"], "position_mod": t["wt_mod"]}},
        },
    }


def build_instrument(name, category, sound_slots, chords):
    """Build a complete instrument preset JSON."""
    return {
        "meta": {
            "ripe_version": "1.1.0", "instrument": "gyro",
            "preset_class": "instrument", "preset_version": 1,
        },
        "state": {
            "parameters": {
                "_preset_info": "", "enable_effects": True, "enable_mod": True,
                "midi_out_channel_filter": 15, "modulation_ui": 0.5,
                "mute_on_1": False, "mute_on_2": False, "mute_on_3": False,
                "mute_on_4": False, "mute_on_5": False,
                "pitchBendSemitones": 3,
                "solo_1": False, "solo_2": False, "solo_3": False,
                "solo_4": False, "solo_5": False,
                "solo_was_active_boolean_1": False, "solo_was_active_boolean_2": False,
                "solo_was_active_boolean_3": False, "solo_was_active_boolean_4": False,
                "solo_was_active_boolean_5": False,
                "transpose": 0,
            },
            "groups": {
                "chordset": {"parameters": {"_preset": "", "_preset_info": "",
                    "notes": chords}},
                "fx": {
                    "parameters": {
                        "_preset": "factory:Loud/Louder", "_preset_info": "",
                        "delay_on": True, "delay_to_halftime_switch": True,
                        "effects_on": True, "gate_fader_level": 1, "gate_on": True,
                        "half_time_on": True, "limiter_on": True,
                        "multiband_compressor_on": True,
                        "pre_limiter_fader_level": 1, "pre_limiter_fader_mod": 1,
                        "rev_del_autogate_on": 1, "reverb_on": True,
                        "reverb_to_halftime_switch": True, "tape_pitch_on": True,
                    },
                    "groups": {
                        "delay": {"parameters": {"_preset": "factory:/Quarter Synced", "_preset_info": "", "balance": 0.2, "delay_time": 1.19, "delay_time_sync": 0.25, "feedback": 0.48, "high_damp": 0, "low_damp": 0, "sync": True}},
                        "half_time": {"parameters": {"_preset": "", "_preset_info": "", "fbp3": 0.57, "pitch_highpass": 0, "pitch_lowpass": 136.766, "speed": 0.2, "speed_sync": 0.33, "sync": True}},
                        "lfo3": {"parameters": {"gate_retrig": True, "mode": 1, "speed": 4.8, "speed_sync": 0.83, "start_phase": 0, "sync": True, "waveform": 0}},
                        "lfo3_fader": {"parameters": {"level": 0, "pan": 0}},
                        "limiter": {"parameters": {"_preset": "", "_preset_info": "", "attack": 0.2, "knee": 0, "ratio": 0, "release": 0.29, "threshold": 0, "type": 2}},
                        "main_output_fader": {},
                        "mod_shape": {"parameters": {"_preset": "factory:/1 Dropout", "_preset_info": "", "samples": [1]*80 + [0.66,0.52,0.43,0.3,0.18,0.05,-0.04,-0.09,-0.22,-0.26,-0.36,-0.49,-0.55,-0.65,-0.7,-0.83,-0.91,-0.97] + [-1]*30}},
                        "multiband_compressor": {
                            "parameters": {"_preset": "factory:/Dist Bright", "_preset_info": "", "frequency1": 47.8, "frequency2": 86.1},
                            "groups": {
                                "comp1": {"parameters": {"_preset": "", "_preset_info": "", "attack": 0.05, "knee": 0, "ratio": 0.25, "release": 0.04, "threshold": -28.1, "type": 0}},
                                "comp2": {"parameters": {"_preset": "", "_preset_info": "", "attack": 0.22, "knee": 0, "ratio": 0.52, "release": 0.2, "threshold": -31.9, "type": 0}},
                                "comp3": {"parameters": {"_preset": "", "_preset_info": "", "attack": 0.1, "knee": 0, "ratio": 0.49, "release": 0.23, "threshold": -38.4, "type": 0}},
                                "faders1": {"parameters": {"level": 1.29, "pan": 0}},
                                "faders2": {"parameters": {"level": 1.25, "pan": 0}},
                                "faders3": {"parameters": {"level": 1.33, "pan": 0}},
                                "output_fader": {"parameters": {"level": 0.93, "pan": 0}},
                            },
                        },
                        "reverb": {"parameters": {"_preset": "factory:/Long", "_preset_info": "", "damping_boost1": -0.55, "damping_boost2": -1.17, "damping_freq1": 30, "damping_freq2": 113.8, "damping_q1": 1, "damping_q2": 1, "damping_type": 1, "early_late_mix": 0.56, "early_reflections_diffusion": 0.63, "early_reflections_symmetry": -0.38, "early_reflections_time": 0.18, "late_reflections_diffusion": 0.84, "late_reflections_rt60": 0.48, "late_reflections_symmetry": 0, "late_reflections_time": 0.35, "mod_amount": 0.23, "mod_speed": 0.63, "pre_delay_symmetry": -0.47, "pre_delay_time": 0}},
                        "tape_pitch": {"parameters": {"_preset": "factory:/Wobble", "_preset_info": "", "bump_amount": 0, "bump_gap": 2.65, "bump_intensity": 0, "bump_size": 0, "flutter_amount": 0, "flutter_intensity": 0.2, "wow_amount": 0.125, "wow_speed": 4.3}},
                    },
                },
                "mod": {
                    "parameters": {"_preset": "factory:Default/Mod", "_preset_info": ""},
                    "groups": {
                        "lfo1": {"parameters": {"gate_retrig": False, "mode": 0, "speed": 0.5, "speed_sync": 0.5, "start_phase": 0, "sync": False, "waveform": 0}},
                        "lfo1_fader": {"parameters": {"level": 1, "pan": 0}},
                        "lfo2": {"parameters": {"gate_retrig": False, "mode": 5, "speed": 0.5, "speed_sync": 0.5, "start_phase": 0, "sync": False, "waveform": 0}},
                        "lfo2_fader": {"parameters": {"level": 1, "pan": 0}},
                    },
                },
                "pattern": {
                    "parameters": {"_preset": "factory:Useful/Pattern", "_preset_info": "", "chord_record_on": False, "chordset_retrig": True, "editor_snap": 4, "initialize_sequence": 1, "length": 1, "mode": 1, "pattern_retrig": True, "playmode": 0, "repitch": True, "reverse": False, "speed": 0, "swing": 0, "swing_grid": 2},
                    "groups": {
                        "sequence1": {"parameters": {"_preset": "factory:Useful/Pattern", "_preset_info": "", "sequence": [
                            {"key":0,"value":{"pitch":1,"velocity":0.73,"length":192,"channel":0}},
                            {"key":0,"value":{"pitch":4,"velocity":0.57,"length":24,"channel":1}},
                            {"key":0,"value":{"pitch":3,"velocity":0.80,"length":24,"channel":1}},
                            {"key":0,"value":{"pitch":1,"velocity":0.36,"length":24,"channel":2}},
                            {"key":0,"value":{"pitch":5,"velocity":0.12,"length":24,"channel":3}},
                            {"key":144,"value":{"pitch":2,"velocity":0.69,"length":24,"channel":1}},
                            {"key":144,"value":{"pitch":1,"velocity":0.74,"length":24,"channel":2}},
                            {"key":144,"value":{"pitch":4,"velocity":0.72,"length":24,"channel":3}},
                        ]}},
                        "sequence2": {"parameters": {"_preset": "factory:Useful/Pattern", "_preset_info": "", "sequence": [
                            {"key":0,"value":{"pitch":3,"velocity":0.85,"length":384,"channel":2}},
                            {"key":0,"value":{"pitch":1,"velocity":0.85,"length":96,"channel":0}},
                            {"key":72,"value":{"pitch":1,"velocity":0.95,"length":96,"channel":1}},
                            {"key":144,"value":{"pitch":1,"velocity":0.85,"length":96,"channel":0}},
                            {"key":240,"value":{"pitch":2,"velocity":0.85,"length":96,"channel":0}},
                        ]}},
                        "sequence3": {"parameters": {"_preset": "factory:Useful/Pattern", "_preset_info": "", "sequence": [
                            {"key":0,"value":{"pitch":1,"velocity":0.36,"length":96,"channel":0}},
                            {"key":0,"value":{"pitch":6,"velocity":0.10,"length":96,"channel":3}},
                            {"key":144,"value":{"pitch":1,"velocity":0.36,"length":96,"channel":0}},
                            {"key":240,"value":{"pitch":2,"velocity":0.36,"length":96,"channel":0}},
                        ]}},
                        "sequence4": {"parameters": {"_preset": "factory:Useful/Pattern", "_preset_info": "", "sequence": [
                            {"key":0,"value":{"pitch":1,"velocity":0.36,"length":96,"channel":0}},
                            {"key":0,"value":{"pitch":3,"velocity":0.37,"length":96,"channel":1}},
                            {"key":96,"value":{"pitch":2,"velocity":0.37,"length":96,"channel":1}},
                            {"key":144,"value":{"pitch":1,"velocity":0.36,"length":96,"channel":0}},
                            {"key":240,"value":{"pitch":2,"velocity":0.36,"length":96,"channel":0}},
                        ]}},
                    },
                },
                "soundset": {
                    "parameters": {
                        "_preset": "", "_preset_info": "",
                        "drone_half_time_on": True,
                        "half_time_on_1": True, "half_time_on_2": True,
                        "half_time_on_3": True, "half_time_on_4": True,
                        "pattern_random_on1": True, "pattern_random_on2": True,
                        "pattern_random_on3": True, "pattern_random_on4": True,
                    },
                    "groups": {
                        "drone": {
                            "parameters": {"_preset": "factory:Noise/Crackle", "_preset_info": "", "chorus_on": False, "compressor_on": False, "eq_on": False, "gate_random_sh_start_amount": 0, "macro1": 0, "mapping": "Noise/Crackle", "user_sample_imported_filepath": ""},
                            "groups": {
                                "chorus": {"parameters": {"_preset": "", "_preset_info": "", "delay_time": 0.008, "dry_wet": 1, "lfo_depth": 0.0014, "speed": 0.95, "stereo": 0.36, "voices": 3}},
                                "compressor": {"parameters": {"_preset": "", "_preset_info": "", "attack": 0.2, "knee": 0, "ratio": 0, "release": 0.2, "threshold": 0, "type": 1}},
                                "env": {"parameters": {"attack": 0.71, "attack_bend": 0, "decay": 0.1, "decay_bend": -6, "release": 0.2, "release_bend": 0, "sustain": 0.5}},
                                "env2": {"parameters": {"attack": 0.01, "attack_bend": 0, "decay": 0.1, "decay_bend": -6, "release": 0.2, "release_bend": 0, "sustain": 0.5}},
                                "eq": {"parameters": {"_preset": "", "_preset_info": "", "boost1": 0, "boost2": 0, "frequency1": 40, "frequency2": 100, "q1": 1, "q2": 1}},
                                "fader": {"parameters": {"level": 0, "pan": 0}},
                                "fader_send1": {"parameters": {"level": 0.5, "pan": 0}},
                                "fader_send2": {"parameters": {"level": 0.5, "pan": 0}},
                                "filters": {"parameters": {"cutoff": 135, "cutoff_mod": 0, "cutoff_mod_lfo": 0, "drive": 0.5, "resonance": 0, "type": 0}},
                                "gate_random_sh": {},
                                "gate_random_sh_start": {},
                                "pitch_controls": {"parameters": {"drift": 0.1, "fine": 0, "octave": 0, "semi": 0, "vibrato": 0}},
                                "sampler": {"parameters": {"layer": 0, "start": 0}},
                                "velocity_pan_fader": {"parameters": {"gate_random_sh_amount": 0, "level": 1, "pan": 0, "type": 0, "velocity_amount": 0}},
                                "voice_control": {"parameters": {"max_voices": 1, "return_mode": 0, "steal_method": 0, "steal_mode": 0}},
                                "wavetable_osc_mod": {"parameters": {"modulation_type": 0}, "groups": {"multiwave_lfo": {"parameters": {"speed": 0.5, "speed_sync": 0.5, "start_phase": 0, "sync": False}}}},
                            },
                        },
                        "sound1": sound_slots[0],
                        "sound2": sound_slots[1],
                        "sound3": sound_slots[2],
                        "sound4": sound_slots[3],
                    },
                },
            },
        },
        "modulation": [
            {"source": "modulation", "port": "main", "target": "soundset.sound1.filters.cutoff", "amount": 50},
            {"source": "modulation", "port": "main", "target": "soundset.sound2.filters.cutoff", "amount": 50},
            {"source": "modulation", "port": "main", "target": "soundset.sound3.filters.cutoff", "amount": 50},
            {"source": "modulation", "port": "main", "target": "soundset.sound4.filters.cutoff", "amount": 50},
            {"source": "modulation", "port": "main", "target": "soundset.drone.filters.cutoff", "amount": 50},
            {"source": "soundset.sound1.macro1", "port": "main", "target": "soundset.sound1.env.attack", "amount": -0.05},
            {"source": "soundset.sound1.macro1", "port": "main", "target": "soundset.sound1.env.decay", "amount": -0.15},
            {"source": "soundset.sound1.macro1", "port": "main", "target": "soundset.sound1.env.sustain", "amount": -1},
            {"source": "soundset.sound1.macro1", "port": "main", "target": "soundset.sound1.env.release", "amount": -0.5},
            {"source": "soundset.sound1.macro1", "port": "main", "target": "soundset.sound1.fader.level", "amount": 0.3},
            {"source": "soundset.sound1.macro1", "port": "main", "target": "soundset.sound1.velocity_pan_fader.level", "amount": 0.3},
            {"source": "soundset.sound2.macro1", "port": "main", "target": "soundset.sound2.env.attack", "amount": -0.05},
            {"source": "soundset.sound2.macro1", "port": "main", "target": "soundset.sound2.env.decay", "amount": -0.15},
            {"source": "soundset.sound2.macro1", "port": "main", "target": "soundset.sound2.env.sustain", "amount": -1},
            {"source": "soundset.sound2.macro1", "port": "main", "target": "soundset.sound2.env.release", "amount": -0.5},
            {"source": "soundset.sound2.macro1", "port": "main", "target": "soundset.sound2.fader.level", "amount": 0.3},
            {"source": "soundset.sound2.macro1", "port": "main", "target": "soundset.sound2.velocity_pan_fader.level", "amount": 0.3},
            {"source": "soundset.sound3.macro1", "port": "main", "target": "soundset.sound3.env.attack", "amount": -0.05},
            {"source": "soundset.sound3.macro1", "port": "main", "target": "soundset.sound3.env.decay", "amount": -0.15},
            {"source": "soundset.sound3.macro1", "port": "main", "target": "soundset.sound3.env.sustain", "amount": -1},
            {"source": "soundset.sound3.macro1", "port": "main", "target": "soundset.sound3.env.release", "amount": -0.5},
            {"source": "soundset.sound3.macro1", "port": "main", "target": "soundset.sound3.fader.level", "amount": 0.3},
            {"source": "soundset.sound3.macro1", "port": "main", "target": "soundset.sound3.velocity_pan_fader.level", "amount": 0.3},
            {"source": "soundset.sound4.macro1", "port": "main", "target": "soundset.sound4.env.attack", "amount": -0.05},
            {"source": "soundset.sound4.macro1", "port": "main", "target": "soundset.sound4.env.decay", "amount": -0.15},
            {"source": "soundset.sound4.macro1", "port": "main", "target": "soundset.sound4.env.sustain", "amount": -1},
            {"source": "soundset.sound4.macro1", "port": "main", "target": "soundset.sound4.env.release", "amount": -0.5},
            {"source": "soundset.sound4.macro1", "port": "main", "target": "soundset.sound4.fader.level", "amount": 0.3},
            {"source": "soundset.sound4.macro1", "port": "main", "target": "soundset.sound4.velocity_pan_fader.level", "amount": 0.3},
        ],
    }


def make_display_name(basename):
    """Turn a sample filename into a clean display name."""
    name = Path(basename).stem
    # Strip common prefixes
    for prefix in ["Ghosthack-", "Ghosthack-AE_", "ZEN_VES_", "ZEN_PDB_", "TH_"]:
        if name.startswith(prefix):
            name = name[len(prefix):]
    # Truncate to something reasonable
    if len(name) > 40:
        name = name[:40]
    return name.replace("_", " ").strip()


# ═══════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Generate Gyro instrument presets from Sononym-analyzed samples")
    parser.add_argument("--count", type=int, default=10, help="Number of presets to generate (default: 10)")
    parser.add_argument("--reset", action="store_true", help="Clear used-sample tracking")
    parser.add_argument("--dry-run", action="store_true", help="Preview selections without writing files")
    parser.add_argument("--list-used", action="store_true", help="Show all previously used samples")
    parser.add_argument("--clear", action="store_true", help="Delete all CM presets and imported samples")
    args = parser.parse_args()

    # Select Sononym library
    global SAMPLES_LIB, SONONYM_DB
    libraries = get_sononym_libraries()
    if not libraries:
        print("Error: No Sononym libraries found in settings.", file=sys.stderr)
        sys.exit(1)
    lib = select_library(libraries)
    SONONYM_DB = Path(lib["path"])
    SAMPLES_LIB = SONONYM_DB.parent

    # Verify dependencies
    if not SONONYM_DB.exists():
        print(f"Error: Sononym DB not found at {SONONYM_DB}", file=sys.stderr)
        sys.exit(1)
    if not GYRO_DIR.exists():
        print(f"Error: Gyro user dir not found at {GYRO_DIR}", file=sys.stderr)
        sys.exit(1)

    state = load_state()

    # ── --clear: wipe all CM presets + imported samples ──
    if args.clear:
        cm_dir = GYRO_PRESETS / "instrument" / CM_FOLDER
        removed_presets = 0
        if cm_dir.exists():
            for f in cm_dir.glob("*.json"):
                f.unlink()
                removed_presets += 1
            # Remove the folder if empty
            try:
                cm_dir.rmdir()
            except OSError:
                pass
        # Remove imported samples tracked in state
        removed_samples = 0
        for preset_path in state.get("presets_created", []):
            pp = Path(preset_path)
            if pp.exists():
                pp.unlink()
                removed_presets += 1
        for sample_file in list(GYRO_SAMPLES.glob("*")):
            sample_file.unlink()
            removed_samples += 1
        state = {"used_files": [], "presets_created": []}
        save_state(state)
        print(f"Cleared {removed_presets} presets, {removed_samples} sample files.")
        print("State reset.")
        return

    if args.reset:
        state = {"used_files": [], "presets_created": []}
        save_state(state)
        print("State reset. All sample tracking cleared.")

    if args.list_used:
        if not state["used_files"]:
            print("No samples used yet.")
        else:
            print(f"{len(state['used_files'])} samples used:")
            for f in state["used_files"]:
                print(f"  {f}")
        return

    # Ensure output dirs exist
    GYRO_SAMPLES.mkdir(parents=True, exist_ok=True)

    used_files = set(state["used_files"])
    count = args.count
    # Cycle through recipes if count exceeds recipe list length
    recipes = [RECIPES[i % len(RECIPES)] for i in range(count)]
    created = 0

    # Base seed index from total presets ever created (deterministic across runs)
    name_seed_base = len(state.get("presets_created", []))
    used_names = set()

    print(f"Generating {len(recipes)} instrument presets...")
    print(f"  Sononym DB: {SONONYM_DB}")
    print(f"  Gyro dir:   {GYRO_DIR}")
    print(f"  Used samples (prior): {len(used_files)}")
    print()

    for ri, slot_types in enumerate(recipes):
        recipe_name = generate_preset_name(name_seed_base + ri, used_names)
        used_names.add(recipe_name)
        print(f"── {recipe_name} ──")

        # Gather samples for each slot
        slot_data = []  # [(mapping_json, src_path, slot_type), ...]
        failed = False

        for i, slot_type in enumerate(slot_types):
            candidates = find_samples_for_slot(slot_type, used_files, count=3)
            if not candidates:
                print(f"  [!] Library exhausted — no samples left. Skipping preset.")
                failed = True
                break

            # Pick the top candidate
            pick = candidates[0]
            src_path = SAMPLES_LIB / pick["filename"]

            if not src_path.exists():
                print(f"  [!] File missing: {src_path}. Trying next candidate...")
                if len(candidates) > 1:
                    pick = candidates[1]
                    src_path = SAMPLES_LIB / pick["filename"]
                else:
                    failed = True
                    break

            display_name = make_display_name(pick["filename"])
            root_key = pick.get("base_note", 60) or 60
            # Clamp rootKey to valid MIDI range
            root_key = max(0, min(127, round(root_key)))

            print(f"  s{i+1} [{slot_type:10s}]: {display_name}")
            print(f"       {Path(pick['filename']).name[:60]}")
            print(f"       note={root_key}  len={pick.get('length', 0):.1f}s  bright={pick.get('brightness', 0):.2f}  harm={pick.get('harmonicity', 0):.2f}")

            if args.dry_run:
                slot_data.append(None)
            else:
                mapping_json = import_sample(src_path, display_name, root_key)
                slot_data.append((mapping_json, src_path, slot_type))

            # Mark as used
            used_files.add(pick["filename"])

        if failed:
            print()
            continue

        if args.dry_run:
            print(f"  [dry-run] Would create: {CM_FOLDER}/{recipe_name}.json\n")
            continue

        # Build sound slots
        sound_slots = [
            build_sound_slot(sd[0], sd[1], sd[2]) for sd in slot_data
        ]

        # Pick a chord progression (rotate through bank)
        chords = CHORD_BANKS[created % len(CHORD_BANKS)]

        # Build and write the instrument preset
        instrument = build_instrument(recipe_name, CM_FOLDER, sound_slots, chords)
        out_dir = GYRO_PRESETS / "instrument" / CM_FOLDER
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{recipe_name}.json"

        with open(out_path, "w") as f:
            json.dump(instrument, f, indent=2)

        state["presets_created"].append(str(out_path))
        created += 1
        print(f"  -> {out_path.relative_to(GYRO_DIR)}\n")

    # Save state
    state["used_files"] = sorted(used_files)
    save_state(state)

    print(f"Done. {created} presets created.")
    print(f"Total samples tracked: {len(used_files)}")


if __name__ == "__main__":
    main()
