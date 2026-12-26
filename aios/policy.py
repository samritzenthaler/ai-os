"""Permission and approval policy for AI OS.

The policy engine classifies a command before it runs.  It never treats
model-generated commands as trustworthy:

* read-only inspection commands need no approval;
* normal installation work inside the approved target scope proceeds;
* destructive operations (formatting, repartitioning, raw writes to block
  devices, recursive deletion outside build scope) and proprietary driver or
  firmware installation require explicit, operation-bound approval;
* operations on block devices outside the approved target, on protected
  devices, or on the live AI OS media are blocked outright.

Approvals are bound by a hash of the exact canonical command, target device
and operation class.  Natural-language replies only resolve an approval when
they are clearly affirmative or clearly negative; vague replies leave the
approval pending.
"""
from __future__ import annotations

import os
import posixpath
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from .types import PolicyDecision
from .util import canonical_command, sha256_text

# ---------------------------------------------------------------------------
# Constants and patterns
# ---------------------------------------------------------------------------

BLOCK_DEVICE_RE = re.compile(
    r"/dev/(?:sd[a-z]+\d*|hd[a-z]+\d*|vd[a-z]+\d*|xvd[a-z]+\d*"
    r"|nvme\d+n\d+(?:p\d+)?|mmcblk\d+(?:p\d+)?|loop\d+(?:p\d+)?"
    r"|md\d+(?:p\d+)?|dm-\d+|mapper/[A-Za-z0-9_.\-]+"
    r"|disk/by-[A-Za-z0-9_./\-]+|sr\d+|nbd\d+(?:p\d+)?|rbd\d+|zram\d+)"
)

_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# Device names that are harmless redirection targets, never block devices.
_SAFE_REDIRECT_TARGETS = {"/dev/null", "/dev/zero", "/dev/stdout", "/dev/stderr", "-"}

_APPROVAL_CLASSES = {"destructive", "proprietary"}
_CLASS_SEVERITY = {"readonly": 0, "system_change": 1, "privileged": 2, "proprietary": 3, "destructive": 4}

# Top-level directories whose recursive deletion or mass permission change is
# treated as a destructive data modification.
_CRITICAL_TOP_DIRS = {
    "/", "/boot", "/boot/efi", "/etc", "/usr", "/var", "/home", "/root",
    "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/opt", "/srv", "/mnt",
    "/media", "/dev", "/proc", "/sys",
}
_SAFE_RM_PREFIXES = ("/tmp", "/var/tmp", "/dev/shm")

_SIMPLE_READONLY = {
    "ls", "dir", "vdir", "cat", "tac", "head", "tail", "less", "more", "most",
    "grep", "egrep", "fgrep", "rg", "ag", "df", "du", "free", "uname", "id",
    "whoami", "groups", "pwd", "echo", "printf", "which", "whereis", "file",
    "stat", "wc", "sort", "uniq", "cut", "tr", "paste", "join", "comm", "cmp",
    "diff", "md5sum", "sha1sum", "sha256sum", "sha512sum", "b2sum", "cksum",
    "base64", "basenc", "od", "hexdump", "xxd", "strings", "readelf",
    "objdump", "nm", "ldd", "size", "lsblk", "blkid", "findmnt", "lscpu",
    "lspci", "lsusb", "lsmod", "dmidecode", "lshw", "inxi", "dmesg",
    "uptime", "date", "cal", "env", "printenv", "locale", "tty", "ps",
    "pstree", "pgrep", "pidof", "top", "w", "who", "last", "users", "tree",
    "realpath", "readlink", "basename", "dirname", "test", "[", "[[", "true",
    "false", ":", "seq", "yes", "expr", "bc", "jq", "yq", "journalctl",
    "partx", "lsattr", "getfacl", "nproc", "arch", "lsb_release", "swapon",
    "modinfo", "dpkg-query",
}

_SIMPLE_READONLY_NEEDS_CHECK = {
    # Commands that are usually read-only but can change state with options.
    "hostname", "sysctl", "systemctl", "service", "mount", "apt", "apt-get",
    "aptitude", "nala", "dpkg", "pacman", "dnf", "yum", "zypper", "apk",
    "flatpak", "pip", "pip3", "npm", "snap", "rpm", "curl", "wget", "git",
    "crontab", "timedatectl", "hostnamectl", "localectl", "loginctl",
    "firewall-cmd", "ufw", "nft", "iptables", "ip", "nmcli", "iw", "iwctl",
    "rfkill", "usermod", "useradd", "passwd", "visudo", "update-alternatives",
    "ldconfig", "depmod", "modprobe", "insmod", "rmmod", "sysctl", "mount",
    "umount", "swapoff", "mkswap", "blkdiscard", "wipefs", "cryptsetup",
    "parted", "sgdisk", "gdisk", "sfdisk", "fdisk", "cfdisk", "partprobe",
    "rm", "rmdir", "unlink", "shred", "dd", "cp", "mv", "install", "tee",
    "find", "sed", "awk", "gawk", "mawk", "xargs", "chmod", "chown", "chgrp",
    "docker", "podman", "kubectl", "zpool", "zfs", "mdadm", "pvcreate",
    "vgcreate", "lvcreate", "pvremove", "vgremove", "lvremove", "lvreduce",
    "lvresize", "vgextend", "vgreduce", "pvs", "vgs", "lvs", "pvdisplay",
    "vgdisplay", "lvdisplay", "btrfs", "mkfs", "mke2fs", "mkdosfs", "mkntfs",
    "snapper", "timeshift", "grub-install", "grub-mkconfig", "update-grub",
    "bootctl", "efibootmgr", "sbsign", "sbverify", "mokutil",
}

_MKFS_BASES = {
    "mkfs", "mke2fs", "mkdosfs", "mkntfs", "mkswap", "mkexfatfs", "mkfs.ext2",
    "mkfs.ext3", "mkfs.ext4", "mkfs.btrfs", "mkfs.xfs", "mkfs.vfat",
    "mkfs.fat", "mkfs.ntfs", "mkfs.f2fs", "mkfs.jfs", "mkfs.reiserfs",
    "mkfs.msdos", "mkfs.minix", "mkfs.bfs", "mkfs.cramfs", "mkfs.udf",
    "mkfs.hfsplus", "mkfs.exfat", "mkfs.erofs", "mkfs.squashfs",
}

_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "ash", "mksh", "fish"}

_SUDO_VALUE_OPTS = {
    "-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U", "-D", "-R",
    "--user", "--group", "--host", "--prompt", "--role", "--type",
    "--other-user", "--chdir", "--close-from", "--command-timeout",
}

_ENV_VALUE_OPTS = {"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "--argv0"}

_PARTED_MOD_VERBS = {
    "mklabel", "mkpart", "rm", "mkfs", "resizepart", "rescue", "set", "name",
    "toggle", "disk_set", "disk_toggle",
}
_PARTED_READ_VERBS = {"print", "free", "version", "help", "align-check"}

_SGDISK_READONLY_OPTS = {"-p", "--print", "-i", "--info", "-v", "--verify", "-l", "--list",
                         "-?", "--help", "--version", "-V"}

_PARTITION_TOOL_READONLY_SFDISK = {
    "-l", "--list", "-d", "--dump", "-J", "--json", "-V", "--version",
    "--help", "-h", "-s", "--show-size", "-T", "--list-types", "-g",
    "--show-geometry", "-F", "--list-free", "-x", "--show-details",
}

_APT_INSTALL_VERBS = {"install", "reinstall", "build-dep", "source"}
_APT_READONLY_VERBS = {"list", "search", "show", "policy", "depends", "rdepends",
                       "changelog", "download", "showsrc", "pkgnames", "madison"}
_APT_SYSTEM_VERBS = {"update", "upgrade", "full-upgrade", "dist-upgrade", "remove",
                     "purge", "autoremove", "clean", "autoclean", "check", "satisfy",
                     "markauto", "unmarkauto", "hold", "unhold"}
_APT_DRY_RUN_FLAGS = {"-s", "--simulate", "--dry-run", "--just-print", "--recon", "--no-act",
                      "--assume-no", "-V", "--version", "-h", "--help"}

_RPM_INSTALL_VERBS = {"install", "reinstall", "localinstall", "upgrade", "downgrade", "groupinstall"}
_RPM_READONLY_VERBS = {"list", "info", "search", "repoquery", "repolist", "check-update",
                       "history", "provides", "whatprovides", "deplist", "module", "version",
                       "--version", "-h", "--help", "help", "clean"}
_APK_INSTALL_VERBS = {"add"}
_APK_READONLY_VERBS = {"search", "info", "list", "policy", "audit", "version", "stats", "dot"}
_ZYPPER_INSTALL_VERBS = {"in", "install"}
_ZYPPER_READONLY_VERBS = {"search", "se", "si", "if", "info", "repos", "lr", "products", "pd",
                          "packages", "pa", "patterns", "pt", "patches", "list-updates", "lu",
                          "--version", "--help", "help"}


def canonical_dev_text(command: Any) -> str:
    return canonical_command(command)


def compute_operation_hash(command: Any, target_device: str = "", operation_class: str = "") -> str:
    """Bind an approval to one exact operation."""
    return sha256_text(f"{canonical_command(command)}|{target_device or ''}|{operation_class or ''}")


def extract_devices(text: str) -> list[str]:
    seen: list[str] = []
    for m in BLOCK_DEVICE_RE.finditer(text or ""):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    return seen


def _device_under(device: str, allowed: str) -> bool:
    """True when *device* is *allowed* or a partition of it."""
    if not device or not allowed:
        return False
    d = device
    a = allowed
    if d.startswith("/dev/disk/by-"):
        resolved = os.path.realpath(d)
        if resolved != d and resolved.startswith("/dev/"):
            d = resolved
        else:
            # We cannot resolve the symbolic link; do not block on an
            # unknowable mapping.  Approval is still bound to this exact path.
            return True
    if d == a:
        return True
    if d.startswith(a):
        rest = d[len(a):]
        if re.fullmatch(r"(?:p)?\d+", rest):
            return True
    return False


def _is_block_device_path(path: str) -> bool:
    return bool(BLOCK_DEVICE_RE.fullmatch(path.strip().strip("'\"")))


def _is_dangerous_redirect_target(target: str) -> bool:
    t = target.strip().strip("'\"")
    if t in _SAFE_REDIRECT_TARGETS:
        return False
    if t.startswith("/dev/fd/") or t.startswith("/proc/self/fd/"):
        return False
    if re.fullmatch(r"&\d+", t):
        return False
    return bool(BLOCK_DEVICE_RE.fullmatch(t))


def _split_shell_segments(text: str) -> list[str]:
    """Split a shell command into top-level simple commands."""
    segments: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(text[i + 1])
            i += 2
            continue
        if text.startswith("&&", i) or text.startswith("||", i):
            segments.append("".join(cur))
            cur = []
            i += 2
            continue
        if ch == "&":
            prev = text[i - 1] if i > 0 else ""
            nxt = text[i + 1] if i + 1 < n else ""
            if prev in "<>" or nxt == ">":
                # Part of a redirection such as 2>&1 or &>file.
                cur.append(ch)
                i += 1
                continue
            # A single '&' backgrounds a command; treat it as a separator.
            segments.append("".join(cur))
            cur = []
            i += 1
            continue
        if ch in ";|\n":
            segments.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur:
        segments.append("".join(cur))
    return [s.strip() for s in segments if s.strip()]


def _extract_substitutions(text: str) -> list[str]:
    """Return command substitutions $(...) and `...` found in a shell string."""
    found: list[str] = []
    # Backtick substitutions.
    for m in re.finditer(r"`([^`]*)`", text):
        found.append(m.group(1))
    # $(...) - handle one level of nesting by scanning.
    i = 0
    n = len(text)
    while i < n - 1:
        if text[i] == "$" and text[i + 1] == "(":
            if i + 2 < n and text[i + 2] == "(":
                # Arithmetic expansion $((...)) - skip to matching "))".
                depth = 1
                j = i + 3
                while j < n - 1 and depth:
                    if text[j] == "(":
                        depth += 1
                    elif text[j] == ")":
                        depth -= 1
                    j += 1
                i = j
                continue
            depth = 1
            j = i + 2
            in_s = None
            while j < n and depth:
                c = text[j]
                if in_s:
                    if c == in_s:
                        in_s = None
                elif c in "'\"":
                    in_s = c
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if depth == 0:
                found.append(text[i + 2:j])
            i = j + 1
            continue
        i += 1
    return found


def _extract_redirects(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Remove redirection operators/targets from tokens; return both lists."""
    out: list[str] = []
    redirects: list[str] = []
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t in (">", ">>", ">|", "&>", "&>>", "1>", "2>", "&>1"):
            if i + 1 < len(tokens):
                redirects.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        if t and t[0] in "0123456789&>":
            m = re.match(r"^(?:\d*>>?\|?|&>>?)(.+)$", t)
            if m:
                target = m.group(1)
                if not target.startswith("&") and target != "-":
                    redirects.append(target)
                i += 1
                continue
        if t == "<" or t in ("<<", "<<<", "<<-"):
            # Drop input redirection target tokens; they do not change state.
            i += 2
            continue
        out.append(t)
        i += 1
    return out, redirects


def _is_proprietary_package(name: str) -> bool:
    n = name.strip().strip("'\"").lower()
    n = re.split(r"[=/<>:]", n)[0]
    if not n:
        return False
    if n.startswith("nouveau") or "nouveau" in n:
        return False
    if "nvidia" in n and "vaapi" not in n:
        return True
    if re.match(r"^(cuda($|-)|libcuda|libcudnn)", n):
        return True
    if re.search(r"firmware.*(nonfree|non-free|proprietary)", n):
        return True
    if n in {
        "firmware-linux-nonfree", "firmware-misc-nonfree", "firmware-iwlwifi",
        "firmware-realtek", "firmware-brcm80211", "firmware-atheros",
        "firmware-bnx2", "firmware-libertas", "firmware-myricom",
        "firmware-netxen", "firmware-qlogic", "firmware-ralink",
        "broadcom-sta-dkms", "broadcom-sta-common", "broadcom-sta-source",
        "b43-fwcutter", "firmware-b43-installer", "firmware-b43legacy-installer",
        "nvidia-firmware", "firmware-nvidia-gsp", "linux-firmware-nvidia-gsp",
        "amd-gpu-firmware",
    }:
        return True
    return False


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
@dataclass
class _Analysis:
    readonly: bool = True
    destructive: bool = False
    devices: set[str] = field(default_factory=set)
    reasons: list[str] = field(default_factory=list)
    proprietary_pkgs: set[str] = field(default_factory=set)
    writes_file: bool = False
    unknown: bool = False

    def merge(self, other: "_Analysis") -> None:
        self.readonly = self.readonly and other.readonly
        self.destructive = self.destructive or other.destructive
        self.devices |= other.devices
        self.reasons.extend(r for r in other.reasons if r not in self.reasons)
        self.proprietary_pkgs |= other.proprietary_pkgs
        self.writes_file = self.writes_file or other.writes_file
        self.unknown = self.unknown or other.unknown


class _Ctx:
    def __init__(self, cwd: str = "", target_root: str = "/mnt/aios-target"):
        self.cwd = cwd or ""
        self.target_root = (target_root or "/mnt/aios-target").rstrip("/") or "/"


def _mark_not_readonly(a: _Analysis) -> None:
    a.readonly = False


def _mark_destructive(a: _Analysis, reason: str, device: str = "", devices: Iterable[str] = ()) -> None:
    a.readonly = False
    a.destructive = True
    if reason and reason not in a.reasons:
        a.reasons.append(reason)
    if device:
        a.devices.add(device)
    for d in devices:
        if d:
            a.devices.add(d)


def _mark_proprietary(a: _Analysis, pkgs: Iterable[str], reason: str = "") -> None:
    a.readonly = False
    pkgs = {p for p in pkgs if p}
    a.proprietary_pkgs |= pkgs
    if reason and reason not in a.reasons:
        a.reasons.append(reason)


def _skip_options(tokens: list[str], value_opts: Iterable[str] = ()) -> list[str]:
    value_opts = set(value_opts)
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            return tokens[i + 1:]
        if not t.startswith("-") or t == "-":
            break
        if t in value_opts:
            i += 2
            continue
        i += 1
    return tokens[i:]


def _unwrap(tokens: list[str]) -> tuple[list[str], str | None]:
    """Strip wrappers (sudo, env, nice, timeout, ...).  Returns (tokens, hint)."""
    depth = 0
    while tokens and depth < 16:
        depth += 1
        while tokens and _ASSIGN_RE.match(tokens[0]):
            tokens = tokens[1:]
        if not tokens:
            break
        base = posixpath.basename(tokens[0])
        if base in ("sudo", "doas"):
            tokens = _skip_options(tokens[1:], _SUDO_VALUE_OPTS)
            continue
        if base == "env":
            rest = tokens[1:]
            while rest:
                if rest[0] == "--":
                    rest = rest[1:]
                    break
                if rest[0].startswith("-") and rest[0] != "-":
                    if rest[0] in _ENV_VALUE_OPTS:
                        rest = rest[2:]
                    else:
                        rest = rest[1:]
                    continue
                if _ASSIGN_RE.match(rest[0]):
                    rest = rest[1:]
                    continue
                break
            tokens = rest
            continue
        if base in ("nice", "nohup", "time", "setsid", "eatmydata", "unbuffer", "chronic",
                    "caffeinate", "command-not-found"):
            tokens = _skip_options(tokens[1:], {"-n", "--adjustment"})
            continue
        if base == "ionice":
            tokens = _skip_options(tokens[1:], {"-c", "--class", "-n", "--classdata", "-p",
                                               "--pid", "-P", "--pgid", "-u", "--uid"})
            continue
        if base == "stdbuf":
            tokens = _skip_options(tokens[1:], {"-i", "-o", "-e", "--input", "--output", "--error"})
            continue
        if base == "timeout":
            rest = _skip_options(tokens[1:], {"-s", "--signal", "-k", "--kill-after",
                                              "--preserve-status"})
            if rest:
                rest = rest[1:]
            tokens = rest
            continue
        if base == "busybox" and len(tokens) > 1:
            tokens = tokens[1:]
            continue
        if base == "command":
            if len(tokens) > 1 and tokens[1] in ("-v", "-V"):
                return tokens, "readonly_probe"
            tokens = _skip_options(tokens[1:])
            continue
        if base == "builtin":
            tokens = tokens[1:]
            continue
        break
    return tokens, None


def _find_verb(tokens: list[str], verbs: set[str]) -> tuple[str | None, int]:
    for i, t in enumerate(tokens):
        if t in verbs:
            return t, i
    return None, -1


def _package_args_after(tokens: list[str], verb_index: int) -> list[str]:
    """Return package-like operands after an install verb."""
    out: list[str] = []
    for t in tokens[verb_index + 1:]:
        if t == "--":
            continue
        if t.startswith("-"):
            continue
        out.append(t)
    return out


def _apt_dry_run(tokens: list[str]) -> bool:
    return any(t in _APT_DRY_RUN_FLAGS for t in tokens[1:])


def _analyze_apt(tokens: list[str], base: str) -> _Analysis:
    a = _Analysis(readonly=False)
    if any(t in ("--version", "-v", "-h", "--help") for t in tokens[1:]):
        a.readonly = True
        return a
    verb, idx = _find_verb(tokens[1:], _APT_INSTALL_VERBS | _APT_READONLY_VERBS | _APT_SYSTEM_VERBS)
    if verb is None:
        return a
    if verb in _APT_READONLY_VERBS:
        a.readonly = True
        return a
    if verb in _APT_INSTALL_VERBS:
        if _apt_dry_run(tokens):
            a.readonly = True
            return a
        pkgs = _package_args_after(tokens[1:], idx)
        props = [p for p in pkgs if _is_proprietary_package(p)]
        if props:
            _mark_proprietary(a, props, f"Installs proprietary driver/firmware packages: {', '.join(props)}")
        return a
    if verb in _APT_SYSTEM_VERBS:
        if _apt_dry_run(tokens) and verb in ("upgrade", "full-upgrade", "dist-upgrade"):
            a.readonly = True
        return a
    return a


def _analyze_dpkg(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    if any(t in ("--version", "--help", "-h") for t in args):
        a.readonly = True
        return a
    if any(t in ("-l", "--list", "-s", "--status", "-L", "--listfiles", "-S", "--search",
                 "-p", "--print-avail", "-I", "--info", "-c", "--contents", "-W", "--show",
                 "--get-selections", "--print-architecture", "--print-foreign-architectures",
                 "--audit", "-C", "--verify") for t in args):
        a.readonly = True
        return a
    install_idx = None
    for i, t in enumerate(args):
        if t in ("-i", "--install"):
            install_idx = i
            break
        if re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*", t) and not t.startswith("--"):
            install_idx = i
            break
    if install_idx is not None:
        pkgs = [t for t in args[install_idx + 1:] if not t.startswith("-")]
        props = [p for p in pkgs if _is_proprietary_package(posixpath.basename(p))]
        if props:
            _mark_proprietary(a, props, f"Installs proprietary package files: {', '.join(props)}")
    return a


_PACMAN_VALUE_OPTS = {"--config", "--dbpath", "--root", "--cachedir", "--gpgdir", "--hookdir",
                       "--logfile", "--ignore", "--ignoregroup", "--overwrite", "--assume-installed",
                       "--color", "--arch", "--print-format", "--confirm"}


def _analyze_pacman(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    if any(t in ("--version", "-V", "-h", "--help") for t in args):
        a.readonly = True
        return a
    install_idx: int | None = None
    download_only = False
    for i, t in enumerate(args):
        if not t.startswith("-"):
            continue
        if t.startswith("--"):
            if t in ("--query", "--files"):
                a.readonly = True
                return a
            if t == "--sync":
                install_idx = i
            elif t == "--upgrade":
                install_idx = i
            elif t in ("--print", "--downloadonly"):
                download_only = True
            continue
        letters = t[1:]
        if "Q" in letters or "F" in letters:
            a.readonly = True
            return a
        if "S" in letters:
            after = set(letters[letters.index("S") + 1:])
            if after & {"s", "i", "l", "g"} and not (after & {"y", "u", "c", "w", "p"}):
                # -Ss, -Si, -Sl, -Sg: search / info / list / groups.
                a.readonly = True
                return a
            if after & {"w", "c", "p"}:
                download_only = True
            install_idx = i
        elif "U" in letters:
            install_idx = i
        elif "R" in letters:
            pass
    if install_idx is not None and not download_only:
        cleaned: list[str] = []
        skip_next = False
        for t in args[install_idx + 1:]:
            if skip_next:
                skip_next = False
                continue
            if t in _PACMAN_VALUE_OPTS:
                skip_next = True
                continue
            if t.startswith("-"):
                continue
            cleaned.append(t)
        props = [p for p in cleaned if _is_proprietary_package(p)]
        if props:
            _mark_proprietary(a, props, f"Installs proprietary driver/firmware packages: {', '.join(props)}")
    return a


def _analyze_dnf(tokens: list[str], base: str) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    if any(t in ("--version", "--help", "-h") for t in args):
        a.readonly = True
        return a
    verbs = _RPM_INSTALL_VERBS | _RPM_READONLY_VERBS | {"remove", "erase", "makecache", "update",
                                                         "upgrade", "distro-sync", "autoremove", "clean"}
    # Skip global options that take a value.
    verb, idx = _find_verb(args, verbs)
    if verb is None:
        return a
    if verb in _RPM_READONLY_VERBS:
        a.readonly = True
        return a
    if verb in _RPM_INSTALL_VERBS:
        pkgs = _package_args_after(args, idx)
        props = [p for p in pkgs if _is_proprietary_package(p) or "nvidia" in p.lower()]
        if props:
            _mark_proprietary(a, props, f"Installs proprietary driver/firmware packages: {', '.join(props)}")
    return a


def _analyze_apk(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    if any(t in ("--version", "--help", "-h") for t in args):
        a.readonly = True
        return a
    verb, idx = _find_verb(args, _APK_INSTALL_VERBS | _APK_READONLY_VERBS | {"update", "upgrade", "del", "fix"})
    if verb is None:
        return a
    if verb in _APK_READONLY_VERBS:
        a.readonly = True
        return a
    if verb in _APK_INSTALL_VERBS:
        pkgs = _package_args_after(args, idx)
        props = [p for p in pkgs if _is_proprietary_package(p)]
        if props:
            _mark_proprietary(a, props, f"Installs proprietary driver/firmware packages: {', '.join(props)}")
    return a


def _analyze_zypper(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    if any(t in ("--version", "--help", "-h") for t in args):
        a.readonly = True
        return a
    verb, idx = _find_verb(args, _ZYPPER_INSTALL_VERBS | _ZYPPER_READONLY_VERBS | {"rm", "remove", "refresh", "ref", "update", "up", "dist-upgrade", "dup", "clean"})
    if verb is None:
        return a
    if verb in _ZYPPER_READONLY_VERBS:
        a.readonly = True
        return a
    if verb in _ZYPPER_INSTALL_VERBS:
        pkgs = _package_args_after(args, idx)
        props = [p for p in pkgs if _is_proprietary_package(p)]
        if props:
            _mark_proprietary(a, props, f"Installs proprietary driver/firmware packages: {', '.join(props)}")
    return a


def _analyze_flatpak(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    verbs = {"install", "list", "search", "info", "remotes", "uninstall", "update", "repair",
             "run", "ps", "history", "--version", "--help"}
    verb, idx = _find_verb(args, verbs)
    if verb in {"list", "search", "info", "remotes", "ps", "history", "--version", "--help"}:
        a.readonly = True
    return a


def _analyze_pip(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    verbs = {"install", "download", "list", "show", "freeze", "check", "search", "index",
             "inspect", "uninstall", "wheel", "hash", "--version", "--help"}
    verb, idx = _find_verb(args, verbs)
    if verb in {"list", "show", "freeze", "check", "search", "index", "inspect", "hash", "--version", "--help"}:
        a.readonly = True
    if verb == "install":
        pkgs = _package_args_after(args, idx)
        if any("nvidia" in p.lower() for p in pkgs):
            _mark_proprietary(a, [p for p in pkgs if "nvidia" in p.lower()], "Installs NVIDIA Python packages")
    return a


def _analyze_systemctl(tokens: list[str], base: str) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    ro_verbs = {"status", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files",
                "list-timers", "list-sockets", "list-dependencies", "cat", "show", "help",
                "--version", "-h", "--help", "show-environment", "get-default"}
    verbs = [t for t in args if not t.startswith("-") or t in ro_verbs]
    if not verbs and any(t in ("--version", "--help", "-h") for t in args):
        a.readonly = True
        return a
    if args and args[0] in ro_verbs:
        a.readonly = True
    elif not args:
        a.readonly = True
    return a


def _is_destructive_path(path: str, recursive: bool, ctx: _Ctx) -> bool:
    """Decide whether deleting/modifying *path* is a destructive data change."""
    raw = path.strip().strip("'\"")
    if not raw:
        return False
    if _is_block_device_path(raw):
        return True
    target_root = ctx.target_root
    if raw.startswith("~"):
        raw = "/home/" + raw[1:].lstrip("/")
    if raw.startswith("/"):
        norm = posixpath.normpath(raw)
    else:
        base_dir = ctx.cwd or "/"
        norm = posixpath.normpath(posixpath.join(base_dir, raw))
    # Anything inside the approved target root or temp dirs is build scope.
    if norm == target_root:
        return True
    if norm.startswith(target_root + "/"):
        return False
    for pref in _SAFE_RM_PREFIXES:
        if norm == pref or norm.startswith(pref + "/"):
            return False
    # A top-level wildcard deletes the whole directory tree.
    if raw in ("*", ".*", "./*", "../*") or raw.startswith("/*"):
        return True
    if norm in _CRITICAL_TOP_DIRS:
        return True
    # Work inside the current working directory is build scope, unless the
    # target is the working directory itself or an ancestor of it.
    if ctx.cwd:
        cwd_norm = posixpath.normpath(ctx.cwd)
        if cwd_norm not in _CRITICAL_TOP_DIRS and cwd_norm != "/":
            if norm == cwd_norm:
                return recursive
            if norm.startswith(cwd_norm + "/"):
                return False
            if cwd_norm.startswith(norm + "/"):
                return True
    first = "/" + norm.lstrip("/").split("/", 1)[0]
    if first in {"/home", "/root", "/boot", "/etc", "/usr", "/var", "/opt", "/srv", "/mnt",
                 "/media", "/lib", "/lib32", "/lib64", "/bin", "/sbin"}:
        if recursive:
            return True
    if norm.startswith("/mnt/") and not norm.startswith(target_root + "/"):
        return recursive
    return False


def _analyze_rm(tokens: list[str], base: str, ctx: _Ctx) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    targets = [t for t in args if not t.startswith("-") or t == "-"]
    flags = "".join(t.lstrip("-") for t in args if t.startswith("-") and not t.startswith("--"))
    long_flags = {t for t in args if t.startswith("--")}
    recursive = base == "rm" and ("r" in flags.lower() or "recursive" in {f.lstrip("-") for f in long_flags})
    no_preserve = "--no-preserve-root" in long_flags
    for tgt in targets:
        if _is_block_device_path(tgt):
            _mark_destructive(a, f"Deletes block device node {tgt}", device=tgt)
            continue
        if no_preserve or _is_destructive_path(tgt, recursive, ctx):
            if recursive or no_preserve or tgt in _CRITICAL_TOP_DIRS:
                _mark_destructive(
                    a,
                    f"Recursive deletion of protected path '{tgt}' outside the build scope cannot be undone",
                )
    return a


def _analyze_find(tokens: list[str], ctx: _Ctx) -> _Analysis:
    a = _Analysis(readonly=True)
    args = tokens[1:]
    # Start paths are the tokens before the first expression token.
    starts: list[str] = []
    expr_start = 0
    for i, t in enumerate(args):
        if t.startswith("-") or t in ("!", "(", ")", ",", "{"):
            expr_start = i
            break
        starts.append(t)
    else:
        expr_start = len(args)
    if not starts:
        starts = [ctx.cwd or "."]
    expr = args[expr_start:]
    if any(t in ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls") for t in expr):
        a.readonly = False
        if "-delete" in expr:
            for s in starts:
                if _is_destructive_path(s, True, ctx):
                    _mark_destructive(a, f"'find ... -delete' on protected path '{s}' cannot be undone")
    for marker in ("-exec", "-execdir", "-ok", "-okdir"):
        if marker in expr:
            a.readonly = False
            idx = expr.index(marker)
            cmd_tokens = []
            for t in expr[idx + 1:]:
                if t in (";", "+"):
                    break
                cmd_tokens.append(t)
            if cmd_tokens:
                inner = _analyze_tokens(cmd_tokens, ctx, depth=1)
                if any(posixpath.basename(c) in _MKFS_BASES or posixpath.basename(c) in ("dd", "wipefs", "blkdiscard", "sgdisk", "parted", "sfdisk", "shred") for c in cmd_tokens[:1]):
                    _mark_destructive(a, f"'find ... {marker}' runs a destructive command on every matched file")
                    a.devices |= inner.devices
                elif posixpath.basename(cmd_tokens[0]) in ("rm", "chmod", "chown", "mv"):
                    recursive = any(t.startswith("-") and "r" in t.lower() for t in cmd_tokens[1:])
                    for s in starts:
                        if _is_destructive_path(s, recursive or True, ctx):
                            _mark_destructive(a, f"'find ... {marker} rm' on protected path '{s}' cannot be undone")
    return a


def _analyze_chmod_chown(tokens: list[str], base: str, ctx: _Ctx) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    recursive = any(t.startswith("-") and "R" in t for t in args)
    operands = [t for t in args if not t.startswith("-")]
    targets = operands[1:] if len(operands) > 1 else operands
    if recursive:
        for tgt in targets:
            if _is_destructive_path(tgt, True, ctx):
                _mark_destructive(a, f"Recursive '{base}' on protected path '{tgt}' can break the host system")
    return a


def _analyze_parted(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    devices = [t for t in args if _is_block_device_path(t)]
    lower = [t.lower() for t in args]
    if any(t in ("-l", "--list", "-v", "--version", "--help", "-h") for t in args) and not any(v in lower for v in _PARTED_MOD_VERBS):
        a.readonly = True
        return a
    mods = [v for v in lower if v in _PARTED_MOD_VERBS]
    reads = [v for v in lower if v in _PARTED_READ_VERBS]
    if devices and mods:
        _mark_destructive(a, f"Repartitions/modifies partition table on {devices[0]} (parted {' '.join(mods)})", devices=devices)
    elif devices and not reads:
        # Interactive partition editor without a read-only subcommand.
        _mark_destructive(a, f"Runs the partition editor on {devices[0]}", devices=devices)
    elif devices and reads and not mods:
        a.readonly = True
    return a


def _analyze_sgdisk(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    devices = [t for t in args if _is_block_device_path(t)]
    opts = [t for t in args if t.startswith("-")]
    if any(t in ("--version", "-V", "--help", "-h") for t in opts) and not devices:
        a.readonly = True
        return a
    if opts and all(t in _SGDISK_READONLY_OPTS for t in opts) and devices:
        a.readonly = True
        return a
    if devices:
        _mark_destructive(a, f"Modifies the GPT partition table on {devices[0]}", devices=devices)
    return a


def _analyze_sfdisk(tokens: list[str], base: str) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    devices = [t for t in args if _is_block_device_path(t)]
    opts = [t for t in args if t.startswith("-")]
    if base == "fdisk":
        if any(t in ("-l", "--list", "-x", "--show-details") or re.fullmatch(r"-[a-zA-Z]*l[a-zA-Z]*", t) for t in opts) and not any(t in ("-w", "--wipe", "-B", "--protect-boot") for t in opts):
            a.readonly = True
            return a
    elif base == "sfdisk":
        if opts and all(t in _PARTITION_TOOL_READONLY_SFDISK for t in opts):
            a.readonly = True
            return a
    if devices:
        _mark_destructive(a, f"Writes or edits the partition table on {devices[0]}", devices=devices)
    return a


def _analyze_wipefs(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=True)
    args = tokens[1:]
    devices = [t for t in args if _is_block_device_path(t)]
    if any(t in ("-n", "--no-act", "--no-activate") for t in args):
        return a
    if any(t in ("-a", "--all", "-o", "--offset") for t in args):
        _mark_destructive(a, "Wipes filesystem or partition signatures (wipefs)", devices=devices)
    return a


def _analyze_cryptsetup(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    value_opts = {"-c", "--cipher", "-h", "--hash", "-s", "--key-size", "-d", "--key-file",
                  "-i", "--iter-time", "-l", "--keyfile-size", "-S", "--key-slot",
                  "-o", "--offset", "-t", "--timeout", "--pbkdf", "--pbkdf-force-iterations",
                  "--type", "--header", "--uuid", "--token-id", "--token-type"}
    i = 0
    while i < len(args):
        t = args[i]
        if t.startswith("-"):
            i += 2 if t in value_opts else 1
            continue
        break
    sub = args[i].lower() if i < len(args) else ""
    rest = args[i + 1:]
    devices = [t for t in rest if _is_block_device_path(t)]
    if sub in ("luksformat", "lukserase", "erase", "luksreencrypt", "lukskillslot", "luksconvertkey"):
        _mark_destructive(a, f"Destroys or rewrites LUKS encryption metadata (cryptsetup {sub})", devices=devices)
    elif sub in ("luksdump", "isluks", "status", "luksuuid", "tcryptdump", "benchmark", "--version"):
        a.readonly = True
    return a


def _analyze_lvm(tokens: list[str], base: str) -> _Analysis:
    a = _Analysis(readonly=False)
    if base in ("pvs", "vgs", "lvs", "pvdisplay", "vgdisplay", "lvdisplay"):
        a.readonly = True
        return a
    if base in ("pvcreate", "vgcreate", "lvcreate", "pvremove", "vgremove", "lvremove", "lvreduce",
                "lvresize", "vgextend", "vgreduce"):
        devices = [t for t in tokens[1:] if _is_block_device_path(t)]
        _mark_destructive(a, f"Modifies LVM volume metadata ({base})", devices=devices)
    return a


def _analyze_mdadm(tokens: list[str]) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    devices = [t for t in args if _is_block_device_path(t)]
    if any(t in ("--detail", "--examine", "--query", "-D", "-E", "-Q", "--version") for t in args):
        a.readonly = True
        return a
    if any(t in ("--create", "--zero-superblock", "--stop", "-C", "-c", "-S") for t in args):
        _mark_destructive(a, "Creates or stops a RAID array / clears RAID metadata (mdadm)", devices=devices)
    return a


def _analyze_zpool_zfs(tokens: list[str], base: str) -> _Analysis:
    a = _Analysis(readonly=False)
    args = tokens[1:]
    devices = [t for t in args if _is_block_device_path(t)]
    if any(t in ("list", "ls", "status", "get", "show", "iostat", "history", "version", "--version") for t in args):
        a.readonly = True
        return a
    if any(t in ("create", "destroy", "labelclear", "rollback", "receive", "replace", "add", "attach", "remove") for t in args):
        _mark_destructive(a, f"Modifies ZFS storage pool or dataset ({base})", devices=devices)
    return a


def _analyze_base(b: str, tokens: list[str], ctx: _Ctx, depth: int) -> _Analysis:
    base_l = posixpath.basename(tokens[0]).lower()
    if base_l.endswith(".exe"):
        base_l = base_l[:-4]
    a = _Analysis(readonly=False)

    # ---- read-only probes and trivial commands ---------------------------
    if base_l in ("echo", "printf", "true", "false", "test", "[", "[[", ":", "which", "whereis",
                  "type", "command", "builtin"):
        a.readonly = True
        return a

    # ---- shell wrappers ---------------------------------------------------
    if base_l in _SHELLS:
        args = tokens[1:]
        joined_lower = " ".join(tokens).lower()
        for i, t in enumerate(args):
            if t == "--":
                break
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", t) and i + 1 < len(args):
                inner = _analyze_command_text(args[i + 1], ctx, depth + 1)
                return inner
            if not t.startswith("-"):
                # Shell running a script file; contents are unknown.  Direct
                # proprietary driver installers are recognised by name.
                if t.lower().endswith(".run") and ("nvidia" in joined_lower or "cuda" in joined_lower):
                    _mark_proprietary(a, [posixpath.basename(t)],
                                      "Runs a proprietary NVIDIA driver installer")
                    return a
                a.readonly = False
                return a
        a.readonly = False
        return a

    if base_l in ("chroot", "arch-chroot", "systemd-nspawn"):
        rest = tokens[1:]
        if base_l in ("chroot",):
            rest = _skip_options(rest, {"--userspec", "--groups", "--skip-chdir"})
        elif base_l == "arch-chroot":
            rest = _skip_options(rest, {"-u", "--userspec", "-g", "--groups"})
        else:
            rest = _skip_options(rest, {"-D", "--directory", "-u", "--user", "--machine", "-M",
                                        "-b", "--boot", "-n", "--network-veth"})
        if not rest:
            return a
        rest = rest[1:]  # the new root
        if not rest:
            return a
        inner = _analyze_tokens(rest, ctx, depth + 1)
        return inner

    if base_l == "xargs":
        rest = _skip_options(tokens[1:], {"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a",
                                          "--arg-file", "--replace", "--max-lines", "--max-args",
                                          "--max-procs", "--max-chars", "--delimiter", "--eof",
                                          "--process-slot-var"})
        if not rest:
            return a
        # Drop an immediately following replacement string after options that
        # were written separately, e.g. "-I {} rm {}".
        if len(rest) > 1 and rest[0] in ("{}", "%"):
            rest = rest[1:]
        inner_tokens, _hint = _unwrap(rest)
        inner_base = posixpath.basename(inner_tokens[0]).lower() if inner_tokens else ""
        if inner_base in _MKFS_BASES or inner_base.startswith("mkfs.") or inner_base in (
                "wipefs", "blkdiscard", "shred", "sgdisk", "gdisk", "sfdisk", "fdisk", "cfdisk",
                "parted", "cryptsetup"):
            devices = [t for t in inner_tokens if _is_block_device_path(t)]
            _mark_destructive(
                a,
                f"xargs feeds dynamically supplied arguments to a destructive command ({inner_base})",
                devices=devices if devices else extract_devices(" ".join(rest)),
            )
            return a
        if inner_base in ("rm", "rmdir", "unlink"):
            flags = "".join(t.lstrip("-") for t in inner_tokens[1:] if t.startswith("-") and not t.startswith("--"))
            long_flags = {t for t in inner_tokens[1:] if t.startswith("--")}
            if "r" in flags.lower() or "--recursive" in long_flags or any(t in ("{}", "*") for t in inner_tokens[1:]):
                _mark_destructive(a, "xargs feeds dynamically supplied paths to a recursive delete (rm)")
                return a
        return _analyze_tokens(rest, ctx, depth + 1)

    if base_l in ("nohup", "setsid", "eval", "su", "runuser"):
        if base_l == "su":
            args = tokens[1:]
            for i, t in enumerate(args):
                if t in ("-c", "--command") and i + 1 < len(args):
                    return _analyze_command_text(args[i + 1], ctx, depth + 1)
            return a
        if base_l == "runuser":
            rest = _skip_options(tokens[1:], {"-u", "--user", "-g", "--group", "-G", "--supp-group"})
            if rest and rest[0].startswith("-"):
                rest = rest[1:]
            return _analyze_tokens(rest, ctx, depth + 1) if rest else a
        if base_l == "eval":
            return _analyze_command_text(" ".join(tokens[1:]), ctx, depth + 1)
        return _analyze_tokens(tokens[1:], ctx, depth + 1) if len(tokens) > 1 else a

    # ---- filesystem creation / destruction -------------------------------
    if base_l in _MKFS_BASES or base_l.startswith("mkfs."):
        devices = [t for t in tokens[1:] if _is_block_device_path(t)]
        if devices:
            _mark_destructive(a, f"Formats {', '.join(devices)} with {base_l}; all data on the target is erased",
                              devices=devices)
        else:
            # mkfs on a regular image file is a normal build step.
            a.readonly = False
        return a

    if base_l == "dd":
        cmd_devices: list[str] = []
        writes_device = False
        for t in tokens[1:]:
            if t.startswith("of="):
                target = t[3:]
                if _is_block_device_path(target):
                    writes_device = True
                    cmd_devices.append(target)
        if writes_device:
            _mark_destructive(a, f"Writes raw data directly to block device {', '.join(cmd_devices)}; existing data will be overwritten",
                              devices=cmd_devices)
        return a

    if base_l in ("wipefs",):
        return _analyze_wipefs(tokens)
    if base_l == "blkdiscard":
        devices = [t for t in tokens[1:] if _is_block_device_path(t)]
        if any(t in ("-n", "--no-act") for t in tokens[1:]):
            a.readonly = True
            return a
        _mark_destructive(a, "Discards all data on the block device (blkdiscard)", devices=devices)
        return a
    if base_l == "shred":
        targets = [t for t in tokens[1:] if not t.startswith("-")]
        devices = [t for t in targets if _is_block_device_path(t)]
        if devices:
            _mark_destructive(a, "Irreversibly overwrites data with shred", devices=devices)
        else:
            _mark_destructive(a, f"Irreversibly overwrites data with shred: {' '.join(targets[:3]) or 'target file'}")
        return a
    if base_l == "parted":
        return _analyze_parted(tokens)
    if base_l in ("sgdisk", "gdisk"):
        return _analyze_sgdisk(tokens)
    if base_l in ("sfdisk", "fdisk", "cfdisk"):
        if base_l == "cfdisk":
            devices = [t for t in tokens[1:] if _is_block_device_path(t)]
            if devices:
                _mark_destructive(a, f"Runs interactive partition editor on {devices[0]}", devices=devices)
            return a
        return _analyze_sfdisk(tokens, base_l)
    if base_l == "cryptsetup":
        return _analyze_cryptsetup(tokens)
    if base_l in ("pvcreate", "vgcreate", "lvcreate", "pvremove", "vgremove", "lvremove",
                  "lvreduce", "lvresize", "vgextend", "vgreduce", "pvs", "vgs", "lvs",
                  "pvdisplay", "vgdisplay", "lvdisplay"):
        return _analyze_lvm(tokens, base_l)
    if base_l == "mdadm":
        return _analyze_mdadm(tokens)
    if base_l in ("zpool", "zfs"):
        return _analyze_zpool_zfs(tokens, base_l)
    if base_l == "btrfs":
        args = tokens[1:]
        devices = [t for t in args if _is_block_device_path(t)]
        if args and args[0] in ("subvolume", "filesystem", "device", "scrub", "balance", "fi", "qgroup"):
            if len(args) > 1 and args[1] in ("show", "list", "df", "usage", "du", "status", "sync"):
                a.readonly = True
                return a
        if any(t in ("delete", "destroy") for t in args):
            _mark_destructive(a, "Deletes a Btrfs subvolume or filesystem", devices=devices)
        return a
    if base_l in ("rm", "rmdir", "unlink"):
        if base_l in ("rmdir", "unlink"):
            a.readonly = False
            return a
        return _analyze_rm(tokens, base_l, ctx)
    if base_l == "find":
        return _analyze_find(tokens, ctx)
    if base_l in ("chmod", "chown", "chgrp"):
        return _analyze_chmod_chown(tokens, base_l, ctx)
    if base_l in ("cp", "mv", "install"):
        args = [t for t in tokens[1:] if not t.startswith("-")]
        if args:
            dst = args[-1]
            # "mv a b b_dir/" - destination may be a directory; only exact
            # device paths count here.
            if _is_block_device_path(dst):
                _mark_destructive(a, f"Writes data directly to block device {dst}; existing data will be overwritten",
                                  device=dst)
        return a
    if base_l == "tee":
        devices = [t for t in tokens[1:] if _is_block_device_path(t)]
        if devices:
            _mark_destructive(a, f"Writes data directly to block device {devices[0]}; existing data will be overwritten",
                              devices=devices)
        return a

    # ---- package management ----------------------------------------------
    if base_l in ("apt", "apt-get", "aptitude", "nala"):
        return _analyze_apt(tokens, base_l)
    if base_l == "apt-cache":
        a.readonly = True
        return a
    if base_l == "apt-mark":
        if any(t in ("showauto", "showhold", "showmanual", "show") for t in tokens[1:]):
            a.readonly = True
        return a
    if base_l == "dpkg":
        return _analyze_dpkg(tokens)
    if base_l == "pacman":
        return _analyze_pacman(tokens)
    if base_l in ("dnf", "yum"):
        return _analyze_dnf(tokens, base_l)
    if base_l == "apk":
        return _analyze_apk(tokens)
    if base_l == "zypper":
        return _analyze_zypper(tokens)
    if base_l == "flatpak":
        return _analyze_flatpak(tokens)
    if base_l in ("pip", "pip3"):
        return _analyze_pip(tokens)
    if base_l in ("snap",):
        args = tokens[1:]
        if args and args[0] in ("list", "info", "find", "changes", "--version", "version"):
            a.readonly = True
        return a
    if base_l == "rpm":
        args = tokens[1:]
        opts = "".join(t[1:] for t in args if t.startswith("-") and not t.startswith("--"))
        if any(t in ("-q", "--query", "-V", "--verify", "-K", "--checksig", "--version",
                     "--showrc", "-qa", "-qi", "-ql") for t in args) or ("q" in opts and not any(c in opts for c in "iUFe")):
            a.readonly = True
        elif "i" in opts or "U" in opts or any(t in ("-i", "--install", "-U", "--upgrade") for t in args):
            pkgs = [t for t in args if not t.startswith("-")]
            props = [p for p in pkgs if _is_proprietary_package(p)]
            if props:
                _mark_proprietary(a, props, f"Installs proprietary packages: {', '.join(props)}")
        return a

    # Direct proprietary driver installers, e.g. NVIDIA-Linux-x86_64-550.run.
    joined_raw = " ".join(tokens).lower()
    if base_l.endswith(".run") and ("nvidia" in joined_raw or "cuda" in joined_raw):
        _mark_proprietary(a, [base_l], "Runs a proprietary NVIDIA driver installer")
        return a
    if base_l == "ubuntu-drivers" and any(t in ("install", "autoinstall") for t in tokens[1:]):
        _mark_proprietary(a, ["ubuntu-drivers"],
                          "May install the proprietary NVIDIA driver automatically")
        return a

    # ---- service / network / system configuration -------------------------
    if base_l in ("systemctl", "service"):
        return _analyze_systemctl(tokens, base_l)
    if base_l == "hostname":
        args = [t for t in tokens[1:] if not t.startswith("-")]
        if args:
            return a
        a.readonly = True
        return a
    if base_l == "date":
        if any(t in ("-s", "--set", "--set=") or t.startswith("--set=") for t in tokens[1:]):
            return a
        a.readonly = True
        return a
    if base_l == "swapon":
        if len(tokens) == 1 or all(t.startswith("-") and t in ("-s", "--summary", "-v", "--show") for t in tokens[1:]) or any(t in ("-s", "--summary") for t in tokens[1:]):
            a.readonly = True
        return a
    if base_l == "sysctl":
        if all(t in ("-a", "--all") or (not t.startswith("-") and "=" not in t and not t.startswith("-w")) for t in tokens[1:]) and not any(t in ("-w", "--write", "-p", "--load") for t in tokens[1:]) and not any("=" in t for t in tokens[1:]):
            a.readonly = True
        return a

    # ---- text processing --------------------------------------------------
    if base_l in ("sed",):
        if any(t in ("-i", "--in-place") or t.startswith("-i") or re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*", t) for t in tokens[1:]):
            return a
        a.readonly = True
        return a
    if base_l in ("awk", "gawk", "mawk", "nawk"):
        raw = " ".join(tokens)
        if "system(" in raw or "getline" in raw and "|" in raw:
            return a
        a.readonly = True
        return a

    # ---- generic read-only commands --------------------------------------
    if base_l in _SIMPLE_READONLY:
        a.readonly = True
        return a

    if base_l in ("mount",):
        if len(tokens) == 1 or any(t in ("-l", "--list") for t in tokens[1:]):
            a.readonly = True
        return a
    if base_l in ("curl", "wget", "git", "ip", "nmcli", "iw", "iwctl", "rfkill", "ufw",
                  "nft", "iptables", "firewall-cmd", "timedatectl", "hostnamectl", "localectl",
                  "loginctl", "pipx", "conda", "uv", "npm", "go", "cargo", "make", "cmake"):
        if base_l in ("curl", "wget"):
            return a
        if base_l == "git":
            args = tokens[1:]
            if args and args[0] in ("status", "log", "diff", "show", "remote", "branch", "rev-parse",
                                    "describe", "ls-files", "blame", "grep", "--version"):
                a.readonly = True
                return a
            return a
        if base_l == "ip":
            if len(tokens) > 1 and tokens[1] in ("addr", "a", "link", "l", "route", "r", "neigh",
                                                "n", "rule", "maddr", "tunnel", "-j", "monitor"):
                # Only pure show/list forms are read-only.
                sub = tokens[1:]
                if sub and sub[0] == "-j":
                    sub = sub[1:]
                if sub and sub[0] in ("addr", "a", "link", "l", "route", "r", "neigh", "n", "rule", "maddr"):
                    verbs = sub[1:]
                    if not verbs or verbs[0] in ("show", "list", "ls", "get", "s", "l"):
                        a.readonly = True
                return a
            return a
        if base_l in ("nmcli", "iwctl"):
            if len(tokens) > 1 and tokens[1] in ("device", "general", "connection", "dev", "g", "c", "show",
                                                "list", "status", "devices", "station"):
                a.readonly = True
            return a
        if base_l in ("rfkill", "ufw", "nft", "iptables", "firewall-cmd", "timedatectl",
                      "hostnamectl", "localectl", "loginctl", "make", "cmake"):
            if base_l == "rfkill" and len(tokens) > 1 and tokens[1] in ("list", "block", "unblock"):
                a.readonly = tokens[1] == "list"
                return a
            if base_l == "ufw" and len(tokens) > 1 and tokens[1] == "status":
                a.readonly = True
                return a
            if base_l == "firewall-cmd" and any(t in ("--list-all", "--state", "--get-active-zones") for t in tokens[1:]):
                a.readonly = True
                return a
            if base_l in ("timedatectl", "hostnamectl", "localectl", "loginctl"):
                if len(tokens) == 1 or tokens[1] in ("status", "show", "list-sessions", "list-seats", "list-users"):
                    a.readonly = True
                return a
            return a
        return a

    # Unknown command: treat as an ordinary system change, never as read-only.
    a.unknown = True
    return a


def _analyze_tokens(tokens: list[str], ctx: _Ctx, depth: int = 0) -> _Analysis:
    if depth > 12 or not tokens:
        return _Analysis(readonly=False)
    tokens, hint = _unwrap(tokens)
    if hint == "readonly_probe":
        return _Analysis(readonly=True)
    if not tokens:
        return _Analysis(readonly=True)
    # Strip any redirections appearing in list-form arguments too (harmless
    # for argv lists but catches "sh -c"-like argv wrappers).
    return _analyze_base(posixpath.basename(tokens[0]), tokens, ctx, depth)


def _analyze_segment_text(seg: str, ctx: _Ctx, depth: int) -> _Analysis:
    try:
        tokens = shlex.split(seg, posix=True)
    except ValueError:
        tokens = seg.split()
    tokens, redirects = _extract_redirects(tokens)
    a = _Analysis(readonly=False)
    if tokens:
        a = _analyze_tokens(tokens, ctx, depth)
    else:
        a = _Analysis(readonly=True)
    for target in redirects:
        t = target.strip().strip("'\"")
        if _is_dangerous_redirect_target(t):
            _mark_destructive(a, f"Redirects output directly to block device {t}; existing data will be overwritten",
                              device=t)
        elif t not in _SAFE_REDIRECT_TARGETS and not t.startswith("/dev/fd/") and not t.startswith("/proc/self/fd/") \
                and not re.fullmatch(r"&\d+", t):
            a.writes_file = True
            a.readonly = False
    return a


def _analyze_command_text(text: str, ctx: _Ctx, depth: int = 0) -> _Analysis:
    if depth > 12:
        return _Analysis(readonly=False, unknown=True)
    result = _Analysis(readonly=True)
    # Analyze command substitutions first: they execute inside the command.
    for inner in _extract_substitutions(text):
        if inner.strip():
            result.merge(_analyze_command_text(inner, ctx, depth + 1))
    segments = _split_shell_segments(text)
    if not segments:
        result.readonly = False
        return result
    for seg in segments:
        result.merge(_analyze_segment_text(seg, ctx, depth + 1))
    return result


# ---------------------------------------------------------------------------
# Natural-language approval parsing
# ---------------------------------------------------------------------------
_NEGATED_APPROVAL_RE = [
    re.compile(r"\b(?:do\s+not|don'?t|dont|never)\s+(?:approve|allow|proceed|continue|format|wipe|erase|do\s+it|go\s+ahead)\b"),
    re.compile(r"\b(?:not|isn'?t|is\s+not|am\s+not|i'?m\s+not)\s+(?:approved?|approving|allowed|okay|ok|safe|authori[sz]ed)\b"),
    re.compile(r"\b(?:i\s+)?(?:do\s+not|don'?t|dont)\s+want\b"),
    re.compile(r"\bno\s+(?:way|thanks?|thank\s+you|deal)\b"),
    re.compile(r"\b(?:not|never)\s+(?:a\s+good\s+idea|now|yet)\b"),
    re.compile(r"\bdisapprove\b|\bdisapprove[ds]?\b"),
]
_AFFIRMATIVE_PHRASES = [
    r"\byes\b", r"\byep\b", r"\byeah\b", r"\byup\b", r"\bya\b", r"\by\b",
    r"\bapprove[ds]?\b", r"\bapproving\b", r"\bi\s+approve\b",
    r"\bconfirm(?:ed|s)?\b", r"\bgo\s+ahead\b", r"\bproceed\b", r"\bproceeding\b",
    r"\bdo\s+it\b", r"\bgo\s+for\s+it\b", r"\bplease\s+do\b", r"\bauthori[sz]ed?\b",
    r"\bi\s+agree\b", r"\bagree[ds]?\b", r"\baffirmative\b", r"\byes\s+please\b",
    r"\baccept(?:ed)?\b", r"\bgreen\s*light\b", r"\bokay\s+to\s+proceed\b", r"\bok\s+to\s+proceed\b",
    r"\bsure,?\s+(?:please\s+)?(?:go\s+ahead|proceed|do\s+it|approve)\b",
]
_AFFIRMATIVE_RE = [re.compile(p) for p in _AFFIRMATIVE_PHRASES]
_NEGATIVE_RE = [
    re.compile(r"\bno\b"), re.compile(r"\bnope\b"), re.compile(r"\bnah\b"),
    re.compile(r"\babsolutely\s+not\b"), re.compile(r"\bnot\s+(?:a\s+chance|happening|doing\s+that)\b"),
    re.compile(r"^\s*not\s*$"),
    re.compile(r"\bdon'?t\b"), re.compile(r"\bdont\b"), re.compile(r"\bdo\s+not\b"),
    re.compile(r"\bcancel(?:led|ing)?\b"), re.compile(r"\babort(?:ed|ing)?\b"),
    re.compile(r"\bstop\b"), re.compile(r"\bdeny\b"), re.compile(r"\bdenied\b"),
    re.compile(r"\breject(?:ed)?\b"), re.compile(r"\bdecline[ds]?\b"), re.compile(r"\bnegative\b"),
    re.compile(r"\bnever\b"),
]
_HESITATION_RE = [re.compile(p) for p in (r"\bwait\b", r"\bhold\s+on\b", r"\bnot\s+now\b", r"\bnot\s+yet\b",
                                         r"\bexplain\b", r"\bwhat\s+does\b", r"\bwhat\s+will\b",
                                         r"\bare\s+you\s+sure\b", r"\bmaybe\b", r"\bhmm+\b",
                                         r"\blet\s+me\s+(?:think|check)\b")]

# Replies that are positive-sounding but not explicit approval.
_VAGUE_ONLY = {
    "ok", "okay", "k", "sure", "fine", "whatever", "sounds good", "alright", "all right",
    "cool", "great", "good", "go", "continue", "yes?", "ok?", "sure?", "do what you think",
    "up to you", "your call", "if you think so", "if you think that's best", "sure do something",
    "ok whatever", "do something", "as you wish", "please continue", "go on",
}


def _normalize_reply(text: str) -> str:
    t = (text or "").strip().lower()
    t = re.sub(r"[\u2019\u2018]", "'", t)
    t = re.sub(r"[!?.,;:]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def is_affirmative(text: str) -> bool:
    """True only for an explicit, unambiguous approval."""
    raw = (text or "").strip().lower()
    if not raw:
        return False
    t = _normalize_reply(raw)
    if not t:
        return False
    # Bare vague acknowledgements never count, even if the reply ends with "?".
    if t in _VAGUE_ONLY:
        return False
    if re.match(r"^(?:ok|okay|sure|fine|whatever|alright|all right|sounds good|cool|good|great)(?:\s+(?:whatever|then|i guess|i suppose))?$", t):
        return False
    if "?" in raw:
        # A question is not a clear approval.
        return False
    if any(r.search(t) for r in _NEGATED_APPROVAL_RE):
        return False
    if any(r.search(t) for r in _NEGATIVE_RE):
        return False
    if any(r.search(t) for r in _HESITATION_RE):
        return False
    return any(r.search(t) for r in _AFFIRMATIVE_RE)


def is_negative(text: str) -> bool:
    raw = (text or "").strip().lower()
    if not raw:
        return False
    t = _normalize_reply(raw)
    if any(r.search(t) for r in _NEGATED_APPROVAL_RE):
        return True
    if any(r.search(t) for r in _AFFIRMATIVE_RE):
        return False
    return any(r.search(t) for r in _NEGATIVE_RE)


def resolve_user_approval(store, approval_id: str, text: str) -> str:
    """Resolve a pending approval from a natural-language user reply.

    Returns 'granted', 'denied', 'not_granted' or 'expired'.  Vague or
    unrelated replies leave the approval pending.
    """
    approval = store.get_approval(approval_id) if approval_id else None
    if not approval:
        return "not_granted"
    status = approval.get("status", "pending")
    if status == "granted":
        return "granted"
    if status == "denied":
        return "denied"
    if status == "expired":
        return "expired"
    if status != "pending":
        return "not_granted"
    expires_at = approval.get("expires_at")
    if expires_at and float(expires_at) < time.time():
        store.set_approval_status(approval_id, "expired", text or "")
        return "expired"
    t = _normalize_reply(text)
    if not t:
        return "not_granted"
    if any(r.search(t) for r in _NEGATED_APPROVAL_RE):
        store.set_approval_status(approval_id, "denied", text)
        return "denied"
    if is_affirmative(text):
        store.set_approval_status(approval_id, "granted", text)
        return "granted"
    if is_negative(text):
        store.set_approval_status(approval_id, "denied", text)
        return "denied"
    return "not_granted"


# ---------------------------------------------------------------------------
# Policy engine
# ---------------------------------------------------------------------------
class PolicyEngine:
    """Classifies commands and enforces target scope and approval rules."""

    def __init__(self, protected_devices: Iterable[str] | None = None,
                 live_device: str | None = None,
                 target_disks: Iterable[str] | None = None,
                 target_root: str = "/mnt/aios-target"):
        self.protected_devices = [d for d in (protected_devices or []) if d]
        self.live_device = live_device or None
        self.target_disks = [d for d in (target_disks or []) if d]
        self.target_root = target_root or "/mnt/aios-target"

    def classify(self, command: Any, cwd: str = "", privileged: bool = False,
                 operation_class: str | None = None, target_device: str | None = None,
                 live_device: str | None = None,
                 target_disks: Iterable[str] | None = None,
                 protected_devices: Iterable[str] | None = None) -> PolicyDecision:
        ctx = _Ctx(cwd=cwd, target_root=self.target_root)
        text = canonical_command(command)
        if isinstance(command, (list, tuple)):
            tokens = [str(t) for t in command]
            analysis = _analyze_tokens(tokens, ctx, 0)
            if not tokens:
                analysis.readonly = False
        else:
            analysis = _analyze_command_text(str(command), ctx, 0)

        # Heuristic class.
        if analysis.destructive:
            cls = "destructive"
            risk = "high"
        elif analysis.proprietary_pkgs:
            cls = "proprietary"
            risk = "medium"
        elif privileged:
            cls = "privileged"
            risk = "medium" if not analysis.readonly else "low"
        elif analysis.readonly and not analysis.writes_file:
            cls = "readonly"
            risk = "low"
        else:
            cls = "system_change"
            risk = "low"

        # An explicit override may escalate the class but never downgrade it.
        if operation_class:
            if operation_class not in _CLASS_SEVERITY:
                operation_class = "system_change"
            if _CLASS_SEVERITY[operation_class] > _CLASS_SEVERITY[cls]:
                cls = operation_class
                if cls in _APPROVAL_CLASSES:
                    risk = "high" if cls == "destructive" else "medium"
                    if cls == "destructive" and not analysis.reasons:
                        analysis.reasons.append(
                            f"Operation explicitly classified as destructive: {text}"
                        )

        devices = sorted(analysis.devices)
        eff_target = target_device or (devices[0] if devices else "")
        requires_approval = cls in _APPROVAL_CLASSES

        # Scope checks: apply to any operation that touches block devices.
        live = live_device or self.live_device
        target_disks_eff = list(target_disks) if target_disks is not None else list(self.target_disks)
        protected = list(protected_devices) if protected_devices is not None else list(self.protected_devices)
        blocked = False
        protected_hit = False
        block_reason = ""

        approval_list: list[str] = []
        if cls == "destructive":
            approval_list.append("This operation can permanently erase data or operating systems.")
        if cls == "proprietary":
            approval_list.append("Proprietary drivers or firmware have separate licensing terms.")

        allows: list[str] = [a for a in ([target_device] if target_device else []) + target_disks_eff if a]
        if not devices and eff_target:
            devices = [eff_target]

        if devices:
            if live:
                for d in devices:
                    if _device_under(d, live):
                        blocked = True
                        protected_hit = True
                        block_reason = (
                            f"Block device {d} is on the live AI OS installation media ({live}); "
                            "the live medium must never be modified."
                        )
                        break
            if not blocked and allows:
                for d in devices:
                    if not any(_device_under(d, a) for a in allows):
                        blocked = True
                        protected_hit = True
                        block_reason = (
                            f"Block device {d} is outside the approved target "
                            f"({', '.join(allows)}). Unrelated drives are protected."
                        )
                        break
            if not blocked and protected and cls == "destructive":
                for d in devices:
                    for p in protected:
                        if _device_under(d, p) and not (target_device and _device_under(d, target_device)):
                            blocked = True
                            protected_hit = True
                            block_reason = (
                                f"Block device {d} contains an existing operating system or protected data "
                                f"({p}) and is not the selected target."
                            )
                            break
                    if blocked:
                        break
        elif target_device and allows:
            # Non-device destructive operation (e.g. find -delete or shred on a
            # regular file): target scope still comes from explicit target.
            pass

        # Consequences text.
        consequences_parts: list[str] = []
        if cls == "destructive":
            dev_txt = ", ".join(devices) if devices else "the target path"
            consequences_parts.append(
                f"Destructive operation on {dev_txt}: {text}. "
                "This can erase partition tables, filesystems, bootloaders or data and cannot be undone."
            )
        elif cls == "proprietary":
            pkgs = ", ".join(sorted(analysis.proprietary_pkgs)) if analysis.proprietary_pkgs else "unnamed packages"
            consequences_parts.append(
                f"Installs proprietary drivers or firmware ({pkgs}) via: {text}. "
                "Licensing terms apply and the software is not open source."
            )
        for r in analysis.reasons:
            if cls != "proprietary" or "proprietary" not in r.lower():
                if r not in consequences_parts:
                    consequences_parts.append(r)
        consequences = " ".join(dict.fromkeys(consequences_parts)).strip()
        if cls == "readonly" and not consequences:
            consequences = ""

        reason = block_reason or "; ".join(analysis.reasons)
        if not reason:
            if cls == "destructive":
                reason = "Destructive operation requires explicit approval"
            elif cls == "proprietary":
                reason = "Proprietary driver or firmware installation requires explicit approval"
            elif cls == "readonly":
                reason = "Read-only operation"
            else:
                reason = "Operation within approved scope" if allows else "Normal system operation"

        if blocked:
            requires_approval = False

        op_hash = compute_operation_hash(command, eff_target, cls)
        return PolicyDecision(
            operation_class=cls,
            requires_approval=requires_approval,
            blocked=blocked,
            protected=protected_hit,
            reason=reason,
            target_device=eff_target,
            operation_hash=op_hash,
            consequences=consequences,
            risk=risk,
        )
