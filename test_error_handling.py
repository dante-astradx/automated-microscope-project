"""Tests for slide finalization on success and error paths (error-handling-finalize-slide)."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

import motor
from json_handler import append_error_status_to_manifest


def _make_motor(tmp_path, slide_y_offset=0, with_slide_folder=True):
    instance = motor.Motor.__new__(motor.Motor)
    instance.filename = MagicMock()
    instance.filename.barcode = "TEST001"
    instance.filename.date = "20260101"
    instance.filename.smear_id = "SM1"
    instance.filename.slide_case_folder = "TEST001_20260101_M1"
    instance.imager = MagicMock()
    instance.logger = MagicMock()
    instance.check_stop = MagicMock()
    instance.start_imaging = MagicMock()
    instance.stop_imaging = MagicMock()
    instance.set_smear_id = MagicMock()
    instance.move_x_axis = MagicMock()
    instance.move_y_axis = MagicMock()
    instance.home_axis = MagicMock()
    instance.slide_y_offset = slide_y_offset
    instance.focus_view = 2
    instance.current_z = 350
    instance.current_stage = None
    instance.obj = 20
    instance.zstack_folder_path = None
    instance.focus_view = 0
    instance.first_scan_for_focus_preset = MagicMock()
    instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
    instance.generate_spiral = MagicMock(return_value=[[130.0, 13.0]])
    instance.collect_data_with_20x_40x = MagicMock()
    instance.collect_data_with_10x = MagicMock()
    instance.qc_check_focus = MagicMock(return_value=True)
    instance.handle_failed_qc = MagicMock()
    instance.initiate_transfer_queue = MagicMock()
    instance.move_z_axis = MagicMock()
    instance.current_x = 130.0
    instance.current_y = 13.0
    instance.scan_z_axis_for_focus = MagicMock(return_value=(350, 10.0, []))
    instance.filename.scanning_filename_generator = MagicMock(return_value="scan")
    instance.filename.append_csv = MagicMock()
    instance.filename.copy_correction_folders_to_slide_case = MagicMock()
    instance.imager.update_latest_image_to_jpg = MagicMock()

    slide_folder = tmp_path / "TEST001_20260101_M1"
    if with_slide_folder:
        slide_folder.mkdir()
        (slide_folder / "manifest.json").write_text(
            json.dumps({"zstack_list": [], "no-slide_correction": {}, "no-light_correction": {}})
        )
    return instance, slide_folder


@pytest.fixture
def helpers(tmp_path):
    with patch("motor.c.PI_IMAGE_DIR", str(tmp_path)), \
         patch("slide_finalization.mark_slide_done") as done, \
         patch("json_handler.populate_zstack_json_from_folder") as populate, \
         patch("json_handler.append_zstack_metadata_to_manifest") as append_z, \
         patch("motor.update_scoreboard"), \
         patch("motor.time.sleep"):
        yield {"done": done, "populate": populate, "append_z": append_z}


class TestCleanRun:
    def test_success_has_no_error_status_and_finalizes_once(self, tmp_path, helpers):
        instance, slide = _make_motor(tmp_path)
        instance.collect_data_with_20x_40x = MagicMock()
        instance._finish_slide = MagicMock(wraps=instance._finish_slide)
        with patch("slide_finalization.append_error_status_to_manifest") as write_err:
            instance._collect_data_xy_fovs = MagicMock()
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])
        write_err.assert_not_called()
        instance.filename.copy_correction_folders_to_slide_case.assert_called_once()
        helpers["done"].assert_called_once_with("TEST001", "20260101")
        instance.stop_imaging.assert_called_once()

    def test_success_on_slide_two_parks_the_stage(self, tmp_path, helpers):
        instance, _ = _make_motor(tmp_path, slide_y_offset=25)
        instance._collect_data_xy_fovs = MagicMock()
        instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])
        instance.move_x_axis.assert_called_with(130)
        instance.move_y_axis.assert_called_with(15)


class TestErrorPath:
    def test_error_writes_error_status_with_expected_fields(self, tmp_path, helpers):
        instance, slide = _make_motor(tmp_path)
        instance.current_stage = "collect_data_xy"
        instance.focus_view = 2
        instance._collect_data_xy_fovs = MagicMock(side_effect=RuntimeError("camera timeout"))

        with pytest.raises(RuntimeError, match="camera timeout"):
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])

        manifest = json.loads((slide / "manifest.json").read_text())
        status = manifest["error_status"]
        assert status["error_message"] == "camera timeout"
        assert status["error_type"] == "RuntimeError"
        assert status["barcode"] == "TEST001"
        assert status["smear"] == "SM1"
        assert status["fov"] == 2
        assert status["z"] == 350
        assert status["objective"] == 20
        assert status["stage"] == "collect_data_xy"
        assert "timestamp" in status

    def test_error_consolidates_interrupted_zstack_into_manifest(self, tmp_path, helpers):
        instance, slide = _make_motor(tmp_path)
        zstack = slide / "TEST001_20260101_M1_unstained_SM1_20x_2"
        zstack.mkdir()
        instance.zstack_folder_path = str(zstack)
        (zstack / f"{zstack.name}.json").write_text(json.dumps({"zstack_name": zstack.name}))

        def fake_populate(folder):
            pass

        helpers["populate"].side_effect = fake_populate
        instance._collect_data_xy_fovs = MagicMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])

        helpers["populate"].assert_called_once_with(str(zstack))
        helpers["append_z"].assert_called_once()
        assert helpers["append_z"].call_args.args[1] == str(zstack / f"{zstack.name}.json")

    def test_error_copies_correction_folders_and_queues_slide_once(self, tmp_path, helpers):
        instance, _ = _make_motor(tmp_path)
        instance._collect_data_xy_fovs = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])
        instance.filename.copy_correction_folders_to_slide_case.assert_called_once()
        helpers["done"].assert_called_once_with("TEST001", "20260101")
        instance.initiate_transfer_queue.assert_not_called()

    def test_error_does_not_park_the_stage(self, tmp_path, helpers):
        instance, _ = _make_motor(tmp_path, slide_y_offset=25)
        instance._collect_data_xy_fovs = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])
        instance.move_x_axis.assert_not_called()
        instance.move_y_axis.assert_not_called()
        instance.stop_imaging.assert_called_once()

    def test_search_mode_error_is_finalized_and_reraised(self, tmp_path, helpers):
        instance, slide = _make_motor(tmp_path)
        instance._collect_search_fovs = MagicMock(side_effect=RuntimeError("search failed"))
        with pytest.raises(RuntimeError, match="search failed"):
            instance.collect_data_with_search_algorithm(["SM1"], [2])
        manifest = json.loads((slide / "manifest.json").read_text())
        assert manifest["error_status"]["error_message"] == "search failed"
        helpers["done"].assert_called_once()
        instance.stop_imaging.assert_called_once()

    def test_failed_finalize_step_does_not_block_later_steps(self, tmp_path, helpers):
        instance, _ = _make_motor(tmp_path)
        instance.filename.copy_correction_folders_to_slide_case.side_effect = OSError("disk full")
        instance._collect_data_xy_fovs = MagicMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])
        helpers["done"].assert_called_once()
        instance.stop_imaging.assert_called_once()

    def test_error_before_slide_folder_exists_only_turns_light_off(self, tmp_path, helpers):
        instance, _ = _make_motor(tmp_path, with_slide_folder=False)
        instance._collect_data_xy_fovs = MagicMock(side_effect=RuntimeError("csv failed"))
        with pytest.raises(RuntimeError, match="csv failed"):
            instance.collect_data_xy(["SM1"], [[[130.0, 13.0]]])
        helpers["done"].assert_not_called()
        instance.filename.copy_correction_folders_to_slide_case.assert_not_called()
        instance.stop_imaging.assert_called_once()


class TestAppendErrorStatus:
    def test_writes_key_and_keeps_existing_manifest(self, tmp_path):
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"zstack_list": [], "no-slide_correction": {}}))
        append_error_status_to_manifest(str(manifest), {"error_message": "x"})
        data = json.loads(manifest.read_text())
        assert data["error_status"] == {"error_message": "x"}
        assert data["zstack_list"] == []

    def test_clean_manifest_has_no_error_status(self, tmp_path):
        manifest = tmp_path / "manifest.json"
        manifest.write_text(json.dumps({"zstack_list": []}))
        assert "error_status" not in json.loads(manifest.read_text())
