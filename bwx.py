#!/usr/bin/env python3
from dataclasses import asdict, dataclass, field
import logging
from pathlib import Path
import os
import sys
import shutil
import subprocess
from subprocess import SubprocessError
import time
from typing import List, Protocol
import yaml

@dataclass
class Config:
  debug: bool = False
  transient_dir: str = os.getenv("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
  bw_cmd: str = "bw"
  clipboard_copy_cmd: List[str] = field(default_factory=lambda: [])
  clipboard_clear_cmd: List[str] = field(default_factory=lambda: [])
  clipboard_clear_timeout: int = 30 # seconds
  post_copy_cmd: List[str] = field(default_factory=lambda: [])
  post_clear_cmd: List[str] = field(default_factory=lambda: [])

  CFG_PATHS = (
    Path("/etc/bwx.yml"),
    Path("/etc/bwx.yaml"),
    Path.home() / ".config" / "bwx.yml",
    Path.home() / ".config" / "bwx.yaml",
    Path(__file__).parent / "bwx.yml",
    Path(__file__).parent / "bwx.yaml",
  )

  @classmethod
  def from_yaml(cls) -> "Config":
    cfg = asdict(cls())
    for file in cls.CFG_PATHS:
      if not file.is_file(): continue
      cfg.update(yaml.safe_load(file.read_text()) or {})
    return cls(**cfg).validate()

  def get_transient_path(self) -> Path:
    dir = os.path.expandvars(self.transient_dir)
    dir = os.path.expanduser(dir)
    return Path(dir)
  
  def is_copy_enabled(self) -> bool: return bool(self.clipboard_copy_cmd)

  def is_clear_enabled(self) -> bool: return bool(self.clipboard_clear_cmd)

  def is_post_copy_enabled(self) -> bool: return bool(self.post_copy_cmd)

  def is_post_clear_enabled(self) -> bool: return bool(self.post_clear_cmd)
  
  def validate(self) -> "Config":
    if not self.transient_dir:
      raise ValueError("transient directory not set")
    self.get_transient_path().mkdir(exist_ok=True, mode=0o700)
    if not shutil.which(self.bw_cmd):
      raise ValueError(f"command '{self.bw_cmd}' not found")
    if self.is_copy_enabled() and not shutil.which(self.clipboard_copy_cmd[0]):
      raise ValueError(f"command '{self.clipboard_copy_cmd[0]}' not found")
    if self.is_clear_enabled() and not shutil.which(self.clipboard_clear_cmd[0]):
      raise ValueError(f"command '{self.clipboard_clear_cmd[0]}' not found")
    if self.is_post_copy_enabled() and not shutil.which(self.post_copy_cmd[0]):
      raise ValueError(f"command '{self.post_copy_cmd[0]}' not found")
    if self.is_post_clear_enabled() and not shutil.which(self.post_clear_cmd[0]):
      raise ValueError(f"command '{self.post_clear_cmd[0]}' not found")
    if self.is_clear_enabled() and self.clipboard_clear_timeout <= 0:
      raise ValueError("clipboard clear timeout must be positive")
    return self

class CliInput:
  def __init__(self):
    self.global_flags = []
    self.cmd = "help"
    self.cmd_input = []
  
  def parse(self, argv: List[str]) -> None:
    for i, arg in enumerate(argv):
      if arg.startswith('-'):
        self.global_flags.append(arg)
      else:
        self.cmd = arg
        self.cmd_input = argv[i+1:]
        break
    logger.debug(f"parsed {self}")

  def __str__(self) -> str:
    return f"CliInput(cmd={self.cmd}, global_flags={self.global_flags}, cmd_input={self.cmd_input})"

class Session:
  SESSION_ENV = "BW_SESSION"
  def __init__(self, cfg: Config):
    self.cfg = cfg
    self.store: SessionStore = (
      KeyctlStore(f"bwx:{self.SESSION_ENV}") if shutil.which("keyctl")
      else FileStore(cfg.get_transient_path() / self.SESSION_ENV)
    )

  def unlock(self) -> str:
    token = os.getenv(self.SESSION_ENV) or self.store.load()
    if not token:
      logger.debug("unlocking vault...")
      token = subprocess.check_output([self.cfg.bw_cmd, "unlock", "--raw"], text=True).strip()
      if not token: raise ValueError("no session token received")
      self.store.save(token)
    os.environ[self.SESSION_ENV] = token
    return token

  def clear(self) -> None:
    logger.debug("clearing session")
    os.environ.pop(self.SESSION_ENV, None)
    self.store.clear()

class SessionStore(Protocol):
  def load(self) -> str: ...
  def save(self, token: str) -> None: ...
  def clear(self) -> None: ...

class KeyctlStore:
  def __init__(self, key_name: str):
    self.key_name = key_name

  def _key_id(self) -> str:
    res = subprocess.run(["keyctl", "request", "user", self.key_name], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else ""

  def load(self) -> str:
    key_id = self._key_id()
    if not key_id: return ""
    logger.debug(f"loading session from keyctl ({self.key_name})")
    return subprocess.check_output(["keyctl", "pipe", key_id], text=True).strip()

  def save(self, token: str) -> None:
    logger.debug(f"saving session to keyctl ({self.key_name})")
    subprocess.run(["keyctl", "padd", "user", self.key_name, "@u"], input=token, text=True, check=True, stdout=subprocess.DEVNULL)

  def clear(self) -> None:
    key_id = self._key_id()
    if key_id: subprocess.run(["keyctl", "unlink", key_id, "@u"], check=False)

class FileStore:
  def __init__(self, path: Path):
    self.path = path

  def load(self) -> str:
    if not self.path.is_file(): return ""
    logger.debug(f"loading session from {self.path}")
    return self.path.read_text().strip()

  def save(self, token: str) -> None:
    logger.debug(f"saving session to {self.path}")
    self.path.parent.mkdir(parents=True, exist_ok=True)
    self.path.touch(exist_ok=True)
    self.path.chmod(0o600)
    self.path.write_text(token)

  def clear(self) -> None:
    self.path.unlink(missing_ok=True)

class CopyCommand:
  TOKEN_FILE_NAME = "bw_clear.token"
  def __init__(self, cfg: Config):
    self.cfg = cfg
    self.token_file = self.cfg.get_transient_path() / self.TOKEN_FILE_NAME

  def execute(self, item: str) -> None:
    if not self.cfg.is_copy_enabled():
      raise ValueError("clipboard copy command not configured")
    logger.debug(f"copy for: '{item}'")
    try: pw = subprocess.check_output([self.cfg.bw_cmd, "get", "password", item], text=True).strip()
    except SubprocessError: return # bw_cmd prints error message
    logger.debug(f"copying to clipboard...")
    copy_process = subprocess.Popen(self.cfg.clipboard_copy_cmd, stdin=subprocess.PIPE, text=True)
    token = self._update_token()
    copy_process.communicate(pw)
    self._copy_clear_fork(token)
    if copy_process.returncode == 0:
      logger.debug(f"copy done")
      self._run_post_copy_cmd()
    else:
      raise SubprocessError(f"copy command failed: {copy_process.returncode}")

  def _has_token(self, token: str) -> bool:
    try:
      return self.token_file.read_text() == token
    except FileNotFoundError:
      return False

  def _update_token(self) -> str:
    token = os.urandom(16).hex()
    self.token_file.write_text(token)
    return token

  def _copy_clear_fork(self, token: str) -> None:
    if not self.cfg.is_clear_enabled():
      logger.debug("copy clear not enabled, skipping")
      return
    if os.fork() != 0: return # parent exits
    logger.debug(f"{token[:6]}:forked")
    if not self.cfg.debug: os.setsid() # detach from tty/signals
    try:
      logger.debug(f"{token[:6]}:sleeping for {self.cfg.clipboard_clear_timeout}s")
      time.sleep(self.cfg.clipboard_clear_timeout)
      if not self._has_token(token): return
      subprocess.run(self.cfg.clipboard_clear_cmd)
      logger.debug(f"{token[:6]}:clearing clipboard")
      self._run_post_clear_cmd()
    finally:
      logger.debug(f"{token[:6]}:exiting")
      os._exit(0)

  def _run_post_copy_cmd(self) -> None:
    if not self.cfg.is_post_copy_enabled():
      logger.debug("post copy command not enabled, skipping")
      return
    subprocess.Popen(self.cfg.post_copy_cmd)

  def _run_post_clear_cmd(self) -> None:
    if not self.cfg.is_post_clear_enabled():
      logger.debug("post clear command not enabled, skipping")
      return
    subprocess.Popen(self.cfg.post_clear_cmd)

class Bwx:
  def __init__(self, cfg: Config, cli_input: CliInput):
    self.cfg = cfg
    self.cli_input = cli_input

  def run(self) -> int:
    cmd = self.cli_input.cmd
    if cmd in ("lock", "logout"):
      Session(self.cfg).clear()
    elif not cmd in ("login", "config", "help"):
      Session(self.cfg).unlock()
    if cmd == "unlock":
      return 0;
    elif cmd in ("cp", "copy"):
      copy = CopyCommand(self.cfg)
      copy.execute(" ".join(self.cli_input.cmd_input))
      return 0
    else:
      fw_cmd = [self.cfg.bw_cmd] + self.cli_input.global_flags
      if cmd == "pw": fw_cmd += ["get", "password"]
      else: fw_cmd += [cmd]
      fw_cmd += self.cli_input.cmd_input
      logger.debug(f"passing command to '{fw_cmd}'")
      os.execvp(self.cfg.bw_cmd, fw_cmd)

if __name__ == "__main__":
  logging.basicConfig(stream=sys.stderr, level=logging.WARN)
  logger = logging.getLogger("bwx")
  try: 
    config = Config.from_yaml()
    if config.debug: logger.setLevel(logging.DEBUG)
    cli_input = CliInput()
    cli_input.parse(sys.argv[1:])
    bwx = Bwx(config, cli_input)
    status = bwx.run()
    sys.exit(status)
  except (yaml.YAMLError, ValueError, OSError, SubprocessError) as e:
    logger.error(e)
    sys.exit(1)
