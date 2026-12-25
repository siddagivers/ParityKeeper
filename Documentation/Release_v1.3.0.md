ParityKeeper now repairs a temporary copy of each group. It verifies all members, saves checked copies of damaged originals, and installs only the selected files. This fixes a case where an edit made after the checksum scan could be silently undone. Windows also handles MultiPar's recoverable code 140.

- **Windows x64** users can run `ParityKeeper.exe` with [MultiPar](https://github.com/Yutaka-Sawada/MultiPar/releases) installed separately.
- **Debian** users can run `sudo apt install ./paritykeeper_1.3.0-1_all.deb` in the download directory.
- Both platforms include a source archive. Check downloads with `SHA256SUMS.txt`. The binaries are unsigned.

**Upgrading** — Keep your second copy and the complete hidden `.paritykeeper` folder. v1.2 inventories open directly. Recovery volume hashes are recorded when sets are created or rebuilt. Old PAR sets stay on disk and repair needs temporary working space.

Both native engines restored a damaged file and a missing file in disposable tests. Run **Test PAR2** or **Test MultiPar** on your installation and read the [backup and recovery review](https://github.com/siddagivers/ParityKeeper/blob/v1.3.0/Documentation/Backup_and_Restore_v1.3.0.md) before updating a large archive.
