"""Slide case finalization shared by the imaging modes that can fail mid-run.

Motor decides when a slide is finished and does the hardware steps (light off,
parking the stage). This module does the file and manifest work: consolidating an
interrupted z-stack, copying the correction folders, writing error_status, and
queuing the whole slide case folder for transfer.
"""

import os
from datetime import datetime, timezone

from json_handler import append_error_status_to_manifest, consolidate_zstack_into_manifest
from transfer_manager import mark_slide_done


def build_error_status(error, context=None):
    status = {
        "error_message": str(error),
        "error_type": type(error).__name__,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    status.update(context or {})
    return status


def _run_step(label, failures, logger, func, *args):
    # Each step runs on its own so one failure does not skip the others.
    try:
        func(*args)
    except Exception as step_error:
        failures.append((label, step_error))
        logger(f"Finalize step '{label}' failed: {step_error}")


def finalize_slide(file_transfer, barcode, run_date, slide_case_path, zstack_folder=None,
                   error=None, error_context=None, logger=print):
    """Finish the slide case folder. Returns a list of (label, exception) for failed steps.

    Success: copy correction folders (this also adds their metadata to the manifest),
    then mark the slide done so the whole folder is transferred.

    Error: consolidate the interrupted z-stack into the manifest, copy correction
    folders, write error_status, then mark the slide done.
    """
    failures = []
    manifest_json_path = os.path.join(slide_case_path, "manifest.json")

    if error is None:
        logger("Data collection finished. All images have been taken and saved to Images folder")
        _run_step("copy correction folders", failures, logger,
                  file_transfer.copy_correction_folders_to_slide_case)
    else:
        logger(f"Run stopped by error: {error}. Finalizing slide case folder...")
        _run_step("consolidate interrupted z-stack", failures, logger,
                  consolidate_zstack_into_manifest, manifest_json_path, zstack_folder)
        _run_step("copy correction folders", failures, logger,
                  file_transfer.copy_correction_folders_to_slide_case)
        _run_step("write error_status", failures, logger,
                  append_error_status_to_manifest, manifest_json_path,
                  build_error_status(error, error_context))

    _run_step("mark slide done", failures, logger, mark_slide_done, barcode, run_date)
    return failures
