"""Validate all configuration before starting a service."""
import dataclasses
import os
from pathlib import Path
import stat
import tomllib

class ConfigError(ValueError):
    pass

def bounded(value, low, high, *, integer=False):
    types = (int,) if integer else (int, float)
    return type(value) in types and low <= value <= high

def own_file(path, maximum, *, private=True):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as f:
        m = os.fstat(f.fileno())
        forbidden = 0o077 if private else 0o022
        if not stat.S_ISREG(m.st_mode) or m.st_uid != os.getuid() or m.st_mode & forbidden:
            raise ConfigError("unsafe_file_permissions")
        result = f.read(maximum + 1)
        if len(result) > maximum:
            raise ConfigError("file_too_large")
        return result

def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    m = path.lstat()
    if not stat.S_ISDIR(m.st_mode) or m.st_uid != os.getuid() or m.st_mode & 0o077:
        raise ConfigError("unsafe_state_directory")

def header(value, *, token=False):
    start = 33 if token else 32
    if not isinstance(value, str) or not value.strip() or len(value) > (8192 if token else 256):
        raise ConfigError("invalid_header")
    if any(not start <= ord(c) <= 126 for c in value) or value.strip() != value:
        raise ConfigError("invalid_header")
    return value

@dataclasses.dataclass(frozen=True)
class Settings:
    client: str
    device_id: int
    token_file: Path
    state_dir: Path
    access_token_file: Path | None = None
    mode: str = "read-only"
    port: int = 18743
    timeout_s: float = 6
    poll_s: int = 60
    history_days: int = 30
    history_rows: int = 40000
    log_level: str = "INFO"
    log_bytes: int = 1048576
    log_backups: int = 3
    room_sensor: int | None = None
    flow_sensor: int | None = None
    dhw_sensor: int | None = None
    modulation_sensor: int | None = None
    heat_circuit: int | None = None
    dhw_circuit: int | None = None
    power_sensor: int | None = None
    power_sensor_name: str = "Контроль напряжения питания"
    schedule_mode: int | None = None
    off_mode: int | None = None
    allow_heat_target: bool = False
    allow_dhw_target: bool = False
    allow_heat_modes: bool = False
    heat_min_c: float = 30
    heat_max_c: float = 60
    dhw_min_c: float = 35
    dhw_max_c: float = 50
    max_delta_c: float = 2
    approval_ttl_s: int = 120
    cooldown_s: int = 30
    verify_attempts: int = 3
    verify_interval_s: float = 0.6

    @property
    def operations(self):
        if self.mode != "control":
            return ()
        return tuple(op for op, allowed in (
            ("heating.flow", self.allow_heat_target), ("dhw.temperature", self.allow_dhw_target),
            ("heating.schedule", self.allow_heat_modes), ("heating.off", self.allow_heat_modes),
        ) if allowed)

    def validate(self):
        header(self.client)
        if type(self.mode) is not str or self.mode not in ("read-only", "control"):
            raise ConfigError("invalid_mode")
        for value in (self.token_file, self.state_dir, self.access_token_file):
            if not isinstance(value, Path) or not value.is_absolute():
                raise ConfigError("absolute_paths_required")
        if self.token_file == self.access_token_file:
            raise ConfigError("separate_api_and_local_tokens_required")
        for field in dataclasses.fields(self):
            if field.name == "device_id" or field.name.endswith(("_sensor", "_circuit", "_mode")):
                value = getattr(self, field.name)
                if value is None and field.name != "device_id":
                    continue
                if not bounded(value, 1, 2**53-1, integer=True):
                    raise ConfigError("invalid_entity_id")
            if field.name.startswith("allow_") and type(getattr(self, field.name)) is not bool:
                raise ConfigError("invalid_operation_flag")
        if self.heat_circuit is not None and self.heat_circuit == self.dhw_circuit:
            raise ConfigError("duplicate_circuit")
        name=self.power_sensor_name
        if type(name) is not str or not 1<=len(name)<=100 or not name.isprintable() or not name.strip():
            raise ConfigError("invalid_power_sensor_name")
        if self.log_level not in ("INFO", "WARNING", "ERROR"):
            raise ConfigError("invalid_log_level")
        for name, low, high in [
            ("port",1024,65535),("poll_s",15,3600),("history_days",0,90),
            ("history_rows",100,50000),("log_bytes",16384,8388608),("log_backups",1,5),
            ("approval_ttl_s",20,300),("cooldown_s",15,900),("verify_attempts",1,5)
        ]:
            if not bounded(getattr(self,name),low,high,integer=True):
                raise ConfigError("invalid_"+name)
        for name, low, high in [
            ("timeout_s",1,15),("verify_interval_s",0.2,3),("max_delta_c",0.1,2),
            ("heat_min_c",30,60),("heat_max_c",30,60),("dhw_min_c",35,50),("dhw_max_c",35,50)
        ]:
            if not bounded(getattr(self,name),low,high):
                raise ConfigError("invalid_"+name)
        if not self.heat_min_c < self.heat_max_c or not self.dhw_min_c < self.dhw_max_c:
            raise ConfigError("invalid_setpoint_range")
        flags = self.allow_heat_target or self.allow_dhw_target or self.allow_heat_modes
        if self.mode == "control":
            if not flags or not self.heat_circuit or not self.dhw_circuit or not self.power_sensor:
                raise ConfigError("incomplete_control_configuration")
        elif flags:
            raise ConfigError("control_flags_require_control_mode")
        if self.allow_heat_modes and (
            not self.schedule_mode or not self.off_mode or self.schedule_mode == self.off_mode
        ):
            raise ConfigError("two_distinct_heating_modes_required")
        return self

def read_settings(path):
    cfg = tomllib.loads(own_file(path,32768,private=False).decode("utf-8"))
    cfg = dict(cfg)
    if set(cfg) - {f.name for f in dataclasses.fields(Settings)}:
        raise ConfigError("unknown_setting")
    for field in ("token_file","state_dir","access_token_file"):
        if type(cfg.get(field)) is not str:
            raise ConfigError("missing_path_setting")
        cfg[field] = Path(cfg[field])
    try:
        return Settings(**cfg).validate()
    except TypeError as exc:
        raise ConfigError("invalid_configuration") from exc
