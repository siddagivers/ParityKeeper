# ParityKeeper v1.3.0

ParityKeeper checks backup folders for changed, missing and damaged files. It stores SHA-256 and CRC32 checksums in SQLite and creates PAR2 recovery sets using MultiPar on Windows or par2cmdline on Debian.

[Download v1.3.0](https://github.com/siddagivers/ParityKeeper/releases/tag/v1.3.0) · [Backup and restore review](Documentation/Backup_and_Restore_v1.3.0.md) · [Windows guide](Windows/README.md) · [Debian guide](Debian/README.md)

## Install

- **Windows x64** — Download `ParityKeeper.exe` and install [MultiPar](https://github.com/Yutaka-Sawada/MultiPar/releases). In the GUI, select `par2j64.exe`. The source launcher requires Python 3.10+ with Tk.
- **Debian** — Download `paritykeeper_1.3.0-1_all.deb`. From its folder, run `sudo apt install ./paritykeeper_1.3.0-1_all.deb`, then start `paritykeeper` as your usual user.
- Check files using the release's `SHA256SUMS.txt`. The executable and local Debian package are unsigned.

## Protect and recover

1. Run **Test MultiPar** or **Test PAR2**. It creates a temporary group, damages a file, repairs it, deletes the test file and restores it again.
2. Select your archive and **Scan for changes**. Review the list. Only approve intentional edits or removals. **Apply checked changes** creates and verifies protection in groups.
3. Run **CRC / SHA256 check** to check tracked file contents. A quick scan alone can miss bit rot. Run **Verify PAR sets** to check recovery files.
4. To recover, select all damaged files within the affected group and choose **Repair checked files**. Resolve read errors first. Check the log and run another checksum check.
5. Protect a second physical copy separately. **Compare mirror** compares saved inventories only. It never copies files.

v1.3.0 repairs temporary copies, checks the results, and installs only selected files. It keeps checked copies of damaged originals under `.paritykeeper/quarantine/`. Retired recovery sets stay on disk. Allow space for both, plus temporary working files. The [review](Documentation/Backup_and_Restore_v1.3.0.md) covers upgrades, checks for older sets, drive capacity and recovery limits.

## Development

```sh
python -m unittest discover -s Windows/tests -v
python3 -m unittest discover -s Debian/tests -v
python3 Debian/build_package.py
```

Use `Windows/Build_Windows_EXE.bat` to build on Windows. The standard library test suites use simulated command line programs. [GitHub Actions](.github/workflows/test.yml) separately runs real engine recovery, exercises GUI startup, checks the package and builds the Windows executable.

Historical [v1.2 audit](Documentation/ParityKeeper_v1.2_Code_Audit_and_Fixes.md) and [specification](Documentation/ParityKeeper_v1.2_Complete_Technical_Specification.md) describe the earlier release. The v1.3.0 review supersedes their backup and restore advice where behavior changed.

No software license has been selected.
