"""비밀값 보관. 우선순위: 환경변수 RADAR_<NAME> → macOS 키체인 → config/secrets.json(chmod 600).

키체인 항목은 서비스명 'market-radar', 계정명=<name> 인 일반 암호로 저장한다.
"""
from __future__ import annotations

import json
import os
import subprocess
from typing import Dict, Optional

SERVICE = "market-radar"
_SECURITY = "/usr/bin/security"
_cache: Dict[str, Optional[str]] = {}


def _file_path() -> str:
    from .config import ROOT

    return os.environ.get("RADAR_SECRETS_FILE") or os.path.join(ROOT, "config", "secrets.json")


def _from_file(name: str) -> Optional[str]:
    p = _file_path()
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            v = json.load(f).get(name)
    except (OSError, ValueError):
        return None
    return str(v) if v else None


def _from_keychain(name: str) -> Optional[str]:
    if not os.path.exists(_SECURITY):
        return None
    try:
        r = subprocess.run(
            [_SECURITY, "find-generic-password", "-s", SERVICE, "-a", name, "-w"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    v = r.stdout.rstrip("\n")
    return v or None


def get(name: str) -> Optional[str]:
    if name in _cache:
        return _cache[name]
    v = os.environ.get("RADAR_" + name.upper()) or _from_keychain(name) or _from_file(name)
    _cache[name] = v
    return v


def put(name: str, value: str) -> str:
    """비밀값 저장. 키체인이 되면 키체인에, 아니면 파일에. 저장 위치를 돌려준다."""
    _cache.pop(name, None)
    if os.path.exists(_SECURITY):
        try:
            # `security -i` 에 명령을 표준입력으로 넘긴다. 값이 ps 에 보이는 argv 에 실리지 않는다.
            # (비 ASCII 값은 키체인에서 16진수로 되돌아오므로 ASCII 만 키체인에 넣는다.)
            if value.isascii() and "\n" not in value:
                quoted = value.replace("\\", "\\\\").replace('"', '\\"')
                cmd = 'add-generic-password -U -s %s -a %s -w "%s"\n' % (SERVICE, name, quoted)
                r = subprocess.run([_SECURITY, "-i"], input=cmd, capture_output=True, text=True, timeout=10)
                if r.returncode == 0 and _from_keychain(name) == value:
                    return "keychain"
        except (OSError, subprocess.SubprocessError):
            pass
        print("경고: 키체인 저장에 실패해 %s 파일(권한 600)에 저장합니다." % _file_path())
    p = _file_path()
    data: Dict[str, str] = {}
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
    data[name] = value
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(p, 0o600)
    return "file"


def delete(name: str) -> None:
    _cache.pop(name, None)
    if os.path.exists(_SECURITY):
        try:
            subprocess.run([_SECURITY, "delete-generic-password", "-s", SERVICE, "-a", name], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
