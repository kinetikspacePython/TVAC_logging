#!/usr/bin/env python
"""
Rigol DP832 power supply driver (LAN on port 5555, or USBTMC file).

Based on https://github.com/hollanderic/dp832/ (no license/copyright information provided, 11/02/2025),
reworked so it is safe to use from several threads:

  * one lock around every command AND its answer  -> commands never overlap (no "invalid command" beeps)
  * a short pause between commands (command_gap)   -> the DP832 is slow and dislikes command bursts
  * answers are read up to the newline              -> no half or merged answers
  * socket timeout + exceptions, never exit()       -> a dead connection cannot freeze the program
  * the background loop measures every loop_period  -> instead of hammering the Rigol nonstop
  * the loop also reads the real output state       -> see when the Rigol switched an output off itself (OCP/OVP)
  * the loop reads the Rigol's error list           -> if it beeps, the log says exactly why

Same public functions as before: On, Off, AllOn, AllOff, SetVoltage, SetCurrent, SetOVP, SetOCP,
OvpOn/Off, OcpOn/Off, GetState, Measure*, configure_with_dict, update_state, measure,
get_current_values, print_state, start_loop, stop_loop.
"""
import time
import socket
import threading
import logging


class RigolDP832_mock:


    #===========================================================
    def __init__(self):
        pass


    #===========================================================
    def GetState(self, channel):
        return {"State": "OFF", "VLimit": 10.2, "ILimit": 2.2, "V": 1.1, "I": 2.2, "P": 2.42}


class RigolDP832:


    #===========================================================
    def __init__(self, fname="/dev/usbtmc3", ip=None, port=5555, name="DP832 1", settings_dict=None,
                 timeout=2.0, command_gap=0.05, loop_period=0.5, channels=(1, 2, 3)):
        """
        ip            LAN address (None = use the USBTMC file `fname`)
        timeout       s, max wait for an answer; then an exception, never a freeze
        command_gap   s, minimum pause between two commands
        loop_period   s, pause between two measurement rounds of the background loop
        channels      channels the background loop measures
        Raises ConnectionError if the power supply cannot be reached.
        """
        self.ip = ip
        self.port = port
        self.name = name
        self.timeout = timeout
        self.command_gap = command_gap
        self.loop_period = loop_period
        self.channels = list(channels)
        self.log = logging.getLogger(name)

        self.connected = False
        self.clientsock = None
        self.fd = None
        self._rx = b""                            # bytes received but not yet returned
        self._last_command = 0.0

        self.frame_thread = None
        self.loop_running = False
        self.last_update = None                   # time of the last successful measurement round

        self.lock_values     = threading.Lock()   # protects the measured values below
        self.lock_connection = threading.RLock()  # one command (+ its answer) at a time

        self.voltages = {1: 0.0, 2: 0.0, 3: 0.0}
        self.currents = {1: 0.0, 2: 0.0, 3: 0.0}
        self.powers   = {1: 0.0, 2: 0.0, 3: 0.0}
        self.states_OnOff = {1: "OFF", 2: "OFF", 3: "OFF"}      # real output state, read from the Rigol
        self.voltage_setpoints = {1: 0.0, 2: 0.0, 3: 0.0}
        self.current_setpoints = {1: 0.0, 2: 0.0, 3: 0.0}
        self.ovp_setttings = {1: 0, 2: 0, 3: 0}
        self.ocp_setttings = {1: 0, 2: 0, 3: 0}

        self._connect(fname)

        self.Off(3)
        self.Off(2)
        self.Off(1)

        if settings_dict:
            self.configure_with_dict(settings_dict)

        self.check_errors("after connecting and configuring")


    #===========================================================
    def _connect(self, fname):
        if self.ip:
            try:
                self.clientsock = socket.create_connection((self.ip, self.port), timeout=self.timeout)
                self.clientsock.settimeout(self.timeout)   # stays set: a missing answer raises, never hangs
            except OSError as e:
                raise ConnectionError(f"cannot connect to {self.ip}:{self.port}: {e}") from e
            self.log.info(f"connected to {self.ip}:{self.port}")
        else:
            try:
                self.fd = open(fname, "w+", buffering=1)
            except IOError as e:
                raise ConnectionError(f"cannot open {fname}: {e.strerror}") from e
        self.connected = True


    #===========================================================
    def isConnected(self):
        return self.connected


    #===========================================================
    def close(self):
        self.stop_loop()
        with self.lock_connection:
            if self.clientsock:
                self.clientsock.close()
            if self.fd:
                self.fd.close()
            self.connected = False


    #===========================================================
    #   LOW LEVEL: every byte to and from the Rigol goes through here
    #===========================================================

    def _wait_gap(self):
        """Keeps at least command_gap between two commands."""
        wait = self.command_gap - (time.time() - self._last_command)
        if wait > 0:
            time.sleep(wait)


    #===========================================================
    def _send(self, command):
        if not command.endswith("\n"):
            command += "\n"
        self._wait_gap()
        try:
            if self.ip:
                self.clientsock.sendall(command.encode("ascii"))
            else:
                self.fd.write(command)
        except OSError as e:
            self.connected = False
            raise ConnectionError(f"{self.name}: send failed ({command.strip()}): {e}") from e
        finally:
            self._last_command = time.time()


    #===========================================================
    def _receive_line(self):
        """Reads exactly one answer (up to the newline)."""
        if not self.ip:
            return self.fd.readline().strip()
        try:
            while b"\n" not in self._rx:
                chunk = self.clientsock.recv(1024)
                if not chunk:
                    raise ConnectionError("connection closed by the power supply")
                self._rx += chunk
        except socket.timeout as e:
            self._rx = b""                        # throw away whatever half answer we had
            raise TimeoutError(f"{self.name}: no answer within {self.timeout} s") from e
        except OSError as e:
            self.connected = False
            raise ConnectionError(f"{self.name}: receive failed: {e}") from e
        line, self._rx = self._rx.split(b"\n", 1)
        return line.decode("ascii", errors="replace").strip()


    #===========================================================
    def Write(self, command):
        """Command without an answer (e.g. On/Off/Set...)."""
        with self.lock_connection:
            self._send(command)


    #===========================================================
    def Query(self, command):
        """Command WITH an answer: send and read under one lock, so nothing can get in between."""
        with self.lock_connection:
            self._send(command)
            return self._receive_line()


    #===========================================================
    def Read(self):
        """Kept for old scripts. Prefer Query(), which cannot be interrupted by another thread."""
        with self.lock_connection:
            return self._receive_line()


    #===========================================================
    def check_errors(self, context=""):
        """Reads the Rigol's error list (:SYST:ERR?) and logs every entry. Returns the list."""
        errors = []
        for _ in range(20):
            try:
                answer = self.Query(":SYST:ERR?")
            except (TimeoutError, ConnectionError):
                break
            if answer.startswith("0,") or answer.startswith("+0,") or not answer:
                break
            errors.append(answer)
        for e in errors:
            self.log.warning(f"Rigol reports error {context}: {e}")
        return errors


    #===========================================================
    #   OUTPUTS
    #===========================================================

    def On(self, channel):
        self.Write(":OUTP:STAT CH%d,ON" % channel)


    #===========================================================
    def Off(self, channel):
        self.Write(":OUTP:STAT CH%d,OFF" % channel)


    #===========================================================
    def AllOn(self):
        for ch in range(1, 4):
            self.On(ch)


    #===========================================================
    def AllOff(self):
        for ch in range(1, 4):
            self.Off(ch)


    #===========================================================
    def GetOutputState(self, channel):
        """'ON' or 'OFF' as the Rigol reports it (it switches off by itself on OCP/OVP)."""
        return self.Query(":OUTP? CH%d" % channel).upper()


    #===========================================================
    def Bounce(self, channel, delay=1.0):
        volt = self.GetVoltageSetPoint(channel)
        self.SetVoltage(channel, 0.0)
        time.sleep(delay)
        self.SetVoltage(channel, volt)


    #===========================================================
    #   SET POINTS AND PROTECTION
    #===========================================================

    def __SetLimit(self, channel, tag, limit):
        self.Write(":SOUR%d:%s:IMM %.3f" % (channel, tag, limit))


    #===========================================================
    def SetVoltage(self, channel, voltage):
        self.__SetLimit(channel, "VOLT", voltage)


    #===========================================================
    def SetCurrent(self, channel, current):
        self.__SetLimit(channel, "CURR", current)


    #===========================================================
    def __SetProtectionLevel(self, channel, tag, limit):
        self.Write(":SOUR%d:%s:PROT %.3f" % (channel, tag, limit))


    #===========================================================
    def SetOCP(self, channel, limit):
        self.__SetProtectionLevel(channel, "CURR", limit)


    #===========================================================
    def SetOVP(self, channel, limit):
        self.__SetProtectionLevel(channel, "VOLT", limit)


    #===========================================================
    def __SetProtectionState(self, channel, tag, state):
        self.Write(":SOUR%d:%s:PROT:STAT %s" % (channel, tag, state))


    #===========================================================
    def OcpOn(self, channel):
        self.__SetProtectionState(channel, "CURR", "ON")


    #===========================================================
    def OcpOff(self, channel):
        self.__SetProtectionState(channel, "CURR", "OFF")


    #===========================================================
    def OvpOn(self, channel):
        self.__SetProtectionState(channel, "VOLT", "ON")


    #===========================================================
    def OvpOff(self, channel):
        self.__SetProtectionState(channel, "VOLT", "OFF")


    #===========================================================
    def configure_with_dict(self, psu_settings):
        """{channel: {"voltage": V, "current": A, "ovp": V, "ocp": A}}"""
        for channel_id, settings in psu_settings.items():
            self.SetVoltage(channel_id, settings["voltage"])
            self.SetCurrent(channel_id, settings["current"])

            if "ovp" in settings:
                self.SetOVP(channel_id, settings["ovp"])
                self.ovp_setttings[channel_id] = settings["ovp"]
                self.OvpOn(channel_id)
            if "ocp" in settings:
                self.SetOCP(channel_id, settings["ocp"])
                self.ocp_setttings[channel_id] = settings["ocp"]
                self.OcpOn(channel_id)


    #===========================================================
    #   READING VALUES
    #===========================================================

    def GetSetPoint(self, channel, tag):
        try:
            return float(self.Query(":SOUR%d:%s?" % (channel, tag)))
        except ValueError:
            return 0.0


    #===========================================================
    def GetVoltageSetPoint(self, channel):
        return self.GetSetPoint(channel, "VOLT")


    #===========================================================
    def GetCurrentSetPoint(self, channel):
        return self.GetSetPoint(channel, "CURR")


    #===========================================================
    def Measure(self, channel, tag):
        try:
            return float(self.Query(":MEAS:%s? CH%d" % (tag, channel)))
        except ValueError:
            return 0.0


    #===========================================================
    def MeasureVoltage(self, channel):
        return self.Measure(channel, "VOLT")


    #===========================================================
    def MeasureCurrent(self, channel):
        return self.Measure(channel, "CURR")


    #===========================================================
    def MeasurePower(self, channel):
        return self.Measure(channel, "POWE")


    #===========================================================
    def GetState(self, channel):
        retval = {}
        retval["State"] = self.GetOutputState(channel)
        retval["VLimit"] = self.GetVoltageSetPoint(channel)
        retval["ILimit"] = self.GetCurrentSetPoint(channel)
        retval["V"] = self.MeasureVoltage(channel)
        retval["I"] = self.MeasureCurrent(channel)
        retval["P"] = self.MeasurePower(channel)
        return retval


    #===========================================================
    def update_state(self, channel_id_list=[1, 2, 3]):
        for channel_id in channel_id_list:
            state = self.GetState(channel_id)
            with self.lock_values:
                self.voltages[channel_id] = state["V"]
                self.currents[channel_id] = state["I"]
                self.powers[channel_id] = state["P"]
                self.states_OnOff[channel_id] = state["State"]
                self.voltage_setpoints[channel_id] = state["VLimit"]
                self.current_setpoints[channel_id] = state["ILimit"]


    #===========================================================
    def measure(self, channel_id_list=[1, 2, 3]):
        """Measures V, I and the output state of each channel and stores them."""
        for ch in channel_id_list:
            v = self.MeasureVoltage(ch)
            i = self.MeasureCurrent(ch)
            state = self.GetOutputState(ch)
            with self.lock_values:
                self.voltages[ch] = v
                self.currents[ch] = i
                self.powers[ch] = v * i
                self.states_OnOff[ch] = state
        self.last_update = time.time()


    #===========================================================
    def get_current_values(self, channel_id_list=[1, 2, 3]):
        """Latest measured values: {ch: {"V": .., "I": .., "P": .., "State": "ON"/"OFF"}}"""
        retval = {}
        with self.lock_values:
            for ch in channel_id_list:
                retval[ch] = {"V": self.voltages[ch], "I": self.currents[ch],
                              "P": self.powers[ch], "State": self.states_OnOff[ch]}
        return retval


    #===========================================================
    def data_age(self):
        """Seconds since the last successful measurement round."""
        return float("inf") if self.last_update is None else time.time() - self.last_update


    #===========================================================
    def print_state(self, channel_id_list=[1, 2, 3]):
        values = self.get_current_values(channel_id_list)
        info_text = "\n+-" + "-" * 10 * 4 + "-\n"
        info_text += f"| Rigol DP832 State ({self.name}; IP: {self.ip}) \n"
        info_text += "+-" + "-" * 8 + "-+-" + "-" * 8 + "-+-" + "-" * 8 + "-+-" + "-" * 8 + "-+-" + "-" * 8 + "\n"
        info_text += f"| {'Channel':<8} | {'Output':<8} | {'Voltage':<8} | {'Current':<8} | {'Power':<8}\n"
        info_text += "+-" + "-" * 8 + "-+-" + "-" * 8 + "-+-" + "-" * 8 + "-+-" + "-" * 8 + "-+-" + "-" * 8 + "\n"
        for ch, v in values.items():
            info_text += f"| {ch:<8} | {v['State']:<8} | {v['V']:<8.3f} | {v['I']:<8.3f} | {v['P']:<8.4f}\n"
        self.log.info(info_text)


    #===========================================================
    #   BACKGROUND LOOP
    #===========================================================

    def loop(self):
        """Measures every loop_period and logs any error the Rigol reports (the cause of a beep)."""
        while self.loop_running:
            try:
                self.measure(channel_id_list=self.channels)
                self.check_errors("during operation")
            except (TimeoutError, ConnectionError) as e:
                self.log.warning(f"measurement failed: {e}")
            time.sleep(self.loop_period)


    #===========================================================
    def start_loop(self):
        self.frame_thread = threading.Thread(daemon=True, target=self.loop, name=self.name)
        self.loop_running = True
        self.frame_thread.start()


    #===========================================================
    def stop_loop(self):
        self.loop_running = False
        if self.frame_thread is not None and self.frame_thread is not threading.current_thread():
            self.frame_thread.join()
            self.frame_thread = None
