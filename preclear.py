#!/usr/bin/env python3
"""
3rd Party Unraid Disk Pre-Clear Script
Clears a disk and writes the Unraid signature
"""

import os
import sys
import subprocess
import time
import struct
from pathlib import Path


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


def run_command(cmd, check=True):
    try:
        result = subprocess.run(
            cmd, 
            shell=True, 
            capture_output=True, 
            text=True, 
            check=check
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        if check:
            print(f"Command failed: {cmd}")
            print(f"Error: {e.stderr}")
        return None


def is_device_in_use(device_path):
    device_name = os.path.basename(device_path)
    
    # Check if any partitions are mounted
    mount_check = run_command(f"mount | grep '^{device_path}'", check=False)
    if mount_check:
        return True, "partition mounted"
    
    # This catches active dm-crypt/LUKS devices
    holders_path = f"/sys/block/{device_name}/holders"
    if os.path.exists(holders_path):
        holders = os.listdir(holders_path)
        if holders:
            return True, f"used by {', '.join(holders)}"
    
    # Check if device is part of LUKS/dm-crypt (only if actively mapped)
    dmsetup_check = run_command(f"dmsetup table 2>/dev/null | grep '{device_name}'", check=False)
    if dmsetup_check:
        return True, "LUKS/dm-crypt in use"
    
    # Check if device is used in LVM
    pvs_check = run_command(f"pvs 2>/dev/null | grep '{device_path}'", check=False)
    if pvs_check:
        return True, "LVM physical volume"
    
    # Check if device is part of RAID
    mdstat = run_command("cat /proc/mdstat 2>/dev/null", check=False)
    if mdstat and device_name in mdstat:
        return True, "RAID member"
    
    # Check lsblk for any children or mountpoints
    lsblk_check = run_command(f"lsblk -no MOUNTPOINT {device_path} 2>/dev/null", check=False)
    if lsblk_check:
        for line in lsblk_check.split('\n'):
            mountpoint = line.strip()
            if mountpoint:
                return True, "has mounted filesystem"
    
    return False, None


def get_disk_list():
    disks = []
    skipped = []
    
    # Find all block devices
    lsblk_output = run_command("lsblk -ndo NAME,TYPE | grep disk")
    if not lsblk_output:
        return disks
    
    for line in lsblk_output.split('\n'):
        parts = line.split()
        if not parts:
            continue
            
        device_name = parts[0]
        device_path = f"/dev/{device_name}"
        
        in_use, reason = is_device_in_use(device_path)
        if in_use:
            skipped.append((device_path, reason))
            continue
        
        udev_info = run_command(f"udevadm info --query=property --name={device_path}")
        if not udev_info:
            continue
        
        serial = ""
        model = ""
        
        for line in udev_info.split('\n'):
            if line.startswith("ID_SERIAL_SHORT="):
                serial = line.split("=", 1)[1]
            elif line.startswith("ID_MODEL="):
                model = line.split("=", 1)[1]
        size = run_command(f"blockdev --getsize64 {device_path}")
        if size:
            size = int(size)
        else:
            size = 0
        
        if serial or model:  # Only add if we got some info
            disks.append(DiskInfo(device_path, serial, model, size))
    
    if skipped:
        print("\nSkipped devices (in use):")
        for dev, reason in skipped:
            print(f"  {dev}: {reason}")
    
    return disks

def verify_root():
    if os.geteuid() != 0:
        print("ERROR: This script must be run as root")
        sys.exit(1)

def zero_disk(device, size):
    print(f"\nZeroing disk {device}...")
    print(f"Total size: {size / (1024**3):.2f} GB")

    block_size = 2 * 1024 * 1024  # 2MB blocks
    blocks_total = size // block_size
    blocks_written = 0
    errors = []

    update_interval = 5
    bar_width = 40   
    start_time = time.time()
    last_update = start_time

    try:
        with open(device, 'wb') as disk:
            zero_block = b'\x00' * block_size

            while blocks_written < blocks_total:
                try:
                    disk.write(zero_block)
                    blocks_written += 1
                except IOError as e:
                    error_msg = f"Write error at block {blocks_written}: {e}"
                    print(f"\nWARNING: {error_msg}")
                    errors.append(error_msg)
                    blocks_written += 1
                    continue

                # progress update
                current_time = time.time()
                if current_time - last_update >= update_interval:
                    percent = (blocks_written / blocks_total)
                    elapsed = current_time - start_time
                    bytes_written = blocks_written * block_size
                    speed = bytes_written / elapsed / (1024 * 1024)  # MB/s

                    filled = int(bar_width * percent)
                    bar = '=' * filled + '-' * (bar_width - filled)

                    sys.stdout.write(
                        f"\r[{bar}] {percent * 100:5.1f}% | "
                        f"{speed:6.1f} MB/s | "
                        f"{int(elapsed)}s elapsed"
                    )
                    sys.stdout.flush()
                    last_update = current_time

            # handle remaining bytes
            remaining = size % block_size
            if remaining > 0:
                try:
                    disk.write(b'\x00' * remaining)
                except IOError as e:
                    errors.append(f"Write error at end: {e}")

        # final line overwrite with 100%
        elapsed = time.time() - start_time
        avg_speed = size / elapsed / (1024 * 1024)
        sys.stdout.write(
            "\r" + " " * 80 + "\r"  
        )
        sys.stdout.write(
            f"[{'=' * bar_width}] 100.0% | "
            f"{avg_speed:6.1f} MB/s | "
            f"{int(elapsed)}s total\n"
        )
        sys.stdout.flush()

        if errors:
            print(f"\nWARNING: {len(errors)} errors occurred during zeroing:")
            for err in errors[:10]:
                print(f"  - {err}")
            if len(errors) > 10:
                print(f"  ... and {len(errors) - 10} more errors")
            return False

        print("\nZeroing complete.")
        return True

    except Exception as e:
        print(f"\nERROR: Failed to zero disk: {e}")
        return False

def write_unraid_signature(device, size):
    # Rewrote the original function from preclear_disk.sh 
    print(f"\nWriting Unraid signature to {device}...")    
    try:
        blocks_512 = size // 512
        max_mbr_blocks = 0xFFFFFFFF
        start_sector = 64
        size1 = 0
        size2 = 0

        # For disks >= 2TB
        if blocks_512 >= max_mbr_blocks:
            size1 = 0x00020000
            size2 = 0xFFFFFF00
            start_sector = 1
            partition_size = 0xFFFFFFFF
        else:
            partition_size = blocks_512 - start_sector

        with open(device, 'r+b') as disk:
            # Step 1: Clear partition table entries (offset 462–509)
            disk.seek(462)
            disk.write(b'\x00' * 48)

            # Step 2: Clear MBR boot code area (offset 0–445)
            disk.seek(0)
            disk.write(b'\x00' * 446)

            # Step 3: Write Unraid signature block (16 bytes at offset 446)
            # Format: <IIII  (4 little-endian 32-bit integers) .... thx Rysz
            partition_entry = struct.pack('<IIII', size1, size2, start_sector, partition_size)
            disk.seek(446)
            disk.write(partition_entry)

            # Step 4: Write MBR signature (0x55AA at offset 510–511)
            disk.seek(510)
            disk.write(b'\x55\xAA')

            # Step 5: Flush changes
            disk.flush()
            os.fsync(disk.fileno())

        # Step 6: Tell kernel to reread partition table
        run_command(f"blockdev --rereadpt {device}")
        time.sleep(1)
        
        print("Signature written successfully")
        return True
        
    except Exception as e:
        print(f"ERROR: Failed to write signature: {e}")
        return False


def verify_signature(device, size):
    # Rewrote the original function from preclear_disk.sh 
    print(f"\nVerifying Unraid signature on {device}...")
    
    try:
        with open(device, 'rb') as disk:
            # Step 1: Check MBR signature bytes
            disk.seek(510)
            sig = disk.read(2)
            if sig != b'\x55\xAA':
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
    verify_root()
    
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
        try:
            choice = input("\nSelect disk number (or 'q' to quit): ").strip()
            if choice.lower() == 'q':
                sys.exit(0)
            
            idx = int(choice) - 1
            if 0 <= idx < len(disks):
                selected_disk = disks[idx]
                break
            else:
                print("Invalid selection. Try again.")
        except ValueError:
            print("Invalid input. Enter a number.")
    
    # Confirm selection
    print(f"\n{'!' * 60}")
    print(f"WARNING: ALL DATA ON {selected_disk.device} WILL BE DESTROYED")
    print(f"Device: {selected_disk}")
    print(f"{'!' * 60}")
    
    # Check once more if disk is okay
    in_use, reason = is_device_in_use(selected_disk.device)
    if in_use:
        print(f"\nERROR: Device is currently in use: {reason}")
        print("Cannot proceed with preclear operation.")
        sys.exit(1)
    
    confirm = input("\nType 'YES' to continue: ").strip()
    if confirm != 'YES':
        print("Operation cancelled.")
        sys.exit(0)
    
    # Perform preclear operations
    print("Starting preclear process...")
    
    # Step 1: Zero the disk
    if not zero_disk(selected_disk.device, selected_disk.size):
        print("\nERROR: Zeroing failed with errors")
        sys.exit(1)
    
    # Step 2: Write signature
    if not write_unraid_signature(selected_disk.device, selected_disk.size):
        print("\nERROR: Failed to write signature")
        sys.exit(1)
    
    # Step 3: Verify signature
    if not verify_signature(selected_disk.device, selected_disk.size):
        print("\nERROR: Signature verification failed")
        sys.exit(1)
    
    # Complete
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


