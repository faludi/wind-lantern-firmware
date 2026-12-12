import json
import os
import secure_http


class LanternAuth:
    def __init__(self, secrets, mac, endpoint, feed_watchdog=None):
        self.secrets = secrets
        self.mac = mac
        self.endpoint = endpoint
        self.feed_watchdog = feed_watchdog
        self.origin = getattr(secrets, "TRUSTED_SETTINGS_ORIGIN", secure_http.DEFAULT_ORIGIN)
        self.ca_file = getattr(secrets, "LANTERN_CA_FILE", "lantern_ca.pem")

    def _save(self, key, pending):
        replacements = {
            "LANTERN_KEY": "LANTERN_KEY = " + ("None" if key is None else json.dumps(key)),
            "LANTERN_KEY_PENDING": "LANTERN_KEY_PENDING = " + ("True" if pending else "False"),
        }
        with open("secrets.py", "r") as source:
            lines = source.read().split("\n")
        found = set()
        for i, line in enumerate(lines):
            for name in replacements:
                if line.replace(" ", "").startswith(name + "="):
                    lines[i] = replacements[name]
                    found.add(name)
        for name in replacements:
            if name not in found:
                lines.append(replacements[name])
        with open("secrets.tmp", "w") as target:
            target.write("\n".join(lines))
        os.rename("secrets.tmp", "secrets.py")
        self.secrets.LANTERN_KEY = key
        self.secrets.LANTERN_KEY_PENDING = pending

    @staticmethod
    def _valid_key(key):
        return isinstance(key, str) and len(key) == 64 and all(c in "0123456789abcdef" for c in key)

    def _request(self, method, path, payload=None, key=None):
        if self.feed_watchdog is not None:
            self.feed_watchdog()
        return secure_http.request(method, self.endpoint, path, payload, key, self.origin, self.ca_file)

    def _key_path(self):
        _, _, _, path = secure_http.endpoint_parts(self.endpoint, self.origin)
        return path.rsplit("/", 1)[0] + "/lantern_key.php"

    def ensure_ready(self):
        key = getattr(self.secrets, "LANTERN_KEY", None)
        pending = getattr(self.secrets, "LANTERN_KEY_PENDING", False)
        try:
            if key and not self._valid_key(key):
                self._save(None, False)
                key = None
                pending = False
                print("Lantern key is malformed; replacement will be requested")
            if not key:
                status, result = self._request("POST", self._key_path(), {"action": "request", "mac": self.mac})
                if status != 200 or not isinstance(result, dict):
                    raise ValueError("Key request denied (HTTP %s)" % status)
                key = result.get("key")
                if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
                    raise ValueError("Invalid key response")
                self._save(key, True)
                pending = True
            if pending:
                status, result = self._request(
                    "POST", self._key_path(), {"action": "confirm", "mac": self.mac}, key
                )
                if status == 403 and isinstance(result, dict) and result.get("error") == "key_revoked":
                    self._save(None, False)
                    print("Lantern key revoked; replacement will be requested")
                    return False
                if status != 200 or not isinstance(result, dict) or result.get("ok") is not True:
                    raise ValueError("Key confirmation failed (HTTP %s)" % status)
                self._save(key, False)
            return True
        except (OSError, ValueError, TypeError, AttributeError) as error:
            print("Lantern enrollment failed:", error)
            return False

    def checkin(self, method, url, payload=None):
        endpoint = self.endpoint
        if not url.startswith(endpoint + "?"):
            raise ValueError("Invalid check-in URL")
        _, _, _, path = secure_http.endpoint_parts(endpoint, self.origin)
        key = getattr(self.secrets, "LANTERN_KEY", None)
        if key and not self._valid_key(key):
            # Check in without a key so the server can report the problem to the administrator
            self._save(None, False)
            key = None
            print("Lantern key is malformed; replacement will be requested")
        status, result = self._request(method, path + url[len(endpoint):], payload, key)
        if status == 403 and isinstance(result, dict) and result.get("error") == "key_revoked":
            if getattr(self.secrets, "LANTERN_KEY", None):
                self._save(None, False)
                print("Lantern key revoked; replacement will be requested")
        return status, result
