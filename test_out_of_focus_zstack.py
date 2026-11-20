"""Tests for out-of-focus z-stacks at smear centres (Out_Of_Focus_ZStack mode)."""

from unittest.mock import MagicMock, patch

import pytest

import motor

STARTS = (100, 200, 400, 500)


def _make_motor(tmp_path, slide_y_offset=0):
    instance = motor.Motor.__new__(motor.Motor)
    instance.filename = MagicMock()
    instance.filename.barcode = "TEST001"
    instance.filename.date = "20260101"
    instance.filename.smear_id = None
    instance.filename.data_path_generator.side_effect = (
        lambda fov, obj: str(tmp_path / f"fov{fov}_{obj}x")
    )
    instance.imager = MagicMock()
    instance.logger = MagicMock()
    instance.check_stop = MagicMock()
    instance.start_imaging = MagicMock()
    instance.stop_imaging = MagicMock()
    instance.set_smear_id = MagicMock()
    instance.move_carousel = MagicMock()
    instance.home_axis = MagicMock()
    instance.move_x_axis = MagicMock()
    instance.move_y_axis = MagicMock()
    instance.move_z_axis = MagicMock()
    instance.capture_image = MagicMock()
    instance.initiate_transfer_queue = MagicMock()
    instance.focus_scan = MagicMock(side_effect=AssertionError("focus_scan must not run"))
    instance.scan_z_axis_for_focus = MagicMock(side_effect=AssertionError("no focus scan"))
    instance.first_scan_for_focus_preset = MagicMock(side_effect=AssertionError("no preset scan"))
    instance.complete_zstack = MagicMock(side_effect=AssertionError("no complete_zstack"))
    instance.qc_check_focus = MagicMock(side_effect=AssertionError("no QC"))
    instance.filename.image_cleanup = MagicMock(side_effect=AssertionError("no cleanup"))
    instance.slide_y_offset = slide_y_offset
    instance.focus_view = None
    instance.obj = 20
    instance.current_x = None
    instance.current_y = None
    instance.zstack_folder_path = None
    return instance


@pytest.fixture
def patched_helpers():
    with patch("motor.create_zstack_json") as create_json, \
         patch("motor.populate_zstack_json_from_folder") as populate, \
         patch("motor.mark_slide_done") as done, \
         patch("motor.update_scoreboard"), \
         patch("motor.time.sleep"):
        yield {"create_json": create_json, "populate": populate, "done": done}


class TestCollectOutOfFocusZstacks:
    def test_one_slide_two_smears_gives_four_stacks_each(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(side_effect=lambda s: (130 if s == "SM1" else 100, 13.0))

        instance.collect_out_of_focus_zstacks(["SM1", "SM2"])

        assert instance.initiate_transfer_queue.call_count == 8
        assert patched_helpers["create_json"].call_count == 8
        assert patched_helpers["populate"].call_count == 8

    def test_each_stack_has_its_own_fov_and_21_consecutive_z_steps(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])

        fov_numbers = [c.args[3] for c in patched_helpers["create_json"].call_args_list]
        assert fov_numbers == [1, 2, 3, 4]

        z_calls = [c.args[0] for c in instance.move_z_axis.call_args_list]
        for start in STARTS:
            expected = list(range(start, start + 21))
            idx = z_calls.index(start)
            assert z_calls[idx:idx + 21] == expected
        assert instance.capture_image.call_count == 4 * 21
        captured = [c.args[0] for c in instance.capture_image.call_args_list]
        assert captured[:21] == list(range(100, 121))
        assert captured[21:42] == list(range(200, 221))

    def test_z_is_homed_after_every_stack(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])
        z_homes = [c for c in instance.home_axis.call_args_list if c.args == ("Z",)]
        # one home before each stack plus one after each stack
        assert len(z_homes) == 8

    def test_only_20x_objective_is_selected(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])
        instance.move_carousel.assert_called_once_with("2")

    def test_uses_smear_center_not_scans_and_skips_qc_cleanup(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])
        instance.get_smear_center.assert_called_once_with("SM1")
        instance.filename.image_cleanup.assert_not_called()
        instance.complete_zstack.assert_not_called()
        instance.scan_z_axis_for_focus.assert_not_called()
        instance.first_scan_for_focus_preset.assert_not_called()
        instance.qc_check_focus.assert_not_called()

    def test_slide_two_moves_to_unoffset_centre_and_lets_move_y_apply_offset(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path, slide_y_offset=25)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])
        # move_y_axis receives the slide-1 y value; it applies the offset itself.
        instance.move_y_axis.assert_any_call(13.0)
        assert all(c.args[0] != 38.0 for c in instance.move_y_axis.call_args_list)

    def test_slide_two_parks_after_run(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path, slide_y_offset=25)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])
        instance.move_x_axis.assert_called_with(130)
        instance.move_y_axis.assert_called_with(15)

    def test_stop_imaging_runs_even_when_capture_fails(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.capture_image.side_effect = RuntimeError("camera failed")
        with pytest.raises(RuntimeError, match="camera failed"):
            instance.collect_out_of_focus_zstacks(["SM1"])
        instance.stop_imaging.assert_called_once()

    def test_uses_normal_filename_convention_via_capture_image(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        instance.collect_out_of_focus_zstacks(["SM1"])
        # capture_image builds the normal _{z}z names; it is called once per z value.
        assert [c.args[0] for c in instance.capture_image.call_args_list[:3]] == [100, 101, 102]


class TestObjectiveSelectedAfterXYHoming:
    def test_20x_is_selected_after_xy_homing_and_stage_move(self, tmp_path, patched_helpers):
        instance = _make_motor(tmp_path)
        instance.get_smear_center = MagicMock(return_value=(130.0, 13.0))
        calls = []
        instance.home_axis.side_effect = lambda axes: calls.append(("home", axes))
        instance.move_x_axis.side_effect = lambda v: calls.append(("move_x", v))
        instance.move_y_axis.side_effect = lambda v: calls.append(("move_y", v))
        instance.move_carousel.side_effect = lambda pos: calls.append(("carousel", pos))

        instance.collect_out_of_focus_zstacks(["SM1", "SM2"])

        for smear_index in range(2):
            # Position of the homing call for this smear (one per smear).
            xy_homes = [i for i, c in enumerate(calls) if c == ("home", "X, Y")]
            home_at = xy_homes[smear_index]
            move_y_at = [i for i, c in enumerate(calls) if c[0] == "move_y"][smear_index]
            carousel_at = [i for i, c in enumerate(calls) if c == ("carousel", "2")][smear_index]
            assert home_at < move_y_at < carousel_at, calls[:12]

        # 20x is never followed by a carousel move to 10x within the run.
        assert ("carousel", "1") not in calls
