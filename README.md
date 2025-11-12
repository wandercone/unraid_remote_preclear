# Remote Preclear for Unraid Arrays

A Python script for pre-clearing disks for Unraid systems on either Unraid or non-Unraid based machines. This tool zeros out disks and writes the proper Unraid MBR signature making them ready for immediate insertion into an Unraid array.


## Usage

**WARNING: This script will DESTROY ALL DATA on the selected disk!**

```bash
# Run as root
sudo ./preclear.py
```

### Example Output

```
============================================================
Unraid Disk Pre-Clear Script
============================================================

Available disks:
------------------------------------------------------------
1. /dev/nvme6n1: INTEL MEMPEK1W016GA_XXXX (13.41 GB)
------------------------------------------------------------

Select disk number (or 'q' to quit): 1

!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
WARNING: ALL DATA ON /dev/nvme6n1 WILL BE DESTROYED
Device: /dev/nvme6n1: INTEL MEMPEK1W016GA_XXXX (13.41 GB)
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!

Type 'YES' to continue: YES
Starting preclear process...

Zeroing disk /dev/nvme6n1...
Total size: 13.41 GB
[========================================] 100.0% |  128.3 MB/s | 107s total

Zeroing complete.

Writing Unraid signature to /dev/nvme6n1...
Signature written successfully

Verifying Unraid signature on /dev/nvme6n1...
Signature verified successfully

============================================================
SUCCESS: Disk is ready for Unraid
============================================================
...
```

## Safety Features

- Requires root/sudo (prevents accidental runs)
- Lists only available, unmounted disks
- Requires explicit "YES" confirmation
- Performs final safety check before starting
- Reports skipped devices with reasons
- Tracks and reports any I/O errors


## Acknowledgments

Based on the original Unraid preclear disk script by:
- Guilherme Jardim (2015-2020)
- Dan Landon (2022-2025)
- Lime Technology (2025)
