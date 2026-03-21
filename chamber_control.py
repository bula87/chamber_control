import asyncio
import json
import requests
import signal
import socket
from datetime import datetime
import websockets
import os

# --- CONFIG LOADER ---
def load_config():
    config_path = os.path.join(os.path.dirname(__file__), 'config.txt')
    try:
        with open(config_path, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"FAILED TO LOAD CONFIG: {e}")
        # Fallback defaults if file is missing
        return {
            "DEBUG": False, "LOG_INFO": True,
            "PRINTER_IP": "127.0.0.1", "PANDA_IP": "127.0.0.1",
            "FILAMENT_TEMP_MAP": {"PLA": 0, "PETG": 40, "REST": 60}
        }

CONFIG = load_config()

# Assign variables from CONFIG
DEBUG = CONFIG.get("DEBUG", False)
LOG_INFO = CONFIG.get("LOG_INFO", True)
PRINTER_IP = CONFIG.get("PRINTER_IP")
PANDA_IP = CONFIG.get("PANDA_IP")
PANDA_URI = f"ws://{PANDA_IP}/ws"
MOONRAKER_URL = f"http://{PRINTER_IP}:{CONFIG.get('MOONRAKER_PORT', 7125)}"

FILAMENT_TEMP_MAP = CONFIG.get("FILAMENT_TEMP_MAP")
TEMP_OVERSHOOT_BUFFER = CONFIG.get("TEMP_OVERSHOOT_BUFFER", 2)
TEMP_OVERSHOOT_RESUME = CONFIG.get("TEMP_OVERSHOOT_RESUME", 2)
ABSOLUTE_SAFETY_LIMIT = CONFIG.get("ABSOLUTE_SAFETY_LIMIT", 75.0)

class ChamberController:
    def __init__(self):
        self.is_running = True
        self.initial_sync_done = False
        self.last_state = None
        self.last_filename = None
        self.panda_work_on = -1
        self.panda_set_temp = -1
        self.panda_internal_temp = 0.0
        self.panda_work_mode = -1
        self.command_in_progress = False
        self.target_temp_for_material = 0
        self.overshoot_active = False

    def get_timestamp(self):
        return datetime.now().strftime("%H:%M:%S")

    def log(self, category, msg):
        """Central logging logic with flag filtering."""
        if category == "DEBUG" and not DEBUG:
            return
        if category == "INFO" and not LOG_INFO:
            return
        # Display logic
        print(f"[{self.get_timestamp()}] [{category}] {msg}")

    def check_connections(self):
        """Validates that the configured IPs are reachable on the required ports."""
        targets = [
            {"name": "Snapmaker U1 (Moonraker)", "ip": PRINTER_IP, "port": 7125},
            {"name": "Panda Breath", "ip": PANDA_IP, "port": 80}
        ]
        
        all_passed = True
        self.log("INIT", "Validating network connectivity...")
        
        for target in targets:
            try:
                # Attempt to open a socket connection with a 3-second timeout
                with socket.create_connection((target["ip"], target["port"]), timeout=3):
                    self.log("INIT", f"  [OK] Connected to {target['name']} at {target['ip']}")
            except (socket.timeout, ConnectionRefusedError, OSError):
                self.log("ERROR", f"Could not connect to {target['name']}!")
                self.log("ERROR", f"        Check if {target['ip']} is correct and device is ON.")
                all_passed = False
        
        if not all_passed:
            self.log("FATAL", "Connection check failed. Exiting script.")
            exit(1)

    def print_header(self):
        if not LOG_INFO: return
        print("\n" + "="*65)
        print(f"[{self.get_timestamp()}] INITIALIZING CHAMBER CONTROL")
        print(f"Settings:")
        print(f"Snapmaker U1 IP:    {PRINTER_IP}")
        print(f"Panda Breath IP:    {PANDA_IP}")
        print(f"Overshoot Limits:   [-{TEMP_OVERSHOOT_RESUME}°C,+{TEMP_OVERSHOOT_BUFFER}°C]")
        print(f"Safety Cutoff:      {ABSOLUTE_SAFETY_LIMIT}°C")
        print("="*65)
        self.log("INFO", "Controller Active. Monitoring Klipper [K] and Panda [P].\n")

    def print_status_dashboard(self, state, filename, k_data):
        if not LOG_INFO: return
        
        status_text = "Active print..." if state == "printing" else "Idle..."
        self.log("INFO", "Current Printer Status:")
        print("="*55)
        print(f" SNAPMAKER U1 - {status_text}")
        print(f" File: {filename if filename else ''}")
        print("="*55)
        
        # Fetch the list of filaments (e.g., ["PETG", "TPU", "PLA", "PLA"])
        filaments = self.get_filament_list(filename)
        
        for i in range(4):
            t_key = f"extruder{'' if i==0 else i}"
            temp = k_data.get(t_key, {}).get('temperature', 0.0)
            target = k_data.get(t_key, {}).get('target', 0.0)
            prefix = "[ACTIVE] " if target > 0 else "         "
            
            # Map the filament by tool index
            fil_name = filaments[i] if i < len(filaments) else "---"
            print(f" {prefix}Tool {i}: {temp:5.1f}°C / {int(target):3}°C | Filament: {fil_name}")
        
        print("-" * 55)
        bed_temp = k_data.get('heater_bed', {}).get('temperature', 0.0)
        chamb_temp = k_data.get('temperature_sensor cavity', {}).get('temperature', 0.0)
        print(f"   Bed: {bed_temp:.1f}°C | Chamber: {chamb_temp:.1f}°C")
        print("-" * 55 + "\n")

    def log_panda_status(self):
        if not LOG_INFO: return
        p_power = "ON" if self.panda_work_on == 1 else "OFF"
        # 1 = Auto, 2 = Manual
        p_mode = "Auto" if self.panda_work_mode == 1 else "Manual"
        
        self.log("INFO", "Current Panda Breath Status:")
        print("="*55)
        print(f" Power status: {p_power}")
        print(f" Mode:         {p_mode}")
        print(f" Target temp.: {self.panda_set_temp}°C")
        print("="*55 + "\n")

    def update_panda_vars(self, data):
        s = data.get("settings", {})
        
        # Track old values to detect changes
        old_on = self.panda_work_on
        old_mode = self.panda_work_mode
        old_temp = self.panda_set_temp

        if "warehouse_temper" in s: self.panda_internal_temp = float(s["warehouse_temper"])
        if "work_on" in s: self.panda_work_on = int(s["work_on"])
        if "set_temp" in s: self.panda_set_temp = int(s["set_temp"])
        if "work_mode" in s: self.panda_work_mode = int(s["work_mode"])
        if "fw_version" in s and not self.initial_sync_done:
            self.initial_sync_done = True

        # Only log if values actually changed and we are past the very first sync
        if self.initial_sync_done:
            if (self.panda_work_on != old_on or 
                self.panda_work_mode != old_mode or 
                self.panda_set_temp != old_temp):
                self.log_panda_status()

    async def panda_listener(self):
      while self.is_running:
          try:
              # We connect, ask, and close every 10 seconds
              async with websockets.connect(PANDA_URI, open_timeout=5) as ws:
                  await ws.send(json.dumps({"query": 1}))
                  # Wait for the response
                  msg = await asyncio.wait_for(ws.recv(), timeout=5.0)
                  data = json.loads(msg)
                  self.update_panda_vars(data)
                  # Connection closes automatically here when leaving "with" block
          except Exception as e:
              self.log("DEBUG", f"Panda Poll Hint: {e}")
          
          # Wait 10 seconds before asking again
          await asyncio.sleep(10)

    async def send_panda_command(self, temp, manual_mode=True, power_on=True, force=False):
        if self.command_in_progress and not force: return False
        
        t_on = 1 if power_on else 0
        t_mode = 2 if manual_mode else 1
        
        # Checking here t_on instead of power_on because response json has it represented as 0 or 1... not json boolean
        if not force and self.panda_set_temp == temp and self.panda_work_mode == t_mode and self.panda_work_on == t_on:
            return True

        self.command_in_progress = True
        # Passing here power_on instead of t_on because panda breath firmware is expecting json boolean, not number 0 or 1...
        payload = {"settings": {"work_on": power_on, "work_mode": t_mode, "set_temp": int(temp)}}
        
        try:
            self.log("DEBUG", f"Panda TX -> {json.dumps(payload)}")
            async with websockets.connect(
                    PANDA_URI, 
                    open_timeout=10, 
                    ping_interval=30,  # Send a ping every 30 seconds instead of 20
                    ping_timeout=20    # Wait 20 seconds for a reply instead of 10
                ) as ws:
                await ws.send(json.dumps(payload))
                await ws.send(json.dumps({"query": 1}))
                for _ in range(5):
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        self.update_panda_vars(json.loads(msg))
                    except: pass
                    if temp == 0:
                        if (self.panda_set_temp == 0 and self.panda_work_mode == t_mode) or self.panda_work_on == 0: return True
                    elif self.panda_set_temp == temp and self.panda_work_mode == t_mode and self.panda_work_on == t_on: return True
            return False
        except: return False
        finally: self.command_in_progress = False
        
    async def send_panda_mode(self, manual_mode=True, force=False):
        if self.command_in_progress and not force: return False
        t_mode = 2 if manual_mode else 1
        
        if not force and self.panda_work_mode == t_mode:
            return True

        self.command_in_progress = True
        payload = {"settings": {"work_mode": t_mode}}
        try:
            self.log("DEBUG", f"Panda TX -> {json.dumps(payload)}")
            async with websockets.connect(
                    PANDA_URI, 
                    open_timeout=10, 
                    ping_interval=30,  # Send a ping every 30 seconds instead of 20
                    ping_timeout=20    # Wait 20 seconds for a reply instead of 10
                ) as ws:
                await ws.send(json.dumps(payload))
                await ws.send(json.dumps({"query": 1}))
                for _ in range(5):
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        self.update_panda_vars(json.loads(msg))
                    except: pass
                    if self.panda_work_mode == t_mode: return True
            return False
        except: return False
        finally: self.command_in_progress = False

    async def send_panda_temp(self, temp, force=False):
        self.log("DEBUG", f"Command send_panda_temp: {temp}")
        if self.command_in_progress and not force: return False
        
        if not force and self.panda_set_temp == temp:
            return True

        self.command_in_progress = True
        payload = {"settings": {"set_temp": int(temp)}}
        
        try:
            self.log("DEBUG", f"Panda TX -> {json.dumps(payload)}")
            async with websockets.connect(
                    PANDA_URI, 
                    open_timeout=10, 
                    ping_interval=30,  # Send a ping every 30 seconds instead of 20
                    ping_timeout=20    # Wait 20 seconds for a reply instead of 10
                ) as ws:
                await ws.send(json.dumps(payload))
                await ws.send(json.dumps({"query": 1}))
                for _ in range(5):
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        self.update_panda_vars(json.loads(msg))
                    except: pass
                    if self.panda_set_temp == temp: return True
            return False
        except: return False
        finally: self.command_in_progress = False
        
    async def send_panda_power(self, power_on=True, force=False):
        if self.command_in_progress and not force: return False
        
        t_on = 1 if power_on else 0
        
        if not force and self.panda_work_on == t_on:
            return True

        self.command_in_progress = True
        payload = {"settings": {"work_on": power_on}}
        
        try:
            self.log("DEBUG", f"Panda TX -> {json.dumps(payload)}")
            async with websockets.connect(
                    PANDA_URI, 
                    open_timeout=10, 
                    ping_interval=30,  # Send a ping every 30 seconds instead of 20
                    ping_timeout=20    # Wait 20 seconds for a reply instead of 10
                ) as ws:
                await ws.send(json.dumps(payload))
                await ws.send(json.dumps({"query": 1}))
                for _ in range(5):
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        self.update_panda_vars(json.loads(msg))
                    except: pass
                    if self.panda_work_on == t_on: return True
            return False
        except: return False
        finally: self.command_in_progress = False


    def get_filament_list(self, filename):
        """Returns a list of filament types parsed from semicolon string."""
        if not filename: return ["---", "---", "---", "---"]
        try:
            url = f"{MOONRAKER_URL}/server/files/metadata?filename={filename}"
            response = requests.get(url, timeout=1)
            self.log("DEBUG", f"Moonraker Metadata RX: {response.text}")
            r_json = response.json()
            raw = r_json.get('result', {}).get('filament_type', "")
            if not raw: return ["UNKNOWN"] * 4
            
            # Split "PETG;TPU;PLA;PLA" -> ["PETG", "TPU", "PLA", "PLA"]
            parts = [p.strip().upper() for p in raw.split(';')]
            # Ensure we have at least 4 elements
            while len(parts) < 4: parts.append("---")
            return parts
        except Exception as e:
            self.log("DEBUG", f"Metadata Error: {e}")
            return ["UNKNOWN"] * 4

    async def monitor_loop(self):
        self.print_header()
        
        # Give the listener 15 seconds to sync, otherwise warn and continue
        sync_timeout = 15 
        while not self.initial_sync_done and self.is_running and sync_timeout > 0:
            if sync_timeout % 5 == 0:
                self.log("INIT", f"Waiting for Panda sync... ({sync_timeout}s left)")
            await asyncio.sleep(1)
            sync_timeout -= 1
            
        if not self.initial_sync_done:
            self.log("WARNING", "Initial Panda sync failed/timed out. Proceeding anyway...")

        while self.is_running:
            try:
                q = "print_stats&temperature_sensor cavity&heater_bed&extruder&extruder1&extruder2&extruder3"
                response = requests.get(f"{MOONRAKER_URL}/printer/objects/query?{q}", timeout=2)
                self.log("DEBUG", f"Klipper RX: {response.text}")
                
                k_data = response.json()['result']['status']
                
                state = k_data['print_stats']['state']
                file = k_data['print_stats']['filename']
                k_chamb = k_data['temperature_sensor cavity']['temperature']
                k_bed = k_data['heater_bed']['temperature']
                k_bed_t = k_data['heater_bed']['target']

                if state != self.last_state or file != self.last_filename:
                    # Dashboard print happens once per state change
                    self.print_status_dashboard(state, file, k_data)
                    
                    if state == "printing":
                        # For the logic, we find the first ACTIVE tool's filament
                        fil_list = self.get_filament_list(file)
                        active_fil = "REST"
                        for i in range(4):
                            t_key = f"extruder{'' if i==0 else i}"
                            if k_data.get(t_key, {}).get('target', 0) > 0:
                                active_fil = fil_list[i]
                                break
                        
                        self.target_temp_for_material = FILAMENT_TEMP_MAP.get(active_fil, FILAMENT_TEMP_MAP["REST"])
                        self.log("EVENT", f"Detected Active Job ({file}) | Primary Filament: {active_fil} -> Panda Target: {self.target_temp_for_material}°C")
                    else:
                        self.target_temp_for_material = 0
                        self.log("EVENT", "No Active Jobs -> Ensuring Panda target temp set to 0°C and power off")
                    self.last_state, self.last_filename = state, file

                # Power/Overshoot logic
                d_temp, d_manual_mode, d_power = self.target_temp_for_material, (state == "printing" and self.target_temp_for_material > 0), (state == "printing")
                if k_chamb >= ABSOLUTE_SAFETY_LIMIT:
                    d_temp, d_manual_mode, d_power = 0, False, False
                elif state == "printing":
                    if k_chamb >= (self.target_temp_for_material + TEMP_OVERSHOOT_BUFFER):
                        if not self.overshoot_active: 
                            self.log("INFO", f"Overshoot: [K]Chamber {k_chamb}°C > {(self.target_temp_for_material + TEMP_OVERSHOOT_BUFFER)}°C")
                        self.overshoot_active = True
                    elif self.overshoot_active and k_chamb <= (self.target_temp_for_material - TEMP_OVERSHOOT_RESUME):
                        self.overshoot_active = False

                if self.overshoot_active: d_temp = 0
                asyncio.create_task(self.send_panda_command(d_temp, d_manual_mode, d_power))

                safety_str = "True" if k_chamb >= ABSOLUTE_SAFETY_LIMIT else "False"
                self.log("INFO", f"Printer[K]: Chamber temp. {k_chamb:.1f}°C/--°C | Bed temp. {k_bed:.1f}°C/{int(k_bed_t)}°C")
                self.log("INFO", f"Panda[P]:   Chamber temp. {self.panda_internal_temp:.1f}°C/{self.panda_set_temp}°C | PowerOn {self.panda_work_on == 1} | ManualMode {self.panda_work_mode == 2} | Overshoot: {self.overshoot_active} | Safety: {safety_str}")

            except Exception as e: 
                self.log("DEBUG", f"Monitor Exception: {e}")
            await asyncio.sleep(5)

            # This 5-second sleep is what caused the delay before.
            # We check is_running every 0.1s to make shutdown feel "snappy".
            for _ in range(50): 
                if not self.is_running: break
                await asyncio.sleep(0.1)

    def stop(self, *args):
        # Triggered INSTANTLY by the signal handler
        if self.is_running:
            self.log("INFO", "Stopping threads, please wait...")
            self.is_running = False

async def main():
    c = ChamberController()
    
    c.check_connections()
    
    loop = asyncio.get_running_loop()
    try:
    # Unix only
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, c.stop)
    except NotImplementedError:
    # Windows Fallback
        signal.signal(signal.SIGINT, lambda s, f: c.stop())
        try:
            signal.signal(signal.SIGTERM, lambda s, f: c.stop())
        except (OSError, AttributeError):
            pass
    
    # Run tasks
    try:
        await asyncio.gather(c.panda_listener(), c.monitor_loop())
    except asyncio.CancelledError:
        pass

    # Final Shutdown Procedure

    c.log("INFO", "SHUTDOWN: Sending 0°C safety command...")
    success = False
    for attempt in range(1, 4):
        if await c.send_panda_temp(temp=0, force=True):
            c.log("SUCCESS", f"Panda confirmed 0°C on attempt {attempt}.")
            success = True
            break
        else:
            c.log("RETRY", f"Attempt {attempt} failed, retrying...")
            await asyncio.sleep(3)

    if not success:
        c.log("WARNING", f"Panda did not confirm 0°C. Check hardware manually!")

    c.log("INFO", "SHUTDOWN: Sending switch to auto mode command...")
    success = False
    for attempt in range(1, 4):
        if await c.send_panda_mode(manual_mode=False, force=True):
            c.log("SUCCESS", f"Panda confirmed auto mode on attempt {attempt}.")
            success = True
            break
        else:
            c.log("RETRY", f"Attempt {attempt} failed, retrying...")
            await asyncio.sleep(3)

    if not success:
        c.log("WARNING", f"Panda did not confirm switch to auto mode. Check hardware manually!")
        
    c.log("INFO", "SHUTDOWN: Sending power off command...")
    success = False
    for attempt in range(1, 4):
        if await c.send_panda_power(power_on=False, force=True):
            c.log("SUCCESS", f"Panda confirmed power off on attempt {attempt}.")
            success = True
            break
        else:
            c.log("RETRY", f"Attempt {attempt} failed, retrying...")
            await asyncio.sleep(3)

    if not success:
        c.log("WARNING", f"Panda did not confirm power off. Check hardware manually!")
    
    c.log("INFO", f"Final Panda Temp: {c.panda_internal_temp}°C. Goodbye.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
