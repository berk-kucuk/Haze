import os
import re
import shutil
import subprocess
import tempfile
import threading

import stem
import stem.control

from ..network import ports

# Seconds tor gets to bootstrap. Through a bridge it takes longer: snowflake in
# particular has to find a volunteer proxy first.
_DIRECT_TIMEOUT = 90.0
_BRIDGE_TIMEOUT = 300.0

_BOOTSTRAPPED = re.compile(r"Bootstrapped (\d+)%")
_PROBLEM = re.compile(r"\[(?:warn|err)\] (.*)$")


class TorController:
    def __init__(self):
        self._tor_process = None
        self._controller: stem.control.Controller | None = None
        self._data_dir: str | None = None
        self._service_id: str | None = None
        self._onion_address: str | None = None

        self._socks_port = 0           # chosen by start()
        self._control_port = 0

        # The host's own two servers. The sockets are bound here and handed to
        # them as they are, see network/ports.py.
        self.local_sock = ports.reserve()
        # HTTP port for the web interface (separate from TCP chat port)
        self.http_sock = ports.reserve()
        self._local_port = self.local_sock.getsockname()[1]
        self._http_port = self.http_sock.getsockname()[1]

    @property
    def socks_port(self) -> int:
        return self._socks_port

    @property
    def local_port(self) -> int:
        return self._local_port

    @property
    def http_port(self) -> int:
        return self._http_port

    @property
    def service_id(self) -> str | None:
        return self._service_id

    @property
    def onion_address(self) -> str | None:
        return self._onion_address

    def start(self, progress_callback=None, bridge_options: dict | None = None) -> None:
        """Launch Tor process and authenticate controller. Blocking.

        `bridge_options` is a torrc fragment from `haze.tor.bridges` selecting a
        pluggable transport (obfs4 / snowflake) or plain bridges; empty or None
        means a direct connection.
        """
        # A retry after a failure further on (the onion service, say) must not
        # find the previous tor still running.
        self.cleanup()
        self._data_dir = tempfile.mkdtemp(prefix="haze_tor_")
        self._socks_port = ports.free_port()
        self._control_port = ports.free_port()

        config: dict[str, str | list[str]] = {
            "SocksPort": str(self._socks_port),
            "ControlPort": str(self._control_port),
            "DataDirectory": self._data_dir,
            "Log": "notice stdout",
            "CookieAuthentication": "1",
            "ExitPolicy": "reject *:*",
        }
        if bridge_options:
            config.update(bridge_options)

        try:
            self._launch(config, progress_callback,
                         _BRIDGE_TIMEOUT if bridge_options else _DIRECT_TIMEOUT)
        except Exception as exc:
            self.cleanup()
            raise RuntimeError(f"Tor başlatılamadı: {exc}") from exc

        try:
            self._controller = stem.control.Controller.from_port(
                port=self._control_port
            )
            self._controller.authenticate()
        except Exception as exc:
            self.cleanup()
            raise RuntimeError(f"Tor controller bağlantısı kurulamadı: {exc}") from exc

    def _launch(self, config: dict[str, str | list[str]], on_line, timeout: float) -> None:
        """Start tor and wait until it has bootstrapped.

        What stem.process.launch_tor_with_config does, except for the time
        limit: stem's works through SIGALRM, which only the main thread has.
        In our worker thread it refused every limit but its default — so all
        the bridge modes failed at once — and silently ignored that one, so a
        direct connection that got stuck was never given up.
        """
        torrc = "".join(
            f"{key} {value}\n"
            for key, values in config.items()
            for value in ([values] if isinstance(values, str) else values))
        proc = self._tor_process = subprocess.Popen(
            ["tor", "-f", "-", "__OwningControllerProcess", str(os.getpid())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace")

        timed_out = threading.Event()

        def give_up() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, give_up)
        timer.daemon = True
        timer.start()
        problem = "unknown reason"
        try:
            try:
                proc.stdin.write(torrc)
                proc.stdin.close()
            except BrokenPipeError:
                pass                       # tor's own message follows
            for line in proc.stdout:
                line = line.strip()
                if on_line:
                    on_line(line)
                done = _BOOTSTRAPPED.search(line)
                if done and int(done.group(1)) >= 100:
                    return
                bad = _PROBLEM.search(line)
                if bad:
                    problem = bad.group(1)
            if timed_out.is_set():
                raise TimeoutError(f"no connection after {timeout:.0f} seconds ({problem})")
            raise OSError(f"tor stopped: {problem}")
        finally:
            timer.cancel()
            proc.stdout.close()

    def create_hidden_service(self) -> str:
        """Create ephemeral hidden service. Returns full .onion address. Blocking."""
        if self._controller is None:
            raise RuntimeError("Tor controller bağlı değil.")

        # Virtual port 80  → HTTP web interface (Tor Browser)
        # Virtual port 5222 → native TCP chat protocol
        response = self._controller.create_ephemeral_hidden_service(
            {80: self._http_port, 5222: self._local_port},
            await_publication=True,
            detached=False,
        )
        self._service_id = response.service_id
        self._onion_address = f"{response.service_id}.onion"
        return self._onion_address

    def create_additional_hidden_service(self, local_port: int, http_port: int) -> tuple[str, str]:
        """Create another ephemeral hidden service. Returns (onion_address, service_id)."""
        if self._controller is None:
            raise RuntimeError("Tor controller bağlı değil.")
        response = self._controller.create_ephemeral_hidden_service(
            {80: http_port, 5222: local_port},
            await_publication=True,
            detached=False,
        )
        return f"{response.service_id}.onion", response.service_id

    def remove_service(self, service_id: str) -> None:
        """Remove a specific hidden service by service ID."""
        if self._controller:
            try:
                self._controller.remove_ephemeral_hidden_service(service_id)
            except Exception:
                pass
        if service_id == self._service_id:
            self._service_id = None
            self._onion_address = None

    def remove_hidden_service(self) -> None:
        if self._controller and self._service_id:
            try:
                self._controller.remove_ephemeral_hidden_service(self._service_id)
            except Exception:
                pass
        self._service_id = None
        self._onion_address = None

    def renew_circuit(self) -> None:
        """Send NEWNYM signal to rotate Tor circuits. Existing sessions stay alive."""
        if self._controller:
            self._controller.signal(stem.Signal.NEWNYM)

    def cleanup(self) -> None:
        """Full cleanup: hidden service → controller → Tor process → data dir."""
        self.remove_hidden_service()

        if self._controller:
            try:
                self._controller.close()
            except Exception:
                pass
            self._controller = None

        if self._tor_process:
            try:
                self._tor_process.kill()
                self._tor_process.wait()
            except Exception:
                pass
            self._tor_process = None

        self._cleanup_data_dir()

    def _cleanup_data_dir(self) -> None:
        if self._data_dir and os.path.exists(self._data_dir):
            shutil.rmtree(self._data_dir, ignore_errors=True)
            self._data_dir = None
