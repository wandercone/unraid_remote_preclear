#!/usr/bin/env python3
"""
3rd Party Unraid Disk Pre-Clear Script
Clears a disk and writes the Unraid signature
"""

import argparse
import fcntl
import logging
import os
import re
import stat as stat_module
import struct
import subprocess
import sys
import time

# Unraid MBR / partition-table constants !DO NOT CHANGE!
MBR_MAX_BLOCKS_32       = 0xFFFFFFFF  # max 32-bit block count in a standard MBR field
UNRAID_SIZE1_2TB_PLUS   = 0x00020000  # size1 sentinel for disks >= 2 TB
UNRAID_SIZE2_2TB_PLUS   = 0xFFFFFF00  # size2 sentinel for disks >= 2 TB
UNRAID_START_SECTOR_2TB = 1           # partition 1 start sector for >= 2 TB
UNRAID_START_SECTOR_STD = 64          # partition 1 start sector for < 2 TB
MBR_SIGNATURE           = b'\x55\xAA'
MBR_MIN_SIZE            = 512         # minimum device size to hold a valid MBR

LOG_PATH = "/var/log/preclear.log"
CHECKPOINT_INTERVAL = 500  # save resume checkpoint every N blocks (~1 GB with 2 MB blocks)

DRY_RUN = False  # set via --dry-run CLI flag


_audit = logging.getLogger("preclear.audit")
_audit.setLevel(logging.INFO)
_audit.propagate = False


def _setup_audit_log():
    try:
        fh = logging.FileHandler(LOG_PATH, mode='a')
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(message)s"))
        _audit.addHandler(fh)
    except OSError:
        # Non-fatal: log directory may not be writable during testing
        pass


def audit(msg, level=logging.INFO):
    _audit.log(level, msg)


class DiskInfo:
    def __init__(self, device, serial, model, size):
        self.device = device
        self.serial = serial
        self.model = model
        self.size = size
        self.size_human = self._format_size(size)

    def _format_size(self, size_bytes):
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if size_bytes < 1024.0:
                return f"{size_bytes:.2f} {unit}"
            size_bytes /= 1024.0
        return f"{size_bytes:.2f} PB"

    def __str__(self):
        return f"{self.device}: {self.model}_{self.serial} ({self.size_human})"


# Allow only /dev/ followed by alphanumeric, underscore, or hyphen characters
_DEVICE_RE = re.compile(r'^/dev/[\w-]+$')


def validate_device_path(device_path):
    """Return (ok: bool, reason: str|None).  Checks path safety and block-device existence."""
    if not isinstance(device_path, str):
        return False, "not a string"
    if not device_path.startswith('/dev/'):
        return False, "path must start with /dev/"
    if '..' in device_path:
        return False, "path traversal not allowed"
    if not _DEVICE_RE.match(device_path):
        return False, "invalid characters in device path"
    if not os.path.exists(device_path):
        return False, "device does not exist"
    try:
        st = os.stat(device_path)
        if not stat_module.S_ISBLK(st.st_mode):
            return False, "not a block device"
    except OSError as e:
        return False, f"cannot stat device: {e}"
    return True, None


def run_command(args, check=True):
    """Run *args* as a subprocess (no shell). Returns stdout on success, None on failure."""
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            check=check,
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError:
        if check:
            audit(f"Command failed: {args[0]}", logging.WARNING)
        return None
    except FileNotFoundError:
        if check:
            audit(f"Command not found: {args[0]}", logging.WARNING)
        return None


def is_device_in_use(device_path):
    device_name = os.path.basename(device_path)

    # Check if any partitions are mounted (filter in Python — no shell pipe needed)
    mount_output = run_command(['mount'], check=False)
    if mount_output:
        for line in mount_output.split('\n'):
            if line.startswith(device_path):
                return True, "partition mounted"

    # Check holders (dm-crypt / LUKS / MD members etc.)
    holders_path = f"/sys/block/{device_name}/holders"
    if os.path.exists(holders_path):
        holders = os.listdir(holders_path)
        if holders:
            return True, f"used by {', '.join(holders)}"

    # Check dm-crypt / device-mapper mapped devices
    dmsetup_output = run_command(['dmsetup', 'table'], check=False)
    if dmsetup_output and device_name in dmsetup_output:
        return True, "LUKS/dm-crypt in use"

    # Check LVM
    pvs_output = run_command(['pvs'], check=False)
    if pvs_output and device_path in pvs_output:
        return True, "LVM physical volume"

    # Check MD RAID via /proc/mdstat (read directly — no subprocess needed)
    try:
        with open('/proc/mdstat', 'r') as f:
            if device_name in f.read():
                return True, "RAID member"
    except OSError:
        pass

    # Check mount points via lsblk
    lsblk_output = run_command(
        ['lsblk', '-no', 'MOUNTPOINT', device_path], check=False
    )
    if lsblk_output:
        for line in lsblk_output.split('\n'):
            if line.strip():
                return True, "has mounted filesystem"

    return False, None


def get_disk_list():
    disks = []
    skipped = []

    lsblk_output = run_command(['lsblk', '-ndo', 'NAME,TYPE'])
    if not lsblk_output:
        return disks

    for line in lsblk_output.split('\n'):
        parts = line.split()
        if not parts or parts[-1] != 'disk':
            continue

        device_name = parts[0]
        device_path = f"/dev/{device_name}"

        ok, reason = validate_device_path(device_path)
        if not ok:
            skipped.append((device_path, f"invalid path: {reason}"))
            continue

        in_use, reason = is_device_in_use(device_path)
        if in_use:
            skipped.append((device_path, reason))
            continue

        udev_info = run_command(
            ['udevadm', 'info', '--query=property', f'--name={device_path}']
        )
        if not udev_info:
            continue

        serial = ""
        model = ""
        for info_line in udev_info.split('\n'):
            if info_line.startswith("ID_SERIAL_SHORT="):
                serial = info_line.split("=", 1)[1]
            elif info_line.startswith("ID_MODEL="):
                model = info_line.split("=", 1)[1]

        size_str = run_command(['blockdev', '--getsize64', device_path])
        try:
            size = int(size_str) if size_str else 0
        except ValueError:
            size = 0

        if size <= 0:
            skipped.append((device_path, "cannot determine size"))
            continue

        if serial or model:
            disks.append(DiskInfo(device_path, serial, model, size))

    if skipped:
        print("\nSkipped devices (in use or invalid):")
        for dev, reason in skipped:
            print(f"  {dev}: {reason}")

    return disks


def verify_root():
    try:
        uid = os.geteuid()
    except AttributeError:
        print("ERROR: Cannot determine effective user ID (unsupported OS)")
        sys.exit(1)
    if uid != 0:
        print("ERROR: This script must be run as root")
        sys.exit(1)


def _checkpoint_path(device):
    safe = device.replace('/', '_')
    return f"/tmp/preclear{safe}.ckpt"


def _load_checkpoint(device):
    path = _checkpoint_path(device)
    try:
        if os.path.exists(path):
            with open(path, 'r') as f:
                return int(f.read().strip())
    except Exception:
        pass
    return 0


def _save_checkpoint(device, blocks_written):
    try:
        with open(_checkpoint_path(device), 'w') as f:
            f.write(str(blocks_written))
    except Exception:
        pass


def _delete_checkpoint(device):
    try:
        os.unlink(_checkpoint_path(device))
    except Exception:
        pass


def zero_disk(device, size):
    if size <= 0:
        print(f"ERROR: Invalid device size ({size}). Cannot zero.")
        return False

    in_use, reason = is_device_in_use(device)
    if in_use:
        print(f"\nERROR: Device became in-use since confirmation: {reason}")
        audit(f"ABORT zero_disk {device}: device in use ({reason})", logging.ERROR)
        return False

    print(f"\nZeroing disk {device}...")
    print(f"Total size: {size / (1024**3):.2f} GB")

    if DRY_RUN:
        print("[DRY RUN] Skipping actual write.")
        audit(f"DRY RUN zero_disk {device} size={size}")
        return True

    block_size   = 2 * 1024 * 1024  # 2 MB blocks
    blocks_total = size // block_size
    bar_width    = 40
    update_interval = 5
    start_time   = time.time()
    last_update  = start_time

    resume_block = _load_checkpoint(device)
    if 0 < resume_block < blocks_total:
        answer = input(
            f"  Checkpoint found at block {resume_block}/{blocks_total}. "
            "Resume? [y/N]: "
        ).strip().lower()
        if answer != 'y':
            resume_block = 0
    else:
        resume_block = 0

    blocks_written = resume_block
    audit(f"BEGIN zero_disk {device} size={size} start_block={blocks_written}")

    try:
        with open(device, 'r+b') as disk:
            try:
                fcntl.flock(disk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except IOError:
                print(f"\nERROR: Cannot acquire exclusive lock on {device}")
                audit(f"ABORT zero_disk {device}: cannot acquire lock", logging.ERROR)
                return False

            zero_block = b'\x00' * block_size
            disk.seek(resume_block * block_size)

            while blocks_written < blocks_total:
                try:
                    disk.write(zero_block)
                except IOError as e:
                    print(f"\nERROR: Write failed at block {blocks_written}: {e}")
                    audit(
                        f"FAIL zero_disk {device}: write error at block {blocks_written}: {e}",
                        logging.ERROR,
                    )
                    _save_checkpoint(device, blocks_written)
                    return False

                blocks_written += 1

                if blocks_written % CHECKPOINT_INTERVAL == 0:
                    _save_checkpoint(device, blocks_written)

                current_time = time.time()
                if current_time - last_update >= update_interval:
                    elapsed = max(current_time - start_time, 0.001)
                    percent = blocks_written / blocks_total
                    bytes_written = blocks_written * block_size
                    speed = bytes_written / elapsed / (1024 * 1024)
                    filled = int(bar_width * percent)
                    bar = '=' * filled + '-' * (bar_width - filled)
                    sys.stdout.write(
                        f"\r[{bar}] {percent * 100:5.1f}% | "
                        f"{speed:6.1f} MB/s | "
                        f"{int(elapsed)}s elapsed"
                    )
                    sys.stdout.flush()
                    last_update = current_time

            remaining = size % block_size
            if remaining > 0:
                try:
                    disk.write(b'\x00' * remaining)
                except IOError as e:
                    print(f"\nERROR: Write failed at end: {e}")
                    audit(f"FAIL zero_disk {device}: write error at end: {e}", logging.ERROR)
                    return False

        elapsed = max(time.time() - start_time, 0.001)
        avg_speed = size / elapsed / (1024 * 1024)
        sys.stdout.write("\r" + " " * 80 + "\r")
        sys.stdout.write(
            f"[{'=' * bar_width}] 100.0% | "
            f"{avg_speed:6.1f} MB/s | "
            f"{int(elapsed)}s total\n"
        )
        sys.stdout.flush()

        _delete_checkpoint(device)
        audit(f"COMPLETE zero_disk {device} elapsed={int(elapsed)}s speed={avg_speed:.1f}MB/s")
        print("\nZeroing complete.")
        return True

    except Exception as e:
        print(f"\nERROR: Failed to zero disk: {e}")
        audit(f"ERROR zero_disk {device}: {e}", logging.ERROR)
        return False


def write_unraid_signature(device, size):
    # Rewrote the original function from preclear_disk.sh
    print(f"\nWriting Unraid signature to {device}...")
    if size < MBR_MIN_SIZE:
        print(f"ERROR: Device too small ({size} bytes) to write MBR signature")
        return False

    if DRY_RUN:
        print("[DRY RUN] Skipping signature write.")
        audit(f"DRY RUN write_unraid_signature {device}")
        return True

    try:
        blocks_512   = size // 512
        start_sector = UNRAID_START_SECTOR_STD
        size1 = 0
        size2 = 0

        # For disks >= 2 TB
        if blocks_512 >= MBR_MAX_BLOCKS_32:
            size1 = UNRAID_SIZE1_2TB_PLUS
            size2 = UNRAID_SIZE2_2TB_PLUS
            start_sector   = UNRAID_START_SECTOR_2TB
            partition_size = MBR_MAX_BLOCKS_32
        else:
            partition_size = blocks_512 - start_sector

        with open(device, 'r+b') as disk:
            try:
                fcntl.flock(disk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except IOError:
                print(f"\nERROR: Cannot acquire exclusive lock on {device}")
                return False

            # Step 1: Clear partition table entries (offset 462–509)
            disk.seek(462)
            disk.write(b'\x00' * 48)

            # Step 2: Clear MBR boot code area (offset 0–445)
            disk.seek(0)
            disk.write(b'\x00' * 446)

            # Step 3: Write Unraid partition entry (16 bytes at offset 446)
            # Format: 4 × little-endian uint32  — thx Rysz
            partition_entry = struct.pack('<IIII', size1, size2, start_sector, partition_size)
            disk.seek(446)
            disk.write(partition_entry)

            # Step 4: Write MBR boot signature at offset 510–511
            disk.seek(510)
            disk.write(MBR_SIGNATURE)

            # Step 5: Flush
            disk.flush()
            os.fsync(disk.fileno())

        # Step 6: Tell kernel to re-read partition table
        run_command(['blockdev', '--rereadpt', device])
        time.sleep(1)

        audit(f"COMPLETE write_unraid_signature {device}")
        print("Signature written successfully")
        return True

    except Exception as e:
        print(f"ERROR: Failed to write signature: {e}")
        audit(f"ERROR write_unraid_signature {device}: {e}", logging.ERROR)
        return False


def verify_signature(device, size):
    # Rewrote the original function from preclear_disk.sh
    print(f"\nVerifying Unraid signature on {device}...")

    if DRY_RUN:
        print("[DRY RUN] Skipping verification.")
        return True

    try:
        with open(device, 'rb') as disk:
            # Step 1: Check MBR signature bytes
            disk.seek(510)
            sig = disk.read(2)
            if sig != MBR_SIGNATURE:
                print("ERROR: Invalid MBR signature bytes")
                return False

            # Step 2: Check boot area is clear
            disk.seek(0)
            boot_area = disk.read(446)
            if boot_area != b'\x00' * 446:
                print("ERROR: Boot area is not cleared")
                return False

            print("Signature verified successfully")
            return True

    except Exception as e:
        print(f"ERROR: Failed to verify signature: {e}")
        return False


def main():
    global DRY_RUN

    parser = argparse.ArgumentParser(
        description="Pre-clear a disk and write the Unraid signature"
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help="Validate and report without writing anything to disk",
    )
    args = parser.parse_args()
    DRY_RUN = args.dry_run

    _setup_audit_log()
    audit(f"START preclear user={os.getenv('SUDO_USER', 'root')} dry_run={DRY_RUN}")
    verify_root()

    if DRY_RUN:
        print("[DRY RUN MODE] No data will be written to disk.")

    # Get list of available disks
    print("\nScanning for available disks...")
    disks = get_disk_list()

    if not disks:
        print("No available disks found")
        sys.exit(1)

    # Display disk list
    print("\nAvailable disks:")
    print("-" * 60)
    for i, disk in enumerate(disks, 1):
        print(f"{i}. {disk}")
    print("-" * 60)

    # Get user selection
    while True:
        choice = input("\nSelect disk number (or 'q' to quit): ").strip()
        if choice.lower() == 'q':
            sys.exit(0)
        if not choice.isdigit():
            print("Invalid input. Enter a number.")
            continue
        idx = int(choice) - 1
        if 0 <= idx < len(disks):
            selected_disk = disks[idx]
            break
        print(f"Invalid selection. Enter 1–{len(disks)}.")

    # Confirm selection
    print(f"\n{'!' * 60}")
    print(f"WARNING: ALL DATA ON {selected_disk.device} WILL BE DESTROYED")
    print(f"Device: {selected_disk}")
    print(f"{'!' * 60}")

    # Pre-confirmation TOCTOU guard
    in_use, reason = is_device_in_use(selected_disk.device)
    if in_use:
        print(f"\nERROR: Device is currently in use: {reason}")
        print("Cannot proceed with preclear operation.")
        sys.exit(1)

    confirm = input("\nType 'YES' to continue: ").strip()
    if confirm != 'YES':
        print("Operation cancelled.")
        sys.exit(0)

    audit(
        f"CONFIRMED {selected_disk.device} "
        f"model={selected_disk.model} serial={selected_disk.serial} size={selected_disk.size}"
    )

    # zero_disk performs a final in-use check (post-confirmation TOCTOU guard)
    print("Starting preclear process...")

    if not zero_disk(selected_disk.device, selected_disk.size):
        print("\nERROR: Zeroing failed")
        audit(f"FAIL preclear {selected_disk.device}: zeroing failed", logging.ERROR)
        sys.exit(1)

    if not write_unraid_signature(selected_disk.device, selected_disk.size):
        print("\nERROR: Failed to write signature")
        audit(f"FAIL preclear {selected_disk.device}: signature write failed", logging.ERROR)
        sys.exit(1)

    if not verify_signature(selected_disk.device, selected_disk.size):
        print("\nERROR: Signature verification failed")
        audit(f"FAIL preclear {selected_disk.device}: signature verification failed", logging.ERROR)
        sys.exit(1)

    audit(f"SUCCESS preclear {selected_disk.device}")
    print("\n" + "=" * 60)
    print("SUCCESS: Disk is ready for Unraid")
    print("=" * 60)
    print(f"\nDisk {selected_disk.device} has been precleared and is ready")
    print("to be added to your Unraid array.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\nOperation cancelled by user.")
        sys.exit(1)
    except Exception as e:
        print(f"\n\nUnexpected error: {e}")
        sys.exit(1)
