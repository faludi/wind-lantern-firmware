import json
import os


NIGHT_MODE_FILE = "night_mode.json"


def load_night_mode(path=NIGHT_MODE_FILE):
    """Restore the last known mode, defaulting to day when no state exists."""
    try:
        with open(path, "r") as state_file:
            state = json.loads(state_file.read())
        if not isinstance(state, dict) or type(state.get("night")) is not bool:
            raise ValueError("night mode state must contain a boolean night value")
        return state["night"]
    except OSError as error:
        if not error.args or error.args[0] != 2:
            print("Warning: could not read night mode state:", error)
    except (TypeError, ValueError) as error:
        print("Warning: invalid night mode state:", error)
    return False


def save_night_mode(night, path=NIGHT_MODE_FILE):
    """Atomically persist a mode transition, preserving the previous state on failure."""
    try:
        with open(path + ".tmp", "w") as state_file:
            state_file.write(json.dumps({"night": night}))
        os.rename(path + ".tmp", path)
        return True
    except OSError as error:
        print("Warning: could not persist night mode:", error)
        return False
