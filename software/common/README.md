# Common

Small helpers with no hardware access, shared across packages.

| Module | Role |
|---|---|
| `paths.py` | Repository, results, equipment, calibration, schedule and CTA controller paths (`ROOT_DIRECTORY` is the folder holding this repo and `cta_2045_controller`) |
| `pacific_time.py` | Pacific timestamps for records (`-07:00`/`-08:00`) and file names (`..._PDT`/`_PST`) |
| `exception_notes.py` | `add_exception_note()`: `BaseException.add_note` that also works on Python 3.9 |

Add a module here only if several packages need it and it has no hardware or
station-specific logic.
