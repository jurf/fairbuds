"""Regenerate the built-in presets with a full preamp sweep or a fast joint fit."""

import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from typing import NamedTuple

import numpy as np
import yaml
from autoeq.constants import DEFAULT_BIQUAD_OPTIMIZATION_F_STEP
from autoeq.frequency_response import FrequencyResponse
from autoeq.peq import OptimizationFinished, OptimizationHistory, PEQ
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
FS = 44100

# Personal preferences
# --------------------
# Perhaps my seal is worse than average as all measurements show a pretty
# accurate bass response, but I hear a reduced bass response compared to my
# equalised Sennheiser HD 560s. Might need less with smaller tips or with foam
# tips?
BASS_BOOST = 4
# The headphones cannot really produce sound above 16kHz, and it's not like we
# can save the treble anyway
TREBLE_BOOST = -4

# Measurements on the Brüel & Kjaer 5128
# TARGET_5128 = Path(AUTOEQ_DIR, "targets", "JM-1 with Harman treble filter.csv")
# BASS_BOOST_5128 = 6.5
TARGET_5128 = Path(TARGETS_DIR, "SoundGuys Headphone Preference Curve.csv")
BASS_BOOST_5128 = 0
TREBLE_BOOST_5128 = 0
# TARGET_5128 = Path(TARGETS_DIR, "listener JM-1.csv")
# BASS_BOOST_5128 = 6
# TREBLE_BOOST_5128 = 2

# Measurements on the 711
TARGET_711 = Path(AUTOEQ_DIR, "targets", "AutoEq in-ear.csv")
BASS_BOOST_711 = 8

CONFIGS = {
    "presets/soundguys": {
        "measurement": "SoundGuys (main eq, ANC Off)",
        "signature": "reconstructed.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
        "recommended": True,
    },
    "presets/rtings": {
        "measurement": "RTINGS (main eq, ANC Off)",
        "signature": "reconstructed.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
    },
    "presets/dhrme": {
        "measurement": "DHRME (studio eq, ANC Off)",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
    },
    "presets/dhrme_anc": {
        "measurement": "DHRME (studio eq, ANC On)",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
    },
    "presets_app/soundguys": {
        "measurement": "SoundGuys (main eq, ANC Off)",
        "signature": "reconstructed.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
        "is_app": True,
    },
    "presets_app/rtings": {
        "measurement": "RTINGS (main eq, ANC Off)",
        "signature": "reconstructed.csv",
        "target": TARGET_5128,
        "bass_boost": BASS_BOOST_5128 + BASS_BOOST,
        "is_app": True,
    },
    "presets_app/dhrme": {
        "measurement": "DHRME (studio eq, ANC Off)",
        "target": TARGET_711,
        "bass_boost": BASS_BOOST_711 + BASS_BOOST,
        "is_app": True,
    },
    "presets_app/dhrme_anc": {
        "measurement": "DHRME (studio eq, ANC On)",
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


class JointPEQ(PEQ):
    """Fit the preamp offset analytically at each filter evaluation."""

    def _optimizer_loss(self, params, parse=True):
        if parse:
            self._parse_optimizer_params(params)
        target = self.target
        residual = self.fr - target
        # Match AutoEq's treatment of frequencies above 10 kHz.
        residual[self._10k_ix:] = residual[self._10k_ix:].mean()
        offset = residual[self._min_f_ix:self._max_f_ix].mean()
        self.preamp = float(np.clip(offset, MIN_PREAMP, MAX_PREAMP))
        self.target = target + self.preamp
        try:
            return super()._optimizer_loss(params, parse=False)
        finally:
            self.target = target

    def _callback(self, params):
        self._parse_optimizer_params(params)
        super()._callback(params)

    def fit(self, starting_offset=0.0, initial_params=None):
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


def sweep_preamp(response, eq_config):
    best = None
    steps = int(round((MAX_PREAMP - MIN_PREAMP) / STEP, 8))
    # Older local AutoEq patches may still print each trial loss.
    with open(os.devnull, "w") as log, redirect_stdout(log):
        for i in range(steps + 1):
            preamp = round(MIN_PREAMP + i * STEP, 8)
            # AutoEq fills in filter defaults in place.
            (peq,) = response.optimize_parametric_eq(deepcopy(eq_config), FS, preamp=preamp)
            loss = peq._optimizer_loss(None, parse=False)
            if np.isfinite(loss) and (best is None or loss < best.loss):
                best = Fit(preamp, loss, peq)
    if best is None:
        raise ValueError(f"No valid parametric EQ fit for {response.name}")
    return best


def exported_loss(fit, target, eq_config):
    """Score the filter values at the precision written by AutoEq."""
    config = fit.peq.to_dict()
    config["optimizer"] = eq_config.get("optimizer", {})
    for filt in config["filters"]:
        filt["fc"] = float(f"{filt['fc']:.0f}")
        filt["gain"] = float(f"{filt['gain']:.1f}")
        filt["q"] = float(f"{filt['q']:.2f}")
    exported = PEQ.from_dict(
        config, target.frequency, FS, target=target.equalization + fit.preamp
    )
    return exported._optimizer_loss(None, parse=False)


def fit_preamp(response, eq_config, mode="full"):
    target = FrequencyResponse(
        name="optimizer", frequency=response.frequency, equalization=response.equalization
    )
    target.interpolate(f_step=DEFAULT_BIQUAD_OPTIMIZATION_F_STEP)
    joint_config = deepcopy(eq_config)
    optimizer = joint_config.setdefault("optimizer", {})
    if optimizer.get("min_std") is None:
        # AutoEq treats null as its default early-stopping threshold.
        optimizer["min_std"] = 0

    def new_joint_eq():
        return JointPEQ.from_dict(joint_config, target.frequency, FS, target=target.equalization)

    peq = new_joint_eq()
    fits = [peq.fit(starting_offset=float(np.clip(0, MIN_PREAMP, MAX_PREAMP)))]
    if any(filt.optimize_fc or filt.optimize_q for filt in peq.filters):
        # Free frequencies or Q can lead the solver to different local minima.
        for offset in (MIN_PREAMP, MAX_PREAMP):
            fits.append(new_joint_eq().fit(starting_offset=offset))

    if mode == "full":
        sweep = sweep_preamp(response, eq_config)
        fits.append(sweep)
        if sweep.peq.history is not None:
            history = sweep.peq.history
            if history.params:
                seed = history.params[np.argmin(history.loss)]
                fits.append(new_joint_eq().fit(initial_params=seed))

    winner = min(
        ((exported_loss(fit, target, eq_config), fit) for fit in fits if np.isfinite(fit.loss)),
        key=lambda scored: scored[0],
        default=None,
    )
    if winner is None:
        raise ValueError(f"No valid parametric EQ fit for {response.name}")
    loss, best = winner
    curve = FrequencyResponse(name="PEQ", frequency=best.peq.f, raw=best.peq.fr)
    curve.interpolate(f=response.frequency)
    response.parametric_eq = curve.raw
    return best.preamp, loss, [best.peq]


def optimise_preamp(config, mode):
    use("Agg")
    measurement = config["measurement"]
    is_app = config.get("is_app", False)
    pex_config = PEX_DIR / ("fairbuds_app.yaml" if is_app else "fairbuds.yaml")
    eq_config = yaml.safe_load(pex_config.read_text())
    response = prepare_response(config)
    preamp, loss, peqs = fit_preamp(response, eq_config, mode)

    results_dir = ROOT / ("results_app" if is_app else "results") / measurement
    results_dir.mkdir(parents=True, exist_ok=True)
    eq_path = results_dir / f"{measurement} ParametricEQ.txt"
    csv_path = results_dir / f"{measurement}.csv"
    response.write_eqapo_graphic_eq(
        results_dir / f"{measurement} GraphicEQ.txt", preamp=preamp
    )
    response.write_eqapo_parametric_eq(eq_path, peqs)
    response.write_csv(csv_path)
    response.plot(
        show_fig=False, close_fig=True, file_path=results_dir / f"{measurement}.png"
    )
    response.write_readme(results_dir / "README.md", parametric_peqs=peqs)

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
    return preamp, loss, eq_path.read_text(), [round(float(v), 2) for v in target]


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
            preamp, loss, preset_text, target = future.result()
            results[name] = (preamp, loss)
            presets[name] = preset_text
            entries[name].update(text=preset_text.strip(), preamp=preamp, target=target)

    for name, preset_text in presets.items():
        preset_path = ROOT / f"{name}.txt"
        preset_path.parent.mkdir(parents=True, exist_ok=True)
        preset_path.write_text(preset_text)
    write_preset_data(entries)

    print("=== Results ===")
    for name in CONFIGS:
        preamp, loss = results[name]
        print(f"  {name}: preamp={preamp:.3f} dB, loss={loss:.4f}")


if __name__ == "__main__":
    main()
