# Rob Faludi 2025-26
# WiFi based on code from Rui Santos & Sara Santos
# https://randomnerdtutorials.com/raspberry-pi-pico-w-wi-fi-micropython/
# Flicker based on code from Grant Whitney
# https://grantwinney.com/raspberry-pi-flickering-candle/
# Uses ugit for version control: https://github.com/turfptax/ugit

import uasyncio as asyncio
from machine import reset, WDT
import time
import random
import _thread
import secrets
import gc
import json
import os
import sys
import network

version = "1.1.1"
print("Wind Lantern NatureAPI - Version:", version)

time.sleep(2) # allow usb connection on startup

def _file_exists(path):
    try:
        os.stat(path)
        return True
    except OSError as error:
        if error.args and error.args[0] == 2:
            return False
        raise


def _same_file(first, second):
    with open(first, "rb") as a, open(second, "rb") as b:
        while True:
            chunk = a.read(512)
            if chunk != b.read(512):
                return False
            if not chunk:
                return True


def load_updater():
    """Install a different candidate, retaining the previous updater for recovery."""
    installed = "/ugit.py"
    candidate = "/ugit_candidate.py"
    backup = "/lib/ugit_previous.py"
    temporary = "/lib/ugit_next.tmp"
    try:
        if not _file_exists(installed) and _file_exists(backup):
            os.rename(backup, installed)
            print("Recovered previous ugit after interrupted installation")
        if _file_exists(candidate) and (
            not _file_exists(installed) or not _same_file(candidate, installed)
        ):
            if not _file_exists("/lib"):
                os.mkdir("/lib")
            with open(candidate, "rb") as source, open(temporary, "wb") as target:
                while True:
                    chunk = source.read(512)
                    if not chunk:
                        break
                    target.write(chunk)
            if not _same_file(candidate, temporary):
                raise OSError("Updater copy verification failed")
            if _file_exists(installed):
                if _file_exists(backup):
                    os.remove(backup)
                os.rename(installed, backup)
            os.rename(temporary, installed)
            print("Installed ugit candidate")
    except OSError as error:
        print("Could not install ugit candidate:", error)
        if not _file_exists(installed) and _file_exists(backup):
            os.rename(backup, installed)
            print("Recovered previous ugit")

    try:
        import ugit
        if not callable(getattr(ugit, "safe_pull_all", None)):
            raise ValueError("ugit has no safe_pull_all")
        return ugit
    except Exception as error:
        if not _file_exists(backup):
            raise
        print("Could not load ugit; restoring previous updater:", error)
        if _file_exists(installed):
            os.remove(installed)
        os.rename(backup, installed)
        if "ugit" in sys.modules:
            del sys.modules["ugit"]
        import ugit
        if not callable(getattr(ugit, "safe_pull_all", None)):
            raise ValueError("restored ugit has no safe_pull_all")
        return ugit


ugit = load_updater()
from nature_api import Client
from clock_service import LanternClock
from lantern_hardware import LanternHardware
from runtime_schedule import RuntimeSchedule
from wind_manager import WindManager
from lantern_config import DEFAULT_SETTINGS
from settings_store import load_settings, save_settings, settings_persisted
from settings_state import LanternSettings
from weather_service import fetch_current_wind, format_weather_timestamp
from night_mode import load_night_mode, save_night_mode
from fast_update import FastUpdate, FAST_UPDATE_INTERVAL_MS
from lantern_auth import LanternAuth

# Wi-Fi credentials
ssid = secrets.WIFI_SSID  # your SSID name
password = secrets.WIFI_PASSWORD  # your WiFi password

REBOOT_STATE_FILE = "reboot_state.json"
REBOOT_BACKOFF_BASE_SECONDS = 1
REBOOT_BACKOFF_MAX_SECONDS = 900  # cap at 15 minutes

def _load_reboot_count():
    """Read the persisted consecutive-reboot count (0 if missing or unreadable)."""
    try:
        with open(REBOOT_STATE_FILE, 'r') as f:
            return int(json.loads(f.read()).get('count', 0))
    except Exception:
        return 0

def _save_reboot_count(count):
    """Persist the consecutive-reboot count to flash."""
    try:
        with open(REBOOT_STATE_FILE, 'w') as f:
            f.write(json.dumps({'count': count}))
    except Exception as e:
        print('Warning: could not persist reboot count:', e)

def apply_reboot_backoff():
    """Sleep with exponential backoff based on prior reboot count, then increment it."""
    # Reboot count survives resets via flash; used to space out repeated crash/watchdog reboots.
    count = _load_reboot_count()
    if count > 0:
        delay = min(REBOOT_BACKOFF_BASE_SECONDS * (2 ** (count - 1)), REBOOT_BACKOFF_MAX_SECONDS)
        delay += random.uniform(0, delay * 0.1)  # jitter so multiple lanterns don't retry in lockstep
        print(f"Detected {count} consecutive reboot(s); waiting {delay:.1f}s before retrying...")
        time.sleep(delay)
    _save_reboot_count(count + 1)

def clear_reboot_backoff():
    """Reset the reboot count after a healthy run."""
    _save_reboot_count(0)

runtime_settings = LanternSettings(DEFAULT_SETTINGS)
fast_update = FastUpdate(time)
loaded_settings = load_settings()
if loaded_settings is not None:
    runtime_settings.apply(loaded_settings, DEFAULT_SETTINGS)
night_mode_persisted = load_night_mode()
night_mode_active = night_mode_persisted
initial_brightness = runtime_settings["night_brightness" if night_mode_persisted else "lantern_brightness"]
lantern_mac = None
last_reported_revision = None
night_mode_current = initial_brightness
night_mode_target = initial_brightness
night_mode_fade_from = initial_brightness
night_mode_fade_to = initial_brightness
night_mode_fade_start = None
night_mode_brightness_settings = (runtime_settings["lantern_brightness"], runtime_settings["night_brightness"])
initial_time_sync_complete = False
night_mode_next_update = 0
night_mode_next_save = None
NIGHT_MODE_UPDATE_INTERVAL_MS = 1000  # recompute night mode at most once per second
NIGHT_FLICKER_MULTIPLIER = 1.2
PERIODIC_UPDATE_INTERVAL_MS = 15 * 60 * 1000  # check Wi-Fi and update weather every 15 minutes
TIME_SYNC_INTERVAL_MS = 12 * 60 * 60 * 1000

SETUP_AP_MAX_ATTEMPTS = 10
SETUP_AP_TIMEOUT_SECONDS = 600

terminateThread = False
candle_running = False
candle_output_lock = _thread.allocate_lock()
FAST_UPDATE_ACKNOWLEDGMENT_MS = 500
FAST_UPDATE_ACTIVE_ACKNOWLEDGMENT_MS = 200
FAST_UPDATE_LONG_PRESS_ACKNOWLEDGMENT_MS = 2500
BUTTON_LONG_PRESS_MS = 5000

hardware = LanternHardware()
setup_requested = hardware.setup_button_pressed()

if not setup_requested:  # a deliberate setup request should not wait out a reboot backoff
    if night_mode_persisted:
        red = 100 - 97 * initial_brightness / 100
        green = 100 - 70 * initial_brightness / 100
        hardware.set_candle_duties(red, green, red, green)
    else:
        hardware.set_candle_duties(3, 30, 3, 30)
    apply_reboot_backoff()

wdt = WDT(timeout=8388)  # 8-second watchdog timer

nature_client = Client(ssid, password, debug_mode=False, watchdog=wdt)
lantern_clock = LanternClock(nature_client)
ipgeolocation_key = getattr(secrets, 'IPGEOLOCATION_API_KEY', None)
if ipgeolocation_key:
    try:
        nature_client.set_api_key('ipgeolocation', ipgeolocation_key)
    except Exception as e:
        print('Warning: failed to set ipgeolocation API key:', e)

def connect_to_wifi():
    """Connect via the Nature client; returns True on success."""
    wdt.feed()
    connection_success = nature_client.connect_wifi()
    return connection_success

def get_lantern_mac():
    """Return the station MAC address as an uppercase hex string."""
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    mac_bytes = wlan.config('mac')
    return ''.join('{:02X}'.format(value) for value in mac_bytes)

def set_led_color(red, green, blue):
    """Set both LED sets; blue is a digital on/off output."""
    hardware.set_status_color(red, green, blue)

SETUP_STATUS_COLORS = {
    "ap_started": (0, 0, 80),
    "connecting": (60, 40, 0),
    "failed": (80, 0, 0),
    "success": (0, 80, 0),
    "timeout": (80, 0, 0),
}

def setup_status_led(state):
    """on_status callback: show setup progress on the LEDs."""
    color = SETUP_STATUS_COLORS.get(state)
    if color:
        set_led_color(*color)

def save_wifi_credentials(new_ssid, new_password):
    """Rewrite only the WIFI_SSID/WIFI_PASSWORD lines of secrets.py, atomically."""
    replacements = {
        "WIFI_SSID": "WIFI_SSID = " + json.dumps(new_ssid),
        "WIFI_PASSWORD": "WIFI_PASSWORD = " + json.dumps(new_password),
    }
    with open("secrets.py", "r") as f:
        lines = f.read().split("\n")
    found = set()
    for i, line in enumerate(lines):
        for key, new_line in replacements.items():
            if line.replace(" ", "").startswith(key + "="):
                lines[i] = new_line
                found.add(key)
    for key, new_line in replacements.items():
        if key not in found:
            lines.append(new_line)
    with open("secrets.tmp", "w") as f:
        f.write("\n".join(lines))
    os.rename("secrets.tmp", "secrets.py")
    secrets.WIFI_SSID = new_ssid
    secrets.WIFI_PASSWORD = new_password

def run_wifi_setup():
    """Run the open-AP setup portal and store the new credentials; always resets afterward."""
    print("Setup button pressed, starting Wi-Fi setup AP")
    try:
        ap_name = "WindLantern-Setup-" + get_lantern_mac()[-4:]
        new_ssid, new_password = nature_client.provision_wifi(
            ap_ssid=ap_name,
            ap_password=None,
            timeout=SETUP_AP_TIMEOUT_SECONDS,
            max_attempts=SETUP_AP_MAX_ATTEMPTS,
            on_status=setup_status_led,
            on_connected=save_wifi_credentials,
            firmware_version=version,
            instructions=(
                "Select your Wi-Fi network and enter its password.\n"
                "The lantern will restart when setup is complete.\n"
            ),
        )
        print("Wi-Fi credentials saved for:", new_ssid, "- rebooting")
    except Exception as e:
        print("Wi-Fi setup failed, rebooting:", e)
    clear_reboot_backoff()
    reset()

if setup_requested:
    run_wifi_setup()

def get_settings_url():
    """Build the remote settings URL identifying this lantern and firmware version."""
    return (runtime_settings["settings_endpoint"] + '?mac=' + get_lantern_mac() + '&version=' + version
            + '&fast_interval=' + str(FAST_UPDATE_INTERVAL_MS // 1000))

def fetch_and_display_weather_data():
    """Fetch current weather data and display the wind conditions."""
    try:
        reading = fetch_current_wind(nature_client, wdt)
        if reading is not None:
            wind_manager.set_wind(reading["wind_speed_mps"], reading["wind_gusts_mps"])
            print('Timestamp:', format_weather_timestamp(reading["timestamp"]))
            print(f"Speed: {reading['wind_speed_kph']} kph, Gusts: {reading['wind_gusts_kph']} kph")
            print(f"Speed: {reading['wind_speed_mps'] * 2.23693629:.2f} mph, Gusts: {reading['wind_gusts_mps'] * 2.23693629:.2f} mph")
            print(f"Speed {reading['wind_speed_mps']:.2f} m/s, Gusts {reading['wind_gusts_mps']:.2f} m/s")
            print("Wind factor:", wind_manager.wind_factor, "Gust factor:", wind_manager.gust_factor)
        else:
            print('No weather data available')
    except Exception as e:
        print('Error fetching weather data:', e)

def get_current_settings():
    """Snapshot the current runtime settings as a dict."""
    return runtime_settings.snapshot()

def apply_settings(values, fallback=None):
    """Normalize and apply a full or partial settings update."""
    runtime_settings.apply(values, fallback)
    if wind_manager.flicker_intensity != runtime_settings["flicker_intensity"]:
        wind_manager.set_flicker_intensity(runtime_settings["flicker_intensity"])

def post_checkin_action(payload, url=None):
    try:
        wdt.feed()
        auth = LanternAuth(secrets, get_lantern_mac(), runtime_settings["settings_endpoint"], wdt.feed)
        status, result = auth.checkin("POST", url if url is not None else get_settings_url(), payload)
        if status == 403 and isinstance(result, dict) and result.get("error") == "key_revoked":
            return False
        if status != 200:
            print("Settings action failed with HTTP status:", status)
            return False
        if not isinstance(result, dict) or result.get("ok") is not True:
            print("Settings action returned an invalid response:", result)
            return False
        return result
    except Exception as error:
        print("Error sending settings action:", error)
        return False
    finally:
        gc.collect()

def fetch_settings(url):
    """GET a URL and return its parsed JSON, or None on error."""
    for attempt in range(3):
        try:
            # Free fragmented heap before the large network/JSON allocations
            gc.collect()
            print('Free memory:', gc.mem_free())
            wdt.feed()
            auth = LanternAuth(secrets, get_lantern_mac(), runtime_settings["settings_endpoint"], wdt.feed)
            status, config_raw = auth.checkin("GET", url)
            print('Response code: ', status)
            if status == 403 and isinstance(config_raw, dict) and config_raw.get("error") == "key_revoked":
                return None
            if status == 403:
                print('Lantern key rejected by server; an administrator must reset enrollment')
                return None
            if status != 200:
                raise ValueError("Settings HTTP status: %s" % status)
            if not isinstance(config_raw, dict) or "error" in config_raw:
                raise ValueError("Invalid settings response")
            print('Configuration: ', config_raw)
            return config_raw
        except Exception as e:
            print('Error fetching settings (attempt %d/3):' % (attempt + 1), e)
            sys.print_exception(e)
        finally:
            gc.collect()
        time.sleep(1)
    return None

    
async def update_settings():
    """Pull remote settings, resolve the address to coordinates, save, and optionally update firmware."""
    global last_reported_revision
    auth = LanternAuth(secrets, get_lantern_mac(), runtime_settings["settings_endpoint"], wdt.feed)
    wdt.feed()
    if not auth.ensure_ready():
        return False
    activated = False
    if fast_update.request_id is not None:
        action = fast_update.request_action
        result = post_checkin_action({"action": action, "request_id": fast_update.request_id})
        if not getattr(secrets, "LANTERN_KEY", None):
            return False
        if result and "fast_update_until" in result and "fast_update_remaining" in result:
            activated = action == "activate_fast"
            if fast_update.set_remote(result["fast_update_until"], result["fast_update_remaining"]):
                fast_update.accepted()
        elif result:
            print("Fast update mode response is missing its expiry")
    settings_url = get_settings_url()
    settings = fetch_settings(settings_url)
    if settings is not None:
        if "fast_update_until" in settings and "fast_update_remaining" in settings:
            fast_update.set_remote(settings["fast_update_until"], settings["fast_update_remaining"])
        previous_address = runtime_settings["address"]
        try:
            remote_settings = settings.copy()
            remote_settings.pop("latitude", None)
            remote_settings.pop("longitude", None)
            apply_settings(remote_settings)
            print("Using Address:", runtime_settings["address"])
            if runtime_settings["address"]:
                address_changed = runtime_settings["address"] != previous_address
                client_location = nature_client.get_location()
                if address_changed or not client_location:
                    if not nature_client.set_location(runtime_settings["address"]):
                        raise ValueError('Location lookup failed')
                    client_location = nature_client.get_location()
                    if client_location:
                        runtime_settings.set_location(
                            client_location['latitude'], client_location['longitude']
                        )
                    else:
                        raise ValueError('Location lookup returned no coordinates')
                    if address_changed:
                        fetch_and_display_weather_data()
            save_settings(get_current_settings())
            if not settings_persisted(get_current_settings()):
                raise OSError("Settings were not saved")
            applied = True
        except Exception as error:
            print("Error applying settings:", error)
            runtime_settings.apply({"address": previous_address})
            applied = False
        if not applied:
            last_reported_revision = None
        revision = settings.get("settings_revision")
        if isinstance(revision, int) and revision > 0 and (not applied or revision != last_reported_revision):
            reported = post_checkin_action({
                "action": "report_settings", "revision": revision,
                "status": "applied" if applied else "failed",
            }, settings_url)
            if reported and applied:
                last_reported_revision = revision
        if settings.get('update_firmware') is True:
            update_firmware()
    else:
        print("Keeping existing settings")
    return activated

async def acknowledge_fast_update(duration_ms, color=(0, 100, 0)):
    candle_output_lock.acquire()
    try:
        hardware.set_status_color(*color)
        wdt.feed()
        await asyncio.sleep_ms(duration_ms)
    finally:
        try:
            hardware.set_blue(False)
        finally:
            candle_output_lock.release()


async def wait_with_watchdog(milliseconds, button_state):
    """Wait for the next deadline while detecting setup-button clicks and holds."""
    def request_long_press_mode_change():
        if fast_update.active():
            return fast_update.request("deactivate_fast"), (0, 0, 100)
        return fast_update.request(), (0, 100, 0)

    start_time = time.ticks_ms()
    while time.ticks_diff(time.ticks_ms(), start_time) < milliseconds:
        wdt.feed()
        now = time.ticks_ms()
        pressed = hardware.setup_button_pressed()
        if pressed:
            if not button_state["held"]:
                button_state["held"] = True
                button_state["pressed_at"] = now
                button_state["long_press_handled"] = False
            elif (not button_state["long_press_handled"]
                  and time.ticks_diff(now, button_state["pressed_at"]) >= BUTTON_LONG_PRESS_MS):
                button_state["long_press_handled"] = True
                requested, color = request_long_press_mode_change()
                if requested:
                    await acknowledge_fast_update(FAST_UPDATE_LONG_PRESS_ACKNOWLEDGMENT_MS, color)
                    return button_state, True
        elif button_state["held"]:
            was_long_press = button_state["long_press_handled"]
            long_press_elapsed = (
                time.ticks_diff(now, button_state["pressed_at"]) >= BUTTON_LONG_PRESS_MS
            )
            button_state["held"] = False
            button_state["pressed_at"] = None
            button_state["long_press_handled"] = False
            if long_press_elapsed and not was_long_press:
                requested, color = request_long_press_mode_change()
                if requested:
                    await acknowledge_fast_update(FAST_UPDATE_LONG_PRESS_ACKNOWLEDGMENT_MS, color)
                return button_state, requested
            if not was_long_press:
                if fast_update.active():
                    await acknowledge_fast_update(FAST_UPDATE_ACTIVE_ACKNOWLEDGMENT_MS)
                    return button_state, False
                await acknowledge_fast_update(FAST_UPDATE_ACKNOWLEDGMENT_MS)
                return button_state, True
            return button_state, False
        remaining = milliseconds - time.ticks_diff(time.ticks_ms(), start_time)
        await asyncio.sleep_ms(min(100, max(1, remaining)))
    return button_state, False


def scale_brightness(duty, brightness_override=None):
    """Scale an inverted (100 = off) duty value by a brightness percentage."""
    if brightness_override is None:
        brightness_override = runtime_settings["lantern_brightness"]
    # Fade values are fractional; normalize_brightness rejects non-integers and would return 100.
    brightness_level = min(max(brightness_override, 0), 100)
    return 100 - ((100 - duty) * brightness_level / 100)

def is_night_window(local_hour, start_hour, end_hour):
    """True if local_hour falls in [start, end), supporting windows that wrap past midnight."""
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return local_hour >= start_hour and local_hour < end_hour
    return local_hour >= start_hour or local_hour < end_hour

def update_night_mode_state():
    """Return current brightness, fading over 15s between day and night levels."""
    global night_mode_current, night_mode_target, night_mode_fade_from, night_mode_fade_to, night_mode_fade_start, night_mode_next_update, night_mode_next_save, night_mode_persisted, night_mode_active, night_mode_brightness_settings
    night_mode_fade_time = 15000  # 15 seconds
    brightness_settings = (runtime_settings["lantern_brightness"], runtime_settings["night_brightness"])
    previous_brightness_settings = night_mode_brightness_settings
    night_mode_brightness_settings = brightness_settings
    if not initial_time_sync_complete:
        night_mode_current = brightness_settings[1 if night_mode_persisted else 0]
        night_mode_target = night_mode_current
        return night_mode_current
    now = time.ticks_ms()
    fast_brightness_change = fast_update.active() and brightness_settings != previous_brightness_settings
    # Skip recompute on most frames; the flicker loop calls this far more often than the state can change.
    if not fast_brightness_change and night_mode_fade_start is None and time.ticks_diff(now, night_mode_next_update) < 0:
        return night_mode_current
    night_mode_next_update = time.ticks_add(now, NIGHT_MODE_UPDATE_INTERVAL_MS)

    local_hour = lantern_clock.local_hour(time.gmtime()[3])
    # print(f"Local hour: {local_hour}, Night start: {runtime_settings['night_start']}, Night end: {runtime_settings['night_end']}")
    is_night = is_night_window(
        local_hour, runtime_settings["night_start"], runtime_settings["night_end"]
    )
    night_mode_active = is_night
    if is_night == night_mode_persisted:
        night_mode_next_save = None
    elif night_mode_next_save is None or time.ticks_diff(now, night_mode_next_save) >= 0:
        if save_night_mode(is_night):
            night_mode_persisted = is_night
            night_mode_next_save = None
        else:
            night_mode_next_save = time.ticks_add(now, NIGHT_MODE_UPDATE_INTERVAL_MS)
    brightness_index = 1 if is_night else 0
    target = brightness_settings[brightness_index]

    if fast_brightness_change and target != previous_brightness_settings[brightness_index]:
        night_mode_current = target
        night_mode_target = target
        night_mode_fade_start = None
    elif night_mode_target != target:
        night_mode_fade_from = night_mode_current
        night_mode_fade_to = target
        night_mode_fade_start = now
        night_mode_target = target

    if night_mode_fade_start is not None:
        elapsed = time.ticks_diff(now, night_mode_fade_start)
        if elapsed >= night_mode_fade_time:
            night_mode_current = night_mode_fade_to
            night_mode_fade_start = None
        else:
            progress = elapsed / night_mode_fade_time
            night_mode_current = night_mode_fade_from + (night_mode_fade_to - night_mode_fade_from) * progress
    else:
        night_mode_current = night_mode_target

    return night_mode_current

_fw_deadline = 0

def _feed_during_update(_t):
    if time.ticks_diff(_fw_deadline, time.ticks_ms()) > 0:
        wdt.feed()

def _start_feeder():
    """Start the watchdog-feeding timer; retry after GC since ENOMEM here is heap fragmentation."""
    from machine import Timer
    for _ in range(3):
        try:
            gc.collect()
            feeder = Timer(-1)  # RP2040 only supports the virtual timer id -1
            feeder.init(period=1000, mode=Timer.PERIODIC, callback=_feed_during_update)
            return feeder
        except OSError as e:
            print("Feeder timer init failed:", e)
            time.sleep_ms(200)
    return None

def update_firmware():
    """Pull the latest firmware from GitHub via ugit and reset on success."""
    global _fw_deadline, terminateThread
    print("Starting safe firmware pull from GitHub...")
    wdt.feed()
    # Stop the candle thread to free heap, then hold the lights at a fixed update color.
    terminateThread = True
    for _ in range(50):
        if not candle_running:
            break
        time.sleep_ms(20)
    hardware.set_candle_duties(3, 30, 3, 30)
    gc.collect()
    # ugit blocks for long stretches; feed from a timer, but stop after 3 minutes so a hung update still resets.
    _fw_deadline = time.ticks_add(time.ticks_ms(), 180000)
    feeder = _start_feeder()
    try:
        gc.collect()
        result = ugit.safe_pull_all(user='faludi', repository='wind-lantern-firmware', branch=None, token=None,
                        ssid=nature_client.ssid, password=nature_client.password, ignore=['/README.md', '/LICENSE', '/secrets.py', '/.gitignore', '/reboot_state.json', '/night_mode.json', '/night_mode.json.tmp', '/fast_update_request.json', '/fast_update_request.json.tmp', '/fast_update_state.json', '/fast_update_state.json.tmp'],
                        isconnected=True, reset_after=True)
        wdt.feed()
        if result is None:
            print("Safe firmware pull failed or was aborted.")
        else:
            print("Safe firmware pull completed; reset was skipped.")
    except Exception as e:
        print("Safe firmware pull failed:", e)
    finally:
        if feeder:
            feeder.deinit()
        # A returning update did not reset the device.
        terminateThread = False
        _thread.start_new_thread(light_candle, ())

def rand_flicker_sleep():
    """Sleep a random 30-100 ms between flicker updates."""
    time.sleep(random.randint(3, 10) / 100.0)

def set_candle_output(set_duties, red, green):
    candle_output_lock.acquire()
    try:
        set_duties(red, green)
    finally:
        candle_output_lock.release()

def light_candle():
    """Thread loop: drive the red/green PWM channels to simulate a wind-affected candle."""
    global wind_manager, candle_running
    gc.collect()
    print("Starting candle thread")
    candle_running = True
    while terminateThread == False:
        factor = wind_manager.get_wind_factor()
        intensity = wind_manager.get_intensity()
        brightness_level = update_night_mode_state()
        if night_mode_active:
            factor *= NIGHT_FLICKER_MULTIPLIER
            intensity = 1 - (1 - intensity) * NIGHT_FLICKER_MULTIPLIER
        set_candle_output(hardware.set_primary_duties,
            scale_brightness(100 - min(random.uniform(95-factor, 100) * intensity, 100), brightness_level),
            scale_brightness(100 - min(random.uniform(69-factor-runtime_settings["color_temperature"], 70-runtime_settings["color_temperature"]) * intensity, 100), brightness_level),
        )
        rand_flicker_sleep()        
        set_candle_output(hardware.set_secondary_duties,
            scale_brightness(100 - min(random.uniform(95-factor, 100) * intensity, 100), brightness_level),
            scale_brightness(100 - min(random.uniform(69-factor-runtime_settings["color_temperature"], 70-runtime_settings["color_temperature"]) * intensity, 100), brightness_level),
        )
        rand_flicker_sleep()
        time.sleep_ms(1)
    candle_running = False

wind_manager = WindManager(runtime_settings["flicker_intensity"])

async def main():
    """Load config, connect Wi-Fi, sync time, then periodically refresh settings and wind data."""
    wdt.feed()
    global lantern_mac, initial_time_sync_complete

    connection = connect_to_wifi()
    if not connection:
        print('Could not connect to Wi-Fi, exiting')
        reset()

    lantern_mac = get_lantern_mac()
    # The settings endpoint is stored in runtime_settings.
    print('Lantern MAC:', lantern_mac)

    if runtime_settings["address"]:
        try:
            nature_client.set_location(runtime_settings["address"])
            client_location = nature_client.get_location()
            if client_location:
                runtime_settings.set_location(
                    client_location['latitude'], client_location['longitude']
                )
        except Exception as e:
            print('Warning: initial location setup failed:', e)

    initial_time_sync_succeeded = lantern_clock.sync_time()
    if not initial_time_sync_succeeded:
        print('NTP sync failed, keeping the last known night mode until sync succeeds.')
    lantern_clock.refresh_local_offset()
    initial_time_sync_complete = initial_time_sync_succeeded
    fast_update.restore(initial_time_sync_succeeded)

    schedule = RuntimeSchedule(
        time,
        PERIODIC_UPDATE_INTERVAL_MS,
        TIME_SYNC_INTERVAL_MS,
        initial_time_sync_succeeded,
    )
    first_cycle_complete = False
    button_state = {"held": False, "pressed_at": None, "long_press_handled": False}
    while True:
        wdt.feed()
        now = time.ticks_ms()
        if schedule.settings_due(now):
            activated = await update_settings()
            interval = (FAST_UPDATE_INTERVAL_MS if fast_update.active() or fast_update.request_id is not None or activated
                        else runtime_settings["settings_update_interval"] * 60 * 1000)
            schedule.schedule_settings_update(
                time.ticks_ms(), interval
            )

        if schedule.periodic_due(time.ticks_ms()):
            if not nature_client.wifi_connected:
                break  # exit if no connection
            if schedule.time_sync_due(time.ticks_ms()):
                try:
                    print('Syncing time via NTP...')
                    wdt.feed()
                    if lantern_clock.sync_time():
                        lantern_clock.refresh_local_offset()
                        initial_time_sync_complete = True
                        fast_update.restore(True)
                        print(f"DateTime: {time.gmtime()[0]}-{time.gmtime()[1]:02}-{time.gmtime()[2]:02} {time.gmtime()[3]:02}:{time.gmtime()[4]:02}:{time.gmtime()[5]:02} UTC  ")
                        schedule.schedule_time_sync(time.ticks_ms())
                    else:
                        print("NTP sync failed; retrying in 15 minutes.")
                except Exception as e:
                    print("Failed to update NTP; retrying in 15 minutes.", e)
            fetch_and_display_weather_data()
            schedule.schedule_periodic_update(time.ticks_ms())

        if not first_cycle_complete:
            # Made it through one full cycle without a watchdog/crash reboot; stop backing off.
            clear_reboot_backoff()
            first_cycle_complete = True

        button_state, requested = await wait_with_watchdog(
            schedule.wait_ms(time.ticks_ms()), button_state
        )
        if requested:
            schedule.schedule_settings_update(time.ticks_ms(), 0)

# Create an Event Loop
loop = asyncio.get_event_loop()
# Create a task to run the main function
loop.create_task(main())
_thread.start_new_thread(light_candle, ())

try:
    # Run the event loop indefinitely
    loop.run_forever()
except Exception as e:
    print('Error occurred: ', e)
except KeyboardInterrupt:
    hardware.set_candle_duties(100, 100, 100, 100)
    print('Program Interrupted by the user')
    terminateThread = True
