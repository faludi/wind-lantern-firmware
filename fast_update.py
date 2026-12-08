import json
import os
import random


FAST_UPDATE_INTERVAL_MS = 5000
FAST_UPDATE_REQUEST_FILE = "fast_update_request.json"
FAST_UPDATE_STATE_FILE = "fast_update_state.json"


class FastUpdate:
    def __init__(self, ticks, path=FAST_UPDATE_REQUEST_FILE, state_path=FAST_UPDATE_STATE_FILE):
        self._ticks = ticks
        self._path = path
        self._state_path = state_path
        self._deadline = None
        self._expires = 0
        self._saved_remaining = 0
        self.request_id = None
        self.request_action = None
        try:
            with open(path, "r") as request_file:
                request = json.loads(request_file.read())
            request_id = request["request_id"]
            request_action = request.get("action", "activate_fast")
            if request_action not in ("activate_fast", "deactivate_fast"):
                raise ValueError("Invalid fast update action")
            self.request_id = request_id
            self.request_action = request_action
        except OSError as error:
            if not error.args or error.args[0] != 2:
                print("Error reading fast update request:", error)
        except (ValueError, KeyError, TypeError) as error:
            print("Error reading fast update request:", error)
        try:
            with open(state_path, "r") as state_file:
                state = json.loads(state_file.read())
            self._expires = int(state["expires"])
            self._saved_remaining = int(state["remaining"])
        except OSError as error:
            if not error.args or error.args[0] != 2:
                print("Error reading fast update state:", error)
        except (ValueError, KeyError, TypeError) as error:
            print("Error reading fast update state:", error)

    def active(self):
        return self._deadline is not None and self._ticks.ticks_diff(
            self._deadline, self._ticks.ticks_ms()
        ) > 0

    def set_remaining(self, seconds):
        if seconds > 0:
            self._deadline = self._ticks.ticks_add(self._ticks.ticks_ms(), int(seconds * 1000))
        else:
            self._deadline = None

    def restore(self, clock_synced):
        if self._expires <= 0:
            return
        epoch_offset = 946684800 if self._ticks.gmtime(0)[0] == 2000 else 0
        now = self._ticks.time() + epoch_offset
        if clock_synced or now >= self._expires - self._saved_remaining:
            remaining = self._expires - now
        else:
            remaining = self._saved_remaining
        if remaining <= 0:
            self.set_remote(0, 0)
        else:
            self.set_remaining(max(0, remaining))

    def set_remote(self, expires, remaining):
        expires = int(expires)
        remaining = max(0, int(remaining))
        if not remaining:
            expires = 0
        self.set_remaining(remaining)
        if expires == self._expires:
            return True
        try:
            if remaining:
                with open(self._state_path + ".tmp", "w") as state_file:
                    state_file.write(json.dumps({"expires": expires, "remaining": remaining}))
                os.rename(self._state_path + ".tmp", self._state_path)
            elif self._expires:
                os.remove(self._state_path)
            self._expires = expires if remaining else 0
            self._saved_remaining = remaining
            return True
        except OSError as error:
            print("Error saving fast update state:", error)
            return False

    def request(self, action="activate_fast"):
        if action not in ("activate_fast", "deactivate_fast"):
            raise ValueError("Invalid fast update action")
        if self.request_id is not None:
            return False
        if action == "activate_fast" and self.active():
            return False
        if action == "deactivate_fast" and not self.active():
            return False
        request_id = "".join("%04x" % random.randint(0, 65535) for _ in range(4))
        try:
            with open(self._path + ".tmp", "w") as request_file:
                request_file.write(json.dumps({"action": action, "request_id": request_id}))
            os.rename(self._path + ".tmp", self._path)
        except OSError as error:
            print("Error saving fast update request:", error)
            return False
        self.request_id = request_id
        self.request_action = action
        return True

    def accepted(self):
        try:
            os.remove(self._path)
        except OSError as error:
            print("Error clearing fast update request:", error)
            return False
        self.request_id = None
        self.request_action = None
        return True
