"""Build the architecture-independent Debian package from source, including on Windows."""
import io
import lzma
from pathlib import Path
import tarfile

HERE = Path(__file__).resolve().parent
VERSION = '1.3.0-1'
PACKAGE = HERE.parent / 'dist' / f'paritykeeper_{VERSION}_all.deb'


def tar(files):
    stream = io.BytesIO()
    directories = set()
    with tarfile.open(fileobj=stream, mode='w', format=tarfile.GNU_FORMAT) as out:
        for name, content in sorted(files.items()):
            parts = name.split('/')
            for n in range(1, len(parts)):
                directory = './' + '/'.join(parts[:n])
                if directory not in directories:
                    info = tarfile.TarInfo(directory)
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    out.addfile(info)
                    directories.add(directory)
            info = tarfile.TarInfo('./' + name)
            info.mode = 0o755 if name == 'usr/bin/paritykeeper' else 0o644
            data = content.encode('utf-8')
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    return lzma.compress(stream.getvalue(), format=lzma.FORMAT_XZ)


def build():
    files = {f'usr/lib/paritykeeper/{name}.py': (HERE / 'src' / (name + '.py')).read_text('utf8')
             for name in ('engine', 'gui', 'progress')}
    for name in ('README.md', 'CHANGELOG.md'):
        files['usr/share/doc/paritykeeper/' + name] = (HERE / name).read_text('utf8')
    for p in (HERE / 'package' / 'usr').rglob('*'):
        if p.is_file():
            files[p.relative_to(HERE / 'package').as_posix()] = p.read_text('utf8')
    control = (HERE / 'package/control').read_text('utf8').replace('@VERSION@', VERSION)
    PACKAGE.parent.mkdir(exist_ok=True)
    with PACKAGE.open('wb') as out:
        out.write(b'!<arch>\n')
        for name, payload in [('debian-binary', b'2.0\n'), ('control.tar.xz', tar({'control': control})),
                              ('data.tar.xz', tar(files))]:
            header = f'{name:<16}{0:<12}{0:<6}{0:<6}{"100644":<8}{len(payload):<10}' + chr(96) + '\n'
            out.write(header.encode('ascii'))
            out.write(payload)
            if len(payload) % 2:
                out.write(b'\n')
    print(PACKAGE)


if __name__ == '__main__':
    build()
