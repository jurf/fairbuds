"""Regenerate the built-in presets with a full preamp sweep or a fast joint fit."""

import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

import numpy as np
import yaml
from autoeq.constants import DEFAULT_BIQUAD_OPTIMIZATION_F_STEP
from autoeq.frequency_response import FrequencyResponse
from autoeq.peq import PEQ, OptimizationFinished, OptimizationHistory
from matplotlib import use
from scipy.optimize import fmin_slsqp
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
AUTOEQ_DIR = Path(ROOT, "AutoEq")
MEASUREMENTS_DIR = Path(ROOT, "measurements")
SIGNATURES_DIR = Path(ROOT, "signatures")
TARGETS_DIR = Path(ROOT, "targets")
PEX_DIR = Path(ROOT, "pex")
DATA_JSON = Path(ROOT, "web", "data.json")

MIN_PREAMP = -6
MAX_PREAMP = 3
STEP = 0.1

# Compromise between 44.1 and 48kHz; the earbuds support both
FS = 46000
DEVICE_PREAMP = -5.0
Q_SCALE = 10
GAIN_SCALE = 10
TREBLE_TAPER_START = 10000

# Personal preferences
# --------------------
BASS_BOOST = 0
TREBLE_BOOST = 0

# Measurements on the Brüel & Kjaer 5128
TARGET_5128 = Path(AUTOEQ_DIR, "targets", "JM-1 with Harman treble filter.csv")
BASS_BOOST_5128 = 6.5  # AutoEq default
# TARGET_5128 = Path(TARGETS_DIR, "SoundGuys Headphone Preference Curve.csv")
# BASS_BOOST_5128 = 0
TREBLE_BOOST_5128 = 0
# TARGET_5128 = Path(TARGETS_DIR, "listener JM-1.csv")
# BASS_BOOST_5128 = 6
# TREBLE_BOOST_5128 = 2

# Measurements on the 711
TARGET_711 = Path(AUTOEQ_DIR, "targets", "AutoEq in-ear.csv")
BASS_BOOST_711 = 8  # AutoEq default

AVERAGE_5128_CONFIG = {
    "measurement": "RTINGS and SoundGuys average (main eq, ANC Off)",
    "signature": "main.csv",
    "target": TARGET_5128,
    "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
}

CONFIGS = {
    "presets/soundguys": {
        "measurement": "SoundGuys (main eq, ANC Off)",
        "signature": "main.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
    },
    "presets/rtings": {
        "measurement": "RTINGS (main eq, ANC Off)",
        "signature": "main.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
        "recommended": True,
    },
    "presets/5128_avg": AVERAGE_5128_CONFIG,
    "presets/dhrme": {
        "measurement": "DHRME (studio eq, ANC Off)",
        "signature": "studio.csv",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
    },
    "presets/dhrme_anc": {
        "measurement": "DHRME (studio eq, ANC On)",
        "signature": "studio.csv",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
    },
    "presets_app/soundguys": {
        "measurement": "SoundGuys (main eq, ANC Off)",
        "signature": "main.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
        "is_app": True,
    },
    "presets_app/rtings": {
        "measurement": "RTINGS (main eq, ANC Off)",
        "signature": "main.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
        "is_app": True,
    },
    "presets_app/5128_avg": {**AVERAGE_5128_CONFIG, "is_app": True},
    "presets_app/dhrme": {
        "measurement": "DHRME (studio eq, ANC Off)",
        "signature": "studio.csv",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
        "is_app": True,
    },
    "presets_app/dhrme_anc": {
        "measurement": "DHRME (studio eq, ANC On)",
        "signature": "studio.csv",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
        "is_app": True,
    },
}


def load_preset_entries() -> dict:
    entries = {}
    seen: dict = {"presets": set(), "presets_app": set()}
    for config_key, config in CONFIGS.items():
        folder, stem = config_key.split("/", 1)
        filename = stem + ".txt"
        entry: dict = {"name": filename}
        if config.get("recommended"):
            entry["recommended"] = True
        entries[config_key] = entry
        seen[folder].add(filename)

    # Any extra .txt files not covered by CONFIGS
    for folder in ("presets", "presets_app"):
        for txt_path in sorted(Path(ROOT, folder).glob("*.txt")):
            if txt_path.name not in seen[folder]:
                key = f"{folder}/_extra_{txt_path.stem}"
                entries[key] = {
                    "name": txt_path.name,
                    "text": txt_path.read_text().strip(),
                }
    return entries


def write_preset_data(entries) -> None:
    data: dict = {"presets": [], "presets_app": []}
    for key, entry in entries.items():
        folder = key.split("/", 1)[0]
        data[folder].append(entry)
    tmp = DATA_JSON.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(DATA_JSON)


def prepare_response(config):
    measurement = config["measurement"]
    response = FrequencyResponse.read_csv(MEASUREMENTS_DIR / f"{measurement}.csv")
    target = FrequencyResponse.read_csv(config["target"])
    target.interpolate()
    target.center()

    signature = None
    if "signature" in config:
        signature = FrequencyResponse.read_csv(SIGNATURES_DIR / config["signature"])
        if len(signature.error):
            signature.raw = signature.error
        signature.interpolate()
        signature.center()

    response.process(
        target=target,
        min_mean_error=True,
        sound_signature=signature,
        sound_signature_smoothing_window_size=0,
        fs=FS,
        bass_boost_gain=config["bass_boost"],
        treble_boost_gain=TREBLE_BOOST,
        max_gain=16,
    )
    return response


class Fit(NamedTuple):
    preamp: float
    loss: float
    peq: PEQ


class FairbudsPEQ(PEQ):
    """Fit the measured correction point by point, with less weight in the top octave."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        in_range = (self._min_f <= self.f) & (self.f < self._max_f)
        self.weights = in_range.astype(float)
        if self._max_f > TREBLE_TAPER_START:
            # Keep each treble point in the loss so peaks cannot hide in an average.
            self.weights *= np.interp(
                np.log(self.f),
                np.log([TREBLE_TAPER_START, self._max_f]),
                [1.0, 0.0],
            )
        if not in_range.any():
            raise ValueError(
                "No response frequencies in the optimizer's frequency range"
            )
        self.weights /= self.weights.sum()
        self.fixed_preamp = None

    def _optimizer_loss(self, params, parse=True):
        if parse:
            self._parse_optimizer_params(params)
        residual = self.fr - self.target
        self.preamp = self.fixed_preamp
        if self.preamp is None:
            offset = np.dot(self.weights, residual)
            self.preamp = float(np.clip(offset, MIN_PREAMP, MAX_PREAMP))
        mse = np.dot(self.weights, np.square(residual - self.preamp))
        return np.sqrt(mse + sum(filt.sharpness_penalty for filt in self.filters))

    def _callback(self, params):
        self._parse_optimizer_params(params)
        super()._callback(params)

    def fit(self, starting_offset=0.0, initial_params=None, fixed_preamp=None):
        self.fixed_preamp = fixed_preamp
        bounds = self._init_optimizer_bounds()
        if not bounds:
            loss = self._optimizer_loss(None, parse=False)
            return Fit(self.preamp, loss, self)

        if initial_params is None:
            target = self.target
            self.target = target + starting_offset
            try:
                initial_params = self._init_optimizer_params()
            finally:
                self.target = target

        self.history = OptimizationHistory()
        try:
            params = fmin_slsqp(
                self._optimizer_loss,
                initial_params,
                bounds=bounds,
                callback=self._callback,
                iter=500,
                iprint=0,
            )
        except OptimizationFinished:
            params = self.history.params[np.argmin(self.history.loss)]
        loss = self._optimizer_loss(params)
        if self.history.loss:
            best_index = np.argmin(self.history.loss)
            if self.history.loss[best_index] < loss:
                loss = self._optimizer_loss(self.history.params[best_index])
        return Fit(self.preamp, loss, self)


def grid_tick(value, scale, lower, upper):
    """Round to a grid value inside the configured bounds."""
    first = int(np.ceil(round(lower * scale, 8)))
    last = int(np.floor(round(upper * scale, 8)))
    if first > last:
        raise ValueError(f"No value at step {1 / scale:g} in [{lower}, {upper}]")
    return min(max(round(value * scale), first), last)


def score_rounded_gains(peq):
    """Round the gains and recompute the offset for that response."""
    for filt in peq.filters:
        if filt.optimize_gain:
            tick = grid_tick(filt.gain, GAIN_SCALE, filt.min_gain, filt.max_gain)
        else:
            tick = round(filt.gain * GAIN_SCALE)
        filt.gain = tick / GAIN_SCALE
    peq.fixed_preamp = None
    loss = peq._optimizer_loss(None, parse=False)
    return Fit(peq.preamp, loss, peq)


def refine_on_grid(fit, new_eq):
    """Snap Q and refit the gains while trying adjacent Q ticks."""
    filters = fit.peq.filters
    frequencies = [
        grid_tick(filt.fc, 1, filt.min_fc, filt.max_fc)
        if filt.optimize_fc
        else round(filt.fc)
        for filt in filters
    ]
    q_ticks = [
        grid_tick(filt.q, Q_SCALE, filt.min_q, filt.max_q)
        if filt.optimize_q
        else round(filt.q * Q_SCALE)
        for filt in filters
    ]

    def refit(ticks, gains):
        peq = new_eq()
        for filt, fc, tick, gain in zip(peq.filters, frequencies, ticks, gains):
            filt.fc, filt.q, filt.gain = fc, tick / Q_SCALE, gain
            filt.optimize_fc = filt.optimize_q = False
        params = [filt.gain for filt in peq.filters if filt.optimize_gain]
        rounded_seed = score_rounded_gains(peq)
        seed_gains = [filt.gain for filt in peq.filters]
        peq.fit(initial_params=params)
        refit_result = score_rounded_gains(peq)
        if refit_result.loss <= rounded_seed.loss:
            return refit_result
        for filt, gain in zip(peq.filters, seed_gains):
            filt.gain = gain
        return score_rounded_gains(peq)

    gains = [filt.gain for filt in filters]
    best = refit(q_ticks, gains)
    for _ in range(3):
        start_loss = best.loss
        for i, filt in enumerate(filters):
            if not filt.optimize_q:
                continue
            best_tick = q_ticks[i]
            gains = [band.gain for band in best.peq.filters]
            for tick in (q_ticks[i] - 1, q_ticks[i] + 1):
                if not filt.min_q <= tick / Q_SCALE <= filt.max_q:
                    continue
                trial_ticks = q_ticks.copy()
                trial_ticks[i] = tick
                trial = refit(trial_ticks, gains)
                if trial.loss < best.loss:
                    best, best_tick = trial, tick
            q_ticks[i] = best_tick
        if best.loss == start_loss:
            break
    return best


def fit_preamp(response, eq_config, mode="full"):
    target = FrequencyResponse(
        name="optimizer",
        frequency=response.frequency,
        equalization=response.equalization,
    )
    target.interpolate(f_step=DEFAULT_BIQUAD_OPTIMIZATION_F_STEP)
    joint_config = deepcopy(eq_config)
    optimizer = joint_config.setdefault("optimizer", {})
    if optimizer.get("min_std") is None:
        # AutoEq treats null as its default early-stopping threshold.
        optimizer["min_std"] = 0

    def new_eq(config=joint_config):
        return FairbudsPEQ.from_dict(
            config, target.frequency, FS, target=target.equalization
        )

    peq = new_eq()
    fits = [peq.fit()]
    if any(filt.optimize_fc or filt.optimize_q for filt in peq.filters):
        # Free frequencies or Q can lead the solver to different local minima.
        for offset in (MIN_PREAMP, MAX_PREAMP):
            fits.append(new_eq().fit(starting_offset=offset))

    if mode == "full":
        # Honor AutoEq's configured stopping threshold on the coarse sweep.
        sweep_config = deepcopy(eq_config)
        steps = round((MAX_PREAMP - MIN_PREAMP) / STEP)
        sweep = min(
            (
                new_eq(sweep_config).fit(starting_offset=offset, fixed_preamp=offset)
                for offset in np.linspace(MIN_PREAMP, MAX_PREAMP, steps + 1)
            ),
            key=lambda fit: fit.loss if np.isfinite(fit.loss) else np.inf,
        )
        if np.isfinite(sweep.loss):
            fits.append(sweep)
            history = sweep.peq.history
            if history is not None and history.params:
                seed = history.params[np.argmin(history.loss)]
                fits.append(new_eq().fit(initial_params=seed))

    candidates = (refine_on_grid(fit, new_eq) for fit in fits if np.isfinite(fit.loss))
    best = min(
        (fit for fit in candidates if np.isfinite(fit.loss)),
        key=lambda fit: fit.loss,
        default=None,
    )
    if best is None:
        raise ValueError(f"No valid parametric EQ fit for {response.name}")
    # Evaluate the exported filters directly for the results CSV and plot.
    exported = PEQ.from_dict(best.peq.to_dict(), response.frequency, FS)
    response.parametric_eq = exported.fr
    return best.preamp, best.loss, [best.peq]


def write_parametric_eq(path, peq):
    types = {"PEAKING": "PK", "LOW_SHELF": "LSC", "HIGH_SHELF": "HSC"}
    lines = [f"Preamp: {-peq.max_gain:.1f} dB"]
    for i, filt in enumerate(peq.to_dict()["filters"], 1):
        lines.append(
            f"Filter {i}: ON {types[filt['type']]} Fc {filt['fc']:.0f} Hz "
            f"Gain {filt['gain']:.1f} dB Q {filt['q']:.1f}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def peak_device_gain(peq):
    """Measure the exported filters' peak gain with the firmware preamp applied."""
    frequencies = np.r_[0, np.geomspace(1, peq.fs / 2, 8192)]
    exported = PEQ.from_dict(peq.to_dict(), frequencies, peq.fs)
    return float(exported.max_gain + DEVICE_PREAMP)


def optimise_preamp(config, mode):
    use("Agg")
    measurement = config["measurement"]
    is_app = config.get("is_app", False)
    pex_config = PEX_DIR / ("fairbuds_app.yaml" if is_app else "fairbuds.yaml")
    eq_config = yaml.safe_load(pex_config.read_text())
    response = prepare_response(config)
    preamp, loss, peqs = fit_preamp(response, eq_config, mode)
    device_gain = peak_device_gain(peqs[0])

    results_dir = ROOT / ("results_app" if is_app else "results") / measurement
    results_dir.mkdir(parents=True, exist_ok=True)
    eq_path = results_dir / f"{measurement} ParametricEQ.txt"
    csv_path = results_dir / f"{measurement}.csv"
    response.write_eqapo_graphic_eq(
        results_dir / f"{measurement} GraphicEQ.txt", preamp=preamp
    )
    write_parametric_eq(eq_path, peqs[0])
    response.write_csv(csv_path)
    response.plot(
        show_fig=False, close_fig=True, file_path=results_dir / f"{measurement}.png"
    )
    readme_path = results_dir / "README.md"
    response.write_readme(readme_path, parametric_peqs=peqs)
    with readme_path.open("a", encoding="utf-8") as readme:
        readme.write(
            "\n### Fairbuds gain\n\n"
            f"The custom preset applies a fixed {DEVICE_PREAMP:g} dB preamp. "
            f"The modeled peak gain with that preamp is {device_gain:+.2f} dB.\n"
        )

    # Use the same rounded response values as the results CSV.
    saved = FrequencyResponse.read_csv(csv_path)
    residual = FrequencyResponse(
        name=measurement,
        frequency=saved.frequency,
        raw=saved.error_smoothed + saved.parametric_eq - preamp,
    )
    residual.write_csv(results_dir / f"{measurement} fine-tuning.csv")
    freqs = np.geomspace(20, 20000, 512)
    target = np.interp(freqs, saved.frequency, saved.equalization)
    target_values = [round(float(v), 2) for v in target]
    return preamp, loss, eq_path.read_text(), target_values, device_gain


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("full", "fast"),
        default="full",
        help="full searches the preamp grid and refines the winner; fast uses only joint fits",
    )
    args = parser.parse_args()
    entries = load_preset_entries()
    results = {}
    presets = {}
    workers = min(len(CONFIGS), max(1, (os.cpu_count() or 1) - 3))
    with ProcessPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(optimise_preamp, config, args.mode): name
            for name, config in CONFIGS.items()
        }
        for future in tqdm(as_completed(futures), total=len(futures), unit="preset"):
            name = futures[future]
            preamp, loss, preset_text, target, device_gain = future.result()
            results[name] = (preamp, loss, device_gain)
            presets[name] = preset_text
            entries[name].update(text=preset_text.strip(), preamp=preamp, target=target)

    for name, preset_text in presets.items():
        preset_path = ROOT / f"{name}.txt"
        preset_path.parent.mkdir(parents=True, exist_ok=True)
        preset_path.write_text(preset_text)
    write_preset_data(entries)

    print("=== Results ===")
    for name in CONFIGS:
        preamp, loss, device_gain = results[name]
        print(
            f"  {name}: target offset={preamp:.3f} dB, loss={loss:.4f}, "
            f"peak on Fairbuds={device_gain:+.2f} dB"
        )


if __name__ == "__main__":
    main()
