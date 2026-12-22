"""Write a sample FIT workout (like a TrainingPeaks / Garmin export) for tests and demos.

Sweet spot 3x10: warm-up 10 min 50-65 % FTP, then 3 x (10 min 88-94 % FTP + 3 min 55 %),
one open step (until Next), 5 min zone 2, cool-down 5 min at 100-130 W (absolute watts).
"""
import sys
from pathlib import Path

from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.workout_message import WorkoutMessage
from fit_tool.profile.messages.workout_step_message import WorkoutStepMessage
from fit_tool.profile.profile_type import (FileType, Intensity, Manufacturer, Sport,
                                           WorkoutStepDuration, WorkoutStepTarget)


def step(i, name, seconds=None, low=None, high=None, intensity=Intensity.ACTIVE, zone=None,
         notes=None):
    s = WorkoutStepMessage()
    s.message_index = i
    s.workout_step_name = name
    if seconds is None:
        s.duration_type = WorkoutStepDuration.OPEN
    else:
        s.duration_type = WorkoutStepDuration.TIME
        s.duration_time = float(seconds)
    if zone is not None:
        s.target_type = WorkoutStepTarget.POWER
        s.target_power_zone = zone
    elif low is not None:
        s.target_type = WorkoutStepTarget.POWER
        s.target_value = 0
        s.custom_target_power_low = low        # < 1000: % FTP; >= 1000: watts + 1000
        s.custom_target_power_high = high
    else:
        s.target_type = WorkoutStepTarget.OPEN
    s.intensity = intensity
    if notes:
        s.notes = notes
    return s


def repeat(i, from_step, times):
    s = WorkoutStepMessage()
    s.message_index = i
    s.duration_type = WorkoutStepDuration.REPEAT_UNTIL_STEPS_CMPLT
    s.duration_step = from_step
    s.target_type = WorkoutStepTarget.OPEN
    s.target_repeat_steps = times
    return s


def build(path: Path):
    fid = FileIdMessage()
    fid.type = FileType.WORKOUT
    fid.manufacturer = Manufacturer.DEVELOPMENT.value
    fid.product = 0
    fid.serial_number = 12345
    fid.time_created = 1765800000000
    steps = [
        step(0, "Warm up", 600, 50, 65, Intensity.WARMUP),
        step(1, "Sweet spot", 600, 88, 94, notes="Steady, seated"),
        step(2, "Recover", 180, 50, 60, Intensity.REST),
        repeat(3, 1, 3),
        step(4, "Spin until ready", None, None, None, Intensity.REST),
        step(5, "Zone 2", 300, zone=2),
        step(6, "Cool down", 300, 1100, 1130, Intensity.COOLDOWN),
    ]
    w = WorkoutMessage()
    w.workout_name = "Sweet spot 3x10"
    w.sport = Sport.CYCLING
    w.num_valid_steps = len(steps)
    b = FitFileBuilder(auto_define=True, min_string_size=50)
    b.add(fid)
    b.add(w)
    b.add_all(steps)
    b.build().to_file(str(path))
    return path


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "sample_workout.fit")
    print(build(out))
