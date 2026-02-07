# Gyro

Preset generator for the [10K Gyro](https://10kplugins.com/) synth plugin. Queries a [Sononym](https://www.sononym.net/) analysis database to intelligently select samples and assemble complete, playable instrument presets.

## Features

- **Sononym-powered sample selection** — queries Sononym's DuckDB analysis database to find samples by category, brightness, harmonicity, pitch confidence, and length
- **9 slot types** — Pad, Keys, Lead, Bass, Pluck, Synth, Vocal, Percussion, FX — each with tailored search filters and envelope/FX templates
- **10 instrument recipes** — predefined multi-slot combinations (e.g. Pad+Pad+Keys+Vocal) that produce cohesive presets across categories
- **Deterministic naming** — generates unique two-word preset names (`seldom_music`, `hollow_tide`, etc.) using seeded hashing, collision-free across runs
- **Used-sample tracking** — persistent state ensures no sample is reused across sessions; run `--reset` to clear
- **Full preset scaffolding** — writes complete Gyro instrument JSON including ADSR envelopes, filters, chorus, compressor, EQ, wavetable modulation, chord sets, pattern sequencer, FX chain, and modulation routing
- **5 chord progressions** — rotating bank of 7-chord minor progressions (Am, Cm, Em, Fm, Dm) auto-assigned to presets
- **Sample import pipeline** — copies WAVs into Gyro's sample directory and generates matching metadata JSON with root key, zone mapping, and playback settings
- **Directory deduplication** — avoids picking multiple samples from the same source folder for variety
- **Dry-run mode** — preview sample selections without writing any files

## Requirements

- Python 3.8+
- [DuckDB CLI](https://duckdb.org/) (`brew install duckdb`)
- A Sononym analysis database (`sononym.db`) in your samples library
- 10K Gyro installed with its user directory at `~/Documents/10K/Gyro`

## Usage

```
python3 generate.py              # Generate 10 instrument presets
python3 generate.py --count 5    # Generate 5 instrument presets
python3 generate.py --reset      # Clear used-sample tracking and regenerate
python3 generate.py --dry-run    # Preview selections without writing files
python3 generate.py --list-used  # Show all previously used samples
```

## How it works

1. Queries `sononym.db` for one-shot samples matching each slot type's criteria (category, length, brightness, harmonicity)
2. Scores candidates by pitch confidence, category strength, and harmonicity
3. Deduplicates by parent directory to ensure variety
4. Copies selected WAVs into Gyro's sample directory with metadata
5. Assembles a complete instrument preset JSON with 4 sound slots, envelope settings, FX chain, chord set, and modulation routing
6. Tracks all used samples in `state.json` to avoid repeats on subsequent runs
