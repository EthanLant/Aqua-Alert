"""AquaAlert base station prototype. Run with --demo to test without BLE."""
import argparse
import asyncio
import csv
import json
import os
import math
import tempfile
import uuid
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from guizero import App, Box, Text, PushButton, ListBox, Window, TextBox, CheckBox

# Daylight dashboard palette
BG = "#EDF2F5"
NAVY = "#132D40"
INK = "#182C3A"
MUTED = "#405564"
AQUA = "#086E83"
WHITE = "#FFFFFF"
RED = "#B42318"
AMBER = "#8A5700"
GREEN = "#17603D"
FONT = "Arial"

BASE = Path(__file__).resolve().parent
DEFAULTS = {'device_name': 'Capstone_ESP32', 'flag_uuid': 'abcd1234-5678-90ab-cdef-1234567890ab', 'scan_timeout': 10, 'reconnect_delay': 3, 'heartbeat_timeout': 8, 'station_name': 'Pool Station 01', 'fullscreen': True, 'alarm_sound': True}
LOG = BASE / 'aquaalert_events.csv'

def stamp():
    return datetime.now().astimezone().isoformat(timespec='seconds')

def validate_settings(settings):
    for key, maximum in (('device_name', 48), ('station_name', 40)):
        value = settings[key]
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
            raise ValueError(f'{key.replace("_", " ")} must contain 1–{maximum} characters')
        settings[key] = value.strip()
    for key, minimum, maximum in (('scan_timeout', 1, 60), ('reconnect_delay', 1, 60), ('heartbeat_timeout', 5, 60)):
        value = settings[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f'{key.replace("_", " ")} must be {minimum}–{maximum} seconds')
    for key in ('fullscreen', 'alarm_sound'):
        if not isinstance(settings[key], bool):
            raise ValueError(f'{key} must be true or false')
    uuid.UUID(settings['flag_uuid'])
    return settings


def load_settings():
    path = BASE / 'settings.json'
    settings = DEFAULTS.copy()
    if path.exists():
        settings.update(json.loads(path.read_text(encoding='utf-8')))
    return validate_settings(settings)


def save_settings_file(settings):
    # Write in the same directory, then atomically replace the existing file.
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=BASE, prefix='settings-', suffix='.tmp', delete=False) as f:
            temp_path = Path(f.name)
            json.dump(settings, f, indent=2)
            f.write('\n')
        os.replace(temp_path, BASE / 'settings.json')
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


class Alarm:
    def __init__(self):
        self.active = False
        self.ack = False
        self.wet = None
    def sample(self, wet):
        self.wet = wet
        if wet and not self.active:
            self.active, self.ack = True, False
            return 'WATER DETECTED'
        if not wet and self.active and self.ack:
            self.active, self.ack = False, False
            return 'ALARM CLEARED'
    def acknowledge(self):
        if not self.active or self.ack:
            return []
        self.ack = True
        events = ['ALARM ACKNOWLEDGED']
        if self.wet is False:
            self.active, self.ack = False, False
            events.append('ALARM CLEARED')
        return events
    def lost(self):
        self.wet = None  # Never interpret lost communications as dry.

class Worker:
    def __init__(self, settings, out, stop):
        self.settings, self.out, self.stop = settings, out, stop
    def send(self, kind, value):
        self.out.put((kind, value, time.monotonic()))
    async def pause(self, seconds):
        end = time.monotonic() + seconds
        while not self.stop.is_set() and time.monotonic() < end:
            await asyncio.sleep(0.1)
    async def run(self):
        from bleak import BleakScanner, BleakClient
        s = self.settings
        while not self.stop.is_set():
            try:
                self.send('status', 'SEARCHING')
                device = await BleakScanner.find_device_by_name(s['device_name'], timeout=s['scan_timeout'])
                if self.stop.is_set():
                    break
                if device is None:
                    self.send('status', 'DEVICE NOT FOUND')
                else:
                    self.send('status', 'CONNECTING')
                    loop = asyncio.get_running_loop()
                    disconnected = asyncio.Event()
                    def on_disconnect(_):
                        loop.call_soon_threadsafe(disconnected.set)
                    async with BleakClient(device, disconnected_callback=on_disconnect, timeout=30) as client:
                        last = time.monotonic()
                        def notification(_, data):
                            nonlocal last
                            if len(data) == 1 and data[0] in (0, 1):
                                last = time.monotonic()
                                self.send('sample', bool(data[0]))
                            else:
                                self.send('detail', 'Invalid BLE flag ignored')
                        await asyncio.wait_for(client.start_notify(s['flag_uuid'], notification), timeout=30)
                        self.send('status', 'CONNECTED')
                        while not self.stop.is_set() and not disconnected.is_set():
                            if time.monotonic() - last > s['heartbeat_timeout']:
                                self.send('status', 'DATA TIMEOUT')
                                break
                            await asyncio.sleep(0.2)
                        self.send('status', 'DISCONNECTED')
            except Exception as exc:
                self.send('detail', f'BLE error: {type(exc).__name__}: {exc!r}')
                self.send('status', 'DISCONNECTED')
            if not self.stop.is_set():
                await self.pause(s['reconnect_delay'])
    def start(self):
        try:
            asyncio.run(self.run())
        except Exception as exc:
            self.send('detail', f'Bluetooth worker stopped: {exc}')
            self.send('status', 'WORKER ERROR')


def log_worker(inbox, out, path):
    while True:
        item = inbox.get()
        if item is None:
            return
        try:
            new = not path.exists() or path.stat().st_size == 0
            with path.open('a', newline='', encoding='utf-8') as f:
                writer = csv.writer(f)
                if new:
                    writer.writerow(['Timestamp', 'Device', 'Event'])
                writer.writerow(item)
        except OSError as exc:
            out.put(('log_error', str(exc), time.monotonic()))

class Dashboard:
    def __init__(self, root, settings, demo):
        self.root, self.settings, self.demo = root, settings, demo
        self.inbox, self.logs = queue.Queue(), queue.Queue()
        self.stop = threading.Event()
        self.alarm = Alarm()
        self.buzzer = None
        self.gpio_factory = None
        self.buzzer_error = None
        self.test_generation = 0
        if not demo and Path("/proc/device-tree/model").exists():
            try:
                from gpiozero import PWMOutputDevice
                from gpiozero.pins.lgpio import LGPIOFactory
                self.gpio_factory = LGPIOFactory()
                self.buzzer = PWMOutputDevice(18, frequency=500, initial_value=0, pin_factory=self.gpio_factory)
            except Exception as exc:
                self.buzzer_error = f"BUZZER UNAVAILABLE: {type(exc).__name__}: {exc}"
                print(self.buzzer_error, flush=True)
                if self.gpio_factory is not None:
                    self.gpio_factory.close()
                    self.gpio_factory = None
        self.status = 'STARTING'
        self.last_rx = None
        self.closing = False
        self.demo_wet = False
        self.demo_online = True
        self.log_error = False
        self.saved_settings = dict(settings)
        self.settings_window = None
        self.settings_busy = False
        self.settings_thread = None
        self.fullscreen = False
        root.when_closed = self.close
        self.build()
        self.logger = threading.Thread(target=log_worker, args=(self.logs, self.inbox, BASE / 'demo_events.csv' if demo else LOG), daemon=True)
        self.logger.start()
        if self.buzzer_error:
            self.event(self.buzzer_error)
            self.footer.value = "BUZZER UNAVAILABLE - check terminal"
            self.footer.text_color = RED
        self.worker = None
        if demo:
            self.set_status('CONNECTED')
            self.demo_tick()
        else:
            self.worker = threading.Thread(target=Worker(settings, self.inbox, self.stop).start, daemon=True)
            self.worker.start()
        self.root.after(100, self.poll)
        self.set_fullscreen(settings['fullscreen'])

    def build(self):
        root = self.root

        def label(parent, text, size=11, color=INK, align='left', bold=False, **kw):
            widget = Text(parent, text=text, size=size, color=color,
                          font=FONT, align=align, **kw)
            widget.tk.configure(font=(FONT, size, 'bold' if bold else 'normal'))
            return widget

        def button(parent, text, command, align='left', primary=False):
            widget = PushButton(parent, text=text, command=command, align=align)
            widget.tk.configure(font=(FONT, 11, 'bold'), relief='flat',
                                borderwidth=0, highlightthickness=1,
                                highlightbackground='#B9C8D1',
                                background=NAVY if primary else '#E2EBF0',
                                foreground=WHITE if primary else NAVY,
                                activebackground=AQUA if primary else '#CDDFE7',
                                activeforeground=WHITE if primary else NAVY,
                                disabledforeground='#52636F', padx=14, pady=9)
            return widget

        header = Box(root, width='fill', height=57, align='top')
        header.bg = NAVY
        brand = Box(header, align='left', width=340, height='fill')
        brand.tk.pack_configure(padx=16, pady=5)
        label(brand, 'AquaAlert', 21, WHITE, align='top', bold=True).tk.configure(anchor='w')
        label(brand, 'LIFEGUARD MONITORING STATION', 9, '#C5DEE7', align='top').tk.configure(anchor='w')
        # Explicit mode labeling keeps simulated data distinct from real monitoring.
        mode = label(header, 'DEMO MODE' if self.demo else 'LIVE MODE', 11,
                     '#FFE1A1' if self.demo else WHITE, align='right', bold=True)
        mode.tk.pack_configure(padx=12)
        settings_button = button(header, 'Settings', self.open_settings, align='right')
        settings_button.tk.configure(padx=10, pady=5)
        settings_button.tk.pack_configure(padx=(0, 4))
        accent = Box(root, width='fill', height=4, align='top')
        accent.bg = AQUA

        body = Box(root, align='top', width='fill', height='fill')
        body.tk.pack_configure(padx=14, pady=8, expand=True, fill='both')
        # Reserve footer first so it stays visible at small screen sizes.
        foot = Box(body, align='bottom', width='fill', height=22)
        self.footer = label(foot, 'Event log: ' + ('demo_events.csv' if self.demo else LOG.name), 9, MUTED)
        self.fullscreen_button = PushButton(foot, text='Enter Fullscreen', command=self.toggle_fullscreen, align='right')
        self.fullscreen_button.tk.configure(font=(FONT, 9, 'bold'), relief='flat', background='#E2EBF0', foreground=NAVY, padx=8, pady=2)
        self.station_label = label(foot, self.settings['station_name'], 9, MUTED, align='right')
        self.station_label.tk.pack_configure(padx=8)
        root.tk.bind('<Escape>', lambda event: self.set_fullscreen(False))

        panel = Box(body, width='fill', height=77, align='top')
        self.labels = {}
        self.tiles = {}
        for i, (key, title) in enumerate((('connection','01  /  CONNECTION'),
                                          ('sensor','02  /  WATER SENSOR'),
                                          ('alarm','03  /  ALARM STATUS'))):
            tile = Box(panel, align='left', width=210, height=74)
            tile.bg = WHITE
            tile.tk.pack_configure(expand=True, fill='both', padx=(0, 6) if i < 2 else 0)
            tile.tk.configure(highlightbackground='#C8D5DD', highlightthickness=1)
            self.tiles[key] = tile
            label(tile, title, 10, MUTED, align='top', bold=True).tk.pack_configure(pady=(8, 2))
            self.labels[key] = label(tile, '--', 16, INK, align='top', bold=True)
            self.labels[key].tk.pack_configure(pady=(0, 4))

        meta = Box(body, width='fill', height=26, align='top')
        self.packet_age = label(meta, 'Last packet: --', 10, MUTED)
        label(meta, 'Wearable: ' + self.settings['device_name'], 10, MUTED, align='right')

        self.banner = Box(body, width='fill', height=91, align='top')
        self.banner.bg = WHITE
        self.banner.tk.pack_configure(pady=(3, 6))
        self.banner.tk.configure(highlightthickness=1, highlightbackground='#C8D5DD')
        self.banner_copy = Box(self.banner, align='left', width=510, height='fill')
        self.banner_copy.tk.pack_configure(padx=12, pady=8)
        self.banner_title = label(self.banner_copy, 'WAITING FOR DATA', 19, INK, align='top', bold=True)
        self.banner_title.tk.configure(anchor='w')
        self.banner_note = label(self.banner_copy, 'Waiting for wearable status.', 10, INK, align='top')
        self.banner_note.tk.configure(anchor='w', wraplength=460, justify='left')
        self.ack_button = button(self.banner, 'Acknowledge\nAlarm', self.acknowledge, align='right', primary=True)
        self.ack_button.tk.pack_configure(padx=12, pady=8)
        self.ack_button.tk.configure(pady=8)

        self.detail = label(body, 'Waiting for data', 9, MUTED, align='top', width='fill')
        self.detail.tk.configure(anchor='w', wraplength=735, justify='left')
        if self.demo:
            controls = Box(body, align='top', width='fill', height=42)
            label(controls, 'SIMULATE', 10, MUTED, bold=True).tk.pack_configure(padx=(0, 8))
            for text, action in [('Water detected', lambda: self.demo_set(True)),
                                 ('Sensor dry', lambda: self.demo_set(False)),
                                 ('Disconnect / reconnect', self.demo_toggle)]:
                btn = button(controls, text, action)
                btn.tk.configure(pady=5, padx=10)
                btn.tk.pack_configure(padx=(0, 5))
        history_header = Box(body, width='fill', height=40, align='top')
        label(history_header, 'Event history', 15, NAVY, bold=True)
        clear = button(history_header, 'Clear Log', self.clear_log, align='right')
        clear.tk.configure(pady=5)
        self.events = ListBox(body, items=[], width='fill', height='fill', scrollbar=True)
        self.events.tk.pack_configure(expand=True, fill='both')
        self.events.bg = WHITE
        # GUIZero ListBox internals vary across versions; style the native list
        # only when present, while retaining the public GUIZero widget API.
        def style_list(widget):
            if widget.winfo_class() == 'Listbox':
                widget.configure(font=(FONT, 11), bg=WHITE, fg=INK,
                                 selectbackground='#D5E8F1', selectforeground=NAVY,
                                 relief='flat', highlightthickness=0)
            for child in widget.winfo_children():
                style_list(child)
        style_list(self.events.tk)
        self.render()

    def set_fullscreen(self, enabled):
        if enabled:
            self.root.set_full_screen()
        else:
            self.root.exit_full_screen()
        self.fullscreen = enabled
        self.fullscreen_button.text = 'Exit Fullscreen' if enabled else 'Enter Fullscreen'

    def toggle_fullscreen(self):
        self.set_fullscreen(not self.fullscreen)

    def hide_settings(self):
        if self.settings_window is not None:
            self.settings_window.hide()

    def open_settings(self):
        if self.alarm.active:
            self.detail.value = 'Resolve the active alarm before opening settings.'
            return
        if self.settings_window is not None:
            self.settings_window.show()
            self.settings_window.tk.lift()
            return
        win = Window(self.root, title='AquaAlert | Settings', width=650, height=420, bg=BG)
        self.settings_window = win
        win.when_closed = self.hide_settings
        title = Text(win, text='System settings', size=22, color=NAVY, font=FONT, align='top')
        title.tk.configure(font=(FONT, 22, 'bold'))
        Text(win, text='Saved locally • Bluetooth changes take effect after restart', size=10, color=MUTED, align='top')
        form = Box(win, width='fill', align='top', layout='grid')
        form.tk.pack_configure(padx=18, pady=8)
        self.fields = {}
        for row, (key, caption, hint) in enumerate((
            ('station_name', 'Station name', 'Display label'),
            ('device_name', 'Wearable BLE name', 'Exact advertised name'),
            ('scan_timeout', 'Scan timeout (s)', '1–60'),
            ('reconnect_delay', 'Reconnect delay (s)', '1–60'),
            ('heartbeat_timeout', 'Data timeout (s)', '5–60; default 8'))):
            lab = Text(form, text=caption, size=11, color=INK, grid=[0,row], align='left')
            lab.tk.grid_configure(padx=(0,12), pady=5, sticky='w')
            entry = TextBox(form, text=str(self.saved_settings[key]), width=24, grid=[1,row])
            entry.text_size = 12
            entry.tk.grid_configure(pady=5, sticky='w')
            Text(form, text=hint, size=9, color=MUTED, grid=[2,row], align='left')
            self.fields[key] = entry
        options = Box(win, width='fill', align='top')
        self.start_full = CheckBox(options, text='Start fullscreen', align='left')
        self.start_full.value = int(self.saved_settings['fullscreen'])
        self.sound = CheckBox(options, text='Alarm sound enabled', align='right')
        self.sound.value = int(self.saved_settings['alarm_sound'])
        options.tk.pack_configure(padx=20, pady=4)
        self.settings_message = Text(win, text='Changes do not interrupt monitoring.', size=10, color=MUTED, align='top', width='fill')
        self.settings_message.tk.configure(wraplength=600)
        actions = Box(win, width='fill', align='bottom')
        actions.tk.pack_configure(padx=18, pady=8)
        self.save_button = PushButton(actions, text='Save Settings', command=self.save_preferences, align='right')
        PushButton(actions, text='Back', command=self.hide_settings, align='left')
        PushButton(actions, text='Test Buzzer', command=self.test_buzzer, align='left')
        for child in actions.children:
            child.tk.configure(font=(FONT, 11, 'bold'), padx=12, pady=6)
        self.save_button.tk.configure(background=NAVY, foreground=WHITE, activebackground=AQUA, activeforeground=WHITE)

    def save_preferences(self):
        if self.settings_busy or self.alarm.active:
            return
        try:
            candidate = dict(self.saved_settings)
            for key, entry in self.fields.items():
                candidate[key] = float(entry.value) if key in ('scan_timeout', 'reconnect_delay', 'heartbeat_timeout') else entry.value
            candidate['fullscreen'] = bool(self.start_full.value)
            candidate['alarm_sound'] = bool(self.sound.value)
            validate_settings(candidate)
        except (ValueError, TypeError) as exc:
            self.settings_message.value = str(exc)
            self.settings_message.text_color = RED
            return
        self.settings_busy = True
        self.save_button.disable()
        self.settings_message.value = 'Saving settings...'
        self.settings_message.text_color = MUTED
        def write():
            try:
                save_settings_file(candidate)
                self.inbox.put(('settings_saved', candidate, time.monotonic()))
            except Exception as exc:
                self.inbox.put(('settings_error', str(exc), time.monotonic()))
        self.settings_thread = threading.Thread(target=write, daemon=True)
        self.settings_thread.start()

    def preferences_saved(self, candidate):
        self.saved_settings = candidate
        # BLE settings stay fixed for the active worker; apply only on restart.
        self.settings['station_name'] = candidate['station_name']
        self.settings['alarm_sound'] = candidate['alarm_sound']
        self.sync_buzzer()
        self.settings['fullscreen'] = candidate['fullscreen']
        self.station_label.value = candidate['station_name']
        self.settings_busy = False
        self.save_button.enable()
        pending = any(candidate[k] != self.settings[k] for k in ('device_name', 'scan_timeout', 'reconnect_delay', 'heartbeat_timeout'))
        self.settings_message.value = 'Saved. Restart to apply Bluetooth changes.' if pending else 'Settings saved. Fullscreen preference applies next launch.'
        self.settings_message.text_color = GREEN
        self.event('SETTINGS SAVED' + (' - BLE RESTART REQUIRED' if pending else ''))

    def clear_log(self):
        # Clear only the visible history; preserve the CSV and pending log writes.
        self.events.clear()

    def event(self, message, save=True):
        self.events.insert(0, f'{datetime.now():%H:%M:%S}  {message}')
        if len(self.events.items) > 200:
            items = self.events.items[:200]
            self.events.clear()
            for item in items:
                self.events.append(item)
        if save:
            self.logs.put((stamp(), 'SIMULATION' if self.demo else self.settings['device_name'], message))

    def set_status(self, status):
        if status != self.status:
            self.status = status
            self.event(status)
        if status != 'CONNECTED':
            self.alarm.lost()
            self.last_rx = None

    def sample(self, wet, received):
        self.last_rx = received
        if self.detail.value == 'Waiting for data':
            self.detail.value = 'Receiving sensor notifications'
        event = self.alarm.sample(wet)
        if event:
            self.event(event)
            if event == 'WATER DETECTED':
                self.hide_settings()
                if self.settings['alarm_sound']:
                    if self.buzzer is None:
                        self.root.tk.bell()
                self.sync_buzzer()

    def acknowledge(self):
        for event in self.alarm.acknowledge():
            self.event(event)
        self.sync_buzzer()
        self.render()

    def sync_buzzer(self):
        if self.buzzer is not None:
            try:
                self.buzzer.value = 0.5 if self.alarm.active and not self.alarm.ack and self.settings["alarm_sound"] else 0
            except Exception as exc:
                self.event(f"BUZZER ERROR: {exc}")
                self.footer.value = "BUZZER ERROR"
                self.footer.text_color = RED

    def test_buzzer(self):
        if self.buzzer is None:
            self.root.tk.bell()
            if self.buzzer_error:
                self.settings_message.value = self.buzzer_error
            return
        self.test_generation += 1
        generation = self.test_generation
        try:
            self.buzzer.value = 0.5
        except Exception as exc:
            self.event(f"BUZZER TEST FAILED: {exc}")
            return
        def finish():
            if not self.closing and generation == self.test_generation:
                self.sync_buzzer()
        self.root.after(1000, finish)

    def render(self):
        healthy = self.status == 'CONNECTED' and self.last_rx is not None
        connection = self.status if self.status != 'CONNECTED' or healthy else 'WAITING FOR DATA'
        self.labels['connection'].value = connection
        self.labels['connection'].text_color = GREEN if healthy else RED if self.status in ('DISCONNECTED','DATA TIMEOUT','WORKER ERROR') else AMBER
        wet = self.alarm.wet
        self.labels['sensor'].value = 'UNKNOWN' if wet is None else 'WET' if wet else 'DRY'
        self.labels['sensor'].text_color = AMBER if wet is None else RED if wet else GREEN
        alarm_text = ('ACKNOWLEDGED' if self.alarm.ack else 'WATER DETECTED') if self.alarm.active else ('CLEAR' if healthy and wet is False else 'UNVERIFIED')
        self.labels['alarm'].value = alarm_text
        self.labels['alarm'].text_color = RED if self.alarm.active else GREEN if alarm_text == 'CLEAR' else AMBER
        self.packet_age.value = ('Last packet: %.1f s ago' % max(0, time.monotonic() - self.last_rx)
                                 if healthy else 'Last packet: unavailable')

        if self.alarm.active:
            bg, fg = '#FDE7E4', RED
            title = 'ALERT ACKNOWLEDGED' if self.alarm.ack else 'WATER DETECTED'
            if not healthy:
                note = 'Connection lost or unverified. Alarm remains active.'
            elif self.alarm.ack:
                note = 'Waiting for the water sensor to return to dry.'
            elif wet is False:
                note = 'Sensor is dry. Acknowledge to clear this alert.'
            else:
                note = 'Check the lifeguard. Acknowledge the alert.'
        elif healthy and wet is False:
            bg, fg = '#E5F2ED', GREEN
            title, note = 'NO ACTIVE ALARMS', 'Wearable connected. Sensor is dry.'
        else:
            bg, fg = '#FFF0D3', AMBER
            title, note = 'MONITORING UNAVAILABLE', 'Waiting for valid sensor data. Check connection.'

        self.banner.bg = bg
        self.banner_copy.bg = bg
        for label, value in ((self.banner_title, title), (self.banner_note, note)):
            label.value = value
            label.bg = bg
            label.text_color = fg
        self.banner.tk.configure(highlightbackground=fg)
        if self.alarm.active and not self.alarm.ack:
            self.ack_button.enable()
            self.ack_button.tk.configure(background=RED, foreground=WHITE,
                                         activebackground='#871D15', activeforeground=WHITE)
        else:
            self.ack_button.disable()
            self.ack_button.tk.configure(background='#D7E1E7', foreground=NAVY)

    def poll(self):
        if self.closing:
            return
        for _ in range(100):
            try:
                kind, value, received = self.inbox.get_nowait()
            except queue.Empty:
                break
            if kind == 'status': self.set_status(value)
            elif kind == 'sample': self.sample(value, received)
            elif kind == 'detail': self.detail.value = value; self.event(value, False)
            elif kind == 'settings_saved': self.preferences_saved(value)
            elif kind == 'settings_error':
                self.settings_busy = False
                self.save_button.enable()
                self.settings_message.value = 'Save failed: ' + value
                self.settings_message.text_color = RED
            elif kind == 'log_error': self.footer.value = 'LOGGING FAILED: ' + value; self.footer.text_color = '#b42318'
        if self.status == 'CONNECTED' and self.last_rx is not None and time.monotonic() - self.last_rx > self.settings['heartbeat_timeout']:
            self.set_status('DATA TIMEOUT')
        self.render()
        self.root.after(100, self.poll)

    def demo_tick(self):
        if self.closing: return
        if self.demo_online: self.sample(self.demo_wet, time.monotonic())
        self.root.after(2000, self.demo_tick)
    def demo_set(self, wet):
        self.demo_wet = wet
        if self.demo_online: self.sample(wet, time.monotonic())
    def demo_toggle(self):
        self.demo_online = not self.demo_online
        self.set_status('CONNECTED' if self.demo_online else 'DISCONNECTED')
        if self.demo_online: self.sample(self.demo_wet, time.monotonic())
    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.buzzer is not None:
            try:
                self.buzzer.off()
                self.buzzer.close()
            except Exception as exc:
                print(f"Buzzer shutdown error: {exc}", flush=True)
        if self.gpio_factory is not None:
            try:
                self.gpio_factory.close()
            except Exception as exc:
                print(f"GPIO shutdown error: {exc}", flush=True)
        self.stop.set()
        self.event('APPLICATION STOPPED')
        self.logs.put(None)
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true', help='simulate sensor and BLE without hardware')
    args = parser.parse_args()
    settings = load_settings()
    if not args.demo:
        try:
            import bleak
        except ImportError:
            parser.error('Install Bleak first: python -m pip install bleak')
    root = App(title='AquaAlert' + (' - SIMULATION' if args.demo else ''), width=800, height=480, bg=BG)
    app = Dashboard(root, settings, args.demo)
    try:
        root.display()
    finally:
        if not app.closing:
            app.close()
        if app.settings_thread:
            app.settings_thread.join(timeout=2)
        app.logger.join(timeout=2)
        if app.worker:
            app.worker.join(timeout=3)

if __name__ == '__main__':
    main()
