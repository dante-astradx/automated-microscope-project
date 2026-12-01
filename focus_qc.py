"""Real-time focus QC for 20x z-stacks.

The Motor class calls ``check_focus_qc`` after a z-stack is captured. It returns
(in_focus, threshold_score, laplacian_max, tenengrad_max, peak_prominence_score,
roi_z_spread_um). It replaces ``analysis.check_focus``.

The processing reproduces, step for step, the pipeline that produced the linear
model's training features (``pipeline/`` version 0.2.0, described in
focus_qc_plan.md). Any change here changes the metrics and therefore the
threshold, so change it only after validating against the reference stack.

Pixel format on the Pi (checked against real files, 2026-11):
  * camera: SRGGB12 (12-bit raw Bayer RGGB), see camera_zmq.py
  * stored TIFFs: float32 holding 12-bit native codes (max ~1468), 3040 x 4064
  * correction images (no-slide / no-light): same format, 100-frame means
"""

import glob
import json
import os

import numpy as np
import tifffile
from scipy import ndimage

PIPELINE_VERSION = "0.2.0"

MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "focus_qc_model.json")

# --- Constants copied exactly from the training pipeline (plan section 9) ---

# Stored values are divided by this before flat-field correction. WHY THIS IS
# KEPT: the training pipeline divides every input by 16 (pipeline/correction.py
# lines 96-100, STORAGE_FACTOR = 16), assuming the stored TIFFs are 16-bit
# left-aligned words. The Pi's TIFFs are NOT shifted (max ~1468, not ~65520).
# The ratio (raw - dark) / (bright - dark) is scale-invariant, so the division
# does not change the corrected image itself. It DOES change one absolute
# threshold: MIN_DENOMINATOR_NATIVE is applied after the division, so 3.0 native
# codes here means 48 stored codes. We keep the division so the pixel validity
# mask, and therefore every metric, matches the training features exactly.
# Do not remove it without retraining or re-validating against the reference.
STORAGE_FACTOR = 16.0

FULL_SCALE = 4095.0
EPSILON = 1e-8
MIN_DENOMINATOR_NATIVE = 3.0       # applied after the /16 division (see above)
SATURATION_FRACTION = 0.99
CROP_RIGHT = 10                    # last 10 columns removed (correction.py line 109)
SLICES_PER_STACK = 21
NORM_REFERENCE_SLICES = (13, 14, 15)  # zero-based
NORM_LOW_PERCENTILE = 1.0
NORM_HIGH_PERCENTILE = 99.0
MAD_SCALE = 1.4826
MAD_FLOOR = 1e-12
PEAK_Z_BAD = 1.0
PEAK_Z_GOOD = 3.0
ROI_GRID = 3
ROI_BORDER_FRACTION = 0.05
ROI_VALID_FRACTION = 0.5
ROI_CONTRAST_FLOOR = 0.0
MASK_DILATION = np.ones((3, 3), dtype=bool)


# ---------------------------------------------------------------------------
# Input loading
# ---------------------------------------------------------------------------

def list_stack_tifs(folder):
    """Return the 21 slice paths in sorted order, or raise ValueError.

    Skips macOS '._' sidecar files. Any count other than 21 is rejected before
    any image is read.
    """
    tifs = sorted(
        p for p in glob.glob(os.path.join(str(folder), "*.tif"))
        if not os.path.basename(p).startswith("._")
    )
    if len(tifs) != SLICES_PER_STACK:
        raise ValueError(f"expected {SLICES_PER_STACK} tif files in {folder}, found {len(tifs)}")
    return tifs


def load_native(path):
    """Read a stored TIFF and divide by STORAGE_FACTOR (see the constant above)."""
    return tifffile.imread(path).astype(np.float64) / STORAGE_FACTOR


# ---------------------------------------------------------------------------
# Step 1: flat-field correction and validity mask (plan section 3)
# ---------------------------------------------------------------------------

def flat_field_correct(raw_native, bright_native, dark_native):
    """Return (corrected, valid_mask), both cropped by CROP_RIGHT columns.

    corrected = (raw - dark) / max(bright - dark, EPSILON) * FULL_SCALE, clipped
    to [0, FULL_SCALE]. A pixel is valid only if all inputs are finite, the
    flat-field denominator is at least MIN_DENOMINATOR_NATIVE, and no input is
    at or above the saturation level.
    """
    denom = bright_native - dark_native
    with np.errstate(divide="ignore", invalid="ignore"):
        corrected = (raw_native - dark_native) / np.maximum(denom, EPSILON) * FULL_SCALE
    corrected = np.clip(corrected, 0.0, FULL_SCALE)

    sat = SATURATION_FRACTION * FULL_SCALE
    finite = np.isfinite(raw_native) & np.isfinite(bright_native) & np.isfinite(dark_native)
    valid = (
        finite
        & (denom >= MIN_DENOMINATOR_NATIVE)
        & (raw_native < sat)
        & (bright_native < sat)
        & (dark_native < sat)
    )

    corrected = corrected[:, :-CROP_RIGHT]
    valid = valid[:, :-CROP_RIGHT]
    return corrected, valid


# ---------------------------------------------------------------------------
# Step 2: green channel (plan section 4)
# ---------------------------------------------------------------------------

def extract_green(corrected, valid):
    """Return (green, green_valid) at half resolution for an RGGB mosaic.

    g1 = even row, odd column; g2 = odd row, even column; green = mean(g1, g2).
    A green pixel is valid only if both contributing sites are valid.
    """
    h, w = corrected.shape
    h2, w2 = h - (h % 2), w - (w % 2)
    mosaic = corrected[:h2, :w2]
    mask = valid[:h2, :w2]

    g1 = mosaic[0::2, 1::2]
    g2 = mosaic[1::2, 0::2]
    m1 = mask[0::2, 1::2]
    m2 = mask[1::2, 0::2]

    green = (g1 + g2) / 2.0
    green_valid = m1 & m2
    return green, green_valid


# ---------------------------------------------------------------------------
# Step 3: stack-wide normalization (plan section 5)
# ---------------------------------------------------------------------------

def normalization_stats(green_stack, valid_stack):
    """Return (p_low, p_high): medians over the reference slices of the 1st and 99th percentiles.

    Raises ValueError if the statistics are not finite or p_high <= p_low
    (blank reference slices).
    """
    lows, highs = [], []
    for i in NORM_REFERENCE_SLICES:
        vals = green_stack[i][valid_stack[i]]
        if vals.size == 0:
            raise ValueError(f"reference slice {i} has no valid pixels")
        lows.append(np.percentile(vals, NORM_LOW_PERCENTILE))
        highs.append(np.percentile(vals, NORM_HIGH_PERCENTILE))
    p_low = float(np.median(lows))
    p_high = float(np.median(highs))
    if not (np.isfinite(p_low) and np.isfinite(p_high)) or p_high <= p_low:
        raise ValueError(f"invalid normalization: p_low={p_low}, p_high={p_high}")
    return p_low, p_high


def normalize(green, p_low, p_high):
    """Apply the shared affine transform and clip to [0, 1]."""
    return np.clip((green - p_low) / (p_high - p_low), 0.0, 1.0)


# ---------------------------------------------------------------------------
# Step 4: per-slice sharpness curves (plan section 6)
# ---------------------------------------------------------------------------

def _dilated_invalid(valid):
    """Mask of kernel outputs to exclude: invalid pixels dilated by one 3x3 footprint."""
    if valid.all():
        return np.zeros_like(valid, dtype=bool)
    return ndimage.binary_dilation(~valid, structure=MASK_DILATION)


def laplacian_curve_slice(img, valid):
    """Variance of the Laplacian response over valid pixels (plan 6.2)."""
    resp = ndimage.laplace(img, mode="nearest")
    keep = ~_dilated_invalid(valid)
    vals = resp[keep]
    return float(np.var(vals)) if vals.size else float("nan")


def tenengrad_curve_slice(img, valid):
    """Mean of Gx^2 + Gy^2 (Sobel) over valid pixels (plan 6.3)."""
    gx = ndimage.sobel(img, axis=1, mode="nearest")
    gy = ndimage.sobel(img, axis=0, mode="nearest")
    keep = ~_dilated_invalid(valid)
    vals = (gx ** 2 + gy ** 2)[keep]
    return float(np.mean(vals)) if vals.size else float("nan")


def laplacian_curve(stack, valid_stack):
    return np.array([laplacian_curve_slice(stack[i], valid_stack[i]) for i in range(len(stack))])


def tenengrad_curve(stack, valid_stack):
    return np.array([tenengrad_curve_slice(stack[i], valid_stack[i]) for i in range(len(stack))])


# ---------------------------------------------------------------------------
# Step 5: peak prominence and scores.peak (plan 6.5)
# ---------------------------------------------------------------------------

def peak_z(curve):
    """MAD-based peak Z of a 1-D focus curve (0 if the peak does not rise above the median)."""
    z_peak = int(np.argmax(curve))
    median = float(np.median(curve))
    mad = float(np.median(np.abs(curve - median)))
    sigma = max(MAD_SCALE * mad, MAD_FLOOR)
    amplitude = float(curve[z_peak]) - median
    return 0.0 if amplitude <= 0 else amplitude / sigma


def _ramp(z):
    return float(np.clip((z - PEAK_Z_BAD) / (PEAK_Z_GOOD - PEAK_Z_BAD), 0.0, 1.0))


def scores_peak(z_laplacian, z_tenengrad):
    """scores.peak: the minimum of the two ramps (plan 6.5)."""
    return min(_ramp(z_laplacian), _ramp(z_tenengrad))


# ---------------------------------------------------------------------------
# Step 6: ROI agreement and roi_z_spread_um (plan 6.6)
# ---------------------------------------------------------------------------

def roi_z_spread(stack, valid_stack):
    """1.4826 * MAD of the best-focus slice indices over informative ROIs.

    Returns None if no ROI is informative (the stack cannot be scored).
    """
    h, w = stack[0].shape
    y0, x0 = int(h * ROI_BORDER_FRACTION), int(w * ROI_BORDER_FRACTION)
    y1, x1 = h - y0, w - x0
    inner_h, inner_w = y1 - y0, x1 - x0

    best_slices = []
    for gi in range(ROI_GRID):
        for gj in range(ROI_GRID):
            ry0 = y0 + gi * inner_h // ROI_GRID
            ry1 = y0 + (gi + 1) * inner_h // ROI_GRID
            rx0 = x0 + gj * inner_w // ROI_GRID
            rx1 = x0 + (gj + 1) * inner_w // ROI_GRID

            roi_stack = stack[:, ry0:ry1, rx0:rx1]
            roi_valid = valid_stack[:, ry0:ry1, rx0:rx1]
            if not np.all(roi_valid.mean(axis=(1, 2)) >= ROI_VALID_FRACTION):
                continue
            curve = np.array([
                tenengrad_curve_slice(roi_stack[i], roi_valid[i]) for i in range(len(roi_stack))
            ])
            if not np.all(np.isfinite(curve)):
                continue
            contrast = float(curve.max() - np.median(curve))
            if contrast <= ROI_CONTRAST_FLOOR:
                continue
            best_slices.append(int(np.argmax(curve)))

    if not best_slices:
        return None
    arr = np.asarray(best_slices, dtype=float)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    return MAD_SCALE * mad


# ---------------------------------------------------------------------------
# Step 7: linear model (plan section 8)
# ---------------------------------------------------------------------------

def load_model(path=MODEL_PATH):
    with open(path) as fp:
        return json.load(fp)


def model_score(features, model):
    """score = intercept + sum(weight * standardized transformed feature)."""
    score = float(model["intercept"])
    for name in model["metrics"]:
        x = float(features[name])
        if model["transforms"][name] == "log1p":
            x = float(np.log1p(x))
        z = (x - model["scaler_mean"][name]) / model["scaler_scale"][name]
        score += model["weights"][name] * z
    return score


# ---------------------------------------------------------------------------
# Primary entry point
# ---------------------------------------------------------------------------

def _fail(reason, logger):
    logger(f"Focus QC failed: {reason}")
    return False, None, None, None, None, None


def check_focus_qc(zstack_folder, darkfield_path, background_path, logger=print, model=None):
    """Score a 21-slice 20x z-stack.

    Returns (in_focus, threshold_score, laplacian_max, tenengrad_max,
    peak_prominence_score, roi_z_spread_um). If the stack cannot be processed or
    scored, returns (False, None, None, None, None, None).
    """
    try:
        tifs = list_stack_tifs(zstack_folder)
    except (ValueError, OSError) as e:
        return _fail(str(e), logger)

    if not (os.path.isfile(darkfield_path) and os.path.isfile(background_path)):
        return _fail(f"correction image missing: {darkfield_path} / {background_path}", logger)

    try:
        if model is None:
            model = load_model()
        dark = load_native(darkfield_path)
        bright = load_native(background_path)
        if dark.shape != bright.shape:
            return _fail("correction images have different shapes", logger)

        # Keep one green slice per entry. Slices are processed one at a time so
        # the Pi never holds more than one full-size float64 frame at once besides
        # the stack itself (the Pi is memory-limited; see the report).
        green_list, valid_list = [], []
        for path in tifs:
            raw = load_native(path)
            if raw.shape != dark.shape:
                return _fail(f"{os.path.basename(path)} shape {raw.shape} != correction {dark.shape}", logger)
            corr, valid = flat_field_correct(raw, bright, dark)
            del raw
            green, gvalid = extract_green(corr, valid)
            del corr, valid
            green_list.append(green.astype(np.float32))
            valid_list.append(gvalid)
            del green, gvalid

        green_stack = np.stack(green_list)
        valid_stack = np.stack(valid_list)
        del green_list, valid_list

        p_low, p_high = normalization_stats(green_stack, valid_stack)
        norm = np.stack([normalize(g, p_low, p_high) for g in green_stack])

        lap = laplacian_curve(norm, valid_stack)
        ten = tenengrad_curve(norm, valid_stack)
        if not (np.all(np.isfinite(lap)) and np.all(np.isfinite(ten))):
            return _fail("focus curve is not finite", logger)

        laplacian_max = float(lap.max())
        tenengrad_max = float(ten.max())
        z_lap = peak_z(lap)
        z_ten = peak_z(ten)
        peak_prominence = scores_peak(z_lap, z_ten)

        roi_spread = roi_z_spread(norm, valid_stack)
        if roi_spread is None:
            return _fail("no informative ROI", logger)

        features = {
            "tenengrad_max": tenengrad_max,
            "laplacian_max": laplacian_max,
            "scores.peak": peak_prominence,
            "roi_z_spread_um": roi_spread,
        }
        score = model_score(features, model)
    except (ValueError, OSError, KeyError) as e:
        return _fail(f"{type(e).__name__}: {e}", logger)

    in_focus = bool(score >= float(model["threshold"]))
    logger(f"Focus QC {'passed' if in_focus else 'failed'}: score={score:.4f} "
           f"threshold={model['threshold']:.4f} laplacian_max={laplacian_max:.6g} "
           f"tenengrad_max={tenengrad_max:.6g} scores.peak={peak_prominence:.4f} "
           f"roi_z_spread_um={roi_spread:.4f}")
    return in_focus, score, laplacian_max, tenengrad_max, peak_prominence, roi_spread

if __name__ == "__main__":
    pass
    folder_path = "/home/microscope_auto/Images/M8KCV1_20261116_M2/M8KCV1_20261116_M2_unstained_SM1_20x_2"
    bright_path = "/home/microscope_auto/Images/M8KCV1_20261116_M2/no-slide_20261116_M2/no-slide_20261116_M2_20x.tif"
    dark_path = "/home/microscope_auto/Images/M8KCV1_20261116_M2/no-light_20261116_M2/no-light_20261116_M2_20x.tif"

    in_focus, score, laplacian_max, tenengrad_max, peak_prominence, roi_spread = check_focus_qc(folder_path, dark_path, bright_path)

    print(f"Focus QC: {in_focus}")
    print(f"Score: {score}\n Lap.: {laplacian_max} \n Ten.: {tenengrad_max}\n Peak: {peak_prominence}\n Roi: {roi_spread}")